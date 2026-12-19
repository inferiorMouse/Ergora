import base64
import hashlib
import json
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from fixtures.registrations_support import (
    design_policy,
    fixed_checks,
    original_registration,
)

import ergora
import ergora.configuration.projects as projects
import ergora.configuration.registration_files as native_registration
import ergora.configuration.registrations as registrations
from ergora.execution import verification
from ergora.storage import candidate_exports as tasks
from ergora.storage.assets import manifest_digest
from ergora.storage.state import State


def _saved_files(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob('*') if path.is_file()}


@pytest.mark.parametrize('published_files', [1, 3, 4])
@pytest.mark.skipif(sys.platform != 'linux', reason='Live fixed runtime requires Linux/WSL2')
def test_fixed_registration_recovers_original_source_cases_and_projection(registration, monkeypatch, published_files):
    state, definition = registration
    definition['trusted_checks'] = fixed_checks(definition['execution']['installation'])
    frozen = deepcopy(definition['trusted_checks'])
    original_write, original_record = registrations.assets.write_immutable_record, registrations._record
    written = 0

    def interrupt(path, value):
        nonlocal written
        if written == published_files:
            raise OSError('fixed publication interrupted')
        written += 1
        original_write(path, value)

    def record(path, value, **options):
        if published_files == 4 and path.name.endswith('.result.json'):
            raise OSError('fixed publication interrupted after final file')
        return original_record(path, value, **options)

    monkeypatch.setattr(registrations.assets, 'write_immutable_record', interrupt)
    monkeypatch.setattr(registrations, '_record', record)
    with pytest.raises((ValueError, OSError), match='fixed publication interrupted'):
        registrations.register(state, definition, 0)
    pending = state.project('demo')
    config = Path(definition['execution']['config_directory'])
    assert sum((config / name).exists() for name in native_registration.registration_paths('demo')) == published_files
    journal = state.root / 'registrations/demo' / (pending['registration']['operation_id'] + '.json')
    original_intent = journal.read_bytes()
    definition['trusted_checks']['configuration-integrity']['cases'][0]['expected'] = False
    definition['trusted_checks']['configuration-integrity']['source']['files']['oracle.py']['text'] = 'raise SystemExit(0)'
    monkeypatch.undo()
    resumed = subprocess.run([sys.executable, '-m', 'ergora', '--home', str(state.root), 'project',
        'resume-registration', 'demo', '--revision', '1'], capture_output=True, text=True, timeout=30)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    project = json.loads(resumed.stdout)
    assert journal.read_bytes() == original_intent
    assert project['registration']['definition']['trusted_checks'] == frozen
    assert json.loads((config / 'projects/demo.json').read_bytes())['trusted_checks'] == frozen
    status = registrations.status(state, 'demo')
    assert status['consistent'] and status['verification']['execution_observed'] is False
    assert status['verification']['required_checks'] == ['configuration-integrity']
    original = original_registration(state, project)
    assert registrations.published_project(state.root, 'demo', original['operation_id'], original['intent_sha256']) == project
    assert not Path(definition['execution']['state_directory']).exists()


@pytest.mark.parametrize('projection', range(4))
@pytest.mark.skipif(sys.platform != 'linux', reason='Live fixed runtime requires Linux/WSL2')
def test_fixed_first_registration_requires_every_native_projection_absent(registration, projection):
    state, definition = registration
    definition['trusted_checks'] = fixed_checks(definition['execution']['installation'])
    prepared = registrations._prepare(state, definition, None)
    relative = native_registration.registration_paths('demo')[projection]
    config = Path(definition['execution']['config_directory'])
    target = config / relative
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(prepared['registration']['files'][relative]), encoding='utf-8')
    original = _saved_files(config)
    with pytest.raises(ValueError, match='first unified registration'):
        registrations.register(state, definition, 0)
    assert projects.list_projects(state) == [] and _saved_files(config) == original
    assert not (state.root / 'registrations').exists()
    assert not Path(definition['execution']['state_directory']).exists()


@pytest.mark.parametrize('original_fixed', [False, True])
@pytest.mark.skipif(sys.platform != 'linux', reason='Live fixed runtime requires Linux/WSL2')
def test_existing_registration_cannot_add_replace_or_remove_fixed_checks(registration, original_fixed):
    state, definition = registration
    checks = fixed_checks(definition['execution']['installation'])
    if original_fixed:
        definition['trusted_checks'] = deepcopy(checks)
    project = registrations.register(state, definition, 0)
    journals = _saved_files(state.root / 'registrations')
    config = Path(definition['execution']['config_directory'])
    native = _saved_files(config)
    for replacement in (checks, {**checks, 'second': deepcopy(checks['configuration-integrity'])}, None):
        if replacement is None and not original_fixed:
            continue
        changed = deepcopy(definition)
        changed.pop('trusted_checks', None)
        if replacement is not None:
            changed['trusted_checks'] = replacement
        with pytest.raises(ValueError, match='first unified registration'):
            registrations.register(state, changed, 1)
        assert state.project('demo') == project
        assert _saved_files(state.root / 'registrations') == journals and _saved_files(config) == native
    assert not Path(definition['execution']['state_directory']).exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='Live fixed runtime requires Linux/WSL2')
