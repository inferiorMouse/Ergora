"""Read complete original Autopilot telemetry without acquiring a run lock."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

from ergora.agents import job_tool, mcp, runs
from ergora.agents.backend_adapters.codex import historical_usage
from ergora.autopilot import (
    _agent_receipts,
    _checkpoints,
    _dispatch,
    _events,
    _owner_receipts,
    _provenance,
    _receipts,
    _scheduler,
    _store,
    _workspace,
    benchmark,
)
from ergora.definitions import workflows
from ergora.evidence import agent_sources
from ergora.improvement import lessons, memory
from ergora.storage.assets import canonical_json_bytes, canonical_sha256, decode_record, read_regular_bytes
from ergora.storage.git import GitMaterials
from ergora.storage.state import State

_MAX_BYTES = 8 * 1024 * 1024
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _is_valid_plan_entry(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    name = item.get("event")
    if not isinstance(name, str) or not name.strip():
        return False
    return name == "decision_recorded" or isinstance(item.get("details"), dict)


def _validate_decision_plan(decision: dict[str, Any]) -> list[dict[str, Any]]:
    is_quota = (
        decision.get("kind") == _provenance.QUOTA_DECISION_KIND
        or decision.get("action") == "retry"
        or "effective_binding" in decision
    )
    if "planned_events" not in decision and not is_quota:
        return []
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
    return plan_list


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


def _raw_events(directory: Path, run: dict) -> list[dict]:
    events = []
    size = 0
    with _events._open_event_stream(directory / "events.jsonl") as stream:
        for seq, line in enumerate(_events._iter_bounded_lines(stream), 1):
            event = _events._parse_event_line(line)
            if (not line or not line.endswith(b"\n") or event is None or type(event.get("seq")) is not int
                    or event["seq"] != seq or event.get("run_id") != run["run_id"]
                    or not isinstance(event.get("details"), dict) or "_truncated" in event["details"]
                    or not event.get("timestamp")):
                raise ValueError(f"Incomplete, truncated or foreign raw event at sequence {seq}")
            size += len(line)
            if size > _MAX_BYTES:
                raise ValueError("Complete raw event stream exceeds observer capacity")
            events.append(event)
    planned = []
    for decision in run["decision_history"]:
        for slot, plan in enumerate(_validate_decision_plan(decision)):
            details = (plan["details"] if plan["event"] != "decision_recorded" else
                       {k: v for k, v in decision.items() if k not in {"planned_events", "carryover_blockers"}})
            planned.append((decision["decision_id"], slot, plan["event"], details))
    if canonical_json_bytes(_observed_decision_events(events)) != canonical_json_bytes(planned):
        raise ValueError("Raw checkpoint events differ from committed decisions")
    return events


def _events_for(directory: Path, run: dict) -> list[dict]:
    events = _raw_events(directory, run)
    terminal = [e for e in events if e["event"] == "run_completed"]
    if (not events or events[0]["event"] != "run_started"
            or events[0]["details"].get("manifest_digest") != run["manifest_digest"]
            or events[0]["details"].get("project") != run["project"]
            or len(terminal) != 1 or terminal[0]["details"].get("round") != run["round"]
            or any(e["event"] != "decision_recorded" for e in events[terminal[0]["seq"]:])
            or [e["details"].get("round") for e in events if e["event"] == "round_started"]
            != list(range(1, run["round"] + 1))):
        raise ValueError("Missing opening, round or terminal event for the frozen run")
    return events


def _seconds(value) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("Original execution timing is missing or invalid")
    return value


def _resource_inventory(prepared, leaf):
    shared = prepared["request"].get("attachment_inventory")
    if shared is not None:
        # inspect_input has already verified each handle against the frozen leaf and its bytes.
        return {uri: {k: row[k] for k in ("size", "sha256", "sources")} for uri, row in shared["files"].items()}
    assets = Path(prepared["path"]) / "assets"
    projected = mcp.scope_resources(assets, leaf, prepared["request"])
    inventory = {}
    for uri, item in projected.items():
        raw = read_regular_bytes(item["bundle"] / item["name"], max_bytes=_MAX_BYTES, reject_symlink_ancestors=True)
        if hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise ValueError("Frozen resource digest mismatch")
        inventory[uri] = {"size": len(raw), "sha256": item["sha256"], "sources": item["sources"]}
    return inventory


def _resources(state, observed, leaf, attempt, mode, *, receipt=None):
    prepared = observed["input"]
    inventory = _resource_inventory(prepared, leaf)
    if mode == "text-only":
        if any(not mcp.is_inlined_in_prompt(uri, r) for uri, r in inventory.items()):
            raise ValueError("Text-only receipt lacks complete attachment delivery")
    elif mode in ("task-mcp", "workspace-task-mcp"):
        _verify_restricted_mcp(state, observed, leaf["path"], attempt, receipt)
    else:
        raise ValueError("Original workspace tool telemetry is incomplete")
    return inventory


def _verify_restricted_mcp(state, observed, path, attempt, receipt):
    # verify_leaf reopens owner-bound attempts against the parent's round, instance and frozen grant.
    if receipt is not None and "scope_sha256" in receipt:
        return
    original, prepared = observed["run"], observed["input"]
    envelope = prepared.get("leaf_envelope") or {}
    grant = original.get("scope_grant_sha256") if receipt is None else None
    runs.verify_task_mcp_receipt(state, original["project"], attempt, input_digest=prepared["digest"],
        instance=path, parent_run_id=envelope.get("parent_run_id"),
        dispatch_round=envelope.get("dispatch_round"), grant_sha256=grant)


def _verify_workspace_mcp(state, run, prepared, leaf, attempt, inventory):
    """Single-source compatibility wrapper delegating workspace-task-mcp checks to runs.verify_task_mcp_receipt."""
    del inventory
    _verify_restricted_mcp(state, {"run": run, "input": prepared}, leaf["path"], attempt, None)


def _tool_bytes(state, observed, attempt):
    native = (observed["run"].get("task_mcp") or {}).get("native") or {}
    if not native.get("receipt_sha256"):
        return {}
    raw = mcp.read_audit(state.root / "runs" / (attempt + ".mcp-native.jsonl"))
    if hashlib.sha256(raw).hexdigest() != native["receipt_sha256"]:
        raise ValueError("Tool metering differs from original audit")
    spans = {}
    total = 0
    for event in mcp.parse_audit_events(raw, "Tool metering"):
        if event.get("success") is not True:
            continue
        if read := event.get("read"):
            start = read["offset"]
            spans.setdefault(read["uri"], []).append((start, start + read["bytes"]))
        elif query := event.get("receipt"):
            total += query["output_bytes"]
    repeated = 0
    for intervals in spans.values():
        end = 0
        for start, stop in sorted(intervals):
            total += stop - start
            repeated += max(0, min(end, stop) - start)
            end = max(end, stop)
    return {"tool_output_bytes": total, "repeated_read_bytes": repeated}


def _usage(state, observed, attempt):
    if "telemetry" in observed:
        telemetry = observed["telemetry"]
        normalized = telemetry.get("normalized_tokens", {})
        count = normalized.get("normalized_total", telemetry.get("total_tokens"))
        return telemetry, count if telemetry["available"] and type(count) is int and count >= 0 else None
    usage = observed.get("native_usage")
    if usage is not None:
        return usage, usage.get("sdk_tokens", {}).get("totalTokens") if usage.get("available") else None
    if observed["run"]["binding"]["tool"] == "codex":
        return historical_usage(state.root / "runs" / attempt)
    return usage, None


def _job_receipt(state, attempt, node):
    directory = state.root / "graph-jobs" / attempt
    def raw(name):
        return read_regular_bytes(directory / name, max_bytes=_MAX_BYTES, reject_symlink_ancestors=True)
    handle = decode_record(raw("handle.json"))
    terminal = decode_record(raw("terminal.json"))
    if terminal["operation_id"] != attempt:
        raise ValueError("Original job terminal belongs to another operation")
    result = job_tool.result(state, terminal)
    identity = decode_record(raw("intent.json"))
    original = Path(node["tool_attempt"]["input_dir"])
    if (identity["operation_id"] != attempt or raw("submit-attempt.json") != job_tool.attempt_bytes(identity)
            or handle["run_id"] != attempt or not handle["uid"]
            or handle != result["handle"] or result["observation"]["state"] != "succeeded"
            or decode_record(read_regular_bytes(original / "terminal.json", max_bytes=4096,
                                               reject_symlink_ancestors=True)) != terminal):
        raise ValueError("Original job handle, submission or terminal receipt is incomplete")
    for item in result["artifacts"].values():
        if "text" in item:
            data = item["text"].encode()
            if len(data) != item["bytes"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
                raise ValueError("Job output bytes differ from the artifact receipt")
    return {"handle": handle, "terminal": terminal}


def read(state: State, project: str, run_id: str, snapshot: str) -> dict:
    local = State(state.root, read_only=True)
    directory, run = _store.load_run_state(local, run_id)
    return _completed(local, directory, run, project, snapshot)


def _iter_completed_round_leaves(run: dict[str, Any], leaves: list[dict[str, Any]]):
    for history in (*run.get("round_history", []), run):
        view = {**run, **history}
        for leaf in leaves:
            path = leaf["path"]
            node = view["node_states"][path]
            attempt = node["last_run_id"]
            if history is not run and history.get("partial") and not attempt and node.get("status") == "pending":
                continue
            yield view, leaf, path, node, attempt


def _completed(state, directory, run, project, snapshot, *, verified_excerpts=False):
    run_id = run["run_id"]
    if (run["project"] != project or run["status"] != "completed" or not run.get("finished_at")
            or run.get("pending_decision") or run.get("reconciliation") or _store.active_in_flight_list(run)):
        raise ValueError("Observation requires a settled completed run of the selected project")
    _owner_receipts.confirm_acceptance(directory, run)
    leaves = _store.bind_frozen_review_requirements(directory, run, complete=True)
    _store.load_admitted_acceptance_command(directory, run)
    selected_benchmark = "benchmark" in run["config"].get("loop", {})
    checked = workflows.inspect_manifest(directory / "manifest", material=selected_benchmark, include_inventory=selected_benchmark)
    if selected_benchmark:
        _scheduler.verify_dispatch_leaves(checked, run, run["leaves"])
        _checkpoints.verify_benchmark_history(state, directory, run)
    root = checked["manifest"]["root"]
    if root["digest"] != snapshot or checked.get("owner_run_id") != (run_id if "owner_clock" in run else None):
        raise ValueError("Snapshot or manifest owner differs from the selected run")
    if run["initial_context"].get("source_excerpts") and not verified_excerpts:
        raise ValueError("Source excerpts cannot establish complete observation")
    for item in run["initial_context"].get("evidence_files", []):
        workflows.OperatorEvidence.from_snapshot(item)
    _store.external_context(directory, run["initial_context"], verify=True)
    events = _events_for(directory, run)
    attempts = {}
    retried, metered_retried, failed_attempts = _retry_costs(state, directory, run, leaves, events)
    tokens = sum(count for count in retried.values() if type(count) is int)
    metered_agents = metered_retried
    has_jobs = False
    for view, leaf, path, node, attempt in _iter_completed_round_leaves(run, leaves):
        has_ws = (
            _workspace.workspace_authorized(view["config"], leaf)
            or node.get("workspace_receipt") is not None
            or node.get("workspace_artifact") is not None
        )
        if attempt in attempts:
            if (attempts[attempt]["node"] != path or attempts[attempt]["output_sha256"] != node["output_sha256"]
                    or attempts[attempt]["input_digest"] != node["last_input_digest"]
                    or attempts[attempt]["ws_receipt_sha"] != canonical_sha256(node.get("workspace_receipt"))
                    or attempts[attempt]["ws_artifact_sha"] != canonical_sha256(node.get("workspace_artifact"))):
                raise ValueError("Retained attempt differs from its original round")
            if has_ws:
                _store.verify_completed_workspace_leaf(directory, view, leaf)
            continue
        verified = _receipts.verify_leaf(state, view, leaf)
        if has_ws:
            _store.verify_completed_workspace_leaf(directory, view, leaf)
        elapsed = _seconds(node.get("elapsed_seconds"))
        prompt = ""
        usage, count = None, None
        inventory = {}
        if leaf.get("capability") in {"job.local", "job.k8s"}:
            has_jobs = True
            inventory = _job_receipt(state, attempt, node)
            inventory["request_sha256"] = view["admission"]["tool_bindings"][path]["input_sha256"]
        elif "capability" not in leaf:
            observed = runs.inspect_run(state, project, attempt)
            prompt = observed["input"]["prompt"]
            instance = next(i for i in observed["input"]["composition"]["instances"] if i["path"] == path)
            inventory = _resources(state, observed, instance, attempt,
                                   _agent_receipts.effective_leaf_mode(run["config"], path, run=view), receipt=verified.receipt)
            _require_intact_telemetry(observed, attempt)
            usage, count = _usage(state, observed, attempt)
            if usage and "scope_sha256" in verified.receipt:
                usage = {**usage, **_tool_bytes(state, observed, attempt)}
        size = len(prompt.encode())
        if (type(node.get("prompt_bytes")) is not int or size != node["prompt_bytes"]
                or size != verified.supplied_input["request"].get("prompt_bytes", 0)):
            raise ValueError("Original effective prompt size differs from the receipt")
        if type(count) is int and count >= 0:
            tokens += count
        elif "capability" not in leaf:
            metered_agents = False
        attempts[attempt] = {"node": path, "round": verified.dispatch_round, "input_digest": node["last_input_digest"],
                             "output_sha256": node["output_sha256"], "receipt": verified.receipt,
                             "result": verified.document, "prompt": prompt, "prompt_bytes": size,
                             "elapsed_seconds": elapsed, "resources": inventory, "usage": usage,
                             "ws_receipt_sha": canonical_sha256(node.get("workspace_receipt")),
                             "ws_artifact_sha": canonical_sha256(node.get("workspace_artifact"))}
    final_receipts = [attempts[run["node_states"][leaf["path"]]["last_run_id"]]["receipt"] for leaf in leaves]
    _store.verify_completed_observer_decision(directory, run, leaves=leaves, verified_receipts=final_receipts)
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
                    or details.get("elapsed_seconds") != original["elapsed_seconds"]
                    or details.get("resource_meter", {}).get("prompt_bytes") != original["prompt_bytes"]):
                raise ValueError("Completion event differs from original result or resource measurements")
    if (_store.load_run_state(state, run_id)[1]["state_sha256"] != run["state_sha256"]
            or _events_for(directory, run) != events):
        raise ValueError("Original run changed during observation")
    return {"project": project, "run": run_id, "state_sha256": run["state_sha256"], "root": root,
            "manifest": str(directory / "manifest"), "manifest_digest": checked["digest"],
            **({"frozen_incumbent": root["digest"]} if selected_benchmark else {}),
            "events": events, "attempts": attempts, **({"failed_attempts": failed_attempts} if failed_attempts else {}), "context": run["initial_context"],
            "wall_seconds": _seconds(run["execution_elapsed_seconds"]), "tokens": tokens if metered_agents and not has_jobs else None,
            **({"agent_tokens": tokens if metered_agents else None} if has_jobs else {}),
            "max_concurrency": _scheduler._effective_max_concurrency(run),
            "max_prompt_bytes": run["config"]["budget"]["max_prompt_bytes"],
            "config_sha256": canonical_sha256(run["config"])}


def _lesson_scope(state, run, root):
    """Resolve the original commit in the registered repository. Never substitute today's HEAD."""
    project = state.project(run["project"])
    if project["revision"] != run["project_revision"]:
        raise ValueError("Registered project changed")
    repo = Path(project["repo"])
    context = run["initial_context"]
    packet = context.get("review_packet", {}).get("repository", {})
    pinned = context.get("repo_scope", {})
    commits = {v for v in (packet.get("head"), pinned.get("commit")) if v is not None}
    excerpts = context.get("source_excerpts", [])
    if excerpts:
        verified, _ = _store._snapshot_source_excerpts(excerpts, repo, 0)
        if excerpts != verified:
            raise ValueError("Frozen source differs from original commit")
        commits.update(row["source_commit"] for row in verified)
    if len(commits) != 1:
        raise ValueError("Missing or mixed repository revisions")
    commit, = commits
    if not _store._COMMIT_SHA_RE.fullmatch(commit) or _store._resolve_git_commit(GitMaterials(repo), commit, label="Lesson") != commit:
        raise ValueError("Missing original repository revision")
    grant = run["config"].get("loop", {}).get("benchmark", {})
    scope = _store.lesson_scope(project, root, grant, commit)
    if pinned:
        if (not memory.valid_lesson_scope(pinned) or pinned["project"] != project["id"]
                or not scope["applicability"].items() <= pinned["applicability"].items()
                or pinned["repo_identity"] != scope["repo_identity"]):
            raise ValueError("Pinned lesson scope differs from original run")
        scope = pinned
    if not memory.valid_lesson_scope(scope):
        raise ValueError("Incomplete frozen lesson scope")
    return scope


