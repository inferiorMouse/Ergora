"""Read-only Temporal History verification and projection for Campaigns."""

from datetime import timedelta
from typing import Any

from temporalio.api.enums.v1 import ContinueAsNewInitiator, EventType, TimeoutType
from temporalio.client import WorkflowExecutionStatus
from temporalio.converter import WorkflowSerializationContext

from ergora.graph.acceptance_projection import acceptance_projection, require_claim_receipt
from ergora.graph.decision_receipts import require_acceptance_receipt
from ergora.graph.frozen_plan import (
    check_receipt,
    require_check_receipt,
    require_rollover_receipt,
    restore_rollover,
    rollover_checkpoint,
    validate_rollover_command,
)
from ergora.graph.receipt_fields import (
    ATTEMPT_MEMO,
    CHECK_WAKE_SOURCES,
    FIXED_CHECK_RECOVERY_ACTIVITY,
    OPENING_MEMO,
    READBACK_ALREADY_ADMITTED,
    RECIPIENT_ACTIVITY,
    SCREEN_OWNER_NOTICE_ACTIVITY,
    SCREEN_OWNER_NOTICE_SIGNAL,
    WORKFLOW_TYPE,
    assignment_task,
    readback_activity,
    readback_task,
    recipient_delivery_attempts,
    recipient_task,
    require_screen_owner_notice,
    rollover_task,
    safe_id,
    screen_owner_notice_activity_id,
    screen_owner_notice_task,
    training_assignment_task,
    training_readback_task,
    uuid_text,
)
from ergora.graph.wake_evidence import (
    assignment_intent,
    check_wake_source,
    readback_followup_activity,
    readback_followup_id,
    readback_followup_result,
    readback_grant,
    readback_id,
    readback_proof,
    readback_reference,
    readback_reports_terminal,
    readback_result,
    receipt_recovery_activity,
    same_check_observation,
    wake_intent,
)
from ergora.storage.assets import canonical_sha256 as identity

RPC_SECONDS = 10
RPC_TIMEOUT = timedelta(seconds=RPC_SECONDS)
STOP_UPDATE = 'ergora_campaign_stop'
CHECK_UPDATE = 'ergora_campaign_observe_check'
ROLLOVER_UPDATE = 'ergora_campaign_rollover'
ACCEPTANCE_UPDATE = 'ergora_campaign_record_acceptance'
CLAIM_UPDATE = 'ergora_campaign_claim_successor'


def memo(opening, attempt):
    return {OPENING_MEMO: identity(opening), ATTEMPT_MEMO: identity(attempt)}


async def _update_outcome(converter, command, outcome, require_receipt):
    if not outcome.HasField('success'):
        return None
    value = await converter.decode(outcome.success.payloads)
    if len(value) != 1:
        raise ValueError('Original campaign Update has an invalid result')
    return require_receipt(command['intent'], command['attempt'], value[0])


async def read_acceptance_history(
    client,
    handle,
    opening,
    start_attempt_sha256,
    *,
    observed_receipts=None,
    verified_resource_releases=None,
    stop_requested=False,
    expired=False,
    authority_revoked=False,
):
    """Cold-read all accepted and completed acceptance and claim Updates directly from pinned History."""
    converter = client.data_converter.with_context(WorkflowSerializationContext(client.namespace, handle.id))
    entries: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []
    async for event in handle.fetch_history_events(rpc_timeout=RPC_TIMEOUT):
        if event.HasField('workflow_execution_update_accepted_event_attributes'):
            selected = event.workflow_execution_update_accepted_event_attributes
            request = selected.accepted_request
            update_name = request.input.name
            if update_name not in (ACCEPTANCE_UPDATE, CLAIM_UPDATE):
                continue
            update_id = selected.protocol_instance_id
            values = await converter.decode(request.input.args.payloads)
            if (event.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED
                    or event.event_id <= 0 or update_id in entries
                    or request.meta.update_id != update_id or len(values) != 1 or not isinstance(values[0], dict)):
                raise ValueError('Campaign original History has a changed or duplicate acceptance Update')
            command = values[0]
            if not isinstance(command.get('attempt'), dict) or command['attempt'].get('update_id') != update_id:
                raise ValueError('Campaign original History acceptance Update does not bind its Update ID')
            entries[update_id] = {
                'kind': 'claim' if update_name == CLAIM_UPDATE else 'acceptance',
                'command': command,
                'accepted_event_id': event.event_id,
            }
            ordered_ids.append(update_id)
        elif event.HasField('workflow_execution_update_completed_event_attributes'):
            completed = event.workflow_execution_update_completed_event_attributes
            entry = entries.get(completed.meta.update_id)
            if entry is None:
                continue
            accepted_id = entry['accepted_event_id']
            if (event.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED
                    or not 0 < accepted_id < event.event_id or completed.accepted_event_id != accepted_id
                    or 'completed_event_id' in entry):
                raise ValueError('Campaign acceptance completion does not bind its original accepted Update')
            entry['completed_event_id'] = event.event_id
            validator = require_claim_receipt if entry['kind'] == 'claim' else require_acceptance_receipt
            entry['receipt'] = await _update_outcome(converter, entry['command'], completed.outcome, validator)
            entry['failed'] = completed.outcome.HasField('failure')
    updates: dict[str, dict[str, Any]] = {}
    acceptance_cmds: list[dict[str, Any]] = []
    claim_cmds: list[dict[str, Any]] = []
    for update_id in ordered_ids:
        entry = entries[update_id]
        if entry.get('receipt') is not None:
            updates[update_id] = {
                'kind': entry['kind'],
                'accepted_event_id': entry['accepted_event_id'],
                'completed_event_id': entry['completed_event_id'],
                'receipt': entry['receipt'],
                'status': 'verified',
            }
            if entry['kind'] == 'claim':
                claim_cmds.append(entry['command'])
            else:
                acceptance_cmds.append(entry['command'])
        elif entry.get('failed'):
            updates[update_id] = {
                'kind': entry['kind'],
                'command_sha256': identity(entry['command']),
                'accepted_event_id': entry['accepted_event_id'],
                'completed_event_id': entry['completed_event_id'],
                'receipt': None,
                'status': 'failed',
            }
    projection = acceptance_projection(
        opening,
        start_attempt_sha256,
        handle.run_id,
        acceptance_cmds,
        claim_commands=claim_cmds,
        observed_receipts=observed_receipts,
        verified_resource_releases=verified_resource_releases,
        stop_requested=stop_requested,
        expired=expired,
        authority_revoked=authority_revoked,
        state_source='history',
    )
    return updates, acceptance_cmds, projection


