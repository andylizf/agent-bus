"""Withdrawing or rewriting a booking never gives back hours already booked."""
import time
from unittest.mock import patch

from helpers import BusTest
from agentbus import bookings, core
from agentbus.core import Refused


class UnbookKeepsUsedHours(BusTest):
    board_settings = dict(min_objection_s=1, default_objection_s=1, budget_gpu_h=96)

    def book(self, board, start, end, gpus=(0, 1, 2, 3), at=None):
        with patch.object(time, "time", return_value=at if at is not None else start - 120):
            return bookings.publish_booking(board, list(gpus), start, end)

    def row(self, board, bid, t):
        return next(r for r in bookings.evaluate(board, t, record=False) if r["id"] == bid)

    def test_unbook_started_booking_keeps_the_used_prefix_charged(self):
        t0 = core.now()
        with core.Board.from_conf() as board:
            b = self.book(board, t0 - 3600, t0 + 20 * 3600, at=t0 - 3700)
            with patch.object(time, "time", return_value=t0):
                self.assertEqual(bookings.unbook(board, b["id"]), "ended")
            row = self.row(board, b["id"], t0 + 1)
            self.assertEqual((row["state"], row["start"], row["end"], row["released_from"]),
                             ("lapsed", t0 - 3600, t0, t0 + 20 * 3600))
            self.assertAlmostEqual(bookings.gpu_hours_in(row, t0 - 86400, t0 + 86400), 4.0, places=3)
            # 4 GPU-h used + 92 GPU-h = 96 fits; one more GPU-hour does not
            self.book(board, t0 + 3600, t0 + 3600 + 23 * 3600, at=t0 + 2)
            with self.assertRaises(Refused):
                self.book(board, t0 + 25 * 3600, t0 + 26 * 3600, gpus=(0,), at=t0 + 3)

    def test_unbook_before_start_removes_it(self):
        t0 = core.now()
        with core.Board.from_conf() as board:
            b = self.book(board, t0 + 3600, t0 + 7200, at=t0 - 10)
            with patch.object(time, "time", return_value=t0):
                self.assertEqual(bookings.unbook(board, b["id"]), "removed")
            self.assertEqual([r for r in bookings.evaluate(board, t0 + 1, record=False) if r["id"] == b["id"]], [])

    def test_unbook_of_an_ended_charge_keeps_it(self):
        t0 = core.now()
        with core.Board.from_conf() as board:
            b = self.book(board, t0 - 3600, t0 + 3600, at=t0 - 3700)
            with patch.object(time, "time", return_value=t0):
                bookings.unbook(board, b["id"])
            with patch.object(time, "time", return_value=t0 + 10):
                self.assertEqual(bookings.unbook(board, b["id"]), "kept")
            self.assertEqual(self.row(board, b["id"], t0 + 11)["end"], t0)

    def test_revising_a_started_booking_is_refused(self):
        t0 = core.now()
        with core.Board.from_conf() as board:
            b = self.book(board, t0 - 3600, t0 + 3600, at=t0 - 3700)
            with patch.object(time, "time", return_value=t0), self.assertRaises(Refused):
                bookings.publish_booking(board, [0], t0 + 60, t0 + 3600, revise=b["id"])
            self.assertEqual(self.row(board, b["id"], t0 + 1)["start"], t0 - 3600)

    def test_revising_a_future_booking_still_works(self):
        t0 = core.now()
        with core.Board.from_conf() as board:
            b = self.book(board, t0 + 3600, t0 + 7200, at=t0 - 10)
            with patch.object(time, "time", return_value=t0):
                bookings.publish_booking(board, [0], t0 + 3600, t0 + 5400, revise=b["id"])
            self.assertEqual(self.row(board, b["id"], t0 + 1)["gpus"], [0])