def _benchmark_signal(verdict, previous, rule):
    reason = verdict["reason"]
    ci = verdict.get("paired_bootstrap")
    parity_required = "parity_oracle_sha256" in rule["benchmark"]
    if (reason == "improved" and verdict.get("authority") == "official" and ci and previous
            and (not parity_required or verdict.get("parity_receipt_sha256"))
            and ci["comparison_ref"] == previous["current_best"]["candidate"]):
        return {"category": "verified_win", "candidate": verdict["current_best"]["candidate"],
                "comparator": ci["comparison_ref"], "effect": ci["point_effect"], "ci": [ci["ci_low"], ci["ci_high"]],
                "threshold": ci["min_relative_improvement"],
                "parity": "verified" if parity_required else "not requested"}
    # A tie or seed alone teaches nothing. Use the frozen trial and the scorer's contrary measurement.
    cards = {card["id"]: card for card in verdict["experiment_cards"]}
    for row in verdict["falsified_constraints"]:
        if row["stop_reason"] == reason and reason in {"regression", "oom", "rejected", "metric_mismatch"}:
            card = cards[row["card_id"]]
            assumption = (f"the reviewed {rule['metric']} for {card['candidate_delta']} matches the measured value"
                          if reason == "metric_mismatch" else
                          f"candidate {card['candidate_delta']} can improve {rule['metric']} over {card['baseline_ref']} within the grant")
            metrics = ", ".join(f"{key}={value}" for key, value in row["observed_metric"].items())
            return {"category": "falsified_constraints", "assumption": assumption, "observation": f"{reason} ({metrics})"}
    return None


