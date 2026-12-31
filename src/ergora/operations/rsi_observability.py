"""Bounded passive observations of original Autopilot runs, including successes.

A window is the most recently updated runs after project and workflow selection.
Missing metering is distinct from a reported zero. No observation grants authority.
"""

from __future__ import annotations

import json
import math
import shlex
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any

from ergora.agents.attempts import run_delivery
from ergora.agents.mcp import audit
from ergora.autopilot.coordination import engine
from ergora.evidence import mcp_cleanup
from ergora.improvement import incident_clusters, rsi_custody, rsi_feedback
from ergora.operations import _opportunity_index, _search_path, experience, surface_telemetry
from ergora.operations._attempt_diagnostics import DENIED, RECEIPT_ERRORS, SHELL_TOOLS, Diagnostics, inspect_attempt
from ergora.storage import assets, verification_cache
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_ROWS
from ergora.storage.assets import canonical_json_bytes
from ergora.storage.state import State

_TOKENS = surface_telemetry.TOKEN_FIELDS


def _scale(run):
    context = run.get("initial_context") or {}
    packet = context.get("review_packet") or {}
    paths = packet.get("changed_paths")
    if isinstance(paths, list):
        count = len(paths)
    elif "evidence_blob_sha256" in context and "evidence_files" not in context:
        return "unclassified"
    else:
        fields = ("context_files", "source_excerpts", "evidence_files", "spilled_evidence")
        count = sum(len(context.get(k) or ()) for k in fields) + int(bool(context.get("task_file")))
        if not count:
            return "unclassified"
    return "small" if count <= 10 else "medium" if count <= 40 else "large"


def _wall_window_us(run: dict[str, Any], *, last_completed_at: str | None = None) -> tuple[int, int] | None:
    start_ts = run.get("started_at") or run.get("created_at")
    end_ts = run.get("finished_at")
    if end_ts is None and run.get("status") == "awaiting_acceptance":
        end_ts = last_completed_at or run.get("updated_at")
    start_dt = _timestamp_order_key(start_ts)
    end_dt = _timestamp_order_key(end_ts)
    if start_dt is None or end_dt is None:
        return None
    start_us = surface_telemetry.datetime_to_us(start_dt)
    end_us = surface_telemetry.datetime_to_us(end_dt)
    return (start_us, end_us) if end_us >= start_us else None


def _wall_seconds(run, *, last_completed_at: str | None = None):
    window = _wall_window_us(run, last_completed_at=last_completed_at)
    if window is None:
        return None
    return (window[1] - window[0]) / 1_000_000


def _timing_decomposition(
    classification: surface_telemetry.DispatchClassification,
    wall_window_us: tuple[int, int] | None,
    *,
    complete: bool,
) -> dict[str, float | None]:
    """Decompose wall_s in exact integer microseconds under disjoint precedence wait > agent > tool.

    Every placed interval must lie strictly inside [run_start_us, run_end_us]. When placement is
    incomplete, inconsistent, or outside the run window, withhold exact totals (None) rather than
    clamping or double-counting.
    """
    empty: dict[str, float | None] = {
        "active_agent_s": None,
        "active_tool_s": None,
        "active_overlap_s": None,
        "external_wait_s": None,
        "harness_overhead_s": None,
    }
    has_timing_events = (
        classification.observed_agent_attempts > 0
        or classification.observed_tool_attempts > 0
        or classification.observed_wait_events > 0
        or classification.open_agent_attempts > 0
        or classification.open_tool_attempts > 0
    )
    if not complete or not has_timing_events or wall_window_us is None:
        return empty

    run_start_us, run_end_us = wall_window_us
    wall_us = run_end_us - run_start_us

    agent_us = [
        (surface_telemetry.datetime_to_us(s), surface_telemetry.datetime_to_us(e))
        for s, e in classification.agent_active_intervals
    ]
    tool_us = [
        (surface_telemetry.datetime_to_us(s), surface_telemetry.datetime_to_us(e))
        for s, e in classification.tool_active_intervals
    ]
    wait_us = [
        (surface_telemetry.datetime_to_us(s), surface_telemetry.datetime_to_us(e))
        for s, e in classification.wait_intervals
    ]

    def _within_window(intervals: list[tuple[int, int]]) -> bool:
        return all(run_start_us <= s <= e <= run_end_us for s, e in intervals)

    if not (_within_window(agent_us) and _within_window(tool_us) and _within_window(wait_us)):
        return empty

    waits_valid = classification.unresolved_waits == 0 and classification.unplaced_waits == 0
    agents_valid = (
        waits_valid
        and classification.unplaced_agent_attempts == 0
        and classification.open_agent_attempts == 0
    )
    tools_valid = (
        agents_valid
        and classification.unplaced_tool_attempts == 0
        and classification.open_tool_attempts == 0
    )

    u_wait = surface_telemetry.merge_us_intervals(wait_us)
    u_agent = surface_telemetry.merge_us_intervals(agent_us)
    u_tool = surface_telemetry.merge_us_intervals(tool_us)

    wait_only_us = surface_telemetry.us_intervals_duration(u_wait) if waits_valid else None
    agent_ex_wait = surface_telemetry.subtract_us_intervals(u_agent, u_wait) if agents_valid else []
    agent_only_us = surface_telemetry.us_intervals_duration(agent_ex_wait) if agents_valid else None

    tool_ex_wait = surface_telemetry.subtract_us_intervals(u_tool, u_wait) if tools_valid else []
    tool_only_us = (
        surface_telemetry.us_intervals_duration(surface_telemetry.subtract_us_intervals(tool_ex_wait, u_agent))
        if tools_valid
        else None
    )
    overlap_us = (
        surface_telemetry.us_intervals_duration(surface_telemetry.intersect_us_intervals(agent_ex_wait, tool_ex_wait))
        if tools_valid
        else None
    )

    overhead_us: int | None = None
    if waits_valid and agents_valid and tools_valid:
        combined_busy_us = surface_telemetry.us_intervals_duration([*u_wait, *u_agent, *u_tool])
        if combined_busy_us <= wall_us:
            overhead_us = wall_us - combined_busy_us

    return {
        "active_agent_s": (agent_only_us / 1_000_000) if agent_only_us is not None else None,
        "active_tool_s": (tool_only_us / 1_000_000) if tool_only_us is not None else None,
        "active_overlap_s": (overlap_us / 1_000_000) if overlap_us is not None else None,
        "external_wait_s": (wait_only_us / 1_000_000) if wait_only_us is not None else None,
        "harness_overhead_s": (overhead_us / 1_000_000) if overhead_us is not None else None,
    }


def _timing_distribution(values: list[float | None]) -> dict[str, Any]:
    measured = sorted(v for v in values if v is not None)
    return {
        "samples": len(measured),
        "total": round(sum(measured), 6) if measured else None,
        "median": median(measured) if measured else None,
        "p95": measured[math.ceil(0.95 * len(measured)) - 1] if measured else None,
    }


def _complete_ratio(values: list[float | int | None], denominator: int) -> float | None:
    if denominator <= 0 or not values or any(v is None for v in values):
        return None
    return round(sum(float(v) for v in values if v is not None) / denominator, 6)


