"""Read-only run-bound session projection owned by the Autopilot coordinator."""

from __future__ import annotations

import json
import shlex
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ergora.autopilot.attempts import tool_nodes
from ergora.autopilot.policy import profiles, slice_metrics
from ergora.autopilot.policy._types import (
    TERMINAL_STATUSES,
    AutopilotConflictError,
    AutopilotNotFoundError,
    ClockFn,
    current_epoch,
    measure_tick,
)
from ergora.autopilot.settlement import _acceptance
from ergora.autopilot.state import _measurement_history, _measurements, _store, external_ops
from ergora.storage.state import State

_OPEN_EXTERNAL_STATES = (external_ops.WAITING, external_ops.RUNNING, external_ops.UNKNOWN)
_POST_RESOLUTION_STATES = (external_ops.RUNNING, "confirmed_absent", "abandoned")
_ACTIVE_OPS_DISPLAY_LIMIT = 24
_SNAPSHOT_RETRIES = 3


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _int_or_none(value: Any) -> int | None:
    return value if type(value) is int else None


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def _cli_prefix(home: Path | None) -> list[str]:
    return ["ergora", "--home", str(home)] if home is not None else ["ergora"]


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _active_sprint_balance(run: dict[str, Any], pending_window: float) -> dict[str, Any] | None:
    """Compute unpaid active sprint budget balance without mutating the run."""
    sprint_window = _as_dict(run.get("sprint_window"))
    window_writer = sprint_window.get("writer")
    opening_spent = _int_or_none(sprint_window.get("opening_spent_ms"))

    def compute_one(raw_budget: dict[str, Any], *, apply_window: bool) -> dict[str, Any] | None:
        try:
            profiles.remaining_sprint_seconds(raw_budget)
        except ValueError:
            return None
        effective = dict(raw_budget)
        if apply_window and pending_window > 0 and opening_spent is not None:
            try:
                charged = profiles.charge_sprint_budget(
                    {**raw_budget, "active_spent_ms": opening_spent},
                    pending_window,
                )
                if charged["active_spent_ms"] > effective["active_spent_ms"]:
                    effective = charged
            except ValueError:
                pass
        limit_ms = int(effective["active_limit_ms"])
        spent_ms = int(effective["active_spent_ms"])
        rem_s = profiles.remaining_sprint_seconds(effective)
        return {
            "active_limit_seconds": round(limit_ms / 1000.0, 3),
            "active_spent_seconds": round(spent_ms / 1000.0, 3),
            "active_remaining_seconds": round(rem_s, 3),
        }

    top_budget = run.get("sprint_budget")
    if isinstance(top_budget, dict):
        return compute_one(top_budget, apply_window=bool(sprint_window))

    by_writer: dict[str, dict[str, Any]] = {}
    nodes = _as_dict(run.get("node_states"))
    for path, node in nodes.items():
        if not isinstance(node, dict) or not isinstance(node.get("sprint_budget"), dict):
            continue
        bal = compute_one(node["sprint_budget"], apply_window=(window_writer == path))
        if bal is not None:
            by_writer[str(path)] = bal
    if not by_writer:
        return None
    if len(by_writer) == 1:
        return next(iter(by_writer.values()))
    return {
        "active_limit_seconds": round(sum(b["active_limit_seconds"] for b in by_writer.values()), 3),
        "active_spent_seconds": round(sum(b["active_spent_seconds"] for b in by_writer.values()), 3),
        "active_remaining_seconds": round(min(b["active_remaining_seconds"] for b in by_writer.values()), 3),
        "by_writer": by_writer,
    }


def _parse_iso_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _live_active_window_seconds(run: dict[str, Any], *, clock: ClockFn | None = None) -> float:
    """Measure live active execution elapsed time once, excluding idle waits and settled states."""
    status = str(run.get("status") or "")
    if status not in {"running", "stopping"}:
        return 0.0
    if run.get("pending_measurement"):
        return 0.0
    in_flight = _store.active_in_flight_list(run)
    if not in_flight:
        return 0.0
    nodes = _as_dict(run.get("node_states"))
    active_entries = [
        entry
        for entry in in_flight
        if _as_dict(nodes.get(str(entry.get("node") or ""))).get("status") != external_ops.WAITING
    ]
    if not active_entries:
        return 0.0

    now_mono = measure_tick(clock)
    sprint_window = _as_dict(run.get("sprint_window"))
    sprint_started = _float_or_none(sprint_window.get("started"))
    if sprint_started is not None and now_mono >= sprint_started:
        return max(0.0, now_mono - sprint_started)

    mono_starts: list[float] = []
    epoch_starts: list[float] = []
    for entry in active_entries:
        booked_mono = _float_or_none(entry.get("booked_monotonic"))
        grant = _as_dict(entry.get("timeout_grant"))
        if booked_mono is None:
            booked_mono = _float_or_none(grant.get("booked_monotonic"))
        if booked_mono is not None and now_mono >= booked_mono:
            mono_starts.append(booked_mono)
        booked_epoch = _float_or_none(grant.get("booked_epoch"))
        if booked_epoch is None:
            booked_epoch = _parse_iso_epoch(entry.get("dispatched_at"))
        if booked_epoch is not None:
            epoch_starts.append(booked_epoch)

    if mono_starts:
        return max(0.0, now_mono - min(mono_starts))
    if epoch_starts:
        return max(0.0, current_epoch(clock) - min(epoch_starts))
    return 0.0


def _safe_active_contract(run: dict[str, Any]) -> dict[str, Any]:
    if isinstance(run.get("admission"), dict):
        return _as_dict(_measurements.active_contract(run))
    return _as_dict(run.get("revised_contract"))


