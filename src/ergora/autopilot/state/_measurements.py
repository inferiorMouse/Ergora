"""Reserve a shot under workspace custody and bind its independently observed result."""

from __future__ import annotations

import shlex
import uuid
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import asdict
from pathlib import Path

from ergora.autopilot.policy import confirmation, profiles, trial_custody
from ergora.autopilot.policy._types import ClockFn, DispatchTicket, ExecContext, WaitObserver, measure_tick
from ergora.autopilot.state import _measurement_history, _store, external_ops
from ergora.autopilot.workspace.execution import rollback
from ergora.autopilot.workspace.git import identity
from ergora.autopilot.workspace.receipts import acceptance, evidence, seal
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256
from ergora.runtime.jobs import JobHandle
from ergora.storage import blobs
from ergora.storage.assets import decode_record
from ergora.storage.state import owner_epoch


class MeasurementRequestRejected(ValueError):
    """Raised before reservation/debit when a writer measure_request violates host role sequencing."""


def _record_wait(wait_intervals: list[tuple[float, float]] | None, start: float, end: float) -> None:
    if wait_intervals is not None and end > start:
        wait_intervals.append((start, end))


@contextmanager
def _track_remote_wait(
    clock: ClockFn | None,
    wait_intervals: list[tuple[float, float]] | None,
    wait_observer: WaitObserver | None,
):
    token = uuid.uuid4().hex
    wait_started = measure_tick(clock)
    if wait_observer is not None:
        wait_observer.enter_wait(token, wait_started)
    try:
        yield
    finally:
        wait_ended = measure_tick(clock)
        if wait_observer is not None:
            wait_observer.exit_wait(token, wait_ended)
        _record_wait(wait_intervals, wait_started, wait_ended)


def merged_wait_seconds(intervals: list[tuple[float, float]] | tuple[tuple[float, float], ...]) -> float:
    """Return total union length of monotonic wait intervals without double-counting overlaps."""
    ordered = sorted((s, e) for s, e in intervals if e > s)
    if not ordered:
        return 0.0
    total = 0.0
    cur_start, cur_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= cur_end:
            cur_end = max(cur_end, end)
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    return total + (cur_end - cur_start)


def _provider(ctx: ExecContext, provider: str, *, run_id: str | None = None):
    client = ctx.measurement_provider
    if client is None or client.provider != provider:
        target = shlex.quote(run_id) if isinstance(run_id, str) and run_id else "RUN_ID"
        raise ValueError(
            f"No authorized host collector for {provider}. "
            "Pass --measurement-provider /ABS/PATH.py:SYMBOL (outside the workspace, with optional "
            "--measurement-provider-config /ABS/PATH.json), or inspect required flags with "
            f"`ergora session next {target} --json` (read-only inspection only)."
        )
    return client


def _check_pin(run: dict, contract: dict, *, create: bool = False) -> None:
    workspace = Path(run["config"]["workspace_dir"])
    rollback.verify_trial_workspace(workspace, run["initial_context"], contract["candidate_commit"])
    rollback.trial_pin(workspace, contract["candidate_ref"], contract["candidate_commit"], create=create)


