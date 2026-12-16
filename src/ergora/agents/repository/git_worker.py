"""Own a persistent cat-file process and its deadline-bound binary channel."""

import os
import selectors
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from ergora.evidence import git_commands
from ergora.runtime.process import subreaper
from ergora.runtime.process.windows_job import Job, SyncIoCanceller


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
            confirmed = subreaper.stop_linux_subreaper_process(self.proc, cw, cleanup_r=cr, timeout=timeout)
            subreaper.pop_linux_subreaper_returncode(self.proc)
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
                subreaper.signal_linux_subreaper_stop(self.proc, cw)
                return
            git_commands.kill_unreaped(self.proc, self._job)
        finally:
            self._lock.release()

    def kill_tree(self) -> None:
        with self._lock:
            if self._reaped:
                return
            if self._uses_subreaper:
                self._stop_subreaper_locked()
                return
            git_commands.kill_unreaped(self.proc, self._job)

    def _close_subreaper(self, *, force: bool, timeout: float | None = None) -> None:
        if not force:
            git_commands.close_streams(self.proc.stdin)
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
        git_commands.close_streams(self.proc.stdin, self.proc.stdout, self.proc.stderr)
        if cleanup_error is not None:
            raise cleanup_error

    def _graceful_wait_direct(self) -> bool:
        git_commands.close_streams(self.proc.stdin)
        if os.name == "posix" and hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            return git_commands.wait_unreaped(self.proc, time.monotonic() + 0.5) == "reaped"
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
                    git_commands.kill_unreaped(self.proc, self._job)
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
        git_commands.close_streams(self.proc.stdin, self.proc.stdout, self.proc.stderr)
        if job_close_error is not None:
            raise ValueError(f"Managed Git worker Job cleanup failed: {job_close_error}") from job_close_error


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