def remaining_grant_balances(run: dict[str, Any], *, clock: ClockFn | None = None) -> dict[str, Any]:
    """Share read-only wall, tool-clock, active sprint, and shot accounting with Autopilot dispatch."""
    config = _as_dict(run.get("config"))
    budget = _as_dict(config.get("budget"))
    admission = _as_dict(run.get("admission"))

    wall_total = _float_or_none(budget.get("wall_seconds"))
    settled_elapsed = _float_or_none(run.get("execution_elapsed_seconds")) or 0.0
    external_wait = _float_or_none(run.get("external_wait_seconds")) or 0.0
    pending_window = _float_or_none(run.get("pending_window_seconds")) or 0.0
    live_window = _live_active_window_seconds(run, clock=clock)
    active_window = max(pending_window, live_window)
    effective_elapsed = round(settled_elapsed + active_window, 4)

    wall_remaining: float | None = max(0.0, wall_total - effective_elapsed) if wall_total is not None else None
    tool_clock_remaining: float | None = None
    tool_clock_status: str | None = None
    if "tool_clock" in admission:
        try:
            raw_tool_rem = float(tool_nodes.remaining_budget(run))
            tool_clock_remaining = max(0.0, round(raw_tool_rem, 3))
            tool_clock_status = "live"
            if wall_remaining is not None:
                wall_remaining = max(0.0, min(wall_remaining, raw_tool_rem))
            else:
                wall_remaining = max(0.0, raw_tool_rem)
        except (ValueError, KeyError, TypeError):
            tool_clock_status = "unavailable"
            wall_remaining = None

    if wall_remaining is not None:
        wall_remaining = round(wall_remaining, 3)

    rounds_current = _int_or_none(run.get("round")) or 0
    rounds_max = _int_or_none(budget.get("max_rounds"))
    rounds_remaining = max(0, rounds_max - rounds_current) if rounds_max is not None else None

    contract_dict = _safe_active_contract(run)
    shots_limit = _int_or_none(contract_dict.get("shot_limit"))
    shots_spent = _int_or_none(run.get("shots_spent"))
    if shots_spent is None and shots_limit is not None:
        shots_spent = sum(1 for _ in _measurement_history.shots(run))
    shots_remaining = max(0, shots_limit - shots_spent) if shots_limit is not None and shots_spent is not None else None

    tools: set[str] = set()
    raw_tools = config.get("allowed_tools")
    if isinstance(raw_tools, list):
        tools.update(str(item) for item in raw_tools if isinstance(item, str) and item)
    tool_bindings = admission.get("tool_bindings")
    if isinstance(tool_bindings, dict):
        for binding in tool_bindings.values():
            if isinstance(binding, dict) and isinstance(binding.get("capability"), str) and binding["capability"]:
                tools.add(binding["capability"])

    max_conc = _int_or_none(admission.get("effective_max_concurrency")) or _int_or_none(budget.get("max_concurrency"))
    sprint = _active_sprint_balance(run, active_window)

    result: dict[str, Any] = {
        "wall_seconds_total": wall_total,
        "wall_seconds_elapsed": settled_elapsed,
        "external_wait_seconds": round(external_wait, 4),
        "pending_window_seconds": pending_window,
        "active_window_seconds": round(active_window, 4),
        "wall_seconds_effective_elapsed": effective_elapsed,
        "wall_seconds_remaining": wall_remaining,
        "sprint_budget": sprint,
        "rounds_max": rounds_max,
        "rounds_current": rounds_current,
        "rounds_remaining": rounds_remaining,
        "shots_limit": shots_limit,
        "shots_spent": shots_spent,
        "shots_remaining": shots_remaining,
        "allowed_tools": sorted(tools),
        "workspace_authorized": bool(admission.get("workspace_dir")),
        "max_concurrency": max_conc,
    }
    if tool_clock_status is not None:
        result["tool_clock_status"] = tool_clock_status
        result["tool_clock_remaining_seconds"] = tool_clock_remaining
    return result


