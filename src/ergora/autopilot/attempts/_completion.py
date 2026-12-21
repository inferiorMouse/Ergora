"""Verify completed work, independent acceptance and final approval against admission."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

from ergora.autopilot.attempts import _receipts
from ergora.autopilot.inputs import _admission, _provenance, _receipt_inputs, _views
from ergora.autopilot.policy import confirmation, profiles, slice_metrics, trial_custody
from ergora.autopilot.state import _counterfactual, _events, _measurement_history, _projections, _records, _rounds
from ergora.autopilot.state._rounds import (
    has_triage_exclusion as has_triage_exclusion,
)
from ergora.autopilot.state._rounds import (
    report_leaves as report_leaves,
)
from ergora.autopilot.state._rounds import (
    triage_ready as triage_ready,
)
from ergora.autopilot.workspace.execution import recovery as ws_recovery
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import acceptance as ws_acceptance
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.definitions import evidence_report, graph_contracts
from ergora.evidence.workspace import evidence_exclusion
from ergora.identity import sha256
from ergora.review import findings, ledger, tiering
from ergora.storage import blobs
from ergora.storage.assets import canonical_json_bytes, canonical_sha256, decode_record, read_regular_bytes
from ergora.storage.state import State


def verify_completed_workspace_leaf(
    run_dir: Path, run: dict[str, Any], leaf: dict[str, Any], *, require_if_authorized: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Verify sealed workspace capture and receipt on disk match run state."""
    node = run["node_states"][leaf["path"]]
    receipt = node.get("workspace_receipt")
    artifact = node.get("workspace_artifact")
    authorized = ws_identity.workspace_authorized(run["config"], leaf)
    if not authorized and receipt is None and artifact is None:
        return None
    if not require_if_authorized and receipt is None and artifact is None:
        return None
    if not isinstance(receipt, dict) or not isinstance(artifact, dict) or not isinstance(artifact.get("sha256"), str):
        raise ValueError(f"Cannot verify completed workspace leaf {leaf['path']}: missing verified workspace capture")
    loaded_receipt, loaded_artifact = ws_seal.load_verified_round_capture(
        run_dir,
        instance=leaf["path"],
        agent_run_id=str(node.get("last_run_id") or ""),
        expected_round=node.get("completed_round"),
        expected_workspace_dir=run["config"].get("workspace_dir"),
        expected_start_head=receipt.get("round_start_head", ws_identity._UNSET),
        expected_artifact_sha256=artifact["sha256"],
    )
    if (
        canonical_json_bytes(loaded_receipt) != canonical_json_bytes(receipt)
        or canonical_json_bytes(loaded_artifact) != canonical_json_bytes(artifact)
    ):
        raise ValueError(f"Cannot verify completed workspace leaf {leaf['path']}: sealed capture differs from run state")
    if loaded_receipt.get("workspace_repo_view") is not None:
        _views.verify_workspace_repo_ref(
            run_dir, loaded_receipt, loaded_receipt.get("round_end_head"), verify=True,
        )
    return loaded_receipt, loaded_artifact


def _opening_acceptance_record_digest(run_dir: Path, run: dict[str, Any]) -> str | None:
    bindings = _records.admission(run_dir)
    if (not isinstance(bindings, dict) or bindings.get("run_id") != run.get("run_id")
            or bindings.get("manifest_digest") != run.get("manifest_digest")):
        raise ValueError("Immutable admission bindings do not match run identity")
    key = "acceptance_command_record_sha256"
    opening = _events.first_event(run_dir) or {}
    details = opening.get("details") if opening.get("event") == "run_started" else {}
    digest = bindings.get(key)
    if (key in bindings or key in (details or {})) and (
        not isinstance(digest, str) or not digest or not isinstance(details, dict) or details.get(key) != digest
    ):
        raise ValueError("Immutable opening witnesses are incomplete or disagree on acceptance_command_record_sha256")
    return digest


