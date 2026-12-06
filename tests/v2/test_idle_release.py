"""Owner-observed booking release and the mixed-version budget."""
import subprocess
import time
import types
from unittest.mock import patch

from helpers import BusTest, REPO, need_systemd, wait_for
from agentbus import bookings, core


class IdleRelease(BusTest):
    board_settings = dict(min_objection_s=1, default_objection_s=1, budget_gpu_h=96)

    def book(self, board, t):
        with patch.object(time, "time", return_value=t - 120):
            return bookings.publish_booking(board, [0, 1, 2, 3], t, t + 24 * 3600)

    def tick(self, board, t, clock, state, procs=(), available=True):
        gpus = [dict(index=i, state="ok", other=[], procs=procs if i == 3 else []) for i in range(4)]
        return bookings.track_idle(board, dict(gpus=gpus if available else [], boot_id="boot", ended_mono=clock),
                                   state, t, 30)

    def test_threshold_refund_and_real_legacy_readers(self):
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
            expected = dict(start=t + 1810, end=t + 1810 + 23 * 3600, gpus=[0, 1, 2, 3])
            # All six versions load their actual booking code against the same on-disk board.
            for patch_version in range(10, 16):
                tag = f"v2.0.{patch_version}"
                with self.subTest(tag=tag):
                    source = subprocess.run(["git", "show", f"{tag}:lib/agentbus/bookings.py"], cwd=REPO,
                                            capture_output=True, text=True)
                    if source.returncode:
                        self.skipTest("release tags required for legacy compatibility check")
                    legacy = types.ModuleType("agentbus.legacy_bookings")
                    exec(compile(source.stdout, tag, "exec"), legacy.__dict__)
                    old, = legacy.evaluate(board, t + 1800, entries=[], record=False)
                    self.assertEqual(old["end"], t + 1800)
                    self.assertFalse(legacy.standing_active_on([old], [3], t + 1800))
                    self.assertFalse(legacy.over_budget([old], expected, board.limits))
                    self.assertTrue(legacy.over_budget([dict(old, end=t + 86400)], expected, board.limits))
            with patch.object(time, "time", return_value=t + 1800):
                admitted = bookings.publish_booking(board, **expected)
            rows = {r["id"]: r for r in bookings.evaluate(board, t + 1810, record=False)}
            self.assertNotEqual(rows[admitted["id"]]["state"], "over-budget")
            old_rows = {r["id"]: r for r in legacy.evaluate(board, t + 1810, entries=[], record=False)}
            self.assertNotEqual(old_rows[admitted["id"]]["state"], "over-budget")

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
            state = self.tick(board, t + 1710, 2710, state, (dict(uid=core.UID + 1),))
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
                self.assertFalse(bookings.release_idle(board, row, t + 1800))
            self.assertFalse(bookings.release_idle(board, dict(row, revision="f" * 64), t + 1800))
            with patch.object(bookings, "claim_receipt", side_effect=core.Refused("receipt block unavailable")):
                with self.assertRaises(core.Refused):
                    bookings.release_idle(board, row, t + 1800)
            self.assertEqual(bookings.evaluate(board, t + 1800, record=False)[0]["end"], row["end"])
            saved = board.receipts()
            forged = {slot: dict(r, user="another") for slot, r in saved.items()}
            self.assertEqual(bookings.evaluate(board, t + 1800, receipts=forged, record=False)[0]["state"],
                             "unpublished")


@need_systemd
class IdleReleaseSystemd(BusTest):
    board_settings = dict(min_objection_s=1, default_objection_s=1, lapse_s=6, budget_gpu_h=1)

    def test_simulated_idle_release_allows_backfill_and_refunds(self):
        t = core.now() + 3
        row = self.bus_json("book", "--gpus", "0", "--from", str(t), "--to", str(t + 3600), "--json")
        def read_booking():
            return next(b for b in self.bus_json("cal", "--all", "--json")["bookings"] if b["id"] == row["id"])

        wait_for(lambda: read_booking()["active"], 10, what="standing and active")
        attempted = self.bus("run", "--gpus", "0", "--detach", "--", "sleep 300")
        self.assertNotEqual(attempted.returncode, 0)
        self.assertIn("standing booking", attempted.stderr)
        release = wait_for(lambda: (b if (b := read_booking())["state"] == "lapsed" else None), 20,
                           what="sampler's idle release")
        self.assertEqual(release["end"], t + 6)
        d = self.start("sleep 300", "0")
        self.wait_state(d["id"], "running", 20)
        next_row = self.bus_json("book", "--gpus", "0", "--from", str(t + 100), "--to", str(t + 3600), "--json")
        self.assertEqual(next_row["state"], "pending")
