"""Read original Agent receipts and derive verdicts bound to the frozen leaf input."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict, Unpack

from ergora.agents.attempts import invocation, run_delivery
from ergora.agents.mcp.audit import INCOMPLETE_EVIDENCE_DELIVERY, require_external_read
from ergora.agents.mcp.view import ResourceView
from ergora.autopilot.inputs import _provenance, _views
from ergora.autopilot.inputs._receipt_inputs import (
    _MAX_WORKFLOW_DEFAULT_LEAF_TIMEOUT as _MAX_WORKFLOW_DEFAULT_LEAF_TIMEOUT,
)
from ergora.autopilot.inputs._receipt_inputs import (
    ReceiptVerificationError,
    _inspect_original,
    _result_document,
    _verified_input,
    _verify_backend_evidence,
    _verify_spilled_upstream_sources,
    completed_node,
    effective_leaf_mode,
    mcp_identity,
    read_bound_leaf_task,
    requires_mcp_receipt,
    requires_repo_view,
)
from ergora.autopilot.inputs._receipt_inputs import _effective_budget_for_leaf as _effective_budget_for_leaf
from ergora.autopilot.inputs._receipt_inputs import extended_wall_grant as extended_wall_grant
from ergora.autopilot.inputs._receipt_inputs import inlined_packet_diff as inlined_packet_diff
from ergora.autopilot.inputs._receipt_inputs import packet_diff_entries as packet_diff_entries
from ergora.autopilot.inputs._receipt_inputs import (
    requires_candidate_repo_view as requires_candidate_repo_view,
)
from ergora.autopilot.inputs._receipt_inputs import requires_leaf_envelope as requires_leaf_envelope
from ergora.autopilot.inputs._receipt_inputs import scoped_evidence as scoped_evidence
from ergora.autopilot.inputs._receipt_inputs import task_header as task_header
from ergora.autopilot.policy import benchmark
from ergora.autopilot.policy._types import (
    APPROVE_TOKENS,
    MAX_RESPONSE_EXCERPT_CHARS,
    MAX_SUMMARY_CHARS,
    REQUEST_CHANGES_TOKENS,
    DispatchTicket,
    ResponseJSONMode,
    RunVerificationPolicy,
)
from ergora.autopilot.state import _projections, external_ops
from ergora.autopilot.state._rounds import check_review_entry, load_round_history_entry, trial_slots
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.definitions import evidence_report, graph_contracts
from ergora.definitions.agents import MAX_RESULT_BYTES as MAX_RESULT_BYTES
from ergora.definitions.agents import SUMMARY_FIELDS, response_text
from ergora.evidence import agent_sources
from ergora.evidence.workspace import evidence_exclusion
from ergora.identity import git_oid, sha256, sha256_bytes
from ergora.review import findings, ledger, tiering
from ergora.storage.assets import decode_record, parse_json
from ergora.storage.state import State


@dataclass(frozen=True)
class VerifiedLeafReceipt:
    receipt: dict[str, Any]
    document: dict[str, Any]
    supplied_input: dict[str, Any]
    task: bytes
    dispatch_round: int
    observation: dict[str, Any] | None = None


def classify_verdict_token(raw_value: Any) -> str | None:
    if not isinstance(raw_value, str) or not raw_value.strip():
        return None
    token = raw_value.strip().lower()
    if token in REQUEST_CHANGES_TOKENS:
        return "request-changes"
    if token in APPROVE_TOKENS:
        return "approve"
    return None


def extract_dict_fields(document: dict[str, Any]) -> tuple[str, str | None, str | None]:
    summary = next(
        (
            str(document[k]).strip()[:MAX_SUMMARY_CHARS]
            for k in SUMMARY_FIELDS
            if isinstance(document.get(k), str) and document[k].strip()
        ),
        "",
    )
    resp = response_text(document)
    response_excerpt = resp.strip() if resp is not None else None
    if response_excerpt is not None and len(response_excerpt) > MAX_RESPONSE_EXCERPT_CHARS:
        notice = f"\n[Response excerpt. Original length {len(response_excerpt)} characters.]"
        response_excerpt = response_excerpt[:MAX_RESPONSE_EXCERPT_CHARS - len(notice)] + notice
    if not summary:
        summary = (response_excerpt or json.dumps(document, sort_keys=True, ensure_ascii=False))[:MAX_SUMMARY_CHARS]
    verdict = next(
        (v for k in ("decision", "verdict", "review_verdict") if (v := classify_verdict_token(document.get(k))) is not None),
        None,
    )
    return summary, verdict, response_excerpt


def extract_structured_fields(document: Any, role: str) -> tuple[str, str | None, str | None]:
    if isinstance(document, dict):
        summary, verdict, response_excerpt = extract_dict_fields(document)
    elif isinstance(document, str) and document.strip():
        summary = document.strip()[:MAX_SUMMARY_CHARS]
        verdict = None
        response_excerpt = summary[:MAX_RESPONSE_EXCERPT_CHARS]
    else:
        summary, verdict, response_excerpt = "", None, None
    if verdict is None and role == "reviewer":
        verdict = "unknown"
    return summary, verdict, response_excerpt


def matches_policy(run_meta: dict[str, Any], policy: RunVerificationPolicy | None) -> bool:
    if policy is None:
        return True
    observed_policy = run_meta.get("policy")
    if isinstance(observed_policy, dict):
        return policy.mode is None or observed_policy.get("mode") == policy.mode
    return True


def _verify_provenance(original: dict, run: dict, path: str) -> None:
    mode = effective_leaf_mode(run["config"], path, run=run)
    if not isinstance(original.get("policy"), dict) or not matches_policy(original, RunVerificationPolicy(mode=mode)):
        raise ReceiptVerificationError(path, "original Agent policy differs from the admitted mode")
    observed = original.get("project_revision")
    if type(observed) is not int or observed != run.get("project_revision"):
        raise ReceiptVerificationError(path, "original Agent project revision differs from admission")


MAX_MEASURED_DELTA_SUMMARY_CHARS = 2048
INVALID_TRIAL_FEEDBACK = "invalid_trial_feedback"
INVALID_RESPONSE_JSON = "invalid_response_json"
RESPONSE_FAILURE_KINDS = frozenset({
    INVALID_TRIAL_FEEDBACK, evidence_report.INVALID_EVIDENCE_REPORT, INVALID_RESPONSE_JSON,
})
HOST_VALIDATION_FAILURE_KINDS = frozenset({
    *RESPONSE_FAILURE_KINDS, INCOMPLETE_EVIDENCE_DELIVERY, external_ops.INVALID_EXTERNAL_WAIT,
})
VALIDATION_FAILURE_KINDS = HOST_VALIDATION_FAILURE_KINDS | {invocation.INVALID_RESULT_JSON}
FORMAT_FAILURE_KINDS = RESPONSE_FAILURE_KINDS | {invocation.INVALID_RESULT_JSON}
VALID_CANDIDATE_DISPOSITIONS = frozenset({"advance_incumbent", "discard_to_incumbent", "diagnostic_only"})
_MAX_TRIAL_JSON_BYTES = 32_768
_MAX_FALSIFIED_CONSTRAINT_BYTES = 2048


def retryable_response(run: dict, leaf: dict, failure: dict) -> bool:
    """Only retry format errors, never policy, delivery, identity or measurement failures."""
    if not graph_contracts.is_readonly_agent(leaf):
        return False
    kind = failure.get("failure_kind")
    reason = (failure.get("failure_diagnostic") or {}).get("reason")
    if kind in (INVALID_RESPONSE_JSON, invocation.INVALID_RESULT_JSON):
        return reason == "invalid_json"
    if kind == evidence_report.INVALID_EVIDENCE_REPORT and evidence_report.is_evidence_report_leaf(leaf):
        return reason in (
            "invalid_json", "missing_or_empty", "markdown_fence", "expected_four_fields", "expected_nonempty_string",
            "expected_fragment_or_empty_string", "expected_list", "expected_nonempty_list",
            "expected_four_nonempty_strings", "expected_nonempty_strings",
            "exceeds_max_items", "invalid_kpi", "invalid_chart", "invalid_chart_item",
            "invalid_chart_kind", "invalid_tone", "expected_finite_number",
            "expected_nonnegative_number", "expected_positive_total",
        )
    if kind == INVALID_TRIAL_FEEDBACK and (slots := trial_slots(run)) and leaf["path"] == slots.reviewer:
        return reason in (
            "invalid_json", "missing_or_empty", "not_a_json_object", "invalid_fields", "invalid_type",
            "invalid_item_type", "invalid_value", "exceeds_max_chars",
            "diagnostic_only_requires_unchanged_commit", "invalid_measurement_ref",
        )
    return False


def response_json_mode(run: dict, leaf: dict) -> ResponseJSONMode | None:
    """Resolve the inner response contract from admission for both dispatch and replay."""
    if not graph_contracts.is_readonly_agent(leaf):
        return None
    if findings.is_engineering_review_leaf(leaf):
        return "review"
    path = leaf["path"]
    if path == run["config"].get("loop", {}).get("feedback_node") or benchmark.measurement_producers(run, path):
        return "required"
    return "detect"


def response_json_failure(document: dict, mode: ResponseJSONMode | None) -> dict | None:
    """Repair syntax only. Leave non-JSON reviews to the existing contract decision card."""
    if mode is None:
        return None
    text = response_text(document)
    if not text or (mode == "review" and not text.lstrip().startswith(("{", "["))):
        return None
    # A free-form answer can start with a reference, date, progress count or log prefix.
    if mode == "detect" and not re.match(r'\s*(?:\{\s*"|\[\s*["{])', text):
        return None
    try:
        parse_json(text, "Agent response", bounded=True, finite=True)
    except json.JSONDecodeError as error:
        if mode == "detect" and error.msg == "Extra data":
            return None
        diagnostic = {"field": "artifacts.response", "reason": "invalid_json", "line": error.lineno, "column": error.colno}
        return {"failure_kind": INVALID_RESPONSE_JSON, "error": "Invalid JSON in artifacts.response", "diagnostic": diagnostic}
    except (ValueError, RecursionError):
        # Duplicate keys, resource limits and nonfinite values are not syntax repairs.
        pass
    return None


class InvalidTrialFeedbackError(ValueError):
    """Typed validation error for malformed or mismatched optimization trial review feedback."""

    def __init__(
        self, message: str, *, field: str, reason: str, limit: int | None = None, actual: int | None = None,
        location: tuple[int, int] | None = None,
    ) -> None:
        super().__init__(message)
        self.field = field
        self.reason = reason
        self.limit = limit
        self.actual = actual
        self.location = location

    def diagnostic(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"field": self.field, "reason": self.reason}
        if self.limit is not None:
            payload["limit"] = self.limit
        if self.actual is not None:
            payload["actual"] = self.actual
        if self.location:
            payload.update(line=self.location[0], column=self.location[1])
        return payload


def trial_payload(document: dict, *, limit: int = _MAX_TRIAL_JSON_BYTES) -> dict:
    """Return ordinary prose as no claims and uncheckable structured evidence as incomplete."""
    text = response_text(document)
    if not text or not text.lstrip().startswith(("{", "[")):
        return {}
    try:
        if len(text.encode()) <= limit:
            payload = parse_json(text, "Experiment response", bounded=True, finite=True)
            if isinstance(payload, dict):
                # Reject escaped lone surrogates before copying any strings into durable state.
                json.dumps(payload, ensure_ascii=False).encode()
                return payload
    except json.JSONDecodeError:
        if re.match(r"\s*\[[A-Za-z][\w.-]*\](?:\s|$)", text):
            return {}  # Bracketed log prefixes such as "[OK] fixed" are plain text.
    except (ValueError, RecursionError):
        pass
    return {"evidence_incomplete": True}


def _trial_review_payload(document: dict) -> dict:
    text = response_text(document)
    if not isinstance(text, str) or not text.strip():
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: artifacts.response must contain one compact JSON object",
            field="artifacts.response",
            reason="missing_or_empty",
        )
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: artifacts.response is not valid UTF-8",
            field="artifacts.response",
            reason="invalid_utf8",
        ) from error
    if len(encoded) > _MAX_TRIAL_JSON_BYTES:
        raise InvalidTrialFeedbackError(
            f"Invalid trial feedback: artifacts.response exceeds {_MAX_TRIAL_JSON_BYTES} bytes (got {len(encoded)})",
            field="artifacts.response",
            reason="exceeds_max_bytes",
            limit=_MAX_TRIAL_JSON_BYTES,
            actual=len(encoded),
        )
    try:
        payload = parse_json(text, "Experiment response", bounded=True, finite=True)
    except (ValueError, RecursionError) as error:
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: artifacts.response is not valid compact JSON",
            field="artifacts.response",
            reason="invalid_json",
            location=(error.lineno, error.colno) if isinstance(error, json.JSONDecodeError) else None,
        ) from None
    if not isinstance(payload, dict):
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: artifacts.response must decode to a JSON object",
            field="artifacts.response",
            reason="not_a_json_object",
        )
    try:
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except (UnicodeEncodeError, TypeError, ValueError) as error:
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: artifacts.response contains non-UTF-8 or unencodable characters",
            field="artifacts.response",
            reason="invalid_utf8",
        ) from error
    return payload


def validate_trial_review_document(
    document: dict[str, Any],
    *,
    expected_candidate: str | None = None,
    expected_comparator: str | None = None,
    allow_checklist: bool = False,
) -> dict[str, Any]:
    """Validate the independent measurement review against the captured commits."""
    _, verdict, _ = extract_structured_fields(document, "reviewer")
    if verdict not in ("approve", "request-changes"):
        raise InvalidTrialFeedbackError(
            f"Invalid trial review decision: expected 'approve' or 'request-changes', got {verdict!r}",
            field="decision",
            reason="invalid_verdict",
        )
    payload = _trial_review_payload(document)
    disposition = payload.get("candidate_disposition")
    if not isinstance(disposition, str) or disposition not in VALID_CANDIDATE_DISPOSITIONS:
        raise InvalidTrialFeedbackError(
            f"Invalid trial feedback: candidate_disposition must be one of "
            f"{sorted(VALID_CANDIDATE_DISPOSITIONS)}, got {disposition!r}",
            field="candidate_disposition",
            reason="invalid_value",
        )
    required = {"candidate_disposition", "measurement_ref", "measured_delta_summary", "falsified_constraints"}
    extensions = {"assumption_challenge", "salvageable_candidate"}
    allowed_fields = required | extensions | ({"checklist_results"} if allow_checklist else set())
    if not required <= payload.keys() <= allowed_fields:
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: supply only the trial response fields and optional challenge",
            field="artifacts.response", reason="invalid_fields",
        )
    ref = payload["measurement_ref"]
    if not sha256(ref) and (ref is not None or disposition == "advance_incumbent"):
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: measurement_ref must reference a host measurement for advancement",
            field="measurement_ref", reason="invalid_measurement_ref",
        )
    measured_candidate, comparator_commit = expected_candidate, expected_comparator
    if not git_oid(measured_candidate) or not git_oid(comparator_commit):
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: host lacks captured candidate or opening incumbent",
            field="candidate_disposition", reason="missing_host_identities",
        )
    if disposition == "diagnostic_only" and measured_candidate != comparator_commit:
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: candidate_disposition='diagnostic_only' requires measured_candidate == comparator_commit",
            field="candidate_disposition",
            reason="diagnostic_only_requires_unchanged_commit",
        )
    delta = payload.get("measured_delta_summary")
    if not isinstance(delta, str):
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: measured_delta_summary must be a string",
            field="measured_delta_summary",
            reason="invalid_type",
        )
    if len(delta) > MAX_MEASURED_DELTA_SUMMARY_CHARS:
        raise InvalidTrialFeedbackError(
            f"Invalid trial feedback: measured_delta_summary exceeds {MAX_MEASURED_DELTA_SUMMARY_CHARS} "
            f"characters (got {len(delta)})",
            field="measured_delta_summary",
            reason="exceeds_max_chars",
            limit=MAX_MEASURED_DELTA_SUMMARY_CHARS,
            actual=len(delta),
        )
    constraints = payload.get("falsified_constraints")
    if not isinstance(constraints, list):
        raise InvalidTrialFeedbackError(
            "Invalid trial feedback: falsified_constraints must be a JSON array",
            field="falsified_constraints",
            reason="invalid_type",
        )
    for item in constraints:
        if not isinstance(item, str | dict):
            raise InvalidTrialFeedbackError(
                "Invalid trial feedback: each falsified_constraints entry must be a string or object",
                field="falsified_constraints",
                reason="invalid_item_type",
            )
        item_bytes = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
        if item_bytes > _MAX_FALSIFIED_CONSTRAINT_BYTES:
            raise InvalidTrialFeedbackError(
                f"Invalid trial feedback: falsified_constraints entry exceeds {_MAX_FALSIFIED_CONSTRAINT_BYTES} "
                f"bytes (got {item_bytes})",
                field="falsified_constraints",
                reason="item_exceeds_max_bytes",
                limit=_MAX_FALSIFIED_CONSTRAINT_BYTES,
                actual=item_bytes,
            )
    trial = {
        **_response_exclusion(document, payload),
        "candidate_disposition": disposition,
        "measured_candidate": measured_candidate,
        "comparator_commit": comparator_commit,
        "measured_delta_summary": delta,
        "falsified_constraints": constraints,
    }
    trial["measurement_ref"] = ref
    trial.update({key: payload[key] for key in extensions if key in payload})
    return trial


def expected_trial_review_commits(run: dict, leaf: dict) -> tuple[bool, str | None, str | None]:
    if not (slots := trial_slots(run)) or leaf["path"] != slots.reviewer:
        return False, None, None
    receipt = run["node_states"][slots.writer].get("workspace_receipt") or {}
    return True, receipt.get("round_end_head"), receipt.get("round_start_head") or run.get("working_incumbent_head")


def host_verification_policy(run: dict, leaf: dict, dispatch: dict) -> RunVerificationPolicy:
    number = dispatch["round"]
    view = next(({**run, **row} for row in run.get("round_history", ()) if row["round"] == number), run)
    reviewing, candidate, comparator = expected_trial_review_commits(view, leaf)
    report = evidence_report.is_evidence_report_leaf(leaf)
    if report and type(dispatch.get("public_audience")) is not bool:
        raise ValueError("Missing original report audience")
    return RunVerificationPolicy(
        mode=effective_leaf_mode(run["config"], leaf["path"], run=run),
        response_json_mode=response_json_mode(run, leaf),
        mcp_identity=mcp_identity(run["run_id"], leaf["path"], number, dispatch.get("grant_sha256")),
        trial_review=reviewing,
        evidence_report=report, public_audience=report and dispatch["public_audience"],
        expected_trial_candidate=candidate, expected_trial_comparator=comparator,
        has_acceptance_checklist=bool(_projections.leaf_acceptance_checklist(run, leaf)),
        allow_external_wait=ws_identity.workspace_authorized(run["config"], leaf),
    )


def verify_report_audience(supplied: dict, policy: RunVerificationPolicy) -> None:
    """A dispatch flag cannot change the audience of its authenticated input."""
    if not isinstance(supplied.get("task"), str):
        raise ValueError("Missing frozen report task")
    public = evidence_report.public_audience_from_input(supplied["task"], supplied.get("leaf_envelope"), trusted_envelope=True)
    if public is not policy.public_audience:
        raise ValueError("Report audience differs from the frozen input")


def _verify_rejection_delivery(state: State | None, record: dict, policy: RunVerificationPolicy) -> None:
    if policy.mode == "task-mcp":
        if state is None or not policy.mcp_identity or not (record.get("task_mcp") or {}).get("native"):
            raise ValueError("Missing original response reservation")
        run_delivery.verify_rejected_task_mcp_delivery(
            state, record["project"], record["id"], input_digest=record["input_digest"], **policy.mcp_identity,
        )


def _response_rejection(state: State | None, record: dict, result: dict, policy: RunVerificationPolicy) -> tuple[str, dict]:
    _verify_rejection_delivery(state, record, policy)
    if record["failure_kind"] == INVALID_RESPONSE_JSON:
        failure = response_json_failure(result["document"], policy.response_json_mode)
        if policy.allow_external_wait or policy.trial_review or policy.evidence_report or not failure:
            raise ValueError("Missing original malformed JSON response")
        return failure["error"], failure["diagnostic"]
    if record["failure_kind"] == evidence_report.INVALID_EVIDENCE_REPORT:
        if not policy.evidence_report:
            raise ValueError("Missing original report contract")
        try:
            evidence_report.validate_evidence_report_document(result["document"], public_audience=policy.public_audience)
        except evidence_report.InvalidEvidenceReportError as error:
            return str(error), error.diagnostic()
        raise ValueError("Valid evidence report contradicts recorded failure")
    if not policy.trial_review or not policy.expected_trial_candidate or not policy.expected_trial_comparator:
        raise ValueError("Missing original trial review identities")
    try:
        validate_trial_review_document(
            result["document"],
            expected_candidate=policy.expected_trial_candidate,
            expected_comparator=policy.expected_trial_comparator,
            allow_checklist=policy.has_acceptance_checklist,
        )
    except InvalidTrialFeedbackError as error:
        return str(error), error.diagnostic()
    raise ValueError("Valid trial feedback contradicts recorded failure")


def _verify_rejected_result(state: State | None, observed: dict, policy: RunVerificationPolicy | None) -> None:
    """Replay a native final-answer syntax error without crediting a successful provider result."""
    record, timing = observed["run"], observed.get("stage_timing") or {}
    supplied = observed.get("input") or {}
    stage = (timing.get("stages") or {}).get("structured_result") or {}
    if (state is None or policy is None or policy.mode not in ("text-only", "task-mcp") or policy.allow_external_wait
            or not isinstance(record.get("policy"), dict) or not matches_policy(record, policy)
            or record.get("status") != "failed" or record.get("returncode") != 0 or record.get("result_sha256")
            or "host_validation" in record or record.get("subtree_cleanup") == "unconfirmed"
            or not timing.get("available") or timing.get("state") != "available" or timing.get("status") != "failed"
            or timing.get("returncode") != 0 or timing.get("mode") != policy.mode
            or timing.get("backend") != (record.get("binding") or {}).get("tool")
            or not timing.get("sha256") or timing["sha256"] != record.get("stage_timing_sha256")
            or timing.get("terminal_stage") != "invalid_structured_result" or stage.get("valid") is not False
            or stage.get("error_kind") != "MalformedResultJSON"
            or not supplied.get("available") or not (observed.get("prompt") or {}).get("available")
            or supplied.get("digest") != record.get("input_digest") or supplied.get("request") != record.get("input_request")):
        raise ValueError("Inconsistent native JSON rejection receipt")
    if policy.evidence_report:
        verify_report_audience(supplied, policy)
    raw = agent_sources.artifact(state.root / "runs" / (record["id"] + ".protocol"), "rejected-result.txt", MAX_RESULT_BYTES)
    if sha256_bytes(raw) != record.get("rejected_result_sha256"):
        raise ValueError("Rejected Agent result digest mismatch")
    try:
        json.loads(raw.decode())
    except json.JSONDecodeError as error:
        if (record.get("error") != f"Invalid structured agent result: {error}"
                or record.get("failure_diagnostic") != invocation.result_json_diagnostic(error)):
            raise ValueError("Native JSON diagnostic differs from the original rejection") from None
    else:
        raise ValueError("Valid JSON contradicts the original rejection")
    _verify_rejection_delivery(state, record, policy)


def verify_host_validation_receipt(
    state: State | None, observed: dict, policy: RunVerificationPolicy | None,
) -> str | None:
    """Reproduce a host rejection from the completed provider result or original scoped audit."""
    record = observed["run"]
    timing = observed.get("stage_timing") or {}
    kind = record.get("failure_kind")
    host = record.get("host_validation")
    if kind == invocation.INVALID_RESULT_JSON:
        _verify_rejected_result(state, observed, policy)
        return kind
    if "host_validation" not in record and kind not in HOST_VALIDATION_FAILURE_KINDS and timing.get("status") != "succeeded":
        return None
    result = observed.get("result") or {}
    if (
        record.get("status") != "failed" or not isinstance(host, dict)
        or kind not in HOST_VALIDATION_FAILURE_KINDS or policy is None
        or not matches_policy(record, policy)
        or not timing.get("available") or timing.get("state") != "available" or timing.get("status") != "succeeded"
        or not timing.get("sha256") or timing["sha256"] != record.get("stage_timing_sha256")
        or not result.get("available") or not isinstance(result.get("document"), dict)
        or not result.get("sha256") or result["sha256"] != record.get("result_sha256")
        or not (observed.get("input") or {}).get("available") or not (observed.get("prompt") or {}).get("available")
    ):
        raise ValueError("Inconsistent host-validation failure receipt")
    if policy.evidence_report:
        verify_report_audience(observed["input"], policy)
    if kind in RESPONSE_FAILURE_KINDS:
        message, diagnostic = _response_rejection(state, record, result, policy)
    elif kind == external_ops.INVALID_EXTERNAL_WAIT:
        message, diagnostic = external_ops.verify_agent_external_wait_rejection(result["document"], allow_external_wait=policy.allow_external_wait)
    else:
        if state is None or not policy.mcp_identity or policy.mode != "task-mcp":
            raise ValueError("Missing read-only Task MCP reservation")
        artifacts = (observed["input"].get("leaf_envelope") or {}).get("workspace_artifacts")
        receipt = run_delivery.verify_task_mcp_incomplete_delivery_receipt(
            state, record["project"], record["id"], input_digest=record["input_digest"], **policy.mcp_identity,
            verify_external=lambda delivery: validate_review_delivery(
                result["document"], record["role"], policy, {**delivery, "workspace_artifacts": artifacts}))
        message, diagnostic = receipt["error"], {"missing_resources": receipt["missing_resources"]}
    expected_host = {"status": "failed", "provider_status": "succeeded", "failure_kind": kind, "error": message, "diagnostic": diagnostic}
    if record.get("error") != message or record.get("failure_diagnostic") != diagnostic or host != expected_host:
        raise ValueError("Host-validation failure differs from original result or audit")
    return kind


def _response_exclusion(document: dict, payload: dict) -> dict:
    result = {**evidence_exclusion(document), **evidence_exclusion(payload)}
    if isinstance(measurement := payload.get("measurement"), dict):
        result.update(evidence_exclusion(measurement))
    return result


ENVIRONMENT_INCIDENT_KINDS = frozenset({
    "missing_file", "credential_error", "tool_error", "environment_error", "harness_bug", "other",
})
MAX_ENVIRONMENT_INCIDENTS = 16


def normalize_environment_incidents(raw: object) -> list[dict[str, Any]]:
    """Bound optional unattended environment/harness incident reports (no authority effect)."""
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in raw:
        if len(cleaned) >= MAX_ENVIRONMENT_INCIDENTS:
            break
        if not isinstance(item, dict):
            continue
        summary_raw = item.get("summary")
        if not isinstance(summary_raw, str):
            continue
        summary = " ".join(summary_raw.split())[:512]
        if not summary:
            continue
        raw_kind = item.get("kind")
        kind = raw_kind if isinstance(raw_kind, str) and raw_kind in ENVIRONMENT_INCIDENT_KINDS else "other"
        raw_surface = item.get("surface")
        surface = " ".join(raw_surface.split())[:64] if isinstance(raw_surface, str) else ""
        cleaned.append({
            "kind": kind,
            "surface": surface,
            "summary": summary,
            "blocking": bool(item.get("blocking", False)),
        })
    return cleaned


def trial_observations(document: dict) -> dict:
    payload = trial_payload(document, limit=MAX_RESULT_BYTES)
    result = _response_exclusion(document, payload)
    for key in ("measure_request", "assumption_challenge", "salvageable_candidate"):
        if key in payload:
            result[key] = payload[key]
    observations = payload.get("advisory_observations")
    if isinstance(observations, list):
        result["advisory_observations"] = [v[:256] for v in observations[:2] if isinstance(v, str)]
    incidents = normalize_environment_incidents(payload.get("environment_incidents"))
    if incidents:
        result["environment_incidents"] = incidents
    return result


def validate_review_delivery(result: dict, role: str, policy: DispatchTicket | RunVerificationPolicy, delivery: dict) -> None:
    trial = validate_trial_review_document(
        result,
        expected_candidate=policy.expected_trial_candidate,
        expected_comparator=policy.expected_trial_comparator,
        allow_checklist=policy.has_acceptance_checklist,
    ) if policy.trial_review else None
    if delivery:
        verify_workspace_artifact_reads(delivery, delivery["workspace_artifacts"], role=role,
            verdict=extract_dict_fields(result)[1], trial=trial)


class _ReadRequirements(TypedDict, total=False):
    require_repo_view: bool
    repo_view_granted: bool | None
    trial: dict | None


def verify_workspace_artifact_reads(
    verified_mcp: dict | None, workspace_artifacts: list[dict] | None, *, role: str, verdict: str | None,
    **requirements: Unpack[_ReadRequirements],
) -> None:
    """Bind approvals and actionable experiment findings to the original workspace reads."""
    trial = requirements.get("trial")
    require_repo_view = requirements.get("require_repo_view", False)
    actionable = trial and (
        trial.get("candidate_disposition") == "advance_incumbent"
        or trial.get("falsified_constraints") or trial.get("measured_delta_summary")
    )
    if not (actionable or (role == "reviewer" and verdict == "approve")):
        return
    subject = ("Reviewer reported experiment findings" if actionable else
               "Reviewer approved")
    if actionable and not workspace_artifacts:
        raise ValueError("Experiment claims require a verified workspace read receipt")
    if (workspace_artifacts or require_repo_view) and verified_mcp is None:
        raise ValueError(f"{subject} without a verified task-mcp receipt")
    if require_repo_view and requirements.get("repo_view_granted") is not True:
        raise ValueError(f"{subject} without an available read-only candidate repo/ snapshot")
    reads = (verified_mcp or {}).get("external_reads", {})
    if not isinstance(reads, dict):
        raise ValueError("Invalid external read receipts")
    for item in workspace_artifacts or ():
        require_external_read(reads.get(item["uri"]), item, subject)


def _verify_leaf_provenance(
    run_dir: Path,
    run: dict[str, Any],
    path: str,
    binding: dict[str, Any],
    dispatch_round: int,
    *,
    replaced_review: bool = False,
) -> dict:
    verify = _provenance.replaced_review_provenance if replaced_review else _provenance.build_leaf_provenance_entry
    try:
        return verify(
            run_dir, run, path, _provenance.binding_identity(binding), target_round=dispatch_round,
        )
    except (OSError, ValueError) as error:
        raise ReceiptVerificationError(path, str(error)) from error


def _leaf_result(state: State, node: dict, leaf: dict) -> tuple[int, dict, str, str | None]:
    path, run_id = leaf["path"], node["last_run_id"]
    try:
        size, document = _result_document(state, run_id, node["output_sha256"], path)
    except ReceiptVerificationError:
        raise
    except (ValueError, RecursionError, FileNotFoundError) as error:
        raise ReceiptVerificationError(path, f"original Agent receipt could not be verified: {error}") from error
    summary, verdict, _ = extract_structured_fields(document, leaf["role"])
    if node.get("verdict") != verdict:
        raise ReceiptVerificationError(path, f"recorded verdict {node.get('verdict')!r} differs from on-disk result verdict {verdict!r}")
    return size, document, summary, verdict


def _verified_response(run: dict, leaf: dict, document: dict, task: bytes, envelope: dict) -> dict | None:
    """Recheck host contracts before exposing any actionable trial claims."""
    reviewing, candidate, comparator = expected_trial_review_commits(run, leaf)
    try:
        if evidence_report.is_evidence_report_leaf(leaf):
            public = evidence_report.public_audience_from_input(task, envelope, trusted_envelope=True)
            evidence_report.validate_evidence_report_document(document, public_audience=public)
        if reviewing:
            return validate_trial_review_document(
                document,
                expected_candidate=candidate,
                expected_comparator=comparator,
                allow_checklist=bool(_projections.leaf_acceptance_checklist(run, leaf)),
            )
        return None
    except (InvalidTrialFeedbackError, evidence_report.InvalidEvidenceReportError) as error:
        raise ReceiptVerificationError(leaf["path"], str(error)) from error


def _bind_review(run: dict, leaf: dict, receipt: dict, response: str | None, provenance: dict) -> None:
    path, verdict = receipt["node"], receipt["verdict"]
    checklist = _projections.leaf_acceptance_checklist(run, leaf)
    receipt.update(findings.contract_fields(run, path, response, verdict, acceptance_checklist=checklist))
    if (response and verdict and findings.engineering_leaf(run, path) and not receipt.get("review_contract_gap")
            and (packet := run["initial_context"].get("review_packet"))):
        observation = ledger.observation(response, {
            "source_digest": packet["packet_sha256"], "manifest_digest": run["manifest_digest"],
            "reviewer_instance": path, "run_id": receipt["agent_run_id"], "result_sha256": receipt["result_sha256"],
        }, verdict, allowed_axes=findings.leaf_axes(run, path))
        observation["effort"] = provenance["effective_effort"]
        observation["provenance"] = _provenance.review_route(run, provenance)
        try:
            check_review_entry(observation)
        except ValueError:
            receipt.update(review_contract_gap=True, review_contract_diagnostic={"kind": "ledger_entry_invalid"})
        else:
            receipt["review_observation"] = observation


def _receipt_control(state: State, original: dict, supplied: dict) -> Path:
    # Absolute receipts bind to the control directory that issued them.
    if Path(original.get("inventory_root") or "").is_absolute():
        return Path(original.get("input_path") or supplied["path"]).parent.parent
    return state.root


def verify_agent_leaf(state: State, run: dict, leaf: dict, *, replaced_review: bool = False) -> VerifiedLeafReceipt:
    path = leaf["path"]
    if "capability" in leaf:
        raise ReceiptVerificationError(path, "declares a tool capability where an Agent receipt is required")
    node = completed_node(run, path)
    run_id = node["last_run_id"]
    size, document, summary, verdict = _leaf_result(state, node, leaf)
    observed = _inspect_original(state, run["project"], run_id, path)
    supplied = _verified_input(observed, run, leaf, node)
    _verify_provenance(observed["run"], run, path)
    control = _receipt_control(state, observed["run"], supplied)
    run_dir = control / "autopilot" / "runs" / run["run_id"]
    _verify_backend_evidence(state, observed, (run_id, path))
    dispatch_round, task = read_bound_leaf_task(supplied, run, leaf, node.get("completed_round"), run_dir)
    scope = {}
    envelope = supplied.get("leaf_envelope") or {}
    trial = _verified_response(run, leaf, document, task, envelope)
    spilled_upstream = envelope.get("spilled_upstream")
    workspace_artifacts = envelope.get("workspace_artifacts")
    if "grant_sha256" in node or requires_mcp_receipt(run, leaf) or spilled_upstream or workspace_artifacts:
        _verify_spilled_upstream_sources(state, path, spilled_upstream)
        try:
            external, repo = _views.leaf_read_grants(
                run_dir,
                run,
                leaf,
                extra_grants=(spilled_upstream, workspace_artifacts),
                attempt_run_id=run_id,
                verify=bool(spilled_upstream or workspace_artifacts),
            )
        except (OSError, ValueError) as error:
            raise ReceiptVerificationError(path, str(error)) from error
        expected_rv_sha = envelope.get("required_repo_view_sha256")
        if expected_rv_sha is not None and (not isinstance(repo, dict) or repo.get("materialization_sha256") != expected_rv_sha):
            raise ReceiptVerificationError(path, "fact_rich_narrative_blind repository view differs from frozen envelope digest")
        grant = run_delivery.task_mcp_grant_digest(external_artifacts=external, repo_view=repo)
        if grant != node.get("grant_sha256"):
            raise ReceiptVerificationError(path, "Task MCP grant differs from the reservation")
        try:
            verified = run_delivery.verify_task_mcp_receipt(state, run["project"], run_id, input_digest=supplied["digest"],
                parent_run_id=run["run_id"], instance=path, dispatch_round=dispatch_round, grant_sha256=grant)
            verify_workspace_artifact_reads(
                verified,
                workspace_artifacts,
                role=leaf["role"],
                verdict=verdict,
                require_repo_view=requires_repo_view(run, leaf),
                repo_view_granted=repo is not None,
                trial=trial,
            )
        except (OSError, ValueError) as error:
            raise ReceiptVerificationError(path, str(error)) from error
        scope = {key: verified[key] for key in ("grant_sha256", "scope_sha256")}
        if path == run["admission"].get("stop_on", {}).get("producer"):
            scope["observed_uris"] = verified["observed_uris"]
        if reads := verified["coverage"].get("optional_references_read"):
            scope["optional_references_read"] = reads
    binding = observed["run"].get("binding") or {}
    provenance = _verify_leaf_provenance(run_dir, run, path, binding, dispatch_round, replaced_review=replaced_review)
    if any(key not in observed["run"] or observed["run"][key] != provenance[key]
           for key in ("requested_effort", "effective_effort")):
        raise ReceiptVerificationError(path, "Native effort differs from the admitted leaf binding")
    receipt = {
        "node": path, "short_node": leaf["short_path"], "role": leaf["role"], "agent_ref": dict(leaf["ref"]),
        "agent_run_id": run_id, "input_digest": supplied["digest"], "prompt_sha256": observed["prompt"]["sha256"],
        "result_sha256": observed["result"]["sha256"], "result_bytes": size, "result_relpath": f"runs/{run_id}/result.json",
        "backend": binding.get("tool"), "model": binding.get("model"), "verdict": verdict, "summary": summary or "(completed)",
        "requested_effort": provenance["requested_effort"], "effective_effort": provenance["effective_effort"],
        "verified": True, **scope,
    }
    if evidence_report.is_evidence_report_leaf(leaf):
        if observed["run"].get("trusted_report_envelope") is not True:
            raise ReceiptVerificationError(path, "report was not bound to the host projection")
        receipt.update(evidence_report.provenance(observed["result"]))
    _bind_review(run, leaf, receipt, response_text(document), provenance)
    if path == tiering.TRIAGE_LEAF and findings.triaged(run["workflow"]):
        locations = findings.triage_locations(receipt.get("review_observation", {}))
        if locations:
            try:
                grounded = _views.has_packet_line(run_dir, run, leaf, locations)
                if not grounded and "repo_view" in run["initial_context"] and "scope_sha256" in scope:
                    source = state.root / "runs" / f"{run_id}.scope.json"
                    with ResourceView.load(source, scope["scope_sha256"]) as view:
                        grounded = any(view.has_repo_line(file, line) for file, line in locations)
            except (OSError, ValueError) as error:
                raise ReceiptVerificationError(path, str(error)) from error
            receipt["triage_grounded"] = grounded
    if trial is not None:
        receipt["trial"] = trial
    elif (slots := trial_slots(run)) and path == slots.writer:
        receipt.update(trial_observations(document))
    observation = {k: observed[k] for k in ("run", "input", "telemetry") if k in observed}
    return VerifiedLeafReceipt(receipt, document, supplied, task, dispatch_round, observation)


def benchmark_response(original: VerifiedLeafReceipt) -> dict:
    text = response_text(original.document)
    if not isinstance(text, str) or len(text.encode()) > 32_768:
        raise ValueError("Benchmark requires a bounded structured response")
    return decode_record(text.encode())


def verify_benchmark_successor(state, run, previous):
    """Authenticate both selections again before preparing or reconciling their successor."""
    number = previous["round"]
    history = run["round_history"][number - 1]
    # STOP can carry a compact projection until the sent Job has been cancelled.
    if "storage" in history:
        directory = state.root / "autopilot" / "runs" / run["run_id"]
        history = load_round_history_entry(directory, history)
    prior = {**run, "round": number, "node_states": history["node_states"]}
    _, design, review = benchmark.run_slots(run)
    for leaf in (design, review):
        original = verify_agent_leaf(state, prior, leaf)
        if (original.dispatch_round != number or original.receipt["result_sha256"] != previous["sources"][leaf["path"]]
                or benchmark_response(original).get("candidate") != previous["next_candidate"]
                or (leaf is review and original.receipt["verdict"] != "approve")):
            raise ReceiptVerificationError(
                leaf["path"],
                "Benchmark successor differs from its original design or required review",
            )
