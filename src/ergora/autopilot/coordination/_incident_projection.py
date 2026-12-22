"""Read immutable round and attempt evidence without advancing an Autopilot run."""

import math
import os
from collections import Counter
from pathlib import Path
from typing import Any, TypedDict

from ergora.agents.attempts import run_delivery
from ergora.autopilot.attempts import _agent_receipts, _completion, _receipts
from ergora.autopilot.coordination import _scheduler
from ergora.autopilot.dispatch import _external_wait
from ergora.autopilot.inputs import _admission, _provenance
from ergora.autopilot.settlement import _pauses, _resolution_signals
from ergora.autopilot.state import (
    _checkpoints,
    _events,
    _measurement_history,
    _owner_receipts,
    _projections,
    _records,
    _rounds,
    _store,
    external_ops,
)
from ergora.autopilot.workspace.git import identity
from ergora.autopilot.workspace.receipts import seal
from ergora.definitions import graph_contracts, workflows
from ergora.identity import sha256_bytes
from ergora.improvement import lessons
from ergora.review import ledger
from ergora.storage import assets
from ergora.storage.state import State

REOPEN_EVENTS = _provenance.AUTO_RETRY_EVENTS | _provenance.QUOTA_REOPEN_EVENTS | {"failed_leaves_retried", "budget_extended"}
_INVALID = (ValueError, OSError, KeyError, TypeError, IndexError, RecursionError)


class IncidentProjection(TypedDict):
    run_id: str
    project: str
    status: str
    fencing_epoch: int
    attempts: list[dict]
    settlements: list[dict]
    captures: list[dict]
    completeness: str
    workflow_digest: str | None
    workflow_digests: dict[str, str]
    agent_digests: dict[str, str]
    dispatched_leaves: list[str]
    skill_digests: dict[str, dict[str, str]]
    skill_sources: dict[str, dict[str, str]]
    indexed_skills_unread: dict[str, dict[str, str]]
    artifact_ids: dict[str, str]
    outcome: dict
    execution_authorized: bool


def _capture(directory, run, item, node=None):
    """Check a writer against its seal even when a retry replaced the saved node."""
    attempt = item["attempt"]
    artifact = (node or {}).get("workspace_artifact")
    receipt = (node or {}).get("workspace_receipt")
    result = seal.inspect_round_capture_readonly(
        directory, instance=item["node"], agent_run_id=attempt,
        expected_round=item["round"], expected_workspace_dir=run.get("config", {}).get("workspace_dir"),
        expected_artifact_sha256=(artifact or {}).get("sha256"),
    )
    capture = {key: item[key] for key in ("node", "attempt", "round")}
    capture["status"] = result["status"]
    if result["status"] == "verified":
        if node is not None and (result["artifact"] != artifact or result["receipt"] != receipt):
            capture["status"] = "mismatch"
        else:
            capture["sha256"] = result["artifact"]["sha256"]
    absent = (result["status"] == "missing_receipt" and artifact is None and receipt is None
              and not result["has_outcome_journal"]
              and not os.path.lexists(directory / "artifacts/workspace" / f"ws-{attempt}.md"))
    return capture, absent


def _capture_expected(run, leaves, path, node):
    if node.get("workspace_receipt") or node.get("workspace_artifact"):
        return True
    # Suspended and actively executing writers seal their captures only at settlement.
    if node.get("status") in ("dispatched", external_ops.WAITING) and any(
        entry["agent_run_id"] == node["last_run_id"] and entry["node"] == path
        for entry in _store.active_in_flight_list(run)
    ):
        return False
    return path in leaves and identity.workspace_authorized(run.get("config", {}), leaves[path])


def _inventory(directory, run, projection):
    seen, absent = set(), set()
    leaves = {leaf["path"]: leaf for leaf in run.get("leaves", [])}
    for entry in (*run.get("round_history", []), run):
        retained = ((path, node) for _, path, node in _measurement_history.retained_views(_records.database(directory), run, entry))
        for path, node in (*retained, *entry.get("node_states", {}).items()):
            if not (attempt := node.get("last_run_id")) or attempt in seen:
                continue
            seen.add(attempt)
            number = node.get("completed_round") if node.get("status") == "completed" else None
            item = {"node": path, "round": number or entry.get("round"), "attempt": attempt,
                    "status": node.get("status"), "prompt_bytes": node.get("prompt_bytes"),
                    "input_digest": node.get("last_input_digest"), "output_sha256": node.get("output_sha256")}
            projection["attempts"].append(item)
            if _capture_expected(run, leaves, path, node):
                capture, empty = _capture(directory, run, item, node)
                if empty:
                    absent.add(attempt)
                projection["captures"].append(capture)
    return absent


