"""Verify session continuation ancestry and inspect original dispatch receipts."""

import shlex
import uuid
from pathlib import Path

import ergora.evidence.agent_sources as agent_sources
from ergora.agents.sessions import session_records
from ergora.runtime.process import process_identity
from ergora.storage.state import State


def continuation_run_id(session_id: str, intent_id: str) -> str:
    agent_sources.session_id(session_id)
    agent_sources.session_id(intent_id, 'Turn intent')
    return uuid.uuid5(uuid.NAMESPACE_URL, 'ergora:native-turn:' + session_id + ':' + intent_id).hex


def _dispatch_packet(folder: Path, name: str, request_digest: str) -> dict | None:
    path = folder / name
    try:
        packet = agent_sources.packet(path, confirm_durable=name == 'native-start')
    except FileNotFoundError as error:
        if error.filename == str(path):
            return None
        raise ValueError(f'Continuation {name} receipt is incomplete') from error
    if not isinstance(packet, dict) or packet.get('request_sha256') != request_digest:
        raise ValueError(f'Continuation {name} differs from its original request')
    return packet


def _process_identity(value) -> bool:
    if (not isinstance(value, dict) or value.keys() != {'pid', 'start_ticks', 'boot_id'}
            or type(value['pid']) is not int or value['pid'] <= 0):
        return False
    ticks, boot_id = value.get('start_ticks'), value.get('boot_id')
    return (isinstance(ticks, str) and len(ticks) <= 20 and ticks.isascii() and ticks.isdecimal()
            and isinstance(boot_id, str) and len(boot_id) == 36)


def _matches_continuation(record, receipt):
    session, submitted = record.get('session'), record.get('submitted')
    return (isinstance(session, dict) and isinstance(submitted, dict)
            and session.get('id') == receipt['session_id']
            and session.get('parent_run') == submitted.get('parent_run') == receipt['parent_run_id']
            and submitted.get('intent_id') == receipt['intent_id'])


def _continuation_without_reservation(state, project_id, folder, receipt):
    session_id = receipt['session_id']
    root = agent_sources.find_run(state, project_id, session_id)
    if (root is None or root.get('kind') != 'native-agent-run'
            or root.get('session') != {'id': session_id, 'parent_run': None, 'ordinal': 0}):
        return receipt
    reason = 'Original continuation request evidence is incomplete'
    try:
        request = agent_sources.packet(folder, 'request.json')
    except FileNotFoundError as error:
        if error.filename == str(folder):
            return receipt
    except (OSError, ValueError):
        pass
    else:
        if (not isinstance(request, dict) or request.get('project') != project_id
                or request.get('run_id') != receipt['run_id'] or not _matches_continuation(request, receipt)):
            raise ValueError('Continuation request differs from the selected project, session, parent or intent')
        reason = 'Original continuation request has no verified reservation'
    return dict(receipt, dispatch='incomplete', dispatch_error=reason)


def _payload_timing(request, run, process):
    payload, clock = run.get('payload_exec'), request.get('clock')
    if (not isinstance(payload, dict) or not isinstance(clock, dict)
            or payload.get('status') != 'observed' or payload.get('direct_child') != process
            or clock.get('boot_id') != process['boot_id']):
        return None
    authorized, observed = clock.get('boottime_ns'), payload.get('observed_boottime_ns')
    if type(authorized) is not int or type(observed) is not int or not 0 <= authorized <= observed:
        return None
    return {'clock': 'linux_boottime', 'authorization_to_observed_exec_ns': observed - authorized}


