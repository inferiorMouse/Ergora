"""Bounded grant-first inode comparison for Antigravity's effective Landlock grants."""

import logging
import os
import stat
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import NamedTuple

_Inode = tuple[int, int]
_NFS = frozenset({"nfs", "nfs4"})
_LINK_COUNTS = _NFS | {"ext2", "ext3", "ext4", "xfs", "tmpfs"}
_OVERLAP = "Landlock grant overlaps raw Git metadata or source repository directory"
_LINK = "Landlock grant exposes a hard link to raw Git metadata or source repository directory"
_FAILURE = "Unable to verify hard-link isolation for Landlock grants"


class Mount(NamedTuple):
    device: tuple[int, int]
    root: PurePosixPath
    point: PurePosixPath
    fstype: str


@dataclass(frozen=True)
class Limits:
    max_entries: int = 500_000
    timeout_seconds: float = 30.0
    workers: int | None = None


class _Directory(NamedTuple):
    path: str
    key: _Inode
    root: str
    reliable: bool


@dataclass
class _Batch:
    children: list[_Directory] = field(default_factory=list)
    candidates: list[_Inode] = field(default_factory=list)


class _Mounts:
    def __init__(self, mounts: list[Mount], targets: set[int]) -> None:
        self.targets = targets
        # The last mount at a point is visible. Stacking limits trust at that
        # point without invalidating the rest of the namespace.
        self.by_path = {str(m.point): m for m in mounts}
        self.overmounted = {point for point, count in Counter(m.point for m in mounts).items() if count > 1}
        # Even two bind aliases of one directory may expose different submounts.
        self.ancestors = {str(p) for m in mounts for p in m.point.parents}
        self.complete = "/" in self.by_path and all(m.fstype for m in mounts)
        known = {os.makedev(*m.device) for m in mounts if m.fstype in _LINK_COUNTS}
        self.unknown = {os.makedev(*m.device) for m in mounts if m.fstype not in _LINK_COUNTS}
        self.trusted = self.complete and targets <= known - self.unknown

    def filesystem(self, path: Path) -> Mount | None:
        for point in (path, *path.parents):
            if mount := self.by_path.get(str(point)):
                return mount
        return None

    def reliable(self, mount: Mount | None, dev: int) -> bool:
        # NFS reports POSIX link counts too. Only trust a complete, unstacked
        # mount with the observed device. Bind aliases are checked separately.
        return bool(self.trusted and mount and mount.fstype in _LINK_COUNTS and mount.point not in self.overmounted
                    and dev not in self.unknown and os.makedev(*mount.device) == dev)

    def child(self, parent: _Directory, name: str, key: _Inode) -> _Directory:
        # Inherit the mount only across a verified same-device edge, never across
        # a mount point. This avoids a parent-path search for every directory.
        path = os.path.join(parent.path, name)
        mount = self.by_path.get(path)
        reliable = self.reliable(mount, key[0]) if mount else parent.reliable and key[0] == parent.key[0]
        return _Directory(path, key, parent.root, reliable)


