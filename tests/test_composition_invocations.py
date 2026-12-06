"""Independent leaf calls bind complete input and explicit native tool restrictions."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
from fixtures.presets_support import _selected_engineering_review, install_fixed_check_reviewer
from fixtures.review_support import make_restricted_composition_prepared
from fixtures.workflow_support import child, ref, write_bundle
from fixtures.workflow_support import definition as workflow_definition

import ergora.agents.backends as agent_backends
import ergora.agents.invocation as agents
import ergora.agents.runs as agent_runs
import ergora.configuration.bindings as bindings
import ergora.configuration.projects as projects
import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflows
import ergora.evidence.agent_sources as agent_sources
from ergora._paths import IMPORT_ROOT
from ergora.interfaces.cli import main
from ergora.runtime import processes
from ergora.storage.assets import canonical_json_bytes
from ergora.storage.state import State

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.mark.skipif(not hasattr(os, 'O_DIRECTORY'), reason='Durable graph recovery syncs POSIX directories')
def test_recoverable_graph_save_retries_the_run_directory_sync_once(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ergora.agents import graphs

    directory = tmp_path / 'run'
    directory.mkdir()
    target = directory.stat()
    original = os.fsync
    attempts = []

    def interrupt_first_run_directory_sync(descriptor):
        details = os.fstat(descriptor)
        if (details.st_dev, details.st_ino) == (target.st_dev, target.st_ino):
            attempts.append(descriptor)
            if len(attempts) == 1:
                raise InterruptedError('Directory sync was interrupted')
        original(descriptor)

    monkeypatch.setattr(os, 'fsync', interrupt_first_run_directory_sync)
    receipt = {'status': 'running'}
    owner = SimpleNamespace(directory=directory, receipt=receipt, recovery=True, check_owner=lambda: None)
    graphs._GraphRun.save(cast(graphs._GraphRun, owner))
    assert json.loads((directory / 'run.json').read_bytes()) == receipt
    first, second = attempts
    assert first == second


@pytest.mark.parametrize("preset,instance,effort", [
    ("training-optimization-specialists", "root/probe/inventory", "medium"),
    ("training-optimization-specialists", "root/specialists/kernels-compile", "high"),
    ("engineering-review-orthogonal", "root/architecture", "medium"),
    ("engineering-review-orthogonal", "root/correctness", "medium"),
])
def test_selected_specialist_floor_rejects_lower_override_before_any_native_call(
        tmp_path, monkeypatch, preset, instance, effort):
    state = State(tmp_path / "state")
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", str(repository)], capture_output=True, check=True)
    projects.create(state, "demo", repository)
    selected = workflows.install_preset(state, preset)["root"]
    root = workflows.get(state, selected["id"], selected["version"])["definition"]
    grant = {"schema_version": 1, "permissions": root["permissions"], "limits": root["limits"]}
    destination = tmp_path / "input"
    workflows.prepare_input(state.root, root["id"], root["version"], instance, grant,
                            b"Complete exact review source and original requirements.", destination, 1_000_000)
    monkeypatch.setattr(processes, "run", lambda *args, **kwargs: pytest.fail("Rejected review must not invoke a model"))
    with pytest.raises(ValueError, match="at least"):
        agent_runs.run_input(state, "demo", destination,
            binding_override={"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": effort})
    assert agent_runs.runs(state, "demo") == []


@pytest.fixture
def prepared(tmp_path):
    return make_restricted_composition_prepared(tmp_path)


@pytest.mark.parametrize('case', ['success', 'failed-first', 'result-budget', 'lost-outcome'])
def test_standalone_graph_executes_nested_ports_and_keeps_original_attempts(prepared, tmp_path, monkeypatch, capsys, case):
    from ergora.agents import graphs

    fail_first = case == 'failed-first'
    original_result = {'summary': 'Review', 'artifacts': {'response': 'Verified output'}, 'decision': 'approve'}
    if case == 'result-budget':
        single_result_bytes = len(json.dumps(original_result, sort_keys=True).encode('utf-8'))
        monkeypatch.setattr(graphs, 'RESULT_LIMIT', single_result_bytes + single_result_bytes//2)
    state, _, _ = prepared()
    child = workflows.get(state, 'structure-review', '1.0.0')
    root = child['definition']
    leaf = root['nodes'][0]
    draft = {**root, 'id': 'standalone-review', 'inputs': ['request'], 'outputs': {
        'joined': {'node': 'join', 'output': 'result'}, 'original': {'input': 'request'}}, 'nodes': [
        {'id': 'nested', 'ref': {'kind': 'workflow', 'id': root['id'], 'version': root['version'], 'digest': child['digest']},
         'depends_on': [], 'inputs': {'task': {'input': 'request'}}},
        {**leaf, 'id': 'followup', 'depends_on': ['nested'], 'inputs': {'task': {'node': 'nested', 'output': 'findings'}}},
        {'id': 'join', 'join': 'all', 'depends_on': ['nested', 'followup']},
    ]}
    workflows.revise(state, root['id'], root['version'], child['digest'], draft, publish=True)
    grant = {'schema_version': 1, 'permissions': draft['permissions'], 'limits': draft['limits']}
    manifest = tmp_path / 'manifest'
    selected = workflows.prepare_manifest(state.root, draft['id'], draft['version'], grant, manifest)
    inputs, destination = tmp_path / 'inputs.json', tmp_path / 'graph-run'
    supplied = {'requirement': '保留依赖', 'fail': fail_first}
    inputs.write_text(json.dumps({'request': supplied}), encoding='utf-8')
    if case == 'success':
        grant_path, route_path = tmp_path / 'grant.json', tmp_path / 'admission.json'
        grant_path.write_text(json.dumps(grant), encoding='utf-8')
        route_path.write_text(json.dumps({'route': 'standalone-graph', 'project': 'demo', 'revision': 1,
            'inputs': {'request': supplied}, 'max_prompt_bytes': 50000, 'timeout': 20,
            'manifest': str(manifest), 'manifest_digest': selected['digest']}), encoding='utf-8')
        invocation = ['--home', str(state.root), 'workflow', 'preview', draft['id'], draft['version']]
        compiled = []
        compile_input = workflows.compile_input

        def observe_compilation(comp, instance, *args, **kwargs):
            compiled.append(instance)
            return compile_input(comp, instance, *args, **kwargs)

        bind = graphs.bind_round_options
        selections = []

        def observe_binding(composition, inputs, options, **context):
            selections.append((options.route, options.manifest_digest, context["native"][1]["revision"]))
            return bind(composition, inputs, options, **context)

        with monkeypatch.context() as patch:
            patch.setattr(workflows, 'compile_input', observe_compilation)
            patch.setattr(graphs, 'bind_round_options', observe_binding)
            assert main([*invocation, '--grant', str(grant_path), '--admission', str(route_path)]) == 0
        assert selections == [('standalone', selected['digest'], 1)]
        assert compiled == ['root/nested/review']
        inspected = json.loads(capsys.readouterr().out)
        assert inspected['composition'] == workflows.inspect_manifest(manifest, material=True)['composition']
        admission = inspected['route_admission']
        assert admission['capability'] == {'route': 'standalone-graph', 'status': 'admitted'}
        assert admission['manifest_digest'] == selected['digest'] and admission['runtime_status'] == 'not_queried'
        assert {row['instance'] for row in admission['bindings']} == {'root/nested/review', 'root/followup'}
        assert all(row['mode'] == 'text-only' for row in admission['bindings'])
        assert not destination.exists() and agent_runs.runs(state, 'demo') == []
    script, call_log = tmp_path / 'provider.py', tmp_path / 'calls.jsonl'
    script.write_text('''import json, sys
from pathlib import Path
value = json.JSONDecoder().raw_decode(sys.stdin.read().split('Workflow task port (JSON value):\\n')[-1])[0]
with Path(sys.argv[2]).open('a', encoding='utf-8') as stream:
    stream.write(json.dumps(value) + '\\n')
if value.get('fail'):
    sys.exit(7)
Path(sys.argv[1]).write_text(json.dumps({'summary': 'Review', 'artifacts': {'response': 'Verified output'},
                                       'decision': 'approve'}), encoding='utf-8')
''', encoding='utf-8')
    original = agent_backends.CodexBackend.command

    def command(backend, request):
        argv, prompt = original(backend, request)
        assert argv[argv.index('--sandbox') + 1] == 'read-only'
        return [sys.executable, str(script), argv[argv.index('--output-last-message') + 1], str(call_log)], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', command)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)
    if case == 'lost-outcome':
        original_run = agent_runs.run_input

        def lose_outcome(*args, **kwargs):
            original_run(*args, **kwargs)
            raise OSError('Original leaf reply was lost')

        monkeypatch.setattr(agent_runs, 'run_input', lose_outcome)
    process_deadlines = []
    native = processes.run

    def observe(*args, **kwargs):
        process_deadlines.append(kwargs['deadline'])
        return native(*args, **kwargs)

    monkeypatch.setattr(processes, 'run', observe)
    argv = ['--home', str(state.root), 'workflow', 'run', 'demo', str(manifest),
            '--inputs', str(inputs), '--max-prompt-bytes', '150000', '--timeout', '20', '--directory', str(destination)]
    assert main([*argv, '--manifest-digest', 'f' * 64]) == 2
    assert not destination.exists() and not call_log.exists()
    capsys.readouterr()
    bound = [*argv, '--manifest-digest', selected['digest']]
    assert main(bound) == (0 if case in ('success', 'lost-outcome') else 1)
    receipt = json.loads(capsys.readouterr().out)
    assert json.loads((destination/'run.json').read_bytes()) == receipt
    assert receipt['manifest_digest'] == selected['digest'] and not receipt['formal_execution_authorized']
    assert workflows.inspect_manifest(destination/'manifest')['digest'] == selected['digest']
    calls = [json.loads(line) for line in call_log.read_text(encoding='utf-8').splitlines()]
    assert calls[0] == supplied and len(set(process_deadlines)) == 1
    if fail_first:
        assert receipt['status'] == 'failed' and 'outputs' not in receipt
        assert len(calls) == 1 and receipt['leaves'][0]['status'] == 'failed'
    elif case == 'result-budget':
        assert len(calls) == 2 and 'outputs' not in receipt
        assert receipt['status'] == 'failed' and 'remaining' in receipt['error']
    else:
        assert len(calls) == 2 and calls[1]['artifacts']['response'] == 'Verified output'
        assert receipt['outputs'] == {'joined': {'root/nested': {'findings': calls[1]},
                                                 'root/followup': {'result': calls[1]}}, 'original': supplied}
    assert [leaf['instance'] for leaf in receipt['leaves']] == (
        ['root/nested/review'] if fail_first else ['root/nested/review', 'root/followup'])
    for ordinal, leaf in enumerate(receipt['leaves'], 1):
        observed = agent_runs.inspect_run(state, 'demo', leaf['run_id'])
        assert observed['input']['digest'] == leaf['input_digest']
        original = destination / f"input-{ordinal}"
        snapshot = Path(observed['input']['path'])
        assert {p.name for p in original.iterdir()} == {p.name for p in snapshot.iterdir()} == {
            'prompt.txt', 'task.txt', 'request.json',
        }
        inventory = observed['input']['request']['attachment_inventory']
        assert observed['input']['inventory_root'] == str(destination) and inventory['manifest_sha256'] == selected['digest']
        assert all((destination / row['relative_path']).is_file() for row in inventory['files'].values())
        assert observed['input']['request']['input_origin'] == 'workflow-port'
    assert main(bound) == 2
    assert len(call_log.read_text(encoding='utf-8').splitlines()) == len(calls)


@pytest.mark.skipif(sys.platform != 'linux', reason='Historical direct-child stamps use Linux procfs')
@pytest.mark.parametrize('case', ['success', 'timeout', 'stop', 'missing-proc', 'unreadable-proc'])
def test_cli_observes_the_original_waited_graph_child(prepared, tmp_path, monkeypatch, capsys, case):
    state, _, _ = prepared()
    workflow = workflows.get(state, 'structure-review', '1.0.0')['definition']
    grant = {'schema_version': 1, 'permissions': workflow['permissions'], 'limits': workflow['limits']}
    manifest = tmp_path / 'manifest'
    frozen = workflows.prepare_manifest(state.root, workflow['id'], workflow['version'], grant, manifest)
    source, inputs, witnesses = tmp_path / 'child.py', tmp_path / 'inputs.json', tmp_path / 'witnesses'
    witnesses.mkdir()
    source.write_text('''import json, os, signal, sqlite3, sys, time
from pathlib import Path

result, witnesses, database = map(Path, sys.argv[1:])
task = json.JSONDecoder().raw_decode(sys.stdin.read().split('Workflow task port (JSON value):\\n')[-1])[0]
run_id = result.parent.name.removesuffix('.protocol')
with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as connection:
    row, = connection.execute('SELECT document FROM agent_runs WHERE id=?', (run_id,)).fetchone()
    run = json.loads(row)
assert run['status'] == 'running' and 'finished' not in run
assert 'process_start_receipt' not in run and 'process_start_sha256' not in run
pid = os.getpid()
fields = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()
stamp = {'pid': pid, 'start_ticks': fields[19],
         'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}
(witnesses / (run_id + '.json')).write_text(json.dumps(stamp), encoding='utf-8')
if task == 'stop':
    os.kill(os.getppid(), signal.SIGTERM)
if task in ('stop', 'timeout'):
    time.sleep(30)
result.write_text(json.dumps({'summary': task, 'artifacts': {'response': 'reviewed'},
                             'decision': 'approve'}), encoding='utf-8')
''', encoding='utf-8')
    original = agent_backends.CodexBackend.command

    def command(backend, request):
        argv, prompt = original(backend, request)
        result = argv[argv.index('--output-last-message') + 1]
        return [sys.executable, str(source), result, str(witnesses), str(state.root / 'ergora.sqlite3')], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', command)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)
    if case in ('missing-proc', 'unreadable-proc'):
        def fail_sample(_pid):
            error = FileNotFoundError if case == 'missing-proc' else PermissionError
            raise error('Controlled procfs read failure')
        monkeypatch.setattr(processes, '_process_stamp', fail_sample)

    cli = ['--home', str(state.root)]

    def run(task):
        directory = tmp_path / task
        inputs.write_text(json.dumps({'task': task}), encoding='utf-8')
        assert main([*cli, 'workflow', 'run', 'demo', str(manifest), '--manifest-digest', frozen['digest'],
                     '--inputs', str(inputs), '--directory', str(directory), '--max-prompt-bytes', '30000',
                     '--timeout', '5' if task == 'timeout' else '20']) == (1 if task in ('timeout', 'stop') else 0)
        receipt = json.loads(capsys.readouterr().out)
        leaf, = receipt['leaves']
        return directory, receipt, leaf

    directory, receipt, leaf = run(case)
    run_id = leaf['run_id']
    other = run('different-input')[2] if case == 'success' else None
    original_records = {item['id']: item for item in agent_runs.runs(state, 'demo')}
    assert set(original_records) == ({run_id, other['run_id']} if other is not None else {run_id})
    witnessed = {path.stem: json.loads(path.read_text()) for path in witnesses.iterdir()}
    assert witnessed.keys() == original_records.keys()
    expected_graph = {'timeout': 'timed_out', 'stop': 'cancelled'}.get(case, 'succeeded')
    assert receipt['status'] == expected_graph
    if case == 'timeout':
        assert leaf['status'] in ('timed_out', 'cancelled')
    else:
        assert leaf['status'] == expected_graph
    process = witnessed[run_id]
    try:
        current = processes.identity(process['pid'])
    except (OSError, ValueError):
        pass
    else:
        assert current != process

    def forbidden(*args, **kwargs):
        pytest.fail('Historical inspection must never dispatch or sample a live PID')

    for operation in ('run', 'identity', '_process_stamp'):
        monkeypatch.setattr(processes, operation, forbidden)

    def read_run():
        assert main([*cli, 'run', 'graph', 'leaf', 'demo', run_id]) == 0
        return json.loads(capsys.readouterr().out)

    receipt_bytes = (directory / 'run.json').read_bytes()
    observed = read_run()
    names = ('process_start_receipt', 'process_start_sha256')
    run_record = original_records[run_id]
    omitted = {name: value for name, value in run_record.items() if name not in names}
    assert observed['run'] == omitted
    start = observed['process_start']
    expected_start = {'missing-proc': 'missing', 'unreadable-proc': 'unknown'}.get(case, 'available')
    assert start['state'] == expected_start and start['available'] is (expected_start == 'available')
    if start['available']:
        assert start['kind'] == 'historical-direct-child-start' and start['process'] == process
        bound = original_records[run_id]['process_start_receipt']['binding']
        assert bound == {'run_id': run_id, 'project': 'demo', 'project_revision': receipt['project_revision'],
                         'input_digest': leaf['input_digest'], 'instance': leaf['instance'],
                         'preview_sha256': frozen['manifest']['preview_sha256'],
                         'prompt_sha256': observed['prompt']['sha256']}
        assert start['receipt_sha256'] == original_records[run_id]['process_start_sha256']
    assert observed['input']['digest'] == leaf['input_digest'] and observed['prompt']['input_compared']
    assert observed['result']['available'] == (expected_graph == 'succeeded')
    assert main([*cli, 'run', 'graph', 'inspect', 'demo', str(directory), '--manifest-digest', frozen['digest']]) == 0
    graph = json.loads(capsys.readouterr().out)
    assert graph['agent_attempts'][0]['original_run']['process_start'] == start
    assert graph['process_start'] == graph['stop_and_cleanup'] == 'unknown'
    assert read_run() == observed and (directory / 'run.json').read_bytes() == receipt_bytes
    assert {item['id']: item for item in agent_runs.runs(state, 'demo')} == original_records

    if case == 'success':
        assert other is not None
        other_record = original_records[other['run_id']]
        partial = {**omitted, names[0]: run_record[names[0]]}
        swapped = {**run_record, **{name: other_record[name] for name in names}}
        invalid = json.loads(json.dumps(run_record))
        invalid[names[0]]['observation']['process']['boot_id'] = '0' * 36
        invalid[names[1]] = agent_sources.sha(invalid[names[0]])
        escaped_surrogate = json.loads(json.dumps(run_record))
        escaped_surrogate[names[0]]['observation']['process']['boot_id'] = '\ud800'
        for modified, status in ((omitted, 'not_recorded'), (partial, 'missing'),
                                 (swapped, 'mismatch'), (invalid, 'invalid'), (escaped_surrogate, 'invalid')):
            stored = json.dumps(modified)
            with state.connect() as db:
                db.execute('UPDATE agent_runs SET document=? WHERE id=?', (stored, run_id))
            repeated = read_run()
            assert not repeated['process_start']['available'] and repeated['process_start']['state'] == status
            assert repeated['input']['available'] and repeated['prompt']['available']
            assert repeated['result'] == observed['result']
            assert repeated['run'] == omitted
            with state.connect() as db:
                assert db.execute('SELECT document FROM agent_runs WHERE id=?', (run_id,)).fetchone()[0] == stored
        with state.connect() as db:
            db.execute('UPDATE agent_runs SET document=? WHERE id=?', (json.dumps(run_record), run_id))
        saved_task = state.root / 'runs' / (run_id + '.input') / 'task.txt'
        task_bytes = saved_task.read_bytes()
        saved_task.write_bytes(b'changed task')
        repeated = read_run()
        assert not repeated['input']['available'] and not repeated['process_start']['available']
        assert repeated['process_start']['state'] == repeated['input']['state']
        assert repeated['prompt']['available'] and not repeated['prompt']['input_compared']
        assert repeated['result'] == observed['result']
        saved_task.write_bytes(task_bytes)
        prompt_file = state.root / 'runs' / (run_id + '.protocol') / 'prompt.txt'
        prompt_file.unlink()
        repeated = read_run()
        assert repeated['prompt']['state'] == repeated['process_start']['state'] == 'missing'
        assert repeated['result'] == observed['result']
        assert {path.stem: json.loads(path.read_text()) for path in witnesses.iterdir()} == witnessed


@pytest.fixture
def parallel_graph(prepared, tmp_path, monkeypatch):
    from ergora.agents.graphs import run_graph

    state, _, _ = prepared()
    base = workflows.get(state, 'structure-review', '1.0.0')
    definition = base['definition']
    leaf = definition['nodes'][0]
    source, witnesses = tmp_path/'provider.py', tmp_path/'witnesses'
    witnesses.mkdir()
    source.write_text('''import json, os, sys, time
from itertools import count
from pathlib import Path

result, witnesses = map(Path, sys.argv[1:])
task = json.JSONDecoder().raw_decode(sys.stdin.read().split('Workflow task port (JSON value):\\n')[-1])[0]
name = task.get('name', 'next')

def stamp(event):
    # The providers claim a shared event order even when their clock ticks are equal.
    for position in count():
        try:
            (witnesses.parent / f'event-{position}').touch(exist_ok=False)
        except FileExistsError:
            continue
        break
    path = witnesses / (name + '.' + event)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps([os.getpid(), position]), encoding='utf-8')
    temporary.replace(path)

stamp('started')
if 'wait_for' in task:
    end = time.monotonic() + 30
    while not (witnesses / task['wait_for']).exists():
        if time.monotonic() >= end:
            sys.exit(8)
        time.sleep(.01)
if task.get('trigger') == 'failure':
    sys.exit(7)
if task.get('trigger') == 'cancelled':
    (witnesses / 'stop').touch()
    time.sleep(15)
result.write_text(json.dumps({'summary': name, 'decision': 'approve',
                              'artifacts': {'response': json.dumps(task)}}), encoding='utf-8')
stamp('finished')
''', encoding='utf-8')
    original = agent_backends.CodexBackend.command

    def command(backend, request):
        argv, prompt = original(backend, request)
        return [sys.executable, str(source), argv[argv.index('--output-last-message') + 1], str(witnesses)], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', command)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)

    def run(project_cap, root_cap, nested_cap, case='success', *, setup_timeout=20):
        nested = {**definition, 'id': 'parallel-nested', 'limits': {**definition['limits'], 'concurrency': nested_cap},
                  'inputs': ['a', 'b'], 'outputs': {name: {'node': name, 'output': 'result'} for name in ('a', 'b')},
                  'nodes': [{**leaf, 'id': name, 'inputs': {'task': {'input': name}}} for name in ('a', 'b')]}
        child = workflows.revise(state, definition['id'], definition['version'], base['digest'], nested, publish=True)
        draft = {**definition, 'id': 'parallel-root', 'limits': {**definition['limits'], 'concurrency': root_cap},
                 'inputs': ['a', 'b', 'slow'], 'outputs': {'joined': {'node': 'join', 'output': 'result'}}, 'nodes': [
                     {'id': 'nested', 'ref': {'kind': 'workflow', 'id': nested['id'], 'version': nested['version'],
                                              'digest': child['digest']}, 'depends_on': [],
                      'inputs': {name: {'input': name} for name in nested['inputs']}},
                     {**leaf, 'id': 'slow', 'inputs': {'task': {'input': 'slow'}}},
                     {**leaf, 'id': 'next', 'depends_on': ['nested'],
                      'inputs': {'task': {'node': 'nested', 'output': 'b'}}},
                     {'id': 'join', 'join': 'all', 'depends_on': ['slow', 'next', 'nested']},
                 ]}
        if case == 'over-budget':
            draft['nodes'][1]['depends_on'] = ['nested']
        workflows.revise(state, definition['id'], definition['version'], base['digest'], draft, publish=True)
        grant = {'schema_version': 1, 'permissions': draft['permissions'],
                 'limits': {**draft['limits'], 'concurrency': project_cap}}
        manifest, directory = tmp_path/'manifest', tmp_path/'run'
        selected = workflows.prepare_manifest(state.root, draft['id'], draft['version'], grant, manifest)
        inputs = {name: {'name': name} for name in ('a', 'b', 'slow')}
        if min(project_cap, root_cap) == 2:
            inputs['slow']['wait_for'] = 'next.finished'
            if nested_cap == 2:
                inputs['a']['wait_for'] = 'b.started'
                inputs['b']['wait_for'] = 'a.started'
            else:
                inputs['a']['wait_for'] = 'slow.started'
        if case == 'timed_out':
            inputs['b']['wait_for'] = 'never.started'
        elif case in ('failure', 'cancelled'):
            inputs['b']['trigger'] = case
        elif case.startswith('reservation-'):
            inputs['a']['wait_for'] = 'release-a'
            if case == 'reservation-failure':
                inputs['a']['trigger'] = 'failure'
        receipt = run_graph(state, 'demo', manifest, selected['digest'], inputs, directory, 50_000,
                            (12 if os.name == 'nt' else 5) if case == 'timed_out' else setup_timeout,
                            stop_requested=lambda: (witnesses/'stop').exists())
        assert receipt == json.loads((directory/'run.json').read_bytes())
        assert len({leaf['run_id'] for leaf in receipt['leaves']}) == len(receipt['leaves'])
        return receipt, witnesses, state

    return run


@pytest.mark.parametrize('project_cap,root_cap,nested_cap', [(1, 2, 2), (2, 1, 2), (2, 2, 2), (2, 2, 1)])
def test_standalone_graph_runs_ready_leaves_within_every_scope(parallel_graph, project_cap, root_cap, nested_cap):
    receipt, witnesses, _ = parallel_graph(project_cap, root_cap, nested_cap)
    assert receipt['status'] == 'succeeded'
    assert len(receipt['leaves']) == 4
    joined = receipt['outputs']['joined']
    assert list(joined) == ['root/slow', 'root/next', 'root/nested']
    assert json.loads(joined['root/next']['result']['artifacts']['response']) == joined['root/nested']['b']
    positions = {path.name: json.loads(path.read_bytes())[1] for path in witnesses.iterdir()}
    events = sorted((position, 1 if name.endswith('.started') else -1) for name, position in positions.items())
    assert [position for position, _ in events] == list(range(2 * len(receipt['leaves'])))
    active, peak = 0, 0
    for _, change in events:
        active += change
        peak = max(active, peak)
    assert peak == min(project_cap, root_cap)
    assert positions['next.started'] > max(positions['a.finished'], positions['b.finished'])
    if peak == 2:
        assert positions['slow.started'] < positions['next.started'] < positions['slow.finished']
        nested_overlap = max(positions['a.started'], positions['b.started']) < min(positions['a.finished'], positions['b.finished'])
        assert nested_overlap == (nested_cap == 2)


@pytest.mark.parametrize('case', ['failure', 'cancelled', 'timed_out'])
def test_standalone_graph_stops_dispatch_and_drains_owned_leaves(parallel_graph, monkeypatch, case):
    from ergora.agents.graphs import _GraphRun

    original_save = _GraphRun.save

    def save(graph):
        if any(attempt['status'] == 'failed' for attempt in graph.receipt['leaves']):
            assert graph.should_stop()
        original_save(graph)

    monkeypatch.setattr(_GraphRun, 'save', save)
    receipt, witnesses, state = parallel_graph(2, 2, 1, case)
    assert receipt['status'] == ('failed' if case == 'failure' else case)
    assert 'outputs' not in receipt and not (witnesses/'next.started').exists()
    attempts = {leaf['instance'].rsplit('/', 1)[-1]: leaf for leaf in receipt['leaves']}
    assert attempts.keys() == {'a', 'b', 'slow'}
    for name, attempt in attempts.items():
        pid, _ = json.loads((witnesses/(name + '.started')).read_bytes())
        if os.name == 'posix':
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        observed = agent_runs.inspect_run(state, 'demo', attempt['run_id'])
        assert observed['run']['id'] == attempt['run_id']
        assert observed['run']['status'] == attempt['status']
        assert observed['input']['digest'] == attempt['input_digest']
        if name == 'a':
            assert attempt['status'] == 'succeeded'
            assert observed['result']['sha256'] == attempt['result_sha256']
        elif case == 'failure':
            assert attempt['status'] == ('failed' if name == 'b' else 'cancelled')
        else:
            assert attempt['status'] in ('cancelled', 'timed_out')


@pytest.fixture
def branch_completion(tmp_path):
    repository = tmp_path / 'repo'
    subprocess.run(['git', 'init', str(repository)], check=True, capture_output=True)
    state = State(tmp_path / 'state')
    projects.create(state, 'demo', repository)
    agent_definitions.import_bundle(state, EXAMPLES / 'composition/agents/development-preparer')
    inventory_record = workflows.import_bundle(state, EXAMPLES / 'composition/preparation-inventory')
    inventory = ref(inventory_record, 'workflow')
    inventory_definition = inventory_record['definition']
    permissions = inventory_definition['permissions']
    leaves = []
    selected = workflows.install_preset(state, 'engineering-review-orthogonal')['root']
    review = workflows.get(state, selected['id'], selected['version'])['definition']
    reviewers = {node['id']: node['ref'] for node in review['nodes'] if 'ref' in node}
    for name, reviewer in (('dependency', 'code-quality'), ('structure', 'architecture')):
        leaves.append({'id': name, 'ref': reviewers[reviewer],
                       'role': 'reviewer', 'review_requirement': 'required', 'permissions': permissions,
                       'depends_on': ['inventory'], 'inputs': {'task': {'node': 'inventory', 'output': 'result'}}})
    source, witnesses = tmp_path / 'workflow', tmp_path / 'witnesses'
    source.mkdir()
    witnesses.mkdir()
    provider = tmp_path / 'provider.py'
    provider.write_text(r'''import json
import os
from pathlib import Path
import sys
import time

path, directory, fault, mode = sys.argv[1:]
result, directory = Path(path), Path(directory)
request = json.loads((result.parent.with_suffix('.input') / 'request.json').read_bytes())
instance = request['instance']
witnesses = directory.with_name('witnesses')
name = instance.replace('/', '-')
task = json.JSONDecoder().raw_decode(sys.stdin.read().split('Workflow task port (JSON value):\n')[-1])[0]
started = witnesses / (name + '.started')
assert not started.exists(), f'Duplicate native start: {instance}'
staged = started.with_suffix('.pending')
staged.write_text(json.dumps({'pid': os.getpid(), 'task': task}), encoding='utf-8')
staged.replace(started)

def wait_for(condition):
    end = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < end
        time.sleep(.01)

if instance == 'root/dependency' and fault == 'exit':
    if mode == 'parallel':
        wait_for(lambda: (witnesses / 'root-structure.started').exists())
    raise SystemExit(7)
if instance == 'root/dependency' and fault == 'malformed':
    result.write_text('{}', encoding='utf-8')
    raise SystemExit(0)
if instance == 'root/structure' and mode == 'parallel':
    wait_for(lambda: (witnesses / 'dependency-failure-saved').exists())
if instance == 'root/structure' and mode == 'stop':
    wait_for(lambda: False)

document = {'summary': instance, 'artifacts': {'response': 'Original ' + instance}}
if instance in ('root/dependency', 'root/structure'):
    document['decision'] = 'approve'
result.write_text(json.dumps(document), encoding='utf-8')
''', encoding='utf-8')
    coordinator = tmp_path / 'coordinator.py'
    coordinator.write_text(r'''from pathlib import Path
import signal
import sys

from ergora.agents import backends, graphs
from ergora.interfaces.cli import main

provider, path, fault, mode, cut = sys.argv[1:6]
directory = Path(path)
original_command = backends.CodexBackend.command
def command(backend, request):
    argv, prompt = original_command(backend, request)
    assert argv[argv.index('--sandbox') + 1] == 'read-only'
    result = argv[argv.index('--output-last-message') + 1]
    return [sys.executable, provider, result, path, fault, mode], prompt
backends.CodexBackend.command = command
backends.CodexBackend.check_invocation = lambda self: None

def before_observation(self, ticket, outcome):
    if ticket.path == 'root/dependency' and outcome.result()['status'] == 'failed':
        hold()
    return original_settle(self, ticket, outcome)

def after_observation(self):
    original_save(self)
    if self.receipt['status'] == 'incomplete' and any(
            attempt['instance'] == 'root/dependency' and attempt['status'] == 'failed'
            for attempt in self.receipt['leaves']):
        if mode == 'parallel':
            (directory.with_name('witnesses') / 'dependency-failure-saved').touch()
        if cut == 'after':
            hold()

def hold():
    directory.with_name('interrupted').touch(exist_ok=False)
    signal.pause()

original_settle, original_save = graphs._GraphRun.settle_node, graphs._GraphRun.save
if cut == 'before':
    graphs._GraphRun.settle_node = before_observation
elif cut == 'after' or mode == 'parallel':
    graphs._GraphRun.save = after_observation
raise SystemExit(main(sys.argv[6:]))
''', encoding='utf-8')
    directory = tmp_path / 'run'
    inputs = tmp_path / 'inputs.json'
    inputs.write_text('{"task":{"request":"Assess the architecture and dependency boundary."}}', encoding='utf-8')
    env = {name: os.environ[name] for name in ('PATH', 'SYSTEMROOT', 'TMP', 'TEMP', 'TMPDIR') if name in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path),
               PYTHONPATH=str(IMPORT_ROOT), PYTHONDONTWRITEBYTECODE='1')

    def commands(policy, fault, *, mode='serial', recoverable=False):
        limits = {**inventory_definition['limits'], 'concurrency': 2 if mode == 'parallel' else 1}
        definition = {'schema_version': 1, 'id': 'branch-completion', 'version': '1.0.0',
                      'description': 'Read-only architecture feedback with an optional paired review.',
                      'resources': [], 'permissions': permissions, 'limits': limits, 'inputs': ['task'],
                      'outputs': {'structure': {'node': 'structure', 'output': 'result'},
                                  'review': {'node': 'gather', 'output': 'result'}},
                      'nodes': [{'id': 'inventory', 'ref': inventory, 'depends_on': [],
                                 'inputs': {'task': {'input': 'task'}}}, *leaves,
                                {'id': 'gather', 'join': 'all', 'depends_on': ['dependency', 'structure']}]}
        if policy != 'default':
            definition['completion'] = {'continue_after_failure': ['dependency'],
                                        'optional_outputs': ['review'] if policy == 'optional' else []}
        (source / 'workflow.json').write_text(json.dumps(definition), encoding='utf-8')
        workflows.import_bundle(state, source)
        manifest = tmp_path / 'manifest'
        grant = {'schema_version': 1, 'permissions': permissions, 'limits': limits}
        selected = workflows.prepare_manifest(state.root, definition['id'], definition['version'], grant, manifest)
        selector = ['--manifest-digest', selected['digest']]
        start = ['workflow', 'run', 'demo', str(manifest), *selector,
                 '--inputs', str(inputs), '--max-prompt-bytes', '200000', '--timeout', '45']
        if recoverable:
            start.append('--recoverable')
        common = ['demo', str(directory), *selector]
        def command(cut, args, run_directory=directory):
            return [sys.executable, str(coordinator), str(provider), str(run_directory), fault, mode, cut,
                    '--home', str(state.root), *args]
        def launch(cut='none', *, run_directory=directory):
            return command(cut, [*start, '--directory', str(run_directory)], run_directory)
        return launch, command('none', ['run', 'graph', 'recover', *common]), command('none', ['run', 'graph', 'inspect', *common])

    return state, directory, witnesses, env, commands


@pytest.mark.parametrize('policy,fault,mode,expected', [
    ('optional', 'none', 'serial', 'succeeded'),
    ('optional', 'exit', 'serial', 'succeeded'),
    ('optional', 'exit', 'parallel', 'succeeded'),
    ('required', 'exit', 'serial', 'failed'),
    ('default', 'exit', 'serial', 'failed'),
    ('optional', 'malformed', 'serial', 'failed'),
])
def test_branch_completion_uses_the_frozen_required_output(branch_completion, policy, fault, mode, expected):
    state, directory, witnesses, env, commands = branch_completion
    start, _, inspect = commands(policy, fault, mode=mode)
    result = subprocess.run(start(), env=env, capture_output=True, text=True, timeout=35)
    assert result.returncode == (0 if expected == 'succeeded' else 1), (result.stderr, result.stdout)
    receipt = json.loads((directory / 'run.json').read_bytes())
    assert receipt['status'] == expected
    attempts = {leaf['instance']: leaf for leaf in receipt['leaves']}
    dependency = attempts['root/dependency']
    original = agent_runs.inspect_run(state, 'demo', dependency['run_id'])
    assert original['run']['returncode'] == (7 if fault == 'exit' else 0)

    if policy == 'default' or fault == 'malformed':
        assert 'original_failure' not in dependency
        assert 'root/structure' not in attempts
        assert not (witnesses / 'root-structure.started').exists()
        assert 'outputs' not in receipt
        return
    structure = agent_runs.inspect_run(state, 'demo', attempts['root/structure']['run_id'])
    assert structure['run']['status'] == 'succeeded'
    assert structure['result']['sha256'] == attempts['root/structure']['result_sha256']
    if fault == 'exit':
        assert dependency['status'] == 'failed' and dependency['input_digest'] == original['input']['digest']
        assert dependency['original_failure']['returncode'] == 7
        assert json.loads((witnesses / 'root-dependency.started').read_bytes())['task'] == json.loads(
            (witnesses / 'root-structure.started').read_bytes())['task']
    if policy == 'required':
        assert 'outputs' not in receipt and 'review' in receipt['error']
        return
    assert receipt['outputs']['structure'] == structure['result']['document']
    if fault == 'none':
        assert list(receipt['outputs']) == ['structure', 'review']
        assert 'unavailable_outputs' not in receipt
        return
    assert set(receipt['outputs']) == {'structure'}
    omitted = {'review': {'producer': 'root/gather', 'blocked_by': ['root/dependency']}}
    assert receipt['unavailable_outputs'] == omitted
    (directory / 'reservation-1.json').write_text('Unrelated fixture file', encoding='utf-8')
    result = subprocess.run(inspect, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    observation = json.loads(result.stdout)
    assert observation['unavailable_outputs'] == {'review': {**omitted['review'], 'reason_state': 'corroborated'}}
    observed_failure = next(item for item in observation['agent_attempts'] if item['instance'] == 'root/dependency')
    assert observed_failure['original_reservation'] == {'state': 'not_applicable'}
    gather = next(item for item in observation['nodes'] if item['instance'] == 'root/gather')
    assert gather['blocked_by'] == ['root/dependency']
    if mode == 'serial':
        receipt['unavailable_outputs']['review']['blocked_by'] = ['root/structure']
        (directory / 'run.json').write_text(json.dumps(receipt), encoding='utf-8')
        rejected = subprocess.run(inspect, env=env, capture_output=True, text=True, timeout=10)
        assert rejected.returncode == 2 and 'original workflow branch outcomes' in rejected.stderr


@pytest.mark.skipif(sys.platform != 'linux', reason='Recoverable graph reservations require Linux/WSL2')
def test_branch_completion_corroborates_its_own_reservation(branch_completion):
    state, directory, witnesses, env, commands = branch_completion
    start, _, inspect = commands('optional', 'exit', recoverable=True)
    other = directory.with_name('other') / 'run'
    other.with_name('witnesses').mkdir(parents=True)
    for target in (directory, other):
        completed = subprocess.run(start(run_directory=target), env=env, capture_output=True, text=True, timeout=35)
        assert completed.returncode == 0, completed.stderr
    receipt_path = directory / 'run.json'
    reservation_path = directory / 'reservation-4.json'
    recovery_path = directory / 'recovery.json'
    original_receipt, original_reservation, original_recovery = (
        file.read_bytes() for file in (receipt_path, reservation_path, recovery_path))
    receipt = json.loads(original_receipt)
    foreign = json.loads((other / 'run.json').read_bytes())['leaves'][3]
    dependency = receipt['leaves'][3]
    assert foreign['instance'] == dependency['instance'] == 'root/dependency'
    assert foreign['input_digest'] == dependency['input_digest'] and foreign['run_id'] != dependency['run_id']
    assert all(leaf['status'] == 'failed' and leaf['original_failure']['returncode'] == 7
               for leaf in (foreign, dependency))
    reviewed_runs = {item['id']: item for item in agent_runs.runs(state, 'demo')}
    assert len(reviewed_runs) == 10 and len(list(witnesses.glob('*.started'))) == 5

    def readback(reason_state, reservation_state):
        before = receipt_path.read_bytes()
        observed = subprocess.run(inspect, env=env, capture_output=True, text=True, timeout=10)
        assert observed.returncode == 0, observed.stderr
        result = json.loads(observed.stdout)
        omission = receipt['unavailable_outputs']['review']
        assert result['unavailable_outputs']['review'] == {**omission, 'reason_state': reason_state}
        leaf = result['agent_attempts'][3]
        assert leaf['original_reservation']['state'] == reservation_state
        assert leaf['original_run']['original_failure']['state'] == 'corroborated'
        assert receipt_path.read_bytes() == before

    receipt['leaves'][3] = foreign
    receipt_path.write_text(json.dumps(receipt), encoding='utf-8')
    readback('mismatch', 'mismatch')
    assert reservation_path.read_bytes() == original_reservation

    # Even an internally consistent copied row and witness cannot change the original graph's allocated run ID.
    witness = {**json.loads(original_reservation), 'run_id': foreign['run_id']}
    reservation_path.write_bytes(agent_sources.encode(witness) + b'\n')
    readback('mismatch', 'mismatch')

    receipt_path.write_bytes(original_receipt)
    readback('mismatch', 'mismatch')
    reservation_path.unlink()
    readback('receipt-reported', 'missing')
    reservation_path.write_bytes(original_reservation)

    recovery_path.write_text(json.dumps({**json.loads(original_recovery), 'authority_sha256': '0' * 64}),
                             encoding='utf-8')
    readback('mismatch', 'mismatch')
    recovery_path.write_bytes(original_recovery)

    owner = directory / '.owner.lock'
    retained_owner = directory / '.retained-owner'
    partial = json.loads(original_receipt)
    del partial['recovery_sha256']
    partial['leaves'][3] = foreign
    owner.rename(retained_owner)
    recovery_path.unlink()
    receipt_path.write_text(json.dumps(partial), encoding='utf-8')
    try:
        assert reservation_path.read_bytes() == original_reservation
        readback('mismatch', 'mismatch')
    finally:
        receipt_path.write_bytes(original_receipt)
        recovery_path.write_bytes(original_recovery)
        retained_owner.rename(owner)

    readback('corroborated', 'corroborated')
    assert {item['id']: item for item in agent_runs.runs(state, 'demo')} == reviewed_runs
    assert len(list(witnesses.glob('*.started'))) == 5


def wait_for_graph_witness(path, coordinator):
    import time

    cutoff = time.monotonic() + 15
    while not path.exists() and coordinator.poll() is None and time.monotonic() < cutoff:
        time.sleep(.01)
    assert path.exists() and coordinator.poll() is None


@pytest.mark.skipif(sys.platform != 'linux', reason='Recoverable graph signal handling requires Linux/WSL2')
@pytest.mark.parametrize('policy,fault', [('optional', 'exit'), ('default', 'none')])
def test_branch_completion_stop_fences_the_original_graph(branch_completion, policy, fault):
    import signal

    state, directory, witnesses, env, commands = branch_completion
    start, resume, _ = commands(policy, fault, mode='stop', recoverable=True)
    with subprocess.Popen(start(), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as coordinator:
        try:
            started = witnesses / 'root-structure.started'
            wait_for_graph_witness(started, coordinator)
            coordinator.send_signal(signal.SIGTERM)
            _, stderr = coordinator.communicate(timeout=10)
        finally:
            if coordinator.poll() is None:
                coordinator.kill()
                coordinator.communicate(timeout=10)
        assert coordinator.returncode == 1, stderr
    receipt_bytes = (directory / 'run.json').read_bytes()
    receipt = json.loads(receipt_bytes)
    assert receipt['status'] == 'cancelled' and {'outputs', 'unavailable_outputs'}.isdisjoint(receipt)
    assert json.loads((directory / 'stop.json').read_bytes()) == {'status': 'cancelled'}
    dependency, structure = receipt['leaves'][-2:]
    assert dependency['status'] == ('failed' if policy == 'optional' else 'succeeded')
    if policy == 'optional':
        assert dependency['original_failure']['returncode'] == 7
    assert structure['status'] == 'cancelled'
    assert agent_runs.inspect_run(state, 'demo', structure['run_id'])['run']['status'] == 'cancelled'
    with pytest.raises(ProcessLookupError):
        os.kill(json.loads(started.read_bytes())['pid'], 0)
    refused = subprocess.run(resume, env=env, capture_output=True, text=True, timeout=10)
    assert refused.returncode == 2 and 'explicitly stopped graph cannot resume' in refused.stderr
    assert (directory / 'run.json').read_bytes() == receipt_bytes
    assert len(list(witnesses.glob('*.started'))) == 5


@pytest.mark.skipif(sys.platform != 'linux', reason='Original recoverable graph process loss requires Linux/WSL2')
@pytest.mark.parametrize('cut', ['before', 'after'])
def test_branch_completion_recovers_the_original_failure(branch_completion, cut):
    import signal

    state, directory, witnesses, env, commands = branch_completion
    start, resume, inspect = commands('optional', 'exit', recoverable=True)
    with subprocess.Popen(start(cut), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as coordinator:
        try:
            wait_for_graph_witness(directory.with_name('interrupted'), coordinator)
        finally:
            if coordinator.poll() is None:
                coordinator.kill()
            coordinator.communicate(timeout=10)
        assert coordinator.returncode == -signal.SIGKILL
    earlier_bytes = (directory / 'run.json').read_bytes()
    earlier = json.loads(earlier_bytes)
    authority = (directory / 'recovery.json').read_bytes()
    reservation = (directory / 'reservation-4.json').read_bytes()
    dependency = earlier['leaves'][-1]
    assert dependency['instance'] == 'root/dependency'
    original = agent_runs.inspect_run(state, 'demo', dependency['run_id'])
    assert dependency['status'] == ('attempted' if cut == 'before' else 'failed')
    assert original['run']['status'] == 'failed' and original['run']['returncode'] == 7
    assert not (witnesses / 'root-structure.started').exists()
    if cut == 'after':
        run_id = dependency['run_id']
        with state.connect() as db:
            stored, = db.execute('SELECT document FROM agent_runs WHERE id=?', (run_id,)).fetchone()
            changed = {**json.loads(stored), 'returncode': 8}
            db.execute('UPDATE agent_runs SET document=? WHERE id=?', (json.dumps(changed), run_id))
        try:
            refused = subprocess.run(resume, env=env, capture_output=True, text=True, timeout=10)
            assert refused.returncode == 2 and 'matching original ordinary failure evidence' in refused.stderr
            assert (directory / 'run.json').read_bytes() == earlier_bytes
            assert not (witnesses / 'root-structure.started').exists()
            observed = subprocess.run(inspect, env=env, capture_output=True, text=True, timeout=10)
            assert observed.returncode == 0, observed.stderr
            attempted = json.loads(observed.stdout)['agent_attempts'][-1]
            assert attempted['original_run']['original_failure']['state'] == 'mismatch'
        finally:
            with state.connect() as db:
                db.execute('UPDATE agent_runs SET document=? WHERE id=?', (stored, run_id))
    resumed = subprocess.run(resume, env=env, capture_output=True, text=True, timeout=20)
    assert resumed.returncode == 0, resumed.stderr
    receipt = json.loads((directory / 'run.json').read_bytes())
    retained = receipt['leaves'][-2]
    assert receipt['status'] == 'succeeded' and receipt['leaves'][-1]['instance'] == 'root/structure'
    assert {key: retained[key] for key in ('instance', 'run_id', 'input_digest')} == {
        key: dependency[key] for key in ('instance', 'run_id', 'input_digest')}
    assert retained['status'] == 'failed' and retained['original_failure']['returncode'] == 7
    assert receipt['leaves'][:3] == earlier['leaves'][:3]
    assert (directory / 'recovery.json').read_bytes() == authority
    assert (directory / 'reservation-4.json').read_bytes() == reservation
    assert agent_runs.inspect_run(state, 'demo', dependency['run_id']) == original
    assert len(list(witnesses.glob('*.started'))) == 5


@pytest.mark.parametrize('condition,terminal,error', [
    ('failure', 'failed', 'Workflow leaf root/nested/a reported failed'),
    ('stop', 'cancelled', 'Workflow interrupted'),
    ('budget', 'failed', 'Workflow has no remaining result bytes'),
])
def test_standalone_graph_rechecks_admission_after_saving_an_attempt(
        parallel_graph, tmp_path, monkeypatch, condition, terminal, error):
    from ergora.agents import graphs

    if condition == 'budget':
        task = {'name': 'a', 'wait_for': 'release-a'}
        result = {'summary': 'a', 'decision': 'approve', 'artifacts': {'response': json.dumps(task)}}
        monkeypatch.setattr(graphs, 'RESULT_LIMIT', len(json.dumps(result).encode('utf-8')))
    previous_status = {'failure': 'failed', 'stop': 'cancelled', 'budget': 'succeeded'}[condition]
    witnesses = tmp_path/'witnesses'
    original_save = graphs._GraphRun.save
    reservations = []

    def save(graph):
        leaves = graph.receipt['leaves']
        if len(leaves) == 2 and leaves[-1]['instance'] == 'root/nested/b' and not reservations:
            assert len(json.loads((graph.directory/'run.json').read_bytes())['leaves']) == 1
            reservations.append(leaves[-1].copy())
            if condition == 'stop':
                (witnesses/'stop').touch()
            else:
                (witnesses/'release-a').touch()
                first, = graph.frame.active
                assert first.result(timeout=10)['status'] == previous_status
        original_save(graph)

    monkeypatch.setattr(graphs._GraphRun, 'save', save)
    receipt, witnesses, state = parallel_graph(2, 2, 2, 'reservation-' + condition)
    assert receipt['status'] == terminal and receipt['error'] == error
    first, skipped = receipt['leaves']
    reservation, = reservations
    assert reservation['status'] == 'attempted'
    assert skipped == {**reservation, 'status': 'not_dispatched'}
    assert first['status'] == previous_status
    assert {job['id'] for job in agent_runs.runs(state, 'demo')} == {first['run_id']}
    assert not (witnesses/'b.started').exists()


def test_standalone_graph_charges_parallel_results_to_one_budget(parallel_graph, monkeypatch):
    from ergora.agents import graphs

    monkeypatch.setattr(graphs, 'RESULT_LIMIT', 180)
    receipt, witnesses, state = parallel_graph(2, 2, 2, 'over-budget')
    assert receipt['status'] == 'failed' and 'remaining' in receipt['error']
    assert 'outputs' not in receipt
    assert {path.name for path in witnesses.iterdir()} == {'a.started', 'a.finished', 'b.started', 'b.finished'}
    assert [leaf['instance'] for leaf in receipt['leaves']] == ['root/nested/a', 'root/nested/b']
    original_sizes = []
    for attempt in receipt['leaves']:
        original = agent_runs.inspect_run(state, 'demo', attempt['run_id'])['result']
        assert original['sha256'] == attempt['result_sha256']
        original_sizes.append(original['bytes'])
    assert max(original_sizes) <= 180 < sum(original_sizes)


def _assert_graph_port_bundle(directory, task, *, scoped):
    prepared = workflows.inspect_input(directory, material=True)
    request = prepared['request']
    raw = json.dumps(task, ensure_ascii=False, separators=(',', ':')).encode()
    assert (directory / 'task.txt').read_bytes() == raw
    assert request['task_sha256'] == hashlib.sha256(raw).hexdigest()
    assert request.get('leaf_scope_note', False) is scoped
    leaf = next(node for node in prepared['composition']['instances'] if node['path'] == request['instance'])
    note = workflows.LEAF_SCOPE_NOTE if scoped else ''
    prompt = (directory / 'prompt.txt').read_bytes()
    label = (note + 'Workflow task port (JSON value):\n').encode()
    if 'shared_task_bytes' in request:
        assert request['shared_task_bytes'] == len(raw)
        assert label + raw in prompt
        for resource in leaf['resources']:
            assert resource['text'].encode() in prompt
    else:
        assert prompt == leaf['prompt'].encode() + b'\n\n' + label + raw


@pytest.mark.skipif(sys.platform != 'linux', reason='Recoverable standalone graphs require Linux/WSL2')
@pytest.mark.parametrize('case', ['resume', 'archived-rendering', 'lost-outcome', 'unknown', 'expired', 'clock', 'project', 'result-budget',
                                  'route-before', 'route-after', 'route-none'])
def test_standalone_graph_resume_retains_the_original_work(prepared, tmp_path, case):
    import signal
    import time

    state, _, _ = prepared()
    base = workflows.get(state, 'structure-review', '1.0.0')
    definition = base['definition']
    choice = {'route-before': 'dependency', 'route-after': 'structure', 'route-none': 'none'}.get(case)
    if choice is not None:
        draft = _conditional_draft(definition)
    else:
        leaf = {**definition['nodes'][0], 'review_requirement': 'required'}
        draft = {**definition, 'schema_version': 1, 'id': 'resume-review', 'inputs': ['task'],
                 'nodes': [{**leaf, 'id': 'first', 'inputs': {'task': {'input': 'task'}}},
                           {**leaf, 'id': 'second', 'depends_on': ['first'],
                            'inputs': {'task': {'node': 'first', 'output': 'result'}}}],
                 'outputs': {'result': {'node': 'second', 'output': 'result'}}}
    workflows.revise(state, definition['id'], definition['version'], base['digest'], draft, publish=True)
    grant = {'schema_version': 1, 'permissions': draft['permissions'], 'limits': draft['limits']}
    manifest, directory = tmp_path / 'manifest', tmp_path / 'graph'
    selected = workflows.prepare_manifest(state.root, draft['id'], draft['version'], grant, manifest)
    inputs, calls, gate = (tmp_path / name for name in ('inputs.json', 'calls.jsonl', 'interrupted'))
    task = ({'choice': choice} if choice is not None else
            {'request': 'Review the exact source and carry the original result to the next review.'})
    inputs.write_text(json.dumps({'task': task}), encoding='utf-8')
    result_limit = 1200 if case == 'result-budget' else None
    timeout = 7 if case == 'expired' else 45

    # Probe only the selected lifecycle boundary. The CLI, graph owner and Agent
    # process are real. No coordinator hook is installed on the resume command.
    coordinator = r'''
import json
import os
from pathlib import Path
import signal
import sys

from ergora.agents import backends, graphs
from ergora.interfaces.cli import main
from ergora.runtime import budget_clock, processes

case, checkpoint, clock_jump, gate, calls = sys.argv[1:6]
gate = Path(gate)
model = r"""
import json
from pathlib import Path
import sys

