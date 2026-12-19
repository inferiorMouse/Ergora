"""Own the Linux payload, reap orphaned descendants and publish cleanup receipts."""

import ctypes
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from ergora.runtime.process import process_identity, process_tree

if os.name != "nt":
    import resource
else:
    resource = None


_SUBREAPER_REAP_TIMEOUT_SECONDS = 5.0


_PR_SET_PDEATHSIG = 1


_NON_TERMINATING_SIGNALS = frozenset({
    getattr(signal, name)
    for name in ("SIGSTOP", "SIGTSTP", "SIGTTIN", "SIGTTOU", "SIGCONT")
    if hasattr(signal, name)
})


def set_parent_death_signal(signum: int) -> None:
    """Deliver ``signum`` to the current Linux helper if its direct parent exits or is SIGKILLed."""
    if sys.platform != "linux":
        return
    libc = ctypes.CDLL(None, use_errno=True)
    prctl = libc.prctl
    prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    prctl.restype = ctypes.c_int
    if prctl(_PR_SET_PDEATHSIG, signum, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Cannot bind parent-death notification for child process")


def _reap_ready_children(leader_pid: int) -> tuple[bool, int | None, bool]:
    """Reap all already-exited direct/adopted children.

    Returns ``(leader_reaped, leader_exit_code, echild)``.
    """
    leader_reaped = False
    leader_code: int | None = None
    while True:
        try:
            actual, raw_status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return leader_reaped, leader_code, True
        if actual == 0:
            return leader_reaped, leader_code, False
        if actual == leader_pid:
            leader_reaped = True
            leader_code = os.waitstatus_to_exitcode(raw_status)


def _signal_pids(pids: list[int], signum: int) -> None:
    for pid in pids:
        try:
            os.killpg(pid, signum)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            with suppress(FileNotFoundError, ProcessLookupError, PermissionError):
                os.kill(pid, signum)


def _reap_subreaper_tree(
    leader_pid: int,
    *,
    leader_reaped: bool,
    graceful: bool,
) -> tuple[bool, int | None, bool]:
    """Kill and reap the leader (while unreaped, avoiding PID reuse) plus all adopted descendants until ECHILD.

    Returns ``(leader_reaped, leader_exit_code, cleanup_confirmed)``.
    """
    leader_code: int | None = None
    if not leader_reaped:
        # Leader is unreaped (even if already a zombie), so leader_pid/pgid cannot be recycled by the kernel.
        termed: set[int] = {leader_pid}
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(leader_pid, signal.SIGTERM)
        initial = [pid for pid in process_identity._direct_children() if pid not in termed]
        if initial:
            _signal_pids(initial, int(signal.SIGTERM))
            termed.update(initial)
        grace_deadline = time.monotonic() + process_tree._GRACEFUL_DESCENDANT_SHUTDOWN_SECONDS
        while time.monotonic() < grace_deadline:
            reaped_now, code_now, echild = _reap_ready_children(leader_pid)
            if reaped_now:
                leader_reaped, leader_code = True, code_now
            live = process_identity._direct_children()
            if echild and not live:
                return leader_reaped, leader_code, True
            newly_adopted = [pid for pid in live if pid not in termed]
            if newly_adopted:
                _signal_pids(newly_adopted, int(signal.SIGTERM))
                termed.update(newly_adopted)
            process_tree._sleep_bounded(min(process_tree._GRACEFUL_DESCENDANT_POLL_SECONDS, max(0.0, grace_deadline - time.monotonic())))
        if not leader_reaped:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(leader_pid, signal.SIGKILL)
            with suppress(ProcessLookupError, PermissionError):
                os.kill(leader_pid, signal.SIGKILL)
    elif graceful:
        # Leader is already reaped: never signal its old pgid (PID may be recycled); signal live adopted children only.
        initial = process_identity._direct_children()
        if initial:
            termed = set(initial)
            _signal_pids(initial, int(signal.SIGTERM))
            grace_deadline = time.monotonic() + process_tree._GRACEFUL_DESCENDANT_SHUTDOWN_SECONDS
            while time.monotonic() < grace_deadline:
                _, _, echild = _reap_ready_children(leader_pid)
                live = process_identity._direct_children()
                if echild and not live:
                    return leader_reaped, leader_code, True
                newly_adopted = [pid for pid in live if pid not in termed]
                if newly_adopted:
                    _signal_pids(newly_adopted, int(signal.SIGTERM))
                    termed.update(newly_adopted)
                process_tree._sleep_bounded(min(process_tree._GRACEFUL_DESCENDANT_POLL_SECONDS, max(0.0, grace_deadline - time.monotonic())))

    reap_deadline = time.monotonic() + _SUBREAPER_REAP_TIMEOUT_SECONDS
    while True:
        reaped_now, code_now, echild = _reap_ready_children(leader_pid)
        if reaped_now:
            leader_reaped, leader_code = True, code_now
        pids = process_identity._direct_children()
        if echild and not pids:
            return leader_reaped, leader_code, True
        if time.monotonic() >= reap_deadline:
            return leader_reaped, leader_code, False
        if pids:
            _signal_pids(pids, int(signal.SIGKILL))
        elif not leader_reaped:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(leader_pid, signal.SIGKILL)
        process_tree._sleep_bounded(process_tree._GRACEFUL_DESCENDANT_POLL_SECONDS)


def _exit_subreaper_code(code: int | None, *, stop_triggered: bool, cleanup_confirmed: bool) -> int:
    if not cleanup_confirmed:
        return 125
    if code is None:
        return 128 + int(signal.SIGTERM) if stop_triggered else 1
    if code >= 0:
        return code
    sig = -code
    if 1 <= sig < getattr(signal, "NSIG", 65) and sig not in _NON_TERMINATING_SIGNALS:
        if resource is not None and hasattr(resource, "RLIMIT_CORE"):
            with suppress(OSError, ValueError):
                resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if sig != int(signal.SIGKILL):
            with suppress(OSError, ValueError):
                signal.signal(sig, signal.SIG_DFL)
        os.kill(os.getpid(), sig)
    return 128 + sig


def _write_startup_ack(startup_fd: int, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    view = memoryview(raw)
    sent = 0
    while sent < len(raw):
        written = os.write(startup_fd, view[sent:])
        if written <= 0:
            break
        sent += written


def _detach_wrapper_stdio(*, detach_stderr: bool = False) -> None:
    """Release wrapper copies of stdio fds after spawning the payload so pipe EOF semantics match direct exec."""
    devnull_fd = os.open(os.devnull, os.O_RDWR)
    try:
        os.dup2(devnull_fd, 0)
        os.dup2(devnull_fd, 1)
        if detach_stderr:
            os.dup2(devnull_fd, 2)
    finally:
        os.close(devnull_fd)


def _persist_wrapper_exit_record(
    exit_record_path: str | None,
    wrapper_stamp: dict[str, Any] | None,
    returncode: int,
) -> None:
    """Atomically publish confirmed process-exited.json from the wrapper so controller crash does not deadlock recovery."""
    if not exit_record_path or not isinstance(wrapper_stamp, dict):
        return
    target = Path(exit_record_path)
    payload = (
        json.dumps(
            {
                "schema_version": 1,
                "kind": "unsupervised-process-exited",
                "leader": wrapper_stamp,
                "pgid": os.getpid(),
                "returncode": returncode,
                "subtree_cleanup_confirmed": True,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    with suppress(OSError):
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(payload)
            sent = 0
            while sent < len(payload):
                written = os.write(fd, view[sent:])
                if written <= 0:
                    break
                sent += written
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, target)


def _write_cleanup_receipt(
    cleanup_fd: int | None,
    returncode: int,
    *,
    exit_record_path: str | None = None,
    wrapper_stamp: dict[str, Any] | None = None,
) -> None:
    _persist_wrapper_exit_record(exit_record_path, wrapper_stamp, returncode)
    if cleanup_fd is None:
        return
    raw = (json.dumps({"confirmed": True, "returncode": returncode}, separators=(",", ":")) + "\n").encode("ascii")
    with suppress(OSError):
        view = memoryview(raw)
        sent = 0
        while sent < len(raw):
            written = os.write(cleanup_fd, view[sent:])
            if written <= 0:
                break
            sent += written


def _control_fd_ready(control_fd: int) -> bool:
    with selectors.DefaultSelector() as selector:
        selector.register(control_fd, selectors.EVENT_READ)
        return bool(selector.select(timeout=0))


def _wait_for_launch_go(
    control_fd: int,
    expected_ppid: int,
    deadline_mono: Any,
    is_stopped: Callable[[], bool],
) -> tuple[bool, bool]:
    """Wait for the parent's explicit launch authorization byte ('G') before spawning the payload."""
    with selectors.DefaultSelector() as selector:
        selector.register(control_fd, selectors.EVENT_READ)
        while True:
            expired = type(deadline_mono) in (int, float) and time.monotonic() >= float(deadline_mono)
            if expired or is_stopped() or os.getppid() != expected_ppid:
                return False, expired
            wait_step = 0.02
            if type(deadline_mono) in (int, float):
                wait_step = min(wait_step, max(0.0, float(deadline_mono) - time.monotonic()))
            try:
                events = selector.select(timeout=wait_step)
            except InterruptedError:
                continue
            if not events:
                continue
            try:
                decision = os.read(control_fd, 1)
            except OSError:
                return False, False
            expired = type(deadline_mono) in (int, float) and time.monotonic() >= float(deadline_mono)
            if decision == b"G" and not expired and not is_stopped() and os.getppid() == expected_ppid:
                return True, False
            return False, expired


def _run_linux_subreaper_main(
    expected_ppid: int, req_fd: int, control_fd: int, startup_fd: int, cleanup_fd: int,
) -> int:
    """Dedicated per-attempt Linux subreaper wrapper so isolated leaves reap setsid descendants while alive.

    Unprivileged Linux PR_SET_CHILD_SUBREAPER + PDEATHSIG covers payload exit, timeout, cancellation, and
    parent death; if an external actor sends uncatchable SIGKILL to this wrapper process itself, the parent
    falls back to killing wrapper/payload PGIDs and fails closed with ``subtree_cleanup="unconfirmed"``.
    """
    stop_triggered = False

    def _on_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop_triggered
        stop_triggered = True

    def _close_fd(fd: int | None) -> None:
        if fd is not None:
            with suppress(OSError):
                os.close(fd)

    startup_open: int | None = startup_fd
    control_open: int | None = control_fd
    cleanup_open: int | None = cleanup_fd
    child: subprocess.Popen[Any] | None = None
    leader_pid: int | None = None
    leader_reaped = False
    leader_code: int | None = None
    reaped_tree = False
    exit_record_path: str | None = None
    wrapper_stamp: dict[str, Any] | None = None
    try:
        try:
            process_tree.prepare_supervised()
            if hasattr(signal, "SIGCHLD"):
                signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, _on_stop)
            signal.signal(signal.SIGINT, _on_stop)
            set_parent_death_signal(int(signal.SIGTERM))
            if os.getppid() != expected_ppid or stop_triggered or _control_fd_ready(control_fd):
                _close_fd(req_fd)
                _close_fd(startup_open)
                startup_open = None
                _write_cleanup_receipt(cleanup_open, 128 + int(signal.SIGTERM))
                _close_fd(cleanup_open)
                cleanup_open = None
                return 128 + int(signal.SIGTERM)
            with os.fdopen(req_fd, "rb") as stream:
                request = json.loads(stream.read().decode("utf-8"))
            raw_exit_path = request.get("exit_record_path")
            if isinstance(raw_exit_path, str) and raw_exit_path:
                exit_record_path = raw_exit_path
            deadline_mono = request.get("deadline_monotonic")
            deadline_expired = type(deadline_mono) in (int, float) and time.monotonic() >= float(deadline_mono)
            if stop_triggered or os.getppid() != expected_ppid or _control_fd_ready(control_fd) or deadline_expired:
                with suppress(OSError):
                    _write_startup_ack(startup_fd, {
                        "ok": False,
                        "cancelled": True,
                        "expired": deadline_expired,
                        "strerror": "Subreaper stopped before payload startup",
                    })
                _close_fd(startup_open)
                startup_open = None
                _write_cleanup_receipt(cleanup_open, 128 + int(signal.SIGTERM))
                _close_fd(cleanup_open)
                cleanup_open = None
                return 128 + int(signal.SIGTERM)
            # Two-phase handshake: signal wrapper readiness with our exact identity and block for parent 'G'.
            with suppress(OSError, IndexError, ValueError):
                wrapper_stamp = process_identity.observe_process(os.getpid())[1]
            _write_startup_ack(startup_fd, {"ready": True, "wrapper_stamp": wrapper_stamp})
            authorized, expired_waiting = _wait_for_launch_go(
                control_fd, expected_ppid, deadline_mono, lambda: stop_triggered,
            )
            if not authorized:
                with suppress(OSError):
                    _write_startup_ack(startup_fd, {
                        "ok": False,
                        "cancelled": True,
                        "expired": expired_waiting,
                        "strerror": "Subreaper stopped before payload startup",
                    })
                _close_fd(startup_open)
                startup_open = None
                _write_cleanup_receipt(
                    cleanup_open,
                    128 + int(signal.SIGTERM),
                    exit_record_path=exit_record_path,
                    wrapper_stamp=wrapper_stamp,
                )
                _close_fd(cleanup_open)
                cleanup_open = None
                return 128 + int(signal.SIGTERM)
            lock_fd = request.get("lock_fd")
            wrapper_pid = os.getpid()

            def _bind_payload_to_wrapper() -> None:
                os.setsid()
                set_parent_death_signal(int(signal.SIGKILL))
                if os.getppid() != wrapper_pid:
                    os._exit(128 + int(signal.SIGKILL))

            child = subprocess.Popen(
                request["argv"],
                cwd=request["cwd"],
                env=request["env"],
                start_new_session=False,
                preexec_fn=_bind_payload_to_wrapper,
                pass_fds=() if lock_fd is None else (int(lock_fd),),
            )
            leader_pid = child.pid
            _detach_wrapper_stdio(detach_stderr=bool(request.get("detach_stderr")))
            payload_start = process_identity._observe_direct_child_start(leader_pid)
            stamp = payload_start.get("process")
            with suppress(OSError):
                _write_startup_ack(
                    startup_fd,
                    {"ok": True, "payload_pid": leader_pid, "payload_stamp": stamp, "payload_start": payload_start},
                )
        except OSError as error:
            with suppress(OSError):
                _write_startup_ack(startup_fd, {
                    "ok": False,
                    "errno": error.errno,
                    "strerror": error.strerror,
                    "filename": error.filename,
                })
            _close_fd(startup_open)
            startup_open = None
            if leader_pid is None and cleanup_open is not None:
                _write_cleanup_receipt(
                    cleanup_open, 127, exit_record_path=exit_record_path, wrapper_stamp=wrapper_stamp,
                )
                _close_fd(cleanup_open)
                cleanup_open = None
            return 127
        except Exception as error:
            with suppress(OSError):
                _write_startup_ack(startup_fd, {"ok": False, "strerror": str(error)})
            _close_fd(startup_open)
            startup_open = None
            if leader_pid is None and cleanup_open is not None:
                _write_cleanup_receipt(
                    cleanup_open, 127, exit_record_path=exit_record_path, wrapper_stamp=wrapper_stamp,
                )
                _close_fd(cleanup_open)
                cleanup_open = None
            return 127
        _close_fd(startup_open)
        startup_open = None
        with selectors.DefaultSelector() as selector:
            selector.register(control_fd, selectors.EVENT_READ)
            while not leader_reaped:
                if stop_triggered:
                    break
                reaped_now, code_now, _ = _reap_ready_children(leader_pid)
                if reaped_now:
                    leader_reaped, leader_code = True, code_now
                    child.returncode = 0 if code_now is None else code_now
                    break
                try:
                    events = selector.select(timeout=0.05)
                except InterruptedError:
                    continue
                if events:
                    stop_triggered = True
                    break
        graceful = not stop_triggered and leader_reaped and leader_code == 0
        leader_reaped, late_code, cleanup_confirmed = _reap_subreaper_tree(
            leader_pid, leader_reaped=leader_reaped, graceful=graceful,
        )
        if leader_code is None and late_code is not None:
            leader_code = late_code
        if leader_reaped:
            child.returncode = 0 if leader_code is None else leader_code
        reaped_tree = True
        reported_rc = leader_code if leader_code is not None else (128 + int(signal.SIGTERM) if stop_triggered else 1)
        if cleanup_confirmed and cleanup_open is not None:
            _write_cleanup_receipt(
                cleanup_open, reported_rc, exit_record_path=exit_record_path, wrapper_stamp=wrapper_stamp,
            )
            _close_fd(cleanup_open)
            cleanup_open = None
        return _exit_subreaper_code(leader_code, stop_triggered=stop_triggered, cleanup_confirmed=cleanup_confirmed)
    finally:
        if leader_pid is not None and not reaped_tree:
            leader_reaped, late_code, confirmed = _reap_subreaper_tree(
                leader_pid, leader_reaped=leader_reaped, graceful=False,
            )
            if child is not None and leader_reaped:
                child.returncode = 0 if late_code is None else late_code
            if confirmed and cleanup_open is not None:
                _write_cleanup_receipt(
                    cleanup_open,
                    late_code if late_code is not None else 1,
                    exit_record_path=exit_record_path,
                    wrapper_stamp=wrapper_stamp,
                )
        _close_fd(cleanup_open)
        _close_fd(startup_open)
        _close_fd(control_open)
