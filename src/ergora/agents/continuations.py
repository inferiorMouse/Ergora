"""Verify continuation ancestry, recipient reservations and campaign releases."""

import os
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path

import ergora.agents.backends as agent_backends
import ergora.configuration.projects as projects
import ergora.evidence.agent_sources as agent_sources
from ergora.agents import session_records
from ergora.agents.recipient_gate import RecipientBlocked, require_payload_support
from ergora.definitions.bundles import parse_json
from ergora.runtime import process_identity
from ergora.storage.state import State


def continuation_run_id(session_id: str, intent_id: str) -> str:
    agent_sources.session_id(session_id)
    agent_sources.session_id(intent_id, 'Turn intent')
    return uuid.uuid5(uuid.NAMESPACE_URL, 'ergora:native-turn:' + session_id + ':' + intent_id).hex


def prepare_campaign_recipient(state: State, project_id: str, revision: int, declaration: dict) -> dict:
    """Freeze the exact existing native Codex session and Linux executable before Campaign start."""
    session, parent = declaration['session_id'], declaration['parent_run_id']
    session_records._session_prompt(declaration['prompt'], declaration['timeout_seconds'])
    turns = session_records._session_turns(state, project_id, session)
    latest = turns[-1]
    native_id = latest.get('native_session', {}).get('id')
    if (latest['id'] != parent or latest.get('execution_stopped') is not True or not native_id
            or latest.get('status') in ('unknown', 'reserved', 'running')):
        raise ValueError('Campaign recipient must select the original latest stopped native turn')
    context = session_records._read_session_context(state, turns[0])
    adapter = agent_backends.for_binding(context['binding'])
    if session_records._validate_session_authority(state, context)['revision'] != revision:
        raise ValueError('Campaign requires a persistent Codex recipient from the approved project revision')
    if (continuation_receipt(state, project_id, session, parent, declaration['intent_id'])['dispatch'] != 'unrecorded'):
        raise ValueError('Campaign recipient intent already has original native dispatch evidence')
    inference = context['inference']
    payload = adapter.verify_campaign_payload(inference)
    require_payload_support()
    return {'context_digest': turns[0]['context_digest'], 'role': context['role'], 'native_id': native_id,
            'source_executable': inference['executable'], **payload}


