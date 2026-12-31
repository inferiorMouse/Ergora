"""Interpret engineering review responses without losing dissent or usable siblings."""

import json
import re
from collections.abc import Sequence
from typing import Any

from ergora.configuration import validation
from ergora.definitions import workflows as workflow_definitions
from ergora.definitions.graph_contracts import ENGINEERING_REVIEW_CONTRACT
from ergora.definitions.graph_contracts import response_binding as response_binding
from ergora.review import ledger, tiering
from ergora.storage.assets import parse_json, relative_path

_OPAQUE = re.compile(r"operator-evidence/[0-9]+(?:/[0-9a-fA-F]{64}(?:\.[^/\s]+)?)?$")


def engineering(workflow: Any) -> bool:
    return isinstance(workflow, dict) and workflow.get("response_contract") == ENGINEERING_REVIEW_CONTRACT


def is_engineering_review_leaf(leaf: dict[str, Any]) -> bool:
    return "capability" not in leaf and leaf.get("response_contract") == ENGINEERING_REVIEW_CONTRACT


def _leaf(run: dict, path: str) -> dict | None:
    return next((item for item in run.get("leaves", ()) if isinstance(item, dict) and item.get("path") == path), None)


def engineering_leaf(run: dict, path: str) -> bool:
    leaf = _leaf(run, path)
    return leaf is not None and is_engineering_review_leaf(leaf)


def triaged(workflow: dict) -> bool:
    return tiering.bundled(workflow) and workflow["id"] == tiering.TRIAGED_WORKFLOW_ID


def triage_locations(observation: dict) -> set[tuple[str, int]]:
    """Only a valid objection with supporting evidence can withhold specialist coverage."""
    if observation.get("verdict") != "request-changes" or not any(s.strip() for s in observation["evidence"]):
        return set()
    return {(row["file"], row["line"]) for row in observation["findings"]
            if row["severity"] in ("P0", "P1") and row["file"] and row["line"] > 0}


def triage_rejected(receipt: dict) -> bool:
    # A contract gap still needs recovery. It cannot authorize a specialist continuation.
    return receipt.get("review_contract_gap") is True or (
        receipt["verdict"] == "request-changes" and receipt.get("triage_grounded") is True
    )


def valid_file(path: str, line: int) -> bool:
    if not path:
        return line == 0
    if path != " ".join(path.split()) or path.startswith("repo/") or _OPAQUE.fullmatch(path):
        return False
    try:
        relative_path(path)
    except ValueError:
        return False
    return True


def displayable(row: Any) -> bool:
    if not isinstance(row, dict) or type(row.get("line")) is not int or row["line"] < 0:
        return False
    for key in ("severity", "file", "summary", "fix", "trigger", "axis"):
        optional = key in ("trigger", "axis") or (key == "fix" and row.get("severity") == "P2")
        value = row.get(key, "" if optional else None)
        if not isinstance(value, str) or re.search(r"[\ud800-\udfff]", value):
            return False
    return bool(row["summary"].strip())


