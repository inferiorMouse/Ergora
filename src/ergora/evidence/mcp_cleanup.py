"""Bounded MCP audit and original process cleanup evidence."""

import hashlib
import json
import os
import re
import selectors
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import ergora.definitions.bundles as definition_bundles
from ergora._paths import DATA_ROOT
from ergora.configuration import validation as contracts
from ergora.definitions import workflows
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.runtime import processes
from ergora.runtime.windows_job import Job, SyncIoCanceller, spawn_in_process_job
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_SECONDS
from ergora.storage.assets import (
    fixed_file,
    inventory_tree,
    parse_json,
    read_regular_bytes,
    read_regular_with_stat,
    relative_path,
)
from ergora.storage.git import offline_git_command

MAX_AUDIT_BYTES = 1_000_000
MAX_INLINE_SCOPE_BYTES = 16_000_000
EXTERNAL_DESCRIPTOR_BYTES = 262_144
_REPO_DESCRIPTOR_BYTES = 2_097_152
MAX_SCOPE_BYTES = MAX_INLINE_SCOPE_BYTES + EXTERNAL_DESCRIPTOR_BYTES + _REPO_DESCRIPTOR_BYTES + 128
TOOLS = ["list", "read"]
SCOPE_SCHEMA = json.loads((DATA_ROOT / "schemas/task-mcp-scope.json").read_text(encoding="utf-8"))


def check_scope_capacity(document: dict) -> None:
    inline = document.copy()
    external = inline.pop("external_artifacts", {})
    repo = inline.pop("repo_view", {})
    inline["tools"] = TOOLS
    if len(json.dumps(inline, ensure_ascii=False).encode()) > MAX_INLINE_SCOPE_BYTES:
        raise ValueError("Complete task MCP scope exceeds 16 MB; resources were not truncated")
    if len(json.dumps(external, ensure_ascii=False).encode()) > EXTERNAL_DESCRIPTOR_BYTES:
        raise ValueError("Task MCP external artifact descriptor budget exceeded")
    if len(json.dumps(repo, ensure_ascii=False).encode()) > _REPO_DESCRIPTOR_BYTES:
        raise ValueError("Task MCP repository descriptor budget exceeded")


def read_scope(path: Path, expected: str) -> dict:
    """Authenticate the complete bounded manifest, including independently budgeted descriptors."""
    if sys.platform == "win32":
        encoded, details = read_regular_with_stat(path, max_bytes=MAX_SCOPE_BYTES, reject_symlink_ancestors=True)
        if details.st_nlink > 1 or hashlib.sha256(encoded).hexdigest() != expected:
            raise ValueError("Task MCP scope identity changed")
    else:
        with fixed_file(path.parent, path.name, "Task MCP") as (stream, details):
            if details.st_size > MAX_SCOPE_BYTES:
                raise ValueError("Task MCP scope is oversized")
            encoded = stream.read(details.st_size + 1)
            if len(encoded) != details.st_size or hashlib.sha256(encoded).hexdigest() != expected:
                raise ValueError("Task MCP scope digest mismatch")
    document = parse_json(encoded.decode(), "Task MCP scope", finite=True)
    contracts.validate(document, SCOPE_SCHEMA, "Task MCP scope")
    if len(encoded) > MAX_INLINE_SCOPE_BYTES and not {"external_artifacts", "repo_view"}.intersection(document):
        raise ValueError("Complete task MCP scope exceeds 16 MB")
    check_scope_capacity(document)
    return document


def launch_scope(configuration: dict | None) -> tuple[Path, str, Path]:
    """Validate the exact owner launcher before any client starts its stdio transport."""
    match configuration:
        case {"command": command, "args": ["-I", "-m", "ergora.agents.mcp", str(path), str(digest), str(receipt)]} if (
            command == sys.executable and len(configuration) == 2 and isinstance(configuration["args"], list)
        ):
            scope, audit = Path(path), Path(receipt)
        case _:
            raise ValueError("Expected the frozen Task MCP scope launcher")
    if not scope.is_absolute() or not audit.is_absolute() or audit.parent != audit.parent.resolve(strict=True):
        raise ValueError("Expected absolute scope and audit paths for the Task MCP launcher")
    return scope, digest, audit


def launch_tools(configuration: dict) -> list[str]:
    scope, digest, _ = launch_scope(configuration)
    return read_scope(scope, digest)["tools"]


def _digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _bounded_int(value: object, maximum: int) -> bool:
    return type(value) is int and 0 <= value <= maximum


def _valid_query(receipt: dict) -> bool:
    target, index = receipt.get("target"), receipt.get("derived_index_sha256")
    return (receipt.keys() == {"tool", "uri", "artifact_sha256", "derived_index_sha256", "target", "adapter",
                               "query_sha256", "params_sha256", "output_sha256", "output_bytes", "truncated", "wall_ms"}
            and receipt["tool"] == "artifact_query" and receipt["adapter"] in ("sqlite_ro", "structured_filter")
            and ((target == "raw" and index is None) or (target == "derived_index" and _digest(index)))
            and all(_digest(receipt[key]) for key in ("artifact_sha256", "query_sha256", "params_sha256", "output_sha256"))
            and _bounded_int(receipt["output_bytes"], MAX_OUTPUT_BYTES) and receipt["output_bytes"] > 0
            and type(receipt["truncated"]) is bool and _bounded_int(receipt["wall_ms"], MAX_SECONDS * 1000))


def _valid_slice(read: dict) -> bool:
    size, start, length = read.get("size"), read.get("offset"), read.get("bytes")
    return (read.keys() == {"uri", "kind", "sha256", "size", "offset", "bytes", "slice_sha256"}
            and read["kind"] in ("external_artifact", "repo_file", "packet_file") and type(size) is int
            and type(start) is int and _bounded_int(start, size) and _bounded_int(length, min(MAX_OUTPUT_BYTES, size - start))
            and _digest(read["sha256"]) and _digest(read["slice_sha256"]))