class FollowupHistoryConflict(ValueError):
    """A contradictory follow-up after verification of the original terminal."""

    def __init__(self, error, original_terminal):
        super().__init__(str(error))
        self.verified_original_terminal = original_terminal


class WakeHistoryConflict(ValueError):
    """A contradictory wake after verification of its independent read evidence."""

    def __init__(self, error, verified_before_wake, assignment=None):
        super().__init__(str(error))
        self.verified_before_wake = verified_before_wake
        self.assignment = assignment


async def read_task_history(client, handle, opening, commands, *, start_attempt=None, check_pending_wake=False):
    """Read saved task Updates and the opted-in Activity from one pinned History."""
    entries = {}
    for command in commands:
        entry = _update_entry(handle, command)
        update_id = command['attempt']['update_id']
        if update_id in entries:
            raise ValueError('Saved campaign task attempts share an original Update ID')
        entries[update_id] = entry
    task = readback_task(opening)
    timer_wait = next((command for command in commands if task is not None
                       and command['intent']['task_id'] == task['task_id']
                       and command['intent']['operation'] == 'wait_check'), None)
    training = training_readback_task(task)
    fixed_receipt = receipt_recovery_activity(task) == FIXED_CHECK_RECOVERY_ACTIVITY
    terminal_evidence = readback_reports_terminal(task)
    waiting = check_receipt(timer_wait) if timer_wait is not None else None
    wait_entry = entries[timer_wait['attempt']['update_id']] if timer_wait is not None else None
    grant = readback_grant(opening, handle.run_id, task, waiting) if training or waiting is not None else None
    activity_id = readback_id(grant) if grant is not None else None
    recovery_id = (readback_followup_id(task, grant)
                   if grant is not None and readback_followup_activity(task) is not None else None)
    recovery_events = []
    recovery_ids = set()
    recovery_cancel_requests = []
    activity_events = []
    cancel_requests = []
    schedule_ids = set()
    wake_events = []
    assignment_events = []
    recipient_schedules = {}
    recipient = recipient_task(opening)
    assigned = assignment_task(opening) is not None
    training_assignment = training_assignment_task(opening) is not None
    first_event = None
    screen_signal = None
    screen_checks = []
    converter = client.data_converter.with_context(WorkflowSerializationContext(client.namespace, handle.id))
    async for event in handle.fetch_history_events(rpc_timeout=RPC_TIMEOUT):
        if training_assignment and first_event is None:
            first_event = event
        await _read_update_event(converter, event, entries, CHECK_UPDATE, require_check_receipt)
        if screen_signal is None and screen_owner_notice_task(task):
            screen_signal = await _screen_notice_signal(converter, opening, handle.run_id, task, event)
        if (screen_signal is not None and len(screen_checks) < 4
                and ((event.HasField('activity_task_scheduled_event_attributes')
                      and event.activity_task_scheduled_event_attributes.activity_id == screen_owner_notice_activity_id(screen_signal[1]))
                     or (screen_checks and (
                         (event.HasField('activity_task_started_event_attributes')
                          and event.activity_task_started_event_attributes.scheduled_event_id == screen_checks[0].event_id)
                         or (event.HasField('activity_task_completed_event_attributes')
                             and event.activity_task_completed_event_attributes.scheduled_event_id == screen_checks[0].event_id))))):
            screen_checks.append(event)
        if recipient is not None:
            _collect_recipient_event(event, assigned, wake_events, assignment_events, recipient_schedules)
        if check_pending_wake and _wake_is_closing(event, wake_events):
            check_pending_wake = False
        if recovery_id is not None and len(recovery_events) < 4:
            if (event.HasField('activity_task_scheduled_event_attributes')
                    and event.activity_task_scheduled_event_attributes.activity_id == recovery_id):
                recovery_ids.add(event.event_id)
                recovery_events.append(event)
            else:
                for kind in ('started', 'completed', 'timed_out', 'failed', 'canceled'):
                    field = f'activity_task_{kind}_event_attributes'
                    if event.HasField(field) and getattr(event, field).scheduled_event_id in recovery_ids:
                        recovery_events.append(event)
                        break
        if terminal_evidence and event.HasField('activity_task_cancel_requested_event_attributes'):
            cancelled_schedule_id = event.activity_task_cancel_requested_event_attributes.scheduled_event_id
            if cancelled_schedule_id in recovery_ids and len(recovery_cancel_requests) < 2:
                recovery_cancel_requests.append(event)
            if cancelled_schedule_id in schedule_ids:
                if len(cancel_requests) < 2:
                    cancel_requests.append(event)
                continue
        # Keep one original Activity and a sentinel event to detect duplicates.
        if activity_id is None or len(activity_events) == 4:
            continue
        if event.HasField('activity_task_scheduled_event_attributes'):
            if event.activity_task_scheduled_event_attributes.activity_id == activity_id:
                schedule_ids.add(event.event_id)
                activity_events.append(event)
        elif ((event.HasField('activity_task_started_event_attributes')
              and event.activity_task_started_event_attributes.scheduled_event_id in schedule_ids)
              or (event.HasField('activity_task_completed_event_attributes')
              and event.activity_task_completed_event_attributes.scheduled_event_id in schedule_ids)
              or ((terminal_evidence or recovery_id is not None) and event.HasField('activity_task_timed_out_event_attributes')
              and event.activity_task_timed_out_event_attributes.scheduled_event_id in schedule_ids)
              or (terminal_evidence and event.HasField('activity_task_failed_event_attributes')
              and event.activity_task_failed_event_attributes.scheduled_event_id in schedule_ids)
              or (terminal_evidence and event.HasField('activity_task_canceled_event_attributes')
              and event.activity_task_canceled_event_attributes.scheduled_event_id in schedule_ids)):
            activity_events.append(event)
    updates = {}
    for update_id, entry in entries.items():
        if entry.get('receipt') is not None or entry.get('failed'):
            updates[update_id] = {'accepted_event_id': entry['accepted_event_id'],
                                  'completed_event_id': entry['completed_event_id'],
                                  'receipt': entry['receipt'],
                                  'status': 'failed' if entry.get('failed') else 'verified'}
    completion = readback_terminal = followup_terminal = None
    acted_on_notice = None
    screen_notice_selected = screen_owner_notice_task(task)
    if screen_notice_selected and activity_events:
        if grant is None:
            raise RuntimeError("Screen owner notice activity requires a workflow grant")
        schedule = activity_events[0]
        schedule_ns = _history_timestamp_ns(schedule)
        if schedule_ns is None or schedule_ns >= grant['deadline_at'] * 1_000_000_000:
            raise ValueError('Campaign screen read schedule does not fit its original deadline')
        values = await converter.decode(schedule.activity_task_scheduled_event_attributes.input.payloads)
        if len(values) == 2:
            if screen_signal is None or values[1] != screen_signal[1]:
                raise ValueError('Campaign early screen read lacks its exact original owner Signal')
            await _require_screen_notice_check(converter, opening, screen_signal, screen_checks, schedule, grant['due_at'])
            acted_on_notice = screen_signal[1]
        elif schedule_ns < grant['due_at'] * 1_000_000_000:
            raise ValueError('Campaign read before its fallback due time lacks the original owner Signal')
    verified_wait = wait_entry is not None and wait_entry.get('receipt') is not None
    if fixed_receipt and (activity_events or recovery_events):
        if not verified_wait or wait_entry is None:
            raise ValueError('Campaign fixed-check recovery lacks its verified original waiting Update')
        if not activity_events or wait_entry['completed_event_id'] >= activity_events[0].event_id:
            raise ValueError('Campaign fixed-check recovery requires the original wait to precede its read schedule')
    if training or verified_wait:
        schedule_scope = {'notice': acted_on_notice} if acted_on_notice is not None else {}
        completion, readback_terminal = await _readback_history(
            converter, activity_events, opening, task, grant, activity_id, cancel_requests, **schedule_scope)
    if recovery_events:
        if completion is not None:
            raise ValueError('Campaign receipt recovery conflicts with an original Activity completion')
        if fixed_receipt and readback_terminal is None:
            raise ValueError('Campaign fixed-check recovery lacks its verified original heartbeat timeout')
        try:
            completion, followup_terminal = await _readback_followup_history(
                converter, activity_events, recovery_events, opening, task, grant, activity_id,
                include_terminal=terminal_evidence, cancel_requests=recovery_cancel_requests)
        except ValueError as error:
            if readback_terminal is None:
                raise
            raise FollowupHistoryConflict(error, readback_terminal) from error
    if screen_notice_selected and completion is not None:
        if acted_on_notice is None:
            completion['original_trigger'] = {'kind': 'due_time'}
        else:
            if completion['reap_record_sha256'] != acted_on_notice['reap_record_sha256']:
                error = ValueError('Campaign screen decision History differs from its notified original reap')
                if readback_terminal is not None:
                    raise FollowupHistoryConflict(error, readback_terminal) from error
                raise error
            if screen_signal is None:
                raise RuntimeError("Verified screen owner notice requires a screen signal event")
            completion['original_trigger'] = {'kind': 'screen_owner_notice', 'signal_event_id': screen_signal[0].event_id,
                                              'check_completed_event_id': screen_checks[-1].event_id}
    for update_id, entry in entries.items():
        event = entry.get('completed_event')
        if event is None or not entry['failed']:
            continue
        failure = event.workflow_execution_update_completed_event_attributes.outcome.failure
        kind = failure.application_failure_info
        if kind.type != READBACK_ALREADY_ADMITTED or not kind.non_retryable:
            continue
        late = check_receipt(entry['command'])
        waiting = entries[timer_wait['attempt']['update_id']].get('receipt') if timer_wait is not None else None
        source = check_wake_source(task, waiting, late) if task is not None else {}
        if (completion is None or completion.get('recovery_history', completion)['completed_event_id'] >= entry['completed_event_id']
                or not same_check_observation(completion, source)):
            raise ValueError('Campaign readback refusal lacks its earlier identical guarded result')
        updates[update_id]['reason'] = READBACK_ALREADY_ADMITTED
    assignment = None
    if assignment_events:
        try:
            if training_assignment:
                if (start_attempt is None or first_event is None or handle.id != opening['workflow_id']
                        or client.namespace != opening['scheduler']['namespace']):
                    raise ValueError('Campaign independent task History lacks its saved original training wait and Start')
                await _verify_start_event(converter, first_event, opening, handle.run_id, memo(opening, start_attempt))
                ready = first_event
                receipt = None
                ancestry = {'training_wait_started_event_id': first_event.event_id}
            else:
                if wait_entry is None or wait_entry.get('receipt') is None:
                    raise ValueError('Campaign independent task History lacks its verified original waiting Update')
                ready = wait_entry['completed_event']
                receipt = wait_entry['receipt']
                ancestry = {'waiting_accepted_event_id': wait_entry['accepted_event_id'],
                            'waiting_completed_event_id': wait_entry['completed_event_id']}
            intent = assignment_intent(opening, handle.run_id, receipt)
            assignment = await _read_recipient_history(converter, assignment_events, opening, intent, ready)
            assignment.update(ancestry)
        except ValueError as error:
            assignment = {'status': 'contradictory', 'error': str(error)}
    wake = None
    if wake_events:
        try:
            scheduled = wake_events[0].activity_task_scheduled_event_attributes
            values = await converter.decode(scheduled.input.payloads)
            if len(values) != 1 or not isinstance(values[0], dict) or not isinstance(values[0].get('source'), dict):
                raise ValueError('Campaign recipient History has an invalid original source')
            claimed = values[0]['source']
            update_wake = claimed.get('kind') in CHECK_WAKE_SOURCES
            if update_wake:
                if (not isinstance(claimed.get('update_id'), str)
                        or (wait_entry is not None and not verified_wait) or recipient is None):
                    raise ValueError('Campaign recipient History lacks its original wait and terminal Update')
                terminal = entries.get(claimed['update_id'], {})
                source = check_wake_source(recipient, wait_entry['receipt'] if verified_wait and wait_entry is not None else None,
                                           terminal.get('receipt'))
                ready = terminal['completed_event']
                if verified_wait and wait_entry is not None and wait_entry['completed_event_id'] >= ready.event_id:
                    raise ValueError('Campaign recipient terminal Update preceded its original wait')
                if source['kind'] == 'owner_update':
                    timestamp = _history_timestamp_ns(ready)
                    if (recipient.get('wake_on_owner_notice') is not True or timestamp is None
                            or timestamp >= recipient['readback']['deadline_at'] * 1_000_000_000):
                        raise ValueError('Campaign owner notice lacks its original read window')
            else:
                if completion is None:
                    raise ValueError('Campaign recipient History lacks its original passing readback')
                # The original wake intent binds the receipt fields saved at dispatch.
                source = {'status': 'available', **{key: value for key, value in completion.items()
                          if key not in ('task_id', 'scheduled_event_id', 'completed_event_id', 'timing',
                                         'recovery_history', 'original_trigger')}}
                recovery_history = completion.get('recovery_history')
                if recovery_history is None:
                    ready = next(event for event in activity_events if event.event_id == completion['completed_event_id'])
                else:
                    ready = next(event for event in recovery_events if event.event_id == recovery_history['completed_event_id'])
            intent = wake_intent(opening, handle.run_id, recipient, source)
            wake = await _read_recipient_history(converter, wake_events, opening, intent, ready,
                                                 check_pending=check_pending_wake)
            if not update_wake:
                if completion is None:
                    raise RuntimeError("Non-update wake evidence requires a completion record")
                if fixed_receipt and 'recovery_history' in completion:
                    if wait_entry is None:
                        raise RuntimeError("Recovery history fixed receipt requires a wait entry")
                    wake.update(waiting_accepted_event_id=wait_entry['accepted_event_id'],
                                waiting_completed_event_id=wait_entry['completed_event_id'])
                completion['recipient'] = wake
        except ValueError as error:
            raise WakeHistoryConflict(error, (updates, completion, readback_terminal, followup_terminal),
                                      assignment) from error
    return updates, completion, wake, readback_terminal, followup_terminal, assignment


