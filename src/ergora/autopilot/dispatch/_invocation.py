"""Launch agent and custom backends, monitor liveness and capture writer outcomes."""

from __future__ import annotations

import math
import os
import shutil
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import ergora.agents.backend_adapters.registry as agent_backends
import ergora.agents.runs as agent_runs
import ergora.definitions.workflows as workflow_definitions
from ergora.agents.attempts import run_delivery
from ergora.agents.backend_adapters.base import ProgressEvent
from ergora.autopilot.attempts import _agent_receipts, _outcomes, tool_nodes
from ergora.autopilot.dispatch import _external_wait
from ergora.autopilot.inputs import _continuations
from ergora.autopilot.policy._types import (
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    MAX_SUMMARY_CHARS,
    DispatchTicket,
    ExecContext,
    LeafOutcome,
    RunVerificationPolicy,
    WaitObserver,
    current_epoch,
    measure_tick,
)
from ergora.autopilot.state import _events, _measurements, _owner_receipts, _store
from ergora.autopilot.workspace.execution import recovery as ws_recovery
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import capture as ws_capture
from ergora.definitions import evidence_report
from ergora.execution import capabilities
from ergora.runtime.budget_clock import LeafClock
from ergora.storage import blobs
from ergora.storage.assets import MAX_TREE_BYTES, canonical_json_bytes, fixed_file


def _require_owner_dispatch(ctx: ExecContext, run: dict[str, Any]) -> None:
    if ctx.leaf_runner is not None or ctx.clock is not None:
        raise ValueError("Owner-backed dispatch requires its native runner and clock")
    _owner_receipts.require_clock(run.get("owner_clock"))


class _AttemptMonitor:
    """Share only cumulative counters and a local timestamp with the heartbeat thread."""

    def __init__(self, stop_requested: Callable[[], bool]):
        self.stop_requested = stop_requested
        self._lock = threading.Lock()
        self._last: float | None = None
        self._counts = {"progress_events": 0, "successful_reads": 0, "successful_lists": 0, "failed_reads": 0}

    def observe(self, event: ProgressEvent) -> None:
        with self._lock:
            self._last = time.monotonic()
            self._counts["progress_events"] += 1
            for key in ("successful_reads", "successful_lists", "failed_reads"):
                value = event.get(key)
                if type(value) is int:
                    self._counts[key] = max(self._counts[key], value)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            age = None if self._last is None else round(time.monotonic() - self._last, 2)
            return {**self._counts, "seconds_since_progress": age}


def _start_heartbeat_worker(
    ctx: ExecContext,
    ticket: DispatchTicket,
    started: float,
    monitor: _AttemptMonitor,
) -> tuple[threading.Event, threading.Thread | None]:
    done = threading.Event()
    interval = (
        DEFAULT_HEARTBEAT_INTERVAL_SECONDS
        if ctx.heartbeat_interval_seconds is None
        else float(ctx.heartbeat_interval_seconds)
    )
    if interval <= 0:
        return done, None

    def _beat() -> None:
        previous = -1
        idle_ticks = 0
        while not done.wait(timeout=interval):
            if monitor.stop_requested():
                return
            progress = monitor.snapshot()
            idle_ticks += 1
            if ctx.heartbeat_interval_seconds is None and progress["progress_events"] == previous and idle_ticks < 3:
                continue
            previous = progress["progress_events"]
            idle_ticks = 0
            elapsed = round(max(0.0, measure_tick(ctx.clock) - started), 2)
            _events.append_event(
                ctx.run_dir,
                "leaf_heartbeat",
                {
                    "node": ticket.leaf["path"],
                    "short_node": ticket.leaf["short_path"],
                    "round": ticket.round_num,
                    "agent_run_id": ticket.agent_run_id,
                    "elapsed_seconds": elapsed,
                    **progress,
                    "inactivity_timeout_seconds": ticket.inactivity_timeout if "capability" not in ticket.leaf else None,
                    "hard_timeout_seconds": round(ticket.hard_timeout_seconds, 2),
                },
                on_event=ctx.on_event,
            )

    worker = threading.Thread(target=_beat, name=f"ergora-hb-{ticket.agent_run_id[:8]}", daemon=True)
    worker.start()
    return done, worker


