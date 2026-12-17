"""Campaign plan/task/assignment validation, rollover checkpoints, and fixed-check state."""

import re
from graphlib import CycleError, TopologicalSorter
from uuid import NAMESPACE_URL, uuid5

from ergora.execution.verification import validate_fixed_check_locator, validate_fixed_check_source
from ergora.graph.decision_receipts import validate_acceptance_contracts
from ergora.graph.receipt_fields import (
    FIXED_CHECK_LOCATOR,
    FIXED_CHECK_TERMINAL,
    FIXED_OWNER_UPDATE_PREFIX,
    FIXED_TASK_LOCATOR,
    FIXED_TASK_SOURCE,
    FIXED_TASK_UPDATE_PREFIX,
    MAX_EXPIRY,
    MAX_FIXED_TASKS,
    PENDING_JOB_STATES,
    ROLLOVER_UPDATE_PREFIX,
    TRAINING_RESULT_SOURCE,
    _update_intent,
    acceptance_contracts_by_id,
    is_completed_first_owner_notice,
    readback_task,
    recipient_task,
    reobservation_task,
    rollover_task,
    safe_id,
    screen_owner_notice_task,
    sha256,
    tasks_by_id,
    training_assignment_task,
    training_gpu_release_task,
    training_readback_task,
    training_screen_task,
    update_attempt,
    update_receipt,
    uuid_text,
)
from ergora.graph.wake_evidence import readback_ready_tasks, same_check_observation, validate_recipient
from ergora.identity import nonblank_text
from ergora.storage.assets import canonical_sha256 as identity


def _validate_goal_policy(plan):
    policy = plan['goal_policy']
    if not isinstance(policy, dict) or policy.keys() != {'parent_task_id'} or not safe_id(policy['parent_task_id']):
        raise ValueError('Campaign goal_policy requires an exact parent_task_id')
    tasks = plan.get('tasks', [])
    if (len(tasks) != 1 or training_readback_task(tasks[0]) or 'readback' in tasks[0] or 'assignment' in plan):
        raise ValueError('Campaign Goal Mode requires one manually observed fixed-check task')
    contracts = plan.get('acceptance_contracts', [])
    if len(contracts) != 1 or contracts[0]['parent_task_id'] != policy['parent_task_id']:
        raise ValueError('Campaign Goal Mode requires the selected frozen acceptance contract')
    task_ids = [tasks[0]['task_id']]
    if contracts[0].get('task_ids') != task_ids or contracts[0].get('required_work_units') != task_ids:
        raise ValueError('Campaign Goal Mode acceptance must require the original fixed-check work unit')