def _check_external_event(event: dict) -> None:
    tool, read = event.get("tool"), event.get("read")
    query = tool == "query" and event.get("success") is True
    mounted_read = isinstance(read, dict) and read.get("kind") in ("external_artifact", "repo_file", "packet_file")
    if not (query or mounted_read or "receipt_sha256" in event or "receipt" in event):
        return
    receipt = event.get("receipt") if query else read
    if (event.get("method") != "tools/call" or event.get("success") is not True
            or not isinstance(receipt, dict) or not isinstance(receipt.get("uri"), str)
            or event.get("receipt_sha256") != canonical_sha256(receipt)):
        raise ValueError("Invalid external artifact audit receipt")
    relative_path(receipt["uri"], "External artifact audit")
    if query and _valid_query(receipt) and "read" not in event:
        return
    if tool == "read" and _valid_slice(receipt) and "receipt" not in event:
        return
    raise ValueError("Invalid external artifact receipt fields")


def _check_operation(event: dict) -> None:
    if "operation" not in event and "operation_sha256" not in event:
        return
    op = event.get("operation")
    if (event.get("method") != "tools/call" or not isinstance(op, dict)
            or op.keys() != {"attempt", "commit", "tool", "success", "uri", "offset", "arguments_sha256", "output_sha256"}
            or event.get("operation_sha256") != canonical_sha256(op)
            or not isinstance(op["attempt"], str) or re.fullmatch("[a-f0-9]{32}", op["attempt"]) is None
            or (op["commit"] is not None and (not isinstance(op["commit"], str)
                or re.fullmatch("[a-f0-9]{40}(?:[a-f0-9]{24})?", op["commit"]) is None))
            or type(op["success"]) is not bool or op["success"] is not event.get("success")
            or op["tool"] != event.get("tool") or not _digest(op["arguments_sha256"]) or not _digest(op["output_sha256"])):
        raise ValueError("Invalid task operation audit receipt")
    if op["success"]:
        if not isinstance(op["uri"], str) or type(op["offset"]) is not int or op["offset"] < 0:
            raise ValueError("Invalid task operation result location")
        if op["tool"] == "outline":
            if not op["commit"] or not op["uri"].startswith("repo/") or "read" in event or "receipt" in event:
                raise ValueError("Invalid repository outline audit")
            relative_path(op["uri"], "Repository outline")
        if op["tool"] in ("read", "query"):
            details = event.get("read" if op["tool"] == "read" else "receipt")
            if not isinstance(details, dict) or op["uri"] != details.get("uri") or op["offset"] != details.get("offset", 0):
                raise ValueError("Operation result differs from its fixed scope receipt")


def parse_audit_events(raw: bytes, label: str) -> list[dict]:
    """Decode bounded LF-framed NDJSON audit records with strict finite/unique-key JSON parsing."""
    from io import StringIO

    if len(raw) > MAX_AUDIT_BYTES:
        raise ValueError(f"{label} exceeds {MAX_AUDIT_BYTES} byte limit")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"{label} is not valid UTF-8") from error
    events: list[dict] = []
    # Audit JSONL uses LF framing; Unicode separators can occur inside JSON string values.
    for raw_line in StringIO(text, newline="\n"):
        line = raw_line[:-2] if raw_line.endswith("\r\n") else raw_line.removesuffix("\n")
        if "\r" in line:
            raise ValueError(f"{label} contains an invalid non-LF record separator")
        try:
            event = parse_json(line, label, finite=True, bounded=True)
        except RecursionError as error:
            raise ValueError(f"{label} exceeds maximum JSON nesting depth") from error
        if not isinstance(event, dict):
            raise ValueError(f"{label} records must be JSON objects")
        _check_external_event(event)
        _check_operation(event)
        events.append(event)
    return events


def _is_valid_process_identity(expected: object, pid: int) -> bool:
    """Validate a canonical Linux process identity matching processes.identity()."""
    import uuid

    if (
        not isinstance(expected, dict)
        or expected.keys() != {"pid", "start_ticks", "boot_id"}
        or type(pid) is not int
        or pid < 1
        or type(expected["pid"]) is not int
        or expected["pid"] != pid
    ):
        return False
    ticks, boot_id = expected["start_ticks"], expected["boot_id"]
    if (
        not isinstance(ticks, str)
        or not (1 <= len(ticks) <= 20 and ticks.isascii() and ticks.isdecimal())
        or (ticks != "0" and ticks.startswith("0"))
        or not isinstance(boot_id, str)
        or len(boot_id) != 36
    ):
        return False
    try:
        return str(uuid.UUID(boot_id)) == boot_id
    except ValueError:
        return False


def verify_cleanup(raw: bytes, scope_sha256: str) -> dict:
    """Bind a closed server audit to its actual original Linux process."""
    from ergora.runtime import processes

    events = parse_audit_events(raw, 'Task MCP lifecycle')
    starts = [event for event in events if event.get('event') == 'started']
    pid = starts[0].get('pid') if len(starts) == 1 else None
    if (
        len(starts) != 1
        or not events
        or events[0] is not starts[0]
        or events[-1].get('event') != 'closed'
        or any(event.get('event') == 'closed' for event in events[:-1])
        or type(pid) is not int
        or pid < 1
        or any(
            event.get('scope_sha256') != scope_sha256
            or type(event.get('pid')) is not int
            or event.get('pid') != pid
            for event in events
        )
    ):
        raise ValueError('Original task MCP server has no complete closed lifecycle')
    expected = starts[0].get('identity')
    if not _is_valid_process_identity(expected, pid):
        raise ValueError('Task MCP lifecycle differs from its original process')
    try:
        current = processes.identity(pid)
    except (FileNotFoundError, ProcessLookupError, ValueError):
        current = None
    if current == expected:
        raise ValueError('Original task MCP server is still alive')
    return {'state': 'closed', 'process': expected, 'audit_sha256': hashlib.sha256(raw).hexdigest()}


_MAX_RESOURCE_BYTES = 10_000_000


def repo_manifest_path(repo: dict) -> Path:
    return Path(repo["root"]) / (".ergora-view-" + repo["materialization_sha256"] + ".json")


def fixed_scope_bytes(root: Path, name: str, expected: str, limit: int = _MAX_RESOURCE_BYTES) -> bytes:
    with fixed_file(root, name, "Task MCP") as (stream, details):
        size = details.st_size
        if size > limit:
            raise ValueError(f"Task MCP resource size or digest mismatch: {name}")
        content = stream.read(size + 1)
    if len(content) != size or hashlib.sha256(content).hexdigest() != expected:
        raise ValueError(f"Task MCP resource size or digest mismatch: {name}")
    return content


