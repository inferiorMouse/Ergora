"""Pluggable read-only multi-cluster resource allocator observation contracts.

Public built-in adapters cover Slurm and Kubernetes. Site-specific or private
cluster adapters load only when explicitly opted in (``include_plugins=True``)
from entry points or POSIX owner-only local plugin files (``0o700``/``0o600``)
so no private infrastructure details enter the core package.
"""

from __future__ import annotations

import errno
import hashlib
import importlib.abc
import importlib.metadata
import importlib.util
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ergora.runtime.gpu._cluster_contract import (
    ClusterAllocator,
    CommandRunner,
    JobReleaseObservation,
    QuotaSnapshot,
    ReleaseVerdict,
)
from ergora.runtime.gpu._cluster_k8s import KubernetesAllocator
from ergora.runtime.gpu._cluster_slurm import SlurmAllocator

__all__ = [
    "PLUGIN_DIR_ENV", "PLUGIN_ENTRY_POINT_GROUP", "PLUGIN_FILES_ENV", "ClusterAllocator",
    "CommandRunner", "JobReleaseObservation", "KubernetesAllocator", "QuotaSnapshot", "ReleaseVerdict",
    "SlurmAllocator", "default_plugin_directory", "discover_allocators",
]

_ALLOCATOR_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

PLUGIN_ENTRY_POINT_GROUP = "ergora.cluster_allocators"
PLUGIN_DIR_ENV = "ERGORA_CLUSTER_ALLOCATOR_PLUGIN_DIR"
PLUGIN_FILES_ENV = "ERGORA_CLUSTER_ALLOCATOR_PLUGINS"


def default_plugin_directory() -> Path:
    override = os.environ.get(PLUGIN_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "ergora-plugins" / "cluster_allocators"


_MAX_PLUGIN_BYTES = 1_048_576


def _is_user_private_group(st_uid: int, st_gid: int, uid: int) -> bool:
    if st_uid != uid or st_gid != os.getegid():
        return False
    import grp
    import pwd

    try:
        user_name = pwd.getpwuid(uid).pw_name
        group = grp.getgrgid(st_gid)
    except KeyError:
        return False
    if group.gr_name != user_name:
        return False
    if any(member != user_name for member in group.gr_mem):
        return False
    return all(entry.pw_uid == uid for entry in pwd.getpwall() if entry.pw_gid == st_gid)


def _validate_ancestors(target: Path, uid: int) -> None:
    current = target.parent
    while True:
        st = os.lstat(current)
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Refusing symlink ancestor in plugin path: {current}")
        if st.st_uid not in (uid, 0):
            raise ValueError(f"Refusing ancestor directory not owned by current user or root: {current}")
        sticky = bool(st.st_mode & stat.S_ISVTX)
        if (st.st_mode & 0o002) and not sticky:
            raise ValueError(f"Refusing world-writable non-sticky ancestor directory: {current}")
        if (st.st_mode & 0o020) and not sticky and not _is_user_private_group(st.st_uid, st.st_gid, uid):
            raise ValueError(f"Refusing group-writable ancestor directory: {current}")
        parent = current.parent
        if parent == current:
            break
        current = parent


def _check_owner_only_stat(abs_path: Path, st: os.stat_result, uid: int, *, expect_dir: bool) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing symlink plugin path: {abs_path}")
    if expect_dir and not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"Expected plugin directory: {abs_path}")
    if not expect_dir and not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Expected regular plugin file: {abs_path}")
    if st.st_uid not in (uid, 0):
        raise ValueError(f"Plugin path {abs_path} is not owned by current user")
    if st.st_mode & 0o077:
        raise ValueError(
            f"Plugin path {abs_path} must be strictly owner-only (0o700 dir / 0o600 file); "
            f"got mode {oct(st.st_mode & 0o777)}"
        )


def _validate_owner_only_path(path: Path, *, expect_dir: bool) -> None:
    if os.name != "posix":
        raise ValueError("Local filesystem allocator plugins require POSIX owner-only permissions")
    uid = os.geteuid()
    abs_path = Path(os.path.abspath(path))
    _validate_ancestors(abs_path, uid)
    _check_owner_only_stat(abs_path, os.lstat(abs_path), uid, expect_dir=expect_dir)


class _VerifiedSourceLoader(importlib.abc.SourceLoader):
    def __init__(self, path: Path, raw_bytes: bytes) -> None:
        self._path = str(path)
        self._raw_bytes = raw_bytes

    def get_filename(self, fullname: str) -> str:
        return self._path

    def get_data(self, path: bytes | str) -> bytes:
        if os.fsdecode(path) != self._path:
            raise OSError(f"Unexpected plugin data path: {path!r}")
        return self._raw_bytes


