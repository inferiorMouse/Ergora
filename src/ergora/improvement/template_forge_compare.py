"""Thin host orchestration over template_forge_eval.HostRunner.compare and StagedArm."""

from __future__ import annotations

import json
import math
import re
import shutil
import sys
import tempfile
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeGuard

from ergora.definitions import agents, workflows
from ergora.identity import sha256_bytes
from ergora.improvement import template_forge_eval as forge
from ergora.storage import assets
from ergora.storage.state import State

TRUST_KEY_MAX_BYTES = 4096
COMPARISON_ROLES = forge._ROLES
OBSERVATION_GRADER_PATH = Path(__file__).resolve().with_name("_observation_grader.py")

_SHA = re.compile(r"[0-9a-f]{64}")
_HEAD = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_GRADER_PLACEHOLDER = "<GRADER_SHA256>"
_VALID_ARM_ROLE_SETS = (
    frozenset({"incumbent", "proposed"}),
    frozenset({"incumbent", "simplified"}),
    frozenset(COMPARISON_ROLES),
)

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
    "pricing_table",
    "pricing_table_sha256",
    "split",
    "holdout_epoch",
    "max_holdout_queries",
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


def _remove_tree(path: Path) -> None:
    with suppress(FileNotFoundError):
        shutil.rmtree(path)


@dataclass(frozen=True)
class ManagedHostComparison(forge.HostComparison):
    """HostComparison owning temporary staging/log directories with explicit cleanup."""

    cleanup_dir: Path | None = field(default=None, repr=False)

    def close(self) -> None:
        if self.cleanup_dir is None or not self.cleanup_dir.exists():
            return
        arms_dir = self.cleanup_dir / "arms"
        if arms_dir.exists():
            _remove_tree(arms_dir)
        logs_dir = self.cleanup_dir / "logs"
        has_unconfirmed_slot = False
        if logs_dir.is_dir():
            for slot in logs_dir.iterdir():
                if slot.is_dir() and (slot / "process-leader.json").exists() and not (slot / "process-exited.json").exists():
                    has_unconfirmed_slot = True
                    break
        if not has_unconfirmed_slot:
            _remove_tree(self.cleanup_dir)

    def __enter__(self) -> ManagedHostComparison:
        return self

    def __exit__(self, _exc_type: object, exc_val: BaseException | None, _tb: object) -> None:
        if exc_val is not None:
            try:
                self.close()
            except Exception as cleanup_err:
                exc_val.add_note(f"Failed to clean up counterfactual staging directory: {cleanup_err}")
            return
        self.close()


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
    seen_ids: set[str] = set()
    for item in raw_cases:
        if not isinstance(item, dict):
            raise ValueError("Each scheduled case must be a JSON object")
        extra = set(item) - _CASE_FIELDS
        if extra:
            raise ValueError(f"Unsupported case fields: {', '.join(sorted(extra))}")
        case = forge.CaseSpec(**item)
        case.validate()
        if case.case_id in seen_ids:
            raise ValueError(f"Duplicate scheduled case_id: {case.case_id}")
        seen_ids.add(case.case_id)
        cases.append(case)
    return tuple(cases)


def _finite(value: Any) -> TypeGuard[int | float]:
    return type(value) in (int, float) and math.isfinite(value)


def _arm_workflow_placeholder(role: str) -> str:
    return f"<{role.upper()}_WORKFLOW_SHA256>"


def _validate_declared_grader(manifest_doc: Mapping[str, Any], expected_grader_sha256: str | None) -> None:
    if "grader_sha256" not in manifest_doc:
        return
    declared = manifest_doc["grader_sha256"]
    if declared == _GRADER_PLACEHOLDER:
        return
    if not isinstance(declared, str) or not _SHA.fullmatch(declared):
        raise ValueError(
            "Manifest grader_sha256 must be a lowercase 64-hex SHA-256 digest or '<GRADER_SHA256>' placeholder"
        )
    if expected_grader_sha256 is not None and declared != expected_grader_sha256:
        raise ValueError("Manifest grader_sha256 does not match the pinned host observation grader")


