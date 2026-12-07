"""Remove units belonging to one private sampler gate."""

import os
import re
from pathlib import Path


def cleanup(sysctl, prefix, sampler_unit=None):
    if not re.fullmatch(r"(?:absgate|abtsampler)[0-9a-f]{12}", prefix):
        raise ValueError(f"unexpected sampler gate prefix {prefix}")

    def request(*args, missing_ok=False):
        rc, out, err = sysctl(*args)
        if rc:
            if missing_ok:
                _, state, _ = sysctl("show", args[-1], "-pLoadState", "--value")
                if state.strip() == "not-found":
                    return out
            raise RuntimeError(f"gate cleanup {args}: {err or out}")
        return out

    def units(*flags):
        rows = request("list-units", *flags, "--plain", "--no-legend", prefix + "*").splitlines()
        return [line.split()[0] for line in rows if line.startswith(prefix)
                and line.split()[1:3] != ["not-found", "inactive"]]

    # Stop children first so the implicit parent slice has an empty cgroup.
    for unit in units("--all"):
        if unit.endswith((".service", ".scope")):
            request("stop", unit, missing_ok=True)
    if sampler_unit is not None:
        if sampler_unit != prefix + "-sampler.service":
            raise ValueError(f"unexpected gate sampler unit {sampler_unit}")
        sysctl("disable", sampler_unit)
        sysctl("--runtime", "disable", sampler_unit)
        _, state, _ = sysctl("is-enabled", sampler_unit)
        if state.strip() in ("enabled", "enabled-runtime", "linked", "linked-runtime"):
            raise RuntimeError(f"gate sampler still enabled or linked: {sampler_unit} ({state.strip()})")
    for unit in units("--failed"):
        request("reset-failed", unit)
    for unit in units("--all"):
        if not unit.endswith(".slice"):
            continue
        group = request("show", unit, "-pControlGroup", "--value").strip()
        if group:
            path = Path("/sys/fs/cgroup") / group.lstrip("/") / "cgroup.events"
            if "populated 0" not in path.read_text().splitlines():
                raise RuntimeError(f"gate slice still populated: {unit}")
        request("stop", unit, missing_ok=True)
    if sampler_unit is not None:
        runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        marker_dir = runtime / "systemd" / "user" / (sampler_unit + ".d")
        for marker in marker_dir.glob("90-trial-*.conf"):
            marker.unlink()
        if marker_dir.exists():
            marker_dir.rmdir()
        request("daemon-reload")
    remaining = units("--all")
    if remaining:
        raise RuntimeError(f"gate units still loaded: {remaining}")
