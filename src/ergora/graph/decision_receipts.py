"""Acceptance contract validation, evidence references, successor intents, and decision commands."""

import re
from typing import Any

from ergora.graph import acceptance_contracts
from ergora.graph.receipt_fields import (
    ACCEPTANCE_NON_ACCEPTING_DISPOSITIONS,
    ACCEPTANCE_PARENT_OUTCOMES,
    ACCEPTANCE_UPDATE_PREFIX,
    ACCEPTANCE_WORK_UNIT_DISPOSITIONS,
    MAX_ACCEPTANCE_CONTRACTS,
    _update_intent,
    acceptance_contracts_by_id,
    assignment_task,
    safe_id,
    tasks_by_id,
    training_readback_task,
    update_attempt,
    update_receipt,
)
from ergora.identity import git_oid, nonblank_text
from ergora.storage.assets import canonical_sha256 as identity

evidence_ref_id = acceptance_contracts.evidence_ref_id
has_work_unit_evidence = acceptance_contracts.has_work_unit_evidence
require_passed_work_units = acceptance_contracts.require_passed_work_units
require_same_successor = acceptance_contracts.require_same_successor
successor_dedup_key = acceptance_contracts.successor_dedup_key
validate_evidence_ref = acceptance_contracts.validate_evidence_ref
validate_explicit_wait = acceptance_contracts.validate_explicit_wait
validate_resource_release = acceptance_contracts.validate_resource_release
validate_successor_intent = acceptance_contracts.validate_successor_intent

_validate_human_approval_requirement = acceptance_contracts.validate_human_approval_requirement
_validate_required_resource_releases = acceptance_contracts.validate_required_resource_releases


def validate_acceptance_contracts(contracts: Any, tasks: Any = ()) -> None:
    if not isinstance(contracts, list) or not 1 <= len(contracts) <= MAX_ACCEPTANCE_CONTRACTS:
        raise ValueError(f'Campaign acceptance_contracts requires 1–{MAX_ACCEPTANCE_CONTRACTS} frozen contracts')
    declared_tasks = {task['task_id']: task for task in tasks if isinstance(task, dict) and 'task_id' in task}
    required = {
        'parent_task_id',
        'contract_revision',
        'authority_version',
        'authorized_deciders',
        'declared_obligations',
        'allow_negative_work_unit_closure',
        'allow_legitimate_negative_closure',
    }
    optional = {'owner', 'paused', 'task_ids', 'required_work_units', 'target_head_sha', 'required_human_approval',
                'fixed_check_publisher'}
    seen: set[str] = set()
    for contract in contracts:
        if not isinstance(contract, dict) or contract.keys() - optional != required:
            raise ValueError('Campaign acceptance contract requires exact frozen fields')
        parent_id = contract['parent_task_id']
        if not safe_id(parent_id) or parent_id in seen:
            raise ValueError('Campaign acceptance contract requires a unique safe parent_task_id')
        seen.add(parent_id)
        if type(contract['contract_revision']) is not int or contract['contract_revision'] < 1:
            raise ValueError('Campaign acceptance contract_revision must be a positive integer')
        if type(contract['authority_version']) is not int or contract['authority_version'] < 1:
            raise ValueError('Campaign acceptance authority_version must be a positive integer')
        deciders = contract['authorized_deciders']
        if (not isinstance(deciders, list) or not deciders
                or not all(nonblank_text(item) for item in deciders) or len(set(deciders)) != len(deciders)):
            raise ValueError('Campaign acceptance authorized_deciders must be unique nonblank identifiers')
        if any(item.startswith('publisher:') for item in deciders):
            raise ValueError('Fixed-check publishers use their dedicated authority, outside authorized_deciders')
        obligations = contract['declared_obligations']
        if (not isinstance(obligations, list)
                or not all(safe_id(item) for item in obligations) or len(set(obligations)) != len(obligations)):
            raise ValueError('Campaign acceptance declared_obligations must be distinct safe IDs')
        if (type(contract['allow_negative_work_unit_closure']) is not bool
                or type(contract['allow_legitimate_negative_closure']) is not bool):
            raise ValueError('Campaign acceptance negative-closure permissions must be Booleans')
        if 'owner' in contract and not nonblank_text(contract['owner']):
            raise ValueError('Campaign acceptance owner must be nonblank text')
        if 'paused' in contract and type(contract['paused']) is not bool:
            raise ValueError('Campaign acceptance paused flag must be a Boolean')
        if 'task_ids' in contract:
            task_ids = contract['task_ids']
            if (not isinstance(task_ids, list) or not task_ids
                    or not all(safe_id(item) and item in declared_tasks for item in task_ids)
                    or len(set(task_ids)) != len(task_ids)):
                raise ValueError('Campaign acceptance task_ids must reference distinct declared plan tasks')
        if 'required_work_units' in contract:
            units = contract['required_work_units']
            if not isinstance(units, list) or not all(safe_id(item) for item in units) or len(set(units)) != len(units):
                raise ValueError('Campaign acceptance required_work_units must be distinct safe IDs')
        if 'target_head_sha' in contract and not git_oid(contract['target_head_sha']):
            raise ValueError('Campaign acceptance target_head_sha requires a full lowercase Git object ID')
        if 'required_human_approval' in contract:
            _validate_human_approval_requirement(contract['required_human_approval'])
        if 'fixed_check_publisher' in contract:
            _validate_fixed_check_publisher(contract, declared_tasks)


