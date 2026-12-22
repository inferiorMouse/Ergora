"""Single-owner lifecycle orchestration for workspace executor external_wait handoffs."""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ergora.agents import run_inspection
from ergora.agents.attempts import run_delivery
from ergora.autopilot.attempts import _agent_receipts, _completion, _outcomes
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import ExecContext, LeafOutcome, RunVerificationPolicy
from ergora.autopilot.state import _rounds, _store, external_ops
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.identity import canonical_sha256
from ergora.storage.state import State


def cancelled_external_wait(outcome: LeafOutcome) -> LeafOutcome:
    """Convert an external_wait outcome into a clean cancelled outcome when STOP raced handoff."""
    handoff = outcome.external_wait_handoff or {}
    msg = (
        f"Stopped before registering external wait "
        f"({handoff.get('provider')}:{handoff.get('external_handle')}): {handoff.get('summary')}"
    )
    return LeafOutcome(
        status="cancelled",
        summary=msg,
        response_excerpt=outcome.response_excerpt,
        error=msg,
        elapsed_seconds=outcome.elapsed_seconds,
        external_wait_cancelled=True,
    )


def suspend_live(
    workspace_dir: Path, expected_identity: Any, acceptance_command: dict[str, Any] | None, outcome: LeafOutcome,
    *, measurement_inputs: bool,
) -> LeafOutcome:
    """Verify workspace identity and capture pinned Git HEAD under the caller's workspace_lock before pausing."""
    if ws_sandbox.should_skip_candidate_git_for_acceptance(
        workspace_dir, acceptance_command, measurement_inputs=measurement_inputs,
    ):
        msg = "Cannot register external_wait without verified Git workspace inspection"
        return LeafOutcome(status="failed", summary=msg, needs_reconciliation=True, error=msg)
    try:
        ws_identity.verify_workspace_identity(workspace_dir, expected_identity, check_git_root=True)
        paused_head = ws_identity.git_head(workspace_dir)
    except (OSError, ValueError) as error:
        msg = f"Host workspace inspection failed after external_wait handoff: {error}"
        return LeafOutcome(status="failed", summary=msg, needs_reconciliation=True, error=msg)
    if not paused_head:
        msg = "Cannot register external_wait on a Git workspace with an unborn HEAD"
        return LeafOutcome(status="failed", summary=msg, needs_reconciliation=True, error=msg)
    return replace(outcome, status=external_ops.WAITING, needs_reconciliation=True, external_wait_head=paused_head)


def suspend_on_recovery(
    workspace_dir: Path, expected_identity: Any, round_start_head: str | None,
    acceptance_command: dict[str, Any] | None, outcome: LeafOutcome, *, trial_context: dict | None, measurement_inputs: bool,
) -> LeafOutcome:
    """Recover an unregistered external_wait only when the workspace is provably clean and unchanged from round start."""
    if ws_sandbox.should_skip_candidate_git_for_acceptance(
        workspace_dir, acceptance_command, measurement_inputs=measurement_inputs,
    ):
        msg = "Cannot recover external_wait without verified Git workspace inspection"
        return LeafOutcome(status="needs_reconciliation", summary=msg, needs_reconciliation=True, error=msg)
    try:
        with ws_identity.workspace_lock(workspace_dir):
            if trial_context is not None and round_start_head:
                ws_rollback.verify_trial_workspace(workspace_dir, trial_context, round_start_head)
                current_head = round_start_head
            else:
                ws_identity.verify_workspace_identity(workspace_dir, expected_identity, check_git_root=True)
                dirs = ws_rollback.verify_worktree_git_dirs(workspace_dir)
                ws_rollback._check_workspace_clean(workspace_dir, dirs)
                current_head = ws_identity.git_head(workspace_dir)
    except (BlockingIOError, OSError, ValueError) as error:
        msg = f"Host workspace inspection failed recovering external_wait handoff: {error}"
        return LeafOutcome(status="needs_reconciliation", summary=msg, needs_reconciliation=True, error=msg)
    if not round_start_head or not current_head or current_head != round_start_head:
        msg = (
            "Original workspace attempt emitted external_wait before host recorded its paused workspace HEAD; "
            "workspace HEAD changed and requires manual reconciliation"
        )
        return LeafOutcome(status="needs_reconciliation", summary=msg, needs_reconciliation=True, error=msg)
    return replace(outcome, status=external_ops.WAITING, needs_reconciliation=True, external_wait_head=current_head)