async def _screen_notice_signal(converter, opening, run_id, task, event):
    if not event.HasField('workflow_execution_signaled_event_attributes'):
        return None
    signal = event.workflow_execution_signaled_event_attributes
    timestamp = _history_timestamp_ns(event)
    if (signal.signal_name != SCREEN_OWNER_NOTICE_SIGNAL or event.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED
            or timestamp is None or timestamp >= task['readback']['due_at'] * 1_000_000_000):
        return None
    try:
        notice, = await converter.decode(signal.input.payloads)
    except (KeyError, ValueError, TypeError):
        return None
    try:
        return event, require_screen_owner_notice(opening, run_id, task, notice)
    except ValueError:
        return None


async def _require_screen_notice_check(converter, opening, signal, checks, reader, due_at):
    error = 'Campaign early screen read lacks its verified original local owner notice'
    if len(checks) != 3:
        raise ValueError(error)
    scheduled, started, completed = checks
    start = started.activity_task_started_event_attributes
    completion = completed.activity_task_completed_event_attributes
    declaration = scheduled.activity_task_scheduled_event_attributes
    signal_event, notice = signal
    if (not scheduled.HasField('activity_task_scheduled_event_attributes')
            or not started.HasField('activity_task_started_event_attributes')
            or not completed.HasField('activity_task_completed_event_attributes')
            or scheduled.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
            or started.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
            or completed.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
            or not 0 < signal_event.event_id < scheduled.event_id < started.event_id < completed.event_id < reader.event_id
            or declaration.activity_type.name != SCREEN_OWNER_NOTICE_ACTIVITY
            or declaration.task_queue.name != opening['task_queue'] or declaration.retry_policy.maximum_attempts != 1
            or start.scheduled_event_id != scheduled.event_id or start.attempt != 1
            or completion.scheduled_event_id != scheduled.event_id or completion.started_event_id != started.event_id
            or await converter.decode(declaration.input.payloads) != [notice]):
        raise ValueError(error)
    timestamps = [_history_timestamp_ns(event) for event in (signal_event, scheduled, started, completed, reader)]
    # Temporal may record the read schedule after due even when the check finished before it.
    if any(value is None for value in timestamps):
        raise ValueError(error)
    ordered = [value for value in timestamps if value is not None]
    if ordered != sorted(ordered) or ordered[-2] >= due_at * 1_000_000_000:
        raise ValueError(error)
    accepted = await converter.decode(completion.result.payloads)
    if len(accepted) != 1 or accepted[0] is not True:
        raise ValueError(error)