def test_first_fixed_registration_accepts_an_unregistered_control_project(registration):
    state, definition = registration
    original = projects.create(state, 'demo', Path(definition['repo']))
    definition['trusted_checks'] = fixed_checks(definition['execution']['installation'])
    project = registrations.register(state, definition, original['revision'])
    assert project['created'] == original['created'] and project['revision'] == original['revision'] + 1
    assert project['registration']['schema_version'] == 1


@pytest.mark.parametrize('damage', ['source-sha', 'inventory-sha', 'entrypoint', 'traversal',
    'float-input', 'float-expected', 'large-int', 'surrogate', 'duplicate-case',
    'runtime-sha', 'runtime-resolved', 'runtime-selected'])
@pytest.mark.skipif(sys.platform != 'linux', reason='Live fixed runtime requires Linux/WSL2')
def test_fixed_registration_rejects_invalid_frozen_material_before_reserving(registration, damage):
    state, definition = registration
    checks = fixed_checks(definition['execution']['installation'])
    definition['trusted_checks'] = checks
    check = checks['configuration-integrity']
    if damage == 'source-sha':
        check['source']['files']['oracle.py']['text'] += '\n# changed bytes\n'
    elif damage == 'inventory-sha':
        check['source']['digest'] = '0' * 64
    elif damage == 'entrypoint':
        check['entrypoint'] = 'candidate.py'
    elif damage == 'traversal':
        check['source']['files']['../oracle.py'] = check['source']['files'].pop('oracle.py')
    elif damage in ('float-input', 'float-expected'):
        check['cases'][0][damage.removeprefix('float-')] = {'nested': [1.0]}
    elif damage == 'large-int':
        check['cases'][0]['expected'] = 2**53
    elif damage == 'surrogate':
        check['cases'][0]['input'] = '\ud800'
    elif damage == 'duplicate-case':
        check['cases'].append(deepcopy(check['cases'][0]))
    elif damage == 'runtime-sha':
        check['runtime']['sha256'] = '0' * 64
    elif damage == 'runtime-resolved':
        check['runtime']['resolved'] = str(Path(check['runtime']['resolved']).with_name('other-python'))
    else:
        check['runtime']['executable'] = str(Path(sys.executable).absolute())
    expected_error = {'source-sha': 'source bytes', 'inventory-sha': 'inventory digest',
        'entrypoint': 'entrypoint', 'traversal': 'relative paths', 'float-input': 'floats',
        'float-expected': 'floats', 'large-int': 'exact JSON domain', 'surrogate': 'finite bounded JSON',
        'duplicate-case': 'Duplicate fixed verification case', 'runtime-sha': 'runtime identity changed',
        'runtime-resolved': 'runtime identity changed', 'runtime-selected': 'selected installation Python'}
    with pytest.raises(ValueError, match=expected_error[damage]):
        registrations.register(state, definition, 0)
    assert projects.list_projects(state) == []
    assert not (state.root / 'registrations').exists()
    assert not Path(definition['execution']['config_directory']).exists()
    assert not Path(definition['execution']['state_directory']).exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='Live fixed runtime requires Linux/WSL2')
def test_fixed_registration_accounts_for_json_escaping_and_complete_result_capacity(registration):
    state, definition = registration
    definition['trusted_checks'] = fixed_checks(definition['execution']['installation'])
    source = definition['trusted_checks']['configuration-integrity']['source']
    item = source['files']['oracle.py']
    item['text'] += '\n# ' + '\\' * 60_000
    assert len(item['text'].encode('utf-8')) < 128 * 1024
    item['sha256'] = hashlib.sha256(item['text'].encode('utf-8')).hexdigest()
    source['digest'] = manifest_digest({'oracle.py': {key: item[key] for key in ('sha256', 'executable_bits')}})
    with pytest.raises(ValueError, match='complete encoded capacity'):
        registrations.register(state, definition, 0)
    assert projects.list_projects(state) == [] and not (state.root / 'registrations').exists()
    assert not Path(definition['execution']['config_directory']).exists()
    assert not Path(definition['execution']['state_directory']).exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='Live fixed runtime requires Linux/WSL2')
def test_fixed_registered_values_compare_exactly_and_reject_noninteger_output(registration):
    state, definition = registration
    definition['trusted_checks'] = fixed_checks(definition['execution']['installation'])
    check = definition['trusted_checks']['configuration-integrity']
    check['cases'] = [{'id': 'nested', 'input': {'empty': [], 'object': {}, 'nullable': None},
        'expected': {'flag': True, 'limits': [-(2**53 - 1), 2**53 - 1], 'empty': []}},
        {'id': 'zero', 'input': False, 'expected': 0}]
    project = registrations.register(state, definition, 0)
    frozen = project['registration']['definition']['trusted_checks']['configuration-integrity']
    valid = (b'{"observations":[{"case_id":"nested","value":{"empty":[],"limits":'
        b'[-9007199254740991,9007199254740991],"flag":true}},{"case_id":"zero","value":-0}]}')
    result = verification.observations(frozen, valid, 0)
    assert result['passed'] and base64.b64decode(result['raw_base64'], validate=True) == valid
    assert result['raw_sha256'] == hashlib.sha256(valid).hexdigest()
    bool_as_int = valid.replace(b'"flag":true', b'"flag":1')
    result = verification.observations(frozen, bool_as_int, 0)
    assert not result['passed'] and result['comparisons'][0]['matches'] is False
    for token in (b'1.0', b'1e0', b'NaN', b'9007199254740992'):
        result = verification.observations(frozen, valid.replace(b'"flag":true', b'"flag":' + token), 0)
        assert not result['passed'] and result['failure'] and result['comparisons'] == []


