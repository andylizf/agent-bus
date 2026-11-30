"""Own the sampler changes made by an automatic upgrade trial."""

import os
import secrets
import stat
import sys
import time
from pathlib import Path

from . import core, runner
from .core import Refused


def record_path():
    return Path(core.STATE(), "sampler-trial.json")


def transaction(pending):
    return {key: pending[key] for key in ("build", "previous", "commit", "time")}


def ctl(*args):
    rc, stdout, stderr = runner.sysctl(*args, timeout=8)
    if rc:
        raise Refused(f"sampler service: {stderr.strip() or stdout.strip()}")


def service_state(name):
    rc, out, err = runner.sysctl("show", name, "-pLoadState", "-pUnitFileState", "-pActiveState",
                                 "-pFragmentPath", "-pInvocationID", timeout=4)
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    # systemctl may return nonzero for an absent unit while still reporting its explicit load state.
    if not props.get("LoadState") or (rc and props["LoadState"] != "not-found"):
        raise Refused(f"cannot read sampler service state: {err.strip() or out.strip()}")
    return props


def save(record):
    core.write_private(record_path(), record)


def file_state(path):
    try:
        entry = path.lstat()
        identity = [entry.st_dev, entry.st_ino]
        if not stat.S_ISREG(entry.st_mode):
            return identity, None
        with path.open() as stream:
            opened = os.fstat(stream.fileno())
            return identity, stream.read() if identity == [opened.st_dev, opened.st_ino] else None
    except FileNotFoundError:
        return None, None


def invocation(props):
    value = props.get("InvocationID")
    return value if value and value != "0" * 32 else None


def recovery_unit(record):
    return f"{record['name'].removesuffix('.service')}-trial-{record['token']}.service"


def schedule_recovery(record, bus):
    env = runner.passthrough_env() + [f"--setenv={key}={os.environ[key]}"
                                    for key in ("HOME", "XDG_CONFIG_HOME", "PATH") if key in os.environ]
    rc, out = runner.systemd_run([
        "--collect", f"--unit={recovery_unit(record)}", "-p", "Type=exec",
        "-p", "Restart=on-failure", "-p", "RestartSec=5", *env, "--",
        sys.executable, "-IB", bus, "_sampler-trial-recover", record["token"],
    ], timeout=4)
    if rc:
        raise Refused(f"cannot schedule sampler trial cleanup: {out.strip()}")


def start(pending, bus, unit, content):
    from . import auto_upgrade

    if record_path().exists():
        previous = core.read_private(record_path())
        if (not previous or previous.get("host") != core.HOST
                or previous.get("transaction") == transaction(pending)):
            raise Refused("a sampler trial is still being finalized")
        # The updater settled the earlier attempt before opening this one. Its transient cleanup
        # unit may have been lost on reboot.
        finish(previous, success=confirmed(previous["transaction"], auto_upgrade.read_state()))
    unit = Path(unit)
    name = unit.name
    before = service_state(name)
    existing = Path(before["FragmentPath"]).resolve() if before.get("FragmentPath") else unit
    identity, original = file_state(existing)
    if original is None and (identity is not None or before["LoadState"] != "not-found"):
        raise Refused(f"cannot record the existing sampler unit file: {existing}")
    record = dict(transaction=transaction(pending), host=core.HOST, name=name, file=str(existing),
                  before=before, original=original, identity=identity,
                  token=secrets.token_hex(6))
    save(record)
    # Older upgraders cannot restore this service themselves. The helper starts before any unit mutation
    # and waits on the upgrade lock until rollback has handed the runs to the previous readers.
    try:
        schedule_recovery(record, bus)
    except Refused:
        record_path().unlink(missing_ok=True)
        raise
    if identity is None:
        unit.parent.mkdir(parents=True, exist_ok=True)
        tmp = unit.with_name(unit.name + ".trial-" + record["token"])
        try:
            with tmp.open("x") as stream:
                stream.write(content)
                stat = os.fstat(stream.fileno())
            record.update(identity=[stat.st_dev, stat.st_ino], staged=content)
            save(record)
            os.link(tmp, unit)  # A file installed independently during the trial belongs to its owner.
            record["created"] = True
            save(record)
        finally:
            tmp.unlink(missing_ok=True)
        ctl("daemon-reload")
    current = service_state(name)
    if not matches_file(record) or not matches_fragment(record, current):
        raise Refused("sampler unit changed during the trial")
    if current["LoadState"] == "not-found":
        ctl("link", "--runtime", str(existing))
        record["linked"] = True
        save(record)
    if before.get("ActiveState") == current.get("ActiveState") == "inactive":
        ctl("start", name)
        started = service_state(name)
        if not matches_file(record) or not started.get("FragmentPath") or not matches_fragment(record, started) \
                or not invocation(started):
            raise Refused(f"cannot identify the sampler invocation started by the trial: {started}")
        record["invocation"] = invocation(started)
        save(record)


