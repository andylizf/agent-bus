#!/usr/bin/env python3
"""Run the old release's upgrade transaction with private Della state and real systemd."""

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from sampler_upgrade_gate import command, set_driver, wait_for
from sampler_gate_cleanup import cleanup

ROOT = Path(__file__).resolve().parents[1]


def matrix(repo, candidate, candidate_tag):
    """Export the actual release trees without changing refs or using an installed checkout."""
    tags = command("git", "-C", str(repo), "tag", "--list", "--sort=version:refname").splitlines()
    releases = [tag for tag in tags if re.fullmatch(r"v\d+\.\d+\.\d+", tag)
                and tuple(map(int, tag[1:].split("."))) >= (2, 0, 10)]
    if not releases or "v2.0.14" not in releases:
        raise RuntimeError("the release repository needs fetched tags starting at v2.0.10")
    with tempfile.TemporaryDirectory(prefix="agent-bus-release-trees-") as tmp:
        root = Path(tmp)
        for tag in releases:
            source = root / tag
            source.mkdir()
            archive = subprocess.run(["git", "-C", str(repo), "archive", tag], check=True, capture_output=True).stdout
            subprocess.run(["tar", "-xf", "-", "-C", str(source)], input=archive, check=True)
        for tag in releases:
            args = [sys.executable, __file__, str(root / tag), tag, "--candidate", str(candidate),
                    "--candidate-tag", candidate_tag]
            if not (root / tag / "lib" / "agentbus" / "sampler.py").exists():
                args += ["--legacy-sampler", str(root / "v2.0.14")]
            subprocess.run(args, check=True, timeout=240)
        if "v2.0.15" in releases:
            subprocess.run([sys.executable, __file__, str(root / "v2.0.15"), "v2.0.15",
                            "--legacy-sampler", str(root / "v2.0.14"), "--candidate", str(candidate),
                            "--candidate-tag", candidate_tag], check=True, timeout=240)
        for tag in ("v2.0.14", "v2.0.15"):
            if tag in releases:
                subprocess.run([sys.executable, __file__, str(root / tag), tag, "--rollback",
                                "--candidate", str(candidate), "--candidate-tag", candidate_tag],
                               check=True, timeout=240)


def transaction(previous, candidate, tag, candidate_tag, fail_after_switch):
    sys.path.insert(0, str(previous / "lib"))
    from agentbus import auto_upgrade, cli, core, runner

    old = runner.build_root(core.BIN())
    build = cli.copy_build(str(candidate))
    commit = "a" * 40
    core.write_private(Path(build, runner.BUILD_RELEASE), dict(tag=candidate_tag, base=candidate_tag, commit=commit))
    plan = dict(previous=old, build=Path(build).name, commit=commit, **{"from": tag, "to": candidate_tag})

    def flip(target):
        cli.flip(target)
        if fail_after_switch and target == build:
            spec = Path(os.environ["AGENT_BUS_TEST_GPUS"])
            set_driver(spec, [])
            snapshot = Path(os.environ["AGENT_BUS_SAMPLE_DIR"], "gpus.json")
            wait_for(lambda: (core.read_private(snapshot) or {}).get("failed"), "failed candidate snapshot")

    # Inject the staged build only. The installed release owns the journal, probes, switch and takeover.
    with patch.object(auto_upgrade, "update", return_value=(build, plan)):
        result, rc = auto_upgrade.check(flip)
    print(json.dumps(dict(result=result, rc=rc, build=build)), flush=True)


