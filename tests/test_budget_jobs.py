"""Real job owners and process trees; controlled bodies never call a model."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ergora._paths import IMPORT_ROOT

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Candidate process supervision requires Linux')


def test_fixed_check_runs_without_bytecode_or_site(tmp_path):
    from ergora.execution import verification

    source = tmp_path / 'source'
    source.mkdir()
    (source / 'check.py').write_text('import sys; print(sys.flags.isolated, sys.dont_write_bytecode, sys.flags.no_site)')
    check = {'runtime': {'executable': sys.executable}, 'entrypoint': 'check.py'}
    assert subprocess.check_output(verification.process_command(check, tmp_path)) == b'1 True 1\n'


def _monitor_frame(tmp_path, *, cutoff_seconds=1.25, timeout=1.25):
    runtime = tmp_path / 'runtime'
    folder = runtime / 'processes' / ('af-oracle-' + '8' * 64 + '-' + '9' * 64)
    folder.mkdir(parents=True)
    checkout = tmp_path / 'checkout'
    checkout.mkdir()
    marker = tmp_path / 'child.json'
    finished = tmp_path / 'child-finished'
    command = [sys.executable, '-I', '-S', '-B', '-c',
        'import json,os,time;from pathlib import Path;'
        f'Path({str(marker)!r}).write_text(json.dumps({{"pid":os.getpid(),"started":time.monotonic()}}));'
        f'time.sleep(10);Path({str(finished)!r}).touch()']
    request = {'schema_version': 1, 'name': folder.name, 'checkout': str(checkout),
        'output': str(tmp_path / 'output'), 'command': command, 'writable': False, 'fence': None,
        'timeout': timeout, 'model': None, 'protocol': None, 'policy': None,
        'deadline': {'monotonic': time.monotonic() + cutoff_seconds,
                     'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()},
        'binding': {'kind': 'fixed-text-verification-process',
                    'subject': {'job_sha256': '8' * 64}, 'input_sha256': '2' * 64}}
    (folder / 'request.json').write_text(json.dumps(request))
    return runtime, folder, request, marker, finished


def _run_original_monitor(runtime, folder, *, snapshot_delay: float = 0, admission_delay: float = 0):
    # Only Git's readonly snapshot is controlled; admission, timeout and child
    # stopping use the actual native monitor and its original process group.
    source = '''
import json,sys,time
from pathlib import Path
sys.path.insert(0, NATIVE)
from ergora.execution import process_monitor as process_job
folder = Path(sys.argv[1])
calls = []
def snapshot(path):
    (folder / 'snapshot-observed').touch()
    if not calls: time.sleep(DELAY)
    calls.append(True)
    return ('same', 'same', 'same')
process_job.snapshot = snapshot
actual_environment = process_job.child_environment
def child_environment():
    time.sleep(ADMISSION_DELAY)
    return actual_environment()
process_job.child_environment = child_environment
actual_clock = time.monotonic
clock_reads = []
def clock():
    observed = actual_clock()
    clock_reads.append(observed)
    return observed
process_job.time.monotonic = clock
actual_launch = process_job.subprocess.Popen
def launch(command, **kwargs):
    (folder / 'admission.json').write_text(json.dumps({'monotonic': actual_clock(),
        'sampled_monotonic': clock_reads[-1] if clock_reads else None,
        'timeout': float(command[3])}))
    return actual_launch(command, **kwargs)
process_job.subprocess.Popen = launch
process_job.run(folder)
'''.replace('NATIVE', repr(str(IMPORT_ROOT))).replace(
        'ADMISSION_DELAY', repr(admission_delay)).replace('DELAY', repr(snapshot_delay))
    environment = dict(os.environ, AGENTFLOW_STATE_DIR=str(runtime),
                       AGENTFLOW_CONFIG_DIR=str(runtime.parent / 'config'))
    result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', source, str(folder)],
        env=environment, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads((folder / 'terminal.json').read_bytes())


@pytest.mark.parametrize('delayed_phase', ['snapshot', 'last-admission'])
def test_original_process_monitor_refuses_admission_after_stage_deadline(tmp_path, delayed_phase):
    runtime, folder, request, marker, finished = _monitor_frame(tmp_path)
    request_raw = (folder / 'request.json').read_bytes()
    terminal = _run_original_monitor(runtime, folder,
        **({'snapshot_delay': 1.45} if delayed_phase == 'snapshot' else {'admission_delay': 1.45}))
    assert terminal['returncode'] == 125 and 'deadline' in terminal['detail'].lower()
    assert not marker.exists() and not finished.exists() and not (folder / 'admission.json').exists()
    terminal_raw = (folder / 'terminal.json').read_bytes()
    assert _run_original_monitor(runtime, folder) == terminal
    assert (folder / 'terminal.json').read_bytes() == terminal_raw
    assert (folder / 'request.json').read_bytes() == request_raw
    assert not marker.exists() and not (folder / 'pid.json').exists()


def test_original_process_monitor_preserves_fractional_tail_and_stops_at_original_cutoff(tmp_path):
    runtime, folder, request, marker, finished = _monitor_frame(tmp_path)
    terminal = _run_original_monitor(runtime, folder, snapshot_delay=.6)
    admission = json.loads((folder / 'admission.json').read_bytes())
    assert 0 < admission['timeout'] < 1
    assert admission['timeout'] <= request['deadline']['monotonic'] - admission['sampled_monotonic']
    assert admission['monotonic'] < request['deadline']['monotonic']
    assert marker.exists() and not finished.exists() and terminal['returncode'] != 0
    pid = json.loads((folder / 'pid.json').read_bytes())['pid']
    assert not Path('/proc', str(pid)).exists()
    terminal_raw = (folder / 'terminal.json').read_bytes()
    child_raw = marker.read_bytes()
    assert _run_original_monitor(runtime, folder) == terminal
    assert (folder / 'terminal.json').read_bytes() == terminal_raw and marker.read_bytes() == child_raw

    # A later check shares the original absolute cutoff; the first terminal
    # never grants a fresh interval to another original request.
    successor = folder.with_name('af-oracle-' + '8' * 64 + '-' + 'a' * 64)
    successor.mkdir()
    (successor / 'request.json').write_text(json.dumps({**request, 'name': successor.name}))
    refused = _run_original_monitor(runtime, successor)
    assert refused['returncode'] == 125 and not (successor / 'admission.json').exists()
    assert marker.read_bytes() == child_raw


def test_original_process_monitor_refuses_retired_experiment_before_launch(tmp_path):
    runtime, folder, request, marker, _ = _monitor_frame(tmp_path)
    retired = folder.with_name('af-perf-original-run')
    folder.rename(retired)
    request['name'] = retired.name
    del request['binding'], request['deadline']
    (retired / 'request.json').write_text(json.dumps(request))
    terminal = _run_original_monitor(runtime, retired)
    assert terminal['returncode'] == 125 and 'fixed-check' in terminal['detail']
    assert not marker.exists() and not (retired / 'started.json').exists() and not (retired / 'pid.json').exists()


def test_original_process_monitor_rejects_deadline_from_another_boot(tmp_path):
    runtime, folder, request, marker, finished = _monitor_frame(tmp_path, cutoff_seconds=10)
    request['deadline']['boot_id'] = '0' * 36
    (folder / 'request.json').write_text(json.dumps(request))
    terminal = _run_original_monitor(runtime, folder)
    assert terminal['returncode'] == 125 and 'boot' in terminal['detail'].lower()
    assert not marker.exists() and not finished.exists() and not (folder / 'admission.json').exists()


@pytest.mark.parametrize('boundary', ['sandbox', 'monitor'])
def test_fixed_binding_requires_original_deadline_before_native_admission(tmp_path, boundary):
    runtime, folder, request, marker, finished = _monitor_frame(tmp_path)
    del request['deadline']
    (folder / 'request.json').write_text(json.dumps(request))
    if boundary == 'monitor':
        terminal = _run_original_monitor(runtime, folder)
        assert terminal['returncode'] == 125 and 'deadline' in terminal['detail'].lower()
        assert not (folder / 'started.json').exists() and not (folder / 'admission.json').exists()
        assert not (folder / 'snapshot-observed').exists()
    else:
        source = '''
import json,subprocess,sys
from pathlib import Path
sys.path.insert(0, NATIVE)
from ergora.execution.registered import Blocked,STATE
from ergora.execution.sandbox import Sandbox
request = json.load(sys.stdin)
sandbox = Sandbox.__new__(Sandbox)
sandbox.env = {}
sandbox.probe = lambda: {'available': True}
def forbidden(*args, **kwargs):
    raise AssertionError('A fixed request without its deadline launched a monitor')
subprocess.Popen = forbidden
try:
    sandbox.run(request['name'], Path(request['checkout']), Path(request['output']),
        request['command'], writable=False, timeout=request['timeout'], binding=request['binding'])
except Blocked as error:
    assert 'deadline' in str(error).lower(), str(error)
else:
    raise AssertionError('Fixed process admission omitted its original deadline')
assert not (STATE / 'processes').exists()
'''.replace('NATIVE', repr(str(IMPORT_ROOT)))
        environment = dict(os.environ, AGENTFLOW_STATE_DIR=str(tmp_path / 'sandbox-runtime'),
                           AGENTFLOW_CONFIG_DIR=str(tmp_path / 'config'))
        result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', source], input=json.dumps(request),
            env=environment, capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists() and not finished.exists() and not (folder / 'pid.json').exists()


def test_sandbox_original_deadline_does_not_renew_observation_or_completed_request(tmp_path):
    source = '''
import hashlib,json,subprocess,sys,time
from pathlib import Path
sys.path.insert(0, NATIVE)
from ergora.execution.registered import Blocked,STATE,write
from ergora.execution.sandbox import Sandbox
sandbox = Sandbox.__new__(Sandbox)
sandbox.env = {}
sandbox.probe = lambda: {'available': True}
checkout, output = STATE / 'checkout', STATE / 'output'
ordinary = sandbox.request('ordinary', checkout, output, ['true'], writable=False)
assert ordinary['schema_version'] == 1 and ordinary['name'] == 'ordinary'
assert ordinary['checkout'] == str(checkout.resolve()) and ordinary['output'] == str(output.resolve())
assert ordinary['command'] == ['true'] and ordinary['writable'] is False and ordinary['fence'] is None
assert 'deadline' not in ordinary and 'binding' not in ordinary
deadline = {'monotonic': time.monotonic() - 31,
            'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}
binding = {'kind': 'fixed-text-verification-process', 'subject': {}, 'input_sha256': '4' * 64}
name = 'af-oracle-' + '5' * 64 + '-' + '6' * 64
folder = STATE / 'processes' / name
def forbidden(*args, **kwargs):
    raise AssertionError('An exhausted original observation window launched another monitor')
subprocess.Popen = forbidden
try:
    sandbox.run(name, checkout, output, ['true'], writable=False, binding=binding, deadline=deadline)
except Blocked as error:
    assert 'outcome unknown' in str(error), str(error)
else:
    raise AssertionError('Missing terminal was accepted')
request_raw = (folder / 'request.json').read_bytes()
request = json.loads(request_raw)
assert request['deadline'] == deadline
digest = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True,
    separators=(',', ':'), allow_nan=False).encode()).hexdigest()
write(folder / 'terminal.json', {'name': name, 'returncode': 125,
    'binding': binding, 'request_sha256': digest})
assert sandbox.run(name, checkout, output, ['true'], writable=False,
    binding=binding, deadline=deadline) == 125
assert (folder / 'request.json').read_bytes() == request_raw
assert not (folder / 'started.json').exists() and not (folder / 'pid.json').exists()
'''.replace('NATIVE', repr(str(IMPORT_ROOT)))
    environment = dict(os.environ, AGENTFLOW_STATE_DIR=str(tmp_path / 'runtime'),
                       AGENTFLOW_CONFIG_DIR=str(tmp_path / 'config'))
    result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', source],
        env=environment, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr


def test_original_process_monitor_preserves_started_without_terminal_as_unknown(tmp_path):
    """Controlled lost-monitor record; the actual monitor must not manufacture an outcome."""
    runtime = tmp_path / 'runtime'
    folder = runtime / 'processes' / ('af-oracle-' + '1' * 64 + '-' + '2' * 64)
    folder.mkdir(parents=True)
    marker = tmp_path / 'forbidden-second-body'
    request = {'name': folder.name, 'output': str(tmp_path / 'output'),
        'command': [sys.executable, '-c', f'from pathlib import Path;Path({str(marker)!r}).touch()'],
        'binding': {'kind': 'fixed-text-verification-process', 'subject': {}, 'input_sha256': '2' * 64}}
    request_raw = json.dumps(request).encode()
    started_raw = json.dumps({'name': folder.name, 'binding': request['binding'], 'monitor_pid': 99999999}).encode()
    (folder / 'request.json').write_bytes(request_raw)
    (folder / 'started.json').write_bytes(started_raw)
    code = ('import sys;from pathlib import Path;sys.path.insert(0,'
            + repr(str(IMPORT_ROOT)) + ');'
            'from ergora.execution.process_monitor import run;run(Path(sys.argv[1]))')
    environment = dict(os.environ, AGENTFLOW_STATE_DIR=str(runtime), AGENTFLOW_CONFIG_DIR=str(tmp_path / 'config'))
    for _ in range(2):
        result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', code, str(folder)],
                                env=environment, capture_output=True, text=True, timeout=10)
        assert result.returncode != 0 and 'unknown outcome' in result.stderr
        assert not marker.exists() and not (folder / 'terminal.json').exists()
        assert (folder / 'request.json').read_bytes() == request_raw
        assert (folder / 'started.json').read_bytes() == started_raw


@pytest.mark.parametrize('case', ['stop-first-terminal', 'link-first', 'stop-first-checker',
                                  'spawn-first', 'cross-boot', 'clock-discontinuity', 'rejected-pending-status'])
def test_scoped_candidate_check_launch_and_terminal_boundaries(tmp_path, case):
    """Real scope gate and job owner with controlled order at the last effect."""
    pytest.importorskip('temporalio')
    environment = dict(os.environ, AGENTFLOW_CONFIG_DIR=str(tmp_path / 'config'),
                       AGENTFLOW_STATE_DIR=str(tmp_path / 'runtime'),
                       PYTHONPATH=str(IMPORT_ROOT))
    source = '''
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
import time
from unittest.mock import patch

from ergora.execution import fixed_check_jobs as original
from ergora.execution import process_monitor as process_job
from ergora.execution.registered import CONFIG, STATE
from ergora.storage.file_exchange import publish
from ergora.storage.assets import canonical_sha256 as canonical_sha
from ergora.execution import verification
from ergora.agents import candidate_checks
from ergora.execution import fixed_checks, fixed_check_jobs as jobs
from ergora.runtime import budget_clock
from ergora.storage.assets import manifest_digest

case = sys.argv[1]
home = STATE.parent / 'control'
CONFIG.mkdir()
home.mkdir()
publish(CONFIG / 'adapter.json', {'trusted_receipts': True, **{key: str(STATE / key)
        for key in ('requests', 'receipts', 'artifacts', 'approvals', 'fences')}})
publish(CONFIG / 'platform.json', {'stage_walltime_seconds': 30, 'max_parallel_jobs': 1})
adapter = fixed_checks.check_adapter()
checker = {'text': 'pass\\n', 'sha256': hashlib.sha256(b'pass\\n').hexdigest(), 'executable_bits': 0}
checks = {'test': {'format': 'fixed-text-observations', 'coverage': 'Test the original owner boundary',
    'entrypoint': 'probe.py', 'source': {'files': {'probe.py': checker},
        'digest': manifest_digest({'probe.py': {key: checker[key] for key in ('sha256', 'executable_bits')}})},
    'runtime': verification.runtime_identity(Path(sys.executable)), 'candidate_paths': ['probe.json'],
    'cases': [{'id': 'fixed', 'input': None, 'expected': None}], 'wall_seconds': 8}}
project = {'id': 'demo', 'revision': 1}
registration = 'a' * 64
fixed = verification.snapshot({**project, 'registration': {'sha256': registration, 'definition': {'trusted_checks': checks}}})
source = {'task_id': 'origin', 'run_id': 'original-run', 'candidate_sha': 'b' * 40,
          'export_intent_sha256': 'c' * 64, 'verification_sha256': fixed['sha256'],
          'packet': str(home / 'packet'), 'packet_sha256': 'd' * 64, 'manifest': str(home / 'manifest'),
          'manifest_digest': 'e' * 64, 'instance': 'root/correctness/review', 'wall_seconds': 60, 'cleanup_seconds': 8}
raw = json.dumps(source)
clock = budget_clock.authorize(60)
if case == 'cross-boot':
    clock['boot_id'] = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
if case == 'clock-discontinuity':
    clock['boottime_ns'] += 120_000_000_000
admission = {'schema_version': 1, 'kind': fixed_checks.KIND, 'project': 'demo', 'project_revision': 1,
    'registration_sha256': registration, 'execution': {}, 'repo': str(home / 'repo'), 'control_home': str(home),
    'operation_id': case, 'actor_id': 'fixture-operator', 'request': source, 'request_text': raw,
    'request_file_sha256': hashlib.sha256(raw.encode()).hexdigest(), 'verification': fixed,
    'export_receipt_sha256': 'f' * 64, 'budget': {**clock, 'sha256': canonical_sha(clock)}}
admission['sha256'] = canonical_sha(admission)
context = fixed_checks.check_context(admission)
publish(adapter.path('approvals', context['task_id'] + '.json'), admission)
original_request = asyncio.run(adapter.submit(context))
envelope = {key: original_request[key] for key in ('job_id', 'job_sha256', 'context')}
envelope['schema_version'] = 1
path = adapter.path('requests', context['task_id'] + '/' + context['job_id'] + '.json')
job = jobs.CandidateCheckJob(path, home, envelope)
payload = {'project': project, 'control_home': str(home), 'operation_id': case,
           'job_sha256': envelope['job_sha256'], 'confirm': True}
def operate(operation):
    return asyncio.run(candidate_checks._operate(dict(payload, operation=operation)))
def stop():
    return operate('stop-fixed-check')
def ledger_state():
    with closing(original.ledger()) as db:
        return db.execute('SELECT state FROM jobs WHERE id=?', (job.job_id,)).fetchone()[0]

if case == 'rejected-pending-status':
    status = operate('status-fixed-check')
    assert status['status'] == 'queued' and status['receipt_sha256'] is None
    witness = STATE / 'rejected-envelopes' / (hashlib.sha256(str(path).encode()).hexdigest() + '.json')
    publish(witness, {'request_file': str(path), 'error_type': 'Blocked',
                      'detail': 'Original budget owner failed before attempt publication'})
    before = {path: path.read_bytes() for path in STATE.rglob('*.json')}
    assert operate('status-fixed-check') == status
    strict = dict(payload, operation='status-fixed-check', verify_pending=True)
    try:
        asyncio.run(candidate_checks._operate(strict))
    except original.Blocked as error:
        assert str(error) == 'Original fixed check request was rejected by its executor'
    else:
        raise AssertionError('A rejected original request was admitted as pending')
    assert {path: path.read_bytes() for path in STATE.rglob('*.json')} == before
    assert not (job.folder / 'attempt.json').exists()
    print(case, 'original pending request refused, ordinary historical status retained')
    sys.exit()

if case in ('cross-boot', 'clock-discontinuity'):
    if case == 'cross-boot':
        with patch.object(job, 'finalize', side_effect=InterruptedError('Lost reply before no-body terminal')):
            try:
                job.own()
            except InterruptedError:
                pass
            else:
                raise AssertionError('Original no-body disposition lost its interruption')
        observed = operate('status-fixed-check')
        assert observed['status'] == 'not_started' and observed['body_started'] is False
        assert observed['receipt_sha256'] is None and not job.terminal.exists()
        # Retain the launch reservation and rejection a lost watcher receives.
        with closing(original.ledger()) as db, db:
            db.execute("UPDATE jobs SET state='OWNED' WHERE id=?", (job.job_id,))
        rejected = STATE / 'rejected-envelopes' / (hashlib.sha256(str(path).encode()).hexdigest() + '.json')
        publish(rejected, {'request_file': str(path), 'detail': 'Lost prior owner observation'})
        watcher = subprocess.Popen([sys.executable, '-P', '-c',
            'from pathlib import Path;from ergora.execution.fixed_check_jobs import serve as main;main(Path(' + repr(str(home)) + '))'])
        try:
            deadline = time.monotonic() + 8
            while ledger_state() == 'OWNED':
                assert watcher.poll() is None and time.monotonic() < deadline
                time.sleep(.05)
            assert ledger_state() == 'CANCELLED' and rejected.exists()
        finally:
            if watcher.poll() is None:
                watcher.send_signal(signal.SIGINT)
                watcher.wait(timeout=6)
    terminal = job.run()
    assert terminal['state'] == ledger_state() == 'CANCELLED'
    assert ('across boot' if case == 'cross-boot' else 'clock discontinuity') in terminal['detail']
    status = operate('status-fixed-check')
    assert status['status'] == 'cancelled' and status['body_started'] is False
    assert status['cleanup_confirmed'] is None
    assert not any((job.folder / name).exists() for name in ('attempt.json', 'owner.json', 'body', 'stopped.json'))
    raw_witness = (job.folder / 'not-started.json').read_bytes()
    assert job.run() == terminal and (job.folder / 'not-started.json').read_bytes() == raw_witness
    assert not list((STATE / 'processes').glob('*'))
    print(case, terminal['state'], 'no body and original ledger released')
    sys.exit()

if case in ('stop-first-terminal', 'link-first'):
    job.cancelled = False
    job.session = original.claim(job.job_id, envelope['job_sha256'])
    receipt = job._receipt('SUCCEEDED', 'Controlled collected success for the publication boundary')
    if case == 'stop-first-terminal':
        write = jobs.write
        def stop_before_gate(path, value):
            write(path, value)
            if path.parent.name == 'finalizations' and not job.fence.exists():
                assert stop()['stop_requested']
                assert not job.terminal.exists()
        with patch.object(jobs, 'write', side_effect=stop_before_gate):
            result = job.finalize(receipt)
        assert result['state'] == ledger_state() == 'CANCELLED' and job.fence.exists()
    else:
        entered = Event()
        gate = candidate_checks.candidate_check_gate
        link = os.link
        @contextmanager
        def entering(fence):
            entered.set()
            with gate(fence):
                yield
        # The synthetic receipt isolates the publication guard. Its full report
        # validation is exercised by the real CLI candidate-check fixture.
        async def observe_receipt(*args):
            return job.read_published_terminal()
        with ThreadPoolExecutor(max_workers=1) as pool:
            stops = []
            def pause_link(source_path, target_path, **kwargs):
                if target_path == job.terminal:
                    stops.append(pool.submit(stop))
                    assert entered.wait(3) and not job.fence.exists() and not job.terminal.exists()
                    assert not stops[0].done()
                return link(source_path, target_path, **kwargs)
            with patch.object(candidate_checks, 'candidate_check_gate', entering), \
                 patch.object(candidate_checks, '_status', observe_receipt), patch.object(jobs.os, 'link', pause_link):
                result = job.finalize(receipt)
                assert stops[0].result(5) == receipt
        assert result == job.read_published_terminal() == receipt and ledger_state() == 'SUCCEEDED'
        assert not job.fence.exists()
    print(case, result['state'], 'scope gate ordered stop and publication')
    sys.exit()

subject = fixed_checks.check_subject(envelope)
binding = verification.process_binding({'subject': subject})
name = verification.process_name(binding)
folder = STATE / 'processes' / name
checkout = job.workspace / 'checkout'
checkout.mkdir(parents=True)
marker = STATE / 'child-marker'
command = [sys.executable, '-I', '-S', '-c', 'import signal,sys;from pathlib import Path;'
           'Path(sys.argv[1]).write_text("started");signal.pause()', str(marker)]
publish(folder / 'request.json', {'schema_version': 1, 'name': name, 'checkout': str(checkout),
    'output': str(job.workspace / 'output'), 'command': command, 'writable': False, 'fence': str(job.fence),
    'timeout': 8, 'model': None, 'protocol': None, 'policy': None, 'binding': binding,
    'deadline': {'monotonic': time.monotonic() + 12, 'boot_id': clock['boot_id']}})
if case == 'stop-first-checker':
    original_gate = process_job.candidate_check_gate
    @contextmanager
    def stop_before_gate(fence):
        assert stop()['stop_requested'] and not marker.exists()
        with original_gate(fence):
            yield
    with patch.object(process_job, 'snapshot', return_value=('same', '', 'none')), \
         patch.object(process_job, 'candidate_check_gate', stop_before_gate), \
         patch.object(process_job.subprocess, 'Popen', side_effect=AssertionError('Stopped checker spawned')):
        process_job.run(folder)
    assert not marker.exists() and not (folder / 'pid.json').exists()
    assert 'Cancelled at original last process admission' in fixed_checks.read_record(folder / 'terminal.json')['detail']
else:
    entered = Event()
    gate = candidate_checks.candidate_check_gate
    real_popen = subprocess.Popen
    @contextmanager
    def entering(fence):
        entered.set()
        with gate(fence):
            yield
    with ThreadPoolExecutor(max_workers=1) as pool:
        stops = []
        def pause_launch(argv, **kwargs):
            stops.append(pool.submit(stop))
            assert entered.wait(3) and not job.fence.exists() and not marker.exists() and not stops[0].done()
            child = real_popen(argv, **kwargs)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not marker.exists() and child.poll() is None:
                time.sleep(.01)
            assert marker.read_text() == 'started' and not job.fence.exists()
            return child
        with patch.object(process_job, 'snapshot', return_value=('same', '', 'none')), \
             patch.object(candidate_checks, 'candidate_check_gate', entering), \
             patch.object(process_job.subprocess, 'Popen', pause_launch):
            process_job.run(folder)
            assert stops[0].result(5)['stop_requested']
    assert fixed_checks.read_record(folder / 'terminal.json')['detail'] == 'Cancellation fence observed'
print(case, 'scope gate ordered stop and native Popen')
'''
    result = subprocess.run([sys.executable, '-P', '-c', source, case], env=environment,
                            capture_output=True, text=True, timeout=22)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_check_runs_registered_oracle_and_rereads_original_receipt(registration, tmp_path):
    import hashlib

    from fixtures.candidate_archive import save_export
    from fixtures.presets_support import install_fixed_check_reviewer
    from fixtures.registrations_support import fixed_checks
    from fixtures.workflow_support import grant

    from ergora.agents.checks import check_operations
    from ergora.configuration.verification import snapshot
    from ergora.definitions import workflows
    from ergora.execution.sandbox import container_identity
    from ergora.review import packets

    boundary = container_identity()
    if boundary is None:
        pytest.skip('Real process execution requires an acknowledged container boundary')
    state, definition = registration
    repo = Path(definition['repo'])
    base = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    (repo / 'src').mkdir()
    (repo / 'src/config.json').write_text('{"nodes":[{"id":"a"}],"edges":[]}')
    subprocess.run(['git', '-C', str(repo), 'add', 'src'], check=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.org',
                    'commit', '-m', 'candidate'], check=True, capture_output=True)
    execution = definition['execution']
    definition['trusted_checks'] = fixed_checks(execution['installation'])
    exported = save_export(state, definition)
    config, runtime = (Path(execution[key]) for key in ('config_directory', 'state_directory'))
    (config / 'adapter.json').write_text(json.dumps({'trusted_receipts': True, **{
        key: str(runtime / key) for key in ('approvals', 'receipts', 'fences', 'artifacts', 'requests')}}))
    (config / 'platform.json').write_text(json.dumps({'stage_walltime_seconds': 30, 'max_parallel_jobs': 1,
        'current_container_trust_acknowledged': True, 'container_boundary': boundary}))
    requirements = tmp_path / 'requirements.md'
    requirements.write_text('Check the registered configuration.')
    packet, manifest = tmp_path / 'packet', tmp_path / 'manifest'
    packet_sha = packets.prepare(repo, repository_id='demo', base=base, head=exported['candidate_sha'],
                                 requirements=requirements, destination=packet)['packet_sha256']
    reviewer = install_fixed_check_reviewer(state, tmp_path)['definition']
    frozen = workflows.prepare_manifest(state.root, reviewer['id'], reviewer['version'], grant(), manifest)
    verification = snapshot(state.project('demo'))
    assert verification is not None
    source = {'task_id': 'new-task', 'run_id': exported['run_id'], 'candidate_sha': exported['candidate_sha'],
              'export_intent_sha256': exported['intent_sha256'], 'verification_sha256': verification['sha256'],
              'packet': str(packet), 'packet_sha256': packet_sha, 'manifest': str(manifest),
              'manifest_digest': frozen['digest'], 'instance': 'root/review', 'wall_seconds': 60, 'cleanup_seconds': 10}
    request = tmp_path / 'check.json'
    request.write_text(json.dumps(source))
    digest = hashlib.sha256(request.read_bytes()).hexdigest()
    wrong = tmp_path / 'unrelated.json'
    wrong.write_text(json.dumps({**source, 'candidate_sha': base}))
    with pytest.raises(ValueError, match='exact already exported candidate'):
        check_operations.authorize_candidate_check(state, 'demo', 'wrong', 1, wrong,
            hashlib.sha256(wrong.read_bytes()).hexdigest(), confirm=True)
    assert not list((runtime / 'requests/fixed-candidate-check').glob('*/*.json'))
    job = check_operations.authorize_candidate_check(state, 'demo', 'check', 1, request, digest, confirm=True)
    assert job['status'] == 'queued'
    path, = (runtime / 'requests/fixed-candidate-check').glob('*/*.json')
    receipt = check_operations.worker(state, 'demo', path)
    assert receipt and receipt['state'] == 'SUCCEEDED', receipt
    observed = check_operations.candidate_check_status(state, 'demo', 'check', job_sha256=job['job_sha256'])
    assert observed['cleanup_confirmed'] and observed['candidate_sha'] == exported['candidate_sha']
    assert observed['fixed_results_sha256'] == receipt['artifacts'][0]['sha256']


def test_retry_windows_sharing_handles_crt_eacces_without_winerror(monkeypatch):
    import errno

    from ergora.runtime.jobs import local_worker

    monkeypatch.setattr(local_worker.os, 'name', 'nt')
    monkeypatch.setattr(local_worker.time, 'sleep', lambda _: None)

    calls = 0

    def open_after_crt_eacces():
        nonlocal calls
        calls += 1
        if calls < 3:
            raise PermissionError(errno.EACCES, 'Permission denied', 'result.json')
        return 'ok'

    assert local_worker.retry_windows_sharing(open_after_crt_eacces) == 'ok'
    assert calls == 3

    def non_retryable_winerror():
        class SharingError(PermissionError):
            winerror = 999

        raise SharingError(errno.EACCES, 'Other', 'result.json')

    with pytest.raises(PermissionError):
        local_worker.retry_windows_sharing(non_retryable_winerror)