def matches_file(record):
    identity = record.get("identity")
    return identity is not None and file_state(Path(record["file"])) == (
        identity, record.get("staged", record["original"]))


def matches_fragment(record, props):
    fragment = props.get("FragmentPath")
    # Units linked from outside systemd's search path can report the runtime symlink.
    return not fragment or os.path.realpath(fragment) == os.path.realpath(record["file"])


def inactive_owned_unit(record, props):
    return (not invocation(props) and props.get("ActiveState") == "inactive"
            and matches_fragment(record, props) and matches_file(record))


def rollback_unit(record):
    name = record["name"]
    expected = record.get("invocation")
    current = service_state(name)
    if not matches_fragment(record, current):
        return
    if expected and invocation(current) == expected:
        if not matches_file(record):
            return
        if not runner.stop_invocation(expected):
            raise Refused("could not stop the sampler trial invocation")
        deadline = time.monotonic() + 8
        while invocation(current := service_state(name)) == expected:
            if time.monotonic() >= deadline:
                raise Refused("sampler trial invocation is still stopping")
            time.sleep(0.1)
    # A replacement invocation, including one started by an installer, owns the unit now.
    if not inactive_owned_unit(record, current):
        return
    if record.get("linked") and current["LoadState"] != "not-found":
        ctl("disable", "--runtime", name)
        current = service_state(name)
    # The staged inode proves the link succeeded even if the probe died before it saved 'created'.
    if record.get("staged") is not None and inactive_owned_unit(record, current):
        Path(record["file"]).unlink()
        ctl("daemon-reload")


def finish(record, *, success):
    started = False
    if matches_file(record):
        if success and record.get("staged") is not None:
            ctl("enable", record["file"])
            current = service_state(record["name"])
            if current.get("ActiveState") in ("inactive", "failed") and matches_file(record):
                ctl("start", "--no-block", record["name"])
                started = True
        elif not success and (record.get("staged") is not None or record.get("linked") or record.get("invocation")):
            rollback_unit(record)
    record_path().unlink(missing_ok=True)
    return started


def rollback(pending):
    record = core.read_private(record_path())
    if record and record.get("host") == core.HOST and record.get("transaction") == transaction(pending):
        finish(record, success=False)


def confirmed(trial, state):
    return (runner.installed_build() == trial["build"] and
            any(e.get("build") == trial["build"] and e.get("commit") == trial["commit"]
                and e.get("time", 0) >= trial["time"] for e in state.get("upgrades", [])))


def resume():
    """Recover on ordinary startup without waiting on an upgrader or a supervisor takeover."""
    if not record_path().exists():
        return False
    from . import auto_upgrade

    lock = auto_upgrade.lock()
    if not lock.acquire():
        return False
    try:
        record = core.read_private(record_path())
        if not record or record.get("host") != core.HOST:
            return False
        state = auto_upgrade.read_state()
        pending = state.get("pending")
        trial = record["transaction"]
        if pending and transaction(pending) == trial:
            helper = service_state(recovery_unit(record))
            if helper["LoadState"] == "not-found":
                schedule_recovery(record, runner.own_bus())
            return False
        return finish(record, success=confirmed(trial, state))
    except (OSError, Refused) as error:
        print(f"bus: sampler trial recovery: {error}", file=sys.stderr)
        return False
    finally:
        lock.release()


def recover(token):
    from . import auto_upgrade, cli

    lock = auto_upgrade.lock()
    lock.timeout = auto_upgrade.SERVICE_TIMEOUT_S
    with lock:
        record = core.read_private(record_path())
        if not record or record.get("token") != token or record.get("host") != core.HOST:
            return
        trial = record["transaction"]
        state = auto_upgrade.read_state()
        pending = state.get("pending")
        if pending and transaction(pending) == trial:
            auto_upgrade.settle(cli.flip)
            if not record_path().exists():
                return
            state = auto_upgrade.read_state()
            if state.get("pending"):
                raise Refused("sampler trial is waiting for the previous readers to take over")
        finish(record, success=confirmed(trial, state))