def _custom_result_doc(raw_payload: Any) -> dict[str, Any]:
    if isinstance(raw_payload, dict):
        return dict(raw_payload)
    return {"artifacts": {"response": raw_payload if isinstance(raw_payload, str) else ""}}


def _validate_custom_response(ticket: DispatchTicket, outcome: LeafOutcome, document: dict, *, result_doc: dict) -> LeafOutcome:
    if failure := _agent_receipts.response_json_failure(document, ticket.response_json_mode):
        return LeafOutcome(status="failed", summary=failure["error"], error=failure["error"],
                           failure_kind=failure["failure_kind"], failure_diagnostic=failure["diagnostic"])
    if ticket.evidence_report:
        try:
            evidence_report.validate_evidence_report_document(
                document, summary=result_doc.get("summary"), extra_summaries=(outcome.summary,),
                public_audience=ticket.public_audience,
            )
        except evidence_report.InvalidEvidenceReportError as error:
            msg = str(error)[:MAX_SUMMARY_CHARS]
            return LeafOutcome(status="failed", summary=msg, error=msg, response_excerpt=outcome.response_excerpt,
                               failure_kind=evidence_report.INVALID_EVIDENCE_REPORT, failure_diagnostic=error.diagnostic())
    if ticket.trial_review:
        if outcome.verdict is not None and "decision" not in document and "verdict" not in document:
            document["decision"] = outcome.verdict
        try:
            trial = _agent_receipts.validate_trial_review_document(
                document,
                expected_candidate=ticket.expected_trial_candidate,
                expected_comparator=ticket.expected_trial_comparator,
                allow_checklist=ticket.has_acceptance_checklist,
            )
            outcome = replace(outcome, trial_fields={"trial": trial})
        except _agent_receipts.InvalidTrialFeedbackError as error:
            msg = str(error)[:MAX_SUMMARY_CHARS]
            return LeafOutcome(
                status="failed",
                summary=msg,
                response_excerpt=outcome.response_excerpt,
                error=msg,
                failure_kind=_agent_receipts.INVALID_TRIAL_FEEDBACK,
                failure_diagnostic=error.diagnostic(),
            )
    elif ticket.workspace_dir is not None:
        # Binding exclusions can appear beyond the excerpt retained for display.
        outcome = replace(outcome, trial_fields=_agent_receipts.trial_observations(document))
    return outcome


def _invoke_custom_runner(
    ctx: ExecContext,
    ticket: DispatchTicket,
    stop_fn: Callable[[], bool],
) -> LeafOutcome:
    if ctx.leaf_runner is None:
        raise RuntimeError("Custom leaf execution requires a leaf_runner callable")
    try:
        tick = measure_tick(ctx.clock)
        seconds = ticket.hard_timeout_seconds
        if ticket.window_deadline is not None:
            seconds = min(seconds, max(0.0, ticket.window_deadline - tick))
        clock = LeafClock.sample(seconds, tick, current_epoch(ctx.clock))
        result_doc = ctx.leaf_runner({
            "effective_leaf_seconds": clock.effective_leaf_seconds,
            "deadline_utc": clock.deadline_utc,
            "run_id": ticket.run_id,
            "agent_run_id": ticket.agent_run_id,
            "round": ticket.round_num,
            "project": ticket.project,
            "leaf": ticket.leaf,
            "input_dir": ticket.input_dir,
            "input_digest": ticket.input_digest,
            "task_text": ticket.task_text,
            "timeout": ticket.timeout,
            "hard_timeout_seconds": ticket.hard_timeout_seconds,
            "campaign_time": ticket.campaign_time,
            "inactivity_timeout": ticket.inactivity_timeout,
            "mode": ticket.mode,
            "expected_revision": ticket.expected_revision,
            "routing": ticket.routing,
            "workspace_dir": ticket.workspace_dir,
            "round_evidence_dir": ticket.round_evidence_dir,
            "stop_requested": stop_fn,
        })
    except (OSError, ValueError, RuntimeError) as error:
        result_doc = {"status": "failed", "error": str(error)}
    outcome = _outcomes.outcome_from_custom_runner(
        result_doc,
        ticket.leaf["role"],
        inactivity_timeout=ticket.inactivity_timeout,
        explicit_timeout=ticket.timeout,
        has_leaf_timeout_cap=ticket.leaf_cap_enforced,
    )
    if outcome.status != "succeeded":
        return outcome
    document = _custom_result_doc(result_doc.get("result"))
    if ticket.leaf["role"] == "reviewer":
        outcome = replace(outcome, review_response=_agent_receipts.response_text(document))
    outcome = _validate_custom_response(ticket, outcome, document, result_doc=result_doc)
    if outcome.status == "succeeded" and (ticket.council_critic or ticket.evidence_report):
        # An embedded runner has no native Agent record. Preserve the full result,
        # separately identified as host supplied, instead of relying on an excerpt.
        digest = blobs.put_blob(ctx.state, canonical_json_bytes(document), "application/json")
        outcome = replace(outcome, output_sha256=digest)
    if ticket.workspace_dir is not None and outcome.status == "succeeded":
        outcome = _outcomes.apply_external_wait(outcome, document)
        if outcome.external_wait_handoff is not None:
            return outcome
    if outcome.status == "succeeded":
        _store.remember_runner_outcome(ctx, ticket, outcome)
    return outcome