def continuation_receipt(state: State, project_id: str, session_id: str, parent_run_id: str, intent_id: str) -> dict:
    """Observe one continuation and its existing dispatch evidence without sending it."""
    ident = continuation_run_id(session_id, intent_id)
    agent_sources.session_id(parent_run_id, 'Parent run')
    state.project(project_id)
    receipt = {'session_id': session_id, 'parent_run_id': parent_run_id, 'intent_id': intent_id,
               'run_id': ident, 'dispatch': 'unrecorded', 'native_start': {'status': 'unrecorded'}, 'run': None}
    folder = agent_sources.turn_folder(state, ident)
    saved = agent_sources.find_run(state, project_id, ident)
    if saved is None:
        return _continuation_without_reservation(state, project_id, folder, receipt)
    if saved.get('kind') != 'native-agent-run' or not _matches_continuation(saved, receipt):
        raise ValueError('Continuation receipt differs from the selected session, parent or intent')
    request = session_records._session_request(folder, saved)
    try:
        run, final_verified = session_records._session_outcome(state, saved, request=request)
    except (OSError, ValueError) as error:
        run = dict(saved, status='unknown', execution_stopped=False, error='Original outcome unavailable: ' + str(error))
        final_verified = False
    receipt['run'] = run
    # Start, owner and attempt receipts are read in reverse publication order.
    # A racing publication cannot appear to have skipped its predecessor.
    start = None
    try:
        start = _dispatch_packet(folder, 'native-start', saved['request_sha256'])
    except (OSError, ValueError) as error:
        receipt['native_start'] = {'status': 'incomplete', 'error': str(error)}
    evidence = set()
    owner = None
    try:
        for name in ('owner', 'attempt'):
            packet = _dispatch_packet(folder, name, saved['request_sha256'])
            if packet is None:
                continue
            if name == 'owner':
                owner = packet.get('identity')
                if not _process_identity(owner):
                    raise ValueError('Continuation owner receipt lacks its process identity')
            evidence.add(name)
        if 'attempt' not in evidence and ('owner' in evidence or final_verified or saved.get('finished') is not None):
            raise ValueError('Continuation has later evidence but no original attempt')
        # The caller can record a failed supervisor launch before any owner
        # starts. Other finals and a failed native invocation require an owner.
        if ('owner' not in evidence and final_verified
                and (run['status'] != 'failed' or 'output' in run or 'returncode' in run)):
            raise ValueError('Continuation outcome has no original owner receipt')
    except (OSError, ValueError) as error:
        receipt.update(dispatch='incomplete', dispatch_error=str(error))
    else:
        receipt['dispatch'] = 'accepted' if 'owner' in evidence else 'attempted' if evidence else 'reserved'
    if start is not None:
        process = start.get('process')
        binding = {key: start.get(key) for key in ('request_sha256', 'owner', 'process')}
        if (evidence != {'attempt', 'owner'} or start.get('owner') != owner
                or not isinstance(owner, dict) or not isinstance(process, dict) or not _process_identity(process)
                or process['pid'] == owner['pid'] or process['boot_id'] != owner['boot_id']
                or int(process['start_ticks']) < int(owner['start_ticks'])
                or start.get('receipt_sha256') != agent_sources.sha(binding)):
            receipt['native_start'] = {'status': 'incomplete', 'error': 'Native start differs from its original attempt or owner'}
        else:
            try:
                active = process_identity.identity(process['pid']) == process
            except (OSError, ValueError):
                active = False
            if active and final_verified and run['execution_stopped']:
                receipt['native_start'] = {'status': 'incomplete', 'error': 'Live child differs from the original stopped outcome'}
            else:
                receipt['native_start'] = {'status': 'running' if active else 'started', 'process': process}
                if final_verified and run['execution_stopped']:
                    timing = _payload_timing(request, run, process)
                    if timing is not None:
                        receipt['native_start']['payload_timing'] = timing
    elif receipt['native_start']['status'] == 'unrecorded' and run.get('native_start_error'):
        receipt['native_start'] = {'status': 'incomplete', 'error': run['native_start_error']}
    return receipt


class _SessionSlotTimeout(TimeoutError):
    """The selected continuation expired before admission."""


def _verified_recorded_parent(
    state: State,
    project_id: str,
    session_id: str,
    ident: str,
    intent_id: str | None,
    valid_parents: set[str],
) -> str | None:
    if not isinstance(intent_id, str) or not intent_id:
        return None
    folder = agent_sources.turn_folder(state, ident)
    try:
        request = agent_sources.packet(folder, 'request.json')
    except (OSError, ValueError):
        return None
    if not isinstance(request, dict) or request.get('project') != project_id or request.get('run_id') != ident:
        return None
    session, submitted = request.get('session'), request.get('submitted')
    if not isinstance(session, dict) or not isinstance(submitted, dict):
        return None
    parent = session.get('parent_run')
    if (
        session.get('id') != session_id
        or not isinstance(parent, str)
        or parent not in valid_parents
        or submitted.get('parent_run') != parent
        or submitted.get('intent_id') != intent_id
    ):
        return None
    return parent


def _continuation_parent(state, project_id, session_id, parent_run_id, ident, *, intent_id: str | None = None):
    turns = session_records._session_turns(state, project_id, session_id)
    if len(turns) >= session_records._MAX_SESSION_TURNS:
        raise ValueError(f'This session reached its {session_records._MAX_SESSION_TURNS}-turn limit; no new turn was reserved')
    latest = turns[-1]
    root = turns[0]
    valid_parents = {t['id'] for t in turns if isinstance(t, dict) and isinstance(t.get('id'), str) and t['id']}
    context = session_records._read_session_context(state, root)
    context_digest = root['context_digest']
    session_records._validate_session_authority(state, context)
    proj_q = shlex.quote(project_id)
    sess_q = shlex.quote(session_id)
    try:
        agent_sources.turn_folder(state, ident).lstat()
    except FileNotFoundError:
        pass
    else:
        verified_parent = _verified_recorded_parent(state, project_id, session_id, ident, intent_id, valid_parents)
        if verified_parent is not None and isinstance(intent_id, str) and intent_id:
            lookup = (
                f'`ergora workflow plumbing agent session {proj_q} {sess_q}` '
                f'or `ergora workflow plumbing agent continuation-receipt {proj_q} {sess_q} '
                f'--parent {shlex.quote(verified_parent)} --intent {shlex.quote(intent_id)}`'
            )
        else:
            lookup = f'`ergora workflow plumbing agent session {proj_q} {sess_q}`'
        raise ValueError(
            'Original continuation evidence has no verified reservation; read its continuation receipt. '
            f'Look up the session with {lookup}. '
            'Wait for confirmed cleanup before another turn.'
        )
    if (latest['id'] != parent_run_id or latest.get('status') in ('unknown', 'reserved', 'running')
            or latest.get('execution_stopped') is not True
            or not latest.get('native_session', {}).get('id')):
        raise ValueError(
            'Select the latest stopped turn with its saved native UUID; consumed or unknown parents cannot be dispatched. '
            f'Look up the session history with `ergora workflow plumbing agent session {proj_q} {sess_q}`. '
            'Wait for confirmed cleanup before another turn.'
        )
    return latest, len(turns), context, context_digest