def snapshot_assets(scope: Path, run_id: str) -> Path:
    if scope.name != f"{run_id}.scope.json":
        raise ValueError("Task MCP scope path differs from its original run")
    return scope.with_name(f"{run_id}.input") / "assets"


def _bound_inventory_root(snapshot: Path, locator: str, digest: str) -> Path:
    binding = snapshot.with_suffix(".inventory.json")
    if os.path.lexists(binding):
        with fixed_file(binding.parent, binding.name, "Attachment inventory") as (stream, details):
            if (details.st_mode & 0o222 or details.st_size > 8192
                    or json.loads(stream.read(8193)) != {"root": locator, "input_digest": digest}):
                raise ValueError("Task scope differs from the original inventory locator")
    else:
        # A graph-local snapshot inherits its owner from its original directory layout.
        parent = snapshot.parent
        owner = parent.parent if parent.name == "inputs" and not (parent / ".attachment-manifest").exists() else parent
        if locator != workflows.inventory_locator(snapshot, str(owner)):
            raise ValueError("Task scope differs from the original inventory owner")

    if locator == "snapshot:.":
        root = snapshot.parent
    elif locator.startswith("control:"):
        tail = locator.removeprefix("control:")
        root = snapshot.parent.parent
        if tail != ".":
            root /= definition_bundles.relative_path(tail, "Attachment inventory")
        if workflows.inventory_locator(snapshot, str(root)) != locator:
            raise ValueError("Task scope differs from the control-relative inventory")
    else:
        root = Path(locator)
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("Invalid attachment inventory root")
    return root


def shared_scope_root(document: dict, scope: Path | None) -> Path:
    """Reopen the compact leaf input and its inventory pin without reading ungranted sibling material."""
    if scope is None:
        raise ValueError("Shared task scope requires its original run input")
    snapshot = snapshot_assets(scope, document["run_id"]).parent
    digest, members, _ = inventory_tree(snapshot, label="Shared leaf input", reject_symlink_ancestors=True)
    if digest != document["input_digest"]:
        raise ValueError("Shared leaf input differs from the explicitly selected digest")
    request = json.loads(fixed_scope_bytes(snapshot, "request.json", members["request.json"]["sha256"]))
    inventory = request.get("attachment_inventory")
    if inventory is None or request["instance"] != document["instance"] or inventory["files"] != document["files"]:
        raise ValueError("Task scope differs from the authorized leaf input")

    root = _bound_inventory_root(snapshot, document["inventory_root"], digest)
    with fixed_file(root, ".attachment-manifest", "Attachment inventory") as (stream, details):
        if details.st_mode & 0o222 or stream.read(65) != inventory["manifest_sha256"].encode("ascii"):
            raise ValueError("Attachment inventory differs from its original manifest")
    return root


_MAX_WORKTREE_POINTER_BYTES = 4096
_MAX_WORKTREES = 1024
_MAX_ALTERNATES_BYTES = 65_536
_MAX_ALTERNATE_DIRS = 64
_MAX_ALTERNATE_DEPTH = 8
_MAX_OBJECT_DIR_ENTRIES = 512
_MAX_PACK_DIR_ENTRIES = 4096
_MAX_LOOSE_OBJECT_ENTRIES = 262_144
_MAX_GIT_META_ENTRIES = 4096
_HEX_FANOUT_RE = re.compile(r"^[0-9a-f]{2}$")
_MAX_GIT_CONFIG_STDOUT_BYTES = 65_536
_MAX_GIT_CONFIG_STDERR_BYTES = 4096


def _read_linked_worktree_root(pointer: Path) -> Path | None:
    if pointer.is_symlink():
        raise ValueError("Repository linked-worktree pointer must not be a symlink")
    if not pointer.exists():
        return None
    if not pointer.is_file():
        raise ValueError("Repository linked-worktree pointer is not a regular file")
    try:
        raw_bytes = read_regular_bytes(pointer, max_bytes=_MAX_WORKTREE_POINTER_BYTES)
        raw = os.fsdecode(raw_bytes.rstrip(b"\r\n") if sys.platform == "win32" else raw_bytes.removesuffix(b"\n"))
    except (OSError, ValueError) as error:
        raise ValueError(f"Unable to read repository linked-worktree pointer: {error}") from error
    if not raw:
        raise ValueError("Repository linked-worktree pointer is empty")
    dotgit = Path(raw)
    resolved = (pointer.parent / dotgit).resolve() if not dotgit.is_absolute() else dotgit.resolve()
    return resolved.parent.resolve()


def _worktree_gitdir_pointers(git_dir: Path, common_dir: Path) -> list[Path]:
    candidates = [git_dir / "gitdir"]
    worktrees_dir = common_dir / "worktrees"
    if worktrees_dir.is_symlink():
        raise ValueError("Repository worktrees metadata directory must not be a symlink")
    if worktrees_dir.is_dir():
        count = 0
        with os.scandir(worktrees_dir) as entries:
            for entry in entries:
                count += 1
                if count > _MAX_WORKTREES:
                    raise ValueError("Repository worktrees metadata exceeds bounded entry limit")
                entry_path = Path(entry.path)
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    raise ValueError("Repository worktrees metadata entry is invalid")
                pointer = entry_path / "gitdir"
                if not pointer.exists() and not pointer.is_symlink():
                    raise ValueError("Repository linked-worktree metadata is missing its gitdir pointer")
                candidates.append(pointer)
    return candidates


def _parse_alternate_line(raw_line: str, objects_dir: Path) -> Path | None:
    line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
    if "\r" in line:
        raise ValueError("Repository Git alternates entry contains invalid carriage return")
    if not line or line.startswith("#"):
        return None
    if line.startswith('"'):
        raise ValueError("Unsupported quoted Git alternates entry")
    candidate = Path(line)
    target = (objects_dir / candidate) if not candidate.is_absolute() else candidate
    try:
        resolved = target.resolve(strict=True)
    except OSError as error:
        raise ValueError(f"Repository Git alternate object store is unreachable: {error}") from error
    if not resolved.is_dir():
        raise ValueError("Repository Git alternate object store is not a directory")
    return resolved


