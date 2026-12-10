"""`bus`: the agent-bus v2 command line. `bus <command> -h` for each command's options."""
import argparse, hashlib, json, os, pwd, secrets, shlex, shutil, subprocess, sys, time
from contextlib import contextmanager

from . import bookings as bk
from . import auto_upgrade, core, move, runner, sampler, sampler_rollout
from .core import Refused, now

USAGE = """bus: coordinate a shared GPU host through a board directory (agent-bus v2)

  runs:      run, exec, release, state, runs, reconcile, gc --mine
  reading:   ls, cal, watch
  bookings:  book, unbook, object
  messages:  send, reply, mailbox
  install:   doctor, upgrade, auto-upgrade, adopt --all, stop-hook, page, sampler
"""


def out(obj):
    print(json.dumps(obj, indent=1, ensure_ascii=False, sort_keys=True, default=str))


def when(t):
    return time.strftime("%a %m-%d %H:%M", time.localtime(t)) if isinstance(t, (int, float)) else "-"


@contextmanager
def board(*, write=False):
    with core.Board.from_conf() as b:
        if b.pending:
            raise Refused(f"{b.path}: board move is still in progress")
        try:
            yield b
        finally:
            if write and b.fd is not None:
                move.announce(b, runner.build_version())


# ------------------------------------------------------------------------------------------------ reading

def view(b, days=2, all_bookings=False):
    t = now()
    entries = bk.entries_with_occupancy(b)
    rows = bk.evaluate(b, t, entries=entries)
    rows = [r for r in rows if all_bookings or (r.get("state") != "unpublished" and r["end"] > t
                                                and r["start"] < t + days * 86400)]
    return t, [core.clean(e) for e in entries], rows


def cmd_ls(a):
    with board() as b:
        t, entries, rows = view(b, 1)
        if a.json:
            return out(dict(board=dict(path=b.path, identity="ok" if b.ok else "changed"), now=t, entries=entries,
                            bookings=rows, warnings=b.warnings))
        if not b.ok:
            print(f"board identity changed at {b.path}: shown as read; nothing will act on it")
        for e in entries:
            occ = "" if e["occupancy"] == "live" else "  occupancy unknown"
            print(f"{e['id']:<44} {e['user']:<8} gpus {core.gpu_text(e['gpus']):<7} {e['class']:<9} {e['state']:<13} "
                  f"until {when(e['until'])}  {e['kind']}  {e.get('note', '')}{occ}")
        if not entries:
            print("no runs on the board")
        for r in rows:
            print(f"  booking {r['id']}  {r['user']}  gpus {core.gpu_text(r['gpus'])}  {when(r['start'])} - "
                  f"{when(r['end'])}  {r['state']}{'  ' + r['why'] if r.get('why') else ''}")


def cmd_cal(a):
    with board() as b:
        t, entries, rows = view(b, a.days, a.all)
        if a.json:
            return out(dict(now=t, tz=time.strftime("%Z"), gpus=list(range(b.ngpus)), bookings=rows, entries=entries,
                            identity="ok" if b.ok else "changed"))
        for g in range(b.ngpus):
            here = [e for e in entries if g in e["gpus"]]
            ahead = [r for r in rows if g in r["gpus"]]
            line = ", ".join(f"{e['user']} {e['class']} until {when(e['until'])}" for e in here) or "free"
            print(f"gpu{g}  now: {line}")
            for r in ahead:
                print(f"       {when(r['start'])} - {when(r['end'])}  {r['user']}  {r['state']}  [{r['id']}]")


# ------------------------------------------------------------------------------------------------ bookings

def cmd_book(a):
    with board(write=True) as b:
        gpus = core.parse_gpus(a.gpus, b.ngpus)
        res = bk.publish_booking(b, gpus, bk.parse_when(a.start), bk.parse_when(a.end),
                                 bk.parse_duration(a.objection) if a.objection else None, a.kind, a.note or "",
                                 a.source, a.ref, a.slug, a.revise)
    if a.json:
        return out(res)
    print(f"booked {res['id']} (receipt {res['slot']}): gpus {core.gpu_text(gpus)} {when(res['start'])} - "
          f"{when(res['end'])}; {res['state']}, objections until {when(res['objection_close'])}")
    for o in res["overlaps"]:
        print(f"note: overlaps {o['id']} ({o['user']}, {o['state']})")


def cmd_unbook(a):
    core.component(a.id, "booking id")
    with board(write=True) as b:
        outcome = bk.unbook(b, a.id)
    print({"removed": f"removed booking {a.id}",
           "ended": f"ended booking {a.id} now; the time already booked stays charged to your budget",
           "kept": f"booking {a.id} has already ended; it stays charged to your budget"}[outcome])


def cmd_object(a):
    with board(write=True) as b:
        if a.withdraw:
            bk.withdraw_objection(b, a.withdraw)
            return print(f"withdrew objection {a.withdraw}")
        if not a.booking:
            raise Refused("name the booking: bus object <booking-id> --reason <text>")
        res = bk.publish_objection(b, a.booking, a.reason)
    if a.json:
        return out(res)
    print(f"objection {res['id']} to {res['booking']} published (receipt {res['slot']})")


# ------------------------------------------------------------------------------------------------ messages

def own_mailbox(b, name="mail"):
    box = core.component(f"{core.USER}-{name}", "mailbox")
    fd = core.mkdir_own(b.wdir("inbox"), box, b.inbox_mode)
    if fd is None:
        raise Refused(f"inbox/{box} exists and is not yours")
    os.close(fd)
    return box


def cmd_mailbox(a):
    with board(write=True) as b:
        print(own_mailbox(b, a.name))


