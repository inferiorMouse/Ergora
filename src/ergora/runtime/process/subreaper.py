"""Bind the Linux wrapper to a pidfd and reconcile startup, STOP and exit status."""

import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from ergora._paths import IMPORT_ROOT
from ergora.runtime.process import process_identity

_SUBREAPER_STATE: WeakKeyDictionary[Any, dict[str, Any]] = WeakKeyDictionary()


def pop_linux_subreaper_returncode(process: Any) -> int | None:
    """Return and clear the wrapper-reported exit status carried in the final subreaper cleanup receipt."""
    try:
        state = _SUBREAPER_STATE.get(process)
    except TypeError:
        return None
    if state is None:
        return None
    rc = state.pop("reported_rc", None)
    return rc if type(rc) is int else None


_SUBREAPER_SHUTDOWN_SECONDS = 8.0


_WRAPPER_ENV_KEYS = (
    "PATH", "VIRTUAL_ENV", "HOME",
    "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "PYTHONUTF8", "PYTHONIOENCODING",
)
_SUBREAPER_BOOTSTRAP_CODE = (
    "import sys; "
    "sys.path.insert(0, sys.argv[1]); "
    "from ergora.runtime.process.subreaper_child import _run_linux_subreaper_main; "
    "raise SystemExit(_run_linux_subreaper_main(*map(int, sys.argv[2:7])))"
)


def _subreaper_wrapper_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key in _WRAPPER_ENV_KEYS}


def _read_startup_pipe(
    startup_r: int,
    deadline: float | None,
    *,
    should_stop: Callable[[], bool] | None = None,
    on_stop: Callable[[], None] | None = None,
    buf: bytearray | None = None,
) -> tuple[bytes, bool, bool]:
    """Read one newline-delimited startup handshake frame while polling cancellation and deadline."""
    buffer = bytearray() if buf is None else buf
    with selectors.DefaultSelector() as selector:
        selector.register(startup_r, selectors.EVENT_READ)
        while True:
            if (nl := buffer.find(b"\n")) >= 0:
                frame = bytes(buffer[:nl])
                del buffer[:nl + 1]
                return frame, False, False
            if should_stop is not None and should_stop():
                if on_stop is not None:
                    on_stop()
                return b"", False, True
            poll_timeout = 0.02
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if on_stop is not None:
                        on_stop()
                    return b"", True, False
                poll_timeout = min(poll_timeout, remaining)
            try:
                events = selector.select(timeout=poll_timeout)
            except InterruptedError:
                continue
            if not events:
                continue
            data = os.read(startup_r, 4096)
            if not data:
                frame = bytes(buffer)
                buffer.clear()
                return frame, False, False
            buffer.extend(data)


def _parse_startup_frame(raw: bytes) -> dict[str, Any]:
    if not raw:
        raise OSError("Linux subreaper helper exited before confirming payload startup")
    try:
        detail = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as parse_err:
        raise OSError(raw.decode("utf-8", errors="replace")) from parse_err
    if not isinstance(detail, dict):
        raise OSError("Linux subreaper helper returned malformed handshake frame")
    return detail


def _is_direct_child_of_self(pid: int) -> bool:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[0] != "Z" and int(fields[1]) == os.getpid()
    except (OSError, IndexError, ValueError):
        return False


def _verify_pidfd_holds_fd(pid: int, fd: int) -> bool:
    """Prove `pid` is still the live wrapper holding the unique pipe `fd` (zero PID-reuse race)."""
    try:
        return os.path.samestat(os.fstat(fd), os.stat(f"/proc/{pid}/fd/{fd}")) and _is_direct_child_of_self(pid)
    except OSError:
        return False


def _reconcile_wrapper_stamp(
    process: subprocess.Popen[Any],
    pidfd: int | None,
    state: dict[str, Any],
    phase1: dict[str, Any],
) -> dict[str, Any] | None:
    w_stamp = phase1.get("wrapper_stamp")
    if not isinstance(w_stamp, dict) or w_stamp.get("pid") != process.pid:
        if pidfd is not None:
            state["pidfd_verified"] = False
        return None
    matched = False
    with suppress(OSError, IndexError, ValueError):
        matched = process_identity.identity(process.pid) == w_stamp
    if pidfd is not None:
        state["pidfd_verified"] = matched
    return w_stamp if matched else None


