"""Observe native session turns, authority and correction evidence."""

import hashlib
from pathlib import Path

import ergora.agents.attempts.invocation as agents
import ergora.agents.backend_adapters.registry as agent_backends
import ergora.configuration.projects as projects
import ergora.evidence.agent_sources as agent_sources
import ergora.improvement.document_corrections as document_corrections
from ergora.configuration import catalog as components
from ergora.configuration import validation as contracts
from ergora.definitions.bundles import parse_json
from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS
from ergora.runtime.process import process_identity
from ergora.storage.assets import inventory_tree, is_link
from ergora.storage.state import State

_MAX_SESSION_TURNS = 10_000


# Ordinary native sessions live in the original run store. Provider state is
# private to one root; immutable input/attempt/final packets are owned here.
class ObservationLimitError(ValueError):
    """A session has more recorded turns than can be observed together."""


class SessionRejected(ValueError):
    """This turn's admission ended before reserving or launching native work."""

    def __init__(self, message, intent_id):
        super().__init__(message)
        self.intent_id = intent_id


def _session_request(folder, document):
    request = agent_sources.packet(folder, 'request.json')
    if (not isinstance(request, dict) or agent_sources.sha(request) != document.get('request_sha256')
            or request.get('run_id') != document['id']
            or any(request.get(key) != document.get(key) for key in ('project', 'session', 'submitted'))):
        raise ValueError('Session run differs from its original immutable request')
    return request


def _observe_session_run(state, document, *, full_preview=False):
    return _session_outcome(state, document, full_preview=full_preview)[0]


def _session_outcome(state, document, *, full_preview=False, request=None):
    folder = agent_sources.turn_folder(state, document['id'])
    if request is None:
        request = _session_request(folder, document)
    stop_request = None
    if (folder / 'stop').exists():
        stop_request = agent_sources.packet(folder / 'stop')
        if (not isinstance(stop_request, dict) or stop_request.get('run_id') != document['id']
                or stop_request.get('project') != document['project']
                or stop_request.get('session') != document['session']['id']
                or stop_request.get('request_sha256') != document['request_sha256']):
            raise ValueError('Saved stop request differs from its original turn')
    active_notice = {}
    if 'active_fixed_check' in request['submitted']:
        from ergora.agents.checks import active_fixed_check as active
        active_notice = {'active_fixed_check': active.receipt(state, document, request, folder)}
    if (folder / 'final').exists():
        try:
            final = agent_sources.packet(folder / 'final', confirm_durable=True)
        except (OSError, ValueError) as error:
            unavailable = dict(document, status='unknown', execution_stopped=False, stop_request=stop_request,
                               error='Final packet durability is unconfirmed: ' + str(error))
            suggestion = _correction_observation(state, request, unavailable, include_preview=full_preview)
            return {**unavailable, **active_notice, **({'correction_suggestion': suggestion} if suggestion is not None else {})}, False
        if (not isinstance(final, dict) or any(final.get(key) != document[key]
                for key in ('request_sha256', 'id', 'project', 'session', 'submitted'))
                or final.get('status') not in ('succeeded', 'failed', 'cancelled', 'timed_out', 'unknown')
                or not isinstance(final.get('finished'), str) or type(final.get('execution_stopped')) is not bool):
            raise ValueError('Session final differs from the selected request')
        if final.get('status') == 'succeeded':
            raw = agent_sources.artifact(state.root / 'runs' / document['id'],
                            'result.json' if request['schema'] is not None else 'result.txt', 8_388_608)
            if hashlib.sha256(raw).hexdigest() != final.get('result_sha256'):
                raise ValueError('Session result differs from its original complete bytes')
        suggestion = _correction_observation(state, request, final, include_preview=full_preview)
        return {**final, 'stop_request': stop_request, **active_notice,
                **({'correction_suggestion': suggestion} if suggestion is not None else {})}, True
    observed = dict(document, status='unknown', execution_stopped=False, stop_request=stop_request)
    try:
        owner = agent_sources.packet(folder / 'owner')
        if owner['request_sha256'] == document['request_sha256'] and process_identity.identity(owner['identity']['pid']) == owner['identity']:
            observed['status'] = 'running'
            observed['owner'] = owner['identity']
    except (FileNotFoundError, ProcessLookupError, KeyError, TypeError, ValueError):
        pass
    suggestion = _correction_observation(state, request, observed, include_preview=full_preview)
    return {**observed, **active_notice, **({'correction_suggestion': suggestion} if suggestion is not None else {})}, False


