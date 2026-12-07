"""Collect and serve the public view of the read-only board."""

import json
import os
import pwd
import re
import socket
import threading
import time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn

from . import bookings as bk
from . import core, metrics, sampler
from .board_view import HISTORY, PAST, ROBOTS, clock, in_use, render

THREADS = 16
CONN_DEADLINE_S = 15.0
REFRESH_S = 20.0
NETID = re.compile(r"[a-z][a-z0-9]{1,15}\Z")
BOOKING_STATES = {"standing", "pending", "conflicting", "objected", "over-budget", "lapsed", "released", "invalid"}

@lru_cache(maxsize=256)
def lab_user(user):
    """A netID for any account on the node. Who owns a GPU process is visible to everyone logged in there, so
    group membership does not decide it; only a name that is not an account or not netID-shaped is withheld."""
    if user and NETID.fullmatch(user):
        try:
            pwd.getpwnam(user)
            return user
        except KeyError:
            pass
    return "Unknown user"


def gpu_view(sample=None):
    if sample is None:
        sample = sampler.read_or_direct()
    cards = (sample or {}).get("gpus", [])
    main = {}
    for card in cards:
        if card["state"] != "ok":
            continue
        for proc in card["procs"]:
            if proc.get("type") in ("C", "C+G") or (proc["mem"] or 0) >= 256:
                key = (proc["pid"], proc.get("start_ticks"), proc.get("uid"))
                main.setdefault(key, set()).add(card["index"])
    models, gpus = set(), []
    for gpu in cards:
        models.add((gpu["model"].removeprefix("NVIDIA ").split() or ["GPU"])[0])
        users = {}
        display = False
        exited_count = exited_mb = 0
        for proc in gpu["procs"]:
            uid = None if proc.get("exited") else sampler.process_uid(proc)
            if uid is None and sampler.process_exited(proc, sample["boot_id"]):
                exited_count += 1
                exited_mb += proc["mem"] or 0
                continue
            key = (proc["pid"], proc.get("start_ticks"), proc.get("uid"))
            if (uid is not None and proc.get("type") == "G" and proc["mem"] is not None
                    and proc["mem"] < 256 and gpu["util"] == 0 and len(gpu["procs"]) == 1
                    and main.get(key, set()) - {gpu["index"]}):
                display = True
                continue
            user = lab_user(core.owner_name(uid) if uid is not None else None)
            users[user] = users.get(user, 0) + (proc["mem"] or 0)
        gpus.append(dict(gpu=gpu["index"], mem_mb=gpu["mem_used"] or 0, total_mb=gpu["mem_total"] or 0,
                         util=gpu["util"], users=users, available=gpu["state"] == "ok",
                         unattributed=bool(sampler.unattributed(gpu)), source=sample["source"]))
        if display:
            gpus[-1]["display_context"] = True
        if exited_count:
            gpus[-1]["exited"] = dict(count=exited_count, mem_mb=exited_mb)
    model = models.pop() if len(models) == 1 else "GPU"
    return model, gpus


def usage_history(now):
    """Read the private per-run telemetry tails and reduce them to host-wide GPU utilization by timestamp."""
    per_gpu = {}
    try:
        files = Path(core.STATE(), "usage").glob("*.jsonl")
        for path in files:
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_mtime < now - HISTORY:
                    continue
                with path.open("rb") as f:
                    size = f.seek(0, os.SEEK_END)
                    if size > 256 * 1024:
                        f.seek(size - 256 * 1024)
                        f.readline()
                    else:
                        f.seek(0)
                    for line in f:
                        try:
                            row = json.loads(line)
                            t = row["t"]
                            if type(t) is int and now - HISTORY <= t <= now:
                                for gpu, util in row["util"].items():
                                    if type(util) is int and 0 <= util <= 100:
                                        samples = per_gpu.setdefault(int(gpu), {})
                                        samples[t] = max(util, samples.get(t, 0))
                        except (AttributeError, KeyError, TypeError, ValueError):
                            continue
            except OSError:
                continue
    except OSError:
        pass
    return {gpu: sorted(samples.items()) for gpu, samples in sorted(per_gpu.items())}