def _timestamp_order_key(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    except (TypeError, ValueError, OverflowError):
        return None


_normalized_usage = surface_telemetry.normalized_usage


@dataclass
class _Leaf:
    attempts: int = 0
    custom_runner_attempts: int = 0
    mcp_errors: int = 0
    other_errors: int = 0
    denials: int = 0
    diagnostics: Diagnostics = field(default_factory=Diagnostics)
    tools: set[str] = field(default_factory=set)
    used: set[str] = field(default_factory=set)


def _grants(leaf):
    permissions = leaf.get("permissions", {})
    if permissions.get("shell"):
        yield "shell"
    for kind in ("write", "network"):
        for value in permissions.get(kind, ()):
            yield f"{kind}:{value}"
    if capability := leaf.get("capability"):
        yield f"capability:{capability}"


def _native_tools(state, telemetry, leaf):
    errors = Counter()

    def on_tool(name, failed, diagnostic):
        denied = bool(failed and DENIED.search(str(diagnostic)))
        leaf.denials += int(denied)
        if name in SHELL_TOOLS:
            if not denied:
                leaf.used.add("shell")
            leaf.other_errors += int(bool(failed))
        elif name in ("file_change", "write_file", "edit_file", "Write", "Edit", "write", "edit"):
            if not failed:
                leaf.used.add("write:workspace")
            leaf.other_errors += int(bool(failed))
        elif failed:
            key = "read" if name in ("read_file", "Read", "read_mcp_resource") else name
            errors[key] += 1
        elif name == "web_search":
            leaf.used.add("network:web_search")

    leaf.diagnostics.observe(state, telemetry, on_tool)
    return errors


def _mcp_calls(state, original, prepared, dispatch, leaf):
    scope_path, scope, _ = run_delivery.verified_input_scope(state, original, prepared, dispatch.get("grant_sha256"))
    path = scope_path.with_name(original["id"] + ".mcp-native.jsonl")
    raw = audit.read_audit(path)
    task = original["task_mcp"]
    receipt = audit.native_receipt(raw, path, task["scope"]["sha256"], expected_tools=scope["tools"])
    if not audit.same_receipt(task["native"], receipt, path):
        raise ValueError("MCP audit differs from original receipt")
    leaf.tools.update(f"mcp:{tool}" for tool in scope["tools"])
    size, errors = 0, Counter()
    for call in mcp_cleanup.parse_audit_events(raw, "Task MCP observations"):
        if call.get("method") != "tools/call":
            continue
        if (call.get("operation") or {}).get("attempt", original["id"]) != original["id"]:
            raise ValueError("Foreign tool operation")
        if call.get("tool") in scope["tools"]:
            leaf.used.add(f"mcp:{call['tool']}")
        if call.get("success") is False:
            errors[call["tool"]] += 1
        elif call.get("success") is True:
            if call["tool"] == "read":
                count = call["read"]["bytes"]
                if type(count) is not int or count < 0:
                    raise ValueError("Invalid read length")
                size += count
            elif call["tool"] == "web_search":
                leaf.used.add("network:web_search")
    return size, errors, receipt.get("audit_capacity_reached", False)


def _attempt(state, snap, dispatch, leaf, meters, errors):
    observed = inspect_attempt(state, snap, dispatch, meters)
    prepared = observed["input"]
    telemetry = observed.get("telemetry") or {}
    timing = observed["stage_timing"]
    if timing["available"]:
        meters["failed_reads"] = timing["events"]["failed_reads"]
    if not prepared["available"] or not timing["available"] or not telemetry.get("available"):
        meters["incomplete"] = 1
    if telemetry.get("available"):
        meters.update(_normalized_usage(telemetry))
        try:
            errors |= _native_tools(state, telemetry, leaf)
        except RECEIPT_ERRORS:
            # The independently sealed server audit can still supply reads and failures.
            meters["incomplete"] = 1
    if prepared["available"] and dispatch.get("mode") in ("task-mcp", "workspace-task-mcp"):
        size, failures, clipped = _mcp_calls(state, observed["run"], prepared, dispatch, leaf)
        errors |= failures
        meters["mcp_read_bytes"] = size
        if clipped:
            meters["incomplete"] = 1
    return observed


def _events(state, snap, leaves, signals, *, run=None, capture=None):
    classification = surface_telemetry.classify_run_events(experience._events(state, snap), leaves, run=run)
    for path, causes in classification.leaf_causes.items():
        signals[path].attempts += sum(causes.values())
    for path, used in classification.capability_used.items():
        signals[path].used.update(used)
    for path, count in classification.capability_errors.items():
        signals[path].other_errors += count
    for path, count in classification.denials.items():
        signals[path].denials += count

    totals = Counter()
    observed_attempts = {}
    attempt_tokens = {}
    attempt_incomplete = {}
    agent_token_rows: list[dict[str, int]] = []
    attempt_usage_records: list[dict[str, Any]] = []
    applicable_agent_attempts = 0
    metric_observed_attempts = Counter()
    for aid, dispatch in classification.dispatches.items():
        path = dispatch["node"]
        leaf = signals[path]
        meters = Counter()
        errors = Counter()
        is_capability = "capability" in leaves.get(path, {})
        if not is_capability:
            applicable_agent_attempts += 1
        if dispatch.get("used_custom_runner") and not is_capability:
            leaf.custom_runner_attempts += 1
        if not dispatch.get("used_custom_runner") and not is_capability:
            try:
                observed_attempts[aid] = _attempt(state, snap, dispatch, leaf, meters, errors)
            except RECEIPT_ERRORS:
                meters["incomplete"] = 1
        attempt_tokens[aid] = {k: meters[k] for k in _TOKENS if k in meters}
        attempt_incomplete[aid] = bool(meters.get("incomplete"))
        if not is_capability:
            agent_token_rows.append(attempt_tokens[aid])
            for k in attempt_tokens[aid]:
                metric_observed_attempts[k] += 1
            observed_attempt = observed_attempts.get(aid) or {}
            telemetry = observed_attempt.get("telemetry") or {}
            raw_backend = telemetry.get("source")
            observed_run = observed_attempt.get("run") or {}
            binding = observed_run.get("binding") if isinstance(observed_run, dict) else None
            binding_model = binding.get("model") if isinstance(binding, dict) else None
            raw_model = telemetry.get("observed_model_id") or (binding_model if telemetry.get("available") else None)
            has_source = isinstance(raw_backend, str) and bool(raw_backend)
            if attempt_tokens[aid] or telemetry.get("available") or has_source:
                attempt_usage_records.append({
                    "node": path,
                    "backend": raw_backend if has_source else "unknown",
                    "model": raw_model if isinstance(raw_model, str) and raw_model else "unknown",
                    "tokens": attempt_tokens[aid],
                })
        # Heartbeat counters are cumulative. The provider and MCP audit can witness the same failure.
        # Some providers include search and outline in the aggregate failed-read count.
        leaf.mcp_errors += max(errors.total(), classification.reads[aid], meters["failed_reads"])
        totals.update(meters)
    totals["review_requests"] = len(classification.revisions)
    totals["retries"] = classification.retries
    totals["raw_excess_dispatches"] = classification.raw_excess_dispatches
    for cause in surface_telemetry.DISPATCH_CAUSES:
        totals[f"cause:{cause}"] = classification.dispatch_causes[cause]
    token_coverage = {
        k: {
            "observed_attempts": metric_observed_attempts[k],
            "applicable_attempts": applicable_agent_attempts,
            "complete": applicable_agent_attempts > 0 and metric_observed_attempts[k] == applicable_agent_attempts,
        }
        for k in _TOKENS
    }
    if capture is not None:
        capture.update(
            classification=classification,
            observed_attempts=observed_attempts,
            attempt_tokens=attempt_tokens,
            attempt_incomplete=attempt_incomplete,
        )
    usage_slice = {
        "rows": agent_token_rows,
        "applicable_attempts": applicable_agent_attempts,
        "records": attempt_usage_records,
    }
    return totals, classification, token_coverage, usage_slice


def _run_document(state, snap):
    row = state.read_query(lambda db: db.execute(
        "SELECT document FROM autopilot_runs WHERE run_id=? AND project=?",
        (snap["run_id"], snap["project"]),
    ).fetchone())
    if not row:
        raise ValueError("Run changed during inspection")
    run = assets.parse_json(row[0], "Autopilot observation", finite=True, bounded=True)
    if (any(run[k] != snap[k] for k in ("run_id", "project", "status"))
            or run["workflow"]["id"] != snap["workflow_id"]):
        raise ValueError("Mismatched run identity")
    # Archived workspace captures and review ledgers are stored by digest outside the projection.
    report = run.get("acceptance_report")
    if report is not None and not isinstance(report, dict):
        return run, False
    if (run.get("round_history") or (report and report.get("review_ledger"))
            or (run.get("initial_context") or {}).get("evidence_blob_sha256")):
        try:
            return engine.inspect_run(state, snap["run_id"]), True
        except RECEIPT_ERRORS:
            return run, False
    return run, True


def _workspace_write(receipt) -> bool | None:
    """Distinguish malformed write evidence from an absent capture."""
    if receipt is None:
        return False
    if not isinstance(receipt, dict):
        return None
    stat = receipt.get("round_diff_stat", "")
    status, paths = receipt.get("git_status_short", []), receipt.get("evidence_paths", [])
    if not isinstance(stat, str) or not all(
        isinstance(items, list) and all(isinstance(item, str) for item in items) for items in (status, paths)
    ):
        return None
    return bool(stat or status or paths)


_OPEN_EXT_STATES = ("waiting_external", "running_external", "unknown_resolution_required")
_EXT_ACTIVE_LIMIT = 24


def _external_ops_for_run(state: State, rid: str) -> dict[str, Any]:
    """Query active external operations unclipped within the run fence; surface errors explicitly."""
    try:

        def query(db: sqlite3.Connection) -> dict[str, Any]:
            started_tx = not db.in_transaction
            if started_tx:
                db.execute("BEGIN DEFERRED")
            try:
                counts = db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(CASE WHEN state IN (?, ?, ?) THEN 1 ELSE 0 END), 0) "
                    "FROM external_operations WHERE run_id=?",
                    (*_OPEN_EXT_STATES, rid),
                ).fetchone()
                total = int(counts[0]) if counts else 0
                active_count = int(counts[1]) if counts else 0
                rows = db.execute(
                    "SELECT op_id, leaf_path, attempt_id, provider, state, fencing_epoch, updated_at "
                    "FROM external_operations WHERE run_id=? AND state IN (?, ?, ?) "
                    "ORDER BY CASE state WHEN 'unknown_resolution_required' THEN 0 "
                    "WHEN 'running_external' THEN 1 ELSE 2 END, updated_at DESC, op_id LIMIT ?",
                    (rid, *_OPEN_EXT_STATES, _EXT_ACTIVE_LIMIT + 1),
                ).fetchall()
            finally:
                if started_tx and db.in_transaction:
                    db.execute("ROLLBACK")
            return {
                "status": "available",
                "total": total,
                "active_count": active_count,
                "displayed": min(len(rows), _EXT_ACTIVE_LIMIT),
                "truncated": len(rows) > _EXT_ACTIVE_LIMIT,
                "active": [dict(row) for row in rows[:_EXT_ACTIVE_LIMIT]],
            }

        return state.read_query(query)
    except (sqlite3.Error, OSError, ValueError):
        return {
            "status": "unavailable",
            "total": None,
            "active_count": None,
            "displayed": 0,
            "truncated": False,
            "active": [],
        }