def _wake_is_closing(event, wake_events):
    if event.event_type in (
            EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CANCEL_REQUESTED, EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CANCELED,
            EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED, EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW,
            EventType.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED, EventType.EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED,
            EventType.EVENT_TYPE_WORKFLOW_EXECUTION_TIMED_OUT):
        return True
    if (event.HasField('workflow_execution_update_accepted_event_attributes')
            and event.workflow_execution_update_accepted_event_attributes.accepted_request.input.name == STOP_UPDATE):
        return True
    if wake_events and event.HasField('activity_task_cancel_requested_event_attributes'):
        return event.activity_task_cancel_requested_event_attributes.scheduled_event_id == wake_events[0].event_id
    if len(wake_events) == 2 and wake_events[1].HasField('activity_task_started_event_attributes'):
        # A terminal with this exact start but a mismatched schedule also defeats the observation.
        for kind in ('completed', 'failed', 'timed_out', 'canceled'):
            field = f'activity_task_{kind}_event_attributes'
            if event.HasField(field) and getattr(event, field).started_event_id == wake_events[1].event_id:
                return True
    return False


def _collect_recipient_event(event, assigned, wake_events, assignment_events, schedules):
    if event.HasField('activity_task_scheduled_event_attributes'):
        scheduled = event.activity_task_scheduled_event_attributes
        if assigned and scheduled.activity_id.startswith('codex-assignment:'):
            events = assignment_events
        elif scheduled.activity_type.name == RECIPIENT_ACTIVITY:
            events = wake_events
        else:
            return
        if len(events) < 4:
            schedules[event.event_id] = events
            events.append(event)
        return
    for kind in ('started', 'completed', 'failed', 'timed_out', 'canceled'):
        field = f'activity_task_{kind}_event_attributes'
        if event.HasField(field):
            events = schedules.get(getattr(event, field).scheduled_event_id)
            if events is not None and len(events) < 4:
                events.append(event)
            return