def public_entries(entries, bookings):
    by_id = {b["id"]: b for b in bookings}
    output = []
    for e in entries:
        b = by_id.get(e.get("booking"))
        protected = (e["class"] == "scheduled" and b is not None and b["user"] == e["user"]
                     and b["active"] and set(e["gpus"]) <= set(b["gpus"]))
        output.append(dict(user=lab_user(e["user"]), gpus=e["gpus"], started=e["started"], until=e["until"],
                           state=e["state"], occupancy=e["occupancy"], idle=bool(e.get("idle")), protected=protected,
                           **{"class": e["class"]}))
    return output


def public_bookings(bookings, now):
    return [
        dict(user=lab_user(b["user"]), gpus=b["gpus"], start=b["start"], end=b["end"],
             state="released" if b["state"] == "lapsed" and b.get("released_from") else b["state"],
             objection_close=b.get("objection_close"),
             objections=[dict(user=lab_user(o["user"])) for o in b["objections"]])
        for b in bookings if b["state"] in BOOKING_STATES and now - PAST < b.get("released_from", b["end"]) and b["start"] < now + 7 * 86400
    ]


def collect(conf, *, history=True):
    now = core.now()
    data = dict(t=now, host=core.HOST, board="", model="GPUs", entries=[], bookings=[], gpus=[], notices=[])
    ngpus, local_entries = 0, []
    ledger, remaining = [], {}
    cap = core.DEFAULT_LIMITS["budget_gpu_h"]
    try:
        with core.Board.from_conf(conf) as b:
            if not b.ok or b.pending:
                raise core.Refused("board identity changed")
            ngpus = b.ngpus
            entries = bk.entries_with_occupancy(b)
            if b.host == core.HOST:
                local_entries = entries
            seen = (core.read_private(bk.seen_file(b)) or {}).get("slots", {})
            bookings = bk.evaluate(b, now, seen=seen, entries=entries, record=False)
            cap = b.limits["budget_gpu_h"]
            ledger = [dict(row, user=lab_user(row["user"])) for row in bookings
                      if row["state"] in ("standing", "lapsed") and row["start"] < now
                      and row["end"] > now - metrics.WEEK]
            carried = {user: bk.previous_usage(b, now, user) for user in b.origin.get("usage", {})}
            remaining = {lab_user(u): v for u, v in metrics.budget_remaining(now, bookings, carried, b.limits).items()}
            data.update(board=b.path, entries=public_entries(entries, bookings),
                        bookings=public_bookings(bookings, now))
            if b.warnings:
                data["notices"].append("Some board records could not be read.")
    except (OSError, core.Refused):
        data["notices"].append("Board records unavailable.")
    try:
        sample = sampler.read_or_direct()
        data["model"], data["gpus"] = gpu_view(sample or {})
        if not data["gpus"]:
            raise ValueError("empty GPU listing")
        data["stalled_releases"] = [
            dict(user=lab_user(hold["user"]), gpus=hold["gpus"], seconds=hold["seconds"])
            for hold in sampler.stalled_releases(local_entries, sample, now)]
        for hold in data["stalled_releases"]:
            data["notices"].append(f"{hold['user']} stopping for {hold['seconds'] // 60} min with "
                                   f"empty GPUs {core.gpu_text(hold['gpus'])}")
    except (OSError, ValueError):
        data["notices"].append("Live GPU readings unavailable.")
    indexed = {g["gpu"]: g for g in data["gpus"]}
    for g in range(ngpus):
        indexed.setdefault(g, dict(gpu=g, available=False, users={}, util=None, mem_mb=0, total_mb=0))
    data["gpus"] = [indexed[g] for g in sorted(indexed)]
    apply_availability(data, metrics.legacy_until(now))
    data["metrics"] = metrics.summarize(metrics.read(metrics.history_dir(), now), now, ngpus, ledger)
    budget = data["metrics"]["bookings"]
    for user in sorted(set(remaining) | set(budget) | (set(data["metrics"]["accounts"]) - {"Unknown user"})):
        budget.setdefault(user, dict(booked_gpu_h=0, owner_present_pct=None))
        budget[user]["remaining_gpu_h"] = remaining.get(user, cap)
    data["metrics"]["budget_gpu_h"] = cap
    if history:
        data["usage"] = usage_history(now)
    return data


