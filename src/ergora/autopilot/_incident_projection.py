"""Read immutable round and attempt evidence without advancing an Autopilot run."""

from pathlib import Path
from typing import Any, TypedDict

from ergora.agents import run_delivery
from ergora.autopilot import (
    _admission,
    _agent_receipts,
    _events,
    _provenance,
    _receipts,
    _resolution_signals,
    _rounds,
    _scheduler,
    _store,
    external_ops,
)
from ergora.autopilot.workspace import identity, seal
from ergora.definitions import graph_contracts, workflows
from ergora.improvement import lessons
from ergora.storage import assets
from ergora.storage.state import State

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
    skill_digests: dict
    indexed_skills_unread: dict
    execution_authorized: bool


def _capture(directory, run, path, node, round_number):
    artifact = node.get("workspace_artifact")
    receipt = node.get("workspace_receipt")
    result = seal.inspect_round_capture_readonly(
        directory, instance=path, agent_run_id=node["last_run_id"],
        expected_round=round_number, expected_workspace_dir=run.get("config", {}).get("workspace_dir"),
        expected_artifact_sha256=(artifact or {}).get("sha256"),
    )
    if result["status"] == "verified" and (result["artifact"] != artifact or result["receipt"] != receipt):
        return "mismatch"
    return result["status"]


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
    seen = set()
    leaves = {leaf["path"]: leaf for leaf in run.get("leaves", [])}
    for entry in (*run.get("round_history", []), run):
        for path, node in entry.get("node_states", {}).items():
            if not (attempt := node.get("last_run_id")) or attempt in seen:
                continue
            seen.add(attempt)
            number = node.get("completed_round") if node.get("status") == "completed" else None
            item = {"node": path, "round": number or entry.get("round"), "attempt": attempt,
                    "status": node.get("status"), "prompt_bytes": node.get("prompt_bytes"),
                    "input_digest": node.get("last_input_digest"), "output_sha256": node.get("output_sha256")}
            projection["attempts"].append(item)
            if _capture_expected(run, leaves, path, node):
                status = _capture(directory, run, path, node, item["round"])
                capture = {"node": path, "attempt": attempt, "round": item["round"], "status": status}
                if status == "verified":
                    capture["sha256"] = node["workspace_artifact"]["sha256"]
                projection["captures"].append(capture)


def _settlements(run, receipts):
    slots = _rounds.trial_slots(run)
    for entry in (*run.get("round_history", []), run):
        if not (record := entry.get("settlement")):
            continue
        if not slots:
            raise ValueError("Settlement without frozen trial roles")
        nodes = entry["node_states"]
        writer, reviewer = nodes[slots.writer], nodes[slots.reviewer]
        review = receipts[reviewer["last_run_id"]]
        trial = review["trial"]
        keys = ("measured_candidate", "comparator_commit", "falsified_constraints", "measured_delta_summary")
        if (record["round"] != entry["round"] or record["artifact_sha256"] != writer["workspace_artifact"]["sha256"]
                or record["review_sha256"] != review["result_sha256"] or record["verdict"] != review["verdict"]
                or record["measured_candidate"] != writer["workspace_receipt"]["round_end_head"]
                or record["comparator_commit"] != writer["workspace_receipt"]["round_start_head"]
                or record.get("requested_disposition", record["candidate_disposition"]) != trial["candidate_disposition"]
                or ("requested_disposition" in record and record["candidate_disposition"] != "discard_to_incumbent")
                or any(record[key] != trial[key] for key in keys)):
            raise ValueError("Settlement differs from the original trial")
        if trial.get("evidence_incomplete") and not record.get("evidence_incomplete"):
            raise ValueError("Trial evidence was incomplete")
        yield {key: record[key] for key in (*keys, "round", "candidate_disposition", "artifact_sha256",
                                            "review_sha256", "verdict", "evidence_incomplete") if key in record}


