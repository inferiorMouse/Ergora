"""Optional Linux Landlock filesystem isolation and confined acceptance launch.

Pure-stdlib implementation targeting Linux 5.13+ (Landlock ABI v1+) via raw
syscalls. Acceptance adds seccomp and, at ABI 4+, Landlock TCP restrictions.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import hashlib
import json
import os
import platform
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, TypedDict, Unpack

try:
    import resource as _resource
except ImportError:
    _resource = None

ISOLATION_MODES: tuple[str, ...] = (
    "off",
    "advisory",
    "landlock-relaxed",
    "landlock-workspace",
)

# Linux asm-generic Landlock syscall numbers (Linux 5.13+, shared across modern arches).
_SYS_LANDLOCK_CREATE_RULESET = 444
_SYS_LANDLOCK_ADD_RULE = 445
_SYS_LANDLOCK_RESTRICT_SELF = 446
_SUPPORTED_LINUX_ARCHES = frozenset({
    "x86_64",
    "amd64",
    "aarch64",
    "arm64",
    "riscv64",
    "i386",
    "i686",
    "ppc64le",
    "s390x",
})

_PR_SET_PDEATHSIG = 1
_PR_GET_SECCOMP = 21
_PR_SET_SECCOMP = 22
_PR_SET_CHILD_SUBREAPER = 36
_PR_SET_NO_NEW_PRIVS = 38
_SECCOMP_MODE_FILTER = 2
_LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
_LANDLOCK_RULE_PATH_BENEATH = 1
_O_PATH = getattr(os, "O_PATH", 0x200000)

# Linux seccomp-BPF constants (uapi/linux/audit.h, uapi/linux/filter.h, uapi/linux/seccomp.h).
_AUDIT_ARCH_X86_64 = 0xC000003E
_AUDIT_ARCH_AARCH64 = 0xC00000B7
_X32_SYSCALL_BIT = 0x40000000
_SECCOMP_RET_KILL_PROCESS = 0x80000000
_SECCOMP_RET_ERRNO = 0x00050000
_SECCOMP_RET_ALLOW = 0x7FFF0000
_BPF_LD_W_ABS = 0x20
_BPF_JMP_JEQ_K = 0x15
_BPF_JMP_JGE_K = 0x35
_BPF_JMP_JSET_K = 0x45
_BPF_RET_K = 0x06

# Forbidden clone(2) flags: all namespaces (NEWNS/NEWCGROUP/NEWUTS/NEWIPC/NEWUSER/NEWPID/NEWNET/NEWTIME) + PTRACE/UNTRACED.
_CLONE_FORBIDDEN_FLAGS = 0x7E822080
_O_ASYNC_FLAG = 0x2000  # Linux x86_64 and aarch64 FASYNC / O_ASYNC bit
_PF_FORKNOEXEC = 0x00000040  # Linux kernel task->flags bit cleared atomically on execve()
_SECCOMP_ALLOWED_PRCTL_OPS: tuple[int, ...] = (1, 3, 15, 16, 21, 23, 30, 39)
_SECCOMP_ALLOWED_FCNTL_CMDS: tuple[int, ...] = (
    0,     # F_DUPFD
    1,     # F_GETFD
    2,     # F_SETFD
    3,     # F_GETFL
    5,     # F_GETLK
    6,     # F_SETLK
    7,     # F_SETLKW
    36,    # F_OFD_GETLK
    37,    # F_OFD_SETLK
    38,    # F_OFD_SETLKW
    1030,  # F_DUPFD_CLOEXEC
    1031,  # F_SETPIPE_SZ
    1032,  # F_GETPIPE_SZ
)
_FCNTL_F_SETFL = 4
_SECCOMP_ALLOWED_IOCTL_CMDS: tuple[int, ...] = (
    0x5401,  # TCGETS
    0x5413,  # TIOCGWINSZ
    0x541B,  # FIONREAD
    0x5421,  # FIONBIO
    0x5450,  # FIONCLEX
    0x5451,  # FIOCLEX
    0x802C542A,  # TCGETS2
)

# Default-deny Linux uapi syscall allowlists for acceptance confinement (x86_64 and aarch64).
# Verified against uapi/asm/unistd_64.h and uapi/asm-generic/unistd.h (including __NR3264_* on aarch64).
# Excludes all networking, cross-process signaling/tracing, metadata mutation (*chmod/*chown/*xattr*/*utime*),
# namespaces, mounts, SysV IPC, POSIX MQ, keyrings, io_uring, bpf, perf, and watchers.
# fcntl(2) is filtered explicitly by command (denying F_SETOWN/F_SETSIG/F_SETLEASE/F_NOTIFY and O_ASYNC).
_SECCOMP_ALLOW_X86_64: tuple[int, ...] = (
    0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15,
    17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28,
    32, 33, 35, 36, 37, 38, 39, 40,
    57, 58, 59, 60, 61, 63,
    73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89,
    95, 96, 97, 98, 99, 100, 102, 104, 107, 108, 110, 111, 115, 118, 120, 121,
    124, 125, 127, 128, 130, 131, 137, 138, 140, 143, 145, 146, 147, 158, 186,
    201, 202, 204, 213, 217, 218, 219, 221, 228, 229, 230, 231, 232, 233, 247,
    257, 258, 262, 263, 264, 265, 266, 267, 269, 270, 271, 273, 274, 275, 276, 277,
    281, 283, 284, 285, 286, 287, 290, 291, 292, 293, 295, 296, 309, 316, 318,
    322, 326, 327, 328, 332, 334, 436, 437, 439, 441, 449,
)
_SECCOMP_ALLOW_AARCH64: tuple[int, ...] = (
    17, 19, 20, 21, 22, 23, 24, 32, 34, 35, 36, 37, 38,
    43, 44, 45, 46, 47, 48, 49, 50, 56, 57, 59, 61, 62, 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73,
    76, 77, 78, 79, 80, 82, 83, 84, 85, 86, 87, 90, 93, 94, 95, 96, 98, 99, 100, 101, 102, 103,
    113, 114, 115, 120, 121, 123, 124, 125, 126, 128, 132, 133, 134, 135, 136, 137, 139, 141,
    148, 150, 153, 155, 156, 158, 160, 163, 165, 166, 168, 169, 172, 173, 174, 175, 176, 177, 178, 179,
    214, 215, 216, 221, 222, 223, 226, 227, 232, 233, 260, 276, 278, 281, 285, 286, 287,
    291, 293, 436, 437, 439, 441, 449,
)
_SECCOMP_SPECIAL_X86_64: dict[str, int] = {
    "clone": 56, "clone3": 435, "prlimit64": 302, "prctl": 157, "ioctl": 16, "fcntl": 72,
    "truncate": 76, "ftruncate": 77, "creat": 85, "open": 2, "openat": 257,
}
_SECCOMP_SPECIAL_AARCH64: dict[str, int] = {
    "clone": 220, "clone3": 435, "prlimit64": 261, "prctl": 167, "ioctl": 29, "fcntl": 25,
    "truncate": 45, "ftruncate": 46, "openat": 56,
}
_SECCOMP_ARCH_SPEC: dict[str, tuple[int, tuple[int, ...], dict[str, int], bool]] = {
    "x86_64": (_AUDIT_ARCH_X86_64, _SECCOMP_ALLOW_X86_64, _SECCOMP_SPECIAL_X86_64, True),
    "amd64": (_AUDIT_ARCH_X86_64, _SECCOMP_ALLOW_X86_64, _SECCOMP_SPECIAL_X86_64, True),
    "aarch64": (_AUDIT_ARCH_AARCH64, _SECCOMP_ALLOW_AARCH64, _SECCOMP_SPECIAL_AARCH64, False),
    "arm64": (_AUDIT_ARCH_AARCH64, _SECCOMP_ALLOW_AARCH64, _SECCOMP_SPECIAL_AARCH64, False),
}
_ACCEPTANCE_RLIMIT_FSIZE_BYTES = 64 * 1024 * 1024
_ACCEPTANCE_RLIMIT_NOFILE = 256
_ACCEPTANCE_RLIMIT_AS_BYTES = 4 * 1024 * 1024 * 1024
_ACCEPTANCE_DEFAULT_MAX_SCRATCH_BYTES = 128 * 1024 * 1024
_ACCEPTANCE_DEFAULT_MAX_SCRATCH_ENTRIES = 8192
_ACCEPTANCE_DEFAULT_MAX_SCRATCH_DEPTH = 128
_ACCEPTANCE_DEFAULT_MAX_PIDS = 64
_ACCEPTANCE_DEFAULT_MAX_TREE_RSS_BYTES = 4 * 1024 * 1024 * 1024
_TRUSTED_LANDLOCK_FILE = Path(__file__).resolve()


def _discover_trusted_launcher_python() -> str:
    base_exe = getattr(sys, "_base_executable", None) or sys.executable
    for raw in (base_exe, sys.executable):
        if raw:
            with suppress(OSError):
                resolved = Path(raw).resolve()
                if resolved.is_file():
                    return str(resolved)
    return sys.executable


_TRUSTED_LAUNCHER_PYTHON = _discover_trusted_launcher_python()

# Landlock filesystem access rights (uapi/linux/landlock.h).
FS_EXECUTE = 1 << 0
FS_WRITE_FILE = 1 << 1
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
FS_REMOVE_DIR = 1 << 4
FS_REMOVE_FILE = 1 << 5
FS_MAKE_CHAR = 1 << 6
FS_MAKE_DIR = 1 << 7
FS_MAKE_REG = 1 << 8
FS_MAKE_SOCK = 1 << 9
FS_MAKE_FIFO = 1 << 10
FS_MAKE_BLOCK = 1 << 11
FS_MAKE_SYM = 1 << 12
FS_REFER = 1 << 13  # ABI v2+
FS_TRUNCATE = 1 << 14  # ABI v3+

# Landlock ABI v4+ network access rights (uapi/linux/landlock.h).
NET_BIND_TCP = 1 << 0
NET_CONNECT_TCP = 1 << 1
_ABI_V4_NET_MASK = NET_BIND_TCP | NET_CONNECT_TCP

_ABI_V1_FS_MASK = (1 << 13) - 1  # 0x1FFF
_ABI_V2_FS_MASK = (1 << 14) - 1  # 0x3FFF
_ABI_V3_FS_MASK = (1 << 15) - 1  # 0x7FFF

_READ_ONLY_DIR_MASK = FS_EXECUTE | FS_READ_FILE | FS_READ_DIR
_READ_ONLY_FILE_MASK = FS_EXECUTE | FS_READ_FILE
_READ_WRITE_DIR_MASK = _ABI_V3_FS_MASK
_READ_WRITE_FILE_MASK = FS_EXECUTE | FS_READ_FILE | FS_WRITE_FILE | FS_TRUNCATE

_DEFAULT_SYSTEM_READONLY_PATHS: tuple[str, ...] = (
    "/usr",
    "/lib",
    "/lib64",
    "/bin",
    "/sbin",
    "/etc",
    "/proc",
    "/sys",
    "/run",
    "/dev",
)

# Minimal runtime-only roots for isolated acceptance commands (excludes /etc secrets, /proc, /run, /sys, $HOME).
_ACCEPTANCE_MINIMAL_READONLY_PATHS: tuple[str, ...] = (
    "/usr",
    "/lib",
    "/lib64",
    "/bin",
    "/sbin",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/alternatives",
    "/etc/localtime",
    "/dev/null",
    "/dev/zero",
    "/dev/urandom",
    "/dev/random",
)

_DEFAULT_DEVICE_WRITABLE_PATHS: tuple[str, ...] = (
    "/dev/null",
    "/dev/zero",
    "/dev/full",
    "/dev/tty",
    "/dev/urandom",
)

_ACCEPTANCE_DEVICE_WRITABLE_PATHS: tuple[str, ...] = (
    "/dev/null",
    "/dev/zero",
    "/dev/full",
    "/dev/urandom",
)

_DEFAULT_RELAXED_TEMP_PATHS: tuple[str, ...] = (
    "/tmp",
    "/var/tmp",
    "/dev/pts",
)


class _RulesetAttr(ctypes.Structure):
    _fields_ = (("handled_access_fs", ctypes.c_uint64),)


class _RulesetAttrV4(ctypes.Structure):
    _fields_ = (
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
    )


class _PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = (
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
    )


class _SockFprog(ctypes.Structure):
    _fields_ = (
        ("len", ctypes.c_ushort),
        ("filter", ctypes.c_void_p),
    )


@dataclass(frozen=True)
class LandlockProbe:
    supported: bool
    abi_version: int | None
    platform: str
    machine: str
    handled_access_fs: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "supported": self.supported,
            "abi_version": self.abi_version,
            "platform": self.platform,
            "machine": self.machine,
            "handled_access_fs": self.handled_access_fs,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LandlockPolicy:
    mode: str
    workspace: Path | None = None
    writable_paths: tuple[Path, ...] = ()
    readonly_paths: tuple[Path, ...] = ()
    required_paths: tuple[Path, ...] = ()
    network_isolated: bool = False
    restrict_tcp_network: bool = False
    min_abi: int = 1

    def __post_init__(self) -> None:
        if self.mode not in ISOLATION_MODES:
            raise ValueError(f"Unsupported isolation mode {self.mode!r}; choose from {', '.join(ISOLATION_MODES)}")
        if self.network_isolated:
            raise ValueError("Ergora Landlock isolation does not restrict network access; network_isolated must be False")
        if self.mode == "landlock-workspace" and self.workspace is None:
            raise ValueError("landlock-workspace isolation mode requires an explicit workspace path")
        if type(self.min_abi) is not int or self.min_abi < 1:
            raise ValueError("LandlockPolicy min_abi must be a positive integer")
        if self.restrict_tcp_network and self.min_abi < 4:
            raise ValueError("Landlock TCP network restriction requires min_abi >= 4")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": 1,
            "mode": self.mode,
            "workspace": str(self.workspace) if self.workspace is not None else None,
            "writable_paths": [str(path) for path in self.writable_paths],
            "readonly_paths": [str(path) for path in self.readonly_paths],
            "required_paths": [str(path) for path in self.required_paths],
            "network_isolated": False,
        }
        if self.restrict_tcp_network or self.min_abi > 1:
            payload["restrict_tcp_network"] = self.restrict_tcp_network
            payload["min_abi"] = self.min_abi
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> LandlockPolicy:
        if not isinstance(payload, dict):
            raise ValueError("Landlock policy payload must be a JSON object")
        schema_version = payload.get("schema_version", 1)
        if type(schema_version) is not int or schema_version != 1:
            raise ValueError("Unsupported Landlock policy schema_version")
        if payload.get("network_isolated", False) is not False:
            raise ValueError("Landlock policy network_isolated must be False")
        restrict_tcp = payload.get("restrict_tcp_network", False)
        if type(restrict_tcp) is not bool:
            raise ValueError("Landlock policy restrict_tcp_network must be a bool")
        min_abi = payload.get("min_abi", 1)
        if type(min_abi) is not int or min_abi < 1:
            raise ValueError("Landlock policy min_abi must be a positive integer")
        workspace_raw = payload.get("workspace")
        workspace = _validate_path(workspace_raw, label="workspace") if workspace_raw is not None else None
        writable = _dedupe_paths(payload.get("writable_paths", ()), label="writable_paths")
        readonly = _dedupe_paths(payload.get("readonly_paths", ()), label="readonly_paths")
        required = _dedupe_paths(payload.get("required_paths", ()), label="required_paths")
        return cls(
            mode=str(payload.get("mode", "")),
            workspace=workspace,
            writable_paths=writable,
            readonly_paths=readonly,
            required_paths=required,
            network_isolated=False,
            restrict_tcp_network=restrict_tcp,
            min_abi=min_abi,
        )


def _abi_fs_mask(abi_version: int) -> int:
    if abi_version >= 3:
        return _ABI_V3_FS_MASK
    if abi_version == 2:
        return _ABI_V2_FS_MASK
    if abi_version == 1:
        return _ABI_V1_FS_MASK
    return 0


def _load_libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    libc.prctl.restype = ctypes.c_int
    return libc


def probe_landlock() -> LandlockProbe:
    """Probe Linux kernel Landlock LSM availability without mutating process state."""
    machine = platform.machine().lower()
    if sys.platform != "linux":
        return LandlockProbe(False, None, sys.platform, machine, 0, "Landlock LSM is only available on Linux")
    if machine not in _SUPPORTED_LINUX_ARCHES:
        return LandlockProbe(False, None, sys.platform, machine, 0, f"Unsupported Linux architecture {machine!r}")
    try:
        libc = _load_libc()
    except OSError as error:
        return LandlockProbe(False, None, sys.platform, machine, 0, f"Unable to load libc: {error}")
    ctypes.set_errno(0)
    abi = int(
        libc.syscall(
            ctypes.c_long(_SYS_LANDLOCK_CREATE_RULESET),
            ctypes.c_void_p(0),
            ctypes.c_size_t(0),
            ctypes.c_uint32(_LANDLOCK_CREATE_RULESET_VERSION),
        )
    )
    if abi < 1:
        err = ctypes.get_errno()
        detail = os.strerror(err) if err else "Landlock disabled"
        return LandlockProbe(False, None, sys.platform, machine, 0, f"Kernel Landlock unavailable ({detail})")
    return LandlockProbe(True, abi, sys.platform, machine, _abi_fs_mask(abi), f"Linux Landlock ABI v{abi} available")


def _validate_path(raw: str | Path, *, label: str) -> Path:
    if not isinstance(raw, str | Path):
        raise ValueError(f"{label} entries must be filesystem paths")
    text = str(raw).strip()
    if not text or "\0" in text:
        raise ValueError(f"Invalid path in {label}: {raw!r}")
    return Path(text).expanduser().resolve()


def _dedupe_paths(values: Sequence[str | Path], *, label: str) -> tuple[Path, ...]:
    if not isinstance(values, Sequence) or isinstance(values, str | bytes | Path):
        raise ValueError(f"{label} must be a sequence of paths, not a single string")
    ordered: list[Path] = []
    seen: set[Path] = set()
    for item in values:
        resolved = _validate_path(item, label=label)
        if resolved not in seen:
            seen.add(resolved)
            ordered.append(resolved)
    return tuple(ordered)


def _unsafe_broad_roots() -> set[Path]:
    roots = {Path("/"), Path.home().resolve(), Path("/home")}
    for raw in ("/tmp", "/var", "/var/tmp"):
        candidate = Path(raw)
        roots.add(candidate)
        if candidate.exists():
            roots.add(candidate.resolve())
    return roots


def _runtime_readonly_roots() -> list[Path]:
    roots: list[Path] = [Path(item) for item in _DEFAULT_SYSTEM_READONLY_PATHS]
    unsafe = _unsafe_broad_roots()
    for prefix in (sys.base_prefix, sys.prefix):
        if prefix:
            resolved = Path(prefix).resolve()
            if resolved not in unsafe:
                roots.append(resolved)
    exe_root = _safe_toolchain_root(Path(sys.executable).resolve())
    if exe_root not in unsafe:
        roots.append(exe_root)
    return roots


def _safe_toolchain_root(candidate: Path) -> Path:
    parent = candidate.parent
    unsafe_roots = _unsafe_broad_roots()
    if parent.name in {"bin", "sbin", "libexec"} and parent.parent not in unsafe_roots:
        return parent.parent
    if parent not in unsafe_roots:
        return parent
    return candidate


def executable_readonly_roots(
    executable: str | Path,
    *,
    excluded_roots: Sequence[Path] = (),
    search_path: str | None = None,
    allow_relative: bool = True,
) -> tuple[Path, ...]:
    """Resolve minimal read-only toolchain roots needed to exec a binary under Landlock."""
    raw_text = str(executable).strip()
    if not raw_text:
        return ()
    has_sep = (os.sep in raw_text) or (os.altsep is not None and os.altsep in raw_text)
    if has_sep:
        if not os.path.isabs(raw_text) and not allow_relative:
            return ()
        located = raw_text
    else:
        located = shutil.which(raw_text, path=search_path)
    if not located:
        return ()
    link_path = Path(located).expanduser().absolute()
    if not link_path.exists():
        return ()
    excluded = [item.resolve() for item in excluded_roots]
    roots: list[Path] = []
    for candidate in (link_path, link_path.resolve()):
        root = _safe_toolchain_root(candidate)
        if not root.exists():
            continue
        resolved_root = root.resolve()
        if any(resolved_root.is_relative_to(ex) or ex.is_relative_to(resolved_root) for ex in excluded):
            continue
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def build_policy(
    mode: str,
    *,
    workspace: str | Path | None = None,
    extra_writable_paths: Sequence[str | Path] = (),
    extra_readonly_paths: Sequence[str | Path] = (),
    include_system_defaults: bool = True,
) -> LandlockPolicy:
    """Construct a declarative Landlock filesystem policy for the requested isolation mode."""
    if mode not in ISOLATION_MODES:
        raise ValueError(f"Unsupported isolation mode {mode!r}; choose from {', '.join(ISOLATION_MODES)}")
    resolved_workspace = _validate_path(workspace, label="workspace") if workspace is not None else None
    if mode == "landlock-workspace" and resolved_workspace is None:
        raise ValueError("landlock-workspace isolation mode requires an explicit workspace path")

    extra_rw = _dedupe_paths(extra_writable_paths, label="extra_writable_paths")
    extra_ro = _dedupe_paths(extra_readonly_paths, label="extra_readonly_paths")
    required: list[Path] = []
    if resolved_workspace is not None:
        required.append(resolved_workspace)
    required.extend(extra_rw)
    required.extend(extra_ro)

    if mode == "off":
        return LandlockPolicy(
            mode=mode,
            workspace=resolved_workspace,
            writable_paths=extra_rw,
            readonly_paths=extra_ro,
            required_paths=tuple(dict.fromkeys(required)),
            network_isolated=False,
        )

    writable_items: list[str | Path] = []
    if resolved_workspace is not None:
        writable_items.append(resolved_workspace)
    writable_items.extend(extra_rw)
    if include_system_defaults:
        writable_items.extend(Path(item) for item in _DEFAULT_DEVICE_WRITABLE_PATHS if Path(item).exists())
        if mode in ("advisory", "landlock-relaxed"):
            writable_items.extend(Path(item) for item in _DEFAULT_RELAXED_TEMP_PATHS if Path(item).exists())

    readonly_items: list[str | Path] = []
    if include_system_defaults:
        readonly_items.extend(path for path in _runtime_readonly_roots() if path.exists())
    readonly_items.extend(extra_ro)

    writable = _dedupe_paths(writable_items, label="writable_paths")
    writable_set = set(writable)
    readonly = tuple(path for path in _dedupe_paths(readonly_items, label="readonly_paths") if path not in writable_set)
    return LandlockPolicy(
        mode=mode,
        workspace=resolved_workspace,
        writable_paths=writable,
        readonly_paths=readonly,
        required_paths=tuple(dict.fromkeys(required)),
        network_isolated=False,
    )


def _add_path_rule(libc: ctypes.CDLL, ruleset_fd: int, path: Path, *, writable: bool, handled_fs: int) -> bool:
    open_flags = _O_PATH | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
    try:
        path_fd = os.open(path, open_flags)
    except FileNotFoundError:
        return False
    try:
        mode = os.fstat(path_fd).st_mode
        if stat.S_ISLNK(mode):
            raise OSError(errno.ELOOP, f"Refusing symlink in Landlock allowlist: {path}")
        if stat.S_ISDIR(mode):
            access = (_READ_WRITE_DIR_MASK if writable else _READ_ONLY_DIR_MASK) & handled_fs
        else:
            access = (_READ_WRITE_FILE_MASK if writable else _READ_ONLY_FILE_MASK) & handled_fs
        attr = _PathBeneathAttr(allowed_access=access, parent_fd=path_fd)
        ctypes.set_errno(0)
        rc = int(
            libc.syscall(
                ctypes.c_long(_SYS_LANDLOCK_ADD_RULE),
                ctypes.c_int(ruleset_fd),
                ctypes.c_uint32(_LANDLOCK_RULE_PATH_BENEATH),
                ctypes.byref(attr),
                ctypes.c_uint32(0),
            )
        )
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, f"landlock_add_rule failed for {path}: {os.strerror(err)}")
        return True
    finally:
        os.close(path_fd)


def _populate_rules(
    libc: ctypes.CDLL,
    ruleset_fd: int,
    policy: LandlockPolicy,
    required_set: set[Path],
    handled_fs: int,
) -> tuple[list[str], list[str]]:
    added_rw: list[str] = []
    added_ro: list[str] = []
    for paths, writable, bucket in (
        (policy.writable_paths, True, added_rw),
        (policy.readonly_paths, False, added_ro),
    ):
        for path in paths:
            if not _add_path_rule(libc, ruleset_fd, path, writable=writable, handled_fs=handled_fs):
                if path in required_set:
                    raise FileNotFoundError(errno.ENOENT, f"Required Landlock allowlist path disappeared: {path}")
                continue
            bucket.append(str(path))
    return added_rw, added_ro


def _paths_overlap(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def validate_acceptance_launcher_runtime(
    excluded_roots: Sequence[str | Path] = (),
) -> tuple[bool, str | None]:
    """Verify the unconfined acceptance launcher Python, stdlib, and module reside outside excluded roots."""
    try:
        excluded = _dedupe_paths(excluded_roots, label="excluded_roots")
    except ValueError as error:
        return False, f"sandbox_unavailable: invalid excluded root ({error})"
    if not _TRUSTED_LANDLOCK_FILE.is_file():
        return False, "sandbox_unavailable: landlock launcher module file missing"
    launcher_path = Path(_TRUSTED_LAUNCHER_PYTHON)
    if not launcher_path.is_file():
        return False, "sandbox_unavailable: acceptance launcher Python executable missing"
    if not excluded:
        return True, None
    runtime_paths: list[Path] = [
        Path(sys.executable).expanduser().absolute(),
        Path(sys.executable).expanduser().resolve(),
        launcher_path.resolve(),
        _TRUSTED_LANDLOCK_FILE,
        Path(os.__file__).resolve().parent,
    ]
    for prefix in (sys.prefix, sys.base_prefix):
        if prefix:
            with suppress(OSError):
                runtime_paths.append(Path(prefix).resolve())
    for item in runtime_paths:
        for ex in excluded:
            if _paths_overlap(item, ex):
                return (
                    False,
                    f"sandbox_unavailable: acceptance launcher runtime {item} overlaps writable workspace {ex}",
                )
    return True, None


def build_acceptance_policy(
    scratch_dir: str | Path,
    *,
    extra_readonly_paths: Sequence[str | Path] = (),
    excluded_roots: Sequence[str | Path] = (),
    min_abi: int = 4,
    restrict_tcp_network: bool = True,
    read_only: bool = False,
) -> LandlockPolicy:
    """Grant a minimal runtime and explicit inputs. Offline verifiers have no writable paths."""
    resolved_scratch = _validate_path(scratch_dir, label="scratch_dir")
    extra_ro = _dedupe_paths(extra_readonly_paths, label="extra_readonly_paths")
    excluded = _dedupe_paths(excluded_roots, label="excluded_roots")
    writable_items: list[str | Path] = [resolved_scratch]
    writable_items.extend(Path(item) for item in _ACCEPTANCE_DEVICE_WRITABLE_PATHS if Path(item).exists())
    unsafe = _unsafe_broad_roots()
    readonly_items: list[str | Path] = [
        Path(item) for item in _ACCEPTANCE_MINIMAL_READONLY_PATHS if Path(item).exists()
    ]
    for prefix in (sys.base_prefix, sys.prefix):
        if prefix:
            resolved = Path(prefix).resolve()
            if resolved not in unsafe and resolved.exists():
                readonly_items.append(resolved)
    exe_root = _safe_toolchain_root(Path(sys.executable).resolve())
    if exe_root not in unsafe and exe_root.exists():
        readonly_items.append(exe_root)
    readonly_items.extend(extra_ro)
    if read_only:
        writable_items.clear()
        readonly_items.append(resolved_scratch)
    writable = _dedupe_paths(writable_items, label="writable_paths")
    writable_set = set(writable)
    readonly = tuple(path for path in _dedupe_paths(readonly_items, label="readonly_paths") if path not in writable_set)
    for grant in (*writable, *readonly):
        for ex in excluded:
            if _paths_overlap(grant, ex):
                raise ValueError(f"Landlock acceptance grant {grant} overlaps excluded root {ex}")
    required = tuple(dict.fromkeys([resolved_scratch, *extra_ro]))
    return LandlockPolicy(
        mode="landlock-relaxed" if read_only else "landlock-workspace",
        workspace=None if read_only else resolved_scratch,
        writable_paths=writable,
        readonly_paths=readonly,
        required_paths=required,
        network_isolated=False,
        restrict_tcp_network=restrict_tcp_network,
        min_abi=min_abi,
    )


_ABI_MISMATCH_GUIDANCE = (
    "Run `ergora doctor` to inspect kernel execution_capabilities, upgrade the kernel, "
    "or select a compatible isolation/acceptance profile."
)


def _enforce_ruleset(policy: LandlockPolicy, probe: LandlockProbe) -> dict[str, Any]:
    if (probe.abi_version or 0) < policy.min_abi:
        raise RuntimeError(
            f"Requested Landlock policy requires ABI >= {policy.min_abi}, "
            f"but kernel provides ABI v{probe.abi_version}. {_ABI_MISMATCH_GUIDANCE}"
        )
    required_set = set(policy.required_paths)
    if policy.workspace is not None:
        required_set.add(policy.workspace)
        if policy.workspace not in policy.writable_paths:
            raise ValueError(f"LandlockPolicy workspace must be present in writable_paths: {policy.workspace}")
    for req_path in required_set:
        if not req_path.exists():
            raise FileNotFoundError(errno.ENOENT, f"Required Landlock allowlist path does not exist: {req_path}")
    libc = _load_libc()
    handled_fs = probe.handled_access_fs
    handled_net = _ABI_V4_NET_MASK if policy.restrict_tcp_network else 0
    attr: ctypes.Structure = (
        _RulesetAttrV4(handled_access_fs=handled_fs, handled_access_net=handled_net)
        if handled_net
        else _RulesetAttr(handled_access_fs=handled_fs)
    )
    ctypes.set_errno(0)
    ruleset_fd = int(
        libc.syscall(
            ctypes.c_long(_SYS_LANDLOCK_CREATE_RULESET),
            ctypes.byref(attr),
            ctypes.c_size_t(ctypes.sizeof(attr)),
            ctypes.c_uint32(0),
        )
    )
    if ruleset_fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, f"landlock_create_ruleset failed: {os.strerror(err)}")
    try:
        added_rw, added_ro = _populate_rules(libc, ruleset_fd, policy, required_set, handled_fs)
        ctypes.set_errno(0)
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            err = ctypes.get_errno()
            raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)}")
        ctypes.set_errno(0)
        if int(libc.syscall(ctypes.c_long(_SYS_LANDLOCK_RESTRICT_SELF), ctypes.c_int(ruleset_fd), ctypes.c_uint32(0))) != 0:
            err = ctypes.get_errno()
            raise OSError(err, f"landlock_restrict_self failed: {os.strerror(err)}")
    finally:
        os.close(ruleset_fd)
    return {
        "mode": policy.mode,
        "enforced": True,
        "abi_version": probe.abi_version,
        "handled_access_fs": handled_fs,
        "handled_access_net": handled_net,
        "writable_paths": added_rw,
        "readonly_paths": added_ro,
        "network_isolated": False,
        "tcp_network_restricted": bool(handled_net),
    }


@lru_cache(maxsize=4)
def _probe_acceptance_child(min_abi: int, read_only: bool) -> tuple[bool, str | None]:
    """Verify in a disposable -I -B -S isolated child that Landlock ABI >= min_abi and seccomp-BPF install."""
    try:
        with tempfile.TemporaryDirectory(prefix="ergora-ll-probe-") as tmp:
            proc = subprocess.run(
                [
                    _TRUSTED_LAUNCHER_PYTHON,
                    "-I", "-B", "-S",
                    str(_TRUSTED_LANDLOCK_FILE),
                    "--probe-acceptance",
                    "--min-abi",
                    str(min_abi),
                    *(["--read-only"] if read_only else []),
                    "--workspace",
                    tmp,
                ],
                cwd=tempfile.gettempdir(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5.0,
                env={"PATH": "/usr/bin:/bin", "HOME": os.devnull, "PYTHONDONTWRITEBYTECODE": "1"},
            )
    except (OSError, subprocess.SubprocessError) as error:
        return False, f"sandbox_unavailable: acceptance sandbox probe failed to run ({error})"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()[:200]
        return False, f"sandbox_unavailable: acceptance sandbox enforcement probe failed ({detail})"
    return True, None


def _check_acceptance_prerequisites(min_abi: int, excluded_roots: Sequence[str | Path], read_only: bool) -> str | None:
    if type(min_abi) is not int or min_abi < 1 or type(read_only) is not bool:
        return "sandbox_unavailable: invalid acceptance ABI or filter mode"
    if sys.platform != "linux":
        return f"sandbox_unavailable: acceptance_command requires Linux Landlock ABI >= {min_abi} and seccomp-BPF"
    runtime_ok, runtime_err = validate_acceptance_launcher_runtime(excluded_roots)
    if not runtime_ok:
        return runtime_err
    probe = probe_landlock()
    if not probe.supported or (probe.abi_version or 0) < min_abi:
        abi = probe.abi_version if probe.supported else None
        return f"sandbox_unavailable: requires Linux Landlock ABI >= {min_abi} (detected={abi}). {_ABI_MISMATCH_GUIDANCE}"
    machine = platform.machine().lower()
    if machine not in _SECCOMP_ARCH_SPEC:
        return f"sandbox_unavailable: acceptance seccomp-BPF unsupported on architecture {machine!r}"
    if excluded_roots:
        try:
            probe_scratch = Path(tempfile.gettempdir()).resolve() / "ergora-probe-overlap-check"
            build_acceptance_policy(
                probe_scratch,
                excluded_roots=excluded_roots,
                min_abi=min_abi,
                restrict_tcp_network=min_abi >= 4,
                read_only=read_only,
            )
        except ValueError as error:
            return f"sandbox_unavailable: {error}"
    return None


def probe_acceptance_sandbox(
    min_abi: int = 4,
    *,
    excluded_roots: Sequence[str | Path] = (),
    read_only: bool = False,
) -> tuple[bool, str | None]:
    """Install the requested ABI tier and exact seccomp filter in a disposable child."""
    prereq_err = _check_acceptance_prerequisites(min_abi, excluded_roots, read_only)
    if prereq_err is not None:
        return False, prereq_err
    try:
        libc = _load_libc()
    except OSError as error:
        return False, f"sandbox_unavailable: unable to load libc ({error})"
    ctypes.set_errno(0)
    if libc.prctl(_PR_GET_SECCOMP, 0, 0, 0, 0) < 0:
        err = ctypes.get_errno()
        return False, f"sandbox_unavailable: kernel seccomp unavailable ({os.strerror(err) if err else 'unsupported'})"
    return _probe_acceptance_child(min_abi, read_only)


def _bpf_stmt(code: int, k: int) -> bytes:
    return struct.pack("HBBI", code, 0, 0, k)


def _bpf_jump(code: int, k: int, jt: int, jf: int) -> bytes:
    return struct.pack("HBBI", code, jt, jf, k)


def _append_arg_allowlist_rule(
    insns: list[bytes],
    *,
    syscall_nr: int,
    arg_offsets: tuple[int, int],
    allowed_values: tuple[int, ...],
    deny_ret: int,
) -> None:
    low_offset, high_offset = arg_offsets
    count = len(allowed_values)
    insns.extend((
        _bpf_jump(_BPF_JMP_JEQ_K, syscall_nr, 0, 4 + 2 * count),
        _bpf_stmt(_BPF_LD_W_ABS, high_offset),
        _bpf_jump(_BPF_JMP_JEQ_K, 0, 0, 1 + 2 * count),
        _bpf_stmt(_BPF_LD_W_ABS, low_offset),
    ))
    for value in allowed_values:
        insns.append(_bpf_jump(_BPF_JMP_JEQ_K, value, 0, 1))
        insns.append(_bpf_stmt(_BPF_RET_K, _SECCOMP_RET_ALLOW))
    insns.append(_bpf_stmt(_BPF_RET_K, deny_ret))
    insns.append(_bpf_stmt(_BPF_LD_W_ABS, 0))


def _append_fcntl_rule(
    insns: list[bytes],
    *,
    syscall_nr: int,
    deny_ret: int,
) -> None:
    """Allow safe FD/locking fcntl commands and F_SETFL without O_ASYNC; deny F_SETOWN/F_SETSIG/etc."""
    count = len(_SECCOMP_ALLOWED_FCNTL_CMDS)
    insns.extend((
        _bpf_jump(_BPF_JMP_JEQ_K, syscall_nr, 0, 10 + 2 * count),
        _bpf_stmt(_BPF_LD_W_ABS, 28),  # args[1] high 32 bits
        _bpf_jump(_BPF_JMP_JEQ_K, 0, 0, 7 + 2 * count),
        _bpf_stmt(_BPF_LD_W_ABS, 24),  # args[1] low 32 bits (cmd)
    ))
    for cmd in _SECCOMP_ALLOWED_FCNTL_CMDS:
        insns.append(_bpf_jump(_BPF_JMP_JEQ_K, cmd, 0, 1))
        insns.append(_bpf_stmt(_BPF_RET_K, _SECCOMP_RET_ALLOW))
    insns.extend((
        _bpf_jump(_BPF_JMP_JEQ_K, _FCNTL_F_SETFL, 0, 5),
        _bpf_stmt(_BPF_LD_W_ABS, 36),  # args[2] high 32 bits
        _bpf_jump(_BPF_JMP_JEQ_K, 0, 0, 3),
        _bpf_stmt(_BPF_LD_W_ABS, 32),  # args[2] low 32 bits (flags)
        _bpf_jump(_BPF_JMP_JSET_K, _O_ASYNC_FLAG, 1, 0),
        _bpf_stmt(_BPF_RET_K, _SECCOMP_RET_ALLOW),
        _bpf_stmt(_BPF_RET_K, deny_ret),
    ))


def _build_acceptance_seccomp_bpf(machine: str, *, read_only: bool = False) -> tuple[int, bytes]:
    spec = _SECCOMP_ARCH_SPEC.get(machine)
    if spec is None:
        raise RuntimeError(f"Unsupported architecture for acceptance seccomp-BPF: {machine!r}")
    audit_arch, allow_nrs, specials, reject_x32 = spec
    eperm = _SECCOMP_RET_ERRNO | errno.EPERM
    enosys = _SECCOMP_RET_ERRNO | errno.ENOSYS
    enotty = _SECCOMP_RET_ERRNO | errno.ENOTTY
    insns: list[bytes] = [
        _bpf_stmt(_BPF_LD_W_ABS, 4),  # seccomp_data.arch
        _bpf_jump(_BPF_JMP_JEQ_K, audit_arch, 1, 0),
        _bpf_stmt(_BPF_RET_K, _SECCOMP_RET_KILL_PROCESS),
        _bpf_stmt(_BPF_LD_W_ABS, 0),  # seccomp_data.nr
    ]
    if reject_x32:
        insns.append(_bpf_jump(_BPF_JMP_JGE_K, _X32_SYSCALL_BIT, 0, 1))
        insns.append(_bpf_stmt(_BPF_RET_K, eperm))
    # Return ENOSYS on clone3 so glibc/Python fall back to flag-filtered clone(2).
    insns.append(_bpf_jump(_BPF_JMP_JEQ_K, specials["clone3"], 0, 1))
    insns.append(_bpf_stmt(_BPF_RET_K, enosys))
    # Allow clone(2) only with zero high flags and no namespace/ptrace flags.
    insns.extend((
        _bpf_jump(_BPF_JMP_JEQ_K, specials["clone"], 0, 6),
        _bpf_stmt(_BPF_LD_W_ABS, 20),  # args[0] high 32 bits
        _bpf_jump(_BPF_JMP_JEQ_K, 0, 0, 3),
        _bpf_stmt(_BPF_LD_W_ABS, 16),  # args[0] low 32 bits
        _bpf_jump(_BPF_JMP_JSET_K, _CLONE_FORBIDDEN_FLAGS, 1, 0),
        _bpf_stmt(_BPF_RET_K, _SECCOMP_RET_ALLOW),
        _bpf_stmt(_BPF_RET_K, eperm),
        _bpf_stmt(_BPF_LD_W_ABS, 0),
    ))
    # Allow prlimit64 only when targeting self (arg0 == 0).
    insns.extend((
        _bpf_jump(_BPF_JMP_JEQ_K, specials["prlimit64"], 0, 6),
        _bpf_stmt(_BPF_LD_W_ABS, 16),  # args[0] low 32 bits
        _bpf_jump(_BPF_JMP_JEQ_K, 0, 0, 3),
        _bpf_stmt(_BPF_LD_W_ABS, 20),  # args[0] high 32 bits
        _bpf_jump(_BPF_JMP_JEQ_K, 0, 0, 1),
        _bpf_stmt(_BPF_RET_K, _SECCOMP_RET_ALLOW),
        _bpf_stmt(_BPF_RET_K, eperm),
        _bpf_stmt(_BPF_LD_W_ABS, 0),
    ))
    # Allow only safe self-introspection prctl options and non-injecting TTY/FD ioctls.
    _append_arg_allowlist_rule(
        insns,
        syscall_nr=specials["prctl"],
        arg_offsets=(16, 20),
        allowed_values=_SECCOMP_ALLOWED_PRCTL_OPS,
        deny_ret=eperm,
    )
    _append_arg_allowlist_rule(
        insns,
        syscall_nr=specials["ioctl"],
        arg_offsets=(24, 28),
        allowed_values=_SECCOMP_ALLOWED_IOCTL_CMDS,
        deny_ret=enotty,
    )
    _append_fcntl_rule(insns, syscall_nr=specials["fcntl"], deny_ret=eperm)
    if read_only:
        # Before ABI 3 Landlock cannot mediate truncate(2). Also reject
        # O_RDONLY|O_TRUNC and openat2's indirect flags. All socket families
        # are already excluded by the common default-deny allowlist.
        blocked = {specials["truncate"], specials["ftruncate"], specials.get("creat"), 437}
        allow_nrs = tuple(nr for nr in allow_nrs if nr not in blocked)
        for name, offset in (("open", 24), ("openat", 32)):
            if name in specials:
                insns.extend((
                    _bpf_jump(_BPF_JMP_JEQ_K, specials[name], 0, 4),
                    _bpf_stmt(_BPF_LD_W_ABS, offset),
                    _bpf_jump(_BPF_JMP_JSET_K, os.O_TRUNC | os.O_WRONLY | os.O_RDWR | os.O_CREAT, 0, 1),
                    _bpf_stmt(_BPF_RET_K, eperm),
                    _bpf_stmt(_BPF_RET_K, _SECCOMP_RET_ALLOW),
                ))
    for nr in allow_nrs:
        insns.append(_bpf_jump(_BPF_JMP_JEQ_K, nr, 0, 1))
        insns.append(_bpf_stmt(_BPF_RET_K, _SECCOMP_RET_ALLOW))
    insns.append(_bpf_stmt(_BPF_RET_K, eperm))
    return len(insns), b"".join(insns)


def _apply_rlimit_cap(limit_name: str, cap: int) -> None:
    if _resource is None or not hasattr(_resource, limit_name):
        return
    res_id = getattr(_resource, limit_name)
    soft, hard = _resource.getrlimit(res_id)
    new_hard = cap if hard == _resource.RLIM_INFINITY or hard > cap else hard
    new_soft = min(new_hard, cap if soft == _resource.RLIM_INFINITY or soft > cap else soft)
    _resource.setrlimit(res_id, (new_soft, new_hard))


def _proc_status_uid_threads(pid_name: str) -> tuple[int | None, int]:
    owner_uid: int | None = None
    threads = 1
    try:
        with open(f"/proc/{pid_name}/status", encoding="ascii", errors="ignore") as handle:
            for line in handle:
                if line.startswith("Uid:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        owner_uid = int(parts[1])
                elif line.startswith("Threads:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        threads = int(parts[1])
                    if owner_uid is not None:
                        break
    except OSError:
        return None, 0
    return owner_uid, max(1, threads)


def _current_uid_task_count() -> int:
    uid = os.getuid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0
    total = 0
    for name in entries:
        if name.isdigit():
            owner_uid, threads = _proc_status_uid_threads(name)
            if owner_uid == uid:
                total += threads
    return total


def apply_acceptance_rlimits(*, timeout_seconds: int | None = None, max_pids: int | None = None) -> None:
    """Bound payload file size, open descriptors, core dumps, virtual memory, tasks, and CPU time."""
    if _resource is None or sys.platform != "linux":
        return
    _apply_rlimit_cap("RLIMIT_CORE", 0)
    _apply_rlimit_cap("RLIMIT_FSIZE", _ACCEPTANCE_RLIMIT_FSIZE_BYTES)
    _apply_rlimit_cap("RLIMIT_NOFILE", _ACCEPTANCE_RLIMIT_NOFILE)
    _apply_rlimit_cap("RLIMIT_AS", _ACCEPTANCE_RLIMIT_AS_BYTES)
    pid_budget = max(16, int(max_pids)) if max_pids is not None and max_pids > 0 else _ACCEPTANCE_DEFAULT_MAX_PIDS
    cur_tasks = _current_uid_task_count()
    if cur_tasks > 0:
        _apply_rlimit_cap("RLIMIT_NPROC", cur_tasks + max(pid_budget, 32))
    if timeout_seconds is not None and timeout_seconds > 0:
        _apply_rlimit_cap("RLIMIT_CPU", max(10, int(timeout_seconds) + 5))


def apply_acceptance_seccomp(*, read_only: bool = False) -> dict[str, Any]:
    """Install irreversible Linux seccomp-BPF acceptance restrictions blocking same-UID host interference."""
    if sys.platform != "linux":
        raise RuntimeError("Linux seccomp-BPF is only available on Linux")
    machine = platform.machine().lower()
    count, prog_bytes = _build_acceptance_seccomp_bpf(machine, read_only=read_only)
    libc = _load_libc()
    ctypes.set_errno(0)
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)}")
    buf = ctypes.create_string_buffer(prog_bytes, len(prog_bytes))
    fprog = _SockFprog(len=count, filter=ctypes.addressof(buf))
    ctypes.set_errno(0)
    if libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.addressof(fprog), 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_SECCOMP) failed: {os.strerror(err)}")
    return {"enforced": True, "profile": "acceptance", "machine": machine, "instructions": count, "read_only": read_only}


def apply_landlock(policy: LandlockPolicy) -> dict[str, Any]:
    """Apply a LandlockPolicy to the current process (irreversible once enforced)."""
    if policy.mode == "off":
        return {"mode": "off", "enforced": False, "network_isolated": False}
    probe = probe_landlock()
    if policy.mode == "advisory":
        return {
            "mode": "advisory",
            "enforced": False,
            "probe": probe.to_dict(),
            "planned_writable": [str(path) for path in policy.writable_paths],
            "planned_readonly": [str(path) for path in policy.readonly_paths],
            "network_isolated": False,
        }
    if not probe.supported:
        raise RuntimeError(f"Requested {policy.mode} isolation cannot be enforced: {probe.reason}")
    return _enforce_ruleset(policy, probe)


def make_preexec_fn(policy: LandlockPolicy) -> Callable[[], None] | None:
    """Return a child preexec callback for enforcing Landlock, or None when not enforcing."""
    if policy.mode in ("off", "advisory"):
        return None

    def _apply() -> None:
        apply_landlock(policy)

    return _apply


def acceptance_tier(observed_abi: int) -> int:
    """Select TCP controls whenever available for operations authorized on ABI 1+."""
    return 4 if observed_abi >= 4 else 1


def acceptance_controls(observed_abi: int, min_abi: int, writable_grants: int) -> dict[str, Any]:
    """Describe the exact kernel controls for a tier, without probing the inspecting host."""
    if (type(observed_abi) is not int or type(min_abi) is not int or not 1 <= min_abi <= observed_abi
            or type(writable_grants) is not int or writable_grants < 0):
        raise ValueError("Invalid acceptance ABI or writable grant count")
    return {
        "observed_abi": observed_abi,
        "min_abi": min_abi,
        "handled_access_fs": _abi_fs_mask(observed_abi),
        "handled_access_net": _ABI_V4_NET_MASK if min_abi >= 4 else 0,
        "read_only_seccomp": writable_grants == 0,
        "writable_grants": writable_grants,
        "network_enforcement": "landlock_tcp+seccomp" if min_abi >= 4 else "seccomp",
        "effective_isolation": f"landlock_v{min_abi}_seccomp",
    }


def _acceptance_binding(policy: LandlockPolicy, controls: dict) -> str:
    """Bind the launcher's ACK to the parent's exact grants and expected installation."""
    raw = json.dumps([policy.to_dict(), controls], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class SubreaperLimits:
    max_scratch_bytes: int = _ACCEPTANCE_DEFAULT_MAX_SCRATCH_BYTES
    max_pids: int = _ACCEPTANCE_DEFAULT_MAX_PIDS
    max_tree_rss_bytes: int = _ACCEPTANCE_DEFAULT_MAX_TREE_RSS_BYTES
    reap_receipt: Path | None = None


class WrapOptions(TypedDict, total=False):
    python_executable: str | None
    policy_file: Path | None
    chdir: Path | None
    isolated_python: bool
    start_gate_stdin: bool
    seccomp_profile: str | None
    acceptance_controls: dict[str, Any]
    subreaper: bool
    ack_fd: int | None
    timeout_seconds: int | None
    limits: SubreaperLimits | None


def _append_policy_flags(launcher: list[str], policy: LandlockPolicy, policy_file: Path | None) -> None:
    if policy_file is not None:
        launcher.extend(["--policy-json", str(policy_file)])
        return
    launcher.extend(["--mode", policy.mode, "--no-system-defaults"])
    if policy.workspace is not None:
        launcher.extend(["--workspace", str(policy.workspace)])
    for path in policy.writable_paths:
        launcher.extend(["--allow-write", str(path)])
    for path in policy.readonly_paths:
        launcher.extend(["--allow-read", str(path)])


def _append_runtime_flags(launcher: list[str], options: WrapOptions) -> None:
    chdir = options.get("chdir")
    if chdir is not None:
        launcher.extend(["--chdir", str(chdir)])
    if options.get("start_gate_stdin", False):
        launcher.append("--start-gate-stdin")
    seccomp_profile = options.get("seccomp_profile")
    if seccomp_profile is not None:
        launcher.extend(["--seccomp-profile", seccomp_profile])
    if options.get("subreaper", False):
        launcher.append("--subreaper")
    ack_fd = options.get("ack_fd")
    if ack_fd is not None:
        launcher.extend(["--ack-fd", str(ack_fd)])
    timeout_seconds = options.get("timeout_seconds")
    if timeout_seconds is not None:
        launcher.extend(["--timeout-seconds", str(int(timeout_seconds))])
    limits = options.get("limits")
    if limits is not None:
        launcher.extend([
            "--max-scratch-bytes", str(int(limits.max_scratch_bytes)),
            "--max-pids", str(int(limits.max_pids)),
            "--max-tree-rss-bytes", str(int(limits.max_tree_rss_bytes)),
        ])
        if limits.reap_receipt is not None:
            launcher.extend(["--reap-receipt", str(limits.reap_receipt)])


def wrap_command(
    argv: Sequence[str],
    policy: LandlockPolicy,
    **options: Unpack[WrapOptions],
) -> list[str]:
    """Wrap an argv list with the thread-safe execvp Landlock launcher when enforcing."""
    command = list(argv)
    if not command:
        raise ValueError("Cannot wrap an empty command")
    if policy.mode in ("off", "advisory"):
        return command
    python_executable = options.get("python_executable")
    if options.get("isolated_python", False):
        launcher = [python_executable or _TRUSTED_LAUNCHER_PYTHON, "-I", "-B", "-S", str(_TRUSTED_LANDLOCK_FILE)]
    else:
        launcher = [python_executable or sys.executable, "-m", "ergora.runtime.landlock"]
    _append_policy_flags(launcher, policy, options.get("policy_file"))
    _append_runtime_flags(launcher, options)
    if "acceptance_controls" in options:
        launcher.extend(["--acceptance-binding", _acceptance_binding(policy, options["acceptance_controls"])])
    launcher.append("--")
    launcher.extend(command)
    return launcher


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Apply Linux Landlock filesystem rules and exec a command.")
    parser.add_argument("--probe", action="store_true", help="Print kernel Landlock probe JSON and exit.")
    parser.add_argument("--probe-acceptance", action="store_true", help="Verify acceptance Landlock+seccomp install in self and exit.")
    parser.add_argument("--min-abi", type=int, default=4, help="Minimum Landlock ABI version for --probe-acceptance.")
    parser.add_argument("--read-only", action="store_true", help="Probe acceptance without writable grants.")
    parser.add_argument("--acceptance-binding", help="Expected digest of the acceptance policy and controls.")
    parser.add_argument("--policy-json", help="Path to a serialized LandlockPolicy JSON file.")
    parser.add_argument("--mode", choices=ISOLATION_MODES, default="off", help="Isolation mode.")
    parser.add_argument("--workspace", help="Primary writable workspace path.")
    parser.add_argument("--allow-write", action="append", default=[], help="Additional writable path (repeatable).")
    parser.add_argument("--allow-read", action="append", default=[], help="Additional read-only path (repeatable).")
    parser.add_argument("--no-system-defaults", action="store_true", help="Do not append default system/device paths.")
    parser.add_argument("--chdir", help="Directory to chdir into AFTER Landlock enforcement and before exec.")
    parser.add_argument("--start-gate-stdin", action="store_true", help="Wait for 1-byte parent go-ahead on stdin before exec.")
    parser.add_argument("--seccomp-profile", choices=("acceptance",), default=None, help="Optional Linux seccomp-BPF profile.")
    parser.add_argument("--subreaper", action="store_true", help="Supervise payload as Linux PR_SET_CHILD_SUBREAPER until ECHILD.")
    parser.add_argument("--ack-fd", type=int, default=None, help="Optional inheritable pipe fd for post-enforcement exec ACK.")
    parser.add_argument("--timeout-seconds", type=int, default=None, help="Optional wall timeout hint for payload RLIMIT_CPU.")
    parser.add_argument("--max-scratch-bytes", type=int, default=_ACCEPTANCE_DEFAULT_MAX_SCRATCH_BYTES, help="Aggregate scratch byte limit.")
    parser.add_argument("--max-pids", type=int, default=_ACCEPTANCE_DEFAULT_MAX_PIDS, help="Aggregate descendant PID limit.")
    parser.add_argument("--max-tree-rss-bytes", type=int, default=_ACCEPTANCE_DEFAULT_MAX_TREE_RSS_BYTES, help="Aggregate tree RSS byte limit.")
    parser.add_argument("--reap-receipt", default=None, help="Optional path for durable whole-tree ECHILD completion receipt.")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Command to exec (precede with --).")
    return parser


def _policy_from_args(args: argparse.Namespace) -> LandlockPolicy:
    if args.policy_json:
        raw = json.loads(Path(args.policy_json).read_text(encoding="utf-8"))
        return LandlockPolicy.from_dict(raw)
    return build_policy(
        args.mode,
        workspace=args.workspace,
        extra_writable_paths=args.allow_write,
        extra_readonly_paths=args.allow_read,
        include_system_defaults=not args.no_system_defaults,
    )


def _proc_direct_children(pid: int) -> list[int]:
    pids: set[int] = set()
    task_root = Path(f"/proc/{pid}/task")
    try:
        tasks = list(task_root.iterdir())
    except OSError:
        return []
    for entry in tasks:
        try:
            raw = (entry / "children").read_text(encoding="ascii", errors="ignore")
        except OSError:
            continue
        for token in raw.split():
            if token.isdigit():
                pids.add(int(token))
    return sorted(pids)


def _subreaper_descendant_pids(max_visit: int = 2048) -> list[int]:
    root = os.getpid()
    seen: set[int] = set()
    queue: list[int] = _proc_direct_children(root)
    idx = 0
    while idx < len(queue) and len(seen) < max_visit:
        cur = queue[idx]
        idx += 1
        if cur in seen or cur == root:
            continue
        seen.add(cur)
        for child in _proc_direct_children(cur):
            if child not in seen and child != root:
                queue.append(child)
    return sorted(seen)


def _child_executed_execve(pid: int) -> bool:
    """Check Linux /proc/<pid>/stat task->flags for PF_FORKNOEXEC cleared atomically by execve()."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="ignore")
        rparen = raw.rindex(")")
        parts = raw[rparen + 2 :].split()
        flags = int(parts[6])
    except (OSError, ValueError, IndexError):
        return False
    return (flags & _PF_FORKNOEXEC) == 0