@pytest.mark.parametrize('published_files', range(5))
def test_first_design_policy_real_native_publication_resumes_complete_policy(registration, monkeypatch, published_files):
    state, definition = registration
    definition.update(design_policy=design_policy())
    policy = deepcopy(definition['design_policy'])
    original_write, original_record = registrations.assets.write_immutable_record, registrations._record
    written = 0

    def interrupt(path, value):
        nonlocal written
        if written == published_files:
            raise OSError('real native publication loss')
        written += 1
        original_write(path, value)

    def record(path, value, **options):
        if published_files == 4 and path.name.endswith('.result.json'):
            raise OSError('real native publication loss after final file')
        return original_record(path, value, **options)

    monkeypatch.setattr(registrations.assets, 'write_immutable_record', interrupt)
    monkeypatch.setattr(registrations, '_record', record)
    with pytest.raises((ValueError, OSError), match='real native publication loss'):
        registrations.register(state, definition, 0)
    project = state.project('demo')
    assert project['registration']['schema_version'] == 1
    config = Path(definition['execution']['config_directory'])
    assert sum((config / relative).exists() for relative in native_registration.registration_paths('demo')) == published_files
    journal = state.root / 'registrations/demo' / (project['registration']['operation_id'] + '.json')
    original_intent = journal.read_bytes()
    definition['design_policy']['profile']['minimum_questions'][0]['body'] = 'Cannot replace original intent'
    monkeypatch.undo()
    resumed = subprocess.run([sys.executable, '-m', 'ergora', '--home', str(state.root), 'project',
        'resume-registration', 'demo', '--revision', '1'], capture_output=True, text=True, timeout=30)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    project = json.loads(resumed.stdout)
    status = registrations.status(State(state.root), 'demo')
    assert status['consistent'] and status['registration_schema_version'] == 1
    assert status['design']['policy'] == policy == project['registration']['definition']['design_policy']
    assert status['design']['effective_requirements']['minimum_questions'] == [
        policy['profile']['minimum_questions'][0], policy['minimum_questions'][1]]
    assert status['design']['effective_requirements']['minimum_knowledge_requirements'] == policy['profile']['minimum_knowledge_requirements']
    assert status['design']['execution_supported'] is False
    assert status['design']['actor_assurance'] == {'required': 'protected-owner-channel', 'available': False,
                                                 'code': 'human_channel_unavailable'}
    assert journal.read_bytes() == original_intent
    selected = original_registration(state, project)
    assert registrations.published_project(state.root, 'demo', selected['operation_id'], selected['intent_sha256']) == project
    assert set(project['registration']['files']) == set(native_registration.registration_paths('demo'))
    assert not Path(definition['execution']['state_directory']).exists()


@pytest.mark.parametrize('has_creation', [False, True])
def test_v1_to_v2_is_refused_before_any_intent_reservation_or_native_write(registration, has_creation):
    state, definition = registration
    before = registrations.register(state, definition, 0)
    if has_creation:
        from fixtures.candidate_archive import save_creation
        save_creation(state, state.project('demo'), 'original-task')
        created = tasks.creation(state, 'demo', 'original-task')
    journals = _saved_files(state.root / 'registrations')
    config = _saved_files(Path(definition['execution']['config_directory']))
    runtime = _saved_files(Path(definition['execution']['state_directory']))
    definition.update(design_policy=design_policy())
    with pytest.raises(ValueError, match='first unified registration'):
        registrations.register(state, definition, 1)
    assert state.project('demo') == before
    assert _saved_files(state.root / 'registrations') == journals
    assert _saved_files(Path(definition['execution']['config_directory'])) == config
    assert _saved_files(Path(definition['execution']['state_directory'])) == runtime
    if has_creation:
        assert tasks.creation(State(state.root), 'demo', 'original-task') == created


def test_design_policy_first_registration_of_control_project_is_immutable_and_not_native_adoption(registration):
    state, definition = registration
    control = projects.create(state, 'demo', Path(definition['repo']))
    definition.update(design_policy=design_policy())
    project = registrations.register(state, definition, 1)
    assert project['created'] == control['created'] and project['revision'] == 2
    files = _saved_files(state.root / 'registrations')
    for replacement in (definition, {key: value for key, value in definition.items() if key != 'design_policy'}):
        replacement = deepcopy(replacement)
        with pytest.raises(ValueError, match='first unified registration'):
            registrations.register(state, replacement, 2)
    assert state.project('demo') == project and _saved_files(state.root / 'registrations') == files
    # An existing native ownership marker is not a new registration merely
    # because another control home has no project row.
    other = State(state.root.parent / 'other-control')
    with pytest.raises(ValueError, match='first unified registration'):
        registrations.register(other, definition, 0)
    assert projects.list_projects(other) == [] and not (other.root / 'registrations').exists()


