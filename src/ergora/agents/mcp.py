"""Per-call MCP projection of fixed declared resources; no workspace or host-path tools."""

import asyncio
import base64
import hashlib
import importlib.util
import json
import os
import re
import signal
import sys
import tempfile
import threading
import time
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
    snapshot_assets,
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
from ergora.storage.git import GitMaterials

_MAX_RESOURCE_BYTES = 10_000_000
_PAGE_BYTES = 65_536
_REPO_BYTES = 128 << 20
_SCAN_BYTES = 8 << 20
_MAX_QUERIES = 256
_GREP_PREVIEW_BYTES = 160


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


def _repo_objects(git, commit, paths, overlay):
    if git.read("rev-parse", "--verify", commit + "^{commit}").strip().decode() != commit:
        raise ValueError("Repository view requires a commit object")
    tree = git.read("ls-tree", "-rlz", commit, "--", *(paths or ()), limit=2 << 20) if paths != [] else b""
    objects = {}
    for entry in tree.split(b"\0"):
        if entry:
            header, raw_name = entry.split(b"\t", 1)
            mode, kind, oid, size = header.split()
            if mode in (b"100644", b"100755") and kind == b"blob" and b".git" not in raw_name.lower().split(b"/"):
                objects[raw_name.decode("utf-8")] = (oid.decode("ascii"), int(size))
    for name, blob in overlay.items():
        relative = definition_bundles.relative_path(name, "Repository overlay")
        if (not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", blob) or ".git" in name.lower().split("/")
                or (paths is not None and not any(relative.is_relative_to(path) for path in paths))):
            raise ValueError("Repository overlay requires a selected path and a full frozen blob OID")
        header = git.read("cat-file", "--batch-check", input_data=(blob + "\n").encode()).split()
        if len(header) != 3 or header[:2] != [blob.encode(), b"blob"]:
            raise ValueError("Repository overlay requires an existing frozen blob")
        objects[name] = (blob, int(header[2]))
    return objects


def _repo_files(git: GitMaterials, commit: str, paths: list[str] | None, overlay: dict[str, str],
                staging: Path | None) -> dict:
    objects = _repo_objects(git, commit, paths, overlay)
    if len(objects) > 4096 or sum(size for _, size in objects.values()) > _REPO_BYTES:
        raise ValueError("Repository view exceeds its bounded inventory")
    files = {}
    for name, (blob, size) in objects.items():
        relative = definition_bundles.relative_path(name, "Repository view")
        content = git.read("cat-file", "blob", blob, limit=size)
        if len(content) != size:
            raise ValueError("Git blob differs from its pinned inventory")
        files[name] = {"size": size, "sha256": hashlib.sha256(content).hexdigest()}
        if staging is not None:
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            write_atomic_bytes(target, content, mode=0o400, exclusive=True)
    for path in paths or ():
        if not any(name == path or name.startswith(path + "/") for name in files):
            raise ValueError(f"Repository selection has no ordinary files: {path}")
    return files


def verify_repo_materialization(repo: dict, *, check_git: bool = False) -> None:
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
    if check_git:
        git = GitMaterials(Path(repo["repository"]))
        if _repo_files(git, repo["commit"], repo["paths"], overlay, None) != repo["files"]:
            raise ValueError("Repository materialization differs from its reserved Git objects")


def materialize_repo_view(repository: Path, commit: str, destination: Path, *, paths: list[str] | None = None,
                          overlay: dict[str, str] | None = None) -> dict:
    """Publish a pinned Git view. An optional overlay maps selected paths to frozen Git blob OIDs."""
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", commit):
        raise ValueError("Repository view requires a full commit OID")
    repository = repository.resolve(strict=True)
    destination = destination.absolute()
    if destination.resolve().is_relative_to(repository):
        raise ValueError("Repository view storage must be outside the source repository")
    for name in paths or ():
        definition_bundles.relative_path(name, "Repository view")
    paths = sorted(set(paths)) if paths is not None else None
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
            files = _repo_files(GitMaterials(repository), commit, paths, overlay or {}, staging)
            record = {"repository": str(repository), "root": str(destination), "commit": commit, "paths": paths, "files": files}
            if overlay:
                record.update(overlay=dict(overlay), overlay_sha256=canonical_sha256(overlay))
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


