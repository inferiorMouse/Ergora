"""Static, bounded composition; no model calls, scheduler, or execution authorization."""

import base64
import hashlib
import ipaddress
import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable, Mapping
from contextlib import ExitStack, suppress
from copy import deepcopy
from dataclasses import dataclass
from functools import cache, partial
from graphlib import CycleError, TopologicalSorter
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple, TypedDict, Unpack
from urllib.parse import urlsplit

import ergora.definitions.agents as agent_definitions
import ergora.definitions.bundles as definition_bundles
import ergora.definitions.skills as skill_assets
from ergora._paths import DATA_ROOT
from ergora.configuration import validation as contracts
from ergora.definitions import evidence_report, graph_contracts, skill_material
from ergora.storage.artifacts import validated_handles
from ergora.storage.assets import (
    MAX_TREE_BYTES,
    canonical_json_bytes,
    canonical_sha256,
    check_input_path,
    fsync_directory,
    fsync_tree,
    inventory_tree,
    open_windows_nofollow_fd,
    parse_json,
    pinned_directory,
    publish_directory,
    read_regular_bytes,
    read_regular_with_stat,
)
from ergora.storage.state import State, file_lock

_PRESETS = DATA_ROOT / "presets"
_LEAF_ENVELOPE = "leaf-envelope.json"
_OWNER_MANIFEST_MARKER = "autopilot-owner.json"
_RECEIPT_FIELDS = {"instance", "run_id", "input_digest", "result_sha256"}
_REFERENCE = contracts.WORKFLOW_DEFINITION["$defs"]["reference"]
_DEFINITION_REF = {
    **_REFERENCE,
    "properties": {**_REFERENCE["properties"], "version": contracts.WORKFLOW_DEFINITION["properties"]["version"]},
}
_WORKFLOW_REF = {
    **_DEFINITION_REF,
    "properties": {**_DEFINITION_REF["properties"], "kind": {"const": "workflow"}},
}
_IMPACT_SELECTION = {
    "$defs": contracts.WORKFLOW_DEFINITION["$defs"],
    "type": "object", "additionalProperties": False, "required": ["schema_version", "roots"],
    "properties": {
        "schema_version": {"type": "integer", "const": 1},
        "roots": {
            "type": "array", "minItems": 1, "maxItems": 16, "uniqueItems": True,
            "items": {
                "type": "object", "additionalProperties": False, "required": ["ref", "grant"],
                "properties": {
                    "ref": _WORKFLOW_REF,
                    "grant": {"$ref": "#/$defs/grant"},
                },
            },
        },
    },
}
_REVISION_PLAN = {
    **_IMPACT_SELECTION,
    "required": ["schema_version", "roots", "replacements", "versions"],
    "properties": {
        **_IMPACT_SELECTION["properties"],
        "replacements": {"type": "array", "minItems": 1, "items": {
            "type": "object", "additionalProperties": False, "required": ["base", "published"],
            "properties": {"base": _DEFINITION_REF, "published": _DEFINITION_REF},
        }},
        "versions": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["base", "version"],
            "properties": {"base": _WORKFLOW_REF, "version": contracts.WORKFLOW_DEFINITION["properties"]["version"]},
        }},
    },
}


LEAF_PROJECTION_MODES = frozenset({
    "default",
    "reviewer_factual_manifest",
    "blind_problem_brief",
    "fact_rich_narrative_blind",
    "lead_calibration",
})

PRESET_ALLOWED_PROJECTION_OVERRIDES: dict[str, frozenset[str]] = {
    "blind_problem_brief": frozenset({"blind_problem_brief"}),
    "fact_rich_narrative_blind": frozenset({"fact_rich_narrative_blind", "blind_problem_brief"}),
    "reviewer_factual_manifest": frozenset({
        "reviewer_factual_manifest",
        "fact_rich_narrative_blind",
        "blind_problem_brief",
    }),
    "lead_calibration": frozenset({"lead_calibration"}),
    "default": LEAF_PROJECTION_MODES,
}


def _preset_catalog() -> dict:
    catalog = definition_bundles.read_json(_PRESETS / "presets.json")
    version = catalog.get("schema_version") if isinstance(catalog, dict) else None
    if type(version) is not int or version != 1:
        raise ValueError("Unsupported bundled preset catalog version")
    return catalog["presets"]


class _PresetBundles:
    """Cache verified bundles and keep materialized Skills alive for the operation."""

    def __init__(self, operation: ExitStack, directory: Path | None = None):
        self._operation = operation
        self._directory = _PRESETS if directory is None else directory
        self._cache: dict[Path, dict] = {}
        self._shared: dict[str, Path] | None = None
        self._stage: Path | None = None

    def _destination(self, relative: Path) -> Path:
        if self._stage is None:
            temporary = self._operation.enter_context(tempfile.TemporaryDirectory(prefix="ergora-presets-"))
            self._stage = Path(temporary).resolve()
        return self._stage / relative

    def _shared_source(self, name: str) -> Path | None:
        if self._shared is None:
            self._shared = definition_bundles.shared_skill_sources(self._directory / "skills")
        return self._shared.get(name)

    def resolve(self, kind: str, selectors: object) -> list[dict]:
        label = f"Bundled preset {kind} selector"
        if not isinstance(selectors, list):
            raise ValueError(f"{label}s must be a list")
        inspect = agent_definitions.inspect_bundle if kind == "agent" else inspect_bundle
        manifest = f"{kind}.json"
        documents, seen = [], set()
        for selector in selectors:
            if not isinstance(selector, str) or selector in seen:
                raise ValueError(f"Invalid or duplicate {label}: {selector!r}")
            seen.add(selector)
            identity = graph_contracts.preset_id(selector, label)
            relative = definition_bundles.relative_path(f"{kind}s/{identity}", label)
            source = self._directory / relative
            if source not in self._cache:
                materialized = definition_bundles.materialize_shared_skills(
                    source, manifest, self._shared_source, partial(self._destination, relative),
                )
                document = inspect(materialized, material=True)
                if document["definition"]["id"] != identity:
                    raise ValueError(f"{label} differs from the bundle manifest: {selector!r}")
                self._cache[source] = document
            documents.append(self._cache[source])
        return documents

    def recipe(self, entry: dict) -> tuple[list[dict], list[dict], dict]:
        agents = self.resolve("agent", entry["agents"])
        workflows = self.resolve("workflow", entry["workflows"])
        root, = self.resolve("workflow", [entry["root"]])
        if root not in workflows:
            raise ValueError("Bundled preset workflow root must be a declared workflow")
        if "bundle_sha256" in entry:
            refs = {kind + "s": [_reference(doc, kind) for doc in documents]
                    for kind, documents in (("agent", agents), ("workflow", workflows))}
            if preset_bundle_sha256(refs) != entry["bundle_sha256"]:
                raise ValueError("Bundled preset differs from its pinned definition closure")
        return agents, workflows, root


def bundled_skill_ids(directory: Path | None = None) -> list[str]:
    """List shared Skill IDs available for explicit per-leaf selection."""
    return sorted(definition_bundles.shared_skill_sources((directory or _PRESETS) / "skills"))


def preset_bundle_sha256(refs: dict[str, list[dict]]) -> str:
    """Bind the complete agent and workflow references independent of selector order."""
    return canonical_sha256({key: sorted(items, key=lambda ref: ref["id"]) for key, items in refs.items()})


def preset_reference(directory: Path, kind: str, selector: str) -> dict:
    """Inspect a bundled definition with its shared Skills and return its installable identity."""
    with ExitStack() as operation:
        document, = _PresetBundles(operation, directory).resolve(kind, [selector])
        return _reference(document, kind)


def _preset_workflow_leaf_nodes(
    agents_by_id: dict[str, dict[str, Any]],
    workflows_by_id: dict[str, dict[str, Any]],
    root_doc: dict[str, Any],
) -> dict[str, tuple[dict[str, Any], bool]]:
    leaves: dict[str, tuple[dict[str, Any], bool]] = {}

    def _walk(doc: dict[str, Any], prefix: str, inherited_context: bool) -> None:
        has_context = inherited_context or graph_contracts.has_context_resource(doc)
        for node in doc["definition"]["nodes"]:
            child_path = f"{prefix}/{node['id']}"
            ref = node.get("ref")
            if not isinstance(ref, dict):
                continue
            ref_id = str(ref.get("id") or "")
            if ref.get("kind") == "workflow":
                child_doc = workflows_by_id.get(ref_id)
                if child_doc is not None:
                    _walk(child_doc, child_path, has_context)
            elif ref.get("kind") == "agent":
                agent_doc = agents_by_id.get(ref_id)
                leaves[child_path] = (node, has_context or graph_contracts.has_context_resource(agent_doc))

    _walk(root_doc, "root", False)
    return leaves


def _validate_preset_projection_leaf(
    label: str,
    path: str,
    mode: str,
    node: dict[str, Any],
    *,
    has_context_resource: bool = False,
) -> None:
    perms = node.get("permissions")
    if not isinstance(perms, dict):
        raise ValueError(f"{label} leaf {path} has invalid permissions")
    if mode == "blind_problem_brief":
        if graph_contracts.blind_permissions_forbidden(perms):
            raise ValueError(
                f"{label} blind_problem_brief leaf {path} cannot declare workspace, write, shell, or network permissions"
            )
        if has_context_resource:
            raise ValueError(f"{label} blind_problem_brief leaf {path} cannot inherit context resources")
    elif mode == "fact_rich_narrative_blind":
        if graph_contracts.fact_rich_blind_permissions_forbidden(perms):
            raise ValueError(
                f"{label} fact_rich_narrative_blind leaf {path} must be read-only and offline"
            )
        if has_context_resource:
            raise ValueError(f"{label} fact_rich_narrative_blind leaf {path} cannot inherit context resources")
    elif mode == "reviewer_factual_manifest":
        if node.get("role") not in ("reviewer", "inspector"):
            raise ValueError(f"{label} reviewer_factual_manifest leaf {path} requires a reviewer or inspector")
        if bool(perms.get("write")) or bool(perms.get("shell")) or bool(perms.get("network")):
            raise ValueError(f"{label} reviewer_factual_manifest leaf {path} must be read-only")


def _validate_preset_leaf_projections(
    identity: str,
    raw: object,
    *,
    leaf_nodes: dict[str, tuple[dict[str, Any], bool]] | None = None,
) -> dict[str, str]:
    label = f"Preset {identity!r} leaf_projections"
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{label} must be a non-empty mapping")
    validated: dict[str, str] = {}
    for raw_key, raw_mode in raw.items():
        path = graph_contracts.preset_leaf_path(raw_key, f"{label} key")
        if not isinstance(raw_mode, str) or raw_mode not in LEAF_PROJECTION_MODES:
            raise ValueError(f"{label}[{path!r}] must be one of {sorted(LEAF_PROJECTION_MODES)}: {raw_mode!r}")
        if leaf_nodes is not None:
            leaf_info = leaf_nodes.get(path)
            if leaf_info is None:
                raise ValueError(f"{label} targets unknown leaf: {path!r}")
            node, has_context_resource = leaf_info
            _validate_preset_projection_leaf(
                label, path, raw_mode, node, has_context_resource=has_context_resource,
            )
        validated[path] = raw_mode
    return dict(sorted(validated.items()))


def inspect_preset_catalog(directory: Path, catalog: dict, *, skills: bool = True) -> list[dict]:
    """Verify the selected catalog, materialized bundles and leaf projections."""
    shared_skills = bundled_skill_ids(directory)
    items: list[dict] = []
    with ExitStack() as operation:
        bundles = _PresetBundles(operation, directory)
        for identity, entry in catalog.items():
            agent_docs, wf_docs, root = bundles.recipe(entry)
            item: dict[str, Any] = {
                "id": identity,
                "description": entry["description"],
                "runtime": entry["runtime"],
                "root": _reference(root, "workflow"),
                "workflows": [_reference(doc, "workflow") for doc in wf_docs],
            }
            if skills:
                item["available_shared_skills"] = shared_skills.copy()
            leaf_nodes = _preset_workflow_leaf_nodes(
                {doc["definition"]["id"]: doc for doc in agent_docs},
                {doc["definition"]["id"]: doc for doc in wf_docs}, root)
            item["roles"] = sorted({node["role"] for doc in wf_docs for node in doc["definition"]["nodes"]
                                    if node.get("ref", {}).get("kind") == "agent"})
            if "revise_from" in entry:
                item["revise_from"] = entry["revise_from"]
            if "leaf_projections" in entry:
                item["leaf_projections"] = _validate_preset_leaf_projections(
                    identity, entry["leaf_projections"], leaf_nodes=leaf_nodes,
                )
            if "common_premise" in entry:
                if entry["common_premise"] is not True or not all(
                        item.get("leaf_projections", {}).get(path) == "reviewer_factual_manifest"
                        and node["role"] == "inspector" and not node.get("depends_on")
                        for path, (node, _) in leaf_nodes.items()):
                    raise ValueError("A common premise requires independent factual inspectors")
                item["common_premise"] = True
            if "design_council" in entry:
                target = entry["design_council"]
                if not isinstance(target, str) or not target or (target in catalog and not catalog[target].get("common_premise")):
                    raise ValueError(f"Preset {identity} needs a registered council with a common premise")
                item["design_council"] = target
            definition = root["definition"]
            if entry.get("trial_roles") != definition.get("trial_roles"):
                raise ValueError(f"Preset {identity} trial_roles differ from the frozen root")
            if "trial_roles" in definition:
                grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
                drafts = {_ref_key(_reference(doc, kind)): doc for kind, docs in (("agent", agent_docs), ("workflow", wf_docs))
                          for doc in docs}
                compiled = _compile_candidate(directory, root, grant, drafts)
                graph_contracts.verify_compiled_roles(compiled)
                item["trial_roles"] = dict(compiled["trial_roles"])
            items.append(item)
    return items


def preset_leaf_projections_for_preset(preset_id: str) -> dict[str, str] | None:
    """Return validated preset-locked leaf_projections for an exact bundled preset ID, if any."""
    if not isinstance(preset_id, str) or not preset_id:
        return None
    catalog = _preset_catalog()
    entry = catalog.get(preset_id)
    if not isinstance(entry, dict) or "leaf_projections" not in entry:
        return None
    return _validate_preset_leaf_projections(preset_id, entry["leaf_projections"])


def _lookup_catalog_root_projections(
    identity: tuple[str, str, str],
    catalog: dict[str, dict[str, Any]],
) -> dict[str, str] | None:
    if not isinstance(catalog, dict) or any(not isinstance(item, dict) for item in catalog.values()):
        raise ValueError("Invalid bundled workflow catalog snapshot")
    matches: list[dict[str, str]] = []
    for name, item in catalog.items():
        if _preset_root_identity(item.get("root")) != identity:
            continue
        if "leaf_projections" not in item or item["leaf_projections"] is None:
            continue
        matches.append(_validate_preset_leaf_projections(str(name), item["leaf_projections"]))
    if len(matches) > 1:
        raise ValueError("Multiple presets declare leaf_projections for the frozen workflow root")
    return matches[0] if matches else None


def _active_shipped_root_projections(
    identity: tuple[str, str, str],
    raw_catalog: dict[str, Any],
    leaves: list[dict],
) -> dict[str, str] | None:
    candidates = [
        (name, entry)
        for name, entry in raw_catalog.items()
        if isinstance(entry, dict) and "leaf_projections" in entry and entry.get("root") == identity[0]
    ]
    if not candidates:
        return None
    with ExitStack() as operation:
        bundles = _PresetBundles(operation)
        for name, entry in candidates:
            agent_docs, wf_docs, root_doc = bundles.recipe(entry)
            leaf_nodes = _preset_workflow_leaf_nodes(
                {doc["definition"]["id"]: doc for doc in agent_docs},
                {doc["definition"]["id"]: doc for doc in wf_docs},
                root_doc,
            )
            modes = _validate_preset_leaf_projections(name, entry["leaf_projections"], leaf_nodes=leaf_nodes)
            if _preset_root_identity(_reference(root_doc, "workflow")) == identity:
                return modes
            # An older installed root must never silently widen a blind agent's inputs.
            blind = {
                leaf_nodes[path][0]["ref"]["id"]
                for path, mode in modes.items()
                if mode in ("blind_problem_brief", "fact_rich_narrative_blind")
            }
            if any(leaf.get("ref", {}).get("id") in blind for leaf in leaves):
                raise ValueError("Blind proposer requires the exact current preset root and projection policy")
    return None


def preset_leaf_projections_for_root(
    root: dict[str, Any],
    *,
    catalog: dict[str, dict[str, Any]] | None = None,
    leaves: list[dict] | None = None,
) -> dict[str, str] | None:
    """Return preset-locked leaf_projections bound to an exact compiled workflow root, if any."""
    identity = _preset_root_identity(root)
    if catalog is not None:
        current = _lookup_catalog_root_projections(identity, catalog)
        if current is not None or not leaves or not any(
            item["root"]["id"] == identity[0] and "leaf_projections" in item for item in catalog.values()
        ):
            return current
    return _active_shipped_root_projections(identity, _preset_catalog(), leaves or [])


