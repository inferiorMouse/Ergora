"""Execution controls observed on the current host."""

import logging
import os
import re
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from ergora.runtime import landlock
from ergora.runtime.jobs.isolation import probe_blackbox_isolation, supports_blackbox_landlock

_WORKBENCH_TOOLS = (
    "rg", "fd", "ast-grep", "jq", "duckdb", "yq", "difft", "html-to-markdown", "nsys", "ncu",
    "py-spy", "hyperfine", "ruff", "pyright", "pytest", "uv", "uvx", "gitleaks",
)
_NETWORK_FS = {"nfs", "nfs4", "gpfs", "lustre", "ceph", "fuse.juicefs", "cifs", "smb3"}
_LOCAL_FS = {"xfs", "ext4", "tmpfs", "overlay", "btrfs"}


def _mount_types() -> dict[Path, str]:
    if not sys.platform.startswith("linux"):
        return {}
    try:
        lines = Path("/proc/mounts").read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    except OSError:
        return {}
    mounts = {}
    for line in lines:
        fields = line.split()
        if len(fields) < 3 or not fields[1].startswith("/"):
            continue
        # procfs octal-escapes whitespace and backslashes in mount points.
        location = re.sub(r"\\(040|011|012|134)", lambda m: chr(int(m[1], 8)), fields[1])
        mounts[Path(location)] = fields[2]
    return mounts


def _storage_tier(path: Path, mounts: dict[Path, str]) -> dict[str, str]:
    filesystem = "unknown"
    if mounts:
        try:
            target = path.resolve()
            filesystem = next((mounts[p] for p in (target, *target.parents) if p in mounts), "unknown")
        except (OSError, RuntimeError, ValueError):
            pass
    tier = "network" if filesystem in _NETWORK_FS else "local" if filesystem in _LOCAL_FS else "unknown"
    return {"fs_type": filesystem, "tier": tier}


def _scratch_plan(workspace: Path, override: str | None, mounts: dict[Path, str]) -> tuple[Path, str]:
    local = Path("/tmp")
    # A relative TMPDIR is interpreted by the child in its workspace, just like PATH entries.
    scratch = workspace / override if override else local
    if _storage_tier(workspace, mounts)["tier"] != "network":
        return scratch, "inherited"
    if (override and _storage_tier(scratch, mounts)["tier"] != "network"
            and scratch.is_dir() and os.access(scratch, os.W_OK | os.X_OK)):
        return scratch, "inherited"
    if (_storage_tier(local, mounts)["tier"] == "local" and local.is_dir()
            and os.access(local, os.W_OK | os.X_OK)):
        return local, "private"
    return scratch, "unavailable"


@contextmanager
def workspace_scratch(workspace: Path, override: str | None):
    """Own only the private directory created for this invocation. Never modify process-wide TMPDIR."""
    parent, selected = _scratch_plan(workspace, override, _mount_types())
    if selected != "private":
        yield override
        return
    try:
        temporary = TemporaryDirectory(prefix="ergora-writer-", dir=parent)
    except OSError:
        logging.getLogger(__name__).warning("Private local TMPDIR unavailable at launch. Preserving the inherited environment.")
        yield override
        return
    with temporary as path:
        os.chmod(path, 0o700)
        yield path


