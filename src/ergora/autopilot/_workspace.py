"""Controlled single-writer workspace admission, locking, and host-verified post-run evidence capture."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from ergora._paths import IMPORT_ROOT
from ergora.agents.backend_adapters.antigravity import cleanup_workspace_scratch_dir
from ergora.configuration import validation as contracts
from ergora.definitions import workflows as workflow_definitions
from ergora.evidence import agent_sources
from ergora.runtime import landlock, processes, windows_job
from ergora.storage.artifacts import DEFAULT_ARTIFACT_BLOCK_BYTES, LocalReadOnlyArtifactStore
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    fixed_file,
    fsync_directory,
    is_link,
    parse_json,
    pinned_directory,
    publish_exclusive_at,
    read_regular_bytes,
    write_atomic_bytes,
)
from ergora.storage.git import offline_git_command
from ergora.storage.state import State, file_lock

if os.name == "posix":
    import fcntl

MAX_WORKSPACE_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_DIFF_BYTES = 1 * 1024 * 1024
MAX_EVIDENCE_FILES = 12
MAX_SINGLE_EVIDENCE_BYTES = 1 * 1024 * 1024
_EVIDENCE_HEAD_BYTES = 256 * 1024
_EVIDENCE_TAIL_BYTES = 512 * 1024
_MAX_RECEIPT_SIDECAR_BYTES = 256 * 1024
_MAX_ACCEPTANCE_OUTPUT_BYTES = 65_536
_MAX_ACCEPTANCE_STATUS_LINES = 20
_MAX_WALK_ENTRIES = 256
_GIT_TIMEOUT_SECONDS = 15.0
_READER_JOIN_TIMEOUT = 2.0
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_INSTANCE_SCHEMA = contracts.COMPOSITION_INPUT["properties"]["instance"]
_INSTANCE_PATH_RE = re.compile(_INSTANCE_SCHEMA["pattern"])
_INSTANCE_MAX_LEN = int(_INSTANCE_SCHEMA["maxLength"])
_HEX_HASH_RE = re.compile(r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_RECEIPT_FENCE_START_BYTES = b"## Workspace Receipt (Host-Captured)\n```json\n"
_RECEIPT_FENCE_END_BYTES = b"\n```"
_SELF_REF_RECEIPT_KEYS = frozenset({"artifact_uri", "artifact_sha256", "artifact_size"})
_TERMINAL_NATIVE_STATUSES = frozenset({"succeeded", "failed", "timed_out", "cancelled"})
_UNSET: Any = object()
_MAX_RECEIPT_LINE_JSON_BYTES = 2048
_MAX_RECEIPT_LIST_JSON_BYTES = 32 * 1024
_MAX_RECEIPT_ERRORS_JSON_BYTES = 8 * 1024
_MAX_RECEIPT_STAT_JSON_BYTES = 8 * 1024
_MAX_RECEIPT_EVIDENCE_PATH_JSON_BYTES = 1024
# Progressive per-field JSON-byte tiers: (status, log, line, errors, stat, evidence_path).
_RECEIPT_BUDGET_TIERS: tuple[tuple[int, int, int, int, int, int], ...] = (
    (
        _MAX_RECEIPT_LIST_JSON_BYTES,
        _MAX_RECEIPT_LIST_JSON_BYTES,
        _MAX_RECEIPT_LINE_JSON_BYTES,
        _MAX_RECEIPT_ERRORS_JSON_BYTES,
        _MAX_RECEIPT_STAT_JSON_BYTES,
        _MAX_RECEIPT_EVIDENCE_PATH_JSON_BYTES,
    ),
    (16 * 1024, 16 * 1024, 1024, 4096, 4096, 512),
    (4096, 4096, 512, 1024, 1024, 256),
    (1024, 1024, 256, 256, 256, 128),
    (256, 256, 128, 128, 128, 64),
    (64, 0, 64, 64, 0, 32),
)

_ACTIVE_WORKSPACES_LOCK = threading.Lock()
_ACTIVE_WORKSPACES: set[str] = set()


class CaptureStoppedError(RuntimeError):
    """Raised when operator STOP interrupts post-run workspace evidence capture."""


class CaptureTimeoutError(RuntimeError):
    """Raised when the original wall deadline expires during workspace evidence capture."""


@dataclass(frozen=True)
class CaptureRequest:
    """Explicit parameters for one bounded, host-verified workspace capture."""

    instance: str
    agent_run_id: str
    round_num: int
    baseline_head: str | None
    round_start_head: str | None
    evidence_drop_dir: Path | None
    expected_identity: dict[str, Any] | None = None
    expected_drop_identity: dict[str, Any] | None = None
    deadline: float | None = None
    stop_requested: Callable[[], bool] | None = None
    acceptance_command: dict[str, Any] | None = None


def is_workspace_leaf(leaf: dict[str, Any]) -> bool:
    """Return True when a leaf declares full workspace write ('workspace') and shell without network."""
    if "capability" in leaf or leaf.get("readonly_safe"):
        return False
    perms = leaf.get("permissions")
    if not isinstance(perms, dict):
        return False
    write_scopes = perms.get("write")
    return bool(
        isinstance(write_scopes, list)
        and "workspace" in write_scopes
        and perms.get("shell")
        and not perms.get("network")
    )


def workspace_authorized(config: dict[str, Any], leaf: dict[str, Any]) -> bool:
    """Return True when an explicit workspace_dir grant authorizes this local write+shell leaf."""
    return bool(config.get("workspace_dir")) and is_workspace_leaf(leaf)


def _check_capture_controls(
    deadline: float | None, stop_requested: Callable[[], bool] | None,
) -> float:
    if stop_requested is not None and stop_requested():
        raise CaptureStoppedError("Stopped during workspace evidence capture")
    if deadline is None:
        return _GIT_TIMEOUT_SECONDS
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CaptureTimeoutError("Wall budget expired during workspace evidence capture")
    return min(_GIT_TIMEOUT_SECONDS, remaining)


def _kill_git_proc(process: subprocess.Popen[bytes]) -> None:
    if os.name == "posix":
        with suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
    with suppress(OSError):
        process.kill()


def _drain_bounded(stream: Any, limit: int, process: subprocess.Popen[bytes], *, kill_on_limit: bool) -> tuple[bytes, bool]:
    buf = bytearray()
    truncated = False
    while chunk := stream.read(65536):
        if len(buf) + len(chunk) > limit:
            remaining = max(0, limit - len(buf))
            if remaining:
                buf.extend(chunk[:remaining])
            truncated = True
            if kill_on_limit:
                _kill_git_proc(process)
                break
        else:
            buf.extend(chunk)
    return bytes(buf), truncated


def _wait_git_proc(
    process: subprocess.Popen[bytes],
    step_deadline: float,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> str | None:
    while process.poll() is None:
        if stop_requested is not None and stop_requested():
            _kill_git_proc(process)
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=_READER_JOIN_TIMEOUT)
            raise CaptureStoppedError("Stopped during git observation")
        if time.monotonic() >= step_deadline:
            _kill_git_proc(process)
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=_READER_JOIN_TIMEOUT)
            if deadline is not None and time.monotonic() >= deadline:
                raise CaptureTimeoutError("Wall budget expired during git observation")
            return "git command timed out"
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=0.05)
    return None


def _run_git(
    workspace: Path,
    args: list[str],
    *,
    max_bytes: int = MAX_DIFF_BYTES,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
    sanitized_env: bool = True,
) -> tuple[bool, str, bool, str]:
    timeout = _check_capture_controls(deadline, stop_requested)
    command, env = offline_git_command(workspace, *args, sanitized_env=sanitized_env)
    try:
        process = subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=(os.name == "posix"),
        )
    except OSError as error:
        return False, "", False, str(error)
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("Subprocess pipes unavailable for git command")
    step_deadline = time.monotonic() + timeout
    readers = ThreadPoolExecutor(max_workers=2)
    out_fut = readers.submit(_drain_bounded, process.stdout, max_bytes, process, kill_on_limit=True)
    err_fut = readers.submit(_drain_bounded, process.stderr, 2048, process, kill_on_limit=False)
    timed_out_err: str | None = None
    try:
        timed_out_err = _wait_git_proc(process, step_deadline, deadline, stop_requested)
        try:
            raw_out, truncated = out_fut.result(timeout=_READER_JOIN_TIMEOUT)
            raw_err, _ = err_fut.result(timeout=_READER_JOIN_TIMEOUT)
        except FutureTimeoutError:
            _kill_git_proc(process)
            return False, "", False, f"git {args[0]} pipe readers timed out"
    finally:
        if process.poll() is None:
            _kill_git_proc(process)
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=_READER_JOIN_TIMEOUT)
        both_done = out_fut.done() and err_fut.done()
        readers.shutdown(wait=both_done, cancel_futures=True)
        if out_fut.done():
            with suppress(OSError):
                process.stdout.close()
        if err_fut.done():
            with suppress(OSError):
                process.stderr.close()
    if timed_out_err is not None:
        return False, "", False, f"git {args[0]}: {timed_out_err}"
    text_out = raw_out.decode("utf-8", errors="replace")
    text_err = raw_err.decode("utf-8", errors="replace").strip()
    if truncated:
        return True, text_out, True, ""
    if process.returncode != 0:
        return False, "", False, text_err or f"git exited with code {process.returncode}"
    return True, text_out, False, ""


def workspace_identity(workspace: Path) -> dict[str, Any]:
    """Capture the canonical path and POSIX device/inode identity of a non-symlink directory."""
    if not workspace.is_absolute() or is_link(workspace) or not workspace.is_dir():
        raise ValueError(f"workspace directory must be an existing absolute non-symlink directory: {workspace}")
    resolved = workspace.resolve()
    st = resolved.lstat()
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"workspace directory is not an ordinary directory: {workspace}")
    ident: dict[str, Any] = {"path": str(resolved)}
    if os.name == "posix":
        ident["st_dev"] = st.st_dev
        ident["st_ino"] = st.st_ino
    return ident


def verify_workspace_identity(
    workspace: Path,
    expected: dict[str, Any] | None = None,
    *,
    check_git_root: bool = True,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Verify directory identity and optionally confirm that ``workspace`` is the Git worktree root."""
    actual = workspace_identity(workspace)
    if expected is not None:
        if expected.get("path") != actual["path"]:
            raise ValueError(f"Workspace directory changed path: {actual['path']!r} != {expected.get('path')!r}")
        if os.name == "posix" and (
            expected.get("st_dev") != actual.get("st_dev") or expected.get("st_ino") != actual.get("st_ino")
        ):
            raise ValueError("Workspace directory identity changed since admission")
    if check_git_root:
        resolved = Path(actual["path"])
        ok, out, _, err = _run_git(
            resolved, ["rev-parse", "--show-toplevel"], max_bytes=4096, deadline=deadline, stop_requested=stop_requested,
        )
        if not ok or not out.strip():
            raise ValueError(f"workspace_dir must be a Git worktree root: {err or 'not a git repository'}")
        toplevel = Path(out.strip()).resolve()
        if toplevel != resolved:
            raise ValueError(f"workspace_dir must be the Git worktree root ({toplevel}), not a subdirectory")
    return actual


def validate_workspace_dir(raw: str | Path, *, state_root: Path | None = None) -> Path:
    """Verify an explicit absolute non-symlink Git worktree root outside host HOME and Ergora state."""
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise ValueError("workspace_dir must be an absolute path")
    if is_link(candidate) or not candidate.is_dir():
        raise ValueError(f"workspace_dir must be an existing non-symlink directory: {raw}")
    resolved = candidate.resolve()
    home = Path.home().resolve()
    if resolved == home or home.is_relative_to(resolved):
        raise ValueError("workspace_dir must not be or contain the user home directory")
    if state_root is not None:
        resolved_state = state_root.resolve()
        if resolved == resolved_state or resolved.is_relative_to(resolved_state) or resolved_state.is_relative_to(resolved):
            raise ValueError("workspace_dir must not overlap with the Ergora state directory")
    verify_workspace_identity(resolved, check_git_root=True)
    return resolved


