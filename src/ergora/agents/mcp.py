"""Per-call MCP projection of fixed declared resources; no workspace or host-path tools."""

import ast
import asyncio
import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import signal
import sys
import tempfile
import threading
import time
from bisect import bisect_left
from collections.abc import Callable
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass
from difflib import get_close_matches
from functools import wraps
from itertools import count
from pathlib import Path
from typing import Any, TypedDict, Unpack, cast

import ergora.definitions.bundles as definition_bundles
from ergora.agents.artifact_query import QueryOptions, query_artifact
from ergora.agents.git_object_store import (
    _GIT_LRU_MAX_BLOBS as _GIT_LRU_MAX_BLOBS,
)
from ergora.agents.git_object_store import (
    _GIT_LRU_MAX_BYTES as _GIT_LRU_MAX_BYTES,
)
from ergora.agents.git_object_store import (
    _GIT_LRU_SINGLE_MAX as _GIT_LRU_SINGLE_MAX,
)
from ergora.agents.git_object_store import (
    _GIT_MAX_PATH_BYTES as _GIT_MAX_PATH_BYTES,
)
from ergora.agents.git_object_store import (
    _GIT_OID_RE as _GIT_OID_RE,
)
from ergora.agents.git_object_store import (
    _GIT_TREE_LIMIT as _GIT_TREE_LIMIT,
)
from ergora.agents.git_object_store import (
    _LINE_BREAK_RE as _LINE_BREAK_RE,
)
from ergora.agents.git_object_store import (
    _PAGE_BYTES as _PAGE_BYTES,
)
from ergora.agents.git_object_store import (
    _PROXY_CLOSE_TIMEOUT as _PROXY_CLOSE_TIMEOUT,
)
from ergora.agents.git_object_store import (
    _PROXY_FRAME_LIMIT as _PROXY_FRAME_LIMIT,
)
from ergora.agents.git_object_store import (
    _PROXY_REQUEST_TIMEOUT as _PROXY_REQUEST_TIMEOUT,
)
from ergora.agents.git_object_store import (
    _SCAN_BYTES as _SCAN_BYTES,
)
from ergora.agents.git_object_store import (
    GIT_STORE_AUTH_ENV as GIT_STORE_AUTH_ENV,
)
from ergora.agents.git_object_store import (
    GIT_STORE_SOCKET_ENV as GIT_STORE_SOCKET_ENV,
)
from ergora.agents.git_object_store import (
    GitObjectProxyServer as GitObjectProxyServer,
)
from ergora.agents.git_object_store import (
    _bind_unix_socket as _bind_unix_socket,
)
from ergora.agents.git_object_store import (
    _BlobLRUMixin as _BlobLRUMixin,
)
from ergora.agents.git_object_store import (
    _build_line_index as _build_line_index,
)
from ergora.agents.git_object_store import (
    _ColdBlobBudget as _ColdBlobBudget,
)
from ergora.agents.git_object_store import (
    _connect_unix_socket as _connect_unix_socket,
)
from ergora.agents.git_object_store import (
    _git_inventory_sha256 as _git_inventory_sha256,
)
from ergora.agents.git_object_store import (
    _GitBlobResource as _GitBlobResource,
)
from ergora.agents.git_object_store import (
    _GitObjectStore as _GitObjectStore,
)
from ergora.agents.git_object_store import (
    _GitPipeChannel as _GitPipeChannel,
)
from ergora.agents.git_object_store import (
    _LineIndex as _LineIndex,
)
from ergora.agents.git_object_store import (
    _LineIndexBuilder as _LineIndexBuilder,
)
from ergora.agents.git_object_store import (
    _ManagedGitWorker as _ManagedGitWorker,
)
from ergora.agents.git_object_store import (
    _OversizedGitBlobError as _OversizedGitBlobError,
)
from ergora.agents.git_object_store import (
    _proxy_hmac as _proxy_hmac,
)
from ergora.agents.git_object_store import (
    _reject_path_collisions as _reject_path_collisions,
)
from ergora.agents.git_object_store import (
    _RemoteGitObjectStore as _RemoteGitObjectStore,
)
from ergora.agents.git_object_store import (
    _run_git_bounded as _run_git_bounded,
)
from ergora.agents.git_object_store import (
    _sock_read_line as _sock_read_line,
)
from ergora.agents.git_object_store import line_break_count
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
    resolve_git_store_dirs,
    run_bounded_git_rev_parse,
    snapshot_assets,
    verify_git_store_isolation,
)
from ergora.evidence.mcp_cleanup import MAX_SCOPE_BYTES as MAX_SCOPE_BYTES
from ergora.evidence.mcp_cleanup import read_scope as read_scope
from ergora.evidence.mcp_cleanup import repo_manifest_path as repo_manifest_path
from ergora.evidence.mcp_cleanup import shared_scope_root as shared_scope_root
from ergora.evidence.mcp_cleanup import verify_cleanup as verify_cleanup
from ergora.identity import canonical_json_bytes, canonical_sha256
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

_MAX_RESOURCE_BYTES = 10_000_000
_MAX_EXTERNAL_LINE_INDEX_BYTES = 10 << 20
MAX_REPO_BYTES = 128 << 20
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_QUERIES = 256
_GREP_PREVIEW_BYTES = 160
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
        if not is_inlined_in_prompt(uri, item)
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


def scope_resources(assets: Path, leaf: dict, request: dict) -> dict:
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
    projected = scope_resources(assets, leaf, prepared["request"])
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
        objects = store.index_objects(commit, paths, overlay, tree_sha, max_blob_size=MAX_REPO_BYTES)
        if len(objects) > 4096 or sum(size for _, size in objects.values()) > MAX_REPO_BYTES:
            raise ValueError("Repository view exceeds its bounded inventory")
        _verify_selected_objects_exist(store, objects, paths)
        files: dict[str, dict[str, Any]] = {}
        for name, (blob, size) in objects.items():
            relative = definition_bundles.relative_path(name, "Repository view")
            content = store.read_blob_bytes_bounded(blob, size, max_bytes=MAX_REPO_BYTES)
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


