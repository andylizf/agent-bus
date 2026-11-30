#!/usr/bin/env python3
"""Exercise the v2.0.13 auto-upgrade transaction and sampler service on a private board."""

import argparse
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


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


def transaction(previous, *, fail):
    sys.path.insert(0, str(previous / "lib"))
    from agentbus import auto_upgrade, cli, core, runner

    old = runner.build_root(core.BIN())
    assert not Path(old, "lib", "agentbus", "sampler.py").exists(), old
    candidate = cli.copy_build(str(ROOT))
    tag = "v2.0.99"
    commit = ("b" if fail else "c") * 40
    core.write_private(Path(candidate, runner.BUILD_RELEASE), dict(tag=tag, base=tag, commit=commit))
    plan = dict(previous=old, build=Path(candidate).name, commit=commit, **{"from": "v2.0.13", "to": tag})

    def flip(build):
        cli.flip(build)
        if fail and build == candidate:
            set_driver(Path(os.environ["AGENT_BUS_TEST_GPUS"]), [])
            snapshot = Path(os.environ["AGENT_BUS_SAMPLE_DIR"], "gpus.json")
            wait_for(lambda: (core.read_private(snapshot) or {}).get("failed"), "failed sample after the switch")

    # The candidate is staged locally. Both probes, the symlink switches and live-run checks run in v2.0.13.
    with patch.object(auto_upgrade, "update", return_value=(candidate, plan)), \
         patch.object(auto_upgrade, "TAKEOVER_S", 20):
        result, rc = auto_upgrade.check(flip)
    print(json.dumps(dict(result=result, rc=rc)))


def gate(previous):
    sys.path.insert(0, str(ROOT / "lib"))
    from agentbus import cli, core, runner, sampler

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
        wrapper = root / "systemctl"
        systemctl = shlex.quote(shutil.which("systemctl"))
        wrapper.write_text("#!/bin/sh\n"
                           f'if [ "$1" = --user ] && [ "$2" = enable ] && [ "$3" = {shlex.quote(str(unit_file))} ]; then\n'
                           f'  exec {systemctl} --user --runtime enable "$3"\nfi\n'
                           f'exec {systemctl} "$@"\n')
        wrapper.chmod(0o700)
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BUS_")}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(xdg), PATH=f"{root}:{env['PATH']}",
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
                failure = json.loads(command(*args, "--fail", env=env))
                assert failure["rc"] == 1 and "GPU sampler did not publish" in failure["result"], failure
                assert runner.installed_build() == old
                assert runner.unit_props(info["main_unit"], *fields) == before

                set_driver(spec, gpus)
                upgraded = json.loads(command(*args, env=env))
                assert upgraded == {"rc": 0, "result": "upgraded v2.0.13 to v2.0.99"}, upgraded
                assert runner.installed_build() != old
                assert runner.unit_props(info["main_unit"], *fields) == before
                assert runner.load_state(rid)["state"] == "running"
                snapshot = sampler.read()
                assert set(sampler.index(snapshot)) == {0, 1}, snapshot
                unit = cli.sampler_service_name()
                service = runner.unit_props(unit, "ActiveState", "MainPID", "WatchdogTimestampMonotonic")
                assert service["ActiveState"] == "active" and int(service["MainPID"]) == snapshot["pid"], service
                first_tick = int(service["WatchdogTimestampMonotonic"])
                wait_for(lambda: int(runner.unit_props(unit, "WatchdogTimestampMonotonic")
                                     ["WatchdogTimestampMonotonic"]) > first_tick, "sampler watchdog notification")
                age = sampler.mono() - snapshot["ended_mono"]
                release = json.loads(command(*bus, "release", rid, "--wait", "40", "--json", env=env))
                assert release["released"], release
                print(json.dumps(dict(upgrade=upgraded["result"], rollback=failure["result"], watchdog=True,
                                      age_s=round(age, 3), gpu_count=2, release=release["released"])), flush=True)
            finally:
                units = runner.sysctl("list-units", "--all", "--plain", "--no-legend", prefix + "*")[1]
                for line in units.splitlines():
                    unit = line.split()[0]
                    if unit.startswith(prefix) and unit.endswith((".scope", ".service", ".slice")):
                        runner.sysctl("stop", unit)
                runner.sysctl("--runtime", "disable", cli.sampler_service_name())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", type=Path, help="source tree for the v2.0.13 baseline")
    parser.add_argument("--transaction", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--fail", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.transaction:
        transaction(args.previous.resolve(), fail=args.fail)
    else:
        gate(args.previous.resolve())
