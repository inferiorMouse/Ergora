"""Qualify filesystem isolation for admission and execution."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ergora.runtime import landlock
from ergora.runtime.jobs.contract import JobPreparationStopped


def _profile_runs(prefix: list[str], cwd: Path, env: Mapping[str, str], deadline: float,
                  probe_argv: Sequence[str] = ("/bin/true",)) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise JobPreparationStopped("Job deadline expired before isolation qualification")
    try:
        return subprocess.run([*prefix, *probe_argv], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=min(5, remaining)).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _gpu_device_paths(uuids: Sequence[str]) -> list[Path] | None:
    """Use driver-reported physical UUID to device-minor mappings without opening a GPU."""
    if not uuids:
        return []
    found = {}
    try:
        for info in Path("/proc/driver/nvidia/gpus").glob("*/information"):
            fields = dict(line.split(":", 1) for line in info.read_text().splitlines() if ":" in line)
            minor = fields.get("Device Minor", "").strip()
            uuid = fields.get("GPU UUID", "").strip()
            if uuid in uuids and re.fullmatch("[0-9]+", minor):
                found[uuid] = Path("/dev", "nvidia" + minor)
        if set(found) == set(uuids):
            nodes = [*found.values(), Path("/dev/nvidiactl")]
            nodes.extend(p for p in (Path("/dev/nvidia-uvm"), Path("/dev/nvidia-uvm-tools")) if p.exists())
            if all(p.is_char_device() for p in nodes):
                return nodes
    except OSError:
        pass
    return None


def supports_blackbox_landlock(probe: landlock.LandlockProbe) -> bool:
    return bool(probe.supported and probe.handled_access_fs & landlock.FS_TRUNCATE and (probe.abi_version or 0) >= 3)


@dataclass(frozen=True)
class IsolationPaths:
    workspace: Path
    readonly: tuple[Path, ...] = ()
    devices: tuple[str, ...] = ()


def probe_blackbox_isolation(requested: str | None, deadline: float) -> dict:
    """Qualify only a disposable CPU profile. The worker repeats this with actual mounts and devices."""
    with tempfile.TemporaryDirectory(prefix="job-probe-") as scratch:
        controls, _ = isolation_command(requested, IsolationPaths(Path(scratch)), {"PATH": os.defpath}, deadline)
        return controls


def isolation_command(requested: str | None, paths: IsolationPaths, env: Mapping[str, str], deadline: float, *,
                      probe_argv: Sequence[str] = ("/bin/true",)) -> tuple[dict, list[str]]:
    cwd, readonly, devices = paths.workspace, paths.readonly, paths.devices
    controls = {"network_isolated": False, "device_control": "CUDA_VISIBLE_DEVICES" if devices else "host"}
    if requested == "isolated_env":
        return {**controls, "effective_isolation": "isolated_env", "confinement_enforced": False}, []
    requested = requested or "auto_bwrap_or_fallback"
    controls["confinement_enforced"] = True
    if requested not in ("auto_bwrap_or_fallback", "landlock") or (nodes := _gpu_device_paths(devices)) is None:
        raise ValueError("Required filesystem confinement could not be enforced")
    if requested == "auto_bwrap_or_fallback" and sys.platform == "linux" and (bwrap := shutil.which("bwrap")):
        dev_args = ["--dev", "/dev", *(arg for node in nodes for arg in ("--dev-bind", str(node), str(node)))]
        prefix = [bwrap, "--die-with-parent", "--unshare-net", "--unshare-pid", "--new-session",
                  "--ro-bind", "/", "/", "--proc", "/proc", *dev_args,
                  "--bind", str(cwd), str(cwd), "--chdir", str(cwd), "--"]
        if _profile_runs(prefix, cwd, env, deadline, probe_argv):
            return {**controls, "effective_isolation": "bwrap", "network_isolated": True}, prefix
    probe = landlock.probe_landlock()
    # Sealed inputs require the kernel to mediate truncation outside the writable workspace.
    if supports_blackbox_landlock(probe):
        policy = landlock.build_policy("landlock-workspace", workspace=cwd, extra_readonly_paths=readonly,
                                       extra_writable_paths=nodes)
        prefix = [sys.executable, "-I", "-B", landlock.__file__, *landlock.wrap_command(["/bin/true"], policy)[3:-1]]
        if _profile_runs(prefix, cwd, env, deadline, probe_argv):
            return {**controls, "effective_isolation": "landlock", "abi_version": probe.abi_version,
                    "handled_access_fs": probe.handled_access_fs}, prefix
    raise ValueError("Required filesystem confinement could not be enforced")
