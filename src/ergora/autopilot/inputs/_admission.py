"""Evaluate evidence trust and bind leaf membership, permissions and review requirements."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import ergora.agents.mcp.scope as mcp_scope
from ergora.autopilot.inputs import _grants, _provenance, _snapshots
from ergora.autopilot.policy import profiles, trial_custody
from ergora.autopilot.policy._types import MAX_EVIDENCE_FILE_BYTES, MAX_EVIDENCE_FILES
from ergora.autopilot.state import _projections, _rounds
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.definitions import evidence_report, graph_contracts, skill_material
from ergora.definitions import workflows as workflow_definitions
from ergora.graph import kernel
from ergora.improvement.template_forge_eval import COUNTERFACTUAL_CHECK
from ergora.review import findings, preflight, tiering
from ergora.runtime import landlock
from ergora.storage import blobs
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import State

EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION = "operator_attestation"
EVIDENCE_TRUST_LEVEL_MISSING = "missing"
REVIEW_STAGE_MEASURED_ADOPTION = "measured-adoption"
MEASURED_ADOPTION_STATUS_MISSING = "missing_evidence"
MEASURED_ADOPTION_STATUS_UNAVAILABLE = "unavailable_requires_trusted_readback"


def build_advisory_blocker_item(
    *,
    producer_leaf: str,
    attempt: int,
    round_num: int,
    payload: dict[str, Any],
    source: str,
) -> dict[str, Any] | None:
    """Build an advisory with no authority effect, skipping invalid UTF-8 text."""
    blocker = str(payload["blocker"]).strip()
    direction = str(payload["suggested_direction"]).strip()
    raw_needed = payload.get("needed_result")
    needed = raw_needed.strip() if isinstance(raw_needed, str) else ""
    evidence_ref = str(payload["evidence_ref"]).strip()
    # Validate before truncation so an unencodable suffix cannot become a different valid advisory.
    try:
        for text in (producer_leaf, blocker, direction, needed, evidence_ref, source):
            text.encode("utf-8")
    except UnicodeEncodeError:
        return None
    identity = {
        "producer_leaf": producer_leaf,
        "attempt": attempt,
        "round": round_num,
        "blocker": blocker[:512],
        "suggested_direction": direction[:256],
        "needed_result": needed[:512] or None,
        "evidence_ref": evidence_ref[:256],
    }
    return {
        "id": canonical_sha256(identity)[:12],
        **identity,
        "authority_effect": "none",
        "source": source,
    }


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _is_evidence_digest_entry(entry: object) -> bool:
    if not isinstance(entry, dict) or set(entry) != {"name", "sha256", "bytes"}:
        return False
    name, size = entry["name"], entry["bytes"]
    return (
        isinstance(name, str) and "\x00" not in name and 0 < len(name.strip()) <= 256
        and _is_sha256(entry["sha256"])
        and type(size) is int and 0 <= size <= MAX_EVIDENCE_FILE_BYTES
    )


def _is_frozen_evidence_file(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    name, size, text = item.get("name"), item.get("size"), item.get("text")
    if (
        not isinstance(name, str) or "\x00" in name or not 0 < len(name.strip()) <= 256
        or type(size) is not int or not 0 < size <= MAX_EVIDENCE_FILE_BYTES
        or not isinstance(text, str) or not 0 < len(text) <= size or "\x00" in text
        or not _is_sha256(item.get("sha256"))
    ):
        return False
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return len(raw) == size and hashlib.sha256(raw).hexdigest() == item["sha256"]


def _is_spilled_evidence_entry(item: object, index: int) -> bool:
    if not isinstance(item, dict):
        return False
    name, size, handle = item.get("name"), item.get("size"), item.get("handle")
    locator = f"{index:04d}"
    return (
        isinstance(name, str) and "\x00" not in name and 0 < len(name.strip()) <= 256
        and item.get("uri") == f"evidence/{locator}"
        and type(size) is int and 0 < size <= _grants.MAX_SPILLED_EVIDENCE_BYTES
        and _is_sha256(item.get("sha256"))
        and isinstance(handle, dict)
        and handle.get("kind") == "ergora.artifact_handle"
        and handle.get("store") == "local_ro"
        and handle.get("locator") == locator
        and handle.get("sealed_readonly") is True
        and handle.get("provenance") == {"name": name}
        and handle.get("sha256") == item["sha256"]
        and handle.get("size_bytes") == size
        and _is_sha256(handle.get("block_table_sha256"))
    )


def _has_frozen_evidence_material(initial_context: dict, extra: dict) -> bool:
    files = initial_context.get("evidence_files")
    if (
        isinstance(files, list) and 1 <= len(files) <= MAX_EVIDENCE_FILES
        and all(_is_frozen_evidence_file(item) for item in files)
    ):
        return True
    spilled = initial_context.get("spilled_evidence")
    if (
        isinstance(spilled, list) and 1 <= len(spilled) <= _grants.MAX_SPILLED_EVIDENCE_FILES
        and all(_is_spilled_evidence_entry(item, idx) for idx, item in enumerate(spilled))
    ):
        return True
    digests = extra.get("evidence_digests")
    return (
        _is_sha256(extra.get("evidence_sha256"))
        and isinstance(digests, list) and 1 <= len(digests) <= MAX_EVIDENCE_FILES
        and all(_is_evidence_digest_entry(entry) for entry in digests)
    )


def evaluate_evidence_trust(initial_context: dict[str, Any]) -> dict[str, Any] | None:
    """Classify frozen material for a measured-adoption review."""
    extra = initial_context.get("extra")
    if not isinstance(extra, dict) or extra.get("review_stage") != REVIEW_STAGE_MEASURED_ADOPTION:
        return None
    report = {
        "review_stage": REVIEW_STAGE_MEASURED_ADOPTION,
        "verified_by_training_readback": False,
        "measured_adoption_eligible": False,
    }
    if not _has_frozen_evidence_material(initial_context, extra):
        return {
            **report,
            "tier": 1,
            "evidence_trust_level": EVIDENCE_TRUST_LEVEL_MISSING,
            "measured_adoption_status": MEASURED_ADOPTION_STATUS_MISSING,
            "reason": (
                "Missing frozen execution evidence material (--evidence-file or verified "
                "evidence_sha256 and evidence_digests)."
            ),
        }
    return {
        **report,
        "tier": 2,
        "evidence_trust_level": EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION,
        "measured_adoption_status": MEASURED_ADOPTION_STATUS_UNAVAILABLE,
        "reason": (
            "SHA-256 verifies submitted file integrity only; review may evaluate method and reported "
            "metrics under operator_attestation, while trusted measured-adoption acceptance is "
            "unavailable until verified training runner/quality readback and live acceptance "
            "authority are wired from the training owner."
        ),
    }


def evaluate_run_evidence_trust(run: dict[str, Any]) -> dict[str, Any] | None:
    """Recompute the gate and refuse a missing measured stage in the frozen context."""
    context = run.get("initial_context")
    trust = evaluate_evidence_trust(context if isinstance(context, dict) else {})
    if trust is not None:
        return trust
    config = run.get("config")
    inputs = config.get("inputs") if isinstance(config, dict) else None
    extra = inputs.get("extra") if isinstance(inputs, dict) else None
    admission = run.get("admission")
    declared_trust = admission.get("evidence_trust") if isinstance(admission, dict) else None
    if any(
        isinstance(item, dict) and item.get("review_stage") == REVIEW_STAGE_MEASURED_ADOPTION
        for item in (extra, declared_trust, run.get("acceptance_report"))
    ):
        raise ValueError("Frozen run inputs disagree on the measured-adoption review stage")
    return None


def _review_admission(report: dict, initial_context: dict) -> None:
    if packet := initial_context.get("review_packet"):
        report["security_surface_touched"] = preflight.security_surface_touched(packet["changed_paths"])
    if bundle := initial_context.get("preflight"):
        report["preflight_sha256"] = bundle["bundle_sha256"]
    if "review_scope" in initial_context["extra"]:
        report["review_scope"] = initial_context["extra"]["review_scope"]


def admission_report(
    config: dict[str, Any],
    initial_context: dict[str, Any],
    routes: list[dict[str, Any]],
    sections: _snapshots.AdmissionSections,
) -> dict[str, Any]:
    """Describe the selected routes, layout coverage, trust boundary, and frozen materials."""
    mode = config["mode"]
    task_snapshot = initial_context["task_file"]
    files = [item["source"] for item in initial_context["context_files"]]
    excerpts = initial_context.get("source_excerpts", [])
    evidence = initial_context.get("evidence_files", [])
    spilled = _grants.spilled_evidence(initial_context)
    diagnostics = list(sections.diagnostics)
    if (
        mode == "text-only"
        and sections.workspace_requested
        and task_snapshot is None
        and not files
        and not excerpts
        and not evidence
        and not spilled
    ):
        diagnostics.append({
            "code": "workspace_context_unavailable",
            "severity": "info",
            "message": "Text-only uses the frozen prompt. Add inputs.task_file, inputs.context_files, inputs.source_excerpts or --evidence-file for source evidence.",
        })
    context: dict[str, Any] = {
        "access": {
            "text-only": "frozen-prompt",
            "task-mcp": "frozen-resources",
        }[mode],
        "task_text_provided": bool(initial_context["task_text"]),
        "task_file": task_snapshot["source"] if task_snapshot else None,
        "context_files": files,
    }
    if excerpts:
        context["source_excerpts"] = [
            {key: item[key] for key in ("path", "source_commit", "file_sha256", "start_line", "end_line")}
            for item in excerpts
        ]
    if evidence:
        context["evidence_files"] = [{key: item[key] for key in ("name", "sha256", "size")} for item in evidence]
    if spilled:
        context["spilled_evidence"] = [{key: item[key] for key in ("name", "uri", "sha256", "size")} for item in spilled]
    if isinstance(initial_context.get("review_packet"), dict):
        context["review_packet"] = dict(initial_context["review_packet"])
        diagnostics.extend(context["review_packet"].get("diagnostics", ()))
    report: dict[str, Any] = {
        **sections.metadata,
        "mode": mode,
        "context": context,
        "routes": routes,
        "diagnostics": diagnostics,
    }
    _review_admission(report, initial_context)
    if sections.flow_map_requirements is not None:
        report["flow_map_requirements"] = sections.flow_map_requirements
    if sections.evidence_trust is not None:
        report["evidence_trust"] = sections.evidence_trust
    if sections.prompt_budgets is not None:
        report["prompt_budgets"] = sections.prompt_budgets
    return report


def frozen_review_requirement(leaf: dict[str, Any], instance: dict[str, Any], run_id: str) -> str:
    requirement = instance.get("review_requirement", "required")
    if leaf.get("review_requirement") != requirement:
        raise ValueError(
            f"Autopilot run {run_id} leaf {leaf['path']} review_requirement differs from frozen manifest instance"
        )
    return requirement


def require_unique_leaf_paths(leaves: list[dict[str, Any]], label: str) -> None:
    if len({str(leaf["path"]) for leaf in leaves}) != len(leaves):
        raise ValueError(f"{label} contains duplicate leaf paths")


def leaf_skill_bindings(checked: dict) -> dict[str, list[dict]]:
    def binding(item: dict) -> dict:
        record = {**item, "relative_path": "manifest/" + item["relative_path"]}
        if "selector" in item:
            record["source_kind"] = "bundled" if item["selector"] == item["skill_id"] else "project"
        return record

    return {
        path: [binding(item) for item in items if not item.get("indexed_skill")]
        for path, items in checked["composition"].get("leaf_skills", {}).items()
        if any(not item.get("indexed_skill") for item in items)
    }


def project_skill_index(checked: dict) -> dict[str, list[dict]]:
    result = {}
    for path, items in checked["composition"].get("leaf_skills", {}).items():
        for item in items:
            if item.get("indexed_skill"):
                name, digest = item["skill_id"], item["tree_digest"]
                result.setdefault(path, []).append({"name": name, "digest": digest, "uri_prefix": skill_material.uri(name, digest)})
    return result


def verify_leaf_skill_bindings(checked: dict, run: dict) -> None:
    if project_skill_index(checked) != run.get("admission", {}).get("project_skill_index", {}):
        raise ValueError("Autopilot project_skill_index differs from the frozen manifest")
    bindings = leaf_skill_bindings(checked)
    selection = {path: [item.get("selector", item["skill_id"]) for item in items] for path, items in bindings.items()}
    if bindings != run.get("admission", {}).get("leaf_skills", {}) or selection != run.get("config", {}).get("leaf_skills", {}):
        raise ValueError("Autopilot leaf_skills differ from the frozen manifest")


def _manifest_binding(composition: dict, run: dict, key: str) -> dict | None:
    if key in composition:
        return composition[key]
    if key == "trial_roles":
        return None
    leaves = graph_contracts.flatten_composition_leaves(composition)
    rule = run["config"].get("loop", {})
    if "benchmark" in rule:
        return graph_contracts.benchmark_paths(graph_contracts.resolve_benchmark_roles(leaves, rule))._asdict()
    return None


def validate_loop_controls(run: dict, leaves: list[dict]) -> None:
    rule = run["config"].get("loop", {})
    if "feedback_node" in rule:
        path = rule["feedback_node"]
        if not any(leaf["path"] == path and "capability" not in leaf for leaf in leaves):
            raise ValueError("Loop feedback_node must select an admitted Agent leaf")
        if _rounds.trial_slots({**run, "leaves": leaves}):
            raise ValueError("Loop feedback_node cannot certify a generic metric on a trial workflow")
        if findings.engineering_leaf({**run, "leaves": leaves}, path):
            raise ValueError("Loop feedback_node cannot use an engineering-review response for metric feedback")
    if findings.triaged(run["workflow"]):
        if "revise_from" in rule and rule["revise_from"] != tiering.TRIAGE_LEAF:
            raise ValueError("Loop revise_from cannot select a specialist skipped by triage")
        if routes := rule.get("revise_routes"):
            paths = {routes["source"], routes["default"], *routes["routes"].values()}
            if paths != {tiering.TRIAGE_LEAF}:
                raise ValueError("Loop revise_routes cannot reference specialists skipped by triage")
    scope = _projections.resolve_checklist_scope(run, leaves)
    if scope is not None:
        if "benchmark" in rule:
            raise ValueError("inputs.acceptance_checklist is incompatible with benchmark loop reviews")
        if "feedback_node" in rule:
            fb_leaf = next((leaf for leaf in leaves if leaf["path"] == rule["feedback_node"]), None)
            if fb_leaf is not None and fb_leaf.get("role") == "reviewer":
                raise ValueError("inputs.acceptance_checklist is incompatible with loop.feedback_node reviewer responses")
        by_path = {leaf["path"]: leaf for leaf in leaves}
        for path in scope.applicable_reviewers:
            if evidence_report.is_evidence_report_leaf(by_path[path]):
                raise ValueError(
                    f"inputs.acceptance_checklist is incompatible with evidence-report-v1 reviewer leaf {path}"
                )
        if not scope.blocking_reviewers:
            raise ValueError("inputs.acceptance_checklist requires at least one non-blind required reviewer leaf")


def verify_manifest_roles(composition: dict, run: dict, resolved: list[dict]) -> None:
    """Require identical bindings on dispatch, acceptance and handoff, including absent legacy fields."""
    validate_loop_controls(run, resolved)
    admission = run.get("admission") or {}
    for key in ("trial_roles", "benchmark_roles"):
        if key not in composition and key not in admission:
            continue
        expected = _manifest_binding(composition, run, key)
        if not isinstance(expected, dict) or admission.get(key) != expected:
            raise ValueError(f"Autopilot {key} differs from the frozen manifest")
    for key in ("revise_routes", "stop_on"):
        configured = run.get("config", {}).get("loop", {}).get(key) if key == "revise_routes" else None
        if admission.get(key) != composition.get(key, configured):
            raise ValueError(f"Autopilot {key} differs from the frozen manifest")
    if graph_contracts.response_binding(composition) != graph_contracts.response_binding(run.get("workflow") or {}):
        raise ValueError("Review contract differs from frozen manifest")
    for field in ("stage", "min_start_seconds", "response_contract", "required_host_check"):
        expected = {leaf["path"]: leaf[field] for leaf in resolved if field in leaf}
        if expected != {leaf["path"]: leaf[field] for leaf in run["leaves"] if field in leaf}:
            raise ValueError(f"Autopilot leaf {field} differs from the frozen manifest")


def validate_manifest_leaf_permissions(
    leaf: dict[str, Any], instance: dict[str, Any], run_id: str,
) -> tuple[dict[str, Any], bool]:
    """Validate leaf permissions and readonly_safe against the frozen manifest agent instance."""
    if "readonly_safe" in leaf and type(leaf["readonly_safe"]) is not bool:
        raise ValueError(f"Autopilot run {run_id} leaf {leaf['path']} readonly_safe must be a boolean")
    perms = instance.get("permissions") or {}
    if ("permissions" in leaf or "permissions" in instance) and leaf.get("permissions") != perms:
        raise ValueError(f"Autopilot run {run_id} leaf {leaf['path']} permissions differ from frozen manifest")
    frozen_readonly = not (perms.get("write") or perms.get("shell") or perms.get("network"))
    if not frozen_readonly and leaf.get("readonly_safe"):
        raise ValueError(f"Autopilot run {run_id} leaf {leaf['path']} readonly_safe differs from frozen manifest")
    effective_readonly = frozen_readonly and bool(leaf.get("readonly_safe", frozen_readonly))
    return perms, effective_readonly


def _bind_manifest_leaf(leaf: dict[str, Any], agents: dict[str, dict[str, Any]], run_id: str) -> dict[str, Any]:
    instance = agents.get(leaf["path"])
    if (
        instance is None
        or instance.get("role", "tool") != leaf["role"]
        or instance.get("response_contract") != leaf.get("response_contract")
        or instance.get("required_host_check") != leaf.get("required_host_check")
        or instance.get("stage") != leaf.get("stage")
        or instance.get("min_start_seconds") != leaf.get("min_start_seconds")
        or instance.get("capability") != leaf.get("capability")
        or instance.get("ref") != leaf.get("ref")
        or ("short_path" in leaf and leaf["short_path"] != leaf["path"].removeprefix("root/"))
    ):
        raise ValueError(f"Autopilot run {run_id} leaf {leaf['path']} differs from frozen manifest instance")
    if instance["kind"] == "agent":
        perms, effective_readonly = validate_manifest_leaf_permissions(leaf, instance, run_id)
        leaf = {**leaf, "readonly_safe": effective_readonly, "permissions": perms}
    if instance.get("role") == "reviewer":
        requirement = frozen_review_requirement(leaf, instance, run_id)
        leaf = {**leaf, "review_requirement": requirement}
    return leaf


def _leaf_readonly_from_permissions(leaf: dict[str, Any]) -> bool:
    perms = leaf.get("permissions")
    if isinstance(perms, dict):
        return not (perms.get("write") or perms.get("shell") or perms.get("network"))
    return bool(leaf.get("readonly_safe", False))


def _is_admitted_membership_leaf(
    config: dict[str, Any],
    leaf: dict[str, Any],
    mode_paths: set[str],
    node_states: dict[str, Any],
) -> bool:
    if "capability" in leaf:
        return False
    path = leaf["path"]
    state = node_states.get(path)
    return (
        _leaf_readonly_from_permissions(leaf) or graph_contracts.is_search_reader(leaf)
        or ws_identity.workspace_authorized(config, leaf)
        or path in mode_paths
        or (isinstance(state, dict) and state.get("status") == "completed")
    )


def verify_admitted_agent_membership(
    run_dir: Path, run: dict[str, Any], leaves: list[dict[str, Any]], *, complete: bool = True,
) -> None:
    """Verify active agent leaves against the immutable admitted leaf bindings."""
    pins = _provenance.read_admitted_leaf_bindings(run_dir, run, verify_context=complete)
    raw_cfg = run.get("config")
    config: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
    overrides = (config.get("routing") or {}).get("node_overrides")
    mode_paths = (
        {path for path, fields in overrides.items() if isinstance(fields, dict) and "mode" in fields}
        if isinstance(overrides, dict)
        else set()
    )
    raw_states = run.get("node_states")
    node_states: dict[str, Any] = raw_states if isinstance(raw_states, dict) else {}
    agent_paths = {
        leaf["path"]
        for leaf in leaves
        if _is_admitted_membership_leaf(config, leaf, mode_paths, node_states)
    }
    expected = set(pins)
    if (complete and agent_paths != expected) or (not complete and not agent_paths <= expected):
        raise ValueError(
            f"Autopilot run {run['run_id']} leaves do not match the frozen manifest selection (admitted leaf bindings)"
        )


def verify_leaf_dependencies(leaves: list[dict], dependencies: Mapping[str, list[str] | None]) -> None:
    for leaf in leaves:
        expected = dependencies[leaf["path"]]
        if "leaf_depends_on" in leaf or expected is None or leaf.get("depends_on") != expected:
            raise ValueError(f"Autopilot leaf {leaf['path']} dependencies differ from its frozen graph")


def bind_frozen_review_requirements(
    run_dir: Path, run: dict[str, Any], *, complete: bool = False, checked: dict | None = None,
) -> list[dict[str, Any]]:
    """Bind review requirements for this operation while preserving the original admitted leaves."""
    if checked is None:
        checked = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)
    if checked["digest"] != run["manifest_digest"] or checked["manifest"]["preview_sha256"] != run["preview_sha256"]:
        raise ValueError(f"Autopilot run {run['run_id']} frozen manifest digest mismatch on disk")
    verify_leaf_skill_bindings(checked, run)
    instances = [instance for instance in checked["composition"]["instances"] if instance["kind"] in {"agent", "tool"}]
    leaves = run["leaves"]
    require_unique_leaf_paths(instances, "Frozen Autopilot manifest")
    require_unique_leaf_paths(leaves, "Stored Autopilot run")
    agents = {instance["path"]: instance for instance in _provenance.active_manifest_leaves(run, instances)}
    bound_leaves = [_bind_manifest_leaf(leaf, agents, run["run_id"]) for leaf in leaves]
    manifest_reviewers = {path for path, instance in agents.items() if instance.get("role") == "reviewer"}
    bound_reviewers = {leaf["path"] for leaf in bound_leaves if leaf["role"] == "reviewer"}
    if bound_reviewers != manifest_reviewers:
        raise ValueError(f"Autopilot run {run['run_id']} reviewer leaves differ from frozen manifest reviewers")
    if complete:
        if agents.keys() != {leaf["path"] for leaf in leaves}:
            raise ValueError(f"Autopilot run {run['run_id']} completed leaves do not match the frozen manifest selection")
        verify_admitted_agent_membership(run_dir, run, bound_leaves, complete=True)
    verify_leaf_dependencies(leaves, kernel.RoundPlan(checked["composition"]["instances"]).leaf_dependencies())
    verify_manifest_roles(checked["composition"], run, bound_leaves)
    _projections.validate_manifest_projections(
        {**run, "leaves": bound_leaves}, checked["composition"], checked["manifest"].get("root"),
    )
    return bound_leaves


def initial_node_states(leaves: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        leaf["path"]: {
            "status": "pending",
            "attempts": 0,
            "last_run_id": None,
            "last_input_digest": None,
            "summary": None,
            "response_excerpt": None,
            "verdict": None,
            "output_sha256": None,
            "timeout_reason": None,
            "elapsed_seconds": None,
            "completed_round": 0,
            "before_approved_round": 0,
            "after_approved_round": 0,
        }
        for leaf in leaves
    }


def reset_node_outcome(nstate: dict[str, Any], *, retry_round: int | None = None) -> None:
    nstate["status"] = "pending"
    nstate["last_run_id"] = None
    nstate["last_input_digest"] = None
    nstate["summary"] = None
    nstate["response_excerpt"] = None
    nstate["verdict"] = None
    nstate["output_sha256"] = None
    nstate["timeout_reason"] = None
    nstate["elapsed_seconds"] = None
    nstate["completed_round"] = 0
    nstate.pop("prompt_bytes", None)
    nstate.pop("last_task_sha256", None)
    nstate.pop("grant_sha256", None)
    nstate.pop("flow_map_block", None)
    nstate.pop("workspace_receipt", None)
    nstate.pop("challenge_requested", None)
    nstate.pop("workspace_artifact", None)
    nstate.pop("last_input_dir", None)
    nstate.pop("last_round_start_head", None)
    # A quota, budget or transport interruption hasn't produced a replacement response.
    prior = nstate.get("retry_context") or {}
    contract = prior.get("failure_kind") == "review_contract_gap" or prior.get("source") == _provenance.RESPONSE_RETRY_EVENT
    if retry_round is None or prior.get("round") != retry_round or not contract:
        nstate.pop("retry_context", None)
    nstate.pop("retry_origin", None)
    nstate.pop("dispatch_budget", None)
    nstate.pop("campaign_time", None)
    nstate.pop("failure_kind", None)
    nstate.pop("failure_diagnostic", None)
    nstate.pop("external_wait", None)
    nstate.pop("elapsed_charged", None)


def record_skill_attachments(admission: dict[str, Any], mandatory: list[str], optional: list[str]) -> None:
    mandatory_set = set(admission.get("mandatory_skill_attachments", ())) | set(mandatory)
    admission["mandatory_skill_attachments"] = sorted(mandatory_set)
    if optional_paths := sorted((set(admission.get("optional_skill_references", ())) | set(optional)) - mandatory_set):
        admission["optional_skill_references"] = optional_paths
    else:
        admission.pop("optional_skill_references", None)


def skill_attachment_requirements(
    store_root: Path, previewed: dict[str, Any], routes: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    by_path = {str(i["path"]): i for i in previewed.get("instances") or () if isinstance(i, dict) and i.get("kind") == "agent"}
    bundle_cache: dict[tuple[str, str], dict[str, Any]] = {}
    diagnostics, mandatory, optional = [], [], []
    for route in routes:
        leaf_path = route["path"]
        if (compiled_leaf := by_path.get(leaf_path)) is None:
            continue
        attachments = mcp_scope.uninlined_skill_attachments(store_root, compiled_leaf, bundle_cache=bundle_cache)
        if attachments and route["mode"] == "text-only":
            diagnostics.append(mcp_scope.text_only_skill_attachment_diagnostic(leaf_path, attachments, tool=route["tool"]))
        elif attachments:
            mandatory.append(leaf_path)
        elif route["mode"] != "text-only" and mcp_scope.uninlined_skill_attachments(
            store_root, compiled_leaf, bundle_cache=bundle_cache, include_optional=True,
        ):
            optional.append(leaf_path)
    return diagnostics, mandatory, optional


def build_retry_state(
    run: dict[str, Any],
    leaf: dict[str, Any],
    node: dict[str, Any],
    binding: tuple[str | None, Any, Any, Any, bool],
    *,
    curr_head: Any = ws_identity._UNSET,
) -> dict[str, Any]:
    """Build unified retry_context (and workspace retry_origin when applicable) before resetting node state."""
    prev_run_id, prev_digest, prev_input_dir, prev_start_head, has_start_head = binding
    raw_reason = node.get("timeout_reason") or node.get("failure_kind") or node.get("summary") or node.get("status") or "failed"
    reason = " ".join(str(raw_reason).splitlines()).strip()[:200]
    retry_context: dict[str, Any] = {
        "round": run["round"],
        "previous_run_id": str(prev_run_id or "unknown"),
        "reason": reason,
    }
    if isinstance(node.get("failure_kind"), str) and node["failure_kind"]:
        retry_context["failure_kind"] = node["failure_kind"]
    if isinstance(node.get("failure_diagnostic"), dict) and node["failure_diagnostic"]:
        retry_context["failure_diagnostic"] = node["failure_diagnostic"]
    if not ws_identity.workspace_authorized(run["config"], leaf):
        return {"retry_context": retry_context}
    baseline_head = (run.get("initial_context") or {}).get("workspace_baseline_head")
    ref_head = prev_start_head if has_start_head else baseline_head
    if curr_head is ws_identity._UNSET:
        curr_head = ws_identity.git_head(Path(run["config"]["workspace_dir"]))
    retry_origin: dict[str, Any] = {
        "round": run["round"],
        "last_run_id": prev_run_id,
        "last_input_digest": prev_digest,
        "last_input_dir": prev_input_dir,
    }
    if has_start_head:
        retry_origin["last_round_start_head"] = prev_start_head
    retry_context.update({
        "previous_start_head": ref_head,
        "current_head": curr_head,
        "head_changed": curr_head != ref_head,
    })
    return {"retry_origin": retry_origin, "retry_context": retry_context}


def admit_workspace_dir(state: State, config: dict[str, Any], *, check_git_root: bool = True) -> Path | None:
    if not config.get("workspace_dir"):
        return None
    resolved = ws_identity.validate_workspace_dir(
        config["workspace_dir"], state_root=state.root, check_git_root=check_git_root,
    )
    config["workspace_dir"] = str(resolved)
    return resolved


def check_acceptance_sandbox(
    resolved: Path,
    *,
    profile: str,
) -> tuple[bool, int, str | None, dict[str, Any] | None]:
    """Single-owner Landlock/seccomp acceptance sandbox check shared by admission and --preview."""
    probe = landlock.probe_landlock()
    observed_abi = (probe.abi_version or 0) if probe.supported else 0
    floor = ws_sandbox.selected_abi(profile)
    sandbox_ok, sandbox_err = ws_sandbox.probe_acceptance_host_sandbox(resolved, profile=profile, min_abi=floor)
    if sandbox_ok:
        return True, floor, None, None
    reason = sandbox_err or "sandbox_unavailable"
    name = "Strict acceptance" if profile == "strict_acceptance" else profile
    requirement = f"{name} requires Linux with Landlock ABI >= {floor} and acceptance seccomp."
    error_message = f"Host cannot enforce acceptance_command sandbox ({reason}). {requirement}"
    remediation = (
        "Use a read_only_detached or pinned_offline_verifier command on Landlock ABI 1-3 hosts, "
        "run on a Linux host with Landlock ABI >= 4 (kernel >= 6.7), or omit --acceptance-arg."
        if profile == "strict_acceptance"
        else f"Run on a Linux host supporting Landlock ABI >= {floor} and acceptance seccomp, or omit --acceptance-arg."
    )
    diagnostic: dict[str, Any] = {
        "code": "acceptance_sandbox_incompatible",
        "severity": "error",
        "profile": profile,
        "observed_abi": observed_abi,
        "required_abi": floor,
        "reason": reason,
        "message": f"{error_message} Detected Landlock ABI v{observed_abi}, required ABI >= {floor}.",
        "remediation": remediation,
    }
    return False, floor, error_message, diagnostic


def prepare_acceptance_command_plan(
    state_root: Path,
    config: dict[str, Any],
    *,
    has_trial_roles: bool,
    workspace_authorized: bool = True,
    has_measurement_contract: bool = False,
) -> tuple[Path, dict[str, Any], str]:
    """Shared read-only workspace, command pin, and acceptance_profile selector (zero DB/blob writes)."""
    has_cfg_mc = "measurement_contract" in config
    has_mc = has_cfg_mc or has_measurement_contract
    if has_cfg_mc and not (has_trial_roles and workspace_authorized):
        raise ValueError("measurement_contract requires a trial writer and pinned acceptance_command")
    if not config.get("workspace_dir"):
        raise ValueError("acceptance_command requires workspace_dir")
    resolved = ws_identity.validate_workspace_dir(
        config["workspace_dir"], state_root=state_root, check_git_root=False,
    )
    command = profiles._normalize_acceptance_command(config["acceptance_command"])
    if command["read_only_detached"]:
        if has_trial_roles or has_mc:
            raise ValueError("read_only_detached cannot be combined with trial_roles or a measurement contract")
        packager = ws_sandbox.host_script_digest(command["argv"], resolved, packager=True)
        if not packager:
            raise ValueError("read_only_detached requires the host interpreter, -I -B and an absolute external script")
        command["packager_sha256"] = packager
    elif has_trial_roles and (verifier := ws_sandbox.host_script_digest(command["argv"], resolved)):
        command["verifier_sha256"] = verifier
    if has_mc and not command.get("verifier_sha256"):
        raise ValueError("measurement_contract requires a pinned host verifier")
    profile = ws_sandbox.acceptance_profile(command, measurement_inputs=has_mc)
    return resolved, command, profile


def has_detached_packaging_command(acceptance_command: Mapping[str, Any] | None) -> bool:
    """Return True when acceptance_command provides a detached-worktree packaging check."""
    if not isinstance(acceptance_command, Mapping):
        return False
    return bool(
        acceptance_command.get("read_only_detached")
        or (
            acceptance_command.get("isolation") == "detached-worktree"
            and "verifier_sha256" not in acceptance_command
        )
    )


def counterfactual_admission_diagnostics(
    *,
    requires_counterfactual: bool,
    acceptance_command: Mapping[str, Any] | None,
    has_counterfactual_provider: bool,
) -> list[dict[str, Any]]:
    """Emit an error diagnostic when a counterfactual-gated workflow lacks both provider and detached packaging."""
    if not requires_counterfactual:
        return []
    if has_counterfactual_provider or has_detached_packaging_command(acceptance_command):
        return []
    return [{
        "code": "missing_counterfactual_provider",
        "severity": "error",
        "message": (
            f"Workflow requires host check '{COUNTERFACTUAL_CHECK}', but neither a counterfactual_provider "
            "nor a read_only_detached acceptance_command was supplied."
        ),
        "remediation": (
            "Supply --counterfactual-provider <SPEC_JSON> or a read_only_detached acceptance_command "
            "(--acceptance-arg ... --acceptance-read-only-detached or acceptance_command.read_only_detached: true)."
        ),
    }]


def require_counterfactual_readiness(
    *,
    requires_counterfactual: bool,
    acceptance_command: Mapping[str, Any] | None,
    has_counterfactual_provider: bool,
) -> None:
    """Fail fast before running a counterfactual-gated writer when neither provider nor detached packaging is supplied."""
    diagnostics = counterfactual_admission_diagnostics(
        requires_counterfactual=requires_counterfactual,
        acceptance_command=acceptance_command,
        has_counterfactual_provider=has_counterfactual_provider,
    )
    if diagnostics:
        diag = diagnostics[0]
        raise ValueError(f"{diag['message']} {diag['remediation']}")


def missing_measurement_provider_diagnostic(
    *,
    has_trial_roles: bool,
    acceptance_command: dict[str, Any] | None,
    measurement_contract: dict[str, Any] | None,
    has_measurement_provider: bool,
) -> list[dict[str, str]]:
    """Warn upfront when a trial workflow lacks a host measurement provider or pinned local verifier."""
    if not has_trial_roles or has_measurement_provider:
        return []
    contract_provider = (measurement_contract or {}).get("provider")
    has_local_verifier = bool((acceptance_command or {}).get("verifier_sha256"))
    if has_local_verifier and contract_provider in (None, "pinned_local_verifier"):
        return []
    return [{
        "code": "missing_measurement_provider",
        "severity": "warning",
        "message": (
            "Trial workflow admitted without a host measurement provider; "
            "candidate_disposition='advance_incumbent' requires a host --measurement-provider "
            "measurement_ref (or a pinned local host verifier)."
        ),
    }]


def preview_acceptance_diagnostics(
    state_root: Path,
    config: dict[str, Any],
    *,
    has_trial_roles: bool,
    workspace_authorized: bool = True,
    has_measurement_provider: bool = False,
) -> list[dict[str, Any]]:
    """Return actionable acceptance sandbox and measurement diagnostics during run start --preview."""
    if config.get("acceptance_command") is None:
        if "measurement_contract" in config:
            raise ValueError("measurement_contract requires a trial writer and pinned acceptance_command")
        return missing_measurement_provider_diagnostic(
            has_trial_roles=has_trial_roles,
            acceptance_command=None,
            measurement_contract=None,
            has_measurement_provider=has_measurement_provider,
        )
    resolved, command, profile = prepare_acceptance_command_plan(
        state_root,
        config,
        has_trial_roles=has_trial_roles,
        workspace_authorized=workspace_authorized,
    )
    sandbox_ok, _, _, diagnostic = check_acceptance_sandbox(resolved, profile=profile)
    diagnostics = [] if sandbox_ok or diagnostic is None else [diagnostic]
    diagnostics.extend(
        missing_measurement_provider_diagnostic(
            has_trial_roles=has_trial_roles,
            acceptance_command=command,
            measurement_contract=config.get("measurement_contract"),
            has_measurement_provider=has_measurement_provider,
        )
    )
    return diagnostics


def attach_workspace_admission(
    state: State,
    config: dict[str, Any],
    initial_context: dict[str, Any],
    admission: dict[str, Any],
    *,
    workspace_authorized: bool = True,
) -> None:
    has_acc = config.get("acceptance_command") is not None
    has_trial_roles = bool(admission.get("trial_roles"))
    if "measurement_contract" in config and not (has_acc and has_trial_roles and workspace_authorized):
        raise ValueError("measurement_contract requires a trial writer and pinned acceptance_command")
    if has_acc:
        resolved, command, profile = prepare_acceptance_command_plan(
            state.root,
            config,
            has_trial_roles=has_trial_roles,
            workspace_authorized=workspace_authorized,
            has_measurement_contract="measurement_contract" in admission,
        )
        config["workspace_dir"] = str(resolved)
        if "measurement_contract" in config:
            grant = config["measurement_contract"]
            admission["measurement_contract"] = trial_custody.frozen_contract(grant, command["verifier_sha256"])
            for content in (*grant["configurations"].values(), admission["measurement_contract"]):
                blobs.put_blob(state, canonical_json_bytes(content), "application/json")
        sandbox_ok, floor, error_message, _ = check_acceptance_sandbox(resolved, profile=profile)
        command.update(acceptance_profile=profile, min_abi=floor)
        if not sandbox_ok:
            raise ValueError(error_message or "Host cannot enforce acceptance_command sandbox")
        ws_identity.verify_workspace_identity(resolved, check_git_root=True)
        admission["acceptance_command"] = command
        admission["acceptance_command_sha256"] = canonical_sha256(command)
    else:
        resolved = admit_workspace_dir(state, config, check_git_root=True)
    if resolved is not None:
        if workspace_authorized:
            ws_rollback.verify_workspace_clean_for_admission(resolved)
        initial_context["workspace_baseline_head"] = ws_identity.git_head(resolved)
        initial_context["workspace_identity"] = ws_identity.workspace_identity(resolved)
        admission["workspace_dir"] = str(resolved)