def _read_alternates_entries(objects_dir: Path) -> list[Path]:
    alt_file = objects_dir / "info" / "alternates"
    if alt_file.is_symlink():
        raise ValueError("Repository Git alternates file must not be a symlink")
    if not alt_file.exists():
        return []
    if not alt_file.is_file():
        raise ValueError("Repository Git alternates entry is not a regular file")
    try:
        raw = read_regular_bytes(alt_file, max_bytes=_MAX_ALTERNATES_BYTES).decode("utf-8")
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise ValueError(f"Unable to read repository Git alternates file: {error}") from error
    if "\x00" in raw:
        raise ValueError("Repository Git alternates file contains NUL byte")
    return [resolved for raw_line in raw.split("\n") if (resolved := _parse_alternate_line(raw_line, objects_dir)) is not None]


def _seed_git_object_queue(resolved_git: Path, resolved_common: Path) -> tuple[list[tuple[Path, int]], set[Path]]:
    queue: list[tuple[Path, int]] = []
    queued: set[Path] = set()

    def _add(path: Path) -> None:
        if path not in queued:
            queued.add(path)
            queue.append((path, 0))

    for base in (resolved_git, resolved_common):
        obj_dir = base / "objects"
        if obj_dir.exists() or obj_dir.is_symlink():
            _add(obj_dir.resolve(strict=True))
    return queue, queued


def _record_store_dir(target: Path, seen: set[Path], roots: list[Path]) -> None:
    store_dir = target if target.is_dir() else target.parent
    if store_dir not in seen:
        seen.add(store_dir)
        roots.append(store_dir)


def _scan_pack_symlink_targets(
    pack_dir: Path, seen: set[Path], roots: list[Path], meta_count: list[int],
) -> None:
    count = 0
    with os.scandir(pack_dir) as entries:
        for entry in entries:
            count += 1
            if count > _MAX_PACK_DIR_ENTRIES:
                raise ValueError("Repository Git pack directory exceeds bounded entry limit")
            if entry.is_symlink():
                try:
                    resolved = Path(entry.path).resolve(strict=True)
                except OSError as error:
                    raise ValueError(f"Repository Git pack symlink is unreachable: {error}") from error
                _record_store_dir(resolved, seen, roots)
                if resolved.is_dir():
                    _collect_git_metadata_symlinks(resolved, seen, roots, meta_count, skip_objects=False)
            elif entry.is_dir(follow_symlinks=False):
                _collect_git_metadata_symlinks(Path(entry.path), seen, roots, meta_count, skip_objects=False)


def _scan_loose_object_symlink_targets(
    fanout_dir: Path, seen: set[Path], roots: list[Path], loose_count: list[int],
) -> None:
    with os.scandir(fanout_dir) as entries:
        for entry in entries:
            loose_count[0] += 1
            if loose_count[0] > _MAX_LOOSE_OBJECT_ENTRIES:
                raise ValueError("Repository Git loose object directory exceeds bounded entry limit")
            if entry.is_symlink():
                try:
                    resolved = Path(entry.path).resolve(strict=True)
                except OSError as error:
                    raise ValueError(f"Repository Git loose object symlink is unreachable: {error}") from error
                _record_store_dir(resolved, seen, roots)


def _collect_object_store_subtargets(
    objects_dir: Path,
    seen: set[Path],
    roots: list[Path],
    counters: tuple[list[int], list[int]],
) -> None:
    """Resolve redirected subdirectories (pack, info, loose-object fanouts) and loose symlinks."""
    loose_count, meta_count = counters
    count = 0
    with os.scandir(objects_dir) as entries:
        for entry in entries:
            count += 1
            if count > _MAX_OBJECT_DIR_ENTRIES:
                raise ValueError("Repository Git object directory exceeds bounded entry limit")
            is_fanout = _HEX_FANOUT_RE.fullmatch(entry.name) is not None
            if entry.is_symlink():
                try:
                    resolved = Path(entry.path).resolve(strict=True)
                except OSError as error:
                    raise ValueError(f"Repository Git object store symlink is unreachable: {error}") from error
                _record_store_dir(resolved, seen, roots)
                if not resolved.is_dir():
                    continue
                target_dir = resolved
            elif entry.is_dir(follow_symlinks=False):
                target_dir = Path(entry.path)
            else:
                continue
            if entry.name == "pack":
                _scan_pack_symlink_targets(target_dir, seen, roots, meta_count)
            elif is_fanout:
                _scan_loose_object_symlink_targets(target_dir, seen, roots, loose_count)
            else:
                _collect_git_metadata_symlinks(target_dir, seen, roots, meta_count, skip_objects=False)


def _enqueue_git_alternates(
    current: Path,
    depth: int,
    walk: tuple[set[Path], set[Path], list[tuple[Path, int]]],
    alt_count: list[int],
) -> None:
    visited_objects, queued, queue = walk
    if depth >= _MAX_ALTERNATE_DEPTH:
        alt_file = current / "info" / "alternates"
        if alt_file.exists() or alt_file.is_symlink():
            raise ValueError("Repository Git alternate object nesting exceeds depth limit")
        return
    for alt in _read_alternates_entries(current):
        alt_count[0] += 1
        if alt_count[0] > _MAX_ALTERNATE_DIRS:
            raise ValueError("Repository Git alternate object directories exceed limit")
        if alt not in visited_objects and alt not in queued:
            queued.add(alt)
            queue.append((alt, depth + 1))


def _collect_git_metadata_symlinks(
    meta_root: Path,
    seen: set[Path],
    roots: list[Path],
    meta_count: list[int],
    *,
    skip_objects: bool = True,
) -> None:
    """Recursively resolve symlinks under Git metadata dirs (including redirected subdirs and worktrees/)."""
    root_resolved = meta_root.resolve()
    stack: list[Path] = [root_resolved]
    visited_dirs: set[Path] = {root_resolved}
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if skip_objects and current == root_resolved and entry.name == "objects":
                    continue
                meta_count[0] += 1
                if meta_count[0] > _MAX_GIT_META_ENTRIES:
                    raise ValueError("Repository Git metadata directory exceeds bounded scan limit")
                if entry.is_symlink():
                    try:
                        resolved = Path(entry.path).resolve(strict=True)
                    except OSError as error:
                        raise ValueError(f"Repository Git metadata symlink is unreachable: {error}") from error
                    _record_store_dir(resolved, seen, roots)
                    if resolved.is_dir() and resolved not in visited_dirs:
                        visited_dirs.add(resolved)
                        stack.append(resolved)
                elif entry.is_dir(follow_symlinks=False):
                    sub = Path(entry.path).resolve()
                    if sub not in visited_dirs:
                        visited_dirs.add(sub)
                        stack.append(sub)


