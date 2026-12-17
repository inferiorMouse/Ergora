"""Verify completed leaves against the original Agent run or tool operation."""

from collections import Counter
from pathlib import Path

from ergora.autopilot.attempts import _agent_receipts, tool_nodes
from ergora.autopilot.attempts._agent_receipts import ReceiptVerificationError, VerifiedLeafReceipt
from ergora.autopilot.inputs import _provenance
from ergora.autopilot.policy import profiles
from ergora.autopilot.state import _checkpoints, _events, _records
from ergora.evidence import agent_sources
from ergora.review import findings, tiering
from ergora.storage.assets import canonical_json_bytes
from ergora.storage.state import State


def verify_leaf(state: State, run: dict, leaf: dict) -> VerifiedLeafReceipt:
    if "capability" not in leaf:
        return _agent_receipts.verify_agent_leaf(state, run, leaf)
    path = leaf["path"]
    node = _agent_receipts.completed_node(run, path)
    run_id = node["last_run_id"]
    try:
        record, result = tool_nodes.inspect(state, run, leaf, node["tool_attempt"])
        document = tool_nodes.document(record, result)
        digest = agent_sources.sha(document)
        if node["tool_attempt"]["agent_run_id"] != run_id or node["tool_attempt"]["input_digest"] != node["last_input_digest"] or digest != node["output_sha256"]:
            raise ValueError("Tool receipt differs from its original attempt")
    except (KeyError, ValueError, OSError) as error:
        raise ReceiptVerificationError(path, str(error)) from error
    receipt = {"node": path, "short_node": leaf["short_path"], "role": "tool", "agent_run_id": run_id,
               "input_digest": node["last_input_digest"], "result_sha256": digest, "verdict": None,
               "summary": document["summary"], "verified": True, "capability": leaf["capability"]}
    return VerifiedLeafReceipt(receipt, document, {"request": {"task_sha256": node["last_input_digest"]},
                               "leaf_envelope": {"upstream": record["upstream"]}}, b"", record["round"])


def _review_retry_context(number: int, attempt: str, diagnostic: dict) -> dict:
    return {"round": number, "previous_run_id": attempt, "failure_kind": "review_contract_gap",
            "reason": diagnostic["kind"], "failure_diagnostic": diagnostic}


def _verify_attempt_pair(path: str, dispatch: dict, end: dict) -> None:
    if (dispatch.get("node") != path or end.get("node") != path or type(dispatch.get("round")) is not int
            or type(end.get("round")) is not int or end["round"] != dispatch["round"]
            or end.get("agent_run_id") != dispatch.get("agent_run_id") or end.get("input_digest") != dispatch.get("input_digest")
            or not isinstance(dispatch.get("dispatch_budget"), dict)):
        raise ValueError("Review retry differs from the original read-only Agent attempt")


def _review_attempt_node(dispatch: dict, end: dict) -> dict:
    node = {"status": "completed", "completed_round": dispatch["round"], "last_run_id": dispatch["agent_run_id"],
            "dispatch_budget": dispatch["dispatch_budget"], "last_input_digest": dispatch["input_digest"],
            "output_sha256": end["output_sha256"], "verdict": end["verdict"], "elapsed_seconds": end["elapsed_seconds"],
            "prompt_bytes": end["resource_meter"]["prompt_bytes"]}
    if dispatch.get("grant_sha256"):
        node["grant_sha256"] = dispatch["grant_sha256"]
    return node