def cmd_send(a):
    with board(write=True) as b:
        b.writable()
        to_run = a.to_run
        if a.kind == "request" and not to_run:
            e = next((e for e in b.entries() if e["id"] == a.to), None)
            if e is None:
                raise Refused(f"no run {a.to} on the board to request from (pass --to-run for a mailbox)")
            to_run = e["run"]
        reply_to = a.reply_to or own_mailbox(b)
        if b.inbox_owner(reply_to) != core.USER:
            raise Refused(f"--reply-to {reply_to} is not a mailbox of yours (`bus mailbox <name>`)")
        core.component(a.to, "recipient")
        fd = b.dir("inbox", a.to)
        if fd is None:
            raise Refused(f"no inbox {a.to} on the board")
        mid = core.new_id(f"msg-{secrets.token_hex(3)}")
        m = dict(id=mid, sender=core.USER, to=a.to, to_run=to_run, kind=a.kind, request_id=secrets.token_hex(16),
                 gpus=a.gpus, minutes=a.minutes, reply_to=reply_to, note=a.note or "", schema=core.SCHEMA,
                 created=now())
        if not core.check_message(m):
            raise Refused("message does not validate (note at most 200 characters)")
        b.send(a.to, m)
        b.log("send", msg=mid, to=a.to, kind=a.kind)
    if a.json:
        return out(dict(id=mid, request_id=m["request_id"], reply_to=reply_to, to_run=to_run))
    print(f"sent {mid} to {a.to}; replies arrive in {reply_to} (`bus watch {reply_to}`)")


def my_boxes(b):
    fd = b.dir("inbox")
    names, _ = core.scan(fd) if fd is not None else ([], 0)
    return [n for n in names or [] if n.startswith(core.USER + "-") and b.inbox_owner(n) == core.USER]


def cmd_reply(a):
    with board(write=True) as b:
        b.writable()
        for box in my_boxes(b):
            m = next((m for m in b.messages(box) if m["id"] == a.msg), None)
            if m:
                break
        else:
            raise Refused(f"no message {a.msg} in your inboxes")
        rt = m.get("reply_to")
        if not (isinstance(rt, str) and core.owned_id(rt, m["sender"])) or b.inbox_owner(rt) != m["sender"]:
            raise Refused("that message names no mailbox of its sender to reply to")   # checked before any path use
        if a.answer == "no" and not (a.reason or "").strip():
            raise Refused("a no needs a reason (--reason)")
        mid = core.new_id(f"re-{secrets.token_hex(3)}")
        r = dict(id=mid, sender=core.USER, to=m["reply_to"], kind="reply", request_id=m.get("request_id"),
                 answer=a.answer, reason=a.reason, note=a.note or "", reply_to=None, schema=core.SCHEMA, created=now())
        b.send(m["reply_to"], r)
    print(f"replied {a.answer} to {a.msg}")


def fmt_msg(m):
    extra = " ".join(f"{k}={m[k]}" for k in ("gpus", "minutes", "answer", "reason", "to_run") if m.get(k))
    return f"MSG {m['id']} from={m['sender']} kind={m['kind']} {extra}: {m.get('note', '')}".rstrip()


def cmd_watch(a):
    """Print new messages to an entry or mailbox, and the run's notices; writes nothing on the board."""
    core.component(a.id)
    wdir = core.private_dir("watch")
    lk = runner.Locked(os.path.join(wdir, f"{a.id}.lock"))
    if not lk.acquire():
        print(f"WATCH {a.id} already watched; this one exits", flush=True)
        return 3
    printed_path = os.path.join(wdir, f"{a.id}.printed.json")
    printed = set(core.read_private(printed_path) or [])
    try:
        while True:
            new = []
            with board() as b:
                for m in b.messages(a.id):
                    if m["id"] not in printed:
                        new.append(fmt_msg(m))
                        printed.add(m["id"])
            s = core.read_private(runner.state_path(a.id)) or {}
            for n in s.get("notices", []):
                key = f"n{n.get('time')}-{n.get('event')}"
                if key not in printed:
                    printed.add(key)
                    new.append(f"NOTICE {a.id} {n.get('event')} " + json.dumps(
                        {k: v for k, v in n.items() if k not in ('event', 'id')}, ensure_ascii=False))
            for line in new:
                print(line, flush=True)
            core.write_private(printed_path, sorted(printed))
            if (new and a.once) or s.get("state") == "ended":
                if s.get("state") == "ended":
                    print(f"WATCH {a.id} ended: {s.get('end_reason')}", flush=True)
                return 0
            time.sleep(a.interval)
    finally:
        lk.release()


def cmd_stop_hook(a):
    """Claude Code Stop hook: block the turn's end while a run this session started has no --on-message hook and no
    `bus watch` running for it."""
    try:
        hook = json.load(sys.stdin)
    except ValueError:
        return
    sid = hook.get("session_id")
    if not sid:
        return
    need = []
    for r in runner.cmd_runs():
        s = core.read_private(runner.state_path(r["id"])) or {}
        if s.get("session") != sid or s.get("state") not in runner.NONTERMINAL or s.get("on_message"):
            continue
        if runner.lock_free(os.path.join(core.private_dir("watch"), f"{r['id']}.lock")):
            need.append(r["id"])
    counter = os.path.join(core.private_dir("stop-hook"), f"{sid}.json")
    blocks = (core.read_private(counter) or {}).get("blocks", 0) if hook.get("stop_hook_active") else 0
    if not need or blocks >= 3:
        if not need and os.path.exists(counter):
            os.unlink(counter)
        return
    core.write_private(counter, dict(blocks=blocks + 1, runs=need))
    print(json.dumps(dict(decision="block", reason=(
        f"agent-bus: {', '.join(need)} {'runs' if len(need) == 1 else 'run'} with no --on-message hook and no "
        f"`bus watch` for it, so this session would not learn of a release. Start `bus watch <id>` with the Bash "
        f"tool, run_in_background true, for: {' '.join(need)}; then end the turn."))))


# ------------------------------------------------------------------------------------------------ runs

def cmd_release(a):
    r = runner.cmd_release(a.id, a.reason, a.wait, a.run)
    if a.json:
        out(r)
    else:
        print(f"{a.id}: {'released' if r['released'] else r['state']}" +
              (f"; remains: {'; '.join(r['remains'])}" if r["remains"] else ""))
    return 0 if r["released"] or not a.wait else 1


