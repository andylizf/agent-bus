"""Public B300 filesystem totals and hourly usage history."""

import json
import time

import board_feed


YEAR = 365 * 86400
COLLECT = r'''
import json
import os
import subprocess
import time

def filesystem(path, expected):
    kind = subprocess.check_output(["findmnt", "-no", "FSTYPE", "-T", path], text=True)
    if kind.strip() != expected:
        raise SystemExit(1)
    return os.statvfs(path)

def space(fs):
    return [fs.f_bavail * fs.f_frsize, fs.f_blocks * fs.f_frsize]

shared = filesystem("/scratch/gpfs/TRIDAO", "gpfs")
local = filesystem("/scratch", "xfs")
values = [space(shared), [shared.f_favail, shared.f_files], space(local)]
print(json.dumps(dict(t=int(time.time()), values=values)))
'''


def _reading(data, now):
    t, values = data["t"], data["values"]
    if type(t) is not int or not 0 < t <= now + 2:
        raise ValueError
    if not isinstance(values, list) or len(values) != 3:
        raise ValueError
    point = [t]
    for pair in values:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError
        free, total = pair
        if type(free) is not int or type(total) is not int or not (0 <= free <= total and total > 0):
            raise ValueError
        point.append(round(100 * (total - free) / total, 3))
    return point


def _snapshot(data, history):
    return json.dumps(dict(t=data["t"], values=data["values"], history=history),
                      separators=(",", ":"), allow_nan=False)


def _cached(path, now):
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.keys() != {"t", "values", "history"} or not isinstance(data["history"], list):
        raise ValueError
    latest = _reading(data, now)
    hours = {}
    for row in data["history"]:
        if not isinstance(row, list) or len(row) != 4:
            raise ValueError
        t = row[0]
        if type(t) is not int or not 0 < t <= data["t"]:
            raise ValueError
        for pct in row[1:3] if row[3] is None and t < data["t"] else row[1:]:
            if type(pct) not in (int, float) or not 0 <= pct <= 100 or round(pct, 3) != pct:
                raise ValueError
        hour = t // 3600
        if hour not in hours or hours[hour][0] <= t:
            hours[hour] = row
    if hours.get(data["t"] // 3600) != latest:
        raise ValueError
    return data, [hours[h] for h in sorted(hours) if hours[h][0] >= data["t"] - YEAR]


def sample_storage(config, state):
    """Return only validated JSON. A failed storage refresh must not stop GPU updates."""
    path = state / "storage.json"
    try:
        cached, history = _cached(path, time.time())
        stale = _snapshot(cached, history)
    except FileNotFoundError:
        history, stale = [], ""
    except Exception:
        # A transient read failure must never replace a year's measurements with one point.
        board_feed.log("storage=cache_unavailable")
        return ""

    try:
        payload = board_feed.ssh(config, "della-tridao-ts", "python3 -IB -", payload=COLLECT, timeout=12)
        data = json.loads(payload)
        now = time.time()
        point = _reading(data, now)
        t = point[0]
        if data.keys() != {"t", "values"} or now - t > 20 or (history and t <= history[-1][0]):
            return stale
        history = [row for row in history if t - YEAR <= row[0] and row[0] // 3600 < t // 3600]
        result = _snapshot(data, history + [point])
        board_feed.atomic_write(path, result)
        return result
    except Exception:
        board_feed.log("storage=refresh_failed")
        return stale
