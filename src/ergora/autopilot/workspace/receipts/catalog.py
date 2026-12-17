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

import stat
from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path

from ergora.autopilot.policy._types import RUN_ID_RE
from ergora.identity import canonical_sha256
from ergora.storage.artifacts import LocalReadOnlyArtifactStore, validated_handles
from ergora.storage.assets import check_input_path, relative_path

PROVENANCE_HOST_OBSERVATION = "host_observation"
PROVENANCE_WRITER_SUBMISSION = "writer_submission"
PROVENANCE_WRITER_COMMENTARY = "writer_commentary"

_FULL = ("writer", "operator")
_INITIAL = "blind_initial_reviewer"
_SUPPLEMENTAL = "supplemental_reviewer"
_KIND = "experiment_evidence_catalog"
_FORMATS = {"text", "log", "markdown", "json", "jsonl", "csv", "tsv", "parquet", "sqlite", "binary", "trace"}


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


def _location(manifest: dict) -> str:
    number, ordinal = manifest.get("round"), manifest.get("ordinal")
    run_id = manifest.get("run_id")
    if (not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id)
            or type(number) is not int or number < 1 or type(ordinal) is not int or ordinal < 1):
        raise ValueError("Experiment requires a run ID and positive round and ordinal")
    return f"r{number}/m{ordinal}"


def _roots(manifest: dict) -> tuple[Path, Path]:
    paths = []
    for key in ("grant_root", "block_table_dir"):
        raw = manifest.get(key)
        if not isinstance(raw, str) or "\0" in raw:
            raise ValueError("Experiment requires absolute grant and block table directories")
        path = Path(raw)
        # POSIX Path keeps the double-slash anchor distinct even on hosts
        # where both spellings address the very same files.
        if not path.is_absolute() or path.anchor == "//" or ".." in path.parts:
            raise ValueError("Experiment requires unambiguous absolute directories")
        paths.append(path)
    return paths[0], paths[1]


def _sealed_handle(member: dict) -> dict:
    if not isinstance(member, dict) or not isinstance(member.get("handle"), dict):
        raise ValueError("Experiment member requires a sealed artifact handle")
    handle = member["handle"]
    # An embedded index would silently grant another file without a producer assignment.
    if len(validated_handles(handle)) != 1 or handle["sealed_readonly"] is not True:
        raise ValueError("Each experiment member must be one sealed read-only artifact")
    return handle


def _clipped(member: dict, size: int) -> bool:
    clipped = member.get("clipped", False)
    original = member.get("original_size_bytes", size)
    if type(clipped) is not bool or type(original) is not int or original < size:
        raise ValueError("Invalid experiment member clipping metadata")
    return clipped or original > size


def _inventory_item(member: dict, handle: dict, opaque_id: str) -> dict:
    detected = member.get("detected_format", handle.get("format_hint"))
    if not isinstance(detected, str) or detected not in _FORMATS:
        detected = "text" if handle["media_type"].startswith("text/") else "binary"
    return {"opaque_id": opaque_id, "detected_format": detected, "size_bytes": handle["size_bytes"], "available": True}


def _supplemental_handle(handle: dict, detected_format: str) -> dict:
    # Keep the exact immutable locator, content and block layout. Descriptive
    # fields can contain arbitrary writer prose, even on sealed artifacts.
    run_id = handle["provenance"].get("run_id")
    provenance = {"run_id": run_id} if isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id) else {}
    media = "text/plain" if handle["media_type"].startswith("text/") else "application/octet-stream"
    return {**handle, "media_type": media, "format_hint": detected_format, "provenance": provenance}


def _requests(audience: str, requested_opaque_ids: Iterable[str]) -> set[str]:
    if audience not in (*_FULL, _INITIAL, _SUPPLEMENTAL):
        raise ValueError("Unknown experiment audience")
    if isinstance(requested_opaque_ids, str):
        raise ValueError("Expected a collection of requested opaque IDs")
    ids = set(requested_opaque_ids)
    if ids and audience != _SUPPLEMENTAL:
        raise ValueError("Only supplemental reviewers may request frozen submissions")
    return ids


def _project(manifest: dict, audience: str, requests: set[str], origins: dict[Path, str], *, previews: bool) -> dict:
    _location(manifest)
    root, _ = _roots(manifest)
    source = manifest.get("members")
    if not isinstance(source, dict) or any(not isinstance(name, str) for name in source):
        raise ValueError("Experiment requires members by relative path")
    members = {}
    inventory = []
    frozen = canonical_sha256(manifest) if audience not in _FULL else None
    for name, entry in sorted(source.items()):
        handle = _sealed_handle(entry)
        provenance = classify_provenance(name, producer=entry.get("producer", "writer"))
        # Classify hidden members too. A later round can reuse a grant root
        # or refer to the same file through a different ancestor directory.
        if origins.setdefault(root / handle["locator"], provenance) != provenance:
            raise ValueError("Conflicting producer assignments for one experiment file")
        clipped = _clipped(entry, handle["size_bytes"])
        projected = {"provenance": provenance, "clipped": clipped}
        visible_name = name
        if audience in _FULL:
            if previews and isinstance(entry.get("preview"), str):
                projected["preview"] = entry["preview"]
        elif provenance == PROVENANCE_WRITER_COMMENTARY:
            continue
        elif provenance == PROVENANCE_WRITER_SUBMISSION:
            opaque_id = canonical_sha256([frozen, name])
            item = _inventory_item(entry, handle, opaque_id)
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
    requests = _requests(audience, requested_opaque_ids)
    projected = _project(manifest, audience, requests, {}, previews=True)
    _check_requests(requests, [projected])
    return projected


