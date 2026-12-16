"""Reconstruct the saved frontier and verify recovery clocks, owners and fixed reads."""

import os
import stat
import time

from ergora.agents.workflows import graph_inputs, graph_verification
from ergora.configuration import validation as contracts
from ergora.definitions import bundles, workflows
from ergora.evidence import agent_sources
from ergora.runtime import budget_clock
from ergora.storage.assets import is_link


def _saved_graph_deadline(recovery, timeout, *, now_ns=None):
    clock, deadline_ns = recovery['clock'], recovery['deadline_monotonic_ns']
    if (not isinstance(clock, dict) or clock.keys() != set(budget_clock.FIELDS)
            or type(deadline_ns) is not int or deadline_ns < timeout * 1_000_000_000
            or (now_ns is not None and now_ns + timeout * 1_000_000_000 < deadline_ns)):
        raise ValueError('Saved graph clock or deadline is invalid')
    budget_clock.validate(clock, timeout)
    return deadline_ns / 1_000_000_000


def _graph_deadline(recovery, timeout):
    deadline = _saved_graph_deadline(recovery, timeout, now_ns=time.monotonic_ns())
    clock = recovery['clock']
    if time.monotonic() >= deadline or budget_clock.remaining(clock, timeout) <= 0:
        raise TimeoutError('The original workflow deadline expired')
    return deadline


def _check_recovery_authority(receipt, recovery, directory, state_home, owner_identity):
    detail = 'Recovery authorization differs from the original graph, directory or State home'
    if (not isinstance(recovery, dict) or recovery.keys() != {
            'schema_version', 'clock', 'deadline_monotonic_ns', 'result_limit', 'directory', 'state_home',
            'authority_sha256', 'owner_identity'}
            or type(recovery['schema_version']) is not int or recovery['schema_version'] != 2):
        raise ValueError(detail)
    if (recovery['directory'] != str(directory) or recovery['state_home'] != str(state_home)
            or agent_sources.encode(recovery['owner_identity']) != agent_sources.encode(owner_identity)
            or recovery['authority_sha256'] != graph_inputs._graph_authority_sha(receipt)
            or receipt.get('recovery_sha256') != agent_sources.sha(recovery)):
        raise agent_sources.ArtifactIdentityError(detail)


def _check_recovery_result_limit(recovery):
    limit = recovery['result_limit']
    if type(limit) is not int or not 1 <= limit <= graph_inputs.RESULT_LIMIT:
        raise ValueError('Saved graph result capacity is unsupported')


def _read_graph_receipt(project, directory, manifest_digest):
    contracts.validate(manifest_digest, contracts.COMPOSITION_MANIFEST['$defs']['digest'], 'Manifest SHA256')
    raw = agent_sources.artifact(directory, 'run.json', graph_inputs._RECEIPT_LIMIT + 1)
    try:
        receipt = bundles.parse_json(raw.decode('utf-8'), 'Graph run receipt', finite=True)
    except RecursionError as error:
        raise ValueError('Graph run receipt has excessive nesting') from error
    if (not isinstance(receipt, dict) or receipt.get('kind') != 'standalone-workflow-run'
            or type(receipt.get('schema_version')) is not int or receipt['schema_version'] != 1
            or receipt.get('formal_execution_authorized') is not False):
        raise ValueError('Select an original standalone graph run receipt')
    if receipt.get('project') != project or receipt.get('manifest_digest') != manifest_digest:
        raise ValueError('Graph receipt differs from the selected project or manifest digest')
    workflows.require_render_policy(receipt.get('render_policy'))
    mode = receipt.get('mode', 'text-only')
    contracts.validate(mode, graph_inputs._GRAPH_MODES, 'Receipt standalone graph mode')
    if 'workspace' in receipt:
        raise ValueError('Standalone graph receipts do not bind a live workspace')
    return raw, receipt


def _local_evidence_state(error):
    state = agent_sources.observation_failure(error)['state']
    return 'invalid' if state == 'over_capacity' else state


def _observe_recovery_clock(recovery, timeout):
    deadline_ns = recovery['deadline_monotonic_ns']
    clock = {'deadline_monotonic_ns': deadline_ns} if type(deadline_ns) is int else {}
    try:
        _saved_graph_deadline(recovery, timeout)
    except (ValueError, OverflowError, TypeError, RecursionError):
        return {**clock, 'state': 'invalid'}, None
    try:
        remaining = budget_clock.remaining(recovery['clock'], timeout)
        now = time.monotonic_ns()
        if now + timeout * 1_000_000_000 < deadline_ns:
            raise ValueError('Saved graph clock or deadline is invalid')
    except (OSError, ValueError, OverflowError, TypeError, RecursionError):
        return {**clock, 'state': 'unknown'}, None
    return {**clock, 'state': 'expired' if now >= deadline_ns or remaining <= 0 else 'within_deadline'}, now


def _observe_recovery_stop(directory):
    if not os.path.lexists(directory / 'stop.json'):
        return {'state': 'not_recorded'}
    try:
        marker = agent_sources.packet(directory, 'stop.json')
    except (OSError, ValueError, RecursionError) as error:
        state = _local_evidence_state(error)
        return {'state': 'invalid' if state == 'missing' else state}
    return {'state': 'recorded' if marker == {'status': 'cancelled'} else 'invalid'}


