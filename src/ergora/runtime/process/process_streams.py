"""Bound output observation and inactivity deadlines for supervised commands."""

import os
import stat
import time
from contextlib import suppress
from pathlib import Path
from typing import Any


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
