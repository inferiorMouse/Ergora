"""Admit operator evidence, packet material and task context within the run budget."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field, replace
from itertools import chain
from pathlib import Path
from typing import Any

import ergora.agents.mcp.resources as mcp_resources
from ergora.autopilot.inputs import _grants, _patches, _sources, _views
from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import (
    MAX_CONTEXT_FILE_BYTES,
    MAX_EVIDENCE_FILE_BYTES,
    MAX_EVIDENCE_FILES,
    MAX_TOTAL_CONTEXT_BYTES,
    SAFE_SLUG_RE,
    StartOptions,
)
from ergora.autopilot.state import _evidence, _projections
from ergora.identity import canonical_json_bytes
from ergora.review import hygiene, ledger, tiering
from ergora.review import packets as review_packets
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.assets import check_input_path, read_regular_bytes, write_atomic_bytes


@dataclass(frozen=True)
class AdmissionSections:
    """Optional frozen admission metadata collected during Autopilot start."""

    workspace_requested: bool
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    flow_map_requirements: list[dict[str, Any]] | None = None
    evidence_trust: dict[str, Any] | None = None
    prompt_budgets: dict[str, dict[str, int]] | None = None


def _evidence_source_paths(
    path: Path,
    selected: Path,
    name: str,
    project_repo: Path | None,
) -> tuple[list[str], list[str]]:
    sources: list[str] = []
    repo_rel = _sources._repo_canonical_rel(selected, project_repo) if project_repo is not None else None
    in_repo = bool(repo_rel and repo_rel != ".")
    if in_repo and repo_rel is not None:
        sources.append(repo_rel)
    if not path.is_absolute():
        with suppress(ValueError):
            if rel := _projections.canonical_attachment_path(path.as_posix()):
                sources.append(rel)
    if selected.name != name:
        sources.append(selected.name)
    # Preserve basename ambiguity whenever repository-relative identity cannot be established.
    ambiguous = [] if in_repo else list(dict.fromkeys([selected.name, name]))
    return list(dict.fromkeys(sources)), ambiguous


def _snapshot_evidence_file(
    path: Path,
    *,
    max_bytes: int = MAX_EVIDENCE_FILE_BYTES,
    project_repo: Path | None = None,
) -> dict[str, Any]:
    selected = path.expanduser()
    name = SAFE_SLUG_RE.sub("_", selected.name).strip("._-")[:128] or "evidence"
    try:
        raw = read_regular_bytes(selected, max_bytes=max_bytes, reject_symlink_ancestors=True)
    except ValueError as error:
        if "byte limit" not in str(error):
            raise
        raise ValueError(f"Operator evidence {name} exceeds {max_bytes} byte limit ({selected.stat().st_size} bytes)") from error
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"Operator evidence must be UTF-8 text: {name}") from error
    if "\x00" in text:
        raise ValueError(f"Operator evidence cannot contain NUL bytes: {name}")
    entry: dict[str, Any] = {"name": name, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw), "text": text}
    source_paths, ambiguous_sources = _evidence_source_paths(path, selected, name, project_repo)
    if source_paths:
        entry["source_paths"] = source_paths
    if ambiguous_sources:
        entry["ambiguous_sources"] = ambiguous_sources
    return entry


def _make_frozen_evidence_entry(
    name: str,
    text: str,
    *,
    max_bytes: int = MAX_EVIDENCE_FILE_BYTES,
    source_paths: list[str] | None = None,
    ambiguous_sources: list[str] | None = None,
) -> dict[str, Any]:
    raw = text.encode("utf-8")
    if len(raw) > max_bytes or "\x00" in text:
        raise ValueError(f"Review packet attachment {name} exceeds {max_bytes} byte limit or is invalid ({len(raw)} bytes)")
    entry: dict[str, Any] = {"name": name, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw), "text": text}
    if source_paths:
        entry["source_paths"] = list(dict.fromkeys(source_paths))
    if ambiguous_sources:
        entry["ambiguous_sources"] = list(dict.fromkeys(ambiguous_sources))
    return entry


def _packet_context_entries(packet: dict, prefix: str, *, max_entry_bytes: int = MAX_EVIDENCE_FILE_BYTES) -> tuple[list[dict], list[str]]:
    entries, index = [], []
    source = packet["source"]
    # A pure rename has no textual hunk. Bind the head source even when the
    # reviewer has no repository view or only a subset of the candidate tree.
    removed: dict[str, list[str]] = {}
    for row in packet["changes"]:
        if row["status"] == "D":
            removed.setdefault(row["before"]["git_object"], []).append(row["path"])
    renamed = [row["path"] for row in packet["changes"] if row["status"] == "A"
               and source["head"]["files"][row["path"]]["git_object"] in removed]
    rename_entries: dict[str, dict] = {}
    for number, path in enumerate(dict.fromkeys([*packet["context_paths"], *renamed]), 1):
        # A path deleted on the candidate can still be explicitly selected as context.
        revision = next(key for key in ("head", "diff_base", "base") if path in source[key]["files"])
        oid = source[revision]["files"][path]["git_object"]
        blob = source["blobs"][oid]
        slug = SAFE_SLUG_RE.sub("_", path)[:80]
        name = f"{prefix}-ctx{number:02d}-{slug}"
        if path in renamed and oid in rename_entries:
            entry = rename_entries[oid]
            name = entry["name"]
            entry["source_paths"].append(path)
        else:
            origins = [path, *removed[oid]] if path in renamed else [path]
            entry = _make_frozen_evidence_entry(name, blob["text"], max_bytes=max_entry_bytes, source_paths=origins)
            entries.append(entry)
            if path in renamed:
                rename_entries[oid] = entry
        index.append(f"- {path} ({revision}, sha256={blob['sha256']}): {name}")
    return entries, index


def _packet_head_diagnostics(documents: list[dict], head: str) -> list[dict]:
    diagnostics = []
    for doc in documents:
        declared_heads = re.findall(r"(?<![\w-])HEAD=([a-fA-F0-9]{7,40})\b", doc["text"])
        for declared in dict.fromkeys(declared_heads):
            if not head.lower().startswith(declared.lower()):
                diagnostics.append({
                    "code": "evidence_head_mismatch", "severity": "warning", "head_mismatch": True,
                    "name": doc["name"], "declared_head": declared, "admitted_head": head,
                    "message": f"{doc['name']} declares HEAD={declared}, which differs from the admitted packet HEAD={head}.",
                })
    return diagnostics


def _snapshot_review_packet(
    packet_dir: Path,
    *,
    staging: Path | None = None,
    max_entry_bytes: int = MAX_EVIDENCE_FILE_BYTES,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    verified = review_packets.read(packet_dir)
    packet_sha = str(verified["packet_sha256"])
    packet = verified["packet"]
    repo = packet["repository"]
    changes = packet["changes"]
    contexts = list(packet["context_paths"])
    req = packet["requirements"]
    ev_docs = list(packet["evidence"])
    prefix = f"review-packet-{packet_sha[:12]}"
    context_entries, context_index = _packet_context_entries(packet, prefix, max_entry_bytes=max_entry_bytes)
    diagnostics = _packet_head_diagnostics(ev_docs, repo["head"])
    slice_notes = []
    if "slice" in packet:
        slice_notes.append(f"- Primary changes cover only slice {packet['slice']['id']}. "
                           f"See {prefix}-slice.json for the advisory cross-slice map when granted.")
    index = _patches.diff_index(packet)
    scope = tiering.analyze_packet_scope(packet)
    summary_lines = [
        f"# Verified Review Packet ({packet_sha})",
        f"- repository: `{repo['id']}` (`{repo['object_format']}`)",
        f"- comparison: `{repo['comparison']}` (`base={repo['base']}`, `diff_base={repo['diff_base']}`, `head={repo['head']}`)",
        *slice_notes,
        f"- diff_scope: +{scope['added_lines']}/-{scope['removed_lines']} lines ({scope['changed_lines']} total), "
        f"{scope['changed_files']} files ({scope['prod_files']} prod/{scope['test_files']} test/{scope['doc_files']} docs/{scope['config_files']} config), "
        f"subsystems={scope['prod_subsystems']}, security_surface={[hit['path'] for hit in scope['security_hits']]}",
        "- changed_files: " + (", ".join(f"{item['status']}:{item['path']}" for item in changes) or "(none)"),
        "- context_paths: " + (", ".join(contexts) or "(none)"),
        *context_index,
        *_patches._index_pages(index),
        "When granted, read packet/{diff_base,base,head}/<path> with start_line or symbol. Read the complete patch.",
        f"- checks: {packet['coverage']['checks']}",
        *(f"- {item['code']}: {item['message']}" for item in diagnostics),
        "- evidence_docs: " + (", ".join(f"{doc['name']} (sha256={doc['sha256'][:12]})" for doc in ev_docs) or "(none)"),
        "",
        f"## Requirements ({req['name']}, sha256={req['sha256']})",
        req["text"].rstrip("\n"),
    ]
    change_sources: list[str] = []
    for item in changes:
        for key in ("path", "previous_path", "old_path"):
            raw_p = item.get(key)
            if isinstance(raw_p, str) and raw_p:
                change_sources.append(raw_p)
    summary_ambiguous: list[str] = [
        *([str(req["name"])] if isinstance(req.get("name"), str) and req["name"] else []),
        *(str(doc["name"]) for doc in ev_docs if isinstance(doc.get("name"), str) and doc["name"]),
    ]
    summary_sources: list[str] = [*change_sources, *contexts, *summary_ambiguous]
    entries = [
        _make_frozen_evidence_entry(
            f"{prefix}-summary.md",
            "\n".join(summary_lines) + "\n",
            max_bytes=max_entry_bytes,
            source_paths=summary_sources or None,
            ambiguous_sources=summary_ambiguous or None,
        )
    ]
    if "slice" in packet:
        shared = _make_frozen_evidence_entry(
            f"{prefix}-slice.json", canonical_json_bytes(packet["slice"]).decode(), max_bytes=max_entry_bytes,
            source_paths=sorted(review_packets.slice_paths(packet)))
        entries.append({**shared, "requires_workspace_read": True})
    for idx, doc in enumerate(ev_docs, start=1):
        safe_doc = SAFE_SLUG_RE.sub("_", str(doc["name"])).strip("._-")[:80] or f"doc-{idx}"
        doc_name = str(doc["name"])
        entries.append(
            _make_frozen_evidence_entry(
                f"{prefix}-ev{idx:02d}-{safe_doc}",
                doc["text"],
                max_bytes=max_entry_bytes,
                source_paths=[doc_name],
                ambiguous_sources=[doc_name],
            )
        )
    entries.extend(context_entries)
    diff_text = str(packet["source"].get("diff") or "")
    diff_name = f"{prefix}-diff.patch"
    diff_bytes = len(diff_text.encode("utf-8"))
    if diff_text:
        diff_sources = [*change_sources, *_patches._extract_unified_diff_paths(diff_text.split("\n"))]
        entries.append(
            _make_frozen_evidence_entry(
                diff_name, diff_text, max_bytes=max_entry_bytes, source_paths=diff_sources,
            )
        )
    metadata = {
        "packet_sha256": packet_sha,
        "premise_sha256": review_packets.premise_sha256(packet),
        "test_hygiene": hygiene.analyze_packet(packet),
        "repository": dict(repo),
        "changed_paths": [str(item["path"]) for item in changes],
        "requirements_sha256": req["sha256"],
        "head_changes": tiering.head_changes(packet),
        "diff_index": index,
        **({"slice_binding": review_packets.result_binding(packet, packet_sha)} if "slice" in packet else {}),
        **({"inventory_sha256": _views._freeze_packet_sides(staging, verified)} if staging else {}),
        "context_paths": contexts,
        "checks": packet["coverage"]["checks"],
        "diagnostics": diagnostics,
        "evidence_names": [str(doc["name"]) for doc in ev_docs],
        **({"diff_name": diff_name, "diff_sha256": str(packet["source"]["diff_sha256"]), "diff_bytes": diff_bytes}
           if diff_text else {}),
    }
    return entries, metadata


def _expand_packet_diff_chunks(entries: list[dict[str, Any]], packet_meta: dict[str, Any] | None) -> list[dict[str, Any]]:
    if packet_meta is None:
        return list(entries)
    prefix = f"review-packet-{packet_meta['packet_sha256'][:12]}"
    diff_name = f"{prefix}-diff.patch"
    expanded: list[dict[str, Any]] = []
    for item in entries:
        if item["name"] == diff_name and item["size"] > MAX_CONTEXT_FILE_BYTES:
            chunks = _evidence.split_attachment(item["text"].encode("utf-8"))
            for idx, chunk in enumerate(chunks, start=1):
                expanded.append(
                    _make_frozen_evidence_entry(
                        f"{prefix}-diff-part{idx:02d}.patch",
                        chunk.decode("utf-8"),
                        source_paths=[diff_name, *item.get("source_paths", [])],
                    )
                )
        else:
            expanded.append(item)
    return expanded


def _evidence_part_count(entry: dict[str, Any]) -> int:
    if entry["size"] <= MAX_CONTEXT_FILE_BYTES:
        return 1
    return len(_evidence.split_attachment(entry["text"].encode("utf-8")))


def _needs_evidence_spill(entries: list[dict[str, Any]], *, base_files: int) -> bool:
    if base_files + len(entries) > profiles.MAX_CONTEXT_FILES:
        return True
    if sum(item["size"] for item in entries) > MAX_EVIDENCE_FILE_BYTES:
        return True
    return sum(_evidence_part_count(item) for item in entries) > MAX_EVIDENCE_FILES


def _partition_evidence_entries(
    entries: list[dict[str, Any]],
    *,
    base_files: int,
    summary_name: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    total_bytes = sum(item["size"] for item in entries)
    if total_bytes > _grants.MAX_SPILLED_EVIDENCE_BYTES:
        raise ValueError(f"Combined operator evidence exceeds {_grants.MAX_SPILLED_EVIDENCE_BYTES} byte spilled artifact limit ({total_bytes} bytes through {entries[-1]['name']})")
    part_counts = [_evidence_part_count(item) for item in entries]
    order = sorted(
        range(len(entries)),
        key=lambda idx: (
            entries[idx]["name"] == summary_name,
            entries[idx]["size"] <= MAX_CONTEXT_FILE_BYTES,
            -entries[idx]["size"],
            idx,
        ),
    )
    spilled_indices: set[int] = set()
    rem_files = len(entries)
    rem_bytes = total_bytes
    rem_parts = sum(part_counts)
    for idx in order:
        if (
            base_files + rem_files <= profiles.MAX_CONTEXT_FILES
            and rem_bytes <= MAX_EVIDENCE_FILE_BYTES
            and rem_parts <= MAX_EVIDENCE_FILES
        ):
            break
        spilled_indices.add(idx)
        rem_files -= 1
        rem_bytes -= entries[idx]["size"]
        rem_parts -= part_counts[idx]
    if len(spilled_indices) > _grants.MAX_SPILLED_EVIDENCE_FILES:
        raise ValueError(f"Oversized operator evidence exceeds {_grants.MAX_SPILLED_EVIDENCE_FILES} spilled artifact handles")
    inline = [item for idx, item in enumerate(entries) if idx not in spilled_indices]
    spilled = [item for idx, item in enumerate(entries) if idx in spilled_indices]
    return inline, spilled


def _seal_attachment(staging: Path, uri: str, raw: bytes, media_type: str, provenance: dict) -> dict:
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        staging.chmod(0o700)
    folder, locator = uri.split("/", 1)
    root = staging / folder
    root.mkdir(mode=0o700, exist_ok=True)
    if os.name == "posix":
        root.chmod(0o700)
    write_atomic_bytes(root / locator, raw, mode=0o400, exclusive=True)
    handle = LocalReadOnlyArtifactStore().register(
        root,
        locator,
        block_table_dir=staging / "blocks",
        media_type=media_type,
        provenance=provenance,
        sealed_readonly=True,
    )
    if handle["sha256"] != hashlib.sha256(raw).hexdigest():
        raise ValueError("Attachment changed before sealing")
    return handle


def freeze_review_history(staging: Path, run: dict, context: dict, modes: dict) -> None:
    """Grant each reviewer only the history assigned to that leaf after carry and transfer."""
    targets = tiering.transfer_targets(run)
    for leaf in run["leaves"]:
        path = leaf["path"]
        if leaf["role"] != "reviewer" or modes[path] != "task-mcp":
            continue
        brief, archive = ledger.prepare_brief(context, path, target_owners=targets)
        if archive is None:
            continue
        uri = brief["history_artifact"]["uri"]
        provenance = {"reviewer_instance": path, "history_sha256": brief["history_sha256"]}
        handle = _seal_attachment(staging, uri, archive, "application/json", provenance)
        context.setdefault("review_history_artifacts", {})[path] = handle


def _attachment_scope(entry: dict) -> dict:
    return {key: entry[key] for key in ("source_paths", "ambiguous_sources", "requires_workspace_read") if entry.get(key)}


def _register_spilled_evidence(entry: dict[str, Any], staging: Path, index: int) -> dict[str, Any]:
    uri = f"evidence/{index:04d}"
    handle = _seal_attachment(staging, uri, entry["text"].encode(), "text/plain; charset=utf-8", {"name": entry["name"]})
    spilled_entry: dict[str, Any] = {
        "name": entry["name"],
        "uri": uri,
        "sha256": entry["sha256"],
        "size": entry["size"],
        "handle": handle,
        **_attachment_scope(entry),
    }
    return spilled_entry


def _collect_evidence_snapshots(
    packet_entries: list[dict[str, Any]],
    evidence_files: tuple[Path, ...],
    *,
    max_file_bytes: int = MAX_EVIDENCE_FILE_BYTES,
    enforce_inline_total: bool = True,
    project_repo: Path | None = None,
) -> list[dict[str, Any]]:
    snapshots = []
    used = 0
    total_limit = MAX_EVIDENCE_FILE_BYTES if enforce_inline_total else _grants.MAX_SPILLED_EVIDENCE_BYTES
    max_items = profiles.MAX_CONTEXT_FILES if enforce_inline_total else profiles.MAX_CONTEXT_FILES + _grants.MAX_SPILLED_EVIDENCE_FILES
    for item in chain(
        packet_entries,
        (_snapshot_evidence_file(p, max_bytes=max_file_bytes, project_repo=project_repo) for p in evidence_files),
    ):
        if len(snapshots) >= max_items:
            raise ValueError(f"Combined operator evidence exceeds {max_items} files")
        used += item["size"]
        if used > total_limit:
            raise ValueError(f"Combined operator evidence exceeds {total_limit} byte limit ({used} bytes through {item['name']})")
        snapshots.append(item)
    return snapshots


def _validate_inline_evidence(files: list[dict], combined_bytes: int) -> None:
    for item in files:
        if item["size"] > MAX_CONTEXT_FILE_BYTES:
            raise ValueError(f"Inline operator evidence exceeds {MAX_CONTEXT_FILE_BYTES} byte limit per file "
                             f"({item['name']}, {item['size']} bytes). Use --evidence-file with Task MCP for all readers.")
    if combined_bytes > MAX_TOTAL_CONTEXT_BYTES:
        raise ValueError(f"Combined operator evidence and context exceed {MAX_TOTAL_CONTEXT_BYTES} byte limit "
                         f"({combined_bytes} bytes including {[item['name'] for item in files]}). Use --evidence-file with Task MCP.")


def _context_file(repo: Path, source: str) -> dict[str, Any]:
    path = check_input_path(repo / source, repo)
    before = path.stat()
    if before.st_size > mcp_resources.MAX_CONTEXT_ARTIFACT_BYTES:
        raise ValueError(f"Context file {source} exceeds the 8 MiB limit ({before.st_size} > {mcp_resources.MAX_CONTEXT_ARTIFACT_BYTES} bytes). Use --evidence-file with Task MCP.")
    raw = read_regular_bytes(path, max_bytes=mcp_resources.MAX_CONTEXT_ARTIFACT_BYTES, reject_symlink_ancestors=True)
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"Context file must be UTF-8: {source}") from error
    if b"\0" in raw:
        raise ValueError(f"inputs.context_files must be UTF-8 text without NUL bytes: {source}")
    entry: dict[str, Any] = {"source": source, "raw": raw, "sha256": hashlib.sha256(raw).hexdigest()}
    if (canon_rel := _sources._repo_canonical_rel(path, repo)) is not None and canon_rel != source:
        entry["source_paths"] = [canon_rel]
    after = path.stat()
    if not os.path.samestat(before, after) or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise ValueError(f"Context file changed while freezing {source}")
    return entry


@dataclass(frozen=True)
class FrozenInputs:
    context: dict
    evidence: list[dict]
    base_files: int
    has_excerpts: bool
    artifact_staging: Path | None
    paged: Callable[[dict], bool]
    total_bytes: int

    def attach_host_evidence(self, path: Path, *, operator_files: int) -> dict:
        """Add one host-produced attachment without reopening mutable operator files."""
        if self.base_files + operator_files + 1 > profiles.MAX_CONTEXT_FILES:
            raise ValueError("Combined operator inputs and council evidence exceed the context file limit")
        entries = _collect_evidence_snapshots(self.evidence, (path,), max_file_bytes=_grants.MAX_SPILLED_EVIDENCE_BYTES,
                                              enforce_inline_total=False)
        item = entries[-1]
        self.evidence.append(item)
        if packet := self.context.get("review_packet"):
            packet.setdefault("operator_evidence", []).append([item["name"], item["sha256"]])
        return item

    def resolve(self) -> dict:
        """Choose inline or paged transport only after the active routes are known."""
        remaining = MAX_TOTAL_CONTEXT_BYTES - self.total_bytes
        evidence_bytes = sum(item["size"] for item in self.evidence)
        # Inline evidence takes priority over optional context files. Larger evidence needs a paged route.
        if evidence_bytes <= remaining and not self.paged({}):
            remaining -= evidence_bytes
        used = _resolve_context_files(self, remaining)
        if self.evidence:
            inline, spilled = _resolve_evidence_snapshots(replace(self, total_bytes=self.total_bytes + used))
            if inline:
                self.context["evidence_files"] = inline
            if spilled:
                self.context["spilled_evidence"] = spilled
        return self.context


def _preview_evidence_spill(
    plan: FrozenInputs,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], ValueError | None, list[dict[str, Any]]]:
    packet = plan.context.get("review_packet")
    summary_name = f"review-packet-{packet['packet_sha256'][:12]}-summary.md" if packet else None
    inline_raw: list[dict[str, Any]] = []
    spill_raw: list[dict[str, Any]] = []
    partition_error: ValueError | None = None
    if plan.artifact_staging is not None:
        try:
            inline_raw, spill_raw = _partition_evidence_entries(
                plan.evidence, base_files=plan.base_files, summary_name=summary_name
            )
        except ValueError as error:
            partition_error = error
    probe_spilled = [
        {
            "name": item["name"],
            "handle": {},
            **_attachment_scope(item),
        }
        for item in spill_raw
    ] or [{"handle": {}}]
    return inline_raw, spill_raw, partition_error, probe_spilled


def _validate_expanded_inline_evidence(
    expanded: list[dict[str, Any]],
    inline_ctx: dict[str, Any],
    plan: FrozenInputs,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if plan.paged(inline_ctx):
        _evidence.task_mcp_parts(expanded)
    else:
        _validate_inline_evidence(expanded, plan.total_bytes + sum(item["size"] for item in expanded))
    return expanded, []


def _resolve_evidence_snapshots(
    plan: FrozenInputs,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    context = plan.context
    expanded = _expand_packet_diff_chunks(plan.evidence, context.get("review_packet"))
    inline_ctx = {**context, "evidence_files": expanded}
    if not _needs_evidence_spill(expanded, base_files=plan.base_files):
        return _validate_expanded_inline_evidence(expanded, inline_ctx, plan)
    inline_raw, spill_raw, partition_error, probe_spilled = _preview_evidence_spill(plan)
    can_spill = plan.artifact_staging is not None and plan.paged({**context, "spilled_evidence": probe_spilled})
    if not can_spill:
        if plan.base_files + len(expanded) > profiles.MAX_CONTEXT_FILES:
            label = (
                "Combined context_files, source_excerpts and --evidence-file"
                if plan.has_excerpts
                else "Combined context_files and --evidence-file"
            )
            raise ValueError(f"{label} exceed {profiles.MAX_CONTEXT_FILES} files")
        if (size := sum(item["size"] for item in expanded)) > MAX_EVIDENCE_FILE_BYTES:
            raise ValueError(f"Combined operator evidence exceeds {MAX_EVIDENCE_FILE_BYTES} byte limit "
                             f"({size} bytes through {expanded[-1]['name']}). Use Task MCP for spilled evidence.")
        return _validate_expanded_inline_evidence(expanded, inline_ctx, plan)
    if partition_error is not None:
        raise partition_error
    if plan.artifact_staging is None:
        raise RuntimeError("Spilled evidence staging requires an artifact_staging directory")
    if inline_raw:
        if not plan.paged({**context, "spilled_evidence": probe_spilled, "evidence_files": inline_raw}):
            _validate_inline_evidence(inline_raw, plan.total_bytes + sum(item["size"] for item in inline_raw))
        _evidence.task_mcp_parts(inline_raw)
    spilled = [_register_spilled_evidence(item, plan.artifact_staging, idx) for idx, item in enumerate(spill_raw)]
    return inline_raw, spilled


def _resolve_context_files(plan: FrozenInputs, remaining: int) -> int:
    used = 0
    for index, item in enumerate(plan.context["context_files"]):
        source = item["source"]
        raw = item.pop("raw")
        del item["sha256"]
        limit = min(remaining - used, MAX_CONTEXT_FILE_BYTES)
        if len(raw) <= limit:
            item["text"] = raw.decode("utf-8")
            used += len(raw)
        else:
            if plan.artifact_staging is None:
                raise ValueError(f"Context file {source} needs run-owned artifact storage. Inline context exceeds its budget "
                                 f"({len(raw)} > {limit} bytes). Use --evidence-file with Task MCP.")
            uri = f"context/{index:04d}"
            handle = _seal_attachment(plan.artifact_staging, uri, raw, "text/plain", {"source": source})
            item.update(uri=uri, handle=handle, preview=mcp_resources.context_preview(source, raw))
    return used


def _snapshot_task_file(repo: Path, task_file: str | None) -> tuple[dict[str, Any] | None, int]:
    if not task_file:
        return None, 0
    rel, text, size = _sources.read_repo_text(task_file, repo, "inputs.task_file")
    snapshot: dict[str, Any] = {"source": rel, "text": text}
    if (canon_task := _sources._repo_canonical_rel(repo / rel, repo)) is not None and canon_task != rel:
        snapshot["source_paths"] = [canon_task]
    return snapshot, size


def freeze_inputs(
    config: dict[str, Any],
    project: dict[str, Any],
    *,
    options: StartOptions | None = None,
    artifact_staging: Path | None = None,
    paged_evidence: Callable[[dict], bool] | None = None,
) -> FrozenInputs:
    repo = Path(str(project["repo"])).resolve(strict=True)
    inputs = config["inputs"]
    source_excerpt_specs: list[dict[str, Any]] = list(inputs.get("source_excerpts") or ())
    options = options or StartOptions()
    max_entry_bytes = _grants.MAX_SPILLED_EVIDENCE_BYTES if artifact_staging is not None else MAX_EVIDENCE_FILE_BYTES
    packet_entries, packet_meta = (
        _snapshot_review_packet(options.review_packet, staging=artifact_staging, max_entry_bytes=max_entry_bytes)
        if options.review_packet is not None
        else ([], None)
    )
    base_files = len(inputs["context_files"]) + len(source_excerpt_specs)
    explicit_files = base_files + len(options.evidence_files)
    if explicit_files > profiles.MAX_CONTEXT_FILES:
        label = (
            "Combined context_files, source_excerpts and --evidence-file"
            if source_excerpt_specs
            else "Combined context_files and --evidence-file"
        )
        raise ValueError(f"{label} exceed {profiles.MAX_CONTEXT_FILES} files")
    total_bytes = len((inputs["task_text"] or "").encode("utf-8"))
    task_file_snapshot, task_file_size = _snapshot_task_file(repo, inputs["task_file"])
    total_bytes += task_file_size
    excerpt_snapshots, total_bytes = _sources._snapshot_source_excerpts(source_excerpt_specs, repo, total_bytes)
    if total_bytes > MAX_TOTAL_CONTEXT_BYTES:
        raise ValueError(f"Inline task and source context exceed {MAX_TOTAL_CONTEXT_BYTES} byte limit ({total_bytes} bytes, task {inputs['task_file'] or 'text'}). Use --evidence-file with Task MCP.")
    raw_evidence = _collect_evidence_snapshots(
        packet_entries,
        options.evidence_files,
        max_file_bytes=max_entry_bytes,
        enforce_inline_total=artifact_staging is None,
        project_repo=repo,
    )
    paged = paged_evidence or (lambda _: config["mode"] == "task-mcp")
    context: dict[str, Any] = {
        "goal": config["goal"],
        "task_text": inputs["task_text"],
        "task_file": task_file_snapshot,
        "context_files": [_context_file(repo, source) for source in inputs["context_files"]],
        "extra": inputs["extra"],
    }
    if "problem_brief" in inputs:
        context["problem_brief"] = deepcopy(inputs["problem_brief"])
    if "acceptance_checklist" in inputs:
        context["acceptance_checklist"] = deepcopy(inputs["acceptance_checklist"])
    if excerpt_snapshots:
        context["source_excerpts"] = excerpt_snapshots
    raw_ws = config.get("workspace_dir")
    ws_path = Path(raw_ws) if isinstance(raw_ws, str) and raw_ws else None
    _sources._apply_fs_sensitivity(context, repo, inputs, options.evidence_files, workspace_dir=ws_path)
    if packet_meta is not None:
        if options.evidence_files:
            packet_meta["operator_evidence"] = [[item["name"], item["sha256"]] for item in raw_evidence[len(packet_entries):]]
        if "repo_view" in inputs:
            paths = inputs["repo_view"].get("paths")
            packet_meta["repo_view_paths"] = "all" if paths is None else sorted(set(paths))
        context["review_packet"] = packet_meta
    return FrozenInputs(context, raw_evidence, base_files, bool(source_excerpt_specs), artifact_staging, paged, total_bytes)
