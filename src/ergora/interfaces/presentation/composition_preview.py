"""Read one selected execution path alongside the immutable definition preview."""

import hashlib
from pathlib import Path

from ergora.definitions import workflows
from ergora.definitions.graph_contracts import RouteBlocked
from ergora.storage.state import State

_GRAPH_ROUTING_FIELDS = {'backend_overrides', 'use_project_bindings', 'allow_provider_switch', 'backend_reason'}


def _path(value, name):
    if not isinstance(value, str) or not value.strip() or '\0' in value:
        raise ValueError(f'{name} requires an explicit path')
    return Path(value)


def _manifest_digest(composition, selection):
    manifest_digest = selection.get('manifest_digest')
    manifest = selection.get('manifest')
    if manifest is not None or manifest_digest is not None:
        if manifest is None or manifest_digest is None:
            raise ValueError('Select both the standalone manifest and its original digest')
        frozen = workflows.inspect_manifest(_path(manifest, 'manifest'), material=True)
        if frozen['digest'] != manifest_digest or frozen['composition'] != composition:
            raise ValueError('Selected standalone manifest differs from the definition preview or its original digest')
    return manifest_digest


def _standalone(state, project, composition, selection, result):
    from ergora.agents.workflows import graph_bindings, graph_inputs
    from ergora.evidence import agent_sources

    recoverable = selection.get('recoverable', False)
    if type(recoverable) is not bool:
        raise ValueError('recoverable must be a boolean')
    override = selection.get('codex_config')
    config = _path(override, 'codex_config') if override is not None else None
    capacity = selection['max_prompt_bytes']
    manifest_digest = _manifest_digest(composition, selection)
    follow_up = selection.get('fixed_follow_up')
    if follow_up is not None:
        if not isinstance(follow_up, dict) or follow_up.keys() != {'branch', 'manifest', 'manifest_digest', 'inputs'}:
            raise ValueError('Fixed review follow-up requires branch, manifest, manifest_digest and inputs')
        follow_up = graph_inputs.PinnedFixedReview(follow_up['branch'], _path(follow_up['manifest'], 'fixed follow-up manifest'),
                                           follow_up['manifest_digest'], follow_up['inputs'])
    mode = selection.get('mode', 'text-only')
    routing = {key: selection[key] for key in _GRAPH_ROUTING_FIELDS if key in selection}
    for key in ('use_project_bindings', 'allow_provider_switch'):
        if key in routing and type(routing[key]) is not bool:
            raise ValueError(f'{key} must be a boolean')
    if 'backend_reason' in routing and not isinstance(routing['backend_reason'], str):
        raise ValueError('backend_reason must be a string')
    allowed = selection.get('allowed_tools', [])
    if not isinstance(allowed, list) or not all(isinstance(item, str) for item in allowed):
        raise ValueError('Allowed workflow tools must be a list of capability IDs')
    bound = graph_bindings.bind_round_options(composition, selection['inputs'], graph_bindings.RoundOptions(
        'standalone', capacity, mode=mode, timeout=selection.get('timeout', 300), manifest_digest=manifest_digest,
        recoverable=recoverable, pause_before_route=selection.get('pause_before_route'), codex_config=config,
        packaging_consultation=selection.get('packaging_consultation', False), fixed_follow_up=follow_up,
        allowed_tools=tuple(allowed), **routing), native=(state, project))
    if bound.tool_bindings:
        result['tool_bindings'] = bound.tool_bindings
    result.update(capability={'route': 'standalone-graph', 'status': 'admitted'}, manifest_digest=manifest_digest,
                  inputs_sha256=hashlib.sha256(bound.encoded_inputs).hexdigest(), bindings=bound.bindings)
    options = bound.receipt_options
    if 'fixed_follow_up' in options:
        binding = options['fixed_follow_up']
        result['fixed_follow_up'] = {**{key: value for key, value in binding.items() if key != 'inputs'},
                                     'inputs_sha256': agent_sources.sha(binding['inputs'])}