def suspend_entry_on_recovery(run_dir: Path, run: dict[str, Any], entry: dict[str, Any], outcome: LeafOutcome) -> LeafOutcome:
    """Recover an unregistered external_wait only when workspace identity and round_start_head are unchanged."""
    return suspend_on_recovery(
        Path(run["config"]["workspace_dir"]),
        entry.get("workspace_identity") or (run.get("initial_context") or {}).get("workspace_identity"),
        entry.get("round_start_head"),
        _completion.load_admitted_acceptance_command(run_dir, run),
        outcome, trial_context=run["initial_context"] if _rounds.trial_slots(run) else None,
        measurement_inputs="measurement_contract" in run["admission"],
    )


class PausedHeadMismatchError(ValueError):
    """Raised when a non-trial workspace's HEAD differs from its pinned external_wait commit."""


def verify_paused_workspace_head(
    workspace_dir: Path, expected_identity: Any, expected_paused: str, *, skip: bool,
) -> tuple[dict[str, Any], str]:
    """Verify workspace identity and pinned paused commit for non-trial workspace writers."""
    if skip:
        raise PausedHeadMismatchError("Cannot verify the paused workspace commit")
    ws_ident = ws_identity.verify_workspace_identity(workspace_dir, expected_identity, check_git_root=True)
    curr_head = ws_identity.git_head(workspace_dir)
    if curr_head is None or curr_head != expected_paused:
        raise PausedHeadMismatchError(
            f"Workspace HEAD differs from the expected paused commit "
            f"(expected {expected_paused}, observed {curr_head or 'unknown'})"
        )
    return ws_ident, curr_head


def expected_paused_head(run: dict[str, Any], leaf_path: str) -> str | None:
    """Return the pinned paused/interrupted commit for a workspace writer in the active round, if any."""
    nstate = (run.get("node_states") or {}).get(leaf_path) or {}
    origin = nstate.get("workspace_round") or {}
    if origin.get("round") == run.get("round") and origin.get("interrupted_head"):
        return str(origin["interrupted_head"])
    retry_ctx = nstate.get("retry_context")
    if isinstance(retry_ctx, dict) and retry_ctx.get("round") == run.get("round"):
        diag = retry_ctx.get("failure_diagnostic")
        if isinstance(diag, dict) and diag.get("paused_head"):
            return str(diag["paused_head"])
    return None


def _is_active_wait_retry_context(run: dict[str, Any], ctx: Any) -> bool:
    if not isinstance(ctx, dict) or ctx.get("round") != run["round"]:
        return False
    if ctx.get("failure_kind") == external_ops.EXTERNAL_WAIT_RESOLVED:
        return True
    diag = ctx.get("failure_diagnostic")
    return isinstance(diag, dict) and bool(diag.get("paused_head") and diag.get("op_id"))


def _ensure_paused_head_pin(run: dict[str, Any], nstate: dict[str, Any], paused_head: Any, start_head: Any) -> None:
    if not isinstance(paused_head, str) or not paused_head:
        return
    ws_round = nstate.get("workspace_round")
    if isinstance(ws_round, dict) and ws_round.get("round") == run["round"]:
        if not ws_round.get("interrupted_head"):
            ws_round["interrupted_head"] = paused_head
    else:
        nstate["workspace_round"] = {
            "round": run["round"],
            "start_head": start_head,
            "interrupted_head": paused_head,
        }