def _correction_observation(state, request, document, *, include_preview=False):
    """Only project already-issued learning material; reads never complete it."""
    reference = request.get('correction_suggestion')
    if reference is None:
        try:
            policy = _read_session_context(state, document).get('correction_suggestions')
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if policy is None:
            return None
        return {'enabled': policy['enabled'], 'available': False, 'status': 'unavailable', 'preview': None,
                'can_apply': False, 'proposal_id': None,
                'reason': 'Complete correction material could not fit this original turn; manual workflow remains available'}
    base = {**reference, 'preview': None, 'can_apply': False}
    if not reference.get('available') or not reference.get('proposal_id'):
        return {**base, 'status': 'unavailable'}
    if document.get('status') != 'succeeded' or document.get('execution_stopped') is not True:
        return {**base, 'available': False, 'status': 'unknown',
                'reason': 'Observe the original native outcome and cleanup; no learning work is redispatched'}
    try:
        observed = document_corrections.inspect_proposal(state, request['project'], reference['proposal_id'], include_preview=include_preview)
        return {**base, **observed,
                'available': observed['status'] not in ('unavailable', 'unknown', 'prepared')}
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {**base, 'available': False, 'status': 'unavailable', 'reason': str(error)}


def _correction_policy(project, binding, template):
    if 'correction_suggestions_enabled' not in project:
        return None
    enabled = projects.correction_suggestions_enabled(project)
    policy = {'enabled': enabled, 'available': enabled, 'reason': None, 'target': 'AGENTS.md'}
    if not enabled:
        policy.update(available=False, reason='Default project correction suggestions are disabled')
    elif template is not None:
        policy.update(available=False, reason='Structured template results retain their original contract; use the manual document workflow')
    else:
        try:
            components.validate_agent_minimum(binding, {'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'})
        except ValueError as error:
            policy.update(available=False, reason='Document-proposal model minimum is unavailable: ' + str(error))
    return policy


def _read_session_context(state, root):
    folder = agent_sources.session_folder(state, root['session']['id']) / 'context'
    if inventory_tree(folder)[0] != root['context_digest']:
        raise ValueError('Frozen session context or resources changed')
    return agent_sources.packet(folder, 'context.json')


class _SessionAuthorityRevoked(ValueError):
    """The verified native session's original role authority generation changed."""


def _validate_session_authority(state, context, *, project=None, verify_executable=True):
    if project is None:
        project = state.project(context['project'])
    elif project['id'] != context['project']:
        raise ValueError('Native session belongs to another project')
    repo = Path(project['repo'])
    details = repo.stat(follow_symlinks=False)
    current_revision = projects.native_authority_revision(project, context['role'])
    expected_revision = context.get('authority_revision', context['project_revision'])
    changed = 'Project authority revision or repository identity changed; start a new session'
    if (project['repo'] != context['repo'] or is_link(repo) or [details.st_dev, details.st_ino] != context['repo_identity']
            or type(expected_revision) is not int or not 1 <= expected_revision <= current_revision):
        raise ValueError(changed)
    if current_revision > expected_revision:
        raise _SessionAuthorityRevoked(changed)
    requested = projects.effective_configuration(project)['layers'][context['role']]['binding']
    if requested != context['requested_binding']:
        raise ValueError('Current role binding differs from the frozen session')
    agents.validate_binding(context['role'], context['binding'])
    components.validate_agent_minimum(context['binding'], context.get('invocation_minimum'))
    agent_backends.for_binding(context['binding']).validate_session_configuration(
        context['inference'], repo, verify_executable=verify_executable)
    home = Path(context['native_home'])
    details = home.stat(follow_symlinks=False)
    if is_link(home) or [details.st_dev, details.st_ino] != context['native_home_identity']:
        raise ValueError('Native session home identity changed')
    return project