def _reservation(run: dict, ticket: DispatchTicket, request: dict, grant: dict) -> tuple[dict, dict]:
    path = ticket.leaf["path"]
    attempt = ticket.agent_run_id
    node = run["node_states"][path]
    if (run["status"] != "running" or ticket.round_num != run["round"] or "pending_measurement" in run
            or run["admission"]["trial_roles"]["writer"] != path or node["status"] != "dispatched"
            or node["last_run_id"] != attempt or node["last_input_digest"] != ticket.input_digest
            or not ticket.round_start_head or run["working_incumbent_head"] != ticket.round_start_head
            or not any(entry["node"] == path and entry["agent_run_id"] == attempt
                       and entry["input_digest"] == ticket.input_digest for entry in _store.active_in_flight_list(run))):
        raise ValueError("Measurement requires the original active writer and opening comparator")
    if not isinstance(request, dict) or not isinstance(request.get("configuration_ref"), str):
        raise ValueError("Invalid measure_request")
    has_roles = "measurement_roles" in grant or "require_cold_final" in grant
    due = run.get("remeasurement_due")
    due_role: str | None = None
    if due:
        due_role = (
            confirmation.resolve_measurement_role(due["configuration_ref"], grant.get("measurement_roles"))
            if has_roles
            else "comparable"
        )
        if due_role != "final" and request != {**due, "purpose": "milestone"}:
            raise ValueError("A matched remeasurement must use the held candidate and configuration")
    configuration = grant["configurations"].get(request["configuration_ref"])
    if not sha256(configuration):
        raise ValueError("Unfrozen measurement configuration_ref")
    ordinal = len(run.get("trial_measurements", ())) + len(run.get("terminated_measurements", ())) + 1
    intent = trial_custody.validate_measure_request(
        request, run_id=run["run_id"], round=run["round"], ordinal=ordinal, configuration_sha256=configuration,
    )
    if (run.get("shots_spent", 0) >= grant["shot_limit"]
            or profiles.remaining_sprint_seconds(run["sprint_budget"]) <= 0):
        raise ValueError("Measurement budget exhausted")
    key = intent["operation_key"]
    provider = grant["provider"]
    role = (
        confirmation.resolve_measurement_role(intent["configuration_ref"], grant.get("measurement_roles"))
        if has_roles
        else "comparable"
    )
    allow_baseline = bool(due and due_role == "final" and intent["candidate_commit"] == due.get("candidate_commit"))
    comparator = _measurement_history.expected_measurement_comparator(
        run,
        role=role,
        candidate_commit=intent["candidate_commit"],
        round_start_head=ticket.round_start_head,
        allow_baseline=allow_baseline,
    )
    if not comparator:
        raise ValueError("Measurement requires an opening comparator")
    if due and due_role == "final":
        if intent["candidate_commit"] != due["candidate_commit"]:
            raise ValueError("A matched remeasurement must use the held candidate")
        if comparator == intent["candidate_commit"]:
            raise ValueError("Cold final confirmation cannot compare a candidate against itself")
        prior_sel = _measurement_history.prior_comparable_selection(
            run,
            candidate_commit=due["candidate_commit"],
            comparator_commit=comparator,
            contract_sha256=canonical_sha256(grant),
            before_sequence=(run["round"], ordinal),
        )
        if prior_sel is None:
            if role != "comparable" or intent["purpose"] != "trial":
                raise MeasurementRequestRejected(
                    "Amended final remeasurement requires a fresh comparable trial for the held candidate "
                    "under the amended contract before final confirmation"
                )
        elif request != {**due, "purpose": "milestone"}:
            raise ValueError("A matched remeasurement must use the held candidate and configuration")
    sel_op_id: str | None = None
    sel_seq: tuple[int, int] | None = None
    if role == "final":
        if comparator == intent["candidate_commit"]:
            raise ValueError("Cold final confirmation cannot compare a candidate against itself")
        selection = _measurement_history.prior_comparable_selection(
            run,
            candidate_commit=intent["candidate_commit"],
            comparator_commit=comparator,
            contract_sha256=canonical_sha256(grant),
            before_sequence=(run["round"], ordinal),
        )
        if selection is None:
            raise MeasurementRequestRejected(
                "Cold final confirmation requires a prior durable comparable selection for the same candidate, comparator, and contract"
            )
        sel_op_id = selection["op_id"]
        sel_seq = (selection["round"], selection["ordinal"])
    contract = trial_custody.reserved_contract(
        grant, intent, comparator, selection_op_id=sel_op_id, selection_sequence=sel_seq,
    )
    pending = {"op_id": key, "provider": provider, "request_sha256": intent["request_sha256"],
               "attempt_id": attempt, "contract_ref": canonical_sha256(contract)}
    return pending, contract


