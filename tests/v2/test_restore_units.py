"""A reboot can leave the enabled sampler and timers stopped; supervisors and CLI commands restore them."""
import os
import time
from unittest.mock import patch

from helpers import BusTest
from agentbus import auto_upgrade, cli, core, runner


class RestoreUnits(BusTest):
    def fake(self, enabled, active, fail_first_start=False):
        calls = []
        reloaded = False

        def sysctl(*args, timeout=20):
            nonlocal reloaded
            calls.append(args)
            verb, name = args[0], args[-1]
            if verb == "is-enabled":
                return 0, ("enabled" if name in enabled else "disabled") + "\n", ""
            if verb == "is-active":
                return 0, ("active" if name in active else "inactive") + "\n", ""
            if verb == "daemon-reload":
                reloaded = True
                return 0, "", ""
            if verb == "start" and fail_first_start and not reloaded:
                return 1, "", "Unit not found"
            return 0, "", ""
        return calls, sysctl

    def test_starts_enabled_inactive_units_only(self):
        sampler, upgrade, adopt = ("agent-bus-sampler.service", "bus-auto-upgrade.timer", "bus-adopt.timer")
        calls, sysctl = self.fake(enabled={sampler, upgrade}, active={upgrade})
        with patch.object(runner, "sysctl", side_effect=sysctl), \
                patch("agentbus.cli.sampler_service_name", return_value=sampler), \
                patch.object(auto_upgrade, "unit_name", return_value="bus-auto-upgrade"), \
                patch.object(auto_upgrade.core, "PREFIX", return_value="agentbus"):
            self.assertEqual(auto_upgrade.restore_units(), [sampler])
        self.assertIn(("start", "--no-block", sampler), calls)
        self.assertNotIn(("start", "--no-block", upgrade), calls)   # already running
        self.assertNotIn(("start", "--no-block", adopt), calls)     # not enabled: its owner's choice

    def test_reloads_systemd_once_when_late_mount_start_fails(self):
        sampler, upgrade = ("agent-bus-sampler.service", "bus-auto-upgrade.timer")
        calls, sysctl = self.fake(enabled={sampler, upgrade}, active=set(), fail_first_start=True)
        with patch.object(runner, "sysctl", side_effect=sysctl), \
                patch("agentbus.cli.sampler_service_name", return_value=sampler), \
                patch.object(auto_upgrade, "unit_name", return_value="bus-auto-upgrade"), \
                patch.object(auto_upgrade.core, "PREFIX", return_value="other"):
            self.assertEqual(auto_upgrade.restore_units(), [sampler, upgrade])
        self.assertEqual(calls.count(("daemon-reload",)), 1)

    def test_skipped_while_an_upgrade_is_pending(self):
        calls, sysctl = self.fake(enabled={"agent-bus-sampler.service"}, active=set())
        with patch.object(runner, "sysctl", side_effect=sysctl), \
                patch.object(auto_upgrade, "read_state", return_value={"pending": {"build": "x"}}):
            self.assertEqual(auto_upgrade.restore_units(), [])
        self.assertEqual(calls, [])

    def test_skipped_while_the_upgrade_lock_is_held(self):
        calls, sysctl = self.fake(enabled={"agent-bus-sampler.service"}, active=set())

        class Held:            # an upgrade in another process holds the lock exclusively
            def acquire(self):
                return False

        with patch.object(runner, "sysctl", side_effect=sysctl), patch.object(auto_upgrade, "lock", return_value=Held()):
            self.assertEqual(auto_upgrade.restore_units(), [])
        self.assertEqual(calls, [])

    def test_a_prefixed_install_never_touches_the_default_adopt_timer(self):
        calls, sysctl = self.fake(enabled={"bus-adopt.timer"}, active=set())
        with patch.object(runner, "sysctl", side_effect=sysctl), patch.dict("os.environ", {}, clear=False):
            os.environ.pop("AGENT_BUS_TIMER", None)
            auto_upgrade.restore_units()          # the test fixture's abt* prefix
        self.assertFalse(any(c[-1] == "bus-adopt.timer" for c in calls))

    def test_ensure_healthy_runs_on_boot_change_and_throttles_repeat_checks(self):
        build = runner.build_root(core.BIN())
        if os.path.exists(auto_upgrade.health_file()):
            os.unlink(auto_upgrade.health_file())
        with patch.object(runner, "build_root", return_value=build), \
                patch.object(runner, "user_manager_ok", return_value=True), \
                patch.object(auto_upgrade, "restore_units", return_value=["bus-auto-upgrade.timer"]) as restore, \
                patch.object(core, "boot_id", return_value="boot-a"):
            started, spawned = auto_upgrade.ensure_healthy(allow_spawn=False)
            self.assertEqual((started, spawned), (["bus-auto-upgrade.timer"], False))
            self.assertEqual(restore.call_count, 1)
            auto_upgrade.ensure_healthy(allow_spawn=False)
            self.assertEqual(restore.call_count, 1)
        with patch.object(runner, "build_root", return_value=build), \
                patch.object(runner, "user_manager_ok", return_value=True), \
                patch.object(auto_upgrade, "restore_units", return_value=[]) as restore, \
                patch.object(core, "boot_id", return_value="boot-b"):
            auto_upgrade.ensure_healthy(allow_spawn=False)
            self.assertEqual(restore.call_count, 1)

    def test_ensure_healthy_spawns_stale_upgrade_check_with_cooldown(self):
        build = runner.build_root(core.BIN())
        auto_upgrade.unit_dir().mkdir(parents=True, exist_ok=True)
        (auto_upgrade.unit_dir() / f"{auto_upgrade.unit_name()}.service").write_text("[Unit]\n[Service]\n")
        core.write_private(auto_upgrade.state_file(), {
            "manual_build": runner.build_id(build),
            "last_check": time.time() - auto_upgrade.STALE_CHECK_S - 60,
        })
        with patch.object(runner, "build_root", return_value=build), \
                patch.object(runner, "user_manager_ok", return_value=True), \
                patch.object(auto_upgrade, "restore_units", return_value=[]), \
                patch.object(runner, "sysctl", return_value=(0, "", "")) as sysctl:
            _, spawned = auto_upgrade.ensure_healthy(allow_spawn=True)
            self.assertTrue(spawned)
            sysctl.assert_called_once_with("start", "--no-block", f"{auto_upgrade.unit_name()}.service", timeout=3)
            _, spawned_again = auto_upgrade.ensure_healthy(allow_spawn=True)
            self.assertFalse(spawned_again)
            self.assertEqual(sysctl.call_count, 1)

    def test_hung_user_manager_does_not_repeat_probe_on_next_command(self):
        build = runner.build_root(core.BIN())
        core.write_private(auto_upgrade.state_file(), {
            "manual_build": runner.build_id(build),
            "last_check": time.time() - auto_upgrade.STALE_CHECK_S - 60,
        })
        with patch.object(runner, "build_root", return_value=build), \
                patch.object(runner, "user_manager_ok", return_value=False) as um:
            self.assertEqual(auto_upgrade.ensure_healthy(allow_spawn=True), ([], False))
            self.assertEqual(um.call_count, 1)
            self.assertEqual(auto_upgrade.ensure_healthy(allow_spawn=True), ([], False))
            self.assertEqual(um.call_count, 1)

    def test_bootstrap_caches_hung_user_manager_in_timer_needs_refresh(self):
        auto_upgrade.unit_dir().mkdir(parents=True, exist_ok=True)
        (auto_upgrade.unit_dir() / f"{auto_upgrade.unit_name()}.timer").write_text(auto_upgrade.TIMER_SCHEDULE)
        auto_upgrade.settings({"enabled": "on", "timer_interval": ""})
        with patch.object(runner, "user_manager_ok", return_value=False) as um:
            self.assertFalse(auto_upgrade.timer_needs_refresh())
            self.assertFalse(auto_upgrade.timer_needs_refresh())
            self.assertEqual(um.call_count, 1)

    def test_auto_timer_runs_even_when_linger_is_no(self):
        with patch.object(runner, "user_manager_ok", return_value=True), \
                patch.object(auto_upgrade, "linger_status", return_value="no"), \
                patch.object(auto_upgrade, "check", return_value=("no newer release", 0)) as chk:
            self.assertEqual(cli.main(["_auto-upgrade-timer"]), 0)
            self.assertEqual(chk.call_count, 1)

    def test_cli_runs_ensure_healthy_on_user_commands_but_not_doctor(self):
        with patch.object(auto_upgrade, "bootstrap"), \
                patch.object(auto_upgrade, "ensure_healthy") as ensure:
            self.assertEqual(cli.main(["ls"]), 0)
            self.assertEqual(ensure.call_count, 1)
            cli.main(["doctor"])
            self.assertEqual(ensure.call_count, 1)
