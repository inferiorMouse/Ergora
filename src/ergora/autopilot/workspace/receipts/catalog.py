"""Audience-specific, sealed experiment inventories for one Task MCP grant.

The host supplies each manifest's run_id, round, ordinal, grant_root,
block_table_dir and members keyed by drop-relative name. A member pairs
a sealed local handle with the host's producer assignment and clipping
metadata. Never derive that assignment from a file's contents or handle
provenance. Project before generating indexes, prompts or grants.

The catalog packs only projected manifest metadata, keyed by experiment.
Each manifest digest addresses its canonical JSON in artifact_blobs. The
caller seals the whole catalog for the leaf. Resolving a URI opens no
artifact and reading a slice authenticates only the requested blocks.
"""

import re
from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path

from ergora.evidence import experiments
from ergora.evidence.experiments import (
    PROVENANCE_HOST_OBSERVATION,
    PROVENANCE_WRITER_COMMENTARY,
    PROVENANCE_WRITER_SUBMISSION,
    authorized_catalog_files,
    list_catalog_path,
    resolve_catalog_uri,
)
from ergora.identity import RUN_ID_RE, canonical_sha256
from ergora.storage.assets import relative_path

__all__ = [
    "PROVENANCE_HOST_OBSERVATION", "PROVENANCE_WRITER_COMMENTARY", "PROVENANCE_WRITER_SUBMISSION",
    "authorized_catalog_files", "build_experiment_catalog", "classify_evidence_completeness", "classify_provenance",
    "list_catalog_path", "project_experiment_manifest", "resolve_catalog_uri",
]


def classify_provenance(name: str, *, producer: str) -> str:
    """Only the host capture or independent collector can originate an observation."""
    path = relative_path(name, "Experiment member")
    if producer in ("host", "independent_collector"):
        return PROVENANCE_HOST_OBSERVATION
    if producer != "writer":
        raise ValueError("Unknown experiment producer")
    if len(path.parts) > 1 and path.parts[0] == "notes":
        return PROVENANCE_WRITER_COMMENTARY
    return PROVENANCE_WRITER_SUBMISSION


def _clipped(member: dict, size: int) -> bool:
    clipped = member.get("clipped", False)
    original = member.get("original_size_bytes", size)
    if type(clipped) is not bool or type(original) is not int or original < size:
        raise ValueError("Invalid experiment member clipping metadata")
    return clipped or original > size


def submission_inventory_item(opaque_id: str, detected: str | None, media_type: str, size_bytes: int) -> dict:
    """Public inventory contains no path, hash of the contents, tier or preview."""
    if not isinstance(detected, str) or detected not in experiments.FORMATS:
        detected = "text" if media_type.startswith("text/") else "binary"
    return {"opaque_id": opaque_id, "detected_format": detected, "size_bytes": size_bytes}


def _supplemental_handle(handle: dict, detected_format: str) -> dict:
    # Keep the exact immutable locator, content and block layout. Descriptive
    # fields can contain arbitrary writer prose, even on sealed artifacts.
    run_id = handle["provenance"].get("run_id")
    provenance = {"run_id": run_id} if isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id) else {}
    media = "text/plain" if handle["media_type"].startswith("text/") else "application/octet-stream"
    return {**handle, "media_type": media, "format_hint": detected_format, "provenance": provenance}


def requested_ids(audience: str, requested_opaque_ids: Iterable[str]) -> set[str]:
    if audience not in (*experiments.FULL, experiments.INITIAL, experiments.SUPPLEMENTAL):
        raise ValueError("Unknown experiment audience")
    if isinstance(requested_opaque_ids, str):
        raise ValueError("Expected a collection of requested opaque IDs")
    ids = set()
    for item in requested_opaque_ids:
        if not isinstance(item, str) or not re.fullmatch("[a-f0-9]{64}", item):
            raise ValueError("Invalid requested opaque ID")
        ids.add(item)
    if ids and audience != experiments.SUPPLEMENTAL:
        raise ValueError("Only supplemental reviewers may request frozen submissions")
    return ids