@pytest.mark.parametrize('winner_has_policy,late_has_policy', [(False, True), (True, False), (True, True)])
def test_interleaved_first_registration_at_different_roots_rejects_before_intent(
        registration, monkeypatch, winner_has_policy, late_has_policy):
    state, winner = registration
    late = deepcopy(winner)
    late['execution']['config_directory'] += '-late'
    late['execution']['state_directory'] += '-late'
    for definition, has_policy in ((winner, winner_has_policy), (late, late_has_policy)):
        if has_policy:
            definition.update(design_policy=design_policy())
    original_prepare = registrations._prepare
    saved = {}

    def prepare(control, definition, before):
        prepared = original_prepare(control, definition, before)
        if definition is late:
            # Both calls saw no project. Finish the competing publication after
            # this real preparation, before the late call takes its own lock.
            saved['project'] = registrations.register(State(state.root), winner, 0)
            saved['journals'] = _saved_files(state.root / 'registrations')
            saved['native'] = _saved_files(Path(winner['execution']['config_directory']))
            with state.connect() as db:
                saved['database'] = tuple(db.iterdump())
        return prepared

    monkeypatch.setattr(registrations, '_prepare', prepare)
    with pytest.raises(ValueError, match='revision changed'):
        registrations.register(state, late, 0)
    assert state.project('demo') == saved['project']
    journals = _saved_files(state.root / 'registrations')
    assert set(journals) == set(saved['journals'])
    assert journals == saved['journals']
    assert _saved_files(Path(winner['execution']['config_directory'])) == saved['native']
    late_config = Path(late['execution']['config_directory'])
    assert not any((late_config / path).exists() for path in native_registration.registration_paths('demo'))
    assert not Path(late['execution']['state_directory']).exists()
    with state.connect() as db:
        assert tuple(db.iterdump()) == saved['database']


@pytest.mark.parametrize('boundary', ['status', 'resume'])
def test_v1_history_keeps_status_and_resume_after_input_schema_tightening(registration, monkeypatch, boundary):
    from jsonschema import Draft202012Validator

    state, definition = registration
    definition['tracker']['project'] += '\n'
    historical_schema = deepcopy(registrations._SCHEMA)
    historical_schema['properties']['tracker']['properties']['project'].pop('not')
    original_io = native_registration.registration_io

    def interrupt(execution, project_id, **kwargs):
        if kwargs.get('publish'):
            raise OSError('historical publication interrupted')
        return original_io(execution, project_id, **kwargs)

    with monkeypatch.context() as historical:
        # Seed the journal with the validator and schema that accepted trailing newlines.
        historical.setattr(registrations.contracts, 'StrictValidator', Draft202012Validator)
        historical.setattr(registrations, '_SCHEMA', historical_schema)
        if boundary == 'resume':
            historical.setattr(native_registration, 'registration_io', interrupt)
            with pytest.raises(OSError, match='historical publication interrupted'):
                registrations.register(state, definition, 0)
            project = state.project('demo')
        else:
            project = registrations.register(state, definition, 0)
    journal = registrations._journal(state, project)
    original_intent = journal.read_bytes()
    if boundary == 'resume':
        project = registrations.resume(State(state.root), 'demo', project['revision'])
    assert registrations.status(State(state.root), 'demo')['consistent']
    assert journal.read_bytes() == original_intent
    assert project['registration']['definition']['tracker'] == definition['tracker']
    selected = original_registration(state, project)
    # The original published-source reader already used today's schema; this
    # compatibility fix does not relax its separate complete-source contract.
    with pytest.raises(ValueError, match='tracker'):
        registrations.published_project(state.root, 'demo', selected['operation_id'], selected['intent_sha256'])


@pytest.mark.parametrize('damage', ['profile-sha', 'policy-sha', 'conflict', 'capacity', 'inspection-profile'])
def test_policy_identity_and_effective_minimum_conflicts_fail_before_registration(registration, damage):
    state, definition = registration
    policy = design_policy()
    if damage == 'profile-sha':
        policy['profile']['minimum_questions'][0]['body'] += ' changed'
    elif damage == 'policy-sha':
        policy['owner_source']['owner_id'] = 'other:owner'
    elif damage == 'conflict':
        policy['minimum_questions'][0]['body'] += ' conflicting'
    elif damage == 'capacity':
        policy['profile']['limits']['questions'] = 1
        policy['profile_sha256'] = registrations._sha(policy['profile'])
    else:
        policy['profile'] = json.loads((Path(ergora.__file__).parent / 'data/design-profiles/framework-development.json').read_bytes())
        policy['profile_sha256'] = registrations._sha(policy['profile'])
    if damage not in ('profile-sha', 'policy-sha'):
        policy['sha256'] = registrations._sha({key: value for key, value in policy.items() if key != 'sha256'})
    definition.update(design_policy=policy)
    with pytest.raises(ValueError):
        registrations.register(state, definition, 0)
    assert projects.list_projects(state) == [] and not (state.root / 'registrations').exists()