def _verify_acceptance_command_record(
    record: Any,
    run: dict[str, Any],
    admission_map: dict[str, Any],
    opening_digest: str,
) -> dict[str, Any] | None:
    cfg = run.get("config", {})
    ws_dir, configured = cfg.get("workspace_dir"), cfg.get("acceptance_command")
    if (
        not isinstance(record, dict)
        or record.get("schema_version") != 1
        or record.get("run_id") != run.get("run_id")
        or record.get("manifest_digest") != run.get("manifest_digest")
        or record.get("workspace_dir") != ws_dir
    ):
        raise ValueError("Frozen acceptance-command admission record does not match run identity")
    record_sha = canonical_sha256(record)
    if admission_map.get("acceptance_command_record_sha256") != record_sha:
        raise ValueError("Frozen acceptance-command admission digest mismatch")
    if opening_digest != record_sha:
        raise ValueError("Frozen acceptance-command record differs from immutable opening binding")
    if record.get("slice_policy") != admission_map.get("slice_policy"):
        raise ValueError("Slice policy differs from frozen admission")
    grant = admission_map.get("measurement_contract")
    if (record.get("measurement_contract_sha256") != (canonical_sha256(grant) if grant is not None else None)
            or ("measurement_contract" in cfg) != (grant is not None)
            or (grant is not None and trial_custody.frozen_contract(
                cfg["measurement_contract"], (record.get("acceptance_command") or {}).get("verifier_sha256", ""),
            ) != grant)):
        raise ValueError("Measurement contract differs from frozen admission")
    admitted = record.get("acceptance_command")
    if admitted is not None and not isinstance(admitted, dict):
        raise ValueError("Frozen acceptance-command admission record is malformed")
    if canonical_json_bytes(admission_map.get("acceptance_command")) != canonical_json_bytes(admitted):
        raise ValueError("Configured acceptance_command differs from frozen admission")
    if admitted is not None:
        if admission_map.get("acceptance_command_sha256") != canonical_sha256(admitted):
            raise ValueError("acceptance_command digest differs from frozen admission")
        # Verify host-derived values against the opening witnesses before comparing operator fields.
        profile = ws_sandbox.acceptance_profile(admitted, measurement_inputs=grant is not None)
        capability = record.get("acceptance_capability")
        floor = admitted.get("min_abi")
        if (admitted.get("acceptance_profile") != profile or type(floor) is not int or floor not in (1, 4)
                or (profile == "strict_acceptance" and floor != 4)
                or ("verifier_sha256" in admitted and not sha256(admitted["verifier_sha256"]))
                or (profile == "read_only_detached" and "trial_roles" in admission_map)
                or not isinstance(capability, dict) or capability.get("min_abi") != floor
                or capability.get("packager_sha256") != admitted.get("packager_sha256")
                or canonical_json_bytes(capability) != canonical_json_bytes(admission_map.get("execution_capabilities", {}).get(profile))):
            raise ValueError("Acceptance profile or script pin differs from frozen admission")
        derived = {"verifier_sha256", "packager_sha256", "acceptance_profile", "min_abi"}
        original = {key: value for key, value in admitted.items() if key not in derived}
        if canonical_json_bytes(configured) != canonical_json_bytes(original):
            raise ValueError("Configured acceptance_command differs from frozen admission")
        return dict(admitted)
    if configured is not None:
        raise ValueError("Configured acceptance_command differs from frozen admission")
    if "acceptance_command_sha256" in admission_map:
        raise ValueError("Unexpected acceptance_command_sha256 when no acceptance_command was admitted")
    return None


def load_admitted_acceptance_command(run_dir: Path, run: dict[str, Any]) -> dict[str, Any] | None:
    """Read and enforce the immutable acceptance-command admission record against independent opening evidence."""
    admission = run.get("admission")
    admission_map = admission if isinstance(admission, dict) else {}
    configured = run.get("config", {}).get("acceptance_command")
    opening_digest = _opening_acceptance_record_digest(run_dir, run)
    path = run_dir / "acceptance-command.json"
    has_any_claim = (
        configured is not None or run.get("config", {}).get("workspace_dir") is not None
        or admission_map.get("acceptance_command") is not None
        or "acceptance_command_sha256" in admission_map
        or "acceptance_command_record_sha256" in admission_map
    )
    if not opening_digest:
        if os.path.lexists(path) or has_any_claim:
            raise ValueError("acceptance_command requires immutable opening witness binding")
        return None
    if not os.path.lexists(path):
        raise ValueError("Frozen acceptance-command admission record is missing")
    record = decode_record(read_regular_bytes(path, max_bytes=65_536, reject_symlink_ancestors=True))
    return _verify_acceptance_command_record(record, run, admission_map, opening_digest)


def acceptance_report_matches(report: dict, expected: dict) -> bool:
    binding = {k: v for k, v in report.items() if k not in ("integrity_errors", "passed", "checks")}
    return (report.get("integrity_errors") == []
            and all(key in expected for key in ("argv", "isolation", "timeout_seconds"))
            and canonical_json_bytes(binding) == canonical_json_bytes(expected))


def acceptance_check_row(receipt: dict, path: str, passed: bool) -> dict:
    """Expose the host verdict and measurement identity without disclosing private streams."""
    acc = receipt["acceptance_check"]
    return {
        "node": path,
        "passed": passed,
        "executed": bool(acc.get("executed")),
        "exit_code": acc.get("exit_code"),
        "timed_out": bool(acc.get("timed_out")),
        "mutated_workspace": bool(acc.get("mutated_workspace")),
        "reason": str(acc.get("reason") or ("passed" if passed else "failed")),
        "head": acc.get("head"),
        "isolation": acc.get("isolation"),
        **{k: acc[k] for k in ("requested_isolation", *ws_acceptance.CONTROL_FIELDS, "wall_timed_out", "tree_clean",
                              "limit_reason", "packager_sha256", "workspace_sha256", "product_inventory_sha256") if k in acc},
        **evidence_exclusion(acc),
        **({"verifier_sha256": acc["verifier_sha256"]} if "verifier_sha256" in acc else {}),
        **({"measurement_sha256": acc["measurement_ref"]} if passed and acc.get("measurement_ref") else {}),
    }


def verified_check_row(run: dict, receipt: dict, path: str, command: dict) -> dict:
    """An unchanged delivery audit has no new shot or acceptance result to credit."""
    if (run["admission"].get("measurement_contract") and "acceptance_check" not in receipt
            and receipt.get("round_start_head") and receipt["round_start_head"] == receipt.get("round_end_head")
            and ws_identity.verified_clean(receipt)):
        return {"node": path, "passed": False, "executed": False, "reason": "unchanged_incumbent_audit",
                "head": receipt["round_end_head"]}
    passed = ws_acceptance.producer_acceptance_passed(receipt, command, path)
    return acceptance_check_row(receipt, path, passed)