def resolve_git_physical_store_dirs(git_dir: Path, common_dir: Path | None) -> tuple[Path, ...]:
    """Return every physical Git metadata, redirected-metadata, object, redirected-object, and alternate object directory."""
    resolved_git = git_dir.resolve(strict=True)
    resolved_common = common_dir.resolve(strict=True) if common_dir is not None else resolved_git
    roots: list[Path] = [resolved_git]
    if resolved_common != resolved_git:
        roots.append(resolved_common)
    queue, queued = _seed_git_object_queue(resolved_git, resolved_common)
    seen: set[Path] = set(roots)
    visited_objects: set[Path] = set()
    alt_count = [0]
    loose_count = [0]
    meta_count = [0]
    for meta_root in (resolved_git,) if resolved_common == resolved_git else (resolved_git, resolved_common):
        _collect_git_metadata_symlinks(meta_root, seen, roots, meta_count)
    while queue:
        current, depth = queue.pop(0)
        if not current.is_dir():
            raise ValueError("Repository Git object directory is not a directory")
        if current in visited_objects:
            continue
        visited_objects.add(current)
        if current not in seen:
            seen.add(current)
            roots.append(current)
        _collect_object_store_subtargets(current, seen, roots, (loose_count, meta_count))
        _enqueue_git_alternates(current, depth, (visited_objects, queued, queue), alt_count)
    return tuple(roots)


def _kill_proc_group(proc: subprocess.Popen[bytes], job: Job | None = None) -> None:
    if job is not None:
        with suppress(OSError):
            job.terminate()
    if os.name == "posix":
        if proc.returncode is not None or proc.pid <= 0:
            return
        if hasattr(signal, "SIGCHLD") and signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
            return
        if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            try:
                os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            except ChildProcessError:
                return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            with suppress(OSError):
                os.kill(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        return
    with suppress(OSError):
        proc.kill()


def _drain_bounded_stream(stream: Any, chunks: list[bytes], limit: int) -> None:
    if stream is None:
        return
    total = 0
    while True:
        try:
            piece = stream.read(4096)
        except (OSError, ValueError):
            break
        if not piece:
            break
        if total < limit:
            chunks.append(piece[: limit - total])
            total += len(piece)


def _read_bounded_pipe_stdout_posix(stdout: Any, limit: int, deadline: float) -> bytes:
    fd = stdout.fileno()
    os.set_blocking(fd, False)
    chunks: list[bytes] = []
    total = 0
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Git configuration read timed out")
            try:
                ready = selector.select(timeout=min(0.05, remaining))
            except InterruptedError:
                continue
            if not ready:
                continue
            try:
                piece = os.read(fd, 4096)
            except BlockingIOError:
                continue
            if not piece:
                return b"".join(chunks)
            total += len(piece)
            if total > limit:
                raise ValueError("Git configuration output exceeds bounded limit")
            chunks.append(piece)


def _read_bounded_pipe_stdout_blocking(
    proc: subprocess.Popen[bytes], stdout: Any, limit: int, deadline: float, job: Job | None = None,
) -> bytes:
    timed_out = threading.Event()
    done = threading.Event()
    canceller = SyncIoCanceller()

    def _on_timeout() -> None:
        timed_out.set()
        _kill_proc_group(proc, job)
        while not done.is_set():
            canceller.cancel()
            done.wait(0.05)

    timer = threading.Timer(max(0.0, deadline - time.monotonic()), _on_timeout)
    timer.daemon = True
    timer.start()
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            if timed_out.is_set() or time.monotonic() > deadline:
                raise ValueError("Git configuration read timed out")
            try:
                piece = stdout.read(4096)
            except OSError as error:
                if timed_out.is_set():
                    raise ValueError("Git configuration read timed out") from error
                raise
            if not piece:
                if timed_out.is_set():
                    raise ValueError("Git configuration read timed out")
                return b"".join(chunks)
            total += len(piece)
            if total > limit:
                raise ValueError("Git configuration output exceeds bounded limit")
            chunks.append(piece)
    finally:
        done.set()
        timer.cancel()
        canceller.close()


def _read_bounded_pipe_stdout(
    proc: subprocess.Popen[bytes], limit: int, deadline: float, job: Job | None = None,
) -> bytes:
    stdout = proc.stdout
    if stdout is None:
        return b""
    if os.name == "posix":
        return _read_bounded_pipe_stdout_posix(stdout, limit, deadline)
    return _read_bounded_pipe_stdout_blocking(proc, stdout, limit, deadline, job=job)


def _wait_git_config_exit(
    proc: subprocess.Popen[bytes], err_thread: threading.Thread, deadline: float, job: Job | None,
) -> int:
    if os.name == "posix" and hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
        step = 0.005
        while True:
            try:
                if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                    break
            except ChildProcessError as error:
                raise ValueError("Git subprocess exit status unavailable (reaped externally or SIGCHLD ignored)") from error
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Git configuration read timed out")
            time.sleep(min(step, remaining))
            step = min(step * 2, 0.05)
        err_thread.join(timeout=min(0.2, max(0.05, deadline - time.monotonic())))
        _kill_proc_group(proc, job)
        return proc.wait()
    try:
        return proc.wait(timeout=max(0.05, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as error:
        raise ValueError("Git configuration read timed out") from error


def _wait_fd_ready(fd: int, deadline: float, timeout_msg: str) -> None:
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError(timeout_msg)
            try:
                if selector.select(timeout=min(0.05, remaining)):
                    return
            except InterruptedError:
                continue


def _run_bounded_git_config_linux(cmd: list[str], env: dict[str, str]) -> tuple[int, bytes, bytes]:
    deadline = time.monotonic() + 15.0
    proc, control_w, cleanup_r, startup_outcome, _, _, _ = processes.spawn_linux_subreaper_process(
        cmd,
        Path.cwd(),
        env,
        stdin_handle=subprocess.DEVNULL,
        stdout_handle=subprocess.PIPE,
        stderr_handle=subprocess.PIPE,
        lock_fd=None,
        deadline=deadline,
        text=False,
        detach_stderr=True,
    )
    err_chunks: list[bytes] = []
    err_thread = threading.Thread(
        target=_drain_bounded_stream, args=(proc.stderr, err_chunks, _MAX_GIT_CONFIG_STDERR_BYTES), daemon=True,
    )
    err_started = succeeded = False
    confirmed = False
    reported_rc: int | None = None
    try:
        if startup_outcome != "ok":
            raise ValueError("Git configuration read timed out")
        err_thread.start()
        err_started = True
        out = _read_bounded_pipe_stdout_posix(proc.stdout, _MAX_GIT_CONFIG_STDOUT_BYTES, deadline)
        _wait_fd_ready(cleanup_r, deadline, "Git configuration read timed out")
        succeeded = True
    finally:
        confirmed = processes.stop_linux_subreaper_process(proc, control_w, cleanup_r=cleanup_r)
        reported_rc = processes.pop_linux_subreaper_returncode(proc)
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)
        if err_started:
            err_thread.join(timeout=2.0)
        if proc.stdout is not None:
            with suppress(OSError):
                proc.stdout.close()
        if (not err_started or not err_thread.is_alive()) and proc.stderr is not None:
            with suppress(OSError):
                proc.stderr.close()
    if succeeded:
        if not confirmed or reported_rc is None:
            raise ValueError("Git configuration subprocess cleanup or exit status was unconfirmed")
        if err_started and err_thread.is_alive():
            raise ValueError("Git configuration subprocess left a surviving descendant holding stderr open")
    return reported_rc if reported_rc is not None else 1, out, b"".join(err_chunks)


def _cleanup_git_config_proc(
    proc: subprocess.Popen[bytes],
    job: Any,
    err_thread: threading.Thread,
    *,
    reaped: bool,
    err_started: bool,
) -> BaseException | None:
    job_close_error: BaseException | None = None
    if not reaped:
        _kill_proc_group(proc, job)
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)
    if job is not None:
        try:
            job.close()
        except (OSError, TimeoutError) as error:
            job_close_error = error
    if err_started:
        err_thread.join(timeout=2.0)
    if proc.stdout is not None:
        with suppress(OSError):
            proc.stdout.close()
    if (not err_started or not err_thread.is_alive()) and proc.stderr is not None:
        with suppress(OSError):
            proc.stderr.close()
    return job_close_error


def _run_bounded_git_config(cmd: list[str], env: dict[str, str]) -> tuple[int, bytes, bytes]:
    if sys.platform == "linux":
        return _run_bounded_git_config_linux(cmd, env)
    if os.name == "posix" and hasattr(signal, "SIGCHLD") and signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        raise ValueError("Git subprocess exit status unavailable (reaped externally or SIGCHLD ignored)")
    deadline = time.monotonic() + 15.0
    proc, job = spawn_in_process_job(
        lambda flags: subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
            creationflags=flags,
        )
    )
    err_chunks: list[bytes] = []
    err_thread = threading.Thread(
        target=_drain_bounded_stream, args=(proc.stderr, err_chunks, _MAX_GIT_CONFIG_STDERR_BYTES), daemon=True,
    )
    err_started = reaped = succeeded = False
    try:
        err_thread.start()
        err_started = True
        out = _read_bounded_pipe_stdout(proc, _MAX_GIT_CONFIG_STDOUT_BYTES, deadline, job=job)
        rc = _wait_git_config_exit(proc, err_thread, deadline, job)
        reaped = True
        succeeded = True
    finally:
        job_close_error = _cleanup_git_config_proc(proc, job, err_thread, reaped=reaped, err_started=err_started)
    if succeeded:
        if job_close_error is not None:
            raise ValueError(f"Git configuration subprocess Job cleanup failed: {job_close_error}") from job_close_error
        if err_started and err_thread.is_alive():
            raise ValueError("Git configuration subprocess left a surviving descendant holding stderr open")
    return rc, out, b"".join(err_chunks)


