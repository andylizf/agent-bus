"""Bookings as public notices: receipts in an append-only sequence, the objection window, limits and booking states.

A booking revision is published when a receipt naming its sha256 is claimed in seq/<k>/<n> by link (the filesystem's
EEXIST race assigns the slot, so no writer picks its place). States, computed in this order (design 4.2):
unpublished, invalid / over-budget, conflicting, objected, pending, standing (and lapsed by an owner-authored narrowing revision).
"""
import fcntl, hashlib, json, os, secrets, time
from functools import wraps

from . import core
from .core import Refused, dumps, now

SEEN_GAP_S = 30          # a reader that read the sequence this recently is watching: new slots are arrivals it saw
IDLE_FLOOR_MIB = 256     # Allow the driver's baseline allocation on an otherwise idle card.
SEEN_KEEP_S = 9 * 86400  # slots-seen records older than this are dropped (every booking they could order has ended)
CHAIN_MAX = 4            # previous revisions a narrowing revision may carry


# ------------------------------------------------------------------------------------------------ receipts

def claim_receipt(board, kind, rid, revision):
    """Claim the next free slot for a receipt; returns the slot."""
    board.writable()
    recs = board.receipts()
    n = max(recs, default=0) + 1
    for _ in range(10000):
        k = n // 10000
        bfd = board.dir("seq", str(k))
        if bfd is None or os.fstat(bfd).st_uid != board.creator:
            raise Refused(f"receipt block seq/{k} is missing or not the board creator's: the board needs more blocks "
                          f"(setup-board.sh --add-blocks)")
        body = dict(slot=n, kind=kind, id=rid, revision=revision, user=core.USER, created=now())
        try:
            core.publish(bfd, str(n), dumps(body))
            return n
        except FileExistsError:
            n += 1
    raise Refused("could not claim a receipt slot")


def seen_file(board):
    suffix = f"-{board.fsid}-{board.ino}" if getattr(board, "origin", None) else ""
    return os.path.join(core.STATE(), f"slots{suffix}.json")


def seen_update(board, receipts):
    """Record each receipt slot this user has read, scoped to the receipt sequence: {slot: {sha, first_seen, rec}}.
    first_seen is an observed arrival only when the previous
    read was at most SEEN_GAP_S ago; otherwise it is None and the sequence time t(n) alone applies."""
    d = core.private_dir()
    lock = open(os.path.join(d, "slots.lock"), "a+")
    try:
        fcntl.lockf(lock, fcntl.LOCK_EX)
        path = seen_file(board)
        data = core.read_private(path) or {}
        slots = data.get("slots") or {}
        t = time.time()
        last = data.get("last_read")
        watching = isinstance(last, (int, float)) and t - last <= SEEN_GAP_S
        for slot, r in receipts.items():
            s = str(slot)
            if s not in slots:
                slots[s] = dict(sha=r["_sha"], first_seen=t if watching else None, rec=t)
        for s in [s for s, v in slots.items() if t - (v.get("rec") or 0) > SEEN_KEEP_S]:
            del slots[s]
        core.write_private(path, dict(slots=slots, last_read=t))
        return slots
    finally:
        lock.close()


def sequence_times(receipts, seen):
    """{slot: (reader receipt time, replaced)}: t(n) = max(created(n), t(n-1)) along the sequence; a reader that saw
    the slot arrive also takes the later of t(n) and its first sight; a slot whose receipt differs from what this
    reader recorded for it is replaced."""
    out, prev = {}, None
    for slot in sorted(receipts):
        r = receipts[slot]
        tn = r["created"] if prev is None else max(r["created"], prev)
        prev = tn
        rec = (seen or {}).get(str(slot))
        replaced = bool(rec) and rec.get("sha") != r["_sha"]
        tr = max(tn, rec["first_seen"]) if rec and rec.get("first_seen") else tn
        out[slot] = (tr, replaced)
    return out


# ------------------------------------------------------------------------------------------------ states

def overlap(a, b):
    return a["start"] < b["end"] and b["start"] < a["end"] and bool(set(a["gpus"]) & set(b["gpus"]))


