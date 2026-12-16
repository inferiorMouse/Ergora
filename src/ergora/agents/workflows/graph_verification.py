"""Reserve and reconcile fixed-check reads against their original deadline and proof."""

import hashlib
import os
import re
import time

from ergora.agents.checks import check_operations
from ergora.agents.workflows import graph_inputs
from ergora.evidence import agent_sources


def _fixed_read_attempt(receipt, recovery, review, path, source, started):
    waiting = 'wait_seconds' in source
    window = source['wait_seconds'] if waiting else check_operations.FIXED_CHECK_PROOF_TIMEOUT
    cutoff = min(recovery['deadline_monotonic_ns'], started + window * 1_000_000_000)
    return {'schema_version': 1, 'instance': path, 'recovery_sha256': receipt['recovery_sha256'],
            'mode': 'wait' if waiting else 'completed', 'source': source, 'source_sha256': agent_sources.sha(source),
            'review': review, 'boot_id': recovery['clock']['boot_id'],
            'started_monotonic_ns': started, 'deadline_monotonic_ns': cutoff}


def _check_fixed_proof(receipt, review, source, evidence):
    expected = {**source, **review, 'status': 'validated', 'project': receipt['project'],
                'project_revision': receipt['project_revision']}
    digests = {'authorization_sha256', 'verification_sha256'}
    if 'wait_seconds' in source:
        digests.update(graph_inputs._FIXED_OUTPUT_DIGESTS)
    if (not isinstance(evidence, dict) or evidence.keys() != expected.keys() | {'job_id', 'fixed_check_ids'} | digests
            or any(type(evidence[key]) is not type(value) or evidence[key] != value for key, value in expected.items())
            or not isinstance(evidence['job_id'], str) or not evidence['job_id']
            or any(not isinstance(evidence[key], str) or re.fullmatch('[a-f0-9]{64}', evidence[key]) is None
                   for key in digests)
            or not isinstance(evidence['fixed_check_ids'], list)
            or not all(isinstance(key, str) for key in evidence['fixed_check_ids'])):
        raise agent_sources.ArtifactIdentityError('Saved fixed-check proof differs from its original locator or review binding')


def _fixed_read_completion(attempt, evidence, validated, result_limit):
    return {'schema_version': 1, 'attempt_sha256': agent_sources.sha(attempt), 'evidence': evidence,
            'evidence_sha256': hashlib.sha256(graph_inputs.bounded_json(evidence, result_limit)).hexdigest(),
            'validated_monotonic_ns': validated}


def _fixed_attempt_progress(receipt, recovery, review, gate, source, attempt, *, now_ns=None):
    started = attempt.get('started_monotonic_ns') if isinstance(attempt, dict) else None
    graph_start = recovery['deadline_monotonic_ns'] - receipt['timeout'] * 1_000_000_000
    detail = 'Saved fixed-check read attempt differs from its original cutoff or authorization'
    if type(started) is not int or started < graph_start or (now_ns is not None and started > now_ns):
        raise ValueError(detail)
    if agent_sources.encode(attempt) != agent_sources.encode(_fixed_read_attempt(receipt, recovery, review, gate, source, started)):
        raise agent_sources.ArtifactIdentityError(detail)
    return {'instance': gate, 'source': source, 'status': 'attempted', 'attempt_sha256': agent_sources.sha(attempt)}


def _check_attempted_progress(receipt, record, expected):
    if receipt.get('leaves'):
        raise agent_sources.ArtifactIdentityError('Saved fixed-check read is still attempted with dependent work already recorded')
    if agent_sources.encode(record) != agent_sources.encode(expected):
        raise agent_sources.ArtifactIdentityError('Saved verification progress differs from the original fixed-check witnesses')


def _fixed_completion_tick(attempt, completion):
    validated = completion.get('validated_monotonic_ns') if isinstance(completion, dict) else None
    if type(validated) is not int or not attempt['started_monotonic_ns'] <= validated < attempt['deadline_monotonic_ns']:
        raise ValueError('Saved fixed-check proof was not validated within its original read deadline')
    return validated