def _validate_declared_arms(
    manifest_doc: Mapping[str, Any],
    arm_roles: Collection[str],
    staged_arm_digests: Mapping[str, Mapping[str, Any]] | None,
) -> None:
    if "arms" not in manifest_doc:
        return
    declared_arms = manifest_doc["arms"]
    if not isinstance(declared_arms, Mapping) or not declared_arms:
        raise ValueError("Manifest 'arms' must be a non-empty JSON object keyed by arm role")
    expected_roles = set(arm_roles)
    if set(declared_arms) != expected_roles:
        raise ValueError(
            f"Manifest declared arms {sorted(declared_arms)} do not match supplied arms {sorted(expected_roles)}"
        )
    for role, entry in declared_arms.items():
        if not isinstance(entry, Mapping):
            raise ValueError(f"Manifest arm {role!r} must be a JSON object")
        if "role" in entry and entry["role"] != role:
            raise ValueError(f"Manifest arm {role!r} declares mismatched role {entry['role']!r}")
        if "workflow_digest" in entry:
            declared_digest = entry["workflow_digest"]
            if declared_digest != _arm_workflow_placeholder(role):
                if not isinstance(declared_digest, str) or not _SHA.fullmatch(declared_digest):
                    raise ValueError(
                        f"Manifest arm {role!r} workflow_digest must be a lowercase 64-hex SHA-256 digest "
                        f"or '{_arm_workflow_placeholder(role)}' placeholder"
                    )
                if staged_arm_digests is not None:
                    actual_digest = staged_arm_digests[role].get("workflow_digest")
                    if declared_digest != actual_digest:
                        raise ValueError(
                            f"Manifest arm {role!r} workflow_digest mismatch: declared {declared_digest}, "
                            f"staged {actual_digest}"
                        )
        if "manifest_sha256" in entry:
            declared_manifest_sha = entry["manifest_sha256"]
            if not isinstance(declared_manifest_sha, str) or not _SHA.fullmatch(declared_manifest_sha):
                raise ValueError(f"Manifest arm {role!r} manifest_sha256 must be a lowercase 64-hex SHA-256 digest")
            if staged_arm_digests is not None:
                actual_manifest_sha = staged_arm_digests[role].get("manifest_sha256")
                if declared_manifest_sha != actual_manifest_sha:
                    raise ValueError(
                        f"Manifest arm {role!r} manifest_sha256 mismatch: declared {declared_manifest_sha}, "
                        f"staged {actual_manifest_sha}"
                    )


