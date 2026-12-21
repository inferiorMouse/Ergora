"""Bounded discovery, prioritization and race-safe sampling of dropped evidence."""

from __future__ import annotations

import codecs
import heapq
import json
import os
import re
import stat
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.assets import decode_record, fixed_file, is_link, pinned_directory, read_regular_bytes

MAX_EVIDENCE_FILES = 64
MAX_SINGLE_EVIDENCE_BYTES = 1 * 1024 * 1024
_EVIDENCE_HEAD_BYTES = 256 * 1024
_EVIDENCE_TAIL_BYTES = 512 * 1024
_CLIP_NOTICE_BYTES = 128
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


_GPU_SUBMISSION_KEYS = frozenset({
    "gpu", "gpus", "gpu_count", "gpu_ids", "gpu_type", "gpu_spec", "gpu_uuids",
    "accelerator", "accelerators", "allocator", "cluster", "namespace",
    "resource_pool", "pool", "queue", "partition", "node_count", "worker_count",
    "provider", "scheduler", "gpu_lease_id", "lease_id", "job_uid",
})
_GPU_DEVICE_INDEX_KEYS = frozenset({
    "gpu_id", "gpu_idx", "gpu_index", "cuda_device", "cuda_device_id",
    "cuda_device_index", "cuda_visible_devices",
})
_GPU_KIND_TOKENS = ("gpu", "cuda", "k8s", "slurm", "cluster", "remote")


def _is_gpu_device_index_key(lowered: str) -> bool:
    if lowered in _GPU_DEVICE_INDEX_KEYS:
        return True
    if ("gpu" in lowered or "cuda" in lowered) and not lowered.endswith("_count"):
        return any(suffix in lowered for suffix in ("_id", "_idx", "_index", "_device"))
    return False


def _is_gpu_submission(intent: dict, receipt: dict) -> bool:
    """Return True when either advisory record identifies a GPU or remote cluster allocation."""
    for doc in (intent, receipt):
        if not isinstance(doc, dict):
            continue
        for key, value in doc.items():
            lowered = str(key).lower()
            if _is_gpu_device_index_key(lowered):
                if type(value) is int and value >= 0:
                    return True
                if isinstance(value, str) and value.strip():
                    return True
                if isinstance(value, list | tuple) and len(value) > 0:
                    return True
                continue
            if lowered in _GPU_SUBMISSION_KEYS or "gpu" in lowered or "cuda" in lowered:
                if type(value) is bool:
                    if value is True:
                        return True
                elif type(value) is int:
                    if value > 0:
                        return True
                elif value not in (None, "", [], {}):
                    return True
            if (
                lowered in ("kind", "resource_kind", "job_kind", "target", "runtime")
                and isinstance(value, str)
                and any(token in value.lower() for token in _GPU_KIND_TOKENS)
            ):
                return True
    return False


def unresolved_submission(run_dir: Path, round_num: int, attempt: str) -> bool:
    """Inspect only this writer's two advisory files. Never create or traverse a drop."""
    if not isinstance(attempt, str) or not ws_identity._RUN_ID_RE.fullmatch(attempt):
        return False
    root = run_dir / "workspace-evidence" / f"r{round_num:04d}-{attempt}"

    def read(name: str) -> dict:
        try:
            return decode_record(read_regular_bytes(root / name, max_bytes=_SMALL_RECEIPT_MAX_BYTES, reject_symlink_ancestors=True))
        except (OSError, ValueError):
            return {}

    intent = read("submit_intent.json")
    job = intent.get("job_id")
    if type(job) not in (int, str):
        job = None
    if not job and intent.get("state") not in ("submit_pending", "submitted", "submitting", "pending", "running"):
        return False
    receipt = read("watchdog_receipt.json")
    status = receipt.get("state", receipt.get("status", receipt.get("terminal_state")))
    if not isinstance(status, str) or status.lower() not in (
        "completed", "succeeded", "failed", "cancelled", "canceled", "stopped", "timed_out",
    ):
        return True
    if job and (type(receipt.get("job_id")) is not type(job) or receipt["job_id"] != job):
        return True
    if _is_gpu_submission(intent, receipt):
        # Identifiable GPU/cluster submissions fail closed: release and reconciliation
        # must be affirmatively confirmed, never defaulted to True/False when missing.
        if receipt.get("gpu_release_confirmed") is not True or receipt.get("reconciliation_required") is not False:
            return True
        other_flags = ("cleanup_confirmed", "owned_workers_reaped", "teardown_verified")
        return any(receipt.get(key, True) is not True for key in other_flags)
    confirmed = ("cleanup_confirmed", "owned_workers_reaped", "gpu_release_confirmed", "teardown_verified")
    return (receipt.get("reconciliation_required", False) is not False
            or any(receipt.get(key, True) is not True for key in confirmed))


