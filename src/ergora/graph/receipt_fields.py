"""Core constants, primitive validators, task selectors, and update envelopes for Campaigns."""

from typing import Any
from uuid import UUID

from ergora.graph import acceptance_contracts
from ergora.runtime.fixed_checks import FIXED_CHECK_TERMINAL as FIXED_CHECK_TERMINAL
from ergora.runtime.fixed_checks import PENDING_JOB_STATES as PENDING_JOB_STATES
from ergora.storage.assets import canonical_sha256 as identity

ACCEPTANCE_EVIDENCE_IDENTITY_FIELDS = acceptance_contracts.ACCEPTANCE_EVIDENCE_IDENTITY_FIELDS
ACCEPTANCE_NON_ACCEPTING_DISPOSITIONS = acceptance_contracts.ACCEPTANCE_NON_ACCEPTING_DISPOSITIONS
ACCEPTANCE_PRODUCER_ROLES = acceptance_contracts.ACCEPTANCE_PRODUCER_ROLES
ACCEPTANCE_TERMINAL_OUTCOMES = acceptance_contracts.ACCEPTANCE_TERMINAL_OUTCOMES
safe_id = acceptance_contracts.safe_id
sha256 = acceptance_contracts.sha256

_git_oid = acceptance_contracts.git_oid
_nonblank_text = acceptance_contracts.nonblank_text


WORKFLOW_TYPE = 'ErgoraCampaign'
OPENING_MEMO = 'ergora.campaign.opening_sha256'
ATTEMPT_MEMO = 'ergora.campaign.attempt_sha256'
MAX_PLAN_BYTES = 65_536
MAX_RECORD_BYTES = 2 * MAX_PLAN_BYTES
MAX_FIXED_TASKS = 8
FIXED_TASK_UPDATE_PREFIX = 'ergora-campaign-check:'
FIXED_OWNER_UPDATE_PREFIX = 'ergora-campaign-owner-check:'
CHECK_WAKE_SOURCES = ('manual_update', 'owner_update')
ROLLOVER_UPDATE_PREFIX = 'ergora-campaign-rollover:'
ACCEPTANCE_UPDATE_PREFIX = 'ergora-campaign-acceptance:'
CLAIM_UPDATE_PREFIX = 'ergora-campaign-claim:'
MAX_ACCEPTANCE_CONTRACTS = 8
MAX_ACCEPTANCE_DECISIONS = 32
MAX_ACCEPTANCE_CLAIMS = 32
ACCEPTANCE_WORK_UNIT_DISPOSITIONS = (
    'accepted_work_unit',
    'rejected_variant_closed',
    'inconclusive_retained',
    'failed_attempt_retained',
    'awaiting_dispatch_decision',
)
ACCEPTANCE_PARENT_OUTCOMES = (
    'accepted',
    'closed_legitimately',
    'open_with_successors',
    'open_waiting',
)
FIXED_CHECK_LOCATOR = ('operation_id', 'request_file_sha256', 'job_sha256', 'candidate_sha')
FIXED_TASK_LOCATOR = (*FIXED_CHECK_LOCATOR, 'project_revision', 'job_id', 'authorization_sha256', 'verification_sha256')
FIXED_TASK_SOURCE = (*FIXED_TASK_LOCATOR, *FIXED_CHECK_TERMINAL)
READBACK_CLEANUP_SECONDS = 0.8
READBACK_ACTIVITY = 'ergora_campaign_fixed_check_readback'
FIXED_CHECK_RECOVERY_ACTIVITY = 'ergora_campaign_fixed_check_receipt_recovery'
TRAINING_READBACK_ACTIVITY = 'ergora_campaign_training_full_result_readback'
TRAINING_RESULT_SOURCE = 'training_full_result'
FULL_RESULT_RECOVERY_ACTIVITY = 'ergora_campaign_training_full_result_recover_receipt'
FULL_RESULT_REOBSERVATION_ACTIVITY = 'ergora_campaign_training_full_result_reobserve'
TRAINING_RESULT_DIGESTS = ('native_result_sha256', 'reap_record_sha256', 'terminal_output_sha256',
                           'gate_report_sha256', 'evidence_sha256', 'tracking_attempt_sha256')
TRAINING_SCREEN_ACTIVITY = 'ergora_campaign_training_screen_result_readback'
TRAINING_SCREEN_SOURCE = 'training_screen_result'
SCREEN_OWNER_NOTICE_SIGNAL = 'ergora_campaign_screen_owner_notice'
SCREEN_OWNER_NOTICE_RECORD = 'screen-owner-notice'
EXTERNAL_NOTICE_RECORD = 'external-owner-notice'
SCREEN_OWNER_NOTICE_ACTIVITY = 'ergora_campaign_check_screen_owner_notice'
SCREEN_RESULT_RECOVERY_ACTIVITY = 'ergora_campaign_training_screen_result_recover_receipt'
TRAINING_SCREEN_DIGESTS = ('native_result_sha256', 'screen_result_sha256', 'terminal_output_sha256',
                           'reap_record_sha256', 'clock_sha256')
