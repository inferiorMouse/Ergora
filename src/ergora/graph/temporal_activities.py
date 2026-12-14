"""Reconstruct readback, notice and recipient activity evidence from pinned history."""

from temporalio.api.enums.v1 import EventType, TimeoutType

from ergora.graph import temporal_runs
from ergora.graph.receipt_fields import (
    RECIPIENT_ACTIVITY,
    SCREEN_OWNER_NOTICE_ACTIVITY,
    SCREEN_OWNER_NOTICE_SIGNAL,
    readback_activity,
    recipient_delivery_attempts,
    require_screen_owner_notice,
    safe_id,
)
from ergora.graph.wake_evidence import (
    readback_followup_activity,
    readback_followup_id,
    readback_followup_result,
    readback_proof,
    readback_reference,
    readback_reports_terminal,
    readback_result,
)
from ergora.storage.assets import canonical_sha256 as identity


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
            and event.workflow_execution_update_accepted_event_attributes.accepted_request.input.name == temporal_runs.STOP_UPDATE):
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
