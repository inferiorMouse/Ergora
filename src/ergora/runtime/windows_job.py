"""Windows process lifetime ownership shared by commands and source fetches.

Assign the trusted, gated child before letting it launch a command or use the
network. The controller keeps the only job handle, so its death also stops work.
This is lifecycle management within the current user, not an OS security sandbox.
"""

import ctypes
import subprocess
import sys
import threading
import time
from contextlib import suppress
from typing import Any, ClassVar


class _Limits(ctypes.Structure):
    _fields_: ClassVar = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                ("flags", ctypes.c_uint32), ("minimum", ctypes.c_size_t),
                ("maximum", ctypes.c_size_t), ("active_limit", ctypes.c_uint32),
                ("affinity", ctypes.c_size_t), ("priority", ctypes.c_uint32),
                ("scheduling", ctypes.c_uint32)]


class _ExtendedLimits(ctypes.Structure):
    _fields_: ClassVar = [("basic", _Limits), ("io", ctypes.c_uint64 * 6),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]


class _Accounting(ctypes.Structure):
    _fields_: ClassVar = [("user_time", ctypes.c_int64), ("kernel_time", ctypes.c_int64),
                ("period_user_time", ctypes.c_int64), ("period_kernel_time", ctypes.c_int64),
                ("faults", ctypes.c_uint32), ("total", ctypes.c_uint32),
                ("active", ctypes.c_uint32), ("terminated", ctypes.c_uint32)]


class Job:
    api: Any
    handle: Any

    def __init__(self):
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        self._lock = threading.Lock()
        self._closing = False
        self._closed = False
        self._done = threading.Event()
        self._close_error: BaseException | None = None
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, dword, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32
        signatures = {
            "CreateJobObjectW": ([handle, ctypes.c_wchar_p], handle),
            "SetInformationJobObject": ([handle, ctypes.c_int, handle, dword], boolean),
            "QueryInformationJobObject": ([handle, ctypes.c_int, handle, dword, handle], boolean),
            "OpenProcess": ([dword, boolean, dword], handle),
            "AssignProcessToJobObject": ([handle, handle], boolean),
            "TerminateJobObject": ([handle, ctypes.c_uint], boolean),
            "CloseHandle": ([handle], boolean),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.api, name)
            function.argtypes, function.restype = arguments, result
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.api.CloseHandle(self.handle)
            raise error

    def assign(self, pid: int):
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        with self._lock:
            if self._closing or self._closed:
                raise OSError("Windows job object is already closed")
            process = self.api.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
            if not process:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not self.api.AssignProcessToJobObject(self.handle, process):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                self.api.CloseHandle(process)

    def terminate(self) -> None:
        """Terminate all processes currently assigned to this job without closing the handle."""
        if sys.platform != "win32":
            return
        with self._lock:
            if not self._closing and not self._closed:
                self.api.TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        """Terminate the job tree, wait until empty, and close the job handle idempotently."""
        if sys.platform != "win32":
            return
        self.__exit__(None, None, None)

    def __enter__(self):
        return self

    def _terminate_and_drain(self) -> None:
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        if not self.api.TerminateJobObject(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())
        deadline = time.monotonic() + 10
        while True:
            accounting = _Accounting()
            if not self.api.QueryInformationJobObject(
                self.handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None,
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if not accounting.active:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("Windows job cleanup did not reach an empty process set")
            time.sleep(.01)

    def _begin_close(self) -> bool:
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        with self._lock:
            if self._closed:
                if self._close_error is not None:
                    raise self._close_error
                return False
            if self._closing:
                return False
            self._closing = True
            return True

    def __exit__(self, *exception):
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        if not self._begin_close():
            self._done.wait()
            if self._close_error is not None:
                raise self._close_error
            return
        close_error: BaseException | None = None
        try:
            self._terminate_and_drain()
        except BaseException as error:
            close_error = error
            raise
        finally:
            handle_error: BaseException | None = None
            with self._lock:
                if not self._closed:
                    if not self.api.CloseHandle(self.handle):
                        handle_error = ctypes.WinError(ctypes.get_last_error())
                    self._closed = True
                    self._close_error = close_error or handle_error
                    self._done.set()
            if close_error is None and handle_error is not None:
                raise handle_error


class _ThreadEntry32(ctypes.Structure):
    _fields_: ClassVar = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
    ]