def _leaf(state, composition, selection, result):
    from ergora.agents.attempts import run_admission

    directory = _path(selection['directory'], 'directory')
    prepared = workflows.inspect_input(directory)
    request = prepared['request']
    instance = request['instance']
    if request['preview_sha256'] != composition['preview_sha256'] or prepared['digest'] != selection['input_digest']:
        raise RouteBlocked(instance, 'Selected leaf input differs from the definition preview or its original digest')
    config = selection.get('codex_config')
    try:
        admitted = run_admission.check_input(state, selection['project'], directory, input_digest=selection['input_digest'],
            mode=selection.get('mode'), backend=selection.get('backend'), model=selection.get('model'),
            reason=selection.get('backend_reason'), codex_config=_path(config, 'codex_config') if config is not None else None)
    except (OSError, ValueError) as error:
        raise RouteBlocked(instance, str(error)) from error
    if admitted['project_revision'] != result['project_revision']:
        raise RouteBlocked(instance, 'Project revision changed during the selected leaf admission')
    if 'diagnostics' in admitted:
        result['diagnostics'] = admitted['diagnostics']
    result.update(capability={'route': 'single-leaf', 'status': 'admitted', 'instance': instance},
                  input_digest=admitted['input_digest'], policy=admitted['policy'],
                  bindings=[{'instance': instance, 'role': admitted['role'], 'mode': admitted['policy']['mode'],
                             **{key: admitted['binding'][key] for key in ('tool', 'model') if key in admitted['binding']}}])


def _route_requirements(admission):
    if not isinstance(admission, dict):
        raise ValueError('Select a structured execution route for the definition preview')
    route = admission.get('route')
    if route == 'standalone-graph':
        required = ['project', 'inputs', 'max_prompt_bytes']
        optional = {'revision', 'manifest', 'manifest_digest', 'timeout', 'recoverable', 'pause_before_route',
                    'codex_config', 'packaging_consultation', 'fixed_follow_up', 'allowed_tools', 'mode'} | _GRAPH_ROUTING_FIELDS
    elif route == 'single-leaf':
        required = ['project', 'directory', 'input_digest']
        optional = {'revision', 'mode', 'backend', 'model', 'backend_reason', 'codex_config'}
    else:
        raise ValueError('Select standalone-graph or single-leaf for execution preview')
    extra = admission.keys() - {'route', *required} - optional
    if extra:
        raise ValueError('Unexpected execution preview fields: ' + ', '.join(sorted(extra)))
    return route, required


def preview(home: Path, identity: str, version: str, grant: dict, admission: dict | None = None) -> dict:
    composition = workflows.preview(home, identity, version, grant)
    if admission is None:
        return composition
    route, required = _route_requirements(admission)
    missing = [key for key in required if admission.get(key) is None]
    result = {'preview_sha256': composition['preview_sha256'], 'project': admission.get('project'),
              'selection': route, 'capability': {'route': route, 'status': 'not_checked'},
              'required_bindings': {'status': 'required' if missing else 'supplied', 'fields': required, 'missing_fields': missing},
              'bindings': [], 'runtime_status': 'not_queried', 'execution_started_by_operation': False}
    if not missing:
        try:
            project_id = admission['project']
            if not isinstance(project_id, str) or not project_id.strip():
                raise ValueError('Select an existing project for execution preview')
            state = State(home, read_only=True)
            project = state.project(project_id)
            result['project_revision'] = project['revision']
            expected = admission.get('revision')
            if expected is not None and (type(expected) is not int or expected != project['revision']):
                raise ValueError('Project revision differs from the selected execution preview')
            if route == 'standalone-graph':
                _standalone(state, project, composition, admission, result)
            else:
                _leaf(state, composition, admission, result)
        except (OSError, ValueError) as error:
            result['capability'] = {'route': route, 'status': 'blocked',
                'reason': error.reason if isinstance(error, RouteBlocked) else str(error),
                **({'instance': error.instance} if isinstance(error, RouteBlocked) else {})}
    return {'composition': composition, 'route_admission': result}