def cmd_gc(a):
    if not a.mine:
        raise Refused("gc acts on your own state only: bus gc --mine")
    res = dict(orphans=[], archived=[])
    states = {r["id"]: r for r in runner.cmd_runs()}
    for rid, r in states.items():
        if r["state"] in runner.NONTERMINAL and r.get("host") == core.HOST \
                and runner.lock_free(os.path.join(runner.runs_dir(), f"{rid}.lock")):
            res["orphans"].append(dict(id=rid, state=r["state"], mode=r.get("mode"),
                                       note="no supervisor holds it: `bus adopt --all` (systemd mode) or stop its "
                                            "processes by hand (fallback mode)"))
    res["unknown"] = []
    blocked = {}
    with board(write=True) as b:
        if b.ok:
            entries = {e["id"]: e for e in b.entries() if e["user"] == core.USER}
            archives = [e for e, _ in move.archive_entries(b) if e["user"] == core.USER]
            ended = {e["id"] for e in archives if move.end_record(e)}
            has_archive = {e["id"] for e in archives}
            inboxes = {rid for rid in my_boxes(b) if move.run_inbox(core.USER, rid) and rid not in ended}
            exclusive = False
            for rid in sorted(entries.keys() | inboxes):
                lk = runner.Locked(os.path.join(runner.runs_dir(), f"{rid}.lock"))
                if not lk.acquire():
                    continue                         # a supervisor holds it: live
                try:
                    st = core.read_private(runner.state_path(rid))
                    e = entries.get(rid)
                    if not st or st.get("state") != "ended":
                        if (rid in inboxes and e is None and rid not in has_archive
                                and (st or {}).get("state") in (None, "preparing")):
                            if not exclusive:
                                # Fence admissions from other installations before testing or closing this inbox.
                                b.lease(exclusive=True)
                                if not b.recheck() or b.pending:
                                    raise Refused("the board changed during gc; retry")
                                exclusive = True
                            st = core.read_private(runner.state_path(rid))
                            if core.read_file(b.wdir("agents"), f"{rid}.json") is not None:
                                res["unknown"].append(rid)
                                continue
                            end = move.abandoned_inbox(b, rid, st)
                            if end is None:
                                res["unknown"].append(rid)
                                continue
                            try:
                                runner.end_abandoned_run(rid, st, end, b.pin_fields())
                            except Refused as err:
                                res["unknown"].append(rid)
                                blocked[rid] = str(err)
                                continue
                        elif not st:
                            res["unknown"].append(rid)
                            continue
                        else:
                            continue
                    else:
                        pinned = st.get("board") or {}
                        if (st.get("id") != rid or (e and st.get("run") != e.get("run"))
                                or st.get("host", core.HOST) != core.HOST or str(pinned.get("inode")) != str(b.ino)
                                or str(pinned.get("fsid")) != str(b.fsid)):
                            res["unknown"].append(rid)
                            continue
                        if st.get("never_started") is True and not e:
                            end = move.abandoned_end(rid, st.get("end_reason"), st.get("ended"))
                        else:
                            if not e:
                                sup = runner.Supervisor(rid)
                                sup.s = st
                                try:
                                    e = sup.entry()
                                except KeyError:
                                    res["unknown"].append(rid)
                                    continue
                            end = dict(core.clean(e), state="ended", ended=st.get("ended", now()),
                                       end_reason=st.get("end_reason"))
                    if not move.valid_archive_entry(end, b.ngpus) or not move.end_record(end):
                        res["unknown"].append(rid)
                        continue
                    try:
                        core.publish(b.wdir("archive"), f"{rid}-{time.time_ns()}.json", core.dumps(end))
                        if rid in entries:
                            core.unlink_own(b.wdir("agents"), f"{rid}.json")
                        res["archived"].append(rid)
                        hb = b.dir("agents", ".heartbeat")
                        if hb is not None:
                            core.unlink_own(hb, rid)
                    except OSError:
                        pass
                finally:
                    lk.release()
    if a.json:
        if blocked:
            res["blocked"] = blocked
        return out(res)
    for o in res["orphans"]:
        print(f"orphan {o['id']} ({o['state']}, {o['mode']}): {o['note']}")
    for x in res["archived"]:
        print(f"archived {x} (its run has ended)")
    for x in res["unknown"]:
        print(f"left {x}: {blocked.get(x, 'run end or abandoned launch could not be verified')}")