def _verify_writer_captures(directory, run, result, failures, absent):
    writers = {leaf["path"] for leaf in run["leaves"] if identity.workspace_authorized(run["config"], leaf)}
    current = {item["attempt"] for item in result["captures"]}
    for attempt, failed in failures.items():
        if attempt in current or failed["node"] not in writers:
            continue
        capture, empty = _capture(directory, run, {"attempt": attempt, **failed})
        if empty:
            absent.add(attempt)
        result["captures"].append(capture)
    # A suspended writer carries its drops forward. Only the resumed attempt publishes a capture.
    no_capture = {aid for aid, failed in failures.items()
                  if failed.get("launched") is False or failed["status"] == external_ops.WAITING}
    omitted = absent & no_capture
    result["captures"] = [item for item in result["captures"] if item["attempt"] not in omitted]
    return all(item["status"] == "verified" and item["attempt"] not in no_capture for item in result["captures"])


def verify_cancelled(ctx, observed, dispatch, budget):
    _, directory, run, leaf, _ = ctx
    orig, supplied = observed["run"], observed["input"]
    if (orig["status"] != "cancelled" or orig["id"] != dispatch["agent_run_id"]
            or orig["project"] != run["project"] or orig["role"] != leaf["role"]
            or not supplied["available"] or orig["input_digest"] != supplied["digest"]
            or supplied["digest"] != dispatch["input_digest"]
            or supplied["request"]["instance"] != leaf["path"]
            or supplied["request"]["preview_sha256"] != run["preview_sha256"]):
        raise ValueError("Cancelled attempt differs from the original dispatch")
    _agent_receipts.read_bound_leaf_task(supplied, run, leaf, dispatch["round"], directory, dispatch_budget=budget)


def failure_observation(state, observed, dispatch, tokens, diagnostic):
    original = observed["run"]
    kind, error = diagnostic
    if original.get("host_validation") and original.get("failure_diagnostic"):
        error = assets.canonical_json_bytes(original["failure_diagnostic"]).decode()
    row = {"node": dispatch["node"], "round": dispatch["round"], "input_digest": dispatch["input_digest"],
           "status": original["status"], "provider_status": observed["stage_timing"]["status"],
           "failure_kind": original.get("failure_kind") or kind, "tokens": tokens,
           "failure_diagnostic": error.encode()[:2048].decode(errors="ignore"),
           "prompt_sha256": observed["prompt"]["sha256"], "stage_timing_sha256": original["stage_timing_sha256"]}
    if digest := original.get("result_sha256"):
        name = Path(original["result"]).name
        if name not in ("result.json", "result.txt"):
            raise ValueError("Invalid failed result name")
        raw = assets.read_regular_bytes(state.root / "runs" / original["id"] / name,
                                        max_bytes=8_388_608, reject_symlink_ancestors=True)
        if sha256_bytes(raw) != digest:
            raise ValueError("Failed result digest mismatch")
        row.update(result_name=name, result_sha256=digest)
    return row


def _artifacts(result, checked):
    root = checked["manifest"]["root"]
    result["workflow_digest"] = root["digest"]
    result["outcome"]["workflow_id"] = root["id"]
    bindings = _admission.leaf_skill_bindings(checked)
    for instance in checked["composition"]["instances"]:
        path = instance["path"]
        if instance["kind"] in ("agent", "workflow"):
            result["artifact_ids"][instance["ref"]["digest"]] = instance["ref"]["id"]
        if instance["kind"] == "workflow":
            result["workflow_digests"][path] = instance["ref"]["digest"]
        if instance["kind"] == "agent":
            result["agent_digests"][path] = instance["ref"]["digest"]
            sources = {item["tree_digest"]: item.get("source_kind", "bundled") for item in bindings.get(path, [])}
            for resource in instance["resources"]:
                if resource["kind"] != "skill" or resource.get("indexed_skill"):
                    continue
                name, digest = resource["skill"]["name"], resource["content_digest"]
                embedded = any(source["uri"] != resource.get("shared_uri") for source in resource["sources"])
                result["skill_digests"].setdefault(path, {})[name] = digest
                result["skill_sources"].setdefault(path, {})[name] = "embedded" if embedded else sources[digest]


def raw_events(directory: Path, run: dict) -> list[dict]:
    events = []
    size = 0
    for seq, event in enumerate(_events._iter_events(directory), 1):
        if (type(event.get("seq")) is not int or event["seq"] != seq or event.get("run_id") != run["run_id"]
                or not isinstance(event.get("details"), dict) or "_truncated" in event["details"]
                or not event.get("timestamp")):
            raise ValueError(f"Incomplete, truncated or foreign raw event at sequence {seq}")
        size += len(assets.canonical_json_bytes(event))
        if size > 8 * 1024 * 1024:
            raise ValueError("Complete raw event stream exceeds observer capacity")
        events.append(event)
    _provenance.verify_decision_history(run, events)
    return events


def _interrupted_reads(state, run, dispatch, event):
    if event == "leaf_failed":
        return run_delivery.verified_failed_reads(state, run["project"], run["run_id"], dispatch)
    verified = run_delivery.verify_task_mcp_receipt(
        state, run["project"], dispatch["agent_run_id"], input_digest=dispatch["input_digest"],
        parent_run_id=run["run_id"], instance=dispatch["node"], dispatch_round=dispatch["round"],
        grant_sha256=dispatch.get("grant_sha256"),
    )
    return verified["coverage"].get("optional_references_read", {})