def _benchmark_signals(directory, run):
    if "benchmark" not in run["config"].get("loop", {}):
        return []
    previous = None
    signals = []
    for number in range(1, run["round"] + 1):
        verdict = benchmark.read_round(directory, run, number)
        signal = _benchmark_signal(verdict, previous, run["config"]["loop"])
        if signal:
            source = {"uri": f"autopilot/runs/{run['run_id']}/benchmark/round-{number}.json", "revision": canonical_sha256(verdict)}
            signals.append({**signal, "source": source})
        previous = verdict
    return signals[::-1]


def _failure_events(events, run):
    if (not events or events[0]["event"] != "run_started"
            or events[0]["details"].get("manifest_digest") != run["manifest_digest"]
            or events[0]["details"].get("project") != run["project"]
            or [e["details"].get("round") for e in events if e["event"] == "round_started"] != list(range(1, run["round"] + 1))
            or any(e["event"] in {"run_completed", "run_stopped"} for e in events)):
        raise ValueError("Missing original failed run events")
    attempts = {}
    for event in events:
        name = event["event"]
        if name in {"leaf_dispatched", "leaf_completed", "leaf_failed"}:
            aid = event["details"].get("agent_run_id")
            if name == "leaf_failed" and aid is None:
                continue
            attempts.setdefault(aid, []).append((name, event["details"]))
    return attempts