def narrows(new, old):
    return set(new["gpus"]) <= set(old["gpus"]) and new["start"] >= old["start"] and new["end"] <= old["end"]


def gpu_hours_in(b, s0, s1):
    return max(0, min(b["end"], s1) - max(b["start"], s0)) * len(b["gpus"]) / 3600.0


def over_budget(mine, b, lim):
    """True when adding b to the owner's counted bookings `mine` puts some 7-day span over the budget."""
    span = lim["budget_span_s"]
    allb = mine + [b]
    starts = {x["start"] for x in allb} | {x["end"] - span for x in allb}
    for s in starts:
        if sum(gpu_hours_in(x, s, s + span) for x in allb) > lim["budget_gpu_h"] + 1e-9:
            return True
    return False


def previous_usage(board, t, user):
    usage = getattr(board, "origin", {}).get("usage", {})
    cutoff = t - board.limits["budget_span_s"]
    return [dict(start=b["start"], end=b["end"], gpus=range(b["gpus"]))
            for b in usage.get(user, []) if b["charged"] and b["end"] > cutoff]


def cutover_budget(board, rows, t):
    """Keep the booked intervals required to evaluate the same rolling budget across cutover."""
    span = board.limits["budget_span_s"]
    usage = {}

    def carry(user, b):
        usage.setdefault(user, []).append(dict(start=b["start"], end=b["end"], gpus=len(b["gpus"]), charged=True))

    for user in getattr(board, "origin", {}).get("usage", {}):
        for b in previous_usage(board, t, user):
            carry(user, b)
    for b in rows:
        if b["state"] in ("standing", "lapsed") and b["end"] > t - span:
            carry(b["user"], b)
    return dict(usage=usage)