def restore_wait_context_after_reset(run: dict[str, Any], nstate: dict[str, Any], prior_ctx: Any) -> None:
    """Preserve a resolved external_wait retry_context and its paused commit without overwriting newer verified pins."""
    if not _is_active_wait_retry_context(run, prior_ctx):
        return
    nstate["retry_context"] = prior_ctx
    diag = prior_ctx.get("failure_diagnostic")
    paused_head = diag.get("paused_head") if isinstance(diag, dict) else None
    _ensure_paused_head_pin(run, nstate, paused_head, prior_ctx.get("previous_start_head"))


def merge_wait_context_on_retry(
    run: dict[str, Any], nstate: dict[str, Any], prior_ctx: Any, *, launched: bool,
) -> None:
    """Keep resolved external_wait identity, paused commit, and pre-pause evidence across --retry-failed."""
    if not _is_active_wait_retry_context(run, prior_ctx):
        return
    if not launched:
        restore_wait_context_after_reset(run, nstate, prior_ctx)
        return
    prior_diag = prior_ctx.get("failure_diagnostic")
    if not isinstance(prior_diag, dict):
        return
    _ensure_paused_head_pin(run, nstate, prior_diag.get("paused_head"), prior_ctx.get("previous_start_head"))
    new_ctx = nstate.get("retry_context")
    if isinstance(new_ctx, dict):
        diag = dict(new_ctx.get("failure_diagnostic") or {})
        for key in (
            "previous_evidence_dir", "previous_evidence_identity", "paused_head",
            "op_id", "provider", "external_handle", "summary", "resume_hint", "resume_hint_ref", "note", "note_sha256",
        ):
            if key in prior_diag and key not in diag:
                diag[key] = prior_diag[key]
        new_ctx["failure_diagnostic"] = diag


def track_wait_reopen_event(
    wait_ops: dict[str, str], name: Any, details: dict[str, Any], round_num: int, path: str,
) -> bool:
    """Track round/path external_wait events and return True when a matching --complete reopens the leaf tail."""
    if name == "external_wait_recorded" and details.get("round") == round_num and details.get("node") == path:
        if isinstance(details.get("op_id"), str) and details["op_id"]:
            wait_ops[details["op_id"]] = path
        return False
    return (
        name == "external_operation_resolved"
        and details.get("action") == "complete"
        and str(details.get("op_id") or "") in wait_ops
    )


def _build_wait_request(
    run: dict[str, Any], leaf: dict[str, Any], entry: dict[str, Any], handoff: dict[str, str],
) -> tuple[external_ops.ExternalRequest, str]:
    attempt_id = str(entry["agent_run_id"])
    handoff_sha = canonical_sha256(handoff)
    request: external_ops.ExternalRequest = {
        "run_id": run["run_id"],
        "leaf_path": leaf["path"],
        "attempt_id": attempt_id,
        "operation_key": f"agent-wait:{run['run_id']}:{leaf['path']}:{attempt_id}:{handoff['operation_key']}",
        "request_digest": canonical_sha256({
            "run_id": run["run_id"],
            "leaf": leaf["path"],
            "attempt": attempt_id,
            "input_digest": entry.get("input_digest"),
            "handoff": handoff,
        }),
        "provider": handoff["provider"],
    }
    return request, handoff_sha


def _pin_paused_head_on_node(run: dict[str, Any], nstate: dict[str, Any], entry: dict[str, Any], paused_head: str) -> None:
    ws_round = nstate.get("workspace_round")
    if isinstance(ws_round, dict):
        ws_round["interrupted_head"] = paused_head
    else:
        nstate["workspace_round"] = {
            "round": run["round"],
            "start_head": entry.get("round_start_head"),
            "interrupted_head": paused_head,
        }