@contextmanager
def _native_codex_config(ticket):
    config = ticket.routing["codex_config"]
    binding = ticket.routing.get("binding_override", {})
    if config is None or binding.get("tool") != "codex" or {"model", "reasoning_effort"} <= binding.keys():
        yield config
        return
    # The adapter reads the config again at command construction. Verify and use the same
    # private copy so delegated settings cannot change between admission and launch.
    with TemporaryDirectory() as directory:
        snapshot = Path(directory) / "config.toml"
        shutil.copyfile(config, snapshot)
        if agent_backends.effective_leaf_binding(binding, snapshot, ticket.mode) != binding:
            raise ValueError("Codex configuration changed the originally admitted model or effort")
        yield snapshot


@contextmanager
def _workspace_environment(workspace: Path | None, round_evidence_dir: Path | None = None):
    if workspace is None:
        yield None
        return
    env = {**os.environ, "ERGORA_WORKSPACE_DIR": str(workspace)}
    if round_evidence_dir is not None:
        env["ERGORA_ROUND_EVIDENCE_DIR"] = str(round_evidence_dir)
    with capabilities.workspace_scratch(workspace, env.get("TMPDIR")) as scratch:
        if scratch:
            env["TMPDIR"] = scratch
        yield env


def _invoke_agent_backend(
    ctx: ExecContext,
    ticket: DispatchTicket,
    monitor: _AttemptMonitor,
) -> LeafOutcome:
    selectors = ("backend", "model", "effort", "use_project_bindings")
    if "binding_override" in ticket.routing:
        extra_kwargs = {"binding_override": ticket.routing["binding_override"],
                        "_parent_effort": (ticket.routing.get("requested_effort"), ticket.routing.get("effort"))}
    else:
        extra_kwargs = {key: ticket.routing[key] for key in selectors}
    deadline = time.monotonic() + ticket.hard_timeout_seconds
    if ctx.clock is None and ticket.window_deadline is not None:
        deadline = min(deadline, ticket.window_deadline)
    try:
        _owner_receipts.require_ticket(ctx.run_dir, ticket)
        needs_extended_wall = (
            ticket.max_timeout_seconds is not None
            and ticket.max_timeout_seconds > 3600
            and ((ticket.timeout is not None and ticket.timeout > 3600) or ticket.hard_timeout_seconds > 3600)
        )
        effective_max_timeout = (
            ticket.max_timeout_seconds
            if ticket.max_timeout_seconds is None or needs_extended_wall
            else min(ticket.max_timeout_seconds, 3600)
        )
        if needs_extended_wall:
            if ticket.max_timeout_seconds is None:
                raise RuntimeError("Extended wall reservation requires max_timeout_seconds")
            run_delivery.reserve_input_wall(
                ctx.state,
                ticket.project,
                ticket.agent_run_id,
                parent_run_id=ticket.run_id,
                dispatch_round=ticket.round_num,
                instance=ticket.leaf["path"],
                input_digest=ticket.input_digest,
                max_timeout_seconds=ticket.max_timeout_seconds,
                deadline=deadline,
            )
        with (
            _native_codex_config(ticket) as config,
            _workspace_environment(ticket.workspace_dir, ticket.round_evidence_dir) as run_env,
        ):
            post_validate = (
                _outcomes._leaf_validator(ticket)
                if ticket.response_json_mode or ticket.trial_review or ticket.mode == "task-mcp" or ticket.workspace_dir is not None
                else None
            )
            result_doc = agent_runs.run_input(
                ctx.state,
                ticket.project,
                ticket.input_dir,
                result_schema=ticket.result_schema,
                timeout=ticket.timeout,
                inactivity_timeout=ticket.inactivity_timeout,
                max_timeout_seconds=effective_max_timeout,
                external_artifacts=ticket.external_artifacts,
                repo_view=ticket.repo_view,
                timeout_sources=ticket.timeout_sources,
                reason=ticket.routing["backend_reason"],
                codex_config=config,
                mode=ticket.mode,
                allow_provider_switch=ticket.routing["allow_provider_switch"],
                input_digest=ticket.input_digest,
                run_id=ticket.agent_run_id,
                expected_revision=ticket.expected_revision,
                workspace=ticket.workspace_dir,
                workspace_identity=ticket.workspace_identity,
                workspace_lock_fd=ticket.workspace_lock_fd,
                env=run_env,
                stop_requested=monitor.stop_requested,
                on_progress=monitor.observe,
                deadline=deadline,
                post_validate=post_validate,
                _trusted_report_envelope=ticket.evidence_report,
                _execution_origin="autopilot",
                **extra_kwargs,
            )
    except (OSError, ValueError, RuntimeError) as error:
        return LeafOutcome(
            status="failed",
            summary=str(error),
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            error=str(error),
        )
    status = str(result_doc.get("status", "failed"))
    if result_doc.get("subtree_cleanup") == "unconfirmed":
        return _outcomes._reconciliation_outcome("needs_reconciliation", "Native process cleanup unconfirmed")
    if status == "timed_out":
        timeout_reason, err = _outcomes._timeout_outcome_details(
            result_doc,
            inactivity_timeout=ticket.inactivity_timeout,
            explicit_timeout=ticket.timeout,
            has_leaf_timeout_cap=ticket.leaf_cap_enforced,
        )
        return LeafOutcome(
            status="timed_out",
            summary=err,
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            error=err,
            timeout_reason=timeout_reason,
        )
    has_failed_timing = status == "failed" and isinstance(result_doc.get("stage_timing_sha256"), str)
    if status != "succeeded" and not has_failed_timing:
        err = str(result_doc.get("error") or status)
        failure_kind, failure_diag = _outcomes._typed_failure_fields(result_doc) if status == "failed" else (None, None)
        return LeafOutcome(
            status=status,
            summary=err,
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            needs_reconciliation=status in ("preparing", "running", "unknown"),
            error=err,
            failure_kind=failure_kind,
            failure_diagnostic=failure_diag,
        )
    return _outcomes.inspect_verified_leaf_outcome(
        ctx.state,
        _outcomes.LeafVerificationTarget(
            project_id=ticket.project,
            agent_run_id=ticket.agent_run_id,
            expected_input_digest=ticket.input_digest,
            role=ticket.leaf["role"],
            policy=RunVerificationPolicy(
                mode=ticket.mode,
                response_json_mode=ticket.response_json_mode,
                mcp_identity=_agent_receipts.mcp_identity(ticket.run_id, ticket.leaf["path"], ticket.round_num, ticket.grant_sha256),
                has_leaf_timeout_cap=ticket.leaf_cap_enforced,
                require_repo_view=ticket.require_repo_view,
                trial_review=ticket.trial_review,
                evidence_report=ticket.evidence_report,
                public_audience=ticket.public_audience,
                expected_trial_candidate=ticket.expected_trial_candidate,
                expected_trial_comparator=ticket.expected_trial_comparator,
                has_acceptance_checklist=ticket.has_acceptance_checklist,
                allow_external_wait=ticket.workspace_dir is not None,
            ),
        ),
        before_wait_seal=True,
    )