def reserve(ctx: ExecContext, ticket: DispatchTicket, request: dict) -> tuple[dict, dict, dict]:
    """Create or verify the Git pin, then debit and insert in one fenced transaction."""
    with _store.state_lock(ctx.run_dir):
        _, run = _store.load_run_state(ctx.state, ticket.run_id)
        grant = active_contract(run)
        if not grant or not ticket.measurement_enabled:
            raise ValueError("measure_request lacks an admitted measurement_contract")
        if grant["provider"] != "pinned_local_verifier":
            _provider(ctx, grant["provider"], run_id=ticket.run_id)
        # Persist the active writer debit even if this driver dies immediately after inserting the intent.
        now = measure_tick(ctx.clock)
        if ticket.window_deadline is None or now >= ticket.window_deadline:
            raise ValueError("Measurement deadline exhausted before reservation")
        elapsed = max(run.get("pending_window_seconds", 0.0), now - run["sprint_window"]["started"])
        run["pending_window_seconds"] = elapsed
        profiles.charge_writer_window(run, elapsed, close=False)
        pending, contract = _reservation(run, ticket, request, grant)
        if (ticket.acceptance_command != run["admission"]["acceptance_command"]
                or blobs.get_blob(ctx.state, contract["contract_sha256"]) != canonical_json_bytes(grant)):
            raise ValueError("Measurement contract differs from frozen admission")
        blobs.get_blob(ctx.state, contract["configuration_sha256"])
        _check_pin(run, contract, create=True)
        run["shots_spent"] = run.get("shots_spent", 0) + 1
        run["pending_measurement"] = pending
        operation: dict = {}
        identity: external_ops.ExternalRequest = {
            "run_id": ticket.run_id, "leaf_path": ticket.leaf["path"], "attempt_id": ticket.agent_run_id,
            "operation_key": pending["op_id"], "request_digest": pending["request_sha256"], "provider": pending["provider"],
        }

        def insert(db):
            original, inserted = external_ops.begin_external_operation_tx(
                db, identity, owner_epoch(), run["fencing_epoch"] + 1, op_id=pending["op_id"],
            )
            if not inserted:
                raise ValueError("Reserved measurement cannot be submitted again")
            blobs.put_blob(ctx.state, canonical_json_bytes(contract), "application/json", db=db)
            operation.update(original)

        _store.save_run_state_with_tx(ctx.run_dir, run, insert, changes=[("measurement_reserved", pending)], on_event=ctx.on_event)
    return run, operation, contract


def active_contract(run: dict) -> dict:
    return run.get("revised_contract") or run["admission"].get("measurement_contract") or {}


def _verify_send(ctx: ExecContext, run: dict, op: dict, contract: dict) -> None:
    _check_pin(run, contract)
    _, latest = _store.load_run_projection(ctx.state, run["run_id"])
    if (latest.get("pending_measurement") != run["pending_measurement"]
            or latest["fencing_epoch"] != op["fencing_epoch"] or latest["status"] != "running"
            or tuple(owner_epoch()) != op["owner_epoch"] or _store.read_stop_reason(ctx.run_dir, latest)):
        raise ValueError("Measurement send blocked by STOP or a stale owner")


def _readback(
    ctx: ExecContext,
    op: dict,
    contract: dict,
    stop_requested: Callable[[], bool],
    *,
    wait_intervals: list[tuple[float, float]] | None = None,
    wait_observer: WaitObserver | None = None,
) -> dict:
    if op["state"] != external_ops.RUNNING:
        raise ValueError("Measurement handle is unresolved")
    handle = external_ops.job_handle(op)
    if not isinstance(handle, JobHandle) or handle.runner != op["provider"]:
        raise ValueError("Measurement requires its original Job handle")
    if witness := op.get("result_document"):
        if witness.get("kind") != "measurement_observed":
            raise ValueError("Missing original measurement readback")
        receipt, bound = _measurement_history.authenticate(ctx.state, contract, witness["measurement_ref"])
        return acceptance.seal_verifier_inputs(ctx.run_dir, admitted_contract=bound, host_receipt=receipt)
    client = _provider(ctx, op["provider"], run_id=op.get("run_id"))
    with _track_remote_wait(ctx.clock, wait_intervals, wait_observer):
        result = client.collect(handle, stop_requested=stop_requested)
    if result is None:
        raise MeasurementPending("Waiting for host measurement readback")
    if (not isinstance(result, dict) or not isinstance(result.get("receipt"), dict)
            or result.get("handle") != asdict(handle) or result.get("operation_key") != op["operation_key"]):
        raise ValueError("Host readback differs from the original measurement operation or UID")
    receipt = trial_custody.validate_measurement_receipt(result["receipt"])
    bound = {**contract, "authenticated_receipts": {op["op_id"]: canonical_sha256(receipt)}}
    if not trial_custody.authenticated_measurement(receipt, admitted_contract=bound):
        raise ValueError("Host measurement differs from frozen operation")
    external_ops.record_measurement_readback(ctx.state, op, receipt, host_summary_markdown=result.get("host_summary_markdown"))
    return acceptance.seal_verifier_inputs(ctx.run_dir, admitted_contract=bound, host_receipt=receipt)