def _project_index_reads(result, index, receipts):
    by_leaf = {}
    for receipt in receipts.values():
        if reads := receipt.get("optional_references_read"):
            # An empty file or a read exactly at EOF produces an audit record but exposes no content.
            by_leaf.setdefault(receipt["node"], set()).update(uri for uri, info in reads.items() if info["read_bytes"] > 0)
    unread = {}
    for path, items in index.items():
        for item in items:
            prefix = item["uri_prefix"]
            read = any(uri.startswith(prefix + "/") for uri in by_leaf.get(path, ()))
            target = result["skill_digests"] if read else unread
            target.setdefault(path, {})[item["name"]] = item["digest"]
    result["indexed_skills_unread"] = unread


def _is_valid_plan_entry(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    name = item.get("event")
    return isinstance(name, str) and bool(name.strip()) and (name == "decision_recorded" or isinstance(item.get("details"), dict))


def _validate_decision_plan(decision: dict[str, Any]) -> None:
    plan_list = decision.get("planned_events")
    if not isinstance(plan_list, list) or not plan_list or any(not _is_valid_plan_entry(item) for item in plan_list):
        raise ValueError("Committed decision is missing required planned_events")
    names = [item["event"] for item in plan_list]
    if "decision_recorded" not in names:
        raise ValueError("Committed decision planned_events lacks decision_recorded")
    if decision.get("action") == "retry" and decision.get("effective_binding") is not None:
        if _provenance.FALLBACK_APPROVED_EVENT not in names:
            raise ValueError("Fallback decision planned_events lacks provider_fallback_approved")
    elif decision.get("action") == "retry" and _provenance.QUOTA_RETRY_EVENT not in names:
        raise ValueError("Quota retry decision planned_events lacks quota_retry_approved")


def _observed_decision_events(events: list[dict[str, Any]]) -> list[tuple[Any, int, Any, dict[str, Any]]]:
    observed: list[tuple[Any, int, Any, dict[str, Any]]] = []
    for event in events:
        if "decision_id" not in event:
            continue
        slot = event.get("event_slot")
        if type(slot) is not int:
            raise ValueError("Raw checkpoint event has invalid non-integer event_slot")
        observed.append((event["decision_id"], slot, event["event"], event["details"]))
    return observed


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
    planned = []
    for decision in run["decision_history"]:
        _validate_decision_plan(decision)
        planned.extend(_provenance.decision_events(decision))
    if assets.canonical_json_bytes(_observed_decision_events(events)) != assets.canonical_json_bytes(planned):
        raise ValueError("Raw checkpoint events differ from committed decisions")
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
    dispatched, reads = {}, {}
    for event in events:
        row = event["details"]
        path, attempt = row.get("node"), row.get("agent_run_id")
        if path not in index or not attempt:
            continue
        if event["event"] == "leaf_dispatched":
            dispatched[attempt] = row
        elif event["event"] in ("leaf_failed", "external_wait_recorded"):
            dispatch = dispatched.pop(attempt)
            if dispatch["node"] != path or dispatch["round"] != row["round"]:
                raise ValueError("Failed Skill read differs from its dispatch")
            if dispatch["mode"] in ("task-mcp", "workspace-task-mcp"):
                optional = _interrupted_reads(state, run, dispatch, event["event"])
                reads[attempt] = {"node": path, "optional_references_read": optional}
    return reads


def _verify_attempts(state, run, leaves, result, completed):
    if completed is None:
        receipts = {attempt: _receipts.verify_leaf(state, view, leaf).receipt
                    for view, leaf, _, node, attempt in _rounds.iter_completed_round_leaves(run, leaves)
                    if node["status"] == "completed"}
    else:
        receipts = {key: item["receipt"] for key, item in completed["attempts"].items()}
        for aid, failed in completed.get("failed_attempts", {}).items():
            result["attempts"].append({"attempt": aid, "node": failed["node"], "verified": True, "status": failed["status"]})
    result["settlements"] = list(_settlements(run, receipts))
    for item in result["attempts"]:
        if receipt := receipts.get(item["attempt"]):
            item["verified"] = True
            if receipt.get("result_relpath"):
                item["result_sha256"] = receipt["result_sha256"]
    return receipts


def _project(state, directory, run, completed=None):
    result: IncidentProjection = {
        "run_id": run["run_id"], "status": run["status"], "project": run["project"],
        "fencing_epoch": run["fencing_epoch"], "execution_authorized": False,
        "attempts": [], "settlements": [], "captures": [], "completeness": "incomplete",
        "workflow_digest": None, "skill_digests": {}, "indexed_skills_unread": {},
    }
    _inventory(directory, run, result)
    try:
        checked = workflows.inspect_manifest(directory / "manifest", material=True)
        leaves = _admission.bind_frozen_review_requirements(directory, run, complete=True, checked=checked)
        _scheduler.verify_dispatch_leaves(checked, run, leaves)
        result["workflow_digest"] = checked["manifest"]["root"]["digest"]
        result["skill_digests"] = {
            path: {item["skill_id"]: item["tree_digest"] for item in items}
            for path, items in _admission.leaf_skill_bindings(checked).items()
        }
        index = _admission.project_skill_index(checked)
        _project_index_reads(result, index, {})
        if any(item["status"] != "verified" for item in result["captures"]):
            return result
        verified = _verify_attempts(state, run, leaves, result, completed)
        if index:
            events = completed["events"] if completed is not None else raw_events(directory, run)
            verified.update(interrupted_reads(state, run, events))
            _project_index_reads(result, index, verified)
        if result["attempts"] and all(item.get("verified") for item in result["attempts"]):
            result["completeness"] = "verified"
    except _INVALID:
        if completed is not None:
            raise
        result["workflow_digest"] = None
    return result


def project_non_completed_incident(state: State, run_dir: Path, run: dict) -> IncidentProjection:
    if run["status"] == "completed":
        raise ValueError("Completed runs require full observer verification")
    if not state.read_only or run_dir != _store.run_dir(state, run["run_id"]):
        raise ValueError("Incident directory differs from original run")
    return _project(state, run_dir, run)


@assets.without_publication_recovery()
def read(state, run_id, project, verify_completed, verify_failure) -> IncidentProjection:
    local = State(state.root, read_only=True)
    directory, run = _store.load_run_state(local, run_id)
    if project is not None and project != run["project"]:
        raise ValueError("Project differs from original run")
    if run["status"] == "completed":
        root = workflows.inspect_manifest(directory / "manifest")["manifest"]["root"]
        completed = verify_completed(local, directory, run, run["project"], root["digest"])
        result = _project(local, directory, run, completed)
    else:
        result = project_non_completed_incident(local, directory, run)
        if (run["status"] == "failed" and result["workflow_digest"]
                and all(c["status"] == "verified" for c in result["captures"])):
            try:
                _, signals = verify_failure(local, directory, run)
                verified = {signal["attempt"] for signal in signals}
                for item in result["attempts"]:
                    if item["attempt"] in verified:
                        item["verified"] = True
                result["completeness"] = "verified"
            except _INVALID:
                result["completeness"] = "incomplete"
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
            or receipt.get("git_observations_ok") is not True or receipt.get("native_interruption")
            or not _rounds.capture_complete(receipt)):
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


def extract_workspace_diagnostic_signals(directory, run, completed):
    """Only consume results already authenticated by the full completion observer."""
    if directory.name != completed["run"] or completed["run"] != run["run_id"]:
        return []
    attempts = completed["attempts"]
    receipts = {aid: item["receipt"] for aid, item in attempts.items()}
    settlements = {row["round"]: row for row in _settlements(run, receipts)}
    pairs = list(_review_pairs(run["leaves"]))
    for entry in (run, *reversed(run["round_history"])):
        if entry.get("partial") or (entry.get("settlement") or {}).get("evidence_incomplete"):
            continue
        for pair in pairs:
            if signals := _diagnostics(entry, pair, attempts, settlements):
                return signals
    return []
