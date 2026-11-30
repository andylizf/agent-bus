"""Own the sampler changes made by an automatic upgrade trial."""

import os
import secrets
import sys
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
                                 "-pFragmentPath", timeout=4)
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    # systemctl may return nonzero for an absent unit while still reporting its explicit load state.
    if not props.get("LoadState") or (rc and props["LoadState"] != "not-found"):
        raise Refused(f"cannot read sampler service state: {err.strip() or out.strip()}")
    return props


def save(record):
    core.write_private(record_path(), record)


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
    existing = Path(before["FragmentPath"]) if before.get("FragmentPath") else unit
    try:
        original = existing.read_text()
    except FileNotFoundError:
        if before["LoadState"] != "not-found":
            raise Refused(f"cannot record the existing sampler unit file: {existing}") from None
        original = None
    record = dict(transaction=transaction(pending), host=core.HOST, name=name, file=str(existing),
                  before=before, original=original, created=content if original is None else None,
                  token=secrets.token_hex(6))
    save(record)
    # Older upgraders cannot restore this service themselves. The helper starts before any unit mutation
    # and waits on the upgrade lock until rollback has handed the runs to the previous readers.
    env = runner.passthrough_env() + [f"--setenv={key}={os.environ[key]}"
                                    for key in ("HOME", "XDG_CONFIG_HOME", "PATH") if key in os.environ]
    rc, out = runner.systemd_run([
        "--collect", f"--unit={name.removesuffix('.service')}-trial-{record['token']}",
        "-p", "Type=exec", "-p", "Restart=on-failure", "-p", "RestartSec=5", *env, "--",
        sys.executable, "-IB", bus, "_sampler-trial-recover", record["token"],
    ], timeout=4)
    if rc:
        record_path().unlink(missing_ok=True)
        raise Refused(f"cannot schedule sampler trial cleanup: {out.strip()}")
    if record["created"] is not None:
        unit.parent.mkdir(parents=True, exist_ok=True)
        tmp = unit.with_name(unit.name + ".trial-" + record["token"])
        try:
            tmp.write_text(content)
            os.link(tmp, unit)  # A file installed independently during the trial belongs to its owner.
        finally:
            tmp.unlink(missing_ok=True)
        ctl("daemon-reload")
    current = service_state(name)
    if current["LoadState"] == "not-found":
        record["linked"] = True
        save(record)
        ctl("link", "--runtime", str(existing))
    if before.get("ActiveState") == current.get("ActiveState") == "inactive":
        record["started"] = True
        save(record)
        ctl("start", "--no-block", name)


def finish(record, *, success):
    path = Path(record["file"])
    expected = record["created"] if record["created"] is not None else record["original"]
    try:
        actual = path.read_text()
    except FileNotFoundError:
        actual = None
    if actual == expected and actual is not None:
        name = record["name"]
        if success:
            if record["created"] is not None:
                ctl("enable", str(path))
        else:
            present = service_state(name)["LoadState"] != "not-found" if (
                record.get("started") or record.get("linked")) else False
            if present and record.get("started"):
                ctl("stop", name)
            if present and record.get("linked"):
                ctl("disable", "--runtime", name)
            if record["created"] is not None:
                path.unlink()
                ctl("daemon-reload")
    elif actual is not None:
        print(f"bus: keeping independently changed sampler unit {path}", file=sys.stderr)
    elif record["created"] is not None and not success:
        ctl("daemon-reload")
    record_path().unlink(missing_ok=True)


def rollback(pending):
    record = core.read_private(record_path())
    if record and record.get("host") == core.HOST and record.get("transaction") == transaction(pending):
        finish(record, success=False)


def confirmed(trial, state):
    return (runner.installed_build() == trial["build"] and
            any(e.get("build") == trial["build"] and e.get("commit") == trial["commit"]
                and e.get("time", 0) >= trial["time"] for e in state.get("upgrades", [])))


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
