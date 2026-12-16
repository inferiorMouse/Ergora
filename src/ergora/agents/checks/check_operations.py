"""Bounded candidate-check admission, observation and cancellation."""

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
import time
from pathlib import Path

from ergora._paths import IMPORT_ROOT
from ergora.agents.checks import action_observations
from ergora.configuration.registration_files import validate_installation
from ergora.execution import verification
from ergora.storage.state import State

FIXED_CHECK_PROOF_TIMEOUT = 20


def registered_command(installation: Path, *, module: str, entrypoint: str = 'main',
                       argument: str | None = None, application_dependencies: bool = False) -> list[str]:
    """Load this application package while retaining the registered interpreter's dependencies."""
    arguments = repr(argument) if argument is not None else ''
    bootstrap = (f'import sys;sys.path.insert(0,{str(IMPORT_ROOT)!r});'
                 'import ergora;sys.path.pop(0);')
    if application_dependencies and (abi := sysconfig.get_config_var('SOABI')):
        # Some formal operations use application libraries. Use them last and only with the same ABI.
        bootstrap += (f'import sysconfig;\nif sysconfig.get_config_var("SOABI") == {abi!r}:\n'
                      f' sys.path.append({sysconfig.get_path("purelib")!r})\n')
    bootstrap += f'from ergora.{module} import {entrypoint};{entrypoint}({arguments})'
    return [str(installation / '.venv/bin/python'), '-P', '-c', bootstrap]


def task_fixed_candidate_check(project: dict, home: Path, operation: str, payload: dict, *,
                               deadline: float | None = None, stop_requested=None, supervised_cleanup=None) -> dict:
    """Use the registered native runtime for one independent fixed-check operation."""
    if deadline is None and stop_requested is None and supervised_cleanup is None:
        return _task_operation(project, home, operation, payload, 20)
    if (operation != 'status-fixed-check' or deadline is None
            or type(deadline) not in (int, float) or not math.isfinite(deadline)):
        raise ValueError('Bounded fixed-check status requires an absolute monotonic deadline')
    return _task_operation(project, home, operation, payload, 20,
                           deadline=deadline, stop_requested=stop_requested, supervised_cleanup=supervised_cleanup)


def task_fixed_check_proof(project: dict, home: Path, source: dict, review: dict, *, deadline: float,
                           stop_requested=None, lock_fd: int | None = None, original_wait_seconds: int | None = None) -> dict:
    """Read an original fixed check under the standalone graph's deadline."""
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ValueError('Fixed check proof requires an absolute monotonic deadline')
    timeout = source.get('wait_seconds', FIXED_CHECK_PROOF_TIMEOUT)
    if original_wait_seconds is not None:
        if (lock_fd is None or 'wait_seconds' in source or type(original_wait_seconds) is not int
                or not 1 <= original_wait_seconds <= 3600):
            raise ValueError('Original wait allowance requires a locked completed fixed-check reread')
        # Retain the saved transport cutoff even if it is later than a fresh completed read's limit.
        timeout = original_wait_seconds
    elif 'wait_seconds' in source:
        deadline = min(deadline, time.monotonic() + timeout)
    return _task_operation(project, home, 'prove-fixed-check',
                           {'source': source, 'operation_id': source['operation_id'], 'job_sha256': source['job_sha256'],
                            'review': review}, timeout, deadline=deadline, stop_requested=stop_requested,
                           **({'lock_fd': lock_fd} if lock_fd is not None else {}))


def _bounded_task_read(command, home, request, environment, timeout, deadline, stop_requested, *, lock_fd=None,
                       supervised_cleanup=None):
    from ergora.runtime.process import processes

    with tempfile.TemporaryDirectory(prefix='ergora-task-read-') as temporary:
        output = Path(temporary) / 'reader'
        if supervised_cleanup is None:
            result = processes.run(command, home, output, timeout, request, environment,
                                   deadline=deadline, stop_requested=stop_requested,
                                   **({'lock_fd': lock_fd} if lock_fd is not None else {}))
        else:
            def expired_or_stopped():
                return time.monotonic() >= deadline or (stop_requested is not None and stop_requested())

            result = processes.run(command, home, output, timeout, request, environment,
                                   supervised=True, record_lifecycle=True, stop_requested=expired_or_stopped)
            supervised_cleanup(json.loads((output / 'process-cleanup.json').read_bytes()))
        if result['status'] == 'cancelled':
            raise KeyboardInterrupt
        if result['status'] == 'timed_out' or time.monotonic() >= deadline:
            raise TimeoutError('Candidate verification evidence read reached its deadline')
        with (output / 'stdout.txt').open('rb') as stream:
            stdout = stream.read(1_048_577)
        with (output / 'stderr.txt').open('rb') as stream:
            stderr = stream.read(8192)
        if len(stdout) > 1_048_576:
            raise ValueError('Candidate verification response exceeds 1 MiB')
        return subprocess.CompletedProcess(command, result['returncode'], stdout.decode('utf-8'),
                                           stderr.decode('utf-8', errors='replace'))


