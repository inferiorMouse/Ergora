"""Correlate task commands with Temporal history and verify their wake lineage."""

from temporalio.converter import WorkflowSerializationContext

from ergora.graph import temporal_activities, temporal_runs
from ergora.graph.frozen_plan import check_receipt, require_check_receipt
from ergora.graph.receipt_fields import (
    CHECK_WAKE_SOURCES,
    FIXED_CHECK_RECOVERY_ACTIVITY,
    READBACK_ALREADY_ADMITTED,
    assignment_task,
    readback_task,
    recipient_task,
    screen_owner_notice_activity_id,
    screen_owner_notice_task,
    training_assignment_task,
    training_readback_task,
)
from ergora.graph.wake_evidence import (
    assignment_intent,
    check_wake_source,
    readback_followup_activity,
    readback_followup_id,
    readback_grant,
    readback_id,
    readback_reports_terminal,
    receipt_recovery_activity,
    same_check_observation,
    wake_intent,
)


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
        entry = temporal_runs._update_entry(handle, command)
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
    async for event in handle.fetch_history_events(rpc_timeout=temporal_runs.RPC_TIMEOUT):
        if training_assignment and first_event is None:
            first_event = event
        await temporal_runs._read_update_event(converter, event, entries, temporal_runs.CHECK_UPDATE, require_check_receipt)
        if screen_signal is None and screen_owner_notice_task(task):
            screen_signal = await temporal_activities._screen_notice_signal(converter, opening, handle.run_id, task, event)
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
            temporal_activities._collect_recipient_event(event, assigned, wake_events, assignment_events, recipient_schedules)
        if check_pending_wake and temporal_activities._wake_is_closing(event, wake_events):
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
        schedule_ns = temporal_activities._history_timestamp_ns(schedule)
        if schedule_ns is None or schedule_ns >= grant['deadline_at'] * 1_000_000_000:
            raise ValueError('Campaign screen read schedule does not fit its original deadline')
        values = await converter.decode(schedule.activity_task_scheduled_event_attributes.input.payloads)
        if len(values) == 2:
            if screen_signal is None or values[1] != screen_signal[1]:
                raise ValueError('Campaign early screen read lacks its exact original owner Signal')
            await temporal_activities._require_screen_notice_check(converter, opening, screen_signal, screen_checks, schedule, grant['due_at'])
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
        completion, readback_terminal = await temporal_activities._readback_history(
            converter, activity_events, opening, task, grant, activity_id, cancel_requests, **schedule_scope)
    if recovery_events:
        if completion is not None:
            raise ValueError('Campaign receipt recovery conflicts with an original Activity completion')
        if fixed_receipt and readback_terminal is None:
            raise ValueError('Campaign fixed-check recovery lacks its verified original heartbeat timeout')
        try:
            completion, followup_terminal = await temporal_activities._readback_followup_history(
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
                await temporal_runs._verify_start_event(converter, first_event, opening, handle.run_id, temporal_runs.memo(opening, start_attempt))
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
            assignment = await temporal_activities._read_recipient_history(converter, assignment_events, opening, intent, ready)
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
                    timestamp = temporal_activities._history_timestamp_ns(ready)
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
            wake = await temporal_activities._read_recipient_history(converter, wake_events, opening, intent, ready,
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