class MeasurementPending(ValueError):
    """A known original operation is awaiting independent terminal readback."""


def submit(
    ctx: ExecContext,
    ticket: DispatchTicket,
    request: dict,
    stop_requested: Callable[[], bool],
    *,
    wait_intervals: list[tuple[float, float]] | None = None,
    wait_observer: WaitObserver | None = None,
) -> dict:
    """Only this inserting call may submit. An exception after commit leaves the reservation intact."""
    run, op, contract = reserve(ctx, ticket, request)
    config = blobs.get_blob(ctx.state, contract["configuration_sha256"])
    _verify_send(ctx, run, op, contract)
    if stop_requested() or ticket.window_deadline is None or measure_tick(ctx.clock) >= ticket.window_deadline:
        raise ValueError("Measurement blocked by STOP or exhausted active grant")
    if op["provider"] == "pinned_local_verifier":
        # The independently supervised sandboxed attempt is the local operation.
        handle = JobHandle(op["provider"], ticket.run_id, "measurement", ticket.agent_run_id)
    else:
        client = _provider(ctx, op["provider"], run_id=ticket.run_id)
        with _track_remote_wait(ctx.clock, wait_intervals, wait_observer):
            handle = client.submit(op["operation_key"], decode_record(canonical_json_bytes(contract)), config)
    op = external_ops.bind_external_handle(ctx.state, op["op_id"], external_handle=handle, fencing_epoch=op["fencing_epoch"])
    if op["provider"] == "pinned_local_verifier":
        return acceptance.seal_verifier_inputs(ctx.run_dir, admitted_contract=contract)
    return _readback(ctx, op, contract, stop_requested, wait_intervals=wait_intervals, wait_observer=wait_observer)


def _original_operation(
    ctx: ExecContext,
    run: dict,
    *,
    wait_intervals: list[tuple[float, float]] | None = None,
    wait_observer: WaitObserver | None = None,
) -> dict:
    pending = run["pending_measurement"]
    op = external_ops.operation_for_attempt(ctx.state, run["run_id"], pending["attempt_id"])
    if (not op or op["op_id"] != pending["op_id"] or op["operation_key"] != pending["op_id"]
            or op["provider"] != pending["provider"] or op["request_digest"] != pending["request_sha256"]):
        raise ValueError("Measurement differs from original operation")
    if op["state"] == external_ops.WAITING and op["provider"] != "pinned_local_verifier":
        client = _provider(ctx, op["provider"], run_id=run.get("run_id"))
        with _track_remote_wait(ctx.clock, wait_intervals, wait_observer):
            handle = client.lookup(op["operation_key"])
        if handle is None:
            run_id_q = shlex.quote(str(run.get("run_id") or "RUN_ID"))
            raise ValueError(
                f"Uncertain send, no original measurement handle found for operation_key {op['operation_key']!r}. "
                f"Inspect the external job queue for operation_key {op['operation_key']!r} and inspect run state "
                f"with `ergora session next {run_id_q} --json` (inspection only; reconcile the original external "
                "operation before retrying, never auto-resend)."
            )
        op = external_ops.bind_external_handle(ctx.state, op["op_id"], external_handle=handle, fencing_epoch=op["fencing_epoch"])
    return op


