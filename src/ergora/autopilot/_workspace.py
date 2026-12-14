"""Controlled single-writer workspace admission, locking, and host-verified post-run evidence capture."""

from __future__ import annotations

import errno
import hashlib
import heapq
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
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from ergora._paths import IMPORT_ROOT
from ergora.agents.backend_adapters.antigravity import cleanup_workspace_scratch_dir
from ergora.agents.git_object_store import line_break_count
from ergora.autopilot import slice_metrics
from ergora.configuration import validation as contracts
from ergora.definitions import workflows as workflow_definitions
from ergora.evidence import agent_sources
from ergora.runtime import landlock, processes, windows_job
from ergora.storage.artifacts import DEFAULT_ARTIFACT_BLOCK_BYTES, LocalReadOnlyArtifactStore
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    fixed_directory,
    fixed_file,
    fsync_directory,
    is_link,
    make_publish_temp_name,
    parse_json,
    pinned_directory,
    publish_exclusive_at,
    read_regular_bytes,
    relative_path,
    write_atomic_bytes,
)
from ergora.storage.git import (
    isolated_git_context,
    offline_git_command,
    parse_diff,
    verify_ref_namespace_no_links,
    verify_worktree_git_dirs,
)
from ergora.storage.state import State, file_lock

if os.name == "posix":
    import fcntl

