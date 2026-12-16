"""Run bounded commands and persist original launch and cleanup observations."""

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from ergora.runtime.process import process_identity, process_streams, process_tree, subreaper, windows_command

SUPERVISION_SOURCES = (
    Path(__file__), Path(process_identity.__file__), Path(process_tree.__file__), Path(process_streams.__file__),
    Path(subreaper.__file__), Path(__file__).with_name("subreaper_child.py"),
)
_cancel_requested = False


def resolve_program(program: str, cwd: Path) -> str:
    candidate = str(cwd / program) if os.path.dirname(program) and not Path(program).is_absolute() else program
    native = shutil.which(candidate + ".exe") if os.name == "nt" and not Path(candidate).suffix else None
    resolved = native or shutil.which(candidate)
    if resolved is None:
        raise FileNotFoundError(f"Executable not found: {program}")
    if os.name == "nt" and Path(resolved).suffix.lower() in (".bat", ".cmd"):
        raise ValueError("Windows batch launchers are not supported as agent commands; install the native .exe or select an explicit interpreter executable")
    return resolved


def cancel_supervised() -> None:
    """Signal-safe request for the dedicated stage driver; never interrupt its cleanup."""
    global _cancel_requested
    _cancel_requested = True


def reset_supervised_cancel() -> None:
    """Clear the process-wide supervised cancel latch for callers reusing one process."""
    global _cancel_requested
    _cancel_requested = False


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
        deadline = process_streams._wait_deadline(timeout, deadline)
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
        return windows_command._run_windows(argv, cwd, output, timeout, stdin, env, deadline, stop_requested,
                            inactivity_timeout=inactivity_timeout, stream_observer=stream_observer, poll_progress=poll_progress)
    status = "succeeded"
    inactivity_expired = False
    if supervised:
        process_tree.prepare_supervised()
    owner = process_identity.identity(os.getpid()) if record_lifecycle else None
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
            if (executable.st_dev, executable.st_ino) != payload_executable or process_identity.identity(model['pid']) != model:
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
        tailer = process_streams._open_tailer(output, stdout, stderr, stream_observer)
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
        run_deadline = None if supervised else process_streams._wait_deadline(timeout, deadline)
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
                    ) = subreaper.spawn_linux_subreaper_process(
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
                        model = subreaper_payload_stamp if use_linux_subreaper else process_identity.observe_process(process.pid)[1]
                    elif observe_direct_child_start and not supervised and sys.platform == 'linux':
                        direct_child_start = (
                            subreaper_payload_start
                            if use_linux_subreaper
                            else process_identity._observe_direct_child_start(process.pid)
                        )
                    if not supervised and sys.platform == 'linux':
                        if not use_linux_subreaper and direct_child_start is not None and 'process' in direct_child_start:
                            leader_stamp = direct_child_start['process']
                        elif leader_stamp is None:
                            try:
                                leader_stamp = process_identity.observe_process(process.pid)[1]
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
                        process_streams._notify_observer(stream_observer, "on_launch")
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
                                    else process_streams._InactivityClock(inactivity_timeout, stdout, stderr))
                        poll_step = 0.05 if tailer is not None else 0.2
                        while not should_stop():
                            observe_payload_exec()
                            idle_remaining = process_streams._poll_activity(tailer, activity, poll_progress)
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
                                subreaper_cleanup_confirmed = subreaper.stop_linux_subreaper_process(
                                    process,
                                    cw,
                                    cleanup_r=cr,
                                    payload_pid=subreaper_payload_pid,
                                    payload_stamp=subreaper_payload_stamp,
                                )
                                subreaper_reported_rc = subreaper.pop_linux_subreaper_returncode(process)
                            else:
                                reaped = getattr(process, 'returncode', None) is not None
                                if not (reaped and process_identity._leader_pid_recycled(process.pid, leader_stamp)):
                                    grace = (
                                        process_tree._GRACEFUL_DESCENDANT_SHUTDOWN_SECONDS
                                        if status == "succeeded" and process.returncode == 0 and not should_stop()
                                        else 0.0
                                    )
                                    process_tree._terminate_process_group(process.pid, grace_seconds=grace)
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
                            process_tree._GRACEFUL_DESCENDANT_SHUTDOWN_SECONDS
                            if status == "succeeded" and process is not None and process.returncode == 0 and not should_stop()
                            else 0.0
                        )
                        grace_waited = process_tree._gracefully_reap_children(grace) if grace > 0 else []
                        descendants = [*grace_waited, *process_tree.reap_children()]
                        if payload_executable is not None:
                            # Process termination precedes publishing its cleanup receipt, which may outlast a deadline.
                            stopped_at_cleanup = should_stop()
                        if record_lifecycle:
                            _write_lifecycle_record(output, 'process-cleanup.json', {'schema_version': 1, 'kind': 'supervised-process-cleanup',
                                'owner': owner, 'model': model, 'model_waited': process is not None,
                                'returncode': process.returncode if process is not None else None,
                                'descendants': descendants, 'remaining_children':
                                [str(pid) for pid in process_identity._direct_children()]})
                if tailer is not None:
                    tailer.drain()
                    if process is not None:
                        process_streams._notify_observer(stream_observer, "on_exit")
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