def verify_replaced_review(state: State, run: dict, leaf: dict, retry: dict,
                           events: tuple[dict, dict] | None = None) -> tuple[dict, VerifiedLeafReceipt]:
    """Reopen a discarded result from its journal pair or an already archived round."""
    path = leaf["path"]
    same_round = events is not None and events[0].get("round") == retry["round"]
    number = retry["round"] if same_round else retry["round"] - 1
    original = next((item for item in (*run["round_history"], run) if item["round"] == number), None)
    if original is None or "owner_clock" in run or not leaf["readonly_safe"] or leaf["role"] != "reviewer":
        raise ValueError("Review retry requires a read-only reviewer in the original round")
    view = {**run, **original}
    if events:
        dispatch, end = events
        _verify_attempt_pair(path, dispatch, end)
        if same_round:
            view["node_states"] = {**view["node_states"], path: _review_attempt_node(dispatch, end)}
        else:
            _verify_completion(path, view["node_states"][path], end)
    if view["node_states"][path]["last_run_id"] != retry["previous_attempts"][path]:
        raise ValueError("Review retry differs from the original read-only Agent attempt")
    verified = _agent_receipts.verify_agent_leaf(state, view, leaf, replaced_review=True)
    if verified.receipt.get("review_contract_gap") is not True:
        raise ValueError("Reopened review has no verified contract gap")
    return view, verified


def _verify_completion(path: str, node: dict, end: dict) -> None:
    """Bind a paired journal completion to the node holding its original receipt."""
    if not end:
        raise ValueError(f"Review retry lacks its original dispatch and completion for {path}")
    if (node["status"] != "completed" or node["last_run_id"] != end["agent_run_id"]
            or node["completed_round"] != end["round"] or node["last_input_digest"] != end.get("input_digest")
            or node["output_sha256"] != end.get("output_sha256") or node["verdict"] != end.get("verdict")):
        raise ValueError(f"Review retry does not match the latest completed attempt for {path}")


def _retry_contexts(state, run, leaves, details, attempts):
    previous, preserved = details["previous_attempts"], details["preserved_attempts"]
    executed = previous.keys() | preserved.keys()
    if findings.triaged(run["workflow"]) and tiering.TRIAGE_LEAF in previous:
        executed |= tiering.FULL_LEAVES
    if executed != leaves.keys():
        raise ValueError("Review retry does not account for every admitted leaf")
    if any(attempts.get(path, ({}, {}))[1].get("agent_run_id") != attempt for path, attempt in preserved.items()):
        raise ValueError("Review retry retained attempts differ from the completion journal")
    pending = {}
    for path, attempt in previous.items():
        dispatch, end = attempts.get(path, ({}, {}))
        if not dispatch or end.get("agent_run_id") != attempt:
            raise ValueError("Review retry lacks its original dispatch and completion")
        _, original = verify_replaced_review(state, run, leaves[path], details, (dispatch, end))
        del attempts[path]
        pending[path] = _review_retry_context(details["round"], attempt, original.receipt["review_contract_diagnostic"])
    return pending


def _verify_current_completions(run, attempts):
    # A replacement may have completed before a checkpoint on the next reopened leaf.
    for path, node in run["node_states"].items():
        _, end = attempts.get(path, ({}, {}))
        if node["status"] != "completed" and end.get("round") != run["round"]:
            continue
        _verify_completion(path, node, end)


def _verify_retry_state(state, run, leaves, pending, preserved):
    for path, expected in pending.items():
        node = run["node_states"][path]
        if (node["status"] != "pending" or node["last_run_id"] is not None
                or canonical_json_bytes(node.get("retry_context")) != canonical_json_bytes(expected)):
            raise ValueError(f"Review retry context for {path} differs from its original attempt")
    for path, attempt in preserved.items():
        node = run["node_states"][path]
        if node["status"] != "completed" or node["last_run_id"] != attempt:
            raise ValueError(f"Review retry did not preserve the completed attempt for {path}")
        if run["status"] == "running":
            verify_leaf(state, run, leaves[path])


def has_review_retry(run: dict, *, number: int | None = None) -> bool:
    history = run.get("decision_history")
    return isinstance(history, list) and any(
        entry.get("action") == "retry" and entry.get("node") == profiles.FINAL_ACCEPT_GATE
        and (number is None or entry.get("round") == number)
        for entry in history if isinstance(entry, dict)
    )