def requires_workspace_verification(run: dict) -> bool:
    return bool((run.get("admission", {}).get("slice_policy") or {}).get("caps")) or any(
        "required_host_check" in leaf for leaf in run["leaves"]
    )


def verify_required_host_checks(run_dir: Path, run: dict, leaves: Sequence[dict]) -> dict[str, dict]:
    """Compare the reviewer's attested product with the active check on the sealed writer HEAD."""
    verified = {}
    writers_by_reviewer = graph_contracts.resolve_host_check_writers(leaves)
    _receipts.verify_journaled_attempts(run_dir, run, set(writers_by_reviewer))
    for reviewer in leaves:
        if "required_host_check" not in reviewer:
            continue
        check_id = reviewer["required_host_check"]
        writer = writers_by_reviewer[reviewer["path"]]
        if not ws_identity.workspace_authorized(run["config"], writer):
            raise ValueError(f"Required host check {check_id} lacks an authorized workspace writer")
        node = run["node_states"][writer["path"]]
        receipt = node.get("workspace_receipt") or {}
        if (receipt.get("instance") != writer["path"] or not node.get("last_run_id")
                or receipt.get("agent_run_id") != node["last_run_id"]):
            raise ValueError(f"Required host check {check_id} lacks a matching capture for writer {writer['path']}")
        attempt = run["node_states"][reviewer["path"]]["last_run_id"]
        snapshot = _records.frozen_host_checks(run, attempt)
        if check_id == _counterfactual.CHECK:
            try:
                scope = _counterfactual.scope(run, writer, load_admitted_acceptance_command(run_dir, run))
                verified[reviewer["path"]] = _counterfactual.require_current(run_dir, scope, run.get("host_check_receipts", []), frozen=snapshot or [])
            except (ValueError, OSError, KeyError, TypeError) as error:
                raise ValueError(f"Required host check {check_id} does not certify {writer['path']}: {error}") from error
        reviewed = _certifying_check(run, reviewer, receipt, snapshot or [])
        current = _certifying_check(run, reviewer, receipt, run.get("host_check_receipts", []))
        if (reviewed is None or current is None or not reviewed.get("product_inventory_sha256")
                or reviewed["product_inventory_sha256"] != current.get("product_inventory_sha256")):
            raise ValueError(f"Required host check {check_id} does not certify the reviewed product from {writer['path']} at this round and HEAD")
    return verified


def verify_report_host_checks(run_dir: Path, run: dict, leaves: Sequence[dict], report: dict) -> None:
    if ("writer_handoff" in run.get("admission", {}) or "writer_handoff" in report
            or any(leaf.get("required_host_check") == _counterfactual.CHECK for leaf in leaves)):
        pins = _provenance.read_admitted_leaf_bindings(run_dir, run)
        _provenance.check_independent_families(run, pins, directory=run_dir)
        _provenance.verify_writer_handoff(run_dir, run, pins)
        if canonical_json_bytes(report.get("writer_handoff")) != canonical_json_bytes(run["admission"].get("writer_handoff")):
            raise ValueError("Acceptance report differs from the approved writer handoff")
    verified = verify_required_host_checks(run_dir, run, leaves)
    if canonical_json_bytes(report.get("host_checks", {})) != canonical_json_bytes(verified):
        raise ValueError("Acceptance report differs from the reviewed counterfactual selection")


def _certifying_check(run: dict, reviewer: dict, receipt: dict, checks: list[dict]) -> dict | None:
    if not ws_identity.verified_clean(receipt) or not receipt.get("round_end_head"):
        return None
    manifest = _projections.project_reviewer_factual_manifest(
        run, reviewer, workspace_receipts=[receipt], dispatch_round=run["round"], host_check_receipts=checks,
    )
    active = [row for row in manifest["checks"] if row["check_id"] == reviewer["required_host_check"]
              and row.get("provenance") == "host_verified" and not row.get("superseded")
              and row.get("writer_leaf") == receipt["instance"]
              and row.get("writer_attempt") == receipt["agent_run_id"]
              and row["subject_digest"] == receipt["round_end_head"]]
    return active[0] if len(active) == 1 and active[0]["certifies_candidate"] else None