def _history_timestamp_ns(event):
    if not event.HasField('event_time'):
        return None
    seconds, nanos = event.event_time.seconds, event.event_time.nanos
    # Protobuf Timestamp covers years 0001 through 9999 with nonnegative nanos.
    if not (-62_135_596_800 <= seconds <= 253_402_300_799 and 0 <= nanos < 1_000_000_000):
        return None
    return seconds * 1_000_000_000 + nanos


def _history_timing(events, pairs):
    observed = {}
    stamps = {}
    for name, event in events.items():
        stamp = _history_timestamp_ns(event)
        if stamp is None:
            continue
        stamps[name] = stamp
        seconds, nanos = divmod(stamp, 1_000_000_000)
        observed[name] = {'event_id': event.event_id, 'seconds': seconds, 'nanos': nanos}
    intervals = {}
    for before, after in pairs:
        start, end = stamps.get(before), stamps.get(after)
        intervals[f'{before}_to_{after}'] = (
            end - start if start is not None and end is not None and end >= start else None)
    return {'clock': 'temporal_history', 'events': observed, 'intervals_ns': intervals}


async def _read_recipient_history(converter, events, opening, intent, readback_completed, *, check_pending=False):
    event = events[0]
    scheduled = event.activity_task_scheduled_event_attributes
    values = await converter.decode(scheduled.input.payloads)
    maximum_attempts = recipient_delivery_attempts(opening, intent)
    if (len(events) > 3 or event.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
            or not 0 < readback_completed.event_id < event.event_id
            or scheduled.activity_id != intent['wake_id'] or scheduled.activity_type.name != RECIPIENT_ACTIVITY
            or scheduled.task_queue.name != opening['task_queue'] or scheduled.retry_policy.maximum_attempts != maximum_attempts
            or values != [intent]):
        raise ValueError('Campaign recipient History differs from the exact original wake intent')
    result = {'intent': intent, 'status': 'scheduled', 'scheduled_event_id': event.event_id}
    timing_events = {'ready': readback_completed, 'scheduled': event}
    start_id = None
    terminals = []
    for following in events[1:]:
        if following.HasField('activity_task_started_event_attributes'):
            started = following.activity_task_started_event_attributes
            if (start_id is not None or following.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
                    or following.event_id <= event.event_id or started.scheduled_event_id != event.event_id
                    or not 1 <= started.attempt <= maximum_attempts):
                raise ValueError('Campaign recipient History has a different original attempt')
            start_id = following.event_id
            result.update(status='unknown', started_event_id=start_id)
            timing_events['worker_started'] = following
            continue
        if following.HasField('activity_task_completed_event_attributes'):
            done = following.activity_task_completed_event_attributes
            if (start_id is None or following.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
                    or following.event_id <= start_id or done.scheduled_event_id != event.event_id
                    or done.started_event_id != start_id):
                raise ValueError('Campaign recipient completion lacks its original start')
            replies = await converter.decode(done.result.payloads)
            if (len(replies) != 1 or not isinstance(replies[0], dict)
                    or replies[0].get('status') not in ('observed', 'blocked', 'unknown')):
                raise ValueError('Campaign original recipient completion has an invalid outcome')
            result.update(status=replies[0]['status'], completed_event_id=following.event_id, outcome=replies[0])
        elif following.HasField('activity_task_scheduled_event_attributes'):
            raise ValueError('Campaign recipient History scheduled a second delivery')
        else:
            result['status'] = 'unknown'
        terminals.append((following, start_id))
    if len(terminals) == 1:
        terminal, original_start_id = terminals[0]
        if original_start_id == start_id and terminal.event_id > (start_id or event.event_id):
            for kind in ('completed', 'failed', 'timed_out', 'canceled'):
                field = f'activity_task_{kind}_event_attributes'
                if terminal.HasField(field):
                    attributes = getattr(terminal, field)
                    if (terminal.event_type == EventType.Value('EVENT_TYPE_ACTIVITY_TASK_' + kind.upper())
                            and attributes.scheduled_event_id == event.event_id
                            and attributes.started_event_id == (start_id or 0)
                            and (kind != 'failed' or start_id is not None)):
                        result['completed_event_id'] = terminal.event_id
                        if kind != 'completed':
                            result['terminal_status'] = 'cancelled' if kind == 'canceled' else kind
                        timing_events['delivery_terminal'] = terminal
                    break
    result['timing'] = _history_timing(timing_events, (
        ('ready', 'scheduled'), ('scheduled', 'worker_started'), ('worker_started', 'delivery_terminal')))
    if check_pending and not terminals:
        result['_verified_pending_activity'] = True
    return result


def _readback_terminal(task, grant, activity_id, ancestry, event, kind, attributes, cancel_requests):
    scheduled = ancestry['scheduled']
    started = ancestry.get('worker_started')
    scheduled_id, started_id = scheduled.event_id, started.event_id if started is not None else None
    if (scheduled.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
            or (started is not None and started.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED)
            or event.event_type != EventType.Value('EVENT_TYPE_ACTIVITY_TASK_' + kind.upper())):
        raise ValueError('Campaign readback History event type differs from its Activity attributes')
    if (scheduled_id <= 0 or event.event_id <= (started_id or scheduled_id)
            or attributes.started_event_id != (started_id or 0) or (kind == 'failed' and started_id is None)):
        raise ValueError('Campaign readback terminal event does not bind its original Activity attempt')
    result = {'status': 'cancelled' if kind == 'canceled' else kind, 'run_id': grant['run_id'],
              'task_id': task['task_id'], 'activity_id': activity_id, **readback_reference(grant),
              'scheduled_event_id': scheduled_id, 'started_event_id': started_id, 'terminal_event_id': event.event_id}
    if kind == 'failed' and attributes.failure.HasField('application_failure_info'):
        application = attributes.failure.application_failure_info
        result['cause'] = {'kind': 'application', 'non_retryable': application.non_retryable}
        if safe_id(application.type):
            result['cause']['type'] = application.type
    elif kind == 'timed_out':
        timeout = attributes.failure.timeout_failure_info.timeout_type
        if ((started_id is None and timeout not in (TimeoutType.TIMEOUT_TYPE_SCHEDULE_TO_CLOSE,
                                                    TimeoutType.TIMEOUT_TYPE_SCHEDULE_TO_START))
                or (started_id is not None and timeout == TimeoutType.TIMEOUT_TYPE_SCHEDULE_TO_START)):
            raise ValueError('Campaign readback timeout contradicts its original Activity start')
        if timeout in (TimeoutType.TIMEOUT_TYPE_START_TO_CLOSE, TimeoutType.TIMEOUT_TYPE_SCHEDULE_TO_CLOSE,
                       TimeoutType.TIMEOUT_TYPE_SCHEDULE_TO_START, TimeoutType.TIMEOUT_TYPE_HEARTBEAT):
            result['cause'] = {'kind': 'timeout', 'type': TimeoutType.Name(timeout).removeprefix('TIMEOUT_TYPE_')}
    elif kind == 'canceled':
        if len(cancel_requests) != 1:
            raise ValueError('Campaign readback cancellation lacks one original Activity cancel request')
        cancel_requested, = cancel_requests
        if (cancel_requested.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_CANCEL_REQUESTED
                or not scheduled_id < cancel_requested.event_id < event.event_id
                or attributes.latest_cancel_requested_event_id != cancel_requested.event_id
                or cancel_requested.activity_task_cancel_requested_event_attributes.scheduled_event_id != scheduled_id):
            raise ValueError('Campaign readback cancellation lacks its original Activity cancel request')
        result['cancel_requested_event_id'] = cancel_requested.event_id
    return result