def _observe_run(
    state: State,
    rid: str,
    project: str | None,
    *,
    include_success: bool = True,
    audit_only: bool = False,
    surface_fold: surface_telemetry.SurfaceFold | None = None,
    include_search_path: bool = False,
    include_backend_models: bool = False,
):
    snap = experience._run_fence(state, rid, project)
    if not include_success and snap["status"] == "completed":
        return None
    run, complete = _run_document(state, snap)
    leaves = {leaf["path"]: leaf for leaf in run.get("leaves", ())}
    signals = defaultdict(_Leaf)
    need_capture = surface_fold is not None or include_search_path
    capture: dict[str, Any] | None = {} if need_capture else None
    counts, classification, token_coverage, usage_slice = _events(state, snap, leaves, signals, run=run, capture=capture)
    last_completed_at = classification.last_completed_at
    history = run.get("round_history", ()) if complete else ()
    for entry in (*history, run):
        nodes = entry.get("node_states", {})
        if not isinstance(nodes, dict):
            complete = False
            continue
        for path, node in nodes.items():
            wrote = _workspace_write(node.get("workspace_receipt")) if isinstance(node, dict) else None
            if wrote is None:
                complete = False
            elif wrote:
                signals[path].used.add("write:workspace")
    feedback = Counter()
    if not audit_only:
        try:
            feedback.update(item["failure_kind"] for item in experience._quality_stream(state, rid, (), snap)
                            if item["taxonomy"] == "quality_escape")
        except RECEIPT_ERRORS:
            # Feedback can reopen the same archive or a separate evidence run.
            feedback = None
    review = engine.summarize_review_outcome(run) if complete else {}
    ext_ops_info: dict[str, Any] | None = None
    if include_search_path:
        ext_ops_info = _external_ops_for_run(state, rid)
        if ext_ops_info.get("status") != "available":
            counts["incomplete"] += 1
    if not complete or feedback is None:
        counts["incomplete"] += 1
    experience._recheck(state, snap)
    quality_escapes = feedback.total() if feedback is not None else None
    if surface_fold is not None and capture is not None:
        surface_fold.observe_autopilot_run(
            state,
            snap,
            run,
            complete=complete,
            leaves=leaves,
            classification=capture["classification"],
            observed_attempts=capture["observed_attempts"],
            attempt_tokens=capture["attempt_tokens"],
            attempt_incomplete=capture["attempt_incomplete"],
            quality_escapes=quality_escapes,
        )
    wall_window_us = _wall_window_us(run, last_completed_at=last_completed_at)
    wall_s = ((wall_window_us[1] - wall_window_us[0]) / 1_000_000) if wall_window_us is not None else None
    timing = _timing_decomposition(classification, wall_window_us, complete=complete)
    if not complete:
        token_coverage = {k: {**v, "complete": False} for k, v in token_coverage.items()}
    admitted_routes = (run.get("admission") or {}).get("routes") or ()
    admitted_regimes = sorted({
        f"{route.get('tool')}/{route.get('model')}"
        for route in admitted_routes
        if isinstance(route, dict) and route.get("tool") and route.get("model")
    })
    admitted_route_entries = [
        {"path": route.get("path"), "regime": f"{route.get('tool')}/{route.get('model')}"}
        for route in admitted_routes
        if isinstance(route, dict) and route.get("tool") and route.get("model")
    ]
    usage_slice = {
        **usage_slice,
        "complete": complete,
        "admitted_regimes": admitted_regimes,
        "admitted_route_entries": admitted_route_entries,
        "classification": classification,
    }
    run_complete_override = False if not complete else None
    row: dict[str, Any] = {
        "run_id": rid, "project": snap["project"], "workflow_id": snap["workflow_id"], "status": snap["status"],
        "stop_reason": run.get("stop_reason"),
        "pending_decision_kind": (run.get("pending_decision") or {}).get("kind"),
        "scale_bucket": _scale(run), "rounds": run.get("round"),
        "wall_s": wall_s,
        "active_agent_s": timing["active_agent_s"],
        "active_tool_s": timing["active_tool_s"],
        "active_overlap_s": timing["active_overlap_s"],
        "external_wait_s": timing["external_wait_s"],
        "harness_overhead_s": timing["harness_overhead_s"],
        "tokens": {key: counts.get(key) for key in _TOKENS},
        "token_coverage": token_coverage,
        "cache_metrics": surface_telemetry.cache_token_summary(
            usage_slice["rows"],
            applicable_attempts=usage_slice["applicable_attempts"],
            complete_override=run_complete_override,
        ),
        "retries": counts["retries"],
        "raw_excess_dispatches": counts["raw_excess_dispatches"],
        "dispatch_causes": {cause: counts[f"cause:{cause}"] for cause in surface_telemetry.DISPATCH_CAUSES},
        "mcp_read_bytes": counts.get("mcp_read_bytes"), "mcp_errors": sum(s.mcp_errors for s in signals.values()),
        "reconstruction_warnings": counts["reconstruction_warnings"],
        "incomplete_attempts": counts["incomplete"], "quality_escapes": quality_escapes,
        "feedback": dict(feedback) if feedback is not None else None,
        "review_blockers": review["unresolved_blockers"] if review.get("review_outcome") else None,
        "review_requests": counts["review_requests"],
        "summary": {"manifest_digest": snap["manifest_digest"], "latest_seq": snap["latest_seq"],
                    "review_outcome": review.get("review_outcome"), "fencing_epoch": snap["fencing_epoch"]},
    }
    if include_backend_models:
        row["by_backend_model"] = _summarize_backend_models(
            usage_slice["records"],
            applicable_attempts=usage_slice["applicable_attempts"],
            complete_override=run_complete_override,
        )
    if include_search_path and capture is not None and ext_ops_info is not None:
        run_fold = surface_telemetry.SurfaceFold()
        run_fold.observe_autopilot_run(
            state,
            snap,
            run,
            complete=complete,
            leaves=leaves,
            classification=capture["classification"],
            observed_attempts=capture["observed_attempts"],
            attempt_tokens=capture["attempt_tokens"],
            attempt_incomplete=capture["attempt_incomplete"],
            quality_escapes=quality_escapes,
        )
        row["search_path"] = _search_path.build_run_search_path(
            run=run,
            snap=snap,
            complete=complete,
            classification=capture["classification"],
            review=review,
            counts=counts,
            external_ops_info=ext_ops_info,
            surfaces=run_fold.summarize(),
        )
    return row, leaves, signals, state, snap["updated_at"], usage_slice


