"""Owner-observed booking release and the mixed-version budget."""
import json
import os
import shutil
import subprocess
import time
import types
from unittest.mock import patch

from helpers import BusTest, REPO, need_systemd, wait_for
from test_bookings import booking, receipt
from agentbus import auto_upgrade, bookings, core, runner


class IdleRelease(BusTest):
    board_settings = dict(min_objection_s=1, default_objection_s=1, budget_gpu_h=96)

    def book(self, board, t):
        with patch.object(time, "time", return_value=t - 120):
            return bookings.publish_booking(board, [0, 1, 2, 3], t, t + 24 * 3600)

    def cards(self):
        return {i: dict(index=i, state="ok", util=0, mem_used=0, procs=[]) for i in range(4)}

    def tick(self, board, t, clock, prior, procs=(), available=True, **telemetry):
        cards = self.cards()
        cards[3].update(procs=procs, **telemetry)
        gpus = list(cards.values())
        return bookings.track_idle(board, dict(gpus=gpus if available else [], boot_id="boot", ended_mono=clock),
                                   prior, t, 30)

    def legacy_evaluators(self):
        for v in range(10, 16):
            tag = f"v2.0.{v}"
            source = subprocess.run(["git", "show", f"{tag}:lib/agentbus/bookings.py"], cwd=REPO,
                                    capture_output=True, text=True)
            if source.returncode:
                self.skipTest("release tags required for legacy compatibility check")
            legacy = types.ModuleType("agentbus.legacy_bookings")
            exec(compile(source.stdout, tag, "exec"), legacy.__dict__)
            yield tag, legacy

    def test_threshold_refund(self):
        t = core.now() + 600
        with core.Board.from_conf() as board:
            self.book(board, t)
            state = self.tick(board, t - 10, 990, {})
            for offset in range(0, 1800, 10):
                state = self.tick(board, t + offset, 1000 + offset, state)
            state = self.tick(board, t + 1799, 2799, state)
            self.assertEqual(bookings.evaluate(board, t + 1799, record=False)[0]["state"], "standing")
            self.tick(board, t + 1800, 2800, state)
            row, = bookings.evaluate(board, t + 1800, record=False)
            self.assertEqual((row["state"], row["end"], row["released_from"]), ("lapsed", t + 1800, t + 86400))
            self.assertEqual(bookings.gpu_hours_in(row, t, t + 86400), 2)
            self.assertFalse(bookings.standing_active_on([row], [3], t + 1800))
            self.assertFalse(row["inherited"])

    def test_six_legacy_evaluators_agree_on_priority_admission_and_charge(self):
        t = core.now() + 600
        cutoff = t + 1800
        with core.Board.from_conf() as board:
            alice = self.book(board, t)
            bob = booking("bob-slot-two", "bob", [0], cutoff + 10, cutoff + 600,
                          objection_s=1, created=t - 70)
            orig, recs = board.bookings_raw, board.receipts
            with patch.object(board, "bookings_raw", side_effect=lambda: [*orig(), bob]), \
                    patch.object(board, "receipts", side_effect=lambda *a, **kw: {**recs(*a, **kw), 2: receipt(2, bob)}):
                initial = {r["id"]: r for r in bookings.evaluate(board, t, record=False)}
                self.assertEqual(initial[bob["id"]]["state"], "conflicting")
                self.assertTrue(bookings.release_idle(board, initial[alice["id"]], cutoff, self.cards(), cutoff))
                with patch.object(time, "time", return_value=cutoff):
                    extra = bookings.publish_booking(board, [0, 1, 2, 3], cutoff + 610, cutoff + 610 + 23 * 3600)
                read_at = cutoff + 60
                probe = dict(start=cutoff + 610, end=cutoff + 610 + 1800, gpus=[0, 1, 2, 3])

                def semantics(module, rows):
                    charge = rows[alice["id"]]
                    budget = [r for r in rows.values() if r["user"] == core.USER
                              and r["state"] in ("pending", "standing", "lapsed")]
                    return (rows[bob["id"]]["state"], rows[bob["id"]]["active"], rows[extra["id"]]["state"],
                            charge["order"], charge["end"], module.gpu_hours_in(charge, t, t + 86400),
                            module.over_budget(budget, probe, board.limits))

                current = {r["id"]: r for r in bookings.evaluate(board, read_at, record=False)}
                expected = semantics(bookings, current)
                self.assertEqual(expected, ("standing", True, "standing", 3, cutoff, 2, False))
                for tag, legacy in self.legacy_evaluators():
                    with self.subTest(tag=tag):
                        old = {r["id"]: r for r in legacy.evaluate(board, read_at, entries=[], record=False)}
                        self.assertEqual(semantics(legacy, old), expected)

    def test_foreign_use_delays_refund_but_all_six_tags_admit_after_no_show(self):
        t = core.now() + 600
        with core.Board.from_conf() as board:
            self.book(board, t)
            state = self.tick(board, t - 10, 990, {})
            for offset in range(0, 1200, 10):
                state = self.tick(board, t + offset, 1000 + offset, state, util=85, mem_used=32768)
            for offset in range(1200, 1820, 10):
                state = self.tick(board, t + offset, 1000 + offset, state)
            rev, = state["clocks"]
            self.assertEqual(state["clocks"][rev], t + 1200)
            for read_at, expected in ((t + 1799, ("standing", True)), (t + 1810, ("lapsed", False))):
                new, = bookings.evaluate(board, read_at, entries=[], record=False)
                self.assertEqual((new["state"], new["active"]), expected)
                self.assertEqual(new["end"], t + 86400)
                for tag, legacy in self.legacy_evaluators():
                    with self.subTest(tag=tag, read_at=read_at):
                        old, = legacy.evaluate(board, read_at, entries=[], record=False)
                        self.assertEqual((old["state"], old["active"]), expected)
                        self.assertEqual(bookings.standing_active_on([new], [3], read_at),
                                         [new] if legacy.standing_active_on([old], [3], read_at) else [])
            self.assertEqual(runner.classify(board, [new], [3], None, t + 1810)[0], "backfill")
            self.assertIn("runs as backfill", runner.classify(board, [new], [3], new["id"], t + 1810)[2])
            state = self.tick(board, t + 1820, 2820, state)
            for offset in range(1830, 3010, 10):
                state = self.tick(board, t + offset, 1000 + offset, state)
            released, = bookings.evaluate(board, t + 3000, entries=[], record=False)
            self.assertEqual((released["state"], released["end"]), ("lapsed", t + 3000))

    def test_launch_lock_contention_keeps_original_refund_cutoff(self):
        t = core.now() + 600
        with core.Board.from_conf() as board:
            self.book(board, t)
            at = t + 1800
            row, = bookings.evaluate(board, at, record=False)
            state = dict(boot="boot", clock=2790, t=at - 10, clocks={row["revision"]: t})
            with patch.object(auto_upgrade, "lock") as lock:
                lock.return_value.acquire.return_value = False
                state = self.tick(board, at, 2800, state)
            self.assertEqual(state["clocks"], {row["revision"]: t})
            still_booked, = bookings.evaluate(board, at, entries=[], record=False)
            self.assertEqual((still_booked["state"], still_booked["end"]), ("lapsed", t + 86400))
            state = self.tick(board, at + 10, 2810, state)
            released, = bookings.evaluate(board, at + 10, entries=[], record=False)
            self.assertFalse(state["clocks"])
            self.assertEqual((released["state"], released["end"]), ("lapsed", at))
            self.assertEqual(bookings.gpu_hours_in(released, t, t + 86400), 2)

    def test_preserve_charge_when_competing_notice_overlaps_used_prefix(self):
        t = core.now() + 600
        with core.Board.from_conf() as board:
            alice = self.book(board, t)
            bob = booking("bob-early", "bob", [0], t + 60, t + 3600, objection_s=1, created=t - 70)
            orig, recs = board.bookings_raw, board.receipts
            with patch.object(board, "bookings_raw", side_effect=lambda: [*orig(), bob]), \
                    patch.object(board, "receipts", side_effect=lambda *a, **kw: {**recs(*a, **kw), 2: receipt(2, bob)}):
                rows = {r["id"]: r for r in bookings.evaluate(board, t + 1800, record=False)}
                self.assertFalse(bookings.release_idle(board, rows[alice["id"]], t + 1800, self.cards(), t + 1800))
                rows = {r["id"]: r for r in bookings.evaluate(board, t + 1800, record=False)}
                self.assertTrue(rows[alice["id"]]["active"])

    def test_owner_process_and_live_entry_reset_clock_missing_coverage_restarts_it(self):
        t = core.now() + 600
        with core.Board.from_conf() as board:
            self.book(board, t)
            state = self.tick(board, t, 1000, {})
            for offset in range(10, 1700, 10):
                state = self.tick(board, t + offset, 1000 + offset, state)
            state = self.tick(board, t + 1700, 2700, state, (dict(uid=core.UID),))
            self.assertFalse(state["clocks"])
            self.assertEqual(len(board.arrivals()), 1)
            state = self.tick(board, t + 1710, 2710, state)
            self.assertEqual(list(state["clocks"].values()), [t + 1710])
            live = dict(user=core.USER, occupancy="live", gpus=[1])
            with patch.object(bookings, "entries_with_occupancy", return_value=[live]):
                state = self.tick(board, t + 1720, 2720, state)
            self.assertFalse(state["clocks"])
            with patch.object(bookings, "entries_with_occupancy", return_value=[dict(live, occupancy="unknown")]):
                state = self.tick(board, t + 1730, 2730, state)
            self.assertEqual(list(state["clocks"].values()), [t + 1730])
            state = self.tick(board, t + 1740, 2740, state, available=False)
            self.assertFalse(state["clocks"])
            state = self.tick(board, t + 3600, 4600, state)
            self.assertEqual(list(state["clocks"].values()), [t + 3600])
            self.assertEqual(bookings.evaluate(board, t + 3600, record=False)[0]["state"], "standing")

    def test_release_requires_ownership_current_revision_and_a_receipt(self):
        t = core.now() + 600
        with core.Board.from_conf() as board:
            self.book(board, t)
            row, = bookings.evaluate(board, t + 1800, record=False)
            with patch.object(core, "UID", core.UID + 1):
                self.assertFalse(bookings.release_idle(board, row, t + 1800, self.cards(), t + 1800))
            self.assertFalse(bookings.release_idle(board, dict(row, revision="f" * 64), t + 1800, self.cards(), t + 1800))
            with patch.object(bookings, "claim_receipt", side_effect=core.Refused("receipt block unavailable")):
                with self.assertRaises(core.Refused):
                    bookings.release_idle(board, row, t + 1800, self.cards(), t + 1800)
            self.assertEqual(bookings.evaluate(board, t + 1800, record=False)[0]["end"], row["end"])
            saved = board.receipts()
            forged = {slot: dict(r, user="another") for slot, r in saved.items()}
            self.assertEqual(bookings.evaluate(board, t + 1800, receipts=forged, record=False)[0]["state"],
                             "unpublished")


    def test_each_unproven_sample_resets_all_booked_cards(self):
        t = core.now() + 600
        with core.Board.from_conf() as board:
            self.book(board, t)
            at = t + 1800
            state = dict(boot="boot", clock=2790, t=at - 10, clocks={
                bookings.evaluate(board, at, record=False)[0]["revision"]: t})
            for telemetry in (dict(util=85, mem_used=32768), dict(util=0, mem_used=32768),
                              dict(util=None), dict(mem_used=None), dict(state="unknown"),
                              dict(procs=(dict(uid=None, mem=0, exited=True),))):
                with self.subTest(telemetry=telemetry):
                    self.assertFalse(self.tick(board, at, 2800, state, **telemetry)["clocks"])
                    self.assertTrue(bookings.evaluate(board, at, record=False)[0]["active"])
            cards = self.cards()
            cards[3].update(mem_used=32768 + 32, procs=[dict(uid=core.UID + 1, mem=32768)])
            other = dict(user="bob", occupancy="live", gpus=[3])
            with patch.object(core, "owner_name", return_value="bob"):
                self.assertTrue(bookings.idle_cards([0, 1, 2, 3], cards, [other]))
                self.assertFalse(bookings.idle_cards([0, 1, 2, 3], cards, [dict(other, gpus=[2])]))
                cards[3]["util"] = 1
                self.assertFalse(bookings.idle_cards([0, 1, 2, 3], cards, [other]))

    def test_final_check_rereads_owner_entries_and_private_admissions(self):
        t = core.now() + 600
        with core.Board.from_conf() as board:
            self.book(board, t)
            at = t + 1800
            row, = bookings.evaluate(board, at, record=False)
            state = dict(boot="boot", clock=2790, t=at - 10, clocks={row["revision"]: t})
            with patch.object(bookings, "entries_with_occupancy",
                              side_effect=[[], [dict(user=core.USER, occupancy="live", gpus=[1])]]):
                self.assertFalse(self.tick(board, at, 2800, state)["clocks"])
            core.write_private(runner.state_path(f"{core.USER}-starting"),
                               dict(board=board.pin_fields(), host=core.HOST, state="starting", gpus=[1]))
            self.assertFalse(bookings.release_idle(board, row, at, self.cards(), at))
            self.assertTrue(bookings.evaluate(board, at, record=False)[0]["active"])


