"""Verify and publish sealed repository inventories and Git object descriptors."""

import hashlib
import os
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypedDict, Unpack, cast

import ergora.definitions.bundles as definition_bundles
from ergora.agents.repository import git_blobs, git_object_store
from ergora.configuration import validation as contracts
from ergora.evidence import mcp_cleanup
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.storage import verification_cache
from ergora.storage.assets import fixed_file, fsync_directory, pinned_directory, rename_exclusive

MAX_REPO_BYTES = 128 << 20
_REPO_VIEW_SCHEMA = {**mcp_cleanup.SCOPE_SCHEMA["properties"]["repo_view"], "$defs": mcp_cleanup.SCOPE_SCHEMA["$defs"]}


def _verify_selected_objects_exist(
    objects: Mapping[str, tuple[str, int]],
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
        mcp_cleanup.verify_git_store_isolation(git_dir, common_dir, worktree=worktree)
    if not check_git:
        return
    actual_git_dir, actual_common_dir = mcp_cleanup.resolve_git_store_dirs(repo_root)
    expected_common = actual_common_dir if actual_common_dir != actual_git_dir else None
    if str(actual_git_dir) != repo["git_dir"] or (str(expected_common) if expected_common else None) != common_raw:
        raise ValueError("Repository git_dir differs from its source repository")
    mcp_cleanup.verify_git_store_isolation(
        actual_git_dir, expected_common, worktree=None if repo_root.resolve() == actual_git_dir else repo_root,
    )
    store = git_object_store._GitObjectStore(actual_git_dir)
    try:
        objects = verified_git_index(repo, store)
        _verify_selected_objects_exist(objects, repo["paths"])
        if verify_blobs:
            store.verify_blobs_content(objects)
    finally:
        store.close()


def _stage_member(path: Path, content: bytes) -> None:
    # The entire private directory is published atomically. A per-file publication
    # journal would add a lock file to the sealed inventory on fallback filesystems.
    with path.open("xb") as stream:
        stream.write(content)
        stream.flush()
        path.chmod(0o400)
        os.fsync(stream.fileno())
    fsync_directory(path.parent)


def _repo_files(
    repository: Path,
    commit: str,
    paths: list[str] | None,
    overlay: dict[str, str],
    staging: Path | None,
) -> dict[str, dict[str, Any]]:
    if mcp_cleanup.run_bounded_git_rev_parse(repository, "--verify", commit + "^{commit}").decode("ascii").rstrip("\r\n") != commit:
        raise ValueError("Repository view requires a commit object")
    tree_sha = mcp_cleanup.run_bounded_git_rev_parse(repository, "--verify", commit + "^{tree}").decode("ascii").rstrip("\r\n")
    git_dir, _common_dir = mcp_cleanup.resolve_git_store_dirs(repository)
    store = git_object_store._GitObjectStore(git_dir)
    try:
        objects = store.index_objects(commit, paths, overlay, tree_sha, max_blob_size=MAX_REPO_BYTES)
        if len(objects) > 4096 or sum(size for _, size in objects.values()) > MAX_REPO_BYTES:
            raise ValueError("Repository view exceeds its bounded inventory")
        _verify_selected_objects_exist(objects, paths)
        files: dict[str, dict[str, Any]] = {}
        for name, (blob, size) in objects.items():
            relative = definition_bundles.relative_path(name, "Repository view")
            content = store.read_blob_bytes_bounded(blob, size, max_bytes=MAX_REPO_BYTES)
            files[name] = {"size": size, "sha256": hashlib.sha256(content).hexdigest()}
            if staging is not None:
                target = staging / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                _stage_member(target, content)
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
    cache = verification_cache.current()
    schema_key = (mcp_cleanup.read_scope, "validated_repo_view", canonical_sha256(repo)) if cache is not None else None
    if cache is None or schema_key not in cache:
        contracts.validate(repo, _REPO_VIEW_SCHEMA, "Repository view")
        if cache is not None and schema_key is not None:
            cache[schema_key] = True
    record = {key: value for key, value in repo.items() if key != "materialization_sha256"}
    digest = canonical_sha256(record)
    if digest != repo.get("materialization_sha256"):
        raise ValueError("Repository descriptor differs from its materialization")
    root = Path(repo["root"])
    if not root.is_absolute() or root.is_relative_to(Path(repo["repository"])):
        raise ValueError("Invalid repository materialization root")
    manifest = mcp_cleanup.repo_manifest_path(repo)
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


def verified_git_index(repo: dict, store: git_object_store._GitObjectStore) -> Mapping[str, tuple[str, int]]:
    """Share only the pinned tree index. Each consumer still owns a fresh blob reader."""
    paths, overlay = _validated_git_object_overlay_and_paths(repo)
    cache = verification_cache.current()
    key = None
    if cache is not None:
        key = (verified_git_index, store.git_dir.resolve(strict=True), repo["commit"], repo["tree_sha"],
               repo.get("overlay_sha256"), canonical_sha256(paths), repo.get("inventory_sha256"))
        if key in cache:
            return cache[key]
    objects = store.index_objects(repo["commit"], paths, overlay, repo["tree_sha"])
    if git_blobs._git_inventory_sha256(objects) != repo.get("inventory_sha256"):
        raise ValueError("Repository materialization inventory differs from its descriptor")
    index = MappingProxyType(objects)
    if cache is not None and key is not None:
        cache[key] = index
    return index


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
    git_dir = Path(cast(str, git_dir_raw))
    common_dir = Path(common_raw) if isinstance(common_raw, str) else None
    repo_root = Path(cast(str, repo_raw))
    worktree = None if (not repo_root.exists() or repo_root.resolve() == git_dir.resolve()) else repo_root
    mcp_cleanup.verify_git_store_isolation(git_dir, common_dir, worktree=worktree)
    store = git_object_store._GitObjectStore(git_dir)
    try:
        return sorted(verified_git_index(repo, store))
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


class RepoViewOptions(TypedDict, total=False):
    paths: list[str] | None
    overlay: dict[str, str] | None
    parent_fd: int | None
    verify_blobs: bool


def _build_git_object_record(
    repository: Path,
    commit: str,
    destination: Path,
    options: RepoViewOptions,
) -> dict[str, Any]:
    paths = options.get("paths")
    overlay = options.get("overlay") or {}
    if mcp_cleanup.run_bounded_git_rev_parse(repository, "--verify", commit + "^{commit}").strip().decode("ascii") != commit:
        raise ValueError("Repository view requires a commit object")
    tree_sha = mcp_cleanup.run_bounded_git_rev_parse(repository, "--verify", commit + "^{tree}").strip().decode("ascii")
    git_dir, common_dir = mcp_cleanup.resolve_git_store_dirs(repository)
    expected_common = common_dir if common_dir != git_dir else None
    mcp_cleanup.verify_git_store_isolation(git_dir, expected_common, worktree=None if repository.resolve() == git_dir else repository)
    store = git_object_store._GitObjectStore(git_dir)
    try:
        objects = store.index_objects(commit, paths, overlay, tree_sha)
        _verify_selected_objects_exist(objects, paths)
        if options.get("verify_blobs"):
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
        "inventory_sha256": git_blobs._git_inventory_sha256(objects),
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
    if not git_blobs._GIT_OID_RE.fullmatch(commit):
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
            {**mcp_cleanup.SCOPE_SCHEMA["properties"]["repo_view"], "$defs": mcp_cleanup.SCOPE_SCHEMA["$defs"]},
            "Repository view",
        )
        mcp_cleanup.check_scope_capacity({"repo_view": descriptor})
        _stage_member(staging / mcp_cleanup.repo_manifest_path(descriptor).name, canonical_json_bytes(record))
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