def gate(previous, tag, candidate, candidate_tag, *, legacy_sampler=None, expect_stale=False, rollback=False):
    sys.path.insert(0, str(ROOT / "lib"))
    from agentbus import core, runner, sampler, sampler_rollout

    with tempfile.TemporaryDirectory(prefix="agent-bus-cross-version-") as tmp:
        root = Path(tmp)
        prefix = "absgate" + secrets.token_hex(6)
        name = f"{prefix}-sampler.service"
        home, driver, spec = root / "home", root / "nvidia-smi", root / "gpus.json"
        home.mkdir(mode=0o700)
        shutil.copyfile(ROOT / "tests" / "v2" / "fake_nvidia_smi.py", driver)
        driver.chmod(0o700)
        cards = [dict(index=0, uuid="GPU-0")]
        set_driver(spec, cards)
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BUS_")}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
                   AGENT_BUS_CONFIG=str(root / "config"), AGENT_BUS_STATE=str(root / "state"),
                   AGENT_BUS_BIN=str(root / "bin" / "bus"), AGENT_BUS_BUILDS=str(root / "builds"),
                   AGENT_BUS_SAMPLE_DIR=str(root / "sample"), AGENT_BUS_UNIT_PREFIX=prefix,
                   AGENT_BUS_NVIDIA_SMI=str(driver), AGENT_BUS_TEST_GPUS=str(spec),
                   AGENT_BUS_SAMPLE_S="0.5", AGENT_BUS_PASS_S="0.5")
        board = root / "board"
        bus = (sys.executable, "-IB", env["AGENT_BUS_BIN"])
        transaction_args = (sys.executable, __file__, str(previous), tag, "--candidate", str(candidate),
                            "--candidate-tag", candidate_tag, "--transaction")
        if rollback:
            transaction_args += ("--rollback",)
        with patch.dict(os.environ, env, clear=True):
            try:
                command("bash", str(previous / "setup-board.sh"), str(board), core.HOST, "--gpus", "1",
                        "--blocks", "3", env=env)
                command(sys.executable, "-IB", str(previous / "bin" / "bus"), "_install",
                        "--src", str(previous), "--board", str(board), env=env)
                installed = runner.build_root(core.BIN())
                if legacy_sampler is None:
                    writer_cli = bus
                else:
                    writer_cli = (sys.executable, "-IB", str(legacy_sampler / "bin" / "bus"))
                command(*writer_cli, "sampler", "--install-service", env=env)
                old_pid = runner.unit_props(name, "MainPID")["MainPID"]
                old_writer = sampler.process_build(int(old_pid))
                assert old_writer and (legacy_sampler is not None or old_writer == installed), old_writer
                original_unit = Path(runner.unit_props(name, "FragmentPath")["FragmentPath"])
                original_content = original_unit.read_bytes()
                done = root / "finish"
                info = json.loads(command(*bus, "run", "--gpus", "0", "--detach", "--",
                                          f"while test ! -e {done}; do sleep 0.2; done", env=env))
                rid = info["id"]
                fields = ("InvocationID", "MainPID")
                before = runner.unit_props(info["main_unit"], *fields)
                assert int(before["MainPID"]) > 0 and before["InvocationID"], before

                result = json.loads(command(*transaction_args, env=env, timeout=180))
                if rollback:
                    assert result["rc"] == 1 and "GPU sampler sweep failed" in result["result"], result
                    assert runner.build_root(core.BIN()) == installed, result
                    wait_for(lambda: not sampler_rollout.active_record_path().exists(), "sampler rollback")
                    assert original_unit.read_bytes() == original_content
                    set_driver(spec, cards)
                else:
                    assert result["rc"] == 0 and runner.build_root(core.BIN()) == result["build"], result
                assert runner.unit_props(info["main_unit"], *fields) == before
                pid = int(runner.unit_props(name, "MainPID")["MainPID"])
                writer = sampler.process_build(pid)
                assert writer == (old_writer if expect_stale or rollback else result["build"]), (writer, result)
                assert (pid == int(old_pid)) == expect_stale, (pid, old_pid)
                if not (expect_stale or rollback):
                    unit = Path(runner.unit_props(name, "FragmentPath")["FragmentPath"])
                    assert result["build"] in unit.read_text()
                    wait_for(lambda: not sampler_rollout.active_record_path().exists(), "sampler trial cleanup")

                if expect_stale:
                    # Show the observable hold with a failing old writer, then restore that same writer's input.
                    set_driver(spec, [])
                    wait_for(lambda: (sampler.read() or {}).get("failed"), "failed old-writer sample")
                done.touch()
                held = None
                if expect_stale:
                    def stopping():
                        state = runner.load_state(rid)
                        return state if state.get("state") == "stopping" and state.get("gpu_view") == "unknown" else None

                    held = wait_for(stopping, "stopping run with unknown GPU state").get("leader_remains")
                    set_driver(spec, cards)
                ended = wait_for(lambda: runner.load_state(rid)["state"] == "ended", "normal exit and reclamation",
                                 timeout=35)
                assert ended and runner.load_state(rid)["exit_status"] == 0
                assert not list((board / "agents").glob("*.json"))
                assert list((board / "archive").glob(f"{rid}-*.json"))
                print(json.dumps(dict(upgrade=result["result"], live_invocation_preserved=True,
                                      source_sampler=(legacy_sampler.name if legacy_sampler else tag),
                                      sampler_build=Path(writer).name, stale_writer=expect_stale,
                                      rollback=rollback, hold=held, exit_status=0, released=True,
                                      stopping_entries=0)), flush=True)
            finally:
                cleanup(runner.sysctl, prefix, name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", nargs="?", type=Path, help="export of an exact release tag")
    parser.add_argument("tag", nargs="?")
    parser.add_argument("--release-repo", type=Path, help="run the full matrix from this repository's local tags")
    parser.add_argument("--candidate", type=Path, default=ROOT)
    parser.add_argument("--candidate-tag", default="v2.0.99", help="label for the staged candidate")
    parser.add_argument("--legacy-sampler", type=Path, help="v2.0.14 source for releases predating the sampler")
    parser.add_argument("--expect-stale", action="store_true", help="measure the behavior of an unfixed candidate")
    parser.add_argument("--rollback", action="store_true", help="make the candidate sampler fail after the switch")
    parser.add_argument("--transaction", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.release_repo:
        matrix(args.release_repo.resolve(), args.candidate.resolve(), args.candidate_tag)
        sys.exit(0)
    if not (args.previous and args.tag):
        parser.error("an exported release and its tag, or --release-repo, are required")
    if args.transaction:
        transaction(args.previous.resolve(), args.candidate.resolve(), args.tag, args.candidate_tag, args.rollback)
    else:
        gate(args.previous.resolve(), args.tag, args.candidate.resolve(), args.candidate_tag,
             legacy_sampler=args.legacy_sampler and args.legacy_sampler.resolve(), expect_stale=args.expect_stale,
             rollback=args.rollback)