def requires_review_journal(run: dict) -> bool:
    """Include nested review contracts even when the root workflow has no contract."""
    return (findings.engineering(run.get("workflow")) or any(findings.is_engineering_review_leaf(leaf) for leaf in run["leaves"])
            or has_review_retry(run))


def verify_decision_receipts(directory: Path, run: dict, *, custom_runner: bool = False,
                             proposed_retry: dict | None = None) -> dict[str, dict]:
    """Verify committed decisions and derive any proposed retry contexts from the same journal snapshot."""
    events = _events._iter_events(directory, expected_epoch=run.get("fencing_epoch"))
    if proposed_retry is None and not has_review_retry(run):
        _provenance.verify_decision_history(run, events)
        return {}
    if custom_runner and (proposed_retry is not None or has_review_retry(run, number=run["round"])):
        raise ValueError("Review contract retry requires the native runner")
    journal = list(events)
    _provenance.verify_decision_history(run, journal)
    state = _records.database(directory)
    leaves = {leaf["path"]: leaf for leaf in run["leaves"]}
    if any(event.get("run_id") != run["run_id"] for event in journal):
        raise ValueError("Foreign event in review retry journal")
    counts = Counter(event["details"].get("node") for event in journal if event["event"] == "leaf_dispatched")
    if counts != Counter({path: run["node_states"][path]["attempts"] for path in leaves}):
        raise ValueError("Review retry attempt counts differ from the dispatch journal")
    attempts = _replay_review_retries(state, run, leaves, journal)
    return _retry_contexts(state, run, leaves, proposed_retry, attempts) if proposed_retry is not None else {}


def _replay_reopen(name, details, contexts, pending):
    """Mirror reset_node_outcome for interruptions of a pending replacement in this round."""
    if name == "failed_leaves_retried":
        # Retrying a failed replacement installs its own failure context.
        for target in details.get("retried_leaves") or ():
            contexts.pop(target, None)
            pending[target] = details
    elif name in (*_provenance.QUOTA_REOPEN_EVENTS, "budget_extended", "transport_retry"):
        for target in details.get("reopened_leaves", (details.get("node"),)):
            pending[target] = details


def _record_completion(attempts, path, details):
    dispatch, prior = attempts.get(path, ({}, {}))
    if prior or not dispatch:
        raise ValueError(f"Review retry has a duplicate or unmatched completion for {path}")
    _verify_attempt_pair(path, dispatch, details)
    attempts[path] = (dispatch, details)


def _replay_review_retries(state, run, leaves, journal):
    attempts, contexts, pending, preserved = {}, {}, {}, {}
    for event in journal:
        name, details = event["event"], event["details"]
        path = details.get("node")
        if name == "round_started":
            for target, reopen in pending.items():
                if not _checkpoints.archived_pending_reopen(run, target, reopen["round"], reopen, journal):
                    raise ValueError("Missing terminal dispatch after retry")
            contexts, pending, preserved = {}, {}, {}
        elif name == _provenance.REVIEW_RETRY_EVENT:
            contexts = _retry_contexts(state, run, leaves, details, attempts)
            pending = {target: details for target in contexts}
            preserved = details["preserved_attempts"]
        elif name == "leaf_completed":
            _record_completion(attempts, path, details)
            contexts.pop(path, None)
        elif name in ("leaf_dispatched", "leaf_failed"):
            if path in preserved:
                raise ValueError(f"Review retry unexpectedly reopened a preserved leaf {path}")
            pending.pop(path, None)
            attempts[path] = (details if name == "leaf_dispatched" else {}, {})
        else:
            _replay_reopen(name, details, contexts, pending)
    _verify_current_completions(run, attempts)
    pending_reviews = {path: contexts[path] for path in pending if path in contexts}
    _verify_retry_state(state, run, leaves, pending_reviews, preserved)
    return attempts
