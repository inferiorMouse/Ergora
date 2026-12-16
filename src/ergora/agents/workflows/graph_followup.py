"""Corroborate fixed follow-up and packaging consultation results from original runs."""

import hashlib
import os
from sqlite3 import Error as StateError

from ergora.agents import run_inspection
from ergora.agents.workflows import graph_bindings, graph_inputs, graph_recovery
from ergora.agents.workflows import packaging_consultation as packaging
from ergora.definitions import agents, workflows
from ergora.definitions.graph_contracts import fixed_check_review
from ergora.evidence import agent_sources
from ergora.storage.assets import is_link


def _read_fixed_follow_up(state, project, parent_receipt, parent_recovery, child, child_id, invocation_record):
    binding = parent_receipt['fixed_follow_up']
    projection = invocation_record['output_projection']
    observation = {'id': child_id, 'directory': str(child), 'manifest_digest': binding['manifest_digest'],
                   'projection': projection, 'terminal_status': None, 'state': 'unknown'}
    if not os.path.lexists(child):
        return observation, None
    if is_link(child) or not child.is_dir():
        raise agent_sources.ArtifactIdentityError('Original follow-up directory was replaced')
    raw, receipt = graph_recovery._read_graph_receipt(project, child, binding['manifest_digest'])
    recovery = agent_sources.packet(child, 'recovery.json')
    checked = workflows.inspect_manifest(child / 'manifest', material=True)
    composition = checked['composition']
    if (checked['digest'] != binding['manifest_digest'] or receipt.get('root') != binding['root']
            or receipt.get('follow_up_parent') != child_id or 'fixed_follow_up' in receipt
            or receipt.get('project_revision') != parent_receipt['project_revision']
            or agent_sources.encode(receipt.get('inputs')) != agent_sources.encode(binding['inputs'])
            or receipt.get('timeout') != parent_receipt['timeout']
            or receipt.get('max_prompt_bytes') != parent_receipt['max_prompt_bytes']
            or recovery['clock'] != parent_recovery['clock']
            or recovery['deadline_monotonic_ns'] != parent_recovery['deadline_monotonic_ns']
            or recovery['result_limit'] != invocation_record['result_limit']):
        raise agent_sources.ArtifactIdentityError('Saved child receipt differs from the original follow-up authority')
    fixed = fixed_check_review(composition)
    if fixed is None:
        raise agent_sources.ArtifactIdentityError('Original follow-up manifest lacks a fixed-check review pair')
    gate, leaf = fixed
    review = graph_inputs._fixed_review_context(composition, binding['inputs'], binding['manifest_digest'])
    reads = graph_inputs._observed_attempts(receipt, 'verification_reads', {gate['path']})
    authority = graph_recovery._observe_graph_recovery(child, state.root, receipt, {'revision': parent_receipt['project_revision']},
                                         review, gate['path'], reads)
    if authority['authorization']['state'] != 'corroborated':
        raise agent_sources.ArtifactIdentityError('Original follow-up graph authority is not corroborated')
    status, outputs = receipt.get('status'), receipt.get('outputs')
    if (status not in ('incomplete', *graph_inputs._TERMINAL_STATUSES)
            or (status == 'succeeded' and (not isinstance(outputs, dict)
                or outputs.keys() != composition['instances'][0]['outputs'].keys()))
            or (status != 'succeeded' and 'outputs' in receipt)):
        raise agent_sources.ArtifactIdentityError('Original follow-up status or output ports are inconsistent')
    terminal = status if status in graph_inputs._TERMINAL_STATUSES else None
    if (authority['stop']['state'] not in ('not_recorded', 'recorded')
            or (terminal is not None and (terminal == 'cancelled') != (authority['stop']['state'] == 'recorded'))):
        raise agent_sources.ArtifactIdentityError('Original follow-up STOP contradicts its saved outcome')
    observation.update(terminal_status=terminal, receipt_sha256=hashlib.sha256(raw).hexdigest(),
                       stop=authority['stop'], state='corroborated' if terminal is not None else 'unknown')
    leaves = graph_inputs._observed_attempts(receipt, 'leaves', {projection['producer']}, required=True)
    attempt = None
    if leaves:
        attempt, = leaves
        if attempt['run_id'] != graph_inputs._recovery_run_id(receipt, leaf['path']):
            raise agent_sources.ArtifactIdentityError('Original follow-up output producer differs from its reservation')
        graph_inputs._check_reservation(child, receipt, 1, attempt)
        leaf_inputs = graph_inputs.GraphLeafInputs.from_receipt(composition, receipt)
        prepared = leaf_inputs.reconstruct(child / 'input-1', leaf['path'], binding['inputs']['task'])
        if prepared['digest'] != attempt['input_digest']:
            raise agent_sources.ArtifactIdentityError('Original follow-up input differs from its reservation')
        observation['source'] = {key: attempt.get(key)
                                 for key in ('instance', 'run_id', 'input_digest', 'result_sha256', 'status')}
    if status != 'succeeded':
        return observation, None
    if not isinstance(outputs, dict):
        raise RuntimeError("Succeeded fixed-check attempt requires mapping outputs")
    if (attempt is None or attempt['status'] != 'succeeded' or authority['fixed_check']['state'] != 'recorded_complete'
            or len(reads) != 1 or agent_sources.encode(outputs['proof']) != agent_sources.encode(reads[0].get('evidence'))):
        raise agent_sources.ArtifactIdentityError('Original follow-up Agent and fixed-check receipts are not corroborated')
    observed = run_inspection.inspect_run(state, project, attempt['run_id'], max_result_bytes=invocation_record['result_limit'])
    result = graph_inputs._recover_agent_result(observed, leaf, attempt, receipt)
    agents.validate_result(result['document'], graph_inputs.leaf_result_schema(leaf))
    projected = {projection['producer']: {'result': result['document']}}
    if agent_sources.encode(projected) != agent_sources.encode(outputs[projection['port']]):
        raise agent_sources.ArtifactIdentityError('Original follow-up output differs from its Agent result')
    return observation, result