def _ticket_at_launch(ticket: DispatchTicket, started: float) -> DispatchTicket | None:
    if ticket.window_deadline is None:
        return ticket
    remaining = ticket.window_deadline - started
    if remaining <= 0:
        return None
    timeout = min(ticket.timeout, max(1, math.ceil(remaining))) if ticket.timeout is not None else None
    hard = min(remaining, ticket.hard_timeout_seconds)
    return replace(ticket, timeout=timeout, hard_timeout_seconds=hard,
                   inactivity_timeout=min(ticket.inactivity_timeout, max(1, math.ceil(hard))))


def _verify_launch_skills(ctx: ExecContext, ticket: DispatchTicket, stop_requested: Callable[[], bool]) -> None:
    if ticket.leaf_skill_manifest_digest is not None and not stop_requested():
        checked = workflow_definitions.inspect_manifest(ctx.run_dir / "manifest")
        if checked["digest"] != ticket.leaf_skill_manifest_digest:
            raise ValueError("Frozen shared Skill manifest differs from admission at launch")


def store_measurement_receipt(ctx: ExecContext, receipt: dict) -> None:
    """Publish sealed bytes idempotently, including after interruption between sealing and settlement."""
    ref = (receipt.get("acceptance_check") or {}).get("measurement_ref")
    if ref:
        with fixed_file(ctx.run_dir / "artifacts/measurements", ref + ".json", "Measurement receipt") as (stream, info):
            if (info.st_mode & 0o222 or info.st_size > MAX_TREE_BYTES
                    or blobs.put_blob(ctx.state, stream.read(MAX_TREE_BYTES + 1), "application/json") != ref):
                raise ValueError("Measurement receipt differs from the authenticated verifier result")


