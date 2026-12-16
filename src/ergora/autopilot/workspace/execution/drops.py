"""Bounded discovery, prioritization and race-safe sampling of dropped evidence."""

from __future__ import annotations

import heapq
import os
import re
import stat
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.storage.assets import fixed_file, is_link, pinned_directory

MAX_EVIDENCE_FILES = 64
MAX_SINGLE_EVIDENCE_BYTES = 1 * 1024 * 1024
_EVIDENCE_HEAD_BYTES = 256 * 1024
_EVIDENCE_TAIL_BYTES = 512 * 1024
_SMALL_RECEIPT_MAX_BYTES = 64 * 1024
_BULK_EVIDENCE_MIN_BYTES = 256 * 1024
_MAX_WALK_ENTRIES = 2_048
_MAX_ENTRIES_PER_DIR = 128
_LOW_PRIORITY_EVIDENCE_EXTS = frozenset({
    ".py", ".sh", ".bash", ".zsh", ".rc", ".ps1", ".bat", ".cmd",
    ".status", ".exit", ".pid", ".bin", ".npy", ".npz", ".pt", ".pth",
    ".ckpt", ".pkl", ".gz", ".tar", ".zip", ".xz", ".zst",
})
_TEXT_EVIDENCE_EXTS = frozenset({
    ".log", ".txt", ".md", ".json", ".jsonl", ".csv", ".tsv",
    ".out", ".err", ".patch", ".diff", ".yaml", ".yml", ".xml",
})
_TIER0_EVIDENCE_TOKENS = frozenset({
    "receipt", "receipts", "job", "jobs", "terminal", "parity",
    "bench", "benchmark", "benchmarks", "test", "tests", "pytest", "unittest",
    "memory", "mem", "oom", "oracle", "metric", "metrics",
    "summary", "report", "result", "results", "verify", "verified", "verification",
    "baseline", "eval", "throughput", "latency", "mfu", "tps", "loss", "accuracy",
    "check", "checks", "audit", "compare", "comparison", "delta",
})
_EVIDENCE_TOKEN_RE = re.compile(r"[a-z0-9]+")


def create_round_evidence_dir(
    run_dir: Path, round_num: int, agent_run_id: str, *, exclusive: bool = True,
) -> tuple[Path, dict[str, Any]]:
    """Create an attempt-exclusive drop directory and bind its identity from its pinned descriptor."""
    if ws_identity._RUN_ID_RE.fullmatch(agent_run_id) is None:
        raise ValueError(f"Invalid agent run ID for evidence drop directory: {agent_run_id!r}")
    root = run_dir / "workspace-evidence"
    ws_identity._ensure_safe_dir(root)
    target = root / f"r{round_num:04d}-{agent_run_id}"
    if os.path.lexists(target) and is_link(target):
        raise ValueError(f"Refusing symlink evidence directory: {target}")
    target.mkdir(mode=0o700, exist_ok=not exclusive)
    resolved = target.resolve()
    ident: dict[str, Any] = {"path": str(resolved)}
    with pinned_directory(resolved) as fd:
        if os.name == "posix" and fd is not None:
            os.fchmod(fd, 0o700)
            st = os.fstat(fd)
            ident["st_dev"] = st.st_dev
            ident["st_ino"] = st.st_ino
    return resolved, ident


def round_evidence_dir(run_dir: Path, round_num: int, agent_run_id: str, *, exclusive: bool = True) -> Path:
    """Create and return an attempt-exclusive evidence drop directory outside the git workspace."""
    path, _ = create_round_evidence_dir(run_dir, round_num, agent_run_id, exclusive=exclusive)
    return path


_MAX_CARRY_FORWARD_BYTES = 8 * 1024 * 1024


def _verify_drop_dir_identity(resolved: Path, root_fd: int | None, expected: dict[str, Any] | None) -> None:
    if expected is None:
        return
    if expected.get("path") != str(resolved):
        raise ValueError("Previous evidence drop directory path differs from its reserved identity")
    if os.name == "posix" and root_fd is not None:
        st = os.fstat(root_fd)
        if expected.get("st_dev") != st.st_dev or expected.get("st_ino") != st.st_ino:
            raise ValueError("Previous evidence drop directory identity changed before resume")