def _stop_remote(ctx: ExecContext, run: dict, op: dict) -> str:
    handle = external_ops.job_handle(op)
    if not isinstance(handle, JobHandle) or handle.runner != op["provider"]:
        raise ValueError("Measurement requires its original Job handle")
    if result := op.get("result_document"):
        # Damaged scientific evidence cannot attest cleanup or prevent STOP
        # against the independently journaled original handle.
        with suppress(OSError, ValueError, KeyError, TypeError):
            contract = decode_record(blobs.get_blob(ctx.state, run["pending_measurement"]["contract_ref"]))
            observed, _ = _measurement_history.authenticate(ctx.state, contract, result["measurement_ref"])
            if observed.get("cleanup_confirmed") is True:
                return "succeeded"
    # A fatal observation may precede release. Obtain teardown proof separately
    # from the original provider without replacing that immutable observation.
    reply = _provider(ctx, op["provider"], run_id=run.get("run_id")).cancel(handle)
    if (not isinstance(reply, dict) or reply.get("handle") != asdict(handle)
            or reply.get("operation_key") != op["operation_key"] or reply.get("state") not in external_ops.SETTLED
            or reply.get("cleanup_confirmed") is not True):
        raise ValueError("Original measurement UID or cleanup is unconfirmed")
    return reply["state"]


def stop(ctx: ExecContext, run: dict, *, local_cleanup: bool) -> None:
    """Do not treat the writer's exit as evidence of a remote Job's teardown."""
    if not _store.stop_flag_present(ctx.run_dir):
        raise ValueError("Missing durable measurement STOP")
    op = _original_operation(ctx, run)
    if op["state"] == "cancelled":
        return
    terminal = "cancelled"
    if op["provider"] == "pinned_local_verifier":
        if not local_cleanup:
            raise ValueError("Local verifier cleanup is unconfirmed")
    else:
        terminal = _stop_remote(ctx, run, op)
    external_ops.record_measurement_stop(ctx.state, op, terminal)


def charge_recovery(
    ctx: ExecContext,
    entry: dict,
    started: float,
    *,
    resumed: bool,
    excluded_wait: float = 0.0,
) -> None:
    """Checkpoint active recovery verification separately from external provider wait time."""
    now = measure_tick(ctx.clock)
    excluded = max(0.0, excluded_wait)
    active_delta = max(0.0, now - started - excluded)
    if active_delta <= 0 and excluded <= 0:
        return
    with _store.state_lock(ctx.run_dir):
        _, run = _store.load_run_state(ctx.state, ctx.run_dir.name)
        if (run.get("pending_measurement") or {}).get("attempt_id") != entry["agent_run_id"]:
            return
        if excluded > 0:
            run["external_wait_seconds"] = round(float(run.get("external_wait_seconds") or 0.0) + excluded, 4)
        if active_delta > 0:
            prior = run.get("pending_window_seconds", 0.0)
            # A first reservation made during recovery already debited the live window through reserve().
            seconds = (
                prior + active_delta
                if resumed
                else max(prior, max(0.0, now - run["sprint_window"]["started"] - excluded))
            )
            run["pending_window_seconds"] = seconds
            profiles.charge_writer_window(run, seconds, close=False)
        _store.save_run_state(ctx.run_dir, run)