def _project(manifest: dict, audience: str, requests: set[str], origins: dict[Path, str], *, previews: bool) -> dict:
    experiments.experiment_location(manifest)
    root, _ = experiments.roots(manifest)
    source = manifest.get("members")
    if not isinstance(source, dict) or any(not isinstance(name, str) for name in source):
        raise ValueError("Experiment requires members by relative path")
    members = {}
    inventory = []
    frozen = canonical_sha256(manifest) if audience not in experiments.FULL else None
    for name, entry in sorted(source.items()):
        handle = experiments.sealed_handle(entry)
        provenance = classify_provenance(name, producer=entry.get("producer", "writer"))
        # Classify hidden members too. A later round can reuse a grant root
        # or refer to the same file through a different ancestor directory.
        if origins.setdefault(root / handle["locator"], provenance) != provenance:
            raise ValueError("Conflicting producer assignments for one experiment file")
        clipped = _clipped(entry, handle["size_bytes"])
        projected = {"provenance": provenance, "clipped": clipped}
        visible_name = name
        if audience in experiments.FULL:
            if previews and isinstance(entry.get("preview"), str):
                projected["preview"] = entry["preview"]
        elif provenance == PROVENANCE_WRITER_COMMENTARY:
            continue
        elif provenance == PROVENANCE_WRITER_SUBMISSION:
            opaque_id = canonical_sha256([frozen, name])
            item = submission_inventory_item(opaque_id, entry.get("detected_format", handle.get("format_hint")),
                                             handle["media_type"], handle["size_bytes"])
            if audience == experiments.INITIAL or opaque_id in requests:
                inventory.append(item)
            if opaque_id not in requests:
                continue
            handle = _supplemental_handle(handle, item["detected_format"])
            visible_name = opaque_id
            projected.update(opaque_id=opaque_id, untrusted_writer_submission=True)
        if visible_name in members:
            raise ValueError("Ambiguous experiment member name")
        members[visible_name] = {**projected, "handle": deepcopy(handle)}
    if any(parent.as_posix() in members for name in members for parent in Path(name).parents):
        raise ValueError("An experiment file cannot also be a directory")
    identity = {k: manifest[k] for k in ("run_id", "round", "ordinal", "grant_root", "block_table_dir")}
    return {**identity, "audience": audience, "members": members,
            "opaque_inventory": sorted(inventory, key=lambda row: row["opaque_id"])}


def _check_requests(requests: set[str], projections: Iterable[dict]) -> None:
    available = {item["opaque_id"] for projected in projections for item in projected["opaque_inventory"]}
    if requests - available:
        raise ValueError("Requested opaque ID is absent from the frozen submission inventory")


def project_experiment_manifest(manifest: dict, *, audience: str, requested_opaque_ids: Iterable[str] = ()) -> dict:
    """Expose only the selected audience's members. Supplemental IDs come from the initial verdict."""
    requests = requested_ids(audience, requested_opaque_ids)
    projected = _project(manifest, audience, requests, {}, previews=True)
    _check_requests(requests, [projected])
    return projected


def build_experiment_catalog(manifests: Iterable[dict], *, audience: str, requested_opaque_ids: Iterable[str] = ()) -> dict:
    """Pack one leaf's projected manifests, rejecting mixed runs and ambiguous slots."""
    requests = requested_ids(audience, requested_opaque_ids)
    packed = {}
    origins = {}
    run_id = None
    for manifest in manifests:
        location = experiments.experiment_location(manifest)
        if location in packed or (run_id is not None and run_id != manifest["run_id"]):
            raise ValueError("Duplicate experiment or mixed runs in catalog")
        run_id = manifest["run_id"]
        projected = _project(manifest, audience, requests, origins, previews=False)
        packed[location] = {"manifest_sha256": canonical_sha256(projected), "manifest": projected}
    _check_requests(requests, (item["manifest"] for item in packed.values()))
    return {"kind": experiments.KIND, "audience": audience, "run_id": run_id, "experiments": dict(sorted(packed.items()))}


def classify_evidence_completeness(manifest: dict, *, required_members: Iterable[str]) -> dict:
    """Compare the original capture with admission's required promotion evidence, independent of preview budgets."""
    if isinstance(required_members, str):
        raise ValueError("Expected a collection of required evidence names")
    required = set(required_members)
    missing = required.difference(manifest["members"])
    clipped_required = []
    diagnostic_clipped = False
    for name, member in manifest["members"].items():
        handle = experiments.sealed_handle(member)
        clipped = _clipped(member, handle["size_bytes"])
        if name in required:
            provenance = classify_provenance(name, producer=member.get("producer", "writer"))
            if not handle["size_bytes"] or provenance != PROVENANCE_HOST_OBSERVATION:
                missing.add(name)
            elif clipped:
                clipped_required.append(name)
        elif clipped:
            diagnostic_clipped = True
    return {"diagnostic_clipped": diagnostic_clipped, "promotion_complete": not missing and not clipped_required,
            "missing_required": sorted(missing), "clipped_required": sorted(clipped_required)}
