"""Compile and stage complete input sets within the remaining wall budget."""

from __future__ import annotations

import shutil
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import ergora.definitions.workflows as workflow_definitions
from ergora.autopilot.attempts import _agent_receipts, _receipts, _routing, tool_nodes
from ergora.autopilot.inputs import _continuations, _receipt_inputs, _views
from ergora.autopilot.policy import _control_flow, benchmark, profiles
from ergora.autopilot.policy._types import ExecContext, current_epoch, measure_tick
from ergora.autopilot.prompts import _premise, _task_context, _tasks, _tickets, _upstream
from ergora.autopilot.state import _checkpoints, _projections, _store
from ergora.autopilot.state._rounds import trial_slots
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.definitions import graph_contracts


def _sample_campaign_time(run: dict, ctx: ExecContext, leaf: dict, policy: dict, window_started: float | None) -> None:
    slots = trial_slots(run)
    trial_writer = slots is not None and leaf["path"] == slots.writer
    if not trial_writer and not ws_identity.workspace_authorized(run["config"], leaf):
        return
    remaining = _tickets.remaining_wall_seconds(run, ctx, window_started)
    _, hard, _ = _tickets.compute_leaf_timeouts({k: v["value"] for k, v in policy.items()}, remaining)
    node = run["node_states"][leaf["path"]]
    if (grant := node.get("timeout_grant")) and grant["round"] == run["round"]:
        hard = max(0.0, min(hard, grant["deadline"] - measure_tick(ctx.clock), grant["deadline_epoch"] - current_epoch(ctx.clock)))
    owner = profiles.writer_budget_owner(run, leaf["path"])
    if "sprint_budget" in owner:
        active = max(0.0, measure_tick(ctx.clock) - window_started) if window_started is not None else 0.0
        hard = min(hard, max(0.0, profiles.remaining_sprint_seconds(owner["sprint_budget"]) - active))
    downstream = None
    review_cap = None
    ancestors = graph_contracts.ancestors_map(run["leaves"])
    for successor in run["leaves"]:
        path = successor["path"]
        state = run["node_states"].get(path) or {}
        if (leaf["path"] not in ancestors[path] or
                (state.get("status") == "completed" and state.get("completed_round") == run["round"])):
            continue
        if successor.get("required_host_check"):
            downstream = "host_check"
            break
        if successor.get("review_requirement") == "required":
            downstream = "review"
    if slots and trial_writer:
        state = run["node_states"][slots.reviewer]
        if state.get("status") != "completed" or state.get("completed_round") != run["round"]:
            downstream = "trial"
            review_cap = run["admission"]["resolved_timeouts"][slots.reviewer]["leaf_timeout_seconds"]["value"]
    acceptance = run["config"].get("acceptance_command") or {}
    node["campaign_time"] = profiles.writer_reservation(
        remaining, hard, downstream=downstream, trial_review_cap=review_cap, acceptance_seconds=acceptance.get("timeout_seconds", 0),
    )
    if "sprint_budget" not in owner:
        reserved = node["campaign_time"]["downstream_verification_reserve_seconds"]
        owner["sprint_budget"] = profiles.sprint_budget(max(0.0, min(hard, remaining - reserved)))


def _cleanup_staged_input_dirs(staged_dirs: list[Path], run: dict[str, Any], initial_input_seq: int) -> None:
    for directory in staged_dirs:
        shutil.rmtree(directory, ignore_errors=True)
    run["input_seq"] = initial_input_seq


def _refresh_workspace_retry_context(
    run: dict[str, Any],
    leaf: dict[str, Any],
    workspace_snapshot: tuple[dict[str, Any], str | None] | None,
) -> None:
    retry_ctx = run["node_states"][leaf["path"]].get("retry_context")
    if not isinstance(retry_ctx, dict) or retry_ctx.get("round") != run["round"]:
        return
    ws_dir = Path(run["config"]["workspace_dir"])
    expected_ident = (run.get("initial_context") or {}).get("workspace_identity")
    if workspace_snapshot is not None:
        ws_ident, curr_head = workspace_snapshot
        ws_identity.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
        ws_identity.verify_workspace_identity(ws_dir, ws_ident, check_git_root=False)
    elif ws_sandbox.should_skip_candidate_git_for_admission(ws_dir, run["admission"]):
        ws_identity.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
        curr_head = None
    else:
        ws_identity.verify_workspace_identity(ws_dir, expected_ident, check_git_root=True)
        curr_head = ws_identity.git_head(ws_dir)
    retry_ctx["current_head"] = curr_head
    retry_ctx["head_changed"] = curr_head != retry_ctx.get("previous_start_head")


