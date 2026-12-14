"""Workspace authority, locking, path identity and Git observations."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from ergora.configuration import validation as contracts
from ergora.storage import git
from ergora.storage.assets import is_link, pinned_directory
from ergora.storage.state import file_lock

if os.name == "posix":
    import fcntl


MAX_WORKSPACE_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_DIFF_BYTES = 1 * 1024 * 1024
_GIT_TIMEOUT_SECONDS = 15.0
_READER_JOIN_TIMEOUT = 2.0
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_INSTANCE_SCHEMA = contracts.COMPOSITION_INPUT["properties"]["instance"]
_INSTANCE_PATH_RE = re.compile(_INSTANCE_SCHEMA["pattern"])
_INSTANCE_MAX_LEN = int(_INSTANCE_SCHEMA["maxLength"])
_HEX_HASH_RE = re.compile(r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
_COMMIT_ID_TOKEN_RE = re.compile(r"^[a-fA-F0-9]{7,64}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_TERMINAL_NATIVE_STATUSES = frozenset({"succeeded", "failed", "timed_out", "cancelled"})
_UNSET: Any = object()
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


def _observe(workspace: Path, args: list[str], limits: git.GitLimits, data: bytes | None = None) -> git.GitOutput:
    with git.isolated_git_context(workspace) as (_, env, command, _):
        try:
            return git.run_bounded([*command, *args], env, limits, input_data=data)
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"git {args[0]}: git command timed out") from error


def _run_git(
    workspace: Path, args: list[str], *, max_bytes: int = MAX_DIFF_BYTES,
    deadline: float | None = None, stop_requested: Callable[[], bool] | None = None,
) -> tuple[bool, str, bool, str]:
    check = partial(_check_capture_controls, deadline, stop_requested)
    try:
        return _observe(workspace, args, git.GitLimits(max_bytes, check(), check=check)).text(lossless="-z" in args)
    except (OSError, ValueError) as error:
        return False, "", False, str(error)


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


_MAX_MATERIALIZED_BYTES = 128 * 1024 * 1024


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
    )
    if not ok:
        return False, [], err
    return True, [line[:256] for line in out.splitlines() if line.strip()], ""


def _run_git_bytes(
    workspace: Path, args: list[str], *, input_bytes: bytes | None = None,
    max_bytes: int = _MAX_MATERIALIZED_BYTES, controls: tuple[float | None, Callable[[], bool] | None] = (None, None),
) -> tuple[bool, bytes, str]:
    check = partial(_check_capture_controls, *controls)
    try:
        result = _observe(workspace, args, git.GitLimits(max_bytes, check(), check=check), input_bytes)
    except (OSError, ValueError) as error:
        return False, b"", str(error)
    if result.overflow:
        return False, b"", f"git {args[0]} output exceeded byte limit"
    detail = result.stderr.decode(errors="replace")
    if result.code:
        return False, b"", detail.strip() or f"git {args[0]} exited {result.code}"
    return True, result.stdout, detail


def verified_clean(receipt: dict[str, Any]) -> bool:
    return (
        receipt.get("git_status_ok") is True
        and receipt.get("git_status_short") == []
        and receipt.get("post_acceptance_status_ok") is not False
        and receipt.get("working_tree_dirty") is not True
    )
