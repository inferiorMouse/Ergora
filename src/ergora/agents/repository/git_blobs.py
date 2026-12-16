"""Bound blob retention, cold reads and incremental byte-to-line indexes."""

import hashlib
import re
import threading
import time
from array import array
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from ergora.identity import canonical_sha256

_MISSING_BLOB = (
    "Repository materialization is missing pinned Git blobs. For a partial clone, obtain authorization to prefetch "
    "the pinned objects or run `git archive <commit> >/dev/null` before retrying. Lazy fetch is disabled."
)
_PAGE_BYTES = 65_536


_GIT_LRU_MAX_BLOBS = 64
_GIT_LRU_MAX_BYTES = 32 << 20
_SCAN_BYTES = 8 << 20
_GIT_LRU_SINGLE_MAX = _SCAN_BYTES
_GIT_OID_RE = re.compile(r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
_LINE_BREAK_RE = re.compile(rb"\r\n|\n|\r")


class _OversizedGitBlobError(ValueError):
    """Raised when a selected blob exceeds the single-blob zero-copy read ceiling."""


def _git_inventory_sha256(objects: dict[str, tuple[str, int]]) -> str:
    return canonical_sha256([[rel, oid, size] for rel, (oid, size) in sorted(objects.items())])


def _reject_path_collisions(rel_paths: Iterable[str]) -> None:
    files = set(rel_paths)
    for rel in files:
        idx = rel.find("/")
        while idx >= 0:
            if rel[:idx] in files:
                raise ValueError(f"Repository path collision between file and directory: {rel[:idx]}")
            idx = rel.find("/", idx + 1)


def line_break_count(chunk: bytes, next_byte: bytes = b"") -> int:
    breaks = chunk.count(b"\n") + chunk.count(b"\r") - chunk.count(b"\r\n")
    if next_byte == b"\n" and chunk.endswith(b"\r"):
        breaks -= 1
    return breaks


def _nth_break_end(block: bytes, n: int) -> int:
    for index, match in enumerate(_LINE_BREAK_RE.finditer(block), 1):
        if index == n:
            return match.end()
    raise ValueError("Task MCP line index out of range")


@dataclass(frozen=True, slots=True)
class _LineIndex:
    size: int
    line_offsets: array
    total_lines: int

    def memory_bytes(self) -> int:
        return len(self.line_offsets) * self.line_offsets.itemsize + 128

    def line_start_offset(self, line_no: int, read_block: Callable[[int, int], bytes]) -> int:
        if line_no == 1:
            return 0
        needed = line_no - 1
        block_idx = bisect_left(self.line_offsets, needed) - 1
        block_start = block_idx * _PAGE_BYTES
        block = read_block(block_start, min(block_start + _PAGE_BYTES, self.size))
        return block_start + _nth_break_end(block, needed - self.line_offsets[block_idx])

    def line_at_offset(self, byte_offset: int, read_block: Callable[[int, int], bytes]) -> int:
        block_idx = byte_offset // _PAGE_BYTES
        block_start = block_idx * _PAGE_BYTES
        local = byte_offset - block_start
        block = read_block(block_start, min(block_start + _PAGE_BYTES, self.size))
        return 1 + self.line_offsets[block_idx] + line_break_count(block[:local], block[local:local + 1])


class _LineIndexBuilder:
    __slots__ = ("_max_entries", "ends_with_break", "line_offsets", "prev_cr")

    def __init__(self, *, max_entries: int | None = None) -> None:
        self._max_entries = max_entries
        self.line_offsets: array = array("I", [0])
        self.prev_cr = False
        self.ends_with_break = False

    def feed(self, block: bytes) -> None:
        if self.prev_cr and block.startswith(b"\n"):
            self.line_offsets[-1] -= 1
        if self._max_entries is not None and len(self.line_offsets) >= self._max_entries:
            raise ValueError("Task MCP line index exceeds memory bound")
        self.line_offsets.append(self.line_offsets[-1] + line_break_count(block))
        self.prev_cr = block.endswith(b"\r")
        self.ends_with_break = block.endswith((b"\n", b"\r"))

    def finish(self, size: int) -> _LineIndex:
        total_lines = 0 if size == 0 else self.line_offsets[-1] + (0 if self.ends_with_break else 1)
        return _LineIndex(size, self.line_offsets, total_lines)


def _build_line_index(
    size: int,
    read_block: Callable[[int, int], bytes],
    *,
    read_step: int = _PAGE_BYTES,
    max_entries: int | None = None,
) -> _LineIndex:
    builder = _LineIndexBuilder(max_entries=max_entries)
    if read_step == _PAGE_BYTES:
        for offset in range(0, size, _PAGE_BYTES):
            builder.feed(read_block(offset, min(offset + _PAGE_BYTES, size)))
        return builder.finish(size)
    buf = bytearray()
    for offset in range(0, size, read_step):
        buf.extend(read_block(offset, min(offset + read_step, size)))
        while len(buf) >= _PAGE_BYTES:
            builder.feed(bytes(buf[:_PAGE_BYTES]))
            del buf[:_PAGE_BYTES]
    if buf:
        builder.feed(bytes(buf))
    return builder.finish(size)


_GIT_BLOB_READ_TIMEOUT = 30.0


_MAX_LINE_INDEX_ENTRIES = _GIT_LRU_SINGLE_MAX // _PAGE_BYTES + 2


@dataclass(slots=True)
class _CachedBlob:
    data: bytes
    sha256: str | None
    line_index: _LineIndex | None
    weight: int


@dataclass(frozen=True, slots=True)
class _ColdBlobBudget:
    remaining_bytes: int
    remaining_reads: int
    max_scan_bytes: int
    deadline: float | None = None
    allow_timeout_defer: bool = False


class _BlobLRUMixin:
    """Bounded 32 MiB LRU cache with lazy SHA-256 and lazy packed _LineIndex construction."""

    _lock: threading.Lock
    _cache: OrderedDict[str, _CachedBlob]
    _cache_bytes: int
    bytes_read: int

    def _init_cache(self) -> None:
        self._lock = threading.Lock()
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self.bytes_read = 0

    def _evict_for(self, weight: int) -> bool:
        if weight > _GIT_LRU_MAX_BYTES:
            return False
        while self._cache and (len(self._cache) >= _GIT_LRU_MAX_BLOBS or self._cache_bytes + weight > _GIT_LRU_MAX_BYTES):
            _, evicted = self._cache.popitem(last=False)
            self._cache_bytes -= evicted.weight
        return True

    def _put_cached_bytes(self, oid: str, data: bytes) -> None:
        weight = len(data) + 256
        if not self._evict_for(weight):
            return
        self._cache[oid] = _CachedBlob(data=data, sha256=None, line_index=None, weight=weight)
        self._cache_bytes += weight

    def _fetch_verified_blob(self, oid: str, expected_size: int, *, deadline: float | None = None) -> bytes:
        raise NotImplementedError

    def _on_lock_release_locked(self) -> None:
        return

    def read_blob_bytes(self, oid: str, expected_size: int, *, deadline: float | None = None) -> bytes:
        if expected_size > _GIT_LRU_SINGLE_MAX:
            raise ValueError("Git repository file exceeds the bounded read size limit")
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._lock.acquire(timeout=remaining):
                raise ValueError("Git material read timed out")
        else:
            self._lock.acquire()
        try:
            cached = self._cache.get(oid)
            if cached is not None:
                self._cache.move_to_end(oid)
                return cached.data
            if deadline is not None and time.monotonic() >= deadline:
                raise ValueError("Git material read timed out")
            data = self._fetch_verified_blob(oid, expected_size, deadline=deadline)
            self.bytes_read += len(data)
            self._put_cached_bytes(oid, data)
            return data
        finally:
            try:
                self._on_lock_release_locked()
            finally:
                self._lock.release()

    def _acquire_lock(self, deadline: float | None) -> bool:
        if deadline is None:
            self._lock.acquire()
            return True
        remaining = deadline - time.monotonic()
        return remaining > 0 and self._lock.acquire(timeout=remaining)

    def _read_blob_with_budget_locked(
        self, oid: str, expected_size: int, budget: _ColdBlobBudget,
    ) -> tuple[str, bytes | None]:
        cached = self._cache.get(oid)
        if cached is not None:
            self._cache.move_to_end(oid)
            return "hit", cached.data
        if expected_size > budget.max_scan_bytes:
            return "skip", None
        if expected_size > budget.remaining_bytes or budget.remaining_reads <= 0:
            return "defer", None
        if budget.deadline is not None and time.monotonic() >= budget.deadline:
            if budget.allow_timeout_defer:
                return "defer", None
            raise ValueError("Git material read timed out")
        try:
            data = self._fetch_verified_blob(oid, expected_size, deadline=budget.deadline)
        except (ValueError, TimeoutError) as error:
            if budget.allow_timeout_defer and (isinstance(error, TimeoutError) or "timed out" in str(error).lower()):
                return "defer", None
            raise
        self.bytes_read += len(data)
        self._put_cached_bytes(oid, data)
        return "cold", data

    def read_blob_with_budget(
        self,
        oid: str,
        expected_size: int,
        budget: _ColdBlobBudget,
    ) -> tuple[str, bytes | None]:
        """Atomically evaluate LRU membership / cold budget / page wall deadline and fetch verified bytes."""
        if expected_size > _GIT_LRU_SINGLE_MAX:
            raise ValueError("Git repository file exceeds the bounded read size limit")
        if not self._acquire_lock(budget.deadline):
            if budget.allow_timeout_defer:
                return "defer", None
            raise ValueError("Git material read timed out")
        try:
            return self._read_blob_with_budget_locked(oid, expected_size, budget)
        finally:
            try:
                self._on_lock_release_locked()
            finally:
                self._lock.release()

    def read_blob_digest(self, oid: str, expected_size: int) -> tuple[bytes, str]:
        data = self.read_blob_bytes(oid, expected_size)
        with self._lock:
            cached = self._cache.get(oid)
            if cached is not None and cached.sha256 is not None:
                return cached.data, cached.sha256
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            cached = self._cache.get(oid)
            if cached is not None:
                cached.sha256 = digest
        return data, digest

    def line_index_from_bytes(self, oid: str, data: bytes) -> _LineIndex:
        if self._lock.acquire(blocking=False):
            try:
                cached = self._cache.get(oid)
                if cached is not None and cached.line_index is not None:
                    return cached.line_index
            finally:
                self._lock.release()
        line_index = _build_line_index(
            len(data),
            lambda start, end, raw=data: raw[start:end],
            max_entries=_MAX_LINE_INDEX_ENTRIES,
        )
        if self._lock.acquire(blocking=False):
            try:
                cached = self._cache.get(oid)
                if cached is not None:
                    if cached.line_index is not None:
                        return cached.line_index
                    extra = line_index.memory_bytes()
                    if self._cache_bytes + extra <= _GIT_LRU_MAX_BYTES:
                        cached.line_index = line_index
                        cached.weight += extra
                        self._cache_bytes += extra
            finally:
                self._lock.release()
        return line_index

    def read_blob_line_index(self, oid: str, expected_size: int) -> _LineIndex:
        data = self.read_blob_bytes(oid, expected_size)
        return self.line_index_from_bytes(oid, data)