def _validated_git_object_overlay_and_paths(repo: dict[str, Any]) -> tuple[list[str] | None, dict[str, str]]:
    paths = repo.get("paths")
    if paths is not None and not (isinstance(paths, list) and all(isinstance(item, str) for item in paths)):
        raise ValueError("Repository git-objects descriptor paths must be a list of strings")
    overlay = repo.get("overlay", {})
    if not (isinstance(overlay, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in overlay.items())):
        raise ValueError("Repository git-objects descriptor overlay must map string paths to OIDs")
    if repo.get("overlay_sha256") != (canonical_sha256(overlay) if overlay else None):
        raise ValueError("Repository overlay differs from its frozen selection")
    return paths, overlay


def _git_object_view_inventory_paths(repo: dict[str, Any]) -> list[str]:
    git_dir_raw = repo.get("git_dir")
    commit = repo.get("commit")
    tree_sha = repo.get("tree_sha")
    inventory_sha = repo.get("inventory_sha256")
    repo_raw = repo.get("repository")
    if not all(isinstance(val, str) for val in (git_dir_raw, commit, tree_sha, inventory_sha, repo_raw)):
        raise ValueError("Repository git-objects descriptor is malformed")
    common_raw = repo.get("common_dir")
    if common_raw is not None and not isinstance(common_raw, str):
        raise ValueError("Repository git-objects descriptor common_dir must be a string or null")
    paths, overlay = _validated_git_object_overlay_and_paths(repo)
    git_dir = Path(cast(str, git_dir_raw))
    common_dir = Path(common_raw) if isinstance(common_raw, str) else None
    repo_root = Path(cast(str, repo_raw))
    worktree = None if (not repo_root.exists() or repo_root.resolve() == git_dir.resolve()) else repo_root
    verify_git_store_isolation(git_dir, common_dir, worktree=worktree)
    store = _GitObjectStore(git_dir)
    try:
        objects = store.index_objects(cast(str, commit), paths, overlay, cast(str, tree_sha))
        if _git_inventory_sha256(objects) != inventory_sha:
            raise ValueError("Repository materialization inventory differs from its descriptor")
        return sorted(objects)
    finally:
        store.close()


def _sealed_files_inventory_paths(files: Any) -> list[str]:
    if isinstance(files, dict):
        if not all(isinstance(key, str) for key in files):
            raise ValueError("Repository view files map is malformed")
        return list(files)
    if isinstance(files, list):
        result: list[str] = []
        for item in files:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict) and isinstance(item.get("path"), str):
                result.append(item["path"])
            else:
                raise ValueError("Repository view files list is malformed")
        return result
    raise ValueError("Repository view files inventory is missing or malformed")


def repo_view_inventory_paths(repo: dict[str, Any]) -> list[str]:
    """Return verified repository-relative paths exposed by a sealed or git-objects repo view."""
    mode = repo.get("mode")
    if mode == "git-objects":
        return _git_object_view_inventory_paths(repo)
    if mode not in (None, "sealed-files"):
        raise ValueError(f"Unsupported repository view mode: {mode!r}")
    return _sealed_files_inventory_paths(repo.get("files"))


@dataclass(frozen=True, slots=True)
class _RepoViewOptions:
    paths: list[str] | None = None
    overlay: dict[str, str] | None = None
    parent_fd: int | None = None
    verify_blobs: bool = False


def _build_git_object_record_with_options(
    repository: Path,
    commit: str,
    destination: Path,
    options: _RepoViewOptions,
) -> dict[str, Any]:
    paths = options.paths
    overlay = options.overlay or {}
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
        if options.verify_blobs:
            store.verify_blobs_content(objects)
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


def _build_git_object_record(
    repository: Path,
    commit: str,
    destination: Path,
    paths: list[str] | None,
    overlay: dict[str, str],
) -> dict[str, Any]:
    return _build_git_object_record_with_options(
        repository, commit, destination, _RepoViewOptions(paths=paths, overlay=overlay),
    )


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


def _publish_repo_descriptor_at(
    repository: Path,
    destination: Path,
    parent_fd: int | None,
    build_record: Callable[[Path], dict[str, Any]],
) -> dict:
    if parent_fd is not None:
        owner = os.fstat(parent_fd)
        if owner.st_uid != os.geteuid() or owner.st_mode & 0o022:
            raise ValueError("Repository view publication requires a private host-owned parent")
        if sys.platform == "linux":
            base = Path(f"/proc/self/fd/{parent_fd}")
        else:
            if not os.path.samestat(owner, destination.parent.lstat()):
                raise ValueError("Repository view cache parent changed before snapshot")
            base = destination.parent
    else:
        base = destination.parent
    if base.resolve(strict=True).is_relative_to(repository):
        raise ValueError("Repository view storage must be outside the source repository")
    with tempfile.TemporaryDirectory(dir=base) as scratch:
        staging = Path(scratch)
        record = build_record(staging)
        descriptor = {**record, "materialization_sha256": canonical_sha256(record)}
        contracts.validate(
            descriptor,
            {**SCOPE_SCHEMA["properties"]["repo_view"], "$defs": SCOPE_SCHEMA["$defs"]},
            "Repository view",
        )
        check_scope_capacity({"repo_view": descriptor})
        write_atomic_bytes(
            staging / repo_manifest_path(descriptor).name,
            canonical_json_bytes(record),
            mode=0o400,
            exclusive=True,
        )
        for directory, _, _ in os.walk(staging, topdown=False):
            os.chmod(directory, 0o500)
        if parent_fd is None:
            rename_exclusive(staging, destination)
        else:
            rename_exclusive(Path(staging.name), Path(destination.name), dir_fd=parent_fd)
            os.fsync(parent_fd)
    return descriptor