def _capture_deadline(
    ticket: DispatchTicket,
    started: float,
    ctx: ExecContext,
    *,
    excluded_wait: float = 0.0,
) -> float:
    """Compute local capture wall deadline from remaining active sprint/wall grant, excluding remote provider wait."""
    active_elapsed = max(0.0, measure_tick(ctx.clock) - started - excluded_wait)
    deadline = time.monotonic() + max(0.0, ticket.hard_timeout_seconds - active_elapsed)
    if ticket.window_deadline is not None and ctx.clock is None:
        deadline = min(deadline, ticket.window_deadline + excluded_wait)
    return deadline


def _capture_workspace_outcome(
    ctx: ExecContext,
    ticket: DispatchTicket,
    outcome: LeafOutcome,
    started: float,
    stop_fn: Callable[[], bool],
    *,
    recovery: dict | None = None,
    wait_intervals: list[tuple[float, float]] | None = None,
    wait_observer: WaitObserver | None = None,
) -> LeafOutcome:
    interrupted = outcome.status != "succeeded"
    if (
        ticket.workspace_dir is None or outcome.needs_reconciliation
        or outcome.status not in ("succeeded", "failed", "timed_out")
        or (interrupted and (stop_fn() or not outcome.launched))
    ):
        return outcome
    local_waits: list[tuple[float, float]] = wait_intervals if wait_intervals is not None else []
    capture_deadline = _capture_deadline(ticket, started, ctx)
    if interrupted and capture_deadline <= time.monotonic():
        return outcome
    capture_phase = False
    try:
        command = None if interrupted else ticket.acceptance_command
        fields = outcome.trial_fields or {}
        if recovery and recovery.get("pending_measurement"):
            refs = _measurements.recover_inputs(
                ctx, recovery, ticket, fields.get("measure_request", {}), stop_fn,
                wait_intervals=local_waits, wait_observer=wait_observer,
            )
            command = {**(command or {}), "verifier_inputs": refs}
            capture_deadline = _capture_deadline(
                ticket, started, ctx, excluded_wait=_measurements.merged_wait_seconds(local_waits),
            )
        elif not interrupted and ticket.measurement_enabled and (prior := _measurements.referenced_check(ctx, ticket, fields)):
            command = {**(command or {}), "reused_check": prior}
        elif not interrupted and "measure_request" in fields:
            if not ticket.measurement_enabled or not command or capture_deadline <= time.monotonic():
                raise ValueError("measure_request requires an admitted grant and remaining active time")
            if fields.get("evidence_incomplete"):
                raise ValueError("Incomplete writer evidence cannot authorize a measurement")
            refs = _measurements.submit(
                ctx, ticket, fields["measure_request"], stop_fn,
                wait_intervals=local_waits, wait_observer=wait_observer,
            )
            command = {**command, "verifier_inputs": refs}
            capture_deadline = _capture_deadline(
                ticket, started, ctx, excluded_wait=_measurements.merged_wait_seconds(local_waits),
            )
        elif ticket.measurement_enabled:
            # A plain writer handoff is never authority to spend another shot.
            command = None
        capture_phase = True
        receipt, artifact = ws_capture.capture_round_evidence(
            ctx.run_dir,
            ticket.workspace_dir,
            ws_identity.CaptureRequest(
                instance=ticket.leaf["path"],
                agent_run_id=ticket.agent_run_id,
                round_num=ticket.round_num,
                baseline_head=ticket.workspace_baseline_head,
                slice_policy=ticket.slice_policy,
                round_start_head=ticket.round_start_head,
                evidence_drop_dir=ticket.round_evidence_dir,
                expected_identity=ticket.workspace_identity,
                expected_drop_identity=ticket.round_evidence_identity,
                deadline=capture_deadline,
                stop_requested=stop_fn,
                acceptance_command=command,
                interrupted_status=outcome.status if interrupted else None,
                strip_commit_subjects=ticket.strip_commit_subjects,
            ),
        )
        capture_phase = False
        acc_check = receipt.get("acceptance_check")
        store_measurement_receipt(ctx, receipt)
        remote_wait = round(_measurements.merged_wait_seconds(local_waits), 4)
        wait_tuple = tuple(local_waits)
        if isinstance(acc_check, dict) and acc_check.get("needs_reconciliation") is True:
            msg = f"Host acceptance_command cleanup is unconfirmed: {acc_check.get('reason')}"
            return LeafOutcome(
                status="failed", summary=msg, verdict=None, output_sha256=None,
                response_excerpt=None, needs_reconciliation=True, error=msg,
                workspace_receipt=receipt, workspace_artifact=artifact,
                external_wait_seconds=remote_wait, external_wait_intervals=wait_tuple,
            )
        if isinstance(acc_check, dict) and acc_check.get("passed") is False and ticket.measurement_enabled:
            term_status = "timed_out" if acc_check.get("timed_out") or acc_check.get("wall_timed_out") else "failed"
            term_reason = (
                ("leaf_timeout" if ticket.leaf_cap_enforced else "wall_timeout")
                if acc_check.get("wall_timed_out")
                else ("leaf_timeout" if acc_check.get("timed_out") else None)
            )
            confirmed_remote = (
                _measurements.has_confirmed_cleanup(ctx, ticket.run_id, ticket.agent_run_id)
                and not ws_recovery.has_pending_acceptance_artifacts(ctx.run_dir)
            )
            if confirmed_remote:
                msg = f"Host acceptance_command failed after confirmed remote cleanup: {acc_check.get('reason')}"
                return LeafOutcome(
                    status=term_status, summary=msg, verdict=None, output_sha256=None,
                    response_excerpt=None, needs_reconciliation=False, error=msg,
                    timeout_reason=term_reason,
                    workspace_receipt=receipt, workspace_artifact=artifact,
                    external_wait_seconds=remote_wait, external_wait_intervals=wait_tuple,
                )
            if _measurements.has_pending_measurement(ctx, ticket.run_id, ticket.agent_run_id):
                msg = f"Host acceptance_command failed with unconfirmed measurement cleanup: {acc_check.get('reason')}"
                return LeafOutcome(
                    status=term_status, summary=msg, verdict=None, output_sha256=None,
                    response_excerpt=None, needs_reconciliation=True, error=msg,
                    timeout_reason=term_reason,
                    workspace_receipt=receipt, workspace_artifact=artifact,
                    external_wait_seconds=remote_wait, external_wait_intervals=wait_tuple,
                )
        return replace(
            outcome,
            workspace_receipt=receipt,
            workspace_artifact=artifact,
            external_wait_seconds=remote_wait,
            external_wait_intervals=wait_tuple,
        )
    except ws_identity.NoSurvivingWork:
        return replace(
            outcome,
            external_wait_seconds=round(_measurements.merged_wait_seconds(local_waits), 4),
            external_wait_intervals=tuple(local_waits),
        )
    except _measurements.MeasurementPending as error:
        return replace(
            outcome, needs_reconciliation=True, status="waiting_external", summary=str(error),
            external_wait_seconds=round(_measurements.merged_wait_seconds(local_waits), 4),
            external_wait_intervals=tuple(local_waits),
        )
    except _measurements.MeasurementRequestRejected as error:
        msg = f"Measurement request rejected before reservation: {error}"
        return LeafOutcome(
            status="failed", summary=msg, verdict=None, output_sha256=None,
            response_excerpt=None, needs_reconciliation=False, error=msg,
            failure_kind="response_contract_invalid",
        )
    except ws_identity.CaptureStoppedError as error:
        status, msg, reason, allow_confirmed_termination = "cancelled", str(error), None, capture_phase
    except ws_identity.CaptureTimeoutError as error:
        status, msg = "timed_out", str(error)
        reason = "leaf_timeout" if ticket.leaf_cap_enforced else "wall_timeout"
        allow_confirmed_termination = capture_phase
    except OSError as error:
        status, msg, reason = "failed", f"Host workspace capture failed after native completion: {error}", None
        allow_confirmed_termination = capture_phase
    except ValueError as error:
        # Custody, request, pin, auth, and receipt-integrity errors ALWAYS require reconciliation.
        status, msg, reason = "failed", f"Host workspace capture failed after native completion: {error}", None
        allow_confirmed_termination = False
    confirmed_remote_cleanup = (
        allow_confirmed_termination
        and ticket.measurement_enabled
        and _measurements.has_confirmed_cleanup(ctx, ticket.run_id, ticket.agent_run_id)
        and not ws_recovery.has_pending_acceptance_artifacts(ctx.run_dir)
    )
    return LeafOutcome(
        status=status, summary=msg, verdict=None, output_sha256=None,
        response_excerpt=None, needs_reconciliation=not confirmed_remote_cleanup,
        error=msg, timeout_reason=reason,
        external_wait_seconds=round(_measurements.merged_wait_seconds(local_waits), 4),
        external_wait_intervals=tuple(local_waits),
    )


