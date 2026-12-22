"""Authorize dispatch and recover pending reservations before sending work."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import ergora.definitions.workflows as workflow_definitions
import ergora.evidence.agent_sources as agent_sources
from ergora.agents.attempts import run_admission, run_records
from ergora.autopilot.attempts import _agent_receipts, _routing, tool_nodes
from ergora.autopilot.dispatch import _invocation
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import _control_flow, benchmark
from ergora.autopilot.policy._types import DispatchTicket, ExecContext, measure_tick
from ergora.autopilot.prompts import _feedback, _staging, _task_context, _tasks, _tickets, _upstream
from ergora.autopilot.state import _checkpoints, _owner_receipts, _projections, _store
from ergora.evidence import surface_facts
from ergora.storage.state import State


def _require_unsent_attempt(state: State, attempt: dict[str, Any]) -> None:
    ident = attempt.get("agent_run_id")
    if not isinstance(ident, str) or re.fullmatch(r"[a-f0-9]{32}", ident) is None:
        raise ValueError("Uncommitted Autopilot reservation lacks an original Agent ID")
    native_paths = run_records.attempt_artifact_paths(state, ident)
    if agent_sources.run_id_exists(state, ident) or any(os.path.lexists(path) for path in native_paths):
        raise ValueError(f"Uncommitted Autopilot reservation {ident} already has native Agent evidence")


def _pending_ticket(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    attempt: dict[str, Any],
    *,
    opening_run: dict[str, Any] | None = None,
) -> DispatchTicket:
    _require_unsent_attempt(ctx.state, attempt)
    if attempt.get("owner_clock") != run["owner_clock"]:
        raise ValueError("Cannot recover the original Autopilot deadline outside its recorded clock domain")
    return _pending_input_ticket(ctx, run, leaf, attempt, opening_run=opening_run)


def _reconstruct_pending_upstream_lines(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
) -> list[str]:
    dependencies = benchmark.upstream_paths(run, leaf)
    if not dependencies:
        return []
    by_path = {item["path"]: item for item in run["leaves"]}
    projection = _projections.effective_run_projection(run, leaf)
    required_flow_producer = _feedback._check_required_flow_map_producer(run, leaf, by_path)
    rendered = ["", _tasks.UPSTREAM_HEADING]
    for dep in dependencies:
        if dep not in by_path:
            raise ValueError(f"Leaf {leaf['path']} recovered upstream producer {dep} is absent from run leaves")
        entry, _ = _upstream._collect_direct_upstream_entry(
            ctx, run, leaf, by_path[dep], (projection, required_flow_producer),
        )
        rendered.extend(entry.inline_lines)
    return rendered


def _pending_input_ticket(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    attempt: dict[str, Any],
    *,
    opening_run: dict[str, Any] | None = None,
) -> DispatchTicket:
    path = Path(attempt["input_dir"])
    if path.parent != ctx.run_dir / "inputs" or attempt["role"] != leaf["role"] or attempt["round"] != run["round"]:
        raise ValueError("Uncommitted Autopilot reservation differs from its original leaf or input location")
    if "capability" in leaf:
        record = tool_nodes.original(path, attempt["input_digest"])
        if record != tool_nodes.request(ctx.state, run, leaf, attempt["agent_run_id"]) or (path / "dispatch.json").exists():
            raise ValueError("Uncommitted tool reservation differs from its original pending attempt")
        return _pending_budget_ticket(run, leaf, attempt, (b"", None, None))
    prepared = workflow_definitions.inspect_input(
        path, material=True, expected_digest=attempt["input_digest"], expected_owner=str(ctx.run_dir),
    )
    request = prepared["request"]
    if (
        request["preview_sha256"] != run["preview_sha256"]
        or request["instance"] != leaf["path"] or prepared.get("leaf_envelope") is None
        or request["task_sha256"] != attempt.get("task_sha256")
    ):
        raise ValueError("Uncommitted Autopilot reservation differs from its original prepared input")
    _, task = _agent_receipts.read_bound_leaf_task(prepared, run, leaf, run["round"], ctx.run_dir)
    effective_opening_run = run if opening_run is None else opening_run
    opening_attempt = _tasks.OpeningAttempt(run["round"], attempt["agent_run_id"], request["shared_task_bytes"])
    envelope = prepared.get("leaf_envelope") or {}
    if (
        _projections.effective_run_projection(effective_opening_run, leaf).mode
        == _projections.PROJECTION_REVIEWER_FACTUAL
    ):
        if envelope.get("spilled_upstream"):
            raise ValueError(f"Leaf {leaf['path']} recovered factual task cannot carry spilled upstream narrative")
        _task_context.verify_settled_workspace_captures_for_leaf(
            ctx.run_dir, effective_opening_run, leaf, dispatch_round=run["round"],
        )
        upstream_lines = _reconstruct_pending_upstream_lines(ctx, run, leaf)
        _tasks.verify_leaf_task_prefix(task, effective_opening_run, leaf, opening_attempt, upstream_lines)
    else:
        _tasks.verify_opening_rendering(task, effective_opening_run, leaf, opening_attempt, request)
    spilled = envelope.get("spilled_upstream")
    ws_artifacts = envelope.get("workspace_artifacts")
    return _pending_budget_ticket(run, leaf, attempt, (task, spilled, ws_artifacts))


def _pending_budget_ticket(
    run: dict[str, Any],
    leaf: dict[str, Any],
    attempt: dict[str, Any],
    payload: bytes | tuple[bytes, list[dict[str, Any]] | None, list[dict[str, Any]] | None],
) -> DispatchTicket:
    remaining = attempt.get("remaining_seconds")
    deadline = attempt.get("window_deadline")
    booked = attempt.get("booked_monotonic")
    charged = attempt.get("charged_seconds")
    if (
        not isinstance(remaining, int | float) or not isinstance(deadline, int | float)
        or not isinstance(booked, int | float) or any(type(item) is bool for item in (remaining, deadline, booked))
        or remaining <= 0 or deadline <= booked
        or not isinstance(charged, int | float) or isinstance(charged, bool) or not 0 <= charged <= run["execution_elapsed_seconds"]
        or remaining > float(run["config"]["budget"]["wall_seconds"]) - charged
    ):
        raise ValueError("Uncommitted Autopilot reservation lacks its original bounded deadline")
    run_dir = Path(attempt["input_dir"]).parent.parent
    pins = _tickets.dispatch_pins(run_dir, run, [leaf])
    normalized = (payload, None, None) if isinstance(payload, bytes) else payload
    binding = _tickets.TicketBinding(
        _tickets._ticket_routing(run, leaf, pins, run_dir=run_dir),
        _tickets._frozen_timeout_policy(
            run, leaf["path"], run_dir=run_dir, manifest=_tickets._manifest_if_needed(run, leaf["path"], run_dir),
        ),
    )
    ticket = _tickets._dispatch_ticket(run, leaf, attempt, normalized, binding)
    if (
        ticket.grant_sha256 != attempt.get("grant_sha256")
        or deadline > booked + ticket.hard_timeout_seconds or ticket.hard_timeout_seconds != attempt["hard_timeout_seconds"]
        or ticket.leaf_cap_enforced is not attempt["has_leaf_timeout_cap"]
        or attempt.get("timeout_sources") != ticket.timeout_sources
    ):
        raise ValueError("Uncommitted Autopilot reservation differs from its original budget policy")
    return ticket


def _recover_reservation_locked(ctx: ExecContext, run: dict, leaves: list[dict]) -> list[DispatchTicket]:
    """Rebuild only a prepared, never-authorized send, keeping its exact input and original deadline."""
    prepared = run["prepared_reservation"]
    attempts = prepared["attempts"]
    # Reconciliation can free additional slots. Only authorize the originally prepared subset.
    prepared_paths = [item["node"] for item in attempts]
    leaves = [leaf for leaf in leaves if leaf["path"] in prepared_paths]
    if not attempts or prepared_paths != [leaf["path"] for leaf in leaves]:
        raise ValueError("Autopilot reservations differ from the original ready leaves")
    _checkpoints.sync_cursor(run)
    for leaf, attempt in zip(leaves, attempts, strict=True):
        sequence = re.match(r"s([0-9]+)-r", Path(attempt["input_dir"]).name)
        if (run["node_states"][leaf["path"]]["status"] != "pending" or sequence is None
                or int(sequence[1]) <= run["input_seq"] or attempt.get("used_custom_runner") is not False):
            raise ValueError("Invalid original Autopilot reservation")
        run["input_seq"] = int(sequence[1])
        tail = prepared["tails"].get(attempt["agent_run_id"])
        if tail is not None and tail not in _projections.allowed_factual_tail_digests(run, leaf):
            raise ValueError("Prepared factual tail differs from host state")
        _tickets._mark_reserved_leaf(run, leaf, attempt, attempt["task_sha256"], factual_tail_sha=tail)
    _store.set_in_flight_leaves(run, _tickets._merge_in_flight_entries(run, attempts))
    tickets = [_pending_ticket(ctx, run, leaf, item) for leaf, item in zip(leaves, attempts, strict=True)]
    _routing.verify_run_binding(ctx.state, run)
    _owner_receipts.require_clock(run.get("owner_clock"))
    if _store.read_stop_reason(ctx.run_dir, run) is not None:
        raise ValueError("Cannot recover a stopped original Autopilot reservation")
    started = measure_tick(ctx.clock)
    # Settling a sibling since booking can reduce the shared wall budget.
    available = run["config"]["budget"]["wall_seconds"] - run["execution_elapsed_seconds"]
    if any(started < item["booked_monotonic"] or item["window_deadline"] > started + available for item in attempts) or all(
        _invocation._ticket_at_launch(ticket, started) is None for ticket in tickets
    ):
        raise ValueError("The original Autopilot reservation deadline expired or its clock changed")
    _tickets._authorize_dispatch(ctx, run, tickets)
    return tickets


def _emit_surface_observations(
    ctx: ExecContext,
    run: dict[str, Any],
    composition: dict[str, Any],
    prepared_items: list,
    staged_evidence: dict[str, tuple[Any, ...]],
) -> None:
    """Hand off optional surface observations non-blockingly off the timed dispatch path."""
    if not surface_facts.has_queue_capacity():
        return
    workflow = run.get("workflow") or {}
    wf_id = workflow.get("id")
    wf_ver = workflow.get("version")
    project = run.get("project")
    run_id = run.get("run_id")
    round_num = run.get("round")
    manifest_digest = run.get("manifest_digest")
    state_root = ctx.state.root
    if not isinstance(project, str) or not isinstance(run_id, str):
        return
    snapshots: list[tuple[dict[str, Any], _routing.LeafTask, dict[str, Any], str, tuple[Any, ...]]] = []
    for leaf, _input_dir, task_obj, prepared, attempt_id, _spilled, _ws, _drop in prepared_items:
        if "capability" in leaf:
            continue
        snapshots.append((
            leaf,
            task_obj,
            {"digest": str(prepared["digest"]), "request": dict(prepared["request"])},
            attempt_id,
            staged_evidence.get(attempt_id, ()),
        ))
    if not snapshots:
        return

    def _publish() -> None:
        for leaf, task_obj, prep_snap, attempt_id, scoped_ev in snapshots:
            try:
                req = prep_snap["request"]
                prompt_sections, skills = workflow_definitions.measure_prompt_sections(
                    composition,
                    leaf["path"],
                    task_obj.content,
                    shared_task_bytes=req.get("shared_task_bytes"),
                    compact_sources=bool(req.get("compact_sources")),
                    input_origin=req.get("input_origin", "operator-supplied"),
                    operator_evidence=scoped_ev,
                    task_spans=task_obj.section_spans,
                    spilled_bytes=task_obj.spilled_bytes,
                )
                payload: dict[str, Any] = {
                    "origin": "autopilot",
                    "node": leaf["path"],
                    "round": round_num,
                    "workflow_id": wf_id,
                    "workflow_version": wf_ver,
                    "manifest_digest": manifest_digest,
                    "input_digest": prep_snap["digest"],
                    "prompt_sha256": req.get("prompt_sha256"),
                    "prompt_bytes": req.get("prompt_bytes"),
                    "prompt_sections": prompt_sections,
                    "skills": skills,
                }
                knowledge_obs = dict(task_obj.knowledge_observation) if task_obj.knowledge_observation is not None else {}
                delivered_lessons = [dict(item) for item in task_obj.delivered_lessons]
                knowledge_obs["delivered_lessons"] = delivered_lessons
                knowledge_obs.setdefault("lessons_offered", len(delivered_lessons))
                knowledge_obs.setdefault("lessons_delivered_bytes", sum(int(item.get("bytes") or 0) for item in delivered_lessons))
                payload["knowledge"] = knowledge_obs
                surface_facts.write_attempt_fact(
                    state_root, project=project, run_id=run_id, attempt_id=attempt_id, payload=payload,
                )
            except Exception:
                continue

    surface_facts.enqueue_best_effort(_publish)


def prepare_tickets_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: list[dict[str, Any]],
    *,
    verify_leaves: Callable[[dict[str, Any], dict[str, Any], list[dict[str, Any]]], list[dict[str, Any]]],
    window_started: float | None = None,
) -> list[DispatchTicket] | None:
    """Persist durable pre-dispatch identity under the coordinator lock for one or more independent leaves."""
    tool_nodes.verify_open_round(ctx.run_dir, run)
    remaining = _tickets.remaining_wall_seconds(run, ctx, window_started)
    if not run.get("prepared_reservation"):
        _control_flow.check_headroom(run, leaves, remaining)
    if remaining < 1.0:
        raise _control_flow.WallBudgetExhausted(remaining, leaf=leaves[0] if len(leaves) == 1 else None)
    owner_recorded = "owner_clock" in run
    if owner_recorded:
        _invocation._require_owner_dispatch(ctx, run)
    _routing.verify_run_binding(ctx.state, run)
    manifest_dir = ctx.run_dir / "manifest"
    manifest = workflow_definitions.inspect_manifest(manifest_dir, material=True, include_inventory=True)
    if manifest["digest"] != run["manifest_digest"] or manifest.get("owner_run_id") != (
        run["run_id"] if owner_recorded else None
    ):
        raise ValueError("Frozen Autopilot manifest differs from the original admission")
    _admission.verify_leaf_skill_bindings(manifest, run)
    verified_leaves = verify_leaves(manifest, run, leaves)
    composition = manifest["composition"]
    _feedback._verify_frozen_flow_map_bindings(composition, leaves)
    _projections.validate_manifest_projections(run, composition, manifest["manifest"]["root"])
    leaves = verified_leaves
    _tickets.verify_auditor_checks(ctx.run_dir, run, leaves)
    for leaf in leaves:
        if ctx.leaf_runner is not None and _agent_receipts.requires_mcp_receipt(run, leaf, native=False):
            raise ValueError(f"{leaf['path']}: frozen Task MCP resources require the native runner")
        if "capability" not in leaf:
            mode = _agent_receipts.effective_leaf_mode(run["config"], leaf["path"], run=run)
            run_admission.check_restricted_permissions(leaf["permissions"], mode, leaf=leaf)
    if owner_recorded and run.get("prepared_reservation"):
        return _recover_reservation_locked(ctx, run, leaves)
    initial_input_seq = int(run.get("input_seq", 0))
    bindings = _tickets.bind_tickets(run, ctx.run_dir, leaves, manifest)
    _control_flow.check_headroom(run, leaves, _tickets.remaining_wall_seconds(run, ctx, window_started))
    tasks = _staging._compile_leaf_tasks(ctx, run, leaves, (composition, bindings), window_started)
    staged = _staging._stage_prepared_inputs(ctx, run, tasks, manifest, window_started)
    if staged is None:
        return None
    prepared_items, wall_deadline, staged_evidence, staged_input_bindings = staged
    try:
        tickets = _tickets._book_prepared_tickets(ctx, run, prepared_items, wall_deadline, bindings)
    except BaseException:
        try:
            _, persisted = _store.load_run_projection(ctx.state, run["run_id"])
        except Exception:
            persisted = None
        if isinstance(persisted, dict):
            preserved = {
                str(item.get("agent_run_id"))
                for item in (
                    *((persisted.get("prepared_reservation") or {}).get("attempts") or ()),
                    *_store.active_in_flight_list(persisted),
                )
                if isinstance(item, dict) and item.get("agent_run_id")
            }
            _staging._cleanup_unbooked_resources(
                ctx.run_dir,
                prepared_items,
                run,
                initial_input_seq,
                staged_input_bindings=staged_input_bindings,
                preserve_attempts=preserved,
            )
        raise
    _emit_surface_observations(ctx, run, composition, prepared_items, staged_evidence)
    return tickets