def _publish_repo_descriptor(
    repository: Path,
    destination: Path,
    build_record: Callable[[Path], dict[str, Any]],
    *,
    parent_fd: int | None = None,
) -> dict:
    if parent_fd is not None:
        return _publish_repo_descriptor_at(repository, destination, parent_fd, build_record)
    with pinned_directory(destination.parent) as parent:
        return _publish_repo_descriptor_at(repository, destination, parent, build_record)


def _materialize_sealed_with_options(
    repository: Path,
    commit: str,
    destination: Path,
    options: _RepoViewOptions,
) -> dict:
    resolved_repo, abs_dest, clean_paths = _normalize_repo_view_args(repository, commit, destination, options.paths)
    clean_overlay = dict(options.overlay) if options.overlay else {}

    def _build_sealed(staging: Path) -> dict[str, Any]:
        files = _repo_files(resolved_repo, commit, clean_paths, clean_overlay, staging)
        record: dict[str, Any] = {
            "repository": str(resolved_repo), "root": str(abs_dest), "commit": commit, "paths": clean_paths, "files": files,
        }
        if clean_overlay:
            record.update(overlay=clean_overlay, overlay_sha256=canonical_sha256(clean_overlay))
        return record

    return _publish_repo_descriptor(resolved_repo, abs_dest, _build_sealed, parent_fd=options.parent_fd)


def _materialize_repo_view_with_options(
    repository: Path,
    commit: str,
    destination: Path,
    options: _RepoViewOptions,
) -> dict:
    resolved_repo, abs_dest, clean_paths = _normalize_repo_view_args(repository, commit, destination, options.paths)
    clean_overlay = dict(options.overlay) if options.overlay else {}
    build_opts = _RepoViewOptions(
        paths=clean_paths,
        overlay=clean_overlay,
        parent_fd=options.parent_fd,
        verify_blobs=options.verify_blobs,
    )
    try:
        return _publish_repo_descriptor(
            resolved_repo,
            abs_dest,
            lambda _staging: _build_git_object_record_with_options(resolved_repo, commit, abs_dest, build_opts),
            parent_fd=options.parent_fd,
        )
    except _OversizedGitBlobError:
        return _materialize_sealed_with_options(repository, commit, destination, build_opts)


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
    return _materialize_repo_view_with_options(
        repository, commit, destination, _RepoViewOptions(paths=paths, overlay=overlay),
    )