def _dispatch_leaf_body(
    ctx: ExecContext,
    current_ticket: DispatchTicket,
    started: float,
    monitor: _AttemptMonitor,
    *,
    wait_observer: WaitObserver | None = None,
) -> LeafOutcome:
    stop_fn = monitor.stop_requested
    if current_ticket.workspace_dir is not None:
        if ws_sandbox.should_skip_candidate_git_for_acceptance(
            current_ticket.workspace_dir, current_ticket.acceptance_command,
            measurement_inputs=current_ticket.measurement_enabled,
        ):
            reason = "sandbox_unavailable: host cannot enforce the admitted acceptance profile"
            return LeafOutcome(status="failed", summary=reason, error=reason, launched=False)
        try:
            ws_identity.verify_workspace_identity(
                current_ticket.workspace_dir, current_ticket.workspace_identity, check_git_root=True,
            )
        except (OSError, ValueError) as error:
            return LeafOutcome(
                status="failed", summary=str(error), verdict=None, output_sha256=None,
                response_excerpt=None, error=str(error),
            )
    capture_ticket = current_ticket
    if current_ticket.hard_timeout_seconds <= 0:
        return LeafOutcome(status="timed_out", summary="Active time exhausted", timeout_reason="wall_timeout", launched=False)
    if current_ticket.capture_reserve_seconds:
        allowance = current_ticket.hard_timeout_seconds - current_ticket.capture_reserve_seconds
        if allowance <= 0:
            return LeafOutcome(status="timed_out", summary="No time left before workspace capture", verdict=None,
                               output_sha256=None, response_excerpt=None, timeout_reason="wall_timeout", launched=False)
        current_ticket = replace(
            current_ticket, hard_timeout_seconds=allowance, timeout=math.ceil(allowance),
            window_deadline=(current_ticket.window_deadline - current_ticket.capture_reserve_seconds
                             if current_ticket.window_deadline is not None else None),
            inactivity_timeout=min(current_ticket.inactivity_timeout, math.ceil(allowance)),
        )
    outcome = (
        tool_nodes.execute(ctx, current_ticket, stop_fn) if "capability" in current_ticket.leaf else
        _invoke_custom_runner(ctx, current_ticket, stop_fn)
        if ctx.leaf_runner is not None
        else _invoke_agent_backend(ctx, current_ticket, monitor)
    )
    if outcome.external_wait_handoff is not None and capture_ticket.workspace_dir is not None:
        suspended = _external_wait.suspend_live(
            capture_ticket.workspace_dir, capture_ticket.workspace_identity, capture_ticket.acceptance_command, outcome,
            measurement_inputs=capture_ticket.measurement_enabled,
        )
        left = capture_ticket.hard_timeout_seconds - max(0, measure_tick(ctx.clock) - started)
        try:
            _continuations.seal_wait(ctx, capture_ticket, outcome.external_wait_handoff, time.monotonic() + left, stop_fn)
            if capture_ticket.workspace_branch and suspended.external_wait_head:
                ws_rollback.verify_trial_workspace(
                    capture_ticket.workspace_dir,
                    {"workspace_identity": capture_ticket.workspace_identity, "workspace_branch": capture_ticket.workspace_branch},
                    suspended.external_wait_head,
                )
        except ws_identity.CaptureStoppedError:
            # STOP may race sealing as well as the locked wait registration.
            return _external_wait.cancelled_external_wait(outcome) if suspended.external_wait_head else suspended
        except (OSError, ValueError, RuntimeError) as error:
            # Retain the original handoff for reconciliation. Recovery must never submit again.
            message = f"Could not seal suspended workspace: {error}"
            return replace(suspended, status="needs_reconciliation", error=message, summary=message, needs_reconciliation=True)
        return suspended
    if wait_observer is not None:
        return _capture_workspace_outcome(
            ctx, capture_ticket, outcome, started, stop_fn, wait_observer=wait_observer,
        )
    return _capture_workspace_outcome(ctx, capture_ticket, outcome, started, stop_fn)


