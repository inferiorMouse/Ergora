"""Register and authenticate bounded external inputs and upstream artifact grants."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import ergora.agents.mcp.resources as mcp_resources
import ergora.evidence.experiments as experiments
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import evidence
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.definitions import workflows as workflow_definitions
from ergora.identity import sha256
from ergora.improvement import shared_cases
from ergora.review import ledger
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.assets import read_regular_bytes, write_atomic_bytes

MAX_SPILLED_EVIDENCE_BYTES = 16 * 1024 * 1024
MAX_SPILLED_EVIDENCE_FILES = 64
MAX_SPILLED_UPSTREAM_BYTES = 16 * 1024 * 1024
MAX_EXTERNAL_ARTIFACTS = mcp_resources.MAX_EXTERNAL_ARTIFACTS
_UPSTREAM_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def spilled_context(context: dict, leaf: dict | None = None) -> list[dict]:
    items = [item for item in context.get("context_files", []) if "handle" in item]
    if not items or leaf is None:
        return items
    scopes = leaf["permissions"]["read"]
    return [item for item in items if any(
        (PurePosixPath("workspace") / item["source"]).is_relative_to(scope) for scope in scopes)]


def spilled_evidence(context: dict) -> list[dict]:
    raw = context.get("spilled_evidence")
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_SPILLED_EVIDENCE_FILES:
        raise ValueError("Spilled evidence list is malformed or exceeds capacity")
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("handle"), dict):
            raise ValueError("Spilled evidence entry must contain a handle object")
    return raw


def _verify_spilled_evidence_grants(
    directory: Path, context: dict, tables: Path, *, verify: bool,
) -> dict[str, dict[str, Any]]:
    ev_root = directory / "artifacts/evidence"
    resources: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    for index, item in enumerate(spilled_evidence(context)):
        handle = item["handle"]
        locator = f"{index:04d}"
        size = item.get("size")
        if (
            item.get("uri") != f"evidence/{locator}"
            or type(size) is not int
            or not 0 < size <= MAX_SPILLED_EVIDENCE_BYTES
            or handle.get("locator") != locator
            or handle.get("provenance") != {"name": item.get("name")}
            or handle.get("sha256") != item.get("sha256")
            or handle.get("size_bytes") != size
            or handle.get("sealed_readonly") is not True
        ):
            raise ValueError("Spilled evidence artifact differs from its frozen source")
        total_bytes += size
        if total_bytes > MAX_SPILLED_EVIDENCE_BYTES:
            raise ValueError("Spilled evidence exceeds maximum total byte limit")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=ev_root, block_table_dir=tables, verify_all_blocks=True)
        resources[item["uri"]] = {"handle": handle, "grant_root": str(ev_root), "block_table_dir": str(tables)}
    return resources


def external_context(directory: Path, context: dict, *, verify: bool = False, leaf: dict | None = None) -> dict:
    root, tables = directory / "artifacts/context", directory / "artifacts/blocks"
    resources = {}
    selected = spilled_context(context, leaf)
    for index, item in enumerate(context.get("context_files", [])):
        if item not in selected:
            continue
        handle = item["handle"]
        locator = f"{index:04d}"
        if (not isinstance(handle, dict) or item.get("uri") != f"context/{locator}" or handle.get("locator") != locator
                or handle.get("provenance") != {"source": item["source"]} or handle.get("sealed_readonly") is not True):
            raise ValueError("Context artifact differs from its frozen source")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=root, block_table_dir=tables, verify_all_blocks=True)
        resources[item["uri"]] = {"handle": handle, "grant_root": str(root), "block_table_dir": str(tables)}
    resources.update(_verify_spilled_evidence_grants(directory, context, tables, verify=verify))
    history = directory / "artifacts/review-history"
    for owner, handle in ledger.history_artifacts(context).items():
        if leaf is not None and owner != leaf["path"]:
            continue
        if handle.get("sealed_readonly") is not True or handle.get("locator") != f"{handle.get('sha256')}.json":
            raise ValueError("Invalid reviewer history artifact")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=history, block_table_dir=tables, verify_all_blocks=True)
        if leaf is not None:
            resources[f"review-history/{handle['locator']}"] = {
                "handle": handle, "grant_root": str(history), "block_table_dir": str(tables),
            }
    return resources


def freeze_sibling(directory: Path, library: Path, pointer: dict) -> dict:
    """Seal the exact published Markdown without granting access to the library."""
    digest = pointer["sha256"]
    case = shared_cases.show(library, pointer["case_id"], revision=pointer["revision"], sha256=digest)
    if case["record"]["status"] != "verified":
        raise ValueError("Only verified shared cases may be frozen")
    root = directory / "artifacts/shared-cases"
    uri = shared_cases.sibling_resource_uri(pointer)
    name = digest + ".md"
    evidence._publish_evidence_bytes(root, name, case["markdown"].encode())
    handle = LocalReadOnlyArtifactStore().register(
        root, name, block_table_dir=root.parent / "blocks", media_type="text/markdown; charset=utf-8",
        provenance={"uri": uri}, sealed_readonly=True,
    )
    if handle["sha256"] != digest:
        raise ValueError("Shared case changed before sealing")
    return {**pointer, "uri": uri, "handle": handle}


def sibling_pointers(run: dict, node: dict, attempt_run_id: str | None = None) -> list[dict]:
    """Resolve both the prompt and grants from the same dispatch snapshot."""
    if attempt_run_id is None and node.get("status") in ("dispatched", "completed"):
        attempt_run_id = node.get("last_run_id")
    pointers = node.get("sibling_pointers", [])
    if attempt_run_id is not None:
        dispatched = run.get("dispatched_siblings_by_attempt", {})
        if not isinstance(dispatched, dict):
            raise ValueError("Invalid dispatched sibling pointers")
        if attempt_run_id in dispatched:
            pointers = dispatched[attempt_run_id]
        elif node.get("last_run_id") != attempt_run_id or node.get("status") not in ("dispatched", "completed"):
            # A legacy reservation may have only its own node snapshot, including after completion.
            pointers = []
    if not isinstance(pointers, list) or not all(isinstance(item, dict) for item in pointers):
        raise ValueError("Invalid dispatched sibling pointers")
    return pointers


def sibling_grants(directory: Path, pointers: Sequence[object]) -> dict:
    root, tables = directory / "artifacts/shared-cases", directory / "artifacts/blocks"
    grants = {}
    seen = set()
    for pointer in pointers:
        if not isinstance(pointer, dict) or not sha256(pointer.get("sha256")):
            raise ValueError("Invalid shared case pointer or digest")
        uri = shared_cases.sibling_resource_uri(pointer)
        if uri in seen:
            raise ValueError("Duplicate shared case URI")
        seen.add(uri)
        if "handle" not in pointer:
            continue
        handle = experiments.sealed_handle(pointer)
        if (pointer.get("uri") != uri or handle["provenance"] != {"uri": uri}
                or handle["media_type"] != "text/markdown; charset=utf-8"
                or handle["sha256"] != pointer["sha256"] or handle["locator"] != pointer["sha256"] + ".md"
                or handle["size_bytes"] > shared_cases.MAX_MARKDOWN_BYTES):
            raise ValueError("Shared case grant differs from its pinned revision")
        LocalReadOnlyArtifactStore().verify(handle, grant_root=root, block_table_dir=tables, verify_all_blocks=True)
        grants[uri] = {"handle": handle, "grant_root": str(root), "block_table_dir": str(tables)}
    return grants


def register_spilled_upstream(run_dir: Path, reference: dict[str, str], response: str) -> dict[str, Any]:
    run_id = reference.get("run_id")
    if not isinstance(run_id, str) or _UPSTREAM_RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError(f"Invalid upstream run ID for spilled response: {run_id!r}")
    raw = response.encode("utf-8")
    size = len(raw)
    if not 0 < size <= MAX_SPILLED_UPSTREAM_BYTES:
        raise ValueError(f"Upstream response size {size} is outside the spilled artifact limit")
    staging = run_dir / "artifacts"
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        staging.chmod(0o700)
    root = staging / "upstream"
    root.mkdir(mode=0o700, exist_ok=True)
    if os.name == "posix":
        root.chmod(0o700)
    locator = f"run-{run_id}.md"
    target = root / locator
    try:
        write_atomic_bytes(target, raw, mode=0o400, exclusive=True)
        target.chmod(0o400)
    except FileExistsError:
        existing = read_regular_bytes(target, max_bytes=MAX_SPILLED_UPSTREAM_BYTES, reject_symlink_ancestors=True)
        if existing != raw or (os.name == "posix" and target.lstat().st_mode & 0o222):
            raise ValueError(f"Spilled upstream artifact {locator} differs from verified response") from None
    provenance = {
        "instance": reference["instance"],
        "run_id": run_id,
        "result_sha256": reference["result_sha256"],
    }
    handle = LocalReadOnlyArtifactStore().register(
        root,
        locator,
        block_table_dir=staging / "blocks",
        media_type="text/markdown; charset=utf-8",
        format_hint="markdown",
        provenance=provenance,
        sealed_readonly=True,
    )
    return {
        **provenance,
        "uri": f"upstream/{locator}",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": size,
        "handle": handle,
    }


def _check_spilled_upstream_item(item: Any, seen: set[str]) -> tuple[str, int, dict[str, Any]]:
    if not isinstance(item, dict) or not isinstance(item.get("handle"), dict):
        raise ValueError("Spilled upstream entry must contain a handle object")
    instance, run_id, result_sha = item.get("instance"), item.get("run_id"), item.get("result_sha256")
    size, handle = item.get("size"), item["handle"]
    if not isinstance(instance, str) or instance in seen or not isinstance(run_id, str) or _UPSTREAM_RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("Spilled upstream artifact has duplicate or invalid producer identity")
    seen.add(instance)
    locator = f"run-{run_id}.md"
    uri = f"upstream/{locator}"
    provenance = {"instance": instance, "run_id": run_id, "result_sha256": result_sha}
    if (
        item.get("uri") != uri or type(size) is not int or not 0 < size <= MAX_SPILLED_UPSTREAM_BYTES
        or handle.get("locator") != locator or handle.get("provenance") != provenance
        or handle.get("sha256") != item.get("sha256") or handle.get("size_bytes") != size
        or handle.get("sealed_readonly") is not True
        or handle.get("media_type") != "text/markdown; charset=utf-8"
        or handle.get("format_hint") != "markdown"
    ):
        raise ValueError("Spilled upstream artifact differs from its verified producer")
    return uri, size, handle


def verify_spilled_upstream_grants(
    directory: Path, entries: list[dict[str, Any]] | None, *, verify: bool = False,
) -> dict[str, dict[str, Any]]:
    if not entries:
        return {}
    if not isinstance(entries, list) or len(entries) > MAX_EXTERNAL_ARTIFACTS:
        raise ValueError("Spilled upstream list is malformed or exceeds capacity")
    up_root, tables = directory / "artifacts/upstream", directory / "artifacts/blocks"
    resources: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    total_bytes = 0
    for item in entries:
        uri, size, handle = _check_spilled_upstream_item(item, seen)
        if uri in resources:
            raise ValueError("Spilled upstream artifact has duplicate producer URI")
        total_bytes += size
        if total_bytes > MAX_SPILLED_UPSTREAM_BYTES:
            raise ValueError("Spilled upstream artifacts exceed maximum total byte limit")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=up_root, block_table_dir=tables, verify_all_blocks=True)
        resources[uri] = {"handle": handle, "grant_root": str(up_root), "block_table_dir": str(tables)}
    return resources


def verify_workspace_artifact_grants(
    directory: Path, entries: list[dict[str, Any]] | None, *, receipts: dict,
    audience: str = experiments.REVIEWER,
) -> dict[str, dict[str, Any]]:
    if not entries:
        return {}
    if not isinstance(entries, list) or len(entries) > MAX_EXTERNAL_ARTIFACTS:
        raise ValueError("Workspace artifact list is malformed or exceeds capacity")
    ws_root, tables = directory / "artifacts/workspace", directory / "artifacts/blocks"
    resources: dict[str, dict[str, Any]] = {}
    seen_uris: set[str] = set()
    total_bytes = 0
    for item in entries:
        uri, size, handle = workflow_definitions.validate_workspace_artifact_entry(item, seen_uris=seen_uris)
        if size > ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES or handle.get("size_bytes", 0) > ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES:
            raise ValueError("Workspace artifact exceeds maximum individual byte limit")
        total_bytes += size
        if total_bytes > MAX_SPILLED_UPSTREAM_BYTES:
            raise ValueError("Workspace artifacts exceed maximum total byte limit")
        members = {}
        receipt, artifact = ws_seal.load_verified_round_capture(
            directory, instance=item["instance"], agent_run_id=item["run_id"], expected_round=item["round"], members=members,
            audience=audience,
        )
        if artifact != item:
            raise ValueError(f"Workspace artifact {uri} differs from sealed host capture")
        receipts[uri] = receipt
        resources[uri] = {"handle": handle, "grant_root": str(ws_root), "block_table_dir": str(tables)}
        for member in members.values():
            total_bytes += member["size_bytes"]
            if total_bytes > MAX_SPILLED_UPSTREAM_BYTES:
                raise ValueError("Workspace artifacts exceed maximum total byte limit")
            resources["workspace/" + member["locator"]] = {**resources[uri], "handle": member}
    return resources