def validate_plan(plan):
    required = {'schema_version', 'goal', 'acceptance', 'baseline_commit', 'evidence_format', 'limits'}
    optional = {'tasks', 'rollover', 'assignment', 'acceptance_contracts', 'goal_policy'}
    if (not isinstance(plan, dict) or set(plan) - optional != required
            or type(plan['schema_version']) is not int or plan['schema_version'] != 1):
        raise ValueError('Campaign plan requires schema_version 1 and the complete record-only fields')
    for name in ('goal', 'acceptance', 'evidence_format'):
        if not isinstance(plan[name], str) or not plan[name].strip() or '\0' in plan[name]:
            raise ValueError(f'Campaign plan {name} must be nonempty text')
    if (not isinstance(plan['baseline_commit'], str)
            or re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', plan['baseline_commit']) is None):
        raise ValueError('Campaign baseline_commit requires a full lowercase Git object ID')
    limits = plan['limits']
    if (not isinstance(limits, dict) or set(limits) != {'expires_at'} or type(limits['expires_at']) is not int
            or not 1 <= limits['expires_at'] <= MAX_EXPIRY):
        raise ValueError('Campaign expiry requires a representable absolute UTC Unix second')
    if 'tasks' in plan:
        validate_tasks(plan['tasks'])
        task = readback_task({'plan': plan})
        if task is not None and task['readback']['deadline_at'] > limits['expires_at']:
            raise ValueError('Campaign readback window exceeds the original expiry')
    if 'rollover' in plan and (plan['rollover'] is not True or rollover_task({'plan': plan}) is None):
        raise ValueError('Campaign rollover requires one manually observed pending fixed check')
    if 'acceptance_contracts' in plan:
        if 'rollover' in plan:
            raise ValueError('Campaign acceptance contracts require a single original Run')
        validate_acceptance_contracts(plan['acceptance_contracts'], plan.get('tasks', ()))
    if 'assignment' in plan:
        validate_assignment(plan)
    if 'goal_policy' in plan:
        _validate_goal_policy(plan)
    # Also rejects unpaired Unicode surrogates before an intent can be saved.
    identity(plan)


def _validate_training_locator(task):
    locator = task['source']['locator']
    fields = {'experiment_id', 'workflow_id', 'run_id', 'job_id', 'native_request_sha256', 'attempt_sha256'}
    release = training_gpu_release_task(task)
    if locator.keys() != (fields | {'session_id', 'lease_id'} if release else fields):
        raise ValueError('Campaign training result requires the complete original locator')
    experiment = locator['experiment_id']
    if (not isinstance(experiment, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', experiment) is None
            or locator['workflow_id'] != 'perf-experiment/' + experiment or locator['job_id'] != 'local-perf-' + experiment
            or not isinstance(locator['run_id'], str) or not 1 <= len(locator['run_id']) <= 128
            or not sha256(locator['native_request_sha256']) or not sha256(locator['attempt_sha256'])):
        raise ValueError('Invalid original training result locator')
    if release and (not isinstance(locator['session_id'], str) or re.fullmatch('[a-f0-9]{32}', locator['session_id']) is None
                    or not sha256(locator['lease_id'])):
        raise ValueError('Training GPU release requires the exact original pool session and lease')


def validate_tasks(tasks):
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_FIXED_TASKS:
        raise ValueError(f'Campaign plan requires 1–{MAX_FIXED_TASKS} original tasks when configured')
    dependencies = {}
    scheduled = False
    for task in tasks:
        optional = {'readback', 'recipient', 'wake_on_observe', 'wake_on_owner_notice', 'arm_wait_on_worker',
                    'owner_notice_through_deadline', 'admit_completed_before_first_wait', 'wake_on_screen_owner_notice',
                    'recover_fixed_check_receipt', 'recover_screen_receipt',
                    'recover_release_receipt', 'recover_full_result_receipt', 'reobserve_full_result_after_reader_loss',
                    'github_actions_notice'}
        if not isinstance(task, dict) or task.keys() - optional != {'task_id', 'depends_on', 'source'}:
            raise ValueError('Campaign task requires task_id, depends_on and an exact source')
        task_id, parents, source = task['task_id'], task['depends_on'], task['source']
        if not safe_id(task_id) or task_id in dependencies:
            raise ValueError('Campaign task requires a unique safe ID')
        if not isinstance(parents, list) or not all(safe_id(item) for item in parents) or len(set(parents)) != len(parents):
            raise ValueError('Campaign task dependencies require distinct safe IDs')
        if training_readback_task(task):
            source_keys = {'kind', 'locator'}
            if 'wait_for_live' in source:
                if source['kind'] != TRAINING_RESULT_SOURCE or source['wait_for_live'] is not True:
                    raise ValueError('Campaign live wait requires an explicitly selected managed full training result')
                source_keys.add('wait_for_live')
            if (parents or 'readback' not in task or 'wake_on_observe' in task
                    or source.keys() != source_keys or not isinstance(source['locator'], dict)):
                raise ValueError('Campaign training result requires one root task with a guarded readback and exact locator')
            _validate_training_locator(task)
            pending = True
        else:
            pending = isinstance(source, dict) and source.get('pending') is True
            required = {*FIXED_TASK_LOCATOR, 'pending'} if pending else set(FIXED_TASK_SOURCE)
            if (not isinstance(source, dict) or source.keys() != required
                    or type(source['project_revision']) is not int or source['project_revision'] < 1
                    or not isinstance(source['job_id'], str) or re.fullmatch(r'check-[0-9a-f]{40}-[0-9a-f]{24}', source['job_id']) is None
                    or not all(sha256(source[key]) for key in ('authorization_sha256', 'verification_sha256'))):
                raise ValueError('Campaign task source requires the exact original fixed-check Job identity')
            locator = {key: source[key] for key in FIXED_CHECK_LOCATOR}
            if pending:
                validate_fixed_check_locator(locator)
            else:
                validate_fixed_check_source({**locator, **{key: source[key] for key in FIXED_CHECK_TERMINAL}})
        if 'readback' in task:
            window = task['readback']
            if (scheduled or not pending or not isinstance(window, dict) or window.keys() != {'due_at', 'deadline_at'}
                    or type(window['due_at']) is not int or type(window['deadline_at']) is not int
                    or not 1 <= window['due_at'] < window['deadline_at'] <= MAX_EXPIRY):
                raise ValueError('Campaign admits one original readback window on an explicitly pending task')
            scheduled = True
        if 'recipient' in task:
            validate_recipient(task['recipient'])
            if 'readback' not in task:
                raise ValueError('Campaign Codex recipient requires the selected original timed readback')
        if 'wake_on_observe' in task and (task['wake_on_observe'] is not True or 'recipient' not in task):
            raise ValueError('Campaign manual wake requires an explicitly enabled original timed recipient')
        if 'wake_on_owner_notice' in task and (task['wake_on_owner_notice'] is not True
                or task.get('wake_on_observe') is not True or training_readback_task(task)):
            raise ValueError('Campaign owner notification requires the selected common fixed-check wake')
        if 'arm_wait_on_worker' in task and (task['arm_wait_on_worker'] is not True
                or task.get('wake_on_owner_notice') is not True or parents):
            raise ValueError('Campaign Worker arming requires an explicitly selected root fixed-check owner notice')
        if 'owner_notice_through_deadline' in task and (task['owner_notice_through_deadline'] is not True
                or task.get('arm_wait_on_worker') is not True):
            raise ValueError('Campaign extended owner notice requires an explicitly selected automatic first wait')
        if 'github_actions_notice' in task:
            if (task.get('owner_notice_through_deadline') is not True
                    or task.get('admit_completed_before_first_wait') is not True):
                raise ValueError('GitHub Actions notice requires observation through the original deadline '
                                 'and admission of a completed first observation')
            from ergora.graph.signed_notice import validate_source

            validate_source(task['github_actions_notice'])
        if 'admit_completed_before_first_wait' in task and (
                task['admit_completed_before_first_wait'] is not True or task.get('arm_wait_on_worker') is not True):
            raise ValueError('Campaign completed first observation requires automatic fixed-check owner observation')
        if 'wake_on_screen_owner_notice' in task and (not screen_owner_notice_task(task) or 'recipient' not in task):
            raise ValueError('Campaign screen owner notification requires the selected original screen and recipient')
        if 'recover_fixed_check_receipt' in task and (task['recover_fixed_check_receipt'] is not True
                or task.get('wake_on_observe') is not True or training_readback_task(task)):
            raise ValueError('Campaign fixed-check receipt recovery requires the selected common fixed-check wake')
        if 'recover_release_receipt' in task and (task['recover_release_receipt'] is not True
                or not training_gpu_release_task(task) or 'recipient' not in task):
            raise ValueError('Campaign receipt recovery requires the selected original GPU release and recipient')
        if 'recover_screen_receipt' in task and (task['recover_screen_receipt'] is not True
                or not training_screen_task(task) or 'recipient' not in task):
            raise ValueError('Campaign receipt recovery requires the selected original training screen and recipient')
        if 'recover_full_result_receipt' in task and (task['recover_full_result_receipt'] is not True
                or not training_readback_task(task) or source['kind'] != TRAINING_RESULT_SOURCE or 'recipient' not in task):
            raise ValueError('Campaign receipt recovery requires the selected original full training result and recipient')
        if 'reobserve_full_result_after_reader_loss' in task and (not reobservation_task(task)
                or not training_readback_task(task) or source['kind'] != TRAINING_RESULT_SOURCE
                or source.get('wait_for_live') is not True or 'recipient' not in task
                or 'recover_full_result_receipt' in task):
            raise ValueError('Campaign re-observation requires a selected live full-result wait and recipient')
        dependencies[task_id] = parents
    if any(parent not in dependencies for parents in dependencies.values() for parent in parents):
        raise ValueError('Campaign task dependency is absent from the frozen plan')
    try:
        TopologicalSorter(dependencies).prepare()
    except CycleError as error:
        raise ValueError('Campaign task dependencies contain a cycle') from error


def validate_assignment(plan):
    assignment = plan['assignment']
    first = recipient_task({'plan': plan})
    if (first is None or 'rollover' in plan or not isinstance(assignment, dict)
            or assignment.keys() != {'assignee', 'waiting_task_id', 'next_task'}
            or assignment['waiting_task_id'] != first['task_id']):
        raise ValueError('Campaign assignment requires the original selected waiting task')
    if training_readback_task(first) and training_assignment_task({'plan': plan}) is None:
        raise ValueError('Campaign training assignment requires the selected managed full-result live wait')
    assignee, task = assignment['assignee'], assignment['next_task']
    if (not isinstance(assignee, dict) or assignee.keys() != {'role', 'generation'}
            or not safe_id(assignee['role']) or type(assignee['generation']) is not int or assignee['generation'] < 1):
        raise ValueError('Campaign assignment requires one exact role and permission generation')
    if (not isinstance(task, dict) or task.keys() - {'successor'} != {'task_id', 'recipient'} or not safe_id(task['task_id'])
            or task['task_id'] in tasks_by_id({'plan': plan})):
        raise ValueError('Campaign assignment requires a distinct independent task ID')
    validate_recipient(task['recipient'])
    if task['recipient']['session_id'] == first['recipient']['session_id']:
        raise ValueError('Campaign independent task requires a separately selected native session')
    if 'successor' in task:
        if training_readback_task(first) or first.get('arm_wait_on_worker') is True:
            raise ValueError('Campaign assignment successor requires a fixed check with an explicit waiting observation')
        selected = task['successor']
        contracts = acceptance_contracts_by_id({'plan': plan})
        if (not isinstance(selected, dict) or selected.keys() != {'parent_task_id', 'obligation_id', 'scope'}
                or not safe_id(selected['parent_task_id']) or not safe_id(selected['obligation_id'])
                or not nonblank_text(selected['scope'])
                or selected['parent_task_id'] not in contracts
                or selected['obligation_id'] not in contracts[selected['parent_task_id']]['declared_obligations']):
            raise ValueError('Campaign assignment successor must select a declared acceptance obligation')


def rollover_intent(opening, start_attempt_sha256, run_id, waiting_sha256):
    return {**_update_intent(opening, start_attempt_sha256, run_id, 'rollover'),
            'waiting_receipt_sha256': waiting_sha256}


def validate_rollover_command(opening, start_attempt_sha256, run_id, command):
    if (rollover_task(opening) is None or not uuid_text(run_id) or not isinstance(command, dict)
            or command.keys() != {'intent', 'attempt'}):
        raise ValueError('Campaign rollover requires the saved original first Run and waiting task')
    intent, attempt = command['intent'], command['attempt']
    if not isinstance(intent, dict) or not isinstance(attempt, dict):
        raise ValueError('Campaign rollover requires the complete original command')
    waiting_sha = intent.get('waiting_receipt_sha256')
    update_id = attempt.get('update_id')
    if (not sha256(waiting_sha)
            or identity(intent) != identity(rollover_intent(opening, start_attempt_sha256, run_id, waiting_sha))
            or not isinstance(update_id, str) or not update_id.startswith(ROLLOVER_UPDATE_PREFIX)
            or not uuid_text(update_id[len(ROLLOVER_UPDATE_PREFIX):])
            or identity(attempt) != identity(update_attempt(intent, update_id))):
        raise ValueError('Campaign rollover command differs from its original Run, wait or Update attempt')


def require_rollover_receipt(intent, attempt, receipt):
    if identity(receipt) != identity(update_receipt(intent, attempt, 'committed')):
        raise ValueError('Campaign rollover receipt differs from its exact original Update')
    return receipt


def rollover_checkpoint(opening, start_attempt_sha256, first_run_id, waiting, command):
    return {'schema_version': 1, 'opening_sha256': identity(opening), 'start_attempt_sha256': start_attempt_sha256,
            'predecessor_run_id': first_run_id, 'waiting_receipt': waiting, 'rollover_command': command}


def restore_rollover(opening, start_attempt_sha256, first_run_id, checkpoint):
    task = rollover_task(opening)
    if (task is None or not isinstance(checkpoint, dict)
            or checkpoint.keys() != {'schema_version', 'opening_sha256', 'start_attempt_sha256',
                                     'predecessor_run_id', 'waiting_receipt', 'rollover_command'}):
        raise ValueError('Campaign successor lacks its original rollover checkpoint')
    waiting, command = checkpoint['waiting_receipt'], checkpoint['rollover_command']
    validate_rollover_command(opening, start_attempt_sha256, first_run_id, command)
    fixed_task_state(opening, start_attempt_sha256, first_run_id, {}, {task['task_id']: waiting})
    exact = rollover_checkpoint(opening, start_attempt_sha256, first_run_id, waiting, command)
    if (identity(checkpoint) != identity(exact)
            or identity(waiting) != command['intent']['waiting_receipt_sha256']):
        raise ValueError('Campaign rollover checkpoint differs from its original grant or waiting receipt')
    return {task['task_id']: waiting}


def check_record_name(task_id, *, waiting):
    return ('wait-check-' if waiting else 'check-') + task_id


def check_intent(opening, start_attempt_sha256, run_id, task_id, evidence_sha256, *, job=None):
    operation = 'wait_check' if job is not None and job['status'] in PENDING_JOB_STATES else 'observe_check'
    intent = {**_update_intent(opening, start_attempt_sha256, run_id, operation),
              'task_id': task_id, 'observation_sha256': evidence_sha256}
    return {**intent, 'job': job} if job is not None else intent


def fixed_owner_update_id(intent):
    return FIXED_OWNER_UPDATE_PREFIX + str(uuid5(NAMESPACE_URL, 'ergora:fixed-check-owner:' + identity(intent)))


def _validate_check_job(task, job):
    if task['source'].get('pending') is not True:
        if job is not None:
            raise ValueError('Completed-pin task does not admit staged evidence')
        return
    if isinstance(job, dict):
        if job.keys() == {'status'} and job['status'] in PENDING_JOB_STATES:
            return
        if (job.keys() - {'waiting_receipt_sha256'} == {'status', *FIXED_CHECK_TERMINAL}
                and job['status'] == 'succeeded' and all(sha256(job[key]) for key in FIXED_CHECK_TERMINAL)
                and ('waiting_receipt_sha256' not in job or sha256(job['waiting_receipt_sha256']))):
            return
    raise ValueError('Pending-source task requires exact queued, attempted or passing terminal evidence')


def validate_check_command(opening, start_attempt_sha256, run_id, command):
    if not isinstance(command, dict) or command.keys() != {'intent', 'attempt'}:
        raise ValueError('Campaign check command requires its complete intent and attempt')
    intent, attempt = command['intent'], command['attempt']
    if not isinstance(intent, dict) or not isinstance(attempt, dict):
        raise ValueError('Campaign check requires its structured intent and attempt')
    task_id, evidence, job = intent.get('task_id'), intent.get('observation_sha256'), intent.get('job')
    if not safe_id(task_id) or task_id not in tasks_by_id(opening) or not sha256(evidence):
        raise ValueError('Campaign check intent does not bind the original opening, task and first Run')
    task = tasks_by_id(opening)[task_id]
    if training_readback_task(task):
        raise ValueError('Campaign training result admits only its guarded readback')
    _validate_check_job(task, job)
    if identity(intent) != identity(check_intent(opening, start_attempt_sha256, run_id, task_id, evidence, job=job)):
        raise ValueError('Campaign check intent does not bind the original opening, task and first Run')
    update_id = attempt.get('update_id')
    owner = isinstance(update_id, str) and update_id.startswith(FIXED_OWNER_UPDATE_PREFIX)
    if owner:
        if (task.get('wake_on_owner_notice') is not True or job is None or update_id != fixed_owner_update_id(intent)):
            raise ValueError('Campaign original owner notice differs from its authorized Job and wait')
        if intent['operation'] == 'wait_check':
            if task.get('arm_wait_on_worker') is not True or task['depends_on']:
                raise ValueError('Campaign Worker has no authority to arm the original wait')
        elif 'waiting_receipt_sha256' not in job and not is_completed_first_owner_notice(task, update_id, job):
            raise ValueError('Campaign original owner notice differs from its authorized Job and wait')
    if ((not owner and (not isinstance(update_id, str) or not update_id.startswith(FIXED_TASK_UPDATE_PREFIX)
                        or not uuid_text(update_id[len(FIXED_TASK_UPDATE_PREFIX):])))
            or identity(attempt) != identity(update_attempt(intent, update_id))):
        raise ValueError('Campaign check attempt differs from its original intent or Update ID')


def check_receipt(command):
    intent, attempt = command['intent'], command['attempt']
    decision = 'waiting_job' if intent['operation'] == 'wait_check' else 'observed'
    receipt = {**update_receipt(intent, attempt, decision), 'task_id': intent['task_id'],
               'observation_sha256': intent['observation_sha256']}
    return {**receipt, 'job': intent['job']} if 'job' in intent else receipt


def require_check_receipt(intent, attempt, receipt):
    if identity(receipt) != identity(check_receipt({'intent': intent, 'attempt': attempt})):
        raise ValueError('Campaign check receipt differs from its exact original Update')
    return receipt


def fixed_task_state(opening, start_attempt_sha256, run_id, observations, waits=None, *, waiting_run=None,
                     readback=None):
    tasks = tasks_by_id(opening)
    waits = {} if waits is None else waits
    if not isinstance(observations, dict) or set(observations) - set(tasks):
        raise ValueError('Campaign task state differs from the original plan task set')
    selected = readback_task(opening)
    automatic = readback_ready_tasks(selected, readback or {})
    ready = observations.keys() | automatic
    for task_id in automatic:
        if (not set(tasks[task_id]['depends_on']) <= ready
                or (task_id not in waits and not training_readback_task(tasks[task_id]))):
            raise ValueError('Campaign guarded result lacks its original wait or ready dependencies')
    for expected, receipts in (('observed', observations), ('waiting_job', waits)):
        if not isinstance(receipts, dict) or set(receipts) - set(tasks):
            raise ValueError('Campaign task state differs from the original plan task set')
        for task_id, receipt in receipts.items():
            if (not isinstance(receipt, dict) or receipt.get('decision') != expected
                    or not set(tasks[task_id]['depends_on']) <= ready):
                raise ValueError('Campaign task receipt differs from its original stage or dependencies')
            job = receipt.get('job')
            _validate_check_job(tasks[task_id], job)
            if expected == 'observed' and job is not None:
                wait = waits.get(task_id)
                if job.get('waiting_receipt_sha256') != (identity(wait) if wait is not None else None):
                    raise ValueError('Campaign terminal check differs from its original waiting receipt')
                if task_id in automatic and not same_check_observation(
                        readback, {'observation_sha256': receipt.get('observation_sha256'), **job}):
                    raise ValueError('Campaign original fixed-check observations contradict each other')
            receipt_run = waiting_run if waiting_run is not None and expected == 'waiting_job' else run_id
            intent = check_intent(opening, start_attempt_sha256, receipt_run, task_id,
                                  receipt.get('observation_sha256'), job=job)
            attempt = update_attempt(intent, receipt.get('update_id'))
            validate_check_command(opening, start_attempt_sha256, receipt_run, {'intent': intent, 'attempt': attempt})
            require_check_receipt(intent, attempt, receipt)
    views = {}
    for task_id, task in tasks.items():
        status = ('observed' if task_id in ready else 'waiting_job'
                  if task_id in waits or training_readback_task(task) else
                  'ready' if set(task['depends_on']) <= ready else 'waiting_dependencies')
        view = {**task, 'status': status, 'receipt': observations.get(task_id)}
        if task['source'].get('pending') is True:
            view['waiting_receipt'] = waits.get(task_id)
        views[task_id] = view
    return views