def evaluate(board, t=None, seen=None, entries=None, sticky_lapsed=(), receipts=None, record=True, cache=None):
    """Every booking file on the board with its state. Returns a list of dicts: the booking's fields plus slot,
    order, revision, receipt_time, objection_close, state, why, objections."""
    t = now() if t is None else t
    lim = board.limits
    recs = receipts if receipts is not None else board.receipts(cache)
    if seen is None and record:
        seen = seen_update(board, recs)
    times = sequence_times(recs, seen)
    by_rev = {}
    for slot in sorted(recs):
        r = recs[slot]
        by_rev.setdefault((r["kind"], r["id"], r["revision"], r["user"]), []).append(slot)

    def receipt_of(kind, rid, rev, user):
        """Lowest slot for this revision whose receipt is not replaced, and whether a replaced one was met."""
        for slot in by_rev.get((kind, rid, rev, user), []):
            if not times[slot][1]:
                return slot, False
            return slot, True
        return None, False

    objs = {}
    for o in board.objections():
        slot, repl = receipt_of("objection", o["id"], o["_sha"], o["user"])
        if slot is None or repl:
            continue
        objs.setdefault((o["booking"], o["booking_revision"]), []).append(dict(o, _slot=slot))

    def objections_for(b, rev, close):
        got, users = [], set()
        for o in sorted(objs.get((b["id"], rev), []), key=lambda o: o["_slot"]):
            if o["user"] == b["user"] or o["user"] in users:
                continue
            if times[o["_slot"]][0] < close:
                users.add(o["user"])
                got.append(dict(id=o["id"], user=o["user"], reason=o["reason"], slot=o["_slot"]))
        return got

    revoked = set()   # bookings whose predecessor turned out not to have been standing: no inheritance

    def base(b, rev, depth=0):
        """Receipt facts of one revision: slot, receipt time, close, order slot, objections, inherited."""
        slot, repl = receipt_of("booking", b["id"], rev, b["user"])
        if slot is None:
            return None
        rt = times[slot][0]
        info = dict(slot=slot, order=slot, receipt_time=rt, objection_close=rt + b["objection_s"], replaced=repl,
                    inherited=False)
        prev = b.get("previous")
        if isinstance(prev, str) and depth < CHAIN_MAX and not (depth == 0 and b["id"] in revoked):
            try:
                pb = json.loads(prev)
            except ValueError:
                pb = None
            if (isinstance(pb, dict) and core.check_booking(pb, board.ngpus) and pb["id"] == b["id"]
                    and pb["user"] == b["user"]):
                prev_rev = hashlib.sha256(prev.encode()).hexdigest()
                pi = base(pb, prev_rev, depth + 1)
                if (pi and pi["slot"] < slot and not pi["replaced"] and pi["objection_close"] <= rt
                        and not objections_for(pb, prev_rev, pi["objection_close"]) and narrows(b, pb)):
                    info.update(order=pi["order"], objection_close=pi["objection_close"], inherited=True,
                                inherits=prev_rev, pred=pb, pred_info=pi,
                                lineage=[prev_rev] + pi.get("lineage", []))
        return info

    def invalid_why(b, receipt_time):
        if b["end"] <= b["start"]:
            return "ends before it starts"
        if b["end"] - b["start"] > lim["max_len_s"]:
            return f"longer than {lim['max_len_s'] // 3600} h"
        if b["start"] > receipt_time + lim["horizon_s"]:
            return f"starts more than {lim['horizon_s'] // 86400} days after its receipt"
        if b["objection_s"] < lim["min_objection_s"]:
            return f"objection window under {lim['min_objection_s'] // 60} min"
        return None

    def compute():
        rows = []
        for b in board.bookings_raw():
            rev = b["_sha"]
            info = base(b, rev)
            row = dict(core.clean(b), revision=rev)
            row.pop("previous", None)
            released_from = row.get("released_from")
            if (type(released_from) is not int or not row["start"] < row["end"] < released_from
                    or released_from - row["start"] > lim["max_len_s"]):
                row.pop("released_from", None)
                row.pop("released_revision", None)
            if info is None:
                row.update(state="unpublished", why="no receipt names this revision", slot=None, order=None)
                rows.append(row)
                continue
            row.update(slot=info["slot"], order=info["order"], receipt_time=info["receipt_time"],
                       objection_close=info["objection_close"], inherited=info["inherited"],
                       _pred=info.get("pred"), _pred_info=info.get("pred_info"),
                       lineage=info.get("lineage", []) if info["inherited"] else [])
            if info["replaced"]:
                row.update(state="invalid", why=f"receipt slot {info['slot']} was replaced since this reader saw it")
            elif invalid_why(b, info["receipt_time"]):
                row.update(state="invalid", why=invalid_why(b, info["receipt_time"]))
            rows.append(row)

        # receipt order: conflicts and the budget are decided earliest first
        live = sorted([r for r in rows if "state" not in r], key=lambda r: (r["order"], r["slot"]))
        counted = {}      # user -> bookings counted against the budget
        blockers = []     # earlier bookings that make later overlapping ones conflicting
        for r in live:
            r["objections"] = [] if r.get("inherited") else objections_for(r, r["revision"], r["objection_close"])
            if r.get("inherited"):  # inherited objections never count: the narrowed revision was standing
                r["objections"] = []
            conflict = next((o for o in blockers if o["user"] != r["user"] and overlap(o, r)), None)
            if conflict:
                r.update(state="conflicting", why=f"overlaps {conflict['id']} ({conflict['user']}), received earlier")
                blockers.append(r)
                continue
            if r["objections"]:
                o = r["objections"][0]
                r.update(state="objected", why=f"objection by {o['user']}: {o['reason']}")
                continue
            if r["user"] not in counted:
                counted[r["user"]] = previous_usage(board, t, r["user"])
            mine = counted[r["user"]]
            if over_budget(mine, r, lim):
                r.update(state="over-budget", why=f"over {lim['budget_gpu_h']:g} GPU-h in a 7-day span")
                continue
            mine.append(r)
            blockers.append(r)
            if t < r["objection_close"]:
                r.update(state="pending", why="objection window open")
            else:
                r.update(state="standing", why="")
        return rows

    def predecessor_standing(r, rows):
        """A narrowing revision inherits only from a predecessor that was standing in full: valid under the limits,
        not objected (checked in base), not conflicting with another user's earlier booking, within the budget."""
        links, pb, pi = [], r["_pred"], r["_pred_info"]
        while pb is not None:              # every ancestor in the chain, each with its own receipt slot
            links.append((pb, pi))
            pb, pi = (pi.get("pred"), pi.get("pred_info")) if pi.get("inherited") else (None, None)
        mine = [o for o in rows if o["user"] == r["user"] and o["id"] != r["id"]
                and o.get("state") in ("standing", "pending", "lapsed")]
        mine += previous_usage(board, t, r["user"])
        for pb, pi in links:
            if invalid_why(pb, pi["receipt_time"]) or over_budget(mine, pb, lim):
                return False
            for o in rows:
                if (o["id"] != r["id"] and o["user"] != r["user"] and o.get("order") is not None
                        and o["order"] < pi["slot"] and o.get("state") in ("standing", "pending", "lapsed", "conflicting")
                        and overlap(o, pb)):
                    return False
        return True

    for _ in range(CHAIN_MAX + 2):
        rows = compute()
        bad = [r["id"] for r in rows if r.get("inherited") and not predecessor_standing(r, rows)]
        if not bad:
            break
        revoked.update(bad)
    arrived = {}
    for x in (board.arrivals() if hasattr(board, "arrivals") else []):
        arrived.setdefault(x["id"], []).append(x)
    for r in rows:
        r.setdefault("objections", [])
        if r["state"] in ("standing", "pending") and "released_from" in r and t >= r["end"]:
            r.update(state="lapsed", why="Ended before its booked end; the time used stays charged")
        elif r["state"] == "standing":
            lapse_at = max(r["start"], r["objection_close"]) + lim["lapse_s"]
            revs = [r["revision"]] + (r.get("lineage") or [])
            if any(f"{r['id']}@{v}" in sticky_lapsed for v in revs):     # remembered for this revision only
                r.update(state="lapsed", why="no run of its owner on it within the no-show limit")
            elif t >= lapse_at and entries is not None and not any(
                    e.get("booking") == r["id"] and e["user"] == r["user"] and e["state"] in ("running", "waiting-handoff")
                    and e.get("booking_revision") in revs and set(e.get("gpus") or []) <= set(r["gpus"])
                    and e.get("occupancy") == "live" and e["started"] <= lapse_at for e in entries) and not any(
                    x["user"] == r["user"] and x["revision"] in [r["revision"]] + (r.get("lineage") or [])
                    and max(r["start"], r["objection_close"]) - lim["lapse_s"] <= x["arrived"] <= lapse_at
                    for x in arrived.get(r["id"], [])):
                r.update(state="lapsed", why=f"no run of its owner on it by {time.strftime('%H:%M', time.localtime(lapse_at))}")
            r["lapse_at"] = lapse_at
        r["active"] = r.get("state") == "standing" and max(r["start"], r["objection_close"]) <= t < r["end"]
    for r in rows:
        r.pop("_pred", None)
        r.pop("_pred_info", None)
    return sorted(rows, key=lambda r: (r.get("order") or 1 << 60, r["id"]))