def _git_config_get_bytes(git_dir: Path, key: str, *, bool_type: bool = False) -> bytes | None:
    args = ["--git-dir", str(git_dir), "config"]
    if bool_type:
        args.append("--type=bool")
    args.extend(["--get", "-z", key])
    try:
        cmd, env = offline_git_command(git_dir, *args)
    except ValueError as error:
        raise ValueError(f"Unable to inspect repository {key} configuration: {error}") from error
    rc, stdout, stderr = _run_bounded_git_config(cmd, env)
    if rc == 0:
        return stdout.removesuffix(b"\x00")
    if rc == 1:
        return None
    detail = stderr.decode("utf-8", errors="replace").strip()
    raise ValueError(f"Unable to inspect repository {key} configuration: {detail or rc}")


def _git_config_get(git_dir: Path, key: str, *, bool_type: bool = False) -> str | None:
    raw = _git_config_get_bytes(git_dir, key, bool_type=bool_type)
    return None if raw is None else os.fsdecode(raw)


def _resolve_configured_worktree(base_dir: Path, raw_value: bytes) -> Path:
    decoded = os.fsdecode(raw_value)
    wt = Path(decoded)
    target = (base_dir / wt) if not wt.is_absolute() else wt
    try:
        resolved = target.resolve(strict=True)
    except OSError as error:
        raise ValueError(f"Configured core.worktree does not exist: {decoded!r}") from error
    if not resolved.is_dir():
        raise ValueError(f"Configured core.worktree is not a directory: {decoded!r}")
    return resolved


def _read_index_varint(data: bytes, pos: int) -> tuple[int, int] | None:
    if pos >= len(data):
        return None
    byte = data[pos]
    pos += 1
    value = byte & 0x7F
    while byte & 0x80:
        if pos >= len(data):
            return None
        byte = data[pos]
        pos += 1
        value = ((value + 1) << 7) | (byte & 0x7F)
    return value, pos