def _compile_leaf_tasks(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: list[dict[str, Any]],
    plan: tuple[dict, dict[str, _tickets.TicketBinding]],
    window_started: float | None = None,
) -> list[tuple[dict[str, Any], _routing.LeafTask, dict[str, Any] | None, str, tuple[Path, dict[str, Any]] | None]]:
    tasks: list[tuple[dict[str, Any], _routing.LeafTask, dict[str, Any] | None, str, tuple[Path, dict[str, Any]] | None]] = []
    composition, bindings = plan
    rule = run["config"].get("loop", {})
    if "benchmark" in rule and run["round"] > 1:
        seed = benchmark.read_round(ctx.run_dir, run, 1)
        run["loop_feedback"].update(benchmark.seed_reference(rule, seed))
    for leaf in leaves:
        handoff = run["admission"].get("writer_handoff")
        if handoff and handoff["writer"] == leaf["path"] and handoff["native"] != (ctx.leaf_runner is None):
            raise ValueError("Writer executor changed after design dossier admission")
        policy = bindings[leaf["path"]].timeouts
        _sample_campaign_time(run, ctx, leaf, policy, window_started)
        attempt_id = uuid.uuid4().hex
        if "capability" in leaf:
            for path in leaf["depends_on"]:
                if _store.live_runner_outcome(ctx, run, path) is None:
                    producer = next(item for item in run["leaves"] if item["path"] == path)
                    _receipts.verify_leaf(ctx.state, run, producer)
            tasks.append((leaf, _routing.LeafTask(b"", None), None, attempt_id, None))
            continue
        _continuations.prepare(ctx, run, leaf)
        run["node_states"][leaf["path"]].pop("sibling_pointers", None)
        upstream, references, diagnostic, spilled_upstream, workspace_artifacts = _upstream.format_upstream_evidence(
            ctx, run, leaf, composition=composition,
        )
        sibling_obs = _task_context.freeze_actor_context(
            run, leaf, ctx.run_dir, state_root=ctx.state.root,
            mcp_inputs=(spilled_upstream, workspace_artifacts) if ctx.leaf_runner is None else None,
        )
        drop_binding = None
        if ws_identity.workspace_authorized(run["config"], leaf):
            _refresh_workspace_retry_context(run, leaf, ctx.workspace_snapshot)
            drop_binding = ws_drops.create_round_evidence_dir(
                ctx.run_dir, run["round"], attempt_id, exclusive=True,
            )
        drop_dir = drop_binding[0] if drop_binding is not None else None
        task = _tasks._fit_leaf_task(run, composition, leaf, (upstream, diagnostic, drop_dir), run_dir=ctx.run_dir)
        spilled_extra = sum(int(item.get("size") or 0) for item in (spilled_upstream or ()))
        if sibling_obs is not None:
            active_siblings = run["node_states"][leaf["path"]].get("sibling_pointers") or []
            if len(active_siblings) < int(sibling_obs.get("sibling_offered") or 0):
                sibling_obs = {
                    **sibling_obs,
                    "sibling_offered": len(active_siblings),
                    "offered_pointers": list(sibling_obs.get("offered_pointers") or ())[:len(active_siblings)],
                }
        task = replace(task, spilled_bytes=task.spilled_bytes + spilled_extra, knowledge_observation=sibling_obs)
        _premise.verify(run, ctx.run_dir, composition, leaf, task)
        envelope = None
        projection = _projections.effective_run_projection(run, leaf)
        if (
            _agent_receipts.requires_leaf_envelope(run, leaf, dispatch_budget=run["config"]["budget"])
            or projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF
            or spilled_upstream
            or workspace_artifacts
        ):
            if "owner_clock" in run and [ref["instance"] for ref in references] != benchmark.upstream_paths(run, leaf):
                raise _routing.LeafAdmissionRejectionError(leaf["path"], "requires verified original upstream evidence")
            projection_envelope: dict[str, Any] = {}
            if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
                projection_envelope["leaf_projection"] = projection.mode
            elif projection.mode == _projections.PROJECTION_FACT_RICH_NARRATIVE_BLIND:
                try:
                    _, pinned_repo = _views.leaf_read_grants(ctx.run_dir, run, leaf, verify=True)
                except (OSError, ValueError) as error:
                    raise _routing.LeafAdmissionRejectionError(leaf["path"], str(error)) from error
                if not isinstance(pinned_repo, dict) or not isinstance(pinned_repo.get("materialization_sha256"), str):
                    raise _routing.LeafAdmissionRejectionError(
                        leaf["path"], "fact_rich_narrative_blind lacks its verified pinned repository view",
                    )
                projection_envelope = {
                    "leaf_projection": projection.mode,
                    "required_repo_view_sha256": pinned_repo["materialization_sha256"],
                }
            envelope = {
                "parent_run_id": run["run_id"],
                "instance": leaf["path"],
                "dispatch_round": run["round"],
                "inputs_extra": _projections.leaf_inputs_extra(run, leaf),
                "upstream": references,
                **_receipt_inputs.report_envelope(run, leaf),
                **projection_envelope,
                **({"spilled_upstream": spilled_upstream} if spilled_upstream else {}),
                **({"workspace_artifacts": workspace_artifacts} if workspace_artifacts else {}),
            }
        tasks.append((leaf, task, envelope, attempt_id, drop_binding))
    return tasks


