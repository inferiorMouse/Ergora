"""Observe Linux process generations, signal verified leaders and confirm group exit."""

import ctypes
import errno
import os
import platform
import signal
import socket
import struct
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any


def verify_peer_uid(conn: socket.socket) -> None:
    """Check the kernel-supplied effective UID before exchanging data on a Linux Unix socket."""
    if sys.platform != "linux":
        return
    if not hasattr(socket, "SO_PEERCRED"):
        raise ValueError("Cannot verify Unix socket peer credentials")
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    _pid, uid, _gid = struct.unpack("iII", creds)
    if uid != os.geteuid():
        raise ValueError("Unix socket peer UID differs from current user")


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
        notify_identity(leader_info, sig)
    except (OSError, IndexError, ValueError):
        return False
    return True


def notify_identity(expected: dict, signum: int) -> None:
    """Bind the descriptor before comparing the original process generation."""
    descriptor = open_pidfd(expected['pid'])
    if descriptor is None:
        raise OSError(errno.ENOSYS, 'This runtime has no pidfd_open support')
    try:
        if identity(expected['pid']) != expected:
            raise ValueError('Original process identity changed before local notification')
        send_signal_pidfd(descriptor, signum)
    finally:
        with suppress(OSError):
            os.close(descriptor)


def _leader_pid_recycled(pid: int, original: dict | None) -> bool:
    if original is None:
        return False
    try:
        return observe_process(pid)[1] != original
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
        return {'process': observe_process(pid)[1]}
    except FileNotFoundError as error:
        return {'state': 'missing', 'error': str(error)}
    except OSError as error:
        return {'state': 'unknown', 'error': str(error)}
    except (IndexError, ValueError) as error:
        return {'state': 'invalid', 'error': str(error)}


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