MAX_WORKSPACE_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_DIFF_BYTES = 1 * 1024 * 1024
MAX_EVIDENCE_FILES = 64
MAX_SINGLE_EVIDENCE_BYTES = 1 * 1024 * 1024
_EVIDENCE_HEAD_BYTES = 256 * 1024
_EVIDENCE_TAIL_BYTES = 512 * 1024
_SMALL_RECEIPT_MAX_BYTES = 64 * 1024
_BULK_EVIDENCE_MIN_BYTES = 256 * 1024
_MAX_RECEIPT_SIDECAR_BYTES = 256 * 1024
_MAX_ACCEPTANCE_OUTPUT_BYTES = 65_536
_MAX_ACCEPTANCE_STATUS_LINES = 20
_MAX_WALK_ENTRIES = 2_048
_MAX_ENTRIES_PER_DIR = 128
_LOW_PRIORITY_EVIDENCE_EXTS = frozenset({
    ".py", ".sh", ".bash", ".zsh", ".rc", ".ps1", ".bat", ".cmd",
    ".status", ".exit", ".pid", ".bin", ".npy", ".npz", ".pt", ".pth",
    ".ckpt", ".pkl", ".gz", ".tar", ".zip", ".xz", ".zst",
})
_TEXT_EVIDENCE_EXTS = frozenset({
    ".log", ".txt", ".md", ".json", ".jsonl", ".csv", ".tsv",
    ".out", ".err", ".patch", ".diff", ".yaml", ".yml", ".xml",
})
_TIER0_EVIDENCE_TOKENS = frozenset({
    "receipt", "receipts", "job", "jobs", "terminal", "parity",
    "bench", "benchmark", "benchmarks", "test", "tests", "pytest", "unittest",
    "memory", "mem", "oom", "oracle", "metric", "metrics",
    "summary", "report", "result", "results", "verify", "verified", "verification",
    "baseline", "eval", "throughput", "latency", "mfu", "tps", "loss", "accuracy",
    "check", "checks", "audit", "compare", "comparison", "delta",
})
_EVIDENCE_TOKEN_RE = re.compile(r"[a-z0-9]+")
_GIT_TIMEOUT_SECONDS = 15.0
_READER_JOIN_TIMEOUT = 2.0
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_INSTANCE_SCHEMA = contracts.COMPOSITION_INPUT["properties"]["instance"]
_INSTANCE_PATH_RE = re.compile(_INSTANCE_SCHEMA["pattern"])
_INSTANCE_MAX_LEN = int(_INSTANCE_SCHEMA["maxLength"])
_HEX_HASH_RE = re.compile(r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
_COMMIT_ID_TOKEN_RE = re.compile(r"^[a-fA-F0-9]{7,64}$")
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


class NoSurvivingWork(Exception):
    """Interrupted writer left neither a clean candidate nor capturable evidence."""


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
    strip_commit_subjects: bool = False
    slice_policy: dict | None = None
    interrupted_status: str | None = None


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
    try:
        iso_ctx = isolated_git_context(workspace, sanitized_env=sanitized_env)
    except (OSError, ValueError) as error:
        return False, "", False, str(error)
    try:
        with iso_ctx as (_, env, base_cmd, _):
            command = [*base_cmd, *args]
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
    except (OSError, ValueError) as error:
        return False, "", False, str(error)
    if timed_out_err is not None:
        return False, "", False, f"git {args[0]}: {timed_out_err}"
    text_out = raw_out.decode("utf-8", errors="surrogateescape" if "-z" in args else "replace")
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


def validate_workspace_dir(
    raw: str | Path,
    *,
    state_root: Path | None = None,
    check_git_root: bool = True,
) -> Path:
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
    verify_workspace_identity(resolved, check_git_root=check_git_root)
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


def _read_bounded_stream(
    stream: Any,
    size: int,
    *,
    max_bytes: int = MAX_SINGLE_EVIDENCE_BYTES,
) -> tuple[str | bytes, int, bool]:
    effective_max = max(0, min(MAX_SINGLE_EVIDENCE_BYTES, max_bytes))
    if size <= effective_max:
        raw = stream.read(effective_max + 1)
        if len(raw) <= effective_max:
            try:
                return raw.decode("utf-8"), size, False
            except UnicodeDecodeError:
                return raw, size, False
        stream.seek(0)
    if effective_max >= MAX_SINGLE_EVIDENCE_BYTES:
        head_limit, tail_limit = _EVIDENCE_HEAD_BYTES, _EVIDENCE_TAIL_BYTES
    else:
        avail = max(0, effective_max - 128)
        head_limit = avail // 3
        tail_limit = max(0, avail - head_limit)
    head = stream.read(head_limit) if head_limit > 0 else b""
    if tail_limit > 0:
        stream.seek(max(len(head), size - tail_limit))
        tail = stream.read(tail_limit)
    else:
        tail = b""
    omitted = max(0, size - len(head) - len(tail))
    body = (
        f"{head.decode('utf-8', errors='replace')}\n\n"
        f"[... truncated {omitted} bytes of {size} total ...]\n\n"
        f"{tail.decode('utf-8', errors='replace')}"
    )
    return body, size, True


@dataclass(frozen=True)
class _DiscoveredDropFile:
    rel: str
    parts: tuple[str, ...]
    parent_dir: str
    size: int
    depth: int
    st_dev: int | None
    st_ino: int | None


@dataclass
class _DropCollection:
    files: list[tuple[str, str, int, bool]] = field(default_factory=list)
    binary: dict[str, bytes] = field(default_factory=dict)
    read_failures: int = 0
    limit_reached: bool = False
    visited: int = 0
    discovered_files: int = 0
    omitted_by_count: int = 0
    omitted_by_budget: int = 0
    discovery_incomplete: bool = False
    oversized_dirs: int = 0
    walk_exhausted: bool = False


def _file_tier(basename: str, size: int) -> int:
    if size > _BULK_EVIDENCE_MIN_BYTES:
        return 3
    ext = PurePosixPath(basename).suffix.lower()
    if ext in _LOW_PRIORITY_EVIDENCE_EXTS:
        return 3
    if size <= _SMALL_RECEIPT_MAX_BYTES:
        if ext in _TEXT_EVIDENCE_EXTS or not ext:
            tokens = _EVIDENCE_TOKEN_RE.findall(basename.lower())
            if any(tok in _TIER0_EVIDENCE_TOKENS for tok in tokens):
                return 0
            if ext in _TEXT_EVIDENCE_EXTS:
                return 1
        return 2
    return 2


def _select_drop_candidates(discovered: list[_DiscoveredDropFile]) -> tuple[list[_DiscoveredDropFile], int]:
    """Select up to MAX_EVIDENCE_FILES via priority-tiered, directory-fair round-robin."""
    by_tier: dict[int, list[_DiscoveredDropFile]] = {0: [], 1: [], 2: [], 3: []}
    for item in discovered:
        by_tier[_file_tier(item.parts[-1], item.size)].append(item)
    selected: list[_DiscoveredDropFile] = []
    for tier in (0, 1, 2, 3):
        if len(selected) >= MAX_EVIDENCE_FILES:
            break
        tier_items = by_tier[tier]
        if not tier_items:
            continue
        dir_buckets: dict[tuple[int, str], deque[_DiscoveredDropFile]] = {}
        for item in sorted(tier_items, key=lambda entry: entry.rel):
            key = (item.depth, item.parent_dir)
            dir_buckets.setdefault(key, deque()).append(item)
        dir_order = sorted(dir_buckets)
        while len(selected) < MAX_EVIDENCE_FILES:
            progressed = False
            for key in dir_order:
                bucket = dir_buckets[key]
                if not bucket:
                    continue
                selected.append(bucket.popleft())
                progressed = True
                if len(selected) >= MAX_EVIDENCE_FILES:
                    break
            if not progressed:
                break
    omitted_by_count = max(0, len(discovered) - len(selected))
    return selected, omitted_by_count


def _open_subdir_fd(root_fd: int, parts: tuple[str, ...]) -> int:
    """Open a nested directory relative to pinned root_fd using O_NOFOLLOW at every component."""
    cur_fd = root_fd
    opened: list[int] = []
    try:
        for part in parts:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
            opened.append(nxt)
            cur_fd = nxt
        for intermediate in opened[:-1]:
            with suppress(OSError):
                os.close(intermediate)
        return cur_fd
    except BaseException:
        for desc in reversed(opened):
            with suppress(OSError):
                os.close(desc)
        raise


def _verify_drop_file_identity(item: _DiscoveredDropFile, details: os.stat_result) -> None:
    if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
        raise ValueError("Workspace evidence requires ordinary regular files without hard links")
    if (details.st_dev, details.st_ino, details.st_size) != (item.st_dev, item.st_ino, item.size):
        raise ValueError("Workspace evidence file identity changed between discovery and read")


def _read_discovered_drop_file(
    root: Path,
    root_fd: int | None,
    item: _DiscoveredDropFile,
    *,
    max_bytes: int,
) -> tuple[str | bytes, int, bool]:
    """Reopen a discovered evidence file through the pinned root, verifying identity before reading."""
    def read_stable(stream: Any) -> tuple[str | bytes, int, bool]:
        before = os.fstat(stream.fileno())
        _verify_drop_file_identity(item, before)
        result = _read_bounded_stream(stream, item.size, max_bytes=max_bytes)
        after = os.fstat(stream.fileno())
        _verify_drop_file_identity(item, after)
        if (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("Workspace evidence changed during read")
        return result

    parts = item.parts
    if not parts:
        raise ValueError("Workspace evidence item requires a non-empty relative path")
    filename = parts[-1]
    if root_fd is not None and os.open in os.supports_dir_fd and os.name == "posix":
        dir_fd = root_fd
        owned_dir_fd = False
        try:
            if len(parts) > 1:
                dir_fd = _open_subdir_fd(root_fd, parts[:-1])
                owned_dir_fd = True
            file_fd = os.open(
                filename,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=dir_fd,
            )
        finally:
            if owned_dir_fd:
                with suppress(OSError):
                    os.close(dir_fd)
        with os.fdopen(file_fd, "rb", buffering=65_536) as stream:
            return read_stable(stream)
    with fixed_file(root, item.rel, "Workspace evidence") as (stream, _):
        return read_stable(stream)


def _scan_bounded_entries(
    directory: int | Path,
    dir_parts: tuple[str, ...],
    result: _DropCollection,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[list[str], list[_DiscoveredDropFile]]:
    subdirs: list[str] = []
    files: list[_DiscoveredDropFile] = []
    parent_dir = "/".join(dir_parts)
    prefix = f"{parent_dir}/" if parent_dir else ""
    depth = len(dir_parts)

    def checked_names(entries):
        for entry in entries:
            _check_capture_controls(deadline, stop_requested)
            yield entry

    try:
        with os.scandir(directory) as entries:
            # Prefer child directories so a file dump cannot hide the next
            # level. Break ties by name, independent of filesystem ordering.
            # Only sampled entries get a full metadata check.
            remaining = _MAX_WALK_ENTRIES - result.visited
            quota = min(_MAX_ENTRIES_PER_DIR, remaining)
            names = checked_names(entries)
            if not quota:
                if next(names, None) is not None:
                    result.walk_exhausted = result.discovery_incomplete = result.limit_reached = True
                return [], []
            sample = heapq.nsmallest(
                _MAX_ENTRIES_PER_DIR + 1, names,
                key=lambda entry: (not entry.is_dir(follow_symlinks=False), entry.name),
            )
            if len(sample) > _MAX_ENTRIES_PER_DIR:
                result.oversized_dirs += 1
            if len(sample) > quota:
                result.discovery_incomplete = result.limit_reached = True
                result.walk_exhausted = quota == remaining
            for entry in sample[:quota]:
                _check_capture_controls(deadline, stop_requested)
                result.visited += 1
                if entry.is_symlink():
                    continue
                try:
                    st = entry.stat(follow_symlinks=False) if os.name == "posix" else os.lstat(entry.path)
                except OSError:
                    result.read_failures += 1
                    continue
                if stat.S_ISDIR(st.st_mode):
                    subdirs.append(entry.name)
                elif stat.S_ISREG(st.st_mode):
                    if os.name == "posix" and st.st_nlink != 1:
                        result.read_failures += 1
                        continue
                    files.append(
                        _DiscoveredDropFile(
                            rel=prefix + entry.name,
                            parts=(*dir_parts, entry.name),
                            parent_dir=parent_dir,
                            size=int(st.st_size),
                            depth=depth,
                            st_dev=st.st_dev,
                            st_ino=st.st_ino,
                        )
                    )
    except OSError:
        result.read_failures += 1
    return sorted(subdirs), sorted(files, key=lambda item: item.rel)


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


def _section_overhead(header: str, fence: str) -> int:
    return len(header.encode()) + len(fence.encode()) + 32


def _evidence_header(rel: str, size: int) -> str:
    return f"## Captured Evidence File: {rel} ({size} bytes)"


def _walk_drop_files(
    root: Path,
    root_fd: int | None,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
    *,
    byte_budget: int | None = None,
) -> _DropCollection:
    result = _DropCollection()
    discovered: list[_DiscoveredDropFile] = []
    queue: deque[tuple[str, ...]] = deque([()])

    # Phase 1: bounded BFS metadata discovery across files and subdirectories (at most one child FD open at a time).
    while queue and not result.walk_exhausted:
        _check_capture_controls(deadline, stop_requested)
        dir_parts = queue.popleft()
        cur_fd: int | None = None
        try:
            if root_fd is not None and os.open in os.supports_dir_fd and os.name == "posix":
                directory: int | Path = root_fd if not dir_parts else _open_subdir_fd(root_fd, dir_parts)
                if dir_parts and isinstance(directory, int):
                    cur_fd = directory
            else:
                directory = root.joinpath(*dir_parts) if dir_parts else root
            subdirs, found_files = _scan_bounded_entries(directory, dir_parts, result, deadline, stop_requested)
        except OSError:
            result.read_failures += 1
            continue
        finally:
            if cur_fd is not None:
                with suppress(OSError):
                    os.close(cur_fd)
        discovered.extend(found_files)
        for name in subdirs:
            queue.append((*dir_parts, name))

    result.discovery_incomplete |= result.read_failures > 0
    result.discovered_files = len(discovered)
    selected, omitted_by_count = _select_drop_candidates(discovered)
    result.omitted_by_count = omitted_by_count
    if omitted_by_count > 0:
        result.limit_reached = True

    # Phase 2: reopen selected files via pinned root, verify identity, and enforce byte budget before materializing.
    remaining_bytes = max(0, byte_budget) if byte_budget is not None else None
    for item in selected:
        _check_capture_controls(deadline, stop_requested)
        sanitized = _sanitize_drop_rel(item.rel)
        section_overhead = _section_overhead(_evidence_header(sanitized, item.size), "text")
        if remaining_bytes is not None and remaining_bytes <= section_overhead + 128:
            result.omitted_by_budget += 1
            result.limit_reached = True
            continue
        read_limit = (
            min(MAX_SINGLE_EVIDENCE_BYTES, max(0, remaining_bytes - section_overhead))
            if remaining_bytes is not None
            else MAX_SINGLE_EVIDENCE_BYTES
        )
        try:
            body, orig_size, truncated = _read_discovered_drop_file(root, root_fd, item, max_bytes=read_limit)
        except (OSError, ValueError):
            result.read_failures += 1
            continue
        # Keep non-text members byte-exact. The inline receipt contains only a label.
        if isinstance(body, bytes):
            result.binary[sanitized] = body
            body = "[Binary evidence]"
        body, clipped = _truncate_utf8(body, read_limit)
        truncated |= clipped
        if remaining_bytes is not None:
            remaining_bytes -= section_overhead + max(len(body.encode()), len(result.binary.get(sanitized, b"")))
        result.files.append((sanitized, body, orig_size, truncated))
    return result


def _collect_drop_files(
    drop_dir: Path | None,
    *,
    expected_identity: dict[str, Any] | None = None,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
    byte_budget: int | None = None,
) -> _DropCollection:
    if drop_dir is None:
        return _DropCollection()
    if not os.path.lexists(drop_dir) or is_link(drop_dir) or not drop_dir.is_dir():
        if expected_identity is not None:
            raise ValueError(f"Reserved evidence drop directory missing or invalid: {drop_dir}")
        return _DropCollection(read_failures=1, discovery_incomplete=True)
    resolved = drop_dir.resolve()
    with pinned_directory(resolved) as root_fd:
        if expected_identity is not None:
            if expected_identity.get("path") != str(resolved):
                raise ValueError("Evidence drop directory path differs from its reserved identity")
            if os.name == "posix" and root_fd is not None:
                st = os.fstat(root_fd)
                if expected_identity.get("st_dev") != st.st_dev or expected_identity.get("st_ino") != st.st_ino:
                    raise ValueError("Evidence drop directory identity changed before capture")
        return _walk_drop_files(resolved, root_fd, deadline, stop_requested, byte_budget=byte_budget)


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


def _resolve_acceptance_command_argv(
    argv: list[str],
    exec_cwd: Path,
    workspace_dir: Path | None,
    safe_path: str,
) -> tuple[list[str], tuple[Path, ...]]:
    """Resolve argv[0] without granting live workspace checkout or ambient driver CWD under Landlock."""
    prog = argv[0]
    excluded = (workspace_dir.resolve(),) if workspace_dir is not None else ()
    has_sep = (os.sep in prog) or (os.altsep is not None and os.altsep in prog)
    if has_sep:
        if os.path.isabs(prog):
            resolved_prog = Path(prog).resolve()
            if any(resolved_prog == ex or resolved_prog.is_relative_to(ex) for ex in excluded):
                raise ValueError(f"Acceptance command executable must not target live workspace checkout: {prog!r}")
            roots = landlock.executable_readonly_roots(
                resolved_prog, excluded_roots=excluded, allow_relative=False,
            )
            return list(argv), roots
        mat_root = exec_cwd.resolve()
        candidate = (mat_root / prog).resolve()
        if candidate != mat_root and not candidate.is_relative_to(mat_root):
            raise ValueError(f"Relative acceptance executable escapes materialized tree: {prog!r}")
        return [str(candidate), *argv[1:]], ()
    roots = landlock.executable_readonly_roots(
        prog, excluded_roots=excluded, search_path=safe_path, allow_relative=False,
    )
    return list(argv), roots


def _acceptance_launch_argv(
    argv: list[str],
    exec_cwd: Path,
    scratch_dir: Path,
    *,
    ack_fd: int | None = None,
    workspace_dir: Path | None = None,
    policy_dir: Path | None = None,
    timeout_seconds: int | None = None,
    safe_path: str = "",
    reap_receipt: Path | None = None,
) -> tuple[list[str] | None, bool, str | None]:
    """Build a fail-closed isolated Landlock ABI v4+ + default-deny seccomp-BPF + subreaper launcher."""
    excluded = (workspace_dir.resolve(),) if workspace_dir is not None else ()
    supported, sandbox_err = _probe_acceptance_host_sandbox(excluded_roots=excluded)
    if not supported:
        return None, False, sandbox_err or "sandbox_unavailable"
    try:
        exec_argv, exe_roots = _resolve_acceptance_command_argv(argv, exec_cwd, workspace_dir, safe_path)
    except ValueError as error:
        return None, False, f"unsafe_acceptance_executable: {error}"
    extra_ro: list[Path] = [exec_cwd, *exe_roots]
    try:
        policy = landlock.build_acceptance_policy(
            scratch_dir,
            extra_readonly_paths=tuple(extra_ro),
            excluded_roots=excluded,
            min_abi=_ACCEPTANCE_MIN_LANDLOCK_ABI,
            restrict_tcp_network=True,
        )
    except ValueError as error:
        return None, False, f"sandbox_unavailable: {error}"
    p_parent = policy_dir if policy_dir is not None else scratch_dir
    policy_path = p_parent / f".landlock-policy-{uuid.uuid4().hex[:12]}.json"
    policy_path.write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    with suppress(OSError):
        os.chmod(policy_path, 0o400)
    wrapped = landlock.wrap_command(
        exec_argv,
        policy,
        policy_file=policy_path,
        chdir=exec_cwd,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        subreaper=True,
        ack_fd=ack_fd,
        timeout_seconds=timeout_seconds,
        limits=landlock.SubreaperLimits(reap_receipt=reap_receipt),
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


def _linux_marker_processes(marker: str, *, min_starttime: int | None = None) -> tuple[bool, list[dict[str, Any]]]:
    """Find live Linux processes carrying ERGORA_ACCEPTANCE_MARKER pinned to one /proc/<pid> dir_fd generation."""
    if sys.platform != "linux":
        return True, []
    if not marker or not marker.strip():
        return False, []
    needle = f"ERGORA_ACCEPTANCE_MARKER={marker}".encode("ascii", errors="ignore")
    if not needle:
        return False, []
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return False, []
    me = os.getpid()
    uid = os.getuid()
    found: list[dict[str, Any]] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return False, []
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        pfd = -1
        try:
            pfd = os.open(str(entry), dir_flags)
            st = os.fstat(pfd)
            if st.st_uid != uid:
                continue
            start_before = _parse_proc_stat_starttime(_read_proc_file_at(pfd, "stat", 4096))
            if start_before is None:
                return False, []
            if min_starttime is not None and start_before < min_starttime:
                continue
            raw_env = _read_proc_file_at(pfd, "environ", 262_144)
            if needle not in raw_env.split(b"\0"):
                continue
            start_after = _parse_proc_stat_starttime(_read_proc_file_at(pfd, "stat", 4096))
            if start_after != start_before:
                continue
            found.append({"pid": pid, "start_ticks": str(start_before), "boot_id": boot_id})
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return False, []
        finally:
            if pfd >= 0:
                with suppress(OSError):
                    os.close(pfd)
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


def _acceptance_reap_receipt_path(run_dir: Path, agent_run_id: str) -> Path:
    return run_dir / "artifacts" / "workspace" / f"accept-{agent_run_id}.reaped.json"


def _acceptance_scratch_root(run_dir: Path) -> Path:
    staging = run_dir / "artifacts"
    _ensure_safe_dir(staging)
    root = staging / "workspace-scratch"
    _ensure_safe_dir(root)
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
    leader = processes.identity(pid) if sys.platform == "linux" else {"pid": pid}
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
    *,
    parent_dir: Path,
    mat_dir: Path,
    scratch_dir: Path,
    attempt_token: str,
    policy_dir: Path | None = None,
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
    if policy_dir is not None:
        payload["policy"] = _dir_identity_entry(policy_dir)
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


def _interpret_launcher_ack(
    ack_bytes: bytes | None, *, expect_ack: bool, err_bytes: bytes,
) -> tuple[bool, bool, bool, str | None, str | None, str | None]:
    """Return (sandbox_verified, exec_ok, reaped_to_echild, sandbox_err, spawn_err, limit_reason) from ACK pipe."""
    if not expect_ack:
        return False, False, False, "sandbox_enforcement_failed: missing trusted launcher ACK channel", None, None
    lines = [line.strip() for line in (ack_bytes or b"").splitlines() if line.strip()]
    reaped = b"R" in lines
    limit_reason: str | None = None
    for line in lines:
        if line.startswith(b"L") and len(line) > 1:
            limit_reason = line[1:].decode("ascii", errors="ignore").strip()
            break
    if b"E" in lines and not any(line.startswith(b"EX") for line in lines):
        return True, True, reaped, None, None, limit_reason
    if b"P" in lines:
        return True, False, reaped, "sandbox_pre_exec_termination: child exited after confinement before execve", None, limit_reason
    for line in lines:
        if line.startswith(b"EX"):
            code_text = line[2:].decode("ascii", errors="ignore").strip()
            detail = os.strerror(int(code_text)) if code_text.isdigit() and int(code_text) > 0 else "exec failed"
            return True, False, reaped, None, f"execvp failed: {detail}", limit_reason
    detail_err = err_bytes.decode("utf-8", errors="replace").strip().splitlines()
    hint = detail_err[-1][:160] if detail_err else "launcher exited before sandbox ACK"
    return False, False, reaped, f"sandbox_enforcement_failed: {hint}", None, limit_reason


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
    limit_reason: str | None = None


def _probe_acceptance_host_sandbox(
    *,
    excluded_roots: Sequence[str | Path] = (),
) -> tuple[bool, str | None]:
    return landlock.probe_acceptance_sandbox(
        min_abi=_ACCEPTANCE_MIN_LANDLOCK_ABI,
        excluded_roots=excluded_roots,
    )


def probe_acceptance_host_sandbox(workspace: Path) -> tuple[bool, str | None]:
    """Probe whether this host can enforce the Landlock sandbox required for acceptance_command."""
    try:
        return _probe_acceptance_host_sandbox(excluded_roots=(workspace.resolve(),))
    except TypeError:
        return _probe_acceptance_host_sandbox()


def should_skip_candidate_git_for_acceptance(workspace: Path, acceptance_command: Any) -> bool:
    """Return True when acceptance_command is configured on a host unable to enforce the acceptance sandbox."""
    if acceptance_command is None:
        return False
    ok, _ = probe_acceptance_host_sandbox(workspace)
    return not ok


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
    workspace_dir: Path | None = None,
    policy_dir: Path | None = None,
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
    reap_receipt_path = _acceptance_reap_receipt_path(run_dir, agent_run_id)
    reap_receipt_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with suppress(OSError):
        reap_receipt_path.unlink(missing_ok=True)
    ack_pair: list[int | None] = [None, None]
    if os.name == "posix":
        r_fd, w_fd = os.pipe()
        ack_pair[0], ack_pair[1] = r_fd, w_fd
    try:
        launch_argv, sandboxed, sandbox_err = _acceptance_launch_argv(
            argv,
            exec_cwd,
            scratch_dir,
            ack_fd=ack_pair[1],
            workspace_dir=workspace_dir,
            policy_dir=policy_dir,
            timeout_seconds=timeout_seconds,
            safe_path=env.get("PATH", ""),
            reap_receipt=reap_receipt_path,
        )
        if launch_argv is None or not sandboxed:
            return _AcceptanceExecResult(
                None, False, False, round(max(0.0, time.monotonic() - started), 4),
                b"", False, b"", False, None, True, False, False,
                sandbox_err=sandbox_err or "sandbox_unavailable",
            )
        use_ack = ack_pair[1] is not None and "--ack-fd" in launch_argv
        if not use_ack:
            for idx in (0, 1):
                fd = ack_pair[idx]
                if fd is not None:
                    ack_pair[idx] = None
                    with suppress(OSError):
                        os.close(fd)
        use_gate = "--start-gate-stdin" in launch_argv
        spawn_cwd = scratch_dir if "--chdir" in launch_argv else exec_cwd
        # Transfer single-owner ACK descriptor numbers BEFORE entering _run_isolated_acceptance_proc.
        transferred_pipe: tuple[int | None, int | None] | None = (ack_pair[0], ack_pair[1]) if use_ack else None
        ack_pair[0] = None
        ack_pair[1] = None
        return _run_isolated_acceptance_proc(
            launch_argv, spawn_cwd, env,
            run_dir=run_dir, agent_run_id=agent_run_id, marker=marker,
            remaining=remaining, deadline=deadline, stop_requested=stop_requested,
            started=started, sandboxed=sandboxed, use_start_gate=use_gate,
            ack_pipe=transferred_pipe,
            reap_receipt=reap_receipt_path,
        )
    finally:
        for idx in (0, 1):
            fd = ack_pair[idx]
            if fd is not None:
                ack_pair[idx] = None
                with suppress(OSError):
                    os.close(fd)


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
    reap_receipt: Path | None = None,
) -> _AcceptanceExecResult:
    win_job = windows_job.Job() if sys.platform == "win32" else None
    leader_path: Path | None = None
    leader_start: int | None = None
    process: subprocess.Popen[bytes] | None = None
    tree_clean = False
    ack_r, ack_w = ack_pipe if ack_pipe is not None else (None, None)
    use_subreaper = "--subreaper" in launch_argv
    expect_ack = ack_r is not None and ack_w is not None
    ack_bytes: bytes | None = None
    ack_future: Any = None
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
                fd_w = ack_w
                ack_w = None
                with suppress(OSError):
                    os.close(fd_w)
        if win_job is not None:
            win_job.assign(process.pid)
        leader_path, leader_ident = _record_acceptance_leader(
            run_dir, agent_run_id, process.pid, marker, reap_receipt=reap_receipt,
        )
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
            if expect_ack and ack_r is not None:
                # Retain descriptor ownership until readers.submit succeeds.
                ack_future = readers.submit(_read_ack_fd_bounded, ack_r)
                ack_r = None
            timed_out, wall_timed_out = _wait_acceptance_process(process, step_deadline, deadline, stop_requested)
            if timed_out:
                if use_subreaper and os.name == "posix" and process.poll() is None:
                    with suppress(OSError):
                        process.terminate()
                    with suppress(OSError, subprocess.TimeoutExpired):
                        process.wait(timeout=1.5)
                if process.poll() is None:
                    _kill_git_proc(process)
                    with suppress(OSError, subprocess.TimeoutExpired):
                        process.wait(timeout=_READER_JOIN_TIMEOUT)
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
            fd_r = ack_r
            ack_r = None
            with suppress(OSError):
                os.close(fd_r)
        if ack_w is not None:
            fd_w = ack_w
            ack_w = None
            with suppress(OSError):
                os.close(fd_w)
        if process is not None:
            if process.stdin is not None:
                with suppress(OSError):
                    process.stdin.close()
            if process.poll() is None:
                if use_subreaper and os.name == "posix":
                    with suppress(OSError):
                        process.terminate()
                    with suppress(OSError, subprocess.TimeoutExpired):
                        process.wait(timeout=1.5)
                if process.poll() is None:
                    _kill_git_proc(process)
                    with suppress(OSError, subprocess.TimeoutExpired):
                        process.wait(timeout=_READER_JOIN_TIMEOUT)
            if ack_bytes is None and ack_future is not None:
                with suppress(Exception):
                    ack_bytes = ack_future.result(timeout=1.0)
            if os.name == "posix":
                lines = [line.strip() for line in (ack_bytes or b"").splitlines() if line.strip()]
                if use_subreaper and expect_ack:
                    # Only certify whole-tree cleanup when the trusted subreaper actually reaped to ECHILD ('R').
                    tree_clean = (b"R" in lines) and (process.poll() is not None)
                else:
                    # Never signal a reaped PGID; confirm zero marker-bearing descendants remain.
                    tree_clean = (process.poll() is not None) and _terminate_and_confirm_marker_descendants(
                        marker, min_starttime=leader_start,
                    )
            else:
                tree_clean = process.poll() is not None
        if win_job is not None:
            try:
                win_job.__exit__(None, None, None)
            except (OSError, TimeoutError):
                tree_clean = False
        if leader_path is not None and tree_clean:
            with suppress(OSError):
                leader_path.unlink(missing_ok=True)
            if reap_receipt is not None:
                with suppress(OSError):
                    reap_receipt.unlink(missing_ok=True)
    elapsed = round(max(0.0, time.monotonic() - started), 4)
    sandbox_ok, exec_ok, reaped_ok, ack_sandbox_err, ack_spawn_err, limit_reason = _interpret_launcher_ack(
        ack_bytes, expect_ack=(expect_ack or use_subreaper), err_bytes=err_bytes,
    )
    if use_subreaper and not reaped_ok:
        tree_clean = False
    final_sandboxed = bool(sandboxed and sandbox_ok)
    final_executed = bool(final_sandboxed and exec_ok and ack_spawn_err is None)
    return _AcceptanceExecResult(
        exit_code, timed_out, wall_timed_out, elapsed,
        out_bytes, out_trunc, err_bytes, err_trunc,
        ack_spawn_err, tree_clean, final_sandboxed, final_executed,
        sandbox_err=ack_sandbox_err,
        limit_reason=limit_reason,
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
    try:
        iso_ctx = isolated_git_context(workspace, sanitized_env=True)
    except (OSError, ValueError) as error:
        return False, b"", str(error)
    try:
        with iso_ctx as (_, env, base_cmd, _), tempfile.TemporaryFile() as stdin_tmp:
            command = [*base_cmd, *args]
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
    except (OSError, ValueError) as error:
        return False, b"", str(error)
    if timed_err is not None:
        return False, b"", timed_err
    if truncated:
        return False, b"", f"git {args[0]} output exceeded byte limit"
    if process.returncode != 0:
        return False, b"", raw_err.decode("utf-8", errors="replace").strip() or f"git {args[0]} exited {process.returncode}"
    return True, raw_out, raw_err.decode("utf-8", "replace")


_WIN_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul", "conin$", "conout$",
    *(f"com{i}" for i in range(0, 10)),
    *(f"lpt{i}" for i in range(0, 10)),
    *(f"com{sup}" for sup in ("\u00b9", "\u00b2", "\u00b3")),
    *(f"lpt{sup}" for sup in ("\u00b9", "\u00b2", "\u00b3")),
})
_WIN_FORBIDDEN_CHARS = frozenset('<>:"/\\|?*')


def _validate_tree_relpath(raw: str) -> PurePosixPath:
    rel = PurePosixPath(raw)
    if (
        not raw or "\0" in raw or "\\" in raw or ":" in raw or rel.is_absolute() or rel.as_posix() != raw
        or not rel.parts or any(part in ("", ".", "..", ".git") for part in rel.parts)
    ):
        raise ValueError(f"Unsafe commit tree path: {raw!r}")
    for part in rel.parts:
        if (
            part.endswith((" ", "."))
            or any((ord(ch) < 32 or ord(ch) == 127 or ch in _WIN_FORBIDDEN_CHARS) for ch in part)
            or part.split(".", 1)[0].rstrip(" ").lower() in _WIN_RESERVED_NAMES
        ):
            raise ValueError(f"Unsafe cross-platform commit tree path component: {raw!r}")
    return rel


def _git_object_digest(kind: str, expected_oid: str, payload: bytes) -> str | None:
    header = f"{kind} {len(payload)}\0".encode("ascii")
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


def _git_blob_digest(expected_oid: str, size: int, payload: bytes) -> str | None:
    if len(payload) != size:
        return None
    return _git_object_digest("blob", expected_oid, payload)


def _fetch_verified_git_objects(
    repo: Path,
    oids: list[str],
    expected_kind: str,
    *,
    max_bytes: int,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[bool, dict[str, bytes], str]:
    """Fetch Git objects via cat-file --batch and cryptographically verify each raw object against its OID."""
    if not oids:
        return True, {}, ""
    requests = ("\n".join(oids) + "\n").encode("ascii")
    ok, raw, err = _run_git_bytes(
        repo,
        ["cat-file", "--batch"],
        input_bytes=requests,
        max_bytes=max_bytes,
        deadline=deadline,
        stop_requested=stop_requested,
    )
    if not ok:
        return False, {}, err
    result: dict[str, bytes] = {}
    cursor = 0
    for expected_oid in oids:
        nl = raw.find(b"\n", cursor)
        if nl < 0:
            return False, {}, f"Truncated git cat-file header for {expected_oid}"
        hdr = raw[cursor:nl].decode("ascii", errors="replace").split(" ")
        if len(hdr) != 3 or hdr[0] != expected_oid or hdr[1] != expected_kind or not hdr[2].isdigit():
            return False, {}, f"Unexpected git {expected_kind} object for {expected_oid}"
        size = int(hdr[2])
        start = nl + 1
        end = start + size
        if end >= len(raw) or raw[end : end + 1] != b"\n":
            return False, {}, f"Truncated git {expected_kind} payload for {expected_oid}"
        payload = raw[start:end]
        if _git_object_digest(expected_kind, expected_oid, payload) != expected_oid:
            return False, {}, f"Git {expected_kind} object digest verification failed for {expected_oid}"
        result[expected_oid] = payload
        cursor = end + 1
    return True, result, ""


def _parse_git_tree_object(raw_tree: bytes, *, hash_bytes: int) -> list[tuple[str, str, bytes]]:
    """Parse raw binary Git tree object bytes into [(mode, oid_hex, name_bytes), ...]."""
    out: list[tuple[str, str, bytes]] = []
    pos = 0
    total = len(raw_tree)
    while pos < total:
        sp = raw_tree.find(b" ", pos)
        if sp <= pos:
            raise ValueError("Malformed git tree entry mode")
        mode = raw_tree[pos:sp].decode("ascii", errors="strict")
        nul = raw_tree.find(b"\0", sp + 1)
        if nul <= sp + 1:
            raise ValueError("Malformed git tree entry name")
        name_b = raw_tree[sp + 1 : nul]
        oid_end = nul + 1 + hash_bytes
        if oid_end > total:
            raise ValueError("Truncated git tree entry OID")
        oid_hex = raw_tree[nul + 1 : oid_end].hex()
        out.append((mode, oid_hex, name_b))
        pos = oid_end
    return out


def _list_commit_tree_entries(
    repo: Path, commit: str, *, deadline: float | None, stop_requested: Callable[[], bool] | None,
) -> tuple[bool, list[tuple[str, str, str]], str]:
    """Authenticate commit -> root tree -> every intermediate tree cryptographically back to commit OID."""
    if _HEX_HASH_RE.fullmatch(commit) is None:
        return False, [], f"Invalid commit OID: {commit!r}"
    hash_bytes = len(commit) // 2
    ok, commits, err = _fetch_verified_git_objects(
        repo, [commit], "commit", max_bytes=262_144, deadline=deadline, stop_requested=stop_requested,
    )
    if not ok:
        return False, [], err
    root_tree_oid: str | None = None
    for line in commits[commit].split(b"\n\n", 1)[0].splitlines():
        if line.startswith(b"tree "):
            cand = line[5:].decode("ascii", errors="replace").strip()
            if len(cand) == len(commit) and _HEX_HASH_RE.fullmatch(cand):
                root_tree_oid = cand
            break
    if root_tree_oid is None:
        return False, [], "Verified commit object is missing a valid tree reference"
    entries: list[tuple[str, str, str]] = []
    seen_paths: set[str] = set()
    frontier: list[tuple[str, str]] = [("", root_tree_oid)]
    expanded_dirs = 1
    max_trees = _MAX_MATERIALIZED_FILES
    while frontier:
        _check_capture_controls(deadline, stop_requested)
        batch_oids = list(dict.fromkeys(oid for _, oid in frontier))
        ok, trees, err = _fetch_verified_git_objects(
            repo,
            batch_oids,
            "tree",
            max_bytes=16 * 1024 * 1024,
            deadline=deadline,
            stop_requested=stop_requested,
        )
        if not ok:
            return False, [], err
        next_frontier: list[tuple[str, str]] = []
        seen_iters = 0
        for prefix, tree_oid in frontier:
            _check_capture_controls(deadline, stop_requested)
            try:
                parsed_entries = _parse_git_tree_object(trees[tree_oid], hash_bytes=hash_bytes)
            except (UnicodeDecodeError, ValueError) as error:
                return False, [], str(error)
            for mode, child_oid, name_b in parsed_entries:
                seen_iters += 1
                if seen_iters & 0xFF == 0:
                    _check_capture_controls(deadline, stop_requested)
                try:
                    name_str = name_b.decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    return False, [], "Commit tree contains non-UTF-8 filename"
                rel_str = f"{prefix}/{name_str}" if prefix else name_str
                try:
                    _validate_tree_relpath(rel_str)
                except ValueError as error:
                    return False, [], str(error)
                if mode in ("40000", "040000"):
                    expanded_dirs += 1
                    if expanded_dirs > max_trees:
                        return False, [], "Commit tree exceeds materialized directory limit"
                    next_frontier.append((rel_str, child_oid))
                    continue
                if mode not in ("100644", "100755", "120000"):
                    return False, [], f"Unsupported git tree entry mode {mode!r} at {rel_str!r}"
                if rel_str in seen_paths:
                    return False, [], f"Duplicate commit tree path: {rel_str}"
                seen_paths.add(rel_str)
                entries.append((mode, child_oid, rel_str))
                if len(entries) > _MAX_MATERIALIZED_FILES:
                    return False, [], "Commit tree exceeds materialized file limit"
        frontier = next_frontier
    entries.sort(key=lambda row: row[2])
    return True, entries, ""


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


def _open_cleanup_dir_verified(
    parent_fd: int,
    name: str,
    expected_dev: int | None,
    expected_ino: int | None,
) -> tuple[str, int, int, int]:
    """Open a directory relative to parent_fd without following symlinks, restoring 000 owner mode via verified identity."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(name, dir_flags, dir_fd=parent_fd)
    except FileNotFoundError:
        return "missing", -1, 0, 0
    except PermissionError:
        o_path = getattr(os, "O_PATH", 0)
        if not o_path or sys.platform != "linux":
            return "error", -1, 0, 0
        try:
            path_fd = os.open(name, o_path | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)
        except FileNotFoundError:
            return "missing", -1, 0, 0
        except OSError:
            return "error", -1, 0, 0
        try:
            pst = os.fstat(path_fd)
            if not stat.S_ISDIR(pst.st_mode) or pst.st_uid != os.geteuid():
                return "error", -1, 0, 0
            if expected_dev is not None and expected_ino is not None and (pst.st_dev, pst.st_ino) != (expected_dev, expected_ino):
                return "error", -1, 0, 0
            os.chmod(f"/proc/self/fd/{path_fd}", 0o700)
        except OSError:
            return "error", -1, 0, 0
        finally:
            with suppress(OSError):
                os.close(path_fd)
        try:
            dir_fd = os.open(name, dir_flags, dir_fd=parent_fd)
        except FileNotFoundError:
            return "missing", -1, 0, 0
        except OSError:
            return "error", -1, 0, 0
    except OSError:
        return "error", -1, 0, 0
    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            os.close(dir_fd)
            return "error", -1, 0, 0
        if expected_dev is not None and expected_ino is not None and (st.st_dev, st.st_ino) != (expected_dev, expected_ino):
            os.close(dir_fd)
            return "error", -1, 0, 0
        with suppress(OSError):
            os.fchmod(dir_fd, 0o700)
        return "ok", dir_fd, st.st_dev, st.st_ino
    except OSError:
        with suppress(OSError):
            os.close(dir_fd)
        return "error", -1, 0, 0


def _verified_rmdir_at(parent_fd: int, name: str, expected_dev: int, expected_ino: int) -> bool:
    try:
        cur_st = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISDIR(cur_st.st_mode) or (cur_st.st_dev, cur_st.st_ino) != (expected_dev, expected_ino):
        return False
    try:
        os.rmdir(name, dir_fd=parent_fd)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


_MAX_OPEN_CLEANUP_FDS = 64


def _ensure_cleanup_frame_fd(parent_fd: int, stack: list[list[Any]], idx: int) -> int:
    """Return an open verified dir_fd for stack[idx], reopening from the nearest open ancestor if evicted."""
    if idx < 0:
        return parent_fd
    if stack[idx][1] >= 0:
        return int(stack[idx][1])
    anchor = idx - 1
    while anchor >= 0 and stack[anchor][1] < 0:
        anchor -= 1
    cur_fd = parent_fd if anchor < 0 else int(stack[anchor][1])
    owns_cur = False
    keep_from = max(anchor + 1, idx - (_MAX_OPEN_CLEANUP_FDS // 2) + 1)
    try:
        for hop in range(anchor + 1, idx + 1):
            h_name, _, h_dev, h_ino, _ = stack[hop]
            status, next_fd, _, _ = _open_cleanup_dir_verified(cur_fd, h_name, h_dev, h_ino)
            if owns_cur:
                with suppress(OSError):
                    os.close(cur_fd)
                owns_cur = False
            if status != "ok":
                return -1
            if hop >= keep_from:
                stack[hop][1] = next_fd
                cur_fd = next_fd
                owns_cur = False
            else:
                cur_fd = next_fd
                owns_cur = True
        return int(stack[idx][1])
    finally:
        if owns_cur:
            with suppress(OSError):
                os.close(cur_fd)


def _safe_rmtree_at(
    parent_fd: int,
    name: str,
    *,
    expected_dev: int | None = None,
    expected_ino: int | None = None,
) -> bool:
    """Iteratively remove a verified directory with bounded open FDs (<=64); handles 000 dirs and 1,500+ deep trees."""
    status, root_fd, r_dev, r_ino = _open_cleanup_dir_verified(parent_fd, name, expected_dev, expected_ino)
    if status == "missing":
        return True
    if status != "ok":
        return False
    # Stack frames: [entry_name, open_fd_or_-1, dev, ino, child_dirs_pending]
    stack: list[list[Any]] = [[name, root_fd, r_dev, r_ino, None]]
    ok = True
    try:
        while stack:
            idx = len(stack) - 1
            frame = stack[idx]
            d_name, _, d_dev, d_ino, pending = frame
            if pending is None:
                d_fd = _ensure_cleanup_frame_fd(parent_fd, stack, idx)
                if d_fd < 0:
                    ok = False
                    stack.pop()
                    continue
                subdirs: list[tuple[str, int, int]] = []
                try:
                    entry_names = os.listdir(d_fd)
                except OSError:
                    ok = False
                    entry_names = []
                for entry_name in entry_names:
                    try:
                        child_st = os.lstat(entry_name, dir_fd=d_fd)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        ok = False
                        continue
                    if stat.S_ISDIR(child_st.st_mode):
                        subdirs.append((entry_name, child_st.st_dev, child_st.st_ino))
                    else:
                        try:
                            os.unlink(entry_name, dir_fd=d_fd)
                        except FileNotFoundError:
                            pass
                        except OSError:
                            ok = False
                frame[4] = subdirs
                pending = subdirs
            if pending:
                d_fd = _ensure_cleanup_frame_fd(parent_fd, stack, idx)
                if d_fd < 0:
                    ok = False
                    frame[4] = []
                    continue
                c_name, c_dev, c_ino = pending.pop()
                c_status, c_fd, vc_dev, vc_ino = _open_cleanup_dir_verified(d_fd, c_name, c_dev, c_ino)
                if c_status == "ok":
                    stack.append([c_name, c_fd, vc_dev, vc_ino, None])
                    # Evict oldest open FD once window exceeds _MAX_OPEN_CLEANUP_FDS so deep trees never hit EMFILE.
                    if len(stack) > _MAX_OPEN_CLEANUP_FDS:
                        evict_idx = len(stack) - _MAX_OPEN_CLEANUP_FDS - 1
                        evict_fd = stack[evict_idx][1]
                        if evict_fd >= 0:
                            stack[evict_idx][1] = -1
                            with suppress(OSError):
                                os.close(evict_fd)
                elif c_status == "error":
                    ok = False
                continue
            stack.pop()
            if frame[1] >= 0:
                with suppress(OSError):
                    os.close(frame[1])
                frame[1] = -1
            holder_fd = _ensure_cleanup_frame_fd(parent_fd, stack, len(stack) - 1)
            if holder_fd < 0 or not _verified_rmdir_at(holder_fd, d_name, d_dev, d_ino):
                ok = False
        return ok
    finally:
        for frame in stack:
            if frame[1] >= 0:
                with suppress(OSError):
                    os.close(frame[1])


def _remove_materialized_dir_at(
    parent: Path,
    name: str,
    *,
    expected_dev: int | None = None,
    expected_ino: int | None = None,
) -> bool:
    """Remove a host-owned scratch/materialization directory pinned under parent with exact inode verification."""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return False
    target = parent / name
    if os.name == "posix":
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            parent_fd = os.open(parent, dir_flags)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        try:
            return _safe_rmtree_at(parent_fd, name, expected_dev=expected_dev, expected_ino=expected_ino)
        finally:
            with suppress(OSError):
                os.close(parent_fd)
    if not os.path.lexists(target):
        return True
    if is_link(target):
        return False
    for dirpath, _, filenames in os.walk(target):
        for fname in filenames:
            p = Path(dirpath) / fname
            if not is_link(p):
                with suppress(OSError):
                    os.chmod(p, 0o600)
    with suppress(OSError):
        shutil.rmtree(target, ignore_errors=False)
    return not os.path.lexists(target)


def _remove_materialized_dir(target: Path) -> bool:
    """Remove a host-owned directory via its pinned parent without following symlinks."""
    return _remove_materialized_dir_at(target.parent, target.name)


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


def _stream_hash_regular_fd(
    fd: int,
    label: str,
    *,
    remaining_bytes: int,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
    expected_stat: os.stat_result | None = None,
) -> tuple[str, str, int]:
    """Hash a regular file and derive its git mode from ONE opened FD, rejecting identity/content mutations."""
    hasher = hashlib.sha256()
    read_bytes = 0
    try:
        st_before = os.fstat(fd)
        if not stat.S_ISREG(st_before.st_mode):
            raise ValueError(f"Unexpected special file in verified tree: {label}")
        if expected_stat is not None and not os.path.samestat(st_before, expected_stat):
            raise ValueError(f"File identity changed before hashing in verified tree: {label}")
        mode_str = "100755" if (st_before.st_mode & 0o111) else "100644"
        with os.fdopen(fd, "rb", buffering=65_536) as stream:
            fd = -1
            while chunk := stream.read(65_536):
                _check_capture_controls(deadline, stop_requested)
                read_bytes += len(chunk)
                if read_bytes > remaining_bytes:
                    raise ValueError("Verified tree exceeds materialized byte limit")
                hasher.update(chunk)
            st_after = os.fstat(stream.fileno())
            if (
                not os.path.samestat(st_before, st_after)
                or st_after.st_mode != st_before.st_mode
                or st_after.st_size != st_before.st_size
                or st_after.st_size != read_bytes
                or st_after.st_mtime_ns != st_before.st_mtime_ns
                or st_after.st_ctime_ns != st_before.st_ctime_ns
            ):
                raise ValueError(f"File changed during verified tree read: {label}")
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
    return mode_str, hasher.hexdigest(), read_bytes


def _walk_tree_manifest_posix(
    root: Path,
    *,
    skip_git_dir: bool,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[bool, dict[str, tuple[str, str]], str]:
    """Pinned dir_fd streaming tree walk; never reopens ancestor pathnames and bounds every visited entry."""
    observed: dict[str, tuple[str, str]] = {}
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    max_entries = _MAX_MATERIALIZED_FILES * 2
    state_counts = [0, 0]  # [total_bytes, visited_entries]

    def _descend(dir_fd: int, prefix: str) -> str | None:
        _check_capture_controls(deadline, stop_requested)
        try:
            with os.scandir(dir_fd) as it:
                for entry in it:
                    _check_capture_controls(deadline, stop_requested)
                    name = entry.name
                    if skip_git_dir and not prefix and name == ".git":
                        continue
                    state_counts[1] += 1
                    if state_counts[1] > max_entries:
                        return "Verified tree exceeds materialized entry limit"
                    rel = f"{prefix}/{name}" if prefix else name
                    try:
                        info = os.lstat(name, dir_fd=dir_fd)
                    except OSError as error:
                        return str(error)
                    if stat.S_ISLNK(info.st_mode):
                        try:
                            raw_target = os.readlink(name, dir_fd=dir_fd).encode("utf-8", errors="strict")
                        except (OSError, UnicodeEncodeError) as error:
                            return f"Verified tree symlink error at {rel}: {error}"
                        observed[rel] = ("120000", hashlib.sha256(raw_target).hexdigest())
                    elif stat.S_ISDIR(info.st_mode):
                        try:
                            sub_fd = os.open(name, dir_flags, dir_fd=dir_fd)
                        except OSError as error:
                            return str(error)
                        try:
                            err = _descend(sub_fd, rel)
                        finally:
                            with suppress(OSError):
                                os.close(sub_fd)
                        if err is not None:
                            return err
                        continue
                    elif stat.S_ISREG(info.st_mode):
                        try:
                            ffd = os.open(name, file_flags, dir_fd=dir_fd)
                            mode, digest, fsize = _stream_hash_regular_fd(
                                ffd,
                                rel,
                                remaining_bytes=_MAX_MATERIALIZED_BYTES - state_counts[0],
                                deadline=deadline,
                                stop_requested=stop_requested,
                                expected_stat=info,
                            )
                        except (OSError, ValueError) as error:
                            return str(error)
                        state_counts[0] += fsize
                        observed[rel] = (mode, digest)
                    else:
                        return f"Unexpected special file in verified tree: {rel}"
                    if len(observed) > _MAX_MATERIALIZED_FILES:
                        return "Verified tree exceeds materialized file limit"
        except OSError as error:
            return str(error)
        return None

    try:
        root_fd = os.open(root, dir_flags)
    except OSError as error:
        return False, {}, str(error)
    try:
        err = _descend(root_fd, "")
    finally:
        with suppress(OSError):
            os.close(root_fd)
    if err is not None:
        return False, {}, err
    return True, dict(sorted(observed.items())), ""


def _walk_tree_manifest(
    root: Path,
    *,
    skip_git_dir: bool,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[bool, dict[str, tuple[str, str]], str]:
    """Stream-hash every file and symlink under root without following symlinks, enforcing byte/entry/control bounds."""
    if os.name == "posix" and os.open in os.supports_dir_fd:
        return _walk_tree_manifest_posix(
            root, skip_git_dir=skip_git_dir, deadline=deadline, stop_requested=stop_requested,
        )
    observed: dict[str, tuple[str, str]] = {}
    stack: list[Path] = [root]
    total_bytes = 0
    visited_entries = 0
    max_entries = _MAX_MATERIALIZED_FILES * 2
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    while stack:
        _check_capture_controls(deadline, stop_requested)
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    _check_capture_controls(deadline, stop_requested)
                    if skip_git_dir and current == root and entry.name == ".git":
                        continue
                    visited_entries += 1
                    if visited_entries > max_entries:
                        return False, {}, "Verified tree exceeds materialized entry limit"
                    child = Path(entry.path)
                    rel = child.relative_to(root).as_posix()
                    try:
                        info = child.lstat()
                    except OSError as error:
                        return False, {}, str(error)
                    if stat.S_ISLNK(info.st_mode):
                        try:
                            raw_target = os.readlink(child).encode("utf-8", errors="strict")
                        except (OSError, UnicodeEncodeError):
                            return False, {}, f"Verified tree contains non-UTF-8 symlink target: {rel}"
                        observed[rel] = ("120000", hashlib.sha256(raw_target).hexdigest())
                    elif stat.S_ISDIR(info.st_mode):
                        stack.append(child)
                        continue
                    elif stat.S_ISREG(info.st_mode):
                        try:
                            ffd = os.open(child, file_flags)
                            _mode, digest, fsize = _stream_hash_regular_fd(
                                ffd,
                                rel,
                                remaining_bytes=_MAX_MATERIALIZED_BYTES - total_bytes,
                                deadline=deadline,
                                stop_requested=stop_requested,
                                expected_stat=info,
                            )
                        except (OSError, ValueError) as error:
                            return False, {}, str(error)
                        total_bytes += fsize
                        observed[rel] = ("100644", digest)
                    else:
                        return False, {}, f"Unexpected special file in verified tree: {rel}"
                    if len(observed) > _MAX_MATERIALIZED_FILES:
                        return False, {}, "Verified tree exceeds materialized file limit"
        except OSError as error:
            return False, {}, str(error)
    return True, dict(sorted(observed.items())), ""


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


def _acceptance_outcome_path(run_dir: Path, agent_run_id: str) -> Path:
    return run_dir / "artifacts" / "workspace" / f"accept-{agent_run_id}.outcome.json"


def _persist_acceptance_outcome(
    run_dir: Path,
    agent_run_id: str,
    res: _AcceptanceExecResult,
    head: str,
    *,
    capture_context: dict[str, Any] | None = None,
    acceptance_receipt: dict[str, Any] | None = None,
    post_observed: bool = False,
) -> Path:
    path = _acceptance_outcome_path(run_dir, agent_run_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    expose = bool(
        (acceptance_receipt or {}).get("expose_output")
        or ((capture_context or {}).get("acceptance_spec") or {}).get("expose_output")
    )
    payload: dict[str, Any] = {
        "schema_version": 2,
        "agent_run_id": agent_run_id,
        "head": head,
        "exit_code": res.exit_code,
        "timed_out": res.timed_out,
        "wall_timed_out": res.wall_timed_out,
        "elapsed": res.elapsed,
        "sandboxed": res.sandboxed,
        "executed": res.executed,
        "tree_clean": res.tree_clean,
        "spawn_err": res.spawn_err,
        "sandbox_err": res.sandbox_err,
        "limit_reason": res.limit_reason,
        "stdout_sha256": hashlib.sha256(res.out_bytes).hexdigest(),
        "stderr_sha256": hashlib.sha256(res.err_bytes).hexdigest(),
        "stdout_bytes": len(res.out_bytes),
        "stderr_bytes": len(res.err_bytes),
        "stdout_truncated": res.out_trunc,
        "stderr_truncated": res.err_trunc,
        "post_observed": post_observed,
    }
    if capture_context is not None:
        payload["capture_context"] = capture_context
    if acceptance_receipt is not None:
        payload["acceptance_receipt"] = acceptance_receipt
    if expose:
        payload["stdout_text"] = res.out_bytes.decode("utf-8", errors="replace")
        payload["stderr_text"] = res.err_bytes.decode("utf-8", errors="replace")
    write_atomic_bytes(path, canonical_json_bytes(payload), mode=0o600, exclusive=False)
    return path


def _acceptance_base_receipt(spec: dict[str, Any], end_head: str | None) -> dict[str, Any]:
    return {
        "argv": list(spec["argv"]),
        "isolation": str(spec.get("isolation") or "detached-worktree"),
        "timeout_seconds": int(spec["timeout_seconds"]),
        "expose_output": bool(spec.get("expose_output", False)),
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


def _run_acceptance_command(
    run_dir: Path,
    agent_run_id: str,
    resolved_ws: Path,
    end_head: str | None,
    spec: dict[str, Any],
    *,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
    capture_context: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str, str]:
    """Execute host-owned acceptance_command at round_end_head against verified read-only materialization under Landlock."""
    argv = list(spec["argv"])
    isolation = str(spec.get("isolation") or "detached-worktree")
    timeout_seconds = int(spec["timeout_seconds"])
    base = _acceptance_base_receipt(spec, end_head)
    # Gate unsupported hosts BEFORE inspecting candidate HEAD, status, tree paths, or materializing files.
    host_sandbox_ok, host_sandbox_err = _probe_acceptance_host_sandbox(excluded_roots=(resolved_ws,))
    if not host_sandbox_ok:
        return {**base, "reason": host_sandbox_err or "sandbox_unavailable"}, "", ""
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
    policy_dir = scratch_parent / f"policy-{agent_run_id}-{attempt_token}"
    created_dirs: list[tuple[Path, int | None, int | None]] = []
    # Journal reservation BEFORE creating directories so crash recovery always knows ownership.
    mat_rec_path = _record_acceptance_materialization(
        run_dir, agent_run_id, parent_dir=scratch_parent,
        mat_dir=mat_dir, scratch_dir=scratch_dir, policy_dir=policy_dir, attempt_token=attempt_token,
    )
    with ExitStack() as stack:
        def _cleanup_mat(
            parent: Path = scratch_parent, rec_path: Path = mat_rec_path,
        ) -> None:
            nonlocal cleanup_ok
            all_ok = True
            for d_path, d_dev, d_ino in reversed(created_dirs):
                if not _remove_materialized_dir_at(parent, d_path.name, expected_dev=d_dev, expected_ino=d_ino):
                    all_ok = False
            if all_ok:
                with suppress(OSError):
                    rec_path.unlink(missing_ok=True)
            else:
                cleanup_ok = False

        stack.callback(_cleanup_mat)
        for d_path in (scratch_dir, mat_dir, policy_dir):
            d_path.mkdir(mode=0o700, exist_ok=False)
            d_st = d_path.lstat() if os.name == "posix" else None
            created_dirs.append((d_path, d_st.st_dev if d_st else None, d_st.st_ino if d_st else None))
        _record_acceptance_materialization(
            run_dir, agent_run_id, parent_dir=scratch_parent,
            mat_dir=mat_dir, scratch_dir=scratch_dir, policy_dir=policy_dir, attempt_token=attempt_token,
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
            workspace_dir=resolved_ws,
            policy_dir=policy_dir,
        )
        # Persist terminal outcome durably (never silently suppressed) before post-tree observation.
        _persist_acceptance_outcome(
            run_dir, agent_run_id, res, end_head,
            capture_context=capture_context, post_observed=False,
        )
        try:
            mutated, post_head, post_dirty, post_err = _observe_post_tree(
                mat_dir, resolved_ws, end_head, isolation, pre_ignored, mat_manifest, stop_requested,
            )
        except (CaptureTimeoutError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            mutated, post_head, post_dirty, post_err = True, None, [], f"post_tree_check_failed: {str(error)[:120]}"
    executed = res.executed and res.spawn_err is None and res.sandbox_err is None and res.sandboxed
    reason = _acceptance_result_reason(res, mutated=mutated, post_err=post_err, cleanup_ok=cleanup_ok)
    passed = (
        executed
        and res.sandboxed
        and res.tree_clean
        and cleanup_ok
        and not mutated
        and not res.timed_out
        and res.limit_reason is None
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
    _persist_acceptance_outcome(
        run_dir, agent_run_id, res, end_head,
        capture_context=capture_context, acceptance_receipt=receipt, post_observed=True,
    )
    expose = bool(base.get("expose_output"))
    out_text = res.out_bytes.decode("utf-8", errors="replace") if expose else ""
    err_text = res.err_bytes.decode("utf-8", errors="replace") if expose else ""
    return receipt, out_text, err_text


def _acceptance_result_reason(
    res: _AcceptanceExecResult, *, mutated: bool, post_err: str, cleanup_ok: bool,
) -> str:
    if res.sandbox_err is not None and not (
        res.timed_out and res.sandbox_err == "sandbox_enforcement_failed: launcher exited before sandbox ACK"
    ):
        return res.sandbox_err
    if res.spawn_err is not None:
        return f"spawn_error: {res.spawn_err}"
    if res.limit_reason is not None:
        return f"resource_limit_exceeded:{res.limit_reason}"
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


def _publish_evidence_bytes(root: Path, locator: str, raw: bytes) -> None:
    target = root / relative_path(locator, "Captured evidence")
    with fixed_directory(target.parent, "Captured evidence", create=True), pinned_directory(target.parent) as fd:
        try:
            _link_exclusive_sealed(target, raw, [], dir_fd=fd)
        except FileExistsError:
            _verify_existing_sealed(target.parent, target.name, raw, len(raw), dir_fd=fd)


def _evidence_name(rel: str) -> str:
    try:
        relative_path(rel, "Evidence")
        if (len(rel.encode()) <= 960 and rel.split("/")[0].lower() not in {"index.md", "contents.md", "_encoded"}):
            return rel
    except ValueError:
        pass
    return "_encoded/" + hashlib.sha256(rel.encode()).hexdigest()


def _evidence_index(rows: list[str], receipt: dict) -> tuple[str, str | None]:
    omitted = receipt["evidence_omitted_files"]
    header = (f"# Captured evidence · {len(rows)} files · omitted {omitted if omitted is not None else 'unknown'}"
              f" · oversized directories {receipt['evidence_oversized_dirs']} · read failures {receipt['evidence_read_failures']}\n"
              "Path | Bytes | SHA-256 | Tier | Preview\n---|---:|---|---:|---\n")
    full = header + "".join(rows)
    if len(full.encode()) <= 4096:
        return full, None
    footer = "\nFull table including all digests and previews in CONTENTS.md\n"
    page = header.split("\n", 1)[0] + "\n"
    for row in rows:
        name, size, _, tier, _ = row.split(" | ", 4)
        label = f"- {name} ({size} bytes, tier {tier})\n"
        if len((page + label + footer).encode()) > 4096:
            break
        page += label
    return page + footer, full


def _publish_evidence_view(run_dir: Path, request: CaptureRequest, collection: _DropCollection, receipt: dict) -> tuple[str, str]:
    root = run_dir / "artifacts/workspace"
    prefix = f"evidence-{request.agent_run_id}"
    handles = {}
    rows = []
    store = LocalReadOnlyArtifactStore()

    def publish(name, raw, media_type="text/plain"):
        locator = f"{prefix}/{name}"
        _publish_evidence_bytes(root, locator, raw)
        handle = store.register(root, locator, media_type=media_type, sealed_readonly=True,
                                provenance={"run_id": request.agent_run_id}, block_table_dir=root.parent / "blocks")
        if handle["sha256"] != hashlib.sha256(raw).hexdigest() or handle["size_bytes"] != len(raw):
            raise ValueError("Evidence changed before sealing")
        handles[name] = handle
        return handle["sha256"]

    deadline = None if receipt.get("acceptance_check") else request.deadline
    for rel, body, size, clipped in collection.files:
        _check_capture_controls(deadline, request.stop_requested)
        raw = collection.binary.get(rel, body.encode())
        name = _evidence_name(rel)
        digest = publish(name, raw, "application/octet-stream" if rel in collection.binary else "text/plain")
        tier = _file_tier(PurePosixPath(rel).name, size)
        preview = " ".join(body[:96].split())[:64].replace("|", "&#124;").replace("`", "&#96;")
        label = f"{len(raw)} of {size} (clipped)" if clipped else str(len(raw))
        rows.append(f"{name.replace(chr(96), '&#96;')} | {label} | {digest} | {tier} | {preview}\n")
    index, overflow = _evidence_index(rows, receipt)
    publish("INDEX.md", index.encode())
    if overflow:
        publish("CONTENTS.md", overflow.encode())
    manifest = canonical_json_bytes(handles)
    if len(manifest) > _MAX_RECEIPT_SIDECAR_BYTES:
        raise ValueError("Evidence manifest exceeds capture capacity")
    _publish_evidence_bytes(root, prefix + ".json", manifest)
    return hashlib.sha256(manifest).hexdigest(), index


def evidence_handles(root: Path, receipt: dict, *, verify: bool) -> dict:
    """Recover only the individually sealed files bound by the original workspace digest."""
    if "evidence_manifest_sha256" not in receipt:
        return {}
    prefix = f"evidence-{receipt['agent_run_id']}"
    with fixed_file(root, prefix + ".json", "Evidence manifest") as (stream, info):
        raw = stream.read(_MAX_RECEIPT_SIDECAR_BYTES + 1)
        if info.st_mode & 0o222 or hashlib.sha256(raw).hexdigest() != receipt["evidence_manifest_sha256"]:
            raise ValueError("Evidence manifest differs from the workspace receipt")
    handles = json.loads(raw)
    if not isinstance(handles, dict) or "INDEX.md" not in handles or len(handles) > MAX_EVIDENCE_FILES + 2:
        raise ValueError("Invalid evidence directory inventory")
    for name, handle in handles.items():
        if not isinstance(handle, dict) or handle.get("locator") != f"{prefix}/{name}" or handle.get("sealed_readonly") is not True:
            raise ValueError("Evidence file belongs to a different capture")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=root, block_table_dir=root.parent / "blocks",
                                                verify_all_blocks=True)
    return handles


def _index_reserve(request: CaptureRequest, evidence_count: int) -> int:
    # Title, header, two diff entries, optional acceptance streams and bounded evidence labels.
    return 384 + (288 if request.acceptance_command is not None else 0) + evidence_count * 224


def _indexed_capture(request: CaptureRequest, receipt: dict, sections: list[str]) -> str:
    header = _format_capture_header(request, receipt)
    title, rest = header.split("\n", 1)
    # The index itself occupies a blank line, heading, header entry and one line per block.
    end = header.count("\n") + 1 + 3 + len(sections)
    index = ["", "## Section Index", f"- L1-L{end} Header"]
    for section in sections:
        start = end + 1
        end += line_break_count(section.encode())
        label = section.split("\n", 2)[1].removeprefix("## ").replace("\r", " ")
        index.append(f"- L{start}-L{end} {label.encode()[:192].decode(errors='ignore')}")
    return "\n".join([title, *index, rest]) + "".join(sections) + "\n"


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
) -> tuple[list[str], list[dict[str, Any]], bool]:
    budget = max(0, body_budget)
    body_sections: list[str] = []

    def _append_section(header: str, fence: str, text: str, already_truncated: bool) -> tuple[bool, bool]:
        nonlocal budget
        if not text.strip():
            return False, already_truncated
        overhead = _section_overhead(header, fence)
        if budget <= overhead + 128:
            return False, True
        fitted, clipped = _truncate_utf8(text.rstrip(), budget - overhead)
        truncated = already_truncated or clipped
        suffix = " (truncated)" if truncated else ""
        block = f"\n{header}{suffix}\n```{fence}\n{fitted.rstrip()}\n```"
        budget -= len(block.encode("utf-8"))
        body_sections.append(block)
        return True, truncated

    label = round_start_head or "empty-tree"
    _, diff_truncated = _append_section(f"## Round Diff vs {label}", "diff", *round_diff)
    if baseline_head and baseline_head != round_start_head and base_diff[0] != round_diff[0]:
        _, base_truncated = _append_section(f"## Cumulative Diff vs Baseline {baseline_head}", "diff", *base_diff)
        diff_truncated |= base_truncated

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
    inline_remaining = 32768
    for idx, (rel, body, orig_size, truncated) in enumerate(dropped):
        receipt_path = inventory_paths[idx] if inventory_paths is not None else rel
        header = _evidence_header(rel, orig_size)
        retained = len(body.encode())
        if retained <= inline_remaining and (_file_tier(PurePosixPath(rel).name, orig_size) == 0 or len(dropped) == 1):
            appended, _ = _append_section(header, "text", body, truncated)
            if appended:
                inline_remaining -= retained
        # The sealed evidence view retains files independently of optional inline excerpts.
        included, final_trunc = bool(body) or orig_size == 0, truncated
        inventory.append({
            "path": receipt_path,
            "bytes": orig_size,
            "included": included,
            "truncated": included and final_trunc,
        })
    return body_sections, inventory, diff_truncated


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
) -> tuple[dict[str, Any], list[str], int]:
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
        # The longest notice assumes all sections clipped and worst-case omission count. JSON false takes one more byte than true.
        worst = {
            **candidate,
            "captured_evidence_files": worst_inventory,
            "diff_truncated": True,
            "truncated_evidence_files": len(dropped),
            "evidence_discovery_incomplete": False,
            "evidence_omitted_files": max(int(candidate.get("evidence_omitted_files") or 0), _MAX_WALK_ENTRIES),
        }
        header_bytes = len(_format_capture_header(request, worst).encode("utf-8")) + _index_reserve(request, len(dropped))
        worst["diff_truncated"] = False
        worst["evidence_discovery_incomplete"] = candidate.get("evidence_discovery_incomplete", False)
        worst["evidence_omitted_files"] = candidate.get("evidence_omitted_files")
        if max(header_bytes, _sidecar_size_upper_bound(request, worst)) <= _MAX_RECEIPT_SIDECAR_BYTES:
            return candidate, inventory_paths, header_bytes + 1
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
    temp_name = make_publish_temp_name(name)
    temp_created = False
    recorded = False

    def _mark_linked() -> None:
        nonlocal recorded
        if not recorded:
            created_names.append(name)
            recorded = True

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
        publish_exclusive_at(dir_fd, temp_name, name, on_linked=_mark_linked)
        temp_created = False
        _mark_linked()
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


def _is_unobserved_sandbox_unavailable_receipt(receipt: dict[str, Any]) -> bool:
    acc = receipt.get("acceptance_check")
    return (
        receipt.get("git_status_ok") is False
        and receipt.get("git_observations_ok") is False
        and receipt.get("round_end_head") is None
        and isinstance(acc, dict)
        and str(acc.get("reason", "")).startswith("sandbox_unavailable")
    )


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
    git_status_valid = receipt.get("git_status_ok") is True or _is_unobserved_sandbox_unavailable_receipt(receipt)
    if (
        not isinstance(receipt, dict)
        or receipt.get("instance") != instance
        or receipt.get("agent_run_id") != run_id
        or type(receipt.get("round")) is not int
        or receipt.get("round") != round_num
        or not git_status_valid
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


_CAPTURE_TITLE = "Bounded Workspace Diff and Evidence"


def _capture_notice(receipt: dict[str, Any]) -> list[str]:
    issues = []
    if receipt.get("diff_truncated"):
        issues.append("diff truncated")
    if count := receipt.get("truncated_evidence_files"):
        issues.append(f"{count} evidence file{'s' if count != 1 else ''} clipped")
    if receipt.get("evidence_discovery_incomplete"):
        issues.append("discovery incomplete (omitted count unknown)")
    elif omitted := receipt.get("evidence_omitted_files"):
        issues.append(f"{omitted} evidence file{'s' if omitted != 1 else ''} omitted (collection limit reached)")
    elif receipt.get("evidence_collection_limit_reached"):
        issues.append("collection limit reached (omitted count unknown)")
    if failures := receipt.get("evidence_read_failures"):
        issues.append(f"{failures} read failure{'s' if failures != 1 else ''}")
    return ["Bounded capture — " + ", ".join(issues)] if issues else []


def _format_capture_header(request: CaptureRequest, receipt: dict[str, Any]) -> str:
    _validate_capture_request_identity(request)
    return "\n".join([
        f"# {_CAPTURE_TITLE} (Round {request.round_num}, {request.instance}, attempt {request.agent_run_id})",
        *_capture_notice(receipt),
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


_META_TMP_RE = re.compile(r"^(?:\.meta\.[0-9]+\.[0-9]+\.tmp|\.pending-[A-Za-z0-9._-]+)$")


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
    tmp_name = make_publish_temp_name(meta_name)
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
    mcp.verify_repo_materialization(view, check_git=view.get("mode") == "git-objects")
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


def _materialize_verified_repo_view(
    workspace_dir: Path,
    commit: str,
    dest: Path,
    *,
    parent_fd: int | None = None,
) -> dict[str, Any]:
    """Materialize a reviewer repository snapshot from the cryptographically verified Git object chain."""
    from ergora.agents import mcp

    return mcp.materialize_verified_repo_view(workspace_dir, commit, dest, parent_fd=parent_fd)


def _freeze_repo_view_posix(run_dir: Path, workspace_dir: Path, commit: str, *, check_only: bool = False) -> str | None:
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
                view = _materialize_verified_repo_view(workspace_dir, commit, dest, parent_fd=repo_fd)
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
            view = _materialize_verified_repo_view(workspace_dir, commit, dest)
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
    process: subprocess.Popen[Any],
    max_out_bytes: int,
    step_deadline: float,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
    *,
    kill_proc: Callable[[subprocess.Popen[Any]], None] = _kill_git_proc,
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
                kill_proc(process)
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.wait(timeout=_READER_JOIN_TIMEOUT)
                _check_capture_controls(deadline, stop_requested)
                msg = f"repository snapshot timed out ({io_err})" if io_err else "repository snapshot timed out"
                return bytes(out_buf), bytes(err_buf), truncated, msg
            if exited and not sel.get_map():
                break
            if exited and drain_deadline is not None and now >= drain_deadline:
                kill_proc(process)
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
                        kill_proc(process)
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
    subreaper_fds: list[int | None] = [None, None]
    cleanup_confirmed: list[bool | None] = [None]
    reported_rc: list[int | None] = [None]
    use_subreaper = sys.platform == "linux"
    if use_subreaper:
        process, control_w, cleanup_r, startup_outcome, _, _, _ = processes.spawn_linux_subreaper_process(
            cmd,
            cwd_path,
            env,
            stdin_handle=subprocess.DEVNULL,
            stdout_handle=subprocess.PIPE,
            stderr_handle=subprocess.PIPE,
            lock_fd=None,
            deadline=step_deadline,
            should_stop=stop_requested,
            text=False,
            detach_stderr=True,
        )
        subreaper_fds[0], subreaper_fds[1] = control_w, cleanup_r
    else:
        startup_outcome = "ok"
        process = subprocess.Popen(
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

    def _stop_helper(proc: subprocess.Popen[Any]) -> None:
        if use_subreaper:
            cw, cr = subreaper_fds[0], subreaper_fds[1]
            subreaper_fds[0] = subreaper_fds[1] = None
            if cw is not None or cr is not None:
                cleanup_confirmed[0] = processes.stop_linux_subreaper_process(proc, cw, cleanup_r=cr)
                if (rc := processes.pop_linux_subreaper_returncode(proc)) is not None:
                    reported_rc[0] = rc
            return
        _kill_git_proc(proc)

    try:
        if startup_outcome != "ok":
            _stop_helper(process)
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=_READER_JOIN_TIMEOUT)
            _check_capture_controls(deadline, stop_requested)
            if startup_outcome == "aborted_unconfirmed":
                return False, b"", False, "repository snapshot subreaper aborted with unconfirmed subtree cleanup"
            if cleanup_confirmed[0] is False:
                return False, b"", False, "repository snapshot failed with unconfirmed subtree cleanup"
            return False, b"", False, "repository snapshot timed out"
        raw_out, raw_err, truncated, drain_err = _drain_process_posix(
            process, max_out_bytes, step_deadline, deadline, stop_requested, kill_proc=_stop_helper,
        )
    except BaseException:
        _stop_helper(process)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=_READER_JOIN_TIMEOUT)
        raise
    finally:
        if use_subreaper:
            _stop_helper(process)
        elif process.poll() is None:
            _kill_git_proc(process)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=_READER_JOIN_TIMEOUT)
        for stream in (process.stdout, process.stderr):
            with suppress(OSError):
                stream.close()
    _check_capture_controls(deadline, stop_requested)
    if use_subreaper and cleanup_confirmed[0] is not True:
        return False, b"", truncated, "repository snapshot subtree cleanup was unconfirmed"
    if drain_err is not None:
        return False, b"", truncated, drain_err
    if truncated:
        return False, b"", True, "repository view metadata exceeds 2 MiB limit"
    effective_rc = reported_rc[0] if reported_rc[0] is not None else process.returncode
    if effective_rc != 0:
        detail = raw_err.decode("utf-8", errors="replace").strip().splitlines()
        return False, b"", False, (detail[-1] if detail else f"snapshot exited {effective_rc}")[:256]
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

    diff_paths: set[str] = set()

    def _diff(base: str | None, context: int) -> tuple[str, tuple[str, bool]]:
        if not base:
            return "", ("", False)
        args = ["diff", "--no-ext-diff", "--no-textconv"]
        ok, out, truncated, err = _run_git(
            resolved_ws, [*args, "--raw", "--numstat", "-z", "--no-abbrev", "--patch", f"-U{context}", base, "--"],
            max_bytes=MAX_DIFF_BYTES + _MAX_RECEIPT_SIDECAR_BYTES, **git_kw,
        )
        if not ok:
            raise ValueError(f"Workspace git diff failed: {err}")
        changes, _, patch = parse_diff(out.encode("utf-8", errors="surrogateescape"))
        diff_paths.update(name.decode() for change in changes for name in (change.first, change.last))
        text, clipped = _truncate_utf8(patch.decode(errors="replace"), MAX_DIFF_BYTES)
        stat = _git_text([*args, "--stat", base, "--"])[0]
        return stat, (text, truncated or clipped)

    def _git_text(args: list[str]) -> tuple[str, bool]:
        ok, out, trunc, err = _run_git(resolved_ws, args, max_bytes=32768, **git_kw)
        if not ok:
            git_errors.append(f"git {' '.join(args[:2])}: {err}")
        return out, trunc

    empty_tree = (
        _empty_tree_hash(resolved_ws, **git_kw)
        if end_head and (request.round_start_head is None or request.baseline_head is None) else None
    )
    log = ["log", "--no-textconv", *(["--format=%H", "-n", "500"] if request.strip_commit_subjects else ["--oneline"])]
    revision = f"{request.round_start_head}..HEAD" if request.round_start_head else "HEAD"
    round_log, round_log_trunc = _git_text([*log, revision]) if end_head else ("", False)
    round_stat, round_diff = _diff(request.round_start_head or empty_tree, 12)
    if request.baseline_head and request.baseline_head == request.round_start_head:
        base_log, base_log_trunc, base_stat, base_diff = round_log, round_log_trunc, round_stat, ("", False)
    else:
        base_log, base_log_trunc = (
            _git_text([*log, f"{request.baseline_head}..HEAD"]) if request.baseline_head and end_head else ("", False)
        )
        base_stat, base_diff = _diff(request.baseline_head, 6)
    round_diff_bytes = (len(round_diff[0].encode("utf-8")) + 128) if round_diff[0].strip() else 0
    base_diff_bytes = (
        (len(base_diff[0].encode("utf-8")) + 128)
        if (request.baseline_head and request.baseline_head != request.round_start_head
            and base_diff[0] != round_diff[0] and base_diff[0].strip())
        else 0
    )
    acceptance_reserve = (2 * _MAX_ACCEPTANCE_OUTPUT_BYTES + 2048) if request.acceptance_command is not None else 0
    header_allowance = _index_reserve(request, MAX_EVIDENCE_FILES) + 4096
    evidence_byte_budget = max(0, MAX_WORKSPACE_ARTIFACT_BYTES - round_diff_bytes - base_diff_bytes - acceptance_reserve - header_allowance)
    collection = _collect_drop_files(
        request.evidence_drop_dir,
        expected_identity=request.expected_drop_identity,
        byte_budget=evidence_byte_budget,
        **git_kw,
    )

    if request.interrupted_status and not collection.files and (
        not end_head or end_head == request.round_start_head or status_short.strip()
    ):
        raise NoSurvivingWork
    metrics = slice_metrics.change_metrics(
        lambda args: _run_git_bytes(resolved_ws, args, **git_kw),
        start=request.round_start_head or empty_tree, baseline=request.baseline_head or empty_tree,
        head=end_head, policy=request.slice_policy, instance=request.instance,
    )
    base_receipt: dict[str, Any] = {
        "change_metrics": metrics,
        **({"native_interruption": {"status": request.interrupted_status}} if request.interrupted_status else {}),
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
        "diff_paths": sorted(diff_paths),
        "evidence_paths": [rel for rel, *_ in collection.files],
        "evidence_entries_examined": collection.visited,
        "evidence_files_discovered": collection.discovered_files,
        "evidence_discovery_incomplete": collection.discovery_incomplete,
        "evidence_oversized_dirs": collection.oversized_dirs,
        "evidence_walk_exhausted": collection.walk_exhausted,
        "evidence_omitted_files": (
            None
            if collection.discovery_incomplete
            else (collection.omitted_by_count + collection.omitted_by_budget)
        ),
        "evidence_omitted_by_count": collection.omitted_by_count,
        "evidence_omitted_by_budget": collection.omitted_by_budget,
        "evidence_omitted_during_fitting": 0,
        "evidence_collection_limit_reached": collection.limit_reached,
        "evidence_read_failures": collection.read_failures,
    }
    acceptance_output: tuple[dict[str, Any], str, str] | None = None
    if request.acceptance_command is not None:
        if request.stop_requested is not None and request.stop_requested():
            raise CaptureStoppedError("Stopped before host acceptance_command execution")
        capture_context = {
            "round": request.round_num,
            "instance": request.instance,
            "agent_run_id": request.agent_run_id,
            "workspace_dir": str(resolved_ws),
            "workspace_identity": verified_identity,
            "baseline_head": request.baseline_head,
            "round_start_head": request.round_start_head,
            "acceptance_spec": dict(request.acceptance_command),
            "change_metrics": metrics,
        }
        acceptance_output = _run_acceptance_command(
            run_dir,
            request.agent_run_id,
            resolved_ws,
            end_head,
            request.acceptance_command,
            deadline=request.deadline,
            stop_requested=request.stop_requested,
            capture_context=capture_context,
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
        except (CaptureTimeoutError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            post_ok, post_short, post_err = False, "", f"post-acceptance git status failed: {str(error)[:120]}"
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
        except (CaptureTimeoutError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            if acceptance_output is not None:
                ws_repo_skipped = "wall_timeout" if isinstance(error, CaptureTimeoutError) else "post_enrichment_failed"
            else:
                raise
    if ws_repo_view is not None:
        base_receipt["workspace_repo_view"] = ws_repo_view
    elif ws_repo_skipped is not None:
        base_receipt["workspace_repo_view_skipped"] = ws_repo_skipped
    if request.strip_commit_subjects:
        raw_round_commits = _parse_commit_id_lines(round_log, truncated=round_log_trunc)
        raw_base_commits = _parse_commit_id_lines(base_log, truncated=base_log_trunc)
    else:
        raw_round_commits = [line for line in round_log.split("\n") if line.strip()]
        raw_base_commits = [line for line in base_log.split("\n") if line.strip()]
    index = ""
    if collection.files:
        digest, index = _publish_evidence_view(run_dir, request, collection, base_receipt)
        base_receipt["evidence_manifest_sha256"] = digest
    receipt, inventory_paths, header_reserve = _fit_receipt_to_budget(
        request,
        base_receipt,
        raw_git_errors=git_errors,
        raw_status_lines=[line for line in status_short.splitlines() if line.strip()],
        raw_round_commits=raw_round_commits,
        raw_base_commits=raw_base_commits,
        raw_round_stat=round_stat.strip(),
        raw_base_stat=base_stat.strip(),
        dropped=collection.files,
    )
    body_sections, inventory, diff_truncated = _build_body_sections(
        body_budget=MAX_WORKSPACE_ARTIFACT_BYTES - header_reserve - len(index.encode()) - 256,
        round_start_head=request.round_start_head,
        baseline_head=request.baseline_head,
        round_diff=round_diff,
        base_diff=base_diff,
        dropped=collection.files,
        inventory_paths=inventory_paths,
        acceptance_output=acceptance_output,
    )
    if index:
        body_sections.append(f"\n## Evidence directory · workspace/evidence-{request.agent_run_id}/INDEX.md\n```text\n{index.rstrip()}\n```")
    omitted = sum(not item["included"] for item in inventory)
    if omitted:
        receipt["evidence_omitted_during_fitting"] = omitted
        receipt["evidence_collection_limit_reached"] = True
        if receipt["evidence_omitted_files"] is not None:
            receipt["evidence_omitted_files"] += omitted
    receipt["captured_evidence_files"] = inventory
    receipt["diff_truncated"] = diff_truncated
    receipt["truncated_evidence_files"] = sum(item["truncated"] for item in inventory)
    markdown = _indexed_capture(request, receipt, body_sections)
    seal_request = request
    if acceptance_output is not None:
        if request.stop_requested is not None and request.stop_requested():
            raise CaptureStoppedError("Stopped before sealing workspace capture")
        seal_request = replace(request, deadline=None)
    else:
        _check_capture_controls(request.deadline, request.stop_requested)
    sealed = _register_workspace_capture(
        run_dir, seal_request, markdown, receipt, allow_finish_on_deadline=(acceptance_output is not None),
    )
    if acceptance_output is not None:
        with suppress(OSError):
            _acceptance_outcome_path(run_dir, request.agent_run_id).unlink(missing_ok=True)
    return sealed


_MAX_OUTCOME_JOURNAL_BYTES = 1024 * 1024


def _load_validated_outcome_journal(root: Path, agent_run_id: str) -> dict[str, Any] | None:
    name = f"accept-{agent_run_id}.outcome.json"
    if not os.path.lexists(root / name):
        return None
    try:
        with fixed_file(root, name, "Acceptance outcome journal") as (stream, details):
            if details.st_size > _MAX_OUTCOME_JOURNAL_BYTES:
                return None
            raw = stream.read(_MAX_OUTCOME_JOURNAL_BYTES + 1)
        if len(raw) > _MAX_OUTCOME_JOURNAL_BYTES:
            return None
        parsed = parse_json(raw.decode("utf-8"), "Acceptance outcome journal", finite=True, bounded=True)
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict) or parsed.get("agent_run_id") != agent_run_id:
        return None
    if type(parsed.get("schema_version")) is not int or parsed["schema_version"] != 2:
        raise ValueError("Unsupported acceptance outcome journal version")
    if not isinstance(parsed.get("head"), str) or not isinstance(parsed.get("stdout_sha256"), str) or not isinstance(parsed.get("stderr_sha256"), str):
        return None
    return parsed


def _outcome_matches_embedded(outcome: dict[str, Any], embedded: dict[str, Any]) -> bool:
    acc = embedded.get("acceptance_check")
    if not isinstance(acc, dict):
        return False
    base_ok = (
        acc.get("head") == outcome.get("head")
        and acc.get("exit_code") == outcome.get("exit_code")
        and acc.get("timed_out") == outcome.get("timed_out")
        and acc.get("sandboxed") == outcome.get("sandboxed")
        and acc.get("executed") == outcome.get("executed")
        and acc.get("stdout_sha256") == outcome.get("stdout_sha256")
        and acc.get("stderr_sha256") == outcome.get("stderr_sha256")
        and acc.get("stdout_bytes") == outcome.get("stdout_bytes")
        and acc.get("stderr_bytes") == outcome.get("stderr_bytes")
    )
    if not base_ok:
        return False
    rec = outcome.get("acceptance_receipt")
    if isinstance(rec, dict):
        return (
            acc.get("passed") == rec.get("passed")
            and acc.get("mutated_workspace") == rec.get("mutated_workspace")
            and acc.get("reason") == rec.get("reason")
        )
    return True


def _seal_capture_from_outcome_journal(run_dir: Path, agent_run_id: str, outcome: dict[str, Any]) -> bool:
    ctx = outcome.get("capture_context")
    if not isinstance(ctx, dict):
        return False
    instance = ctx.get("instance")
    round_num = ctx.get("round")
    ws_dir = ctx.get("workspace_dir")
    ws_ident = ctx.get("workspace_identity")
    spec = ctx.get("acceptance_spec")
    if (
        not isinstance(instance, str)
        or type(round_num) is not int
        or round_num < 1
        or not isinstance(ws_dir, str)
        or not isinstance(ws_ident, dict)
        or not isinstance(spec, dict)
    ):
        return False
    acc = outcome.get("acceptance_receipt")
    if not isinstance(acc, dict):
        base = _acceptance_base_receipt(spec, outcome["head"])
        sandboxed = bool(outcome.get("sandboxed"))
        executed = bool(outcome.get("executed")) and outcome.get("spawn_err") is None and outcome.get("sandbox_err") is None and sandboxed
        reason = (
            str(outcome["sandbox_err"]) if outcome.get("sandbox_err")
            else f"spawn_error: {outcome['spawn_err']}" if outcome.get("spawn_err")
            else f"resource_limit_exceeded:{outcome['limit_reason']}" if outcome.get("limit_reason")
            else "process_tree_cleanup_failed" if not outcome.get("tree_clean")
            else "wall_timeout" if outcome.get("wall_timed_out")
            else "timed_out" if outcome.get("timed_out")
            else "recovered_before_post_tree_check"
        )
        acc = {
            **base,
            "executed": executed,
            "passed": False,
            "reason": reason,
            "exit_code": outcome.get("exit_code"),
            "timed_out": bool(outcome.get("timed_out")),
            "mutated_workspace": True,
            "post_head": None,
            "elapsed_seconds": float(outcome.get("elapsed", 0.0)),
            "sandboxed": sandboxed,
            "stdout_sha256": outcome["stdout_sha256"],
            "stderr_sha256": outcome["stderr_sha256"],
            "stdout_bytes": int(outcome.get("stdout_bytes", 0)),
            "stderr_bytes": int(outcome.get("stderr_bytes", 0)),
            "stdout_truncated": bool(outcome.get("stdout_truncated", False)),
            "stderr_truncated": bool(outcome.get("stderr_truncated", False)),
            "needs_reconciliation": not bool(outcome.get("tree_clean")),
        }
    req = CaptureRequest(
        round_num=round_num,
        instance=instance,
        agent_run_id=agent_run_id,
        baseline_head=ctx.get("baseline_head"),
        round_start_head=ctx.get("round_start_head"),
        evidence_drop_dir=None,
        expected_identity=ws_ident,
        acceptance_command=spec,
    )
    recovered_receipt: dict[str, Any] = {
        "round": round_num,
        "instance": instance,
        "agent_run_id": agent_run_id,
        "workspace_dir": ws_dir,
        "workspace_identity": ws_ident,
        "baseline_head": ctx.get("baseline_head"),
        "round_start_head": ctx.get("round_start_head"),
        "round_end_head": outcome["head"],
        "change_metrics": ctx.get("change_metrics"),
        "git_status_ok": True,
        "git_observations_ok": False,
        "post_acceptance_status_ok": False,
        "git_errors": ["recovered_from_outcome_journal"],
        "git_status_short": [],
        "round_commits": [],
        "commits_since_baseline": [],
        "round_diff_stat": "",
        "baseline_diff_stat": "",
        "captured_evidence_files": [],
        "diff_paths": [],
        "evidence_paths": [],
        "acceptance_check": acc,
        "workspace_repo_view_skipped": "recovered_from_outcome",
    }
    out_text = outcome.get("stdout_text", "") if isinstance(outcome.get("stdout_text"), str) else ""
    err_text = outcome.get("stderr_text", "") if isinstance(outcome.get("stderr_text"), str) else ""
    header_reserve = len(_format_capture_header(req, recovered_receipt).encode("utf-8")) + 1 + _index_reserve(req, 0)
    body_sections, _, _ = _build_body_sections(
        body_budget=MAX_WORKSPACE_ARTIFACT_BYTES - header_reserve,
        round_start_head=req.round_start_head,
        baseline_head=req.baseline_head,
        round_diff=("", False),
        base_diff=("", False),
        dropped=[],
        inventory_paths=[],
        acceptance_output=(acc, out_text, err_text),
    )
    markdown = _indexed_capture(req, recovered_receipt, body_sections)
    _register_workspace_capture(run_dir, req, markdown, recovered_receipt, allow_finish_on_deadline=True)
    with suppress(OSError):
        _acceptance_outcome_path(run_dir, agent_run_id).unlink(missing_ok=True)
    return True


def _resume_missing_capture_sidecar(run_dir: Path, agent_run_id: str) -> bool:
    """Finish capture sealing if a crash occurred after durable outcome publication (before or after Markdown)."""
    staging = run_dir / "artifacts"
    root = staging / "workspace"
    locator = f"ws-{agent_run_id}.md"
    sidecar = f"ws-{agent_run_id}.receipt.json"
    if os.path.lexists(root / sidecar):
        return False
    outcome = _load_validated_outcome_journal(root, agent_run_id)
    if outcome is None:
        return False
    outcome_path = _acceptance_outcome_path(run_dir, agent_run_id)
    if not os.path.lexists(root / locator):
        try:
            return _seal_capture_from_outcome_journal(run_dir, agent_run_id, outcome)
        except (OSError, ValueError):
            return False
    try:
        with fixed_file(root, locator, "Workspace artifact") as (stream, details):
            if details.st_mode & 0o222:
                return False
            raw = stream.read(MAX_WORKSPACE_ARTIFACT_BYTES + 1)
        if len(raw) > MAX_WORKSPACE_ARTIFACT_BYTES:
            return False
        embedded = _extract_embedded_receipt_from_head(raw[:_MAX_RECEIPT_SIDECAR_BYTES])
        if embedded.get("agent_run_id") != agent_run_id or not isinstance(embedded.get("instance"), str):
            return False
        if not _outcome_matches_embedded(outcome, embedded):
            return False
        round_num = embedded.get("round")
        if type(round_num) is not int or round_num < 1:
            return False
        provenance = {"instance": embedded["instance"], "run_id": agent_run_id, "round": round_num}
        handle = LocalReadOnlyArtifactStore().register(
            root, locator, block_table_dir=staging / "blocks",
            media_type="text/markdown; charset=utf-8", format_hint="markdown",
            provenance=provenance, sealed_readonly=True,
        )
        expected_sha = hashlib.sha256(raw).hexdigest()
        if handle.get("sha256") != expected_sha or handle.get("size_bytes") != len(raw):
            return False
        artifact_entry = {**provenance, "uri": f"workspace/{locator}", "sha256": expected_sha, "size": len(raw), "handle": handle}
        receipt = {**embedded, "artifact_uri": artifact_entry["uri"], "artifact_sha256": expected_sha, "artifact_size": len(raw)}
        sidecar_raw = canonical_json_bytes({"schema_version": 1, "receipt": receipt, "artifact": artifact_entry}) + b"\n"
        if len(sidecar_raw) > _MAX_RECEIPT_SIDECAR_BYTES:
            return False
        created: list[str] = []
        with pinned_directory(root) as dir_fd, suppress(FileExistsError):
            _link_exclusive_sealed(root / sidecar, sidecar_raw, created, dir_fd=dir_fd, mode=0o400)
        with suppress(OSError):
            outcome_path.unlink(missing_ok=True)
        return True
    except (OSError, ValueError):
        return False


def _read_capture_sidecar(root: Path, agent_run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    sidecar = f"ws-{agent_run_id}.receipt.json"
    with fixed_file(root, sidecar, "Workspace capture receipt") as (stream, details):
        if details.st_mode & 0o222:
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


def verify_and_extract_embedded_receipt(root: Path, locator: str, expected_sha256: str, expected_size: int) -> dict[str, Any]:
    """Hash the sealed Markdown and extract its embedded receipt from ONE fixed_file open."""
    hasher = hashlib.sha256()
    head = bytearray()
    total = 0
    with fixed_file(root, locator, "Workspace artifact") as (stream, details):
        if details.st_mode & 0o222:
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
    if not os.path.lexists(root / f"ws-{agent_run_id}.receipt.json"):
        _resume_missing_capture_sidecar(run_dir, agent_run_id)
    receipt, artifact = _read_capture_sidecar(root, agent_run_id)
    uri, size, handle = workflow_definitions.validate_workspace_artifact_entry(artifact)
    checks = (
        artifact["instance"] == instance,
        artifact["run_id"] == agent_run_id,
        expected_round is None or artifact["round"] == expected_round,
        expected_artifact_sha256 is None or artifact["sha256"] == expected_artifact_sha256,
        receipt.get("instance") == instance,
        all(isinstance(receipt.get(key), list) and all(isinstance(path, str) and path for path in receipt[key])
            for key in ("diff_paths", "evidence_paths")),
        isinstance(receipt.get("captured_evidence_files"), list)
        and isinstance(receipt.get("evidence_paths"), list) and len(receipt["evidence_paths"]) == len(receipt["captured_evidence_files"]),
        receipt.get("agent_run_id") == agent_run_id,
        type(receipt.get("round")) is int and receipt.get("round") == artifact["round"],
        receipt.get("artifact_uri") == uri,
        receipt.get("artifact_sha256") == artifact["sha256"],
        type(receipt.get("artifact_size")) is int and receipt.get("artifact_size") == size,
        receipt.get("git_status_ok") is True or _is_unobserved_sandbox_unavailable_receipt(receipt),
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
    embedded = verify_and_extract_embedded_receipt(root, handle["locator"], artifact["sha256"], size)
    expected_embedded = {key: value for key, value in receipt.items() if key not in _SELF_REF_RECEIPT_KEYS}
    if canonical_json_bytes(embedded) != canonical_json_bytes(expected_embedded):
        raise ValueError("Workspace capture sidecar disagrees with the sealed artifact receipt")
    evidence_handles(root, receipt, verify=True)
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
        exited_rec = _read_leader_record(run_output, "process-exited.json") if run_output.is_dir() else None
    except (OSError, ValueError) as error:
        return False, f"Could not inspect workspace writer process identity: {error}"
    if exited_rec is not None and exited_rec.get("subtree_cleanup_confirmed") is False:
        return False, f"Workspace writer {agent_run_id} subtree cleanup was unconfirmed"
    if leader_rec is not None:
        if leader_rec.get("subreaper") is True:
            leader_matches_exit = (
                exited_rec is not None
                and exited_rec.get("subtree_cleanup_confirmed") is True
                and exited_rec.get("leader") == leader_rec.get("leader")
                and exited_rec.get("pgid") == leader_rec.get("pgid")
            )
            if not leader_matches_exit:
                leader_info = leader_rec.get("leader")
                if isinstance(leader_info, dict):
                    processes.signal_verified_leader_pidfd(leader_info, int(signal.SIGTERM))
                return False, f"Workspace writer {agent_run_id} subreaper subtree cleanup is unconfirmed"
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


def _verify_durable_reap_receipt(parent: Path, receipt_name: Any, expected_supervisor_pid: Any) -> bool:
    if not isinstance(receipt_name, str) or not receipt_name.startswith("accept-") or not receipt_name.endswith(".reaped.json"):
        return False
    if "/" in receipt_name or "\\" in receipt_name:
        return False
    if not os.path.lexists(parent / receipt_name):
        return False
    try:
        data = _read_leader_record(parent, receipt_name)
    except (OSError, ValueError):
        return False
    return (
        isinstance(data, dict)
        and data.get("schema_version") == 1
        and data.get("reaped") is True
        and type(expected_supervisor_pid) is int
        and data.get("supervisor_pid") == expected_supervisor_pid
    )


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
    reap_name = leader_rec.get("reap_receipt")
    if sys.platform == "linux":
        # Never certify same-boot cleanup after losing the subreaper without a durable ECHILD receipt.
        recorded_boot = leader.get("boot_id")
        try:
            current_boot: str | None = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        except OSError:
            return False, f"Could not read host boot_id while reconciling {path.name}"
        rebooted = isinstance(recorded_boot, str) and recorded_boot != current_boot
        if not rebooted:
            raw_start = leader.get("start_ticks")
            min_start = int(raw_start) if (isinstance(raw_start, int) or (isinstance(raw_start, str) and raw_start.isdigit())) else None
            # Best-effort terminate any visible marker-bearing descendants even when ECHILD proof is missing.
            _terminate_and_confirm_marker_descendants(marker, min_starttime=min_start)
            if not _verify_durable_reap_receipt(path.parent, reap_name, leader.get("pid")):
                return (
                    False,
                    f"Acceptance supervisor exited without durable whole-tree ECHILD receipt on current boot ({path.name})",
                )
    if isinstance(reap_name, str) and "/" not in reap_name and "\\" not in reap_name:
        with suppress(OSError):
            (path.parent / reap_name).unlink(missing_ok=True)
    with suppress(OSError):
        path.unlink(missing_ok=True)
    return True, detail


def _verified_owned_scratch_dir(
    scratch_parent: Path, entry: Any, *, expected_name: str,
) -> tuple[bool, str | None, int | None, int | None, str]:
    if not isinstance(entry, dict):
        return False, None, None, None, "missing directory identity entry"
    raw_path = entry.get("path")
    name = entry.get("name")
    if not isinstance(raw_path, str) or not raw_path or not isinstance(name, str) or name != expected_name:
        return False, None, None, None, f"unexpected directory name {name!r}"
    if "/" in name or "\\" in name or name in (".", ".."):
        return False, None, None, None, f"unsafe directory name {name!r}"
    candidate = scratch_parent / name
    if Path(raw_path) != candidate:
        return False, None, None, None, f"path {raw_path!r} outside run-owned scratch parent {scratch_parent}"
    if not os.path.lexists(candidate):
        # Absent directory: skip deletion entirely rather than enqueueing an unverified name.
        return True, None, None, None, ""
    if is_link(candidate):
        return False, None, None, None, f"refusing symlink cleanup target: {candidate}"
    if os.name == "posix":
        st = candidate.lstat()
        if not stat.S_ISDIR(st.st_mode):
            return False, None, None, None, f"refusing non-directory cleanup target: {candidate}"
        rec_dev, rec_ino = entry.get("st_dev"), entry.get("st_ino")
        if type(rec_dev) is not int or type(rec_ino) is not int or (st.st_dev, st.st_ino) != (rec_dev, rec_ino):
            return False, None, None, None, f"missing or mismatched directory identity before cleanup: {candidate}"
        return True, name, rec_dev, rec_ino, ""
    return True, name, None, None, ""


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
    token = rec.get("attempt_token") if isinstance(rec, dict) else None
    if (
        not isinstance(rec, dict)
        or rec.get("agent_run_id") != expected_aid
        or not isinstance(token, str)
        or not re.fullmatch(r"[0-9a-f]{8,32}", token)
    ):
        return False, f"Malformed or mismatched acceptance_command materialization record: {path.name}"
    scratch_parent = (run_dir / "artifacts" / "workspace-scratch").resolve()
    if rec.get("parent_dir") != str(scratch_parent):
        return False, f"Refusing acceptance materialization outside run-owned scratch root: {rec.get('parent_dir')!r}"
    entries_to_check: list[tuple[str, str]] = [
        ("materialization", f"mat-{expected_aid}-{token}"),
        ("scratch", f"scratch-{expected_aid}-{token}"),
    ]
    if "policy" in rec:
        entries_to_check.append(("policy", f"policy-{expected_aid}-{token}"))
    targets: list[tuple[str, int | None, int | None]] = []
    for key, exact_name in entries_to_check:
        ok_entry, d_name, d_dev, d_ino, err = _verified_owned_scratch_dir(
            scratch_parent, rec.get(key), expected_name=exact_name,
        )
        if not ok_entry:
            return False, f"Refusing unsafe acceptance cleanup target ({path.name}, {key}): {err}"
        if d_name is not None:
            targets.append((d_name, d_dev, d_ino))
    for d_name, d_dev, d_ino in targets:
        if not _remove_materialized_dir_at(scratch_parent, d_name, expected_dev=d_dev, expected_ino=d_ino):
            return False, f"Could not confirm removal of acceptance directory: {scratch_parent / d_name}"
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


def _parse_commit_id_lines(log_text: str, *, truncated: bool = False) -> list[str]:
    lines = log_text.split("\n")
    if truncated and lines and not log_text.endswith("\n"):
        lines = lines[:-1]
    result: list[str] = []
    for raw in lines:
        cleaned = raw.rstrip("\r").strip()
        if not cleaned:
            continue
        if not _HEX_HASH_RE.fullmatch(cleaned):
            raise ValueError(f"Workspace git log returned invalid commit hash: {cleaned!r}")
        result.append(cleaned)
    return result


def verify_saved_workspace_capture_matches(
    label: str,
    saved_receipt: Any,
    saved_artifact: Any,
    loaded_receipt: dict[str, Any],
    loaded_artifact: dict[str, Any],
) -> None:
    """Require complete canonical-JSON agreement between saved node state and verified capture sidecar."""
    if (
        not isinstance(saved_receipt, dict)
        or not isinstance(saved_artifact, dict)
        or not isinstance(saved_artifact.get("sha256"), str)
        or not (
            saved_receipt.get("git_status_ok") is True
            or _is_unobserved_sandbox_unavailable_receipt(saved_receipt)
        )
    ):
        raise ValueError(f"{label}: saved workspace capture receipt or artifact is missing or malformed")
    if (
        canonical_json_bytes(saved_receipt) != canonical_json_bytes(loaded_receipt)
        or canonical_json_bytes(saved_artifact) != canonical_json_bytes(loaded_artifact)
    ):
        raise ValueError(f"{label}: saved workspace capture differs from verified capture sidecar")


def _strip_commit_subject_lines(entries: list[str]) -> list[str]:
    result: list[str] = []
    for entry in entries:
        parts = str(entry).split(None, 1)
        if parts and _COMMIT_ID_TOKEN_RE.fullmatch(parts[0]):
            result.append(parts[0])
    return result


def verified_clean(receipt: dict[str, Any]) -> bool:
    return (
        receipt.get("git_status_ok") is True
        and receipt.get("git_status_short") == []
        and receipt.get("post_acceptance_status_ok") is not False
        and receipt.get("working_tree_dirty") is not True
    )


def render_workspace_receipt_lines(
    receipt: dict[str, Any],
    *,
    strip_commit_subjects: bool = False,
) -> list[str]:
    """Render concise host-verified workspace summary lines for downstream reviewer prompts."""
    status_lines = receipt.get("git_status_short") or []
    commits = receipt.get("round_commits") or []
    files = receipt.get("captured_evidence_files") or []
    if verified_clean(receipt):
        dirty_summary = "(clean)"
    elif status_lines and receipt.get("git_status_ok") is True and receipt.get("post_acceptance_status_ok") is not False:
        dirty_summary = ", ".join(status_lines[:10])
    else:
        errors = "; ".join(str(item) for item in (receipt.get("git_errors") or ())[:3]) or "git status failed"
        dirty_summary = f"(UNVERIFIED — {errors})"
    rendered_commits = (
        _strip_commit_subject_lines(commits[:8])
        if strip_commit_subjects
        else [str(entry) for entry in commits[:8]]
    )
    lines = [
        f"  Host-Verified Workspace Receipt (round {receipt.get('round')}):",
        f"    HEAD: {receipt.get('round_start_head') or 'none'} -> {receipt.get('round_end_head') or 'none'} "
        f"(baseline={receipt.get('baseline_head') or 'none'})",
        f"    Round Commits ({len(commits)}): {'; '.join(rendered_commits) if rendered_commits else '(none)'}",
        f"    Dirty Tree ({len(status_lines)}): {dirty_summary}",
    ]
    if receipt.get("change_metrics"):
        lines.append("    Read the complete workspace Markdown for committed change_metrics before approval, compaction or trial claims.")
    if isinstance(receipt.get("acceptance_check"), dict):
        acc = receipt["acceptance_check"]
        lines.append(
            f"    Host Acceptance Command: passed={acc.get('passed')} reason={acc.get('reason')} "
            f"exit_code={acc.get('exit_code')} mutated={acc.get('mutated_workspace')}"
        )
    if stat_text := receipt.get("round_diff_stat"):
        lines.append("    Round Diff Stat: " + " | ".join(line.strip() for line in str(stat_text).splitlines()[-4:]))
    if receipt.get("evidence_manifest_sha256"):
        lines.append(f"    Read workspace/evidence-{receipt['agent_run_id']}/INDEX.md for individual files and queries.")
    if files:
        file_summary = ", ".join(
            f"{item['path']} ({item['bytes']}B{', omitted' if item.get('included') is False else ''})"
            for item in files[:8]
        )
        lines.append(f"    Captured Raw Logs ({len(files)}): {file_summary}")
    lines.extend(f"    {notice}" for notice in _capture_notice(receipt))
    lines.append(
        f"    {_CAPTURE_TITLE} (read/grep via task-mcp): "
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


_IN_PROGRESS_GIT_MARKERS: tuple[str, ...] = (
    "MERGE_HEAD",
    "REBASE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
    "rebase-merge",
    "rebase-apply",
)


@dataclass(frozen=True)
class WorkspaceRollbackRequest:
    """Parameters for an atomic, non-destructive host Git workspace rollback."""

    target_head: str
    run_id: str
    from_round: int
    decision_id: str
    expected_identity: dict[str, Any] | None = None
    to_round: int | None = None
    intent_dir: Path | None = None
    expected_abandoned_head: str | None = None
    expected_branch: str | None = None


@dataclass(frozen=True)
class RollbackGitResult:
    """Verified outcome of resetting a workspace to a historical commit."""

    target_head: str
    abandoned_ref: str
    abandoned_head: str


def _finish_git_process(
    process: subprocess.Popen[bytes],
    step_deadline: float,
    max_bytes: int,
) -> tuple[bytes, bytes, bool, str | None]:
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("Subprocess pipes unavailable for git command")
    readers = ThreadPoolExecutor(max_workers=2)
    out_fut = readers.submit(_drain_bounded, process.stdout, max_bytes, process, kill_on_limit=True)
    err_fut = readers.submit(_drain_bounded, process.stderr, 2048, process, kill_on_limit=False)
    try:
        timed_out_err = _wait_git_proc(process, step_deadline, None, None)
        try:
            raw_out, truncated = out_fut.result(timeout=_READER_JOIN_TIMEOUT)
            raw_err, _ = err_fut.result(timeout=_READER_JOIN_TIMEOUT)
        except FutureTimeoutError:
            _kill_git_proc(process)
            return b"", b"", False, "git pipe readers timed out"
        return raw_out, raw_err, truncated, timed_out_err
    finally:
        if process.poll() is None:
            _kill_git_proc(process)
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=_READER_JOIN_TIMEOUT)
        readers.shutdown(wait=out_fut.done() and err_fut.done(), cancel_futures=True)
        for fut, pipe in ((out_fut, process.stdout), (err_fut, process.stderr)):
            if fut.done():
                with suppress(OSError):
                    pipe.close()


_FALSE_GIT_BOOLS = frozenset({"false", "0", "no", "off"})
_MAX_ROLLBACK_CONFIG_BYTES = 256 * 1024


def rollback_intent_path(run_dir: Path, decision_id: str) -> Path:
    """Return the host-owned pre-reset rollback intent file path for a decision."""
    return run_dir / f"rollback-intent-{decision_id}.json"


def has_pending_rollback_intent(run_dir: Path, decision_id: str) -> bool:
    """Return True if an uncommitted pre-reset rollback intent file exists for decision_id."""
    return bool(_RUN_ID_RE.fullmatch(decision_id)) and os.path.lexists(rollback_intent_path(run_dir, decision_id))


def clear_rollback_intent(run_dir: Path, decision_id: str) -> None:
    """Best-effort cleanup of a committed or aborted rollback intent receipt."""
    if not _RUN_ID_RE.fullmatch(decision_id):
        return
    with suppress(OSError):
        rollback_intent_path(run_dir, decision_id).unlink(missing_ok=True)


def _run_real_git(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    args: list[str],
    *,
    max_bytes: int = 4096,
    pin_worktree_flags: bool = True,
) -> tuple[bool, str, bool, str]:
    """Run a hardened offline Git command pinned to verified GIT_DIR and GIT_WORK_TREE."""
    worktree_root, real_git_dir, _ = git_dirs
    try:
        command, env = offline_git_command(workspace, *args, sanitized_env=True)
        if pin_worktree_flags:
            command = [
                command[0],
                "-c", "core.bare=false",
                "-c", "core.sparseCheckout=false",
                "-c", "core.logAllRefUpdates=false",
                *command[1:],
            ]
        env["GIT_DIR"] = str(real_git_dir)
        env["GIT_WORK_TREE"] = str(worktree_root)
        process = subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=(os.name == "posix"),
        )
    except (OSError, ValueError) as error:
        return False, "", False, str(error)
    raw_out, raw_err, truncated, timed_out_err = _finish_git_process(
        process, time.monotonic() + _GIT_TIMEOUT_SECONDS, max_bytes,
    )
    if timed_out_err is not None:
        return False, "", False, f"git {args[0]}: {timed_out_err}"
    text_out = raw_out.decode("utf-8", errors="surrogateescape")
    text_err = raw_err.decode("utf-8", errors="replace").strip()
    if truncated:
        return True, text_out, True, ""
    rc = int(process.returncode or 0)
    if rc != 0:
        return False, "", False, text_err or f"git exited with code {rc}"
    return True, text_out, False, ""


def _validate_rollback_config_entry(scope: str, entry: str, purpose: str) -> None:
    if scope == "command":
        return
    key, sep, val = entry.partition("\n")
    norm_key = key.strip().lower()
    if norm_key == "core.worktree":
        raise ValueError(f"Refusing {purpose}: repository/worktree config sets core.worktree")
    if norm_key in ("core.bare", "core.sparsecheckout") and (not sep or val.strip().lower() not in _FALSE_GIT_BOOLS):
        raise ValueError(f"Refusing {purpose}: repository/worktree config enables {norm_key}")
    if norm_key.startswith("filter.") and norm_key.rsplit(".", 1)[-1] in ("clean", "smudge", "process"):
        raise ValueError(f"Refusing {purpose}: repository/worktree config defines Git filter {key!r}")


def _check_rollback_git_config(workspace: Path, git_dirs: tuple[Path, Path, Path], purpose: str) -> None:
    ok, out, truncated, err = _run_real_git(
        workspace,
        git_dirs,
        ["config", "--show-scope", "--includes", "--null", "--list"],
        max_bytes=_MAX_ROLLBACK_CONFIG_BYTES,
        pin_worktree_flags=False,
    )
    if truncated:
        raise ValueError("Workspace Git config inspection exceeded safety bound")
    if not ok:
        raise ValueError(f"Could not inspect workspace Git config: {err or 'git config failed'}")
    tokens = out[:-1].split("\0") if out.endswith("\0") else (out.split("\0") if out else [])
    if len(tokens) % 2 != 0:
        raise ValueError("Malformed workspace Git config inspection output")
    for idx in range(0, len(tokens), 2):
        _validate_rollback_config_entry(tokens[idx], tokens[idx + 1], purpose)


def _check_index_flags_clean(workspace: Path, git_dirs: tuple[Path, Path, Path], purpose: str) -> None:
    ok, out, truncated, err = _run_real_git(
        workspace,
        git_dirs,
        ["ls-files", "-v", "-z"],
        max_bytes=8 * 1024 * 1024,
    )
    if not ok or truncated:
        raise ValueError(f"Could not inspect workspace Git index flags: {err or 'output exceeded safety limit'}")
    for entry in out.split("\0"):
        if not entry:
            continue
        if len(entry) < 2 or entry[1] != " " or entry[0] != "H":
            raise ValueError(
                f"Refusing {purpose}: workspace Git index contains assume-unchanged, skip-worktree, or non-standard entries"
            )


def _path_parent_prefixes(paths: set[str]) -> set[str]:
    prefixes: set[str] = set()
    for rel in paths:
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            prefixes.add("/".join(parts[:depth]))
    return prefixes


def _scan_scoped_ignored_dir(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    raw_dir: str,
    tracked_sets: tuple[set[str], set[str]],
    norm: Callable[[str], str],
) -> set[str]:
    norm_tracked, tracked_parents = tracked_sets
    if os.path.lexists(workspace / raw_dir / ".git"):
        return {norm(raw_dir)}
    ok, out, truncated, err = _run_real_git(
        workspace,
        git_dirs,
        ["ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", raw_dir],
        max_bytes=8 * 1024 * 1024,
    )
    if not ok or truncated:
        raise ValueError(f"Could not inspect ignored files under {raw_dir!r}: {err or 'output exceeded safety limit'}")
    hits: set[str] = set()
    for item in out.split("\0"):
        if not item:
            continue
        rel = norm(item.rstrip("/"))
        if rel in norm_tracked or rel in tracked_parents or (_path_parent_prefixes({rel}) & norm_tracked):
            hits.add(rel)
    return hits


def _check_ignored_target_collisions(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    target_head: str,
) -> None:
    tree_ok, tree_out, tree_trunc, tree_err = _run_real_git(
        workspace,
        git_dirs,
        ["ls-tree", "-r", "--name-only", "-z", target_head],
        max_bytes=8 * 1024 * 1024,
    )
    if not tree_ok or tree_trunc:
        raise ValueError(f"Could not inspect target commit tree {target_head[:12]}: {tree_err or 'output exceeded limit'}")
    tracked = {item for item in tree_out.split("\0") if item}
    if not tracked:
        return
    ok, ignored_out, ignored_trunc, err = _run_real_git(
        workspace,
        git_dirs,
        ["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
        max_bytes=8 * 1024 * 1024,
    )
    if not ok or ignored_trunc:
        raise ValueError(f"Could not inspect ignored workspace files: {err or 'output exceeded safety limit'}")
    raw_ignored = [item for item in ignored_out.split("\0") if item]
    if not raw_ignored:
        return
    norm = (lambda p: p.lower()) if sys.platform in ("win32", "darwin") else (lambda p: p)
    norm_tracked = {norm(p) for p in tracked}
    tracked_parents = _path_parent_prefixes(norm_tracked)
    norm_files = {norm(item) for item in raw_ignored if not item.endswith("/")}
    collisions = (
        (norm_files & norm_tracked)
        | (norm_files & tracked_parents)
        | (_path_parent_prefixes(norm_files) & norm_tracked)
    )
    for item in raw_ignored:
        if not item.endswith("/"):
            continue
        raw_dir = item.rstrip("/")
        norm_dir = norm(raw_dir)
        if norm_dir in norm_tracked or (_path_parent_prefixes({norm_dir}) & norm_tracked):
            collisions.add(norm_dir)
        elif norm_dir in tracked_parents:
            collisions.update(
                _scan_scoped_ignored_dir(workspace, git_dirs, raw_dir, (norm_tracked, tracked_parents), norm)
            )
    if collisions:
        sample = ", ".join(sorted(collisions)[:5])
        raise ValueError(
            f"Refusing rollback: ignored untracked file(s) would be overwritten by target commit {target_head[:12]}: {sample}"
        )


def _check_workspace_clean(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    *,
    target_head: str | None = None,
    check_untracked: bool = True,
    purpose: str = "rollback",
) -> None:
    _, real_git_dir, _ = git_dirs
    for marker in _IN_PROGRESS_GIT_MARKERS:
        if os.path.lexists(real_git_dir / marker):
            raise ValueError(f"Refusing {purpose} while Git operation is in progress ({marker} present)")
    _check_rollback_git_config(workspace, git_dirs, purpose)
    untracked_flag = "--untracked-files=all" if check_untracked else "--untracked-files=no"
    ok, out, truncated, err = _run_git(
        workspace,
        ["status", "--porcelain", untracked_flag],
        max_bytes=65_536,
        sanitized_env=True,
    )
    if not ok:
        raise ValueError(f"Could not inspect workspace git status: {err or 'git status failed'}")
    if truncated or out.strip():
        raise ValueError(
            f"Refusing {purpose} on dirty workspace working tree; commit, stash, or remove uncommitted and untracked changes first"
        )
    _check_index_flags_clean(workspace, git_dirs, purpose)
    if target_head is not None:
        _check_ignored_target_collisions(workspace, git_dirs, target_head)


def verify_workspace_clean_for_admission(workspace: Path) -> None:
    """Verify via sanitized Git status that a workspace-authorized tree is clean before dispatching any leaf."""
    git_dirs = verify_worktree_git_dirs(workspace)
    _check_workspace_clean(
        workspace,
        git_dirs,
        check_untracked=True,
        purpose="workspace admission",
    )


def verify_commit_exists(workspace: Path, oid: str | None, *, label: str) -> str:
    if not isinstance(oid, str) or not _HEX_HASH_RE.fullmatch(oid):
        raise ValueError(f"{label} must be a valid lowercase hex commit OID, got {oid!r}")
    ok, out, truncated, err = _run_git(
        workspace,
        ["rev-parse", "--verify", f"{oid}^{{commit}}"],
        max_bytes=256,
        sanitized_env=True,
    )
    if not ok or truncated or out.strip() != oid:
        raise ValueError(f"{label} commit {oid!r} does not exist in workspace repository: {err or 'not a commit'}")
    return oid


def workspace_branch(workspace: Path) -> str:
    return _verify_rollback_head_ref(verify_worktree_git_dirs(workspace))


def verify_trial_workspace(workspace: Path, context: dict, expected_head: str) -> dict:
    """Check the admitted branch and clean commit while the caller holds workspace_lock."""
    identity = verify_workspace_identity(workspace, context["workspace_identity"], check_git_root=True)
    dirs = verify_worktree_git_dirs(workspace)
    if _verify_rollback_head_ref(dirs) != context["workspace_branch"]:
        raise ValueError("Workspace branch changed since admission")
    if _verified_real_git_head(workspace, dirs, label="Workspace HEAD") != expected_head:
        raise ValueError("Workspace HEAD differs from the expected trial commit")
    _check_workspace_clean(workspace, dirs)
    return identity


def _verify_rollback_head_ref(git_dirs: tuple[Path, Path, Path]) -> str:
    _, real_git_dir, _ = git_dirs
    raw_head = read_regular_bytes(real_git_dir / "HEAD", max_bytes=4096).decode("utf-8", errors="strict").strip()
    if raw_head.startswith("ref:"):
        ref_name = raw_head[4:].strip()
        if not ref_name.startswith("refs/heads/"):
            raise ValueError(
                f"Refusing rollback: symbolic HEAD must point to refs/heads/* or be detached, got {ref_name!r}"
            )
    elif not _HEX_HASH_RE.fullmatch(raw_head):
        raise ValueError(f"Refusing rollback: malformed workspace HEAD {raw_head!r}")
    return raw_head if raw_head.startswith("ref:") else "detached"


def _verified_real_git_head(workspace: Path, git_dirs: tuple[Path, Path, Path], *, label: str) -> str:
    ok, out, truncated, err = _run_real_git(
        workspace, git_dirs, ["rev-parse", "--verify", "HEAD^{commit}"], max_bytes=256,
    )
    real_oid = out.strip()
    if not ok or truncated or not _HEX_HASH_RE.fullmatch(real_oid):
        raise ValueError(f"{label} could not be resolved by Git: {err or real_oid!r}")
    pure_oid = git_head(workspace)
    if pure_oid != real_oid:
        raise ValueError(f"{label} mismatch between Git ({real_oid[:12]}) and pure-Python HEAD ({pure_oid!r})")
    return real_oid


def _inspect_existing_ref(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    ref: str,
) -> tuple[bool, str | None]:
    ok, out, truncated, err = _run_real_git(
        workspace,
        git_dirs,
        ["for-each-ref", "--format=%(objectname)\t%(objecttype)\t%(symref)\t%(refname)", "--", ref],
        max_bytes=8192,
    )
    if not ok:
        raise ValueError(f"Could not inspect existing Git ref {ref}: {err or 'for-each-ref failed'}")
    if truncated:
        return True, None
    lines = [line for line in out.splitlines() if line]
    if not lines:
        return False, None
    if len(lines) == 1:
        parts = lines[0].split("\t")
        if len(parts) == 4:
            oid, obj_type, symref, name = parts
            if not symref and obj_type == "commit" and name == ref and _HEX_HASH_RE.fullmatch(oid):
                return True, oid
    return True, None


def _verify_abandoned_ref_commit(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    abandoned_ref: str,
    tip_sha: str,
) -> None:
    occupied, direct_oid = _inspect_existing_ref(workspace, git_dirs, abandoned_ref)
    if not occupied or direct_oid != tip_sha:
        raise ValueError(f"Abandoned ref {abandoned_ref} is not a direct commit ref matching {tip_sha[:12]}")
    ver_ok, ver_out, ver_trunc, ver_err = _run_real_git(
        workspace,
        git_dirs,
        ["rev-parse", "--verify", f"{abandoned_ref}^{{commit}}"],
        max_bytes=256,
    )
    if not ver_ok or ver_trunc or ver_out.strip() != tip_sha:
        raise ValueError(f"Abandoned ref {abandoned_ref} failed verification: {ver_err or ver_out.strip()!r}")


def _verify_abandoned_ref_no_links(git_dirs: tuple[Path, Path, Path], abandoned_ref: str) -> None:
    _, real_git_dir, common_git_dir = git_dirs
    verify_ref_namespace_no_links(common_git_dir, abandoned_ref)
    if real_git_dir != common_git_dir:
        verify_ref_namespace_no_links(real_git_dir, abandoned_ref)


def _load_rollback_intent(request: WorkspaceRollbackRequest) -> dict[str, Any] | None:
    if request.intent_dir is None:
        return None
    path = rollback_intent_path(request.intent_dir, request.decision_id)
    if not os.path.lexists(path):
        return None
    raw = read_regular_bytes(path, max_bytes=8192)
    doc = parse_json(raw.decode("utf-8"), f"rollback intent {request.decision_id}", finite=True, bounded=True)
    if not isinstance(doc, dict):
        raise ValueError("Corrupted rollback intent receipt")
    ref = doc.get("abandoned_ref")
    abandoned_head = doc.get("abandoned_head")
    if (
        doc.get("schema_version") != 1
        or doc.get("run_id") != request.run_id
        or doc.get("decision_id") != request.decision_id
        or doc.get("from_round") != request.from_round
        or doc.get("to_round") != request.to_round
        or doc.get("target_head") != request.target_head
        or not isinstance(ref, str)
        or not ref.startswith(f"refs/ergora/abandoned/{request.run_id}/")
        or (request.expected_abandoned_head is not None and request.expected_abandoned_head != abandoned_head)
        or not isinstance(abandoned_head, str)
        or not _HEX_HASH_RE.fullmatch(abandoned_head)
    ):
        raise ValueError(f"Pending rollback intent for decision {request.decision_id!r} conflicts with requested target")
    return doc


def _write_rollback_intent(request: WorkspaceRollbackRequest, abandoned_ref: str, abandoned_head: str) -> None:
    if request.intent_dir is None:
        return
    payload = {
        "schema_version": 1,
        "run_id": request.run_id,
        "decision_id": request.decision_id,
        "from_round": request.from_round,
        "to_round": request.to_round,
        "target_head": request.target_head,
        "abandoned_ref": abandoned_ref,
        "abandoned_head": abandoned_head,
    }
    write_atomic_bytes(
        rollback_intent_path(request.intent_dir, request.decision_id),
        canonical_json_bytes(payload) + b"\n",
        mode=0o600,
    )


def _recover_from_rollback_intent(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    intent: dict[str, Any],
    tip_sha: str,
    target_head: str,
) -> RollbackGitResult | None:
    ref = str(intent["abandoned_ref"])
    abandoned_head = str(intent["abandoned_head"])
    _verify_abandoned_ref_no_links(git_dirs, ref)
    occupied, existing_oid = _inspect_existing_ref(workspace, git_dirs, ref)
    if tip_sha == target_head:
        if occupied and existing_oid == abandoned_head:
            _verify_abandoned_ref_commit(workspace, git_dirs, ref, abandoned_head)
            return RollbackGitResult(target_head=target_head, abandoned_ref=ref, abandoned_head=abandoned_head)
        if not occupied and tip_sha == abandoned_head:
            return None
        raise ValueError(f"Pending rollback intent ref {ref} is missing or disagrees with recorded abandoned_head")
    if tip_sha != abandoned_head:
        raise ValueError("Workspace HEAD diverged from pending rollback intent")
    return None


def _select_abandoned_ref(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    request: WorkspaceRollbackRequest,
    heads: tuple[str, str],
    preferred_ref: str | None = None,
) -> tuple[str, bool]:
    tip_sha, target_head = heads
    if preferred_ref is not None:
        occupied, existing_oid = _inspect_existing_ref(workspace, git_dirs, preferred_ref)
        if occupied and existing_oid == tip_sha:
            _verify_abandoned_ref_commit(workspace, git_dirs, preferred_ref, tip_sha)
            return preferred_ref, False
        if occupied:
            raise ValueError(f"Immutable abandoned ref already exists with different commit: {preferred_ref}")
        return preferred_ref, True
    primary = f"refs/ergora/abandoned/{request.run_id}/r{request.from_round}"
    occupied, existing_oid = _inspect_existing_ref(workspace, git_dirs, primary)
    if occupied and existing_oid == tip_sha:
        _verify_abandoned_ref_commit(workspace, git_dirs, primary, tip_sha)
        return primary, False
    if not occupied:
        return primary, True
    if tip_sha == target_head:
        raise ValueError(
            f"Refusing ambiguous rollback: {primary} already exists while workspace HEAD is already at target "
            f"{target_head[:12]} without a matching rollback intent receipt"
        )
    candidate = f"{primary}-{request.decision_id[:8]}"
    cand_occupied, cand_oid = _inspect_existing_ref(workspace, git_dirs, candidate)
    if cand_occupied and cand_oid == tip_sha:
        _verify_abandoned_ref_commit(workspace, git_dirs, candidate, tip_sha)
        return candidate, False
    if cand_occupied:
        raise ValueError(f"Immutable abandoned ref already exists: {candidate}")
    return candidate, True


def _create_abandoned_ref_atomic(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    abandoned_ref: str,
    tip_sha: str,
) -> None:
    _verify_abandoned_ref_no_links(git_dirs, abandoned_ref)
    zero_oid = "0" * len(tip_sha)
    ok, _, _, err = _run_real_git(
        workspace,
        git_dirs,
        ["update-ref", "--no-deref", abandoned_ref, tip_sha, zero_oid],
        max_bytes=512,
    )
    if not ok:
        raise ValueError(f"Could not create immutable abandoned ref {abandoned_ref}: {err or 'update-ref failed'}")
    _verify_abandoned_ref_commit(workspace, git_dirs, abandoned_ref, tip_sha)


def _ensure_abandoned_ref_with_intent(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    request: WorkspaceRollbackRequest,
    heads: tuple[str, str],
) -> str | RollbackGitResult:
    tip_sha, target_head = heads
    intent = _load_rollback_intent(request)
    preferred_ref: str | None = None
    if intent is not None:
        _check_workspace_clean(workspace, git_dirs, check_untracked=request.expected_abandoned_head is not None)
        recovered = _recover_from_rollback_intent(workspace, git_dirs, intent, tip_sha, target_head)
        if recovered is not None:
            return recovered
        preferred_ref = str(intent["abandoned_ref"])
    if request.expected_abandoned_head is not None and request.expected_abandoned_head != tip_sha:
        raise ValueError("Workspace HEAD differs from the expected abandoned commit")
    _check_workspace_clean(workspace, git_dirs, target_head=target_head, check_untracked=True)
    abandoned_ref, needs_create = _select_abandoned_ref(
        workspace, git_dirs, request, heads, preferred_ref=preferred_ref,
    )
    _verify_abandoned_ref_no_links(git_dirs, abandoned_ref)
    if intent is None:
        _write_rollback_intent(request, abandoned_ref, tip_sha)
    if needs_create:
        try:
            _create_abandoned_ref_atomic(workspace, git_dirs, abandoned_ref, tip_sha)
        except Exception:
            if intent is None and request.intent_dir is not None:
                clear_rollback_intent(request.intent_dir, request.decision_id)
            raise
    return abandoned_ref


def rollback_workspace_to_commit(
    workspace: Path,
    request: WorkspaceRollbackRequest,
) -> RollbackGitResult:
    """Fail-closed host Git rollback: verify worktree + clean tree + commit, save immutable abandoned ref, then reset."""
    if not _RUN_ID_RE.fullmatch(request.run_id) or not _RUN_ID_RE.fullmatch(request.decision_id) or len(request.decision_id) < 8:
        raise ValueError("Invalid run_id or decision_id for rollback ref naming")
    if type(request.from_round) is not int or request.from_round < 1:
        raise ValueError(f"Invalid rollback source round: {request.from_round!r}")
    with workspace_lock(workspace):
        verify_workspace_identity(workspace, expected=request.expected_identity, check_git_root=True)
        git_dirs = verify_worktree_git_dirs(workspace)
        branch = _verify_rollback_head_ref(git_dirs)
        if request.expected_branch is not None and request.expected_branch != branch:
            raise ValueError("Workspace branch changed since admission")
        tip_sha = _verified_real_git_head(workspace, git_dirs, label="Current workspace HEAD")
        target_head = verify_commit_exists(workspace, request.target_head, label="Verified rollback round_end_head")
        ref_or_result = _ensure_abandoned_ref_with_intent(workspace, git_dirs, request, (tip_sha, target_head))
        if isinstance(ref_or_result, RollbackGitResult):
            return ref_or_result
        abandoned_ref = ref_or_result
        if request.expected_abandoned_head is not None:
            if (_verify_rollback_head_ref(git_dirs) != branch
                    or _verified_real_git_head(workspace, git_dirs, label="Pre-reset HEAD") != tip_sha):
                raise ValueError("Workspace HEAD changed before restoration")
            _check_workspace_clean(workspace, git_dirs, target_head=target_head)
        ok, _, _, err = _run_real_git(workspace, git_dirs, ["reset", "--hard", target_head], max_bytes=4096)
        if not ok:
            raise ValueError(f"Workspace git reset --hard {target_head} failed: {err or 'reset failed'}")
        post_head = _verified_real_git_head(workspace, git_dirs, label="Post-rollback workspace HEAD")
        if post_head != target_head:
            raise ValueError(f"Post-rollback workspace HEAD {post_head!r} differs from target {target_head!r}")
        _verify_abandoned_ref_commit(workspace, git_dirs, abandoned_ref, tip_sha)
        _check_workspace_clean(workspace, git_dirs, check_untracked=request.expected_abandoned_head is not None)
        return RollbackGitResult(target_head=target_head, abandoned_ref=abandoned_ref, abandoned_head=tip_sha)