def _sealed_telemetry(observed: dict, attempt: str) -> dict | None:
    telemetry = observed.get("telemetry")
    if (
        isinstance(telemetry, dict)
        and telemetry.get("attempt_id") == attempt
        and telemetry.get("source") == observed["run"]["binding"]["tool"]
        and "error" not in telemetry
    ):
        return telemetry
    return None


def _require_intact_telemetry(observed: dict, attempt: str) -> dict | None:
    native = observed.get("native_usage")
    if isinstance(native, dict) and "error" in native:
        raise ValueError("Native usage differs from original receipt")
    if "telemetry" not in observed:
        return None
    sealed = _sealed_telemetry(observed, attempt)
    if sealed is None:
        raise ValueError("Sealed adapter telemetry is corrupt or mismatched")
    return sealed


def _timeout_signal_details(orig: dict, timing: dict, end: dict, observed: dict, dispatch: dict, run: dict) -> tuple[str, str, str]:
    stage = timing.get("terminal_stage")
    if not isinstance(stage, str) or not re.fullmatch(r"timed_out_[a-zA-Z0-9_.-]{1,54}", stage):
        raise ValueError("Unbound timeout signature")
    reference = timing.get("error_reference")
    if reference is not None and (not isinstance(reference, dict) or reference.get("stage") != stage):
        raise ValueError("Unbound timeout signature")
    reason = end.get("timeout_reason")
    if not isinstance(reason, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", reason):
        raise ValueError("Unbound timeout reason")
    raw_reason = orig.get("timeout_reason")
    orig_reason = str(raw_reason).strip() if isinstance(raw_reason, str) and raw_reason.strip() else None
    if orig_reason is not None and reason != orig_reason:
        raise ValueError("Timeout reason differs from the original timed-out reservation")
    if orig_reason is None and reason not in {"leaf_timeout", "wall_timeout"}:
        raise ValueError("Timeout reason differs from the original timed-out reservation")
    telemetry = _require_intact_telemetry(observed, dispatch["agent_run_id"])
    if telemetry is not None:
        term = telemetry.get("termination_reason")
        if reason == "inactivity" and term != "timeout_inactivity":
            raise ValueError("Timeout reason differs from sealed adapter telemetry")
        if reason in {"leaf_timeout", "wall_timeout"} and term != "timeout_wall":
            raise ValueError("Timeout reason differs from sealed adapter telemetry")
    error_text = end.get("error")
    if not isinstance(error_text, str) or not error_text:
        raise ValueError("Missing timeout diagnostic")
    raw_sources = orig.get("timeout_sources")
    expected_suffix = ""
    if raw_sources is not None:
        if not isinstance(raw_sources, dict):
            raise ValueError("Malformed timeout_sources in original timed-out reservation")
        source_label = raw_sources.get(reason)
        if not isinstance(source_label, str) or not source_label.strip():
            raise ValueError("Timeout reason is not bound in original timeout_sources")
        expected_suffix = f" ({source_label})"
    if expected_suffix:
        if not error_text.endswith(expected_suffix):
            raise ValueError("Timeout diagnostic differs from the original timed-out reservation")
        body = error_text[:-len(expected_suffix)]
    else:
        body = error_text
    if reason == "inactivity":
        _, expected = _dispatch._timeout_outcome_details(orig, inactivity_timeout=orig.get("inactivity_timeout"))
        valid = body == expected
    elif reason == "wall_timeout":
        _, expected = _dispatch._timeout_outcome_details(orig, has_leaf_timeout_cap=False)
        valid = body == expected
    elif reason == "leaf_timeout":
        raw_err = orig.get("error")
        err_text = str(raw_err).strip() if isinstance(raw_err, str) and raw_err.strip() else None
        if err_text is not None:
            valid = body == err_text
        elif body == "leaf timeout":
            valid = True
        else:
            match = re.fullmatch(r"leaf timeout after ([1-9][0-9]*)s", body)
            raw_hard = dispatch.get("hard_timeout_seconds")
            ceiling = (
                math.ceil(float(raw_hard))
                if isinstance(raw_hard, int | float) and not isinstance(raw_hard, bool) and raw_hard > 0
                else int(_historical_dispatch_budget(run, dispatch)["wall_seconds"])
            )
            valid = match is not None and 1 <= int(match.group(1)) <= ceiling
    else:
        _, expected = _dispatch._timeout_outcome_details(orig)
        valid = body == expected
    if not valid:
        raise ValueError("Timeout diagnostic differs from the original timed-out reservation")
    return stage, reason, error_text


def _historical_dispatch_budget(run: dict[str, Any], dispatch: dict[str, Any]) -> dict[str, Any]:
    """Resolve the budget active for a historical dispatch without inheriting a replacement attempt's grant."""
    recorded = dispatch.get("dispatch_budget")
    if isinstance(recorded, dict):
        return recorded
    admission = run.get("admission")
    if isinstance(admission, dict) and isinstance(admission.get("initial_budget"), dict):
        return admission["initial_budget"]
    return run["config"]["budget"]


def _attempt_tokens(state, observed, attempt):
    """Return authoritative provider token count or None (unknown); never infer 0 from empty stdout or invalid telemetry."""
    _, tokens = _usage(state, observed, attempt)
    if type(tokens) is int and tokens >= 0:
        return tokens
    return None


def _failed_signal(state, directory, run, leaf, observed, dispatch, end):
    attempt = dispatch["agent_run_id"]
    orig, supplied, timing = observed["run"], observed["input"], observed["stage_timing"]
    error = timing.get("terminal_error")
    is_timeout = orig["status"] == "timed_out"
    kind = _agent_receipts.verify_host_validation_receipt(
        state, observed, _agent_receipts.host_verification_policy(run, leaf, dispatch),
    )
    is_host_validation = kind is not None
    if (is_host_validation or end.get("failure_kind") in _agent_receipts.HOST_VALIDATION_FAILURE_KINDS) and kind != end.get("failure_kind"):
        raise ValueError("Failure event differs from verified host rejection")
    expected_timing_status = "succeeded" if is_host_validation else orig["status"]
    if (orig["status"] not in {"failed", "timed_out"} or orig["id"] != attempt or orig["project"] != run["project"]
            or orig["role"] != leaf["role"] or not observed["prompt"]["available"] or not supplied["available"]
            or orig["input_digest"] != supplied["digest"] or supplied["digest"] != dispatch["input_digest"]
            or supplied["request"]["instance"] != leaf["path"] or supplied["request"]["preview_sha256"] != run["preview_sha256"]
            or not timing["available"] or timing["state"] != "available" or timing["status"] != expected_timing_status
            or timing["sha256"] != orig["stage_timing_sha256"] or end["status"] != orig["status"]):
        raise ValueError("Terminal failure differs from the original failed reservation or diagnostic")
    if is_host_validation:
        if end["error"] != str(orig["error"])[:_agent_receipts.MAX_SUMMARY_CHARS]:
            raise ValueError("Host-validation failure differs from the original completed result or error")
    elif not is_timeout and (
        not isinstance(error, str) or not error
        or end["error"] != str(orig.get("error") or error)[:_agent_receipts.MAX_SUMMARY_CHARS]
    ):
        raise ValueError("Terminal failure differs from the original failed reservation or diagnostic")
    _agent_receipts._verify_provenance(orig, run, leaf["path"], True)
    _agent_receipts.read_bound_leaf_task(
        supplied, run, leaf, dispatch["round"], directory, dispatch_budget=_historical_dispatch_budget(run, dispatch),
    )
    if timing["backend"] != orig["binding"]["tool"] or timing["mode"] != dispatch["mode"]:
        raise ValueError("Unbound failure signature")
    sealed = _require_intact_telemetry(observed, attempt)
    if is_timeout:
        stage, event, error_text = _timeout_signal_details(orig, timing, end, observed, dispatch, run)
        ambiguous = False
    elif is_host_validation:
        if sealed is not None and sealed.get("termination_reason") != "completed":
            raise ValueError("Host-validation provider completion differs from sealed adapter telemetry")
        stage = "host_validation"
        event = str(kind)
        error_text = str(orig["error"])
        ambiguous = False
    else:
        if sealed is not None and sealed.get("termination_reason") != "failed":
            raise ValueError("Failure status differs from sealed adapter telemetry")
        reference = timing["error_reference"]
        stage, event = timing["terminal_stage"], reference["event_type"]
        if (reference["stage"] != stage
                or not all(re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", key) for key in (stage, event))):
            raise ValueError("Unbound failure signature")
        error_text = error
        ambiguous = event == "process_exit"
    return {"category": "failure_signature", "attempt": attempt, "signature": f"{stage}/{event}", "backend": timing["backend"],
            "conditions": f"{leaf['path']} ({timing['backend']}, {timing['mode']})",
            "ambiguous": ambiguous, "error_sha256": hashlib.sha256(error_text.encode()).hexdigest(),
            "source": {"uri": f"runs/{attempt}/stage-timing.json", "revision": timing["sha256"]}}


def _failed_attempt(state, directory, view, leaf, node, events):
    path, attempt = leaf["path"], node["last_run_id"]
    (opening, dispatch), (closing, end) = events
    if (opening != "leaf_dispatched" or dispatch["input_digest"] != node["last_input_digest"]
            or end["round"] != dispatch["round"] or dispatch["node"] != path or end["node"] != path
            or node["used_custom_runner"] is not False or _seconds(end["elapsed_seconds"]) != _seconds(node["elapsed_seconds"])):
        raise ValueError("Terminal leaf differs from its dispatch")
    receipt = None
    if node["status"] == "completed":
        original = _receipts.verify_leaf(state, view, leaf, require_policy=True)
        if (closing != "leaf_completed" or end["output_sha256"] != node["output_sha256"]
                or dispatch["round"] != original.dispatch_round):
            raise ValueError("Completed sibling differs from original receipt")
        if (_workspace.workspace_authorized(view["config"], leaf)
                or node.get("workspace_receipt") is not None
                or node.get("workspace_artifact") is not None):
            _store.verify_completed_workspace_leaf(directory, view, leaf)
        receipt = original.receipt
        if "capability" in leaf:
            if leaf["capability"] in {"job.local", "job.k8s"}:
                _job_receipt(state, attempt, node)
            return 0, None
    observed = runs.inspect_run(state, view["project"], attempt)
    _require_intact_telemetry(observed, attempt)
    tokens = _attempt_tokens(state, observed, attempt)
    if receipt is not None:
        if type(tokens) is not int or tokens < 0:
            raise ValueError("Missing provider metering")
        if _agent_receipts.effective_leaf_mode(view["config"], path, run=view) in ("task-mcp", "workspace-task-mcp"):
            _verify_restricted_mcp(state, observed, path, attempt, receipt)
        return tokens, None
    if node["status"] != "failed" or closing != "leaf_failed" or dispatch["round"] != view["round"]:
        raise ValueError("Unsettled original attempt")
    if observed["input"]["request"]["task_sha256"] != node["last_task_sha256"] or end["error"] != node["summary"]:
        raise ValueError("Failed node differs from its original input or diagnostic")
    signal = _failed_signal(state, directory, view, leaf, observed, dispatch, end)
    if type(tokens) is not int or tokens < 0:
        if not lessons.allows_zero_token_failure("failed", [signal]):
            raise ValueError("Missing provider metering")
        return None, signal
    return tokens, signal


def _record_budget_extension(
    history: dict[tuple[int, str], list[tuple[str, dict[str, Any]]]],
    details: dict[str, Any],
) -> None:
    round_num = details["round"]
    explicit = details.get("reopened_leaves")
    if isinstance(explicit, list):
        for path in explicit:
            history.setdefault((round_num, path), []).append(("budget_extended", details))
        return
    for (rnum, _path), steps in history.items():
        if rnum == round_num and steps and steps[-1][0] == "leaf_failed":
            end = steps[-1][1]
            if end.get("status") == "cancelled" or end.get("timeout_reason") == "wall_timeout":
                steps.append(("budget_extended", details))


def _collect_retry_history(events: list[dict[str, Any]]) -> dict[tuple[int, str], list[tuple[str, dict[str, Any]]]]:
    history: dict[tuple[int, str], list[tuple[str, dict[str, Any]]]] = {}
    for event in events:
        name, details = event["event"], event["details"]
        if name == "failed_leaves_retried":
            for path in details["retried_leaves"]:
                history.setdefault((details["round"], path), []).append((name, details))
        elif name == "budget_extended":
            _record_budget_extension(history, details)
        elif name in _provenance.QUOTA_REOPEN_EVENTS:
            for path in details.get("reopened_leaves") or ():
                history.setdefault((details["round"], path), []).append((name, details))
        elif name in {"leaf_dispatched", "leaf_completed", "leaf_failed", "transport_retry"}:
            history.setdefault((details["round"], details["node"]), []).append((name, details))
    return history


def _is_pre_launch_nonlaunch_failure(state, attempt: str, end: dict[str, Any]) -> bool:
    status = end.get("status")
    timed_out = status == "timed_out" and end.get("timeout_reason") in ("wall_timeout", "leaf_timeout")
    unsent = end.get("launched") is False or "exhausted before leaf launch" in str(end.get("error") or "")
    if status != "cancelled" and not (timed_out and unsent):
        return False
    if agent_sources.find_run(state, "", attempt) is not None or agent_sources.run_id_exists(state, attempt):
        return False
    _dispatch._require_unsent_attempt(state, {"agent_run_id": attempt})
    return True


def _require_reopen_eligibility(run: dict[str, Any], leaf: dict[str, Any], end: dict[str, Any], reopen_name: str) -> None:
    if reopen_name == "failed_leaves_retried" and not _scheduler.is_leaf_retry_eligible(run, leaf):
        raise ValueError("Retry differs from the original read-only Agent attempt")
    if reopen_name == "budget_extended" and not (
        end.get("status") == "cancelled" or end.get("timeout_reason") == "wall_timeout"
    ):
        raise ValueError("Budget extension reopened a leaf that was not wall-timed-out or cancelled")
    if reopen_name in _provenance.QUOTA_REOPEN_EVENTS and not (
        end.get("status") == "cancelled" or end.get("failure_kind") == _provenance.QUOTA_DECISION_KIND
    ):
        raise ValueError("Quota retry reopened a leaf that was not quota-exhausted or cancelled")


def _verify_dispatched_reopened_attempt(
    state, directory, run, leaf, dispatch, end, reopen_name: str,
) -> tuple[int | None, dict | None]:
    attempt = dispatch["agent_run_id"]
    if "capability" in leaf or end.get("agent_run_id") != attempt:
        raise ValueError("Retry differs from the original read-only Agent attempt")
    _require_reopen_eligibility(run, leaf, end, reopen_name)
    if agent_sources.find_run(state, run["project"], attempt) is None:
        if _is_pre_launch_nonlaunch_failure(state, attempt, end):
            _seconds(end["elapsed_seconds"])
            return 0, None
        raise ValueError("Reopened retry attempt lacks a readable native run record")
    observed = runs.inspect_run(state, run["project"], attempt)
    if end.get("status") == "cancelled" and observed["run"].get("status") == "cancelled":
        orig, supplied = observed["run"], observed["input"]
        if (orig["id"] != attempt or orig["project"] != run["project"] or orig["role"] != leaf["role"]
                or not supplied["available"] or orig["input_digest"] != supplied["digest"]
                or supplied["digest"] != dispatch["input_digest"]
                or supplied["request"]["instance"] != leaf["path"]
                or supplied["request"]["preview_sha256"] != run["preview_sha256"]):
            raise ValueError("Cancelled retry attempt differs from the original dispatch")
        _agent_receipts.read_bound_leaf_task(
            supplied, run, leaf, dispatch["round"], directory, dispatch_budget=_historical_dispatch_budget(run, dispatch),
        )
        _seconds(end["elapsed_seconds"])
        _require_intact_telemetry(observed, attempt)
    else:
        _failed_signal(state, directory, run, leaf, observed, dispatch, end)
        _seconds(end["elapsed_seconds"])
    usage, count = _usage(state, observed, attempt)
    return (count if type(count) is int and count >= 0 else None), usage


def _retry_costs(state, directory, run, leaves, events) -> tuple[dict[str, int | None], bool, dict[str, dict]]:
    """Bind each overwritten failure to its native receipt and the same-round replacement dispatch."""
    paths = {leaf["path"]: leaf for leaf in leaves}
    history = _collect_retry_history(events)
    counts = Counter(e["details"]["node"] for e in events if e["event"] == "leaf_dispatched")
    if any(counts[path] != node["attempts"] for path, node in run["node_states"].items()):
        raise ValueError("Dispatch history differs from the original attempt counts")
    failed_attempts: dict[str, dict] = {}
    costs: dict[str, int | None] = {}
    metered = True
    reopen_events = frozenset({"failed_leaves_retried", "budget_extended", "transport_retry"}) | _provenance.QUOTA_REOPEN_EVENTS
    for (_, path), steps in history.items():
        leaf = paths[path]
        if [name for name, _ in steps[-2:]] not in (["leaf_dispatched", "leaf_completed"], ["leaf_dispatched", "leaf_failed"]):
            raise ValueError("Missing terminal dispatch after retry")
        prefix_end = len(steps) - 2
        offset = 0
        while offset < prefix_end:
            name = steps[offset][0]
            if name == "leaf_failed" and offset + 1 < prefix_end and steps[offset + 1][0] in reopen_events - {"transport_retry"}:
                end = steps[offset][1]
                if end.get("agent_run_id") is not None:
                    raise ValueError("Missing original dispatch before leaf failure")
                if end.get("elapsed_seconds") is not None:
                    _seconds(end["elapsed_seconds"])
                offset += 2
                continue
            if (name == "leaf_dispatched" and offset + 2 < prefix_end
                    and steps[offset + 1][0] == "leaf_failed" and steps[offset + 2][0] in reopen_events):
                dispatch, end, reopen_name = steps[offset][1], steps[offset + 1][1], steps[offset + 2][0]
                attempt = dispatch["agent_run_id"]
                next_event = steps[offset + 3][1]
                if reopen_name == "transport_retry":
                    grant, replacement = dispatch.get("timeout_grant"), next_event.get("timeout_grant")
                    if not isinstance(grant, dict) or not isinstance(replacement, dict):
                        raise ValueError("Missing transport retry deadline")
                    if (not leaf["readonly_safe"] or "owner_clock" in run or end["status"] != "failed"
                            or end.get("failure_kind") or steps[offset + 2][1].get("agent_run_id") != attempt
                            or sum(name == "transport_retry" for name, _ in steps) != 1
                            or any(_seconds(replacement.get(k)) > _seconds(grant.get(k)) for k in ("deadline", "deadline_epoch"))
                            or not (_dispatch.transport_drop(end["error"])
                                    or _dispatch.native_transport_drop(state.root / "runs" / attempt))):
                        raise ValueError("Invalid transport retry or extended original deadline")
                if attempt in costs or next_event.get("agent_run_id") == attempt:
                    raise ValueError("Retry differs from the original read-only Agent attempt")
                count, usage = _verify_dispatched_reopened_attempt(
                    state, directory, run, leaf, dispatch, end, reopen_name,
                )
                costs[attempt] = count
                metered = metered and count is not None
                failed_attempts[attempt] = {"node": path, "status": end.get("status", "failed"),
                                                "elapsed_seconds": end["elapsed_seconds"], "tokens": count,
                                                "usage": usage}
                offset += 3
                continue
            raise ValueError("Missing original dispatch, failure or retry event")
    return costs, metered, failed_attempts


def _verify_failure_reservations(directory, run, events):
    control = _owner_receipts.directory(directory)
    if control is None:
        return
    _, history = _owner_receipts.history(control)
    _owner_receipts._require_terminal_head(control, history[-1]["sequence"])
    if history[0]["original"] != _owner_receipts._opening_scope(run):
        raise ValueError("Owner opening differs from the failed run")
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


def _failed_lesson(state, directory, run):
    leaves = _store.bind_frozen_review_requirements(directory, run, complete=True)
    raw = _raw_events(directory, run)
    events = _failure_events(raw, run)
    _verify_failure_reservations(directory, run, events)
    _store.external_context(directory, run["initial_context"], verify=True)
    signals, seen = [], {}
    retried, metered_retried, _ = _retry_costs(state, directory, run, leaves, raw)
    if not metered_retried:
        raise ValueError("Missing provider metering for retried attempt")
    for attempt in retried:
        if [name for name, _ in events.pop(attempt)] != ["leaf_dispatched", "leaf_failed"]:
            raise ValueError("Duplicate or unresolved retried attempt")
    tokens: int | None = sum(count for count in retried.values() if type(count) is int)
    for history in (*run["round_history"], run):
        view = {**run, **history}
        for leaf in leaves:
            node = view["node_states"][leaf["path"]]
            attempt = node["last_run_id"]
            if not attempt and node["status"] == "pending":
                continue
            identity = (
                leaf["path"],
                node["last_input_digest"],
                node["status"],
                node["output_sha256"],
                canonical_sha256(node.get("workspace_receipt")),
                canonical_sha256(node.get("workspace_artifact")),
            )
            if attempt in seen and identity == seen[attempt]:
                if (
                    node["status"] == "completed"
                    and (
                        _workspace.workspace_authorized(view["config"], leaf)
                        or node.get("workspace_receipt") is not None
                        or node.get("workspace_artifact") is not None
                    )
                ):
                    _store.verify_completed_workspace_leaf(directory, view, leaf)
                continue
            count, signal = _failed_attempt(state, directory, view, leaf, node, events.pop(attempt))
            seen[attempt] = identity
            if count is None:
                tokens = None
            elif tokens is not None:
                tokens += count
            if signal and view["round"] == run["round"]:
                signals.append(signal)
    if events or not signals or _raw_events(directory, run) != raw:
        raise ValueError("Incomplete original terminal evidence")
    return tokens, signals


def lesson_evidence(state: State, project: str, run_id: str, snapshot: str) -> dict:
    """Read a stable terminal snapshot. Unverified returns contain no source text or diagnostics."""
    local = State(state.root, read_only=True)
    result = {"verified": False, "project": project, "run_id": run_id, "snapshot": snapshot, "repo_scope": {},
              "terminal_status": "unknown", "evidence_sha256": None, "signals": [], "metered_tokens": None, "wall_seconds": None}
    try:
        directory, run = _store.load_run_state(local, run_id)  # Also authenticates and expands every archived round.
        if project != run["project"]:
            raise ValueError("Project differs from original run")
        result["terminal_status"] = run["status"]
        if (run["status"] not in {"completed", "failed"} or not run["finished_at"] or run.get("pending_decision")
                or run.get("reconciliation") or _store.active_in_flight_list(run) or _store.read_stop_reason(directory, run)):
            return {**result, "reason": "unsettled"}
        checked = workflows.inspect_manifest(directory / "manifest")
        root = checked["manifest"]["root"]
        if (root["digest"] != snapshot or checked["digest"] != run["manifest_digest"]
                or checked.get("owner_run_id") != (run_id if "owner_clock" in run else None)):
            return {**result, "reason": "snapshot-drift"}
        scope = _lesson_scope(local, run, root)
        if run["status"] == "completed":
            completed = _completed(local, directory, run, project, snapshot, verified_excerpts=True)
            tokens = completed.get("agent_tokens", completed["tokens"])
            signals = _benchmark_signals(directory, run)
        else:
            tokens, signals = _failed_lesson(local, directory, run)
            backend = signals[0]["backend"]
            facts = scope["applicability"]
            if facts.get("backend", backend) != backend:
                raise ValueError("Diagnostic differs from the frozen backend")
            scope = {**scope, "applicability": {**facts, "backend": backend}}
        seconds = _seconds(run["execution_elapsed_seconds"])
        if _store.load_run_state(local, run_id)[1]["state_sha256"] != run["state_sha256"]:
            return {**result, "reason": "snapshot-drift"}
        zero_token_failure = lessons.allows_zero_token_failure(run["status"], signals)
        valid_tokens = (
            (tokens is None or (type(tokens) is int and tokens >= 0))
            if zero_token_failure
            else (type(tokens) is int and tokens > 0)
        )
        if not valid_tokens or seconds <= 0:
            return {**result, "reason": "insufficient-evidence"}
        result.update(verified=True, repo_scope=scope, metered_tokens=tokens, wall_seconds=seconds, signals=signals,
                      state_sha256=run["state_sha256"], terminal_at=run["finished_at"],
                      evidence_sha256=signals[0]["source"]["revision"] if signals else run["state_sha256"])
        return {**result, "projection_sha256": canonical_sha256(result)}
    except (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError):
        return {**result, "reason": "insufficient-evidence"}
