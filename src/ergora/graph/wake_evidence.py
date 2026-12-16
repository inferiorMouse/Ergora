"""Recipient bindings, guarded readback grants, recovery proofs, and original check evidence."""

import re
from pathlib import Path

from ergora.graph.receipt_fields import (
    FIXED_CHECK_RECOVERY_ACTIVITY,
    FIXED_CHECK_TERMINAL,
    FIXED_OWNER_UPDATE_PREFIX,
    FULL_RESULT_RECOVERY_ACTIVITY,
    FULL_RESULT_REOBSERVATION_ACTIVITY,
    RELEASE_RECOVERY_ACTIVITY,
    SCREEN_RESULT_RECOVERY_ACTIVITY,
    TRAINING_GPU_RELEASE_SOURCE,
    TRAINING_RESULT_DIGESTS,
    TRAINING_RESULT_SOURCE,
    TRAINING_SCREEN_DIGESTS,
    TRAINING_SCREEN_PROOF,
    TRAINING_SCREEN_SOURCE,
    is_completed_first_owner_notice,
    readback_task,
    reobservation_task,
    safe_id,
    sha256,
    training_assignment_task,
    training_gpu_release_task,
    training_readback_task,
    training_screen_task,
    uuid_text,
)
from ergora.runtime.fixed_checks import original_check_evidence
from ergora.storage.assets import canonical_sha256 as identity


def validate_recipient(recipient):
    if (not isinstance(recipient, dict)
            or recipient.keys() != {'session_id', 'parent_run_id', 'intent_id', 'prompt', 'timeout_seconds'}
            or not all(safe_id(recipient[key]) for key in ('session_id', 'parent_run_id', 'intent_id'))
            or not isinstance(recipient['prompt'], str) or not recipient['prompt'].strip() or '\0' in recipient['prompt']
            or type(recipient['timeout_seconds']) is not int or not 1 <= recipient['timeout_seconds'] <= 3600):
        raise ValueError('Campaign Codex recipient requires an exact session, parent, intent, prompt and bounded timeout')


def require_recipient_binding(binding):
    paths = ('source_executable', 'payload_executable')
    if (not isinstance(binding, dict)
            or binding.keys() != {*paths, 'context_digest', 'role', 'native_id', 'payload_sha256', 'device', 'inode', 'size'}
            or not all(isinstance(binding[key], str) and Path(binding[key]).is_absolute() and '\0' not in binding[key] for key in paths)
            or not safe_id(binding['role']) or not uuid_text(binding['native_id'])
            or not sha256(binding['context_digest']) or not sha256(binding['payload_sha256'])
            or any(type(binding[key]) is not int or binding[key] <= 0 for key in ('device', 'inode', 'size'))):
        raise ValueError('Campaign Codex recipient lacks the original native context and executable binding')


def wake_intent(opening, run_id, task, readback):
    scope = {'opening_sha256': identity(opening), 'workflow_id': opening['workflow_id'], 'run_id': run_id,
             'task_id': task['task_id'], 'source': readback, 'expires_at': opening['plan']['limits']['expires_at']}
    return {'wake_id': 'codex-recipient:' + identity(scope), **scope}


def require_assignment_bindings(first, independent, role):
    require_recipient_binding(first)
    require_recipient_binding(independent)
    if first['role'] != role or independent['role'] != role:
        raise ValueError('Campaign assignment bindings differ from the one frozen assignee')
    if first['native_id'] == independent['native_id']:
        raise ValueError('Campaign assignment requires two distinct native threads')


def require_training_assignment_wait(opening, receipt):
    task = training_assignment_task(opening)
    if task is None:
        raise ValueError('Campaign did not select a managed training assignment wait')
    expected = {'status': 'verified_pending', 'project': opening['project'],
                'project_revision': opening['project_revision'],
                'registration_sha256': opening['registration']['sha256'], 'locator': task['source']['locator']}
    if (not isinstance(receipt, dict) or receipt.keys() != {*expected, 'launch_sha256', 'acknowledgement_sha256'}
            or identity({key: receipt[key] for key in expected}) != identity(expected)
            or not all(sha256(receipt[key]) for key in ('launch_sha256', 'acknowledgement_sha256'))):
        raise ValueError('Campaign training assignment differs from its exact original pending attempt')
    return receipt


def assignment_intent(opening, run_id, waiting=None):
    assignment = opening['plan']['assignment']
    if training_assignment_task(opening) is not None:
        waiting = require_training_assignment_wait(opening, opening.get('training_wait'))
    if waiting is None:
        raise RuntimeError("Wake evidence requires a resolved waiting receipt")
    source = {'waiting_task_id': assignment['waiting_task_id'], 'waiting_receipt_sha256': identity(waiting)}
    scope = {'opening_sha256': identity(opening), 'workflow_id': opening['workflow_id'], 'run_id': run_id,
             'task_id': assignment['next_task']['task_id'], 'source': source,
             'expires_at': opening['plan']['limits']['expires_at']}
    return {'wake_id': 'codex-assignment:' + identity(scope), **scope}


