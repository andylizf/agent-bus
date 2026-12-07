"""Node-local GPU telemetry shared by the supervisors and page readers."""

import fcntl
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

from . import core

MARGIN_MB = 2048
DISPLAY_MAX_AGE_S = 30
WATCHDOG_S = 100  # Allows the maximum 60 s retry delay and a sweep with three 8 s query timeouts.
GPU_QUERY = ("--query-gpu=index,uuid,pci.bus_id,memory.used,memory.total,"
             "utilization.gpu,name,mig.mode.current")
APPS_QUERY = "--query-compute-apps=gpu_uuid,pid,used_gpu_memory"


def mono():
    """Node-wide monotonic time, including across different Python builds."""
    return time.clock_gettime(time.CLOCK_MONOTONIC)


def private_dir(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != core.UID or info.st_mode & 0o077:
        raise OSError(f"sampler directory must be private and owned by this user: {path}")
    return path


def local_dir():
    # SSH readers and services share /run/user even when ssh does not export XDG_RUNTIME_DIR.
    return Path(os.environ.get("AGENT_BUS_SAMPLE_DIR") or f"/tmp/agent-bus-{core.UID}")


def snapshot_dir(*, create=False):
    if os.environ.get("AGENT_BUS_SAMPLE_DIR"):
        return private_dir(local_dir(), create=create)
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{core.UID}")
    if runtime.exists():
        return private_dir(private_dir(runtime) / "agent-bus", create=create)
    return private_dir(local_dir(), create=create)


def read(max_age=DISPLAY_MAX_AGE_S):
    """The newest complete current-boot sample, usable across compatible build switches."""
    try:
        path = snapshot_dir() / "gpus.json"
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != core.UID or info.st_mode & 0o077:
                return None
            sample = json.load(stream)
        if (sample["boot_id"] == core.boot_id() and
                0 <= sample["started_mono"] <= sample["ended_mono"] <= mono() <=
                sample["ended_mono"] + max_age and isinstance(sample["gpus"], list)):
            return sample
    except (OSError, TypeError, ValueError, KeyError):
        pass
    return None


def has_snapshot():
    try:
        return os.path.lexists(snapshot_dir() / "gpus.json")
    except FileNotFoundError:
        return False
    except OSError:
        return True


def read_or_direct(max_age=DISPLAY_MAX_AGE_S):
    """Use direct queries while a new installation is waiting for its first publication."""
    sample = read(max_age)
    if sample is not None or has_snapshot():
        return sample
    try:
        sample = dict(capture(0), direct=True)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return read(max_age) if has_snapshot() else sample


def decision_sample():
    return read_or_direct(core.env_num("AGENT_BUS_DECISION_MAX_AGE_S", 30.0)) or {}


def final_error(state, sample):
    latest = read(core.env_num("AGENT_BUS_DECISION_MAX_AGE_S", 30.0))
    if sample and sample.get("direct") and latest is None and not has_snapshot():
        latest = sample
    if (latest or {}) != sample:
        return "GPU sample changed during verification: waiting"
    return qualifying(state, sample)[1]


def _smi(*args):
    return subprocess.run([core.NVSMI(), *args], capture_output=True, text=True, timeout=8, check=True).stdout


def _csv(query):
    return [[cell.strip() for cell in line.split(",")] for line in
            _smi(query, "--format=csv,noheader,nounits").splitlines()
            if line.strip() and not line.startswith("No running")]


def _number(value):
    return int(value) if value.isdigit() else None


def _bus_id(bus):
    domain, address = bus.split(":", 1)
    return f"{int(domain, 16):08X}:{address.upper()}"


def _minors():
    minors = {}
    for path in Path("/proc/driver/nvidia/gpus").glob("*/information"):
        try:
            for line in path.read_text().splitlines():
                key, _, value = line.partition(":")
                if key.strip() == "Device Minor":
                    minors[_bus_id(path.parent.name)] = _number(value.strip())
                    break
        except (OSError, ValueError):
            continue
    return minors


def capture(seq):
    started = mono()
    boot = core.boot_id()
    gpus, by_bus, indices = {}, {}, set()
    for index, uuid, bus, used, total, util, model, mig in _csv(GPU_QUERY):
        index, bus = int(index), _bus_id(bus)
        if not uuid.startswith("GPU-") or uuid in gpus or index in indices or bus in by_bus:
            raise ValueError("ambiguous GPU listing")
        indices.add(index)
        by_bus[bus] = uuid
        gpus[uuid] = dict(uuid=uuid, index=index, bus=bus, minor=None, mem_used=_number(used),
                         mem_total=_number(total), util=_number(util), model=model, mig=mig)
    if not gpus:
        raise ValueError("empty GPU listing")
    apps = {uuid: {} for uuid in gpus}

    def record(uuid, pid, kind, mem):
        if int(pid) <= 0 or uuid not in apps:
            raise ValueError("process returned for an unlisted GPU or with an invalid PID")
        pid = int(pid)
        ticks = core.proc_ticks(pid)
        uid, error = core.proc_owner(pid)
        exited = error == "gone" and pid_exited(pid)
        if ticks is not None and core.proc_ticks(pid) != ticks:
            exited = pid_exited(pid)
            ticks, uid = None, None
        previous = apps[uuid].get(pid)
        if previous:
            kind = previous["type"] if previous["type"] == kind else "C+G"
            mem = max(previous["mem"] or 0, mem or 0) if None not in (previous["mem"], mem) else None
            if (ticks, uid) != (previous["start_ticks"], previous["uid"]):
                ticks, uid = None, None
                exited = exited and previous.get("exited", False)
        apps[uuid][pid] = dict(pid=pid, start_ticks=ticks, uid=uid if ticks is not None else None,
                               type=kind, mem=mem, exited=exited)

    for uuid, pid, mem in _csv(APPS_QUERY):
        record(uuid, pid, "C", _number(mem))
    report = _smi("-q", "-d", "PIDS")
    covered = {_bus_id(bus) for bus in core.gpu_report_buses(report)}
    for bus, pid, mem in core.graphics_apps(report):
        record(by_bus.get(_bus_id(bus)), pid, "G", mem)
    minors = _minors()
    for uuid, gpu in gpus.items():
        procs = list(apps[uuid].values())
        used = gpu["mem_used"]
        gpu.update(procs=procs, other=[], minor=minors.get(gpu["bus"]),
                   state="ok" if (gpu.pop("mig") == "Disabled" and
                   gpu["bus"] in covered and used is not None) else "unknown",
                   unattributed_mb=max(0, used - sum(p["mem"] or 0 for p in procs)) if used is not None else None)
    return dict(seq=seq, boot_id=boot, started_mono=started, ended_mono=mono(),
                source="nvidia-smi", pid=os.getpid(), start_ticks=core.proc_ticks(os.getpid()),
                gpus=sorted(gpus.values(), key=lambda g: g["index"]))


def _lock():
    path = private_dir(local_dir(), create=True) / "sampler.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise


def installed_build_confirmed():
    from . import auto_upgrade, runner

    build = runner.build_id()
    state = auto_upgrade.read_state()
    return (runner.installed_build() == build and (state.get("pending") or {}).get("build") != build
            and auto_upgrade.build_confirmed(state, build))


def run(lock_fd=None):
    from . import bookings, metrics, sampler_rollout

    if sampler_rollout.resume() and lock_fd is None:
        return
    fd = _lock() if lock_fd is None else lock_fd
    if fd is None:
        return
    notify = os.environ.get("NOTIFY_SOCKET")
    confirmed = False
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(WATCHDOG_S)
    try:
        period = core.env_num("AGENT_BUS_SAMPLE_S", 10.0)
        if not period > 0:
            raise core.Refused("sampler cadence must be positive")
        snapshot_dir(create=True)
        previous = read(float("inf"))
        seq = previous["seq"] if previous else 0
        delay = period
        idle_path = snapshot_dir() / "booking-idle.json"
        idle = core.read_private(idle_path) or {}
        history = metrics.history_dir()
        last_bucket = -1
        last_reservations = None
        while True:
            started = mono()
            try:
                try:
                    sample = capture(seq + 1)
                    delay = period
                except (OSError, subprocess.SubprocessError, ValueError) as e:
                    detail = (getattr(e, "stderr", None) or getattr(e, "stdout", None) or str(e)).strip()
                    print(f"bus sampler: {detail}", file=sys.stderr, flush=True)
                    delay = min(6 * period, delay * 2)
                    sample = dict(seq=seq + 1, boot_id=core.boot_id(), started_mono=started,
                                  ended_mono=mono(), source="nvidia-smi", pid=os.getpid(),
                                  start_ticks=core.proc_ticks(os.getpid()), gpus=[], failed=True)
                core.write_private(str(snapshot_dir(create=True) / "gpus.json"), sample)
                seq += 1
                # The updater needs snapshots before confirmation. A failed trial must leave bookings untouched.
                confirmed = confirmed or installed_build_confirmed()
                conf = core.load_conf() if confirmed else {}
                if conf.get("path"):
                    try:
                        with core.Board.from_conf(conf) as board:
                            if board.ok and not board.pending and board.host == core.HOST:
                                pin = [board.ino, board.fsid]
                                idle = bookings.track_idle(board, sample, idle if idle.get("pin") == pin else {},
                                                           core.now(), min(30, max(2, 3 * period)))
                                idle["pin"] = pin
                                core.write_private(idle_path, idle)
                                stamp = core.now()
                                bucket = stamp // metrics.CADENCE
                                if board.creator == core.UID and bucket > last_bucket:
                                    cards, reservations = metrics.collect_sample(board, sample, stamp)
                                    new_day = last_bucket * metrics.CADENCE // metrics.DAY != stamp // metrics.DAY
                                    changed = new_day or reservations != last_reservations
                                    core.private_dir(history.name)
                                    metrics.append(history, stamp, cards, reservations=reservations if changed else None)
                                    last_bucket, last_reservations = bucket, reservations
                    except (OSError, core.Refused) as e:
                        idle = {}
                        print(f"bus sampler: idle bookings: {e}", file=sys.stderr, flush=True)
                signal.alarm(WATCHDOG_S)
                if notify:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK) as sock:
                        sock.sendto(b"WATCHDOG=1", "\0" + notify[1:] if notify.startswith("@") else notify)
            except OSError as e:
                print(f"bus sampler: {e}", file=sys.stderr, flush=True)
                delay = min(6 * period, delay * 2)
            time.sleep(max(0, started + delay - mono()))
    finally:
        signal.alarm(0)
        os.close(fd)