async def _readback_history(converter, events, opening, task, grant, activity_id, cancel_requests, *, notice=None):
    scheduled_id = started_id = completed = None
    terminal = None
    terminal_evidence = readback_reports_terminal(task)
    timing_events = {}
    for event in events:
        if event.HasField('activity_task_scheduled_event_attributes'):
            scheduled = event.activity_task_scheduled_event_attributes
            values = await converter.decode(scheduled.input.payloads)
            expected = [grant] if notice is None else [grant, notice]
            if (scheduled_id is not None or event.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
                    or event.event_id <= 0 or scheduled.activity_type.name != readback_activity(task)
                    or scheduled.task_queue.name != opening['task_queue'] or scheduled.retry_policy.maximum_attempts != 1
                    or identity(values) != identity(expected)):
                raise ValueError('Campaign readback Activity differs from its original grant')
            scheduled_id = event.event_id
            timing_events['scheduled'] = event
        elif event.HasField('activity_task_started_event_attributes'):
            started = event.activity_task_started_event_attributes
            if started.scheduled_event_id == scheduled_id:
                if (started_id is not None or started.attempt != 1
                        or event.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
                        or event.event_id <= scheduled_id):
                    raise ValueError('Campaign readback differs from its original Activity attempt')
                started_id = event.event_id
                timing_events['worker_started'] = event
        elif event.HasField('activity_task_completed_event_attributes'):
            result_event = event.activity_task_completed_event_attributes
            if result_event.scheduled_event_id == scheduled_id:
                if (completed is not None or started_id is None
                        or event.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
                        or event.event_id <= started_id or result_event.started_event_id != started_id):
                    raise ValueError('Campaign readback completion does not bind its original Activity attempt')
                completed = event
        elif terminal_evidence:
            for kind in ('failed', 'timed_out', 'canceled'):
                field = f'activity_task_{kind}_event_attributes'
                if event.HasField(field):
                    attributes = getattr(event, field)
                    if attributes.scheduled_event_id == scheduled_id:
                        if terminal is not None:
                            raise ValueError('Campaign readback History has multiple original terminal events')
                        terminal = _readback_terminal(
                            task, grant, activity_id, timing_events, event, kind, attributes, cancel_requests)
                    break
    if terminal is not None:
        if completed is not None or terminal['started_event_id'] != started_id:
            raise ValueError('Campaign readback History has conflicting original Activity events')
        return None, terminal
    if completed is None:
        return None, None
    completion_ns = _history_timestamp_ns(completed)
    if completion_ns is not None and completion_ns >= grant['deadline_at'] * 1_000_000_000:
        raise ValueError('Campaign readback completion reached its original cutoff')
    values = await converter.decode(completed.activity_task_completed_event_attributes.result.payloads)
    if len(values) != 1 or not isinstance(values[0], dict):
        raise ValueError('Campaign original readback Activity has an invalid result')
    result = values[0]
    try:
        evidence, job = readback_result(opening, task, activity_id, result)
    except (KeyError, TypeError) as error:
        raise ValueError('Campaign original readback Activity has an invalid result') from error
    if job is None or job['status'] != 'succeeded':
        return None, None
    timing_events['completed'] = completed
    timing = _history_timing(timing_events, (('scheduled', 'worker_started'), ('worker_started', 'completed')))
    return {'task_id': task['task_id'], 'activity_id': activity_id, **readback_reference(grant),
            'scheduled_event_id': scheduled_id, 'completed_event_id': completed.event_id,
            **readback_proof(evidence, job, result), **({'timing': timing} if timing['events'] else {})}, None