def _validate_fixed_check_publisher(contract: dict, tasks: dict) -> None:
    publisher = contract['fixed_check_publisher']
    if (not isinstance(publisher, dict) or publisher.keys() != {'name', 'secret_env', 'task_id'}
            or not safe_id(publisher['name']) or not safe_id(publisher['task_id'])
            or not isinstance(publisher['secret_env'], str)
            or re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', publisher['secret_env']) is None):
        raise ValueError('Campaign fixed-check publisher requires a name, secret environment reference and task ID')
    task_id = publisher['task_id']
    task = tasks.get(task_id)
    if (task is None or training_readback_task(task) or 'readback' in task
            or task_id not in contract.get('task_ids', ())
            or contract.get('required_work_units') != [task_id] or contract['declared_obligations']
            or 'required_human_approval' in contract or 'target_head_sha' in contract):
        raise ValueError('Campaign fixed-check publisher requires a standalone manually observed fixed-check contract')


def fixed_check_publisher_actor(publisher: dict) -> str:
    return 'publisher:' + publisher['name']


def fixed_check_acceptance_decision(contract: dict, task: dict, *, update_id: str, receipt_sha256: str) -> dict:
    parent_id, task_id = contract['parent_task_id'], task['task_id']
    source = task['source']
    return {
        'parent_task_id': parent_id, 'contract_revision': contract['contract_revision'],
        'authority_version': contract['authority_version'], 'work_unit_id': task_id,
        'work_unit_disposition': 'accepted_work_unit', 'parent_outcome': 'accepted',
        'decided_by': fixed_check_publisher_actor(contract['fixed_check_publisher']),
        'evidence_refs': [{
            'producer': source['operation_id'], 'producer_role': 'fixed_check_owner',
            'task_id': parent_id, 'work_unit_id': task_id, 'attempt_id': update_id,
            'receipt_sha256': receipt_sha256, 'scope': 'fixed_check',
            'candidate_sha': source['candidate_sha'],
        }],
        'successor_intents': [], 'explicit_wait': None,
    }


def _require_fixed_check_publisher_decision(contract: dict, tasks: dict, decision: dict, observed_receipts) -> None:
    task_id = contract['fixed_check_publisher']['task_id']
    evidence = decision['evidence_refs'][0]
    expected = fixed_check_acceptance_decision(
        contract, tasks[task_id], update_id=evidence['attempt_id'], receipt_sha256=evidence['receipt_sha256'],
    )
    if decision != expected:
        raise ValueError('Campaign fixed-check publisher can only accept its selected original fixed check')
    if observed_receipts is not None:
        receipt = observed_receipts.get(task_id)
        if (receipt is None or receipt.get('decision') != 'observed' or receipt.get('task_id') != task_id
                or receipt.get('update_id') != evidence['attempt_id']):
            raise ValueError('Campaign fixed-check publication requires its verified original terminal Update')


def require_assignment_successor(opening, successor):
    assigned = assignment_task(opening)
    if assigned is None or 'successor' not in assigned:
        return
    bound = assigned['successor']
    key = successor['successor_key']
    if key['parent_task_id'] != bound['parent_task_id'] or key['obligation_id'] != bound['obligation_id']:
        return
    role = opening['plan']['assignment']['assignee']['role']
    recipient = assigned['recipient']
    if (successor['owner'] != role or successor['scope'] != bound['scope']
            or successor['verifiable_endpoint'] != 'native-turn://' + recipient['intent_id']
            or successor.get('budget', {}) not in ({}, {'timeout_seconds': recipient['timeout_seconds']})):
        raise ValueError('Campaign assignment requires the frozen successor owner, scope, endpoint and budget')


def acceptance_record_name(command_id: str) -> str:
    return 'acceptance-' + command_id


def acceptance_intent(opening: dict[str, Any], start_attempt_sha256: str, run_id: str,
                      decision: dict[str, Any]) -> dict[str, Any]:
    return {**_update_intent(opening, start_attempt_sha256, run_id, 'record_acceptance'), 'decision': decision}


def _matches_human_approval(ref: dict[str, Any], required: dict[str, Any]) -> bool:
    return (
        ref['producer_role'] == 'human_approver'
        and ref['producer'] == required['approver']
        and ref.get('plan_sha256') == required['plan_sha256']
        and ref.get('candidate_sha') == required['candidate_sha']
        and nonblank_text(ref.get('decision_id'))
    )


def _validate_acceptance_decision(
    opening: dict[str, Any],
    decision: Any,
    *,
    prior_evidence_refs: list[dict[str, Any]] | None = None,
    prior_work_units: dict[str, Any] | None = None,
    observed_receipts: dict[str, dict[str, Any]] | None = None,
    authenticated_actor: str | None = None,
) -> dict[str, Any]:
    required = {
        'parent_task_id',
        'contract_revision',
        'authority_version',
        'work_unit_id',
        'work_unit_disposition',
        'parent_outcome',
        'decided_by',
        'evidence_refs',
        'successor_intents',
        'explicit_wait',
    }
    optional = {'resource_releases'}
    if not isinstance(decision, dict) or decision.keys() - optional != required:
        raise ValueError('Campaign acceptance decision requires exact structured fields')
    contracts = acceptance_contracts_by_id(opening)
    parent_id = decision['parent_task_id']
    if not safe_id(parent_id) or parent_id not in contracts:
        raise ValueError('Campaign acceptance decision references an undeclared parent_task_id')
    contract = contracts[parent_id]
    if decision['contract_revision'] != contract['contract_revision']:
        raise ValueError('Campaign acceptance contract_revision differs from the frozen contract')
    if decision['authority_version'] != contract['authority_version']:
        raise ValueError('Campaign acceptance authority_version differs from the frozen contract')
    publisher = contract.get('fixed_check_publisher')
    is_publisher = publisher is not None and decision['decided_by'] == fixed_check_publisher_actor(publisher)
    authorized = is_publisher or decision['decided_by'] in contract['authorized_deciders']
    if authenticated_actor is not None and (
        not nonblank_text(authenticated_actor)
        or decision['decided_by'] != authenticated_actor
        or not authorized
    ):
        raise ValueError('Authenticated caller identity does not match authorized acceptance decider')
    if not authorized:
        raise ValueError('Campaign acceptance decider is not authorized by the frozen contract')
    work_unit_id = decision['work_unit_id']
    disposition = decision['work_unit_disposition']
    outcome = decision['parent_outcome']
    if (not safe_id(work_unit_id) or disposition not in ACCEPTANCE_WORK_UNIT_DISPOSITIONS
            or outcome not in ACCEPTANCE_PARENT_OUTCOMES):
        raise ValueError('Campaign acceptance has an invalid work_unit_id, disposition or parent_outcome')
    evidence_refs = decision['evidence_refs']
    if not isinstance(evidence_refs, list) or not evidence_refs:
        raise ValueError('Campaign acceptance decision requires at least one original evidence reference')
    declared_tasks = tasks_by_id(opening)
    bound_task_ids = set(contract.get('task_ids', ()))
    for ref in evidence_refs:
        validate_evidence_ref(ref, parent_task_id=parent_id)
        if observed_receipts is not None and (ref['work_unit_id'] in bound_task_ids or ref['work_unit_id'] in declared_tasks):
            observed = observed_receipts.get(ref['work_unit_id'])
            if observed is None:
                raise ValueError('Campaign acceptance references a declared task without an original observed receipt')
            if ref['receipt_sha256'] != identity(observed):
                raise ValueError('Campaign acceptance receipt_sha256 differs from the original observed task receipt')
    if is_publisher:
        if prior_evidence_refs:
            raise ValueError('Campaign fixed-check publisher requires a parent with no prior decisions')
        _require_fixed_check_publisher_decision(contract, declared_tasks, decision, observed_receipts)
    if disposition == 'rejected_variant_closed' and not contract['allow_negative_work_unit_closure']:
        raise ValueError('Campaign acceptance contract forbids negative Work Unit closure')
    if outcome == 'closed_legitimately' and not contract['allow_legitimate_negative_closure']:
        raise ValueError('Campaign acceptance contract forbids legitimate negative parent closure')
    if outcome == 'accepted' and disposition in ACCEPTANCE_NON_ACCEPTING_DISPOSITIONS:
        raise ValueError('Negative or non-accepting Work Unit disposition cannot mark the parent task accepted')
    if 'target_head_sha' in contract:
        target_sha = contract['target_head_sha']
        ci_refs = [ref for ref in evidence_refs if ref['producer_role'] == 'ci_provider']
        for ref in ci_refs:
            if ref.get('head_sha') != target_sha:
                raise ValueError('CI evidence head_sha differs from the frozen contract target_head_sha')
    for ref in evidence_refs:
        if ref['scope'] == 'human_plan_approval' and ref['producer_role'] != 'human_approver':
            raise ValueError('Non-human producer cannot supply human_plan_approval evidence')
    # Saved commands and the Update validator can inspect one packet at a time.
    # The live admission and History projection supply the original prior decisions.
    if outcome == 'accepted' and prior_evidence_refs is not None:
        accumulated = [*prior_evidence_refs, *evidence_refs]
        if 'target_head_sha' in contract and not any(
            ref['producer_role'] == 'ci_provider' and ref.get('head_sha') == contract['target_head_sha']
            for ref in accumulated
        ):
            raise ValueError('CI acceptance requires a verified ci_provider receipt bound to target_head_sha')
        if 'required_human_approval' in contract and not any(
            _matches_human_approval(ref, contract['required_human_approval']) for ref in accumulated
        ):
            raise ValueError('Parent task acceptance requires authorized human approval bound to plan and candidate')
        require_passed_work_units(
            contract.get('required_work_units', ()), prior_work_units, work_unit_id,
            has_work_unit_evidence(evidence_refs, work_unit_id),
        )
    successors = decision['successor_intents']
    explicit_wait = decision['explicit_wait']
    if not isinstance(successors, list):
        raise ValueError('Campaign acceptance successor_intents must be a list')
    if outcome == 'open_with_successors':
        if not successors or explicit_wait is not None:
            raise ValueError('open_with_successors requires at least one named successor and no explicit_wait')
        seen_keys: set[str] = set()
        for item in successors:
            dedup_id = validate_successor_intent(item, project=opening['project'], contract=contract)
            require_assignment_successor(opening, item)
            if dedup_id in seen_keys:
                raise ValueError('Duplicate successor_key inside a single acceptance decision command')
            seen_keys.add(dedup_id)
    elif outcome == 'open_waiting':
        if explicit_wait is None or successors:
            raise ValueError('open_waiting requires an explicit_wait and no successor_intents')
        validate_explicit_wait(explicit_wait, contract=contract)
    elif successors or explicit_wait is not None:
        raise ValueError('Terminal parent acceptance outcome cannot emit successors or explicit_wait')
    releases = decision.get('resource_releases', [])
    if not isinstance(releases, list):
        raise ValueError('Campaign acceptance resource_releases must be a list')
    for release in releases:
        validate_resource_release(release)
    return contract


def validate_acceptance_command(
    opening: dict[str, Any],
    start_attempt_sha256: str,
    run_id: str,
    command: Any,
    *,
    prior_evidence_refs: list[dict[str, Any]] | None = None,
    prior_work_units: dict[str, Any] | None = None,
    observed_receipts: dict[str, dict[str, Any]] | None = None,
    authenticated_actor: str | None = None,
) -> dict[str, Any]:
    if not isinstance(command, dict) or command.keys() != {'intent', 'attempt'}:
        raise ValueError('Campaign acceptance command requires its complete intent and attempt')
    intent, attempt = command['intent'], command['attempt']
    if not isinstance(intent, dict) or not isinstance(attempt, dict):
        raise ValueError('Campaign acceptance requires structured intent and attempt')
    decision = intent.get('decision')
    contract = _validate_acceptance_decision(
        opening,
        decision,
        prior_evidence_refs=prior_evidence_refs,
        prior_work_units=prior_work_units,
        observed_receipts=observed_receipts,
        authenticated_actor=authenticated_actor,
    )
    if not isinstance(decision, dict):
        raise RuntimeError("Validated acceptance decision must be a mapping")
    if identity(intent) != identity(acceptance_intent(opening, start_attempt_sha256, run_id, decision)):
        raise ValueError('Campaign acceptance intent does not bind the original opening, Run and decision')
    update_id = attempt.get('update_id')
    if (not isinstance(update_id, str) or not update_id.startswith(ACCEPTANCE_UPDATE_PREFIX)
            or not safe_id(update_id[len(ACCEPTANCE_UPDATE_PREFIX):])
            or identity(attempt) != identity(update_attempt(intent, update_id))):
        raise ValueError('Campaign acceptance attempt differs from its original intent or Update ID')
    return contract


def acceptance_receipt(command: dict[str, Any]) -> dict[str, Any]:
    intent, attempt = command['intent'], command['attempt']
    decision = intent['decision']
    return {
        **update_receipt(intent, attempt, 'recorded'),
        'parent_task_id': decision['parent_task_id'],
        'contract_revision': decision['contract_revision'],
        'authority_version': decision['authority_version'],
        'work_unit_id': decision['work_unit_id'],
        'work_unit_disposition': decision['work_unit_disposition'],
        'parent_outcome': decision['parent_outcome'],
        'evidence_ref_ids': sorted({evidence_ref_id(ref) for ref in decision['evidence_refs']}),
        'successor_keys': [successor_dedup_key(item['successor_key']) for item in decision['successor_intents']],
        'explicit_wait_sha256': (
            identity(decision['explicit_wait']) if decision['explicit_wait'] is not None else None
        ),
    }


def require_acceptance_receipt(intent: dict[str, Any], attempt: dict[str, Any], receipt: Any) -> dict[str, Any]:
    if not isinstance(receipt, dict) or identity(receipt) != identity(acceptance_receipt({'intent': intent, 'attempt': attempt})):
        raise ValueError('Campaign acceptance receipt differs from its exact original Update')
    return receipt
