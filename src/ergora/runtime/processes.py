"""Bounded trusted-user commands, with process-group cleanup on timeout."""

import ctypes
import json
import math
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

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
_REAL_SLEEP = time.sleep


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
        record_leader: bool = False) -> dict:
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
        try:
            if should_stop():
                status = "cancelled"
            elif deadline is not None and time.monotonic() >= deadline:
                status = "timed_out"
            else:
                process = subprocess.Popen(
                    argv, cwd=cwd, env=env,
                    stdin=recorded_input if stdio_exchange is None else subprocess.PIPE,
                    stdout=stdout if stdio_exchange is None else subprocess.PIPE, stderr=stderr,
                    text=True, start_new_session=not supervised,
                    pass_fds=() if lock_fd is None else (lock_fd,), encoding="utf-8")
                if record_lifecycle or on_start is not None:
                    model = _process_stamp(process.pid)
                elif observe_direct_child_start and not supervised and sys.platform == 'linux':
                    # The original Popen still owns this child, including an unreaped fast exit.
                    direct_child_start = _observe_direct_child_start(process.pid)
                if not supervised and sys.platform == 'linux':
                    if direct_child_start is not None and 'process' in direct_child_start:
                        leader_stamp = direct_child_start['process']
                    else:
                        try:
                            leader_stamp = _process_stamp(process.pid)
                        except (OSError, IndexError, ValueError):
                            leader_stamp = None
                    if record_leader and leader_stamp is not None:
                        _write_lifecycle_record(output, 'process-leader.json', {
                            'schema_version': 1, 'kind': 'unsupervised-process-leader',
                            'leader': leader_stamp, 'pgid': process.pid,
                        })
                if tailer is not None:
                    _notify_observer(stream_observer, "on_launch")
                if on_start is not None and payload_executable is None:
                    if model is None:
                        raise RuntimeError("Process start model is required")
                    on_start(model)
                try:
                    if stdio_exchange is not None:
                        stdio_exchange(process, stdout)
                    if supervised or stop_requested is not None or inactivity_timeout is not None or tailer is not None or poll_progress is not None:
                        # TERM only requests cancellation, including during final cleanup.
                        wait_deadline = None if supervised else _wait_deadline(timeout, deadline)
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
                    else:
                        remaining = timeout if deadline is None else deadline - time.monotonic()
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
                            process.wait()
                        finally:
                            if stdio_exchange is not None:
                                for stream in (process.stdin, process.stdout):
                                    if stream is not None:
                                        with suppress(OSError):
                                            stream.close()
                        if record_leader and not supervised and sys.platform == 'linux' and leader_stamp is not None:
                            with suppress(OSError):
                                _write_lifecycle_record(output, 'process-exited.json', {
                                    'schema_version': 1, 'kind': 'unsupervised-process-exited',
                                    'leader': leader_stamp, 'pgid': process.pid, 'returncode': process.returncode,
                                })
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
                if tailer is not None:
                    tailer.close()
    code = process.returncode if process is not None else None
    stopped = should_stop() if stopped_at_cleanup is None else stopped_at_cleanup
    if stopped:
        status = "cancelled"
    if code and status == "succeeded":
        status = "failed"
    result = {"status": status, "returncode": code, "output": str(output)}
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
    if os.name != "nt" or sys.argv[1:] != ["--windows-child"]:
        raise SystemExit("This entry point is the Windows command gate")
    request = json.load(sys.stdin)
    # Binary input preserves the prompt's exact UTF-8 bytes, including mixed LF/CRLF.
    payload = request["stdin"].encode("utf-8")
    deadline = request["deadline_monotonic"]
    if deadline is not None and time.monotonic() >= deadline:
        raise SystemExit("Windows command deadline expired before admission")
    raise SystemExit(subprocess.run(request["argv"], input=payload).returncode)