PREVIEW_LABEL = "[recovered preview — malformed JSON; non-authorizing]"
_PREVIEW_TEXT_FIELDS = frozenset({
    "summary", "fix", "trigger", "justification", "contract_violation", "material_consequence",
    "evidence", "limitations",
})
_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*)\r?\n```", re.DOTALL | re.IGNORECASE)
_HEX_BYTE = re.compile(r"[a-fA-F0-9]{2}")
_KEY_END = re.compile(r"[ \n\r\t]*:")


def _decode_diagnostic(error: json.JSONDecodeError) -> dict:
    diagnostic = {"kind": "json_decode_error", "reason": error.msg[:160],
                  "line": error.lineno, "col": error.colno, "char_offset": error.pos, "excerpt": ""}
    # Count escaped characters and the complete serialized record, including JSON quoting.
    left = right = ""
    for distance in range(40):
        for index in (error.pos + distance, error.pos - distance - 1):
            if not 0 <= index < len(error.doc):
                continue
            char = error.doc[index]
            token = char if char.isprintable() else ascii(char)[1:-1]
            if index < error.pos:
                left = token + left
            else:
                right += token
            if len(left + right) > 40 or len(json.dumps({**diagnostic, "excerpt": left + right})) > 256:
                return diagnostic
            diagnostic["excerpt"] = left + right
    return diagnostic


def _parse(response: str | None) -> tuple[dict | None, dict | None]:
    if not isinstance(response, str) or not response.strip():
        return None, {"kind": "not_json_object"}
    try:
        document = parse_json(response, "Review response", finite=True, bounded=True)
    except json.JSONDecodeError as error:
        return None, _decode_diagnostic(error)
    except (ValueError, RecursionError):
        # Duplicate keys, non-finite numbers and tree bounds have no trusted source position.
        return None, {"kind": "schema_violation", "schema_path": "/"}
    if not isinstance(document, dict):
        return None, {"kind": "not_json_object"}
    return document, None


_ENVELOPE_RESPONSE_KEYS = frozenset({"decision", "summary"})
_SCHEMA_REASON_BY_VALIDATOR = {
    "required": "missing_required",
    "type": "type_mismatch",
    "enum": "invalid_enum",
}


def _schema_issue_reason(error: Any, document: dict) -> str | None:
    validator = getattr(error, "validator", None)
    if validator == "additionalProperties":
        if not list(error.absolute_schema_path)[:-1]:
            allowed_root = set(ledger.RESPONSE_SCHEMA["properties"])
            extras = set(document) - allowed_root
            if extras & _ENVELOPE_RESPONSE_KEYS:
                return "envelope_field_in_response"
        return "unexpected_keys"
    return _SCHEMA_REASON_BY_VALIDATOR.get(validator) if isinstance(validator, str) else None


def _schema_issue(document: dict, allowed: frozenset[str]) -> dict | None:
    error = next(validation.StrictValidator(ledger.RESPONSE_SCHEMA).iter_errors(document), None)
    if error is not None:
        issue: dict[str, Any] = {
            "kind": "schema_violation",
            "schema_path": "/" + "/".join(map(str, error.absolute_schema_path)),
        }
        if (reason := _schema_issue_reason(error, document)) is not None:
            issue["reason"] = reason
        return issue
    try:
        json.dumps(document, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        return {"kind": "schema_violation", "schema_path": "/"}
    for index, row in enumerate(document["findings"]):
        if row["axis"] not in allowed:
            return {"kind": "schema_violation", "schema_path": f"/findings/{index}/axis"}
        if not valid_file(row["file"], row["line"]):
            return {"kind": "invalid_file_path", "schema_path": f"/findings/{index}/file"}
    return None


def render_response_contract_lines(
    *,
    allowed_axes: frozenset[str],
    allow_checklist: bool,
    has_prior_review: bool,
) -> list[str]:
    """Derive exact conditional key allowlists for artifacts.response from RESPONSE_SCHEMA."""
    root_props = ledger.RESPONSE_SCHEMA["properties"]
    root_keys = [
        key for key in root_props
        if (key != "checklist_results" or allow_checklist)
        and (key != "dispositions" or has_prior_review)
    ]
    finding_schema = root_props["findings"]["items"]
    finding_keys = [
        key for key in finding_schema["properties"]
        if key not in ("origin_id", "basis") or has_prior_review
    ]
    axes = ", ".join(sorted(allowed_axes))
    lines = [
        "",
        "Review Response Contract (artifacts.response JSON object):",
        f"- Allowed top-level keys inside artifacts.response: {', '.join(root_keys)}.",
        "- Keep decision and summary at the outer JSON level only; do not include decision, summary, "
        "or any unlisted key inside artifacts.response (additionalProperties are rejected).",
        f"- Required finding keys: {', '.join(finding_schema['required'])} "
        "(P0/P1 also require trigger, fix). "
        f"Allowed finding keys: {', '.join(finding_keys)}. Allowed axis values: {axes}.",
    ]
    if dep_req := finding_schema.get("dependentRequired"):
        pairs = "; ".join(f"{k} with {', '.join(vs)}" for k, vs in sorted(dep_req.items()))
        lines.append(f"- Dependent finding keys must be paired: {pairs}.")
    if allow_checklist:
        cl_required = ", ".join(root_props["checklist_results"]["items"]["required"])
        lines.append(f"- checklist_results items require exact keys: {cl_required}.")
    if has_prior_review:
        disp_required = ", ".join(root_props["dispositions"]["items"]["required"])
        lines.append(f"- dispositions items require exact keys: {disp_required}.")
    return lines


def _verdict_issue(document: dict, prior: dict | None, verdict: str | None) -> dict | None:
    rows = document["findings"]
    blocking = sum(row["severity"] in ("P0", "P1") for row in rows)
    if prior is not None:
        if not ledger.validate_followup(document, prior, verdict or "unknown"):
            return {"kind": "followup_violation", "blocking_count": blocking}
        return None
    if document.get("dispositions") or any("origin_id" in row or "basis" in row for row in rows):
        return {"kind": "followup_violation", "blocking_count": blocking}
    expected = "request-changes" if blocking else "approve"
    if verdict is not None and verdict != expected:
        actual = verdict if verdict in ("approve", "request-changes") else "unknown"
        return {"kind": "verdict_mismatch", "expected_verdict": expected, "actual_verdict": actual, "blocking_count": blocking}
    return None


def _analyze(
    response: str | None,
    allowed: frozenset[str] | None,
    verdict: str | None,
    prior: dict | None,
    *,
    allow_checklist: bool = False,
) -> tuple[list[dict], dict | None]:
    if allowed is None and (not isinstance(response, str) or not response.lstrip().startswith("{")):
        return [], None
    document, issue = _parse(response)
    if document is None:
        return [], issue
    document = ledger.with_default_axis(document, allowed)
    rows = document.get("findings", [])
    visible = [row for row in rows if displayable(row)] if isinstance(rows, list) else []
    if allowed is None:
        if not isinstance(rows, list) or len(rows) != len(visible):
            issue = {"kind": "schema_violation", "schema_path": "/findings"}
    else:
        issue = _schema_issue(document, allowed)
        if issue is None and not allow_checklist and "checklist_results" in document:
            issue = {"kind": "schema_violation", "schema_path": "/checklist_results"}
        if issue is None:
            issue = _verdict_issue(document, prior, verdict)
    return visible, issue


def interpret(response: str | None, *, axis: str | None, verdict: str | None = None,
              prior: dict | None = None, allowed_axes: frozenset[str] | None = None) -> tuple[list[dict], bool]:
    """Return display rows and a contract gap. Only engineering reviews require structured output."""
    allowed = allowed_axes if allowed_axes is not None else (frozenset({axis}) if axis is not None else None)
    rows, issue = _analyze(response, allowed, verdict, prior)
    return rows, issue is not None


def _bundled_embedded_compact_leaf(run: dict, leaf: dict, axis: str) -> bool:
    workflow = run.get("workflow")
    if not isinstance(workflow, dict) or axis not in tiering.ALLOWED_AXES_BY_LEAF_ID:
        return False
    wf_id, wf_version = workflow.get("id"), workflow.get("version")
    root_digest = workflow.get("digest") or ((run.get("admission") or {}).get("coverage") or {}).get("root_digest")
    if (
        not isinstance(wf_id, str) or not wf_id
        or not isinstance(wf_version, str) or not wf_version
        or not isinstance(root_digest, str) or not root_digest
    ):
        return False
    compact_roots, agents_by_leaf = workflow_definitions.bundled_compact_workspace_bindings()
    expected_preset = compact_roots.get((wf_id, wf_version, root_digest))
    if expected_preset is None:
        return False
    preset = workflow.get("preset")
    if preset is not None and preset != expected_preset:
        return False
    expected_agent = agents_by_leaf.get(axis)
    ref = leaf.get("ref")
    if expected_agent is None or not isinstance(ref, dict):
        return False
    return (ref.get("id"), ref.get("version"), ref.get("digest")) == expected_agent


def leaf_axes(run: dict, path: str) -> frozenset[str] | None:
    leaf = _leaf(run, path)
    if leaf is None or not is_engineering_review_leaf(leaf):
        return None
    axis = path.rsplit("/", 1)[-1]
    if tiering.bundled(run.get("workflow")) and axis in tiering.ALLOWED_AXES_BY_LEAF_ID:
        return tiering.ALLOWED_AXES_BY_LEAF_ID[axis]
    if _bundled_embedded_compact_leaf(run, leaf, axis):
        return tiering.ALLOWED_AXES_BY_LEAF_ID[axis]
    return frozenset({axis})


def inspect_leaf(
    run: dict,
    path: str,
    response: str | None,
    verdict: str | None,
    *,
    allow_checklist: bool | None = None,
) -> tuple[list[dict], dict | None]:
    """Inspect the original reply once, retaining displayable siblings on a contract failure."""
    context = run.get("initial_context") or {}
    history = context.get("prior_review")
    allowed = leaf_axes(run, path)
    prior = ledger.assigned(history, path, adjudications=context.get("prior_adjudications", ()),
                            target_owners=tiering.transfer_targets(run)) if history and allowed else None
    checklist_allowed = bool(context.get("acceptance_checklist")) if allow_checklist is None else allow_checklist
    return _analyze(response, allowed, verdict, prior, allow_checklist=checklist_allowed)


def interpret_leaf(run: dict, path: str, response: str | None, verdict: str | None) -> tuple[list[dict], bool]:
    rows, issue = inspect_leaf(run, path, response, verdict)
    return rows, issue is not None


CHECKLIST_GAP_KIND = "acceptance_checklist_incomplete"
_CHECKLIST_STATUSES = frozenset({"passed", "failed", "unverified"})
_CHECKLIST_RESULT_KEYS = frozenset({"id", "status", "evidence"})
_MAX_CHECKLIST_RESULTS_ITEMS = 256
_MAX_CHECKLIST_DIAG_ITEMS = 16
_MAX_CHECKLIST_DIAG_ID_CHARS = 64


def _leaf_role(run: dict, path: str) -> str | None:
    leaf = _leaf(run, path)
    return leaf.get("role") if leaf is not None else None


def _clip_checklist_id(value: str) -> str:
    if len(value) <= _MAX_CHECKLIST_DIAG_ID_CHARS:
        return value
    return value[: _MAX_CHECKLIST_DIAG_ID_CHARS - 3] + "..."


def _attach_bounded_list(
    diagnostic: dict[str, Any],
    field: str,
    omitted_field: str,
    values: Sequence[Any],
    *,
    clip_strings: bool = False,
) -> None:
    if not values:
        return
    sample = values[:_MAX_CHECKLIST_DIAG_ITEMS]
    diagnostic[field] = [_clip_checklist_id(item) for item in sample] if clip_strings else list(sample)
    omitted = len(values) - len(sample)
    if omitted > 0:
        diagnostic[omitted_field] = omitted


def diagnose_acceptance_checklist(
    checklist: Sequence[dict[str, str]] | None,
    response: str | None,
    verdict: str | None,
) -> dict[str, Any] | None:
    """Enforce the host-frozen acceptance checklist hard gate on reviewer approvals."""
    if not checklist or verdict != "approve":
        return None
    expected_ids = [item["id"] for item in checklist]
    expected_set = set(expected_ids)
    document, parse_issue = _parse(response)
    if document is None:
        diagnostic: dict[str, Any] = {
            "kind": CHECKLIST_GAP_KIND,
            "reason": "missing_json_response",
            "parse_issue": (parse_issue or {}).get("kind", "not_json_object"),
        }
        _attach_bounded_list(diagnostic, "missing_ids", "omitted_missing_count", expected_ids)
        return diagnostic
    raw_results = document.get("checklist_results")
    if not isinstance(raw_results, list):
        diagnostic = {
            "kind": CHECKLIST_GAP_KIND,
            "reason": "missing_checklist_results",
        }
        _attach_bounded_list(diagnostic, "missing_ids", "omitted_missing_count", expected_ids)
        return diagnostic
    if len(raw_results) > _MAX_CHECKLIST_RESULTS_ITEMS:
        return {
            "kind": CHECKLIST_GAP_KIND,
            "reason": "too_many_checklist_results",
            "entry_count": len(raw_results),
            "max_entries": _MAX_CHECKLIST_RESULTS_ITEMS,
        }
    try:
        json.dumps(raw_results, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        diagnostic = {
            "kind": CHECKLIST_GAP_KIND,
            "reason": "invalid_checklist_utf8",
        }
        _attach_bounded_list(diagnostic, "missing_ids", "omitted_missing_count", expected_ids)
        return diagnostic
    seen: set[str] = set()
    duplicate_ids: list[str] = []
    unknown_ids: list[str] = []
    unpassed_ids: list[str] = []
    missing_evidence_ids: list[str] = []
    malformed_indices: list[int] = []
    for idx, entry in enumerate(raw_results):
        if not isinstance(entry, dict) or set(entry) != _CHECKLIST_RESULT_KEYS:
            malformed_indices.append(idx)
            continue
        item_id = entry.get("id")
        status = entry.get("status")
        evidence = entry.get("evidence")
        if not isinstance(item_id, str) or not item_id.strip():
            malformed_indices.append(idx)
            continue
        item_id = item_id.strip()
        if item_id in seen:
            if item_id not in duplicate_ids:
                duplicate_ids.append(item_id)
            continue
        seen.add(item_id)
        if item_id not in expected_set:
            unknown_ids.append(item_id)
            continue
        if not isinstance(status, str) or status not in _CHECKLIST_STATUSES:
            malformed_indices.append(idx)
            continue
        if status != "passed":
            unpassed_ids.append(item_id)
        if not isinstance(evidence, str) or not evidence.strip():
            missing_evidence_ids.append(item_id)
    missing_ids = [item_id for item_id in expected_ids if item_id not in seen]
    if not (malformed_indices or duplicate_ids or unknown_ids or missing_ids or unpassed_ids or missing_evidence_ids):
        return None
    diagnostic = {"kind": CHECKLIST_GAP_KIND, "reason": "checklist_verification_failed"}
    _attach_bounded_list(diagnostic, "malformed_indices", "omitted_malformed_count", malformed_indices)
    _attach_bounded_list(diagnostic, "missing_ids", "omitted_missing_count", missing_ids)
    _attach_bounded_list(diagnostic, "unknown_ids", "omitted_unknown_count", unknown_ids, clip_strings=True)
    _attach_bounded_list(diagnostic, "duplicate_ids", "omitted_duplicate_count", duplicate_ids, clip_strings=True)
    _attach_bounded_list(diagnostic, "unpassed_ids", "omitted_unpassed_count", unpassed_ids)
    _attach_bounded_list(diagnostic, "missing_evidence_ids", "omitted_missing_evidence_count", missing_evidence_ids)
    return diagnostic


def diagnose_leaf(
    run: dict,
    path: str,
    response: str | None,
    verdict: str | None,
    *,
    acceptance_checklist: Sequence[dict[str, str]] | None = None,
) -> dict | None:
    """Receipt extraction marks missing reviewer decisions unknown. Other roles have no vote."""
    if engineering_leaf(run, path):
        issue = inspect_leaf(
            run,
            path,
            response,
            verdict,
            allow_checklist=bool(acceptance_checklist),
        )[1]
        if issue is not None:
            return issue
    if acceptance_checklist and _leaf_role(run, path) == "reviewer":
        return diagnose_acceptance_checklist(acceptance_checklist, response, verdict)
    return None


def contract_fields(
    run: dict,
    path: str,
    response: str | None,
    verdict: str | None,
    *,
    acceptance_checklist: Sequence[dict[str, str]] | None = None,
) -> dict:
    issue = diagnose_leaf(run, path, response, verdict, acceptance_checklist=acceptance_checklist)
    return {"review_contract_gap": True, "review_contract_diagnostic": issue} if issue else {}


def _escape_text_bytes(text: str) -> str | None:
    """Scan quotes and escape pairs. Only prose values may contain a literal backslash-x byte."""
    parts = []
    start = None
    key = None
    consumed = 0
    # Consuming an escape pair at a time keeps escaped quotes and even backslash runs intact.
    for match in re.finditer(r'\\.|"', text):
        if match[0] == '"':
            if start is None:
                start = match.start()
                continue
            if _KEY_END.match(text, match.end()):
                if consumed > start:  # An edit occurred in a key.
                    return None
                key = json.loads(text[start:match.end()])
            start = None
        elif match[0] == r"\x":
            if start is None or key not in _PREVIEW_TEXT_FIELDS or not _HEX_BYTE.match(text, match.end()):
                return None
            parts.append(text[consumed:match.start()] + "\\")
            consumed = match.start()
    if start is not None:
        return None
    return "".join([*parts, text[consumed:]])


def recover_preview(run: dict, path: str, response: str | None) -> list[dict]:
    """Read-only inspection of recoverable prose. Never produce verdicts, dispositions or spans."""
    allowed = leaf_axes(run, path)
    if not allowed or not isinstance(response, str):
        return []
    text = response.strip(" \t\r\n")
    fenced = _FENCE.fullmatch(text)
    if fenced:
        text = fenced[1]
    try:
        candidate = _escape_text_bytes(text)
    except ValueError:
        return []
    if candidate is None or (not fenced and candidate == text):
        return []
    document, _ = _parse(candidate)
    if document is None:
        return []
    document = ledger.with_default_axis(document, allowed)
    return [] if _schema_issue(document, allowed) else document["findings"]


def contract_gap(row: dict) -> bool:
    return bool(row.get("review_contract_gap")) or "review_contract_diagnostic" in row


def approved(reviews, *, leaf_results=()) -> bool:
    """Every required reviewer and contracted non-reviewer Agent must satisfy its contract."""
    if any(row.get("role") != "reviewer" and contract_gap(row) for row in leaf_results):
        return False
    required = False
    for item in reviews:
        if item.get("review_requirement", "required") == "required":
            required = True
            if contract_gap(item) or item["verdict"] != "approve":
                return False
    return required


def review_row(receipt: dict, leaf: dict) -> dict[str, Any]:
    return {
        **{key: receipt[key] for key in ("review_contract_gap", "review_contract_diagnostic") if key in receipt},
        "node": receipt["short_node"], "verdict": receipt["verdict"],
        "review_requirement": leaf.get("review_requirement", "required"),
    }