def _read_regular_prefix_nonblocking(path: Path, max_bytes: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return b""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return b""
        chunks: list[bytes] = []
        remaining = max_bytes
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    except OSError:
        return b""
    finally:
        with suppress(OSError):
            os.close(fd)


def _iter_index_stat_entries(
    index_path: Path, hash_len: int,
) -> list[tuple[bytes, int, int, int, int, int, int, int]]:
    data = _read_regular_prefix_nonblocking(index_path, 16_384)
    if len(data) < 12 or data[:4] != b"DIRC":
        return []
    version, count = struct.unpack_from(">2I", data, 4)
    if version not in (2, 3, 4) or count == 0:
        return []
    entries: list[tuple[bytes, int, int, int, int, int, int, int]] = []
    pos = 12
    prev_name = b""
    fixed_len = 40 + hash_len + 2
    for _ in range(min(count, 32)):
        if pos + fixed_len > len(data):
            break
        _, _, mt_s, mt_ns, dev32, ino32, _, uid32, gid32, size32 = struct.unpack_from(">10I", data, pos)
        flags = struct.unpack_from(">H", data, pos + 40 + hash_len)[0]
        name_pos = pos + fixed_len + (2 if version >= 3 and (flags & 0x4000) else 0)
        if version == 4:
            parsed = _read_index_varint(data, name_pos)
            if parsed is None:
                break
            strip_len, name_pos = parsed
            if strip_len > len(prev_name):
                break
            nul = data.find(b"\x00", name_pos)
            if nul < 0:
                break
            rel = prev_name[: len(prev_name) - strip_len] + data[name_pos:nul]
            pos = nul + 1
        else:
            nul = data.find(b"\x00", name_pos)
            if nul < 0:
                break
            rel = data[name_pos:nul]
            entry_len = (nul - pos) + 1
            pos = nul + 1 + ((8 - (entry_len % 8)) % 8)
        prev_name = rel
        entries.append((rel, dev32, ino32, mt_s, mt_ns, uid32, gid32, size32))
    return entries


def _safe_index_rel_parts(rel: bytes) -> tuple[str, ...] | None:
    if not rel or b"\x00" in rel:
        return None
    rel_str = os.fsdecode(rel)
    if rel_str.startswith(("/", "\\")) or (len(rel_str) >= 2 and rel_str[1] == ":" and rel_str[0].isalpha()):
        return None
    if os.name != "posix" and "\\" in rel_str:
        return None
    parts = tuple(rel_str.split("/"))
    if any(not part or part in (".", "..") for part in parts):
        return None
    return parts


def _lstat_no_intermediate_symlinks(root: Path, parts: tuple[str, ...]) -> os.stat_result | None:
    if os.name == "posix" and hasattr(os, "O_NOFOLLOW"):
        open_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        dir_fd = -1
        try:
            dir_fd = os.open(root, open_flags)
            for part in parts[:-1]:
                next_fd = os.open(part, open_flags, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            return os.lstat(parts[-1], dir_fd=dir_fd)
        except OSError:
            return None
        finally:
            if dir_fd >= 0:
                with suppress(OSError):
                    os.close(dir_fd)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    cur = root
    for part in parts[:-1]:
        cur = cur / part
        try:
            st = cur.lstat()
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode) or (getattr(st, "st_file_attributes", 0) & reparse_flag):
            return None
    try:
        return (cur / parts[-1]).lstat()
    except OSError:
        return None


def _verify_embedded_dot_git_parent(common_dir: Path) -> Path | None:
    if common_dir.name != ".git":
        return None
    main_parent = common_dir.parent.resolve()
    hash_len = 32 if _git_config_get(common_dir, "extensions.objectformat") == "sha256" else 20
    entries = _iter_index_stat_entries(common_dir / "index", hash_len)
    if not entries:
        return None
    for rel, dev32, ino32, mt_s, mt_ns, uid32, gid32, size32 in entries:
        parts = _safe_index_rel_parts(rel)
        if parts is None:
            continue
        st = _lstat_no_intermediate_symlinks(main_parent, parts)
        if st is None or not stat.S_ISREG(st.st_mode):
            continue
        if os.name == "posix":
            # Require a unique-link (st_nlink == 1) regular file with zero intermediate symlinks.
            # Match exact (dev32, ino32), or tolerate virtual st_dev drift across container/mount
            # restarts when non-zero ino32 and all remaining index stat fields match identically.
            if st.st_nlink != 1:
                continue
            exact_dev_ino = (dev32 != 0 or ino32 != 0) and (
                st.st_dev & 0xFFFFFFFF, st.st_ino & 0xFFFFFFFF,
            ) == (dev32, ino32)
            drifted_dev_match = (
                ino32 != 0
                and (st.st_ino & 0xFFFFFFFF) == ino32
                and (int(st.st_mtime) & 0xFFFFFFFF) == mt_s
                and (st.st_mtime_ns % 1_000_000_000) == mt_ns
                and (st.st_uid & 0xFFFFFFFF) == uid32
                and (st.st_gid & 0xFFFFFFFF) == gid32
                and (st.st_size & 0xFFFFFFFF) == size32
            )
            if exact_dev_ino or drifted_dev_match:
                return main_parent
        else:
            return main_parent
    return None


def _resolve_checkout_toplevel(checkout: Path) -> Path:
    resolved = checkout.resolve(strict=True)
    raw = run_bounded_git_rev_parse(resolved, "--show-toplevel")
    top = _strip_git_line_terminator(raw)
    if not top:
        raise ValueError(f"Unable to determine Git worktree top-level directory for {checkout}")
    return Path(top).resolve(strict=True)


def _git_recorded_worktrees(
    git_dir: Path, common_dir: Path, *, checkout: Path | None = None,
) -> list[Path]:
    """Collect worktree roots referenced by core.worktree, verified main .git parent, or linked-worktree pointers."""
    roots: list[Path] = []
    main_located = False
    if checkout is not None:
        toplevel = _resolve_checkout_toplevel(checkout)
        roots.append(toplevel)
        if git_dir == common_dir:
            main_located = True
    if (common_wt := _git_config_get_bytes(common_dir, "core.worktree")):
        roots.append(_resolve_configured_worktree(common_dir, common_wt))
        main_located = True
    elif not main_located and (verified_parent := _verify_embedded_dot_git_parent(common_dir)) is not None:
        roots.append(verified_parent)
        main_located = True
    if (
        git_dir != common_dir
        and (git_dir / "config.worktree").is_file()
        and (linked_wt := _git_config_get_bytes(git_dir, "core.worktree"))
    ):
        roots.append(_resolve_configured_worktree(git_dir, linked_wt))
    for pointer in _worktree_gitdir_pointers(git_dir, common_dir):
        if (root := _read_linked_worktree_root(pointer)) is not None:
            roots.append(root)
    if not main_located and _git_config_get(common_dir, "core.bare", bool_type=True) != "true":
        raise ValueError("Cannot locate main checkout for non-bare separate Git directory")
    return roots


def verify_git_store_isolation(git_dir: Path, common_dir: Path | None, *, worktree: Path | None = None) -> None:
    """Verify Git store directories are real metadata dirs that never contain a live working tree."""
    if not git_dir.is_absolute():
        raise ValueError("Invalid repository git_dir")
    resolved_git = git_dir.resolve(strict=True)
    if resolved_git != git_dir:
        raise ValueError("Repository git_dir must not contain symbolic links")
    resolved_common = resolved_git
    if common_dir is not None:
        if not common_dir.is_absolute():
            raise ValueError("Invalid repository common_dir")
        resolved_common = common_dir.resolve(strict=True)
        if resolved_common != common_dir:
            raise ValueError("Repository common_dir must not contain symbolic links")
    if not (resolved_git / "HEAD").is_file() or not (resolved_common / "objects").is_dir():
        raise ValueError("Repository git_dir is not a valid Git object store")
    store_dirs = resolve_git_physical_store_dirs(resolved_git, resolved_common)
    worktrees = _git_recorded_worktrees(resolved_git, resolved_common, checkout=worktree)
    if worktree is not None:
        worktrees.append(worktree.resolve())
    for wt in worktrees:
        if any(wt == store or wt.is_relative_to(store) for store in store_dirs):
            raise ValueError("Repository Git object store must not contain a live working tree")


def run_bounded_git_rev_parse(repository: Path, *args: str) -> bytes:
    """Run offline ``git rev-parse`` through the bounded, Job-managed runner."""
    cmd, env = offline_git_command(repository, "rev-parse", *args)
    rc, stdout, stderr = _run_bounded_git_config(cmd, env)
    if rc != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"Git rev-parse failed for {repository}: {detail or rc}")
    return stdout