target, calls, case = sys.argv[1:]
task = json.JSONDecoder().raw_decode(sys.stdin.read().split('Workflow task port (JSON value):\n')[-1])[0]
label = 'first' if 'request' in task or 'choice' in task else 'second'
result = {'summary': label, 'decision': 'approve',
          'artifacts': {'response': 'x' * 700 if case == 'result-budget' else 'Review fixture'}}
if 'choice' in task:
    result['artifacts']['route'] = task['choice']
with Path(calls).open('a', encoding='utf-8') as stream:
    stream.write(json.dumps({'task': task, 'result': result}) + '\n')
Path(target).write_text(json.dumps(result), encoding='utf-8')
"""
command = backends.CodexBackend.command
def controlled(backend, request):
    argv, prompt = command(backend, request)
    assert argv[argv.index('--sandbox') + 1] == 'read-only'
    return [sys.executable, '-c', model, argv[argv.index('--output-last-message') + 1], calls, case], prompt

backends.CodexBackend.command = controlled
backends.CodexBackend.check_invocation = lambda self: None
if case == 'archived-rendering' and checkpoint != 'none':
    # Create a historical opening before its authority hash and first reservation are written.
    preflight = graphs.preflight_graph
    def historical_opening(*args, **kwargs):
        encoded, fixed, options = preflight(*args, **kwargs)
        del options['render_policy']
        return encoded, fixed, options
    graphs.preflight_graph = historical_opening
if case == 'result-budget':
    graphs.RESULT_LIMIT = 1200
if clock_jump == 'jump':
    current_clock = budget_clock._clock
    def discontinuity():
        boot, ticks = current_clock()
        return boot, ticks + 120_000_000_000
    budget_clock._clock = discontinuity

def hold(phase):
    ready = gate.with_suffix('.pending')
    witness = {'phase': phase, 'owner': processes.identity(os.getpid())}
    ready.write_text(json.dumps(witness), encoding='utf-8')
    ready.replace(gate)
    signal.pause()
    raise AssertionError('Fixture should terminate its original coordinator')

if checkpoint == 'successor':
    dispatch = graphs._GraphRun.reserve_leaf
    def before_successor(self, node, task):
        if node['path'] == 'root/second':
            assert self.receipt['leaves'][0]['status'] == 'succeeded'
            hold('successor')
        return dispatch(self, node, task)
    graphs._GraphRun.reserve_leaf = before_successor
elif checkpoint == 'reserved':
    save = graphs._GraphRun.save
    def retain_prior_progress(self):
        if self.receipt['leaves']:
            previous = (self.directory / 'run.json').read_bytes()
            gate.with_name('stale-run.json').write_bytes(previous)
        return save(self)
    graphs._GraphRun.save = retain_prior_progress
    admit = graphs._GraphRun.check_leaf_admission
    def before_submit(self):
        settled = admit(self)
        if self.receipt['leaves'] and self.receipt['leaves'][0]['status'] == 'attempted':
            hold('reserved')
        return settled
    graphs._GraphRun.check_leaf_admission = before_submit
elif checkpoint == 'lost':
    settle = graphs._GraphRun.settle_node
    def before_receipt(self, ticket, outcome):
        if outcome.result()['status'] == 'succeeded':
            hold('lost')
        return settle(self, ticket, outcome)
    graphs._GraphRun.settle_node = before_receipt
elif checkpoint in ('before-choice', 'after-choice'):
    choose = graphs._GraphRun.choose_agent
    def around_choice(self, node, source):
        assert self.receipt['leaves'][0]['status'] == 'succeeded'
        if checkpoint == 'before-choice':
            hold(checkpoint)
        result = choose(self, node, source)
        hold(checkpoint)
        return result
    graphs._GraphRun.choose_agent = around_choice

raise SystemExit(main(sys.argv[6:]))
'''
    env = dict(os.environ, PYTHONPATH=str(IMPORT_ROOT), PYTHONDONTWRITEBYTECODE='1')
    checkpoint = {'unknown': 'reserved', 'lost-outcome': 'lost', 'route-before': 'before-choice',
                  'route-after': 'after-choice', 'route-none': 'after-choice'}.get(case, 'successor')

    def command(operation, *args, hook='none', clock='actual', home=None):
        return [sys.executable, '-P', '-c', coordinator, case, hook, clock, str(gate), str(calls),
                '--home', str(state.root if home is None else home), *operation, *args]

    common = ['demo', str(directory), '--manifest-digest', selected['digest']]
    original_cli = command(('workflow', 'run'), 'demo', str(manifest), '--manifest-digest', selected['digest'],
        '--inputs', str(inputs), '--max-prompt-bytes', '50000', '--timeout', str(timeout),
        '--directory', str(directory), '--recoverable', hook=checkpoint)

    def resume(*, clock='actual', home=None):
        return subprocess.run(command(('run', 'graph', 'recover'), *common, clock=clock, home=home), env=env,
                              capture_output=True, text=True, timeout=15)

    receipt_path, recovery = directory / 'run.json', directory / 'recovery.json'
    original = subprocess.Popen(original_cli, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        cutoff = time.monotonic() + 12
        while not gate.exists() and original.poll() is None and time.monotonic() < cutoff:
            time.sleep(.01)
        if not gate.exists():
            if original.poll() is None:
                original.kill()
            stdout, stderr = original.communicate(timeout=5)
            pytest.fail(f'Coordinator missed its interruption point: {(stdout, stderr)!r}')
        witness = json.loads(gate.read_bytes())
        assert witness == {'phase': checkpoint, 'owner': processes.identity(original.pid)}
        original_receipt, original_budget = receipt_path.read_bytes(), recovery.read_bytes()
        saved = json.loads(original_receipt)
        first, = saved['leaves']
        assert saved['status'] == 'incomplete' and first['instance'] == ('root/analyze' if choice is not None else 'root/first')
        assert not (directory / 'input-2').exists()
        assert first['status'] == ('attempted' if checkpoint in ('reserved', 'lost') else 'succeeded')
        assert len(saved.get('route_decisions', [])) == (1 if checkpoint == 'after-choice' else 0)
        if case == 'unknown':
            assert not calls.exists() and agent_runs.runs(state, 'demo') == []
        else:
            original_run = agent_runs.inspect_run(state, 'demo', first['run_id'])
            assert original_run['run']['status'] == 'succeeded'
            assert original_run['input']['digest'] == first['input_digest']
            assert len(calls.read_text(encoding='utf-8').splitlines()) == 1
        if case == 'resume':
            active = resume()
            assert active.returncode == 2 and 'original graph coordinator is still active' in active.stderr
            assert original.poll() is None and receipt_path.read_bytes() == original_receipt
            assert recovery.read_bytes() == original_budget
            assert not (directory / 'input-2').exists()
            assert len(calls.read_text(encoding='utf-8').splitlines()) == 1
    finally:
        if original.poll() is None:
            original.kill()
        original.communicate(timeout=5)
    assert original.returncode == -signal.SIGKILL

    def unchanged():
        assert receipt_path.read_bytes() == original_receipt
        assert recovery.read_bytes() == original_budget
        assert not (directory / 'input-2').exists()
        assert len(agent_runs.runs(state, 'demo')) == (0 if case == 'unknown' else 1)

    if case == 'resume':
        missing_home, existing_home = (tmp_path / name for name in ('missing-home', 'other-home'))
        existing_home.mkdir()
        marker = existing_home / 'original-marker'
        marker.write_bytes(b'Other State home fixture')
        for home in (missing_home, existing_home):
            refused = resume(home=home)
            assert refused.returncode == 2 and 'State home' in refused.stderr
            unchanged()
        assert not missing_home.exists()
        assert list(existing_home.iterdir()) == [marker] and marker.read_bytes() == b'Other State home fixture'

        # A verified input slot alone must not make an omitted native attempt eligible.
        try:
            receipt_path.write_text(json.dumps({**saved, 'leaves': []}), encoding='utf-8')
            omitted = resume()
            assert omitted.returncode == 2 and 'reservation witnesses differ from graph progress' in omitted.stderr
            assert len(calls.read_text(encoding='utf-8').splitlines()) == 1
        finally:
            receipt_path.write_bytes(original_receipt)
        unchanged()
        result_file = state.root / 'runs' / first['run_id'] / 'result.json'
        original_result = result_file.read_bytes()
        try:
            result_file.write_bytes(original_result + b' ')
            refused = resume()
            assert refused.returncode == 2 and 'matching original Agent input, prompt and result evidence' in refused.stderr
            unchanged()
        finally:
            result_file.write_bytes(original_result)
    elif case == 'route-after':
        # A coherent choice of the other branch still contradicts the original analyzer.
        recorded, = saved['route_decisions']
        different = {**recorded, 'choice': 'dependency', 'selected': 'root/dependency', 'skipped': ['root/structure']}
        altered = json.dumps({**saved, 'route_decisions': [different]}).encode('utf-8')
        try:
            receipt_path.write_bytes(altered)
            refused = resume()
            assert refused.returncode == 2 and 'route decision differs from its original analyzer result' in refused.stderr, refused.stderr
            assert receipt_path.read_bytes() == altered and recovery.read_bytes() == original_budget
            assert len(calls.read_text(encoding='utf-8').splitlines()) == 1
            assert len(agent_runs.runs(state, 'demo')) == 1 and not (directory / 'input-2').exists()
        finally:
            receipt_path.write_bytes(original_receipt)
        unchanged()
    elif case == 'project':
        project = state.project('demo')
        projects.set_correction_suggestions(state, 'demo', False, project['revision'])
    elif case == 'expired':
        deadline_ns = json.loads(original_budget)['deadline_monotonic_ns']
        deadline = deadline_ns / 1_000_000_000
        time.sleep(max(0, deadline - time.monotonic()) + .05)
        inspected = subprocess.run(command(('run', 'graph', 'inspect'), *common), env=env,
                                   capture_output=True, text=True, timeout=15)
        assert inspected.returncode == 0, inspected.stdout + inspected.stderr
        (tmp_path / 'expired-inspection.json').write_text(inspected.stdout, encoding='utf-8')
        observation = json.loads(inspected.stdout)
        assert observation['graph_receipt']['status'] == 'incomplete'
        assert observation['graph_receipt']['sha256'] == hashlib.sha256(original_receipt).hexdigest()
        assert observation['recovery']['authorization']['state'] == 'corroborated'
        assert observation['recovery']['clock']['state'] == 'expired'
        assert observation['recovery']['clock']['deadline_monotonic_ns'] == deadline_ns
        assert observation['recovery']['fixed_check']['state'] == 'not_applicable'
        observed, = observation['agent_attempts']
        assert observed['run_id'] == first['run_id']
        assert observed['original_run']['result']['sha256'] == first['result_sha256']
        unchanged()

    resumed = resume(clock='jump' if case == 'clock' else 'actual')
    diagnostics = {'unknown': 'Unknown agent run', 'clock': 'clock discontinuity',
                   'project': 'Project revision differs', 'expired': 'original workflow deadline expired'}
    if case in diagnostics:
        assert resumed.returncode == 2 and diagnostics[case] in resumed.stderr, resumed.stderr
        unchanged()
        if case == 'unknown':
            witness = directory / 'reservation-1.json'
            witnessed = witness.read_bytes()
            expected = {'schema_version': 1, 'sequence': 1, 'recovery_sha256': saved['recovery_sha256'],
                        **{key: first[key] for key in ('instance', 'run_id', 'input_digest')}}
            assert json.loads(witnessed) == expected
            original_input = workflows.inspect_input(directory / 'input-1')['digest']
            assert original_input == first['input_digest']
            stale = gate.with_name('stale-run.json').read_bytes()
            assert json.loads(stale) == {**saved, 'leaves': []}
            try:
                receipt_path.write_bytes(stale)
                omitted = resume()
                assert omitted.returncode == 2 and 'reservation witnesses differ from graph progress' in omitted.stderr
                assert receipt_path.read_bytes() == stale and witness.read_bytes() == witnessed
                assert recovery.read_bytes() == original_budget
                assert workflows.inspect_input(directory / 'input-1')['digest'] == original_input
                assert not calls.exists() and agent_runs.runs(state, 'demo') == []
            finally:
                receipt_path.write_bytes(original_receipt)
            unchanged()
        return
    assert resumed.returncode == (1 if case == 'result-budget' else 0), (resumed.stdout, resumed.stderr)
    settled = json.loads(resumed.stdout)
    assert settled == json.loads(receipt_path.read_bytes()) and recovery.read_bytes() == original_budget
    first_result = original_run['result']
    recovered, *new_leaves = settled['leaves']
    assert recovered['instance'] == first['instance'] and recovered['run_id'] == first['run_id']
    assert recovered['input_digest'] == first['input_digest'] and recovered['result_sha256'] == first_result['sha256']
    repeated = agent_runs.inspect_run(state, 'demo', first['run_id'])
    assert repeated['input'] == original_run['input'] and repeated['result'] == first_result
    observed = [json.loads(line) for line in calls.read_text(encoding='utf-8').splitlines()]
    if choice is not None:
        _assert_resumed_route(settled, saved, choice, original_run, repeated, observed, task, new_leaves, state)
        return
    next_leaf, = new_leaves
    assert ('render_policy' in saved) == (case != 'archived-rendering')
    _assert_graph_port_bundle(directory / 'input-1', task, scoped=case != 'archived-rendering')
    _assert_graph_port_bundle(directory / 'input-2', first_result['document'], scoped=case != 'archived-rendering')
    assert next_leaf['instance'] == 'root/second' and next_leaf['run_id'] != first['run_id']
    assert [row['task'] for row in observed] == [task, first_result['document']]
    if case == 'result-budget':
        assert settled['status'] == 'failed' and 'remaining' in settled['error'] and 'outputs' not in settled
        next_result = agent_runs.inspect_run(state, 'demo', next_leaf['run_id'])['result']
        sizes = first_result['bytes'], next_result['bytes']
        assert result_limit is not None and max(sizes) <= result_limit < sum(sizes)
    else:
        assert settled['status'] == 'succeeded' and settled['outputs']['result'] == observed[1]['result']
        assert len(agent_runs.runs(state, 'demo')) == 2
        if case == 'resume':
            _assert_terminal_resume_refused(resume, receipt_path, recovery, original_budget, calls)


def _assert_terminal_resume_refused(resume, receipt_path, recovery, original_budget, calls):
    finished = receipt_path.read_bytes()
    refused = resume()
    assert refused.returncode == 2 and 'terminal or explicitly stopped graph' in refused.stderr
    assert receipt_path.read_bytes() == finished and recovery.read_bytes() == original_budget
    assert len(calls.read_text(encoding='utf-8').splitlines()) == 2


def _assert_resumed_route(settled, saved, choice, original, repeated, calls, task, new_leaves, state):
    selected = None if choice == 'none' else 'root/' + choice
    eligible = ['root/structure', 'root/dependency']
    first = saved['leaves'][0]
    assert settled['status'] == 'succeeded' and settled['leaves'][0] == first
    assert repeated['run'] == original['run'] and calls[0]['task'] == task
    record, = settled['route_decisions']
    assert record == {'instance': 'root/choose', 'choice': choice, 'eligible': eligible, 'selected': selected,
                      'skipped': [path for path in eligible if path != selected],
                      'source': {key: first[key] for key in ('instance', 'run_id', 'input_digest', 'result_sha256')}}
    if saved.get('route_decisions'):
        assert settled['route_decisions'] == saved['route_decisions']
    followups = {path: {'status': 'skipped'} for path in eligible}
    if selected is None:
        assert len(calls) == 1 and not new_leaves
    else:
        successor, = new_leaves
        assert successor['instance'] == selected and successor['run_id'] != first['run_id']
        assert len(calls) == 2 and calls[1]['task'] == original['result']['document']
        followups[selected] = {'result': calls[1]['result']}
    assert settled['outputs'] == {'selection': {'choice': choice}, 'followups': followups}
    assert {row['id'] for row in agent_runs.runs(state, 'demo')} == {leaf['run_id'] for leaf in settled['leaves']}


@pytest.mark.skipif(not all(hasattr(os, flag) for flag in ('O_NOFOLLOW', 'O_NONBLOCK', 'O_ACCMODE')),
                    reason='POSIX read-only descriptor flags are unavailable')
def test_nondurable_artifact_read_opens_an_ordinary_file_with_guarded_flags(tmp_path, monkeypatch):
    witness = tmp_path / 'recovery.json'
    original = b'{"schema_version": 2}\n'
    witness.write_bytes(original)
    open_descriptor = os.open
    opened = []

    def observe_open(path, flags, *args, **kwargs):
        if Path(path) == witness:
            opened.append(flags)
        return open_descriptor(path, flags, *args, **kwargs)

    def forbidden_sync(*args, **kwargs):
        pytest.fail('Local observation attempted durable confirmation')

    monkeypatch.setattr(os, 'open', observe_open)
    monkeypatch.setattr(os, 'fsync', forbidden_sync)
    assert agent_sources.artifact(tmp_path, witness.name, len(original)) == original
    assert len(opened) == 1
    guarded = os.O_NOFOLLOW | os.O_NONBLOCK
    assert opened[0] & guarded == guarded and opened[0] & os.O_ACCMODE == os.O_RDONLY


def test_inspect_graph_joins_original_attempts_after_a_lost_reply(parallel_graph, tmp_path, monkeypatch, capsys):
    # Allow headroom for creating the successful receipt that this test inspects.
    receipt, witnesses, state = parallel_graph(2, 2, 1, setup_timeout=60)
    directory = tmp_path / 'run'
    receipt_path = directory / 'run.json'
    raw = receipt_path.read_bytes()
    attempts = receipt['leaves']
    argv = ['--home', str(state.root), 'run', 'graph', 'inspect', 'demo', str(directory),
            '--manifest-digest', receipt['manifest_digest']]
    witness_bytes = {path.name: path.read_bytes() for path in witnesses.iterdir()}

    def forbidden(*args, **kwargs):
        pytest.fail('Inspection must not perform an execution or admission operation')

    monkeypatch.setattr(agent_runs, 'run_input', forbidden)
    monkeypatch.setattr(processes, 'run', forbidden)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', forbidden)
    assert main([*argv[:-1], 'f' * 64]) == 2
    assert 'selected project or manifest digest' in capsys.readouterr().err
    wrong_project = argv.copy()
    wrong_project[argv.index('inspect') + 1] = 'other'
    assert main(wrong_project) == 2
    assert 'selected project or manifest digest' in capsys.readouterr().err
    assert main([argv[0], str(tmp_path / 'absent-home'), *argv[2:]]) == 2
    assert not (tmp_path / 'absent-home').exists()
    capsys.readouterr()

    # Observe one exact receipt if the coordinator replaces it between stat and open.
    before_publication = {name: value for name, value in receipt.items() if name != 'outputs'}
    before_publication.update(status='incomplete', leaves=[])
    receipt_path.write_text(json.dumps(before_publication), encoding='utf-8')
    staged_receipt = receipt_path.with_name('staged.json')
    staged_receipt.write_bytes(raw)
    open_owner = os if os.name == 'posix' else Path
    open_path = open_owner.open

    def open_after_publication(path, *args, **kwargs):
        if path == receipt_path and staged_receipt.exists():
            staged_receipt.replace(receipt_path)
        return open_path(path, *args, **kwargs)

    with monkeypatch.context() as replacing:
        replacing.setattr(open_owner, 'open', open_after_publication)
        assert main(argv) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed['graph_receipt']['sha256'] == hashlib.sha256(raw).hexdigest()
    assert observed['graph_receipt']['status'] == 'succeeded'
    assert observed['graph_receipt']['recorded_output_ports'] == ['joined']
    assert observed['process_start'] == observed['stop_and_cleanup'] == 'unknown'
    assert observed['formal_execution_authorized'] is False
    assert [item['run_id'] for item in observed['agent_attempts']] == [item['run_id'] for item in attempts]
    assert [item['sequence'] for item in observed['agent_attempts']] == [1, 2, 3, 4]
    assert observed['ordering'] == {'nodes': 'frozen_manifest_order',
                                    'agent_attempts': 'graph_receipt_reservation_order',
                                    'verification_reads': 'graph_receipt_read_order',
                                    'route_decisions': 'graph_receipt_decision_order'}
    for attempt, item in zip(attempts, observed['agent_attempts'], strict=True):
        assert item['reserved_input']['state'] == 'available'
        assert item['reserved_input']['digest'] == attempt['input_digest']
        original = item['original_run']
        assert original['state'] == 'available'
        assert original['input']['digest'] == attempt['input_digest']
        assert original['result']['sha256'] == attempt['result_sha256']
        assert original['graph_outcome_agreement'] == 'matching'
        assert original['record_created'] and original['record_finished']
        assert 'document' not in original['result']

    for key, label in (('project_revision', 'Receipt project revision'), ('max_prompt_bytes', 'Receipt input byte limit'),
                       ('timeout', 'Receipt workflow timeout')):
        receipt_path.write_text(json.dumps({**receipt, key: float(receipt[key])}), encoding='utf-8')
        assert main(argv) == 2
        assert label in capsys.readouterr().err
    receipt_path.write_bytes(raw)

    # Retain the original attempt but model a crash before the coordinator saved its outcome.
    receipt['status'] = 'incomplete'
    receipt.pop('outputs')
    attempts[0].pop('result_sha256')
    attempts[0]['status'] = 'attempted'
    receipt_path.write_text(json.dumps(receipt), encoding='utf-8')
    shutil.rmtree(directory / 'input-2')
    files = state.root / 'runs'
    (files / attempts[1]['run_id'] / 'result.json').write_text('{}', encoding='utf-8')
    (files / attempts[2]['run_id'] / 'result.json').unlink()
    with state.connect() as db:
        db.execute('DELETE FROM agent_runs WHERE id=?', (attempts[3]['run_id'],))
    before = [path.read_bytes() for path in (receipt_path, state.root / 'ergora.sqlite3')]

    assert main(argv) == 0
    observed = json.loads(capsys.readouterr().out)
    recovered, changed, missing_result, missing_run = observed['agent_attempts']
    assert observed['graph_receipt']['status'] == 'incomplete'
    assert recovered['status'] == 'attempted'
    assert recovered['original_run']['status'] == 'succeeded'
    assert recovered['original_run']['graph_outcome_agreement'] == 'not_recorded'
    assert changed['reserved_input']['state'] == 'missing'
    assert changed['original_run']['result']['state'] == 'mismatch'
    assert missing_result['original_run']['result']['state'] == 'missing'
    assert missing_run['original_run']['state'] == 'missing'
    assert {path.name: path.read_bytes() for path in witnesses.iterdir()} == witness_bytes
    assert before == [path.read_bytes() for path in (receipt_path, state.root / 'ergora.sqlite3')]

    # A run with a different frozen input identity cannot corroborate the selected leaf.
    first_id = attempts[0]['run_id']
    with state.connect() as db:
        row = json.loads(db.execute('SELECT document FROM agent_runs WHERE id=?', (first_id,)).fetchone()[0])
    request = row['input_request']
    limits = request['grant']['limits']
    changed_grant = {**request['grant'], 'limits': {**limits, 'concurrency': float(limits['concurrency'])}}
    changed_rows = [
        {**row, 'input_digest': 'a' * 64},
        {**row, 'project_revision': float(row['project_revision'])},
        {**row, 'input_request': {**request, 'max_prompt_bytes': float(request['max_prompt_bytes'])}},
        {**row, 'input_request': {**request, 'grant': changed_grant}},
    ]
    for changed_row in changed_rows:
        with state.connect() as db:
            db.execute('UPDATE agent_runs SET document=? WHERE id=?', (json.dumps(changed_row), first_id))
        assert main(argv) == 0
        observed = json.loads(capsys.readouterr().out)
        assert observed['agent_attempts'][0]['original_run']['state'] == 'mismatch'

    # Independently read the original saved input when only its prompt byte-count type has changed.
    altered_request = {**request, 'prompt_bytes': float(request['prompt_bytes'])}
    with state.connect() as db:
        db.execute('UPDATE agent_runs SET document=? WHERE id=?',
                   (json.dumps({**row, 'input_request': altered_request}), first_id))
    assert main(argv) == 0
    observed = json.loads(capsys.readouterr().out)
    original = observed['agent_attempts'][0]['original_run']
    assert original['input']['state'] == 'mismatch'
    assert original['prompt']['state'] == 'invalid'

    (directory / 'manifest' / 'surprise.txt').write_text('unexpected', encoding='utf-8')
    assert main(argv) == 2
    assert 'undeclared files' in capsys.readouterr().err


@pytest.mark.parametrize('mode, permission, reason', [
    ('text-only', ('write', ['workspace']), 'requires a read-only leaf'),
    ('readonly-tools', ('network', ['https://example.com']), 'requires a read-only leaf'),
    ('readonly-tools', ('read', ['workspace/src', 'definitions']), 'workspace'),
])
def test_standalone_graph_rejects_disallowed_leaf_before_reserving_any_effect(prepared, tmp_path, mode, permission, reason):
    from ergora.agents.graphs import run_graph
    from ergora.definitions.graph_contracts import RouteBlocked
    from ergora.interfaces import composition_preview

    state, _, _ = prepared(binding={'tool': 'antigravity-cli'} if mode == 'readonly-tools' else None,
                           permission=permission)
    definition = workflows.get(state, 'structure-review', '1.0.0')['definition']
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    manifest, destination = tmp_path/'manifest', tmp_path/'graph-run'
    selected = workflows.prepare_manifest(state.root, definition['id'], definition['version'], grant, manifest)
    inspection = composition_preview.preview(state.root, definition['id'], definition['version'], grant,
        {'route': 'standalone-graph', 'project': 'demo', 'inputs': {'task': 'test'},
         'max_prompt_bytes': 50000, 'mode': mode})
    with pytest.raises(RouteBlocked, match=reason) as failure:
        run_graph(state, 'demo', manifest, selected['digest'], {'task': 'test'}, destination, 50_000, 20, mode=mode)
    expected = failure.value
    assert inspection['route_admission']['capability'] == {'route': 'standalone-graph', 'status': 'blocked',
                                                           'instance': expected.instance, 'reason': expected.reason}
    assert not destination.exists() and agent_runs.runs(state, 'demo') == []


@pytest.mark.skipif(sys.platform != 'linux', reason='Recoverable readonly-tools graphs require Linux')
def test_standalone_graph_readonly_tools_recovery_requires_the_original_mode_and_workspace(prepared, tmp_path, monkeypatch):
    from ergora.agents import graphs
    from ergora.interfaces import composition_preview
    from ergora.runtime import landlock

    mode = 'readonly-tools'
    state, repository, _ = prepared(binding={'tool': 'antigravity-cli', 'model': 'fixture-model'})
    base = workflows.get(state, 'structure-review', '1.0.0')
    root = base['definition']
    draft = {**root, 'id': 'readonly-review', 'nodes': [root['nodes'][0],
        {**root['nodes'][0], 'id': 'followup', 'depends_on': ['review'],
         'inputs': {'task': {'node': 'review', 'output': 'result'}}}],
        'outputs': {'findings': {'node': 'followup', 'output': 'result'}}}
    workflows.revise(state, root['id'], root['version'], base['digest'], draft, publish=True)
    grant = {'schema_version': 1, 'permissions': draft['permissions'], 'limits': draft['limits']}
    manifest, destination = tmp_path / 'readonly-manifest', tmp_path / 'readonly-run'
    selected = workflows.prepare_manifest(state.root, draft['id'], draft['version'], grant, manifest)
    inputs = {'task': 'Original review input'}
    native_result = {'summary': 'Review', 'artifacts': {'response': 'Review fixture'}, 'decision': 'approve'}
    calls = []

    def invoke(binding, role, prompt, cwd, output, *_args, **options):
        assert binding == {'tool': 'antigravity-cli', 'model': 'fixture-model'} and role == 'reviewer'
        assert options['mode'] == mode and cwd == repository.resolve()
        protocol = output.with_name(output.name + '.protocol')
        protocol.mkdir()
        (protocol / 'prompt.txt').write_bytes(prompt.encode('utf-8'))
        output.mkdir()
        raw = agent_sources.encode(native_result)
        (output / 'result.json').write_bytes(raw)
        calls.append(output.name)
        return {'status': 'succeeded', 'result_sha256': hashlib.sha256(raw).hexdigest(), 'returncode': 0}

    monkeypatch.setattr(agent_backends.AntigravityBackend, 'check_invocation', lambda self: None)
    monkeypatch.setattr(landlock, 'probe_landlock', lambda: landlock.LandlockProbe(True, 3, 'linux', 'fixture', 0, 'fixture'))
    monkeypatch.setattr(agents, 'invoke', invoke)
    preview = composition_preview.preview(state.root, draft['id'], draft['version'], grant,
        {'route': 'standalone-graph', 'project': 'demo', 'inputs': inputs, 'mode': mode, 'max_prompt_bytes': 50_000})
    admission = preview['route_admission']
    assert admission['capability']['status'] == 'admitted'
    assert [binding['mode'] for binding in admission['bindings']] == [mode, mode]
    assert not calls and not destination.exists()
    dispatch = graphs._GraphRun.reserve_leaf

    def lose_coordinator(run, node, task):
        if node['path'] == 'root/followup':
            raise RuntimeError('Controlled graph interruption')
        return dispatch(run, node, task)

    with monkeypatch.context() as fault:
        fault.setattr(graphs._GraphRun, 'reserve_leaf', lose_coordinator)
        with pytest.raises(RuntimeError, match='graph interruption'):
            graphs.run_graph(state, 'demo', manifest, selected['digest'], inputs, destination, 50_000, 30,
                             recoverable=True, mode=mode)
    receipt_path = destination / 'run.json'
    original_raw = receipt_path.read_bytes()
    original = json.loads(original_raw)
    first, = original['leaves']
    assert original['mode'] == mode and original['workspace'] == admission['workspace']
    assert first['status'] == 'succeeded' and calls == [first['run_id']]
    resume = (state.root, 'demo', destination, selected['digest'])
    changed = {key: value for key, value in original.items() if key not in ('mode', 'workspace')}
    receipt_path.write_bytes(agent_sources.encode(changed))
    with pytest.raises(ValueError, match='Recovery authorization differs'):
        graphs.resume_graph(*resume)
    receipt_path.write_bytes(original_raw)

    retained = repository.rename(tmp_path / 'original-repository')
    shutil.copytree(retained, repository)
    with pytest.raises(ValueError, match='Registered workspace differs'):
        graphs.resume_graph(*resume)
    repository.rename(tmp_path / 'replacement-repository')
    retained.rename(repository)

    first_run = agent_sources.record(state, 'demo', first['run_id'])

    def store_first_run(document):
        with state.connect() as database:
            database.execute('UPDATE agent_runs SET document=? WHERE id=?', (json.dumps(document), first['run_id']))

    store_first_run({**first_run, 'policy': {**first_run['policy'], 'mode': 'text-only'}})
    observed = graphs.inspect_graph(state, 'demo', destination, selected['digest'])
    assert observed['agent_attempts'][0]['original_run']['state'] == 'mismatch'
    with pytest.raises(ValueError, match='matching original Agent input, prompt and result evidence'):
        graphs.resume_graph(*resume)
    assert receipt_path.read_bytes() == original_raw and calls == [first['run_id']]
    store_first_run(first_run)

    completed = graphs.resume_graph(*resume)
    assert completed['status'] == 'succeeded' and completed['mode'] == mode
    assert completed['recovery_sha256'] == original['recovery_sha256'] and completed['leaves'][0] == first
    assert calls == [leaf['run_id'] for leaf in completed['leaves']]
    observed = graphs.inspect_graph(state, 'demo', destination, selected['digest'])
    assert observed['graph_receipt']['mode'] == mode and observed['graph_receipt']['workspace'] == admission['workspace']
    assert all(row['original_run']['graph_outcome_agreement'] == 'matching' for row in observed['agent_attempts'])


def test_leaf_route_preview_binds_the_same_prepared_input_and_policy(prepared):
    from ergora.interfaces import composition_preview

    state, _, bundle = prepared()
    original = workflows.inspect_input(bundle, material=True)
    request = original['request']
    details = {'route': 'single-leaf', 'project': 'demo', 'directory': str(bundle), 'input_digest': original['digest']}
    root = request['root']
    report = composition_preview.preview(state.root, root['id'], root['version'], request['grant'], details)
    admission = agent_runs.check_input(state, 'demo', bundle, input_digest=original['digest'])
    assert report['composition'] == original['composition']
    assert report['route_admission']['input_digest'] == admission['input_digest']
    assert report['route_admission']['policy'] == admission['policy']
    assert report['route_admission']['runtime_status'] == 'not_queried'
    different = composition_preview.preview(state.root, root['id'], root['version'], request['grant'],
                                            {**details, 'input_digest': '0' * 64})
    assert different['route_admission']['capability']['status'] == 'blocked'
    assert different['route_admission']['capability']['instance'] == request['instance']
    assert agent_runs.runs(state, 'demo') == []


@pytest.mark.parametrize('failure', ['leaf-prompt-capacity', 'codex-config', 'codex-provider-table'])
def test_graph_preview_and_dispatch_share_known_leaf_blockers(prepared, tmp_path, failure):
    from ergora.agents import graphs
    from ergora.definitions.graph_contracts import RouteBlocked
    from ergora.interfaces import composition_preview

    state, _, _ = prepared()
    definition = workflows.get(state, 'structure-review', '1.0.0')['definition']
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    manifest, destination = tmp_path / 'manifest', tmp_path / 'destination'
    frozen = workflows.prepare_manifest(state.root, definition['id'], definition['version'], grant, manifest)
    limit = 100 if failure == 'leaf-prompt-capacity' else 50000
    config = tmp_path / 'bad.toml' if failure != 'leaf-prompt-capacity' else None
    if config is not None:
        content = 'invalid.toml-config = [' if failure == 'codex-config' else 'model_providers = "invalid"'
        config.write_text(content, encoding='utf-8')
    inputs = {'task': 'check'}
    report = composition_preview.preview(state.root, definition['id'], definition['version'], grant, {
        'route': 'standalone-graph', 'project': 'demo', 'inputs': inputs, 'max_prompt_bytes': limit,
        'manifest': str(manifest), 'manifest_digest': frozen['digest'],
        **({'codex_config': str(config)} if config is not None else {})})['route_admission']
    with pytest.raises(RouteBlocked) as refused:
        graphs.run_graph(state, 'demo', manifest, frozen['digest'], inputs, destination, limit, 20, codex_config=config)
    assert report['capability'] == {'route': 'standalone-graph', 'status': 'blocked', 'instance': 'root/review',
                                    'reason': refused.value.reason}
    reasons = {'leaf-prompt-capacity': 'Complete composition prompt exceeds the input byte limit',
               'codex-config': 'Invalid', 'codex-provider-table': 'Codex inference providers must be TOML tables'}
    reason = reasons[failure]
    assert reason in refused.value.reason
    assert refused.value.instance == 'root/review'
    assert not destination.exists() and agent_runs.runs(state, 'demo') == []


def test_graph_route_preview_and_cli_dispatch_share_the_decoded_tree_bound(prepared, tmp_path, capsys):
    state, _, _ = prepared()
    root = workflows.get(state, 'structure-review', '1.0.0')['definition']
    grant = {'schema_version': 1, 'permissions': root['permissions'], 'limits': root['limits']}
    manifest, destination = tmp_path / 'manifest', tmp_path / 'destination'
    frozen = workflows.prepare_manifest(state.root, root['id'], root['version'], grant, manifest)
    task = 'leaf'
    for _ in range(64):
        task = [task]
    inputs = {'task': task}
    execution = {'route': 'standalone-graph', 'project': 'demo', 'manifest': str(manifest),
                 'manifest_digest': frozen['digest'], 'inputs': inputs, 'max_prompt_bytes': 50000}
    grant_path, execution_path, inputs_path = (tmp_path / name for name in ('grant.json', 'execution.json', 'inputs.json'))
    for path, data in ((grant_path, grant), (execution_path, execution), (inputs_path, inputs)):
        path.write_text(json.dumps(data), encoding='utf-8')
    cli = ['--home', str(state.root)]
    assert main([*cli, 'workflow', 'preview', root['id'], root['version'], '--grant', str(grant_path),
                 '--admission', str(execution_path)]) == 1
    admission = json.loads(capsys.readouterr().out)['route_admission']
    assert admission['capability']['status'] == 'blocked'
    reason = admission['capability']['reason']
    assert reason == 'Workflow inputs exceeds 64 levels / 100000 values'
    assert main([*cli, 'workflow', 'run', 'demo', str(manifest), '--manifest-digest', frozen['digest'],
                 '--inputs', str(inputs_path), '--directory', str(destination), '--max-prompt-bytes', '50000']) == 2
    assert reason in capsys.readouterr().err
    assert not destination.exists() and agent_runs.runs(state, 'demo') == []


def _conditional_draft(root):
    agent = {**root['nodes'][0], 'review_requirement': 'required'}
    return {**root, 'schema_version': 1, 'id': 'bounded-route', 'outputs': {
        'selection': {'node': 'choose', 'output': 'result'}, 'followups': {'node': 'gather', 'output': 'result'}},
        'nodes': [
            {**agent, 'id': 'analyze'},
            {'id': 'choose', 'operation': 'choose-agent', 'depends_on': ['analyze'],
             'inputs': {'source': {'node': 'analyze', 'output': 'result'}}, 'branches': ['structure', 'dependency']},
            *[{**agent, 'id': name, 'depends_on': ['choose', 'analyze'],
               'inputs': {'task': {'node': 'analyze', 'output': 'result'}}} for name in ('structure', 'dependency')],
            {'id': 'gather', 'join': 'all', 'depends_on': ['dependency', 'structure']},
        ]}


@pytest.fixture
def conditional_definition(prepared, tmp_path):
    state, _, _ = prepared()
    base = workflows.get(state, 'structure-review', '1.0.0')
    draft = _conditional_draft(base['definition'])

    def publish(definition):
        source = tmp_path / 'conditional-definition'
        shutil.copytree(EXAMPLES / 'composition/structure-review', source)
        (source / 'workflow.json').write_text(json.dumps(definition), encoding='utf-8')
        return workflows.import_bundle(state, source)

    return state, base, draft, publish


@pytest.mark.skipif(sys.platform != 'linux', reason='Recoverable standalone graphs require Linux/WSL2')
@pytest.mark.parametrize('case', ['follow-up', 'finish', 'select', 'select-lost-decision',
                                  'lost-before-publish', 'conflicting-publication', 'lost-decision',
                                  'lost-progress', 'expired', 'stopped', 'none',
                                  'independent', 'independent-interrupted', 'independent-stopped'])
def test_supervised_route_keeps_the_original_graph(conditional_definition, tmp_path, monkeypatch, capsys, case):
    import time

    from ergora.agents import graphs

    state, _, draft, publish = conditional_definition
    independent = case.startswith('independent')
    if independent:
        for name, predecessor in (('side-first', 'analyze'), ('side-second', 'side-first')):
            draft['nodes'].append({**draft['nodes'][0], 'id': name, 'depends_on': [predecessor],
                                   'inputs': {'task': {'node': predecessor, 'output': 'result'}}})
        draft['outputs']['independent'] = {'node': 'side-second', 'output': 'result'}
    publish(draft)
    grant = {'schema_version': 1, 'permissions': draft['permissions'], 'limits': draft['limits']}
    manifest, directory = tmp_path / 'manifest', tmp_path / 'graph'
    selected = workflows.prepare_manifest(state.root, draft['id'], draft['version'], grant, manifest)
    inputs, calls = tmp_path / 'inputs.json', tmp_path / 'calls.jsonl'
    recommendation = 'none' if case == 'none' else 'dependency'
    inputs.write_text(json.dumps({'task': {'recommendation': recommendation}}), encoding='utf-8')
    model = r'''
import json
from pathlib import Path
import sys

output, calls = map(Path, sys.argv[1:])
task = json.JSONDecoder().raw_decode(sys.stdin.read().rsplit('Workflow task port (JSON value):\n', 1)[1])[0]
artifacts = {'response': 'Original packaging evidence'}
if 'recommendation' in task:
    artifacts['route'] = task['recommendation']
with calls.open('a', encoding='utf-8') as stream:
    stream.write(json.dumps(task) + '\n')
output.write_text(json.dumps({'summary': 'Review', 'decision': 'approve', 'artifacts': artifacts}), encoding='utf-8')
'''
    command = agent_backends.CodexBackend.command

    def controlled(backend, request):
        argv, prompt = command(backend, request)
        return [sys.executable, '-c', model, argv[argv.index('--output-last-message') + 1], str(calls)], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', controlled)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)
    cli = ['--home', str(state.root)]
    common = ['demo', str(directory), '--manifest-digest', selected['digest']]
    inspect = ['run', 'graph', 'inspect', *common]
    resume = ['run', 'graph', 'recover', *common]

    def invoke(arguments, code=0, diagnostic=None):
        assert main(cli + arguments) == code
        captured = capsys.readouterr()
        if diagnostic is not None:
            assert diagnostic in captured.err
        return json.loads(captured.out) if captured.out else {}

    timeout = 7 if case == 'expired' else 45
    launch = ['workflow', 'run', 'demo', str(manifest), '--manifest-digest', selected['digest'], '--inputs', str(inputs),
              '--directory', str(directory), '--max-prompt-bytes', '50000', '--timeout', str(timeout),
              '--pause-before-route', 'root/choose']
    if case == 'follow-up':
        invoke(launch, 2, 'requires an original recoverable graph')
        assert not directory.exists() and not calls.exists()
    if case == 'independent-stopped':
        stopped = False
        save = graphs._GraphRun.save

        def stop_after_independent_finish(graph):
            nonlocal stopped
            save(graph)
            stopped = stopped or any(leaf['instance'] == 'root/side-first' and leaf['status'] == 'succeeded'
                                     for leaf in graph.receipt['leaves'])

        with monkeypatch.context() as patch:
            patch.setattr(graphs._GraphRun, 'save', stop_after_independent_finish)
            terminal = graphs.run_graph(state, 'demo', manifest, selected['digest'],
                json.loads(inputs.read_bytes()), directory, 50000, timeout,
                stop_requested=lambda: stopped, recoverable=True, pause_before_route='root/choose')
        assert terminal['status'] == 'cancelled' and (directory / 'stop.json').is_file()
        assert [row['instance'] for row in terminal['leaves']] == ['root/analyze', 'root/side-first']
        assert 'route_checkpoint' not in terminal and not (directory / 'route-operator-decision.json').exists()
        invoke(resume, 2, 'terminal or explicitly stopped graph cannot resume')
        assert len(calls.read_text(encoding='utf-8').splitlines()) == 2
        return
    if case == 'independent-interrupted':
        class CoordinatorLost(BaseException):
            pass

        save = graphs._GraphRun.save

        def interrupt_after_independent_finish(graph):
            save(graph)
            if any(leaf['instance'] == 'root/side-first' and leaf['status'] == 'succeeded'
                   for leaf in graph.receipt['leaves']):
                assert 'route_checkpoint' not in graph.receipt
                raise CoordinatorLost

        with monkeypatch.context() as patch:
            patch.setattr(graphs._GraphRun, 'save', interrupt_after_independent_finish)
            with pytest.raises(CoordinatorLost):
                invoke([*launch, '--recoverable'])
        paused = invoke(resume)
    else:
        paused = invoke([*launch, '--recoverable'])
    if independent:
        assert paused['status'] == 'awaiting_route_decision'
        assert [row['instance'] for row in paused['leaves']] == ['root/analyze', 'root/side-first', 'root/side-second']
        assert all(row['status'] == 'succeeded' for row in paused['leaves'])
        assert len(calls.read_text(encoding='utf-8').splitlines()) == 3
        proof = invoke(inspect)['recovery']['route_checkpoint']
        assert proof['state'] == 'awaiting' and proof['recommendation']['selected'] == 'root/dependency'
        assert not (directory / 'route-operator-decision.json').exists()
        clock = (directory / 'recovery.json').read_bytes()
        assert invoke(resume) == paused
        completed = invoke([*resume, '--route-checkpoint', proof['sha256'], '--route-action', 'follow-up'])
        assert completed['status'] == 'succeeded' and completed['leaves'][:-1] == paused['leaves']
        assert completed['leaves'][-1]['instance'] == 'root/dependency'
        independent_result = agent_runs.inspect_run(state, 'demo', paused['leaves'][-1]['run_id'])['result']
        assert independent_result['sha256'] == paused['leaves'][-1]['result_sha256']
        assert completed['outputs']['independent'] == independent_result['document']
        assert len(calls.read_text(encoding='utf-8').splitlines()) == 4
        assert (directory / 'recovery.json').read_bytes() == clock
        return
    analyzer, = paused['leaves']
    assert analyzer['instance'] == 'root/analyze' and analyzer['status'] == 'succeeded'
    assert not (directory / 'input-2').exists()
    assert len(calls.read_text(encoding='utf-8').splitlines()) == 1
    observed = invoke(inspect)
    checkpoint = observed['recovery']['route_checkpoint']
    if case == 'none':
        assert paused['status'] == 'succeeded' and paused['outputs']['selection'] == {'choice': 'none'}
        assert checkpoint['state'] == 'not_recorded'
        assert observed['route_decisions'][0]['state'] == 'corroborated'
        return
    assert paused['status'] == 'awaiting_route_decision'
    assert observed['route_decisions'] == [] and checkpoint['state'] == 'awaiting'
    assert checkpoint['recommendation']['selected'] == 'root/dependency'
    assert checkpoint['recommendation']['source']['result_sha256'] == analyzer['result_sha256']
    checkpoint_sha = checkpoint['sha256']
    recovery = directory / 'recovery.json'
    decision = directory / 'route-operator-decision.json'
    clock_bytes = recovery.read_bytes()
    original_receipt = (directory / 'run.json').read_bytes()

    def decide(action, digest=checkpoint_sha, *, branch=None):
        arguments = [*resume, '--route-checkpoint', digest, '--route-action', action]
        if branch is not None:
            arguments.extend(['--route-branch', branch])
        return arguments

    assert invoke(resume) == paused
    assert (directory / 'run.json').read_bytes() == original_receipt
    invoke(decide('follow-up', 'a' * 64), 2, 'Select the exact original route checkpoint')
    assert not decision.exists()
    if case == 'expired':
        time.sleep(max(0, json.loads(clock_bytes)['deadline_monotonic_ns'] / 1_000_000_000 - time.monotonic()) + .05)
        invoke(decide('follow-up'), 2, 'original workflow deadline expired')
        assert invoke(inspect)['recovery']['route_checkpoint']['state'] == 'closed'
    elif case == 'stopped':
        with pytest.raises(KeyboardInterrupt):
            graphs.resume_graph(state.root, 'demo', directory, selected['digest'], route_checkpoint=checkpoint_sha,
                                route_action='follow-up', stop_requested=lambda: True)
        invoke(decide('follow-up'), 2, 'explicitly stopped graph cannot resume')
        assert invoke(inspect)['recovery']['route_checkpoint']['state'] == 'closed'
    if case in ('expired', 'stopped'):
        assert not decision.exists() and not (directory / 'input-2').exists()
        assert recovery.read_bytes() == clock_bytes and (directory / 'run.json').read_bytes() == original_receipt
        assert len(agent_runs.runs(state, 'demo')) == 1
        return

    action = 'finish' if case == 'finish' else 'follow-up'
    branch = None
    if case in ('select', 'select-lost-decision'):
        action, branch = 'select', 'root/structure'
        invoke(decide('select'), 2, 'requires an exact route branch')
        invoke(decide('finish', branch=branch), 2, 'Only the select action accepts a route branch')
        invoke(decide('select', branch='root/analyze'), 2, 'Select an exact eligible Agent branch')
        assert not decision.exists() and not (directory / 'input-2').exists()
        assert (directory / 'run.json').read_bytes() == original_receipt
    selected_action = decide(action, branch=branch)
    if case in ('lost-before-publish', 'conflicting-publication'):
        link = os.link

        def interrupt_publication(source, destination, **options):
            if destination == decision:
                assert not decision.exists()
                staged = json.loads(source.read_bytes())
                assert staged['checkpoint_sha256'] == checkpoint_sha and staged['action'] == action
                if case == 'lost-before-publish':
                    raise OSError('Fixture interrupted the decision before publication')
                decision.write_bytes(b'Existing decision evidence')
            link(source, destination, **options)

        with monkeypatch.context() as patch:
            patch.setattr(os, 'link', interrupt_publication)
            invoke(selected_action, 2, 'before publication' if case == 'lost-before-publish' else 'File exists')
        assert (directory / 'run.json').read_bytes() == original_receipt
        assert recovery.read_bytes() == clock_bytes and not (directory / 'input-2').exists()
        assert len(agent_runs.runs(state, 'demo')) == 1
        if case == 'conflicting-publication':
            assert decision.read_bytes() == b'Existing decision evidence'
            return
        assert not decision.exists()
        assert invoke(inspect)['recovery']['route_checkpoint']['state'] == 'awaiting'
    if case in ('lost-decision', 'select-lost-decision'):
        publish = graphs._GraphRun.publish_route_decision

        def lose_ack(graph, record):
            publish(graph, record)
            raise OSError('Fixture lost the decision reply after publication')

        with monkeypatch.context() as patch:
            patch.setattr(graphs._GraphRun, 'publish_route_decision', lose_ack)
            invoke(selected_action, 2, 'lost the decision reply')
        assert (directory / 'run.json').read_bytes() == original_receipt
        published = decision.read_bytes()
        decided = invoke(inspect)['recovery']['route_checkpoint']
        assert decided['state'] == 'decided' and decided['decision']['action'] == action
        if branch is not None:
            assert decided['decision']['branch'] == branch
            invoke(decide('select', branch='root/dependency'), 2, 'already has a different decision')
            invalid = {**decided['decision'], 'branch': 'root/analyze'}
            decision.write_text(json.dumps(invalid), encoding='utf-8')
            assert invoke(inspect)['recovery']['route_checkpoint']['state'] == 'invalid'
            invoke(resume, 2, 'Select an exact eligible Agent branch')
            assert (directory / 'run.json').read_bytes() == original_receipt
            assert not (directory / 'input-2').exists()
            decision.write_bytes(published)
        invoke(decide('finish'), 2, 'already has a different decision')
        assert decision.read_bytes() == published and not (directory / 'input-2').exists()
    if case == 'lost-progress':
        save = graphs._GraphRun.save

        def lose_progress(graph):
            save(graph)
            if graph.receipt['status'] == 'incomplete' and 'route_checkpoint' in graph.receipt:
                raise OSError('Fixture lost the coordinator after saving resume progress')

        with monkeypatch.context() as patch:
            patch.setattr(graphs._GraphRun, 'save', lose_progress)
            invoke(selected_action, 2, 'lost the coordinator')
        published = decision.read_bytes()
        decision.unlink()
        invoke(resume, 2, 'missing the original operator decision')
        assert invoke(inspect)['recovery']['route_checkpoint']['state'] == 'missing'
        assert not (directory / 'input-2').exists()
        decision.write_bytes(published)

    completed = invoke(resume if case == 'select-lost-decision' else selected_action)
    assert completed['status'] == 'succeeded'
    assert completed['leaves'][0] == analyzer and recovery.read_bytes() == clock_bytes
    observed = invoke(inspect)
    route, = observed['route_decisions']
    assert route['state'] == 'corroborated'
    assert route['operator_decision_sha256'] == observed['recovery']['route_checkpoint']['decision_sha256']
    expected = branch if action == 'select' else ('root/dependency' if action == 'follow-up' else None)
    assert route['selected'] == expected
    assert [item['instance'] for item in completed['leaves']] == ['root/analyze', *([expected] if expected else [])]
    if branch is not None:
        assert completed['outputs']['followups']['root/dependency'] == {'status': 'skipped'}
    assert observed['recovery']['route_checkpoint']['recommendation']['selected'] == 'root/dependency'
    published = decision.read_bytes()
    invoke(selected_action, 2, 'terminal or explicitly stopped graph cannot resume')
    assert decision.read_bytes() == published
    assert len(calls.read_text(encoding='utf-8').splitlines()) == (2 if expected else 1)
    assert len(agent_runs.runs(state, 'demo')) == (2 if expected else 1)


@pytest.mark.skipif(sys.platform != 'linux', reason='Recoverable standalone graphs require Linux/WSL2')
@pytest.mark.parametrize('case', ['lost-reply', 'wrong-reply', 'wrong-evidence', 'other-structure', 'other-dependency',
                                  'wider-read', 'historical-ceiling', 'recipient-writes', 'sync-request', 'sync-reply'])
def test_supervised_packaging_consultation_requires_exact_original_reply(tmp_path, monkeypatch, case):
    from ergora.agents import graphs, packaging_consultation

    state = State(tmp_path / 'state')
    repo = tmp_path / 'repository'
    subprocess.run(['git', 'init', str(repo)], capture_output=True, check=True)
    projects.create(state, 'demo', repo)
    selected = workflows.install_preset(state, 'engineering-review-orthogonal')['root']
    review = workflows.get(state, selected['id'], selected['version'])['definition']
    reviewers = {node['id']: node['ref'] for node in review['nodes'] if 'ref' in node}
    source, directory, manifest, calls = (tmp_path / name for name in ('workflow', 'graph', 'manifest', 'calls'))
    source.mkdir()
    permissions = {'read': ['definitions'], 'network': [], 'shell': False, 'write': []}
    policy = {'permissions': {**permissions, 'read': ['definitions', 'workspace'],
                              'write': ['workspace'] if case == 'recipient-writes' else []},
              'limits': {'concurrency': 1, 'depth': 3, 'instances': 8, 'material_bytes': 65_536}}
    recipient_permissions = {
        **permissions,
        'read': policy['permissions']['read'] if case in ('wider-read', 'historical-ceiling') else permissions['read'],
        'write': policy['permissions']['write'],
    }
    workflow = {'schema_version': 1, 'id': 'packaging-request', 'version': '1.0.0', 'description': 'Packaging review.',
                **policy, 'resources': [], 'inputs': ['task'], 'outputs': {'review': {'node': 'join', 'output': 'result'}},
                'nodes': [
                    {'id': 'analyze', 'ref': reviewers['architecture'], 'role': 'reviewer', 'review_requirement': 'required',
                     'permissions': permissions, 'depends_on': [], 'inputs': {'task': {'input': 'task'}}},
                    {'id': 'choose', 'operation': 'choose-agent', 'depends_on': ['analyze'], 'branches': ['dependency'],
                     'inputs': {'source': {'node': 'analyze', 'output': 'result'}}},
                    {'id': 'dependency', 'ref': reviewers['code-quality'], 'role': 'reviewer', 'review_requirement': 'required',
                     'permissions': recipient_permissions, 'depends_on': ['choose', 'analyze'],
                     'inputs': {'task': {'node': 'analyze', 'output': 'result'}}},
                    {'id': 'join', 'join': 'all', 'depends_on': ['analyze', 'dependency']},
                ]}
    (source / 'workflow.json').write_text(json.dumps(workflow), encoding='utf-8')
    workflows.import_bundle(state, source)
    frozen = workflows.prepare_manifest(state.root, workflow['id'], '1.0.0', {'schema_version': 1, **policy}, manifest)
    model = r'''
import json, sys
from pathlib import Path
output, calls = map(Path, sys.argv[1:3])
case = sys.argv[3]
task = json.JSONDecoder().raw_decode(sys.stdin.read().rsplit('Workflow task port (JSON value):\n', 1)[1])[0]
with calls.open('a', encoding='utf-8') as stream:
    stream.write(json.dumps(task) + '\n')
if 'request_id' in task:
    assert task['action'] == 'review-standalone-packaging'
    assert 'private' not in task and 'private marker' not in json.dumps(task)
    response = {'reply_to': 'wrong-original' if case == 'wrong-reply' else task['request_id'],
                'candidate_id': task['candidate_id'], 'classification': 'An eager optional import.',
                'recommendation': 'hold', 'basis': task['pyproject_excerpt']}
    artifacts = {'response': json.dumps(response)}
else:
    response = {key: task[key] for key in ('input_id', 'candidate_id', 'candidate_import', 'pyproject_excerpt')}
    response['question'] = 'Does the proposed eager import require temporalio in the standalone CLI installation?'
    if case == 'wrong-evidence':
        response['pyproject_excerpt'] = task['private']
    artifacts = {'route': 'dependency', 'response': json.dumps(response)}
output.write_text(json.dumps({'summary': 'Private marker in the original review', 'decision': 'request-changes',
                              'artifacts': artifacts}))
'''
    command = agent_backends.CodexBackend.command

    def controlled(backend, request):
        argv, prompt = command(backend, request)
        return [sys.executable, '-c', model, argv[argv.index('--output-last-message') + 1], str(calls), case], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', controlled)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)
    inputs = {'task': {'input_id': 'original-input', 'candidate_id': 'original-candidate',
                       'candidate_import': 'from temporalio import workflow',
                       'pyproject_excerpt': '[project.optional-dependencies]\ntemporal = ["temporalio"]',
                       'private': 'private marker'}}
    args = (state, 'demo', manifest, frozen['digest'], inputs, directory, 50_000, 45)
    options = {'recoverable': True, 'pause_before_route': 'root/choose', 'packaging_consultation': True}
    if case.startswith('other-'):
        role = 'analyze' if case == 'other-structure' else 'dependency'
        next(node for node in workflow['nodes'] if node['id'] == role)['ref'] = reviewers['test-quality']
        workflow['version'] = '1.0.1'
        workflows.import_bundle(state, write_bundle(source, workflow))
        other = tmp_path / 'other-manifest'
        workflows.prepare_manifest(state.root, workflow['id'], workflow['version'], {'schema_version': 1, **policy}, other)
        with pytest.raises(ValueError, match='explicitly selected digest'):
            graphs.run_graph(state, 'demo', other, frozen['digest'], inputs, directory, 50_000, 45, **options)
        assert not directory.exists() and not calls.exists() and agent_runs.runs(state, 'demo') == []
        return
    if case in ('wider-read', 'recipient-writes'):
        reason = ('Permission exceeds ancestor/project' if case == 'wider-read'
                  else 'Standalone workflow requires a read-only leaf')
        with pytest.raises(ValueError, match=reason):
            graphs.run_graph(*args, **options)
        assert not directory.exists() and not calls.exists() and agent_runs.runs(state, 'demo') == []
        return
    with monkeypatch.context() as patch:
        if case == 'historical-ceiling':
            original_binding = packaging_consultation.binding
            patch.setattr(packaging_consultation, 'binding',
                          lambda *parts: original_binding(*parts, admit=False))
        paused = graphs.run_graph(*args, **options)
    assert paused['status'] == 'awaiting_route_decision'
    selector = {'route_checkpoint': agent_sources.sha(paused['route_checkpoint']), 'route_action': 'follow-up'}
    scope = (state.root, 'demo', directory, frozen['digest'])
    marker = directory / packaging_consultation.REPLY
    if case.startswith('sync-'):
        run_id = (paused['leaves'][0]['run_id'] if case == 'sync-request'
                  else graphs._recovery_run_id(paused, 'root/dependency'))
        read = agent_sources.artifact

        def interrupt_confirmation(folder, name, limit, *, confirm_durable=False):
            if confirm_durable and folder.name == run_id + '.protocol' and name == 'prompt.txt':
                raise OSError('Original protocol prompt durability unavailable')
            return read(folder, name, limit, confirm_durable=confirm_durable)

        with monkeypatch.context() as patch:
            patch.setattr(agent_sources, 'artifact', interrupt_confirmation)
            aborted = graphs.resume_graph(*scope, **selector)
        assert aborted['status'] == 'failed' and 'outputs' not in aborted
        assert aborted['error'] == 'Original protocol prompt durability unavailable'
        assert (directory / packaging_consultation.REQUEST).exists() == (case == 'sync-reply')
        assert not marker.exists()
        assert len(calls.read_text(encoding='utf-8').splitlines()) == (1 if case == 'sync-request' else 2)
        assert all(attempt['status'] == 'succeeded' for attempt in aborted['leaves'])
        return
    if case in ('lost-reply', 'historical-ceiling'):
        class LostCoordinator(BaseException):
            pass

        publish = graphs._GraphRun.publish_route_record

        def lose_after_reply(run, name, record):
            publish(run, name, record)
            if name == packaging_consultation.REPLY:
                raise LostCoordinator

        with monkeypatch.context() as patch:
            patch.setattr(graphs._GraphRun, 'publish_route_record', lose_after_reply)
            with pytest.raises(LostCoordinator):
                graphs.resume_graph(*scope, **selector)
        original = marker.read_bytes()
        readback = graphs.inspect_graph(state, 'demo', directory, frozen['digest'])
        assert readback['graph_receipt']['status'] == 'incomplete'
        assert readback['packaging_consultation']['reply']['status'] == 'accepted'
        recovered = graphs.resume_graph(*scope)
        assert recovered['status'] == 'succeeded' and marker.read_bytes() == original
        displaced = marker.with_suffix('.retained')
        marker.rename(displaced)
        try:
            missing = graphs.inspect_graph(state, 'demo', directory, frozen['digest'])
            assert missing['graph_receipt']['status'] == 'succeeded'
            assert missing['packaging_consultation']['state'] == 'missing'
            assert missing['packaging_consultation']['proof'] == 'reply'
            assert missing['agent_attempts'][1]['original_run']['result']['state'] == 'available'
        finally:
            displaced.rename(marker)
    else:
        recovered = graphs.resume_graph(*scope, **selector)
        assert recovered['status'] == 'failed' and 'outputs' not in recovered
    readback = graphs.inspect_graph(state, 'demo', directory, frozen['digest'])
    if case == 'wrong-evidence':
        assert readback['packaging_consultation'] == {'state': 'not_issued'}
        assert 'differs from the original approved question or evidence' in recovered['error']
        assert not (directory / packaging_consultation.REQUEST).exists()
        assert len(calls.read_text(encoding='utf-8').splitlines()) == 1
    else:
        reply = readback['packaging_consultation']['reply']
        assert reply['status'] == ('accepted' if case in ('lost-reply', 'historical-ceiling') else 'rejected')
        specialist = recovered['leaves'][1]
        assert specialist['status'] == 'succeeded' and specialist['result_sha256'] == reply['result_sha256']
        with pytest.raises(ValueError, match='terminal or explicitly stopped graph'):
            graphs.resume_graph(*scope, **selector)
        assert len(calls.read_text(encoding='utf-8').splitlines()) == 2


@pytest.mark.parametrize('with_siblings', [False, True], ids=['root-review', 'review-with-siblings'])
def test_independent_candidate_check_uses_nominated_review_scope(tmp_path, with_siblings):
    from ergora.agents import review_requests
    from ergora.definitions.graph_contracts import RouteBlocked, candidate_check_reviewer

    state = State(tmp_path / 'state')
    root = install_fixed_check_reviewer(state, tmp_path)
    instance = 'root/review'
    if with_siblings:
        _, engineering = _selected_engineering_review(state)
        architecture = next(node for node in engineering['definition']['nodes'] if node['id'] == 'architecture')
        wrapper = workflow_definition('combined-candidate-review', [
            architecture, child('correctness', ref(root, 'workflow')),
            {'id': 'gather', 'join': 'all', 'depends_on': ['architecture', 'correctness']},
        ])
        root = workflows.import_bundle(state, write_bundle(tmp_path / wrapper['id'], wrapper))
        instance = 'root/correctness/review'
    definition = root['definition']
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    manifest = tmp_path / 'manifest'
    frozen = workflows.prepare_manifest(state.root, definition['id'], definition['version'], grant, manifest)
    checked = workflows.inspect_manifest(manifest, material=True)
    assert checked['digest'] == frozen['digest']
    graph = checked['composition']
    leaf, gated = candidate_check_reviewer(graph, instance)
    assert gated is False and leaf['path'] == instance
    packet = {'source': {key: {'files': ['src/train.py']} for key in ('base', 'diff_base', 'head')}}
    assert review_requests._review_leaf(graph, instance, packet, gated=gated) == leaf
    if with_siblings:
        with pytest.raises(RouteBlocked, match='requires one review leaf and its all-join'):
            candidate_check_reviewer(graph, 'root/architecture')


@pytest.mark.skipif(sys.platform != 'linux', reason='Recoverable standalone graphs require Linux/WSL2')
@pytest.mark.parametrize('cut', ['completed', 'unknown', 'missing-prompt', 'missing-reservation',
                                  'changed-output', 'invalid-output', 'changed-proof', 'contradictory-stop',
                                  'failed', 'agent-expiry', 'status-expiry', 'proof-expiry', 'child-stop'])
def test_pinned_fixed_review_recovers_only_the_original_child(prepared, tmp_path, monkeypatch, cut):
    import time

    from ergora.agents import check_operations as application
    from ergora.agents import graphs
    from ergora.interfaces import composition_preview
    from ergora.runtime import action_observations

    state, _, _ = prepared()
    current_reviewer = install_fixed_check_reviewer(state, tmp_path)
    selected = current_reviewer['definition']
    review = {key: selected['nodes'][0][key] for key in ('ref', 'role', 'permissions', 'review_requirement')}
    policy = {key: selected[key] for key in ('permissions', 'limits')}

    def freeze(definition):
        source = tmp_path / definition['id']
        source.mkdir()
        (source / 'workflow.json').write_text(json.dumps(definition), encoding='utf-8')
        workflows.import_bundle(state, source)
        return workflows.prepare_manifest(state.root, definition['id'], '1.0.0',
            {'schema_version': 1, **policy}, tmp_path / (definition['id'] + '-manifest'))

    child_definition = {'schema_version': 1, 'id': 'pinned-child', 'version': '1.0.0',
        'description': 'Read one original fixed check before review.', 'resources': [], **policy,
        'inputs': ['task', 'check'],
        'nodes': [{'id': 'proof', 'operation': 'verify-fixed-check', 'depends_on': [],
                   'inputs': {'source': {'input': 'check'}}},
                  {'id': 'review', 'ref': ref(current_reviewer, 'workflow'), 'depends_on': ['proof'],
                   'inputs': {'task': {'input': 'task'}}}],
        'outputs': {'proof': {'node': 'proof', 'output': 'result'}, 'result': {'node': 'review', 'output': 'result'}}}
    child = freeze(child_definition)
    definition = _conditional_draft({'version': '1.0.0', 'description': 'Choose one review.', 'resources': [],
        **policy, 'inputs': ['task'], 'nodes': [{**review, 'inputs': {'task': {'input': 'task'}}, 'depends_on': []}]})
    parent = freeze(definition)
    directory, calls = tmp_path / 'graph', tmp_path / 'calls.jsonl'
    locator = {'operation_id': 'original-check', 'job_sha256': 'a' * 64, 'request_file_sha256': 'b' * 64,
               'candidate_sha': 'c' * 40, 'receipt_sha256': 'd' * 64, 'fixed_results_sha256': 'e' * 64}
    inputs = {'task': {'source_sha256': 'f' * 64}, 'check': locator}
    revision = state.project('demo')['revision']
    reads = []

    def expire(deadline, stop_requested):
        time.sleep(max(0, deadline - time.monotonic()) + .02)
        assert not stop_requested(), 'Expiry must not act as an explicit STOP'
        raise TimeoutError('Original read deadline elapsed')

    def status(action, project, home, *, deadline, stop_requested):
        assert action == action_observations.FixedCheckStatus(locator['operation_id'], locator['job_sha256'])
        reads.append(deadline)
        if cut == 'status-expiry':
            expire(deadline, stop_requested)
        return {**locator, 'status': 'succeeded', 'cleanup_confirmed': True, 'stop_requested': False}

    def proof(state, project, source, review, *, expected_revision, **options):
        assert source == locator and expected_revision == revision
        if cut == 'proof-expiry':
            expire(options['deadline'], options['stop_requested'])
        if cut == 'child-stop':
            raise KeyboardInterrupt
        return {**source, **review, 'project': project, 'project_revision': revision,
                'status': 'validated', 'job_id': 'original-job', 'fixed_check_ids': ['fixture'],
                'authorization_sha256': '1' * 64, 'verification_sha256': '2' * 64}

    model = r'''
import json, sys
from pathlib import Path
output, calls = map(Path, sys.argv[1:])
task = json.JSONDecoder().raw_decode(sys.stdin.read().rsplit('Workflow task port (JSON value):\n', 1)[1])[0]
artifacts = {'response': 'Original review'}
if 'route' in task:
    artifacts['route'] = task['route']
with calls.open('a', encoding='utf-8') as stream:
    stream.write(json.dumps(task) + '\n')
if 'route' not in task and 'CONTROL' == 'failed':
    sys.exit(7)
if 'route' not in task and 'CONTROL' == 'agent-expiry':
    import time
    time.sleep(30)
output.write_text(json.dumps({'summary': 'Review', 'decision': 'approve', 'artifacts': artifacts}))
'''
    model = model.replace('CONTROL', cut)
    command = agent_backends.CodexBackend.command

    def controlled(backend, request):
        argv, prompt = command(backend, request)
        return [sys.executable, '-c', model, argv[argv.index('--output-last-message') + 1], str(calls)], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', controlled)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)
    monkeypatch.setattr(action_observations, 'observe', status)
    monkeypatch.setattr(application, 'read_fixed_check_proof', proof)
    bound = graphs.PinnedFixedReview('root/dependency', Path(child['path']), child['digest'], inputs)
    if cut == 'completed':
        _, engineering = _selected_engineering_review(state)
        architecture = next(node['ref'] for node in engineering['definition']['nodes'] if node['id'] == 'architecture')
        alternative = {**selected, 'id': 'other-reviewer',
                       'nodes': [{**selected['nodes'][0], 'ref': architecture}, selected['nodes'][1]]}
        swapped = workflows.import_bundle(state, write_bundle(tmp_path / alternative['id'], alternative))
        other_child = freeze({**child_definition, 'id': 'other-child',
                              'nodes': [child_definition['nodes'][0],
                                        {**child_definition['nodes'][1], 'ref': ref(swapped, 'workflow')}]})
        invalid_output = {**alternative, 'id': 'wrong-review-output',
                          'outputs': {'result': {'node': 'review', 'output': 'result'}}}
        wrong = workflows.import_bundle(state, write_bundle(tmp_path / invalid_output['id'], invalid_output))
        with pytest.raises(ValueError, match='requires the all-join result of its one review leaf'):
            freeze({**child_definition, 'id': 'wrong-child',
                    'nodes': [child_definition['nodes'][0],
                              {**child_definition['nodes'][1], 'ref': ref(wrong, 'workflow')}]})

        selected = {'branch': bound.branch, 'manifest': str(bound.manifest), 'manifest_digest': bound.manifest_digest,
                    'inputs': inputs}
        admission = {'route': 'standalone-graph', 'project': 'demo', 'manifest': parent['path'],
                     'manifest_digest': parent['digest'], 'recoverable': True, 'pause_before_route': 'root/choose',
                     'inputs': {'task': {'route': 'dependency'}}, 'max_prompt_bytes': 50_000, 'fixed_follow_up': selected}
        grant = {'schema_version': 1, **policy}
        before = agent_runs.runs(state, 'demo')
        checked = composition_preview.preview(state.root, definition['id'], definition['version'], grant, admission)
        report = checked['route_admission']
        assert report['capability'] == {'route': 'standalone-graph', 'status': 'admitted'}
        assert report['runtime_status'] == 'not_queried' and not report['execution_started_by_operation']
        assert report['fixed_follow_up']['manifest_digest'] == bound.manifest_digest
        assert report['fixed_follow_up']['inputs_sha256'] == agent_sources.sha(inputs)
        assert 'inputs' not in report['fixed_follow_up']

        for wrong, instance in (
                ({**selected, 'manifest_digest': '0' * 64}, 'root/choose'),
                ({**selected, 'manifest': other_child['path'], 'manifest_digest': other_child['digest']}, 'root/choose'),
                ({**selected, 'inputs': {**inputs, 'check': {**locator, 'job_sha256': 'bad'}}}, 'root/proof')):
            refused = composition_preview.preview(state.root, definition['id'], definition['version'], grant,
                                                  {**admission, 'fixed_follow_up': wrong})
            with pytest.raises(graphs.RouteBlocked) as failure:
                graphs.run_graph(state, 'demo', Path(parent['path']), parent['digest'], admission['inputs'], directory,
                    50_000, 45, recoverable=True, pause_before_route='root/choose',
                    fixed_follow_up=graphs.PinnedFixedReview(bound.branch, Path(wrong['manifest']), wrong['manifest_digest'],
                                                           wrong['inputs']))
            assert failure.value.instance == instance
            assert refused['route_admission']['capability'] == {'route': 'standalone-graph', 'status': 'blocked',
                'instance': instance, 'reason': failure.value.reason}
        assert agent_runs.runs(state, 'demo') == before and not reads and not calls.exists() and not directory.exists()

    paused = graphs.run_graph(state, 'demo', Path(parent['path']), parent['digest'],
        {'task': {'route': 'dependency'}}, directory, 50000, 8 if cut.endswith('expiry') else 45, recoverable=True,
        pause_before_route='root/choose', fixed_follow_up=bound)
    assert paused['status'] == 'awaiting_route_decision' and not reads
    assert not (directory / 'follow-up-invocation.json').exists()
    if cut == 'completed':
        original = paused['fixed_follow_up']
        assert report['fixed_follow_up'] == {**{key: value for key, value in original.items() if key != 'inputs'},
                                           'inputs_sha256': agent_sources.sha(original['inputs'])}
        with pytest.raises(ValueError, match='pinned fixed-review branch requires the original follow-up'):
            graphs.resume_graph(state.root, 'demo', directory, parent['digest'],
                route_checkpoint=agent_sources.sha(paused['route_checkpoint']),
                route_action='select', route_branch='root/dependency')
        assert not reads and not (directory / 'route-operator-decision.json').exists()

    def resume():
        return graphs.resume_graph(state.root, 'demo', directory, parent['digest'],
            route_checkpoint=agent_sources.sha(paused['route_checkpoint']), route_action='follow-up')

    def inspect():
        with monkeypatch.context() as patch:
            def forbidden(*args, **kwargs):
                pytest.fail('Original graph inspection cannot invoke an owner or preflight a backend')
            patch.setattr(action_observations, 'observe', forbidden)
            patch.setattr(application, 'read_fixed_check_proof', forbidden)
            patch.setattr(agent_backends.CodexBackend, 'check_invocation', forbidden)
            result = graphs.inspect_graph(State(state.root, read_only=True), 'demo', directory, parent['digest'])
        cli = subprocess.run([sys.executable, '-P', '-m', 'ergora', '--home', str(state.root), 'run', 'graph', 'inspect', 'demo', str(directory), '--manifest-digest', parent['digest']],
                             env={**os.environ, 'PYTHONPATH': str(IMPORT_ROOT)}, capture_output=True, text=True, timeout=15)
        assert cli.returncode == 0, cli.stderr
        assert json.loads(cli.stdout) == result
        return result

    marker = directory / 'follow-up-invocation.json'

    def child_directory():
        invocation_record = json.loads(marker.read_bytes())
        return directory / ('follow-up-' + agent_sources.sha(invocation_record))

    if cut in ('failed', 'agent-expiry', 'status-expiry', 'proof-expiry', 'child-stop'):
        outcome = resume()
        expected = {'failed': 'failed', 'child-stop': 'cancelled'}.get(cut, 'timed_out')
        assert outcome['status'] == expected
        stopped = cut == 'child-stop'
        assert (directory / 'stop.json').exists() == stopped
        observed = inspect()['follow_up']
        child_run = child_directory()
        if cut == 'status-expiry':
            assert observed['state'] == 'unknown' and not child_run.exists()
        else:
            assert observed['terminal_status'] == expected
            assert observed['stop']['state'] == ('recorded' if stopped else 'not_recorded')
            assert (child_run / 'stop.json').exists() == stopped
        starts = agent_runs.runs(state, 'demo')
        with pytest.raises((ValueError, TimeoutError), match='terminal or explicitly stopped|deadline'):
            resume()
        assert agent_runs.runs(state, 'demo') == starts
        return

    class CoordinatorLost(BaseException):
        pass

    with monkeypatch.context() as patch:
        if cut != 'unknown':
            read_follow_up = graphs._GraphRun.read_fixed_follow_up

            def after_result(run, *args):
                read_follow_up(run, *args)
                raise CoordinatorLost
            patch.setattr(graphs._GraphRun, 'read_fixed_follow_up', after_result)
        else:
            check_admission = graphs._GraphRun.check_leaf_admission

            def before_submit(run):
                result = check_admission(run)
                if run.receipt.get('follow_up_parent') and run.receipt['leaves']:
                    raise CoordinatorLost
                return result
            patch.setattr(graphs._GraphRun, 'check_leaf_admission', before_submit)
        with pytest.raises(CoordinatorLost):
            resume()

    invocation_record = json.loads(marker.read_bytes())
    child_run = child_directory()
    child_receipt = child_run / 'run.json'
    original = json.loads(child_receipt.read_bytes())
    producer = invocation_record['output_projection']['producer']
    if cut == 'missing-prompt':
        (state.root / 'runs' / (original['leaves'][0]['run_id'] + '.protocol') / 'prompt.txt').unlink()
    elif cut == 'missing-reservation':
        (child_run / 'reservation-1.json').unlink()
    elif cut == 'changed-output':
        original['outputs']['result'][producer]['result']['summary'] = 'Different output'
        child_receipt.write_text(json.dumps(original), encoding='utf-8')
    elif cut in ('invalid-output', 'changed-proof'):
        original['outputs'] = [] if cut == 'invalid-output' else {**original['outputs'], 'proof': {}}
        child_receipt.write_text(json.dumps(original), encoding='utf-8')
    elif cut == 'contradictory-stop':
        (child_run / 'stop.json').write_text('{"status":"cancelled"}', encoding='utf-8')
    retained = [marker, child_receipt, child_run / 'recovery.json', directory / 'recovery.json', calls]
    before = [path.read_bytes() for path in retained]
    starts = agent_runs.runs(state, 'demo')
    if cut == 'completed':
        outcome = resume()
        assert outcome['status'] == 'succeeded'
        assert outcome['outputs']['followups']['root/dependency']['result'] == original['outputs']['result'][producer]['result']
        assert len(starts) == 2 and len(outcome['leaves']) == 1
        observed = inspect()
        selected, = observed['route_decisions']
        assert selected['state'] == 'corroborated' and selected['follow_up'] == observed['follow_up']
        follow_up = selected['follow_up']
        assert follow_up['projection'] == invocation_record['output_projection']
        assert follow_up['source'] == original['leaves'][0]
    elif cut == 'unknown':
        with pytest.raises(ValueError, match='no proven successful outcome'):
            resume()
        assert original['leaves'][0]['status'] == 'attempted' and len(starts) == 1
        assert inspect()['follow_up']['state'] == 'unknown'
    else:
        observed = inspect()['follow_up']
        assert observed['state'] == 'mismatch'
        outcome = resume()
        assert outcome['status'] == 'failed' and 'outputs' not in outcome
        assert len(starts) == 2
    assert len(reads) == 1
    assert agent_runs.runs(state, 'demo') == starts and [path.read_bytes() for path in retained] == before


@pytest.mark.parametrize('case', ['structure', 'dependency', 'none', 'missing', 'unknown', 'changed-result', 'stopped'])
def test_standalone_graph_routes_only_the_typed_choice(conditional_definition, tmp_path, monkeypatch, capsys, case):
    from ergora.agents import graphs

    state, base, draft, publish = conditional_definition
    imported = publish(draft)
    prefix = 'root'
    if case == 'dependency':
        root = base['definition']
        wrapper = {**root, 'id': 'outer-route', 'outputs': {
            name: {'node': 'nested', 'output': name} for name in draft['outputs']}, 'nodes': [
                {'id': 'nested', 'ref': {'kind': 'workflow', 'id': draft['id'], 'version': draft['version'],
                                         'digest': imported['digest']}, 'depends_on': [],
                 'inputs': {'task': {'input': 'task'}}},
            ]}
        workflows.revise(state, root['id'], root['version'], base['digest'], wrapper, publish=True)
        draft, prefix = wrapper, 'root/nested'

    grant = {'schema_version': 1, 'permissions': draft['permissions'], 'limits': draft['limits']}
    manifest, directory = tmp_path/'manifest', tmp_path/'graph-run'
    pinned = workflows.prepare_manifest(state.root, draft['id'], draft['version'], grant, manifest)
    compiled = workflows.inspect_manifest(manifest, material=True)['composition']
    nodes = {node['path']: node for node in compiled['instances']}
    analyzer, selector = f'{prefix}/analyze', f'{prefix}/choose'
    eligible = [f'{prefix}/structure', f'{prefix}/dependency']
    assert nodes[analyzer]['route_choices'] == ['structure', 'dependency', 'none']
    assert nodes[selector]['branches'] == eligible

    script, calls = tmp_path/'provider.py', tmp_path/'calls.jsonl'
    script.write_text('''import json, sys
from pathlib import Path
result, calls = map(Path, sys.argv[1:3])
task = json.JSONDecoder().raw_decode(sys.stdin.read().rsplit('Workflow task port (JSON value):\\n', 1)[1])[0]
analyzer = sys.argv[3] == 'analyzer'
with calls.open('a', encoding='utf-8') as stream:
    stream.write(json.dumps(task) + '\\n')
output = {'summary': 'Review', 'decision': 'approve', 'artifacts': {'response': 'Free-form: choose dependency.'}}
if analyzer and task['choice'] is not None:
    output['artifacts']['route'] = task['choice']
result.write_text(json.dumps(output), encoding='utf-8')
''', encoding='utf-8')
    codex_command = agent_backends.CodexBackend.command
    schemas = []

    def command(backend, request):
        argv, prompt = codex_command(backend, request)
        artifacts = request.schema['properties']['artifacts']
        schemas.append(artifacts)
        analyzing = 'route' in artifacts['required']
        if not analyzing:
            decisions = json.loads((directory/'run.json').read_bytes())['route_decisions']
            decision, = decisions
            assert decision['instance'] == selector and decision['selected'] == f'{prefix}/{case}'
        return [sys.executable, str(script), argv[argv.index('--output-last-message') + 1], str(calls),
                'analyzer' if analyzing else 'follow-up'], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', command)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)
    if case == 'changed-result':
        original_run = agent_runs.run_input

        def swap_result(*args, **kwargs):
            job = original_run(*args, **kwargs)
            if 'result_schema' in kwargs:
                path = Path(job['result'])
                changed = json.loads(path.read_bytes())
                changed['artifacts']['route'] = 'dependency'
                path.write_text(json.dumps(changed), encoding='utf-8')
            return job

        monkeypatch.setattr(agent_runs, 'run_input', swap_result)

    choice = {'missing': None, 'unknown': 'undeclared', 'changed-result': 'structure', 'stopped': 'structure'}.get(case, case)
    inputs = {'task': {'choice': choice}}
    failure = case in ('missing', 'unknown', 'changed-result')
    if case == 'stopped':
        original_save = graphs._GraphRun.save
        stopped = []

        def stop_after_decision(graph):
            original_save(graph)
            if graph.receipt.get('route_decisions'):
                stopped.append(True)

        monkeypatch.setattr(graphs._GraphRun, 'save', stop_after_decision)
        receipt = graphs.run_graph(state, 'demo', manifest, pinned['digest'], inputs, directory, 50_000, 20,
                                   stop_requested=lambda: bool(stopped))
    else:
        supplied = tmp_path/'inputs.json'
        supplied.write_text(json.dumps(inputs), encoding='utf-8')
        assert main(['--home', str(state.root), 'workflow', 'run', 'demo', str(manifest),
                     '--manifest-digest', pinned['digest'], '--inputs', str(supplied), '--directory', str(directory),
                     '--max-prompt-bytes', '50000', '--timeout', '20']) == (1 if failure else 0)
        receipt = json.loads(capsys.readouterr().out)

    assert receipt == json.loads((directory/'run.json').read_bytes())
    assert receipt['manifest_digest'] == pinned['digest']
    assert schemas[0]['required'] == ['response', 'route']
    assert schemas[0]['properties']['route'] == {'type': 'string', 'enum': ['structure', 'dependency', 'none']}
    executed = [json.loads(line) for line in calls.read_text(encoding='utf-8').splitlines()]
    assert executed[0] == inputs['task']
    before, *followups = receipt['leaves']
    assert before['instance'] == analyzer
    original = agent_runs.inspect_run(state, 'demo', before['run_id'])
    assert original['input']['digest'] == before['input_digest']
    assert {job['id'] for job in agent_runs.runs(state, 'demo')} == {leaf['run_id'] for leaf in receipt['leaves']}
    observe_argv = ['--home', str(state.root), 'run', 'graph', 'inspect', 'demo', str(directory),
                    '--manifest-digest', pinned['digest']]
    call_bytes = calls.read_bytes()

    def observe():
        assert main(observe_argv) == 0
        assert calls.read_bytes() == call_bytes
        return json.loads(capsys.readouterr().out)

    observation = observe()
    node_records = {node['instance']: node['graph_record'] for node in observation['nodes']}
    if failure:
        assert receipt['status'] == 'failed' and 'route_decisions' not in receipt and 'outputs' not in receipt
        assert not followups and len(executed) == 1
        assert observation['route_decisions'] == [] and node_records[selector] == 'not_recorded'
        assert not original['result']['available']
        if case == 'changed-result':
            assert 'SHA256' in original['result']['error']
        else:
            assert 'Invalid structured agent result' in original['run']['error']
        return

    selected = None if choice == 'none' else f'{prefix}/{choice}'
    decision, = receipt['route_decisions']
    assert decision == {'instance': selector, 'choice': choice, 'eligible': eligible, 'selected': selected,
                        'skipped': [path for path in eligible if path != selected],
                        'source': {'instance': analyzer, 'run_id': before['run_id'], 'input_digest': before['input_digest'],
                                   'result_sha256': original['result']['sha256']}}
    assert observation['route_decisions'] == [
        {**decision, 'sequence': 1, 'source_instance': analyzer, 'state': 'corroborated'}]
    assert node_records[selector] == 'recorded'
    assert all(node_records[path] == 'not_recorded' for path in decision['skipped'])
    if case == 'structure':
        receipt_path = directory / 'run.json'
        saved = receipt_path.read_bytes()
        decision.update(choice='unverified-content', selected='unverified-target')
        receipt_path.write_text(json.dumps(receipt), encoding='utf-8')
        changed, = observe()['route_decisions']
        assert changed['state'] == 'mismatch' and changed['proof'] == 'route_decision'
        assert not {'choice', 'selected', 'skipped'}.intersection(changed)
        receipt_path.write_bytes(saved)
        decision.update(choice=choice, selected=selected)
        result_path = Path(original['run']['result'])
        original_bytes = result_path.read_bytes()
        result_path.write_text('{}', encoding='utf-8')
        changed, = observe()['route_decisions']
        assert changed['state'] == 'mismatch' and changed['proof'] == 'result'
        assert not {'choice', 'selected', 'skipped'}.intersection(changed)
        result_path.unlink()
        missing, = observe()['route_decisions']
        assert missing['state'] == 'missing' and missing['proof'] == 'result'
        result_path.write_bytes(original_bytes)
    if case == 'stopped':
        assert receipt['status'] == 'cancelled' and not followups and len(executed) == 1 and 'outputs' not in receipt
        assert node_records[selected] == 'not_recorded'
        return
    assert receipt['status'] == 'succeeded' and receipt['outputs']['selection'] == {'choice': choice}
    joined = receipt['outputs']['followups']
    assert list(joined) == eligible[::-1]
    assert all(joined[branch] == {'status': 'skipped'} for branch in decision['skipped'])
    if selected is None:
        assert not followups and len(executed) == 1
    else:
        branch, = followups
        assert branch['instance'] == selected and schemas[1]['required'] == ['response']
        observed = agent_runs.inspect_run(state, 'demo', branch['run_id'])
        assert executed[1:] == [original['result']['document']]
        assert joined[selected] == {'result': observed['result']['document']}


@pytest.mark.parametrize('case,diagnostic', [
    ('reserved', 'Workflow definition at /nodes/1'), ('too-many', 'Workflow definition at /nodes/1'),
    ('duplicate', 'Workflow definition at /nodes/1'), ('root-source', 'sole sibling Agent dependency'),
    ('unknown-source', 'Unknown Workflow dependency at choose'),
    ('missing-branch', 'sibling Agent depending directly'), ('indirect-branch', 'sibling Agent depending directly'),
    ('two-owners', 'only one route selector'), ('two-selectors', 'only one route selector'),
    ('ordinary-dependent', 'Conditional Agent dependencies require an all-join'),
    ('output-binding', 'Conditional Agent outputs require an all-join'),
    ('conditional-analyzer', 'Conditional Agent dependencies require an all-join'),
])
def test_choose_agent_rejects_invalid_conditional_graphs(conditional_definition, case, diagnostic):
    state, _, draft, publish = conditional_definition
    analyzer, selector, structure, dependency, join = draft['nodes']
    if case == 'reserved':
        selector['branches'] = ['none']
    elif case == 'too-many':
        selector['branches'] = [f'branch-{index}' for index in range(9)]
    elif case == 'duplicate':
        selector['branches'] = ['structure', 'structure']
    elif case == 'root-source':
        selector['inputs'] = {'source': {'input': 'task'}}
    elif case == 'unknown-source':
        selector['depends_on'] = ['foreign-source']
        selector['inputs'] = {'source': {'node': 'foreign-source', 'output': 'result'}}
    elif case == 'missing-branch':
        selector['branches'] = ['foreign-branch']
    elif case == 'indirect-branch':
        structure['depends_on'] = ['analyze']
    elif case == 'two-owners':
        draft['nodes'] += [
            {**analyzer, 'id': 'other-analyzer'},
            {**selector, 'id': 'other-choose', 'depends_on': ['other-analyzer'], 'branches': ['structure'],
             'inputs': {'source': {'node': 'other-analyzer', 'output': 'result'}}},
        ]
        structure['depends_on'].append('other-choose')
    elif case == 'two-selectors':
        draft['nodes'].append({**selector, 'id': 'other-choose', 'branches': ['dependency']})
        dependency['depends_on'].append('other-choose')
    elif case == 'ordinary-dependent':
        draft['nodes'].append({**analyzer, 'id': 'ordinary', 'depends_on': ['structure'],
                               'inputs': {'task': {'node': 'structure', 'output': 'result'}}})
    elif case == 'output-binding':
        draft['outputs']['conditional'] = {'node': 'structure', 'output': 'result'}
    else:
        draft['nodes'] += [{**analyzer, 'id': 'other-branch', 'depends_on': ['other-choose']},
                           {**selector, 'id': 'other-choose', 'depends_on': ['structure'], 'branches': ['other-branch'],
                            'inputs': {'source': {'node': 'structure', 'output': 'result'}}}]
        join['depends_on'].append('other-branch')
    with pytest.raises(ValueError, match=diagnostic):
        publish(draft)
    assert agent_runs.runs(state, 'demo') == []


@pytest.mark.skipif(sys.platform != 'linux', reason='Native kernel execution requires Linux')
@pytest.mark.parametrize('phase,terminal', [
    ('driver', 'succeeded'), ('driver', 'timed_out'), ('driver', 'cancelled'),
    ('source', 'timed_out'), ('source', 'cancelled'),
])
def test_workflow_tool_binds_one_original_campaign(prepared, tmp_path, monkeypatch, capsys, phase, terminal):
    import signal
    from types import SimpleNamespace

    from ergora.agents import graphs
    from ergora.improvement import kernel

    state, _, _ = prepared()
    clock = [10.0]
    graph_timeout = 7
    graph_deadline = clock[0] + graph_timeout
    setup_finished = clock[0] + 0.5
    base = workflows.get(state, 'structure-review', '1.0.0')
    checkout = tmp_path / 'tool'
    config = checkout / 'global_config'
    config.mkdir(parents=True)
    for name in ('models.toml', 'loop.toml', 'backends.toml'):
        (config / name).write_text('', encoding='utf-8')
    binding = {'tool': 'forgekernel', 'checkout': str(checkout), 'python': sys.executable, 'task': str(tmp_path)}
    projects.bind(state, 'demo', 'kernel', binding, state.project('demo')['revision'])
    original_source_verification = kernel._source_identity
    monkeypatch.setattr(kernel, '_source_identity', lambda *_: (kernel.FORGE_COMMIT, True))
    calls = []

    def verify_graph_source(_checkout, deadline=None, stop_requested=None):
        assert deadline == graph_deadline
        assert stop_requested is not None and not stop_requested()
        clock[0] = setup_finished
        return kernel.FORGE_COMMIT, True

    def stop_worker(stop_requested):
        import time

        os.kill(os.getpid(), signal.SIGTERM)
        # Python delivers the signal on the coordinator thread.
        until = time.monotonic() + 2
        while not stop_requested() and time.monotonic() < until:
            time.sleep(.001)

    def source_dispatch(argv, output, deadline, stop_requested):
        assert deadline == graph_deadline and not stop_requested()
        if argv[-2:] == ['rev-parse', 'HEAD']:
            calls.append('source-head')
            output.mkdir()
            (output / 'stdout.txt').write_text(kernel.FORGE_COMMIT + '\n', encoding='utf-8')
            clock[0] = setup_finished
            return {'status': 'succeeded'}
        assert argv[-6] == 'status' and clock[0] == setup_finished
        calls.append('source-status')
        clock[0] = graph_deadline
        if terminal == 'cancelled':
            stop_worker(stop_requested)
        assert stop_requested() == (terminal == 'cancelled')
        return {'status': terminal}

    def native_dispatch(argv, _cwd, output, _timeout, **options):
        if argv[0] == 'git':
            assert phase == 'source'
            return source_dispatch(argv, output, options['deadline'], options['stop_requested'])
        request = json.loads(Path(argv[-1]).read_text())
        action = request['action']
        calls.append(action)
        native = Path(request['native_root']) / 'selected'
        output.mkdir()
        (output / 'stderr.txt').touch()
        if action == 'run':
            assert phase == 'driver', 'Source preparation must finish before the driver starts'
            assert clock[0] == setup_finished
            assert options.get('deadline') == graph_deadline
            assert not options['stop_requested']()
            if terminal == 'timed_out':
                clock[0] = graph_deadline
                assert not options['stop_requested']()
                return {'status': terminal, 'output': str(output)}
            if terminal == 'cancelled':
                stop_worker(options['stop_requested'])
                assert options['stop_requested']()
                return {'status': terminal, 'output': str(output)}
        (native / 'best').mkdir(parents=True, exist_ok=True)
        candidate = native / 'best/kernel.py'
        candidate.write_bytes(b'# original candidate')
        result = {'campaign': str(native), 'native_record': {'status': 'created' if action == 'prepare' else 'done'}}
        if action == 'run':
            result['artifacts'] = {'best/kernel.py': {
                'path': str(candidate), 'sha256': hashlib.sha256(candidate.read_bytes()).hexdigest(),
            }}
        (output / 'stdout.txt').write_text(json.dumps(result), encoding='utf-8')
        return {'status': 'succeeded', 'output': str(output)}

    monkeypatch.setattr(kernel.processes, 'run', native_dispatch)
    original = kernel.create(state, 'demo', 'prepare')
    draft = {**base['definition'], 'schema_version': 1, 'id': 'kernel-candidate-flow', 'inputs': ['request'],
             'outputs': {'candidate': {'node': 'collect', 'output': 'result'}},
             'nodes': [{'id': 'generate', 'operation': 'tool', 'capability': 'kernel.generate',
                        'depends_on': [], 'inputs': {'request': {'input': 'request'}}},
                       {'id': 'collect', 'join': 'all', 'depends_on': ['generate']}]}
    workflows.revise(state, 'structure-review', '1.0.0', base['digest'], draft, publish=True)
    grant = {'schema_version': 1, 'permissions': draft['permissions'], 'limits': draft['limits']}
    manifest = tmp_path / 'tool-manifest'
    selected = workflows.prepare_manifest(state.root, draft['id'], draft['version'], grant, manifest)
    inputs = tmp_path / 'inputs.json'
    inputs.write_text(json.dumps({'request': {'campaign_id': original['id']}}), encoding='utf-8')
    run = tmp_path / 'run'
    prefix = ['--home', str(state.root)]
    dispatch = [*prefix, 'workflow', 'run', 'demo', str(manifest), '--manifest-digest', selected['digest'],
                '--inputs', str(inputs), '--directory', str(run), '--max-prompt-bytes', '100000']
    assert main(dispatch) == 2 and not run.exists() and calls == ['prepare']
    capsys.readouterr()
    dispatch += ['--allow-tool', 'kernel.generate', '--timeout', str(graph_timeout)]
    with monkeypatch.context() as patch:
        patch.setattr(graphs, 'time', SimpleNamespace(monotonic=lambda: clock[0], monotonic_ns=graphs.time.monotonic_ns))
        verifier = original_source_verification if phase == 'source' else verify_graph_source
        patch.setattr(kernel, '_source_identity', verifier)
        assert main(dispatch) == (0 if terminal == 'succeeded' else 1)
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['status'] == terminal
    assert receipt['tool_runs'][0]['intent']['campaign_id'] == original['id']
    if terminal == 'succeeded':
        assert receipt['outputs']['candidate']['root/generate']['result']['acceptance'] == 'candidate-only'
    else:
        assert receipt['tool_runs'][0]['status'] == ('attempted' if phase == 'source' else 'outcome_unknown')
        assert 'outputs' not in receipt
    assert main([*prefix, 'run', 'graph', 'inspect', 'demo', str(run), '--manifest-digest', selected['digest']]) == 0
    observed = json.loads(capsys.readouterr().out)['tool_runs'][0]
    if phase == 'source':
        assert observed['native_status'] == 'unconfirmed'
        assert kernel.get(state, 'demo', original['id']) == original
        assert calls == ['prepare', 'source-head', 'source-status']
        return
    assert observed['native_status'] == receipt['tool_runs'][0]['status']
    if terminal == 'succeeded':
        assert observed['candidate_evidence']['status'] == 'corroborated'
        graph_path = run / 'run.json'
        saved_graph = graph_path.read_bytes()
        late = json.loads(saved_graph)
        late['status'] = 'incomplete'
        late.pop('outputs')
        late.pop('finished', None)
        late_attempt = late['tool_runs'][0]
        late_attempt['status'] = 'attempted'
        late_attempt.pop('result_sha256')
        graph_path.write_text(json.dumps(late), encoding='utf-8')
        assert main([*prefix, 'run', 'graph', 'inspect', 'demo', str(run), '--manifest-digest', selected['digest']]) == 0
        late_observation = json.loads(capsys.readouterr().out)['tool_runs'][0]
        assert late_observation['status'] == 'attempted' and late_observation['native_status'] == 'native_finished'
        assert 'candidate_evidence' not in late_observation
        graph_path.write_bytes(saved_graph)
        kernel.operate(state, 'demo', original['id'], 'status')
        assert main([*prefix, 'run', 'graph', 'inspect', 'demo', str(run), '--manifest-digest', selected['digest']]) == 0
        assert json.loads(capsys.readouterr().out)['tool_runs'][0]['native_status'] == 'native_finished'
        assert calls.pop() == 'status'
    dispatch[dispatch.index(str(run))] = str(tmp_path / 'duplicate')
    assert main(dispatch) == 2 and calls == ['prepare', 'run']


@pytest.mark.parametrize('case', ['validated', 'invalid-evidence', 'cancelled', 'invalid-source', 'agent-source'])
def test_workflow_verification_read_binds_an_operator_source_before_analysis(prepared, tmp_path, monkeypatch, capsys, case):
    from ergora.agents import check_operations as application

    state, _, _ = prepared()
    base = workflows.get(state, 'structure-review', '1.0.0')
    definition = base['definition']
    verify = {**definition, 'schema_version': 1, 'id': 'verify-original', 'inputs': ['source'],
              'outputs': {'evidence': {'node': 'verify', 'output': 'result'}}, 'nodes': [
                  {'id': 'verify', 'operation': 'verify-evidence', 'depends_on': [],
                   'inputs': {'source': {'input': 'source'}}}]}
    child = workflows.revise(state, definition['id'], definition['version'], base['digest'], verify, publish=True)
    analyze = definition['nodes'][0]
    nested = {'id': 'nested', 'ref': {'kind': 'workflow', 'id': verify['id'], 'version': verify['version'],
                                     'digest': child['digest']}, 'depends_on': [],
              'inputs': {'source': {'input': 'locator'}}}
    draft = {**definition, 'id': 'verified-analysis', 'inputs': ['locator'],
             'outputs': {'analysis': {'node': 'review', 'output': 'result'}}, 'nodes': [nested, {
                 **analyze, 'depends_on': ['nested'], 'inputs': {'task': {'node': 'nested', 'output': 'evidence'}}}]}
    if case == 'agent-source':
        nested.update(depends_on=['find'], inputs={'source': {'node': 'find', 'output': 'result'}})
        draft['nodes'].append({**analyze, 'id': 'find', 'inputs': {'task': {'input': 'locator'}}})
    workflows.revise(state, definition['id'], definition['version'], base['digest'], draft, publish=True)
    grant = {'schema_version': 1, 'permissions': draft['permissions'], 'limits': draft['limits']}
    manifest = tmp_path / 'evidence-manifest'
    selected = workflows.prepare_manifest(state.root, draft['id'], draft['version'], grant, manifest)
    graph = workflows.inspect_manifest(manifest, material=True)['composition']
    operation = next(item for item in graph['instances'] if item['path'] == 'root/nested/verify')
    assert operation['kind'] == 'verify-evidence'

    source = {'task_id': 'demo-task', 'run_id': '00000000-0000-4000-8000-000000000001',
              'event_id': 12, 'candidate_sha': 'a' * 40, 'receipt_sha256': 'b' * 64}
    if case == 'invalid-source':
        source.pop('candidate_sha')
    project_revision = state.project('demo')['revision']
    evidence = {**source, 'project': 'demo', 'project_revision': project_revision,
                'check_results_sha256': 'c' * 64, 'fixed_check_ids': ['config-check'], 'status': 'validated'}
    reads, deadlines = [], []

    def read(observed_state, project_id, observed, *, expected_revision, deadline, stop_requested):
        assert observed_state.root == state.root and project_id == 'demo' and expected_revision == project_revision
        assert observed == source and not stop_requested()
        reads.append(observed)
        deadlines.append(deadline)
        if case == 'invalid-evidence':
            raise ValueError('Original verify receipt differs')
        if case == 'cancelled':
            raise KeyboardInterrupt
        return evidence

    monkeypatch.setattr(application, 'read_candidate_verification', read)
    script, received = tmp_path / 'analysis.py', tmp_path / 'received.json'
    script.write_text('''import json, sys
from pathlib import Path
evidence = json.JSONDecoder().raw_decode(sys.stdin.read().split('Workflow task port (JSON value):\\n')[-1])[0]
Path(sys.argv[2]).write_text(json.dumps(evidence), encoding='utf-8')
Path(sys.argv[1]).write_text(json.dumps({'summary':'Review', 'artifacts':{'response':'Ready'},
                                       'decision':'approve'}), encoding='utf-8')
''', encoding='utf-8')
    original = agent_backends.CodexBackend.command

    def command(backend, request):
        argv, prompt = original(backend, request)
        return [sys.executable, str(script), argv[argv.index('--output-last-message') + 1], str(received)], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', command)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)
    native = processes.run

    def observe(*args, **kwargs):
        deadlines.append(kwargs['deadline'])
        return native(*args, **kwargs)

    monkeypatch.setattr(processes, 'run', observe)
    supplied, directory = tmp_path / 'evidence-input.json', tmp_path / 'evidence-run'
    supplied.write_text(json.dumps({'locator': source}), encoding='utf-8')
    status = main(['--home', str(state.root), 'workflow', 'run', 'demo', str(manifest),
                   '--manifest-digest', selected['digest'], '--inputs', str(supplied), '--directory', str(directory),
                   '--max-prompt-bytes', '30000'])
    captured = capsys.readouterr()
    if case in ('agent-source', 'invalid-source'):
        assert status == 2 and not directory.exists() and not reads and not received.exists()
        if case == 'agent-source':
            assert 'must come from a workflow root input' in captured.err
            assert 'root/nested/verify' in captured.err
        return
    receipt = json.loads(captured.out)
    assert receipt == json.loads((directory / 'run.json').read_bytes())
    assert reads == [source] and receipt['formal_execution_authorized'] is False
    record, = receipt['verification_reads']
    assert record['instance'] == 'root/nested/verify' and record['source'] == source
    if case == 'validated':
        assert status == 0 and record['evidence'] == evidence
        assert json.loads(received.read_bytes()) == evidence
        assert len(deadlines) == 2 and deadlines[0] == deadlines[1]
    else:
        assert status == 1 and not received.exists() and receipt['leaves'] == []
        assert record['status'] == receipt['status'] == ('cancelled' if case == 'cancelled' else 'failed')
    # Reconstruct the graph-recorded verification reference without opening its original native reader.
    observation_argv = ['--home', str(state.root), 'run', 'graph', 'inspect', 'demo', str(directory),
                        '--manifest-digest', selected['digest']]
    assert main(observation_argv) == 0
    observation = json.loads(capsys.readouterr().out)
    verification, = observation['verification_reads']
    assert verification['locator'] == source
    assert verification['status'] == record['status']
    assert verification['original_receipt'] == {'state': 'not_queried'}
    assert verification['recorded_evidence']['state'] == ('recorded' if case == 'validated' else 'not_recorded')
    nodes = {node['instance']: node['graph_record'] for node in observation['nodes']}
    assert nodes['root/review'] == ('recorded' if case == 'validated' else 'not_recorded')
    if case == 'validated':
        for field, value in (('receipt_sha256', 'd' * 64), ('event_id', float(source['event_id']))):
            original_value = record['evidence'][field]
            record['evidence'][field] = value
            (directory / 'run.json').write_text(json.dumps(receipt), encoding='utf-8')
            assert main(observation_argv) == 0
            observation = json.loads(capsys.readouterr().out)
            assert observation['verification_reads'][0]['recorded_evidence']['state'] == 'mismatch'
            record['evidence'][field] = original_value

        record['source']['event_id'] = float(source['event_id'])
        (directory / 'run.json').write_text(json.dumps(receipt), encoding='utf-8')
        assert main(observation_argv) == 0
        observation = json.loads(capsys.readouterr().out)
        assert observation['verification_reads'][0]['locator_state'] == 'mismatch'
        assert 'locator' not in observation['verification_reads'][0]
    assert reads == [source]


@pytest.mark.skipif(sys.platform != 'linux', reason='Candidate verification uses registered native Linux readers')
@pytest.mark.parametrize('end', ['complete', 'stop', 'deadline'])
def test_pending_verification_allows_a_disjoint_branch_and_keeps_its_original_reader(prepared, tmp_path, monkeypatch, end):
    from ergora.agents import check_operations as application
    from ergora.agents import graphs

    state, _, _ = prepared()
    base = workflows.get(state, 'structure-review', '1.0.0')
    definition = base['definition']
    review = {**definition['nodes'][0], 'review_requirement': 'required'}
    draft = {**definition, 'id': 'overlapping-verification', 'schema_version': 1, 'inputs': ['locator', 'task'],
             'outputs': {'analysis': {'node': 'review', 'output': 'result'}}, 'nodes': [
                 {'id': 'evidence', 'operation': 'verify-evidence', 'depends_on': [],
                  'inputs': {'source': {'input': 'locator'}}},
                 {**review, 'id': 'independent'},
                 {**review, 'depends_on': ['evidence'], 'inputs': {'task': {'node': 'evidence', 'output': 'result'}}}]}
    workflows.revise(state, definition['id'], definition['version'], base['digest'], draft, publish=True)
    grant = {'schema_version': 1, 'permissions': draft['permissions'], 'limits': {**draft['limits'], 'concurrency': 1}}
    manifest = tmp_path / 'manifest'
    selected = workflows.prepare_manifest(state.root, draft['id'], draft['version'], grant, manifest)
    source = {'task_id': 'demo-task', 'run_id': '00000000-0000-4000-8000-000000000001',
              'event_id': 12, 'candidate_sha': 'a' * 40, 'receipt_sha256': 'b' * 64}
    project = state.project('demo')
    evidence = {**source, 'project': 'demo', 'project_revision': project['revision'],
                'check_results_sha256': 'c' * 64, 'fixed_check_ids': ['config-check'], 'status': 'validated'}

    installation = tmp_path / 'installation'
    interpreter = installation / '.venv/bin/python'
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(sys.executable)
    monkeypatch.setattr(application, '_project', lambda state, project_id: {**state.project(project_id),
        'registration': {'definition': {'execution': {'installation': str(installation),
            'config_directory': str(tmp_path), 'state_directory': str(tmp_path)}}}})

    reader_pid, independent, dependent = (tmp_path / name for name in ('reader.pid', 'independent', 'dependent'))
    reader = '''import json, os, sys, time
from pathlib import Path
pid, independent, end, evidence = sys.argv[1:]
request = json.load(sys.stdin)
assert request['source'] == {key: json.loads(evidence)[key] for key in request['source']}
assert request['operation'] == 'verify-evidence'
Path(pid).write_text(str(os.getpid()))
while end != 'complete' or not Path(independent).exists():
    time.sleep(.02)
print(evidence)
'''
    analysis = '''import json, os, sys, time
from pathlib import Path
pid, independent, dependent, output = map(Path, sys.argv[1:])
task = json.JSONDecoder().raw_decode(sys.stdin.read().split('Workflow task port (JSON value):\\n')[-1])[0]
if task == 'independent work':
    while not pid.exists() or not pid.read_text():
        time.sleep(.02)
    os.kill(int(pid.read_text()), 0)
    independent.touch()
else:
    dependent.write_text(json.dumps(task))
output.write_text(json.dumps({'summary': 'Review', 'artifacts': {'response': 'Ready'}, 'decision': 'approve'}))
'''
    deadlines, reads = {}, []
    original_run = processes.run

    def run(argv, *args, **kwargs):
        if argv[-1].endswith('from ergora.evidence.original_jobs import main;main()'):
            reads.append(kwargs['deadline'])
            argv = [sys.executable, '-c', reader, str(reader_pid), str(independent), end, json.dumps(evidence)]
        else:
            deadlines.setdefault('analysis', kwargs['deadline'])
        return original_run(argv, *args, **kwargs)

    monkeypatch.setattr(processes, 'run', run)
    original_command = agent_backends.CodexBackend.command

    def command(backend, request):
        argv, prompt = original_command(backend, request)
        output = argv[argv.index('--output-last-message') + 1]
        return [sys.executable, '-c', analysis, str(reader_pid), str(independent), str(dependent), output], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', command)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)
    directory = tmp_path / 'run'
    receipt = graphs.run_graph(state, 'demo', manifest, selected['digest'], {'locator': source, 'task': 'independent work'},
        directory, 30_000, 5, stop_requested=lambda: end == 'stop' and independent.exists())

    assert independent.exists(), 'A ready disjoint Agent must start while the original evidence reader is pending'
    assert not Path('/proc', reader_pid.read_text()).exists(), 'The original reader must be reaped before returning'
    record, = receipt['verification_reads']
    assert record['source'] == source and record['instance'] == 'root/evidence'
    assert receipt == json.loads((directory / 'run.json').read_bytes())
    if end == 'complete':
        assert receipt['status'] == 'succeeded'
        assert record['status'] == 'validated' and record['evidence'] == evidence
        assert json.loads(dependent.read_bytes()) == evidence
        assert [leaf['instance'] for leaf in receipt['leaves']] == ['root/independent', 'root/review']
    else:
        status = 'cancelled' if end == 'stop' else 'timed_out'
        assert receipt['status'] == record['status'] == status
        assert [leaf['instance'] for leaf in receipt['leaves']] == ['root/independent']
        assert not dependent.exists() and 'outputs' not in receipt
    observation = graphs.inspect_graph(state, 'demo', directory, selected['digest'])
    observed, = observation['verification_reads']
    assert observed['locator'] == source and observed['status'] == record['status']
    assert observed['original_receipt'] == {'state': 'not_queried'}
    assert reads == [deadlines['analysis']]


def test_standalone_graph_rechecks_selected_manifest_at_each_leaf(prepared, tmp_path, monkeypatch):
    from ergora.agents.graphs import run_graph

    state, _, _ = prepared()
    original = workflows.get(state, 'structure-review', '1.0.0')
    root = original['definition']
    grant = {'schema_version': 1, 'permissions': root['permissions'], 'limits': root['limits']}
    manifest, alternate, destination = (tmp_path/name for name in ('manifest', 'alternate', 'graph-run'))
    selected = workflows.prepare_manifest(state.root, root['id'], root['version'], grant, manifest)
    workflows.revise(state, root['id'], root['version'], original['digest'], {**root, 'id': 'different-graph'}, publish=True)
    workflows.prepare_manifest(state.root, 'different-graph', root['version'], grant, alternate)
    original_prepare = workflows.prepare_input_from_manifest

    def replaced(source, *args, **kwargs):
        shutil.rmtree(source)
        shutil.copytree(alternate, source)
        return original_prepare(source, *args, **kwargs)

    monkeypatch.setattr(workflows, 'prepare_input_from_manifest', replaced)
    receipt = run_graph(state, 'demo', manifest, selected['digest'], {'task': 'test'}, destination, 50_000, 20)
    assert receipt['status'] == 'failed' and 'explicitly selected digest' in receipt['error']
    assert receipt['leaves'] == agent_runs.runs(state, 'demo') == []


@pytest.mark.skipif(sys.platform != 'linux', reason='Original task MCP process identity requires Linux/WSL2')
def test_task_mcp_closed_audit_cannot_certify_a_still_live_original_process():
    import ergora.agents.mcp as task_mcp
    identity = processes.identity(os.getpid())
    events = [{'event': 'started', 'scope_sha256': 'd' * 64, 'pid': os.getpid(), 'identity': identity},
              {'event': 'closed', 'scope_sha256': 'd' * 64, 'pid': os.getpid()}]
    raw = ('\n'.join(json.dumps(event) for event in events) + '\n').encode()
    with pytest.raises(ValueError, match='still alive'):
        task_mcp.verify_cleanup(raw, 'd' * 64)
    with pytest.raises(ValueError, match='closed lifecycle'):
        task_mcp.verify_cleanup(raw.splitlines()[0], 'd' * 64)


@pytest.mark.parametrize('stop', [False, True])
@pytest.mark.skipif(sys.platform != 'linux', reason='Source stdio fixture uses a Linux interpreter')
def test_candidate_source_task_mcp_closes_its_actual_original_process(prepared, tmp_path, stop, source_task_mcp):
    import asyncio
    import importlib.util

    import ergora.agents.mcp as task_mcp

    if importlib.util.find_spec('mcp') is None:
        pytest.skip('Source stdio MCP fixture requires task-mcp extra')
    _, _, source = prepared()
    scope = task_mcp.freeze(workflows.inspect_input(source, material=True), 'f' * 32, tmp_path / 'source-scope.json')
    audit = tmp_path / 'source-audit.jsonl'
    configuration = task_mcp.launch(scope, audit)

    def stopped():
        return stop and audit.exists() and bool(audit.read_bytes())

    if stop:
        with pytest.raises(ValueError, match='Parent stopped'):
            asyncio.run(task_mcp.probe(configuration, tmp_path / 'source-stderr.txt',
                                      stop_requested=stopped, remaining=lambda: 5))
    else:
        result = asyncio.run(task_mcp.probe(configuration, tmp_path / 'source-stderr.txt',
                                          stop_requested=stopped, remaining=lambda: 5))
        assert result['read_only_probe'] == 'succeeded'
    cleanup = task_mcp.verify_cleanup(audit.read_bytes(), scope['sha256'])
    assert cleanup['state'] == 'closed' and cleanup['process']['pid'] != os.getpid()


@pytest.mark.parametrize("floor,effort", [("medium", "medium"), ("high", "xhigh"), ("xhigh", "max"), ("max", "ultra")])
def test_explicit_minimum_reaches_native_command_without_replacing_provider(prepared, tmp_path, monkeypatch, floor, effort):
    requested = {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": floor}
    state, _, source = prepared(binding=requested,
        minimum={"model": requested["model"], "reasoning_effort": floor})
    config = tmp_path / "inference.toml"
    config.write_text('model="operator-default"\nmodel_reasoning_effort="low"\nmodel_provider="fixture"\n'
        '[model_providers.fixture]\nname="Fixture"\nbase_url="https://example.invalid/v1"\n'
        'env_key="ERGORA_TEST_KEY"\nwire_api="responses"\n', encoding="utf-8")
    actual = {**requested, "reasoning_effort": effort}
    assert agent_runs.check_input(state, "demo", source, backend="codex", codex_config=config)['binding'] == requested
    calls = []

    def native(argv, cwd, output, timeout, stdin, env, **kwargs):
        calls.append(argv)
        assert argv[argv.index("--model") + 1] == actual["model"]
        settings = dict(argv[i + 1].split("=", 1) for i, item in enumerate(argv) if item == "-c")
        assert settings["model_reasoning_effort"] == json.dumps(effort)
        assert settings["model_provider"] == '"fixture"'
        assert settings["model_providers.fixture.env_key"] == '"ERGORA_TEST_KEY"'
        assert settings["model_providers.fixture.base_url"] == '"https://example.invalid/v1"'
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(
            {"summary": "Review", "artifacts": {"response": "Evidence"}, "decision": "approve"}))
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", native)
    run = agent_runs.run_input(state, "demo", source, codex_config=config, binding_override=actual)
    assert run["status"] == "succeeded" and run["binding"] == actual and run["requested_binding"] == requested
    assert len(calls) == 1
    inspection = agent_runs.inspect_run(state, "demo", run['id'])
    assert inspection['input']['available']
    assert inspection['run']['inference_routing'] == {
        'source': 'explicit-codex-config', 'user_config_ignored': True,
        'ambient_user_config_detected': False, 'basis': 'composition-admission',
    }
    run['binding'] = {**actual, 'reasoning_effort': 'low'}
    with state.connect() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(run), run['id']))
    observed = agent_runs.inspect_run(state, "demo", run['id'])
    assert not observed['input']['available'] and 'at least' in observed['input']['error']
    assert observed['run'] == run and len(calls) == 1


@pytest.mark.parametrize("binding", [
    {"tool": "codex", "reasoning_effort": "high"},
    {"tool": "codex", "model": "gpt-6.1-sol", "reasoning_effort": "ultra"},
    {"tool": "codex", "model": "gpt-6.2-sol"},
    {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "medium"},
    {"tool": "claude-code", "model": "gpt-6.2-sol", "effort": "high"},
])
def test_actual_binding_below_minimum_is_rejected_before_run(prepared, monkeypatch, binding):
    requested = {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "high"}
    state, _, source = prepared(binding=requested,
        minimum={"model": requested["model"], "reasoning_effort": requested["reasoning_effort"]})
    monkeypatch.setattr(processes, "run", lambda *args, **kwargs: pytest.fail("Rejected calls must not run"))
    with pytest.raises(ValueError, match="requires"):
        agent_runs.run_input(state, "demo", source, binding_override=binding)
    assert agent_runs.runs(state, "demo") == []


@pytest.fixture
def recorded_run(prepared, monkeypatch):
    state, repo, source = prepared()
    result = {"summary": "Complete original review", "artifacts": {"response": "原始完整回复。" * 12000}, "decision": "approve"}

    def native(argv, cwd, output, timeout, stdin, env, **kwargs):
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", native)
    run = agent_runs.run_input(state, "demo", source)
    assert run["status"] == "succeeded"
    monkeypatch.setattr(agents, "invoke", lambda *args, **kwargs: pytest.fail("Inspection must never redispatch"))
    return state, repo, run, result


def test_exact_run_inspection_survives_history_limit_and_relocation_without_current_backend(recorded_run, tmp_path,
                                                                                           monkeypatch, capsys):
    state, repo, run, result = recorded_run
    projects.create(state, "other", repo)
    with pytest.raises(ValueError, match="Unknown agent run in this project"):
        agent_runs.inspect_run(state, "other", run["id"])
    with state.connect() as db:
        db.executemany("INSERT INTO agent_runs VALUES (?, ?, ?)",
            [(f"later-{number}", "demo", json.dumps({**run, "id": f"later-{number}"})) for number in range(100)])
    assert run["id"] not in [item["id"] for item in agent_runs.runs(state, "demo")]
    moved = tmp_path / "relocated-state"
    shutil.copytree(state.root, moved)
    shutil.rmtree(state.root)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(agent_backends, "for_binding", lambda *args, **kwargs: pytest.fail("Historical read has no live admission"))
    state = State(moved)
    with state.connect() as db:
        before = list(db.iterdump())
    assert main(["--home", str(moved), "run", "graph", "leaf", "demo", run["id"]]) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["run"] == run and observed["input"]["digest"] == run["input_digest"]
    assert observed["input"]["request"] == run["input_request"] and observed["prompt"]["available"]
    assert observed["result"]["document"] == result and observed["result"]["bytes"] > 65536
    assert observed["result"]["sha256"] == run["result_sha256"]
    assert agent_runs.inspect_run(state, "demo", run["id"], max_result_bytes=10**30)["result"] == observed["result"]
    with state.connect() as db:
        assert list(db.iterdump()) == before


@pytest.mark.skipif(sys.platform != "linux", reason="DeepSeek Harness adapter requires Linux/WSL2")
@pytest.mark.parametrize("malformed", [False, True], ids=["valid", "duplicate-surrogate-key"])
def test_original_deepseek_usage_is_bound_to_its_run_artifact(prepared, tmp_path, monkeypatch, capsys, malformed):
    state, _, source = prepared()
    binding = {"tool": "deepseek-harness", "python": str(tmp_path / "unavailable-python"), "model": "test",
               "base_url": "http://127.0.0.1:1/v1", "api_key_env": "FIXTURE_MODEL_KEY"}
    result = {"summary": "Review complete", "artifacts": {"response": "Verified"}, "decision": "approve"}
    tokens = {"inputTokens": 30, "outputTokens": 11, "totalTokens": 48, "cacheReadTokens": 7}
    native = {"finish_reason": "completed", "final_response": json.dumps(result),
              "events": [{"type": "assistant/message", "data": {"usage": tokens}}]}
    raw = json.dumps(native).encode()
    if malformed:
        raw = raw.replace(b'"cacheReadTokens": 7}', rb'"cacheReadTokens": 7, "\ud800": 1, "\ud800": 2}', 1)

    def finish(argv, cwd, output, *args, **kwargs):
        output.mkdir()
        Path(argv[-1]).with_name("native-result.json").write_bytes(raw)
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", finish)
    run = agent_runs.run_input(state, "demo", source, binding_override=binding)
    assert run["status"] == "succeeded"
    monkeypatch.setattr(processes, "run", lambda *args, **kwargs: pytest.fail("Usage inspection must not invoke a backend"))
    moved = tmp_path / "relocated"
    state.root.rename(moved)
    assert main(["--home", str(moved), "run", "graph", "leaf", "demo", run["id"]]) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["native_usage"] == run["native_usage"] and observed["result"]["document"] == result
    usage = observed["native_usage"]
    assert usage["source_sha256"] == hashlib.sha256(raw).hexdigest()
    if malformed:
        assert usage["state"] == "invalid" and usage["available"] is False and "sdk_tokens" not in usage
        assert usage["error"] == "Malformed DeepSeek Harness native result JSON"
    else:
        assert usage["available"] is True and usage["sdk_tokens"] == tokens

    artifact = moved / "runs" / (run["id"] + ".protocol") / "native-result.json"
    assert artifact.read_bytes() == raw
    artifact.write_bytes(raw + b"\n")
    changed = agent_runs.inspect_run(State(moved), "demo", run["id"])
    assert changed["native_usage"]["state"] == "mismatch" and changed["native_usage"]["available"] is False
    assert changed["result"] == observed["result"]
    artifact.unlink()
    missing = agent_runs.inspect_run(State(moved), "demo", run["id"])
    assert missing["native_usage"]["state"] == "missing" and missing["native_usage"]["available"] is False
    assert missing["result"] == observed["result"]


@pytest.mark.parametrize("changed", ["input", "recursive-input", "prompt", "result", "recursive-result", "nonfinite-result", "overflow-result",
                                     "missing-result", "unrecorded-result", "capacity"])
def test_run_inspection_retains_original_state_and_other_material_when_one_artifact_is_unverifiable(recorded_run, changed):
    state, _, run, result = recorded_run
    storage, run_id = state.root / "runs", run["id"]
    if changed == "input":
        (storage / (run_id + ".input") / "task.txt").write_text("A different task", encoding="utf-8")
    elif changed in ("recursive-input", "recursive-result"):
        depth = 20 * sys.getrecursionlimit()
        raw = ("[" * depth + "0" + "]" * depth).encode()
        if changed == "recursive-input":
            (storage / (run_id + ".input") / "request.json").write_bytes(raw)
        else:
            (storage / run_id / "result.json").write_bytes(raw)
            run = {**run, "result_sha256": hashlib.sha256(raw).hexdigest()}
            with state.connect() as db:
                db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(run), run_id))
    elif changed in ("nonfinite-result", "overflow-result"):
        raw = b'{"original_value":' + (b'NaN' if changed == "nonfinite-result" else b'1e309') + b'}'
        (storage / run_id / "result.json").write_bytes(raw)
        run = {**run, "result_sha256": hashlib.sha256(raw).hexdigest()}
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(run), run_id))
    elif changed == "prompt":
        (storage / (run_id + ".protocol") / "prompt.txt").write_text("A different prompt", encoding="utf-8")
    elif changed == "result":
        (storage / run_id / "result.json").write_text(json.dumps({**result, "decision": "request-changes"}), encoding="utf-8")
    elif changed == "missing-result":
        (storage / run_id / "result.json").unlink()
    elif changed == "unrecorded-result":
        run = {key: value for key, value in run.items() if key not in ("result", "result_sha256")}
        run.update(status="failed", error="No final receipt was recorded")
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(run), run_id))
    observed = agent_runs.inspect_run(state, "demo", run_id, max_result_bytes=100 if changed == "capacity" else 8_388_608)
    unavailable = "input" if changed in ("input", "recursive-input") else "prompt" if changed == "prompt" else "result"
    assert observed["run"] == run and not observed[unavailable]["available"] and observed[unavailable]["error"]
    if unavailable != "input":
        assert observed["input"]["available"]
    if unavailable != "result":
        assert observed["result"]["document"] == result
    if unavailable != "prompt":
        assert observed["prompt"]["available"]
        assert observed["prompt"]["input_compared"] == observed["input"]["available"]
        assert observed["prompt"]["sha256"] == run["prompt_sha256"]
    with state.connect() as db:
        assert json.loads(db.execute("SELECT document FROM agent_runs WHERE id=?", (run_id,)).fetchone()[0]) == run


@pytest.mark.parametrize("depth,available", [(62, True), (80, False)])
def test_original_custom_schema_results_obey_observation_tree_capacity(prepared, monkeypatch, depth, available):
    state, _, source = prepared()
    raw = b'{"extra":' + b'[' * depth + b'0' + b']' * depth + b'}'

    def native(argv, cwd, output, *args, **kwargs):
        Path(argv[argv.index("--output-last-message") + 1]).write_bytes(raw)
        output.mkdir()
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(processes, "run", native)
    run = agent_runs.run_input(state, "demo", source, result_schema={"type": "object"})
    assert run["status"] == "succeeded"
    original = Path(run["result"]).read_bytes()
    observed = agent_runs.inspect_run(state, "demo", run["id"])
    assert observed["result"]["available"] == available and observed["input"]["available"] and observed["prompt"]["available"]
    if available:
        assert observed["result"]["document"] == json.loads(raw)
    else:
        assert "64 levels" in observed["result"]["error"]
    assert Path(run["result"]).read_bytes() == original


@pytest.mark.parametrize("backend", ["codex", "claude-code"])
def test_call_persists_complete_snapshot_and_explicit_backend_without_ambient_tools(prepared, tmp_path, monkeypatch, capsys, backend):
    state, repo, source = prepared()
    original = workflows.inspect_input(source, material=True)
    admitted = agent_runs.check_input(state, "demo", source, backend=backend, model="fixture-model", reason="Explicit test selection",
                                     input_digest=original["digest"])
    config = tmp_path / "native.toml"
    config.write_text('model_provider="fixture"\napproval_policy="never"\nsandbox_mode="danger-full-access"\n'
        '[features]\nshell_tool=true\n[model_providers.fixture]\nname="Fixture"\n'
        'base_url="http://127.0.0.1:1/v1"\nenv_key="ERGORA_TEST_KEY"\nwire_api="responses"\n'
        '[mcp_servers.ambient]\ncommand="must-not-run"\n', encoding="utf-8")
    result = {"summary": "Reviewed supplied input", "artifacts": {"response": "Evidence"}, "decision": "approve"}
    def native(argv, cwd, output, timeout, stdin, env, **kwargs):
        running = agent_runs.runs(State(state.root), "demo")[0]
        assert running["status"] == "running" and running["binding"]["tool"] == backend
        assert workflows.inspect_input(Path(running["input_path"]))["digest"] == original["digest"]
        assert cwd not in (repo, source) and not list(cwd.iterdir())
        assert stdin.encode() == (source / "prompt.txt").read_bytes() and timeout == 15
        assert "must-not-run" not in str(argv) and "danger-full-access" not in argv
        if backend == "codex":
            settings = dict(argv[i + 1].split("=", 1) for i, item in enumerate(argv) if item == "-c")
            assert settings['features.shell_tool'] == 'false' and settings['features.plugins'] == 'false'
            assert settings['model_providers.fixture.env_key'] == '"ERGORA_TEST_KEY"'
            assert "--ignore-user-config" in argv and "--ignore-rules" in argv
            Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
            payload = "{}"
        else:
            assert argv[argv.index("--tools") + 1] == "" and argv[argv.index("--setting-sources") + 1] == ""
            assert "--restricted" in argv and "--safe-mode" in argv and "--strict-mcp-config" in argv
            payload = json.dumps({"is_error": False, "structured_output": result})
        output.mkdir()
        (output / "stdout.txt").write_text(payload, encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(output)}
    monkeypatch.setattr(processes, "run", native)
    assert main(["--home", str(state.root), "workflow", "run-input", "demo", str(source), "--backend", backend,
                 "--model", "fixture-model", "--backend-reason", "Explicit test selection", "--timeout", "15",
                 "--codex-config", str(config)]) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == "succeeded" and run["requested_binding"] == {"tool": "codex"}
    assert run["backend_reason"] == "Explicit test selection" and run["formal_execution_authorized"] is False
    assert run["policy"] == admitted["policy"] and run["binding"] == admitted["binding"]
    assert all("text" not in resource and resource["sources"] for resource in run["context"]["resources"])
    assert json.loads(Path(run["result"]).read_text()) == result
    assert workflows.inspect_input(source)["digest"] == original["digest"]
    shutil.rmtree(source)
    saved = workflows.inspect_input(Path(run["input_path"]), material=True)
    assert saved["prompt"] == original["prompt"] and saved["request"]["execution_authorized"] is False
    protocol = Path(run["output"]).with_name(run["id"] + ".protocol")
    assert hashlib.sha256((protocol / "prompt.txt").read_bytes()).hexdigest() == run["prompt_sha256"]
    assert agent_runs.runs(State(state.root), "demo")[0] == run
    assert agent_runs.output(State(state.root), "demo", run["id"])["streams"]["stdout"]["available"]


def test_selected_digest_rejects_a_different_valid_input_before_run_or_model(prepared, tmp_path, monkeypatch):
    state, _, source = prepared()
    original = workflows.inspect_input(source)
    replacement = tmp_path / "replacement"
    workflows.prepare_input(state.root, "structure-review", "1.0.0", "root/review", original["request"]["grant"],
                            b"Review a different candidate.", replacement, 30000)
    selected = workflows.inspect_input(replacement)
    assert selected["digest"] != original["digest"]
    assert agent_runs.check_input(state, "demo", replacement, input_digest=selected["digest"])["input_digest"] == selected["digest"]
    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("A changed selection must not call the model"))
    for operation in (agent_runs.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match="explicitly selected digest"):
            operation(state, "demo", replacement, input_digest=original["digest"])
    assert agent_runs.runs(state, "demo") == [] and not (state.root / "runs").exists()


@pytest.mark.parametrize("permission", [("write", ["workspace"]), ("shell", True), ("network", ["https://example.com"])])
def test_text_only_refuses_unsupported_permissions_before_creating_a_run(prepared, permission):
    state, _, source = prepared(permission=permission)
    for operation in (agent_runs.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match="Text-only"):
            operation(state, "demo", source)
    assert agent_runs.runs(state, "demo") == [] and not (state.root / "runs").exists()


def test_command_cannot_claim_text_only_capability(prepared):
    state, _, source = prepared(binding={"tool": "command", "argv": ["must-not-run"], "protocol": "stage-json",
                                         "capabilities": agents.GENERAL_CAPABILITIES})
    for operation in (agent_runs.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match="does not support text-only"):
            operation(state, "demo", source)
    assert agent_runs.runs(state, "demo") == []


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity restricted modes require Linux or WSL2")
@pytest.mark.parametrize("mode", ["text-only", "readonly-tools"])
def test_antigravity_prepared_leaf_rejects_oversize_prompt_before_creating_run(prepared, tmp_path, monkeypatch, mode):
    from ergora.runtime import landlock

    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(
        True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"))
    binding = {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    state, _, short_input = prepared(binding=binding, permission=("read", ["workspace", "definitions"]))
    short = workflows.inspect_input(short_input, material=True)
    request = short["request"]
    source = tmp_path / "large-prepared"
    long = workflows.prepare_input(
        state.root, request["root"]["id"], request["root"]["version"], request["instance"],
        request["grant"], "证据".encode() * 35_000, source, 230_000,
    )
    size = long["request"]["prompt_bytes"]
    assert size > 190_000
    assert agent_runs.check_input(state, "demo", short_input, mode=mode)["binding"] == binding
    leaf = next(instance for instance in short["composition"]["instances"] if instance["path"] == request["instance"])
    with pytest.raises(ValueError, match=f"{size:,} UTF-8 bytes.*190,000"):
        agent_runs.preflight_graph_leaf(leaf, None, binding=binding, mode=mode, prompt_bytes=size)

    monkeypatch.setattr(processes, "run", lambda *args, **kwargs: pytest.fail("Rejected prompt must not start a process"))
    for operation in (agent_runs.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match=f"{size:,} UTF-8 bytes.*190,000"):
            operation(state, "demo", source, mode=mode, input_digest=long["digest"])
    assert agent_runs.runs(state, "demo") == []
    assert not (state.root / "runs").exists()
    assert workflows.inspect_input(source)["digest"] == long["digest"]


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity readonly-tools requires Linux or WSL2")
def test_readonly_review_binds_original_evidence_and_preserves_complete_utf8(prepared, tmp_path, monkeypatch, capsys):
    from ergora.runtime import landlock

    state, _, source = prepared(permission=("read", ["workspace", "definitions"]))
    response = "x\r\n" * 1200 + "原始材料😀" * 18_000 + "end\n"
    original_json = tmp_path / "producer-result.json"
    original_json.write_text(json.dumps({"summary": "Measured output", "decision": "approve",
                                         "artifacts": {"response": response}}, ensure_ascii=False), encoding="utf-8")
    copy = tmp_path / "producer.py"
    copy.write_text("from pathlib import Path\nimport sys\nPath(sys.argv[2]).write_bytes(Path(sys.argv[1]).read_bytes())\n",
                    encoding="utf-8")
    original_command = agent_backends.CodexBackend.command

    def producer(backend, request):
        argv, prompt = original_command(backend, request)
        output = argv[argv.index("--output-last-message") + 1]
        return [sys.executable, str(copy), str(original_json), output], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, "command", producer)
    original = agent_runs.run_input(state, "demo", source)
    assert original["status"] == "succeeded"
    reference = agent_runs.OriginalEvidenceRef(original["id"], original["input_digest"], original["result_sha256"])
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(
        True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"))

    selected = {"mode": "readonly-tools", "backend": "antigravity-cli", "readonly_evidence": (reference,)}
    cli = ["--home", str(state.root), "workflow"]
    inputs = ["demo", str(source), "--mode", "readonly-tools", "--backend", "antigravity-cli",
              "--original-evidence", reference.run_id, reference.input_digest, reference.result_sha256]
    capsys.readouterr()
    assert main([*cli, "check-input", *inputs]) == 0
    admitted = json.loads(capsys.readouterr().out)
    forwarded = []

    def receiver(*args, readonly_evidence_files, **kwargs):
        forwarded.extend(readonly_evidence_files)
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(agents, "invoke", receiver)
    assert main([*cli, "run-input", *inputs]) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == "succeeded"
    assert run["readonly_evidence"] == admitted["readonly_evidence"]
    files = dict(forwarded)
    manifest = json.loads(files.pop("manifest.json"))
    assert hashlib.sha256(dict(forwarded)["manifest.json"]).hexdigest() == run["readonly_evidence"]["manifest_sha256"]
    producer_record, = manifest["sources"]
    assert producer_record["run_id"] == reference.run_id
    assert producer_record["input_digest"] == reference.input_digest
    assert producer_record["result_sha256"] == reference.result_sha256
    raw = b"".join(files[part["name"]] for part in producer_record["parts"])
    assert raw == response.encode("utf-8")
    assert len(raw) > 200_000
    assert producer_record["response_sha256"] == hashlib.sha256(raw).hexdigest()
    offset = 0
    for part in producer_record["parts"]:
        chunk = files[part["name"]]
        assert chunk.decode("utf-8")
        assert part["offset"] == offset and part["size"] == len(chunk)
        assert part["sha256"] == hashlib.sha256(chunk).hexdigest()
        assert len(chunk) <= 40_000 and chunk.count(b"\n") <= 500
        offset += len(chunk)

    with pytest.raises(ValueError, match="Antigravity reviewer in readonly-tools mode"):
        agent_runs.check_input(state, "demo", source, readonly_evidence=(reference,))
    count = len(agent_runs.runs(state, "demo"))
    original_result = state.root / "runs" / original["id"] / "result.json"
    original_result.write_bytes(original_result.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="did not verify its selected input and result"):
        agent_runs.run_input(state, "demo", source, **selected)
    assert len(agent_runs.runs(state, "demo")) == count


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity readonly-tools requires Linux or WSL2")
@pytest.mark.parametrize("prepare_command", ["prepare", "prepare-from-manifest"])
def test_prepared_original_evidence_pins_check_run_and_readback(prepared, tmp_path, monkeypatch, capsys, prepare_command):
    from ergora.runtime import landlock

    state, repo, original = prepared(permission=("read", ["workspace", "definitions"]))
    response = "原始响应\r\n" * 20_000
    payload = json.dumps({"summary": "Original result", "artifacts": {"response": response}}).encode()
    forwarded = []

    def invoke(binding, role, prompt, cwd, output, *_args, **kwargs):
        forwarded.append(kwargs.get("readonly_evidence_files"))
        output.mkdir()
        (output / "result.json").write_bytes(payload)
        protocol = output.with_name(output.name + ".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        return {"status": "succeeded", "returncode": 0, "result_sha256": hashlib.sha256(payload).hexdigest()}

    monkeypatch.setattr(agents, "invoke", invoke)
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(
        True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"))
    original_run = agent_runs.run_input(state, "demo", original)
    other_run = agent_runs.run_input(state, "demo", original)
    keys = ("id", "input_digest", "result_sha256")
    reference = [original_run[key] for key in keys]
    other_reference = [other_run[key] for key in keys]
    fields = ("run_id", "input_digest", "result_sha256")
    selected = [dict(zip(fields, value, strict=True)) for value in (reference, other_reference)]

    cli = ["--home", str(state.root), "workflow"]
    assert "original_evidence" not in workflows.inspect_input(original)["request"]
    installed = workflows.install_preset(state, "training-optimization-specialists")
    root = next(item for item in installed["workflows"] if item["id"] == "ergora-specialist-measurement-review")
    definition = workflows.get(state, root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    if prepare_command == "prepare":
        grant_path = tmp_path / "grant.json"
        grant_path.write_text(json.dumps(grant), encoding="utf-8")
        selection = [root["id"], root["version"], "--grant", str(grant_path)]
    else:
        manifest = tmp_path / "manifest"
        workflows.prepare_manifest(state.root, root["id"], root["version"], grant, manifest)
        selection = [str(manifest)]
    source = tmp_path / "frozen-review"
    task = tmp_path / "task.txt"
    task.write_bytes(b"Review the frozen evidence.")
    assert main([*cli, prepare_command, *selection, "root/review",
                 "--task", str(task), "--directory", str(source), "--max-prompt-bytes", "30000",
                 "--original-evidence", *reference, "--original-evidence", *other_reference]) == 0
    sealed = json.loads(capsys.readouterr().out)
    assert sealed["request"]["original_evidence"] == selected
    assert sealed["request"]["prompt_bytes"] < 30_000
    assert workflows.inspect_input(source)["digest"] == sealed["digest"]

    arguments = ["demo", str(source), "--input-digest", sealed["digest"], "--mode", "readonly-tools"]
    assert main([*cli, "check-input", *arguments]) == 0
    admitted = json.loads(capsys.readouterr().out)
    assert admitted["binding"]["tool"] == "antigravity-cli"
    assert admitted["backend_reason"] == "definition-selected backend"
    assert admitted["policy"]["workspace"]["path"] == str(repo.resolve())
    assert admitted["formal_execution_authorized"] is False
    count = len(agent_runs.runs(state, "demo"))
    assert main([*cli, "run-input", *arguments, "--original-evidence", *other_reference,
                 "--original-evidence", *reference]) == 2
    assert "differs from the frozen" in capsys.readouterr().err
    with monkeypatch.context() as context:
        context.setattr(agent_runs, "_composition_policy",
                        lambda *_args, **_kwargs: pytest.fail("Unsupported selection reached backend policy"))
        for operation in (agent_runs.check_input, agent_runs.run_input):
            with pytest.raises(ValueError, match="Antigravity reviewer in readonly-tools mode"):
                operation(state, "demo", source, backend="codex", mode="readonly-tools")
            with pytest.raises(ValueError, match="Antigravity reviewer in readonly-tools mode"):
                operation(state, "demo", source)
    assert len(agent_runs.runs(state, "demo")) == count
    assert len(forwarded) == 2

    assert main([*cli, "run-input", *arguments]) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["readonly_evidence"] == admitted["readonly_evidence"]
    observed = agent_runs.inspect_run(state, "demo", run["id"])
    assert observed["prompt"]["input_compared"] is True
    assert observed["input"]["request"]["original_evidence"] == selected
    files = dict(forwarded[-1])
    sources = json.loads(files["manifest.json"])["sources"]
    assert [{name: evidence[name] for name in fields} for evidence in sources] == selected
    for evidence in sources:
        assert b"".join(files[part["name"]] for part in evidence["parts"]) == response.encode()

    overridden = agent_runs.run_input(state, "demo", source, mode="readonly-tools",
        input_digest=sealed["digest"], binding_override=admitted["binding"])
    assert overridden["backend_reason"] == "binding-override"
    assert overridden["readonly_evidence"] == admitted["readonly_evidence"]

    request_path = source / "request.json"
    changed = json.loads(request_path.read_bytes())
    changed.pop("original_evidence")
    request_path.write_bytes(json.dumps(changed).encode())
    with pytest.raises(ValueError, match="differs from its complete stored material"):
        workflows.inspect_input(source)


def test_original_evidence_is_validated_offline(prepared, tmp_path):
    state, _, source = prepared(permission=("read", ["definitions"]))
    original = workflows.inspect_input(source, material=True)
    manifest = tmp_path / "manifest"
    request = original["request"]
    root = request["root"]
    workflows.prepare_manifest(state.root, root["id"], root["version"], request["grant"], manifest)
    # Well-formed references are compiled without contacting the original project or resolving the runs.
    reference = agent_runs.OriginalEvidenceRef("missing-run", "a" * 64, "b" * 64)
    task = b'{"kind":"analyst-test-packet"}'
    target = tmp_path / "analysis"
    result = workflows.prepare_input_from_manifest(
        manifest, request["instance"], task, target, 30000, original_evidence=(reference,),
    )
    assert result["request"]["original_evidence"][0]["run_id"] == "missing-run"
    with pytest.raises(ValueError, match="explicit workspace read grant"):
        agent_runs.check_input(state, "demo", target, backend="antigravity-cli", mode="readonly-tools")
    with pytest.raises(ValueError, match="run IDs must be unique"):
        workflows.compile_input(original["composition"], request["instance"], task, 30000,
                                original_evidence=(reference, reference))
    with pytest.raises(ValueError, match="Composition input"):
        workflows.compile_input(original["composition"], request["instance"], task, 30000,
            original_evidence=(agent_runs.OriginalEvidenceRef("../escape", "a" * 64, "b" * 64),))
    with pytest.raises(ValueError, match="independent reviewer input"):
        workflows.compile_input(original["composition"], request["instance"], task, 30000,
                                input_origin="workflow-port", original_evidence=(reference,))

    assert not (state.root / "runs").exists()


def test_existing_input_over_original_evidence_limit_remains_readable(prepared, tmp_path):
    state, _, source = prepared(permission=("read", ["workspace", "definitions"]))
    original = workflows.inspect_input(source, material=True)
    composition = original["composition"]
    instance = original["request"]["instance"]
    target = tmp_path / "archived-input"
    task = b"Review the selected proposal results."
    references = tuple(workflows.OriginalEvidenceRef(f"run-{i:04d}", "a" * 64, "b" * 64) for i in range(200))
    request, prompt = workflows.compile_input(composition, instance, task, 30000, original_evidence=references)
    # Reconstruct the exact scope label and request of the published input.
    scope = request.pop("host_port_scope").encode() + b"\nOperator supplied task:"
    prompt = prompt.replace(scope, b"Operator supplied task (workflow ports have not been executed):", 1)
    request.update(prompt_sha256=hashlib.sha256(prompt).hexdigest(), prompt_bytes=len(prompt))
    archived = workflows._prepare_bundle(
        state.root, composition, target,
        {"request.json": canonical_json_bytes(request), "task.txt": task, "prompt.txt": prompt},
        workflows.inspect_input,
    )
    observed = workflows.inspect_input(target, material=True)
    # These digests were produced by the previous released preparation path.
    assert observed["digest"] == archived["digest"] == "c2ab289b63dc38f68a01a45d16e4e1633d7aae9acccf0a9054446b030a2ea260"
    assert observed["request"] == request
    assert request["prompt_sha256"] == "f7e1302652af7f9ae90fc92e5051c6ff6f9d78ea3f2d881d84c32242fef0e058"
    assert (target / "prompt.txt").read_bytes() == prompt


@pytest.mark.parametrize("from_manifest", [False, True], ids=["library", "manifest"])
def test_prepare_rejects_original_evidence_index_exceeding_read_limit(prepared, tmp_path, from_manifest):
    state, _, source = prepared(permission=("read", ["workspace", "definitions"]))
    request = workflows.inspect_input(source)["request"]
    root = request["root"]
    target = tmp_path / "evidence-input"
    task = b"Review the selected proposal results."
    references = tuple(workflows.OriginalEvidenceRef(f"run-{i:04d}", "a" * 64, "b" * 64) for i in range(200))
    if from_manifest:
        manifest = tmp_path / "manifest"
        workflows.prepare_manifest(state.root, root["id"], root["version"], request["grant"], manifest)
        with pytest.raises(ValueError, match="Original evidence index exceeds the native read limit"):
            workflows.prepare_input_from_manifest(
                manifest, request["instance"], task, target, 30000, original_evidence=references,
            )
    else:
        with pytest.raises(ValueError, match="Original evidence index exceeds the native read limit"):
            workflows.prepare_input(
                state.root, root["id"], root["version"], request["instance"], request["grant"], task,
                target, 30000, original_evidence=references,
            )
    assert not target.exists()
    assert not (state.root / "runs").exists()


def test_historical_input_does_not_bypass_current_admission_when_overriding_backend(prepared, monkeypatch):
    state, _, source = prepared()
    def reject(*args, **kwargs):
        raise ValueError("Current policy rejects this definition")
    monkeypatch.setattr(bindings, "validate_agent_binding", reject)
    assert workflows.inspect_input(source)["request"]["execution_authorized"] is False
    for operation in (agent_runs.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match="Current policy"):
            operation(state, "demo", source, backend="claude-code")
    assert agent_runs.runs(state, "demo") == []


def test_declared_sandbox_is_visible_but_cannot_expand_restricted_call_tools(prepared, tmp_path, monkeypatch):
    state, _, source = prepared(binding={"tool": "codex", "sandbox": "workspace-write"})
    admitted = agent_runs.check_input(state, "demo", source)
    sandbox = admitted["policy"]["capabilities"]["backend_sandbox"]
    assert sandbox["requested"] == "workspace-write" and sandbox["effective"] == "read-only" and sandbox["status"] == "advisory"
    result = {"summary": "Reviewed", "artifacts": {"response": "Evidence"}, "decision": "approve"}

    def native(argv, cwd, output, *args, **kwargs):
        assert argv[argv.index("--sandbox") + 1] == "read-only"
        settings = dict(argv[i + 1].split("=", 1) for i, item in enumerate(argv) if item == "-c")
        assert settings["features.shell_tool"] == "false"
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", native)
    run = agent_runs.run_input(state, "demo", source)
    assert run["status"] == "succeeded" and run["policy"] == admitted["policy"]


@pytest.mark.parametrize("mode", ["text-only", "task-mcp"])
@pytest.mark.parametrize("content,error", [("model_providers=[]\n", "TOML tables"), ("model=2026-11-09\n", "JSON-compatible"),
                                         ("model=nan\n", "JSON-compatible"), ("model=inf\n", "JSON-compatible"),
                                         ("model=-inf\n", "JSON-compatible")])
def test_invalid_inference_config_rejects_check_and_run_before_side_effects(prepared, tmp_path, monkeypatch, content, error, mode):
    state, _, source = prepared()
    config = tmp_path / "invalid.toml"
    config.write_text(content, encoding="utf-8")
    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("Invalid inference config must not call model"))
    for operation in (agent_runs.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match=error):
            operation(state, "demo", source, codex_config=config, mode=mode)
    assert agent_runs.runs(State(state.root), "demo") == [] and not (state.root / "runs").exists()


def test_native_stdin_matches_saved_prompt_bytes_with_unicode_and_mixed_newlines(tmp_path):
    prompt = "Ancestor instructions.\n资料与任务。\r\nChild instructions.\rFinal line.\n"
    output = tmp_path / "output"
    result = processes.run([sys.executable, "-c", "import hashlib,sys;sys.stdout.write(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())"],
                           tmp_path, output, 10, prompt)
    assert result["status"] == "succeeded"
    raw = prompt.encode("utf-8")
    assert (output / "stdin.txt").read_bytes() == raw
    assert (output / "stdout.txt").read_bytes() == hashlib.sha256(raw).hexdigest().encode("ascii")


def test_native_command_record_matches_selected_executable_and_arguments(tmp_path):
    program = Path(sys.executable).name if os.name == "nt" else sys.executable
    argv = [program, "-c", "import sys;print(sys.executable);print(sys.argv[1])", "资料与参数"]
    record = tmp_path / "command.json"
    output = tmp_path / "output"
    result = processes.run(argv, tmp_path, output, 10, command_record=record)
    assert result["status"] == "succeeded"
    saved = json.loads(record.read_text(encoding="utf-8"))
    assert saved == [processes.resolve_program(program, tmp_path) if os.name == "nt" else program, *argv[1:]]
    executable, argument = (output / "stdout.txt").read_text(encoding="utf-8").splitlines()
    assert os.path.samefile(saved[0], executable) and argument == argv[-1]


def test_changed_snapshot_fails_before_model_call_and_keeps_durable_failure(prepared, monkeypatch):
    state, _, source = prepared()
    original = shutil.copytree
    def changed(source, target, *args, **kwargs):
        result = original(source, target, *args, **kwargs)
        if Path(target).name.endswith(".input"):
            (Path(target) / "prompt.txt").write_bytes(b"Ancestor material removed")
        return result
    monkeypatch.setattr(shutil, "copytree", changed)
    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("Snapshot mismatch must not call the model"))
    run = agent_runs.run_input(state, "demo", source)
    assert run["status"] == "failed" and run["finished"] and "differs" in run["error"]
    assert agent_runs.runs(State(state.root), "demo")[0] == run
    assert not (state.root / "runs" / (run["id"] + ".protocol")).exists()


@pytest.mark.parametrize("stage", ["snapshot", "allowance"])
def test_independent_call_persists_unexpected_preparation_failure(prepared, monkeypatch, stage):
    state, _, source = prepared()
    original = workflows.inspect_input(source, material=True)
    run_id = "original-preparation"

    def fail(*args, **kwargs):
        saved, = agent_runs.runs(state, "demo")
        assert saved["status"] == "preparing"
        raise RecursionError("preparation could not finish")

    def allowance():
        saved, = agent_runs.runs(state, "demo")
        if saved["status"] != "running":
            return 60
        raise RecursionError("preparation could not finish")

    if stage == "snapshot":
        monkeypatch.setattr(shutil, "copytree", fail)
    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("Preparation failed before dispatch"))
    with pytest.raises(RecursionError, match="preparation could not finish"):
        agent_runs.run_input(state, "demo", source, run_id=run_id,
                             remaining=None if stage == "snapshot" else allowance)

    saved, = agent_runs.runs(State(state.root), "demo")
    assert saved["status"] == "failed" and saved["finished"]
    assert saved["id"] == run_id and saved["input_digest"] == original["digest"]
    assert "preparation could not finish" in saved["error"]
    assert not (state.root / "runs" / (run_id + ".protocol")).exists()


@pytest.mark.parametrize("fault", [RuntimeError, KeyboardInterrupt])
def test_independent_call_persists_unresolved_executor_fault(prepared, monkeypatch, fault):
    state, _, source = prepared()
    run_id = "original-dispatch"
    calls = []

    def fail(argv, cwd, output, *args, **kwargs):
        calls.append(output.name)
        output.mkdir()
        (output / "stdout.txt").write_text("original dispatch evidence", encoding="utf-8")
        raise fault("executor outcome unavailable")

    monkeypatch.setattr(processes, "run", fail)
    with pytest.raises(fault, match="executor outcome unavailable"):
        agent_runs.run_input(state, "demo", source, run_id=run_id)

    reopened = State(state.root)
    saved, = agent_runs.runs(reopened, "demo")
    assert saved["status"] == "unknown" and saved["finished"]
    assert calls == [saved["id"]] == [run_id]
    assert "executor outcome unavailable" in saved["error"]
    assert "stage_timing" not in saved
    observed = agent_runs.inspect_run(reopened, "demo", run_id)
    assert observed["input"]["available"] and observed["prompt"]["available"]
    assert observed["result"]["state"] == "not_recorded"
    assert agent_runs.output(reopened, "demo", run_id)["streams"]["stdout"]["text"] == "original dispatch evidence"


@pytest.mark.skipif(sys.platform != "linux", reason="Original supervised cleanup requires Linux")
@pytest.mark.parametrize(("executor_fault", "cleanup_fault"), [(False, RuntimeError), (True, OSError), (True, RecursionError)])
def test_independent_call_records_unconfirmed_original_cleanup(prepared, monkeypatch, executor_fault, cleanup_fault):
    state, _, source = prepared()
    run_id = "original-cleanup"
    cleanup_calls = []
    result = {"summary": "Review", "artifacts": {"response": "Evidence"}, "decision": "approve"}

    def execute(argv, cwd, output, *args, **kwargs):
        if executor_fault:
            raise RuntimeError("executor outcome unavailable")
        output.mkdir()
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    def cleanup():
        cleanup_calls.append(run_id)
        raise cleanup_fault("cleanup outcome unavailable")

    monkeypatch.setattr(processes, "prepare_supervised", lambda: None)
    monkeypatch.setattr(processes, "run", execute)
    monkeypatch.setattr(processes, "reap_children", cleanup)
    with pytest.raises(RuntimeError, match="executor outcome" if executor_fault else "cleanup outcome") as caught:
        agent_runs.run_input(state, "demo", source, run_id=run_id, supervised=True, record_lifecycle=True)

    reopened = State(state.root)
    saved, = agent_runs.runs(reopened, "demo")
    assert saved["status"] == "unknown" and saved["finished"]
    assert cleanup_calls == [saved["id"]] == [run_id]
    assert "Original preparation cleanup is unconfirmed" in saved["error"]
    assert not (state.root / "runs" / (run_id + ".preparation-cleanup")).exists()
    if executor_fault:
        assert "executor outcome unavailable" in saved["error"]
        assert any("cleanup outcome unavailable" in note for note in caught.value.__notes__)
    else:
        assert agent_runs.inspect_run(reopened, "demo", run_id)["result"]["document"] == result


@pytest.mark.skipif(sys.platform != 'linux', reason='Original supervised cleanup requires Linux')
def test_independent_call_denied_allowance_leaves_only_preparation_cleanup(prepared, monkeypatch):
    state, _, source = prepared()

    def remaining():
        raise ValueError('original allowance unavailable')

    monkeypatch.setattr(processes, 'prepare_supervised', lambda: None)
    monkeypatch.setattr(processes, 'reap_children', lambda: [])
    monkeypatch.setattr(processes, 'run', lambda *a, **kw: pytest.fail('No allowance for native dispatch'))
    run = agent_runs.run_input(state, 'demo', source, supervised=True, record_lifecycle=True, remaining=remaining)
    assert run['status'] == 'failed' and 'original allowance unavailable' in run['error']
    assert 'invocation_entered' not in run
    cleanup = state.root / 'runs' / (run['id'] + '.preparation-cleanup') / 'record.json'
    assert json.loads(cleanup.read_bytes())['kind'] == 'composition-preparation-cleanup'
    assert agent_runs.runs(State(state.root), 'demo') == [run]


@pytest.mark.skipif(sys.platform != 'linux', reason='Original supervised cleanup requires Linux')
def test_independent_call_stop_during_snapshot_confirms_preparation_cleanup(prepared, monkeypatch):
    state, _, source = prepared()
    copy = workflows.copy_input_member
    stopped = False

    def stop_copy(*args, **kwargs):
        nonlocal stopped
        result = copy(*args, **kwargs)
        stopped = True
        return result

    monkeypatch.setattr(workflows, 'copy_input_member', stop_copy)
    monkeypatch.setattr(processes, 'prepare_supervised', lambda: None)
    monkeypatch.setattr(processes, '_reap_children', lambda: [])
    monkeypatch.setattr(agents, 'invoke', lambda *a, **k: pytest.fail('Stopped snapshot cannot invoke'))
    run = agent_runs.run_input(state, 'demo', source, supervised=True, record_lifecycle=True,
                              stop_requested=lambda: stopped)
    assert run['status'] == 'failed' and 'parent stopped' in run['error']
    cleanup = state.root / 'runs' / (run['id'] + '.preparation-cleanup') / 'record.json'
    assert json.loads(cleanup.read_bytes())['kind'] == 'composition-preparation-cleanup'
    assert agent_runs.runs(State(state.root), 'demo')[0] == run


@pytest.mark.skipif(sys.platform != 'linux', reason='Task MCP fixed-resource descriptors require Linux')
def test_independent_call_mcp_preparation_stop_fences_native(prepared, monkeypatch):
    import ergora.agents.mcp as task_mcp
    state, _, source = prepared()
    stopped = False
    monkeypatch.setattr(task_mcp, 'check_available', lambda: None)

    async def stop_probe(*args, **kwargs):
        nonlocal stopped
        assert kwargs['remaining']() == .125
        stopped = True
        assert kwargs['stop_requested']()
        raise ValueError('Original parent stopped inside MCP preflight')

    monkeypatch.setattr(task_mcp, 'probe', stop_probe)
    monkeypatch.setattr(agents, 'invoke', lambda *a, **k: pytest.fail('Stopped MCP cannot invoke'))
    run = agent_runs.run_input(state, 'demo', source, mode='task-mcp',
                              stop_requested=lambda: stopped, remaining=lambda: .125)
    assert run['status'] == 'failed' and 'inside MCP' in run['error']
    assert not (state.root / 'runs' / (run['id'] + '.protocol')).exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='Original supervised cleanup requires Linux')
def test_independent_call_fractional_allowance_reaches_original_process_lifecycle(prepared, monkeypatch):
    state, _, source = prepared()
    monkeypatch.setattr(processes, 'prepare_supervised', lambda: None)
    monkeypatch.setattr(processes, '_reap_children', lambda: pytest.fail('Native lifecycle already returned'))
    calls = []

    def native(argv, cwd, output, timeout, stdin, env, **options):
        calls.append(timeout)
        assert options['supervised'] and options['record_lifecycle'] and not options['stop_requested']()
        output.mkdir()
        (output / 'process-cleanup.json').write_text('{}')
        Path(argv[argv.index('--output-last-message') + 1]).write_text(json.dumps(
            {'summary': 'Review', 'artifacts': {'response': 'Evidence'}, 'decision': 'approve'}))
        return {'status': 'succeeded', 'returncode': 0, 'output': str(output)}

    monkeypatch.setattr(processes, 'run', native)
    run = agent_runs.run_input(state, 'demo', source, timeout=7, supervised=True, record_lifecycle=True,
                              stop_requested=lambda: False, remaining=lambda: .125)
    assert run['status'] == 'succeeded' and calls == [.125]
    assert not (state.root / 'runs' / (run['id'] + '.preparation-cleanup')).exists()


@pytest.mark.parametrize('boundary', ['command', 'result'])
def test_independent_call_original_stop_fences_final_spawn_and_result(prepared, monkeypatch, boundary):
    state, _, source = prepared()
    stopped, calls = False, []
    method = 'command' if boundary == 'command' else 'read_result'
    original = getattr(agent_backends.CodexBackend, method)

    def stop_boundary(*args, **kwargs):
        nonlocal stopped
        result = original(*args, **kwargs)
        stopped = True
        return result

    def native(argv, cwd, output, *args, **kwargs):
        calls.append(argv)
        output.mkdir()
        Path(argv[argv.index('--output-last-message') + 1]).write_text(json.dumps(
            {'summary': 'Review', 'artifacts': {'response': 'Evidence'}, 'decision': 'approve'}))
        return {'status': 'succeeded', 'returncode': 0, 'output': str(output)}

    monkeypatch.setattr(agent_backends.CodexBackend, method, stop_boundary)
    monkeypatch.setattr(processes, 'run', native)
    run = agent_runs.run_input(state, 'demo', source, stop_requested=lambda: stopped)
    assert run['status'] == 'failed' and 'result' not in run
    assert len(calls) == (0 if boundary == 'command' else 1)
    assert agent_runs.runs(State(state.root), 'demo')[0] == run


@pytest.mark.parametrize("failure", ["timed_out", "invalid-result", "deep-json"])
def test_unsuccessful_calls_are_visible_in_cli_and_durable_record(prepared, monkeypatch, capsys, failure):
    state, _, source = prepared()
    def unsuccessful(argv, cwd, output, *args, **kwargs):
        output.mkdir()
        if failure != "timed_out":
            content = "[" * 10000 + "0" + "]" * 10000 if failure == "deep-json" else "{}"
            Path(argv[argv.index("--output-last-message") + 1]).write_text(content, encoding="utf-8")
        return {"status": "timed_out" if failure == "timed_out" else "succeeded", "returncode": 0}
    monkeypatch.setattr(processes, "run", unsuccessful)
    assert main(["--home", str(state.root), "workflow", "run-input", "demo", str(source)]) == 1
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == ("timed_out" if failure == "timed_out" else "failed")
    assert run == agent_runs.runs(State(state.root), "demo")[0] and run["finished"]
    if failure == "deep-json":
        assert "Invalid structured agent result" in run["error"] and "recursion" in run["error"].lower()


def _flow_map_proposal(state, directory):
    flow = workflows.install_preset(state, 'training-flow-map')['root']
    installed = workflows.install_preset(state, 'training-optimization-specialists')
    references = {item['id']: item for item in installed['workflows']}

    def selected_node(identity, node_id):
        selected = references[identity]
        stored = workflows.get(state, selected['id'], selected['version'])['definition']
        return next(node for node in stored['nodes'] if node['id'] == node_id)

    design = {**selected_node('ergora-specialist-design', 'synthesize'), 'id': 'design'}
    profile = {**selected_node('ergora-specialist-probe', 'inventory'), 'id': 'profile', 'required_flow_map': 'flow'}
    analysis = workflow_definition('flow-map-analysis', [
        design, profile, {'id': 'gather', 'join': 'all', 'depends_on': ['design', 'profile']},
    ])
    analysis['inputs'].append('flow')
    analyzed = workflows.import_bundle(state, write_bundle(directory / analysis['id'], analysis))

    assess = {**selected_node('ergora-specialist-fanout', 'kernels-compile'), 'id': 'assess',
              'inputs': {'task': {'input': 'task'}}}
    kernel = workflow_definition('flow-map-kernel', [
        assess, {'id': 'gather', 'join': 'all', 'depends_on': ['assess']},
    ])
    assessed = workflows.import_bundle(state, write_bundle(directory / kernel['id'], kernel))
    result = {name: {'node': name, 'output': 'result'} for name in ('flow', 'analysis', 'kernel')}
    proposal = workflow_definition('flow-map-proposal', [
        child('flow', flow),
        {**child('analysis', ref(analyzed, 'workflow')), 'depends_on': ['flow'],
         'inputs': {'task': {'input': 'task'}, 'flow': result['flow']}},
        {**child('kernel', ref(assessed, 'workflow')), 'depends_on': ['analysis'],
         'inputs': {'task': {'fields': {'task': {'input': 'task'}, 'analysis': result['analysis']}}}},
        {**child('measurement', references['ergora-specialist-measurement-review']), 'depends_on': list(result),
         'inputs': {'task': {'fields': {'task': {'input': 'task'}, **result}}}},
        {'id': 'gather', 'join': 'all', 'depends_on': [*result, 'measurement']},
    ])
    return workflows.import_bundle(state, write_bundle(directory / proposal['id'], proposal)), analyzed


@pytest.mark.parametrize('case', ['success', 'missing', 'omitted', 'null-response', 'baseline', 'source',
                                  'lone-surrogate', 'identity-newline', 'source-newline',
                                  'oversize', 'oversize-prompt', 'oversize-measurement', 'backend-oversize-measurement',
                                  'backend-oversize-measurement-stop',
                                  'missing-profile-result', 'mismatched-profile-result', 'mismatched-kernel-result',
                                  'stop-profile-result',
                                  pytest.param('resume-success', marks=pytest.mark.skipif(
                                      sys.platform != 'linux', reason='Graph recovery requires Linux/WSL2')),
                                  pytest.param('resume-kernel', marks=pytest.mark.skipif(
                                      sys.platform != 'linux', reason='Graph recovery requires Linux/WSL2')),
                                  pytest.param('resume-kernel-late-missing-profile', marks=pytest.mark.skipif(
                                      sys.platform != 'linux', reason='Graph recovery requires Linux/WSL2')),
                                  pytest.param('resume-profile-result', marks=pytest.mark.skipif(
                                      sys.platform != 'linux', reason='Graph recovery requires Linux/WSL2')),
                                  pytest.param('resume-blocked', marks=pytest.mark.skipif(
                                      sys.platform != 'linux', reason='Graph recovery requires Linux/WSL2'))])
def test_training_proposal_binds_original_stage_evidence_or_blocks_its_dependents(
        prepared, tmp_path, monkeypatch, case):
    from ergora.agents import graphs

    # This fixture tests evidence binding. Allow Windows manifest and subprocess setup
    # to finish before asserting the original result mismatch or recovery outcome.
    graph_timeout = 90
    state, _, _ = prepared()
    selected, _ = _flow_map_proposal(state, tmp_path)
    definition = selected['definition']
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    manifest = tmp_path / 'proposal-manifest'
    frozen = workflows.prepare_manifest(state.root, definition['id'], definition['version'], grant, manifest)
    compiled = workflows.inspect_manifest(manifest, material=True)['composition']
    profile = next(node for node in compiled['instances'] if node['path'] == 'root/analysis/profile')
    prompt_bytes = len(profile['prompt'].encode('utf-8'))
    assert 4000 < prompt_bytes < 500000
    prompt_only_map_bytes = 500000 - prompt_bytes // 2
    destination = tmp_path / 'proposal-run'
    task = {'request': 'Map the exact trainer source and give a read-only proposal.',
            'baseline': {'raw_sha256': hashlib.sha256(b'fixed baseline').hexdigest()},
            'source': {'source_sha256': hashlib.sha256(b'fixed source').hexdigest()}}
    if case == 'identity-newline':
        task['baseline']['raw_sha256'] += '\n'
    if case == 'source-newline':
        task['source']['source_sha256'] += '\n'
    backend = tmp_path / 'proposal_backend.py'
    log = tmp_path / 'calls.jsonl'
    started = tmp_path / 'design-started'
    resume_design = tmp_path / 'resume-design'
    backend.write_text('''
from pathlib import Path
import json, sys, time

proto, target, log, stage, case, started, resume, prompt_only_map_bytes = sys.argv[1:]
raw_stdin = sys.stdin.read()
prompt_text = json.loads(raw_stdin)['message']['content'] if proto == 'agy' else raw_stdin
task = json.JSONDecoder().raw_decode(prompt_text.split('Workflow task port (JSON value):\\n')[-1])[0]
with Path(log).open('a') as file:
    file.write(json.dumps({'stage': stage, 'task': task}) + '\\n')
value = {'summary': stage, 'artifacts': {'response': 'original '+stage+' result'}}
if stage == 'flow' and case in ('omitted', 'resume-blocked'):
    value['artifacts'] = {}
elif stage == 'flow' and case == 'null-response':
    value['artifacts']['response'] = None
elif stage == 'flow' and case != 'missing':
    flow_map = {'schema_version':1, 'kind':'training-flow-map', 'map':'train.py:1 loss -> backward',
                'baseline_sha256':task['baseline']['raw_sha256'],
                'source_sha256':task['source']['source_sha256']}
    if case in ('baseline', 'source'):
        flow_map[case+'_sha256'] = 'f' * 64
    if case == 'oversize':
        flow_map['map'] = 'x' * 510000
    if case == 'oversize-prompt':
        flow_map['map'] = 'x' * int(prompt_only_map_bytes)
    if case == 'lone-surrogate':
        flow_map['map'] = chr(0xd800)
    if case == 'success':
        flow_map['map'] = 'train.py:1 损失 → 梯度 🧪'
    value['artifacts']['response'] = json.dumps(flow_map)
elif stage == 'design':
    Path(started).touch()
    deadline = time.monotonic() + 6
    while not Path(resume).exists() and time.monotonic() < deadline:
        time.sleep(.02)
    if not Path(resume).exists():
        raise SystemExit(9)
elif stage == 'measurement':
    value['decision'] = 'request-changes'
elif case == 'oversize-measurement' and stage in ('profile', 'kernel'):
    value['artifacts']['response'] = stage[0] * 255000
elif case.startswith('backend-oversize-measurement') and stage in ('profile', 'kernel'):
    value['artifacts']['response'] = stage[0] * 100000
if proto == 'agy':
    cid = 'conv-' + stage
    print(json.dumps({'event': 'init', 'conversation_id': cid, 'init': {'cwd': target}}))
    for idx, kind in enumerate(('user_input', 'agent_response', 'finish')):
        print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': cid, 'step_index': idx, 'step_type': kind, 'state': 'DONE'}}))
    print(json.dumps({'event': 'result', 'result': {'conversation_id': cid, 'status': 'SUCCESS', 'response': json.dumps(value), 'num_turns': 2, 'structured_output': value}}))
else:
    Path(target).write_text(json.dumps(value))
''', encoding='utf-8')
    original_codex_command = agent_backends.CodexBackend.command
    original_agy_command = agent_backends.AntigravityBackend.command

    def codex_command(adapter, request):
        argv, prompt = original_codex_command(adapter, request)
        assert argv[argv.index('--sandbox') + 1] == 'read-only'
        stage = {'kernel-tuner': 'kernel'}.get(request.role)
        if stage is None:
            stage = 'flow' if 'Map the exact supplied training source before' in prompt else 'profile'
        return [sys.executable, str(backend), 'codex', argv[argv.index('--output-last-message') + 1],
                str(log), stage, case, str(started), str(resume_design), str(prompt_only_map_bytes)], prompt

    def agy_command(adapter, request):
        argv, stdin_text = original_agy_command(adapter, request)
        assert '--sandbox' in argv and '--disable-slash-commands' in argv
        assert '--model=gemini-4-neon-xhigh' in argv
        assert argv[argv.index('--effort') + 1] == 'xhigh'
        stage = {'experiment-planner': 'design', 'reviewer': 'measurement'}[request.role]
        return [sys.executable, str(backend), 'agy', str(request.cwd.resolve()),
                str(log), stage, case, str(started), str(resume_design), str(prompt_only_map_bytes)], stdin_text

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', codex_command)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)
    monkeypatch.setattr(agent_backends.AntigravityBackend, 'command', agy_command)
    monkeypatch.setattr(agent_backends.AntigravityBackend, 'check_invocation', lambda self: None)
    if sys.platform != 'linux':
        monkeypatch.setattr(agent_backends.AntigravityBackend, '_install_text_only_hook', staticmethod(lambda request: None))
    direct = not case.startswith('resume')
    reasons = {**dict.fromkeys(('missing', 'omitted', 'null-response', 'resume-blocked'), 'missing-flow-map'),
               'baseline': 'baseline-mismatch', 'source': 'source-mismatch',
               **dict.fromkeys(('lone-surrogate', 'identity-newline', 'source-newline'), 'invalid-flow-map'),
               **dict.fromkeys(('oversize', 'oversize-prompt'), 'oversize-flow-map')}
    reason = reasons.get(case)
    profile_result = case in ('missing-profile-result', 'mismatched-profile-result', 'resume-profile-result',
                              'stop-profile-result')
    stopped = tmp_path / 'stop-after-original-profile-block'
    if case == 'backend-oversize-measurement-stop':
        preflight = agent_runs.preflight_graph_leaf

        def stop_at_backend_admission(leaf, *args, **kwargs):
            if leaf['path'] == 'root/measurement/review' and (kwargs.get('prompt_bytes') or 0) > 190_000:
                stopped.touch()
            return preflight(leaf, *args, **kwargs)

        monkeypatch.setattr(agent_runs, 'preflight_graph_leaf', stop_at_backend_admission)
    agent_task = graphs._GraphRun.agent_task
    record_block = graphs._GraphRun.record_flow_map_block
    blocked_while_design_running = []

    def task_after_original_design_starts(run, node, opened):
        if node['path'] == 'root/analysis/profile' and reason and not started.exists():
            import time

            until = time.monotonic() + 6
            while not started.exists() and time.monotonic() < until:
                time.sleep(.01)
            assert started.exists(), 'Independent design subprocess must have started before its sibling is blocked'
        return agent_task(run, node, opened)

    def unblock_independent_design(run, path, error, *, original=None):
        record_block(run, path, error, original=original)
        blocked_while_design_running.append(any(not future.done() and ticket.path == 'root/analysis/design'
                                                for future, ticket in run.frame.active.items()))
        resume_design.touch()

    if reason:
        monkeypatch.setattr(graphs._GraphRun, 'agent_task', task_after_original_design_starts)
        monkeypatch.setattr(graphs._GraphRun, 'record_flow_map_block', unblock_independent_design)
    elif not profile_result:
        resume_design.touch()

    unusable = 'root/analysis/profile' if profile_result else (
        'root/kernel/assess' if case == 'mismatched-kernel-result' else None)
    retained_artifacts = []
    overlapping_design = []
    if unusable:
        import time

        run_input = agent_runs.run_input

        def make_original_result_unavailable(state, project, source, *args, **kwargs):
            job = run_input(state, project, source, *args, **kwargs)
            request = json.loads((source / 'request.json').read_bytes())
            if request['instance'] == unusable:
                deadline = time.monotonic() + 6
                while not started.exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                assert started.exists()
                assert job['status'] == 'succeeded'
                artifact = Path(job['result'])
                retained = artifact.with_suffix('.retained')
                retained_artifacts.append((artifact, retained))
                if case != 'mismatched-profile-result' and profile_result:
                    artifact.rename(retained)
                else:
                    original_bytes = artifact.read_bytes()
                    retained.write_bytes(original_bytes)
                    original = json.loads(original_bytes)
                    original['artifacts']['response'] = 'Changed, schema-valid predecessor evidence'
                    artifact.write_text(json.dumps(original), encoding='utf-8')
            return job

        monkeypatch.setattr(agent_runs, 'run_input', make_original_result_unavailable)

    if profile_result:
        block_profile_result = graphs._GraphRun.block_profile_result

        def release_design_after_original_result_block(run, node, attempt, observed, **options):
            blocked = block_profile_result(run, node, attempt, observed, **options)
            if blocked and not resume_design.exists():
                overlapping_design.append(any(not future.done() and ticket.path == 'root/analysis/design'
                                              for future, ticket in run.frame.active.items()))
                if case == 'stop-profile-result':
                    stopped.touch()
                else:
                    resume_design.touch()
            return blocked

        monkeypatch.setattr(graphs._GraphRun, 'block_profile_result', release_design_after_original_result_block)

    if case in ('resume-success', 'resume-kernel', 'resume-kernel-late-missing-profile'):
        from ergora.graph.kernel import RoundFrame

        structural = RoundFrame.open_structure
        interrupted_at = 'root/analysis' if case == 'resume-success' else 'root/measurement'

        def stop_before_consumer(frame, node):
            if node['path'] == interrupted_at:
                raise RuntimeError('Controlled coordinator loss before opening a consumer')
            return structural(frame, node)

        with monkeypatch.context() as fault:
            fault.setattr(RoundFrame, 'open_structure', stop_before_consumer)
            with pytest.raises(RuntimeError, match='coordinator loss'):
                graphs.run_graph(state, 'demo', manifest, frozen['digest'], {'task':task}, destination,
                                 500000, graph_timeout, recoverable=True)
        if case == 'resume-kernel-late-missing-profile':
            initial_receipt = (destination / 'run.json').read_bytes()
            original = json.loads(initial_receipt)
            kernel = next(row for row in original['leaves'] if row['instance'] == 'root/kernel/assess')
            assert kernel['status'] == 'succeeded'
            profile = next(row for row in original['leaves'] if row['instance'] == 'root/analysis/profile')
            result = state.root / 'runs' / profile['run_id'] / 'result.json'
            hidden = result.with_suffix('.temporarily-hidden')
            paths_before = {path.name for path in destination.iterdir()}
            calls_before = log.read_bytes()
            result.rename(hidden)
            try:
                with pytest.raises(ValueError, match='requires matching original Agent input, prompt and result'):
                    graphs.resume_graph(state.root, 'demo', destination, frozen['digest'])
                assert {path.name for path in destination.iterdir()} == paths_before
                assert (destination / 'run.json').read_bytes() == initial_receipt
                assert log.read_bytes() == calls_before
            finally:
                hidden.rename(result)
    if case in ('resume-blocked', 'resume-profile-result'):
        save = graphs._GraphRun.save

        def stop_after_local_block(run):
            if not run.frame.active and (run.receipt.get('flow_map_blocks') or
                    any('profile_result_block' in row for row in run.receipt['leaves'])):
                save(run)
                raise RuntimeError('Controlled coordinator loss after the dependent block')
            save(run)

        with monkeypatch.context() as fault:
            fault.setattr(graphs._GraphRun, 'save', stop_after_local_block)
            with pytest.raises(RuntimeError, match='coordinator loss'):
                graphs.run_graph(state, 'demo', manifest, frozen['digest'], {'task':task}, destination,
                                 500000, graph_timeout, recoverable=True)
        if case == 'resume-profile-result':
            (artifact, retained), = retained_artifacts
            retained.rename(artifact)

    if direct:
        receipt = graphs.run_graph(state, 'demo', manifest, frozen['digest'], {'task':task}, destination,
                                   500000, graph_timeout, stop_requested=stopped.exists)
    else:
        original = json.loads((destination/'run.json').read_bytes())
        receipt = graphs.resume_graph(state.root, 'demo', destination, frozen['digest'])
        assert receipt['recovery_sha256'] == original['recovery_sha256']
        assert receipt['leaves'][:len(original['leaves'])] == original['leaves']

    observed = graphs.inspect_graph(state,'demo',destination,frozen['digest'])
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [row['task'] for row in calls if row['stage'] == 'design'] == [task]
    assert sum(row['stage']=='flow' for row in calls)==1
    leaves = {row['instance']:row for row in receipt['leaves']}
    original_flow = {name: leaves['root/flow/map'][name]
                     for name in ('instance','run_id','input_digest','result_sha256')}
    assert leaves['root/analysis/design']['status'] == ('cancelled' if case == 'stop-profile-result' else 'succeeded')
    protocol = state.root/'runs'/(original_flow['run_id']+'.protocol')
    native_schema = json.loads((protocol/'schema.json').read_bytes())
    artifact_schema = native_schema['properties']['artifacts']
    assert artifact_schema['required'] == ['response']
    assert artifact_schema['properties']['response']['type'] == ['string', 'null']
    if unusable:
        assert receipt['status'] == ('cancelled' if case == 'stop-profile-result' else 'failed')
        assert 'outputs' not in receipt
        if case != 'stop-profile-result':
            assert f'Workflow leaf {unusable} cannot supply its original result' in receipt['error']
        assert leaves[unusable]['status'] == 'succeeded'
        forbidden = {'root/measurement/review'}
        if profile_result:
            forbidden.add('root/kernel/assess')
            assert overlapping_design == [True]
            state_expected = 'mismatch' if case == 'mismatched-profile-result' else 'missing'
            block = leaves[unusable]['profile_result_block']
            assert block['state'] == state_expected and block['result_sha256'] == leaves[unusable]['result_sha256']
            attempt = next(row for row in observed['agent_attempts'] if row['instance'] == unusable)
            assert attempt['profile_result_block']['evidence_state'] == 'corroborated'
            if case == 'resume-profile-result':
                assert attempt['original_run']['result']['state'] == 'available'
                assert attempt['profile_result_block']['original_witness'] == {'state': 'corroborated'}
                assert sum(row['stage'] == 'profile' for row in calls) == 1
            else:
                assert attempt['original_run']['result']['state'] == state_expected
        assert forbidden.isdisjoint(leaves)
        assert len(list(destination.glob('input-*'))) == len(leaves)
    elif case in ('oversize-measurement', 'backend-oversize-measurement', 'backend-oversize-measurement-stop'):
        expected = 'cancelled' if case == 'backend-oversize-measurement-stop' else 'failed'
        assert receipt['status'] == expected and 'outputs' not in receipt
        if case == 'oversize-measurement':
            assert receipt['error'] == 'Complete workflow data exceeds 500000 bytes'
        elif case == 'backend-oversize-measurement-stop':
            assert receipt['error'] == 'Workflow interrupted'
        else:
            assert 'Antigravity text-only compiled prompt' in receipt['error']
            assert '190,000-byte limit' in receipt['error']
        assert set(leaves) == {'root/flow/map', 'root/analysis/design', 'root/analysis/profile', 'root/kernel/assess'}
        assert all(leaf['status'] == 'succeeded' for leaf in leaves.values())
        assert len(list(destination.glob('input-*'))) == len(leaves)
    elif reason is None:
        assert receipt['status']=='succeeded'
        assert receipt['render_policy'] == workflows.RENDER_POLICY_V3
        _assert_graph_port_bundle(destination / 'input-1', task, scoped=True)
        _assert_profile_consumed_map(calls, task, case, original_flow)

        def original_reply(path):
            leaf = leaves[path]
            result = agent_runs.inspect_run(state, 'demo', leaf['run_id'])['result']
            assert result['sha256'] == leaf['result_sha256']
            return result['document']

        flow = {'root/flow/map': {'result': original_reply('root/flow/map')}}
        analysis = {path: {'result': original_reply(path)}
                    for path in ('root/analysis/design', 'root/analysis/profile')}
        kernel = {'root/kernel/assess': {'result': original_reply('root/kernel/assess')}}
        measurement = original_reply('root/measurement/review')
        assert [row['task'] for row in calls if row['stage'] == 'kernel'] == [{'task': task, 'analysis': analysis}]
        assert [row['task'] for row in calls if row['stage'] == 'measurement'] == [
            {'task': task, 'flow': flow, 'analysis': analysis, 'kernel': kernel}]
        assert observed['graph_receipt']['recorded_output_ports'] == ['result']
        assert receipt['outputs'] == {'result': {
            'root/flow': {'result': flow}, 'root/analysis': {'result': analysis},
            'root/kernel': {'result': kernel}, 'root/measurement': {'result': measurement}}}
    else:
        assert receipt['status']=='failed' and 'outputs' not in receipt
        assert receipt['error']=='Required training FlowMap evidence blocked a dependent Agent'
        assert blocked_while_design_running[0]
        assert list(leaves)==['root/flow/map','root/analysis/design']
        expected = {'instance':'root/analysis/profile','reason':reason,'producer':original_flow}
        assert receipt['flow_map_blocks']==[expected]
        assert observed['flow_map_blocks']==[{**expected, 'reason_state':'corroborated'}]
        if case in ('lone-surrogate', 'identity-newline', 'source-newline'):
            raw = (state.root/'runs'/original_flow['run_id']/'result.json').read_bytes()
            assert hashlib.sha256(raw).hexdigest() == original_flow['result_sha256']
            original_map = json.loads(json.loads(raw)['artifacts']['response'])
            assert original_map['map'] == (chr(0xd800) if case == 'lone-surrogate' else 'train.py:1 loss -> backward')
            assert original_map['baseline_sha256'] == task['baseline']['raw_sha256']
            assert original_map['source_sha256'] == task['source']['source_sha256']
        if case == 'oversize-prompt':
            flow = agent_runs.inspect_run(state, 'demo', original_flow['run_id'])['result']['document']
            combined = {'task':task, 'flow_map':json.loads(flow['artifacts']['response']),
                        'flow_map_producer':original_flow}
            data = json.dumps(combined, ensure_ascii=False, separators=(',', ':')).encode()
            assert len(data) < 500000 < len(data) + prompt_bytes

    if case == 'missing':
        path = destination/'run.json'
        raw = path.read_bytes()
        changed = json.loads(raw)
        changed['flow_map_blocks'][0]['reason'] = 'source-mismatch'
        try:
            path.write_text(json.dumps(changed))
            with pytest.raises(ValueError, match='original producer evidence'):
                graphs.inspect_graph(state, 'demo', destination, frozen['digest'])
        finally:
            path.write_bytes(raw)
        artifact = state.root/'runs'/original_flow['run_id']/'result.json'
        hidden = artifact.with_suffix('.hidden')
        artifact.rename(hidden)
        try:
            limited = graphs.inspect_graph(state, 'demo', destination, frozen['digest'])
            assert isinstance(expected, dict)
            assert limited['flow_map_blocks']==[{**expected, 'reason_state':'receipt-reported'}]
        finally:
            hidden.rename(artifact)

    if case in ('omitted', 'null-response'):
        producer = agent_runs.inspect_run(state, 'demo', original_flow['run_id'])
        actual_artifacts = {} if case == 'omitted' else {'response': None}
        assert producer['result']['document']['artifacts'] == actual_artifacts
        # The separately selected FlowMap root keeps its ordinary Agent result schema.
        independent = workflows.install_preset(state, 'training-flow-map')['root']
        separate = tmp_path/'standalone-map-manifest'
        pinned = workflows.prepare_manifest(state.root, independent['id'], independent['version'], grant, separate)
        failed = graphs.run_graph(state, 'demo', separate, pinned['digest'], {'task':task},
                                  tmp_path/'standalone-map-graph', 500000, 45)
        assert failed['status']=='failed'
        assert [row['status'] for row in failed['leaves']] == ['failed']
        assert 'flow_map_blocks' not in failed
        separate_run, = failed['leaves']
        separate_protocol = state.root/'runs'/(separate_run['run_id']+'.protocol')
        separate_schema = json.loads((separate_protocol/'schema.json').read_bytes())
        assert separate_schema['properties']['artifacts']['required'] == ['response']
        assert separate_schema['properties']['artifacts']['properties']['response']['type'] == 'string'


def _assert_profile_consumed_map(calls, task, case, original_flow):
    profile, = [row['task'] for row in calls if row['stage']=='profile']
    expected_map = 'train.py:1 损失 → 梯度 🧪' if case == 'success' else 'train.py:1 loss -> backward'
    assert profile['task']==task and profile['flow_map']['map']==expected_map
    assert profile['flow_map_producer']==original_flow


def test_freeze_rejects_unknown_required_flow_map_port(prepared, tmp_path):
    from copy import deepcopy

    state, _, _ = prepared()
    _, original = _flow_map_proposal(state, tmp_path)
    draft = deepcopy(original['definition'])
    draft['version'] = '1.0.1'
    next(node for node in draft['nodes'] if node['id'] == 'profile')['required_flow_map'] = 'misspelled'
    with pytest.raises(ValueError, match='Unknown required FlowMap input port'):
        workflows.revise(state, draft['id'], original['definition']['version'], original['digest'], draft,
                         publish=True)


@pytest.mark.parametrize("fail_review", [False, True])
def test_round_routes_share_nested_order_capacity_and_original_tool_evidence(base, monkeypatch, fail_review):
    import time
    from collections import Counter
    from threading import Barrier, Lock

    from fixtures.workflow_support import imported, leaf

    from ergora.agents import graphs, job_tool, replay
    from ergora.autopilot import engine
    from ergora.graph import kernel
    from ergora.improvement.rsi_policy import ObserverBudget
    from ergora.storage.assets import canonical_sha256

    state, reviewer, directory = base
    repo = directory / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    projects.create(state, "demo", repo)
    siblings = ["root/pair/" + name for name in ("left", "right", "third")]
    pair = workflow_definition("paired-review", [leaf(path.split("/")[-1], reviewer) for path in siblings] + [
        {"id": "join", "join": "all", "depends_on": ["left", "right", "third"]}])
    pair["limits"]["concurrency"] = 2
    fixture_tool = {"id": "measure", "operation": "tool", "capability": "job.local", "depends_on": ["pair"],
                    "inputs": {"request": {"input": "request"}}}
    root = workflow_definition("nested-measurement", [child("pair", ref(imported(base, pair), "workflow")), fixture_tool,
        {**leaf("review", reviewer), "depends_on": ["pair", "measure"], "inputs": {"task": {"node": "pair", "output": "result"}}},
        {**leaf("finish", reviewer), "depends_on": ["review"]}])
    root["permissions"]["shell"] = True
    root["inputs"].append("request")
    root["outputs"]["original"] = {"input": "task"}
    imported(base, root)
    grant = {"schema_version": 1, "permissions": root["permissions"], "limits": root["limits"]}
    manifest = directory / "manifest"
    frozen = workflows.prepare_manifest(state.root, root["id"], root["version"], grant, manifest)
    inputs = {"task": "Check measurements", "request": {"command": [sys.executable, "-c", "print(42)"], "timeout_seconds": 30}}
    result = {"summary": "Checked", "decision": "approve", "artifacts": {"response": "Verified"}}
    paths = [*siblings, "root/measure", "root/review", "root/finish"]
    traces, peak = {}, {}
    route = "standalone"
    lock = Lock()
    rendezvous = Barrier(2, timeout=10)
    active = Counter()
    interpret = kernel.run_round

    def trace(plan, frame, *, dispatch, **hooks):
        def execute(ticket, stopped):
            path = ticket.path
            with lock:
                traces.setdefault(route, []).append(("start", path))
                if path in siblings:
                    active[route] += 1
                    peak[route] = max(peak.get(route, 0), active[route])
            try:
                if path in siblings[:2]:
                    rendezvous.wait()
                return dispatch(ticket, stopped)
            finally:
                with lock:
                    traces[route].append(("finish", path))
                    if path in siblings:
                        active[route] -= 1
        return interpret(plan, frame, dispatch=execute, **hooks)

    monkeypatch.setattr(kernel, "run_round", trace)

    def native(binding, role, prompt, cwd, output, *args, **kwargs):
        request = json.loads((output.with_suffix(".input") / "request.json").read_bytes())
        assert kwargs["mode"] == "text-only"
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        output.mkdir()
        if fail_review and request["instance"] == "root/review":
            return {"returncode": 1, "status": "failed"}
        raw = canonical_json_bytes(result)
        (output / "result.json").write_bytes(raw)
        return {"returncode": 0, "status": "succeeded", "result_sha256": hashlib.sha256(raw).hexdigest()}

    monkeypatch.setattr(agents, "invoke", native)
    monkeypatch.setattr(agent_backends.CodexBackend, "check_invocation", lambda self: None)
    standalone = graphs.run_graph(state, "demo", manifest, frozen["digest"], inputs, directory / "graph", 65536, 60,
                                  allowed_tools=["job.local"])
    route = "autopilot"
    autopilot = engine.start_run(state, raw_config={"project": "demo", "goal": inputs["task"], "workflow": root["id"],
        "inputs": {"extra": inputs}, "budget": {"max_concurrency": 4, "wall_seconds": 60, "max_rounds": 1},
        "auto_accept": True, "routing": {"backend": "codex", "review_backend": "codex"}},
        options=engine.StartOptions(allowed_tools=("job.local",)))
    assert standalone["status"] == ("failed" if fail_review else "succeeded"), standalone.get("error")
    assert autopilot["status"] == ("failed" if fail_review else "completed"), autopilot.get("stop_reason")

    native_tool, = standalone["tool_runs"]
    original_id = native_tool["operation_id"]
    ap_id = autopilot["node_states"]["root/measure"]["last_run_id"]
    assert ap_id and ap_id != original_id
    tool_root = state.root / "graph-jobs"
    assert {path.name for path in tool_root.iterdir()} == {ap_id, original_id}
    output = json.loads((tool_root / original_id / "output.json").read_bytes())
    assert native_tool.get("result_sha256") == canonical_sha256(output), (native_tool, standalone.get("error"))
    fixture = {"result": output, "request_sha256": canonical_sha256(inputs["request"]), "attempt": original_id}
    limits = {"max_prompt_bytes": 65536, "max_concurrency": 4, "tool_results": {"root/measure": fixture},
              "max_leaf_tokens": 32, "model_revision": "frozen-model"}
    route = "replay"
    monkeypatch.setattr(job_tool, "_runner", lambda *_: pytest.fail("Replay dispatched a Job"))

    def send(request):
        if request["instance"] == "root/review":
            assert output["handle"]["uid"] in request["prompt"]
        model_result = {} if fail_review and request["instance"] == "root/review" else result
        return {"response": model_result, "model_revision": request["model_revision"], "tokens": 3}

    budget = ObserverBudget(time.monotonic() + 60, 256)
    checked = workflows.inspect_manifest(manifest, material=True)
    if fail_review:
        with pytest.raises(ValueError):
            replay.run_case(checked, {"ports": inputs}, directory / "replay", budget, limits, send=send)
    else:
        replayed = replay.run_case(checked, {"ports": inputs}, directory / "replay", budget, limits, send=send)
        assert replayed["outputs"] == standalone["outputs"] == {"result": result, "original": inputs["task"]}
        assert replayed["tools"]["root/measure"]["attempt"] == original_id
        final_id = autopilot["node_states"]["root/finish"]["last_run_id"]
        assert agent_runs.inspect_run(state, "demo", final_id)["result"]["document"] == replayed["outputs"]["result"]
        for attempt in standalone["leaves"]:
            if attempt["instance"] in siblings:
                observed = agent_runs.inspect_run(state, "demo", attempt["run_id"])
                assert replayed["leaves"][attempt["instance"]]["prompt_sha256"] == observed["input"]["request"]["prompt_sha256"]
    assert budget.tokens == 256 - 3 * (4 if fail_review else 5)
    assert {path.name for path in tool_root.iterdir()} == {ap_id, original_id}
    assert peak == dict.fromkeys(("standalone", "autopilot", "replay"), 2)
    for events in traces.values():
        assert Counter(path for event, path in events if event == "start") == Counter(paths[:-1] if fail_review else paths)
        assert max(events.index(("finish", path)) for path in siblings) < events.index(("start", "root/measure"))
        assert events.index(("finish", "root/measure")) < events.index(("start", "root/review"))
        if not fail_review:
            assert events.index(("finish", "root/review")) < events.index(("start", "root/finish"))