def commit_external_wait_locked(
    ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any], entry: dict[str, Any] | None, outcome: LeafOutcome,
) -> tuple[bool, LeafOutcome]:
    """Atomically commit external_operations row, node state, paused HEAD, event, and waiting status in one tx."""
    handoff, paused_head = outcome.external_wait_handoff, outcome.external_wait_head
    if entry is None or handoff is None or outcome.status != external_ops.WAITING or not paused_head:
        return False, outcome
    if _store.read_stop_reason(ctx.run_dir, run) is not None:
        return False, cancelled_external_wait(outcome)

    request, handoff_sha = _build_wait_request(run, leaf, entry, handoff)
    handoff = external_ops.compact_wait_handoff(ctx.state, handoff)
    existing = external_ops.operation_for_attempt(ctx.state, run["run_id"], request["attempt_id"])
    if existing is not None:
        if (
            not external_ops.is_agent_external_wait(existing)
            or existing["request_digest"] != request["request_digest"]
            or existing["operation_key"] != request["operation_key"]
        ):
            raise ValueError("Existing external operation differs from the agent external_wait handoff")
        op_id = existing["op_id"]
    else:
        op_id = uuid.uuid4().hex

    nstate = run["node_states"][leaf["path"]]
    saved_nstate = copy.deepcopy(nstate)
    saved_meta = (run.get("status"), run.get("stop_reason"), run.get("reconciliation"), run.get("pending_window_seconds"))

    if nstate.get("elapsed_seconds") is None and outcome.elapsed_seconds is not None:
        nstate["elapsed_seconds"] = round(max(0.0, outcome.elapsed_seconds), 4)
    elapsed = nstate.get("elapsed_seconds")
    elapsed = float(elapsed) if isinstance(elapsed, int | float) and not isinstance(elapsed, bool) else 0.0

    detail = f"Waiting on external operation {op_id} ({handoff['provider']}:{handoff['external_handle']}): {handoff['summary']}"
    nstate["status"] = external_ops.WAITING
    nstate["external_wait"] = {**handoff, "op_id": op_id, "round": run["round"]}
    _pin_paused_head_on_node(run, nstate, entry, paused_head)
    window = run.get("sprint_window")
    sprint = run.get("sprint_budget") if window else None
    if not nstate.get("elapsed_charged"):
        run["pending_window_seconds"] = max(run.get("pending_window_seconds", 0.0), elapsed)
        profiles.charge_writer_window(run, run["pending_window_seconds"])
    run.update(status=external_ops.WAITING, stop_reason=detail, reconciliation=None)

    op_doc = {
        "kind": external_ops.AGENT_EXTERNAL_WAIT_KIND, "round": entry.get("round", run["round"]),
        "input_digest": entry.get("input_digest"), "handoff_sha256": handoff_sha,
        "summary": handoff["summary"], "paused_head": paused_head,
        **{key: handoff[key] for key in ("resume_hint", "resume_hint_ref") if key in handoff},
    }
    change = (
        "external_wait_recorded",
        {
            "op_id": op_id, "node": leaf["path"], "short_node": leaf["short_path"],
            "round": run["round"], "agent_run_id": request["attempt_id"], "elapsed_seconds": elapsed, **handoff,
        },
    )
    registration = external_ops.AgentWaitRegistration(
        op_id=op_id, request=request, external_handle=handoff["external_handle"],
        fencing_epoch=int(run["fencing_epoch"]), result_document=op_doc,
    )

    try:
        _store.save_run_state_with_tx(
            ctx.run_dir, run, lambda db: external_ops.upsert_agent_external_wait_tx(db, registration),
            changes=[change], on_event=ctx.on_event,
        )
    except external_ops.ExternalWaitStoppedError:
        run["node_states"][leaf["path"]] = saved_nstate
        if window:
            run["sprint_window"] = window
            if sprint is not None:
                run["sprint_budget"] = sprint
        run["status"], run["stop_reason"], run["reconciliation"], prev_pending = saved_meta
        if prev_pending is None:
            run.pop("pending_window_seconds", None)
        else:
            run["pending_window_seconds"] = prev_pending
        return False, cancelled_external_wait(outcome)

    return True, LeafOutcome(
        status=external_ops.WAITING, summary=detail, response_excerpt=outcome.response_excerpt,
        needs_reconciliation=True, elapsed_seconds=elapsed,
    )