def _window(primary, project, window_runs, workflow, *, extra_homes=(), include_success=True, audit_only=False,
            surface_fold: surface_telemetry.SurfaceFold | None = None, include_search_path: bool = False):
    for state, rid in experience.run_window(primary, project, window_runs, workflow, extra_homes):
        observed = _observe_run(
            state,
            rid,
            project,
            include_success=include_success,
            audit_only=audit_only,
            surface_fold=surface_fold,
            include_search_path=include_search_path,
        )
        if observed is not None:
            yield observed


def _total(values):
    measured = [value for value in values if value is not None]
    return sum(measured) if measured else None


def _cohorts(state, groups):
    """Keep D1–D4 attached to their full registered populations, even across window boundaries."""
    owners = {row["run_id"]: (row["project"], key) for key, rows in groups.items() for row in rows}
    matches = state.read_query(lambda db: db.execute("""
        SELECT DISTINCT project, json_extract(document, '$.run_id') AS rid,
                        json_extract(document, '$.cohort_digest') AS digest
        FROM optimizations WHERE id GLOB 'rsi:eval:case:v1:*' AND rid IN (SELECT value FROM json_each(?))
        ORDER BY project, digest, rid LIMIT ?""", (json.dumps(list(owners)), MAX_ROWS + 1)).fetchall())
    summaries = {}
    links = defaultdict(list)
    for project, rid, digest in matches[:MAX_ROWS]:
        owner, key = owners[rid]
        if owner != project:
            continue
        if (project, digest) not in summaries:
            scope = {"project": project, "cohort_digest": digest}
            try:
                summary = experience.evaluation_summary(state, **scope)
            except RECEIPT_ERRORS:
                # Never substitute the local window for an unverifiable cohort or oracle.
                scope["incomplete"] = True
                summary = None
            summaries[project, digest] = {**scope, **{
                d: {k: summary[d][k] if summary is not None else None for k in ("k", "n")} for d in ("d1", "d2", "d3", "d4")
            }}
        if summaries[project, digest] not in links[key]:
            links[key].append(summaries[project, digest])
    return links, len(matches) > MAX_ROWS


def _summarize_backend_models(
    records: list[dict[str, Any]],
    *,
    applicable_attempts: int | None = None,
    complete_override: bool | None = None,
) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        grouped[(rec["backend"], rec["model"])].append(rec)
    has_unattributed = (
        (applicable_attempts is not None and len(records) < applicable_attempts)
        or any(rec["backend"] == "unknown" for rec in records)
    )
    backends_with_unknown_model = {rec["backend"] for rec in records if rec["model"] == "unknown"}
    rows: list[dict[str, Any]] = []
    for (backend, model), items in sorted(grouped.items()):
        token_rows = [item["tokens"] for item in items]
        slice_incomplete = (
            complete_override is False
            or has_unattributed
            or (model != "unknown" and backend in backends_with_unknown_model)
        )
        rows.append({
            "backend": backend,
            "model": model,
            "attempts": len(items),
            "tokens": {k: _total(item.get(k) for item in token_rows) for k in _TOKENS},
            "cache_metrics": surface_telemetry.cache_token_summary(
                token_rows,
                applicable_attempts=len(items),
                complete_override=False if slice_incomplete else None,
            ),
        })
    return rows


def _bucket(key, rows, cohorts, usage_slices):
    workflow, scale = key
    wall = sorted(row["wall_s"] for row in rows if row["wall_s"] is not None)
    status = Counter(row["status"] for row in rows)
    completed = status["completed"]
    dispatch_causes = {
        cause: sum(row["dispatch_causes"][cause] for row in rows)
        for cause in surface_telemetry.DISPATCH_CAUSES
    }
    failure_retries = dispatch_causes["failure_retry"]
    all_token_rows = [obs for item in usage_slices for obs in item["rows"]]
    total_applicable = sum(item["applicable_attempts"] for item in usage_slices)
    all_records = [rec for item in usage_slices for rec in item["records"]]
    all_runs_complete = all(item["complete"] for item in usage_slices)
    complete_override = False if not all_runs_complete else None
    return {
        "workflow_id": workflow, "scale_bucket": scale, "total": len(rows),
        "completed": completed, "failed": status["failed"] + status["expired"],
        "cancelled": status["cancelled"] + status["stopped"] + status["aborted"],
        "status_counts": dict(status), "completion_rate": completed / len(rows),
        "wall_s": {"samples": len(wall), "median": median(wall) if wall else None,
                   "p95": wall[math.ceil(0.95 * len(wall)) - 1] if wall else None},
        "active_agent_s": _timing_distribution([row["active_agent_s"] for row in rows]),
        "active_tool_s": _timing_distribution([row["active_tool_s"] for row in rows]),
        "active_overlap_s": _timing_distribution([row["active_overlap_s"] for row in rows]),
        "external_wait_s": _timing_distribution([row["external_wait_s"] for row in rows]),
        "harness_overhead_s": _timing_distribution([row["harness_overhead_s"] for row in rows]),
        "outcome_normalized": {
            "denominator": "completed_runs",
            "completed_runs": completed,
            "active_agent_s_per_completed_run": _complete_ratio([row["active_agent_s"] for row in rows], completed),
            "uncached_tokens_per_completed_run": (
                _complete_ratio([row["tokens"]["uncached_input_tokens"] for row in rows], completed)
                if all(row["token_coverage"]["uncached_input_tokens"]["complete"] for row in rows)
                else None
            ),
            "failure_retries_per_completed_run": round(failure_retries / completed, 6) if completed > 0 else None,
        },
        "tokens": {k: _total(row["tokens"][k] for row in rows) for k in _TOKENS},
        "cache_metrics": surface_telemetry.cache_token_summary(
            all_token_rows,
            applicable_attempts=total_applicable,
            complete_override=complete_override,
        ),
        "by_backend_model": _summarize_backend_models(
            all_records,
            applicable_attempts=total_applicable,
            complete_override=complete_override,
        ),
        **{k: _total(row[k] for row in rows) for k in (
            "retries", "raw_excess_dispatches", "mcp_read_bytes", "mcp_errors", "quality_escapes", "review_requests",
            "review_blockers", "incomplete_attempts", "reconstruction_warnings")},
        "dispatch_causes": dispatch_causes,
        "feedback": {kind: _total(row["feedback"].get(kind, 0) for row in rows if row["feedback"] is not None)
                     for kind in rsi_feedback.KINDS},
        "full_evaluation_cohorts": cohorts,
    }