def verify_completed_acceptance_command(
    run_dir: Path,
    run: dict[str, Any],
    *,
    leaves: list[dict[str, Any]] | None = None,
    safe_run_id: str | None = None,
) -> bool:
    """Verify admitted acceptance_command and recompute verdict from manifest-bound workspace producers."""
    label_id = safe_run_id or str(run.get("run_id") or run_dir.name)
    if ws_recovery.has_pending_acceptance_artifacts(run_dir):
        raise ValueError(f"Autopilot run {label_id} has unreconciled acceptance_command artifacts")
    expected_acc = load_admitted_acceptance_command(run_dir, run)
    if expected_acc is None:
        if (run.get("acceptance_report") or {}).get("acceptance_command") is not None:
            raise ValueError("Unexpected acceptance_command report without a frozen command")
        if requires_workspace_verification(run) or _rounds.trial_slots(run):
            producers = (leaf for leaf in leaves or run["leaves"] if ws_identity.workspace_authorized(run["config"], leaf))
            for leaf in producers:
                verify_completed_workspace_leaf(run_dir, run, leaf)
        return True
    report = run.get("acceptance_report")
    acc_report = report.get("acceptance_command") if isinstance(report, dict) else None
    if not isinstance(acc_report, dict) or not acceptance_report_matches(acc_report, expected_acc):
        raise ValueError(
            f"Autopilot run {label_id} lacks verified host acceptance_command evidence matching frozen admission"
        )
    bound_leaves = leaves if leaves is not None else _admission.bind_frozen_review_requirements(run_dir, run, complete=True)
    cfg = run.get("config") or {}
    producers = [leaf for leaf in bound_leaves if ws_identity.workspace_authorized(cfg, leaf)]
    if not producers:
        raise ValueError(f"Autopilot run {label_id} has acceptance_command without any workspace producer leaf")
    all_passed = True
    checks = []
    for leaf in producers:
        verified = verify_completed_workspace_leaf(run_dir, run, leaf)
        receipt = verified[0] if verified is not None else None
        if not isinstance(receipt, dict):
            raise ValueError(f"Autopilot run {label_id} producer {leaf['path']} lacks sealed capture")
        row = verified_check_row(run, receipt, leaf["path"], expected_acc)
        all_passed = all_passed and row["passed"]
        checks.append(row)
    if acc_report.get("passed") is not all_passed or canonical_json_bytes(acc_report.get("checks")) != canonical_json_bytes(checks):
        raise ValueError(
            f"Autopilot run {label_id} acceptance_command report verdict disagrees with sealed producer captures"
        )
    return all_passed


def runner_report(state: State, run: dict, leaf: dict) -> dict:
    """Embedded runners receive inline inputs only. Their blobs never establish a native receipt."""
    path = leaf["path"]
    node = _receipt_inputs.completed_node(run, path)
    if not node.get("used_custom_runner") or _receipt_inputs.requires_mcp_receipt(run, leaf, native=False):
        raise ValueError("Report needs original native Agent evidence")
    document = decode_record(blobs.get_blob(state, node["output_sha256"]))
    envelope = _receipt_inputs.report_envelope(run, leaf)
    report = evidence_report.validate_evidence_report_document(document, public_audience=envelope["public_audience"])
    return evidence_report.assess_report_sources(report, frozen_sources=envelope["report_sources"], redact=True)


def verify_evidence_reports(state: State, directory: Path, run: dict) -> None:
    """Cold inspection derives each assessment from the completed attempt, never the saved status."""
    report = run.get("acceptance_report")
    if not report or run["status"] not in ("completed", "awaiting_acceptance"):
        return
    rows = report["leaf_results"]
    if not (any(map(evidence_report.is_evidence_report_leaf, run["leaves"]))
            or any("evidentiary_status" in row for row in rows)):
        return
    leaves = _admission.bind_frozen_review_requirements(directory, run, complete=True)
    _provenance.read_admitted_leaf_bindings(directory, run)
    _receipts.verify_journaled_attempts(directory, run, {
        leaf["path"] for leaf in leaves if evidence_report.is_evidence_report_leaf(leaf)
    })
    for leaf, row in zip(leaves, rows, strict=True):
        path = leaf["path"]
        if not evidence_report.is_evidence_report_leaf(leaf):
            if any(key in row for key in evidence_report.PROVENANCE_FIELDS):
                raise ValueError("Unexpected report assessment on a non-report leaf")
            continue
        node = run["node_states"][path]
        if node.get("used_custom_runner") is True:
            metadata = runner_report(state, run, leaf)
            if (row["node"], row["agent_run_id"], row["input_digest"], row["output_sha256"]) != (
                    path, node["last_run_id"], node["last_input_digest"], node["output_sha256"]):
                raise ValueError("Report does not belong to the original host runner attempt")
        else:
            receipt = _receipts.verify_leaf(state, run, leaf).receipt
            verify_report_leaf(row, receipt)
            metadata = _projections.report_projection(leaf, receipt)
        if evidence_report.provenance(row) != metadata:
            raise ValueError("Report assessment differs from the original input")


def verify_report_leaf(report_row: dict, receipt: dict) -> None:
    if (
        report_row.get("status") != "completed" or report_row.get("agent_run_id") != receipt["agent_run_id"]
        or report_row.get("node") != receipt["node"]
        or any(report_row.get(key) != receipt.get(key) for key in evidence_report.PROVENANCE_FIELDS)
        or report_row.get("input_digest") != receipt["input_digest"] or report_row.get("output_sha256") != receipt["result_sha256"]
        or report_row.get("verdict") != receipt["verdict"] or report_row.get("role") != receipt["role"]
        or report_row.get("review_contract_gap") is not receipt.get("review_contract_gap")
        or report_row.get("triage_grounded") is not receipt.get("triage_grounded")
        or report_row.get("requested_effort") != receipt.get("requested_effort")
        or report_row.get("effective_effort") != receipt.get("effective_effort")
        or report_row.get("evidence_incomplete") is not receipt.get("evidence_incomplete")
        or report_row.get("outcome_reason") != receipt.get("outcome_reason")
        or canonical_json_bytes(report_row.get("trial")) != canonical_json_bytes(receipt.get("trial"))
        or ("review_contract_diagnostic" in report_row) != ("review_contract_diagnostic" in receipt)
        or canonical_json_bytes(report_row.get("review_contract_diagnostic")) != canonical_json_bytes(receipt.get("review_contract_diagnostic"))
    ):
        raise ValueError(f"Leaf {receipt['node']} acceptance_report receipt differs from run node state")