def apply_external_resume(run: dict[str, Any], leaf_path: str, entry: dict[str, Any], resolved_wait: dict[str, Any]) -> None:
    """Reset a workspace leaf for resume after an external_wait resolves (no git I/O under state_lock)."""
    node = run["node_states"][leaf_path]
    _admission.reset_node_outcome(node)
    node.pop("timeout_grant", None)
    ref_head = entry.get("round_start_head") or (run.get("initial_context") or {}).get("workspace_baseline_head")
    curr_head = resolved_wait.get("paused_head") or ref_head
    op_id = str(resolved_wait.get("op_id") or "unknown")
    handle = f"{resolved_wait.get('provider')}:{resolved_wait.get('external_handle')}"
    diag = dict(resolved_wait)
    if isinstance(entry.get("round_evidence_dir"), str):
        diag["previous_evidence_dir"] = entry["round_evidence_dir"]
    if isinstance(entry.get("round_evidence_identity"), dict):
        diag["previous_evidence_identity"] = dict(entry["round_evidence_identity"])
    node["retry_context"] = {
        "round": run["round"],
        "previous_run_id": str(entry.get("agent_run_id") or "unknown"),
        "reason": f"external operation {op_id} ({handle}) completed",
        "previous_start_head": ref_head,
        "current_head": curr_head,
        "head_changed": bool(curr_head and ref_head and curr_head != ref_head),
        "failure_kind": external_ops.EXTERNAL_WAIT_RESOLVED,
        "failure_diagnostic": diag,
    }


def _reconstructed_registered_handoff(
    state: State, run: dict[str, Any], entry: dict[str, Any], op: dict[str, Any], doc: dict[str, Any],
) -> dict[str, str] | None:
    node_path = str(entry.get("node") or "")
    attempt_id = str(entry.get("agent_run_id") or "")
    prefix = f"agent-wait:{run['run_id']}:{node_path}:{attempt_id}:"
    op_key = op.get("operation_key")
    provider = op.get("provider")
    handle = op.get("external_handle")
    summary = doc.get("summary")
    if not (
        isinstance(op_key, str) and op_key.startswith(prefix)
        and isinstance(provider, str) and isinstance(handle, str) and isinstance(summary, str)
    ):
        return None
    handoff: dict[str, str] = {
        "provider": provider,
        "external_handle": handle,
        "operation_key": op_key[len(prefix):],
        "summary": summary,
    }
    try:
        handoff.update(external_ops.original_resume_hint(state, doc))
    except (OSError, ValueError):
        return None
    return handoff


def _verify_original_attempt_for_wait(
    state: State,
    run: dict[str, Any],
    entry: dict[str, Any],
    op: dict[str, Any],
    policy: RunVerificationPolicy | None,
) -> str | None:
    """Verify that the persisted external_wait op matches the original in-flight entry, handoff digest, and native attempt."""
    raw_doc = op.get("result_document")
    doc: dict[str, Any] = raw_doc if isinstance(raw_doc, dict) else {}
    node_path = str(entry.get("node") or "")
    pinned_head = expected_paused_head(run, node_path)
    registered = _reconstructed_registered_handoff(state, run, entry, op, doc)
    expected_digest = (
        canonical_sha256({
            "run_id": run["run_id"],
            "leaf": node_path,
            "attempt": str(entry.get("agent_run_id") or ""),
            "input_digest": entry.get("input_digest"),
            "handoff": registered,
        })
        if registered is not None
        else None
    )
    if (
        registered is None
        or op.get("leaf_path") != entry.get("node")
        or doc.get("round") != entry.get("round")
        or doc.get("input_digest") != entry.get("input_digest")
        or not pinned_head
        or doc.get("paused_head") != pinned_head
        or canonical_sha256(registered) != doc.get("handoff_sha256")
        or op.get("request_digest") != expected_digest
    ):
        return f"External operation {op['op_id']} differs from the original in-flight attempt identity"
    leaf = next((item for item in (run.get("leaves") or ()) if item.get("path") == node_path), None)
    if entry.get("used_custom_runner") or leaf is None:
        return None
    attempt_id = str(entry.get("agent_run_id") or "")
    verified = _outcomes.inspect_verified_leaf_outcome(
        state,
        _outcomes.LeafVerificationTarget(
            project_id=run["project"],
            agent_run_id=attempt_id,
            expected_input_digest=str(entry.get("input_digest") or ""),
            role=leaf["role"],
            policy=policy,
        ),
    )
    if verified.status != "succeeded" or verified.external_wait_handoff != registered:
        return f"Original native external_wait handoff differs from registered operation {op['op_id']}"
    return None


