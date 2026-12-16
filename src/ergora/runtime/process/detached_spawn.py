"""Keep the spawning thread alive for detached Linux payloads and reclaim abandoned handoffs."""

import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from ergora.runtime.process import subreaper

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
            subreaper.stop_linux_subreaper_process(proc, cw, cleanup_r=cr, timeout=1.0)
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
        lambda: subreaper.spawn_linux_subreaper_process(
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
