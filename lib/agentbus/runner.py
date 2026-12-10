"""The job as systemd units, its supervisor, admission, verified release, adoption and hot update (design 3.3-3.8).

  run:        main job = transient service <prefix>-<id>-main.service in <prefix>-<id>.slice (survives the client, the
              supervisor and any ssh session); supervisor = transient service <prefix>-<id>-sup.service running
              `bus supervise <id>`.
  supervise:  holds runs/<id>.lock (lockf) and makes one pass every PASS_S seconds: board walk and pin check; its own
              inbox and the bookings on its GPUs; class rules; one step of any release; the main service and the
              slice; private state; heartbeat. A pass that does not complete touches nothing.
  exec:       joins the slice as a scope only through admission (runs/<id>.admit.json under lockf).
  release:    close admission, wait for every exec intent, TERM the slice, KILL and stop it after the grace, then
              verify: slice gone or unpopulated, then check a fresh GPU sample for remaining processes.
  fallback:   with no user manager, the client is the supervisor; no adoption and no hot update.
"""
import errno, fcntl, json, os, queue, secrets, signal, stat, subprocess, sys, threading, time

from . import bookings as bk
from . import core, move, sampler
from .core import Refused, now

STATE_VERSION = int(os.environ.get("AGENT_BUS_TEST_STATE_VERSION") or 1)
NONTERMINAL = ("starting", "running", "waiting-handoff", "stopping", "leader-exited", "needs-reconcile")
EXIT_RELEASED = 75
LEADER_EXIT_GRACE_S = 10
BUILD_RELEASE = "release.json"
MAIN_STATUS_FIELDS = ("LoadState", "ActiveState", "ExecMainStatus", "ExecMainCode", "ExecMainExitTimestampMonotonic",
                      "MainPID", "InvocationID", "ControlGroup")


def _migrate_1(s):  # the test-only version 2 adds one field (design 8: migration from version 1 to a test version 2)
    s = dict(s, state_version=2)
    s.setdefault("migrated_from", 1)
    return s


MIGRATIONS = {1: _migrate_1}


def migrate(s):
    v = s.get("state_version")
    if not isinstance(v, int):
        raise Refused("private run state has no state_version")
    if v > STATE_VERSION:
        raise Refused(f"run state version {v} is newer than this build knows ({STATE_VERSION}); not supervising")
    while v < STATE_VERSION:
        s = MIGRATIONS[v](s)
        v = s["state_version"]
    return s


# ------------------------------------------------------------------------------------------------ private paths

def runs_dir():
    return core.private_dir("runs")


def state_path(rid):
    core.component(rid, "run id")
    return os.path.join(runs_dir(), f"{rid}.json")


def job_path(rid):
    core.component(rid, "run id")
    return os.path.join(runs_dir(), f"{rid}.job.json")


def ctl_dir(rid):
    core.component(rid, "run id")
    return core.private_dir("ctl", rid)