def scope_tools(external_artifacts: dict | None, repo_view: dict | None) -> list[str]:
    return sorted([*TOOLS, *(["query"] if external_artifacts else []), *(["grep"] if repo_view is not None else [])])


class ScopeMounts(TypedDict, total=False):
    external_artifacts: dict | None
    repo_view: dict | None
    max_response_bytes: int | None


def _serialized_response_bytes(payload: dict) -> int:
    """Upper bound on MCP JSON tool-output UTF-8 byte length (matches indent=2 wire format)."""
    return len(json.dumps(payload, indent=2, ensure_ascii=True).encode("utf-8"))


def _read_result(uri: str, details: dict, offset: int, chunk: bytes) -> dict:
    size = details["size"]
    end = offset + len(chunk)
    try:
        text, encoding = chunk.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        text, encoding = base64.b64encode(chunk).decode("ascii"), "base64"
    return {"uri": uri, "sha256": details["sha256"], "size": size,
            **{k: details[k] for k in ("commit", "overlay_sha256") if k in details},
            "offset": offset, "encoding": encoding, "content": text,
            "next_offset": end if end < size else None}


def _decode_utf8_prefix(window: bytes, *, allow_tail_trim: bool) -> str | None:
    try:
        return window.decode("utf-8")
    except UnicodeDecodeError:
        if not allow_tail_trim:
            return None
        for trim in (1, 2, 3):
            if len(window) <= trim:
                break
            try:
                return window[:-trim].decode("utf-8")
            except UnicodeDecodeError:
                continue
        return None


def _fit_read_payload(uri: str, details: dict, offset: int, window: bytes, limit: int) -> dict:
    payload = _read_result(uri, details, offset, window)
    if limit >= _PAGE_BYTES or _serialized_response_bytes(payload) <= limit:
        return payload
    text = _decode_utf8_prefix(window, allow_tail_trim=offset + len(window) < details["size"])
    if text is not None:
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            candidate = _read_result(uri, details, offset, text[:mid].encode("utf-8"))
            if _serialized_response_bytes(candidate) <= limit:
                lo = mid
            else:
                hi = mid - 1
        fitted = _read_result(uri, details, offset, text[:lo].encode("utf-8"))
    else:
        lo, hi = 0, len(window)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            candidate = _read_result(uri, details, offset, window[:mid])
            if _serialized_response_bytes(candidate) <= limit:
                lo = mid
            else:
                hi = mid - 1
        fitted = _read_result(uri, details, offset, window[:lo])
    if (window and lo == 0) or _serialized_response_bytes(fitted) > limit:
        raise ValueError("Task MCP read response metadata exceeds response byte limit")
    return fitted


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
    ResourceView(document, scope=destination)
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
        self.line_offsets: list[int] = [0]
        prev_cr = False

        def record_breaks(block: bytes) -> None:
            nonlocal prev_cr
            if prev_cr and block.startswith(b"\n"):
                self.line_offsets[-1] -= 1
            self.line_offsets.append(self.line_offsets[-1] + _line_break_count(block))
            prev_cr = block.endswith(b"\r")

        with self.file.open(size) as source:
            if source.scan(self.blocks.append, on_block=record_breaks) != expected:
                raise ValueError("Task MCP snapshot resource differs from its scope identity")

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


@dataclass(slots=True)
class _ChunkContext:
    resource: _SnapshotResource
    raw: bytes
    pos: int
    block_cache: dict[int, bytes]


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
    if ctx.pos <= read_start and read_end <= ctx.pos + len(ctx.raw):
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
    breaks = ctx.resource.line_offsets[block]
    if block_start < ctx.pos:
        prefix = ctx.resource.read_cached(block_start, ctx.pos, ctx.block_cache)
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