def check_wake_source(task, waiting, receipt):
    job = receipt.get('job', {}) if receipt is not None else {}
    update_id = receipt.get('update_id') if receipt is not None else None
    waiting_digest = identity(waiting) if waiting is not None else None
    if (task.get('wake_on_observe') is not True or receipt is None or not isinstance(update_id, str)
            or receipt.get('decision') != 'observed' or receipt.get('task_id') != task['task_id']
            or job.get('status') != 'succeeded' or job.get('waiting_receipt_sha256') != waiting_digest
            or (waiting is None and not is_completed_first_owner_notice(task, update_id, job))
            or (waiting is not None and (waiting.get('decision') != 'waiting_job'
                                         or waiting.get('task_id') != task['task_id']
                                         or waiting.get('run_id') != receipt.get('run_id')))):
        raise ValueError('Campaign check wake requires its original accepted wait and terminal Update')
    kind = 'owner_update' if update_id.startswith(FIXED_OWNER_UPDATE_PREFIX) else 'manual_update'
    return {'kind': kind, 'update_id': update_id,
            **({'waiting_receipt_sha256': waiting_digest} if waiting is not None else {}),
            'observation_sha256': receipt['observation_sha256'], **{key: job[key] for key in FIXED_CHECK_TERMINAL}}


def readback_ready_tasks(task, readback):
    if (task is not None and (task.get('wake_on_observe') is True or training_readback_task(task))
            and readback.get('status') == 'available'):
        return {task['task_id']}
    return set()


def same_check_observation(first, second):
    return all(first[key] == second.get(key) for key in ('observation_sha256', *FIXED_CHECK_TERMINAL))


def readback_grant(opening, run_id, task, waiting):
    common = {'opening_sha256': identity(opening), 'run_id': run_id, 'task_id': task['task_id']}
    if training_readback_task(task):
        if task['source']['kind'] != TRAINING_RESULT_SOURCE:
            common['source_kind'] = task['source']['kind']
        return {**common, 'source_sha256': identity(task['source']), **task['readback']}
    return {**common, 'waiting_receipt_sha256': identity(waiting), **task['readback']}


def readback_id(grant):
    match grant.get('source_kind'):
        case 'training_gpu_release':
            return 'training-gpu-release-readback:' + identity(grant)
        case 'training_screen_result':
            return 'training-screen-result-readback:' + identity(grant)
    prefix = 'training-full-result-readback:' if 'source_sha256' in grant else 'fixed-check-readback:'
    return prefix + identity(grant)


def receipt_recovery_activity(task):
    if task is not None:
        if task.get('recover_fixed_check_receipt') is True:
            return FIXED_CHECK_RECOVERY_ACTIVITY
        if task.get('recover_release_receipt') is True:
            return RELEASE_RECOVERY_ACTIVITY
        if task.get('recover_screen_receipt') is True:
            return SCREEN_RESULT_RECOVERY_ACTIVITY
        if task.get('recover_full_result_receipt') is True:
            return FULL_RESULT_RECOVERY_ACTIVITY


def receipt_recovery_id(grant):
    if 'waiting_receipt_sha256' in grant:
        prefix = 'fixed-check-receipt-recovery:'
    else:
        prefix = {TRAINING_GPU_RELEASE_SOURCE: 'training-gpu-release-recovery:',
                  TRAINING_SCREEN_SOURCE: 'training-screen-result-recovery:'}.get(
                      grant.get('source_kind'), 'training-full-result-recovery:')
    return prefix + identity(grant)


def readback_reports_terminal(task):
    return task is not None and (task['source'].get('kind') == TRAINING_RESULT_SOURCE
                                 or receipt_recovery_activity(task) in (FIXED_CHECK_RECOVERY_ACTIVITY,
                                                                        SCREEN_RESULT_RECOVERY_ACTIVITY))


def receipt_recovery_proof(grant, reply):
    if (not isinstance(reply, dict)
            or reply.keys() != {'recovery_activity_id', 'recovery_receipt_sha256', 'original_result'}
            or reply['recovery_activity_id'] != receipt_recovery_id(grant)
            or not sha256(reply['recovery_receipt_sha256'])):
        raise ValueError('Campaign receipt recovery differs from the original read grant')
    return {field: reply[field] for field in ('recovery_activity_id', 'recovery_receipt_sha256')}


def reobservation_id(grant):
    return 'training-full-result-reobservation:' + identity(grant)


def readback_followup_activity(task):
    return FULL_RESULT_REOBSERVATION_ACTIVITY if reobservation_task(task) else receipt_recovery_activity(task)