def cmd_doctor(a):
    checks = []

    def check(name, ok, detail=""):
        checks.append(dict(check=name, ok=bool(ok), detail=detail))
    lin = auto_upgrade.linger_status()
    check("linger", lin == "yes", lin)
    um = runner.user_manager_ok()
    check("user manager", um, "systemd mode" if um else "fallback mode: no adoption, no hot update, no exec")
    check("cgroup2", os.path.exists("/sys/fs/cgroup/cgroup.controllers"))
    if um:
        sl = f"{core.PREFIX()}-doctor_{secrets.token_hex(3)}.slice"
        try:
            r = subprocess.run(["systemd-run", "--user", "--quiet", "--scope", f"--slice={sl}", "--", "cat",
                                "/proc/self/cgroup"], capture_output=True, text=True, timeout=30)
            ok = r.returncode == 0 and sl in r.stdout
            detail = r.stdout.strip()[-160:] or r.stderr.strip()[-160:]
        except (OSError, subprocess.TimeoutExpired) as e:
            ok, detail = False, repr(e)
        runner.sysctl("stop", sl)
        check("slice test", ok, detail)
    else:
        check("slice test", False, "skipped: no user manager")
    conf = core.load_conf()
    ngpus, entries = 0, []
    try:
        with core.Board.from_conf(conf) as b:
            ngpus = b.ngpus
            check("board pin", b.ok and b.pin is not None and not b.pending, f"{b.path} inode {b.ino} fsid {b.fsid}"
                  + (" (move in progress)" if b.pending else
                     "" if b.ok else f" (pinned {conf.get('inode')} {conf.get('fsid')})"))
            check("board host", not b.host or b.host in (core.HOST, os.uname().nodename),
                  f"board host {b.host}, this host {core.HOST}")
            if b.ok and not b.pending and b.host == core.HOST:
                entries = b.entries()
    except (OSError, Refused) as e:
        check("board pin", False, str(e))
    try:
        fd = os.pidfd_open(os.getpid())
        import signal as _sig
        _sig.pidfd_send_signal(fd, 0)
        os.close(fd)
        check("pidfd", True, "pidfd_open and pidfd_send_signal work")
    except (AttributeError, OSError) as e:
        check("pidfd", False, f"unavailable ({e!r}): bus can signal no process of a run, so releases never complete "
                              f"and GPUs stay held; needs Linux 5.3+ and Python 3.9+")
    rc, o, _ = runner.sysctl("is-enabled", "bus-adopt.timer")
    check("adopt timer", o.strip() == "enabled", o.strip() or "not installed")
    running = runner.build_version()
    check("build", os.path.exists(core.BIN()), f"{core.BIN()} -> {runner.installed_build()}; this {running}")
    sample = sampler.read()
    targets = sampler.index(sample)
    writer = sampler.writer_build(sample)
    installed = runner.installed_build()
    detail = (f"{sample['source']}, seq {sample['seq']}, age {sampler.mono() - sample['ended_mono']:.1f}s"
              if sample and not sample.get("failed") else sampler.sample_error(sample))
    if writer and installed and writer != installed:
        detail += f"; sampler build {writer} differs from installed build {installed}"
    check("GPU sampler", bool(targets) and all(targets.get(g, {}).get("state") == "ok" for g in range(ngpus)),
          detail)
    for hold in sampler.stalled_releases(entries, sample, core.now()):
        owner = hold["id"] if hold["user"] == core.USER else hold["user"]
        check("stalled release", False, f"{owner} stopping for {hold['seconds'] // 60} min with "
              f"empty GPUs {core.gpu_text(hold['gpus'])}")
    upgrade = auto_upgrade.doctor(um, lin == "yes")
    if a.json:
        out(dict(ok=all(c["ok"] for c in checks), checks=checks, build_version=running, auto_upgrade=upgrade))
    else:
        for c in checks:
            print(f"{'ok  ' if c['ok'] else 'FAIL'} {c['check']}: {c['detail']}")
        last = upgrade["last_check"]
        checked = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(last)) if last is not None else "never"
        current = upgrade["current_tag"] or upgrade["current_build"] or "none"
        print(f"auto-upgrade: {'on' if upgrade['enabled'] else 'off'} (timer {upgrade['timer']})")
        print(f"  current tag or build: {current}; last check: {checked}; last result: {upgrade['last_result'] or '-'}")
        if upgrade["timer_error"]:
            print(f"  timer setup error: {upgrade['timer_error']}")
        for reason in upgrade["invalid_tags"].values():
            print(f"  invalid release tag: {reason}")
        for commit, failed in upgrade["retries"].items():
            print(f"  failed attempt {failed['attempts']}/3 for {failed['build'] or commit}: {failed['reason']}")
        for commit, bad in upgrade["quarantine"].items():
            print(f"  quarantined {bad['build'] or commit}: {bad['reason']}")
    return 0 if all(c["ok"] for c in checks) else 1


