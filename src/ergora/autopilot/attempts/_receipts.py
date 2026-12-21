"""Verify completed leaves against the original Agent run or tool operation."""

from collections import Counter
from pathlib import Path

from ergora.agents import run_inspection
from ergora.autopilot.attempts import _agent_receipts, tool_nodes
from ergora.autopilot.attempts._agent_receipts import ReceiptVerificationError, VerifiedLeafReceipt
from ergora.autopilot.inputs import _provenance
from ergora.autopilot.policy import profiles
from ergora.autopilot.state import _checkpoints, _events, _records, _rounds
from ergora.evidence import agent_sources
from ergora.identity import sha256
from ergora.review import findings, tiering
from ergora.storage import blobs
from ergora.storage.assets import canonical_json_bytes, decode_record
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
    if isinstance(dispatch.get("experiment_catalog"), dict):
        node["experiment_catalog"] = dict(dispatch["experiment_catalog"])
    if type(dispatch.get("catalog_count")) is int:
        node["catalog_count"] = dispatch["catalog_count"]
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
            nodes = {**view["node_states"], path: _review_attempt_node(dispatch, end)}
            if slots := _rounds.trial_slots(view):
                writer_id = (retry.get("preserved_attempts") or {}).get(slots.writer)
                if (
                    isinstance(writer_id, str)
                    and nodes.get(slots.writer, {}).get("last_run_id") != writer_id
                    and isinstance(retained := (view.get("sprint_attempts") or {}).get(writer_id), dict)
                ):
                    item = decode_record(blobs.get_blob(state, retained["snapshot"]))
                    if (
                        item.get("run_id") == view["run_id"]
                        and item.get("round") == number
                        and item.get("node") == slots.writer
                        and isinstance(item.get("state"), dict)
                        and item["state"].get("last_run_id") == writer_id
                    ):
                        nodes[slots.writer] = item["state"]
            view["node_states"] = nodes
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


def _verify_rejected_response(directory, run, leaf, dispatch, failure, retry):
    path, attempt = leaf["path"], retry["agent_run_id"]
    if (not leaf["readonly_safe"] or "capability" in leaf or "owner_clock" in run
            or any(row.get("round") != retry["round"] or row.get("agent_run_id") != attempt for row in (dispatch, failure))
            or failure.get("status") != "failed" or not dispatch.get("timeout_grant")):
        raise ValueError(f"Unmatched response retry for {path}")
    if dispatch.get("used_custom_runner"):
        return None
    state = _records.database(directory)
    original = run_inspection.inspect_run(state, run["project"], attempt)
    record = original["run"]
    kind = _agent_receipts.verify_host_validation_receipt(
        state, original, _agent_receipts.host_verification_policy(run, leaf, dispatch),
    )
    if (record["input_digest"] != dispatch["input_digest"] or kind != failure.get("failure_kind")
            or not _agent_receipts.retryable_response(run, leaf, record)):
        raise ValueError(f"Response retry differs from the original rejection for {path}")
    return record["failure_diagnostic"]


def _journaled_attempts(directory, run, paths):
    leaves = {leaf["path"]: leaf for leaf in run["leaves"]}
    records = {}
    for event in _events._iter_events(directory, expected_epoch=run.get("fencing_epoch")):
        name, details = event["event"], event["details"]
        path = details.get("node")
        if path not in paths:
            continue
        if name in {"leaf_dispatched", "leaf_completed", "leaf_failed"}:
            records[path, name] = details
        elif name == _provenance.RESPONSE_RETRY_EVENT:
            dispatch = records.get((path, "leaf_dispatched"), {})
            failure = records.get((path, "leaf_failed"), {})
            diagnostic = _verify_rejected_response(directory, run, leaves[path], dispatch, failure, details)
            records[path, name] = (dispatch, failure, diagnostic)
    return records


def verify_pending_response_retries(directory: Path, run: dict, *, custom_runner: bool) -> None:
    """Reopen original rejections outside the coordinator lock before sending a replacement."""
    paths = {path for path, node in run["node_states"].items() if node["status"] == "pending"
             and (node.get("retry_context") or {}).get("source") == _provenance.RESPONSE_RETRY_EVENT}
    if not paths:
        return
    records = _journaled_attempts(directory, run, paths)
    for path in paths:
        node = run["node_states"][path]
        context = node["retry_context"]
        dispatch, failure, diagnostic = records.get((path, _provenance.RESPONSE_RETRY_EVENT), ({}, {}, None))
        if (dispatch.get("used_custom_runner") is not custom_runner or dispatch.get("round") != run["round"]
                or context.get("round") != run["round"] or context.get("previous_run_id") != dispatch.get("agent_run_id")
                or context.get("failure_kind") != failure.get("failure_kind")
                or (not custom_runner and context.get("failure_diagnostic") != diagnostic)
                or (dispatch is records.get((path, "leaf_dispatched")) and node.get("timeout_grant") != dispatch["timeout_grant"])):
            raise ValueError(f"Pending response retry differs from its failed attempt for {path}")