def start_fallback(bus, *, trial=None, guard_bus=None):
    """Start the same singleton across fallback supervisors. The child inherits the locked descriptor."""
    fd = _lock()
    if fd is None:
        return False
    try:
        log = os.open(private_dir(local_dir()) / "sampler.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND |
                      os.O_NOFOLLOW, 0o600)
        try:
            env = os.environ.copy()
            if trial:
                from .sampler_rollout import FALLBACK_TRIAL_ENV
                env[FALLBACK_TRIAL_ENV] = trial
                env["AGENT_BUS_SAMPLER_TRIAL_BUS"] = bus
            subprocess.Popen([sys.executable, "-IB", guard_bus or bus, "sampler", "--guard-fd", str(fd)],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                             pass_fds=(fd,), env=env)
            return True
        finally:
            os.close(log)
    finally:
        os.close(fd)


def guard(bus, fd):
    """Restart a detached writer after its progress alarm or any other unexpected exit."""
    from . import sampler_rollout as rollout

    def stop(_signum, _frame):
        raise SystemExit
    signal.signal(signal.SIGTERM, stop)
    nonce = os.environ.pop(rollout.FALLBACK_TRIAL_ENV, None)
    bus = os.environ.pop("AGENT_BUS_SAMPLER_TRIAL_BUS", bus)
    receipt = rollout.fallback_receipt(nonce) if nonce else None

    def allowed():
        nonlocal nonce
        if not nonce:
            return True
        phase = rollout.fallback_phase(nonce)
        if phase == "confirmed":
            nonce = None
            receipt.unlink(missing_ok=True)
        return phase != "aborted"

    try:
        if receipt is not None:
            core.write_private(receipt, core.proc_identity(os.getpid()) or {})
        while allowed():
            child = subprocess.Popen([sys.executable, "-IB", bus, "sampler", "--lock-fd", str(fd)], pass_fds=(fd,))
            try:
                deadline = mono() + WATCHDOG_S
                while child.poll() is None:
                    if not allowed():
                        return
                    sample = read(float("inf"))
                    if sample and sample["pid"] == child.pid:
                        deadline = sample["ended_mono"] + WATCHDOG_S
                    if mono() >= deadline:
                        break
                    time.sleep(min(1, WATCHDOG_S / 4))
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
            time.sleep(2)
    finally:
        os.close(fd)
        if receipt is not None:
            receipt.unlink(missing_ok=True)