def _ensure_safe_dir(path: Path) -> None:
    if os.path.lexists(path) and is_link(path):
        raise ValueError(f"Refusing symlink directory: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    with pinned_directory(path) as fd:
        if os.name == "posix" and fd is not None:
            st = os.fstat(fd)
            if st.st_uid != os.getuid():
                raise ValueError(f"Refusing directory not owned by current user: {path}")
            os.fchmod(fd, 0o700)


def _host_workspace_lock_path(canonical: str) -> Path:
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    if os.name == "posix":
        # Anchor under fixed /tmp independent of TMPDIR so drivers with different TMPDIR share the exact lock.
        lock_dir = Path("/tmp").resolve() / f"ergora-ws-locks-{os.getuid()}"
    else:
        lock_dir = Path(tempfile.gettempdir()).resolve() / "ergora-ws-locks"
    _ensure_safe_dir(lock_dir)
    return lock_dir / f"{digest}.lock"


@contextmanager
def workspace_lock(workspace: Path) -> Iterator[int | None]:
    """Hold non-blocking single-writer ownership across threads, processes, and --home dirs; yields lock fd on POSIX."""
    canonical = str(workspace.resolve())
    lock_path = _host_workspace_lock_path(canonical)
    with _ACTIVE_WORKSPACES_LOCK:
        if canonical in _ACTIVE_WORKSPACES:
            raise BlockingIOError(f"Workspace directory is already owned by an active writer: {canonical}")
        _ACTIVE_WORKSPACES.add(canonical)
    fd: int | None = None
    try:
        if os.name == "posix":
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                fd = None
                raise BlockingIOError(f"Workspace directory is locked by another active writer: {canonical}") from None
            yield fd
        else:
            with file_lock(lock_path, blocking=False):
                yield None
    finally:
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
        with _ACTIVE_WORKSPACES_LOCK:
            _ACTIVE_WORKSPACES.discard(canonical)


def git_head(
    workspace: Path, *, deadline: float | None = None, stop_requested: Callable[[], bool] | None = None,
) -> str | None:
    """Return the current git HEAD commit hash, or None for an unborn repository; fail closed on git errors."""
    ok, out, _, err = _run_git(
        workspace, ["rev-parse", "--verify", "HEAD^{commit}"], max_bytes=256, deadline=deadline, stop_requested=stop_requested,
    )
    head = out.strip()
    if ok and _HEX_HASH_RE.fullmatch(head):
        return head
    if not ok:
        sym_ok, sym_out, _, _ = _run_git(
            workspace, ["symbolic-ref", "-q", "HEAD"], max_bytes=256, deadline=deadline, stop_requested=stop_requested,
        )
        if sym_ok and sym_out.strip() and ("Needed a single revision" in err or "unknown revision" in err):
            return None
        raise ValueError(f"Workspace git rev-parse HEAD failed: {err or 'invalid HEAD'}")
    raise ValueError(f"Workspace git rev-parse HEAD returned invalid hash: {head!r}")


def _empty_tree_hash(
    workspace: Path, *, deadline: float | None = None, stop_requested: Callable[[], bool] | None = None,
) -> str:
    ok, out, _, err = _run_git(
        workspace, ["hash-object", "-t", "tree", os.devnull], max_bytes=256, deadline=deadline, stop_requested=stop_requested,
    )
    tree = out.strip()
    if not ok or not _HEX_HASH_RE.fullmatch(tree):
        raise ValueError(f"Could not compute empty Git tree hash: {err or tree!r}")
    return tree


def create_round_evidence_dir(
    run_dir: Path, round_num: int, agent_run_id: str, *, exclusive: bool = True,
) -> tuple[Path, dict[str, Any]]:
    """Create an attempt-exclusive drop directory and bind its identity from its pinned descriptor."""
    if _RUN_ID_RE.fullmatch(agent_run_id) is None:
        raise ValueError(f"Invalid agent run ID for evidence drop directory: {agent_run_id!r}")
    root = run_dir / "workspace-evidence"
    _ensure_safe_dir(root)
    target = root / f"r{round_num:04d}-{agent_run_id}"
    if os.path.lexists(target) and is_link(target):
        raise ValueError(f"Refusing symlink evidence directory: {target}")
    target.mkdir(mode=0o700, exist_ok=not exclusive)
    resolved = target.resolve()
    ident: dict[str, Any] = {"path": str(resolved)}
    with pinned_directory(resolved) as fd:
        if os.name == "posix" and fd is not None:
            os.fchmod(fd, 0o700)
            st = os.fstat(fd)
            ident["st_dev"] = st.st_dev
            ident["st_ino"] = st.st_ino
    return resolved, ident


def round_evidence_dir(run_dir: Path, round_num: int, agent_run_id: str, *, exclusive: bool = True) -> Path:
    """Create and return an attempt-exclusive evidence drop directory outside the git workspace."""
    path, _ = create_round_evidence_dir(run_dir, round_num, agent_run_id, exclusive=exclusive)
    return path


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    clipped = raw[: max(0, max_bytes - 96)].decode("utf-8", errors="ignore")
    omitted = len(raw) - len(clipped.encode("utf-8"))
    return f"{clipped}\n\n[... truncated {omitted} bytes ...]\n", True


def _read_bounded_stream(stream: Any, size: int) -> tuple[str, int, bool]:
    if size <= MAX_SINGLE_EVIDENCE_BYTES:
        raw = stream.read(MAX_SINGLE_EVIDENCE_BYTES + 1)
        if len(raw) <= MAX_SINGLE_EVIDENCE_BYTES:
            return raw.decode("utf-8", errors="replace"), size, False
        stream.seek(0)
    head = stream.read(_EVIDENCE_HEAD_BYTES)
    stream.seek(max(0, size - _EVIDENCE_TAIL_BYTES))
    tail = stream.read(_EVIDENCE_TAIL_BYTES)
    omitted = max(0, size - len(head) - len(tail))
    body = (
        f"{head.decode('utf-8', errors='replace')}\n\n"
        f"[... truncated {omitted} bytes of {size} total ...]\n\n"
        f"{tail.decode('utf-8', errors='replace')}"
    )
    return body, size, True


def _read_drop_fd(dir_fd: int, name: str) -> tuple[str, int, bool]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        details = os.fstat(fd)
        if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
            raise ValueError("Workspace evidence requires ordinary regular files without hard links")
        stream = os.fdopen(fd, "rb", buffering=65_536)
    except BaseException:
        os.close(fd)
        raise
    with stream:
        return _read_bounded_stream(stream, int(details.st_size))


def _read_bounded_drop_file(drop_dir: Path, rel: str) -> tuple[str, int, bool]:
    with fixed_file(drop_dir, rel, "Workspace evidence") as (stream, details):
        return _read_bounded_stream(stream, int(details.st_size))


def _scan_posix_fd(
    cur_fd: int,
    prefix: str,
    *,
    visited: int,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[list[tuple[str, str]], list[str], int]:
    subdirs: list[tuple[str, str]] = []
    files: list[str] = []
    try:
        with os.scandir(cur_fd) as it:
            for entry in it:
                _check_capture_controls(deadline, stop_requested)
                visited += 1
                if visited > _MAX_WALK_ENTRIES:
                    break
                if entry.is_symlink():
                    continue
                rel = f"{prefix}/{entry.name}" if prefix else entry.name
                if entry.is_dir(follow_symlinks=False):
                    subdirs.append((entry.name, rel))
                elif entry.is_file(follow_symlinks=False):
                    files.append(entry.name)
    except OSError:
        return [], [], visited
    subdirs.sort(key=lambda item: item[0])
    files.sort()
    return subdirs, files, visited


def _sanitize_drop_rel(rel: str) -> str:
    """Encode drop-file relative paths injectively as valid UTF-8."""
    try:
        rel.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raw = rel.encode("utf-8", errors="surrogateescape")
        escaped = raw.decode("ascii", errors="backslashreplace")
        return f"raw-bytes:{raw.hex()}:{escaped}"
    if rel.startswith(("raw-bytes:", "utf8-literal:")):
        return f"utf8-literal:{rel}"
    return rel


def _collect_drop_files_posix(
    root_fd: int,
    *,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> list[tuple[str, str, int, bool]]:
    captured: list[tuple[str, str, int, bool]] = []
    queue: deque[tuple[int, str, bool]] = deque([(root_fd, "", False)])
    visited = 0
    try:
        while queue and visited < _MAX_WALK_ENTRIES and len(captured) < MAX_EVIDENCE_FILES:
            _check_capture_controls(deadline, stop_requested)
            cur_fd, prefix, owned = queue.popleft()
            try:
                subdirs, files, visited = _scan_posix_fd(
                    cur_fd, prefix, visited=visited, deadline=deadline, stop_requested=stop_requested,
                )
                for name in files:
                    if len(captured) >= MAX_EVIDENCE_FILES:
                        break
                    _check_capture_controls(deadline, stop_requested)
                    rel = f"{prefix}/{name}" if prefix else name
                    try:
                        body, size, truncated = _read_drop_fd(cur_fd, name)
                    except (OSError, ValueError):
                        continue
                    captured.append((_sanitize_drop_rel(rel), body, size, truncated))
                if len(captured) < MAX_EVIDENCE_FILES:
                    for name, rel in subdirs:
                        with suppress(OSError):
                            child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                            queue.append((child_fd, rel, True))
            finally:
                if owned:
                    with suppress(OSError):
                        os.close(cur_fd)
    finally:
        for fd, _, owned in queue:
            if owned:
                with suppress(OSError):
                    os.close(fd)
    return captured


def _scan_bounded_entries(
    current: Path,
    drop_dir: Path,
    *,
    visited: int,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[list[Path], list[str], int]:
    subdirs: list[Path] = []
    files: list[str] = []
    try:
        with os.scandir(current) as it:
            for entry in it:
                _check_capture_controls(deadline, stop_requested)
                visited += 1
                if visited > _MAX_WALK_ENTRIES:
                    break
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    subdirs.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    files.append(Path(entry.path).relative_to(drop_dir).as_posix())
    except OSError:
        return [], [], visited
    subdirs.sort(key=lambda item: item.name)
    files.sort()
    return subdirs, files, visited


def _collect_drop_files(
    drop_dir: Path | None,
    *,
    expected_identity: dict[str, Any] | None = None,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> list[tuple[str, str, int, bool]]:
    if drop_dir is None:
        return []
    if not os.path.lexists(drop_dir) or is_link(drop_dir) or not drop_dir.is_dir():
        if expected_identity is not None:
            raise ValueError(f"Reserved evidence drop directory missing or invalid: {drop_dir}")
        return []
    resolved = drop_dir.resolve()
    with pinned_directory(resolved) as root_fd:
        if expected_identity is not None:
            if expected_identity.get("path") != str(resolved):
                raise ValueError("Evidence drop directory path differs from its reserved identity")
            if os.name == "posix" and root_fd is not None:
                st = os.fstat(root_fd)
                if expected_identity.get("st_dev") != st.st_dev or expected_identity.get("st_ino") != st.st_ino:
                    raise ValueError("Evidence drop directory identity changed before capture")
        if os.name == "posix" and root_fd is not None:
            return _collect_drop_files_posix(root_fd, deadline=deadline, stop_requested=stop_requested)
        captured: list[tuple[str, str, int, bool]] = []
        queue: deque[Path] = deque([resolved])
        visited = 0
        while queue and visited < _MAX_WALK_ENTRIES and len(captured) < MAX_EVIDENCE_FILES:
            _check_capture_controls(deadline, stop_requested)
            subdirs, files, visited = _scan_bounded_entries(
                queue.popleft(), resolved, visited=visited, deadline=deadline, stop_requested=stop_requested,
            )
            for rel in files:
                if len(captured) >= MAX_EVIDENCE_FILES:
                    return captured
                _check_capture_controls(deadline, stop_requested)
                try:
                    body, size, truncated = _read_bounded_drop_file(resolved, rel)
                except (OSError, ValueError):
                    continue
                captured.append((_sanitize_drop_rel(rel), body, size, truncated))
            queue.extend(subdirs)
        return captured


_ACCEPTANCE_POSIX_ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ")
_ACCEPTANCE_WIN_ENV_ALLOWLIST = (
    "PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "OS",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
)
_ACCEPTANCE_POST_GRACE_SECONDS = 5.0
_MAX_MATERIALIZED_FILES = 20_000
_MAX_MATERIALIZED_BYTES = 128 * 1024 * 1024
_ACCEPTANCE_MIN_LANDLOCK_ABI = 4


def _sanitize_abs_path_env(raw_path: str) -> str:
    return os.pathsep.join(part for part in raw_path.split(os.pathsep) if part and os.path.isabs(part))


def _sanitized_acceptance_env(scratch_dir: Path, marker: str) -> dict[str, str]:
    """Build a minimal allowlisted subprocess environment free of driver credentials, loader vars, and state paths."""
    keys = _ACCEPTANCE_WIN_ENV_ALLOWLIST if os.name == "nt" else _ACCEPTANCE_POSIX_ENV_ALLOWLIST
    env = {k: os.environ[k] for k in keys if k in os.environ}
    if "PATH" in env:
        env["PATH"] = _sanitize_abs_path_env(env["PATH"])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["ERGORA_ACCEPTANCE_MARKER"] = marker
    scratch = str(scratch_dir)
    env["TMPDIR"] = scratch
    env["TEMP"] = scratch
    env["TMP"] = scratch
    if os.name == "nt":
        env["USERPROFILE"] = scratch
        env["LOCALAPPDATA"] = scratch
    else:
        env["HOME"] = scratch
        env["XDG_CACHE_HOME"] = str(scratch_dir / ".cache")
        env["XDG_CONFIG_HOME"] = str(scratch_dir / ".config")
        env["XDG_DATA_HOME"] = str(scratch_dir / ".local")
    return env


def _acceptance_launch_argv(
    argv: list[str], exec_cwd: Path, scratch_dir: Path, *, ack_fd: int | None = None,
) -> tuple[list[str] | None, bool, str | None]:
    """Build a fail-closed isolated Landlock ABI v4+ + seccomp-BPF + subreaper launcher."""
    supported, sandbox_err = landlock.probe_acceptance_sandbox(min_abi=_ACCEPTANCE_MIN_LANDLOCK_ABI)
    if not supported:
        return None, False, sandbox_err or "sandbox_unavailable"
    extra_ro: list[Path] = [exec_cwd, *landlock.executable_readonly_roots(argv[0])]
    policy = landlock.build_acceptance_policy(
        scratch_dir,
        extra_readonly_paths=tuple(extra_ro),
        min_abi=_ACCEPTANCE_MIN_LANDLOCK_ABI,
        restrict_tcp_network=True,
    )
    policy_path = scratch_dir / ".landlock-policy.json"
    policy_path.write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    wrapped = landlock.wrap_command(
        argv,
        policy,
        policy_file=policy_path,
        chdir=exec_cwd,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        subreaper=True,
        ack_fd=ack_fd,
    )
    return wrapped, True, None


def _terminate_and_confirm_pgid(pgid: int, *, timeout: float = 5.0) -> bool:
    """Terminate an entire POSIX process group and confirm zero surviving processes."""
    if os.name != "posix" or pgid <= 0:
        return True
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    grace = time.monotonic() + min(0.5, timeout)
    while time.monotonic() < grace:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        time.sleep(0.02)
    with suppress(ProcessLookupError, OSError):
        os.killpg(pgid, signal.SIGKILL)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        time.sleep(0.02)
    return False


def _proc_stat_starttime(entry: Path) -> int | None:
    try:
        raw = (entry / "stat").read_text(encoding="ascii", errors="ignore")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:
        return -1
    rparen = raw.rfind(")")
    if rparen < 0:
        return -1
    fields = raw[rparen + 2 :].split()
    if len(fields) <= 19:
        return -1
    try:
        return int(fields[19])
    except ValueError:
        return -1


def _linux_marker_processes(marker: str, *, min_starttime: int | None = None) -> tuple[bool, list[dict[str, Any]]]:
    """Find any live Linux process carrying ERGORA_ACCEPTANCE_MARKER=<marker>; return (scan_ok, found)."""
    if sys.platform != "linux":
        return True, []
    if not marker or not marker.strip():
        return False, []
    needle = f"ERGORA_ACCEPTANCE_MARKER={marker}".encode("ascii", errors="ignore")
    if not needle:
        return False, []
    me = os.getpid()
    uid = os.getuid()
    found: list[dict[str, Any]] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return False, []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            st = entry.stat()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return False, []
        if st.st_uid != uid:
            continue
        if min_starttime is not None:
            proc_start = _proc_stat_starttime(entry)
            if proc_start is None:
                continue
            if proc_start < 0:
                return False, []
            if proc_start < min_starttime:
                continue
        try:
            raw_env = (entry / "environ").read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return False, []
        if needle not in raw_env.split(b"\0"):
            continue
        try:
            found.append(processes.identity(pid))
        except (FileNotFoundError, ProcessLookupError, ValueError):
            continue
        except OSError:
            return False, []
    return True, found


def _terminate_and_confirm_marker_descendants(
    marker: str, *, min_starttime: int | None = None, timeout: float = 5.0,
) -> bool:
    """Terminate and confirm exit of all verified marker-bearing Linux processes; fail closed on indeterminate scan."""
    if sys.platform != "linux":
        return True
    if not marker or not marker.strip():
        return False
    scan_ok, live = _linux_marker_processes(marker, min_starttime=min_starttime)
    if not scan_ok:
        return False
    if not live:
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for proc in live:
            with suppress(OSError, ValueError):
                processes.notify_identity(proc, sig)
        wait_until = time.monotonic() + (min(0.5, timeout) if sig == signal.SIGTERM else min(2.0, timeout))
        while time.monotonic() < wait_until:
            scan_ok, live = _linux_marker_processes(marker, min_starttime=min_starttime)
            if not scan_ok:
                return False
            if not live:
                return True
            time.sleep(0.02)
        scan_ok, live = _linux_marker_processes(marker, min_starttime=min_starttime)
        if not scan_ok:
            return False
        if not live:
            return True
    return False


def _terminate_and_confirm_marker_tree(
    pgid: int, marker: str, *, min_starttime: int | None = None, timeout: float = 5.0,
) -> bool:
    """Confirm both the live session process group and any marker-bearing descendants have exited."""
    pg_ok = _terminate_and_confirm_pgid(pgid, timeout=timeout)
    if sys.platform != "linux":
        return pg_ok
    if not marker or not marker.strip():
        return False
    return pg_ok and _terminate_and_confirm_marker_descendants(
        marker, min_starttime=min_starttime, timeout=timeout,
    )


def _acceptance_leader_path(run_dir: Path, agent_run_id: str) -> Path:
    return run_dir / "artifacts" / "workspace" / f"accept-{agent_run_id}.leader.json"


def _acceptance_materialization_path(run_dir: Path, agent_run_id: str) -> Path:
    return run_dir / "artifacts" / "workspace" / f"accept-{agent_run_id}.materialization.json"


def _acceptance_scratch_root(run_dir: Path) -> Path:
    staging = run_dir / "artifacts"
    _ensure_safe_dir(staging)
    root = staging / "workspace-scratch"
    _ensure_safe_dir(root)
    return root.resolve()


def _record_acceptance_leader(run_dir: Path, agent_run_id: str, pid: int, marker: str) -> tuple[Path, dict[str, Any]]:
    path = _acceptance_leader_path(run_dir, agent_run_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    leader = processes.identity(pid) if sys.platform == "linux" else {"pid": pid}
    payload = {
        "schema_version": 1,
        "agent_run_id": agent_run_id,
        "leader": leader,
        "pgid": pid if os.name == "posix" else None,
        "marker": marker,
    }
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
    *,
    parent_dir: Path,
    mat_dir: Path,
    scratch_dir: Path,
    attempt_token: str,
) -> Path:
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
    write_atomic_bytes(path, canonical_json_bytes(payload), mode=0o600, exclusive=False)
    return path


def _wait_acceptance_process(
    process: subprocess.Popen[bytes],
    step_deadline: float,
    wall_deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[bool, bool]:
    """Wait for acceptance subprocess; return (timed_out, wall_timed_out) without raising on wall expiry."""
    while True:
        if stop_requested is not None and stop_requested():
            raise CaptureStoppedError("Stopped during host acceptance_command execution")
        if process.poll() is not None:
            return False, False
        now = time.monotonic()
        if wall_deadline is not None and now >= wall_deadline:
            return True, True
        if now >= step_deadline:
            return True, False
        time.sleep(min(0.05, max(0.005, step_deadline - now)))


def _read_ack_fd_bounded(fd: int, limit: int = 64) -> bytes:
    buf = bytearray()
    try:
        while len(buf) < limit:
            chunk = os.read(fd, limit - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
    except OSError:
        pass
    finally:
        with suppress(OSError):
            os.close(fd)
    return bytes(buf)


def _interpret_launcher_ack(ack_bytes: bytes | None, *, expect_ack: bool, err_bytes: bytes) -> tuple[bool, bool, str | None, str | None]:
    """Return (sandbox_verified, exec_ok, sandbox_err, spawn_err) from kernel-atomic FD_CLOEXEC ACK."""
    if not expect_ack:
        return True, True, None, None
    if ack_bytes == b"E":
        return True, True, None, None
    if ack_bytes is not None and ack_bytes.startswith(b"EX"):
        code_text = ack_bytes[2:].decode("ascii", errors="ignore").strip()
        detail = os.strerror(int(code_text)) if code_text.isdigit() and int(code_text) > 0 else "exec failed"
        return True, False, None, f"execvp failed: {detail}"
    detail_err = err_bytes.decode("utf-8", errors="replace").strip().splitlines()
    hint = detail_err[-1][:160] if detail_err else "launcher exited before sandbox ACK"
    return False, False, f"sandbox_enforcement_failed: {hint}", None


@dataclass(frozen=True)
class _AcceptanceExecResult:
    exit_code: int | None
    timed_out: bool
    wall_timed_out: bool
    elapsed: float
    out_bytes: bytes
    out_trunc: bool
    err_bytes: bytes
    err_trunc: bool
    spawn_err: str | None
    tree_clean: bool
    sandboxed: bool
    executed: bool = False
    sandbox_err: str | None = None


def _probe_acceptance_host_sandbox() -> tuple[bool, str | None]:
    return landlock.probe_acceptance_sandbox(min_abi=_ACCEPTANCE_MIN_LANDLOCK_ABI)


def _execute_acceptance_subprocess(
    argv: list[str],
    exec_cwd: Path,
    scratch_dir: Path,
    *,
    run_dir: Path,
    agent_run_id: str,
    timeout_seconds: int,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> _AcceptanceExecResult:
    """Run an immutable host acceptance argv list with sanitized env, Landlock+seccomp, subreaper, and ACK pipe."""
    if stop_requested is not None and stop_requested():
        raise CaptureStoppedError("Stopped before host acceptance_command execution")
    remaining = float(timeout_seconds)
    if deadline is not None:
        left = deadline - time.monotonic()
        if left <= 0:
            return _AcceptanceExecResult(None, True, True, 0.0, b"", False, b"", False, None, True, False, False)
        remaining = min(remaining, left)
    marker = f"ergora-accept-{agent_run_id}-{uuid.uuid4().hex[:12]}"
    started = time.monotonic()
    env = _sanitized_acceptance_env(scratch_dir, marker)
    ack_r: int | None = None
    ack_w: int | None = None
    if os.name == "posix":
        ack_r, ack_w = os.pipe()
    try:
        try:
            launch_argv, sandboxed, sandbox_err = _acceptance_launch_argv(argv, exec_cwd, scratch_dir, ack_fd=ack_w)
        except TypeError:
            # Support test doubles using the legacy 3-arg signature without ack_fd.
            launch_argv, sandboxed, sandbox_err = _acceptance_launch_argv(argv, exec_cwd, scratch_dir)
        if launch_argv is None or not sandboxed:
            return _AcceptanceExecResult(
                None, False, False, round(max(0.0, time.monotonic() - started), 4),
                b"", False, b"", False, None, True, False, False,
                sandbox_err=sandbox_err or "sandbox_unavailable",
            )
        use_ack = ack_w is not None and "--ack-fd" in launch_argv
        if not use_ack:
            if ack_r is not None:
                with suppress(OSError):
                    os.close(ack_r)
                ack_r = None
            if ack_w is not None:
                with suppress(OSError):
                    os.close(ack_w)
                ack_w = None
        use_gate = "--start-gate-stdin" in launch_argv
        spawn_cwd = scratch_dir if "--chdir" in launch_argv else exec_cwd
        result = _run_isolated_acceptance_proc(
            launch_argv, spawn_cwd, env,
            run_dir=run_dir, agent_run_id=agent_run_id, marker=marker,
            remaining=remaining, deadline=deadline, stop_requested=stop_requested,
            started=started, sandboxed=sandboxed, use_start_gate=use_gate,
            ack_pipe=(ack_r, ack_w) if use_ack else None,
        )
        ack_r = ack_w = None
        return result
    finally:
        if ack_r is not None:
            with suppress(OSError):
                os.close(ack_r)
        if ack_w is not None:
            with suppress(OSError):
                os.close(ack_w)


def _run_isolated_acceptance_proc(
    launch_argv: list[str],
    spawn_cwd: Path,
    env: dict[str, str],
    *,
    run_dir: Path,
    agent_run_id: str,
    marker: str,
    remaining: float,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
    started: float,
    sandboxed: bool,
    use_start_gate: bool,
    ack_pipe: tuple[int | None, int | None] | None = None,
) -> _AcceptanceExecResult:
    win_job = windows_job.Job() if sys.platform == "win32" else None
    leader_path: Path | None = None
    leader_start: int | None = None
    process: subprocess.Popen[bytes] | None = None
    tree_clean = True
    ack_r, ack_w = ack_pipe if ack_pipe is not None else (None, None)
    use_subreaper = "--subreaper" in launch_argv
    expect_ack = ack_r is not None and ack_w is not None
    ack_bytes: bytes | None = None
    try:
        try:
            process = subprocess.Popen(
                launch_argv,
                cwd=str(spawn_cwd),
                env=env,
                stdin=subprocess.PIPE if use_start_gate else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=(os.name == "posix"),
                pass_fds=(ack_w,) if (expect_ack and ack_w is not None) else (),
            )
        except OSError as error:
            return _AcceptanceExecResult(
                None, False, False, round(max(0.0, time.monotonic() - started), 4),
                b"", False, b"", False, str(error)[:256], True, False, False,
            )
        finally:
            if ack_w is not None:
                with suppress(OSError):
                    os.close(ack_w)
                ack_w = None
        if win_job is not None:
            win_job.assign(process.pid)
        leader_path, leader_ident = _record_acceptance_leader(run_dir, agent_run_id, process.pid, marker)
        raw_start = leader_ident.get("start_ticks")
        if isinstance(raw_start, int) or (isinstance(raw_start, str) and raw_start.isdigit()):
            leader_start = int(raw_start)
        if use_start_gate and process.stdin is not None:
            try:
                process.stdin.write(b"G")
                process.stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                with suppress(OSError):
                    process.stdin.close()
        if process.stdout is None or process.stderr is None:
            raise RuntimeError("Subprocess pipes unavailable for acceptance_command")
        step_deadline = started + remaining
        out_bytes = err_bytes = b""
        out_trunc = err_trunc = False
        timed_out = wall_timed_out = False
        readers = ThreadPoolExecutor(max_workers=3 if expect_ack else 2)
        try:
            out_future = readers.submit(
                _drain_bounded, process.stdout, _MAX_ACCEPTANCE_OUTPUT_BYTES, process, kill_on_limit=False,
            )
            err_future = readers.submit(
                _drain_bounded, process.stderr, _MAX_ACCEPTANCE_OUTPUT_BYTES, process, kill_on_limit=False,
            )
            ack_future = readers.submit(_read_ack_fd_bounded, ack_r) if expect_ack and ack_r is not None else None
            ack_r = None
            timed_out, wall_timed_out = _wait_acceptance_process(process, step_deadline, deadline, stop_requested)
            if timed_out:
                if use_subreaper and os.name == "posix":
                    with suppress(OSError):
                        process.terminate()
                    with suppress(OSError, subprocess.TimeoutExpired):
                        process.wait(timeout=1.5)
                if process.poll() is None:
                    _kill_git_proc(process)
                    with suppress(OSError, subprocess.TimeoutExpired):
                        process.wait(timeout=_READER_JOIN_TIMEOUT)
            if os.name == "posix":
                # In subreaper mode, a clean natural exit already reaped every descendant to ECHILD;
                # still confirm pgid + marker scan cleanly on timeout or non-subreaper execution.
                if timed_out or not use_subreaper or process.poll() is None:
                    tree_clean = _terminate_and_confirm_marker_tree(process.pid, marker, min_starttime=leader_start)
                else:
                    tree_clean = _terminate_and_confirm_pgid(process.pid, timeout=1.0)
            try:
                out_bytes, out_trunc = out_future.result(timeout=_READER_JOIN_TIMEOUT)
                err_bytes, err_trunc = err_future.result(timeout=_READER_JOIN_TIMEOUT)
                if ack_future is not None:
                    ack_bytes = ack_future.result(timeout=_READER_JOIN_TIMEOUT)
            except FutureTimeoutError:
                timed_out = True
        finally:
            readers.shutdown(wait=False, cancel_futures=True)
        exit_code = process.returncode if not timed_out else None
    finally:
        if ack_r is not None:
            with suppress(OSError):
                os.close(ack_r)
        if ack_w is not None:
            with suppress(OSError):
                os.close(ack_w)
        if process is not None:
            if process.stdin is not None:
                with suppress(OSError):
                    process.stdin.close()
            if process.poll() is None:
                _kill_git_proc(process)
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.wait(timeout=_READER_JOIN_TIMEOUT)
            if os.name == "posix" and (not tree_clean or not use_subreaper or process.poll() is None):
                tree_clean = _terminate_and_confirm_marker_tree(process.pid, marker, min_starttime=leader_start)
        if win_job is not None:
            try:
                win_job.__exit__(None, None, None)
            except (OSError, TimeoutError):
                tree_clean = False
        if leader_path is not None and tree_clean:
            with suppress(OSError):
                leader_path.unlink(missing_ok=True)
    elapsed = round(max(0.0, time.monotonic() - started), 4)
    sandbox_ok, exec_ok, ack_sandbox_err, ack_spawn_err = _interpret_launcher_ack(
        ack_bytes, expect_ack=expect_ack, err_bytes=err_bytes,
    )
    final_sandboxed = bool(sandboxed and sandbox_ok)
    final_executed = bool(final_sandboxed and exec_ok and ack_spawn_err is None)
    return _AcceptanceExecResult(
        exit_code, timed_out, wall_timed_out, elapsed,
        out_bytes, out_trunc, err_bytes, err_trunc,
        ack_spawn_err, tree_clean, final_sandboxed, final_executed,
        sandbox_err=ack_sandbox_err,
    )


def _porcelain_status_lines(
    workspace: Path,
    *,
    include_ignored: bool = False,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[bool, list[str], str]:
    ignored_flag = "--ignored=matching" if include_ignored else "--ignored=no"
    ok, out, _, err = _run_git(
        workspace,
        ["status", "--porcelain", "--untracked-files=all", ignored_flag],
        max_bytes=65536,
        deadline=deadline,
        stop_requested=stop_requested,
        sanitized_env=True,
    )
    if not ok:
        return False, [], err
    return True, [line[:256] for line in out.splitlines() if line.strip()], ""


def _run_git_bytes(
    workspace: Path,
    args: list[str],
    *,
    input_bytes: bytes | None = None,
    max_bytes: int = _MAX_MATERIALIZED_BYTES,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[bool, bytes, str]:
    timeout = _check_capture_controls(deadline, stop_requested)
    command, env = offline_git_command(workspace, *args, sanitized_env=True)
    with tempfile.TemporaryFile() as stdin_tmp:
        if input_bytes:
            stdin_tmp.write(input_bytes)
            stdin_tmp.seek(0)
        try:
            process = subprocess.Popen(
                command,
                env=env,
                stdin=stdin_tmp if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=(os.name == "posix"),
            )
        except OSError as error:
            return False, b"", str(error)
        if process.stdout is None or process.stderr is None:
            raise RuntimeError("Subprocess pipes unavailable for git object read")
        step_deadline = time.monotonic() + timeout
        readers = ThreadPoolExecutor(max_workers=2)
        out_fut = readers.submit(_drain_bounded, process.stdout, max_bytes, process, kill_on_limit=True)
        err_fut = readers.submit(_drain_bounded, process.stderr, 2048, process, kill_on_limit=False)
        try:
            timed_err = _wait_git_proc(process, step_deadline, deadline, stop_requested)
            raw_out, truncated = out_fut.result(timeout=_READER_JOIN_TIMEOUT)
            raw_err, _ = err_fut.result(timeout=_READER_JOIN_TIMEOUT)
        except FutureTimeoutError:
            _kill_git_proc(process)
            return False, b"", f"git {args[0]} pipe readers timed out"
        finally:
            if process.poll() is None:
                _kill_git_proc(process)
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.wait(timeout=_READER_JOIN_TIMEOUT)
            readers.shutdown(wait=False, cancel_futures=True)
    if timed_err is not None:
        return False, b"", timed_err
    if truncated:
        return False, b"", f"git {args[0]} output exceeded byte limit"
    if process.returncode != 0:
        return False, b"", raw_err.decode("utf-8", errors="replace").strip() or f"git {args[0]} exited {process.returncode}"
    return True, raw_out, ""


_WIN_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})


def _validate_tree_relpath(raw: str) -> PurePosixPath:
    rel = PurePosixPath(raw)
    if (
        not raw or "\0" in raw or "\\" in raw or ":" in raw or rel.is_absolute() or rel.as_posix() != raw
        or not rel.parts or any(part in ("", ".", "..", ".git") for part in rel.parts)
    ):
        raise ValueError(f"Unsafe commit tree path: {raw!r}")
    for part in rel.parts:
        if part.endswith((" ", ".")) or part.split(".", 1)[0].lower() in _WIN_RESERVED_NAMES:
            raise ValueError(f"Unsafe cross-platform commit tree path component: {raw!r}")
    return rel


def _list_commit_tree_entries(
    repo: Path, commit: str, *, deadline: float | None, stop_requested: Callable[[], bool] | None,
) -> tuple[bool, list[tuple[str, str, str]], str]:
    ok, raw, err = _run_git_bytes(
        repo, ["ls-tree", "-r", "-z", commit], max_bytes=4 * 1024 * 1024,
        deadline=deadline, stop_requested=stop_requested,
    )
    if not ok:
        return False, [], err
    entries: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for item in raw.split(b"\0"):
        if not item:
            continue
        meta_b, sep, path_b = item.partition(b"\t")
        if not sep:
            return False, [], "Malformed git ls-tree record"
        parts = meta_b.decode("ascii", errors="replace").split(" ")
        if (
            len(parts) != 3
            or parts[1] != "blob"
            or parts[0] not in ("100644", "100755", "120000")
            or _HEX_HASH_RE.fullmatch(parts[2]) is None
        ):
            return False, [], f"Unsupported git tree entry {meta_b!r}"
        try:
            rel_str = path_b.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return False, [], "Commit tree contains non-UTF-8 filename"
        try:
            _validate_tree_relpath(rel_str)
        except ValueError as error:
            return False, [], str(error)
        if rel_str in seen:
            return False, [], f"Duplicate commit tree path: {rel_str}"
        seen.add(rel_str)
        entries.append((parts[0], parts[2], rel_str))
        if len(entries) > _MAX_MATERIALIZED_FILES:
            return False, [], "Commit tree exceeds materialized file limit"
    return True, entries, ""


def _git_blob_digest(expected_oid: str, size: int, payload: bytes) -> str | None:
    header = f"blob {size}\0".encode("ascii")
    if len(expected_oid) == 40:
        h = hashlib.sha1(usedforsecurity=False)
        h.update(header)
        h.update(payload)
        return h.hexdigest()
    if len(expected_oid) == 64:
        h = hashlib.sha256()
        h.update(header)
        h.update(payload)
        return h.hexdigest()
    return None


def _read_commit_blobs(
    repo: Path, entries: list[tuple[str, str, str]], *, deadline: float | None, stop_requested: Callable[[], bool] | None,
) -> tuple[bool, dict[str, bytes], str]:
    unique_oids = list(dict.fromkeys(oid for _, oid, _ in entries))
    if not unique_oids:
        return True, {}, ""
    requests = ("\n".join(unique_oids) + "\n").encode("ascii")
    ok, sizes_raw, err = _run_git_bytes(
        repo, ["cat-file", "--batch-check"],
        input_bytes=requests,
        max_bytes=len(unique_oids) * 128 + 4096,
        deadline=deadline, stop_requested=stop_requested,
    )
    if not ok:
        return False, {}, err
    size_lines = sizes_raw.splitlines()
    if len(size_lines) != len(unique_oids):
        return False, {}, "Incomplete git cat-file --batch-check response"
    size_by_oid: dict[str, int] = {}
    unique_total = 0
    for expected_oid, line in zip(unique_oids, size_lines, strict=True):
        fields = line.decode("ascii", errors="replace").split(" ")
        if len(fields) != 3 or fields[0] != expected_oid or fields[1] != "blob" or not fields[2].isdigit():
            return False, {}, f"Unexpected git object for {expected_oid}"
        sz = int(fields[2])
        size_by_oid[expected_oid] = sz
        unique_total += sz
    # Enforce the materialized byte cap against EXPANDED per-path disk usage, not deduplicated unique blobs.
    expanded_total = sum(size_by_oid[oid] for _, oid, _ in entries)
    if unique_total > _MAX_MATERIALIZED_BYTES or expanded_total > _MAX_MATERIALIZED_BYTES:
        return False, {}, "Commit tree exceeds materialized byte limit"
    ok, raw, err = _run_git_bytes(
        repo, ["cat-file", "--batch"],
        input_bytes=requests,
        max_bytes=unique_total + len(unique_oids) * 96 + 4096,
        deadline=deadline, stop_requested=stop_requested,
    )
    if not ok:
        return False, {}, err
    blobs: dict[str, bytes] = {}
    cursor = 0
    for expected_oid in unique_oids:
        nl = raw.find(b"\n", cursor)
        if nl < 0:
            return False, {}, "Truncated git cat-file header"
        hdr = raw[cursor:nl].decode("ascii", errors="replace").split(" ")
        if len(hdr) != 3 or hdr[0] != expected_oid or hdr[1] != "blob" or not hdr[2].isdigit():
            return False, {}, f"Unexpected git object for {expected_oid}"
        size = int(hdr[2])
        if size != size_by_oid[expected_oid]:
            return False, {}, f"Git blob size changed for {expected_oid}"
        start = nl + 1
        end = start + size
        if end >= len(raw) or raw[end : end + 1] != b"\n":
            return False, {}, f"Truncated git blob payload for {expected_oid}"
        payload = raw[start:end]
        digest = _git_blob_digest(expected_oid, size, payload)
        if digest != expected_oid:
            return False, {}, f"Git blob digest verification failed for {expected_oid}"
        blobs[expected_oid] = payload
        cursor = end + 1
    return True, blobs, ""


def _safe_symlink_target(target_dir: Path, link_path: Path, raw_target: bytes) -> str:
    text = raw_target.decode("utf-8", errors="strict")
    if not text or "\0" in text or Path(text).is_absolute():
        raise ValueError(f"Refusing unsafe symlink target in commit tree: {text!r}")
    resolved = (link_path.parent / text).resolve()
    root = target_dir.resolve()
    if resolved != root and not resolved.is_relative_to(root):
        raise ValueError(f"Symlink target escapes materialized tree: {text!r}")
    return text


def _chmod_tree_writable(root: Path) -> None:
    if os.name == "nt":
        for dirpath, _, filenames in os.walk(root):
            for fname in filenames:
                with suppress(OSError):
                    os.chmod(Path(dirpath) / fname, 0o600)
        return
    for dirpath, dirnames, filenames in os.walk(root):
        with suppress(OSError):
            os.chmod(dirpath, 0o700)
        for dname in dirnames:
            with suppress(OSError):
                os.chmod(Path(dirpath) / dname, 0o700)
        for fname in filenames:
            p = Path(dirpath) / fname
            if not is_link(p):
                with suppress(OSError):
                    os.chmod(p, 0o600)


def _remove_materialized_dir(target: Path) -> bool:
    """Remove a host-owned read-only materialized directory and confirm it is completely gone."""
    if not os.path.lexists(target):
        return True
    if is_link(target):
        return False
    _chmod_tree_writable(target)
    with suppress(OSError):
        shutil.rmtree(target, ignore_errors=False)
    return not os.path.lexists(target)


def _materialize_commit_readonly(
    repo: Path, commit: str, target_dir: Path, *, deadline: float | None, stop_requested: Callable[[], bool] | None,
) -> tuple[bool, dict[str, tuple[str, str]], str]:
    """Materialize a Git commit directly from verified blobs into a read-only directory with no .git metadata."""
    ok, entries, err = _list_commit_tree_entries(repo, commit, deadline=deadline, stop_requested=stop_requested)
    if not ok:
        return False, {}, err
    ok, blobs, err = _read_commit_blobs(repo, entries, deadline=deadline, stop_requested=stop_requested)
    if not ok:
        return False, {}, err
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    root_resolved = target_dir.resolve()
    manifest: dict[str, tuple[str, str]] = {}
    dirs: set[Path] = set()
    try:
        for mode, oid, rel_str in entries:
            _check_capture_controls(deadline, stop_requested)
            data = blobs[oid]
            parts = PurePosixPath(rel_str).parts
            dest = root_resolved.joinpath(*parts)
            if dest.anchor != root_resolved.anchor or not dest.parent.resolve().is_relative_to(root_resolved):
                raise ValueError(f"Materialized path escapes target root: {rel_str!r}")
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            resolved_parent = dest.parent.resolve()
            if resolved_parent != root_resolved and not resolved_parent.is_relative_to(root_resolved):
                raise ValueError(f"Materialized parent escapes target root: {rel_str!r}")
            cur = resolved_parent
            while cur != root_resolved and cur.is_relative_to(root_resolved):
                dirs.add(cur)
                cur = cur.parent
            if mode == "120000":
                link_target = _safe_symlink_target(root_resolved, dest, data)
                os.symlink(link_target, dest)
            else:
                dest.write_bytes(data)
                os.chmod(dest, 0o555 if mode == "100755" else 0o444)
            manifest[rel_str] = (mode, hashlib.sha256(data).hexdigest())
        if os.name == "posix":
            for directory in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
                os.chmod(directory, 0o555)
            os.chmod(root_resolved, 0o555)
    except (OSError, ValueError) as error:
        return False, {}, str(error)
    return True, manifest, ""


def _stream_hash_regular_file(
    child: Path,
    *,
    remaining_bytes: int,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[str, int]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(child, flags)
    hasher = hashlib.sha256()
    read_bytes = 0
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Unexpected special file in verified tree: {child.name}")
        with os.fdopen(fd, "rb", buffering=65_536) as stream:
            fd = -1
            while chunk := stream.read(65_536):
                _check_capture_controls(deadline, stop_requested)
                read_bytes += len(chunk)
                if read_bytes > remaining_bytes:
                    raise ValueError("Verified tree exceeds materialized byte limit")
                hasher.update(chunk)
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
    return hasher.hexdigest(), read_bytes


def _walk_tree_manifest(
    root: Path,
    *,
    skip_git_dir: bool,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[bool, dict[str, tuple[str, str]], str]:
    """Stream-hash every file and symlink under root without following symlinks, enforcing byte/file/control bounds."""
    observed: dict[str, tuple[str, str]] = {}
    queue: deque[Path] = deque([root])
    total_bytes = 0
    while queue:
        _check_capture_controls(deadline, stop_requested)
        current = queue.popleft()
        try:
            children = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError as error:
            return False, {}, str(error)
        for child in children:
            _check_capture_controls(deadline, stop_requested)
            if skip_git_dir and current == root and child.name == ".git":
                continue
            rel = child.relative_to(root).as_posix()
            try:
                info = child.lstat()
            except OSError as error:
                return False, {}, str(error)
            if stat.S_ISLNK(info.st_mode):
                try:
                    raw_target = os.readlink(child).encode("utf-8", errors="strict")
                except UnicodeEncodeError:
                    return False, {}, f"Verified tree contains non-UTF-8 symlink target: {rel}"
                observed[rel] = ("120000", hashlib.sha256(raw_target).hexdigest())
            elif stat.S_ISDIR(info.st_mode):
                queue.append(child)
                continue
            elif stat.S_ISREG(info.st_mode):
                mode = "100755" if (os.name == "posix" and info.st_mode & 0o111) else "100644"
                try:
                    digest, fsize = _stream_hash_regular_file(
                        child,
                        remaining_bytes=_MAX_MATERIALIZED_BYTES - total_bytes,
                        deadline=deadline,
                        stop_requested=stop_requested,
                    )
                except (OSError, ValueError) as error:
                    return False, {}, str(error)
                total_bytes += fsize
                observed[rel] = (mode, digest)
            else:
                return False, {}, f"Unexpected special file in verified tree: {rel}"
            if len(observed) > _MAX_MATERIALIZED_FILES:
                return False, {}, "Verified tree exceeds materialized file limit"
    return True, observed, ""


def _verify_workspace_matches_commit(
    repo: Path, commit: str, *, deadline: float | None, stop_requested: Callable[[], bool] | None,
) -> tuple[bool, str]:
    """Cryptographically verify every on-disk file and mode in workspace matches the commit blobs (bypassing Git index flags)."""
    ok, entries, err = _list_commit_tree_entries(repo, commit, deadline=deadline, stop_requested=stop_requested)
    if not ok:
        return False, err
    ok, blobs, err = _read_commit_blobs(repo, entries, deadline=deadline, stop_requested=stop_requested)
    if not ok:
        return False, err
    expected = {rel: (mode, hashlib.sha256(blobs[oid]).hexdigest()) for mode, oid, rel in entries}
    walk_ok, observed, walk_err = _walk_tree_manifest(
        repo, skip_git_dir=True, deadline=deadline, stop_requested=stop_requested,
    )
    if not walk_ok:
        return False, walk_err
    if os.name == "nt":
        exp_cmp = {k: v[1] for k, v in expected.items()}
        obs_cmp = {k: v[1] for k, v in observed.items()}
        if exp_cmp != obs_cmp:
            return False, "workspace bytes differ from verified commit tree"
    elif observed != expected:
        return False, "workspace bytes or modes differ from verified commit tree"
    return True, ""


def _observe_post_tree(
    exec_cwd: Path,
    resolved_ws: Path,
    end_head: str,
    isolation: str,
    pre_ignored: list[str],
    materialized_manifest: dict[str, tuple[str, str]] | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[bool, str | None, list[str], str]:
    """Verify executed read-only materialization AND primary workspace remained at end_head with no mutations."""
    grace = time.monotonic() + _ACCEPTANCE_POST_GRACE_SECONDS
    mat_mutated = False
    mat_err = ""
    if materialized_manifest is not None:
        walk_ok, observed, walk_err = _walk_tree_manifest(
            exec_cwd, skip_git_dir=False, deadline=grace, stop_requested=stop_requested,
        )
        if not walk_ok:
            mat_mutated, mat_err = True, walk_err
        elif observed != materialized_manifest:
            mat_mutated, mat_err = True, "materialized checkout modified"
    if isolation == "workspace" and not mat_mutated:
        ws_match, ws_match_err = _verify_workspace_matches_commit(
            resolved_ws, end_head, deadline=grace, stop_requested=stop_requested,
        )
        if not ws_match:
            mat_mutated, mat_err = True, ws_match_err
    post_head = git_head(resolved_ws, deadline=grace, stop_requested=stop_requested)
    post_ok, post_dirty, post_err = _porcelain_status_lines(
        resolved_ws, deadline=grace, stop_requested=stop_requested,
    )
    post_ig_ok, post_ws_ignored, post_ig_err = _porcelain_status_lines(
        resolved_ws, include_ignored=True, deadline=grace, stop_requested=stop_requested,
    )
    ignored_changed = (not post_ig_ok) or (
        bool(post_ws_ignored) if isolation == "workspace" else (post_ws_ignored != pre_ignored)
    )
    if not post_ig_ok and not post_err:
        post_err = post_ig_err
    mutated = (
        mat_mutated
        or post_head != end_head
        or not post_ok
        or bool(post_dirty)
        or ignored_changed
    )
    err_msg = mat_err or post_err
    return mutated, post_head, post_dirty, err_msg


def _run_acceptance_command(
    run_dir: Path,
    agent_run_id: str,
    resolved_ws: Path,
    end_head: str | None,
    spec: dict[str, Any],
    *,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[dict[str, Any], str, str]:
    """Execute host-owned acceptance_command at round_end_head against verified read-only materialization under Landlock."""
    argv = list(spec["argv"])
    isolation = str(spec.get("isolation") or "detached-worktree")
    timeout_seconds = int(spec["timeout_seconds"])
    expose_output = bool(spec.get("expose_output", False))
    base: dict[str, Any] = {
        "argv": argv,
        "isolation": isolation,
        "timeout_seconds": timeout_seconds,
        "expose_output": expose_output,
        "head": end_head,
        "executed": False,
        "passed": False,
        "sandboxed": False,
        "reason": "",
        "exit_code": None,
        "timed_out": False,
        "mutated_workspace": False,
        "elapsed_seconds": 0.0,
        "stdout_sha256": hashlib.sha256(b"").hexdigest(),
        "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "stdout_truncated": False,
        "stderr_truncated": False,
    }
    if end_head is None:
        return {**base, "reason": "no_commit_head"}, "", ""
    try:
        pre_ok, pre_dirty, pre_err = _porcelain_status_lines(
            resolved_ws, deadline=deadline, stop_requested=stop_requested,
        )
        if not pre_ok:
            return {**base, "reason": f"pre_status_failed: {pre_err[:160]}"}, "", ""
        if pre_dirty:
            return {**base, "reason": "dirty_workspace", "pre_status_lines": pre_dirty[:_MAX_ACCEPTANCE_STATUS_LINES]}, "", ""
        pre_ig_ok, pre_ignored, pre_ig_err = _porcelain_status_lines(
            resolved_ws, include_ignored=True, deadline=deadline, stop_requested=stop_requested,
        )
        if not pre_ig_ok:
            return {**base, "reason": f"pre_status_failed: {pre_ig_err[:160]}"}, "", ""
        if isolation == "workspace" and pre_ignored:
            return {
                **base,
                "reason": "ignored_files_in_workspace",
                "pre_status_lines": pre_ignored[:_MAX_ACCEPTANCE_STATUS_LINES],
            }, "", ""
    except CaptureTimeoutError:
        return {**base, "timed_out": True, "reason": "wall_timeout"}, "", ""

    # Gate unsupported hosts BEFORE inspecting candidate tree paths or materializing any files.
    host_sandbox_ok, host_sandbox_err = _probe_acceptance_host_sandbox()
    if not host_sandbox_ok:
        return {**base, "reason": host_sandbox_err or "sandbox_unavailable"}, "", ""

    if isolation == "workspace":
        try:
            ws_exact, ws_exact_err = _verify_workspace_matches_commit(
                resolved_ws, end_head, deadline=deadline, stop_requested=stop_requested,
            )
        except CaptureTimeoutError:
            return {**base, "timed_out": True, "reason": "wall_timeout"}, "", ""
        if not ws_exact:
            return {**base, "reason": f"workspace_commit_mismatch: {ws_exact_err[:160]}"}, "", ""

    cleanup_ok = True
    mutated = False
    post_head: str | None = end_head
    post_dirty: list[str] = []
    post_err = ""
    scratch_parent = _acceptance_scratch_root(run_dir)
    attempt_token = uuid.uuid4().hex[:12]
    mat_dir = scratch_parent / f"mat-{agent_run_id}-{attempt_token}"
    scratch_dir = scratch_parent / f"scratch-{agent_run_id}-{attempt_token}"
    # Journal reservation BEFORE creating either directory so crash recovery always knows ownership.
    mat_rec_path = _record_acceptance_materialization(
        run_dir, agent_run_id, parent_dir=scratch_parent,
        mat_dir=mat_dir, scratch_dir=scratch_dir, attempt_token=attempt_token,
    )
    with ExitStack() as stack:
        def _cleanup_mat(
            m_dir: Path = mat_dir, s_dir: Path = scratch_dir, rec_path: Path = mat_rec_path,
        ) -> None:
            nonlocal cleanup_ok
            m_ok = _remove_materialized_dir(m_dir)
            s_ok = _remove_materialized_dir(s_dir)
            if m_ok and s_ok:
                with suppress(OSError):
                    rec_path.unlink(missing_ok=True)
            else:
                cleanup_ok = False

        stack.callback(_cleanup_mat)
        scratch_dir.mkdir(mode=0o700, exist_ok=False)
        mat_dir.mkdir(mode=0o700, exist_ok=False)
        _record_acceptance_materialization(
            run_dir, agent_run_id, parent_dir=scratch_parent,
            mat_dir=mat_dir, scratch_dir=scratch_dir, attempt_token=attempt_token,
        )
        # Execute BOTH detached-worktree and workspace modes from the immutable verified materialization
        # (zero .git exposure, zero live-workspace TOCTOU mutation window during execution).
        try:
            mat_ok, mat_manifest, mat_err = _materialize_commit_readonly(
                resolved_ws, end_head, mat_dir, deadline=deadline, stop_requested=stop_requested,
            )
        except CaptureTimeoutError:
            return {**base, "timed_out": True, "reason": "wall_timeout"}, "", ""
        if not mat_ok:
            return {**base, "reason": f"materialization_failed: {mat_err[:160]}"}, "", ""
        res = _execute_acceptance_subprocess(
            argv,
            mat_dir,
            scratch_dir,
            run_dir=run_dir,
            agent_run_id=agent_run_id,
            timeout_seconds=timeout_seconds,
            deadline=deadline,
            stop_requested=stop_requested,
        )
        try:
            mutated, post_head, post_dirty, post_err = _observe_post_tree(
                mat_dir, resolved_ws, end_head, isolation, pre_ignored, mat_manifest, stop_requested,
            )
        except CaptureTimeoutError:
            mutated, post_head, post_dirty, post_err = True, None, [], "post_tree_check_timed_out"
    executed = res.executed and res.spawn_err is None and res.sandbox_err is None and res.sandboxed
    reason = _acceptance_result_reason(res, mutated=mutated, post_err=post_err, cleanup_ok=cleanup_ok)
    passed = (
        executed
        and res.sandboxed
        and res.tree_clean
        and cleanup_ok
        and not mutated
        and not res.timed_out
        and res.exit_code == 0
    )
    receipt: dict[str, Any] = {
        **base,
        "executed": executed,
        "passed": passed,
        "reason": reason,
        "exit_code": res.exit_code,
        "timed_out": res.timed_out,
        "mutated_workspace": mutated,
        "post_head": post_head,
        "elapsed_seconds": res.elapsed,
        "sandboxed": res.sandboxed,
        "stdout_sha256": hashlib.sha256(res.out_bytes).hexdigest(),
        "stderr_sha256": hashlib.sha256(res.err_bytes).hexdigest(),
        "stdout_bytes": len(res.out_bytes),
        "stderr_bytes": len(res.err_bytes),
        "stdout_truncated": res.out_trunc,
        "stderr_truncated": res.err_trunc,
    }
    if not res.tree_clean or not cleanup_ok:
        receipt["needs_reconciliation"] = True
    if post_dirty:
        receipt["post_status_lines"] = post_dirty[:_MAX_ACCEPTANCE_STATUS_LINES]
    out_text = res.out_bytes.decode("utf-8", errors="replace") if expose_output else ""
    err_text = res.err_bytes.decode("utf-8", errors="replace") if expose_output else ""
    return receipt, out_text, err_text


def _acceptance_result_reason(
    res: _AcceptanceExecResult, *, mutated: bool, post_err: str, cleanup_ok: bool,
) -> str:
    if res.sandbox_err is not None:
        return res.sandbox_err
    if res.spawn_err is not None:
        return f"spawn_error: {res.spawn_err}"
    if not res.tree_clean:
        return "process_tree_cleanup_failed"
    if not cleanup_ok:
        return "materialization_cleanup_failed"
    if mutated:
        return f"post_status_failed: {post_err[:160]}" if post_err else "workspace_mutated"
    if res.wall_timed_out:
        return "wall_timeout"
    if res.timed_out:
        return "timed_out"
    if res.exit_code != 0:
        return f"nonzero_exit:{res.exit_code}"
    return "passed"


def _build_body_sections(
    *,
    body_budget: int,
    round_start_head: str | None,
    baseline_head: str | None,
    round_diff: tuple[str, bool],
    base_diff: tuple[str, bool],
    dropped: list[tuple[str, str, int, bool]],
    inventory_paths: list[str] | None = None,
    acceptance_output: tuple[dict[str, Any], str, str] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    budget = max(0, body_budget)
    body_sections: list[str] = []

    def _append_section(header: str, fence: str, text: str, already_truncated: bool) -> tuple[bool, bool]:
        nonlocal budget
        if not text.strip():
            return False, already_truncated
        overhead = len(header.encode("utf-8")) + len(fence.encode("utf-8")) + 32
        if budget <= overhead + 128:
            return False, True
        fitted, clipped = _truncate_utf8(text.rstrip(), budget - overhead)
        truncated = already_truncated or clipped
        suffix = " (truncated)" if truncated else ""
        block = f"\n{header}{suffix}\n```{fence}\n{fitted.rstrip()}\n```"
        budget -= len(block.encode("utf-8"))
        body_sections.append(block)
        return True, truncated

    if round_diff[0].strip():
        label = round_start_head or "empty-tree"
        _append_section(f"## Round Diff vs {label}", "diff", round_diff[0], round_diff[1])
    if baseline_head and baseline_head != round_start_head and base_diff[0].strip():
        _append_section(f"## Cumulative Diff vs Baseline {baseline_head}", "diff", base_diff[0], base_diff[1])

    if acceptance_output is not None:
        acc_receipt, acc_stdout, acc_stderr = acceptance_output
        summary_lines = [
            f"argv: {json.dumps(acc_receipt['argv'], ensure_ascii=False)}",
            f"isolation: {acc_receipt['isolation']}",
            f"head: {acc_receipt['head']}",
            f"executed: {acc_receipt['executed']}",
            f"passed: {acc_receipt['passed']} (reason={acc_receipt['reason']})",
            f"exit_code: {acc_receipt['exit_code']} timed_out={acc_receipt['timed_out']} mutated_workspace={acc_receipt['mutated_workspace']}",
        ]
        _append_section("## Host Acceptance Command Summary", "text", "\n".join(summary_lines), False)
        if acc_stdout.strip():
            _append_section(
                "## Host Acceptance Command Stdout", "text", acc_stdout, bool(acc_receipt.get("stdout_truncated")),
            )
        if acc_stderr.strip():
            _append_section(
                "## Host Acceptance Command Stderr", "text", acc_stderr, bool(acc_receipt.get("stderr_truncated")),
            )

    inventory: list[dict[str, Any]] = []
    for idx, (rel, body, orig_size, truncated) in enumerate(dropped):
        receipt_path = inventory_paths[idx] if inventory_paths is not None else rel
        included, final_trunc = _append_section(
            f"## Captured Evidence File: {rel} ({orig_size} bytes)", "text", body, truncated,
        )
        inventory.append({
            "path": receipt_path,
            "bytes": orig_size,
            "included": included,
            "truncated": final_trunc,
        })
    return body_sections, inventory


def _validate_capture_request_identity(request: CaptureRequest) -> None:
    instance, run_id, round_num = request.instance, request.agent_run_id, request.round_num
    if (
        not isinstance(instance, str)
        or not instance
        or len(instance) > _INSTANCE_MAX_LEN
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in instance)
        or _INSTANCE_PATH_RE.fullmatch(instance) is None
    ):
        raise ValueError(f"Invalid instance for workspace capture: {instance!r}")
    if not isinstance(run_id, str) or _RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError(f"Invalid agent run ID for workspace artifact: {run_id!r}")
    if type(round_num) is not int or round_num < 1:
        raise ValueError(f"Invalid round number for workspace capture: {round_num!r}")
    if request.round_start_head is not None and not isinstance(request.round_start_head, str):
        raise ValueError(f"Invalid round_start_head for workspace capture: {request.round_start_head!r}")


def _json_str_bytes(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def _truncate_json_str(text: str, max_json_bytes: int) -> str:
    """Truncate text so its UTF-8 JSON encoding fits within max_json_bytes."""
    if max_json_bytes < 2:
        return ""
    if _json_str_bytes(text) <= max_json_bytes:
        return text
    suffix = " ...[truncated]"
    suffix_bytes = len(suffix.encode("utf-8"))
    if max_json_bytes - 2 <= suffix_bytes:
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _json_str_bytes(text[:mid]) <= max_json_bytes:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo]
    limit_without_suffix = max_json_bytes - suffix_bytes
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _json_str_bytes(text[:mid]) <= limit_without_suffix:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + suffix


def _truncate_inventory_path(rel: str, max_json_bytes: int) -> str:
    """Truncate a receipt inventory path while preserving a distinguishing hash suffix."""
    if _json_str_bytes(rel) <= max_json_bytes:
        return rel
    tag = f"...#{hashlib.sha256(rel.encode('utf-8')).hexdigest()[:12]}"
    tag_bytes = len(tag.encode("utf-8"))
    if max_json_bytes - 2 <= tag_bytes:
        return _truncate_json_str(rel, max_json_bytes)
    limit = max_json_bytes - tag_bytes
    lo, hi = 0, len(rel)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _json_str_bytes(rel[:mid]) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return rel[:lo] + tag


def _bound_json_lines(
    lines: list[str],
    *,
    max_items: int,
    max_item_json_bytes: int,
    max_total_json_bytes: int,
    preserve_nonempty_marker: str | None = None,
) -> list[str]:
    """Bound list entries by item count and serialized UTF-8 JSON bytes."""
    if not lines:
        return []
    if max_items <= 0 or max_total_json_bytes <= 16:
        if preserve_nonempty_marker is not None:
            return [_truncate_json_str(preserve_nonempty_marker, max(2, max_total_json_bytes))]
        return []
    candidates = lines[:max_items]
    dropped_after_slice = max(0, len(lines) - len(candidates))
    result: list[str] = []
    # Account for JSON array brackets plus ~6 bytes/item for indent=2 formatting.
    used = 8
    marker_reserve = 64
    for idx, line in enumerate(candidates):
        remaining_after = (len(candidates) - idx - 1) + dropped_after_slice
        reserve = marker_reserve if remaining_after > 0 else 0
        avail = max_total_json_bytes - used - reserve - 6
        if avail < 24:
            omitted = (len(candidates) - idx) + dropped_after_slice
            if not result:
                if preserve_nonempty_marker is not None and max_total_json_bytes < 48:
                    return [_truncate_json_str(preserve_nonempty_marker, max(2, max_total_json_bytes - 14))]
                result.append(_truncate_json_str(line, max(2, max_total_json_bytes - 14)))
            elif omitted > 0 and max_total_json_bytes - used - 6 >= 24:
                result.append(
                    _truncate_json_str(
                        f"... ({omitted} more entries omitted)",
                        max_total_json_bytes - used - 6,
                    )
                )
            return result
        bounded = _truncate_json_str(line, min(max_item_json_bytes, avail))
        result.append(bounded)
        used += _json_str_bytes(bounded) + 6
    if dropped_after_slice > 0 and max_total_json_bytes - used - 6 >= 24:
        result.append(
            _truncate_json_str(
                f"... ({dropped_after_slice} more entries omitted)",
                max_total_json_bytes - used - 6,
            )
        )
    return result


def _sidecar_size_upper_bound(
    request: CaptureRequest,
    receipt: dict[str, Any],
    *,
    raw_size: int = MAX_WORKSPACE_ARTIFACT_BYTES,
) -> int:
    """Compute an exact upper bound on canonical sidecar_raw bytes before sealing ws-<run_id>.md."""
    locator = f"ws-{request.agent_run_id}.md"
    provenance = {"instance": request.instance, "run_id": request.agent_run_id, "round": request.round_num}
    zero_sha = "0" * 64
    fake_handle = {
        "schema_version": 1,
        "kind": "ergora.artifact_handle",
        "store": LocalReadOnlyArtifactStore.scheme,
        "locator": locator,
        "media_type": "text/markdown; charset=utf-8",
        "format_hint": "markdown",
        "provenance": provenance,
        "derived_index": None,
        "block_bytes": DEFAULT_ARTIFACT_BLOCK_BYTES,
        "sealed_readonly": True,
        "size_bytes": raw_size,
        "sha256": zero_sha,
        "block_table_sha256": zero_sha,
    }
    fake_artifact = {
        **provenance,
        "uri": f"workspace/{locator}",
        "sha256": zero_sha,
        "size": raw_size,
        "handle": fake_handle,
    }
    full_receipt = {
        **receipt,
        "artifact_uri": fake_artifact["uri"],
        "artifact_sha256": zero_sha,
        "artifact_size": raw_size,
    }
    return len(canonical_json_bytes({"schema_version": 1, "receipt": full_receipt, "artifact": fake_artifact}) + b"\n")


def _extract_embedded_receipt_from_head(head: bytes) -> dict[str, Any]:
    start = head.find(_RECEIPT_FENCE_START_BYTES)
    if start < 0:
        raise ValueError("Sealed workspace artifact is missing its embedded receipt block")
    body_start = start + len(_RECEIPT_FENCE_START_BYTES)
    end = head.find(_RECEIPT_FENCE_END_BYTES, body_start)
    if end < 0:
        raise ValueError("Sealed workspace artifact embedded receipt block is truncated")
    parsed = parse_json(
        bytes(head[body_start:end]).decode("utf-8", errors="strict"),
        "Embedded workspace receipt",
        finite=True,
        bounded=True,
    )
    if not isinstance(parsed, dict):
        raise ValueError("Embedded workspace receipt must decode to a JSON object")
    return parsed


def _receipt_fits_budget(
    request: CaptureRequest,
    receipt: dict[str, Any],
    *,
    raw_size: int = MAX_WORKSPACE_ARTIFACT_BYTES,
) -> bool:
    if len(_format_capture_header(request, receipt).encode("utf-8")) > _MAX_RECEIPT_SIDECAR_BYTES:
        return False
    return _sidecar_size_upper_bound(request, receipt, raw_size=raw_size) <= _MAX_RECEIPT_SIDECAR_BYTES


def _fit_receipt_to_budget(
    request: CaptureRequest,
    base_receipt: dict[str, Any],
    *,
    raw_git_errors: list[str],
    raw_status_lines: list[str],
    raw_round_commits: list[str],
    raw_base_commits: list[str],
    raw_round_stat: str,
    raw_base_stat: str,
    dropped: list[tuple[str, str, int, bool]],
) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    """Bound receipt fields so both embedded Markdown header and sidecar stay <= _MAX_RECEIPT_SIDECAR_BYTES."""
    for status_b, log_b, line_b, err_b, stat_b, path_b in _RECEIPT_BUDGET_TIERS:
        candidate = dict(base_receipt)
        candidate["git_errors"] = _bound_json_lines(
            raw_git_errors, max_items=8, max_item_json_bytes=min(1024, line_b), max_total_json_bytes=err_b,
        )
        candidate["git_status_short"] = _bound_json_lines(
            raw_status_lines,
            max_items=64,
            max_item_json_bytes=line_b,
            max_total_json_bytes=status_b,
            preserve_nonempty_marker="(dirty tree omitted: receipt budget)",
        )
        candidate["round_commits"] = _bound_json_lines(
            raw_round_commits, max_items=32, max_item_json_bytes=line_b, max_total_json_bytes=log_b,
        )
        candidate["commits_since_baseline"] = _bound_json_lines(
            raw_base_commits, max_items=64, max_item_json_bytes=line_b, max_total_json_bytes=log_b,
        )
        candidate["round_diff_stat"] = _truncate_json_str(raw_round_stat, stat_b)
        candidate["baseline_diff_stat"] = _truncate_json_str(raw_base_stat, stat_b)
        inventory_paths = [_truncate_inventory_path(rel, path_b) for rel, _, _, _ in dropped]
        worst_inventory = [
            {"path": path, "bytes": orig_size, "included": False, "truncated": False}
            for path, (_, _, orig_size, _) in zip(inventory_paths, dropped, strict=True)
        ]
        if _receipt_fits_budget(request, {**candidate, "captured_evidence_files": worst_inventory}):
            return candidate, inventory_paths, worst_inventory
    raise ValueError("Workspace capture receipt exceeds maximum byte limit")


def _verify_existing_sealed(
    root: Path, locator: str, expected: bytes, max_bytes: int, *, dir_fd: int | None = None,
) -> None:
    if dir_fd is not None and os.open in os.supports_dir_fd and os.name == "posix":
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(locator, flags, dir_fd=dir_fd)
        with os.fdopen(descriptor, "rb") as stream:
            details = os.fstat(stream.fileno())
            if not stat.S_ISREG(details.st_mode):
                raise ValueError(f"Workspace artifact {locator} must be a regular file")
            if details.st_mode & 0o222:
                raise ValueError(f"Workspace artifact {locator} is writable")
            existing = stream.read(max_bytes + 1)
    else:
        with fixed_file(root, locator, "Workspace artifact") as (stream, details):
            if os.name == "posix" and details.st_mode & 0o222:
                raise ValueError(f"Workspace artifact {locator} is writable")
            existing = stream.read(max_bytes + 1)
    if existing != expected:
        raise ValueError(f"Workspace artifact {locator} differs from verified host capture")


def _supports_dir_fd_publish() -> bool:
    return (
        os.name == "posix"
        and os.open in os.supports_dir_fd
        and os.link in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
    )


def _link_exclusive_sealed_dir_fd(
    dir_fd: int, root: Path, name: str, data: bytes, created_names: list[str], *, mode: int = 0o400,
) -> None:
    temp_name = f".{name}.pending-{uuid.uuid4().hex}"
    temp_created = False
    try:
        descriptor = os.open(
            temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dir_fd,
        )
        temp_created = True
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        publish_exclusive_at(dir_fd, temp_name, name)
        temp_created = False
        created_names.append(name)
        fsync_directory(root)
    finally:
        if temp_created:
            with suppress(OSError):
                os.unlink(temp_name, dir_fd=dir_fd)


def _link_exclusive_sealed(
    path: Path, data: bytes, created_names: list[str], *, dir_fd: int | None = None, mode: int = 0o400,
) -> None:
    """Atomically link a read-only file into the pinned directory, track ownership immediately, then fsync."""
    if os.name == "posix":
        if dir_fd is None or not _supports_dir_fd_publish():
            raise OSError(errno.ENOSYS, "POSIX workspace capture requires dir_fd-capable publication")
        _link_exclusive_sealed_dir_fd(dir_fd, path.parent, path.name, data, created_names, mode=mode)
        return
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    temp_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_path, mode)
        os.rename(temp_path, path)
        created_names.append(path.name)
        if not (mode & 0o222) and (path.lstat().st_mode & 0o222):
            raise OSError(errno.EACCES, f"Sealed workspace capture remained writable after chmod: {path.name}")
        fsync_directory(path.parent)
    finally:
        if temp_path.exists():
            with suppress(OSError):
                os.chmod(temp_path, 0o600)
                temp_path.unlink(missing_ok=True)


def _rollback_created_names(root: Path, rollback_fd: int | None, created_names: list[str]) -> None:
    for name in reversed(created_names):
        with suppress(OSError):
            if os.name == "posix":
                if rollback_fd is not None and _supports_dir_fd_publish():
                    os.unlink(name, dir_fd=rollback_fd)
            else:
                target = root / name
                with suppress(OSError):
                    os.chmod(target, 0o600)
                target.unlink(missing_ok=True)


def _register_workspace_capture(
    run_dir: Path,
    request: CaptureRequest,
    markdown: str,
    receipt: dict[str, Any],
    *,
    allow_finish_on_deadline: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    _validate_capture_request_identity(request)
    instance, run_id, round_num = request.instance, request.agent_run_id, request.round_num
    if (
        not isinstance(receipt, dict)
        or receipt.get("instance") != instance
        or receipt.get("agent_run_id") != run_id
        or type(receipt.get("round")) is not int
        or receipt.get("round") != round_num
        or receipt.get("git_status_ok") is not True
        or "round_start_head" not in receipt
        or type(receipt["round_start_head"]) is not type(request.round_start_head)
        or receipt["round_start_head"] != request.round_start_head
    ):
        raise ValueError("Workspace capture receipt identity or git_status_ok differs from capture request")
    raw = markdown.encode("utf-8")
    if len(raw) > MAX_WORKSPACE_ARTIFACT_BYTES:
        raise ValueError("Assembled workspace artifact exceeds maximum byte limit")
    expected_embedded = {key: value for key, value in receipt.items() if key not in _SELF_REF_RECEIPT_KEYS}
    embedded = _extract_embedded_receipt_from_head(raw[:_MAX_RECEIPT_SIDECAR_BYTES])
    if canonical_json_bytes(embedded) != canonical_json_bytes(expected_embedded):
        raise ValueError("Assembled workspace artifact embedded receipt differs from capture receipt")
    if _sidecar_size_upper_bound(request, expected_embedded, raw_size=len(raw)) > _MAX_RECEIPT_SIDECAR_BYTES:
        raise ValueError("Workspace capture receipt sidecar exceeds maximum byte limit")
    staging = run_dir / "artifacts"
    _ensure_safe_dir(staging)
    root = staging / "workspace"
    _ensure_safe_dir(root)
    locator = f"ws-{run_id}.md"
    sidecar = f"ws-{run_id}.receipt.json"
    created_names: list[str] = []
    rollback_fd: int | None = None
    try:
        with pinned_directory(root) as dir_fd:
            if dir_fd is not None:
                rollback_fd = os.dup(dir_fd)
            target = root / locator
            sidecar_path = root / sidecar
            try:
                _link_exclusive_sealed(target, raw, created_names, dir_fd=dir_fd, mode=0o400)
            except FileExistsError:
                _verify_existing_sealed(root, locator, raw, MAX_WORKSPACE_ARTIFACT_BYTES, dir_fd=dir_fd)
            provenance = {"instance": instance, "run_id": run_id, "round": round_num}
            handle = LocalReadOnlyArtifactStore().register(
                root,
                locator,
                block_table_dir=staging / "blocks",
                media_type="text/markdown; charset=utf-8",
                format_hint="markdown",
                provenance=provenance,
                sealed_readonly=True,
            )
            expected_sha = hashlib.sha256(raw).hexdigest()
            if handle.get("sha256") != expected_sha or handle.get("size_bytes") != len(raw):
                raise ValueError("Registered workspace artifact handle differs from verified host capture")
            artifact_entry = {
                **provenance,
                "uri": f"workspace/{locator}",
                "sha256": expected_sha,
                "size": len(raw),
                "handle": handle,
            }
            receipt = {
                **receipt,
                "artifact_uri": artifact_entry["uri"],
                "artifact_sha256": artifact_entry["sha256"],
                "artifact_size": artifact_entry["size"],
            }
            sidecar_raw = canonical_json_bytes({"schema_version": 1, "receipt": receipt, "artifact": artifact_entry}) + b"\n"
            if len(sidecar_raw) > _MAX_RECEIPT_SIDECAR_BYTES:
                raise ValueError("Workspace capture receipt sidecar exceeds maximum byte limit")
            if allow_finish_on_deadline:
                if request.stop_requested is not None and request.stop_requested():
                    raise CaptureStoppedError("Stopped before sealing workspace capture sidecar")
            else:
                _check_capture_controls(request.deadline, request.stop_requested)
            try:
                _link_exclusive_sealed(sidecar_path, sidecar_raw, created_names, dir_fd=dir_fd, mode=0o400)
            except FileExistsError:
                _verify_existing_sealed(root, sidecar, sidecar_raw, _MAX_RECEIPT_SIDECAR_BYTES, dir_fd=dir_fd)
        created_names.clear()
    except BaseException:
        _rollback_created_names(root, rollback_fd, created_names)
        raise
    finally:
        if rollback_fd is not None:
            with suppress(OSError):
                os.close(rollback_fd)
    return receipt, artifact_entry


def _format_capture_header(request: CaptureRequest, receipt: dict[str, Any]) -> str:
    _validate_capture_request_identity(request)
    return "\n".join([
        f"# Host-Verified Workspace Evidence (Round {request.round_num}, {request.instance}, attempt {request.agent_run_id})",
        "",
        "## Workspace Receipt (Host-Captured)",
        "```json",
        json.dumps(receipt, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False),
        "```",
    ])


_MAX_REPO_VIEW_META_BYTES = 2 << 20
_MAX_HELPER_ERR_BYTES = 65536
_MAX_REPO_VIEW_FILES = 4096
_MAX_REPO_VIEW_BYTES = 128 << 20
_REPO_VIEW_TIMEOUT_SECONDS = 90.0
_FREEZE_REPO_CLI_SNIPPET = (
    "from ergora.autopilot._workspace import _freeze_repo_view_cli; _freeze_repo_view_cli()"
)
_CLEANUP_REPO_CLI_SNIPPET = (
    "from ergora.autopilot._workspace import _cleanup_repo_entry_cli; _cleanup_repo_entry_cli()"
)


def _open_dir_nofollow(parent_fd: int | None, name: str, *, create: bool = False) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(name, flags, dir_fd=parent_fd) if parent_fd is not None else os.open(name, flags)
    except FileNotFoundError:
        if not create:
            raise
        if parent_fd is not None:
            with suppress(FileExistsError):
                os.mkdir(name, 0o700, dir_fd=parent_fd)
            fd = os.open(name, flags, dir_fd=parent_fd)
        else:
            with suppress(FileExistsError):
                os.mkdir(name, 0o700)
            fd = os.open(name, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Refusing non-directory: {name}")
        if st.st_uid != os.getuid():
            raise ValueError(f"Refusing directory not owned by current user: {name}")
        os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_repo_root_fd(run_dir: Path, *, create: bool = False) -> int:
    with pinned_directory(run_dir) as run_fd:
        if run_fd is None:
            raise OSError("pinned directory descriptor unavailable")
        art_fd = _open_dir_nofollow(run_fd, "artifacts", create=create)
    try:
        return _open_dir_nofollow(art_fd, "workspace-repo", create=create)
    finally:
        os.close(art_fd)


_META_TMP_RE = re.compile(r"^\.meta\.[0-9]+\.[0-9]+\.tmp$")


def _sweep_stale_meta_temps_fd(repo_fd: int) -> None:
    with os.scandir(repo_fd) as entries:
        stale = [entry.name for entry in entries if _META_TMP_RE.fullmatch(entry.name) is not None]
    for name in stale:
        with suppress(OSError):
            os.unlink(name, dir_fd=repo_fd)


@contextmanager
def _lock_repo_fd(repo_fd: int) -> Iterator[None]:
    lock_fd = os.open(".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=repo_fd)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def _rm_entry_fd(parent_fd: int, entry_name: str) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        st = os.lstat(entry_name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        with suppress(FileNotFoundError):
            os.unlink(entry_name, dir_fd=parent_fd)
        return
    try:
        child_fd = os.open(entry_name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            with suppress(FileNotFoundError):
                os.unlink(entry_name, dir_fd=parent_fd)
            return
        raise
    try:
        os.fchmod(child_fd, 0o700)
        with os.scandir(child_fd) as entries_iter:
            entries = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries_iter]
        for child_name, is_dir in entries:
            if is_dir:
                _rm_entry_fd(child_fd, child_name)
            else:
                with suppress(FileNotFoundError):
                    os.unlink(child_name, dir_fd=child_fd)
    finally:
        os.close(child_fd)
    with suppress(FileNotFoundError):
        os.rmdir(entry_name, dir_fd=parent_fd)


def _read_regular_fd(repo_fd: int, name: str, max_bytes: int) -> bytes:
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(name, open_flags, dir_fd=repo_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing non-regular file: {name}")
        if st.st_size > max_bytes:
            raise ValueError(f"Repository metadata exceeds {max_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Repository metadata exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _write_exclusive_meta_fd(repo_fd: int, meta_name: str, data: bytes) -> None:
    tmp_name = f".meta.{os.getpid()}.{time.monotonic_ns()}.tmp"
    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o400, dir_fd=repo_fd)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        with suppress(OSError):
            os.unlink(tmp_name, dir_fd=repo_fd)
        raise
    os.close(fd)
    published = False
    try:
        publish_exclusive_at(repo_fd, tmp_name, meta_name)
        published = True
    finally:
        if not published:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=repo_fd)


def _verify_meta_view(raw: bytes, commit: str, expected_root: str) -> str:
    from ergora.agents import mcp

    view = parse_json(raw.decode("utf-8"), "Workspace repository view", finite=True, bounded=True)
    if not isinstance(view, dict) or view.get("commit") != commit or view.get("root") != expected_root:
        raise ValueError("Workspace repository view metadata mismatch")
    mcp.verify_repo_materialization(view)
    return canonical_sha256(view)


def _is_reparse_or_link_stat(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0),
    )


def _unlink_reparse_or_file(target: Path, st: os.stat_result) -> None:
    # Windows directory junctions are reparse points that must be removed with rmdir, never traversed.
    if stat.S_ISDIR(st.st_mode):
        target.rmdir()
    else:
        target.unlink()


def _delete_entry_verified_nonposix(target: Path, expected_stat: os.stat_result) -> None:
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = ctypes.c_void_p
        api.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, handle, ctypes.c_uint32, ctypes.c_uint32, handle,
        ]
        api.CreateFileW.restype = handle
        api.SetFileInformationByHandle.argtypes = [handle, ctypes.c_int, handle, ctypes.c_uint32]
        api.SetFileInformationByHandle.restype = ctypes.c_int32
        api.CloseHandle.argtypes = [handle]
        api.CloseHandle.restype = ctypes.c_int32
        # DELETE | FILE_READ_ATTRIBUTES, share=0, OPEN_EXISTING, BACKUP_SEMANTICS | OPEN_REPARSE_POINT.
        # Opens files, symlinks, directory junctions, and empty directories without traversing reparse points.
        native = api.CreateFileW(str(target), 0x00010080, 0, None, 3, 0x02200000, None)
        if native == handle(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            crt_fd = msvcrt.open_osfhandle(native, os.O_RDONLY)
        except BaseException:
            api.CloseHandle(native)
            raise
        try:
            if not os.path.samestat(os.fstat(crt_fd), expected_stat):
                raise ValueError(f"Entry identity changed before removal: {target.name}")
            delete_flag = ctypes.c_byte(1)
            if not api.SetFileInformationByHandle(native, 4, ctypes.byref(delete_flag), 1):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            os.close(crt_fd)
        return
    if not os.path.samestat(target.lstat(), expected_stat):
        raise ValueError(f"Entry identity changed before removal: {target.name}")
    _unlink_reparse_or_file(target, expected_stat)


def _rm_entry_nonposix(target: Path) -> None:
    try:
        st = target.lstat()
    except FileNotFoundError:
        return
    if _is_reparse_or_link_stat(st) or not stat.S_ISDIR(st.st_mode):
        _delete_entry_verified_nonposix(target, st)
        return
    # Pin each real directory via NTFS no-delete handle and verify identity before scanning children.
    with pinned_directory(target):
        if not os.path.samestat(st, target.lstat()):
            raise ValueError(f"Directory identity changed during cleanup: {target.name}")
        with os.scandir(target) as entries_iter:
            child_names = [entry.name for entry in entries_iter]
        for child_name in child_names:
            _rm_entry_nonposix(target / child_name)
    _delete_entry_verified_nonposix(target, st)


def _freeze_repo_view_posix(run_dir: Path, workspace_dir: Path, commit: str, *, check_only: bool = False) -> str | None:
    from ergora.agents import mcp

    dest = run_dir / "artifacts" / "workspace-repo" / commit
    meta_name = f"{commit}.json"
    try:
        repo_fd = _open_repo_root_fd(run_dir, create=not check_only)
    except FileNotFoundError:
        if check_only:
            return None
        raise
    try:
        with _lock_repo_fd(repo_fd):
            try:
                os.lstat(meta_name, dir_fd=repo_fd)
                meta_exists = True
            except FileNotFoundError:
                meta_exists = False
            if meta_exists:
                raw = _read_regular_fd(repo_fd, meta_name, _MAX_REPO_VIEW_META_BYTES)
                return _verify_meta_view(raw, commit, str(dest))
            if check_only:
                return None
            # Only sweep stale publisher temps on cache miss (never scan cache dir on hits).
            _sweep_stale_meta_temps_fd(repo_fd)
            # Confirmed unpublished under lock: remove any orphaned tree before materializing.
            try:
                os.lstat(commit, dir_fd=repo_fd)
                has_orphan = True
            except FileNotFoundError:
                has_orphan = False
            if has_orphan:
                _rm_entry_fd(repo_fd, commit)
            if not os.path.samestat(os.fstat(repo_fd), dest.parent.lstat()):
                raise ValueError("Workspace repository cache directory changed before snapshot")
            try:
                view = mcp.materialize_repo_view(workspace_dir, commit, dest)
                if not isinstance(view, dict) or view.get("commit") != commit or view.get("root") != str(dest):
                    raise ValueError("Workspace repository snapshot metadata mismatch")
                st_pinned = os.lstat(commit, dir_fd=repo_fd)
                st_path = dest.lstat()
                if not stat.S_ISDIR(st_pinned.st_mode) or (st_pinned.st_dev, st_pinned.st_ino) != (st_path.st_dev, st_path.st_ino):
                    raise ValueError("Workspace repository directory changed during snapshot")
                meta_raw = canonical_json_bytes(view) + b"\n"
                if len(meta_raw) > _MAX_REPO_VIEW_META_BYTES:
                    raise ValueError("repository view metadata exceeds 2 MiB limit")
                sha = canonical_sha256(view)
                _write_exclusive_meta_fd(repo_fd, meta_name, meta_raw)
                return sha
            except BaseException:
                # Never delete a tree whose metadata was already published.
                try:
                    os.lstat(meta_name, dir_fd=repo_fd)
                except FileNotFoundError:
                    with suppress(OSError):
                        _rm_entry_fd(repo_fd, commit)
                except OSError:
                    pass
                raise
    finally:
        os.close(repo_fd)


def _freeze_repo_view_nonposix(run_dir: Path, workspace_dir: Path, commit: str, *, check_only: bool = False) -> str | None:
    from ergora.agents import mcp

    artifacts = run_dir / "artifacts"
    repo_root = artifacts / "workspace-repo"
    if check_only:
        try:
            repo_root.lstat()
        except FileNotFoundError:
            return None
    else:
        _ensure_safe_dir(artifacts)
        _ensure_safe_dir(repo_root)
    dest = repo_root / commit
    meta_path = repo_root / f"{commit}.json"
    with pinned_directory(repo_root), file_lock(repo_root / ".lock"):
        try:
            meta_path.lstat()
            meta_exists = True
        except FileNotFoundError:
            meta_exists = False
        if meta_exists:
            raw = read_regular_bytes(meta_path, max_bytes=_MAX_REPO_VIEW_META_BYTES, reject_symlink_ancestors=True)
            return _verify_meta_view(raw, commit, str(dest))
        if check_only:
            return None
        _rm_entry_nonposix(dest)
        try:
            view = mcp.materialize_repo_view(workspace_dir, commit, dest)
            if not isinstance(view, dict) or view.get("commit") != commit or view.get("root") != str(dest):
                raise ValueError("Workspace repository snapshot metadata mismatch")
            meta_raw = canonical_json_bytes(view) + b"\n"
            if len(meta_raw) > _MAX_REPO_VIEW_META_BYTES:
                raise ValueError("repository view metadata exceeds 2 MiB limit")
            sha = canonical_sha256(view)
            write_atomic_bytes(meta_path, meta_raw, mode=0o400, exclusive=True)
            return sha
        except BaseException:
            try:
                meta_path.lstat()
            except FileNotFoundError:
                with suppress(OSError):
                    _rm_entry_nonposix(dest)
            except OSError:
                pass
            raise


def _freeze_repo_view_cli() -> None:
    mode, run_dir, workspace_dir, commit = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
    if mode not in ("--check-only", "--materialize"):
        raise ValueError("Invalid freeze helper mode")
    if _HEX_HASH_RE.fullmatch(commit) is None:
        raise ValueError("Invalid commit hash for workspace repository snapshot")
    check_only = mode == "--check-only"
    worker = _freeze_repo_view_posix if os.name == "posix" else _freeze_repo_view_nonposix
    sha = worker(run_dir, workspace_dir, commit, check_only=check_only)
    if sha is None:
        sys.stdout.write("MISS")
    else:
        sys.stdout.write(f"HIT:{sha}")


def _cleanup_repo_entry_cli() -> None:
    repo_root, entry_name = Path(sys.argv[1]), sys.argv[2]
    if _HEX_HASH_RE.fullmatch(entry_name) is None:
        raise ValueError("Invalid cleanup commit entry name")
    if os.name != "posix":
        try:
            repo_root.lstat()
        except FileNotFoundError:
            return
        with pinned_directory(repo_root), file_lock(repo_root / ".lock"):
            meta = repo_root / f"{entry_name}.json"
            try:
                meta.lstat()
            except FileNotFoundError:
                _rm_entry_nonposix(repo_root / entry_name)
            else:
                raise ValueError("Refusing to delete published repository snapshot")
        return
    try:
        if repo_root.name == "workspace-repo" and repo_root.parent.name == "artifacts":
            repo_fd = _open_repo_root_fd(repo_root.parent.parent, create=False)
        else:
            with pinned_directory(repo_root) as pinned_fd:
                if pinned_fd is None:
                    raise OSError("pinned directory descriptor unavailable")
                repo_fd = os.dup(pinned_fd)
    except FileNotFoundError:
        return
    try:
        with _lock_repo_fd(repo_fd):
            try:
                os.lstat(f"{entry_name}.json", dir_fd=repo_fd)
            except FileNotFoundError:
                _rm_entry_fd(repo_fd, entry_name)
            else:
                raise ValueError("Refusing to delete published repository snapshot")
    finally:
        os.close(repo_fd)


def _remove_uncommitted_repo_dir(
    repo_root: Path,
    dest: Path,
    *,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> None:
    _check_capture_controls(deadline, stop_requested)
    if dest.parent != repo_root:
        return
    if _HEX_HASH_RE.fullmatch(dest.name) is None:
        raise ValueError("Refusing to clean up non-commit repository cache entry")
    # Perform all lstat/lock/unlink checks inside the bounded fd-pinned subprocess so STOP/deadline
    # cancels promptly, ancestor symlink swaps fail closed, and helper errors propagate.
    ok, _, _, err = _run_bounded_repo_helper(
        _CLEANUP_REPO_CLI_SNIPPET,
        [str(repo_root), dest.name],
        max_out_bytes=1024,
        deadline=deadline,
        stop_requested=stop_requested,
    )
    if not ok:
        raise OSError(err or "failed to remove uncommitted repository snapshot directory")


def _precheck_repo_tree(
    workspace_dir: Path,
    commit: str,
    *,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> str | None:
    ok, tree_out, truncated, err = _run_git(
        workspace_dir,
        ["ls-tree", "-rlz", commit],
        max_bytes=4 << 20,
        deadline=deadline,
        stop_requested=stop_requested,
    )
    if not ok:
        return f"git ls-tree failed: {err}"[:256]
    if truncated:
        return "repository tree inventory exceeds bounded snapshot limit"
    count = 0
    total_bytes = 0
    for entry in tree_out.split("\0"):
        if not entry or "\t" not in entry:
            continue
        header, raw_name = entry.split("\t", 1)
        parts = header.split()
        if len(parts) < 4:
            continue
        mode, kind, _, raw_size = parts[0], parts[1], parts[2], parts[3]
        if mode in ("100644", "100755") and kind == "blob" and ".git" not in raw_name.lower().split("/"):
            count += 1
            try:
                total_bytes += int(raw_size)
            except ValueError:
                continue
            if count > _MAX_REPO_VIEW_FILES or total_bytes > _MAX_REPO_VIEW_BYTES:
                return f"repository exceeds read-only snapshot limit ({count} files, {total_bytes} bytes)"
    return None


def _drain_process_posix(
    process: subprocess.Popen[bytes],
    max_out_bytes: int,
    step_deadline: float,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[bytes, bytes, bool, str | None]:
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("Subprocess pipes unavailable for POSIX repo helper drain")
    out_fd, err_fd = process.stdout.fileno(), process.stderr.fileno()
    os.set_blocking(out_fd, False)
    os.set_blocking(err_fd, False)
    sel = selectors.DefaultSelector()
    sel.register(out_fd, selectors.EVENT_READ, "out")
    sel.register(err_fd, selectors.EVENT_READ, "err")
    out_buf, err_buf = bytearray(), bytearray()
    truncated = False
    io_err: str | None = None
    drain_deadline: float | None = None
    try:
        while True:
            _check_capture_controls(deadline, stop_requested)
            now = time.monotonic()
            exited = process.poll() is not None
            if exited and drain_deadline is None:
                drain_deadline = min(now + _READER_JOIN_TIMEOUT, step_deadline)
            if not exited and now >= step_deadline:
                _kill_git_proc(process)
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.wait(timeout=_READER_JOIN_TIMEOUT)
                _check_capture_controls(deadline, stop_requested)
                msg = f"repository snapshot timed out ({io_err})" if io_err else "repository snapshot timed out"
                return bytes(out_buf), bytes(err_buf), truncated, msg
            if exited and not sel.get_map():
                break
            if exited and drain_deadline is not None and now >= drain_deadline:
                _kill_git_proc(process)
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.wait(timeout=_READER_JOIN_TIMEOUT)
                _check_capture_controls(deadline, stop_requested)
                msg = f"repository snapshot reader timed out ({io_err})" if io_err else "repository snapshot reader timed out"
                return bytes(out_buf), bytes(err_buf), truncated, msg
            wait_cap = min(step_deadline, drain_deadline) if drain_deadline is not None else step_deadline
            timeout = max(0.0, min(0.05, wait_cap - now))
            if not sel.get_map():
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=timeout)
                continue
            for key, _ in sel.select(timeout=timeout):
                try:
                    chunk = os.read(key.fd, 65536)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError as exc:
                    sel.unregister(key.fd)
                    if io_err is None:
                        io_err = f"repository snapshot pipe read error: {exc}"[:256]
                    continue
                if not chunk:
                    sel.unregister(key.fd)
                    continue
                if key.data == "out":
                    if len(out_buf) + len(chunk) > max_out_bytes:
                        out_buf.extend(chunk[: max(0, max_out_bytes - len(out_buf))])
                        truncated = True
                        _kill_git_proc(process)
                        return bytes(out_buf), bytes(err_buf), True, io_err
                    out_buf.extend(chunk)
                elif len(err_buf) < 8192:
                    err_buf.extend(chunk[: 8192 - len(err_buf)])
    finally:
        sel.close()
        with suppress(OSError):
            process.stdout.close()
        with suppress(OSError):
            process.stderr.close()
    return bytes(out_buf), bytes(err_buf), truncated, io_err


_WINDOWS_GATE_BOOTSTRAP = (
    "import sys\n"
    "if sys.stdin.read(1) != '1':\n"
    "    raise SystemExit(1)\n"
    "import_root = sys.argv.pop(1)\n"
    "import site\n"
    "site.main()\n"
    "sys.path.insert(0, import_root)\n"
    "code = sys.argv.pop(1)\n"
    "exec(compile(code, '<ergora-repo-helper>', 'exec'), {'__name__': '__main__'})\n"
)


def _capture_drain(
    stream: Any,
    limit: int,
    process: subprocess.Popen[bytes],
    out_slot: list[tuple[bytes, bool]],
    err_slot: list[str],
    *,
    kill_on_limit: bool,
) -> None:
    try:
        out_slot.append(_drain_bounded(stream, limit, process, kill_on_limit=kill_on_limit))
    except BaseException as exc:
        err_slot.append(f"{type(exc).__name__}: {exc}"[:256])


def _run_bounded_repo_helper_windows(
    snippet: str,
    args: list[str],
    env: dict[str, str],
    *,
    max_out_bytes: int,
    step_deadline: float,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
    safe_cwd: Path | None = None,
) -> tuple[bool, bytes, bool, str]:
    """Windows Job-owned, -I -S stdin-gated bounded PIPE helper runner (zero pre-Job imports)."""
    from contextlib import nullcontext

    if sys.platform == "win32":
        from ergora.runtime import windows_job

        job_ctx: Any = windows_job.Job()
    else:
        job_ctx = nullcontext(None)
    # -I ignores all PYTHON* env vars (PYTHONWARNINGS/PYTHONPATH/etc.) and -S suppresses site hooks
    # until the parent assigns the Windows Job and releases the stdin gate.
    cmd = [sys.executable, "-I", "-S", "-c", _WINDOWS_GATE_BOOTSTRAP, str(IMPORT_ROOT), snippet, *args]
    out_res: list[tuple[bytes, bool]] = []
    err_res: list[tuple[bytes, bool]] = []
    drain_errors: list[str] = []
    timed_out = False
    reader_timed_out = False
    returncode: int | None = None
    process: subprocess.Popen[bytes] | None = None
    t_out: threading.Thread | None = None
    t_err: threading.Thread | None = None
    started_threads: list[threading.Thread] = []
    try:
        with job_ctx as job:
            process = subprocess.Popen(
                cmd,
                cwd=str(safe_cwd if (safe_cwd is not None and safe_cwd.is_dir()) else IMPORT_ROOT),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if process.stdin is None or process.stdout is None or process.stderr is None:
                raise RuntimeError("Subprocess pipes unavailable for Windows repo helper")
            try:
                # Assign to Windows Job BEFORE releasing the stdin gate so zero descendants escape.
                if job is not None:
                    job.assign(process.pid)
                t_out = threading.Thread(
                    target=_capture_drain,
                    args=(process.stdout, max_out_bytes, process, out_res, drain_errors),
                    kwargs={"kill_on_limit": True},
                    daemon=True,
                )
                t_err = threading.Thread(
                    target=_capture_drain,
                    args=(process.stderr, _MAX_HELPER_ERR_BYTES, process, err_res, drain_errors),
                    kwargs={"kill_on_limit": True},
                    daemon=True,
                )
                t_out.start()
                started_threads.append(t_out)
                t_err.start()
                started_threads.append(t_err)
                with suppress(OSError):
                    process.stdin.write(b"1")
                    process.stdin.close()
                while process.poll() is None:
                    _check_capture_controls(deadline, stop_requested)
                    remaining_step = step_deadline - time.monotonic()
                    if remaining_step <= 0.0:
                        timed_out = True
                        _kill_git_proc(process)
                        break
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=min(0.05, remaining_step))
                if not timed_out and time.monotonic() >= step_deadline:
                    timed_out = True
                join_deadline = min(time.monotonic() + _READER_JOIN_TIMEOUT, step_deadline)
                while (t_out.is_alive() or t_err.is_alive()) and time.monotonic() < join_deadline:
                    _check_capture_controls(deadline, stop_requested)
                    t_out.join(timeout=0.05)
                    t_err.join(timeout=0.05)
                if t_out.is_alive() or t_err.is_alive():
                    reader_timed_out = True
                elif not timed_out and time.monotonic() >= step_deadline:
                    timed_out = True
            except BaseException:
                _kill_git_proc(process)
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.wait(timeout=_READER_JOIN_TIMEOUT)
                raise
            finally:
                with suppress(OSError):
                    process.stdin.close()
                if process.poll() is None:
                    _kill_git_proc(process)
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.wait(timeout=_READER_JOIN_TIMEOUT)
                returncode = process.returncode
    finally:
        # Job.__exit__ terminates the entire tree and closes inherited pipe writers, unblocking readers cleanly.
        for thread in started_threads:
            thread.join(timeout=_READER_JOIN_TIMEOUT)
        if process is not None:
            if process.stdout is not None and (t_out is None or not t_out.is_alive()):
                with suppress(OSError):
                    process.stdout.close()
            if process.stderr is not None and (t_err is None or not t_err.is_alive()):
                with suppress(OSError):
                    process.stderr.close()
    _check_capture_controls(deadline, stop_requested)
    raw_out, truncated = out_res[0] if out_res else (b"", False)
    raw_err, err_truncated = err_res[0] if err_res else (b"", False)
    if timed_out:
        return False, b"", truncated, "repository snapshot timed out"
    if reader_timed_out:
        return False, b"", truncated, "repository snapshot reader timed out"
    if drain_errors or len(out_res) != 1 or len(err_res) != 1:
        detail_err = drain_errors[0] if drain_errors else "incomplete pipe drain"
        return False, b"", truncated, f"repository snapshot pipe reader failed: {detail_err}"[:256]
    if err_truncated:
        return False, b"", truncated, "repository snapshot stderr exceeds limit"
    if truncated:
        return False, b"", True, "repository view metadata exceeds 2 MiB limit"
    if returncode != 0:
        detail = raw_err.decode("utf-8", errors="replace").strip().splitlines()
        return False, b"", False, (detail[-1] if detail else f"snapshot exited {returncode}")[:256]
    return True, raw_out, False, ""


_POSIX_ISOLATED_BOOTSTRAP = (
    "import sys\n"
    "import_root = sys.argv.pop(1)\n"
    "import site\n"
    "site.main()\n"
    "sys.path.insert(0, import_root)\n"
    "code = sys.argv.pop(1)\n"
    "exec(compile(code, '<ergora-repo-helper>', 'exec'), {'__name__': '__main__'})\n"
)


def _sanitized_repo_helper_env() -> dict[str, str]:
    """Minimal allowlisted env for internal repo helper subprocesses (no credentials, loader vars, or PYTHON* vars)."""
    keys = (
        "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TEMP", "TMP",
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "OS",
    )
    env = {key: value for key in keys if (value := os.environ.get(key))}
    if "PATH" in env:
        env["PATH"] = _sanitize_abs_path_env(env["PATH"])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HOME"] = os.devnull
    return env


def _run_bounded_repo_helper(
    snippet: str,
    args: list[str],
    *,
    max_out_bytes: int,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
    safe_cwd: Path | None = None,
) -> tuple[bool, bytes, bool, str]:
    _check_capture_controls(deadline, stop_requested)
    env = _sanitized_repo_helper_env()
    cwd_path = safe_cwd if (safe_cwd is not None and safe_cwd.is_dir()) else IMPORT_ROOT
    step_deadline = time.monotonic() + _REPO_VIEW_TIMEOUT_SECONDS
    if deadline is not None:
        step_deadline = min(step_deadline, deadline)
    if os.name != "posix":
        return _run_bounded_repo_helper_windows(
            snippet, args, env, max_out_bytes=max_out_bytes, step_deadline=step_deadline,
            deadline=deadline, stop_requested=stop_requested, safe_cwd=cwd_path,
        )
    # -I -S prevents candidate-cwd module shadowing, user site hooks, and PYTHON* env injection.
    cmd = [sys.executable, "-I", "-S", "-c", _POSIX_ISOLATED_BOOTSTRAP, str(IMPORT_ROOT), snippet, *args]
    process: subprocess.Popen[bytes] = subprocess.Popen(
        cmd,
        cwd=str(cwd_path),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("Subprocess pipes unavailable for POSIX repo helper")
    try:
        raw_out, raw_err, truncated, drain_err = _drain_process_posix(
            process, max_out_bytes, step_deadline, deadline, stop_requested,
        )
    except BaseException:
        _kill_git_proc(process)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=_READER_JOIN_TIMEOUT)
        raise
    finally:
        if process.poll() is None:
            _kill_git_proc(process)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=_READER_JOIN_TIMEOUT)
    _check_capture_controls(deadline, stop_requested)
    if drain_err is not None:
        return False, b"", truncated, drain_err
    if truncated:
        return False, b"", True, "repository view metadata exceeds 2 MiB limit"
    if process.returncode != 0:
        detail = raw_err.decode("utf-8", errors="replace").strip().splitlines()
        return False, b"", False, (detail[-1] if detail else f"snapshot exited {process.returncode}")[:256]
    return True, raw_out, False, ""


def _parse_freeze_helper_output(raw_out: bytes) -> tuple[str | None, bool]:
    try:
        text = raw_out.decode("ascii").strip()
    except UnicodeDecodeError:
        return None, False
    if text == "MISS":
        return None, True
    if text.startswith("HIT:"):
        sha = text[4:]
        if _SHA256_RE.fullmatch(sha) is not None:
            return sha, False
    return None, False


def _freeze_workspace_repo_view(
    run_dir: Path,
    workspace_dir: Path,
    commit: str | None,
    *,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[dict[str, str] | None, str | None]:
    """Materialize or verify a locked, deduplicated read-only Git repo view at commit."""
    _check_capture_controls(deadline, stop_requested)
    if not isinstance(commit, str) or _HEX_HASH_RE.fullmatch(commit) is None:
        return None, None
    try:
        # Step 1: Verify any already-published snapshot independently of live workspace health or
        # materialization margin so sealed cache hits remain available under tight deadlines.
        ok, raw_out, _, err = _run_bounded_repo_helper(
            _FREEZE_REPO_CLI_SNIPPET,
            ["--check-only", str(run_dir), str(workspace_dir), commit],
            max_out_bytes=128,
            deadline=deadline,
            stop_requested=stop_requested,
        )
        if not ok:
            return None, err or "existing repository snapshot failed verification"
        sha, is_miss = _parse_freeze_helper_output(raw_out)
        if sha is not None:
            return {"commit": commit, "sha256": sha}, None
        if not is_miss:
            return None, "repository snapshot verification returned malformed output"

        # Step 2 (cache miss only): precheck live tree size, verify remaining wall margin, materialize.
        precheck_err = _precheck_repo_tree(workspace_dir, commit, deadline=deadline, stop_requested=stop_requested)
        if precheck_err is not None:
            _check_capture_controls(deadline, stop_requested)
            return None, precheck_err
        _check_capture_controls(deadline, stop_requested)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise CaptureTimeoutError("Wall budget expired before read-only repository snapshot")
            if remaining <= 2.0:
                return None, "insufficient remaining wall deadline for read-only repository snapshot"
        ok, raw_out, _, err = _run_bounded_repo_helper(
            _FREEZE_REPO_CLI_SNIPPET,
            ["--materialize", str(run_dir), str(workspace_dir), commit],
            max_out_bytes=128,
            deadline=deadline,
            stop_requested=stop_requested,
        )
        if not ok:
            cleanup_err: str | None = None
            if err and "timed out" in err:
                repo_root = run_dir / "artifacts" / "workspace-repo"
                try:
                    _remove_uncommitted_repo_dir(
                        repo_root, repo_root / commit, deadline=deadline, stop_requested=stop_requested,
                    )
                except (OSError, ValueError) as exc:
                    cleanup_err = str(exc)[:128]
            _check_capture_controls(deadline, stop_requested)
            base_err = err or "repository snapshot failed"
            return None, f"{base_err[:160]}; cleanup: {cleanup_err[:80]}"[:256] if cleanup_err else base_err
        sha, _ = _parse_freeze_helper_output(raw_out)
        if sha is not None:
            return {"commit": commit, "sha256": sha}, None
        return None, "repository snapshot returned malformed output"
    except (CaptureStoppedError, CaptureTimeoutError):
        raise
    except (OSError, ValueError) as error:
        _check_capture_controls(deadline, stop_requested)
        return None, str(error)[:256]


def capture_round_evidence(
    run_dir: Path,
    workspace: Path,
    request: CaptureRequest,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Capture host-verified git state, diffs, and dropped raw evidence as one sealed Task-MCP artifact."""
    _validate_capture_request_identity(request)
    verified_identity = verify_workspace_identity(
        workspace,
        request.expected_identity,
        check_git_root=True,
        deadline=request.deadline,
        stop_requested=request.stop_requested,
    )
    resolved_ws = Path(verified_identity["path"])
    git_kw = {"deadline": request.deadline, "stop_requested": request.stop_requested}

    end_head = git_head(resolved_ws, **git_kw)
    if request.round_start_head is not None and end_head is None:
        raise ValueError("Workspace git rev-parse HEAD failed after round execution")
    status_ok, status_short, _, status_err = _run_git(
        resolved_ws, ["status", "--short", "--untracked-files=all"], max_bytes=65536, **git_kw,
    )
    if not status_ok:
        raise ValueError(f"Workspace git status observation failed: {status_err}")

    git_errors: list[str] = []

    def _git_text(args: list[str], *, limit: int = MAX_DIFF_BYTES, required: bool = False) -> tuple[str, bool]:
        ok, out, trunc, err = _run_git(resolved_ws, args, max_bytes=limit, **git_kw)
        if not ok:
            if required:
                raise ValueError(f"Workspace git {' '.join(args[:2])} failed: {err}")
            git_errors.append(f"git {' '.join(args[:2])}: {err}")
            return "", False
        return out, trunc

    if request.round_start_head is not None:
        round_log = _git_text(["log", "--no-textconv", "--oneline", f"{request.round_start_head}..HEAD"], limit=32768)[0] if end_head else ""
        round_stat = _git_text(["diff", "--no-ext-diff", "--no-textconv", "--stat", request.round_start_head], limit=32768)[0]
        round_diff = _git_text(["diff", "--no-ext-diff", "--no-textconv", "-U12", request.round_start_head], limit=MAX_DIFF_BYTES, required=True)
    elif end_head is not None:
        empty_tree = _empty_tree_hash(resolved_ws, **git_kw)
        round_log = _git_text(["log", "--no-textconv", "--oneline", "HEAD"], limit=32768)[0]
        round_stat = _git_text(["diff", "--no-ext-diff", "--no-textconv", "--stat", empty_tree], limit=32768)[0]
        round_diff = _git_text(["diff", "--no-ext-diff", "--no-textconv", "-U12", empty_tree], limit=MAX_DIFF_BYTES, required=True)
    else:
        round_log, round_stat, round_diff = "", "", ("", False)
    base_log = _git_text(["log", "--no-textconv", "--oneline", f"{request.baseline_head}..HEAD"], limit=32768)[0] if request.baseline_head and end_head else ""
    base_stat = _git_text(["diff", "--no-ext-diff", "--no-textconv", "--stat", request.baseline_head], limit=32768)[0] if request.baseline_head else ""
    base_diff = (
        _git_text(["diff", "--no-ext-diff", "--no-textconv", "-U6", request.baseline_head], limit=MAX_DIFF_BYTES)
        if request.baseline_head and request.baseline_head != request.round_start_head
        else ("", False)
    )
    dropped = _collect_drop_files(
        request.evidence_drop_dir, expected_identity=request.expected_drop_identity, **git_kw,
    )

    base_receipt: dict[str, Any] = {
        "round": request.round_num,
        "instance": request.instance,
        "agent_run_id": request.agent_run_id,
        "workspace_dir": str(resolved_ws),
        "workspace_identity": verified_identity,
        "baseline_head": request.baseline_head,
        "round_start_head": request.round_start_head,
        "round_end_head": end_head,
        "git_status_ok": True,
        "git_observations_ok": not git_errors,
        "git_errors": [],
        "git_status_short": [],
        "round_commits": [],
        "commits_since_baseline": [],
        "round_diff_stat": "",
        "baseline_diff_stat": "",
        "captured_evidence_files": [],
    }
    acceptance_output: tuple[dict[str, Any], str, str] | None = None
    if request.acceptance_command is not None:
        if request.stop_requested is not None and request.stop_requested():
            raise CaptureStoppedError("Stopped before host acceptance_command execution")
        acceptance_output = _run_acceptance_command(
            run_dir,
            request.agent_run_id,
            resolved_ws,
            end_head,
            request.acceptance_command,
            deadline=request.deadline,
            stop_requested=request.stop_requested,
        )
        base_receipt["acceptance_check"] = acceptance_output[0]
        # Refresh post-command status with bounded grace; record failure so reviewers never see stale clean text.
        post_grace = time.monotonic() + _ACCEPTANCE_POST_GRACE_SECONDS
        try:
            post_ok, post_short, _, post_err = _run_git(
                resolved_ws,
                ["status", "--short", "--untracked-files=all"],
                max_bytes=65536,
                deadline=post_grace,
                stop_requested=request.stop_requested,
                sanitized_env=True,
            )
        except CaptureTimeoutError:
            post_ok, post_short, post_err = False, "", "post-acceptance git status timed out"
        base_receipt["post_acceptance_status_ok"] = post_ok
        if post_ok:
            status_short = post_short
        else:
            status_short = ""
            git_errors.append(f"post-acceptance git status failed: {post_err[:160]}")
            base_receipt["git_observations_ok"] = False
        if request.stop_requested is not None and request.stop_requested():
            raise CaptureStoppedError("Stopped after acceptance_command execution")
    else:
        _check_capture_controls(request.deadline, request.stop_requested)
    ws_repo_view: dict[str, Any] | None = None
    ws_repo_skipped: str | None = None
    if acceptance_output is not None and (
        acceptance_output[0].get("reason") == "wall_timeout"
        or (request.deadline is not None and time.monotonic() >= request.deadline)
    ):
        ws_repo_skipped = "wall_timeout"
    else:
        try:
            ws_repo_view, ws_repo_skipped = _freeze_workspace_repo_view(
                run_dir, resolved_ws, end_head, deadline=request.deadline, stop_requested=request.stop_requested,
            )
        except CaptureTimeoutError:
            if acceptance_output is not None:
                ws_repo_skipped = "wall_timeout"
            else:
                raise
    if ws_repo_view is not None:
        base_receipt["workspace_repo_view"] = ws_repo_view
    elif ws_repo_skipped is not None:
        base_receipt["workspace_repo_view_skipped"] = ws_repo_skipped
    receipt, inventory_paths, worst_inventory = _fit_receipt_to_budget(
        request,
        base_receipt,
        raw_git_errors=git_errors,
        raw_status_lines=[line for line in status_short.splitlines() if line.strip()],
        raw_round_commits=[line for line in round_log.splitlines() if line.strip()],
        raw_base_commits=[line for line in base_log.splitlines() if line.strip()],
        raw_round_stat=round_stat.strip(),
        raw_base_stat=base_stat.strip(),
        dropped=dropped,
    )
    header_reserve = (
        len(_format_capture_header(request, {**receipt, "captured_evidence_files": worst_inventory}).encode("utf-8"))
        + 1
    )
    body_sections, inventory = _build_body_sections(
        body_budget=MAX_WORKSPACE_ARTIFACT_BYTES - header_reserve,
        round_start_head=request.round_start_head,
        baseline_head=request.baseline_head,
        round_diff=round_diff,
        base_diff=base_diff,
        dropped=dropped,
        inventory_paths=inventory_paths,
        acceptance_output=acceptance_output,
    )
    receipt["captured_evidence_files"] = inventory
    markdown = _format_capture_header(request, receipt) + "".join(body_sections) + "\n"
    seal_request = request
    if acceptance_output is not None:
        if request.stop_requested is not None and request.stop_requested():
            raise CaptureStoppedError("Stopped before sealing workspace capture")
        seal_request = replace(request, deadline=None)
    else:
        _check_capture_controls(request.deadline, request.stop_requested)
    return _register_workspace_capture(
        run_dir, seal_request, markdown, receipt, allow_finish_on_deadline=(acceptance_output is not None),
    )


def _read_capture_sidecar(root: Path, agent_run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    sidecar = f"ws-{agent_run_id}.receipt.json"
    with fixed_file(root, sidecar, "Workspace capture receipt") as (stream, details):
        if os.name == "posix" and details.st_mode & 0o222:
            raise ValueError(f"Workspace capture receipt {sidecar} must be read-only")
        if details.st_size > _MAX_RECEIPT_SIDECAR_BYTES:
            raise ValueError(f"Workspace capture receipt {sidecar} exceeds byte limit")
        raw = stream.read(_MAX_RECEIPT_SIDECAR_BYTES + 1)
    if len(raw) > _MAX_RECEIPT_SIDECAR_BYTES:
        raise ValueError(f"Workspace capture receipt {sidecar} exceeds byte limit")
    parsed = parse_json(raw.decode("utf-8"), "Workspace capture receipt", finite=True, bounded=True)
    if not isinstance(parsed, dict) or type(parsed.get("schema_version")) is not int or parsed.get("schema_version") != 1:
        raise ValueError("Workspace capture receipt has invalid schema version")
    receipt, artifact = parsed.get("receipt"), parsed.get("artifact")
    if not isinstance(receipt, dict) or not isinstance(artifact, dict):
        raise ValueError("Workspace capture receipt is missing receipt or artifact entry")
    return receipt, artifact


def _verify_and_extract_embedded_receipt(root: Path, locator: str, expected_sha256: str, expected_size: int) -> dict[str, Any]:
    """Hash the sealed Markdown and extract its embedded receipt from ONE fixed_file open."""
    hasher = hashlib.sha256()
    head = bytearray()
    total = 0
    with fixed_file(root, locator, "Workspace artifact") as (stream, details):
        if os.name == "posix" and details.st_mode & 0o222:
            raise ValueError(f"Sealed workspace artifact {locator} must be read-only")
        while chunk := stream.read(65536):
            total += len(chunk)
            if total > MAX_WORKSPACE_ARTIFACT_BYTES:
                raise ValueError("Sealed workspace artifact exceeds maximum byte limit")
            hasher.update(chunk)
            if len(head) < _MAX_RECEIPT_SIDECAR_BYTES:
                head.extend(chunk[: _MAX_RECEIPT_SIDECAR_BYTES - len(head)])
    if total != expected_size or hasher.hexdigest() != expected_sha256:
        raise ValueError("Sealed workspace artifact digest or size differs from verified handle")
    return _extract_embedded_receipt_from_head(bytes(head))


def load_verified_round_capture(
    run_dir: Path,
    *,
    instance: str,
    agent_run_id: str,
    expected_round: int | None = None,
    expected_workspace_dir: str | None = None,
    expected_start_head: Any = _UNSET,
    expected_artifact_sha256: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read and cryptographically verify a host-sealed workspace capture sidecar and artifact."""
    if _RUN_ID_RE.fullmatch(agent_run_id) is None:
        raise ValueError(f"Invalid agent run ID for workspace capture: {agent_run_id!r}")
    staging = run_dir / "artifacts"
    root = staging / "workspace"
    receipt, artifact = _read_capture_sidecar(root, agent_run_id)
    uri, size, handle = workflow_definitions.validate_workspace_artifact_entry(artifact)
    checks = (
        artifact["instance"] == instance,
        artifact["run_id"] == agent_run_id,
        expected_round is None or artifact["round"] == expected_round,
        expected_artifact_sha256 is None or artifact["sha256"] == expected_artifact_sha256,
        receipt.get("instance") == instance,
        receipt.get("agent_run_id") == agent_run_id,
        type(receipt.get("round")) is int and receipt.get("round") == artifact["round"],
        receipt.get("artifact_uri") == uri,
        receipt.get("artifact_sha256") == artifact["sha256"],
        type(receipt.get("artifact_size")) is int and receipt.get("artifact_size") == size,
        receipt.get("git_status_ok") is True,
        expected_workspace_dir is None or receipt.get("workspace_dir") == expected_workspace_dir,
        "round_start_head" in receipt,
        receipt.get("round_start_head") is None or isinstance(receipt.get("round_start_head"), str),
        expected_start_head is _UNSET or (
            "round_start_head" in receipt
            and type(receipt["round_start_head"]) is type(expected_start_head)
            and receipt["round_start_head"] == expected_start_head
        ),
    )
    if not all(checks):
        raise ValueError("Workspace capture receipt differs from its reserved attempt or sealed artifact")
    if size > MAX_WORKSPACE_ARTIFACT_BYTES or handle.get("size_bytes", 0) > MAX_WORKSPACE_ARTIFACT_BYTES:
        raise ValueError("Sealed workspace artifact exceeds maximum byte limit")
    LocalReadOnlyArtifactStore().verify(handle, grant_root=root, block_table_dir=staging / "blocks", verify_all_blocks=True)
    embedded = _verify_and_extract_embedded_receipt(root, handle["locator"], artifact["sha256"], size)
    expected_embedded = {key: value for key, value in receipt.items() if key not in _SELF_REF_RECEIPT_KEYS}
    if canonical_json_bytes(embedded) != canonical_json_bytes(expected_embedded):
        raise ValueError("Workspace capture sidecar disagrees with the sealed artifact receipt")
    return receipt, artifact


def _read_leader_record(run_output: Path, filename: str) -> dict[str, Any] | None:
    if not os.path.lexists(run_output / filename):
        return None
    with fixed_file(run_output, filename, "Workspace process lifecycle") as (stream, details):
        if details.st_size > 8192:
            raise ValueError(f"Oversized process lifecycle record: {filename}")
        data = parse_json(stream.read(8193).decode("utf-8"), "Workspace process lifecycle", finite=True, bounded=True)
    return data if isinstance(data, dict) else None


def _check_writer_process_terminated(state: State, project_id: str, agent_run_id: str) -> tuple[bool, str]:
    run_output = state.root / "runs" / agent_run_id
    try:
        leader_rec = _read_leader_record(run_output, "process-leader.json") if run_output.is_dir() else None
    except (OSError, ValueError) as error:
        return False, f"Could not inspect workspace writer process identity: {error}"
    if leader_rec is not None:
        return processes.terminate_and_confirm_leader(
            leader_rec.get("leader") or {},
            pgid=leader_rec.get("pgid"),
            env_marker=agent_run_id.encode("ascii"),
        )
    if not agent_sources.run_id_exists(state, agent_run_id):
        return True, "No native workspace run record created"
    try:
        meta = agent_sources.record(state, project_id, agent_run_id)
        status = meta.get("status") if isinstance(meta, dict) else None
    except (OSError, ValueError) as error:
        return False, f"Could not inspect native workspace run record for {agent_run_id}: {error}"
    if status not in _TERMINAL_NATIVE_STATUSES:
        return False, f"Workspace writer {agent_run_id} has non-terminal status={status!r} without durable process identity"
    return True, f"Workspace writer {agent_run_id} ended in terminal status={status!r}"


def _reconcile_acceptance_leader_file(path: Path) -> tuple[bool, str]:
    if not os.path.lexists(path):
        return True, ""
    try:
        leader_rec = _read_leader_record(path.parent, path.name)
    except (OSError, ValueError) as error:
        return False, f"Could not inspect acceptance_command process identity ({path.name}): {error}"
    if not isinstance(leader_rec, dict) or not isinstance(leader_rec.get("leader"), dict):
        return False, f"Malformed acceptance_command leader record: {path.name}"
    marker_raw = leader_rec.get("marker")
    if not isinstance(marker_raw, str) or not marker_raw.strip():
        return False, f"Malformed acceptance_command leader record (missing marker): {path.name}"
    marker = marker_raw.strip()
    marker_bytes = marker.encode("ascii", errors="ignore")
    if not marker_bytes:
        return False, f"Malformed acceptance_command leader record (invalid marker): {path.name}"
    leader = leader_rec["leader"]
    ok, detail = processes.terminate_and_confirm_leader(
        leader, pgid=leader_rec.get("pgid"), env_marker=marker_bytes,
    )
    if not ok:
        return False, detail
    if sys.platform == "linux":
        # Never signal raw saved PGID after generation-aware confirmation (protects against PGID reuse/reboot).
        recorded_boot = leader.get("boot_id")
        try:
            current_boot: str | None = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        except OSError:
            return False, f"Could not read host boot_id while reconciling {path.name}"
        rebooted = isinstance(recorded_boot, str) and recorded_boot != current_boot
        if not rebooted:
            raw_start = leader.get("start_ticks")
            min_start = int(raw_start) if (isinstance(raw_start, int) or (isinstance(raw_start, str) and raw_start.isdigit())) else None
            if not _terminate_and_confirm_marker_descendants(marker, min_starttime=min_start):
                return False, f"Acceptance subprocess descendants unconfirmed for {path.name}"
    with suppress(OSError):
        path.unlink(missing_ok=True)
    return True, detail


def _verified_owned_scratch_dir(
    scratch_parent: Path, entry: Any, *, expected_prefix: str,
) -> tuple[bool, Path | None, str]:
    if not isinstance(entry, dict):
        return False, None, "missing directory identity entry"
    raw_path = entry.get("path")
    name = entry.get("name")
    if not isinstance(raw_path, str) or not raw_path or not isinstance(name, str) or not name.startswith(expected_prefix):
        return False, None, f"unexpected directory name {name!r}"
    if "/" in name or "\\" in name or name in (".", ".."):
        return False, None, f"unsafe directory name {name!r}"
    candidate = scratch_parent / name
    if Path(raw_path) != candidate:
        return False, None, f"path {raw_path!r} outside run-owned scratch parent {scratch_parent}"
    if not os.path.lexists(candidate):
        return True, candidate, ""
    if is_link(candidate):
        return False, None, f"refusing symlink cleanup target: {candidate}"
    if os.name == "posix":
        st = candidate.lstat()
        if not stat.S_ISDIR(st.st_mode):
            return False, None, f"refusing non-directory cleanup target: {candidate}"
        rec_dev, rec_ino = entry.get("st_dev"), entry.get("st_ino")
        if (rec_dev is not None or rec_ino is not None) and (
            type(rec_dev) is not int or type(rec_ino) is not int or (st.st_dev, st.st_ino) != (rec_dev, rec_ino)
        ):
            return False, None, f"directory identity changed before cleanup: {candidate}"
    return True, candidate, ""


def _reconcile_acceptance_materialization_file(run_dir: Path, path: Path) -> tuple[bool, str]:
    if not os.path.lexists(path):
        return True, ""
    prefix, suffix = "accept-", ".materialization.json"
    if not (path.name.startswith(prefix) and path.name.endswith(suffix)):
        return False, f"Unexpected acceptance materialization record name: {path.name}"
    expected_aid = path.name[len(prefix) : -len(suffix)]
    try:
        rec = _read_leader_record(path.parent, path.name)
    except (OSError, ValueError) as error:
        return False, f"Could not inspect acceptance_command materialization record ({path.name}): {error}"
    if not isinstance(rec, dict) or rec.get("agent_run_id") != expected_aid:
        return False, f"Malformed or mismatched acceptance_command materialization record: {path.name}"
    scratch_parent = (run_dir / "artifacts" / "workspace-scratch").resolve()
    if rec.get("parent_dir") != str(scratch_parent):
        return False, f"Refusing acceptance materialization outside run-owned scratch root: {rec.get('parent_dir')!r}"
    targets: list[Path] = []
    for key, dir_prefix in (("materialization", f"mat-{expected_aid}-"), ("scratch", f"scratch-{expected_aid}-")):
        ok_entry, candidate, err = _verified_owned_scratch_dir(
            scratch_parent, rec.get(key), expected_prefix=dir_prefix,
        )
        if not ok_entry or candidate is None:
            return False, f"Refusing unsafe acceptance cleanup target ({path.name}, {key}): {err}"
        targets.append(candidate)
    for target in targets:
        if not _remove_materialized_dir(target):
            return False, f"Could not confirm removal of acceptance directory: {target}"
    with suppress(OSError):
        path.unlink(missing_ok=True)
    return True, ""


def _reconcile_acceptance_leader(run_dir: Path, agent_run_id: str) -> tuple[bool, str]:
    ok, detail = _reconcile_acceptance_leader_file(_acceptance_leader_path(run_dir, agent_run_id))
    if not ok:
        return False, detail
    return _reconcile_acceptance_materialization_file(run_dir, _acceptance_materialization_path(run_dir, agent_run_id))


def has_pending_acceptance_artifacts(run_dir: Path) -> bool:
    """Return True if any unresolved acceptance leader or materialization record exists under run_dir."""
    ws_root = run_dir / "artifacts" / "workspace"
    if not ws_root.is_dir():
        return False
    return any(
        entry.name.startswith("accept-") and entry.name.endswith((".leader.json", ".materialization.json"))
        for entry in ws_root.iterdir()
    )


def reconcile_run_acceptance_artifacts(run_dir: Path) -> tuple[bool, str]:
    """Reconcile all outstanding acceptance leader and materialization records independently of in_flight."""
    ws_root = run_dir / "artifacts" / "workspace"
    if not ws_root.is_dir():
        return True, ""
    entries = sorted(ws_root.iterdir(), key=lambda p: p.name)
    for entry in entries:
        if entry.name.startswith("accept-") and entry.name.endswith(".leader.json"):
            ok, detail = _reconcile_acceptance_leader_file(entry)
            if not ok:
                return False, detail
    for entry in entries:
        if entry.name.startswith("accept-") and entry.name.endswith(".materialization.json"):
            ok, detail = _reconcile_acceptance_materialization_file(run_dir, entry)
            if not ok:
                return False, detail
    return True, ""


def reconcile_stopped_writer(state: State, run: dict[str, Any], entry: dict[str, Any]) -> tuple[bool, str]:
    """Confirm that a lost or stopping workspace writer and any acceptance subprocess have exited."""
    agent_run_id = str(entry.get("agent_run_id") or "")
    if entry.get("used_custom_runner"):
        return False, f"Custom workspace runner attempt {agent_run_id} termination is unconfirmed"
    if _RUN_ID_RE.fullmatch(agent_run_id) is None:
        return False, "Workspace attempt lacks a valid agent_run_id"
    project_id = str(run.get("project") or "")
    ok, detail = _check_writer_process_terminated(state, project_id, agent_run_id)
    if not ok:
        return False, detail
    run_id = str(run.get("run_id") or "")
    if run_id:
        acc_ok, acc_detail = _reconcile_acceptance_leader(state.root / "autopilot" / "runs" / run_id, agent_run_id)
        if not acc_ok:
            return False, acc_detail
    ws_dir = Path(entry["workspace_dir"]) if isinstance(entry.get("workspace_dir"), str) else (
        Path(run["config"]["workspace_dir"]) if (run.get("config") or {}).get("workspace_dir") else None
    )
    if not cleanup_workspace_scratch_dir(state.root / "runs" / f"{agent_run_id}.protocol", cwd=ws_dir):
        return False, f"Workspace writer {agent_run_id} scratch HOME cleanup is unconfirmed"
    return True, f"Workspace writer {agent_run_id} confirmed terminated and scratch cleaned"


def render_workspace_receipt_lines(receipt: dict[str, Any]) -> list[str]:
    """Render concise host-verified workspace summary lines for downstream reviewer prompts."""
    status_lines = receipt.get("git_status_short") or []
    commits = receipt.get("round_commits") or []
    files = receipt.get("captured_evidence_files") or []
    if receipt.get("git_status_ok") is True and receipt.get("post_acceptance_status_ok", True) is True:
        dirty_summary = ", ".join(status_lines[:10]) if status_lines else "(clean)"
    else:
        errors = "; ".join(str(item) for item in (receipt.get("git_errors") or ())[:3]) or "git status failed"
        dirty_summary = f"(UNVERIFIED — {errors})"
    lines = [
        f"  Host-Verified Workspace Receipt (round {receipt.get('round')}):",
        f"    HEAD: {receipt.get('round_start_head') or 'none'} -> {receipt.get('round_end_head') or 'none'} "
        f"(baseline={receipt.get('baseline_head') or 'none'})",
        f"    Round Commits ({len(commits)}): {'; '.join(commits[:8]) if commits else '(none)'}",
        f"    Dirty Tree ({len(status_lines)}): {dirty_summary}",
    ]
    if isinstance(receipt.get("acceptance_check"), dict):
        acc = receipt["acceptance_check"]
        lines.append(
            f"    Host Acceptance Command: passed={acc.get('passed')} reason={acc.get('reason')} "
            f"exit_code={acc.get('exit_code')} mutated={acc.get('mutated_workspace')}"
        )
    if stat_text := receipt.get("round_diff_stat"):
        lines.append("    Round Diff Stat: " + " | ".join(line.strip() for line in str(stat_text).splitlines()[-4:]))
    if files:
        file_summary = ", ".join(
            f"{item['path']} ({item['bytes']}B{', omitted' if item.get('included') is False else ''})"
            for item in files[:8]
        )
        lines.append(f"    Captured Raw Logs ({len(files)}): {file_summary}")
    lines.append(
        f"    Full Diff & Raw Evidence Artifact (read/grep via task-mcp): "
        f"uri={receipt['artifact_uri']} bytes={receipt['artifact_size']} sha256={receipt['artifact_sha256']}"
    )
    if isinstance(receipt.get("workspace_repo_view"), dict):
        rv = receipt["workspace_repo_view"]
        lines.append(
            f"    Frozen Candidate Repo View (read/grep via task-mcp repo/): "
            f"commit={rv.get('commit')} sha256={rv.get('sha256')}"
        )
    elif receipt.get("workspace_repo_view_skipped"):
        lines.append(f"    Frozen Candidate Repo View: UNAVAILABLE ({receipt['workspace_repo_view_skipped']})")
    return lines
