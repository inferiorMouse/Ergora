"""Successor claim commands, owner-verified resource fences, and deterministic acceptance projection."""

from copy import deepcopy
from typing import Any

from ergora.graph.decision_receipts import (
    acceptance_receipt,
    evidence_ref_id,
    has_work_unit_evidence,
    require_same_successor,
    successor_dedup_key,
    validate_acceptance_command,
)
from ergora.graph.receipt_fields import (
    ACCEPTANCE_TERMINAL_OUTCOMES,
    CLAIM_UPDATE_PREFIX,
    _update_intent,
    acceptance_contracts_by_id,
    safe_id,
    sha256,
    training_gpu_release_task,
    update_attempt,
    update_receipt,
)
from ergora.identity import nonblank_text
from ergora.storage.assets import canonical_sha256 as identity


def claim_record_name(command_id: str) -> str:
    return 'claim-' + command_id


def claim_intent(
    opening: dict[str, Any],
    start_attempt_sha256: str,
    run_id: str,
    claim: dict[str, Any],
) -> dict[str, Any]:
    return {**_update_intent(opening, start_attempt_sha256, run_id, 'claim_successor'), 'claim': claim}


def validate_claim_command(
    opening: dict[str, Any],
    start_attempt_sha256: str,
    run_id: str,
    command: Any,
    *,
    authenticated_actor: str | None = None,
) -> dict[str, Any]:
    if not isinstance(command, dict) or command.keys() != {'intent', 'attempt'}:
        raise ValueError('Campaign claim command requires its complete intent and attempt')
    intent, attempt = command['intent'], command['attempt']
    if not isinstance(intent, dict) or not isinstance(attempt, dict):
        raise ValueError('Campaign claim requires structured intent and attempt')
    claim = intent.get('claim')
    required = {'parent_task_id', 'contract_revision', 'authority_version', 'successor_key', 'executor_id', 'attempt_id'}
    if not isinstance(claim, dict) or claim.keys() != required:
        raise ValueError('Campaign claim requires parent_task_id, contract_revision, authority_version, successor_key, executor_id and attempt_id')
    contracts = acceptance_contracts_by_id(opening)
    parent_id = claim['parent_task_id']
    if not safe_id(parent_id) or parent_id not in contracts:
        raise ValueError('Campaign claim references an undeclared parent_task_id')
    contract = contracts[parent_id]
    if claim['contract_revision'] != contract['contract_revision']:
        raise ValueError('Campaign claim contract_revision differs from the frozen contract')
    if claim['authority_version'] != contract['authority_version']:
        raise ValueError('Campaign claim authority_version differs from the frozen contract')
    key = claim['successor_key']
    if (not isinstance(key, dict)
            or key.keys() != {'project', 'parent_task_id', 'contract_revision', 'obligation_id'}
            or key['project'] != opening['project']
            or key['parent_task_id'] != parent_id
            or key['contract_revision'] != contract['contract_revision']
            or not safe_id(key['obligation_id'])):
        raise ValueError('Campaign claim successor_key differs from the frozen project, parent task or contract revision')
    declared = set(contract['declared_obligations'])
    if declared and key['obligation_id'] not in declared:
        raise ValueError(f"Undeclared claim successor obligation: {key['obligation_id']}")
    if not nonblank_text(claim['executor_id']) or not nonblank_text(claim['attempt_id']):
        raise ValueError('Campaign claim requires nonblank executor_id and attempt_id')
    if authenticated_actor is not None and (
        not nonblank_text(authenticated_actor) or claim['executor_id'] != authenticated_actor
    ):
        raise ValueError('Authenticated caller identity does not match claim executor_id')
    if identity(intent) != identity(claim_intent(opening, start_attempt_sha256, run_id, claim)):
        raise ValueError('Campaign claim intent does not bind the original opening, Run and claim')
    update_id = attempt.get('update_id')
    if (not isinstance(update_id, str) or not update_id.startswith(CLAIM_UPDATE_PREFIX)
            or not safe_id(update_id[len(CLAIM_UPDATE_PREFIX):])
            or identity(attempt) != identity(update_attempt(intent, update_id))):
        raise ValueError('Campaign claim attempt differs from its original intent or Update ID')
    return contract


