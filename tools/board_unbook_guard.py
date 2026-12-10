#!/usr/bin/python3 -IB
"""Board-owner guard: preserve used booking hours in .move-origin when a legacy client unbooks a started booking."""
import argparse
import ctypes
import json
import os
import select
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from agentbus import bookings as bk  # noqa: E402
from agentbus import core, move, runner  # noqa: E402
from agentbus.core import Refused, now  # noqa: E402

IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_NONBLOCK = 0o0004000


def open_inotify(path):
    """Return (fd, wd) watching creations/moves/deletions in `path`, or (None, None) if unavailable."""
    try:
        libc = ctypes.CDLL("libc.so.6")
        fd = libc.inotify_init1(IN_NONBLOCK)
        if fd < 0:
            return None, None
        wd = libc.inotify_add_watch(fd, os.fsencode(path), IN_CREATE | IN_MOVED_TO | IN_DELETE | IN_MOVED_FROM)
        if wd < 0:
            os.close(fd)
            return None, None
        return fd, wd
    except OSError:
        return None, None


class UnbookGuard:
    def __init__(self, board_path, state_path=None, *, allow_create=False):
        self.board_path = os.path.abspath(board_path)
        self.allow_create = allow_create
        self.state_path = state_path or os.path.join(core.private_dir(), "unbook-guard-state.json")
        saved = core.read_private(self.state_path) or {}
        self.board_key = saved.get("board")
        self.known = saved.get("known", {})       # booking_id -> snapshot dict

    def save(self):
        core.write_private(self.state_path, {"board": self.board_key, "known": self.known})

    @staticmethod
    def _board_key(board):
        return f"{board.fsid}:{board.ino}"

    @staticmethod
    def _snapshot(rows, cutoff, t):
        snap = {}
        for r in rows:
            if r.get("state") in bk.COUNTED and r["end"] > cutoff:
                snap[r["id"]] = {
                    "id": r["id"],
                    "user": r["user"],
                    "start": r["start"],
                    "end": r["end"],
                    "gpus": r["gpus"],
                    "revision": r["revision"],
                    "slot": r["slot"],
                    "order": r["order"],
                    "objection_close": r["objection_close"],
                    "state": r["state"],
                    "seen_at": t,
                }
        return snap

    @staticmethod
    def _read_origin_strict(board, *, allow_create):
        origin_path = os.path.join(board.path, core.MOVE_ORIGIN)
        try:
            os.lstat(origin_path)
            exists = True
        except FileNotFoundError:
            exists = False
        if not exists:
            if not allow_create:
                raise Refused(f"{core.MOVE_ORIGIN} is absent on an unmoved board; pass --create-origin to create it")
            return {}
        raw = core.read_file(board.fd, core.MOVE_ORIGIN, core.MOVE_LIMIT)
        if raw is None or raw[1].st_uid != board.creator or raw[1].st_mode & 0o022:
            raise Refused(f"existing {core.MOVE_ORIGIN} could not be read safely")
        try:
            data = json.loads(raw[0])
        except ValueError as e:
            raise Refused(f"existing {core.MOVE_ORIGIN} is invalid JSON: {e}") from e
        if not isinstance(data, dict):
            raise Refused(f"existing {core.MOVE_ORIGIN} must be a JSON object")
        return data

    @staticmethod
    def _non_counted(board, row, rows, recs, seen):
        # An earlier overlapping booking whose objection was withdrawn makes `row` conflicting (not counted).
        for other in rows:
            if (other["user"] != row["user"] and other.get("order") is not None
                    and other["order"] < row["order"] and other.get("state") in bk.COUNTED
                    and bk.overlap(other, row)):
                return True
        bid, rev = row["id"], row["revision"]
        times = bk.sequence_times(recs, seen)
        by_rev = {}
        for slot in sorted(recs):
            r = recs[slot]
            by_rev.setdefault((r["kind"], r["id"], r["revision"], r["user"]), []).append(slot)
        for o in board.objections():
            if o.get("booking") != bid or o.get("booking_revision") != rev or o.get("user") == row["user"]:
                continue
            for slot in by_rev.get(("objection", o["id"], o["_sha"], o["user"]), []):
                if not times[slot][1] and times[slot][0] < row["objection_close"]:
                    return True
                break
        return False

    def _charge_missing(self, board, missing, rows, t, seen):
        move.require_owner(board)
        cutoff = t - board.limits["budget_span_s"]
        recs = board.receipts()
        origin = self._read_origin_strict(board, allow_create=self.allow_create)
        if board.warnings:
            return None
        usage = {u: [e for e in entries if e.get("end", 0) > cutoff]
                 for u, entries in (origin.get("usage") or {}).items()}
        guard_charged = {k: v for k, v in (origin.get("guard_charged") or {}).items()
                         if isinstance(v, (int, float)) and v > cutoff}
        recorded = []
        bookings_dir = os.path.join(board.path, "bookings")
        for row in missing:
            key = f"{row['id']}@{row['revision']}"
            if key in guard_charged:
                continue
            # Only charge bookings already observed alive past `start`, never pre-start cancellations.
            if row["start"] >= row["seen_at"]:
                continue
            charge_end = min(t, row["end"])
            if charge_end <= row["start"] or charge_end <= cutoff:
                continue
            if os.path.lexists(os.path.join(bookings_dir, f"{row['id']}.json")):
                continue
            if self._non_counted(board, row, rows, recs, seen):
                continue
            entry = {"charged": True, "start": row["start"], "end": charge_end, "gpus": len(row["gpus"])}
            usage.setdefault(row["user"], []).append(entry)
            guard_charged[key] = charge_end
            recorded.append((row["id"], row["user"], entry))
        if recorded:
            origin["usage"] = {u: entries for u, entries in usage.items() if entries}
            origin["guard_charged"] = guard_charged
            data = core.dumps(origin)
            if len(data) > core.MOVE_LIMIT:
                raise Refused(f"{core.MOVE_ORIGIN} would exceed {core.MOVE_LIMIT} bytes")
            core.replace(board.fd, core.MOVE_ORIGIN, data)
        return recorded

    def step(self, t=None):
        t = now() if t is None else t
        with core.Board(self.board_path).lease() as board:
            bkey = self._board_key(board)
            if self.board_key != bkey:
                self.known = {}
                self.board_key = bkey
            seen = (core.read_private(bk.seen_file(board)) or {}).get("slots", {})
            rows = bk.evaluate(board, t, seen=seen, record=False)
            if board.warnings:
                return []
            cutoff = t - board.limits["budget_span_s"]
            present = {r["id"] for r in rows}
            missing = [row for bid, row in self.known.items() if bid not in present and row["start"] < row["seen_at"]]
            if not missing:
                self.known = self._snapshot(rows, cutoff, t)
                self.save()
                return []
        with core.Board(self.board_path).lease(exclusive=True) as board:
            if self._board_key(board) != self.board_key:
                self.known = {}
                self.board_key = self._board_key(board)
                return []
            seen = (core.read_private(bk.seen_file(board)) or {}).get("slots", {})
            rows = bk.evaluate(board, t, seen=seen, record=False)
            if board.warnings:
                return []
            cutoff = t - board.limits["budget_span_s"]
            present = {r["id"] for r in rows}
            missing = [row for bid, row in self.known.items() if bid not in present and row["start"] < row["seen_at"]]
            recorded = self._charge_missing(board, missing, rows, t, seen) if missing else []
            if recorded is None:
                return []
            self.known = self._snapshot(rows, cutoff, t)
            self.save()
            return recorded


