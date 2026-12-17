"""Reserve, launch and stop interactive turns under their original session lock."""

import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, nullcontext
from pathlib import Path

import ergora.agents.backend_adapters.registry as agent_backends
import ergora.configuration.catalog as components
import ergora.configuration.projects as projects
import ergora.evidence.agent_sources as agent_sources
import ergora.improvement.document_corrections as document_corrections
from ergora._paths import IMPORT_ROOT
from ergora.agents.attempts import run_admission, run_records
from ergora.agents.sessions import continuations, session_records
from ergora.agents.sessions.recipient_gate import RecipientGate
from ergora.definitions.bundles import parse_json
from ergora.graph.receipts import CampaignFiles
from ergora.runtime import budget_clock
from ergora.runtime.process import process_identity
from ergora.storage.assets import inventory_tree, publish_directory
from ergora.storage.state import State, file_lock, now


def _start_session(state, project_id, role, prompt, timeout, skill_names, recall, template,
                   intent, revision, codex_config, active_fixed_check=None, *, effort=None):
    try:
        agent_sources.session_id(intent, 'Session intent')
        session_records._session_prompt(prompt, timeout)
        if sys.platform != 'linux':
            raise ValueError('Saved native sessions require Linux/WSL2')
    except ValueError as error:
        raise session_records.SessionRejected(str(error), intent) from error
    ident = uuid.uuid5(uuid.NAMESPACE_URL, 'ergora:native-session:' + project_id + ':' + intent).hex
    submitted = {'role': role, 'prompt': prompt, 'timeout': timeout, 'skills': skill_names or [], 'recall': recall,
                 'template': template, 'expected_revision': revision, 'effort': effort,
                 'codex_config': str(codex_config) if codex_config is not None else None, 'intent_id': intent}
    if active_fixed_check is not None:
        submitted['active_fixed_check'] = active_fixed_check
    existing = agent_sources.find_run(state, project_id, ident)
    if existing is not None:
        if existing['submitted'] != submitted:
            raise ValueError('Session intent was already consumed by a different request')
        return session_records._observe_session_run(state, existing)
    state.root.joinpath('runs').mkdir(exist_ok=True, mode=0o700)
    with file_lock(state.root / 'runs' / (ident + '.session.lock'), blocking=False) as lock:
        if agent_sources.find_run(state, project_id, ident) is not None:
            return _start_session(state, project_id, role, prompt, timeout, skill_names, recall, template, intent,
                                  revision, codex_config, active_fixed_check, effort=effort)
        project = state.project(project_id)
        if revision != project['revision']:
            raise session_records.SessionRejected('Session start requires the current project revision', intent)
        clock = budget_clock.authorize(timeout)
        folder = agent_sources.session_folder(state, ident)
        folder.mkdir(mode=0o700)
        home = folder / 'native-home'
        home.mkdir(mode=0o700)
        staged = Path(tempfile.mkdtemp(prefix='.context-', dir=folder))
        try:
            full_prompt, schema, context, configuration = run_admission._prepare_role(
                state, project_id, role, prompt, timeout, skill_names, recall, template,
                freeze=(staged, folder / 'context'), effort=effort)
            if context['project_revision'] != revision or state.project(project_id)['revision'] != revision:
                raise ValueError('Project changed during session preparation; no native effect was started')
            adapter = agent_backends.for_binding(context['binding'], {'codex': {'config': codex_config, 'role': role}})
            inference = adapter.session_configuration(Path(project['repo']))
            if active_fixed_check is not None:
                from ergora.agents.checks import active_fixed_check as active
                active.command(inference)
            requested = configuration['layers'][role]['binding']
            context['effective_effort'] = components.binding_effort(inference['binding'])
            context.update(binding=inference['binding'], requested_binding=requested, inference=inference,
                           repo=project['repo'], repo_identity=agent_sources.directory_identity(Path(project['repo'])),
                           native_home=str(home), native_home_identity=agent_sources.directory_identity(home), grant=None,
                           sandbox=inference['sandbox'], authority_revision=projects.native_authority_revision(project, role))
            policy = session_records._correction_policy(project, inference['binding'], template)
            if policy is not None:
                context['correction_suggestions'] = policy
            context_file = staged / 'context.json'
            try:
                context_file.write_bytes(agent_sources.encode(context))
                inventory_tree(staged)
            except ValueError:
                if 'correction_suggestions' not in context:
                    raise
                # Optional policy must not reduce the original native material
                # range. Absence is observed as unavailable, never backfilled.
                context.pop('correction_suggestions')
                context_file.write_bytes(agent_sources.encode(context))
                inventory_tree(staged)
            # Verify the whole frozen package before publishing any context.
            digest = inventory_tree(staged)[0]
            for path in staged.rglob('*'):
                if path.is_file():
                    with path.open('rb') as stream:
                        os.fsync(stream.fileno())
            for path in sorted((p for p in staged.rglob('*') if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
                agent_sources.sync_directory_chain(path)
            agent_sources.sync_directory_chain(staged)
            publish_directory(staged, folder / 'context')
            agent_sources.sync_directory_chain(folder / 'context')
            if inventory_tree(folder / 'context')[0] != digest:
                raise ValueError('Session context changed during publication')
        except (OSError, ValueError) as error:
            raise session_records.SessionRejected(str(error), intent) from error
        finally:
            if staged.exists():
                shutil.rmtree(staged)
        # No admission-rejected classification is allowed beyond this point:
        # reservation/attempt failures and lost replies observe the original slot.
        return _reserve_session_turn(state, project_id, ident, None, ident, 0, prompt, timeout, clock,
                                     context, digest, submitted, lock)


def continue_session(state: State, project_id: str, session_id: str, parent_run_id: str, prompt: str, *,
                     expected_revision: int, intent_id: str, timeout: int = 300, wait_for_slot: bool = False,
                     campaign_recipient: dict | None = None) -> dict:
    ident = continuations.continuation_run_id(session_id, intent_id)
    agent_sources.session_id(parent_run_id, 'Parent run')
    session_records._session_prompt(prompt, timeout)
    submitted = continuations._continuation_submission(parent_run_id, prompt, expected_revision, intent_id, timeout,
                                        campaign_recipient)

    def observe_existing():
        existing = agent_sources.find_run(state, project_id, ident)
        if existing is not None:
            if existing['submitted'] != submitted or existing['session']['id'] != session_id:
                raise ValueError('Turn intent was already consumed by a different request')
            return session_records._observe_session_run(state, existing)

    observed = observe_existing()
    if observed is not None:
        return observed
    gate = RecipientGate.load(state.root, project_id, campaign_recipient) if campaign_recipient is not None else None
    clock = None
    if wait_for_slot:
        clock = gate.native_clock if gate is not None and gate.native_clock is not None else budget_clock.authorize(timeout)
        parent = agent_sources.find_run(state, project_id, parent_run_id)
        if parent is None or parent.get('session', {}).get('id') != session_id:
            raise ValueError('Wait requires a recorded parent from the selected session')

    lock_path = state.root / 'runs' / (session_id + '.session.lock')
    with ExitStack() as resources:
        while True:
            if gate is not None:
                gate.require_open()
            try:
                lock = resources.enter_context(file_lock(lock_path, blocking=False))
            except BlockingIOError:
                if clock is None:
                    raise
                remaining = budget_clock.remaining(clock, timeout)
                if gate is not None:
                    remaining = min(remaining, gate.remaining())
                if remaining <= 0:
                    raise continuations._SessionSlotTimeout('Timed out waiting for the original session slot') from None
                time.sleep(min(.1, remaining))
            else:
                break

        observed = observe_existing()
        if observed is not None:
            return observed
        latest, ordinal, context, context_digest = continuations._continuation_parent(
            state, project_id, session_id, parent_run_id, ident, submitted, gate)
        return _reserve_session_turn(state, project_id, session_id, latest, ident, ordinal, prompt, timeout,
                                     clock or budget_clock.authorize(timeout), context, context_digest,
                                     submitted, lock, check_admission_deadline=wait_for_slot, gate=gate)


def _current_original_memories(state: State, project: str, recalled: list[dict]) -> tuple[list[dict], str]:
    import ergora.improvement.memory as memory

    try:
        catalog = memory.catalog(state, project)
        if catalog['project'] != project or not isinstance(catalog['observed_at'], str):
            raise ValueError('Memory catalog differs from the selected project or lacks an observation time')
        valid = {item['record']['id']: item['record'] for item in catalog['records'] if item['validity'] == 'valid'}
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as error:
        raise ValueError('Cannot validate the original memory selection before continuation: ' + str(error)) from error
    return [record for record in recalled if valid.get(record['id']) == record], catalog['observed_at']


def _continuation_suffix(state: State, project: str, context: dict, recalled: list[dict]) -> tuple[str, list[dict]]:
    suffix = context['suffix']
    # The writer adds recall after all Skill bodies and before the optional
    # JSON template block. JSON escapes newlines within both generated blocks.
    skills, heading, material = suffix.rpartition(run_admission._RECALL_HEADING)
    recall, template_heading, template = material.partition(run_admission._TEMPLATE_ROLE_HEADING)
    if not heading or bool(template_heading) != bool(context['template']):
        raise ValueError('Frozen session recall has no complete original material block')
    original = parse_json(recall, 'Frozen session recall', finite=True, bounded=True)
    if (not isinstance(original, dict) or original.keys() != {'project', 'backend', 'observed_at', 'results'}
            or original['project'] != project or original['results'] != recalled):
        raise ValueError('Frozen session recall differs from its original project or selected memory records')

    retained, observed_at = _current_original_memories(state, project, original['results'])
    if retained == recalled:
        return suffix, retained
    current = '\n\nEarlier native turns may contain historical project memories. Use this turn’s recall as current.'
    if retained:
        projected = {**original, 'results': retained, 'validity_observed_at': observed_at}
        current += heading + json.dumps(projected, ensure_ascii=False)
    return skills + current + template_heading + template, retained


def _reserve_session_turn(state, project, root, parent, ident, ordinal, prompt, timeout, clock, context, digest,
                          submitted, lock, *, check_admission_deadline=False, gate=None):
    selected = session_records._validate_session_authority(state, context)
    if type(submitted['expected_revision']) is not int or submitted['expected_revision'] != selected['revision']:
        raise ValueError('Turn requires the current project revision; reload the project and session')
    recalled = context['context']['memories'] if parent is not None else []
    suffix, retained = (_continuation_suffix(state, project, context, recalled) if recalled
                        else (context['suffix'], []))
    full_prompt = prompt + suffix
    if len(full_prompt.encode('utf-8')) > 10_000_000:
        raise ValueError('Complete session prompt exceeds 10 MB; it was not truncated')
    session = {'id': root, 'parent_run': parent['id'] if parent else None, 'ordinal': ordinal}
    original_prompt = full_prompt
    policy = context.get('correction_suggestions')
    if policy and policy['available'] and not projects.correction_suggestions_enabled(selected):
        policy = None
    if gate is not None and policy is not None:
        policy = {**policy, 'available': False, 'reason': 'Campaign authorizes only the frozen native continuation'}
    correction = None
    task = None
    admitted = False

    def require_time():
        if (check_admission_deadline or recalled) and budget_clock.remaining(clock, timeout) <= 0:
            if check_admission_deadline:
                raise continuations._SessionSlotTimeout('Timed out waiting for the original session slot')
            raise session_records.SessionRejected('Original turn expired before memory admission', submitted['intent_id'])

    def admit():
        nonlocal admitted
        # A correction's frozen source can be the first durable write for this intent.
        if admitted:
            return
        require_time()
        if recalled:
            try:
                current, _ = _current_original_memories(state, project, recalled)
            except ValueError as error:
                raise session_records.SessionRejected(str(error), submitted['intent_id']) from error
            if current != retained:
                raise session_records.SessionRejected('Originally selected memory changed before continuation admission',
                                      submitted['intent_id'])
            require_time()
            if gate is not None:
                gate.require_open(native_clock=clock, native_timeout=timeout)
        admitted = True

    if policy is not None:
        correction = {**policy, 'proposal_id': None}
        if policy['available']:
            try:
                task = document_corrections.prepare_native(state, project, ident, session, submitted,
                    selected['revision'], clock, path=policy['target'],
                    before_publish=admit if check_admission_deadline or recalled else None)
                proposed_prompt = full_prompt + '\n\n' + document_corrections.native_prompt(task)
                if len(proposed_prompt.encode('utf-8')) > 10_000_000:
                    raise ValueError('Complete suggestion material cannot fit the original native prompt allowance')
                full_prompt = proposed_prompt
                correction.update(proposal_id=task['proposal_id'], request_sha256=task['request_sha256'])
            except (continuations._SessionSlotTimeout, session_records.SessionRejected, document_corrections.NativePreparationConflict):
                raise
            except (OSError, ValueError, KeyError, TypeError) as error:
                correction.update(available=False, reason=str(error))
                task = None
    request = {'run_id': ident, 'project': project, 'session': session, 'submitted': submitted,
               'context_digest': digest, 'prompt': full_prompt, 'schema': context['schema'],
               'clock': clock, 'timeout': timeout, 'native_id': parent['native_session']['id'] if parent else None}
    if correction is not None:
        request['correction_suggestion'] = correction
    try:
        try:
            encoded_request = agent_sources.encode(request)
        except ValueError:
            if correction is None:
                raise
            request.pop('correction_suggestion')
            request['prompt'] = full_prompt = original_prompt
            task = None
            encoded_request = agent_sources.encode(request)
    except ValueError as error:
        raise session_records.SessionRejected(str(error), submitted['intent_id']) from error
    folder = agent_sources.turn_folder(state, ident)
    with gate.admission(native_clock=clock, native_timeout=timeout) if gate is not None else nullcontext():
        admit()
        run_records._publish_session_packet(folder, {'request.json': encoded_request})
        document = {'id': ident, 'project': project, 'kind': 'native-agent-run', 'role': context['role'],
                    'binding': context['binding'], 'project_revision': selected['revision'],
                    'requested_effort': context['requested_effort'], 'effective_effort': context['effective_effort'],
                    'template': context['template'], 'session': session, 'submitted': submitted,
                    'context_digest': digest, 'request_sha256': hashlib.sha256(encoded_request).hexdigest(),
                    'prompt_sha256': hashlib.sha256(full_prompt.encode()).hexdigest(),
                    'started': now(), 'status': 'reserved', 'formal_execution_authorized': False}
        run_records._store(state, document)
    try:
        if task is not None:
            document_corrections.bind_native(state, project, task['proposal_id'], ident)
        if budget_clock.remaining(clock, timeout) <= 0:
            return session_records._observe_session_run(state, document)
        run_records._publish_session_packet(folder / 'attempt', {'record.json': agent_sources.encode({'request_sha256': document['request_sha256']})})
    except BaseException as error:
        # The attempt packet may be absent or unconfirmed. A final requires its original attempt.
        document.update(status='unknown', error=f'{type(error).__name__}: {error}')
        with run_records._preserve_escaping_error(error, 'Could not store original session reservation fault'):
            run_records._store(state, document)
        raise
    environment = dict(os.environ)
    source = str(IMPORT_ROOT)
    environment['PYTHONPATH'] = source + (os.pathsep + environment['PYTHONPATH'] if environment.get('PYTHONPATH') else '')
    argv = [sys.executable, '-c', 'from ergora.agents.sessions.session_worker import session_main; session_main()',
            str(state.root), ident, str(lock.fileno())]
    try:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 env=environment, pass_fds=(lock.fileno(),), start_new_session=True)
    except OSError as error:
        failed = dict(document, status='failed', error=str(error), execution_stopped=True)
        run_records._store_session_final(state, folder, failed)
        return failed
    notified = False
    while True:
        try:
            child.wait(timeout=.2)
            break
        except subprocess.TimeoutExpired:
            if not notified and budget_clock.remaining(clock, timeout) <= 0:
                try:
                    process_identity.notify_identity(process_identity.identity(child.pid), signal.SIGTERM)
                    notified = True
                except (OSError, ValueError):
                    pass
        except KeyboardInterrupt:
            stop_session(state, project, root, ident, intent_id='caller-interrupted')
    return session_records._observe_session_run(state, document, full_preview=True)


def stop_session(state: State, project_id: str, session_id: str, run_id: str, *, intent_id: str) -> dict:
    agent_sources.session_id(intent_id, 'Stop intent')
    document = agent_sources.record(state, project_id, agent_sources.session_id(run_id))
    if document.get('session', {}).get('id') != agent_sources.session_id(session_id):
        raise ValueError('Stop must select this project and session turn')
    folder = agent_sources.turn_folder(state, run_id)
    stop = {'project': project_id, 'session': session_id, 'run_id': run_id,
            'request_sha256': document['request_sha256'], 'intent_id': intent_id}
    recipient = document['submitted'].get('campaign_recipient')
    if recipient is not None:
        admission = file_lock(CampaignFiles(state.root, project_id, recipient['campaign']).lock, blocking=False)
    elif 'active_fixed_check' in document['submitted']:
        admission = file_lock(folder / 'active-send.lock', blocking=False)
    else:
        admission = nullcontext()
    with admission:
        if (folder / 'stop').exists():
            if agent_sources.packet(folder / 'stop') != stop:
                raise ValueError('The original stop request is already recorded')
            agent_sources.sync_directory_chain(folder / 'stop')
        else:
            run_records._publish_session_packet(folder / 'stop', {'record.json': agent_sources.encode(stop)})
    notification = 'unconfirmed'
    try:
        owner = agent_sources.packet(folder / 'owner')
        if owner['request_sha256'] != document['request_sha256']:
            raise ValueError('Turn owner differs from the stopped request')
        process_identity.notify_identity(owner['identity'], signal.SIGTERM)
        notification = 'sent'
    except (OSError, ValueError) as error:
        notification = str(error)
    return {'run_id': run_id, 'stop_requested': True, 'notification': notification,
            'run': session_records._observe_session_run(state, document)}
