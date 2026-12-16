"""Derive a repair lesson from the completed observer's authenticated attempts."""

import json
import re

from ergora.autopilot.attempts import _agent_receipts, _completion
from ergora.autopilot.settlement import _settlement
from ergora.autopilot.state import _rounds
from ergora.autopilot.workspace.git import identity
from ergora.definitions import graph_contracts
from ergora.evidence.workspace import capture_complete
from ergora.improvement import memory
from ergora.storage.assets import parse_json


def response_eligible(attempt: dict) -> bool:
    text = _agent_receipts.response_text(attempt["result"])
    if not text or not text.lstrip().startswith(("{", "[")):
        return True
    try:
        if len(text.encode()) > _agent_receipts.MAX_RESULT_BYTES:
            return False
        payload = parse_json(text, "Resolution evidence", bounded=True, finite=True)
        json.dumps(payload, ensure_ascii=False).encode()  # Reject escaped lone surrogates before trial projection.
    except json.JSONDecodeError:
        # Bracketed log prefixes such as "[OK] fixed" are plain text.
        return re.match(r"\s*\[[A-Za-z][\w.-]*\](?:\s|$)", text) is not None
    except (ValueError, RecursionError):
        return False
    return isinstance(payload, dict) and not _agent_receipts.evidence_exclusion(payload)


def _summary(attempt: dict) -> str:
    text = attempt["receipt"].get("summary")
    if not isinstance(text, str) or text == "(completed)":
        return ""
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    raw = cleaned.encode()
    return cleaned if len(raw) <= 400 else raw[:397].decode(errors="ignore").rstrip() + "..."


def _change_rejection(receipt: dict, base: str) -> str | None:
    head = receipt.get("round_end_head")
    if (receipt.get("git_observations_ok") is not True or not identity.verified_clean(receipt)
            or receipt.get("native_interruption") or not capture_complete(receipt)
            or receipt.get("baseline_head") != base or not memory.valid_commit(head)
            or not memory.valid_workspace_artifact(receipt.get("artifact_uri"), receipt.get("artifact_sha256"))):
        return "incomplete-evidence"
    metrics = receipt.get("change_metrics")
    row = metrics.get("cumulative") if isinstance(metrics, dict) else None
    if (not isinstance(row, dict) or row.get("status") != "ok" or row.get("base") != base or row.get("head") != head
            or type(row.get("files")) is not int or row["files"] < 0 or not memory.valid_digest(row.get("inventory_sha256"))):
        return "incomplete-evidence"
    if head == base or row["files"] == 0:
        return "no-change"
    return None


def _host_rejection(run: dict, receipt: dict) -> str | None:
    admission = run["admission"]
    check = receipt.get("acceptance_check")
    command = run["acceptance_report"].get("acceptance_command")
    if (admission.get("acceptance_command") is None or not admission.get("acceptance_command_sha256")
            or check is None or command is None):
        return "host-acceptance-not-configured"
    spec = admission["acceptance_command"]
    if (not isinstance(spec, dict) or not memory.valid_digest(admission["acceptance_command_sha256"])
            or not isinstance(command, dict) or command.get("passed") is not True
            or not _completion.acceptance_report_matches(command, spec)):
        return "host-acceptance-failed"
    try:
        passed = _completion.producer_acceptance_passed(receipt, spec, "Workspace producer")
    except ValueError:
        return "host-acceptance-failed"
    return None if passed else "host-acceptance-failed"


def _approved(writer: dict, review: dict) -> bool:
    receipt = review["receipt"]
    start, end = writer.get("round"), review.get("round")
    return (type(start) is int and type(end) is int and 1 <= start <= end
            and writer["receipt"].get("role") != "reviewer"
            and receipt.get("verdict") == "approve" and receipt.get("role") == "reviewer"
            and receipt.get("result_sha256") == review["output_sha256"]
            and receipt.get("result_relpath") == f"runs/{receipt['agent_run_id']}/result.json")