def materialize_repo_view(
    repository: Path, commit: str, destination: Path, **options: Unpack[RepoViewOptions],
) -> dict:
    """Publish a pinned zero-copy Git-object view, falling back to sealed streaming for >8 MiB files.

    Zero-copy views reference pinned commit/tree/blob OIDs in the source Git store without creating
    Git reachability refs; pruning unreachable or overlay objects invalidates the view and causes
    fail-closed verification on subsequent reload or retry.
    """
    if unknown := options.keys() - RepoViewOptions.__annotations__.keys():
        raise TypeError(f"Unknown repository view options: {sorted(unknown)}")
    resolved_repo, abs_dest, clean_paths = _normalize_repo_view_args(repository, commit, destination, options.get("paths"))
    clean_overlay = dict(options.get("overlay") or {})
    options.update(paths=clean_paths, overlay=clean_overlay)
    parent_fd = options.get("parent_fd")
    try:
        return _publish_repo_descriptor(
            resolved_repo, abs_dest,
            lambda _staging: _build_git_object_record(resolved_repo, commit, abs_dest, options),
            parent_fd=parent_fd,
        )
    except git_blobs._OversizedGitBlobError:
        pass

    def _build_sealed(staging: Path) -> dict[str, Any]:
        files = _repo_files(resolved_repo, commit, clean_paths, clean_overlay, staging)
        record: dict[str, Any] = {
            "repository": str(resolved_repo), "root": str(abs_dest), "commit": commit, "paths": clean_paths, "files": files,
        }
        if clean_overlay:
            record.update(overlay=clean_overlay, overlay_sha256=canonical_sha256(clean_overlay))
        return record

    return _publish_repo_descriptor(resolved_repo, abs_dest, _build_sealed, parent_fd=parent_fd)