def recover_inputs(
    ctx: ExecContext,
    run: dict,
    ticket: DispatchTicket,
    request: dict,
    stop_requested: Callable[[], bool],
    *,
    wait_intervals: list[tuple[float, float]] | None = None,
    wait_observer: WaitObserver | None = None,
) -> dict:
    """Recover a remote handle by the original operation key. Never issue a second submit."""
    pending = run["pending_measurement"]
    if pending["attempt_id"] != ticket.agent_run_id or pending["provider"] == "pinned_local_verifier":
        run_id_q = shlex.quote(str(run.get("run_id") or "RUN_ID"))
        if pending["provider"] == "pinned_local_verifier":
            raise ValueError(
                "Uncertain measurement requires reconciliation of its original attempt. "
                f"Inspect run state with `ergora session next {run_id_q} --json` (inspection only) "
                f"and check the original local attempt {pending['attempt_id']!r} and verifier cleanup records "
                "(reconcile before retrying; never auto-resend)."
            )
        raise ValueError(
            "Uncertain measurement requires reconciliation of its original attempt. "
            f"Inspect the external job queue for operation_key {pending['op_id']!r} and inspect run state "
            f"with `ergora session next {run_id_q} --json` (inspection only; reconcile before retrying, never auto-resend)."
        )
    contract = decode_record(blobs.get_blob(ctx.state, pending["contract_ref"]))
    grant = active_contract(run)
    due = run.get("remeasurement_due")
    allow_baseline = bool(
        isinstance(due, dict)
        and contract.get("candidate_commit") == due.get("candidate_commit")
        and ("measurement_roles" in grant or "require_cold_final" in grant)
        and confirmation.resolve_measurement_role(due["configuration_ref"], grant.get("measurement_roles")) == "final"
    )
    expected_comparator = _measurement_history.expected_measurement_comparator(
        run,
        role=trial_custody.contract_measurement_role(contract),
        candidate_commit=contract["candidate_commit"],
        round_start_head=ticket.round_start_head,
        allow_baseline=allow_baseline,
    )
    if (contract["contract_sha256"] != canonical_sha256(grant)
            or contract["comparator_commit"] != expected_comparator or request != {
                key: contract[key] for key in ("candidate_commit", "configuration_ref", "purpose")
            }):
        raise ValueError("Recovered measurement differs from the original writer request")
    _check_pin(run, contract)
    return _readback(
        ctx,
        _original_operation(ctx, run, wait_intervals=wait_intervals, wait_observer=wait_observer),
        contract,
        stop_requested,
        wait_intervals=wait_intervals,
        wait_observer=wait_observer,
    )


def _authenticated_confirmed_cleanup(
    ctx: ExecContext,
    run: dict,
    pending: dict,
) -> tuple[dict, dict, dict, str | None] | None:
    """Return (op, contract, observed, summary_ref) iff remote readback explicitly confirmed cleanup."""
    op = external_ops.operation_for_attempt(ctx.state, run["run_id"], pending["attempt_id"])
    if op is None:
        return None
    verified = ctx.state.read_query(
        lambda db: external_ops.verified_cleanup_readback(ctx.state, db, op, pending=pending)
    )
    if verified is None:
        return None
    contract, observed, summary_ref = verified
    return op, contract, observed, summary_ref


def has_pending_measurement(ctx: ExecContext, run_id: str, attempt_id: str) -> bool:
    """Return True when run_id holds a pending_measurement for attempt_id, failing closed on read errors."""
    try:
        _, run = _store.load_run_projection(ctx.state, run_id)
    except (OSError, ValueError):
        return True
    pending = run.get("pending_measurement")
    return isinstance(pending, dict) and pending.get("attempt_id") == attempt_id


def has_confirmed_cleanup(ctx: ExecContext, run_id: str, attempt_id: str) -> bool:
    """Check whether a pending remote measurement for this attempt already has cleanup_confirmed=True."""
    try:
        _, run = _store.load_run_projection(ctx.state, run_id)
    except (OSError, ValueError):
        return False
    pending = run.get("pending_measurement")
    if not isinstance(pending, dict) or pending.get("attempt_id") != attempt_id:
        return False
    return _authenticated_confirmed_cleanup(ctx, run, pending) is not None


