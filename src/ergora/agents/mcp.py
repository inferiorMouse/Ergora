"""Per-call MCP projection of fixed declared resources; no workspace or host-path tools."""

import asyncio
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import re
import secrets
import selectors
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from array import array
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass
from difflib import get_close_matches
from functools import wraps
from itertools import count
from pathlib import Path
from typing import Any, TypedDict, Unpack, cast

import ergora.definitions.bundles as definition_bundles
from ergora.agents.artifact_query import QueryOptions, query_artifact
from ergora.configuration import validation as contracts
from ergora.definitions import workflows
from ergora.definitions.workflows import operator_evidence_uri
from ergora.evidence.mcp_cleanup import (
    MAX_AUDIT_BYTES,
    SCOPE_SCHEMA,
    TOOLS,
    check_scope_capacity,
    fixed_scope_bytes,
    launch_tools,
    parse_audit_events,
    resolve_git_physical_store_dirs,
    resolve_git_store_dirs,
    run_bounded_git_rev_parse,
    snapshot_assets,
    verify_git_repo_store_grant,
    verify_git_store_isolation,
)
from ergora.evidence.mcp_cleanup import MAX_SCOPE_BYTES as MAX_SCOPE_BYTES
from ergora.evidence.mcp_cleanup import read_scope as read_scope
from ergora.evidence.mcp_cleanup import repo_manifest_path as repo_manifest_path
from ergora.evidence.mcp_cleanup import shared_scope_root as shared_scope_root
from ergora.evidence.mcp_cleanup import verify_cleanup as verify_cleanup
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.runtime import processes
from ergora.runtime.windows_job import Job, SyncIoCanceller, spawn_in_process_job
from ergora.storage.artifact_query import MAX_SECONDS, bounded_integer, select_query_target
from ergora.storage.artifacts import LocalReadOnlyArtifactStore, VerifiedBlockFile
from ergora.storage.assets import (
    fixed_directory,
    fixed_file,
    fsync_directory,
    pinned_directory,
    rename_exclusive,
    write_atomic_bytes,
)
from ergora.storage.git import offline_git_command

