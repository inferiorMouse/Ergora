"""Resolve and restore operator-selected rollback targets from verified historical captures."""

from __future__ import annotations

import itertools
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.autopilot.attempts import _completion
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy._types import AutopilotConflictError, ExecContext
from ergora.autopilot.settlement import _progression
from ergora.autopilot.state import _checkpoints, _events
from ergora.autopilot.state._rounds import trial_slots
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.autopilot.workspace.git import identity as ws_identity


def _locate_rollback_snapshot(run: dict[str, Any], to_round: int) -> dict[str, Any]:
    from_round = int(run["round"])
    if to_round < 1 or to_round > from_round:
        raise ValueError(f"Invalid --to-round {to_round}: must be between 1 and current round {from_round}")
    if to_round == from_round:
        return run
    matches = [
        entry
        for entry in run.get("round_history", ())
        if isinstance(entry, dict) and entry.get("round") == to_round and entry.get("partial") is not True
    ]
    if not matches:
        raise ValueError(f"No completed non-partial archived snapshot exists for round {to_round}")
    return matches[-1]


@dataclass(frozen=True)
class _VerifiedRollbackCapture:
    leaf: dict[str, Any]
    completed_round: int
    agent_run_id: str
    receipt: dict[str, Any]
    workspace_identity: dict[str, Any]


@dataclass(frozen=True)
class _VerifiedRollbackTarget:
    target_head: str
    view: dict | None
    workspace_identity: dict[str, Any]


def _validate_sealed_workspace_identity(
    receipt: dict[str, Any],
    run: dict[str, Any],
    workspace: Path,
    leaf_path: str,
) -> dict[str, Any]:
    sealed = receipt.get("workspace_identity")
    if not isinstance(sealed, dict) or not isinstance(sealed.get("path"), str) or not sealed["path"]:
        raise ValueError(f"Sealed workspace receipt for {leaf_path} is missing a valid workspace_identity")
    if os.name == "posix" and (type(sealed.get("st_dev")) is not int or type(sealed.get("st_ino")) is not int):
        raise ValueError(f"Sealed workspace receipt for {leaf_path} is missing POSIX device/inode identity")
    initial_ctx = run.get("initial_context")
    if isinstance(initial_ctx, dict) and "workspace_identity" in initial_ctx:
        state_ident = initial_ctx["workspace_identity"]
        if not isinstance(state_ident, dict) or state_ident != sealed:
            raise ValueError(f"Run initial_context workspace_identity disagrees with sealed capture for {leaf_path}")
    ws_identity.verify_workspace_identity(workspace, expected=sealed, check_git_root=True)
    return dict(sealed)


def _leaf_completed_seqs_for_round(run_dir: Path, run_id: str, round_num: int) -> dict[tuple[str, str], list[int]]:
    seqs: dict[tuple[str, str], list[int]] = {}
    for event in _events._iter_events(run_dir):
        if event.get("run_id", run_dir.name) != run_id or event.get("event") != "leaf_completed":
            continue
        details = event.get("details")
        seq = event.get("seq")
        if (
            not isinstance(details, dict)
            or type(seq) is not int
            or details.get("round") != round_num
            or not isinstance(details.get("node"), str)
            or not isinstance(details.get("agent_run_id"), str)
        ):
            continue
        seqs.setdefault((details["node"], details["agent_run_id"]), []).append(seq)
    return seqs


def _select_final_same_round_capture(
    ctx: ExecContext,
    run: dict[str, Any],
    captures: list[_VerifiedRollbackCapture],
    round_num: int,
) -> _VerifiedRollbackCapture:
    if len(captures) == 1:
        return captures[0]
    seqs_by_key = _leaf_completed_seqs_for_round(ctx.run_dir, str(run["run_id"]), round_num)
    ordered: list[tuple[int, _VerifiedRollbackCapture]] = []
    seen_seqs: set[int] = set()
    for cap in captures:
        matches = seqs_by_key.get((cap.leaf["path"], cap.agent_run_id), [])
        if len(matches) != 1 or matches[0] in seen_seqs:
            raise ValueError(
                f"Cannot determine unambiguous execution order for workspace leaf {cap.leaf['path']} in round {round_num}"
            )
        seen_seqs.add(matches[0])
        ordered.append((matches[0], cap))
    ordered.sort(key=lambda item: item[0])
    chain = [cap for _, cap in ordered]
    for prev, curr in itertools.pairwise(chain):
        prev_end = prev.receipt.get("round_end_head")
        curr_start = curr.receipt.get("round_start_head")
        if prev_end != curr_start:
            raise ValueError(
                f"Unlinked multi-leaf workspace chain in round {round_num}: "
                f"{prev.leaf['path']} ended at {prev_end!r} but {curr.leaf['path']} started at {curr_start!r}"
            )
    return chain[-1]


