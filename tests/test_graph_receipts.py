import asyncio
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fixtures.workflow_support import sha as receipt_identity

from ergora._paths import IMPORT_ROOT
from ergora.evidence import agent_sources
from ergora.graph.frozen_plan import check_intent as receipt_check_intent
from ergora.graph.frozen_plan import check_receipt as receipt_check_receipt
from ergora.graph.frozen_plan import validate_tasks as receipt_validate_tasks
from ergora.graph.receipt_fields import update_attempt as receipt_update_attempt
from ergora.graph.wake_evidence import readback_grant as receipt_readback_grant
from ergora.graph.wake_evidence import readback_id as receipt_readback_id
from ergora.graph.wake_evidence import receipt_recovery_activity as receipt_receipt_recovery_activity
from ergora.graph.wake_evidence import receipt_recovery_id as receipt_receipt_recovery_id
from ergora.runtime.process import process_identity
from ergora.storage.state import State

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Linux CI for the Unix local operator entry')


def plan_file(path, expiry, **fields):
    value = {'schema_version': 1, 'goal': 'Keep the fixed baseline', 'acceptance': 'Read the original plan',
             'evidence_format': 'original Temporal History', 'baseline_commit': 'f' * 40,
             'limits': {'expires_at': expiry}, **fields}
    raw = json.dumps(value).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def files(root):
    return {str(item.relative_to(root)): item.read_bytes() for item in root.rglob('*') if item.is_file()}


def test_original_campaign_configuration_survives_tool_retirement(registration):
    from ergora.configuration import projects, registrations
    from ergora.graph.receipt_fields import require_check_project

    state, definition = registration
    project = registrations.register(state, definition, 0)
    scheduler = {"tool": "temporal", "address": "localhost:7233", "namespace": "default", "task_queue": "original"}
    project["bindings"].update(scheduler=scheduler, optimizer={"tool": "gepa", "proposer_argv": ["original"]})
    with state.connect() as db:
        db.execute("UPDATE projects SET document=? WHERE id=?", (json.dumps(project), project["id"]))
        db.execute("INSERT INTO optimizations VALUES (?, ?, ?)", ("original", project["id"], '{"score":7}'))
    original = projects.effective_configuration(project)
    del original["sha256"]
    for layer in ("scheduler", "optimizer"):
        assert original["layers"][layer]["validation"]["valid"] is False
        original["layers"][layer]["validation"] = {"valid": True}
    opening = {"project": project["id"], "project_revision": project["revision"], "plan": {},
               "registration": registrations.publication_identity(state.root, project),
               "scheduler": scheduler, "configuration_sha256": receipt_identity(original)}
    reopened = State(state.root)
    assert require_check_project(reopened, opening) == project
    with reopened.connect() as db:
        assert db.execute("SELECT document FROM optimizations WHERE id='original'").fetchone()[0] == '{"score":7}'
    project["bindings"]["optimizer"]["proposer_argv"] = ["changed"]
    with reopened.connect() as db:
        db.execute("UPDATE projects SET document=? WHERE id=?", (json.dumps(project), project["id"]))
    with pytest.raises(ValueError, match="changed"):
        require_check_project(reopened, opening)


def test_campaign_fixed_task_plan_checks_exact_dag_and_source():
    from ergora.graph.frozen_plan import validate_tasks
    from ergora.graph.receipt_fields import FIXED_TASK_SOURCE

    source: dict[str, object] = dict.fromkeys(FIXED_TASK_SOURCE, 'a' * 64)
    source.update(project_revision=7, candidate_sha='a' * 40, operation_id='check',
                  job_id='check-' + 'a' * 40 + '-' + 'b' * 24)
    first = {'task_id': 'first', 'depends_on': [], 'source': source}
    second = {'task_id': 'second', 'depends_on': ['first'], 'source': source}
    validate_tasks([second, first])
    with pytest.raises(ValueError, match='cycle'):
        validate_tasks([{**first, 'depends_on': ['second']}, second])
    with pytest.raises(ValueError, match='absent'):
        validate_tasks([second])
    with pytest.raises(ValueError, match='unique'):
        validate_tasks([first, first])
    with pytest.raises(ValueError, match='exact original'):
        validate_tasks([{**first, 'source': {**source, 'project_revision': True}}])

    pending = {key: value for key, value in source.items() if key not in ('receipt_sha256', 'fixed_results_sha256')}
    validate_tasks([{**first, 'source': {**pending, 'pending': True}}])
    with pytest.raises(ValueError, match='exact original'):
        validate_tasks([{**first, 'source': {**source, 'pending': True}}])
    with pytest.raises(ValueError, match='exact original'):
        validate_tasks([{**first, 'source': {**pending, 'pending': 1}}])


def _goal_plan_fields(revision):
    from ergora.graph.receipt_fields import FIXED_TASK_SOURCE

    source: dict[str, object] = dict.fromkeys(FIXED_TASK_SOURCE, 'a' * 64)
    source.update(project_revision=revision, candidate_sha='a' * 40, operation_id='check',
                  job_id='check-' + 'a' * 40 + '-' + 'b' * 24)
    return {
        'goal_policy': {'parent_task_id': 'goal'},
        'tasks': [{'task_id': 'check', 'depends_on': [], 'source': source}],
        'acceptance_contracts': [{
            'parent_task_id': 'goal', 'contract_revision': 1, 'authority_version': 1,
            'authorized_deciders': ['reviewer'], 'declared_obligations': [],
            'allow_negative_work_unit_closure': False, 'allow_legitimate_negative_closure': False,
            'task_ids': ['check'], 'required_work_units': ['check'],
        }],
    }


def test_campaign_goal_policy_requires_a_bound_fixed_check(tmp_path):
    from ergora.graph.receipts import read_plan

    path = tmp_path / 'goal.json'
    expiry = int(time.time()) + 120
    fields = _goal_plan_fields(2)
    sha = plan_file(path, expiry, **fields)
    assert read_plan(path, sha)['goal_policy'] == {'parent_task_id': 'goal'}

    for overrides, message in (
        ({'goal_policy': {'parent_task_id': 'other'}}, 'selected frozen acceptance contract'),
        ({'acceptance_contracts': [{**fields['acceptance_contracts'][0], 'required_work_units': []}]},
         'must require the original fixed-check work unit'),
        ({'tasks': [*fields['tasks'], {**fields['tasks'][0], 'task_id': 'extra'}]},
         'requires one manually observed fixed-check task'),
    ):
        changed = plan_file(path, expiry, **{**fields, **overrides})
        with pytest.raises(ValueError, match=message):
            read_plan(path, changed)


def test_fixed_check_publisher_uses_only_leaf_acceptance_authority(tmp_path):
    from ergora.graph.receipts import read_plan

    path, expiry = tmp_path / 'goal.json', int(time.time()) + 120
    fields = _goal_plan_fields(2)
    contract = fields['acceptance_contracts'][0]
    contract['fixed_check_publisher'] = {'name': 'build', 'secret_env': 'BUILD_SECRET', 'task_id': 'check'}
    assert read_plan(path, plan_file(path, expiry, **fields))['acceptance_contracts'] == [contract]
    for change, reason in (
        ({'authorized_deciders': ['publisher:build']}, 'outside authorized_deciders'),
        ({'declared_obligations': ['followup']}, 'standalone manually observed fixed-check contract'),
        ({'required_human_approval': {'approver': 'operator', 'plan_sha256': 'a' * 64, 'candidate_sha': 'a' * 40}},
         'standalone manually observed fixed-check contract'),
    ):
        sha = plan_file(path, expiry, **{**fields, 'acceptance_contracts': [{**contract, **change}]})
        with pytest.raises(ValueError, match=reason):
            read_plan(path, sha)


def test_campaign_one_pending_readback_window_is_frozen():
    from ergora.graph.frozen_plan import validate_plan
    from ergora.graph.receipt_fields import FIXED_TASK_LOCATOR

    source: dict[str, object] = dict.fromkeys(FIXED_TASK_LOCATOR, 'a' * 64)
    source.update(project_revision=7, candidate_sha='b' * 40, operation_id='check', pending=True,
                  job_id='check-' + 'a' * 40 + '-' + 'b' * 24)
    task = {'task_id': 'wait', 'depends_on': [], 'source': source, 'readback': {'due_at': 99, 'deadline_at': 100}}
    plan = {'schema_version': 1, 'goal': 'Bound one read', 'acceptance': 'Read original evidence',
            'baseline_commit': 'c' * 40, 'evidence_format': 'fixed-check', 'limits': {'expires_at': 100}, 'tasks': [task]}
    validate_plan(plan)
    with pytest.raises(ValueError, match='one original readback window'):
        validate_plan({**plan, 'tasks': [task, {**task, 'task_id': 'other'}]})
    with pytest.raises(ValueError, match='original expiry'):
        validate_plan({**plan, 'limits': {'expires_at': 99}})
    with pytest.raises(ValueError, match='one original readback window'):
        validate_plan({**plan, 'tasks': [{**task, 'readback': {'due_at': 100, 'deadline_at': 100}}]})
    pinned = {key: value for key, value in source.items() if key != 'pending'}
    pinned.update(receipt_sha256='d' * 64, fixed_results_sha256='e' * 64)
    with pytest.raises(ValueError, match='explicitly pending'):
        validate_plan({**plan, 'tasks': [{**task, 'source': pinned}]})
    recipient = {'session_id': 'root', 'parent_run_id': 'parent', 'intent_id': 'next',
                 'prompt': 'Use the original evidence', 'timeout_seconds': 60}
    validate_plan({**plan, 'tasks': [{**task, 'recipient': recipient}]})
    with pytest.raises(ValueError, match='requires the selected common fixed-check wake'):
        validate_plan({**plan, 'tasks': [{**task, 'recipient': recipient, 'recover_fixed_check_receipt': True}]})
    with pytest.raises(ValueError, match='selected original timed readback'):
        validate_plan({**plan, 'tasks': [{key: value for key, value in task.items() if key != 'readback'} | {'recipient': recipient}]})
    for change in ({'timeout_seconds': True}, {'intent_id': '../other'}, {'prompt': ' '}):
        with pytest.raises(ValueError, match='exact session, parent, intent, prompt and bounded timeout'):
            validate_plan({**plan, 'tasks': [{**task, 'recipient': {**recipient, **change}}]})


