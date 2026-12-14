"""Read original Agent receipts and derive verdicts bound to the frozen leaf input."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.agents import runs as agent_runs
from ergora.agents.mcp import INCOMPLETE_EVIDENCE_DELIVERY, require_external_read
from ergora.autopilot import _evidence, _projections, _provenance, _store, _workspace, benchmark, profiles
from ergora.autopilot._rounds import load_round_history_entry
from ergora.autopilot._types import (
    APPROVE_TOKENS,
    MAX_RESPONSE_EXCERPT_CHARS,
    MAX_SUMMARY_CHARS,
    REQUEST_CHANGES_TOKENS,
    DispatchTicket,
    RunVerificationPolicy,
)
from ergora.definitions import workflows as workflow_definitions
from ergora.development.review import findings, ledger
from ergora.evidence import agent_sources
from ergora.storage.assets import decode_record, parse_json, read_regular_bytes
from ergora.storage.state import State

_AGENT_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_MAX_RESULT_BYTES = 8_388_608
_MCP_MODES = frozenset({"task-mcp", "workspace-task-mcp"})


class ReceiptVerificationError(ValueError):
    """A completed leaf lacks its matching original receipt."""

    def __init__(self, leaf_path: str, reason: str) -> None:
        self.leaf_path = leaf_path
        self.reason = reason
        super().__init__(f"Leaf {leaf_path} {reason}")


@dataclass(frozen=True)
class VerifiedLeafReceipt:
    receipt: dict[str, Any]
    document: dict[str, Any]
    supplied_input: dict[str, Any]
    task: bytes
    dispatch_round: int


def response_text(document: dict[str, Any]) -> str | None:
    artifacts = document.get("artifacts")
    response = artifacts.get("response") if isinstance(artifacts, dict) else None
    return response if isinstance(response, str) and response.strip() not in ("", "null") else None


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
            for k in ("summary", "response", "message", "conclusion", "report")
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


def effective_leaf_mode(config: dict[str, Any], leaf_path: str, *, run: dict[str, Any] | None = None) -> str:
    """Return the explicit mode for this instance, inheriting the run mode when omitted."""
    if _projections.is_blind_proposer_leaf(config, leaf_path, run=run):
        return "text-only"
    override = config.get("routing", {}).get("node_overrides", {}).get(leaf_path)
    if isinstance(override, dict) and isinstance(override.get("mode"), str):
        return override["mode"]
    return str(config["mode"])


def uses_scoped_rendering(run: dict) -> bool:
    return workflow_definitions.uses_scoped_rendering(run.get("render_policy"))


def requires_mcp_receipt(run: dict, leaf: dict) -> bool:
    if "capability" in leaf or effective_leaf_mode(run["config"], leaf["path"], run=run) not in _MCP_MODES:
        return False
    context = run["initial_context"]
    return ("owner_clock" in run or bool(_store.spilled_context(context, leaf))
            or leaf["path"] in (run.get("admission") or {}).get("mandatory_skill_attachments", ())
            or context.get("review_packet", {}).get("inventory_sha256") is not None
            or bool(_store.spilled_evidence(context)) or bool(scoped_evidence(run, leaf["path"]))
            or ("repo_view" in context and "workspace" in leaf["permissions"]["read"])
            or requires_candidate_repo_view(run, leaf))


_MAX_WORKFLOW_DEFAULT_LEAF_TIMEOUT = profiles.OPTIMIZATION_LEAF_TIMEOUT_SECONDS


def _leaf_extended_default_timeout(
    run: dict[str, Any], leaf: dict[str, Any], *, dispatch_budget: dict[str, Any] | None = None,
) -> int | None:
    budget = _effective_budget_for_leaf(run, leaf, dispatch_budget=dispatch_budget)
    effective_wall = budget.get("wall_seconds")
    if type(effective_wall) is not int or effective_wall <= 3600:
        return None
    path = leaf.get("path")
    if not isinstance(path, str) or not path:
        return None
    if "leaf_timeout_seconds" in profiles.explicit_leaf_timeouts(run["config"], path):
        return None
    admission = run.get("admission")
    resolved = admission.get("resolved_timeouts") if isinstance(admission, dict) else None
    if not isinstance(resolved, dict):
        return None
    policy = resolved.get(path)
    entry = policy.get("leaf_timeout_seconds") if isinstance(policy, dict) else None
    if not isinstance(entry, dict):
        return None
    value, source = entry.get("value"), entry.get("source")
    cap = min(effective_wall, _MAX_WORKFLOW_DEFAULT_LEAF_TIMEOUT)
    valid_sources = {
        f"workflow_defaults[{ancestor!r}].leaf_timeout_seconds"
        for ancestor in profiles.leaf_lineage(path)
    }
    if type(value) is int and 3600 < value <= cap and isinstance(source, str) and source in valid_sources:
        return value
    return None


def _effective_budget_for_leaf(
    run: dict[str, Any], leaf: dict[str, Any] | None = None, *, dispatch_budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if dispatch_budget is not None:
        return dispatch_budget
    if leaf is not None:
        node = (run.get("node_states") or {}).get(leaf["path"])
        if isinstance(node, dict) and isinstance(node.get("dispatch_budget"), dict):
            return node["dispatch_budget"]
    admission = run.get("admission")
    if isinstance(admission, dict) and isinstance(admission.get("initial_budget"), dict):
        return admission["initial_budget"]
    return run["config"]["budget"]


def extended_wall_grant(
    run: dict[str, Any], leaf: dict[str, Any] | None = None, *, dispatch_budget: dict[str, Any] | None = None,
) -> int | None:
    budget = _effective_budget_for_leaf(run, leaf, dispatch_budget=dispatch_budget)
    wall = profiles.declared_budget(budget).get("wall_seconds")
    if wall is not None and wall > 3600:
        return wall
    if leaf is not None:
        return _leaf_extended_default_timeout(run, leaf, dispatch_budget=budget)
    grants = [
        grant
        for item in run.get("leaves", ())
        if isinstance(item, dict) and (grant := _leaf_extended_default_timeout(run, item, dispatch_budget=dispatch_budget)) is not None
    ]
    return max(grants) if grants else None


def requires_leaf_envelope(
    run: dict[str, Any], leaf: dict[str, Any], *, dispatch_budget: dict[str, Any] | None = None,
) -> bool:
    return (
        "owner_clock" in run
        or requires_mcp_receipt(run, leaf)
        or extended_wall_grant(run, leaf, dispatch_budget=dispatch_budget) is not None
    )


def mcp_identity(parent: str, path: str, number: int, grant: str | None) -> dict | None:
    if grant is None:
        return None
    return {"parent_run_id": parent, "instance": path, "dispatch_round": number, "grant_sha256": grant}


@dataclass(frozen=True)
class PacketDiff:
    name: str
    sha256: str
    content: bytes
    entries: tuple[dict[str, Any], ...]

    def plan(self, route: str) -> dict:
        return {"route": route, "name": self.name, "sha256": self.sha256, "size": len(self.content),
                "entries": [entry["name"] for entry in self.entries]}

    def visible(self, run: dict, leaf: dict) -> bool:
        projection = _projections.effective_run_projection(run, leaf)
        return not projection.strip_operator_evidence and all(
            _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=projection)
            for item in ({"name": self.name}, *self.entries)
        )


def packet_diff_entries(run: dict[str, Any]) -> PacketDiff | None:
    """Locate the complete frozen review-packet diff entries in initial_context['evidence_files'], if not spilled."""
    ctx = run.get("initial_context") or {}
    meta = ctx.get("review_packet")
    if not isinstance(meta, dict):
        return None
    diff_name = meta.get("diff_name")
    diff_sha = meta.get("diff_sha256")
    diff_bytes = meta.get("diff_bytes")
    packet_sha = meta.get("packet_sha256")
    if (
        not isinstance(diff_name, str) or not diff_name
        or not isinstance(diff_sha, str) or not diff_sha
        or type(diff_bytes) is not int or diff_bytes <= 0
        or not isinstance(packet_sha, str) or len(packet_sha) < 12
    ):
        return None
    prefix = f"review-packet-{packet_sha[:12]}"
    raw_items = [item for item in ctx.get("evidence_files", ()) if isinstance(item, dict)]
    matched = [item for item in raw_items if item.get("name") == diff_name]
    if not matched:
        part_prefix = f"{prefix}-diff-part"
        matched = [
            item for item in raw_items
            if isinstance(item.get("name"), str)
            and item["name"].startswith(part_prefix)
            and item["name"].endswith(".patch")
        ]
    if not matched:
        return None
    joined = "".join(str(item.get("text", "")) for item in matched).encode("utf-8")
    if len(joined) != diff_bytes or hashlib.sha256(joined).hexdigest() != diff_sha:
        return None
    return PacketDiff(diff_name, diff_sha, joined, tuple(matched))


def inlined_packet_diff(run: dict[str, Any], leaf_path: str) -> tuple[workflow_definitions.OperatorEvidence, ...]:
    """Return the authenticated complete review-packet diff to inline for leaf_path per frozen admission plan."""
    delivery = ((run.get("admission") or {}).get("packet_diff_delivery") or {}).get(leaf_path)
    if not isinstance(delivery, dict) or delivery.get("route") != "inline":
        return ()
    if (
        not uses_scoped_rendering(run)
        or effective_leaf_mode(run["config"], leaf_path, run=run) not in _MCP_MODES
    ):
        raise ReceiptVerificationError(leaf_path, "inlined packet diff requires scoped task-mcp delivery")
    found = packet_diff_entries(run)
    if found is None:
        raise ReceiptVerificationError(leaf_path, "inlined packet diff is missing from frozen operator evidence")
    if delivery != found.plan("inline"):
        raise ReceiptVerificationError(leaf_path, "frozen packet diff delivery plan differs from packet evidence")
    leaf = next((item for item in run.get("leaves", ()) if item["path"] == leaf_path), None)
    if leaf is None or not found.visible(run, leaf):
        raise ReceiptVerificationError(leaf_path, "inlined packet diff violates leaf attachment exclusions")
    return (workflow_definitions.OperatorEvidence(found.name, found.content),)


def scoped_evidence(run: dict[str, Any], leaf_path: str) -> tuple[workflow_definitions.OperatorEvidence, ...]:
    if (
        not uses_scoped_rendering(run)
        or effective_leaf_mode(run["config"], leaf_path, run=run) not in _MCP_MODES
    ):
        return ()
    inlined = inlined_packet_diff(run, leaf_path)
    inlined_names: set[str] = set()
    if inlined:
        delivery = ((run.get("admission") or {}).get("packet_diff_delivery") or {}).get(leaf_path) or {}
        inlined_names = set(delivery.get("entries") or ())
    leaf = next((item for item in run.get("leaves", ()) if isinstance(item, dict) and item.get("path") == leaf_path), None)
    raw_items = [
        item for item in run["initial_context"].get("evidence_files", [])
        if not (isinstance(item, dict) and item.get("name") in inlined_names)
    ]
    if leaf is not None:
        projection = _projections.effective_run_projection(run, leaf)
        raw_items = [
            item for item in raw_items
            if _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=projection)
        ]
    return _evidence.task_mcp_parts(raw_items)


def verify_operator_evidence(run: dict[str, Any], request: dict[str, Any], leaf_path: str | None = None) -> None:
    target = leaf_path if leaf_path is not None else str(request.get("instance") or "")
    expected = workflow_definitions.operator_evidence_index(scoped_evidence(run, target))
    if request.get("operator_evidence", []) != expected:
        raise ReceiptVerificationError(target, "sealed operator evidence differs from the original Autopilot run")
    expected_inlined = [
        (item.name, hashlib.sha256(item.content).hexdigest(), len(item.content))
        for item in inlined_packet_diff(run, target)
    ]
    actual_inlined = [
        (entry.get("name"), entry.get("sha256"), entry.get("size"))
        for entry in request.get("inlined_evidence", ())
        if isinstance(entry, dict)
    ]
    if actual_inlined != expected_inlined:
        raise ReceiptVerificationError(target, "sealed inlined patch proof differs from the frozen delivery plan")


def task_header(
    run: dict[str, Any], leaf: dict[str, Any], dispatch_round: int, *, max_rounds: int | None = None,
) -> list[str]:
    effective_max = max_rounds if max_rounds is not None else int(_effective_budget_for_leaf(run, leaf)["max_rounds"])
    run_line = f"Autopilot Run: {run['run_id']} (round {dispatch_round}/{effective_max})"
    lines = [f"Target Leaf: {leaf['path']} (role={leaf['role']})"]
    if uses_scoped_rendering(run) and len(run["leaves"]) > 1:
        lines.append(workflow_definitions.LEAF_SCOPE_NOTE.removesuffix("\n"))
    if run.get("render_policy") == workflow_definitions.RENDER_POLICY_V3:
        lines.append(run_line)
        if _projections.has_projection_policy(run):
            lines.append(f"Projection Policy: {run['projection_policy']}")
    else:
        lines = [run_line, f"Project: {run['project']}", *lines]
    return lines


def read_bound_leaf_task(
    supplied: dict,
    run: dict,
    leaf: dict,
    dispatch_round: Any,
    run_dir: Path,
    *,
    dispatch_budget: dict[str, Any] | None = None,
) -> tuple[int, bytes]:
    """Read the authenticated task and bind its original parent, instance and dispatch round."""
    path = leaf["path"]
    request = supplied["request"]
    eff_budget = _effective_budget_for_leaf(run, leaf, dispatch_budget=dispatch_budget)
    inventory = request.get("attachment_inventory")
    if inventory is not None and (
        supplied.get("inventory_root") != str(run_dir) or inventory["manifest_sha256"] != run["manifest_digest"]
    ):
        raise ReceiptVerificationError(path, "attachment inventory differs from its original Autopilot parent")
    verify_operator_evidence(run, request, path)
    try:
        task = read_regular_bytes(
            Path(supplied["path"]) / "task.txt", max_bytes=request["max_prompt_bytes"], reject_symlink_ancestors=True,
        )
    except (FileNotFoundError, ValueError) as error:
        raise ReceiptVerificationError(path, f"original frozen task could not be read: {error}") from error
    if hashlib.sha256(task).hexdigest() != request["task_sha256"]:
        raise ReceiptVerificationError(path, "frozen task SHA-256 mismatch")
    envelope = supplied.get("leaf_envelope")
    spilled_upstream = envelope.get("spilled_upstream") if isinstance(envelope, dict) else None
    workspace_artifacts = envelope.get("workspace_artifacts") if isinstance(envelope, dict) else None
    mode = effective_leaf_mode(run["config"], path, run=run)
    if (spilled_upstream or workspace_artifacts) and mode not in _MCP_MODES:
        raise ReceiptVerificationError(path, "spilled upstream or workspace artifacts require task-mcp mode")
    expects_envelope = requires_leaf_envelope(run, leaf, dispatch_budget=eff_budget) or (
        mode in _MCP_MODES and bool(spilled_upstream or workspace_artifacts)
    )
    if expects_envelope or (envelope is not None and _workspace.workspace_authorized(run["config"], leaf)):
        if not isinstance(envelope, dict) or (
            envelope.get("parent_run_id"), envelope.get("instance"), envelope.get("dispatch_round"),
        ) != (run["run_id"], path, dispatch_round):
            raise ReceiptVerificationError(path, "frozen input differs from its original owner, instance or dispatch round")
    elif envelope is not None:
        raise ReceiptVerificationError(path, "owner-bound input requires its original owner receipts")
    elif dispatch_round is None:
        # Early receipts can identify their round in the frozen task alone.
        match = re.search(rb" \(round ([0-9]{1,9})/[0-9]+\)$", task.partition(b"\n")[0])
        dispatch_round = int(match[1]) if match else None
    if type(dispatch_round) is not int or not 1 <= dispatch_round <= run["round"]:
        raise ReceiptVerificationError(path, "has no valid original dispatch round")
    header = ("\n".join(task_header(run, leaf, dispatch_round, max_rounds=int(eff_budget["max_rounds"]))) + "\n").encode("utf-8")
    if bool(request.get("compact_sources")) != bool((run.get("admission") or {}).get("ledger_window")):
        raise ReceiptVerificationError(path, "resource rendering differs from admission")
    shared_size = request.get("shared_task_bytes")
    if (shared_size is not None) != (run.get("render_policy") == workflow_definitions.RENDER_POLICY_V3):
        raise ReceiptVerificationError(path, "frozen input differs from its original render policy")
    project_matches = shared_size is None or task.startswith(f"Project: {run['project']}\n".encode())
    if not project_matches or not task.startswith(header, shared_size or 0):
        raise ReceiptVerificationError(path, "frozen task differs from its Autopilot parent, instance or dispatch round")
    if not _projections.has_projection_policy(run) and task.startswith(
        b"Projection Policy: ", (shared_size or 0) + len(header),
    ):
        raise ReceiptVerificationError(path, "frozen task declares a projection_policy missing from run state")
    return dispatch_round, task


def _result_document(state: State, run_id: str, digest: str, path: str) -> tuple[int, dict[str, Any]]:
    try:
        raw = read_regular_bytes(
            state.root / "runs" / run_id / "result.json", max_bytes=_MAX_RESULT_BYTES, reject_symlink_ancestors=True,
        )
    except FileNotFoundError as error:
        raise ReceiptVerificationError(path, f"original result receipt is missing (result.json does not exist for {run_id})") from error
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ReceiptVerificationError(path, f"result receipt SHA-256 mismatch on disk for {run_id}")
    document = parse_json(raw.decode("utf-8"), "Original Agent result", finite=True, bounded=True)
    if not isinstance(document, dict):
        raise ReceiptVerificationError(path, "result receipt must decode to a JSON object")
    return len(raw), document


def _verified_input(observed: dict, run: dict, leaf: dict, node: dict) -> dict:
    path = leaf["path"]
    original = observed["run"]
    for name in ("input", "prompt", "result"):
        observation = observed[name]
        if not observation.get("available"):
            reason = observation.get("error", "unavailable")
            if observation.get("state") == "unknown":
                raise OSError(f"Leaf {path} original {name} could not be read: {reason}")
            raise ReceiptVerificationError(path, f"failed independent agent_runs.inspect_run verification of {name}: {reason}")
    supplied = observed["input"]
    request = supplied["request"]
    instance = next((item for item in supplied["composition"]["instances"] if item["path"] == path), {})
    if (
        original.get("id") != node["last_run_id"] or original.get("project") != run["project"]
        or original.get("status") != "succeeded" or original.get("role") != leaf["role"]
        or original.get("input_digest") != node["last_input_digest"] or supplied["digest"] != node["last_input_digest"]
        or original.get("result_sha256") != node["output_sha256"] or observed["result"]["sha256"] != node["output_sha256"]
        or request.get("instance") != path or request.get("preview_sha256") != run["preview_sha256"]
        or instance.get("kind") != "agent" or instance.get("ref") != leaf["ref"]
    ):
        raise ReceiptVerificationError(path, f"failed independent agent_runs.inspect_run verification ({node['last_run_id']})")
    return supplied


def matches_policy(run_meta: dict[str, Any], policy: RunVerificationPolicy | None) -> bool:
    if policy is None:
        return True
    observed_policy = run_meta.get("policy")
    if isinstance(observed_policy, dict):
        return policy.mode is None or observed_policy.get("mode") == policy.mode
    return True


def _verify_provenance(original: dict, run: dict, path: str, required: bool) -> None:
    required = required or "owner_clock" in run or uses_scoped_rendering(run)
    mode = effective_leaf_mode(run["config"], path, run=run)
    policy = RunVerificationPolicy(mode=mode)
    missing_policy = (required or "policy" in original) and not isinstance(original.get("policy"), dict)
    if missing_policy or not matches_policy(original, policy):
        raise ReceiptVerificationError(path, "original Agent policy differs from the admitted mode")
    revision = run.get("project_revision")
    if required or (revision is not None and "project_revision" in original):
        observed = original.get("project_revision")
        if observed != revision or (required and type(observed) is not int):
            raise ReceiptVerificationError(path, "original Agent project revision differs from admission")


def _inspect_original(state: State, project: str, run_id: str, path: str) -> dict:
    try:
        return agent_runs.inspect_run(state, project, run_id)
    except (agent_sources.RunNotFound, agent_sources.ArtifactIdentityError, FileNotFoundError) as error:
        raise ReceiptVerificationError(path, f"original Agent receipt could not be verified: {error}") from error
    except ValueError as error:
        # The native reader reports a mismatched record kind as an ordinary ValueError.
        if agent_sources.record(state, project, run_id).get("kind") != "composition-agent-run":
            raise ReceiptVerificationError(path, "original record is not a composition Agent run") from error
        raise


def completed_node(run: dict, path: str) -> dict:
    node = run["node_states"].get(path)
    if not isinstance(node, dict) or node.get("status") != "completed":
        raise ReceiptVerificationError(path, "is missing its completed leaf receipt")
    run_id = node.get("last_run_id")
    if not isinstance(run_id, str) or not _AGENT_RUN_ID.fullmatch(run_id):
        raise ReceiptVerificationError(path, "has missing or invalid agent_run_id")
    for field in ("last_input_digest", "output_sha256"):
        if not isinstance(node.get(field), str) or not _SHA256.fullmatch(node[field]):
            raise ReceiptVerificationError(path, f"has missing or invalid {field}")
    return node


def requires_candidate_repo_view(run: dict[str, Any], leaf: dict[str, Any]) -> bool:
    """Require an intact read-only candidate snapshot for mandatory loop reviewers."""
    return (
        _store.is_candidate_reviewer(run, leaf)
        and leaf.get("review_requirement") == "required"
        and "workspace" in (leaf.get("permissions") or {}).get("read", ())
    )


MAX_MEASURED_DELTA_SUMMARY_CHARS = 2048
INVALID_TRIAL_FEEDBACK = "invalid_trial_feedback"
HOST_VALIDATION_FAILURE_KINDS = frozenset({INVALID_TRIAL_FEEDBACK, INCOMPLETE_EVIDENCE_DELIVERY})
VALID_CANDIDATE_DISPOSITIONS = frozenset({"advance_incumbent", "discard_to_incumbent", "diagnostic_only"})
_HEX_COMMIT = re.compile(r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
_MAX_TRIAL_JSON_BYTES = 32_768
_MAX_FALSIFIED_CONSTRAINT_BYTES = 2048


class InvalidTrialFeedbackError(ValueError):
    """Typed validation error for malformed or mismatched optimization trial review feedback."""

    def __init__(
        self,
        message: str,
        *,
        field: str,
        reason: str,
        limit: int | None = None,
        actual: int | None = None,
    ) -> None:
        super().__init__(message)
        self.field = field
        self.reason = reason
        self.limit = limit
        self.actual = actual

    def diagnostic(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"field": self.field, "reason": self.reason}
        if self.limit is not None:
            payload["limit"] = self.limit
        if self.actual is not None:
            payload["actual"] = self.actual
        return payload


def trial_payload(document: dict) -> dict:
    """Only compact, unambiguous JSON can carry host-actionable experiment claims."""
    text = response_text(document)
    try:
        if text and len(text.encode()) <= _MAX_TRIAL_JSON_BYTES:
            payload = parse_json(text, "Experiment response", bounded=True, finite=True)
            if isinstance(payload, dict):
                # Reject escaped lone surrogates before copying any strings into durable state.
                json.dumps(payload, ensure_ascii=False).encode()
                return payload
    except (ValueError, RecursionError):
        return {}
    return {}


def _evidence_exclusion(payload: dict) -> dict:
    if (payload.get("confounded") or payload.get("incomplete") or payload.get("evidence_incomplete")
            or payload.get("evidence_complete") is False
            or payload.get("evidence_status") in ("incomplete", "confounded", "unverified")):
        return {"evidence_incomplete": True}
    return {}


def validate_trial_review_document(
    document: dict[str, Any],
    *,
    expected_candidate: str | None = None,
    expected_comparator: str | None = None,
) -> dict[str, Any]:
    """Strictly validate an optimization root/review response; raise InvalidTrialFeedbackError on any defect."""
    _, verdict, _ = extract_structured_fields(document, "reviewer")
    if verdict not in ("approve", "request-changes"):
        raise InvalidTrialFeedbackError(
            f"Invalid trial review decision: expected 'approve' or 'request-changes', got {verdict!r}",
            field="decision",
            reason="invalid_verdict",
        )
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
            f"Invalid trial feedback: artifacts.response is not valid compact JSON ({error})",
            field="artifacts.response",
            reason="invalid_json",
        ) from error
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
    disposition = payload.get("candidate_disposition")
    if not isinstance(disposition, str) or disposition not in VALID_CANDIDATE_DISPOSITIONS:
        raise InvalidTrialFeedbackError(
            f"Invalid trial feedback: candidate_disposition must be one of "
            f"{sorted(VALID_CANDIDATE_DISPOSITIONS)}, got {disposition!r}",
            field="candidate_disposition",
            reason="invalid_value",
        )
    measured_candidate = payload.get("measured_candidate")
    if not isinstance(measured_candidate, str) or _HEX_COMMIT.fullmatch(measured_candidate) is None:
        raise InvalidTrialFeedbackError(
            f"Invalid trial feedback: measured_candidate must be a full lowercase hex commit SHA, got {measured_candidate!r}",
            field="measured_candidate",
            reason="invalid_commit_sha",
        )
    if expected_candidate is not None and measured_candidate != expected_candidate:
        raise InvalidTrialFeedbackError(
            f"Invalid trial feedback: measured_candidate {measured_candidate!r} does not match captured candidate {expected_candidate!r}",
            field="measured_candidate",
            reason="commit_mismatch",
        )
    comparator_commit = payload.get("comparator_commit")
    if not isinstance(comparator_commit, str) or _HEX_COMMIT.fullmatch(comparator_commit) is None:
        raise InvalidTrialFeedbackError(
            f"Invalid trial feedback: comparator_commit must be a full lowercase hex commit SHA, got {comparator_commit!r}",
            field="comparator_commit",
            reason="invalid_commit_sha",
        )
    if expected_comparator is not None and comparator_commit != expected_comparator:
        raise InvalidTrialFeedbackError(
            f"Invalid trial feedback: comparator_commit {comparator_commit!r} does not match incumbent {expected_comparator!r}",
            field="comparator_commit",
            reason="commit_mismatch",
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
    return {
        **_evidence_exclusion(payload),
        "candidate_disposition": disposition,
        "measured_candidate": measured_candidate,
        "comparator_commit": comparator_commit,
        "measured_delta_summary": delta,
        "falsified_constraints": constraints,
    }


def expected_trial_review_commits(run: dict, leaf: dict) -> tuple[str | None, str | None]:
    if not _store.is_optimization_loop(run) or leaf["path"] != "root/review":
        return None, None
    receipt = run["node_states"]["root/execute"].get("workspace_receipt") or {}
    return receipt.get("round_end_head"), receipt.get("round_start_head") or run.get("working_incumbent_head")


def host_verification_policy(run: dict, leaf: dict, dispatch: dict) -> RunVerificationPolicy:
    number = dispatch["round"]
    view = next(({**run, **row} for row in run.get("round_history", ()) if row["round"] == number), run)
    candidate, comparator = expected_trial_review_commits(view, leaf)
    return RunVerificationPolicy(
        mode=effective_leaf_mode(run["config"], leaf["path"], run=run),
        mcp_identity=mcp_identity(run["run_id"], leaf["path"], number, dispatch.get("grant_sha256")),
        required_coverage=compaction_coverage(run, leaf),
        trial_review=_store.is_optimization_loop(run) and leaf["path"] == "root/review",
        expected_trial_candidate=candidate, expected_trial_comparator=comparator,
    )


def verify_host_validation_receipt(
    state: State | None, observed: dict, policy: RunVerificationPolicy | None,
) -> str | None:
    """Reproduce a host rejection from the completed provider result or original scoped audit."""
    record = observed["run"]
    timing = observed.get("stage_timing") or {}
    kind = record.get("failure_kind")
    host = record.get("host_validation")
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
    if kind == INVALID_TRIAL_FEEDBACK:
        if not policy.trial_review or not policy.expected_trial_candidate or not policy.expected_trial_comparator:
            raise ValueError("Missing original trial review identities")
        if policy.mode == "task-mcp":
            if state is None or not policy.mcp_identity:
                raise ValueError("Missing original trial review reservation")
            agent_runs.verify_rejected_task_mcp_delivery(
                state, record["project"], record["id"], input_digest=record["input_digest"], **policy.mcp_identity,
            )
        try:
            validate_trial_review_document(
                result["document"], expected_candidate=policy.expected_trial_candidate,
                expected_comparator=policy.expected_trial_comparator,
            )
        except InvalidTrialFeedbackError as error:
            message, diagnostic = str(error), error.diagnostic()
        else:
            raise ValueError("Valid trial feedback contradicts recorded failure")
    else:
        if state is None or not policy.mcp_identity or policy.mode != "task-mcp":
            raise ValueError("Missing read-only Task MCP reservation")
        artifacts = (observed["input"].get("leaf_envelope") or {}).get("workspace_artifacts")
        receipt = agent_runs.verify_task_mcp_incomplete_delivery_receipt(
            state, record["project"], record["id"], input_digest=record["input_digest"], **policy.mcp_identity,
            verify_external=lambda reads: validate_review_delivery(result["document"], record["role"], policy,
                                                                   {"workspace_artifacts": artifacts, "external_reads": reads}),
        )
        message, diagnostic = receipt["error"], {"missing_resources": receipt["missing_resources"]}
    if (record.get("error") != message or record.get("failure_diagnostic") != diagnostic
            or host != {"status": "failed", "provider_status": "succeeded", "failure_kind": kind,
                        "error": message, "diagnostic": diagnostic}):
        raise ValueError("Host-validation failure differs from original result or audit")
    return kind


def trial_fields(path: str, payload: dict) -> dict:
    if path == "root/execute":
        observations = payload.get("advisory_observations")
        if isinstance(observations, list):
            return {"advisory_observations": [v[:256] for v in observations[:2] if isinstance(v, str)]}
        return {}
    if path != "root/review" or not payload:
        return {}
    constraints = payload.get("falsified_constraints")
    delta = payload.get("measured_delta_summary")
    if not isinstance(constraints, list) or not isinstance(delta, str) or len(delta) > MAX_MEASURED_DELTA_SUMMARY_CHARS:
        return {}
    if any(not isinstance(c, str | dict) or len(json.dumps(c, ensure_ascii=False).encode()) > _MAX_FALSIFIED_CONSTRAINT_BYTES for c in constraints):
        return {}
    return {"trial": {
        **_evidence_exclusion(payload),
        "candidate_disposition": payload.get("candidate_disposition"),
        "measured_candidate": payload.get("measured_candidate"),
        "comparator_commit": payload.get("comparator_commit"),
        "measured_delta_summary": delta, "falsified_constraints": constraints,
    }}


def compaction_coverage(run: dict, leaf: dict) -> bool:
    selectors = run["config"].get("leaf_skills", {}).get(leaf["path"], ())
    return any(s.removeprefix("project:").partition("@")[0] == "ergora-mr-compaction" for s in selectors)


def validate_review_delivery(result: dict, role: str, policy: DispatchTicket | RunVerificationPolicy, delivery: dict) -> None:
    trial = validate_trial_review_document(result, expected_candidate=policy.expected_trial_candidate,
        expected_comparator=policy.expected_trial_comparator) if policy.trial_review else None
    if delivery:
        verify_workspace_artifact_reads(delivery, delivery["workspace_artifacts"], role=role,
            verdict=extract_dict_fields(result)[1], required_coverage=policy.required_coverage, trial=trial)


def verify_workspace_artifact_reads(
    verified_mcp: dict | None, workspace_artifacts: list[dict] | None, *, role: str, verdict: str | None,
    require_repo_view: bool = False, repo_view_granted: bool | None = None,
    trial: dict | None = None, required_coverage: bool = False,
) -> None:
    """Bind approvals and actionable experiment findings to the original workspace reads."""
    actionable = trial and (
        trial.get("candidate_disposition") == "advance_incumbent"
        or trial.get("falsified_constraints") or trial.get("measured_delta_summary")
    )
    if not (required_coverage or actionable or (role == "reviewer" and verdict == "approve")):
        return
    subject = ("Reviewer reported experiment findings" if actionable else
               "Compaction leaf responded" if required_coverage else "Reviewer approved")
    if actionable and not workspace_artifacts:
        raise ValueError("Experiment claims require a verified workspace read receipt")
    if (workspace_artifacts or require_repo_view) and verified_mcp is None:
        raise ValueError(f"{subject} without a verified task-mcp receipt")
    if require_repo_view and repo_view_granted is not True:
        raise ValueError(f"{subject} without an available read-only candidate repo/ snapshot")
    reads = (verified_mcp or {}).get("external_reads")
    for item in workspace_artifacts or ():
        if not item["uri"].startswith("workspace/evidence-"):
            if not isinstance(reads, dict):
                raise ValueError("Missing verified external read receipts")
            require_external_read(reads.get(item["uri"]), item, subject)


def _verify_workspace_artifact_sources(
    run_dir: Path, path: str, workspace_artifacts: list[dict[str, Any]] | None,
) -> None:
    for item in workspace_artifacts or ():
        try:
            _, captured = _workspace.load_verified_round_capture(
                run_dir,
                instance=item["instance"],
                agent_run_id=item["run_id"],
                expected_round=item["round"],
            )
        except (OSError, ValueError) as error:
            raise ReceiptVerificationError(path, f"workspace artifact capture could not be verified: {error}") from error
        if captured != item:
            raise ReceiptVerificationError(path, f"workspace artifact {item['uri']} differs from sealed host capture")


def _verify_spilled_upstream_sources(state: State, path: str, spilled_upstream: list[dict[str, Any]] | None) -> None:
    for item in spilled_upstream or ():
        try:
            _, document = _result_document(state, item["run_id"], item["result_sha256"], item["instance"])
        except ReceiptVerificationError as error:
            raise ReceiptVerificationError(path, f"spilled upstream source could not be verified: {error}") from error
        except (ValueError, RecursionError, FileNotFoundError) as error:
            raise ReceiptVerificationError(path, f"spilled upstream source could not be verified: {error}") from error
        text = response_text(document)
        if text is None:
            raise ReceiptVerificationError(path, f"spilled upstream {item['instance']} has no original response body")
        raw = text.encode("utf-8")
        if len(raw) != item["size"] or hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise ReceiptVerificationError(path, f"spilled upstream {item['instance']} differs from its original response bytes")


def _is_pinned_run(run_dir: Path, run: dict[str, Any]) -> bool:
    admission = run.get("admission")
    return os.path.lexists(run_dir / "leaf-bindings.json") or (
        isinstance(admission, dict) and admission.get("leaf_bindings_sha256") is not None
    )


def _verify_telemetry_evidence(observed: dict[str, Any], run_id: str, path: str, tool: Any) -> bool:
    if "telemetry" not in observed:
        return False
    telemetry = observed["telemetry"]
    if (
        not isinstance(telemetry, dict)
        or telemetry.get("attempt_id") != run_id
        or telemetry.get("source") != tool
        or "error" in telemetry
    ):
        raise ReceiptVerificationError(path, "sealed adapter telemetry is corrupt or contradicts recorded backend")
    return True


def _verify_timing_evidence(state: State, observed: dict[str, Any], run_id: str, path: str, tool: Any) -> bool:
    timing = observed.get("stage_timing")
    if not isinstance(timing, dict):
        return False
    state_val = timing.get("state")
    if timing.get("available") is True:
        if timing.get("backend") != tool:
            raise ReceiptVerificationError(path, "recorded stage timing backend contradicts recorded backend")
        return True
    if state_val not in ("not_recorded", "write_failed"):
        raise ReceiptVerificationError(path, f"stage timing receipt is corrupt or mismatched ({state_val})")
    if os.path.lexists(state.root / "runs" / run_id / "stage-timing.json"):
        raise ReceiptVerificationError(
            path, "stage-timing.json exists on disk but SQLite stage_timing evidence is unavailable",
        )
    return False


def _verify_backend_evidence(
    state: State,
    run_dir: Path,
    run: dict[str, Any],
    observed: dict[str, Any],
    leaf_identity: tuple[str, str],
) -> None:
    run_id, path = leaf_identity
    binding = observed["run"].get("binding")
    tool = binding.get("tool") if isinstance(binding, dict) else None
    has_telemetry = _verify_telemetry_evidence(observed, run_id, path, tool)
    has_timing = _verify_timing_evidence(state, observed, run_id, path, tool)
    if _is_pinned_run(run_dir, run) and not (has_telemetry or has_timing):
        raise ReceiptVerificationError(
            path, "pinned run receipt lacks verified backend telemetry or stage_timing evidence",
        )


def _verify_leaf_provenance(
    run_dir: Path,
    run: dict[str, Any],
    path: str,
    binding: dict[str, Any],
    dispatch_round: int,
) -> None:
    try:
        _provenance.build_leaf_provenance_entry(
            run_dir,
            run,
            path,
            (binding.get("tool"), binding.get("model")),
            target_round=dispatch_round,
        )
    except (OSError, ValueError) as error:
        raise ReceiptVerificationError(path, str(error)) from error


def verify_agent_leaf(state: State, run: dict, leaf: dict, *, require_policy: bool = False) -> VerifiedLeafReceipt:
    path = leaf["path"]
    if "capability" in leaf:
        raise ReceiptVerificationError(path, "declares a tool capability where an Agent receipt is required")
    node = completed_node(run, path)
    run_id = node["last_run_id"]
    try:
        size, document = _result_document(state, run_id, node["output_sha256"], path)
    except ReceiptVerificationError:
        raise
    except (ValueError, RecursionError, FileNotFoundError) as error:
        raise ReceiptVerificationError(path, f"original Agent receipt could not be verified: {error}") from error
    observed = _inspect_original(state, run["project"], run_id, path)
    supplied = _verified_input(observed, run, leaf, node)
    _verify_provenance(observed["run"], run, path, require_policy)
    summary, verdict, _ = extract_structured_fields(document, leaf["role"])
    if node.get("verdict") != verdict:
        raise ReceiptVerificationError(path, f"recorded verdict {node.get('verdict')!r} differs from on-disk result verdict {verdict!r}")
    control = state.root
    if Path(observed["run"].get("inventory_root") or "").is_absolute():
        # Absolute receipts bind to the control directory that issued them.
        control = Path(observed["run"].get("input_path") or supplied["path"]).parent.parent
    run_dir = control / "autopilot" / "runs" / run["run_id"]
    _verify_backend_evidence(state, run_dir, run, observed, (run_id, path))
    dispatch_round, task = read_bound_leaf_task(supplied, run, leaf, node.get("completed_round"), run_dir)
    scope = {}
    payload = trial_payload(document) if _store.is_optimization_loop(run) else {}
    spilled_upstream = (supplied.get("leaf_envelope") or {}).get("spilled_upstream")
    workspace_artifacts = (supplied.get("leaf_envelope") or {}).get("workspace_artifacts")
    if "grant_sha256" in node or requires_mcp_receipt(run, leaf) or spilled_upstream or workspace_artifacts:
        _verify_spilled_upstream_sources(state, path, spilled_upstream)
        _verify_workspace_artifact_sources(run_dir, path, workspace_artifacts)
        try:
            external, repo = _store.leaf_read_grants(
                run_dir,
                run,
                leaf,
                extra_grants=(spilled_upstream, workspace_artifacts),
                verify=bool(spilled_upstream or workspace_artifacts),
            )
        except (OSError, ValueError) as error:
            raise ReceiptVerificationError(path, str(error)) from error
        grant = agent_runs.task_mcp_grant_digest(external_artifacts=external, repo_view=repo)
        if grant != node.get("grant_sha256"):
            raise ReceiptVerificationError(path, "Task MCP grant differs from the reservation")
        try:
            verified = agent_runs.verify_task_mcp_receipt(state, run["project"], run_id, input_digest=supplied["digest"],
                parent_run_id=run["run_id"], instance=path, dispatch_round=dispatch_round, grant_sha256=grant)
            verify_workspace_artifact_reads(
                verified,
                workspace_artifacts,
                role=leaf["role"],
                verdict=verdict,
                require_repo_view=requires_candidate_repo_view(run, leaf),
                repo_view_granted=repo is not None,
                required_coverage=compaction_coverage(run, leaf),
                trial=payload if path == "root/review" else None,
            )
        except (OSError, ValueError) as error:
            raise ReceiptVerificationError(path, str(error)) from error
        scope = {key: verified[key] for key in ("grant_sha256", "scope_sha256")}
    binding = observed["run"].get("binding") or {}
    _verify_leaf_provenance(run_dir, run, path, binding, dispatch_round)
    receipt = {
        "node": path, "short_node": leaf["short_path"], "role": leaf["role"], "agent_ref": dict(leaf["ref"]),
        "agent_run_id": run_id, "input_digest": supplied["digest"], "prompt_sha256": observed["prompt"]["sha256"],
        "result_sha256": observed["result"]["sha256"], "result_bytes": size, "result_relpath": f"runs/{run_id}/result.json",
        "backend": binding.get("tool"), "model": binding.get("model"), "verdict": verdict, "summary": summary or "(completed)",
        "verified": True, **scope,
    }
    response = response_text(document)
    receipt.update(findings.contract_fields(run, path, response, verdict))
    if (response and verdict and findings.engineering(run.get("workflow")) and not receipt.get("review_contract_gap")
            and (packet := run["initial_context"].get("review_packet"))):
        receipt["review_observation"] = ledger.observation(response, {
            "source_digest": packet["packet_sha256"], "manifest_digest": run["manifest_digest"],
            "reviewer_instance": path, "run_id": run_id, "result_sha256": receipt["result_sha256"],
        }, verdict)
        receipt["review_observation"]["effort"] = binding.get("reasoning_effort", binding.get("effort"))
    receipt.update(trial_fields(path, payload))
    return VerifiedLeafReceipt(receipt, document, supplied, task, dispatch_round)


def benchmark_response(original: VerifiedLeafReceipt) -> dict:
    text = response_text(original.document)
    if not isinstance(text, str) or len(text.encode()) > 32_768:
        raise ValueError("Benchmark requires a bounded structured response")
    return decode_record(text.encode())


def verify_benchmark_successor(state, run, previous):
    """Authenticate both selections again before preparing or reconciling their successor."""
    number = previous["round"]
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    history = load_round_history_entry(directory, run["round_history"][number - 1])
    prior = {**run, "round": number, "node_states": history["node_states"]}
    for leaf in run["leaves"]:
        if leaf["path"] not in (benchmark.DESIGN, benchmark.REVIEW):
            continue
        original = verify_agent_leaf(state, prior, leaf, require_policy=True)
        if (original.dispatch_round != number or original.receipt["result_sha256"] != previous["sources"][leaf["path"]]
                or benchmark_response(original).get("candidate") != previous["next_candidate"]
                or (leaf["path"] == benchmark.REVIEW and original.receipt["verdict"] != "approve")):
            raise ValueError("Benchmark successor differs from its original design or required review")