def _collect_completed_ws_entries(
    snapshot: dict[str, Any],
    run: dict[str, Any],
    ws_leaves: Sequence[dict[str, Any]],
    to_round: int,
) -> list[tuple[dict[str, Any], int, str]]:
    node_states = snapshot.get("node_states")
    if not isinstance(node_states, dict):
        raise ValueError(f"Round {to_round} snapshot is missing node_states")
    entries: list[tuple[dict[str, Any], int, str]] = []
    for leaf in ws_leaves:
        node = node_states.get(leaf["path"])
        if not isinstance(node, dict) or node.get("status") != "completed":
            continue
        c_round = node.get("completed_round")
        if type(c_round) is not int or c_round < 1 or c_round > to_round:
            raise ValueError(f"Round {to_round} workspace leaf {leaf['path']} has invalid completed_round {c_round!r}")
        agent_run_id = node.get("last_run_id")
        if not isinstance(agent_run_id, str) or not agent_run_id:
            raise ValueError(f"Round {to_round} workspace leaf {leaf['path']} is missing last_run_id")
        entries.append((leaf, c_round, agent_run_id))
    if snapshot is not run and len(entries) != len(ws_leaves):
        raise ValueError(f"Archived round {to_round} is incomplete for workspace-authorized leaves")
    if not entries:
        raise ValueError(f"Round {to_round} has no completed workspace-authorized leaf capture to roll back to")
    if snapshot is run and len(entries) < len(ws_leaves):
        max_completed = max(c_round for _, c_round, _ in entries)
        if max_completed != to_round:
            raise ValueError(
                f"Round {to_round} has no newly completed workspace-authorized leaf yet; "
                f"roll back to an earlier completed round (e.g. --to-round {max_completed})"
            )
    return entries


def _resolve_verified_rollback_target(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    to_round: int,
    workspace: Path,
) -> _VerifiedRollbackTarget:
    ws_leaves = [leaf for leaf in leaves if ws_identity.workspace_authorized(run["config"], leaf)]
    if not ws_leaves:
        raise ValueError("Action 'rollback' requires at least one workspace-authorized leaf")
    snapshot = _locate_rollback_snapshot(run, to_round)
    entries = _collect_completed_ws_entries(snapshot, run, ws_leaves, to_round)
    target_view = run if snapshot is run else {**run, **snapshot}
    verified_captures: list[_VerifiedRollbackCapture] = []
    for leaf, c_round, agent_run_id in entries:
        verified = _completion.verify_completed_workspace_leaf(ctx.run_dir, target_view, leaf)
        if verified is None:
            raise ValueError(f"Cannot verify completed workspace leaf {leaf['path']} for round {to_round}")
        receipt = verified[0]
        sealed_ident = _validate_sealed_workspace_identity(receipt, run, workspace, leaf["path"])
        verified_captures.append(_VerifiedRollbackCapture(leaf, c_round, agent_run_id, receipt, sealed_ident))
    max_round = max(item.completed_round for item in verified_captures)
    final_group = [item for item in verified_captures if item.completed_round == max_round]
    final_capture = _select_final_same_round_capture(ctx, run, final_group, max_round)
    if not ws_identity.verified_clean(final_capture.receipt):
        raise ValueError(f"Round {to_round} capture does not have a verified git status receipt")
    target_head = final_capture.receipt.get("round_end_head")
    if not isinstance(target_head, str) or not ws_identity._HEX_HASH_RE.fullmatch(target_head):
        raise ValueError(f"Round {to_round} capture has missing or invalid verified round_end_head: {target_head!r}")
    view = final_capture.receipt.get("workspace_repo_view")
    if trial_slots(run) and not view:
        raise ValueError("Missing verified rollback incumbent snapshot")
    return _VerifiedRollbackTarget(target_head=target_head, view=view, workspace_identity=final_capture.workspace_identity)


def _format_rollback_feedback_note(record: dict[str, Any]) -> str:
    base = (
        f"Rolled back workspace from round {record['from_round']} ({str(record['abandoned_head'])[:12]}) "
        f"to round {record['to_round']} ({str(record['target_head'])[:12]}); "
        f"abandoned tip preserved at {record['abandoned_ref']}."
    )
    note = record.get("note")
    return f"{base} Operator note: {note}" if isinstance(note, str) and note else base