class ResourceView:
    """A bounded, verified URI table. Tool arguments never address host files."""

    def __init__(self, document: dict, *, scope: Path | None = None):
        contracts.validate(document, SCOPE_SCHEMA, "Task MCP scope")
        check_scope_capacity(document)
        self.document = document
        self.max_response_bytes: int = document.get("max_response_bytes", _PAGE_BYTES)
        self.external = _external_resources(document)
        self.repo_files: dict[str, dict] = {}
        self._scope = scope
        self._query_slots = count()
        self.contents: dict[str, bytes | _SnapshotResource] = {}
        self._evidence_selectors: dict[str, str] = {}
        self._uri_to_selector: dict[str, str] = {}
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

    def _validate_list_entry_limits(self) -> None:
        all_names = self.contents.keys() | self.external.keys()
        worst_next = max(len(all_names), 1000)
        for name in all_names:
            if _serialized_response_bytes({"files": [self._list_entry(name)], "next_offset": worst_next}) > self.max_response_bytes:
                raise ValueError("Task resource metadata exceeds the list page limit")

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
        if (not root.is_absolute() or not Path(repo["repository"]).is_absolute()
                or ".git" in (part.lower() for part in root.parts)
                or sum(item["size"] for item in repo["files"].values()) > _REPO_BYTES):
            raise ValueError("Invalid repository root or inventory size")
        verify_repo_materialization(repo)
        if any(uri == "repo" or uri.startswith("repo/") for uri in self.external.keys() | self.document["files"].keys()):
            raise ValueError("Repository resource namespace overlaps another grant")
        for name, item in repo["files"].items():
            relative = definition_bundles.relative_path(name, "Repository view")
            uri = "repo/" + name
            if ".git" in (part.lower() for part in relative.parts):
                raise ValueError("Forbidden repository control path")
            self.contents[uri] = _SnapshotResource(root, name, item["size"], item["sha256"], sealed=True)
            self.repo_files[uri] = item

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

    def read(self, path: str, offset: int = 0, max_bytes: int = 65536) -> dict:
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
        content = self.external[canonical] if canonical in self.external else self.contents[canonical]
        details = self._list_entry(canonical)
        size = details["size"]
        contracts.validate(offset, {"type": "integer", "minimum": 0, "maximum": size}, "Read offset")
        contracts.validate(max_bytes, {"type": "integer", "minimum": 1, "maximum": _PAGE_BYTES}, "Read page size")
        end = min(offset + max_bytes, size)
        chunk = content[offset:end] if isinstance(content, bytes) else content.read(offset, end)
        return _fit_read_payload(canonical, details, offset, chunk, self.max_response_bytes)

    def grep(self, literal: str, *, ignore_case: bool = False, cursor: int = 0,
             max_scan_bytes: int = _SCAN_BYTES, max_hits: int = 100) -> dict:
        """Search UTF-8 literal bytes, optionally folding ASCII case. Cursor counts bytes in sorted files.

        Each hit includes ``uri``, byte ``offset``, 1-based ``line``, and a bounded single-line ``preview``.
        """
        if "repo_view" not in self.document:
            raise ValueError("Repository search requires a frozen repository view")
        if not isinstance(literal, str) or len(literal) > 1024:
            raise ValueError("Expected a literal of 1–1024 bytes")
        needle = literal.encode("utf-8")
        if not 1 <= len(needle) <= 1024 or type(ignore_case) is not bool:
            raise ValueError("Expected a literal of 1–1024 bytes and a boolean case option")
        contracts.validate(max_scan_bytes, {"type": "integer", "minimum": len(needle), "maximum": _SCAN_BYTES}, "Scan bytes")
        contracts.validate(max_hits, {"type": "integer", "minimum": 1, "maximum": 100}, "Hit count")
        total = sum(item["size"] for item in self.repo_files.values())
        contracts.validate(cursor, {"type": "integer", "minimum": 0, "maximum": total}, "Search cursor")
        needle = needle.lower() if ignore_case else needle
        return self._search_page(needle, ignore_case, cursor, max_scan_bytes, max_hits)

    def _search_page(self, needle, ignore_case, cursor, max_scan_bytes, max_hits):
        hits: list[dict] = []
        scanned = base = 0
        cursor_bound = max(sum(item["size"] for item in self.repo_files.values()), 1000)

        def page(next_cursor):
            return {"hits": hits, "scanned_bytes": scanned, "next_cursor": next_cursor}

        for uri in sorted(self.repo_files):
            size = self.repo_files[uri]["size"]
            pos = max(0, cursor - base)
            block_cache: dict[int, bytes] = {}
            while pos + len(needle) <= size:
                width = min(_PAGE_BYTES, size - pos, max_scan_bytes - scanned)
                if width < len(needle):
                    return page(base + pos)
                resource = self.contents[uri]
                assert isinstance(resource, _SnapshotResource)
                _prune_block_cache(block_cache, pos)
                raw = resource.read_cached(pos, pos + width, block_cache)
                scanned += width
                ctx = _ChunkContext(resource, raw, pos, block_cache)
                searchable = raw.lower() if ignore_case else raw
                start, prev_line = 0, None
                while (index := searchable.find(needle, start)) >= 0:
                    line_number = _next_line_number(ctx, index, prev_line)
                    prev_line = (index, line_number)
                    parts = _grep_preview_parts(ctx, pos + index, len(needle))
                    hit = {
                        "uri": uri,
                        "offset": pos + index,
                        "line": line_number,
                        "preview": parts.render(),
                    }
                    # Reserve the worst-case digit width for scanned_bytes and next_cursor (or JSON null).
                    candidate = {"hits": [*hits, hit], "scanned_bytes": max_scan_bytes, "next_cursor": cursor_bound}
                    if _serialized_response_bytes(candidate) > self.max_response_bytes:
                        if hits:
                            return page(base + pos + index)
                        hit = _require_fitted_hit(hit, parts, (max_scan_bytes, cursor_bound, self.max_response_bytes))
                    hits.append(hit)
                    start = index + 1
                    if len(hits) == max_hits:
                        return page(base + pos + start)
                # Start the next chunk at the first candidate not fully examined.
                pos += width - len(needle) + 1
            base += size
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
        if self.max_response_bytes >= _PAGE_BYTES:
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
    "Read up to 64 KiB of a scoped resource by virtual URI or exact operator-evidence selector "
    "(e.g. operator-evidence/0001). Use inlined_in_prompt=false entries to retrieve Skill attachments, "
    "frozen operator evidence, and spilled upstream outputs. For large files, pass max_bytes=65536 "
    "(the default) to minimize round-trips. Paginate with next_offset."
)