def test_campaign_assignment_binds_one_generation_and_two_explicit_tasks():
    from copy import deepcopy

    from ergora.graph.frozen_plan import validate_plan
    from ergora.graph.receipt_fields import FIXED_TASK_LOCATOR
    from ergora.graph.wake_evidence import assignment_intent

    source: dict[str, object] = dict.fromkeys(FIXED_TASK_LOCATOR, 'a' * 64)
    source.update(project_revision=7, candidate_sha='b' * 40, operation_id='check', pending=True,
                  job_id='check-' + 'a' * 40 + '-' + 'b' * 24)
    recipient = {'session_id': 'first', 'parent_run_id': 'first', 'intent_id': 'result',
                 'prompt': 'Read the result', 'timeout_seconds': 60}
    waiting = {'task_id': 'wait', 'depends_on': [], 'source': source, 'recipient': recipient,
               'readback': {'due_at': 99, 'deadline_at': 100}}
    independent = {'task_id': 'next', 'recipient': {**recipient, 'session_id': 'second',
                   'parent_run_id': 'second', 'intent_id': 'independent', 'timeout_seconds': 10}}
    assignee = {'role': 'performance-analyst', 'generation': 3}
    plan = {'schema_version': 1, 'goal': 'Hold the original Job', 'acceptance': 'Do independent work',
            'baseline_commit': 'c' * 40, 'evidence_format': 'fixed-check', 'limits': {'expires_at': 100},
            'tasks': [waiting], 'assignment': {'assignee': assignee, 'waiting_task_id': 'wait', 'next_task': independent}}
    validate_plan(plan)
    successor = {'parent_task_id': 'followup', 'obligation_id': 'review', 'scope': 'original review'}
    bound = deepcopy(plan)
    bound['assignment']['next_task']['successor'] = successor
    with pytest.raises(ValueError, match='declared acceptance obligation'):
        validate_plan(bound)
    bound['acceptance_contracts'] = [{
        'parent_task_id': 'followup', 'contract_revision': 1, 'authority_version': 4,
        'authorized_deciders': ['orchestrator'], 'declared_obligations': ['review'],
        'allow_negative_work_unit_closure': True, 'allow_legitimate_negative_closure': False,
    }]
    validate_plan(bound)
    original = assignment_intent({'workflow_id': 'original', 'plan': plan}, 'run', {'task_id': 'wait'})
    assert original['task_id'] == 'next' and original['source']['waiting_task_id'] == 'wait'
    assert original['expires_at'] == plan['limits']['expires_at']
    for key, values, message in (
        ('assignment', {'waiting_task_id': 'missing'}, 'original selected waiting task'),
        ('assignee', {'generation': True}, 'permission generation'),
        ('next_task', {'task_id': 'wait'}, 'distinct independent task ID'),
        ('recipient', {'session_id': 'first'}, 'separately selected native session'),
        ('recipient', {'timeout_seconds': 0}, 'bounded timeout'),
    ):
        changed = deepcopy(plan)
        node = {'assignment': changed['assignment'], 'assignee': changed['assignment']['assignee'],
                'next_task': changed['assignment']['next_task'],
                'recipient': changed['assignment']['next_task']['recipient']}[key]
        node.update(values)
        with pytest.raises(ValueError, match=message):
            validate_plan(changed)


def test_campaign_assignment_rejects_two_registrations_for_one_native_thread():
    from ergora.graph.wake_evidence import require_assignment_bindings

    role = 'performance-analyst'
    first = {'role': role, 'native_id': '00000000-0000-4000-8000-000000000001',
             'context_digest': 'a'*64, 'payload_sha256': 'b'*64, 'source_executable': '/source',
             'payload_executable': '/payload', 'device': 1, 'inode': 2, 'size': 3}
    second = {**first, 'native_id': '00000000-0000-4000-8000-000000000002'}
    require_assignment_bindings(first, second, role)
    with pytest.raises(ValueError, match='distinct native threads'):
        require_assignment_bindings(first, {**first, 'context_digest': 'c'*64}, role)
    with pytest.raises(ValueError, match='one frozen assignee'):
        require_assignment_bindings(first, {**second, 'role': 'reviewer'}, role)


@pytest.mark.parametrize('history', ('absent', 'contradictory', 'different', 'exact'))
def test_assignment_recipient_requires_its_original_wait_and_schedule_before_reservation(monkeypatch, history):
    pytest.importorskip('temporalio')
    from ergora.agents.sessions import recipient

    first = {'task_id': 'waiting', 'source': {'pending': True}, 'readback': {}, 'recipient': {}}
    next_task = {'task_id': 'independent'}
    opening = {'plan': {'tasks': [first], 'assignment': {'next_task': next_task}}}
    intent = {'source': {}, 'task_id': 'independent', 'wake_id': 'codex-assignment:original'}
    wait = {'intent': {'task_id': 'waiting'}, 'attempt': {'update_id': 'original-wait'}}
    delivered = []
    files = object()

    def saved_wait(selected, original_opening, start, run_id):
        assert (selected, original_opening, start, run_id) == (files, opening, 'attempt', 'run')
        return wait

    async def read_history(commands, *, independent):
        assert independent and commands == (wait,)
        return {'absent': None, 'contradictory': {'status': 'contradictory'},
                'different': {'intent': {**intent, 'wake_id': 'codex-assignment:another'}},
                'exact': {'intent': intent, 'status': 'scheduled'}}[history]

    worker = recipient.CodexRecipient(files, opening, 'attempt', 'run', read_wake_history=read_history)
    monkeypatch.setattr(recipient, 'assignment_wait', saved_wait)
    monkeypatch.setattr(worker, '_deliver', delivered.append)
    if history == 'exact':
        asyncio.run(worker._deliver_verified(intent))
        assert delivered == [intent]
    else:
        with pytest.raises(ValueError, match='lacks its verified original waiting Update and schedule'):
            asyncio.run(worker._deliver_verified(intent))
        assert not delivered