def _tree_rss_bytes(pids: Sequence[int]) -> int:
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError):
        page_size = 4096
    total = 0
    for pid in pids:
        try:
            parts = Path(f"/proc/{pid}/statm").read_text(encoding="ascii", errors="ignore").split()
            if len(parts) >= 2 and parts[1].isdigit():
                total += int(parts[1]) * page_size
        except OSError:
            continue
    return total


@dataclass
class _ScratchScanState:
    max_bytes: int
    max_entries: int
    dir_flags: int
    seen_inodes: set[tuple[int, int]]
    stack: list[tuple[int, int]]
    total_bytes: int = 0
    entries: int = 0


def _open_scratch_subdir(cur_fd: int, depth: int, name: str, state: _ScratchScanState) -> bool:
    if depth + 1 > _ACCEPTANCE_DEFAULT_MAX_SCRATCH_DEPTH:
        return True
    try:
        sub_fd = os.open(name, state.dir_flags, dir_fd=cur_fd)
    except FileNotFoundError:
        return False
    except OSError:
        # Fail closed on unreadable owner-created subdirs (e.g. mode 0300) hiding files.
        return True
    state.stack.append((sub_fd, depth + 1))
    return False


def _scan_scratch_dir_entry(cur_fd: int, depth: int, name: str, state: _ScratchScanState) -> bool:
    state.entries += 1
    if state.entries > state.max_entries:
        return True
    try:
        st = os.lstat(name, dir_fd=cur_fd)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISDIR(st.st_mode):
        return _open_scratch_subdir(cur_fd, depth, name, state)
    if stat.S_ISREG(st.st_mode):
        key = (st.st_dev, st.st_ino)
        if key not in state.seen_inodes:
            state.seen_inodes.add(key)
            state.total_bytes += max(st.st_size, getattr(st, "st_blocks", 0) * 512)
            return state.total_bytes > state.max_bytes
    return False