def interrupted_reads(state, run, events):
    """Authenticate individual reads independently of the lesson's token and coverage requirements."""
    index = run["admission"].get("project_skill_index", {})
    replaced = {(path, attempt) for event in events if event["event"] == _provenance.REVIEW_RETRY_EVENT
                for path, attempt in event["details"]["previous_attempts"].items()}
    dispatched, reads = {}, {}
    for event in events:
        row = event["details"]
        path, attempt = row.get("node"), row.get("agent_run_id")
        if path not in index or not attempt:
            continue
        if event["event"] == "leaf_dispatched":
            dispatched[attempt] = row
        elif event["event"] in ("leaf_failed", "external_wait_recorded") or (
            event["event"] == "leaf_completed" and (path, attempt) in replaced
        ):
            dispatch = dispatched.pop(attempt)
            if dispatch["node"] != path or dispatch["round"] != row["round"]:
                raise ValueError("Interrupted Skill read differs from its dispatch")
            if dispatch["mode"] in ("task-mcp", "workspace-task-mcp"):
                optional = _interrupted_reads(state, run, dispatch, event["event"])
                reads[attempt] = {"node": path, "optional_references_read": optional}
    return reads


def _optional_reads(state, run, receipts, path):
    for receipt in receipts.values():
        if receipt.get("node") != path or not receipt.get("scope_sha256"):
            continue
        attempt = receipt["agent_run_id"]
        view = next(v for v in (*run.get("round_history", []), run)
                    if v["node_states"][path]["last_run_id"] == attempt or attempt in v.get("sprint_attempts", {}))
        yield from run_delivery.verified_optional_uris(
            state, run["project"], attempt, receipt["scope_sha256"], input_digest=receipt["input_digest"], instance=path,
            parent_run_id=run["run_id"], dispatch_round=view["round"],
            grant_sha256=receipt["grant_sha256"])


def project_indexed_skills(result, state, run, receipts, interrupted):
    index = run.get("admission", {}).get("project_skill_index", {})
    by_leaf = {}
    result["indexed_skills_unread"] = {}
    for item in interrupted.values():
        reads = item.get("optional_references_read", {})
        by_leaf.setdefault(item["node"], set()).update(uri for uri, read in reads.items() if read["read_bytes"] > 0)
    for path, entries in index.items():
        delivered = by_leaf.get(path, set()).union(_optional_reads(state, run, receipts, path))
        for entry in entries:
            prefix = entry["uri_prefix"] + "/"
            name = entry["name"]
            if any(uri.startswith(prefix) for uri in delivered):
                result["skill_digests"].setdefault(path, {})[name] = entry["digest"]
                result["skill_sources"].setdefault(path, {}).setdefault(name, "project")
            else:
                result["skill_digests"].get(path, {}).pop(name, None)
                result["skill_sources"].get(path, {}).pop(name, None)
                result["indexed_skills_unread"].setdefault(path, {})[name] = entry["digest"]


def _legacy_decision_id(run: dict[str, Any]) -> str | None:
    pending = run.get("pending_decision")
    if (
        run.get("status") == "awaiting_acceptance"
        and isinstance(pending, dict)
        and pending.get("kind") == "final_acceptance"
        and pending.get("round") == run["round"]
        and isinstance(pending.get("decision_id"), str)
    ):
        return pending["decision_id"]
    history = run.get("decision_history")
    if isinstance(history, list):
        for entry in reversed(history):
            if (
                isinstance(entry, dict)
                and entry.get("node") == "final_accept"
                and entry.get("phase") == "after"
                and entry.get("round") == run["round"]
                and isinstance(entry.get("decision_id"), str)
            ):
                return entry["decision_id"]
    return None


def _corroborated_legacy_tightened(
    run: dict[str, Any],
    base_facts: dict[str, Any],
    all_reviews_approved: bool | None,
    events: list[dict[str, Any]] | None,
) -> bool | None:
    """Recover the historical operator_tightened bool for settled legacy runs lacking the frozen admission key."""
    if not events or base_facts.get("max_rounds") != 1:
        return None
    decision_id = _legacy_decision_id(run)
    if decision_id is None:
        return None
    check_keys = (
        "workflow_id",
        "loop_stop_reason",
        "has_revision_producer",
        "max_rounds",
        "rejected_reviewers",
        "acceptance_command_passed",
    )
    recovered: set[bool] = set()
    for event in events:
        if event.get("event") != "checkpoint_waiting":
            continue
        d = event.get("details")
        if (
            not isinstance(d, dict)
            or d.get("kind") != "final_acceptance"
            or d.get("round") != run["round"]
            or d.get("decision_id") != decision_id
            or type(d.get("operator_tightened")) is not bool
        ):
            continue
        if any(k not in d or d[k] != base_facts[k] for k in check_keys):
            continue
        if all_reviews_approved is not None and d.get("all_reviews_approved") != all_reviews_approved:
            continue
        recovered.add(d["operator_tightened"])
    return next(iter(recovered)) if len(recovered) == 1 else None


