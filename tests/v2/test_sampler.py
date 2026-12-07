"""Shared GPU snapshots and the release/handoff freshness contract."""

import json
import multiprocessing
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from helpers import BusTest
from agentbus import auto_upgrade, core, page, runner, sampler, sampler_rollout


class SharedSampler(BusTest):
    def snapshot_path(self):
        return Path(self.env["AGENT_BUS_SAMPLE_DIR"], "gpus.json")

    def test_private_atomic_snapshot_and_singleton(self):
        first = self.wait_sample()
        path = self.snapshot_path()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(first["boot_id"], core.boot_id())
        self.assertEqual(first["source"], "nvidia-smi")
        self.assertEqual(first["pid"], self.sampler_proc.pid)
        self.assertLess(first["started_mono"], first["ended_mono"])
        self.bus("sampler", check=True, timeout=3)
        self.assertEqual(self.wait_sample(first["started_mono"])["pid"], first["pid"])
        with path.open() as opened:
            original = json.load(opened)
            written = self.wait_sample(original["started_mono"])
            self.assertGreater(written["seq"], original["seq"])
            opened.seek(0)
            self.assertEqual(json.load(opened), original)
        self.assertEqual(list(path.parent.glob(".gpus.json.*")), [])

    def test_sweep_records_identity_and_vanished_pid(self):
        self.set_gpus(apps=[(0, 999), (0, 1000)])
        with mock.patch.object(core, "proc_ticks", side_effect=lambda pid: None if pid == 999 else 4):
            with mock.patch.object(core, "proc_owner", side_effect=lambda pid: (None, "gone") if pid == 999 else (None, "error")), \
                 mock.patch.object(sampler, "pid_exited", side_effect=lambda pid: pid == 999):
                procs = sampler.index(sampler.capture(5))[0]["procs"]
        self.assertEqual({p["pid"]: p["start_ticks"] for p in procs}, {999: None, 1000: 4})
        self.assertEqual({p["pid"]: p["exited"] for p in procs}, {999: True, 1000: False})

    def test_stopping_board_entry_warns_only_with_all_gpus_empty_for_the_reading(self):
        now = core.now()
        card = dict(index=0, state="ok", procs=[], other=[], util=0, mem_used=7)
        sample = dict(gpus=[card])
        entry = dict(id="owner-run", user="owner", gpus=[0], state="stopping", started=now - 2000,
                     _mtime=now, stopping_since=now - 901)
        self.assertEqual(sampler.stalled_releases([entry], sample, now),
                         [dict(id="owner-run", user="owner", gpus=[0], seconds=901)])
        legacy = dict(entry, stopping_since=None, _mtime=now - 901)
        self.assertEqual(sampler.stalled_releases([legacy], sample, now),
                         sampler.stalled_releases([entry], sample, now))
        for ignored in (dict(entry, stopping_since=now - 900), dict(entry, state="running"),
                        dict(entry, gpus=[0, 1])):
            self.assertEqual(sampler.stalled_releases([ignored], sample, now), [])
        for reading in (None, *(dict(gpus=[dict(card, **change)]) for change in
                                (dict(state="unknown"), dict(procs=[{}]), dict(util=1), dict(mem_used=257)))):
            self.assertEqual(sampler.stalled_releases([entry], reading, now), [])

    def test_stalled_release_appears_on_board_and_owner_doctor(self):
        now = core.now()
        rid = core.new_id("stalled-release")
        entry = dict(schema=core.SCHEMA, id=rid, user=core.USER, gpus=[0], state="stopping",
                     host=core.HOST, booking=None, run="a" * 32, started=now - 2000, until=now - 1,
                     kind="other", exclusive=False, stopping_since=now - 901, **{"class": "backfill"})
        self.entry_file(rid).write_text(json.dumps(entry))
        data = page.collect(core.load_conf())
        self.assertIn("stopping for 15 min with empty GPUs 0", page.render(data))
        rows = page.public_feed(data)["stalled_releases"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0]), {"user", "gpus", "seconds"})
        self.assertEqual(rows[0]["gpus"], [0])
        doctor = self.bus("doctor", "--json")
        self.assertEqual(doctor.returncode, 1, doctor.stderr)
        checks = json.loads(doctor.stdout)["checks"]
        stalled = [check for check in checks if check["check"] == "stalled release"]
        self.assertEqual(stalled, [dict(check="stalled release", ok=False,
                                        detail=f"{rid} stopping for 15 min with empty GPUs 0")])

    def test_interrupted_fallback_trial_releases_writer(self):
        self.sampler_proc.terminate()
        self.sampler_proc.wait(timeout=5)
        self.snapshot_path().unlink()
        script = """
import os
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent.parent / "lib"))
from agentbus import auto_upgrade, cli, sampler_rollout
with auto_upgrade.lock():
    def interrupt(bus, count, **kwargs):
        from agentbus import sampler
        started = sampler.mono()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            sample = sampler.read()
            if sample and sample["started_mono"] >= started - 1:
                nonce = auto_upgrade.read_state()["pending"]["fallback_trial"]
                assert sampler_rollout.fallback_receipt(nonce).exists()
                os._exit(71)
            time.sleep(0.05)
        raise AssertionError("trial writer never published")
    cli.require_sampler = interrupt
    cli.manual_cutover(str(Path(sys.argv[1]).parent.parent), 8)
"""
        build_bus = os.path.realpath(self.entry_point())
        result = subprocess.run([sys.executable, "-IB", "-", build_bus], input=script, text=True,
                                capture_output=True, env=dict(self.env, AGENT_BUS_SYSTEMD="off"), timeout=15)
        self.assertEqual(result.returncode, 71, result.stderr)
        pending = auto_upgrade.read_state()["pending"]
        with auto_upgrade.lock():
            auto_upgrade.settle(lambda build: auto_upgrade.link_to_build(core.BIN(), build))
        self.assertFalse(sampler_rollout.fallback_receipt(pending["fallback_trial"]).exists())
        self.assertNotIn("pending", auto_upgrade.read_state())
        fd = sampler._lock()
        self.assertIsNotNone(fd)
        os.close(fd)

    def test_trial_publishes_snapshots_before_booking_updates_are_enabled(self):
        sample = self.wait_sample()
        self.sampler_proc.terminate()
        self.sampler_proc.wait(timeout=5)
        build = runner.installed_build()
        state = auto_upgrade.read_state()
        state.pop("manual_build", None)
        state["pending"] = dict(build=build)
        core.write_private(auto_upgrade.state_file(), state)
        idle = self.snapshot_path().with_name("booking-idle.json")
        idle.unlink(missing_ok=True)
        self.sampler_proc = self.bg("sampler")  # systemd can restart the trial after removing its drop-in
        trial = self.wait_sample(sample["started_mono"])
        self.wait_sample(trial["started_mono"])
        self.assertEqual(trial["pid"], self.sampler_proc.pid)
        self.assertFalse(idle.exists())
        state.pop("pending")
        state["upgrades"] = [dict(build=build)]
        core.write_private(auto_upgrade.state_file(), state)
        published = self.wait_sample(sampler.mono())
        self.wait_sample(published["started_mono"])
        self.assertTrue(idle.exists())

    def test_waits_on_precheck_reboot_stale_missing_and_mig(self):
        sample = self.wait_sample()
        state = dict(gpus=[0, 1])
        sampler.begin_check(state)
        self.assertIn("started after", sampler.qualifying(state, sample)[1])
        sample = self.wait_sample(state["check_started_mono"])
        self.assertIsNone(sampler.qualifying(state, sample)[1])
        for invalid, reason in (
            (dict(sample, boot_id="different"), "different boot"),
            (dict(sample, ended_mono=sampler.mono() - 31), "stale"),
            (dict(sample, gpus=sample["gpus"][:1]), "not identified"),
            (dict(sample, gpus=[dict(sample["gpus"][0], uuid="GPU-replaced"), *sample["gpus"][1:]]), "UUIDs changed"),
        ):
            self.assertIn(reason, sampler.qualifying(state, invalid)[1])
        spec = json.loads(self.gpus_file.read_text())
        for mig in ("Enabled", "[N/A]", "invalid"):
            with self.subTest(mig=mig):
                spec["gpus"][0]["mig"] = mig
                self.gpus_file.write_text(json.dumps(spec))
                invalid = self.wait_sample(sampler.mono())
                self.assertIn("state unknown", sampler.qualifying(state, invalid)[1])

    def test_check_survives_restart_and_restarts_after_last_entry_leaves(self):
        sup = runner.Supervisor(f"{core.USER}-x-sampler")
        sup.s = dict(id=sup.rid, gpus=[0])
        entry = dict(id="another-run", gpus=[0], user=core.USER, state="running")
        sup.prepare_gpu_check([entry])
        start = sup.s["check_started_mono"]
        old = self.wait_sample(start)
        resumed = runner.Supervisor(sup.rid)
        resumed.s = runner.load_state(sup.rid)
        resumed.prepare_gpu_check([entry])
        self.assertEqual(resumed.s["check_started_mono"], start)
        resumed.prepare_gpu_check([])
        self.assertGreater(resumed.s["check_started_mono"], old["started_mono"])
        self.assertIn("started after", runner.handoff_waits([], resumed.s, old)[0])
        self.assertEqual(runner.handoff_waits([], resumed.s, self.wait_sample(resumed.s["check_started_mono"])), [])

    def test_new_entry_in_final_board_read_keeps_exclusive_job_waiting(self):
        sup = runner.Supervisor(f"{core.USER}-x-sampler")
        sup.s = dict(id=sup.rid, gpus=[0], state="waiting-handoff")
        sup.prepare_gpu_check([])
        self.wait_sample(sup.s["check_started_mono"])
        entry = dict(id="late-entry", gpus=[0], user=core.USER, state="running")
        with core.Board(str(self.root)) as board, mock.patch.object(runner, "handoff_entries", return_value=[entry]), \
             mock.patch.object(sup, "start_main") as launch:
            sup.try_handoff(board, [])
            launch.assert_not_called()
        self.assertEqual(sup.s["state"], "waiting-handoff")
        self.assertIn("late-entry", sup.s["handoff_waits"][0])

    def test_replaced_sample_during_final_board_read_keeps_handoff_waiting(self):
        sup = runner.Supervisor(f"{core.USER}-x-sampler")
        sup.s = dict(id=sup.rid, gpus=[0], state="waiting-handoff")
        sup.prepare_gpu_check([])
        first = self.wait_sample(sup.s["check_started_mono"])
        replacement = dict(first, seq=first["seq"] + 1, failed=True)
        with core.Board(str(self.root)) as board, mock.patch.object(sampler, "read", side_effect=[first, replacement]), \
             mock.patch.object(sup, "start_main") as launch:
            sup.try_handoff(board, [])
            launch.assert_not_called()
        self.assertIn("sample changed", sup.s["handoff_waits"][0])

    def test_replaced_sample_during_release_verification_keeps_claim(self):
        sup = runner.Supervisor(f"{core.USER}-x-sampler")
        sup.s = dict(id=sup.rid, gpus=[0], state="stopping", mode="fallback")
        sup.prepare_gpu_check([])
        first = self.wait_sample(sup.s["check_started_mono"])
        busy = dict(first["gpus"][0], unattributed_mb=2049)
        replacement = dict(first, seq=first["seq"] + 1, gpus=[busy])
        with mock.patch.object(sup, "group_state", return_value="gone"), \
             mock.patch.object(sampler, "read", side_effect=[first, replacement]):
            released, remains = sup.verify()
        self.assertFalse(released)
        self.assertIn("sample changed", remains[0])
        self.assertEqual(sup.s["state"], "stopping")

    def test_direct_reads_only_before_first_publication(self):
        sample = self.wait_sample()
        path = self.snapshot_path()
        self.sampler_proc.terminate()
        self.sampler_proc.wait(timeout=5)
        path.unlink()
        with mock.patch.object(sampler, "capture", return_value=sample) as capture:
            self.assertTrue(sampler.read_or_direct()["direct"])
            core.write_private(str(path), dict(sample, ended_mono=sampler.mono() - 31))
            self.assertIsNone(sampler.read_or_direct())
            capture.assert_called_once_with(0)

    def test_progress_alarm_releases_a_wedged_writer_lock(self):
        def wedge(_seq):
            time.sleep(30)

        path = str(self.tmp / "wedged")
        with mock.patch.dict(os.environ, AGENT_BUS_SAMPLE_DIR=path), \
             mock.patch.object(sampler, "WATCHDOG_S", 1), mock.patch.object(sampler, "capture", side_effect=wedge):
            worker = multiprocessing.get_context("fork").Process(target=sampler.run)
            worker.start()
            try:
                worker.join(timeout=5)
                self.assertEqual(worker.exitcode, -signal.SIGALRM)
                fd = sampler._lock()
                self.assertIsNotNone(fd)
                os.close(fd)
            finally:
                if worker.is_alive():
                    worker.kill()
                worker.join(timeout=5)

    def test_fallback_guard_restarts_a_stalled_writer(self):
        path = str(self.tmp / "guard")
        with mock.patch.dict(os.environ, self.env, clear=True), \
             mock.patch.dict(os.environ, AGENT_BUS_SAMPLE_DIR=path), \
             mock.patch.object(sampler, "WATCHDOG_S", 2):
            fd = sampler._lock()
            guard = multiprocessing.get_context("fork").Process(target=sampler.guard, args=(self.entry_point(), fd))
            guard.start()
            os.close(fd)
            try:
                first = self.wait_sample()
                os.kill(first["pid"], signal.SIGSTOP)
                latest = self.wait_sample(sampler.mono() + 0.1)
                self.assertNotEqual(latest["pid"], first["pid"])
            finally:
                guard.terminate()
                guard.join(timeout=5)
                self.assertFalse(guard.is_alive())

    def test_margin_and_reader_paths_share_the_same_rules(self):
        state = dict(id=f"{core.USER}-x-sampler", gpus=[0, 1])
        sampler.begin_check(state)
        sample = self.wait_sample(state["check_started_mono"])
        conf = core.load_conf()
        with mock.patch.object(sampler, "_smi", side_effect=AssertionError("reader queried the driver")), \
             mock.patch.object(sampler, "read", return_value=sample):
            gpu = sample["gpus"][0]
            for source in ("nvidia-smi", "nvml"):
                sample["source"] = source
                for mb, other, clear in ((2048, [], True), (2049, [], False), (512, [{"pid": 7}], False)):
                    with self.subTest(mb=mb, other=other, source=source):
                        gpu.update(mem_used=mb, unattributed_mb=mb, other=other)
                        result = runner.gpu_release_check(state["id"], state["gpus"])
                        self.assertEqual(result[0], clear)
                        self.assertEqual(not runner.handoff_waits([], state, sample), clear)
                        data = page.collect(conf, history=False)
                        self.assertEqual(page.public_feed(data)["gpus"][0]["unattributed"], not clear)

    def test_sampler_failure_invalidates_previous_sample_and_stale_readers_fail_closed(self):
        self.set_gpus(fail=True)
        sample = self.wait_sample(sampler.mono())
        self.assertTrue(sample["failed"])
        state = dict(id=f"{core.USER}-x-sampler", gpus=[0])
        self.assertFalse(runner.gpu_release_check(state["id"], state["gpus"])[0])
        self.assertTrue(runner.handoff_waits([], state, sample))
        self.sampler_proc.terminate()
        self.sampler_proc.wait(timeout=5)
        with mock.patch.object(sampler, "mono", return_value=sample["ended_mono"] + 31):
            self.assertIsNone(sampler.read())
            data = page.collect(core.load_conf(), history=False)
            self.assertTrue(all(not g["available"] for g in data["gpus"]))
            self.assertFalse(runner.gpu_release_check(state["id"], state["gpus"])[0])
            self.assertTrue(runner.handoff_waits([], state, {}))