def _task_operation(project: dict, home: Path, operation: str, payload: dict, timeout: int, *,
                    deadline: float | None = None, stop_requested=None, lock_fd: int | None = None,
                    supervised_cleanup=None) -> dict:
    if sys.platform != "linux":
        raise ValueError("Candidate checks require Linux or WSL2 and a registered execution environment")
    execution = project['registration']['definition']['execution']
    installation = validate_installation(Path(execution['installation']))
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1',
                       ERGORA_EXECUTION_INSTALLATION=str(installation),
                       AGENTFLOW_CONFIG_DIR=execution['config_directory'],
                       AGENTFLOW_STATE_DIR=execution['state_directory'])
    command = registered_command(installation, module='evidence.original_jobs' if operation == 'verify-evidence' else 'agents.candidate_checks', application_dependencies=True)
    request = {**payload, 'project': project, 'control_home': str(home), 'operation': operation, 'timeout': timeout}
    try:
        if deadline is None:
            result = subprocess.run(command, input=json.dumps(request, allow_nan=False), capture_output=True,
                                    text=True, encoding='utf-8', env=environment, timeout=timeout + 5)
        else:
            deadline = min(deadline, time.monotonic() + timeout)
            request['deadline'] = deadline
            result = _bounded_task_read(command, home, json.dumps(request, allow_nan=False), environment,
                                        timeout, deadline, stop_requested,
                                        **({'lock_fd': lock_fd} if lock_fd is not None else {}),
                                        **({'supervised_cleanup': supervised_cleanup} if supervised_cleanup is not None else {}))
    except subprocess.TimeoutExpired as error:
        raise ValueError('Candidate check timed out; inspect its original operation') from error
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        raise ValueError(lines[-1] if lines else 'Candidate check process failed')
    decoded = json.loads(result.stdout)
    if deadline is not None:
        if stop_requested is not None and stop_requested():
            raise KeyboardInterrupt
        if time.monotonic() >= deadline:
            raise TimeoutError('Candidate verification evidence read reached its deadline')
    return decoded


def _observe_fixed_check(action, project, home, *, deadline, stop_requested, supervised_cleanup):
    from ergora.agents.checks import action_observations

    payload = {'operation_id': action.operation_id, 'job_sha256': action.job_sha256}
    if action.verify_pending:
        payload['verify_pending'] = True
    try:
        receipt = task_fixed_candidate_check(project, home, 'status-fixed-check', payload, deadline=deadline,
                                             stop_requested=stop_requested, supervised_cleanup=supervised_cleanup)
    except ValueError as error:
        # This exact refusal is emitted by the native Job digest selector.
        if str(error) == 'BLOCKED: Select the exact original candidate check job':
            raise action_observations.FixedCheckJobIdentityError(str(error)) from error
        raise
    identity = {'operation_id': action.operation_id}
    if action.job_sha256 is not None:
        identity['job_sha256'] = action.job_sha256
    if isinstance(receipt, dict) and ('project' in receipt or receipt.get('status') != 'request_not_observed'):
        identity['project'] = project['id']
    action_observations.require_identity(receipt, identity, 'Fixed-check receipt')
    return receipt


def register_action_observers() -> None:
    """Register development-owned native action observers on the shared runtime registry."""
    from ergora.agents.checks import action_observations

    action_observations.register_observer(action_observations.FixedCheckStatus, _observe_fixed_check)


register_action_observers()