def _outcome(directory, run, leaves, receipts, result, review, *, events=None):
    outcome = result["outcome"]
    outcome.update(loop_stop_reason=run.get("loop_stop_reason"), rounds_used=run["round"],
                   max_rounds=run["config"]["budget"]["max_rounds"], elapsed_seconds=run["execution_elapsed_seconds"])
    final = [receipts[aid] for leaf in leaves if (aid := run["node_states"][leaf["path"]]["last_run_id"]) in receipts]
    specs = {leaf["path"]: leaf for leaf in leaves}
    rows = _completion.review_verdicts(run, specs, final)
    paths = {r["short_node"]: r["node"] for r in final if r.get("role") == "reviewer"}
    verdicts = {paths.get(r["node"], "root/" + r["node"]): r["verdict"] for r in rows}
    if review is not None:
        review.bind(final)
    report = run.get("acceptance_report")
    if report is None:
        if run["status"] == "awaiting_acceptance":
            raise ValueError("Missing acceptance report")
        outcome.update(verdicts=verdicts or None)
        return
    contract_gap: _completion.ReviewContractGapError | None = None
    if run["status"] != "completed":
        try:
            _completion.verify_report_reviewer_verdicts(run, report, specs, final)
        except _completion.ReviewContractGapError as error:
            contract_gap = error
        _provenance.verify_report_review_provenance(directory, run, report, final)
        _completion.verify_completed_acceptance_command(directory, run, leaves=leaves, safe_run_id=run["run_id"])
    all_approved = _completion.review_outcome(rows).approved if verdicts else None
    facts = _pauses.quality_facts(run, report, leaves, allow_catalog_fallback=False)
    if facts["operator_tightened"] is None:
        historical = _corroborated_legacy_tightened(run, facts, all_approved, events)
        if historical is not None:
            facts = _pauses.quality_facts(
                run, report, leaves, historical_tightened=historical, allow_catalog_fallback=False,
            )
    if (facts["workflow_id"] != outcome["workflow_id"] or report["round"] != run["round"]
            or report["max_rounds"] != facts["max_rounds"] or report["manifest_digest"] != run["manifest_digest"]):
        raise ValueError("Review outcome differs from the frozen run")
    if facts["loop_stop_reason"] == "max_rounds" and run["round"] != facts["max_rounds"]:
        raise ValueError("Uncorroborated round exhaustion")
    if not run["config"].get("acceptance_command") and facts["acceptance_command_passed"] is not None:
        raise ValueError("Unexpected acceptance command")
    if contract_gap is not None:
        if review is not None and run["status"] == "awaiting_acceptance":
            review.contract_gap = True
        raise contract_gap
    outcome.update(**facts, all_reviews_approved=all_approved, verdicts=verdicts or None)
    if facts["operator_tightened"] is None:
        outcome["operator_tightened_status"] = "unavailable"
    if history := report.get("review_ledger"):
        decisions = _completion.carried_adjudications(directory, run, history["rounds"])
        items = ledger.latest(history["rounds"], decisions).values()
        outcome["open_blockers"] = sum(i["severity"] in ("P0", "P1") and i["state"] not in ledger.CLEARED_STATES for i in items)
        outcome["finding_counts"] = dict(Counter(i["severity"] for i in items))


def _attempts(result, receipts, failures, leaves):
    attempts = {a["attempt"]: a for a in result["attempts"]}
    specs = {leaf["path"]: leaf for leaf in leaves}
    for aid, failed in failures.items():
        item = attempts.setdefault(aid, {"attempt": aid})
        item.update({k: v for k, v in failed.items() if k != "usage"}, verified=True)
    for aid, receipt in receipts.items():
        item = attempts[aid]
        item["verified"] = True
        item.update(_projections.report_projection(specs[item["node"]], receipt))
        if receipt.get("result_relpath"):
            item.update(result_sha256=receipt["result_sha256"], result_name="result.json")
    result["attempts"] = list(attempts.values())
    result["dispatched_leaves"] = sorted({a["node"] for a in attempts.values() if a.get("verified") and a.get("launched", True)})


def _verify_partial_completions(verified, events):
    """Bind each completed sibling to its journal pair, even before a final acceptance exists."""
    expected = dict.fromkeys(verified, "leaf_dispatched")
    for event in events:
        name = event["event"]
        if name not in ("leaf_dispatched", "leaf_completed"):
            continue
        row = event["details"]
        aid = row["agent_run_id"]
        if aid not in verified:
            continue  # Active, failed and replaced attempts have separate histories.
        original = verified[aid]
        if (name != expected.get(aid) or row["round"] != original.dispatch_round
                or any(row.get(key) != original.receipt[key] for key in ("node", "input_digest"))):
            raise ValueError("Completed sibling differs from original receipt")
        if name == "leaf_dispatched":
            expected[aid] = "leaf_completed"
        else:
            if row.get("verdict") != original.receipt["verdict"] or row.get("output_sha256") != original.receipt["result_sha256"]:
                raise ValueError("Completed sibling differs from original result")
            del expected[aid]
    if expected:
        raise ValueError("Missing event for completed sibling")


