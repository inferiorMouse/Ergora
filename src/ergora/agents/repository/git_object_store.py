"""Walk selected Git trees and verify pinned objects in the isolated repository."""

import hashlib
import os
import re
import signal
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ergora.definitions.bundles as definition_bundles
from ergora.agents.repository import git_blobs, git_worker
from ergora.evidence import git_commands
from ergora.runtime.process import detached_spawn
from ergora.runtime.process.windows_job import spawn_in_process_job
from ergora.storage.git import GitLimits, offline_git_command

_GIT_TREE_LIMIT = 64 << 20
_GIT_MAX_FILES = 100_000
_GIT_MAX_TOTAL_TREE_BYTES = 64 << 20
_GIT_MAX_PATH_BYTES = 16 << 20


def _verify_git_object_oid(kind: str, oid: str, data: bytes) -> None:
    header = f"{kind} {len(data)}\0".encode("ascii")
    if len(oid) == 40:
        hasher = hashlib.sha1(header, usedforsecurity=False)
    elif len(oid) == 64:
        hasher = hashlib.sha256(header)
    else:
        raise ValueError(f"Git {kind} has unsupported object ID length")
    hasher.update(data)
    if hasher.hexdigest() != oid:
        raise ValueError(f"Git {kind} content differs from its pinned object ID (digest verification failed)")


def _parse_commit_tree_oid(raw_commit: bytes) -> str:
    header_block = raw_commit.split(b"\n\n", 1)[0]
    for line in header_block.split(b"\n"):
        if line.startswith(b"tree "):
            tree_oid = line[5:].decode("ascii")
            if git_blobs._GIT_OID_RE.fullmatch(tree_oid):
                return tree_oid
            raise ValueError("Malformed tree OID in Git commit object")
    raise ValueError("Git commit object is missing a tree header")


def _iter_raw_git_tree(raw: bytes, oid_bytes_len: int) -> Iterator[tuple[bytes, bytes, str]]:
    pos = 0
    total = len(raw)
    while pos < total:
        space = raw.find(b" ", pos)
        if space <= pos:
            raise ValueError("Malformed Git tree entry mode")
        mode = raw[pos:space]
        nul = raw.find(b"\x00", space + 1)
        if nul <= space + 1 or nul + 1 + oid_bytes_len > total:
            raise ValueError("Malformed Git tree entry name or OID")
        raw_name = raw[space + 1:nul]
        oid_hex = raw[nul + 1:nul + 1 + oid_bytes_len].hex()
        yield mode, raw_name, oid_hex
        pos = nul + 1 + oid_bytes_len


@dataclass(slots=True)
class _SelectorIndex:
    """O(depth) selector lookup avoiding O(files * selectors) scans at the 100k-file / 4096-selector ceiling."""

    exact: frozenset[str]
    ancestors: frozenset[str]

    @classmethod
    def build(cls, paths: list[str] | None) -> "_SelectorIndex | None":
        if paths is None:
            return None
        exact = frozenset(paths)
        ancestors: set[str] = set()
        for sel in exact:
            idx = sel.find("/")
            while idx >= 0:
                ancestors.add(sel[:idx])
                idx = sel.find("/", idx + 1)
        return cls(exact=exact, ancestors=frozenset(ancestors))

    def _has_selected_ancestor(self, rel: str) -> bool:
        idx = rel.find("/")
        while idx >= 0:
            if rel[:idx] in self.exact:
                return True
            idx = rel.find("/", idx + 1)
        return False

    def matches_file(self, rel: str) -> bool:
        return rel in self.exact or self._has_selected_ancestor(rel)

    def matches_dir(self, rel: str) -> bool:
        return rel in self.exact or rel in self.ancestors or self._has_selected_ancestor(rel)

    def prefix_inside_selected(self, prefix: str) -> bool:
        if not prefix:
            return False
        rel = prefix.rstrip("/")
        return rel in self.exact or self._has_selected_ancestor(rel)


