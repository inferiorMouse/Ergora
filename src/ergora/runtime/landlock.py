"""Optional Linux Landlock LSM filesystem isolation without network restrictions.

Pure-stdlib implementation targeting Linux 5.13+ (Landlock ABI v1+) via raw
syscalls so restricted containers without ``bubblewrap`` or user namespaces can
enforce explicit read/write allowlists while keeping networking unrestricted.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import json
import os
import platform
import shutil
import stat
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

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

_PR_SET_NO_NEW_PRIVS = 38
_LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
_LANDLOCK_RULE_PATH_BENEATH = 1
_O_PATH = getattr(os, "O_PATH", 0x200000)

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

# Minimal runtime-only roots for isolated acceptance commands (excludes /etc secrets, /run, /sys, $HOME).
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
    "/proc/self",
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
    _fields_: ClassVar[Sequence[tuple[str, Any]]] = [("handled_access_fs", ctypes.c_uint64)]


class _RulesetAttrV4(ctypes.Structure):
    _fields_: ClassVar[Sequence[tuple[str, Any]]] = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
    ]


class _PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_: ClassVar[Sequence[tuple[str, Any]]] = [
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
    ]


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


def executable_readonly_roots(executable: str | Path) -> tuple[Path, ...]:
    """Resolve minimal read-only toolchain roots needed to exec a binary under Landlock."""
    raw_text = str(executable).strip()
    if not raw_text:
        return ()
    located = shutil.which(raw_text) if os.sep not in raw_text else raw_text
    if not located:
        return ()
    link_path = Path(located).expanduser().absolute()
    if not link_path.exists():
        return ()
    roots: list[Path] = []
    for candidate in (link_path, link_path.resolve()):
        root = _safe_toolchain_root(candidate)
        if root.exists() and root not in roots:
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


def build_acceptance_policy(
    scratch_dir: str | Path,
    *,
    extra_readonly_paths: Sequence[str | Path] = (),
    min_abi: int = 4,
    restrict_tcp_network: bool = True,
) -> LandlockPolicy:
    """Build a strict acceptance-command Landlock policy (minimal runtime RO, writable scratch, TCP blocked)."""
    resolved_scratch = _validate_path(scratch_dir, label="scratch_dir")
    extra_ro = _dedupe_paths(extra_readonly_paths, label="extra_readonly_paths")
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
    writable = _dedupe_paths(writable_items, label="writable_paths")
    writable_set = set(writable)
    readonly = tuple(path for path in _dedupe_paths(readonly_items, label="readonly_paths") if path not in writable_set)
    required = tuple(dict.fromkeys([resolved_scratch, *extra_ro]))
    return LandlockPolicy(
        mode="landlock-workspace",
        workspace=resolved_scratch,
        writable_paths=writable,
        readonly_paths=readonly,
        required_paths=required,
        network_isolated=False,
        restrict_tcp_network=restrict_tcp_network,
        min_abi=min_abi,
    )


def _enforce_ruleset(policy: LandlockPolicy, probe: LandlockProbe) -> dict[str, Any]:
    if (probe.abi_version or 0) < policy.min_abi:
        raise RuntimeError(
            f"Requested Landlock policy requires ABI >= {policy.min_abi}, "
            f"but kernel provides ABI v{probe.abi_version}"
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


def wrap_command(
    argv: Sequence[str],
    policy: LandlockPolicy,
    *,
    python_executable: str | None = None,
    policy_file: Path | None = None,
    chdir: Path | None = None,
    isolated_python: bool = False,
    start_gate_stdin: bool = False,
) -> list[str]:
    """Wrap an argv list with the thread-safe execvp Landlock launcher when enforcing."""
    command = list(argv)
    if not command:
        raise ValueError("Cannot wrap an empty command")
    if policy.mode in ("off", "advisory"):
        return command
    launcher = [python_executable or sys.executable]
    if isolated_python:
        launcher.append("-I")
    launcher.extend(["-m", "ergora.runtime.landlock"])
    if policy_file is not None:
        launcher.extend(["--policy-json", str(policy_file)])
    else:
        launcher.extend(["--mode", policy.mode, "--no-system-defaults"])
        if policy.workspace is not None:
            launcher.extend(["--workspace", str(policy.workspace)])
        for path in policy.writable_paths:
            launcher.extend(["--allow-write", str(path)])
        for path in policy.readonly_paths:
            launcher.extend(["--allow-read", str(path)])
    if chdir is not None:
        launcher.extend(["--chdir", str(chdir)])
    if start_gate_stdin:
        launcher.append("--start-gate-stdin")
    launcher.append("--")
    launcher.extend(command)
    return launcher


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Apply Linux Landlock filesystem rules and exec a command.")
    parser.add_argument("--probe", action="store_true", help="Print kernel Landlock probe JSON and exit.")
    parser.add_argument("--policy-json", help="Path to a serialized LandlockPolicy JSON file.")
    parser.add_argument("--mode", choices=ISOLATION_MODES, default="off", help="Isolation mode.")
    parser.add_argument("--workspace", help="Primary writable workspace path.")
    parser.add_argument("--allow-write", action="append", default=[], help="Additional writable path (repeatable).")
    parser.add_argument("--allow-read", action="append", default=[], help="Additional read-only path (repeatable).")
    parser.add_argument("--no-system-defaults", action="store_true", help="Do not append default system/device paths.")
    parser.add_argument("--chdir", help="Directory to chdir into AFTER Landlock enforcement and before exec.")
    parser.add_argument("--start-gate-stdin", action="store_true", help="Wait for 1-byte parent go-ahead on stdin before exec.")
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.probe:
        print(json.dumps(probe_landlock().to_dict(), sort_keys=True))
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
    apply_landlock(policy)
    if args.chdir:
        os.chdir(args.chdir)
    os.execvp(command[0], command)
    return 127  # unreachable after successful execvp


if __name__ == "__main__":
    raise SystemExit(main())