def entries_with_occupancy(board):
    out = []
    for e in board.entries():
        e = dict(e)
        age = board.heartbeat_age(e)
        e["heartbeat_age"] = None if age is None else int(age)
        e["occupancy"] = "live" if age is not None and age < core.HB_STALE_S() else "unknown"
        out.append(e)
    return out


def standing_active_on(rows, gpus, t, exclude=None):
    """Standing, active, unlapsed bookings on any of `gpus` at time t, other than `exclude`."""
    return [r for r in rows if r.get("state") == "standing" and r["id"] != exclude and set(r["gpus"]) & set(gpus)
            and max(r["start"], r["objection_close"]) <= t < r["end"]]


# ------------------------------------------------------------------------------------------------ publishing

def parse_when(text):
    """Round 1 booking times: ISO 8601 with an offset, or epoch seconds."""
    from datetime import datetime
    s = str(text).strip()
    if s.isdigit():
        return int(s)
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise Refused(f"cannot read time {text!r}: give ISO 8601 with an offset (2026-11-24T22:00-05:00) or epoch "
                      f"seconds") from None
    if d.tzinfo is None:
        raise Refused(f"{text!r} has no UTC offset; round 1 takes ISO times with an offset or epoch seconds")
    return int(d.timestamp())


def parse_duration(text):
    s = str(text).strip().lower()
    mult = {"s": 1, "m": 60, "h": 3600}
    try:
        return int(float(s[:-1]) * mult[s[-1]]) if s and s[-1] in mult else int(s)
    except ValueError:
        raise Refused(f"cannot read duration {text!r}: like 30m, 600s or 1h") from None


