"""Adopt descendants and reap process groups within a bounded shutdown window."""

import ctypes
import math
import os
import signal
import sys
import time
from contextlib import suppress

from ergora.runtime.process import process_identity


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
        pids = process_identity._direct_children()
        if not pids:
            return waited
        observed = {}
        for pid in pids:
            with suppress(OSError, IndexError, ValueError):
                observed[pid] = process_identity.observe_process(pid)[1]
        remaining = _gracefully_reap_batch(pids, observed, grace_deadline, waited, max_polls)
        if remaining:
            return waited
    return waited


def reap_children() -> list[dict]:
    waited = []
    while True:
        pids = process_identity._direct_children()
        if not pids:
            return waited
        observed = {}
        for pid in pids:
            with suppress(OSError, IndexError, ValueError):
                observed[pid] = process_identity.observe_process(pid)[1]
            with suppress(FileNotFoundError, ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        for pid in pids:
            try:
                actual, status = os.waitpid(pid, 0)
                waited.append({'process': observed.get(pid), 'wait_pid': actual, 'wait_status': status})
            except ChildProcessError:
                waited.append({'process': observed.get(pid), 'wait_pid': None, 'wait_status': None})
