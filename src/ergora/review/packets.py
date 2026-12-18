"""State-free local source review material; never formal candidate approval."""

import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import NotRequired, TypedDict, Unpack

from ergora._paths import DATA_ROOT
from ergora.configuration import validation as contracts
from ergora.definitions.bundles import parse_json, relative_path
from ergora.identity import canonical_sha256
from ergora.review import hygiene
from ergora.storage.assets import is_link, publish_directory, read_regular_bytes, write_atomic_bytes
from ergora.storage.git import GitMaterials, GitMaterialSizeError, text_blob

MAX_PACKET_BYTES = 10_000_000
DEFAULT_REVIEW_MAX_SOURCE_BYTES = 5_000_000
_SCHEMA = json.loads((DATA_ROOT / "schemas/local-review-packet.json").read_text(encoding="utf-8"))
_COVERAGE = {"changed_sources": "complete", "context": "explicit-files-only",
             "instructions": "ancestor-AGENTS.md", "checks": "operator-supplied-unverified",
             "execution_authorized": False, "platform_approval": False}


def _document(path: Path, remaining_bytes: int) -> tuple[dict, int]:
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Review document requires an ordinary file: " + str(path))
    with path.open("rb") as stream:
        raw = stream.read(remaining_bytes + 1)
    if b"\0" in raw:
        raise ValueError(f"Review document contains binary content: {path}")
    if len(raw) > remaining_bytes:
        raise ValueError(f"Review document exceeds remaining packet byte budget: {path}. {_SPLIT_HINT}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"Review document is not valid UTF-8: {path}") from error
    return {"name": path.name, "sha256": hashlib.sha256(raw).hexdigest(), "text": text}, len(raw)


def _instructions(paths: set[str]) -> set[str]:
    names = {"AGENTS.md"}
    for name in paths:
        names.update((parent / "AGENTS.md").as_posix() for parent in PurePosixPath(name).parents)
    return names - paths


def _committed_instructions(reader: GitMaterials, commits: dict[str, str], paths: set[str]) -> set[str]:
    probes = sorted(_instructions(paths))
    found: set[str] = set()
    for start in range(0, len(probes), 128):
        for commit in sorted(set(commits.values())):
            tree = reader.read("ls-tree", "-z", commit, "--", *probes[start:start + 128])
            for entry in tree.split(b"\0"):
                if not entry:
                    continue
                metadata, raw_path = entry.split(b"\t", 1)
                path = raw_path.decode("utf-8")
                if metadata.startswith(b"120000 "):
                    continue
                if not metadata.startswith((b"100644 ", b"100755 ")):
                    raise ValueError("Review source must be an ordinary Git file: " + path)
                found.add(path)
    return found


def _read_scope(reader: GitMaterials, commits: dict[str, str], selected: set[str]) -> dict:
    if len(selected) > 500:
        raise ValueError(f"Review scope exceeds 500 selected paths. {_SPLIT_HINT}")
    for path in selected:
        relative_path(path, "Review source")
    instructions = _committed_instructions(reader, commits, selected)
    scope = sorted(selected | instructions)
    if len(scope) > 500:
        raise ValueError(f"Review scope exceeds 500 selected paths. {_SPLIT_HINT}")
    if not scope:
        empty = {label: dict(commit=commit, files={}) for label, commit in commits.items()}
        return dict(**empty, scope=[], blobs={})
    return reader.repository_sources(commits, scope, exact_files=True)


def _changes(reader: GitMaterials, before: str, after: str, *paths: str) -> list[dict]:
    raw = reader.read("diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--no-ext-diff",
                      "--no-textconv", "--ignore-submodules=none", "--no-relative", before, after, "--", *paths)
    fields, changes = raw.split(b"\0"), []
    selected = {path.encode() for path in paths}
    for index in range(0, len(fields) - 1, 2):
        if selected and fields[index + 1] not in selected:
            continue  # Git also matches descendants when a file becomes a directory.
        old_mode, new_mode, old_oid, new_oid, status = fields[index].decode("ascii").removeprefix(":").split()
        path = fields[index + 1].decode("utf-8")
        relative_path(path, "Review source")
        changes.append({"path": path, "status": status,
            "before": None if old_mode == "000000" else {"mode": old_mode, "git_object": old_oid},
            "after": None if new_mode == "000000" else {"mode": new_mode, "git_object": new_oid}})
    return sorted(changes, key=lambda item: item["path"])


def _check(packet: dict) -> None:
    contracts.validate(packet, _SCHEMA, "Local review packet")
    repository, source = packet["repository"], packet["source"]
    _check_commits(repository, source)
    _check_scope(packet, source)
    _check_inventory(packet, source)
    _check_contents(packet, source)


def _check_commits(repository: dict, source: dict) -> None:
    oid_length = {"sha1": 40, "sha256": 64}[repository["object_format"]]
    by_commit = {}
    for label in ("base", "head", "diff_base"):
        if not re.fullmatch("[0-9a-f]{" + str(oid_length) + "}", repository[label]):
            raise ValueError("Review requires full commit IDs for its object format")
        if source[label]["commit"] != repository[label]:
            raise ValueError("Review source commit differs from its repository identity")
        files = source[label]["files"]
        if by_commit.setdefault(repository[label], files) != files:
            raise ValueError("Review source tables for the same commit differ")
    if repository["comparison"] == "base" and repository["base"] != repository["diff_base"]:
        raise ValueError("Direct review comparison differs from base")


def _check_scope(packet: dict, source: dict) -> None:
    changes, contexts = packet["changes"], packet["context_paths"]
    paths = [item["path"] for item in changes]
    if paths != sorted(set(paths)) or contexts != sorted(set(contexts)):
        raise ValueError("Review paths require a unique sorted inventory")
    selected = set(paths + contexts)
    present = {path for label in ("base", "diff_base", "head") for path in source[label]["files"]}
    scope = sorted(selected | (_instructions(selected) & present))
    if source["scope"] != scope:
        raise ValueError("Review scope differs from changes, context and ancestor instructions")
    for path in scope:
        relative_path(path, "Review source")
    _check_references(source, set(scope))
    for path in contexts:
        if not any(path in source[label]["files"] for label in ("base", "diff_base", "head")):
            raise ValueError("Review context must name an existing exact file, not a directory: " + path)


def _check_references(source: dict, scope: set[str]) -> None:
    referenced = set()
    for label in ("base", "diff_base", "head"):
        for path, file in source[label]["files"].items():
            if path not in scope:
                raise ValueError("Review contains a source outside its declared scope: " + path)
            if file["git_object"] not in source["blobs"]:
                raise ValueError("Review source lacks its complete blob: " + path)
            referenced.add(file["git_object"])
    if referenced != source["blobs"].keys():
        raise ValueError("Review blob inventory differs from source references")


def slice_paths(packet: dict) -> set[str]:
    return {path for paths in packet.get("slice", {}).get("slices", {}).values() for path in paths}


def _check_inventory(packet: dict, source: dict) -> None:
    changes = packet["changes"]
    paths = {item["path"] for item in changes}
    before_files, after_files = source["diff_base"]["files"], source["head"]["files"]
    differences = {path for path in before_files.keys() | after_files.keys()
                   if before_files.get(path) != after_files.get(path)}
    if ("slice" in packet) != (packet["coverage"]["changed_sources"] == "selected-slice"):
        raise ValueError("Review slice coverage mismatch")
    if "slice" in packet:
        meta = packet["slice"]
        if (meta["slices"].get(meta["id"]) != sorted(paths)
                or meta.get("text_diff_sha256", meta["patch_sha256"]) != source["diff_sha256"]
                or packet["slice_sha256"] != canonical_sha256({"repository": packet["repository"], "slice": meta})):
            raise ValueError("Review slice identity, paths or patch mismatch")
        # A changed ancestor instruction or explicit context can belong to a sibling.
        differences -= slice_paths(packet) - paths
    if differences != paths:
        raise ValueError("Review change inventory differs from its selected before/after sources")
    for change in changes:
        for side, label in (("before", "diff_base"), ("after", "head")):
            if change[side] != source[label]["files"].get(change["path"]):
                raise ValueError("Review change differs from its exact source: " + change["path"])
        before, after = change["before"], change["after"]
        status = "A" if before is None else "D" if after is None else "M"
        if change["status"] != status or before == after:
            raise ValueError("Review change has inconsistent status or identical sources: " + change["path"])


def _check_contents(packet: dict, source: dict) -> None:
    total = 0
    for oid, blob in source["blobs"].items():
        content = blob["text"].encode("utf-8")
        actual = hashlib.new(packet["repository"]["object_format"], b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest()
        if actual != oid or text_blob(content) != blob:
            raise ValueError("Review blob content differs from its Git object or SHA256: " + oid)
        total += len(content) + len(f"{oid} blob {len(content)}") + 2
    if total > packet["limits"]["max_source_bytes"]:
        raise ValueError("Review source exceeds its declared input byte limit")
    diff = source["diff"].encode("utf-8")
    if len(diff) > packet["limits"]["max_source_bytes"]:
        raise ValueError("Review diff exceeds its declared input byte limit")
    if hashlib.sha256(diff).hexdigest() != source["diff_sha256"]:
        raise ValueError("Review diff content differs from its SHA256")
    for document in (packet["requirements"], *packet["evidence"]):
        if "\0" in document["text"] or hashlib.sha256(document["text"].encode("utf-8")).hexdigest() != document["sha256"]:
            raise ValueError("Review document content differs from its SHA256: " + document["name"])
    if not packet["requirements"]["text"].strip():
        raise ValueError("Review requirements must contain the original request")


def premise_sha256(packet: dict) -> str:
    """Bind verified documents and context independently of the candidate's diff."""
    source = packet["source"]
    paths = set(packet["context_paths"]) | {p for p in source["scope"] if PurePosixPath(p).name == "AGENTS.md"}
    files = {side: {path: (row["mode"], source["blobs"][row["git_object"]]["sha256"])
                    for path, row in source[side]["files"].items() if path in paths}
             for side in ("base", "diff_base", "head")}
    documents = [(doc["name"], doc["sha256"]) for doc in (packet["requirements"], *packet["evidence"])]
    return canonical_sha256({"comparison": packet["repository"]["comparison"], "coverage": packet["coverage"],
                             **({"slice_sha256": packet["slice_sha256"]} if "slice" in packet else {}),
                             "documents": documents, "context_paths": packet["context_paths"], "files": files})


def slice_binding(repository: dict, plan_sha256: str, slice_id: str, patch_sha256: str) -> dict:
    return {key: repository[key] for key in ("base", "diff_base", "head")} | {
        "plan_sha256": plan_sha256, "slice_id": slice_id, "patch_sha256": patch_sha256}


def result_binding(packet: dict, sha256: str) -> dict:
    meta = packet["slice"]
    return dict(slice_binding(packet["repository"], meta["plan_sha256"], meta["id"], meta["patch_sha256"]),
                packet_sha256=sha256)


def _summary(packet: dict, sha256: str) -> dict:
    return {"packet_sha256": sha256, "repository": packet["repository"], "changes": len(packet["changes"]),
            **({"slice_binding": result_binding(packet, sha256), "preflight": packet["slice"]["preflight"]}
               if "slice" in packet else {}),
            "source_files": {label: len(packet["source"][label]["files"]) for label in ("base", "diff_base", "head")},
            "context_paths": packet["context_paths"], "evidence_documents": len(packet["evidence"]),
            "coverage": packet["coverage"], "test_hygiene": hygiene.analyze_packet(packet)}


_SPLIT_HINT = ("Split the diff with 'ergora run review plan' or index compaction targets "
               "with 'ergora run review compaction-index'.")


def _material_error(error: ValueError | OSError) -> str:
    if not isinstance(error, GitMaterialSizeError):
        return str(error)
    if error.measured_bytes is None:
        return f"{error} {_SPLIT_HINT}" if error.is_lower_bound else str(error)
    if error.measured_bytes > MAX_PACKET_BYTES:
        return f"{error} Complete material exceeds the {MAX_PACKET_BYTES:,}-byte packet ceiling. {_SPLIT_HINT}"
    suggested = max(DEFAULT_REVIEW_MAX_SOURCE_BYTES, error.measured_bytes)
    hint = f" {_SPLIT_HINT}" if error.is_lower_bound else ""
    return f"{error} Retry with --max-source-bytes {suggested}.{hint}"


def resolve_commits(reader: GitMaterials, base: str, head: str) -> tuple[str, str]:
    """Expand only hexadecimal IDs and keep the frozen range independent of movable refs."""
    def expand(value: str) -> str:
        if not re.fullmatch(r"[a-fA-F0-9]{4,64}", value):
            raise ValueError("Review requires commit IDs or unambiguous hexadecimal abbreviations")
        prefix = value.lower()
        resolved = reader.read("rev-parse", "--verify", "--end-of-options", prefix + "^{commit}",
                               reject_stderr=True).decode("ascii").strip()
        if not resolved.startswith(prefix):
            raise ValueError("Git resolved a different object than the supplied commit prefix")
        return resolved

    return expand(base), expand(head)


def encode(packet: dict) -> bytes:
    """Serialize a local review packet with its on-disk byte limit."""
    encoded = (json.dumps(packet, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > MAX_PACKET_BYTES:
        raise ValueError(f"Complete review packet exceeds 10 MB including JSON, diff and documents. {_SPLIT_HINT}")
    return encoded


class Material(TypedDict):
    requirements: Path
    destination: Path
    context_paths: NotRequired[list[str] | None]
    evidence: NotRequired[list[Path] | None]
    max_source_bytes: NotRequired[int]


def check_material(material: Material) -> None:
    if not Material.__required_keys__ <= material.keys() <= Material.__annotations__.keys():
        raise TypeError("Invalid review material arguments")


@dataclass(frozen=True)
class PlannedSlice:
    metadata: dict
    patch: bytes


def _encode_packet(reader: GitMaterials, identity: dict, changes: list[dict], material: Material,
                   requirements: tuple[dict, int], planned: PlannedSlice | None) -> tuple[dict, bytes]:
    request, used = requirements
    commits = {key: identity[key] for key in ("base", "diff_base", "head")}
    contexts = sorted(set(material.get("context_paths") or []))
    selected = {item["path"] for item in changes} | set(contexts)
    try:
        source = _read_scope(reader, commits, selected)
        diff = planned.patch if planned else reader.read("diff", "--no-ext-diff", "--no-textconv", "--find-renames=50%", "-l1000",
            "--no-relative", "--no-color", "--text", "--diff-algorithm=myers", "--no-indent-heuristic", "--unified=3",
            "--src-prefix=a/", "--dst-prefix=b/", "--ignore-submodules=none", "-O", os.devnull,
            commits["diff_base"], commits["head"], "--")
        source["diff"] = diff.decode("utf-8")
        source["diff_sha256"] = hashlib.sha256(diff).hexdigest()
        evidence = material.get("evidence") or []
        if len(evidence) > _SCHEMA["properties"]["evidence"]["maxItems"]:
            raise ValueError("Review packet exceeds its evidence document count limit")
        documents = []
        for path in evidence:
            document, size = _document(path, MAX_PACKET_BYTES - used)
            used += size
            documents.append(document)
        packet = {"schema_version": 1, "kind": "local-source-review", "repository": identity,
            "changes": changes, "context_paths": contexts, "source": source, "requirements": request,
            "evidence": documents, "limits": {"max_source_bytes": reader.max_bytes}, "coverage": dict(_COVERAGE)}
        if planned:
            packet["coverage"]["changed_sources"] = "selected-slice"
            packet["slice"] = planned.metadata
            packet["slice_sha256"] = canonical_sha256({"repository": identity, "slice": planned.metadata})
        _check(packet)
        return packet, encode(packet)
    except (ValueError, OSError) as error:
        detail = _material_error(error)
        if not isinstance(error, GitMaterialSizeError) and len(selected) <= 10:
            detail += " " + json.dumps(sorted(selected), ensure_ascii=False)[:240]
        raise ValueError(f"Review packet not published; no coverage claimed for {len(selected)} selected paths. "
                         + detail) from error


def prepare(repository: Path, *, repository_id: str, base: str, head: str, comparison: str = "merge-base",
            planned: PlannedSlice | None = None, **material: Unpack[Material]) -> dict:
    """Freeze local objects into a new directory without running target code."""
    check_material(material)
    requirements = material["requirements"]
    max_source_bytes = material.get("max_source_bytes", DEFAULT_REVIEW_MAX_SOURCE_BYTES)
    if not 1 <= max_source_bytes <= MAX_PACKET_BYTES:
        raise ValueError("Review max_source_bytes must be between 1 and 10000000")
    try:
        request = _document(requirements, MAX_PACKET_BYTES)
    except FileNotFoundError as error:
        raise ValueError(f"Missing --requirements file {requirements}") from error
    reader = GitMaterials(repository.expanduser().absolute(), max_bytes=max_source_bytes)
    base, head = resolve_commits(reader, base, head)
    object_format, diff_base = reader.resolve_commit_range(base, head, comparison)
    try:
        paths = planned.metadata["slices"][planned.metadata["id"]] if planned else []
        if len(paths) > 500:
            raise ValueError(f"Review scope exceeds 500 selected paths. {_SPLIT_HINT}")
        changes = _changes(reader, diff_base, head, *paths)
    except ValueError as error:
        raise ValueError("Review packet not published; complete change inventory unavailable: " + _material_error(error)) from error
    identity = dict(id=repository_id, object_format=object_format, base=base, head=head,
                    diff_base=diff_base, comparison=comparison)
    packet, encoded = _encode_packet(reader, identity, changes, material, request, planned)
    destination = material["destination"].expanduser().absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".review-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "packet"
        staged.mkdir()
        (staged / "packet.json").write_bytes(encoded)
        publish_directory(staged, destination)
    return {"directory": str(destination), **_summary(packet, hashlib.sha256(encoded).hexdigest())}


def read(directory: Path, *, sha256: str | None = None, snapshot: Path | None = None) -> dict:
    """Verify complete material offline; does not authenticate its Git origin."""
    directory = directory.expanduser().absolute()
    if is_link(directory) or not directory.is_dir():
        raise ValueError("Review directory must contain exactly one ordinary packet.json")
    with os.scandir(directory) as entries:
        first = next(entries, None)
        if first is None or first.name != "packet.json" or next(entries, None) is not None:
            raise ValueError("Review directory must contain exactly one ordinary packet.json")
    encoded = read_regular_bytes(directory / "packet.json", max_bytes=MAX_PACKET_BYTES, reject_symlink_ancestors=True)
    actual = hashlib.sha256(encoded).hexdigest()
    if sha256 is not None and sha256 != actual:
        raise ValueError("Review packet differs from expected SHA256")
    packet = parse_json(encoded.decode("utf-8"), "local review packet")
    _check(packet)
    if snapshot is not None:
        snapshot.mkdir(parents=True)
        write_atomic_bytes(snapshot / "packet.json", encoded, exclusive=True)
    return {"packet_sha256": actual, "packet": packet}


def verify(directory: Path, *, sha256: str | None = None) -> dict:
    material = read(directory, sha256=sha256)
    return _summary(material["packet"], material["packet_sha256"])