def build_experiment_catalog(manifests: Iterable[dict], *, audience: str, requested_opaque_ids: Iterable[str] = ()) -> dict:
    """Pack one leaf's projected manifests, rejecting mixed runs and ambiguous slots."""
    requests = _requests(audience, requested_opaque_ids)
    experiments = {}
    origins = {}
    run_id = None
    for manifest in manifests:
        location = _location(manifest)
        if location in experiments or (run_id is not None and run_id != manifest["run_id"]):
            raise ValueError("Duplicate experiment or mixed runs in catalog")
        run_id = manifest["run_id"]
        projected = _project(manifest, audience, requests, origins, previews=False)
        experiments[location] = {"manifest_sha256": canonical_sha256(projected), "manifest": projected}
    _check_requests(requests, (item["manifest"] for item in experiments.values()))
    return {"kind": _KIND, "audience": audience, "run_id": run_id, "experiments": dict(sorted(experiments.items()))}


def _manifest(catalog: dict, location: str) -> dict:
    item = catalog["experiments"].get(location)
    if item is None:
        raise ValueError("Unknown experiment")
    manifest = item["manifest"]
    if (canonical_sha256(manifest) != item["manifest_sha256"] or _location(manifest) != location
            or catalog["run_id"] != manifest["run_id"] or catalog["audience"] != manifest["audience"]):
        raise ValueError("Experiment differs from its sealed catalog binding")
    return manifest


def _parts(catalog: dict, uri: str) -> tuple[str, ...]:
    parts = relative_path(uri, "Experiment URI").parts
    if catalog.get("kind") != _KIND or parts[0] != "experiments":
        raise ValueError("Unknown experiment catalog or URI")
    return parts[1:]


def _file_info(uri: str, member: dict) -> dict:
    handle = member["handle"]
    info = {"uri": uri, "kind": "file", "sha256": handle["sha256"], "size_bytes": handle["size_bytes"],
            "clipped": member["clipped"], "provenance": member["provenance"]}
    if member.get("untrusted_writer_submission"):
        info["untrusted_writer_submission"] = True
    return info


def list_catalog_path(catalog: dict, path: str = "experiments") -> list[dict]:
    """List direct children without exposing grant paths or loading artifact bytes."""
    parts = _parts(catalog, path)
    if len(parts) < 2:
        names = {key.split("/")[len(parts)] for key in catalog["experiments"]
                 if not parts or key.startswith(parts[0] + "/")}
        if parts and not names:
            raise ValueError("Unknown experiment round")
        return [{"kind": "directory", "uri": f"{path}/{name}"} for name in sorted(names, key=lambda n: int(n[1:]))]
    manifest = _manifest(catalog, "/".join(parts[:2]))
    prefix = "/".join(parts[2:]) + "/" if len(parts) > 2 else ""
    children = {}
    for name, member in manifest["members"].items():
        if name.startswith(prefix):
            child, slash, _ = name.removeprefix(prefix).partition("/")
            uri = f"{path}/{child}"
            children[uri] = {"kind": "directory", "uri": uri} if slash else _file_info(uri, member)
    if prefix and not children:
        raise ValueError("Unknown experiment directory")
    return [children[uri] for uri in sorted(children)]


def resolve_catalog_uri(catalog: dict, uri: str) -> dict:
    """Return a virtual directory or the exact descriptor for LocalReadOnlyArtifactStore.read_slice."""
    parts = _parts(catalog, uri)
    if len(parts) > 2:
        manifest = _manifest(catalog, "/".join(parts[:2]))
        member = manifest["members"].get("/".join(parts[2:]))
        if member is not None:
            root, tables = _roots(manifest)
            return {**_file_info(uri, member), "handle": deepcopy(_sealed_handle(member)),
                    "grant_root": str(root), "block_table_dir": str(tables)}
    result = {"kind": "directory", "uri": uri, "entries": list_catalog_path(catalog, uri)}
    if len(parts) == 2:
        manifest = catalog["experiments"]["/".join(parts)]["manifest"]
        result["opaque_inventory"] = deepcopy(manifest["opaque_inventory"])
    return result


def authorized_catalog_files(catalog: dict) -> list[Path]:
    """Expand an authenticated leaf catalog to exact files and their authenticated block tables."""
    if catalog.get("kind") != _KIND:
        raise ValueError("Unknown experiment catalog")
    store = LocalReadOnlyArtifactStore()
    files = set()
    for location in catalog["experiments"]:
        manifest = _manifest(catalog, location)
        root, tables = _roots(manifest)
        for member in manifest["members"].values():
            handle = _sealed_handle(member)
            for parent, name in ((root, handle["locator"]), (tables, handle["sha256"] + ".blocks")):
                path = check_input_path(parent / name, parent)
                details = path.lstat()
                if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
                    raise ValueError("Experiment grants require ordinary files without links")
                files.add(path)
            store.verify(handle, grant_root=root, block_table_dir=tables)
    return sorted(files)


def classify_evidence_completeness(manifest: dict, *, required_members: Iterable[str]) -> dict:
    """Compare the original capture with admission's required promotion evidence, independent of preview budgets."""
    if isinstance(required_members, str):
        raise ValueError("Expected a collection of required evidence names")
    required = set(required_members)
    missing = required.difference(manifest["members"])
    clipped_required = []
    diagnostic_clipped = False
    for name, member in manifest["members"].items():
        handle = _sealed_handle(member)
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