CREATE_SUSPENDED = 0x00000004


def _resume_process_threads(pid: int) -> None:
    """Resume every suspended thread belonging to ``pid`` via public kernel32 Toolhelp APIs."""
    if sys.platform != "win32":
        raise OSError("Windows thread resume requires Windows")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32
    api.CreateToolhelp32Snapshot.argtypes, api.CreateToolhelp32Snapshot.restype = [dword, dword], handle
    api.Thread32First.argtypes, api.Thread32First.restype = [handle, ctypes.c_void_p], boolean
    api.Thread32Next.argtypes, api.Thread32Next.restype = [handle, ctypes.c_void_p], boolean
    api.OpenThread.argtypes, api.OpenThread.restype = [dword, boolean, dword], handle
    api.ResumeThread.argtypes, api.ResumeThread.restype = [handle], dword
    api.CloseHandle.argtypes, api.CloseHandle.restype = [handle], boolean
    invalid_handle = ctypes.c_void_p(-1).value
    snap = api.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if not snap or snap == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())
    resumed = 0
    try:
        entry = _ThreadEntry32()
        entry.dwSize = ctypes.sizeof(_ThreadEntry32)
        ok = api.Thread32First(snap, ctypes.byref(entry))
        while ok:
            if entry.th32OwnerProcessID == pid:
                th = api.OpenThread(0x0002, False, entry.th32ThreadID)  # THREAD_SUSPEND_RESUME
                if not th:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    if api.ResumeThread(th) == 0xFFFFFFFF:
                        raise ctypes.WinError(ctypes.get_last_error())
                    resumed += 1
                finally:
                    api.CloseHandle(th)
            entry.dwSize = ctypes.sizeof(_ThreadEntry32)
            ok = api.Thread32Next(snap, ctypes.byref(entry))
    finally:
        api.CloseHandle(snap)
    if resumed == 0:
        raise OSError(f"Unable to resume suspended Windows process {pid}")


def spawn_in_process_job(popen_factory: Any) -> tuple[Any, Job | None]:
    """Spawn a subprocess suspended on Windows, assign it to a kill-on-close Job before any code runs, then resume."""
    if sys.platform != "win32":
        return popen_factory(0), None
    job = Job()
    proc: Any = None
    try:
        proc = popen_factory(CREATE_SUSPENDED)
        job.assign(proc.pid)
        _resume_process_threads(proc.pid)
        return proc, job
    except BaseException:
        try:
            if proc is not None:
                with suppress(OSError):
                    proc.kill()
                with suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=2.0)
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        with suppress(OSError):
                            stream.close()
        finally:
            with suppress(OSError, TimeoutError):
                job.close()
        raise


class SyncIoCanceller:
    """Thread-safe Windows CancelSynchronousIo handle for unblocking timed-out pipe reads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._api: Any = None
        self._handle: Any = None
        if sys.platform != "win32":
            return
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, dword, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32
        api.GetCurrentThreadId.argtypes, api.GetCurrentThreadId.restype = [], dword
        api.OpenThread.argtypes, api.OpenThread.restype = [dword, boolean, dword], handle
        api.CancelSynchronousIo.argtypes, api.CancelSynchronousIo.restype = [handle], boolean
        api.CloseHandle.argtypes, api.CloseHandle.restype = [handle], boolean
        tid = api.GetCurrentThreadId()
        th = api.OpenThread(0x0001, False, tid)  # THREAD_TERMINATE required by CancelSynchronousIo
        if th:
            self._api = api
            self._handle = th

    def cancel(self) -> None:
        with self._lock:
            if self._api is not None and self._handle:
                self._api.CancelSynchronousIo(self._handle)

    def close(self) -> None:
        with self._lock:
            if self._api is not None and self._handle:
                self._api.CloseHandle(self._handle)
                self._handle = None