def _fixed_completed_progress(receipt, recovery, review, attempt, expected, completion, validated):
    evidence = completion.get('evidence')
    _check_fixed_proof(receipt, review, expected['source'], evidence)
    original = _fixed_read_completion(attempt, evidence, validated, recovery['result_limit'])
    if agent_sources.encode(completion) != agent_sources.encode(original):
        raise agent_sources.ArtifactIdentityError('Saved fixed-check completion differs from its original proof')
    return {**expected, 'status': 'validated', 'evidence': evidence, 'completion_sha256': agent_sources.sha(completion)}


def check_fixed_read_cutoff(run, attempt):
    run.check_active()
    now = time.monotonic_ns()
    if now >= attempt['deadline_monotonic_ns']:
        raise TimeoutError('The original fixed-check read deadline expired')
    return now


def prepare_verification(run, path, source):
    run.check_active()
    if run.resumed_wait is None:
        reads = run.receipt.setdefault('verification_reads', [])
        record = {'instance': path, 'source': source, 'status': 'attempted'}
        attempt = None
        if run.recovery is not None:
            attempt = _fixed_read_attempt(run.receipt, run.recovery, run.fixed_review, path, source, time.monotonic_ns())
            graph_inputs._write_recovery_record(run.directory, graph_inputs._FIXED_READ_ATTEMPT, attempt)
            record['attempt_sha256'] = agent_sources.sha(attempt)
        reads.append(record)
        run.save()
    else:
        record, attempt = run.resumed_wait
        run.resumed_wait = None
    return record, attempt


def read_verification(run, kind, source, attempt):
    from ergora.agents.checks.check_operations import read_candidate_verification, read_fixed_check_proof

    options = {'expected_revision': run.project['revision'], 'deadline': run.deadline,
               'stop_requested': run.operation_stop}
    if attempt is not None:
        check_fixed_read_cutoff(run, attempt)
        options.update(deadline=attempt['deadline_monotonic_ns'] / 1_000_000_000, lock_fd=run.lock_fd)
    if kind == 'verify-fixed-check':
        return read_fixed_check_proof(run.state, run.project['id'], source, run.fixed_review, **options)
    try:
        evidence = read_candidate_verification(run.state, run.project['id'], source, **options)
    except RuntimeError as error:
        raise ValueError(f'Candidate verification evidence reader failed: {error}') from error
    if run.should_stop():
        raise KeyboardInterrupt
    if time.monotonic() >= run.deadline:
        raise TimeoutError('The original workflow deadline expired')
    return evidence


def finish_verification(run, reservation, outcome):
    record, attempt = reservation
    graph_expired = isinstance(outcome.cause, TimeoutError) and time.monotonic() >= run.deadline
    try:
        evidence = outcome.result()
        result_bytes = len(graph_inputs.bounded_json(evidence, run.result_limit - run.result_bytes))
        if not outcome.completed_before_fence:
            run.check_active()
        if attempt is not None:
            _check_fixed_proof(run.receipt, run.fixed_review, record['source'], evidence)
            completion = _fixed_read_completion(attempt, evidence, check_fixed_read_cutoff(run, attempt), run.result_limit)
            graph_inputs._write_recovery_record(run.directory, graph_inputs._FIXED_READ_COMPLETE, completion, preserve_order=True)
            record['completion_sha256'] = agent_sources.sha(completion)
    except TimeoutError:
        record['status'] = 'timed_out'
        raise
    except KeyboardInterrupt:
        record['status'] = 'timed_out' if graph_expired else 'cancelled'
        raise
    except Exception:
        record['status'] = 'failed'
        raise
    run.result_bytes += result_bytes
    record.update(status='validated', evidence=evidence)
    run.save()
    return {'result': evidence}