def _verify_drop_dir_identity(resolved: Path, root_fd: int | None, expected: dict[str, Any] | None) -> None:
    if expected is None:
        return
    if expected.get("path") != str(resolved):
        raise ValueError("Previous evidence drop directory path differs from its reserved identity")
    if os.name == "posix" and root_fd is not None:
        st = os.fstat(root_fd)
        if expected.get("st_dev") != st.st_dev or expected.get("st_ino") != st.st_ino:
            raise ValueError("Previous evidence drop directory identity changed before resume")


def detect_drop_format(raw: bytes, *, complete: bool) -> str:
    """Use bytes, never a writer-selected extension or MIME label, for the public format."""
    if b"\x00" in raw:
        return "binary"
    try:
        text, _ = codecs.utf_8_decode(raw, "strict", complete)
    except UnicodeDecodeError:
        return "binary"
    if complete and text.lstrip().startswith(("{", "[")):
        with suppress(ValueError, RecursionError):
            json.loads(text)
            return "json"
    return "text"


def seal_evidence_drops(root: Path, identity: dict, tables: Path, *, attempt_id: str,
                        deadline: float | None = None, stop_requested: Callable[[], bool] | None = None) -> dict:
    """Freeze the original files in place and retain only immutable references across waits."""
    if is_link(root) or not root.is_dir() or not identity:
        raise ValueError("Previous evidence drop directory missing or invalid")
    store = LocalReadOnlyArtifactStore()
    collection = _DropCollection()
    members = {}
    with pinned_directory(root) as fd:
        _verify_drop_dir_identity(root, fd, identity)
        selected = _discover(root, fd, deadline, stop_requested, collection)
        if collection.discovery_incomplete or collection.omitted_by_count or collection.read_failures:
            raise ValueError("Pre-pause evidence exceeds safe discovery bounds")
        for item in selected:
            ws_identity._check_capture_controls(deadline, stop_requested)
            with fixed_file(root, item.rel, "Pre-pause evidence") as (stream, before):
                _verify_drop_file_identity(item, before)
                if os.name == "posix":
                    os.fchmod(stream.fileno(), 0o400)
                    os.fsync(stream.fileno())
                else:
                    (root / item.rel).chmod(0o400)
                sealed = os.fstat(stream.fileno())
                _, detected = _read_bounded_stream(stream, sealed.st_size, max_bytes=_SMALL_RECEIPT_MAX_BYTES)
                media = "application/octet-stream" if detected == "binary" else "text/plain"
                handle = store.register(
                    root, item.rel, media_type=media, format_hint=detected, provenance={"run_id": attempt_id},
                    sealed_readonly=True, block_table_dir=tables,
                    on_block=lambda _: ws_identity._check_capture_controls(deadline, stop_requested),
                )
                after = os.fstat(stream.fileno())
                _verify_drop_file_identity(item, after)
                if (sealed.st_ctime_ns != after.st_ctime_ns or sealed.st_mtime_ns != after.st_mtime_ns
                        or not os.path.samestat(after, (root / item.rel).lstat())):
                    raise ValueError("Pre-pause evidence changed during sealing")
            members[item.rel] = {"handle": handle, "producer": "writer"}
        _verify_drop_dir_identity(root, fd, identity)
    return members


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
) -> tuple[bytes, str]:
    """Keep exact bytes for complete drops and binary prefixes. Only text logs get a head/tail preview."""
    limit = max(0, min(ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES, max_bytes))
    prefix = stream.read(min(size, limit))
    if len(prefix) != min(size, limit):
        raise ValueError("Workspace evidence ended before its observed size")
    detected = detect_drop_format(prefix, complete=size <= limit)
    if size <= limit or limit <= _CLIP_NOTICE_BYTES or detected == "binary":
        return prefix, detected
    if limit == MAX_SINGLE_EVIDENCE_BYTES:
        head_limit, tail_limit = _EVIDENCE_HEAD_BYTES, _EVIDENCE_TAIL_BYTES
    else:
        avail = limit - _CLIP_NOTICE_BYTES
        head_limit = avail // 3
        tail_limit = avail - head_limit
    # Trim only partial UTF-8 code points at the two sampling boundaries.
    _, end = codecs.utf_8_decode(prefix[:head_limit], "strict", False)
    # A code point spans at most four bytes. Skip continuations only within
    # this lookbehind, so a stray continuation inside the sample is detected.
    tail_limit += 3
    stream.seek(size - tail_limit)
    tail = stream.read(tail_limit)
    if len(tail) != tail_limit:
        raise ValueError("Workspace evidence ended before its observed size")
    tail = re.sub(rb"^[\x80-\xbf]{1,3}", b"", tail)
    if detect_drop_format(tail, complete=True) == "binary":
        return prefix, "binary"
    omitted = size - end - len(tail)
    marker = f"\n\n[... truncated {omitted} bytes of {size} total ...]\n\n".encode()
    return prefix[:end] + marker + tail, detected


