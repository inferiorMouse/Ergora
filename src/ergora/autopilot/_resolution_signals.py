"""Derive a repair lesson from the completed observer's authenticated attempts."""

import json

from ergora.autopilot import _agent_receipts, _rounds, _settlement
from ergora.autopilot.workspace import identity
from ergora.definitions import graph_contracts
from ergora.improvement import memory
from ergora.storage.assets import parse_json


def _eligible(attempt: dict) -> bool:
    text = _agent_receipts.response_text(attempt["result"])
    if not text or not text.lstrip().startswith(("{", "[")):
        return True
    try:
        if len(text.encode()) > _agent_receipts.MAX_RESULT_BYTES:
            return False
        payload = parse_json(text, "Resolution evidence", bounded=True, finite=True)
    except json.JSONDecodeError:
        # Bracketed log prefixes such as "[OK] fixed" are plain text.
        return text.lstrip().startswith("[") and not text.lstrip()[1:].lstrip().startswith("{")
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


def _committed(receipt: dict, base: str) -> bool:
    head = receipt.get("round_end_head")
    check = receipt.get("acceptance_check")
    return (receipt.get("git_observations_ok") is True and identity.verified_clean(receipt)
            and not receipt.get("native_interruption")
            and _rounds.capture_complete(receipt)
            and (check is None or check.get("passed") is True)
            and receipt.get("baseline_head") == base and memory.valid_commit(head) and head != base
            and bool(receipt.get("commits_since_baseline") or receipt.get("diff_paths")))


def _approved(writer: dict, review: dict) -> bool:
    if not _eligible(writer) or not _eligible(review):
        return False
    receipt = review["receipt"]
    start, end = writer.get("round"), review.get("round")
    return (type(start) is int and type(end) is int and 1 <= start <= end
            and writer["receipt"].get("role") != "reviewer"
            and receipt.get("verdict") == "approve" and receipt.get("role") == "reviewer"
            and receipt.get("result_sha256") == review["output_sha256"]
            and receipt.get("result_relpath") == f"runs/{receipt['agent_run_id']}/result.json")


def _accepted_change(run: dict, writer: str, review: dict) -> bool:
    report = run["acceptance_report"]
    command = report.get("acceptance_command")
    if report.get("all_reviews_approved") is not True or (command is not None and command.get("passed") is not True):
        return False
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
            and not trial.get("evidence_incomplete") and not settlement.get("evidence_incomplete")
            and not settlement.get("abandoned_ref") and not settlement.get("downgrade_reason"))


def extract(run: dict, completed: dict, scope: dict) -> list[dict]:
    """Use only the final accepted workspace change, never a benchmark seed or a discarded trial."""
    if "benchmark" in run["config"].get("loop", {}):
        return []
    leaves, nodes = run["leaves"], run["node_states"]
    writers = [leaf for leaf in leaves if identity.workspace_authorized(run["config"], leaf)
               or nodes[leaf["path"]].get("workspace_receipt") is not None]
    if len(writers) != 1 or writers[0]["role"] == "reviewer":
        return []
    writer, = writers
    path = writer["path"]
    receipt = nodes[path]["workspace_receipt"]
    if not _committed(receipt, scope["commit"]):
        return []
    attempts = {leaf["path"]: completed["attempts"][nodes[leaf["path"]]["last_run_id"]] for leaf in leaves}
    ancestors = graph_contracts.ancestors_map(leaves)
    reviewers = [leaf["path"] for leaf in leaves if graph_contracts.is_required_reviewer(leaf)
                 and graph_contracts.is_independent_reviewer(writer, leaf) and path in ancestors[leaf["path"]]]
    upstream = sorted(leaf["path"] for leaf in leaves if leaf["path"] in ancestors[path]
                      and leaf["role"] != "reviewer" and "capability" not in leaf)
    diagnosis = next((text for name in upstream if _eligible(attempts[name]) and (text := _summary(attempts[name]))),
                     _summary(attempts[path]))
    for name in sorted(reviewers):
        review = attempts[name]
        if not _approved(attempts[path], review) or not _accepted_change(run, path, review):
            continue
        if diagnosis and (resolution := _summary(review)):
            source = review["receipt"]
            return [{"category": "verified_resolution", "base_commit": scope["commit"],
                     "head_commit": receipt["round_end_head"], "review_attempt": source["agent_run_id"],
                     "diagnosis": diagnosis, "resolution": resolution,
                     "source": {"uri": source["result_relpath"], "revision": source["result_sha256"]}}]
    return []