def verify_journaled_attempts(directory: Path, run: dict, paths: set[str]) -> None:
    """Match each current receipt and host-check snapshot to the actual send and completion."""
    if not paths:
        return
    records = _journaled_attempts(directory, run, paths)
    required_checks = {leaf["path"] for leaf in run["leaves"] if leaf.get("required_host_check")}
    for path in paths:
        node = run["node_states"][path]
        dispatch = records.get((path, "leaf_dispatched"), {})
        end = records.get((path, "leaf_completed"), {})
        _verify_attempt_pair(path, dispatch, end)
        _verify_completion(path, node, end)
        if (dispatch.get("task_sha256") != node.get("last_task_sha256")
                or dispatch.get("used_custom_runner") is not node.get("used_custom_runner")):
            raise ValueError(f"Completed leaf {path} differs from its original task or runner")
        if path in required_checks or "host_checks_sha256" in dispatch:
            digest = dispatch.get("host_checks_sha256")
            if not sha256(digest) or digest != run.get("dispatched_host_checks_by_attempt", {}).get(node["last_run_id"]):
                raise ValueError(f"Completed leaf {path} differs from its original host check snapshot")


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
    return (any(d.get("decision_card", {}).get("kind") == "assumption_challenge" for d in run.get("decision_history", ()))
            or findings.engineering(run.get("workflow")) or any(findings.is_engineering_review_leaf(leaf) for leaf in run["leaves"])
            or has_review_retry(run))


def verify_decision_receipts(directory: Path, run: dict, *, custom_runner: bool = False,
                             proposed_retry: dict | None = None) -> dict[str, dict]:
    """Verify committed decisions and derive any proposed retry contexts from the same journal snapshot."""
    events = _events._iter_events(directory, expected_epoch=run.get("fencing_epoch"))
    releases = [entry for entry in run.get("decision_history") or ()
                if isinstance(entry, dict) and entry.get("action") == "continue_specialists"]
    pending = run.get("pending_decision") or {}
    if proposed_retry is None and not has_review_retry(run) and not releases and "continue_specialists" not in pending.get("options", ()):
        _provenance.verify_decision_history(run, events)
        return {}
    if custom_runner and any(entry["round"] == run["round"] for entry in releases):
        raise ValueError("Specialist continuation requires the native runner")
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
    attempts = _replay_review_decisions(state, run, leaves, journal)
    return _retry_contexts(state, run, leaves, proposed_retry, attempts) if proposed_retry is not None else {}


def _replay_reopen(name, details, contexts, pending):
    """Mirror reset_node_outcome for interruptions of a pending replacement in this round."""
    if name == "failed_leaves_retried":
        # Retrying a failed replacement installs its own failure context.
        for target in details.get("retried_leaves") or ():
            contexts.pop(target, None)
            pending[target] = details
    elif name in (*_provenance.QUOTA_REOPEN_EVENTS, "budget_extended", *_provenance.AUTO_RETRY_EVENTS):
        for target in details.get("reopened_leaves", (details.get("node"),)):
            pending[target] = details


def _record_completion(attempts, path, details):
    dispatch, prior = attempts.get(path, ({}, {}))
    if prior or not dispatch:
        raise ValueError(f"Review retry has a duplicate or unmatched completion for {path}")
    _verify_attempt_pair(path, dispatch, details)
    attempts[path] = (dispatch, details)


