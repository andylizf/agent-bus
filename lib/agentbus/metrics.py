"""Bounded board-owner telemetry and duration-weighted dashboard statistics."""
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from . import bookings, core

HOUR = 3600
DAY = 24 * HOUR
WEEK = 7 * DAY
CADENCE = 60
GAP = 360  # Same observation cap as the weekly usage analysis.
MAX_DAY_BYTES = 768 * 1024
TZ = ZoneInfo("America/New_York")
DAY_FILE = re.compile(r"[0-9]+\.jsonl\Z")


def history_dir():
    return Path(core.STATE(), f"board-history-{core.HOST}")


def append(directory, t, cards, *, reservations=None):
    """Single sampler writer. Keep the current UTC day and seven preceding days."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    day = t // DAY
    for path in directory.glob("*.jsonl"):
        if DAY_FILE.fullmatch(path.name) and int(path.stem) < day - 7:
            path.unlink(missing_ok=True)
    path = directory / f"{day}.jsonl"
    row = [t, cards] if reservations is None else [t, cards, reservations]
    data = json.dumps(row, separators=(",", ":")).encode() + b"\n"
    with path.open("ab") as f:
        if f.tell() + len(data) <= MAX_DAY_BYTES:
            f.write(data)


def read(directory, now):
    for day in range((now - WEEK - GAP) // DAY, now // DAY + 1):
        try:
            with (directory / f"{day}.jsonl").open("rb") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                        if len(row) in (2, 3) and type(row[0]) is int and row[0] <= now:
                            yield row
                    except (TypeError, ValueError):
                        continue
        except FileNotFoundError:
            continue


def legacy_cards(value):
    cards = set()
    for part in value.split(","):
        a, _, b = part.partition("-")
        if not a.isdecimal() or (b and not b.isdecimal()):
            raise ValueError("invalid old-board GPU list")
        lo, hi = int(a), int(b or a)
        if not 0 <= lo <= hi < 64:
            raise ValueError("invalid old-board GPU range")
        cards.update(range(lo, hi + 1))
    return cards


@lru_cache(maxsize=2)
def _legacy(path, size, mtime, host):
    runs, closed = {}, []

    def close(key, t):
        run = runs.pop(key, None)
        if run:
            user, start, end, cards = run
            closed.append((user, start, t if end is None else min(t, end), cards))

    with path.open("rb") as f:
        ceiling = 4 * 1024 * 1024
        if size > ceiling:
            f.seek(size - ceiling)
            f.readline()
        for line in f:
            try:
                r = json.loads(line)
                if r["action"] not in ("up", "down") or not core.is_int(r["ts"]):
                    continue
                agent = r["agent"]
                key = r["user"], agent
                if r["action"] == "down":
                    owner = r.get("owner")
                    if owner:
                        close((owner, agent), r["ts"])
                    elif key in runs:
                        close(key, r["ts"])
                    else:
                        matches = [entry for entry in runs if entry[1] == agent]
                        if len(matches) == 1:
                            close(matches[0], r["ts"])
                elif r["host"].split(".")[0] == host:
                    until = r.get("until")
                    end = until if core.is_int(until) and until > 0 else None
                    cards = legacy_cards(r["gpus"])
                    close(key, r["ts"])
                    runs[key] = key[0], r["ts"], end, cards
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
    return [*closed, *runs.values()]


def legacy_until(t):
    root = os.environ.get("AGENT_BUS_LEGACY_BOARD", "/scratch/gpfs/TRIDAO/agent-bus")
    path = Path(root, "log.jsonl")
    ends = defaultdict(dict)
    try:
        st = path.stat()
        for user, start, end, cards in _legacy(path, st.st_size, st.st_mtime_ns, core.HOST):
            if start <= t and (end is None or t < end):
                for i in cards:
                    previous = ends[i].get(user, 0)
                    ends[i][user] = None if end is None or previous is None else max(end, previous)
    except OSError:
        pass
    return ends


def booking_key(bid):
    """Correlate revisions without retaining the note-derived booking slug."""
    return hashlib.sha256(bid.encode()).hexdigest()


def collect_sample(board, sample, t):
    """Project only account names, measurements and registration status before storing."""
    from .page import lab_user

    live = defaultdict(set)
    for e in bookings.entries_with_occupancy(board):
        if e["occupancy"] == "live":
            for i in e["gpus"]:
                live[i].add(lab_user(e["user"]))
    old = legacy_until(t)
    cards = []
    for g in sample["gpus"]:
        if g["state"] != "ok" or g["util"] is None:
            continue
        i = g["index"]
        holders = Counter({u: 0 for u in live[i]})
        for proc in g["procs"]:
            if not proc.get("exited"):
                user = lab_user(core.owner_name(proc["uid"]) if proc.get("uid") is not None else None)
                mb = proc["mem"] or 0
                holders[user] += mb if mb >= 1024 else 0
        accounts = [[u, mb, 2 if u in live[i] else 1 if u in old[i] else 0] for u, mb in sorted(holders.items())]
        cards.append([i, g["util"], g["mem_used"], accounts])
    rows = bookings.evaluate(board, t, record=False)
    reservations = [[booking_key(b["id"]), b["revision"], lab_user(b["user"]), b["start"], b["end"], b["gpus"]]
                    for b in rows if b["state"] == "standing" and b["start"] <= t < b["end"]]
    return cards, reservations


def percent(n, total):
    return round(100 * n / total, 1) if total else None


def summarize(samples, now, ngpus, ledger):
    """Cap each sample's forward weight and exclude uncovered card-seconds from denominators."""
    begin = now - WEEK
    all_gpu, accounts = Counter(), defaultdict(Counter)
    booked, heat, busy = defaultdict(Counter), defaultdict(Counter), []
    by_gpu = defaultdict(list)
    # A retained latest revision contributes its exact interval. Older revisions observed by the
    # sampler contribute only up to the first sample in which they disappeared.
    current = {booking_key(b["id"]): b for b in ledger}
    known = {(key, b["revision"]) for key, b in current.items()}
    # The charged interval replaces one revision. Earlier revisions can cover different GPUs.
    known.update((key, b["released_revision"]) for key, b in current.items() if b.get("released_revision"))
    for b in ledger:
        a, z = max(begin, b["start"]), min(now, b["end"])
        if a < z:
            booked[b["user"]]["booked"] += (z - a) * len(b["gpus"])
            for i in b["gpus"]:
                by_gpu[i].append((a, z, b["user"]))

    prior, reservations = None, []
    for item in samples:
        if prior is None or item[0] == prior[0]:
            prior = item
            continue
        if item[0] < prior[0]:
            continue
        stamp, cards, *observed = prior
        prior = item
        if observed:
            reservations = observed[0]
        left, right = max(begin, stamp), min(now, item[0], stamp + GAP)
        if left >= right:
            continue
        duration = right - left
        retired = defaultdict(list)
        for bid, revision, user, a, z, gpus in reservations:
            if (bid, revision) in known:
                continue
            a, z = max(a, left), min(z, right)
            if a < z:
                latest = current.get(bid)
                for i in gpus:
                    spans = [(a, z)]
                    if latest and i in latest["gpus"]:
                        spans = [(a, min(z, latest["start"])), (max(a, latest["end"]), z)]
                    for start, end in spans:
                        if start < end:
                            booked[user]["booked"] += end - start
                            retired[i].append((start, end, user))
        n_held = 0
        for i, util, _, holders in cards:
            users = {u: (mb, reg) for u, mb, reg in holders if mb >= 1024}
            used = bool(users)
            n_held += used
            all_gpu.update(seen=duration, held=used * duration, util=util * duration,
                           zero=(used and util == 0) * duration)
            total = sum(mb for mb, _ in users.values())
            for u, (mb, reg) in users.items():
                accounts[u].update(held=duration, zero=(util == 0) * duration,
                                   weighted=duration * util / 100 * mb / total,
                                   registered=bool(reg) * duration, old=(reg == 1) * duration)
            present = {u for u, _, _ in holders}
            for a, z, u in by_gpu[i] + retired[i]:
                overlap = max(0, min(right, z) - max(left, a))
                if overlap:
                    booked[u].update(seen=overlap, present=(u in present) * overlap)
        if len(cards) == ngpus and n_held == ngpus and ngpus:
            if busy and busy[-1][1] == left:
                busy[-1][1] = right
            else:
                busy.append([left, right])
        while left < right:
            stop = min(right, (left // HOUR + 1) * HOUR)
            dt = datetime.fromtimestamp(left, TZ)
            heat[dt.weekday(), dt.hour].update(seen=len(cards) * (stop - left), held=n_held * (stop - left))
            left = stop

    def hours(seconds):
        return round(seconds / HOUR, 2)

    return dict(
        observed_gpu_h=hours(all_gpu["seen"]), occupied_pct=percent(all_gpu["held"], all_gpu["seen"]),
        util_pct=percent(all_gpu["util"], 100 * all_gpu["seen"]), held_zero_gpu_h=hours(all_gpu["zero"]),
        heatmap=[[percent(heat[d, h]["held"], heat[d, h]["seen"]) for h in range(24)] for d in range(7)],
        busy_count=len(busy), busy_hours=hours(sum(z - a for a, z in busy)), busy_periods=busy[-12:],
        accounts={u: dict(gpu_h=hours(c["held"]), util_gpu_h=hours(c["weighted"]), zero_gpu_h=hours(c["zero"]),
                          registered_pct=percent(c["registered"], c["held"]), old_pct=percent(c["old"], c["held"]))
                  for u, c in sorted(accounts.items(), key=lambda pair: (-pair[1]["held"], pair[0]))},
        bookings={u: dict(booked_gpu_h=hours(c["booked"]), owner_present_pct=percent(c["present"], c["seen"]))
                  for u, c in sorted(booked.items())},
    )


def budget_remaining(now, rows, carried, limits):
    """Minimum headroom across seven-day spans containing now, including commitments already booked."""
    cap, width = limits["budget_gpu_h"], limits["budget_span_s"]
    per_account = defaultdict(list, {u: list(bs) for u, bs in carried.items()})
    for b in rows:
        if b["state"] in ("pending", "standing", "lapsed") and b["end"] > now - width:
            per_account[b["user"]].append(b)
    remaining = {}
    for u, intervals in per_account.items():
        starts = {now - width, now}
        for b in intervals:
            starts.update(t for t in (b["start"], b["end"] - width) if now - width <= t <= now)
        peak = max(sum(bookings.gpu_hours_in(b, t, t + width) for b in intervals) for t in starts)
        remaining[u] = round(max(0, cap - peak), 2)
    return remaining