def _verify_review_rows(report: dict, receipts: list[dict]) -> None:
    rows = report.get("leaf_results")
    if not isinstance(rows, list) or len(rows) != len(receipts):
        raise ValueError("Review report differs from executed leaf selection")
    for row, receipt in zip(rows, receipts, strict=True):
        if not isinstance(row, dict) or row.get("node") != receipt["node"]:
            raise ValueError("Review report leaf identity differs from original receipt")
        verify_report_leaf(row, receipt)


def _executed_reviewers(run: dict, report: dict, specs: dict, receipts: list[dict]) -> set[str]:
    reviewers = {path for path, inst in specs.items() if inst.get("role") == "reviewer"}
    excluded = has_triage_exclusion(report)
    if excluded or report.get("review_ledger") or receipts or "leaf_results" in report or any(findings.is_engineering_review_leaf(leaf) for leaf in specs.values()):
        _verify_review_rows(report, receipts)
    if excluded:
        report_leaves(run, run["leaves"], report=report)
        if (len(receipts) != 1 or receipts[0]["node"] != tiering.TRIAGE_LEAF
                or not findings.triage_rejected(receipts[0])):
            raise ValueError("Triage exclusion requires a verified rejection")
        reviewers -= tiering.FULL_LEAVES
    return reviewers


def review_verdicts(run: dict, specs: dict[str, dict], receipts: Sequence[dict]) -> list[dict]:
    """Project selected and carried axes. Keep the raw producer verdict in the receipt."""
    rows = []
    for receipt in receipts:
        leaf = specs[receipt["node"]]
        if leaf.get("role") != "reviewer":
            continue
        row = findings.review_row(receipt, leaf)
        if row["review_requirement"] == "advisory" and (
            row.get("review_contract_gap") or row["verdict"] not in ("approve", "request-changes")
        ):
            row.update(verdict="unknown", review_contract_gap=True)
        rows.append(row)
    return [*rows, *_provenance.carried_verdicts(run)]


class ReviewOutcome(NamedTuple):
    approved: bool
    failure: str | None


def review_outcome(reviews: Sequence[dict], leaves: Sequence[dict] = ()) -> ReviewOutcome:
    """Decide approval and distinguish a valid dissent from a missing required verdict."""
    for leaf in leaves:
        if leaf.get("status") != "completed":
            return ReviewOutcome(False, leaf.get("summary") or "Incomplete leaf receipt")
        if leaf.get("role") != "reviewer" and findings.contract_gap(leaf):
            return ReviewOutcome(False, "Incomplete or contradictory engineering review response")
    for row in reviews:
        if row.get("review_requirement", "required") == "required":
            if findings.contract_gap(row):
                diag = row.get("review_contract_diagnostic")
                if isinstance(diag, dict) and diag.get("kind") == findings.CHECKLIST_GAP_KIND:
                    return ReviewOutcome(False, "Reviewer approval blocked by incomplete acceptance checklist verification")
                return ReviewOutcome(False, "Incomplete or contradictory engineering review response")
            if row.get("verdict") not in ("approve", "request-changes"):
                return ReviewOutcome(False, "Missing required reviewer verdict")
    return ReviewOutcome(findings.approved(reviews, leaf_results=leaves), None)


class ReviewContractGapError(ValueError):
    """Raised when reopened reviewer receipts match the report but contain a genuine contract gap."""


def verify_report_reviewer_verdicts(
    run: dict,
    report: dict[str, Any],
    leaf_specs: dict[str, dict[str, Any]],
    verified_receipts: list[dict[str, Any]],
) -> tuple[tuple[dict[str, Any], ...], bool]:
    """Recompute and verify reviewer verdicts and all_reviews_approved against reopened leaf receipts."""
    label_id = run["run_id"]
    manifest_reviewers = _executed_reviewers(run, report, leaf_specs, verified_receipts)
    reviewer_receipts = [receipt for receipt in verified_receipts if receipt.get("role") == "reviewer"]
    if manifest_reviewers and not reviewer_receipts:
        raise ValueError(f"Autopilot run {label_id} has zero verified reviewer receipts for frozen manifest")
    if len(reviewer_receipts) != len(manifest_reviewers) or {receipt["node"] for receipt in reviewer_receipts} != manifest_reviewers:
        raise ValueError(f"Autopilot run {label_id} verified reviewer receipts do not match frozen manifest reviewers")
    expected_report_rows = review_verdicts(run, leaf_specs, reviewer_receipts)
    recorded_reviews = report.get("review_verdicts")
    expected_all_approved, failure = review_outcome(expected_report_rows)
    if any(row.get("role") != "reviewer" and findings.contract_gap(row) for row in verified_receipts):
        expected_all_approved = False
        failure = failure or "Incomplete or contradictory engineering review response"
    recorded_all_approved = report.get("all_reviews_approved")
    if type(recorded_all_approved) is not bool or recorded_all_approved is not expected_all_approved:
        raise ValueError(
            f"Autopilot run {label_id} acceptance_report.all_reviews_approved contradicts verified leaf verdicts"
        )
    if canonical_json_bytes(recorded_reviews) != canonical_json_bytes(expected_report_rows):
        raise ValueError(
            f"Autopilot run {label_id} acceptance_report.review_verdicts contradicts verified leaf verdicts"
        )
    if failure:
        raise ReviewContractGapError(failure)
    return tuple(expected_report_rows), expected_all_approved