def close_terminated(ctx: ExecContext, run: dict, capture_status: str, changes: list[tuple[str, dict]]) -> bool:
    """Settle a pending remote measurement whose host capture terminated after cleanup_confirmed=True."""
    if capture_status not in ("timed_out", "failed", "cancelled"):
        return False
    pending = run.get("pending_measurement")
    if not isinstance(pending, dict):
        return False
    verified = _authenticated_confirmed_cleanup(ctx, run, pending)
    if verified is None:
        return False
    op, contract, observed, summary_ref = verified
    digest = op["result_document"]["measurement_ref"]
    terminated = {
        **pending,
        "measurement_ref": digest,
        "status": observed["status"],
        "cleanup_confirmed": True,
        "capture_status": capture_status,
        "round": contract["round"],
        "ordinal": contract["ordinal"],
        "candidate_commit": contract["candidate_commit"],
        "comparator_commit": contract["comparator_commit"],
        "configuration_ref": contract["configuration_ref"],
        "contract_sha256": contract["contract_sha256"],
        "purpose": contract["purpose"],
        **({"host_summary_ref": summary_ref} if summary_ref is not None else {}),
    }
    node = run["node_states"].get(op["leaf_path"])
    if (
        isinstance(node, dict)
        and isinstance(node.get("workspace_round"), dict)
        and node["workspace_round"].get("round") == run["round"]
    ):
        node["workspace_round"]["interrupted_head"] = contract["candidate_commit"]
    _measurement_history.retain_terminated_attempt(ctx.state, run, op["leaf_path"])
    run.setdefault("terminated_measurements", []).append(terminated)
    run.pop("pending_measurement")
    run.pop("active_external_submission_warning", None)
    changes.append(("measurement_terminated", terminated))
    _store.save_run_state_with_tx(
        ctx.run_dir,
        run,
        lambda db: external_ops.terminate_measurement_tx(
            db, pending, terminal_state=capture_status, digest=digest, result=terminated,
        ),
        changes=changes,
        on_event=ctx.on_event,
    )
    return True


def close(ctx: ExecContext, run: dict, receipt: dict, changes: list[tuple[str, dict]]) -> None:
    """Close one original shot together with its leaf result and the new ledger projection."""
    pending = run["pending_measurement"]
    check = receipt.get("acceptance_check") or {}
    command = run["admission"]["acceptance_command"]
    if (receipt["agent_run_id"] != pending["attempt_id"] or check.get("op_id") != pending["op_id"]
            or not acceptance.producer_acceptance_passed(receipt, command, "Trial measurement")
            or not sha256(check.get("measurement_ref"))):
        raise ValueError(f"Unverified measurement: {check.get('reason', 'missing receipt')}")
    contract = decode_record(blobs.get_blob(ctx.state, pending["contract_ref"]))
    grant = active_contract(run)
    due = run.get("remeasurement_due")
    allow_baseline = bool(
        isinstance(due, dict)
        and contract.get("candidate_commit") == due.get("candidate_commit")
        and ("measurement_roles" in grant or "require_cold_final" in grant)
        and confirmation.resolve_measurement_role(due["configuration_ref"], grant.get("measurement_roles")) == "final"
    )
    expected_comparator = _measurement_history.expected_measurement_comparator(
        run,
        role=trial_custody.contract_measurement_role(contract),
        candidate_commit=contract["candidate_commit"],
        round_start_head=receipt["round_start_head"],
        allow_baseline=allow_baseline,
    )
    if (contract["contract_sha256"] != canonical_sha256(grant)
            or contract["candidate_commit"] != receipt["round_end_head"]
            or contract["comparator_commit"] != expected_comparator):
        raise ValueError("Measurement differs from the original contract or capture")
    _check_pin(run, contract)
    observed, bound = _measurement_history.authenticate(ctx.state, contract, check["measurement_ref"])
    if observed.get("cleanup_confirmed") is not True:
        raise ValueError("Unconfirmed measurement teardown")
    if check["verifier_inputs"]["contract"] != canonical_sha256(
        bound if observed["producer_kind"] == "host_collector_verified" else contract
    ):
        raise ValueError("Verifier did not receive the reserved contract")
    summary_ref = None
    if observed["producer_kind"] == "host_collector_verified":
        op = external_ops.operation_for_attempt(ctx.state, run["run_id"], pending["attempt_id"])
        witness = (op or {}).get("result_document") or {}
        if witness.get("kind") != "measurement_observed" or witness.get("measurement_ref") != check["measurement_ref"]:
            raise ValueError("Missing original measurement readback")
        summary_ref = witness.get("host_summary_ref")
    summary = external_ops.read_host_summary(ctx.state, summary_ref) if summary_ref is not None else None
    manifest = evidence.measurement_manifest(ctx.run_dir, receipt, contract, check["measurement_ref"], host_summary=summary)
    digest = blobs.put_blob(ctx.state, canonical_json_bytes(manifest), "application/json")
    shot = _measurement_history.index_entry(contract, pending, observed, bound, receipt["artifact_sha256"], digest,
                                            host_summary_ref=summary_ref)
    for witness in trial_custody.contradictory_controls(observed, bound).values():
        blobs.put_blob(ctx.state, canonical_json_bytes(witness), "application/json")
    run.setdefault("trial_measurements", []).append(shot)
    run.pop("pending_measurement")
    if (
        not isinstance(due, dict)
        or (
            shot["candidate_commit"] == due.get("candidate_commit")
            and shot["configuration_ref"] == due.get("configuration_ref")
            and shot["purpose"] == "milestone"
        )
    ):
        run.pop("remeasurement_due", None)
    changes.append(("measurement_settled", shot))
    _measurement_history.update_cohort(ctx.state, run, contract, changes)
    _store.save_run_state_with_tx(
        ctx.run_dir, run, lambda db: external_ops.settle_measurement_tx(db, pending, shot["measurement_ref"], shot),
        changes=changes, on_event=ctx.on_event,
    )

