"""Board-owner guard preserves started booking hours in .move-origin when a legacy client deletes the file."""
import hashlib
import json
import sys
import time
from pathlib import Path
from unittest.mock import patch

from helpers import REPO, BusTest
from agentbus import bookings as bk
from agentbus import core, move

sys.path.insert(0, str(REPO / "tools"))
import board_unbook_guard as guard_mod  # noqa: E402


class UnbookGuardTests(BusTest):
    board_settings = dict(min_objection_s=1, default_objection_s=2, lapse_s=1800,
                          budget_gpu_h=4.0, budget_span_s=7 * 86400)

    def seed_origin(self, board_path=None):
        path = board_path or self.root
        (path / core.MOVE_ORIGIN).write_text(json.dumps({"source": {"path": "/old"}, "usage": {}}))

    def test_legacy_unbook_of_started_booking_is_charged_to_move_origin(self):
        self.seed_origin()
        t0 = core.now()
        with core.Board(str(self.root)).lease() as b:
            res = bk.publish_booking(b, [0, 1], t0 + 1, t0 + 2 * 3600 + 1, 1, "other", "started")
        guard = guard_mod.UnbookGuard(str(self.root))
        self.assertEqual(guard.step(t0 + 10), [])
        t_unbook = t0 + 3601
        (self.root / "bookings" / f"{res['id']}.json").unlink()
        recorded = guard.step(t_unbook)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0][0], res["id"])
        with core.Board(str(self.root)).lease() as b:
            prev = bk.previous_usage(b, t_unbook, core.USER)
            self.assertEqual(len(prev), 1)
            self.assertEqual((prev[0]["start"], prev[0]["end"], len(prev[0]["gpus"])), (t0 + 1, t_unbook, 2))
            self.assertEqual(b.origin.get("source"), {"path": "/old"})
            self.assertEqual((self.root / core.MOVE_ORIGIN).stat().st_mode & 0o777, 0o644)
            with patch.object(time, "time", return_value=t_unbook + 5), self.assertRaises(core.Refused):
                bk.publish_booking(b, [2], t_unbook + 10, t_unbook + 3 * 3600 + 10, 1, "other", "over")
            with patch.object(time, "time", return_value=t_unbook + 6):
                ok = bk.publish_booking(b, [2], t_unbook + 10, t_unbook + 2 * 3600 + 10, 1, "other", "fits")
            self.assertTrue(ok["id"])

    def test_crash_after_replace_before_save_does_not_duplicate_charge(self):
        self.seed_origin()
        t0 = core.now()
        with core.Board(str(self.root)).lease() as b:
            res = bk.publish_booking(b, [0], t0 + 1, t0 + 7200 + 1, 1, "other", "dup")
        guard = guard_mod.UnbookGuard(str(self.root))
        guard.step(t0 + 10)
        (self.root / "bookings" / f"{res['id']}.json").unlink()
        with patch.object(guard, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            guard.step(t0 + 100)
        # Restart from the pre-crash private state: .move-origin already records guard_charged.
        restarted = guard_mod.UnbookGuard(str(self.root))
        self.assertEqual(restarted.step(t0 + 120), [])
        with core.Board(str(self.root)).lease() as b:
            prev = bk.previous_usage(b, t0 + 120, core.USER)
            self.assertEqual(len(prev), 1)
            self.assertEqual(prev[0]["end"], t0 + 100)

    def test_v2018_unbook_future_removal_and_objected_booking_are_not_charged(self):
        self.seed_origin()
        t0 = core.now()
        with core.Board(str(self.root)).lease() as b:
            started = bk.publish_booking(b, [0], t0 + 1, t0 + 3600 + 1, 1, "other", "v18")
            future = bk.publish_booking(b, [1], t0 + 7200, t0 + 10800, 1, "other", "future")
            objected = bk.publish_booking(b, [2], t0 + 1, t0 + 3600 + 1, 10, "other", "obj")
        guard = guard_mod.UnbookGuard(str(self.root))
        guard.step(t0 + 10)
        (self.root / "bookings" / f"{future['id']}.json").unlink()
        with patch.object(time, "time", return_value=t0 + 60), core.Board(str(self.root)).lease() as b:
            self.assertEqual(bk.unbook(b, started["id"]), "ended")
        oid = "obj-test-1"
        (self.root / "bookings" / f"{objected['id']}.json").unlink()
        fake_obj = [{"id": oid, "booking": objected["id"], "booking_revision": objected["revision"],
                     "user": "otheruser", "reason": "overlap", "created": t0 + 2,
                     "_sha": hashlib.sha256(b"x").hexdigest()}]
        fake_recs = {999: {"slot": 999, "kind": "objection", "id": oid,
                           "revision": fake_obj[0]["_sha"], "user": "otheruser", "created": t0 + 2}}
        with patch.object(core.Board, "objections", return_value=fake_obj), \
                patch.object(core.Board, "receipts", return_value=fake_recs):
            self.assertEqual(guard.step(t0 + 60), [])
        with core.Board(str(self.root)).lease() as b:
            self.assertEqual(bk.previous_usage(b, t0 + 60, core.USER), [])

    def test_missing_or_corrupt_origin_refuses_and_move_resets_snapshot(self):
        t0 = core.now()
        with core.Board(str(self.root)).lease() as b:
            res = bk.publish_booking(b, [0], t0 + 1, t0 + 3600 + 1, 1, "other", "unmoved")
        guard = guard_mod.UnbookGuard(str(self.root))
        guard.step(t0 + 10)
        (self.root / "bookings" / f"{res['id']}.json").unlink()
        with self.assertRaises(core.Refused):
            guard.step(t0 + 60)
        self.assertFalse((self.root / core.MOVE_ORIGIN).exists())
        (self.root / core.MOVE_ORIGIN).write_text("{corrupt")
        with self.assertRaises(core.Refused):
            guard.step(t0 + 60)
        self.seed_origin()
        board_b = self.tmp / "board-b"
        import subprocess
        subprocess.run(["bash", str(REPO / "setup-board.sh"), str(board_b), self.host(), "--gpus", "8", "--blocks", "3"],
                       check=True, capture_output=True, text=True)
        self.seed_origin(board_b)
        guard_b = guard_mod.UnbookGuard(str(board_b), state_path=guard.state_path)
        self.assertEqual(guard_b.step(t0 + 60), [])

    def test_future_cancellation_conflicting_and_failed_receipt_cases(self):
        self.seed_origin()
        t0 = core.now()
        with core.Board(str(self.root)).lease() as b:
            # 1. Pre-start cancellation observed after `start` is NOT charged.
            fut = bk.publish_booking(b, [0], t0 + 100, t0 + 3700, 1, "other", "fut-cancel")
            # 2. Failed replacement receipt in seq/ does NOT block charging a legacy deletion.
            started = bk.publish_booking(b, [1], t0 + 1, t0 + 3601, 1, "other", "failed-rcpt")
            bk.claim_receipt(b, "booking", started["id"], "f" * 64)
            # 3. Booking B overlaps A (whose objection is withdrawn) -> conflicting -> not charged.
            b_over = bk.publish_booking(b, [2], t0 + 1, t0 + 3601, 1, "other", "conflict-b")
        guard = guard_mod.UnbookGuard(str(self.root))
        self.assertEqual(guard.step(t0 + 50), [])
        (self.root / "bookings" / f"{fut['id']}.json").unlink()
        (self.root / "bookings" / f"{started['id']}.json").unlink()
        (self.root / "bookings" / f"{b_over['id']}.json").unlink()
        # Fake an earlier standing booking `a_earlier` overlapping `b_over`.
        fake_rows = [{"id": "a-earlier", "user": "otheruser", "order": 1, "slot": 1, "revision": "r1",
                      "objection_close": t0 + 1, "state": "standing",
                      "start": t0 + 1, "end": t0 + 3601, "gpus": [2]}]
        with patch.object(bk, "evaluate", return_value=fake_rows):
            recorded = guard.step(t0 + 200)
        self.assertEqual([(r[0], r[2]["start"], r[2]["end"]) for r in recorded],
                         [(started["id"], t0 + 1, t0 + 200)])