@dataclass(frozen=True)
class _DiscoveredDropFile:
    rel: str
    parts: tuple[str, ...]
    parent_dir: str
    size: int
    depth: int
    st_dev: int | None
    st_ino: int | None


class CapturedDrop(NamedTuple):
    rel: str
    raw: bytes
    size: int
    clipped: bool
    detected_format: str


@dataclass
class _DropCollection:
    files: list[CapturedDrop] = field(default_factory=list)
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
) -> tuple[bytes, str]:
    """Reopen a discovered evidence file through the pinned root, verifying identity before reading."""
    def read_stable(stream: Any) -> tuple[bytes, str]:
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
        prefix = "notes/" if rel.startswith("notes/") else ""
        return f"{prefix}raw-bytes:{raw.hex()}:{escaped}"
    if rel.startswith(("notes/raw-bytes:", "notes/utf8-literal:")):
        return f"notes/utf8-literal:{rel}"
    if rel.startswith(("raw-bytes:", "utf8-literal:")):
        return f"utf8-literal:{rel}"
    return rel


def _section_overhead(header: str, fence: str) -> int:
    return len(header.encode()) + len(fence.encode()) + 32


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
    # Opaque reads can page a whole log even when it exceeds the default
    # diagnostic sample. Sample only when all selected files cannot fit.
    fits = remaining_bytes is not None and sum(item.size for item in selected) <= remaining_bytes
    for item in selected:
        ws_identity._check_capture_controls(deadline, stop_requested)
        sanitized = _sanitize_drop_rel(item.rel)
        if remaining_bytes is not None and remaining_bytes <= _CLIP_NOTICE_BYTES and item.size > remaining_bytes:
            result.omitted_by_budget += 1
            result.limit_reached = True
            continue
        read_limit = item.size if fits else MAX_SINGLE_EVIDENCE_BYTES
        if remaining_bytes is not None:
            read_limit = min(read_limit, remaining_bytes)
        try:
            body, detected = _read_discovered_drop_file(root, root_fd, item, max_bytes=read_limit)
        except (OSError, ValueError):
            result.read_failures += 1
            continue
        if remaining_bytes is not None:
            remaining_bytes -= len(body)
        result.files.append(CapturedDrop(sanitized, body, item.size, len(body) < item.size, detected))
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
