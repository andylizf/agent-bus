"""Deterministic usage, forecast, privacy, and page fixtures."""
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from helpers import BusTest, wait_for
from agentbus import core, metrics, page, sampler

H = 3600
T = int(datetime(2026, 12, 6, 13, tzinfo=metrics.TZ).timestamp())


def gpu(i, users=None, **extras):
    return dict(dict(gpu=i, users=users or {}, util=0, available=True, mem_mb=sum((users or {}).values()),
                     total_mb=275456), **extras)


def booking(i, user, start, end, state="standing", gpus=None):
    return dict(id=f"{user}-{i}", revision=str(i), user=user, gpus=[i] if gpus is None else gpus,
                start=start, end=end, state=state, objection_close=start - 60, objections=[])


def display_fixture(now=T):
    gpus = [gpu(i) for i in range(8)]
    gpus[0] = gpu(0, {"alice": 103000}, util=64)
    gpus[1] = gpu(1, {"bob": 21000}, util=40)
    gpus[2] = gpu(2, display_context=True, mem_mb=120)
    gpus[3] = gpu(3, {"carol": 42600})
    entries = [dict(user="alice", state="running", **{"class": "scheduled"}, occupancy="live", idle=False,
                    protected=True, gpus=[0], started=now - H, until=now + 3600)]
    rows = [booking(0, "alice", now - H, now + H), booking(4, "bob", now + H, now + 3 * H, "pending"),
            dict(booking(6, "carol", now - H, now - 1800, "lapsed"), released_from=now)]
    cards = [[i, 65 if i % 2 == 0 else 0, 22000, [["alice" if i < 4 else "bob", 20000, 2 if i < 4 else 1]]]
             for i in range(8)]
    idle = [[i, 0, 0, []] for i in range(8)]
    part = cards[:6] + idle[6:]
    quiet = cards[:2] + idle[2:]
    m = metrics.summarize([(t, cards if n % 14 < 5 else part if 12 <= t // H % 24 <= 23 else quiet)
                           for n, t in enumerate(range(now - 7 * 24 * H, now + 1, 300))],
                          now, 8, rows)
    for user, remaining in metrics.budget_remaining(now, rows, {}, core.DEFAULT_LIMITS).items():
        row = m["bookings"].setdefault(user, dict(booked_gpu_h=0, owner_present_pct=None))
        row["remaining_gpu_h"] = remaining
    m["budget_gpu_h"] = 96
    with patch.object(page, "lab_user", side_effect=lambda user: user):
        reservations = page.public_bookings(rows, now)
    data = dict(t=now, host="fixture", model="B300", board="", entries=entries, bookings=reservations, gpus=gpus, notices=[],
                usage={0: [(now - 120, 56), (now - 60, 80)]}, metrics=m)
    page.apply_availability(data, {1: {"bob": now + 2 * H}})
    return data


class Aggregates(unittest.TestCase):
    def test_sample_cap_memory_weight_and_coverage(self):
        cards = [[i, 0, 1500, [["alice", 1024, 2]]] for i in range(8)]
        cards[0] = [0, 50, 6000, [["alice", 1024, 2], ["bob", 3072, 1]]]
        end = T + 900
        ledger = [booking(0, "bob", T, end, gpus=[0, 1])]
        result = metrics.summarize([[T, cards], [T + 600, cards[:1]], [end, []]], end, 8, ledger)
        self.assertEqual(result["observed_gpu_h"], 0.88)
        self.assertEqual(result["occupied_pct"], 100)
        self.assertEqual(result["util_pct"], 10.4)
        self.assertEqual(result["held_zero_gpu_h"], 0.7)
        self.assertEqual(result["accounts"]["alice"],
                         dict(gpu_h=0.88, util_gpu_h=0.02, zero_gpu_h=0.7, registered_pct=100, old_pct=0))
        self.assertEqual(result["accounts"]["bob"],
                         dict(gpu_h=0.18, util_gpu_h=0.07, zero_gpu_h=0, registered_pct=100, old_pct=100))
        self.assertEqual(result["bookings"]["bob"], dict(booked_gpu_h=0.5, owner_present_pct=64.7))
        self.assertEqual(result["heatmap"][6][13], 100)
        self.assertIsNone(result["heatmap"][6][12])
        self.assertEqual(result["busy_periods"], [[T, T + 360]])

    def test_history_rotation_and_withdrawn_reservation(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch)
            old = T - 8 * metrics.DAY
            old_card = [[0, 0, 0, []]]
            metrics.append(path, old, old_card)
            cards = [[0, 0, 42, [["alice", 0, 0]]]]
            reservation = [[metrics.booking_key("alice-1"), "rev", "alice", T, T + H, [0]]]
            metrics.append(path, T, cards, reservations=reservation)
            metrics.append(path, T + 60, cards)
            metrics.append(path, T + 120, cards, reservations=[])
            metrics.append(path, T + 180, cards)
            self.assertFalse((path / f"{old // metrics.DAY}.jsonl").exists())
            data = metrics.summarize(metrics.read(path, T + 180), T + 180, 1, [])
            self.assertEqual(data["occupied_pct"], 0)
            self.assertEqual(data["bookings"]["alice"], dict(booked_gpu_h=0.03, owner_present_pct=100))
            with patch.object(metrics, "MAX_DAY_BYTES", 1):
                metrics.append(path, T + 240, cards)
            self.assertEqual(len(list(metrics.read(path, T + 240))), 4)

    def test_release_preserves_historical_gpus_from_earlier_narrowing(self):
        b = booking(0, "alice", T, T + 120, "lapsed")
        b.update(revision="released", released_from=T + H, released_revision="narrow")
        cards = [[i, 0, 1500, [["alice", 1024, 2]]] for i in range(2)]
        samples = [[T, cards, [[metrics.booking_key(b["id"]), "original", "alice", T, T + H, [0, 1]]]],
                   [T + 60, cards, [[metrics.booking_key(b["id"]), "narrow", "alice", T, T + H, [0]]]],
                   [T + 180, cards, []], [T + 240, cards]]
        result = metrics.summarize(samples, T + 240, 2, [b])
        self.assertEqual(result["bookings"]["alice"], dict(booked_gpu_h=0.05, owner_present_pct=100))

    def test_budget_includes_future_commitment_and_carried_charge(self):
        rows = [booking(0, "alice", T + H, T + 21 * H, gpus=range(4)),
                booking(0, "alice", T, T + 4 * H, "objected", range(4))]
        carried = {"alice": [dict(start=T - H, end=T, gpus=[0, 1])]}
        self.assertEqual(metrics.budget_remaining(T, rows, carried, core.DEFAULT_LIMITS), {"alice": 14})


class Display(unittest.TestCase):
    def test_forecast_uses_only_known_release_times_and_standing_windows(self):
        data = dict(t=T, entries=[dict(user="alice", gpus=[2, 3], state="running", occupancy="live", until=T + 120)],
                    gpus=[gpu(0), gpu(1), gpu(2, {"alice": 5000}), gpu(3, {"alice": 5000}),
                          gpu(4, {"carol": 8000}), gpu(5, available=False)],
                    bookings=[booking(2, "bob", T + 60, T + 240), booking(5, "carol", T, T + 900, "pending")])
        page.apply_availability(data, {})
        self.assertEqual((data["free_now"], data["next_four"]), (2, T + 240))
        self.assertTrue(data["gpus"][4]["eta_unknown"])
        data["entries"][0]["until"] = T - 1
        page.apply_availability(data, {})
        self.assertIsNone(data["next_four"])

    def test_both_special_gpu_classes_private_page_and_feed(self):
        data = display_fixture()
        html = page.render(data, snapshot=True)
        for part in ("B300 ×8", "Past 7 days", "All-8-busy periods", "Per account", "Owner present",
                     "96 GPU-h budget remaining", 'aria-label="GPU 1, On old board"',
                     'aria-label="GPU 2, Free"', "display context", "Next 4-GPU window", "ETA unknown",
                     "Standing booking", "Pending booking", "Released"):
            self.assertIn(part, html)
        self.assertIn('<b>1</b> GPU not on board', html)
        feed = page.public_feed(data)
        self.assertEqual(feed["gpus"][1]["old_board"], ["bob"])
        self.assertTrue(feed["gpus"][2]["display_context"])
        self.assertEqual(feed["free_now"], 5)
        self.assertEqual(feed["metrics"]["bookings"], data["metrics"]["bookings"])
        alice = feed["metrics"]["bookings"]["alice"]
        self.assertEqual((alice["booked_gpu_h"], alice["remaining_gpu_h"]), (1, 94))

    def test_graphics_context_requires_same_process_main_card_and_zero_util(self):
        proc = dict(pid=13, start_ticks=1, uid=1, mem=120, type="G")
        reading = dict(model="NVIDIA B300", mem_used=120, mem_total=275456, util=0, state="ok",
                       other=[], unattributed_mb=0)
        sample = dict(source="nvidia-smi", boot_id=core.boot_id(), gpus=[
            dict(reading, index=0, procs=[dict(proc, type="C", mem=16000)]),
            dict(reading, index=1, procs=[proc]),
            dict(reading, index=2, util=1, procs=[proc]),
            dict(reading, index=3, procs=[dict(proc, start_ticks=2)]),
            dict(reading, index=4, procs=[dict(proc, mem=256)]),
        ])
        with patch.object(sampler, "read_or_direct", return_value=sample), \
                patch.object(sampler, "process_uid", return_value=1), \
                patch.object(core, "owner_name", return_value="alice"), \
                patch.object(page, "lab_user", side_effect=lambda u: u):
            _, cards = page.gpu_view()
        self.assertEqual([g["gpu"] for g in cards if g.get("display_context")], [1])
        self.assertFalse(cards[1]["users"])
        self.assertEqual(cards[2]["users"], {"alice": 120})


class Collector(BusTest):
    def test_sampler_and_collect_share_board_owner_history(self):
        now = core.now()
        wait_for(lambda: list(metrics.read(metrics.history_dir(), core.now())), 5, what="owner history sample")
        sample = [[i, 40, 1400, [["alice", 1400, 2]]] for i in range(8)]
        metrics.append(metrics.history_dir(), now + 60, sample)
        metrics.append(metrics.history_dir(), now + 120, sample)
        with patch.object(core, "now", return_value=now + 120):
            private = page.collect(core.load_conf())
            public = page.public_feed(page.collect(core.load_conf(), history=False))
        self.assertEqual(private["metrics"], public["metrics"])
        self.assertEqual(private["metrics"]["accounts"]["alice"]["registered_pct"], 100)
        self.assertEqual(public["metrics"]["accounts"]["alice"]["gpu_h"], 0.13)

    def test_owner_history_privacy_and_v1_up_down(self):
        old = Path(self.env["AGENT_BUS_LEGACY_BOARD"])
        old.mkdir()
        log = old / "log.jsonl"
        up = dict(action="up", ts=T - 60, user="alice", agent="hidden", host=core.HOST, gpus="0,2-3",
                  until=T + 60, command="command-never-published")
        with patch.object(page, "lab_user", side_effect=lambda u: u or "Unknown user"), \
                patch.object(core, "owner_name", return_value="alice"):
            log.write_text(json.dumps(up) + "\n")
            self.assertEqual(dict(metrics.legacy_until(T)), {0: {"alice": T + 60}, 2: {"alice": T + 60},
                                                           3: {"alice": T + 60}})
            sample = dict(gpus=[dict(index=0, util=60, mem_used=1064, state="ok",
                                     procs=[dict(uid=123, pid=9, mem=32, command="command-never-published"),
                                            dict(uid=123, pid=10, mem=1032)])])
            with core.Board.from_conf() as board:
                cards, ledger = metrics.collect_sample(board, sample, T)
            self.assertEqual(cards, [[0, 60, 1064, [["alice", 1032, 1]]]])
            self.assertFalse(ledger)
            self.assertNotIn("command-never-published", json.dumps(cards))
            with log.open("a") as f:
                f.write(json.dumps(dict(action="down", ts=T, user="sweeper", owner="alice", agent="hidden")) + "\n")
            self.assertEqual(metrics.legacy_until(T), {})
            self.assertEqual(metrics.legacy_until(T - 1)[0]["alice"], T)

    def test_unknown_v1_end_remains_registered_until_entry_owner_is_swept(self):
        old = Path(self.env["AGENT_BUS_LEGACY_BOARD"])
        old.mkdir()
        log = old / "log.jsonl"
        row = dict(action="up", user="alice", agent="legacy-id", host=core.HOST, ts=T - 10, gpus="0")
        log.write_text(json.dumps(row) + "\n")
        self.assertEqual(metrics.legacy_until(T + 900)[0]["alice"], None)
        data = dict(t=T, entries=[], bookings=[], gpus=[gpu(0, {"alice": 4096})])
        page.apply_availability(data, metrics.legacy_until(T))
        self.assertEqual(data["gpus"][0]["old_board"], ["alice"])
        self.assertTrue(data["gpus"][0]["eta_unknown"])
        with log.open("a") as f:
            f.write(json.dumps(dict(action="down", ts=T + 901, user="sweeper", agent="legacy-id")) + "\n")
        self.assertEqual(metrics.legacy_until(T + 900)[0]["alice"], T + 901)
        self.assertEqual(metrics.legacy_until(T + 901), {})

    def test_sampler_history_omits_note_derived_booking_id(self):
        raw = booking(0, "alice", T - H, T + H)
        raw["id"] = "alice-sensitive-note-text"
        with core.Board.from_conf() as board, \
                patch.object(metrics.bookings, "evaluate", return_value=[raw]), \
                patch.object(page, "lab_user", side_effect=lambda user: user):
            cards, reservations = metrics.collect_sample(board, {"gpus": []}, T)
        metrics.append(metrics.history_dir(), T, cards, reservations=reservations)
        row, = metrics.read(metrics.history_dir(), T)
        self.assertEqual(row[2][0][0], metrics.booking_key(raw["id"]))
        self.assertNotIn(raw["id"], json.dumps(row))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--preview":
        Path(sys.argv[2]).write_text(page.render(display_fixture(int(time.time())), snapshot=True))
    else:
        unittest.main()