def readback_followup_id(task, grant):
    return reobservation_id(grant) if reobservation_task(task) else receipt_recovery_id(grant)


def readback_followup_result(task, grant, reply):
    if not reobservation_task(task):
        return receipt_recovery_proof(grant, reply), reply['original_result'], readback_id(grant)
    activity_id = reobservation_id(grant)
    fields = ('reobservation_activity_id', 'reobservation_interruption_sha256')
    if (not isinstance(reply, dict) or reply.keys() != {*fields, 'reobserved_result'}
            or reply['reobservation_activity_id'] != activity_id or not sha256(reply['reobservation_interruption_sha256'])):
        raise ValueError('Campaign re-observation differs from the original read grant')
    return {field: reply[field] for field in fields}, reply['reobserved_result'], activity_id


def readback_reference(grant):
    field = 'source_sha256' if 'source_sha256' in grant else 'waiting_receipt_sha256'
    if 'source_kind' in grant:
        return {field: grant[field], 'source_kind': grant['source_kind']}
    return {field: grant[field]}


def _training_lease_matches(observation, attempt_sha256):
    # The training reader rechecks the original owner. The Campaign only
    # preserves that observation with its own original result and attempt.
    lease = observation['local_gpu_lease']
    if lease is None:
        return True
    if (not isinstance(lease, dict) or lease.get('read_only') is not True or not safe_id(lease.get('status'))
            or lease.get('attempt_sha256', attempt_sha256) != attempt_sha256):
        return False
    if lease['status'] == 'released':
        return (lease.get('attempt_sha256') == attempt_sha256 and isinstance(lease.get('release_ref'), dict)
                and safe_id(lease.get('session_id'))
                and all(sha256(lease.get(key)) for key in ('lease_id', 'request_id', 'request_sha256')))
    return True


def _training_gpu_release_matches(observation, locator):
    lease = observation.get('local_gpu_lease')
    if not isinstance(lease, dict) or lease.get('status') != 'released':
        return False
    if (not _training_lease_matches(observation, locator['attempt_sha256'])
            or any(lease.get(key) != locator[key] for key in ('session_id', 'lease_id'))):
        return False
    release = lease['release_ref']
    proof = release.get('proof_ref')
    return (type(release.get('sequence')) is int and release['sequence'] > 0
            and isinstance(proof, dict) and sha256(proof.get('raw_sha256'))
            and proof.get('relative_path') == f'proofs/{locator["lease_id"]}/stopped.json')


def _screen_diagnostic_ref(ref):
    return ref is None or (isinstance(ref, dict) and ref.keys() == {'path', 'sha256', 'bytes'}
                           and isinstance(ref['path'], str) and bool(ref['path'])
                           and sha256(ref['sha256']) and type(ref['bytes']) is int and ref['bytes'] >= 0)


def _screen_diagnostics_match(diagnostics):
    if (not isinstance(diagnostics, dict)
            or diagnostics.keys() != {'checks', 'checks_not_run', 'first_failure_ref', 'profile_receipt_ref'}
            or not isinstance(diagnostics['checks'], list) or not isinstance(diagnostics['checks_not_run'], list)):
        return False
    return (all(isinstance(check, dict) and check.keys() == {'id', 'kind', 'status', 'contract_sha256'}
                and isinstance(check['id'], str) and bool(check['id']) and check['kind'] in ('finite', 'behavior')
                and check['status'] in ('PASS', 'FAIL') and sha256(check['contract_sha256'])
                for check in diagnostics['checks'])
            and all(isinstance(check_id, str) and bool(check_id) for check_id in diagnostics['checks_not_run'])
            and _screen_diagnostic_ref(diagnostics['first_failure_ref'])
            and _screen_diagnostic_ref(diagnostics['profile_receipt_ref']))


def _screen_decision_matches(observation, locator):
    state, performance, decision = (observation.get(key) for key in ('native_result_state', 'performance_state', 'decision'))
    verdict = (performance, decision)
    valid = ((state == 'SCREEN_REJECTED' and verdict == ('unavailable', 'rejected'))
             or (state == 'SCREEN_COMPLETED' and verdict in (
                 ('promising', 'promising'), ('no_gain', 'stop_direction'),
                 ('below_noise', 'stop_direction'), ('unavailable', 'inconclusive'))))
    followup = observation.get('verification_experiment_id')
    return (valid and observation.get('full_execution_authorized') is False
            and isinstance(followup, str) and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,79}', followup) is not None
            and followup != locator['experiment_id'] and _screen_diagnostics_match(observation.get('diagnostics')))


