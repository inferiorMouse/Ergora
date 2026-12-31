"""Thin host orchestration over template_forge_eval.HostRunner.compare and StagedArm."""

from __future__ import annotations

import json
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ergora.definitions import agents, workflows
from ergora.identity import sha256_bytes
from ergora.improvement import template_forge_eval as forge
from ergora.storage import assets
from ergora.storage.state import State

TRUST_KEY_MAX_BYTES = 4096
COMPARISON_ROLES = forge._ROLES
OBSERVATION_GRADER_PATH = Path(__file__).resolve().with_name("_observation_grader.py")

_MANIFEST_ALLOWED_FIELDS = frozenset({
    "run_id",
    "objective",
    "cases",
    "grader_sha256",
    "environment",
    "model_id",
    "routing_id",
    "reasoning_mode",
    "effort",
    "sampling",
    "grant",
    "budget_micros",
    "wall_seconds",
    "repeats",
    "min_repeats",
    "tolerances",
    "round",
    "head",
    "leaf",
    "attempt",
    "subject_digest",
    "writer_arm",
    "workspace_sha256",
    "improvement_objective",
})
_SCAFFOLD_METADATA_FIELDS = frozenset({
    "template_schema_version",
    "advisory_only",
    "execution_authorized",
    "opportunity_key",
    "project",
    "workflow_id",
    "target",
    "predeclared_criteria",
    "suggested_arms",
    "arms",
    "witness_run_ids",
    "observed_model_regimes",
})
_CASE_FIELDS = frozenset({"case_id", "input_digest", "kind", "oracle", "protected", "domain", "role"})


def read_host_key(path: Path) -> bytes:
    """Read a symlink-safe 32..4096 byte HMAC key."""
    key = assets.read_regular_bytes(path, max_bytes=TRUST_KEY_MAX_BYTES, reject_symlink_ancestors=True)
    forge.validate_host_key(key)
    return key


def read_json_object(path: Path, *, label: str, max_bytes: int = assets.MAX_TREE_BYTES) -> dict[str, Any]:
    raw = assets.read_regular_bytes(path, max_bytes=max_bytes, reject_symlink_ancestors=True)
    parsed = assets.parse_json(raw.decode("utf-8"), label, finite=True, bounded=True)
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} must contain a JSON object")
    return parsed


def _parse_cases(raw_cases: Any) -> tuple[forge.CaseSpec, ...]:
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("Comparison manifest requires a non-empty 'cases' array")
    cases: list[forge.CaseSpec] = []
    for item in raw_cases:
        if not isinstance(item, dict):
            raise ValueError("Each scheduled case must be a JSON object")
        extra = set(item) - _CASE_FIELDS
        if extra:
            raise ValueError(f"Unsupported case fields: {', '.join(sorted(extra))}")
        case = forge.CaseSpec(**item)
        case.validate()
        cases.append(case)
    return tuple(cases)


def _install_matching_preset(temp_home: Path, kind: str, dep_id: str, version: str, digest: str) -> bool:
    owner = agents if kind == "agent" else workflows
    presets = workflows.presets_by_id()
    for preset_id in presets:
        with tempfile.TemporaryDirectory(prefix="forge-preset-probe-") as probe_tmp:
            probe_state = State(Path(probe_tmp))
            try:
                workflows.install_preset(probe_state, preset_id)
                installed = owner.library(probe_state.root).get(dep_id, version)
            except (OSError, ValueError, KeyError):
                continue
            candidate = Path(installed["path"])
            if owner.inspect_bundle(candidate, material=True)["digest"] == digest:
                owner.library(temp_home).import_bundle(candidate, expected_digest=digest)
                return True
    return False


def _import_workflow_closure(
    temp_home: Path,
    bundle_path: Path,
    *,
    state: State | None,
) -> dict[str, Any]:
    root_doc = workflows.inspect_bundle(bundle_path, material=True)
    visited: set[tuple[str, str]] = set()

    def import_dep(ref: dict[str, Any]) -> None:
        kind = str(ref["kind"])
        dep_id = str(ref["id"])
        version = str(ref["version"])
        digest = str(ref["digest"])
        if (kind, digest) in visited:
            return
        visited.add((kind, digest))
        owner = agents if kind == "agent" else workflows
        source: Path | None = None
        if state is not None:
            try:
                installed = owner.library(state.root).get(dep_id, version)
                candidate = Path(installed["path"])
                inspected = owner.inspect_bundle(candidate, material=True)
                if inspected["digest"] == digest:
                    source = candidate
            except (OSError, ValueError, KeyError):
                source = None
        if source is not None:
            if kind == "workflow":
                sub_doc = workflows.inspect_bundle(source, material=True)
                for node in sub_doc["definition"].get("nodes", ()):
                    if isinstance(node, dict) and isinstance(node.get("ref"), dict):
                        import_dep(node["ref"])
            owner.library(temp_home).import_bundle(source, expected_digest=digest)
            return
        if not _install_matching_preset(temp_home, kind, dep_id, version, digest):
            raise ValueError(
                f"Cannot resolve staged dependency {kind}/{dep_id}@{version} ({digest[:12]}); "
                "pass --deps-dir or pre-stage a compiled manifest directory"
            )

    for node in root_doc["definition"].get("nodes", ()):
        if isinstance(node, dict) and isinstance(node.get("ref"), dict):
            import_dep(node["ref"])
    workflows.library(temp_home).import_bundle(bundle_path, expected_digest=root_doc["digest"])
    return root_doc