def process_build(pid):
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if argv[1] == b"-IB" and argv[3] == b"sampler":
            return str(Path(os.fsdecode(argv[2])).resolve().parents[1])
    except (OSError, IndexError):
        pass
    return None


def writer_build(sample):
    from . import runner

    if sample and sample.get("start_ticks") is not None and core.proc_ticks(sample["pid"]) == sample["start_ticks"]:
        build = process_build(sample["pid"])
        if build and core.proc_ticks(sample["pid"]) == sample["start_ticks"]:
            return runner.build_id(build)
    return None


def sample_error(sample, max_age=DISPLAY_MAX_AGE_S):
    if sample:
        if sample.get("failed"):
            return "GPU sampler sweep failed (see sampler service log)"
        return "current GPU sample does not cover the requested GPUs"
    last = read(float("inf"))
    if last:
        age = mono() - last["ended_mono"]
        if age > max_age:
            return f"GPU sampler snapshot is stale (age {age:.1f}s)"
        return "waiting for the next GPU sampler snapshot"
    return "no readable GPU sampler snapshot from this boot"


def index(sample):
    return {gpu["index"]: gpu for gpu in sample["gpus"]} if sample else {}


def stopping_since(entry, mtime):
    since = entry.get("stopping_since")
    return since if core.is_int(since) and since >= entry["started"] else mtime


