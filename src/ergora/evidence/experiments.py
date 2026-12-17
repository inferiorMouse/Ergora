"""Authenticated experiment metadata shared by Task MCP, offline replay and filesystem grants."""

import re
import stat
from copy import deepcopy
from io import BytesIO
from pathlib import Path

from ergora.identity import RUN_ID_RE, canonical_sha256
from ergora.storage.artifacts import LocalReadOnlyArtifactStore, validated_handles
from ergora.storage.assets import MAX_TREE_BYTES, check_input_path, parse_json, relative_path

PROVENANCE_HOST_OBSERVATION = "host_observation"
PROVENANCE_WRITER_SUBMISSION = "writer_submission"
PROVENANCE_WRITER_COMMENTARY = "writer_commentary"

FULL = ("writer", "operator")
INITIAL = "blind_initial_reviewer"
SUPPLEMENTAL = "supplemental_reviewer"
KIND = "experiment_evidence_catalog"
FORMATS = {"text", "log", "markdown", "json", "jsonl", "csv", "tsv", "parquet", "sqlite", "binary", "trace"}


def experiment_location(manifest: dict) -> str:
    number, ordinal = manifest.get("round"), manifest.get("ordinal")
    run_id = manifest.get("run_id")
    if (not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id)
            or type(number) is not int or number < 1 or type(ordinal) is not int or ordinal < 1):
        raise ValueError("Experiment requires a run ID and positive round and ordinal")
    return f"r{number}/m{ordinal}"


def roots(manifest: dict) -> tuple[Path, Path]:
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


def sealed_handle(member: dict) -> dict:
    if not isinstance(member, dict) or not isinstance(member.get("handle"), dict):
        raise ValueError("Experiment member requires a sealed artifact handle")
    handle = member["handle"]
    # An embedded index would silently grant another file without a producer assignment.
    if len(validated_handles(handle)) != 1 or handle["sealed_readonly"] is not True:
        raise ValueError("Each experiment member must be one sealed read-only artifact")
    return handle


def _manifest(catalog: dict, location: str) -> dict:
    item = catalog["experiments"].get(location)
    if item is None:
        raise ValueError("Unknown experiment")
    manifest = item["manifest"]
    if (canonical_sha256(manifest) != item["manifest_sha256"] or experiment_location(manifest) != location
            or catalog["run_id"] != manifest["run_id"] or catalog["audience"] != manifest["audience"]):
        raise ValueError("Experiment differs from its sealed catalog binding")
    return manifest


def _check_projection(manifest: dict) -> None:
    """Validate the projected metadata before using any of its locators as grants."""
    audience = manifest["audience"]
    if audience not in (*FULL, INITIAL, SUPPLEMENTAL):
        raise ValueError("Unknown experiment audience")
    inventory = {}
    for row in manifest["opaque_inventory"]:
        opaque = row["opaque_id"]
        if (row.keys() != {"opaque_id", "detected_format", "size_bytes"}
                or not re.fullmatch("[0-9a-f]{64}", opaque) or opaque in inventory
                or row["detected_format"] not in FORMATS
                or type(row["size_bytes"]) is not int or row["size_bytes"] < 0):
            raise ValueError("Invalid experiment inventory")
        inventory[opaque] = row
    for name, member in manifest["members"].items():
        relative_path(name, "Experiment member")
        handle = sealed_handle(member)
        origin = member["provenance"]
        if (origin not in (PROVENANCE_HOST_OBSERVATION, PROVENANCE_WRITER_COMMENTARY, PROVENANCE_WRITER_SUBMISSION)
                or type(member["clipped"]) is not bool):
            raise ValueError("Invalid experiment member")
        if audience in FULL or origin == PROVENANCE_HOST_OBSERVATION:
            continue
        if (audience != SUPPLEMENTAL or origin != PROVENANCE_WRITER_SUBMISSION
                or member.get("untrusted_writer_submission") is not True or member.get("opaque_id") != name
                or name not in inventory or inventory[name]["size_bytes"] != handle["size_bytes"]):
            raise ValueError("Unauthorized experiment member")
    if audience == SUPPLEMENTAL and inventory.keys() - manifest["members"].keys():
        raise ValueError("Supplemental inventory exceeds requested members")


def load_catalog(descriptor: dict) -> dict:
    """Open only the host's sealed experiments descriptor. Never infer grants from arbitrary JSON files."""
    handle = sealed_handle(descriptor)
    root, tables = roots(descriptor)
    if handle["size_bytes"] > MAX_TREE_BYTES:
        raise ValueError("Experiment catalog exceeds metadata capacity")
    data = BytesIO()
    LocalReadOnlyArtifactStore().copy_verified(handle, data, grant_root=root, block_table_dir=tables)
    try:
        catalog = parse_json(data.getvalue().decode(), "Experiment catalog", finite=True, bounded=True)
        if (not isinstance(catalog, dict) or catalog.get("kind") != KIND
                or not isinstance(catalog.get("experiments"), dict) or not catalog["experiments"]):
            raise ValueError("Invalid experiment catalog")
        for key in catalog["experiments"]:
            manifest = _manifest(catalog, key)
            roots(manifest)
            _check_projection(manifest)
    except (KeyError, AttributeError, RecursionError, TypeError) as error:
        raise ValueError("Invalid experiment catalog") from error
    return catalog


def _parts(catalog: dict, uri: str) -> tuple[str, ...]:
    parts = relative_path(uri, "Experiment URI").parts
    if catalog.get("kind") != KIND or parts[0] != "experiments":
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
            root, tables = roots(manifest)
            return {**_file_info(uri, member), "handle": deepcopy(sealed_handle(member)),
                    "grant_root": str(root), "block_table_dir": str(tables)}
    result = {"kind": "directory", "uri": uri, "entries": list_catalog_path(catalog, uri)}
    if len(parts) == 2:
        manifest = catalog["experiments"]["/".join(parts)]["manifest"]
        result["opaque_inventory"] = deepcopy(manifest["opaque_inventory"])
    return result


def authorized_catalog_files(catalog: dict) -> list[Path]:
    """Expand an authenticated leaf catalog to exact files and their authenticated block tables."""
    if catalog.get("kind") != KIND:
        raise ValueError("Unknown experiment catalog")
    store = LocalReadOnlyArtifactStore()
    files = set()
    for location in catalog["experiments"]:
        manifest = _manifest(catalog, location)
        _check_projection(manifest)
        root, tables = roots(manifest)
        for member in manifest["members"].values():
            handle = sealed_handle(member)
            for parent, name in ((root, handle["locator"]), (tables, handle["sha256"] + ".blocks")):
                path = check_input_path(parent / name, parent)
                details = path.lstat()
                if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
                    raise ValueError("Experiment grants require ordinary files without links")
                files.add(path)
            store.verify(handle, grant_root=root, block_table_dir=tables)
    return sorted(files)
