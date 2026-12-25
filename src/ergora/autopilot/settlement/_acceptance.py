"""Aggregate verified leaf receipts, review provenance and acceptance checks."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from ergora.autopilot.attempts import _agent_receipts, _completion, _routing
from ergora.autopilot.inputs import _admission, _provenance
from ergora.autopilot.policy import _control_flow, profiles
from ergora.autopilot.policy._types import ExecContext
from ergora.autopilot.settlement import _preverify
from ergora.autopilot.state import _projections, _store
from ergora.autopilot.state._rounds import specialist_paths, trial_exclusion, trial_slots
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.definitions import evidence_report
from ergora.graph.kernel import RoundPlan
from ergora.review import findings, ledger
from ergora.storage.assets import canonical_json_bytes


def _current_review_report(run: dict) -> dict | None:
    if run.get("kind") == "autopilot-execution-handoff":
        acceptance = run.get("acceptance")
        return acceptance if isinstance(acceptance, dict) and acceptance.get("verdict") == "accepted" else None
    report = run.get("acceptance_report")
    if not isinstance(report, dict) or type(run.get("round")) is not int or type(report.get("round")) is not int:
        return None
    if run["round"] < 1 or run["round"] != report["round"]:
        return None
    version = report.get("schema_version", 1)
    if type(version) is not int or version != 1 or report.get("verdict", "accepted") != "accepted":
        return None
    if any(report.get(key) != run.get(key) for key in ("run_id", "project", "manifest_digest")):
        return None
    return report


def _review_acceptance(run: dict, report: dict) -> tuple[str | None, list[dict]]:
    if run.get("kind") == "autopilot-execution-handoff":
        source = report.get("source")
        return (source if source in ("human_final_accept", "auto_accept") else None), []
    if run.get("status") != "completed":
        return None, []
    approvals = _completion.final_approvals(run) if run.get("decision_history") else []
    if approvals:
        return "human_final_accept", [item for entry in approvals for item in entry.get("finding_adjudications", ())]
    gate = run.get("checkpoints", {}).get(profiles.FINAL_ACCEPT_GATE, {})
    if gate.get("mode") == "auto" and (report["all_reviews_approved"] or not report["review_verdicts"]):
        return "auto_accept", []
    return None, []


def _review_decision_counts(run: dict, report: dict) -> tuple[str | None, int | None]:
    try:
        source, decisions = _review_acceptance(run, report)
        history = report.get("review_ledger")
        if history:
            return source, ledger.unresolved_blocker_count(history, decisions)
        # A handoff or incomplete review may expose dissent without a countable ledger.
        unknown = any(item.get("review_contract_gap") or item.get("verdict") != "approve" for item in report["review_verdicts"])
        return source, None if unknown else 0
    except (AttributeError, KeyError, TypeError, ValueError):
        # A broken journal cannot establish blocker clearance. Keep recorded dissent visible.
        return None, None


def _ledger_reviews_match(run: dict, rows: list[dict], history: dict) -> bool:
    expected = [(row["node"], row["agent_run_id"], row["output_sha256"], row["verdict"]) for row in rows]
    carried = run["admission"].get("carried_review_axes", {})
    for path, carry in sorted(carried.items()):
        source = carry["prior_observation"]
        expected.append((path, source["run_id"], source["result_sha256"], source["verdict"]))
    observed = [(item["reviewer_instance"], item["run_id"], item["result_sha256"], item["verdict"])
                for item in history["rounds"][-1]["reviews"]]
    return observed == expected


def _contract_rows(report: dict) -> list[dict]:
    # Handoff summaries carry verified reviewer votes without the original leaf results.
    return report.get("leaf_results", report.get("review_verdicts", []))


def _blocking_contract_rows(report: dict) -> list[dict]:
    required = [row for row in report.get("review_verdicts", ()) if row.get("review_requirement", "required") == "required"]
    non_reviewers = [row for row in report.get("leaf_results", ()) if row.get("role") != "reviewer"]
    return [*required, *non_reviewers]


def _review_evidence_matches(run: dict, report: dict) -> bool:
    """Check the report against available in-memory attempt identities without reopening files."""
    pending = run.get("pending_decision")
    if isinstance(pending, dict) and pending.get("node") == profiles.FINAL_ACCEPT_GATE and (
        pending.get("round") != run["round"] or pending.get("all_reviews_approved") is not report["all_reviews_approved"]
    ):
        return False
    try:
        if any("review_contract_diagnostic" in row and (
            row.get("review_contract_gap") is not True or not isinstance(row["review_contract_diagnostic"], dict)
        ) for row in _contract_rows(report)):
            return False
        if "leaf_results" not in report and "node_states" not in run and "leaves" not in run:
            return True
        leaves = _completion.report_leaves(run, run["leaves"], report=report)
        rows = report["leaf_results"]
        for leaf, row in zip(leaves, rows, strict=True):
            node = run["node_states"][leaf["path"]]
            if (row["node"] != leaf["path"] or row["short_node"] != leaf["short_path"] or row["role"] != leaf["role"]
                    or row["status"] != "completed" or node["status"] != "completed"
                    or row["agent_run_id"] != node["last_run_id"] or row["input_digest"] != node["last_input_digest"]
                    or row["output_sha256"] != node["output_sha256"] or row["verdict"] != node["verdict"]):
                return False
        expected = _completion.review_verdicts(run, {leaf["path"]: leaf for leaf in leaves}, rows)
        return (report["all_reviews_approved"] is _completion.review_outcome(expected, rows).approved
                and canonical_json_bytes(report["review_verdicts"]) == canonical_json_bytes(expected)
                and ("review_ledger" not in report or _ledger_reviews_match(run, rows, report["review_ledger"])))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


def summarize_review_outcome(run: dict) -> dict[str, Any]:
    """Project current report evidence for display only, including verified handoff acceptance."""
    summary: dict[str, Any] = {
        "review_outcome": None, "all_reviews_approved": None, "acceptance_source": None,
        "required_approve": 0, "required_request_changes": 0, "advisory_request_changes": 0,
        "contract_gap": 0, "unresolved_blockers": 0,
    }
    report = _current_review_report(run)
    if report is None or type(report.get("all_reviews_approved")) is not bool:
        return summary
    reviews = report.get("review_verdicts")
    if not isinstance(reviews, list) or not all(isinstance(item, dict) for item in reviews) or not _review_evidence_matches(run, report):
        return summary
    required = [item for item in reviews if item.get("review_requirement", "required") == "required"]
    blocking_gaps = sum(findings.contract_gap(row) for row in _blocking_contract_rows(report))
    gaps = sum(findings.contract_gap(row) for row in _contract_rows(report))
    approved = report["all_reviews_approved"]
    if approved and (blocking_gaps or not required or any(item.get("verdict") != "approve" for item in required)):
        return summary
    summary.update(
        all_reviews_approved=approved, contract_gap=gaps,
        required_approve=sum(item.get("verdict") == "approve" and not item.get("review_contract_gap") for item in required),
        required_request_changes=sum(item.get("verdict") == "request-changes" for item in required),
        advisory_request_changes=sum(item.get("review_requirement") == "advisory" and item.get("verdict") == "request-changes"
                                     for item in reviews),
    )
    if blocking_gaps:
        return {**summary, "review_outcome": "contract_gap", "unresolved_blockers": None}
    summary["acceptance_source"], summary["unresolved_blockers"] = _review_decision_counts(run, report)
    if not reviews:
        outcome = "no_reviewers"
    elif not required:
        outcome = "advisory_only"
    elif approved:
        outcome = "all_approved"
    elif run.get("status") == "completed" or run.get("kind") == "autopilot-execution-handoff":
        outcome = "completed_unapproved"
    else:
        outcome = "changes_requested" if summary["required_request_changes"] else None
    return {**summary, "review_outcome": outcome}


def format_review_outcome(summary: dict) -> str:
    """Shared text for the CLI, Supervisor and TUI."""
    label = {
        "completed_unapproved": "NOT APPROVED", "changes_requested": "changes requested",
        "contract_gap": "contract gap", "no_reviewers": "no reviewers", "advisory_only": "advisory only",
        "all_approved": "approved",
    }.get(summary.get("review_outcome") or "")
    if label is None:
        return ""
    details = [f"all_reviews_approved={str(summary['all_reviews_approved']).lower()}"]
    if source := summary.get("acceptance_source"):
        details.append("manual acceptance" if source == "human_final_accept" else "automatic acceptance")
    for key in ("required_approve", "required_request_changes", "advisory_request_changes", "contract_gap", "unresolved_blockers"):
        if summary.get(key):
            details.append(f"{key}={summary[key]}")
    return f"{label} ({'; '.join(details)})"


def _acceptance_leaf_entry(
    ctx: ExecContext,
    run: dict,
    leaf: dict,
    *,
    preverified: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], _provenance.LeafIdentity | None, bool]:
    path = leaf["path"]
    saved = run["node_states"].get(path)
    node = saved if isinstance(saved, dict) else {}
    row = {
        "node": path, "short_node": leaf["short_path"], "role": leaf["role"], "status": "completed",
        "agent_run_id": node.get("last_run_id"), "input_digest": node.get("last_input_digest"),
        "output_sha256": node.get("output_sha256"),
    }
    if "capability" not in leaf:
        route = _routing._selected_route(run, path) or {}
        row.update(requested_effort=route.get("requested_effort"), effective_effort=None)
    if ws_identity.workspace_authorized(run["config"], leaf) and _completion.requires_workspace_verification(run):
        _, error = _preverify._resolve_verified_workspace_capture(ctx, run, leaf, preverified)
        if error:
            return {**row, "status": "unverified", "verdict": None, "summary": error}, None, False
    synthetic = _store.live_runner_outcome(ctx, run, path) if node.get("status") == "completed" else None
    if synthetic is not None:
        checklist = _projections.leaf_acceptance_checklist(run, leaf)
        row.update(findings.contract_fields(run, path, synthetic.review_response, synthetic.verdict, acceptance_checklist=checklist))
        if evidence_report.is_evidence_report_leaf(leaf):
            row.update(_completion.runner_report(ctx.state, run, leaf))
        if synthetic.trial_fields and trial_slots(run):
            row.update(synthetic.trial_fields)
        return {**row, "summary": synthetic.summary, "verdict": synthetic.verdict}, None, True
    receipt, error = _preverify._resolve_verified_leaf_receipt(ctx, run, leaf, preverified)
    if receipt is None or error is not None:
        return {**row, "status": "unverified", "verdict": None,
                "summary": f"Original receipt verification failed for {path}: {error}"}, None, False
    fields = ("trial", "assumption_challenge", "salvageable_candidate", "advisory_observations", "environment_incidents",
              "outcome_reason", "evidence_incomplete",
              "review_contract_gap", "review_contract_diagnostic", "review_observation", "triage_grounded")
    row.update({k: receipt[k] for k in fields if k in receipt})
    row.update(_projections.report_projection(leaf, receipt))
    if "capability" in leaf:
        return {**row, "summary": receipt["summary"], "verdict": receipt["verdict"]}, None, False
    row.update(requested_effort=receipt["requested_effort"], effective_effort=receipt["effective_effort"])
    eff = (receipt.get("backend"), receipt.get("model"), receipt["effective_effort"])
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


def _integrity_failure(report: dict) -> str | None:
    leaf_failure = next((row["summary"] for row in report["leaf_results"] if row["status"] != "completed"), None)
    if leaf_failure is not None:
        return leaf_failure
    for row in report.get("review_verdicts", ()):
        if (row.get("review_requirement", "required") == "required"
                and not findings.contract_gap(row)
                and row.get("verdict") not in ("approve", "request-changes")):
            return "Missing required reviewer verdict"
    acc = report.get("acceptance_command")
    if isinstance(acc, dict) and acc.get("integrity_errors"):
        return f"Host acceptance_command evidence could not be verified: {'; '.join(acc['integrity_errors'])}"
    return report.get("host_check_failure")


def has_pure_review_contract_gap(report: dict) -> bool:
    """Return True when only blocking review contract gaps prevent acceptance (no integrity failure)."""
    return (
        any(findings.contract_gap(row) for row in _blocking_contract_rows(report))
        and _integrity_failure(report) is None
    )


def _receipt_failure(report: dict) -> str | None:
    for row in _blocking_contract_rows(report):
        if findings.contract_gap(row):
            diag = row.get("review_contract_diagnostic") or {}
            detail = json.dumps(diag, sort_keys=True, separators=(",", ":"))
            if isinstance(diag, dict) and diag.get("kind") == findings.CHECKLIST_GAP_KIND:
                return f"Reviewer approval blocked by acceptance checklist at {row['node']} {detail}"
            return f"Incomplete or contradictory engineering review response at {row['node']} {detail}"
    return _integrity_failure(report)


def retryable_review_gaps(run: dict, report: dict) -> list[str]:
    """Select an entire safe retry set of blocking reviewers. A completed consumer cannot keep a replaced input."""
    if ("owner_clock" in run or run.get("reconciliation") is not None or _store.active_in_flight_list(run)
            or "settlement" in run or _integrity_failure(report) is not None):
        return []
    blocking_rows = _blocking_contract_rows(report)
    if any(row.get("role", "reviewer") != "reviewer" and findings.contract_gap(row) for row in blocking_rows):
        return []
    gaps = {
        row["node"] for row in report["review_verdicts"]
        if row.get("review_requirement", "required") == "required" and findings.contract_gap(row)
    }
    targets = [leaf for leaf in run["leaves"] if leaf["short_path"] in gaps]
    if not gaps or len(targets) != len(gaps) or not all(
        leaf.get("readonly_safe") is True and leaf["role"] == "reviewer"
        and (findings.is_engineering_review_leaf(leaf) or bool(_projections.leaf_acceptance_checklist(run, leaf)))
        for leaf in targets
    ):
        return []
    paths = [leaf["path"] for leaf in targets]
    by_path = {leaf["path"]: leaf for leaf in run["leaves"]}
    blocking_result_gaps = {
        row["node"] for row in report["leaf_results"]
        if findings.contract_gap(row) and (
            row.get("role") != "reviewer"
            or by_path.get(row["node"], {}).get("review_requirement", "required") == "required"
        )
    }
    if set(paths) != blocking_result_gaps:
        return []
    completed = {row["node"] for row in report["leaf_results"]}
    # A callback result only exists in the invoking process. Every retained and
    # replaced attempt must remain independently verifiable after a restart.
    if any(run["node_states"][path].get("used_custom_runner") is not False for path in completed):
        return []
    retained = completed - set(paths)
    if any(leaf["path"] in retained and not retained.issuperset(leaf.get("depends_on", ())) for leaf in run["leaves"]):
        return []
    return paths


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
        return _completion.verified_check_row(run, receipt, path, expected), None
    except ValueError as error:
        detail = str(error)
        return {"node": path, "passed": False, "integrity_error": True, "reason": detail}, detail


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
        **expected,
        "passed": passed_all,
        "integrity_errors": integrity_errors,
        "checks": checks,
    }


def _provenance_for_reviewer_entry(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    entry: tuple[dict[str, Any], _provenance.LeafIdentity | None, bool],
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
            pin = _provenance.read_admitted_leaf_bindings(ctx.run_dir, run)[path]
            declared_backend, declared_model, declared_effort = _provenance.binding_identity(pin["binding"])
            return {
                "node": path,
                "declared_backend": declared_backend,
                "declared_model": declared_model,
                "requested_effort": pin["requested_effort"],
                "declared_effort": declared_effort,
                "effective_effort": None,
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
            binding = override["binding"] if override is not None else _provenance.declared_leaf_binding(ctx.run_dir, run, path)
            eff = _provenance.binding_identity(binding)
        else:
            eff = effective if effective is not None else (None, None, None)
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
            "requested_effort": None,
            "declared_effort": None,
            "effective_effort": None,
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
    triage_entry: tuple[dict, _provenance.LeafIdentity | None, bool] | None = None,
) -> dict[str, Any]:
    evidence_trust = _admission.evaluate_run_evidence_trust(run)
    previous = run.get("acceptance_report") or {}
    exclusion = {}
    if triage_entry is not None or _completion.has_triage_exclusion(previous):
        skipped = specialist_paths(leaves)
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
    review_verdicts = _completion.review_verdicts(run, {leaf["path"]: leaf for leaf in leaves}, leaf_rows)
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
        "all_reviews_approved": _completion.review_outcome(review_verdicts, leaf_rows).approved,
        "review_verdicts": review_verdicts,
        "review_provenance": review_provenance,
        "leaf_results": leaf_rows,
        **exclusion,
    }
    if handoff := run["admission"].get("writer_handoff"):
        report["writer_handoff"] = handoff
    if slots := trial_slots(run):
        by_path = {row["node"]: row for row in leaf_rows}
        receipt = run["node_states"][slots.writer].get("workspace_receipt") or {}
        report.update(trial_exclusion(by_path[slots.writer], by_path[slots.reviewer], receipt))
    try:
        if checks := _completion.verify_required_host_checks(ctx.run_dir, run, leaves):
            report["host_checks"] = checks
    except (ValueError, OSError) as error:
        report["host_check_failure"] = str(error)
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