def test_recipient_gate_launch_rejects_an_unknown_run(registration):
    from ergora.agents.sessions.recipient_gate import RecipientGate
    from ergora.configuration import registrations
    from ergora.graph.receipts import CampaignFiles

    state, definition = registration
    project = registrations.register(state, definition, 0)
    gate = RecipientGate.__new__(RecipientGate)
    gate.files = CampaignFiles(state.root, project['id'], 'original')
    command = [*gate.command_prefix('missing-run', 0), 'codex', 'resume', 'original-thread', '-']
    result = subprocess.run(command, cwd=state.root, env={**os.environ, 'PYTHONPATH': str(IMPORT_ROOT)},
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert result.stderr.strip() == 'Unknown agent run in this project'


def test_recipient_gate_obeys_the_same_native_cutoff_during_campaign_lock_contention(tmp_path, monkeypatch):
    from ergora.agents.sessions.recipient_gate import RecipientBlocked, RecipientGate
    from ergora.runtime import budget_clock
    from ergora.storage.state import file_lock

    lock = tmp_path / 'campaign.lock'
    gate = RecipientGate.__new__(RecipientGate)
    gate.files = SimpleNamespace(lock=lock)
    monkeypatch.setattr(gate, 'blocker', lambda: None)
    monkeypatch.setattr(gate, 'remaining', lambda: 120)
    saved_clock = {'original': True}
    for partial in ({'native_clock': saved_clock}, {'native_timeout': 1}):
        with pytest.raises(ValueError, match='clock and timeout must be supplied together'):
            gate.require_open(**partial)
    allowances = iter((0.5, 0))

    def original_remaining(clock, timeout):
        assert clock is saved_clock and timeout == 1
        return next(allowances)

    monkeypatch.setattr(budget_clock, 'remaining', original_remaining)
    with (
        file_lock(lock, blocking=False),
        pytest.raises(RecipientBlocked, match='native_turn_expired'),
        gate.admission(native_clock=saved_clock, native_timeout=1),
    ):
        pytest.fail('A contended launch cannot enter after its native turn cutoff')


def test_assignment_launch_refuses_authority_changed_during_executable_preparation(tmp_path, monkeypatch):
    import fcntl
    from contextlib import contextmanager

    from ergora.agents.sessions import recipient_gate
    from ergora.runtime import budget_clock
    from ergora.storage.state import file_lock

    home = tmp_path
    storage = home / 'runs'
    storage.mkdir()
    folder = storage / 'original.session-turn'
    owner = {'pid': os.getpid(), 'boot_id': 'test-boot', 'start_ticks': '1'}
    executable = home / 'inert-file'
    executable.write_bytes(b'ordinary data for the inert launch hook')
    details = executable.stat()
    state = SimpleNamespace(root=home)
    gate = recipient_gate.RecipientGate.__new__(recipient_gate.RecipientGate)
    gate.binding = {'role': 'performance-analyst', 'native_id': 'original-thread', 'context_digest': 'original-context',
                    'source_executable': str(executable), 'payload_executable': str(executable),
                    'device': details.st_dev, 'inode': details.st_ino}
    role = gate.binding['role']
    gate.opening = {'project_revision': 10, 'plan': {'assignment': {'assignee': {'role': role, 'generation': 7},
                                                                  'next_task': {'task_id': 'assigned'}}}}
    gate.declaration = {'session_id': 'old-session', 'parent_run_id': 'parent', 'intent_id': 'old-intent',
                        'prompt': 'use original result', 'timeout_seconds': 30}
    gate.reference = {'campaign': 'original-campaign'}
    gate.attempt = {'native_run_id': 'original'}
    gate.files = SimpleNamespace(lock=home / 'campaign.lock')
    request = {'session': {'id': gate.declaration['session_id']}, 'native_id': gate.binding['native_id'],
               'context_digest': gate.binding['context_digest'], 'submitted': gate.submission(),
               'clock': budget_clock.authorize(30), 'timeout': 30}
    saved = {'request_sha256': agent_sources.sha(request), 'role': role}
    recorded = {'request_sha256': saved['request_sha256'], 'identity': owner}
    generations = []
    current = 7
    effects = []

    def project(actual_state, opening):
        assert actual_state is state and opening is gate.opening
        generations.append(current)
        return {'revision': 10, 'native_authority_revisions': {role: current}}

    @contextmanager
    def prepare_payload(clock, timeout):
        nonlocal current
        assert clock is request['clock'] and timeout == request['timeout']
        current = 8
        with executable.open('rb') as data:
            yield data.fileno()

    def inert_exec(*args):
        effects.append(args)
        pytest.fail('A stale assignment reached the inert launch hook')

    monkeypatch.setattr(recipient_gate, 'State', lambda root, *, read_only: state)
    monkeypatch.setattr(agent_sources, 'record', lambda *args: saved)
    monkeypatch.setattr(agent_sources, 'turn_folder', lambda *args: folder)
    monkeypatch.setattr(agent_sources, 'packet', lambda path, *args: request if path == folder else recorded)
    monkeypatch.setattr(process_identity, 'identity', lambda pid: owner)
    monkeypatch.setattr(recipient_gate.RecipientGate, 'load', lambda *args: gate)
    monkeypatch.setattr(recipient_gate, 'require_check_project', project)
    monkeypatch.setattr(gate, 'leased_payload', prepare_payload)
    monkeypatch.setattr(gate, 'blocker', lambda: None)
    monkeypatch.setattr(fcntl, 'fcntl', lambda fd, command: fcntl.F_RDLCK)
    monkeypatch.setattr(os, 'execve', inert_exec)
    monkeypatch.setattr(os, 'supports_fd', os.supports_fd | {inert_exec})
    with (
        file_lock(storage / 'old-session.session.lock', blocking=False) as lock,
        pytest.raises(ValueError, match='permission generation changed'),
    ):
        recipient_gate._exec(str(home), 'demo', 'original', lock.fileno(),
                             [str(executable), 'resume', request['native_id'], '-'])
    assert generations == [7, 8] and effects == []


@contextmanager
def _recipient_lease_file(installed, approved):
    import ctypes
    import errno
    import fcntl
    from pathlib import Path

    from ergora.agents.sessions.recipient_gate import RecipientGate

    installed.write_bytes(approved)
    with installed.open('rb') as stream:
        try:
            fcntl.fcntl(stream, fcntl.F_SETLEASE, fcntl.F_RDLCK)
        except OSError as error:
            if error.errno not in (errno.EINVAL, errno.EOPNOTSUPP):
                raise
        else:
            fcntl.fcntl(stream, fcntl.F_SETLEASE, fcntl.F_UNLCK)
            yield installed, ()
            return

    # Network filesystems may not provide Linux leases. Check the actual refusal
    # there, then exercise the same kernel lease and write-open on an anonymous inode.
    gate = RecipientGate.__new__(RecipientGate)
    gate.binding = {'payload_executable': str(installed)}
    gate.require_open = lambda **kwargs: None
    with pytest.raises(ValueError) as refused, gate.leased_payload({}, 1):
        pytest.fail('An unleased executable reached the launch boundary')
    assert isinstance(refused.value.__cause__, OSError)
    fd = ctypes.CDLL(None, use_errno=True).memfd_create(b'recipient-lease', 1)
    if fd < 0:
        raise OSError(ctypes.get_errno(), 'Cannot create anonymous lease fixture')
    with os.fdopen(fd, 'wb') as output:
        output.write(approved)
        handle = os.open(f'/proc/self/fd/{fd}', os.O_PATH)
    try:
        yield Path(f'/proc/self/fd/{handle}'), (handle,)
    finally:
        os.close(handle)


def test_recipient_write_open_breaks_the_lease_and_kills_its_original_gate(tmp_path):
    approved = b'approved original executable bytes'
    with _recipient_lease_file(tmp_path / 'codex', approved) as (installed, handles):
        _break_recipient_lease(installed, handles, approved)


def _break_recipient_lease(installed, handles, approved):
    import select

    metadata = installed.stat()
    binding = {'payload_sha256': hashlib.sha256(approved).hexdigest(), 'payload_executable': str(installed),
               'device': metadata.st_dev, 'inode': metadata.st_ino, 'size': len(approved)}
    helper = '''
import json, os, sys
from contextlib import nullcontext
from unittest.mock import patch
from ergora.agents.sessions.recipient_gate import RecipientGate
gate = RecipientGate.__new__(RecipientGate)
gate.binding = json.loads(sys.argv[1])
gate.require_open = lambda **kwargs: None
# An anonymous file has no ordinary directory entry. Supply just its opened
# descriptor. The real gate owns identity, contents, lease and break signal.
opening = nullcontext()
if len(sys.argv) > 2:
    reader = os.open(gate.binding['payload_executable'], os.O_RDONLY | os.O_CLOEXEC)
    opening = patch.object(os, 'open', return_value=reader)
with opening, gate.leased_payload({}, 1):
    print('leased exact bytes', flush=True)
    sys.stdin.read()
'''
    child = subprocess.Popen([sys.executable, '-P', '-c', helper, json.dumps(binding), *map(str, handles)],
                             pass_fds=handles, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert child.stdout is not None
        assert select.select([child.stdout], [], [], 10)[0] and child.stdout.readline() == b'leased exact bytes\n'
        try:
            changed = os.open(installed, os.O_WRONLY | os.O_NONBLOCK)
        except BlockingIOError:
            pass
        else:
            os.close(changed)
        assert child.wait(timeout=10) == -signal.SIGKILL
        with installed.open('ab') as changed:
            changed.write(b'different same-inode bytes')
        assert installed.stat().st_ino == metadata.st_ino and installed.read_bytes() != approved
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=10)


@pytest.mark.parametrize('independent', [False, True])
@pytest.mark.parametrize(('failure', 'dispatch', 'veto', 'status', 'reason'), [
    ('revoked', 'unrecorded', None, 'blocked', 'recipient_authority_revoked'),
    ('revoked', 'incomplete', None, 'unknown', None),
    ('revoked', 'accepted', None, 'unknown', None),
    ('revoked', 'unavailable', None, None, None),
    ('revoked', 'unrecorded', 'stopped', 'blocked', 'stopped'),
    ('revoked', 'unrecorded', 'expired', 'blocked', 'expired'),
    ('identity', 'unrecorded', None, None, None),
    ('io', 'unrecorded', None, None, None),
])
def test_campaign_recipient_reports_revocation_only_before_native_reservation(monkeypatch, failure, dispatch, veto,
                                                                           status, reason, independent):
    from contextlib import nullcontext

    pytest.importorskip('temporalio')
    from ergora.agents.sessions import continuations, session_dispatch, session_records
    from ergora.agents.sessions import recipient as delivery
    from ergora.agents.sessions.recipient_gate import assignment_refusal
    from ergora.graph.receipt_fields import ASSIGNMENT_ATTEMPT, ASSIGNMENT_REFUSAL
    from ergora.storage.assets import canonical_sha256 as identity

    selected = {'session_id': 'session', 'parent_run_id': 'parent', 'intent_id': 'original',
                'prompt': 'Read the original result.', 'timeout_seconds': 20}
    intent = {'wake_id': 'original-wake'}
    opening = {'project_revision': 1, 'plan': {'tasks': [{'recipient': selected, 'readback': {},
                                                         'source': {'pending': True}}]}}
    if independent:
        intent['task_id'] = 'independent'
        opening['plan']['assignment'] = {'next_task': {'task_id': 'independent', 'recipient': selected}}
    attempt = {'intent': intent, 'native_run_id': 'original-run'}
    saved = {}

    def write(name, value, *, before_publish=None):
        if before_publish is not None:
            before_publish()
        saved[name] = value

    files = SimpleNamespace(home=None, project='demo', load=lambda: (opening, 'start', 'run'),
                            _read=saved.get, write=write)
    gate = SimpleNamespace(admission=nullcontext, require_open=lambda: None, require_authority=lambda _: None,
                           reference={}, blocker=lambda: veto)
    monkeypatch.setattr(delivery, 'verify_wake_intent', lambda *args: None)
    monkeypatch.setattr(delivery, 'State', lambda *args: None)
    monkeypatch.setattr(delivery, 'attempt_record', lambda *args: attempt)
    monkeypatch.setattr(delivery, 'RecipientGate', lambda *args, **kwargs: gate)
    monkeypatch.setattr(delivery.CodexRecipient, '_first_slot', lambda *args: {'status': 'controlled'})
    reads = iter(('unrecorded', dispatch))

    def read_receipt(*args):
        observed = next(reads)
        if observed == 'unavailable':
            raise OSError('Continuation read unavailable')
        return {'run_id': 'original-run', 'dispatch': observed}

    def refuse(*args, **kwargs):
        if failure == 'revoked':
            raise session_records._SessionAuthorityRevoked('Original role generation changed')
        if failure == 'identity':
            raise ValueError('Original repository identity differs')
        raise OSError('Native continuation read unavailable')

    monkeypatch.setattr(continuations, 'continuation_receipt', read_receipt)
    monkeypatch.setattr(session_dispatch, 'continue_session', refuse)
    activity = delivery.CodexRecipient(files, opening, 'start', 'run', read_wake_history=None)
    if status is None:
        error_type = ValueError if failure == 'identity' else OSError
        with pytest.raises(error_type) as error:
            activity._deliver(intent)
        assert type(error.value) is error_type
    else:
        observed = activity._deliver(intent)
        expected = {'status': status, 'native_run_id': 'original-run'}
        if reason is not None:
            expected['reason'] = reason
        assert observed == expected
    name = ASSIGNMENT_ATTEMPT if independent else 'recipient-attempt'
    expected = {name: attempt}
    if independent and status == 'blocked':
        expected[ASSIGNMENT_REFUSAL] = {'attempt_sha256': identity(attempt), 'reason': reason}
        assert assignment_refusal(files, attempt) == expected[ASSIGNMENT_REFUSAL]
    assert saved == expected


def test_pending_task_retains_exact_stage_receipts():
    from ergora.graph.frozen_plan import (
        check_intent,
        check_receipt,
        fixed_owner_update_id,
        fixed_task_state,
        validate_check_command,
    )
    from ergora.graph.receipt_fields import FIXED_OWNER_UPDATE_PREFIX, update_attempt
    from ergora.storage.assets import canonical_sha256 as identity

    task = {'task_id': 'wait', 'depends_on': [], 'source': {'pending': True}}
    dependent = {'task_id': 'next', 'depends_on': ['wait'], 'source': {'pending': True}}
    opening = {'workflow_id': 'ergora-campaign:demo:original', 'plan': {'tasks': [task, dependent]}}
    run = '76b46055-eca1-42e6-9649-0f9adc562720'
    start = 'a' * 64

    def receipt(job, update):
        intent = check_intent(opening, start, run, 'wait', 'b' * 64, job=job)
        return check_receipt({'intent': intent, 'attempt': update_attempt(intent, 'ergora-campaign-check:' + update)})

    pending = receipt({'status': 'queued'}, 'ef6f5ea1-b9c1-4918-ac9f-178802fd6aa8')
    waits = {'wait': pending}
    waiting = fixed_task_state(opening, start, run, {}, waits)
    assert waiting['wait']['status'] == 'waiting_job' and waiting['wait']['waiting_receipt'] == pending
    assert waiting['next']['status'] == 'waiting_dependencies'
    terminal = {'status': 'succeeded', 'receipt_sha256': 'c' * 64, 'fixed_results_sha256': 'd' * 64}
    completed_id = '4f2f29c3-5e22-446e-a6b4-21febdc545dc'
    result = receipt({**terminal, 'waiting_receipt_sha256': identity(pending)}, completed_id)
    complete = fixed_task_state(opening, start, run, {'wait': result}, waits)
    assert complete['wait']['status'] == 'observed' and complete['wait']['waiting_receipt'] == pending
    assert complete['next']['status'] == 'ready'
    direct = receipt(terminal, completed_id)
    assert fixed_task_state(opening, start, run, {'wait': direct})['wait']['waiting_receipt'] is None
    with pytest.raises(ValueError, match='original waiting receipt'):
        fixed_task_state(opening, start, run, {'wait': direct}, waits)

    owner_task = {**task, 'wake_on_owner_notice': True}
    owner_opening = {**opening, 'plan': {'tasks': [owner_task, dependent]}}
    job = {**terminal, 'waiting_receipt_sha256': identity(pending)}
    owner_intent = check_intent(owner_opening, start, run, 'wait', 'b' * 64, job=job)
    owner_id = fixed_owner_update_id(owner_intent)
    assert owner_id.startswith(FIXED_OWNER_UPDATE_PREFIX)
    validate_check_command(owner_opening, start, run, {'intent': owner_intent, 'attempt': update_attempt(owner_intent, owner_id)})
    for selected_opening, selected_job, forced_id in (
        (opening, job, None), (owner_opening, terminal, None), (owner_opening, job, FIXED_OWNER_UPDATE_PREFIX + completed_id),
    ):
        invalid = check_intent(selected_opening, start, run, 'wait', 'b' * 64, job=selected_job)
        with pytest.raises(ValueError, match='owner notice differs'):
            validate_check_command(selected_opening, start, run, {'intent': invalid,
                'attempt': update_attempt(invalid, forced_id or fixed_owner_update_id(invalid))})

    for selected, allowed in ((owner_task, False), ({**owner_task, 'arm_wait_on_worker': True}, True),
                              ({**owner_task, 'arm_wait_on_worker': True, 'depends_on': ['next']}, False)):
        frozen = {**opening, 'plan': {'tasks': [selected, dependent]}}
        intent = check_intent(frozen, start, run, 'wait', 'b' * 64, job={'status': 'queued'})
        command = {'intent': intent, 'attempt': update_attempt(intent, fixed_owner_update_id(intent))}
        if allowed:
            validate_check_command(frozen, start, run, command)
            assert check_receipt(command)['decision'] == 'waiting_job'
        else:
            with pytest.raises(ValueError, match='no authority to arm'):
                validate_check_command(frozen, start, run, command)


def test_completed_first_update_needs_the_frozen_owner_choice_and_no_wait():
    from ergora.graph.frozen_plan import (
        check_intent,
        check_receipt,
        fixed_owner_update_id,
        validate_check_command,
    )
    from ergora.graph.receipt_fields import FIXED_TASK_UPDATE_PREFIX, update_attempt
    from ergora.graph.wake_evidence import check_wake_source

    root = {'task_id': 'root', 'depends_on': [], 'source': {'pending': True}, 'wake_on_owner_notice': True,
            'wake_on_observe': True, 'arm_wait_on_worker': True}
    terminal = {'status': 'succeeded', 'receipt_sha256': 'c' * 64, 'fixed_results_sha256': 'd' * 64}
    run = '76b46055-eca1-42e6-9649-0f9adc562720'
    start = 'a' * 64

    def command_for(task):
        opening = {'workflow_id': 'ergora-campaign:demo:original', 'plan': {'tasks': [task]}}
        intent = check_intent(opening, start, run, 'root', 'b' * 64, job=terminal)
        return opening, {'intent': intent, 'attempt': update_attempt(intent, fixed_owner_update_id(intent))}

    original, command = command_for(root)
    with pytest.raises(ValueError, match='owner notice differs'):
        validate_check_command(original, start, run, command)
    selected = {**root, 'admit_completed_before_first_wait': True}
    original, command = command_for(selected)
    validate_check_command(original, start, run, command)
    receipt = check_receipt(command)
    source = check_wake_source(selected, None, receipt)
    assert source == {'kind': 'owner_update', 'update_id': receipt['update_id'],
                      'observation_sha256': receipt['observation_sha256'],
                      'receipt_sha256': terminal['receipt_sha256'], 'fixed_results_sha256': terminal['fixed_results_sha256']}
    manual_id = FIXED_TASK_UPDATE_PREFIX + 'ef6f5ea1-b9c1-4918-ac9f-178802fd6aa8'
    with pytest.raises(ValueError, match='original accepted wait'):
        check_wake_source(selected, None, {**receipt, 'update_id': manual_id})
    with pytest.raises(ValueError, match='original accepted wait'):
        check_wake_source(selected, {'decision': 'waiting_job', 'task_id': 'root', 'run_id': run}, receipt)


def test_training_result_source_only_accepts_its_guarded_full_result():
    from ergora.graph.frozen_plan import (
        check_intent,
        fixed_task_state,
        validate_check_command,
        validate_tasks,
    )
    from ergora.graph.receipt_fields import FIXED_TASK_UPDATE_PREFIX, TRAINING_RESULT_DIGESTS, update_attempt
    from ergora.graph.wake_evidence import (
        checked_readback,
        readback_grant,
        readback_id,
        readback_proof,
        readback_reference,
        readback_result,
    )

    locator = {'experiment_id': 'alpha', 'workflow_id': 'perf-experiment/alpha',
               'run_id': 'original-native-run', 'job_id': 'local-perf-alpha',
               'native_request_sha256': 'a'*64, 'attempt_sha256': 'b'*64}
    task = {'task_id': 'full', 'depends_on': [], 'source': {'kind': 'training_full_result', 'locator': locator},
            'readback': {'due_at': 20, 'deadline_at': 30}}
    validate_tasks([task])
    recipient = {'session_id': 'session', 'parent_run_id': 'parent', 'intent_id': 'training-notice',
                 'prompt': 'Acknowledge the readiness notice.', 'timeout_seconds': 30}
    validate_tasks([{**task, 'recipient': recipient}])
    with pytest.raises(ValueError, match='requires an exact session'):
        validate_tasks([{**task, 'recipient': {}}])
    for extra in ({'depends_on': ['full']}, {'wake_on_observe': True}):
        with pytest.raises(ValueError, match='requires one root task'):
            validate_tasks([{**task, **extra}])
    with pytest.raises(ValueError, match='complete original locator'):
        validate_tasks([{**task, 'source': {**task['source'], 'locator': {'experiment_id': 'alpha'}}}])
    live = {**task, 'source': {**task['source'], 'wait_for_live': True}}
    validate_tasks([{**live, 'recipient': recipient, 'recover_full_result_receipt': True}])
    reobserve = {'recipient': recipient, 'reobserve_full_result_after_reader_loss': True}
    validate_tasks([{**live, **reobserve}])
    for unsupported in ({**task, **reobserve}, {**live, **reobserve, 'recover_full_result_receipt': True}):
        with pytest.raises(ValueError, match='selected live full-result wait'):
            validate_tasks([unsupported])
    for invalid in ({'recover_full_result_receipt': False, 'recipient': recipient}, {'recover_full_result_receipt': True}):
        with pytest.raises(ValueError, match='selected original full training result and recipient'):
            validate_tasks([{**live, **invalid}])
    for kind in ('training_screen_result', 'training_gpu_release'):
        recovery_source = {'kind': kind, 'locator': locator}
        if kind == 'training_gpu_release':
            recovery_source['locator'] = {**locator, 'session_id': 'c'*32, 'lease_id': 'd'*64}
        with pytest.raises(ValueError, match='selected original full training result and recipient'):
            validate_tasks([{**task, 'source': recovery_source, 'recipient': recipient, 'recover_full_result_receipt': True}])
    for invalid in (False, 1, None):
        with pytest.raises(ValueError, match='explicitly selected managed full training result'):
            validate_tasks([{**task, 'source': {**task['source'], 'wait_for_live': invalid}}])
    for kind in ('training_screen_result', 'training_gpu_release'):
        with pytest.raises(ValueError, match='explicitly selected managed full training result'):
            validate_tasks([{**live, 'source': {**live['source'], 'kind': kind}}])
    with pytest.raises(ValueError, match='complete original locator'):
        validate_tasks([{**task, 'source': {**task['source'], 'locator': {**locator, 'wait_for_live': True}}}])
    with pytest.raises(ValueError, match='one original readback window'):
        validate_tasks([task, {**task, 'task_id': 'second'}])

    dependent = {'task_id': 'fixed', 'depends_on': ['full'], 'source': {}}
    opening = {'project': 'demo', 'project_revision': 3, 'workflow_id': 'campaign',
               'registration': {'sha256': 'c'*64}, 'plan': {'tasks': [task, dependent]}}
    run, start = 'original-campaign-run', 'd'*64
    grant = readback_grant(opening, run, task, None)
    activity_id = readback_id(grant)
    live_opening = {**opening, 'plan': {'tasks': [live, dependent]}}
    live_grant = readback_grant(live_opening, run, live, None)
    assert live_grant['source_sha256'] != grant['source_sha256']
    assert readback_id(live_grant) != activity_id
    assert activity_id.startswith('training-full-result-readback:')
    assert 'waiting_receipt_sha256' not in grant
    assert fixed_task_state(opening, start, run, {})['fixed']['status'] == 'waiting_dependencies'
    intent = check_intent(opening, start, run, 'full', 'e'*64)
    command = {'intent': intent, 'attempt': update_attempt(intent, FIXED_TASK_UPDATE_PREFIX +
                                                          'ffadc8b3-dd3a-4527-badb-b800466a27bd')}
    with pytest.raises(ValueError, match='admits only its guarded readback'):
        validate_check_command(opening, start, run, command)

    evidence = {'status': 'verified', 'project': 'demo', 'project_revision': 3, 'registration_sha256': 'c'*64,
                'locator': locator, 'native_result_state': 'SUCCEEDED',
                'local_gpu_lease': {'status': 'unknown', 'read_only': True, 'attempt_sha256': 'b'*64},
                **{key: 'e'*64 for key in TRAINING_RESULT_DIGESTS}}
    raw = {'activity_id': activity_id, 'observation': evidence, 'reader_cleanup_sha256': 'f'*64}
    for invalid in ({'native_result_state': 'RUNNING'}, {'project_revision': 2},
                    {'locator': {**locator, 'attempt_sha256': 'f'*64}}, {'native_result_sha256': None},
                    {'local_gpu_lease': {**evidence['local_gpu_lease'], 'attempt_sha256': 'c'*64}}):
        with pytest.raises(ValueError, match='original full training result'):
            readback_result(opening, task, activity_id, {**raw, 'observation': {**evidence, **invalid}})

    digest, accepted = readback_result(opening, task, activity_id, raw)
    selected = {'status': 'available', 'activity_id': activity_id,
                **readback_reference(grant), **readback_proof(digest, accepted, raw)}
    assert checked_readback(opening, run, None, selected) == selected
    assert selected['local_gpu_lease']['status'] == 'unknown'
    tasks = fixed_task_state(opening, start, run, {}, readback=selected)
    assert tasks['full']['status'] == 'observed' and tasks['full']['receipt'] is None
    assert tasks['fixed']['status'] == 'ready'


@pytest.mark.parametrize(('state', 'performance', 'decision'), (
    ('SCREEN_REJECTED', 'unavailable', 'rejected'),
    ('SCREEN_COMPLETED', 'promising', 'promising'),
    ('SCREEN_COMPLETED', 'no_gain', 'stop_direction'),
    ('SCREEN_COMPLETED', 'unavailable', 'inconclusive'),
))
@pytest.mark.parametrize('recover', (False, True), ids=('original-reply', 'receipt-recovery'))
def test_training_screen_readback_preserves_its_exact_decision(state, performance, decision, recover):
    from ergora.graph.frozen_plan import validate_tasks
    from ergora.graph.receipt_fields import (
        SCREEN_RESULT_RECOVERY_ACTIVITY,
        TRAINING_SCREEN_ACTIVITY,
        TRAINING_SCREEN_DIGESTS,
        readback_activity,
    )
    from ergora.graph.wake_evidence import (
        checked_readback,
        readback_followup_result,
        readback_grant,
        readback_id,
        readback_proof,
        readback_reference,
        readback_result,
        receipt_recovery_activity,
        receipt_recovery_id,
        wake_intent,
    )

    locator = {'experiment_id': 'alpha', 'workflow_id': 'perf-experiment/alpha',
               'run_id': 'original-native-run', 'job_id': 'local-perf-alpha',
               'native_request_sha256': 'a' * 64, 'attempt_sha256': 'b' * 64}
    task = {'task_id': 'screen', 'depends_on': [], 'source': {'kind': 'training_screen_result', 'locator': locator},
            'readback': {'due_at': 20, 'deadline_at': 30},
            'recipient': {'session_id': 'session', 'parent_run_id': 'parent', 'intent_id': 'screen-notice',
                          'prompt': 'Read the selected original screen decision.', 'timeout_seconds': 30}}
    if recover:
        task['recover_screen_receipt'] = True
    validate_tasks([task])
    opening = {'project': 'demo', 'project_revision': 3, 'workflow_id': 'campaign',
               'registration': {'sha256': 'c' * 64}, 'plan': {'tasks': [task], 'limits': {'expires_at': 60}}}
    run_id = 'original-campaign-run'
    grant = readback_grant(opening, run_id, task, None)
    activity_id = readback_id(grant)
    assert readback_activity(task) == TRAINING_SCREEN_ACTIVITY
    assert activity_id.startswith('training-screen-result-readback:')
    rejected = state == 'SCREEN_REJECTED'
    check = {'id': 'finite', 'kind': 'finite', 'status': 'FAIL' if rejected else 'PASS', 'contract_sha256': 'd' * 64}
    failure = {'path': 'screen-first-failure.json', 'sha256': 'e' * 64, 'bytes': 48} if rejected else None
    diagnostics = {'checks': [check], 'checks_not_run': ['behavior'] if rejected else [],
                   'first_failure_ref': failure, 'profile_receipt_ref': None}
    lease = {'status': 'unknown', 'read_only': True, 'attempt_sha256': locator['attempt_sha256']}
    observation = {'status': 'verified', 'project': 'demo', 'project_revision': 3, 'registration_sha256': 'c' * 64,
                   'locator': locator, 'native_result_state': state, 'performance_state': performance, 'decision': decision,
                   'verification_experiment_id': 'alpha-full', 'full_execution_authorized': False,
                   'diagnostics': diagnostics, 'local_gpu_lease': lease,
                   **dict.fromkeys(TRAINING_SCREEN_DIGESTS, 'e' * 64)}
    raw = {'activity_id': activity_id, 'observation': observation, 'reader_cleanup_sha256': 'f' * 64}
    recovered = {}
    if recover:
        recovery_id = receipt_recovery_id(grant)
        assert recovery_id.startswith('training-screen-result-recovery:')
        assert receipt_recovery_activity(task) == SCREEN_RESULT_RECOVERY_ACTIVITY
        reply = {'recovery_activity_id': recovery_id, 'recovery_receipt_sha256': 'a' * 64, 'original_result': raw}
        recovered, original, original_id = readback_followup_result(task, grant, reply)
        assert original_id == activity_id and original == raw
    evidence, job = readback_result(opening, task, activity_id, raw)
    readback = {'status': 'available', 'activity_id': activity_id, **readback_reference(grant),
                **readback_proof(evidence, job, raw), **recovered}
    assert checked_readback(opening, run_id, None, readback) == readback
    wake = wake_intent(opening, run_id, task, readback)
    assert wake['source']['decision'] == decision and wake['source']['native_result_state'] == state
    assert wake['source']['diagnostics'] == diagnostics and wake['source']['local_gpu_lease'] == lease
    assert wake['source']['full_execution_authorized'] is False
    assert ('recovery_activity_id' in wake['source']) is recover
    for changes in ({'native_result_state': 'SUCCEEDED'}, {'native_result_state': 'FAILED'},
                    {'native_result_state': 'CANCELLED'}, {'decision': 'approved'},
                    {'verification_experiment_id': locator['experiment_id']}, {'full_execution_authorized': True},
                    {'diagnostics': None}, {'screen_result_sha256': None},
                    {'locator': {**locator, 'run_id': 'different-run'}},
                    {'locator': {**locator, 'attempt_sha256': '1' * 64}},
                    {'local_gpu_lease': {**lease, 'attempt_sha256': '1' * 64}}):
        with pytest.raises(ValueError, match='exact verified original screen decision'):
            readback_result(opening, task, activity_id, {**raw, 'observation': {**observation, **changes}})
    with pytest.raises(ValueError, match='exact successful original full training result'):
        readback_result(opening, {**task, 'source': {**task['source'], 'kind': 'training_full_result'}}, activity_id, raw)
    with pytest.raises(ValueError, match='original evidence'):
        checked_readback(opening, run_id, None, {**readback, 'full_execution_authorized': True})


@pytest.mark.parametrize('option', ('recover_screen_receipt', 'wake_on_screen_owner_notice'))
def test_screen_followup_requires_an_explicit_screen_recipient(option):
    from ergora.graph.frozen_plan import validate_tasks

    locator = {'experiment_id': 'alpha', 'workflow_id': 'perf-experiment/alpha',
               'run_id': 'original-native-run', 'job_id': 'local-perf-alpha',
               'native_request_sha256': 'a' * 64, 'attempt_sha256': 'b' * 64}
    source = {'kind': 'training_screen_result', 'locator': locator}
    task = {'task_id': 'screen', 'depends_on': [], 'source': source,
            'readback': {'due_at': 20, 'deadline_at': 30}, option: True}
    recipient = {'session_id': 'session', 'parent_run_id': 'parent', 'intent_id': 'screen-notice',
                 'prompt': 'Read the selected original screen decision.', 'timeout_seconds': 30}
    for invalid in (task, {**task, 'recipient': recipient, option: False},
                    {**task, 'recipient': recipient, 'source': {**source, 'kind': 'training_full_result'}}):
        with pytest.raises(ValueError, match='original .*screen and recipient'):
            validate_tasks([invalid])
    validate_tasks([{**task, 'recipient': recipient}])


def test_training_gpu_release_requires_an_exact_accepted_original_lease():
    from ergora.graph.frozen_plan import validate_tasks
    from ergora.graph.receipt_fields import TRAINING_GPU_RELEASE_ACTIVITY, readback_activity
    from ergora.graph.wake_evidence import (
        checked_readback,
        readback_grant,
        readback_id,
        readback_proof,
        readback_reference,
        readback_result,
        wake_intent,
    )

    locator = {'experiment_id': 'alpha', 'workflow_id': 'perf-experiment/alpha',
               'run_id': 'original-native-run', 'job_id': 'local-perf-alpha',
               'native_request_sha256': 'a' * 64, 'attempt_sha256': 'b' * 64,
               'session_id': 'c' * 32, 'lease_id': 'd' * 64}
    recipient = {'session_id': 'session', 'parent_run_id': 'parent', 'intent_id': 'release-notice',
                 'prompt': 'Read the selected original resource release.', 'timeout_seconds': 30}
    task = {'task_id': 'release', 'depends_on': [], 'source': {'kind': 'training_gpu_release', 'locator': locator},
            'readback': {'due_at': 20, 'deadline_at': 30}, 'recipient': recipient}
    validate_tasks([task])
    with pytest.raises(ValueError, match='complete original locator'):
        validate_tasks([{**task, 'source': {**task['source'], 'locator': {
            key: value for key, value in locator.items() if key != 'lease_id'}}}])
    opening = {'project': 'demo', 'project_revision': 3, 'workflow_id': 'campaign',
               'registration': {'sha256': 'e' * 64}, 'plan': {'tasks': [task], 'limits': {'expires_at': 45}}}
    run_id = 'original-campaign-run'
    grant = readback_grant(opening, run_id, task, None)
    activity_id = readback_id(grant)
    assert readback_activity(task) == TRAINING_GPU_RELEASE_ACTIVITY
    assert activity_id.startswith('training-gpu-release-readback:')
    release = {'sequence': 5, 'proof_ref': {'relative_path': f'proofs/{locator["lease_id"]}/stopped.json',
                                           'raw_sha256': 'f' * 64}}
    lease = {'status': 'released', 'read_only': True, 'release_ref': release, 'request_id': '1' * 64,
             'request_sha256': '2' * 64, **{key: locator[key] for key in ('session_id', 'lease_id', 'attempt_sha256')}}
    observation = {'status': 'verified', 'project': 'demo', 'project_revision': 3, 'registration_sha256': 'e' * 64,
                   'locator': locator, 'local_gpu_lease': lease}
    raw = {'activity_id': activity_id, 'observation': observation, 'reader_cleanup_sha256': '3' * 64}
    digest, accepted = readback_result(opening, task, activity_id, raw)
    readback = {'status': 'available', 'activity_id': activity_id, **readback_reference(grant),
                **readback_proof(digest, accepted, raw)}
    assert checked_readback(opening, run_id, None, readback) == readback
    wake = wake_intent(opening, run_id, task, readback)
    assert wake['source']['source_kind'] == 'training_gpu_release'
    assert wake['source']['local_gpu_lease'] == lease
    assert 'native_result_state' not in wake['source'] and 'native_result_sha256' not in wake['source']

    for bad in (None, {**lease, 'status': 'consumed', 'release_ref': None}, {**lease, 'status': 'unknown'},
                {**lease, 'attempt_sha256': '4' * 64}, {**lease, 'lease_id': '5' * 64},
                {**lease, 'session_id': '1' * 32}, {**lease, 'release_ref': {**release, 'proof_ref': None}}):
        with pytest.raises(ValueError, match='exact accepted original GPU release'):
            readback_result(opening, task, activity_id, {**raw, 'observation': {**observation, 'local_gpu_lease': bad}})
        with pytest.raises(ValueError, match='original evidence'):
            checked_readback(opening, run_id, None, {**readback, 'local_gpu_lease': bad})


@pytest.mark.parametrize('case', (
    'exact', 'stop', 'expired', 'missing', 'foreign_guard', 'foreign_attempt', 'unreaped_child',
    'missing_wait', 'pending', 'original_worker_live', 'original_worker_extra', 'original_worker_exited',
    'original_worker_unknown', 'original_reader_exited_unreaped', 'original_worker_padded_ticks',
    'original_worker_unicode_ticks', 'original_worker_zero_ticks',
))
def test_receipt_recovery_only_accepts_original_receipt_and_reaped_processes(tmp_path, monkeypatch, case):
    from dataclasses import replace
    pytest.importorskip('temporalio')

    from temporalio.testing import ActivityEnvironment

    from ergora.agents.sessions import job_readback as readback

    task = {'task_id': 'result', 'depends_on': [], 'readback': {'due_at': 20, 'deadline_at': 40},
            'recipient': {'session_id': 'session', 'parent_run_id': 'parent', 'intent_id': 'notice',
                          'prompt': 'Read the original check result.', 'timeout_seconds': 20}}
    task.update(source={'pending': True, 'project_revision': 1, 'operation_id': 'original',
        'job_id': 'check-' + 'a' * 40 + '-' + 'b' * 24, 'authorization_sha256': 'a' * 64,
        'verification_sha256': 'b' * 64, 'request_file_sha256': 'c' * 64, 'job_sha256': 'd' * 64,
        'candidate_sha': 'a' * 40}, wake_on_observe=True, recover_fixed_check_receipt=True)
    receipt_validate_tasks([task])
    opening = {'project': 'demo', 'project_revision': 1, 'workflow_id': 'original-campaign',
               'registration': {'sha256': 'e'*64}, 'plan': {'tasks': [task]}}
    run = 'original-run'
    start = {'attempt': 'original'}
    intent = receipt_check_intent(opening, receipt_identity(start), run, task['task_id'], 'f' * 64,
                                  job={'status': 'queued'})
    waiting = {'intent': intent, 'attempt': receipt_update_attempt(intent,
                'ergora-campaign-check:00112233-4455-4677-8899-001122334455')}
    grant = receipt_readback_grant(opening, run, task, receipt_check_receipt(waiting))
    activity_id = receipt_readback_id(grant)
    worker, guard, model = [{'pid': process, 'boot_id': 'current-boot', 'start_ticks': '42'}
                            for process in (10001, 10002, 10003)]
    cleanup = {'activity_id': activity_id, 'reaped_at_monotonic': 22,
               'receipt': {'kind': 'supervised-process-cleanup', 'schema_version': 1, 'owner': guard,
                           'model': model, 'model_waited': True, 'remaining_children': [], 'returncode': 0}}
    observation = {key: value for key, value in task['source'].items() if key != 'pending'}
    observation.update(project='demo', status='succeeded', stop_requested=False, cleanup_confirmed=True,
                       receipt_sha256='e' * 64, fixed_results_sha256='f' * 64)
    if case == 'pending':
        observation.update(status='attempted', cleanup_confirmed=None, receipt_sha256=None, fixed_results_sha256=None)
    result = {'activity_id': activity_id, 'reader_cleanup_sha256': receipt_identity(cleanup),
              'observation': observation}
    documents = {'readback-attempt': {'activity_id': activity_id, 'worker': worker, 'grant': grant},
                 'readback-guard': {'activity_id': activity_id, 'worker': worker, 'guard': guard,
                                    'deadline_monotonic': 40, 'work_cutoff_monotonic': 39},
                 'readback-result': result, 'readback-cleanup': cleanup}
    worker_observed = dict(worker)
    if case == 'original_worker_extra':
        worker['extra'] = True
    elif case == 'original_worker_padded_ticks':
        worker['start_ticks'] = '0' + worker_observed['start_ticks']
    elif case == 'original_worker_unicode_ticks':
        worker['start_ticks'] = '\u0664\u0662'
    elif case == 'original_worker_zero_ticks':
        worker['start_ticks'] = '0'
    if case == 'missing':
        del documents['readback-result']
    elif case == 'foreign_guard':
        documents['readback-guard']['guard'] = worker
    elif case == 'foreign_attempt':
        documents['readback-attempt']['activity_id'] = 'foreign-activity'
    elif case == 'unreaped_child':
        cleanup['receipt']['model_waited'] = False
        result['reader_cleanup_sha256'] = receipt_identity(cleanup)
    files = SimpleNamespace(home=tmp_path, _read=documents.get, load=lambda: (opening, start, {'run_id': run}),
                            load_check=lambda *_, **__: waiting if case != 'missing_wait' else None,
                            load_stop=lambda *_: ({} if case == 'stop' else None, None, None))
    State(tmp_path)
    monkeypatch.setattr(readback, 'require_check_project', lambda *_: None)
    monkeypatch.setattr(readback.time, 'time', lambda: 41 if case == 'expired' else 30)

    monkeypatch.setattr(readback.time, 'monotonic', lambda: 30)

    def observe(pid):
        if pid == worker['pid'] and case == 'original_worker_live':
            return worker
        if pid == model['pid'] and case == 'original_reader_exited_unreaped':
            raise ValueError('Original process has exited')
        if pid in (worker['pid'], guard['pid'], model['pid']):
            raise FileNotFoundError
        return {'pid': pid, 'boot_id': 'current-boot', 'start_ticks': '100'}

    def observe_worker(pid):
        assert pid == worker['pid']
        if case in ('original_worker_live', 'original_worker_extra', 'original_worker_padded_ticks',
                    'original_worker_unicode_ticks'):
            return 'S', worker_observed
        if case == 'original_worker_exited':
            return 'Z', worker_observed
        if case == 'original_worker_unknown':
            raise PermissionError('Original process status could not be read')
        raise FileNotFoundError

    monkeypatch.setattr(process_identity, 'identity', observe)
    monkeypatch.setattr(process_identity, 'observe_process', observe_worker)
    recovery = receipt_receipt_recovery_id(grant)
    env = ActivityEnvironment()
    env.info = replace(env.info, workflow_id=opening['workflow_id'], workflow_run_id=run,
                       activity_id=recovery, activity_type=receipt_receipt_recovery_activity(task))
    handler = readback.CampaignReadback(files, opening, start, run)

    async def call():
        return await env.run(handler.recover_fixed_check, grant)

    if case in ('exact', 'original_worker_exited', 'original_worker_zero_ticks'):
        assert asyncio.run(call()) == {'recovery_activity_id': recovery, 'original_result': result,
                                       'recovery_receipt_sha256': receipt_identity(documents)}
    elif case == 'original_worker_unknown':
        with pytest.raises(PermissionError, match='could not be read'):
            asyncio.run(call())
    else:
        with pytest.raises(ValueError):
            asyncio.run(call())


def test_job_readback_launch_requires_an_original_attempt(tmp_path):
    pytest.importorskip('temporalio')
    from ergora.agents.sessions.job_readback import CampaignReadback
    from ergora.graph.receipts import CampaignFiles

    state = State(tmp_path)
    handler = CampaignReadback.__new__(CampaignReadback)
    handler.files = CampaignFiles(state.root, 'demo', 'original')
    result = subprocess.run(handler.guard_command(), cwd=state.root, env={**os.environ, 'PYTHONPATH': str(IMPORT_ROOT)},
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert result.stderr.strip() == 'Campaign guard requires an original read attempt'


def test_fixed_check_guard_refuses_a_saved_screen_notice(tmp_path):
    pytest.importorskip('temporalio')
    from ergora.agents.sessions import job_readback

    state = State(tmp_path)
    saved = job_readback.CampaignFiles(state.root, 'demo', 'original')
    saved.ensure_directory()
    saved.write('readback-attempt', {'grant': {'run_id': 'original', 'deadline_at': time.time() + 30},
                                      'worker': process_identity.identity(os.getppid()),
                                      'activity_id': 'original-read', 'owner_notice': {'reap_record_sha256': 'f' * 64}})
    with pytest.raises(ValueError, match='fixed-check readback cannot use a screen notice'):
        job_readback._guard(state.root, saved.project, saved.campaign)
    assert saved._read('readback-guard') is None and saved._read('readback-result') is None


@pytest.mark.parametrize('phase', ('release', 'cutoff', 'stop_waiting', 'stop_acquired', 'stop_before_link', 'write_error'))
def test_guarded_result_publication_waits_only_for_its_original_lock_and_window(monkeypatch, phase):
    from contextlib import contextmanager

    pytest.importorskip('temporalio')
    from ergora.agents.sessions import job_readback as readback

    clock = [0.]
    accesses, published = [], []
    acquired = prepared = False

    def sleep(seconds):
        assert 0 < seconds <= .025
        clock[0] += seconds

    @contextmanager
    def lock(path, *, blocking):
        nonlocal acquired
        assert path == 'original-lock' and blocking is False
        accesses.append(clock[0])
        if len(accesses) == 1 or phase == 'cutoff':
            raise BlockingIOError()
        acquired = True
        yield

    def stopped():
        return ((phase == 'stop_waiting' and bool(accesses))
                or (phase == 'stop_acquired' and acquired)
                or (phase == 'stop_before_link' and prepared))

    def write(name, record, *, before_publish):
        nonlocal prepared
        prepared = True
        if phase == 'write_error':
            raise BlockingIOError('original write failure')
        before_publish()
        published.append((name, record))

    monkeypatch.setattr(readback, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(readback, 'file_lock', lock)
    files = SimpleNamespace(lock='original-lock', write=write)
    result = {'activity_id': 'original'}
    if phase == 'release':
        readback._publish_guarded_result(files, result, .05, stopped)
        assert published == [('readback-result', result)]
    elif phase == 'cutoff':
        with pytest.raises(TimeoutError, match='publication cutoff'):
            readback._publish_guarded_result(files, result, .05, stopped)
        assert clock[0] == .05 and not prepared
    elif phase == 'write_error':
        with pytest.raises(BlockingIOError, match='original write failure'):
            readback._publish_guarded_result(files, result, .05, stopped)
    else:
        with pytest.raises(ValueError, match='no longer admits'):
            readback._publish_guarded_result(files, result, .05, stopped)
        assert prepared is (phase == 'stop_before_link')
    assert len(accesses) == (1 if phase == 'stop_waiting' else 2)
    if phase != 'release':
        assert not published


@pytest.mark.parametrize('kind', ('training_full_result', 'training_screen_result', 'training_gpu_release'))
def test_training_recipient_refuses_before_history_or_claim(kind):
    pytest.importorskip('temporalio')
    from ergora.agents.sessions.recipient import CodexRecipient

    task = {'task_id': 'original', 'source': {'kind': kind}, 'readback': {}, 'recipient': {}}
    opening = {'plan': {'tasks': [task], 'assignment': {'next_task': {'task_id': 'next', 'successor': {}}}}}
    worker = CodexRecipient(None, opening, 'attempt', 'run', read_wake_history=pytest.fail, claim_assignment=pytest.fail)
    with pytest.raises(ValueError, match='Training recipient execution is unavailable'):
        asyncio.run(worker._deliver_verified({'source': {}, 'task_id': 'next'}))


@pytest.mark.parametrize('waiting_events', ({}, {'waiting_accepted_event_id': 9, 'waiting_completed_event_id': 35},
                                               {'waiting_accepted_event_id': 9, 'waiting_completed_event_id': 10}))
def test_fixed_receipt_recovery_recipient_requires_the_verified_wait(monkeypatch, waiting_events):
    pytest.importorskip('temporalio')
    from ergora.agents.sessions.recipient import CodexRecipient

    task = {'source': {'pending': True}, 'readback': {}, 'recipient': {}, 'recover_fixed_check_receipt': True}
    opening = {'plan': {'tasks': [task]}}
    waiting = {'attempt': 'original-wait'}
    intent = {'source': {'recovery_activity_id': 'original-recovery'}, 'wake_id': 'original-wake'}
    delivered = []

    def load_check(selected_opening, start, run, selected_task, **options):
        assert (selected_opening, start, run, selected_task, options) == (opening, 'start', 'run', task, {'waiting': True})
        return waiting

    async def history_read(commands):
        assert commands == (waiting,)
        return {'intent': intent, 'scheduled_event_id': 32, **waiting_events}

    worker = CodexRecipient(SimpleNamespace(load_check=load_check), opening, 'start', 'run', read_wake_history=history_read)
    monkeypatch.setattr(worker, '_deliver', delivered.append)
    if waiting_events.get('waiting_completed_event_id') == 10:
        asyncio.run(worker._deliver_verified(intent))
        assert delivered == [intent]
    else:
        with pytest.raises(ValueError, match='lacks its verified original waiting Update'):
            asyncio.run(worker._deliver_verified(intent))
        assert not delivered


@pytest.mark.parametrize('kind', ('fixed_check', 'training_full_result', 'training_screen_result', 'training_gpu_release'))
@pytest.mark.parametrize(('case', 'stamp', 'error'), (
    ('before-cutoff', (39, 999_999_999), None),
    ('at-cutoff', (40, 0), 'original cutoff'),
    ('after-cutoff', (40, 1), 'original cutoff'),
    ('missing-clock', None, None),
    ('invalid-clock', (40, -1), None),
    ('wrong-schedule-type', (39, 0), 'original grant'),
    ('wrong-start-type', (39, 0), 'original Activity attempt'),
    ('wrong-completed-type', (39, 0), 'original Activity attempt'),
    ('nonpositive-schedule', (39, 0), 'original grant'),
    ('start-before-schedule', (39, 0), 'original Activity attempt'),
    ('completion-shares-start', (39, 0), 'original Activity attempt'),
))
def test_original_completion_history_checks_ancestry_and_known_cutoff(monkeypatch, kind, case, stamp, error):
    pytest.importorskip('temporalio')
    from temporalio.api.enums.v1 import EventType
    from temporalio.api.history.v1 import HistoryEvent
    from temporalio.converter import DataConverter

    from ergora.graph import temporal_activities
    from ergora.graph.receipt_fields import readback_activity as record_readback_activity
    from ergora.graph.wake_evidence import readback_grant as record_readback_grant
    from ergora.graph.wake_evidence import readback_id as record_readback_id

    task = {'task_id': 'read', 'source': {'kind': kind}, 'readback': {'due_at': 20, 'deadline_at': 40}}
    opening = {'task_queue': 'original-queue', 'plan': {'tasks': [task]}}
    grant = record_readback_grant(opening, 'original-run', task, None)
    activity = record_readback_id(grant)
    result = {'reader_cleanup_sha256': 'a'*64}
    validated = []

    def accept(opened, selected, activity_id, payload):
        assert (opened, selected, activity_id, payload) == (opening, task, activity, result)
        validated.append(payload)
        return 'b'*64, {'status': 'succeeded'}

    monkeypatch.setattr(temporal_activities, 'readback_result', accept)

    async def exercise():
        converter = DataConverter.default
        schedule_id = 0 if case == 'nonpositive-schedule' else 11
        start_id = 10 if case == 'start-before-schedule' else 12
        finish_id = start_id if case == 'completion-shares-start' else 13
        scheduled = HistoryEvent(event_id=schedule_id, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED)
        scheduled.event_time.seconds = 20
        attributes = scheduled.activity_task_scheduled_event_attributes
        attributes.activity_id = activity
        attributes.activity_type.name = record_readback_activity(task)
        attributes.task_queue.name = opening['task_queue']
        attributes.retry_policy.maximum_attempts = 1
        attributes.input.payloads.extend(await converter.encode([grant]))
        started = HistoryEvent(event_id=start_id, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED)
        started.event_time.seconds = 21
        started.activity_task_started_event_attributes.scheduled_event_id = schedule_id
        started.activity_task_started_event_attributes.attempt = 1
        completed = HistoryEvent(event_id=finish_id, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED)
        completion = completed.activity_task_completed_event_attributes
        completion.scheduled_event_id = schedule_id
        completion.started_event_id = start_id
        completion.result.payloads.extend(await converter.encode([result]))
        events = [scheduled, started, completed]
        wrong_types = {'wrong-schedule-type': 0, 'wrong-start-type': 1, 'wrong-completed-type': 2}
        if case in wrong_types:
            events[wrong_types[case]].event_type = EventType.EVENT_TYPE_TIMER_FIRED
        if stamp is not None:
            events[-1].event_time.seconds, events[-1].event_time.nanos = stamp
        return await temporal_activities._readback_history(converter, events, opening, task, grant, activity, [])

    if error is not None:
        with pytest.raises(ValueError, match=error):
            asyncio.run(exercise())
        assert validated == []
    else:
        completion, terminal = asyncio.run(exercise())
        assert terminal is None and validated == [result]
        assert completion['scheduled_event_id'] == 11 and completion['completed_event_id'] == 13
        assert completion['observation_sha256'] == 'b'*64
        assert ('completed' in completion['timing']['events']) is (case == 'before-cutoff')


@pytest.mark.parametrize(('timestamp', 'fault'), (
    (None, 'cutoff'),
    ((39, 1_000_000_000), 'cutoff'),
    ((-62_135_596_801, 0), 'cutoff'),
    ((40, 0), 'cutoff'),
    ((39, 999_999_999), None),
    ((39, 0), 'wrong-schedule-type'),
    ((39, 0), 'wrong-start-type'),
    ((39, 0), 'wrong-completion-type'),
    ((39, 0), 'original-start-before-schedule'),
    ((39, 0), 'recovery-start-before-schedule'),
    ((39, 0), 'completion-before-start'),
    ((39, 0), 'malformed-result'),
), ids=['absent', 'invalid-nanos', 'invalid-seconds', 'at-cutoff', 'before-cutoff',
        'schedule-type', 'start-type', 'completion-type', 'original-order', 'recovery-order', 'completion-order',
        'malformed-result'])
@pytest.mark.parametrize('full_result', (False, True), ids=('release', 'full-result'))
def test_receipt_recovery_history_requires_original_activity_lineage(monkeypatch, timestamp, fault, full_result):
    pytest.importorskip('temporalio')
    from temporalio.api.enums.v1 import EventType, TimeoutType
    from temporalio.api.history.v1 import HistoryEvent
    from temporalio.converter import DataConverter

    from ergora.graph import temporal_activities
    from ergora.graph.receipt_fields import FULL_RESULT_RECOVERY_ACTIVITY as record_FULL_RESULT_RECOVERY_ACTIVITY
    from ergora.graph.receipt_fields import RELEASE_RECOVERY_ACTIVITY as record_RELEASE_RECOVERY_ACTIVITY
    from ergora.graph.wake_evidence import readback_id as record_readback_id
    from ergora.graph.wake_evidence import receipt_recovery_id as record_receipt_recovery_id

    opening = {'task_queue': 'original-queue'}
    grant = {'deadline_at': 40, 'source_sha256': 'a'*64}
    if full_result:
        task = {'task_id': 'full', 'recover_full_result_receipt': True}
        recovery_type = record_FULL_RESULT_RECOVERY_ACTIVITY
    else:
        task = {'task_id': 'release', 'recover_release_receipt': True}
        grant['source_kind'] = 'training_gpu_release'
        recovery_type = record_RELEASE_RECOVERY_ACTIVITY
    recovery = record_receipt_recovery_id(grant)
    original_id = record_readback_id(grant)
    original_result = {'reader_cleanup_sha256': 'b'*64}
    reply = {'original_result': original_result, 'recovery_activity_id': recovery, 'recovery_receipt_sha256': 'c'*64}
    scheduled = HistoryEvent(event_id=11, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED)
    scheduled.activity_task_scheduled_event_attributes.activity_id = original_id
    started = HistoryEvent(event_id=12, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED)
    started.activity_task_started_event_attributes.scheduled_event_id = 11
    started.activity_task_started_event_attributes.attempt = 1
    expired = HistoryEvent(event_id=13, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT)
    timeout = expired.activity_task_timed_out_event_attributes
    timeout.scheduled_event_id = 11
    timeout.started_event_id = 12
    timeout.failure.timeout_failure_info.timeout_type = TimeoutType.TIMEOUT_TYPE_HEARTBEAT
    old = [scheduled, started, expired]
    validated = []

    def readback_result(opened, selected, activity_id, result):
        assert (opened, selected, activity_id, result) == (opening, task, original_id, original_result)
        if fault == 'malformed-result':
            raise KeyError('local_gpu_lease')
        validated.append(result)
        return 'd'*64, {'status': 'succeeded'}

    monkeypatch.setattr(temporal_activities, 'readback_result', readback_result)

    async def exercise():
        converter = DataConverter.default
        scheduled = HistoryEvent(event_id=19, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED)
        attributes = scheduled.activity_task_scheduled_event_attributes
        attributes.activity_id = recovery
        attributes.activity_type.name = recovery_type
        attributes.task_queue.name = opening['task_queue']
        attributes.retry_policy.maximum_attempts = 1
        attributes.input.payloads.extend(await converter.encode([grant]))
        started = HistoryEvent(event_id=20, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED)
        started.activity_task_started_event_attributes.scheduled_event_id = 19
        started.activity_task_started_event_attributes.attempt = 1
        completed = HistoryEvent(event_id=21, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED)
        completion = completed.activity_task_completed_event_attributes
        completion.scheduled_event_id = 19
        completion.started_event_id = 20
        completion.result.payloads.extend(await converter.encode([reply]))
        events = [scheduled, started, completed]
        if timestamp is not None:
            events[-1].event_time.seconds, events[-1].event_time.nanos = timestamp
        wrong_types = {'wrong-schedule-type': 0, 'wrong-start-type': 1, 'wrong-completion-type': 2}
        if fault in wrong_types:
            events[wrong_types[fault]].event_type = EventType.EVENT_TYPE_MARKER_RECORDED
        if fault == 'original-start-before-schedule':
            old[1].event_id = 10
            old[2].activity_task_timed_out_event_attributes.started_event_id = 10
        if fault == 'recovery-start-before-schedule':
            events[1].event_id = 18
            events[2].activity_task_completed_event_attributes.started_event_id = 18
        if fault == 'completion-before-start':
            events[2].event_id = 20
        return await temporal_activities._readback_followup_history(
            converter, old, events, opening, task, grant, original_id, include_terminal=full_result)

    if fault is None:
        completion, terminal = asyncio.run(exercise())
        assert terminal is None
        assert completion['recovery_history']['completed_event_id'] == 21
        assert validated == [original_result]
    else:
        message = {
            'wrong-schedule-type': 'authorized original read',
            'original-start-before-schedule': 'exact original heartbeat timeout',
            'malformed-result': 'invalid original result',
        }.get(fault, 'original attempt or cutoff')
        with pytest.raises(ValueError, match=message):
            asyncio.run(exercise())
        assert validated == []


def test_signed_hint_rechecks_only_original_fixed_job(tmp_path, monkeypatch):
    import hmac

    from ergora.graph import history, receipt_fields

    source = {"operation_id": "original-check", "job_sha256": "c" * 64, "pending": True}
    grant = {"secret_env": "NOTICE_TEST_KEY", "repository": "org/repo", "workflow_path": ".github/workflows/check.yml",
             "run_id": 42, "run_attempt": 3, "head_sha": "a" * 40}
    event = {"action": "completed", "repository": {"full_name": "org/repo"}, "workflow": {"path": grant["workflow_path"]},
             "workflow_run": {"id": 42, "run_attempt": 3, "head_sha": grant["head_sha"], "status": "completed",
                              "conclusion": "success"}}
    cutoff = int(time.time()) + 60
    task = {"source": source, "task_id": "check", "readback": {"due_at": cutoff - 30, "deadline_at": cutoff},
            "github_actions_notice": grant}
    opening = {"project": "demo", "plan": {"limits": {"expires_at": cutoff}, "tasks": [task]}}
    files = SimpleNamespace(lock=tmp_path / "lock", load=lambda: (opening, {}, {"run_id": "original-run"}),
                            load_stop=lambda *args: (None, None, None))
    monkeypatch.setattr(receipt_fields, "require_check_project", lambda state, start: None)
    monkeypatch.setenv(grant["secret_env"], "sample")
    path = tmp_path / "notice.json"
    raw = json.dumps(event).encode()
    path.write_bytes(raw)
    signature = "sha256=" + hmac.digest(b"sample", raw, "sha256").hex()
    observation = {"project": "demo", "project_revision": 1, "operation_id": "original-check",
                   "job_sha256": source["job_sha256"], "stop_requested": False, "status": "queued"}
    calls = []

    def read(state, project, operation, **options):
        calls.append((project, operation, options["job_sha256"]))
        return observation

    result = history.recheck_notice(None, files, path, signature, read)
    assert result["job"] == {"status": "queued"} and result["original_evidence_sha256"] == receipt_identity(observation)
    path.write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="signature"):
        history.recheck_notice(None, files, path, signature, read)
    assert calls == [("demo", "original-check", source["job_sha256"])]
