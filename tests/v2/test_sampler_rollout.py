import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import helpers
from agentbus import auto_upgrade, core, runner, sampler_rollout as rollout


class SamplerRollout(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sampler.service"
        self.patch(os, "environ", {**os.environ, "AGENT_BUS_STATE": tmp.name})
        self.pending = dict(build="new", previous="/builds/old", commit="commit", time=10)
        self.absent = dict(LoadState="not-found", ActiveState="inactive")
        self.active = dict(LoadState="loaded", ActiveState="active", FragmentPath=str(self.path), InvocationID="a" * 32)
        self.ctl = self.patch(rollout, "ctl")
        self.stop = self.patch(runner, "stop_invocation")

    def patch(self, obj, name, *args, **kwargs):
        p = patch.object(obj, name, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def own_file(self):
        self.path.write_text("candidate")
        stat = self.path.stat()
        record = dict(host=core.HOST, transaction=self.pending, token="token", name=self.path.name,
                      file=str(self.path), original=None, staged="candidate", created=True,
                      identity=[stat.st_dev, stat.st_ino], invocation=self.active["InvocationID"], linked=True)
        rollout.save(record)
        return record

    def test_failed_link_does_not_own_another_installers_identical_file(self):
        self.patch(rollout, "service_state", return_value=self.absent)
        self.patch(rollout, "schedule_recovery")
        installer = self.path.with_suffix(".installer")
        installer.write_text("candidate")
        expected = installer.stat().st_ino
        link = os.link

        def race(staged, unit):
            link(installer, unit)
            link(staged, unit)

        with patch.object(os, "link", side_effect=race), self.assertRaises(FileExistsError):
            rollout.start(self.pending, "/new/bin/bus", self.path, "candidate")
        self.assertFalse(core.read_private(rollout.record_path()).get("created"))
        rollout.rollback(self.pending)
        self.assertEqual(self.path.stat().st_ino, expected)
        self.assertFalse(rollout.record_path().exists())
        self.ctl.assert_not_called()
        self.stop.assert_not_called()

    def test_file_replacement_preserves_matching_bytes_and_invocation(self):
        self.own_file()
        replacement = self.path.with_suffix(".external")
        replacement.write_text("candidate")
        replacement.replace(self.path)
        self.patch(rollout, "service_state", return_value=self.active)
        rollout.rollback(self.pending)
        self.assertEqual(self.path.read_text(), "candidate")
        self.ctl.assert_not_called()
        self.stop.assert_not_called()

    def test_replacement_invocation_keeps_unit_file_and_link(self):
        record = self.own_file()
        self.patch(rollout, "service_state", return_value=dict(self.active, InvocationID="b" * 32))
        rollout.rollback(self.pending)
        self.assertEqual(self.path.stat().st_ino, record["identity"][1])
        self.ctl.assert_not_called()
        self.stop.assert_not_called()

    def test_invocation_replaced_during_exact_stop_keeps_unit_and_link(self):
        self.own_file()
        self.patch(rollout, "service_state", side_effect=[self.active, dict(self.active, InvocationID="b" * 32)])
        rollout.rollback(self.pending)
        self.stop.assert_called_once_with("a" * 32)
        self.assertTrue(self.path.is_file())
        self.ctl.assert_not_called()

    def test_runtime_fragment_alias_is_stopped_by_its_recorded_invocation(self):
        self.own_file()
        alias = self.path.with_suffix(".link")
        alias.symlink_to(self.path)
        linked = dict(self.active, FragmentPath=str(alias))
        inactive = dict(linked, ActiveState="inactive", InvocationID="")
        self.patch(rollout, "service_state", side_effect=[linked, inactive, self.absent])
        rollout.rollback(self.pending)
        self.stop.assert_called_once_with("a" * 32)
        self.ctl.assert_any_call("disable", "--runtime", self.path.name)
        self.assertFalse(self.path.exists())

    def test_adopt_recovers_confirmation_after_reboot(self):
        self.own_file()
        self.patch(rollout, "service_state", return_value=self.absent)
        self.patch(runner, "installed_build", return_value="new")
        self.patch(auto_upgrade, "read_state", return_value={"upgrades": [self.pending]})
        self.patch(runner, "adopt_runs", return_value=[])
        self.assertEqual(runner.cmd_adopt_all(), [])
        self.ctl.assert_any_call("enable", str(self.path))
        self.ctl.assert_any_call("start", "--no-block", self.path.name)
        self.assertFalse(rollout.record_path().exists())

    def test_adopt_cleans_up_abandoned_trial_after_reboot(self):
        self.own_file()
        self.patch(rollout, "service_state", return_value=self.absent)
        self.patch(runner, "installed_build", return_value="old")
        self.patch(auto_upgrade, "read_state", return_value={})
        self.patch(runner, "adopt_runs", return_value=[])
        self.assertEqual(runner.cmd_adopt_all(), [])
        self.assertFalse(self.path.exists())
        self.assertFalse(rollout.record_path().exists())
        self.stop.assert_not_called()

    def test_startup_reschedules_cleanup_for_an_unconfirmed_trial(self):
        record = self.own_file()
        self.patch(auto_upgrade, "read_state", return_value={"pending": self.pending})
        self.patch(rollout, "service_state", return_value=self.absent)
        schedule = self.patch(rollout, "schedule_recovery")
        self.assertFalse(rollout.resume())
        schedule.assert_called_once_with(record, runner.own_bus())
        self.assertTrue(rollout.record_path().exists())
        self.ctl.assert_not_called()