def resolve_prepared_projection(prepared: dict[str, Any]) -> tuple[str | None, str | None]:
    """Resolve (effective_projection, preset_projection) for a prepared input, rejecting widening conflicts."""
    request = prepared.get("request")
    composition = prepared.get("composition")
    if not isinstance(request, dict) or not isinstance(composition, dict):
        return None, None
    instance = request.get("instance")
    leaf = next(
        (item for item in composition.get("instances", ()) if isinstance(item, dict) and item.get("path") == instance),
        None,
    )
    root = composition.get("root")
    projections = (
        preset_leaf_projections_for_root(root, leaves=[leaf])
        if leaf is not None and isinstance(root, dict)
        else None
    )
    preset_mode = projections.get(leaf["path"]) if projections and leaf is not None else None
    envelope = prepared.get("leaf_envelope")
    envelope_mode = envelope.get("leaf_projection") if isinstance(envelope, dict) else None
    if preset_mode is not None and envelope_mode is not None:
        allowed = PRESET_ALLOWED_PROJECTION_OVERRIDES.get(preset_mode, frozenset({preset_mode}))
        if envelope_mode not in allowed:
            raise ValueError(f"Leaf envelope cannot widen preset-locked {preset_mode} projection")
    return envelope_mode or preset_mode, preset_mode


def presets(*, skills: bool = True) -> list[dict]:
    """List shipped recipes without creating State or probing execution tools."""
    return inspect_preset_catalog(_PRESETS, _preset_catalog(), skills=skills)


def presets_by_id() -> dict[str, dict]:
    """Index the shipped catalog and reject an ambiguous preset name."""
    entries = presets()
    catalog = {item["id"]: item for item in entries}
    if len(catalog) != len(entries):
        raise ValueError("Bundled workflow catalog contains duplicate preset IDs")
    return catalog