def materialize_verified_repo_view(
    repository: Path,
    commit: str,
    destination: Path,
    *,
    parent_fd: int | None = None,
) -> dict:
    """Publish a pinned zero-copy Git-object view after streaming cryptographic verification of every blob."""
    return _materialize_repo_view_with_options(
        repository, commit, destination, _RepoViewOptions(parent_fd=parent_fd, verify_blobs=True),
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
    return _materialize_sealed_with_options(
        repository, commit, destination, _RepoViewOptions(paths=paths, overlay=overlay),
    )


def scope_tools(external_artifacts: dict | None, repo_view: dict | None) -> list[str]:
    queries = any(not uri.startswith("packet/") for uri in external_artifacts or {})
    return sorted([*TOOLS, *(["query"] if queries else []), *(["grep", "outline"] if repo_view is not None else [])])


class ScopeMounts(TypedDict, total=False):
    external_artifacts: dict | None
    repo_view: dict | None
    max_response_bytes: int | None


class ReadOptions(TypedDict, total=False):
    start_line: int | None
    end_line: int | None
    symbol: str | None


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


def _first_unread_offset(size: int, spans: list[tuple[int, int]]) -> int | None:
    if size == 0:
        return None if spans else 0
    cursor = 0
    for start, finish in spans:
        if start > cursor:
            return cursor
        cursor = max(cursor, finish)
    return cursor if cursor < size else None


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
    global_required_hint: Callable[[list[tuple[int, int]]], tuple[int, dict[str, Any] | None]] | None = None


def _read_payload(ctx: _ReadContext, chunk: bytes, *, binary: bool = False, line_truncated: bool = False) -> dict:
    end = ctx.offset + len(chunk)
    eof = end == ctx.size
    payload: dict[str, Any] = {
        "uri": ctx.uri,
        "sha256": ctx.details["sha256"],
        "size": ctx.size,
        **{k: ctx.details[k] for k in ("commit", "overlay_sha256", "git_object", "packet_sha256") if k in ctx.details},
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
        unread = _unread_line_ranges(ctx.size, spans, ctx.line_index, ctx.read_block)
        payload["unread_ranges"] = unread
        if ctx.global_required_hint is not None and (eof or not unread):
            remaining, next_req = ctx.global_required_hint(spans)
            payload["required_remaining"] = remaining
            payload["next_required"] = next_req
    if binary:
        return payload
    payload["total_lines"] = ctx.line_index.total_lines if ctx.line_index is not None else (0 if ctx.size == 0 else None)
    if chunk:
        start_line = ctx.start_line_at_offset
        end_line = (start_line + line_break_count(chunk[:-1], chunk[-1:])) if start_line is not None else None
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


def _mount_grants(document: dict, leaf: dict, external_artifacts: dict | None, repo_view: dict | None) -> dict | None:
    packet_files = {uri: grant for uri, grant in (external_artifacts or {}).items() if uri.startswith("packet/")}
    if packet_files:
        if any(not workflows.scope_covers("workspace/" + uri.split("/", 2)[-1], leaf["permissions"]["read"])
               for uri in packet_files):
            raise ValueError("Packet sources exceed the workspace read grant")
        document["packet_files"] = packet_files
        external_artifacts = {k: v for k, v in (external_artifacts or {}).items() if k not in packet_files}
    if external_artifacts:
        document["external_artifacts"] = external_artifacts
    if repo_view is not None:
        if "workspace" not in leaf["permissions"]["read"]:
            raise ValueError("Repository view requires an explicit workspace read grant")
        document["repo_view"] = repo_view
    return external_artifacts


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
    external_artifacts = _mount_grants(document, leaf, external_artifacts, repo_view)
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
            "files": len(entries) + len(document.get("packet_files", {})) + len(external_artifacts or {}) + len((repo_view or {}).get("files", {})),
            "input_digest": prepared["digest"], "instance": leaf["path"]}


def is_inlined_in_prompt(uri: str, details: dict) -> bool:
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


_GIT_GREP_MAX_COLD_READS = 512
_GIT_GREP_PAGE_BUDGET_SECONDS = 5.0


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
        return prev_line + line_break_count(ctx.raw[prev_index:index], next_byte)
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
        breaks += line_break_count(prefix, ctx.raw[:1]) + line_break_count(ctx.raw[:index], next_byte)
    else:
        breaks += line_break_count(ctx.raw[block_start - ctx.pos:index], next_byte)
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


MAX_EXTERNAL_ARTIFACTS = 32


def remaining_external_slots(grants: dict) -> int:
    """Count sealed workspace members separately from ordinary artifact grants."""
    grants = {uri: entry for uri, entry in grants.items() if not uri.startswith("packet/")}
    ordinary = 0
    for uri, descriptor in grants.items():
        match = re.fullmatch(r"workspace/evidence-([A-Za-z0-9_-]{1,64})/.+", uri)
        if match is None:
            ordinary += 1
            continue
        handle = descriptor["handle"]
        owner = grants.get(f"workspace/ws-{match[1]}.md")
        if (not owner or owner["grant_root"] != descriptor["grant_root"]
                or handle.get("locator") != uri.removeprefix("workspace/")
                or handle.get("sealed_readonly") is not True
                or handle.get("provenance") != {"run_id": match[1]}):
            raise ValueError("Evidence directory member lacks its sealed workspace grant")
    limit = SCOPE_SCHEMA["properties"]["external_artifacts"]["maxProperties"]
    return min(MAX_EXTERNAL_ARTIFACTS - ordinary, limit - len(grants))


def _external_resources(document: dict) -> dict[str, _ExternalArtifact]:
    resources = {}
    grants = document.get("external_artifacts", {})
    if remaining_external_slots(grants) < 0:
        raise ValueError("Combined external artifacts exceed handle limit")
    for uri, descriptor in grants.items():
        definition_bundles.relative_path(uri, "External artifact")
        if uri in document["files"]:
            raise ValueError("External artifact URI already exists in the task scope")
        resources[uri] = _ExternalArtifact(descriptor)
    return resources


MAX_CONTEXT_ARTIFACT_BYTES = 8 * 1024 * 1024
_MAX_OUTLINE_BYTES = 256 * 1024
_MAX_SYMBOLS = 512
_MAX_SYMBOL_LENGTH = 256
_LEXICAL_DECLARATION = re.compile(
    r"^[ \t]*(?:export[ \t]+)?(?:async[ \t]+)?(def|class|function|fn|struct|interface|func)[ \t]+([^\W\d]\w*)"
)


def _directory_path(path: str) -> str:
    if isinstance(path, str) and path.endswith("/") and path != "/" and not path.endswith("//"):
        return path[:-1]
    return path


def _python_declarations(tree: ast.Module):
    pending: list[tuple[ast.AST, str]] = [(tree, "")]
    while pending:
        node, prefix = pending.pop()
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            name = prefix + node.name
            if len(name) > _MAX_SYMBOL_LENGTH:
                raise ValueError("Qualified symbol name exceeds outline limit")
            start = min((item.lineno for item in node.decorator_list), default=node.lineno)
            yield {"name": name, "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                   "start_line": start, "end_line": node.end_lineno}
            prefix = name + "."
        pending.extend((child, prefix) for child in ast.iter_child_nodes(node))


def _lexical_declarations(text: str):
    # Match the source reader's CR/LF semantics. A lexical match proves only one line.
    for number, line in enumerate(io.StringIO(text, newline=None), 1):
        if match := _LEXICAL_DECLARATION.match(line):
            if len(match[2]) > _MAX_SYMBOL_LENGTH:
                raise ValueError("Symbol name exceeds outline limit")
            yield {"name": match[2], "kind": match[1], "start_line": number, "end_line": number}


def _declarations(raw: bytes, python: bool) -> tuple[str, list[dict]]:
    if b"\0" in raw:
        raise ValueError("Outline requires a text file")
    text = raw.decode("utf-8-sig")
    tree = None
    if python:
        with suppress(SyntaxError, ValueError, RecursionError):
            tree = ast.parse(text)
    nodes = _python_declarations(tree) if tree is not None else _lexical_declarations(text)
    symbols = []
    for row in nodes:
        if len(symbols) >= _MAX_SYMBOLS:
            raise ValueError("Symbol count exceeds outline limit. Use grep and line ranges.")
        symbols.append(row)
    symbols.sort(key=lambda row: row["start_line"])
    return ("python" if tree is not None else "lexical"), symbols


def context_preview(source: str, raw: bytes) -> str:
    """Bound navigation hints independently of the sealed UTF-8 source."""
    if b"\0" in raw:
        raise ValueError(f"Context file must be UTF-8 without NUL bytes: {source}")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError(f"Context file must be UTF-8: {source}") from error
    if source.endswith((".py", ".pyi")):
        try:
            parser, rows = _declarations(raw, len(raw) <= _MAX_OUTLINE_BYTES)
        except ValueError:
            return "Too many declarations for a symbol index."
        note = " (declaration lines only)" if parser == "lexical" else ""
        entries = [f"L{row['start_line']} {row['name']}" for row in rows[:16]]
        return f"read(symbol=...){note} " + " · ".join(entries)[:768]
    headings = []
    for number, line in enumerate(io.StringIO(text, newline=None), 1):
        if re.match(r"^#{1,6}\s+", line):
            headings.append(f"L{number} {line.strip()[:96]}")
            if len(headings) == 12:
                break
    return " · ".join(headings)[:768]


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
            uri for uri, details in document["files"].items() if not is_inlined_in_prompt(uri, details)
        )
        self._read_spans: dict[str, list[tuple[int, int]]] = {}
        self._symbol_indexes: dict[tuple[str, bool], tuple[str, list[dict]]] = {}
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
            self._mount_packet(document.get("packet_files", {}))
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

    def _mount_packet(self, files: dict) -> None:
        self.packet_files = files
        identities = {}
        paths = set()
        commits = {}
        origins = set()
        for uri, entry in files.items():
            definition_bundles.relative_path(uri, "Packet source")
            _, side, path = uri.split("/", 2)
            paths.add(path)
            origins.add((entry["root"], entry["packet_sha256"]))
            if uri in self.contents or uri in self.external or not Path(entry["root"]).is_absolute():
                raise ValueError("Invalid or overlapping packet source grant")
            identity = entry["sha256"], entry["size"]
            if (identities.setdefault(entry["git_object"], identity) != identity
                    or commits.setdefault(side, entry["commit"]) != entry["commit"] or len(origins) > 1):
                raise ValueError("Inconsistent packet source identity")
        if len(paths) > 500 or sum(size for _, size in identities.values()) > _MAX_RESOURCE_BYTES:
            raise ValueError("Oversized review packet grant")

    def _content(self, path: str):
        if path in self.external:
            return self.external[path]
        if path not in self.contents and (entry := self.packet_files.get(path)):
            self.contents[path] = _SnapshotResource(Path(entry["root"]), entry["git_object"], entry["size"],
                                                    entry["sha256"], sealed=True)
        return self.contents[path]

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
            **{k: entry[k] for k in ("commit", "overlay_sha256", "git_object", "packet_sha256") if k in entry},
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
        all_names = self.contents.keys() | self.external.keys() | self.packet_files.keys()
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
        if sum(item["size"] for item in repo["files"].values()) > MAX_REPO_BYTES:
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
        if entry := self.packet_files.get(name):
            return {"uri": name, "kind": "packet_file", "inlined_in_prompt": False,
                    **{k: v for k, v in entry.items() if k != "root"}}
        if name in self.repo_files:
            return {"uri": name, **self.repo_files[name], "kind": "repo_file", "inlined_in_prompt": False,
                    **{k: v for k, v in self.document["repo_view"].items() if k in ("commit", "overlay_sha256")}}
        if name in self.external:
            return {"uri": name, **self.external[name].metadata()}
        raw = self.document["files"][name]
        details = {key: raw[key] for key in ("sha256", "size", "sources")}
        entry = {"uri": name, **details, "inlined_in_prompt": is_inlined_in_prompt(name, raw)}
        if selector := self._uri_to_selector.get(name):
            entry["selector"] = selector
        return entry

    def _symbols(self, path: str) -> tuple[str, list[dict]]:
        if not isinstance(path, str) or path not in self.repo_files:
            raise ValueError("Structural navigation requires an authorized frozen repo/ file")
        resource = self._repo_resource(path)
        if resource.size > _MAX_OUTLINE_BYTES:
            raise ValueError("File exceeds outline limit. Use grep and line ranges.")
        python = path.endswith((".py", ".pyi"))
        identity = self.repo_files[path]
        return self._cached_declarations(resource, resource.size, identity.get("git_object") or identity["sha256"], python)

    def _cached_declarations(self, resource, size: int, digest: str, python: bool) -> tuple[str, list[dict]]:
        key = (digest, python)
        if key not in self._symbol_indexes:
            index = _declarations(resource.read(0, size), python)
            if len(self._symbol_indexes) >= 32:
                del self._symbol_indexes[next(iter(self._symbol_indexes))]
            self._symbol_indexes[key] = index
        return self._symbol_indexes[key]

    def outline(self, path: str, offset: int = 0) -> dict:
        """Page qualified declarations without delivering any source bytes."""
        parser, rows = self._symbols(path)
        contracts.validate(offset, {"type": "integer", "minimum": 0, "maximum": len(rows)}, "Outline offset")

        def page(count: int) -> dict:
            end = offset + count
            return {"uri": path, "parser": parser, "symbols": [row.copy() for row in rows[offset:end]],
                    "next_offset": end if end < len(rows) else None}

        count = _max_fitting(len(rows) - offset, lambda n: _serialized_response_bytes(page(n)) <= self.max_response_bytes)
        result = page(count)
        if (not count and offset < len(rows)) or _serialized_response_bytes(result) > self.max_response_bytes:
            raise ValueError("Outline metadata exceeds response limit")
        return result

    def _symbol_range(self, path: str, symbol: str) -> tuple[int, int]:
        if not isinstance(symbol, str) or not 0 < len(symbol) <= _MAX_SYMBOL_LENGTH or not all(
            part.isidentifier() for part in symbol.split(".")
        ):
            raise ValueError("Expected a qualified symbol name")
        if path in self.packet_files:
            entry = self.packet_files[path]
            if entry["size"] > _MAX_OUTLINE_BYTES:
                raise ValueError("Packet file exceeds outline limit. Use line ranges.")
            _, rows = self._cached_declarations(self._content(path), entry["size"], entry["sha256"], path.endswith((".py", ".pyi")))
        elif path in self.external and path.startswith("context/"):
            resource = self.external[path]
            source = resource.handle["provenance"].get("source")
            size = resource.handle["size_bytes"]
            if not isinstance(source, str) or not source.endswith((".py", ".pyi")) or size > MAX_CONTEXT_ARTIFACT_BYTES:
                raise ValueError("Context symbol reads require a sealed Python file")
            _, rows = self._cached_declarations(resource, size, resource.handle["sha256"], size <= _MAX_OUTLINE_BYTES)
        else:
            _, rows = self._symbols(path)
        matches = [row for row in rows if row["name"] == symbol or row["name"].rsplit(".", 1)[-1] == symbol]
        if not matches:
            if path in self.external:
                raise ValueError("Unknown context symbol. Use the context preview or read(start_line=...).")
            raise ValueError("Unknown symbol. Call outline(path) to inspect declarations.")
        if len(matches) != 1:
            raise ValueError("Ambiguous symbol. Use a unique qualified name or explicit line range.")
        return matches[0]["start_line"], matches[0]["end_line"]

    def list(self, path: str = "", offset: int = 0, max_entries: int = 100, compact: bool = True) -> dict:
        path = _directory_path(path)
        if path:
            definition_bundles.relative_path(path, "Task MCP")
        contracts.validate(offset, {"type": "integer", "minimum": 0}, "List offset")
        contracts.validate(max_entries, {"type": "integer", "minimum": 1, "maximum": 100}, "List page size")
        names = [name for name in sorted(self.contents.keys() | self.external.keys() | self.packet_files.keys()) if not path or name.startswith(path + "/")]
        if path and not names and not (path == "repo" and "repo_view" in self.document):
            if path in self.contents or path in self.external or path in self.packet_files:
                raise ValueError(f"File supplied to list. Call read(path={path!r}) instead.")
            raise ValueError("Unknown task resource directory")
        if offset > len(names):
            raise ValueError("List offset exceeds the selected directory")
        def page(entries: list[dict], next_offset: int | None) -> dict:
            if compact and len(entries) > 1 and all(row["uri"] in self.repo_files for row in entries):
                rows = [{k: v for k, v in row.items() if k not in ("kind", "commit")} for row in entries]
                return {"files": rows, "next_offset": next_offset, "kind": "repo_file", "commit": entries[0]["commit"]}
            return {"files": entries, "next_offset": next_offset}

        selected: list[dict] = []
        for name in names[offset:offset + max_entries]:
            entry = self._list_entry(name)
            candidate_next = offset + len(selected) + 1 if offset + len(selected) + 1 < len(names) else None
            if _serialized_response_bytes(page([*selected, entry], candidate_next)) > self.max_response_bytes:
                if not selected:
                    raise ValueError("Task resource metadata exceeds the list page limit")
                break
            selected.append(entry)
        return page(selected, offset + len(selected) if offset + len(selected) < len(names) else None)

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
        if canonical not in self.contents and canonical not in self.external and canonical not in self.packet_files:
            hint = ""
            if len(path) <= 512:
                definition_bundles.relative_path(path, "Task MCP")
                candidates = sorted(self.contents.keys() | self.external.keys() | self.packet_files.keys() | self._evidence_selectors.keys())
                matches = get_close_matches(path, candidates, n=1)
                if matches:
                    matched = self._evidence_selectors.get(matches[0], matches[0])
                    selector = self._uri_to_selector.get(matched)
                    hint = f" Closest available URI: {matched}" + (f" (selector: {selector})" if selector else "")
            display = path[:256] + ("..." if len(path) > 256 else "")
            raise ValueError(f"Unknown task resource: {display!r}. Call list() to inspect valid URIs.{hint}")
        definition_bundles.relative_path(canonical, "Task MCP")
        return canonical

    def _global_required_hint(
        self, current_uri: str, candidate_spans: "list[tuple[int, int]]",
    ) -> tuple[int, dict[str, Any] | None]:
        missing: list[tuple[str, int]] = []
        for uri in sorted(self._required_uris):
            spans = candidate_spans if uri == current_uri else self._read_spans.get(uri, [])
            req_size = int(self.document["files"][uri]["size"])
            first_gap = _first_unread_offset(req_size, spans)
            if first_gap is not None:
                missing.append((uri, first_gap))
        if not missing:
            return 0, None
        next_uri, next_off = missing[0]
        return len(missing), {
            "selector": self._uri_to_selector.get(next_uri, next_uri),
            "offset": next_off,
        }

    def read(self, path: str, offset: int | None = None, max_bytes: int | None = None, **options: Unpack[ReadOptions]) -> dict:
        if unknown := options.keys() - ReadOptions.__annotations__.keys():
            raise TypeError(f"Unknown read options: {sorted(unknown)}")
        start_line, end_line = options.get("start_line"), options.get("end_line")
        if (symbol := options.get("symbol")) is not None:
            if offset is not None or start_line is not None or end_line is not None:
                raise ValueError("Cannot combine symbol with offset, start_line or end_line")
            start_line, end_line = self._symbol_range(path, symbol)
        return self._read_range(path, offset, max_bytes, start_line, end_line)

    def _read_range(self, path: str, offset: int | None, max_bytes: int | None,
                    start_line: int | None, end_line: int | None) -> dict:
        canonical = self._resolve_read_uri(path)
        line_mode = start_line is not None or end_line is not None
        if line_mode and offset is not None:
            raise ValueError("Cannot combine start_line/end_line with offset")
        if max_bytes is not None:
            contracts.validate(max_bytes, {"type": "integer", "minimum": 1, "maximum": _PAGE_BYTES}, "Read page size")
        effective_max_bytes = _PAGE_BYTES if max_bytes is None else max_bytes
        content = self._content(canonical)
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
        global_hint = (
            (lambda cand_spans: self._global_required_hint(canonical, cand_spans))
            if prior_spans is not None
            else None
        )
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
            global_required_hint=global_hint,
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
        selected_uris = _select_grep_uris(self.repo_files, _directory_path(path))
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
    "Paginate with next_offset. Repo pages may share top-level kind and commit. Pass compact=false for per-file fields."
)
_READ_TOOL_DESCRIPTION = (
    "Read a scoped resource by virtual URI or exact operator-evidence selector "
    "(e.g. operator-evidence/0001). Use inlined_in_prompt=false entries for Skill attachments, "
    "frozen operator evidence, and spilled upstream outputs. Prefer line-native reading with 1-based "
    "start_line/end_line (mutually exclusive with offset); text pages snap to complete lines and return "
    "start_line, end_line, total_lines, next_line, and eof (plus unread_ranges on required resources until []). "
    "eof=true closes only the current resource; follow next_required while required_remaining > 0. "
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
        "Required resources report unread_ranges until empty []; eof=true closes only the current resource, "
        "so follow next_required while required_remaining > 0."
    )