def validate_manifest_document(
    manifest_doc: Mapping[str, Any],
    *,
    arm_roles: Collection[str],
    require_subject_fields: bool = True,
    expected_grader_sha256: str | None = None,
    staged_arm_digests: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[tuple[forge.CaseSpec, ...], int]:
    """Validate comparison manifest structure and pins side-effect-free for both admission and execution."""
    if not isinstance(manifest_doc, Mapping):
        raise ValueError("Comparison manifest must contain a JSON object")
    unknown = set(manifest_doc) - _MANIFEST_ALLOWED_FIELDS - _SCAFFOLD_METADATA_FIELDS
    if unknown:
        raise ValueError(f"Unsupported comparison manifest fields: {', '.join(sorted(unknown))}")
    _validate_declared_grader(manifest_doc, expected_grader_sha256)
    _validate_declared_arms(manifest_doc, arm_roles, staged_arm_digests)

    if "grant" in manifest_doc and not isinstance(manifest_doc["grant"], Mapping):
        raise ValueError("Comparison manifest 'grant' must be a JSON object")

    subject_digest = manifest_doc.get("subject_digest", "")
    if not isinstance(subject_digest, str) or (subject_digest and not _SHA.fullmatch(subject_digest)):
        raise ValueError("Comparison manifest 'subject_digest' must be a lowercase 64-hex SHA-256 digest")

    role_set = frozenset(arm_roles)
    if subject_digest:
        if role_set != frozenset({"incumbent"}):
            raise ValueError("Read-only subject qualification requires only the 'incumbent' arm")
    elif role_set not in _VALID_ARM_ROLE_SETS:
        raise ValueError(f"Unsupported comparison arm set: {sorted(role_set)}")

    required_strings = ("objective", "environment", "model_id", "routing_id", "reasoning_mode", "effort")
    if require_subject_fields:
        required_strings = ("run_id", *required_strings)
    for name in required_strings:
        value = manifest_doc.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Missing comparison {name}")

    if require_subject_fields and not subject_digest:
        for name in ("leaf", "attempt"):
            value = manifest_doc.get(name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Missing comparison {name}")
        head = manifest_doc.get("head")
        if not isinstance(head, str) or not _HEAD.fullmatch(head):
            raise ValueError("Comparison manifest requires a full 40- or 64-hex 'head'")

    sampling = manifest_doc.get("sampling")
    if not isinstance(sampling, Mapping):
        raise ValueError("Comparison manifest requires a 'sampling' JSON object")

    repeats = manifest_doc.get("repeats", 1)
    min_repeats = manifest_doc.get("min_repeats", 1)
    round_num = manifest_doc.get("round", 1)
    budget_micros = manifest_doc.get("budget_micros")
    wall_seconds = manifest_doc.get("wall_seconds")
    if (
        any(type(v) is not int or v < 1 for v in (round_num, repeats, min_repeats))
        or type(budget_micros) is not int
        or budget_micros < 0
        or not _finite(wall_seconds)
        or wall_seconds <= 0
    ):
        raise ValueError("Invalid schedule or authorized spending in comparison manifest")

    tolerances = manifest_doc.get("tolerances", {})
    if (
        not isinstance(tolerances, Mapping)
        or set(tolerances) - {"quality", "cost_micros", "prompt_bytes", "nodes"}
        or any(not _finite(v) or v < 0 for v in tolerances.values())
        or tolerances.get("quality", 0) > 1
    ):
        raise ValueError("Invalid comparison tolerances")

    imp_obj = manifest_doc.get("improvement_objective", "")
    if not isinstance(imp_obj, str) or (imp_obj and imp_obj not in forge.IMPROVEMENT_OBJECTIVES):
        raise ValueError("Unsupported improvement_objective")

    writer_arm = manifest_doc.get("writer_arm", "")
    if not isinstance(writer_arm, str) or (writer_arm and writer_arm not in (role_set - {"incumbent"})):
        raise ValueError("Unsupported writer_arm for comparison arms")

    cases = _parse_cases(manifest_doc.get("cases"))
    if subject_digest and any(case.kind != "read_only_qualification" for case in cases):
        raise ValueError("Subject qualification requires read_only_qualification cases")
    return cases, repeats


def validate_observations_document(
    obs_doc: Mapping[str, Any],
    *,
    expected_arms: Collection[str] | None = None,
    expected_cases: Sequence[forge.CaseSpec] | None = None,
    repeats: int | None = None,
) -> dict[str, str]:
    """Validate pre-collected observation JSON structure and return optional execution_receipts."""
    if not isinstance(obs_doc, Mapping):
        raise ValueError("Comparison observations must contain a JSON object")
    raw_receipts = obs_doc.get("execution_receipts")
    receipts: dict[str, str] = {}
    if raw_receipts is not None:
        if not isinstance(raw_receipts, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_receipts.items()
        ):
            raise ValueError("observations.execution_receipts must be a string-to-string mapping")
        receipts = dict(raw_receipts)

    table = obs_doc.get("observations") if "observations" in obs_doc else obs_doc
    if not isinstance(table, Mapping) or not table:
        raise ValueError("Comparison observations table must be a non-empty JSON object keyed by arm")

    if expected_arms is not None and expected_cases is not None and repeats is not None:
        for arm in expected_arms:
            arm_cases = table.get(arm)
            if not isinstance(arm_cases, Mapping):
                raise ValueError(f"Missing observations for arm {arm!r}")
            for case in expected_cases:
                if case.case_id not in arm_cases:
                    raise ValueError(f"Missing observation for arm={arm!r}, case_id={case.case_id!r}")
                entry = arm_cases[case.case_id]
                if isinstance(entry, list):
                    if len(entry) < repeats or any(not isinstance(item, Mapping) for item in entry[:repeats]):
                        raise ValueError(
                            f"Observations for arm={arm!r}, case_id={case.case_id!r} must provide {repeats} JSON object(s)"
                        )
                elif repeats == 1:
                    if not isinstance(entry, Mapping):
                        raise ValueError(
                            f"Observation for arm={arm!r}, case_id={case.case_id!r} must be a JSON object"
                        )
                else:
                    raise ValueError(
                        f"Expected list of {repeats} repeat observations for arm={arm!r}, case_id={case.case_id!r}"
                    )
    return receipts


def _import_workflow_closure(
    temp_home: Path,
    bundle_path: Path,
    *,
    state: State | None,
) -> dict[str, Any]:
    root_doc = workflows.inspect_bundle(bundle_path, material=True)
    visited: set[tuple[str, str]] = set()
    in_progress: set[tuple[str, str]] = set()
    preset_ids = tuple(workflows.presets_by_id())

    def _import_from_library(source_root: Path, ref: Mapping[str, Any]) -> bool:
        kind = str(ref["kind"])
        dep_id = str(ref["id"])
        version = str(ref["version"])
        digest = str(ref["digest"])
        owner = agents if kind == "agent" else workflows
        try:
            installed = owner.library(source_root).get(dep_id, version)
            candidate = Path(installed["path"])
            inspected = owner.inspect_bundle(candidate, material=True)
        except (OSError, ValueError, KeyError):
            return False
        if inspected["digest"] != digest:
            return False
        if kind == "workflow":
            for node in inspected["definition"].get("nodes", ()):
                if isinstance(node, Mapping) and isinstance(node.get("ref"), Mapping):
                    import_dep(node["ref"], preferred_root=source_root)
        owner.library(temp_home).import_bundle(candidate, expected_digest=digest)
        return True

    def import_dep(ref: Mapping[str, Any], *, preferred_root: Path | None = None) -> None:
        kind = str(ref["kind"])
        dep_id = str(ref["id"])
        version = str(ref["version"])
        digest = str(ref["digest"])
        key = (kind, digest)
        if key in visited:
            return
        if key in in_progress:
            raise ValueError(f"Cyclic workflow dependency closure at {kind}/{dep_id}@{version}")
        in_progress.add(key)
        try:
            if preferred_root is not None and _import_from_library(preferred_root, ref):
                visited.add(key)
                return
            if state is not None and state.root != preferred_root and _import_from_library(state.root, ref):
                visited.add(key)
                return
            for preset_id in preset_ids:
                with tempfile.TemporaryDirectory(prefix="forge-preset-probe-") as probe_tmp:
                    probe_state = State(Path(probe_tmp))
                    try:
                        workflows.install_preset(probe_state, preset_id)
                    except (OSError, ValueError, KeyError):
                        continue
                    if _import_from_library(probe_state.root, ref):
                        visited.add(key)
                        return
            raise ValueError(
                f"Cannot resolve staged dependency {kind}/{dep_id}@{version} ({digest[:12]}); "
                "pass --deps-dir or pre-stage a compiled manifest directory"
            )
        finally:
            in_progress.discard(key)

    for node in root_doc["definition"].get("nodes", ()):
        if isinstance(node, Mapping) and isinstance(node.get("ref"), Mapping):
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


def extract_arm_runtime_configs(
    manifest_doc: Mapping[str, Any],
    arm_roles: Collection[str],
) -> dict[str, dict[str, Any]] | None:
    declared_arms = manifest_doc.get("arms")
    configs: dict[str, dict[str, Any]] = {}
    if isinstance(declared_arms, Mapping):
        for role in arm_roles:
            arm_entry = declared_arms.get(role)
            if isinstance(arm_entry, Mapping) and isinstance(arm_entry.get("runtime_config"), Mapping):
                configs[role] = dict(arm_entry["runtime_config"])
    raw_model = manifest_doc.get("model_id")
    if isinstance(raw_model, str) and "/" in raw_model:
        backend, model = raw_model.split("/", 1)
        if backend.strip() and model.strip():
            fallback = {"backend": backend.strip(), "model_id": model.strip()}
            for role in arm_roles:
                if role not in configs:
                    configs[role] = dict(fallback)
    return configs or None


def stage_arms(
    arm_paths: Mapping[str, Path],
    stage_root: Path,
    *,
    grant: dict[str, Any] | None = None,
    arm_grants: Mapping[str, dict[str, Any]] | None = None,
    arm_runtime_configs: Mapping[str, Mapping[str, Any]] | None = None,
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
    if arm_grants is not None:
        missing_grants = sorted(set(arm_paths) - set(arm_grants))
        if missing_grants:
            raise ValueError(f"Missing explicit arm_grants for role(s): {', '.join(missing_grants)}")
    effective_grant = _resolve_arm_grant(arm_paths, grant)
    staged: dict[str, forge.StagedArm] = {}
    for role, path in arm_paths.items():
        role_runtime = dict(arm_runtime_configs[role]) if arm_runtime_configs and role in arm_runtime_configs else {}
        if (path / "manifest.json").is_file():
            staged[role] = forge.StagedArm(arm_id=role, role=role, manifest=path, runtime_config=role_runtime)
            continue
        if not (path / "workflow.json").is_file():
            raise ValueError(f"Arm {role!r} must be a compiled manifest or workflow bundle directory: {path}")
        dest = stage_root / role
        dest.parent.mkdir(parents=True, exist_ok=True)
        role_grant = dict(arm_grants[role]) if arm_grants is not None else effective_grant
        if deps_dir is not None:
            staged[role] = forge.StagedWorkflow(path, deps_dir).stage(
                dest, arm_id=role, role=role, grant=role_grant, runtime_config=role_runtime,
            )
            continue
        with tempfile.TemporaryDirectory(prefix="forge-cli-stage-") as tmp:
            temp_home = Path(tmp)
            root_doc = _import_workflow_closure(temp_home, path, state=state)
            defn = root_doc["definition"]
            workflows.prepare_manifest(temp_home, defn["id"], defn["version"], role_grant, dest)
        staged[role] = forge.StagedArm(arm_id=role, role=role, manifest=dest, runtime_config=role_runtime)
    return staged, effective_grant


def observation_grader_sha256(observations_path: Path) -> str:
    """Compute the pinned HostRunner grader_sha256 for the built-in observation grader without side effects."""
    obs_resolved = observations_path.resolve()
    return forge.HostRunner(
        command=(sys.executable, "-I", "-B", str(OBSERVATION_GRADER_PATH), str(obs_resolved)),
        logs=Path("."),
        timeout=1.0,
        grader_files=(OBSERVATION_GRADER_PATH, obs_resolved),
    ).grader_sha256()


def build_observation_runner(
    observations_path: Path,
    logs_dir: Path,
    *,
    timeout: float = 30.0,
    expected_arms: Collection[str] | None = None,
    expected_cases: Sequence[forge.CaseSpec] | None = None,
    repeats: int | None = None,
) -> forge.HostRunner:
    """Create a sandboxed HostRunner pinned to the built-in observation replay grader and observations file."""
    obs_doc = read_json_object(observations_path, label="Comparison observations")
    receipts = validate_observations_document(
        obs_doc, expected_arms=expected_arms, expected_cases=expected_cases, repeats=repeats,
    )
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
    merged_doc: dict[str, Any] = dict(manifest_doc)
    if subject_overrides:
        for key in ("run_id", "round", "leaf", "attempt", "head", "workspace_sha256"):
            if key in subject_overrides:
                merged_doc[key] = subject_overrides[key]
    arm_digests = {role: stage.digests() for role, stage in staged_arms.items()}
    cases, _ = validate_manifest_document(
        merged_doc,
        arm_roles=staged_arms.keys(),
        require_subject_fields=True,
        expected_grader_sha256=grader_sha256,
        staged_arm_digests=arm_digests,
    )
    fields: dict[str, Any] = {
        key: value
        for key, value in merged_doc.items()
        if key in _MANIFEST_ALLOWED_FIELDS and key not in {"cases", "grader_sha256", "grant"}
    }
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
    expected_grader = observation_grader_sha256(observations_path)
    cases, repeats = validate_manifest_document(
        manifest_doc,
        arm_roles=arm_paths.keys(),
        require_subject_fields=True,
        expected_grader_sha256=expected_grader,
    )
    explicit_grant = manifest_doc.get("grant")
    if explicit_grant is not None and not isinstance(explicit_grant, dict):
        raise ValueError("Comparison manifest 'grant' must be a JSON object")
    arm_runtime_configs = extract_arm_runtime_configs(manifest_doc, arm_paths.keys())
    with tempfile.TemporaryDirectory(prefix="ergora-exp-compare-") as tmp:
        tmp_path = Path(tmp)
        staged_arms, effective_grant = stage_arms(
            arm_paths,
            tmp_path / "arms",
            grant=explicit_grant,
            arm_runtime_configs=arm_runtime_configs,
            deps_dir=deps_dir,
            state=state,
        )
        runner = build_observation_runner(
            observations_path,
            tmp_path / "logs",
            timeout=timeout,
            expected_arms=staged_arms.keys(),
            expected_cases=cases,
            repeats=repeats,
        )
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