@assets.without_publication_recovery()
@verification_cache.scope(share=True)
def bucketed_telemetry(state: State, *, project=None, window_runs=50, workflow=None, extra_homes=()) -> dict:
    """Group by packet paths or frozen input files (up to 10, 11–40, 41+).

    Completion uses all selected runs, including pending work. Expiry counts as
    failure, STOP and abort as cancellation. P95 uses nearest rank; awaiting_acceptance
    runs measure execution span to the latest leaf completion (or updated_at). Input
    and output tokens are normalized across providers via ProviderMetrics.normalized_tokens()
    into total_input_tokens (also mirrored in input_tokens, including cache writes when
    reported separately), uncached_input_tokens, cached_input_tokens, cache_write_tokens,
    output_tokens, visible_output_tokens, reasoning_tokens, total_tokens and
    normalized_total. cache_metrics reports token-weighted cache_hit_rate and
    cache_write_rate strictly over compatible observations with non-missing numerator and
    denominator (zero_read_observations is descriptive only). by_backend_model preserves
    attributed per-(backend, model) token and cache breakdowns. Review requests span all
    rounds. Unresolved blockers refer to the final report. Incomplete attempts include one
    additional count per run with unverified run receipts.
    """
    groups = defaultdict(list)
    usage_groups = defaultdict(list)
    per_home = defaultdict(lambda: defaultdict(list))
    fold = surface_telemetry.SurfaceFold()
    for row, _, _, reader, _, usage_slice in _window(state, project, window_runs, workflow, extra_homes=extra_homes, surface_fold=fold):
        key = row["workflow_id"], row["scale_bucket"]
        groups[key].append(row)
        usage_groups[key].append(usage_slice)
        per_home[reader][key].append(row)
    fold.observe_standalone_runs(state, project=project, workflow=workflow, extra_homes=extra_homes, limit=window_runs)
    links, clipped = defaultdict(list), False
    for reader, local in per_home.items():
        cohorts, truncated = _cohorts(reader, local)
        clipped |= truncated
        for key, summaries in cohorts.items():
            links[key].extend(summaries)
    surfaces_raw = fold.summarize()
    reserved = len(canonical_json_bytes({"surfaces": surface_telemetry.surfaces_skeleton(surfaces_raw)})) + 64
    result = incident_clusters.bounded_lists({
        "execution_authorized": False,
        "anti_goodhart": dict(surface_telemetry.ANTI_GOODHART_METADATA),
        "cohort_links_truncated": clipped,
        "buckets": [_bucket(key, rows, links[key], usage_groups[key]) for key, rows in groups.items()],
    }, max_bytes=max(1024, MAX_OUTPUT_BYTES - reserved))
    remaining = MAX_OUTPUT_BYTES - len(canonical_json_bytes(result)) - 32
    result["surfaces"] = surface_telemetry.bound_surfaces(surfaces_raw, max(0, remaining))
    while len(canonical_json_bytes(result)) >= MAX_OUTPUT_BYTES and result["buckets"]:
        result["buckets"].pop()
        result["truncated"] = True
    return result


def _accumulate_grant_audit(
    permissions: dict[tuple[str, str, str, str], dict[str, Any]],
    row: Mapping[str, Any],
    leaves: Mapping[str, Mapping[str, Any]],
    signals: Mapping[str, _Leaf],
    *,
    include_witnesses: bool = False,
    require_complete_for_unobserved: bool = False,
) -> None:
    """Accumulate per-(project, workflow, leaf, grant) declaration/dispatch/use counts."""
    complete_evidence = not require_complete_for_unobserved or row.get("incomplete_attempts") == 0
    for path, leaf in leaves.items():
        sig = signals[path]
        for grant in sorted(set(_grants(leaf)) | sig.tools):
            key = (row["project"], row["workflow_id"], path, grant)
            entry = permissions.get(key)
            if entry is None:
                entry = {
                    "declared_runs": 0,
                    "dispatched_runs": 0,
                    "observed_runs": 0,
                    **({"witness_run_ids": []} if include_witnesses else {}),
                }
                permissions[key] = entry
            custom_unobserved = (
                require_complete_for_unobserved
                and grant == "shell"
                and sig.attempts > 0
                and sig.custom_runner_attempts == sig.attempts
            )
            if complete_evidence and not custom_unobserved:
                entry["declared_runs"] += 1
                if sig.attempts:
                    entry["dispatched_runs"] += 1
                    if include_witnesses:
                        entry["witness_run_ids"].append(row["run_id"])
            if grant in sig.used:
                entry["observed_runs"] += 1


def _is_writer_leaf(leaf: Mapping[str, Any]) -> bool:
    if "capability" in leaf:
        return False
    perms = leaf.get("permissions")
    if not isinstance(perms, Mapping):
        return False
    writes = perms.get("write") or ()
    has_workspace_write = any(
        isinstance(w, str) and (w == "workspace" or w.startswith("workspace/"))
        for w in writes
    )
    return has_workspace_write or bool(perms.get("shell"))


def _is_readonly_leaf(leaf: Mapping[str, Any]) -> bool:
    perms = leaf.get("permissions")
    if not isinstance(perms, Mapping):
        return False
    return not bool(perms.get("write")) and not bool(perms.get("shell"))


def _workflow_topology_facts(
    leaves: Mapping[str, Mapping[str, Any]],
    classification: surface_telemetry.DispatchClassification | None,
) -> dict[str, int]:
    """Compute compact leaf count, read-only leaf count, and longest serial chain depth."""
    leaf_count = len(leaves)
    if leaf_count == 0:
        return {"leaf_count": 0, "readonly_leaf_count": 0, "serial_chain_depth": 0}
    readonly_leaf_count = sum(1 for lf in leaves.values() if _is_readonly_leaf(lf))

    if any("depends_on" in lf for lf in leaves.values()):
        memo: dict[str, int] = {}

        def _depth(node_path: str, visiting: set[str]) -> int:
            if node_path in memo:
                return memo[node_path]
            if node_path in visiting:
                return 1
            visiting.add(node_path)
            raw_deps = leaves.get(node_path, {}).get("depends_on") or ()
            deps = [dep for dep in raw_deps if isinstance(dep, str) and dep in leaves and dep != node_path]
            best = 1 + max((_depth(dep, visiting) for dep in deps), default=0)
            visiting.remove(node_path)
            memo[node_path] = best
            return best

        serial_chain_depth = max((_depth(p, set()) for p in leaves), default=1)
    else:
        serial_chain_depth = 1
    return {
        "leaf_count": leaf_count,
        "readonly_leaf_count": readonly_leaf_count,
        "serial_chain_depth": serial_chain_depth,
    }


def _review_independence_facts(
    leaves: Mapping[str, Mapping[str, Any]],
    usage_slice: Mapping[str, Any],
    classification: surface_telemetry.DispatchClassification | None,
    row: Mapping[str, Any],
) -> dict[str, bool]:
    """Compute compact writer/reviewer independence & execution facts for one run."""
    reviewer_paths = {p for p, lf in leaves.items() if lf.get("role") == "reviewer" and "capability" not in lf}
    writer_paths = {p for p, lf in leaves.items() if p not in reviewer_paths and _is_writer_leaf(lf)}
    has_writer_and_reviewer = bool(writer_paths and reviewer_paths)
    weakened_review_requirement = any(
        leaves[p].get("review_requirement", "required") != "required"
        for p in reviewer_paths
    )
    reviewer_completed = bool(
        (classification is not None and any(classification.completed_attempts.get(p, 0) > 0 for p in reviewer_paths))
        or (row.get("summary") or {}).get("review_outcome") is not None
    )

    same_writer_reviewer_regime = False
    if has_writer_and_reviewer:
        writer_obs: set[str] = set()
        reviewer_obs: set[str] = set()
        for rec in usage_slice.get("records") or ():
            backend = rec.get("backend")
            model = rec.get("model")
            node = rec.get("node")
            if backend in (None, "", "unknown") or model in (None, "", "unknown"):
                continue
            regime = f"{backend}/{model}"
            if node in writer_paths:
                writer_obs.add(regime)
            if node in reviewer_paths:
                reviewer_obs.add(regime)
        if writer_obs and reviewer_obs:
            same_writer_reviewer_regime = len(writer_obs) == 1 and writer_obs == reviewer_obs
        else:
            route_entries = usage_slice.get("admitted_route_entries") or ()
            if any(entry.get("path") for entry in route_entries):
                writer_adm = {entry["regime"] for entry in route_entries if entry.get("path") in writer_paths}
                reviewer_adm = {entry["regime"] for entry in route_entries if entry.get("path") in reviewer_paths}
                if writer_adm and reviewer_adm:
                    same_writer_reviewer_regime = len(writer_adm) == 1 and writer_adm == reviewer_adm
            else:
                all_regimes = list(usage_slice.get("admitted_regimes") or ())
                same_writer_reviewer_regime = len(all_regimes) == 1

    return {
        "has_writer_and_reviewer": has_writer_and_reviewer,
        "weakened_review_requirement": weakened_review_requirement,
        "same_writer_reviewer_regime": same_writer_reviewer_regime,
        "reviewer_completed": reviewer_completed,
    }