def _nvidia_profiler_counters() -> str:
    if not sys.platform.startswith("linux"):
        return "unknown"
    try:
        params = Path("/proc/driver/nvidia/params").read_text(encoding="utf-8", errors="replace")
        policy = re.search(r"(?m)^RmProfilingAdminOnly:\s*(\d+)\b", params)
        if not policy:
            return "unknown"
        if policy[1] == "0":
            return "allowed"
        status = Path("/proc/self/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "unknown"
    effective = re.search(r"(?m)^CapEff:\s*([0-9a-fA-F]+)\b", status)
    if not effective:
        return "unknown"
    has_sys_admin = bool(int(effective[1], 16) & (1 << 21))  # CAP_SYS_ADMIN
    return "allowed" if has_sys_admin else "admin-only"


def probe_host_workbench(workspace_path: Path | str, tmp_dir: Path | str | None = None, *,
                         launcher_path: str | None = None) -> dict:
    """Observe the effective PATH, mounts and counter policy at admission without executing tools."""
    workspace = Path(workspace_path)
    mounts = _mount_types()
    scratch, selection = _scratch_plan(workspace, str(tmp_dir) if tmp_dir else None, mounts)
    # Relative PATH entries (including the empty component) are relative to the
    # writer's working directory, which can differ from the driver's cwd.
    search = (launcher_path if launcher_path is not None else os.environ.get("PATH", os.defpath)).split(os.pathsep)
    if any(not os.path.isabs(entry) for entry in search):
        search = [str(workspace.absolute() / entry) for entry in search]
        launcher_path = os.pathsep.join(search)
    tools = {}
    inaccessible = []
    for tool in _WORKBENCH_TOOLS:
        location = shutil.which(tool) if launcher_path is None else shutil.which(tool, path=launcher_path)
        tools[tool] = location is not None
        if not location and any(os.path.isfile(os.path.join(entry, tool)) for entry in search):
            inaccessible.append(tool)

    snapshot = {
        "tools": tools,
        "inaccessible": inaccessible,
        "scratch_selection": selection,
        "workspace": _storage_tier(workspace, mounts),
        "tmp": _storage_tier(scratch, mounts),
        "default_tmp": scratch == Path("/tmp"),
        "grouped_ci": os.path.isfile(workspace / "scripts/ci/qualify.py"),
        "linux_groups": os.path.isfile(workspace / "scripts/ci/linux-groups.json"),
    }
    if tools.get("ncu") is True:
        snapshot["profiler_counters"] = _nvidia_profiler_counters()
    return snapshot


def render_host_workbench_lines(snapshot: dict) -> list[str]:
    """Project only frozen observations, in stable tool order, without host paths or live probes."""
    tools = snapshot["tools"]
    available = " ".join(name for name in _WORKBENCH_TOOLS if tools.get(name) is True) or "none"
    inaccessible = [name for name in _WORKBENCH_TOOLS if name in snapshot["inaccessible"]]
    missing = " ".join(name for name in _WORKBENCH_TOOLS if tools.get(name) is not True and name not in inaccessible)
    path = f"- PATH present (versions, execution, counters unverified): {available}"
    if inaccessible:
        path += ". Inaccessible: " + " ".join(inaccessible)
    if missing:
        path += f". Missing: {missing}"
    syntax = "Use ast-grep outline/run" if tools.get("ast-grep") is True else "ast-grep unavailable"

    def storage(key: str) -> str:
        kind = snapshot[key]["fs_type"]
        return kind if re.fullmatch(r"[a-zA-Z0-9_.-]{1,32}", kind) else "unknown"

    label = "/tmp" if snapshot["default_tmp"] else "scratch"
    mounts = f"- Storage workspace={storage('workspace')} {label}={storage('tmp')}."
    if snapshot["workspace"]["tier"] == "network":
        selection = snapshot.get("scratch_selection")
        if selection == "private":
            mounts += " Network workspace. Private local scratch for TMPDIR and pytest --basetemp."
        elif selection == "inherited" and snapshot["tmp"]["tier"] == "local":
            mounts += " Network workspace. Local TMPDIR preserved for pytest --basetemp."
        else:
            mounts += " Network workspace. Local TMPDIR unavailable. Find private local scratch for pytest --basetemp."
    lines = [path, f"- {syntax}. sg may invoke newgrp.", mounts]
    if snapshot["grouped_ci"]:
        lines.append("- scripts/ci/qualify.py" + (" with linux-groups.json" if snapshot.get("linux_groups") else ""))
    if tools.get("ncu") is True:
        counters = snapshot.get("profiler_counters")
        if counters == "admin-only":
            lines.append("- NVIDIA performance counters: admin-only (ncu cannot collect hardware counters without elevated privilege).")
        elif counters == "allowed":
            lines.append("- NVIDIA performance counters: permitted (isolate high-overhead ncu profiling from timed windows).")
    return lines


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


def acceptance_capability(abi: int, *, read_only: bool, probed_floor: int | None = None) -> dict:
    """A successful installation probe describes availability. Only a launch receipt proves execution."""
    floor = landlock.acceptance_tier(abi) if read_only else 4
    available = abi >= floor and probed_floor in (None, floor)
    verified = available and probed_floor is not None
    return {
        "requested": "landlock ABI >= 1 and read-only seccomp" if read_only else "landlock ABI >= 4 and seccomp",
        "effective": f"landlock_v{floor}_seccomp" if verified else "unverified" if available else "unavailable",
        "observed_abi": abi,
        "min_abi": floor,
        "installation_probed": verified,
        "network": ("landlock_tcp+seccomp" if floor >= 4 else "seccomp") if available else "unavailable",
        **({"network_isolated": True} if verified else {}),
    }


def execution_capability_matrix(*, deadline: float | None = None) -> dict:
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
        # Only the live container probe needs registered settings. Frozen prompt
        # replay can run in a read-only sandbox without a home directory.
        from ergora.execution.sandbox import Sandbox

        container = Sandbox().probe()
    except (OSError, ValueError, RuntimeError):
        container = {"available": False}
    return {
        "task_mcp_filesystem": {"requested": "landlock ABI >= 1", "effective": f"landlock-v{abi}" if abi else "unavailable",
                                "network": "inference allowed", "truncation": bool(probe.handled_access_fs & landlock.FS_TRUNCATE)},
        "codex_task_mcp": {"requested": "read-only", "effective": "advisory", "network": "not confirmed"},
        "blackbox_landlock": {"requested": "landlock ABI >= 3 with truncation",
                              "effective": "supported" if supports_blackbox_landlock(probe) else "unavailable"},
        "local_blackbox": {"requested": "bwrap or landlock", "effective": profile, "bwrap_installed": bwrap,
                           "network_isolated": profile == "bwrap" if profile in ("bwrap", "landlock") else None,
                           "device_control": "verify Job receipt"},
        "strict_acceptance": acceptance_capability(abi, read_only=False),
        "read_only_detached": acceptance_capability(abi, read_only=True),
        "current_container": {"requested": "acknowledged container", "effective": "trusted" if container["available"] else "unavailable",
                              "inter_agent_isolation": False},
        "workspace_shell": {"requested": "trusted user", "effective": "advisory", "network": "advisory",
                            "credential_separation": "not confirmed", "cleanup": "verify process receipt"},
        "resource_limits": {"requested": "memory and PID limits", "effective": "not enforced",
                            "delegated": _cgroup_delegation()},
    }