def _verify_resolved_wait_workspace(
    state: State, run: dict[str, Any], entry: dict[str, Any], op: dict[str, Any],
) -> str | None:
    """Verify completion audit event and paused commit under workspace_lock before consuming the wait reservation."""
    raw_doc = op.get("result_document")
    doc: dict[str, Any] = raw_doc if isinstance(raw_doc, dict) else {}
    if not isinstance(doc.get("resolved_at"), str) or not doc["resolved_at"] or not external_ops.has_completed_resolution_event(
        state, run["run_id"], op["op_id"],
    ):
        return f"External operation {op['op_id']} lacks a durable operator completion audit event"
    paused_head = str(doc["paused_head"])
    ws_dir = Path(run["config"]["workspace_dir"])
    run_dir = _store.run_dir(state, run["run_id"])
    expected_identity = entry.get("workspace_identity") or (run.get("initial_context") or {}).get("workspace_identity")
    skip = ws_sandbox.should_skip_candidate_git_for_acceptance(
        ws_dir, _completion.load_admitted_acceptance_command(run_dir, run),
        measurement_inputs="measurement_contract" in run["admission"],
    )
    try:
        with ws_identity.workspace_lock(ws_dir):
            if _rounds.trial_slots(run):
                if skip:
                    raise ValueError("Cannot verify the admitted optimization workspace")
                ws_rollback.verify_trial_workspace(ws_dir, run.get("initial_context") or {}, paused_head)
            else:
                verify_paused_workspace_head(ws_dir, expected_identity, paused_head, skip=skip)
    except (BlockingIOError, OSError, ValueError) as error:
        return str(error)
    return None


def _reconcile_wait_outcome(op: dict[str, Any], doc: dict[str, Any], *, cancel: bool) -> LeafOutcome:
    handle = op.get("external_handle") or ""
    if op["state"] in (external_ops.WAITING, external_ops.RUNNING):
        detail = f"Waiting on external operation {op['op_id']} ({op['provider']}:{handle}): {doc.get('summary') or 'pending'}"
        return LeafOutcome(status=external_ops.WAITING, summary=detail, needs_reconciliation=True)
    if op["state"] == "abandoned":
        return LeafOutcome(
            status="cancelled" if cancel else "abandoned",
            summary=f"External operation {op['op_id']} abandoned",
            external_wait_cancelled=True,
        )
    if op["state"] == "succeeded":
        if cancel:
            return LeafOutcome(
                status="cancelled",
                summary=f"Stopped after external operation {op['op_id']} completed",
                external_wait_cancelled=True,
            )
        resolved_wait = {
            "op_id": op["op_id"],
            "provider": op["provider"],
            "external_handle": handle,
            "summary": str(doc.get("summary") or ""),
            **{key: doc[key] for key in ("resume_hint", "resume_hint_ref") if key in doc},
            **({"note": doc["resolved_note"]} if doc.get("resolved_note") else {}),
            **({"note_sha256": doc["resolved_note_ref"]} if doc.get("resolved_note_ref") else {}),
            **({"paused_head": doc["paused_head"]} if doc.get("paused_head") else {}),
        }
        return LeafOutcome(
            status=external_ops.EXTERNAL_WAIT_RESOLVED,
            summary=f"External operation {op['op_id']} resolved",
            external_wait_resolved=resolved_wait,
        )
    return LeafOutcome(
        status="needs_reconciliation",
        summary=f"Unexpected external wait state {op['state']} for {op['op_id']}",
        needs_reconciliation=True,
    )


