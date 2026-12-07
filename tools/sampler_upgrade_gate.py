#!/usr/bin/env python3
"""Exercise the v2.0.13 auto-upgrade transaction and sampler service on a private board."""

import argparse
import errno
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from sampler_gate_cleanup import cleanup


def command(*args, env=None, timeout=90):
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(result.stderr or result.stdout)
    return result.stdout


def wait_for(probe, description, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(0.2)
    raise RuntimeError(f"timed out waiting for {description}")


def set_driver(path, gpus):
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps({"gpus": gpus}))
    tmp.replace(path)


def crash_probe(build, runs):
    sys.path.insert(0, str(build / "lib"))
    from agentbus import cli, sampler_rollout

    real_save = sampler_rollout.save

    def save(record):
        if record.get("invocation"):
            os._exit(71)
        real_save(record)

    with patch.object(sampler_rollout, "save", side_effect=save):
        cli.main(["_upgrade-probe", *runs])


def crash_install(board, *, before_flip=False, fault=None):
    sys.path.insert(0, str(ROOT / "lib"))
    from agentbus import auto_upgrade, cli, core, runner, sampler_rollout

    def interrupt(*args):
        record = core.read_private(sampler_rollout.active_record_path())
        rc, out, err = runner.sysctl("stop", sampler_rollout.recovery_unit(record))
        assert rc == 0, out + err
        os._exit(71)

    def check_finalization():
        pending = auto_upgrade.read_state()["pending"]
        assert runner.installed_build() == pending["build"]
        for rid in pending["runs"]:
            assert runner.load_state(rid)["supervisor"]["code"] == pending["build"]
        return core.read_private(sampler_rollout.active_record_path())

    install = ["_install", "--src", str(ROOT), "--board", board, "--prepare-sampler"]
    if fault == "write":
        replace = os.replace
        unit = Path(cli.sampler_service_unit(runner.own_bus())[0])

        def fail_unit_write(src, dest):
            if Path(dest) == unit and Path(src).name.startswith(f".{unit.name}.trial-"):
                check_finalization()
                raise OSError(errno.EROFS, "injected permanent sampler unit write failure")
            return replace(src, dest)

        with patch.object(os, "replace", side_effect=fail_unit_write):
            return cli.main(install)
    if fault in ("verify", "verify-reused"):
        finalize = sampler_rollout.finalize

        def fail_after_write(pending):
            finalize(pending)
            record = check_finalization()
            if fault == "verify-reused":
                assert record["reused"] and sampler_rollout.matches_file(record) and "marker" not in record
            else:
                assert sampler_rollout.matches_replacement(record)
                assert sampler_rollout.backup_path(record).is_file() and not Path(record["marker"]).exists()
            raise core.Refused("injected permanent sampler unit verification failure")

        with patch.object(sampler_rollout, "finalize", side_effect=fail_after_write):
            return cli.main(install)
    owner, method = (cli, "flip") if before_flip else (auto_upgrade, "confirm_manual")
    with patch.object(owner, method, side_effect=interrupt):
        return cli.main(install)