def _stage_prepared_inputs(
    ctx: ExecContext,
    run: dict[str, Any],
    tasks: list[tuple[dict[str, Any], _routing.LeafTask, dict[str, Any] | None, str, tuple[Path, dict[str, Any]] | None]],
    manifest: dict[str, Any],
    window_started: float | None,
) -> tuple[
    list[tuple[dict[str, Any], Path, _routing.LeafTask, dict[str, Any], str, list[dict[str, Any]], list[dict[str, Any]], tuple[Path, dict[str, Any]] | None]],
    float,
    dict[str, tuple[Any, ...]],
] | None:
    limit = int(run["config"]["budget"]["max_prompt_bytes"])
    initial_input_seq = int(run.get("input_seq", 0))
    staged_dirs: list[Path] = []
    staged_evidence: dict[str, tuple[Any, ...]] = {}
    prepared_items: list[
        tuple[dict[str, Any], Path, _routing.LeafTask, dict[str, Any], str, list[dict[str, Any]], list[dict[str, Any]], tuple[Path, dict[str, Any]] | None]
    ] = []
    try:
        for leaf, task, envelope, attempt_id, drop_binding in tasks:
            remaining = _tickets.remaining_wall_seconds(run, ctx, window_started)
            _control_flow.check_headroom(run, [leaf], remaining)
            if remaining < 1.0:
                _cleanup_staged_input_dirs(staged_dirs, run, initial_input_seq)
                return None
            input_dir = _store.allocate_input_dir(ctx.run_dir, run, leaf)
            staged_dirs.append(input_dir)
            if "capability" in leaf:
                record = tool_nodes.request(ctx.state, run, leaf, attempt_id)
                _checkpoints.require_action_approval(run, leaf, record)
                prepared = tool_nodes.prepare(input_dir, record)
                prepared_items.append((leaf, input_dir, _routing.LeafTask(b"", None), prepared, attempt_id, [], [], None))
                continue
            local_files = (
                _agent_receipts.effective_leaf_mode(run["config"], leaf["path"], run=run) in ("task-mcp", "workspace-task-mcp")
                and _routing._selected_route(run, leaf["path"]) is None
            )
            scoped_ev = _agent_receipts.scoped_evidence(run, leaf["path"])
            staged_evidence[attempt_id] = scoped_ev
            prepared = workflow_definitions.stage_manifest_input(
                manifest,
                leaf["path"],
                task.content,
                input_dir,
                limit,
                manifest_digest=run["manifest_digest"],
                inventory_root=None if local_files else ctx.run_dir,
                leaf_envelope=envelope,
                shared_task_bytes=task.shared_size, compact_sources=task.compact_sources,
                operator_evidence=scoped_ev,
                inlined_evidence=_agent_receipts.inlined_packet_diff(run, leaf["path"]),
            )
            spilled: list[dict[str, Any]] = (
                list(envelope.get("spilled_upstream") or ()) if isinstance(envelope, dict) else []
            )
            ws_artifacts: list[dict[str, Any]] = (
                list(envelope.get("workspace_artifacts") or ()) if isinstance(envelope, dict) else []
            )
            prepared_items.append((leaf, input_dir, task, prepared, attempt_id, spilled, ws_artifacts, drop_binding))
        sampled_at = measure_tick(ctx.clock)
        remaining = _tickets.remaining_wall_seconds(run, ctx, window_started)
        _control_flow.check_headroom(run, (item[0] for item in tasks), remaining)
        if remaining < 1.0:
            _cleanup_staged_input_dirs(staged_dirs, run, initial_input_seq)
            return None
    except BaseException:
        _cleanup_staged_input_dirs(staged_dirs, run, initial_input_seq)
        raise
    return prepared_items, sampled_at + remaining, staged_evidence