@need_systemd
class IdleReleaseSystemd(BusTest):
    board_settings = dict(min_objection_s=1, default_objection_s=1, lapse_s=6, budget_gpu_h=1)

    def read_booking(self, bid):
        return next(b for b in self.bus_json("cal", "--all", "--json")["bookings"] if b["id"] == bid)

    def test_simulated_idle_release_allows_backfill_and_refunds(self):
        t = core.now() + 3
        row = self.bus_json("book", "--gpus", "0", "--from", str(t), "--to", str(t + 3600), "--json")
        wait_for(lambda: self.read_booking(row["id"])["active"], 10, what="standing and active")
        attempted = self.bus("run", "--gpus", "0", "--detach", "--", "sleep 300")
        self.assertNotEqual(attempted.returncode, 0)
        self.assertIn("standing booking", attempted.stderr)
        release = wait_for(lambda: (b if (b := self.read_booking(row["id"])).get("released_from") else None), 20,
                           what="sampler's idle release")
        self.assertEqual(release["end"], t + 6)
        after = self.bus("run", "--gpus", "0", "--scheduled", row["id"], "--detach", "--", "sleep 300")
        self.assertNotEqual(after.returncode, 0)
        self.assertIn("was released", after.stderr)
        d = self.start("sleep 300", "0")
        self.wait_state(d["id"], "running", 20)
        next_row = self.bus_json("book", "--gpus", "0", "--from", str(t + 100), "--to", str(t + 3600), "--json")
        self.assertEqual(next_row["state"], "pending")

    def pause_launch(self, gpu, *booking_args):
        marker, go = self.tmp / "launch-blocked", self.tmp / "resume-launch"
        wrapper = self.tmp / "systemd-run"
        real = shutil.which("systemd-run")
        wrapper.write_text(f"""#!/bin/sh
case "$*" in
  *-main.service*)
    touch "{marker}"
    while [ ! -e "{go}" ]; do sleep 0.1; done
    ;;
esac
exec "{real}" "$@"
""")
        wrapper.chmod(0o700)
        env = dict(self.env, PATH=str(self.tmp) + os.pathsep + self.env["PATH"])
        p = self.bg("run", "--gpus", str(gpu), *booking_args, "--detach", "--", "sleep 300", env=env)
        return p, marker, go

    def test_slow_scheduled_start_keeps_original_booking_charge(self):
        t = core.now() + 3
        row = self.bus_json("book", "--gpus", "0-1", "--from", str(t), "--to", str(t + 1800), "--json")
        p, marker, go = self.pause_launch(1, "--scheduled", row["id"])
        try:
            wait_for(marker.exists, 10, what="scheduled launcher waiting before systemd")
            wait_for(lambda: core.now() > t + 7, 15, what="past the idle cutoff")
            before = self.read_booking(row["id"])
            self.assertEqual((before["state"], before["end"]), ("lapsed", t + 1800))
            self.assertIsNone(before.get("released_from"))
            self.assertFalse(list((self.root / "agents").glob("*.json")))
        finally:
            go.touch()
        out, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 0, err)
        rid = json.loads(out)["id"]
        self.wait_state(rid, "running", 15)
        wait_for(self.entry_file(rid).exists, 10, what="live owner entry")
        self.assertEqual(self.read_booking(row["id"])["end"], t + 1800)

    def test_unrelated_launch_at_cutoff_keeps_original_refund(self):
        t = core.now() + 3
        row = self.bus_json("book", "--gpus", "0", "--from", str(t), "--to", str(t + 3600), "--json")
        p, marker, go = self.pause_launch(1)
        try:
            wait_for(marker.exists, 10, what="unrelated launch holding admission lock")
            wait_for(lambda: core.now() > t + 7, 15, what="past the idle cutoff")
            self.assertEqual(self.read_booking(row["id"])["end"], t + 3600)
        finally:
            go.touch()
        out, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 0, err)
        wait_for(self.entry_file(json.loads(out)["id"]).exists, 10, what="unrelated owner entry")
        released = wait_for(lambda: (b if (b := self.read_booking(row["id"])).get("released_from") else None), 15,
                            what="refund after admission lock is free")
        self.assertEqual(released["end"], t + 6)