def _read_drop_item_bytes(resolved: Path, root_fd: int | None, item: _DiscoveredDropFile) -> bytes:
    if not item.parts:
        return b""
    *subdirs, filename = item.parts
    if root_fd is not None and os.open in os.supports_dir_fd and os.name == "posix":
        dir_fd = root_fd
        owned = False
        try:
            if subdirs:
                dir_fd = _open_subdir_fd(root_fd, tuple(subdirs))
                owned = True
            file_fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        finally:
            if owned:
                with suppress(OSError):
                    os.close(dir_fd)
        with os.fdopen(file_fd, "rb", buffering=65_536) as stream:
            _verify_drop_file_identity(item, os.fstat(stream.fileno()))
            return stream.read(item.size + 1)
    with fixed_file(resolved, item.rel, "Workspace evidence") as (stream, _):
        _verify_drop_file_identity(item, os.fstat(stream.fileno()))
        return stream.read(item.size + 1)


def _check_carry_forward_discovery(collection: _DropCollection) -> None:
    if collection.discovery_incomplete or collection.omitted_by_count or collection.read_failures:
        raise ValueError(
            "Pre-pause evidence drop directory exceeded discovery bounds "
            f"(omitted={collection.omitted_by_count}, failures={collection.read_failures}); cannot silently omit evidence"
        )


