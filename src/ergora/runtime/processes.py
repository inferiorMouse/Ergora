"""Bounded trusted-user commands, with process-group cleanup on timeout."""

import ctypes
import errno
import json
import math
import os
import platform
import queue
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

if os.name != "nt":
    import resource
else:
    resource = None

_cancel_requested = False


def observe_process(pid: int) -> tuple[str, dict]:
    """Read the Linux process state and generation from the same stat record."""
    if type(pid) is not int or pid < 1:
        raise ValueError('Process has no valid identity')
    fields = Path('/proc/' + str(pid) + '/stat').read_text().rsplit(')', 1)[1].split()
    return fields[0], {'pid': pid, 'start_ticks': fields[19],
                       'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}


def identity(pid: int) -> dict:
    """Observe one live Linux process without confusing a reused PID or zombie."""
    state, process = observe_process(pid)
    if state == 'Z':
        raise ValueError('Original process has exited')
    return process


_LINUX_UNIFIED_PIDFD_ARCHS = frozenset({
    "x86_64", "AMD64", "aarch64", "arm64", "armv7l", "riscv64", "ppc64le", "s390x", "i686",
})
_SYS_PIDFD_OPEN = 434
_SYS_PIDFD_SEND_SIGNAL = 424
_SUBREAPER_STATE: WeakKeyDictionary[Any, dict[str, Any]] = WeakKeyDictionary()


def open_pidfd(pid: int) -> int | None:
    """Open a generation-bound Linux pidfd for ``pid``, or return None when unsupported."""
    if sys.platform != "linux" or type(pid) is not int or pid < 1:
        return None
    stdlib_open = getattr(os, "pidfd_open", None)
    if stdlib_open is not None:
        try:
            return int(stdlib_open(pid, 0))
        except OSError as exc:
            if exc.errno == errno.ENOSYS:
                return None
            raise
    if platform.machine() not in _LINUX_UNIFIED_PIDFD_ARCHS:
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    fd = int(libc.syscall(_SYS_PIDFD_OPEN, ctypes.c_int(pid), ctypes.c_uint(0)))
    if fd >= 0:
        return fd
    err = ctypes.get_errno()
    if err == errno.ENOSYS:
        return None
    raise OSError(err, os.strerror(err))


def send_signal_pidfd(pidfd: int, sig: int) -> None:
    """Atomically deliver ``sig`` through a generation-bound Linux pidfd (never touches a recycled PID)."""
    stdlib_send = getattr(signal, "pidfd_send_signal", None)
    if stdlib_send is not None:
        stdlib_send(pidfd, sig)
        return
    if sys.platform != "linux" or platform.machine() not in _LINUX_UNIFIED_PIDFD_ARCHS:
        raise OSError(errno.ENOSYS, "pidfd_send_signal unavailable")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    rc = int(libc.syscall(_SYS_PIDFD_SEND_SIGNAL, ctypes.c_int(pidfd), ctypes.c_int(sig), ctypes.c_void_p(0), ctypes.c_uint(0)))
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def signal_verified_leader_pidfd(leader_info: dict[str, Any], sig: int) -> bool:
    """Open a pidfd FIRST, verify live process identity matches ``leader_info``, then signal via pidfd."""
    if sys.platform != "linux" or not isinstance(leader_info, dict):
        return False
    pid = leader_info.get("pid")
    if type(pid) is not int or pid <= 1:
        return False
    try:
        pidfd = open_pidfd(pid)
    except OSError:
        return False
    if pidfd is None:
        return False
    try:
        try:
            if identity(pid) != leader_info:
                return False
        except (OSError, IndexError, ValueError):
            return False
        try:
            send_signal_pidfd(pidfd, sig)
            return True
        except OSError:
            return False
    finally:
        with suppress(OSError):
            os.close(pidfd)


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


def require_ancestor(pid: int, expected: dict) -> None:
    """Match a live original ancestor of the selected Linux process."""
    while pid > 1:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        pid = int(fields[1])
        if pid == expected['pid']:
            if identity(pid) == expected:
                return
            break
    raise ValueError('Original managed executor is no longer an ancestor of its GPU driver or guard')


def notify_identity(expected: dict, signum: int) -> None:
    """Signal a PID-bound Linux descriptor even on Python builds without wrappers."""
    libc = ctypes.CDLL(None, use_errno=True)
    if hasattr(os, 'pidfd_open'):
        descriptor = os.pidfd_open(expected['pid'])
    else:
        open_pid = getattr(libc, 'pidfd_open', None)
        if open_pid is None:
            raise OSError('This runtime has no pidfd_open support; local notification is unconfirmed')
        open_pid.argtypes = [ctypes.c_int, ctypes.c_uint]
        open_pid.restype = ctypes.c_int
        descriptor = open_pid(expected['pid'], 0)
        if descriptor < 0:
            raise OSError(ctypes.get_errno(), 'Cannot bind original process notification')
    try:
        if identity(expected['pid']) != expected:
            raise ValueError('Original process identity changed before local notification')
        if hasattr(signal, 'pidfd_send_signal'):
            signal.pidfd_send_signal(descriptor, signum)
        else:
            send_pid = getattr(libc, 'pidfd_send_signal', None)
            if send_pid is None:
                raise OSError('This runtime has no pidfd_send_signal support; local notification is unconfirmed')
            send_pid.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
            send_pid.restype = ctypes.c_int
            if send_pid(descriptor, signum, None, 0) < 0:
                raise OSError(ctypes.get_errno(), 'Cannot notify original process')
    finally:
        os.close(descriptor)


def resolve_program(program: str, cwd: Path) -> str:
    candidate = str(cwd / program) if os.path.dirname(program) and not Path(program).is_absolute() else program
    native = shutil.which(candidate + ".exe") if os.name == "nt" and not Path(candidate).suffix else None
    resolved = native or shutil.which(candidate)
    if resolved is None:
        raise FileNotFoundError(f"Executable not found: {program}")
    if os.name == "nt" and Path(resolved).suffix.lower() in (".bat", ".cmd"):
        raise ValueError("Windows batch launchers are not supported as agent commands; install the native .exe or select an explicit interpreter executable")
    return resolved


class _InactivityClock:
    def __init__(self, seconds: float, stdout, stderr):
        self.seconds = seconds
        self.files = stdout.fileno(), stderr.fileno()
        self.evidence = self._sizes()
        self.last_activity = time.monotonic()

    def _sizes(self):
        return tuple(os.fstat(fd).st_size for fd in self.files)

    def observe_progress(self, timestamp: float) -> None:
        if self.last_activity < timestamp <= min(time.monotonic(), self.last_activity + self.seconds):
            self.last_activity = timestamp

    def remaining(self) -> float:
        current = self._sizes()
        now = time.monotonic()
        if any(size > before for size, before in zip(current, self.evidence, strict=True)):
            self.last_activity = now
        self.evidence = current
        return self.seconds - (now - self.last_activity)


_LIVE_POLL_BYTES_PER_STREAM = 262_144
_LIVE_POLL_TIME_BUDGET_SECONDS = 0.025
_FINAL_DRAIN_BYTES_PER_STREAM = 16_777_216
_FINAL_DRAIN_TIME_BUDGET_SECONDS = 0.25


def _open_verified_readonly(path: Path, expected_stream: Any) -> Any:
    if hasattr(os, "O_NOFOLLOW"):
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            observed = os.fstat(fd)
            expected = os.fstat(expected_stream.fileno())
            if not stat.S_ISREG(observed.st_mode) or (observed.st_dev, observed.st_ino) != (
                expected.st_dev,
                expected.st_ino,
            ):
                raise OSError("Output tailer target differs from original output stream")
        except BaseException:
            os.close(fd)
            raise
        return os.fdopen(fd, "rb")
    return path.open("rb")


class _OutputTailer:
    """Read-only tail observer over existing stdout/stderr files without changing ownership."""

    def __init__(self, output: Path, stdout: Any, stderr: Any, observer: Any):
        self.observer = observer
        self.streams: list[tuple[str, Any]] = []
        self._disabled = False
        try:
            for name, handle in (("stdout", stdout), ("stderr", stderr)):
                self.streams.append((name, _open_verified_readonly(output / f"{name}.txt", handle)))
        except BaseException:
            self.close()
            raise

    def _read_bounded(self, max_bytes_per_stream: int, *, time_budget: float | None = None) -> None:
        if self._disabled:
            return
        deadline = None if time_budget is None else time.monotonic() + time_budget
        try:
            on_output = getattr(self.observer, "on_output", None)
            if on_output is None:
                return
            for name, stream in self.streams:
                remaining = max_bytes_per_stream
                while remaining > 0:
                    if deadline is not None and time.monotonic() >= deadline:
                        return
                    chunk = stream.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    on_output(name, chunk, time.monotonic())
        except Exception:
            self._disabled = True
            self.close()

    def poll(self) -> None:
        """Read a bounded slice per stream so a noisy child cannot starve STOP or deadlines."""
        self._read_bounded(_LIVE_POLL_BYTES_PER_STREAM, time_budget=_LIVE_POLL_TIME_BUDGET_SECONDS)

    def drain(self) -> None:
        """Drain trailing bytes after the child process has exited."""
        self._read_bounded(_FINAL_DRAIN_BYTES_PER_STREAM, time_budget=_FINAL_DRAIN_TIME_BUDGET_SECONDS)

    def close(self) -> None:
        for _, stream in self.streams:
            with suppress(OSError):
                stream.close()
        self.streams.clear()


def _open_tailer(output: Path, stdout: Any, stderr: Any, observer: Any) -> _OutputTailer | None:
    if observer is None:
        return None
    try:
        return _OutputTailer(output, stdout, stderr, observer)
    except Exception:
        return None


def _notify_observer(observer: Any, method: str) -> None:
    if observer is None:
        return
    with suppress(Exception):
        callback = getattr(observer, method, None)
        if callback is not None:
            callback(time.monotonic())


def _poll_activity(tailer, activity, poll_progress) -> float | None:
    if tailer is not None:
        tailer.poll()
    timestamp = poll_progress() if poll_progress is not None else None
    if activity is None:
        return None
    if timestamp is not None:
        activity.observe_progress(timestamp)
    return activity.remaining()


def _wait_deadline(timeout: float | None, deadline: float | None) -> float | None:
    if deadline is None and timeout is not None:
        return time.monotonic() + timeout
    return deadline


def _run_windows(argv, cwd, output, timeout, stdin, env, deadline=None, stop_requested=None, *,
                 inactivity_timeout=None, stream_observer=None, poll_progress=None):
    from ergora.runtime.windows_job import Job

    environment = dict(os.environ if env is None else env, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    request = json.dumps({"argv": argv, "stdin": stdin, "deadline_monotonic": deadline}, ensure_ascii=False)
    status = "succeeded"
    inactivity_expired = False
    with (output / "stdout.txt").open("w", encoding="utf-8") as stdout, (output / "stderr.txt").open("w", encoding="utf-8") as stderr:
        tailer = _open_tailer(output, stdout, stderr, stream_observer)
        try:
            with Job() as job:
                if stop_requested is not None and stop_requested():
                    return {"status": "cancelled", "returncode": None, "output": str(output)}
                if deadline is not None and time.monotonic() >= deadline:
                    return {"status": "timed_out", "returncode": None, "output": str(output)}
                process = subprocess.Popen([sys.executable, "-m", "ergora.runtime.processes", "--windows-child"],
                                           cwd=cwd, env=environment, stdin=subprocess.PIPE, stdout=stdout,
                                           stderr=stderr, text=True, encoding="utf-8",
                                           creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
                try:
                    # Our child waits for stdin. No user program runs before assignment.
                    job.assign(process.pid)
                    if tailer is not None:
                        _notify_observer(stream_observer, "on_launch")
                    wait_deadline = _wait_deadline(timeout, deadline)
                    activity = (None if inactivity_timeout is None
                                else _InactivityClock(inactivity_timeout, stdout, stderr))
                    poll_step = 0.05 if tailer is not None else 0.2
                    payload = request
                    while True:
                        idle_remaining = _poll_activity(tailer, activity, poll_progress)
                        if stop_requested is not None and stop_requested():
                            status = "cancelled"
                            break
                        interval = poll_step if wait_deadline is None else min(poll_step, wait_deadline - time.monotonic())
                        if interval <= 0:
                            status = "timed_out"
                            break
                        if idle_remaining is not None:
                            if idle_remaining <= 0:
                                status, inactivity_expired = "timed_out", True
                                break
                            interval = min(interval, idle_remaining)
                        try:
                            # Windows native waits can defer Python signal handlers.
                            # Return to Python regularly so Ctrl+C can close the job.
                            process.communicate(payload, timeout=interval)
                            if stop_requested is not None and stop_requested():
                                status = "cancelled"
                            elif ((deadline is not None or activity is not None)
                                  and wait_deadline is not None and time.monotonic() >= wait_deadline):
                                status = "timed_out"
                            break
                        except subprocess.TimeoutExpired:
                            payload = None  # communicate must receive stdin only once.
                        except KeyboardInterrupt:
                            status = "cancelled"
                            break
                except BaseException:
                    process.kill()  # Also covers assignment failure before the gate opens.
                    process.wait()
                    raise
            process.communicate()  # The entire job has stopped, including inherited descendants.
            if tailer is not None:
                tailer.drain()
                _notify_observer(stream_observer, "on_exit")
        finally:
            if tailer is not None:
                tailer.close()
    if process.returncode and status == "succeeded":
        status = "failed"
    result = {"status": status, "returncode": process.returncode, "output": str(output)}
    if inactivity_expired:
        result["timeout_reason"] = "inactivity"
    return result


def cancel_supervised() -> None:
    """Signal-safe request for the dedicated stage driver; never interrupt its cleanup."""
    global _cancel_requested
    _cancel_requested = True


def reset_supervised_cancel() -> None:
    """Clear the process-wide supervised cancel latch for callers reusing one process."""
    global _cancel_requested
    _cancel_requested = False


def prepare_supervised() -> None:
    """Prepare a dedicated, single-job Linux owner to reap orphaned descendants."""
    if sys.platform != 'linux':
        raise ValueError('Supervised process ownership requires Linux; use WSL2')
    libc = ctypes.CDLL(None, use_errno=True)
    prctl = libc.prctl
    prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    prctl.restype = ctypes.c_int
    if prctl(36, 1, 0, 0, 0) != 0:  # Linux PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "Cannot adopt supervised agent descendants")
    enabled = ctypes.c_int()
    if prctl(37, ctypes.addressof(enabled), 0, 0, 0) != 0:  # PR_GET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), 'Cannot observe supervised process ownership')
    if enabled.value != 1:
        raise OSError('Supervised process ownership was not enabled')


_adopt_children = prepare_supervised


def _process_stamp(pid: int) -> dict:
    fields = Path('/proc/' + str(pid) + '/stat').read_text().rsplit(')', 1)[1].split()
    return {'pid': pid, 'start_ticks': fields[19],
            'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}


def _leader_pid_recycled(pid: int, original: dict | None) -> bool:
    if original is None:
        return False
    try:
        return _process_stamp(pid) != original
    except (OSError, IndexError, ValueError):
        return False


def _direct_children() -> list[int]:
    tasks = Path(f"/proc/{os.getpid()}/task")
    pids: set[int] = set()
    for entry in tasks.iterdir():
        try:
            text = (entry / "children").read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError):
            continue
        pids.update(int(value) for value in text.split())
    return sorted(pids)


def _observe_direct_child_start(pid: int) -> dict:
    try:
        return {'process': _process_stamp(pid)}
    except FileNotFoundError as error:
        return {'state': 'missing', 'error': str(error)}
    except OSError as error:
        return {'state': 'unknown', 'error': str(error)}
    except (IndexError, ValueError) as error:
        return {'state': 'invalid', 'error': str(error)}


_GRACEFUL_DESCENDANT_SHUTDOWN_SECONDS = 0.5
_GRACEFUL_DESCENDANT_POLL_SECONDS = 0.01
_SUBREAPER_REAP_TIMEOUT_SECONDS = 5.0
_SUBREAPER_SHUTDOWN_SECONDS = 8.0
_PR_SET_PDEATHSIG = 1
_REAL_SLEEP = time.sleep
_WRAPPER_ENV_KEYS = (
    "PATH", "VIRTUAL_ENV", "HOME",
    "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "PYTHONUTF8", "PYTHONIOENCODING",
)
_SUBREAPER_BOOTSTRAP_CODE = (
    "import sys; "
    "sys.path.insert(0, sys.argv[1]); "
    "from ergora.runtime.processes import _run_linux_subreaper_main; "
    "raise SystemExit(_run_linux_subreaper_main(*map(int, sys.argv[2:7])))"
)
_NON_TERMINATING_SIGNALS = frozenset({
    getattr(signal, name)
    for name in ("SIGSTOP", "SIGTSTP", "SIGTTIN", "SIGTTOU", "SIGCONT")
    if hasattr(signal, name)
})


def _set_pdeathsig(signum: int) -> None:
    """Deliver ``signum`` to the current Linux helper if its direct parent exits or is SIGKILLed."""
    if sys.platform != "linux":
        return
    libc = ctypes.CDLL(None, use_errno=True)
    prctl = libc.prctl
    prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    prctl.restype = ctypes.c_int
    if prctl(_PR_SET_PDEATHSIG, signum, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Cannot bind parent-death notification for subreaper helper")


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
        initial = [pid for pid in _direct_children() if pid not in termed]
        if initial:
            _signal_pids(initial, int(signal.SIGTERM))
            termed.update(initial)
        grace_deadline = time.monotonic() + _GRACEFUL_DESCENDANT_SHUTDOWN_SECONDS
        while time.monotonic() < grace_deadline:
            reaped_now, code_now, echild = _reap_ready_children(leader_pid)
            if reaped_now:
                leader_reaped, leader_code = True, code_now
            live = _direct_children()
            if echild and not live:
                return leader_reaped, leader_code, True
            newly_adopted = [pid for pid in live if pid not in termed]
            if newly_adopted:
                _signal_pids(newly_adopted, int(signal.SIGTERM))
                termed.update(newly_adopted)
            _sleep_bounded(min(_GRACEFUL_DESCENDANT_POLL_SECONDS, max(0.0, grace_deadline - time.monotonic())))
        if not leader_reaped:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(leader_pid, signal.SIGKILL)
            with suppress(ProcessLookupError, PermissionError):
                os.kill(leader_pid, signal.SIGKILL)
    elif graceful:
        # Leader is already reaped: never signal its old pgid (PID may be recycled); signal live adopted children only.
        initial = _direct_children()
        if initial:
            termed = set(initial)
            _signal_pids(initial, int(signal.SIGTERM))
            grace_deadline = time.monotonic() + _GRACEFUL_DESCENDANT_SHUTDOWN_SECONDS
            while time.monotonic() < grace_deadline:
                _, _, echild = _reap_ready_children(leader_pid)
                live = _direct_children()
                if echild and not live:
                    return leader_reaped, leader_code, True
                newly_adopted = [pid for pid in live if pid not in termed]
                if newly_adopted:
                    _signal_pids(newly_adopted, int(signal.SIGTERM))
                    termed.update(newly_adopted)
                _sleep_bounded(min(_GRACEFUL_DESCENDANT_POLL_SECONDS, max(0.0, grace_deadline - time.monotonic())))

    reap_deadline = time.monotonic() + _SUBREAPER_REAP_TIMEOUT_SECONDS
    while True:
        reaped_now, code_now, echild = _reap_ready_children(leader_pid)
        if reaped_now:
            leader_reaped, leader_code = True, code_now
        pids = _direct_children()
        if echild and not pids:
            return leader_reaped, leader_code, True
        if time.monotonic() >= reap_deadline:
            return leader_reaped, leader_code, False
        if pids:
            _signal_pids(pids, int(signal.SIGKILL))
        elif not leader_reaped:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(leader_pid, signal.SIGKILL)
        _sleep_bounded(_GRACEFUL_DESCENDANT_POLL_SECONDS)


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
            prepare_supervised()
            if hasattr(signal, "SIGCHLD"):
                signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, _on_stop)
            signal.signal(signal.SIGINT, _on_stop)
            _set_pdeathsig(int(signal.SIGTERM))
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
                wrapper_stamp = _process_stamp(os.getpid())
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
                _set_pdeathsig(int(signal.SIGKILL))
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
            payload_start = _observe_direct_child_start(leader_pid)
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
        matched = identity(process.pid) == w_stamp
    if pidfd is not None:
        state["pidfd_verified"] = matched
    return w_stamp if matched else None


def _spawn_linux_subreaper(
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
    package_root = str(Path(__file__).resolve().parents[2])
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
                sys.executable, "-I", "-c", _SUBREAPER_BOOTSTRAP_CODE,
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
        pidfd = open_pidfd(process.pid)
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
        confirmed = _stop_linux_subreaper(process, cw, cleanup_r=cleanup_r)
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
            send_signal_pidfd(pidfd, sig)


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


def _stop_linux_subreaper(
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


_DETACHED_SPAWN_LOCK = threading.Lock()
_DETACHED_SPAWN_QUEUE: queue.Queue[tuple[Callable[[], Any], dict[str, Any], queue.Queue[None]]] | None = None
_DETACHED_SPAWN_PID: int | None = None


def _reset_detached_spawner_in_child() -> None:
    global _DETACHED_SPAWN_LOCK, _DETACHED_SPAWN_QUEUE, _DETACHED_SPAWN_PID
    _DETACHED_SPAWN_LOCK = threading.Lock()
    _DETACHED_SPAWN_QUEUE = None
    _DETACHED_SPAWN_PID = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_detached_spawner_in_child)


def _cleanup_abandoned_spawn(spawned: tuple[Any, ...]) -> None:
    proc, cw, cr = spawned[0], spawned[1], spawned[2]
    try:
        with suppress(OSError):
            _stop_linux_subreaper(proc, cw, cleanup_r=cr, timeout=1.0)
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()


def _detached_spawn_loop(
    work: queue.Queue[tuple[Callable[[], Any], dict[str, Any], queue.Queue[None]]],
) -> None:
    while True:
        fn, handoff, ready = work.get()
        with handoff["lock"]:
            if handoff["abandoned"]:
                handoff["done"] = True
                ready.put(None)
                continue
        try:
            value = fn()
            outcome: tuple[bool, Any] = (True, value)
        except BaseException as error:
            outcome = (False, error)
        cleanup_value: tuple[Any, ...] | None = None
        with handoff["lock"]:
            handoff["done"] = True
            if handoff["abandoned"]:
                if outcome[0] and isinstance(outcome[1], tuple):
                    cleanup_value = outcome[1]
            else:
                handoff["result"] = outcome
        ready.put(None)
        if cleanup_value is not None:
            _cleanup_abandoned_spawn(cleanup_value)


def _get_detached_spawn_queue() -> queue.Queue[tuple[Callable[[], Any], dict[str, Any], queue.Queue[None]]]:
    global _DETACHED_SPAWN_QUEUE, _DETACHED_SPAWN_PID
    current_pid = os.getpid()
    with _DETACHED_SPAWN_LOCK:
        if _DETACHED_SPAWN_QUEUE is None or current_pid != _DETACHED_SPAWN_PID:
            work_q: queue.Queue[tuple[Callable[[], Any], dict[str, Any], queue.Queue[None]]] = queue.Queue()
            thread = threading.Thread(
                target=_detached_spawn_loop, args=(work_q,), name="ergora-subreaper-spawner", daemon=True,
            )
            thread.start()
            _DETACHED_SPAWN_QUEUE = work_q
            _DETACHED_SPAWN_PID = current_pid
        return _DETACHED_SPAWN_QUEUE


def spawn_linux_subreaper_detached(
    argv: list[str], cwd: Path, env: dict | None,
    *, stdin_handle: Any, stdout_handle: Any, stderr_handle: Any,
    lock_fd: int | None, deadline: float | None,
    should_stop: Callable[[], bool] | None = None,
    on_wrapper_ready: Callable[[int, dict[str, Any] | None], None] | None = None,
    text: bool = True,
    detach_stderr: bool = False,
) -> tuple[subprocess.Popen[Any], int | None, int, str, int | None, dict | None, dict | None]:
    """Spawn a long-lived Linux subreaper from a persistent process-lifetime daemon thread.

    Prevents PR_SET_PDEATHSIG from firing prematurely when a short-lived worker/request thread exits,
    reinitializes cleanly across fork(), bounds reply waiting by deadline, and cleans up on cancellation.
    """
    if deadline is not None and (deadline - time.monotonic()) <= 0:
        raise TimeoutError("Subreaper detached spawn timed out")
    work = _get_detached_spawn_queue()
    handoff: dict[str, Any] = {"lock": threading.Lock(), "abandoned": False, "done": False, "result": None}
    ready: queue.Queue[None] = queue.Queue(maxsize=1)
    work.put((
        lambda: _spawn_linux_subreaper(
            argv, cwd, env,
            stdin_handle=stdin_handle, stdout_handle=stdout_handle, stderr_handle=stderr_handle,
            lock_fd=lock_fd, deadline=deadline, should_stop=should_stop,
            on_wrapper_ready=on_wrapper_ready, text=text, detach_stderr=detach_stderr,
        ),
        handoff,
        ready,
    ))
    try:
        if deadline is None:
            ready.get()
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Subreaper detached spawn timed out")
            try:
                ready.get(timeout=remaining)
            except queue.Empty as error:
                raise TimeoutError("Subreaper detached spawn timed out") from error
    except BaseException:
        cleanup_value: tuple[Any, ...] | None = None
        with handoff["lock"]:
            handoff["abandoned"] = True
            if handoff["done"] and handoff["result"] is not None and handoff["result"][0]:
                cleanup_value = handoff["result"][1]
                handoff["result"] = None
        if cleanup_value is not None:
            _cleanup_abandoned_spawn(cleanup_value)
        raise
    with handoff["lock"]:
        outcome = handoff["result"]
    if outcome is None:
        raise RuntimeError("Linux subreaper spawn handoff completed without a result")
    ok, value = outcome
    if ok:
        return value
    raise value


spawn_linux_subreaper_process = _spawn_linux_subreaper
stop_linux_subreaper_process = _stop_linux_subreaper


def _sleep_bounded(seconds: float) -> None:
    if seconds <= 0:
        return
    getattr(time, "sleep", _REAL_SLEEP)(seconds)


def _terminate_process_group(pgid: int, *, grace_seconds: float = 0.0) -> None:
    if grace_seconds > 0 and hasattr(signal, "SIGTERM"):
        os.killpg(pgid, signal.SIGTERM)
        deadline = time.monotonic() + grace_seconds
        max_polls = max(1, math.ceil(grace_seconds / _GRACEFUL_DESCENDANT_POLL_SECONDS))
        for _ in range(max_polls):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            _sleep_bounded(min(_GRACEFUL_DESCENDANT_POLL_SECONDS, remaining))
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
    os.killpg(pgid, signal.SIGKILL)


def _gracefully_reap_batch(
    pids: list[int], observed: dict[int, dict], grace_deadline: float, waited: list[dict], max_polls: int,
) -> list[int]:
    remaining = list(pids)
    for pid in remaining:
        with suppress(FileNotFoundError, ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
    for _ in range(max_polls):
        still_running = []
        for pid in remaining:
            try:
                actual, status = os.waitpid(pid, os.WNOHANG)
                if actual == 0:
                    still_running.append(pid)
                else:
                    waited.append({'process': observed.get(pid), 'wait_pid': actual, 'wait_status': status})
            except ChildProcessError:
                waited.append({'process': observed.get(pid), 'wait_pid': None, 'wait_status': None})
        remaining = still_running
        left = grace_deadline - time.monotonic()
        if not remaining or left <= 0:
            break
        _sleep_bounded(min(_GRACEFUL_DESCENDANT_POLL_SECONDS, left))
    return remaining


def _gracefully_reap_children(grace_seconds: float) -> list[dict]:
    if grace_seconds <= 0 or not hasattr(signal, "SIGTERM"):
        return []
    waited: list[dict] = []
    grace_deadline = time.monotonic() + grace_seconds
    max_polls = max(1, math.ceil(grace_seconds / _GRACEFUL_DESCENDANT_POLL_SECONDS))
    while time.monotonic() < grace_deadline:
        pids = _direct_children()
        if not pids:
            return waited
        observed = {}
        for pid in pids:
            with suppress(OSError, IndexError, ValueError):
                observed[pid] = _process_stamp(pid)
        remaining = _gracefully_reap_batch(pids, observed, grace_deadline, waited, max_polls)
        if remaining:
            return waited
    return waited


def _reap_children() -> list[dict]:
    waited = []
    while True:
        pids = _direct_children()
        if not pids:
            return waited
        observed = {}
        for pid in pids:
            with suppress(OSError, IndexError, ValueError):
                observed[pid] = _process_stamp(pid)
            with suppress(FileNotFoundError, ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        for pid in pids:
            try:
                actual, status = os.waitpid(pid, 0)
                waited.append({'process': observed.get(pid), 'wait_pid': actual, 'wait_status': status})
            except ChildProcessError:
                waited.append({'process': observed.get(pid), 'wait_pid': None, 'wait_status': None})


def reap_children() -> list[dict]:
    """Terminate and reap all remaining direct children of the current supervised process."""
    return _reap_children()


def _write_lifecycle_record(output: Path, filename: str, value: dict) -> None:
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    target = output / filename
    descriptor, temporary = tempfile.mkstemp(dir=output, prefix=f'.pending-{filename}-')
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            if os.name != 'nt':
                os.fchmod(stream.fileno(), 0o600)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, target)
        if hasattr(os, 'O_DIRECTORY'):
            dir_fd = os.open(output, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _record_cleanup(output: Path, value: dict) -> None:
    _write_lifecycle_record(output, 'process-cleanup.json', value)


def _proc_has_env_marker(pid: int, marker: bytes) -> bool:
    try:
        raw = Path(f'/proc/{pid}/environ').read_bytes()
    except OSError:
        return False
    return marker in raw


def _pgrp_members(
    pgid: int,
    boot_id: str,
    *,
    min_start_ticks: int,
    leader_alive: bool,
    env_marker: bytes | None = None,
) -> list[dict]:
    """Return live non-zombie Linux processes belonging to process group ``pgid`` in the same boot."""
    if sys.platform != 'linux' or type(pgid) is not int or pgid < 1:
        return []
    try:
        current_boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return []
    if current_boot != boot_id:
        return []
    found: list[dict] = []
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
            state = fields[0]
            pgrp = int(fields[2])
            sid = int(fields[3])
            member_start = int(fields[19])
            if state == 'Z' or pgid not in (pgrp, sid) or member_start < min_start_ticks:
                continue
            if not leader_alive and (env_marker is None or not _proc_has_env_marker(pid, env_marker)):
                continue
            found.append({'pid': pid, 'start_ticks': fields[19], 'boot_id': current_boot})
        except (OSError, IndexError, ValueError):
            continue
    return found


def terminate_and_confirm_leader(
    leader: dict,
    *,
    pgid: int | None = None,
    grace_seconds: float = 2.0,
    env_marker: bytes | None = None,
) -> tuple[bool, str]:
    """Terminate an unsupervised Linux session leader and its process group, confirming exit."""
    if sys.platform != 'linux':
        return False, 'Process leader verification requires Linux'
    if (not isinstance(leader, dict) or type(leader.get('pid')) is not int or leader['pid'] < 1
            or not isinstance(leader.get('start_ticks'), str) or not leader['start_ticks'].isdigit()
            or not isinstance(leader.get('boot_id'), str)):
        return False, 'Invalid process leader identity'
    if type(pgid) is not int or pgid != leader['pid']:
        return False, 'Process group ID missing or disagrees with session leader PID'
    try:
        current_boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError as error:
        return False, f'Could not read host boot_id: {error}'
    if leader['boot_id'] != current_boot:
        return True, 'Host rebooted since original writer started'
    target_pgid = leader['pid']
    min_ticks = int(leader['start_ticks'])

    def _live_targets() -> list[dict]:
        targets: dict[int, dict] = {}
        leader_alive = False
        try:
            state, observed = observe_process(leader['pid'])
            if state != 'Z' and observed == leader:
                targets[leader['pid']] = observed
                leader_alive = True
        except (OSError, IndexError, ValueError):
            pass
        for member in _pgrp_members(
            target_pgid, current_boot, min_start_ticks=min_ticks, leader_alive=leader_alive, env_marker=env_marker,
        ):
            if member['pid'] == leader['pid'] and member != leader:
                continue
            targets.setdefault(member['pid'], member)
        return list(targets.values())

    live = _live_targets()
    if not live:
        return True, 'Original writer process group already exited'
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for proc in live:
            with suppress(OSError, ValueError):
                notify_identity(proc, sig)
        deadline = time.monotonic() + (grace_seconds if sig == signal.SIGTERM else 1.0)
        while time.monotonic() < deadline:
            live = _live_targets()
            if not live:
                return True, 'Original writer process group terminated and confirmed exited'
            time.sleep(0.05)
        live = _live_targets()
        if not live:
            return True, 'Original writer process group terminated and confirmed exited'
    pids = ', '.join(str(proc['pid']) for proc in live[:8])
    return False, f'Original writer process(es) still alive after SIGKILL: {pids}'


def run(argv: list[str], cwd: Path, output: Path, timeout: float | None, stdin: str = "",
        env: dict | None = None, *, supervised: bool = False, lock_fd: int | None = None,
        command_record: Path | None = None, stop_requested: Callable[[], bool] | None = None,
        record_lifecycle: bool = False, deadline: float | None = None,
        on_start: Callable[[dict], None] | None = None, observe_direct_child_start: bool = False,
        payload_executable: tuple[int, int] | None = None,
        on_supervised_stop: Callable[[int], None] | None = None,
        stdio_exchange: Callable | None = None, inactivity_timeout: float | None = None,
        stream_observer: Any = None, poll_progress: Callable[[], float | None] | None = None,
        record_leader: bool = False, _linux_subreaper: bool = True) -> dict:
    if inactivity_timeout is not None and (type(inactivity_timeout) not in (int, float)
            or not math.isfinite(inactivity_timeout) or inactivity_timeout <= 0):
        raise ValueError("Process inactivity timeout must be finite and positive")
    if timeout is None and deadline is None and inactivity_timeout is None and not supervised:
        raise ValueError("Process requires a deadline or an inactivity timeout")
    if inactivity_timeout is not None and stdio_exchange is not None:
        raise ValueError("The synchronous stdio exchange owns its activity and timeout")
    if stream_observer is not None and stdio_exchange is not None:
        raise ValueError("The synchronous stdio exchange owns its output stream")
    if (record_lifecycle or on_start is not None or on_supervised_stop is not None or stdio_exchange is not None) and not supervised:
        raise ValueError('Durable subtree receipts require the original supervised process owner')
    if payload_executable is not None and (sys.platform != 'linux' or on_start is None
            or len(payload_executable) != 2 or not all(type(value) is int and value > 0 for value in payload_executable)):
        raise ValueError('Selected payload exec witness requires Linux, a native start observer and the pinned inode')
    if not supervised and (stream_observer is not None or poll_progress is not None or inactivity_timeout is not None) and timeout is not None:
        deadline = _wait_deadline(timeout, deadline)
    if deadline is not None:
        if supervised:
            raise ValueError('Supervised processes require their original stop owner, not an ordinary deadline')
        if timeout is not None:
            deadline = min(deadline, time.monotonic() + timeout)
    def should_stop():
        signalled = supervised and _cancel_requested
        if payload_executable is not None:
            # Consult the original gated owner even when its supervisor already received a signal.
            requested = stop_requested is not None and stop_requested()
            return signalled or requested
        return signalled or (stop_requested is not None and stop_requested())
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    (output / "stdin.txt").write_text(stdin, encoding="utf-8", newline="\n")
    if os.name == "nt":
        if supervised or lock_fd is not None:
            raise ValueError("Supervised reference execution requires Linux; use WSL2")
        argv = [resolve_program(argv[0], cwd), *argv[1:]]
    if command_record is not None:
        command_record.write_text(json.dumps(argv), encoding="utf-8", newline="\n")
    if os.name == "nt":
        return _run_windows(argv, cwd, output, timeout, stdin, env, deadline, stop_requested,
                            inactivity_timeout=inactivity_timeout, stream_observer=stream_observer, poll_progress=poll_progress)
    status = "succeeded"
    inactivity_expired = False
    if supervised:
        _adopt_children()
    owner = identity(os.getpid()) if record_lifecycle else None
    model = None
    leader_stamp = None
    direct_child_start = None
    payload_exec_at = None
    payload_exec_boottime = None
    stopped_at_cleanup = None

    def observe_payload_exec():
        nonlocal payload_exec_at, payload_exec_boottime
        if payload_executable is None or payload_exec_at is not None or model is None:
            return
        try:
            executable = Path(f'/proc/{model["pid"]}/exe').stat()
            if (executable.st_dev, executable.st_ino) != payload_executable or identity(model['pid']) != model:
                return
        except (OSError, ValueError):
            return
        payload_exec_at = time.monotonic_ns()
        with suppress(AttributeError, OSError):
            payload_exec_boottime = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        if on_start is None:
            raise RuntimeError("Payload start callback is required")
        on_start(model)

    with ((output / "stdout.txt").open("w", encoding="utf-8") as stdout,
          (output / "stderr.txt").open("w", encoding="utf-8") as stderr,
          (output / "stdin.txt").open("rb") as recorded_input):
        tailer = _open_tailer(output, stdout, stderr, stream_observer)
        process = None
        subreaper_control_w: int | None = None
        subreaper_cleanup_r: int | None = None
        subreaper_payload_pid: int | None = None
        subreaper_payload_stamp: dict | None = None
        subreaper_payload_start: dict | None = None
        subreaper_cleanup_confirmed: bool | None = None
        subreaper_reported_rc: int | None = None
        leader_recorded = False
        use_linux_subreaper = sys.platform == "linux" and not supervised and _linux_subreaper
        run_deadline = None if supervised else _wait_deadline(timeout, deadline)
        inactivity_startup_deadline = None if (supervised or inactivity_timeout is None) else time.monotonic() + inactivity_timeout
        if run_deadline is not None and inactivity_startup_deadline is not None:
            startup_deadline: float | None = min(run_deadline, inactivity_startup_deadline)
            startup_inactivity_binding = inactivity_startup_deadline <= run_deadline
        elif run_deadline is not None:
            startup_deadline = run_deadline
            startup_inactivity_binding = False
        else:
            startup_deadline = inactivity_startup_deadline
            startup_inactivity_binding = inactivity_startup_deadline is not None

        def _persist_subreaper_leader(wrapper_pid: int, verified_stamp: dict[str, Any] | None) -> None:
            nonlocal leader_stamp, leader_recorded
            if verified_stamp is None:
                leader_stamp = None
                if record_leader:
                    raise OSError("Unable to verify subreaper wrapper identity before payload launch")
                return
            leader_stamp = verified_stamp
            if record_leader and not leader_recorded:
                _write_lifecycle_record(output, 'process-leader.json', {
                    'schema_version': 1, 'kind': 'unsupervised-process-leader',
                    'leader': leader_stamp, 'pgid': wrapper_pid, 'subreaper': True,
                })
                leader_recorded = True

        def _record_subreaper_abort_exit(wrapper_pid: int, confirmed: bool, reported_exit: int | None) -> None:
            if record_leader and leader_recorded and leader_stamp is not None:
                with suppress(OSError):
                    _write_lifecycle_record(output, 'process-exited.json', {
                        'schema_version': 1, 'kind': 'unsupervised-process-exited',
                        'leader': leader_stamp, 'pgid': wrapper_pid, 'returncode': reported_exit,
                        'subtree_cleanup_confirmed': confirmed,
                    })

        try:
            if should_stop():
                status = "cancelled"
            elif (deadline is not None and time.monotonic() >= deadline) or (
                run_deadline is not None and time.monotonic() >= run_deadline
            ):
                status = "timed_out"
            else:
                if use_linux_subreaper:
                    (
                        process,
                        subreaper_control_w,
                        subreaper_cleanup_r,
                        startup_outcome,
                        subreaper_payload_pid,
                        subreaper_payload_stamp,
                        subreaper_payload_start,
                    ) = _spawn_linux_subreaper(
                        argv, cwd, env,
                        stdin_handle=recorded_input if stdio_exchange is None else subprocess.PIPE,
                        stdout_handle=stdout if stdio_exchange is None else subprocess.PIPE,
                        stderr_handle=stderr,
                        lock_fd=lock_fd, deadline=startup_deadline,
                        should_stop=should_stop,
                        on_wrapper_ready=_persist_subreaper_leader,
                        on_abort_cleanup=_record_subreaper_abort_exit,
                        exit_record_path=os.path.abspath(output / 'process-exited.json') if record_leader else None,
                    )
                else:
                    startup_outcome = "ok"
                    process = subprocess.Popen(
                        argv, cwd=cwd, env=env,
                        stdin=recorded_input if stdio_exchange is None else subprocess.PIPE,
                        stdout=stdout if stdio_exchange is None else subprocess.PIPE, stderr=stderr,
                        text=True, start_new_session=not supervised,
                        pass_fds=() if lock_fd is None else (lock_fd,), encoding="utf-8")
                if startup_outcome == "ok":
                    if record_lifecycle or on_start is not None:
                        model = subreaper_payload_stamp if use_linux_subreaper else _process_stamp(process.pid)
                    elif observe_direct_child_start and not supervised and sys.platform == 'linux':
                        direct_child_start = (
                            subreaper_payload_start
                            if use_linux_subreaper
                            else _observe_direct_child_start(process.pid)
                        )
                    if not supervised and sys.platform == 'linux':
                        if not use_linux_subreaper and direct_child_start is not None and 'process' in direct_child_start:
                            leader_stamp = direct_child_start['process']
                        elif leader_stamp is None:
                            try:
                                leader_stamp = _process_stamp(process.pid)
                            except (OSError, IndexError, ValueError):
                                leader_stamp = None
                        if record_leader and not leader_recorded and leader_stamp is not None:
                            leader_doc: dict[str, Any] = {
                                'schema_version': 1, 'kind': 'unsupervised-process-leader',
                                'leader': leader_stamp, 'pgid': process.pid,
                            }
                            if use_linux_subreaper:
                                leader_doc['subreaper'] = True
                            _write_lifecycle_record(output, 'process-leader.json', leader_doc)
                            leader_recorded = True
                    if tailer is not None:
                        _notify_observer(stream_observer, "on_launch")
                    if on_start is not None and payload_executable is None:
                        if model is None:
                            raise RuntimeError("Process start model is required")
                        on_start(model)
                try:
                    if startup_outcome == "cancelled":
                        status = "cancelled"
                    elif startup_outcome == "timed_out":
                        status = "timed_out"
                        if startup_inactivity_binding:
                            inactivity_expired = True
                    elif startup_outcome == "aborted_unconfirmed":
                        status = "failed"
                    elif stdio_exchange is not None:
                        stdio_exchange(process, stdout)
                    if startup_outcome == "ok" and (
                        supervised or stop_requested is not None or inactivity_timeout is not None
                        or tailer is not None or poll_progress is not None
                    ):
                        # TERM only requests cancellation, including during final cleanup.
                        wait_deadline = None if supervised else run_deadline
                        activity = (None if inactivity_timeout is None
                                    else _InactivityClock(inactivity_timeout, stdout, stderr))
                        poll_step = 0.05 if tailer is not None else 0.2
                        while not should_stop():
                            observe_payload_exec()
                            idle_remaining = _poll_activity(tailer, activity, poll_progress)
                            interval = poll_step if wait_deadline is None else min(poll_step, wait_deadline - time.monotonic())
                            if interval <= 0:
                                status = "timed_out"
                                break
                            if idle_remaining is not None:
                                if idle_remaining <= 0:
                                    status, inactivity_expired = "timed_out", True
                                    break
                                interval = min(interval, idle_remaining)
                            try:
                                process.wait(timeout=interval)
                                if (activity is not None or deadline is not None) and wait_deadline is not None and time.monotonic() >= wait_deadline:
                                    status = "timed_out"
                                break
                            except subprocess.TimeoutExpired:
                                pass
                        if on_supervised_stop is not None and process.poll() is None and should_stop():
                            on_supervised_stop(process.pid)
                    elif startup_outcome == "ok":
                        remaining = None if run_deadline is None else run_deadline - time.monotonic()
                        if remaining is not None and remaining <= 0:
                            status = "timed_out"
                        else:
                            process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    status = "timed_out"
                except KeyboardInterrupt:
                    status = "cancelled"
        finally:
            try:
                try:
                    if process is not None:
                        try:
                            if supervised:
                                if process.poll() is None:
                                    process.kill()
                            elif use_linux_subreaper:
                                cw, cr = subreaper_control_w, subreaper_cleanup_r
                                subreaper_control_w = None
                                subreaper_cleanup_r = None
                                subreaper_cleanup_confirmed = _stop_linux_subreaper(
                                    process,
                                    cw,
                                    cleanup_r=cr,
                                    payload_pid=subreaper_payload_pid,
                                    payload_stamp=subreaper_payload_stamp,
                                )
                                subreaper_reported_rc = pop_linux_subreaper_returncode(process)
                            else:
                                reaped = getattr(process, 'returncode', None) is not None
                                if not (reaped and _leader_pid_recycled(process.pid, leader_stamp)):
                                    grace = (
                                        _GRACEFUL_DESCENDANT_SHUTDOWN_SECONDS
                                        if status == "succeeded" and process.returncode == 0 and not should_stop()
                                        else 0.0
                                    )
                                    _terminate_process_group(process.pid, grace_seconds=grace)
                        except ProcessLookupError:
                            pass
                        try:
                            if use_linux_subreaper and subreaper_cleanup_confirmed is False:
                                with suppress(OSError, subprocess.TimeoutExpired):
                                    process.wait(timeout=1.0)
                            else:
                                process.wait()
                        finally:
                            if subreaper_control_w is not None:
                                with suppress(OSError):
                                    os.close(subreaper_control_w)
                                subreaper_control_w = None
                            if subreaper_cleanup_r is not None:
                                with suppress(OSError):
                                    os.close(subreaper_cleanup_r)
                                subreaper_cleanup_r = None
                            if stdio_exchange is not None:
                                for stream in (process.stdin, process.stdout):
                                    if stream is not None:
                                        with suppress(OSError):
                                            stream.close()
                        if record_leader and not supervised and sys.platform == 'linux' and leader_stamp is not None:
                            with suppress(OSError):
                                reported_exit = subreaper_reported_rc if subreaper_reported_rc is not None else process.returncode
                                exit_record: dict[str, Any] = {
                                    'schema_version': 1, 'kind': 'unsupervised-process-exited',
                                    'leader': leader_stamp, 'pgid': process.pid, 'returncode': reported_exit,
                                }
                                if subreaper_cleanup_confirmed is not None:
                                    exit_record['subtree_cleanup_confirmed'] = subreaper_cleanup_confirmed
                                _write_lifecycle_record(output, 'process-exited.json', exit_record)
                finally:
                    if supervised:
                        grace = (
                            _GRACEFUL_DESCENDANT_SHUTDOWN_SECONDS
                            if status == "succeeded" and process is not None and process.returncode == 0 and not should_stop()
                            else 0.0
                        )
                        grace_waited = _gracefully_reap_children(grace) if grace > 0 else []
                        descendants = [*grace_waited, *_reap_children()]
                        if payload_executable is not None:
                            # Process termination precedes publishing its cleanup receipt, which may outlast a deadline.
                            stopped_at_cleanup = should_stop()
                        if record_lifecycle:
                            _record_cleanup(output, {'schema_version': 1, 'kind': 'supervised-process-cleanup',
                                'owner': owner, 'model': model, 'model_waited': process is not None,
                                'returncode': process.returncode if process is not None else None,
                                'descendants': descendants, 'remaining_children':
                                [str(pid) for pid in _direct_children()]})
                if tailer is not None:
                    tailer.drain()
                    if process is not None:
                        _notify_observer(stream_observer, "on_exit")
            finally:
                if subreaper_control_w is not None:
                    with suppress(OSError):
                        os.close(subreaper_control_w)
                if subreaper_cleanup_r is not None:
                    with suppress(OSError):
                        os.close(subreaper_cleanup_r)
                if tailer is not None:
                    tailer.close()
    code = (
        subreaper_reported_rc
        if subreaper_reported_rc is not None
        else (process.returncode if process is not None else None)
    )
    stopped = should_stop() if stopped_at_cleanup is None else stopped_at_cleanup
    if stopped:
        status = "cancelled"
    if (code or subreaper_cleanup_confirmed is False) and status == "succeeded":
        status = "failed"
    result = {"status": status, "returncode": code, "output": str(output)}
    if subreaper_cleanup_confirmed is False:
        result["subtree_cleanup"] = "unconfirmed"
    if status == "timed_out" and inactivity_expired:
        result["timeout_reason"] = "inactivity"
    if payload_executable is not None and model is not None:
        result['payload_exec'] = {'status': 'observed' if payload_exec_at is not None else 'unverified',
                                  'direct_child': model, 'observed_at_ns': payload_exec_at}
        if payload_exec_boottime is not None:
            result['payload_exec']['observed_boottime_ns'] = payload_exec_boottime
    if direct_child_start is not None:
        result['direct_child_start'] = direct_child_start
    return result


if __name__ == "__main__":
    if os.name != "nt" and getattr(sys, "platform", "") == "linux" and len(sys.argv) == 7 and sys.argv[1] == "--linux-subreaper":
        raise SystemExit(_run_linux_subreaper_main(
            int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]), int(sys.argv[6]),
        ))
    if os.name != "nt" or sys.argv[1:] != ["--windows-child"]:
        raise SystemExit("This entry point is the internal process command gate")
    request = json.load(sys.stdin)
    # Binary input preserves the prompt's exact UTF-8 bytes, including mixed LF/CRLF.
    payload = request["stdin"].encode("utf-8")
    deadline = request["deadline_monotonic"]
    if deadline is not None and time.monotonic() >= deadline:
        raise SystemExit("Windows command deadline expired before admission")
    raise SystemExit(subprocess.run(request["argv"], input=payload).returncode)