def _leaf_skew_facts(
    leaves: Mapping[str, Mapping[str, Any]],
    classification: surface_telemetry.DispatchClassification | None,
) -> dict[str, dict[str, Any]]:
    """Compute compact per-leaf elapsed, retry, timeout, and dependency facts for one run."""
    if classification is None or len(leaves) < 2:
        return {}
    facts: dict[str, dict[str, Any]] = {}
    for path, leaf in leaves.items():
        causes = classification.leaf_causes.get(path)
        dispatched = sum(causes.values()) if causes else 0
        completed = int(classification.completed_attempts.get(path, 0))
        failed = int(classification.failed_attempts.get(path, 0))
        timeouts = int(classification.timeout_attempts.get(path, 0))
        waits = int(classification.waits.get(path, 0))
        resolved_durs = classification.attempt_resolved_durations.get(path)
        if resolved_durs:
            valid_durs = [d for d in resolved_durs if d is not None]
            all_closed_timed = len(valid_durs) == len(resolved_durs)
            closed_count = len(resolved_durs)
        else:
            active_durs = classification.attempt_active_durations.get(path) or ()
            wall_durs = classification.attempt_wall_durations.get(path) or ()
            if active_durs and (not wall_durs or len(active_durs) == len(wall_durs)):
                valid_durs = list(active_durs)
            elif wall_durs:
                valid_durs = list(wall_durs)
            else:
                valid_durs = []
            closed_count = max(completed + failed + waits, len(valid_durs))
            all_closed_timed = (len(valid_durs) == closed_count) if closed_count > 0 else True
        attempts = max(dispatched, closed_count, len(valid_durs))
        if attempts == 0:
            elapsed_s: float | None = None
            timing_complete = True
        else:
            has_full_coverage = all_closed_timed and len(valid_durs) >= attempts and len(valid_durs) > 0
            elapsed_s = round(sum(valid_durs), 6) if has_full_coverage else None
            timing_complete = bool(has_full_coverage and elapsed_s is not None and elapsed_s > 0)
        raw_deps = leaf.get("depends_on") or ()
        deps = sorted(dep for dep in raw_deps if isinstance(dep, str) and dep in leaves and dep != path)
        facts[path] = {
            "elapsed_s": elapsed_s,
            "attempts": attempts,
            "failed": failed,
            "timeouts": timeouts,
            "failure_retries": int(causes.get("failure_retry", 0)) if causes else 0,
            "depends_on": deps,
            "timing_complete": timing_complete,
        }
    return facts