def _read_snapshot_fence(
    state: State,
    run_id: str,
    *,
    include_ops: bool,
) -> dict[str, Any]:
    """Read fencing_epoch, latest_seq, stop_requested, and unclipped active external_operations in one snapshot."""

    def query(db: sqlite3.Connection) -> dict[str, Any]:
        started_tx = not db.in_transaction
        if started_tx:
            db.execute("BEGIN DEFERRED")
        try:
            run_row = db.execute(
                "SELECT fencing_epoch, status FROM autopilot_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if run_row is None:
                raise AutopilotNotFoundError(f"Unknown Autopilot run: {run_id}")
            seq_row = db.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM autopilot_events WHERE run_id=?",
                (run_id,),
            ).fetchone()
            stop_row = db.execute(
                "SELECT 1 FROM autopilot_events WHERE run_id=? AND event='stop_requested' LIMIT 1",
                (run_id,),
            ).fetchone()
            snapshot: dict[str, Any] = {
                "fencing_epoch": int(run_row[0]),
                "status": str(run_row[1]),
                "latest_seq": int(seq_row[0]) if seq_row is not None and seq_row[0] is not None else 0,
                "stop_requested": stop_row is not None,
            }
            if not include_ops:
                return snapshot

            counts_row = db.execute(
                "SELECT COUNT(*), "
                "COALESCE(SUM(CASE WHEN state IN (?, ?, ?) THEN 1 ELSE 0 END), 0), "
                "COALESCE(SUM(CASE WHEN state = ? THEN 1 ELSE 0 END), 0) "
                "FROM external_operations WHERE run_id=?",
                (*_OPEN_EXTERNAL_STATES, external_ops.UNKNOWN, run_id),
            ).fetchone()
            total_ops = int(counts_row[0]) if counts_row else 0
            active_ops_count = int(counts_row[1]) if counts_row else 0
            unknown_ops_count = int(counts_row[2]) if counts_row else 0

            active_rows = db.execute(
                "SELECT op_id, leaf_path, attempt_id, operation_key, provider, state, external_handle, "
                "result_document, fencing_epoch, updated_at "
                "FROM external_operations WHERE run_id=? AND state IN (?, ?, ?) "
                "ORDER BY CASE state WHEN ? THEN 0 WHEN ? THEN 1 ELSE 2 END, updated_at DESC, op_id "
                "LIMIT ?",
                (
                    run_id,
                    *_OPEN_EXTERNAL_STATES,
                    external_ops.UNKNOWN,
                    external_ops.RUNNING,
                    _ACTIVE_OPS_DISPLAY_LIMIT + 1,
                ),
            ).fetchall()

            active_ops: list[dict[str, Any]] = []
            for op in active_rows[:_ACTIVE_OPS_DISPLAY_LIMIT]:
                record = dict(op)
                if isinstance(record.get("result_document"), str):
                    try:
                        record["result_document"] = json.loads(record["result_document"])
                    except ValueError:
                        record["result_document"] = None
                active_ops.append(record)

            resolved_row = db.execute(
                "SELECT op_id, leaf_path, attempt_id, operation_key, provider, state, external_handle, "
                "result_document, fencing_epoch, updated_at "
                "FROM external_operations WHERE run_id=? AND state IN (?, ?, ?) "
                "ORDER BY updated_at DESC, op_id LIMIT 1",
                (run_id, *_POST_RESOLUTION_STATES),
            ).fetchone()
            resolved_event_row = db.execute(
                "SELECT json_extract(document, '$.details.op_id'), json_extract(document, '$.details.action') "
                "FROM autopilot_events WHERE run_id=? AND event='external_operation_resolved' "
                "ORDER BY seq DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        finally:
            if started_tx and db.in_transaction:
                db.execute("ROLLBACK")

        latest_resolved: dict[str, Any] | None = None
        if resolved_row is not None:
            latest_resolved = dict(resolved_row)
            if isinstance(latest_resolved.get("result_document"), str):
                try:
                    latest_resolved["result_document"] = json.loads(latest_resolved["result_document"])
                except ValueError:
                    latest_resolved["result_document"] = None

        snapshot["ops"] = {
            "status": "available",
            "total": total_ops,
            "active_count": active_ops_count,
            "unknown_count": unknown_ops_count,
            "displayed": len(active_ops),
            "truncated": len(active_rows) > _ACTIVE_OPS_DISPLAY_LIMIT,
            "active": active_ops,
            "latest_resolved": latest_resolved,
            "latest_resolution_event": (
                {"op_id": resolved_event_row[0], "action": resolved_event_row[1]}
                if resolved_event_row is not None and resolved_event_row[0]
                else None
            ),
        }
        return snapshot

    return state.read_query(query)


def _select_original_external_op(
    run: dict[str, Any],
    active_ops: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Match active external operations to the run's original pending measurement, in-flight attempt, or unknown op."""
    if not active_ops:
        return None

    pending_meas = _as_dict(run.get("pending_measurement"))
    if pending_meas.get("op_id"):
        for op in active_ops:
            if op.get("op_id") == pending_meas["op_id"]:
                return op

    in_flight = _store.active_in_flight_list(run)
    in_flight_keys = {
        (str(entry.get("node") or ""), str(entry.get("agent_run_id") or ""))
        for entry in in_flight
        if entry.get("node") and entry.get("agent_run_id")
    }
    if in_flight_keys:
        matched = [
            op
            for op in active_ops
            if (str(op.get("leaf_path") or ""), str(op.get("attempt_id") or "")) in in_flight_keys
        ]
        if matched:
            unknown_match = next((op for op in matched if op.get("state") == external_ops.UNKNOWN), None)
            return unknown_match or matched[0]

    unknown_op = next((op for op in active_ops if op.get("state") == external_ops.UNKNOWN), None)
    if unknown_op is not None:
        return unknown_op

    nodes = _as_dict(run.get("node_states"))
    current_attempts = {
        (str(path), str(node.get("last_run_id") or ""))
        for path, node in nodes.items()
        if isinstance(node, dict) and node.get("last_run_id")
    }
    for op in active_ops:
        if (str(op.get("leaf_path") or ""), str(op.get("attempt_id") or "")) in current_attempts:
            return op
    return active_ops[0]


def _structured_gate_description(gate: dict[str, Any]) -> str:
    """Build a strictly non-secret gate description from structured metadata only."""
    kind = str(gate.get("kind") or "node_checkpoint")
    node = str(gate.get("short_node") or gate.get("node") or "gate")
    phase = str(gate.get("phase") or "before")
    rnd = gate.get("round")
    card_kind = gate.get("decision_card_kind")
    parts = [f"{kind} on {node} ({phase}, round {rnd})"]
    if card_kind:
        parts.append(f"card={card_kind}")
    if gate.get("overdue"):
        parts.append("expired/overdue")
    return " · ".join(parts)


def _project_pending_gate(run: dict[str, Any]) -> dict[str, Any] | None:
    status = str(run.get("status") or "")
    pending = run.get("pending_decision")
    if status not in {"awaiting_decision", "awaiting_acceptance"} or not isinstance(pending, dict):
        return None
    card = pending.get("decision_card") if isinstance(pending.get("decision_card"), dict) else None
    options = [str(opt) for opt in _as_list(pending.get("options")) if isinstance(opt, str)]
    gate: dict[str, Any] = {
        "decision_id": pending.get("decision_id"),
        "kind": pending.get("kind") or ("final_acceptance" if status == "awaiting_acceptance" else "node_checkpoint"),
        "node": pending.get("node"),
        "short_node": pending.get("short_node") or pending.get("node"),
        "phase": pending.get("phase") or ("after" if status == "awaiting_acceptance" else "before"),
        "round": _int_or_none(pending.get("round")) or _int_or_none(run.get("round")),
        "role": pending.get("role") or "operator",
        "options": options,
        "expires_at": pending.get("expires_at"),
        "overdue": bool(run.get("checkpoint_overdue")),
    }
    if card is not None and isinstance(card.get("kind"), str):
        gate["decision_card_kind"] = card["kind"]
    if isinstance(pending.get("action_sha256"), str):
        gate["action_sha256"] = pending["action_sha256"]
    if status == "awaiting_acceptance" or run.get("acceptance_report"):
        review_summary = _acceptance.summarize_review_outcome(run)
        warnings: list[str] = []
        if review_summary.get("contract_gap"):
            warnings.append(f"review contract gap ({review_summary['contract_gap']})")
        if review_summary.get("required_request_changes"):
            warnings.append(f"required reviewer requested changes ({review_summary['required_request_changes']})")
        if review_summary.get("advisory_request_changes"):
            warnings.append(f"advisory reviewer requested changes ({review_summary['advisory_request_changes']})")
        if _int_or_none(review_summary.get("unresolved_blockers")):
            warnings.append(
                f"{review_summary['unresolved_blockers']} unresolved blocking finding(s) "
                "(optional --adjudicate available)"
            )
        if review_summary.get("review_outcome") is not None:
            gate["review_outcome"] = review_summary["review_outcome"]
        if warnings:
            gate["review_warnings"] = warnings
    # Never copy raw `pending["summary"]` (may include quota excerpts or response text).
    gate["summary"] = _structured_gate_description(gate)
    return gate


def _active_remote_measurement_provider(
    run: dict[str, Any],
    active_op: dict[str, Any] | None,
    active_ops: list[dict[str, Any]] | None = None,
) -> str | None:
    """Return remote provider name when any remote measurement is currently pending or active."""
    pending_meas = _as_dict(run.get("pending_measurement"))
    provider = pending_meas.get("provider")
    if isinstance(provider, str) and provider and provider != "pinned_local_verifier":
        return provider
    candidates: list[dict[str, Any]] = []
    if active_op is not None:
        candidates.append(active_op)
    if active_ops:
        candidates.extend(op for op in active_ops if isinstance(op, dict))
    for op in candidates:
        if (
            op.get("op_id") == op.get("operation_key")
            and isinstance(op.get("provider"), str)
            and op["provider"] != "pinned_local_verifier"
        ):
            return str(op["provider"])
    return None


def _requires_remote_measurement_provider(
    run: dict[str, Any],
    active_op: dict[str, Any] | None,
    active_ops: list[dict[str, Any]] | None = None,
) -> str | None:
    """Return remote provider name if either a pending/active measurement OR the admitted active contract requires one."""
    active_remote = _active_remote_measurement_provider(run, active_op, active_ops)
    if active_remote is not None:
        return active_remote
    contract = _safe_active_contract(run)
    c_provider = contract.get("provider")
    if isinstance(c_provider, str) and c_provider and c_provider != "pinned_local_verifier":
        return c_provider
    return None


def _project_original_operation(
    run: dict[str, Any],
    selected_op: dict[str, Any] | None,
    pending_gate: dict[str, Any] | None,
) -> dict[str, Any] | None:
    pending_measurement = run.get("pending_measurement")
    if isinstance(pending_measurement, dict) and (
        selected_op is None or str(selected_op.get("op_id") or "") == str(pending_measurement.get("op_id") or "")
    ):
        provider = str(
            pending_measurement.get("provider")
            or (selected_op.get("provider") if selected_op is not None else "")
            or ""
        )
        result: dict[str, Any] = {
            "kind": "pending_measurement",
            "op_id": pending_measurement.get("op_id"),
            "leaf_path": pending_measurement.get("leaf_path"),
            "attempt_id": pending_measurement.get("attempt_id"),
            "provider": provider or None,
            "configuration_ref": pending_measurement.get("configuration_ref"),
            "requires_measurement_provider": bool(provider and provider != "pinned_local_verifier"),
        }
        if selected_op is not None:
            result["state"] = str(selected_op["state"])
            result["fencing_epoch"] = _int_or_none(selected_op.get("fencing_epoch"))
            result["updated_at"] = selected_op.get("updated_at")
            if selected_op.get("external_handle"):
                result["has_external_handle"] = True
        return result

    if selected_op is not None:
        agent_wait = external_ops.is_agent_external_wait(selected_op)
        is_measurement = selected_op.get("op_id") == selected_op.get("operation_key")
        provider = str(selected_op["provider"])
        kind = (
            "agent_external_wait" if agent_wait else ("pending_measurement" if is_measurement else "external_operation")
        )
        result = {
            "kind": kind,
            "op_id": str(selected_op["op_id"]),
            "leaf_path": str(selected_op["leaf_path"]),
            "attempt_id": str(selected_op["attempt_id"]),
            "provider": provider,
            "state": str(selected_op["state"]),
            "fencing_epoch": _int_or_none(selected_op.get("fencing_epoch")),
            "updated_at": selected_op.get("updated_at"),
        }
        if is_measurement:
            result["requires_measurement_provider"] = bool(provider and provider != "pinned_local_verifier")
        if selected_op.get("external_handle"):
            result["has_external_handle"] = True
        return result

    in_flight = _store.active_in_flight_list(run)
    if in_flight:
        first = in_flight[0]
        return {
            "kind": "in_flight_leaf",
            "node": first.get("node"),
            "agent_run_id": first.get("agent_run_id"),
            "round": _int_or_none(first.get("round")) or _int_or_none(run.get("round")),
            "in_flight_count": len(in_flight),
        }

    if pending_gate is not None:
        return {
            "kind": "checkpoint_gate",
            "node": pending_gate["node"],
            "short_node": pending_gate["short_node"],
            "phase": pending_gate["phase"],
            "decision_id": pending_gate["decision_id"],
        }

    if str(run.get("status") or "") not in TERMINAL_STATUSES:
        nodes = _as_dict(run.get("node_states"))
        for leaf in _as_list(run.get("leaves")):
            if not isinstance(leaf, dict):
                continue
            path = leaf.get("path")
            nstate = nodes.get(path) if isinstance(path, str) else None
            if isinstance(nstate, dict) and nstate.get("status") != "completed":
                return {
                    "kind": "next_leaf",
                    "node": path,
                    "short_node": leaf.get("short_path") or path,
                    "role": leaf.get("role"),
                    "leaf_status": nstate.get("status"),
                }
    return None


def _is_distill_eligible(state: State, run: dict[str, Any], *, stop_requested: bool) -> bool:
    """Match observer_input.lesson_evidence settled-run eligibility strictly (failure reason alone is NOT a STOP)."""
    status = str(run.get("status") or "")
    if (
        status not in {"completed", "failed"}
        or not run.get("finished_at")
        or run.get("pending_decision")
        or run.get("reconciliation")
        or _store.active_in_flight_list(run)
        or stop_requested
    ):
        return False
    run_id = str(run.get("run_id") or "")
    if run_id:
        try:
            directory = _store.run_dir(state, run_id)
            if _store.read_stop_reason(directory, run) is not None:
                return False
        except (OSError, ValueError):
            if run.get("stop_request"):
                return False
    elif run.get("stop_request"):
        return False
    return True


def _approval_extra_input_requirements(run: dict[str, Any], _pending_gate: dict[str, Any]) -> list[str]:
    """Identify binding extra flags required before final approval can succeed."""
    if str(run.get("status") or "") != "awaiting_acceptance":
        return []
    required: list[str] = []
    if slice_metrics.budget_exceeded(run):
        required.append("--waive-slice-budget")
    return required


def _plan_actions(
    state: State,
    run: dict[str, Any],
    *,
    prefix: list[str],
    pending_gate: dict[str, Any] | None,
    ops_info: dict[str, Any],
    selected_op: dict[str, Any] | None,
    stop_requested: bool,
    retry_eligible_fn: Callable[[State, dict[str, Any]], bool],
) -> tuple[str, list[str], str, str, dict[str, str], dict[str, dict[str, Any]]]:
    run_id = str(run["run_id"])
    status = str(run.get("status") or "unknown")
    in_flight = _store.active_in_flight_list(run)
    active_ops = [op for op in _as_list(ops_info.get("active")) if isinstance(op, dict)]
    active_remote_provider = _active_remote_measurement_provider(run, selected_op, active_ops)
    remote_provider = _requires_remote_measurement_provider(run, selected_op, active_ops)

    status_human = shlex.join([*prefix, "run", "status", run_id, "--format", "human"])
    status_events = shlex.join([*prefix, "run", "status", run_id, "--events"])
    action_commands: dict[str, str] = {"inspect": status_human}
    input_required: dict[str, dict[str, Any]] = {}

    if remote_provider is not None and status not in TERMINAL_STATUSES:
        input_required["advance_with_provider"] = {
            "command_template": shlex.join(
                [*prefix, "run", "advance", run_id, "--measurement-provider", "<PATH:SYMBOL>"]
            ),
            "required_flags": ["--measurement-provider"],
            "reason": f"Remote measurement contract requires host collector for provider '{remote_provider}'",
        }
        if active_remote_provider is not None:
            input_required["stop_with_provider"] = {
                "command_template": shlex.join(
                    [*prefix, "run", "stop", run_id, "--measurement-provider", "<PATH:SYMBOL>"]
                ),
                "required_flags": ["--measurement-provider"],
                "reason": f"Cancelling remote measurement requires host collector for provider '{active_remote_provider}'",
            }

    # 1. STOP precedence: blocks all pending decisions, wait completion, and normal advance.
    if stop_requested and status not in TERMINAL_STATUSES:
        action_commands["events"] = shlex.join([*prefix, "run", "events", run_id, "--after", "0"])
        if status == "needs_reconciliation":
            return (
                "reconciliation_required",
                ["inspect", "events"],
                "inspect",
                status_events,
                action_commands,
                input_required,
            )
        return "stopping", ["inspect", "events"], "wait_stop", status_events, action_commands, input_required

    # 2. Overdue checkpoint precedence: engine rejects all decide calls; advance settles expiry.
    if (
        status in {"awaiting_decision", "awaiting_acceptance"}
        and pending_gate is not None
        and pending_gate.get("overdue")
    ):
        if remote_provider is None:
            adv_cmd = shlex.join([*prefix, "run", "advance", run_id])
            action_commands["advance"] = adv_cmd
            return (
                "checkpoint_expired",
                ["advance", "inspect"],
                "settle_expiry",
                adv_cmd,
                action_commands,
                input_required,
            )
        return "checkpoint_expired", ["inspect"], "inspect", status_events, action_commands, input_required

    # 3. Live pending human checkpoint / acceptance gate.
    if status in {"awaiting_decision", "awaiting_acceptance"} and pending_gate is not None:
        phase = (
            "awaiting_final_acceptance"
            if status == "awaiting_acceptance"
            else f"awaiting_checkpoint_{pending_gate['phase']}"
        )
        options = list(pending_gate.get("options") or ())
        decision_id = pending_gate.get("decision_id")
        id_args = ["--decision-id", decision_id] if isinstance(decision_id, str) and decision_id else []
        kind = str(pending_gate.get("kind") or "")

        for opt in options:
            base = [*prefix, "run", "decide", run_id, opt, *id_args]
            if opt == "revise":
                input_required["revise"] = {
                    "command_template": shlex.join([*base, "--note", "<FEEDBACK>"]),
                    "required_flags": ["--note"],
                    "reason": "Action 'revise' requires a non-empty --note describing what to adjust",
                }
            elif opt == "extend":
                if kind == "budget_exhausted":
                    req_flags = ["--wall-seconds"]
                    tpl = shlex.join([*base, "--wall-seconds", "<SECONDS>"])
                    reason = "Extending a budget_exhausted checkpoint requires --wall-seconds"
                elif kind == "final_acceptance":
                    req_flags = ["--max-rounds"]
                    tpl = shlex.join([*base, "--max-rounds", "<ROUNDS>"])
                    reason = "Extending a final_acceptance checkpoint requires --max-rounds"
                else:
                    req_flags = ["--wall-seconds", "--max-rounds"]
                    tpl = shlex.join([*base, "--wall-seconds", "<SECONDS>"])
                    reason = "Action 'extend' requires a new ceiling (--wall-seconds and/or --max-rounds)"
                input_required["extend"] = {
                    "command_template": tpl,
                    "required_flags": req_flags,
                    "reason": reason,
                }
            elif opt == "rollback":
                input_required["rollback"] = {
                    "command_template": shlex.join([*base, "--to-round", "<ROUND>"]),
                    "required_flags": ["--to-round"],
                    "reason": "Action 'rollback' requires --to-round selecting a historical round",
                }
            elif opt == "approve":
                extra_req = _approval_extra_input_requirements(run, pending_gate)
                if status != "awaiting_acceptance" and remote_provider is not None:
                    extra_req = _dedupe([*extra_req, "--measurement-provider"])
                if extra_req:
                    input_required["approve"] = {
                        "command_template": shlex.join([*base, *[f"{flag}=<VALUE>" for flag in extra_req]]),
                        "required_flags": extra_req,
                        "reason": (
                            f"Advancing past checkpoint requires host collector for provider '{remote_provider}'"
                            if status != "awaiting_acceptance" and remote_provider is not None
                            else "Final approval requires --waive-slice-budget for an exceeded binding slice budget"
                        ),
                    }
                else:
                    action_commands["approve"] = shlex.join(base)
            elif opt == "retry" and remote_provider is not None:
                input_required["retry"] = {
                    "command_template": shlex.join([*base, "--measurement-provider", "<PATH:SYMBOL>"]),
                    "required_flags": ["--measurement-provider"],
                    "reason": f"Retrying requires host collector for provider '{remote_provider}'",
                }
            else:
                action_commands[opt] = shlex.join(base)

        if active_remote_provider is None:
            action_commands["stop"] = shlex.join([*prefix, "run", "stop", run_id])
            permitted = _dedupe([*options, "inspect", "stop"])
        else:
            permitted = _dedupe([*options, "inspect"])
        return phase, permitted, "decide", status_human, action_commands, input_required

    # 4. Running state
    if status == "running":
        action_commands["pause"] = shlex.join([*prefix, "run", "pause", run_id])
        if active_remote_provider is None:
            action_commands["stop"] = shlex.join([*prefix, "run", "stop", run_id])
        if remote_provider is not None:
            action_commands["events"] = shlex.join([*prefix, "run", "events", run_id, "--after", "0"])
            phase_name = (
                "pending_remote_measurement"
                if active_remote_provider is not None
                else ("in_flight" if in_flight else "runnable_remote_measurement")
            )
            permitted = ["inspect", "events", "pause"]
            if active_remote_provider is None:
                permitted.append("stop")
            return (
                phase_name,
                permitted,
                "inspect",
                status_events,
                action_commands,
                input_required,
            )
        if isinstance(run.get("pending_measurement"), dict) and not in_flight:
            action_commands["advance"] = shlex.join([*prefix, "run", "advance", run_id])
            return (
                "pending_measurement",
                ["advance", "inspect", "pause", "stop"],
                "advance",
                action_commands["advance"],
                action_commands,
                input_required,
            )
        if in_flight:
            action_commands["events"] = shlex.join([*prefix, "run", "events", run_id, "--after", "0"])
            return (
                "in_flight",
                ["inspect", "events", "pause", "stop"],
                "inspect",
                status_events,
                action_commands,
                input_required,
            )
        action_commands["advance"] = shlex.join([*prefix, "run", "advance", run_id])
        return (
            "runnable",
            ["advance", "inspect", "pause", "stop"],
            "advance",
            action_commands["advance"],
            action_commands,
            input_required,
        )

    # 5. External wait
    if status == "waiting_external":
        if active_remote_provider is None:
            action_commands["stop"] = shlex.join([*prefix, "run", "stop", run_id])
        if selected_op is not None and external_ops.is_agent_external_wait(selected_op):
            op_id = str(selected_op["op_id"])
            op_state = str(selected_op["state"])
            permitted = ["inspect"]
            if op_state == external_ops.RUNNING:
                action_commands["resolve_complete"] = shlex.join([*prefix, "run", "resolve", op_id, "--complete"])
                permitted.append("resolve_complete")
            if op_state in {external_ops.WAITING, external_ops.RUNNING} and selected_op.get("op_id") != selected_op.get(
                "operation_key"
            ):
                action_commands["resolve_abandon"] = shlex.join([*prefix, "run", "resolve", op_id, "--abandon"])
                permitted.append("resolve_abandon")
            if active_remote_provider is None:
                permitted.append("stop")
            return (
                "waiting_external_agent",
                _dedupe(permitted),
                "inspect",
                status_events,
                action_commands,
                input_required,
            )

        if remote_provider is not None:
            permitted = ["inspect", "stop"] if active_remote_provider is None else ["inspect"]
            return (
                "waiting_external_measurement",
                permitted,
                "inspect",
                status_events,
                action_commands,
                input_required,
            )
        action_commands["advance"] = shlex.join([*prefix, "run", "advance", run_id])
        return (
            "waiting_external_job",
            ["advance", "inspect", "stop"],
            "advance",
            action_commands["advance"],
            action_commands,
            input_required,
        )

    # 6. Reconciliation (including post-resolution transition!)
    if status == "needs_reconciliation":
        if active_remote_provider is None:
            action_commands["stop"] = shlex.join([*prefix, "run", "stop", run_id])
        unknown_op = next(
            (
                op
                for op in _as_list(ops_info.get("active"))
                if isinstance(op, dict) and op.get("state") == external_ops.UNKNOWN
            ),
            None,
        )
        if unknown_op is not None:
            op_id = str(unknown_op["op_id"])
            is_measurement = unknown_op.get("op_id") == unknown_op.get("operation_key")
            if not is_measurement:
                input_required["resolve_attach"] = {
                    "command_template": shlex.join([*prefix, "run", "resolve", op_id, "--attach", "<HANDLE>"]),
                    "required_flags": ["--attach"],
                    "reason": "Attaching an uncertain external Job requires its verified original Job handle",
                }
                action_commands["resolve_confirm_absent"] = shlex.join(
                    [*prefix, "run", "resolve", op_id, "--confirm-absent"]
                )
                action_commands["resolve_abandon"] = shlex.join([*prefix, "run", "resolve", op_id, "--abandon"])
                permitted = ["inspect", "resolve_attach", "resolve_confirm_absent", "resolve_abandon"]
                if active_remote_provider is None:
                    permitted.append("stop")
                return (
                    "reconciliation_required",
                    permitted,
                    "resolve_external",
                    status_events,
                    action_commands,
                    input_required,
                )
            permitted = ["inspect", "stop"] if active_remote_provider is None else ["inspect"]
            return "reconciliation_required", permitted, "inspect", status_events, action_commands, input_required

        # Post-resolution transition: external op was resolved (e.g. --attach / --confirm-absent / --abandon)
        # while run still sits in needs_reconciliation -> advance applies the resolved outcome.
        if (
            int(ops_info.get("unknown_count") or 0) == 0
            and (ops_info.get("latest_resolved") is not None or ops_info.get("latest_resolution_event") is not None)
            and remote_provider is None
        ):
            adv_cmd = shlex.join([*prefix, "run", "advance", run_id])
            action_commands["advance"] = adv_cmd
            return (
                "reconciliation_resolved",
                ["advance", "inspect", "stop"],
                "advance",
                adv_cmd,
                action_commands,
                input_required,
            )

        permitted = ["inspect", "stop"] if active_remote_provider is None else ["inspect"]
        return "reconciliation_required", permitted, "inspect", status_events, action_commands, input_required

    # 7. Stopping
    if status == "stopping":
        action_commands["events"] = shlex.join([*prefix, "run", "events", run_id, "--after", "0"])
        return "stopping", ["inspect", "events"], "wait_stop", status_events, action_commands, input_required

    # 8. Terminal states
    exp_show = shlex.join([*prefix, "exp", "show", run_id])
    action_commands["exp_show"] = exp_show
    distill_ok = _is_distill_eligible(state, run, stop_requested=stop_requested)
    if distill_ok:
        action_commands["distill"] = shlex.join([*prefix, "run", "distill", run_id])

    if status == "failed":
        permitted = ["inspect"]
        if distill_ok:
            permitted.append("distill")
        if retry_eligible_fn(state, run):
            if remote_provider is None:
                retry_cmd = shlex.join([*prefix, "run", "advance", run_id, "--retry-failed"])
                action_commands["retry_failed"] = retry_cmd
                return (
                    "terminal_failed",
                    ["retry_failed", *permitted],
                    "retry_failed",
                    retry_cmd,
                    action_commands,
                    input_required,
                )
            input_required["retry_failed"] = {
                "command_template": shlex.join(
                    [*prefix, "run", "advance", run_id, "--retry-failed", "--measurement-provider", "<PATH:SYMBOL>"]
                ),
                "required_flags": ["--measurement-provider"],
                "reason": (
                    f"Retrying a failed remote-measurement run requires host collector for provider '{remote_provider}'"
                ),
            }
            return "terminal_failed", ["retry_failed", *permitted], "inspect", exp_show, action_commands, input_required
        return "terminal_failed", permitted, "inspect", exp_show, action_commands, input_required

    if status == "completed":
        input_required["handoff_export"] = {
            "command_template": shlex.join(
                [*prefix, "run", "handoff", "export", run_id, "--kind", "<training-experiment|development-work>"]
            ),
            "required_flags": ["--kind"],
            "reason": "Exporting an execution handoff requires an explicit --kind",
        }
        permitted = ["inspect", "handoff_export"]
        if distill_ok:
            permitted.append("distill")
        return "terminal_completed", permitted, "inspect", exp_show, action_commands, input_required

    permitted = ["inspect", "distill"] if distill_ok else ["inspect"]
    return f"terminal_{status}", permitted, "inspect", exp_show, action_commands, input_required


def project_session_next(
    state: State,
    run_id: str,
    *,
    home: Path | None = None,
    clock: ClockFn | None = None,
    inspect_fn: Callable[..., dict[str, Any]],
    workflow_label_fn: Callable[[dict[str, Any]], str],
    retry_eligible_fn: Callable[[State, dict[str, Any]], bool],
) -> dict[str, Any]:
    """Build a snapshot-consistent read-only run-bound projection over live Autopilot state."""
    prefix = _cli_prefix(home)
    list_hint = shlex.join([*prefix, "run", "list"])

    snapshot_before: dict[str, Any] | None = None
    run: dict[str, Any] | None = None
    for _ in range(_SNAPSHOT_RETRIES):
        try:
            before = _read_snapshot_fence(state, run_id, include_ops=True)
            inspected = inspect_fn(state, run_id, clock=clock)
            after = _read_snapshot_fence(state, run_id, include_ops=False)
        except AutopilotNotFoundError as error:
            raise ValueError(
                f"Unknown Autopilot run '{run_id}'. Run '{list_hint}' to inspect available runs."
            ) from error
        inspected_epoch = _int_or_none(inspected.get("fencing_epoch"))
        if (
            before["fencing_epoch"] == after["fencing_epoch"]
            and (inspected_epoch is None or inspected_epoch == before["fencing_epoch"])
            and before["latest_seq"] == after["latest_seq"]
            and before["stop_requested"] == after["stop_requested"]
        ):
            snapshot_before = before
            run = inspected
            break
    if snapshot_before is None or run is None:
        raise AutopilotConflictError(
            f"Autopilot run '{run_id}' changed concurrently during inspection; retry the command."
        )

    ops_info = _as_dict(snapshot_before.get("ops"))
    active_ops = [op for op in _as_list(ops_info.get("active")) if isinstance(op, dict)]
    selected_op = _select_original_external_op(run, active_ops)
    stop_requested = bool(snapshot_before["stop_requested"])

    workflow = _as_dict(run.get("workflow"))
    workflow_id = str(workflow.get("id") or "")
    workflow_preset = workflow.get("preset")
    workflow_version = workflow.get("version")
    workflow_label = workflow_label_fn(workflow)

    admission = _as_dict(run.get("admission"))
    config = _as_dict(run.get("config"))
    budget = _as_dict(config.get("budget"))
    effective_mode = str(admission.get("mode") or config.get("mode") or "auto")

    nodes = _as_dict(run.get("node_states"))
    leaves = _as_list(run.get("leaves"))
    completed_leaves = sum(1 for item in nodes.values() if isinstance(item, dict) and item.get("status") == "completed")

    pending_gate = _project_pending_gate(run)
    original_op = _project_original_operation(run, selected_op, pending_gate)
    remaining_grants = remaining_grant_balances(run, clock=clock)

    phase, permitted_actions, next_action, next_command, action_commands, input_required = _plan_actions(
        state,
        run,
        prefix=prefix,
        pending_gate=pending_gate,
        ops_info=ops_info,
        selected_op=selected_op,
        stop_requested=stop_requested,
        retry_eligible_fn=retry_eligible_fn,
    )

    project = str(run.get("project") or "")
    telemetry_cmd = [*prefix, "exp", "telemetry"]
    trajectory_cmd = [*prefix, "exp", "trajectories"]
    if project:
        telemetry_cmd.extend(["--project", project])
        trajectory_cmd.extend(["--project", project])
    if workflow_id:
        telemetry_cmd.extend(["--workflow", workflow_id])
        trajectory_cmd.extend(["--workflow", workflow_id])
    telemetry_cmd.append("--json")
    trajectory_cmd.append("--json")

    return {
        "schema_version": 1,
        "execution_authorized": False,
        "run_id": str(run["run_id"]),
        "project": project,
        "status": str(run.get("status") or "unknown"),
        "mode": effective_mode,
        "workflow": {
            "id": workflow_id,
            "preset": workflow_preset,
            "version": workflow_version,
            "label": workflow_label,
        },
        "fence": {
            "fencing_epoch": int(snapshot_before["fencing_epoch"]),
            "latest_seq": int(snapshot_before["latest_seq"]),
            "manifest_digest": run.get("manifest_digest"),
            "checkpoint_overdue": bool(run.get("checkpoint_overdue")),
            "stop_requested": stop_requested,
        },
        "phase": phase,
        "round": {
            "current": _int_or_none(run.get("round")) or 0,
            "max": _int_or_none(budget.get("max_rounds")),
            "cursor": _int_or_none(run.get("cursor")) or 0,
            "completed_leaves": completed_leaves,
            "total_leaves": len(leaves),
        },
        "permitted_actions": permitted_actions,
        "next_action": next_action,
        "pending_gate": pending_gate,
        "original_operation": original_op,
        "external_operations_summary": {
            "status": str(ops_info.get("status") or "available"),
            "total": int(ops_info.get("total") or 0),
            "active_count": int(ops_info.get("active_count") or 0),
            "unknown_count": int(ops_info.get("unknown_count") or 0),
            "displayed": int(ops_info.get("displayed") or 0),
            "truncated": bool(ops_info.get("truncated")),
        },
        "remaining_grants": remaining_grants,
        "next_command": next_command,
        "action_commands": action_commands,
        "input_required_actions": input_required,
        "telemetry_hint": shlex.join(telemetry_cmd),
        "trajectory_command": shlex.join(trajectory_cmd),
    }