def restore_fixed_read(run, inputs):
    if run.fixed_review is None:
        if ('verification_reads' in run.receipt
                or any(os.path.lexists(run.directory / name) for name in (graph_inputs._FIXED_READ_ATTEMPT, graph_inputs._FIXED_READ_COMPLETE))):
            raise ValueError('Saved verification progress has no original fixed-check gate')
        return None
    gate, = (node['path'] for node in run.nodes.values() if node['kind'] == 'verify-fixed-check')
    reads = graph_inputs._observed_attempts(run.receipt, 'verification_reads', {gate})
    if len(reads) != 1:
        raise ValueError('Recovery requires the original completed fixed-check proof')
    try:
        attempt = agent_sources.packet(run.directory, graph_inputs._FIXED_READ_ATTEMPT, confirm_durable=True)
    except FileNotFoundError as error:
        raise ValueError('Recovery requires the immutable original fixed-check read attempt') from error
    source = inputs['check']
    expected = _fixed_attempt_progress(run.receipt, run.recovery, run.fixed_review, gate, source, attempt,
                                       now_ns=time.monotonic_ns())
    record, = reads
    pending = record.get('status') == 'attempted'
    if pending:
        _check_attempted_progress(run.receipt, record, expected)
        if any(path.name.startswith(('input-', 'reservation-')) for path in run.directory.iterdir()):
            raise ValueError('Saved fixed-check read is still attempted with dependent work already recorded')
    if not os.path.lexists(run.directory / graph_inputs._FIXED_READ_COMPLETE):
        if not pending or attempt['mode'] != 'wait':
            raise ValueError('Recovery requires the original completed fixed-check proof')
        check_fixed_read_cutoff(run, attempt)
        run_id = graph_inputs._recovery_run_id(run.receipt, run.fixed_review['instance'])
        try:
            entries = (run.state.root / 'runs').iterdir()
            if any(path.name == run_id or path.name.startswith(run_id + '.') for path in entries):
                raise ValueError('Saved fixed-check wait has dependent Agent run artifacts')
        except FileNotFoundError:
            pass
        run.resumed_wait = record, attempt
        return None
    # A present completion must corroborate the proof, including after an interrupted write.
    completion = agent_sources.packet(run.directory, graph_inputs._FIXED_READ_COMPLETE, confirm_durable=True)
    validated = _fixed_completion_tick(attempt, completion)
    if validated > check_fixed_read_cutoff(run, attempt):
        raise ValueError('Saved fixed-check proof validation time is in the future')
    validated_record = _fixed_completed_progress(run.receipt, run.recovery, run.fixed_review,
                                                 attempt, expected, completion, validated)
    if not pending and agent_sources.encode(record) != agent_sources.encode(validated_record):
        raise ValueError('Saved verification progress differs from the original fixed-check witnesses')
    evidence = validated_record['evidence']
    run.result_bytes += len(graph_inputs.bounded_json(evidence, run.result_limit - run.result_bytes))
    run.completed[gate] = {'result': evidence}
    return attempt, record, validated_record


def recheck_fixed_read(run, restored):
    if restored is None:
        return
    from ergora.agents.checks.check_operations import read_fixed_check_proof

    attempt, record, validated_record = restored
    source, saved = run.receipt['inputs']['check'], validated_record['evidence']
    wait_seconds = source.get('wait_seconds')
    locator = source
    options = {}
    if wait_seconds is not None:
        locator = {key: value for key, value in source.items() if key != 'wait_seconds'}
        locator.update({key: saved[key] for key in graph_inputs._FIXED_OUTPUT_DIGESTS})
        options['original_wait_seconds'] = wait_seconds
    check_fixed_read_cutoff(run, attempt)
    proof = read_fixed_check_proof(run.state, run.project['id'], locator, run.fixed_review,
        expected_revision=run.project['revision'], deadline=attempt['deadline_monotonic_ns'] / 1_000_000_000,
        stop_requested=run.operation_stop, lock_fd=run.lock_fd, **options)
    check_fixed_read_cutoff(run, attempt)
    if (not isinstance(proof, dict) or proof.keys() != saved.keys() - {'wait_seconds'}
            or graph_inputs.bounded_json({**source, **proof}, run.result_limit) != graph_inputs.bounded_json(saved, run.result_limit)):
        raise ValueError('Original native proof differs from the saved fixed-check proof')
    record.update(validated_record)