def stalled_releases(entries, sample, now):
    """Report old holds only when a fresh, complete reading shows every claimed GPU empty."""
    from . import bookings

    cards = index(sample)
    stalled = []
    for entry in entries:
        if entry["state"] != "stopping":
            continue
        age = now - stopping_since(entry, entry["_mtime"])
        if age > 15 * 60 and bookings.idle_cards(entry["gpus"], cards, ()):
            stalled.append(dict(id=entry["id"], user=entry["user"], gpus=entry["gpus"], seconds=int(age)))
    return stalled


def unattributed(gpu):
    return gpu["other"] or (gpu["unattributed_mb"] or 0) > MARGIN_MB


def process_uid(proc):
    """Attribute a sampled PID only while its sampled process identity still exists."""
    pid, ticks, uid = proc["pid"], proc["start_ticks"], proc["uid"]
    if (ticks is not None and uid is not None and core.proc_ticks(pid) == ticks and core.proc_uid(pid) == uid
            and core.proc_ticks(pid) == ticks):
        return uid
    return None


def pid_exited(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


def process_exited(proc, boot):
    if proc.get("exited"):
        return True
    pid, ticks = proc["pid"], proc["start_ticks"]
    return (core.identity_gone(dict(pid=pid, boot_id=boot, ticks=ticks))
            and (core.proc_ticks(pid) is not None or pid_exited(pid)))


def diagnostics(indices, sample):
    """Readable device FDs and MPS servers for a held release. These are private observations."""
    targets = [g for i, g in index(sample).items() if i in indices]
    devices = {f"/dev/nvidia{gpu['minor']}" for gpu in targets if gpu["minor"] is not None}
    buses = {gpu["bus"] for gpu in targets}
    for device in Path("/sys/class/drm").glob("renderD*"):
        try:
            if _bus_id((device / "device").resolve(strict=True).name) in buses:
                devices.add(f"/dev/dri/{device.name}")
        except (OSError, ValueError):
            continue
    fds, mps = {}, []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if Path(os.readlink(proc / "exe")).name == "nvidia-cuda-mps-server":
                mps.append(int(proc.name))
        except OSError:
            pass
        if not devices:
            continue
        for fd in (proc / "fd").glob("*"):
            try:
                device = os.readlink(fd)
            except OSError:
                continue
            if device in devices:
                fds.setdefault(device, set()).add(int(proc.name))
    return dict(device_fds={device: sorted(pids) for device, pids in fds.items()}, mps_servers=sorted(mps))


def begin_check(state):
    state.update(check_started_mono=mono(), check_boot_id=core.boot_id())
    state.pop("check_gpu_uuids", None)


def qualifying(state, sample=None):
    max_age = core.env_num("AGENT_BUS_DECISION_MAX_AGE_S", 30.0)
    sample = read(max_age) if sample is None else sample
    if not sample or sample.get("failed"):
        return {}, sample_error(sample, max_age)
    if sample["boot_id"] != state.get("check_boot_id") or sample["boot_id"] != core.boot_id():
        return {}, "GPU sample is from a different boot"
    if sample["started_mono"] <= state["check_started_mono"]:
        return {}, "waiting for a GPU sample started after the check"
    age = mono() - sample["ended_mono"]
    if not 0 <= age <= max_age:
        return {}, "GPU sample is stale"
    by_index = index(sample)
    missing = [i for i in state["gpus"] if i not in by_index]
    if missing:
        return {}, f"GPUs {core.gpu_text(missing)} not identified in the sample"
    targets = {i: by_index[i] for i in state["gpus"]}
    uuids = {str(i): g["uuid"] for i, g in targets.items()}
    # The first covering post-check snapshot establishes the board's index-to-UUID mapping.
    if state.setdefault("check_gpu_uuids", uuids) != uuids:
        return {}, "GPU UUIDs changed during the check"
    unknown = [i for i, g in targets.items() if g["state"] != "ok"]
    if unknown:
        return {}, f"GPU sample state unknown for GPUs {core.gpu_text(unknown)}"
    return targets, None
