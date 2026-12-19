"""Independent leaf calls bind complete input and explicit native tool restrictions."""

import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from fixtures.presets_support import _selected_engineering_review, install_fixed_check_reviewer
from fixtures.review_support import make_restricted_composition_prepared
from fixtures.workflow_support import child, ref, sha, write_bundle
from fixtures.workflow_support import definition as workflow_definition

import ergora.agents.attempts.invocation as agents
import ergora.agents.backend_adapters.registry as agent_backends
import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.runs as agent_runs
import ergora.configuration.bindings as bindings
import ergora.configuration.projects as projects
import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflows
import ergora.evidence.agent_sources as agent_sources
from ergora._paths import IMPORT_ROOT
from ergora.agents import run_inspection
from ergora.agents.attempts import run_admission
from ergora.agents.workflows import graph_execution, graph_recovery, graph_routes, graphs
from ergora.definitions.graph_contracts import RouteBlocked
from ergora.interfaces.cli import main
from ergora.runtime.process import process_identity, process_tree, processes, subreaper
from ergora.storage.assets import canonical_json_bytes
from ergora.storage.state import State

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.mark.skipif(not hasattr(os, 'O_DIRECTORY'), reason='Durable graph recovery syncs POSIX directories')
def test_recoverable_graph_save_retries_the_run_directory_sync_once(tmp_path, monkeypatch):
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
    graph_execution._GraphRun.save(cast(graph_execution._GraphRun, owner))
    assert json.loads((directory / 'run.json').read_bytes()) == receipt
    first, second = attempts
    assert first == second