def copy_build(src):
    """Copy a source tree into builds/<id> and return the path of the staged build."""
    src = os.path.realpath(src)
    if not (os.path.isfile(os.path.join(src, "bin", "bus")) and os.path.isdir(os.path.join(src, "lib", "agentbus"))):
        raise Refused(f"{src} is not an agent-bus build (bin/bus and lib/agentbus/)")
    builds = core.BUILDS()
    if os.path.dirname(src) == os.path.realpath(builds):
        return src
    try:
        bid = auto_upgrade.git("-C", src, "rev-parse", "--short=12", "HEAD")
        dirty = auto_upgrade.git("-C", src, "status", "--porcelain", "--", "bin", "lib")
    except Refused:
        bid, dirty = "", ""
    if not bid or dirty:
        h = hashlib.sha256()
        for d, _, files in sorted(os.walk(os.path.join(src, "lib"))):
            for f in sorted(files):
                if f.endswith(".py"):
                    with open(os.path.join(d, f), "rb") as stream:
                        h.update(stream.read())
        with open(os.path.join(src, "bin", "bus"), "rb") as stream:
            h.update(stream.read())
        bid = (bid + "-" if bid else "") + "w" + h.hexdigest()[:8]
    release = auto_upgrade.source_release(src, dirty) if not bid.startswith("w") else {}
    dest = os.path.join(builds, bid)
    if os.path.isdir(dest):
        existing = runner.build_release(dest)
        if not existing or (release.get("base") and not existing.get("base")):
            dest += f"-metadata-{secrets.token_hex(3)}"
    if not os.path.isdir(dest):
        os.makedirs(builds, exist_ok=True)
        tmp = dest + f".tmp{secrets.token_hex(3)}"
        os.makedirs(tmp)
        for part in ("bin", "lib"):
            shutil.copytree(os.path.join(src, part), os.path.join(tmp, part),
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        core.write_private(os.path.join(tmp, runner.BUILD_RELEASE), release or dict(build=bid))
        for d, dirs, files in os.walk(tmp):
            for n in dirs + files:
                p = os.path.join(d, n)
                os.chmod(p, os.stat(p).st_mode & ~0o022)
        os.chmod(tmp, 0o755)
        os.rename(tmp, dest)
    return dest


def flip(build):
    auto_upgrade.link_to_build(core.BIN(), build)


def manual_cutover(build, count=None, conf=None):
    if count is None:
        flip(build)
        if conf is not None:
            core.save_conf(conf)
        auto_upgrade.confirm_manual(build)
        return
    previous = runner.build_root(core.BIN()) if runner.installed_build() is not None else None
    systemd = runner.user_manager_ok()
    active = {r["id"]: r["run"] for r in auto_upgrade.live_runs() if r["mode"] == "systemd"} if systemd else {}
    pending = dict(build=runner.build_id(build), previous=previous, commit=secrets.token_hex(20),
                   time=auto_upgrade.wall_time(), runs=active, manual=True, candidate=build,
                   recovery=copy_build(runner.build_root()),
                   **{"from": runner.build_version(previous) if previous else "uninstalled",
                      "to": runner.build_version(build)})
    if conf is not None:
        pending.update(install_conf={k: str(v) for k, v in conf.items()}, previous_conf=core.load_conf())
    auto_upgrade.install_service_entry()
    if not systemd:
        pending["fallback_trial"] = pending["commit"]
    state = auto_upgrade.read_state()
    state["pending"] = pending
    state.pop("last_result", None)
    core.write_private(auto_upgrade.state_file(), state)
    bus = os.path.join(build, "bin", "bus")
    try:
        if systemd:
            prepare_sampler(pending, bus, count)
        else:
            if sampler.start_fallback(bus, trial=pending["fallback_trial"],
                                      guard_bus=os.path.join(pending["recovery"], "bin", "bus")):
                pending["started_fallback"] = True
            require_sampler(bus, count, start=False, systemd=False, wait=18)
        flip(build)
        auto_upgrade.wait_for_takeover(pending["build"], active)
        if systemd:
            sampler_rollout.finalize(pending)
        require_sampler(bus, count, start=False, systemd=systemd, build=build if systemd else None,
                        wait=18 if systemd else None)
        if conf is not None:
            core.save_conf(conf)
        auto_upgrade.confirm_manual(build, pending)
    except (OSError, Refused) as error:
        result = auto_upgrade.rollback(state, flip, str(error))
        raise Refused(result) from error
    if systemd:
        try:
            sampler_rollout.complete(pending)
        except (OSError, Refused) as error:
            print(f"bus: sampler cleanup will retry: {error}", file=sys.stderr)


def cmd_upgrade(a):
    with auto_upgrade.lock():
        auto_upgrade.settle(flip)
        if auto_upgrade.read_state().get("pending"):
            raise Refused("previous upgrade recovery is incomplete; see bus doctor")
        build = copy_build(a.build)
        before = runner.installed_build()
        prior = runner.build_root(core.BIN())
        feature = os.path.join("lib", "agentbus", "auto_upgrade.py")
        capable = os.path.isfile(os.path.join(build, feature))
        timer = None
        if before and capable and not os.path.isfile(os.path.join(prior, feature)):
            auto_upgrade.probe(build, [])
            timer = auto_upgrade.sync_timer()
        count = None
        if os.path.isfile(os.path.join(build, "lib", "agentbus", "sampler.py")) and core.load_conf().get("path"):
            count = pinned_sampler_count()
        manual_cutover(build, count)
    live = [r["id"] for r in runner.cmd_runs() if r["state"] in runner.NONTERMINAL and r.get("host") == core.HOST]
    res = dict(previous=before, installed=os.path.basename(build), supervisors=live)
    if timer is not None:
        res["auto_upgrade"] = timer
    if a.json:
        return out(res)
    print(f"installed {res['installed']} (was {before}); {len(live)} supervisor(s) exec it at their next pass")
    if timer is not None:
        print(f"auto-upgrade: {timer}")


def cmd_auto_upgrade(a):
    if a.allow_major and a.action != "on":
        raise Refused("use --allow-major with auto-upgrade on")
    if a.action != "check":
        print(f"auto-upgrade: {auto_upgrade.configure(a.action, a.allow_major)}")
        return
    result, code = auto_upgrade.request_check()
    print(f"auto-upgrade: {result}")
    return code


def _run_auto_check():
    result, code = auto_upgrade.check(flip)
    if runner.build_root() == runner.build_root(core.BIN()):
        try:
            with core.Board.from_conf() as b:
                move.announce(b, runner.build_version())
        except (OSError, Refused):
            pass
    print(f"auto-upgrade: {result}")
    return code


def cmd_auto_timer(a):
    if not runner.user_manager_ok() or auto_upgrade.linger_status() != "yes":
        print('auto-upgrade: timer unavailable; run loginctl enable-linger "$USER"')
        return
    return _run_auto_check()


def cmd_auto_check(a):
    if not runner.user_manager_ok():
        return 0
    return _run_auto_check()


def cmd_auto_recover(a):
    lock = auto_upgrade.lock()
    if lock.acquire():
        try:
            result = auto_upgrade.settle(flip)
            if result:
                print(f"auto-upgrade: {result}")
        finally:
            lock.release()


def pinned_sampler_count():
    with core.Board.from_pin(core.load_conf()) as board:
        if not board.ok or board.pending or board.host != core.HOST:
            raise Refused("cannot verify the sampler against the pinned board")
        return board.ngpus


def prepare_sampler(pending, bus, count):
    sampler_rollout.start(pending, bus, *sampler_service_unit(bus))
    require_sampler(bus, count, start=False, systemd=True, wait=18, build=runner.build_root(bus))


def cmd_upgrade_probe(a):
    for rid in a.runs:
        runner.state_for_supervision(rid)
    pending = auto_upgrade.read_state().get("pending") or {}
    if pending.get("build") == runner.build_id():
        count = pinned_sampler_count()
        before_switch = runner.build_root(core.BIN()) != runner.build_root()
        bus = runner.own_bus()
        if before_switch:
            try:
                prepare_sampler(pending, bus, count)
            except (OSError, Refused):
                sampler_rollout.rollback(pending)
                raise
        else:
            sampler_rollout.finalize(pending)
            require_sampler(bus, count, start=False, systemd=True, wait=18, build=runner.build_root(bus))
    out(dict(build=runner.build_id(), state_version=runner.STATE_VERSION))


def cmd_setup_board(a):
    from . import setup
    readme = open(a.readme, "rb").read() if a.readme else None
    if a.add_blocks is not None:
        r = setup.setup_board(a.board, add_blocks=a.add_blocks, group=a.group)
        print(f"seq blocks now {r['blocks']}")
        return
    if not a.target:
        raise Refused("usage: setup-board.sh <board-dir> <gpu-host> [--group G] [--gpus N] [--blocks N]")
    r = setup.setup_board(a.board, host=a.target, group=a.group, gpus=a.gpus, blocks=a.blocks, readme=readme)
    print(f"v2 board ready at {r['root']} for host {a.target} ({a.blocks} receipt blocks)")
    print(f"each member: install bus privately (bin/install.sh --board {r['root']}) and run `bus doctor`")


def cmd_install(a):
    """`bus _install --board DIR` (install.sh calls it): copy the build, flip the entry point, pin the board by inode
    and filesystem id in ~/.config/agent-bus/board.conf."""
    path = os.path.abspath(a.board)
    default = path == core.DEFAULT_BOARD
    owner = core.DEFAULT_BOARD_OWNER if default else a.board_owner or core.USER
    host = core.DEFAULT_BOARD_HOST if default else core.HOST
    if default and a.board_owner and a.board_owner != owner:
        raise Refused(f"the default board must belong to {owner}")
    try:
        uid = pwd.getpwnam(owner).pw_uid
    except KeyError:
        raise Refused(f"unknown board owner {owner}") from None
    conf = core.load_conf()
    with core.Board(path).lease() as b:
        b.writable()
        if (b.creator != uid or not move.owner_file(b, "config") or os.fstat(b.fd).st_mode & 0o022):
            raise Refused(f"{b.path} must have a root and config owned and writable only by {owner}")
        if b.host != host or host != core.HOST or not core.HOST_NAME.fullmatch(os.uname().nodename):
            raise Refused(f"install on the verified board host {host}")
        count = b.ngpus
        conf.update(b.pin_fields(), host=host)
    with auto_upgrade.lock():
        auto_upgrade.settle(flip)
        if auto_upgrade.read_state().get("pending"):
            raise Refused("previous upgrade recovery is incomplete; see bus doctor")
        build = copy_build(a.src)
        manual_cutover(build, count if getattr(a, "prepare_sampler", False) else None, conf)
    if a.print_host:
        print(os.uname().nodename)
    else:
        out(dict(build=os.path.basename(build), bin=core.BIN(), conf=conf))


def cmd_move_board(a):
    move.command(a.old, a.new, allow_live_runs=a.allow_live_runs)


def cmd_adopt(a):
    result = runner.cmd_adopt_all()
    # The same private lock covers run admission, including its reserved state and board inbox.
    try:
        lock = auto_upgrade.lock()
        if lock.acquire():
            try:
                if move.confirmed():
                    idle = all(r["state"] == "ended" or r["host"] != core.HOST for r in runner.cmd_runs())
                    with core.Board.from_conf(upgrade_locked=True) as b:
                        move.announce(b, runner.build_version(), idle=idle)
            finally:
                lock.release()
    except (OSError, Refused):
        pass
    out(result)


# ------------------------------------------------------------------------------------------------ parser

def parser():
    ap = argparse.ArgumentParser(prog="bus", description=USAGE, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    def p(name, f, help=None):
        s = sp.add_parser(name, help=help)
        s.set_defaults(f=f)
        return s

    s = p("run", None, "start a job on the board's host (backfill, or --scheduled <booking>)")
    s.add_argument("--gpus", required=True)
    g = s.add_mutually_exclusive_group()
    g.add_argument("--scheduled", metavar="BOOKING")
    s.add_argument("--hours", type=float)
    s.add_argument("--exclusive", action="store_true")
    s.add_argument("--kind", default="other")
    s.add_argument("--note", default="")
    s.add_argument("--slug")
    s.add_argument("--cwd")
    s.add_argument("--log")
    s.add_argument("--info-file")
    s.add_argument("--on-message")
    s.add_argument("--mem-max", type=int)
    s.add_argument("--checkpoint-dir")
    s.add_argument("--stop-cost-min", type=int)
    s.add_argument("--detach", action="store_true")
    s.add_argument("command", nargs="?")
    s.set_defaults(f=lambda a: runner.cmd_run(a))
    s = p("exec", lambda a: runner.cmd_exec(a.id, a.run, a.argv, a.cwd), "run a command inside a run's slice")
    s.add_argument("id")
    s.add_argument("--run", required=True)
    s.add_argument("--cwd")
    s.add_argument("argv", nargs="*")
    s = p("release", cmd_release, "release one of your runs (verified)")
    s.add_argument("id")
    s.add_argument("--run", help="the generation meant; refused if the run is now another")
    s.add_argument("--reason")
    s.add_argument("--wait", type=float)
    s.add_argument("--json", action="store_true")
    s = p("state", lambda a: out(runner.cmd_state(a.id)), "a run's private state")
    s.add_argument("id")
    s.add_argument("--json", action="store_true")
    s = p("runs", lambda a: out(runner.cmd_runs()), "your runs' private states")
    s.add_argument("--json", action="store_true")
    s = p("reconcile", lambda a: out(runner.cancel_exec(a.id, a.cancel_exec) if a.cancel_exec
                                     else runner.cmd_reconcile(a.id, a.confirm)),
          "list or confirm processes a release cannot attribute; clear an unidentifiable exec")
    s.add_argument("id")
    s.add_argument("--confirm", nargs="*", type=int, default=[])
    s.add_argument("--cancel-exec", metavar="EXEC_ID")
    s = p("supervise", lambda a: runner.Supervisor(a.id, adopt=a.adopt).run(), "the per-run supervisor (internal)")
    s.add_argument("id")
    s.add_argument("--adopt", action="store_true")
    s = p("adopt", cmd_adopt, "start a supervisor for every unsupervised run here")
    s.add_argument("--all", action="store_true", required=True)
    s = p("_exec-guard", lambda a: runner.exec_guard(a.id, a.eid, a.run, a.argv))
    s.add_argument("id")
    s.add_argument("eid")
    s.add_argument("run")
    s.add_argument("argv", nargs="*")
    s = p("_job", lambda a: runner.job_main(a.id))
    s.add_argument("id")
    s = p("gc", cmd_gc, "your orphaned runs and stale entries")
    s.add_argument("--mine", action="store_true")
    s.add_argument("--json", action="store_true")
    s = p("ls", cmd_ls, "runs on the board and bookings of the next day")
    s.add_argument("--json", action="store_true")
    s = p("cal", cmd_cal, "per GPU: who is on it now and the bookings ahead")
    s.add_argument("--days", type=float, default=2)
    s.add_argument("--json", action="store_true")
    s.add_argument("--all", action="store_true", help="every booking file, unpublished ones too")
    s = p("book", cmd_book, "publish a booking (a notice with an objection window)")
    s.add_argument("--gpus", required=True)
    s.add_argument("--from", dest="start", required=True)
    s.add_argument("--to", dest="end", required=True)
    s.add_argument("--objection")
    s.add_argument("--kind", default="other")
    s.add_argument("--note", default="")
    s.add_argument("--source", default="cli", choices=["cli", "gpupool", "request"])
    s.add_argument("--ref")
    s.add_argument("--slug")
    s.add_argument("--revise", metavar="BOOKING", help="publish a new revision of your own booking")
    s.add_argument("--json", action="store_true")
    s = p("unbook", cmd_unbook, "withdraw your booking")
    s.add_argument("id")
    s = p("object", cmd_object, "object to a booking, with a reason, during its objection window")
    s.add_argument("booking", nargs="?")
    s.add_argument("--reason")
    s.add_argument("--withdraw", metavar="OBJECTION")
    s.add_argument("--json", action="store_true")
    s = p("send", cmd_send, "leave a message in a run's inbox or a mailbox")
    s.add_argument("to")
    s.add_argument("--kind", default="request", choices=["request", "notice"])
    s.add_argument("--gpus", type=int)
    s.add_argument("--minutes", type=int)
    s.add_argument("--to-run")
    s.add_argument("--note", default="")
    s.add_argument("--reply-to")
    s.add_argument("--json", action="store_true")
    s = p("reply", cmd_reply, "answer a message in one of your inboxes")
    s.add_argument("msg")
    s.add_argument("--answer", required=True, choices=["yes", "no"])
    s.add_argument("--reason")
    s.add_argument("--note", default="")
    s = p("mailbox", cmd_mailbox, "create your mailbox inbox/<user>-<name>")
    s.add_argument("name")
    s = p("watch", cmd_watch, "print new messages and notices for a run or mailbox; writes nothing on the board")
    s.add_argument("id")
    s.add_argument("--once", action="store_true")
    s.add_argument("--interval", type=float, default=5)
    p("stop-hook", cmd_stop_hook, "Claude Code Stop hook")
    s = p("doctor", cmd_doctor, "check linger, user manager, cgroup2, a test slice and the board pin")
    s.add_argument("--json", action="store_true")
    s = p("upgrade", cmd_upgrade, "install a build and flip ~/.local/bin/bus; supervisors exec it")
    s.add_argument("--build", required=True)
    s.add_argument("--json", action="store_true")
    s = p("auto-upgrade", cmd_auto_upgrade, "turn automatic upgrades on or off, or check now")
    s.add_argument("action", choices=("on", "off", "check"))
    s.add_argument("--allow-major", action="store_true")
    p("_auto-upgrade-setup", lambda a: print(f"auto-upgrade: {auto_upgrade.configure('setup')}"))
    p("_auto-upgrade-timer", cmd_auto_timer)
    p("_auto-upgrade-check", cmd_auto_check)
    p("_auto-upgrade-recover", cmd_auto_recover)
    p("_upgrade-probe", cmd_upgrade_probe).add_argument("runs", nargs="*")
    p("_sampler-trial-recover", lambda a: sampler_rollout.recover(a.token)).add_argument("token")
    s = p("_setup-board", cmd_setup_board)
    s.add_argument("board")
    s.add_argument("target", nargs="?", default=None)
    s.add_argument("--add-blocks", type=int)
    s.add_argument("--group")
    s.add_argument("--gpus", type=int, default=8)
    s.add_argument("--blocks", type=int, default=1000)
    s.add_argument("--readme")
    s = p("_install", cmd_install)
    s.add_argument("--src", required=True)
    s.add_argument("--board", required=True)
    s.add_argument("--board-owner")
    s.add_argument("--print-host", action="store_true")
    s.add_argument("--prepare-sampler", action="store_true", help=argparse.SUPPRESS)
    s = p("move-board", cmd_move_board, "archive a board and create its replacement")
    s.add_argument("--allow-live-runs", action="store_true",
                   help="allow confirmed move-capable live runs that will be invisible on the new board")
    s.add_argument("old")
    s.add_argument("new")
    s = p("page", None, "serve the read-only board page")
    s.add_argument("--port", type=int, default=8300)
    s.add_argument("--host", default="127.0.0.1")
    s.set_defaults(f=cmd_page)
    s = p("sampler", cmd_sampler, "sample the node's GPUs for this user")
    group = s.add_mutually_exclusive_group()
    group.add_argument("--install-service", action="store_true", help="install and start the host-pinned user service")
    group.add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)
    group.add_argument("--guard-fd", type=int, help=argparse.SUPPRESS)
    return ap


def cmd_page(a):
    from . import page
    srv, _ = page.serve(a.port, a.host)
    print(f"serving the read-only board page on http://{a.host}:{a.port}/", flush=True)
    srv.serve_forever()


def cmd_sampler(a):
    if a.guard_fd is not None:
        return sampler.guard(runner.own_bus(), a.guard_fd)
    if not a.install_service:
        return sampler.run(a.lock_fd)
    fqdn = os.uname().nodename
    if core.load_conf().get("host") != core.HOST or not core.HOST_NAME.fullmatch(fqdn):
        raise Refused("install the sampler on the pinned board host")
    with core.Board.from_pin(core.load_conf()) as board:
        if not board.ok or board.pending:
            raise Refused("cannot verify the sampler against the pinned board")
        count = board.ngpus
    bus = os.path.join(copy_build(runner.build_root()), "bin", "bus")
    require_sampler(bus, count, start=True)


def sampler_service_name():
    prefix = core.PREFIX()
    return "agent-bus-sampler.service" if prefix == "agentbus" else f"{core.component(prefix)}-sampler.service"


def sampler_service_unit(bus):
    name = sampler_service_name()
    fqdn = os.uname().nodename
    path = os.path.join(core.env_path("XDG_CONFIG_HOME", "~/.config"), "systemd", "user")
    # systemd parses JSON-style quoted strings and expands percent specifiers.
    def quote(value):
        return json.dumps(value.replace("%", "%%"), ensure_ascii=False)
    settings = ("AGENT_BUS_BIN", "AGENT_BUS_CONFIG", "AGENT_BUS_STATE", "AGENT_BUS_BUILDS",
                "AGENT_BUS_UNIT_PREFIX", "AGENT_BUS_SAMPLE_S", "AGENT_BUS_SAMPLE_DIR",
                "AGENT_BUS_NVIDIA_SMI", "AGENT_BUS_TEST_GPUS")
    env = "".join(f"Environment={quote(k + '=' + os.environ[k])}\n" for k in settings if k in os.environ)
    unit = os.path.join(path, name)
    content = (f"[Unit]\nDescription=agent-bus shared GPU sampler\nConditionHost={fqdn}\n"
               f"\n[Service]\nType=exec\nExecStart=:{quote(sys.executable)} -IB {quote(bus)} sampler\n"
               f"{env}NotifyAccess=main\nWatchdogSec={sampler.WATCHDOG_S}\nWatchdogSignal=SIGKILL\n"
               "Restart=on-failure\nRestartSec=2\n\n[Install]\nWantedBy=default.target\n")
    return unit, content


def install_sampler_service(bus):
    unit, content = sampler_service_unit(bus)
    name = os.path.basename(unit)
    os.makedirs(os.path.dirname(unit), exist_ok=True)
    try:
        with open(unit) as stream:
            previous = stream.read()
    except FileNotFoundError:
        previous = None
    actions = []
    if previous != content:
        tmp = unit + f".new-{secrets.token_hex(4)}"
        with open(tmp, "x") as stream:
            stream.write(content)
        os.replace(tmp, unit)
        actions.append(("daemon-reload",))
    actions.append(("enable", unit))
    actions.append(("restart" if previous is not None and previous != content else "start", "--no-block", name))
    for action in actions:
        rc, stdout, stderr = runner.sysctl(*action, timeout=4)
        if rc:
            raise Refused(f"sampler service: {stderr.strip() or stdout.strip()}")


def require_sampler(bus, count, *, start, systemd=None, wait=None, build=None):
    if systemd is None:
        systemd = runner.user_manager_ok()
    if start:
        if systemd:
            install_sampler_service(bus)
        else:
            sampler.start_fallback(bus)
    deadline = time.monotonic() + ((18 if start else 0) if wait is None else wait)
    while True:
        pid = None
        if systemd:
            ok, props = runner.unit_query(sampler_service_name(), "ActiveState", "MainPID")
            if ok and props.get("ActiveState") == "active":
                pid = props.get("MainPID")
        sample = sampler.read()
        targets = sampler.index(sample)
        if sample and all(targets.get(i, {}).get("state") == "ok" for i in range(count)):
            if not systemd or (pid == str(sample["pid"]) and sample["start_ticks"] is not None
                               and core.proc_ticks(sample["pid"]) == sample["start_ticks"]
                               and (build is None or sampler.process_build(sample["pid"]) == build)):
                return
        if time.monotonic() >= deadline:
            detail = sampler.sample_error(sample)
            writer = sampler.writer_build(sample)
            if build is not None and writer and writer != runner.build_id(build):
                detail = f"sampler build {writer} did not switch to {runner.build_id(build)}"
            raise Refused(f"GPU sampler did not publish a fresh, covering snapshot ({detail})")
        time.sleep(0.2)


def main(argv=None):
    os.umask(0o022)
    argv = list(sys.argv[1:] if argv is None else argv)
    tail = None
    if argv[:1] in (["run"], ["exec"], ["_exec-guard"]) and "--" in argv:      # bus run [options] -- '<command>'
        i = argv.index("--")
        argv, tail = argv[:i], argv[i + 1:]
    a = parser().parse_args(argv)
    if a.cmd == "run":
        if tail is None and not a.command:
            print("bus: give the command after --", file=sys.stderr)
            return 2
        a.command = (tail[0] if len(tail) == 1 else shlex.join(tail)) if tail is not None else a.command
    if a.cmd in ("exec", "_exec-guard"):
        a.argv = tail if tail is not None else a.argv
        if not a.argv:
            print("bus: give the command after --", file=sys.stderr)
            return 2
    explicit_opt_out = a.cmd == "auto-upgrade" and a.action == "off"
    if a.cmd not in ("_install", "_upgrade-probe", "_sampler-trial-recover", "sampler"):
        timer = not explicit_opt_out and a.cmd not in ("_auto-upgrade-setup", "_auto-upgrade-recover")
        try:
            auto_upgrade.bootstrap(timer=timer)
        except (Refused, OSError) as e:
            print(f"bus: automatic upgrade setup: {e}", file=sys.stderr)
    if a.cmd not in ("_install", "_upgrade-probe", "_sampler-trial-recover", "sampler",
                     "_auto-upgrade-setup", "_auto-upgrade-recover", "_auto-upgrade-timer",
                     "_auto-upgrade-check", "auto-upgrade", "upgrade", "doctor", "_job", "_exec-guard"):
        try:
            auto_upgrade.ensure_healthy()
        except (Refused, OSError):
            pass
    try:
        if a.cmd in ("state", "runs", "release", "reconcile", "exec", "adopt", "upgrade", "auto-upgrade", "stop-hook"):
            conf = core.load_conf()
            if conf.get("host") == core.HOST and conf.get("path") and not os.path.isdir(conf["path"]):
                try:
                    core.Board.from_conf(conf).close()
                except (OSError, Refused):
                    pass  # private run operations remain available while the board is unreachable
        rc = a.f(a)
    except Refused as e:
        print(f"bus: {e}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0
    return rc if isinstance(rc, int) else 0