def reconcile_external_wait(
    state: State,
    run: dict[str, Any],
    entry: dict[str, Any],
    *,
    cancel: bool = False,
    policy: RunVerificationPolicy | None = None,
) -> LeafOutcome | None:
    """Inspect or cancel an agent-handed-off external wait; returns None for ordinary agent entries."""
    attempt_id = str(entry.get("agent_run_id") or "")
    op = external_ops.operation_for_attempt(state, run["run_id"], attempt_id)
    if op is None or not external_ops.is_agent_external_wait(op):
        return None
    if cancel and op["state"] in (external_ops.WAITING, external_ops.RUNNING):
        try:
            op = external_ops.resolve_external_operation(state, op["op_id"], action="abandon", note="stopped by operator")
        except ValueError:
            # Handle concurrent operator resolution or fencing-epoch race by re-reading live state.
            op = external_ops.operation_for_attempt(state, run["run_id"], attempt_id) or op
    raw_doc = op.get("result_document")
    doc: dict[str, Any] = raw_doc if isinstance(raw_doc, dict) else {}
    mismatch = (
        f"External operation {op['op_id']} differs from the original in-flight attempt identity"
        if cancel and (op.get("leaf_path") != entry.get("node") or doc.get("round") != entry.get("round"))
        else (None if cancel else _verify_original_attempt_for_wait(state, run, entry, op, policy))
    )
    if mismatch is None and not cancel and op["state"] == "succeeded":
        mismatch = _verify_resolved_wait_workspace(state, run, entry, op)
    if mismatch is not None:
        return LeafOutcome(status="needs_reconciliation", summary=mismatch, needs_reconciliation=True, error=mismatch)
    return _reconcile_wait_outcome(op, doc, cancel=cancel)


def expected_retried_events(failed_entry: dict[str, Any] | None) -> list[str]:
    """Return the expected durable event pair for an overwritten attempt in failed-lesson audits."""
    if isinstance(failed_entry, dict) and failed_entry.get("status") == "review_contract_gap":
        return ["leaf_dispatched", "leaf_completed"]
    if isinstance(failed_entry, dict) and failed_entry.get("status") == external_ops.WAITING:
        return ["leaf_dispatched", "external_wait_recorded"]
    return ["leaf_dispatched", "leaf_failed"]


def record_observer_wait_event(
    history: dict[tuple[int, str], list[tuple[str, dict[str, Any]]]],
    wait_ops: dict[str, tuple[int, str]],
    name: str,
    details: dict[str, Any],
) -> bool:
    """Route external_wait_recorded and external_operation_resolved(complete) into per-leaf observer history."""
    if name == "external_wait_recorded":
        key = (details["round"], details["node"])
        if isinstance(details.get("op_id"), str):
            wait_ops[details["op_id"]] = key
        history.setdefault(key, []).append((name, details))
        return True
    if name == "external_operation_resolved" and details.get("action") == "complete":
        if (target := wait_ops.get(str(details.get("op_id") or ""))) is not None:
            history.setdefault(target, []).append((name, details))
        return True
    return False


@dataclass(frozen=True)
class ObserverWaitVerifier:
    state: State
    directory: Path
    run: dict[str, Any]
    leaf: dict[str, Any]
    dispatch_budget_fn: Callable[[dict[str, Any]], dict[str, Any] | None]
    require_telemetry_fn: Callable[[dict[str, Any], str], dict[str, Any]]
    attempt_tokens_fn: Callable[[dict[str, Any]], int | None]
    seconds_fn: Callable[[Any], float]