def _observe_fixed_follow_up(state, project, directory, composition, receipt, recovery, checkpoint, route, attempts):
    binding = receipt.get('fixed_follow_up')
    if binding is None:
        return None
    if not isinstance(binding, dict):
        return {'state': 'invalid', 'proof': 'follow_up'}
    marker = directory / graph_inputs._FOLLOW_UP_INVOCATION
    if route is None or route['selected'] != binding.get('branch'):
        return {'state': 'mismatch', 'proof': 'operator_decision'} if os.path.lexists(marker) else None
    observation = {'branch': route['selected'], 'proof': 'follow_up'}
    try:
        selected = graph_inputs.PinnedFixedReview(binding['branch'], directory / graph_inputs._FOLLOW_UP_MANIFEST,
                                     binding['manifest_digest'], binding['inputs'])
        original = graph_bindings._fixed_follow_up_binding(composition, route['instance'], selected, receipt['max_prompt_bytes'])
        if original != binding:
            raise agent_sources.ArtifactIdentityError('Fixed review follow-up differs from the original binding')
        if not os.path.lexists(marker):
            return {**observation, 'state': 'missing'}
        parent = agent_sources.packet(directory, 'recovery.json')
        if agent_sources.sha(parent) != recovery['authorization'].get('sha256'):
            raise agent_sources.ArtifactIdentityError('Original parent authority changed during follow-up readback')
        analyzer = attempts[route['source']['instance']]['original_run']['result']
        expected = graph_inputs._follow_up_invocation(receipt, checkpoint['sha256'], route['operator_decision_sha256'],
                                        parent['result_limit'] - analyzer['bytes'])
        if agent_sources.packet(directory, graph_inputs._FOLLOW_UP_INVOCATION) != expected:
            raise agent_sources.ArtifactIdentityError('Saved follow-up invocation differs from the original selected route')
        child_id = agent_sources.sha(expected)
        child = directory / ('follow-up-' + child_id)
        observation.update(id=child_id, directory=str(child), projection=expected['output_projection'])
        readback, _ = _read_fixed_follow_up(state, project, receipt, parent, child, child_id, expected)
        return {**observation, **readback}
    except (OSError, ValueError, TypeError, KeyError, RecursionError, StateError) as error:
        return {**observation, 'state': graph_recovery._local_evidence_state(error), 'error': str(error)}


