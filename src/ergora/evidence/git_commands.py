"""Collect one-shot Git object commands with proven descendant cleanup."""

import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from ergora.runtime.process import subreaper
from ergora.runtime.process.windows_job import Job, SyncIoCanceller, spawn_in_process_job
from ergora.storage.git import GitLimits, drain_bounded


def close_streams(*streams: Any) -> None:
    for stream in streams:
        if stream is not None:
            with suppress(OSError):
                stream.close()


def kill_unreaped(proc: subprocess.Popen[bytes] | None, job: Job | None = None) -> None:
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


def _collect_errors(process: subprocess.Popen[bytes], chunks: list[bytes], limit: int) -> None:
    if process.stderr is not None:
        with suppress(OSError, ValueError):
            data, _ = drain_bounded(process.stderr, limit, process, kill_on_limit=False)
            chunks.append(data)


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
                raise ValueError("Git output exceeds its bounded limit")
            chunks.append(piece)


def _read_bounded_stdout_blocking(
    proc: subprocess.Popen[bytes], stdout: Any, limit: int, deadline: float, job: Job | None = None,
) -> bytes:
    timed_out = threading.Event()
    done = threading.Event()
    canceller = SyncIoCanceller()

    def _on_timeout() -> None:
        timed_out.set()
        kill_unreaped(proc, job)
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
                kill_unreaped(proc, job)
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
                kill_unreaped(proc, job)
                raise ValueError("Git output exceeds its bounded limit")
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


def wait_unreaped(proc: subprocess.Popen[bytes], deadline: float) -> str:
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
        wait_state = wait_unreaped(proc, deadline)
        if wait_state == "timeout":
            raise ValueError("Git material read timed out")
        if wait_state == "reaped":
            raise ValueError("Git subprocess exit status unavailable (reaped externally or SIGCHLD ignored)")
        err_thread.join(timeout=min(0.2, max(0.05, deadline - time.monotonic())))
        kill_unreaped(proc, job)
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


class _CommandPipes:
    """Own only the threads that started and close pipes after their readers exit."""

    def __init__(self, proc: subprocess.Popen[bytes], input_data: bytes | None, stderr_limit: int):
        self.process = proc
        self.errors: list[bytes] = []
        self.reader = threading.Thread(target=_collect_errors, args=(proc, self.errors, stderr_limit), daemon=True)
        self.writer = (threading.Thread(target=_feed_bounded_stdin, args=(proc.stdin, input_data), daemon=True)
                       if input_data is not None else None)

    def start(self) -> None:
        self.reader.start()
        if self.writer is not None:
            self.writer.start()

    def close(self) -> bool:
        close_streams(self.process.stdout)
        closed = True
        for thread, stream in ((self.writer, self.process.stdin), (self.reader, self.process.stderr)):
            if thread is not None and thread.ident is not None:
                thread.join(timeout=2)
                if thread.is_alive():
                    closed = False
                    continue
            close_streams(stream)
        return closed


def _linux_command(command: list[str], env: dict[str, str], limits: GitLimits,
                   input_data: bytes | None, cwd: Path | None) -> tuple[int, bytes, bytes]:
    deadline = time.monotonic() + limits.timeout
    proc, control_w, cleanup_r, startup_outcome, _, _, _ = subreaper.spawn_linux_subreaper_process(
        command,
        cwd or Path.cwd(),
        env,
        stdin_handle=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
        stdout_handle=subprocess.PIPE,
        stderr_handle=subprocess.PIPE,
        lock_fd=None,
        deadline=deadline,
        text=False,
        detach_stderr=True,
    )
    pipes = _CommandPipes(proc, input_data, limits.stderr)
    try:
        if startup_outcome != "ok":
            raise ValueError("Git material read timed out")
        pipes.start()
        out = _read_bounded_stdout_posix(proc, limits.stdout, deadline)
        _wait_subreaper_cleanup_fd(cleanup_r, deadline)
    finally:
        try:
            confirmed = subreaper.stop_linux_subreaper_process(proc, control_w, cleanup_r=cleanup_r)
            reported_rc = subreaper.pop_linux_subreaper_returncode(proc)
        finally:
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
            closed = pipes.close()
    if not confirmed or reported_rc is None:
        raise ValueError("Git subprocess cleanup or exit status was unconfirmed")
    if not closed:
        raise ValueError("Git subprocess left a surviving descendant holding pipes open")
    return reported_rc, out, b"".join(pipes.errors)


def run(command: list[str], env: dict[str, str], limits: GitLimits, *,
        input_data: bytes | None = None, cwd: Path | None = None) -> tuple[int, bytes, bytes]:
    """Run a bounded read with descendant ownership and an authenticated exit status."""
    if limits.check is not None or limits.strict_stderr:
        raise ValueError("Owned Git reads require a wall deadline and truncatable diagnostics")
    if sys.platform == "linux":
        return _linux_command(command, env, limits, input_data, cwd)
    if os.name == "posix" and hasattr(signal, "SIGCHLD") and signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        raise ValueError("Git subprocess exit status unavailable (reaped externally or SIGCHLD ignored)")
    deadline = time.monotonic() + limits.timeout
    proc, job = spawn_in_process_job(
        lambda flags: subprocess.Popen(
            command,
            env=env,
            cwd=cwd,
            stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
            creationflags=flags,
        )
    )
    pipes = _CommandPipes(proc, input_data, limits.stderr)
    reaped = False
    job_close_error = None
    try:
        pipes.start()
        out = _read_bounded_stdout(proc, limits.stdout, deadline, job=job)
        rc = _wait_git_exit(proc, pipes.reader, deadline, job)
        reaped = True
    finally:
        if not reaped:
            kill_unreaped(proc, job)
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
        if job is not None:
            try:
                job.close()
            except (OSError, TimeoutError) as error:
                job_close_error = error
        closed = pipes.close()
    if job_close_error is not None:
        raise ValueError(f"Git subprocess Job cleanup failed: {job_close_error}") from job_close_error
    if not closed:
        raise ValueError("Git subprocess left a surviving descendant holding pipes open")
    return rc, out, b"".join(pipes.errors)