def _read_verified_plugin_bytes(path: Path) -> tuple[Path, bytes]:
    if os.name != "posix":
        raise ValueError("Local filesystem allocator plugins require POSIX owner-only permissions")
    uid = os.geteuid()
    abs_path = Path(os.path.abspath(path))
    _validate_owner_only_path(abs_path.parent, expect_dir=True)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(abs_path, flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"Refusing symlink plugin path: {abs_path}") from None
        raise
    try:
        _check_owner_only_stat(abs_path, os.fstat(fd), uid, expect_dir=False)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_PLUGIN_BYTES:
                raise ValueError(f"Plugin file exceeds {_MAX_PLUGIN_BYTES} bytes: {abs_path}")
            chunks.append(chunk)
    finally:
        os.close(fd)
    return abs_path, b"".join(chunks)


def _load_plugin_module(path: Path) -> Mapping[str, ClusterAllocator]:
    abs_path, raw_bytes = _read_verified_plugin_bytes(path)
    module_name = f"ergora_local_allocator_plugin_{hashlib.sha256(str(abs_path).encode('utf-8')).hexdigest()[:12]}"
    loader = _VerifiedSourceLoader(abs_path, raw_bytes)
    spec = importlib.util.spec_from_loader(module_name, loader, origin=str(abs_path))
    if spec is None:
        raise ValueError(f"Could not create module loader for plugin: {abs_path}")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    registrar = getattr(module, "register_allocators", None)
    if not callable(registrar):
        raise ValueError(f"Plugin {path.name} must define callable register_allocators()")
    registered = registrar()
    if not isinstance(registered, Mapping):
        raise ValueError(f"Plugin {path.name} register_allocators() must return a mapping")
    return registered


@dataclass
class _AllocatorRegistry:
    allocators: dict[str, ClusterAllocator]
    reserved: frozenset[str] = field(init=False)
    sources: dict[str, str] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.reserved = frozenset(self.allocators)

    def register(self, entries: Mapping[str, Any], source: str) -> None:
        for name, adapter in entries.items():
            if not isinstance(name, str) or not _ALLOCATOR_NAME_RE.fullmatch(name):
                self.errors.append({"source": source, "error": f"Invalid allocator name: {name!r}"})
                continue
            if name in self.reserved:
                self.errors.append({"source": source, "error": f"Plugin cannot override built-in allocator {name!r}"})
                continue
            if not isinstance(adapter, ClusterAllocator):
                self.errors.append({"source": source, "error": f"Allocator {name!r} is not a ClusterAllocator instance"})
                continue
            if name in self.sources:
                self.allocators.pop(name, None)
                self.errors.append({"source": source, "error": f"Duplicate allocator name {name!r}, first registered by {self.sources[name]}"})
                continue
            self.sources[name] = source
            self.allocators[name] = adapter


def _collect_local_plugin_files(
    plugin_dir: Path | None,
    errors: list[dict[str, str]],
) -> list[Path]:
    files: list[Path] = []
    if plugin_dir is None:
        explicit = os.environ.get(PLUGIN_FILES_ENV, "").strip()
        if explicit:
            files.extend(Path(raw.strip()).expanduser() for raw in explicit.split(os.pathsep) if raw.strip())
        target_dir = default_plugin_directory()
    else:
        target_dir = plugin_dir

    if target_dir.exists() or target_dir.is_symlink():
        try:
            _validate_owner_only_path(target_dir, expect_dir=True)
            files.extend(
                sorted(
                    candidate
                    for candidate in target_dir.iterdir()
                    if candidate.suffix == ".py" and not candidate.name.startswith("_")
                )
            )
        except (OSError, ValueError) as error:
            errors.append({"source": str(target_dir), "error": str(error)})
    return files


def discover_allocators(
    *,
    include_plugins: bool = False,
    plugin_dir: Path | None = None,
) -> tuple[dict[str, ClusterAllocator], list[dict[str, str]]]:
    """Return built-in public allocators, plus validated out-of-tree plugins when opted in."""
    allocators: dict[str, ClusterAllocator] = {
        "slurm": SlurmAllocator(),
        "k8s": KubernetesAllocator(),
    }
    if not include_plugins:
        return allocators, []

    registry = _AllocatorRegistry(allocators)
    if plugin_dir is None:
        for entry_point in importlib.metadata.entry_points(group=PLUGIN_ENTRY_POINT_GROUP):
            try:
                loaded = entry_point.load()
                result = loaded() if callable(loaded) else loaded
                mapping = result if isinstance(result, Mapping) else {entry_point.name: result}
                registry.register(mapping, f"entry_point:{entry_point.name}")
            except Exception as error:
                registry.errors.append({"source": f"entry_point:{entry_point.name}", "error": str(error)})

    for plugin_file in _collect_local_plugin_files(plugin_dir, registry.errors):
        try:
            registered = _load_plugin_module(plugin_file)
            registry.register(registered, str(plugin_file))
        except Exception as error:
            registry.errors.append({"source": str(plugin_file), "error": str(error)})

    return allocators, registry.errors