def main(argv=None):
    ap = argparse.ArgumentParser(description="Preserve started booking charges when legacy clients unbook")
    ap.add_argument("--board", default=core.DEFAULT_BOARD)
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--create-origin", action="store_true",
                    help="allow creating .move-origin when missing (unsafe on unmoved boards)")
    a = ap.parse_args(argv)
    lock_path = os.path.join(core.private_dir(), "unbook-guard.lock")
    lk = runner.Locked(lock_path)
    if not lk.acquire():
        print("unbook-guard: another instance holds the lock", file=sys.stderr)
        return 1
    guard = UnbookGuard(a.board, allow_create=a.create_origin)
    fd, _ = open_inotify(os.path.join(a.board, "bookings"))
    try:
        while True:
            try:
                recorded = guard.step()
                for bid, user, entry in recorded:
                    print(f"charged legacy unbook {bid} ({user}): {entry['start']}..{entry['end']} x{entry['gpus']}",
                          flush=True)
            except (OSError, Refused) as e:
                print(f"unbook-guard: {e}", file=sys.stderr, flush=True)
            if a.once:
                return 0
            if fd is not None:
                readable, _, _ = select.select([fd], [], [], a.interval)
                if readable:
                    while True:
                        try:
                            if not os.read(fd, 4096):
                                break
                        except BlockingIOError:
                            break
                        except OSError:
                            break
            else:
                time.sleep(a.interval)
    finally:
        if fd is not None:
            os.close(fd)
        lk.release()


if __name__ == "__main__":
    sys.exit(main())