def reserve_state(rid):
    """Create the run's private state file exclusively; False when that id is taken."""
    try:
        fd = os.open(state_path(rid), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    os.close(fd)
    return True


def load_state(rid):
    s = core.read_private(state_path(rid))
    if s is None:
        raise Refused(f"no run {rid} of yours (no private state)")
    return s


def state_for_supervision(rid):
    s = migrate(load_state(rid))
    if s.get("host") and s["host"] != core.HOST:
        raise Refused(f"{rid} runs on {s['host']}, not here")
    return s


def build_root(path=None):
    """The build directory a `bus` entry point or this package lives in (builds/<id>/ or a source checkout)."""
    p = os.path.realpath(path or __file__)
    if path:
        return os.path.dirname(os.path.dirname(p))       # <build>/bin/bus
    return os.path.dirname(os.path.dirname(os.path.dirname(p)))  # <build>/lib/agentbus/runner.py


def build_id(root=None):
    return os.path.basename(root or build_root())


def build_release(root=None):
    return core.read_private(os.path.join(root or build_root(), BUILD_RELEASE)) or {}


def build_version(root=None):
    return build_release(root).get("tag") or build_id(root)


def own_bus():
    return os.path.join(build_root(), "bin", "bus")


def installed_build():
    b = core.BIN()
    if not os.path.exists(b):
        return None
    return build_id(build_root(b))


class Locked:
    """fcntl.lockf on a private file, non-blocking or with a monotonic timeout."""

    def __init__(self, path, timeout=None, shared=False):
        self.path, self.timeout, self.f = path, timeout, None
        self.mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX

    def acquire(self):
        self.f = open(self.path, "a+")
        end = None if self.timeout is None else time.monotonic() + self.timeout
        while True:
            try:
                fcntl.lockf(self.f, self.mode | fcntl.LOCK_NB)
                return True
            except OSError:
                if end is None or time.monotonic() >= end:
                    self.f.close()
                    self.f = None
                    return False
                time.sleep(0.05)

    def release(self):
        if self.f:
            self.f.close()
            self.f = None

    def change_mode(self, shared):
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.lockf(self.f, mode | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EAGAIN):
                return False
            raise
        self.mode = mode
        return True

    def __enter__(self):
        if not self.acquire():
            raise Refused(f"could not take {os.path.basename(self.path)} within {self.timeout} s")
        return self

    def __exit__(self, *a):
        self.release()


def lock_free(path):
    l = Locked(path)
    if l.acquire():
        l.release()
        return True
    return False


# ------------------------------------------------------------------------------------------------ systemd and cgroups

def sysctl(*args, timeout=20):
    f = os.environ.get("AGENT_BUS_TEST_SYSTEMCTL_FAIL")
    if f and os.path.exists(f):            # tests: the user manager does not answer
        return 1, "", "test: systemctl failing"
    try:
        r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 255, "", repr(e)


def stop_invocation(invocation, reset_failed=False):
    """Request Stop or clear a failed invocation. The caller confirms inactivity in a later pass."""
    bus = ["busctl", "--user", "--json=short", "--timeout=10s", "call", "org.freedesktop.systemd1"]
    try:
        raw = bytes.fromhex(invocation)
        if len(raw) != 16 or not any(raw):
            return False
        ref = subprocess.run([*bus, "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                              "GetUnitByInvocationID", "ay", "16", *map(str, raw)], capture_output=True,
                             text=True, timeout=12, check=True)
        path, = json.loads(ref.stdout)["data"]
        method = ("ResetFailed",) if reset_failed else ("Stop", "s", "ignore-dependencies")
        # systemd resolves this object by invocation again when it processes the request.
        subprocess.run([*bus, path, "org.freedesktop.systemd1.Unit", *method],
                       capture_output=True, timeout=12, check=True)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return False
    return True


def unit_props(unit, *props):
    return unit_query(unit, *props)[1]


def unit_query(unit, *props):
    """(ok, {prop: value}): ok False when systemctl itself failed, so an answer is never read from a failed query."""
    rc, out, _ = sysctl("show", unit, *[f"-p{p}" for p in props])
    d = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k] = v
    return rc == 0 and bool(d), d


def user_manager_ok(timeout=10):
    if os.environ.get("AGENT_BUS_SYSTEMD") == "off":
        return False
    rc, out, _ = sysctl("is-system-running", timeout=timeout)
    return out.strip() in ("running", "degraded")


def systemd_run(args, env=None, timeout=30):
    try:
        r = subprocess.run(["systemd-run", "--user", "--quiet", *args], capture_output=True, text=True,
                           timeout=timeout, env=env)
        return r.returncode, r.stdout + r.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 255, repr(e)


def passthrough_env():
    """AGENT_BUS_* settings a supervisor started as a transient unit must see as its starter did."""
    return [f"--setenv={k}={v}" for k, v in sorted(os.environ.items()) if k.startswith("AGENT_BUS_")]


CG_ROOT = "/sys/fs/cgroup"
PREPARING_INBOX_MODE = 0o500


def cgroup_of(unit, tries=1):
    for i in range(tries):
        ok, props = unit_query(unit, "ControlGroup")
        cg = props.get("ControlGroup") or ""
        if ok and cg.startswith("/"):
            return cg
        time.sleep(0.2 * (i + 1)) if i + 1 < tries else None
    return None


def main_unit_state(unit):
    """'exists' (systemd knows a started unit of that name), 'absent' (systemd positively reports none) or 'unknown'
    (the query failed)."""
    ok, p = unit_query(unit, "LoadState", "ActiveState", "ExecMainStartTimestampMonotonic")
    if not ok:
        return "unknown"
    if p.get("LoadState") == "not-found":
        return "absent"
    if p.get("LoadState") == "loaded" and (p.get("ActiveState") not in ("inactive", "") or
                                           int(p.get("ExecMainStartTimestampMonotonic") or 0) > 0):
        return "exists"
    return "absent"


def launch_units_absent(rid):
    if not sys.platform.startswith("linux"):
        return True
    stem = "*-" + rid.replace("-", "_")
    rc, out, _ = sysctl("list-units", "--all", "--plain", "--no-legend", "--no-pager", stem + "-main.service",
                        stem + "-sup*.service", stem + "-exec-*.scope", stem + ".slice", timeout=3)
    return rc == 0 and not out.strip()


def recover_cgroup(slice_unit):
    """The slice's cgroup path from systemd: its ControlGroup while active; when systemd positively reports it
    inactive or unknown, the path a slice of that name has (where nothing can be any more). None when the query
    fails: the caller then stays unverified rather than read the slice as gone."""
    ok, p = unit_query(slice_unit, "ControlGroup", "ActiveState", "LoadState")
    if not ok:
        return None
    if (p.get("ControlGroup") or "").startswith("/"):
        return p["ControlGroup"]
    if p.get("ActiveState") in ("inactive", "failed") or p.get("LoadState") == "not-found":
        uid = core.UID
        parent = slice_unit.split("-", 1)[0] + ".slice"
        return f"/user.slice/user-{uid}.slice/user@{uid}.service/{parent}/{slice_unit}"
    return None


def slice_state(cg_rel):
    """'gone' (ENOENT at the openat walk), 'empty' (cgroup.events populated 0), 'populated', or 'unknown' when no
    path is known (never read as gone)."""
    if not cg_rel:
        return "unknown"
    try:
        fd = core.walk(CG_ROOT + cg_rel)
    except FileNotFoundError:
        return "gone"
    except OSError:
        return "populated"
    try:
        r = core.read_file(fd, "cgroup.events", 4096)
    finally:
        os.close(fd)
    if r is None:
        return "populated"
    for line in r[0].decode().splitlines():
        k, _, v = line.partition(" ")
        if k == "populated":
            return "empty" if v.strip() == "0" else "populated"
    return "populated"


def cgroup_pids(cg_rel):
    """Every pid in the cgroup and below (for reports)."""
    out, bad = [], []
    base = CG_ROOT + cg_rel
    for d, _, files in os.walk(base, onerror=bad.append):
        if "cgroup.procs" not in files:
            bad.append(d)
            continue
        try:
            with open(os.path.join(d, "cgroup.procs")) as f:
                out += [int(x) for x in f.read().split()]
        except (OSError, ValueError) as e:
            bad.append(e)
    return out


def cgroup_identity(fd):
    st = os.fstat(fd)
    return [st.st_dev, st.st_ino]


def cgroup_populated(fd):
    r = core.read_file(fd, "cgroup.events", 4096)
    if r:
        for line in r[0].splitlines():
            if line in (b"populated 0", b"populated 1"):
                return line == b"populated 1"
    raise Refused("cannot read populated from the job cgroup's cgroup.events")


def member_pids(group):
    try:
        procs = os.open("cgroup.procs", core.READ_FLAGS, dir_fd=group)
        with os.fdopen(procs) as f:
            return {int(p) for p in f.read().split()}
    except FileNotFoundError:
        return set()
    except OSError as e:
        if e.errno != errno.EOPNOTSUPP:
            raise
        # The threaded domain's cgroup.procs already lists this subtree's processes.
        return set()


def process_comm(pid):
    with open(f"/proc/{pid}/comm", errors="replace") as f:
        return f.read().removesuffix("\n")


def signal_job_cgroup(fd, path, sig, log):
    own_group = core.proc_cgroup(os.getpid())
    if not own_group or in_tree(own_group, path):
        raise Refused("cannot verify that the supervisor is outside the job cgroup")
    if sig == signal.SIGTERM and (not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal")):
        raise Refused("pidfd is unavailable for job cgroup cleanup")

    def walk_error(err):
        if not isinstance(err, FileNotFoundError):
            raise err

    audit_fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o600)
    with os.fdopen(audit_fd, "a", buffering=1) as audit:
        if not stat.S_ISREG(os.fstat(audit.fileno()).st_mode):
            raise Refused("the job log must be a regular file for cgroup cleanup")
        seen, failed, snapshot = set(), [], []
        for _, _, _, group in os.fwalk(".", dir_fd=fd, onerror=walk_error):
            for pid in sorted(member_pids(group) - seen):
                if sig == signal.SIGKILL:
                    try:
                        snapshot.append((pid, process_comm(pid)))
                    except OSError:
                        snapshot.append((pid, None))
                    seen.add(pid)
                    continue
                try:
                    handle = os.pidfd_open(pid)
                except ProcessLookupError:
                    continue
                except OSError as e:
                    failed.append(f"{pid}: {e.strerror}")
                    continue
                try:
                    comm = process_comm(pid)
                    # TERM can race a migration between this membership read and the signal.
                    if pid in member_pids(group):
                        signal.pidfd_send_signal(handle, sig)
                        seen.add(pid)
                        audit.write("leader-exit " + json.dumps(dict(pid=pid, comm=comm, signal=sig.name)) + "\n")
                except (ProcessLookupError, FileNotFoundError):
                    continue
                except OSError as e:
                    failed.append(f"{pid}: {e.strerror}")
                    continue
                finally:
                    os.close(handle)
        if sig == signal.SIGKILL:
            kill_fd = os.open("cgroup.kill", os.O_WRONLY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                os.write(kill_fd, b"1")
            finally:
                os.close(kill_fd)
            audit.write("leader-exit " + json.dumps(dict(cgroup=path, signal=sig.name, source="cgroup.kill")) + "\n")
            for pid, comm in snapshot:
                audit.write("leader-exit " + json.dumps(dict(pid=pid, comm=comm, signal=sig.name,
                                                            source="pre-kill snapshot")) + "\n")
    return ", ".join(failed[:8])


def test_unreadable(pid):
    return str(pid) in (os.environ.get("AGENT_BUS_TEST_UNREADABLE_CGROUP") or "").split(",")


def pinned_run_slice(st):
    """The slice containing this generation's pinned main cgroup, if that cgroup still exists."""
    try:
        rid = core.component(st.get("id"), "run id")
        fd = core.walk(os.path.join(core.STATE(), "ctl", rid))
        try:
            record = core.read_json(fd, "main-cgroup.json")
        finally:
            os.close(fd)
        if record is None:
            return None
        pin = record[0]
        boot = core.boot_id()
        if not st.get("run") or pin.get("run") != st["run"] or boot == "no-proc" or pin.get("boot") != boot:
            return None
        path = pin.get("path")
        units = st.get("units") or {}
        if (not isinstance(path, str) or not path.startswith("/")
                or path.split("/")[-2:] != [units.get("slice"), units.get("main")]):
            return None
        slice_path = os.path.dirname(path)
        if units.get("cgroup_path") not in (None, "", slice_path):
            return None
        fd = core.walk(CG_ROOT + path)
        try:
            return slice_path if cgroup_identity(fd) == pin.get("identity") else None
        finally:
            os.close(fd)
    except (OSError, ValueError, Refused):
        return None


def other_runs_attribution(rid):
    """pid -> another live run of this user with a recorded match for the process and its run generation."""
    others = []
    for name in os.listdir(runs_dir()):
        if not name.endswith(".json") or name.endswith((".job.json", ".admit.json")) or name[:-5] == rid:
            continue
        st = core.read_private(os.path.join(runs_dir(), name)) or {}
        if st.get("state") in NONTERMINAL and st.get("host") == core.HOST:
            others.append(st)

    def attr(pid):
        cg = None if test_unreadable(pid) else core.proc_cgroup(pid)
        for st in others:
            rec = (st.get("escaped") or {}).get(str(pid))
            escaped = rec and core.identity_alive(rec)
            if st.get("mode") == "systemd":
                units = st.get("units") or {}
                path = units.get("cgroup_path")
                candidate = cg and (in_tree(cg, path) if path else units.get("slice") in cg.split("/"))
                if (escaped or candidate) and (verified := pinned_run_slice(st)) and (escaped or in_tree(cg, verified)):
                    return st["id"]
                continue
            if escaped:
                return st["id"]
            leader = st.get("leader")
            if st.get("mode") == "fallback" and leader and core.identity_state(leader) == "alive":
                try:        # the group id is the recorded leader's, and that leader is alive: not a recycled group
                    if os.getpgid(pid) == leader["pid"]:
                        return st["id"]
                except OSError:
                    pass
        return None
    return attr


def gpu_release_check(rid, gpus, confirmed=(), *, targets=None):
    """Classify sampled owners using their identities. Only the supervisor can authorize a release."""
    gpu_release_check.held = {}
    gpu_release_check.identities = {}
    if targets is None:  # bus reconcile uses the latest display-age sample to list candidates
        targets = sampler.index(sampler.read_or_direct())
    if any(g not in targets or targets[g]["state"] != "ok" for g in gpus):
        return False, [], [], "GPU sample unavailable or incomplete"
    attr = other_runs_attribution(rid)
    mine, other = [], []
    gpu_check_result = {}
    errors = []
    boot = core.boot_id()
    for g in gpus:
        gpu = targets[g]
        if sampler.unattributed(gpu):
            errors.append(f"GPU {g} has unattributed memory")
        for proc in gpu["procs"]:
            pid = proc["pid"]
            if proc.get("exited"):
                errors.append(f"GPU {g} still reports exited PID {pid}; waiting for the driver to clear it")
                continue
            uid = sampler.process_uid(proc)
            if uid is None:
                errors.append(f"GPU {g} has a process with unknown identity (PID {pid})")
                continue
            if uid != core.UID:
                other.append(f"{pid}:{core.owner_name(uid)}")
                continue
            ident = dict(pid=pid, ticks=proc["start_ticks"], boot_id=boot)
            excluded = (any(isinstance(c, dict) and all(c.get(key) == value for key, value in ident.items())
                            for c in confirmed) and core.identity_state(ident) == "alive")
            owner = None if excluded else attr(pid)
            if sampler.process_uid(proc) != uid:
                errors.append(f"GPU {g} has a process with unknown identity (PID {pid})")
            elif excluded:
                other.append(f"{pid}:{core.USER} (confirmed not this run)")
            elif owner:
                other.append(f"{pid}:{core.USER} ({owner})")
            else:
                mine.append(pid)
                gpu_release_check.identities[pid] = ident
                gpu_check_result.setdefault(g, set()).add(pid)
    gpu_release_check.held = {g: sorted(p) for g, p in gpu_check_result.items()}   # per GPU, for a partial hold
    return not mine and not errors, sorted(set(mine)), sorted(set(other)), ", ".join(errors) or None


def in_cgroup_fn(cg_rel, uid):
    """Whether a process is the job's by its cgroup: in the slice's cgroup or below, or ours with an unreadable cgroup
    (another user's process cannot be in this user's slice). Processes that left the slice are the supervisor's
    recorded escapes (Supervisor.track_escaped), not decided here."""
    def f(pid):
        cg = None if test_unreadable(pid) else core.proc_cgroup(pid)
        if cg is None:
            return core.proc_uid(pid) == uid or test_unreadable(pid)  # unreadable and ours: counts as the job's
        return in_tree(cg, cg_rel)
    return f


def in_tree(cg, cg_rel):
    return bool(cg_rel) and (cg == cg_rel or cg.startswith(cg_rel.rstrip("/") + "/"))


def _ppid(pid):
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("PPid:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        return None
    return None


def uid_procs(uid=None):
    """{pid: cgroup path} of every process of this uid whose cgroup can be read."""
    uid = core.UID if uid is None else uid
    out = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return out
    for n in names:
        if not n.isdigit():
            continue
        try:
            if os.stat(f"/proc/{n}").st_uid != uid:
                continue
        except OSError:
            continue
        cg = core.proc_cgroup(n)
        if cg is not None:
            out[int(n)] = cg
    return out


def unit_of(cg):
    """The systemd unit a cgroup path belongs to (its last .scope or .service component), or None."""
    return next((c for c in reversed((cg or "").split("/")) if c.endswith((".scope", ".service"))), None)


def descendants_outside(cg_rel, known=(), procs=None):
    """Processes of this user outside the slice whose parent chain, as /proc shows it now, reaches a process inside
    the slice or one of `known` (pids already recorded as the job's). An Apptainer instance's init is one: systemd
    moves it into a scope of its own while the monitor that started it is still in the job."""
    procs = uid_procs() if procs is None else procs
    known = dict(known) if isinstance(known, dict) else {}
    return {pid: cg for pid, cg in procs.items()
            if not in_tree(cg, cg_rel) and pid not in known and _reaches(pid, cg_rel, known, procs)}


def _reaches(pid, cg_rel, known, procs):
    """Whether the parent chain of `pid`, read from /proc now, reaches a process in the slice or a recorded escape.
    `known` maps pid -> its recorded identity: an ancestor vouches only while the process now at that pid is the
    recorded one (a pid recycled after its process died, or pruned, vouches for nothing)."""
    p, n = pid, 0
    while n < 64:
        p = _ppid(p)
        if not p or p <= 1:
            return False
        if _live_in_slice(p, cg_rel):        # read now, through a pidfd: a scan's cached cgroup never decides
            return True
        rec = known.get(p) if isinstance(known, dict) else None
        if rec is not None and core.identity_state(rec) == "alive":
            return True
        n += 1
    return False


def _live_in_slice(pid, cg_rel):
    """Whether `pid` is in the slice now: its cgroup read while a pidfd pins the process, then the pidfd checked to
    still name a live process (so the answer is about that process, not a successor at the same pid)."""
    try:
        fd = os.pidfd_open(pid)
    except (OSError, AttributeError):
        return False
    try:
        cg = core.proc_cgroup(pid)
        signal.pidfd_send_signal(fd, 0)
    except OSError:
        return False
    finally:
        os.close(fd)
    return bool(cg) and in_tree(cg, cg_rel)


def pidfd_available():
    try:
        fd = os.pidfd_open(os.getpid())
        signal.pidfd_send_signal(fd, 0)
        os.close(fd)
        return True
    except (AttributeError, OSError):
        return False


def pidfd_signal(rec, sig):
    """Signal a recorded process through a pidfd, only while it is the recorded one. True when signalled."""
    if core.identity_state(rec) != "alive":
        return False
    try:
        fd = os.pidfd_open(rec["pid"])
    except (OSError, AttributeError):
        return False
    try:
        if core.identity_state(rec) != "alive":   # the pidfd pins the process now: still the recorded one?
            return False
        signal.pidfd_send_signal(fd, sig)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


# ------------------------------------------------------------------------------------------------ admission

def admit_paths(rid):
    core.component(rid, "run id")
    d = runs_dir()
    return os.path.join(d, f"{rid}.admit.json"), os.path.join(d, f"{rid}.admit.lock")


def admit_read(rid):
    return core.read_private(admit_paths(rid)[0]) or {"run": None, "admission": "closed", "inflight": []}


def admit_write(rid, a):
    core.write_private(admit_paths(rid)[0], a)


def admit_lock(rid, timeout=10):
    return Locked(admit_paths(rid)[1], timeout)


def scope_unit(rid, eid):
    return f"{core.unit_name(rid)}-exec-{eid}.scope"


def unit_exists(unit):
    p = unit_props(unit, "LoadState", "ActiveState")
    return p.get("LoadState") == "loaded" and p.get("ActiveState") not in (None, "", "inactive", "failed")


def cmd_exec(rid, run, argv, cwd=None):
    """bus exec: admitted, launching (the launcher's identity recorded), then registered by the guard that runs inside
    the new scope just before the command (bus _exec-guard), or cancelled."""
    eid = secrets.token_hex(6)
    with admit_lock(rid):
        s = load_state(rid)
        a = admit_read(rid)
        if s.get("state") in ("preparing", "ended") or a.get("admission") != "open":
            raise Refused(f"admission to {rid} is closed (the run is stopping or has ended)")
        if s.get("mode") != "systemd":
            raise Refused(f"{rid} runs in fallback mode (no user manager): no exec into it")
        if a.get("run") != run:
            raise Refused(f"{rid} is now run {a.get('run')}, not {run}: refusing a stale exec")
        ident = core.proc_identity(os.getpid())
        a["inflight"].append(dict(exec_id=eid, client=ident, launcher=None, state="admitted", t=now()))
        admit_write(rid, a)
    if os.environ.get("AGENT_BUS_TEST_EXEC_PAUSE") == "admitted":
        os.kill(os.getpid(), signal.SIGSTOP)
    unit = scope_unit(rid, eid)
    with admit_lock(rid):
        a = admit_read(rid)
        it = next((x for x in a["inflight"] if x["exec_id"] == eid), None)
        if not it or it["state"] != "admitted":
            raise Refused(f"exec {eid} was cancelled before it started")
        it["state"] = "launching"
        admit_write(rid, a)
        # the launcher starts while the lock is held, and its identity is in the ledger before anyone reads it
        cmd = ["systemd-run", "--user", "--quiet", "--scope", f"--slice={s['units']['slice']}", f"--unit={unit}",
               "--", sys.executable, "-IB", own_bus(), "_exec-guard", rid, eid, run, "--", *argv]
        if os.environ.get("AGENT_BUS_TEST_EXEC_PAUSE") == "launcher":   # tests: a launcher that has not yet run
            cmd = ["sh", "-c", 'kill -STOP $$; exec "$@"', "sh", *cmd]
        p = subprocess.Popen(cmd, cwd=cwd or None)
        ident = None if os.environ.get("AGENT_BUS_TEST_LAUNCHER_IDENT_FAIL") else core.proc_identity(p.pid)
        it["launcher"] = ident or dict(pid=p.pid, boot_id=core.boot_id(), ticks=None)   # ticks None: unknown
        admit_write(rid, a)
    if os.environ.get("AGENT_BUS_TEST_EXEC_PAUSE") == "launching":
        os.kill(os.getpid(), signal.SIGSTOP)
    p.wait()
    with admit_lock(rid, timeout=30):
        a = admit_read(rid)
        for x in a["inflight"]:
            if x["exec_id"] == eid and x["state"] == "launching":
                x["state"] = "cancelled"       # the launcher ended and the guard never registered it
        admit_write(rid, a)
    return p.returncode


def exec_guard(rid, eid, run, argv):
    """`bus _exec-guard`: the first process inside a new exec scope. Under the admit lock it registers the intent only
    while it is still launching and the run's generation is current; otherwise the command never starts. A scope that
    appears after its intent was cancelled therefore runs nothing."""
    with admit_lock(rid, timeout=30):
        a = admit_read(rid)
        it = next((x for x in a.get("inflight", []) if x["exec_id"] == eid), None)
        if not it or it["state"] != "launching" or a.get("run") != run:
            print(f"bus: exec {eid} into {rid} was cancelled or is stale; nothing started", file=sys.stderr)
            return 126
        it["state"] = "registered"
        admit_write(rid, a)
    os.execvp(argv[0], argv)


def close_admission(rid):
    try:
        with admit_lock(rid, timeout=10):
            a = admit_read(rid)
            if a.get("admission") != "closed":
                a["admission"] = "closed"
                admit_write(rid, a)
    except Refused:
        pass


def end_abandoned_run(rid, state, end, board_pin):
    """Fence exec in this install and verify that an earlier admission cannot still start a process."""
    with admit_lock(rid):
        path, _ = admit_paths(rid)
        a = core.read_private(path)
        if a is None and os.path.lexists(path):
            raise Refused("the exec admission ledger is unreadable")
        s = dict(state or {})
        a = a if a is not None else dict(run=s.get("run"), inflight=[])
        if (not isinstance(a, dict) or not isinstance(a.get("inflight"), list)
                or any(not isinstance(it, dict) or "exec_id" not in it or "state" not in it for it in a["inflight"])):
            raise Refused("the exec admission ledger is malformed")
        if s.get("run") and a.get("run") not in (None, s["run"]):
            raise Refused("the exec admission ledger belongs to another run generation")
        a["admission"] = "closed"
        admit_write(rid, a)
        for intent in a["inflight"]:
            launcher = intent.get("launcher")
            launcher_gone = (intent["state"] in ("admitted", "cancelled") if launcher is None
                             else core.identity_gone(launcher))
            if not core.identity_gone(intent.get("client")) or not launcher_gone:
                raise Refused(f"exec {intent['exec_id']}: client or launcher is alive or its exit is unverified")
        if not launch_units_absent(rid):
            raise Refused("a run or exec unit exists or its absence could not be verified")
        for intent in a["inflight"]:
            intent["state"] = "cancelled"
        admit_write(rid, a)
        s.update(state_version=STATE_VERSION, id=rid, user=core.USER, host=core.HOST, board=board_pin,
                 state="ended", entry_state="ended", never_started=True, ended=end["ended"],
                 end_reason=end["end_reason"])
        s.setdefault("run", a.get("run"))
        core.write_private(state_path(rid), s)


def resolve_intents(rid):
    """Under the admit lock: an intent is cancelled only when its client and its launcher are both gone and no scope of
    it exists; a scope that exists means registered. Returns the exec ids still outstanding."""
    with admit_lock(rid, timeout=10):
        a = admit_read(rid)
        a["admission"] = "closed"
        out = []
        for x in a.get("inflight", []):
            if x["state"] in ("registered", "cancelled"):
                continue
            client_gone = core.identity_gone(x.get("client"))
            launcher = x.get("launcher")
            launcher_gone = launcher is None if x["state"] == "admitted" else core.identity_gone(launcher)
            if client_gone and not launcher_gone and core.identity_state(launcher) == "unknown":
                x["needs_owner"] = True       # its launcher cannot be identified: `bus reconcile --cancel-exec`
            scope = unit_query(scope_unit(rid, x["exec_id"]), "LoadState", "ActiveState")
            if not scope[0]:
                out.append(x["exec_id"])          # systemd did not answer: nothing is decided
            elif scope[1].get("LoadState") == "loaded" and scope[1].get("ActiveState") not in ("inactive", "failed"):
                x["state"] = "registered"          # its scope is in the slice: the stop includes it
            elif client_gone and launcher_gone:
                x["state"] = "cancelled"
            else:
                out.append(x["exec_id"])
        admit_write(rid, a)
        return out


# ------------------------------------------------------------------------------------------------ hooks and notices

class Hooks:
    """Runs the --on-message executable with one JSON object on stdin per event, killed after HOOK_TIMEOUT_S, in a
    thread of its own so a hook that never returns never holds up a pass."""

    def __init__(self, exe):
        self.exe = exe
        self.q = queue.Queue()
        if exe:
            threading.Thread(target=self._loop, daemon=True).start()

    def __call__(self, event):
        if self.exe:
            self.q.put(event)

    def _loop(self):
        while True:
            ev = self.q.get()
            try:
                p = subprocess.Popen([self.exe], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError:
                continue
            try:
                p.communicate(json.dumps(ev).encode(), timeout=core.HOOK_TIMEOUT_S())
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                p.wait()
            except OSError:
                pass


def notice(rid, s, hooks, event, **kw):
    """Tell the owner: the hook, a line in notices.jsonl, and the run state's last notices (what `bus watch` prints)."""
    ev = dict(event=event, id=rid, run=s.get("run"), time=now(), **kw)
    hooks(ev)
    try:
        with open(os.path.join(core.private_dir(), "notices.jsonl"), "a") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except OSError:
        pass
    s.setdefault("notices", []).append(ev)
    s["notices"] = s["notices"][-50:]


# ------------------------------------------------------------------------------------------------ the supervisor

RESTORE_UNITS_S = 300   # how often a supervisor checks that the sampler and the timers are running

class Supervisor:
    def __init__(self, rid, adopt=False, fallback_child=None):
        self.rid = core.component(rid, "run id")      # before any path is built from it
        self.adopt = adopt
        self.child = fallback_child      # fallback: (pid, pgid, pidfd) of the job the client forked
        self.lock = Locked(os.path.join(runs_dir(), f"{rid}.lock"))
        self.passes = 0
        self.version = build_version()
        self.enoent = 0
        self.hooks = None
        self.s = None

    # --- state

    def save(self):
        core.write_private(state_path(self.rid), self.s)

    def entry(self):
        s = self.s
        e = dict(id=s["id"], user=core.USER, host=s["host"], gpus=s.get("held_gpus") or s["gpus"], **{"class": s["class"]},
                 booking=s.get("booking"), run=s["run"], started=s["started"], until=s["until"], kind=s["kind"],
                 exclusive=bool(s.get("exclusive")), note=s.get("note") or "", state=s["entry_state"],
                 schema=core.SCHEMA, build=self.version)
        if move.confirmed():
            e["move_protocol"] = move.MOVE_PROTOCOL
        if s.get("stop_cost_min") is not None:
            e["stop_cost_min"] = s["stop_cost_min"]
        if s.get("booking_revision"):
            e["booking_revision"] = s["booking_revision"]
        if s.get("idle_backfill"):
            e["idle"] = True
        if s.get("gpu_view") == "unknown":
            e["gpu_view"] = "unknown"      # the last GPU scan failed: every GPU of the run is claimed until a good one
        if s.get("stopping_since") is not None and e["state"] == "stopping":
            e["stopping_since"] = s["stopping_since"]
        return e

    def write_entry(self, board):
        fd = board.wdir("agents")
        cur = None
        if self.s["entry_state"] != "stopping":
            self.s.pop("stopping_since", None)
        elif "stopping_since" not in self.s:
            cur = core.read_json(fd, f"{self.rid}.json")
            since = now()
            if cur and cur[0].get("run") == self.s["run"] and cur[0].get("state") == "stopping":
                since = sampler.stopping_since(cur[0], int(cur[1].st_mtime))
            self.s["stopping_since"] = since
        data = core.dumps(self.entry()).decode()
        if data != self.s.get("_entry_written"):
            cur = cur or core.read_json(fd, f"{self.rid}.json")
            if cur and cur[0].get("run") != self.s["run"]:
                raise Refused(f"the board holds {self.rid} for another generation ({cur[0].get('run')}); not overwritten")
            core.replace(fd, f"{self.rid}.json", data.encode())
            self.s["_entry_written"] = data
            self.s["entry_on_board"] = True

    def publish_entry(self, board):
        self.write_entry(board)
        if not core.touch(board.wdir("agents", ".heartbeat"), self.rid, data=(self.version + "\n").encode()):
            raise Refused(f"could not publish heartbeat {self.rid}")
        move.announce(board, self.version)

    def archive_entry(self, board):
        """Record the end of a run with an entry or an inbox on this board."""
        if not board.ok:
            return
        afd, gfd = board.dir("agents"), board.dir("archive")
        try:
            st = os.stat(f"{self.rid}.json", dir_fd=afd, follow_symlinks=False)
        except FileNotFoundError:
            self.s["entry_on_board"] = False
            if board.inbox_owner(self.rid) == core.USER:
                # A short-lived job can end before its supervisor publishes the first entry.
                e = dict(self.entry(), state="ended", end_reason=self.s.get("end_reason"), ended=now())
                try:
                    core.publish(board.wdir("archive"), f"{self.rid}-{time.time_ns()}.json", core.dumps(e))
                except (OSError, Refused) as err:
                    self.s["archive_error"] = f"publish end record: {err}"
            return
        if st.st_uid != core.UID:
            return
        cur = core.read_json(afd, f"{self.rid}.json")
        if not cur or cur[0].get("run") != self.s.get("run"):
            # an entry of the same id but another generation (or unreadable): not this run's to archive
            self.s["archive_error"] = "the entry on the board is not this run's generation; left in place"
            self.s["entry_on_board"] = False
            return
        dest = f"{self.rid}-{now()}.json"
        try:
            os.rename(f"{self.rid}.json", dest, src_dir_fd=afd, dst_dir_fd=gfd)
        except FileNotFoundError:
            self.s["entry_on_board"] = False
            return
        except OSError as e:          # left on the board and said so; `bus gc --mine` archives it later
            self.s["archive_error"] = f"{core.errno_name(e)}: {e}"
            return
        try:
            e = dict(self.entry(), state="ended", end_reason=self.s.get("end_reason"), ended=now())
            core.replace(gfd, dest, core.dumps(e))
        except OSError as err:       # archived, but its end record not written: said so on the run
            self.s["archive_error"] = f"rewrite: {core.errno_name(err)}: {err}"
        hb = board.dir("agents", ".heartbeat")
        if hb is not None:
            core.unlink_own(hb, self.rid)
        self.s["entry_on_board"] = False
        board.log("ended", entry=self.rid, reason=self.s.get("end_reason"))

    def reply(self, board, req, answer, text):
        """A reply message into the requester's own mailbox (its reply_to, checked to be theirs)."""
        if not board.ok or board.pending or board.inbox_owner(req["reply_to"]) != req["sender"]:
            return
        mid = core.new_id(f"re-{secrets.token_hex(3)}")
        m = dict(id=mid, sender=core.USER, to=req["reply_to"], kind="reply", request_id=req["request_id"],
                 reply_to=None, answer=answer, reason=text if answer == "no" else None, note=text[:core.MSG_NOTE_MAX],
                 gpus=self.s["gpus"], minutes=None, from_entry=self.rid, schema=core.SCHEMA, created=now())
        try:
            board.send(req["reply_to"], m)
        except (OSError, Refused):
            pass

    # --- class rules

    def protected(self, rows, t):
        """Inside its own standing, active, unlapsed booking window."""
        s = self.s
        if s["class"] != "scheduled" or not s.get("booking"):
            return False, None
        b = next((r for r in rows if r["id"] == s["booking"]), None)
        if b and b["user"] == core.USER and b.get("state") == "standing" and set(s["gpus"]) <= set(b["gpus"]) \
                and max(b["start"], b["objection_close"]) <= t < b["end"]:
            return True, b
        return False, b

    def notice_bookings_ahead(self, rows, t):
        s = self.s
        told = s.setdefault("told_booking_ahead", [])
        for b in rows:
            if b["state"] not in ("pending", "standing") or b["id"] == s.get("booking"):
                continue
            effective_start = max(b["start"], b["objection_close"])
            if b["receipt_time"] < s["started"] or not t < effective_start < min(s["until"], b["end"]):
                continue
            gpus = sorted(set(s["gpus"]).intersection(b["gpus"]))
            key = f"{b['id']}@{b['revision']}"
            if not gpus or key in told:
                continue
            # Save which revision this run is announcing so an adopting supervisor does not announce it again.
            told.append(key)
            try:
                self.save()
            except OSError:
                told.pop()
                raise
            notice(self.rid, s, self.hooks, "booking-ahead", booking=b["id"], revision=b["revision"],
                   sender=b["user"], gpus=gpus, state=b["state"], start=b["start"], end=b["end"],
                   objection_close=b["objection_close"])

    def authorized(self, board, m, prot):
        """Design 3.10: why a request may not stop the run, or None when it may."""
        if m.get("_mode") != 0o644:
            return "advisory: the message file is not 0644"
        if board.inbox_owner(m["reply_to"]) != m["sender"]:
            return "advisory: its reply_to is not the sender's own mailbox"
        if m.get("to_run") != self.s["run"]:
            return "stale: it names another run of this id"
        if not board.ok:
            return "board identity changed"
        if prot:
            return "protected"
        return None

    # --- release

    def start_release(self, reason, requesters=()):
        s = self.s
        if s.get("release"):
            s["release"]["requesters"] = sorted(set(s["release"]["requesters"]) | set(requesters))
            return
        s["release"] = dict(step="close", reason=reason, started_wall=time.time(), requesters=list(requesters),
                            term_wall=None, kill_wall=None, remains=None, told=0,
                            job_exited_before=s.get("exit_status") is not None)
        s["entry_state"] = "stopping"
        s["state"] = "stopping"
        s.pop("check_started_mono", None)
        s.pop("check_board_blocked", None)
        notice(self.rid, s, self.hooks, "release-started", reason=reason)

    def track_escaped(self):
        """Record, with their identity, the job's processes that left the slice (design 3.3 assumed none could): a
        process outside the slice whose parent chain reaches the slice or an already recorded escape. Only these
        records make a process outside the slice the job's; records whose process is gone are dropped."""
        s = self.s
        cg = s["units"].get("cgroup_path")
        if s["mode"] != "systemd" or not cg:
            return {}
        rec = {k: v for k, v in (s.get("escaped") or {}).items() if not core.identity_gone(v)}
        procs = uid_procs()
        known = {int(k): v for k, v in rec.items()}
        for pid in list(descendants_outside(cg, known, procs)):
            if str(pid) in rec:
                continue
            # pidfd first; identity and ancestry are then read while it pins the process, and the pidfd is checked to
            # still name a live process afterwards, so a pid reused between the reads is never recorded
            try:
                fd = os.pidfd_open(pid)
            except (OSError, AttributeError):
                continue
            try:
                ident = core.proc_identity(pid)
                reaches = _reaches(pid, cg, known, procs)
                pcg = core.proc_cgroup(pid)
                signal.pidfd_send_signal(fd, 0)          # raises if the pinned process has exited
            except OSError:
                continue
            finally:
                os.close(fd)
            if ident and pcg and reaches and not in_tree(pcg, cg):
                rec[str(pid)] = dict(ident, unit=unit_of(pcg), cgroup=pcg, seen=now())
        s["escaped"] = rec
        return rec

    def escaped_live(self):
        """Recorded escapes not positively gone (an unreadable /proc entry keeps one)."""
        return {int(k): v for k, v in (self.s.get("escaped") or {}).items() if not core.identity_gone(v)}

    def stop_signal(self, sig):
        s = self.s
        if s["mode"] == "systemd":
            sysctl("kill", f"--signal={sig}", s["units"]["slice"])
            # the job's processes outside the slice: enumerated again now, then each signalled on its own through a
            # pidfd checked against its record. No unit is ever signalled whole, so nothing that merely shares a unit
            # with one of them is touched
            self.track_escaped()
            for pid, rec in self.escaped_live().items():
                pidfd_signal(rec, getattr(signal, f"SIG{sig}"))
        else:
            # the group is signalled only while its leader is the process recorded at launch, checked through a pidfd
            # (a group id is the leader's pid: with the leader verified, the group cannot be someone else's)
            leader = s.get("leader")
            if not leader or core.identity_state(leader) != "alive":
                return
            try:
                fd = os.pidfd_open(leader["pid"])
            except (OSError, AttributeError):
                return
            try:
                if core.identity_state(leader) == "alive":
                    os.killpg(leader["pid"], getattr(signal, f"SIG{sig}"))
            except OSError:
                pass
            finally:
                os.close(fd)

    def group_state(self):
        """Fallback: 'gone' when the job's process group is empty and the leader has been reaped."""
        self.reap()
        try:
            os.killpg(self.child[1], 0)
            return "populated"
        except ProcessLookupError:
            return "gone"
        except (OSError, TypeError):
            return "gone"

    def reap(self):
        if self.child and self.s.get("exit_status") is None:
            try:
                pid, status = os.waitpid(self.child[0], os.WNOHANG)
            except ChildProcessError:
                pid, status = self.child[0], 0
            if pid:
                self.s["exit_status"] = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") \
                    else (status >> 8)
                if self.s["exit_status"] < 0:
                    self.s["exit_status"] = 128 - self.s["exit_status"]

    def verify(self, board=None):
        """(released, remains). Slice gone (ENOENT twice, one pass apart) or unpopulated, and GPUs clear."""
        s = self.s
        remains = []
        if s["mode"] == "systemd":
            st = slice_state(s["units"]["cgroup_path"])
            if st == "unknown":
                remains.append("slice cgroup path unknown (systemd query failed); not verified")
                gone = False
            elif st == "gone":
                self.enoent += 1
                gone = self.enoent >= 2
                if not gone:
                    remains.append("slice gone once; confirming next pass")
            if st not in ("gone", "unknown"):
                self.enoent = 0
                gone = st == "empty"
                if not gone:
                    pids = cgroup_pids(s["units"]["cgroup_path"])
                    remains.append(f"slice populated (pids {','.join(map(str, pids[:8])) or '?'})")
            self.track_escaped()
            esc = self.escaped_live()
            if esc:   # a recorded process of the job still lives: not released (ambiguity keeps the run stopping)
                gone = False
                remains.append("job processes outside the slice: " + ", ".join(f"{p} ({r.get('unit')})" for p, r in
                                                                                sorted(esc.items())[:8]))
        else:
            gone = self.group_state() == "gone"
            if not gone:
                remains.append("process group still has processes")
        gpus = s["gpus"]            # every one of the run's original GPUs, a partially released one included
        confirmed = [r for r in s.get("reconciled", []) if isinstance(r, dict)]
        confirmed_now = {r["pid"] for r in confirmed if core.identity_state(r) == "alive"}
        self.gpu_decision_sample = None
        if gone:
            entries = board.entries() if board is not None and board.ok else None
            self.prepare_gpu_check(entries)
            self.gpu_decision_sample = sampler.decision_sample()
            targets, err = sampler.qualifying(s, self.gpu_decision_sample)
            clear, mine, other = False, [], []
            if not err:
                clear, mine, other, err = gpu_release_check(self.rid, gpus, confirmed, targets=targets)
        else:
            s.pop("check_started_mono", None)
            clear, mine, other, err = False, [], [], None
        held = dict(getattr(gpu_release_check, "held", {}) or {}) if mine else {}
        unres = s.setdefault("unresolved", {})
        for pid in mine:                     # keep the sampled identity until exit, attribution, or owner confirmation
            ident = getattr(gpu_release_check, "identities", {}).get(pid)
            if ident and str(pid) not in unres:
                unres[str(pid)] = ident
        attribution = None
        for k, ident in list(unres.items()):
            pid = int(k)
            state = core.identity_state(ident)
            if pid in confirmed_now or state == "gone":
                del unres[k]
            elif state == "alive" and not err and pid not in mine:
                # A hold survives the process leaving the GPU. Another run can settle the same identity.
                if attribution is None:
                    attribution = other_runs_attribution(self.rid)
                if attribution(pid) and core.identity_state(ident) == "alive":
                    del unres[k]
        alive_unres = sorted(int(k) for k in unres)
        if gone and (err or mine or alive_unres):
            previous = s.get("gpu_diagnostics", {})
            if previous.get("boot_id") != core.boot_id() or now() - previous.get("at", 0) >= 60:
                s["gpu_diagnostics"] = dict(sampler.diagnostics(gpus, self.gpu_decision_sample),
                                            at=now(), boot_id=core.boot_id())
        else:
            s.pop("gpu_diagnostics", None)
        if gone and not err:
            err = sampler.final_error(s, self.gpu_decision_sample)
        if alive_unres and not err:
            clear = False                   # alive anywhere, on a GPU now or not: the run is not released
            if not mine:
                remains.append(f"unresolved processes of {core.USER} still alive: {','.join(map(str, alive_unres))}"
                               f" (bus reconcile {self.rid})")
                held = {g: [] for g in (s.get("held_gpus") or [])}
            mine = sorted(set(mine) | set(alive_unres))
        if err:
            remains.append(err)
        elif mine:
            remains.append(f"unattributed processes of {core.USER} on GPUs {core.gpu_text(s['gpus'])}: "
                           f"{','.join(map(str, mine))} (bus reconcile {self.rid})")
        s["_other_on_gpus"] = other
        if err:                       # a failed scan proves nothing about any GPU: the entry claims them all again
            s["state"] = s["entry_state"] = "stopping"
            s["gpus_released"] = []
            s.pop("gpus_released_checked", None)
            if s.get("held_gpus") is not None:
                s["held_gpus"] = list(s["gpus"])
            s["gpu_view"] = "unknown"
        else:
            s.pop("gpu_view", None)
        # everything of the job is gone and only processes nobody's records explain remain: the owner decides
        # the per-GPU picture comes from this pass's scan alone: with the job not yet gone, or the scan failed, every
        # GPU is held; otherwise exactly the GPUs carrying an unattributed process of ours are
        if err or not gone:
            cur_held = list(gpus)
        else:
            cur_held = sorted(held) if held else (sorted(s.get("held_gpus") or gpus) if mine else [])
        if s.get("held_gpus") is not None or s.get("gpus_released"):
            s["held_gpus"] = cur_held
            s["gpus_released"] = sorted(set(gpus) - set(cur_held)) if (gone and not err and mine) else []
        s["_reconcile"] = dict(pids=mine, held=cur_held, released=sorted(set(gpus) - set(cur_held))) \
            if (gone and not err and mine) else None
        return gone and clear and not err, remains

    def prepare_gpu_check(self, entries):
        s = self.s
        previous = s.get("check_board_blocked")
        blocked = bool(overlapping_entries(entries, s)) if entries is not None else previous
        restart = ("check_started_mono" not in s or s.get("check_boot_id") != core.boot_id()
                   or (previous and not blocked))
        s["check_board_blocked"] = blocked
        if restart:
            sampler.begin_check(s)
        if restart or previous != blocked:
            self.save()

    def mark_reconcile(self, board=None):
        """Hold only the GPUs that carry a process nobody's records explain; the run's other GPUs are released now
        (the entry is narrowed to the held ones, and whoever asked is told which are free of this job)."""
        s = self.s
        rc = s.get("_reconcile")
        if not rc:
            return
        newly = [g for g in rc["released"] if g not in (s.get("gpus_released") or [])]
        reheld = [g for g in rc["held"] if g in (s.get("gpus_released") or [])]
        if s["state"] != "needs-reconcile" or newly or reheld or rc["held"] != s.get("held_gpus"):
            s["state"] = s["entry_state"] = "needs-reconcile"
            s["held_gpus"] = rc["held"]
            s["gpus_released"] = rc["released"]     # a GPU an unresolved process moved onto is held again
            notice(self.rid, s, self.hooks, "needs-reconcile", pids=rc["pids"], gpus_held=rc["held"],
                   gpus_released=s["gpus_released"],
                   gpu_diagnostics=s.get("gpu_diagnostics"),
                   action=f"stop them, or confirm they are not this run's: bus reconcile {self.rid} --confirm <pid>")
            if board is not None and newly:
                for req in (s.get("release") or {}).get("requesters_full", []):
                    self.reply(board, req, "yes", f"GPUs {core.gpu_text(newly)} free of this job; GPUs "
                                                  f"{core.gpu_text(rc['held'])} held: a process of ours there is "
                                                  f"not attributed to any run")
        s["gpus_released"] = rc["released"]
        s["gpus_released_checked"] = now()          # gpupool frees only GPUs a fresh, good scan released
        s["needs_reconcile"] = rc["pids"]

    def release_step(self, board):
        s, r = self.s, self.s["release"]
        t = time.time()
        if r["step"] == "close":
            self.track_escaped()     # before the stop: the processes that link an escape to the slice die with it
            out = resolve_intents(self.rid) if s["mode"] == "systemd" else []
            if out:
                r["remains"] = [f"exec {e} outstanding" for e in out]
                stuck = [x["exec_id"] for x in admit_read(self.rid).get("inflight", []) if x.get("needs_owner")]
                if stuck and not r.get("told_exec_owner"):
                    r["told_exec_owner"] = True
                    notice(self.rid, s, self.hooks, "exec-unidentified", execs=stuck,
                           action=f"its client is gone and its launcher cannot be identified; if no such exec is "
                                  f"running, clear it: bus reconcile {self.rid} --cancel-exec <exec-id>")
                return self.tell_stopping(board)
            self.stop_signal("TERM")
            r.update(step="term", term_wall=t)
            return
        if r["step"] == "term":
            if s["mode"] == "systemd":
                self.track_escaped()
            gone = (slice_state(s["units"]["cgroup_path"]) in ("gone", "empty") and not self.escaped_live()) \
                if s["mode"] == "systemd" else self.group_state() == "gone"
            if not gone and t - r["term_wall"] < core.TERM_GRACE_S():
                return
            if not gone:
                self.stop_signal("KILL")
                if s["mode"] == "systemd":
                    sysctl("stop", s["units"]["slice"])
            r.update(step="verify", kill_wall=t)
        if r["step"] == "verify":
            if s["mode"] == "systemd" and t - (r["kill_wall"] or t) > 1 and (
                    slice_state(s["units"]["cgroup_path"]) == "populated" or self.escaped_live()):
                self.stop_signal("KILL")        # anything placed in the slice after the stop is the run's too
            ok, remains = self.verify(board)
            r["remains"] = remains
            if ok:
                return self.finish(board, released=True)
            self.mark_reconcile(board)
            self.tell_stopping(board)

    def tell_stopping(self, board):
        r = self.s["release"]
        if time.time() - (r.get("told") or 0) >= 60:
            r["told"] = time.time()
            what = "; ".join(r.get("remains") or []) or "checking"
            notice(self.rid, self.s, self.hooks, "stopping", remains=r.get("remains"),
                   gpu_diagnostics=self.s.get("gpu_diagnostics"))
            for req in r.get("requesters_full", []):
                self.reply(board, req, "yes", f"stopping, not yet free: {what}")

    def finish(self, board, released, main_exit=False):
        """The run is free of its GPUs: state ended, entry archived, units cleaned up, the requesters told."""
        s = self.s
        if released:
            s["end_reason"] = s["release"]["reason"]
            if not s["release"].get("job_exited_before"):
                s["ended_by_release"] = True          # exit_status null: the job did not exit on its own
                s["job_status_after_release"] = s.get("exit_status")
                s["exit_status"] = None
        other = s.get("_other_on_gpus") or []
        text = ((f"released: GPUs {core.gpu_text(s['gpus'])} free of this job" if released
                 else f"ended ({s.get('end_reason')}); GPUs {core.gpu_text(s['gpus'])} free of this job")
                + (f" (other processes on them: {', '.join(other)})" if other else ""))
        for req in (s.get("release") or {}).get("requesters_full", []):
            self.reply(board, req, "yes", text)
        s["state"] = "ended"
        s["entry_state"] = "ended"
        s["ended"] = now()
        close_admission(self.rid)
        self.archive_entry(board)
        if s["mode"] == "systemd" and not main_exit:
            sysctl("stop", s["units"]["main"])
            sysctl("reset-failed", s["units"]["main"])
            sysctl("stop", s["units"]["slice"])
        notice(self.rid, s, self.hooks, "released" if released else "ended", reason=s.get("end_reason"),
               exit_status=s.get("exit_status"), text=text)
        if released:
            notice(self.rid, s, self.hooks, "ended", reason=s.get("end_reason"), exit_status=s.get("exit_status"))
        self.save()

    # --- the main service

    def main_status(self, p):
        """None while the job's leader runs; else its exit status (128+signal for a signal)."""
        s = self.s
        if s["mode"] == "fallback":
            self.reap()
            return s.get("exit_status")
        if p.get("LoadState") == "not-found":
            return s.get("exit_status") if s.get("exit_status") is not None else -1
        if p.get("ActiveState") == "inactive" and not p.get("InvocationID"):
            if s.get("exit_status") is None:
                raise Refused("the inactive job unit has no invocation ID and the leader's exit status is unknown")
            return s["exit_status"]
        if (p.get("MainPID") == "0" and int(p.get("ExecMainExitTimestampMonotonic") or 0) > 0
                and p.get("ExecMainCode") in ("1", "2", "3") and p.get("ExecMainStatus", "").isdigit()):
            code, st = int(p["ExecMainCode"]), int(p["ExecMainStatus"])
            return 128 + st if code in (2, 3) else st
        return None

    def read_main_pin(self, p):
        s = self.s
        name = "main-cgroup.json"
        fd = core.walk(ctl_dir(self.rid))
        try:
            record = core.read_json(fd, name)
            if not record and not s.get("main_pin_required"):
                try:
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    return None
        finally:
            os.close(fd)
        pin = record[0] if record else None
        if (not isinstance(pin, dict) or not all(isinstance(pin.get(k), str) and pin[k]
                                                for k in ("run", "path", "boot", "invocation"))
                or not pin["path"].startswith("/")
                or not isinstance(pin.get("identity"), list) or len(pin["identity"]) != 2
                or not all(type(x) is int for x in pin["identity"])):
            raise Refused("the job cgroup launch identity is missing or unreadable")
        invocation = p.get("InvocationID")
        stopped_without_id = s.get("exit_status") is not None and p.get("ActiveState") == "inactive" and not invocation
        if pin["run"] != s["run"] or (p.get("LoadState") != "not-found" and not stopped_without_id
                                      and invocation != pin["invocation"]):
            raise Refused("the job unit's invocation no longer matches this run")
        return pin

    def main_cgroup_path(self, pin):
        units = self.s["units"]
        if pin:
            return pin["path"]
        if units.get("cgroup_path"):
            return os.path.join(units["cgroup_path"], units["main"])
        return None

    def clean_main_cgroup(self, p, pin):
        s = self.s
        path = self.main_cgroup_path(pin)
        if not path or p.get("ControlGroup") not in ("", None, path):
            raise Refused("the job unit's cgroup path is unknown or changed")
        term_at = s.get("main_term_at")
        same_boot = pin and pin["boot"] == core.boot_id()
        if same_boot and term_at is not None and time.monotonic() - term_at < LEADER_EXIT_GRACE_S:
            return "waiting 10 s after SIGTERM to the job cgroup"
        try:
            fd = core.walk(CG_ROOT + path)
        except FileNotFoundError:
            return None
        try:
            if pin and (not same_boot or cgroup_identity(fd) != pin["identity"]):
                raise Refused("the job cgroup no longer matches the launch record")
            if not cgroup_populated(fd):
                return None
            if not pin:
                raise Refused("job cgroup is populated and has no launch identity (run started by an older build)")
            if p.get("InvocationID") != pin["invocation"]:
                raise Refused("job cgroup is populated but its unit invocation cannot be verified")
            self.track_escaped()
            self.save()       # adoption must keep the escapes even after their in-slice parents die
            sig = signal.SIGTERM if term_at is None else signal.SIGKILL
            failed = signal_job_cgroup(fd, path, sig, s["log"])
            detail = f"; signal errors: {failed}" if failed else ""
            if sig == signal.SIGTERM:
                s["main_term_at"] = time.monotonic()
                return "waiting 10 s after SIGTERM to the job cgroup" + detail
            return ("job cgroup still populated after SIGKILL" + detail) if cgroup_populated(fd) else None
        finally:
            os.close(fd)

    def retire_unit(self, kind, p, path):
        if p.get("LoadState") == "not-found":
            return None
        expected = self.s["retire_invocations"][kind]
        invocation, active = p.get("InvocationID"), p.get("ActiveState")
        name = "job unit" if kind == "main" else "run slice"
        if invocation and invocation != expected:
            raise Refused(f"the {name}'s invocation changed during reclamation")
        if active == "inactive":
            if kind == "main" and not invocation:
                self.main_status(p)
            return None
        if not invocation or not active or p.get("ControlGroup") not in ("", None, path):
            return f"cannot verify the {name}'s invocation for reclamation"
        if kind == "main" and active not in ("deactivating", "failed") and self.main_status(p) is None:
            raise Refused("the job unit's invocation changed during reclamation")
        if active == "deactivating":
            return f"waiting for systemd to confirm the {name} is inactive"
        if active == "failed":
            if stop_invocation(invocation, reset_failed=True):
                return f"waiting for systemd to confirm the {name} is inactive"
            return f"systemd did not clear the failed {name}"
        if stop_invocation(invocation):
            return f"waiting for systemd to confirm the {name} is inactive"
        return f"systemd did not queue Stop for the {name}"

    def retire_exited_units(self, p, pin):
        units = self.s["units"]
        path = self.main_cgroup_path(pin)
        if any(slice_state(cg) not in ("empty", "gone") for cg in (path, units["cgroup_path"])):
            return "the job cgroup or slice is no longer empty"
        ok, main = unit_query(units["main"], *MAIN_STATUS_FIELDS)
        if not ok:
            return "systemd did not answer during job unit reclamation"
        slice_path = units["cgroup_path"]
        ok, slice_props = unit_query(units["slice"], "LoadState", "ActiveState", "ControlGroup", "InvocationID")
        if not ok:
            return "systemd did not answer during slice reclamation"
        invocations = self.s.get("retire_invocations")
        if invocations is None:
            slice_id = slice_props.get("InvocationID") or None
            slice_stopped = slice_props.get("LoadState") == "not-found" or slice_props.get("ActiveState") == "inactive"
            if slice_props.get("ControlGroup") not in ("", None, slice_path) or (not slice_id and not slice_stopped):
                return "cannot verify the run slice's invocation for reclamation"
            main_id = pin["invocation"] if pin else p.get("InvocationID") or None
            self.s["retire_invocations"] = {"main": main_id, "slice": slice_id}
            try:
                self.save()
            except OSError:
                del self.s["retire_invocations"]
                raise
        elif "main" not in invocations or "slice" not in invocations:
            raise Refused("both unit invocations must be recorded before reclamation")
        waiting = self.retire_unit("main", main, path)
        if waiting:
            return waiting
        if slice_state(slice_path) not in ("empty", "gone"):
            return "the run slice is no longer empty"
        return self.retire_unit("slice", slice_props, slice_path)

    def leader_exit_step(self, board):
        s = self.s
        systemd = s["mode"] == "systemd"
        p = {}
        if systemd:
            ok, p = unit_query(s["units"]["main"], *MAIN_STATUS_FIELDS)
            if not ok:
                if s.get("main_exit_seen") and not s.get("main_identity_hold"):
                    self.hold_main_cleanup("systemd did not answer about the job's unit")
                return
        try:
            pin = self.read_main_pin(p) if systemd else None
            st = self.main_status(p)
        except (OSError, Refused) as e:
            s["main_identity_hold"] = True
            self.hold_main_cleanup(str(e), state="needs-reconcile")
            return
        if st is None and s.get("exit_status") is None:
            if s.pop("main_identity_hold", False):
                s["state"] = s["entry_state"] = "running"
                s.pop("leader_remains", None)
            return
        s.pop("main_identity_hold", None)
        saved_status = s.get("exit_status")
        if saved_status is None and st is not None and st >= 0:
            s["exit_status"] = st
        if not s.get("main_exit_seen") or s.get("exit_status") != saved_status:
            s["main_exit_seen"] = True
            self.save()
        out = resolve_intents(self.rid) if systemd else []
        if systemd:
            try:
                waiting = self.clean_main_cgroup(p, pin)
            except (OSError, Refused, ValueError, KeyError) as e:
                waiting = str(e)
            if waiting:
                self.hold_main_cleanup(waiting)
                return
        ok, remains = (False, [f"exec {e} outstanding" for e in out]) if out else self.verify(board)
        if ok:
            if systemd:
                try:
                    waiting = self.retire_exited_units(p, pin)
                except Refused as e:
                    s["main_identity_hold"] = True
                    self.hold_main_cleanup(str(e), state="needs-reconcile")
                    return
                if waiting:
                    self.hold_main_cleanup(waiting)
                    return
            expired = sampler.final_error(s, self.gpu_decision_sample)
            if expired:
                self.hold_main_cleanup(expired)
                return
            s["end_reason"] = f"exited rc={s.get('exit_status')}"
            self.finish(board, released=False, main_exit=systemd)
            return
        if s["state"] == "running":
            s["state"] = s["entry_state"] = "leader-exited"
            notice(self.rid, s, self.hooks, "leader-exited", exit_status=s.get("exit_status"), remains=remains)
        if not out:
            self.mark_reconcile(board)
        s["leader_remains"] = remains

    def hold_main_cleanup(self, waiting, state="stopping"):
        s = self.s
        s["state"] = s["entry_state"] = state
        s["held_gpus"] = list(s["gpus"])
        s["gpus_released"] = []
        s.pop("gpus_released_checked", None)
        if s.get("leader_remains") != [waiting]:
            notice(self.rid, s, self.hooks, state, remains=[waiting], gpus_held=s["held_gpus"])
        s["leader_remains"] = [waiting]

    def start_main(self):
        s = self.s
        rc, out = start_main_unit(self.rid, s)
        if rc:
            raise Refused(f"systemd-run for the job failed: {out.strip()[:300]}")
        self.handoff_done()

    def handoff_done(self):
        s = self.s
        s["units"]["cgroup_path"] = s["units"].get("cgroup_path") or cgroup_of(s["units"]["slice"], tries=5) \
            or recover_cgroup(s["units"]["slice"])
        s.pop("handoff_starting", None)
        s.pop("handoff_waits", None)
        s.pop("check_started_mono", None)
        s.pop("check_board_blocked", None)
        s["state"] = s["entry_state"] = "running"
        s["main_started"] = s.get("main_started") or now()
        with admit_lock(self.rid):       # exec opens only once the handoff is done and the job runs
            a = admit_read(self.rid)
            if a.get("admission") == "handoff":
                a["admission"] = "open"
                admit_write(self.rid, a)

    def try_handoff(self, board, entries):
        s = self.s
        self.prepare_gpu_check(entries)
        sample = sampler.decision_sample()
        s["handoff_waits"] = handoff_waits(entries, s, sample)
        if s["handoff_waits"]:
            return
        s["handoff_starting"] = True
        s["main_pin_required"] = True
        self.save()          # a supervisor restarting here checks the unit before attempting a launch
        board.recheck()
        latest = handoff_entries(board) if board.ok and not board.pending else None
        if latest is None:
            s["handoff_waits"] = ["board entries unavailable: waiting"]
        else:
            self.prepare_gpu_check(latest)
            s["handoff_waits"] = handoff_waits(latest, s, sample)
            if not s["handoff_waits"]:
                changed = sampler.final_error(s, sample)
                if changed:
                    s["handoff_waits"] = [changed]
        if s["handoff_waits"]:
            s.pop("handoff_starting", None)
            return
        self.start_main()
        notice(self.rid, s, self.hooks, "started", note="handoff complete")

    # --- one pass

    def save_completed_pass(self):
        self.s["supervisor"].update(healthy=True, completed_ns=time.monotonic_ns())
        self.save()

    def one_pass(self):
        s = self.s
        t0 = time.monotonic()
        t = now()
        if s["mode"] == "fallback":
            try:
                sampler.start_fallback(own_bus())
            except OSError as e:
                print(f"bus: cannot start fallback sampler: {e}", file=sys.stderr)
        board = None
        try:
            pin = s["board"]
            board = core.Board(pin["path"], (pin["inode"], pin["fsid"])).lease()
            board.recheck()
        except (OSError, Refused) as e:
            if board is not None:
                board.close()
            board = None
            err = str(e)
        with_board = board is not None and board.ok and not board.pending
        entry_board = board if with_board else _NoBoard()
        if not with_board:
            if not s.get("identity_alarm"):
                s["identity_alarm"] = t
                notice(self.rid, s, self.hooks, "board-identity-changed",
                       detail=err if board is None else f"{board.path}: inode or filesystem id differs",
                       action="board actions are suspended and the job keeps running")
        elif s.get("identity_alarm"):
            s.pop("identity_alarm")
            notice(self.rid, s, self.hooks, "board-identity-restored")
        try:
            if s["state"] == "starting" and self.resolve_starting() != "running":
                if s["state"] == "ended":
                    return
                s["last_pass"] = t
                self.save_completed_pass()
                return
            if s["mode"] == "systemd" and s["state"] in ("running", "leader-exited", "stopping", "needs-reconcile") \
                    and not s["units"].get("cgroup_path"):
                s["units"]["cgroup_path"] = recover_cgroup(s["units"]["slice"])
                if not s["units"]["cgroup_path"]:
                    s["pending_verification"] = "the slice's cgroup path is unknown and systemd did not answer"
                else:
                    s.pop("pending_verification", None)
            # owner's release (private, not a board record)
            for name in sorted(os.listdir(ctl_dir(self.rid))):
                if name.startswith("release-"):
                    d = core.read_private(os.path.join(ctl_dir(self.rid), name)) or {}
                    if s["state"] in NONTERMINAL:
                        self.start_release(d.get("reason") or "released by its owner")
                    os.unlink(os.path.join(ctl_dir(self.rid), name))
                elif name.startswith("reconcile-"):
                    d = core.read_private(os.path.join(ctl_dir(self.rid), name)) or {}
                    have = {(r["pid"], r.get("ticks")) for r in s.get("reconciled", []) if isinstance(r, dict)}
                    s["reconciled"] = [r for r in s.get("reconciled", []) if isinstance(r, dict)] + [
                        r for r in d.get("identities") or [] if (r.get("pid"), r.get("ticks")) not in have]
                    os.unlink(os.path.join(ctl_dir(self.rid), name))
            rows, entries = [], []
            if with_board:
                entries = bk.entries_with_occupancy(board)
                if board.inbox_owner(self.rid) == core.USER:
                    msgs = board.messages(self.rid)
                    s.pop("inbox_unavailable", None)
                else:
                    msgs = []
                    s["inbox_unavailable"] = True
                rows = self.board_rows(board, t, entries, msgs)
                for r in rows:
                    key = f"{r['id']}@{r.get('revision')}"
                    if r.get("state") == "lapsed" and key not in s.setdefault("lapsed", []):
                        s["lapsed"].append(key)
                if time.monotonic() - t0 > core.PASS_BUDGET_S():
                    raise TimeoutError("board work over its deadline")
            prot, own = self.protected(rows, t)
            if own and s.get("booking_revision") in [own.get("revision")] + (own.get("lineage") or []):
                s["booking_revision"] = own["revision"]   # a narrowing revision keeps the run's tie to its booking
            if own and s.get("arrival_recorded") and s.get("arrival_revision") != own["revision"]:
                s["arrival_recorded"] = False       # a new revision of the booking needs its own arrival
            if (with_board and own and s["class"] == "scheduled" and own["user"] == core.USER
                    and own.get("state") == "standing" and not s.get("arrival_recorded")
                    and set(s["gpus"]) <= set(own["gpus"]) and s.get("booking_revision") == own["revision"]
                    and s["state"] in ("running", "waiting-handoff")
                    and max(own["start"], own["objection_close"]) <= t <= own.get("lapse_at", t)):
                try:
                    s["arrival_recorded"] = bk.record_arrival(board, own["id"], own["revision"], self.rid, s["run"], t)
                    s["arrival_revision"] = own["revision"]
                    s.pop("arrival_error", None)
                except (OSError, Refused) as e:
                    s["arrival_error"] = str(e)
            s["protected_until"] = own["end"] if prot else None
            if own and s["class"] == "scheduled" and own.get("state") == "objected" and not s.get("told_objected"):
                s["told_objected"] = True
                o = (own.get("objections") or [{}])[0]
                notice(self.rid, s, self.hooks, "booking-objected", booking=own["id"], why=own.get("why"),
                       reason=o.get("reason"), objector=o.get("user"))
            # handoff: an exclusive scheduled run waits for the booked GPUs to be free of everyone
            if s["state"] == "waiting-handoff":
                known = main_unit_state(s["units"]["main"])      # the unit's real state comes first
                # the booking is over only on evidence: a readable board showing it gone or past its end. An
                # unreadable or replaced board defers every decision; absence of evidence stops nothing
                booking_over = with_board and (own is None or t >= own.get("end", 0))
                if known == "exists":
                    # started by a supervisor that died before saving it: the job runs, so it is finished as a
                    # handoff and, if its booking is gone, stopped through the verified release, never just ended
                    self.handoff_done()
                    notice(self.rid, s, self.hooks, "started", note="handoff complete (recovered after adoption)")
                    if booking_over:
                        self.start_release("the booking ended while the GPUs were being handed over")
                elif known == "absent" and booking_over:
                    s["end_reason"] = "the booking ended before the GPUs were handed over"
                    return self.finish(board if with_board else _NoBoard(), released=False)
                elif known == "absent" and not with_board:
                    s["handoff_waits"] = ["board unreadable or its identity changed: waiting"]
                elif known == "absent":
                    self.try_handoff(board, entries)
                else:
                    s["pending_verification"] = "systemd did not answer about the job's unit"
            # requests and bookings (board records): only with the board's identity intact
            if with_board and s["state"] in ("running", "leader-exited", "waiting-handoff", "stopping", "needs-reconcile") \
                    and not s.get("release") and not s.get("main_identity_hold"):
                for m in msgs:
                    if m["kind"] != "request" or m["request_id"] in s["requests"]:
                        continue
                    why = self.authorized(board, m, prot)
                    s["requests"][m["request_id"]] = dict(first_seen=t, sender=m["sender"], msg=m["id"],
                                                          state="release" if why is None else why)
                    if why is None:
                        req = dict(sender=m["sender"], reply_to=m["reply_to"], request_id=m["request_id"])
                        self.start_release(f"request {m['id']} from {m['sender']}", [m["sender"]])
                        s["release"].setdefault("requesters_full", []).append(req)
                        notice(self.rid, s, self.hooks, "request", sender=m["sender"], msg=m["id"],
                               gpus=m.get("gpus"), minutes=m.get("minutes"), note=m.get("note", ""))
                        break
                    if why == "protected":
                        self.reply(board, m, "no", f"scheduled run inside its standing booking {own['id']} until "
                                                   f"{time.strftime('%m-%d %H:%M', time.localtime(own['end']))}")
                        notice(self.rid, s, self.hooks, "request", sender=m["sender"], msg=m["id"], refused=why)
                if not s.get("release") and not prot:
                    yield_to = bk.standing_active_on(rows, s["gpus"], t, exclude=s.get("booking"))
                    if yield_to:
                        b = yield_to[0]
                        self.start_release(f"yielded to booking {b['id']}")
                        board.log("yield", entry=self.rid, booking=b["id"], booker=b["user"])
                    elif s["state"] in ("running", "leader-exited"):
                        self.notice_bookings_ahead(rows, t)
            if s.get("release"):
                self.release_step(entry_board)
                if s["state"] == "ended":
                    return
            # the main service and the slice
            if s["state"] in ("running", "leader-exited", "stopping", "needs-reconcile") and not s.get("release"):
                self.leader_exit_step(entry_board)
                if s["state"] == "ended":
                    return
            if s["mode"] == "systemd" and s["state"] in ("running", "leader-exited"):
                self.track_escaped()
            self.passes += 1
            if self.passes % core.SAMPLE_EVERY() == 1 % core.SAMPLE_EVERY() and s["state"] == "running":
                self.sample()
            if entry_board.ok and s["state"] in NONTERMINAL:
                try:
                    self.publish_entry(entry_board)
                    s.pop("board_error", None)
                except (OSError, Refused) as e:
                    s["board_error"] = str(e)
            s["last_pass"] = t
            s["last_pass_s"] = round(time.monotonic() - t0, 3)
            s["max_pass_s"] = max(s.get("max_pass_s") or 0, s["last_pass_s"])
            self.save_completed_pass()
        finally:
            if board is not None:
                board.close()

    def board_rows(self, board, t, entries, msgs):
        """Booking states for this pass, from every receipt read and hashed now. Each pass decides whether the run
        continues (a backfill run yields to a standing booking it must see), so no pass trusts a cache."""
        return bk.evaluate(board, t, entries=entries, sticky_lapsed=set(self.s.get("lapsed", [])), cache=None)

    def sample(self):
        """Every SAMPLE_EVERY passes: the GPUs' utilization, kept privately; under 5% for 30 min marks idle backfill."""
        s = self.s
        rows = sampler.index(sampler.read_or_direct())
        if any(g not in rows or rows[g]["state"] != "ok" for g in s["gpus"]):
            return
        util = {g: rows[g]["util"] for g in s["gpus"]}
        u = max((util.get(g) or 0) for g in s["gpus"])
        try:
            with open(os.path.join(core.private_dir("usage"), f"{self.rid}.jsonl"), "a") as f:
                f.write(json.dumps(dict(t=now(), util={g: util.get(g) for g in s["gpus"]})) + "\n")
        except OSError:
            pass
        if u >= 5:
            s.pop("idle_since", None)
            s["idle_backfill"] = False
        else:
            s.setdefault("idle_since", now())
            s["idle_backfill"] = s["class"] == "backfill" and now() - s["idle_since"] >= core.IDLE_S()

    # --- the loop

    def run(self):
        from . import sampler_rollout

        sampler_rollout.resume()
        if not self.lock.acquire():
            print(f"bus: another supervisor holds {self.rid}; this one exits", file=sys.stderr)
            return 3
        try:
            try:
                self.s = state_for_supervision(self.rid)
            except Refused as e:
                with open(os.path.join(core.private_dir(), "notices.jsonl"), "a") as f:
                    f.write(json.dumps(dict(event="refused", id=self.rid, time=now(), detail=str(e))) + "\n")
                print(f"bus: {e}", file=sys.stderr)
                return 1
            s = self.s
            self.hooks = Hooks(s.get("on_message"))
            self.check_pidfd()
            prev = s.get("supervisor") or {}
            s["supervisor"] = dict(code=build_id(), pid=os.getpid(), boot_id=core.boot_id(),
                                   ticks=core.proc_ticks(os.getpid()))
            if self.adopt:
                s.setdefault("adoptions", []).append(dict(t=time.time(), code=build_id(), previous=prev.get("code")))
                s["adoptions"] = s["adoptions"][-20:]
            if self.resolve_starting() == "ended":
                return 0
            self.save()
            while s["state"] in NONTERMINAL:
                start = time.monotonic()
                try:
                    if os.environ.get("AGENT_BUS_TEST_STALL") and os.path.exists(os.environ["AGENT_BUS_TEST_STALL"]):
                        time.sleep(core.PASS_S())
                        continue
                    self.one_pass()
                except (OSError, TimeoutError, ValueError, KeyError, Refused) as e:
                    # an incomplete pass touches nothing; the next pass tries again
                    s.setdefault("pass_errors", []).append(f"{now()} {type(e).__name__}: {str(e)[:200]}")
                    s["pass_errors"] = s["pass_errors"][-20:]
                if s["state"] not in NONTERMINAL:
                    break
                self.maybe_restore_units()
                self.maybe_upgrade()
                t = time.monotonic()
                pause = max(0.0, core.PASS_S() - (t - start))
                if not s.get("release") and s.get("main_term_at") is not None:
                    grace_left = s["main_term_at"] + LEADER_EXIT_GRACE_S - t
                    if grace_left > 0:
                        pause = min(pause, grace_left)
                time.sleep(pause)
            return 0
        finally:
            self.lock.release()

    def check_pidfd(self):
        """Without pidfd nothing of the run outside its slice can be signaled safely: releases stay unverified and its
        GPUs stay held. That is the safe side, and the owner is told once."""
        if self.s.get("mode") == "systemd" and not pidfd_available() and not self.s.get("told_pidfd"):
            self.s["told_pidfd"] = True
            notice(self.rid, self.s, self.hooks, "pidfd-unavailable",
                   action="this host lacks pidfd (Linux 5.3+, Python 3.9+): processes of this run outside its slice "
                          "cannot be signaled, so a release may not complete and its GPUs stay held")

    def resolve_starting(self):
        """A run found in `starting` (its client died early): running when systemd shows its main unit, ended only when
        systemd positively reports there is none; a failed query leaves it starting, to be asked again next pass."""
        s = self.s
        if s["state"] != "starting" or s["mode"] != "systemd":
            return s["state"]
        if s.get("handoff"):
            s["state"] = s["entry_state"] = "waiting-handoff"
            sampler.begin_check(s)
            self.save()
            return s["state"]
        known = "exists" if s.get("main_started") else main_unit_state(s["units"]["main"])
        if known == "exists":
            s["state"] = s["entry_state"] = "running"
        elif known == "absent":
            close_admission(self.rid)
            s["state"] = s["entry_state"] = "running"
            self.start_release(s.get("launch_failed") or "its units never started")
        else:
            s["pending_verification"] = "systemd did not answer about the job's unit; still starting"
        return s["state"]

    def maybe_restore_units(self):
        """Every RESTORE_UNITS_S, start this account's enabled agent-bus units that a reboot left stopped."""
        if self.s["mode"] != "systemd":
            return
        t = time.monotonic()
        if getattr(self, "_restored_at", None) is not None and t - self._restored_at < RESTORE_UNITS_S:
            return
        self._restored_at = t
        from . import auto_upgrade
        try:
            started = auto_upgrade.restore_units()
            auto_upgrade.trigger_stale_check()
        except (OSError, Refused) as e:
            print(f"bus: cannot check the agent-bus units: {e}", file=sys.stderr)
            return
        if started:
            print(f"bus: asked systemd to start {', '.join(started)}, which were enabled but not running", file=sys.stderr)

    def maybe_upgrade(self):
        """Hot update: when the installed build differs from this one, save, drop the lock and exec it."""
        if self.s["mode"] != "systemd":
            return
        inst = installed_build()
        if not inst or inst == build_id():
            return
        target = os.path.realpath(core.BIN())
        self.s["exec_at"] = time.time()
        self.save()
        try:
            sys.stdout.flush()
            self.lock.release()
            os.execv(sys.executable, [sys.executable, "-IB", target, "supervise", self.rid, "--adopt"])
        except OSError as e:
            with open(os.path.join(core.private_dir(), "notices.jsonl"), "a") as f:
                f.write(json.dumps(dict(event="upgrade-exec-failed", id=self.rid, time=now(), detail=repr(e))) + "\n")
            os._exit(1)   # the adopt timer takes over


class _NoBoard:
    """Stands in for the board while its identity is changed: every write is suppressed."""
    ok = False

    def log(self, *a, **k):
        pass

    def inbox_owner(self, box):
        return None

    def dir(self, *a):
        return None


def overlapping_entries(entries, s):
    return [e for e in entries if e["id"] != s["id"] and set(e["gpus"]) & set(s["gpus"])]


def handoff_entries(board):
    if board.dir("agents") is None:
        return None
    warnings = len(board.warnings)
    entries = bk.entries_with_occupancy(board)
    return entries if len(board.warnings) == warnings else None


def handoff_waits(entries, s, sample):
    """What an exclusive scheduled launch still waits for: every other entry on its GPUs (an entry is on the board until
    its owner's release has been verified and it is archived, so a stale heartbeat does not end the wait), every GPU
    that nvidia-smi does not identify, and any process of anyone on them."""
    waits = []
    for e in overlapping_entries(entries, s):
        occ = "" if e.get("occupancy") == "live" else ", occupancy unknown"
        waits.append(f"entry {e['id']} ({e['user']}, {e['state']}{occ})")
    targets, err = sampler.qualifying(s, sample)
    if err:
        return waits + [err]
    for g, gpu in targets.items():
        if sampler.unattributed(gpu):
            waits.append(f"GPU {g} has unattributed memory")
        for proc in gpu["procs"]:
            uid = sampler.process_uid(proc)
            owner = core.owner_name(uid) if uid is not None else "unknown identity"
            waits.append(f"process {proc['pid']} ({owner})")
    _, expired = sampler.qualifying(s, sample)
    if expired:
        waits.append(expired)
    return waits


# ------------------------------------------------------------------------------------------------ starting a run

LEADER_SIGNALS = ["SIGHUP", "SIGINT", "SIGQUIT", "SIGILL", "SIGTRAP", "SIGABRT", "SIGBUS", "SIGFPE", "SIGKILL", "SIGUSR1",
                  "SIGSEGV", "SIGUSR2", "SIGPIPE", "SIGALRM", "SIGTERM", "SIGXCPU", "SIGXFSZ", "SIGSYS"]


def start_main_unit(rid, s):
    if not s.get("main_pin_required"):
        s["main_pin_required"] = True
        core.write_private(state_path(rid), s)
    u = s["units"]
    props = ["-p", "Type=exec", "-p", "RemainAfterExit=yes", "-p", f"WorkingDirectory={s['cwd']}",
             "-p", f"StandardOutput=append:{s['log']}", "-p", f"StandardError=append:{s['log']}",
             "-p", "KillMode=control-group", "-p", "TimeoutStopSec=10",
             # a leader exiting nonzero or by a signal would fail the unit, and systemd would then kill everything
             # left in its cgroup: every status counts as success, so the release rule decides (ExecMainStatus keeps
             # the real one)
             "-p", "SuccessExitStatus=" + " ".join([str(i) for i in range(1, 256)] + LEADER_SIGNALS)]
    if s.get("mem_max"):
        props += ["-p", f"MemoryMax={int(s['mem_max'])}M", "-p", "MemorySwapMax=0"]
    return systemd_run([f"--unit={u['main']}", f"--slice={u['slice']}", *props, *passthrough_env(), "--",
                        sys.executable, "-IB", own_bus(), "_job", rid])


def job_main(rid):
    """`bus _job <id>`: the main service's first process; becomes `bash -c '<command>'` with the saved environment."""
    spec = core.read_private(job_path(rid))
    if not spec:
        print(f"bus: no job spec for {rid}", file=sys.stderr)
        return 1
    s = load_state(rid)
    path = core.proc_cgroup(os.getpid())
    invocation = os.environ.get("INVOCATION_ID")
    if not invocation or not path or path.split("/")[-2:] != [s["units"]["slice"], s["units"]["main"]]:
        raise Refused("cannot pin the job cgroup at launch")
    fd = core.walk(CG_ROOT + path)
    try:
        pin = dict(run=s["run"], path=path, boot=core.boot_id(), identity=cgroup_identity(fd), invocation=invocation)
    finally:
        os.close(fd)
    fd = core.walk(ctl_dir(rid))
    try:
        core.publish(fd, "main-cgroup.json", core.dumps(pin), mode=0o600)
    except FileExistsError:
        raise Refused("this run already has a job cgroup identity")
    finally:
        os.close(fd)
    os.chdir(spec["cwd"])
    os.execve("/bin/bash", ["bash", "-c", spec["command"]], spec["env"])


def has_unpublished_admission(board, gpus):
    """A launcher may have committed private state before its supervisor publishes an entry."""
    pin = board.pin_fields()
    for name in os.listdir(runs_dir()):
        if not name.endswith(".json") or name.endswith((".job.json", ".admit.json")):
            continue
        s = core.read_private(os.path.join(runs_dir(), name)) or {}
        if (s.get("board") == pin and s.get("host") == core.HOST and s.get("state") in NONTERMINAL
                and set(gpus).intersection(s.get("gpus", ()))):
            return True
    return False


def classify(board, rows, gpus, scheduled, t):
    """Design 4.1 at launch: (class, booking row, protection text). Refuses what the class rules forbid."""
    if scheduled:
        b = next((r for r in rows if r["id"] == scheduled), None)
        if b is None:
            raise Refused(f"no booking {scheduled} on the board")
        if b["user"] != core.USER:
            raise Refused(f"{scheduled} is {b['user']}'s booking; --scheduled needs your own")
        if not set(gpus) <= set(b["gpus"]):
            raise Refused(f"{scheduled} covers GPUs {core.gpu_text(b['gpus'])}, not {core.gpu_text(gpus)}")
        if b.get("released_from"):
            raise Refused(f"{scheduled} was released after owner idleness")
        if t >= b["end"]:
            raise Refused(f"{scheduled} ended at {time.strftime('%m-%d %H:%M', time.localtime(b['end']))}")
    other = bk.standing_active_on(rows, gpus, t, exclude=scheduled)
    if other:
        o = other[0]
        raise Refused(f"GPUs {core.gpu_text(sorted(set(o['gpus']) & set(gpus)))} are inside {o['user']}'s standing "
                      f"booking {o['id']} until {time.strftime('%m-%d %H:%M', time.localtime(o['end']))}")
    if not scheduled:
        return "backfill", None, "backfill: preemptible by any authorized request and by any standing booking's start"
    b = next(r for r in rows if r["id"] == scheduled)
    frm = max(b["start"], b.get("objection_close") or b["start"])
    if b.get("state") == "standing" and frm <= t:
        text = f"protected until {time.strftime('%m-%d %H:%M %Z', time.localtime(b['end']))} (booking standing)"
    elif b.get("state") in ("pending", "standing"):
        text = (f"protected from {time.strftime('%m-%d %H:%M', time.localtime(frm))} to "
                f"{time.strftime('%m-%d %H:%M %Z', time.localtime(b['end']))} if the booking stands; backfill until then")
    else:
        text = f"not protected: booking {b['id']} is {b.get('state')} ({b.get('why')}); runs as backfill"
    return "scheduled", b, text


def cmd_run(a):
    from . import auto_upgrade
    launch = auto_upgrade.lock(shared=True)
    if not launch.acquire():
        raise Refused("another build operation holds the launch lock; retry bus run")
    try:
        if auto_upgrade.read_state().get("pending"):
            raise Refused("an interrupted upgrade is awaiting recovery; retry bus run after adoption")
        root = build_root()
        if os.path.dirname(root) == os.path.realpath(core.BUILDS()) and root != build_root(core.BIN()):
            raise Refused("the installed build changed; retry bus run using the installed entry point")
        return launch_run(a, launch)
    finally:
        launch.release()


def launch_run(a, launch):
    conf = core.load_conf()
    board = core.Board.from_conf(conf, upgrade_locked=True)
    try:
        board.writable()
        if board.host and board.host not in (core.HOST, os.uname().nodename) and not os.environ.get("AGENT_BUS_ANY_HOST"):
            raise Refused(f"runs start on {board.host} (the board's host); this is {core.HOST}")
        gpus = core.parse_gpus(a.gpus, board.ngpus)
        if a.kind not in core.KINDS:
            raise Refused(f"kind must be one of {', '.join(core.KINDS)}")
        if a.note and not core.note_ok(a.note):
            raise Refused(f"note: at most {core.NOTE_MAX} characters")
        t = now()
        entries = bk.entries_with_occupancy(board)
        rows = bk.evaluate(board, t, entries=entries)
        cls, b, prot_text = classify(board, rows, gpus, a.scheduled, t)
        systemd = user_manager_ok()
        if a.exclusive and cls == "scheduled" and not systemd:
            raise Refused("an exclusive scheduled launch needs a user manager (bus doctor)")
        rid = core.new_id(a.slug or a.note or "run", t)
        inbox = board.wdir("inbox")
        for n in range(50):
            # the id is ours only once its private state file is created with O_EXCL: two launches in the same
            # second with the same slug never share an id, and nothing overwrites another run's record
            if core.read_file(board.wdir("agents"), f"{rid}.json") is None and reserve_state(rid):
                try:
                    os.mkdir(rid, PREPARING_INBOX_MODE, dir_fd=inbox)
                    fd = core.sub(inbox, rid)
                    if fd is not None and os.fstat(fd).st_uid != core.UID:
                        os.close(fd)
                        fd = None
                except FileExistsError:
                    fd = None                      # an inbox of that name exists already: not ours to reuse
                if fd is not None:
                    os.close(fd)
                    break
                os.unlink(state_path(rid))
            rid = f"{core.new_id(a.slug or a.note or 'run', t)}-{secrets.token_hex(3)}"
        else:
            raise Refused("could not find a free entry id")
        until = b["end"] if cls == "scheduled" else t + int(float(a.hours or 24) * 3600)
        if a.hours and cls == "scheduled":
            until = min(b["end"], t + int(float(a.hours) * 3600))
        gen = secrets.token_hex(16)
        log = os.path.abspath(a.log) if a.log else os.path.join(runs_dir(), f"{rid}.log")
        cwd = os.path.abspath(a.cwd or os.getcwd())
        env = dict(os.environ, CUDA_DEVICE_ORDER="PCI_BUS_ID", CUDA_VISIBLE_DEVICES=",".join(map(str, gpus)),
                   AGENT_BUS_ID=rid, AGENT_BUS_RUN=gen)
        core.write_private(job_path(rid), dict(command=a.command, cwd=cwd, env=env, log=log))
        un = core.unit_name(rid)
        handoff = bool(a.exclusive and cls == "scheduled")
        s = dict(state_version=STATE_VERSION, id=rid, run=gen, host=core.HOST, user=core.USER,
                 board=dict(path=board.path, inode=board.ino, fsid=board.fsid), state="preparing",
                 entry_state="waiting-handoff" if handoff else "running", end_reason=None, exit_status=None,
                 mode="systemd" if systemd else "fallback", handoff=handoff,
                 units=dict(slice=f"{un}.slice", main=f"{un}-main.service", sup=f"{un}-sup.service", cgroup_path=None),
                 **{"class": cls}, booking=b["id"] if b else None, booking_revision=b["revision"] if b else None,
                 gpus=gpus, started=t, until=until, kind=a.kind,
                 exclusive=bool(a.exclusive), note=a.note or "", stop_cost_min=a.stop_cost_min, cwd=cwd, log=log,
                 mem_max=a.mem_max, on_message=os.path.abspath(a.on_message) if a.on_message else None,
                 checkpoint_dir=a.checkpoint_dir, requests={}, release=None, lapsed=[],
                 session=os.environ.get("CLAUDE_CODE_SESSION_ID"), supervisor=None, notices=[])
        core.write_private(state_path(rid), s)
        if os.path.exists(log) is False:
            open(log, "a").close()
            os.chmod(log, 0o600)
        # A private inbox or a preparing state is proof of death before admission once the board lease is free.
        fd = board.wdir("inbox", rid)
        if os.fstat(fd).st_uid != core.UID:
            raise Refused(f"the inbox for {rid} changed during launch")
        os.fchmod(fd, board.inbox_mode)
        with admit_lock(rid):
            ledger = dict(run=gen, admission="handoff" if handoff else "open", inflight=[])
            admit_write(rid, ledger)
            s["state"] = "starting"
            try:
                core.write_private(state_path(rid), s)  # only this commit makes the run adoptable
            except OSError:
                admit_write(rid, dict(ledger, admission="closed"))
                raise
    finally:
        board.close()
    print(f"bus: {prot_text}", file=sys.stderr)
    if not systemd:
        return run_fallback(rid, a, launch)
    if not handoff:
        rc, out = start_main_unit(rid, s)
        if os.environ.get("AGENT_BUS_TEST_MAIN_TIMEOUT"):
            rc, out = 255, "TimeoutExpired (test)"        # tests: systemd accepted it, the client did not hear back
        if rc:
            known = main_unit_state(s["units"]["main"])
            close_admission(rid)
            if known == "absent":
                # nothing started, by systemd's word: the run still ends only through the supervisor's verified
                # release (slice and GPUs checked), like any other
                s.update(launch_failed=f"the job's unit did not start: {out.strip()[:200]}")
                core.write_private(state_path(rid), s)
            print(f"bus: systemd-run for the job reported {out.strip()[:120]!r}; systemd says the unit is {known}: "
                  f"the supervisor decides from systemd's own state", file=sys.stderr)
        if not rc or known == "exists":
            s["units"]["cgroup_path"] = cgroup_of(s["units"]["slice"], tries=5)
            s["main_started"] = now()
        core.write_private(state_path(rid), s)
    rc, out = systemd_run([f"--unit={s['units']['sup']}", "-p", "Type=exec", *passthrough_env(), "--",
                           sys.executable, "-IB", own_bus(), "supervise", rid])
    if rc and main_unit_state(s["units"]["sup"]) != "exists":
        # the job may be running: nothing is stopped or ended here; the adopt timer supervises it
        print(f"bus: the supervisor did not start ({out.strip()[:160]}); the adopt timer (bus adopt --all) "
              f"supervises {rid}", file=sys.stderr)
    launch.release()
    info = dict(id=rid, run=gen, state_file=state_path(rid), log=log, mode="systemd", slice=s["units"]["slice"],
                main_unit=s["units"]["main"], **{"class": cls}, booking=s["booking"])
    if a.info_file:
        core.write_private(os.path.abspath(a.info_file), info)
    print(f"bus: entry {rid} run {gen}", file=sys.stderr)
    if handoff:
        print(f"bus: exclusive: waiting for the handoff of GPUs {core.gpu_text(gpus)} (state waiting-handoff)",
              file=sys.stderr)
    if a.detach:
        print(json.dumps(info))
        return 0
    return wait_ended(rid, report_handoff=handoff)


def wait_ended(rid, report_handoff=False):
    """The foreground wait: until the private state is ended; exits with the job's status."""
    said = None
    while True:
        s = core.read_private(state_path(rid)) or {}
        if s.get("state") == "ended":
            if s.get("launch_failed"):
                print(f"bus: {s['launch_failed']}", file=sys.stderr)
                return 1
            if s.get("ended_by_release") or (s.get("exit_status") is None and s.get("release")):
                return EXIT_RELEASED
            st = s.get("exit_status")
            return st if isinstance(st, int) and st >= 0 else 1
        if report_handoff and s.get("handoff_waits") != said and s.get("state") == "waiting-handoff":
            said = s.get("handoff_waits")
            print(f"bus: waiting for: {'; '.join(said or []) or 'checking'}", file=sys.stderr)
        time.sleep(1)


def run_fallback(rid, a, launch):
    """No user manager: the client forks the job in a new session and process group and supervises it itself."""
    s = load_state(rid)
    spec = core.read_private(job_path(rid))
    logfd = os.open(spec["log"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            os.dup2(logfd, 1)
            os.dup2(logfd, 2)
            devnull = os.open(os.devnull, os.O_RDONLY)
            os.dup2(devnull, 0)
            os.chdir(spec["cwd"])
            os.execve("/bin/bash", ["bash", "-c", spec["command"]], spec["env"])
        finally:
            os._exit(127)
    os.close(logfd)
    s.update(state="running", entry_state="running", pgid=pid, leader=core.proc_identity(pid), main_started=now())
    core.write_private(state_path(rid), s)
    launch.release()
    info = dict(id=rid, run=s["run"], state_file=state_path(rid), log=spec["log"], mode="fallback", slice=None,
                main_unit=None, **{"class": s["class"]}, booking=s["booking"])
    if a.info_file:
        core.write_private(os.path.abspath(a.info_file), info)
    print(f"bus: entry {rid} run {s['run']} (fallback mode: this process supervises; killing it orphans the job)",
          file=sys.stderr)
    sup = Supervisor(rid, fallback_child=(pid, pid, None))
    sup.run()
    return wait_ended(rid)


# ------------------------------------------------------------------------------------------------ owner commands

def cmd_release(rid, reason=None, wait=None, run=None):
    s = load_state(rid)
    if run is not None and s.get("run") != run:
        raise Refused(f"{rid} is now run {s.get('run')}, not {run}: refusing to release another generation")
    if s["state"] == "ended":
        return dict(id=rid, state="ended", released=True, remains=[])
    d = ctl_dir(rid)
    name = f"release-{time.time():.3f}-{secrets.token_hex(4)}.json"
    tmp = os.path.join(d, "." + name)
    with open(tmp, "w") as f:
        json.dump(dict(reason=reason or "released by its owner", t=now()), f)
    os.link(tmp, os.path.join(d, name))
    os.unlink(tmp)
    end = time.monotonic() + (wait or 0)
    while True:
        s = load_state(rid)
        if s["state"] == "ended" or time.monotonic() >= end:
            r = s.get("release") or {}
            return dict(id=rid, state=s["state"], released=s["state"] == "ended", remains=r.get("remains") or [])
        time.sleep(1)


def cancel_exec(rid, eid):
    """The owner's word that an exec intent whose launcher cannot be identified is not running: cancelled, so the
    release can go on. Refused for an intent whose launcher is known alive or whose scope exists."""
    with admit_lock(rid):
        a = admit_read(rid)
        it = next((x for x in a.get("inflight", []) if x["exec_id"] == eid), None)
        if not it or it["state"] in ("registered", "cancelled"):
            raise Refused(f"no outstanding exec {eid} in {rid}")
        if core.identity_state(it.get("launcher")) == "alive" or unit_exists(scope_unit(rid, eid)):
            raise Refused(f"exec {eid}'s launcher or scope is alive: not cancelled")
        it["state"] = "cancelled"
        it["cancelled_by"] = "owner"
        admit_write(rid, a)
    return dict(id=rid, cancelled=eid)


def cmd_reconcile(rid, confirm):
    """The owner's word on processes of theirs a release cannot attribute: list them, or confirm pids that are not this
    run's. A confirmation is kept as the process's identity (pid, start time, boot id), so a later process that reuses
    the pid inherits nothing; a held process that has left every GPU is confirmed by its recorded identity."""
    s = load_state(rid)
    confirmed_ids = [r for r in s.get("reconciled", []) if isinstance(r, dict)]
    confirmed = {r["pid"] for r in confirmed_ids if core.identity_state(r) == "alive"}
    clear, mine, other, err = gpu_release_check(rid, s["gpus"], confirmed_ids)
    recorded = {int(k): v for k, v in (s.get("unresolved") or {}).items() if not core.identity_gone(v)}
    waiting = sorted(set(mine) | set(recorded))
    if confirm:
        bad = [p for p in confirm if int(p) not in waiting]
        if bad:
            raise Refused(f"{', '.join(map(str, bad))}: not among the processes waiting on this run's reconciliation")
        idents = [recorded.get(int(p)) or gpu_release_check.identities.get(int(p)) for p in confirm]
        if any(i is None for i in idents):
            raise Refused("a process to confirm is gone already: nothing to confirm")
        core.write_private(os.path.join(ctl_dir(rid), f"reconcile-{time.time():.3f}.json"), dict(identities=idents))
    return dict(id=rid, state=s.get("state"), candidates=waiting, other=other,
                confirmed=sorted(confirmed | {int(x) for x in confirm or []}), error=err)


def cmd_adopt_all():
    """Start a supervisor for every nonterminal run of this host whose supervisor lock is free."""
    from . import auto_upgrade, sampler_rollout

    sampler_rollout.resume()
    if auto_upgrade.read_state().get("pending"):
        recovery = auto_upgrade.lock()
        if not recovery.acquire():
            return []
        try:
            auto_upgrade.settle(lambda build: auto_upgrade.link_to_build(core.BIN(), build), stale_only=True)
            if auto_upgrade.read_state().get("pending"):
                return []
        finally:
            recovery.release()
    return adopt_runs()


def adopt_runs(only=None):
    out = []
    if not user_manager_ok():
        return [dict(error="no user manager: adoption needs one")]
    for name in sorted(os.listdir(runs_dir())):
        if not name.endswith(".json") or name.endswith((".job.json", ".admit.json")):
            continue
        rid = name[:-5]
        if only is not None and rid not in only:
            continue
        s = core.read_private(os.path.join(runs_dir(), name)) or {}
        if s.get("state") not in NONTERMINAL or s.get("host") != core.HOST or s.get("mode") != "systemd":
            continue
        if not lock_free(os.path.join(runs_dir(), f"{rid}.lock")):
            continue
        unit = f"{core.unit_name(rid)}-sup-a{int(time.time())}{secrets.token_hex(2)}.service"
        rc, msg = systemd_run([f"--unit={unit}", "-p", "Type=exec", *passthrough_env(), "--", sys.executable, "-IB",
                               os.path.realpath(core.BIN()) if os.path.exists(core.BIN()) else own_bus(),
                               "supervise", rid, "--adopt"])
        out.append(dict(id=rid, unit=unit, started=rc == 0, detail=msg.strip()[:200]))
    return out


def cmd_runs():
    out = []
    for name in sorted(os.listdir(runs_dir())):
        if not name.endswith(".json") or name.endswith((".job.json", ".admit.json")):
            continue
        s = core.read_private(os.path.join(runs_dir(), name)) or {}
        if "id" not in s:
            continue
        out.append({k: s.get(k) for k in ("id", "run", "state", "class", "booking", "gpus", "started", "until",
                                          "end_reason", "exit_status", "host", "mode", "kind")})
    return out


def cmd_state(rid):
    s = load_state(rid)
    a = admit_read(rid)
    out = {k: v for k, v in s.items() if not k.startswith("_")}
    out["admission"] = a.get("admission")
    out["inflight"] = a.get("inflight")
    out["supervisor_lock_free"] = lock_free(os.path.join(runs_dir(), f"{rid}.lock"))
    if s.get("state") == "stopping":
        release = s.get("release")
        out["release_waiting"] = (release.get("remains") if release else s.get("leader_remains")) or []
    return out
