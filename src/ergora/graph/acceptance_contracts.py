"""Evidence identities, successor obligations, waits and resource releases."""

import re
from typing import Any

from ergora.identity import canonical_sha256, git_oid, nonblank_text, sha256

ACCEPTANCE_NON_ACCEPTING_DISPOSITIONS = frozenset({
    'rejected_variant_closed',
    'inconclusive_retained',
    'failed_attempt_retained',
    'awaiting_dispatch_decision',
})

ACCEPTANCE_TERMINAL_OUTCOMES = frozenset({'accepted', 'closed_legitimately'})

ACCEPTANCE_PRODUCER_ROLES = (
    'fixed_check_owner',
    'work_unit_owner',
    'specialist',
    'ci_provider',
    'reviewer',
    'human_approver',
    'campaign_owner',
)

ACCEPTANCE_EVIDENCE_IDENTITY_FIELDS = (
    'producer',
    'producer_role',
    'task_id',
    'work_unit_id',
    'attempt_id',
    'receipt_sha256',
    'scope',
    'head_sha',
    'candidate_sha',
    'plan_sha256',
    'decision_id',
)


def safe_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', value) is not None


def validate_human_approval_requirement(value: Any) -> None:
    if (not isinstance(value, dict) or value.keys() != {'approver', 'plan_sha256', 'candidate_sha'}
            or not nonblank_text(value['approver']) or not sha256(value['plan_sha256'])
            or not git_oid(value['candidate_sha'])):
        raise ValueError('Acceptance human approval binding requires approver, plan_sha256 and candidate_sha')


def evidence_ref_id(ref: dict[str, Any]) -> str:
    """Canonical SHA-256 identity of one original acceptance evidence reference."""
    core = {field: ref[field] for field in ACCEPTANCE_EVIDENCE_IDENTITY_FIELDS if field in ref}
    return canonical_sha256(core)


def validate_evidence_ref(ref: Any, *, parent_task_id: str) -> None:
    required = {'producer', 'producer_role', 'task_id', 'work_unit_id', 'attempt_id', 'receipt_sha256', 'scope'}
    optional = {'head_sha', 'candidate_sha', 'plan_sha256', 'decision_id'}
    if not isinstance(ref, dict) or ref.keys() - optional != required:
        raise ValueError('Acceptance evidence reference requires exact identity fields')
    if (not nonblank_text(ref['producer']) or ref['producer_role'] not in ACCEPTANCE_PRODUCER_ROLES
            or ref['task_id'] != parent_task_id or not safe_id(ref['work_unit_id'])
            or not nonblank_text(ref['attempt_id']) or not sha256(ref['receipt_sha256'])
            or not nonblank_text(ref['scope'])):
        raise ValueError('Acceptance evidence reference has invalid producer, task, attempt, receipt or scope')
    if 'head_sha' in ref and not git_oid(ref['head_sha']):
        raise ValueError('Acceptance evidence head_sha requires a lowercase Git object ID')
    if 'candidate_sha' in ref and not git_oid(ref['candidate_sha']):
        raise ValueError('Acceptance evidence candidate_sha requires a lowercase Git object ID')
    if 'plan_sha256' in ref and not sha256(ref['plan_sha256']):
        raise ValueError('Acceptance evidence plan_sha256 requires a lowercase SHA-256 digest')
    if 'decision_id' in ref and not nonblank_text(ref['decision_id']):
        raise ValueError('Acceptance evidence decision_id must be nonblank text')


def successor_dedup_key(key: dict[str, Any]) -> str:
    """Canonical deduplication digest bound to project, parent Task, contract revision and obligation."""
    payload = {
        'project': key['project'],
        'parent_task_id': key['parent_task_id'],
        'contract_revision': key['contract_revision'],
        'obligation_id': key['obligation_id'],
    }
    return canonical_sha256(payload)


def require_same_successor(original: dict[str, Any], proposed: dict[str, Any]) -> None:
    """Keep an existing successor's authority and execution limits fixed."""
    fields = ('successor_key', 'owner', 'scope', 'verifiable_endpoint', 'budget')
    if (any(original.get(field) != proposed.get(field) for field in fields)
            or original.get('required_resource_releases', []) != proposed.get('required_resource_releases', [])):
        raise ValueError('Conflicting successor owner, scope or endpoint, budget or resource dependencies for existing successor_key')


def has_work_unit_evidence(refs, work_unit_id, *, attempt_id=None):
    return any(ref['work_unit_id'] == work_unit_id and (attempt_id is None or ref['attempt_id'] == attempt_id)
               for ref in refs)