def review_report(run: dict) -> dict:
    report = run.get("acceptance_report")
    if not isinstance(report, dict) or not report.get("review_ledger"):
        raise ValueError("Prior review lacks a complete original ledger")
    if type(report.get("round")) is not int or report["round"] != _records.run_round(run):
        raise ValueError("Review report does not match final approval round")
    return report


def final_approvals(run: dict) -> list[dict]:
    number = _records.run_round(run)
    decisions = run.get("decision_history")
    if not isinstance(decisions, list):
        raise ValueError("Missing or invalid committed decision history")
    approvals = []
    for item in decisions:
        if not isinstance(item, dict):
            raise ValueError("Invalid committed decision")
        final = (item.get("action") == "approve" and item.get("node") == profiles.FINAL_ACCEPT_GATE
                 and item.get("phase") == "after")
        if final:
            if type(item.get("round")) is not int or item["round"] != number:
                raise ValueError("Invalid final approval round")
            approvals.append(item)
        elif item.get("finding_adjudications"):
            raise ValueError("Finding adjudications require final approval")
    return approvals


def _has_human_final_approval(run: dict[str, Any], *, require_waiver: bool = False) -> bool:
    return any(not require_waiver or (isinstance(item.get("slice_budget_waiver"), str) and item["slice_budget_waiver"].strip())
               for item in final_approvals(run))


def carried_adjudications(directory: Path, prior: dict, rounds: list[dict]) -> list[dict]:
    """Carry only final approval decisions bound to the verified report and decision journal."""
    context = prior["initial_context"]
    combined = list(context.get("prior_adjudications", ()))
    ledger.validate_carried(context.get("prior_review", []), combined)
    _receipts.verify_decision_receipts(directory, prior)
    for entry in final_approvals(prior):
        if prior["status"] != "completed" or not entry.get("decision_id") or not entry.get("recorded_at"):
            raise ValueError("Missing completed approval for finding adjudications")
        approval_for_run(prior, directory.name)
        names = [plan["event"] for plan in entry["planned_events"]]
        if names != ["run_completed", "decision_recorded"]:
            raise ValueError("Missing final approval audit events")
        if not (items := entry.get("finding_adjudications")):
            continue
        validated = ledger.validate_adjudications(rounds, combined, items)
        combined.extend({**item, "source_run_id": directory.name, "decision_id": entry["decision_id"],
                         "recorded_at": entry["recorded_at"]} for item in validated)
    return combined


def is_readonly_reviewless_auto_eligible(
    run: dict[str, Any],
    report: dict[str, Any],
    *,
    leaves: Sequence[dict[str, Any]],
) -> bool:
    """Shared predicate for reviewless read-only auto-acceptance (observer, handoff, checkpoint parity)."""
    has_reviewers = any(leaf.get("role") == "reviewer" for leaf in leaves)
    return (
        not has_reviewers
        and bool(leaves)
        and report.get("evidence_trust") is None
        and "benchmark" not in (run.get("config") or {}).get("loop", {})
        and all("capability" not in leaf and bool(leaf.get("readonly_safe")) for leaf in leaves)
    )


class Approval(NamedTuple):
    report: dict
    human: bool
    automatic: bool


def approval_for_run(run: dict, label_id: str, *, observer: bool = False) -> Approval:
    run_round = run.get("round")
    report = run.get("acceptance_report")
    if not isinstance(report, dict) or type(report.get("schema_version")) is not int or report["schema_version"] != 1:
        raise ValueError(f"Autopilot run {label_id} has missing or invalid acceptance_report")
    if (
        report.get("run_id") != label_id
        or report.get("project") != run.get("project")
        or report.get("manifest_digest") != run.get("manifest_digest")
        or type(report.get("round")) is not int
        or report["round"] != run_round
    ):
        raise ValueError(f"Autopilot run {label_id} acceptance_report does not match run identity")
    if "verdict" in report and report["verdict"] != "accepted":
        raise ValueError(
            f"Autopilot run {label_id} acceptance_report verdict is {report['verdict']!r}; expected 'accepted'"
        )
    human = _has_human_final_approval(run)
    checkpoints = run.get("checkpoints")
    gate = checkpoints.get(profiles.FINAL_ACCEPT_GATE) if isinstance(checkpoints, dict) else None
    automatic = isinstance(gate, dict) and gate.get("mode") == "auto"
    if not human and not (automatic and (observer or report.get("all_reviews_approved") is True)):
        raise ValueError(f"Autopilot run {label_id} lacks verified final acceptance approval or independent reviewer approval")
    return Approval(report, human, automatic)


class ApprovalPolicy(NamedTuple):
    leaf_specs: dict[str, dict[str, Any]] | None = None
    observer: bool = False
    approval: Approval | None = None


class FinalDecision(NamedTuple):
    source: str
    reviews: tuple[dict[str, Any], ...]
    provenance: tuple[dict[str, Any], ...]