def _read_tool_description(max_response_bytes: int) -> str:
    if max_response_bytes >= _PAGE_BYTES:
        return _READ_TOOL_DESCRIPTION
    return (
        "Read a scoped resource by virtual URI or exact operator-evidence selector (e.g. operator-evidence/0001). "
        f"Responses are paged to stay within {max_response_bytes} serialized bytes. Paginate with next_offset."
    )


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

    server.add_tool(client_errors(view.list), name="list", description=_LIST_TOOL_DESCRIPTION, annotations=annotations)
    server.add_tool(client_errors(view.read), name="read", description=_read_tool_description(view.max_response_bytes),
                    annotations=annotations)

    if "repo_view" in view.document:
        server.add_tool(client_errors(view.grep), name="grep", annotations=annotations, structured_output=False,
                        description="Search a UTF-8 literal in pinned repository files. Optional ASCII case folding. "
                                    "Resume the same search with next_cursor. Each hit returns uri, byte offset, "
                                    "1-based line number, and a bounded single-line preview.")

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
    uri = (result["uri"] if success and name == "read"
           else arguments.get("path", arguments.get("uri", "repo" if name == "grep" else "")))
    operation = {"attempt": view.document["run_id"], "commit": view.document.get("repo_view", {}).get("commit"),
                 "tool": name, "success": success, "uri": uri if isinstance(uri, str) and len(uri) <= 1100 else None,
                 "offset": arguments.get("cursor" if name == "grep" else "offset", 0) if success else None,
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
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "PYTHONUTF8", "PYTHONIOENCODING")}
    os.environ.clear()
    os.environ.update(environment)

    check_available()
    view = ResourceView.load(path, digest)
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


def _scoped_reads(scope: dict, events: list[dict]):
    """Validate scoped calls and yield inline resource ranges eligible for mandatory coverage."""
    repo = scope.get("repo_view", {})
    repo_files = {"repo/" + name: row for name, row in repo.get("files", {}).items()}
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
            _validated_read_range(repo_files, event)
        elif (delivered := _validated_read_range(scope["files"], event)) is not None:
            op = event.get("operation")
            yield delivered[0], delivered[1], op.get("output_sha256") if isinstance(op, dict) else None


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