def carry_forward_evidence_drops(
    src_dir: Path,
    expected_src_identity: dict[str, Any] | None,
    dst_dir: Path,
) -> int:
    """Safely copy bounded regular files from a prior attempt's verified drop dir into a fresh drop dir."""
    if not os.path.lexists(src_dir) or is_link(src_dir) or not src_dir.is_dir():
        if expected_src_identity is not None:
            raise ValueError(f"Previous evidence drop directory missing or invalid: {src_dir}")
        return 0
    resolved = src_dir.resolve()
    copied = 0
    remaining = _MAX_CARRY_FORWARD_BYTES
    collection = _DropCollection()
    with pinned_directory(resolved) as root_fd:
        _verify_drop_dir_identity(resolved, root_fd, expected_src_identity)
        selected = _discover(resolved, root_fd, None, None, collection)
        _check_carry_forward_discovery(collection)
        total_size = sum(item.size for item in selected if item.parts)
        if total_size > remaining:
            raise ValueError(
                f"Pre-pause evidence drops ({total_size} bytes) exceed carry-forward budget ({remaining} bytes)"
            )
        for item in selected:
            if not item.parts:
                continue
            raw_bytes = _read_drop_item_bytes(resolved, root_fd, item)
            if len(raw_bytes) != item.size:
                raise ValueError(f"Pre-pause evidence file {item.rel} changed size during carry-forward read")
            target = dst_dir.joinpath(*item.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_bytes(raw_bytes)
                remaining -= len(raw_bytes)
                copied += 1
    return copied


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    clipped = raw[: max(0, max_bytes - 96)].decode("utf-8", errors="ignore")
    omitted = len(raw) - len(clipped.encode("utf-8"))
    return f"{clipped}\n\n[... truncated {omitted} bytes ...]\n", True


def _read_bounded_stream(
    stream: Any,
    size: int,
    *,
    max_bytes: int = MAX_SINGLE_EVIDENCE_BYTES,
) -> tuple[str | bytes, int, bool]:
    effective_max = max(0, min(MAX_SINGLE_EVIDENCE_BYTES, max_bytes))
    if size <= effective_max:
        raw = stream.read(effective_max + 1)
        if len(raw) <= effective_max:
            try:
                return raw.decode("utf-8"), size, False
            except UnicodeDecodeError:
                return raw, size, False
        stream.seek(0)
    if effective_max >= MAX_SINGLE_EVIDENCE_BYTES:
        head_limit, tail_limit = _EVIDENCE_HEAD_BYTES, _EVIDENCE_TAIL_BYTES
    else:
        avail = max(0, effective_max - 128)
        head_limit = avail // 3
        tail_limit = max(0, avail - head_limit)
    head = stream.read(head_limit) if head_limit > 0 else b""
    if tail_limit > 0:
        stream.seek(max(len(head), size - tail_limit))
        tail = stream.read(tail_limit)
    else:
        tail = b""
    omitted = max(0, size - len(head) - len(tail))
    body = (
        f"{head.decode('utf-8', errors='replace')}\n\n"
        f"[... truncated {omitted} bytes of {size} total ...]\n\n"
        f"{tail.decode('utf-8', errors='replace')}"
    )
    return body, size, True


@dataclass(frozen=True)
class _DiscoveredDropFile:
    rel: str
    parts: tuple[str, ...]
    parent_dir: str
    size: int
    depth: int
    st_dev: int | None
    st_ino: int | None


@dataclass
class _DropCollection:
    files: list[tuple[str, str, int, bool]] = field(default_factory=list)
    binary: dict[str, bytes] = field(default_factory=dict)
    read_failures: int = 0
    limit_reached: bool = False
    visited: int = 0
    discovered_files: int = 0
    omitted_by_count: int = 0
    omitted_by_budget: int = 0
    discovery_incomplete: bool = False
    oversized_dirs: int = 0
    walk_exhausted: bool = False


def _file_tier(basename: str, size: int) -> int:
    if size > _BULK_EVIDENCE_MIN_BYTES:
        return 3
    ext = PurePosixPath(basename).suffix.lower()
    if ext in _LOW_PRIORITY_EVIDENCE_EXTS:
        return 3
    if size <= _SMALL_RECEIPT_MAX_BYTES:
        if ext in _TEXT_EVIDENCE_EXTS or not ext:
            tokens = _EVIDENCE_TOKEN_RE.findall(basename.lower())
            if any(tok in _TIER0_EVIDENCE_TOKENS for tok in tokens):
                return 0
            if ext in _TEXT_EVIDENCE_EXTS:
                return 1
        return 2
    return 2


def _select_drop_candidates(discovered: list[_DiscoveredDropFile]) -> tuple[list[_DiscoveredDropFile], int]:
    """Select up to MAX_EVIDENCE_FILES via priority-tiered, directory-fair round-robin."""
    by_tier: dict[int, list[_DiscoveredDropFile]] = {0: [], 1: [], 2: [], 3: []}
    for item in discovered:
        by_tier[_file_tier(item.parts[-1], item.size)].append(item)
    selected: list[_DiscoveredDropFile] = []
    for tier in (0, 1, 2, 3):
        if len(selected) >= MAX_EVIDENCE_FILES:
            break
        tier_items = by_tier[tier]
        dir_buckets: dict[tuple[int, str], deque[_DiscoveredDropFile]] = {}
        for item in sorted(tier_items, key=lambda entry: entry.rel):
            key = (item.depth, item.parent_dir)
            dir_buckets.setdefault(key, deque()).append(item)
        dir_order = sorted(dir_buckets)
        while len(selected) < MAX_EVIDENCE_FILES:
            progressed = False
            for key in dir_order:
                bucket = dir_buckets[key]
                if not bucket:
                    continue
                selected.append(bucket.popleft())
                progressed = True
                if len(selected) >= MAX_EVIDENCE_FILES:
                    break
            if not progressed:
                break
    omitted_by_count = max(0, len(discovered) - len(selected))
    return selected, omitted_by_count


def _open_subdir_fd(root_fd: int, parts: tuple[str, ...]) -> int:
    """Open a nested directory relative to pinned root_fd using O_NOFOLLOW at every component."""
    cur_fd = root_fd
    opened: list[int] = []
    try:
        for part in parts:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
            opened.append(nxt)
            cur_fd = nxt
        for intermediate in opened[:-1]:
            with suppress(OSError):
                os.close(intermediate)
        return cur_fd
    except BaseException:
        for desc in reversed(opened):
            with suppress(OSError):
                os.close(desc)
        raise


def _verify_drop_file_identity(item: _DiscoveredDropFile, details: os.stat_result) -> None:
    if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
        raise ValueError("Workspace evidence requires ordinary regular files without hard links")
    if (details.st_dev, details.st_ino, details.st_size) != (item.st_dev, item.st_ino, item.size):
        raise ValueError("Workspace evidence file identity changed between discovery and read")


def _read_discovered_drop_file(
    root: Path,
    root_fd: int | None,
    item: _DiscoveredDropFile,
    *,
    max_bytes: int,
) -> tuple[str | bytes, int, bool]:
    """Reopen a discovered evidence file through the pinned root, verifying identity before reading."""
    def read_stable(stream: Any) -> tuple[str | bytes, int, bool]:
        before = os.fstat(stream.fileno())
        _verify_drop_file_identity(item, before)
        result = _read_bounded_stream(stream, item.size, max_bytes=max_bytes)
        after = os.fstat(stream.fileno())
        _verify_drop_file_identity(item, after)
        if (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("Workspace evidence changed during read")
        return result

    parts = item.parts
    if not parts:
        raise ValueError("Workspace evidence item requires a non-empty relative path")
    filename = parts[-1]
    if root_fd is not None and os.open in os.supports_dir_fd and os.name == "posix":
        dir_fd = root_fd
        owned_dir_fd = False
        try:
            if len(parts) > 1:
                dir_fd = _open_subdir_fd(root_fd, parts[:-1])
                owned_dir_fd = True
            file_fd = os.open(
                filename,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=dir_fd,
            )
        finally:
            if owned_dir_fd:
                with suppress(OSError):
                    os.close(dir_fd)
        with os.fdopen(file_fd, "rb", buffering=65_536) as stream:
            return read_stable(stream)
    with fixed_file(root, item.rel, "Workspace evidence") as (stream, _):
        return read_stable(stream)


def _sample_directory(names, result: _DropCollection):
    # Prefer child directories so a file dump cannot hide the next
    # level. Break ties by name, independent of filesystem ordering.
    # Only sampled entries get a full metadata check.
    remaining = _MAX_WALK_ENTRIES - result.visited
    quota = min(_MAX_ENTRIES_PER_DIR, remaining)
    if not quota:
        if next(names, None) is not None:
            result.walk_exhausted = result.discovery_incomplete = result.limit_reached = True
        return []
    sample = heapq.nsmallest(
        _MAX_ENTRIES_PER_DIR + 1, names,
        key=lambda entry: (not entry.is_dir(follow_symlinks=False), entry.name),
    )
    if len(sample) > _MAX_ENTRIES_PER_DIR:
        result.oversized_dirs += 1
    if len(sample) > quota:
        result.discovery_incomplete = result.limit_reached = True
        result.walk_exhausted = quota == remaining
    return sample[:quota]


def _scan_bounded_entries(
    directory: int | Path,
    dir_parts: tuple[str, ...],
    result: _DropCollection,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[list[str], list[_DiscoveredDropFile]]:
    subdirs: list[str] = []
    files: list[_DiscoveredDropFile] = []
    parent_dir = "/".join(dir_parts)
    prefix = f"{parent_dir}/" if parent_dir else ""
    depth = len(dir_parts)

    def checked_names(entries):
        for entry in entries:
            ws_identity._check_capture_controls(deadline, stop_requested)
            yield entry

    try:
        with os.scandir(directory) as entries:
            for entry in _sample_directory(checked_names(entries), result):
                ws_identity._check_capture_controls(deadline, stop_requested)
                result.visited += 1
                if entry.is_symlink():
                    continue
                try:
                    st = entry.stat(follow_symlinks=False) if os.name == "posix" else os.lstat(entry.path)
                except OSError:
                    result.read_failures += 1
                    continue
                if stat.S_ISDIR(st.st_mode):
                    subdirs.append(entry.name)
                elif stat.S_ISREG(st.st_mode):
                    if os.name == "posix" and st.st_nlink != 1:
                        result.read_failures += 1
                        continue
                    files.append(
                        _DiscoveredDropFile(
                            rel=prefix + entry.name,
                            parts=(*dir_parts, entry.name),
                            parent_dir=parent_dir,
                            size=int(st.st_size),
                            depth=depth,
                            st_dev=st.st_dev,
                            st_ino=st.st_ino,
                        )
                    )
    except OSError:
        result.read_failures += 1
    return sorted(subdirs), sorted(files, key=lambda item: item.rel)


def _sanitize_drop_rel(rel: str) -> str:
    """Encode drop-file relative paths injectively as valid UTF-8."""
    try:
        rel.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raw = rel.encode("utf-8", errors="surrogateescape")
        escaped = raw.decode("ascii", errors="backslashreplace")
        return f"raw-bytes:{raw.hex()}:{escaped}"
    if rel.startswith(("raw-bytes:", "utf8-literal:")):
        return f"utf8-literal:{rel}"
    return rel


def _section_overhead(header: str, fence: str) -> int:
    return len(header.encode()) + len(fence.encode()) + 32


def _evidence_header(rel: str, size: int) -> str:
    return f"## Captured Evidence File: {rel} ({size} bytes)"


def _discover(root, root_fd, deadline, stop_requested, result: _DropCollection) -> list[_DiscoveredDropFile]:
    discovered: list[_DiscoveredDropFile] = []
    queue: deque[tuple[str, ...]] = deque([()])

    # Phase 1: bounded BFS metadata discovery across files and subdirectories (at most one child FD open at a time).
    while queue and not result.walk_exhausted:
        ws_identity._check_capture_controls(deadline, stop_requested)
        dir_parts = queue.popleft()
        cur_fd: int | None = None
        try:
            if root_fd is not None and os.open in os.supports_dir_fd and os.name == "posix":
                directory: int | Path = root_fd if not dir_parts else _open_subdir_fd(root_fd, dir_parts)
                if dir_parts and isinstance(directory, int):
                    cur_fd = directory
            else:
                directory = root.joinpath(*dir_parts) if dir_parts else root
            subdirs, found_files = _scan_bounded_entries(directory, dir_parts, result, deadline, stop_requested)
        except OSError:
            result.read_failures += 1
            continue
        finally:
            if cur_fd is not None:
                with suppress(OSError):
                    os.close(cur_fd)
        discovered.extend(found_files)
        for name in subdirs:
            queue.append((*dir_parts, name))

    result.discovery_incomplete |= result.read_failures > 0
    result.discovered_files = len(discovered)
    selected, omitted_by_count = _select_drop_candidates(discovered)
    result.omitted_by_count = omitted_by_count
    if omitted_by_count > 0:
        result.limit_reached = True

    return selected


def _walk_drop_files(
    root: Path,
    root_fd: int | None,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
    *,
    byte_budget: int | None = None,
) -> _DropCollection:
    result = _DropCollection()
    selected = _discover(root, root_fd, deadline, stop_requested, result)
    # Phase 2: reopen selected files via pinned root, verify identity, and enforce byte budget before materializing.
    remaining_bytes = max(0, byte_budget) if byte_budget is not None else None
    for item in selected:
        ws_identity._check_capture_controls(deadline, stop_requested)
        sanitized = _sanitize_drop_rel(item.rel)
        section_overhead = _section_overhead(_evidence_header(sanitized, item.size), "text")
        if remaining_bytes is not None and remaining_bytes <= section_overhead + 128:
            result.omitted_by_budget += 1
            result.limit_reached = True
            continue
        read_limit = (
            min(MAX_SINGLE_EVIDENCE_BYTES, max(0, remaining_bytes - section_overhead))
            if remaining_bytes is not None
            else MAX_SINGLE_EVIDENCE_BYTES
        )
        try:
            body, orig_size, truncated = _read_discovered_drop_file(root, root_fd, item, max_bytes=read_limit)
        except (OSError, ValueError):
            result.read_failures += 1
            continue
        # Keep non-text members byte-exact. The inline receipt contains only a label.
        if isinstance(body, bytes):
            result.binary[sanitized] = body
            body = "[Binary evidence]"
        body, clipped = _truncate_utf8(body, read_limit)
        truncated |= clipped
        if remaining_bytes is not None:
            remaining_bytes -= section_overhead + max(len(body.encode()), len(result.binary.get(sanitized, b"")))
        result.files.append((sanitized, body, orig_size, truncated))
    return result


def _collect_drop_files(
    drop_dir: Path | None,
    *,
    expected_identity: dict[str, Any] | None = None,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
    byte_budget: int | None = None,
) -> _DropCollection:
    if drop_dir is None:
        return _DropCollection()
    if not os.path.lexists(drop_dir) or is_link(drop_dir) or not drop_dir.is_dir():
        if expected_identity is not None:
            raise ValueError(f"Reserved evidence drop directory missing or invalid: {drop_dir}")
        return _DropCollection(read_failures=1, discovery_incomplete=True)
    resolved = drop_dir.resolve()
    with pinned_directory(resolved) as root_fd:
        if expected_identity is not None:
            if expected_identity.get("path") != str(resolved):
                raise ValueError("Evidence drop directory path differs from its reserved identity")
            if os.name == "posix" and root_fd is not None:
                st = os.fstat(root_fd)
                if expected_identity.get("st_dev") != st.st_dev or expected_identity.get("st_ino") != st.st_ino:
                    raise ValueError("Evidence drop directory identity changed before capture")
        return _walk_drop_files(resolved, root_fd, deadline, stop_requested, byte_budget=byte_budget)