def referenced_check(ctx: ExecContext, ticket: DispatchTicket, fields: dict) -> dict | None:
    """A later milestone or challenge may cite a matching terminal trial without another submission."""
    request = fields.get("measure_request")
    salvage = fields.get("salvageable_candidate")
    if request is None:
        if not isinstance(salvage, dict) or not isinstance(fields.get("assumption_challenge"), dict):
            return None
    elif not isinstance(request, dict) or request.get("purpose") != "milestone":
        return None
    _, run = _store.load_run_state(ctx.state, ticket.run_id)
    if run.get("remeasurement_due"):
        return None
    grant = active_contract(run)
    role_map = grant.get("measurement_roles")
    requested_role: str | None = None
    if request is not None:
        config_ref = request.get("configuration_ref")
        if not isinstance(config_ref, str) or not config_ref.strip():
            return None
        try:
            requested_role = confirmation.resolve_measurement_role(config_ref, role_map)
        except ValueError:
            return None
        if not confirmation.role_allows_milestone_reuse(
            requested_role, requested_role=requested_role, remeasurement_due=False,
        ):
            return None
    grant_digest = canonical_sha256(grant)
    for shot in reversed(run.get("trial_measurements", ())):
        if shot["contract_sha256"] != grant_digest:
            continue
        source_role = shot.get("measurement_role")
        if source_role is None:
            try:
                source_role = confirmation.resolve_measurement_role(shot["configuration_ref"], role_map)
            except ValueError:
                continue
        if not confirmation.role_allows_milestone_reuse(
            source_role, requested_role=requested_role, remeasurement_due=False,
        ):
            continue
        if request is not None:
            if request != {"candidate_commit": shot["candidate_commit"], "configuration_ref": shot["configuration_ref"],
                           "purpose": "milestone"}:
                continue
        elif (salvage != {"measurement_ref": shot["measurement_ref"]} or not shot.get("control_refs")
              or shot["candidate_commit"] != identity.git_head(Path(run["config"]["workspace_dir"]))):
            continue
        if shot["status"] not in ("measured", "numerical_rejected", "oom"):
            continue
        _check_pin(run, shot)
        receipt, _ = seal.load_verified_round_capture(
            ctx.run_dir, instance=ticket.leaf["path"], agent_run_id=shot["attempt_id"],
            expected_round=run["round"], expected_start_head=ticket.round_start_head,
            expected_artifact_sha256=shot["artifact_sha256"],
        )
        check = receipt["acceptance_check"]
        if check.get("measurement_ref") != shot["measurement_ref"]:
            raise ValueError("Cited trial differs from its original capture")
        return {**check, "reused_attempt": shot["attempt_id"]}
    return None