def _partial_attempts(state, directory, run, leaves, read_failures):
    verified = {attempt: _receipts.verify_leaf(state, view, leaf)
                for view, leaf, _, node, attempt in _rounds.iter_completed_round_leaves(state, run, leaves)
                if node["status"] == "completed"}
    if _receipts.requires_review_journal(run):
        _receipts.verify_decision_receipts(directory, run)
    pending_response = any((node.get("retry_context") or {}).get("source") == _provenance.RESPONSE_RETRY_EVENT
                           for node in run["node_states"].values())
    history = (pending_response or _receipts.has_review_retry(run)
               or run["status"] in {"failed", "aborted", "awaiting_acceptance", "awaiting_decision"})
    events = raw_events(directory, run) if history or run["admission"].get("project_skill_index") else None
    if verified:
        _verify_partial_completions(verified, events if events is not None else _events._iter_events(directory))
    failures = read_failures(state, directory, run, leaves, verified, events) if history else {}
    return {attempt: original.receipt for attempt, original in verified.items()}, failures, events


def _verify_attempts(state, directory, run, result, readers, review):
    absent = _inventory(directory, run, result)
    checked = workflows.inspect_manifest(directory / "manifest", material=True, include_inventory=True)
    root = checked["manifest"]["root"]
    workflow = run["workflow"]
    if (any(workflow.get(k, root[k]) != root[k] for k in ("id", "version"))
            or run["admission"].get("coverage", {}).get("root_digest", root["digest"]) != root["digest"]):
        raise ValueError("Run workflow identity differs from the frozen manifest")
    leaves = _admission.bind_frozen_review_requirements(directory, run, complete=True, checked=checked)
    _scheduler.verify_dispatch_leaves(checked, run, leaves)
    _artifacts(result, checked)
    if review is not None and not review.includes(result, leaves, run["admission"].get("project_skill_index", {})):
        return
    if run["status"] == "completed":
        completed = readers[0](state, directory, run, (checked, leaves))
        receipts = {key: item["receipt"] for key, item in completed["attempts"].items()}
        failures = completed.get("failed_attempts", {})
        events = completed["events"]
    else:
        receipts, failures, events = _partial_attempts(state, directory, run, leaves, readers[1])
    if run["admission"].get("project_skill_index"):
        try:
            project_indexed_skills(result, state, run, receipts, interrupted_reads(state, run, events))
        except _INVALID:
            result["workflow_digest"] = None
            raise
    if not _verify_writer_captures(directory, run, result, failures, absent):
        return
    result["settlements"] = _rounds.verified_trial_settlements(run, receipts)
    _attempts(result, receipts, failures, leaves)
    for row in result["skill_digests"].values():
        result["artifact_ids"].update({digest: name for name, digest in row.items()})
    total_attempts = sum(node["attempts"] for node in run["node_states"].values())
    batch_pauses = _verified_batch_wall_timeouts(run, events)
    if batch_pauses:
        result["outcome"]["batch_wall_timeouts"] = batch_pauses
    if (
        len(result["attempts"]) == total_attempts
        and all(item.get("verified") for item in result["attempts"])
        and (bool(result["attempts"]) or (total_attempts == 0 and bool(batch_pauses)))
    ):
        _outcome(directory, run, leaves, receipts, result, review, events=events)
        result["completeness"] = "verified"


def _project(state, directory, run, readers, review):
    result: IncidentProjection = {
        "run_id": run["run_id"], "status": run["status"], "project": run["project"],
        "fencing_epoch": run["fencing_epoch"], "execution_authorized": False,
        "attempts": [], "settlements": [], "captures": [], "completeness": "incomplete",
        "workflow_digest": None, "workflow_digests": {}, "agent_digests": {}, "skill_digests": {},
        "dispatched_leaves": [], "skill_sources": {}, "indexed_skills_unread": {}, "outcome": {}, "artifact_ids": {},
    }
    try:
        _verify_attempts(state, directory, run, result, readers, review)
    except _INVALID:
        if run["status"] == "completed":
            raise
        result["outcome"] = {}
    return result


@assets.without_publication_recovery()
def read(state, run_id, project, verify_completed, verify_failure, *, review=None) -> IncidentProjection:
    local = State(state.root, read_only=True)
    directory, run = _store.load_run_state(local, run_id)
    if project is not None and project != run["project"]:
        raise ValueError("Project differs from original run")
    result = _project(local, directory, run, (verify_completed, verify_failure), review)
    if _store.load_run_projection(local, run_id)[1]["fencing_epoch"] != run["fencing_epoch"]:
        raise ValueError("Run changed during incident inspection")
    return result


def _review_pairs(leaves):
    ancestors = graph_contracts.ancestors_map(leaves)
    for reviewer in leaves:
        if (reviewer.get("role") != "reviewer" or reviewer.get("review_requirement") != "required"
                or not reviewer.get("readonly_safe") or not reviewer.get("ref")):
            continue
        for writer in leaves:
            if (writer["path"] in ancestors[reviewer["path"]] and writer.get("ref")
                    and writer["ref"] != reviewer["ref"]):
                yield writer["path"], reviewer["path"]


