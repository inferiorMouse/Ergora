"""Aggregate verified leaf receipts, review provenance and acceptance checks."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ergora.autopilot.attempts import _agent_receipts, _completion
from ergora.autopilot.inputs import _admission, _provenance
from ergora.autopilot.policy import _control_flow
from ergora.autopilot.policy._types import ExecContext
from ergora.autopilot.settlement import _preverify
from ergora.autopilot.state import _store
from ergora.autopilot.state._rounds import trial_slots
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.graph.kernel import RoundPlan
from ergora.review import findings, tiering


def _acceptance_leaf_entry(
    ctx: ExecContext,
    run: dict,
    leaf: dict,
    *,
    preverified: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], tuple[str | None, str | None] | None, bool]:
    path = leaf["path"]
    saved = run["node_states"].get(path)
    node = saved if isinstance(saved, dict) else {}
    row = {
        "node": path, "short_node": leaf["short_path"], "role": leaf["role"], "status": "completed",
        "agent_run_id": node.get("last_run_id"), "input_digest": node.get("last_input_digest"),
        "output_sha256": node.get("output_sha256"),
    }
    if ws_identity.workspace_authorized(run["config"], leaf) and _completion.requires_workspace_verification(run):
        _, error = _preverify._resolve_verified_workspace_capture(ctx, run, leaf, preverified)
        if error:
            return {**row, "status": "unverified", "verdict": None, "summary": error}, None, False
    synthetic = _store.live_runner_outcome(ctx, run, path) if node.get("status") == "completed" else None
    if synthetic is not None:
        row.update(findings.contract_fields(run, path, synthetic.response_excerpt, synthetic.verdict))
        if synthetic.trial is not None:
            row["trial"] = synthetic.trial
        elif (slots := trial_slots(run)) and path == slots.writer:
            row.update(_agent_receipts.trial_observations({"artifacts": {"response": synthetic.response_excerpt}}))
        return {**row, "summary": synthetic.summary, "verdict": synthetic.verdict}, None, True
    receipt, error = _preverify._resolve_verified_leaf_receipt(ctx, run, leaf, preverified)
    if receipt is None or error is not None:
        return {**row, "status": "unverified", "verdict": None,
                "summary": f"Original receipt verification failed for {path}: {error}"}, None, False
    row.update({k: receipt[k] for k in ("trial", "advisory_observations", "review_contract_gap", "review_observation") if k in receipt})
    eff = (receipt.get("backend"), receipt.get("model"))
    return {**row, "summary": receipt["summary"], "verdict": receipt["verdict"]}, eff, False


def _acceptance_leaf_row(
    ctx: ExecContext,
    run: dict,
    leaf: dict,
    *,
    preverified: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row, _, _ = _acceptance_leaf_entry(ctx, run, leaf, preverified=preverified)
    return row


def _receipt_failure(report: dict) -> str | None:
    if any(row.get("review_contract_gap") for row in report.get("review_verdicts", ())):
        return "Incomplete or contradictory engineering review response"
    leaf_failure = next((row["summary"] for row in report["leaf_results"] if row["status"] != "completed"), None)
    if leaf_failure is not None:
        return leaf_failure
    acc = report.get("acceptance_command")
    if isinstance(acc, dict) and acc.get("integrity_errors"):
        return f"Host acceptance_command evidence could not be verified: {'; '.join(acc['integrity_errors'])}"
    return report.get("host_check_failure")


def _retained_rejections(start: str | None, leaves: Sequence[dict], verdicts: list[dict]) -> list[str]:
    rejected = {row["node"] for row in verdicts if row["review_requirement"] == "required" and row["verdict"] == "request-changes"}
    if not start or not rejected:
        return []
    reset = RoundPlan(leaves).affected(start)
    return [leaf["path"] for leaf in leaves if leaf["short_path"] in rejected and leaf["path"] not in reset]


def _has_revision_producer(run: dict[str, Any], leaves: Sequence[dict[str, Any]], report: dict) -> bool:
    """Return True if the revision scope includes a producer leaf or multi-stage dependency."""
    # A clean pre-pass unlocks reviewers but cannot change the candidate they rejected.
    if findings.triaged(run.get("workflow", {})):
        return False
    by_path = {leaf["path"]: leaf for leaf in leaves}
    start = _control_flow.revision_target(run, report)
    target_paths = RoundPlan(leaves).affected(start) if start else set(by_path)
    return any(
        by_path[path]["role"] != "reviewer"
        or any(dep in target_paths for dep in by_path[path].get("depends_on", ()))
        for path in target_paths
        if path in by_path
    )


def _evaluate_acceptance_leaf_check(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    expected: dict[str, Any],
    preverified: dict[str, Any] | None,
) -> tuple[dict[str, Any], str | None]:
    path = leaf["path"]
    verified, err = _preverify._resolve_verified_workspace_capture(ctx, run, leaf, preverified)
    if err is not None:
        detail = f"capture_verification_failed: {err}"
        return {"node": path, "passed": False, "integrity_error": True, "reason": detail}, f"{path}: {detail}"
    receipt = verified[0] if verified is not None else {}
    try:
        passed = _completion.producer_acceptance_passed(receipt, expected, path)
    except ValueError as error:
        detail = str(error)
        return {"node": path, "passed": False, "integrity_error": True, "reason": detail}, detail
    acc = receipt["acceptance_check"]
    row = {
        "node": path,
        "passed": passed,
        "executed": bool(acc.get("executed")),
        "exit_code": acc.get("exit_code"),
        "timed_out": bool(acc.get("timed_out")),
        "mutated_workspace": bool(acc.get("mutated_workspace")),
        "reason": str(acc.get("reason") or ("passed" if passed else "failed")),
        "head": acc.get("head"),
        "isolation": acc.get("isolation"),
    }
    return row, None


def _verify_acceptance_command_report(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> dict[str, Any] | None:
    try:
        expected = _completion.load_admitted_acceptance_command(ctx.run_dir, run)
    except (OSError, ValueError) as error:
        return {
            "argv": [],
            "isolation": "",
            "timeout_seconds": 0,
            "passed": False,
            "integrity_errors": [f"acceptance_command_admission_invalid: {error}"],
            "checks": [],
        }
    if expected is None:
        return None
    ws_leaves = [leaf for leaf in leaves if ws_identity.workspace_authorized(run["config"], leaf)]
    checks: list[dict[str, Any]] = []
    integrity_errors: list[str] = []
    if not ws_leaves:
        integrity_errors.append("no_workspace_authorized_leaves")
    for leaf in ws_leaves:
        row, integrity_err = _evaluate_acceptance_leaf_check(ctx, run, leaf, expected, preverified_captures)
        checks.append(row)
        if integrity_err is not None:
            integrity_errors.append(integrity_err)
    passed_all = not integrity_errors and bool(checks) and all(item["passed"] for item in checks)
    return {
        "argv": list(expected["argv"]),
        "isolation": expected["isolation"],
        "timeout_seconds": expected["timeout_seconds"],
        "passed": passed_all,
        "integrity_errors": integrity_errors,
        "checks": checks,
    }


def _provenance_for_reviewer_entry(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    entry: tuple[dict[str, Any], tuple[str | None, str | None] | None, bool],
) -> dict[str, Any]:
    row, effective, is_synthetic = entry
    path = leaf["path"]
    node = run["node_states"].get(path)
    completed_round = (
        node.get("completed_round")
        if isinstance(node, dict) and type(node.get("completed_round")) is int and node["completed_round"] >= 1
        else run.get("round")
    )
    target_round = completed_round if type(completed_round) is int else None
    try:
        if row["status"] != "completed":
            declared_backend, declared_model = _provenance.declared_leaf_binding(ctx.run_dir, run, path)
            return {
                "node": path,
                "declared_backend": declared_backend,
                "declared_model": declared_model,
                "effective_backend": None,
                "effective_model": None,
                "substituted": False,
                "fallback_decision_id": None,
                "fallback_reason": None,
            }
        if is_synthetic:
            override = _provenance.verified_leaf_fallback_decision(
                run, path, target_round=target_round, run_dir=ctx.run_dir,
            )
            eff = (
                (override["backend"], override["model"])
                if override is not None
                else _provenance.declared_leaf_binding(ctx.run_dir, run, path)
            )
        else:
            eff = effective if effective is not None else (None, None)
        return _provenance.build_leaf_provenance_entry(
            ctx.run_dir, run, path, eff, target_round=target_round,
        )
    except (OSError, ValueError) as error:
        row["status"] = "unverified"
        row["verdict"] = None
        row["summary"] = f"Reviewer provenance verification failed for {path}: {error}"
        return {
            "node": path,
            "declared_backend": None,
            "declared_model": None,
            "effective_backend": None,
            "effective_model": None,
            "substituted": False,
            "fallback_decision_id": None,
            "fallback_reason": None,
        }


def build_acceptance_report(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: Sequence[dict],
    *,
    preverified_captures: dict[str, Any] | None = None,
    triage_entry: tuple[dict, tuple[str | None, str | None] | None, bool] | None = None,
) -> dict[str, Any]:
    evidence_trust = _admission.evaluate_run_evidence_trust(run)
    previous = run.get("acceptance_report") or {}
    exclusion = {}
    if triage_entry is not None or _completion.has_triage_exclusion(previous):
        skipped = [leaf["path"] for leaf in leaves if leaf["path"] != tiering.TRIAGE_LEAF]
        exclusion = {"triage_short_circuited": True, "skipped_by_triage": skipped}
        evidence = exclusion if triage_entry is not None else previous
        leaves = _completion.report_leaves(run, list(leaves), report=evidence)
    leaf_entries = [triage_entry] if triage_entry is not None else [
        _acceptance_leaf_entry(ctx, run, leaf, preverified=preverified_captures) for leaf in leaves
    ]
    review_provenance = [
        _provenance_for_reviewer_entry(ctx, run, leaf, entry)
        for entry, leaf in zip(leaf_entries, leaves, strict=True)
        if leaf["role"] == "reviewer"
    ]
    leaf_rows = [entry[0] for entry in leaf_entries]
    review_verdicts = [
        findings.review_row(row, leaf) for row, leaf in zip(leaf_rows, leaves, strict=True) if leaf["role"] == "reviewer"
    ]
    review_verdicts.extend(_provenance.carried_verdicts(run))
    report: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run["run_id"],
        "project": run["project"],
        "workflow": run["workflow"],
        "goal": run["initial_context"]["goal"],
        "round": run["round"],
        "max_rounds": run["config"]["budget"]["max_rounds"],
        "execution_elapsed_seconds": round(float(run["execution_elapsed_seconds"]), 3),
        "budget_wall_seconds": run["config"]["budget"]["wall_seconds"],
        "manifest_digest": run["manifest_digest"],
        "all_reviews_approved": all(row["status"] == "completed" for row in leaf_rows) and findings.approved(review_verdicts),
        "review_verdicts": review_verdicts,
        "review_provenance": review_provenance,
        "leaf_results": leaf_rows,
        **exclusion,
    }
    if failure := _completion.required_host_check_failure(run, leaves):
        report["host_check_failure"] = failure
    if exclusion and not findings.triage_rejected(leaf_rows[0]):
        raise ValueError("Triage exclusion requires a verified rejection")
    if history := _provenance.review_ledger(run, leaf_rows, review_provenance):
        report["review_ledger"] = history
    for row in leaf_rows:
        row.pop("review_observation", None)
    report.update(incumbent_fields(run))
    report.update(verified_revision(ctx, run))
    start = _control_flow.revision_target(run, report)
    if retained := _retained_rejections(start, leaves, review_verdicts):
        report["retained_rejections"] = retained
    if (acc_report := _verify_acceptance_command_report(ctx, run, leaves, preverified_captures=preverified_captures)) is not None:
        report["acceptance_command"] = acc_report
    if evidence_trust is not None:
        report["review_stage"] = evidence_trust["review_stage"]
        report["evidence_trust_level"] = evidence_trust["evidence_trust_level"]
        report["verified_by_training_readback"] = bool(evidence_trust["verified_by_training_readback"])
        report["measured_adoption_eligible"] = bool(evidence_trust["measured_adoption_eligible"])
        report["measured_adoption_status"] = evidence_trust["measured_adoption_status"]
        report["evidence_trust"] = dict(evidence_trust)
    return report


def incumbent_fields(run: dict) -> dict:
    if "settlement" not in run:
        return {}
    return {"working_incumbent_head": run["working_incumbent_head"],
            "candidate_disposition": run["settlement"]["candidate_disposition"]}


def verified_revision(ctx, run):
    policy = run.get("admission", {}).get("revise_routes")
    if not policy:
        return {}
    leaf = next(leaf for leaf in run["leaves"] if leaf["path"] == policy["source"])
    original = _agent_receipts.verify_agent_leaf(ctx.state, run, leaf)
    artifacts = original.document.get("artifacts")
    if not isinstance(artifacts, dict) or "revise_route" not in artifacts:
        raise ValueError("Missing revise_route in original Agent result")
    return _control_flow.revision_choice(policy, artifacts["revise_route"])