@pytest.mark.parametrize("preset,instance,effort", [
    ("evidence-report", "root/author", "low"),
    ("training-optimization-loop", "root/review", "high"),
    ("engineering-review", "root/architecture", "medium"),
    ("engineering-review", "root/correctness", "medium"),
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
    assert run_inspection.runs(state, "demo") == []


@pytest.fixture
def prepared(tmp_path):
    return make_restricted_composition_prepared(tmp_path)


@pytest.mark.parametrize("effort,cap,expected_idle", [("high", None, 1200), ("persistent", 3600, 3600)])
def test_standalone_wall_and_default_inactivity_survive_monotonic_rounding(prepared, monkeypatch, effort, cap, expected_idle):
    state, _, source = prepared(binding={"tool": "codex", "model": "gpt-6.3-astra", "reasoning_effort": effort})
    started = math.nextafter(3996.0, -math.inf)
    assert math.ceil((started + 3600) - started) == 3601
    ticks = [started]
    monkeypatch.setattr(agent_runs, "time", SimpleNamespace(monotonic=lambda: ticks[0], time=lambda: ticks[0]))
    windows = []

    def invoke(binding, role, prompt, cwd, output, timeout, schema, **options):
        windows.append((timeout, options["deadline"], options["inactivity_timeout"]))
        clock = options["leaf_clock"]
        assert clock.effective_leaf_seconds == pytest.approx(timeout)
        assert datetime.fromisoformat(clock.deadline_utc).timestamp() == pytest.approx(options["deadline"])
        ticks[0] = options["deadline"]
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(agents, "invoke", invoke)
    run = agent_runs.run_input(state, "demo", source, mode="text-only", max_timeout_seconds=cap)
    assert run["status"] == "timed_out"
    assert run["max_timeout_seconds"] == (cap or 86_400) and run["inactivity_timeout"] == expected_idle
    assert run["wall_grant_sha256"] and run["native_input_sha256"]
    (timeout, deadline, idle), = windows
    assert deadline == run["deadline_monotonic"] == started + (cap or 86_400)
    assert timeout == deadline - started and idle == expected_idle


@pytest.mark.parametrize('case', ['success', 'failed-first', 'result-budget', 'lost-outcome'])
def test_standalone_graph_executes_nested_ports_and_keeps_original_attempts(prepared, tmp_path, monkeypatch, capsys, case):
    from ergora.agents.workflows import graph_bindings, graph_inputs

    fail_first = case == 'failed-first'
    original_result = {'summary': 'Review', 'artifacts': {'response': 'Verified output'}, 'decision': 'approve'}
    if case == 'result-budget':
        single_result_bytes = len(json.dumps(original_result, sort_keys=True).encode('utf-8'))
        monkeypatch.setattr(graph_inputs, 'RESULT_LIMIT', single_result_bytes + single_result_bytes//2)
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

        bind = graph_bindings.bind_round_options
        selections = []

        def observe_binding(composition, inputs, options, **context):
            selections.append((options.route, options.manifest_digest, context["native"][1]["revision"]))
            return bind(composition, inputs, options, **context)

        with monkeypatch.context() as patch:
            patch.setattr(workflows, 'compile_input', observe_compilation)
            patch.setattr(graph_bindings, 'bind_round_options', observe_binding)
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
        assert not destination.exists() and run_inspection.runs(state, 'demo') == []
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
    argv = ['--home', str(state.root), 'workflow', 'plumbing', 'run', 'demo', str(manifest),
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
        observed = run_inspection.inspect_run(state, 'demo', leaf['run_id'])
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

result, witnesses, database = map(Path, sys.argv[1:4])
stop_pid = int(sys.argv[4])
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
    os.kill(stop_pid, signal.SIGTERM)
if task in ('stop', 'timeout'):
    time.sleep(30)
result.write_text(json.dumps({'summary': task, 'artifacts': {'response': 'reviewed'},
                             'decision': 'approve'}), encoding='utf-8')
''', encoding='utf-8')
    original = agent_backends.CodexBackend.command

    def command(backend, request):
        argv, prompt = original(backend, request)
        result = argv[argv.index('--output-last-message') + 1]
        return [
            sys.executable, str(source), result, str(witnesses), str(state.root / 'ergora.sqlite3'), str(os.getpid()),
        ], prompt

    monkeypatch.setattr(agent_backends.CodexBackend, 'command', command)
    monkeypatch.setattr(agent_backends.CodexBackend, 'check_invocation', lambda self: None)
    if case in ('missing-proc', 'unreadable-proc'):
        def fail_sample(_pid):
            error = FileNotFoundError if case == 'missing-proc' else PermissionError
            raise error('Controlled procfs read failure')
        monkeypatch.setattr(process_identity, 'observe_process', fail_sample)
        real_spawn = subreaper.spawn_linux_subreaper_process

        def spawn_with_local_start(*args, **kwargs):
            proc, cw, cr, outcome, payload_pid, payload_stamp, payload_start = real_spawn(*args, **kwargs)
            if outcome == 'ok' and payload_pid is not None:
                payload_start = process_identity._observe_direct_child_start(payload_pid)
                payload_stamp = payload_start.get('process')
            return proc, cw, cr, outcome, payload_pid, payload_stamp, payload_start

        monkeypatch.setattr(subreaper, 'spawn_linux_subreaper_process', spawn_with_local_start)

    cli = ['--home', str(state.root)]

    def run(task):
        directory = tmp_path / task
        inputs.write_text(json.dumps({'task': task}), encoding='utf-8')
        assert main([*cli, 'workflow', 'plumbing', 'run', 'demo', str(manifest), '--manifest-digest', frozen['digest'],
                     '--inputs', str(inputs), '--directory', str(directory), '--max-prompt-bytes', '30000',
                     '--timeout', '5' if task == 'timeout' else '20']) == (1 if task in ('timeout', 'stop') else 0)
        receipt = json.loads(capsys.readouterr().out)
        leaf, = receipt['leaves']
        return directory, receipt, leaf

    directory, receipt, leaf = run(case)
    run_id = leaf['run_id']
    other = run('different-input')[2] if case == 'success' else None
    original_records = {item['id']: item for item in run_inspection.runs(state, 'demo')}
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
        current = process_identity.identity(process['pid'])
    except (OSError, ValueError):
        pass
    else:
        assert current != process

    def forbidden(*args, **kwargs):
        pytest.fail('Historical inspection must never dispatch or sample a live PID')

    monkeypatch.setattr(processes, 'run', forbidden)
    monkeypatch.setattr(process_identity, 'identity', forbidden)
    monkeypatch.setattr(process_identity, 'observe_process', forbidden)

    def read_run():
        assert main([*cli, 'workflow', 'plumbing', 'graph', 'leaf', 'demo', run_id]) == 0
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
    assert main([*cli, 'workflow', 'plumbing', 'graph', 'inspect', 'demo', str(directory), '--manifest-digest', frozen['digest']]) == 0
    graph = json.loads(capsys.readouterr().out)
    assert graph['agent_attempts'][0]['original_run']['process_start'] == start
    assert graph['process_start'] == graph['stop_and_cleanup'] == 'unknown'
    assert read_run() == observed and (directory / 'run.json').read_bytes() == receipt_bytes
    assert {item['id']: item for item in run_inspection.runs(state, 'demo')} == original_records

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
    from ergora.agents.workflows.graphs import run_graph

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
    from ergora.agents.workflows.graph_execution import _GraphRun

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
        observed = run_inspection.inspect_run(state, 'demo', attempt['run_id'])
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
    selected = workflows.install_preset(state, 'engineering-review')['root']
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

path, directory, fault, mode, proto, req_json = sys.argv[1:7]
result, directory = Path(path), Path(directory)
request = json.loads(Path(req_json).read_bytes())
instance = request['instance']
witnesses = directory.with_name('witnesses')
name = instance.replace('/', '-')
raw_in = sys.stdin.read()
text_in = json.loads(raw_in)['message']['content'] if proto == 'agy' else raw_in
task = json.JSONDecoder().raw_decode(text_in.split('Workflow task port (JSON value):\n')[-1])[0]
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

def emit(payload):
    if proto == 'agy':
        cid = 'conv-' + name
        print(json.dumps({'event': 'init', 'conversation_id': cid, 'init': {'cwd': path}}))
        for idx, kind in enumerate(('user_input', 'agent_response', 'finish')):
            print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': cid, 'step_index': idx, 'step_type': kind, 'state': 'DONE'}}))
        print(json.dumps({'event': 'result', 'result': {'conversation_id': cid, 'status': 'SUCCESS', 'response': json.dumps(payload), 'num_turns': 1, 'structured_output': payload}}))
    else:
        result.write_text(json.dumps(payload), encoding='utf-8')

if instance == 'root/dependency' and fault == 'exit':
    if mode == 'parallel':
        wait_for(lambda: (witnesses / 'root-structure.started').exists())
    raise SystemExit(7)
if instance == 'root/dependency' and fault == 'malformed':
    emit({})
    raise SystemExit(0)
if instance == 'root/structure' and mode == 'parallel':
    wait_for(lambda: (witnesses / 'dependency-failure-saved').exists())
if instance == 'root/structure' and mode == 'stop':
    wait_for(lambda: False)

document = {'summary': instance, 'artifacts': {'response': 'Original ' + instance}}
if instance in ('root/dependency', 'root/structure'):
    document['decision'] = 'approve'
emit(document)
''', encoding='utf-8')
    coordinator = tmp_path / 'coordinator.py'
    coordinator.write_text(r'''from pathlib import Path
import signal
import sys

from ergora.agents.backend_adapters import registry as backends
from ergora.agents.workflows import graph_execution, graph_inputs, graph_routes
from ergora.interfaces.cli import main

provider, path, fault, mode, cut = sys.argv[1:6]
directory = Path(path)
original_command = backends.CodexBackend.command
original_agy_command = backends.AntigravityBackend.command
def command(backend, request):
    argv, prompt = original_command(backend, request)
    assert argv[argv.index('--sandbox') + 1] == 'read-only'
    result = argv[argv.index('--output-last-message') + 1]
    req_json = str(Path(result).parent.with_suffix('.input') / 'request.json')
    return [sys.executable, provider, result, path, fault, mode, 'codex', req_json], prompt
def agy_command(backend, request):
    argv, prompt = original_agy_command(backend, request)
    assert '--sandbox' in argv and '--disable-slash-commands' in argv
    req_json = str(request.protocol.with_suffix('.input') / 'request.json')
    return [sys.executable, provider, str(request.cwd.resolve()), path, fault, mode, 'agy', req_json], prompt
backends.CodexBackend.command = command
backends.CodexBackend.check_invocation = lambda self: None
backends.AntigravityBackend.command = agy_command
backends.AntigravityBackend.check_invocation = lambda self: None
if sys.platform != 'linux':
    backends.AntigravityBackend._install_text_only_hook = staticmethod(lambda request: None)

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

original_settle, original_save = graph_execution._GraphRun.settle_node, graph_execution._GraphRun.save
if cut == 'before':
    graph_execution._GraphRun.settle_node = before_observation
elif cut == 'after' or mode == 'parallel':
    graph_execution._GraphRun.save = after_observation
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
        start = ['workflow', 'plumbing', 'run', 'demo', str(manifest), *selector,
                 '--inputs', str(inputs), '--max-prompt-bytes', '200000', '--timeout', '45']
        if recoverable:
            start.append('--recoverable')
        common = ['demo', str(directory), *selector]
        def command(cut, args, run_directory=directory):
            return [sys.executable, str(coordinator), str(provider), str(run_directory), fault, mode, cut,
                    '--home', str(state.root), *args]
        def launch(cut='none', *, run_directory=directory):
            return command(cut, [*start, '--directory', str(run_directory)], run_directory)
        return launch, command('none', ['workflow', 'plumbing', 'graph', 'recover', *common]), command('none', ['workflow', 'plumbing', 'graph', 'inspect', *common])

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
    original = run_inspection.inspect_run(state, 'demo', dependency['run_id'])
    assert original['run']['returncode'] == (7 if fault == 'exit' else 0)

    if policy == 'default' or fault == 'malformed':
        assert 'original_failure' not in dependency
        assert 'root/structure' not in attempts
        assert not (witnesses / 'root-structure.started').exists()
        assert 'outputs' not in receipt
        return
    structure = run_inspection.inspect_run(state, 'demo', attempts['root/structure']['run_id'])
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
    reviewed_runs = {item['id']: item for item in run_inspection.runs(state, 'demo')}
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
    assert {item['id']: item for item in run_inspection.runs(state, 'demo')} == reviewed_runs
    assert len(list(witnesses.glob('*.started'))) == 5


def wait_for_graph_witness(path, coordinator, timeout=15):
    cutoff = time.monotonic() + timeout
    while not path.exists() and coordinator.poll() is None and time.monotonic() < cutoff:
        time.sleep(.01)
    if not path.exists() or coordinator.poll() is not None:
        if coordinator.poll() is None:
            coordinator.kill()
        pytest.fail(f'Coordinator missed its interruption point: {coordinator.communicate(timeout=5)!r}')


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
    assert run_inspection.inspect_run(state, 'demo', structure['run_id'])['run']['status'] == 'cancelled'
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
    original = run_inspection.inspect_run(state, 'demo', dependency['run_id'])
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
    assert run_inspection.inspect_run(state, 'demo', dependency['run_id']) == original
    assert len(list(witnesses.glob('*.started'))) == 5


@pytest.mark.parametrize('condition,terminal,error', [
    ('failure', 'failed', 'Workflow leaf root/nested/a reported failed'),
    ('stop', 'cancelled', 'Workflow interrupted'),
    ('budget', 'failed', 'Workflow has no remaining result bytes'),
])
def test_standalone_graph_rechecks_admission_after_saving_an_attempt(
        parallel_graph, tmp_path, monkeypatch, condition, terminal, error):
    from ergora.agents.workflows import graph_inputs

    if condition == 'budget':
        task = {'name': 'a', 'wait_for': 'release-a'}
        result = {'summary': 'a', 'decision': 'approve', 'artifacts': {'response': json.dumps(task)}}
        monkeypatch.setattr(graph_inputs, 'RESULT_LIMIT', len(json.dumps(result).encode('utf-8')))
    previous_status = {'failure': 'failed', 'stop': 'cancelled', 'budget': 'succeeded'}[condition]
    witnesses = tmp_path/'witnesses'
    original_save = graph_execution._GraphRun.save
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

    monkeypatch.setattr(graph_execution._GraphRun, 'save', save)
    receipt, witnesses, state = parallel_graph(2, 2, 2, 'reservation-' + condition)
    assert receipt['status'] == terminal and receipt['error'] == error
    first, skipped = receipt['leaves']
    reservation, = reservations
    assert reservation['status'] == 'attempted'
    assert skipped == {**reservation, 'status': 'not_dispatched'}
    assert first['status'] == previous_status
    assert {job['id'] for job in run_inspection.runs(state, 'demo')} == {first['run_id']}
    assert not (witnesses/'b.started').exists()


def test_standalone_graph_charges_parallel_results_to_one_budget(parallel_graph, monkeypatch):
    from ergora.agents.workflows import graph_inputs

    monkeypatch.setattr(graph_inputs, 'RESULT_LIMIT', 180)
    receipt, witnesses, state = parallel_graph(2, 2, 2, 'over-budget')
    assert receipt['status'] == 'failed' and 'remaining' in receipt['error']
    assert 'outputs' not in receipt
    assert {path.name for path in witnesses.iterdir()} == {'a.started', 'a.finished', 'b.started', 'b.finished'}
    assert [leaf['instance'] for leaf in receipt['leaves']] == ['root/nested/a', 'root/nested/b']
    original_sizes = []
    for attempt in receipt['leaves']:
        original = run_inspection.inspect_run(state, 'demo', attempt['run_id'])['result']
        assert original['sha256'] == attempt['result_sha256']
        original_sizes.append(original['bytes'])
    assert max(original_sizes) <= 180 < sum(original_sizes)


def _assert_graph_port_bundle(directory, task):
    prepared = workflows.inspect_input(directory, material=True)
    request = prepared['request']
    raw = json.dumps(task, ensure_ascii=False, separators=(',', ':')).encode()
    assert (directory / 'task.txt').read_bytes() == raw
    assert request['task_sha256'] == hashlib.sha256(raw).hexdigest()
    assert request['leaf_scope_note'] is True
    leaf = next(node for node in prepared['composition']['instances'] if node['path'] == request['instance'])
    note = workflows.LEAF_SCOPE_NOTE
    prompt = (directory / 'prompt.txt').read_bytes()
    label = (note + 'Workflow task port (JSON value):\n').encode()
    assert request['shared_task_bytes'] == len(raw)
    assert label + raw in prompt
    for resource in leaf['resources']:
        assert resource['text'].encode() in prompt


requires_graph_recovery = pytest.mark.skipif(sys.platform != 'linux', reason='Recoverable standalone graphs require Linux/WSL2')


def _manifest(state, definition, path):
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    return workflows.prepare_manifest(state.root, definition['id'], definition['version'], grant, path)


@contextmanager
def _altered(path, data):
    original = path.read_bytes()
    try:
        if data is None:
            path.unlink()
        else:
            path.write_bytes(data)
        yield
    finally:
        path.write_bytes(original)


@contextmanager
def _hidden(path, suffix='.retained'):
    retained = path.with_suffix(suffix)
    path.rename(retained)
    try:
        yield
    finally:
        retained.rename(path)


def _wait_for_expiry(deadline_ns):
    time.sleep(max(0, deadline_ns / 1_000_000_000 - time.monotonic()) + .05)


class _GraphCLI:
    def __init__(self, state, tmp_path, draft, task, timeout):
        self.state, self.task, self.timeout = state, task, timeout
        self.directory, self.manifest = tmp_path / 'graph', tmp_path / 'manifest'
        self.digest = _manifest(state, draft, self.manifest)['digest']
        self.log, inputs = tmp_path / 'calls.jsonl', tmp_path / 'inputs.json'
        inputs.write_text(json.dumps({'task': task}), encoding='utf-8')
        self.receipt, self.recovery = self.directory / 'run.json', self.directory / 'recovery.json'
        self.second = self.directory / 'input-2'
        selector = ['--manifest-digest', self.digest]
        self.launch = ['workflow', 'plumbing', 'run', 'demo', str(self.manifest), *selector, '--inputs', str(inputs),
                       '--directory', str(self.directory), '--max-prompt-bytes', '50000', '--timeout', str(timeout)]
        common = ['demo', str(self.directory), *selector]
        self.inspect = ['workflow', 'plumbing', 'graph', 'inspect', *common]
        self.resume = ['workflow', 'plumbing', 'graph', 'recover', *common]

    def calls(self):
        return [json.loads(line) for line in self.log.read_text(encoding='utf-8').splitlines()]

    def runs(self):
        return run_inspection.runs(self.state, 'demo')

    def snapshot(self):
        self.progress, self.budget = self.receipt.read_bytes(), self.recovery.read_bytes()

    def unchanged(self, *, count=1, progress=None):
        assert self.receipt.read_bytes() == (self.progress if progress is None else progress)
        assert self.recovery.read_bytes() == self.budget and not self.second.exists()
        assert len(self.runs()) == count
        if count:
            assert len(self.calls()) == count
        else:
            assert not self.log.exists()


# The CLI and Agent subprocesses are real. Only the launching coordinator has interruption hooks.
_COORDINATOR = r'''
import json
import os
from pathlib import Path
import signal
import sys

from ergora.agents.backend_adapters import registry as backends
from ergora.agents.workflows import graph_execution, graph_inputs, graph_routes
from ergora.interfaces.cli import main
from ergora.runtime import budget_clock
from ergora.runtime.process import process_identity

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
if case == 'result-budget':
    graph_inputs.RESULT_LIMIT = 1200
if clock_jump == 'jump':
    current_clock = budget_clock._clock
    def discontinuity():
        boot, ticks = current_clock()
        return boot, ticks + 120_000_000_000
    budget_clock._clock = discontinuity

def hold(phase):
    ready = gate.with_suffix('.pending')
    witness = {'phase': phase, 'owner': process_identity.identity(os.getpid())}
    ready.write_text(json.dumps(witness), encoding='utf-8')
    ready.replace(gate)
    signal.pause()
    raise AssertionError('Fixture should terminate its original coordinator')

if checkpoint == 'successor':
    dispatch = graph_execution._GraphRun.reserve_leaf
    def before_successor(self, node, task):
        if node['path'] == 'root/second':
            assert self.receipt['leaves'][0]['status'] == 'succeeded'
            hold('successor')
        return dispatch(self, node, task)
    graph_execution._GraphRun.reserve_leaf = before_successor
elif checkpoint == 'reserved':
    save = graph_execution._GraphRun.save
    def retain_prior_progress(self):
        if self.receipt['leaves']:
            previous = (self.directory / 'run.json').read_bytes()
            gate.with_name('stale-run.json').write_bytes(previous)
        return save(self)
    graph_execution._GraphRun.save = retain_prior_progress
    admit = graph_execution._GraphRun.check_leaf_admission
    def before_submit(self):
        settled = admit(self)
        if self.receipt['leaves'] and self.receipt['leaves'][0]['status'] == 'attempted':
            hold('reserved')
        return settled
    graph_execution._GraphRun.check_leaf_admission = before_submit
elif checkpoint == 'lost':
    settle = graph_execution._GraphRun.settle_node
    def before_receipt(self, ticket, outcome):
        if outcome.result()['status'] == 'succeeded':
            hold('lost')
        return settle(self, ticket, outcome)
    graph_execution._GraphRun.settle_node = before_receipt
elif checkpoint in ('before-choice', 'after-choice'):
    choose = graph_routes.choose_agent
    def around_choice(self, node, source):
        assert self.receipt['leaves'][0]['status'] == 'succeeded'
        if checkpoint == 'before-choice':
            hold(checkpoint)
        result = choose(self, node, source)
        hold(checkpoint)
        return result
    graph_routes.choose_agent = around_choice

raise SystemExit(main(sys.argv[6:]))
'''


class _InterruptedGraph(_GraphCLI):
    def command(self, arguments, *, hook='none', clock='actual', home=None):
        return [sys.executable, '-P', '-c', _COORDINATOR, self.case, hook, clock, str(self.gate), str(self.log),
                '--home', str(self.state.root if home is None else home), *arguments]

    def invoke(self, arguments, *, code=0, **options):
        result = subprocess.run(self.command(arguments, **options), env=self.env, capture_output=True, text=True, timeout=15)
        assert result.returncode == code, (result.stdout, result.stderr)
        return result

    def refuse(self, diagnostic, **options):
        result = self.invoke(self.resume, code=2, **options)
        assert diagnostic in result.stderr, result.stderr

    def interrupt(self, case, checkpoint, choice):
        import signal

        self.case, self.gate = case, self.directory.with_name('interrupted')
        self.env = dict(os.environ, PYTHONPATH=str(IMPORT_ROOT), PYTHONDONTWRITEBYTECODE='1')
        command = self.command([*self.launch, '--recoverable'], hook=checkpoint)
        original = subprocess.Popen(command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            wait_for_graph_witness(self.gate, original, timeout=12)
            witness = json.loads(self.gate.read_bytes())
            assert witness == {'phase': checkpoint, 'owner': process_identity.identity(original.pid)}
            self.snapshot()
            self.saved = json.loads(self.progress)
            self.first, = self.saved['leaves']
            assert self.saved['status'] == 'incomplete'
            assert self.first['instance'] == ('root/analyze' if choice is not None else 'root/first')
            assert self.first['status'] == ('attempted' if checkpoint in ('reserved', 'lost') else 'succeeded')
            assert len(self.saved.get('route_decisions', [])) == (1 if checkpoint == 'after-choice' else 0)
            self.unchanged(count=0 if case == 'unknown' else 1)
            if case != 'unknown':
                self.original = run_inspection.inspect_run(self.state, 'demo', self.first['run_id'])
                assert self.original['run']['status'] == 'succeeded'
                assert self.original['input']['digest'] == self.first['input_digest']
            if case == 'resume':
                self.refuse('original graph coordinator is still active')
                assert original.poll() is None
                self.unchanged()
        finally:
            if original.poll() is None:
                original.kill()
            original.communicate(timeout=5)
        assert original.returncode == -signal.SIGKILL

    def settle(self, code=0):
        settled = json.loads(self.invoke(self.resume, code=code).stdout)
        assert settled == json.loads(self.receipt.read_bytes()) and self.recovery.read_bytes() == self.budget
        recovered, *new_leaves = settled['leaves']
        for key in ('instance', 'run_id', 'input_digest'):
            assert recovered[key] == self.first[key]
        assert recovered['result_sha256'] == self.original['result']['sha256']
        repeated = run_inspection.inspect_run(self.state, 'demo', self.first['run_id'])
        assert repeated['input'] == self.original['input'] and repeated['result'] == self.original['result']
        return settled, new_leaves, repeated


@pytest.fixture
def interrupt_graph(prepared, tmp_path):
    state, _, _ = prepared()
    base = workflows.get(state, 'structure-review', '1.0.0')
    definition = base['definition']

    def interrupt(case, checkpoint='successor', choice=None):
        if choice is not None:
            draft, task = _conditional_draft(definition), {'choice': choice}
        else:
            leaf = {**definition['nodes'][0], 'review_requirement': 'required'}
            draft = {**definition, 'schema_version': 1, 'id': 'resume-review', 'inputs': ['task'],
                     'nodes': [{**leaf, 'id': 'first', 'inputs': {'task': {'input': 'task'}}},
                               {**leaf, 'id': 'second', 'depends_on': ['first'],
                                'inputs': {'task': {'node': 'first', 'output': 'result'}}}],
                     'outputs': {'result': {'node': 'second', 'output': 'result'}}}
            task = {'request': 'Review the exact source and carry the original result to the next review.'}
        workflows.revise(state, definition['id'], definition['version'], base['digest'], draft, publish=True)
        graph = _InterruptedGraph(state, tmp_path, draft, task, 7 if case == 'expired' else 45)
        graph.interrupt(case, checkpoint, choice)
        return graph

    return interrupt


@requires_graph_recovery
@pytest.mark.parametrize('case,diagnostic', [
    ('clock', 'clock discontinuity'), ('project', 'Project revision differs'), ('expired', 'original workflow deadline expired'),
])
def test_interrupted_graph_requires_original_authorization(interrupt_graph, case, diagnostic):
    graph = interrupt_graph(case)
    if case == 'project':
        projects.set_correction_suggestions(graph.state, 'demo', False, graph.state.project('demo')['revision'])
    if case == 'expired':
        deadline = json.loads(graph.budget)['deadline_monotonic_ns']
        _wait_for_expiry(deadline)
        inspected = graph.invoke(graph.inspect)
        graph.directory.with_name('expired-inspection.json').write_text(inspected.stdout, encoding='utf-8')
        observed = json.loads(inspected.stdout)
        assert observed['graph_receipt']['status'] == 'incomplete'
        assert observed['graph_receipt']['sha256'] == hashlib.sha256(graph.progress).hexdigest()
        recovery = observed['recovery']
        assert recovery['authorization']['state'] == 'corroborated' and recovery['fixed_check']['state'] == 'not_applicable'
        assert recovery['clock']['state'] == 'expired' and recovery['clock']['deadline_monotonic_ns'] == deadline
        attempt, = observed['agent_attempts']
        assert attempt['run_id'] == graph.first['run_id']
        assert attempt['original_run']['result']['sha256'] == graph.first['result_sha256']
        graph.unchanged()
    graph.refuse(diagnostic, clock='jump' if case == 'clock' else 'actual')
    graph.unchanged()


@requires_graph_recovery
def test_unknown_reservation_rejects_stale_progress(interrupt_graph):
    graph = interrupt_graph('unknown', 'reserved')
    graph.refuse('Unknown agent run')
    graph.unchanged(count=0)
    witness, slot = graph.directory / 'reservation-1.json', graph.directory / 'input-1'
    witnessed = witness.read_bytes()
    assert json.loads(witnessed) == {
        'schema_version': 1, 'sequence': 1, 'recovery_sha256': graph.saved['recovery_sha256'],
        **{key: graph.first[key] for key in ('instance', 'run_id', 'input_digest')}}
    assert workflows.inspect_input(slot)['digest'] == graph.first['input_digest']
    stale = graph.gate.with_name('stale-run.json').read_bytes()
    assert json.loads(stale) == {**graph.saved, 'leaves': []}
    with _altered(graph.receipt, stale):
        graph.refuse('reservation witnesses differ from graph progress')
        graph.unchanged(count=0, progress=stale)
        assert witness.read_bytes() == witnessed and workflows.inspect_input(slot)['digest'] == graph.first['input_digest']
    graph.unchanged(count=0)


def _reject_displaced_graph(graph, tmp_path):
    missing, existing = tmp_path / 'missing-home', tmp_path / 'other-home'
    existing.mkdir()
    marker = existing / 'original-marker'
    marker.write_bytes(b'Other State home fixture')
    for home in (missing, existing):
        graph.refuse('State home', home=home)
        graph.unchanged()
    assert not missing.exists()
    assert list(existing.iterdir()) == [marker] and marker.read_bytes() == b'Other State home fixture'
    omitted = json.dumps({**graph.saved, 'leaves': []}).encode()
    with _altered(graph.receipt, omitted):
        graph.refuse('reservation witnesses differ from graph progress')
        graph.unchanged(progress=omitted)
    graph.unchanged()
    result = graph.state.root / 'runs' / graph.first['run_id'] / 'result.json'
    with _altered(result, result.read_bytes() + b' '):
        graph.refuse('matching original Agent input, prompt and result evidence')
        graph.unchanged()


@requires_graph_recovery
@pytest.mark.parametrize('case,checkpoint,code', [
    ('resume', 'successor', 0), ('lost-outcome', 'lost', 0), ('result-budget', 'successor', 1),
])
def test_resumed_successor_consumes_original_result_once(interrupt_graph, tmp_path, case, checkpoint, code):
    graph = interrupt_graph(case, checkpoint)
    if case == 'resume':
        _reject_displaced_graph(graph, tmp_path)
    settled, (successor,), _ = graph.settle(code)
    result = graph.original['result']
    assert graph.saved['render_policy'] == workflows.RENDER_POLICY
    _assert_graph_port_bundle(graph.directory / 'input-1', graph.task)
    _assert_graph_port_bundle(graph.second, result['document'])
    assert successor['instance'] == 'root/second' and successor['run_id'] != graph.first['run_id']
    calls = graph.calls()
    assert [row['task'] for row in calls] == [graph.task, result['document']]
    if case == 'result-budget':
        assert settled['status'] == 'failed' and 'remaining' in settled['error'] and 'outputs' not in settled
        next_result = run_inspection.inspect_run(graph.state, 'demo', successor['run_id'])['result']
        sizes = result['bytes'], next_result['bytes']
        assert max(sizes) <= 1200 < sum(sizes)
    else:
        assert settled['status'] == 'succeeded' and settled['outputs']['result'] == calls[1]['result']
        assert len(graph.runs()) == 2
        if case == 'resume':
            finished = graph.receipt.read_bytes()
            graph.refuse('terminal or explicitly stopped graph')
            assert graph.receipt.read_bytes() == finished and graph.recovery.read_bytes() == graph.budget
            assert len(graph.calls()) == 2


@requires_graph_recovery
@pytest.mark.parametrize('case,checkpoint,choice', [
    ('route-before', 'before-choice', 'dependency'), ('route-after', 'after-choice', 'structure'),
    ('route-none', 'after-choice', 'none'),
])
def test_resumed_route_preserves_analyzer_choice(interrupt_graph, case, checkpoint, choice):
    graph = interrupt_graph(case, checkpoint, choice)
    if case == 'route-after':
        recorded, = graph.saved['route_decisions']
        different = {**recorded, 'choice': 'dependency', 'selected': 'root/dependency', 'skipped': ['root/structure']}
        altered = json.dumps({**graph.saved, 'route_decisions': [different]}).encode()
        with _altered(graph.receipt, altered):
            graph.refuse('route decision differs from its original analyzer result')
            graph.unchanged(progress=altered)
        graph.unchanged()
    settled, new_leaves, repeated = graph.settle()
    calls, first = graph.calls(), graph.first
    selected = None if choice == 'none' else 'root/' + choice
    eligible = ['root/structure', 'root/dependency']
    assert settled['status'] == 'succeeded' and settled['leaves'][0] == first
    assert repeated['run'] == graph.original['run'] and calls[0]['task'] == graph.task
    record, = settled['route_decisions']
    assert record == {'instance': 'root/choose', 'choice': choice, 'eligible': eligible, 'selected': selected,
                      'skipped': [path for path in eligible if path != selected],
                      'source': {key: first[key] for key in ('instance', 'run_id', 'input_digest', 'result_sha256')}}
    if graph.saved.get('route_decisions'):
        assert settled['route_decisions'] == graph.saved['route_decisions']
    followups = {path: {'status': 'skipped'} for path in eligible}
    if selected is None:
        assert len(calls) == 1 and not new_leaves
    else:
        successor, = new_leaves
        assert successor['instance'] == selected and successor['run_id'] != first['run_id']
        assert len(calls) == 2 and calls[1]['task'] == graph.original['result']['document']
        followups[selected] = {'result': calls[1]['result']}
    assert settled['outputs'] == {'selection': {'choice': choice}, 'followups': followups}
    assert {row['id'] for row in graph.runs()} == {leaf['run_id'] for leaf in settled['leaves']}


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
    argv = ['--home', str(state.root), 'workflow', 'plumbing', 'graph', 'inspect', 'demo', str(directory),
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
    receipt_path.write_text(json.dumps({**before_publication, "render_policy": 1}), encoding="utf-8")
    assert main(argv) == 2
    assert "Unsupported leaf render policy" in capsys.readouterr().err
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
    ('text-only', ('shell', True), 'requires a read-only leaf'),
])
def test_standalone_graph_rejects_disallowed_leaf_before_reserving_any_effect(prepared, tmp_path, mode, permission, reason):
    from ergora.agents.workflows.graphs import run_graph
    from ergora.definitions.graph_contracts import RouteBlocked
    from ergora.interfaces.presentation import composition_preview

    state, _, _ = prepared(permission=permission)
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
    assert not destination.exists() and run_inspection.runs(state, 'demo') == []


def test_leaf_route_preview_binds_the_same_prepared_input_and_policy(prepared):
    from ergora.interfaces.presentation import composition_preview

    state, _, bundle = prepared()
    original = workflows.inspect_input(bundle, material=True)
    request = original['request']
    details = {'route': 'single-leaf', 'project': 'demo', 'directory': str(bundle), 'input_digest': original['digest']}
    root = request['root']
    report = composition_preview.preview(state.root, root['id'], root['version'], request['grant'], details)
    admission = run_admission.check_input(state, 'demo', bundle, input_digest=original['digest'])
    assert report['composition'] == original['composition']
    assert report['route_admission']['input_digest'] == admission['input_digest']
    assert report['route_admission']['policy'] == admission['policy']
    assert report['route_admission']['runtime_status'] == 'not_queried'
    different = composition_preview.preview(state.root, root['id'], root['version'], request['grant'],
                                            {**details, 'input_digest': '0' * 64})
    assert different['route_admission']['capability']['status'] == 'blocked'
    assert different['route_admission']['capability']['instance'] == request['instance']
    assert run_inspection.runs(state, 'demo') == []


@pytest.mark.parametrize('failure', ['leaf-prompt-capacity', 'codex-config', 'codex-provider-table'])
def test_graph_preview_and_dispatch_share_known_leaf_blockers(prepared, tmp_path, failure):
    from ergora.agents.workflows import graphs
    from ergora.definitions.graph_contracts import RouteBlocked
    from ergora.interfaces.presentation import composition_preview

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
    assert not destination.exists() and run_inspection.runs(state, 'demo') == []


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
    assert main([*cli, 'workflow', 'plumbing', 'run', 'demo', str(manifest), '--manifest-digest', frozen['digest'],
                 '--inputs', str(inputs_path), '--directory', str(destination), '--max-prompt-bytes', '50000']) == 2
    assert reason in capsys.readouterr().err
    assert not destination.exists() and run_inspection.runs(state, 'demo') == []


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


class _CoordinatorLost(BaseException):
    pass


def _install_graph_model(monkeypatch, model, arguments, *, protocols=('codex', 'agy')):
    """Run the native command's prompt and output protocol against a local provider."""
    def install(backend, protocol):
        command = backend.command

        def controlled(adapter, request):
            argv, prompt = command(adapter, request)
            target = argv[argv.index('--output-last-message') + 1] if protocol == 'codex' else str(request.cwd.resolve())
            args = arguments(protocol, argv, request, prompt)
            return [sys.executable, *model, protocol, target, *args], prompt

        monkeypatch.setattr(backend, 'command', controlled)
        monkeypatch.setattr(backend, 'check_invocation', lambda self: None)

    if 'codex' in protocols:
        install(agent_backends.CodexBackend, 'codex')
    if 'agy' in protocols:
        install(agent_backends.AntigravityBackend, 'agy')
        if sys.platform != 'linux':
            monkeypatch.setattr(agent_backends.AntigravityBackend, '_install_text_only_hook', staticmethod(lambda request: None))


_MODEL_INPUT = r'''
import json, sys, time
from pathlib import Path
proto, target, log, case, *args = sys.argv[1:]
raw = sys.stdin.read()
prompt = json.loads(raw)['message']['content'] if proto == 'agy' else raw
task = json.JSONDecoder().raw_decode(prompt.rsplit('Workflow task port (JSON value):\n', 1)[1])[0]
'''
_MODEL_OUTPUT = r'''
if proto == 'agy':
    cid = 'conv-' + stage
    print(json.dumps({'event': 'init', 'conversation_id': cid, 'init': {'cwd': target}}))
    for idx, kind in enumerate(('user_input', 'agent_response', 'finish')):
        print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': cid, 'step_index': idx, 'step_type': kind, 'state': 'DONE'}}))
    print(json.dumps({'event': 'result', 'result': {'conversation_id': cid, 'status': 'SUCCESS', 'response': json.dumps(value), 'num_turns': turns, 'structured_output': value}}))
else:
    Path(target).write_text(json.dumps(value), encoding='utf-8')
'''


def _review_model(monkeypatch, log, case, key='route'):
    model = _MODEL_INPUT + r'''
key, = args
stage, turns = ('route' if key in task else 'child'), 1
artifacts = {'response': 'Original packaging evidence' if key == 'recommendation' else 'Original review'}
if key in task:
    artifacts['route'] = task[key]
with Path(log).open('a', encoding='utf-8') as stream:
    stream.write(json.dumps(task) + '\n')
if stage == 'child' and case == 'failed':
    sys.exit(7)
if stage == 'child' and case == 'agent-expiry':
    time.sleep(30)
value = {'summary': 'Review', 'decision': 'approve', 'artifacts': artifacts}
''' + _MODEL_OUTPUT
    protocols = ('codex',) if key == 'recommendation' else ('codex', 'agy')
    _install_graph_model(monkeypatch, ['-c', model], lambda *_: [str(log), case, key], protocols=protocols)


class _SupervisedRoute(_GraphCLI):
    capsys: pytest.CaptureFixture
    decision: Path

    def invoke(self, arguments, code=0, diagnostic=None):
        assert main(['--home', str(self.state.root), *arguments]) == code
        captured = self.capsys.readouterr()
        if diagnostic:
            assert diagnostic in captured.err
        return json.loads(captured.out) if captured.out else {}

    def checkpoint(self):
        return self.invoke(self.inspect)['recovery']['route_checkpoint']

    def decide(self, action='follow-up', *, digest=None, branch=None):
        args = [*self.resume, '--route-checkpoint', digest or self.checkpoint_sha, '--route-action', action]
        return [*args, '--route-branch', branch] if branch else args

    def pause(self, case):
        if case == 'follow-up':
            self.invoke(self.launch, 2, 'requires an original recoverable graph')
            assert not self.directory.exists() and not self.log.exists()
        paused = self.invoke([*self.launch, '--recoverable'])
        self.analyzer, = paused['leaves']
        assert self.analyzer['instance'] == 'root/analyze' and self.analyzer['status'] == 'succeeded'
        assert not self.second.exists() and len(self.calls()) == 1
        observed = self.invoke(self.inspect)
        checkpoint = observed['recovery']['route_checkpoint']
        if case == 'none':
            assert paused['status'] == 'succeeded' and paused['outputs']['selection'] == {'choice': 'none'}
            assert checkpoint['state'] == 'not_recorded' and observed['route_decisions'][0]['state'] == 'corroborated'
            return
        assert paused['status'] == 'awaiting_route_decision'
        assert observed['route_decisions'] == [] and checkpoint['state'] == 'awaiting'
        assert checkpoint['recommendation']['selected'] == 'root/dependency'
        assert checkpoint['recommendation']['source']['result_sha256'] == self.analyzer['result_sha256']
        self.checkpoint_sha = checkpoint['sha256']
        self.snapshot()
        assert self.invoke(self.resume) == paused and self.receipt.read_bytes() == self.progress
        self.invoke(self.decide(digest='a' * 64), 2, 'Select the exact original route checkpoint')
        assert not self.decision.exists()

    def reject_invalid_selections(self, branch):
        for action, target, diagnostic in (
            ('select', None, 'requires an exact route branch'),
            ('finish', branch, 'Only the select action accepts a route branch'),
            ('select', 'root/analyze', 'Select an exact eligible Agent branch'),
        ):
            self.invoke(self.decide(action, branch=target), 2, diagnostic)
        assert not self.decision.exists()
        self.unchanged()

    def complete(self, command, expected, *, replay=False):
        completed = self.invoke(self.resume if replay else command)
        assert completed['status'] == 'succeeded'
        assert completed['leaves'][0] == self.analyzer and self.recovery.read_bytes() == self.budget
        observed = self.invoke(self.inspect)
        route, = observed['route_decisions']
        checkpoint = observed['recovery']['route_checkpoint']
        assert route['state'] == 'corroborated' and route['operator_decision_sha256'] == checkpoint['decision_sha256']
        assert route['selected'] == expected and checkpoint['recommendation']['selected'] == 'root/dependency'
        assert [item['instance'] for item in completed['leaves']] == ['root/analyze', *([expected] if expected else [])]
        if expected == 'root/structure':
            assert completed['outputs']['followups']['root/dependency'] == {'status': 'skipped'}
        published = self.decision.read_bytes()
        self.invoke(command, 2, 'terminal or explicitly stopped graph cannot resume')
        assert self.decision.read_bytes() == published
        assert len(self.calls()) == len(self.runs()) == (2 if expected else 1)


@pytest.fixture
def supervised_route(conditional_definition, tmp_path, monkeypatch, capsys):
    state, _, draft, publish = conditional_definition

    def prepare(case):
        independent = case.startswith('independent')
        if independent:
            for name, predecessor in (('side-first', 'analyze'), ('side-second', 'side-first')):
                draft['nodes'].append({**draft['nodes'][0], 'id': name, 'depends_on': [predecessor],
                                       'inputs': {'task': {'node': predecessor, 'output': 'result'}}})
            draft['outputs']['independent'] = {'node': 'side-second', 'output': 'result'}
        publish(draft)
        task = {'recommendation': 'none' if case == 'none' else 'dependency'}
        route = _SupervisedRoute(state, tmp_path, draft, task, 7 if case == 'expired' else 45)
        _review_model(monkeypatch, route.log, case, 'recommendation')
        route.capsys, route.decision = capsys, route.directory / 'route-operator-decision.json'
        route.launch.extend(['--pause-before-route', 'root/choose'])
        if not independent:
            route.pause(case)
        return route

    return prepare


@requires_graph_recovery
@pytest.mark.parametrize('case', ['independent', 'independent-interrupted', 'independent-stopped'])
def test_supervised_route_drains_independent_branch_before_pause(supervised_route, monkeypatch, case):
    route = supervised_route(case)
    save, stopped = graph_execution._GraphRun.save, False

    def after_first(graph):
        nonlocal stopped
        save(graph)
        if any(row['instance'] == 'root/side-first' and row['status'] == 'succeeded' for row in graph.receipt['leaves']):
            if case == 'independent-interrupted':
                assert 'route_checkpoint' not in graph.receipt
                raise _CoordinatorLost
            stopped = True

    launch = [*route.launch, '--recoverable']
    with monkeypatch.context() as patch:
        if case != 'independent':
            patch.setattr(graph_execution._GraphRun, 'save', after_first)
        if case == 'independent-stopped':
            terminal = graphs.run_graph(route.state, 'demo', route.manifest, route.digest, {'task': route.task},
                route.directory, 50000, route.timeout, stop_requested=lambda: stopped, recoverable=True, pause_before_route='root/choose')
        elif case == 'independent-interrupted':
            with pytest.raises(_CoordinatorLost):
                route.invoke(launch)
            launch = route.resume
    if case == 'independent-stopped':
        assert terminal['status'] == 'cancelled' and (route.directory / 'stop.json').is_file()
        assert [row['instance'] for row in terminal['leaves']] == ['root/analyze', 'root/side-first']
        assert 'route_checkpoint' not in terminal and not route.decision.exists()
        route.invoke(route.resume, 2, 'terminal or explicitly stopped graph cannot resume')
        assert len(route.calls()) == 2
        return
    paused = route.invoke(launch)
    assert paused['status'] == 'awaiting_route_decision'
    assert [row['instance'] for row in paused['leaves']] == ['root/analyze', 'root/side-first', 'root/side-second']
    assert all(row['status'] == 'succeeded' for row in paused['leaves']) and len(route.calls()) == 3
    proof = route.checkpoint()
    assert proof['state'] == 'awaiting' and proof['recommendation']['selected'] == 'root/dependency'
    assert not route.decision.exists()
    clock = route.recovery.read_bytes()
    assert route.invoke(route.resume) == paused
    completed = route.invoke(route.decide(digest=proof['sha256']))
    assert completed['status'] == 'succeeded' and completed['leaves'][:-1] == paused['leaves']
    assert completed['leaves'][-1]['instance'] == 'root/dependency'
    independent = run_inspection.inspect_run(route.state, 'demo', paused['leaves'][-1]['run_id'])['result']
    assert independent['sha256'] == paused['leaves'][-1]['result_sha256']
    assert completed['outputs']['independent'] == independent['document']
    assert len(route.calls()) == 4 and route.recovery.read_bytes() == clock


@requires_graph_recovery
@pytest.mark.parametrize('case,diagnostic', [
    ('expired', 'original workflow deadline expired'), ('stopped', 'explicitly stopped graph cannot resume'),
])
def test_supervised_route_closes_without_decision(supervised_route, case, diagnostic):
    route = supervised_route(case)
    if case == 'expired':
        _wait_for_expiry(json.loads(route.budget)['deadline_monotonic_ns'])
    else:
        with pytest.raises(KeyboardInterrupt):
            graphs.resume_graph(route.state.root, 'demo', route.directory, route.digest, route_checkpoint=route.checkpoint_sha,
                                route_action='follow-up', stop_requested=lambda: True)
    route.invoke(route.decide(), 2, diagnostic)
    assert route.checkpoint()['state'] == 'closed' and not route.decision.exists()
    route.unchanged()


@requires_graph_recovery
@pytest.mark.parametrize('case,expected', [
    ('follow-up', 'root/dependency'), ('finish', None), ('select', 'root/structure'), ('none', None),
])
def test_supervised_route_records_only_eligible_choice(supervised_route, case, expected):
    route = supervised_route(case)
    if case == 'none':
        assert not route.decision.exists()
        return
    branch = expected if case == 'select' else None
    if branch:
        route.reject_invalid_selections(branch)
    route.complete(route.decide(case, branch=branch), expected)


@requires_graph_recovery
@pytest.mark.parametrize('case,diagnostic', [
    ('lost-before-publish', 'before publication'), ('conflicting-publication', 'File exists'),
])
def test_supervised_route_publishes_once_without_overwrite(supervised_route, monkeypatch, case, diagnostic):
    route = supervised_route(case)
    link = os.link

    def interrupt_publication(source, destination, **options):
        if destination == route.decision:
            assert not destination.exists()
            staged = json.loads(source.read_bytes())
            assert staged['checkpoint_sha256'] == route.checkpoint_sha and staged['action'] == 'follow-up'
            if case == 'lost-before-publish':
                raise OSError('Fixture interrupted the decision before publication')
            destination.write_bytes(b'Existing decision evidence')
        link(source, destination, **options)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'link', interrupt_publication)
        route.invoke(route.decide(), 2, diagnostic)
    route.unchanged()
    if case == 'conflicting-publication':
        assert route.decision.read_bytes() == b'Existing decision evidence'
    else:
        assert not route.decision.exists() and route.checkpoint()['state'] == 'awaiting'
        route.complete(route.decide(), 'root/dependency')


@requires_graph_recovery
@pytest.mark.parametrize('case,action,branch', [
    ('lost-decision', 'follow-up', None), ('select-lost-decision', 'select', 'root/structure'),
])
def test_supervised_route_recovers_published_decision_after_lost_reply(supervised_route, monkeypatch, case, action, branch):
    route = supervised_route(case)
    if branch:
        route.reject_invalid_selections(branch)
    command, publish = route.decide(action, branch=branch), graph_routes.publish_route_record

    def lose_ack(graph, name, record):
        publish(graph, name, record)
        raise OSError('Fixture lost the decision reply after publication')

    with monkeypatch.context() as patch:
        patch.setattr(graph_routes, 'publish_route_record', lose_ack)
        route.invoke(command, 2, 'lost the decision reply')
    assert route.receipt.read_bytes() == route.progress
    published, decided = route.decision.read_bytes(), route.checkpoint()
    assert decided['state'] == 'decided' and decided['decision']['action'] == action
    if branch:
        assert decided['decision']['branch'] == branch
        route.invoke(route.decide('select', branch='root/dependency'), 2, 'already has a different decision')
        invalid = {**decided['decision'], 'branch': 'root/analyze'}
        with _altered(route.decision, json.dumps(invalid).encode()):
            assert route.checkpoint()['state'] == 'invalid'
            route.invoke(route.resume, 2, 'Select an exact eligible Agent branch')
            route.unchanged()
    route.invoke(route.decide('finish'), 2, 'already has a different decision')
    assert route.decision.read_bytes() == published and not route.second.exists()
    route.complete(command, branch or 'root/dependency', replay=bool(branch))


@requires_graph_recovery
def test_supervised_route_requires_published_decision_after_progress(supervised_route, monkeypatch):
    route = supervised_route('lost-progress')
    save = graph_execution._GraphRun.save

    def lose_progress(graph):
        save(graph)
        if graph.receipt['status'] == 'incomplete' and 'route_checkpoint' in graph.receipt:
            raise OSError('Fixture lost the coordinator after saving resume progress')

    with monkeypatch.context() as patch:
        patch.setattr(graph_execution._GraphRun, 'save', lose_progress)
        route.invoke(route.decide(), 2, 'lost the coordinator')
    with _altered(route.decision, None):
        route.invoke(route.resume, 2, 'missing the original operator decision')
        assert route.checkpoint()['state'] == 'missing' and not route.second.exists()
    route.complete(route.decide(), 'root/dependency')


@requires_graph_recovery
@pytest.mark.parametrize('case', ['lost-reply', 'wrong-reply', 'wrong-evidence', 'other-structure', 'other-dependency',
                                  'wider-read', 'historical-ceiling', 'recipient-writes', 'sync-request', 'sync-reply'])
def test_supervised_packaging_consultation_requires_exact_original_reply(tmp_path, monkeypatch, case):
    from ergora.agents.workflows import graph_inputs, graph_inspection, packaging_consultation

    state = State(tmp_path / 'state')
    repo = tmp_path / 'repository'
    subprocess.run(['git', 'init', str(repo)], capture_output=True, check=True)
    projects.create(state, 'demo', repo)
    _, review = _selected_engineering_review(state)
    reviewers = {node['id']: node['ref'] for node in review['definition']['nodes'] if 'ref' in node}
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
    frozen = _manifest(state, workflow, manifest)
    model = _MODEL_INPUT + r'''
with Path(log).open('a', encoding='utf-8') as stream:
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
value = {'summary': 'Private marker in the original review', 'decision': 'request-changes', 'artifacts': artifacts}
stage, turns = ('dep' if 'request_id' in task else 'analyze'), 1
''' + _MODEL_OUTPUT
    _install_graph_model(monkeypatch, ['-c', model], lambda *_: [str(calls), case], protocols=('agy',))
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
        _manifest(state, workflow, other)
        with pytest.raises(ValueError, match='explicitly selected digest'):
            graphs.run_graph(state, 'demo', other, frozen['digest'], inputs, directory, 50_000, 45, **options)
        assert not directory.exists() and not calls.exists() and run_inspection.runs(state, 'demo') == []
        return
    if case in ('wider-read', 'recipient-writes'):
        reason = ('Permission exceeds ancestor/project' if case == 'wider-read'
                  else 'Standalone workflow requires a read-only leaf')
        with pytest.raises(ValueError, match=reason):
            graphs.run_graph(*args, **options)
        assert not directory.exists() and not calls.exists() and run_inspection.runs(state, 'demo') == []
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
                  else graph_inputs._recovery_run_id(paused, 'root/dependency'))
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
        publish = graph_routes.publish_route_record

        def lose_after_reply(run, name, record):
            publish(run, name, record)
            if name == packaging_consultation.REPLY:
                raise _CoordinatorLost

        with monkeypatch.context() as patch:
            patch.setattr(graph_routes, 'publish_route_record', lose_after_reply)
            with pytest.raises(_CoordinatorLost):
                graphs.resume_graph(*scope, **selector)
        original = marker.read_bytes()
        readback = graph_inspection.inspect_graph(state, 'demo', directory, frozen['digest'])
        assert readback['graph_receipt']['status'] == 'incomplete'
        assert readback['packaging_consultation']['reply']['status'] == 'accepted'
        recovered = graphs.resume_graph(*scope)
        assert recovered['status'] == 'succeeded' and marker.read_bytes() == original
        with _hidden(marker):
            missing = graph_inspection.inspect_graph(state, 'demo', directory, frozen['digest'])
            assert missing['graph_receipt']['status'] == 'succeeded'
            assert missing['packaging_consultation']['state'] == 'missing'
            assert missing['packaging_consultation']['proof'] == 'reply'
            assert missing['agent_attempts'][1]['original_run']['result']['state'] == 'available'
    else:
        recovered = graphs.resume_graph(*scope, **selector)
        assert recovered['status'] == 'failed' and 'outputs' not in recovered
    readback = graph_inspection.inspect_graph(state, 'demo', directory, frozen['digest'])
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
    from ergora.definitions.graph_contracts import candidate_check_reviewer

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


def _pinned_review_preview(state, tmp_path, reviewer, child_for, definition, parent, binding, launch):
    from ergora.interfaces.presentation import composition_preview

    _, engineering = _selected_engineering_review(state)
    architecture = next(node['ref'] for node in engineering['definition']['nodes'] if node['id'] == 'architecture')
    selected = reviewer['definition']
    alternative = {**selected, 'id': 'other-reviewer',
                   'nodes': [{**selected['nodes'][0], 'ref': architecture}, selected['nodes'][1]]}
    swapped = workflows.import_bundle(state, write_bundle(tmp_path / alternative['id'], alternative))
    other_child = child_for(swapped, 'other-child')
    invalid = {**alternative, 'id': 'wrong-review-output', 'outputs': {'result': {'node': 'review', 'output': 'result'}}}
    wrong = workflows.import_bundle(state, write_bundle(tmp_path / invalid['id'], invalid))
    with pytest.raises(ValueError, match='requires the all-join result of its one review leaf'):
        child_for(wrong, 'wrong-child')

    def preview(selection):
        grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
        admission = {'route': 'standalone-graph', 'project': 'demo', 'manifest': parent['path'],
                     'manifest_digest': parent['digest'], 'recoverable': True, 'pause_before_route': 'root/choose',
                     'inputs': {'task': {'route': 'dependency'}}, 'max_prompt_bytes': 50_000, 'fixed_follow_up': selection}
        return composition_preview.preview(state.root, definition['id'], definition['version'], grant, admission)['route_admission']

    inputs = binding['inputs']
    before = run_inspection.runs(state, 'demo')
    report = preview(binding)
    assert report['capability'] == {'route': 'standalone-graph', 'status': 'admitted'}
    assert report['runtime_status'] == 'not_queried' and not report['execution_started_by_operation']
    assert report['fixed_follow_up']['manifest_digest'] == binding['manifest_digest']
    assert report['fixed_follow_up']['inputs_sha256'] == sha(inputs) and 'inputs' not in report['fixed_follow_up']
    for changes, instance in (
            ({'manifest_digest': '0' * 64}, 'root/choose'),
            ({'manifest': other_child['path'], 'manifest_digest': other_child['digest']}, 'root/choose'),
            ({'inputs': {**inputs, 'check': {**inputs['check'], 'job_sha256': 'bad'}}}, 'root/proof')):
        invalid = {**binding, **changes}
        refused = preview(invalid)
        with pytest.raises(RouteBlocked) as failure:
            launch(invalid)
        assert failure.value.instance == instance
        assert refused['capability'] == {'route': 'standalone-graph', 'status': 'blocked',
                                         'instance': instance, 'reason': failure.value.reason}
    assert run_inspection.runs(state, 'demo') == before
    return report['fixed_follow_up']


@pytest.fixture
def pinned_review(prepared, tmp_path, monkeypatch, cut):
    from ergora.agents.checks import action_observations, check_operations
    from ergora.agents.workflows import graph_inputs, graph_inspection

    state, _, _ = prepared()
    reviewer = install_fixed_check_reviewer(state, tmp_path)
    selected = reviewer['definition']
    policy = {key: selected[key] for key in ('permissions', 'limits')}

    def freeze(definition):
        workflows.import_bundle(state, write_bundle(tmp_path / definition['id'], definition))
        return _manifest(state, definition, tmp_path / (definition['id'] + '-manifest'))

    def child_for(reviewer, name):
        document = workflow_definition(name, [
            {'id': 'proof', 'operation': 'verify-fixed-check', 'depends_on': [], 'inputs': {'source': {'input': 'check'}}},
            {**child('review', ref(reviewer, 'workflow')), 'depends_on': ['proof']}])
        return freeze({**document, **policy, 'description': 'Read one original fixed check before review.',
                       'inputs': ['task', 'check'], 'outputs': {**document['outputs'], 'proof': {'node': 'proof', 'output': 'result'}}})

    frozen = child_for(reviewer, 'pinned-child')
    review = {key: selected['nodes'][0][key] for key in ('ref', 'role', 'permissions', 'review_requirement')}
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
    _review_model(monkeypatch, calls, cut)
    monkeypatch.setattr(action_observations, 'observe', status)
    monkeypatch.setattr(check_operations, 'read_fixed_check_proof', proof)

    def launch(selection):
        bound = graph_inputs.PinnedFixedReview(**{**selection, 'manifest': Path(selection['manifest'])})
        return graphs.run_graph(state, 'demo', Path(parent['path']), parent['digest'], {'task': {'route': 'dependency'}},
            directory, 50000, 8 if cut.endswith('expiry') else 45, recoverable=True, pause_before_route='root/choose',
            fixed_follow_up=bound)

    binding = {'branch': 'root/dependency', 'manifest': frozen['path'], 'manifest_digest': frozen['digest'], 'inputs': inputs}
    if cut == 'completed':
        report = _pinned_review_preview(state, tmp_path, reviewer, child_for, definition, parent, binding, launch)
        assert not reads and not calls.exists() and not directory.exists()
    paused = launch(binding)
    marker = directory / 'follow-up-invocation.json'
    assert paused['status'] == 'awaiting_route_decision' and not reads and not marker.exists()
    scope = ('demo', directory, parent['digest'])
    checkpoint = sha(paused['route_checkpoint'])
    if cut == 'completed':
        original = dict(paused['fixed_follow_up'])
        original['inputs_sha256'] = sha(original.pop('inputs'))
        assert report == original
        with pytest.raises(ValueError, match='pinned fixed-review branch requires the original follow-up'):
            graphs.resume_graph(state.root, *scope, route_checkpoint=checkpoint, route_action='select', route_branch='root/dependency')
        assert not reads and not (directory / 'route-operator-decision.json').exists()

    def resume():
        return graphs.resume_graph(state.root, *scope, route_checkpoint=checkpoint, route_action='follow-up')

    def inspect():
        def forbidden(*args, **kwargs):
            pytest.fail('Original graph inspection cannot invoke an owner or preflight a backend')

        with monkeypatch.context() as patch:
            patch.setattr(action_observations, 'observe', forbidden)
            patch.setattr(check_operations, 'read_fixed_check_proof', forbidden)
            for backend in (agent_backends.CodexBackend, agent_backends.AntigravityBackend):
                patch.setattr(backend, 'check_invocation', forbidden)
            result = graph_inspection.inspect_graph(State(state.root, read_only=True), *scope)
        cli = subprocess.run([sys.executable, '-P', '-m', 'ergora', '--home', str(state.root), 'workflow', 'plumbing', 'graph',
                              'inspect', 'demo', str(directory), '--manifest-digest', parent['digest']],
                             env={**os.environ, 'PYTHONPATH': str(IMPORT_ROOT)}, capture_output=True, text=True, timeout=15)
        assert cli.returncode == 0, cli.stderr
        assert json.loads(cli.stdout) == result
        return result

    return SimpleNamespace(state=state, directory=directory, calls=calls, marker=marker, resume=resume, inspect=inspect,
                           reads=reads, child=lambda: directory / ('follow-up-' + sha(json.loads(marker.read_bytes()))))


@requires_graph_recovery
@pytest.mark.parametrize('cut,expected', [
    ('failed', 'failed'), ('agent-expiry', 'timed_out'), ('status-expiry', 'timed_out'),
    ('proof-expiry', 'timed_out'), ('child-stop', 'cancelled'),
])
def test_pinned_review_preserves_child_terminal_state(pinned_review, cut, expected):
    review = pinned_review
    assert review.resume()['status'] == expected
    stopped = cut == 'child-stop'
    assert (review.directory / 'stop.json').exists() == stopped
    observed, child_run = review.inspect()['follow_up'], review.child()
    if cut == 'status-expiry':
        assert observed['state'] == 'unknown' and not child_run.exists()
    else:
        assert observed['terminal_status'] == expected
        assert observed['stop']['state'] == ('recorded' if stopped else 'not_recorded')
        assert (child_run / 'stop.json').exists() == stopped
    starts = run_inspection.runs(review.state, 'demo')
    with pytest.raises((ValueError, TimeoutError), match='terminal or explicitly stopped|deadline'):
        review.resume()
    assert run_inspection.runs(review.state, 'demo') == starts


@pytest.fixture
def interrupted_review(pinned_review, cut, monkeypatch):
    review = pinned_review
    read_follow_up, check_admission = graph_routes.read_fixed_follow_up, graph_execution._GraphRun.check_leaf_admission

    def after_result(run, *args):
        read_follow_up(run, *args)
        raise _CoordinatorLost

    def before_submit(run):
        result = check_admission(run)
        if run.receipt.get('follow_up_parent') and run.receipt['leaves']:
            raise _CoordinatorLost
        return result

    with monkeypatch.context() as patch:
        if cut == 'unknown':
            patch.setattr(graph_execution._GraphRun, 'check_leaf_admission', before_submit)
        else:
            patch.setattr(graph_routes, 'read_fixed_follow_up', after_result)
        with pytest.raises(_CoordinatorLost):
            review.resume()

    child_run = review.child()
    receipt = child_run / 'run.json'
    original = json.loads(receipt.read_bytes())
    projection = json.loads(review.marker.read_bytes())['output_projection']
    producer = projection['producer']
    if cut == 'missing-prompt':
        (review.state.root / 'runs' / (original['leaves'][0]['run_id'] + '.protocol') / 'prompt.txt').unlink()
    elif cut == 'missing-reservation':
        (child_run / 'reservation-1.json').unlink()
    elif cut == 'contradictory-stop':
        (child_run / 'stop.json').write_text('{"status":"cancelled"}', encoding='utf-8')
    elif cut in ('changed-output', 'invalid-output', 'changed-proof'):
        if cut == 'changed-output':
            original['outputs']['result'][producer]['result']['summary'] = 'Different output'
        else:
            original['outputs'] = [] if cut == 'invalid-output' else {**original['outputs'], 'proof': {}}
        receipt.write_text(json.dumps(original), encoding='utf-8')

    retained = [review.marker, receipt, child_run / 'recovery.json', review.directory / 'recovery.json', review.calls]
    before = [path.read_bytes() for path in retained]
    starts = run_inspection.runs(review.state, 'demo')
    yield original, projection, starts
    assert len(review.reads) == 1 and run_inspection.runs(review.state, 'demo') == starts
    assert [path.read_bytes() for path in retained] == before


@requires_graph_recovery
@pytest.mark.parametrize('cut,starts', [('unknown', 1), ('completed', 2)])
def test_pinned_review_recovers_only_a_proven_result(pinned_review, interrupted_review, cut, starts):
    original, projection, attempts = interrupted_review
    assert len(attempts) == starts
    if cut == 'unknown':
        with pytest.raises(ValueError, match='no proven successful outcome'):
            pinned_review.resume()
        assert original['leaves'][0]['status'] == 'attempted'
        assert pinned_review.inspect()['follow_up']['state'] == 'unknown'
    else:
        outcome = pinned_review.resume()
        assert outcome['status'] == 'succeeded' and len(outcome['leaves']) == 1
        expected = original['outputs']['result'][projection['producer']]['result']
        assert outcome['outputs']['followups']['root/dependency']['result'] == expected
        observed = pinned_review.inspect()
        selected, = observed['route_decisions']
        assert selected['state'] == 'corroborated' and selected['follow_up'] == observed['follow_up']
        assert selected['follow_up']['projection'] == projection and selected['follow_up']['source'] == original['leaves'][0]


@requires_graph_recovery
@pytest.mark.parametrize('cut', ['missing-prompt', 'missing-reservation', 'changed-output',
                                 'invalid-output', 'changed-proof', 'contradictory-stop'])
def test_pinned_review_rejects_inconsistent_child_evidence(pinned_review, interrupted_review, cut):
    _, _, starts = interrupted_review
    assert pinned_review.inspect()['follow_up']['state'] == 'mismatch'
    outcome = pinned_review.resume()
    assert outcome['status'] == 'failed' and 'outputs' not in outcome and len(starts) == 2


@pytest.mark.parametrize('case', ['structure', 'dependency', 'none', 'missing', 'unknown', 'changed-result', 'stopped'])
def test_standalone_graph_routes_only_the_typed_choice(conditional_definition, tmp_path, monkeypatch, capsys, case):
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
        original_save = graph_execution._GraphRun.save
        stopped = []

        def stop_after_decision(graph):
            original_save(graph)
            if graph.receipt.get('route_decisions'):
                stopped.append(True)

        monkeypatch.setattr(graph_execution._GraphRun, 'save', stop_after_decision)
        receipt = graphs.run_graph(state, 'demo', manifest, pinned['digest'], inputs, directory, 50_000, 20,
                                   stop_requested=lambda: bool(stopped))
    else:
        supplied = tmp_path/'inputs.json'
        supplied.write_text(json.dumps(inputs), encoding='utf-8')
        assert main(['--home', str(state.root), 'workflow', 'plumbing', 'run', 'demo', str(manifest),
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
    original = run_inspection.inspect_run(state, 'demo', before['run_id'])
    assert original['input']['digest'] == before['input_digest']
    assert {job['id'] for job in run_inspection.runs(state, 'demo')} == {leaf['run_id'] for leaf in receipt['leaves']}
    observe_argv = ['--home', str(state.root), 'workflow', 'plumbing', 'graph', 'inspect', 'demo', str(directory),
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
        observed = run_inspection.inspect_run(state, 'demo', branch['run_id'])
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
    assert run_inspection.runs(state, 'demo') == []


@pytest.mark.skipif(sys.platform != 'linux', reason='Native kernel execution requires Linux')
@pytest.mark.parametrize('phase,terminal', [
    ('driver', 'succeeded'), ('driver', 'timed_out'), ('driver', 'cancelled'),
    ('source', 'timed_out'), ('source', 'cancelled'),
])
def test_workflow_tool_binds_one_original_campaign(prepared, tmp_path, monkeypatch, capsys, phase, terminal):
    import signal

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
        if Path(argv[0]).name in ('git', 'git.exe'):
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
    dispatch = [*prefix, 'workflow', 'plumbing', 'run', 'demo', str(manifest), '--manifest-digest', selected['digest'],
                '--inputs', str(inputs), '--directory', str(run), '--max-prompt-bytes', '100000']
    assert main(dispatch) == 2 and not run.exists() and calls == ['prepare']
    capsys.readouterr()
    dispatch += ['--allow-tool', 'kernel.generate', '--timeout', str(graph_timeout)]
    with monkeypatch.context() as patch:
        for owner in (graphs, graph_execution, graph_recovery):
            patch.setattr(owner, 'time', SimpleNamespace(monotonic=lambda: clock[0], monotonic_ns=graphs.time.monotonic_ns))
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
    assert main([*prefix, 'workflow', 'plumbing', 'graph', 'inspect', 'demo', str(run), '--manifest-digest', selected['digest']]) == 0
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
        assert main([*prefix, 'workflow', 'plumbing', 'graph', 'inspect', 'demo', str(run), '--manifest-digest', selected['digest']]) == 0
        late_observation = json.loads(capsys.readouterr().out)['tool_runs'][0]
        assert late_observation['status'] == 'attempted' and late_observation['native_status'] == 'native_finished'
        assert 'candidate_evidence' not in late_observation
        graph_path.write_bytes(saved_graph)
        kernel.operate(state, 'demo', original['id'], 'status')
        assert main([*prefix, 'workflow', 'plumbing', 'graph', 'inspect', 'demo', str(run), '--manifest-digest', selected['digest']]) == 0
        assert json.loads(capsys.readouterr().out)['tool_runs'][0]['native_status'] == 'native_finished'
        assert calls.pop() == 'status'
    dispatch[dispatch.index(str(run))] = str(tmp_path / 'duplicate')
    assert main(dispatch) == 2 and calls == ['prepare', 'run']


@pytest.mark.parametrize('case', ['validated', 'invalid-evidence', 'cancelled', 'invalid-source', 'agent-source'])
def test_workflow_verification_read_binds_an_operator_source_before_analysis(prepared, tmp_path, monkeypatch, capsys, case):
    from ergora.agents.checks import check_operations as application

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
    status = main(['--home', str(state.root), 'workflow', 'plumbing', 'run', 'demo', str(manifest),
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
    observation_argv = ['--home', str(state.root), 'workflow', 'plumbing', 'graph', 'inspect', 'demo', str(directory),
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
    from ergora.agents.checks import check_operations as application
    from ergora.agents.workflows import graph_inspection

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
    observation = graph_inspection.inspect_graph(state, 'demo', directory, selected['digest'])
    observed, = observation['verification_reads']
    assert observed['locator'] == source and observed['status'] == record['status']
    assert observed['original_receipt'] == {'state': 'not_queried'}
    assert reads == [deadlines['analysis']]


def test_standalone_graph_rechecks_selected_manifest_at_each_leaf(prepared, tmp_path, monkeypatch):
    from ergora.agents.workflows.graphs import run_graph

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
    assert receipt['leaves'] == run_inspection.runs(state, 'demo') == []


@pytest.mark.skipif(sys.platform != 'linux', reason='Original task MCP process identity requires Linux/WSL2')
def test_task_mcp_closed_audit_cannot_certify_a_still_live_original_process():
    from ergora.evidence import mcp_cleanup
    identity = process_identity.identity(os.getpid())
    events = [{'event': 'started', 'scope_sha256': 'd' * 64, 'pid': os.getpid(), 'identity': identity},
              {'event': 'closed', 'scope_sha256': 'd' * 64, 'pid': os.getpid()}]
    raw = ('\n'.join(json.dumps(event) for event in events) + '\n').encode()
    with pytest.raises(ValueError, match='still alive'):
        mcp_cleanup.verify_cleanup(raw, 'd' * 64)
    with pytest.raises(ValueError, match='closed lifecycle'):
        mcp_cleanup.verify_cleanup(raw.splitlines()[0], 'd' * 64)


@pytest.mark.parametrize('stop', [False, True])
@pytest.mark.skipif(sys.platform != 'linux', reason='Source stdio fixture uses a Linux interpreter')
def test_candidate_source_task_mcp_closes_its_actual_original_process(prepared, tmp_path, stop, source_task_mcp):
    import asyncio
    import importlib.util

    import ergora.agents.mcp.scope as mcp_scope
    import ergora.agents.mcp.server as task_mcp
    from ergora.evidence import mcp_cleanup

    if importlib.util.find_spec('mcp') is None:
        pytest.skip('Source stdio MCP fixture requires task-mcp extra')
    _, _, source = prepared()
    scope = mcp_scope.freeze(workflows.inspect_input(source, material=True), 'f' * 32, tmp_path / 'source-scope.json')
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
    cleanup = mcp_cleanup.verify_cleanup(audit.read_bytes(), scope['sha256'])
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
    assert run_admission.check_input(state, "demo", source, backend="codex", codex_config=config)['binding'] == requested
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
    run = agent_runs.run_input(state, "demo", source, mode="text-only", codex_config=config, binding_override=actual)
    assert run["status"] == "succeeded" and run["binding"] == actual and run["requested_binding"] == requested
    assert len(calls) == 1
    inspection = run_inspection.inspect_run(state, "demo", run['id'])
    assert inspection['input']['available']
    assert inspection['run']['inference_routing'] == {
        'source': 'explicit-codex-config', 'user_config_ignored': True,
        'ambient_user_config_detected': False, 'basis': 'composition-admission',
    }
    run['binding'] = {**actual, 'reasoning_effort': 'low'}
    with state.connect() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(run), run['id']))
    observed = run_inspection.inspect_run(state, "demo", run['id'])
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
        agent_runs.run_input(state, "demo", source, mode="text-only", binding_override=binding)
    assert run_inspection.runs(state, "demo") == []


@pytest.fixture
def recorded_run(prepared, monkeypatch):
    state, repo, source = prepared()
    result = {"summary": "Complete original review", "artifacts": {"response": "原始完整回复。" * 12000}, "decision": "approve"}

    def native(argv, cwd, output, timeout, stdin, env, **kwargs):
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", native)
    run = agent_runs.run_input(state, "demo", source, mode="text-only")
    assert run["status"] == "succeeded"
    monkeypatch.setattr(agents, "invoke", lambda *args, **kwargs: pytest.fail("Inspection must never redispatch"))
    return state, repo, run, result


def test_exact_run_inspection_survives_history_limit_and_relocation_without_current_backend(recorded_run, tmp_path,
                                                                                           monkeypatch, capsys):
    state, repo, run, result = recorded_run
    projects.create(state, "other", repo)
    with pytest.raises(ValueError, match="Unknown agent run in this project"):
        run_inspection.inspect_run(state, "other", run["id"])
    with state.connect() as db:
        db.executemany("INSERT INTO agent_runs VALUES (?, ?, ?)",
            [(f"later-{number}", "demo", json.dumps({**run, "id": f"later-{number}"})) for number in range(100)])
    assert run["id"] not in [item["id"] for item in run_inspection.runs(state, "demo")]
    moved = tmp_path / "relocated-state"
    shutil.copytree(state.root, moved)
    shutil.rmtree(state.root)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(agent_backends, "for_binding", lambda *args, **kwargs: pytest.fail("Historical read has no live admission"))
    state = State(moved)
    with state.connect() as db:
        before = list(db.iterdump())
    assert main(["--home", str(moved), "workflow", "plumbing", "graph", "leaf", "demo", run["id"]]) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["run"] == run and observed["input"]["digest"] == run["input_digest"]
    assert observed["input"]["request"] == run["input_request"] and observed["prompt"]["available"]
    assert observed["result"]["document"] == result and observed["result"]["bytes"] > 65536
    assert observed["result"]["sha256"] == run["result_sha256"]
    assert run_inspection.inspect_run(state, "demo", run["id"], max_result_bytes=10**30)["result"] == observed["result"]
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
    run = agent_runs.run_input(state, "demo", source, mode="text-only", binding_override=binding)
    assert run["status"] == "succeeded"
    monkeypatch.setattr(processes, "run", lambda *args, **kwargs: pytest.fail("Usage inspection must not invoke a backend"))
    moved = tmp_path / "relocated"
    state.root.rename(moved)
    assert main(["--home", str(moved), "workflow", "plumbing", "graph", "leaf", "demo", run["id"]]) == 0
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
    changed = run_inspection.inspect_run(State(moved), "demo", run["id"])
    assert changed["native_usage"]["state"] == "mismatch" and changed["native_usage"]["available"] is False
    assert changed["result"] == observed["result"]
    artifact.unlink()
    missing = run_inspection.inspect_run(State(moved), "demo", run["id"])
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
    observed = run_inspection.inspect_run(state, "demo", run_id, max_result_bytes=100 if changed == "capacity" else 8_388_608)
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
    run = agent_runs.run_input(state, "demo", source, mode="text-only", result_schema={"type": "object"})
    assert run["status"] == "succeeded"
    original = Path(run["result"]).read_bytes()
    observed = run_inspection.inspect_run(state, "demo", run["id"])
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
    admitted = run_admission.check_input(state, "demo", source, mode="text-only", backend=backend, model="fixture-model", reason="Explicit test selection",
                                     input_digest=original["digest"])
    config = tmp_path / "native.toml"
    config.write_text('model_provider="fixture"\napproval_policy="never"\nsandbox_mode="danger-full-access"\n'
        '[features]\nshell_tool=true\n[model_providers.fixture]\nname="Fixture"\n'
        'base_url="http://127.0.0.1:1/v1"\nenv_key="ERGORA_TEST_KEY"\nwire_api="responses"\n'
        '[mcp_servers.ambient]\ncommand="must-not-run"\n', encoding="utf-8")
    result = {"summary": "Reviewed supplied input", "artifacts": {"response": "Evidence"}, "decision": "approve"}
    def native(argv, cwd, output, timeout, stdin, env, **kwargs):
        running = run_inspection.runs(State(state.root), "demo")[0]
        assert running["status"] == "running" and running["binding"]["tool"] == backend
        assert workflows.inspect_input(Path(running["input_path"]))["digest"] == original["digest"]
        assert cwd not in (repo, source) and not list(cwd.iterdir())
        compiled, marker, clock = stdin.rpartition("\n\nClock at invocation after preparation\n")
        assert marker and compiled.encode() == (source / "prompt.txt").read_bytes() and timeout == 15
        seconds, deadline = clock.split()
        assert 0 < float(seconds.removeprefix("effective_leaf_seconds=")) <= timeout
        assert datetime.fromisoformat(deadline.removeprefix("deadline_utc=")).tzinfo == UTC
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
    assert main(["--home", str(state.root), "workflow", "plumbing", "run-input", "demo", str(source), "--mode", "text-only", "--backend", backend,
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
    assert run_inspection.runs(State(state.root), "demo")[0] == run
    assert run_inspection.output(State(state.root), "demo", run["id"])["streams"]["stdout"]["available"]


def test_selected_digest_rejects_a_different_valid_input_before_run_or_model(prepared, tmp_path, monkeypatch):
    state, _, source = prepared()
    original = workflows.inspect_input(source)
    replacement = tmp_path / "replacement"
    workflows.prepare_input(state.root, "structure-review", "1.0.0", "root/review", original["request"]["grant"],
                            b"Review a different candidate.", replacement, 30000)
    selected = workflows.inspect_input(replacement)
    assert selected["digest"] != original["digest"]
    assert run_admission.check_input(state, "demo", replacement, input_digest=selected["digest"])["input_digest"] == selected["digest"]
    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("A changed selection must not call the model"))
    for operation in (run_admission.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match="explicitly selected digest"):
            operation(state, "demo", replacement, input_digest=original["digest"])
    assert run_inspection.runs(state, "demo") == [] and not (state.root / "runs").exists()


@pytest.mark.parametrize("network", [["https://example.com"], ["web_search"]])
def test_review_network_refused_before_exporting_any_input(prepared, tmp_path, network):
    with pytest.raises(ValueError, match="offline"):
        prepared(permission=("network", network))
    assert not (tmp_path / "prepared").exists()


@pytest.mark.parametrize("permission", [("write", ["workspace"]), ("shell", True)])
def test_text_only_refuses_unsupported_permissions_before_creating_a_run(prepared, permission):
    state, _, source = prepared(permission=permission)
    for operation in (run_admission.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match="Text-only"):
            operation(state, "demo", source)
    assert run_inspection.runs(state, "demo") == [] and not (state.root / "runs").exists()


def test_command_cannot_claim_text_only_capability(prepared):
    state, _, source = prepared(binding={"tool": "command", "argv": ["must-not-run"], "protocol": "stage-json",
                                         "capabilities": agents.GENERAL_CAPABILITIES})
    for operation in (run_admission.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match="does not support text-only"):
            operation(state, "demo", source)
    assert run_inspection.runs(state, "demo") == []


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity restricted modes require Linux or WSL2")
@pytest.mark.parametrize("mode", ["text-only", "task-mcp"])
def test_antigravity_prepared_leaf_rejects_oversize_prompt_before_creating_run(prepared, tmp_path, monkeypatch, mode):
    from ergora.runtime import landlock

    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(
        True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"))
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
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
    assert run_admission.check_input(state, "demo", short_input, mode=mode)["binding"] == binding
    leaf = next(instance for instance in short["composition"]["instances"] if instance["path"] == request["instance"])
    with pytest.raises(ValueError, match=f"{size:,} UTF-8 bytes.*190,000"):
        run_admission.preflight_graph_leaf(leaf, None, binding=binding, mode=mode, prompt_bytes=size)

    monkeypatch.setattr(processes, "run", lambda *args, **kwargs: pytest.fail("Rejected prompt must not start a process"))
    for operation in (run_admission.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match=f"{size:,} UTF-8 bytes.*190,000"):
            operation(state, "demo", source, mode=mode, input_digest=long["digest"])
    assert run_inspection.runs(state, "demo") == []
    assert not (state.root / "runs").exists()
    assert workflows.inspect_input(source)["digest"] == long["digest"]


def test_historical_input_does_not_bypass_current_admission_when_overriding_backend(prepared, monkeypatch):
    state, _, source = prepared()
    def reject(*args, **kwargs):
        raise ValueError("Current policy rejects this definition")
    monkeypatch.setattr(bindings, "validate_agent_binding", reject)
    assert workflows.inspect_input(source)["request"]["execution_authorized"] is False
    for operation in (run_admission.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match="Current policy"):
            operation(state, "demo", source, backend="claude-code")
    assert run_inspection.runs(state, "demo") == []


def test_declared_sandbox_is_visible_but_cannot_expand_restricted_call_tools(prepared, tmp_path, monkeypatch):
    state, _, source = prepared(binding={"tool": "codex", "sandbox": "workspace-write"})
    admitted = run_admission.check_input(state, "demo", source, mode="text-only")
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
    run = agent_runs.run_input(state, "demo", source, mode="text-only")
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
    for operation in (run_admission.check_input, agent_runs.run_input):
        with pytest.raises(ValueError, match=error):
            operation(state, "demo", source, codex_config=config, mode=mode)
    assert run_inspection.runs(State(state.root), "demo") == [] and not (state.root / "runs").exists()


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
    run = agent_runs.run_input(state, "demo", source, mode="text-only")
    assert run["status"] == "failed" and run["finished"] and "differs" in run["error"]
    assert run_inspection.runs(State(state.root), "demo")[0] == run
    assert not (state.root / "runs" / (run["id"] + ".protocol")).exists()


@pytest.mark.parametrize("stage", ["snapshot", "allowance"])
def test_independent_call_persists_unexpected_preparation_failure(prepared, monkeypatch, stage):
    state, _, source = prepared()
    original = workflows.inspect_input(source, material=True)
    run_id = "original-preparation"

    def fail(*args, **kwargs):
        saved, = run_inspection.runs(state, "demo")
        assert saved["status"] == "preparing"
        raise RecursionError("preparation could not finish")

    def allowance():
        saved, = run_inspection.runs(state, "demo")
        if saved["status"] != "running":
            return 60
        raise RecursionError("preparation could not finish")

    if stage == "snapshot":
        monkeypatch.setattr(shutil, "copytree", fail)
    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("Preparation failed before dispatch"))
    with pytest.raises(RecursionError, match="preparation could not finish"):
        agent_runs.run_input(state, "demo", source, mode="text-only", run_id=run_id,
                             remaining=None if stage == "snapshot" else allowance)

    saved, = run_inspection.runs(State(state.root), "demo")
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
        agent_runs.run_input(state, "demo", source, mode="text-only", run_id=run_id)

    reopened = State(state.root)
    saved, = run_inspection.runs(reopened, "demo")
    assert saved["status"] == "unknown" and saved["finished"]
    assert calls == [saved["id"]] == [run_id]
    assert "executor outcome unavailable" in saved["error"]
    assert "stage_timing" not in saved
    observed = run_inspection.inspect_run(reopened, "demo", run_id)
    assert observed["input"]["available"] and observed["prompt"]["available"]
    assert observed["result"]["state"] == "not_recorded"
    assert run_inspection.output(reopened, "demo", run_id)["streams"]["stdout"]["text"] == "original dispatch evidence"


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

    monkeypatch.setattr(process_tree, "prepare_supervised", lambda: None)
    monkeypatch.setattr(processes, "run", execute)
    monkeypatch.setattr(process_tree, "reap_children", cleanup)
    with pytest.raises(RuntimeError, match="executor outcome" if executor_fault else "cleanup outcome") as caught:
        agent_runs.run_input(state, "demo", source, mode="text-only", run_id=run_id, supervised=True, record_lifecycle=True)

    reopened = State(state.root)
    saved, = run_inspection.runs(reopened, "demo")
    assert saved["status"] == "unknown" and saved["finished"]
    assert cleanup_calls == [saved["id"]] == [run_id]
    assert "Original preparation cleanup is unconfirmed" in saved["error"]
    assert not (state.root / "runs" / (run_id + ".preparation-cleanup")).exists()
    if executor_fault:
        assert "executor outcome unavailable" in saved["error"]
        assert any("cleanup outcome unavailable" in note for note in caught.value.__notes__)
    else:
        assert run_inspection.inspect_run(reopened, "demo", run_id)["result"]["document"] == result


@pytest.mark.skipif(sys.platform != 'linux', reason='Original supervised cleanup requires Linux')
def test_independent_call_denied_allowance_leaves_only_preparation_cleanup(prepared, monkeypatch):
    state, _, source = prepared()

    def remaining():
        raise ValueError('original allowance unavailable')

    monkeypatch.setattr(process_tree, 'prepare_supervised', lambda: None)
    monkeypatch.setattr(process_tree, 'reap_children', lambda: [])
    monkeypatch.setattr(processes, 'run', lambda *a, **kw: pytest.fail('No allowance for native dispatch'))
    run = agent_runs.run_input(state, 'demo', source, supervised=True, record_lifecycle=True, remaining=remaining)
    assert run['status'] == 'failed' and 'original allowance unavailable' in run['error']
    assert 'invocation_entered' not in run
    cleanup = state.root / 'runs' / (run['id'] + '.preparation-cleanup') / 'record.json'
    assert json.loads(cleanup.read_bytes())['kind'] == 'composition-preparation-cleanup'
    assert run_inspection.runs(State(state.root), 'demo') == [run]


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
    monkeypatch.setattr(process_tree, 'prepare_supervised', lambda: None)
    monkeypatch.setattr(process_tree, 'reap_children', lambda: [])
    monkeypatch.setattr(agents, 'invoke', lambda *a, **k: pytest.fail('Stopped snapshot cannot invoke'))
    run = agent_runs.run_input(state, 'demo', source, supervised=True, record_lifecycle=True,
                              stop_requested=lambda: stopped)
    assert run['status'] == 'failed' and 'parent stopped' in run['error']
    cleanup = state.root / 'runs' / (run['id'] + '.preparation-cleanup') / 'record.json'
    assert json.loads(cleanup.read_bytes())['kind'] == 'composition-preparation-cleanup'
    assert run_inspection.runs(State(state.root), 'demo')[0] == run


@pytest.mark.skipif(sys.platform != 'linux', reason='Task MCP fixed-resource descriptors require Linux')
def test_independent_call_mcp_preparation_stop_fences_native(prepared, monkeypatch):
    import ergora.agents.mcp.scope as mcp_scope
    import ergora.agents.mcp.server as task_mcp
    state, _, source = prepared()
    stopped = False
    monkeypatch.setattr(mcp_scope, 'check_available', lambda: None)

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
    monkeypatch.setattr(process_tree, 'prepare_supervised', lambda: None)
    monkeypatch.setattr(process_tree, 'reap_children', lambda: pytest.fail('Native lifecycle already returned'))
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
    run = agent_runs.run_input(state, 'demo', source, mode='text-only', timeout=7, supervised=True, record_lifecycle=True,
                              stop_requested=lambda: False, remaining=lambda: .125)
    assert run['status'] == 'succeeded' and calls == [.125]
    assert not (state.root / 'runs' / (run['id'] + '.preparation-cleanup')).exists()


@pytest.mark.parametrize("boundary,timeout,status", [
    ("command", None, "failed"), ("result", None, "failed"), ("command", 30, "cancelled"),
])
def test_independent_call_original_stop_fences_final_spawn_and_result(prepared, monkeypatch, boundary, timeout, status):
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
    run = agent_runs.run_input(state, 'demo', source, mode='text-only', timeout=timeout, stop_requested=lambda: stopped)
    assert run['status'] == status and 'result' not in run
    assert len(calls) == (0 if boundary == 'command' else 1)
    assert run_inspection.runs(State(state.root), 'demo')[0] == run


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
    assert main(["--home", str(state.root), "workflow", "plumbing", "run-input", "demo", str(source), "--mode", "text-only"]) == 1
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == ("timed_out" if failure == "timed_out" else "failed")
    assert run == run_inspection.runs(State(state.root), "demo")[0] and run["finished"]
    if failure == "deep-json":
        assert "Invalid structured agent result" in run["error"] and "recursion" in run["error"].lower()


def _flow_map_proposal(state, directory):
    from fixtures.workflow_support import analysis_agent, leaf

    installed = workflows.install_preset(state, 'training-optimization-loop')
    planner, reviewer = analysis_agent(state, directory, 'experiment-planner'), installed['agents'][-1]
    analyst = analysis_agent(state, directory, 'performance-analyst')
    profile = {**leaf('profile', analyst), 'role': 'performance-analyst', 'required_flow_map': 'flow'}
    flow_doc = workflow_definition('source-map', [
        {**leaf('map', analyst), 'role': 'performance-analyst'},
        {'id': 'gather', 'join': 'all', 'depends_on': ['map']},
    ])
    flow = ref(workflows.import_bundle(state, write_bundle(
        directory / 'map', flow_doc, 'Map the exact supplied training source before proposing changes.',
    )), 'workflow')
    design = {**leaf('design', planner), 'role': 'experiment-planner'}
    analysis = workflow_definition('flow-map-analysis', [
        design, profile, {'id': 'gather', 'join': 'all', 'depends_on': ['design', 'profile']},
    ])
    analysis['inputs'].append('flow')
    analyzed = workflows.import_bundle(state, write_bundle(directory / analysis['id'], analysis, 'Analyze. ' * 500))

    assess = {**leaf('assess', analysis_agent(state, directory, 'kernel-tuner')), 'role': 'kernel-tuner'}
    review_doc = workflow_definition('measurement', [leaf('review', reviewer)])
    measurement = ref(workflows.import_bundle(state, write_bundle(directory / 'review', review_doc)), 'workflow')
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
        {**child('measurement', measurement), 'depends_on': list(result),
         'inputs': {'task': {'fields': {'task': {'input': 'task'}, **result}}}},
        {'id': 'gather', 'join': 'all', 'depends_on': [*result, 'measurement']},
    ])
    return workflows.import_bundle(state, write_bundle(directory / proposal['id'], proposal)), analyzed


_FLOW, _DESIGN, _PROFILE = 'root/flow/map', 'root/analysis/design', 'root/analysis/profile'
_KERNEL, _MEASUREMENT = 'root/kernel/assess', 'root/measurement/review'


def _proposal_model(proposal, monkeypatch):
    backend = proposal.log.with_name('proposal_backend.py')
    backend.write_text(_MODEL_INPUT + r'''
stage, started, resume, prompt_only_map_bytes = args
turns = 2
with Path(log).open('a') as file:
    file.write(json.dumps({'stage': stage, 'task': task}) + '\n')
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
elif case == 'oversize-measurement' and stage == 'profile':
    value['artifacts']['response'] = stage[0] * 150000
elif case == 'oversize-measurement' and stage == 'kernel':
    value['artifacts']['response'] = stage[0] * 360000
elif case.startswith('backend-oversize-measurement') and stage in ('profile', 'kernel'):
    value['artifacts']['response'] = stage[0] * 100000
''' + _MODEL_OUTPUT, encoding='utf-8')

    def arguments(protocol, argv, request, prompt):
        roles = {'kernel-tuner': 'kernel'}
        if protocol == 'codex':
            assert argv[argv.index('--sandbox') + 1] == 'read-only'
        else:
            assert '--sandbox' in argv and '--disable-slash-commands' in argv
            assert '--model=gemini-4-neon-xhigh' in argv and '--effort' not in argv
            roles.update({'experiment-planner': 'design', 'reviewer': 'measurement'})
            prompt = request.prompt
        stage = roles.get(request.role) or ('flow' if 'Map the exact supplied training source before' in prompt else 'profile')
        return [str(proposal.log), proposal.case, stage, str(proposal.started), str(proposal.release),
                str(500000 - proposal.prompt_bytes // 2)]

    _install_graph_model(monkeypatch, [str(backend)], arguments)


def _coordinate_design(proposal, monkeypatch, *, invalid_map=False, unavailable=None):
    """Hold the independent design process until its sibling is durably blocked."""
    owner = graph_execution._GraphRun

    def wait_for_design():
        deadline = time.monotonic() + 6
        while not proposal.started.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert proposal.started.exists(), 'Independent design subprocess must have started before its sibling is blocked'

    def release(run):
        proposal.overlap.append(any(not future.done() and ticket.path == _DESIGN for future, ticket in run.frame.active.items()))
        (proposal.stopped if proposal.case == 'stop-profile-result' else proposal.release).touch()

    if invalid_map:
        agent_task, record = owner.agent_task, owner.record_flow_map_block

        def after_start(run, node, opened):
            if node['path'] == _PROFILE:
                wait_for_design()
            return agent_task(run, node, opened)

        def after_block(run, *args, **kwargs):
            record(run, *args, **kwargs)
            release(run)

        monkeypatch.setattr(owner, 'agent_task', after_start)
        monkeypatch.setattr(owner, 'record_flow_map_block', after_block)
    elif unavailable == _PROFILE:
        block = owner.block_profile_result

        def after_profile(run, *args, **kwargs):
            blocked = block(run, *args, **kwargs)
            if blocked and not proposal.release.exists():
                release(run)
            return blocked

        monkeypatch.setattr(owner, 'block_profile_result', after_profile)
    else:
        proposal.release.touch()

    if unavailable:
        run_input = agent_runs.run_input

        def displace(state, project, source, *args, **kwargs):
            job = run_input(state, project, source, *args, **kwargs)
            if json.loads((source / 'request.json').read_bytes())['instance'] == unavailable:
                wait_for_design()
                assert job['status'] == 'succeeded'
                artifact = Path(job['result'])
                retained = artifact.with_suffix('.retained')
                proposal.displaced.append((artifact, retained))
                if proposal.case.startswith('mismatched-'):
                    retained.write_bytes(artifact.read_bytes())
                    changed = json.loads(retained.read_bytes())
                    changed['artifacts']['response'] = 'Changed, schema-valid predecessor evidence'
                    artifact.write_text(json.dumps(changed), encoding='utf-8')
                else:
                    artifact.rename(retained)
            return job

        monkeypatch.setattr(agent_runs, 'run_input', displace)


def _recover_proposal(proposal, monkeypatch, args):
    from ergora.graph.kernel import RoundFrame

    structural, save = RoundFrame.open_structure, graph_execution._GraphRun.save
    interrupted_at = 'root/analysis' if proposal.case == 'resume-success' else 'root/measurement'

    def stop_before_consumer(frame, node):
        if node['path'] == interrupted_at:
            raise RuntimeError('Controlled coordinator loss before opening a consumer')
        return structural(frame, node)

    def stop_after_local_block(run):
        save(run)
        if not run.frame.active and (run.receipt.get('flow_map_blocks') or
                any('profile_result_block' in row for row in run.receipt['leaves'])):
            raise RuntimeError('Controlled coordinator loss after the dependent block')

    with monkeypatch.context() as fault:
        if proposal.case in ('resume-blocked', 'resume-profile-result'):
            fault.setattr(graph_execution._GraphRun, 'save', stop_after_local_block)
        else:
            fault.setattr(RoundFrame, 'open_structure', stop_before_consumer)
        with pytest.raises(RuntimeError, match='coordinator loss'):
            graphs.run_graph(*args, recoverable=True)
    if proposal.case == 'resume-profile-result':
        (artifact, retained), = proposal.displaced
        retained.rename(artifact)
    progress = (proposal.directory / 'run.json').read_bytes()
    original = json.loads(progress)
    if proposal.case == 'resume-kernel-late-missing-profile':
        leaves = {row['instance']: row for row in original['leaves']}
        assert leaves[_KERNEL]['status'] == 'succeeded'
        result = proposal.state.root / 'runs' / leaves[_PROFILE]['run_id'] / 'result.json'
        paths, calls = set(proposal.directory.iterdir()), proposal.log.read_bytes()
        with _hidden(result, '.temporarily-hidden'):
            with pytest.raises(ValueError, match='requires matching original Agent input, prompt and result'):
                graphs.resume_graph(proposal.state.root, *proposal.scope)
            assert set(proposal.directory.iterdir()) == paths and proposal.log.read_bytes() == calls
            assert (proposal.directory / 'run.json').read_bytes() == progress
    receipt = graphs.resume_graph(proposal.state.root, *proposal.scope)
    assert receipt['recovery_sha256'] == original['recovery_sha256']
    assert receipt['leaves'][:len(original['leaves'])] == original['leaves']
    return receipt


def _assert_response_schema(state, run_id, expected_type):
    protocol = state.root / 'runs' / (run_id + '.protocol')
    artifacts = json.loads((protocol / 'schema.json').read_bytes())['properties']['artifacts']
    assert artifacts['required'] == ['response'] and artifacts['properties']['response']['type'] == expected_type


@pytest.fixture
def training_proposal(prepared, tmp_path, monkeypatch, case):
    from ergora.agents.workflows import graph_inspection

    state, _, _ = prepared()
    selected, _ = _flow_map_proposal(state, tmp_path)
    definition = selected['definition']
    manifest, directory = tmp_path / 'proposal-manifest', tmp_path / 'proposal-run'
    digest = _manifest(state, definition, manifest)['digest']
    compiled = workflows.inspect_manifest(manifest, material=True)['composition']
    profile = next(node for node in compiled['instances'] if node['path'] == _PROFILE)
    prompt_bytes = len(profile['prompt'].encode())
    assert 4000 < prompt_bytes < 500000
    task = {'request': 'Map the exact trainer source and give a read-only proposal.',
            'baseline': {'raw_sha256': hashlib.sha256(b'fixed baseline').hexdigest()},
            'source': {'source_sha256': hashlib.sha256(b'fixed source').hexdigest()}}
    if case == 'identity-newline':
        task['baseline']['raw_sha256'] += '\n'
    if case == 'source-newline':
        task['source']['source_sha256'] += '\n'
    proposal = SimpleNamespace(state=state, definition=definition, case=case, task=task, prompt_bytes=prompt_bytes,
        scope=('demo', directory, digest), directory=directory, log=tmp_path / 'calls.jsonl', started=tmp_path / 'design-started',
        release=tmp_path / 'resume-design', stopped=tmp_path / 'stop-after-original-profile-block', overlap=[], displaced=[])
    _proposal_model(proposal, monkeypatch)
    proposal.inspect = lambda: graph_inspection.inspect_graph(state, *proposal.scope)

    def execute(**faults):
        _coordinate_design(proposal, monkeypatch, **faults)
        # Leave time for Windows manifest and subprocess setup before checking original evidence.
        args = (state, 'demo', manifest, digest, {'task': task}, directory, 500000, 90)
        if case.startswith('resume-'):
            receipt = _recover_proposal(proposal, monkeypatch, args)
        else:
            receipt = graphs.run_graph(*args, stop_requested=proposal.stopped.exists)
        proposal.observed = proposal.inspect()
        calls = [json.loads(line) for line in proposal.log.read_text().splitlines()]
        proposal.tasks = lambda stage: [row['task'] for row in calls if row['stage'] == stage]
        assert proposal.tasks('design') == [task] and len(proposal.tasks('flow')) == 1
        leaves = {row['instance']: row for row in receipt['leaves']}
        assert leaves[_DESIGN]['status'] == ('cancelled' if case == 'stop-profile-result' else 'succeeded')
        proposal.producer = {key: leaves[_FLOW][key] for key in ('instance', 'run_id', 'input_digest', 'result_sha256')}
        _assert_response_schema(state, proposal.producer['run_id'], ['string', 'null'])
        return receipt, leaves

    proposal.execute = execute
    return proposal


@pytest.mark.parametrize('case,expected_map', [
    ('success', 'train.py:1 损失 → 梯度 🧪'),
    pytest.param('resume-success', 'train.py:1 loss -> backward', marks=requires_graph_recovery),
    pytest.param('resume-kernel', 'train.py:1 loss -> backward', marks=requires_graph_recovery),
    pytest.param('resume-kernel-late-missing-profile', 'train.py:1 loss -> backward', marks=requires_graph_recovery),
])
def test_training_proposal_binds_original_stage_evidence(training_proposal, case, expected_map):
    proposal = training_proposal
    receipt, leaves = proposal.execute()
    assert receipt['status'] == 'succeeded' and receipt['render_policy'] == workflows.RENDER_POLICY
    _assert_graph_port_bundle(proposal.directory / 'input-1', proposal.task)
    profile, = proposal.tasks('profile')
    assert profile['task'] == proposal.task and profile['flow_map']['map'] == expected_map
    assert profile['flow_map_producer'] == proposal.producer

    def reply(path):
        result = run_inspection.inspect_run(proposal.state, 'demo', leaves[path]['run_id'])['result']
        assert result['sha256'] == leaves[path]['result_sha256']
        return {'result': result['document']}

    flow = {_FLOW: reply(_FLOW)}
    analysis = {path: reply(path) for path in (_DESIGN, _PROFILE)}
    kernel, measurement = {_KERNEL: reply(_KERNEL)}, reply(_MEASUREMENT)
    assert proposal.tasks('kernel') == [{'task': proposal.task, 'analysis': analysis}]
    assert proposal.tasks('measurement') == [{'task': proposal.task, 'flow': flow, 'analysis': analysis, 'kernel': kernel}]
    assert proposal.observed['graph_receipt']['recorded_output_ports'] == ['result']
    assert receipt['outputs'] == {'result': {'root/flow': {'result': flow}, 'root/analysis': {'result': analysis},
                                            'root/kernel': {'result': kernel}, 'root/measurement': measurement}}


@pytest.mark.parametrize('case,unavailable,state,status', [
    ('missing-profile-result', _PROFILE, 'missing', 'failed'), ('mismatched-profile-result', _PROFILE, 'mismatch', 'failed'),
    ('mismatched-kernel-result', _KERNEL, 'mismatch', 'failed'), ('stop-profile-result', _PROFILE, 'missing', 'cancelled'),
    pytest.param('resume-profile-result', _PROFILE, 'missing', 'failed', marks=requires_graph_recovery),
])
def test_training_proposal_blocks_consumers_of_unavailable_results(training_proposal, case, unavailable, state, status):
    proposal = training_proposal
    receipt, leaves = proposal.execute(unavailable=unavailable)
    assert receipt['status'] == status and 'outputs' not in receipt
    if status != 'cancelled':
        assert f'Workflow leaf {unavailable} cannot supply its original result' in receipt['error']
    assert leaves[unavailable]['status'] == 'succeeded' and _MEASUREMENT not in leaves
    assert len(list(proposal.directory.glob('input-*'))) == len(leaves)
    attempt = next(row for row in proposal.observed['agent_attempts'] if row['instance'] == unavailable)
    assert attempt['original_run']['result']['state'] == ('available' if case == 'resume-profile-result' else state)
    if unavailable == _PROFILE:
        assert _KERNEL not in leaves and proposal.overlap == [True]
        block = leaves[_PROFILE]['profile_result_block']
        assert block['state'] == state and block['result_sha256'] == leaves[_PROFILE]['result_sha256']
        assert attempt['profile_result_block']['evidence_state'] == 'corroborated'
        if case == 'resume-profile-result':
            assert attempt['profile_result_block']['original_witness'] == {'state': 'corroborated'}
            assert len(proposal.tasks('profile')) == 1


@pytest.mark.parametrize('case,status,error', [
    ('oversize-measurement', 'failed', 'Complete workflow data exceeds 500000 bytes'),
    ('backend-oversize-measurement', 'failed', None),
    ('backend-oversize-measurement-stop', 'cancelled', 'Workflow interrupted'),
])
def test_training_proposal_checks_capacity_before_reserving_measurement(training_proposal, monkeypatch, case, status, error):
    proposal = training_proposal
    if case == 'backend-oversize-measurement-stop':
        preflight = run_admission.preflight_graph_leaf

        def stop_at_backend_admission(leaf, *args, **kwargs):
            if leaf['path'] == _MEASUREMENT and (kwargs.get('prompt_bytes') or 0) > 190_000:
                proposal.stopped.touch()
            return preflight(leaf, *args, **kwargs)

        monkeypatch.setattr(run_admission, 'preflight_graph_leaf', stop_at_backend_admission)
    receipt, leaves = proposal.execute()
    assert receipt['status'] == status and 'outputs' not in receipt
    if error:
        assert receipt['error'] == error
    else:
        assert 'Antigravity text-only compiled prompt' in receipt['error'] and '190,000-byte limit' in receipt['error']
    assert set(leaves) == {_FLOW, _DESIGN, _PROFILE, _KERNEL}
    assert all(leaf['status'] == 'succeeded' for leaf in leaves.values())
    assert len(list(proposal.directory.glob('input-*'))) == len(leaves)


@pytest.mark.parametrize('case,reason', [
    ('missing', 'missing-flow-map'), ('omitted', 'missing-flow-map'), ('null-response', 'missing-flow-map'),
    ('baseline', 'baseline-mismatch'), ('source', 'source-mismatch'),
    ('lone-surrogate', 'invalid-flow-map'), ('identity-newline', 'invalid-flow-map'), ('source-newline', 'invalid-flow-map'),
    ('oversize', 'oversize-flow-map'), ('oversize-prompt', 'oversize-flow-map'),
    pytest.param('resume-blocked', 'missing-flow-map', marks=requires_graph_recovery),
])
def test_training_proposal_corroborates_flow_map_block(training_proposal, tmp_path, case, reason):
    proposal = training_proposal
    receipt, leaves = proposal.execute(invalid_map=True)
    assert receipt['status'] == 'failed' and 'outputs' not in receipt
    assert receipt['error'] == 'Required training FlowMap evidence blocked a dependent Agent'
    assert proposal.overlap[0] and list(leaves) == [_FLOW, _DESIGN]
    expected = {'instance': _PROFILE, 'reason': reason, 'producer': proposal.producer}
    assert receipt['flow_map_blocks'] == [expected]
    assert proposal.observed['flow_map_blocks'] == [{**expected, 'reason_state': 'corroborated'}]
    state, task, producer = proposal.state, proposal.task, proposal.producer
    artifact = state.root / 'runs' / producer['run_id'] / 'result.json'
    if reason == 'invalid-flow-map':
        raw = artifact.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == producer['result_sha256']
        original_map = json.loads(json.loads(raw)['artifacts']['response'])
        assert original_map['map'] == (chr(0xd800) if case == 'lone-surrogate' else 'train.py:1 loss -> backward')
        assert original_map['baseline_sha256'] == task['baseline']['raw_sha256']
        assert original_map['source_sha256'] == task['source']['source_sha256']
    if case == 'oversize-prompt':
        flow = run_inspection.inspect_run(state, 'demo', producer['run_id'])['result']['document']
        combined = {'task': task, 'flow_map': json.loads(flow['artifacts']['response']), 'flow_map_producer': producer}
        data = json.dumps(combined, ensure_ascii=False, separators=(',', ':')).encode()
        assert len(data) < 500000 < len(data) + proposal.prompt_bytes
    if case == 'missing':
        path = proposal.directory / 'run.json'
        changed = json.loads(path.read_bytes())
        changed['flow_map_blocks'][0]['reason'] = 'source-mismatch'
        with _altered(path, json.dumps(changed).encode()), pytest.raises(ValueError, match='original producer evidence'):
            proposal.inspect()
        with _hidden(artifact, '.hidden'):
            assert proposal.inspect()['flow_map_blocks'] == [{**expected, 'reason_state': 'receipt-reported'}]
    if case in ('omitted', 'null-response'):
        document = run_inspection.inspect_run(state, 'demo', producer['run_id'])['result']['document']
        assert document['artifacts'] == ({} if case == 'omitted' else {'response': None})
        # Selecting the FlowMap root independently keeps the ordinary Agent schema.
        independent = proposal.definition['nodes'][0]['ref']
        separate = tmp_path / 'standalone-map-manifest'
        pinned = _manifest(state, {**proposal.definition, **independent}, separate)
        failed = graphs.run_graph(state, 'demo', separate, pinned['digest'], {'task': task},
                                  tmp_path / 'standalone-map-graph', 500000, 45)
        assert failed['status'] == 'failed' and 'flow_map_blocks' not in failed
        separate_run, = failed['leaves']
        assert separate_run['status'] == 'failed'
        _assert_response_schema(state, separate_run['run_id'], 'string')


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
    from collections import Counter
    from threading import Barrier, Lock

    from fixtures.workflow_support import imported, leaf

    from ergora.agents.tools import job_tool
    from ergora.agents.workflows import replay
    from ergora.autopilot.coordination import engine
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
            return agents.record_telemetry({"returncode": 1, "status": "failed"}, output, agent_backends.for_binding(binding))
        raw = canonical_json_bytes(result)
        (output / "result.json").write_bytes(raw)
        document = {"returncode": 0, "status": "succeeded", "result_sha256": hashlib.sha256(raw).hexdigest()}
        return agents.record_telemetry(document, output, agent_backends.for_binding(binding))

    monkeypatch.setattr(agents, "invoke", native)
    monkeypatch.setattr(agent_backends.CodexBackend, "check_invocation", lambda self: None)
    standalone = graphs.run_graph(state, "demo", manifest, frozen["digest"], inputs, directory / "graph", 65536, 60,
                                  allowed_tools=["job.local"])
    route = "autopilot"
    autopilot = engine.start_run(state, raw_config={"project": "demo", "goal": inputs["task"], "workflow": root["id"], "mode": "text-only",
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
    assert native_tool.get("result_sha256") == sha(output), (native_tool, standalone.get("error"))
    fixture = {"result": output, "request_sha256": canonical_sha256(inputs["request"]), "attempt": original_id}
    deployment = {"model_revision": "frozen-model", "reasoning_mode": "deliberate", "effort": "high"}
    limits = {"max_prompt_bytes": 65536, "max_concurrency": 4, "tool_results": {"root/measure": fixture},
              "max_leaf_tokens": 32, **deployment}
    route = "replay"
    monkeypatch.setattr(job_tool, "_runner", lambda *_: pytest.fail("Replay dispatched a Job"))

    def send(request):
        if request["instance"] == "root/review":
            assert output["handle"]["uid"] in request["prompt"]
        model_result = {} if fail_review and request["instance"] == "root/review" else result
        assert all(request[key] == value for key, value in deployment.items())
        return {"response": model_result, **deployment, "tokens": 3}

    budget = ObserverBudget(time.monotonic() + 60, 256)
    budget.pin_deployment(deployment)
    checked = workflows.inspect_manifest(manifest, material=True)
    replay_request = replay.ReplayRequest(budget, limits)
    if fail_review:
        with pytest.raises(ValueError, match="summary"):
            replay.run_case(checked, {"ports": inputs}, directory / "replay", replay_request, send=send)
    else:
        replayed = replay.run_case(checked, {"ports": inputs}, directory / "replay", replay_request, send=send)
        assert replayed["outputs"] == standalone["outputs"] == {"result": result, "original": inputs["task"]}
        assert replayed["tools"]["root/measure"]["attempt"] == original_id
        final_id = autopilot["node_states"]["root/finish"]["last_run_id"]
        assert run_inspection.inspect_run(state, "demo", final_id)["result"]["document"] == replayed["outputs"]["result"]
        for attempt in standalone["leaves"]:
            if attempt["instance"] in siblings:
                observed = run_inspection.inspect_run(state, "demo", attempt["run_id"])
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