def _diagnostics(entry, pair, attempts, settlements):
    path, reviewer = pair
    nodes = entry["node_states"]
    node = nodes[path]
    receipt = node.get("workspace_receipt")
    if (not node.get("workspace_artifact") or not isinstance(receipt, dict) or not identity.verified_clean(receipt)
            or receipt.get("git_observations_ok") is not True or receipt.get("native_interruption")):
        return []
    writer = attempts[node["last_run_id"]]
    review = attempts[nodes[reviewer]["last_run_id"]]
    trial = settlements.get(entry["round"])
    if (not review["receipt"].get("verified") or not writer["receipt"].get("verified")
            or review["receipt"].get("result_sha256") != review["output_sha256"]
            or review["receipt"]["verdict"] not in ({"approve", "request-changes"} if trial else {"approve"})
            or writer["node"] != path or review["node"] != reviewer
            or review["round"] != entry["round"] or writer["round"] != review["round"]
            or writer["ws_artifact_sha"] != assets.canonical_sha256(node["workspace_artifact"])
            or writer["ws_receipt_sha"] != assets.canonical_sha256(node["workspace_receipt"])):
        return []
    if trial and trial["review_sha256"] != review["output_sha256"]:
        return []
    if not _resolution_signals.response_eligible(writer) or not _resolution_signals.response_eligible(review):
        return []
    producer = _agent_receipts.trial_payload(writer["result"])
    reviewer_payload = _agent_receipts.trial_payload(review["result"])
    return lessons.workspace_diagnostic_signals(node, producer, reviewer_payload, review["output_sha256"], trial)


def lesson_signals(run, completed, scope, directory, benchmark_signals):
    signals = benchmark_signals + extract_workspace_diagnostic_signals(directory, run, completed)
    if signals:
        return signals, {}
    signals, reason = _resolution_signals.extract_with_reason(run, completed, scope)
    return signals, {} if signals else {"reason": reason or "no-eligible-signal"}


def extract_workspace_diagnostic_signals(directory, run, completed):
    """Only consume results already authenticated by the full completion observer."""
    if directory.name != completed["run"] or completed["run"] != run["run_id"]:
        return []
    attempts = completed["attempts"]
    receipts = {aid: item["receipt"] for aid, item in attempts.items()}
    settlements = {row["round"]: row for row in _rounds.verified_trial_settlements(run, receipts)}
    pairs = list(_review_pairs(run["leaves"]))
    for entry in (run, *reversed(run["round_history"])):
        if entry.get("partial") or (entry.get("settlement") or {}).get("evidence_incomplete"):
            continue
        for pair in pairs:
            if signals := _diagnostics(entry, pair, attempts, settlements):
                return signals
    return []


def verify_completion_events(events, attempts, retried):
    dispatch_seq = {e["details"].get("agent_run_id"): e["seq"] for e in events if e["event"] == "leaf_dispatched"}
    if any(e["seq"] <= dispatch_seq.get(e["details"].get("agent_run_id"), e["seq"])
           for e in events if e["event"] == "leaf_completed"):
        raise ValueError("Leaf completion precedes its original dispatch")
    for name in ("leaf_dispatched", "leaf_completed"):
        selected = [e["details"] for e in events if e["event"] == name and e["details"]["agent_run_id"] not in retried]
        if not attempts or len(selected) != len(attempts) or {d.get("agent_run_id") for d in selected} != attempts.keys():
            raise ValueError(f"Missing or unmatched {name} event or original receipt")
        for details in selected:
            original = attempts[details["agent_run_id"]]
            keys = ("node", "round", "input_digest")
            if any(details.get(k) != original[k] for k in keys):
                raise ValueError(f"{name} event differs from original receipt")
            if name == "leaf_completed" and (details.get("output_sha256") != original["output_sha256"]
                    or details.get("verdict") != original["receipt"]["verdict"]
                    or details.get("elapsed_seconds") != original["elapsed_seconds"]
                    or details.get("resource_meter", {}).get("prompt_bytes") != original["prompt_bytes"]):
                raise ValueError("Completion event differs from original result or resource measurements")


def verify_failure_reservations(directory, run, events):
    if "owner_clock" not in run:
        return
    history = _owner_receipts.history(_records.projection(_records.database(directory), run["run_id"]))
    reserved = set()
    for step in history:
        if step["change"] != "reservation":
            continue
        for item in step["original"]["attempts"]:
            attempt = item["agent_run_id"]
            dispatch = events[attempt][0][1]
            if (attempt in reserved or item["used_custom_runner"] is not False
                    or any(item[k] != dispatch[k] for k in ("round", "input_digest", "node"))):
                raise ValueError("Owner reservation differs from original dispatch")
            reserved.add(attempt)
    if reserved != events.keys():
        raise ValueError("Failed run has dispatches outside its original owner reservations")


def pre_dispatch_failure(node):
    return (node.get("status") == "failed" and node.get("last_run_id") is None
            and node.get("last_input_digest") is None and node.get("output_sha256") is None
            and node.get("timeout_reason") in (None, "wall_timeout"))


