"""Own the sampler changes made by an automatic upgrade trial."""

import os
import secrets
import stat
import sys
import time
from pathlib import Path

from . import core, runner
from .core import Refused

TRIAL_ENV = "AGENT_BUS_SAMPLER_TRIAL"
FALLBACK_TRIAL_ENV = "AGENT_BUS_SAMPLER_FALLBACK_TRIAL"


def record_path():
    return Path(core.STATE(), "sampler-trial.json")


def fallback_receipt(nonce):
    return Path(core.STATE(), f"sampler-fallback-{nonce}.json")


def fallback_phase(nonce):
    from . import auto_upgrade

    # A fallback install has no timer. Its guard also exits when the installer dies.
    lock = auto_upgrade.lock()
    locked = not lock.acquire()
    if not locked:
        lock.release()
    state = auto_upgrade.read_state()
    if (state.get("manual_trial") or {}).get("commit") == nonce:
        return "confirmed"
    pending = state.get("pending") or {}
    if locked and pending.get("fallback_trial") == nonce and not pending.get("failure"):
        return "pending"
    return "aborted"


def wait_fallback_exit(pending):
    nonce = pending.get("fallback_trial")
    if not nonce:
        return
    receipt = fallback_receipt(nonce)
    deadline = time.monotonic() + 8
    while receipt.exists():
        if core.identity_gone(core.read_private(receipt)):
            receipt.unlink(missing_ok=True)
            break
        if time.monotonic() >= deadline:
            raise Refused("fallback sampler trial is still stopping")
        time.sleep(0.1)


def transaction(pending):
    return {key: pending[key] for key in ("build", "previous", "commit", "time")}


def ctl(*args):
    rc, stdout, stderr = runner.sysctl(*args, timeout=8)
    if rc:
        raise Refused(f"sampler service: {stderr.strip() or stdout.strip()}")


def service_state(name):
    rc, out, err = runner.sysctl("show", name, "-pLoadState", "-pUnitFileState", "-pActiveState",
                                 "-pFragmentPath", "-pInvocationID", "-pMainPID", "-pJob", timeout=4)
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


def marker_content(record):
    return f"[Service]\nEnvironment={TRIAL_ENV}={record['token']}\n"


def add_marker(record):
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{core.UID}")
    marker = runtime / "systemd" / "user" / (record["name"] + ".d") / f"90-trial-{record['token']}.conf"
    marker.parent.mkdir(parents=True, exist_ok=True)
    record["marker"] = str(marker)
    save(record)
    with marker.open("x") as stream:
        stream.write(marker_content(record))
    ctl("daemon-reload")


def remove_marker(record):
    if "marker" not in record:
        return
    marker = Path(record["marker"])
    identity, content = file_state(marker)
    # A crash can leave a partially written marker before the first daemon-reload.
    if identity is not None and content is not None and marker_content(record).startswith(content):
        marker.unlink()
    ctl("daemon-reload")


def marked_invocation(record, props):
    expected = invocation(props)
    pid = int(props.get("MainPID") or 0)
    if not expected or pid <= 0:
        raise Refused("sampler trial activation has not settled")
    try:
        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError as error:
        raise Refused("cannot read the sampler trial process environment") from error
    if f"INVOCATION_ID={expected}".encode() not in env:
        raise Refused("sampler process identity changed during verification")
    return expected if f"{TRIAL_ENV}={record['token']}".encode() in env else None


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


def backup_path(record):
    path = Path(record["file"])
    return path.with_name(f".{path.name}.rollback-{record['token']}")