def spawn_linux_subreaper_process(
    argv: list[str], cwd: Path, env: dict | None,
    *, stdin_handle: Any, stdout_handle: Any, stderr_handle: Any,
    lock_fd: int | None, deadline: float | None,
    should_stop: Callable[[], bool] | None = None,
    on_wrapper_ready: Callable[[int, dict[str, Any] | None], None] | None = None,
    on_abort_cleanup: Callable[[int, bool, int | None], None] | None = None,
    exit_record_path: str | None = None,
    text: bool = True,
    detach_stderr: bool = False,
) -> tuple[subprocess.Popen[Any], int | None, int, str, int | None, dict | None, dict | None]:
    """Launch a per-attempt Linux subreaper wrapper and gate payload Popen behind an explicit parent go-ahead."""
    package_root = str(IMPORT_ROOT)
    resolved_cwd = os.path.abspath(os.fspath(cwd))
    child_env = {str(k): os.fspath(v) for k, v in (os.environ if env is None else env).items()}
    resolved_exit_record = os.path.abspath(os.fspath(exit_record_path)) if exit_record_path is not None else None
    payload = json.dumps({
        "argv": [os.fspath(item) for item in argv],
        "cwd": resolved_cwd,
        "env": child_env,
        "lock_fd": lock_fd,
        "deadline_monotonic": deadline,
        "detach_stderr": detach_stderr,
        "exit_record_path": resolved_exit_record,
    }).encode("utf-8")
    control_r = control_w = startup_r = startup_w = cleanup_r = cleanup_w = -1
    with tempfile.TemporaryFile() as req_file:
        try:
            req_file.write(payload)
            req_file.flush()
            req_file.seek(0)
            req_fd = req_file.fileno()
            control_r, control_w = os.pipe()
            startup_r, startup_w = os.pipe()
            cleanup_r, cleanup_w = os.pipe()
            pass_fds: list[int] = [req_fd, control_r, startup_w, cleanup_w]
            if lock_fd is not None:
                pass_fds.append(lock_fd)
            wrapper_argv = [
                sys.executable, "-I", "-B", "-c", _SUBREAPER_BOOTSTRAP_CODE,
                package_root, str(os.getpid()), str(req_fd), str(control_r), str(startup_w), str(cleanup_w),
            ]
            popen_kwargs: dict[str, Any] = {
                "cwd": package_root,
                "env": _subreaper_wrapper_env(),
                "stdin": stdin_handle,
                "stdout": stdout_handle,
                "stderr": stderr_handle,
                "text": text,
                "start_new_session": True,
                "pass_fds": tuple(pass_fds),
            }
            if text:
                popen_kwargs["encoding"] = "utf-8"
            process = subprocess.Popen(wrapper_argv, **popen_kwargs)
        except BaseException:
            for fd in (control_r, control_w, startup_r, startup_w, cleanup_r, cleanup_w):
                if fd >= 0:
                    with suppress(OSError):
                        os.close(fd)
            raise
    pidfd: int | None = None
    pidfd_verified = False
    with suppress(OSError):
        pidfd = process_identity.open_pidfd(process.pid)
        if pidfd is not None and _verify_pidfd_holds_fd(process.pid, control_r):
            pidfd_verified = True
    state: dict[str, Any] = {"pidfd": pidfd, "pidfd_verified": pidfd_verified, "reported_rc": None}
    with suppress(TypeError):
        _SUBREAPER_STATE[process] = state
    control_w_box: list[int | None] = [control_w]

    def _close_control_w() -> None:
        fd = control_w_box[0]
        if fd is not None:
            control_w_box[0] = None
            with suppress(OSError):
                os.close(fd)

    try:
        for fd in (control_r, startup_w, cleanup_w):
            with suppress(OSError):
                os.close(fd)
        startup_buf = bytearray()
        try:
            phase1_bytes, timed_out, cancelled = _read_startup_pipe(
                startup_r, deadline, should_stop=should_stop, on_stop=_close_control_w, buf=startup_buf,
            )
            if cancelled:
                return process, control_w_box[0], cleanup_r, "cancelled", None, None, None
            if timed_out:
                return process, control_w_box[0], cleanup_r, "timed_out", None, None, None
            phase1 = _parse_startup_frame(phase1_bytes)
            if phase1.get("ready") is True:
                verified_stamp = _reconcile_wrapper_stamp(process, pidfd, state, phase1)
                # Final parent launch cutoff before persisting leader or sending 'G'.
                if should_stop is not None and should_stop():
                    _close_control_w()
                    return process, control_w_box[0], cleanup_r, "cancelled", None, None, None
                if deadline is not None and time.monotonic() >= deadline:
                    _close_control_w()
                    return process, control_w_box[0], cleanup_r, "timed_out", None, None, None
                if on_wrapper_ready is not None:
                    on_wrapper_ready(process.pid, verified_stamp)
                # Re-check cancellation and deadline after callback persistence immediately before 'G'.
                if should_stop is not None and should_stop():
                    _close_control_w()
                    return process, control_w_box[0], cleanup_r, "cancelled", None, None, None
                if deadline is not None and time.monotonic() >= deadline:
                    _close_control_w()
                    return process, control_w_box[0], cleanup_r, "timed_out", None, None, None
                go_fd = control_w_box[0]
                if go_fd is None:
                    return process, control_w_box[0], cleanup_r, "cancelled", None, None, None
                try:
                    os.write(go_fd, b"G")
                except BrokenPipeError:
                    ack_bytes, timed_out, cancelled = _read_startup_pipe(
                        startup_r, deadline, should_stop=should_stop, on_stop=_close_control_w, buf=startup_buf,
                    )
                    if cancelled:
                        return process, control_w_box[0], cleanup_r, "cancelled", None, None, None
                    if timed_out:
                        return process, control_w_box[0], cleanup_r, "timed_out", None, None, None
                    if not ack_bytes:
                        return process, control_w_box[0], cleanup_r, "aborted_unconfirmed", None, None, None
                    detail = _parse_startup_frame(ack_bytes)
                else:
                    ack_bytes, timed_out, cancelled = _read_startup_pipe(
                        startup_r, deadline, should_stop=should_stop, on_stop=_close_control_w, buf=startup_buf,
                    )
                    if cancelled:
                        return process, control_w_box[0], cleanup_r, "cancelled", None, None, None
                    if timed_out:
                        return process, control_w_box[0], cleanup_r, "timed_out", None, None, None
                    if not ack_bytes:
                        # Wrapper died after launch go-ahead before delivering payload PID ack; preserve unconfirmed cleanup.
                        return process, control_w_box[0], cleanup_r, "aborted_unconfirmed", None, None, None
                    detail = _parse_startup_frame(ack_bytes)
            else:
                detail = phase1
        finally:
            with suppress(OSError):
                os.close(startup_r)
        if detail.get("cancelled") is True:
            outcome = "timed_out" if detail.get("expired") is True else "cancelled"
            return process, control_w_box[0], cleanup_r, outcome, None, None, None
        if detail.get("ok") is not True:
            raise OSError(
                detail.get("errno"),
                detail.get("strerror") or "Child startup failed",
                detail.get("filename"),
            )
        payload_pid = detail.get("payload_pid")
        payload_stamp = detail.get("payload_stamp")
        payload_start = detail.get("payload_start")
        if type(payload_pid) is not int or payload_pid < 1:
            raise OSError("Linux subreaper helper returned invalid payload PID")
        return (
            process,
            control_w_box[0],
            cleanup_r,
            "ok",
            payload_pid,
            payload_stamp if isinstance(payload_stamp, dict) else None,
            payload_start if isinstance(payload_start, dict) else None,
        )
    except BaseException:
        cw = control_w_box[0]
        control_w_box[0] = None
        confirmed = stop_linux_subreaper_process(process, cw, cleanup_r=cleanup_r)
        reported_rc = pop_linux_subreaper_returncode(process)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=1.0)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
        if on_abort_cleanup is not None:
            on_abort_cleanup(process.pid, confirmed, reported_rc if reported_rc is not None else process.returncode)
        raise