def refused_dispatch(event):
    return (event.get("agent_run_id") is None and event.get("timeout_grant") is None
            and event.get("input_digest") is None and bool(event.get("error"))
            and (event.get("status"), event.get("timeout_reason")) in {("budget_exhausted", "wall_timeout"), ("failed", None)})


def _matches_refusal(run, path, end):
    node = run["node_states"][path]
    return (pre_dispatch_failure(node) and refused_dispatch(end) and end["node"] == path
            and end["round"] == run["round"] and end["error"] == node["summary"]
            and end.get("timeout_reason") == node.get("timeout_reason")
            and (end["status"] != "failed" or run["status"] == "failed"))


def _valid_remaining_wall(value: Any) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0.0 <= float(value) < 1.0
    )


def _wall_exhausted_for_run(run: dict[str, Any]) -> bool:
    wall = (run.get("config") or {}).get("budget", {}).get("wall_seconds")
    elapsed = run.get("execution_elapsed_seconds")
    if (
        not isinstance(wall, int | float)
        or isinstance(wall, bool)
        or not isinstance(elapsed, int | float)
        or isinstance(elapsed, bool)
        or not math.isfinite(wall)
        or not math.isfinite(elapsed)
    ):
        return False
    return float(wall) - float(elapsed) < 1.0


def _corroborated_batch_wall_timeout(run: dict[str, Any], details: Any) -> bool:
    if (
        not isinstance(details, dict)
        or details.get("kind") != "budget_exhausted"
        or details.get("node") is not None
        or details.get("phase") != "before"
        or details.get("reason") != "batch_wall_timeout"
        or not isinstance(details.get("decision_id"), str)
        or type(details.get("round")) is not int
    ):
        return False
    if "remaining_wall_seconds" in details and not _valid_remaining_wall(details["remaining_wall_seconds"]):
        return False
    decision_id = details["decision_id"]
    pending = run.get("pending_decision")
    if (
        run.get("status") == "awaiting_decision"
        and isinstance(pending, dict)
        and pending.get("decision_id") == decision_id
        and pending.get("kind") == "budget_exhausted"
        and pending.get("node") is None
        and pending.get("phase") == "before"
        and pending.get("round") == details["round"]
        and pending.get("reason") == "batch_wall_timeout"
        and pending.get("remaining_wall_seconds") == details.get("remaining_wall_seconds")
    ):
        return _wall_exhausted_for_run(run)
    history = run.get("decision_history")
    if isinstance(history, list):
        for entry in history:
            if (
                not isinstance(entry, dict)
                or entry.get("decision_id") != decision_id
                or entry.get("node") is not None
                or entry.get("phase") != "before"
                or entry.get("round") != details["round"]
            ):
                continue
            if entry.get("action") == "abort":
                return _wall_exhausted_for_run(run)
            if entry.get("action") == "extend" and entry.get("wall_seconds") is not None:
                return True
    return False