def stage_unit(record, content):
    unit = Path(record["file"])
    unit.parent.mkdir(parents=True, exist_ok=True)
    tmp = unit.with_name(unit.name + ".trial-" + record["token"])
    try:
        with tmp.open("x") as stream:
            stream.write(content)
            metadata = os.fstat(stream.fileno())
        previous = record.get("previous_identity")
        if previous is not None:
            backup = backup_path(record)
            os.link(unit, backup)
            if file_state(backup) != (previous, record["original"]):
                raise Refused("sampler unit changed before backup")
        record.update(identity=[metadata.st_dev, metadata.st_ino], staged=content)
        save(record)
        if previous is None:
            os.link(tmp, unit)  # A file installed independently during the trial belongs to its owner.
            record["created"] = True
            save(record)
        else:
            if file_state(unit) != (previous, record["original"]):
                raise Refused("sampler unit changed before replacement")
            os.replace(tmp, unit)
    finally:
        tmp.unlink(missing_ok=True)
    ctl("daemon-reload")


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
    if pending.get("manual"):
        record["enable_on_success"] = True
        if identity is not None and original != content:
            record["previous_identity"] = identity
    save(record)
    # Older upgraders cannot restore this service themselves. The helper starts before any unit mutation
    # and waits on the upgrade lock until rollback has handed the runs to the previous readers.
    try:
        recovery = pending.get("recovery")
        schedule_recovery(record, os.path.join(recovery, "bin", "bus") if recovery else bus)
    except Refused:
        record_path().unlink(missing_ok=True)
        raise
    replacing = "previous_identity" in record
    if identity is None or replacing:
        stage_unit(record, content)
    current = service_state(name)
    if not matches_file(record) or not matches_fragment(record, current):
        raise Refused("sampler unit changed during the trial")
    if current["LoadState"] == "not-found":
        ctl("link", "--runtime", str(existing))
        record["linked"] = True
        save(record)
    if (replacing or before.get("ActiveState") == current.get("ActiveState") == "inactive"
            or (pending.get("manual") and stopped(current))):
        add_marker(record)
        ctl("restart" if replacing and not stopped(current) else "start", name)
        started = service_state(name)
        if not matches_file(record) or not started.get("FragmentPath") or not matches_fragment(record, started):
            raise Refused(f"cannot identify the sampler invocation started by the trial: {started}")
        record["invocation"] = marked_invocation(record, started)
        if not record["invocation"]:
            raise Refused("sampler started without its trial marker")
        save(record)
        if not replacing:
            remove_marker(record)


def matches_file(record):
    identity = record.get("identity")
    return identity is not None and file_state(Path(record["file"])) == (
        identity, record.get("staged", record["original"]))


def matches_fragment(record, props):
    fragment = props.get("FragmentPath")
    # Units linked from outside systemd's search path can report the runtime symlink.
    return not fragment or os.path.realpath(fragment) == os.path.realpath(record["file"])


def inactive_owned_unit(record, props):
    return stopped(props) and matches_fragment(record, props) and matches_file(record)


def stopped(props):
    return (props.get("ActiveState") in ("inactive", "failed") and not props.get("Job")
            and props.get("MainPID") in (None, "", "0"))


def stop_trial_invocation(name, expected):
    if not runner.stop_invocation(expected):
        raise Refused("could not stop the sampler trial invocation")
    deadline = time.monotonic() + 8
    while invocation(current := service_state(name)) == expected and not stopped(current):
        if time.monotonic() >= deadline:
            raise Refused("sampler trial invocation is still stopping")
        time.sleep(0.1)
    return current


def discard_backup(record):
    backup = backup_path(record)
    if file_state(backup) == (record["previous_identity"], record["original"]):
        backup.unlink()


