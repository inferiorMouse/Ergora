"""Verify original Temporal starts, successor lineage and acceptance updates."""

from datetime import timedelta
from typing import Any

from temporalio.api.enums.v1 import ContinueAsNewInitiator, EventType
from temporalio.client import WorkflowExecutionStatus
from temporalio.converter import WorkflowSerializationContext

from ergora.graph.acceptance_projection import acceptance_projection, require_claim_receipt
from ergora.graph.decision_receipts import require_acceptance_receipt
from ergora.graph.frozen_plan import (
    require_check_receipt,
    require_rollover_receipt,
    restore_rollover,
    rollover_checkpoint,
    validate_rollover_command,
)
from ergora.graph.receipt_fields import (
    ATTEMPT_MEMO,
    OPENING_MEMO,
    WORKFLOW_TYPE,
    rollover_task,
    uuid_text,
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