def _validate_rollback_preconditions(ctx: ExecContext, run: dict[str, Any]) -> Path:
    pending = run["pending_decision"]
    if pending["kind"] not in ("final_acceptance", "node_checkpoint"):
        raise ValueError(
            f"Action 'rollback' is only supported on final_acceptance or node_checkpoint checkpoints (got {pending['kind']!r})"
        )
    if "benchmark" in run["config"].get("loop", {}):
        raise ValueError("Cannot roll back a benchmark-loop run: benchmark round history is immutable")
    max_rounds = int(run["config"]["budget"]["max_rounds"])
    if int(run["round"]) >= max_rounds:
        raise ValueError(f"Cannot roll back: budget.max_rounds ({max_rounds}) reached")
    raw_ws = run["config"].get("workspace_dir")
    if not isinstance(raw_ws, str) or not raw_ws.strip():
        raise ValueError("Action 'rollback' requires a workspace-enabled Autopilot run (workspace_dir configured)")
    existing_rollbacks = run.get("rollback_history")
    if existing_rollbacks is not None and not isinstance(existing_rollbacks, list):
        raise ValueError("Corrupted rollback_history list in Autopilot run state")
    return ws_identity.validate_workspace_dir(raw_ws, state_root=ctx.state.root, check_git_root=True)


def _apply_rollback(
    ctx: ExecContext,
    run: dict[str, Any],
    request: _checkpoints.DecisionRequest,
    leaves: Sequence[dict[str, Any]],
    entry: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    workspace = _validate_rollback_preconditions(ctx, run)
    if type(request.to_round) is not int:
        raise ValueError("Action 'rollback' requires --to-round as an integer >= 1")
    to_round = request.to_round
    from_round = int(run["round"])
    pending = run["pending_decision"]
    verified_target = _resolve_verified_rollback_target(ctx, run, leaves, to_round, workspace)
    try:
        git_result = ws_rollback.rollback_workspace_to_commit(
            workspace,
            ws_rollback.WorkspaceRollbackRequest(
                target_head=verified_target.target_head,
                run_id=str(run["run_id"]),
                from_round=from_round,
                decision_id=str(pending["decision_id"]),
                expected_identity=verified_target.workspace_identity,
                expected_branch=run["initial_context"].get("workspace_branch"),
                to_round=to_round,
                intent_dir=ctx.run_dir,
            ),
        )
    except BlockingIOError as error:
        raise AutopilotConflictError(str(error)) from error
    _progression._archive_round(run, partial=pending["kind"] != "final_acceptance")
    if trial_slots(run):
        run.pop("stagnation_advisory", None)
        run.pop("measurement_cohort", None)
        run["working_incumbent_head"] = git_result.target_head
        run["working_incumbent_view"] = verified_target.view
    new_round = from_round + 1
    run["round"] = new_round
    run["cursor"] = 0
    run["pending_decision"] = None
    run["status"] = "running"
    run["stop_reason"] = None
    run.pop("loop_stop_reason", None)
    run.pop("loop_feedback", None)
    run.pop("committed_loop_round", None)
    run["leaf_backend_overrides"] = {}
    run["acceptance_report"] = None
    run["advisory_blocker_handoffs"] = []
    if "host_check_receipts" in run:
        run["host_check_receipts"] = []
    for leaf in leaves:
        node = run["node_states"][leaf["path"]]
        _admission.reset_node_outcome(node)
        node.pop("timeout_grant", None)
    rollback_record = {
        "decision_id": pending["decision_id"],
        "from_round": from_round,
        "to_round": to_round,
        "new_round": new_round,
        "target_head": git_result.target_head,
        "abandoned_ref": git_result.abandoned_ref,
        "abandoned_head": git_result.abandoned_head,
        "note": request.note,
        "recorded_at": entry["recorded_at"],
    }
    run.setdefault("rollback_history", []).append(rollback_record)
    feedback_note = _format_rollback_feedback_note(rollback_record)
    run["feedback_notes"].append({"round": new_round, "source": "operator-rollback", "note": feedback_note})
    entry.update({
        "to_round": to_round,
        "target_head": git_result.target_head,
        "abandoned_ref": git_result.abandoned_ref,
        "abandoned_head": git_result.abandoned_head,
    })
    rollback_event = {
        "from_round": from_round,
        "to_round": to_round,
        "new_round": new_round,
        "target_head": git_result.target_head,
        "abandoned_ref": git_result.abandoned_ref,
        "abandoned_head": git_result.abandoned_head,
        "note": request.note,
    }
    round_started_event = {
        **_progression._round_started_details(run, "operator-rollback", feedback_note),
        "preserved_leaves": [],
        "reset_leaves": [leaf["path"] for leaf in leaves],
    }
    return [("run_rolled_back", rollback_event), ("round_started", round_started_event)]
