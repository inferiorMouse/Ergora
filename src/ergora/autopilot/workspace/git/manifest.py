"""Observe worktree contents and compare the complete manifest with the candidate."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.git import objects as ws_objects

_MAX_ACCEPTANCE_STATUS_LINES = 20
_ACCEPTANCE_POST_GRACE_SECONDS = 5.0


def _stream_hash_regular_fd(
    fd: int,
    label: str,
    *,
    remaining_bytes: int,
    controls: ws_objects.Controls,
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
                ws_identity._check_capture_controls(*controls)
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


@dataclass
class _TreeWalk:
    skip_git: bool
    controls: ws_objects.Controls
    observed: dict[str, tuple[str, str]] = field(default_factory=dict)
    remaining: int = ws_identity._MAX_MATERIALIZED_BYTES
    visited: int = 0

    def descend(self, directory: int | Path, prefix: str = "") -> None:
        ws_identity._check_capture_controls(*self.controls)
        parent = directory if isinstance(directory, int) else None
        with os.scandir(directory) as entries:
            for entry in entries:
                ws_identity._check_capture_controls(*self.controls)
                if self.skip_git and not prefix and entry.name == ".git":
                    continue
                self.visited += 1
                if self.visited > ws_objects._MAX_MATERIALIZED_FILES * 2:
                    raise ValueError("Verified tree exceeds materialized entry limit")
                rel = f"{prefix}/{entry.name}" if prefix else entry.name
                path = entry.name if parent is not None else entry.path
                info = os.lstat(path, dir_fd=parent)
                if stat.S_ISDIR(info.st_mode):
                    self._subtree(path, parent, rel, info)
                else:
                    self.observed[rel] = self._member(path, parent, rel, info)
                    if len(self.observed) > ws_objects._MAX_MATERIALIZED_FILES:
                        raise ValueError("Verified tree exceeds materialized file limit")

    def _subtree(self, path: str, parent: int | None, rel: str, info: os.stat_result) -> None:
        if parent is None:
            self.descend(Path(path), rel)
            return
        child = os.open(path, _DIR_FLAGS, dir_fd=parent)
        try:
            if not os.path.samestat(info, os.fstat(child)):
                raise ValueError(f"Directory changed in verified tree: {rel}")
            self.descend(child, rel)
        finally:
            os.close(child)

    def _member(self, path: str, parent: int | None, rel: str, info: os.stat_result) -> tuple[str, str]:
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(path, dir_fd=parent).encode()
            return "120000", hashlib.sha256(target).hexdigest()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Unexpected special file in verified tree: {rel}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        mode, digest, size = _stream_hash_regular_fd(
            os.open(path, flags, dir_fd=parent), rel, remaining_bytes=self.remaining, controls=self.controls, expected_stat=info,
        )
        self.remaining -= size
        return mode if parent is not None else "100644", digest


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _walk_tree_manifest(root: Path, *, skip_git_dir: bool, deadline: float | None = None,
                        stop_requested: Callable[[], bool] | None = None) -> tuple[bool, dict[str, tuple[str, str]], str]:
    """Hash the sealed tree through pinned directory descriptors where supported."""
    walk = _TreeWalk(skip_git_dir, (deadline, stop_requested), remaining=ws_identity._MAX_MATERIALIZED_BYTES)
    try:
        if os.name == "posix" and os.open in os.supports_dir_fd:
            fd = os.open(root, _DIR_FLAGS)
            try:
                walk.descend(fd)
            finally:
                os.close(fd)
        else:
            walk.descend(root)
    except (OSError, ValueError, RecursionError) as error:
        return False, {}, str(error)
    return True, dict(sorted(walk.observed.items())), ""


def _verify_workspace_matches_commit(
    repo: Path, commit: str, *, deadline: float | None, stop_requested: Callable[[], bool] | None,
) -> tuple[bool, str]:
    """Cryptographically verify every on-disk file and mode in workspace matches the commit blobs (bypassing Git index flags)."""
    ok, entries, err = ws_objects._list_commit_tree_entries(repo, commit, deadline=deadline, stop_requested=stop_requested)
    if not ok:
        return False, err
    ok, blobs, err = ws_objects._read_commit_blobs(repo, entries, deadline=deadline, stop_requested=stop_requested)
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
    workspace: tuple[Path, str],
    isolation: str,
    pre_ignored: list[str],
    materialization: tuple[Path, dict[str, tuple[str, str]] | None],
    stop_requested: Callable[[], bool] | None,
) -> tuple[bool, str | None, list[str], str]:
    """Verify executed read-only materialization AND primary workspace remained at end_head with no mutations."""
    resolved_ws, end_head = workspace
    exec_cwd, materialized_manifest = materialization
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
    post_head = ws_identity.git_head(resolved_ws, deadline=grace, stop_requested=stop_requested)
    post_ok, post_dirty, post_err = ws_identity._porcelain_status_lines(
        resolved_ws, deadline=grace, stop_requested=stop_requested,
    )
    post_ig_ok, post_ws_ignored, post_ig_err = ws_identity._porcelain_status_lines(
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