def _scratch_tree_usage_bytes(
    scratch_dir: Path, max_bytes: int, max_entries: int,
) -> tuple[bool, int, set[tuple[int, int]]]:
    """Measure scratch disk usage fail-closed (rejects unreadable owner dirs like 0300 and excessive nesting)."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC
    try:
        root_fd = os.open(scratch_dir, dir_flags)
    except FileNotFoundError:
        return False, 0, set()
    except OSError:
        return True, 0, set()
    state = _ScratchScanState(
        max_bytes=max_bytes,
        max_entries=max_entries,
        dir_flags=dir_flags,
        seen_inodes=set(),
        stack=[(root_fd, 0)],
    )
    try:
        while state.stack:
            cur_fd, depth = state.stack.pop()
            try:
                with os.scandir(cur_fd) as it:
                    for entry in it:
                        if _scan_scratch_dir_entry(cur_fd, depth, entry.name, state):
                            return True, state.total_bytes, state.seen_inodes
            finally:
                with suppress(OSError):
                    os.close(cur_fd)
        return False, state.total_bytes, state.seen_inodes
    finally:
        for leftover_fd, _ in state.stack:
            with suppress(OSError):
                os.close(leftover_fd)


def _unlinked_open_files_exceeded(
    pids: Sequence[int], *, base_bytes: int, seen_inodes: set[tuple[int, int]], max_bytes: int,
) -> bool:
    """Account for unlinked open regular files held by descendants so unlink-while-open cannot bypass scratch quota."""
    total_bytes = base_bytes
    for pid in pids:
        fd_dir = Path(f"/proc/{pid}/fd")
        try:
            fd_entries = list(fd_dir.iterdir())
        except OSError:
            continue
        for entry in fd_entries:
            try:
                st = os.stat(entry)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 0:
                continue
            key = (st.st_dev, st.st_ino)
            if key in seen_inodes:
                continue
            seen_inodes.add(key)
            total_bytes += max(st.st_size, getattr(st, "st_blocks", 0) * 512)
            if total_bytes > max_bytes:
                return True
    return False


def _check_tree_resource_limits(scratch_dir: Path | None, limits: SubreaperLimits) -> str | None:
    descendants = _subreaper_descendant_pids(max_visit=max(limits.max_pids + 8, 128))
    if limits.max_pids > 0 and len(descendants) > limits.max_pids:
        return "max_pids"
    if limits.max_tree_rss_bytes > 0 and descendants and _tree_rss_bytes(descendants) > limits.max_tree_rss_bytes:
        return "max_rss"
    if scratch_dir is not None and limits.max_scratch_bytes > 0:
        exceeded, used_bytes, seen_inodes = _scratch_tree_usage_bytes(
            scratch_dir, limits.max_scratch_bytes, _ACCEPTANCE_DEFAULT_MAX_SCRATCH_ENTRIES,
        )
        if exceeded or _unlinked_open_files_exceeded(
            descendants, base_bytes=used_bytes, seen_inodes=seen_inodes, max_bytes=limits.max_scratch_bytes,
        ):
            return "max_scratch"
    return None


def _signal_subreaper_tree(child_pgid: int, sig: int) -> None:
    if child_pgid > 0:
        with suppress(ProcessLookupError, OSError):
            os.killpg(child_pgid, sig)
    for cpid in _subreaper_descendant_pids():
        with suppress(ProcessLookupError, OSError):
            os.kill(cpid, sig)


def _write_reap_receipt(receipt_path: Path, exit_code: int, limit_reason: str | None) -> None:
    payload = json.dumps(
        {
            "schema_version": 1,
            "reaped": True,
            "supervisor_pid": os.getpid(),
            "exit_code": int(exit_code),
            "limit_reason": limit_reason,
        },
        sort_keys=True,
    ).encode("utf-8")
    parent = receipt_path.parent
    tmp_path = parent / f".reap-{os.getpid()}-{time.monotonic_ns()}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_path, receipt_path)
    dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_CLOEXEC)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _status_to_exit_code(status: int) -> int:
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status)
    return 1


@dataclass(frozen=True)
class _ConfinedLaunchConfig:
    chdir: str | None = None
    seccomp_profile: str | None = None
    acceptance_binding: str | None = None
    ack_fd: int | None = None
    timeout_seconds: int | None = None
    limits: SubreaperLimits | None = None


def _install_confinement(policy: LandlockPolicy, config: _ConfinedLaunchConfig) -> None:
    applied = apply_landlock(policy)
    if config.chdir:
        os.chdir(config.chdir)
    if config.seccomp_profile != "acceptance":
        if config.acceptance_binding is not None:
            raise ValueError("Missing acceptance seccomp profile")
        return
    max_pids = config.limits.max_pids if config.limits is not None else None
    apply_acceptance_rlimits(timeout_seconds=config.timeout_seconds, max_pids=max_pids)
    seccomp = apply_acceptance_seccomp(read_only=not policy.writable_paths)
    controls = acceptance_controls(applied["abi_version"], policy.min_abi, len(policy.writable_paths))
    if (applied.get("enforced") is not True or applied.get("mode") != policy.mode
            or applied.get("handled_access_fs") != controls["handled_access_fs"]
            or applied.get("handled_access_net") != controls["handled_access_net"]
            or applied.get("tcp_network_restricted") is not (policy.min_abi >= 4)
            or applied.get("writable_paths") != list(map(str, policy.writable_paths))
            or applied.get("readonly_paths") != list(map(str, policy.readonly_paths))
            or seccomp.get("enforced") is not True or seccomp.get("profile") != "acceptance"
            or seccomp.get("read_only") is not controls["read_only_seccomp"]
            or (config.acceptance_binding is not None and config.acceptance_binding != _acceptance_binding(policy, controls))):
        raise RuntimeError("Installed acceptance controls differ from the requested policy")


def _exec_confined_payload(
    command: list[str],
    policy: LandlockPolicy,
    config: _ConfinedLaunchConfig,
) -> int:
    if config.ack_fd is not None:
        os.set_inheritable(config.ack_fd, False)
    _install_confinement(policy, config)
    if config.ack_fd is not None:
        os.write(config.ack_fd, b"E")
    try:
        os.execvp(command[0], command)
    except OSError as error:
        if config.ack_fd is not None:
            with suppress(OSError):
                os.write(config.ack_fd, f"X{error.errno or 0}\n".encode("ascii"))
            with suppress(OSError):
                os.close(config.ack_fd)
        sys.stderr.write(f"execvp failed: {error}\n")
        return 127
    return 127


def _try_wait_any_child() -> tuple[int, int] | None:
    try:
        return os.waitpid(-1, os.WNOHANG)
    except InterruptedError:
        return (0, 0)
    except ChildProcessError:
        return None


def _resolve_reap_exit(primary_exit: int | None, limit_reason: str | None, terminated: bool) -> tuple[int, str | None]:
    if limit_reason is not None:
        return 137, limit_reason
    if primary_exit is not None:
        return primary_exit, None
    return (143 if terminated else 126), None


def _reap_subreaper_children(
    child_pid: int,
    terminated_flag: list[bool],
    *,
    scratch_dir: Path | None = None,
    limits: SubreaperLimits | None = None,
) -> tuple[int, str | None]:
    primary_exit: int | None = None
    active_pgid = child_pid
    cleanup_sent = False
    kill_deadline: float | None = None
    limit_reason: str | None = None
    next_limit_check = time.monotonic()
    while True:
        now = time.monotonic()
        if (primary_exit is not None or terminated_flag[0]) and not cleanup_sent:
            _signal_subreaper_tree(active_pgid, signal.SIGTERM)
            cleanup_sent = True
            kill_deadline = now + 0.3
        if limits is not None and limit_reason is None and now >= next_limit_check:
            next_limit_check = now + 0.03
            limit_reason = _check_tree_resource_limits(scratch_dir, limits)
            if limit_reason is not None:
                _signal_subreaper_tree(active_pgid, signal.SIGKILL)
                cleanup_sent = True
                kill_deadline = now + 0.1
        waited = _try_wait_any_child()
        if waited is None:
            break
        reaped_pid, status = waited
        if reaped_pid == 0:
            if kill_deadline is not None and time.monotonic() >= kill_deadline:
                _signal_subreaper_tree(active_pgid, signal.SIGKILL)
                kill_deadline = time.monotonic() + 0.2
            time.sleep(0.01)
            continue
        if reaped_pid == child_pid:
            active_pgid = 0  # Primary child reaped; never call killpg(child_pid) again (PID reuse safety).
            primary_exit = _status_to_exit_code(status)
    return _resolve_reap_exit(primary_exit, limit_reason, terminated_flag[0])


def _read_pipe_bounded(
    fd: int,
    limit: int = 64,
    *,
    terminated_flag: list[bool] | None = None,
    child_pgid: int = 0,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    sent_term = False
    while total < limit:
        if terminated_flag is not None and terminated_flag[0] and not sent_term and child_pgid > 0:
            _signal_subreaper_tree(child_pgid, signal.SIGTERM)
            sent_term = True
        try:
            ready, _, _ = select.select([fd], [], [], 0.05)
        except InterruptedError:
            continue
        except OSError:
            break
        if not ready:
            continue
        try:
            piece = os.read(fd, limit - total)
        except InterruptedError:
            continue
        except OSError:
            break
        if not piece:
            break
        chunks.append(piece)
        total += len(piece)
    return b"".join(chunks)


def _fork_subreaper_child(
    command: list[str],
    policy: LandlockPolicy,
    config: _ConfinedLaunchConfig,
    pipes: tuple[int, int],
    libc: Any,
) -> int:
    inner_r, inner_w = pipes
    parent_pid = os.getpid()
    pid = os.fork()
    if pid != 0:
        return pid
    try:
        os.close(inner_r)
        if config.ack_fd is not None:
            with suppress(OSError):
                os.close(config.ack_fd)
        libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
        if os.getppid() != parent_pid:
            os._exit(126)
        os.setpgid(0, 0)
        child_cfg = _ConfinedLaunchConfig(
            chdir=config.chdir,
            seccomp_profile=config.seccomp_profile,
            acceptance_binding=config.acceptance_binding,
            ack_fd=inner_w,
            timeout_seconds=config.timeout_seconds,
            limits=config.limits,
        )
        os._exit(_exec_confined_payload(command, policy, child_cfg))
    except BaseException as error:
        with suppress(OSError):
            os.close(inner_w)
        with suppress(Exception):
            sys.stderr.write(f"landlock sandbox setup failed: {error}\n")
        os._exit(126)


def _write_subreaper_start_ack(ack_fd: int | None, inner_ack: bytes, exec_confirmed: bool) -> None:
    if ack_fd is None:
        return
    with suppress(OSError):
        if exec_confirmed:
            os.write(ack_fd, b"E\n")
        elif inner_ack == b"E":
            os.write(ack_fd, b"P\n")
        elif inner_ack.startswith(b"EX"):
            os.write(ack_fd, inner_ack.strip() + b"\n")
        else:
            os.write(ack_fd, b"F\n")


def _write_subreaper_finish_ack(ack_fd: int | None, limit_reason: str | None) -> None:
    if ack_fd is None:
        return
    with suppress(OSError):
        if limit_reason:
            os.write(ack_fd, f"L{limit_reason}\n".encode("ascii"))
        os.write(ack_fd, b"R\n")
    with suppress(OSError):
        os.close(ack_fd)


def _run_subreaper(
    command: list[str],
    policy: LandlockPolicy,
    config: _ConfinedLaunchConfig,
) -> int:
    if sys.platform != "linux":
        raise RuntimeError("--subreaper requires Linux PR_SET_CHILD_SUBREAPER")
    libc = _load_libc()
    ctypes.set_errno(0)
    if libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_CHILD_SUBREAPER) failed: {os.strerror(err)}")
    terminated_flag = [False]

    def _on_term(_signum: int, _frame: Any) -> None:
        terminated_flag[0] = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    inner_r, inner_w = os.pipe()
    pid = _fork_subreaper_child(command, policy, config, (inner_r, inner_w), libc)
    with suppress(OSError):
        os.close(inner_w)
    try:
        inner_ack = _read_pipe_bounded(inner_r, 64, terminated_flag=terminated_flag, child_pgid=pid)
    finally:
        with suppress(OSError):
            os.close(inner_r)
    _write_subreaper_start_ack(config.ack_fd, inner_ack, inner_ack == b"E" and _child_executed_execve(pid))
    effective_limits = config.limits if config.limits is not None else SubreaperLimits()
    rc, limit_reason = _reap_subreaper_children(
        pid,
        terminated_flag,
        scratch_dir=policy.workspace,
        limits=effective_limits,
    )
    if effective_limits.reap_receipt is not None:
        with suppress(OSError):
            _write_reap_receipt(effective_limits.reap_receipt, rc, limit_reason)
    _write_subreaper_finish_ack(config.ack_fd, limit_reason)
    return rc


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.probe:
        print(json.dumps(probe_landlock().to_dict(), sort_keys=True))
        return 0
    if args.probe_acceptance:
        scratch = Path(args.workspace) if args.workspace else Path(tempfile.gettempdir())
        policy = build_acceptance_policy(
            scratch,
            min_abi=args.min_abi,
            restrict_tcp_network=args.min_abi >= 4,
            read_only=args.read_only,
        )
        if args.read_only != (not policy.writable_paths) or policy.min_abi != args.min_abi:
            raise ValueError("Probe policy differs from the requested ABI or filter mode")
        _install_confinement(policy, _ConfinedLaunchConfig(seccomp_profile="acceptance", timeout_seconds=10))
        return 0
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("Provide a command to execute after -- (or pass --probe)")
    if args.start_gate_stdin:
        gate = sys.stdin.buffer.read(1)
        if gate != b"G":
            return 126
        devnull = os.open(os.devnull, os.O_RDONLY)
        try:
            os.dup2(devnull, 0)
        finally:
            os.close(devnull)
    policy = _policy_from_args(args)
    limits = SubreaperLimits(
        max_scratch_bytes=int(args.max_scratch_bytes),
        max_pids=int(args.max_pids),
        max_tree_rss_bytes=int(args.max_tree_rss_bytes),
        reap_receipt=Path(args.reap_receipt) if args.reap_receipt else None,
    )
    config = _ConfinedLaunchConfig(
        chdir=args.chdir,
        seccomp_profile=args.seccomp_profile,
        acceptance_binding=args.acceptance_binding,
        ack_fd=args.ack_fd,
        timeout_seconds=args.timeout_seconds,
        limits=limits,
    )
    if args.subreaper:
        return _run_subreaper(command, policy, config)
    return _exec_confined_payload(command, policy, config)


if __name__ == "__main__":
    raise SystemExit(main())
