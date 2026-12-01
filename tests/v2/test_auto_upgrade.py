import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from helpers import REPO
from agentbus import auto_upgrade as au, cli, core, runner


CANDIDATE_BUS = b"""import json, sys
from pathlib import Path
if sys.argv[1] == '_upgrade-probe':
    print(json.dumps({'build': Path(__file__).resolve().parents[1].name, 'state_version': 1}))
"""


class AutoUpgrade(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = dict(AGENT_BUS_BIN=str(self.root / "bin" / "bus"), AGENT_BUS_CONFIG=str(self.root / "config"),
                        AGENT_BUS_STATE=str(self.root / "state"), AGENT_BUS_BUILDS=str(self.root / "builds"),
                        XDG_CONFIG_HOME=str(self.root / "xdg"))
        env = patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)
        core.save_conf({"host": core.HOST})
        self.install_current("v2.0.8")
        self.now = 1_800_000_000
        clock = patch.object(au, "wall_time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.tags = {}
        self.fetch = None
        self.annotations = {}
        self.calls = []
        self.broken = False
        self.list_delay = 0
        self.delete_during_fetch = False

    def install_current(self, tag):
        target = self.root / "builds" / tag
        (target / "bin").mkdir(parents=True, exist_ok=True)
        (target / "bin" / "bus").touch()
        core.write_private(target / runner.BUILD_RELEASE, dict(tag=tag, base=tag))
        cli.flip(str(target))

    def fake_git(self, *args, binary=False):
        self.calls.append(args)
        if args[:2] == ("ls-remote", "--tags"):
            self.assertEqual(args[2], au.REPO)
            self.now += self.list_delay
            lines = []
            for tag, (oid, commit) in self.tags.items():
                lines.append(f"{oid}\trefs/tags/{tag}")
                if oid != commit:
                    lines.append(f"{commit}\trefs/tags/{tag}^{{}}")
            return "\n".join(lines)
        if args[0] == "init":
            return ""
        action = args[2]
        if action == "-c":
            self.assertEqual(args[3:5], ("fetch.fsckObjects=true", "fetch"))
            self.assertEqual(args[-2], au.REPO)
            if self.delete_during_fetch:
                raise core.Refused(f"git exited 128: fatal: couldn't find remote ref {args[-1]}")
            self.fetched_tag = args[-1].removeprefix("refs/tags/")
            self.fetched = self.fetch or self.tags[self.fetched_tag]
            return ""
        if action == "rev-parse":
            return self.fetched[0 if args[3] == "FETCH_HEAD" else 1]
        if action == "ls-tree":
            self.assertEqual(args[4], self.fetched[1])
            files = [b"100755 blob bus\tbin/bus", b"100644 blob lib\tlib/agentbus/__init__.py"]
            if getattr(self, "withdrawn", None):
                files.append(b"100644 blob withdrawn\tauto-upgrade-withdrawn")
            return b"\0".join(files) + b"\0"
        self.assertEqual(action, "cat-file")
        if args[3] == "-t":
            self.assertEqual(args[4], self.fetched[1])
            return "commit"
        if args[3] == "tag":
            self.assertEqual(args[4], self.fetched[0])
            headers = f"object {self.fetched[1]}\ntype commit\ntag {self.fetched_tag}\n\n".encode()
            return headers + self.annotations.get(args[4], b"Release\n")
        if args[-1] == "lib":
            return b""
        if args[-1] == "withdrawn":
            return self.withdrawn
        if self.broken:
            return b"raise SystemExit(7)\n"
        return CANDIDATE_BUS

    def check(self):
        with patch.object(au, "git", side_effect=self.fake_git):
            return au.check(cli.flip)

    def test_soak_semver_and_annotated_tag(self):
        before = os.readlink(core.BIN())
        self.tags = {"v2.0.9": ("1" * 40, "1" * 40), "v2.0.10": ("a" * 40, "b" * 40),
                     "v2.0.100-rc1": ("2" * 40, "2" * 40)}
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))
        self.now += au.SOAK_S - 1
        self.assertEqual(self.check()[1], 0)
        self.assertEqual(os.readlink(core.BIN()), before)
        self.assertFalse(any(call[2:4] == ("cat-file", "blob") for call in self.calls))
        self.now += 1
        self.assertEqual(self.check(), ("upgraded v2.0.8 to v2.0.10", 0))
        self.assertEqual(runner.build_version(runner.build_root(core.BIN())), "v2.0.10")
        status = au.doctor(False, False)
        self.assertEqual((status["current_tag"], status["last_check"], status["last_result"]),
                         ("v2.0.10", self.now, "upgraded v2.0.8 to v2.0.10"))
        self.assertIn("fallback", status["timer"])
        self.assertEqual(au.read_state()["upgrades"], [{"from": "v2.0.8", "to": "v2.0.10", "time": self.now,
                                                         "commit": "b" * 40, "build": runner.installed_build()}])
        self.now += au.SOAK_S
        self.assertEqual(self.check(), ("no newer release", 0))
        self.assertEqual(len(au.read_state()["upgrades"]), 1)

    def test_major_opt_in_and_downgrade_guard(self):
        self.tags = {"v3.0.0": ("a" * 40, "b" * 40), "v2.0.7": ("c" * 40, "d" * 40)}
        self.annotations = {"a" * 40: b"agent-bus: force\n", "c" * 40: b"agent-bus: force\n"}
        self.assertEqual(self.check(), ("no eligible update (newer major needs opt-in)", 0))
        self.assertFalse(any("fetch" in call for call in self.calls))
        self.assertEqual(runner.installed_build(), "v2.0.8")
        with patch.object(runner, "user_manager_ok", return_value=False):
            au.configure("on", allow_major=True)
        self.assertEqual(self.check(), ("upgraded v2.0.8 to v3.0.0", 0))
        self.tags.pop("v3.0.0")
        self.assertEqual(self.check(), ("no newer release", 0))
        self.assertEqual(au.doctor(True, True)["current_tag"], "v3.0.0")

    def test_only_exact_annotated_marker_skips_soak(self):
        self.tags = {"v2.0.9": ("a" * 40, "a" * 40), "v2.0.10": ("b" * 40, "c" * 40)}
        self.annotations["b" * 40] = b"An example: agent-bus: force\n"
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))
        self.now += au.SOAK_S
        self.tags.update({"v2.0.11": ("d" * 40, "e" * 40), "v2.0.12": ("f" * 40, "0" * 40)})
        self.annotations["d" * 40] = b"Release notes\n\nagent-bus: force\n"
        self.assertEqual(self.check(), ("upgraded v2.0.8 to v2.0.11", 0))
        self.assertEqual(au.read_state()["seen"]["v2.0.11"]["first"], self.now)
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))

    def test_moved_forced_tag_reverifies_identity_and_marker(self):
        tag = "v2.0.9"
        self.tags[tag] = ("a" * 40, "b" * 40)
        self.annotations["a" * 40] = b"agent-bus: force\n"
        lock = Mock(wraps=au.lock())
        lock.change_mode.side_effect = [True, False]
        with patch.object(au, "lock", return_value=lock):
            self.assertEqual(self.check(), ("skipped: a run is starting", 0))
        self.assertTrue(any(call[2:5] == ("cat-file", "tag", "a" * 40) for call in self.calls))
        self.calls.clear()

        self.fetch = ("c" * 40, "b" * 40)
        result, rc = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("changed during fetch", result)
        self.assertFalse(any("cat-file" in call for call in self.calls))
        self.assertEqual(runner.installed_build(), "v2.0.8")

        self.tags[tag], self.fetch = self.fetch, None
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))
        self.tags[tag] = ("d" * 40, "e" * 40)
        self.annotations["d" * 40] = b"agent-bus: force\n"
        self.assertEqual(self.check(), ("upgraded v2.0.8 to v2.0.9", 0))
        self.assertEqual(au.read_state()["upgrades"][0]["commit"], "e" * 40)

    def test_retag_starts_new_soak_even_when_commit_is_unchanged(self):
        self.tags = {"v2.0.9": ("a" * 40, "b" * 40)}
        self.check()
        self.now += au.SOAK_S
        self.tags["v2.0.9"] = ("c" * 40, "b" * 40)
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))
        self.assertEqual(runner.installed_build(), "v2.0.8")

    def test_soak_starts_when_tag_listing_arrives(self):
        self.tags = {"v2.0.9": ("a" * 40, "a" * 40)}
        started = self.now
        self.list_delay = 5
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))
        observed = au.read_state()["seen"]["v2.0.9"]["first"]
        self.assertEqual(observed, started + 5)
        self.list_delay = 0
        self.now = started + au.SOAK_S
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))
        self.now = observed + au.SOAK_S - 0.25
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))
        self.now = observed + au.SOAK_S
        self.assertEqual(self.check(), ("upgraded v2.0.8 to v2.0.9", 0))

    def test_changed_fetch_and_broken_build_keep_current(self):
        self.tags = {"v2.0.9": ("a" * 40, "a" * 40)}
        self.check()
        self.now += au.SOAK_S
        self.fetch = ("c" * 40, "c" * 40)
        result, rc = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("changed during fetch", result)
        self.assertEqual(au.doctor(False, False)["last_result"], result)
        self.assertEqual(runner.installed_build(), "v2.0.8")
        self.assertEqual(au.read_state()["seen"]["v2.0.9"], dict(oid="c" * 40, commit="c" * 40, first=self.now))
        self.fetch = None
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))
        self.now += au.SOAK_S
        self.broken = True
        result, rc = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("exited 7", result)
        self.assertEqual(au.doctor(False, False)["last_result"], result)
        self.assertEqual(runner.installed_build(), "v2.0.8")

    def test_explicit_fetch_deletion_forgets_observation_even_if_tag_returns_unchanged(self):
        self.tags["v2.0.9"] = ("a" * 40, "a" * 40)
        self.check()
        self.now += au.SOAK_S
        self.delete_during_fetch = True
        result, rc = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("disappeared during fetch", result)
        self.assertNotIn("v2.0.9", au.read_state()["seen"])
        self.delete_during_fetch = False
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))
        self.assertEqual(au.read_state()["seen"]["v2.0.9"]["first"], self.now)

    def test_network_failure_and_busy_lock(self):
        with patch.object(au, "git", side_effect=core.Refused("no network")):
            self.assertEqual(au.check(cli.flip), ("failed: no network", 1))
        with au.lock(shared=True):
            tools = self.root / "tools"
            tools.mkdir()
            for name, reply in (("systemctl", "running"), ("loginctl", "yes")):
                command = tools / name
                command.write_text(f"#!/bin/sh\necho {reply}\n")
                command.chmod(0o755)
            proc = subprocess.run([sys.executable, "-IB", str(REPO / "bin" / "bus"), "_auto-upgrade-timer"],
                                  capture_output=True, text=True, timeout=5,
                                  env=dict(os.environ, AGENT_BUS_SYSTEMD="on", PATH=f"{tools}:{os.environ['PATH']}"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("another upgrade is in progress", proc.stdout)
        self.assertEqual(au.doctor(False, False)["last_result"], "failed: no network")
        self.assertEqual(runner.installed_build(), "v2.0.8")

    def test_failed_activation_is_recorded_without_a_switch(self):
        self.tags = {"v2.0.9": ("a" * 40, "a" * 40)}
        self.check()
        self.now += au.SOAK_S
        with patch.object(cli, "flip", side_effect=OSError("cannot replace symlink")):
            self.assertEqual(self.check(), ("failed: v2.0.9 attempt 1/3, retry in 15 min: cannot replace symlink", 1))
        self.assertEqual(runner.installed_build(), "v2.0.8")
        self.assertNotIn("upgrades", au.read_state())
        self.assertIn("cannot replace symlink", au.doctor(False, False)["last_result"])

    def test_manual_check_waits_for_shared_service_result(self):
        def start(*args, timeout):
            self.assertEqual(args, ("start", "bus-auto-upgrade.service"))
            self.assertGreater(timeout, au.SERVICE_TIMEOUT_S)
            core.private_dir()
            core.write_private(au.state_file(), dict(last_check=self.now, last_result="no newer release"))
            return 0, "", ""

        args = Mock(action="check", allow_major=False)
        with patch.object(runner, "user_manager_ok", return_value=True), \
                patch.object(au, "linger_status", return_value="yes"), patch.object(runner, "sysctl", side_effect=start), \
                patch.object(au, "check", side_effect=AssertionError("foreground must never switch")):
            self.assertEqual(cli.cmd_auto_upgrade(args), 0)
        self.assertEqual(runner.installed_build(), "v2.0.8")

    def test_timer_default_opt_out_and_three_hour_schedule(self):
        au.unit_dir().mkdir(parents=True)
        (au.unit_dir() / "bus-adopt.service").touch()
        with patch.object(runner, "user_manager_ok", return_value=True), \
                patch.object(au, "linger_status", return_value="yes"), \
                patch.object(runner, "sysctl", return_value=(0, "", "")) as systemctl:
            self.assertEqual(au.configure("setup"), "on")
            systemctl.assert_called_with("enable", "--now", "bus-auto-upgrade.timer")
            timer = (au.unit_dir() / "bus-auto-upgrade.timer").read_text()
            service = (au.unit_dir() / "bus-auto-upgrade.service").read_text()
            self.assertIn(f"ConditionHost={core.HOST}", timer)
            self.assertIn("OnActiveSec=15min\nOnUnitActiveSec=3h\nRandomizedDelaySec=15min\nAccuracySec=1us", timer)
            self.assertIn(f'"{au.service_entry()}" _auto-upgrade-timer', service)
            self.assertIn(f'"{au.service_entry()}" _auto-upgrade-recover', service)
            adopt = (au.unit_dir() / "bus-adopt.service.d" / "auto-upgrade.conf").read_text()
            self.assertIn(f'"{au.service_entry()}" adopt --all', adopt)
            self.assertIn(f"TimeoutStartSec={au.RECOVERY_TIMEOUT_S}", adopt)
            self.assertEqual(au.configure("off"), "off")
            systemctl.assert_called_with("disable", "--now", "bus-auto-upgrade.timer")
        self.assertEqual(self.check(), ("off", 0))
        self.assertEqual(self.calls, [])
        self.assertFalse(au.doctor(False, False)["enabled"])

    def test_existing_timer_refreshes_after_older_upgrader_confirms_candidate(self):
        self.install_current("v2.0.9")
        build_root = runner.build_root
        build = build_root(core.BIN())
        shutil.copyfile(REPO / "bin" / "service-entry.py", Path(build, "bin", "service-entry.py"))
        timer = au.unit_dir() / "bus-auto-upgrade.timer"
        timer.parent.mkdir(parents=True)
        old_schedule = b"#\xff\n[Timer]\nOnActiveSec=15min\nOnUnitActiveSec=1d\n"
        timer.write_bytes(old_schedule)
        core.private_dir()
        core.write_private(au.state_file(), {"pending": {"build": "v2.0.9"}})
        with patch.object(runner, "build_root", wraps=lambda path=None: build if path is None else build_root(path)), \
                patch.object(cli, "cmd_auto_timer", return_value=0), \
                patch.object(runner, "user_manager_ok", return_value=True) as manager, \
                patch.object(au, "linger_status", return_value="yes"), \
                patch.object(runner, "sysctl", return_value=(0, "", "")) as systemctl:
            self.assertEqual(cli.main(["_auto-upgrade-timer"]), 0)
            self.assertEqual(timer.read_bytes(), old_schedule)
            systemctl.assert_not_called()

            core.write_private(au.state_file(), {"upgrades": [{"build": "v2.0.9"}]})
            au.settings({"enabled": "off"})
            self.assertEqual(cli.main(["_auto-upgrade-timer"]), 0)
            self.assertEqual(timer.read_bytes(), old_schedule)
            systemctl.assert_not_called()

            au.settings({"enabled": "on", "timer_interval": "3h"})
            manager.return_value = False
            self.assertEqual(cli.main(["_auto-upgrade-timer"]), 0)
            self.assertFalse(au.settings().get("timer_interval"))
            self.assertIn(au.TIMER_SCHEDULE, timer.read_text())
            systemctl.assert_not_called()

            manager.return_value = True
            systemctl.return_value = (1, "", "reload failed")
            with patch("sys.stderr") as stderr:
                self.assertEqual(cli.main(["_auto-upgrade-timer"]), 0)
            self.assertIn("reload failed", stderr.write.call_args_list[0].args[0])
            self.assertIn("reload failed", au.doctor(False, False)["timer_error"])
            self.assertFalse(au.settings().get("timer_interval"))
            self.assertIn(au.TIMER_SCHEDULE, timer.read_text())

            systemctl.reset_mock()
            systemctl.return_value = (0, "", "")
            self.assertEqual(cli.main(["_auto-upgrade-timer"]), 0)
            self.assertEqual([call.args for call in systemctl.call_args_list],
                             [("daemon-reload",), ("enable", "--now", "bus-auto-upgrade.timer")])
            self.assertEqual(au.settings()["timer_interval"], "3h")
            self.assertIsNone(au.doctor(False, False)["timer_error"])
            systemctl.reset_mock()
            self.assertEqual(cli.main(["_auto-upgrade-timer"]), 0)
            systemctl.assert_not_called()

    def test_unreadable_timer_does_not_block_release_or_adopt(self):
        build_root = runner.build_root
        build = build_root(core.BIN())
        shutil.copyfile(REPO / "bin" / "service-entry.py", Path(build, "bin", "service-entry.py"))
        core.private_dir()
        au.confirm_manual(build)
        timer = au.unit_dir() / "bus-auto-upgrade.timer"
        timer.mkdir(parents=True)
        with patch.object(runner, "build_root", wraps=lambda path=None: build if path is None else build_root(path)), \
                patch.object(cli, "cmd_release", return_value=0) as release, \
                patch.object(cli, "cmd_adopt", return_value=0) as adopt, \
                patch.object(runner, "user_manager_ok", return_value=False), patch("sys.stderr"):
            self.assertEqual(cli.main(["release", "test-run"]), 0)
            self.assertEqual(cli.main(["adopt", "--all"]), 0)
            release.assert_called_once()
            adopt.assert_called_once()
            self.assertIn(str(timer), au.doctor(False, False)["timer_error"])

            timer.rmdir()
            timer.write_bytes(b"\xff\n")
            self.assertEqual(cli.main(["adopt", "--all"]), 0)
            self.assertIn(au.TIMER_SCHEDULE, timer.read_text())
            self.assertIsNone(au.doctor(False, False)["timer_error"])

    def test_manual_switch_from_legacy_build_bootstraps_timer(self):
        source = self.root / "upgrade-source"
        au.git("init", "--quiet", str(source))
        checkout = ("-C", str(source), "-c", "user.name=Test", "-c", "user.email=test@example.org")
        au.git(*checkout, "commit", "--quiet", "--allow-empty", "-m", "Legacy release")
        au.git(*checkout, "tag", "v2.0.8")
        for part in ("bin", "lib"):
            shutil.copytree(REPO / part, source / part, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        au.git(*checkout, "add", "bin", "lib")
        au.git(*checkout, "commit", "--quiet", "-m", "Build with automatic upgrade support")
        env = dict(os.environ, AGENT_BUS_SYSTEMD="off")
        proc = subprocess.run([sys.executable, "-IB", str(source / "bin" / "bus"), "upgrade", "--build", str(source),
                               "--json"], capture_output=True, text=True, timeout=10, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["previous"], "v2.0.8")
        self.assertIn("timer unavailable", result["auto_upgrade"])
        self.assertTrue((au.unit_dir() / "bus-auto-upgrade.timer").exists())
        self.assertEqual(runner.installed_build(), result["installed"])
        self.assertEqual(runner.build_release(runner.build_root(core.BIN())), {"base": "v2.0.8"})

    def test_manual_switch_rolls_back_if_covering_sample_is_lost_after_switch(self):
        previous = runner.build_root(core.BIN())
        candidate = self.root / "builds" / "new"
        (candidate / "bin").mkdir(parents=True)
        (candidate / "bin" / "bus").touch()

        def prepare(pending, bus, count):
            self.assertEqual((runner.build_root(core.BIN()), bus, count), (previous, str(candidate / "bin" / "bus"), 8))
            self.assertEqual(au.read_state()["pending"], pending)

        def post_switch(*args, **kwargs):
            self.assertEqual(runner.build_root(core.BIN()), str(candidate))
            raise core.Refused("snapshot lost after switch")

        with patch.object(runner, "user_manager_ok", return_value=True), \
             patch.object(cli, "prepare_sampler", side_effect=prepare), \
             patch.object(au.sampler_rollout, "finalize"), \
             patch.object(cli, "require_sampler", side_effect=post_switch), \
             patch.object(au.sampler_rollout, "rollback") as cleanup, \
             self.assertRaisesRegex(core.Refused, "snapshot lost after switch"):
            cli.manual_cutover(str(candidate), 8)
        cleanup.assert_called_once()
        self.assertEqual(runner.build_root(core.BIN()), previous)
        self.assertNotIn("pending", au.read_state())
        self.assertNotIn("retries", au.read_state())

    def test_failed_sampler_finalization_rolls_back_before_confirmation(self):
        previous = runner.build_root(core.BIN())
        candidate = self.root / "builds" / "candidate"
        (candidate / "bin").mkdir(parents=True)
        (candidate / "bin" / "bus").touch()

        def finalize(pending):
            self.assertEqual(runner.build_root(core.BIN()), str(candidate))
            self.assertEqual(au.read_state()["pending"], pending)
            raise OSError("permanent sampler unit write failed")

        with patch.object(runner, "user_manager_ok", return_value=True), \
             patch.object(cli, "prepare_sampler"), patch.object(au.sampler_rollout, "finalize", side_effect=finalize), \
             patch.object(au.sampler_rollout, "rollback") as cleanup, patch.object(au, "confirm_manual") as confirm, \
             au.lock(), self.assertRaisesRegex(core.Refused, "permanent sampler unit write failed"):
            cli.manual_cutover(str(candidate), 8)
        confirm.assert_not_called()
        cleanup.assert_called_once()
        self.assertEqual(runner.build_root(core.BIN()), previous)
        self.assertNotIn("pending", au.read_state())
        self.assertNotIn("manual_trial", au.read_state())

    def test_interrupted_install_restores_previous_pin_and_link(self):
        original = runner.build_root(core.BIN())
        candidate = self.root / "builds" / "candidate"
        (candidate / "bin").mkdir(parents=True)
        (candidate / "bin" / "bus").touch()
        pin = dict(path="/new", host=core.HOST, inode=42, fsid=13)
        for fresh in (False, True):
            with self.subTest(fresh=fresh):
                old_pin = dict(path="/old", host=core.HOST, inode="8", fsid="9")
                if fresh:
                    Path(core.BIN()).unlink()
                    Path(core.CONFIG(), "board.conf").unlink()
                else:
                    core.save_conf(old_pin)
                with patch.object(runner, "user_manager_ok", return_value=False), \
                     patch.object(cli.sampler, "start_fallback"), patch.object(cli, "require_sampler"), \
                     patch.object(au, "confirm_manual", side_effect=SystemExit(71)), au.lock(), self.assertRaises(SystemExit):
                    cli.manual_cutover(str(candidate), 8, pin)
                pending = au.read_state()["pending"]
                self.assertEqual(pending["install_conf"]["inode"], "42")
                self.assertEqual(au.doctor(False, False)["last_result"], "verifying takeover of candidate")
                # Journals from an interrupted installer can still contain the raw numeric pin.
                state = au.read_state()
                state["pending"]["install_conf"] = pin
                core.write_private(au.state_file(), state)
                au.settle(cli.flip)
                self.assertNotIn("pending", au.read_state())
                if fresh:
                    self.assertFalse(Path(core.BIN()).exists())
                    self.assertFalse(Path(core.CONFIG(), "board.conf").exists())
                else:
                    self.assertEqual(runner.build_root(core.BIN()), original)
                    self.assertEqual(core.load_conf(), old_pin)

    def test_v2014_launcher_can_recover_manual_journal(self):
        fixture = os.environ.get("AGENT_BUS_TEST_V2014")
        if fixture:
            previous = Path(fixture)
        else:
            previous = self.root / "v2014"
            previous.mkdir()
            archive = subprocess.check_output(["git", "archive", "152ff4f", "bin", "lib"], cwd=REPO)
            subprocess.run(["tar", "-xf", "-", "-C", str(previous)], input=archive, check=True)
        cli.flip(str(previous))
        candidate = self.root / "builds" / "candidate"
        (candidate / "bin").mkdir(parents=True)
        (candidate / "bin" / "bus").touch()
        with patch.object(runner, "user_manager_ok", return_value=False), \
             patch.object(cli.sampler, "start_fallback"), patch.object(cli, "require_sampler"), \
             patch.object(au, "confirm_manual", side_effect=SystemExit(71)), au.lock(), self.assertRaises(SystemExit):
            cli.manual_cutover(str(candidate), 8)
        cmd = [sys.executable, "-IB", str(previous / "bin" / "service-entry.py"), "_auto-upgrade-recover"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                                env=dict(os.environ, AGENT_BUS_SYSTEMD="off"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("takeover was interrupted", result.stdout)
        self.assertNotIn("pending", au.read_state())
        self.assertEqual(runner.build_root(core.BIN()), str(previous))

    def test_second_fallback_install_preserves_first_guards_confirmation(self):
        candidate = self.root / "builds" / "candidate"
        (candidate / "bin").mkdir(parents=True)
        (candidate / "bin" / "bus").touch()
        nonces = []

        def start(*args, trial, **kwargs):
            self.assertEqual(au.read_state()["pending"]["fallback_trial"], trial)
            nonces.append(trial)
            return len(nonces) == 1  # Only the first install can take the singleton sampler lock.

        with patch.object(runner, "user_manager_ok", return_value=False), \
             patch.object(cli.sampler, "start_fallback", side_effect=start), patch.object(cli, "require_sampler"):
            for _ in range(2):
                with au.lock():
                    cli.manual_cutover(str(candidate), 8)
        first, second = nonces
        self.assertNotEqual(first, second)
        self.assertEqual(au.read_state()["manual_trial"]["commit"], second)
        self.assertEqual(au.sampler_rollout.fallback_phase(first), "confirmed")
        self.assertEqual(au.sampler_rollout.fallback_phase(second), "aborted")

    def test_doctor_with_partial_pending_journal(self):
        with au.lock():
            core.write_private(au.state_file(), {"pending": {"build": "candidate"}})
        self.assertEqual(au.doctor(False, False)["last_result"], "verifying takeover of candidate")

    def real_release_repo(self):
        repo = self.root / "repo"
        au.git("init", "--quiet", str(repo))
        (repo / "committed").write_text("tagged tree\n")
        bus = repo / "bin" / "bus"
        bus.parent.mkdir()
        bus.write_bytes(CANDIDATE_BUS)
        bus.chmod(0o755)
        package = repo / "lib" / "agentbus"
        package.mkdir(parents=True)
        (package / "__init__.py").touch()
        git_args = ("-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.org")
        au.git(*git_args, "add", "committed", "bin", "lib")
        au.git(*git_args, "commit", "--quiet", "-m", "release")
        return repo, git_args

    def test_real_git_peels_and_fetches_annotated_tag(self):
        repo, git_args = self.real_release_repo()
        src = str(self.root / "fetch")
        au.git(*git_args, "tag", "-a", "v2.0.9", "-m", "release")
        au.git(*git_args, "tag", "-a", "v2.0.10", "-m", "release", "-m", "agent-bus: force")
        with patch.object(au, "REPO", repo.as_uri()):
            refs = au.release_refs()
            oid, commit = refs["v2.0.9"]
            self.assertNotEqual(oid, commit)
            au.fetch(src, "v2.0.9", oid, commit)
            self.assertFalse(au.forced_tag(src, "v2.0.9", oid))
            au.fetch(src, "v2.0.10", *refs["v2.0.10"])
            self.assertTrue(au.forced_tag(src, "v2.0.10", refs["v2.0.10"][0]))
            au.git(*git_args, "tag", "-d", "v2.0.9")
            with self.assertRaisesRegex(au.TagDeleted, "v2.0.9 disappeared during fetch"):
                au.fetch(str(self.root / "deleted"), "v2.0.9", oid, commit)
        self.assertFalse(Path(src, "committed").exists())
        self.assertEqual(au.git("-C", src, "show", f"{commit}:committed"), "tagged tree")

    def test_lightweight_alias_of_forced_tag_must_soak(self):
        repo, git_args = self.real_release_repo()
        au.git(*git_args, "tag", "-a", "v2.0.7", "-m", "agent-bus: force")
        au.git(*git_args, "tag", "v2.0.10", "refs/tags/v2.0.7")
        with patch.object(au, "REPO", repo.as_uri()):
            refs = au.release_refs()
            self.assertEqual(refs["v2.0.10"], refs["v2.0.7"])
            self.assertEqual(au.check(cli.flip), ("waiting for the 24 h soak", 0))
            self.assertEqual(runner.installed_build(), "v2.0.8")
            self.now += au.SOAK_S
            self.assertEqual(au.check(cli.flip), ("upgraded v2.0.8 to v2.0.10", 0))

    def test_invalid_annotated_targets_do_not_block_a_forced_release(self):
        repo, git_args = self.real_release_repo()
        tags = {"v2.0.10": "tree", "v2.0.11": "blob"}
        for tag, kind in tags.items():
            target = "HEAD^{tree}" if kind == "tree" else "HEAD:committed"
            au.git(*git_args, "tag", "-a", tag, "-m", "agent-bus: force", target)
        au.git(*git_args, "tag", "-a", "v2.0.9", "-m", "agent-bus: force")
        with patch.object(au, "REPO", repo.as_uri()):
            self.assertEqual(au.check(cli.flip), ("upgraded v2.0.8 to v2.0.9", 0))
            invalid = {tag: f"{tag} points to a {kind}, expected a commit" for tag, kind in tags.items()}
            self.assertEqual(au.doctor(False, False)["invalid_tags"], invalid)
            self.assertEqual(au.check(cli.flip), ("no eligible update (invalid release tags; see bus doctor)", 0))
            au.git(*git_args, "tag", "-f", "-a", "v2.0.11", "-m", "agent-bus: force")
            self.assertEqual(au.check(cli.flip), ("upgraded v2.0.9 to v2.0.11", 0))
            self.assertEqual(au.doctor(False, False)["invalid_tags"], {"v2.0.10": invalid["v2.0.10"]})

    def test_failed_takeover_rolls_back_and_newer_release_withdraws_older(self):
        self.tags = {"v2.0.9": ("a" * 40, "a" * 40), "v2.0.10": ("c" * 40, "b" * 40)}
        self.annotations["c" * 40] = b"agent-bus: force\n"
        self.withdrawn = b"v2.0.9\n"

        def fails_on_candidate(build, active):
            self.assertEqual(runner.installed_build(), build)
            self.assertIn("verifying takeover", au.doctor(False, False)["last_result"])
            self.assertNotIn("upgrades", au.read_state())
            raise core.Refused("existing job did not take over")

        with patch.object(au, "wait_for_takeover", side_effect=fails_on_candidate):
            result, rc = self.check()
            self.assertEqual(rc, 1)
            self.assertIn("v2.0.10 attempt 1/3", result)
            self.assertNotIn("quarantine", au.read_state())
            self.assertIn("retry after", self.check()[0])
            self.now += au.RETRY_DELAYS_S[0]
            self.assertIn("attempt 2/3", self.check()[0])
            self.now += au.RETRY_DELAYS_S[1]
            result, rc = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("v2.0.10 quarantined after 3 failures: existing job did not take over", result)
        self.assertEqual(runner.installed_build(), "v2.0.8")
        self.assertIn("b" * 40, au.read_state()["quarantine"])
        self.assertEqual(self.check(), ("newer releases are withdrawn or quarantined", 0))
        self.assertEqual(len([a for a in self.calls if "ls-tree" in a]), 3)

    def test_slow_pass_can_succeed_on_retry(self):
        commit = "a" * 40
        self.tags["v2.0.9"] = (commit, commit)
        self.check()
        self.now += au.SOAK_S
        with patch.object(au, "wait_for_takeover", side_effect=core.Refused("slow pass")):
            self.assertIn("attempt 1/3", self.check()[0])
        before = os.readlink(core.BIN())
        self.assertIn("retry after", self.check()[0])
        self.assertEqual(os.readlink(core.BIN()), before)
        self.now += au.RETRY_DELAYS_S[0]
        self.assertEqual(self.check(), ("upgraded v2.0.8 to v2.0.9", 0))
        self.assertNotIn(commit, au.read_state()["retries"])

    def test_a_tag_that_reverts_has_to_soak_again(self):
        self.tags["v2.0.9"] = ("a" * 40, "b" * 40)
        self.check()
        self.now += au.SOAK_S - 1
        self.tags["v2.0.9"] = ("c" * 40, "b" * 40)
        self.check()
        self.now += 2
        self.tags["v2.0.9"] = ("a" * 40, "b" * 40)
        self.assertEqual(self.check(), ("waiting for the 24 h soak", 0))

    def copy_without_release_metadata(self):
        target = self.root / "builds" / ("a" * 12)
        for part in ("bin", "lib"):
            shutil.copytree(REPO / part, target / part, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        return target

    def test_old_upgrader_copy_bootstraps_on_first_invocation(self):
        target = self.copy_without_release_metadata()
        cli.flip(str(target))
        proc = subprocess.run([sys.executable, "-IB", core.BIN(), "doctor", "--json"], capture_output=True,
                              text=True, env=dict(os.environ, AGENT_BUS_SYSTEMD="off"), timeout=10)
        status = json.loads(proc.stdout)["auto_upgrade"]
        self.assertIn("loginctl enable-linger", status["timer"])
        self.assertEqual(runner.build_release(str(target)), {"legacy_build": target.name})
        self.assertTrue(Path(au.service_entry()).is_file())
        self.assertTrue((au.unit_dir() / "bus-auto-upgrade.timer").is_file())
        self.assertTrue((au.unit_dir() / "timers.target.wants" / "bus-auto-upgrade.timer").is_symlink())

    def test_known_good_timer_recovers_abandoned_switch_with_broken_cli(self):
        old = self.copy_without_release_metadata()
        cli.flip(str(old))
        au.install_timer()
        bad = self.root / "builds" / "bad"
        (bad / "bin").mkdir(parents=True)
        (bad / "bin" / "bus").write_text("raise SystemExit(7)\n")
        core.write_private(au.state_file(), dict(pending={"previous": str(old), "from": "v2.0.8", "to": "v2.0.9",
                                                         "commit": "b" * 40, "build": "bad"}))
        cli.flip(str(bad))
        proc = subprocess.run([sys.executable, "-IB", au.service_entry(), "_auto-upgrade-recover"], capture_output=True,
                              text=True, env=dict(os.environ, AGENT_BUS_SYSTEMD="off"), timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(runner.installed_build(), old.name)
        self.assertIn("takeover was interrupted", au.doctor(False, False)["last_result"])

    def test_adopt_restores_stale_pending_then_adopts_on_previous_build(self):
        previous = runner.build_root(core.BIN())
        self.install_current("v2.0.9")
        pending = {"previous": previous, "from": "v2.0.8", "to": "v2.0.9", "build": "v2.0.9",
                   "commit": "b" * 40, "time": self.now - au.PENDING_STALE_S + 1}
        core.private_dir()
        core.write_private(au.state_file(), dict(pending=pending))

        def adopt():
            self.assertEqual(runner.installed_build(), "v2.0.8")
            return [{"started": True}]

        with patch.object(runner, "adopt_runs", side_effect=adopt) as sweep:
            self.assertEqual(runner.cmd_adopt_all(), [])
            sweep.assert_not_called()
            self.now += 1
            self.assertEqual(runner.cmd_adopt_all(), [{"started": True}])
        self.assertNotIn("pending", au.read_state())

    def test_services_follow_bus_after_legacy_only_rollback(self):
        au.install_timer()
        legacy = Path(core.BUILDS(), "v2.0.8", "bin", "bus")
        legacy.write_text("""import os, sys
from pathlib import Path
if sys.argv[1] == 'upgrade':
    link = Path(os.environ['AGENT_BUS_BIN'])
    temp = link.with_suffix('.new')
    temp.symlink_to(Path(sys.argv[3], 'bin', 'bus'))
    temp.replace(link)
elif sys.argv[1] == 'adopt':
    print('legacy adopt')
else:
    raise SystemExit(7)
""")
        bad = self.root / "builds" / "bad"
        (bad / "bin").mkdir(parents=True)
        (bad / "bin" / "bus").write_text("raise SystemExit(8)\n")
        cli.flip(str(bad))
        command = [sys.executable, "-IB"]
        subprocess.run([*command, str(legacy), "upgrade", "--build", str(legacy.parents[1])], check=True, timeout=5)
        adopt = subprocess.run([*command, au.service_entry(), "adopt", "--all"], capture_output=True,
                               text=True, check=True, timeout=5)
        self.assertEqual(adopt.stdout.strip(), "legacy adopt")
        upgrade = subprocess.run([*command, au.service_entry(), "_auto-upgrade-timer"], capture_output=True,
                                 text=True, check=True, timeout=5)
        self.assertIn("predates automatic upgrades", upgrade.stdout)
        Path(au.state_file()).write_text("unreadable journal")
        adopt = subprocess.run([*command, au.service_entry(), "adopt", "--all"], capture_output=True,
                               text=True, check=True, timeout=5)
        self.assertEqual(adopt.stdout.strip(), "legacy adopt")

    def test_rollback_adopts_and_verifies_each_live_run_with_no_adopt_timer(self):
        previous = runner.build_root(core.BIN())
        self.install_current("v2.0.9")
        active = {"run-a": "generation-a", "run-b": "generation-b"}
        pending = {"previous": previous, "from": "v2.0.8", "to": "v2.0.9", "build": "v2.0.9",
                   "commit": "b" * 40, "runs": active}
        core.private_dir()
        state = dict(pending=pending)

        def verify(build, runs, after_ns):
            self.assertEqual((build, runs), ("v2.0.8", active))
            self.assertEqual(runner.installed_build(), "v2.0.8")
            self.assertIn("pending", au.read_state())
            self.assertGreater(after_ns, 0)

        with patch.object(runner, "adopt_runs") as adopt, patch.object(au, "wait_for_takeover", side_effect=verify):
            result = au.rollback(state, cli.flip, "candidate supervisor exited")
            adopt.assert_called_once_with(only=set(active))
        self.assertIn("previous build supervising all live runs", result)
        self.assertNotIn("pending", au.read_state())

    def test_rollback_records_unhealthy_restored_supervisor_and_can_resume(self):
        previous = runner.build_root(core.BIN())
        self.install_current("v2.0.9")
        commit = "b" * 40
        pending = {"previous": previous, "from": "v2.0.8", "to": "v2.0.9", "build": "v2.0.9",
                   "commit": commit, "runs": {"run-a": "generation"}}
        core.private_dir()
        with patch.object(runner, "adopt_runs"), patch.object(au, "wait_for_takeover") as verify:
            verify.side_effect = core.Refused("takeover deadline expired for run-a")
            result = au.rollback(dict(pending=pending), cli.flip, "candidate died")
            self.assertIn("rollback recovery failed: takeover deadline expired for run-a", result)
            self.assertIn("pending", au.read_state())
            self.assertEqual(runner.installed_build(), "v2.0.8")
            verify.side_effect = None
            self.assertIn("previous build supervising all live runs", au.settle(cli.flip))
        self.assertNotIn("pending", au.read_state())
        self.assertEqual(au.read_state()["retries"][commit]["attempts"], 1)

    def test_rollback_waits_if_old_supervisor_already_read_candidate_before_exec(self):
        rid = "run-a"
        previous = runner.build_root(core.BIN())
        self.install_current("v2.0.9")
        candidate = os.path.realpath(core.BIN())
        identity = dict(pid=123, ticks=10, boot_id="test")
        supervisor = runner.Supervisor(rid)
        supervisor.s = dict(mode="systemd", state="running", run="generation",
                            supervisor=dict(identity, code="v2.0.8", healthy=True, completed_ns=99))
        supervisor.lock = Mock()
        core.write_private(runner.state_path(rid), supervisor.s)
        pending = {"previous": previous, "from": "v2.0.8", "to": "v2.0.9", "build": "v2.0.9",
                   "commit": "b" * 40, "runs": {rid: "generation"}}

        def stall_before_exec():
            result = au.rollback(dict(pending=pending), cli.flip, "candidate failure")
            self.assertIn(f"rollback recovery failed: takeover deadline expired for {rid}", result)
            self.assertIn("pending", au.read_state())
            self.assertEqual(runner.build_root(core.BIN()), previous)
            supervisor.lock.release.assert_not_called()

        with patch.object(au, "TAKEOVER_S", 0), patch.object(au.time, "monotonic_ns", return_value=100), \
                patch.object(runner, "lock_free", return_value=False), \
                patch.object(runner, "adopt_runs"), patch.object(core, "proc_identity", return_value=identity):
            with patch.object(runner, "build_id", return_value="v2.0.8"), \
                    patch.object(runner, "installed_build", return_value="v2.0.9"), \
                    patch.object(supervisor, "save", side_effect=stall_before_exec), \
                    patch.object(runner.os, "execv", side_effect=RuntimeError("exec intercepted")) as do_exec:
                with self.assertRaisesRegex(RuntimeError, "exec intercepted"):
                    supervisor.maybe_upgrade()
                self.assertEqual(do_exec.call_args.args[1][2], candidate)

            identity["pid"] = 124
            supervisor.s["supervisor"].update(identity, completed_ns=101)
            core.write_private(runner.state_path(rid), supervisor.s)
            self.assertIn("previous build supervising all live runs", au.settle(cli.flip))
        self.assertNotIn("pending", au.read_state())

    def test_exclusive_upgrade_lock_keeps_launch_from_writing_run_state(self):
        command = [sys.executable, "-IB", str(REPO / "bin" / "bus"), "run", "--gpus", "0", "--", "true"]
        with au.lock():
            proc = subprocess.run(command, capture_output=True, text=True, timeout=5)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("holds the launch lock", proc.stderr)
        self.assertFalse(Path(core.STATE(), "runs").exists())

    def test_launch_arriving_during_download_defers_switch(self):
        commit = "a" * 40
        self.tags["v2.0.9"] = (commit, commit)
        self.check()
        self.now += au.SOAK_S
        upgrade = Mock(wraps=au.lock())
        upgrade.change_mode.side_effect = [True, False]
        with patch.object(au, "lock", return_value=upgrade):
            self.assertEqual(self.check(), ("skipped: a run is starting", 0))
        self.assertEqual(runner.installed_build(), "v2.0.8")
        self.assertNotIn("pending", au.read_state())
        self.assertNotIn("retries", au.read_state())

    def test_launch_refuses_already_loaded_candidate_after_rollback(self):
        installed = runner.build_root(core.BIN())
        candidate = str(Path(installed).with_name("candidate"))
        with patch.object(runner, "build_root", side_effect=[candidate, installed]), \
                patch.object(runner, "launch_run") as launch:
            with self.assertRaisesRegex(core.Refused, "installed build changed"):
                runner.cmd_run(Mock())
            launch.assert_not_called()

    def test_takeover_accepts_re_adoption_and_still_requires_healthy_live_process(self):
        identity = dict(pid=123, ticks=10, boot_id="test")
        state = dict(run="generation", state="running", supervisor=dict(identity, code="new", healthy=True))
        runs = {"test-run": "generation"}
        with patch.object(runner, "load_state", return_value=state), patch.object(runner, "lock_free", return_value=False), \
                patch.object(core, "proc_identity", return_value=identity), patch.object(au, "TAKEOVER_S", 0):
            au.wait_for_takeover("new", runs)
            state["supervisor"]["healthy"] = False
            with self.assertRaisesRegex(core.Refused, "deadline expired for test-run"):
                au.wait_for_takeover("new", runs)
            state["supervisor"]["healthy"] = True
            state["supervisor"]["pid"] = 124
            with self.assertRaisesRegex(core.Refused, "deadline expired for test-run"):
                au.wait_for_takeover("new", runs)
        stale = dict(run="generation", state="running", supervisor=None)
        new_identity = dict(identity, pid=124)
        state["supervisor"].update(new_identity)
        with patch.object(runner, "load_state", side_effect=[stale, state]), \
                patch.object(runner, "lock_free", return_value=False), \
                patch.object(core, "proc_identity", return_value=new_identity), \
                patch.object(runner, "adopt_runs") as adopt, patch.object(au.time, "sleep"):
            au.wait_for_takeover("new", runs)
            adopt.assert_called_once_with(only={"test-run"})

    def test_candidate_dry_adopts_without_writing_and_refuses_newer_state(self):
        rid = "test-run"
        path = Path(runner.state_path(rid))
        core.write_private(path, dict(host=core.HOST, state_version=runner.STATE_VERSION, id=rid))
        before = path.read_bytes()
        self.assertEqual(au.probe(str(REPO), [rid]), runner.STATE_VERSION)
        self.assertEqual(path.read_bytes(), before)
        core.write_private(path, dict(host=core.HOST, state_version=runner.STATE_VERSION + 1, id=rid))
        with self.assertRaisesRegex(core.Refused, "state version .* newer"):
            au.probe(str(REPO), [rid])

    def test_empty_run_reservation_does_not_block_upgrade_but_corrupt_state_does(self):
        path = Path(runner.state_path("test-run"))
        path.touch()
        self.assertEqual(au.live_runs(), [])
        path.write_text("unreadable private state")
        with self.assertRaisesRegex(core.Refused, "no run test-run"):
            au.live_runs()

    def test_verified_git_blobs_bypass_cache_and_refuse_symlinks(self):
        repo = self.root / "release"
        au.git("init", "--quiet", str(repo))
        (repo / "bin").mkdir()
        (repo / "lib" / "agentbus").mkdir(parents=True)
        bus = repo / "bin" / "bus"
        bus.write_bytes(b"#!/usr/bin/env python3\nprint('verified commit')  \n")
        bus.chmod(0o755)
        (repo / "lib" / "agentbus" / "__init__.py").write_bytes(b"\x23\xff\n")

        def commit():
            au.git("-C", str(repo), "add", ".")
            au.git("-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "test")
            return au.git("-C", str(repo), "rev-parse", "HEAD")

        good = commit()
        first, _ = au.stage_release(str(repo), "v2.0.9", good)
        (Path(first) / "bin" / "bus").write_text("cached tampered bytes\n")
        second, _ = au.stage_release(str(repo), "v2.0.9", good)
        self.assertNotEqual(first, second)
        self.assertEqual((Path(second) / "bin" / "bus").read_bytes(), bus.read_bytes())
        self.assertEqual((Path(second) / "lib" / "agentbus" / "__init__.py").read_bytes(), b"\x23\xff\n")
        installed = Path(core.BUILDS(), good[:12])
        shutil.copytree(second, installed)
        (installed / "bin" / "bus").chmod(0o700)
        (installed / "lib" / "agentbus" / "__init__.py").chmod(0o600)
        core.write_private(installed / runner.BUILD_RELEASE, dict(legacy_build=installed.name))
        cli.flip(str(installed))
        au.git("-C", str(repo), "tag", "v2.0.9", good)
        core.private_dir()
        with patch.object(au, "REPO", repo.as_uri()):
            self.assertEqual(au.installed_release(au.release_refs()), dict(tag="v2.0.9", base="v2.0.9", commit=good))
        (repo / "bin" / "link").symlink_to(self.root / "outside")
        bad = commit()
        with self.assertRaisesRegex(core.Refused, "not a regular file: bin/link"):
            au.stage_release(str(repo), "v2.0.10", bad)

    def test_reinstall_does_not_reuse_build_missing_release_metadata(self):
        short = "b" * 12
        old = Path(core.BUILDS(), short)
        (old / "bin").mkdir(parents=True)
        (old / "bin" / "bus").write_text("legacy copy")
        with patch.object(au, "git", side_effect=[short, ""]), \
                patch.object(au, "source_release", return_value=dict(tag="v2.0.9", base="v2.0.9")):
            result = cli.copy_build(str(REPO))
        self.assertNotEqual(result, str(old))
        self.assertEqual(runner.build_release(result)["tag"], "v2.0.9")
        self.assertEqual((old / "bin" / "bus").read_text(), "legacy copy")

    def test_supervisor_entry_and_heartbeat_publish_running_tag(self):
        with patch.object(runner, "build_root", return_value=runner.build_root(core.BIN())):
            sup = runner.Supervisor("run-id")
        sup.s = dict(id="run-id", host=core.HOST, gpus=[0], started=1, until=2, kind="other", run="a" * 32,
                     entry_state="running", **{"class": "backfill"})
        self.assertEqual(sup.entry()["build"], "v2.0.8")
        fd = os.open(self.root, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        self.assertTrue(core.touch(fd, sup.rid))
        self.assertTrue(core.touch(fd, sup.rid, data=(sup.version + "\n").encode()))
        self.assertEqual((self.root / sup.rid).read_text(), "v2.0.8\n")
        self.assertTrue(core.touch(fd, "new", data=b"v2.0.8\n"))
        self.assertEqual((self.root / "new").read_text(), "v2.0.8\n")