def restore_replacement(record):
    name, path = record["name"], Path(record["file"])
    previous = record["previous_identity"], record["original"]
    current = service_state(name)
    if record.get("staged") is not None and matches_file(record):
        if not matches_fragment(record, current) or current.get("Job"):
            raise Refused("sampler unit changed during recovery")
        old_invocation = invocation(record["before"])
        if not stopped(current) and (not old_invocation or invocation(current) != old_invocation):
            expected = invocation(current)
            if "marker" not in record or marked_invocation(record, current) != expected:
                raise Refused("cannot identify the replacement sampler invocation")
            current = stop_trial_invocation(name, expected)
            if not stopped(current):
                raise Refused("replacement sampler is still running")
        if record.get("linked") and current["LoadState"] != "not-found":
            ctl("disable", "--runtime", name)
        backup = backup_path(record)
        if file_state(backup) != previous or not matches_file(record):
            raise Refused("sampler unit or its backup changed during recovery")
        os.replace(backup, path)
    elif file_state(path) != previous:
        raise Refused("cannot restore the original sampler unit")
    discard_backup(record)
    ctl("daemon-reload")
    remove_marker(record)
    if record["before"].get("ActiveState") == "active" and stopped(service_state(name)):
        ctl("start", name)


def rollback_unit(record):
    name = record["name"]
    expected = record.get("invocation")
    current = service_state(name)
    if not matches_fragment(record, current):
        return
    if current.get("Job") and not expected:
        raise Refused("sampler trial activation is still queued")
    if not expected and not stopped(current):
        if "marker" not in record:
            raise Refused("active sampler has no recorded trial identity")
        expected = marked_invocation(record, current)
        if expected:
            record["invocation"] = expected
            save(record)
    if expected and invocation(current) == expected:
        if not matches_file(record):
            return
        current = stop_trial_invocation(name, expected)
    if not stopped(current) and (current.get("Job") or not invocation(current)):
        raise Refused("sampler trial stop has not settled")
    # A replacement invocation, including one started by an installer, owns the unit now.
    if not inactive_owned_unit(record, current):
        return
    if record.get("linked") and current["LoadState"] != "not-found":
        ctl("disable", "--runtime", name)
        current = service_state(name)
        if not stopped(current) and (current.get("Job") or not invocation(current)):
            raise Refused("sampler trial stop has not settled")
        if current.get("UnitFileState") == "linked-runtime" and inactive_owned_unit(record, current):
            raise Refused("sampler trial runtime link is still present")
    # The staged inode proves the link succeeded even if the probe died before it saved 'created'.
    if record.get("staged") is not None and inactive_owned_unit(record, current):
        Path(record["file"]).unlink()


def finish(record, *, success):
    started = False
    replacing = "previous_identity" in record
    if replacing and not success:
        restore_replacement(record)
    elif matches_file(record):
        if not success:
            if any(record.get(key) for key in ("staged", "linked", "invocation", "marker")):
                rollback_unit(record)
        elif record.get("staged") is not None or record.get("enable_on_success"):
            ctl("enable", record["file"])
            current = service_state(record["name"])
            if current.get("ActiveState") in ("inactive", "failed") and matches_file(record):
                ctl("start", "--no-block", record["name"])
                started = True
            if replacing:
                discard_backup(record)
    # Reload even if a prior cleanup unlinked the file before being interrupted.
    if not success and record.get("staged") is not None and not Path(record["file"]).exists():
        ctl("daemon-reload")
    if not replacing or success:
        remove_marker(record)
    record_path().unlink(missing_ok=True)
    return started


def rollback(pending):
    record = core.read_private(record_path())
    if record and record.get("host") == core.HOST and record.get("transaction") == transaction(pending):
        finish(record, success=False)


def complete(pending):
    record = core.read_private(record_path())
    if record and record.get("host") == core.HOST and record.get("transaction") == transaction(pending):
        finish(record, success=True)


def confirmed(trial, state):
    return (runner.installed_build() == trial["build"] and
            (state.get("manual_trial") == trial or
             any(e.get("build") == trial["build"] and e.get("commit") == trial["commit"]
                 and e.get("time", 0) >= trial["time"] for e in state.get("upgrades", []))))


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
                recovery = pending.get("recovery")
                schedule_recovery(record, os.path.join(recovery, "bin", "bus") if recovery else runner.own_bus())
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