@contextmanager
def _existing_campaign_session_lock(state, session_id):
    import fcntl

    path = state.root / 'runs' / (agent_sources.session_id(session_id) + '.session.lock')
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as lock:
        opened = os.fstat(lock.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError('Original Campaign native slot is unavailable')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        selected = path.stat(follow_symlinks=False)
        if (selected.st_dev, selected.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError('Original Campaign native slot changed during observation')
        yield


@contextmanager
def released_campaign_slot(state, project_id, session_id, run_id, binding, *, require_latest=True):
    """Verify an exact stopped turn while holding the available original native slot."""
    with _existing_campaign_session_lock(state, session_id):
        if require_latest:
            turn = session_records._session_turns(state, project_id, session_id)[-1]
            if turn['id'] != run_id:
                raise RecipientBlocked('stale_parent')
        else:
            record = agent_sources.record(state, project_id, run_id)
            if record.get('kind') != 'native-agent-run' or record.get('session', {}).get('id') != session_id:
                raise ValueError('Historical Campaign turn belongs to a different native slot')
            turn, verified = session_records._session_outcome(state, record)
            if not verified:
                raise ValueError('Historical Campaign turn lacks a durable final')
        folder = agent_sources.turn_folder(state, run_id)
        native_id = turn.get('native_session', {}).get('id')
        if native_id is None and turn['session']['parent_run'] is not None:
            # A stopped continuation can have a confirmed no-payload outcome.
            native_id = session_records._session_request(folder, turn)['native_id']
        if (turn.get('execution_stopped') is not True or turn.get('status') == 'unknown'
                or native_id != binding['native_id'] or turn['context_digest'] != binding['context_digest']
                or turn['role'] != binding['role']):
            raise ValueError('Campaign native slot has no matching stopped turn')
        if not require_latest and 'output' in turn:
            _require_campaign_cleanup(state, folder, turn)
        yield {'session_id': session_id, 'run_id': run_id, 'request_sha256': turn['request_sha256'],
               'context_digest': turn['context_digest'], 'native_id': binding['native_id']}


def _require_campaign_cleanup(state, folder, turn):
    owner = _dispatch_packet(folder, 'owner', turn['request_sha256'])
    raw = agent_sources.artifact(state.root / 'runs' / turn['id'], 'process-cleanup.json',
                                  agent_sources.PACKET_BYTES, confirm_durable=True)
    cleanup = parse_json(raw.decode('utf-8'), 'Original Campaign turn cleanup', finite=True, bounded=True)
    payload = turn.get('payload_exec')
    if (owner is None or not isinstance(cleanup, dict) or cleanup.get('kind') != 'supervised-process-cleanup'
            or cleanup.get('owner') != owner.get('identity') or cleanup.get('remaining_children') != []
            or cleanup.get('returncode') != turn.get('returncode')
            or cleanup.get('model_waited') is not (turn.get('returncode') is not None)
            or (payload is not None and cleanup.get('model') != payload['direct_child'])):
        raise ValueError('Historical Campaign turn lacks its original process cleanup')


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


def campaign_recipient_receipt(state, gate):
    selected = gate.declaration
    receipt = continuation_receipt(state, gate.files.project, selected['session_id'], selected['parent_run_id'],
                                   selected['intent_id'])
    run = receipt['run']
    if (receipt['run_id'] != gate.attempt['native_run_id']
            or (run is not None
                and (run['submitted'] != gate.submission() or run['context_digest'] != gate.binding['context_digest']))):
        raise ValueError('Campaign native receipt does not bind the original selected recipient')
    return receipt


class _SessionSlotTimeout(TimeoutError):
    """The selected continuation expired before admission."""


def _continuation_parent(state, project_id, session_id, parent_run_id, ident, submitted, gate, *,
                         revocation_project=None):
    turns = session_records._session_turns(state, project_id, session_id)
    if len(turns) >= session_records._MAX_SESSION_TURNS:
        raise ValueError(f'This session reached its {session_records._MAX_SESSION_TURNS}-turn limit; no new turn was reserved')
    latest = turns[-1]
    root = turns[0]
    context = session_records._read_session_context(state, root)
    context_digest = root['context_digest']
    if gate is not None:
        gate.require_turn_context(context_digest, context['role'])
    revocation = None
    try:
        if revocation_project is None:
            session_records._validate_session_authority(state, context)
        else:
            if gate is None:
                raise RuntimeError("Campaign authority check requires a recipient gate")
            generation = context.get('authority_revision', context['project_revision'])
            if generation != gate.opening['plan']['assignment']['assignee']['generation']:
                raise ValueError('Frozen Campaign expert generation differs from its native context')
            session_records._validate_session_authority(state, context, project=revocation_project)
    except session_records._SessionAuthorityRevoked as error:
        if gate is None:
            raise
        revocation = error
    try:
        agent_sources.turn_folder(state, ident).lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError('Original continuation evidence has no verified reservation; read its continuation receipt')
    if gate is not None and latest['id'] != parent_run_id and revocation is None:
        raise RecipientBlocked('stale_parent')
    if (latest['id'] != parent_run_id or latest.get('status') in ('unknown', 'reserved', 'running')
            or latest.get('execution_stopped') is not True
            or not latest.get('native_session', {}).get('id')):
        raise ValueError('Select the latest stopped turn with its saved native UUID; consumed or unknown parents cannot be dispatched')
    if gate is not None:
        selected = (ident, session_id, context_digest, context['role'], latest['native_session']['id'], submitted)
        if revocation is not None:
            gate.require_turn_identity(*selected)
            raise revocation
        gate.require_turn(state, *selected)
    return latest, len(turns), context, context_digest


def _continuation_submission(parent_run_id, prompt, revision, intent_id, timeout, campaign_recipient):
    submitted = {'parent_run': parent_run_id, 'prompt': prompt, 'expected_revision': revision,
                 'timeout': timeout, 'intent_id': intent_id}
    if campaign_recipient is not None:
        submitted['campaign_recipient'] = campaign_recipient
    return submitted


def campaign_preclaim_revoked(state, gate, selected):
    """Establish a no-effect refusal from the original native slot and frozen submission."""
    from ergora.configuration import registrations

    project_id, session_id = gate.files.project, selected['session_id']
    parent_run_id, intent_id = selected['parent_run_id'], selected['intent_id']
    try:
        with _existing_campaign_session_lock(state, session_id):
            project = state.project(project_id)
            assignee = gate.opening['plan']['assignment']['assignee']
            if (registrations.publication_identity(state.root, project) != gate.opening['registration']
                    or projects.native_authority_revision(project, assignee['role']) <= assignee['generation']):
                return False
            original = continuation_receipt(state, project_id, session_id, parent_run_id, intent_id)
            if original['dispatch'] != 'unrecorded' or original['run_id'] != gate.attempt['native_run_id']:
                return False
            submitted = _continuation_submission(parent_run_id, selected['prompt'], gate.opening['project_revision'],
                                                intent_id, selected['timeout_seconds'], gate.reference)
            _continuation_parent(state, project_id, session_id, parent_run_id, original['run_id'],
                                 submitted, gate, revocation_project=project)
    except session_records._SessionAuthorityRevoked:
        return True
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return False