def execute_dispatch_unlocked(
    ctx: ExecContext,
    ticket: DispatchTicket,
    *,
    stop_requested: Callable[[], bool] | None = None,
    wait_observer: WaitObserver | None = None,
) -> tuple[LeafOutcome, float]:
    """Run one pre-dispatched leaf OUTSIDE the coordinator lock so STOP and checkpoint edits never block."""

    stop_fn = _store.make_stop_poll(ctx.run_dir, stop_requested)

    try:
        _verify_launch_skills(ctx, ticket, stop_fn)
    except (OSError, ValueError) as error:
        return LeafOutcome(status="failed", summary=str(error), verdict=None, output_sha256=None,
                           response_excerpt=None, error=str(error)), 0.0
    # Require a fresh durable STOP check immediately before launch; throttle only active monitoring.
    if _store.stop_flag_present(ctx.run_dir) or (stop_requested is not None and stop_requested()):
        return (
            LeafOutcome(
                status="cancelled",
                summary="stopped before leaf dispatch",
                verdict=None,
                output_sha256=None,
                response_excerpt=None,
                error="stopped before leaf dispatch",
                launched=False,
            ),
            0.0,
        )
    started = measure_tick(ctx.clock)
    current_ticket = _ticket_at_launch(ticket, started)
    if current_ticket is None:
        reason = "leaf_timeout" if ticket.leaf_cap_enforced else "wall_timeout"
        error = f"Autopilot {ticket.hard_timeout_source} exhausted before leaf launch"
        return LeafOutcome(status="timed_out", summary=error, verdict=None, output_sha256=None,
                           response_excerpt=None, error=error, timeout_reason=reason, launched=False), 0.0
    monitor = _AttemptMonitor(stop_fn)
    hb_done, hb_worker = _start_heartbeat_worker(ctx, current_ticket, started, monitor)
    try:
        outcome = _dispatch_leaf_body(ctx, current_ticket, started, monitor, wait_observer=wait_observer)
    finally:
        hb_done.set()
        if hb_worker is not None:
            hb_worker.join(timeout=1.0)
    elapsed = max(0.0, measure_tick(ctx.clock) - started - outcome.external_wait_seconds)
    if "capability" not in ticket.leaf and outcome.timeout_reason in ticket.timeout_sources:
        detail = f"{outcome.summary} ({ticket.timeout_sources[outcome.timeout_reason]})"
        outcome = replace(outcome, summary=detail, error=detail)
    return outcome, elapsed