def _default_grant_for_arm(path: Path) -> dict[str, Any]:
    if (path / "manifest.json").is_file():
        checked = workflows.inspect_manifest(path, material=True)
        return dict(checked["composition"]["grant"])
    if (path / "workflow.json").is_file():
        defn = workflows.inspect_bundle(path, material=True)["definition"]
        return {"schema_version": 1, "permissions": defn["permissions"], "limits": defn["limits"]}
    raise ValueError(f"Arm path must be a compiled manifest directory or workflow bundle directory: {path}")


def _resolve_arm_grant(arm_paths: Mapping[str, Path], explicit_grant: dict[str, Any] | None) -> dict[str, Any]:
    if explicit_grant is not None:
        return explicit_grant
    anchor = arm_paths.get("incumbent") or next(iter(arm_paths.values()))
    return _default_grant_for_arm(anchor)


def stage_arms(
    arm_paths: Mapping[str, Path],
    stage_root: Path,
    *,
    grant: dict[str, Any] | None = None,
    deps_dir: Path | None = None,
    state: State | None = None,
) -> tuple[dict[str, forge.StagedArm], dict[str, Any]]:
    """Load compiled manifest dirs directly or compile raw workflow bundles into StagedArms."""
    if not arm_paths:
        raise ValueError("At least one comparison arm is required")
    for role, path in arm_paths.items():
        if role not in forge._ROLES:
            raise ValueError(f"Unsupported arm role {role!r}; expected one of {', '.join(forge._ROLES)}")
        assets.inventory_tree(path, label=f"Arm {role}", max_directories=500, max_depth=32, reject_symlink_ancestors=True)
    effective_grant = _resolve_arm_grant(arm_paths, grant)
    staged: dict[str, forge.StagedArm] = {}
    for role, path in arm_paths.items():
        if (path / "manifest.json").is_file():
            staged[role] = forge.StagedArm(arm_id=role, role=role, manifest=path)
            continue
        if not (path / "workflow.json").is_file():
            raise ValueError(f"Arm {role!r} must be a compiled manifest or workflow bundle directory: {path}")
        dest = stage_root / role
        dest.parent.mkdir(parents=True, exist_ok=True)
        if deps_dir is not None:
            staged[role] = forge.StagedWorkflow(path, deps_dir).stage(dest, arm_id=role, role=role, grant=effective_grant)
            continue
        with tempfile.TemporaryDirectory(prefix="forge-cli-stage-") as tmp:
            temp_home = Path(tmp)
            root_doc = _import_workflow_closure(temp_home, path, state=state)
            defn = root_doc["definition"]
            workflows.prepare_manifest(temp_home, defn["id"], defn["version"], effective_grant, dest)
        staged[role] = forge.StagedArm(arm_id=role, role=role, manifest=dest)
    return staged, effective_grant


def build_observation_runner(
    observations_path: Path,
    logs_dir: Path,
    *,
    timeout: float = 30.0,
) -> forge.HostRunner:
    """Create a sandboxed HostRunner pinned to the built-in observation replay grader and observations file."""
    obs_doc = read_json_object(observations_path, label="Comparison observations")
    raw_receipts = obs_doc.get("execution_receipts")
    receipts: dict[str, str] = {}
    if raw_receipts is not None:
        if not isinstance(raw_receipts, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_receipts.items()
        ):
            raise ValueError("observations.execution_receipts must be a string-to-string mapping")
        receipts = dict(raw_receipts)
    obs_resolved = observations_path.resolve()
    return forge.HostRunner(
        command=(sys.executable, "-I", "-B", str(OBSERVATION_GRADER_PATH), str(obs_resolved)),
        logs=logs_dir,
        timeout=timeout,
        grader_files=(OBSERVATION_GRADER_PATH, obs_resolved),
        execution_receipts=receipts,
    )