def _strip_git_line_terminator(raw: bytes) -> str:
    if sys.platform == "win32" and raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n"):
        raw = raw[:-1]
    return os.fsdecode(raw)


def _git_common_dir(repository: Path) -> Path:
    raw = run_bounded_git_rev_parse(repository, "--path-format=absolute", "--git-common-dir")
    common = Path(_strip_git_line_terminator(raw))
    if not common.is_absolute() or not common.is_dir():
        raise ValueError("Invalid Git common directory")
    return common.resolve(strict=True)


def require_same_git_repository(candidate: object, registered: object) -> None:
    """Match a registered checkout or a linked worktree by Git common directory."""
    message = (
        "workspace_dir must belong to the same Git repository as the project's registered repository "
        "(registered checkout or linked worktree)."
    )
    if not isinstance(candidate, str) or not isinstance(registered, str):
        raise ValueError(message)
    if candidate == registered:
        return
    try:
        workspace = _git_common_dir(Path(candidate).resolve(strict=True))
        project = _git_common_dir(Path(registered).resolve(strict=True))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(message) from error
    if workspace != project:
        raise ValueError(message)


def resolve_git_store_dirs(repository: Path) -> tuple[Path, Path]:
    git_dir = Path(
        _strip_git_line_terminator(run_bounded_git_rev_parse(repository, "--path-format=absolute", "--git-dir"))
    ).resolve(strict=True)
    return git_dir, _git_common_dir(repository)


def verify_git_repo_store_grant(repo: dict) -> tuple[Path, Path | None]:
    """Authenticate a git-objects repo descriptor and verify store isolation before Landlock granting."""
    contracts.validate(repo, {**SCOPE_SCHEMA["properties"]["repo_view"], "$defs": SCOPE_SCHEMA["$defs"]}, "Repository view")
    record = {key: value for key, value in repo.items() if key != "materialization_sha256"}
    if canonical_sha256(record) != repo.get("materialization_sha256"):
        raise ValueError("Repository descriptor differs from its materialization")
    root = Path(repo["root"])
    manifest = repo_manifest_path(repo)
    with fixed_file(root, manifest.name, "Repository materialization") as (stream, info):
        expected = canonical_json_bytes(record)
        if info.st_mode & 0o222 or info.st_size != len(expected) or stream.read(info.st_size + 1) != expected:
            raise ValueError("Repository materialization record differs from its descriptor")
    repo_root = Path(repo["repository"])
    actual_git_dir, actual_common_dir = resolve_git_store_dirs(repo_root)
    expected_common = actual_common_dir if actual_common_dir != actual_git_dir else None
    if str(actual_git_dir) != repo["git_dir"] or (str(expected_common) if expected_common else None) != repo.get("common_dir"):
        raise ValueError("Repository git_dir differs from its source repository")
    worktree = None if repo_root.resolve() == actual_git_dir else repo_root
    verify_git_store_isolation(actual_git_dir, expected_common, worktree=worktree)
    return actual_git_dir, expected_common


def resolve_repo_isolation_dirs(repo_view: dict) -> tuple[Path, ...]:
    """Return all physical Git store dirs and live worktrees that Landlock grants must not expose."""
    repo_raw = repo_view.get("repository")
    if not isinstance(repo_raw, str):
        return ()
    repo_path = Path(repo_raw)
    if repo_view.get("mode") == "git-objects":
        git_dir, common_dir = verify_git_repo_store_grant(repo_view)
        resolved_repo = repo_path.resolve(strict=True)
    else:
        if not repo_path.exists():
            raise ValueError("Source repository directory is unavailable for Landlock isolation verification")
        resolved_repo = repo_path.resolve(strict=True)
        git_dir, actual_common = resolve_git_store_dirs(resolved_repo)
        common_dir = actual_common if actual_common != git_dir else None
    protected = list(resolve_git_physical_store_dirs(git_dir, common_dir))
    seen = set(protected)
    checkout = resolved_repo if resolved_repo != git_dir else None
    worktrees = _git_recorded_worktrees(git_dir, common_dir or git_dir, checkout=checkout)
    if checkout is not None:
        worktrees.append(checkout)
    for wt in worktrees:
        if wt not in seen:
            seen.add(wt)
            protected.append(wt)
    return tuple(protected)