def _accepted_change(run: dict, writer: str, review: dict) -> bool:
    report = run["acceptance_report"]
    settlement = run.get("settlement")
    trial = review["receipt"].get("trial")
    slots = _rounds.trial_slots(run)
    if not slots:
        return settlement is None and trial is None and run.get("working_incumbent_head") is None
    if not settlement or not trial or (slots.writer, slots.reviewer) != (writer, review["node"]):
        return False
    # Incident projection already matched the settlement to the sealed capture and original trial.
    _settlement.verify_settled_incumbent(run, report)
    return (settlement["candidate_disposition"] == trial["candidate_disposition"] == "advance_incumbent"
            and not settlement.get("abandoned_ref") and not settlement.get("downgrade_reason"))


def _reviewed_signal(run: dict, completed: dict, writer: dict, receipt: dict) -> tuple[list[dict], str | None]:
    leaves, nodes, path = run["leaves"], run["node_states"], writer["path"]
    attempts = {leaf["path"]: completed["attempts"][nodes[leaf["path"]]["last_run_id"]] for leaf in leaves}
    ancestors = graph_contracts.ancestors_map(leaves)
    reviewers = [leaf["path"] for leaf in leaves if graph_contracts.is_required_reviewer(leaf)
                 and graph_contracts.is_independent_reviewer(writer, leaf) and path in ancestors[leaf["path"]]]
    upstream = sorted(leaf["path"] for leaf in leaves if leaf["path"] in ancestors[path]
                      and leaf["role"] != "reviewer" and "capability" not in leaf)
    diagnosis = next((text for name in upstream if response_eligible(attempts[name]) and (text := _summary(attempts[name]))),
                     _summary(attempts[path]))
    if (not response_eligible(attempts[path]) or (run.get("settlement") or {}).get("evidence_incomplete")
            or any(not response_eligible(attempts[name]) or (attempts[name]["receipt"].get("trial") or {}).get("evidence_incomplete")
                   for name in reviewers)):
        return [], "incomplete-evidence"
    if run["acceptance_report"].get("all_reviews_approved") is not True:
        return [], "review-not-approved"
    reason = "review-not-approved"
    for name in sorted(reviewers):
        review = attempts[name]
        if not _approved(attempts[path], review):
            continue
        reason = "no-eligible-signal"
        if not _accepted_change(run, path, review) or not diagnosis or not (resolution := _summary(review)):
            continue
        source = review["receipt"]
        proof = {"head_commit": receipt["round_end_head"], "workspace_artifact_uri": receipt["artifact_uri"],
                 "workspace_artifact_sha256": receipt["artifact_sha256"],
                 "acceptance_command_sha256": run["admission"]["acceptance_command_sha256"],
                 "review_attempt": source["agent_run_id"]}
        return [{"category": "verified_resolution", "base_commit": receipt["baseline_head"],
                 "head_commit": proof["head_commit"], "review_attempt": proof["review_attempt"],
                 "resolution_proof": proof, "diagnosis": diagnosis, "resolution": resolution,
                 "source": {"uri": source["result_relpath"], "revision": source["result_sha256"]}}], None
    return [], reason


def extract_with_reason(run: dict, completed: dict, scope: dict) -> tuple[list[dict], str | None]:
    """Promote only a host-verified final change with independent approval."""
    if "benchmark" in run["config"].get("loop", {}):
        return [], "no-eligible-signal"
    nodes = run["node_states"]
    writers = [leaf for leaf in run["leaves"] if identity.workspace_authorized(run["config"], leaf)
               or nodes[leaf["path"]].get("workspace_receipt") is not None]
    if len(writers) != 1 or writers[0]["role"] == "reviewer":
        return [], "no-eligible-signal"
    writer, = writers
    receipt = nodes[writer["path"]].get("workspace_receipt")
    if not isinstance(receipt, dict):
        return [], "incomplete-evidence"
    if reason := _change_rejection(receipt, scope["commit"]) or _host_rejection(run, receipt):
        return [], reason
    return _reviewed_signal(run, completed, writer, receipt)
