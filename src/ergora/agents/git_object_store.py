"""Zero-copy Git-object store, bounded Git worker lifecycle, and Unix-socket proxy server."""

import hashlib
import hmac
import json
import os
import re
import secrets
import selectors
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import weakref
from array import array
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ergora.definitions.bundles as definition_bundles
from ergora.evidence.mcp_cleanup import (
    resolve_git_physical_store_dirs,
    verify_git_repo_store_grant,
)
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.runtime import processes
from ergora.runtime.windows_job import Job, SyncIoCanceller, spawn_in_process_job
from ergora.storage.git import offline_git_command

_MISSING_BLOB = (
    "Repository materialization is missing pinned Git blobs. For a partial clone, obtain authorization to prefetch "
    "the pinned objects or run `git archive <commit> >/dev/null` before retrying. Lazy fetch is disabled."
)
_PAGE_BYTES = 65_536
_GIT_TREE_LIMIT = 64 << 20
_GIT_LRU_MAX_BLOBS = 64
_GIT_LRU_MAX_BYTES = 32 << 20
_SCAN_BYTES = 8 << 20
_GIT_LRU_SINGLE_MAX = _SCAN_BYTES
_GIT_OID_RE = re.compile(r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
_LINE_BREAK_RE = re.compile(rb"\r\n|\n|\r")


class _OversizedGitBlobError(ValueError):
    """Raised when a selected blob exceeds the single-blob zero-copy read ceiling."""


def _git_inventory_sha256(objects: dict[str, tuple[str, int]]) -> str:
    return canonical_sha256([[rel, oid, size] for rel, (oid, size) in sorted(objects.items())])


def _reject_path_collisions(rel_paths: Iterable[str]) -> None:
    files = set(rel_paths)
    for rel in files:
        idx = rel.find("/")
        while idx >= 0:
            if rel[:idx] in files:
                raise ValueError(f"Repository path collision between file and directory: {rel[:idx]}")
            idx = rel.find("/", idx + 1)



def line_break_count(chunk: bytes, next_byte: bytes = b"") -> int:
    breaks = chunk.count(b"\n") + chunk.count(b"\r") - chunk.count(b"\r\n")
    if next_byte == b"\n" and chunk.endswith(b"\r"):
        breaks -= 1
    return breaks



def _nth_break_end(block: bytes, n: int) -> int:
    for index, match in enumerate(_LINE_BREAK_RE.finditer(block), 1):
        if index == n:
            return match.end()
    raise ValueError("Task MCP line index out of range")


@dataclass(frozen=True, slots=True)
class _LineIndex:
    size: int
    line_offsets: array
    total_lines: int

    def memory_bytes(self) -> int:
        return len(self.line_offsets) * self.line_offsets.itemsize + 128

    def line_start_offset(self, line_no: int, read_block: Callable[[int, int], bytes]) -> int:
        if line_no == 1:
            return 0
        needed = line_no - 1
        block_idx = bisect_left(self.line_offsets, needed) - 1
        block_start = block_idx * _PAGE_BYTES
        block = read_block(block_start, min(block_start + _PAGE_BYTES, self.size))
        return block_start + _nth_break_end(block, needed - self.line_offsets[block_idx])

    def line_at_offset(self, byte_offset: int, read_block: Callable[[int, int], bytes]) -> int:
        block_idx = byte_offset // _PAGE_BYTES
        block_start = block_idx * _PAGE_BYTES
        local = byte_offset - block_start
        block = read_block(block_start, min(block_start + _PAGE_BYTES, self.size))
        return 1 + self.line_offsets[block_idx] + line_break_count(block[:local], block[local:local + 1])


class _LineIndexBuilder:
    __slots__ = ("_max_entries", "ends_with_break", "line_offsets", "prev_cr")

    def __init__(self, *, max_entries: int | None = None) -> None:
        self._max_entries = max_entries
        self.line_offsets: array = array("I", [0])
        self.prev_cr = False
        self.ends_with_break = False

    def feed(self, block: bytes) -> None:
        if self.prev_cr and block.startswith(b"\n"):
            self.line_offsets[-1] -= 1
        if self._max_entries is not None and len(self.line_offsets) >= self._max_entries:
            raise ValueError("Task MCP line index exceeds memory bound")
        self.line_offsets.append(self.line_offsets[-1] + line_break_count(block))
        self.prev_cr = block.endswith(b"\r")
        self.ends_with_break = block.endswith((b"\n", b"\r"))

    def finish(self, size: int) -> _LineIndex:
        total_lines = 0 if size == 0 else self.line_offsets[-1] + (0 if self.ends_with_break else 1)
        return _LineIndex(size, self.line_offsets, total_lines)


def _build_line_index(
    size: int,
    read_block: Callable[[int, int], bytes],
    *,
    read_step: int = _PAGE_BYTES,
    max_entries: int | None = None,
) -> _LineIndex:
    builder = _LineIndexBuilder(max_entries=max_entries)
    if read_step == _PAGE_BYTES:
        for offset in range(0, size, _PAGE_BYTES):
            builder.feed(read_block(offset, min(offset + _PAGE_BYTES, size)))
        return builder.finish(size)
    buf = bytearray()
    for offset in range(0, size, read_step):
        buf.extend(read_block(offset, min(offset + read_step, size)))
        while len(buf) >= _PAGE_BYTES:
            builder.feed(bytes(buf[:_PAGE_BYTES]))
            del buf[:_PAGE_BYTES]
    if buf:
        builder.feed(bytes(buf))
    return builder.finish(size)



GIT_STORE_SOCKET_ENV = "ERGORA_GIT_STORE_SOCKET"
GIT_STORE_AUTH_ENV = "ERGORA_GIT_STORE_AUTH"
_GIT_BLOB_READ_TIMEOUT = 30.0
_GIT_MAX_FILES = 100_000
_GIT_MAX_TOTAL_TREE_BYTES = 64 << 20
_GIT_MAX_PATH_BYTES = 16 << 20
_PROXY_MAX_HANDLERS = 16
_PROXY_INVENTORY_PAGE_ENTRIES = 2000
_PROXY_FRAME_LIMIT = 4 << 20
_MAX_LINE_INDEX_ENTRIES = _GIT_LRU_SINGLE_MAX // _PAGE_BYTES + 2


def _close_streams(*streams: Any) -> None:
    for stream in streams:
        if stream is not None:
            with suppress(OSError):
                stream.close()


def _kill_git_process_only(proc: subprocess.Popen[bytes] | None, job: Job | None = None) -> None:
    """Terminate a stuck Git worker without touching locked Python streams or reaping POSIX zombies."""
    if job is not None:
        with suppress(OSError):
            job.terminate()
    if proc is None:
        return
    if os.name == "posix":
        # Never call proc.kill() on POSIX: CPython's Popen.kill() calls poll() and silently reaps zombies,
        # which would release proc.pid/PGID for kernel reuse before the single owner calls wait().
        if proc.returncode is not None or proc.pid <= 0:
            return
        if hasattr(signal, "SIGCHLD") and signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
            return
        if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            try:
                os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            except ChildProcessError:
                return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            with suppress(OSError):
                os.kill(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        return
    with suppress(OSError):
        proc.kill()


class _ManagedGitWorker:
    """Single-owner lifecycle wrapper ensuring a Git worker's PGID is never signaled after reaping."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        job: Job | None = None,
        *,
        subreaper_control_w: int | None = None,
        subreaper_cleanup_r: int | None = None,
    ):
        self.proc = proc
        self._job = job
        self._subreaper_control_w = subreaper_control_w
        self._subreaper_cleanup_r = subreaper_cleanup_r
        self._uses_subreaper = subreaper_control_w is not None or subreaper_cleanup_r is not None
        self._lock = threading.Lock()
        self._reaped = False
        self._cleanup_error: BaseException | None = None

    def _stop_subreaper_locked(self, *, timeout: float | None = None) -> None:
        cw, cr = self._subreaper_control_w, self._subreaper_cleanup_r
        self._subreaper_control_w = None
        self._subreaper_cleanup_r = None
        if cw is not None or cr is not None:
            confirmed = processes.stop_linux_subreaper_process(self.proc, cw, cleanup_r=cr, timeout=timeout)
            processes.pop_linux_subreaper_returncode(self.proc)
            if not confirmed:
                self._cleanup_error = ValueError("Managed Git worker subreaper cleanup could not be confirmed")
            else:
                self._reaped = True

    def _subreaper_alive_locked(self) -> bool:
        if self._subreaper_cleanup_r is None:
            return False
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self._subreaper_cleanup_r, selectors.EVENT_READ)
                return not selector.select(timeout=0.0)
        except OSError:
            return False

    def _direct_alive_locked(self) -> bool:
        if os.name == "posix" and hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            try:
                return os.waitid(os.P_PID, self.proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None
            except ChildProcessError:
                self._reaped = True
                return False
        if self.proc.poll() is not None:
            self._reaped = True
            return False
        return True

    def is_alive(self) -> bool:
        with self._lock:
            if self._reaped:
                return False
            return self._subreaper_alive_locked() if self._uses_subreaper else self._direct_alive_locked()

    def request_stop(self) -> None:
        """Non-blocking stop kick so blocked I/O wakes up without consuming proxy close budget."""
        if not self._lock.acquire(blocking=False):
            return
        try:
            if self._reaped:
                return
            if self._uses_subreaper:
                cw = self._subreaper_control_w
                self._subreaper_control_w = None
                processes.signal_linux_subreaper_stop(self.proc, cw)
                return
            _kill_git_process_only(self.proc, self._job)
        finally:
            self._lock.release()

    def kill_tree(self) -> None:
        with self._lock:
            if self._reaped:
                return
            if self._uses_subreaper:
                self._stop_subreaper_locked()
                return
            _kill_git_process_only(self.proc, self._job)

    def _close_subreaper(self, *, force: bool, timeout: float | None = None) -> None:
        if not force:
            _close_streams(self.proc.stdin)
        with self._lock:
            if not self._reaped:
                self._stop_subreaper_locked(timeout=timeout)
                if not self._reaped:
                    wait_s = 1.0 if timeout is None else min(1.0, max(0.0, timeout))
                    if wait_s > 0:
                        with suppress(OSError, subprocess.TimeoutExpired):
                            self.proc.wait(timeout=wait_s)
                    if self.proc.poll() is not None and self._cleanup_error is None:
                        self._reaped = True
            cleanup_error = self._cleanup_error
        _close_streams(self.proc.stdin, self.proc.stdout, self.proc.stderr)
        if cleanup_error is not None:
            raise cleanup_error

    def _graceful_wait_direct(self) -> bool:
        _close_streams(self.proc.stdin)
        if os.name == "posix" and hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            return _wait_unreaped_posix(self.proc, time.monotonic() + 0.5) == "reaped"
        try:
            self.proc.wait(timeout=0.5)
            with self._lock:
                self._reaped = True
        except subprocess.TimeoutExpired:
            pass
        return False

    def close(self, *, force: bool = False, timeout: float | None = None) -> None:
        if self._uses_subreaper:
            self._close_subreaper(force=force, timeout=timeout)
            return
        job_close_error: BaseException | None = None
        auto_reaped = False if force else self._graceful_wait_direct()
        with self._lock:
            if not self._reaped:
                if not auto_reaped:
                    _kill_git_process_only(self.proc, self._job)
                try:
                    self.proc.wait(timeout=2.0 if timeout is None else min(2.0, max(0.0, timeout)))
                    self._reaped = True
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if self._job is not None:
                job, self._job = self._job, None
                try:
                    job.close()
                except (OSError, TimeoutError) as error:
                    job_close_error = error
        _close_streams(self.proc.stdin, self.proc.stdout, self.proc.stderr)
        if job_close_error is not None:
            raise ValueError(f"Managed Git worker Job cleanup failed: {job_close_error}") from job_close_error


def _drain_bounded_stderr(stream: Any, chunks: list[bytes]) -> None:
    if stream is None:
        return
    total_err = 0
    while True:
        try:
            piece = stream.read(4096)
        except (OSError, ValueError):
            break
        if not piece:
            break
        if total_err < 16_384:
            chunks.append(piece[: 16_384 - total_err])
            total_err += len(piece)


def _feed_bounded_stdin(stream: Any, input_data: bytes) -> None:
    if stream is None:
        return
    try:
        stream.write(input_data)
        stream.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        with suppress(OSError):
            stream.close()


def _read_bounded_stdout_posix(proc: subprocess.Popen[bytes], limit: int, deadline: float) -> bytes:
    stdout = proc.stdout
    if stdout is None:
        return b""
    fd = stdout.fileno()
    os.set_blocking(fd, False)
    chunks: list[bytes] = []
    total = 0
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Git material read timed out")
            try:
                ready = selector.select(timeout=min(0.05, remaining))
            except InterruptedError:
                continue
            if not ready:
                continue
            try:
                piece = os.read(fd, 65_536)
            except BlockingIOError:
                continue
            if not piece:
                return b"".join(chunks)
            total += len(piece)
            if total > limit:
                raise ValueError("Repository view exceeds its bounded inventory")
            chunks.append(piece)


def _read_bounded_stdout_blocking(
    proc: subprocess.Popen[bytes], stdout: Any, limit: int, deadline: float, job: Job | None = None,
) -> bytes:
    timed_out = threading.Event()
    done = threading.Event()
    canceller = SyncIoCanceller()

    def _on_timeout() -> None:
        timed_out.set()
        _kill_git_process_only(proc, job)
        while not done.is_set():
            canceller.cancel()
            done.wait(0.05)

    timer = threading.Timer(max(0.0, deadline - time.monotonic()), _on_timeout)
    timer.daemon = True
    timer.start()
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            if timed_out.is_set() or time.monotonic() > deadline:
                _kill_git_process_only(proc, job)
                raise ValueError("Git material read timed out")
            try:
                piece = stdout.read(65_536)
            except OSError as error:
                if timed_out.is_set():
                    raise ValueError("Git material read timed out") from error
                raise
            if not piece:
                if timed_out.is_set():
                    raise ValueError("Git material read timed out")
                return b"".join(chunks)
            total += len(piece)
            if total > limit:
                _kill_git_process_only(proc, job)
                raise ValueError("Repository view exceeds its bounded inventory")
            chunks.append(piece)
    finally:
        done.set()
        timer.cancel()
        canceller.close()


def _read_bounded_stdout(
    proc: subprocess.Popen[bytes], limit: int, deadline: float, job: Job | None = None,
) -> bytes:
    stdout = proc.stdout
    if stdout is None:
        return b""
    if os.name == "posix":
        return _read_bounded_stdout_posix(proc, limit, deadline)
    return _read_bounded_stdout_blocking(proc, stdout, limit, deadline, job=job)


def _wait_unreaped_posix(proc: subprocess.Popen[bytes], deadline: float) -> str:
    """Wait for ``proc`` to exit without reaping so its isolated PGID remains unrecyclable."""
    step = 0.005
    while True:
        try:
            if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                return "exited"
        except ChildProcessError:
            return "reaped"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        time.sleep(min(step, remaining))
        step = min(step * 2, 0.05)


def _wait_git_exit(
    proc: subprocess.Popen[bytes], err_thread: threading.Thread, deadline: float, job: Job | None,
) -> int:
    if os.name == "posix" and hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
        wait_state = _wait_unreaped_posix(proc, deadline)
        if wait_state == "timeout":
            raise ValueError("Git material read timed out")
        if wait_state == "reaped":
            raise ValueError("Git subprocess exit status unavailable (reaped externally or SIGCHLD ignored)")
        err_thread.join(timeout=min(0.2, max(0.05, deadline - time.monotonic())))
        _kill_git_process_only(proc, job)
        return proc.wait()
    try:
        return proc.wait(timeout=max(0.05, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as error:
        raise ValueError("Git material read timed out") from error


def _wait_subreaper_cleanup_fd(cleanup_r: int, deadline: float) -> None:
    with selectors.DefaultSelector() as selector:
        selector.register(cleanup_r, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Git material read timed out")
            try:
                if selector.select(timeout=min(0.05, remaining)):
                    return
            except InterruptedError:
                continue


def _join_and_close_git_threads(
    proc: subprocess.Popen[bytes],
    err_thread: threading.Thread,
    in_thread: threading.Thread | None,
    *,
    err_started: bool,
    in_started: bool,
) -> bool:
    if in_thread is not None and in_started:
        in_thread.join(timeout=2.0)
    if err_started:
        err_thread.join(timeout=2.0)
    err_alive = err_started and err_thread.is_alive()
    in_alive = in_thread is not None and in_started and in_thread.is_alive()
    to_close: list[Any] = [proc.stdout]
    if not in_alive:
        to_close.append(proc.stdin)
    if not err_alive:
        to_close.append(proc.stderr)
    _close_streams(*to_close)
    return err_alive or in_alive


def _run_git_bounded_linux(
    command: list[str],
    env: dict[str, str],
    *,
    input_data: bytes | None,
    limit: int,
    timeout: float,
) -> tuple[int, bytes, bytes]:
    deadline = time.monotonic() + timeout
    proc, control_w, cleanup_r, startup_outcome, _, _, _ = processes.spawn_linux_subreaper_process(
        command,
        Path.cwd(),
        env,
        stdin_handle=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
        stdout_handle=subprocess.PIPE,
        stderr_handle=subprocess.PIPE,
        lock_fd=None,
        deadline=deadline,
        text=False,
        detach_stderr=True,
    )
    stderr_chunks: list[bytes] = []
    err_thread = threading.Thread(target=_drain_bounded_stderr, args=(proc.stderr, stderr_chunks), daemon=True)
    in_thread = (
        threading.Thread(target=_feed_bounded_stdin, args=(proc.stdin, input_data), daemon=True)
        if input_data is not None
        else None
    )
    err_started = in_started = succeeded = False
    confirmed = False
    reported_rc: int | None = None
    lingering_pipes = False
    try:
        if startup_outcome != "ok":
            raise ValueError("Git material read timed out")
        err_thread.start()
        err_started = True
        if in_thread is not None:
            in_thread.start()
            in_started = True
        out = _read_bounded_stdout_posix(proc, limit, deadline)
        _wait_subreaper_cleanup_fd(cleanup_r, deadline)
        succeeded = True
    finally:
        confirmed = processes.stop_linux_subreaper_process(proc, control_w, cleanup_r=cleanup_r)
        reported_rc = processes.pop_linux_subreaper_returncode(proc)
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)
        lingering_pipes = _join_and_close_git_threads(
            proc, err_thread, in_thread, err_started=err_started, in_started=in_started,
        )
    if succeeded:
        if not confirmed or reported_rc is None:
            raise ValueError("Git subprocess cleanup or exit status was unconfirmed")
        if lingering_pipes:
            raise ValueError("Git subprocess left a surviving descendant holding pipes open")
    return reported_rc if reported_rc is not None else 1, out, b"".join(stderr_chunks)


def _run_git_bounded(
    command: list[str],
    env: dict[str, str],
    *,
    input_data: bytes | None = None,
    limit: int = _GIT_TREE_LIMIT,
    timeout: float = 60.0,
) -> tuple[int, bytes, bytes]:
    """Run an offline Git command with streaming stdout cap and hard wall deadline."""
    if sys.platform == "linux":
        return _run_git_bounded_linux(command, env, input_data=input_data, limit=limit, timeout=timeout)
    if os.name == "posix" and hasattr(signal, "SIGCHLD") and signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        raise ValueError("Git subprocess exit status unavailable (reaped externally or SIGCHLD ignored)")
    deadline = time.monotonic() + timeout
    proc, job = spawn_in_process_job(
        lambda flags: subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
            creationflags=flags,
        )
    )
    stderr_chunks: list[bytes] = []
    err_thread = threading.Thread(target=_drain_bounded_stderr, args=(proc.stderr, stderr_chunks), daemon=True)
    in_thread = (
        threading.Thread(target=_feed_bounded_stdin, args=(proc.stdin, input_data), daemon=True)
        if input_data is not None
        else None
    )
    err_started = in_started = reaped = succeeded = lingering_pipes = False
    job_close_error: BaseException | None = None
    try:
        err_thread.start()
        err_started = True
        if in_thread is not None:
            in_thread.start()
            in_started = True
        out = _read_bounded_stdout(proc, limit, deadline, job=job)
        rc = _wait_git_exit(proc, err_thread, deadline, job)
        reaped = succeeded = True
    finally:
        if not reaped:
            _kill_git_process_only(proc, job)
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
        if job is not None:
            try:
                job.close()
            except (OSError, TimeoutError) as error:
                job_close_error = error
        lingering_pipes = _join_and_close_git_threads(
            proc, err_thread, in_thread, err_started=err_started, in_started=in_started,
        )
    if succeeded and job_close_error is not None:
        raise ValueError(f"Git subprocess Job cleanup failed: {job_close_error}") from job_close_error
    if succeeded and lingering_pipes:
        raise ValueError("Git subprocess left a surviving descendant holding pipes open")
    return rc, out, b"".join(stderr_chunks)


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
            if _GIT_OID_RE.fullmatch(tree_oid):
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


def _run_with_deadline_watchdog(worker: _ManagedGitWorker, deadline: float, fn: Callable[[], Any]) -> Any:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        worker.kill_tree()
        raise ValueError("Git material read timed out")
    timed_out = threading.Event()
    done = threading.Event()
    canceller = SyncIoCanceller()

    def _on_timeout() -> None:
        timed_out.set()
        worker.kill_tree()
        while not done.is_set():
            canceller.cancel()
            done.wait(0.05)

    timer = threading.Timer(remaining, _on_timeout)
    timer.daemon = True
    timer.start()
    try:
        result = fn()
    except OSError as error:
        if timed_out.is_set():
            raise ValueError("Git material read timed out") from error
        raise
    finally:
        done.set()
        timer.cancel()
        canceller.close()
    if timed_out.is_set() or time.monotonic() > deadline:
        worker.kill_tree()
        raise ValueError("Git material read timed out")
    return result


class _GitPipeChannel:
    """Deadline-bounded reader/writer for a long-lived git cat-file --batch worker."""

    def __init__(self, worker: _ManagedGitWorker):
        proc = worker.proc
        if proc.stdin is None or proc.stdout is None:
            raise ValueError("Git object worker stdio unavailable")
        self.worker = worker
        self.proc = proc
        self._buf = bytearray()
        self._posix = os.name == "posix"
        self._in_fd = proc.stdin.fileno() if self._posix else -1
        self._out_fd = proc.stdout.fileno() if self._posix else -1
        if self._posix:
            os.set_blocking(self._in_fd, False)
            os.set_blocking(self._out_fd, False)

    def write_all(self, data: bytes, deadline: float) -> None:
        if not self._posix:
            stdin = self.proc.stdin
            if stdin is None:
                raise ValueError("Git object worker stdin unavailable")
            _run_with_deadline_watchdog(self.worker, deadline, lambda: (stdin.write(data), stdin.flush()))
            return
        view = memoryview(data)
        sent = 0
        with selectors.DefaultSelector() as selector:
            selector.register(self._in_fd, selectors.EVENT_WRITE)
            while sent < len(data):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("Git material read timed out")
                if not selector.select(timeout=min(0.05, remaining)):
                    continue
                try:
                    written = os.write(self._in_fd, view[sent:])
                except BlockingIOError:
                    continue
                if written <= 0:
                    raise ValueError("Git object worker closed stdin")
                sent += written

    def _fill(self, wanted: int, deadline: float) -> bytes:
        if not self._posix:
            stdout = self.proc.stdout
            if stdout is None:
                raise ValueError("Git object worker stdout unavailable")
            reader = getattr(stdout, "read1", stdout.read)
            piece = _run_with_deadline_watchdog(self.worker, deadline, lambda: reader(wanted))
            if not piece:
                raise ValueError("Git blob differs from its pinned inventory")
            return piece
        with selectors.DefaultSelector() as selector:
            selector.register(self._out_fd, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("Git material read timed out")
                if not selector.select(timeout=min(0.05, remaining)):
                    continue
                try:
                    piece = os.read(self._out_fd, wanted)
                except BlockingIOError:
                    continue
                if not piece:
                    raise ValueError("Git blob differs from its pinned inventory")
                return piece

    def readline(self, deadline: float, max_bytes: int = 4096) -> bytes:
        while True:
            idx = self._buf.find(b"\n")
            if idx >= 0:
                if idx + 1 > max_bytes:
                    raise ValueError("Git object worker header exceeded limit")
                line = bytes(self._buf[:idx + 1])
                del self._buf[:idx + 1]
                return line
            if len(self._buf) >= max_bytes:
                raise ValueError("Git object worker header exceeded limit")
            self._buf.extend(self._fill(min(4096, max_bytes - len(self._buf) + 1), deadline))

    def read_exact(self, length: int, deadline: float) -> bytes:
        while len(self._buf) < length:
            need = min(65_536, max(4096, length - len(self._buf)))
            self._buf.extend(self._fill(need, deadline))
        data = bytes(self._buf[:length])
        del self._buf[:length]
        return data

    def stream_exact(self, length: int, consumer: Callable[[bytes | memoryview], Any], deadline: float) -> None:
        """Stream exactly ``length`` bytes into ``consumer`` in bounded <=64 KiB chunks."""
        remaining = length
        if self._buf and remaining > 0:
            take = min(remaining, len(self._buf))
            with memoryview(self._buf)[:take] as view:
                consumer(view)
            del self._buf[:take]
            remaining -= take
        while remaining > 0:
            chunk = self._fill(min(65_536, remaining), deadline)
            if len(chunk) <= remaining:
                consumer(chunk)
                remaining -= len(chunk)
            else:
                consumer(chunk[:remaining])
                self._buf.extend(chunk[remaining:])
                remaining = 0


@dataclass(slots=True)
class _CachedBlob:
    data: bytes
    sha256: str | None
    line_index: _LineIndex | None
    weight: int


@dataclass(frozen=True, slots=True)
class _ColdBlobBudget:
    remaining_bytes: int
    remaining_reads: int
    max_scan_bytes: int
    deadline: float | None = None
    allow_timeout_defer: bool = False


class _BlobLRUMixin:
    """Bounded 32 MiB LRU cache with lazy SHA-256 and lazy packed _LineIndex construction."""

    _lock: threading.Lock
    _cache: OrderedDict[str, _CachedBlob]
    _cache_bytes: int
    bytes_read: int

    def _init_cache(self) -> None:
        self._lock = threading.Lock()
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self.bytes_read = 0

    def is_cached(self, oid: str) -> bool:
        with self._lock:
            return oid in self._cache

    def _evict_for(self, weight: int) -> bool:
        if weight > _GIT_LRU_MAX_BYTES:
            return False
        while self._cache and (len(self._cache) >= _GIT_LRU_MAX_BLOBS or self._cache_bytes + weight > _GIT_LRU_MAX_BYTES):
            _, evicted = self._cache.popitem(last=False)
            self._cache_bytes -= evicted.weight
        return True

    def _put_cached_bytes(self, oid: str, data: bytes) -> None:
        weight = len(data) + 256
        if not self._evict_for(weight):
            return
        self._cache[oid] = _CachedBlob(data=data, sha256=None, line_index=None, weight=weight)
        self._cache_bytes += weight

    def _fetch_verified_blob(self, oid: str, expected_size: int, *, deadline: float | None = None) -> bytes:
        raise NotImplementedError

    def _on_lock_release_locked(self) -> None:
        return

    def read_blob_bytes(self, oid: str, expected_size: int, *, deadline: float | None = None) -> bytes:
        if expected_size > _GIT_LRU_SINGLE_MAX:
            raise ValueError("Git repository file exceeds the bounded read size limit")
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._lock.acquire(timeout=remaining):
                raise ValueError("Git material read timed out")
        else:
            self._lock.acquire()
        try:
            cached = self._cache.get(oid)
            if cached is not None:
                self._cache.move_to_end(oid)
                return cached.data
            if deadline is not None and time.monotonic() >= deadline:
                raise ValueError("Git material read timed out")
            data = self._fetch_verified_blob(oid, expected_size, deadline=deadline)
            self.bytes_read += len(data)
            self._put_cached_bytes(oid, data)
            return data
        finally:
            try:
                self._on_lock_release_locked()
            finally:
                self._lock.release()

    def _acquire_lock(self, deadline: float | None) -> bool:
        if deadline is None:
            self._lock.acquire()
            return True
        remaining = deadline - time.monotonic()
        return remaining > 0 and self._lock.acquire(timeout=remaining)

    def _read_blob_with_budget_locked(
        self, oid: str, expected_size: int, budget: _ColdBlobBudget,
    ) -> tuple[str, bytes | None]:
        cached = self._cache.get(oid)
        if cached is not None:
            self._cache.move_to_end(oid)
            return "hit", cached.data
        if expected_size > budget.max_scan_bytes:
            return "skip", None
        if expected_size > budget.remaining_bytes or budget.remaining_reads <= 0:
            return "defer", None
        if budget.deadline is not None and time.monotonic() >= budget.deadline:
            if budget.allow_timeout_defer:
                return "defer", None
            raise ValueError("Git material read timed out")
        try:
            data = self._fetch_verified_blob(oid, expected_size, deadline=budget.deadline)
        except (ValueError, TimeoutError) as error:
            if budget.allow_timeout_defer and (isinstance(error, TimeoutError) or "timed out" in str(error).lower()):
                return "defer", None
            raise
        self.bytes_read += len(data)
        self._put_cached_bytes(oid, data)
        return "cold", data

    def read_blob_with_budget(
        self,
        oid: str,
        expected_size: int,
        budget: _ColdBlobBudget,
    ) -> tuple[str, bytes | None]:
        """Atomically evaluate LRU membership / cold budget / page wall deadline and fetch verified bytes."""
        if expected_size > _GIT_LRU_SINGLE_MAX:
            raise ValueError("Git repository file exceeds the bounded read size limit")
        if not self._acquire_lock(budget.deadline):
            if budget.allow_timeout_defer:
                return "defer", None
            raise ValueError("Git material read timed out")
        try:
            return self._read_blob_with_budget_locked(oid, expected_size, budget)
        finally:
            try:
                self._on_lock_release_locked()
            finally:
                self._lock.release()

    def read_blob_digest(self, oid: str, expected_size: int) -> tuple[bytes, str]:
        data = self.read_blob_bytes(oid, expected_size)
        with self._lock:
            cached = self._cache.get(oid)
            if cached is not None and cached.sha256 is not None:
                return cached.data, cached.sha256
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            cached = self._cache.get(oid)
            if cached is not None:
                cached.sha256 = digest
        return data, digest

    def line_index_from_bytes(self, oid: str, data: bytes) -> _LineIndex:
        if self._lock.acquire(blocking=False):
            try:
                cached = self._cache.get(oid)
                if cached is not None and cached.line_index is not None:
                    return cached.line_index
            finally:
                self._lock.release()
        line_index = _build_line_index(
            len(data),
            lambda start, end, raw=data: raw[start:end],
            max_entries=_MAX_LINE_INDEX_ENTRIES,
        )
        if self._lock.acquire(blocking=False):
            try:
                cached = self._cache.get(oid)
                if cached is not None:
                    if cached.line_index is not None:
                        return cached.line_index
                    extra = line_index.memory_bytes()
                    if self._cache_bytes + extra <= _GIT_LRU_MAX_BYTES:
                        cached.line_index = line_index
                        cached.weight += extra
                        self._cache_bytes += extra
            finally:
                self._lock.release()
        return line_index

    def read_blob_line_index(self, oid: str, expected_size: int) -> _LineIndex:
        data = self.read_blob_bytes(oid, expected_size)
        return self.line_index_from_bytes(oid, data)


class _GitObjectStore(_BlobLRUMixin):
    """Long-lived offline git cat-file --batch worker with full Merkle tree authentication."""

    def __init__(self, git_dir: Path):
        self._init_cache()
        self.git_dir = git_dir
        self._git_dir_args = ("--git-dir", str(git_dir))
        self._git_checked = False
        self._proc_lock = threading.Lock()
        self._closed = False
        self._terminal_cleanup_error: BaseException | None = None
        self._proc_box: list[_ManagedGitWorker | None] = [None]
        self._channel: _GitPipeChannel | None = None
        self._finalizer = weakref.finalize(self, _close_git_process_box, self._proc_box)

    def _close_tracked_worker(self, worker: _ManagedGitWorker, *, timeout: float | None = None) -> None:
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
        rc, ver_out, _ = _run_git_bounded(ver_cmd, ver_env, limit=4096, timeout=timeout)
        version = ver_out.decode("ascii", errors="replace").strip()
        match = re.fullmatch(r"git version (\d+)\.(\d+)[^\n]*", version)
        if rc != 0 or match is None or tuple(map(int, match.groups())) < (2, 43):
            raise ValueError("Offline material reading requires Git 2.43 or later with GIT_NO_LAZY_FETCH support")
        self._git_checked = True

    def _run_git(self, *args: str, input_data: bytes | None = None, limit: int = _GIT_TREE_LIMIT) -> bytes:
        """Run an offline Git read with streaming bounded pipes only (zero temp files under Landlock)."""
        if self._closed:
            raise ValueError("Git object store is closed")
        self._ensure_git_version()
        command, env = offline_git_command(self.git_dir, *self._git_dir_args, *args)
        rc, out, err = _run_git_bounded(command, env, input_data=input_data, limit=limit)
        if rc != 0:
            detail = err.decode("utf-8", errors="replace").strip()
            raise ValueError("Git material read failed: " + (detail or str(rc)))
        return out

    def _spawn_cat_file_worker(self, *, deadline: float | None = None) -> _ManagedGitWorker:
        command, env = offline_git_command(self.git_dir, *self._git_dir_args, "cat-file", "--batch")
        if sys.platform == "linux":
            spawn_deadline = time.monotonic() + 15.0 if deadline is None else min(time.monotonic() + 15.0, deadline)
            proc, cw, cr, outcome, _, _, _ = processes.spawn_linux_subreaper_detached(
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
            worker = _ManagedGitWorker(proc, subreaper_control_w=cw, subreaper_cleanup_r=cr)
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
        return _ManagedGitWorker(proc, job=job)

    def _ensure_channel(self, *, deadline: float | None = None) -> _GitPipeChannel:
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
            channel = _GitPipeChannel(worker)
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
        op_deadline = time.monotonic() + _GIT_BLOB_READ_TIMEOUT
        effective_deadline = op_deadline if deadline is None else min(op_deadline, deadline)
        if effective_deadline <= time.monotonic():
            raise ValueError("Git material read timed out")
        channel = self._ensure_channel(deadline=effective_deadline)
        try:
            channel.write_all((oid + "\n").encode("ascii"), effective_deadline)
            header = channel.readline(effective_deadline)
            parts = header.rstrip(b"\n").split()
            if parts == [oid.encode("ascii"), b"missing"]:
                raise ValueError(_MISSING_BLOB)
            if len(parts) != 3 or parts[0].decode("ascii", errors="replace") != oid or parts[1] != b"blob":
                raise ValueError("Git blob differs from its pinned inventory")
            size = int(parts[2])
            if size < 0 or size > _GIT_LRU_SINGLE_MAX or size != expected_size:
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
        op_deadline = time.monotonic() + _GIT_BLOB_READ_TIMEOUT
        effective_deadline = op_deadline if deadline is None else min(op_deadline, deadline)
        if effective_deadline <= time.monotonic():
            raise ValueError("Git material read timed out")
        channel = self._ensure_channel(deadline=effective_deadline)
        try:
            channel.write_all((oid + "\n").encode("ascii"), effective_deadline)
            header = channel.readline(effective_deadline)
            parts = header.rstrip(b"\n").split()
            if expected_kind == "blob" and parts == [oid.encode("ascii"), b"missing"]:
                raise ValueError(_MISSING_BLOB)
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
        effective_max = _GIT_LRU_SINGLE_MAX if max_blob_size is None else max_blob_size
        unique_oids = list(dict.fromkeys(blob_oids.values()))
        batch_input = "".join(f"{oid}\n" for oid in unique_oids).encode("ascii")
        raw = self._run_git("cat-file", "--batch-check", input_data=batch_input, limit=max(65_536, len(unique_oids) * 128))
        lines = raw.splitlines()
        if len(lines) != len(unique_oids) or any(line.endswith(b" missing") for line in lines):
            raise ValueError(_MISSING_BLOB)
        sizes: dict[str, int] = {}
        for oid, line in zip(unique_oids, lines, strict=True):
            parts = line.split()
            if len(parts) != 3 or parts[:2] != [oid.encode("ascii"), b"blob"]:
                raise ValueError("Repository materialization differs from its pinned Git blobs")
            size = int(parts[2])
            if size < 0 or size > effective_max:
                if max_blob_size is None:
                    raise _OversizedGitBlobError("Repository view contains file exceeding bounded read size limit")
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
                not _GIT_OID_RE.fullmatch(blob)
                or ".git" in name.lower().split("/")
                or (selector_index is not None and not selector_index.matches_file(name))
            ):
                raise ValueError("Repository overlay requires a selected path and a full frozen blob OID")
            blob_oids[name] = blob
        if len(blob_oids) > _GIT_MAX_FILES or sum(len(rel.encode("utf-8")) for rel in blob_oids) > _GIT_MAX_PATH_BYTES:
            raise ValueError("Repository view exceeds its bounded inventory")
        _reject_path_collisions(blob_oids)
        return self._resolve_blob_sizes(blob_oids, max_blob_size=max_blob_size)

    def read_blob_bytes_bounded(self, oid: str, expected_size: int, *, max_bytes: int) -> bytes:
        with self._lock:
            try:
                return self._read_raw_object_locked(oid, "blob", max_bytes=max_bytes, expected_size=expected_size)
            finally:
                self._drain_closed_worker_locked()

    def verify_blobs_present(self, objects: dict[str, tuple[str, int]]) -> None:
        if not objects:
            return
        unique: list[tuple[str, int]] = list(dict.fromkeys(objects.values()))
        batch_input = "".join(f"{oid}\n" for oid, _ in unique).encode("ascii")
        limit = max(65_536, len(unique) * 128)
        raw = self._run_git("cat-file", "--batch-check", input_data=batch_input, limit=limit)
        lines = raw.splitlines()
        if len(lines) != len(unique) or any(line.endswith(b" missing") for line in lines):
            raise ValueError(_MISSING_BLOB)
        for (oid, size), line in zip(unique, lines, strict=True):
            if line != f"{oid} blob {size}".encode("ascii"):
                raise ValueError("Repository materialization differs from its pinned Git blobs")

    def verify_blobs_content(self, objects: dict[str, tuple[str, int]]) -> None:
        """Stream and cryptographically verify every pinned blob's OID in <=64 KiB peak RAM."""
        if not objects:
            return
        if len(objects) > _GIT_MAX_FILES:
            raise ValueError("Repository view exceeds its bounded inventory")
        unique: list[tuple[str, int]] = list(dict.fromkeys(objects.values()))
        with self._lock:
            try:
                for oid, size in unique:
                    if size < 0 or size > _GIT_LRU_SINGLE_MAX:
                        raise _OversizedGitBlobError("Repository view contains file exceeding bounded read size limit")
                    self._verify_raw_blob_streaming_locked(oid, size)
            finally:
                self._drain_closed_worker_locked()

    def _fetch_verified_blob(self, oid: str, expected_size: int, *, deadline: float | None = None) -> bytes:
        return self._read_raw_object_locked(
            oid, "blob", max_bytes=_GIT_LRU_SINGLE_MAX, expected_size=expected_size, deadline=deadline,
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


def _close_git_process_box(box: list[_ManagedGitWorker | None]) -> None:
    worker = box[0]
    box[0] = None
    if worker is not None:
        worker.close(force=True)


_PROXY_REQUEST_TIMEOUT = 15.0
_PROXY_CLOSE_TIMEOUT = 2.0


def _set_remaining_socket_timeout(sock: socket.socket, deadline: float | None) -> None:
    if deadline is None:
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("Git object proxy request timed out")
    sock.settimeout(remaining)


def _sock_read_line(
    sock: socket.socket,
    buf: bytearray,
    max_bytes: int = 16_384,
    *,
    deadline: float | None = None,
) -> bytes:
    while True:
        idx = buf.find(b"\n")
        if idx >= 0:
            if idx + 1 > max_bytes:
                raise ValueError("Git object proxy frame exceeded limit")
            line = bytes(buf[:idx + 1])
            del buf[:idx + 1]
            return line
        if len(buf) >= max_bytes:
            raise ValueError("Git object proxy frame exceeded limit")
        _set_remaining_socket_timeout(sock, deadline)
        chunk = sock.recv(min(4096, max_bytes - len(buf) + 1))
        if not chunk:
            raise ValueError("Git object proxy connection closed")
        buf.extend(chunk)


def _sock_read_exact(
    sock: socket.socket,
    buf: bytearray,
    length: int,
    *,
    deadline: float | None = None,
) -> bytes:
    while len(buf) < length:
        _set_remaining_socket_timeout(sock, deadline)
        chunk = sock.recv(min(65_536, length - len(buf)))
        if not chunk:
            raise ValueError("Git object proxy truncated payload")
        buf.extend(chunk)
    data = bytes(buf[:length])
    del buf[:length]
    return data


def _proxy_hmac(key: bytes, domain: str, payload: dict[str, Any]) -> str:
    body = domain.encode("ascii") + b":" + canonical_json_bytes(payload)
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def _verify_proxy_mac(key: bytes, domain: str, message: dict[str, Any]) -> bool:
    raw_mac = message.get("mac")
    if not isinstance(raw_mac, str) or len(raw_mac) != 64 or not raw_mac.isascii():
        return False
    unsigned = {k: v for k, v in message.items() if k != "mac"}
    expected = _proxy_hmac(key, domain, unsigned)
    return hmac.compare_digest(raw_mac.encode("ascii"), expected.encode("ascii"))


def _verify_peer_uid(conn: socket.socket) -> None:
    if sys.platform != "linux" or not hasattr(socket, "SO_PEERCRED"):
        return
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    if uid != os.geteuid():
        raise ValueError("Git object proxy peer UID differs from current user")


def _open_pinned_socket_dir(parent: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(parent, flags)
    try:
        info = os.fstat(dir_fd)
        if info.st_uid != os.geteuid() or (info.st_mode & 0o022):
            raise ValueError("Git object proxy directory must be private and owned by current user")
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd


def _unix_socket_address(socket_path: Path, dir_fd: int | None = None) -> tuple[str, int | None]:
    if dir_fd is not None and sys.platform == "linux":
        return f"/proc/self/fd/{dir_fd}/{socket_path.name}", None
    raw = str(socket_path)
    if len(raw.encode("utf-8")) < 100 or sys.platform != "linux":
        return raw, None
    opened = os.open(socket_path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    return f"/proc/self/fd/{opened}/{socket_path.name}", opened


def _bind_unix_socket(sock: socket.socket, socket_path: Path, *, dir_fd: int | None = None) -> None:
    addr, temp_fd = _unix_socket_address(socket_path, dir_fd=dir_fd)
    try:
        sock.bind(addr)
    finally:
        if temp_fd is not None:
            os.close(temp_fd)


def _connect_unix_socket(sock: socket.socket, socket_path: Path) -> None:
    addr, temp_fd = _unix_socket_address(socket_path)
    try:
        sock.connect(addr)
    finally:
        if temp_fd is not None:
            os.close(temp_fd)


class GitObjectProxyServer:
    """Host-confined Unix socket proxy with mutual HMAC auth bound to one frozen repo descriptor."""

    def __init__(self, repo_view: dict, socket_path: Path):
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise ValueError("Host Git object proxy requires POSIX AF_UNIX sockets")
        git_dir, common_dir = verify_git_repo_store_grant(repo_view)
        self.socket_path = socket_path
        self._socket_name = socket_path.name
        self.token = secrets.token_hex(32)
        self._key = self.token.encode("ascii")
        self.store_dirs: tuple[Path, ...] = resolve_git_physical_store_dirs(git_dir, common_dir)
        self._materialization_sha256: str = repo_view["materialization_sha256"]
        self._commit: str = repo_view["commit"]
        self._tree_sha: str = repo_view["tree_sha"]
        self._paths: list[str] | None = repo_view["paths"]
        self._overlay_sha256: str | None = repo_view.get("overlay_sha256")
        self._dir_fd: int | None = None
        self._bound_stat: os.stat_result | None = None
        self._sock: socket.socket | None = None
        self._store = _GitObjectStore(Path(repo_view["git_dir"]))
        try:
            self._objects = self._store.index_objects(
                self._commit, self._paths, repo_view.get("overlay", {}), self._tree_sha,
            )
            if _git_inventory_sha256(self._objects) != repo_view["inventory_sha256"]:
                raise ValueError("Repository inventory differs from its sealed descriptor")
            self._sorted_items = [(rel, oid, size) for rel, (oid, size) in sorted(self._objects.items())]
            self._allowed: frozenset[tuple[str, int]] = frozenset(self._objects.values())
            self._dir_fd = _open_pinned_socket_dir(socket_path.parent)
            self._sock = self._bind_pinned_socket(af_unix, socket_path)
            self._stop = threading.Event()
            self._handler_sem = threading.BoundedSemaphore(_PROXY_MAX_HANDLERS)
            self._clients_lock = threading.Lock()
            self._active_conns: set[socket.socket] = set()
            self._active_threads: set[threading.Thread] = set()
            self._thread = threading.Thread(target=self._serve_loop, daemon=True)
            self._thread.start()
        except BaseException:
            if self._sock is not None:
                with suppress(OSError):
                    self._sock.close()
                self._sock = None
            self._cleanup_pinned_socket()
            self._store.close()
            raise

    def _bind_pinned_socket(self, af_unix: int, socket_path: Path) -> socket.socket:
        assert_fd = self._dir_fd
        try:
            os.lstat(self._socket_name, dir_fd=assert_fd)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("Git object proxy socket path already exists")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        try:
            _bind_unix_socket(sock, socket_path, dir_fd=assert_fd)
            bound_stat = os.lstat(self._socket_name, dir_fd=assert_fd)
            if not stat.S_ISSOCK(bound_stat.st_mode) or bound_stat.st_uid != os.geteuid():
                raise ValueError("Git object proxy socket identity mismatch")
            self._bound_stat = bound_stat
            chmod_target = f"/proc/self/fd/{assert_fd}/{self._socket_name}" if assert_fd is not None and sys.platform == "linux" else socket_path
            os.chmod(chmod_target, 0o600)
            sock.listen(_PROXY_MAX_HANDLERS)
            sock.setblocking(False)
            return sock
        except BaseException:
            sock.close()
            raise

    def _cleanup_pinned_socket(self) -> None:
        dir_fd = self._dir_fd
        self._dir_fd = None
        bound = self._bound_stat
        self._bound_stat = None
        if dir_fd is None:
            return
        try:
            if bound is not None:
                with suppress(OSError):
                    if os.path.samestat(os.lstat(self._socket_name, dir_fd=dir_fd), bound):
                        os.unlink(self._socket_name, dir_fd=dir_fd)
        finally:
            with suppress(OSError):
                os.close(dir_fd)

    def _serve_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_READ)
            while not self._stop.is_set():
                try:
                    events = selector.select(timeout=0.05)
                except (OSError, ValueError):
                    break
                if not events:
                    continue
                try:
                    conn, _ = sock.accept()
                except OSError:
                    if self._stop.is_set():
                        break
                    continue
                if self._stop.is_set() or not self._handler_sem.acquire(blocking=False):
                    with suppress(OSError):
                        conn.close()
                    continue
                thread = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
                with self._clients_lock:
                    if self._stop.is_set():
                        self._handler_sem.release()
                        with suppress(OSError):
                            conn.close()
                        break
                    self._active_conns.add(conn)
                    self._active_threads.add(thread)
                try:
                    thread.start()
                except BaseException:
                    with self._clients_lock:
                        self._active_conns.discard(conn)
                        self._active_threads.discard(thread)
                    with suppress(OSError):
                        conn.close()
                    self._handler_sem.release()
                    continue

    def _sign_reply(self, nonce: str, payload: dict[str, Any]) -> bytes:
        signed = {**payload, "nonce": nonce}
        signed["mac"] = _proxy_hmac(self._key, "resp", signed)
        return (json.dumps(signed, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")

    def _inventory_page(self, req: dict[str, Any]) -> dict[str, Any]:
        if (
            req.get("commit") != self._commit
            or req.get("tree_sha") != self._tree_sha
            or req.get("overlay_sha256") != self._overlay_sha256
        ):
            return {"ok": False, "error": "descriptor mismatch"}
        offset = req.get("offset", 0)
        if type(offset) is not int or not 0 <= offset <= len(self._sorted_items):
            return {"ok": False, "error": "invalid offset"}
        page: list[list[Any]] = []
        wire_budget = _PROXY_FRAME_LIMIT - 2048
        used_bytes = 512
        idx = offset
        while idx < len(self._sorted_items) and len(page) < _PROXY_INVENTORY_PAGE_ENTRIES:
            rel, oid, size = self._sorted_items[idx]
            row = [rel, oid, size]
            row_bytes = len(json.dumps(row, separators=(",", ":"), ensure_ascii=True).encode("ascii")) + 1
            if page and used_bytes + row_bytes > wire_budget:
                break
            page.append(row)
            used_bytes += row_bytes
            idx += 1
        return {
            "ok": True,
            "materialization_sha256": self._materialization_sha256,
            "commit": self._commit,
            "tree_sha": self._tree_sha,
            "offset": offset,
            "objects": page,
            "next_offset": idx if idx < len(self._sorted_items) else None,
        }

    def _send_signed_timeout_reply(self, conn: socket.socket, nonce: str, reply_state: dict[str, bool]) -> None:
        # Reserve a short bounded send timeout even after request deadline expiry so the client
        # receives a mutually authenticated timeout reply rather than an unsigned proxy error.
        conn.settimeout(0.5)
        reply_state["sent"] = True
        conn.sendall(
            self._sign_reply(nonce, {"ok": False, "error": "Git object proxy timed out", "timed_out": True}),
        )

    def _handle_read_blob_request(
        self, conn: socket.socket, req: dict[str, Any], deadline: float, reply_state: dict[str, bool],
    ) -> None:
        nonce = str(req["nonce"])
        oid, size = req.get("oid"), req.get("size")
        if self._stop.is_set() or not isinstance(oid, str) or type(size) is not int or (oid, size) not in self._allowed:
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(self._sign_reply(nonce, {"ok": False, "error": "ungranted blob"}))
            return
        read_deadline = deadline
        req_timeout = req.get("timeout_s")
        if isinstance(req_timeout, int | float) and not isinstance(req_timeout, bool) and req_timeout > 0:
            read_deadline = min(deadline, time.monotonic() + min(float(req_timeout), _PROXY_REQUEST_TIMEOUT))
        try:
            data = self._store.read_blob_bytes(oid, size, deadline=read_deadline)
        except (TimeoutError, ValueError) as error:
            if isinstance(error, TimeoutError) or "timed out" in str(error).lower():
                self._send_signed_timeout_reply(conn, nonce, reply_state)
                return
            raise
        if read_deadline <= time.monotonic():
            self._send_signed_timeout_reply(conn, nonce, reply_state)
            return
        header = self._sign_reply(nonce, {"ok": True, "oid": oid, "size": len(data)})
        _set_remaining_socket_timeout(conn, read_deadline)
        reply_state["sent"] = True
        conn.sendall(header)
        _set_remaining_socket_timeout(conn, read_deadline)
        conn.sendall(data)

    def _dispatch_request(
        self, conn: socket.socket, req: Any, deadline: float, reply_state: dict[str, bool],
    ) -> None:
        nonce = req.get("nonce") if isinstance(req, dict) else None
        if (
            not isinstance(req, dict)
            or not isinstance(nonce, str)
            or len(nonce) != 32
            or not nonce.isascii()
            or req.get("materialization_sha256") != self._materialization_sha256
            or not _verify_proxy_mac(self._key, "req", req)
        ):
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(b'{"ok":false,"error":"unauthorized"}\n')
            return
        op = req.get("op")
        if op == "inventory":
            reply = self._inventory_page(req)
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(self._sign_reply(nonce, reply))
        elif op == "read_blob":
            self._handle_read_blob_request(conn, req, deadline, reply_state)
        else:
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(self._sign_reply(nonce, {"ok": False, "error": "unsupported op"}))

    def _handle_client(self, conn: socket.socket) -> None:
        buf = bytearray()
        deadline = time.monotonic() + _PROXY_REQUEST_TIMEOUT
        reply_state = {"sent": False}
        try:
            _verify_peer_uid(conn)
            raw_line = _sock_read_line(conn, buf, deadline=deadline)
            req = json.loads(raw_line.decode("utf-8"))
            self._dispatch_request(conn, req, deadline, reply_state)
        except (OSError, ValueError, json.JSONDecodeError, RecursionError):
            if not reply_state["sent"]:
                with suppress(OSError):
                    conn.settimeout(0.5)
                    conn.sendall(b'{"ok":false,"error":"proxy error"}\n')
        finally:
            with self._clients_lock:
                self._active_conns.discard(conn)
                self._active_threads.discard(threading.current_thread())
            with suppress(OSError):
                conn.close()
            self._handler_sem.release()

    def close(self) -> None:
        close_deadline = time.monotonic() + _PROXY_CLOSE_TIMEOUT
        self._stop.set()
        sock = self._sock
        self._sock = None
        self._store.abort()
        with self._clients_lock:
            conns = list(self._active_conns)
            threads = list(self._active_threads)
        for conn in conns:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
        if self._thread.is_alive():
            self._thread.join(timeout=max(0.0, close_deadline - time.monotonic()))
        if sock is not None and not self._thread.is_alive():
            with suppress(OSError):
                sock.close()
        with self._clients_lock:
            threads = list(dict.fromkeys([*threads, *self._active_threads]))
            extra_conns = [c for c in self._active_conns if c not in conns]
        for conn in extra_conns:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=max(0.0, close_deadline - time.monotonic()))
        try:
            self._store.close(timeout=max(0.0, close_deadline - time.monotonic()))
        finally:
            self._cleanup_pinned_socket()


class _RemoteGitObjectStore(_BlobLRUMixin):
    """Confined Landlock client using mutual HMAC auth bound to one frozen repo descriptor."""

    def __init__(self, socket_path: Path, *, token: str, materialization_sha256: str):
        if not hasattr(socket, "AF_UNIX"):
            raise ValueError("Remote Git object store requires POSIX AF_UNIX sockets")
        if not token or not token.isascii():
            raise ValueError("Remote Git object store requires an ASCII attempt authorization token")
        self._init_cache()
        self.socket_path = socket_path
        self._key = token.encode("ascii")
        self._materialization_sha256 = materialization_sha256
        self._closed = False

    def _rpc(
        self,
        request: dict[str, Any],
        *,
        expect_payload: bool = False,
        deadline: float | None = None,
    ) -> tuple[dict[str, Any], bytes]:
        if self._closed:
            raise ValueError("Git object store is closed")
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise ValueError("Remote Git object store requires POSIX AF_UNIX sockets")
        nonce = secrets.token_hex(16)
        unsigned = {**request, "materialization_sha256": self._materialization_sha256, "nonce": nonce}
        signed = {**unsigned, "mac": _proxy_hmac(self._key, "req", unsigned)}
        op_deadline = time.monotonic() + _GIT_BLOB_READ_TIMEOUT
        effective_deadline = op_deadline if deadline is None else min(op_deadline, deadline)
        with socket.socket(af_unix, socket.SOCK_STREAM) as conn:
            _set_remaining_socket_timeout(conn, effective_deadline)
            _connect_unix_socket(conn, self.socket_path)
            _verify_peer_uid(conn)
            conn.sendall((json.dumps(signed, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii"))
            buf = bytearray()
            reply = json.loads(
                _sock_read_line(conn, buf, max_bytes=_PROXY_FRAME_LIMIT, deadline=effective_deadline).decode("utf-8")
            )
            if (
                not isinstance(reply, dict)
                or reply.get("nonce") != nonce
                or not _verify_proxy_mac(self._key, "resp", reply)
            ):
                raise ValueError("Git object proxy response failed mutual authentication")
            if reply.get("ok") is not True:
                raise ValueError(f"Git object proxy rejected request: {reply.get('error')}")
            if not expect_payload:
                return reply, b""
            size = reply.get("size")
            if type(size) is not int or not 0 <= size <= _GIT_LRU_SINGLE_MAX:
                raise ValueError("Git object proxy returned invalid payload size")
            return reply, _sock_read_exact(conn, buf, size, deadline=effective_deadline)

    def _validate_inventory_row(
        self,
        row: Any,
        selector_index: _SelectorIndex | None,
        overlay: dict[str, str],
    ) -> tuple[str, str, int]:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError("Git object proxy returned malformed inventory entry")
        rel, oid, size = row
        if (
            not isinstance(rel, str)
            or not isinstance(oid, str)
            or not _GIT_OID_RE.fullmatch(oid)
            or type(size) is not int
            or not 0 <= size <= _GIT_LRU_SINGLE_MAX
        ):
            raise ValueError("Git object proxy returned invalid inventory entry")
        definition_bundles.relative_path(rel, "Repository view")
        if ".git" in rel.lower().split("/") or (selector_index is not None and not selector_index.matches_file(rel)):
            raise ValueError("Git object proxy returned unselected or forbidden repository path")
        if rel in overlay and overlay[rel] != oid:
            raise ValueError("Git object proxy inventory differs from frozen overlay")
        return rel, oid, size

    def index_objects(
        self,
        commit: str,
        paths: list[str] | None,
        overlay: dict[str, str],
        expected_tree: str,
    ) -> dict[str, tuple[str, int]]:
        selector_index = _SelectorIndex.build(paths)
        overlay_sha256 = canonical_sha256(overlay) if overlay else None
        objects: dict[str, tuple[str, int]] = {}
        total_path_bytes = 0
        offset: int | None = 0
        while offset is not None:
            reply, _ = self._rpc({
                "op": "inventory",
                "commit": commit,
                "tree_sha": expected_tree,
                "overlay_sha256": overlay_sha256,
                "offset": offset,
            })
            if (
                reply.get("materialization_sha256") != self._materialization_sha256
                or reply.get("commit") != commit
                or reply.get("tree_sha") != expected_tree
                or reply.get("offset") != offset
            ):
                raise ValueError("Git object proxy inventory differs from pinned repository view")
            rows = reply.get("objects")
            if not isinstance(rows, list):
                raise ValueError("Git object proxy returned malformed inventory page")
            for row in rows:
                rel, oid, size = self._validate_inventory_row(row, selector_index, overlay)
                total_path_bytes += len(rel.encode("utf-8"))
                if rel in objects or len(objects) >= _GIT_MAX_FILES or total_path_bytes > _GIT_MAX_PATH_BYTES:
                    raise ValueError("Repository view exceeds its bounded inventory")
                objects[rel] = (oid, size)
            next_offset = reply.get("next_offset")
            if next_offset is not None and (
                type(next_offset) is not int or not rows or next_offset != offset + len(rows)
            ):
                raise ValueError("Git object proxy returned invalid inventory cursor")
            offset = next_offset
        if not set(overlay).issubset(objects):
            raise ValueError("Git object proxy inventory is missing frozen overlay entries")
        _reject_path_collisions(objects)
        return objects

    def _fetch_verified_blob(self, oid: str, expected_size: int, *, deadline: float | None = None) -> bytes:
        req: dict[str, Any] = {"op": "read_blob", "oid": oid, "size": expected_size}
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Git object proxy request timed out")
            req["timeout_s"] = max(0.001, round(min(remaining, _PROXY_REQUEST_TIMEOUT), 3))
        reply, data = self._rpc(req, expect_payload=True, deadline=deadline)
        if reply.get("oid") != oid or len(data) != expected_size:
            raise ValueError("Git blob differs from its pinned inventory")
        _verify_git_object_oid("blob", oid, data)
        return data

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cache.clear()
            self._cache_bytes = 0


class _GitBlobResource:
    """Lazy zero-copy repository file backed by a pinned Git blob OID."""

    def __init__(self, store: _GitObjectStore | _RemoteGitObjectStore, oid: str, size: int):
        self.store = store
        self.oid = oid
        self.size = size
        self._sha256: str | None = None

    def is_cached(self) -> bool:
        return self.store.is_cached(self.oid)

    @property
    def sha256(self) -> str:
        if self._sha256 is None:
            _, digest = self.store.read_blob_digest(self.oid, self.size)
            self._sha256 = digest
        return self._sha256

    @property
    def line_index(self) -> _LineIndex:
        return self.store.read_blob_line_index(self.oid, self.size)

    def line_index_for_bytes(self, data: bytes) -> _LineIndex:
        return self.store.line_index_from_bytes(self.oid, data)

    @property
    def line_offsets(self) -> array:
        return self.line_index.line_offsets

    def read_with_budget(self, budget: _ColdBlobBudget) -> tuple[str, bytes | None]:
        return self.store.read_blob_with_budget(self.oid, self.size, budget)

    def read(self, start: int, end: int) -> bytes:
        data = self.store.read_blob_bytes(self.oid, self.size)
        return data[start:end]

    def read_cached(self, start: int, end: int, cache: dict[int, bytes]) -> bytes:
        del cache
        return self.read(start, end)