def transaction(previous, *, fail, interrupt_cleanup):
    sys.path.insert(0, str(previous / "lib"))
    from agentbus import auto_upgrade, cli, core, runner

    old = runner.build_root(core.BIN())
    assert not Path(old, "lib", "agentbus", "sampler.py").exists(), old
    candidate = cli.copy_build(str(ROOT))
    tag = "v2.0.99"
    commit = ("b" if fail else "c") * 40
    core.write_private(Path(candidate, runner.BUILD_RELEASE), dict(tag=tag, base=tag, commit=commit))
    plan = dict(previous=old, build=Path(candidate).name, commit=commit, **{"from": "v2.0.13", "to": tag})
    selected = False

    def flip(build):
        nonlocal selected
        cli.flip(build)
        if build == candidate:
            selected = True
        if fail == "after" and build == candidate:
            set_driver(Path(os.environ["AGENT_BUS_TEST_GPUS"]), [])
            snapshot = Path(os.environ["AGENT_BUS_SAMPLE_DIR"], "gpus.json")
            wait_for(lambda: (core.read_private(snapshot) or {}).get("failed"), "failed sample after the switch")

    real_probe = auto_upgrade.probe

    def probe(build, runs):
        if fail == "activation":
            result = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(previous),
                                     "--crash-probe", build, *runs], timeout=30)
            assert result.returncode == 71, result
            trial = core.read_private(Path(core.STATE(), "sampler-trial.json"))
            assert trial and trial.get("marker") and not trial.get("invocation"), trial
            snapshot = Path(os.environ["AGENT_BUS_SAMPLE_DIR"], "gpus.json")
            pid = int(runner.unit_props(trial["name"], "MainPID")["MainPID"])
            wait_for(lambda: (core.read_private(snapshot) or {}).get("pid") == pid, "interrupted trial writer")
            raise core.Refused("probe exited after sampler activation")
        version = real_probe(build, runs)
        if interrupt_cleanup and selected:
            trial = core.read_private(Path(core.STATE(), "sampler-trial.json"))
            name = trial["name"].removesuffix(".service") + f"-trial-{trial['token']}.service"
            rc, out, err = runner.sysctl("stop", name)
            assert rc == 0, out + err
        return version

    # The candidate is staged locally. Both probes, the symlink switches and live-run checks run in v2.0.13.
    with patch.object(auto_upgrade, "update", return_value=(candidate, plan)), \
         patch.object(auto_upgrade, "probe", side_effect=probe), \
         patch.object(auto_upgrade, "TAKEOVER_S", 20):
        result, rc = auto_upgrade.check(flip)
    print(json.dumps(dict(result=result, rc=rc, candidate_selected=selected)))