TRAINING_SCREEN_PROOF = ('native_result_state', 'decision', 'performance_state', 'verification_experiment_id',
                         'full_execution_authorized', 'diagnostics')
TRAINING_GPU_RELEASE_ACTIVITY = 'ergora_campaign_training_gpu_release_readback'
TRAINING_GPU_RELEASE_SOURCE = 'training_gpu_release'
RELEASE_RECOVERY_ACTIVITY = 'ergora_campaign_recover_training_gpu_release'
READBACK_ALREADY_ADMITTED = 'readback_already_admitted'
RECIPIENT_ACTIVITY = 'ergora_campaign_codex_recipient'
ASSIGNMENT_ATTEMPT = 'assignment-attempt'
ASSIGNMENT_REFUSAL = 'assignment-refusal'
# Last whole UTC second supported by both Python datetime and protobuf Timestamp.
MAX_EXPIRY = 253_402_300_799


def uuid_text(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def workflow_id(project, campaign):
    return f'ergora-campaign:{project}:{campaign}'


def worker_queue(project, campaign, scheduler, creation_id):
    suffix = identity({'queue': scheduler['task_queue'], 'creation_id': creation_id})
    return f'ergora-campaign-{project}-{campaign}-{suffix}'


def tasks_by_id(opening):
    return {task['task_id']: task for task in opening['plan'].get('tasks', ())}


def acceptance_contracts_by_id(opening: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item['parent_task_id']: item for item in opening['plan'].get('acceptance_contracts', ())}


def training_readback_task(task):
    return task is not None and isinstance(task['source'], dict) and task['source'].get('kind') in (
        TRAINING_RESULT_SOURCE, TRAINING_SCREEN_SOURCE, TRAINING_GPU_RELEASE_SOURCE)


def training_screen_task(task):
    return training_readback_task(task) and task['source']['kind'] == TRAINING_SCREEN_SOURCE


def screen_owner_notice_task(task):
    return training_screen_task(task) and task.get('wake_on_screen_owner_notice') is True


def screen_owner_notice(opening, run_id, task, reap_sha):
    if not screen_owner_notice_task(task) or not sha256(reap_sha):
        raise ValueError('Campaign screen notice requires its selected original reap digest')
    return {'opening_sha256': identity(opening), 'run_id': run_id, 'task_id': task['task_id'],
            'source_sha256': identity(task['source']), 'reap_record_sha256': reap_sha}


def require_screen_owner_notice(opening, run_id, task, notice):
    if (not isinstance(notice, dict)
            or notice != screen_owner_notice(opening, run_id, task, notice.get('reap_record_sha256'))):
        raise ValueError('Campaign screen notice differs from the frozen original source')
    return notice


def screen_owner_notice_activity_id(notice):
    return SCREEN_OWNER_NOTICE_RECORD + ':' + identity(notice)




def training_gpu_release_task(task):
    return training_readback_task(task) and task['source']['kind'] == TRAINING_GPU_RELEASE_SOURCE


def has_pending_checks(opening):
    return any(task['source'].get('pending') is True for task in tasks_by_id(opening).values())


def rollover_task(opening):
    plan = opening['plan']
    tasks = plan.get('tasks', ())
    if plan.get('rollover') is True and len(tasks) == 1:
        task = tasks[0]
        if task['source'].get('pending') is True and 'readback' not in task and 'recipient' not in task:
            return task
    return None


def readback_task(opening):
    return next((task for task in opening['plan'].get('tasks', ()) if 'readback' in task), None)


def fixed_owner_cutoff(task):
    window = task['readback']
    if task.get('owner_notice_through_deadline') is True:
        return window['deadline_at'] - READBACK_CLEANUP_SECONDS
    return window['due_at']


def external_notice_scope(opening, run_id, task):
    return {'kind': 'github_actions', 'opening_sha256': identity(opening), 'run_id': run_id,
            'task_id': task['task_id'], 'source_sha256': identity(task['source'])}


def readback_activity(task):
    if training_gpu_release_task(task):
        return TRAINING_GPU_RELEASE_ACTIVITY
    if training_screen_task(task):
        return TRAINING_SCREEN_ACTIVITY
    return TRAINING_READBACK_ACTIVITY if training_readback_task(task) else READBACK_ACTIVITY


def recipient_task(opening):
    task = readback_task(opening)
    return task if task is not None and 'recipient' in task else None


def local_readback_stop(opening):
    return recipient_task(opening) is not None or training_readback_task(readback_task(opening))


def assignment_task(opening):
    return opening['plan'].get('assignment', {}).get('next_task')


def recipient_delivery_attempts(opening, intent):
    if not intent['wake_id'].startswith('codex-assignment:'):
        return 1
    assigned = assignment_task(opening)
    return 2 if assigned is not None and 'successor' in assigned and assigned['task_id'] == intent.get('task_id') else 1


def training_assignment_task(opening):
    task = recipient_task(opening)
    if task is not None and assignment_task(opening) is not None:
        source = task['source']
        if source.get('kind') == TRAINING_RESULT_SOURCE and source.get('wait_for_live') is True:
            return task
    return None


def is_completed_first_owner_notice(task, update_id, job):
    return (task.get('admit_completed_before_first_wait') is True
            and isinstance(update_id, str) and update_id.startswith(FIXED_OWNER_UPDATE_PREFIX)
            and isinstance(job, dict) and job.get('status') == 'succeeded' and 'waiting_receipt_sha256' not in job)


def reobservation_task(task):
    return task is not None and task.get('reobserve_full_result_after_reader_loss') is True


def verify_registration(state, opening):
    """Verify the original published registration for this saved campaign."""
    from ergora.configuration import registrations

    selected = opening['registration']
    original = registrations.published_project(state.root, opening['project'], selected['operation_id'],
                                               selected['intent_sha256'])
    if original['registration']['sha256'] != selected['sha256'] or original['revision'] > opening['project_revision']:
        raise ValueError('Campaign original registration identity differs')
    return original


def require_check_project(state, opening):
    """Return the same project snapshot that matches the original fixed-check authority."""
    from ergora.configuration import projects, registrations

    project = state.project(opening['project'])
    if project['revision'] != opening['project_revision']:
        raise ValueError('Project revision changed; use the original approved revision before dispatch')
    if (training_readback_task(readback_task(opening))
            and 'training-optimization' not in project.get('registration', {}).get('definition', {}).get('templates', ())):
        raise ValueError('Campaign training result requires the selected registered training project')
    config = projects.effective_configuration(project)
    del config['sha256']
    scheduler = config['layers']['scheduler']
    if (scheduler['source']['kind'] != 'project' or scheduler['binding']['tool'] != 'temporal'
            or scheduler['binding'] != opening['scheduler']):
        raise ValueError('Original project scheduler changed before task observation')
    # The opening pins the whole configuration as validated when the campaign was admitted.
    # Recheck that digest with its original validation labels for the retired bindings.
    scheduler['validation'] = {'valid': True}
    optimizer = config['layers']['optimizer']
    if optimizer['binding']['tool'] == 'gepa':
        optimizer['validation'] = {'valid': True}
    if (identity(config) != opening['configuration_sha256']
            or registrations.publication_identity(state.root, project) != opening['registration']):
        raise ValueError('Original project registration or scheduler changed before task observation')
    return project


def attempt_document(opening, attempt_id):
    return {'schema_version': 1, 'attempt_id': attempt_id, 'opening_sha256': identity(opening),
            'workflow_id': opening['workflow_id']}


def result_document(opening, attempt, run_id):
    return {'schema_version': 1, 'workflow_id': opening['workflow_id'], 'run_id': run_id,
            'opening_sha256': identity(opening), 'attempt_sha256': identity(attempt)}


def _update_intent(opening, start_attempt_sha256, run_id, operation):
    return {'schema_version': 1, 'operation': operation, 'workflow_id': opening['workflow_id'], 'run_id': run_id,
            'opening_sha256': identity(opening), 'start_attempt_sha256': start_attempt_sha256}


def stop_intent(opening, start_attempt_sha256, run_id):
    return _update_intent(opening, start_attempt_sha256, run_id, 'stop')


def update_attempt(intent, update_id):
    return {'schema_version': 1, 'intent_sha256': identity(intent), 'update_id': update_id}


def validate_stop_attempt(intent, attempt):
    update_id = attempt.get('update_id')
    prefix = 'ergora-campaign-stop:'
    if (not isinstance(update_id, str) or not update_id.startswith(prefix) or not uuid_text(update_id[len(prefix):])
            or identity(attempt) != identity(update_attempt(intent, update_id))):
        raise ValueError('Campaign stop attempt differs from the original intent or Update ID')


def update_receipt(intent, attempt, decision):
    return {'schema_version': 1, 'decision': decision, 'intent_sha256': identity(intent),
            'attempt_sha256': identity(attempt), 'update_id': attempt['update_id'], 'run_id': intent['run_id']}


def require_stop_receipt(intent, attempt, receipt):
    if (not isinstance(receipt, dict) or receipt.get('decision') not in ('accepted', 'expired')
            or identity(receipt) != identity(update_receipt(intent, attempt, receipt['decision']))):
        raise ValueError('Campaign stop receipt differs from its exact original Update')
    return receipt