_MAX_RESOURCE_BYTES = 10_000_000
_MAX_EXTERNAL_LINE_INDEX_BYTES = 10 << 20
_PAGE_BYTES = 65_536
_REPO_BYTES = 128 << 20
_GIT_TREE_LIMIT = 64 << 20
_GIT_LRU_MAX_BLOBS = 64
_GIT_LRU_MAX_BYTES = 32 << 20
_SCAN_BYTES = 8 << 20
_GIT_LRU_SINGLE_MAX = _SCAN_BYTES
_GIT_OID_RE = re.compile(r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_QUERIES = 256
_GREP_PREVIEW_BYTES = 160
_LINE_BREAK_RE = re.compile(rb"\r\n|\n|\r")
_MAX_UNREAD_RANGES = 16


def check_available() -> None:
    if sys.platform != "linux":
        raise ValueError("Native task MCP currently requires Linux no-follow file descriptors; use WSL2")
    if importlib.util.find_spec("mcp") is None:
        raise ValueError("Task MCP requires the optional dependency: pip install 'ergora[task-mcp]'")


def _attachment_labels(uninlined: list[tuple[str, str]]) -> list[str]:
    """Keep plain bundle-relative paths unless uninlined URIs collide on name."""
    counts: dict[str, int] = {}
    for _, name in uninlined:
        counts[name] = counts.get(name, 0) + 1
    disambiguated = {uri for uri, name in uninlined if counts[name] > 1}
    pending = set(disambiguated)
    while pending:
        pending = {uri for uri, name in uninlined if uri not in disambiguated and name in pending}
        disambiguated.update(pending)
    return sorted(uri if uri in disambiguated else name for uri, name in uninlined)


def uninlined_skill_attachments(
    store_root: Path | str,
    leaf: dict[str, Any],
    *,
    bundle_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> list[str]:
    """Deterministically list non-inlined Skill attachment paths without Linux-only checks."""
    cache = {} if bundle_cache is None else bundle_cache
    projected = workflows.projected_resources(Path(store_root), leaf, cache)
    uninlined: list[tuple[str, str]] = [
        (uri, str(item["name"]))
        for uri, item in projected.items()
        if not _is_inlined_in_prompt(uri, item)
    ]
    return _attachment_labels(uninlined)


def _backend_modes(label: str, supported_modes: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if supported_modes is not None:
        return tuple(supported_modes)
    import ergora.agents.backends as agent_backends

    try:
        return agent_backends.supported_modes(label)
    except ValueError:
        return ()


def text_only_skill_attachment_remediation(
    tool: str,
    *,
    supported_modes: tuple[str, ...] | list[str] | None = None,
    platform: str | None = None,
    task_mcp_available: bool | None = None,
) -> str:
    """Return accurate backend- and OS-aware remediation for unreadable text-only Skill attachments."""
    current_platform = sys.platform if platform is None else platform
    label = tool.strip() if isinstance(tool, str) and tool.strip() else "the selected backend"
    modes = _backend_modes(label, supported_modes)
    if current_platform != "linux":
        if "task-mcp" in modes:
            return (
                "Inline required guidance into SKILL.md for portable text-only execution, "
                "or run on Linux/WSL2 where attachment delivery modes are available."
            )
        return (
            "Inline required guidance into SKILL.md for portable text-only execution, "
            "or run on Linux/WSL2 with an attachment-capable backend such as codex or claude-code "
            f"({label} does not expose fixed Skill attachments)."
        )
    mcp_installed = (importlib.util.find_spec("mcp") is not None) if task_mcp_available is None else task_mcp_available
    if "task-mcp" in modes:
        action = (
            f"Use --mode task-mcp with {label}"
            if mcp_installed
            else f"Install 'ergora[task-mcp]' (pip install 'ergora[task-mcp]') and use --mode task-mcp with {label}"
        )
        return (
            f"{action} on Linux to expose fixed Skill attachments, "
            "or inline required guidance into SKILL.md for portable text-only execution."
        )
    prereq = "" if mcp_installed else "install the optional MCP extra and "
    return (
        f"Inline required guidance into SKILL.md for portable text-only execution "
        f"({label} does not expose fixed Skill attachments; {prereq}use a Linux attachment-capable backend "
        "such as codex or claude-code if attachments must remain external)."
    )


def text_only_skill_attachment_diagnostic(
    leaf_path: str,
    attachments: list[str],
    *,
    tool: str,
    platform: str | None = None,
    task_mcp_available: bool | None = None,
) -> dict[str, Any]:
    """Build a non-blocking diagnostic entry for Skill attachments unreadable in text-only mode."""
    shown = ", ".join(attachments[:6])
    extra = f" (+{len(attachments) - 6} more)" if len(attachments) > 6 else ""
    return {
        "code": "text_only_unreadable_skill_attachments",
        "severity": "warning",
        "leaf": leaf_path,
        "tool": tool,
        "attachments": list(attachments),
        "message": (
            f"Leaf {leaf_path} in text-only mode cannot read {len(attachments)} uninlined "
            f"Skill attachment(s): {shown}{extra}."
        ),
        "remediation": text_only_skill_attachment_remediation(
            tool, platform=platform, task_mcp_available=task_mcp_available,
        ),
    }


def _scope_resources(assets: Path, leaf: dict, request: dict) -> dict:
    projected = workflows.projected_resources(assets, leaf, {}, "Task MCP", for_scope=True)
    for ordinal, evidence in enumerate(request.get("operator_evidence", ()), 1):
        uri = evidence["uri"]
        if (uri != operator_evidence_uri(ordinal, evidence["sha256"]) or evidence["ordinal"] != ordinal
                or uri in projected):
            raise ValueError("Task MCP operator evidence URI differs from its unique sealed member")
        source = {key: evidence[key] for key in ("ordinal", "name", "sha256", "size")}
        projected[uri] = {"bundle": assets, "name": uri, "sha256": evidence["sha256"],
                          "sources": [{"kind": "operator_evidence", **source}]}
    return projected


def _local_scope_entries(prepared: dict, leaf: dict, run_id: str, destination: Path, reference_input: bool) -> dict:
    assets = Path(prepared["path"]) / "assets"
    if reference_input:
        if assets.absolute() != snapshot_assets(destination, run_id).absolute():
            raise ValueError("Task MCP file-backed scope requires the original run input snapshot")
        with fixed_directory(assets, "Task MCP"):
            pass  # Check the entire input path even when the leaf has no resources.
    projected = _scope_resources(assets, leaf, prepared["request"])
    entries = {}
    for uri, item in projected.items():
        if reference_input:
            path = item["bundle"] / item["name"]
            asset_path = path.relative_to(assets).as_posix()
            name = (Path(f"{run_id}.input") / "assets" / asset_path).as_posix()
            with fixed_file(destination.parent, name, "Task MCP") as (_, details):
                entry = {"size": details.st_size, "asset_path": asset_path}
        else:
            content = fixed_scope_bytes(item["bundle"], item["name"], item["sha256"])
            entry = {"size": len(content), "content_base64": base64.b64encode(content).decode("ascii")}
        entries[uri] = {**entry, "sha256": item["sha256"], "sources": item["sources"]}
    return entries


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


def _verify_selected_objects_exist(
    store: "_GitObjectStore",
    objects: dict[str, tuple[str, int]],
    paths: list[str] | None,
) -> None:
    if paths:
        wanted = set(paths)
        covered: set[str] = set()
        for name in objects:
            if name in wanted:
                covered.add(name)
            idx = name.find("/")
            while idx >= 0:
                prefix = name[:idx]
                if prefix in wanted:
                    covered.add(prefix)
                idx = name.find("/", idx + 1)
            if len(covered) == len(wanted):
                break
        for path in paths:
            if path not in covered:
                raise ValueError(f"Repository selection has no ordinary files: {path}")
    store.verify_blobs_present(objects)


def _verify_git_object_descriptor(
    repo: dict,
    *,
    check_git: bool,
    check_store_isolation: bool = True,
    verify_blobs: bool = False,
) -> None:
    git_dir = Path(repo["git_dir"])
    common_raw = repo.get("common_dir")
    common_dir = Path(common_raw) if common_raw is not None else None
    repo_root = Path(repo["repository"])
    if check_store_isolation:
        worktree = None if (not repo_root.exists() or repo_root.resolve() == git_dir.resolve()) else repo_root
        verify_git_store_isolation(git_dir, common_dir, worktree=worktree)
    if not check_git:
        return
    actual_git_dir, actual_common_dir = resolve_git_store_dirs(repo_root)
    expected_common = actual_common_dir if actual_common_dir != actual_git_dir else None
    if str(actual_git_dir) != repo["git_dir"] or (str(expected_common) if expected_common else None) != common_raw:
        raise ValueError("Repository git_dir differs from its source repository")
    verify_git_store_isolation(
        actual_git_dir, expected_common, worktree=None if repo_root.resolve() == actual_git_dir else repo_root,
    )
    store = _GitObjectStore(actual_git_dir)
    try:
        objects = store.index_objects(repo["commit"], repo["paths"], repo.get("overlay", {}), repo["tree_sha"])
        if _git_inventory_sha256(objects) != repo["inventory_sha256"]:
            raise ValueError("Repository materialization inventory differs from its descriptor")
        _verify_selected_objects_exist(store, objects, repo["paths"])
        if verify_blobs:
            store.verify_blobs_content(objects)
    finally:
        store.close()


def _repo_files(
    repository: Path,
    commit: str,
    paths: list[str] | None,
    overlay: dict[str, str],
    staging: Path | None,
) -> dict[str, dict[str, Any]]:
    if run_bounded_git_rev_parse(repository, "--verify", commit + "^{commit}").decode("ascii").rstrip("\r\n") != commit:
        raise ValueError("Repository view requires a commit object")
    tree_sha = run_bounded_git_rev_parse(repository, "--verify", commit + "^{tree}").decode("ascii").rstrip("\r\n")
    git_dir, _common_dir = resolve_git_store_dirs(repository)
    store = _GitObjectStore(git_dir)
    try:
        objects = store.index_objects(commit, paths, overlay, tree_sha, max_blob_size=_REPO_BYTES)
        if len(objects) > 4096 or sum(size for _, size in objects.values()) > _REPO_BYTES:
            raise ValueError("Repository view exceeds its bounded inventory")
        _verify_selected_objects_exist(store, objects, paths)
        files: dict[str, dict[str, Any]] = {}
        for name, (blob, size) in objects.items():
            relative = definition_bundles.relative_path(name, "Repository view")
            content = store.read_blob_bytes_bounded(blob, size, max_bytes=_REPO_BYTES)
            files[name] = {"size": size, "sha256": hashlib.sha256(content).hexdigest()}
            if staging is not None:
                target = staging / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                write_atomic_bytes(target, content, mode=0o400, exclusive=True)
        return files
    finally:
        store.close()


def verify_repo_materialization(
    repo: dict,
    *,
    check_git: bool = False,
    check_store_isolation: bool = True,
    verify_blobs: bool = False,
) -> None:
    """Match the complete descriptor to its immutable publication and the host-selected Git objects."""
    contracts.validate(repo, {**SCOPE_SCHEMA["properties"]["repo_view"], "$defs": SCOPE_SCHEMA["$defs"]}, "Repository view")
    record = {key: value for key, value in repo.items() if key != "materialization_sha256"}
    digest = canonical_sha256(record)
    if digest != repo.get("materialization_sha256"):
        raise ValueError("Repository descriptor differs from its materialization")
    root = Path(repo["root"])
    if not root.is_absolute() or root.is_relative_to(Path(repo["repository"])):
        raise ValueError("Invalid repository materialization root")
    manifest = repo_manifest_path(repo)
    try:
        with fixed_file(root, manifest.name, "Repository materialization") as (stream, info):
            expected = canonical_json_bytes(record)
            if info.st_mode & 0o222 or info.st_size != len(expected) or stream.read(info.st_size + 1) != expected:
                raise ValueError("Repository materialization record differs from its descriptor")
    except FileNotFoundError as error:
        raise ValueError("Repository materialization record is missing") from error
    overlay = repo.get("overlay", {})
    if repo.get("overlay_sha256") != (canonical_sha256(overlay) if overlay else None):
        raise ValueError("Repository overlay differs from its frozen selection")
    if repo.get("mode") == "git-objects":
        _verify_git_object_descriptor(
            repo, check_git=check_git, check_store_isolation=check_store_isolation, verify_blobs=verify_blobs,
        )
    elif check_git and _repo_files(Path(repo["repository"]), repo["commit"], repo["paths"], overlay, None) != repo["files"]:
        raise ValueError("Repository materialization differs from its reserved Git objects")


def _build_git_object_record(
    repository: Path,
    commit: str,
    destination: Path,
    paths: list[str] | None,
    overlay: dict[str, str],
) -> dict[str, Any]:
    if run_bounded_git_rev_parse(repository, "--verify", commit + "^{commit}").strip().decode("ascii") != commit:
        raise ValueError("Repository view requires a commit object")
    tree_sha = run_bounded_git_rev_parse(repository, "--verify", commit + "^{tree}").strip().decode("ascii")
    git_dir, common_dir = resolve_git_store_dirs(repository)
    expected_common = common_dir if common_dir != git_dir else None
    verify_git_store_isolation(git_dir, expected_common, worktree=None if repository.resolve() == git_dir else repository)
    store = _GitObjectStore(git_dir)
    try:
        objects = store.index_objects(commit, paths, overlay, tree_sha)
        _verify_selected_objects_exist(store, objects, paths)
    finally:
        store.close()
    record: dict[str, Any] = {
        "mode": "git-objects",
        "repository": str(repository),
        "git_dir": str(git_dir),
        "root": str(destination),
        "commit": commit,
        "tree_sha": tree_sha,
        "inventory_sha256": _git_inventory_sha256(objects),
        "paths": paths,
    }
    if common_dir != git_dir:
        record["common_dir"] = str(common_dir)
    if overlay:
        record.update(overlay=dict(overlay), overlay_sha256=canonical_sha256(overlay))
    return record


def _normalize_repo_view_args(
    repository: Path,
    commit: str,
    destination: Path,
    paths: list[str] | None,
) -> tuple[Path, Path, list[str] | None]:
    if not _GIT_OID_RE.fullmatch(commit):
        raise ValueError("Repository view requires a full commit OID")
    resolved_repo = repository.resolve(strict=True)
    abs_dest = destination.absolute()
    if abs_dest.resolve().is_relative_to(resolved_repo):
        raise ValueError("Repository view storage must be outside the source repository")
    for name in paths or ():
        definition_bundles.relative_path(name, "Repository view")
    return resolved_repo, abs_dest, sorted(set(paths)) if paths is not None else None


def _publish_repo_descriptor(
    repository: Path,
    destination: Path,
    build_record: Callable[[Path], dict[str, Any]],
) -> dict:
    with pinned_directory(destination.parent) as parent:
        base = Path(f"/proc/self/fd/{parent}") if parent is not None else destination.parent
        if parent is not None:
            owner = os.fstat(parent)
            if owner.st_uid != os.geteuid() or owner.st_mode & 0o022:
                raise ValueError("Repository view publication requires a private host-owned parent")
        if base.resolve(strict=True).is_relative_to(repository):
            raise ValueError("Repository view storage must be outside the source repository")
        with tempfile.TemporaryDirectory(dir=base) as scratch:
            staging = Path(scratch)
            record = build_record(staging)
            descriptor = {**record, "materialization_sha256": canonical_sha256(record)}
            contracts.validate(descriptor, {**SCOPE_SCHEMA["properties"]["repo_view"], "$defs": SCOPE_SCHEMA["$defs"]}, "Repository view")
            check_scope_capacity({"repo_view": descriptor})
            write_atomic_bytes(staging / repo_manifest_path(descriptor).name, canonical_json_bytes(record),
                               mode=0o400, exclusive=True)
            for directory, _, _ in os.walk(staging, topdown=False):
                os.chmod(directory, 0o500)
            if parent is None:
                rename_exclusive(staging, destination)
            else:
                rename_exclusive(Path(staging.name), Path(destination.name), dir_fd=parent)
                os.fsync(parent)
    return descriptor


class _OversizedGitBlobError(ValueError):
    """Raised when a selected blob exceeds the single-blob zero-copy read ceiling."""


def materialize_repo_view(
    repository: Path,
    commit: str,
    destination: Path,
    *,
    paths: list[str] | None = None,
    overlay: dict[str, str] | None = None,
) -> dict:
    """Publish a pinned zero-copy Git-object view, falling back to sealed streaming for >8 MiB files.

    Zero-copy views reference pinned commit/tree/blob OIDs in the source Git store without creating
    Git reachability refs; pruning unreachable or overlay objects invalidates the view and causes
    fail-closed verification on subsequent reload or retry.
    """
    resolved_repo, abs_dest, clean_paths = _normalize_repo_view_args(repository, commit, destination, paths)
    clean_overlay = dict(overlay) if overlay else {}
    try:
        return _publish_repo_descriptor(
            resolved_repo,
            abs_dest,
            lambda _staging: _build_git_object_record(resolved_repo, commit, abs_dest, clean_paths, clean_overlay),
        )
    except _OversizedGitBlobError:
        return materialize_sealed_repo_view(
            repository, commit, destination, paths=paths, overlay=overlay,
        )


def materialize_sealed_repo_view(
    repository: Path,
    commit: str,
    destination: Path,
    *,
    paths: list[str] | None = None,
    overlay: dict[str, str] | None = None,
) -> dict:
    """Publish a legacy sealed-files repository snapshot copying ordinary blobs to disk."""
    resolved_repo, abs_dest, clean_paths = _normalize_repo_view_args(repository, commit, destination, paths)
    clean_overlay = dict(overlay) if overlay else {}

    def _build_sealed(staging: Path) -> dict[str, Any]:
        files = _repo_files(resolved_repo, commit, clean_paths, clean_overlay, staging)
        record: dict[str, Any] = {
            "repository": str(resolved_repo), "root": str(abs_dest), "commit": commit, "paths": clean_paths, "files": files,
        }
        if clean_overlay:
            record.update(overlay=clean_overlay, overlay_sha256=canonical_sha256(clean_overlay))
        return record

    return _publish_repo_descriptor(resolved_repo, abs_dest, _build_sealed)


def scope_tools(external_artifacts: dict | None, repo_view: dict | None) -> list[str]:
    return sorted([*TOOLS, *(["query"] if external_artifacts else []), *(["grep"] if repo_view is not None else [])])


class ScopeMounts(TypedDict, total=False):
    external_artifacts: dict | None
    repo_view: dict | None
    max_response_bytes: int | None


class GrepOptions(TypedDict, total=False):
    ignore_case: bool
    cursor: int
    max_scan_bytes: int
    max_hits: int


@dataclass(frozen=True, slots=True)
class _GrepQuery:
    selected_uris: list[str]
    total_bytes: int
    needle: bytes
    ignore_case: bool
    cursor: int
    max_scan_bytes: int
    max_hits: int


def _serialized_response_bytes(payload: dict) -> int:
    """Upper bound on MCP JSON tool-output UTF-8 byte length (matches indent=2 wire format)."""
    return len(json.dumps(payload, indent=2, ensure_ascii=True).encode("utf-8"))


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
        return 1 + self.line_offsets[block_idx] + _line_break_count(block[:local], block[local:local + 1])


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
        self.line_offsets.append(self.line_offsets[-1] + _line_break_count(block))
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


def _merge_byte_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    merged = [min(spans)]
    for start, finish in sorted(spans)[1:]:
        prev_start, prev_finish = merged[-1]
        if start <= prev_finish:
            merged[-1] = (prev_start, max(prev_finish, finish))
        else:
            merged.append((start, finish))
    return merged


def _unread_line_ranges(
    size: int,
    spans: list[tuple[int, int]],
    line_index: _LineIndex,
    read_block: Callable[[int, int], bytes],
) -> list[list[int]]:
    missing: list[tuple[int, int]] = []
    if not spans:
        if size > 0:
            missing.append((0, size))
    else:
        cursor = 0
        for start, finish in sorted(spans):
            if start > cursor:
                missing.append((cursor, start))
            cursor = max(cursor, finish)
        if cursor < size:
            missing.append((cursor, size))
    if not missing:
        return []
    merged: list[list[int]] = []
    for start, finish in missing:
        first_line = line_index.line_at_offset(start, read_block)
        last_line = line_index.line_at_offset(finish - 1, read_block)
        if merged and first_line <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], last_line)
        else:
            merged.append([first_line, last_line])
    if len(merged) > _MAX_UNREAD_RANGES:
        merged = [*merged[:_MAX_UNREAD_RANGES - 1], [merged[_MAX_UNREAD_RANGES - 1][0], merged[-1][1]]]
    return merged


def _chunk_ends_line(chunk: bytes, end: int, size: int, next_byte: bytes) -> bool:
    return end == size or chunk.endswith(b"\n") or (chunk.endswith(b"\r") and next_byte != b"\n")


def _complete_line_ends(valid_bytes: bytes, offset: int, size: int, next_byte: bytes) -> list[int]:
    total = len(valid_bytes)
    ends = [
        match.end()
        for match in _LINE_BREAK_RE.finditer(valid_bytes)
        if not (match.end() == total and valid_bytes.endswith(b"\r") and offset + total < size and next_byte == b"\n")
    ]
    if offset + total == size and (not ends or ends[-1] != total):
        ends.append(total)
    return ends


@dataclass(slots=True)
class _ReadContext:
    uri: str
    details: dict
    offset: int
    size: int
    window: bytes
    window_truncated: bool
    peek_byte: bytes
    limit: int
    enforce_limit: bool
    snap_lines: bool
    line_index: _LineIndex | None
    start_line_at_offset: int | None
    prior_spans: list[tuple[int, int]] | None
    read_block: Callable[[int, int], bytes]


def _read_payload(ctx: _ReadContext, chunk: bytes, *, binary: bool = False, line_truncated: bool = False) -> dict:
    end = ctx.offset + len(chunk)
    eof = end == ctx.size
    payload: dict[str, Any] = {
        "uri": ctx.uri,
        "sha256": ctx.details["sha256"],
        "size": ctx.size,
        **{k: ctx.details[k] for k in ("commit", "overlay_sha256") if k in ctx.details},
        "offset": ctx.offset,
        "encoding": "base64" if binary else "utf-8",
        "content": base64.b64encode(chunk).decode("ascii") if binary else chunk.decode("utf-8"),
        "next_offset": end if end < ctx.size else None,
        "start_line": None,
        "end_line": None,
        "total_lines": None,
        "next_line": None,
        "eof": eof,
    }
    if ctx.prior_spans is not None and ctx.line_index is not None:
        spans = _merge_byte_spans([*ctx.prior_spans, (ctx.offset, end)])
        payload["unread_ranges"] = _unread_line_ranges(ctx.size, spans, ctx.line_index, ctx.read_block)
    if binary:
        return payload
    payload["total_lines"] = ctx.line_index.total_lines if ctx.line_index is not None else (0 if ctx.size == 0 else None)
    if chunk:
        start_line = ctx.start_line_at_offset
        end_line = (start_line + _line_break_count(chunk[:-1], chunk[-1:])) if start_line is not None else None
        next_byte = ctx.window[len(chunk):len(chunk) + 1] if len(chunk) < len(ctx.window) else ctx.peek_byte
        ended_line = _chunk_ends_line(chunk, end, ctx.size, next_byte)
        payload["start_line"] = start_line
        payload["end_line"] = end_line
        if not eof and not line_truncated and ended_line and end_line is not None and ctx.line_index is not None:
            payload["next_line"] = end_line + 1
    if line_truncated:
        payload["line_truncated"] = True
    return payload


def _decode_utf8_prefix(window: bytes, *, allow_tail_trim: bool) -> str | None:
    try:
        return window.decode("utf-8")
    except UnicodeDecodeError as exc:
        if not allow_tail_trim or exc.reason != "unexpected end of data" or exc.end != len(window) or exc.start == 0:
            return None
        try:
            return window[:exc.start].decode("utf-8")
        except UnicodeDecodeError:
            return None


def _is_incomplete_utf8_start(window: bytes, lookahead: bytes = b"") -> bool:
    try:
        window.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.reason != "unexpected end of data" or exc.start != 0 or exc.end != len(window):
            return False
        if not lookahead:
            return True
        combined = window + lookahead
        try:
            combined.decode("utf-8")
            return True
        except UnicodeDecodeError as next_exc:
            return next_exc.start > 0
    return False


def _promote_coverage_transition(ctx: _ReadContext, valid_bytes: bytes, line_ends: list[int], best_idx: int) -> int:
    if not ctx.prior_spans:
        return best_idx

    def fits(k: int) -> bool:
        return _serialized_response_bytes(_read_payload(ctx, valid_bytes[:line_ends[k - 1]])) <= ctx.limit

    for prior_start, _ in ctx.prior_spans:
        if prior_start <= ctx.offset:
            continue
        k = bisect_left(line_ends, prior_start - ctx.offset) + 1
        if best_idx < k <= len(line_ends) and fits(k):
            best_idx = k + _max_fitting(len(line_ends) - k, lambda delta, base=k: fits(base + delta))
    return best_idx


def _fit_utf8_chars(ctx: _ReadContext, text: str, *, line_truncated: bool) -> dict:
    lo = _max_fitting(
        len(text),
        lambda mid: _serialized_response_bytes(
            _read_payload(ctx, text[:mid].encode("utf-8"), line_truncated=line_truncated)
        ) <= ctx.limit,
    )
    if lo > 1 and lo < len(text) and text[lo - 1] == "\r" and text[lo] == "\n":
        lo -= 1
    fitted = _read_payload(ctx, text[:lo].encode("utf-8"), line_truncated=line_truncated)
    if (text and lo == 0) or _serialized_response_bytes(fitted) > ctx.limit:
        raise ValueError("Task MCP read response metadata exceeds response byte limit")
    return fitted


def _fit_snapped_utf8(ctx: _ReadContext, text: str, *, bounded: bool) -> dict:
    valid_bytes = text.encode("utf-8")
    tail_next = ctx.window[len(valid_bytes):len(valid_bytes) + 1] if len(valid_bytes) < len(ctx.window) else ctx.peek_byte
    line_ends = _complete_line_ends(valid_bytes, ctx.offset, ctx.size, tail_next)
    if line_ends:
        full_complete = _read_payload(ctx, valid_bytes[:line_ends[-1]])
        if not bounded or _serialized_response_bytes(full_complete) <= ctx.limit:
            return full_complete
        best_idx = _max_fitting(
            len(line_ends),
            lambda k: _serialized_response_bytes(_read_payload(ctx, valid_bytes[:line_ends[k - 1]])) <= ctx.limit,
        )
        best_idx = _promote_coverage_transition(ctx, valid_bytes, line_ends, best_idx)
        if best_idx > 0:
            return _read_payload(ctx, valid_bytes[:line_ends[best_idx - 1]])
    single_line = valid_bytes[:line_ends[0]] if line_ends else valid_bytes
    if len(single_line) > 1 and single_line.endswith(b"\r") and ctx.offset + len(single_line) < ctx.size:
        after = ctx.window[len(single_line):len(single_line) + 1] if len(single_line) < len(ctx.window) else ctx.peek_byte
        if after == b"\n":
            single_line = single_line[:-1]
    if not bounded:
        return _read_payload(ctx, single_line, line_truncated=True)
    return _fit_utf8_chars(ctx, single_line.decode("utf-8"), line_truncated=True)


def _fit_unsnapped_utf8(ctx: _ReadContext, *, bounded: bool, allow_trim: bool) -> dict | None:
    exact_text = _decode_utf8_prefix(ctx.window, allow_tail_trim=False)
    if exact_text is not None:
        payload = _read_payload(ctx, ctx.window)
        if not bounded or _serialized_response_bytes(payload) <= ctx.limit:
            return payload
        return _fit_utf8_chars(ctx, exact_text, line_truncated=False)
    if bounded and _serialized_response_bytes(_read_payload(ctx, ctx.window, binary=True)) > ctx.limit:
        trimmed_text = _decode_utf8_prefix(ctx.window, allow_tail_trim=allow_trim)
        if trimmed_text is not None:
            return _fit_utf8_chars(ctx, trimmed_text, line_truncated=False)
    return None


def _fit_binary_payload(ctx: _ReadContext, *, bounded: bool) -> dict:
    binary = _read_payload(ctx, ctx.window, binary=True)
    if not bounded or _serialized_response_bytes(binary) <= ctx.limit:
        return binary
    lo = _max_fitting(
        len(ctx.window),
        lambda mid: _serialized_response_bytes(_read_payload(ctx, ctx.window[:mid], binary=True)) <= ctx.limit,
    )
    fitted = _read_payload(ctx, ctx.window[:lo], binary=True)
    if (ctx.window and lo == 0) or _serialized_response_bytes(fitted) > ctx.limit:
        raise ValueError("Task MCP read response metadata exceeds response byte limit")
    return fitted


def _fit_read_payload(ctx: _ReadContext) -> dict:
    bounded = ctx.enforce_limit
    if not ctx.window:
        payload = _read_payload(ctx, b"")
        if bounded and _serialized_response_bytes(payload) > ctx.limit:
            raise ValueError("Task MCP read response metadata exceeds response byte limit")
        return payload
    allow_trim = ctx.window_truncated and (ctx.offset + len(ctx.window) < ctx.size)
    if ctx.snap_lines:
        text = _decode_utf8_prefix(ctx.window, allow_tail_trim=allow_trim)
        if text is not None:
            return _fit_snapped_utf8(ctx, text, bounded=bounded)
    elif (fitted := _fit_unsnapped_utf8(ctx, bounded=bounded, allow_trim=allow_trim)) is not None:
        return fitted
    return _fit_binary_payload(ctx, bounded=bounded)


def freeze(prepared: dict, run_id: str, destination: Path, *, reference_input: bool = False,
           **mounts: Unpack[ScopeMounts]) -> dict:
    """Consume an already-verified input and freeze only the selected structural chain."""
    if unknown := mounts.keys() - ScopeMounts.__annotations__.keys():
        raise TypeError(f"Unknown Task MCP scope options: {sorted(unknown)}")
    external_artifacts, repo_view = mounts.get("external_artifacts"), mounts.get("repo_view")
    max_response_bytes = mounts.get("max_response_bytes")
    leaf = next(item for item in prepared["composition"]["instances"] if item["path"] == prepared["request"]["instance"])
    inventory = prepared["request"].get("attachment_inventory")
    if inventory is not None:
        if Path(prepared["path"]).absolute() != snapshot_assets(destination, run_id).parent.absolute():
            raise ValueError("Shared task scope requires its original run input")
        entries = inventory["files"]
    else:
        check_available()
        entries = _local_scope_entries(prepared, leaf, run_id, destination, reference_input)
    document = {"schema_version": 2 if inventory is not None else 1, "kind": "task-mcp-scope", "run_id": run_id,
                "input_digest": prepared["digest"], "instance": leaf["path"], "tools": TOOLS,
                "files": dict(sorted(entries.items()))}
    if max_response_bytes is not None:
        document["max_response_bytes"] = max_response_bytes
    if external_artifacts is not None:
        document["external_artifacts"] = external_artifacts
    if repo_view is not None:
        if "workspace" not in leaf["permissions"]["read"]:
            raise ValueError("Repository view requires an explicit workspace read grant")
        document["repo_view"] = repo_view
    document["tools"] = scope_tools(external_artifacts, repo_view)
    if inventory is not None:
        document["inventory_root"] = workflows.inventory_locator(Path(prepared["path"]), prepared["inventory_root"])
    with ResourceView(document, scope=destination):
        pass
    encoded = json.dumps(document, sort_keys=True, ensure_ascii=False).encode("utf-8")
    if external_artifacts:
        destination.with_name(run_id + ".queries").mkdir(mode=0o700, exist_ok=True)
    write_atomic_bytes(destination, encoded, mode=0o600, exclusive=True)
    return {"path": str(destination), "sha256": hashlib.sha256(encoded).hexdigest(),
            "files": len(entries) + len(external_artifacts or {}) + len((repo_view or {}).get("files", {})),
            "input_digest": prepared["digest"], "instance": leaf["path"]}


def _is_inlined_in_prompt(uri: str, details: dict) -> bool:
    """Return True when a scope URI is already delivered verbatim in the sealed prompt."""
    return any("definition" in source and uri in (source["uri"], source["uri"] + "/SKILL.md")
               for source in details["sources"])


def _check_resource_sources(uri: str, details: dict) -> None:
    sources = details["sources"]
    evidence = [source for source in sources if source.get("kind") == "operator_evidence"]
    if not evidence and not uri.startswith("operator-evidence/"):
        return
    if len(evidence) != 1 or len(sources) != 1:
        raise ValueError("Task MCP operator evidence requires its own read-only source")
    source = evidence[0]
    if (uri != operator_evidence_uri(source["ordinal"], source["sha256"])
            or source["sha256"] != details["sha256"] or source["size"] != details["size"]
            or details.get("asset_path", uri) != uri):
        raise ValueError("Task MCP operator evidence differs from its sealed source")


def _line_break_count(chunk: bytes, next_byte: bytes = b"") -> int:
    breaks = chunk.count(b"\n") + chunk.count(b"\r") - chunk.count(b"\r\n")
    if next_byte == b"\n" and chunk.endswith(b"\r"):
        breaks -= 1
    return breaks


class _SnapshotResource:
    """Keep the verified hash table of a bounded task snapshot in memory."""

    def __init__(self, root: Path, name: str, size: int, expected: str, *, sealed: bool = False):
        self.file = VerifiedBlockFile(root, name, _PAGE_BYTES, sealed, "Task MCP")
        self.size = size
        self.blocks: list[bytes] = []
        builder = _LineIndexBuilder()
        with self.file.open(size) as source:
            if source.scan(self.blocks.append, on_block=builder.feed) != expected:
                raise ValueError("Task MCP snapshot resource differs from its scope identity")
        self.line_index = builder.finish(size)
        self.line_offsets = self.line_index.line_offsets

    def read(self, start: int, end: int) -> bytes:
        with self.file.open(self.size) as source:
            return source.read(start, end, self.blocks.__getitem__)

    def read_cached(self, start: int, end: int, cache: dict[int, bytes]) -> bytes:
        if start == end:
            return b""
        first, last = start // _PAGE_BYTES, (end - 1) // _PAGE_BYTES
        chunks: list[bytes] = []
        for idx in range(first, last + 1):
            block = cache.get(idx)
            if block is None:
                offset = idx * _PAGE_BYTES
                block = self.read(offset, min(offset + _PAGE_BYTES, self.size))
                cache[idx] = block
            offset = idx * _PAGE_BYTES
            chunks.append(block[max(0, start - offset):end - offset])
        return chunks[0] if len(chunks) == 1 else b"".join(chunks)


GIT_STORE_SOCKET_ENV = "ERGORA_GIT_STORE_SOCKET"
GIT_STORE_AUTH_ENV = "ERGORA_GIT_STORE_AUTH"
_GIT_BLOB_READ_TIMEOUT = 30.0
_GIT_MAX_FILES = 100_000
_GIT_MAX_TOTAL_TREE_BYTES = 64 << 20
_GIT_MAX_PATH_BYTES = 16 << 20
_GIT_GREP_MAX_COLD_READS = 512
_GIT_GREP_PAGE_BUDGET_SECONDS = 5.0
_PROXY_MAX_HANDLERS = 16
_PROXY_INVENTORY_PAGE_ENTRIES = 2000
_PROXY_FRAME_LIMIT = 4 << 20
_MAX_LINE_INDEX_ENTRIES = _GIT_LRU_SINGLE_MAX // _PAGE_BYTES + 2


def _close_streams(*streams: Any) -> None:
    for stream in streams:
        if stream is not None:
            with suppress(OSError):
                stream.close()


def _kill_git_process_only(proc: subprocess.Popen[bytes] | None, job: Job | None = None) -> None:
    """Terminate a stuck Git worker without touching locked Python streams or reaping POSIX zombies."""
    if job is not None:
        with suppress(OSError):
            job.terminate()
    if proc is None:
        return
    if os.name == "posix":
        # Never call proc.kill() on POSIX: CPython's Popen.kill() calls poll() and silently reaps zombies,
        # which would release proc.pid/PGID for kernel reuse before the single owner calls wait().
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


class _ManagedGitWorker:
    """Single-owner lifecycle wrapper ensuring a Git worker's PGID is never signaled after reaping."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        job: Job | None = None,
        *,
        subreaper_control_w: int | None = None,
        subreaper_cleanup_r: int | None = None,
    ):
        self.proc = proc
        self._job = job
        self._subreaper_control_w = subreaper_control_w
        self._subreaper_cleanup_r = subreaper_cleanup_r
        self._uses_subreaper = subreaper_control_w is not None or subreaper_cleanup_r is not None
        self._lock = threading.Lock()
        self._reaped = False
        self._cleanup_error: BaseException | None = None

    def _stop_subreaper_locked(self, *, timeout: float | None = None) -> None:
        cw, cr = self._subreaper_control_w, self._subreaper_cleanup_r
        self._subreaper_control_w = None
        self._subreaper_cleanup_r = None
        if cw is not None or cr is not None:
            confirmed = processes.stop_linux_subreaper_process(self.proc, cw, cleanup_r=cr, timeout=timeout)
            processes.pop_linux_subreaper_returncode(self.proc)
            if not confirmed:
                self._cleanup_error = ValueError("Managed Git worker subreaper cleanup could not be confirmed")
            else:
                self._reaped = True

    def _subreaper_alive_locked(self) -> bool:
        if self._subreaper_cleanup_r is None:
            return False
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self._subreaper_cleanup_r, selectors.EVENT_READ)
                return not selector.select(timeout=0.0)
        except OSError:
            return False

    def _direct_alive_locked(self) -> bool:
        if os.name == "posix" and hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            try:
                return os.waitid(os.P_PID, self.proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None
            except ChildProcessError:
                self._reaped = True
                return False
        if self.proc.poll() is not None:
            self._reaped = True
            return False
        return True

    def is_alive(self) -> bool:
        with self._lock:
            if self._reaped:
                return False
            return self._subreaper_alive_locked() if self._uses_subreaper else self._direct_alive_locked()

    def request_stop(self) -> None:
        """Non-blocking stop kick so blocked I/O wakes up without consuming proxy close budget."""
        if not self._lock.acquire(blocking=False):
            return
        try:
            if self._reaped:
                return
            if self._uses_subreaper:
                cw = self._subreaper_control_w
                self._subreaper_control_w = None
                processes.signal_linux_subreaper_stop(self.proc, cw)
                return
            _kill_git_process_only(self.proc, self._job)
        finally:
            self._lock.release()

    def kill_tree(self) -> None:
        with self._lock:
            if self._reaped:
                return
            if self._uses_subreaper:
                self._stop_subreaper_locked()
                return
            _kill_git_process_only(self.proc, self._job)

    def _close_subreaper(self, *, force: bool, timeout: float | None = None) -> None:
        if not force:
            _close_streams(self.proc.stdin)
        with self._lock:
            if not self._reaped:
                self._stop_subreaper_locked(timeout=timeout)
                if not self._reaped:
                    wait_s = 1.0 if timeout is None else min(1.0, max(0.0, timeout))
                    if wait_s > 0:
                        with suppress(OSError, subprocess.TimeoutExpired):
                            self.proc.wait(timeout=wait_s)
                    if self.proc.poll() is not None and self._cleanup_error is None:
                        self._reaped = True
            cleanup_error = self._cleanup_error
        _close_streams(self.proc.stdin, self.proc.stdout, self.proc.stderr)
        if cleanup_error is not None:
            raise cleanup_error

    def _graceful_wait_direct(self) -> bool:
        _close_streams(self.proc.stdin)
        if os.name == "posix" and hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            return _wait_unreaped_posix(self.proc, time.monotonic() + 0.5) == "reaped"
        try:
            self.proc.wait(timeout=0.5)
            with self._lock:
                self._reaped = True
        except subprocess.TimeoutExpired:
            pass
        return False

    def close(self, *, force: bool = False, timeout: float | None = None) -> None:
        if self._uses_subreaper:
            self._close_subreaper(force=force, timeout=timeout)
            return
        job_close_error: BaseException | None = None
        auto_reaped = False if force else self._graceful_wait_direct()
        with self._lock:
            if not self._reaped:
                if not auto_reaped:
                    _kill_git_process_only(self.proc, self._job)
                try:
                    self.proc.wait(timeout=2.0 if timeout is None else min(2.0, max(0.0, timeout)))
                    self._reaped = True
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if self._job is not None:
                job, self._job = self._job, None
                try:
                    job.close()
                except (OSError, TimeoutError) as error:
                    job_close_error = error
        _close_streams(self.proc.stdin, self.proc.stdout, self.proc.stderr)
        if job_close_error is not None:
            raise ValueError(f"Managed Git worker Job cleanup failed: {job_close_error}") from job_close_error


def _drain_bounded_stderr(stream: Any, chunks: list[bytes]) -> None:
    if stream is None:
        return
    total_err = 0
    while True:
        try:
            piece = stream.read(4096)
        except (OSError, ValueError):
            break
        if not piece:
            break
        if total_err < 16_384:
            chunks.append(piece[: 16_384 - total_err])
            total_err += len(piece)


def _feed_bounded_stdin(stream: Any, input_data: bytes) -> None:
    if stream is None:
        return
    try:
        stream.write(input_data)
        stream.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        with suppress(OSError):
            stream.close()


def _read_bounded_stdout_posix(proc: subprocess.Popen[bytes], limit: int, deadline: float) -> bytes:
    stdout = proc.stdout
    if stdout is None:
        return b""
    fd = stdout.fileno()
    os.set_blocking(fd, False)
    chunks: list[bytes] = []
    total = 0
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Git material read timed out")
            try:
                ready = selector.select(timeout=min(0.05, remaining))
            except InterruptedError:
                continue
            if not ready:
                continue
            try:
                piece = os.read(fd, 65_536)
            except BlockingIOError:
                continue
            if not piece:
                return b"".join(chunks)
            total += len(piece)
            if total > limit:
                raise ValueError("Repository view exceeds its bounded inventory")
            chunks.append(piece)


def _read_bounded_stdout_blocking(
    proc: subprocess.Popen[bytes], stdout: Any, limit: int, deadline: float, job: Job | None = None,
) -> bytes:
    timed_out = threading.Event()
    done = threading.Event()
    canceller = SyncIoCanceller()

    def _on_timeout() -> None:
        timed_out.set()
        _kill_git_process_only(proc, job)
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
                _kill_git_process_only(proc, job)
                raise ValueError("Git material read timed out")
            try:
                piece = stdout.read(65_536)
            except OSError as error:
                if timed_out.is_set():
                    raise ValueError("Git material read timed out") from error
                raise
            if not piece:
                if timed_out.is_set():
                    raise ValueError("Git material read timed out")
                return b"".join(chunks)
            total += len(piece)
            if total > limit:
                _kill_git_process_only(proc, job)
                raise ValueError("Repository view exceeds its bounded inventory")
            chunks.append(piece)
    finally:
        done.set()
        timer.cancel()
        canceller.close()


def _read_bounded_stdout(
    proc: subprocess.Popen[bytes], limit: int, deadline: float, job: Job | None = None,
) -> bytes:
    stdout = proc.stdout
    if stdout is None:
        return b""
    if os.name == "posix":
        return _read_bounded_stdout_posix(proc, limit, deadline)
    return _read_bounded_stdout_blocking(proc, stdout, limit, deadline, job=job)


def _wait_unreaped_posix(proc: subprocess.Popen[bytes], deadline: float) -> str:
    """Wait for ``proc`` to exit without reaping so its isolated PGID remains unrecyclable."""
    step = 0.005
    while True:
        try:
            if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                return "exited"
        except ChildProcessError:
            return "reaped"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        time.sleep(min(step, remaining))
        step = min(step * 2, 0.05)


def _wait_git_exit(
    proc: subprocess.Popen[bytes], err_thread: threading.Thread, deadline: float, job: Job | None,
) -> int:
    if os.name == "posix" and hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
        wait_state = _wait_unreaped_posix(proc, deadline)
        if wait_state == "timeout":
            raise ValueError("Git material read timed out")
        if wait_state == "reaped":
            raise ValueError("Git subprocess exit status unavailable (reaped externally or SIGCHLD ignored)")
        err_thread.join(timeout=min(0.2, max(0.05, deadline - time.monotonic())))
        _kill_git_process_only(proc, job)
        return proc.wait()
    try:
        return proc.wait(timeout=max(0.05, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as error:
        raise ValueError("Git material read timed out") from error


def _wait_subreaper_cleanup_fd(cleanup_r: int, deadline: float) -> None:
    with selectors.DefaultSelector() as selector:
        selector.register(cleanup_r, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Git material read timed out")
            try:
                if selector.select(timeout=min(0.05, remaining)):
                    return
            except InterruptedError:
                continue


def _join_and_close_git_threads(
    proc: subprocess.Popen[bytes],
    err_thread: threading.Thread,
    in_thread: threading.Thread | None,
    *,
    err_started: bool,
    in_started: bool,
) -> bool:
    if in_thread is not None and in_started:
        in_thread.join(timeout=2.0)
    if err_started:
        err_thread.join(timeout=2.0)
    err_alive = err_started and err_thread.is_alive()
    in_alive = in_thread is not None and in_started and in_thread.is_alive()
    to_close: list[Any] = [proc.stdout]
    if not in_alive:
        to_close.append(proc.stdin)
    if not err_alive:
        to_close.append(proc.stderr)
    _close_streams(*to_close)
    return err_alive or in_alive


def _run_git_bounded_linux(
    command: list[str],
    env: dict[str, str],
    *,
    input_data: bytes | None,
    limit: int,
    timeout: float,
) -> tuple[int, bytes, bytes]:
    deadline = time.monotonic() + timeout
    proc, control_w, cleanup_r, startup_outcome, _, _, _ = processes.spawn_linux_subreaper_process(
        command,
        Path.cwd(),
        env,
        stdin_handle=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
        stdout_handle=subprocess.PIPE,
        stderr_handle=subprocess.PIPE,
        lock_fd=None,
        deadline=deadline,
        text=False,
        detach_stderr=True,
    )
    stderr_chunks: list[bytes] = []
    err_thread = threading.Thread(target=_drain_bounded_stderr, args=(proc.stderr, stderr_chunks), daemon=True)
    in_thread = (
        threading.Thread(target=_feed_bounded_stdin, args=(proc.stdin, input_data), daemon=True)
        if input_data is not None
        else None
    )
    err_started = in_started = succeeded = False
    confirmed = False
    reported_rc: int | None = None
    lingering_pipes = False
    try:
        if startup_outcome != "ok":
            raise ValueError("Git material read timed out")
        err_thread.start()
        err_started = True
        if in_thread is not None:
            in_thread.start()
            in_started = True
        out = _read_bounded_stdout_posix(proc, limit, deadline)
        _wait_subreaper_cleanup_fd(cleanup_r, deadline)
        succeeded = True
    finally:
        confirmed = processes.stop_linux_subreaper_process(proc, control_w, cleanup_r=cleanup_r)
        reported_rc = processes.pop_linux_subreaper_returncode(proc)
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)
        lingering_pipes = _join_and_close_git_threads(
            proc, err_thread, in_thread, err_started=err_started, in_started=in_started,
        )
    if succeeded:
        if not confirmed or reported_rc is None:
            raise ValueError("Git subprocess cleanup or exit status was unconfirmed")
        if lingering_pipes:
            raise ValueError("Git subprocess left a surviving descendant holding pipes open")
    return reported_rc if reported_rc is not None else 1, out, b"".join(stderr_chunks)


def _run_git_bounded(
    command: list[str],
    env: dict[str, str],
    *,
    input_data: bytes | None = None,
    limit: int = _GIT_TREE_LIMIT,
    timeout: float = 60.0,
) -> tuple[int, bytes, bytes]:
    """Run an offline Git command with streaming stdout cap and hard wall deadline."""
    if sys.platform == "linux":
        return _run_git_bounded_linux(command, env, input_data=input_data, limit=limit, timeout=timeout)
    if os.name == "posix" and hasattr(signal, "SIGCHLD") and signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        raise ValueError("Git subprocess exit status unavailable (reaped externally or SIGCHLD ignored)")
    deadline = time.monotonic() + timeout
    proc, job = spawn_in_process_job(
        lambda flags: subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
            creationflags=flags,
        )
    )
    stderr_chunks: list[bytes] = []
    err_thread = threading.Thread(target=_drain_bounded_stderr, args=(proc.stderr, stderr_chunks), daemon=True)
    in_thread = (
        threading.Thread(target=_feed_bounded_stdin, args=(proc.stdin, input_data), daemon=True)
        if input_data is not None
        else None
    )
    err_started = in_started = reaped = succeeded = lingering_pipes = False
    job_close_error: BaseException | None = None
    try:
        err_thread.start()
        err_started = True
        if in_thread is not None:
            in_thread.start()
            in_started = True
        out = _read_bounded_stdout(proc, limit, deadline, job=job)
        rc = _wait_git_exit(proc, err_thread, deadline, job)
        reaped = succeeded = True
    finally:
        if not reaped:
            _kill_git_process_only(proc, job)
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
        if job is not None:
            try:
                job.close()
            except (OSError, TimeoutError) as error:
                job_close_error = error
        lingering_pipes = _join_and_close_git_threads(
            proc, err_thread, in_thread, err_started=err_started, in_started=in_started,
        )
    if succeeded and job_close_error is not None:
        raise ValueError(f"Git subprocess Job cleanup failed: {job_close_error}") from job_close_error
    if succeeded and lingering_pipes:
        raise ValueError("Git subprocess left a surviving descendant holding pipes open")
    return rc, out, b"".join(stderr_chunks)


def _verify_git_object_oid(kind: str, oid: str, data: bytes) -> None:
    header = f"{kind} {len(data)}\0".encode("ascii")
    if len(oid) == 40:
        hasher = hashlib.sha1(header, usedforsecurity=False)
    elif len(oid) == 64:
        hasher = hashlib.sha256(header)
    else:
        raise ValueError(f"Git {kind} has unsupported object ID length")
    hasher.update(data)
    if hasher.hexdigest() != oid:
        raise ValueError(f"Git {kind} content differs from its pinned object ID")


def _parse_commit_tree_oid(raw_commit: bytes) -> str:
    header_block = raw_commit.split(b"\n\n", 1)[0]
    for line in header_block.split(b"\n"):
        if line.startswith(b"tree "):
            tree_oid = line[5:].decode("ascii")
            if _GIT_OID_RE.fullmatch(tree_oid):
                return tree_oid
            raise ValueError("Malformed tree OID in Git commit object")
    raise ValueError("Git commit object is missing a tree header")


def _iter_raw_git_tree(raw: bytes, oid_bytes_len: int) -> Iterator[tuple[bytes, bytes, str]]:
    pos = 0
    total = len(raw)
    while pos < total:
        space = raw.find(b" ", pos)
        if space <= pos:
            raise ValueError("Malformed Git tree entry mode")
        mode = raw[pos:space]
        nul = raw.find(b"\x00", space + 1)
        if nul <= space + 1 or nul + 1 + oid_bytes_len > total:
            raise ValueError("Malformed Git tree entry name or OID")
        raw_name = raw[space + 1:nul]
        oid_hex = raw[nul + 1:nul + 1 + oid_bytes_len].hex()
        yield mode, raw_name, oid_hex
        pos = nul + 1 + oid_bytes_len


@dataclass(slots=True)
class _SelectorIndex:
    """O(depth) selector lookup avoiding O(files * selectors) scans at the 100k-file / 4096-selector ceiling."""

    exact: frozenset[str]
    ancestors: frozenset[str]

    @classmethod
    def build(cls, paths: list[str] | None) -> "_SelectorIndex | None":
        if paths is None:
            return None
        exact = frozenset(paths)
        ancestors: set[str] = set()
        for sel in exact:
            idx = sel.find("/")
            while idx >= 0:
                ancestors.add(sel[:idx])
                idx = sel.find("/", idx + 1)
        return cls(exact=exact, ancestors=frozenset(ancestors))

    def _has_selected_ancestor(self, rel: str) -> bool:
        idx = rel.find("/")
        while idx >= 0:
            if rel[:idx] in self.exact:
                return True
            idx = rel.find("/", idx + 1)
        return False

    def matches_file(self, rel: str) -> bool:
        return rel in self.exact or self._has_selected_ancestor(rel)

    def matches_dir(self, rel: str) -> bool:
        return rel in self.exact or rel in self.ancestors or self._has_selected_ancestor(rel)

    def prefix_inside_selected(self, prefix: str) -> bool:
        if not prefix:
            return False
        rel = prefix.rstrip("/")
        return rel in self.exact or self._has_selected_ancestor(rel)


def _decode_selected_tree_name(raw_name: bytes, *, inside_selected: bool) -> str | None:
    if raw_name.lower() == b".git":
        return None
    try:
        name = raw_name.decode("utf-8")
    except UnicodeDecodeError as error:
        if not inside_selected:
            return None
        raise ValueError("Invalid Git tree entry path encoding") from error
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        if not inside_selected:
            return None
        raise ValueError("Invalid Git tree entry path component")
    return name


def _run_with_deadline_watchdog(worker: _ManagedGitWorker, deadline: float, fn: Callable[[], Any]) -> Any:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        worker.kill_tree()
        raise ValueError("Git material read timed out")
    timed_out = threading.Event()
    done = threading.Event()
    canceller = SyncIoCanceller()

    def _on_timeout() -> None:
        timed_out.set()
        worker.kill_tree()
        while not done.is_set():
            canceller.cancel()
            done.wait(0.05)

    timer = threading.Timer(remaining, _on_timeout)
    timer.daemon = True
    timer.start()
    try:
        result = fn()
    except OSError as error:
        if timed_out.is_set():
            raise ValueError("Git material read timed out") from error
        raise
    finally:
        done.set()
        timer.cancel()
        canceller.close()
    if timed_out.is_set() or time.monotonic() > deadline:
        worker.kill_tree()
        raise ValueError("Git material read timed out")
    return result


class _GitPipeChannel:
    """Deadline-bounded reader/writer for a long-lived git cat-file --batch worker."""

    def __init__(self, worker: _ManagedGitWorker):
        proc = worker.proc
        if proc.stdin is None or proc.stdout is None:
            raise ValueError("Git object worker stdio unavailable")
        self.worker = worker
        self.proc = proc
        self._buf = bytearray()
        self._posix = os.name == "posix"
        self._in_fd = proc.stdin.fileno() if self._posix else -1
        self._out_fd = proc.stdout.fileno() if self._posix else -1
        if self._posix:
            os.set_blocking(self._in_fd, False)
            os.set_blocking(self._out_fd, False)

    def write_all(self, data: bytes, deadline: float) -> None:
        if not self._posix:
            stdin = self.proc.stdin
            if stdin is None:
                raise ValueError("Git object worker stdin unavailable")
            _run_with_deadline_watchdog(self.worker, deadline, lambda: (stdin.write(data), stdin.flush()))
            return
        view = memoryview(data)
        sent = 0
        with selectors.DefaultSelector() as selector:
            selector.register(self._in_fd, selectors.EVENT_WRITE)
            while sent < len(data):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("Git material read timed out")
                if not selector.select(timeout=min(0.05, remaining)):
                    continue
                try:
                    written = os.write(self._in_fd, view[sent:])
                except BlockingIOError:
                    continue
                if written <= 0:
                    raise ValueError("Git object worker closed stdin")
                sent += written

    def _fill(self, wanted: int, deadline: float) -> bytes:
        if not self._posix:
            stdout = self.proc.stdout
            if stdout is None:
                raise ValueError("Git object worker stdout unavailable")
            reader = getattr(stdout, "read1", stdout.read)
            piece = _run_with_deadline_watchdog(self.worker, deadline, lambda: reader(wanted))
            if not piece:
                raise ValueError("Git blob differs from its pinned inventory")
            return piece
        with selectors.DefaultSelector() as selector:
            selector.register(self._out_fd, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("Git material read timed out")
                if not selector.select(timeout=min(0.05, remaining)):
                    continue
                try:
                    piece = os.read(self._out_fd, wanted)
                except BlockingIOError:
                    continue
                if not piece:
                    raise ValueError("Git blob differs from its pinned inventory")
                return piece

    def readline(self, deadline: float, max_bytes: int = 4096) -> bytes:
        while True:
            idx = self._buf.find(b"\n")
            if idx >= 0:
                if idx + 1 > max_bytes:
                    raise ValueError("Git object worker header exceeded limit")
                line = bytes(self._buf[:idx + 1])
                del self._buf[:idx + 1]
                return line
            if len(self._buf) >= max_bytes:
                raise ValueError("Git object worker header exceeded limit")
            self._buf.extend(self._fill(min(4096, max_bytes - len(self._buf) + 1), deadline))

    def read_exact(self, length: int, deadline: float) -> bytes:
        while len(self._buf) < length:
            need = min(65_536, max(4096, length - len(self._buf)))
            self._buf.extend(self._fill(need, deadline))
        data = bytes(self._buf[:length])
        del self._buf[:length]
        return data

    def stream_exact(self, length: int, consumer: Callable[[bytes | memoryview], Any], deadline: float) -> None:
        """Stream exactly ``length`` bytes into ``consumer`` in bounded <=64 KiB chunks."""
        remaining = length
        if self._buf and remaining > 0:
            take = min(remaining, len(self._buf))
            with memoryview(self._buf)[:take] as view:
                consumer(view)
            del self._buf[:take]
            remaining -= take
        while remaining > 0:
            chunk = self._fill(min(65_536, remaining), deadline)
            if len(chunk) <= remaining:
                consumer(chunk)
                remaining -= len(chunk)
            else:
                consumer(chunk[:remaining])
                self._buf.extend(chunk[remaining:])
                remaining = 0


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

    def is_cached(self, oid: str) -> bool:
        with self._lock:
            return oid in self._cache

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


class _GitObjectStore(_BlobLRUMixin):
    """Long-lived offline git cat-file --batch worker with full Merkle tree authentication."""

    def __init__(self, git_dir: Path):
        self._init_cache()
        self.git_dir = git_dir
        self._git_dir_args = ("--git-dir", str(git_dir))
        self._git_checked = False
        self._proc_lock = threading.Lock()
        self._closed = False
        self._terminal_cleanup_error: BaseException | None = None
        self._proc_box: list[_ManagedGitWorker | None] = [None]
        self._channel: _GitPipeChannel | None = None
        self._finalizer = weakref.finalize(self, _close_git_process_box, self._proc_box)

    def _close_tracked_worker(self, worker: _ManagedGitWorker, *, timeout: float | None = None) -> None:
        try:
            worker.close(force=True, timeout=timeout)
        except BaseException as error:
            with self._proc_lock:
                if self._terminal_cleanup_error is None:
                    self._terminal_cleanup_error = error
            raise

    def _ensure_git_version(self, *, deadline: float | None = None) -> None:
        if self._git_checked:
            return
        timeout = 15.0 if deadline is None else min(15.0, deadline - time.monotonic())
        if timeout <= 0:
            raise ValueError("Git material read timed out")
        ver_cmd, ver_env = offline_git_command(self.git_dir, "--version")
        rc, ver_out, _ = _run_git_bounded(ver_cmd, ver_env, limit=4096, timeout=timeout)
        version = ver_out.decode("ascii", errors="replace").strip()
        match = re.fullmatch(r"git version (\d+)\.(\d+)[^\n]*", version)
        if rc != 0 or match is None or tuple(map(int, match.groups())) < (2, 43):
            raise ValueError("Offline material reading requires Git 2.43 or later with GIT_NO_LAZY_FETCH support")
        self._git_checked = True

    def _run_git(self, *args: str, input_data: bytes | None = None, limit: int = _GIT_TREE_LIMIT) -> bytes:
        """Run an offline Git read with streaming bounded pipes only (zero temp files under Landlock)."""
        if self._closed:
            raise ValueError("Git object store is closed")
        self._ensure_git_version()
        command, env = offline_git_command(self.git_dir, *self._git_dir_args, *args)
        rc, out, err = _run_git_bounded(command, env, input_data=input_data, limit=limit)
        if rc != 0:
            detail = err.decode("utf-8", errors="replace").strip()
            raise ValueError("Git material read failed: " + (detail or str(rc)))
        return out

    def _spawn_cat_file_worker(self, *, deadline: float | None = None) -> _ManagedGitWorker:
        command, env = offline_git_command(self.git_dir, *self._git_dir_args, "cat-file", "--batch")
        if sys.platform == "linux":
            spawn_deadline = time.monotonic() + 15.0 if deadline is None else min(time.monotonic() + 15.0, deadline)
            proc, cw, cr, outcome, _, _, _ = processes.spawn_linux_subreaper_detached(
                command,
                Path.cwd(),
                env,
                stdin_handle=subprocess.PIPE,
                stdout_handle=subprocess.PIPE,
                stderr_handle=subprocess.DEVNULL,
                lock_fd=None,
                deadline=spawn_deadline,
                text=False,
                detach_stderr=False,
            )
            worker = _ManagedGitWorker(proc, subreaper_control_w=cw, subreaper_cleanup_r=cr)
            if outcome != "ok":
                self._close_tracked_worker(worker)
                if outcome == "timed_out":
                    raise TimeoutError("Git material worker startup timed out")
                raise ValueError("Git material worker startup failed")
            return worker
        if os.name == "posix" and hasattr(signal, "SIGCHLD") and signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
            raise ValueError("Git subprocess exit status unavailable (reaped externally or SIGCHLD ignored)")
        proc, job = spawn_in_process_job(
            lambda flags: subprocess.Popen(
                command,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=os.name == "posix",
                creationflags=flags,
            )
        )
        return _ManagedGitWorker(proc, job=job)

    def _ensure_channel(self, *, deadline: float | None = None) -> _GitPipeChannel:
        with self._proc_lock:
            if self._closed:
                raise ValueError("Git object store is closed")
            worker = self._proc_box[0]
            if worker is not None and worker.is_alive() and self._channel is not None:
                return self._channel
        self._ensure_git_version(deadline=deadline)
        with self._proc_lock:
            if self._closed:
                raise ValueError("Git object store is closed")
            old_worker = self._proc_box[0]
            self._proc_box[0] = None
            self._channel = None
        if old_worker is not None:
            self._close_tracked_worker(old_worker)
        worker = self._spawn_cat_file_worker(deadline=deadline)
        try:
            channel = _GitPipeChannel(worker)
        except BaseException:
            self._close_tracked_worker(worker)
            raise
        closed_during_spawn = False
        with self._proc_lock:
            if self._closed:
                closed_during_spawn = True
            else:
                self._proc_box[0] = worker
                self._channel = channel
                return channel
        if closed_during_spawn:
            self._close_tracked_worker(worker)
        raise ValueError("Git object store is closed")

    def _reset_worker(self) -> None:
        with self._proc_lock:
            worker = self._proc_box[0]
            self._proc_box[0] = None
            self._channel = None
        if worker is not None:
            self._close_tracked_worker(worker)

    def _verify_raw_blob_streaming_locked(
        self,
        oid: str,
        expected_size: int,
        *,
        deadline: float | None = None,
    ) -> None:
        op_deadline = time.monotonic() + _GIT_BLOB_READ_TIMEOUT
        effective_deadline = op_deadline if deadline is None else min(op_deadline, deadline)
        if effective_deadline <= time.monotonic():
            raise ValueError("Git material read timed out")
        channel = self._ensure_channel(deadline=effective_deadline)
        try:
            channel.write_all((oid + "\n").encode("ascii"), effective_deadline)
            header = channel.readline(effective_deadline)
            parts = header.rstrip(b"\n").split()
            if len(parts) != 3 or parts[0].decode("ascii", errors="replace") != oid or parts[1] != b"blob":
                raise ValueError("Git blob differs from its pinned inventory")
            size = int(parts[2])
            if size < 0 or size > _GIT_LRU_SINGLE_MAX or size != expected_size:
                raise ValueError("Git blob size differs from its pinned inventory")
            obj_header = f"blob {size}\0".encode("ascii")
            if len(oid) == 40:
                hasher: Any = hashlib.sha1(obj_header, usedforsecurity=False)
            elif len(oid) == 64:
                hasher = hashlib.sha256(obj_header)
            else:
                raise ValueError("Git blob has unsupported object ID length")
            channel.stream_exact(size, hasher.update, effective_deadline)
            if channel.read_exact(1, effective_deadline) != b"\n":
                raise ValueError("Git blob differs from its pinned inventory")
            if hasher.hexdigest() != oid:
                raise ValueError("Git blob content differs from its pinned object ID")
        except (OSError, ValueError):
            self._reset_worker()
            raise

    def _read_raw_object_locked(
        self,
        oid: str,
        expected_kind: str,
        *,
        max_bytes: int,
        expected_size: int | None = None,
        deadline: float | None = None,
    ) -> bytes:
        op_deadline = time.monotonic() + _GIT_BLOB_READ_TIMEOUT
        effective_deadline = op_deadline if deadline is None else min(op_deadline, deadline)
        if effective_deadline <= time.monotonic():
            raise ValueError("Git material read timed out")
        channel = self._ensure_channel(deadline=effective_deadline)
        try:
            channel.write_all((oid + "\n").encode("ascii"), effective_deadline)
            header = channel.readline(effective_deadline)
            parts = header.rstrip(b"\n").split()
            if len(parts) != 3 or parts[0].decode("ascii", errors="replace") != oid or parts[1].decode("ascii", errors="replace") != expected_kind:
                raise ValueError(f"Git {expected_kind} differs from its pinned inventory")
            size = int(parts[2])
            if size < 0 or size > max_bytes or (expected_size is not None and size != expected_size):
                raise ValueError(f"Git {expected_kind} size differs from its pinned inventory")
            data = channel.read_exact(size, effective_deadline)
            if channel.read_exact(1, effective_deadline) != b"\n":
                raise ValueError(f"Git {expected_kind} differs from its pinned inventory")
            _verify_git_object_oid(expected_kind, oid, data)
            return data
        except (OSError, ValueError):
            self._reset_worker()
            raise

    def _record_tree_entry(
        self,
        mode_b: bytes,
        rel: str,
        entry_oid: str,
        selector_index: _SelectorIndex | None,
        state: tuple[dict[str, str], list[tuple[str, str]], list[int]],
    ) -> None:
        blob_oids, stack, counters = state
        if mode_b == b"40000":
            if selector_index is None or selector_index.matches_dir(rel):
                next_prefix = rel + "/"
                counters[1] += 1
                counters[2] += len(next_prefix.encode("utf-8"))
                if counters[1] > _GIT_MAX_FILES or counters[2] > _GIT_MAX_PATH_BYTES:
                    raise ValueError("Repository tree depth exceeds bounded inventory")
                stack.append((next_prefix, entry_oid))
            return
        if selector_index is None or selector_index.matches_file(rel):
            counters[0] += len(rel.encode("utf-8"))
            if len(blob_oids) >= _GIT_MAX_FILES or counters[0] > _GIT_MAX_PATH_BYTES:
                raise ValueError("Repository view exceeds its bounded inventory")
            blob_oids[rel] = entry_oid

    def _collect_tree_entries(
        self,
        prefix: str,
        raw_tree: bytes,
        oid_bytes_len: int,
        selector_index: _SelectorIndex | None,
        state: tuple[dict[str, str], list[tuple[str, str]], list[int]],
    ) -> None:
        # counters = [blob_path_bytes, dirs_queued, pending_prefix_bytes]
        inside_selected = True if selector_index is None else selector_index.prefix_inside_selected(prefix)
        seen_names: set[str] = set()
        for mode_b, raw_name, entry_oid in _iter_raw_git_tree(raw_tree, oid_bytes_len):
            ordinary = mode_b in (b"40000", b"100644", b"100755")
            if (name := _decode_selected_tree_name(raw_name, inside_selected=inside_selected and ordinary)) is None:
                continue
            rel = f"{prefix}{name}"
            if selector_index is None or selector_index.matches_dir(rel) or selector_index.matches_file(rel):
                if name in seen_names:
                    raise ValueError(f"Duplicate or conflicting Git tree entry: {rel}")
                seen_names.add(name)
            if not ordinary:
                continue
            self._record_tree_entry(mode_b, rel, entry_oid, selector_index, state)

    def _walk_verified_tree(
        self, expected_tree: str, selector_index: _SelectorIndex | None, paths: list[str] | None,
    ) -> dict[str, str]:
        if paths == []:
            self._read_raw_object_locked(expected_tree, "tree", max_bytes=_GIT_TREE_LIMIT)
            return {}
        oid_bytes_len = len(expected_tree) // 2
        blob_oids: dict[str, str] = {}
        stack: list[tuple[str, str]] = [("", expected_tree)]
        counters = [0, 1, 0]
        total_tree_bytes = 0
        while stack:
            prefix, tree_oid = stack.pop()
            counters[2] = max(0, counters[2] - len(prefix.encode("utf-8")))
            raw_tree = self._read_raw_object_locked(tree_oid, "tree", max_bytes=_GIT_TREE_LIMIT)
            total_tree_bytes += len(raw_tree)
            if total_tree_bytes > _GIT_MAX_TOTAL_TREE_BYTES:
                raise ValueError("Repository tree metadata exceeds bounded inventory")
            self._collect_tree_entries(prefix, raw_tree, oid_bytes_len, selector_index, (blob_oids, stack, counters))
        return blob_oids

    def _resolve_blob_sizes(
        self, blob_oids: dict[str, str], *, max_blob_size: int | None = None,
    ) -> dict[str, tuple[str, int]]:
        if not blob_oids:
            return {}
        effective_max = _GIT_LRU_SINGLE_MAX if max_blob_size is None else max_blob_size
        unique_oids = list(dict.fromkeys(blob_oids.values()))
        batch_input = "".join(f"{oid}\n" for oid in unique_oids).encode("ascii")
        raw = self._run_git("cat-file", "--batch-check", input_data=batch_input, limit=max(65_536, len(unique_oids) * 128))
        lines = raw.splitlines()
        if len(lines) != len(unique_oids):
            raise ValueError("Repository materialization is missing pinned Git blobs")
        sizes: dict[str, int] = {}
        for oid, line in zip(unique_oids, lines, strict=True):
            parts = line.split()
            if len(parts) != 3 or parts[:2] != [oid.encode("ascii"), b"blob"]:
                raise ValueError("Repository materialization differs from its pinned Git blobs")
            size = int(parts[2])
            if size < 0 or size > effective_max:
                if max_blob_size is None:
                    raise _OversizedGitBlobError("Repository view contains file exceeding bounded read size limit")
                raise ValueError("Repository view exceeds its bounded inventory")
            sizes[oid] = size
        return {rel: (oid, sizes[oid]) for rel, oid in sorted(blob_oids.items())}

    def index_objects(
        self,
        commit: str,
        paths: list[str] | None,
        overlay: dict[str, str],
        expected_tree: str,
        *,
        max_blob_size: int | None = None,
    ) -> dict[str, tuple[str, int]]:
        selector_index = _SelectorIndex.build(paths)
        with self._lock:
            try:
                raw_commit = self._read_raw_object_locked(commit, "commit", max_bytes=1 << 20)
                if _parse_commit_tree_oid(raw_commit) != expected_tree:
                    raise ValueError("Repository materialization differs from its reserved Git objects")
                blob_oids = self._walk_verified_tree(expected_tree, selector_index, paths)
            finally:
                self._drain_closed_worker_locked()
        for name, blob in overlay.items():
            definition_bundles.relative_path(name, "Repository overlay")
            if (
                not _GIT_OID_RE.fullmatch(blob)
                or ".git" in name.lower().split("/")
                or (selector_index is not None and not selector_index.matches_file(name))
            ):
                raise ValueError("Repository overlay requires a selected path and a full frozen blob OID")
            blob_oids[name] = blob
        if len(blob_oids) > _GIT_MAX_FILES or sum(len(rel.encode("utf-8")) for rel in blob_oids) > _GIT_MAX_PATH_BYTES:
            raise ValueError("Repository view exceeds its bounded inventory")
        _reject_path_collisions(blob_oids)
        return self._resolve_blob_sizes(blob_oids, max_blob_size=max_blob_size)

    def read_blob_bytes_bounded(self, oid: str, expected_size: int, *, max_bytes: int) -> bytes:
        with self._lock:
            try:
                return self._read_raw_object_locked(oid, "blob", max_bytes=max_bytes, expected_size=expected_size)
            finally:
                self._drain_closed_worker_locked()

    def verify_blobs_present(self, objects: dict[str, tuple[str, int]]) -> None:
        if not objects:
            return
        unique: list[tuple[str, int]] = list(dict.fromkeys(objects.values()))
        batch_input = "".join(f"{oid}\n" for oid, _ in unique).encode("ascii")
        limit = max(65_536, len(unique) * 128)
        raw = self._run_git("cat-file", "--batch-check", input_data=batch_input, limit=limit)
        lines = raw.splitlines()
        if len(lines) != len(unique):
            raise ValueError("Repository materialization is missing pinned Git blobs")
        for (oid, size), line in zip(unique, lines, strict=True):
            if line != f"{oid} blob {size}".encode("ascii"):
                raise ValueError("Repository materialization differs from its pinned Git blobs")

    def verify_blobs_content(self, objects: dict[str, tuple[str, int]]) -> None:
        """Stream and cryptographically verify every pinned blob's OID in <=64 KiB peak RAM."""
        if not objects:
            return
        if len(objects) > _GIT_MAX_FILES:
            raise ValueError("Repository view exceeds its bounded inventory")
        unique: list[tuple[str, int]] = list(dict.fromkeys(objects.values()))
        with self._lock:
            try:
                for oid, size in unique:
                    if size < 0 or size > _GIT_LRU_SINGLE_MAX:
                        raise _OversizedGitBlobError("Repository view contains file exceeding bounded read size limit")
                    self._verify_raw_blob_streaming_locked(oid, size)
            finally:
                self._drain_closed_worker_locked()

    def _fetch_verified_blob(self, oid: str, expected_size: int, *, deadline: float | None = None) -> bytes:
        return self._read_raw_object_locked(
            oid, "blob", max_bytes=_GIT_LRU_SINGLE_MAX, expected_size=expected_size, deadline=deadline,
        )

    def _drain_closed_worker_locked(self, *, timeout: float | None = None) -> None:
        with self._proc_lock:
            if not self._closed:
                return
            worker = self._proc_box[0]
            self._proc_box[0] = None
            self._channel = None
        try:
            if worker is not None:
                self._close_tracked_worker(worker, timeout=timeout)
        finally:
            self._cache.clear()
            self._cache_bytes = 0

    def _on_lock_release_locked(self) -> None:
        self._drain_closed_worker_locked()

    def abort(self) -> None:
        """Signal any active Git worker to stop without closing raw stream FDs underneath active readers."""
        with self._proc_lock:
            self._closed = True
            worker = self._proc_box[0]
        if worker is not None:
            worker.request_stop()

    def close(self, *, timeout: float | None = None) -> None:
        close_deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        self.abort()
        remaining = None if close_deadline is None else max(0.0, close_deadline - time.monotonic())
        acquired = self._lock.acquire() if remaining is None else self._lock.acquire(timeout=remaining)
        if not acquired:
            # Keep stream descriptor closure with the active I/O lock owner to avoid closing reused FDs;
            # never return cleanly while another thread still holds _lock (I/O, spawn, or worker drain).
            with self._proc_lock:
                active_worker = self._proc_box[0]
                recorded_error = self._terminal_cleanup_error
            if active_worker is not None:
                active_worker.request_stop()
            if recorded_error is not None:
                raise recorded_error
            raise ValueError("Git object store close timed out while worker I/O remained active")
        try:
            drain_timeout = None if close_deadline is None else max(0.0, close_deadline - time.monotonic())
            self._drain_closed_worker_locked(timeout=drain_timeout)
        finally:
            self._lock.release()
        with self._proc_lock:
            recorded_error = self._terminal_cleanup_error
        if recorded_error is not None:
            raise recorded_error


def _close_git_process_box(box: list[_ManagedGitWorker | None]) -> None:
    worker = box[0]
    box[0] = None
    if worker is not None:
        worker.close(force=True)


_PROXY_REQUEST_TIMEOUT = 15.0
_PROXY_CLOSE_TIMEOUT = 2.0


def _set_remaining_socket_timeout(sock: socket.socket, deadline: float | None) -> None:
    if deadline is None:
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("Git object proxy request timed out")
    sock.settimeout(remaining)


def _sock_read_line(
    sock: socket.socket,
    buf: bytearray,
    max_bytes: int = 16_384,
    *,
    deadline: float | None = None,
) -> bytes:
    while True:
        idx = buf.find(b"\n")
        if idx >= 0:
            if idx + 1 > max_bytes:
                raise ValueError("Git object proxy frame exceeded limit")
            line = bytes(buf[:idx + 1])
            del buf[:idx + 1]
            return line
        if len(buf) >= max_bytes:
            raise ValueError("Git object proxy frame exceeded limit")
        _set_remaining_socket_timeout(sock, deadline)
        chunk = sock.recv(min(4096, max_bytes - len(buf) + 1))
        if not chunk:
            raise ValueError("Git object proxy connection closed")
        buf.extend(chunk)


def _sock_read_exact(
    sock: socket.socket,
    buf: bytearray,
    length: int,
    *,
    deadline: float | None = None,
) -> bytes:
    while len(buf) < length:
        _set_remaining_socket_timeout(sock, deadline)
        chunk = sock.recv(min(65_536, length - len(buf)))
        if not chunk:
            raise ValueError("Git object proxy truncated payload")
        buf.extend(chunk)
    data = bytes(buf[:length])
    del buf[:length]
    return data


def _proxy_hmac(key: bytes, domain: str, payload: dict[str, Any]) -> str:
    body = domain.encode("ascii") + b":" + canonical_json_bytes(payload)
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def _verify_proxy_mac(key: bytes, domain: str, message: dict[str, Any]) -> bool:
    raw_mac = message.get("mac")
    if not isinstance(raw_mac, str) or len(raw_mac) != 64 or not raw_mac.isascii():
        return False
    unsigned = {k: v for k, v in message.items() if k != "mac"}
    expected = _proxy_hmac(key, domain, unsigned)
    return hmac.compare_digest(raw_mac.encode("ascii"), expected.encode("ascii"))


def _verify_peer_uid(conn: socket.socket) -> None:
    if sys.platform != "linux" or not hasattr(socket, "SO_PEERCRED"):
        return
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    if uid != os.geteuid():
        raise ValueError("Git object proxy peer UID differs from current user")


def _open_pinned_socket_dir(parent: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(parent, flags)
    try:
        info = os.fstat(dir_fd)
        if info.st_uid != os.geteuid() or (info.st_mode & 0o022):
            raise ValueError("Git object proxy directory must be private and owned by current user")
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd


def _unix_socket_address(socket_path: Path, dir_fd: int | None = None) -> tuple[str, int | None]:
    if dir_fd is not None and sys.platform == "linux":
        return f"/proc/self/fd/{dir_fd}/{socket_path.name}", None
    raw = str(socket_path)
    if len(raw.encode("utf-8")) < 100 or sys.platform != "linux":
        return raw, None
    opened = os.open(socket_path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    return f"/proc/self/fd/{opened}/{socket_path.name}", opened


def _bind_unix_socket(sock: socket.socket, socket_path: Path, *, dir_fd: int | None = None) -> None:
    addr, temp_fd = _unix_socket_address(socket_path, dir_fd=dir_fd)
    try:
        sock.bind(addr)
    finally:
        if temp_fd is not None:
            os.close(temp_fd)


def _connect_unix_socket(sock: socket.socket, socket_path: Path) -> None:
    addr, temp_fd = _unix_socket_address(socket_path)
    try:
        sock.connect(addr)
    finally:
        if temp_fd is not None:
            os.close(temp_fd)


class GitObjectProxyServer:
    """Host-confined Unix socket proxy with mutual HMAC auth bound to one frozen repo descriptor."""

    def __init__(self, repo_view: dict, socket_path: Path):
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise ValueError("Host Git object proxy requires POSIX AF_UNIX sockets")
        git_dir, common_dir = verify_git_repo_store_grant(repo_view)
        self.socket_path = socket_path
        self._socket_name = socket_path.name
        self.token = secrets.token_hex(32)
        self._key = self.token.encode("ascii")
        self.store_dirs: tuple[Path, ...] = resolve_git_physical_store_dirs(git_dir, common_dir)
        self._materialization_sha256: str = repo_view["materialization_sha256"]
        self._commit: str = repo_view["commit"]
        self._tree_sha: str = repo_view["tree_sha"]
        self._paths: list[str] | None = repo_view["paths"]
        self._overlay_sha256: str | None = repo_view.get("overlay_sha256")
        self._dir_fd: int | None = None
        self._bound_stat: os.stat_result | None = None
        self._sock: socket.socket | None = None
        self._store = _GitObjectStore(Path(repo_view["git_dir"]))
        try:
            self._objects = self._store.index_objects(
                self._commit, self._paths, repo_view.get("overlay", {}), self._tree_sha,
            )
            if _git_inventory_sha256(self._objects) != repo_view["inventory_sha256"]:
                raise ValueError("Repository inventory differs from its sealed descriptor")
            self._sorted_items = [(rel, oid, size) for rel, (oid, size) in sorted(self._objects.items())]
            self._allowed: frozenset[tuple[str, int]] = frozenset(self._objects.values())
            self._dir_fd = _open_pinned_socket_dir(socket_path.parent)
            self._sock = self._bind_pinned_socket(af_unix, socket_path)
            self._stop = threading.Event()
            self._handler_sem = threading.BoundedSemaphore(_PROXY_MAX_HANDLERS)
            self._clients_lock = threading.Lock()
            self._active_conns: set[socket.socket] = set()
            self._active_threads: set[threading.Thread] = set()
            self._thread = threading.Thread(target=self._serve_loop, daemon=True)
            self._thread.start()
        except BaseException:
            if self._sock is not None:
                with suppress(OSError):
                    self._sock.close()
                self._sock = None
            self._cleanup_pinned_socket()
            self._store.close()
            raise

    def _bind_pinned_socket(self, af_unix: int, socket_path: Path) -> socket.socket:
        assert_fd = self._dir_fd
        try:
            os.lstat(self._socket_name, dir_fd=assert_fd)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("Git object proxy socket path already exists")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        try:
            _bind_unix_socket(sock, socket_path, dir_fd=assert_fd)
            bound_stat = os.lstat(self._socket_name, dir_fd=assert_fd)
            if not stat.S_ISSOCK(bound_stat.st_mode) or bound_stat.st_uid != os.geteuid():
                raise ValueError("Git object proxy socket identity mismatch")
            self._bound_stat = bound_stat
            chmod_target = f"/proc/self/fd/{assert_fd}/{self._socket_name}" if assert_fd is not None and sys.platform == "linux" else socket_path
            os.chmod(chmod_target, 0o600)
            sock.listen(_PROXY_MAX_HANDLERS)
            sock.setblocking(False)
            return sock
        except BaseException:
            sock.close()
            raise

    def _cleanup_pinned_socket(self) -> None:
        dir_fd = self._dir_fd
        self._dir_fd = None
        bound = self._bound_stat
        self._bound_stat = None
        if dir_fd is None:
            return
        try:
            if bound is not None:
                with suppress(OSError):
                    if os.path.samestat(os.lstat(self._socket_name, dir_fd=dir_fd), bound):
                        os.unlink(self._socket_name, dir_fd=dir_fd)
        finally:
            with suppress(OSError):
                os.close(dir_fd)

    def _serve_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_READ)
            while not self._stop.is_set():
                try:
                    events = selector.select(timeout=0.05)
                except (OSError, ValueError):
                    break
                if not events:
                    continue
                try:
                    conn, _ = sock.accept()
                except OSError:
                    if self._stop.is_set():
                        break
                    continue
                if self._stop.is_set() or not self._handler_sem.acquire(blocking=False):
                    with suppress(OSError):
                        conn.close()
                    continue
                thread = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
                with self._clients_lock:
                    if self._stop.is_set():
                        self._handler_sem.release()
                        with suppress(OSError):
                            conn.close()
                        break
                    self._active_conns.add(conn)
                    self._active_threads.add(thread)
                try:
                    thread.start()
                except BaseException:
                    with self._clients_lock:
                        self._active_conns.discard(conn)
                        self._active_threads.discard(thread)
                    with suppress(OSError):
                        conn.close()
                    self._handler_sem.release()
                    continue

    def _sign_reply(self, nonce: str, payload: dict[str, Any]) -> bytes:
        signed = {**payload, "nonce": nonce}
        signed["mac"] = _proxy_hmac(self._key, "resp", signed)
        return (json.dumps(signed, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")

    def _inventory_page(self, req: dict[str, Any]) -> dict[str, Any]:
        if (
            req.get("commit") != self._commit
            or req.get("tree_sha") != self._tree_sha
            or req.get("overlay_sha256") != self._overlay_sha256
        ):
            return {"ok": False, "error": "descriptor mismatch"}
        offset = req.get("offset", 0)
        if type(offset) is not int or not 0 <= offset <= len(self._sorted_items):
            return {"ok": False, "error": "invalid offset"}
        page: list[list[Any]] = []
        wire_budget = _PROXY_FRAME_LIMIT - 2048
        used_bytes = 512
        idx = offset
        while idx < len(self._sorted_items) and len(page) < _PROXY_INVENTORY_PAGE_ENTRIES:
            rel, oid, size = self._sorted_items[idx]
            row = [rel, oid, size]
            row_bytes = len(json.dumps(row, separators=(",", ":"), ensure_ascii=True).encode("ascii")) + 1
            if page and used_bytes + row_bytes > wire_budget:
                break
            page.append(row)
            used_bytes += row_bytes
            idx += 1
        return {
            "ok": True,
            "materialization_sha256": self._materialization_sha256,
            "commit": self._commit,
            "tree_sha": self._tree_sha,
            "offset": offset,
            "objects": page,
            "next_offset": idx if idx < len(self._sorted_items) else None,
        }

    def _send_signed_timeout_reply(self, conn: socket.socket, nonce: str, reply_state: dict[str, bool]) -> None:
        # Reserve a short bounded send timeout even after request deadline expiry so the client
        # receives a mutually authenticated timeout reply rather than an unsigned proxy error.
        conn.settimeout(0.5)
        reply_state["sent"] = True
        conn.sendall(
            self._sign_reply(nonce, {"ok": False, "error": "Git object proxy timed out", "timed_out": True}),
        )

    def _handle_read_blob_request(
        self, conn: socket.socket, req: dict[str, Any], deadline: float, reply_state: dict[str, bool],
    ) -> None:
        nonce = str(req["nonce"])
        oid, size = req.get("oid"), req.get("size")
        if self._stop.is_set() or not isinstance(oid, str) or type(size) is not int or (oid, size) not in self._allowed:
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(self._sign_reply(nonce, {"ok": False, "error": "ungranted blob"}))
            return
        read_deadline = deadline
        req_timeout = req.get("timeout_s")
        if isinstance(req_timeout, int | float) and not isinstance(req_timeout, bool) and req_timeout > 0:
            read_deadline = min(deadline, time.monotonic() + min(float(req_timeout), _PROXY_REQUEST_TIMEOUT))
        try:
            data = self._store.read_blob_bytes(oid, size, deadline=read_deadline)
        except (TimeoutError, ValueError) as error:
            if isinstance(error, TimeoutError) or "timed out" in str(error).lower():
                self._send_signed_timeout_reply(conn, nonce, reply_state)
                return
            raise
        if read_deadline <= time.monotonic():
            self._send_signed_timeout_reply(conn, nonce, reply_state)
            return
        header = self._sign_reply(nonce, {"ok": True, "oid": oid, "size": len(data)})
        _set_remaining_socket_timeout(conn, read_deadline)
        reply_state["sent"] = True
        conn.sendall(header)
        _set_remaining_socket_timeout(conn, read_deadline)
        conn.sendall(data)

    def _dispatch_request(
        self, conn: socket.socket, req: Any, deadline: float, reply_state: dict[str, bool],
    ) -> None:
        nonce = req.get("nonce") if isinstance(req, dict) else None
        if (
            not isinstance(req, dict)
            or not isinstance(nonce, str)
            or len(nonce) != 32
            or not nonce.isascii()
            or req.get("materialization_sha256") != self._materialization_sha256
            or not _verify_proxy_mac(self._key, "req", req)
        ):
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(b'{"ok":false,"error":"unauthorized"}\n')
            return
        op = req.get("op")
        if op == "inventory":
            reply = self._inventory_page(req)
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(self._sign_reply(nonce, reply))
        elif op == "read_blob":
            self._handle_read_blob_request(conn, req, deadline, reply_state)
        else:
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(self._sign_reply(nonce, {"ok": False, "error": "unsupported op"}))

    def _handle_client(self, conn: socket.socket) -> None:
        buf = bytearray()
        deadline = time.monotonic() + _PROXY_REQUEST_TIMEOUT
        reply_state = {"sent": False}
        try:
            _verify_peer_uid(conn)
            raw_line = _sock_read_line(conn, buf, deadline=deadline)
            req = json.loads(raw_line.decode("utf-8"))
            self._dispatch_request(conn, req, deadline, reply_state)
        except (OSError, ValueError, json.JSONDecodeError, RecursionError):
            if not reply_state["sent"]:
                with suppress(OSError):
                    conn.settimeout(0.5)
                    conn.sendall(b'{"ok":false,"error":"proxy error"}\n')
        finally:
            with self._clients_lock:
                self._active_conns.discard(conn)
                self._active_threads.discard(threading.current_thread())
            with suppress(OSError):
                conn.close()
            self._handler_sem.release()

    def close(self) -> None:
        close_deadline = time.monotonic() + _PROXY_CLOSE_TIMEOUT
        self._stop.set()
        sock = self._sock
        self._sock = None
        self._store.abort()
        with self._clients_lock:
            conns = list(self._active_conns)
            threads = list(self._active_threads)
        for conn in conns:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
        if self._thread.is_alive():
            self._thread.join(timeout=max(0.0, close_deadline - time.monotonic()))
        if sock is not None and not self._thread.is_alive():
            with suppress(OSError):
                sock.close()
        with self._clients_lock:
            threads = list(dict.fromkeys([*threads, *self._active_threads]))
            extra_conns = [c for c in self._active_conns if c not in conns]
        for conn in extra_conns:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=max(0.0, close_deadline - time.monotonic()))
        try:
            self._store.close(timeout=max(0.0, close_deadline - time.monotonic()))
        finally:
            self._cleanup_pinned_socket()


class _RemoteGitObjectStore(_BlobLRUMixin):
    """Confined Landlock client using mutual HMAC auth bound to one frozen repo descriptor."""

    def __init__(self, socket_path: Path, *, token: str, materialization_sha256: str):
        if not hasattr(socket, "AF_UNIX"):
            raise ValueError("Remote Git object store requires POSIX AF_UNIX sockets")
        if not token or not token.isascii():
            raise ValueError("Remote Git object store requires an ASCII attempt authorization token")
        self._init_cache()
        self.socket_path = socket_path
        self._key = token.encode("ascii")
        self._materialization_sha256 = materialization_sha256
        self._closed = False

    def _rpc(
        self,
        request: dict[str, Any],
        *,
        expect_payload: bool = False,
        deadline: float | None = None,
    ) -> tuple[dict[str, Any], bytes]:
        if self._closed:
            raise ValueError("Git object store is closed")
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise ValueError("Remote Git object store requires POSIX AF_UNIX sockets")
        nonce = secrets.token_hex(16)
        unsigned = {**request, "materialization_sha256": self._materialization_sha256, "nonce": nonce}
        signed = {**unsigned, "mac": _proxy_hmac(self._key, "req", unsigned)}
        op_deadline = time.monotonic() + _GIT_BLOB_READ_TIMEOUT
        effective_deadline = op_deadline if deadline is None else min(op_deadline, deadline)
        with socket.socket(af_unix, socket.SOCK_STREAM) as conn:
            _set_remaining_socket_timeout(conn, effective_deadline)
            _connect_unix_socket(conn, self.socket_path)
            _verify_peer_uid(conn)
            conn.sendall((json.dumps(signed, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii"))
            buf = bytearray()
            reply = json.loads(
                _sock_read_line(conn, buf, max_bytes=_PROXY_FRAME_LIMIT, deadline=effective_deadline).decode("utf-8")
            )
            if (
                not isinstance(reply, dict)
                or reply.get("nonce") != nonce
                or not _verify_proxy_mac(self._key, "resp", reply)
            ):
                raise ValueError("Git object proxy response failed mutual authentication")
            if reply.get("ok") is not True:
                raise ValueError(f"Git object proxy rejected request: {reply.get('error')}")
            if not expect_payload:
                return reply, b""
            size = reply.get("size")
            if type(size) is not int or not 0 <= size <= _GIT_LRU_SINGLE_MAX:
                raise ValueError("Git object proxy returned invalid payload size")
            return reply, _sock_read_exact(conn, buf, size, deadline=effective_deadline)

    def _validate_inventory_row(
        self,
        row: Any,
        selector_index: _SelectorIndex | None,
        overlay: dict[str, str],
    ) -> tuple[str, str, int]:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError("Git object proxy returned malformed inventory entry")
        rel, oid, size = row
        if (
            not isinstance(rel, str)
            or not isinstance(oid, str)
            or not _GIT_OID_RE.fullmatch(oid)
            or type(size) is not int
            or not 0 <= size <= _GIT_LRU_SINGLE_MAX
        ):
            raise ValueError("Git object proxy returned invalid inventory entry")
        definition_bundles.relative_path(rel, "Repository view")
        if ".git" in rel.lower().split("/") or (selector_index is not None and not selector_index.matches_file(rel)):
            raise ValueError("Git object proxy returned unselected or forbidden repository path")
        if rel in overlay and overlay[rel] != oid:
            raise ValueError("Git object proxy inventory differs from frozen overlay")
        return rel, oid, size

    def index_objects(
        self,
        commit: str,
        paths: list[str] | None,
        overlay: dict[str, str],
        expected_tree: str,
    ) -> dict[str, tuple[str, int]]:
        selector_index = _SelectorIndex.build(paths)
        overlay_sha256 = canonical_sha256(overlay) if overlay else None
        objects: dict[str, tuple[str, int]] = {}
        total_path_bytes = 0
        offset: int | None = 0
        while offset is not None:
            reply, _ = self._rpc({
                "op": "inventory",
                "commit": commit,
                "tree_sha": expected_tree,
                "overlay_sha256": overlay_sha256,
                "offset": offset,
            })
            if (
                reply.get("materialization_sha256") != self._materialization_sha256
                or reply.get("commit") != commit
                or reply.get("tree_sha") != expected_tree
                or reply.get("offset") != offset
            ):
                raise ValueError("Git object proxy inventory differs from pinned repository view")
            rows = reply.get("objects")
            if not isinstance(rows, list):
                raise ValueError("Git object proxy returned malformed inventory page")
            for row in rows:
                rel, oid, size = self._validate_inventory_row(row, selector_index, overlay)
                total_path_bytes += len(rel.encode("utf-8"))
                if rel in objects or len(objects) >= _GIT_MAX_FILES or total_path_bytes > _GIT_MAX_PATH_BYTES:
                    raise ValueError("Repository view exceeds its bounded inventory")
                objects[rel] = (oid, size)
            next_offset = reply.get("next_offset")
            if next_offset is not None and (
                type(next_offset) is not int or not rows or next_offset != offset + len(rows)
            ):
                raise ValueError("Git object proxy returned invalid inventory cursor")
            offset = next_offset
        if not set(overlay).issubset(objects):
            raise ValueError("Git object proxy inventory is missing frozen overlay entries")
        _reject_path_collisions(objects)
        return objects

    def _fetch_verified_blob(self, oid: str, expected_size: int, *, deadline: float | None = None) -> bytes:
        req: dict[str, Any] = {"op": "read_blob", "oid": oid, "size": expected_size}
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Git object proxy request timed out")
            req["timeout_s"] = max(0.001, round(min(remaining, _PROXY_REQUEST_TIMEOUT), 3))
        reply, data = self._rpc(req, expect_payload=True, deadline=deadline)
        if reply.get("oid") != oid or len(data) != expected_size:
            raise ValueError("Git blob differs from its pinned inventory")
        _verify_git_object_oid("blob", oid, data)
        return data

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cache.clear()
            self._cache_bytes = 0


class _GitBlobResource:
    """Lazy zero-copy repository file backed by a pinned Git blob OID."""

    def __init__(self, store: _GitObjectStore | _RemoteGitObjectStore, oid: str, size: int):
        self.store = store
        self.oid = oid
        self.size = size
        self._sha256: str | None = None

    def is_cached(self) -> bool:
        return self.store.is_cached(self.oid)

    @property
    def sha256(self) -> str:
        if self._sha256 is None:
            _, digest = self.store.read_blob_digest(self.oid, self.size)
            self._sha256 = digest
        return self._sha256

    @property
    def line_index(self) -> _LineIndex:
        return self.store.read_blob_line_index(self.oid, self.size)

    def line_index_for_bytes(self, data: bytes) -> _LineIndex:
        return self.store.line_index_from_bytes(self.oid, data)

    @property
    def line_offsets(self) -> array:
        return self.line_index.line_offsets

    def read_with_budget(self, budget: _ColdBlobBudget) -> tuple[str, bytes | None]:
        return self.store.read_blob_with_budget(self.oid, self.size, budget)

    def read(self, start: int, end: int) -> bytes:
        data = self.store.read_blob_bytes(self.oid, self.size)
        return data[start:end]

    def read_cached(self, start: int, end: int, cache: dict[int, bytes]) -> bytes:
        del cache
        return self.read(start, end)


@dataclass(slots=True)
class _ChunkContext:
    resource: _SnapshotResource | _GitBlobResource
    raw: bytes
    pos: int
    block_cache: dict[int, bytes]
    full_blob: bytes | None = None


def _prune_block_cache(cache: dict[int, bytes], pos: int) -> None:
    keep_from = max(0, pos - _GREP_PREVIEW_BYTES - 5) // _PAGE_BYTES
    for idx in [key for key in cache if key < keep_from]:
        del cache[idx]


def _utf8_seq_len(lead: int) -> int:
    if 0xC2 <= lead <= 0xDF:
        return 2
    if 0xE0 <= lead <= 0xEF:
        return 3
    if 0xF0 <= lead <= 0xF4:
        return 4
    return 0


def _valid_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _trim_left_utf8(window: bytes, win_start: int, win_end: int, anchor: int) -> int:
    for start in range(max(0, win_start - 3), win_start):
        seq_len = _utf8_seq_len(window[start])
        end = start + seq_len
        if seq_len and win_start < end <= min(win_end, anchor) and _valid_utf8(window[start:end]):
            return end
    return win_start


def _trim_right_utf8(window: bytes, win_start: int, win_end: int) -> int:
    for start in range(max(win_start, win_end - 3), win_end):
        seq_len = _utf8_seq_len(window[start])
        end = start + seq_len
        if seq_len and win_end < end <= len(window) and _valid_utf8(window[start:end]):
            return start
    return win_end


def _find_line_bounds(window: bytes, anchor: int, read_start: int, size: int) -> tuple[int, int, bool, bool]:
    left_nl = max(window.rfind(b"\n", 0, anchor), window.rfind(b"\r", 0, anchor))
    if left_nl >= 0:
        line_start, clipped_left = left_nl + 1, False
    else:
        line_start, clipped_left = 0, read_start > 0
    right_breaks = [idx for sep in (b"\n", b"\r") if (idx := window.find(sep, anchor)) >= 0]
    if right_breaks:
        line_end, clipped_right = min(right_breaks), False
    else:
        line_end, clipped_right = len(window), read_start + len(window) < size
    return line_start, line_end, clipped_left, clipped_right


@dataclass(slots=True)
class _PreviewParts:
    before: str
    match: str
    after: str
    left_clipped: bool
    right_clipped: bool

    def render(self) -> str:
        return (
            ("..." if self.left_clipped else "")
            + self.before + self.match + self.after
            + ("..." if self.right_clipped else "")
        )


def _grep_preview_parts(ctx: _ChunkContext, hit_offset: int, needle_len: int) -> _PreviewParts:
    read_start = max(0, hit_offset - _GREP_PREVIEW_BYTES - 5)
    read_end = min(ctx.resource.size, hit_offset + _GREP_PREVIEW_BYTES + 4)
    if ctx.full_blob is not None:
        window = ctx.full_blob[read_start:read_end]
    elif ctx.pos <= read_start and read_end <= ctx.pos + len(ctx.raw):
        window = ctx.raw[read_start - ctx.pos:read_end - ctx.pos]
    else:
        window = ctx.resource.read_cached(read_start, read_end, ctx.block_cache)
    anchor = hit_offset - read_start
    if anchor > 0 and window[anchor:anchor + 1] == b"\n" and window[anchor - 1:anchor] == b"\r":
        anchor -= 1
    line_start, line_end, clipped_left, clipped_right = _find_line_bounds(window, anchor, read_start, ctx.resource.size)
    match_visible = min(needle_len, line_end - anchor)
    left_budget = max(0, (_GREP_PREVIEW_BYTES - match_visible) // 2)
    win_start = max(line_start, anchor - left_budget)
    win_end = min(line_end, win_start + _GREP_PREVIEW_BYTES)
    win_start = max(line_start, win_end - _GREP_PREVIEW_BYTES)
    left_clipped = clipped_left or win_start > line_start
    right_clipped = clipped_right or win_end < line_end
    if left_clipped:
        win_start = _trim_left_utf8(window, win_start, win_end, anchor)
    if right_clipped:
        win_end = _trim_right_utf8(window, win_start, win_end)
    match_end = min(win_end, anchor + match_visible)
    return _PreviewParts(
        before=window[win_start:anchor].decode("utf-8", errors="replace"),
        match=window[anchor:match_end].decode("utf-8", errors="replace"),
        after=window[match_end:win_end].decode("utf-8", errors="replace"),
        left_clipped=left_clipped,
        right_clipped=right_clipped,
    )


def _next_line_number(ctx: _ChunkContext, index: int, prev: tuple[int, int] | None) -> int:
    next_byte = ctx.raw[index:index + 1]
    if prev is not None:
        prev_index, prev_line = prev
        return prev_line + _line_break_count(ctx.raw[prev_index:index], next_byte)
    hit_offset = ctx.pos + index
    block = hit_offset // _PAGE_BYTES
    block_start = block * _PAGE_BYTES
    if ctx.full_blob is not None and isinstance(ctx.resource, _GitBlobResource):
        breaks = ctx.resource.line_index_for_bytes(ctx.full_blob).line_offsets[block]
    else:
        breaks = ctx.resource.line_offsets[block]
    if block_start < ctx.pos:
        prefix = (
            ctx.full_blob[block_start:ctx.pos]
            if ctx.full_blob is not None
            else ctx.resource.read_cached(block_start, ctx.pos, ctx.block_cache)
        )
        breaks += _line_break_count(prefix, ctx.raw[:1]) + _line_break_count(ctx.raw[:index], next_byte)
    else:
        breaks += _line_break_count(ctx.raw[block_start - ctx.pos:index], next_byte)
    return 1 + breaks


def _max_fitting(hi: int, pred) -> int:
    lo = 0
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if pred(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo


def _render_context(parts: _PreviewParts, extra: int, left_ell: str, right_ell: str) -> str:
    take_before = min(len(parts.before), extra // 2)
    take_after = min(len(parts.after), extra - take_before)
    take_before = min(len(parts.before), extra - take_after)
    b_text = parts.before[len(parts.before) - take_before:] if take_before else ""
    return left_ell + b_text + parts.match + parts.after[:take_after] + right_ell


def _require_fitted_hit(hit: dict, parts: _PreviewParts, bounds: tuple[int, int, int]) -> dict:
    max_scan_bytes, cursor_bound, limit = bounds

    def fits(preview: str) -> bool:
        candidate = {"hits": [{**hit, "preview": preview}], "scanned_bytes": max_scan_bytes, "next_cursor": cursor_bound}
        return _serialized_response_bytes(candidate) <= limit

    if not fits(""):
        raise ValueError("Task search hit exceeds the grep page limit")
    left_ell = "..." if (parts.left_clipped or parts.before) else ""
    right_ell = "..." if (parts.right_clipped or parts.after) else ""
    if fits(left_ell + parts.match + right_ell):
        total = len(parts.before) + len(parts.after)
        best = _max_fitting(total, lambda extra: fits(_render_context(parts, extra, left_ell, right_ell)))
        take_before = min(len(parts.before), best // 2)
        take_after = min(len(parts.after), best - take_before)
        take_before = min(len(parts.before), best - take_after)
        final_left = "..." if (parts.left_clipped or take_before < len(parts.before)) else ""
        final_right = "..." if (parts.right_clipped or take_after < len(parts.after)) else ""
        return {**hit, "preview": _render_context(parts, best, final_left, final_right)}
    if parts.match and fits(left_ell + parts.match[:1] + "..."):
        best = _max_fitting(len(parts.match), lambda count: fits(left_ell + parts.match[:count] + "..."))
        return {**hit, "preview": left_ell + parts.match[:best] + "..."}
    return {**hit, "preview": "..." if fits("...") else ""}


def verify_input_inventory(prepared: dict, scope: dict, path: Path) -> None:
    """Reconstruct the exact resource selection from the original admitted leaf."""
    leaf = next(item for item in prepared["composition"]["instances"] if item["path"] == prepared["request"]["instance"])
    inventory = prepared["request"].get("attachment_inventory")
    if inventory is None:
        expected = _local_scope_entries(prepared, leaf, scope["run_id"], path, True)
    else:
        expected = inventory["files"]
    if scope["files"] != expected or scope["schema_version"] != (2 if inventory is not None else 1):
        raise ValueError("Task MCP inventory differs from the original input")


class _ExternalArtifact:
    def __init__(self, descriptor: dict):
        self.handle = descriptor["handle"]
        self.root = Path(descriptor["grant_root"])
        self.tables = Path(descriptor["block_table_dir"])
        if not self.root.is_absolute() or not self.tables.is_absolute():
            raise ValueError("External artifacts require absolute grant and block table directories")
        self.store = LocalReadOnlyArtifactStore()
        self.store.verify(self.handle, grant_root=self.root, block_table_dir=self.tables)

    def metadata(self) -> dict:
        return {"kind": "external_artifact", "size": self.handle["size_bytes"], "sha256": self.handle["sha256"],
                "media_type": self.handle["media_type"], "format_hint": self.handle["format_hint"],
                "has_derived_index": bool(self.handle.get("derived_index")), "inlined_in_prompt": False}

    def read(self, start: int, end: int) -> bytes:
        try:
            return self.store.read_slice(self.handle, grant_root=self.root, block_table_dir=self.tables,
                                         offset=start, max_bytes=end - start)
        except OSError:
            raise ValueError("External artifact is unavailable under its grant") from None


def _external_resources(document: dict) -> dict[str, _ExternalArtifact]:
    resources = {}
    for uri, descriptor in document.get("external_artifacts", {}).items():
        definition_bundles.relative_path(uri, "External artifact")
        if uri in document["files"]:
            raise ValueError("External artifact URI already exists in the task scope")
        resources[uri] = _ExternalArtifact(descriptor)
    return resources


def _select_grep_uris(repo_files: dict[str, dict], path: str) -> list[str]:
    if not isinstance(path, str) or len(path) > 1100:
        raise ValueError("Expected a valid repository path")
    if not path or path == "repo":
        return sorted(repo_files)
    definition_bundles.relative_path(path, "Task MCP")
    display = path[:256] + ("..." if len(path) > 256 else "")
    if path.startswith("repo/"):
        selected = [uri for uri in sorted(repo_files) if uri == path or uri.startswith(path + "/")]
        if not selected:
            raise ValueError(f"Unknown repository path: {display!r}. Call list(path='repo') to inspect valid repository URIs.")
        return selected
    prefixed = "repo/" + path
    if any(uri == prefixed or uri.startswith(prefixed + "/") for uri in repo_files):
        prefixed_display = prefixed[:256] + ("..." if len(prefixed) > 256 else "")
        raise ValueError(
            f"Unknown repository path: {display!r}. Repository paths start with 'repo/' (did you mean {prefixed_display!r}?)."
        )
    raise ValueError(
        f"Unknown repository path: {display!r}. Repository paths start with 'repo/'. "
        "Call list(path='repo') to inspect valid repository URIs."
    )


def _resolve_line_range(
    line_index: _LineIndex | None,
    start_line: int | None,
    end_line: int | None,
    read_block: Callable[[int, int], bytes],
) -> tuple[int, int, int | None]:
    if line_index is None:
        raise ValueError(
            "Line-addressed read is limited to resources up to 10 MiB; "
            "use offset/max_bytes or query() for larger external artifacts"
        )
    effective_start = 1 if start_line is None else start_line
    if line_index.total_lines == 0:
        if effective_start > 1:
            raise ValueError(f"Read start_line {effective_start} exceeds file line count (0)")
        return 0, 0, None
    if effective_start > line_index.total_lines:
        raise ValueError(f"Read start_line {effective_start} exceeds file line count ({line_index.total_lines})")
    byte_start = line_index.line_start_offset(effective_start, read_block)
    requested_end = (
        line_index.size
        if (end_line is None or end_line >= line_index.total_lines)
        else line_index.line_start_offset(end_line + 1, read_block)
    )
    return byte_start, requested_end, effective_start if requested_end > byte_start else None


def _validate_line_bounds(start_line: int | None, end_line: int | None) -> None:
    if start_line is not None:
        contracts.validate(start_line, {"type": "integer", "minimum": 1}, "Read start_line")
    if end_line is not None:
        contracts.validate(end_line, {"type": "integer", "minimum": 1}, "Read end_line")
    effective_start = 1 if start_line is None else start_line
    if end_line is not None and end_line < effective_start:
        raise ValueError("Read end_line must be greater than or equal to start_line")


def _start_line_for_byte_offset(
    byte_start: int,
    size: int,
    line_index: _LineIndex | None,
    read_block: Callable[[int, int], bytes],
) -> int | None:
    if byte_start == size:
        return None
    if line_index is not None:
        return line_index.line_at_offset(byte_start, read_block)
    return 1 if byte_start == 0 else None


class ResourceView:
    """A bounded, verified URI table. Tool arguments never address host files."""

    def __init__(self, document: dict, *, scope: Path | None = None):
        contracts.validate(document, SCOPE_SCHEMA, "Task MCP scope")
        check_scope_capacity(document)
        self.document = document
        self._enforce_response_limit: bool = "max_response_bytes" in document
        self.max_response_bytes: int = document.get("max_response_bytes", _PAGE_BYTES)
        self.external = _external_resources(document)
        self.repo_files: dict[str, dict] = {}
        self._git_store: _GitObjectStore | _RemoteGitObjectStore | None = None
        self._scope = scope
        self._query_slots = count()
        self.contents: dict[str, bytes | _SnapshotResource | _GitBlobResource] = {}
        self._evidence_selectors: dict[str, str] = {}
        self._uri_to_selector: dict[str, str] = {}
        self._required_uris: frozenset[str] = frozenset(
            uri for uri, details in document["files"].items() if not _is_inlined_in_prompt(uri, details)
        )
        self._read_spans: dict[str, list[tuple[int, int]]] = {}
        self._line_indexes: dict[str, _LineIndex] = {}
        try:
            if "repo_view" in document:
                self._mount_repo(document["repo_view"])
            if document["schema_version"] == 2:
                root = shared_scope_root(document, scope)
                self.contents.update({uri: _SnapshotResource(root, handle["relative_path"], handle["size"],
                                                             handle["sha256"], sealed=True)
                                      for uri, handle in document["files"].items()})
            else:
                self._load_inline_files(document, scope)
            self._index_evidence_selectors()
            self._validate_list_entry_limits()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._git_store is not None:
            self._git_store.close()

    def __enter__(self) -> "ResourceView":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _load_inline_files(self, document: dict, scope: Path | None) -> None:
        total = 0
        for uri, details in document["files"].items():
            definition_bundles.relative_path(uri, "Task MCP")
            _check_resource_sources(uri, details)
            size = details["size"]
            total += size
            if total > _MAX_RESOURCE_BYTES:
                raise ValueError("Task MCP scope content is oversized or differs from its identity")
            if "asset_path" in details:
                if scope is None:
                    raise ValueError("Task MCP file-backed scope requires its original run path")
                relative = definition_bundles.relative_path(details["asset_path"], "Task MCP asset")
                assets = snapshot_assets(scope, document["run_id"])
                name = (assets / relative).relative_to(scope.parent).as_posix()
                self.contents[uri] = _SnapshotResource(scope.parent, name, size, details["sha256"])
                continue
            content = base64.b64decode(details["content_base64"], validate=True)
            if len(content) != size or hashlib.sha256(content).hexdigest() != details["sha256"]:
                raise ValueError("Task MCP scope content is oversized or differs from its identity")
            self.contents[uri] = content

    def _min_read_envelope_bytes(self, name: str, entry: dict) -> int:
        size = entry["size"]
        content_obj = self.contents.get(name)
        total_lines = content_obj.line_index.total_lines if isinstance(content_obj, _SnapshotResource) else size
        probe = {
            "uri": name,
            "sha256": entry.get("sha256", "0" * 64),
            "size": size,
            **{k: entry[k] for k in ("commit", "overlay_sha256") if k in entry},
            "offset": max(0, size - 1),
            "encoding": "utf-8",
            "content": "X" if size else "",
            "next_offset": max(size, 1000) if size > 1 else None,
            "start_line": total_lines if size else None,
            "end_line": total_lines if size else None,
            "total_lines": total_lines if size else 0,
            "next_line": max(total_lines, 1000) if size > 1 else None,
            "eof": size <= 1,
            **({"unread_ranges": [[1, max(1, total_lines)]] if size > 1 else []} if name in self._required_uris else {}),
        }
        return _serialized_response_bytes(probe)

    def _validate_list_entry_limits(self) -> None:
        all_names = self.contents.keys() | self.external.keys()
        worst_next = max(len(all_names), 1000)
        for name in all_names:
            entry = self._list_entry(name)
            if _serialized_response_bytes({"files": [entry], "next_offset": worst_next}) > self.max_response_bytes:
                raise ValueError("Task resource metadata exceeds the list page limit")
            if self._enforce_response_limit and self._min_read_envelope_bytes(name, entry) > self.max_response_bytes:
                raise ValueError("Task MCP read response metadata exceeds response byte limit")

    def _index_evidence_selectors(self) -> None:
        for uri, details in self.document["files"].items():
            sources = details["sources"]
            if len(sources) == 1 and sources[0].get("kind") == "operator_evidence":
                selector = f"operator-evidence/{sources[0]['ordinal']:04d}"
                if selector in self._evidence_selectors or selector in self.contents or selector in self.external:
                    raise ValueError("Duplicate operator evidence selector in Task MCP scope")
                self._evidence_selectors[selector] = uri
                self._uri_to_selector[uri] = selector

    def _mount_repo(self, repo: dict) -> None:
        root = Path(repo["root"])
        if not root.is_absolute() or not Path(repo["repository"]).is_absolute() or ".git" in (part.lower() for part in root.parts):
            raise ValueError("Invalid repository root or inventory size")
        socket_env = os.environ.get(GIT_STORE_SOCKET_ENV, "").strip()
        use_proxy = repo.get("mode") == "git-objects" and bool(socket_env)
        verify_repo_materialization(repo, check_store_isolation=not use_proxy)
        if any(uri == "repo" or uri.startswith("repo/") for uri in self.external.keys() | self.document["files"].keys()):
            raise ValueError("Repository resource namespace overlaps another grant")
        if repo.get("mode") == "git-objects":
            self._mount_git_repo(repo, proxy_socket=Path(socket_env) if use_proxy else None)
            return
        if sum(item["size"] for item in repo["files"].values()) > _REPO_BYTES:
            raise ValueError("Invalid repository root or inventory size")
        for name, item in repo["files"].items():
            relative = definition_bundles.relative_path(name, "Repository view")
            uri = "repo/" + name
            if ".git" in (part.lower() for part in relative.parts):
                raise ValueError("Forbidden repository control path")
            self.contents[uri] = _SnapshotResource(root, name, item["size"], item["sha256"], sealed=True)
            self.repo_files[uri] = item

    def _mount_git_repo(self, repo: dict, *, proxy_socket: Path | None = None) -> None:
        if proxy_socket is not None:
            token = os.environ.get(GIT_STORE_AUTH_ENV, "").strip()
            store: _GitObjectStore | _RemoteGitObjectStore = _RemoteGitObjectStore(
                proxy_socket,
                token=token,
                materialization_sha256=repo["materialization_sha256"],
            )
        else:
            store = _GitObjectStore(Path(repo["git_dir"]))
        self._git_store = store
        objects = store.index_objects(repo["commit"], repo["paths"], repo.get("overlay", {}), repo["tree_sha"])
        if _git_inventory_sha256(objects) != repo["inventory_sha256"]:
            raise ValueError("Repository inventory differs from its sealed descriptor")
        for name, (oid, size) in objects.items():
            relative = definition_bundles.relative_path(name, "Repository view")
            uri = "repo/" + name
            if ".git" in (part.lower() for part in relative.parts):
                raise ValueError("Forbidden repository control path")
            self.contents[uri] = _GitBlobResource(store, oid, size)
            self.repo_files[uri] = {"size": size, "git_object": oid}

    @classmethod
    def load(cls, path: Path, expected: str):
        return cls(read_scope(path, expected), scope=path)

    def _list_entry(self, name: str) -> dict:
        if name in self.repo_files:
            return {"uri": name, **self.repo_files[name], "kind": "repo_file", "inlined_in_prompt": False,
                    **{k: v for k, v in self.document["repo_view"].items() if k in ("commit", "overlay_sha256")}}
        if name in self.external:
            return {"uri": name, **self.external[name].metadata()}
        raw = self.document["files"][name]
        details = {key: raw[key] for key in ("sha256", "size", "sources")}
        entry = {"uri": name, **details, "inlined_in_prompt": _is_inlined_in_prompt(name, raw)}
        if selector := self._uri_to_selector.get(name):
            entry["selector"] = selector
        return entry

    def list(self, path: str = "", offset: int = 0, max_entries: int = 100) -> dict:
        if path:
            definition_bundles.relative_path(path, "Task MCP")
        contracts.validate(offset, {"type": "integer", "minimum": 0}, "List offset")
        contracts.validate(max_entries, {"type": "integer", "minimum": 1, "maximum": 100}, "List page size")
        names = [name for name in sorted(self.contents.keys() | self.external.keys()) if not path or name.startswith(path + "/")]
        if path and not names and not (path == "repo" and "repo_view" in self.document):
            raise ValueError("Unknown task resource directory")
        if offset > len(names):
            raise ValueError("List offset exceeds the selected directory")
        selected: list[dict] = []
        for name in names[offset:offset + max_entries]:
            entry = self._list_entry(name)
            candidate_next = offset + len(selected) + 1 if offset + len(selected) + 1 < len(names) else None
            if _serialized_response_bytes({"files": [*selected, entry], "next_offset": candidate_next}) > self.max_response_bytes:
                if not selected:
                    raise ValueError("Task resource metadata exceeds the list page limit")
                break
            selected.append(entry)
        return {"files": selected,
                "next_offset": offset + len(selected) if offset + len(selected) < len(names) else None}

    def _block_reader(
        self,
        content: bytes | _SnapshotResource | _GitBlobResource | _ExternalArtifact,
        size: int,
        cache: dict[int, bytes],
    ) -> Callable[[int, int], bytes]:
        if isinstance(content, bytes):
            return lambda start, end: content[start:end]
        if isinstance(content, _SnapshotResource | _GitBlobResource):
            return lambda start, end: content.read_cached(start, end, cache)

        def read_external(start: int, end: int) -> bytes:
            if start == end:
                return b""
            idx = start // _PAGE_BYTES
            block_start = idx * _PAGE_BYTES
            block_end = min(block_start + _PAGE_BYTES, size)
            if idx == (end - 1) // _PAGE_BYTES:
                if idx in cache:
                    return cache[idx][start - block_start:end - block_start]
                if start == block_start and end == block_end:
                    block = content.read(block_start, block_end)
                    cache[idx] = block
                    return block
            return content.read(start, end)

        return read_external

    def _line_index_for(
        self,
        uri: str,
        content: bytes | _SnapshotResource | _GitBlobResource | _ExternalArtifact,
        size: int,
        read_block: Callable[[int, int], bytes],
        *,
        allow_external_scan: bool,
    ) -> _LineIndex | None:
        if isinstance(content, _SnapshotResource | _GitBlobResource):
            return content.line_index
        if uri in self._line_indexes:
            return self._line_indexes[uri]
        if isinstance(content, bytes):
            index = _build_line_index(size, read_block)
            self._line_indexes[uri] = index
            return index
        if not allow_external_scan or size > _MAX_EXTERNAL_LINE_INDEX_BYTES:
            return None
        block_bytes = content.handle["block_bytes"]
        read_step = block_bytes * max(1, _PAGE_BYTES // block_bytes)
        index = _build_line_index(size, content.read, read_step=read_step)
        self._line_indexes[uri] = index
        return index

    def _resolve_read_uri(self, path: str) -> str:
        canonical = self._evidence_selectors.get(path, path)
        if canonical not in self.contents and canonical not in self.external:
            hint = ""
            if len(path) <= 512:
                definition_bundles.relative_path(path, "Task MCP")
                candidates = sorted(self.contents.keys() | self.external.keys() | self._evidence_selectors.keys())
                matches = get_close_matches(path, candidates, n=1)
                if matches:
                    matched = self._evidence_selectors.get(matches[0], matches[0])
                    selector = self._uri_to_selector.get(matched)
                    hint = f" Closest available URI: {matched}" + (f" (selector: {selector})" if selector else "")
            display = path[:256] + ("..." if len(path) > 256 else "")
            raise ValueError(f"Unknown task resource: {display!r}. Call list() to inspect valid URIs.{hint}")
        definition_bundles.relative_path(canonical, "Task MCP")
        return canonical

    def read(
        self,
        path: str,
        offset: int | None = None,
        max_bytes: int | None = None,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> dict:
        canonical = self._resolve_read_uri(path)
        line_mode = start_line is not None or end_line is not None
        if line_mode and offset is not None:
            raise ValueError("Cannot combine start_line/end_line with offset")
        if max_bytes is not None:
            contracts.validate(max_bytes, {"type": "integer", "minimum": 1, "maximum": _PAGE_BYTES}, "Read page size")
        effective_max_bytes = _PAGE_BYTES if max_bytes is None else max_bytes
        content = self.external[canonical] if canonical in self.external else self.contents[canonical]
        details = self._list_entry(canonical)
        if isinstance(content, _GitBlobResource):
            details = {**details, "sha256": content.sha256}
        size = details["size"]
        if line_mode:
            _validate_line_bounds(start_line, end_line)
        else:
            byte_start = 0 if offset is None else offset
            contracts.validate(byte_start, {"type": "integer", "minimum": 0, "maximum": size}, "Read offset")

        block_cache: dict[int, bytes] = {}
        read_block = self._block_reader(content, size, block_cache)
        line_index = self._line_index_for(
            canonical, content, size, read_block, allow_external_scan=line_mode or (offset is None and max_bytes is None),
        )
        if line_mode:
            byte_start, requested_end, start_line_at_offset = _resolve_line_range(line_index, start_line, end_line, read_block)
            snap_lines = True
        else:
            byte_start = 0 if offset is None else offset
            requested_end = size
            snap_lines = max_bytes is None
            start_line_at_offset = _start_line_for_byte_offset(byte_start, size, line_index, read_block)

        window_end = min(requested_end, byte_start + effective_max_bytes)
        if byte_start == window_end and not isinstance(content, bytes):
            window = content.read(byte_start, window_end)
        else:
            window = read_block(byte_start, window_end)
        peek_byte = read_block(window_end, window_end + 1) if (window.endswith(b"\r") and window_end < size) else b""
        window_truncated = window_end < requested_end
        if line_mode and window and window_truncated and (
            (window == b"\r" and peek_byte == b"\n")
            or _is_incomplete_utf8_start(window, read_block(window_end, min(window_end + 3, size)))
        ):
            raise ValueError("Read max_bytes is too small to fit a complete UTF-8 character or CRLF sequence in line mode")

        prior_spans = self._read_spans.get(canonical, []) if canonical in self._required_uris else None
        ctx = _ReadContext(
            uri=canonical,
            details=details,
            offset=byte_start,
            size=size,
            window=window,
            window_truncated=window_truncated,
            peek_byte=peek_byte,
            limit=self.max_response_bytes,
            enforce_limit=self._enforce_response_limit,
            snap_lines=snap_lines,
            line_index=line_index,
            start_line_at_offset=start_line_at_offset,
            prior_spans=prior_spans,
            read_block=read_block,
        )
        fitted = _fit_read_payload(ctx)
        if canonical in self._required_uris:
            actual_end = fitted["next_offset"] if fitted["next_offset"] is not None else size
            self._read_spans[canonical] = _merge_byte_spans([*self._read_spans.get(canonical, []), (byte_start, actual_end)])
        return fitted

    def grep(self, literal: str, path: str = "", **options: Unpack[GrepOptions]) -> dict:
        """Search UTF-8 literal bytes, optionally folding ASCII case and restricting to a repo path prefix.

        Cursor counts bytes across the selected sorted repository files. Each hit includes ``uri``,
        byte ``offset``, 1-based ``line``, and a bounded single-line ``preview``.
        """
        if unknown := options.keys() - GrepOptions.__annotations__.keys():
            raise TypeError(f"Unknown grep options: {sorted(unknown)}")
        if "repo_view" not in self.document:
            raise ValueError("Repository search requires a frozen repository view")
        if not isinstance(literal, str) or len(literal) > 1024:
            raise ValueError("Expected a literal of 1–1024 bytes")
        ignore_case = options.get("ignore_case", False)
        cursor = options.get("cursor", 0)
        max_scan_bytes = options.get("max_scan_bytes", _SCAN_BYTES)
        max_hits = options.get("max_hits", 100)
        needle = literal.encode("utf-8")
        if not 1 <= len(needle) <= 1024 or type(ignore_case) is not bool:
            raise ValueError("Expected a literal of 1–1024 bytes and a boolean case option")
        selected_uris = _select_grep_uris(self.repo_files, path)
        contracts.validate(max_scan_bytes, {"type": "integer", "minimum": len(needle), "maximum": _SCAN_BYTES}, "Scan bytes")
        contracts.validate(max_hits, {"type": "integer", "minimum": 1, "maximum": 100}, "Hit count")
        total = sum(self.repo_files[uri]["size"] for uri in selected_uris)
        contracts.validate(cursor, {"type": "integer", "minimum": 0, "maximum": total}, "Search cursor")
        query = _GrepQuery(
            selected_uris=selected_uris,
            total_bytes=total,
            needle=needle.lower() if ignore_case else needle,
            ignore_case=ignore_case,
            cursor=cursor,
            max_scan_bytes=max_scan_bytes,
            max_hits=max_hits,
        )
        return self._search_page(query)

    def _repo_resource(self, uri: str) -> _SnapshotResource | _GitBlobResource:
        resource = self.contents[uri]
        if not isinstance(resource, _SnapshotResource | _GitBlobResource):
            raise TypeError(f"Expected repository resource for {uri!r}")
        return resource

    def _record_cold_skip(
        self,
        uri: str,
        size: int,
        state: tuple[Any, Any, int],
        bounds: tuple[int, int],
    ) -> bool:
        hits, skipped_files, scanned = state
        max_scan_bytes, cursor_bound = bounds
        skip = {"uri": uri, "size": size, "reason": "exceeds_max_scan_bytes"}
        candidate = {
            "hits": hits, "scanned_bytes": max_scan_bytes,
            "next_cursor": cursor_bound, "skipped_files": [*skipped_files, skip],
        }
        if _serialized_response_bytes(candidate) > self.max_response_bytes and (hits or skipped_files or scanned):
            return False
        skipped_files.append(skip)
        return True

    def _scan_chunk_hits(
        self,
        uri: str,
        ctx: _ChunkContext,
        query: _GrepQuery,
        state: tuple[Any, Any],
        cursor_bound: int,
    ) -> int | None:
        hits, skipped_files = state
        searchable = ctx.raw.lower() if query.ignore_case else ctx.raw
        start, prev_line = 0, None
        while (index := searchable.find(query.needle, start)) >= 0:
            line_number = _next_line_number(ctx, index, prev_line)
            prev_line = (index, line_number)
            parts = _grep_preview_parts(ctx, ctx.pos + index, len(query.needle))
            hit = {"uri": uri, "offset": ctx.pos + index, "line": line_number, "preview": parts.render()}
            candidate = {
                "hits": [*hits, hit], "scanned_bytes": query.max_scan_bytes, "next_cursor": cursor_bound,
                **({"skipped_files": skipped_files} if skipped_files else {}),
            }
            if _serialized_response_bytes(candidate) > self.max_response_bytes:
                if hits or skipped_files:
                    return ctx.pos + index
                hit = _require_fitted_hit(hit, parts, (query.max_scan_bytes, cursor_bound, self.max_response_bytes))
            hits.append(hit)
            start = index + 1
            if len(hits) == query.max_hits:
                return ctx.pos + start
        return None

    def _load_git_search_blob(
        self,
        uri: str,
        resource: _GitBlobResource,
        query: _GrepQuery,
        state: tuple[Any, Any, Any],
        cursor_bound: int,
    ) -> tuple[str, bytes | None]:
        hits, skipped_files, counters = state
        size = self.repo_files[uri]["size"]
        has_progress = bool(hits or skipped_files or counters[0])
        budget = _ColdBlobBudget(
            remaining_bytes=query.max_scan_bytes - counters[1],
            remaining_reads=_GIT_GREP_MAX_COLD_READS - counters[2],
            max_scan_bytes=query.max_scan_bytes,
            deadline=counters[3],
            allow_timeout_defer=has_progress,
        )
        status, fetched = resource.read_with_budget(budget)
        if status == "defer":
            return "defer", None
        if status == "skip":
            recorded = self._record_cold_skip(uri, size, (hits, skipped_files, counters[0]), (query.max_scan_bytes, cursor_bound))
            return ("skip_done" if recorded else "defer"), None
        if status == "cold":
            counters[1] += size
            counters[2] += 1
        return "ready", fetched

    def _search_file(
        self,
        uri: str,
        base: int,
        query: _GrepQuery,
        state: tuple[Any, Any, Any],
        cursor_bound: int,
    ) -> int | None:
        hits, skipped_files, counters = state
        size = self.repo_files[uri]["size"]
        pos = max(0, query.cursor - base)
        resource = self._repo_resource(uri)
        full_blob: bytes | None = None
        block_cache: dict[int, bytes] = {}
        while pos + len(query.needle) <= size:
            width = min(_PAGE_BYTES, size - pos, query.max_scan_bytes - counters[0])
            if width < len(query.needle):
                return base + pos
            if isinstance(resource, _GitBlobResource) and full_blob is None:
                outcome, full_blob = self._load_git_search_blob(uri, resource, query, state, cursor_bound)
                if outcome != "ready":
                    return (base + pos) if outcome == "defer" else None
            if full_blob is not None:
                raw = full_blob[pos:pos + width]
            else:
                _prune_block_cache(block_cache, pos)
                raw = resource.read_cached(pos, pos + width, block_cache)
            counters[0] += width
            stop_at = self._scan_chunk_hits(
                uri, _ChunkContext(resource, raw, pos, block_cache, full_blob), query, (hits, skipped_files), cursor_bound,
            )
            if stop_at is not None:
                return base + stop_at
            pos += width - len(query.needle) + 1
        return None

    def _search_page(self, query: _GrepQuery):
        hits: list[dict] = []
        skipped_files: list[dict[str, Any]] = []
        page_deadline = time.monotonic() + _GIT_GREP_PAGE_BUDGET_SECONDS
        counters: list[Any] = [0, 0, 0, page_deadline]  # [scanned, cold_bytes_read, cold_reads, deadline]
        base = 0
        cursor_bound = max(query.total_bytes, 1000)

        def page(next_cursor):
            result: dict[str, Any] = {"hits": hits, "scanned_bytes": counters[0], "next_cursor": next_cursor}
            if skipped_files:
                result["skipped_files"] = skipped_files
            return result

        for uri in query.selected_uris:
            stop = self._search_file(uri, base, query, (hits, skipped_files, counters), cursor_bound)
            if stop is not None:
                return page(stop)
            base += self.repo_files[uri]["size"]
        return page(None)

    def verify_external_contents(self) -> None:
        for resource in self.external.values():
            resource.store.verify(resource.handle, grant_root=resource.root, block_table_dir=resource.tables,
                                  verify_all_blocks=True)

    def _claim_query(self) -> None:
        # Frozen scopes consume slots before execution, including across concurrent servers and restarts.
        for slot in self._query_slots:
            if slot >= _MAX_QUERIES:
                raise ValueError("Task MCP query count limit reached")
            if self._scope is None:
                return
            budget = self._scope.with_name(self.document["run_id"] + ".queries")
            name = str(slot)
            with fixed_directory(budget, "Task MCP query budget") as parent:
                path = budget / name if parent is None else name
                try:
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
                except FileExistsError:
                    continue
                os.close(fd)
                fsync_directory(budget, nofollow_ancestors=True)
                return

    def query(self, uri: str, adapter: str, query: str | dict, **options: Unpack[QueryOptions]) -> dict:
        if uri not in self.external:
            raise ValueError("Unknown external artifact")
        if adapter not in ("sqlite_ro", "structured_filter"):
            raise ValueError("Unsupported artifact adapter")
        requested_output = bounded_integer(options.get("max_output_bytes", _PAGE_BYTES), "max_output_bytes", 1, _PAGE_BYTES)
        timeout = options.get("timeout_seconds", 10)
        if type(timeout) not in (float, int) or not 0 < timeout <= MAX_SECONDS:
            raise ValueError("timeout_seconds must be positive and at most 30")
        self._claim_query()
        resource = self.external[uri]
        if not self._enforce_response_limit:
            response = query_artifact(resource.handle, grant_root=resource.root, block_table_dir=resource.tables,
                                      adapter=adapter, query=query, **options)
            response["receipt"]["uri"] = uri
            return response
        start = time.monotonic()
        deadline = start + timeout
        budget = min(requested_output, max(512, self.max_response_bytes - 1536))
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise ValueError("Artifact query timed out")
            bounded_options = cast(QueryOptions, {**options, "max_output_bytes": budget, "timeout_seconds": left})
            response = query_artifact(resource.handle, grant_root=resource.root, block_table_dir=resource.tables,
                                      adapter=adapter, query=query, **bounded_options)
            elapsed = time.monotonic() - start
            if elapsed > timeout:
                raise ValueError("Artifact query timed out")
            response["receipt"]["uri"] = uri
            response["receipt"]["wall_ms"] = int(elapsed * 1000)
            if _serialized_response_bytes(response) <= self.max_response_bytes:
                return response
            if budget <= 256:
                raise ValueError("External artifact query response exceeds response byte limit")
            budget = max(256, budget // 2)


def launch(scope: dict, audit: Path) -> dict:
    return {"command": sys.executable, "args": ["-I", "-m", "ergora.agents.mcp", scope["path"], scope["sha256"], str(audit)]}


_LIST_TOOL_DESCRIPTION = (
    "List this call's read-only resources. Entries with inlined_in_prompt=true are already in the prompt. "
    "Additional resources include Skill attachments, frozen operator evidence, and spilled upstream outputs. "
    "Paginate with next_offset."
)
_READ_TOOL_DESCRIPTION = (
    "Read a scoped resource by virtual URI or exact operator-evidence selector "
    "(e.g. operator-evidence/0001). Use inlined_in_prompt=false entries for Skill attachments, "
    "frozen operator evidence, and spilled upstream outputs. Prefer line-native reading with 1-based "
    "start_line/end_line (mutually exclusive with offset); text pages snap to complete lines and return "
    "start_line, end_line, total_lines, next_line, and eof (plus unread_ranges on required resources until []). "
    "Paginate with start_line=next_line, or offset=next_offset whenever eof=false and next_line is null "
    "(default max_bytes=65536)."
)


def _read_tool_description(max_response_bytes: int) -> str:
    if max_response_bytes >= _PAGE_BYTES:
        return _READ_TOOL_DESCRIPTION
    return (
        "Read a scoped resource by virtual URI or exact operator-evidence selector (e.g. operator-evidence/0001). "
        f"Responses are paged to stay within {max_response_bytes} serialized bytes and snap text to complete lines. "
        "Use 1-based start_line/end_line and paginate with start_line=next_line, "
        "or offset=next_offset whenever eof=false and next_line is null. "
        "Required resources report unread_ranges until empty []."
    )


@dataclass(kw_only=True)
class _GrepArguments:
    """Flat input schema advertised to MCP clients."""
    literal: str
    path: str = ""
    ignore_case: bool = False
    cursor: int = 0
    max_scan_bytes: int = _SCAN_BYTES
    max_hits: int = 100


@dataclass(kw_only=True)
class _QueryArguments:
    """Flat input schema advertised to MCP clients."""
    uri: str
    adapter: str
    query: str | dict
    params: dict | list | None = None
    target: str | None = None
    max_rows: int | None = None
    max_output_bytes: int = 65_536
    timeout_seconds: float = 10


def _build_server(view: ResourceView, observe=None):
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    middleware = [observe] if observe is not None else []
    server = MCPServer("ergora-task", version="1", middleware=middleware, log_level="ERROR")
    annotations = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)  # pyright: ignore[reportCallIssue]

    def client_errors(fn):
        @wraps(fn)
        def call(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
        return call

    def read_resource(
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        offset: int | None = None,
        max_bytes: int | None = None,
    ) -> dict:
        return view.read(path, offset=offset, max_bytes=max_bytes, start_line=start_line, end_line=end_line)

    server.add_tool(client_errors(view.list), name="list", description=_LIST_TOOL_DESCRIPTION, annotations=annotations)
    server.add_tool(client_errors(read_resource), name="read", description=_read_tool_description(view.max_response_bytes),
                    annotations=annotations)

    if "repo_view" in view.document:
        @wraps(_GrepArguments)
        def grep_resource(**arguments):
            return view.grep(**arguments)

        server.add_tool(client_errors(grep_resource), name="grep", annotations=annotations, structured_output=False,
                        description="Search a UTF-8 literal in pinned repository files. Optional path restricts search to "
                                    "a repo file or directory prefix (e.g. 'repo/src' or 'repo/src/app.py'); omit or pass '' "
                                    "for all repo/ files. Optional ASCII case folding. Resume the same search with "
                                    "next_cursor. Each hit returns uri, byte offset, 1-based line number, and a bounded "
                                    "single-line preview.")

    if view.external:
        # The SDK inspects the wrapped signature to publish and validate each named wire argument.
        @wraps(_QueryArguments)
        def query_resource(**arguments):
            if arguments.get("max_rows") is None:
                arguments.pop("max_rows", None)
            return view.query(**arguments)

        server.add_tool(client_errors(query_resource), name="query", annotations=annotations, structured_output=False,
                        description="Run bounded read-only SQL or a structured line filter on a declared external artifact.")

    return server


def _audit_call(view: ResourceView, name: str, success: bool, payload: dict, arguments: dict) -> dict:
    fields: dict = {"tool": name}
    result = json.loads(payload["content"][0]["text"]) if success else payload.get("content", [])
    if success and name == "read":
        uri = result["uri"]
    elif name == "grep":
        raw_path = arguments.get("path", "")
        uri = "repo" if raw_path == "" else raw_path
    else:
        uri = arguments.get("path", arguments.get("uri", ""))
    if not success:
        op_offset = None
    elif name == "read":
        op_offset = result["offset"]
    elif name == "grep":
        op_offset = arguments.get("cursor", 0)
    else:
        op_offset = arguments.get("offset", 0)
    operation = {"attempt": view.document["run_id"], "commit": view.document.get("repo_view", {}).get("commit"),
                 "tool": name, "success": success, "uri": uri if isinstance(uri, str) and len(uri) <= 1100 else None,
                 "offset": op_offset,
                 "arguments_sha256": canonical_sha256(arguments), "output_sha256": canonical_sha256(result)}
    fields.update(operation=operation, operation_sha256=canonical_sha256(operation))
    if not success or name not in ("read", "query"):
        return fields
    returned = result
    if name == "query":
        receipt = returned["receipt"]
        fields.update(receipt=receipt, receipt_sha256=canonical_sha256(receipt))
    else:
        content = (returned["content"].encode() if returned["encoding"] == "utf-8"
                   else base64.b64decode(returned["content"], validate=True))
        read = {key: returned[key] for key in ("uri", "sha256", "size", "offset")}
        read["bytes"] = len(content)
        if read["uri"] in view.external or read["uri"] in view.repo_files:
            kind = "repo_file" if read["uri"] in view.repo_files else "external_artifact"
            read.update(kind=kind, slice_sha256=hashlib.sha256(content).hexdigest())
            fields["receipt_sha256"] = canonical_sha256(read)
        fields["read"] = read
    return fields


class _AuditCapacityReached(ValueError):
    pass


class _AuditWriter:
    """One stdio process owns each audit. Reserve both terminal records before serving a reply."""

    def __init__(self, stream, digest: str):
        self.stream = stream
        self.identity = {"pid": os.getpid(), "scope_sha256": digest}
        self.closed = self.encode({"event": "closed"})
        self.capacity = self.encode({"event": "audit_capacity"})
        self.exhausted = False

    def encode(self, fields: dict) -> bytes:
        return (json.dumps({**self.identity, **fields}) + "\n").encode()

    def record(self, **fields) -> None:
        raw = self.encode(fields)
        if not self.exhausted and self.stream.tell() + len(raw) + len(self.capacity) + len(self.closed) <= MAX_AUDIT_BYTES:
            self.stream.write(raw)
            return
        if not self.exhausted:
            self.stream.write(self.capacity)
            self.exhausted = True
        raise _AuditCapacityReached("Task MCP audit capacity reached")


async def _stdin_lines():
    # The SDK's default reader waits in a blocking readline thread. A pipe reader
    # lets a full audit cancel an idle connection while the client still owns stdin.
    reader = asyncio.StreamReader(limit=sys.maxsize)
    with os.fdopen(os.dup(sys.stdin.fileno()), "rb", buffering=0) as pipe:
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), pipe)
        try:
            async for line in reader:
                yield line.decode("utf-8", errors="replace")
        finally:
            transport.close()


class _GracefulShutdown(BaseException):
    """Signal-triggered graceful shutdown before or after the stdio event loop."""


def _can_manage_sigterm() -> bool:
    return (
        os.name == "posix"
        and hasattr(signal, "SIGTERM")
        and threading.current_thread() is threading.main_thread()
    )


@contextmanager
def _sigterm_as_graceful_shutdown():
    if not _can_manage_sigterm():
        yield
        return

    def _handle(_signum, _frame):
        raise _GracefulShutdown()

    previous = signal.signal(signal.SIGTERM, _handle)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def _loop_sigterm_cancel(lifetime):
    installed = False
    if _can_manage_sigterm():
        loop = asyncio.get_running_loop()
        with suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(signal.SIGTERM, lifetime.cancel)
            installed = True
    try:
        yield
    finally:
        if installed:
            masked = False
            if hasattr(signal, "pthread_sigmask"):
                with suppress(OSError, ValueError):
                    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
                    masked = True
            try:
                with suppress(NotImplementedError, RuntimeError, ValueError):
                    asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
                # Keep SIGTERM ignored while unwinding into serve()'s closed-event flush.
                with suppress(ValueError):
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
            finally:
                if masked:
                    with suppress(OSError, ValueError):
                        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


async def _serve_stdio(view, writer):
    import anyio
    from mcp.server.stdio import stdio_server

    async def observe(ctx, call_next):
        if writer.exhausted:
            raise ValueError("Task MCP audit capacity reached")
        result = await call_next(ctx)
        if ctx.method in ("initialize", "tools/list", "tools/call"):
            payload = result.model_dump(mode="json", by_alias=True) if hasattr(result, "model_dump") else result
            fields = {"method": ctx.method, "protocol_version": ctx.protocol_version,
                      "success": not payload.get("isError", False)}
            if ctx.method == "tools/list":
                fields["tools"] = sorted(tool["name"] for tool in payload["tools"])
            if ctx.method == "tools/call":
                fields.update(_audit_call(view, ctx.params.get("name"), fields["success"], payload,
                                          ctx.params.get("arguments") or {}))
            try:
                writer.record(**fields)
            except _AuditCapacityReached:
                lifetime.cancel()
                raise
        return result

    server = _build_server(view, observe)._lowlevel_server
    with anyio.CancelScope() as lifetime, _loop_sigterm_cancel(lifetime):
        async with aclosing(_stdin_lines()) as lines, stdio_server(stdin=cast(Any, lines)) as (requests, responses):
            await server.run(requests, responses, server.create_initialization_options())


def serve(path: Path, digest: str, audit: Path) -> None:
    # -I ignores Python path/user-site injection before module execution. This
    # service has no credentials and never passes inference environment to MCP.
    environment = {key: value for key, value in os.environ.items() if key in (
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
        "LANG", "LC_ALL", "PYTHONUTF8", "PYTHONIOENCODING", GIT_STORE_SOCKET_ENV, GIT_STORE_AUTH_ENV)}
    os.environ.clear()
    os.environ.update(environment)

    check_available()
    with ResourceView.load(path, digest) as view:
        import fcntl

        import anyio

        from ergora.runtime import processes

        with audit.open("ab", buffering=0) as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if stream.tell():
                raise ValueError("Task MCP requires an unused audit file")
            writer = _AuditWriter(stream, digest)
            with _sigterm_as_graceful_shutdown():
                try:
                    with suppress(_GracefulShutdown):
                        writer.record(event="started", identity=processes.identity(os.getpid()), environment_keys=sorted(os.environ))
                        anyio.run(_serve_stdio, view, writer)
                finally:
                    if stream.tell():
                        if _can_manage_sigterm():
                            signal.signal(signal.SIGTERM, signal.SIG_IGN)
                        stream.write(writer.closed)


async def _cancel_probe_on_stop(scope, stop_requested, remaining) -> None:
    import anyio

    while True:
        if stop_requested() or (remaining is not None and remaining() <= 0):
            scope.cancel()
            return
        await anyio.sleep(.05)


def _probe_error_detail(error: BaseException) -> str:
    detail = f"{type(error).__name__}: {error}"
    if isinstance(error, BaseExceptionGroup):
        return "\n".join([detail, *(_probe_error_detail(child) for child in error.exceptions)])
    return detail


async def _probe_resources(session, names: list[str]) -> None:
    from mcp.types import TextContent

    result = await session.call_tool("list", {})
    if result.is_error:
        raise ValueError("Task MCP resource probe failed")
    if "grep" in names:
        listing = await session.call_tool("list", {"path": "repo", "max_entries": 1})
        first = listing.content[0]
        if not isinstance(first, TextContent) or listing.is_error:
            raise ValueError("Task MCP repository inventory probe failed")
        entries = json.loads(first.text)["files"]
        if entries and (await session.call_tool("read", {"path": entries[0]["uri"], "max_bytes": 1})).is_error:
            raise ValueError("Task MCP repository read probe failed")


async def probe(configuration: dict, stderr: Path, *, stop_requested=None, remaining=None) -> dict:
    stopped = stop_requested or (lambda: False)
    stage = "spawn"
    try:
        try:
            import anyio
            from mcp import ClientSession
            from mcp.client.stdio import StdioServerParameters, stdio_client
        except ImportError as error:
            raise ValueError("Task MCP requires a working mcp 2.3.0 installation; reinstall 'ergora[task-mcp]'") from error
        if stopped():
            raise ValueError('Parent stopped before task MCP preflight')
        expected_tools = launch_tools(configuration)
        limit = min(15, remaining()) if remaining is not None else 15
        with stderr.open("w", encoding="utf-8") as errors:
            with anyio.fail_after(limit):
                async with anyio.create_task_group() as group:
                    if stop_requested is not None:
                        group.start_soon(_cancel_probe_on_stop, group.cancel_scope, stopped, remaining)
                    async with (
                        stdio_client(StdioServerParameters(**configuration), errlog=errors) as (reader, writer),
                        ClientSession(reader, writer, read_timeout_seconds=5) as session,
                    ):
                        stage = "initialize"
                        await session.initialize()
                        stage = "tools/list"
                        tools = await session.list_tools()
                        names = sorted(tool.name for tool in tools.tools)
                        if names != expected_tools:
                            raise ValueError("Invalid Task MCP tool inventory")
                        stage = "tools/call"
                        await _probe_resources(session, names)
                        stage = "close"
                    group.cancel_scope.cancel()
                if remaining is not None and remaining() <= 0:
                    raise TimeoutError("Task MCP preflight deadline expired")
                if stopped():
                    raise ValueError('Parent stopped during task MCP preflight')
                audit = Path(configuration["args"][5])
                digest = configuration["args"][4]
                raw = read_audit(audit)
                receipt = native_receipt(raw, audit, digest, expected_tools=names)
                return {"initialized": True, "tools": names, "read_only_probe": "succeeded",
                        "receipt": receipt, "cleanup": verify_cleanup(raw, digest)}
    except (Exception, BaseExceptionGroup) as error:
        message = f"Task MCP preflight failed at {stage} ({stderr.name}): {_probe_error_detail(error)}"
        with stderr.open("a", encoding="utf-8") as errors:
            errors.write("\n" + message + "\n")
        if isinstance(error, BaseExceptionGroup) and not isinstance(error, Exception):
            raise BaseExceptionGroup(message, error.exceptions) from error
        raise ValueError(message) from error


def read_audit(audit: Path) -> bytes:
    """Read a native MCP audit file once without following symlinks or blocking on FIFOs."""
    import errno

    from ergora.storage.assets import read_regular_bytes

    try:
        return read_regular_bytes(Path(audit), max_bytes=MAX_AUDIT_BYTES, reject_symlink_ancestors=True)
    except (FileNotFoundError, NotADirectoryError) as error:
        raise ValueError("Required native task MCP connection receipt is missing or oversized") from error
    except OSError as error:
        if error.errno == errno.ENXIO:
            raise ValueError("Required native task MCP connection receipt is missing or oversized") from error
        raise


def verify_native(audit: Path, scope_sha256: str, *, expected_tools: list[str] | None = None) -> dict:
    scope = None
    if re.fullmatch(r"[a-f0-9]{32}\.mcp-native\.jsonl", audit.name):
        scope = read_scope(audit.with_name(audit.name.removesuffix(".mcp-native.jsonl") + ".scope.json"), scope_sha256)
        if expected_tools is not None and expected_tools != scope["tools"]:
            raise ValueError("Expected tools differ from the authenticated Task MCP scope")
        expected_tools = scope["tools"]
    raw = read_audit(audit)
    return native_receipt(raw, audit, scope_sha256, expected_tools=expected_tools, scope=scope)


def same_receipt(recorded: object, recomputed: dict, path: Path) -> bool:
    return (isinstance(recorded, dict) and isinstance(recorded.get("receipt"), str)
            and Path(recorded["receipt"]).name == path.name
            and Path(recorded["receipt"]).parent.name == path.parent.name
            and {k: v for k, v in recorded.items() if k != "receipt"}
            == {k: v for k, v in recomputed.items() if k != "receipt"})


def verify_preflight(path: Path, digest: str, scope: dict, recorded: dict) -> dict:
    raw = read_audit(path)
    cleanup = verify_cleanup(raw, digest)
    receipt = native_receipt(raw, path, digest, expected_tools=scope["tools"], scope=scope)
    if recorded.get("cleanup") == cleanup and same_receipt(recorded.get("receipt"), receipt, path):
        return cleanup
    if (scope["schema_version"] == 1 and scope["tools"] == TOOLS and not {"external_artifacts", "repo_view"} & scope.keys()
            and not {"cleanup", "receipt"} & recorded.keys()):
        # Original probes called list successfully before operation receipts were recorded.
        calls = [e for e in parse_audit_events(raw, "Task MCP preflight") if e.get("method") == "tools/call"]
        if calls and all(e.get("tool") == "list" and e.get("success") is True and "operation" not in e for e in calls):
            return cleanup
    raise ValueError("Task MCP preflight audit differs from the recorded receipt")


def native_receipt(raw: bytes, audit: Path, scope_sha256: str, *, expected_tools: list[str] | None = None,
                   scope: dict | None = None) -> dict:
    events = parse_audit_events(raw, "Native task MCP receipt")
    expected = TOOLS if expected_tools is None else expected_tools
    ready = next(
        (
            event
            for event in events
            if event.get("method") == "tools/list" and event.get("success") is True and event.get("tools") == expected
            and expected in SCOPE_SCHEMA["properties"]["tools"]["enum"]
        ),
        None,
    )
    if ready is None or any(event.get("scope_sha256") != scope_sha256 or (
        event.get("method") == "tools/list" and event.get("tools") != expected) or (
        event.get("method") == "tools/call" and event.get("success") is True and event.get("tool") not in expected)
        for event in events):
        raise ValueError("Required native task MCP tools/list did not succeed")
    if scope is not None:
        list(_scoped_reads(scope, events))
    # SDK v2 also accepts protocol-valid stateless requests without initialize.
    # Its successful tools/list response is readiness evidence for both eras.
    return {
        "ready": True,
        **({"audit_capacity_reached": True} if any(e.get("event") == "audit_capacity" for e in events) else {}),
        "handshake_observed": any(
            event.get("method") == "initialize" and event.get("success") is True for event in events
        ),
        "protocol_version": ready.get("protocol_version"),
        "tools": ready["tools"],
        "receipt": str(audit),
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
    }


def _validated_read_range(files: dict, event: dict) -> tuple[str, tuple[int, int]] | None:
    if event.get('method') != 'tools/call' or event.get('success') is not True or event.get('tool') != 'read':
        return None
    read = event.get('read')
    if read is None:  # Earlier audit versions prove readiness only.
        return None
    if not isinstance(read, dict):
        raise ValueError('Native resource read differs from its fixed scope')
    uri = read.get('uri')
    if not isinstance(uri, str) or uri not in files:
        raise ValueError('Native resource read differs from its fixed scope')
    expected = files[uri]
    size, offset, count = read.get('size'), read.get('offset'), read.get('bytes')
    if (read.get('sha256') != expected['sha256'] or type(size) is not int or size != expected['size']
            or type(offset) is not int or type(count) is not int
            or count > _PAGE_BYTES or not 0 <= offset <= offset + count <= expected['size']):
        raise ValueError('Native resource read differs from its fixed scope')
    return uri, (offset, offset + count)


def _external_delivery(event: dict, resources: dict) -> bool:
    receipt = event.get("receipt") or event.get("read") or {}
    if not isinstance(receipt, dict):
        return False
    uri = receipt.get("uri")
    is_external = receipt.get("kind") == "external_artifact" or event.get("tool") == "query"
    if not isinstance(uri, str) or uri not in resources:
        if is_external:
            raise ValueError("External artifact receipt differs from its fixed scope")
        return False
    handle = resources[uri]["handle"]
    if not is_external:
        raise ValueError("External artifact read lacks its verified slice receipt")
    if event["tool"] == "query":
        target, selected = select_query_target(handle, receipt["adapter"], receipt["target"])
        expected_index = selected["sha256"] if target == "derived_index" else None
        if receipt["artifact_sha256"] != handle["sha256"] or receipt["derived_index_sha256"] != expected_index:
            raise ValueError("External query receipt differs from its fixed scope")
    else:
        _validated_read_range({uri: {"size": handle["size_bytes"], "sha256": handle["sha256"]}}, event)
    return True


def _validate_git_object_repo_read(
    store: _GitObjectStore,
    objects: dict[str, tuple[str, int]],
    event: dict,
) -> None:
    if event.get("tool") != "read":
        raise ValueError("Native resource read differs from its fixed scope")
    read = event.get("read")
    op = event.get("operation")
    if not isinstance(read, dict) or not isinstance(op, dict):
        raise ValueError("Native resource read differs from its fixed scope")
    uri = read.get("uri")
    if not isinstance(uri, str) or not uri.startswith("repo/"):
        raise ValueError("Native resource read differs from its fixed scope")
    rel = uri.removeprefix("repo/")
    pinned = objects.get(rel)
    if pinned is None:
        raise ValueError("Native resource read differs from its fixed scope")
    oid, expected_size = pinned
    size, offset, count = read.get("size"), read.get("offset"), read.get("bytes")
    if (type(size) is not int or size != expected_size
            or type(offset) is not int or type(count) is not int
            or count > _PAGE_BYTES or not 0 <= offset <= offset + count <= expected_size
            or op.get("uri") != uri or op.get("offset") != offset
            or event.get("receipt_sha256") != canonical_sha256(read)):
        raise ValueError("Native resource read differs from its fixed scope")
    data, expected_sha256 = store.read_blob_digest(oid, expected_size)
    expected_slice = hashlib.sha256(data[offset:offset + count]).hexdigest()
    if read.get("sha256") != expected_sha256 or read.get("slice_sha256") != expected_slice:
        raise ValueError("Native resource read differs from its fixed scope")


class _GitAuditVerifier:
    def __init__(self, repo: dict):
        self.repo = repo
        self._store: _GitObjectStore | None = None
        self._objects: dict[str, tuple[str, int]] | None = None

    def validate(self, event: dict) -> None:
        if self._store is None or self._objects is None:
            self._store = _GitObjectStore(Path(self.repo["git_dir"]))
            self._objects = self._store.index_objects(
                self.repo["commit"], self.repo["paths"], self.repo.get("overlay", {}), self.repo["tree_sha"],
            )
        _validate_git_object_repo_read(self._store, self._objects, event)

    def close(self) -> None:
        if self._store is not None:
            self._store.close()


def _scoped_reads(scope: dict, events: list[dict]):
    """Validate scoped calls and yield inline resource ranges eligible for mandatory coverage."""
    repo = scope.get("repo_view", {})
    git_verifier = _GitAuditVerifier(repo) if repo.get("mode") == "git-objects" else None
    repo_files = {} if git_verifier is not None else {"repo/" + name: row for name, row in repo.get("files", {}).items()}
    try:
        for event in events:
            if event.get("method") != "tools/call":
                continue
            if repo or scope.get("external_artifacts") or "operation" in event:
                op = event.get("operation") or {}
                if (op.get("attempt") != scope.get("run_id") or op.get("commit") != repo.get("commit")
                        or (event.get("success") and event["tool"] not in scope["tools"])):
                    raise ValueError("Operation audit differs from its fixed scope")
            if event.get("success") is not True or _external_delivery(event, scope.get("external_artifacts", {})):
                continue
            if isinstance(event.get("read"), dict) and event["read"].get("kind") == "repo_file":
                if git_verifier is not None:
                    git_verifier.validate(event)
                else:
                    _validated_read_range(repo_files, event)
            elif (delivered := _validated_read_range(scope["files"], event)) is not None:
                op = event.get("operation")
                yield delivered[0], delivered[1], op.get("output_sha256") if isinstance(op, dict) else None
    finally:
        if git_verifier is not None:
            git_verifier.close()


def verify_reads(scope: dict, audit: bytes, *, delivered_output_digests: frozenset[str] | None = None) -> dict:
    """Require continuous byte delivery of resources absent from the inline prompt.

    The original invocation owns the scope/audit identities. When native delivery
    digests are supplied, only server read responses matched to intact native
    tool outputs earn coverage credit.
    Inline instructions, context and SKILL.md are already in the sealed prompt.
    """
    files = scope['files']
    required = {uri: details for uri, details in files.items() if not _is_inlined_in_prompt(uri, details)}
    ranges = {uri: [] for uri in required}
    scope_digest = None
    if "run_id" in scope:
        scope_digest = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    events = parse_audit_events(audit, 'Native resource read audit')
    if scope_digest is not None and any(event.get("scope_sha256") != scope_digest for event in events):
        raise ValueError("Read receipt belongs to a different task scope")
    for uri, span, output_digest in _scoped_reads(scope, events):
        if delivered_output_digests is not None and output_digest not in delivered_output_digests:
            continue
        if uri in ranges:
            ranges[uri].append(span)
    coverage = {}
    for uri, intervals in ranges.items():
        end = 0
        for start, finish in sorted(intervals):
            if start > end:
                break
            end = max(end, finish)
        if not intervals or end != required[uri]['size']:
            raise ValueError('Required scoped resource was not completely read: ' + uri)
        coverage[uri] = {'sha256': required[uri]['sha256'], 'size': required[uri]['size'], 'covered_bytes': end}
    basis = ('Complete sealed inline material and intact native read responses matched to server receipts'
             if delivered_output_digests is not None
             else 'Complete sealed inline material and continuous successful native read responses')
    return {'schema_version': 1, 'kind': 'complete-resource-coverage', 'attachments': coverage, 'basis': basis}


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("Usage: python -m ergora.agents.mcp SCOPE SHA256 AUDIT")
    serve(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