def apply_availability(data, old, k=4):
    """Forecast the next instant with k unclaimed GPUs using known end times and standing windows."""
    now = data["t"]
    availability, event_times = [], {now}
    for gpu in data["gpus"]:
        i = gpu["gpu"]
        entries = [e for e in data["entries"] if i in e["gpus"]]
        live = [e for e in entries if e["occupancy"] == "live" and e["state"] != "needs-reconcile"]
        live_users = {e["user"] for e in live}
        old_users = {u: end for u, end in old.get(i, {}).items() if u in gpu["users"] and u not in live_users}
        gpu["old_board"] = sorted(old_users)
        use = in_use(gpu)
        unknown = (not gpu["available"] or gpu.get("unattributed") or gpu.get("exited")
                   or any(e["state"] == "needs-reconcile" or e["occupancy"] != "live" for e in entries)
                   or any(e["until"] <= now for e in live) or None in old_users.values()
                   or any(u not in live_users and u not in old_users for u in gpu["users"])
                   or (use and not gpu["users"] and not live))
        end = max([now, *(e["until"] for e in live), *(end for end in old_users.values() if end is not None)])
        gpu["eta_unknown"] = bool(unknown)
        gpu["expected_release"] = end if end > now and not unknown else None
        standing, pending = [], []
        for b in data["bookings"]:
            if i not in b["gpus"] or b["end"] <= now:
                continue
            if b["state"] == "standing":
                standing.append((max(b["start"], b["objection_close"] or b["start"]), b["end"], b["user"]))
            elif b["state"] == "pending":
                pending.append((b["start"], b["end"], b["user"]))
        gpu["standing"] = min(standing, default=None)
        gpu["pending"] = min(pending, default=None)
        gpu["reserved"] = any(a <= now < z for a, z, _ in standing)
        if not unknown:
            windows = [(a, z) for a, z, _ in standing if a < z]
            availability.append((end, windows))
            event_times.add(end)
            event_times.update(z for _, z in windows)
    def free(t):
        return sum(end <= t and not any(a <= t < z for a, z in windows) for end, windows in availability)

    data["free_now"] = free(now)
    data["next_four"] = next((t for t in sorted(event_times) if free(t) >= k), None)