def booking_write(fn):
    """Serialize this account's booking revisions with its local sampler."""
    @wraps(fn)
    def locked(board, *args, **kwargs):
        with open(os.path.join(core.private_dir(), "bookings.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return fn(board, *args, **kwargs)
    return locked


@booking_write
def publish_booking(board, gpus, start, end, objection_s=None, kind="other", note="", source="cli", ref=None,
                    slug=None, revise=None):
    """Publish a booking (or a revision of one's own booking) and claim its receipt. Refuses what the limits make
    invalid or over budget."""
    board.writable()
    lim = board.limits
    objection_s = lim["default_objection_s"] if objection_s is None else objection_s
    t = now()
    if kind not in core.KINDS:
        raise Refused(f"kind must be one of {', '.join(core.KINDS)}")
    if not core.note_ok(note):
        raise Refused(f"note: at most {core.NOTE_MAX} characters, no control characters")
    if end <= start:
        raise Refused("the booking ends before it starts")
    if end - start > lim["max_len_s"]:
        raise Refused(f"a booking covers at most {lim['max_len_s'] // 3600} h")
    if start > t + lim["horizon_s"]:
        raise Refused(f"a booking starts at most {lim['horizon_s'] // 86400} days ahead")
    if objection_s < lim["min_objection_s"]:
        raise Refused(f"the objection window is at least {lim['min_objection_s'] // 60} min")
    if end <= t:
        raise Refused("the booking ends in the past")
    fd = board.wdir("bookings")
    previous = None
    if revise:
        core.component(revise, "booking id")
        r = core.read_file(fd, f"{revise}.json")
        if r is None or r[1].st_uid != core.UID:
            raise Refused(f"no booking {revise} of yours")
        prev = json.loads(r[0])
        if prev.get("released_from"):
            raise Refused("a released booking cannot be revised; publish a new booking")
        previous, bid, created = r[0].decode(), revise, prev.get("created", t)
        # a chain longer than CHAIN_MAX is cut: the oldest revisions drop out of it
        depth, p = 0, prev
        while isinstance(p.get("previous"), str) and depth < CHAIN_MAX:
            depth += 1
            p = json.loads(p["previous"])
        if depth >= CHAIN_MAX - 1:
            previous = None
    else:
        bid, created = core.new_id(slug or note or "book", t), t
    b = dict(id=bid, user=core.USER, gpus=sorted(gpus), start=int(start), end=int(end), created=created,
             objection_s=int(objection_s), kind=kind, note=note, source=source, ref=ref, schema=core.SCHEMA)
    if previous:
        b["previous"] = previous
    entries = entries_with_occupancy(board)
    rows = evaluate(board, t, entries=entries)
    if revise:
        cur = next((r for r in rows if r["id"] == bid), None)
        if board.warnings or cur is None:
            raise Refused(f"the board could not be read in full; booking {bid} is left as it is, try again")
        if cur["state"] in COUNTED and cur["start"] < t:
            # a new revision replaces the old one in every reader's count: rewriting the start or the GPUs of a
            # started booking would give back hours already booked
            raise Refused(f"booking {bid} has started: `bus unbook {bid}` ends it now and keeps the time used so far "
                          f"charged; book again for more time")
    mine = [r for r in rows if r["user"] == core.USER and r["id"] != bid
            and r.get("state") in ("pending", "standing", "lapsed")]
    mine += previous_usage(board, t, core.USER)
    if over_budget(mine, b, lim):
        raise Refused(f"over your budget: {lim['budget_gpu_h']:g} GPU-h of bookings in any 7-day span")
    data = dumps(b)
    if revise:
        core.replace(fd, f"{bid}.json", data)
    else:
        for _ in range(5):
            try:
                core.publish(fd, f"{bid}.json", data)
                break
            except FileExistsError:   # two bookings in the same second with the same slug
                bid = f"{core.new_id(slug or note or 'book', t)}-{secrets.token_hex(2)}"
                b["id"] = bid
                data = dumps(b)
        else:
            raise Refused("could not find a free booking id")
    rev = hashlib.sha256(data).hexdigest()
    slot = claim_receipt(board, "booking", bid, rev)
    board.log("book", booking=bid, slot=slot, gpus=core.gpu_text(gpus), start=start, end=end, revision=rev[:12])
    rows = evaluate(board, now(), entries=entries)
    me = next((r for r in rows if r["id"] == bid), None) or {}
    others = [r for r in rows if r["id"] != bid and r.get("state") in ("pending", "standing") and overlap(r, b)]
    return dict(id=bid, slot=slot, revision=rev, state=me.get("state"), why=me.get("why"),
                objection_close=me.get("objection_close"), start=b["start"], end=b["end"],
                overlaps=[dict(id=o["id"], user=o["user"], state=o["state"]) for o in others])


def record_arrival(board, booking_id, revision, entry_id, run, t=None):
    """The owner's persisted fact that a run of theirs was on this revision of the booking by its no-show limit, so a
    reader after the run ended does not read it as lapsed. Bound to the revision (arrivals/<id>@<revision16>.json): a
    rescheduled booking is a new revision and needs its own arrival."""
    board.writable()
    fd = board.dir("arrivals")
    if fd is None:
        return False
    key = f"{core.component(booking_id, 'booking id')}@{revision[:16]}"
    rec = dict(id=booking_id, key=key, revision=revision, user=core.USER, entry=entry_id, run=run,
               arrived=int(t or now()), schema=core.SCHEMA)
    try:
        core.publish(fd, f"{key}.json", dumps(rec))
    except FileExistsError:
        pass
    return True


def publish_objection(board, booking_id, reason):
    board.writable()
    core.component(booking_id, "booking id")
    reason = " ".join(str(reason or "").split())
    if not reason:
        raise Refused("an objection needs a reason (--reason)")
    if len(reason) > core.REASON_MAX:
        raise Refused(f"reason: at most {core.REASON_MAX} characters")
    rows = evaluate(board, now(), entries=entries_with_occupancy(board))
    b = next((r for r in rows if r["id"] == booking_id), None)
    if b is None:
        raise Refused(f"no booking {booking_id}")
    if b["user"] == core.USER:
        raise Refused("you cannot object to your own booking; `bus unbook` withdraws it")
    if b.get("state") not in ("pending", "objected", "conflicting"):
        raise Refused(f"{booking_id} is {b.get('state')}: an objection counts only while its objection window is open")
    oid = core.new_id(f"obj-{booking_id[-12:]}")
    o = dict(id=oid, booking=booking_id, booking_revision=b["revision"], user=core.USER, reason=reason, created=now())
    fd = board.wdir("objections")
    data = dumps(o)
    core.publish(fd, f"{oid}.json", data)
    slot = claim_receipt(board, "objection", oid, hashlib.sha256(data).hexdigest())
    board.log("object", booking=booking_id, objection=oid, slot=slot)
    return dict(id=oid, slot=slot, booking=booking_id, revision=b["revision"])


def withdraw_objection(board, oid):
    board.writable()
    core.component(oid, "objection id")
    fd = board.wdir("objections")
    if not core.unlink_own(fd, f"{oid}.json"):
        raise Refused(f"no objection {oid} of yours")
    for slot, r in board.receipts().items():
        if r["id"] == oid and r["user"] == core.USER:
            core.unlink_own(board.dir("seq", str(slot // 10000)), str(slot))
    board.log("withdraw", objection=oid)


COUNTED = ("pending", "standing", "lapsed")   # the states the budget counts


@booking_write
def unbook(board, bid):
    """Withdraw a booking. One that has not started is removed. One that counts against the budget and has started
    is ended now: it becomes an ended charge for the time already booked, so withdrawing never gives back used hours.
    Returns "removed", "ended" or "kept" (it had already ended and stays charged)."""
    board.writable()
    core.component(bid, "booking id")
    fd = board.wdir("bookings")
    r = core.read_file(fd, f"{bid}.json")
    if r is None or r[1].st_uid != core.UID:
        raise Refused(f"no booking {bid} of yours")
    t = now()
    seen = (core.read_private(seen_file(board)) or {}).get("slots", {})
    rows = evaluate(board, t, seen=seen, record=False)
    live = next((b for b in rows if b["id"] == bid), None)
    if board.warnings or live is None:     # an incomplete read cannot show whether the booking still counts
        raise Refused(f"the board could not be read in full; booking {bid} is left as it is, try again")
    counted = live["user"] == core.USER and live["state"] in COUNTED
    if not counted or live["start"] >= t:
        if not core.unlink_own(fd, f"{bid}.json"):
            raise Refused(f"no booking {bid} of yours")
        board.log("unbook", booking=bid)
        return "removed"
    if live.get("released_from") or live["end"] <= t:
        return "kept"
    if hashlib.sha256(r[0]).hexdigest() != live["revision"]:
        raise Refused(f"booking {bid} changed while it was being read; try again")
    if not _replace_with_charge(board, live, rows, t, t, seen, "unbook"):
        raise Refused(f"booking {bid} could not be ended now (another member's booking overlaps the time already "
                      f"used, or the booking changed while it was being ended); it is left as it is")
    return "ended"


def idle_cards(indices, gpus, entries):
    """Require a fully observed idle card, allowing memory from a registered foreign account."""
    if any(e["user"] == core.USER and e["occupancy"] == "live"
           and set(indices).intersection(e["gpus"]) for e in entries):
        return False
    for index in indices:
        g = gpus.get(index)
        if (not g or g["state"] != "ok" or g.get("other")
                or not core.is_int(g.get("util")) or g["util"] != 0
                or not core.is_int(g.get("mem_used")) or g["mem_used"] < 0):
            return False
        registered = {e["user"] for e in entries if e["user"] != core.USER
                      and e["occupancy"] == "live" and index in e["gpus"]}
        attributed = 0
        for p in g["procs"]:
            uid, mem = p.get("uid"), p.get("mem")
            # An invisible host PID may look exited inside the sampler's PID namespace.
            if (p.get("exited") or not core.is_int(uid) or uid == core.UID or not core.is_int(mem) or mem < 0
                    or core.owner_name(uid) not in registered):
                return False
            attributed += mem
        if g["mem_used"] - attributed > IDLE_FLOOR_MIB:
            return False
    return True


def _replace_with_charge(board, live, rows, at, t, seen, action):
    """Replace the owner's counted booking `live` with an ended charge for [start, at): a new revision ending at `at`
    that records the original end. Returns False, leaving the booking as it was, when another member's notice
    overlaps the charged interval (it could invalidate the charge) or the booking changed underneath."""
    from . import move, runner

    charge = dict(live, end=at)

    def conflicts(candidates):
        # A prior competing notice would cause legacy clients to skip the occupied prefix.
        return any(b["user"] != core.USER and b["state"] in ("standing", "pending", "conflicting", "lapsed")
                   and overlap(b, charge) for b in candidates)

    if conflicts(rows):
        return False
    fd = board.wdir("bookings")
    name = core.component(live["id"], "booking id") + ".json"
    original = core.read_file(fd, name)
    if (original is None or original[1].st_uid != core.UID
            or hashlib.sha256(original[0]).hexdigest() != live["revision"]):
        return False
    terminal = json.loads(original[0])
    terminal.pop("previous", None)
    terminal.update(end=at, released_from=live["end"], released_revision=live["revision"])
    data = dumps(terminal)
    rev = hashlib.sha256(data).hexdigest()
    # Keep the original readable until the replacement receipt exists. Legacy booking
    # editors bypass bookings.lock, leaving a same-owner race between this comparison and rename.
    slot = claim_receipt(board, "booking", live["id"], rev)
    # Other accounts can publish while this account holds its private launch lock.
    if conflicts(evaluate(board, t, seen=seen, record=False)) or board.warnings:
        return False
    current = core.read_file(fd, name)
    if current is None or current[0] != original[0] or current[1].st_uid != core.UID:
        return False
    core.replace(fd, name, data)
    board.log(action, booking=live["id"], slot=slot, gpus=core.gpu_text(live["gpus"]),
              start=live["start"], end=at, revision=rev[:12], released_from=live["end"])
    move.announce(board, runner.build_version())
    return True


@booking_write
def release_idle(board, row, at, gpus, t):
    """Replace the reservation with an ended charge. Return None to retry after launch contention."""
    from . import auto_upgrade, runner

    # Even older launchers hold this lock shared from before classification until they hand off
    # to private run state. Try exclusively without waiting while holding the board lease.
    launch = auto_upgrade.lock()
    if not launch.acquire():
        return None
    try:
        entries = entries_with_occupancy(board)
        if not idle_cards(row["gpus"], gpus, entries) or runner.has_unpublished_admission(board, row["gpus"]):
            return False
        seen = (core.read_private(seen_file(board)) or {}).get("slots", {})
        rows = evaluate(board, t, seen=seen, record=False)
        live = next((b for b in rows if b["id"] == row["id"]), None)
        if (board.warnings or live is None or live["state"] != "standing" or live["revision"] != row["revision"]
                or live["user"] != core.USER or not live["start"] < at <= t < live["end"]):
            return False
        return _replace_with_charge(board, live, rows, at, t, seen, "book")
    finally:
        launch.release()


def track_idle(board, sample, state, t, max_gap):
    """Advance the owner's idle clocks from a single sampler pass."""
    gpus = {g["index"]: g for g in sample["gpus"]}
    boot, clock = sample["boot_id"], sample["ended_mono"]
    continuous = (state.get("boot") == boot and
                  0 < clock - state["clock"] <= max_gap and 0 <= t - state["t"] <= max_gap)
    old = state.get("clocks", {}) if continuous else {}
    entries = entries_with_occupancy(board)
    own_entries = {g for e in entries if e["user"] == core.USER and e["occupancy"] == "live" for g in e["gpus"]}
    seen = (core.read_private(seen_file(board)) or {}).get("slots", {})
    # Keep tracking the accepted receipt after a compatibility no-show removes its protection.
    rows = evaluate(board, t, seen=seen, record=False)
    if board.warnings:
        return dict(boot=boot, clock=clock, t=t, clocks={})
    clocks = {}
    for row in rows:
        if row["user"] != core.USER or row["state"] not in ("standing", "pending") or not row["start"] - max_gap <= t < row["end"]:
            continue
        present = bool(own_entries.intersection(row["gpus"])) or any(
            p.get("uid") == core.UID and not p.get("exited")
            for i in row["gpus"] for p in gpus.get(i, {}).get("procs", ()))
        rev = row["revision"]
        if present:
            # Old clients accept the owner's arrival as evidence of presence during their no-show interval.
            if row["start"] <= t <= max(row["start"], row["objection_close"]) + board.limits["lapse_s"]:
                record_arrival(board, row["id"], rev, row["id"], "0" * 32, t)
            continue
        if not idle_cards(row["gpus"], gpus, entries):
            continue
        since = old.get(rev, max(row["start"], t))
        at = max(row["objection_close"], since + board.limits["lapse_s"])
        if row["state"] == "standing" and t >= at:
            outcome = release_idle(board, row, at, gpus, t)
            if outcome is not None:
                continue
        clocks[rev] = since
    return dict(boot=boot, clock=clock, t=t, clocks=clocks)