def _verify_triage_release(run, waiting, decision, attempts):
    """Match the original pause before any specialist dispatch, even on cold replay."""
    card = decision.get("decision_card")
    triage = attempts.get(tiering.TRIAGE_LEAF, ({}, {}))[1]
    if (not findings.triaged(run["workflow"]) or not isinstance(card, dict) or card.get("kind") != "triage_short_circuit"
            or canonical_json_bytes(card) != canonical_json_bytes(waiting.get("decision_card"))
            or waiting.get("kind") != "final_acceptance" or "continue_specialists" not in waiting.get("options", ())
            or any(waiting.get(key) != decision.get(key) for key in ("decision_id", "round", "node", "phase"))
            or decision.get("node") != profiles.FINAL_ACCEPT_GATE or decision.get("phase") != "after"
            or card.get("packet_sha256") != run["initial_context"]["review_packet"]["packet_sha256"]
            or card.get("round") != decision["round"] or triage.get("round") != decision["round"]
            or card.get("triage_attempt_id") != triage.get("agent_run_id") or triage.get("verdict") != "request-changes"
            or card.get("skipped_leaves") != _rounds.specialist_paths(run["leaves"])
            or any(attempts.get(path, ({}, {}))[0].get("round") == decision["round"] for path in tiering.FULL_LEAVES)):
        raise ValueError("Specialist continuation differs from the original triage checkpoint")
    return {tiering.TRIAGE_LEAF: card["triage_attempt_id"]}


def _replay_review_decisions(state, run, leaves, journal):
    attempts, contexts, pending, preserved = {}, {}, {}, {}
    waiting, release, extension = {}, None, None
    for event in journal:
        name, details = event["event"], event["details"]
        path = details.get("node")
        if name == "checkpoint_waiting":
            waiting = details
        elif name == "decision_recorded" and details.get("action") == "continue_specialists":
            preserved = _verify_triage_release(run, waiting, details, attempts)
            waiting, release = {}, details["decision_card"]
        elif name == "round_started":
            for target, reopen in pending.items():
                if not _checkpoints.archived_pending_reopen(run, target, reopen["round"], reopen, journal):
                    raise ValueError("Missing terminal dispatch after retry")
            contexts, pending, preserved = {}, {}, {}
            release, extension = None, None
        elif name == _provenance.REVIEW_RETRY_EVENT:
            contexts = _retry_contexts(state, run, leaves, details, attempts)
            pending = {target: details for target in contexts}
            preserved = dict(details["preserved_attempts"])
        elif name == "challenge_resolved" and details.get("action") == "amend_contract":
            if slots := _rounds.trial_slots(run):
                revision = next(
                    (
                        item for item in run.get("contract_revisions", ())
                        if isinstance(item, dict)
                        and item.get("revision_sha256") == details.get("revision_sha256")
                        and item.get("decision_id") == details.get("decision_id")
                        and item.get("challenge_sha256") == details.get("challenge_sha256")
                    ),
                    None,
                )
                if revision is not None:
                    reopened = [slots.reviewer]
                    if (revision.get("grade") or {}).get("needs_remeasurement"):
                        reopened.append(slots.writer)
                    for target in reopened:
                        preserved.pop(target, None)
                        contexts.pop(target, None)
                        pending.pop(target, None)
                        attempts.pop(target, None)
        elif name == "trial_writer_reopened":
            if (slots := _rounds.trial_slots(run)) and details.get("node") == slots.writer:
                preserved.pop(slots.writer, None)
                contexts.pop(slots.writer, None)
                pending.pop(slots.writer, None)
                attempts.pop(slots.writer, None)
        elif name == "leaf_completed":
            _record_completion(attempts, path, details)
            contexts.pop(path, None)
        elif name in ("leaf_dispatched", "leaf_failed"):
            if path in preserved:
                raise ValueError(f"Review retry unexpectedly reopened a preserved leaf {path}")
            pending.pop(path, None)
            attempts[path] = (details if name == "leaf_dispatched" else {}, {})
        else:
            if name == "budget_extended" and release and event.get("decision_id"):
                extension = details["updated_budget"]
            _replay_reopen(name, details, contexts, pending)
    checkpoint = run.get("pending_decision") or {}
    if "continue_specialists" in checkpoint.get("options", ()):
        _verify_triage_release(run, waiting, checkpoint, attempts)
        release = checkpoint["decision_card"]
    if release is not None:
        # A specialist checkpoint may interrupt the round after some of the original grant was spent.
        grant = attempts[tiering.TRIAGE_LEAF][0]["dispatch_budget"]
        limits = extension or grant
        balance = release["remaining_budget"]
        if (run["round"] != release["round"] or grant["max_rounds"] != release["round"] + balance["rounds_after_current"]
                or any(run["config"]["budget"][key] != limits[key] for key in ("wall_seconds", "max_rounds"))
                or grant["wall_seconds"] - run["execution_elapsed_seconds"] > balance["wall_seconds"]):
            raise ValueError("Specialist continuation no longer matches the released work or remaining budget")
    _verify_current_completions(run, attempts)
    pending_reviews = {path: contexts[path] for path in pending if path in contexts}
    _verify_retry_state(state, run, leaves, pending_reviews, preserved)
    return attempts