def readback_result(opening, task, activity_id, result):
    if result['activity_id'] != activity_id or not sha256(result['reader_cleanup_sha256']):
        raise ValueError('Original training readback result identity differs' if training_readback_task(task) else
                         'Original fixed-check readback result identity differs')
    observation = result['observation']
    if not training_readback_task(task):
        return original_check_evidence(opening, task, observation)
    locator = task['source']['locator']
    screen = training_screen_task(task)
    release = training_gpu_release_task(task)
    error = ('Campaign readback requires the exact accepted original GPU release' if release else
             'Campaign readback requires the exact verified original screen decision' if screen else
             'Campaign readback requires the exact successful original full training result')
    if (not isinstance(observation, dict) or observation.get('status') != 'verified'
            or observation.get('project') != opening['project']
            or type(observation.get('project_revision')) is not int
            or observation['project_revision'] != opening['project_revision']
            or observation.get('registration_sha256') != opening['registration']['sha256']
            or observation.get('locator') != locator):
        raise ValueError(error)
    if release:
        if not _training_gpu_release_matches(observation, locator):
            raise ValueError(error)
        return identity(observation), {'status': 'succeeded', 'local_gpu_lease': observation['local_gpu_lease']}
    digests = TRAINING_SCREEN_DIGESTS if screen else TRAINING_RESULT_DIGESTS
    if (not all(sha256(observation.get(key)) for key in digests)
            or (not _screen_decision_matches(observation, locator) if screen else observation.get('native_result_state') != 'SUCCEEDED')
            or not _training_lease_matches(observation, locator['attempt_sha256'])):
        raise ValueError(error)
    fields = (*digests, *TRAINING_SCREEN_PROOF) if screen else digests
    proof = {key: observation[key] for key in (*fields, 'local_gpu_lease')}
    return identity(observation), {'status': 'succeeded', **proof}


def readback_proof(evidence, job, result):
    return {'observation_sha256': evidence, 'reader_cleanup_sha256': result['reader_cleanup_sha256'],
            **{key: value for key, value in job.items() if key != 'status'}}


def checked_readback(opening, run_id, waits, observation):
    task = readback_task(opening)
    if not isinstance(observation, dict):
        raise ValueError('Campaign readback is missing its original state')
    status = observation.get('status')
    if observation == {'status': 'not_armed'}:
        return observation
    if task is None:
        raise ValueError('Campaign readback requires its declared task')
    waiting = None if waits is None else waits.get(task['task_id'])
    training = training_readback_task(task)
    grant = readback_grant(opening, run_id, task, waiting)
    reference = readback_reference(grant)
    fields = {'status', 'activity_id', *reference}
    if ((waiting is None and not training) or any(observation.get(key) != value for key, value in reference.items())
            or observation.get('activity_id') != readback_id(grant)):
        raise ValueError('Campaign readback differs from its original training grant and window' if training else
                         'Campaign readback differs from its original wait and window')
    if status == 'available':
        if _available_readback_matches(task, grant, observation, fields):
            return observation
    elif status == 'unknown':
        if observation.keys() == fields | {'reason'} and observation['reason'] in (
                'campaign_closed', 'read_window_expired', 'original_read_unavailable', 'original_still_pending',
                'task_already_observed', 'contradictory_evidence'):
            return observation
    elif status in ('armed', 'scheduled') and observation.keys() == fields:
        return observation
    raise ValueError('Campaign readback state differs from its original evidence')


def _available_readback_matches(task, grant, observation, fields):
    training = training_readback_task(task)
    screen = training_screen_task(task)
    release = training_gpu_release_task(task)
    source_digests = (() if release else TRAINING_SCREEN_DIGESTS if screen else
                      TRAINING_RESULT_DIGESTS if training else FIXED_CHECK_TERMINAL)
    digests = {*source_digests, 'observation_sha256', 'reader_cleanup_sha256'}
    fields = set(fields)
    if training:
        fields.add('local_gpu_lease')
    if screen:
        fields.update(TRAINING_SCREEN_PROOF)
    if 'recovery_activity_id' in observation:
        if (receipt_recovery_activity(task) is None
                or observation['recovery_activity_id'] != receipt_recovery_id(grant)):
            raise ValueError('Campaign receipt recovery differs from the original read grant')
        fields.add('recovery_activity_id')
        digests.add('recovery_receipt_sha256')
    if 'reobservation_activity_id' in observation:
        if (not reobservation_task(task) or observation['reobservation_activity_id'] != reobservation_id(grant)):
            raise ValueError('Campaign re-observation differs from the original read grant')
        fields.add('reobservation_activity_id')
        digests.add('reobservation_interruption_sha256')
    return (observation.keys() == fields | digests and all(sha256(observation[key]) for key in digests)
            and (not screen or _screen_decision_matches(observation, task['source']['locator']))
            and (not release or _training_gpu_release_matches(observation, task['source']['locator']))
            and (not training or release or _training_lease_matches(observation, task['source']['locator']['attempt_sha256'])))
