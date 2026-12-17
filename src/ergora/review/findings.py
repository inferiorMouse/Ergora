"""Interpret engineering review responses without losing dissent or usable siblings."""

import json
import re
from typing import Any

from ergora.configuration import validation
from ergora.definitions.graph_contracts import ENGINEERING_REVIEW_CONTRACT
from ergora.definitions.graph_contracts import response_binding as response_binding
from ergora.review import ledger, tiering
from ergora.storage.assets import parse_json, relative_path

_OPAQUE = re.compile(r"operator-evidence/[0-9]+(?:/[0-9a-fA-F]{64}(?:\.[^/\s]+)?)?$")


def engineering(workflow: Any) -> bool:
    return isinstance(workflow, dict) and workflow.get("response_contract") == ENGINEERING_REVIEW_CONTRACT


def engineering_leaf(run: dict, path: str) -> bool:
    """Use the selected leaf's contract when the run carries per-leaf bindings."""
    leaves = run.get("leaves", ())
    leaf = next((item for item in leaves if item["path"] == path), None)
    if leaf is not None:
        if "capability" in leaf:
            return False
        if "response_contract" in leaf:
            return leaf["response_contract"] == ENGINEERING_REVIEW_CONTRACT
        if any("response_contract" in item for item in leaves):
            return False
    return engineering(run.get("workflow"))


def triaged(workflow: dict) -> bool:
    return tiering.bundled(workflow) and workflow["id"] == tiering.TRIAGED_WORKFLOW_ID


def triage_rejected(receipt: dict) -> bool:
    return receipt["verdict"] == "request-changes" or receipt.get("review_contract_gap") is True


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
        value = row.get(key, "" if key in ("trigger", "axis") else None)
        if not isinstance(value, str) or re.search(r"[\ud800-\udfff]", value):
            return False
    return bool(row["summary"].strip())


def _axis_gap(visible: list[dict], axis: str, allowed: frozenset[str] | None) -> bool:
    allowed = allowed or frozenset({axis})
    gap = False
    for row in visible:
        if not isinstance(row.get("axis"), str) or row["axis"] not in allowed or not valid_file(row["file"], row["line"]):
            gap = True
        if len(allowed) == 1:
            row["axis"] = axis
    return gap


def interpret(response: str | None, *, axis: str | None, verdict: str | None = None,
              prior: dict | None = None, allowed_axes: frozenset[str] | None = None) -> tuple[list[dict], bool]:
    """Return display rows and a contract gap. Only engineering reviews require structured output."""
    if not response or not response.lstrip().startswith("{"):
        return [], axis is not None
    try:
        document = parse_json(response, "Review response", finite=True, bounded=True)
    except (ValueError, RecursionError):
        return [], True
    rows = document.get("findings")
    if not isinstance(rows, list):
        return [], axis is not None or "findings" in document
    visible = [row for row in rows if displayable(row)]
    gap = len(visible) != len(rows)
    if axis is None:
        return visible, gap
    try:
        validation.validate(document, ledger.RESPONSE_SCHEMA, "Engineering review")
        json.dumps(document, ensure_ascii=False).encode()
    except (ValueError, RecursionError):
        gap = True
    gap = _axis_gap(visible, axis, allowed_axes) or gap
    if prior is not None:
        return visible, gap or not ledger.validate_followup(document, prior, verdict or "unknown")
    if document.get("dispositions") or any("origin_id" in row or "basis" in row for row in visible):
        gap = True
    blocking = any(row["severity"] in ("P0", "P1") for row in visible)
    expected = "request-changes" if blocking else "approve"
    return visible, gap or (verdict is not None and verdict != expected)


def interpret_leaf(run: dict, path: str, response: str | None, verdict: str | None) -> tuple[list[dict], bool]:
    context = run.get("initial_context", {})
    history = context.get("prior_review")
    axis = path.rsplit("/", 1)[-1] if engineering_leaf(run, path) else None
    prior = ledger.assigned(history, path, adjudications=context.get("prior_adjudications", ()),
                            target_owners=tiering.transfer_targets(run)) if history else None
    allowed = tiering.ALLOWED_AXES_BY_LEAF_ID.get(axis) if axis and tiering.bundled(run.get("workflow", {})) else None
    return interpret(response, axis=axis, verdict=verdict, prior=prior, allowed_axes=allowed)


def contract_fields(run: dict, path: str, response: str | None, verdict: str | None) -> dict:
    if not engineering_leaf(run, path):
        return {}
    _, gap = interpret_leaf(run, path, response, verdict or "unknown")
    return {"review_contract_gap": True} if gap else {}


def approved(reviews) -> bool:
    required = [item for item in reviews if item.get("review_requirement", "required") == "required"]
    return bool(required) and all(item["verdict"] == "approve" and not item.get("review_contract_gap") for item in required)


def review_row(receipt: dict, leaf: dict) -> dict[str, Any]:
    return {
        **({"review_contract_gap": True} if receipt.get("review_contract_gap") else {}),
        "node": receipt["short_node"], "verdict": receipt["verdict"],
        "review_requirement": leaf.get("review_requirement", "required"),
    }