def gate(previous, manual=None):
    sys.path.insert(0, str(ROOT / "lib"))
    from agentbus import cli, core, runner, sampler, sampler_rollout

    with tempfile.TemporaryDirectory(prefix="agent-bus-sampler-upgrade-") as tmp:
        root = Path(tmp)
        prefix = "absgate" + secrets.token_hex(6)
        home = root / "home"
        home.mkdir()
        driver = root / "nvidia-smi"
        shutil.copyfile(ROOT / "tests" / "v2" / "fake_nvidia_smi.py", driver)
        driver.chmod(0o700)
        spec = root / "spec.json"
        gpus = [{"index": i, "uuid": f"GPU-{i}"} for i in range(2)]
        set_driver(spec, gpus)
        xdg = home / ".config"
        unit_file = xdg / "systemd" / "user" / f"{prefix}-sampler.service"
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BUS_")}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(xdg),
                   AGENT_BUS_CONFIG=str(root / "config"), AGENT_BUS_STATE=str(root / "state"),
                   AGENT_BUS_BIN=str(root / "bin" / "bus"), AGENT_BUS_BUILDS=str(root / "builds"),
                   AGENT_BUS_SAMPLE_DIR=str(root / "sample"), AGENT_BUS_UNIT_PREFIX=prefix,
                   AGENT_BUS_NVIDIA_SMI=str(driver), AGENT_BUS_TEST_GPUS=str(spec),
                   AGENT_BUS_SAMPLE_S="0.5", AGENT_BUS_PASS_S="0.5")
        bus = (sys.executable, "-IB", env["AGENT_BUS_BIN"])
        with patch.dict(os.environ, env, clear=True):
            try:
                board = str(root / "board")
                command("bash", str(ROOT / "setup-board.sh"), board, core.HOST, "--gpus", "2", "--blocks", "3", env=env)
                command(sys.executable, "-IB", str(previous / "bin" / "bus"), "_install", "--src", str(previous),
                        "--board", board, env=env)
                old = runner.installed_build()
                assert sampler.read() is None
                info = json.loads(command(*bus, "run", "--gpus", "0", "--detach", "--", "exec sleep 180", env=env))
                rid = info["id"]
                fields = ("InvocationID", "MainPID")
                before = runner.unit_props(info["main_unit"], *fields)
                assert int(before["MainPID"]) > 0 and before["InvocationID"]

                args = (sys.executable, str(Path(__file__).resolve()), str(previous), "--transaction")
                unit = cli.sampler_service_name()

                def enabled():
                    state = runner.unit_props(unit, "UnitFileState").get("UnitFileState")
                    wants = runner.unit_props("default.target", "Wants").get("Wants", "")
                    return state == "enabled" and unit in wants.split()

                def fail_trial(when):
                    set_driver(spec, [] if when == "before" else gpus)
                    result = json.loads(command(*args, "--fail", when, env=env))
                    reason = "probe exited after sampler activation" if when == "activation" else "GPU sampler did not publish"
                    assert result["rc"] == 1 and reason in result["result"], result
                    assert result["candidate_selected"] == (when == "after"), result
                    assert runner.installed_build() == old
                    assert runner.unit_props(info["main_unit"], *fields) == before
                    wait_for(lambda: not sampler_rollout.active_record_path().exists(), "sampler trial cleanup")
                    return result["result"]

                def stopped_writer(*, failed=True):
                    props = runner.unit_props(unit, "ActiveState", "MainPID")
                    assert props.get("ActiveState") == "inactive" and props.get("MainPID") == "0", props
                    assert not enabled()
                    last = sampler.read(float("inf"))
                    assert last and bool(last.get("failed")) == failed and last["start_ticks"] is not None, last
                    ident = dict(pid=last["pid"], ticks=last["start_ticks"], boot_id=last["boot_id"])
                    assert core.identity_state(ident) == "gone", ident
                    fd = sampler._lock()
                    assert fd is not None, "trial writer still holds the sampler lock"
                    os.close(fd)

                if manual == "reinstall":
                    from agentbus import auto_upgrade

                    old_build = runner.build_root(core.BIN())
                    original_pin = core.load_conf()
                    command(*bus, "sampler", "--install-service", env=env)
                    original_unit = unit_file.read_bytes()
                    original_inode = unit_file.stat().st_ino
                    entry = auto_upgrade.service_entry()
                    shutil.copyfile(previous / "bin" / "service-entry.py", entry)
                    alternate = str(root / "alternate-board")
                    command("bash", str(ROOT / "setup-board.sh"), alternate, core.HOST, "--gpus", "2", "--blocks", "3",
                            env=env)
                    interrupted = subprocess.run((*args, "--crash-install", alternate, "--before-flip"), env=env,
                                                 capture_output=True, text=True, timeout=90)
                    assert interrupted.returncode == 71, interrupted
                    trial_path = sampler_rollout.record_path(manual=True)
                    trial = core.read_private(trial_path)
                    assert trial and Path(trial["marker"]).is_file()
                    assert not sampler_rollout.record_path().exists()
                    assert runner.build_root(core.BIN()) == old_build and core.load_conf() == original_pin
                    assert unit_file.read_bytes() == original_unit and unit_file.stat().st_ino == original_inode
                    candidate_pid = int(runner.unit_props(unit, "MainPID")["MainPID"])
                    assert sampler.process_build(candidate_pid) != old_build
                    # Execute the real installed v2.0.14 CLI, bypassing the shared launcher.
                    assert "takeover was interrupted" in command(sys.executable, "-IB", str(Path(old_build, "bin", "bus")),
                                                                 "_auto-upgrade-recover", env=env)
                    assert not auto_upgrade.read_state().get("pending") and trial_path.exists()
                    assert unit_file.read_bytes() == original_unit and unit_file.stat().st_ino == original_inode
                    command(sys.executable, "-IB", str(ROOT / "bin" / "bus"), "_sampler-trial-recover", trial["token"],
                            env=env)
                    old_pid = int(runner.unit_props(unit, "MainPID")["MainPID"])
                    assert sampler.process_build(old_pid) == old_build and enabled()
                    assert not trial_path.exists() and not Path(trial["marker"]).exists()

                    interrupted = subprocess.run((*args, "--crash-install", alternate), env=env, capture_output=True,
                                                 text=True, timeout=90)
                    assert interrupted.returncode == 71, interrupted
                    assert core.load_conf()["path"] == alternate and runner.installed_build() != old
                    candidate_pid = runner.unit_props(unit, "MainPID")["MainPID"]
                    assert sampler.process_build(int(candidate_pid)) == runner.build_root(core.BIN())
                    assert "takeover was interrupted" in command(sys.executable, "-IB", entry, "_auto-upgrade-recover",
                                                                 env=env)
                    assert runner.build_root(core.BIN()) == old_build and core.load_conf() == original_pin
                    old_pid = runner.unit_props(unit, "MainPID")["MainPID"]
                    assert enabled() and unit_file.read_bytes() == original_unit
                    assert sampler.process_build(int(old_pid)) == old_build
                    assert not trial_path.exists() and not auto_upgrade.read_state().get("pending")

                    for fault in ("write", "verify"):
                        rejected = subprocess.run((*args, "--crash-install", alternate, "--install-fault", fault),
                                                  env=env, capture_output=True, text=True, timeout=90)
                        message = f"injected permanent sampler unit {'write' if fault == 'write' else 'verification'} failure"
                        assert rejected.returncode == 1 and message in rejected.stderr, rejected
                        assert "rollback recovery failed" not in rejected.stderr, rejected
                        assert runner.build_root(core.BIN()) == old_build and core.load_conf() == original_pin
                        assert runner.load_state(rid)["supervisor"]["code"] == old
                        assert runner.unit_props(info["main_unit"], *fields) == before
                        assert enabled() and unit_file.read_bytes() == original_unit
                        assert unit_file.stat().st_ino == original_inode
                        assert sampler.process_build(int(runner.unit_props(unit, "MainPID")["MainPID"])) == old_build
                        assert not trial_path.exists() and not auto_upgrade.read_state().get("pending")
                        assert not auto_upgrade.read_state().get("manual_trial")
                        assert not list(unit_file.parent.glob(f".{unit_file.name}.rollback-*"))
                        assert not runner.unit_props(unit, "DropInPaths")["DropInPaths"]

                    install = ("bash", str(ROOT / "bin" / "install.sh"), "--board", board, "--no-timer",
                               "--no-auto-upgrade")
                    command(*install, env=env)
                    new_build = runner.build_root(core.BIN())
                    assert new_build != old_build and enabled() and str(new_build).encode() in unit_file.read_bytes()
                    rc, out, err = runner.sysctl("restart", unit)
                    assert rc == 0, out + err
                    pid = int(runner.unit_props(unit, "MainPID")["MainPID"])
                    assert sampler.process_build(pid) == new_build
                    snapshot = wait_for(lambda: (s if (s := sampler.read()) and s["pid"] == pid else None),
                                        "new build sample after explicit restart")
                    assert set(sampler.index(snapshot)) == {0, 1}

                    # Keep the writer running with its unit linked for discovery and disabled for startup.
                    command("systemctl", "--user", "disable", unit, env=env)
                    command("systemctl", "--user", "link", "--runtime", str(unit_file), env=env)
                    reused = runner.unit_props(unit, *fields, "ActiveState", "UnitFileState")
                    assert reused["ActiveState"] == "active" and reused["UnitFileState"] == "linked-runtime", reused
                    reused_file = sampler_rollout.file_state(unit_file)
                    rejected = subprocess.run((*args, "--crash-install", board, "--install-fault", "verify-reused"),
                                              env=env, capture_output=True, text=True, timeout=90)
                    assert rejected.returncode == 1 and "injected permanent sampler unit verification failure" in rejected.stderr, rejected
                    assert not auto_upgrade.read_state().get("pending") and not trial_path.exists()
                    assert runner.unit_props(unit, *fields, "ActiveState", "UnitFileState") == reused
                    assert sampler_rollout.file_state(unit_file) == reused_file

                    command("systemctl", "--user", "enable", "--runtime", str(unit_file), env=env)
                    assert runner.unit_props(unit, "UnitFileState")["UnitFileState"] == "enabled-runtime"
                    command(*install, env=env)
                    assert enabled() and runner.unit_props(unit, *fields) == {k: reused[k] for k in fields}

                    assert runner.unit_props(info["main_unit"], *fields) == before
                    release = json.loads(command(*bus, "release", rid, "--wait", "40", "--json", env=env))
                    assert release["released"], release
                    print(json.dumps(dict(path="reinstall", v2014_cli_preserved_unit=True,
                                          interrupted_pin_restored=True, v2014_service_recovered=True,
                                          original_sampler_restored=True, new_sampler_after_restart=True,
                                          finalize_failure_rollbacks=["write", "verify"],
                                          reused_writer_preserved=True, runtime_promoted=True,
                                          gpu_count=2, release=True)), flush=True)
                    return

                if manual:
                    if manual == "upgrade":
                        switch = (sys.executable, "-IB", str(ROOT / "bin" / "bus"), "upgrade",
                                  "--build", str(ROOT), "--json")
                    else:
                        switch = ("bash", str(ROOT / "bin" / "install.sh"), "--board", board, "--no-timer",
                                  "--no-auto-upgrade")
                    set_driver(spec, [])
                    rejected = subprocess.run(switch, env=env, capture_output=True, text=True, timeout=90)
                    assert rejected.returncode and "GPU sampler did not publish" in rejected.stderr, rejected
                    assert runner.installed_build() == old
                    assert runner.unit_props(info["main_unit"], *fields) == before
                    stopped_writer()
                    assert not unit_file.exists() and not sampler_rollout.active_record_path().exists()

                    set_driver(spec, gpus)
                    command(*switch, env=env)
                    installed = runner.installed_build()
                    assert installed != old and enabled()
                    assert runner.load_state(rid)["supervisor"]["code"] == installed
                    assert runner.unit_props(info["main_unit"], *fields) == before
                    snapshot = sampler.read()
                    assert set(sampler.index(snapshot)) == {0, 1}, snapshot
                    assert runner.unit_props(unit, "MainPID")["MainPID"] == str(snapshot["pid"])
                    release = json.loads(command(*bus, "release", rid, "--wait", "40", "--json", env=env))
                    assert release["released"], release
                    print(json.dumps(dict(path=manual, refused_unready=True, sampler_enabled=True,
                                          gpu_count=2, release=True)), flush=True)
                    return

                for when in ("before", "after"):
                    failure = fail_trial(when)
                    stopped_writer()
                    assert runner.unit_props(unit, "LoadState")["LoadState"] == "not-found"
                    assert not unit_file.exists()

                fail_trial("activation")
                stopped_writer(failed=False)
                assert runner.unit_props(unit, "LoadState", "DropInPaths") == {"LoadState": "not-found", "DropInPaths": ""}
                assert not unit_file.exists()

                set_driver(spec, gpus)
                cli.install_sampler_service(str(ROOT / "bin" / "bus"))

                def live_snapshot():
                    snapshot = sampler.read()
                    pid = runner.unit_props(unit, "MainPID").get("MainPID")
                    return snapshot if snapshot and snapshot.get("gpus") and str(snapshot["pid"]) == pid else None

                live = wait_for(live_snapshot, "pre-existing sampler")
                original = unit_file.read_bytes()
                assert enabled()
                fail_trial("after")
                restored = runner.unit_props(unit, "ActiveState", "MainPID")
                assert restored["ActiveState"] == "active" and int(restored["MainPID"]) != live["pid"], restored
                assert sampler.process_build(int(restored["MainPID"])) == str(ROOT), restored
                assert enabled() and unit_file.read_bytes() == original

                runner.sysctl("disable", "--now", unit)
                assert not enabled() and unit_file.read_bytes() == original
                fail_trial("after")
                stopped_writer()
                assert unit_file.read_bytes() == original
                unit_file.unlink()
                runner.sysctl("daemon-reload")

                set_driver(spec, gpus)
                upgraded = json.loads(command(*args, "--interrupt-cleanup", env=env))
                assert upgraded == {"rc": 0, "result": "upgraded v2.0.13 to v2.0.99", "candidate_selected": True}, upgraded
                assert runner.installed_build() != old
                assert runner.unit_props(info["main_unit"], *fields) == before
                assert runner.load_state(rid)["state"] == "running"
                assert sampler_rollout.record_path().exists() and not enabled()
                original = sampler.read()
                rc, out, err = runner.sysctl("disable", "--runtime", "--now", unit)
                assert rc == 0, out + err
                assert runner.unit_props(unit, "ActiveState")["ActiveState"] == "inactive"
                command(*bus, "adopt", "--all", env=env)
                wait_for(enabled, "sampler enablement recovered on ordinary startup")
                wait_for(lambda: (sampler.read() or {}).get("pid") not in (None, original["pid"]),
                         "covering sample from the recovered service")
                assert not sampler_rollout.record_path().exists()
                snapshot = sampler.read()
                assert set(sampler.index(snapshot)) == {0, 1}, snapshot
                wait_for(enabled, "sampler enablement after the completed upgrade")
                service = runner.unit_props(unit, "ActiveState", "MainPID", "WatchdogTimestampMonotonic")
                assert service["ActiveState"] == "active" and int(service["MainPID"]) == snapshot["pid"], service
                first_tick = int(service["WatchdogTimestampMonotonic"])
                wait_for(lambda: int(runner.unit_props(unit, "WatchdogTimestampMonotonic")
                                     ["WatchdogTimestampMonotonic"]) > first_tick, "sampler watchdog notification")
                age = sampler.mono() - snapshot["ended_mono"]
                release = json.loads(command(*bus, "release", rid, "--wait", "40", "--json", env=env))
                assert release["released"], release
                print(json.dumps(dict(upgrade=upgraded["result"], rollback=failure, watchdog=True,
                                      absent_cleanup=["before", "after", "activation"], active_preserved=True, disabled_preserved=True,
                                      startup_recovered=True,
                                      age_s=round(age, 3), gpu_count=2, release=release["released"])), flush=True)
            finally:
                cleanup(runner.sysctl, prefix, cli.sampler_service_name())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", type=Path, help="source tree for the v2.0.13 baseline")
    parser.add_argument("--transaction", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--fail", choices=("before", "after", "activation"), help=argparse.SUPPRESS)
    parser.add_argument("--crash-probe", nargs="+", help=argparse.SUPPRESS)
    parser.add_argument("--crash-install", help=argparse.SUPPRESS)
    parser.add_argument("--before-flip", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--install-fault", choices=("write", "verify", "verify-reused"), help=argparse.SUPPRESS)
    parser.add_argument("--interrupt-cleanup", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--manual", choices=("upgrade", "install", "reinstall"), help="exercise a manual installation path")
    args = parser.parse_args()
    if args.crash_probe:
        crash_probe(Path(args.crash_probe[0]), args.crash_probe[1:])
    elif args.crash_install:
        sys.exit(crash_install(args.crash_install, before_flip=args.before_flip, fault=args.install_fault))
    elif args.transaction:
        transaction(args.previous.resolve(), fail=args.fail, interrupt_cleanup=args.interrupt_cleanup)
    else:
        gate(args.previous.resolve(), args.manual)
