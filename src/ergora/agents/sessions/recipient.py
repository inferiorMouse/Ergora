"""Deliver original result and assignment wake intents to their authorized local recipients."""

import asyncio
import time
from contextlib import ExitStack

from temporalio import activity

from ergora.agents.sessions import continuations, session_dispatch, session_records
from ergora.agents.sessions.recipient_gate import (
    RecipientBlocked,
    RecipientGate,
    assignment_claim,
    assignment_refusal,
    assignment_wait,
    attempt_record,
    check_wake_commands,
    require_supported_recipient,
    stopped_receipt,
    verify_wake_intent,
)
from ergora.graph.receipt_fields import (
    ASSIGNMENT_ATTEMPT,
    ASSIGNMENT_REFUSAL,
    CHECK_WAKE_SOURCES,
    RECIPIENT_ACTIVITY,
    assignment_task,
    recipient_delivery_attempts,
    recipient_task,
    require_check_project,
)
from ergora.runtime import budget_clock
from ergora.storage.assets import canonical_sha256 as identity
from ergora.storage.state import State


class CodexRecipient:
    def __init__(self, files, opening, start, run_id, *, read_wake_history, claim_assignment=None):
        self.files, self.opening, self.start, self.run_id = files, opening, start, run_id
        self.read_wake_history = read_wake_history
        self.claim_assignment = claim_assignment

    def _first_slot(self, state, gate, held):
        selected = recipient_task(self.opening)
        if selected is None:
            raise RuntimeError("Campaign opening has no recipient task")
        first = selected['recipient']
        while True:
            gate.require_open()
            try:
                return held.enter_context(continuations.released_campaign_slot(state, self.files.project,
                    first['session_id'], first['parent_run_id'], self.opening['recipient_binding']))
            except BlockingIOError:
                time.sleep(min(.05, max(0.0, gate.remaining())))

    def _next_slot(self, state, result, held):
        claim = self.files._read(ASSIGNMENT_ATTEMPT)
        if claim is None:
            return {'status': 'unclaimed'}
        assigned = RecipientGate(self.files, self.opening, self.start, result, claim)
        native = continuations.campaign_recipient_receipt(state, assigned)
        if native['dispatch'] == 'unrecorded' and assignment_refusal(self.files, claim) is not None:
            return {'status': 'refused', 'attempt_sha256': identity(claim)}
        if not stopped_receipt(native):
            return None
        try:
            return held.enter_context(continuations.released_campaign_slot(state, self.files.project,
                assigned.declaration['session_id'], native['run_id'], assigned.binding, require_latest=False))
        except (BlockingIOError, FileNotFoundError):
            return None

    def _claim(self, state, result, attempt, name, independent, declaration):
        files, opening, start = self.files, self.opening, self.start
        gate = RecipientGate(files, opening, start, result, attempt, sealing=True)
        with ExitStack() as held:
            if independent:
                attempt['slot_release'] = self._first_slot(state, gate, held)
            while True:
                with gate.admission():
                    if files._read(name) is not None:
                        return None, False
                    if independent and files._read('recipient-attempt') is not None:
                        raise RecipientBlocked('assignment_already_resumed')
                    if assignment_task(opening) is not None and not independent:
                        attempt['slot_release'] = self._next_slot(state, result, held)
                    if attempt.get('slot_release') is not None or assignment_task(opening) is None:
                        gate = RecipientGate(files, opening, start, result, attempt)
                        if assignment_task(opening) is not None:
                            try:
                                gate.require_authority(state)
                            except ValueError as error:
                                authority_error = error
                                break
                        files.write(name, attempt, before_publish=gate.require_open)
                        return gate, False
                time.sleep(min(.15, max(0.0, gate.remaining())))
        # Observe the selected native slot only after dropping the claim and prior-slot locks.
        if continuations.campaign_preclaim_revoked(state, gate, declaration):
            return gate, True
        raise authority_error

    def _deliver(self, intent, claim_grant=None):
        files, opening, start, run_id = self.files, self.opening, self.start, self.run_id
        task = recipient_task(opening)
        assigned = assignment_task(opening)
        independent = assigned is not None and intent.get('task_id') == assigned['task_id']
        if independent:
            task = assigned
        require_supported_recipient(opening)
        verify_wake_intent(files, opening, start, run_id, task, intent)
        current, current_start, result = files.load()
        if current != opening or current_start != start:
            raise ValueError('Original Campaign and start attempt changed before recipient delivery')
        if task is None:
            raise RuntimeError("Recipient delivery requires a resolved task")
        recipient = task['recipient']
        state = State(files.home)
        selection = (state, files.project, recipient['session_id'], recipient['parent_run_id'], recipient['intent_id'])
        original = continuations.continuation_receipt(*selection)
        name = ASSIGNMENT_ATTEMPT if independent else 'recipient-attempt'
        prior = files._read(name)
        attempt = None
        gate = None
        if prior is not None:
            gate = RecipientGate(files, opening, start, result, prior)
            if gate.intent != intent or prior['native_run_id'] != original['run_id']:
                raise ValueError('Saved Campaign delivery belongs to a different original wake')
            reserved = continuations.campaign_recipient_receipt(state, gate)
            observed = reserved['dispatch'] not in ('unrecorded', 'incomplete')
            if reserved['dispatch'] != 'unrecorded' or claim_grant is None:
                return {'status': 'observed' if observed else 'unknown', 'native_run_id': original['run_id']}
            refusal = assignment_refusal(files, prior)
            if refusal is not None:
                return {'status': 'blocked', 'native_run_id': original['run_id'], 'reason': refusal['reason']}
            if any(prior.get(key) != value for key, value in claim_grant.items()):
                raise ValueError('Campaign cannot renew the original verified claim or acceptance at native recovery')
            attempt = prior
        elif original['dispatch'] != 'unrecorded':
            return {'status': 'blocked', 'native_run_id': original['run_id'], 'reason': 'original_native_intent_occupied'}
        try:
            if gate is None:
                attempt = attempt_record(intent, original['run_id'])
                if claim_grant is not None:
                    attempt.update(claim_grant)
                    attempt['native_clock'] = budget_clock.authorize(recipient['timeout_seconds'])
                gate, preclaim_revoked = self._claim(state, result, attempt, name, independent, recipient)
                if gate is None:
                    return {'status': 'unknown', 'native_run_id': original['run_id']}
                if preclaim_revoked:
                    raise session_records._SessionAuthorityRevoked('Original Campaign expert permission generation changed')
            else:
                gate.require_open()
                gate.require_authority(state)
            session_dispatch.continue_session(state, files.project, recipient['session_id'], recipient['parent_run_id'],
                                  recipient['prompt'], expected_revision=opening['project_revision'],
                                  intent_id=recipient['intent_id'], timeout=recipient['timeout_seconds'],
                                  wait_for_slot=True, campaign_recipient=gate.reference)
        except (RecipientBlocked, continuations._SessionSlotTimeout, session_records._SessionAuthorityRevoked) as error:
            if continuations.continuation_receipt(*selection)['dispatch'] != 'unrecorded':
                return {'status': 'unknown', 'native_run_id': original['run_id']}
            if isinstance(error, session_records._SessionAuthorityRevoked):
                reason = (gate.blocker() if gate is not None else None) or 'recipient_authority_revoked'
            elif isinstance(error, continuations._SessionSlotTimeout):
                reason = 'session_slot_timeout'
            else:
                reason = str(error)
            if independent and attempt is not None and files._read(ASSIGNMENT_ATTEMPT) == attempt:
                files.write(ASSIGNMENT_REFUSAL, {'attempt_sha256': identity(attempt), 'reason': reason})
            return {'status': 'blocked', 'native_run_id': original['run_id'], 'reason': reason}
        outcome = continuations.campaign_recipient_receipt(state, gate)
        observed = outcome['dispatch'] not in ('unrecorded', 'incomplete')
        return {'status': 'observed' if observed else 'unknown', 'native_run_id': outcome['run_id']}

    async def _deliver_verified(self, intent):
        opening = self.opening
        task = recipient_task(opening)
        assigned = assignment_task(opening)
        independent = assigned is not None and intent.get('task_id') == assigned['task_id']
        update_wake = intent['source'].get('kind') in CHECK_WAKE_SOURCES
        require_supported_recipient(opening)
        fixed_recovery = 'recovery_activity_id' in intent['source']
        if independent:
            commands = (assignment_wait(self.files, opening, self.start, self.run_id),)
            wake = await self.read_wake_history(commands, independent=True)
            if wake is None or wake.get('intent') != intent:
                raise ValueError('Campaign independent task lacks its verified original waiting Update and schedule')
        elif update_wake or fixed_recovery:
            if update_wake:
                commands = check_wake_commands(self.files, opening, self.start, self.run_id, task)
            else:
                waiting = self.files.load_check(opening, self.start, self.run_id, task, waiting=True)
                if waiting is None:
                    raise ValueError('Campaign fixed-check recovery delivery lacks its protected waiting attempt')
                commands = (waiting,)
            wake = await self.read_wake_history(commands)
            if wake is None or wake['intent'] != intent:
                raise ValueError('Campaign check delivery lacks its verified original Update and schedule' if update_wake
                                 else 'Campaign recipient delivery lacks its verified original result and schedule')
            if fixed_recovery:
                accepted, completed, scheduled = (wake.get(key) for key in (
                    'waiting_accepted_event_id', 'waiting_completed_event_id', 'scheduled_event_id'))
                if (not all(type(event_id) is int for event_id in (accepted, completed, scheduled))
                        or not 0 < accepted < completed < scheduled):
                    raise ValueError('Campaign fixed-check recovery delivery lacks its verified original waiting Update')
        if assigned is None or not independent or 'successor' not in assigned:
            return await asyncio.to_thread(self._deliver, intent)
        from ergora.configuration.projects import native_authority_revision

        state = State(self.files.home)
        project = require_check_project(state, opening)
        assignee = opening['plan']['assignment']['assignee']
        if native_authority_revision(project, assignee['role']) != assignee['generation']:
            raise ValueError('Original Campaign expert permission generation changed')
        declaration = assigned['recipient']
        original = await asyncio.to_thread(
            continuations.continuation_receipt, state, self.files.project, declaration['session_id'],
            declaration['parent_run_id'], declaration['intent_id'])
        if original['dispatch'] != 'unrecorded':
            return await asyncio.to_thread(self._deliver, intent)
        selected = assignment_claim(opening, intent, original['run_id'])
        if selected is None:
            raise RuntimeError("Campaign opening lacks matching assignment claim")
        command_id, claim = selected
        if self.claim_assignment is None:
            raise ValueError('Campaign assignment requires its trusted claim entry')
        claim_result = await self.claim_assignment(claim, command_id=command_id)
        if claim_result['status'] == 'unknown':
            raise TimeoutError('Campaign assignment claim requires original receipt reconciliation')
        if claim_result['status'] != 'claimed':
            return {'status': 'blocked', 'native_run_id': original['run_id'], 'reason': 'successor_already_claimed'}
        return await asyncio.to_thread(self._deliver, intent, {
            'claim_receipt': claim_result['receipt'], 'acceptance_sha256': claim_result['acceptance_sha256'],
        })

    @activity.defn(name=RECIPIENT_ACTIVITY)
    async def deliver(self, intent: dict) -> dict:
        info = activity.info()
        if (not 1 <= info.attempt <= recipient_delivery_attempts(self.opening, intent)
                or info.workflow_id != self.opening['workflow_id'] or info.workflow_run_id != self.run_id
                or info.activity_id != intent.get('wake_id') or not isinstance(intent.get('source'), dict)):
            raise ValueError('Recipient Activity must be the original scheduled delivery attempt')
        # The native subprocess owns execution and STOP after the reservation, even if this Worker exits.
        owner = asyncio.create_task(self._deliver_verified(intent))
        try:
            while not owner.done():
                activity.heartbeat(info.activity_id)
                await asyncio.wait((owner,), timeout=.15)
        except asyncio.CancelledError:
            while not owner.done():
                try:
                    await asyncio.shield(owner)
                except asyncio.CancelledError:
                    continue
            owner.result()
            raise
        return owner.result()
