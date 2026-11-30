#!/usr/bin/env python3
"""Check the real driver and systemd sampler against a private board on the GPU host."""

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "lib"))

from agentbus import core, page, runner, sampler
from sampler_gate_cleanup import cleanup


def run(*args, env=None):
    return subprocess.run(args, env=env, check=True, capture_output=True, text=True, timeout=40).stdout


def wait_sample(after):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        sample = sampler.read()
        if sample and sample["started_mono"] > after:
            return sample
        time.sleep(0.2)
    raise RuntimeError("timed out waiting for a real GPU snapshot")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--integration", action="store_true", help="also run private release and handoff fixtures")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="agent-bus-sampler-gate-") as tmp:
        root = Path(tmp)
        for name in ("home", "sample"):
            (root / name).mkdir(mode=0o700)
        unit = f"abtsampler{secrets.token_hex(6)}.service"
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BUS_")}
        env.update(HOME=str(root / "home"), XDG_CONFIG_HOME=str(root / "home" / ".config"),
                   AGENT_BUS_CONFIG=str(root / "config"), AGENT_BUS_STATE=str(root / "state"),
                   AGENT_BUS_BIN=str(root / "bin" / "bus"), AGENT_BUS_BUILDS=str(root / "builds"),
                   AGENT_BUS_SAMPLE_DIR=str(root / "sample"), AGENT_BUS_UNIT_PREFIX=unit.split(".")[0])
        board = str(root / "board")
        run("bash", str(ROOT / "setup-board.sh"), board, core.HOST, "--gpus", "8", "--blocks", "3", env=env)
        bus = (sys.executable, "-IB", str(ROOT / "bin" / "bus"))
        run(*bus, "_install", "--board", board, "--src", str(ROOT), env=env)
        try:
            subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}", "-p", "Type=exec",
                        "-p", f"ConditionHost={os.uname().nodename}", "-p", "RuntimeMaxSec=60",
                        "-p", f"StandardOutput=append:{root / 'sampler.log'}", "-p", "StandardError=inherit",
                        f"--setenv=AGENT_BUS_SAMPLE_DIR={root / 'sample'}", "--", *bus, "sampler"],
                           check=True, timeout=20)
            with patch.dict(os.environ, env, clear=True):
                first = wait_sample(0)
                state = dict(gpus=list(range(8)))
                sampler.begin_check(state)
                assert sampler.qualifying(state, first)[1]
                second = wait_sample(state["check_started_mono"])
                targets, err = sampler.qualifying(state, second)
                assert not err, (err, [(g["index"], g["state"]) for g in second["gpus"]])
                sweeps = second["seq"] - first["seq"]
                assert sweeps > 0, (first["seq"], second["seq"])
                assert second["source"] == "nvidia-smi"
                assert all(g["minor"] is not None for g in targets.values())
                # The intervening sweep may already have started when the check begins.
                interval = (second["started_mono"] - first["started_mono"]) / sweeps
                assert 9.5 <= interval <= 12, (first["seq"], second["seq"], interval)
                path = root / "sample" / "gpus.json"
                assert path.stat().st_mode & 0o777 == 0o600
                with patch.object(sampler, "_smi", side_effect=AssertionError("reader queried the driver")):
                    data = page.collect(core.load_conf(), history=False)
                    feed = page.public_feed(data)
                    assert all(g["available"] for g in feed["gpus"]) and len(feed["gpus"]) == len(targets)
                doctor = json.loads(run(*bus, "doctor", "--json", env=env))
                sampler_check = next(c for c in doctor["checks"] if c["check"] == "GPU sampler")
                assert sampler_check["ok"], sampler_check
                print(json.dumps(dict(source=second["source"], gpu_count=len(targets), seq=[first["seq"], second["seq"]],
                                      interval_s=round(interval, 3),
                                      sample_s=round(second["ended_mono"] - second["started_mono"], 3),
                                      doctor=sampler_check["detail"])), flush=True)
        except Exception:
            print(run("systemctl", "--user", "show", unit, "-p", "ActiveState", "-p", "Result",
                      "-p", "ExecMainStatus", "-p", "ConditionResult"), end="", flush=True)
            log = root / "sampler.log"
            if log.exists():
                print(log.read_text(), end="", flush=True)
            raise
        finally:
            cleanup(runner.sysctl, unit.removesuffix(".service"))
        if args.integration:
            env.update(AGENT_BUS_TEST_ROOT=str(root / "fixtures"), AGENT_BUS_TEST_REQUIRE_SYSTEMD="1")
            for selector in ("test_sampler.", "test_sampler_rollout.", "test_graphics_apps.", "test_rework3.HandoffRecovery.",
                             "test_rework3.PartialHold.", "test_rework6.FailedScanPublishesAllGpus.",
                             "test_rework6.IdentitiesEndToEnd.", "test_runs.Fallback.",
                             "test_core.Setup.test_install_preflight_failure_keeps_previous_build",
                             "test_rework7.EscapeIdentity.", "test_rework7.PartialReleaseRecomputed.",
                             "test_leader_exit.LeaderExit.test_unresolved_process_clears",
                             "test_rework2.ConservativeRelease.test_process_of_another_live_run",
                             "test_runs.Runs.test_job_process_on_gpu_delays_release"):
                subprocess.run([sys.executable, str(ROOT / "tests" / "run_tests.py"), "-j", "3", "-k", selector],
                               env=env, check=True, timeout=180)


if __name__ == "__main__":
    main()