def _preset_entrypoints(item: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    """Return valid top-level workflow refs for a preset.

    Only review-leaves presets expose standalone variant entrypoints (full/compact/triaged);
    all other presets admit only their declared root workflow.
    """
    if item.get("runtime") == "review-leaves":
        return tuple(item.get("workflows", ()))
    root = item.get("root")
    return (root,) if isinstance(root, dict) else ()


def preset_for_workflow(
    catalog: Mapping[str, dict[str, Any]],
    ref: dict[str, Any],
    *,
    preset_id: str | None = None,
) -> dict[str, Any] | None:
    """Resolve the owning preset for a workflow reference independent of catalog order."""
    if preset_id is not None:
        item = catalog.get(preset_id)
        return item if item is not None and ref in _preset_entrypoints(item) else None
    exact = [item for item in catalog.values() if item.get("root") == ref]
    if exact:
        return sorted(exact, key=lambda item: str(item.get("id", "")))[0]
    members = [item for item in catalog.values() if ref in _preset_entrypoints(item)]
    if not members:
        return None
    members.sort(key=lambda item: (item.get("runtime") != "review-leaves", str(item.get("id", ""))))
    return members[0]


def preset_for_workflow_id(
    catalog: Mapping[str, dict[str, Any]],
    workflow: str,
    version: str | None = None,
) -> dict[str, Any] | None:
    """Resolve a preset by preset ID or workflow ID/version independent of catalog order."""
    if workflow in catalog:
        return catalog[workflow]
    exact = [
        item for item in catalog.values()
        if item["root"]["id"] == workflow and version in (None, item["root"]["version"])
    ]
    if exact:
        return sorted(exact, key=lambda item: str(item.get("id", "")))[0]
    members = [
        item for item in catalog.values()
        if any(ref["id"] == workflow and version in (None, ref["version"]) for ref in _preset_entrypoints(item))
    ]
    if not members:
        return None
    members.sort(key=lambda item: (item.get("runtime") != "review-leaves", str(item.get("id", ""))))
    return members[0]


@cache
def _cached_bundled_compact_bindings(
    presets_root: Path,
    catalog_sha256: str,
) -> tuple[dict[tuple[str, str, str], str], dict[str, tuple[str, str, str]]]:
    del catalog_sha256
    raw_catalog = definition_bundles.read_json(presets_root / "presets.json")["presets"]
    catalog = inspect_preset_catalog(presets_root, raw_catalog, skills=False)
    compact_roots: dict[tuple[str, str, str], str] = {}
    for item in catalog:
        if item["runtime"] != "review-leaves" and any(
            ref["id"] == "ergora-orthogonal-review-compact" for ref in item["workflows"]
        ):
            root = item["root"]
            compact_roots[(root["id"], root["version"], root["digest"])] = item["id"]
    agents_by_leaf: dict[str, tuple[str, str, str]] = {}
    for leaf_id, agent_id in (
        ("structure-and-quality", "ergora-structure-quality-reviewer"),
        ("correctness-and-tests", "ergora-correctness-test-reviewer"),
    ):
        ref = preset_reference(presets_root, "agent", agent_id)
        agents_by_leaf[leaf_id] = (ref["id"], ref["version"], ref["digest"])
    return compact_roots, agents_by_leaf


def bundled_compact_workspace_bindings() -> tuple[dict[tuple[str, str, str], str], dict[str, tuple[str, str, str]]]:
    """Return shipped (root (id, version, digest) -> preset_id, leaf_id -> agent (id, version, digest))."""
    catalog_bytes = read_regular_bytes(_PRESETS / "presets.json", max_bytes=1_048_576, reject_symlink_ancestors=True)
    return _cached_bundled_compact_bindings(_PRESETS, hashlib.sha256(catalog_bytes).hexdigest())


def preset_roles(preset: str | None) -> set[str] | None:
    if preset is None:
        return None
    if not (entry := presets_by_id().get(preset)):
        raise ValueError(f"Unknown bundled preset: {preset!r}")
    return set(entry["roles"])


def preset_workflow_definition(workflow_id: str, workflow_version: str) -> dict | None:
    """Read a bundled preset workflow.json definition without installing or materializing skills."""
    wf_json = _PRESETS / "workflows" / workflow_id / "workflow.json"
    if not wf_json.is_file():
        return None
    doc = parse_json(
        read_regular_bytes(wf_json, max_bytes=1_048_576, reject_symlink_ancestors=True).decode("utf-8"),
        "workflow preset",
        finite=True,
        bounded=True,
    )
    return doc if isinstance(doc, dict) and doc.get("version") == workflow_version else None


def _preset_root_identity(root: object) -> tuple[str, str, str]:
    if not isinstance(root, dict) or root.get("kind") not in (None, "workflow"):
        raise ValueError("Preset projections require a workflow root reference")
    identity = graph_contracts.preset_id(root.get("id"), "Workflow root ID")
    version = graph_contracts.preset_version(root.get("version"), "Workflow root version")
    digest = root.get("digest")
    if not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
        raise ValueError("Workflow root digest must be a lowercase SHA-256")
    return identity, version, digest


def install_preset(state: State, identity: str) -> dict:
    """Import exact dependency versions; each existing library owns publication.

    This is restartable per-definition installation, not a cross-library
    transaction or execution authorization. It never replaces stored versions.
    """
    catalog = _preset_catalog()
    if identity not in catalog:
        raise ValueError(f"Unknown bundled composition: {identity}. Available presets: {', '.join(sorted(catalog))}")
    entry = catalog[identity]
    with ExitStack() as operation:
        bundles = _PresetBundles(operation)
        agents, workflows, root = bundles.recipe(entry)
        if "leaf_projections" in entry:
            leaf_nodes = _preset_workflow_leaf_nodes(
                {doc["definition"]["id"]: doc for doc in agents},
                {doc["definition"]["id"]: doc for doc in workflows},
                root,
            )
            _validate_preset_leaf_projections(identity, entry["leaf_projections"], leaf_nodes=leaf_nodes)
        agent_library, workflow_library = agent_definitions.library(state.root), library(state.root)
        imported_agents = [agent_library.import_bundle(Path(doc["path"]), expected_digest=doc["digest"])
                           for doc in agents]
        imported_workflows = [workflow_library.import_bundle(Path(doc["path"]), expected_digest=doc["digest"])
                              for doc in workflows]
    return {"id": identity, "runtime": entry["runtime"], "execution_authorized": False,
            "root": _reference(root, "workflow"),
            "agents": [_reference(item, "agent") for item in imported_agents],
            "workflows": [_reference(item, "workflow") for item in imported_workflows]}


def _encoded(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _permissions(value: dict) -> None:
    for access in ("read", "write"):
        for name in value[access]:
            path = definition_bundles.relative_path(name, "Permission")
            if (path.parts[0] not in ("workspace", "definitions") or
                    (access == "write" and path.parts[0] != "workspace")):
                raise ValueError(f"Permission requires a supported logical mount/access: {name}")
            if path.parts[0] == "definitions" and len(path.parts) > 1:
                if len(path.parts) < 4 or path.parts[1] not in ("agent", "workflow"):
                    raise ValueError(f"Permission requires a complete definition kind/ID/version: {name}")
                contracts.validate(path.parts[2], contracts.WORKFLOW_DEFINITION["$defs"]["id"], "Permission definition ID")
                contracts.validate(path.parts[3], contracts.WORKFLOW_DEFINITION["properties"]["version"], "Permission definition version")
    for origin in value["network"]:
        if origin == "web_search":
            continue
        parsed = urlsplit(origin)
        host = parsed.hostname or ""
        try:
            address = ipaddress.ip_address(host)
            host = f"[{address.compressed}]" if address.version == 6 else address.compressed
        except ValueError as error:
            if len(host) > 253 or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*", host) is None:
                raise ValueError(f"Network permission requires an exact DNS name or IP address: {origin}") from error
        port = parsed.port
        authority = host + (f":{port}" if port is not None and port != {"http": 80, "https": 443}.get(parsed.scheme) else "")
        if (parsed.scheme not in ("http", "https") or parsed.username is not None or parsed.password is not None or
                parsed.path or parsed.query or parsed.fragment or port == 0 or "%" in host or
                origin != f"{parsed.scheme}://{authority}"):
            raise ValueError(f"Network permission requires a canonical HTTP(S) origin: {origin}")


def scope_covers(path: str, scopes: list[str]) -> bool:
    return any(PurePosixPath(path).is_relative_to(PurePosixPath(scope)) for scope in scopes)


def within(request: dict, ceiling: dict, path: str) -> None:
    for access in ("read", "write"):
        for name in request[access]:
            if not scope_covers(name, ceiling[access]):
                raise ValueError(f"Permission exceeds ancestor/project at {path}: {access} {name}")
    if request["shell"] and not ceiling["shell"]:
        raise ValueError(f"Permission exceeds ancestor/project at {path}: shell")
    if not set(request["network"]).issubset(ceiling["network"]):
        raise ValueError(f"Permission exceeds ancestor/project at {path}: network")


def _levels(definition: dict) -> list[list[str]]:
    nodes = {node["id"]: node for node in definition["nodes"]}
    if len(nodes) != len(definition["nodes"]):
        raise ValueError("Duplicate Workflow node ID")
    for node in nodes.values():
        if set(node["depends_on"]) - nodes.keys():
            raise ValueError(f"Unknown Workflow dependency at {node['id']}")
    graph = TopologicalSorter({key: node["depends_on"] for key, node in nodes.items()})
    try:
        graph.prepare()
    except CycleError as error:
        raise ValueError(f"Workflow dependency cycle: {error.args[1]}") from error
    # The level order is part of the frozen preview and feeds dispatch when slots are limited.
    order = {name: index for index, name in enumerate(nodes)} if definition.get("ready_order") == "declared" else None
    levels = []
    while graph.is_active():
        ready = sorted(graph.get_ready(), key=order.__getitem__ if order is not None else None)
        levels.append(ready)
        graph.done(*ready)
    return levels


def inspect_bundle(source: Path, *, material: bool = False) -> dict:
    document = definition_bundles.inspect_bundle(source, "workflow.json", contracts.WORKFLOW_DEFINITIONS,
                                                 "Workflow", material=material)
    definition = document["definition"]
    _permissions(definition["permissions"])
    for node in definition["nodes"]:
        if "permissions" in node:
            _permissions(node["permissions"])
    _levels(definition)
    if "completion" in definition:
        completion = definition["completion"]
        agents = {node["id"] for node in definition["nodes"] if node.get("ref", {}).get("kind") == "agent"}
        for name in completion["continue_after_failure"]:
            if name not in agents:
                raise ValueError(f"Workflow failure scope must name a direct Agent: {name}")
        optional_outputs = set(completion["optional_outputs"])
        if optional_outputs - definition["outputs"].keys():
            raise ValueError("Workflow completion policy names an unknown output")
        if optional_outputs == definition["outputs"].keys():
            raise ValueError("Workflow completion policy needs at least one required output")
    return document


def _compile_candidate(root: Path, document: dict, grant: dict, drafts: dict | None = None) -> dict:
    compilation = _Compilation(root, grant, agent_admission=agent_definitions.validate_admission)
    if drafts is not None:
        compilation.documents.update(drafts)
    return compilation.compile(document)


def _check_bundle(root: Path, path: Path, *, material=False, inspect_revision=None, drafts=None) -> dict:
    document = inspect_bundle(path, material=True)
    definition = document["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    if inspect_revision is None:
        _compile_candidate(root, document, grant, drafts)
    else:
        document["impact"] = inspect_revision(document, grant)
    if not material:
        for resource in document["resources"]:
            del resource["text"]
    return document


def library(root: Path) -> definition_bundles.DefinitionLibrary:
    def checked(path, *, material=False):
        return _check_bundle(root, path, material=material)
    return definition_bundles.DefinitionLibrary(root, "workflow", contracts.WORKFLOW_DEFINITION, inspect_bundle,
                                              import_inspector=checked)


def _reference(document: dict, kind: str) -> dict:
    return {"kind": kind, "id": document["definition"]["id"], "version": document["definition"]["version"],
            "digest": document["digest"]}


def _ref_key(reference: dict) -> tuple[str, ...]:
    return tuple(reference[key] for key in ("kind", "id", "version", "digest"))


def bundle_references(composition: dict) -> tuple[dict, ...]:
    """Return exact definition references in dependency-first publication order."""
    instances = composition["instances"]
    ordered = [item["ref"] for item in instances if item["kind"] == "agent"]
    ordered += [item["ref"] for item in reversed(instances) if item["kind"] == "workflow"]
    return tuple({_ref_key(ref): ref for ref in ordered}.values())


def _leaf_skill_instructions(tree: Path, files: dict) -> tuple[str, dict]:
    if "SKILL.md" not in files:
        raise ValueError(f"Missing SKILL.md for {tree.name}")
    text = _bundle_member(tree, "SKILL.md", files).decode("utf-8-sig")
    return text, skill_assets.validate_skill_metadata(files, text, tree.name, f"Invalid SKILL.md for Skill name {tree.name}")


def stage_leaf_skills(directory: Path, selection: dict[str, list[str]], *, indexed_leaves: set[str],
                      project_sources: dict[str, Path] | None = None, indexed_only: dict[str, list[str]] | None = None) -> None:
    """Freeze one tree per loading name, independent of the live Skill libraries."""
    catalog = definition_bundles.shared_skill_sources(_PRESETS / "skills")
    selectors = sorted({skill for skills in selection.values() for skill in skills})
    names = {}
    directory.mkdir()
    pins = {}
    for selector in selectors:
        identity, digest = skill_assets.parse_leaf_selector(selector)
        if identity in pins:
            raise ValueError(f"Conflicting Skill selectors for {identity}")
        if digest is None:
            if identity not in catalog:
                raise ValueError(f"Unknown bundled shared Skill ID: {identity}. Available IDs: {', '.join(sorted(catalog))}")
            source = catalog[identity]
        else:
            if not project_sources or selector not in project_sources:
                raise ValueError(f"Unresolved project Skill: {selector}")
            source = project_sources[selector]
        original = inventory_tree(source, reject_symlink_ancestors=True, max_directories=500, max_depth=32)
        if digest is not None and original[0] != digest:
            raise ValueError(f"Project Skill tree differs from selector: {selector}")
        target = directory / identity
        shutil.copytree(source, target, symlinks=True, copy_function=copy_input_member)
        if inventory_tree(target, reject_symlink_ancestors=True) != original:
            raise ValueError(f"Shared Skill changed during admission: {identity}")
        _leaf_skill_instructions(target, original[1])
        names[selector] = identity
        pins[identity] = {"tree_digest": original[0], "directories": original[2], "selector": selector}
    leaves = {path: [names[item] for item in items] for path, items in selection.items()}
    skill_material.SkillBindings(pins, leaves, sorted(indexed_leaves), indexed_only or {}).write(directory)


def _shared_skill_resource(directory: Path, identity: str, pin: dict, *, inline: bool) -> dict:
    graph_contracts.preset_id(identity, "Shared Skill ID")
    tree = directory / identity
    digest, files, directories = inventory_tree(tree, reject_symlink_ancestors=True, max_directories=500, max_depth=32)
    provenance = {}
    if isinstance(pin, dict) and "selector" in pin:
        name, expected = skill_assets.parse_leaf_selector(pin["selector"])
        if name != identity or (expected is not None and expected != digest):
            raise ValueError(f"Frozen shared Skill tree differs from selector: {identity}")
        provenance = {"selector": pin["selector"]}
    if pin != {"tree_digest": digest, "directories": directories, **provenance}:
        raise ValueError(f"Frozen shared Skill tree differs from admission: {identity}")
    text, meta = _leaf_skill_instructions(tree, files)
    definition_bundles.check_path_spellings([*directories, *files], "Shared Skill")
    body = _skill_body(tree, files, text, meta, inline)
    return {"id": identity, "kind": "skill", "path": f"leaf-skills/{identity}", **provenance,
            "digest": digest, "skill": meta, "instruction_sha256": files["SKILL.md"]["sha256"], "text": body,
            "shared_uri": skill_material.uri(identity, digest), "inline_attachments": inline}


def _skill_body(tree, files, text, meta, inline):
    parts = [text]
    if inline:
        optional_refs = set(meta.get("optional_references", ()))
        parts.extend(skill_material.attachment_text(_bundle_member(tree, n, files), n) for n in files if n != "SKILL.md" and n not in optional_refs)
    return "\n\n".join(parts)


def eager_skill_bytes(node: dict, version: dict, *, inline: bool) -> int:
    """Measure the same framed resource and attachments as frozen compilation."""
    tree, files, name = Path(version["path"]), version["files"], version["name"]
    text, meta = _leaf_skill_instructions(tree, files)
    origin = {"instance": node["path"], "definition": node["ref"], "resource_id": name,
              "path": f"leaf-skills/{name}", "uri": skill_material.uri(name, version["digest"])}
    body = _skill_body(tree, files, text, meta, inline)
    return skill_material.rendered_bytes({"ids": [name], "kind": "skill", "sources": [origin], "text": body})


def _leaf_skill_resources(directory: Path | None) -> dict[str, list[dict]]:
    if directory is None:
        return {}
    raw = read_regular_bytes(directory / "bindings.json", max_bytes=MAX_TREE_BYTES, reject_symlink_ancestors=True)
    bindings = parse_json(raw.decode("utf-8"), "Leaf Skill bindings")
    selection = skill_material.validated_bindings(directory, bindings)
    @cache
    def resource(identity: str, inline: bool, indexed_only: bool) -> dict:
        item = _shared_skill_resource(directory, identity, selection.trees[identity], inline=inline)
        if indexed_only:
            item.update(indexed_skill=True, text=skill_material.catalog_line(identity, item["digest"], item["skill"]["description"]))
        return item

    return {path: [resource(identity, path not in selection.indexed_leaves, identity in selection.indexed_only.get(path, ()))
                   for identity in ids] for path, ids in selection.leaves.items()}


def _materials(inherited: list[dict], document: dict, kind: str, path: str, attached: tuple | list = ()) -> list[dict]:
    """Merge only the structural chain; preserve every origin even on deduplication."""
    result = deepcopy(inherited)
    logical = {identity: item for item in result for identity in item["ids"]}
    skills = {item["skill"]["name"]: item for item in result if item["kind"] == "skill"}
    reference = _reference(document, kind)
    for resource in (*document["resources"], *attached):
        digest = resource.get("digest", resource.get("sha256"))
        same = logical.get(resource["id"])
        if same is not None and (same["kind"], same["content_digest"]) != (resource["kind"], digest):
            raise ValueError(f"Inherited resource ID conflict at {path}: {resource['id']}")
        if resource["kind"] == "skill":
            loaded = skills.get(resource["skill"]["name"])
            if loaded is not None and loaded["content_digest"] != digest:
                raise ValueError(f"Inherited Skill loading name conflict at {path}: {resource['skill']['name']}")
            same = loaded or same
        origin = {"instance": path, "definition": reference, "resource_id": resource["id"], "path": resource["path"],
                  "uri": resource.get("shared_uri", f"definitions/{kind}/{reference['id']}/{reference['version']}/{resource['path']}")}
        if same is None:
            same = {**resource, "ids": [resource["id"]], "content_digest": digest, "sources": [origin]}
            result.append(same)
        else:
            if resource["id"] not in same["ids"]:
                same["ids"].append(resource["id"])
            same["sources"].append(origin)
            if resource.get("inline_attachments"):
                same.update(inline_attachments=True, text=resource["text"])
        logical[resource["id"]] = same
        if resource["kind"] == "skill":
            skills[resource["skill"]["name"]] = same
    return result


def _readable(materials: list[dict], permissions: dict, path: str) -> None:
    for resource in materials:
        for source in resource["sources"]:
            if not scope_covers(source["uri"], permissions["read"]):
                raise ValueError(f"Required inherited resource is not readable at {path}: {source['uri']}")


class _MaterialLimitExceeded(ValueError):
    def __init__(self, leaf: dict, scope: dict):
        super().__init__(f"Composition material_bytes budget exceeded at {leaf['path']} (scope {scope['path']}): "
                         f"{scope['material_bytes']} > {scope['limits']['material_bytes']} bytes. Move context to --evidence-file.")
        self.leaf, self.scope = leaf, scope


class _ReferenceUnavailable(ValueError):
    def __init__(self, reference: dict, path: str, error: Exception):
        super().__init__(str(error))
        self.reference, self.path = reference, path


class _Inheritance(NamedTuple):
    materials: list[dict]
    permissions: dict
    scopes: list[dict]
    lineage: tuple
    project: bool


class _Compilation:
    """One bounded traversal owns reference, graph, inheritance and budget checks."""

    def __init__(self, root: Path, grant: dict, *, agent_admission=None, measure=False, replacement=None, leaf_skill_root=None):
        contracts.validate(grant, contracts.COMPOSITION_GRANT, "Composition preview grant")
        _permissions(grant["permissions"])
        self.attached = _leaf_skill_resources(leaf_skill_root)
        self.root, self.grant = root, grant
        self.agent_admission = agent_admission
        self.measure, self.replacement = measure, replacement
        self.documents, self.instances = {}, []
        self.total = {"path": "project", "limits": grant["limits"], "depth": 0, "instances": 0, "material_bytes": 0}
        self.scopes = [self.total]
        self.path = "root"
        self.replacements_seen = set()

    def _replaces(self, reference: dict, project: bool) -> bool:
        return project and self.replacement is not None and reference == self.replacement[0]

    def _resolve(self, reference: dict, path: str, *, project=False) -> dict:
        if self._replaces(reference, project) and self.replacement is not None:
            self.replacements_seen.add(path)
            return self.replacement[1]
        key = _ref_key(reference)
        if key not in self.documents:
            source = agent_definitions.library(self.root) if reference["kind"] == "agent" else library(self.root)
            try:
                document = source.get(reference["id"], reference["version"], material=True)
                if document["digest"] != reference["digest"]:
                    raise ValueError(f"Definition reference digest mismatch: {reference['id']}@{reference['version']}")
            except (ValueError, OSError) as error:
                if self.measure:
                    raise _ReferenceUnavailable(reference, path, error) from error
                raise
            if reference["kind"] == "agent" and self.agent_admission is not None:
                self.agent_admission(document)
            self.documents[key] = document
        return self.documents[key]

    def _routes(self, definition: dict, path: str, nodes: dict) -> dict:
        choices, controlled = {}, set()
        for identity, node in nodes.items():
            if node.get('operation') != 'choose-agent':
                continue
            self.path = f'{path}/{identity}'
            analyzer, = node['depends_on']
            if (node['inputs'] != {'source': {'node': analyzer, 'output': 'result'}}
                    or nodes.get(analyzer, {}).get('ref', {}).get('kind') != 'agent'):
                raise ValueError(f'Route selector requires the result of its sole sibling Agent dependency: {self.path}')
            if analyzer in choices:
                raise ValueError(f'An analyzer can supply only one route selector: {path}/{analyzer}')
            choices[analyzer] = [*node['branches'], 'none']
            for branch in node['branches']:
                target = nodes.get(branch, {})
                if target.get('ref', {}).get('kind') != 'agent' or identity not in target['depends_on']:
                    raise ValueError(f'Route branch must be a sibling Agent depending directly on its selector: {path}/{branch}')
                if branch in controlled:
                    raise ValueError(f'An Agent can belong to only one route selector: {path}/{branch}')
                controlled.add(branch)
        if controlled:
            for identity, node in nodes.items():
                if 'join' not in node and controlled.intersection(node['depends_on']):
                    self.path = f'{path}/{identity}'
                    raise ValueError(f'Conditional Agent dependencies require an all-join: {self.path}')
            if any(binding.get('node') in controlled for binding in definition['outputs'].values()):
                self.path = path
                raise ValueError(f'Conditional Agent outputs require an all-join: {path}')
        return choices

    def _links(self, definition: dict, path: str, *, project: bool) -> dict:
        nodes = {node["id"]: node for node in definition["nodes"]}
        choices = self._routes(definition, path, nodes)
        output_ports, child_inputs = {}, {}
        for identity, node in nodes.items():
            self.path = f"{path}/{identity}"
            if "join" in node or "operation" in node or node["ref"]["kind"] == "agent":
                output_ports[identity] = ["result"]
            else:
                child = self._resolve(node["ref"], self.path, project=project)["definition"]
                output_ports[identity] = child["outputs"]
                child_inputs[identity] = child["inputs"]
        def binding(value, dependencies):
            if "input" in value:
                if value["input"] not in definition["inputs"]:
                    raise ValueError(f"Unknown Workflow input port: {value['input']}")
            elif (value["node"] not in dependencies or value["node"] not in output_ports or
                  value["output"] not in output_ports[value["node"]]):
                raise ValueError(f"Unknown or non-dependent Workflow output port: {value}")
        for node in nodes.values():
            if "join" in node:
                continue
            self.path = f"{path}/{node['id']}"
            if "operation" in node:
                expected = ["request"] if node["operation"] == "tool" else ["source"]
            elif node["ref"]["kind"] == "agent":
                expected = ["task"]
            else:
                expected = child_inputs[node["id"]]
            if set(node["inputs"]) != set(expected):
                raise ValueError(f"Workflow input ports differ at {node['id']}: expected {expected}")
            for value in node["inputs"].values():
                sources = value["fields"].values() if "fields" in value else (value,)
                for source in sources:
                    binding(source, node["depends_on"])
            if "required_flow_map" in node and node["required_flow_map"] not in definition["inputs"]:
                raise ValueError(f"Unknown required FlowMap input port at {self.path}: {node['required_flow_map']}")
        self.path = path
        for value in definition["outputs"].values():
            binding(value, nodes)
        return choices

    @staticmethod
    def _count(scopes: list[dict], path: str) -> None:
        for scope in scopes:
            scope["instances"] += 1
            depth = len(path.split("/")) - scope["depth"]
            for name, actual in (("depth", depth), ("instances", scope["instances"])):
                if actual > scope["limits"][name]:
                    raise ValueError(f"Composition {name} budget exceeded at {path} (scope {scope['path']})")

    @staticmethod
    def _prompt(materials: list[dict]) -> str:
        return "\n\n".join(_render_resource_item(item, compact=False) for item in materials)

    def _workflow(self, document: dict, path: str, parent: _Inheritance, inputs: dict, dependencies: list[str]) -> None:
        inherited, ceiling, scopes, lineage, project = parent
        self.path = path
        definition = document["definition"]
        reference = _reference(document, "workflow")
        identity = graph_contracts.workflow_identity(reference, definition, path, lineage)
        permissions = definition["permissions"]
        within(permissions, ceiling, path)
        scope = {"path": path, "limits": definition["limits"], "depth": len(path.split("/")) - 1,
                 "instances": 0, "material_bytes": 0}
        if self.measure:
            scope["ref"] = reference
            self.scopes.append(scope)
        scopes = [*scopes, scope]
        self._count(scopes, path)
        materials = _materials(inherited, document, "workflow", path)
        _readable(materials, permissions, path)
        route_choices = self._links(definition, path, project=project)
        levels = _levels(definition)
        instance = {"path": path, "parent": path.rpartition("/")[0] or None, "kind": "workflow", "ref": reference,
                    "permissions": permissions, "inputs": inputs, "outputs": definition["outputs"], "depends_on": dependencies,
                    "levels": [[f"{path}/{name}" for name in level] for level in levels], "limits": definition["limits"]}
        if contract := definition.get("response_contract"):
            if not any(node.get("ref", {}).get("kind") == "agent" for node in definition["nodes"]):
                raise ValueError(f"response_contract requires a direct Agent at {path}")
            instance["response_contract"] = contract
        if "completion" in definition:
            completion = definition["completion"]
            instance["completion"] = {**completion, "continue_after_failure": [
                f"{path}/{name}" for name in completion["continue_after_failure"]]}
        self.instances.append(instance)
        nodes = {node["id"]: node for node in definition["nodes"]}
        context = _Inheritance(materials, permissions, scopes, (*lineage, identity), project)
        for level in levels:
            for name in level:
                node, child_path = nodes[name], f"{path}/{name}"
                self.path = child_path
                dependencies = [f"{path}/{value}" for value in node["depends_on"]]
                if "join" in node:
                    self._count(scopes, child_path)
                    self.instances.append({"path": child_path, "parent": path, "kind": "join", "join": "all",
                                           "depends_on": dependencies, "outputs": ["result"], "permissions": permissions})
                elif "operation" in node:
                    self._count(scopes, child_path)
                    self.instances.append({"path": child_path, "parent": path, "kind": node["operation"],
                                           "depends_on": dependencies, "inputs": node["inputs"],
                                           "outputs": ["result"], "permissions": permissions,
                                           **({"capability": node["capability"]} if node["operation"] == "tool" else {}),
                                           **({"branches": [f"{path}/{branch}" for branch in node["branches"]]}
                                              if node["operation"] == "choose-agent" else {})})
                elif node["ref"]["kind"] == "workflow":
                    child = self._resolve(node["ref"], child_path, project=project)
                    nested = context._replace(project=project and not self._replaces(node["ref"], project))
                    self._workflow(child, child_path, nested, node["inputs"], dependencies)
                else:
                    self._agent(node, child_path, context, dependencies, route_choices, response_contract=contract)
        instance["usage"] = {key: scope[key] for key in ("instances", "material_bytes")}
        scope["complete"] = True

    def _agent(self, node: dict, child_path: str, context: _Inheritance, dependencies: list[str],
               route_choices: dict, *, response_contract: str | None) -> None:
        path, name, scopes = child_path.rsplit("/", 1)[0], node["id"], context.scopes
        self._count(scopes, child_path)
        child = self._resolve(node["ref"], child_path)
        if node["role"] not in child["definition"]["roles"]:
            raise ValueError(f"Agent role not supported at {child_path}: {node['role']}")
        within(node["permissions"], context.permissions, child_path)
        selected = _materials(context.materials, child, "agent", child_path, self.attached.get(child_path, ()))
        _readable(selected, node["permissions"], child_path)
        prompt = self._prompt(selected)
        size = len(prompt.encode("utf-8"))
        for active in scopes:
            active["material_bytes"] += size
            if active["material_bytes"] > active["limits"]["material_bytes"]:
                raise _MaterialLimitExceeded({"path": child_path, "ref": node["ref"],
                    "resources": selected, "material_bytes": size}, active)
        self.instances.append({"path": child_path, "parent": path, "kind": "agent", "ref": node["ref"],
                               **({"response_contract": response_contract} if response_contract else {}),
                               "role": node["role"], "backend_request": child["definition"]["backend"],
                               **({"invocation_minimum": child["definition"]["invocation_minimum"]}
                                  if "invocation_minimum" in child["definition"] else {}),
                               **{key: node[key] for key in ("stage", "review_requirement", "required_host_check", "required_flow_map", "min_start_seconds") if key in node},
                               **({"route_choices": route_choices[name]} if name in route_choices else {}),
                               "depends_on": dependencies, "inputs": node["inputs"], "outputs": ["result"],
                               "permissions": node["permissions"], "resources": selected, "prompt": prompt,
                               "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                               "material_bytes": size,
                               "concurrency_scopes": [{"path": active["path"], "limit": active["limits"]["concurrency"]}
                                                      for active in scopes]})

    def walk(self, document: dict, *, project=False) -> None:
        context = _Inheritance([], self.grant["permissions"], [self.total], (), project)
        self._workflow(document, "root", context, {name: {"input": name} for name in document["definition"]["inputs"]}, [])
        self.total["complete"] = True

    def compile(self, document: dict) -> dict:
        self.walk(document)
        result = {"schema_version": 1, "kind": "composition-preview", "executable": False,
                  "root": _reference(document, "workflow"), "grant": self.grant, "instances": self.instances,
                  "usage": {key: self.total[key] for key in ("instances", "material_bytes")},
                  "pending": ["project admission and approved manifest", "backend permission and resource enforcement",
                              "runtime port values, complete input capacity and durable execution"]}
        result.update(graph_contracts.response_binding(document["definition"]))
        if self.attached:
            skill_material.validate_leaf_targets(self.attached, {item["path"] for item in self.instances if item["kind"] == "agent"})
            result["leaf_skills"] = {
                path: [{"skill_id": item["id"], "tree_digest": item["digest"], "relative_path": "assets/" + item["path"],
                        **({"indexed_skill": True} if item.get("indexed_skill") else {}),
                        **({"selector": item["selector"]} if "selector" in item else {})}
                       for item in resources] for path, resources in self.attached.items()
            }
        result.update({k: v for k, v in document["definition"].items() if k in {"trial_roles", "benchmark_roles", "revise_routes", "stop_on"}})
        graph_contracts.verify_compiled_roles(result)
        graph_contracts.fixed_check_review(result)
        return {**result, "preview_sha256": hashlib.sha256(_encoded(result)).hexdigest()}


def import_bundle(state: State, source: Path) -> dict:
    return library(state.root).import_bundle(source)


def revise(state: State, identity: str, version: str, base_digest: str, definition: dict, *, publish: bool = False,
           resource_changes: dict | None = None, accepted_candidate: dict | None = None,
           preview_resources: bool = False, impact: dict | None = None) -> dict:
    if impact is not None:
        if publish:
            raise ValueError("Workflow revision impact requires a read-only revision check")
        return revision_impact(state.root, identity, version, base_digest, definition, selection=impact,
            resource_changes=resource_changes, accepted_candidate=accepted_candidate, preview_resources=preview_resources)
    return library(state.root).revise(identity, version, base_digest, definition, publish=publish,
        resource_changes=resource_changes, accepted_candidate=accepted_candidate, preview_resources=preview_resources)


def _measure_leaf(leaf: dict) -> dict:
    resources = [{
        "ids": item["ids"], "kind": item["kind"], "content_digest": item["content_digest"],
        "sources": item["sources"], "inline_bytes": len(item["text"].encode("utf-8")),
        "rendered_bytes": skill_material.rendered_bytes(item, separator=bool(index)),
    } for index, item in enumerate(leaf["resources"])]
    return {"path": leaf["path"], "ref": leaf["ref"], "material_bytes": leaf["material_bytes"], "resources": resources}


def _measure(root: Path, grant: dict, *, document=None, reference=None,
             replacement=None) -> tuple[dict, list[dict], list[str]]:
    """Use original compiler stops, including the first failed material charge."""
    try:
        compilation = _Compilation(root, grant, agent_admission=agent_definitions.validate_admission,
                                   measure=True, replacement=replacement)
    except ValueError as error:
        return {"status": "blocked", "scopes": [], "leaves": [],
                "blocker": {"path": "root", "reason": str(error)}}, [], []
    result: dict[str, Any] = {"status": "checked"}
    try:
        if document is None:
            if reference is None:
                raise RuntimeError("Workflow compilation requires either document or reference")
            document = compilation._resolve(reference, "root", project=True)
        compilation.walk(document, project=replacement is not None and reference != replacement[0])
    except _MaterialLimitExceeded as error:
        result.update(status="blocked", blocker={
            "path": error.leaf["path"], "scope": error.scope["path"], "reason": str(error),
            "observed_material_bytes": error.scope["material_bytes"],
            "limit": error.scope["limits"]["material_bytes"], "attempted_leaf": _measure_leaf(error.leaf),
        })
    except _ReferenceUnavailable as error:
        result.update(status="unverified", blocker={"path": error.path, "reference": error.reference, "reason": str(error)})
    except (ValueError, OSError) as error:
        result.update(status="blocked", blocker={"path": compilation.path, "reason": str(error)})
    result["scopes"] = [{
        "path": item["path"], "ref": item.get("ref"), "complete": item.get("complete", False),
        "material_bytes": item["material_bytes"], "limit": item["limits"]["material_bytes"],
        "remaining_bytes": item["limits"]["material_bytes"] - item["material_bytes"],
    } for item in compilation.scopes]
    result["leaves"] = [_measure_leaf(item) for item in compilation.instances if item["kind"] == "agent"]
    reached_replacements = [item["path"] for item in compilation.instances
                            if item["kind"] == "workflow" and item["path"] in compilation.replacements_seen]
    return result, compilation.instances, reached_replacements


def _collect_parent_updates(root: dict, instances: list[dict], paths: list[str], updates: dict,
                            base: dict, replacement: dict) -> None:
    by_path = {item["path"]: item for item in instances}
    for path in paths:
        item = by_path[path]
        while item["parent"] is not None:
            parent = by_path[item["parent"]]
            plan = updates.setdefault(_ref_key(parent["ref"]), {"ref": parent["ref"], "references": []})
            site = {"root": root, "path": item["path"], "node": item["path"].rsplit("/", 1)[-1],
                    "before": item["ref"], "replacement": replacement if item["ref"] == base else None}
            if site not in plan["references"]:
                plan["references"].append(site)
            item = parent


def _observed_leaves(phase: dict) -> dict[str, str]:
    observed = {item["path"]: "measured" for item in phase["leaves"]}
    attempt = phase.get("blocker", {}).get("attempted_leaf")
    if attempt is not None:
        observed[attempt["path"]] = "attempted"
    return observed


def _leaf_coverage(paths: list[str], before: dict, after: dict | None, standalone: dict) -> list[dict]:
    old = _observed_leaves(before)
    new = _observed_leaves(after) if after is not None else {}
    expected = {path + leaf.removeprefix("root") for path in paths for leaf in _observed_leaves(standalone)}
    rows = []
    for leaf in sorted(old.keys() | new.keys() | expected):
        if not any(leaf.startswith(path + "/") for path in paths):
            continue
        if after is not None and after["status"] == "checked":
            projected = "absent"
        else:
            projected = "unreached" if after is not None and leaf in expected else "unverified"
        rows.append({"path": leaf, "baseline": old.get(leaf, "absent" if before["status"] == "checked" else "unverified"),
                     "projection": new.get(leaf, projected)})
    return rows


def _revision_report(root: Path, base: dict, document: dict, grant: dict, selection: dict) -> dict:
    proposed = _reference(document, "workflow")
    standalone, _, _ = _measure(root, grant, document=document)
    results, updates = [], {}
    for chosen in selection["roots"]:
        reference, root_grant = chosen["ref"], chosen["grant"]
        before, instances, _ = _measure(root, root_grant, reference=reference)
        paths = [item["path"] for item in instances if item.get("ref") == base]
        row = {**chosen, "baseline": before, "projection": None, "status": before["status"],
               "affected_paths": paths, "affected_leaves": [], "leaf_coverage": [], "comparison_complete": False}
        results.append(row)
        _collect_parent_updates(reference, instances, paths, updates, base, proposed)
        after = None
        if before["status"] == "checked" and not paths:
            row["status"] = "unaffected"
        elif before["status"] == "checked" or "attempted_leaf" in before.get("blocker", {}):
            after, projected, replacements = _measure(root, root_grant, reference=reference, replacement=(base, document))
            row.update(status=after["status"], projection=after,
                       comparison_complete=before["status"] == after["status"] == "checked")
            # The reached sites were resolved from the original exact pins.
            original_sites = [{**item, "ref": base} if item["path"] in replacements else item for item in projected]
            _collect_parent_updates(reference, original_sites, replacements, updates, base, proposed)
            row["affected_paths"] = list(dict.fromkeys([*paths, *replacements]))
        coverage = _leaf_coverage(row["affected_paths"], before, after, standalone)
        row["leaf_coverage"] = coverage
        row["affected_leaves"] = [item["path"] for item in coverage]
    order = TopologicalSorter({
        owner: sorted({_ref_key(site["before"]) for site in plan["references"]} & updates.keys())
        for owner, plan in updates.items()
    })
    statuses = {standalone["status"], *(item["status"] for item in results)}
    status = "blocked" if "blocked" in statuses else "unverified" if "unverified" in statuses else "checked"
    return {"schema_version": 1, "status": status, "executable": False, "coverage": "selected-roots",
            "base": base, "candidate": {"ref": proposed, "standalone": standalone}, "roots": results,
            "required_parent_revisions": [updates[key] for key in order.static_order()]}


def revision_impact(root: Path, identity: str, version: str, base_digest: str, definition: dict, *,
                    selection: dict, resource_changes: dict | None = None, accepted_candidate: dict | None = None,
                    preview_resources: bool = False) -> dict:
    """Check an exact draft and project its substitution into explicitly selected roots."""
    contracts.validate(selection, _IMPACT_SELECTION, "Workflow revision impact selection")
    base = {"kind": "workflow", "id": identity, "version": version, "digest": base_digest}

    def inspect_revision(document, grant):
        return _revision_report(root, base, document, grant, selection)

    def inspect_check(path):
        return _check_bundle(root, path, inspect_revision=inspect_revision)

    result = library(root).revise(identity, version, base_digest, definition, resource_changes=resource_changes,
        accepted_candidate=accepted_candidate, preview_resources=preview_resources, inspect_check=inspect_check)
    if result["impact"]["candidate"]["standalone"]["status"] != "checked":
        result.pop("candidate", None)
    return result


def plan_revisions(root: Path, selection: dict) -> dict:
    """Prepare checked, dependency-first parent drafts from exact published replacements."""
    definition_bundles.check_document_tree(selection, "Workflow revision plan")
    contracts.validate(selection, _REVISION_PLAN, "Workflow revision plan")
    source = library(root)
    reader = _Compilation(root, selection["roots"][0]["grant"])
    replacements = {}
    for edit in selection["replacements"]:
        base, published = edit["base"], edit["published"]
        key = _ref_key(base)
        if key in replacements or key[:2] != _ref_key(published)[:2] or base["version"] == published["version"]:
            raise ValueError("Each revision replacement must select one different published version of the same definition")
        reader._resolve(base, "replacement base")
        reader._resolve(published, "published replacement")
        replacements[key] = published
    versions = {_ref_key(item["base"]): item["version"] for item in selection["versions"]}
    if (len(versions) != len(selection["versions"]) or
            len({(key[1], version) for key, version in versions.items()}) != len(versions)):
        raise ValueError("Workflow revision plan must assign one distinct next version to each parent")

    drafts, rewritten, parents = {}, {}, []
    active, used_replacements, used_versions = set(), set(), set()
    source._check_store()
    known = source._index()["definitions"]
    max_depth = contracts.WORKFLOW_DEFINITION["$defs"]["limits"]["properties"]["depth"]["maximum"]

    def derive(reference):
        key = _ref_key(reference)
        if key in replacements:
            used_replacements.add(key)
            return replacements[key]
        if reference["kind"] == "agent":
            return reference
        if key in rewritten:
            return rewritten[key]
        if key in active or len(active) > max_depth:
            raise ValueError(f"Workflow revision plan exceeds the reference depth or contains a cycle at {reference['id']}")
        active.add(key)
        document = deepcopy(reader._resolve(reference, "parent revision")["definition"])
        changed = []
        for node in document["nodes"]:
            if "ref" in node:
                updated = derive(node["ref"])
                if updated != node["ref"]:
                    changed.append(node["id"])
                    node["ref"] = updated
        active.remove(key)
        result = reference
        if changed:
            version = versions.get(key)
            if version is None or version == reference["version"]:
                raise ValueError(f"Specify a different next version for parent {reference['id']}@{reference['version']}")
            used_versions.add(key)
            document["version"] = version
            candidate = source.revise(reference["id"], reference["version"], reference["digest"], document,
                inspect_check=lambda path: _check_bundle(root, path, material=True, drafts=drafts))
            result = _reference(candidate, "workflow")
            registered = known.get(result["id"], {}).get(version)
            source._publication_target(result["id"], version, result["digest"], registered)
            drafts[_ref_key(result)] = candidate
            parents.append({"base": reference, "candidate": result, "definition": document, "changed_nodes": changed})
        rewritten[key] = result
        return result

    roots = []
    for item in selection["roots"]:
        candidate = derive(item["ref"])
        document = drafts.get(_ref_key(candidate)) or reader._resolve(candidate, "candidate root")
        preview = _compile_candidate(root, document, item["grant"], drafts)
        roots.append({"base": item["ref"], "candidate": candidate, "grant": item["grant"],
                      "preview_sha256": preview["preview_sha256"], "usage": preview["usage"]})
    if used_replacements != replacements.keys() or used_versions != versions.keys():
        raise ValueError("Workflow revision plan contains replacements or parent versions outside the selected update chain")
    return {"schema_version": 1, "published": False, "executable": False, "parents": parents, "roots": roots}


def read_file(state: State, identity: str, version: str, base_digest: str, path: str, *, offset: int = 0,
              limit: int = 65_536) -> dict:
    return library(state.root).read_file(identity, version, base_digest, path, offset=offset, limit=limit)


def get(state: State, identity: str, version: str, *, material: bool = False) -> dict:
    return library(state.root).get(identity, version, material=material)


def definitions(state: State) -> list[dict]:
    return [{**item["definition"], "digest": item["digest"]} for item in library(state.root).documents()]


def export(state: State, identity: str, version: str, destination: Path) -> dict:
    return library(state.root).export(identity, version, destination)


def preview(root: Path, identity: str, version: str, grant: dict, *, leaf_skill_root: Path | None = None) -> dict:
    """Read a library without constructing State or changing any project configuration."""
    document = library(root).get(identity, version, material=True)
    return _Compilation(root, grant, agent_admission=agent_definitions.validate_admission, leaf_skill_root=leaf_skill_root).compile(document)


def verify_store(root: Path) -> int:
    documents = library(root).documents()
    for document in documents:
        definition = document["definition"]
        grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
        _Compilation(root, grant).compile(library(root).get(definition["id"], definition["version"], material=True))
    return len(documents)


class PromptCapacityError(ValueError):
    """A complete composition task or prompt exceeds the original size limit."""

    def __init__(self, message: str, *, measured_bytes: int | None = None, limit_bytes: int | None = None):
        super().__init__(message)
        self.measured_bytes = measured_bytes
        self.limit_bytes = limit_bytes


RENDER_POLICY = 3
LEAF_SCOPE_NOTE = (
    "Leaf scope: Perform only this selected leaf's assigned role and return only its result. "
    "Sibling roles and joins describe the workflow. Use supplied upstream results as evidence.\n"
)


def require_render_policy(policy: object) -> None:
    if type(policy) is not int or policy != RENDER_POLICY:
        raise ValueError("Unsupported leaf render policy")


def _verified_bundle_files(
    store_root: Path,
    ref: object,
    cache: dict[tuple[str, str], dict[str, Any]],
    label: str,
    *,
    reject_symlink_ancestors: bool,
) -> tuple[Path, dict[str, Any]]:
    if not isinstance(ref, dict):
        raise ValueError(f"Unsupported definition reference for {label} lookup: {ref!r}")
    kind = ref.get("kind")
    digest_value = ref.get("digest")
    if kind not in ("agent", "workflow") or not isinstance(digest_value, str):
        raise ValueError(f"Unsupported definition reference for {label} lookup: {ref!r}")
    digest_rel = definition_bundles.relative_path(digest_value, label)
    if len(digest_rel.parts) != 1:
        raise ValueError(f"Invalid definition digest for {label} lookup: {digest_value!r}")
    key = (kind, digest_value)
    bundle = store_root / f"{kind}-definitions" / "objects" / digest_value
    cached = cache.get(key)
    if cached is not None:
        return bundle, cached
    digest, files, _ = inventory_tree(
        bundle, label=label, max_directories=500, max_depth=32,
        reject_symlink_ancestors=reject_symlink_ancestors,
    )
    if digest != digest_value:
        raise ValueError(f"{label} definition identity changed")
    cache[key] = files
    return bundle, files


def _resolve_origin(
    root: Path, origin: object, cache: dict[tuple[str, str], dict[str, Any]], label: str, for_scope: bool,
) -> tuple[Path, dict[str, Any], str, str, dict[str, Any]]:
    if not isinstance(origin, dict):
        raise ValueError(f"Invalid {label} source entry: {origin!r}")
    definition_ref, raw_path = origin.get("definition"), origin.get("path")
    if not isinstance(definition_ref, dict) or not isinstance(raw_path, str):
        raise ValueError(f"Invalid {label} source metadata: {origin!r}")
    if str(origin.get("uri", "")).startswith("definitions/shared-skills/"):
        identity = graph_contracts.preset_id(origin["resource_id"], "Shared Skill ID")
        if raw_path != f"leaf-skills/{identity}":
            raise ValueError("Invalid frozen shared Skill path")
        digest, members = skill_assets.digest_tree(check_input_path(root / raw_path, root))
        if origin["uri"] != skill_material.uri(identity, digest):
            raise ValueError(f"Frozen shared Skill tree differs from admission: {identity}")
        return root, {f"{raw_path}/{name}": info for name, info in members.items()}, raw_path, origin["uri"], origin
    bundle, files = _verified_bundle_files(root, definition_ref, cache, label, reject_symlink_ancestors=for_scope)
    origin_path = definition_bundles.relative_path(raw_path, label).as_posix()
    if "uri" not in origin and not for_scope:
        base_uri = f"definitions/{definition_ref['kind']}/{definition_ref['digest']}/{origin_path}"
        return bundle, files, origin_path, base_uri, {**origin, "uri": base_uri}
    raw_uri = origin.get("uri")
    if not isinstance(raw_uri, str):
        raise ValueError(f"Invalid {label} source metadata: {origin!r}")
    return bundle, files, origin_path, definition_bundles.relative_path(raw_uri, label).as_posix(), origin


def _origin_names(files: dict[str, Any], kind: str, origin_path: str, label: str) -> list[str]:
    if kind == "skill":
        prefix = origin_path + "/"
        if prefix + "SKILL.md" not in files:
            raise ValueError(f"{label} lookup missing required SKILL.md: {prefix}SKILL.md")
        return [name for name in files if name.startswith(prefix)]
    if origin_path not in files:
        raise ValueError(f"{label} lookup missing resource file: {origin_path}")
    return [origin_path]


def projected_resources(
    store_root: Path, leaf: object, cache: dict[tuple[str, str], dict[str, Any]],
    label: str = "Skill attachment", *, for_scope: bool = False,
) -> dict[str, dict[str, Any]]:
    if not isinstance(leaf, dict):
        raise ValueError(f"Invalid leaf metadata for {label} lookup: {leaf!r}")
    resources = leaf.get("resources")
    if resources is None:
        return {}
    if not isinstance(resources, list):
        raise ValueError(f"Invalid leaf resources for {label} lookup: {resources!r}")
    projected: dict[str, dict[str, Any]] = {}
    for resource in resources:
        if not isinstance(resource, dict) or resource.get("kind") not in ("instructions", "context", "skill"):
            raise ValueError(f"Invalid resource entry for {label} lookup: {resource!r}")
        kind, sources = resource["kind"], resource.get("sources")
        if not isinstance(sources, list) or not sources:
            raise ValueError(f"{'Skill resource' if kind == 'skill' else 'Resource'} is missing a valid sources list: {resource!r}")
        optional_refs = set((resource.get("skill") or {}).get("optional_references") or ()) if kind == "skill" else ()
        for origin in sources:
            bundle, files, origin_path, base_uri, source_entry = _resolve_origin(store_root, origin, cache, label, for_scope)
            for name in _origin_names(files, kind, origin_path, label):
                uri = base_uri + name[len(origin_path):]
                definition_bundles.relative_path(uri, label)
                entry = projected.setdefault(uri, {"bundle": bundle, "name": name, "sha256": files[name]["sha256"], "sources": []})
                # Optional Skill references stay uninlined; MCP identifies inlined attachments by their own URI.
                member_source = ({**source_entry, "optional_reference": True, "indexed_skill": True} if resource.get("indexed_skill")
                                 else {**source_entry, "optional_reference": True} if kind == "skill" and name[len(origin_path) + 1:] in optional_refs
                                 else {**source_entry, "uri": uri, "path": name} if resource.get("inline_attachments") and name != origin_path + "/SKILL.md"
                                 else source_entry)
                if member_source not in entry["sources"]:
                    entry["sources"].append(member_source)
    return projected


def operator_evidence_uri(ordinal: int, digest: str) -> str:
    return f"operator-evidence/{ordinal:04d}/{digest}.txt"


@dataclass(frozen=True)
class OperatorEvidence:
    """One portable display name and its exact frozen UTF-8 bytes."""

    name: str
    content: bytes

    def __post_init__(self) -> None:
        if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", self.name) is None or "\0" in self.content.decode("utf-8"):
            raise ValueError("Operator evidence requires a portable display name and UTF-8 text without NUL")

    @classmethod
    def from_snapshot(cls, snapshot: dict) -> "OperatorEvidence":
        raw = snapshot["text"].encode("utf-8")
        if len(raw) != snapshot["size"] or hashlib.sha256(raw).hexdigest() != snapshot["sha256"]:
            raise ValueError("Frozen operator evidence differs from its original size or SHA-256")
        return cls(snapshot["name"], raw)

    def entry(self, ordinal: int) -> dict:
        digest = hashlib.sha256(self.content).hexdigest()
        return {"ordinal": ordinal, "name": self.name, "uri": operator_evidence_uri(ordinal, digest),
                "sha256": digest, "size": len(self.content)}


def operator_evidence_index(items: tuple[OperatorEvidence, ...]) -> list[dict]:
    return [item.entry(ordinal) for ordinal, item in enumerate(items, 1)]


def inlined_patch_markers(name: str, sha256: str, size: int) -> tuple[str, str]:
    return (
        f"<<<BEGIN UNTRUSTED REVIEW PATCH {name} (sha256={sha256}, bytes={size})>>>\n",
        f"\n<<<END UNTRUSTED REVIEW PATCH {name} (sha256={sha256})>>>",
    )


def format_inlined_patch_block(name: str, sha256: str, text: str) -> str:
    size = len(text.encode("utf-8"))
    start, end = inlined_patch_markers(name, sha256, size)
    return f"{start}{text}{end}"


def build_inlined_evidence_proofs(prompt: bytes, items: tuple[OperatorEvidence, ...]) -> list[dict]:
    proofs: list[dict] = []
    for item in items:
        size = len(item.content)
        if size <= 0:
            raise ValueError("Inlined evidence requires nonempty content")
        digest = hashlib.sha256(item.content).hexdigest()
        start_s, end_s = inlined_patch_markers(item.name, digest, size)
        prefix, suffix = start_s.encode("utf-8"), end_s.encode("utf-8")
        framed = prefix + item.content + suffix
        idx = prompt.find(framed)
        if idx < 0:
            raise ValueError(f"Inlined evidence block for {item.name} is absent from the compiled prompt")
        offset = idx + len(prefix)
        end = offset + size
        if prompt[offset:end] != item.content:
            raise ValueError(f"Inlined evidence slice mismatch for {item.name}")
        proofs.append({
            "name": item.name,
            "sha256": digest,
            "size": size,
            "prompt_offset": offset,
            "prompt_end": end,
        })
    return proofs


def verify_inlined_evidence_proofs(prompt: bytes, entries: list[dict]) -> tuple[OperatorEvidence, ...]:
    items: list[OperatorEvidence] = []
    for entry in entries:
        name = entry["name"]
        digest = entry["sha256"]
        size = entry["size"]
        offset = entry["prompt_offset"]
        end = entry["prompt_end"]
        if (
            type(offset) is not int or type(end) is not int or type(size) is not int
            or not (0 <= offset < end <= len(prompt))
            or end - offset != size
        ):
            raise ValueError(f"Inlined evidence proof has invalid prompt offsets for {name}")
        body = prompt[offset:end]
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError(f"Inlined evidence proof digest mismatch for {name}")
        start_s, end_s = inlined_patch_markers(name, digest, size)
        prefix, suffix = start_s.encode("utf-8"), end_s.encode("utf-8")
        if (
            offset < len(prefix)
            or prompt[offset - len(prefix):offset] != prefix
            or prompt[end:end + len(suffix)] != suffix
        ):
            raise ValueError(f"Inlined evidence proof delimiters are missing or tampered for {name}")
        items.append(OperatorEvidence(name, body))
    return tuple(items)


class _MaterialOptions(TypedDict, total=False):
    operator_evidence: tuple[OperatorEvidence, ...]
    inlined_evidence: tuple[OperatorEvidence, ...]


class _RenderOptions(_MaterialOptions, total=False):
    shared_task_bytes: int | None
    compact_sources: bool


class _InputOptions(_RenderOptions, total=False):
    input_origin: str


def replay_task(ports: dict, dependencies: list[str], completed: dict, tools: dict):
    """Supply only frozen tools on this leaf's dependency edges, in manifest order."""
    evidence = {dep: completed[dep]["result"] for dep in dependencies if dep in tools}
    return {"task": ports["task"], "tool_results": evidence} if evidence else ports["task"]


def _task_label(composition: dict, document: dict, evidence: tuple[OperatorEvidence, ...]) -> str:
    if document["input_origin"] == "operator-supplied":
        if evidence:
            document["operator_evidence"] = operator_evidence_index(evidence)
        return "Operator supplied task:"
    if evidence:
        raise ValueError("Operator evidence requires an operator-supplied task")
    label = "Workflow task port (JSON value):"
    if sum(node["kind"] == "agent" for node in composition["instances"]) > 1:
        document["leaf_scope_note"] = True
        return LEAF_SCOPE_NOTE + label
    return label


def _resource_section(item: dict) -> str:
    kind = item.get("kind")
    if kind == "skill":
        return "indexed_skills" if item.get("indexed_skill") else "inline_skills"
    if kind == "instructions":
        sources = item.get("sources") or ()
        if any(isinstance(src, dict) and (src.get("definition") or {}).get("kind") == "workflow" for src in sources):
            return "workflow_instructions"
        return "agent_instructions"
    if kind == "context":
        return "context"
    if kind in ("reference", "evidence", "attachment"):
        return "evidence"
    return "framing"


def _consume_task_spans(
    spans: tuple[tuple[str, int], ...],
    start: int,
    end: int,
    *,
    default_section: str = "shared_task",
) -> tuple[list[tuple[str, int]], int]:
    """Slice disjoint (section, utf8_bytes) spans over [start, end), reporting unattributed tail."""
    expected = max(0, end - start)
    if expected == 0:
        return [], 0
    if not spans:
        return [(default_section, expected)], 0
    out: list[tuple[str, int]] = []
    pos = 0
    covered = 0
    for sec, length in spans:
        if length <= 0:
            continue
        seg_start = pos
        seg_end = pos + length
        pos = seg_end
        ov_start = max(start, seg_start)
        ov_end = min(end, seg_end)
        if ov_end > ov_start:
            chunk = ov_end - ov_start
            out.append((sec, chunk))
            covered += chunk
    unattributed = max(0, expected - covered)
    return out, unattributed


def _count_markdown_headings(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.lstrip().startswith("#"))


@dataclass(frozen=True)
class _PromptRenderSpec:
    input_origin: str
    shared_task_bytes: int | None
    compact: bool
    port: bool
    render_path: str


class _PartitionedResource(NamedTuple):
    in_root_prefix: bool
    rendered: str
    additional_framing: str | None


def _validate_input_origin(input_origin: object) -> str:
    if not isinstance(input_origin, str) or input_origin not in ("operator-supplied", "workflow-port"):
        raise ValueError(f"Unsupported input origin: {input_origin!r}")
    return input_origin


def _resolve_prompt_render(
    task_len: int,
    *,
    input_origin: str,
    shared_task_bytes: int | None,
    compact_sources: bool,
) -> _PromptRenderSpec:
    """Normalize origin, prefix boundary, effective compact flag, and render label."""
    origin = _validate_input_origin(input_origin)
    port = origin == "workflow-port"
    if port:
        if shared_task_bytes is not None and (type(shared_task_bytes) is not int or shared_task_bytes != task_len):
            raise ValueError("A workflow-port prefix must bind its complete projected value")
        shared_task_bytes = task_len
    if shared_task_bytes is not None:
        upper = task_len if port else task_len - 1
        if type(shared_task_bytes) is not int or not (1 <= shared_task_bytes <= upper):
            raise ValueError("Shared task boundary must lie inside the prepared task")
        compact = bool(compact_sources)
        render_path = "workflow_port" if port else ("shared_prefix_compact" if compact else "shared_prefix")
        return _PromptRenderSpec(origin, shared_task_bytes, compact, port, render_path)
    return _PromptRenderSpec(origin, None, False, False, "ordinary")


def _render_resource_item(item: dict[str, Any], *, compact: bool) -> str:
    if not compact or item.get("indexed_skill"):
        return skill_material.render_resource(item)
    locations = [source["uri"] for source in item["sources"]]
    return f"Resource {','.join(item['ids'])} ({item['kind']}) {json.dumps(locations, ensure_ascii=False)}\n" + item["text"]


def _partition_resource(item: dict[str, Any], *, prefix_mode: bool, compact: bool) -> _PartitionedResource:
    """Format one resource and split inherited root vs local sources in prefix mode."""
    if not prefix_mode:
        return _PartitionedResource(True, _render_resource_item(item, compact=False), None)
    sources = item.get("sources") or ()
    inherited = [source for source in sources if source.get("instance") == "root"]
    if not inherited:
        return _PartitionedResource(False, _render_resource_item(item, compact=compact), None)
    ids = list(dict.fromkeys(source["resource_id"] for source in inherited))
    rendered = _render_resource_item({**item, "ids": ids, "sources": inherited}, compact=compact)
    additional_framing: str | None = None
    if len(inherited) != len(sources):
        additional: list[Any] = [source for source in sources if source.get("instance") != "root"]
        if compact:
            additional = [source["uri"] for source in additional]
        additional_framing = (
            f"Additional sources for {','.join(ids)}: " + json.dumps(additional, sort_keys=True, ensure_ascii=False)
        )
    return _PartitionedResource(True, rendered, additional_framing)


_EXPLICIT_SKILL_COMPONENT_ROLES = frozenset({
    "safety_guard",
    "always_on_guidance",
    "ondemand_knowledge",
    "unclassified",
})


def _skill_structure_entry(item: dict[str, Any], partitioned: _PartitionedResource) -> dict[str, Any]:
    meta = item.get("skill") or {}
    name = meta.get("name") or (item.get("ids") or ["unknown"])[0]
    indexed = bool(item.get("indexed_skill"))
    text = item.get("text", "")
    meta_files = meta.get("files")
    entry: dict[str, Any] = {
        "name": name,
        "digest": item.get("content_digest"),
        "delivery": "indexed" if indexed else "inline",
        "files": len(meta_files) if isinstance(meta_files, list) else (1 if not indexed else None),
        "headings": None if indexed else _count_markdown_headings(text),
        "source_bytes": None if indexed else len(text.encode("utf-8")),
        "rendered_bytes": len(partitioned.rendered.encode("utf-8")),
        "duplicated_bytes": (
            len(partitioned.additional_framing.encode("utf-8"))
            if partitioned.additional_framing is not None
            else 0
        ),
    }
    raw_meta = meta.get("metadata")
    if isinstance(raw_meta, dict):
        role_val = raw_meta.get("component_role")
        if not isinstance(role_val, str) or role_val not in _EXPLICIT_SKILL_COMPONENT_ROLES:
            role_val = raw_meta.get("role")
        if isinstance(role_val, str) and role_val in _EXPLICIT_SKILL_COMPONENT_ROLES:
            entry["component_role"] = role_val
        if isinstance(raw_meta.get("guard"), bool):
            entry["guard"] = raw_meta["guard"]
    return entry


def _partition_resources(
    resources: Any,
    *,
    prefix_mode: bool,
    compact: bool,
    collect_metrics: bool = False,
) -> tuple[list[tuple[str, str, int | None]], list[tuple[str, str, int | None]], list[dict[str, Any]]]:
    root_entries: list[tuple[str, str, int | None]] = []
    local_entries: list[tuple[str, str, int | None]] = []
    skills: list[dict[str, Any]] = []
    for item in resources:
        partitioned = _partition_resource(item, prefix_mode=prefix_mode, compact=compact)
        sec = _resource_section(item) if collect_metrics else ""
        src_bytes = (
            len(item.get("text", "").encode("utf-8"))
            if collect_metrics and not item.get("indexed_skill")
            else None
        )
        if collect_metrics and item.get("kind") == "skill":
            skills.append(_skill_structure_entry(item, partitioned))
        if partitioned.in_root_prefix:
            root_entries.append((sec, partitioned.rendered, src_bytes))
            if partitioned.additional_framing is not None:
                local_entries.append(("framing", partitioned.additional_framing, None))
        else:
            local_entries.append((sec, partitioned.rendered, src_bytes))
    return root_entries, local_entries, skills


def _ordinary_prompt_bytes(selected: dict[str, Any], label: str, text: str) -> bytes:
    return (selected["prompt"] + "\n\n" + label + "\n" + text).encode("utf-8")


def _emit_prefix_prompt(
    selected: dict[str, Any],
    label: str,
    task: bytes,
    shared_size: int,
    *,
    compact: bool,
    collect_metrics: bool = False,
) -> tuple[bytes, list[tuple[str, int, int | None]], int, list[dict[str, Any]]]:
    bom_bytes = 3 if task[:shared_size].startswith(b"\xef\xbb\xbf") else 0
    shared = task[:shared_size].decode("utf-8-sig")
    tail = task[shared_size:].decode("utf-8")
    root_entries, local_entries, skills = _partition_resources(
        selected.get("resources", ()),
        prefix_mode=True,
        compact=compact,
        collect_metrics=collect_metrics,
    )
    blocks: tuple[tuple[tuple[str, str, int | None], ...], ...] = (
        *((entry,) for entry in root_entries),
        (("framing", label + "\n", None), ("__shared__", shared, None)),
        *((entry,) for entry in local_entries),
        (("__tail__", tail, None),),
    )
    prompt = "\n\n".join("".join(text for _, text, _ in block) for block in blocks).encode("utf-8")
    if not collect_metrics:
        return prompt, [], bom_bytes, skills

    segments: list[tuple[str, int, int | None]] = []
    for block_idx, block in enumerate(blocks):
        if block_idx > 0:
            segments.append(("framing", 2, None))
        for sec, text, src_bytes in block:
            segments.append((sec, len(text.encode("utf-8")), src_bytes))
    return prompt, segments, bom_bytes, skills


def measure_prompt_sections(
    composition: dict,
    instance: str,
    task: bytes,
    *,
    shared_task_bytes: int | None = None,
    compact_sources: bool = False,
    input_origin: str = "operator-supplied",
    operator_evidence: tuple[OperatorEvidence, ...] = (),
    task_spans: tuple[tuple[str, int], ...] = (),
    spilled_bytes: int = 0,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compute disjoint UTF-8 byte accounting from the exact final prompt renderer."""
    selected = next((item for item in composition["instances"] if item["path"] == instance and item["kind"] == "agent"), None)
    if selected is None:
        raise ValueError(f"Select an Agent leaf instance: {instance}")
    spec = _resolve_prompt_render(
        len(task),
        input_origin=input_origin,
        shared_task_bytes=shared_task_bytes,
        compact_sources=compact_sources,
    )
    doc: dict[str, Any] = {"input_origin": spec.input_origin}
    label = _task_label(composition, doc, operator_evidence)

    unattributed = 0
    raw_spans: list[tuple[str, int, int | None]] = []
    if spec.shared_task_bytes is None:
        bom_bytes = 3 if task.startswith(b"\xef\xbb\xbf") else 0
        text = task.decode("utf-8-sig")
        prompt = _ordinary_prompt_bytes(selected, label, text)
        entries, _, skills = _partition_resources(
            selected.get("resources", ()),
            prefix_mode=False,
            compact=False,
            collect_metrics=True,
        )
        for idx, (sec, rendered, src_bytes) in enumerate(entries):
            if idx > 0:
                raw_spans.append(("framing", 2, None))
            raw_spans.append((sec, len(rendered.encode("utf-8")), src_bytes))
        raw_spans.append(("framing", len(("\n\n" + label + "\n").encode("utf-8")), None))
        sliced, unattr = _consume_task_spans(task_spans, bom_bytes, len(task))
        unattributed += unattr
        raw_spans.extend((sec, size, None) for sec, size in sliced)
    else:
        prompt, segments, bom_bytes, skills = _emit_prefix_prompt(
            selected, label, task, spec.shared_task_bytes, compact=spec.compact, collect_metrics=True,
        )
        for sec, size, src_bytes in segments:
            if sec == "__shared__":
                sliced, unattr = _consume_task_spans(task_spans, bom_bytes, spec.shared_task_bytes)
                unattributed += unattr
                raw_spans.extend((s_name, s_len, None) for s_name, s_len in sliced)
            elif sec == "__tail__":
                sliced, unattr = _consume_task_spans(task_spans, spec.shared_task_bytes, len(task))
                unattributed += unattr
                raw_spans.extend((s_name, s_len, None) for s_name, s_len in sliced)
            elif size > 0:
                raw_spans.append((sec, size, src_bytes))

    total = len(prompt)
    aggregated: dict[str, dict[str, Any]] = {}
    order_idx = 0
    for sec, size, src_bytes in raw_spans:
        if size <= 0:
            continue
        entry = aggregated.get(sec)
        if entry is None:
            aggregated[sec] = {
                "section": sec,
                "order": order_idx,
                "utf8_bytes": size,
                "repeats": 1,
                "source_bytes": src_bytes,
            }
            order_idx += 1
        else:
            entry["utf8_bytes"] += size
            entry["repeats"] += 1
            if src_bytes is not None:
                entry["source_bytes"] = (entry["source_bytes"] or 0) + src_bytes

    attributed_sum = sum(row["utf8_bytes"] for row in aggregated.values())
    if attributed_sum + unattributed != total:
        unattributed = max(0, total - attributed_sum)

    sections = [
        {
            **row,
            "share": round(row["utf8_bytes"] / total, 6) if total > 0 else 0.0,
        }
        for row in sorted(aggregated.values(), key=lambda item: item["order"])
    ]
    accounting = {
        "render_path": spec.render_path,
        "total_utf8_bytes": total,
        "unattributed_bytes": unattributed,
        "spilled_bytes": max(0, int(spilled_bytes)),
        "sections": sections,
    }
    return accounting, skills


def _task_text(task: bytes, instance: str) -> str:
    limit = contracts.COMPOSITION_INPUT["properties"]["max_prompt_bytes"]["maximum"]
    if len(task) > limit:
        raise PromptCapacityError(f"Composition task exceeds the supported input byte limit at {instance} "
                                  f"({len(task)} > {limit} bytes). Move context to --evidence-file with Task MCP.",
                                  measured_bytes=len(task), limit_bytes=limit)
    text = task.decode("utf-8-sig")
    if not text.strip() or "\0" in text:
        raise ValueError("Composition task must be nonempty UTF-8 text without NUL")
    return text


def compile_input(composition: dict, instance: str, task: bytes, max_prompt_bytes: int,
                  **options: Unpack[_InputOptions]) -> tuple[dict, bytes]:
    """Compile complete leaf prompt bytes without writing or authorizing a call."""
    input_origin = _validate_input_origin(options.get("input_origin", "operator-supplied"))
    contracts.validate(max_prompt_bytes, contracts.COMPOSITION_INPUT["properties"]["max_prompt_bytes"], "Input byte limit")
    if input_origin == "operator-supplied" and graph_contracts.fixed_check_review(composition) is not None:
        raise ValueError("A fixed-check review leaf must receive its task from the original gated graph")
    text = _task_text(task, instance)
    selected = next((item for item in composition["instances"] if item["path"] == instance and item["kind"] == "agent"), None)
    if selected is None:
        raise ValueError(f"Select an Agent leaf instance: {instance}")
    spec = _resolve_prompt_render(
        len(task),
        input_origin=input_origin,
        shared_task_bytes=options.get("shared_task_bytes"),
        compact_sources=bool(options.get("compact_sources")),
    )
    document = {"schema_version": 1, "kind": "composition-input", "execution_authorized": False,
                "root": composition["root"], "instance": instance, "grant": composition["grant"],
                "input_origin": spec.input_origin, "task_sha256": hashlib.sha256(task).hexdigest(),
                "preview_sha256": composition["preview_sha256"], "max_prompt_bytes": max_prompt_bytes}
    label = _task_label(composition, document, options.get("operator_evidence", ()))
    if spec.shared_task_bytes is None:
        prompt = _ordinary_prompt_bytes(selected, label, text)
    else:
        document["shared_task_bytes"] = spec.shared_task_bytes
        if spec.compact:
            document["compact_sources"] = True
        prompt, _, _, _ = _emit_prefix_prompt(
            selected, label, task, spec.shared_task_bytes, compact=spec.compact,
        )
    if len(prompt) > max_prompt_bytes:
        raise PromptCapacityError(f"Complete composition prompt exceeds the input byte limit: {len(prompt)} > {max_prompt_bytes} "
                                  f"bytes at {instance}. Move context to --evidence-file with Task MCP.",
                                  measured_bytes=len(prompt), limit_bytes=max_prompt_bytes)
    if inlined := options.get("inlined_evidence", ()):
        if document["input_origin"] != "operator-supplied":
            raise ValueError("Inlined evidence requires an operator-supplied task")
        document["inlined_evidence"] = build_inlined_evidence_proofs(prompt, inlined)
    document.update(prompt_sha256=hashlib.sha256(prompt).hexdigest(), prompt_bytes=len(prompt))
    contracts.validate(document, contracts.COMPOSITION_INPUT, "Composition input")
    return document, prompt


def _manifest_fields(composition: dict) -> dict:
    return {"schema_version": 1, "kind": "composition-manifest", "execution_authorized": False,
            "root": composition["root"], "grant": composition["grant"], "preview_sha256": composition["preview_sha256"]}


_ENVELOPE_FIELDS = frozenset({"parent_run_id", "instance", "dispatch_round", "inputs_extra", "upstream"})
_SPILLED_UPSTREAM_FIELDS = frozenset({"instance", "run_id", "result_sha256", "uri", "sha256", "size", "handle"})
_WORKSPACE_ARTIFACT_FIELDS = frozenset({"instance", "run_id", "round", "uri", "sha256", "size", "handle"})
_MAX_SPILLED_UPSTREAM_FILES = 32
_MAX_SPILLED_UPSTREAM_BYTES = 16 * 1024 * 1024


def _validate_spilled_upstream_envelope(spilled: Any, upstream_by_instance: dict[str, dict[str, str]]) -> None:
    if not isinstance(spilled, list) or not 1 <= len(spilled) <= _MAX_SPILLED_UPSTREAM_FILES:
        raise ValueError("Invalid spilled upstream list in frozen leaf envelope")
    seen_instances: set[str] = set()
    seen_run_ids: set[str] = set()
    total_bytes = 0
    for item in spilled:
        if not isinstance(item, dict) or set(item) != _SPILLED_UPSTREAM_FIELDS:
            raise ValueError("Invalid spilled upstream entry in frozen leaf envelope")
        instance = item["instance"]
        ref = upstream_by_instance.get(instance) if isinstance(instance, str) else None
        if ref is None or instance in seen_instances:
            raise ValueError("Spilled upstream entry does not match a unique upstream reference")
        seen_instances.add(instance)
        run_id, result_sha, size, sha, handle = (
            item["run_id"], item["result_sha256"], item["size"], item["sha256"], item["handle"],
        )
        if not isinstance(run_id, str) or run_id in seen_run_ids:
            raise ValueError("Spilled upstream entry has duplicate or invalid producer run ID")
        seen_run_ids.add(run_id)
        locator = f"run-{run_id}.md"
        if (
            (run_id, result_sha) != (ref["run_id"], ref["result_sha256"])
            or item["uri"] != f"upstream/{locator}"
            or type(size) is not int or not 0 < size <= _MAX_SPILLED_UPSTREAM_BYTES
            or not isinstance(sha, str) or re.fullmatch(r"[a-f0-9]{64}", sha) is None
            or not isinstance(handle, dict)
        ):
            raise ValueError("Spilled upstream metadata differs from its verified producer")
        validated_handles(handle)
        if (
            handle.get("locator") != locator or handle.get("sha256") != sha
            or handle.get("size_bytes") != size or handle.get("sealed_readonly") is not True
            or handle.get("media_type") != "text/markdown; charset=utf-8"
            or handle.get("format_hint") != "markdown"
            or not isinstance(handle.get("provenance"), dict)
            or canonical_json_bytes(handle.get("provenance"))
            != canonical_json_bytes({"instance": instance, "run_id": run_id, "result_sha256": result_sha})
        ):
            raise ValueError("Spilled upstream handle differs from its verified producer")
        total_bytes += size
        if total_bytes > _MAX_SPILLED_UPSTREAM_BYTES:
            raise ValueError("Spilled upstream entries exceed the maximum byte limit")


def validate_workspace_artifact_entry(
    item: Any,
    *,
    seen_uris: set[str] | None = None,
    upstream_by_instance: dict[str, dict[str, str]] | None = None,
    max_round: int | None = None,
) -> tuple[str, int, dict[str, Any]]:
    """Validate one host-captured workspace artifact descriptor against its handle and optional upstream binding."""
    if not isinstance(item, dict) or set(item) != _WORKSPACE_ARTIFACT_FIELDS:
        raise ValueError("Invalid workspace artifact entry")
    instance_pattern = contracts.COMPOSITION_INPUT["properties"]["instance"]["pattern"]
    instance, run_id, round_num = item["instance"], item["run_id"], item["round"]
    size, sha, handle = item["size"], item["sha256"], item["handle"]
    if (
        not isinstance(instance, str) or re.fullmatch(instance_pattern, instance) is None
        or not isinstance(run_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", run_id) is None
        or type(round_num) is not int or round_num < 1
        or (max_round is not None and round_num > max_round)
    ):
        raise ValueError("Workspace artifact entry has invalid producer identity or round")
    if upstream_by_instance is not None:
        if instance not in upstream_by_instance:
            raise ValueError("Workspace artifact producer is absent from frozen upstream dependencies")
        if upstream_by_instance[instance]["run_id"] != run_id:
            raise ValueError("Workspace artifact run ID differs from its upstream reference")
    locator = f"ws-{run_id}.md"
    uri = f"workspace/{locator}"
    if (
        (seen_uris is not None and uri in seen_uris) or item["uri"] != uri
        or not isinstance(sha, str) or re.fullmatch(r"[a-f0-9]{64}", sha) is None
        or type(size) is not int or not 0 < size <= _MAX_SPILLED_UPSTREAM_BYTES
        or not isinstance(handle, dict)
    ):
        raise ValueError("Workspace artifact metadata is invalid or duplicated")
    if seen_uris is not None:
        seen_uris.add(uri)
    validated_handles(handle)
    if (
        handle.get("locator") != locator or handle.get("sha256") != sha
        or handle.get("size_bytes") != size or handle.get("sealed_readonly") is not True
        or handle.get("media_type") != "text/markdown; charset=utf-8"
        or handle.get("format_hint") != "markdown"
        or handle.get("derived_index") is not None
        or not isinstance(handle.get("provenance"), dict)
        or canonical_json_bytes(handle.get("provenance"))
        != canonical_json_bytes({"instance": instance, "run_id": run_id, "round": round_num})
    ):
        raise ValueError("Workspace artifact handle differs from its verified metadata")
    return uri, size, handle


def _validate_workspace_artifacts_envelope(
    artifacts: Any, upstream_by_instance: dict[str, dict[str, str]], dispatch_round: int,
) -> None:
    if not isinstance(artifacts, list) or not 1 <= len(artifacts) <= _MAX_SPILLED_UPSTREAM_FILES:
        raise ValueError("Invalid workspace artifacts list in frozen leaf envelope")
    seen_uris: set[str] = set()
    total_bytes = 0
    for item in artifacts:
        _, size, _ = validate_workspace_artifact_entry(
            item,
            seen_uris=seen_uris,
            upstream_by_instance=upstream_by_instance,
            max_round=dispatch_round,
        )
        total_bytes += size
        if total_bytes > _MAX_SPILLED_UPSTREAM_BYTES:
            raise ValueError("Workspace artifacts exceed the maximum byte limit")


def _read_leaf_envelope(path: Path, resource: dict, request: dict) -> dict:
    if request["input_origin"] != "operator-supplied" or resource["executable_bits"]:
        raise ValueError("Leaf envelope requires a non-executable operator-supplied input file")
    limit = contracts.COMPOSITION_INPUT["properties"]["max_prompt_bytes"]["maximum"]
    raw = read_regular_bytes(path, max_bytes=limit, reject_symlink_ancestors=True)
    if hashlib.sha256(raw).hexdigest() != resource["sha256"]:
        raise ValueError("Leaf envelope changed during input verification")
    try:
        envelope = parse_json(raw.decode("utf-8"), "Leaf envelope", finite=True, bounded=True)
    except RecursionError as error:
        raise ValueError("Leaf envelope exceeds the JSON nesting limit") from error
    keys = set(envelope) if isinstance(envelope, dict) else set()
    if (
        not isinstance(envelope, dict)
        or not _ENVELOPE_FIELDS <= keys <= _ENVELOPE_FIELDS | {
            "spilled_upstream", "workspace_artifacts", "public_audience", "report_sources",
            "leaf_projection", "required_repo_view_sha256",
        }
        or not isinstance(envelope["parent_run_id"], str)
        or re.fullmatch(r"[a-f0-9]{12,64}", envelope["parent_run_id"]) is None
        or envelope["instance"] != request["instance"]
        or type(envelope["dispatch_round"]) is not int
        or envelope["dispatch_round"] < 1
        or not isinstance(envelope["inputs_extra"], dict)
        or not isinstance(envelope["upstream"], list)
        or canonical_json_bytes(envelope) != raw
    ):
        raise ValueError("Invalid frozen leaf envelope")
    if "leaf_projection" in envelope:
        mode = envelope["leaf_projection"]
        if not isinstance(mode, str) or mode not in LEAF_PROJECTION_MODES:
            raise ValueError("Invalid leaf_projection in frozen leaf envelope")
        if mode in ("blind_problem_brief", "fact_rich_narrative_blind"):
            if envelope["inputs_extra"] or "spilled_upstream" in envelope or "workspace_artifacts" in envelope:
                raise ValueError("Blind leaf envelope cannot carry inputs_extra, spilled_upstream, or workspace_artifacts")
            if request.get("operator_evidence") or request.get("inlined_evidence"):
                raise ValueError("Blind leaf envelope cannot carry operator_evidence or inlined_evidence")
        if mode == "fact_rich_narrative_blind" and "required_repo_view_sha256" not in envelope:
            raise ValueError("fact_rich_narrative_blind leaf envelope requires required_repo_view_sha256")
        if mode != "fact_rich_narrative_blind" and "required_repo_view_sha256" in envelope:
            raise ValueError("required_repo_view_sha256 is only permitted on fact_rich_narrative_blind envelopes")
    elif "required_repo_view_sha256" in envelope:
        raise ValueError("required_repo_view_sha256 requires leaf_projection='fact_rich_narrative_blind'")
    if "required_repo_view_sha256" in envelope:
        digest = envelope["required_repo_view_sha256"]
        if not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
            raise ValueError("Invalid required_repo_view_sha256 in frozen leaf envelope")
    evidence_report.check_envelope_audience(envelope)
    evidence_report.check_inline_sources(envelope)
    instance_pattern = contracts.COMPOSITION_INPUT["properties"]["instance"]["pattern"]
    seen = {request["instance"]}
    upstream_by_instance: dict[str, dict[str, str]] = {}
    for item in envelope["upstream"]:
        if (
            not isinstance(item, dict)
            or set(item) != _RECEIPT_FIELDS
            or any(not isinstance(item[name], str) for name in _RECEIPT_FIELDS)
            or len(item["instance"]) > contracts.COMPOSITION_INPUT["properties"]["instance"]["maxLength"]
            or re.fullmatch(instance_pattern, item["instance"]) is None
            or item["instance"] in seen
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", item["run_id"]) is None
            or any(re.fullmatch(r"[a-f0-9]{64}", item[name]) is None for name in ("input_digest", "result_sha256"))
        ):
            raise ValueError("Invalid or duplicate upstream leaf envelope reference")
        seen.add(item["instance"])
        upstream_by_instance[item["instance"]] = item
    if "spilled_upstream" in envelope:
        _validate_spilled_upstream_envelope(envelope["spilled_upstream"], upstream_by_instance)
    if "workspace_artifacts" in envelope:
        _validate_workspace_artifacts_envelope(envelope["workspace_artifacts"], upstream_by_instance, envelope["dispatch_round"])
    return envelope


def _input_envelope(source: Path, files: dict, directories: list[str], request: dict, required: set[str]) -> dict | None:
    if _LEAF_ENVELOPE in directories:
        raise ValueError("A frozen leaf envelope must be a regular file")
    if _LEAF_ENVELOPE not in files:
        return None
    required.add(_LEAF_ENVELOPE)
    return _read_leaf_envelope(source / _LEAF_ENVELOPE, files[_LEAF_ENVELOPE], request)


def has_owner_manifest_marker(source: Path) -> bool:
    """Detect an owner-mode marker independently of the replaceable run projection."""
    marker = source / _OWNER_MANIFEST_MARKER
    return marker.exists() or marker.is_symlink()


def _owner_marker_bytes(run_id: Any) -> bytes:
    if not isinstance(run_id, str) or re.fullmatch(r"[a-f0-9]{16}", run_id) is None:
        raise ValueError("Invalid Autopilot owner Run ID in frozen manifest")
    return canonical_json_bytes({"schema_version": 1, "run_id": run_id})


def _manifest_owner(source: Path, files: dict, directories: list[str], required: set[str]) -> str | None:
    if _OWNER_MANIFEST_MARKER in directories:
        raise ValueError("A frozen Autopilot owner marker must be a regular file")
    if _OWNER_MANIFEST_MARKER not in files:
        return None
    entry = files[_OWNER_MANIFEST_MARKER]
    raw = read_regular_bytes(source / _OWNER_MANIFEST_MARKER, max_bytes=128, reject_symlink_ancestors=True)
    if entry["executable_bits"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise ValueError("Invalid Autopilot owner marker in frozen manifest")
    marker = parse_json(raw.decode("utf-8"), "Autopilot owner marker", finite=True, bounded=True)
    if not isinstance(marker, dict) or raw != _owner_marker_bytes(marker.get("run_id")):
        raise ValueError("Invalid Autopilot owner marker in frozen manifest")
    required.add(_OWNER_MANIFEST_MARKER)
    return marker["run_id"]


def _sealed_evidence(source: Path, entries: list[dict], files: dict, required: set[str]) -> tuple[OperatorEvidence, ...]:
    items = []
    for ordinal, entry in enumerate(entries, 1):
        # The schema confines the URI to the evidence namespace before opening the member.
        member = "assets/" + entry["uri"]
        stored = files.get(member)
        if stored != {"sha256": entry["sha256"], "executable_bits": 0}:
            raise ValueError("Sealed operator evidence member is missing or differs from its manifest")
        raw, _ = _single_file(source / member, entry["size"])
        item = OperatorEvidence(entry["name"], raw)
        if item.entry(ordinal) != entry:
            raise ValueError("Sealed operator evidence differs from its ordered manifest")
        required.add(member)
        items.append(item)
    return tuple(items)


def input_assets(prepared: dict) -> Path:
    inventory = prepared["request"].get("attachment_inventory")
    if inventory is not None:
        return Path(prepared["inventory_root"]) / "manifest" / "assets"
    return Path(prepared["path"]) / "assets"


def _single_file(path: Path, limit: int) -> tuple[bytes, os.stat_result]:
    raw, details = read_regular_with_stat(path, max_bytes=limit, reject_symlink_ancestors=True)
    if details.st_nlink > 1:
        raise ValueError(f"Frozen attachments cannot be hard links: {path.name}")
    return raw, details


def copy_input_member(source: str, destination: str) -> str:
    raw, details = _single_file(Path(source), MAX_TREE_BYTES)
    with Path(destination).open("xb") as stream:
        stream.write(raw)
    os.chmod(destination, 0o600 | (details.st_mode & 0o111))
    return destination


def _publish_frozen_bytes(path: Path, raw: bytes) -> None:
    """Rename a complete, read-only file without an interval with two hard links."""
    with tempfile.TemporaryDirectory(prefix=".attachment-", dir=path.parent) as scratch:
        member = Path(scratch) / "member"
        with member.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.chmod(member, stat.S_IRUSR)
            os.fsync(stream.fileno())
        # The same no-replace rename publishes ordinary files and directories.
        publish_directory(member, path)


def _seal_definition_member(path: Path, digest: str) -> None:
    raw, original = _single_file(path, MAX_TREE_BYTES)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Frozen definition changed before attachment publication")
    if not original.st_mode & 0o222:
        return
    descriptor = (open_windows_nofollow_fd(path, share_write=True) if os.name == "nt"
                  else os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK))
    try:
        opened = os.fstat(descriptor)
        if not os.path.samestat(original, opened) or opened.st_nlink > 1:
            raise ValueError("Definition member changed while sealing the attachment inventory")
        if os.name == "nt":
            # The open Windows handle excludes deletion while changing its read-only attribute.
            check_input_path(path, path.parent)
            os.chmod(path, stat.S_IREAD)
        else:
            os.fchmod(descriptor, stat.S_IMODE(opened.st_mode) & ~0o222)
            os.fsync(descriptor)
    finally:
        os.close(descriptor)


def seal_attachment_manifest(manifest: dict, *, publishing_evidence: bool = False) -> None:
    """Seal the run-owned objects once. Full standalone manifests retain their own format."""
    directory = Path(manifest["path"])
    root = directory.parent
    marker = root / ".attachment-manifest"
    expected = manifest["digest"].encode("ascii")
    with file_lock(check_input_path(root / ".attachment-inventory.lock", root)):
        pinned = os.path.lexists(marker)
        expected_tree = (manifest["digest"], manifest["inventory"], manifest["directories"])
        # Recheck the dispatch snapshot before sealing files or publishing operator evidence.
        if (not pinned or publishing_evidence) and _bundle_inventory(directory) != expected_tree:
            raise ValueError("Frozen attachment manifest differs from its selected digest or directories")
        if not pinned:
            for name, entry in manifest["inventory"].items():
                if name.startswith("assets/") and ("/objects/" in name or name.startswith("assets/leaf-skills/")):
                    _seal_definition_member(directory / name, entry["sha256"])
            _publish_frozen_bytes(marker, expected)
        _verify_attachment_pin(root, expected)
        fsync_directory(root, nofollow_ancestors=True)


def _verify_attachment_pin(root: Path, expected: bytes) -> None:
    raw, details = _single_file(root / ".attachment-manifest", len(expected))
    if raw != expected or details.st_mode & 0o222:
        raise ValueError("Attachment inventory differs from its original frozen manifest")


def read_attachment(root: Path, handle: dict) -> bytes:
    relative = definition_bundles.relative_path(handle["relative_path"], "Attachment")
    size = handle["size"]
    if type(size) is not int or not 0 <= size <= MAX_TREE_BYTES:
        raise ValueError("Attachment size exceeds the inventory limit")
    raw, details = _single_file(root / relative, size)
    if details.st_mode & 0o222:
        raise ValueError("Published attachment is writable")
    if len(raw) != handle["size"] or hashlib.sha256(raw).hexdigest() != handle["sha256"]:
        raise ValueError("Frozen attachment differs from its handle")
    return raw


def _publish_attachment(root: Path, handle: dict, content: bytes) -> None:
    path = check_input_path(root / handle["relative_path"], root)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fsync_directory(root, nofollow_ancestors=True)
    lock = check_input_path(root / ".attachment-inventory.lock", root)
    with file_lock(lock):
        if not os.path.lexists(path):
            with suppress(FileExistsError):
                _publish_frozen_bytes(path, content)
        read_attachment(root, handle)
        fsync_directory(path.parent, nofollow_ancestors=True)


def _attachment_files(manifest: dict, request: dict, evidence: tuple[OperatorEvidence, ...] = ()) -> dict:
    """Project URIs from the original leaf. Only the verified manifest selects object paths."""
    assets = Path(manifest["path"]) / "assets"
    root = assets.parent.parent
    objects = {}
    cache: dict[tuple[str, str], dict[str, Any]] = {}
    for name, details in manifest["inventory"].items():
        parts = name.split("/")
        if len(parts) < 5 or parts[0] != "assets" or parts[1] not in ("agent-definitions", "workflow-definitions") or parts[2] != "objects":
            continue
        kind = parts[1].removesuffix("-definitions")
        cache.setdefault((kind, parts[3]), {})["/".join(parts[4:])] = details
        objects.setdefault(details["sha256"], "manifest/" + name)
    leaf = next((item for item in manifest["composition"]["instances"]
                 if item["kind"] == "agent" and item["path"] == request["instance"]), None)
    if leaf is None:
        raise ValueError("Attachment inventory requires an original Agent leaf")
    files = {}
    for uri, item in projected_resources(assets, leaf, cache, for_scope=True).items():
        path = (item["bundle"] / item["name"]).relative_to(root).as_posix()
        relative = objects.setdefault(item["sha256"], path)
        raw, opened = _single_file(root / relative, MAX_TREE_BYTES)
        if opened.st_mode & 0o222 or hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise ValueError("Frozen definition attachment changed during projection")
        files[uri] = {"sha256": item["sha256"], "size": len(raw), "relative_path": relative, "sources": item["sources"]}
    for index, entry in enumerate(request.get("operator_evidence", ())):
        digest = entry["sha256"]
        if entry["ordinal"] != index + 1 or entry["uri"] != operator_evidence_uri(index + 1, digest):
            raise ValueError("Operator evidence differs from its ordered URI")
        handle = {"sha256": digest, "size": entry["size"], "relative_path": objects.get(digest, "attachments/" + digest)}
        if evidence and digest not in objects:
            _publish_attachment(root, handle, evidence[index].content)
        else:
            read_attachment(root, handle)
        source = {key: entry[key] for key in ("ordinal", "name", "sha256", "size")}
        files[entry["uri"]] = {**handle, "sources": [{"kind": "operator_evidence", **source}]}
    if (size := sum(row["size"] for row in files.values())) > MAX_TREE_BYTES:
        raise ValueError(f"Leaf attachment inventory exceeds 10 MB at {request['instance']} ({size} > {MAX_TREE_BYTES} bytes)")
    return files


def inventory_locator(snapshot: Path, root: str) -> str:
    """Encode a shared inventory relative to the native control directory when possible."""
    snapshot = snapshot.absolute()
    storage, owner = snapshot.parent, Path(root)
    locator = root
    if storage.name == "runs" and owner.is_relative_to(storage.parent):
        locator = "control:" + owner.relative_to(storage.parent).as_posix()
    elif owner == storage:
        locator = "snapshot:."
    _resolve_inventory(snapshot, locator)
    return locator


def _resolve_inventory(source: Path, locator: str) -> Path:
    if not isinstance(locator, str):
        raise ValueError("Invalid attachment inventory locator")
    if locator == "snapshot:.":
        return source.parent
    if locator.startswith("control:"):
        if source.parent.name != "runs":
            raise ValueError("Control-relative inventory requires a native run snapshot")
        base = source.parent.parent
        relative = locator.removeprefix("control:")
        if relative == ".":
            return base
        return check_input_path(base / definition_bundles.relative_path(relative, "Attachment inventory"), base)
    owner = Path(locator)
    if not owner.is_absolute() or ".." in owner.parts:
        raise ValueError("Invalid absolute attachment inventory locator")
    return owner


def bind_input_inventory(snapshot: Path, prepared: dict) -> str:
    """Bind a native snapshot in run storage to its original graph-owned inventory."""
    locator = check_input_path(snapshot.with_suffix(".inventory.json"), snapshot.parent)
    root = inventory_locator(snapshot, prepared["inventory_root"])
    raw = canonical_json_bytes({"root": root, "input_digest": prepared["digest"]})
    try:
        _publish_frozen_bytes(locator, raw)
    except FileExistsError:
        stored, details = _single_file(locator, len(raw))
        if stored != raw or details.st_mode & 0o222:
            raise ValueError("Existing locator differs from the original attachment inventory") from None
        fsync_directory(locator.parent, nofollow_ancestors=True)
    return root


def _inventory_owner(source: Path, digest: str) -> Path:
    if source.suffix == ".input":
        locator = source.with_suffix(".inventory.json")
        if os.path.lexists(locator):
            raw, details = _single_file(locator, 8192)
            if details.st_mode & 0o222:
                raise ValueError("Native attachment inventory locator is writable")
            location = parse_json(raw.decode("utf-8"), "Native attachment inventory", bounded=True)
            if (not isinstance(location, dict) or location.keys() != {"root", "input_digest"}
                    or location["input_digest"] != digest or not isinstance(location["root"], str)):
                raise ValueError("Native attachment inventory differs from its original input")
            return _resolve_inventory(source, location["root"])
    parent = source.parent
    return parent.parent if parent.name == "inputs" and not os.path.lexists(parent / ".attachment-manifest") else parent


def _bound_manifest(root: Path, inventory: dict) -> dict:
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("Attachment inventory requires an absolute frozen root without traversal")
    _verify_attachment_pin(root, inventory["manifest_sha256"].encode("ascii"))
    checked = inspect_manifest(root / "manifest", material=True, include_inventory=True)
    if checked["digest"] != inventory["manifest_sha256"]:
        raise ValueError("Frozen attachment manifest differs from its selected digest")
    return checked


def _claimed_evidence(root: Path, inventory: dict, request: dict) -> tuple[OperatorEvidence, ...]:
    return tuple(OperatorEvidence(entry["name"], read_attachment(root, inventory["files"][entry["uri"]]))
                 for entry in request.get("operator_evidence", ()))


def _check_evidence_directories(directories: list[str], required: set[str]) -> None:
    root = "assets/operator-evidence"
    expected = {str(PurePosixPath(member).parent) for member in required if member.startswith(root + "/")}
    if expected:
        expected.add(root)
    if {name for name in directories if name == root or name.startswith(root + "/")} != expected:
        raise ValueError("Composition bundle contains undeclared operator evidence directories")


def _bundle_member(source: Path, name: str, files: dict) -> bytes:
    raw, _ = _single_file(source / name, MAX_TREE_BYTES)
    if hashlib.sha256(raw).hexdigest() != files[name]["sha256"]:
        raise ValueError(f"Composition bundle changed during verification: {name}")
    return raw


def _recompile_input(source: Path, request: dict, composition: dict, files: dict, required: set[str],
                     inventory_root: Path | None = None) -> tuple[dict, bytes, bytes]:
    evidence = (_claimed_evidence(inventory_root, request["attachment_inventory"], request) if inventory_root is not None else
                _sealed_evidence(source, request.get("operator_evidence", []), files, required))
    inlined_entries = request.get("inlined_evidence", [])
    inlined = (verify_inlined_evidence_proofs(_bundle_member(source, "prompt.txt", files), inlined_entries)
               if inlined_entries else ())
    task = _bundle_member(source, "task.txt", files)
    expected, prompt = compile_input(
        composition, request["instance"], task, request["max_prompt_bytes"], input_origin=request["input_origin"],
        shared_task_bytes=request.get("shared_task_bytes"), compact_sources=request.get("compact_sources", False),
        operator_evidence=evidence, inlined_evidence=inlined,
    )
    return expected, prompt, task


def _verify_snapshot_assets(source: Path, composition: dict, files: dict, required: set[str]) -> None:
    assets = source / "assets"
    wanted = {(item["ref"]["kind"], item["ref"]["id"], item["ref"]["version"], item["ref"]["digest"])
              for item in composition["instances"] if "ref" in item}
    actual = set()
    for store in (agent_definitions.library(assets), library(assets)):
        if any(kind == store.kind for kind, *_ in wanted):
            required.add((store.store / "index.json").relative_to(source).as_posix())
        for item in store.documents():
            actual.add((store.kind, item["definition"]["id"], item["definition"]["version"], item["digest"]))
            for name, details in item["files"].items():
                path = (Path(item["path"]) / name).relative_to(source).as_posix()
                if files.get(path) != details:
                    raise ValueError(f"Composition bundle asset changed during verification: {path}")
                required.add(path)
    if actual != wanted or set(files) != required:
        raise ValueError("Composition bundle contains unreferenced assets or undeclared files")


def _bundle_inventory(source: Path) -> tuple[str, dict, list[str]]:
    inventory = inventory_tree(source, label="Composition bundle", max_directories=1000, max_depth=48,
                               reject_symlink_ancestors=True)
    if any((source / name).lstat().st_nlink > 1 for name in inventory[1]):
        raise ValueError("Composition bundle cannot contain hard links")
    return inventory


def _require_stable_bundle(source: Path, before: tuple[str, dict, list[str]]) -> None:
    if _bundle_inventory(source) != before:
        raise ValueError("Composition bundle changed during verification; retry a stable directory")


class InputDigestMismatch(ValueError):
    """The selected input differs from the original run identity."""


def _snapshot_composition(source: Path, request: dict, files: dict, required: set[str]) -> dict:
    required.add("composition.json")
    if "composition.json" not in files:
        raise ValueError("Composition bundle requires composition.json")
    assets = source / "assets"
    root = request["root"]
    document = library(assets).get(root["id"], root["version"], material=True)
    skill_root = assets / "leaf-skills" if "assets/leaf-skills/bindings.json" in files else None
    composition = _Compilation(assets, request["grant"], leaf_skill_root=skill_root).compile(document)
    if skill_root is not None:
        required.update(name for name in files if name.startswith("assets/leaf-skills/"))
    stored = parse_json(_bundle_member(source, "composition.json", files).decode("utf-8-sig"), "composition.json")
    if _encoded(stored) != _encoded(composition):
        raise ValueError("Composition bundle differs from its complete stored material")
    return composition


def _inspect_snapshot(source: Path, *, leaf_input: bool, material: bool,
                      before: tuple[str, dict, list[str]] | None = None,
                      inventory_root: Path | None = None, expected_digest: str | None = None,
                      expected_owner: str | None = None) -> dict:
    """One complete-tree verifier for a static graph and its prepared leaf inputs."""
    source = source.expanduser().absolute()
    before = before or _bundle_inventory(source)
    digest, files, directories = before
    filename = "request.json" if leaf_input else "manifest.json"
    required = {filename, *(["task.txt", "prompt.txt"] if leaf_input else [])}
    if not required.issubset(files):
        raise ValueError("Composition bundle requires " + ", ".join(sorted(required)))
    request = parse_json(_bundle_member(source, filename, files).decode("utf-8-sig"), filename)
    contracts.validate(request, contracts.COMPOSITION_INPUT if leaf_input else contracts.COMPOSITION_MANIFEST, "Composition bundle")
    envelope = _input_envelope(source, files, directories, request, required) if leaf_input else None
    owner_run_id = _manifest_owner(source, files, directories, required) if not leaf_input else None
    inventory = request.get("attachment_inventory")
    if inventory is not None:
        if expected_digest is not None and digest != expected_digest:
            raise InputDigestMismatch("Composition input differs from the explicitly selected digest")
        inventory_root = inventory_root or _inventory_owner(source, digest)
        if expected_owner is not None and inventory_root != _resolve_inventory(source, expected_owner):
            raise ValueError("Attachment inventory owner differs from the original run")
        manifest = _bound_manifest(inventory_root, inventory)
        composition = manifest["composition"]
        if _encoded(_attachment_files(manifest, request)) != _encoded(inventory["files"]):
            raise ValueError("Attachment handles differ from the original leaf and manifest")
        expected, prompt, task = _recompile_input(source, request, composition, files, required, inventory_root)
        expected["attachment_inventory"] = inventory
        if set(files) != required or directories:
            raise ValueError("Referenced composition input contains undeclared files or directories")
    else:
        composition = _snapshot_composition(source, request, files, required)
        expected, prompt, task = (_recompile_input(source, request, composition, files, required)
                                  if leaf_input else (_manifest_fields(composition), None, None))
        _verify_snapshot_assets(source, composition, files, required)
    if (_encoded(request) != _encoded(expected) or
            (leaf_input and _bundle_member(source, "prompt.txt", files) != prompt)):
        raise ValueError("Composition bundle differs from its complete stored material, task or prompt")
    if leaf_input:
        _check_evidence_directories(directories, required)
    _require_stable_bundle(source, before)
    if expected_digest is not None and digest != expected_digest:
        raise InputDigestMismatch("Composition input differs from the explicitly selected digest")
    return {"digest": digest, "request" if leaf_input else "manifest": request, "path": str(source),
            **({"composition": composition} if material else {}),
            **({"inventory_root": str(inventory_root)} if inventory is not None else {}),
            **({"owner_run_id": owner_run_id} if owner_run_id is not None else {}),
            **({"leaf_envelope": envelope} if material and envelope is not None else {}),
            **({"prompt": prompt.decode(), "task": task.decode("utf-8-sig")}
               if material and prompt is not None and task is not None else {})}


def archived_input_envelope(source: Path, request: dict, expected_digest: str) -> dict | None:
    """Bind passive observations to archived bytes without compiling a runnable input."""
    digest, files, directories = _bundle_inventory(source)
    if (digest != expected_digest or files["request.json"]["sha256"] != canonical_sha256(request)
            or files["task.txt"]["sha256"] != request["task_sha256"]
            or files["prompt.txt"]["sha256"] != request["prompt_sha256"]):
        raise InputDigestMismatch("Archived input identity mismatch")
    return _input_envelope(source, files, directories, request, set())


def inspect_input(source: Path, *, material: bool = False, expected_digest: str | None = None,
                  expected_owner: str | None = None) -> dict:
    """Verify a saved input and all its assets without today's backend admission."""
    return _inspect_snapshot(source, leaf_input=True, material=material, expected_digest=expected_digest,
                             expected_owner=expected_owner)


_last_manifest: tuple[tuple[str, str, tuple[str, ...]], bytes] | None = None


def inspect_manifest(source: Path, *, material: bool = False, include_inventory: bool = False) -> dict:
    """Verify a complete static graph and optionally return its verified files and directories."""
    global _last_manifest
    source = source.expanduser().absolute()
    before = _bundle_inventory(source)
    digest, files, directories = before
    # The file digest includes paths and executable bits. Empty directories need their own binding.
    key = (str(source), digest, tuple(directories))
    previous = _last_manifest
    if previous is not None and previous[0] == key:
        checked = json.loads(previous[1])
        _require_stable_bundle(source, before)
    else:
        checked = _inspect_snapshot(source, leaf_input=False, material=True, before=before)
        # Keep only static compilation, detached from mutable results returned to callers.
        _last_manifest = (key, json.dumps(checked, ensure_ascii=False).encode("utf-8"))
    if not material:
        del checked["composition"]
    if include_inventory:
        checked.update(inventory=files, directories=directories)
    return checked


def _validated_manifest_executable_bits(files: dict) -> dict[str, int]:
    validated: dict[str, int] = {}
    for name, item in files.items():
        bits = item['executable_bits']
        if type(bits) is not int or bits < 0 or (bits & ~0o111) != 0:
            raise ValueError(f"Invalid manifest executable bits for {name}")
        validated[name] = bits
    return validated


def restore_manifest(snapshot: dict, destination: Path, *, directories: list[str] | None = None) -> dict:
    """Publish a carried complete manifest atomically; never expose a partial tree."""
    destination = destination.expanduser().absolute()
    include_inventory = directories is not None
    if destination.exists() or destination.is_symlink():
        checked = inspect_manifest(destination, material=True, include_inventory=include_inventory)
    else:
        executable_bits = _validated_manifest_executable_bits(snapshot['files'])
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.composition-restore-', dir=destination.parent) as temporary:
            staged = Path(temporary) / 'manifest'
            staged.mkdir(mode=0o700)
            for name in directories or ():
                path = staged / definition_bundles.relative_path(name, 'Frozen composition')
                path.mkdir(parents=True, exist_ok=True)
            for name, item in snapshot['files'].items():
                path = staged / definition_bundles.relative_path(name, 'Frozen composition')
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open('xb') as stream:
                    stream.write(base64.b64decode(item['content_base64'], validate=True))
                path.chmod(0o600 | executable_bits[name])
            checked = inspect_manifest(staged, material=True, include_inventory=include_inventory)
            if checked['digest'] != snapshot['digest'] or (include_inventory and checked['directories'] != directories):
                raise ValueError('Frozen composition manifest changed')
            publish_directory(staged, destination)
    if checked['digest'] != snapshot['digest'] or (include_inventory and checked['directories'] != directories):
        raise ValueError('Frozen composition manifest changed')
    return {**checked, 'path': str(destination)}


def _copy_definitions(root: Path, composition: dict, staged: Path, leaf_skill_root: Path | None) -> None:
    assets = staged / "assets"
    if composition.get("leaf_skills"):
        shutil.copytree(leaf_skill_root or root / "leaf-skills", assets / "leaf-skills",
                        symlinks=True, copy_function=copy_input_member)
    for reference in bundle_references(composition):
        source = agent_definitions.library(root) if reference["kind"] == "agent" else library(root)
        target = agent_definitions.library(assets) if reference["kind"] == "agent" else library(assets)
        original = source.get(reference["id"], reference["version"])
        if _bundle_inventory(Path(original["path"]))[0] != reference["digest"]:
            raise ValueError("Composition definition changed while preparing its input")
        imported = target.import_bundle(Path(original["path"]))
        if imported["digest"] != reference["digest"]:
            raise ValueError("Composition definition changed while copying its input")
        # This private staging library has one writer; locks are not published input assets.
        (assets / f".{target.kind}-definitions.lock").unlink()
        inventory_tree(staged, label="Composition bundle", max_directories=1000, max_depth=48)


def _prepare_bundle(root: Path | None, composition: dict, destination: Path, documents: dict[str, bytes], inspector, *,
                    leaf_skill_root: Path | None = None,
                    on_staged: Callable[[dict[str, Any]], None] | None = None) -> dict:
    """Publish precisely the graph's referenced assets and format-specific materials once."""
    destination = destination.expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError("Choose a new composition bundle directory")
    if ".." in destination.parts:
        raise ValueError("Composition bundle destination cannot contain traversal segments")
    check_input_path(destination, destination.parent)
    for store in ((agent_definitions.library(root), library(root)) if root is not None else ()):
        if destination.resolve().is_relative_to(store.store.resolve()):
            raise ValueError("Composition bundle cannot be written inside an immutable definition library")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".composition-bundle-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "bundle"
        assets = staged / "assets"
        staged.mkdir(mode=0o700)
        if root is not None:
            assets.mkdir(mode=0o700)
            documents = {"composition.json": _encoded(composition), **documents}
        for name, content in documents.items():
            path = staged / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        if root is not None:
            _copy_definitions(root, composition, staged, leaf_skill_root)
        verified = inspector(staged)
        if destination.exists() or destination.is_symlink():
            raise ValueError("Composition bundle destination appeared; it was not replaced")
        if root is None or "manifest.json" in documents:
            fsync_tree(staged)
        if on_staged is not None:
            resolved_dest = destination.parent.resolve() / destination.name
            ident: dict[str, Any] = {"path": str(resolved_dest)}
            with pinned_directory(staged) as fd:
                if os.name == "posix" and fd is not None:
                    st = os.fstat(fd)
                    ident["st_dev"] = st.st_dev
                    ident["st_ino"] = st.st_ino
            on_staged(ident)
        publish_directory(staged, destination)
    return {**verified, "path": str(destination)}


def _input_documents(composition: dict, instance: str, task: bytes, max_prompt_bytes: int,
                     **options: Unpack[_InputOptions]) -> dict[str, bytes]:
    request, prompt = compile_input(composition, instance, task, max_prompt_bytes, **options)
    documents = {"request.json": _encoded(request), "task.txt": task, "prompt.txt": prompt}
    for entry, item in zip(request.get("operator_evidence", ()), options.get("operator_evidence", ()), strict=True):
        documents["assets/" + entry["uri"]] = item.content
    return documents


def prepare_input(root: Path, identity: str, version: str, instance: str, grant: dict, task: bytes,
                  destination: Path, max_prompt_bytes: int, **rendering: Unpack[_RenderOptions]) -> dict:
    """Atomically export a complete, bounded, operator-supplied leaf input; never run it."""
    composition = preview(root, identity, version, grant)
    documents = _input_documents(composition, instance, task, max_prompt_bytes, input_origin="operator-supplied",
                                 **rendering)
    return _prepare_bundle(root, composition, destination, documents, inspect_input)


def manifest_bytes(root: Path, composition: dict, owner: str | None) -> int:
    """Size of the compiled documents and distinct definitions before adding shared Skill trees."""
    size = len(_encoded(composition)) + len(_encoded(_manifest_fields(composition)))
    if owner is not None:
        size += len(_owner_marker_bytes(owner))
    for ref in bundle_references(composition):
        store = agent_definitions.library(root) if ref["kind"] == "agent" else library(root)
        doc = store.get(ref["id"], ref["version"])
        size += sum((Path(doc["path"]) / rel).stat().st_size for rel in doc["files"])
    return size


def prepare_manifest(root: Path, identity: str, version: str, grant: dict, destination: Path, *,
                     owner_run_id: str | None = None, leaf_skill_root: Path | None = None) -> dict:
    """Freeze the complete static composition without inventing future input/port values."""
    composition = preview(root, identity, version, grant, leaf_skill_root=leaf_skill_root)
    documents = {"manifest.json": _encoded(_manifest_fields(composition))}
    if owner_run_id is not None:
        documents[_OWNER_MANIFEST_MARKER] = _owner_marker_bytes(owner_run_id)
    return _prepare_bundle(root, composition, destination, documents, inspect_manifest, leaf_skill_root=leaf_skill_root)


def frozen_manifest(root: Path, preview_sha256: str, *, material: bool = False) -> dict:
    """Read an original complete package by its accepted preview, without live admission."""
    contracts.validate(preview_sha256, contracts.COMPOSITION_MANIFEST["$defs"]["digest"], "Preview SHA256")
    checked = inspect_manifest(root / "composition-manifests" / preview_sha256, material=material)
    if checked["manifest"]["preview_sha256"] != preview_sha256:
        raise ValueError("Frozen composition does not match its preview location")
    return checked


def freeze_manifest(root: Path, identity: str, version: str, grant: dict, preview_sha256: str) -> dict:
    """Persist only the accepted current preview; retries verify rather than replace."""
    contracts.validate(preview_sha256, contracts.COMPOSITION_MANIFEST["$defs"]["digest"], "Preview SHA256")
    composition = preview(root, identity, version, grant)
    if composition["preview_sha256"] != preview_sha256:
        raise ValueError("Composition preview changed; review the current preview before freezing")
    destination = root / "composition-manifests" / preview_sha256
    with file_lock(root / ".composition-manifests.lock"):
        if destination.exists() or destination.is_symlink():
            return frozen_manifest(root, preview_sha256)
        return _prepare_bundle(root, composition, destination,
            {"manifest.json": _encoded(_manifest_fields(composition))}, inspect_manifest)


class _ManifestInputOptions(_InputOptions, total=False):
    manifest_digest: str | None
    leaf_envelope: dict | None
    inventory_root: Path | None


def prepare_input_from_manifest(source: Path, instance: str, task: bytes, destination: Path, max_prompt_bytes: int,
                                **options: Unpack[_ManifestInputOptions]) -> dict:
    """Use a complete static package only after fresh admission of its original graph."""
    checked = inspect_manifest(source, material=True, include_inventory=options.get("inventory_root") is not None)
    return stage_manifest_input(checked, instance, task, destination, max_prompt_bytes, **options)


def stage_manifest_input(checked: dict, instance: str, task: bytes, destination: Path, max_prompt_bytes: int, *,
                         manifest_digest: str | None = None, leaf_envelope: dict | None = None,
                         inventory_root: Path | None = None,
                         on_staged: Callable[[dict[str, Any]], None] | None = None,
                         **options: Unpack[_InputOptions]) -> dict:
    """Stage from inspect_manifest's material and independently verify the prepared input before publication."""
    if manifest_digest is not None and checked["digest"] != manifest_digest:
        raise ValueError("Composition manifest differs from the explicitly selected digest")
    if destination.expanduser().resolve().is_relative_to(Path(checked["path"]).resolve()):
        raise ValueError("Composition input cannot be written inside its source manifest")
    root = Path(checked["path"]) / "assets"
    reference = checked["manifest"]["root"]
    composition = preview(root, reference["id"], reference["version"], checked["manifest"]["grant"],
                          leaf_skill_root=root / "leaf-skills" if checked["composition"].get("leaf_skills") else None)
    if _encoded(composition) != _encoded(checked["composition"]):
        raise ValueError("Composition manifest changed before input admission")
    documents = _input_documents(composition, instance, task, max_prompt_bytes, **options)
    if leaf_envelope is not None:
        documents[_LEAF_ENVELOPE] = canonical_json_bytes(leaf_envelope)
    if inventory_root is not None:
        owner = inventory_root.absolute()
        if Path(checked["path"]) != owner / "manifest" or manifest_digest is None:
            raise ValueError("Shared inputs require their run's frozen manifest and selected digest")
        if destination.absolute().parent not in (owner, owner / "inputs"):
            raise ValueError("Prepare referenced inputs under their retained inventory root")
        request = json.loads(documents["request.json"])
        evidence = options.get("operator_evidence", ())
        seal_attachment_manifest(checked, publishing_evidence=bool(evidence))
        entries = _attachment_files(checked, request, evidence)
        request["attachment_inventory"] = {"manifest_sha256": manifest_digest, "files": entries}
        documents = {name: raw for name, raw in documents.items() if not name.startswith("assets/")}
        documents["request.json"] = _encoded(request)
        return _prepare_bundle(None, composition, destination, documents,
                               partial(_inspect_snapshot, leaf_input=True, material=False, inventory_root=owner),
                               on_staged=on_staged)
    return _prepare_bundle(root, composition, destination, documents, inspect_input, on_staged=on_staged)


def export_input(source: Path, destination: Path) -> dict:
    """Materialize a verified leaf, including its frozen definitions and ordered evidence."""
    saved = inspect_input(source, material=True)
    request = dict(saved["request"])
    inventory = request.pop("attachment_inventory", None)
    documents = {"request.json": _encoded(request), "task.txt": _single_file(source / "task.txt", MAX_TREE_BYTES)[0],
                 "prompt.txt": saved["prompt"].encode("utf-8")}
    if "leaf_envelope" in saved:
        documents[_LEAF_ENVELOPE] = canonical_json_bytes(saved["leaf_envelope"])
    for entry in request.get("operator_evidence", ()):
        name = "assets/" + entry["uri"]
        documents[name] = (read_attachment(Path(saved["inventory_root"]), inventory["files"][entry["uri"]])
                           if inventory is not None else _single_file(source / name, entry["size"])[0])
    return _prepare_bundle(input_assets(saved), saved["composition"], destination, documents, inspect_input)