class Scan:
    """The coordinator owns both visited sets and the candidate set. Workers only read them."""

    def __init__(self, mounts: list[Mount], store_inodes: set[_Inode], limits: Limits) -> None:
        self.store_inodes = store_inodes
        self.mounts = _Mounts(mounts, {dev for dev, _ in store_inodes})
        self.limits = limits
        self.workers = 1
        self.candidates: set[_Inode] = set()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.roots: Counter[str] = Counter()
        self.entries = self.lstats = 0
        self.store_walk_activated = False
        self.first_trigger: str | None = None
        self.start = time.monotonic()
        self.deadline = self.start + limits.timeout_seconds

    def _record_trigger(self, path: str) -> None:
        with self.lock:
            if self.first_trigger is None:
                self.first_trigger = path

    def _check(self, root: str, *, entry: bool) -> None:
        # A blocked kernel call cannot be preempted. Recheck between entries and after I/O.
        with self.lock:
            if entry:
                self.entries += 1
                self.roots[root] += 1
            self._budget(root)
            self.lstats += 1

    def _budget(self, root: str) -> None:
        if self.entries > self.limits.max_entries or time.monotonic() >= self.deadline:
            largest = max(self.roots, key=self.roots.__getitem__, default=root)
            reason = "entry limit" if self.entries > self.limits.max_entries else "deadline"
            trigger = f", first trigger {self.first_trigger!r}" if self.store_walk_activated and self.first_trigger else ""
            raise ValueError(
                f"{_FAILURE}: {reason} exceeded after {self.entries} entries, "
                f"largest root {largest!r} ({self.roots[largest]} entries){trigger}. "
                "Reduce the granted tree or use a smaller isolated environment."
            )

    def _candidate(self, info: os.stat_result, reliable: bool) -> bool:
        if (info.st_dev, info.st_ino) in self.store_inodes:
            raise ValueError(_OVERLAP)
        # Unknown grant filesystems still require visiting every directory
        # and nested mount. Once statted, a regular file on a different
        # device cannot match any inode in a complete, known store topology.
        if self.mounts.trusted and info.st_dev not in self.mounts.targets:
            return False
        return not reliable or info.st_nlink != 1

    def _entry(self, directory: _Directory, entry: os.DirEntry[str], batch: _Batch, reliable: bool) -> None:
        self._check(directory.root, entry=True)
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError as error:
            raise ValueError(f"{_FAILURE} at {os.path.join(directory.path, entry.name)}: {error}") from error
        if stat.S_ISDIR(info.st_mode):
            batch.children.append(self.mounts.child(directory, entry.name, (info.st_dev, info.st_ino)))
        elif stat.S_ISREG(info.st_mode):
            key = (info.st_dev, info.st_ino)
            if self.store_walk_activated:
                if key in self.candidates:
                    raise ValueError(_LINK)
            elif self._candidate(info, reliable and info.st_dev == directory.key[0]):
                batch.candidates.append(key)
                self._record_trigger(os.path.join(directory.path, entry.name))

    def _read(self, directory: _Directory) -> _Batch:
        batch = _Batch()
        reliable = directory.reliable and directory.path not in self.mounts.ancestors
        fd = os.open(directory.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != directory.key:
                raise ValueError(f"{_FAILURE}: directory changed during scan")
            with os.scandir(fd) as entries:
                for entry in entries:
                    if self.stop.is_set():
                        break
                    self._entry(directory, entry, batch, reliable)
        finally:
            os.close(fd)
        return batch

    def _roots(self, paths: list[Path]) -> list[_Directory]:
        result = []
        for path in paths:
            root = str(path)
            self._check(root, entry=False)
            try:
                info = path.lstat()
            except OSError as error:
                raise ValueError(f"{_FAILURE} at {path}: {error}") from error
            self._budget(root)
            key = (info.st_dev, info.st_ino)
            reliable = self.mounts.reliable(self.mounts.filesystem(path), info.st_dev)
            if stat.S_ISDIR(info.st_mode):
                result.append(_Directory(root, key, root, reliable))
            elif self.store_walk_activated:
                raise ValueError(f"{_FAILURE}: protected root changed during scan")
            elif stat.S_ISLNK(info.st_mode):
                raise ValueError(f"{_FAILURE}: root changed to a symlink")
            elif stat.S_ISREG(info.st_mode) and self._candidate(info, reliable):
                self.candidates.add(key)
                self._record_trigger(root)
        return result

    def _visit(self, directory: _Directory, seen: set[_Inode]) -> bool:
        path, key, _, reliable = directory
        if not self.store_walk_activated:
            if key in self.store_inodes:
                raise ValueError(_OVERLAP)
            if reliable and key[0] not in self.mounts.targets and path not in self.mounts.ancestors:
                return False
        if not self.mounts.complete or path in self.mounts.ancestors:
            return True
        if key in seen:
            return False
        seen.add(key)
        return True

    def _walk(self, paths: list[Path], pool: ThreadPoolExecutor | None) -> None:
        seen: set[_Inode] = set()
        stack = self._roots(paths)
        pending: dict[Future[_Batch], str] = {}
        while stack or pending:
            while stack and len(pending) < self.workers:
                directory = stack.pop()
                if not self._visit(directory, seen):
                    continue
                if pool is None:
                    self._merge(stack, directory.root, self._read(directory))
                else:
                    pending[pool.submit(self._read, directory)] = directory.root
            if pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    self._merge(stack, pending.pop(future), future.result())

    def _merge(self, stack: list[_Directory], root: str, batch: _Batch) -> None:
        with self.lock:
            self._budget(root)
        if batch.candidates:
            self.candidates.update(batch.candidates)
        stack.extend(batch.children)

    def check(self, grants: list[Path], stores: list[Path]) -> dict[str, int | float | bool]:
        # Cold GPFS-backed NFS benefits from overlapping metadata RPCs. On local
        # devices the synchronization overhead exceeds the cost of the syscalls.
        workers = self.limits.workers
        if workers is None:
            remote = any((m := self.mounts.filesystem(p)) and m.fstype in _NFS for p in grants)
            workers = 16 if remote else 1
        if workers < 1:
            raise ValueError("Landlock walk requires at least one worker")
        self.workers = workers
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="landlock") if workers > 1 else None
        try:
            self._walk(grants, pool)
            if self.candidates:
                self.store_walk_activated = True
                self._walk(stores, pool)
            if grants:
                self._budget(str(grants[0]))
        except OSError as error:
            raise ValueError(f"{_FAILURE}: {error}") from error
        finally:
            self.stop.set()
            if pool:
                pool.shutdown(wait=True, cancel_futures=True)
            stats = dict(entries=self.entries, lstats=self.lstats,
                         elapsed_ms=round((time.monotonic() - self.start) * 1000, 3),
                         store_walk_activated=self.store_walk_activated)
            logging.getLogger(__name__).debug("Landlock hard-link scan %s", stats)
        return stats