def _decode_selected_tree_name(raw_name: bytes, *, inside_selected: bool) -> str | None:
    if raw_name.lower() == b".git":
        return None
    try:
        name = raw_name.decode("utf-8")
    except UnicodeDecodeError as error:
        if not inside_selected:
            return None
        raise ValueError("Invalid Git tree entry path encoding") from error
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        if not inside_selected:
            return None
        raise ValueError("Invalid Git tree entry path component")
    return name


class _GitObjectStore(git_blobs._BlobLRUMixin):
    """Long-lived offline git cat-file --batch worker with full Merkle tree authentication."""

    def __init__(self, git_dir: Path):
        self._init_cache()
        self.git_dir = git_dir
        self._git_dir_args = ("--git-dir", str(git_dir))
        self._git_checked = False
        self._proc_lock = threading.Lock()
        self._closed = False
        self._terminal_cleanup_error: BaseException | None = None
        self._proc_box: list[git_worker._ManagedGitWorker | None] = [None]
        self._channel: git_worker._GitPipeChannel | None = None
        self._finalizer = weakref.finalize(self, _close_git_process_box, self._proc_box)

    def _close_tracked_worker(self, worker: git_worker._ManagedGitWorker, *, timeout: float | None = None) -> None:
        try:
            worker.close(force=True, timeout=timeout)
        except BaseException as error:
            with self._proc_lock:
                if self._terminal_cleanup_error is None:
                    self._terminal_cleanup_error = error
            raise

    def _ensure_git_version(self, *, deadline: float | None = None) -> None:
        if self._git_checked:
            return
        timeout = 15.0 if deadline is None else min(15.0, deadline - time.monotonic())
        if timeout <= 0:
            raise ValueError("Git material read timed out")
        ver_cmd, ver_env = offline_git_command(self.git_dir, "--version")
        rc, ver_out, ver_err = git_commands.run(ver_cmd, ver_env, GitLimits(4096, timeout, 16_384))
        if rc != 0:
            detail = ver_err.decode("utf-8", errors="replace").strip()
            raise ValueError("Git material read failed: " + (detail or str(rc)))
        version = ver_out.decode("ascii", errors="replace").strip()
        match = re.fullmatch(r"git version (\d+)\.(\d+)[^\n]*", version)
        if match is None or tuple(map(int, match.groups())) < (2, 43):
            raise ValueError("Offline material reading requires Git 2.43 or later with GIT_NO_LAZY_FETCH support")
        self._git_checked = True

    def _run_git(self, *args: str, input_data: bytes | None = None, limit: int = _GIT_TREE_LIMIT) -> bytes:
        """Run an offline Git read with streaming bounded pipes only (zero temp files under Landlock)."""
        if self._closed:
            raise ValueError("Git object store is closed")
        self._ensure_git_version()
        command, env = offline_git_command(self.git_dir, *self._git_dir_args, *args)
        rc, out, err = git_commands.run(command, env, GitLimits(limit, 60, 16_384), input_data=input_data)
        if rc != 0:
            detail = err.decode("utf-8", errors="replace").strip()
            raise ValueError("Git material read failed: " + (detail or str(rc)))
        return out

    def _spawn_cat_file_worker(self, *, deadline: float | None = None) -> git_worker._ManagedGitWorker:
        command, env = offline_git_command(self.git_dir, *self._git_dir_args, "cat-file", "--batch")
        if sys.platform == "linux":
            spawn_deadline = time.monotonic() + 15.0 if deadline is None else min(time.monotonic() + 15.0, deadline)
            proc, cw, cr, outcome, _, _, _ = detached_spawn.spawn_linux_subreaper_detached(
                command,
                Path.cwd(),
                env,
                stdin_handle=subprocess.PIPE,
                stdout_handle=subprocess.PIPE,
                stderr_handle=subprocess.DEVNULL,
                lock_fd=None,
                deadline=spawn_deadline,
                text=False,
                detach_stderr=False,
            )
            worker = git_worker._ManagedGitWorker(proc, subreaper_control_w=cw, subreaper_cleanup_r=cr)
            if outcome != "ok":
                self._close_tracked_worker(worker)
                if outcome == "timed_out":
                    raise TimeoutError("Git material worker startup timed out")
                raise ValueError("Git material worker startup failed")
            return worker
        if os.name == "posix" and hasattr(signal, "SIGCHLD") and signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
            raise ValueError("Git subprocess exit status unavailable (reaped externally or SIGCHLD ignored)")
        proc, job = spawn_in_process_job(
            lambda flags: subprocess.Popen(
                command,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=os.name == "posix",
                creationflags=flags,
            )
        )
        return git_worker._ManagedGitWorker(proc, job=job)

    def _ensure_channel(self, *, deadline: float | None = None) -> git_worker._GitPipeChannel:
        with self._proc_lock:
            if self._closed:
                raise ValueError("Git object store is closed")
            worker = self._proc_box[0]
            if worker is not None and worker.is_alive() and self._channel is not None:
                return self._channel
        self._ensure_git_version(deadline=deadline)
        with self._proc_lock:
            if self._closed:
                raise ValueError("Git object store is closed")
            old_worker = self._proc_box[0]
            self._proc_box[0] = None
            self._channel = None
        if old_worker is not None:
            self._close_tracked_worker(old_worker)
        worker = self._spawn_cat_file_worker(deadline=deadline)
        try:
            channel = git_worker._GitPipeChannel(worker)
        except BaseException:
            self._close_tracked_worker(worker)
            raise
        closed_during_spawn = False
        with self._proc_lock:
            if self._closed:
                closed_during_spawn = True
            else:
                self._proc_box[0] = worker
                self._channel = channel
                return channel
        if closed_during_spawn:
            self._close_tracked_worker(worker)
        raise ValueError("Git object store is closed")

    def _reset_worker(self) -> None:
        with self._proc_lock:
            worker = self._proc_box[0]
            self._proc_box[0] = None
            self._channel = None
        if worker is not None:
            self._close_tracked_worker(worker)

    def _verify_raw_blob_streaming_locked(
        self,
        oid: str,
        expected_size: int,
        *,
        deadline: float | None = None,
    ) -> None:
        op_deadline = time.monotonic() + git_blobs._GIT_BLOB_READ_TIMEOUT
        effective_deadline = op_deadline if deadline is None else min(op_deadline, deadline)
        if effective_deadline <= time.monotonic():
            raise ValueError("Git material read timed out")
        channel = self._ensure_channel(deadline=effective_deadline)
        try:
            channel.write_all((oid + "\n").encode("ascii"), effective_deadline)
            header = channel.readline(effective_deadline)
            parts = header.rstrip(b"\n").split()
            if parts == [oid.encode("ascii"), b"missing"]:
                raise ValueError(git_blobs._MISSING_BLOB)
            if len(parts) != 3 or parts[0].decode("ascii", errors="replace") != oid or parts[1] != b"blob":
                raise ValueError("Git blob differs from its pinned inventory")
            size = int(parts[2])
            if size < 0 or size > git_blobs._GIT_LRU_SINGLE_MAX or size != expected_size:
                raise ValueError("Git blob size differs from its pinned inventory")
            obj_header = f"blob {size}\0".encode("ascii")
            if len(oid) == 40:
                hasher: Any = hashlib.sha1(obj_header, usedforsecurity=False)
            elif len(oid) == 64:
                hasher = hashlib.sha256(obj_header)
            else:
                raise ValueError("Git blob has unsupported object ID length")
            channel.stream_exact(size, hasher.update, effective_deadline)
            if channel.read_exact(1, effective_deadline) != b"\n":
                raise ValueError("Git blob differs from its pinned inventory")
            if hasher.hexdigest() != oid:
                raise ValueError("Git blob content differs from its pinned object ID (digest verification failed)")
        except (OSError, ValueError):
            self._reset_worker()
            raise

    def _read_raw_object_locked(
        self,
        oid: str,
        expected_kind: str,
        *,
        max_bytes: int,
        expected_size: int | None = None,
        deadline: float | None = None,
    ) -> bytes:
        op_deadline = time.monotonic() + git_blobs._GIT_BLOB_READ_TIMEOUT
        effective_deadline = op_deadline if deadline is None else min(op_deadline, deadline)
        if effective_deadline <= time.monotonic():
            raise ValueError("Git material read timed out")
        channel = self._ensure_channel(deadline=effective_deadline)
        try:
            channel.write_all((oid + "\n").encode("ascii"), effective_deadline)
            header = channel.readline(effective_deadline)
            parts = header.rstrip(b"\n").split()
            if expected_kind == "blob" and parts == [oid.encode("ascii"), b"missing"]:
                raise ValueError(git_blobs._MISSING_BLOB)
            if len(parts) != 3 or parts[0].decode("ascii", errors="replace") != oid or parts[1].decode("ascii", errors="replace") != expected_kind:
                raise ValueError(f"Git {expected_kind} differs from its pinned inventory")
            size = int(parts[2])
            if size < 0 or size > max_bytes or (expected_size is not None and size != expected_size):
                raise ValueError(f"Git {expected_kind} size differs from its pinned inventory")
            data = channel.read_exact(size, effective_deadline)
            if channel.read_exact(1, effective_deadline) != b"\n":
                raise ValueError(f"Git {expected_kind} differs from its pinned inventory")
            _verify_git_object_oid(expected_kind, oid, data)
            return data
        except (OSError, ValueError):
            self._reset_worker()
            raise

    def _record_tree_entry(
        self,
        mode_b: bytes,
        rel: str,
        entry_oid: str,
        selector_index: _SelectorIndex | None,
        state: tuple[dict[str, str], list[tuple[str, str]], list[int]],
    ) -> None:
        blob_oids, stack, counters = state
        if mode_b == b"40000":
            if selector_index is None or selector_index.matches_dir(rel):
                next_prefix = rel + "/"
                counters[1] += 1
                counters[2] += len(next_prefix.encode("utf-8"))
                if counters[1] > _GIT_MAX_FILES or counters[2] > _GIT_MAX_PATH_BYTES:
                    raise ValueError("Repository tree depth exceeds bounded inventory")
                stack.append((next_prefix, entry_oid))
            return
        if selector_index is None or selector_index.matches_file(rel):
            definition_bundles.relative_path(rel, "Repository view")
            counters[0] += len(rel.encode("utf-8"))
            if len(blob_oids) >= _GIT_MAX_FILES or counters[0] > _GIT_MAX_PATH_BYTES:
                raise ValueError("Repository view exceeds its bounded inventory")
            blob_oids[rel] = entry_oid

    def _collect_tree_entries(
        self,
        prefix: str,
        raw_tree: bytes,
        oid_bytes_len: int,
        selector_index: _SelectorIndex | None,
        state: tuple[dict[str, str], list[tuple[str, str]], list[int]],
    ) -> None:
        # counters = [blob_path_bytes, dirs_queued, pending_prefix_bytes]
        inside_selected = True if selector_index is None else selector_index.prefix_inside_selected(prefix)
        seen_names: set[str] = set()
        for mode_b, raw_name, entry_oid in _iter_raw_git_tree(raw_tree, oid_bytes_len):
            ordinary = mode_b in (b"40000", b"100644", b"100755")
            if (name := _decode_selected_tree_name(raw_name, inside_selected=inside_selected and ordinary)) is None:
                continue
            rel = f"{prefix}{name}"
            if selector_index is None or selector_index.matches_dir(rel) or selector_index.matches_file(rel):
                if name in seen_names:
                    raise ValueError(f"Duplicate or conflicting Git tree entry: {rel}")
                seen_names.add(name)
            if not ordinary:
                continue
            self._record_tree_entry(mode_b, rel, entry_oid, selector_index, state)

    def _walk_verified_tree(
        self, expected_tree: str, selector_index: _SelectorIndex | None, paths: list[str] | None,
    ) -> dict[str, str]:
        if paths == []:
            self._read_raw_object_locked(expected_tree, "tree", max_bytes=_GIT_TREE_LIMIT)
            return {}
        oid_bytes_len = len(expected_tree) // 2
        blob_oids: dict[str, str] = {}
        stack: list[tuple[str, str]] = [("", expected_tree)]
        counters = [0, 1, 0]
        total_tree_bytes = 0
        while stack:
            prefix, tree_oid = stack.pop()
            counters[2] = max(0, counters[2] - len(prefix.encode("utf-8")))
            raw_tree = self._read_raw_object_locked(tree_oid, "tree", max_bytes=_GIT_TREE_LIMIT)
            total_tree_bytes += len(raw_tree)
            if total_tree_bytes > _GIT_MAX_TOTAL_TREE_BYTES:
                raise ValueError("Repository tree metadata exceeds bounded inventory")
            self._collect_tree_entries(prefix, raw_tree, oid_bytes_len, selector_index, (blob_oids, stack, counters))
        return blob_oids

    def _resolve_blob_sizes(
        self, blob_oids: dict[str, str], *, max_blob_size: int | None = None,
    ) -> dict[str, tuple[str, int]]:
        if not blob_oids:
            return {}
        effective_max = git_blobs._GIT_LRU_SINGLE_MAX if max_blob_size is None else max_blob_size
        unique_oids = list(dict.fromkeys(blob_oids.values()))
        batch_input = "".join(f"{oid}\n" for oid in unique_oids).encode("ascii")
        raw = self._run_git("cat-file", "--batch-check", input_data=batch_input, limit=max(65_536, len(unique_oids) * 128))
        lines = raw.splitlines()
        if len(lines) != len(unique_oids) or any(line.endswith(b" missing") for line in lines):
            raise ValueError(git_blobs._MISSING_BLOB)
        sizes: dict[str, int] = {}
        for oid, line in zip(unique_oids, lines, strict=True):
            parts = line.split()
            if len(parts) != 3 or parts[:2] != [oid.encode("ascii"), b"blob"]:
                raise ValueError("Repository materialization differs from its pinned Git blobs")
            size = int(parts[2])
            if line != f"{oid} blob {size}".encode("ascii"):
                raise ValueError("Repository materialization differs from its pinned Git blobs")
            if size < 0 or size > effective_max:
                if max_blob_size is None:
                    raise git_blobs._OversizedGitBlobError("Repository view contains file exceeding bounded read size limit")
                raise ValueError("Repository view exceeds its bounded inventory")
            sizes[oid] = size
        return {rel: (oid, sizes[oid]) for rel, oid in sorted(blob_oids.items())}

    def index_objects(
        self,
        commit: str,
        paths: list[str] | None,
        overlay: dict[str, str],
        expected_tree: str,
        *,
        max_blob_size: int | None = None,
    ) -> dict[str, tuple[str, int]]:
        selector_index = _SelectorIndex.build(paths)
        with self._lock:
            try:
                raw_commit = self._read_raw_object_locked(commit, "commit", max_bytes=1 << 20)
                if _parse_commit_tree_oid(raw_commit) != expected_tree:
                    raise ValueError("Repository materialization differs from its reserved Git objects")
                blob_oids = self._walk_verified_tree(expected_tree, selector_index, paths)
            finally:
                self._drain_closed_worker_locked()
        for name, blob in overlay.items():
            definition_bundles.relative_path(name, "Repository overlay")
            if (
                not git_blobs._GIT_OID_RE.fullmatch(blob)
                or ".git" in name.lower().split("/")
                or (selector_index is not None and not selector_index.matches_file(name))
            ):
                raise ValueError("Repository overlay requires a selected path and a full frozen blob OID")
            blob_oids[name] = blob
        if len(blob_oids) > _GIT_MAX_FILES or sum(len(rel.encode("utf-8")) for rel in blob_oids) > _GIT_MAX_PATH_BYTES:
            raise ValueError("Repository view exceeds its bounded inventory")
        git_blobs._reject_path_collisions(blob_oids)
        return self._resolve_blob_sizes(blob_oids, max_blob_size=max_blob_size)

    def read_blob_bytes_bounded(self, oid: str, expected_size: int, *, max_bytes: int) -> bytes:
        with self._lock:
            try:
                return self._read_raw_object_locked(oid, "blob", max_bytes=max_bytes, expected_size=expected_size)
            finally:
                self._drain_closed_worker_locked()

    def verify_blobs_content(self, objects: Mapping[str, tuple[str, int]]) -> None:
        """Stream and cryptographically verify every pinned blob's OID in <=64 KiB peak RAM."""
        if not objects:
            return
        if len(objects) > _GIT_MAX_FILES:
            raise ValueError("Repository view exceeds its bounded inventory")
        unique: list[tuple[str, int]] = list(dict.fromkeys(objects.values()))
        with self._lock:
            try:
                for oid, size in unique:
                    if size < 0 or size > git_blobs._GIT_LRU_SINGLE_MAX:
                        raise git_blobs._OversizedGitBlobError("Repository view contains file exceeding bounded read size limit")
                    self._verify_raw_blob_streaming_locked(oid, size)
            finally:
                self._drain_closed_worker_locked()

    def _fetch_verified_blob(self, oid: str, expected_size: int, *, deadline: float | None = None) -> bytes:
        return self._read_raw_object_locked(
            oid, "blob", max_bytes=git_blobs._GIT_LRU_SINGLE_MAX, expected_size=expected_size, deadline=deadline,
        )

    def _drain_closed_worker_locked(self, *, timeout: float | None = None) -> None:
        with self._proc_lock:
            if not self._closed:
                return
            worker = self._proc_box[0]
            self._proc_box[0] = None
            self._channel = None
        try:
            if worker is not None:
                self._close_tracked_worker(worker, timeout=timeout)
        finally:
            self._cache.clear()
            self._cache_bytes = 0

    def _on_lock_release_locked(self) -> None:
        self._drain_closed_worker_locked()

    def abort(self) -> None:
        """Signal any active Git worker to stop without closing raw stream FDs underneath active readers."""
        with self._proc_lock:
            self._closed = True
            worker = self._proc_box[0]
        if worker is not None:
            worker.request_stop()

    def close(self, *, timeout: float | None = None) -> None:
        close_deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        self.abort()
        remaining = None if close_deadline is None else max(0.0, close_deadline - time.monotonic())
        acquired = self._lock.acquire() if remaining is None else self._lock.acquire(timeout=remaining)
        if not acquired:
            # Keep stream descriptor closure with the active I/O lock owner to avoid closing reused FDs;
            # never return cleanly while another thread still holds _lock (I/O, spawn, or worker drain).
            with self._proc_lock:
                active_worker = self._proc_box[0]
                recorded_error = self._terminal_cleanup_error
            if active_worker is not None:
                active_worker.request_stop()
            if recorded_error is not None:
                raise recorded_error
            raise ValueError("Git object store close timed out while worker I/O remained active")
        try:
            drain_timeout = None if close_deadline is None else max(0.0, close_deadline - time.monotonic())
            self._drain_closed_worker_locked(timeout=drain_timeout)
        finally:
            self._lock.release()
        with self._proc_lock:
            recorded_error = self._terminal_cleanup_error
        if recorded_error is not None:
            raise recorded_error


def _close_git_process_box(box: list[git_worker._ManagedGitWorker | None]) -> None:
    worker = box[0]
    box[0] = None
    if worker is not None:
        worker.close(force=True)
