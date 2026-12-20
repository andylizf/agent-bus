"""Public B300 filesystem totals, per-user TRIDAO usage and hourly usage history.

values: shared-disk space, shared-disk files, then della-tridao /scratch, /tmp, / and /var. The page warns about
any of them; history keeps only the first three.
"""

import json
import re
import time

import board_feed


YEAR = 365 * 86400
USERS_KEEP = 86400   # a per-user table this old is dropped rather than shown while the quota metrics stay unreachable
NETID = re.compile(r"[a-z][a-z0-9]{1,15}")
COLLECT = r'''
import json
import os
import pwd
import subprocess
import time
import urllib.parse
import urllib.request

def filesystem(path, expected):
    kind = subprocess.check_output(["findmnt", "-no", "FSTYPE", "-T", path], text=True)
    if kind.strip() != expected:
        raise SystemExit(1)
    return os.statvfs(path)

def space(fs):
    return [fs.f_bavail * fs.f_frsize, fs.f_blocks * fs.f_frsize]

def quota(metric, offset=""):
    # The cluster's GPFS quota metrics, the source `checkquota` reads; GPFS charges each file to its owner.
    expr = metric + '{filesetname="TRIDAO",fs="della.gpfs",quota_type="USR"}' + offset
    url = "http://cluster-stats:8480/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(url, timeout=4) as response:
        return {m["metric"]["uid"]: float(m["value"][1]) for m in json.load(response)["data"]["result"]}

def users():
    size = quota("gpfs_quota_block_usage_bytes")
    files = quota("gpfs_quota_files_usage")
    week = quota("gpfs_quota_block_usage_bytes", " offset 7d")
    files_week = quota("gpfs_quota_files_usage", " offset 7d")
    rows = []
    for uid, used in size.items():
        if used < 2 ** 30:
            continue
        try:
            name = pwd.getpwuid(int(uid)).pw_name
        except (KeyError, ValueError):
            continue
        count = int(files.get(uid, 0))
        rows.append([name, int(used), count, int(used - week[uid]) if uid in week else None,
                     count - int(files_week[uid]) if uid in files and uid in files_week else None])
    return sorted(rows, key=lambda row: -row[1])

try:
    by_user = dict(t=int(time.time()), rows=users())
except Exception:
    by_user = None   # totals still publish while the quota metrics are unreachable
# Measured after the quota queries, so the publisher's 20 s freshness check covers only the ssh hop.
shared = filesystem("/scratch/gpfs/TRIDAO", "gpfs")
local = filesystem("/scratch", "xfs")
values = [space(shared), [shared.f_favail, shared.f_files], space(local)]
values += [space(filesystem(path, "xfs")) for path in ("/tmp", "/", "/var")]
reading = dict(t=int(time.time()), values=values)
if by_user is not None:
    reading["users"] = by_user
print(json.dumps(reading))
'''


def _reading(data, now):
    t, values = data["t"], data["values"]
    if type(t) is not int or not 0 < t <= now + 2:
        raise ValueError
    # Six pairs; a cache written before /tmp, / and /var were sampled holds three.
    if not isinstance(values, list) or len(values) not in (3, 6):
        raise ValueError
    point = [t]
    for pair in values:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError
        free, total = pair
        # The page reads these as JavaScript numbers, exact only below 2**53.
        if type(free) is not int or type(total) is not int or not (0 <= free <= total and 0 < total < 2 ** 53):
            raise ValueError
        point.append(round(100 * (total - free) / total, 3))
    return point[:4]


def _users(users, t):
    if not isinstance(users, dict) or users.keys() != {"t", "rows"} or not isinstance(users["rows"], list):
        raise ValueError
    if type(users["t"]) is not int or not 0 < users["t"] <= t or len(users["rows"]) > 500:
        raise ValueError
    for row in users["rows"]:
        # Five fields; a table cached before the 7-day file change was collected holds four.
        if not isinstance(row, list) or len(row) not in (4, 5) or type(row[0]) is not str \
                or not NETID.fullmatch(row[0]):
            raise ValueError
        if any(type(v) is not int or v < 0 for v in row[1:3]) or any(v is not None and type(v) is not int
                                                                   for v in row[3:]):
            raise ValueError
    return users


def _snapshot(data, history, users=None):
    out = dict(t=data["t"], values=data["values"], history=history)
    if users is not None:
        out["users"] = users
    return json.dumps(out, separators=(",", ":"), allow_nan=False)


def _cached(path, now):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not {"t", "values", "history"} <= data.keys() <= {"t", "values", "history", "users"} \
            or not isinstance(data["history"], list):
        raise ValueError
    latest = _reading(data, now)
    if "users" in data:
        _users(data["users"], data["t"])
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
        kept = cached.get("users")
        stale = _snapshot(cached, history, kept)
    except FileNotFoundError:
        history, stale, kept = [], "", None
    except Exception:
        # A transient read failure must never replace a year's measurements with one point.
        board_feed.log("storage=cache_unavailable")
        return ""

    try:
        payload = board_feed.ssh(config, "della-tridao-ts", "python3 -IB -", payload=COLLECT, timeout=20)
        data = json.loads(payload)
        now = time.time()
        point = _reading(data, now)
        t = point[0]
        if not {"t", "values"} <= data.keys() <= {"t", "values", "users"} or now - t > 20 \
                or (history and t <= history[-1][0]):
            return stale
        users = _users(data["users"], t) if "users" in data else kept
        if users is not None and t - users["t"] > USERS_KEEP:
            users = None
        history = [row for row in history if t - YEAR <= row[0] and row[0] // 3600 < t // 3600]
        result = _snapshot(data, history + [point], users)
        board_feed.atomic_write(path, result)
        return result
    except Exception:
        board_feed.log("storage=refresh_failed")
        return stale