@dataclass(kw_only=True)
class _ReadArguments:
    path: str
    start_line: int | None = None
    end_line: int | None = None
    offset: int | None = None
    max_bytes: int | None = None


@dataclass(kw_only=True)
class _SymbolReadArguments(_ReadArguments):
    symbol: str | None = None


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


def _client_errors(fn):
    from mcp.server.mcpserver.exceptions import ToolError

    @wraps(fn)
    def call(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
    return call


def _build_server(view: ResourceView, observe=None):
    from mcp.server import MCPServer
    from mcp.types import ToolAnnotations

    middleware = [observe] if observe is not None else []
    server = MCPServer("ergora-task", version="1", middleware=middleware, log_level="ERROR")
    annotations = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)  # pyright: ignore[reportCallIssue]

    has_repo = "repo_view" in view.document
    if view.document["tools"] != scope_tools(view.external, view.document.get("repo_view")):
        raise ValueError("Task MCP tool inventory differs from the current grant")

    has_context = any(uri.startswith("context/") for uri in view.external)

    @wraps(_SymbolReadArguments if has_repo or has_context or view.packet_files else _ReadArguments)
    def read_resource(**arguments):
        return view.read(**arguments)

    description = _read_tool_description(view.max_response_bytes)
    if has_context or view.packet_files:
        description += " Use symbol for granted Python files under context/ or packet/."
    if has_repo:
        description += " For repo/ files use symbol from outline instead of offset or line selectors."
    server.add_tool(_client_errors(view.list), name="list", description=_LIST_TOOL_DESCRIPTION, annotations=annotations)
    server.add_tool(_client_errors(read_resource), name="read", description=description, annotations=annotations, structured_output=False)
    if has_repo:
        server.add_tool(_client_errors(view.outline), name="outline", annotations=annotations,
                        description="Page frozen repo/ declarations with qualified names and line spans. "
                                    "Lexical results cover one line. Continue with offset=next_offset. No delivery credit.")

        @wraps(_GrepArguments)
        def grep_resource(**arguments):
            return view.grep(**arguments)

        server.add_tool(_client_errors(grep_resource), name="grep", annotations=annotations, structured_output=False,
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

        server.add_tool(_client_errors(query_resource), name="query", annotations=annotations, structured_output=False,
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
        if kind := view._list_entry(read["uri"]).get("kind"):
            if kind not in ("packet_file", "external_artifact", "repo_file"):
                raise ValueError("Unknown mounted read kind")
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


def _verify_tool_inventory(tools, expected: list[str]) -> list[str]:
    names = sorted(tool.name for tool in tools)
    if names != expected:
        raise ValueError("Invalid Task MCP tool inventory")
    if "outline" in names:
        schemas = {tool.name: tool.input_schema["properties"] for tool in tools}
        if "symbol" not in schemas["read"] or "path" not in schemas["outline"]:
            raise ValueError("Task MCP structural read schema is incomplete")
    return names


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
        limit = min(30, remaining()) if remaining is not None else 30
        read_timeout = max(1.0, min(20.0, float(limit)))
        with stderr.open("w", encoding="utf-8") as errors:
            with anyio.fail_after(limit):
                async with anyio.create_task_group() as group:
                    if stop_requested is not None:
                        group.start_soon(_cancel_probe_on_stop, group.cancel_scope, stopped, remaining)
                    names: list[str] = []
                    async with (
                        stdio_client(StdioServerParameters(**configuration), errlog=errors) as (reader, writer),
                        ClientSession(reader, writer, read_timeout_seconds=read_timeout) as session,
                    ):
                        stage = "initialize"
                        await session.initialize()
                        stage = "tools/list"
                        tools = await session.list_tools()
                        names = _verify_tool_inventory(tools.tools, expected_tools)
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


def validated_read_range(files: dict, event: dict) -> tuple[str, tuple[int, int]] | None:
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
        validated_read_range({uri: {"size": handle["size_bytes"], "sha256": handle["sha256"]}}, event)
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
        if self._objects is None:
            paths, overlay = _validated_git_object_overlay_and_paths(self.repo)
            if self._store is None:
                self._store = _GitObjectStore(Path(self.repo["git_dir"]))
            objects = self._store.index_objects(
                self.repo["commit"], paths, overlay, self.repo["tree_sha"],
            )
            if _git_inventory_sha256(objects) != self.repo.get("inventory_sha256"):
                raise ValueError("Repository materialization inventory differs from its descriptor")
            self._objects = objects
        if self._store is None:
            raise RuntimeError("Git audit store is not initialized")
        if event["tool"] == "outline":
            if event["operation"]["uri"].removeprefix("repo/") not in self._objects:
                raise ValueError("Outline differs from its fixed scope")
            return
        _validate_git_object_repo_read(self._store, self._objects, event)

    def close(self) -> None:
        if self._store is not None:
            self._store.close()


def _verified_repo_operation(event: dict, verifier: _GitAuditVerifier | None, repo_files: dict,
                             snapshots: dict[str, _SnapshotResource], repo: dict) -> bool:
    outline = event.get("tool") == "outline"
    read = event.get("read")
    if not outline and not (isinstance(read, dict) and read.get("kind") == "repo_file"):
        return False
    if verifier is not None:
        verifier.validate(event)
    elif outline:
        if event["operation"]["uri"] not in repo_files:
            raise ValueError("Outline differs from its fixed scope")
    else:
        _verify_snapshot_read(event, repo_files, snapshots, repo)
    return True


def _verified_packet_read(event: dict, files: dict, snapshots: dict) -> bool:
    read = event.get("read")
    if not isinstance(read, dict) or read.get("kind") != "packet_file":
        return False
    _verify_snapshot_read(event, files, snapshots)
    return True


def _verify_snapshot_read(event: dict, files: dict, snapshots: dict, repo: dict | None = None) -> None:
    label = "Repository" if repo else "Packet"
    delivered = validated_read_range(files, event)
    if delivered is None:
        raise ValueError(f"Missing {label.lower()} read receipt")
    uri, (start, end) = delivered
    entry = files[uri]
    if uri not in snapshots:
        root, name = (repo["root"], uri.removeprefix("repo/")) if repo else (entry["root"], entry["git_object"])
        snapshots[uri] = _SnapshotResource(Path(root), name, entry["size"], entry["sha256"], sealed=True)
    op = event.get("operation", {})
    if (op.get("offset") != start or op.get("uri") != uri
            or hashlib.sha256(snapshots[uri].read(start, end)).hexdigest() != event["read"].get("slice_sha256")):
        raise ValueError(f"{label} slice differs from its fixed scope")


def _scoped_reads(scope: dict, events: list[dict]):
    """Validate scoped calls and yield inline resource ranges eligible for mandatory coverage."""
    repo = scope.get("repo_view", {})
    snapshots: dict[str, _SnapshotResource] = {}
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
            if (_verified_packet_read(event, scope.get("packet_files", {}), snapshots)
                    or _verified_repo_operation(event, git_verifier, repo_files, snapshots, repo)):
                if event["tool"] == "read":
                    # Repository reads need delivery proof but never count as attachment spans.
                    yield event["read"]["uri"], None, event["operation"]["output_sha256"]
                continue
            if (delivered := validated_read_range(scope["files"], event)) is not None:
                op = event.get("operation")
                yield delivered[0], delivered[1], op.get("output_sha256") if isinstance(op, dict) else None
    finally:
        if git_verifier is not None:
            git_verifier.close()


INCOMPLETE_EVIDENCE_DELIVERY = "incomplete_evidence_delivery"


class IncompleteResourceCoverageError(ValueError):
    """Confirmed incomplete delivery of one or more mandatory scoped resources on an intact audit."""

    def __init__(self, message: str, *, missing: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.missing = list(missing)

    def diagnostic(self) -> dict[str, Any]:
        return {"missing_resources": list(self.missing)}


def _continuous_coverage_end(intervals: list[tuple[int, int]]) -> int:
    end = 0
    for start, finish in sorted(intervals):
        if start > end:
            break
        end = max(end, finish)
    return end


def require_external_read(record: dict | None, artifact: dict, subject: str) -> None:
    """Reject proven gaps separately from inconsistent artifact identities."""
    size, uri = artifact["size"], artifact["uri"]
    if (type(size) is not int or size <= 0 or (record is not None and
            (record.get("size") != size or record.get("sha256") != artifact["sha256"]))):
        raise ValueError(f"Workspace read receipt differs from sealed artifact {uri}")
    end = _continuous_coverage_end(record["intervals"] if record else [])
    if end > size:
        raise ValueError(f"Workspace read receipt exceeds sealed artifact {uri}")
    if end < size:
        raise IncompleteResourceCoverageError(
            f"{subject} without a verified task-mcp read receipt for workspace artifact {uri}",
            missing=[dict(uri=uri, size=size, covered_bytes=end, missing_bytes=size - end)],
        )


def verify_reads(scope: dict, audit: bytes, *, delivered_output_digests: frozenset[str] | None = None) -> dict:
    """Require continuous byte delivery of resources absent from the inline prompt.

    The original invocation owns the scope/audit identities. When native delivery
    digests are supplied, only server read responses matched to intact native
    tool outputs earn coverage credit.
    Inline instructions, context and SKILL.md are already in the sealed prompt.
    """
    files = scope['files']
    required = {uri: details for uri, details in files.items() if not is_inlined_in_prompt(uri, details)}
    ranges: dict[str, list[tuple[int, int]]] = {uri: [] for uri in required}
    scope_digest = None
    if "run_id" in scope:
        scope_digest = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    events = parse_audit_events(audit, 'Native resource read audit')
    if scope_digest is not None and any(event.get("scope_sha256") != scope_digest for event in events):
        raise ValueError("Read receipt belongs to a different task scope")
    missing_repo = False
    for uri, span, output_digest in _scoped_reads(scope, events):
        if delivered_output_digests is not None and output_digest not in delivered_output_digests:
            missing_repo |= span is None
            continue
        if span is not None and uri in ranges:
            ranges[uri].append(span)
    if missing_repo:
        raise ValueError("Repository read lacks intact native delivery")
    coverage = {}
    missing: list[dict[str, Any]] = []
    for uri in sorted(ranges):
        intervals = ranges[uri]
        end = _continuous_coverage_end(intervals)
        req_size = int(required[uri]['size'])
        if not intervals or end != req_size:
            missing.append(dict(uri=uri, size=req_size, covered_bytes=end, missing_bytes=max(0, req_size - end)))
        else:
            coverage[uri] = {'sha256': required[uri]['sha256'], 'size': req_size, 'covered_bytes': end}
    if missing:
        raise IncompleteResourceCoverageError(
            'Required scoped resource was not completely read: ' + missing[0]['uri'],
            missing=missing,
        )
    basis = ('Complete sealed inline material and intact native read responses matched to server receipts'
             if delivered_output_digests is not None
             else 'Complete sealed inline material and continuous successful native read responses')
    return {'schema_version': 1, 'kind': 'complete-resource-coverage', 'attachments': coverage, 'basis': basis}


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("Usage: python -m ergora.agents.mcp SCOPE SHA256 AUDIT")
    serve(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