def _project(state: State, project_id: str) -> dict:
    project = state.project(project_id)
    registration = project.get('registration')
    if not registration or registration['status'] != 'published':
        raise ValueError('Fixed checks require a published unified project registration')
    return project


def _revision(project: dict, expected_revision: int) -> None:
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError('Expected project revision must be a positive integer')
    if project['revision'] != expected_revision:
        raise ValueError('Project revision changed; reload before the task operation')


def _digest(value: str | None, name: str) -> None:
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError(name + ' must be a SHA256 digest')


def authorize_candidate_check(state: State, project_id: str, operation_id: str, expected_revision: int,
                              request: Path, request_sha256: str, *, confirm: bool = False) -> dict:
    """Authorize one bounded registered fixed-check run against an exported candidate."""
    from ergora.storage.assets import read_raw

    if confirm is not True:
        raise ValueError('Candidate checks require explicit operator confirmation')
    _digest(request_sha256, 'Selected candidate check request')
    raw = read_raw(request.expanduser().absolute(), 65_536)
    if hashlib.sha256(raw).hexdigest() != request_sha256:
        raise ValueError('Candidate check request bytes differ from the confirmed digest')
    project = _project(state, project_id)
    _revision(project, expected_revision)
    return task_fixed_candidate_check(project, state.root, 'authorize-fixed-check',
        {'operation_id': operation_id, 'expected_revision': expected_revision, 'request_text': raw.decode('utf-8'),
         'request_file_sha256': request_sha256, 'confirm': confirm})


def candidate_check_status(state: State, project_id: str, operation_id: str, *, job_sha256: str | None = None,
                           verify_pending: bool = False, deadline: float | None = None, stop_requested=None) -> dict:
    """Observe the original check, optionally requiring an unrejected pending request."""
    register_action_observers()
    action = action_observations.FixedCheckStatus(operation_id, job_sha256, verify_pending)
    project = _project(state, project_id)
    return action_observations.observe(action, project, state.root, deadline=deadline, stop_requested=stop_requested)


def stop_candidate_check(state: State, project_id: str, operation_id: str, job_sha256: str, *, confirm: bool = False) -> dict:
    """Fence one original operation without stopping the source formal task."""
    if confirm is not True:
        raise ValueError('Stopping a candidate check requires explicit confirmation of its original job')
    _digest(job_sha256, 'Candidate check job')
    project = _project(state, project_id)
    return task_fixed_candidate_check(project, state.root, 'stop-fixed-check',
        {'operation_id': operation_id, 'job_sha256': job_sha256, 'confirm': confirm})


def read_fixed_check_proof(state: State, project_id: str, source: dict, review: dict, *, expected_revision: int,
                           deadline: float, stop_requested=None, lock_fd: int | None = None,
                           original_wait_seconds: int | None = None) -> dict:
    """Validate the original fixed check and its authorized review task for the selected graph."""
    source = verification.validate_fixed_check_source(source)
    project = _project(state, project_id)
    _revision(project, expected_revision)
    return task_fixed_check_proof(project, state.root, source, review, deadline=deadline,
        stop_requested=stop_requested, **{key: value for key, value in
            (('lock_fd', lock_fd), ('original_wait_seconds', original_wait_seconds)) if value is not None})



def read_candidate_verification(state, project_id, source, *, expected_revision, deadline, stop_requested=None):
    project = _project(state, project_id)
    _revision(project, expected_revision)
    return _task_operation(project, state.root, 'verify-evidence', {'source': verification.validate_readback_source(source)},
                           20, deadline=deadline, stop_requested=stop_requested)


def worker(state: State, project_id: str, request: Path | None) -> dict | None:
    project = _project(state, project_id)
    execution = project["registration"]["definition"]["execution"]
    root = validate_installation(Path(execution["installation"]))
    command = registered_command(root, module="execution.fixed_check_jobs", entrypoint="worker_main")
    env = dict(os.environ, ERGORA_EXECUTION_INSTALLATION=str(root), AGENTFLOW_CONFIG_DIR=execution["config_directory"],
               AGENTFLOW_STATE_DIR=execution["state_directory"])
    result = subprocess.run(command, env=env, input=json.dumps({"home": str(state.root), "request": str(request) if request else None}),
                            stdout=subprocess.PIPE if request else None, text=True, check=True)
    return json.loads(result.stdout) if request else None