async def _readback_followup_history(converter, original, events, opening, task, grant, activity_id, *,
                                     include_terminal, cancel_requests=()):
    if len(original) != 3 or not 1 <= len(events) <= 3:
        raise ValueError('Campaign receipt recovery requires one original timed-out Activity')
    original_schedule, original_start, timeout = original
    original_started = original_start.activity_task_started_event_attributes
    failed = timeout.activity_task_timed_out_event_attributes
    if (not original_schedule.HasField('activity_task_scheduled_event_attributes')
            or not original_start.HasField('activity_task_started_event_attributes')
            or not timeout.HasField('activity_task_timed_out_event_attributes')
            or original_schedule.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
            or original_start.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
            or timeout.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT
            or not 0 < original_schedule.event_id < original_start.event_id < timeout.event_id
            or original_started.scheduled_event_id != original_schedule.event_id or original_started.attempt != 1
            or failed.scheduled_event_id != original_schedule.event_id or failed.started_event_id != original_start.event_id
            or failed.failure.timeout_failure_info.timeout_type != TimeoutType.TIMEOUT_TYPE_HEARTBEAT):
        raise ValueError('Campaign receipt recovery lacks an exact original heartbeat timeout')
    sequence, *subsequent = events
    scheduled = sequence.activity_task_scheduled_event_attributes
    if (not sequence.HasField('activity_task_scheduled_event_attributes')
            or sequence.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
            or sequence.event_id <= timeout.event_id or scheduled.activity_type.name != readback_followup_activity(task)
            or scheduled.task_queue.name != opening['task_queue'] or scheduled.retry_policy.maximum_attempts != 1
            or scheduled.activity_id != readback_followup_id(task, grant)
            or identity(await converter.decode(scheduled.input.payloads)) != identity([grant])):
        raise ValueError('Campaign receipt recovery differs from the authorized original read')
    if not include_terminal and (len(events) < 3 or not events[-1].HasField('activity_task_completed_event_attributes')):
        return None, None
    start = None
    if subsequent and subsequent[0].HasField('activity_task_started_event_attributes'):
        start = subsequent.pop(0)
        started = start.activity_task_started_event_attributes
        if (start.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED or start.event_id <= sequence.event_id
                or started.scheduled_event_id != sequence.event_id or started.attempt != 1):
            raise ValueError('Campaign receipt recovery completion differs from its original attempt or cutoff')
    if not subsequent:
        return None, None
    if len(subsequent) != 1:
        raise ValueError('Campaign follow-up History has conflicting original Activity events')
    finished, = subsequent
    if not finished.HasField('activity_task_completed_event_attributes'):
        for kind in ('failed', 'timed_out', 'canceled'):
            field = f'activity_task_{kind}_event_attributes'
            if finished.HasField(field):
                attrs = getattr(finished, field)
                if attrs.scheduled_event_id != sequence.event_id:
                    break
                ancestry = {'scheduled': sequence, 'worker_started': start}
                terminal = _readback_terminal(
                    task, grant, scheduled.activity_id, ancestry, finished, kind, attrs, cancel_requests)
                return None, {**terminal, 'activity_type': scheduled.activity_type.name,
                              'original_timeout_event_id': timeout.event_id}
        raise ValueError('Campaign follow-up History has conflicting original Activity events')
    terminal = finished.activity_task_completed_event_attributes
    completion_ns = _history_timestamp_ns(finished)
    if (start is None or finished.event_type != EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
            or finished.event_id <= start.event_id
            or terminal.scheduled_event_id != sequence.event_id or terminal.started_event_id != start.event_id
            or completion_ns is None or completion_ns >= grant['deadline_at'] * 1_000_000_000):
        raise ValueError('Campaign receipt recovery completion differs from its original attempt or cutoff')
    replies = await converter.decode(terminal.result.payloads)
    if len(replies) != 1:
        raise ValueError('Campaign receipt recovery has an invalid original result')
    try:
        recovery, result, result_activity_id = readback_followup_result(task, grant, replies[0])
        evidence, job = readback_result(opening, task, result_activity_id, result)
    except (KeyError, TypeError) as error:
        raise ValueError('Campaign receipt recovery has an invalid original result') from error
    if job is None or job['status'] != 'succeeded':
        raise ValueError('Campaign receipt recovery requires a passing original result')
    return {'task_id': task['task_id'], 'activity_id': activity_id, **readback_reference(grant),
            'scheduled_event_id': original_schedule.event_id, **readback_proof(evidence, job, result), **recovery,
            'recovery_history': {'original_timeout_event_id': timeout.event_id, 'scheduled_event_id': sequence.event_id,
                                 'started_event_id': start.event_id, 'completed_event_id': finished.event_id}}, None


def _update_entry(handle, command):
    intent = command['intent']
    if handle.id != intent['workflow_id'] or handle.run_id != intent['run_id']:
        raise ValueError('Campaign Update readback cannot follow another run')
    return {'command': command}


async def _read_update_event(converter, event, entries, update_name, require_receipt):
    if event.HasField('workflow_execution_update_accepted_event_attributes'):
        selected = event.workflow_execution_update_accepted_event_attributes
        entry = entries.get(selected.protocol_instance_id)
        if entry is not None:
            request = selected.accepted_request
            if (event.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED or event.event_id <= 0
                    or 'accepted_event_id' in entry or request.meta.update_id != selected.protocol_instance_id
                    or request.input.name != update_name
                    or identity(await converter.decode(request.input.args.payloads)) != identity([entry['command']])):
                raise ValueError('Campaign original History has a changed or duplicate Update')
            entry['accepted_event_id'] = event.event_id
    elif event.HasField('workflow_execution_update_completed_event_attributes'):
        completed = event.workflow_execution_update_completed_event_attributes
        entry = entries.get(completed.meta.update_id)
        if entry is not None:
            accepted_id = entry.get('accepted_event_id')
            if (event.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED
                    or accepted_id is None or not 0 < accepted_id < event.event_id
                    or completed.accepted_event_id != accepted_id or 'completed_event_id' in entry):
                raise ValueError('Campaign completion does not bind its original accepted Update')
            entry['completed_event_id'] = event.event_id
            entry['completed_event'] = event
            entry['receipt'] = await _update_outcome(converter, entry['command'], completed.outcome, require_receipt)
            entry['failed'] = completed.outcome.HasField('failure')


async def _read_update(client, handle, command, update_name, require_receipt):
    """Read the exact accepted and completed Update pair in the pinned original History."""
    entry = _update_entry(handle, command)
    entries = {command['attempt']['update_id']: entry}
    converter = client.data_converter.with_context(WorkflowSerializationContext(client.namespace, handle.id))
    async for event in handle.fetch_history_events(rpc_timeout=RPC_TIMEOUT):
        await _read_update_event(converter, event, entries, update_name, require_receipt)
        if 'completed_event_id' in entry:
            return entry['receipt']
    return None


async def _verify_start_event(converter, event, opening, run_id, expected_memo):
    if (event.event_id != 1 or event.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED
            or not event.HasField('workflow_execution_started_event_attributes')):
        raise ValueError('Campaign original start History is missing its first event')
    started = event.workflow_execution_started_event_attributes
    if (started.workflow_type.name != WORKFLOW_TYPE or started.task_queue.name != opening['task_queue']
            or started.first_execution_run_id != run_id or started.original_execution_run_id != run_id
            or started.continued_execution_run_id or started.initiator != 0 or started.attempt != 1):
        raise ValueError('Campaign History type, queue or first start differs')
    if set(started.memo.fields) != set(expected_memo):
        raise ValueError('Campaign History does not have its original dispatch memo')
    for key, digest in expected_memo.items():
        if await converter.decode([started.memo.fields[key]], [str]) != [digest]:
            raise ValueError('Campaign History dispatch memo differs')
    values = await converter.decode(started.input.payloads)
    if len(values) != 1 or not isinstance(values[0], dict) or identity(values[0]) != identity(opening):
        raise ValueError('Campaign History complete plan input differs')