def _verify_cold_final_confirmation(run: dict, receipt: dict, settled: dict) -> bool:
    """Enforce cold final confirmation via policy/confirmation.py when require_cold_final is enabled.

    Returns True when require_cold_final is enabled and verified, False when not enabled.
    """
    grant = run.get("revised_contract") or (run.get("admission") or {}).get("measurement_contract") or {}
    if grant.get("require_cold_final") is not True:
        return False
    check = receipt.get("acceptance_check") or {}
    ref = check.get("measurement_ref")
    all_shots = list(_measurement_history.shots(run))
    shot = next(
        (row for row in all_shots if row.get("op_id") == check.get("op_id") and row.get("measurement_ref") == ref),
        None,
    )
    reconciliation_required = bool(check.get("needs_reconciliation") or run.get("reconciliation"))
    if shot is None:
        verdict = confirmation.evaluate_confirmation(
            role="comparable",
            status=str(check.get("measurement_status") or "incomplete"),
            quality_passed=False,
            cleanup_confirmed=not reconciliation_required,
            profiled=None,
            verified_gain=False,
            reused_attempt=check.get("reused_attempt"),
            op_id=check.get("op_id"),
            reconciliation_required=reconciliation_required,
        )
        raise ValueError(f"Cold final confirmation required ({verdict.status}): {verdict.reason}")
    prior_ops = tuple(row["op_id"] for row in all_shots if row is not shot)
    role = shot.get("measurement_role") or confirmation.resolve_measurement_role(
        shot["configuration_ref"], grant.get("measurement_roles"),
    )
    reused_attempt = check.get("reused_attempt")
    if reused_attempt is None and shot.get("attempt_id") != receipt.get("agent_run_id"):
        reused_attempt = shot.get("attempt_id")
    advanced = settled.get("candidate_disposition") == "advance_incumbent"
    expected_comparator = (
        settled.get("comparator_commit")
        if advanced
        else (run.get("initial_context") or {}).get("workspace_baseline_head")
    )
    final_sequence: tuple[int, int] | None = (
        (shot["round"], shot["ordinal"])
        if type(shot.get("round")) is int and type(shot.get("ordinal")) is int
        else None
    )
    selection = (
        _measurement_history.prior_comparable_selection(
            run,
            candidate_commit=shot["candidate_commit"],
            comparator_commit=shot["comparator_commit"],
            contract_sha256=shot["contract_sha256"],
            before_sequence=final_sequence,
            history=all_shots,
        )
        if final_sequence is not None
        else None
    )
    bound_selection_op = shot.get("selection_op_id")
    if (
        selection is not None
        and bound_selection_op is not None
        and bound_selection_op != selection["op_id"]
    ):
        selection = next(
            (
                row for row in all_shots
                if row.get("op_id") == bound_selection_op
                and type(row.get("round")) is int
                and type(row.get("ordinal")) is int
                and final_sequence is not None
                and (row["round"], row["ordinal"]) < final_sequence
                and row.get("verified_gain") is True
                and row.get("status") == "measured"
                and row.get("candidate_commit") == shot["candidate_commit"]
                and row.get("comparator_commit") == shot["comparator_commit"]
                and row.get("contract_sha256") == shot["contract_sha256"]
                and (
                    row.get("measurement_role")
                    or confirmation.resolve_measurement_role(
                        row["configuration_ref"], grant.get("measurement_roles"),
                    )
                ) == "comparable"
            ),
            None,
        )
    selection_op_id = selection["op_id"] if selection is not None else None
    selection_role = (
        (
            selection.get("measurement_role")
            or confirmation.resolve_measurement_role(selection["configuration_ref"], grant.get("measurement_roles"))
        )
        if selection is not None
        else None
    )
    selection_sequence = (selection["round"], selection["ordinal"]) if selection is not None else None
    bound_selection_seq = shot.get("selection_sequence")
    if (
        selection is not None
        and bound_selection_seq is not None
        and list(bound_selection_seq) != [selection["round"], selection["ordinal"]]
    ):
        selection_sequence = None
    verified_gain = shot.get("verified_gain")
    # verified_gain is non-None only when comparable_gain authenticated quality_passed=True,
    # cleanup_confirmed=True, and profiled=False on the sealed host receipt.
    quality_passed = verified_gain is not None
    profiled = False if verified_gain is not None else None
    verdict = confirmation.evaluate_confirmation(
        role=role,
        status=shot["status"],
        quality_passed=quality_passed,
        cleanup_confirmed=not reconciliation_required,
        profiled=profiled,
        verified_gain=verified_gain,
        reused_attempt=reused_attempt,
        prior_op_ids=prior_ops,
        op_id=shot["op_id"],
        selection_op_id=selection_op_id,
        selection_role=selection_role,
        selection_sequence=selection_sequence,
        final_sequence=final_sequence,
        candidate_commit=shot["candidate_commit"],
        expected_candidate=settled.get("working_incumbent_head"),
        comparator_commit=shot["comparator_commit"],
        expected_comparator=expected_comparator,
        contract_sha256=shot["contract_sha256"],
        expected_contract_sha256=canonical_sha256(grant),
        reconciliation_required=reconciliation_required,
    )
    if verdict.status != "eligible" or not verdict.cold_rerun_verified:
        raise ValueError(f"Cold final confirmation failed ({verdict.status}): {verdict.reason}")
    return True


