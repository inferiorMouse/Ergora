"""Verify original attempts, ordered dependencies and handoff review coverage."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.autopilot.attempts import _completion, _receipts
from ergora.autopilot.exports import _handoff_acceptance
from ergora.autopilot.inputs import _admission, _grants, _patches
from ergora.autopilot.policy import benchmark
from ergora.autopilot.prompts import _task_context, _tasks
from ergora.autopilot.settlement import _progression
from ergora.autopilot.state import _owner_receipts, _projections, _rounds, _store
from ergora.autopilot.workspace.receipts import report as ws_report
from ergora.storage.assets import canonical_json_bytes, canonical_sha256, parse_json
from ergora.storage.state import State


@dataclass(frozen=True)
class _LeafVerificationContext:
    state: State
    run: dict[str, Any]
    evidence_trust: dict[str, Any] | None
    owner_backed: bool = False


@dataclass(frozen=True)
class _VerifiedLeaf:
    receipt: dict[str, Any]
    task: bytes
    dispatch_round: int
    envelope: dict[str, Any] | None
    request: dict


def _upstream_reference(receipt: dict[str, Any]) -> dict[str, str]:
    return {
        "instance": receipt["node"],
        "run_id": receipt["agent_run_id"],
        "input_digest": receipt["input_digest"],
        "result_sha256": receipt["result_sha256"],
    }


def _extract_frozen_structured_parameters(task_text: str) -> list[dict[str, Any]]:
    """Extract canonical single-line JSON Structured Parameters dicts from a verified frozen task.txt."""
    lines = task_text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    blocks: list[dict[str, Any]] = []
    for idx, line in enumerate(lines):
        if line != "Structured Parameters:" or idx == 0 or lines[idx - 1] != "" or idx + 1 >= len(lines):
            continue
        if idx + 2 < len(lines) and lines[idx + 2] != "":
            continue
        payload = lines[idx + 1]
        if not (payload.startswith("{") and payload.endswith("}")):
            continue
        try:
            parsed = parse_json(payload, "Frozen leaf Structured Parameters", finite=True, bounded=True)
        except (ValueError, json.JSONDecodeError, RecursionError):
            continue
        if isinstance(parsed, dict):
            blocks.append(parsed)
    return blocks


def _verify_frozen_leaf_task(
    task_text: str,
    leaf_path: str,
    verify_ctx: _LeafVerificationContext,
) -> None:
    run_id = str(verify_ctx.run["run_id"])
    has_measured_stage = any(
        block.get("review_stage") == _admission.REVIEW_STAGE_MEASURED_ADOPTION
        for block in _extract_frozen_structured_parameters(task_text)
    )
    if has_measured_stage and (
        not isinstance(verify_ctx.evidence_trust, dict)
        or verify_ctx.evidence_trust.get("review_stage") != _admission.REVIEW_STAGE_MEASURED_ADOPTION
        or verify_ctx.evidence_trust.get("measured_adoption_eligible") is not True
    ):
        raise ValueError(
            f"Autopilot run {run_id} frozen leaf {leaf_path} input declares "
            f"review_stage={_admission.REVIEW_STAGE_MEASURED_ADOPTION!r} without verified eligible evidence trust"
        )


def _verify_single_leaf_receipt(
    verify_ctx: _LeafVerificationContext,
    leaf: dict[str, Any],
    report_row: dict[str, Any],
) -> _VerifiedLeaf:
    run = verify_ctx.run
    original = _receipts.verify_leaf(verify_ctx.state, run, leaf)
    receipt = original.receipt
    _completion.verify_report_leaf(report_row, receipt)
    node = run["node_states"][leaf["path"]]
    if verify_ctx.owner_backed and node.get("used_custom_runner") is True:
        raise ValueError(f"Leaf {leaf['path']} is missing original Agent evidence from its custom runner")
    if not verify_ctx.owner_backed and "capability" not in leaf:
        _verify_frozen_leaf_task(original.task.decode("utf-8-sig"), leaf["path"], verify_ctx)
    request = original.supplied_input["request"]
    if "capability" not in leaf:
        # verify_leaf already authenticated the request, original task bytes and native input digest.
        if request["task_sha256"] != node.get("last_task_sha256"):
            raise ValueError(f"Leaf {leaf['path']} task differs from the original dispatch")
        projection = _projections.effective_run_projection(run, leaf)
        if projection.mode != _projections.PROJECTION_REVIEWER_FACTUAL:
            _tasks.verify_opening_rendering(
                original.task, run, leaf, _tasks.OpeningAttempt(original.dispatch_round, receipt["agent_run_id"], context_bound=True), request,
            )
    return _VerifiedLeaf(receipt, original.task, original.dispatch_round, original.supplied_input.get("leaf_envelope"), request)


def _verify_leaf_manifest_permissions(
    leaf: dict[str, Any], inst: dict[str, Any], run_id: str,
) -> None:
    if inst.get("kind") == "tool" or "capability" in inst:
        return
    _admission.validate_manifest_leaf_permissions(leaf, inst, run_id)


def _verify_manifest_leaf_binding(
    leaves: list[dict[str, Any]],
    manifest_agents: dict[str, dict[str, Any]],
    run_id: str,
) -> None:
    expected_nodes: list[str] = []
    for leaf in leaves:
        if not isinstance(leaf, dict) or not isinstance(leaf.get("path"), str):
            raise ValueError(f"Autopilot run {run_id} has malformed leaf descriptor")
        leaf_path = leaf["path"]
        expected_nodes.append(leaf_path)
        inst = manifest_agents.get(leaf_path)
        if inst is None:
            raise ValueError(f"Autopilot run {run_id} leaf {leaf_path} is absent from frozen manifest")
        if (
            leaf.get("role") != inst.get("role")
            or leaf.get("ref") != inst.get("ref") or leaf.get("capability") != inst.get("capability")
            or leaf.get("short_path") != leaf_path.removeprefix("root/")
        ):
            raise ValueError(f"Autopilot run {run_id} leaf {leaf_path} differs from frozen manifest instance")
        _verify_leaf_manifest_permissions(leaf, inst, run_id)
        if inst.get("role") == "reviewer":
            _admission.frozen_review_requirement(leaf, inst, run_id)
    node_set = set(expected_nodes)
    if len(expected_nodes) != len(node_set):
        raise ValueError(f"Autopilot run {run_id} contains duplicate leaf paths")
    if expected_nodes != list(manifest_agents):
        raise ValueError(f"Autopilot run {run_id} leaves do not match frozen manifest agent instance order")


def _verify_all_leaf_receipts(
    verify_ctx: _LeafVerificationContext,
    manifest_agents: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    run = verify_ctx.run
    report = run["acceptance_report"]
    leaves = run.get("leaves")
    report_rows = report.get("leaf_results")
    if not isinstance(leaves, list) or not leaves or not isinstance(report_rows, list):
        raise ValueError(f"Autopilot run {run['run_id']} has missing leaf receipts")
    _verify_manifest_leaf_binding(leaves, manifest_agents, str(run["run_id"]))
    _admission.verify_leaf_dependencies(leaves, {
        path: inst.get("leaf_depends_on", inst.get("depends_on")) for path, inst in manifest_agents.items()
    })
    leaves = _completion.report_leaves(run, leaves, report=report)
    expected_nodes = [leaf["path"] for leaf in leaves]
    row_by_node: dict[str, dict[str, Any]] = {}
    for row in report_rows:
        if not isinstance(row, dict) or not isinstance(row.get("node"), str) or row["node"] in row_by_node:
            raise ValueError(f"Autopilot run {run['run_id']} has malformed or duplicate leaf_results entries")
        row_by_node[row["node"]] = row
    if set(row_by_node) != set(expected_nodes):
        raise ValueError(f"Autopilot run {run['run_id']} acceptance_report leaf set does not match workflow leaves")

    return leaves, _verified_leaf_results(verify_ctx, leaves, manifest_agents, row_by_node)


def _verified_leaf_results(
    verify_ctx: _LeafVerificationContext, leaves: list[dict[str, Any]],
    manifest_agents: dict[str, dict[str, Any]], report_rows: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    originals = {
        leaf["path"]: _verify_single_leaf_receipt(verify_ctx, leaf, report_rows[leaf["path"]])
        for leaf in leaves
    }
    for leaf in leaves:
        _verify_dependencies(verify_ctx, leaf, manifest_agents[leaf["path"]], originals)
    return [item.receipt for item in originals.values()]


def _verify_dependencies(
    verify_ctx: _LeafVerificationContext, leaf: dict, manifest_leaf: dict, originals: dict[str, _VerifiedLeaf],
) -> None:
    original = originals[leaf["path"]]
    paths = benchmark.upstream_paths(verify_ctx.run, leaf)
    producers = [originals[path] for path in paths]
    if any(producer.dispatch_round > original.dispatch_round for producer in producers):
        raise ValueError(f"Leaf {leaf['path']} cites a producer dispatched in a future round")
    refs = [_upstream_reference(producer.receipt) for producer in producers]
    if verify_ctx.owner_backed:
        envelope = original.envelope
        if envelope is None or envelope["upstream"] != refs:
            raise ValueError(f"Leaf {leaf['path']} frozen upstream receipts differ from its exact original producers")
        if "capability" not in leaf:
            _verify_owner_parameters(verify_ctx, leaf, envelope["inputs_extra"])
    if "capability" not in leaf:
        resolved = {**manifest_leaf, "depends_on": paths}
        if _projections.effective_run_projection(verify_ctx.run, resolved).mode == _projections.PROJECTION_REVIEWER_FACTUAL:
            _verify_factual_evidence(verify_ctx, resolved, original, producers, refs)


def _verify_factual_evidence(
    verify_ctx: _LeafVerificationContext, leaf: dict, original: _VerifiedLeaf, producers: list[_VerifiedLeaf], refs: list[dict],
) -> None:
    run = verify_ctx.run
    # Native digests alone cannot prove that a factual reviewer saw no producer prose.
    # Check only the ordered identity lines, verified workspace summaries and permitted tail.
    captures = _task_context.verify_settled_workspace_captures_for_leaf(
        _store.run_dir(verify_ctx.state, str(run["run_id"])), run, leaf,
        dispatch_round=original.dispatch_round,
    )
    projection = _projections.effective_run_projection(run, leaf)
    allowed = ["", _tasks.UPSTREAM_HEADING] if producers else []
    for producer, ref in zip(producers, refs, strict=True):
        path = ref["instance"]
        allowed.extend(_projections.render_factual_upstream_entry(ref, path, ref["run_id"]))
        if path in captures:
            receipt = captures[path]
            if receipt["agent_run_id"] != ref["run_id"] or receipt["round"] != producer.dispatch_round:
                raise ValueError(f"Workspace capture for {path} differs from the original producer")
            _patches.check_workspace_capture_exclusions_for_receipt(run, leaf, receipt, projection)
            allowed.extend(ws_report.workspace_summary(receipt))
    _tasks.verify_leaf_task_prefix(
        original.task, run, leaf, _tasks.OpeningAttempt(original.dispatch_round, original.receipt["agent_run_id"],
                                                       original.request["shared_task_bytes"]), allowed,
    )


def _verify_owner_parameters(verify_ctx: _LeafVerificationContext, leaf: dict, extra: dict[str, Any]) -> None:
    run = verify_ctx.run
    leaf_path = leaf["path"]
    initial = run["initial_context"]["extra"]
    configured = run["config"]["inputs"]["extra"]
    if (canonical_json_bytes(initial) != canonical_json_bytes(configured)
            or canonical_json_bytes(_projections.leaf_inputs_extra(run, leaf)) != canonical_json_bytes(extra)):
        raise ValueError(f"Leaf {leaf_path} frozen parameters differ from the Autopilot run")
    trust = verify_ctx.evidence_trust or {}
    if extra.get("review_stage") == _admission.REVIEW_STAGE_MEASURED_ADOPTION and (
        trust.get("review_stage") != _admission.REVIEW_STAGE_MEASURED_ADOPTION or trust.get("measured_adoption_eligible") is not True
    ):
        raise ValueError(f"Leaf {leaf_path} declares measured adoption without verified eligible evidence trust")


def _verify_trial_history(state: State, directory: Path, run: dict, leaves: list[dict], current: list[dict]) -> None:
    """Reopen prior trial attempts without adding superseded results or skips to the final approval."""
    slots = _rounds.trial_slots(run)
    if not slots:
        return
    receipts = {row["agent_run_id"]: row for row in current}
    for view, leaf, path, node, attempt in _rounds.iter_completed_round_leaves(state, run, leaves):
        if node.get("status") != "completed" or path not in (slots.writer, slots.reviewer):
            continue
        if attempt not in receipts:
            receipts[attempt] = _receipts.verify_leaf(state, view, leaf).receipt
        if path == slots.writer:
            verified = _completion.verify_completed_workspace_leaf(directory, view, leaf)
            if verified and (check := verified[0].get("acceptance_check") or {}).get("measurement_ref"):
                shot = _rounds.verified_shot(run, verified[0], check)
                if shot["attempt_id"] == attempt and shot["artifact_sha256"] != verified[1]["sha256"]:
                    raise ValueError("Measurement differs from its original capture")
    _rounds.verified_trial_settlements(run, receipts)


def _verify_live_run_for_handoff(
    state: State,
    run: dict[str, Any],
    run_dir: Path, owner_history: list[dict] | None,
) -> tuple[_handoff_acceptance._VerifiedRunAcceptance, list[dict[str, Any]], str]:
    safe_run_id = run_dir.name
    _grants.external_context(run_dir, run["initial_context"], verify=True)
    if _receipts.requires_review_journal(run):
        _receipts.verify_decision_receipts(run_dir, run)
    approval = _handoff_acceptance.handoff_approval(run, safe_run_id)
    report = approval.report
    trust = _handoff_acceptance._verify_evidence_trust_for_handoff(run, report, safe_run_id)
    owner_head = _owner_receipts.accepted_selection(run, owner_history) if owner_history is not None else None
    context = _LeafVerificationContext(state, run, trust, owner_backed=owner_head is not None)
    manifest_agents, _ = _handoff_acceptance._verify_manifest_on_disk(run_dir, run)
    _progression.verify_benchmark_history(state, run_dir, run)
    leaves, verified_receipts = _verify_all_leaf_receipts(context, manifest_agents)
    _verify_trial_history(state, run_dir, run, leaves, verified_receipts)
    _admission.verify_admitted_agent_membership(run_dir, run, list(manifest_agents.values()), complete=True)
    decision = _completion.verify_completed_final_decision(
        run_dir, run, leaves=leaves, verified_receipts=verified_receipts,
        policy=_completion.ApprovalPolicy(manifest_agents, approval=approval),
    )
    if owner_head is not None and decision.source != "human_final_accept":
        raise ValueError("An owner-backed handoff requires human final acceptance")
    acceptance = _handoff_acceptance._VerifiedRunAcceptance(
        report, decision.source, trust, owner_head, decision.reviews, decision.provenance,
    )
    if (acceptance.acceptance_source == "auto_accept" or acceptance.evidence_trust is not None) and not acceptance.all_reviews_approved:
        raise ValueError(f"Autopilot run {run['run_id']} requires independent reviewer approval for execution handoff")
    # Full observations are required for decision replay. The verified report binds them for export.
    receipts = [{k: v for k, v in row.items() if k != "review_observation"} for row in verified_receipts]
    return acceptance, receipts, canonical_sha256(receipts)