def _verified_batch_wall_timeouts(run: dict[str, Any], events: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not events:
        return []
    verified: list[dict[str, Any]] = []
    for event in events:
        if event.get("event") != "checkpoint_waiting":
            continue
        details = event.get("details")
        if isinstance(details, dict) and _corroborated_batch_wall_timeout(run, details):
            verified.append({
                "seq": event["seq"],
                "round": details["round"],
                "decision_id": details["decision_id"],
                "remaining_wall_seconds": details.get("remaining_wall_seconds"),
            })
    return verified


def _matches_pause(run, details):
    if run["status"] == "aborted":
        decision = run["decision_history"][-1]
        matches = decision["action"] == "abort"
    else:
        decision = run["pending_decision"]
        matches = decision["kind"] == details["kind"]
    if not matches or any(details[key] != decision[key] for key in ("decision_id", "node", "round", "phase")):
        return False
    if details["kind"] == "budget_exhausted" and details.get("node") is None:
        return _corroborated_batch_wall_timeout(run, details)
    target = run["node_states"][details["node"]]
    if details["kind"] == "node_checkpoint":
        gate = _checkpoints.gate_for_leaf(run, details["node"])
        return (gate["mode"] == "human" and gate["when"] in (details["phase"], "both")
                and (details["phase"], target["status"]) in {("before", "pending"), ("after", "completed")})
    if details["kind"] == _provenance.QUOTA_DECISION_KIND:
        return target.get("failure_kind") == _provenance.QUOTA_DECISION_KIND
    if details["kind"] != "budget_exhausted":
        return False
    if target["status"] == "failed":
        return target["timeout_reason"] == "wall_timeout"
    return (target["status"] == "pending" and details["phase"] == "before"
            and details.get("reason") == "insufficient_leaf_headroom"
            and 0 <= details["remaining_wall_seconds"] < details["required_min_start_seconds"])


def _failed_sibling(run, details):
    path = details["node"]
    node = run["node_states"][path]
    if details.get("agent_run_id") is None:
        return _matches_refusal(run, path, details)
    # The failure reader verifies the dispatched sibling against its native receipt.
    return node["status"] == "failed" and node["last_run_id"] == details["agent_run_id"]


def _pending_reopen(run, path, steps, events):
    """Only a boundary after this reopen can explain a missing dispatch."""
    name, reopen = steps[-1]
    number = steps[0][1]["round"]
    if number != run["round"]:
        return _checkpoints.archived_pending_reopen(run, path, number, reopen, events)
    node = run["node_states"][path]
    if (node["status"] != "pending" or node["last_run_id"] is not None
            or run["status"] not in {"running", "stopped", "awaiting_decision", "aborted", "failed"}):
        return False
    if run["status"] in {"running", "stopped"}:
        stopped = events[-1]["event"] == "run_stopped" and events[-1]["details"].get("round") == run["round"]
        return name in {_provenance.REVIEW_RETRY_EVENT, *_provenance.AUTO_RETRY_EVENTS} and (run["status"] == "running" or stopped)
    stop = "leaf_failed" if run["status"] == "failed" else "checkpoint_waiting"
    for event in reversed(events):
        details = event["details"]
        if details is reopen:
            break
        if event["event"] == stop and details.get("round") == run["round"]:
            if stop == "checkpoint_waiting":
                return _matches_pause(run, details)
            if _failed_sibling(run, details):
                return True
    return False


def check_retry_deadlines(dispatch, replacement, seconds):
    grant = dispatch.get("timeout_grant")
    if not isinstance(grant, dict):
        raise ValueError("Missing automatic retry deadline")
    limits = {key: seconds(grant.get(key)) for key in ("deadline", "deadline_epoch")}
    if replacement is None:
        return
    name, event = replacement
    if name == "leaf_failed" and refused_dispatch(event):
        return
    renewed = event.get("timeout_grant")
    if name != "leaf_dispatched" or not isinstance(renewed, dict):
        raise ValueError("Missing automatic retry deadline")
    if any(seconds(renewed.get(key)) > limit for key, limit in limits.items()):
        raise ValueError("Automatic retry extended original deadline")


def _record_budget_extension(history: dict[tuple[int, str], list[tuple[str, dict[str, Any]]]], details: dict[str, Any]) -> None:
    round_num, explicit = details["round"], details.get("reopened_leaves")
    if isinstance(explicit, list):
        for path in explicit:
            history.setdefault((round_num, path), []).append(("budget_extended", details))
        return
    for (rnum, _path), steps in history.items():
        if rnum == round_num and steps and steps[-1][0] == "leaf_failed" and (
            steps[-1][1].get("status") == "cancelled" or steps[-1][1].get("timeout_reason") == "wall_timeout"
        ):
            steps.append(("budget_extended", details))


def collect_retry_history(events: list[dict[str, Any]]) -> dict[tuple[int, str], list[tuple[str, dict[str, Any]]]]:
    history: dict[tuple[int, str], list[tuple[str, dict[str, Any]]]] = {}
    wait_ops: dict[str, tuple[int, str]] = {}
    for event in events:
        name, details = event["event"], event["details"]
        if name == "failed_leaves_retried" or name in _provenance.REOPEN_EVENTS:
            key = "retried_leaves" if name == "failed_leaves_retried" else "reopened_leaves"
            for path in details.get(key) or ():
                history.setdefault((details["round"], path), []).append((name, details))
        elif name == "budget_extended":
            _record_budget_extension(history, details)
        elif _external_wait.record_observer_wait_event(history, wait_ops, name, details):
            continue
        elif name in {"leaf_dispatched", "leaf_completed", "leaf_failed", *_provenance.AUTO_RETRY_EVENTS}:
            history.setdefault((details["round"], details["node"]), []).append((name, details))
    return history


def retry_prefix_end(run, path, steps, events):
    """Verify the terminal boundary before replaying every overwritten attempt."""
    tail = [name for name, _ in steps[-2:]]
    if tail in (["leaf_dispatched", "leaf_completed"], ["leaf_dispatched", "leaf_failed"]):
        return len(steps) - 2
    name, end = steps[-1]
    boundaries = REOPEN_EVENTS | {"external_operation_resolved", _provenance.REVIEW_RETRY_EVENT}
    if name == "leaf_failed" and (len(steps) == 1 or tail[0] in boundaries) and _matches_refusal(run, path, end):
        return len(steps) - 1
    if name in boundaries and _pending_reopen(run, path, steps, events):
        return len(steps)
    raise ValueError("Missing terminal dispatch after retry")


def failure_events(events, run):
    if (not events or events[0]["event"] != "run_started"
            or events[0]["details"].get("manifest_digest") != run["manifest_digest"]
            or events[0]["details"].get("project") != run["project"]
            or [e["details"].get("round") for e in events if e["event"] == "round_started"] != list(range(1, run["round"] + 1))
            or any(e["event"] in {"run_completed", "run_stopped"} for e in events)):
        raise ValueError("Missing original failed run events")
    attempts = {}
    for event in events:
        name = event["event"]
        if name in {"leaf_dispatched", "leaf_completed", "leaf_failed", "external_wait_recorded"}:
            aid = event["details"].get("agent_run_id")
            if name == "leaf_failed" and aid is None:
                continue
            attempts.setdefault(aid, []).append((name, event["details"]))
    return attempts