def public_feed(data):
    """Project a board reading onto the fields displayed by the public page."""
    def netid(user):
        return user if NETID.fullmatch(user) else "Unknown user"

    gpus = []
    for gpu in data["gpus"]:
        users = {}
        for user, mem in gpu["users"].items():
            name = netid(user)
            users[name] = users.get(name, 0) + mem
        gpus.append(dict(gpu=gpu["gpu"], mem_mb=gpu["mem_mb"], total_mb=gpu["total_mb"],
                         util=gpu["util"], users=users, available=gpu["available"]))
        if gpu.get("source"):
            gpus[-1].update(source=gpu["source"], unattributed=gpu["unattributed"])
        if gpu.get("exited"):
            gpus[-1]["exited"] = gpu["exited"]
        for key in ("display_context", "eta_unknown", "expected_release", "reserved"):
            if key in gpu:
                gpus[-1][key] = gpu[key]
        if gpu.get("old_board"):
            gpus[-1]["old_board"] = [netid(u) for u in gpu["old_board"]]
        for key in ("standing", "pending"):
            if gpu.get(key):
                a, z, u = gpu[key]
                gpus[-1][key] = [a, z, netid(u)]
    entries = [dict(user=netid(entry["user"]), gpus=entry["gpus"], started=entry["started"], until=entry["until"],
                    state=entry["state"], kind="scheduled" if entry["protected"] else "backfill")
               for entry in data["entries"]]
    bookings = [dict(user=netid(booking["user"]), gpus=booking["gpus"], start=booking["start"], end=booking["end"],
                     state=booking["state"], objection_close=booking["objection_close"])
                for booking in data["bookings"] if booking["state"] in BOOKING_STATES]
    result = dict(t=data["t"], board=data["board"], gpus=gpus, entries=entries, bookings=bookings)
    for key in ("model", "free_now", "next_four", "metrics"):
        if key in data:
            result[key] = data[key]
    result["stalled_releases"] = [
        dict(user=netid(hold["user"]), gpus=hold["gpus"], seconds=hold["seconds"])
        for hold in data.get("stalled_releases", [])]
    return result


class Page:
    def __init__(self, collect_fn):
        self.collect_fn = collect_fn
        self.html, self.ok_at, self.err = None, 0.0, None
        self.lock = threading.Lock()

    def refresh(self):
        try:
            h = render(self.collect_fn())
            with self.lock:
                self.html, self.ok_at, self.err = h, time.time(), None
        except Exception:  # preserve the last good page without exposing diagnostics
            with self.lock:
                self.err = True

    def loop(self):
        while True:
            self.refresh()
            time.sleep(REFRESH_S)

    def current(self):
        with self.lock:
            h, err, at = self.html, self.err, self.ok_at
        if h is None:
            return 503, "<p>Board data unavailable. Try again in a few seconds.</p>"
        if err:
            banner = f"<p class=warn>Board refresh failed. Showing data from {clock(at)} ET.</p>"
            h = h.replace('<div class="notes" role="status">', '<div class="notes" role="status">' + banner, 1)
        return 200, h


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, threads=THREADS, deadline=CONN_DEADLINE_S):
        super().__init__(addr, handler)
        self.slots = threading.BoundedSemaphore(threads)
        self.deadline = deadline

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(0.1)
                request.sendall((f"HTTP/1.0 503 Service Unavailable\r\nX-Robots-Tag: {ROBOTS}\r\n"
                                 "Content-Length: 0\r\nConnection: close\r\n\r\n").encode())
            except OSError:
                pass
            self.shutdown_request(request)
            return
        timer = threading.Timer(self.deadline, self._cut, (request,))
        timer.daemon = True
        timer.start()

        def work():
            try:
                self.finish_request(request, client_address)
            except Exception:
                pass
            finally:
                timer.cancel()
                self.shutdown_request(request)
                self.slots.release()
        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _cut(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def make_handler(page):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def end_headers(self):
            self.send_header("X-Robots-Tag", ROBOTS)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            super().end_headers()

        def parse_request(self):
            if not super().parse_request():
                return False
            if self.command != "GET":
                self._send(405, "Read-only page.\n", "text/plain; charset=utf-8")
                return False
            return True

        def _send(self, code, body, ctype="text/html; charset=utf-8"):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if code == 405:
                self.send_header("Allow", "GET")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_GET(self):
            target = self.requestline.split()[1]
            if target.split("?", 1)[0] != "/":
                return self._send(404, "not found\n", "text/plain; charset=utf-8")
            self._send(*page.current())

    return H


def serve(port=8300, host="127.0.0.1", collect_fn=None, threads=THREADS, deadline=CONN_DEADLINE_S):
    conf = core.load_conf()
    page = Page(collect_fn or (lambda: collect(conf)))
    srv = Server((host, port), make_handler(page), threads, deadline)
    threading.Thread(target=page.loop, daemon=True).start()
    return srv, page