def verify_settled_incumbent(run: dict, report: dict, *, automatic: bool = False) -> None:
    """Check the same settled trial against verified report rows at acceptance and on replay."""
    if not (slots := _rounds.trial_slots(run)):
        return
    settled = run.get("settlement") or {}
    disposition = settled.get("candidate_disposition")
    advanced = disposition == "advance_incumbent"
    grant = run.get("revised_contract") or (run.get("admission") or {}).get("measurement_contract") or {}
    cold_final_required = grant.get("require_cold_final") is True
    if automatic and not advanced and not cold_final_required:
        raise ValueError("Automatic acceptance requires verified incumbent advancement")
    nodes = run["node_states"]
    writer = nodes[slots.writer]
    receipt = writer.get("workspace_receipt") or {}
    rows = {row["node"]: row for row in report.get("leaf_results", ())}
    review = rows.get(slots.reviewer, {})
    trial = review.get("trial") or {}
    entering, _ = _rounds.incumbent_at(run, run["round"], slots)
    candidate = receipt.get("round_end_head")
    incumbent = candidate if advanced else entering
    if (not entering or not candidate or receipt.get("round_start_head") != entering
            or settled.get("round") != run["round"] or settled.get("comparator_commit") != entering
            or settled.get("measured_candidate") != candidate or report.get("candidate_disposition") != disposition
            or settled.get("working_incumbent_view") != run.get("working_incumbent_view")
            or any(row.get("working_incumbent_head") != incumbent for row in (settled, report, run))
            or slots.writer not in rows or not review.get("output_sha256")
            or review["output_sha256"] != nodes[slots.reviewer].get("output_sha256")
            or review["output_sha256"] != settled.get("review_sha256") or review.get("verdict") != settled.get("verdict")
            or settled.get("artifact_sha256") != (writer.get("workspace_artifact") or {}).get("sha256")
            or settled.get("requested_disposition", disposition) != trial.get("candidate_disposition")):
        raise ValueError("Acceptance differs from settled working incumbent")
    exclusion = _rounds.trial_exclusion(rows[slots.writer], review, receipt)
    if any(settled.get(k) != v or report.get(k) != v for k, v in exclusion.items()):
        raise ValueError("Acceptance lost an exclusion from the original trial")
    _rounds.require_conclusive_check(run, receipt, trial, report)
    if settled.get("measurement_ref") != trial.get("measurement_ref"):
        raise ValueError("Settlement differs from original host measurement reference")
    cold_verified = _verify_cold_final_confirmation(run, receipt, settled)
    if not advanced:
        baseline = (run.get("initial_context") or {}).get("workspace_baseline_head")
        if automatic and not (cold_verified and incumbent and baseline and incumbent != baseline):
            raise ValueError("Automatic acceptance requires verified incumbent advancement")
        if not cold_verified:
            return
        if exclusion or evidence_exclusion(report):
            raise ValueError("Acceptance lacks a verified incumbent measurement")
    elif (exclusion or evidence_exclusion(report)
            or not _rounds.verified_advance(run, settled, receipt, nodes[slots.reviewer], trial)):
        raise ValueError("Acceptance lacks a verified incumbent measurement")
    acceptance = report.get("acceptance_command")
    command = run["admission"].get("acceptance_command")
    if command is None:
        if acceptance is not None:
            raise ValueError("Unexpected acceptance_command report without a frozen command")
        return
    if (not isinstance(acceptance, dict) or not acceptance_report_matches(acceptance, command)
            or acceptance.get("passed") is not True
            or [item for item in acceptance.get("checks", ()) if item.get("node") == slots.writer]
            != [acceptance_check_row(receipt, slots.writer, True)]):
        raise ValueError("Acceptance lacks a matching passed acceptance_command check")


def verify_completed_final_decision(
    run_dir: Path,
    run: dict[str, Any],
    *, leaves: list[dict[str, Any]], verified_receipts: list[dict[str, Any]],
    policy: ApprovalPolicy | None = None,
) -> FinalDecision:
    """Verify final approval and carry the authenticated evidence into downstream readers."""
    policy = policy or ApprovalPolicy()
    label_id = str(run.get("run_id") or run_dir.name)
    approval = policy.approval or approval_for_run(run, label_id, observer=policy.observer)
    report = approval.report
    specs = policy.leaf_specs if policy.leaf_specs is not None else {str(leaf["path"]): leaf for leaf in leaves}
    expected_reviews, expected_all_approved = verify_report_reviewer_verdicts(run, report, specs, verified_receipts)
    provenance = tuple(_provenance.verify_report_review_provenance(run_dir, run, report, verified_receipts))
    acc_passed = verify_completed_acceptance_command(run_dir, run, leaves=leaves, safe_run_id=label_id)
    verify_settled_incumbent(run, report, automatic=not approval.human)
    verify_report_host_checks(run_dir, run, leaves, report)
    if slice_metrics.budget_exceeded(run) and not _has_human_final_approval(run, require_waiver=True):
        raise ValueError("Binding slice budget requires audited final waiver")
    readonly_reviewless_auto = (
        policy.observer and not expected_reviews
        and is_readonly_reviewless_auto_eligible(run, report, leaves=leaves)
    )
    auto_accepted = (
        approval.automatic
        and not report.get("evidence_incomplete")
        and acc_passed
        and ledger.settled(run.get("initial_context", {}), report)
        and ((report.get("all_reviews_approved") is True and expected_all_approved) or readonly_reviewless_auto)
    )
    if not (approval.human or auto_accepted):
        raise ValueError(
            f"Autopilot run {label_id} lacks verified final acceptance approval or independent reviewer approval"
        )
    return FinalDecision("human_final_accept" if approval.human else "auto_accept", expected_reviews, provenance)
