"""A reboot can leave the enabled sampler and timers stopped; a supervisor starts them again."""
from unittest.mock import patch

from helpers import BusTest
from agentbus import auto_upgrade, runner


class RestoreUnits(BusTest):
    def fake(self, enabled, active):
        calls = []

        def sysctl(*args, timeout=20):
            calls.append(args)
            verb, name = args[0], args[-1]
            if verb == "is-enabled":
                return 0, ("enabled" if name in enabled else "disabled") + "\n", ""
            if verb == "is-active":
                return 0, ("active" if name in active else "inactive") + "\n", ""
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
            import os
            os.environ.pop("AGENT_BUS_TIMER", None)
            auto_upgrade.restore_units()          # the test fixture's abt* prefix
        self.assertFalse(any(c[-1] == "bus-adopt.timer" for c in calls))