async def original(client, opening, attempt, run_id):
    """Verify the first start event on a pinned run, without following resets or successors."""
    if client.namespace != opening['scheduler']['namespace']:
        raise ValueError('Temporal client does not use the original campaign namespace')
    handle = client.get_workflow_handle(opening['workflow_id'], run_id=run_id)
    description = await handle.describe(rpc_timeout=RPC_TIMEOUT)
    first = description.raw_description.workflow_execution_info.first_run_id
    if first != description.run_id or (run_id is not None and description.run_id != run_id):
        raise ValueError('Campaign observation did not select its original first run')
    run_id = description.run_id
    handle = client.get_workflow_handle(opening['workflow_id'], run_id=run_id)
    expected_memo = memo(opening, attempt)
    if description.id != opening['workflow_id'] or await description.memo() != expected_memo:
        raise ValueError('Campaign workflow ID or original dispatch memo differs')
    async for event in handle.fetch_history_events(page_size=1, rpc_timeout=RPC_TIMEOUT):
        await _verify_start_event(client.data_converter, event, opening, run_id, expected_memo)
        return handle, description
    raise ValueError('Campaign original start History is missing its first event')


async def current(client, files, opening, attempt, first_run_id):
    handle, description = await original(client, opening, attempt, first_run_id)
    task = rollover_task(opening)
    if task is None or description.status != WorkflowExecutionStatus.CONTINUED_AS_NEW:
        return handle, description, None
    command = files.load_rollover(opening, attempt, handle.run_id)
    waiting = files.load_check(opening, attempt, handle.run_id, task, waiting=True)
    return await rollover_successor(client, handle, opening, attempt, waiting, command)


async def rollover_successor(client, first, opening, attempt, waiting_command, rollover_command):
    if waiting_command is None or rollover_command is None:
        raise ValueError('Campaign predecessor lacks its saved waiting or rollover command')
    start_sha = identity(attempt)
    validate_rollover_command(opening, start_sha, first.run_id, rollover_command)
    converter = client.data_converter.with_context(WorkflowSerializationContext(client.namespace, first.id))
    commands = {CHECK_UPDATE: (waiting_command, require_check_receipt),
                ROLLOVER_UPDATE: (rollover_command, require_rollover_receipt)}
    entries = {name: {command['attempt']['update_id']: _update_entry(first, command)}
               for name, (command, _) in commands.items()}
    last = None
    async for event in first.fetch_history_events(rpc_timeout=RPC_TIMEOUT):
        if event.HasField('workflow_execution_update_accepted_event_attributes'):
            accepted = event.workflow_execution_update_accepted_event_attributes
            name = accepted.accepted_request.input.name
            if name in (CHECK_UPDATE, STOP_UPDATE, ROLLOVER_UPDATE) and (
                    name not in entries or accepted.protocol_instance_id not in entries[name]):
                raise ValueError('Campaign predecessor contains another accepted task or control command')
        for name, (_, require_receipt) in commands.items():
            await _read_update_event(converter, event, entries[name], name, require_receipt)
        last = event
    if (last is None or last.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
            or not last.HasField('workflow_execution_continued_as_new_event_attributes')):
        raise ValueError('Campaign predecessor lacks its native rollover close event')
    waiting, = entries[CHECK_UPDATE].values()
    committed, = entries[ROLLOVER_UPDATE].values()
    if (waiting.get('receipt') is None or committed.get('receipt') is None
            or not waiting['accepted_event_id'] < waiting['completed_event_id'] < committed['accepted_event_id']
            < committed['completed_event_id'] < last.event_id):
        raise ValueError('Campaign rollover lacks its exact ordered predecessor Update decisions')
    close = last.workflow_execution_continued_as_new_event_attributes
    successor_id = close.new_execution_run_id
    if (not uuid_text(successor_id) or successor_id == first.run_id or close.workflow_type.name != WORKFLOW_TYPE
            or close.task_queue.name != opening['task_queue']
            or close.initiator not in (ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_UNSPECIFIED,
                                       ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_WORKFLOW)):
        raise ValueError('Campaign predecessor rollover link differs from its original route')
    checkpoint = rollover_checkpoint(opening, start_sha, first.run_id, waiting['receipt'], rollover_command)
    restore_rollover(opening, start_sha, first.run_id, checkpoint)
    if identity(await converter.decode(close.input.payloads)) != identity([opening, checkpoint]):
        raise ValueError('Campaign predecessor rollover carried a different checkpoint')
    for key, digest in memo(opening, attempt).items():
        if key not in close.memo.fields or await converter.decode([close.memo.fields[key]]) != [digest]:
            raise ValueError('Campaign predecessor rollover dispatch memo differs')
    if set(close.memo.fields) != set(memo(opening, attempt)):
        raise ValueError('Campaign predecessor rollover has unexpected dispatch memo fields')
    current = client.get_workflow_handle(first.id, run_id=successor_id)
    description = await current.describe(rpc_timeout=RPC_TIMEOUT)
    if (description.run_id != successor_id or description.id != first.id
            or description.raw_description.workflow_execution_info.first_run_id != first.run_id
            or description.status == WorkflowExecutionStatus.CONTINUED_AS_NEW):
        raise ValueError('Campaign observation did not select its one original rollover successor')
    first_event = await anext(current.fetch_history_events(page_size=1, rpc_timeout=RPC_TIMEOUT), None)
    if (first_event is None or first_event.event_id != 1
            or first_event.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED
            or not first_event.HasField('workflow_execution_started_event_attributes')):
        raise ValueError('Campaign rollover successor lacks its native start event')
    started = first_event.workflow_execution_started_event_attributes
    if (started.workflow_id != first.id or started.continued_execution_run_id != first.run_id
            or started.first_execution_run_id != first.run_id or started.original_execution_run_id != successor_id
            or started.attempt != 1 or started.initiator != ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_WORKFLOW
            or started.workflow_type.name != WORKFLOW_TYPE or started.task_queue.name != opening['task_queue']
            or started.memo != close.memo or started.input != close.input):
        raise ValueError('Campaign rollover successor start differs from its verified predecessor')
    return current, description, checkpoint
