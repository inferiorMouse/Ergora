"""Verify native results and classify timeouts, transport failures and custom outcomes."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import ergora.agents.mcp.audit as mcp_audit
from ergora.agents import run_inspection
from ergora.agents.attempts import run_delivery
from ergora.agents.backend_adapters.quota import PROVIDER_QUOTA_EXHAUSTED, iter_json_lines, read_bounded_tail
from ergora.autopilot.attempts import _agent_receipts, _routing
from ergora.autopilot.inputs import _continuations
from ergora.autopilot.policy._types import MAX_SUMMARY_CHARS, DispatchTicket, LeafOutcome, RunVerificationPolicy
from ergora.autopilot.state import external_ops
from ergora.definitions import evidence_report
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State


@dataclass(frozen=True)
class LeafVerificationTarget:
    """Identity and policy expectations for inspecting a completed or reconciled agent run."""

    project_id: str
    agent_run_id: str
    expected_input_digest: str
    role: str
    policy: RunVerificationPolicy | None = None


def _timeout_outcome_details(
    result_doc: dict[str, Any],
    *,
    inactivity_timeout: int | None = None,
    explicit_timeout: int | None = None,
    has_leaf_timeout_cap: bool = False,
) -> tuple[str, str]:
    raw_reason = result_doc.get("timeout_reason")
    reason = str(raw_reason).strip() if isinstance(raw_reason, str) and raw_reason.strip() else None
    raw_error = result_doc.get("error")
    err_text = str(raw_error).strip() if isinstance(raw_error, str) and raw_error.strip() else None
    if reason == "inactivity":
        suffix = f" after {inactivity_timeout}s without output" if inactivity_timeout is not None else ""
        return "inactivity", err_text or f"inactivity timeout{suffix}"
    if reason is not None:
        return reason, err_text or f"timed_out ({reason})"
    if has_leaf_timeout_cap:
        suffix = f" after {explicit_timeout}s" if explicit_timeout is not None else ""
        return "leaf_timeout", err_text or f"leaf timeout{suffix}"
    return "wall_timeout", err_text or "wall_seconds budget timeout"


def _typed_failure_fields(doc: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    kind = doc.get("failure_kind")
    if kind != PROVIDER_QUOTA_EXHAUSTED and kind not in _agent_receipts.HOST_VALIDATION_FAILURE_KINDS:
        return None, None
    raw_diag = doc.get("failure_diagnostic")
    return str(kind), dict(raw_diag) if isinstance(raw_diag, dict) else None


def _leaf_validator(ticket: DispatchTicket) -> Callable[[dict, dict], dict | None]:
    def validate(result: dict, delivery: dict) -> dict | None:
        if ticket.trial_review or ticket.mode == "task-mcp":
            try:
                _agent_receipts.validate_review_delivery(result, ticket.leaf["role"], ticket, delivery)
            except (mcp_audit.IncompleteResourceCoverageError, _agent_receipts.InvalidTrialFeedbackError) as error:
                kind = (
                    mcp_audit.INCOMPLETE_EVIDENCE_DELIVERY
                    if isinstance(error, mcp_audit.IncompleteResourceCoverageError)
                    else _agent_receipts.INVALID_TRIAL_FEEDBACK
                )
                return {"failure_kind": kind, "error": str(error), "diagnostic": error.diagnostic()}
        if ticket.workspace_dir is not None:
            try:
                external_ops.extract_agent_external_wait(result)
            except ValueError as error:
                msg = external_ops.format_external_wait_error(error)
                return {"failure_kind": external_ops.INVALID_EXTERNAL_WAIT, "error": msg, "diagnostic": {"error": msg}}
        return None

    return validate


def apply_external_wait(outcome: LeafOutcome, document: dict[str, Any] | None) -> LeafOutcome:
    """Attach a validated external_wait handoff or map malformed handoffs to invalid_external_wait."""
    try:
        handoff = external_ops.extract_agent_external_wait(document)
    except ValueError as error:
        msg = external_ops.format_external_wait_error(error)
        return LeafOutcome(
            status="failed",
            summary=msg,
            response_excerpt=outcome.response_excerpt,
            error=msg,
            elapsed_seconds=outcome.elapsed_seconds,
            failure_kind=external_ops.INVALID_EXTERNAL_WAIT,
            failure_diagnostic={"error": msg},
        )
    return replace(outcome, external_wait_handoff=handoff) if handoff is not None else outcome


def outcome_from_custom_runner(
    result_doc: dict[str, Any],
    role: str,
    *,
    inactivity_timeout: int | None = None,
    explicit_timeout: int | None = None,
    has_leaf_timeout_cap: bool = False,
) -> LeafOutcome:
    status = str(result_doc.get("status", "failed"))
    if status == "timed_out":
        timeout_reason, err = _timeout_outcome_details(
            result_doc,
            inactivity_timeout=inactivity_timeout,
            explicit_timeout=explicit_timeout,
            has_leaf_timeout_cap=has_leaf_timeout_cap,
        )
        return LeafOutcome(
            status="timed_out",
            summary=err,
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            error=err,
            timeout_reason=timeout_reason,
        )
    if status != "succeeded":
        err = str(result_doc.get("error") or status)
        failure_kind, failure_diag = _typed_failure_fields(result_doc) if status == "failed" else (None, None)
        return LeafOutcome(
            status=status,
            summary=err,
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            error=err,
            failure_kind=failure_kind,
            failure_diagnostic=failure_diag,
        )
    payload = result_doc.get("result")
    summary, verdict, excerpt = _agent_receipts.extract_structured_fields(payload, role)
    if not summary and isinstance(result_doc.get("summary"), str) and result_doc["summary"].strip():
        summary = result_doc["summary"].strip()[:MAX_SUMMARY_CHARS]
    if verdict in (None, "unknown"):
        direct_v = _agent_receipts.classify_verdict_token(result_doc.get("verdict") or result_doc.get("decision"))
        if direct_v is not None:
            verdict = direct_v
    sha = str(result_doc.get("result_sha256") or canonical_sha256({"summary": summary, "verdict": verdict}))
    return LeafOutcome(
        status="succeeded",
        summary=summary or "(completed)",
        verdict=verdict,
        output_sha256=sha,
        response_excerpt=excerpt,
    )


def _reconciliation_outcome(status: str, message: str) -> LeafOutcome:
    return LeafOutcome(
        status=status,
        summary=message,
        verdict=None,
        output_sha256=None,
        response_excerpt=None,
        needs_reconciliation=True,
        error=message,
    )


def _verified_result_document(observed: dict[str, Any], target: LeafVerificationTarget) -> dict[str, Any] | None:
    run_meta = observed.get("run") or {}
    result_obs = observed.get("result") or {}
    input_obs = observed.get("input") or {}
    prompt_obs = observed.get("prompt") or {}
    result_document = result_obs.get("document")
    if (
        not result_obs.get("available")
        or not isinstance(result_document, dict)
        or not input_obs.get("available")
        or not prompt_obs.get("available")
        or run_meta.get("input_digest") != target.expected_input_digest
        or result_obs.get("sha256") != run_meta.get("result_sha256")
        or not _agent_receipts.matches_policy(run_meta, target.policy)
    ):
        return None
    return result_document


def _extract_observed_elapsed_seconds(observed: dict[str, Any]) -> float | None:
    """Recover non-negative elapsed_seconds from verified stage_timing or native run timestamps."""
    timing = observed.get("stage_timing")
    if isinstance(timing, dict) and timing.get("available") is True:
        dur = timing.get("duration_seconds")
        if isinstance(dur, int | float) and not isinstance(dur, bool) and math.isfinite(float(dur)) and float(dur) >= 0:
            return round(float(dur), 4)
    run_meta = observed.get("run")
    if isinstance(run_meta, dict):
        started_raw = run_meta.get("started")
        finished_raw = run_meta.get("finished")
        if isinstance(started_raw, str) and isinstance(finished_raw, str):
            try:
                started_dt = datetime.fromisoformat(started_raw.replace("Z", "+00:00"))
                finished_dt = datetime.fromisoformat(finished_raw.replace("Z", "+00:00"))
                delta = (finished_dt - started_dt).total_seconds()
                if math.isfinite(delta) and delta >= 0:
                    return round(delta, 4)
            except ValueError:
                pass
    return None


def _verified_succeeded_outcome(observed: dict[str, Any], target: LeafVerificationTarget) -> LeafOutcome:
    result_document = _verified_result_document(observed, target)
    if result_document is None:
        msg = (
            f"Original agent run {target.agent_run_id} succeeded without verified structured result/input/policy receipt; "
            f"inspect via `ergora run graph leaf {target.project_id} {target.agent_run_id}`"
        )
        return _reconciliation_outcome("needs_reconciliation", msg)
    summary, verdict, excerpt = _agent_receipts.extract_structured_fields(result_document, target.role)
    outcome = LeafOutcome(
        status="succeeded",
        summary=summary or "(completed)",
        verdict=verdict,
        output_sha256=str(observed["result"]["sha256"]),
        response_excerpt=excerpt,
        elapsed_seconds=_extract_observed_elapsed_seconds(observed),
    )
    if target.policy is not None and target.policy.allow_external_wait:
        return apply_external_wait(outcome, result_document)
    return outcome


_TRANSPORT_DROP = re.compile(
    r"\b(?:SSE(?: stream)?[^\n]{0,64}?EOF|unexpected EOF|stream (?:disconnected|ended unexpectedly)|"
    r"connection (?:reset by peer|aborted|closed unexpectedly)|remote end closed connection)\b", re.I,
)


def transport_drop(message: str) -> bool:
    return bool(_TRANSPORT_DROP.search(message))


def native_transport_drop(output: Path) -> bool:
    stderr = read_bounded_tail(output / "stderr.txt", 16384) or b""
    if transport_drop(stderr.decode(errors="replace")):
        return True
    events = iter_json_lines(read_bounded_tail(output / "stdout.txt", 16384) or b"")
    return any(transport_drop(str(e.get("error") or e.get("message") or e.get("result")))
               for e in events if (e.get("type") or e.get("event")) in ("error", "turn.failed", "result"))


def _verified_failed_outcome(
    observed: dict[str, Any], target: LeafVerificationTarget, *, state: State | None = None,
) -> LeafOutcome:
    run_meta = observed["run"]
    if run_meta.get("input_digest") != target.expected_input_digest or not _agent_receipts.matches_policy(run_meta, target.policy):
        return _reconciliation_outcome(
            "needs_reconciliation",
            f"Original agent run {target.agent_run_id} failure differs from its dispatched input or policy",
        )
    timing = observed.get("stage_timing") or {}
    try:
        _agent_receipts.verify_host_validation_receipt(state, observed, target.policy)
    except (OSError, ValueError) as error:
        return _reconciliation_outcome("needs_reconciliation", f"Original agent run {target.agent_run_id}: {error}")
    terminal = timing.get("terminal_error") if timing.get("state") == "available" and timing.get("available") else None
    summary = str(run_meta.get("error") or terminal or "failed")
    if run_meta.get("subtree_cleanup") == "unconfirmed":
        return _reconciliation_outcome("needs_reconciliation", "Native process cleanup unconfirmed")
    failure_kind, failure_diag = _typed_failure_fields(run_meta)
    if (state and run_meta.get("returncode") and not run_meta.get("failure_kind")
            and native_transport_drop(state.root / "runs" / target.agent_run_id)):
        failure_diag = {"transport_drop": True}
    routing = run_meta.get("inference_routing") or {}
    guidance = ""
    if not failure_diag and routing.get("source") == "default-ignore-user-config" and (
        routing.get("ambient_custom_provider_ignored") or "workspace routing discovery failed" in summary
    ):
        guidance = f". {_routing._CODEX_CONFIG_REMEDIATION}"
    summary = summary[:MAX_SUMMARY_CHARS - len(guidance)] + guidance
    return LeafOutcome(
        status="failed",
        summary=summary,
        verdict=None,
        output_sha256=None,
        response_excerpt=None,
        error=summary,
        elapsed_seconds=_extract_observed_elapsed_seconds(observed),
        failure_kind=failure_kind,
        failure_diagnostic=failure_diag,
    )


def _inspected_timeout(run_meta: dict, target: LeafVerificationTarget) -> LeafOutcome:
    sources = run_meta.get("timeout_sources", {})
    has_cap = target.policy.has_leaf_timeout_cap if target.policy is not None else "leaf_timeout" in sources
    reason, message = _timeout_outcome_details(run_meta, inactivity_timeout=run_meta.get("inactivity_timeout"),
                                                has_leaf_timeout_cap=has_cap)
    if source := sources.get(reason):
        message = f"{message} ({source})"
    return LeafOutcome("timed_out", message, None, None, None, error=message, timeout_reason=reason)


def _verify_succeeded_with_mcp_reads(
    observed: dict[str, Any], target: LeafVerificationTarget, verified_mcp: dict[str, Any] | None,
) -> LeafOutcome:
    outcome = _verified_succeeded_outcome(observed, target)
    if outcome.status == "succeeded":
        ws_artifacts = ((observed.get("input") or {}).get("leaf_envelope") or {}).get("workspace_artifacts")
        require_repo_view = bool(target.policy and target.policy.require_repo_view)
        trial_review = bool(target.policy and target.policy.trial_review)
        if target.policy and target.policy.evidence_report:
            try:
                _agent_receipts.verify_report_audience(observed["input"], target.policy)
                evidence_report.validate_evidence_report_document(
                    observed["result"]["document"], public_audience=target.policy.public_audience,
                )
            except ValueError as error:
                return _reconciliation_outcome("needs_reconciliation", str(error))
        if ws_artifacts or require_repo_view or trial_review:
            caps = ((observed.get("run") or {}).get("policy") or {}).get("capabilities") or {}
            repo_granted = (
                (caps.get("workspace_read") or {}).get("effective") == "repo-ro"
                or (caps.get("repo_view_read") or {}).get("effective") == "repo-ro"
            )
            try:
                validated_trial = (
                    _agent_receipts.validate_trial_review_document(
                        observed["result"]["document"],
                        expected_candidate=target.policy.expected_trial_candidate if target.policy else None,
                        expected_comparator=target.policy.expected_trial_comparator if target.policy else None,
                    )
                    if trial_review
                    else None
                )
                _agent_receipts.verify_workspace_artifact_reads(
                    verified_mcp,
                    ws_artifacts,
                    role=target.role,
                    verdict=outcome.verdict,
                    require_repo_view=require_repo_view,
                    repo_view_granted=repo_granted,
                    required_coverage=bool(target.policy and target.policy.required_coverage),
                    trial=validated_trial,
                )
                if validated_trial is not None:
                    outcome = replace(outcome, trial_fields={"trial": validated_trial})
            except ValueError as error:
                return _reconciliation_outcome("needs_reconciliation", str(error))
    return outcome


def inspect_verified_leaf_outcome(state: State, target: LeafVerificationTarget, *, before_wait_seal: bool = False) -> LeafOutcome:
    """Inspect an original agent run against both input/result digests and admission policy."""
    verified_mcp: dict[str, Any] | None = None
    try:
        observed = run_inspection.inspect_run(state, target.project_id, target.agent_run_id)
        if target.policy and target.policy.mcp_identity and observed["run"]["status"] == "succeeded":
            verified_mcp = run_delivery.verify_task_mcp_receipt(state, target.project_id, target.agent_run_id,
                input_digest=target.expected_input_digest, **target.policy.mcp_identity)
    except (OSError, ValueError) as error:
        return _reconciliation_outcome(
            "needs_reconciliation",
            f"Original agent run {target.agent_run_id} could not be verified: {error}",
        )
    run_meta = observed.get("run") or {}
    status = str(run_meta.get("status", "unknown"))
    if status in ("preparing", "running", "unknown"):
        return _reconciliation_outcome(
            status,
            f"Original agent run {target.agent_run_id} is non-terminal (status={status}); "
            f"inspect via `ergora run graph leaf {target.project_id} {target.agent_run_id}`",
        )
    if status == "timed_out":
        return replace(_inspected_timeout(run_meta, target), elapsed_seconds=_extract_observed_elapsed_seconds(observed))
    if status == "failed":
        return _verified_failed_outcome(observed, target, state=state)
    if status != "succeeded":
        err = str(run_meta.get("error") or status)
        return LeafOutcome(status=status, summary=err, verdict=None, output_sha256=None, response_excerpt=None, error=err)
    outcome = _verify_succeeded_with_mcp_reads(observed, target, verified_mcp)
    if outcome.external_wait_handoff is not None and not before_wait_seal:
        identity = (target.policy and target.policy.mcp_identity) or observed["input"].get("leaf_envelope") or {}
        try:
            _continuations.verify_wait_seal(state, identity, target.agent_run_id, target.expected_input_digest,
                                            outcome.external_wait_handoff)
        except (KeyError, OSError, TypeError, ValueError) as error:
            return _reconciliation_outcome("needs_reconciliation", f"Original wait snapshot unavailable: {error}")
    return outcome