class _PerProjectSurfaceFold:
    """Route Autopilot runs into per-project SurfaceFold instances without cross-project mixing."""

    def __init__(self) -> None:
        self.folds: dict[str, surface_telemetry.SurfaceFold] = {}

    def observe_autopilot_run(self, state: State, snap: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        owner = str(snap["project"])
        fold = self.folds.get(owner)
        if fold is None:
            fold = surface_telemetry.SurfaceFold()
            self.folds[owner] = fold
        fold.observe_autopilot_run(state, snap, *args, **kwargs)


def _compute_positive_opportunities(
    state: State,
    *,
    project=None,
    window_runs=50,
    workflow=None,
    objective=None,
    extra_homes=(),
    max_witnesses: int | None = 6,
    check_dismissals: bool = True,
) -> dict[str, Any]:
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    usage_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    all_rows: list[dict[str, Any]] = []
    project_folds = _PerProjectSurfaceFold()
    permissions: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for row, leaves, signals, _, _, usage_slice in _window(
        state, project, window_runs, workflow, extra_homes=extra_homes, surface_fold=project_folds,  # type: ignore[arg-type]
    ):
        pkey = (row["project"], row["workflow_id"], row["scale_bucket"])
        groups[pkey].append(row)
        usage_groups[pkey].append(usage_slice)
        observed_regimes = sorted({
            f"{rec['backend']}/{rec['model']}"
            for rec in usage_slice["records"]
            if rec.get("backend") not in (None, "", "unknown")
            and rec.get("model") not in (None, "", "unknown")
        })
        classification = usage_slice.get("classification")
        topology_facts = _workflow_topology_facts(leaves, classification)
        review_facts = _review_independence_facts(leaves, usage_slice, classification, row)
        leaf_facts = _leaf_skew_facts(leaves, classification)
        attempted_leaf_facts = [info for info in leaf_facts.values() if info["attempts"] > 0]
        leaf_timing_complete = bool(attempted_leaf_facts) and all(
            info["timing_complete"] for info in attempted_leaf_facts
        )
        all_rows.append({
            **row,
            **topology_facts,
            **review_facts,
            "leaf_timings": leaf_facts,
            "leaf_timing_complete": leaf_timing_complete,
            "model_regimes": observed_regimes or list(usage_slice.get("admitted_regimes") or ()),
        })
        _accumulate_grant_audit(
            permissions,
            row,
            leaves,
            signals,
            include_witnesses=True,
            require_complete_for_unobserved=True,
        )
    unobserved_in_window = [
        {"project": owner, "workflow_id": wf, "leaf": path, "grant": grant, **counts}
        for (owner, wf, path, grant), counts in sorted(permissions.items())
        if counts["dispatched_runs"] > 0 and counts["observed_runs"] == 0
    ]
    if project is not None and project not in project_folds.folds:
        project_folds.folds[project] = surface_telemetry.SurfaceFold()
    surfaces_by_project: dict[str, dict[str, Any]] = {}
    for owner, fold in sorted(project_folds.folds.items()):
        fold.observe_standalone_runs(state, project=owner, workflow=workflow, extra_homes=extra_homes, limit=window_runs)
        surfaces_by_project[owner] = {
            "summary": fold.summarize(),
            "contributing_runs": fold.contributing_run_ids(),
        }
    buckets = [
        {**_bucket((wf, scale), rows, [], usage_groups[(owner, wf, scale)]), "project": owner}
        for (owner, wf, scale), rows in sorted(groups.items())
    ]

    report = _opportunity_index.derive_opportunities(
        buckets,
        {},
        all_rows,
        audit={"unobserved_in_window": unobserved_in_window},
        project=project,
        objective=objective,
        max_witnesses=max_witnesses,
        surfaces_by_project=surfaces_by_project,
    )
    if check_dismissals and report.get("opportunities"):
        State(state.root, read_only=True).read_query(
            lambda db: _opportunity_index.annotate_dismissals(
                report,
                lambda owner, key: rsi_custody.is_advisory_dismissed(db, owner, key),
            )
        )
    return report


@assets.without_publication_recovery()
@verification_cache.scope(share=True)
def positive_opportunities(
    state: State,
    *,
    project=None,
    window_runs=50,
    workflow=None,
    objective=None,
    extra_homes=(),
) -> dict:
    """Derive ranked positive-RSI & model-unhobbling opportunities in one read-only window pass."""
    report = _compute_positive_opportunities(
        state,
        project=project,
        window_runs=window_runs,
        workflow=workflow,
        objective=objective,
        extra_homes=extra_homes,
        max_witnesses=6,
        check_dismissals=True,
    )
    return incident_clusters.bounded_lists(report, max_bytes=MAX_OUTPUT_BYTES)


def _forge_target_binding(opp: Mapping[str, Any]) -> tuple[str, str, str, str]:
    raw_target = opp.get("target")
    target: Mapping[str, Any] = raw_target if isinstance(raw_target, Mapping) else {}
    surface = str(target.get("surface") or "workflow")
    target_id = str(target.get("id") or opp.get("workflow_id") or "unknown")
    wf_id = str(opp.get("workflow_id") or target_id)
    target_kind = surface if surface in ("workflow", "agent", "skill") else "workflow"
    verify_target_id = wf_id if target_kind == "workflow" and ":" in target_id else target_id
    return surface, target_id, target_kind, verify_target_id


@assets.without_publication_recovery()
@verification_cache.scope(share=True)
def scaffold_forge_from_opportunity(
    state: State,
    *,
    project: str,
    opportunity_key: str,
    workflow: str | None = None,
    window_runs: int = 50,
    extra_homes: Sequence[Path] = (),
) -> dict[str, Any]:
    """Build an advisory template-forge brief and comparison manifest skeleton from an opportunity_key."""
    if not isinstance(project, str) or not project.strip():
        raise ValueError("scaffold-forge requires a non-empty --project")
    if not isinstance(opportunity_key, str) or not opportunity_key.strip():
        raise ValueError("scaffold-forge requires a non-empty --opportunity key")
    report = _compute_positive_opportunities(
        state,
        project=project,
        window_runs=window_runs,
        workflow=workflow,
        extra_homes=extra_homes,
        max_witnesses=6,
        check_dismissals=True,
    )
    matched = next(
        (item for item in report.get("opportunities", ()) if item.get("opportunity_key") == opportunity_key),
        None,
    )
    if matched is None:
        raise ValueError(
            f"Unknown opportunity_key {opportunity_key!r} for project {project!r} "
            f"(workflow={workflow!r}, window_runs={window_runs})"
        )
    target_surface, target_id, target_kind, verify_target_id = _forge_target_binding(matched)
    wf_id = str(matched.get("workflow_id") or verify_target_id)
    objective = str(matched["objective"])
    family = str(matched["family"])
    suggested = matched.get("suggested_comparison") or {}
    predeclared_criteria = str(suggested.get("predeclared_criteria") or "")
    suggested_arms = list(suggested.get("arms") or ("incumbent", "simplified", "proposed"))
    stat_unit = matched.get("statistical_unit") or {}
    witness_run_ids = list(stat_unit.get("witness_run_ids") or ())
    eligible_runs = int(stat_unit.get("eligible_runs") or 0)
    distinct_tasks = int(stat_unit.get("distinct_tasks") or 0)
    witness_lines = (
        "\n".join(f"- `{rid}`" for rid in witness_run_ids)
        if witness_run_ids
        else "- (none recorded in window)"
    )
    raw_model_id = matched.get("model_id")
    observed_regimes = (
        [part.strip() for part in raw_model_id.split("+") if part.strip()]
        if isinstance(raw_model_id, str) and raw_model_id.strip()
        else []
    )
    if len(observed_regimes) == 1:
        template_model_id = observed_regimes[0]
        model_line = f"- **Model regime**: `{observed_regimes[0]}`\n"
    elif len(observed_regimes) > 1:
        template_model_id = "<MODEL_ID>"
        model_line = f"- **Observed model regimes**: {', '.join(f'`{regime}`' for regime in observed_regimes)}\n"
    else:
        template_model_id = "<MODEL_ID>"
        model_line = ""
    challenger_arms = [arm for arm in suggested_arms if arm != "incumbent"]
    if challenger_arms == ["simplified"]:
        deliverable_arms_line = (
            f"1. Construct a strictly simpler ablation (`simplified`) "
            f"against the frozen `incumbent` for `{target_surface}:{target_id}`.\n"
        )
    elif challenger_arms == ["proposed"]:
        deliverable_arms_line = (
            f"1. Construct a targeted candidate (`proposed`) "
            f"against the frozen `incumbent` for `{target_surface}:{target_id}`.\n"
        )
    else:
        deliverable_arms_line = (
            f"1. Construct a strictly simpler ablation (`simplified`) and a targeted candidate (`proposed`) "
            f"against the frozen `incumbent` for `{target_surface}:{target_id}`.\n"
        )
    if len(suggested_arms) == 2:
        arm_phrase = f"{suggested_arms[0]} and {suggested_arms[1]}"
    elif len(suggested_arms) > 2:
        arm_phrase = f"{', '.join(suggested_arms[:-1])}, and {suggested_arms[-1]}"
    else:
        arm_phrase = ", ".join(suggested_arms)
    forge_task_brief = (
        f"# Template-Forge Task Brief (`{matched['opportunity_key'][:12]}`)\n\n"
        f"> Advisory scaffold only (`execution_authorized=false`, `advisory_only=true`). "
        f"Run `ergora-template-forge` with paired comparison evaluation before proposing adoption.\n\n"
        f"## Opportunity Summary\n\n"
        f"- **Project**: `{project}`\n"
        f"- **Opportunity Key**: `{matched['opportunity_key']}`\n"
        f"- **Family**: `{family}`\n"
        f"- **Predeclared Objective**: `{objective}`\n"
        f"- **Target**: `{target_surface}` / `{target_id}`\n"
        f"- **Workflow**: `{wf_id}`\n"
        f"{model_line}"
        f"- **Statistical Unit**: `eligible_runs={eligible_runs}`, `distinct_tasks={distinct_tasks}`\n\n"
        f"## Observed Signal & Rationale\n\n"
        f"- **Observed**: {matched.get('observed', '')}\n"
        f"- **Why it matters**: {matched.get('why_it_matters', '')}\n"
        f"- **Uncertainty / Risks**: {matched.get('uncertainty', '')}\n\n"
        f"## Predeclared Comparison Contract\n\n"
        f"- **Suggested arms**: {', '.join(f'`{arm}`' for arm in suggested_arms)}\n"
        f"- **Predeclared criteria**: {predeclared_criteria}\n\n"
        f"## Witness Run IDs\n\n"
        f"{witness_lines}\n\n"
        f"## Required Deliverables for `ergora-template-forge`\n\n"
        f"{deliverable_arms_line}"
        f"2. Fill `comparison_manifest_template.json` with pinned digests, held-out tasks, and protected "
        f"control cases, then produce a host-signed comparison archive.\n"
        f"3. Verify with `ergora exp verify-comparison` and require explicit operator approval via "
        f"`ergora exp adopt --approve` before any promotion.\n"
    )
    arms_template: dict[str, dict[str, str]] = {
        arm: {
            "role": arm,
            "workflow_digest": f"<{arm.upper()}_WORKFLOW_SHA256>",
            "bundle_path": f"<PATH_TO_{arm.upper()}_BUNDLE>",
        }
        for arm in suggested_arms
    }
    comparison_manifest_template: dict[str, Any] = {
        "template_schema_version": 1,
        "advisory_only": True,
        "execution_authorized": False,
        "opportunity_key": matched["opportunity_key"],
        "project": project,
        "workflow_id": wf_id,
        "target": {"surface": target_surface, "id": target_id},
        "improvement_objective": objective,
        "predeclared_criteria": predeclared_criteria,
        "objective": f"Compare {arm_phrase} arms for {target_id} ({objective})",
        "suggested_arms": suggested_arms,
        "arms": arms_template,
        "cases": [
            {
                "case_id": "primary-fault-1",
                "input_digest": "<CASE_INPUT_SHA256>",
                "kind": "review_fault",
                "oracle": {"required_defects": ["<REQUIRED_DEFECT_ID>"]},
                "protected": False,
                "role": "target",
            },
            {
                "case_id": "protected-control-1",
                "input_digest": "<PROTECTED_CONTROL_SHA256>",
                "kind": "review_clean",
                "oracle": {},
                "protected": True,
                "role": "control",
            },
        ],
        "witness_run_ids": witness_run_ids,
        "grader_sha256": "<GRADER_SHA256>",
        "environment": "<ENVIRONMENT_LABEL>",
        "model_id": template_model_id,
        **({"observed_model_regimes": observed_regimes} if observed_regimes else {}),
        "routing_id": "<ROUTING_ID>",
        "reasoning_mode": "<REASONING_MODE>",
        "effort": "<EFFORT>",
        "sampling": {"temperature": 0},
        "repeats": 1,
        "min_repeats": 1,
        "budget_micros": 10_000_000,
        "wall_seconds": 600.0,
    }
    verify_cmd = shlex.join([
        "ergora", "exp", "verify-comparison",
        "--project", project,
        "--target-kind", target_kind,
        "--target-id", verify_target_id,
        "--objective", objective,
        "--incumbent-digest", "<INCUMBENT_SHA256>",
        "--candidate-digest", "<CANDIDATE_SHA256>",
        "--archive", "<COMPARISON_ARCHIVE_JSON>",
        "--trusted-archive-sha256", "<TRUSTED_ARCHIVE_SHA256>",
        "--workflow", wf_id,
        "--opportunity", matched["opportunity_key"],
        "--out", "verification-receipt.json",
    ])
    adopt_cmd = shlex.join([
        "ergora", "exp", "adopt",
        "--id", "<OPTIMIZATION_ID>",
        "--expected-revision", "<REVISION>",
        "--selected-digest", "<CANDIDATE_SHA256>",
        "--verification", "verification-receipt.json",
        "--approve",
    ])
    return {
        "execution_authorized": False,
        "advisory_only": True,
        "opportunity": {
            "opportunity_key": matched["opportunity_key"],
            "family": family,
            "objective": objective,
            "project": project,
            "workflow_id": wf_id,
            "model_id": matched.get("model_id"),
            "target": {"surface": target_surface, "id": target_id},
            "observed": matched.get("observed"),
            "why_it_matters": matched.get("why_it_matters"),
            "uncertainty": matched.get("uncertainty"),
            "suggested_comparison": suggested,
            "statistical_unit": stat_unit,
            "metrics": matched.get("metrics") or {},
            "priority_score": matched.get("priority_score"),
            "dismissed": bool(matched.get("dismissed", False)),
        },
        "forge_task_brief": forge_task_brief,
        "comparison_manifest_template": comparison_manifest_template,
        "next_commands": {
            "verify_comparison": verify_cmd,
            "adopt": adopt_cmd,
        },
    }


@verification_cache.scope(share=True)
def find_observed_advisory(state: State, *, project: str, cluster_key: str, run_id: str | None = None, max_runs: int = MAX_ROWS):
    """Find a failure-cluster witness first, then an observed positive-RSI opportunity witness."""
    witness = experience.find_observed_cluster(state, project=project, cluster_key=cluster_key, run_id=run_id, max_runs=max_runs)
    if witness is not None:
        return witness
    local = State(state.root, read_only=True)
    lookup_window = min(MAX_ROWS, max(int(max_runs), 200))
    workflows_to_try: list[str | None] = [None]
    if run_id is not None:
        wf_row = local.read_query(lambda db: db.execute(
            "SELECT coalesce(json_extract(document, '$.workflow.id'), json_extract(document, '$.workflow')) "
            "FROM autopilot_runs WHERE run_id=? AND project=?",
            (run_id, project),
        ).fetchone())
        if not wf_row:
            return None
        wf_id = str(wf_row[0]) if wf_row[0] else None
        workflows_to_try = [wf_id, None] if wf_id is not None else [None]

    for wf_scope in workflows_to_try:
        report = _compute_positive_opportunities(
            local,
            project=project,
            window_runs=lookup_window,
            workflow=wf_scope,
            max_witnesses=None,
            check_dismissals=False,
        )
        for opp in report.get("opportunities", ()):
            if opp["opportunity_key"] != cluster_key:
                continue
            w_rids = opp["statistical_unit"]["witness_run_ids"]
            if run_id is not None:
                if run_id not in w_rids:
                    continue
                candidates = [run_id]
            else:
                candidates = list(w_rids)
            for witness_rid in candidates:
                snap = experience._run_fence(local, witness_rid, project)
                if snap["latest_seq"] <= 0:
                    continue
                out = {**snap, "group_by": "opportunity", "seq": snap["latest_seq"], "cluster_key": cluster_key}
                out["sha256"] = local.read_query(lambda db, w=out: incident_clusters.witness_digest(db, w))
                return out
    return None


def dismiss_advisory(state: State, *, project: str, cluster_key: str, reason: str | None = None, run_id: str | None = None) -> dict:
    """Dismiss either an observed failure cluster or an observed positive-RSI opportunity."""
    return rsi_custody.dismiss_advisory(
        state,
        project=project,
        cluster_key=cluster_key,
        reason=reason,
        run_id=run_id,
        find_observed_cluster=find_observed_advisory,
    )


@assets.without_publication_recovery()
@verification_cache.scope(share=True)
def trajectory_view(state: State, *, project=None, window_runs=50, include_success=True, workflow=None, extra_homes=()) -> dict:
    """Return trace pointers, unified Search-Path facts, and explicit window coverage."""
    rows = [
        row
        for row, _, _, _, _, _ in _window(
            state,
            project,
            window_runs,
            workflow,
            include_success=include_success,
            extra_homes=extra_homes,
            include_search_path=True,
        )
    ]
    coverage_placeholder = {
        "window_limit": window_runs,
        "matched_runs": len(rows),
        "returned_runs": len(rows),
        "truncated": True,
    }
    reserved = len(canonical_json_bytes({"window_coverage": coverage_placeholder})) + 64
    result = incident_clusters.bounded_lists(
        {"execution_authorized": False, "trajectories": rows},
        max_bytes=max(1024, MAX_OUTPUT_BYTES - reserved),
    )
    returned = len(result["trajectories"])
    truncated = bool(result.get("truncated") or returned < len(rows))
    if truncated:
        result["truncated"] = True
    result["window_coverage"] = {
        "window_limit": window_runs,
        "matched_runs": len(rows),
        "returned_runs": returned,
        "truncated": truncated,
    }
    return result


@assets.without_publication_recovery()
@verification_cache.scope(share=True)
def run_trajectory(state: State, run_id: str) -> dict[str, Any]:
    """Return the read-only Search-Path trajectory projection for one Autopilot run."""
    reader = State(state.root, read_only=True)
    exists = reader.read_query(lambda db: db.execute(
        "SELECT 1 FROM autopilot_runs WHERE run_id=?",
        (run_id,),
    ).fetchone())
    if not exists:
        raise engine.AutopilotNotFoundError(f"Unknown Autopilot run: {run_id}")
    observed = _observe_run(
        reader,
        run_id,
        None,
        include_success=True,
        include_search_path=True,
        include_backend_models=True,
    )
    if observed is None:
        raise engine.AutopilotNotFoundError(f"Unknown Autopilot run: {run_id}")
    row, *_ = observed
    return {"execution_authorized": False, "trajectory": row}


@assets.without_publication_recovery()
@verification_cache.scope(share=True)
def passive_affordance_audit(state: State, *, project=None, window_runs=50, workflow=None, extra_homes=()) -> dict:
    """Compare positive observations on the same project, workflow, leaf and grant.

    A burst is two or more observed failures in one run. Include each contributing leaf.
    Unobserved grants can reflect missing instrumentation or an undispatched branch.
    """
    bursts, denials, incomplete, compactions, active_runs = [], [], [], [], []
    permissions = {}
    diagnostics = Diagnostics()
    for row, leaves, signals, _, updated_at, _ in _window(state, project, window_runs, workflow, audit_only=True, extra_homes=extra_homes):
        identity = {k: row[k] for k in ("project", "workflow_id", "run_id", "status")}
        if row["incomplete_attempts"]:
            incomplete.append({**identity, "attempts": row["incomplete_attempts"],
                               "reconstruction_warnings": row["reconstruction_warnings"]})
        errors = sum(s.mcp_errors + s.other_errors for s in signals.values())
        run_compactions = 0
        for path, signal in signals.items():
            count = signal.mcp_errors + signal.other_errors
            if count and errors >= 2:
                bursts.append({**identity, "leaf": path, "errors": count, "run_errors": errors})
            diagnostics.include({**identity, "leaf": path}, signal.diagnostics)
            if signal.diagnostics.compactions:
                run_compactions += signal.diagnostics.compactions
                compactions.append({**identity, "leaf": path, "count": signal.diagnostics.compactions})
            if signal.denials:
                denials.append({**identity, "leaf": path, "count": signal.denials})
        if row["status"] not in engine.TERMINAL_STATUSES:
            active_runs.append({
                **identity,
                "round": row["rounds"],
                "updated_at": updated_at,
                "attempts": sum(s.attempts for s in signals.values()),
                "compactions": run_compactions,
                "errors": errors,
            })
        _accumulate_grant_audit(
            permissions,
            row,
            leaves,
            signals,
            include_witnesses=False,
            require_complete_for_unobserved=False,
        )
    return incident_clusters.bounded_lists({
        "execution_authorized": False,
        "active_runs": active_runs,
        "provider_rejections": diagnostics.rejections, "permission_denials": denials, "tool_error_bursts": bursts,
        "command_failures": diagnostics.failures(),
        "compaction_events": compactions,
        "unobserved_in_window": [
            {"project": owner, "workflow_id": wf, "leaf": path, "grant": grant, **counts}
            for (owner, wf, path, grant), counts in permissions.items() if not counts["observed_runs"]
        ],
        "incomplete_receipts": incomplete,
    })
