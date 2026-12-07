import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import helpers
from agentbus import auto_upgrade, core, runner, sampler, sampler_rollout as rollout


class SamplerRollout(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sampler.service"
        self.patch(os, "environ", {**os.environ, "AGENT_BUS_STATE": tmp.name, "XDG_RUNTIME_DIR": tmp.name})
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

    def test_exit_after_activation_recovers_invocation_from_process_nonce(self):
        linked = dict(LoadState="loaded", ActiveState="inactive", FragmentPath=str(self.path))
        self.patch(rollout, "service_state", side_effect=[self.absent, self.absent, dict(self.active, MainPID="123"),
                                                         linked, self.absent])
        self.patch(rollout, "schedule_recovery")

        def process_env(path):
            self.assertEqual(str(path), "/proc/123/environ")
            record = core.read_private(rollout.record_path())
            self.assertNotIn("invocation", record)
            self.assertEqual(Path(record["marker"]).read_text(), rollout.marker_content(record))
            return f"INVOCATION_ID={'a' * 32}\0{rollout.TRIAL_ENV}={record['token']}\0".encode()

        def crash_on_start(*args):
            if args == ("start", self.path.name):
                raise SystemExit(71)

        self.ctl.side_effect = crash_on_start
        with self.assertRaises(SystemExit):
            rollout.start(self.pending, "/new/bin/bus", self.path, "candidate")
        record = core.read_private(rollout.record_path())
        with patch.object(Path, "read_bytes", autospec=True, side_effect=process_env):
            rollout.rollback(self.pending)
        self.stop.assert_called_once_with("a" * 32)
        self.assertFalse(Path(record["marker"]).exists())
        self.assertFalse(self.path.exists())
        self.assertFalse(rollout.record_path().exists())

    def test_rollback_retains_record_until_stop_is_verified(self):
        record = self.own_file()
        del record["invocation"]
        rollout.add_marker(record)
        self.patch(rollout, "service_state", return_value=dict(self.active, MainPID="123"))
        self.patch(Path, "read_bytes", return_value=f"INVOCATION_ID={'a' * 32}\0{rollout.TRIAL_ENV}=token\0".encode())
        self.stop.return_value = False
        with self.assertRaisesRegex(core.Refused, "could not stop"):
            rollout.rollback(self.pending)
        self.assertEqual(core.read_private(rollout.record_path())["invocation"], "a" * 32)
        self.assertTrue(Path(record["marker"]).exists())
        self.assertTrue(self.path.exists())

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

    def test_reused_active_sampler_rolls_back_to_disabled_without_stopping(self):
        pending = dict(self.pending, manual=True)
        self.path.write_text("candidate")
        before = rollout.file_state(self.path)
        current = dict(self.active, UnitFileState="disabled", MainPID="123")
        self.patch(rollout, "service_state", side_effect=lambda name: dict(current))
        self.patch(rollout, "schedule_recovery")
        self.patch(sampler, "process_build", return_value="/new")
        enabling_fails = False

        def command(*args):
            if args[0] == "enable":
                current["UnitFileState"] = "enabled"
                if enabling_fails:
                    raise core.Refused("enable reported a partial failure")
            elif args[0] == "disable":
                current["UnitFileState"] = "disabled"
            elif args == ("show", "default.target", "-pWants", "--value"):
                return self.path.name

        self.ctl.side_effect = command
        journal = rollout.record_path(manual=True)
        for enabling_fails in (True, False):
            with self.subTest(enabling_fails=enabling_fails):
                rollout.start(pending, "/new/bin/bus", self.path, "candidate")
                record = core.read_private(journal)
                self.assertTrue(record["reused"])
                self.assertEqual(record["before"]["UnitFileState"], "disabled")
                self.assertNotIn("marker", record)
                if enabling_fails:
                    with self.assertRaisesRegex(core.Refused, "enable reported a partial failure"):
                        rollout.finalize(pending)
                else:
                    rollout.finalize(pending)
                self.assertEqual(current["UnitFileState"], "enabled")
                rollout.rollback(pending)
                self.assertEqual(current, dict(self.active, UnitFileState="disabled", MainPID="123"))
                self.assertEqual(rollout.file_state(self.path), before)
                self.assertFalse(journal.exists())
        self.stop.assert_not_called()

    def test_finalization_cannot_accept_runtime_only_enablement(self):
        pending = dict(self.pending, manual=True)
        self.path.write_text("candidate")
        self.patch(rollout, "service_state",
                   return_value=dict(self.active, MainPID="123", UnitFileState="enabled-runtime"))
        self.patch(rollout, "schedule_recovery")
        self.patch(sampler, "process_build", return_value="/new")
        rollout.start(pending, "/new/bin/bus", self.path, "candidate")
        with self.assertRaisesRegex(core.Refused, "permanent sampler unit could not be verified"):
            rollout.finalize(pending)
        self.ctl.assert_called_once_with("enable", str(self.path.resolve()))