def consume_observer_wait_step(
    verifier: ObserverWaitVerifier,
    steps: list[tuple[str, dict[str, Any]]],
    offset: int,
    costs: dict[str, int | None],
    failed_attempts: dict[str, dict[str, Any]],
) -> bool | None:
    """Verify a 3-event external_wait suspension+resolution slice; returns metered bool or None if not a wait step."""
    if not (
        steps[offset][0] == "leaf_dispatched"
        and offset + 2 < len(steps)
        and steps[offset + 1][0] == "external_wait_recorded"
        and steps[offset + 2][0] == "external_operation_resolved"
    ):
        return None
    dispatch, wait_event, resolved_event = steps[offset][1], steps[offset + 1][1], steps[offset + 2][1]
    attempt = str(dispatch.get("agent_run_id") or "")
    if attempt in costs or (offset + 3 < len(steps) and steps[offset + 3][1].get("agent_run_id") == attempt):
        raise ValueError("External wait resume reuses original attempt")
    if (
        wait_event.get("agent_run_id") != attempt
        or not wait_event.get("op_id")
        or resolved_event.get("op_id") != wait_event.get("op_id")
        or resolved_event.get("action") != "complete"
        or resolved_event.get("state") != "succeeded"
    ):
        raise ValueError("External wait resolution differs from original suspended attempt")
    verifier.seconds_fn(wait_event.get("elapsed_seconds"))
    observed = run_inspection.inspect_run(verifier.state, verifier.run["project"], attempt)
    orig, supplied, result = observed["run"], observed["input"], observed["result"]
    if (
        orig.get("id") != attempt
        or orig.get("project") != verifier.run["project"]
        or orig.get("role") != verifier.leaf["role"]
        or orig.get("status") != "succeeded"
        or not observed["prompt"].get("available")
        or not supplied.get("available")
        or orig.get("input_digest") != supplied.get("digest")
        or supplied.get("digest") != dispatch.get("input_digest")
        or supplied["request"].get("instance") != verifier.leaf["path"]
        or supplied["request"].get("preview_sha256") != verifier.run["preview_sha256"]
        or not result.get("available")
        or not isinstance(result.get("document"), dict)
    ):
        raise ValueError("Suspended external_wait attempt differs from the original dispatch")
    _agent_receipts.read_bound_leaf_task(
        supplied, verifier.run, verifier.leaf, dispatch["round"], verifier.directory,
        dispatch_budget=verifier.dispatch_budget_fn(dispatch),
    )
    if _agent_receipts.effective_leaf_mode(verifier.run["config"], verifier.leaf["path"], run=verifier.run) in ("task-mcp", "workspace-task-mcp"):
        envelope = supplied.get("leaf_envelope") or {}
        run_delivery.verify_task_mcp_receipt(
            verifier.state, verifier.run["project"], attempt, input_digest=supplied["digest"],
            instance=verifier.leaf["path"], parent_run_id=envelope.get("parent_run_id"),
            dispatch_round=envelope.get("dispatch_round"),
            grant_sha256=dispatch.get("grant_sha256") or orig.get("scope_grant_sha256"),
        )
    handoff = external_ops.extract_agent_external_wait(result["document"])
    if (
        handoff is None
        or handoff["provider"] != wait_event.get("provider")
        or handoff["external_handle"] != wait_event.get("external_handle")
        or handoff["operation_key"] != wait_event.get("operation_key")
        or handoff["summary"] != wait_event.get("summary")
        or handoff.get("resume_hint") != external_ops.original_resume_hint(verifier.state, wait_event).get("resume_hint")
    ):
        raise ValueError("Suspended external_wait payload differs from recorded wait event")
    usage = verifier.require_telemetry_fn(observed, attempt)
    count = verifier.attempt_tokens_fn(usage)
    costs[attempt] = count
    failed_attempts[attempt] = {
        "node": verifier.leaf["path"],
        "round": dispatch["round"],
        "status": external_ops.WAITING,
        "elapsed_seconds": wait_event["elapsed_seconds"],
        "tokens": count,
        "usage": usage,
    }
    return count is not None