def build_comparison_manifest(
    manifest_doc: Mapping[str, Any],
    staged_arms: Mapping[str, forge.StagedArm],
    *,
    grant: dict[str, Any],
    grader_sha256: str,
    subject_overrides: Mapping[str, Any] | None = None,
) -> forge.ComparisonManifest:
    """Construct and validate a frozen ComparisonManifest from host JSON + staged arm digests."""
    unknown = set(manifest_doc) - _MANIFEST_ALLOWED_FIELDS - _SCAFFOLD_METADATA_FIELDS
    if unknown:
        raise ValueError(f"Unsupported comparison manifest fields: {', '.join(sorted(unknown))}")
    declared_grader = manifest_doc.get("grader_sha256")
    if (
        isinstance(declared_grader, str)
        and declared_grader.strip()
        and not declared_grader.startswith("<")
        and declared_grader != grader_sha256
    ):
        raise ValueError("Manifest grader_sha256 does not match the pinned host observation grader")
    fields: dict[str, Any] = {
        key: value
        for key, value in manifest_doc.items()
        if key in _MANIFEST_ALLOWED_FIELDS and key not in {"cases", "grader_sha256", "grant"}
    }
    if subject_overrides:
        for key in ("run_id", "round", "leaf", "attempt", "head", "workspace_sha256"):
            if key in subject_overrides:
                fields[key] = subject_overrides[key]
    required = ("run_id", "objective", "environment", "model_id", "routing_id", "reasoning_mode", "effort",
                "sampling", "budget_micros", "wall_seconds")
    missing = [key for key in required if key not in fields]
    if missing:
        raise ValueError(f"Comparison manifest missing required fields: {', '.join(missing)}")
    cases = _parse_cases(manifest_doc.get("cases"))
    arm_digests = {role: stage.digests() for role, stage in staged_arms.items()}
    manifest = forge.ComparisonManifest(
        cases=cases,
        arms=arm_digests,
        grant=grant,
        grader_sha256=grader_sha256,
        **fields,
    )
    manifest.document()
    return manifest


def manifest_from_archive(archive_bytes: bytes, *, key: bytes) -> forge.ComparisonManifest:
    """Authenticate a signed comparison archive and reconstruct its frozen ComparisonManifest."""
    body = forge._authenticate(archive_bytes, None, key=key)
    binding = body["binding"]
    if "cases" not in binding:
        raise ValueError("Counterfactual archive must contain a ComparisonManifest binding")
    cases = forge._schedule(binding)
    manifest_fields = {k: v for k, v in binding.items() if k not in {"cases", "oracle_sha256"}}
    return forge.ComparisonManifest(cases=cases, **manifest_fields)


def run_comparison(
    state: State | None,
    *,
    manifest_path: Path,
    arm_paths: Mapping[str, Path],
    observations_path: Path,
    key_path: Path,
    deps_dir: Path | None = None,
    timeout: float = 30.0,
) -> tuple[bytes, dict[str, Any]]:
    """Run HostRunner.compare with pinned observations and return (archive_bytes, summary)."""
    key = read_host_key(key_path)
    manifest_doc = read_json_object(manifest_path, label="Comparison manifest")
    explicit_grant = manifest_doc.get("grant")
    if explicit_grant is not None and not isinstance(explicit_grant, dict):
        raise ValueError("Comparison manifest 'grant' must be a JSON object")
    with tempfile.TemporaryDirectory(prefix="ergora-exp-compare-") as tmp:
        tmp_path = Path(tmp)
        staged_arms, effective_grant = stage_arms(
            arm_paths,
            tmp_path / "arms",
            grant=explicit_grant,
            deps_dir=deps_dir,
            state=state,
        )
        runner = build_observation_runner(observations_path, tmp_path / "logs", timeout=timeout)
        manifest = build_comparison_manifest(
            manifest_doc,
            staged_arms,
            grant=effective_grant,
            grader_sha256=runner.grader_sha256(),
        )
        archive = runner.compare(staged_arms, manifest, key=key)
    receipt = forge.replay_host_check(archive, key=key)
    summary = {
        "archive_sha256": sha256_bytes(archive),
        "comparison_manifest_sha256": receipt["comparison_manifest_sha256"],
        "status": receipt["status"],
        "winner_arm": receipt["winner_arm"],
        "comparative_verdict": receipt["comparative_verdict"],
        "arms": sorted(arm_paths),
        "workflow_digests": {
            role: json.loads(archive)["body"]["bundles"][role]["workflow_digest"]
            for role in sorted(arm_paths)
        },
        "arm_summaries": receipt["arm_summaries"],
        "paired_deltas": receipt["paired_deltas"],
    }
    return archive, summary