def _observe_packaging_consultation(state, project, directory, composition, receipt, recovery, checkpoint, route, attempts):
    selected = receipt.get('packaging_consultation')
    has_request = os.path.lexists(directory / packaging.REQUEST)
    has_reply = os.path.lexists(directory / packaging.REPLY)
    if selected is None and not (has_request or has_reply):
        return None
    issued = {}
    try:
        binding = packaging.binding(composition, receipt['inputs'], receipt.get('pause_before_route'), admit=False)
        if selected != binding or recovery['authorization']['state'] != 'corroborated':
            raise agent_sources.ArtifactIdentityError('Packaging consultation differs from the original graph authority')
        recipient = attempts.get(binding['recipient'])
        selected_route = route is not None and route['selected'] == binding['recipient']
        if not has_request:
            if recipient or has_reply or (selected_route and receipt['status'] == 'succeeded'):
                return {'state': 'missing', 'proof': 'request'}
            return {'state': 'not_issued'}
        if not selected_route:
            raise agent_sources.ArtifactIdentityError('Packaging request lacks the original authorized route')
        nodes = {node['path']: node for node in composition['instances']}
        original = agent_sources.packet(directory, 'recovery.json')
        if agent_sources.sha(original) != receipt['recovery_sha256']:
            raise agent_sources.ArtifactIdentityError('Packaging request differs from the original graph clock')
        requester = attempts[binding['requester']]
        graph_inputs._check_reservation(directory, receipt, requester['sequence'], requester)
        leaf_inputs = graph_inputs.GraphLeafInputs.from_receipt(composition, receipt)
        requester_input = leaf_inputs.reconstruct(directory / f"input-{requester['sequence']}", requester['instance'],
                                                  packaging.requester_task(receipt['inputs']['task'], binding))
        if requester_input['digest'] != requester['input_digest']:
            raise agent_sources.ArtifactIdentityError('Saved packaging question differs from its original requester attempt')
        limit = original['result_limit']
        caller = run_inspection.inspect_run(state, project, requester['run_id'], max_result_bytes=limit)
        result = graph_inputs._recover_agent_result(caller, nodes[binding['requester']], requester, receipt)
        handoff = packaging.PackagingHandoff(result['document'], graph_inputs._recovery_run_id(receipt, binding['recipient']))
        expected = packaging.request(receipt, route, checkpoint['sha256'], original, handoff)
        packaging.verify(directory, packaging.REQUEST, expected)
        issued = {'request_id': expected['request_id'], 'recipient': binding['recipient'],
                  'action': binding['action'], 'deadline_monotonic_ns': original['deadline_monotonic_ns']}
        if not has_reply:
            if receipt['status'] == 'succeeded':
                return {**issued, 'state': 'missing', 'proof': 'reply'}
            return {**issued, 'state': 'issued'}
        if recipient is None:
            raise agent_sources.ArtifactIdentityError('Packaging reply has no original recipient attempt')
        graph_inputs._check_reservation(directory, receipt, recipient['sequence'], recipient)
        prepared = leaf_inputs.reconstruct(directory / f"input-{recipient['sequence']}", recipient['instance'],
                                           packaging.task(expected))
        if prepared['digest'] != recipient['input_digest']:
            raise agent_sources.ArtifactIdentityError('Saved packaging input differs from its original recipient attempt')
        specialist = run_inspection.inspect_run(state, project, recipient['run_id'], max_result_bytes=limit - result['bytes'])
        # The immutable reply may survive a coordinator loss before progress was written.
        attempt = {**recipient}
        if attempt['status'] == 'attempted' and attempt['result_sha256'] is None:
            del attempt['result_sha256']
        reply = graph_inputs._recover_agent_result(specialist, nodes[binding['recipient']], attempt, receipt)
        attempt['result_sha256'] = reply['sha256']
        checked = packaging.verify(directory, packaging.REPLY, packaging.reply(expected, attempt, reply['document']))
        if receipt['status'] == 'succeeded' and checked['status'] != 'accepted':
            raise agent_sources.ArtifactIdentityError('Successful graph lacks an accepted original packaging reply')
        return {**issued, 'state': 'corroborated', 'reply': checked}
    except (OSError, ValueError, TypeError, KeyError, RecursionError, StateError) as error:
        return {**issued, **agent_sources.observation_failure(error)}
