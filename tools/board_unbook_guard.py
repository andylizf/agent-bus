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
IN_DELETE = 0x00000200
IN_NONBLOCK = 0o0004000


def open_inotify(path):
    """Return (fd, wd) watching deletions/moves in `path`, or (None, None) if unavailable."""
    try:
        libc = ctypes.CDLL("libc.so.6")
        fd = libc.inotify_init1(IN_NONBLOCK)
        if fd < 0:
            return None, None
        wd = libc.inotify_add_watch(fd, os.fsencode(path), IN_DELETE | IN_MOVED_FROM)
        if wd < 0:
            os.close(fd)
            return None, None
        return fd, wd
    except OSError:
        return None, None


class UnbookGuard:
    def __init__(self, board_path, state_path=None):
        self.board_path = os.path.abspath(board_path)
        self.state_path = state_path or os.path.join(core.private_dir(), "unbook-guard-state.json")
        saved = core.read_private(self.state_path) or {}
        self.known = saved.get("known", {})       # booking_id -> {user, start, end, gpus, revision, state}
        self.charged = set(saved.get("charged", []))

    def save(self):
        # Keep only keys whose booking is still known or recent enough to matter.
        data = {"known": self.known, "charged": sorted(self.charged)[-1000:]}
        core.write_private(self.state_path, data)

    def refresh_known(self, board, t):
        rows = bk.evaluate(board, t, record=False)
        if board.warnings:
            return False, rows
        cutoff = t - board.limits["budget_span_s"]
        updated = {}
        for r in rows:
            if r.get("state") in bk.COUNTED and r["end"] > cutoff:
                updated[r["id"]] = {
                    "id": r["id"],
                    "user": r["user"],
                    "start": r["start"],
                    "end": r["end"],
                    "gpus": len(r["gpus"]),
                    "revision": r["revision"],
                    "state": r["state"],
                }
        self.known = updated
        return True, rows

    def record_charges(self, missing, t):
        if not missing:
            return []
        recorded = []
        with core.Board(self.board_path).lease(exclusive=True) as board:
            move.require_owner(board)
            cutoff = t - board.limits["budget_span_s"]
            origin = dict(board.origin or {})
            usage = {u: [e for e in entries if e.get("end", 0) > cutoff]
                     for u, entries in (origin.get("usage") or {}).items()}
            for row in missing:
                key = f"{row['id']}@{row['revision']}"
                if key in self.charged:
                    continue
                charge_end = min(t, row["end"])
                if charge_end <= row["start"] or charge_end <= cutoff:
                    self.charged.add(key)
                    continue
                if os.path.exists(os.path.join(self.board_path, "bookings", f"{row['id']}.json")):
                    continue
                entry = {"charged": True, "start": row["start"], "end": charge_end, "gpus": row["gpus"]}
                usage.setdefault(row["user"], []).append(entry)
                self.charged.add(key)
                recorded.append((row["id"], row["user"], entry))
            usage = {u: entries for u, entries in usage.items() if entries}
            origin["usage"] = usage
            data = core.dumps(origin)
            if len(data) > core.MOVE_LIMIT:
                raise Refused(f".move-origin would exceed {core.MOVE_LIMIT} bytes")
            core.replace(board.fd, core.MOVE_ORIGIN, data)
        return recorded

    def step(self, t=None):
        t = now() if t is None else t
        missing = []
        bookings_dir = os.path.join(self.board_path, "bookings")
        for bid, row in list(self.known.items()):
            if row["start"] >= t:
                continue
            if not os.path.exists(os.path.join(bookings_dir, f"{bid}.json")):
                missing.append(row)
        recorded = self.record_charges(missing, t) if missing else []
        with core.Board(self.board_path).lease() as board:
            ok, _ = self.refresh_known(board, t)
        if ok or recorded:
            self.save()
        return recorded


def main(argv=None):
    ap = argparse.ArgumentParser(description="Preserve started booking charges when legacy clients unbook")
    ap.add_argument("--board", default=core.DEFAULT_BOARD)
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    lock_path = os.path.join(core.private_dir(), "unbook-guard.lock")
    lk = runner.Locked(lock_path)
    if not lk.acquire():
        print("unbook-guard: another instance holds the lock", file=sys.stderr)
        return 1
    guard = UnbookGuard(a.board)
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