def _read_cleanup_receipt(cleanup_r: int | None, *, deadline: float | None = None) -> tuple[bool, int | None]:
    if cleanup_r is None:
        return False, None
    buf = bytearray()
    effective_deadline = time.monotonic() + 0.2 if deadline is None else deadline
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(cleanup_r, selectors.EVENT_READ)
            while len(buf) < 256:
                remaining = max(0.0, effective_deadline - time.monotonic())
                if not selector.select(timeout=remaining):
                    break
                chunk = os.read(cleanup_r, 256 - len(buf))
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in buf:
                    break
                if time.monotonic() >= effective_deadline:
                    break
    except OSError:
        return False, None
    raw = bytes(buf).strip()
    if raw == b"1":
        return True, None
    if not raw:
        return False, None
    try:
        parsed = json.loads(raw.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, None
    if not isinstance(parsed, dict) or parsed.get("confirmed") is not True:
        return False, None
    rc = parsed.get("returncode")
    return True, (rc if type(rc) is int else None)


def _wait_wrapper_exit(process: subprocess.Popen[Any], pidfd: int | None, timeout: float) -> bool:
    if pidfd is not None:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(pidfd, selectors.EVENT_READ)
                ready = bool(selector.select(timeout=max(0.0, timeout)))
            if ready:
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.wait(timeout=0.05)
                return True
            return process.poll() is not None
        except OSError:
            pass
    try:
        process.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def _signal_wrapper_safe(process: subprocess.Popen[Any], pidfd: int | None, pidfd_verified: bool, sig: int) -> None:
    del process
    if pidfd is not None and pidfd_verified:
        with suppress(OSError):
            process_identity.send_signal_pidfd(pidfd, sig)


def signal_linux_subreaper_stop(process: subprocess.Popen[Any], control_w: int | None) -> None:
    """Non-blocking stop kick for a long-lived Linux subreaper wrapper (closes control pipe and signals via pidfd)."""
    if control_w is not None:
        with suppress(OSError):
            os.close(control_w)
    state: dict[str, Any] | None = None
    with suppress(TypeError):
        state = _SUBREAPER_STATE.get(process)
    if state is not None:
        _signal_wrapper_safe(process, state.get("pidfd"), bool(state.get("pidfd_verified")), int(signal.SIGTERM))


def stop_linux_subreaper_process(
    process: subprocess.Popen[Any],
    control_w: int | None,
    *,
    cleanup_r: int | None = None,
    payload_pid: int | None = None,
    payload_stamp: dict | None = None,
    timeout: float | None = None,
) -> bool:
    """Signal the Linux subreaper wrapper via its generation-bound pidfd so it can run its fixed-point reap loop.

    Returns True when the wrapper explicitly confirmed empty-subtree cleanup. When the wrapper was
    terminated abnormally (e.g. external SIGKILL) or escalation hits SIGKILL, never signals any
    unowned numeric PID/PGID and returns False so callers fail closed as unconfirmed.
    """
    state: dict[str, Any] | None = None
    with suppress(TypeError):
        state = _SUBREAPER_STATE.get(process)
    pidfd = state.pop("pidfd", None) if state is not None else None
    pidfd_verified = bool(state.get("pidfd_verified")) if state is not None else False
    control_fd = control_w
    cleanup_fd = cleanup_r
    stop_deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    try:
        if control_fd is not None:
            fd, control_fd = control_fd, None
            with suppress(OSError):
                os.close(fd)
        exited = _wait_wrapper_exit(process, pidfd if pidfd_verified else None, 0.0) if process.poll() is None else True
        if not exited:
            grace_wait = 1.0 if stop_deadline is None else min(1.0, max(0.0, stop_deadline - time.monotonic()))
            if grace_wait > 0:
                exited = _wait_wrapper_exit(process, pidfd if pidfd_verified else None, grace_wait)
        if not exited:
            _signal_wrapper_safe(process, pidfd, pidfd_verified, int(signal.SIGTERM))
            term_wait = (
                _SUBREAPER_SHUTDOWN_SECONDS
                if stop_deadline is None
                else max(0.0, stop_deadline - time.monotonic())
            )
            if term_wait > 0:
                exited = _wait_wrapper_exit(process, pidfd if pidfd_verified else None, term_wait)
        confirmed, reported_rc = _read_cleanup_receipt(cleanup_fd, deadline=stop_deadline)
        if state is not None and reported_rc is not None:
            state["reported_rc"] = reported_rc
        if confirmed and not exited:
            exited = _wait_wrapper_exit(process, pidfd if pidfd_verified else None, 0.0)
        if exited and confirmed:
            return True
        if not exited:
            _signal_wrapper_safe(process, pidfd, pidfd_verified, int(signal.SIGKILL))
        # Never signal an unowned numeric payload_pid/PGID after wrapper death (TOCTOU PID-reuse race);
        # the payload leader is bound to wrapper death via kernel PR_SET_PDEATHSIG(SIGKILL) before execve,
        # and returning False fails closed as subtree_cleanup="unconfirmed".
        del payload_pid, payload_stamp
        return False
    finally:
        if control_fd is not None:
            with suppress(OSError):
                os.close(control_fd)
        if pidfd is not None:
            with suppress(OSError):
                os.close(pidfd)
        if cleanup_fd is not None:
            with suppress(OSError):
                os.close(cleanup_fd)