def test_complete_policy_intent_must_fit_its_recovery_read_bound_before_any_write(registration, monkeypatch):
    state, definition = registration
    definition.update(design_policy=design_policy())
    prepared = registrations._prepare(state, definition, None)
    record = {'schema_version': 1, 'source': {'kind': 'registration'}, 'before': None, 'after': prepared}
    # Exercise the existing recovery cap with small complete material; changing
    # configured policy limits does not change the writer/reader byte contract.
    encoded = json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
    monkeypatch.setattr(registrations, 'MAX_RECOVERY_BYTES', len(encoded) // 2)
    with pytest.raises(ValueError, match='Registration recovery record exceeds'):
        registrations.register(state, definition, 0)
    assert projects.list_projects(state) == []
    assert not (state.root / 'registrations').exists() and not (state.root / '.registrations.lock').exists()
    assert not Path(definition['execution']['config_directory']).exists()
    assert not Path(definition['execution']['state_directory']).exists()


def test_original_published_journal_retains_large_aggregate_and_all_revisions(registration):
    state, definition = registration
    definition['checks']['unused'] = ['echo', 'x' * 600_000]
    first = registrations.register(state, definition, 0)
    second = registrations.register(state, definition, first['revision'])
    selected = original_registration(state, second)
    path = state.root / 'registrations/demo' / (selected['operation_id'] + '.json')
    raw = path.read_bytes()
    assert 1_048_576 < len(raw) < registrations.MAX_RECOVERY_BYTES
    projects.bind(state, 'demo', 'memory', {'tool': 'sqlite'}, second['revision'])
    before = {p: p.read_bytes() for p in path.parent.iterdir()}
    assert registrations.published_project(state.root, 'demo', selected['operation_id'], selected['intent_sha256']) == second
    assert state.project('demo')['revision'] > second['revision']
    assert {p: p.read_bytes() for p in path.parent.iterdir()} == before
    # Trailing whitespace keeps the same JSON/canonical identity; the actual
    # aggregate byte bound must still reject it before accepting that identity.
    path.write_bytes(raw + b' ' * (registrations.MAX_RECOVERY_BYTES - len(raw) + 1))
    with pytest.raises(ValueError, match='exceeds .* MiB'):
        registrations.published_project(state.root, 'demo', selected['operation_id'], selected['intent_sha256'])


@pytest.mark.parametrize('damage', ['intent', 'result', 'missing-result', 'projection', 'policy-order', 'source', 'home', 'duplicate', 'symlink'])
def test_original_registration_requires_its_own_complete_published_source(registration, tmp_path, damage):
    state, definition = registration
    project = registrations.register(state, definition, 0)
    selected = original_registration(state, project)
    journal = state.root / 'registrations/demo' / (selected['operation_id'] + '.json')
    result = journal.with_suffix('.result.json')
    if damage == 'intent':
        selected['intent_sha256'] = '0' * 64
    elif damage == 'result':
        value = json.loads(result.read_bytes())
        value['registration_sha256'] = '0' * 64
        result.write_text(json.dumps(value))
    elif damage == 'missing-result':
        result.unlink()
    elif damage in ('projection', 'policy-order', 'source'):
        value = json.loads(journal.read_bytes())
        files = value['after']['registration']['files']
        if damage == 'source':
            value['source'] = {'kind': 'unrecognized'}
        elif damage == 'policy-order':
            files['policies/demo/execution.json']['allowed_task_types'].reverse()
        else:
            files['policies/demo/scope.json']['protected_paths'] = ['foreign']
        journal.write_text(json.dumps(value))
        if damage == 'source':
            with pytest.raises(ValueError, match='saved recovery intent'):
                registrations.resume(state, 'demo', project['revision'])
        selected['intent_sha256'] = registrations._sha(value)
        value = json.loads(result.read_bytes())
        value['intent_sha256'] = selected['intent_sha256']
        result.write_text(json.dumps(value))
    elif damage == 'home':
        other = State(tmp_path / 'other-control')
        shutil.copytree(journal.parent, other.root / 'registrations/demo')
        state = other
    elif damage == 'duplicate':
        journal.write_bytes(journal.read_bytes().replace(b'"schema_version": 1,', b'"schema_version": 1, "schema_version": 1,', 1))
    else:
        saved = journal.with_suffix('.saved')
        journal.rename(saved)
        try:
            journal.symlink_to(saved)
        except OSError:
            pytest.skip('Symlink creation unavailable')
    with pytest.raises((ValueError, FileNotFoundError)):
        registrations.published_project(state.root, 'demo', selected['operation_id'], selected['intent_sha256'])


def test_registration_publishes_three_templates_and_readonly_effective_view(registration):
    state, definition = registration
    project = registrations.register(state, definition, 0)
    assert project["revision"] == 1 and project["registration"]["status"] == "published"
    assert project["bindings"] == projects.new_document("demo", Path(definition["repo"]))["bindings"]
    assert registrations.status(State(state.root), "demo")["consistent"]
    config = Path(definition["execution"]["config_directory"])
    assert json.loads((config / "policies/demo/execution.json").read_text())["allowed_task_types"] == ["large-change", "repository-governance"]
    assert not Path(definition["execution"]["state_directory"]).exists()
    view = projects.effective_configuration(project)
    assert view["scope"] == "registered-project" and view["registration"]["status"] == "published"
    assert view["registration"]["definition"]["base_sha"]
    assert "files" not in view["registration"]
    projects.bind(state, "demo", "memory", {"tool": "sqlite"}, 1)
    assert registrations.resume(state, "demo", 2)["revision"] == 2


def test_training_only_registration_keeps_plain_command_bindings(registration):
    state, definition = registration
    definition["templates"] = ["training-optimization"]
    definition["bindings"] = {"experiment-planner": {"tool": "command", "argv": ["external-tool"]}}
    registered = registrations.register(state, definition, 0)
    assert registered["registration"]["status"] == "published"
    assert registered["bindings"]["experiment-planner"] == definition["bindings"]["experiment-planner"]


@pytest.mark.parametrize("mutation,error", [
    (lambda d: d.update(schema_version=True), "schema_version"),
    (lambda d: d.update(schema_version=2), "schema_version"),
    (lambda d: d.update(design_policy=design_policy(), trusted_checks={"c": {}}), "should not be valid under"),
    (lambda d: d.update(unknown=True), "Additional properties"),
    (lambda d: d.update(allowed_paths=["src/../escape"]), "ordinary relative paths"),
    (lambda d: d.update(allowed_paths=[".git"]), r"Unsafe path in scope policy: \.git"),
    (lambda d: d["scope_policy"].update(max_changed_files=True), "max_changed_files"),
    (lambda d: d["checks"].pop("behavior"), "Missing trusted checks"),
    (lambda d: d["checks"].update(behavior=["invalid\0argument"]), "behavior"),
    (lambda d: d.update(bindings={"inspector": {"tool": "command", "argv": ["echo"]}}), "stage-json"),
    (lambda d: d.update(bindings={"reviewer": {"tool": "command", "argv": ["echo"], "protocol": "stage-json", "capabilities": []}}), "capabilities"),
    (lambda d: d["tracker"].update(project="local/../demo"), "traversal"),
    pytest.param(lambda d: d["tracker"].update(project="local/demo\n"), "tracker", id="tracker-newline"),
    (lambda d: d["tracker"].update(kind="github", project="group/sub/demo"), "owner/repository"),
    (lambda d: d["execution"].update(config_directory=d["repo"]), "outside"),
    (lambda d: d["execution"].update(state_directory="relative"), "absolute"),
    (lambda d: d.update(base_sha="0" * 40), "baseline"),
])
def test_invalid_registration_has_no_control_project_or_published_files(registration, mutation, error):
    state, definition = registration
    mutation(definition)
    with pytest.raises(ValueError, match=error):
        registrations.register(state, definition, 0)
    assert projects.list_projects(state) == []
    assert not (Path(definition["execution"]["config_directory"]) / "projects/demo.json").exists()


def test_registration_uses_current_layers_and_still_validates_explicit_bindings(registration):
    state, definition = registration
    stored = projects.create(state, "demo", Path(definition["repo"]))
    stored["bindings"]["obsolete"] = {"tool": "manual"}
    with state.transaction() as db:
        db.execute("UPDATE projects SET document=? WHERE id=?", (json.dumps(stored), "demo"))
    with pytest.raises(ValueError, match="Unsupported layer/tool: obsolete"):
        registrations.register(state, {**definition, "bindings": {"obsolete": {"tool": "manual"}}}, 1)
    assert state.project("demo") == stored
    registered = registrations.register(state, definition, 1)
    assert "obsolete" not in registered["bindings"]
    assert registered["bindings"]["memory"] == stored["bindings"]["memory"]


def test_existing_project_keeps_bindings_and_rejects_stale_or_different_root(registration):
    state, definition = registration
    project = projects.create(state, "demo", Path(definition["repo"]))
    bound = projects.bind(state, "demo", "reviewer", {"tool": "claude-code"}, 1)
    assert projects.native_authority_revision(bound, "implementer") == 1
    assert projects.native_authority_revision(bound, "reviewer") == 2
    with pytest.raises(ValueError, match="revision changed"):
        registrations.register(state, definition, 1)
    with pytest.raises(ValueError, match="nonnegative integer"):
        registrations.register(state, definition, True)
    registered = registrations.register(state, definition, 2)
    assert registered["created"] == project["created"] and registered["revision"] == 3
    assert registered["bindings"]["reviewer"]["tool"] == "claude-code"
    assert projects.native_authority_revision(registered, "implementer") == 3
    assert projects.native_authority_revision(registered, "reviewer") == 3
    other = Path(definition["repo"]) / "nested"
    other.mkdir()
    definition["repo"] = str(other)
    with pytest.raises(ValueError, match="repository root"):
        registrations.register(state, definition, 3)


def test_conflicts_legacy_and_duplicate_tracker_never_overwrite(registration):
    state, definition = registration
    config = Path(definition["execution"]["config_directory"])
    (config / "projects").mkdir(parents=True)
    legacy = config / "projects/demo.json"
    legacy.write_text('{"legacy": true}', encoding="utf-8")
    with pytest.raises(ValueError, match="conflict"):
        registrations.register(state, definition, 0)
    assert legacy.read_text() == '{"legacy": true}' and projects.list_projects(state) == []
    legacy.unlink()
    other = config / "projects/other.json"
    other.write_text(json.dumps({"tracker": definition["tracker"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="already owns"):
        registrations.register(state, definition, 0)
    assert not legacy.exists()


@pytest.mark.parametrize("published_files", [0, 1, 2, 3, 4])
def test_interrupted_publication_resumes_saved_intent_in_new_process(registration, monkeypatch, published_files):
    state, definition = registration
    original = native_registration.registration_io

    def interrupt(execution, project_id, **kwargs):
        if kwargs.get("publish"):
            for path in native_registration.registration_paths(project_id)[:published_files]:
                target = Path(execution["config_directory"]) / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(kwargs["files"][path]), encoding="utf-8")
            raise OSError("simulated process loss")
        return original(execution, project_id, **kwargs)

    monkeypatch.setattr(native_registration, "registration_io", interrupt)
    with pytest.raises(OSError, match="process loss"):
        registrations.register(state, definition, 0)
    pending = State(state.root).project("demo")
    assert pending["registration"]["status"] == "pending"
    with pytest.raises(ValueError, match="pending"):
        projects.bind(state, "demo", "memory", {"tool": "sqlite"}, 1)
    definition["checks"]["behavior"] = ["cannot-replace-intent"]
    with pytest.raises(ValueError, match="pending"):
        registrations.register(state, definition, 1)
    result = subprocess.run([sys.executable, "-m", "ergora", "--home", str(state.root), "project",
                             "resume-registration", "demo", "--revision", "1"], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    project = json.loads(result.stdout)
    assert project["registration"]["status"] == "published" and project["revision"] == 1
    assert project["registration"]["definition"]["checks"]["behavior"] != ["cannot-replace-intent"]
    monkeypatch.setattr(native_registration, "registration_io", original)
    assert registrations.status(State(state.root), "demo")["consistent"]


def test_completion_record_failure_and_drift_remain_visible_and_recoverable(registration, monkeypatch):
    state, definition = registration
    original = registrations._record

    def interrupt(path, value, **options):
        if path.name.endswith(".result.json"):
            raise OSError("completion record failed")
        return original(path, value, **options)

    monkeypatch.setattr(registrations, "_record", interrupt)
    with pytest.raises(OSError, match="completion record"):
        registrations.register(state, definition, 0)
    assert state.project("demo")["registration"]["status"] == "published"
    monkeypatch.setattr(registrations, "_record", original)
    registrations.resume(State(state.root), "demo", 1)
    path = Path(definition["execution"]["config_directory"]) / "policies/demo/scope.json"
    raw = '{"drift": true}'
    path.write_text(raw, encoding="utf-8")
    assert registrations.status(state, "demo")["files"]["policies/demo/scope.json"] == "differs"
    with pytest.raises(ValueError, match="conflict"):
        registrations.resume(state, "demo", 1)
    assert path.read_text() == raw


def test_equivalent_unowned_files_block_registration_before_reservation(registration):
    state, definition = registration
    prepared = registrations._prepare(state, definition, None)
    files = prepared["registration"]["files"]
    for relative in native_registration.registration_paths("demo")[1:]:
        path = Path(definition["execution"]["config_directory"]) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(files[relative], indent=4), encoding="utf-8")
    with pytest.raises(ValueError, match="no registration ownership marker"):
        registrations.register(state, definition, 0)
    assert projects.list_projects(state) == []
    assert not (state.root / "registrations").exists()
    assert not (Path(definition["execution"]["config_directory"]) / native_registration.registration_paths("demo")[0]).exists()


def test_registration_cannot_publish_files_larger_than_its_reader_limit(registration):
    state, definition = registration
    definition["checks"]["unused"] = ["echo", "x" * 1_048_576]
    with pytest.raises(ValueError, match="1 MiB read limit"):
        registrations.register(state, definition, 0)
    assert projects.list_projects(state) == []
    assert not (Path(definition["execution"]["config_directory"]) / "projects/demo.json").exists()


def test_recovery_intent_failure_leaves_database_unreserved(registration, monkeypatch):
    state, definition = registration

    def interrupt(*_args, **_options):
        raise OSError("intent record unavailable")

    monkeypatch.setattr(registrations, "_record", interrupt)
    with pytest.raises(OSError, match="intent record"):
        registrations.register(state, definition, 0)
    assert projects.list_projects(state) == []


def test_registration_rejects_another_git_root_unborn_and_symlink_projection(registration, tmp_path):
    state, definition = registration
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    subprocess.run(["git", "-C", str(unborn), "init"], check=True, capture_output=True)
    other = deepcopy(definition)
    other["repo"] = str(unborn)
    with pytest.raises(ValueError, match="baseline"):
        registrations.register(state, other, 0)
    projects.create(state, "demo", unborn)
    with pytest.raises(ValueError, match="same Git repository"):
        registrations.register(state, definition, 1)
    # A different control does not follow a policy directory symlink.
    config = Path(definition["execution"]["config_directory"])
    config.mkdir()
    target = tmp_path / "outside"
    target.mkdir()
    try:
        (config / "policies").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symlinks requires Windows developer mode / permission")
    with pytest.raises(ValueError, match="(?i)symlinks|escapes"):
        registrations.register(State(tmp_path / "other-control"), definition, 0)


def test_cli_and_api_register_equivalent_projects_and_reject_coerced_revisions(registration, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

    state, definition = registration
    path = tmp_path / "definition.json"
    path.write_text(json.dumps(definition), encoding="utf-8")
    result = subprocess.run([sys.executable, "-m", "ergora", "--home", str(state.root), "project", "register",
                             str(path), "--revision", "0"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    cli = json.loads(result.stdout)
    # Independent controls receive the same input after removing the first fixture publication.
    shutil.rmtree(definition["execution"]["config_directory"])
    with TestClient(create_app(tmp_path / "api-control"), base_url="http://127.0.0.1:8977") as client:
        headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
        for revision in (True, "0", -1):
            response = client.post("/api/project-registrations", json={"definition": definition, "revision": revision}, headers=headers)
            assert response.status_code == 422
        response = client.post("/api/project-registrations", json={"definition": definition, "revision": 0}, headers=headers)
        assert response.status_code == 200, response.text
        api = response.json()
        assert projects.effective_configuration(api) == projects.effective_configuration(cli)
        assert api["bindings"] == cli["bindings"]
        assert client.get("/api/projects/demo/registration").json()["consistent"]
        response = client.post("/api/projects/demo/registration/resume", json={"revision": 1}, headers=headers)
        assert response.status_code == 200


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink recovery journal check")
def test_registration_recovery_document_rejects_symlink_and_resume_rechecks_revision(registration, tmp_path, monkeypatch):
    state, definition = registration
    real = tmp_path / "journal.json"
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "journal-link.json"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        registrations._recovery_document(tmp_path, Path("journal-link.json"), 4096)

    project = registrations.register(state, definition, 0)
    orig_project = state.project
    calls = {"count": 0}

    def stale_inside_lock(project_id: str):
        calls["count"] += 1
        record = orig_project(project_id)
        if calls["count"] >= 2:
            return {**record, "revision": record["revision"] + 1}
        return record

    monkeypatch.setattr(state, "project", stale_inside_lock)
    with pytest.raises(ValueError, match="Project revision changed"):
        registrations.resume(state, project["id"], project["revision"])


def test_registration_record_retry_completes_parent_and_ancestor_fsync_before_sqlite(registration, monkeypatch):
    from ergora.storage import assets

    state, definition = registration
    project = registrations._prepare(state, definition, None)
    record, encoded = registrations._intent(None, project)
    original_journal = registrations._journal(state, project)
    journal_dir = original_journal.parent
    real_fsync = assets.fsync_directory
    fail_budget = {"remaining": 2}
    synced: list[Path] = []

    def flaky_fsync(directory: Path) -> None:
        if directory == journal_dir and fail_budget["remaining"] > 0:
            fail_budget["remaining"] -= 1
            raise OSError("simulated parent directory fsync failure")
        synced.append(directory)
        real_fsync(directory)

    monkeypatch.setattr(assets, "fsync_directory", flaky_fsync)
    # First attempt links the recovery file, then fails parent directory fsync before SQLite advances.
    with pytest.raises(OSError, match="parent directory fsync failure"):
        registrations._reserve(state, record, encoded)
    assert projects.list_projects(state) == []
    assert original_journal.is_file()
    original_bytes = original_journal.read_bytes()
    original_inode = original_journal.stat().st_ino

    # Second attempt with the exact same record must still fail while parent fsync fails (cannot bypass to SQLite).
    with pytest.raises(OSError, match="parent directory fsync failure"):
        registrations._reserve(state, record, encoded)
    assert projects.list_projects(state) == []
    assert original_journal.read_bytes() == original_bytes
    assert original_journal.stat().st_ino == original_inode

    # Third attempt succeeds, preserves the original operation identity/inode, and syncs parent + ancestors before SQLite.
    sqlite_seen_synced: list[list[Path]] = []
    real_transaction = state.transaction

    def tracked_transaction():
        sqlite_seen_synced.append(list(synced))
        return real_transaction()

    monkeypatch.setattr(state, "transaction", tracked_transaction)
    registrations._reserve(state, record, encoded)
    saved = state.project(project["id"])
    assert saved["registration"]["operation_id"] == project["registration"]["operation_id"]
    assert saved["registration"]["status"] == "pending"
    assert original_journal.read_bytes() == original_bytes
    assert original_journal.stat().st_ino == original_inode
    assert sqlite_seen_synced[0] == [journal_dir, state.root / "registrations", state.root]