def claim_receipt(
    command: dict[str, Any],
    decision: str,
    *,
    winner: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if decision not in ('claimed', 'already_claimed'):
        raise ValueError('Campaign claim decision must be claimed or already_claimed')
    intent, attempt = command['intent'], command['attempt']
    claim = intent['claim']
    base = {
        **update_receipt(intent, attempt, decision),
        'parent_task_id': claim['parent_task_id'],
        'contract_revision': claim['contract_revision'],
        'authority_version': claim['authority_version'],
        'dedup_id': successor_dedup_key(claim['successor_key']),
        'successor_key': deepcopy(claim['successor_key']),
        'executor_id': claim['executor_id'],
        'attempt_id': claim['attempt_id'],
    }
    if decision == 'already_claimed':
        if not isinstance(winner, dict) or winner.get('decision') != 'claimed':
            raise ValueError('already_claimed receipt requires the original winning claim receipt')
        return {
            **base,
            'winner_update_id': winner['update_id'],
            'winner_executor_id': winner['executor_id'],
            'winner_attempt_id': winner['attempt_id'],
            'winner_claim_receipt_sha256': identity(winner),
        }
    return base


def require_claim_receipt(intent: dict[str, Any], attempt: dict[str, Any], receipt: Any) -> dict[str, Any]:
    if not isinstance(receipt, dict):
        raise ValueError('Campaign claim receipt differs from its exact original Update')
    decision = receipt.get('decision')
    if decision == 'claimed':
        expected = claim_receipt({'intent': intent, 'attempt': attempt}, 'claimed')
        if identity(receipt) != identity(expected):
            raise ValueError('Campaign claim receipt differs from its exact original Update')
        return receipt
    if decision == 'already_claimed':
        winner_uid = receipt.get('winner_update_id')
        winner_exec = receipt.get('winner_executor_id')
        winner_att = receipt.get('winner_attempt_id')
        winner_sha = receipt.get('winner_claim_receipt_sha256')
        if (not isinstance(winner_uid, str) or not winner_uid.startswith(CLAIM_UPDATE_PREFIX)
                or not nonblank_text(winner_exec) or not nonblank_text(winner_att) or not sha256(winner_sha)):
            raise ValueError('Campaign already_claimed receipt lacks verified winner metadata')
        expected = {
            **claim_receipt({'intent': intent, 'attempt': attempt}, 'claimed'),
            'decision': 'already_claimed',
            'winner_update_id': winner_uid,
            'winner_executor_id': winner_exec,
            'winner_attempt_id': winner_att,
            'winner_claim_receipt_sha256': winner_sha,
        }
        if identity(receipt) != identity(expected):
            raise ValueError('Campaign claim receipt differs from its exact original Update')
        return receipt
    raise ValueError('Campaign claim receipt differs from its exact original Update')


def verified_readback_resource_releases(task: Any, readback: Any) -> dict[tuple[str, str], str]:
    """Extract owner-verified resource releases strictly from verified Campaign readback observations."""
    if not training_gpu_release_task(task) or not isinstance(readback, dict) or readback.get('status') != 'available':
        return {}
    lease = readback.get('local_gpu_lease')
    if not isinstance(lease, dict) or lease.get('status') != 'released':
        return {}
    lease_id = lease.get('lease_id')
    proof = lease.get('release_ref', {}).get('proof_ref', {}) if isinstance(lease.get('release_ref'), dict) else {}
    raw_sha = proof.get('raw_sha256') if isinstance(proof, dict) else None
    if isinstance(lease_id, str) and lease_id and isinstance(raw_sha, str) and sha256(raw_sha):
        return {('local_gpu_lease', lease_id): raw_sha}
    return {}


def _apply_resource_fences(
    views: dict[str, dict[str, Any]],
    verified_resource_releases: dict[tuple[str, str], str] | None = None,
) -> None:
    """Derive resource-release readiness strictly from original-owner verified releases (never self-reported)."""
    released: dict[tuple[str, str], str] = dict(verified_resource_releases or {})
    for view in views.values():
        parent_ok = view['launch_permitted']
        parent_reason = view['launch_block_reason']
        for successor in view['successors_by_key'].values():
            reqs = successor.get('required_resource_releases', [])
            missing = [
                deepcopy(req) for req in reqs if (req['resource_kind'], req['resource_id']) not in released
            ]
            if missing:
                successor['missing_resource_releases'] = missing
            else:
                successor.pop('missing_resource_releases', None)
            if not parent_ok:
                successor['launch_permitted'] = False
                successor['launch_block_reason'] = parent_reason
                if successor.get('claim') is None:
                    successor['claim_state'] = 'fenced_no_launch'
            elif missing:
                successor['launch_permitted'] = False
                successor['launch_block_reason'] = 'awaiting_resource_release'
                if successor.get('claim') is None:
                    successor['claim_state'] = 'waiting_resource_release'
            else:
                successor['launch_permitted'] = True
                successor['launch_block_reason'] = None
                if successor.get('claim') is None:
                    successor['claim_state'] = 'pending_claim'


def _apply_claim_commands(
    opening: dict[str, Any],
    start_attempt_sha256: str,
    run_id: str,
    contracts: dict[str, dict[str, Any]],
    views: dict[str, dict[str, Any]],
    claim_commands: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> None:
    """Replay successor claim commands deterministically in History order."""
    seen_claims: dict[str, str] = {}
    for command in claim_commands:
        if not isinstance(command, dict) or not isinstance(command.get('attempt'), dict):
            raise ValueError('Campaign claim command requires its complete intent and attempt')
        update_id = command['attempt'].get('update_id')
        command_sha = identity(command)
        if isinstance(update_id, str) and update_id in seen_claims:
            if seen_claims[update_id] != command_sha:
                raise ValueError('Campaign claim command conflicts with its original recorded claim')
            continue
        validate_claim_command(opening, start_attempt_sha256, run_id, command)
        if not isinstance(update_id, str):
            raise RuntimeError("Validated claim command requires a string update_id")
        claim = command['intent']['claim']
        parent_id = claim['parent_task_id']
        contract = contracts[parent_id]
        view = views[parent_id]
        dedup_id = successor_dedup_key(claim['successor_key'])
        successor = view['successors_by_key'].get(dedup_id)
        if successor is None:
            raise ValueError('Campaign claim references a successor_key absent from recorded acceptance decisions')
        if claim['executor_id'] != successor['owner'] and claim['executor_id'] not in contract['authorized_deciders']:
            raise ValueError('Campaign claim executor is not authorized for the target successor')
        seen_claims[update_id] = command_sha
        existing_claim = successor.get('claim')
        if existing_claim is None:
            receipt = claim_receipt(command, 'claimed')
            claim_view = {
                'update_id': update_id,
                'command_sha256': command_sha,
                'executor_id': claim['executor_id'],
                'attempt_id': claim['attempt_id'],
                'claim_receipt_sha256': identity(receipt),
                'receipt': receipt,
            }
            successor['claim'] = claim_view
            successor['claim_state'] = 'claimed'
            view['claims_by_successor_key'][dedup_id] = claim_view
            view['claim_attempts_by_update_id'][update_id] = {
                'update_id': update_id,
                'command_sha256': command_sha,
                'dedup_id': dedup_id,
                'decision': 'claimed',
                'receipt': receipt,
            }
        else:
            receipt = claim_receipt(command, 'already_claimed', winner=existing_claim['receipt'])
            view['claim_attempts_by_update_id'][update_id] = {
                'update_id': update_id,
                'command_sha256': command_sha,
                'dedup_id': dedup_id,
                'decision': 'already_claimed',
                'winner_update_id': existing_claim['update_id'],
                'winner_executor_id': existing_claim['executor_id'],
                'winner_claim_receipt_sha256': existing_claim['claim_receipt_sha256'],
                'receipt': receipt,
            }


def acceptance_projection(
    opening: dict[str, Any],
    start_attempt_sha256: str,
    run_id: str,
    commands: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    claim_commands: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    observed_receipts: dict[str, dict[str, Any]] | None = None,
    verified_resource_releases: dict[tuple[str, str], str] | None = None,
    stop_requested: bool = False,
    expired: bool = False,
    authority_revoked: bool = False,
    state_source: str = 'workflow',
) -> dict[str, dict[str, Any]]:
    """Build the deterministic per-parent-task acceptance view without rewriting historical decisions."""
    contracts = acceptance_contracts_by_id(opening)
    if not contracts:
        if commands or claim_commands:
            raise ValueError('Campaign acceptance decisions lack frozen acceptance_contracts')
        return {}
    views: dict[str, dict[str, Any]] = {}
    for parent_id, contract in contracts.items():
        block_reason = (
            'stop_requested' if stop_requested
            else 'authority_revoked' if authority_revoked
            else 'deadline_expired' if expired
            else 'business_paused' if contract.get('paused') is True
            else None
        )
        launch_ok = block_reason is None
        views[parent_id] = {
            'parent_task_id': parent_id,
            'contract_revision': contract['contract_revision'],
            'authority_version': contract['authority_version'],
            'owner': contract.get('owner'),
            'parent_outcome': 'open',
            'decisions_by_update_id': {},
            'evidence_by_id': {},
            'work_units': {},
            'successors_by_key': {},
            'claims_by_successor_key': {},
            'claim_attempts_by_update_id': {},
            'explicit_wait': None,
            'resource_releases': [],
            'launch_permitted': launch_ok,
            'launch_block_reason': block_reason,
            'state_source': state_source,
        }
    seen_commands: dict[str, str] = {}
    seen_release_digests: dict[str, set[str]] = {parent_id: set() for parent_id in contracts}
    for command in commands:
        if not isinstance(command, dict) or not isinstance(command.get('attempt'), dict):
            raise ValueError('Campaign acceptance command requires its complete intent and attempt')
        update_id = command['attempt'].get('update_id')
        command_sha = identity(command)
        if isinstance(update_id, str) and update_id in seen_commands:
            if seen_commands[update_id] != command_sha:
                raise ValueError('Campaign acceptance command conflicts with its original recorded decision')
            continue
        intent = command.get('intent')
        parent_id = intent['decision']['parent_task_id'] if isinstance(intent, dict) and isinstance(intent.get('decision'), dict) else None
        prior_refs = list(views[parent_id]['evidence_by_id'].values()) if isinstance(parent_id, str) and parent_id in views else []
        prior_work_units = views[parent_id]['work_units'] if isinstance(parent_id, str) and parent_id in views else None
        validate_acceptance_command(
            opening,
            start_attempt_sha256,
            run_id,
            command,
            prior_evidence_refs=prior_refs,
            prior_work_units=prior_work_units,
            observed_receipts=observed_receipts,
        )
        if not isinstance(update_id, str) or not isinstance(parent_id, str):
            raise RuntimeError("Validated acceptance command requires string update_id and parent_id")
        view = views[parent_id]
        if view['parent_outcome'] in ACCEPTANCE_TERMINAL_OUTCOMES:
            raise ValueError('Terminal parent task acceptance decision cannot be overwritten by another command')
        seen_commands[update_id] = command_sha
        receipt = acceptance_receipt(command)
        decision = command['intent']['decision']
        launch_ok = view['launch_permitted']
        block_reason = view['launch_block_reason']
        ref_ids: list[str] = []
        for ref in decision['evidence_refs']:
            ref_id = evidence_ref_id(ref)
            ref_ids.append(ref_id)
            view['evidence_by_id'][ref_id] = deepcopy(ref)
        view['decisions_by_update_id'][update_id] = {
            'update_id': update_id,
            'command_sha256': command_sha,
            'decided_by': decision['decided_by'],
            'work_unit_id': decision['work_unit_id'],
            'work_unit_disposition': decision['work_unit_disposition'],
            'parent_outcome': decision['parent_outcome'],
            'evidence_ref_ids': sorted(set(ref_ids)),
            'receipt': receipt,
        }
        unit_id = decision['work_unit_id']
        unit = view['work_units'].setdefault(
            unit_id,
            {'work_unit_id': unit_id, 'dispositions': [], 'latest_disposition': None, 'evidence_ref_ids': []},
        )
        unit['dispositions'].append({'update_id': update_id, 'disposition': decision['work_unit_disposition']})
        unit['latest_disposition'] = decision['work_unit_disposition']
        unit['accepted_evidence'] = (
            decision['work_unit_disposition'] == 'accepted_work_unit'
            and has_work_unit_evidence(decision['evidence_refs'], unit_id)
        )
        unit['evidence_ref_ids'] = sorted(set(unit['evidence_ref_ids']) | set(ref_ids))
        for release in decision.get('resource_releases', ()):
            release_sha = identity(release)
            if release_sha not in seen_release_digests[parent_id]:
                seen_release_digests[parent_id].add(release_sha)
                view['resource_releases'].append(deepcopy(release))
        for successor in decision['successor_intents']:
            dedup_id = successor_dedup_key(successor['successor_key'])
            existing = view['successors_by_key'].get(dedup_id)
            req_releases = successor.get('required_resource_releases', [])
            if existing is not None:
                require_same_successor(existing, successor)
                existing['depends_on_evidence_ref_ids'] = sorted(
                    set(existing['depends_on_evidence_ref_ids']) | set(ref_ids)
                )
            else:
                view['successors_by_key'][dedup_id] = {
                    'dedup_id': dedup_id,
                    'successor_key': deepcopy(successor['successor_key']),
                    'owner': successor['owner'],
                    'scope': successor['scope'],
                    'verifiable_endpoint': successor['verifiable_endpoint'],
                    **({'title': successor['title']} if 'title' in successor else {}),
                    **({'budget': deepcopy(successor['budget'])} if 'budget' in successor else {}),
                    **(
                        {'required_resource_releases': deepcopy(req_releases)}
                        if 'required_resource_releases' in successor
                        else {}
                    ),
                    'depends_on_evidence_ref_ids': sorted(set(ref_ids)),
                    'claim': None,
                    'claim_state': 'pending_claim' if launch_ok else 'fenced_no_launch',
                    'launch_permitted': launch_ok,
                    'launch_block_reason': block_reason,
                }
        outcome = decision['parent_outcome']
        view['parent_outcome'] = outcome
        if outcome == 'open_waiting':
            wait_copy = deepcopy(decision['explicit_wait'])
            wait_copy['bound_evidence_ref_ids'] = sorted(view['evidence_by_id'].keys())
            view['explicit_wait'] = wait_copy
        else:
            view['explicit_wait'] = None
    _apply_claim_commands(opening, start_attempt_sha256, run_id, contracts, views, claim_commands)
    for view in views.values():
        outcome = view['parent_outcome']
        if view['launch_permitted'] and outcome != 'open_with_successors':
            view['launch_permitted'] = False
            view['launch_block_reason'] = (
                'acceptance_terminal' if outcome in ACCEPTANCE_TERMINAL_OUTCOMES
                else 'acceptance_waiting' if outcome == 'open_waiting'
                else 'acceptance_not_recorded'
            )
    _apply_resource_fences(views, verified_resource_releases)
    return views