def _observe_fixed_recovery(directory, receipt, recovery, review, gate, record, now):
    observation = {'original_receipt': {'state': 'not_queried'}}
    if record is None:
        present = any(os.path.lexists(directory / name) for name in (graph_inputs._FIXED_READ_ATTEMPT, graph_inputs._FIXED_READ_COMPLETE))
        return {**observation, 'state': 'missing' if present else 'not_recorded'}
    observation['progress_status'] = record['status']
    try:
        _saved_graph_deadline(recovery, receipt['timeout'])
        attempt = agent_sources.packet(directory, graph_inputs._FIXED_READ_ATTEMPT)
        if now is not None:
            now = time.monotonic_ns()
        expected = graph_verification._fixed_attempt_progress(receipt, recovery, review, gate, receipt['inputs']['check'], attempt, now_ns=now)
        started, deadline_ns = attempt['started_monotonic_ns'], attempt['deadline_monotonic_ns']
        cutoff = 'not_checked' if now is None else 'expired' if now >= deadline_ns else 'within_deadline'
        observation.update(mode=attempt['mode'], attempt_sha256=expected['attempt_sha256'], started_monotonic_ns=started,
                           read_cutoff={'state': cutoff, 'deadline_monotonic_ns': deadline_ns})
        pending = record['status'] == 'attempted'
        if pending:
            graph_verification._check_attempted_progress(receipt, record, expected)
        if not os.path.lexists(directory / graph_inputs._FIXED_READ_COMPLETE):
            if record['status'] == 'validated':
                return {**observation, 'state': 'missing'}
            if agent_sources.encode(record) != agent_sources.encode({**expected, 'status': record['status']}):
                raise agent_sources.ArtifactIdentityError('Saved verification progress differs from the original attempt')
            return {**observation, 'state': 'attempted'}
        completion = agent_sources.packet(directory, graph_inputs._FIXED_READ_COMPLETE)
        validated = graph_verification._fixed_completion_tick(attempt, completion)
        if now is not None and validated > time.monotonic_ns():
            raise ValueError('Saved fixed-check proof validation time is in the future')
        completed = graph_verification._fixed_completed_progress(receipt, recovery, review, attempt, expected, completion, validated)
        if not pending and agent_sources.encode(record) != agent_sources.encode(completed):
            raise agent_sources.ArtifactIdentityError('Saved verification progress differs from the original fixed-check witnesses')
        return {**observation, 'state': 'recorded_complete', 'completion_sha256': completed['completion_sha256'],
                'validated_monotonic_ns': validated}
    except (OSError, ValueError, OverflowError, TypeError, RecursionError) as error:
        return {**observation, 'state': _local_evidence_state(error)}


def _observe_graph_recovery(directory, state_home, receipt, selected_project, review, gate, reads):
    status = receipt['status']
    revision = selected_project.get('revision')
    revision_state = ('unknown' if type(revision) is not int else
                      'matching' if revision == receipt['project_revision'] else 'mismatch')
    observation = {'owner_activity': 'unknown', 'terminal_status': status if status in graph_inputs._TERMINAL_STATUSES else None,
                   'project_revision': {'state': revision_state, 'original': receipt['project_revision']},
                   'stop': _observe_recovery_stop(directory), 'clock': {'state': 'not_checked'},
                   'fixed_check': {'state': 'not_checked' if review is not None else 'not_applicable'}}
    if type(revision) is int:
        observation['project_revision']['current'] = revision
    if 'recovery_sha256' not in receipt and not any(os.path.lexists(directory / name) for name in
            ('recovery.json', '.owner.lock', 'stop.json', graph_inputs._FIXED_READ_ATTEMPT, graph_inputs._FIXED_READ_COMPLETE)):
        return {**observation, 'authorization': {'state': 'ordinary'}}
    try:
        recovery = agent_sources.packet(directory, 'recovery.json')
        lock = directory / '.owner.lock'
        details = lock.stat(follow_symlinks=False)
        if is_link(lock) or not stat.S_ISREG(details.st_mode):
            raise ValueError('Original graph lock entry is invalid')
        identity = graph_inputs._owner_identity(details)
        _check_recovery_authority(receipt, recovery, directory.resolve(), state_home.resolve(), identity)
        _check_recovery_result_limit(recovery)
    except (OSError, ValueError, RecursionError, RuntimeError) as error:
        return {**observation, 'authorization': {'state': _local_evidence_state(error)}}
    observation['authorization'] = {'state': 'corroborated', 'sha256': receipt['recovery_sha256'], 'owner_identity': identity}
    observation['clock'], now = _observe_recovery_clock(recovery, receipt['timeout'])
    if review is not None:
        record = next((row for row in reads if row['instance'] == gate), None)
        observation['fixed_check'] = _observe_fixed_recovery(directory, receipt, recovery, review, gate, record, now)
    return observation


def _observe_branch_failure_reservation(directory, receipt, authorization, attempt):
    if authorization == 'ordinary':
        reservation = directory / f"reservation-{attempt['sequence']}.json"
        if os.path.lexists(reservation):
            return {'state': 'mismatch', 'error': 'Original reservation lacks verified recovery authority'}
        return {'state': 'not_applicable'}
    if authorization != 'corroborated':
        return {'state': authorization}
    try:
        path = attempt['instance']
        if attempt['run_id'] != graph_inputs._recovery_run_id(receipt, path):
            raise agent_sources.ArtifactIdentityError(f'Saved branch failure differs from its allocated run ID: {path}')
        graph_inputs._check_reservation(directory, receipt, attempt['sequence'], attempt)
    except agent_sources.ArtifactIdentityError as error:
        origin = error.__cause__
        state = _local_evidence_state(origin) if isinstance(origin, OSError) else 'mismatch'
        return {'state': state, 'error': str(error)}
    return {'state': 'corroborated'}
