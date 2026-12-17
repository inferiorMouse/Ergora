"""Interpret engineering review responses without losing dissent or usable siblings."""

import json
import re
from typing import Any

from ergora.configuration import validation
from ergora.definitions.graph_contracts import ENGINEERING_REVIEW_CONTRACT
from ergora.definitions.graph_contracts import response_binding as response_binding
from ergora.review import ledger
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
    for key in ("severity", "file", "summary", "fix", "trigger"):
        value = row.get(key, "" if key == "trigger" else None)
        if not isinstance(value, str) or re.search(r"[\ud800-\udfff]", value):
            return False
    return bool(row["summary"].strip())


def interpret(response: str | None, *, axis: str | None, verdict: str | None = None,
              prior: dict | None = None) -> tuple[list[dict], bool]:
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
    for row in visible:
        if row.get("axis") != axis or not valid_file(row["file"], row["line"]):
            gap = True
        row["axis"] = axis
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
    return interpret(response, axis=axis, verdict=verdict,
                     prior=ledger.assigned(history, path, adjudications=context.get("prior_adjudications", ())) if history else None)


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