def require_passed_work_units(required, prior, work_unit_id, current_has_evidence):
    passed = {unit for unit, saved in (prior or {}).items() if saved.get('accepted_evidence') is True}
    if current_has_evidence:
        passed.add(work_unit_id)
    missing = [unit for unit in required if unit not in passed]
    if missing:
        raise ValueError(f'Parent task acceptance is missing required work unit evidence: {missing}')


def validate_required_resource_releases(requirements: Any) -> None:
    if not isinstance(requirements, list):
        raise ValueError('Acceptance successor required_resource_releases must be a list')
    seen: set[tuple[str, str]] = set()
    for item in requirements:
        if (not isinstance(item, dict) or item.keys() != {'resource_kind', 'resource_id'}
                or not nonblank_text(item['resource_kind']) or not nonblank_text(item['resource_id'])):
            raise ValueError('Acceptance required_resource_releases requires resource_kind and resource_id')
        pair = (item['resource_kind'], item['resource_id'])
        if pair in seen:
            raise ValueError('Duplicate resource requirement in required_resource_releases')
        seen.add(pair)


def validate_successor_intent(intent: Any, *, project: str, contract: dict[str, Any]) -> str:
    required = {'successor_key', 'owner', 'scope', 'verifiable_endpoint'}
    optional = {'title', 'budget', 'required_resource_releases'}
    if not isinstance(intent, dict) or intent.keys() - optional != required:
        raise ValueError('Acceptance successor intent requires successor_key, owner, scope and verifiable_endpoint')
    key = intent['successor_key']
    if (not isinstance(key, dict)
            or key.keys() != {'project', 'parent_task_id', 'contract_revision', 'obligation_id'}
            or key['project'] != project
            or key['parent_task_id'] != contract['parent_task_id']
            or key['contract_revision'] != contract['contract_revision']
            or not safe_id(key['obligation_id'])):
        raise ValueError('Acceptance successor_key differs from the frozen project, parent task or contract revision')
    declared = set(contract['declared_obligations'])
    if declared and key['obligation_id'] not in declared:
        raise ValueError(f"Undeclared acceptance successor obligation: {key['obligation_id']}")
    for field in ('owner', 'scope', 'verifiable_endpoint'):
        if not nonblank_text(intent[field]):
            raise ValueError(f'Acceptance successor {field} must be nonblank text')
    if 'title' in intent and not nonblank_text(intent['title']):
        raise ValueError('Acceptance successor title must be nonblank text')
    if 'budget' in intent and not isinstance(intent['budget'], dict):
        raise ValueError('Acceptance successor budget must be a JSON object')
    if 'required_resource_releases' in intent:
        validate_required_resource_releases(intent['required_resource_releases'])
    return successor_dedup_key(key)


def validate_explicit_wait(wait: Any, *, contract: dict[str, Any]) -> None:
    required = {'owner', 'unblock_condition', 'reason'}
    optional = {'required_human_approval'}
    if not isinstance(wait, dict) or wait.keys() - optional != required:
        raise ValueError('Acceptance explicit_wait requires owner, unblock_condition and reason')
    for field in ('owner', 'unblock_condition', 'reason'):
        if not nonblank_text(wait[field]):
            raise ValueError(f'Acceptance explicit_wait {field} must be nonblank text')
    if 'required_human_approval' in wait:
        validate_human_approval_requirement(wait['required_human_approval'])
        expected = contract.get('required_human_approval')
        if expected is not None and wait['required_human_approval'] != expected:
            raise ValueError('Acceptance explicit_wait human approval binding differs from the frozen contract')


def validate_resource_release(release: Any) -> None:
    required = {'resource_kind', 'resource_id', 'receipt_sha256'}
    optional = {'owner', 'status'}
    if not isinstance(release, dict) or release.keys() - optional != required:
        raise ValueError('Acceptance resource_release requires resource_kind, resource_id and receipt_sha256')
    if (not nonblank_text(release['resource_kind']) or not nonblank_text(release['resource_id'])
            or not sha256(release['receipt_sha256'])):
        raise ValueError('Acceptance resource_release has invalid kind, id or receipt digest')
    if 'owner' in release and not nonblank_text(release['owner']):
        raise ValueError('Acceptance resource_release owner must be nonblank text')
    if 'status' in release and not nonblank_text(release['status']):
        raise ValueError('Acceptance resource_release status must be nonblank text')
