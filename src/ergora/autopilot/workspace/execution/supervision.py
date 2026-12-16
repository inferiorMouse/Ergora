"""Acceptance process ownership, marker-based termination and recovery records."""

from __future__ import annotations

import os
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.runtime.process import process_identity
from ergora.storage.assets import canonical_json_bytes, is_link, write_atomic_bytes


def _read_proc_file_at(dir_fd: int, name: str, max_bytes: int = 262_144) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(name, flags, dir_fd=dir_fd)
    try:
        chunks: list[bytes] = []
        total = 0
        while total < max_bytes:
            piece = os.read(fd, min(16_384, max_bytes - total))
            if not piece:
                break
            chunks.append(piece)
            total += len(piece)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _parse_proc_stat_starttime(raw_stat: bytes) -> int | None:
    text = raw_stat.decode("ascii", errors="ignore")
    rparen = text.rfind(")")
    if rparen < 0:
        return None
    fields = text[rparen + 2 :].split()
    if len(fields) <= 19 or not fields[19].isdigit():
        return None
    return int(fields[19])


def _marked_start(entry: Path, needle: bytes, minimum: int | None) -> int | None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(entry, flags)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            return None
        start = _parse_proc_stat_starttime(_read_proc_file_at(fd, "stat", 4096))
        if start is None:
            raise ValueError("Unverifiable process start time")
        if minimum is not None and start < minimum:
            return None
        if needle not in _read_proc_file_at(fd, "environ").split(b"\0"):
            return None
        return start if start == _parse_proc_stat_starttime(_read_proc_file_at(fd, "stat", 4096)) else None
    finally:
        os.close(fd)


def _linux_marker_processes(marker: str, minimum: int | None) -> list[dict]:
    needle = f"ERGORA_ACCEPTANCE_MARKER={marker}".encode("ascii")
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            with suppress(FileNotFoundError, ProcessLookupError):
                start = _marked_start(entry, needle, minimum)
                if start is not None:
                    found.append({"pid": int(entry.name), "start_ticks": str(start), "boot_id": boot_id})
    return found


def _terminate_and_confirm_marker_descendants(
    marker: str, *, min_starttime: int | None = None, timeout: float = 5.0,
) -> bool:
    """Rescan the original process marker after each signal and fail closed on incomplete observation."""
    if sys.platform != "linux":
        return True
    if not marker or not marker.strip():
        return False
    try:
        live = _linux_marker_processes(marker, min_starttime)
        for sig, grace in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 2.0)):
            if not live:
                return True
            for proc in live:
                with suppress(OSError, ValueError):
                    process_identity.notify_identity(proc, sig)
            until = time.monotonic() + min(grace, timeout)
            while True:
                live = _linux_marker_processes(marker, min_starttime)
                if not live or time.monotonic() >= until:
                    break
                time.sleep(0.02)
        return not live
    except (OSError, ValueError):
        return False


def _acceptance_leader_path(run_dir: Path, agent_run_id: str) -> Path:
    return run_dir / "artifacts" / "workspace" / f"accept-{agent_run_id}.leader.json"


def _acceptance_materialization_path(run_dir: Path, agent_run_id: str) -> Path:
    return run_dir / "artifacts" / "workspace" / f"accept-{agent_run_id}.materialization.json"


def _acceptance_reap_receipt_path(run_dir: Path, agent_run_id: str) -> Path:
    return run_dir / "artifacts" / "workspace" / f"accept-{agent_run_id}.reaped.json"


def _acceptance_scratch_root(run_dir: Path) -> Path:
    staging = run_dir / "artifacts"
    ws_identity._ensure_safe_dir(staging)
    root = staging / "workspace-scratch"
    ws_identity._ensure_safe_dir(root)
    return root.resolve()


def _record_acceptance_leader(
    run_dir: Path,
    agent_run_id: str,
    pid: int,
    marker: str,
    *,
    reap_receipt: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    path = _acceptance_leader_path(run_dir, agent_run_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    leader = process_identity.identity(pid) if sys.platform == "linux" else {"pid": pid}
    payload: dict[str, Any] = {
        "schema_version": 1,
        "agent_run_id": agent_run_id,
        "leader": leader,
        "pgid": pid if os.name == "posix" else None,
        "marker": marker,
    }
    if reap_receipt is not None:
        payload["reap_receipt"] = reap_receipt.name
    write_atomic_bytes(path, canonical_json_bytes(payload), mode=0o600, exclusive=False)
    return path, leader


def _dir_identity_entry(path: Path) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": path.name, "path": str(path)}
    if os.name == "posix" and os.path.lexists(path) and not is_link(path):
        st = path.lstat()
        entry["st_dev"] = st.st_dev
        entry["st_ino"] = st.st_ino
    return entry


def _record_acceptance_materialization(
    run_dir: Path,
    agent_run_id: str,
    attempt_token: str,
    directories: tuple[Path, Path, Path | None],
) -> Path:
    mat_dir, scratch_dir, policy_dir = directories
    parent_dir = mat_dir.parent
    path = _acceptance_materialization_path(run_dir, agent_run_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload: dict[str, Any] = {
        "schema_version": 2,
        "agent_run_id": agent_run_id,
        "attempt_token": attempt_token,
        "parent_dir": str(parent_dir),
        "materialization": _dir_identity_entry(mat_dir),
        "scratch": _dir_identity_entry(scratch_dir),
    }
    if policy_dir is not None:
        payload["policy"] = _dir_identity_entry(policy_dir)
    write_atomic_bytes(path, canonical_json_bytes(payload), mode=0o600, exclusive=False)
    return path
