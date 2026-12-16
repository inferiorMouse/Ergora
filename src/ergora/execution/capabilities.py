"""Execution controls observed on the current host."""

import os
import shutil
import time
from pathlib import Path

from ergora.execution.sandbox import Sandbox
from ergora.runtime import landlock
from ergora.runtime.jobs.isolation import probe_blackbox_isolation, supports_blackbox_landlock


def _cgroup_delegation() -> dict[str, bool]:
    """Read-only cgroup v2 preconditions. No controller is enabled by this check."""
    controllers = ("memory", "pids")
    try:
        current = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::"))
        group = Path("/sys/fs/cgroup") / current.lstrip("/")
        if ".." not in group.parts and os.access(group, os.W_OK | os.X_OK) and os.access(group / "cgroup.procs", os.W_OK):
            enabled = (group / "cgroup.subtree_control").read_text().split()
            return {key: key in enabled for key in controllers}
    except (OSError, StopIteration):
        pass
    return dict.fromkeys(controllers, False)


def execution_capability_matrix(*, deadline: float | None = None, strict_acceptance_enforced: bool = False) -> dict:
    """Distinguish host prerequisites, qualified profiles and controls on a specific execution."""
    probe = landlock.probe_landlock()
    abi = (probe.abi_version or 0) if probe.supported else 0
    bwrap = shutil.which("bwrap") is not None
    profile = "unverified" if bwrap or supports_blackbox_landlock(probe) else "unavailable"
    if deadline is not None and time.monotonic() < deadline:
        try:
            profile = probe_blackbox_isolation(None, deadline)["effective_isolation"]
        except (OSError, ValueError):
            profile = "unavailable"
    try:
        container = Sandbox().probe()
    except (OSError, ValueError, RuntimeError):
        container = {"available": False}
    strict = "unavailable" if abi < 4 else "enforced" if strict_acceptance_enforced else "unverified"
    return {
        "task_mcp_filesystem": {"requested": "landlock ABI >= 1", "effective": f"landlock-v{abi}" if abi else "unavailable",
                                "network": "inference allowed", "truncation": bool(probe.handled_access_fs & landlock.FS_TRUNCATE)},
        "codex_task_mcp": {"requested": "read-only", "effective": "advisory", "network": "not confirmed"},
        "blackbox_landlock": {"requested": "landlock ABI >= 3 with truncation",
                              "effective": "supported" if supports_blackbox_landlock(probe) else "unavailable"},
        "local_blackbox": {"requested": "bwrap or landlock", "effective": profile, "bwrap_installed": bwrap,
                           "network_isolated": profile == "bwrap" if profile in ("bwrap", "landlock") else None,
                           "device_control": "verify Job receipt"},
        "strict_acceptance": {"requested": "landlock ABI >= 4 and seccomp", "effective": strict,
                              "network": strict},
        "current_container": {"requested": "acknowledged container", "effective": "trusted" if container["available"] else "unavailable",
                              "inter_agent_isolation": False},
        "workspace_shell": {"requested": "trusted user", "effective": "advisory", "network": "advisory",
                            "credential_separation": "not confirmed", "cleanup": "verify process receipt"},
        "resource_limits": {"requested": "memory and PID limits", "effective": "not enforced",
                            "delegated": _cgroup_delegation()},
    }
