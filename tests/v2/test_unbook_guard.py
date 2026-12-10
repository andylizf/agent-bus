"""Board-owner guard preserves started booking hours in .move-origin when a legacy client deletes the file."""
import sys
import time
from pathlib import Path
from unittest.mock import patch

from helpers import REPO, BusTest
from agentbus import bookings as bk
from agentbus import core

sys.path.insert(0, str(REPO / "tools"))
import board_unbook_guard as guard_mod  # noqa: E402


class UnbookGuardTests(BusTest):
    board_settings = dict(min_objection_s=1, default_objection_s=2, lapse_s=1800,
                          budget_gpu_h=4.0, budget_span_s=7 * 86400)

    def test_legacy_unbook_of_started_booking_is_charged_to_move_origin(self):
        t0 = core.now()
        with core.Board(str(self.root)).lease() as b:
            res = bk.publish_booking(b, [0, 1], t0 + 1, t0 + 2 * 3600 + 1, 1, "other", "started")
        guard = guard_mod.UnbookGuard(str(self.root))
        # Objection window closes and booking becomes standing; guard snapshots it.
        self.assertEqual(guard.step(t0 + 10), [])
        # Legacy v2.0.17 unbook deletes the booking file after 1 hour of elapsed booking time.
        t_unbook = t0 + 3601
        (self.root / "bookings" / f"{res['id']}.json").unlink()
        recorded = guard.step(t_unbook)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0][0], res["id"])
        with core.Board(str(self.root)).lease() as b:
            prev = bk.previous_usage(b, t_unbook, core.USER)
            self.assertEqual(len(prev), 1)
            self.assertEqual((prev[0]["start"], prev[0]["end"], len(prev[0]["gpus"])), (t0 + 1, t_unbook, 2))
            self.assertEqual((self.root / ".move-origin").stat().st_mode & 0o777, 0o644)
            # 2 GPUs * 1h = 2 GPU-h already charged out of 4 GPU-h budget; a 3 GPU-h booking now fails.
            with patch.object(time, "time", return_value=t_unbook + 5), self.assertRaises(core.Refused):
                bk.publish_booking(b, [2], t_unbook + 10, t_unbook + 3 * 3600 + 10, 1, "other", "over")
            # A 2 GPU-h booking fits.
            with patch.object(time, "time", return_value=t_unbook + 6):
                ok = bk.publish_booking(b, [2], t_unbook + 10, t_unbook + 2 * 3600 + 10, 1, "other", "fits")
            self.assertTrue(ok["id"])

    def test_v2018_unbook_and_future_removal_are_not_charged_by_guard(self):
        t0 = core.now()
        with core.Board(str(self.root)).lease() as b:
            started = bk.publish_booking(b, [0], t0 + 1, t0 + 3600 + 1, 1, "other", "v18")
            future = bk.publish_booking(b, [1], t0 + 7200, t0 + 10800, 1, "other", "future")
        guard = guard_mod.UnbookGuard(str(self.root))
        guard.step(t0 + 10)
        # Future booking removed before start: not charged.
        (self.root / "bookings" / f"{future['id']}.json").unlink()
        # Started booking ended via v2.0.18 unbook (file stays in bookings/ with released_from): not duplicated.
        with patch.object(time, "time", return_value=t0 + 60), core.Board(str(self.root)).lease() as b:
            self.assertEqual(bk.unbook(b, started["id"]), "ended")
        self.assertEqual(guard.step(t0 + 60), [])
        with core.Board(str(self.root)).lease() as b:
            self.assertEqual(bk.previous_usage(b, t0 + 60, core.USER), [])