def _session_turns(state, project, ident):
    agent_sources.session_id(ident)
    with state.connect() as db:
        rows = db.execute("SELECT document FROM agent_runs WHERE project=? AND json_extract(document,'$.session.id')=? ORDER BY rowid LIMIT ?",
                          (project, ident, _MAX_SESSION_TURNS + 1)).fetchall()
    if not rows:
        raise agent_sources.RunNotFound('Unknown session in this project')
    if len(rows) > _MAX_SESSION_TURNS:
        raise ObservationLimitError(f'Session exceeds the {_MAX_SESSION_TURNS}-turn observation limit')
    turns = [_observe_session_run(state, parse_json(row[0], 'Session run', finite=True, bounded=True)) for row in rows]
    previous = None
    for ordinal, turn in enumerate(turns):
        if (turn['session'] != {'id': ident, 'parent_run': previous, 'ordinal': ordinal}
                or turn['project'] != project):
            raise ValueError('Session records do not form one complete parent chain')
        previous = turn['id']
    return turns


def _session_summary(state, project, ident, turns, *, verify_executable=True):
    root, latest = turns[0], turns[-1]
    context = _read_session_context(state, root)
    reason = None
    if latest.get('status') in ('unknown', 'reserved', 'running'):
        reason = latest.get('error') or 'The original turn has no confirmed final outcome; observe its saved intent'
    elif latest.get('execution_stopped') is not True:
        reason = 'The latest turn has no confirmed process cleanup; observe the original operation'
    elif not latest.get('native_session', {}).get('id'):
        reason = 'The stopped turn has no saved native session UUID; start a new session explicitly'
    elif len(turns) >= _MAX_SESSION_TURNS:
        reason = f'This session reached its {_MAX_SESSION_TURNS}-turn limit; start a new session explicitly'
    else:
        try:
            scope = {} if verify_executable else {'verify_executable': False}
            _validate_session_authority(state, context, **scope)
        except (OSError, ValueError) as error:
            reason = str(error)
    return {'id': ident, 'birth_intent': root['submitted']['intent_id'], 'project': project, 'repo': context['repo'], 'role': context['role'],
            'binding': context['binding'], 'mode': 'native', 'sandbox': context['sandbox'],
            'latest_run': latest['id'], 'status': latest['status'], 'can_continue': reason is None, 'reason': reason}


def sessions(state: State, project_id: str, *, after: int = 0, limit: int = 20, intent_id: str | None = None) -> dict:
    state.project(project_id)
    contracts.validate(after, {'type': 'integer', 'minimum': 0}, 'Session offset')
    contracts.validate(limit, {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'Session limit')
    predicate, parameters = '', [project_id]
    if intent_id is not None:
        agent_sources.session_id(intent_id, 'Birth intent')
        predicate = " AND json_extract(document,'$.submitted.intent_id')=?"
        parameters.append(intent_id)
    with state.connect() as db:
        rows = db.execute("SELECT id FROM agent_runs WHERE project=? AND json_extract(document,'$.session.id')=id" +
                          predicate + " ORDER BY rowid DESC LIMIT ? OFFSET ?", (*parameters, limit + 1, after)).fetchall()
    return {'sessions': [_session_summary(state, project_id, row[0], _session_turns(state, project_id, row[0])) for row in rows[:limit]],
            'next_after': after + limit if len(rows) > limit else None}


def inspect_session(state: State, project_id: str, session_id: str, *, after: int = 0, limit: int = 20,
                    verify_executable: bool = True) -> dict:
    """Read the original session. Executable digests may be omitted for a non-launch advisory."""
    contracts.validate(after, {'type': 'integer', 'minimum': 0}, 'Turn offset')
    contracts.validate(limit, {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'Turn limit')
    turns = _session_turns(state, project_id, session_id)
    return {**_session_summary(state, project_id, session_id, turns, verify_executable=verify_executable),
            'turns': turns[after:after + limit],
            'next_after': after + limit if len(turns) > after + limit else None}


def _session_prompt(prompt, timeout):
    contracts.validate(prompt, {'type': 'string', 'pattern': r'\S', 'maxLength': 1_000_000}, 'Session prompt')
    if '\0' in prompt or len(prompt.encode('utf-8')) > 1_000_000:
        raise ValueError('Session prompt requires UTF-8 text without NUL, at most 1 MB')
    contracts.validate(timeout, {'type': 'integer', 'minimum': 1, 'maximum': MAX_AGENT_WALL_SECONDS}, 'Turn timeout')
