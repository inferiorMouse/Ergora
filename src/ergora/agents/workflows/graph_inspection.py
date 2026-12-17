"""Project verified leaf, route and tool observations from a saved graph."""

import hashlib
import os
import re
import time
from pathlib import Path
from sqlite3 import Error as StateError

from ergora.agents import run_inspection
from ergora.agents.tools import workflow_tools
from ergora.agents.workflows import graph_followup, graph_inputs, graph_recovery
from ergora.agents.workflows.flow_map import flow_map_producers
from ergora.configuration import validation as contracts
from ergora.definitions import workflows
from ergora.evidence import agent_sources
from ergora.graph import kernel
from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS
from ergora.storage.state import State


def _observe_reserved_input(directory, attempt, leaf_inputs):
    try:
        checked = workflows.inspect_input(directory / f"input-{attempt['sequence']}")
        if checked['digest'] != attempt['input_digest'] or not leaf_inputs.matches(checked['request'], attempt['instance']):
            raise agent_sources.ArtifactIdentityError('Reserved input differs from its original attempt or graph manifest')
    except (ValueError, OSError, RecursionError) as error:
        return agent_sources.observation_failure(error)
    return {'state': 'available', 'digest': checked['digest'], 'task_sha256': checked['request']['task_sha256']}


def _observe_leaf_run(state, project, receipt, leaf_inputs, attempt, node, remaining_result_bytes, *, flow_evidence=None):
    try:
        observed = run_inspection.inspect_run(state, project, attempt['run_id'], max_result_bytes=max(1, remaining_result_bytes))
    except agent_sources.RunNotFound as error:
        return {'state': 'missing', 'error': str(error)}, 0, None
    except (OSError, StateError) as error:
        return {'state': 'unknown', 'error': str(error)}, 0, None
    except (ValueError, RecursionError) as error:
        return {'state': 'invalid', 'error': str(error)}, 0, None
    run = observed['run']
    if run.get('status') not in (*graph_inputs._TERMINAL_STATUSES, 'preparing', 'running', 'unknown'):
        return {'state': 'invalid', 'error': 'Original Agent run has an unsupported status'}, 0, None
    if (run.get('input_digest') != attempt['input_digest']
            or type(run.get('project_revision')) is not int
            or run.get('project_revision') != receipt['project_revision']
            or run.get('formal_execution_authorized') is not False
            or not graph_inputs._matches_leaf_policy(run, node, receipt)
            or not leaf_inputs.matches(run.get('input_request'), attempt['instance'])):
        return {'state': 'mismatch', 'error': 'Original Agent run differs from its graph attempt'}, 0, None
    source = {'state': 'available', 'status': run.get('status'),
              'record_created': run.get('started'), 'record_finished': run.get('finished')}
    evidence_fields = {'input': ('digest',), 'prompt': ('sha256', 'bytes'), 'result': ('sha256', 'bytes')}
    for name, fields in evidence_fields.items():
        evidence = observed[name]
        source[name] = ({'state': 'available', **{key: evidence[key] for key in fields}} if evidence['available']
                        else {'state': evidence['state'], 'error': evidence['error']})
    source['process_start'] = observed['process_start']
    if attempt['status'] in ('attempted', 'unknown'):
        source['graph_outcome_agreement'] = 'not_recorded'
    elif attempt['status'] == source['status'] and attempt.get('result_sha256') == run.get('result_sha256'):
        source['graph_outcome_agreement'] = 'matching'
    else:
        source['graph_outcome_agreement'] = 'mismatch'
    if 'original_failure' in attempt:
        failure = graph_inputs._original_branch_failure(observed, attempt, node, receipt)
        source['original_failure'] = {
            'state': 'corroborated' if failure == attempt['original_failure'] else 'mismatch',
        }
    if 'profile_result_block' in attempt:
        block = attempt['profile_result_block']
        original = graph_inputs._profile_result_identity(observed, attempt, node, receipt)
        source['profile_result_identity'] = ('corroborated' if original == {
            key: block[key] for key in ('run_sha256', 'result_sha256')} else 'mismatch')
    choice = None
    route_choices = node.get('route_choices', ())
    if route_choices and observed['result']['available']:
        result = observed['result']['document']
        artifacts = result.get('artifacts') if isinstance(result, dict) else None
        route = artifacts.get('route') if isinstance(artifacts, dict) else None
        if isinstance(route, str) and route in route_choices:
            choice = route
    if (flow_evidence is not None and source['status'] == 'succeeded'
            and source['graph_outcome_agreement'] == 'matching'
            and all(observed[name]['available'] for name in ('input', 'prompt', 'result'))):
        flow_evidence[attempt['instance']] = (observed['input']['request']['task_sha256'],
                                               observed['result']['document'])
    return source, source['result'].get('bytes', 0), choice


def _observe_verification(project, sequence, read, original_source, *, fixed_review=None):
    from ergora.execution.verification import validate_fixed_check_source, validate_readback_source

    status = read.get('status')
    if status not in ('attempted', 'failed', 'timed_out', 'cancelled', 'validated'):
        raise ValueError('Invalid verification status in graph receipt')
    observation = {'sequence': sequence, 'instance': read['instance'], 'status': status,
                   'original_receipt': {'state': 'not_queried'}}
    try:
        validate = validate_fixed_check_source if fixed_review is not None else validate_readback_source
        locator = validate(read.get('source'))
    except ValueError:
        return {**observation, 'locator_state': 'mismatch'}
    if locator != original_source:
        return {**observation, 'locator_state': 'mismatch'}
    observation.update(locator_state='matching', locator=original_source)
    evidence = read.get('evidence')
    if evidence is None:
        evidence_state = 'missing' if status == 'validated' else 'not_recorded'
        return {**observation, 'recorded_evidence': {'state': evidence_state}}
    if (status != 'validated' or not isinstance(evidence, dict)
            or evidence.get('status') != 'validated' or evidence.get('project') != project
            or any(type(evidence.get(name)) is not type(value) or evidence.get(name) != value
                   for name, value in {**original_source, **(fixed_review or {})}.items())):
        return {**observation, 'recorded_evidence': {'state': 'mismatch'}}
    field = 'fixed_results_sha256' if fixed_review is not None else 'check_results_sha256'
    fields = (field, 'receipt_sha256') if fixed_review is not None and 'wait_seconds' in original_source else (field,)
    digests = {name: evidence.get(name) for name in fields}
    if any(not isinstance(value, str) or re.fullmatch('[a-f0-9]{64}', value) is None for value in digests.values()):
        return {**observation, 'recorded_evidence': {'state': 'invalid'}}
    return {**observation, 'recorded_evidence': {'state': 'recorded', **digests}}


def _observe_route_recommendation(record, selector, attempts, choices):
    analyzer, = selector['depends_on']
    branches = selector['branches']
    observation = {'instance': selector['path'], 'eligible': branches, 'source_instance': analyzer}
    attempt = attempts.get(analyzer)
    if attempt is None:
        return {**observation, 'state': 'missing', 'proof': 'analyzer_attempt'}, None
    source = {key: attempt[key] for key in ('instance', 'run_id', 'input_digest', 'result_sha256')}
    if record.get('source') != source or source['result_sha256'] is None or attempt['status'] != 'succeeded':
        return {**observation, 'state': 'mismatch', 'proof': 'analyzer_attempt'}, None
    observation['source'] = source
    original = attempt['original_run']
    if original['state'] != 'available':
        return {**observation, 'state': original['state'], 'proof': 'original_run'}, None
    if original['graph_outcome_agreement'] != 'matching':
        return {**observation, 'state': 'mismatch', 'proof': 'original_run'}, None
    for name in ('input', 'prompt', 'result'):
        if original[name]['state'] != 'available':
            return {**observation, 'state': original[name]['state'], 'proof': name}, None
    choice = choices.get(analyzer)
    if choice is None:
        return {**observation, 'state': 'invalid', 'proof': 'result'}, None
    return observation, graph_inputs._route_record(selector, choice, source)


def _observe_route(sequence, record, selector, attempts, choices, graph_status, *, supervised=False,
                   operator_route=None, follow_up=None):
    observation, expected = _observe_route_recommendation(record, selector, attempts, choices)
    observation = {'sequence': sequence, **observation}
    if expected is None:
        return observation
    if supervised and expected['selected'] is not None:
        if operator_route is None:
            return {**observation, 'state': 'mismatch', 'proof': 'operator_decision'}
        expected = operator_route
        observation['operator_decision_sha256'] = expected['operator_decision_sha256']
    selected, skipped = expected['selected'], expected['skipped']
    if record != expected or any(branch in attempts for branch in skipped):
        return {**observation, 'state': 'mismatch', 'proof': 'route_decision'}
    if follow_up is not None:
        linked = {**observation, 'follow_up': follow_up}
        if selected in attempts:
            return {**linked, 'state': 'mismatch', 'proof': 'follow_up'}
        if follow_up['state'] != 'corroborated':
            return {**linked, 'state': follow_up['state'], 'proof': 'follow_up'}
        if graph_status == 'succeeded' and follow_up['terminal_status'] != 'succeeded':
            return {**linked, 'state': 'mismatch', 'proof': 'follow_up'}
        observation = linked
    elif graph_status == 'succeeded' and selected is not None and selected not in attempts:
        return {**observation, 'state': 'mismatch', 'proof': 'route_decision'}
    return {**observation, 'state': 'corroborated', 'choice': expected['choice'], 'selected': selected, 'skipped': skipped}


def _observe_route_checkpoint(directory, receipt, selectors, attempts, choices, recovery):
    target = receipt.get('pause_before_route')
    decision_exists = os.path.lexists(directory / graph_inputs._ROUTE_DECISION)
    checkpoint = receipt.get('route_checkpoint')
    if 'pause_before_route' not in receipt and not decision_exists and 'route_checkpoint' not in receipt:
        return None, None
    if not isinstance(target, str) or target not in selectors or recovery['authorization']['state'] != 'corroborated':
        return {'state': 'mismatch', 'proof': 'recovery_authority'}, None
    if checkpoint is None:
        if decision_exists or receipt['status'] == graph_inputs._AWAITING_ROUTE:
            return {'state': 'missing', 'proof': 'route_checkpoint'}, None
        return {'state': 'not_recorded', 'instance': target}, None
    if not isinstance(checkpoint, dict) or not isinstance(checkpoint.get('recommendation'), dict):
        return {'state': 'invalid', 'proof': 'route_checkpoint'}, None
    selector = selectors[target]
    observation, recommendation = _observe_route_recommendation(checkpoint['recommendation'], selector, attempts, choices)
    if recommendation is None:
        return observation, None
    try:
        checkpoint_sha = graph_inputs._checked_checkpoint_sha(receipt, recommendation)
        observation = {**observation, 'sha256': checkpoint_sha, 'recommendation': recommendation}
        if decision_exists:
            clock = recovery['clock']
            deadline_ns = clock.get('deadline_monotonic_ns')
            if type(deadline_ns) is not int or clock['state'] == 'invalid':
                return {**observation, 'state': 'invalid', 'proof': 'clock'}, None
            decision = agent_sources.packet(directory, graph_inputs._ROUTE_DECISION)
            now = time.monotonic_ns() if clock['state'] in ('within_deadline', 'expired') else None
            graph_inputs._check_operator_decision(decision, checkpoint_sha, deadline_ns, receipt['timeout'], now_ns=now)
            route = graph_inputs._decided_route(selector, recommendation, decision, fixed_follow_up=receipt.get('fixed_follow_up'))
            return {**observation, 'state': 'decided', 'decision': decision,
                    'decision_sha256': route['operator_decision_sha256']}, route
    except (OSError, ValueError, RecursionError) as error:
        return {**observation, 'state': graph_recovery._local_evidence_state(error)}, None
    if receipt['status'] in ('incomplete', 'succeeded') or any(
            record['instance'] == target for record in receipt.get('route_decisions', ())):
        return {**observation, 'state': 'missing', 'proof': 'operator_decision'}, None
    available = (receipt['status'] == graph_inputs._AWAITING_ROUTE and recovery['clock']['state'] == 'within_deadline'
                 and recovery['stop']['state'] == 'not_recorded' and recovery['project_revision']['state'] == 'matching')
    return {**observation, 'state': 'awaiting' if available else 'closed'}, None


def _tool_observations(state, project, receipt, nodes):
    bindings = receipt.get('tool_bindings', {})
    attempts = receipt.get('tool_runs', [])
    if not isinstance(bindings, dict) or not isinstance(attempts, list):
        raise ValueError('Invalid saved workflow tool receipts')
    by_path = {node['path']: node for node in nodes}
    tools = {path: workflow_tools.resolve(node['capability']) for path, node in by_path.items() if node['kind'] == 'tool'}
    attempt_fields = {'instance', 'capability', 'intent', 'input_sha256', 'operation_id', 'status'}
    attempt_with_result = attempt_fields | {'result_sha256'}
    observed, seen = [], set()
    for attempt in attempts:
        if (not isinstance(attempt, dict) or attempt.keys() not in (attempt_fields, attempt_with_result)
                or not isinstance(attempt['instance'], str) or not isinstance(attempt['status'], str)):
            raise ValueError('Invalid saved workflow tool attempt')
        path = attempt['instance']
        if path in seen or path not in bindings or path not in tools:
            raise ValueError('Saved tool attempt differs from the frozen graph')
        seen.add(path)
        node = by_path[path]
        capability = node['capability']
        tool = tools[path]
        status, digest = attempt['status'], attempt.get('result_sha256')
        if status not in ('attempted', 'not_dispatched', 'unknown') and status not in tool.terminal_statuses:
            raise ValueError('Invalid saved workflow tool attempt status')
        if 'result_sha256' in attempt and (status != tool.result_status or not isinstance(digest, str)
                                           or re.fullmatch(r'[a-f0-9]{64}', digest) is None):
            raise ValueError('Invalid saved workflow tool attempt result identity')
        port = kernel.root_input_port(node, by_path, 'request')
        intent, operation_id = attempt.get('intent'), attempt.get('operation_id')
        if (port is None or not isinstance(intent, dict) or not isinstance(operation_id, str)
                or re.fullmatch(r'[a-f0-9]{32}', operation_id) is None or attempt.get('capability') != capability
                or bindings[path] != {'capability': capability, 'intent': intent,
                                      'input_sha256': agent_sources.sha(receipt['inputs'][port])}
                or attempt.get('input_sha256') != bindings[path]['input_sha256']):
            raise ValueError('Saved tool attempt differs from its original selection')
        identity = workflow_tools.operation_identity(project, receipt['project_revision'], intent, operation_id)
        original = tool.observe(state, identity, receipt['inputs'][port])
        result = original.pop('result', None)
        if result is not None and digest is not None:
            original[tool.observation_field] = {'status': 'corroborated' if agent_sources.sha(result) == digest else 'mismatch'}
        if receipt['status'] == 'succeeded' and (not digest or original['native_status'] != status):
            raise ValueError('Successful workflow differs from the original terminal tool receipt')
        observed.append({**attempt, **original})
    if receipt['status'] == 'succeeded' and seen != tools.keys():
        raise ValueError('Successful workflow lacks an original tool attempt')
    return observed


def inspect_graph(state: State, project: str, directory: Path, manifest_digest: str) -> dict:
    """Reconstruct graph receipt and Agent observations offline without acquiring execution authority."""
    directory = directory.expanduser().absolute()
    raw, receipt = graph_recovery._read_graph_receipt(project, directory, manifest_digest)
    checked = workflows.inspect_manifest(directory / 'manifest', material=True)
    manifest, composition = checked['manifest'], checked['composition']
    if checked['digest'] != manifest_digest or receipt.get('root') != manifest['root']:
        raise ValueError('Saved graph manifest differs from the receipt or explicitly selected digest')
    try:
        selected_project = state.project(project)
    except StateError as error:
        raise ValueError('Cannot read the selected project state: ' + str(error)) from error
    nodes = composition['instances']
    root = nodes[0]
    inputs, outputs, status = (receipt.get(name) for name in ('inputs', 'outputs', 'status'))
    completion = root.get('completion', {})
    continuing_branches = set(completion.get('continue_after_failure', ()))
    unavailable = receipt.get('unavailable_outputs', {})
    if (not isinstance(unavailable, dict) or unavailable.keys() - set(completion.get('optional_outputs', ()))
            or ('unavailable_outputs' in receipt and (status != 'succeeded' or not unavailable))):
        raise ValueError('Saved unavailable outputs differ from the frozen workflow completion policy')
    if (not isinstance(inputs, dict) or inputs.keys() != root['inputs'].keys()
            or status not in ('incomplete', graph_inputs._AWAITING_ROUTE, *graph_inputs._TERMINAL_STATUSES)
            or (status == 'succeeded' and (not isinstance(outputs, dict)
                                           or outputs.keys() != root['outputs'].keys() - unavailable.keys()))
            or (status != 'succeeded' and 'outputs' in receipt)):
        raise ValueError('Graph receipt status or ports differ from the frozen graph')
    contracts.validate(receipt.get('project_revision'), {'type': 'integer', 'minimum': 1}, 'Receipt project revision')
    contracts.validate(receipt.get('max_prompt_bytes'), contracts.COMPOSITION_INPUT['properties']['max_prompt_bytes'],
                       'Receipt input byte limit')
    contracts.validate(receipt.get('timeout'), {'type': 'integer', 'minimum': 1, 'maximum': MAX_AGENT_WALL_SECONDS}, 'Receipt workflow timeout')
    graph_inputs.bounded_json(inputs, receipt['max_prompt_bytes'])
    if outputs is not None:
        graph_inputs.bounded_json(outputs, graph_inputs.RESULT_LIMIT)
    sources = graph_inputs._verify_sources(composition, inputs)
    review = fixed_review = graph_inputs._fixed_review_context(composition, inputs, manifest_digest)
    if fixed_review is not None:
        revision = receipt['project_revision']
        if type(revision) is not int:
            raise ValueError('Fixed-check graph receipt requires an integer project revision')
        fixed_review = {**fixed_review, 'project_revision': revision}
    leaf_inputs = graph_inputs.GraphLeafInputs.from_receipt(composition, receipt)
    agent_nodes = {node['path']: node for node in nodes if node['kind'] == 'agent'}
    selectors = {node['path']: node for node in nodes if node['kind'] == 'choose-agent'}
    leaves = graph_inputs._observed_attempts(receipt, 'leaves', agent_nodes, required=True)
    verification_reads = graph_inputs._observed_attempts(receipt, 'verification_reads', sources)
    route_records = graph_inputs._observed_attempts(receipt, 'route_decisions', selectors)
    flow_blocks = graph_inputs._flow_map_blocks(receipt, agent_nodes)
    if status == 'succeeded' and flow_blocks:
        raise ValueError('Successful graph receipt contains a required FlowMap block')
    attempts, choices, run_ids, remaining = {}, {}, set(), graph_inputs.RESULT_LIMIT
    plan = kernel.RoundPlan(nodes)
    nodes_by_path = plan.nodes
    flow_producers = flow_map_producers(nodes_by_path) if flow_blocks else {}
    flow_producer_paths = set(flow_producers.values())
    flow_evidence = {}
    digest_contract = contracts.COMPOSITION_MANIFEST['$defs']['digest']
    for sequence, leaf in enumerate(leaves, 1):
        run_id, input_digest, leaf_status = (leaf.get(name) for name in ('run_id', 'input_digest', 'status'))
        if not isinstance(run_id, str) or re.fullmatch('[a-f0-9]{32}', run_id) is None or run_id in run_ids:
            raise ValueError('Invalid or repeated Agent run ID in graph receipt')
        if leaf_status not in (*graph_inputs._TERMINAL_STATUSES, 'attempted', 'not_dispatched', 'unknown'):
            raise ValueError('Invalid Agent attempt status in graph receipt')
        run_ids.add(run_id)
        contracts.validate(input_digest, digest_contract, 'Attempt input SHA256')
        if leaf.get('result_sha256') is not None:
            contracts.validate(leaf['result_sha256'], digest_contract, 'Attempt result SHA256')
        attempt = {'sequence': sequence, 'instance': leaf['instance'], 'run_id': run_id, 'input_digest': input_digest,
                   'status': leaf_status, 'result_sha256': leaf.get('result_sha256')}
        node = agent_nodes[leaf['instance']]
        if 'original_failure' in leaf:
            failure = leaf['original_failure']
            if (leaf['instance'] not in continuing_branches or leaf_status != 'failed' or attempt['result_sha256'] is not None
                    or not isinstance(failure, dict) or failure.keys() != {'returncode', 'run_sha256'}
                    or not graph_inputs._ordinary_exit_code(failure['returncode'])):
                raise ValueError('Invalid original branch failure record')
            contracts.validate(failure['run_sha256'], digest_contract, 'Original branch failure SHA256')
            attempt['original_failure'] = failure
        if 'profile_result_block' in leaf:
            block = graph_inputs._profile_result_block_shape(leaf['profile_result_block'])
            if (status == 'succeeded' or leaf_status != 'succeeded' or 'required_flow_map' not in node
                    or block['result_sha256'] != leaf.get('result_sha256')):
                raise ValueError('Invalid saved profile result block for this Agent attempt')
            attempt['profile_result_block'] = block
        attempt['reserved_input'] = _observe_reserved_input(directory, attempt, leaf_inputs)
        attempt['original_run'], result_bytes, choice = _observe_leaf_run(
            state, project, receipt, leaf_inputs, attempt, node, remaining,
            flow_evidence=flow_evidence if leaf['instance'] in flow_producer_paths else None)
        remaining -= result_bytes
        attempts[leaf['instance']] = attempt
        if choice is not None:
            choices[leaf['instance']] = choice
    branch_failures = {path for path, attempt in attempts.items() if 'original_failure' in attempt}
    branch_blocks = plan.blocked_by(branch_failures) if branch_failures else {}
    blocked_dependents = branch_blocks.keys() - branch_failures
    if attempts.keys() & blocked_dependents:
        raise ValueError('A blocked workflow consumer has an original Agent attempt')
    if (continuing_branches and status == 'succeeded'
            and (attempts.keys() != agent_nodes.keys() - blocked_dependents
                 or any(attempt['status'] != 'succeeded' for path, attempt in attempts.items() if path not in branch_failures)
                 or agent_sources.encode(unavailable) != agent_sources.encode(plan.unavailable_outputs(branch_blocks)))):
        raise ValueError('Saved successful outputs differ from the original workflow branch outcomes')
    reads = [_observe_verification(project, sequence, read, sources[read['instance']], fixed_review=fixed_review)
             for sequence, read in enumerate(verification_reads, 1)]
    gate = next((node['path'] for node in nodes if node['kind'] == 'verify-fixed-check'), None)
    recovery = graph_recovery._observe_graph_recovery(directory, state.root, receipt, selected_project, review, gate, verification_reads)
    for path in branch_failures:
        attempt = attempts[path]
        attempt['original_reservation'] = graph_recovery._observe_branch_failure_reservation(
            directory, receipt, recovery['authorization']['state'], attempt)
    for attempt in attempts.values():
        if 'profile_result_block' not in attempt:
            continue
        block = attempt['profile_result_block']
        original = attempt['original_run']
        witness = graph_recovery._observe_branch_failure_reservation(directory, receipt, recovery['authorization']['state'], attempt)
        if witness['state'] == 'corroborated':
            expected = {**graph_inputs._reservation_witness(receipt, attempt['sequence'], attempt), 'result': block}
            try:
                persisted = agent_sources.packet(directory, f"profile-result-block-{attempt['sequence']}.json")
                witness['state'] = 'corroborated' if persisted == expected else 'mismatch'
            except (OSError, ValueError) as error:
                witness = agent_sources.observation_failure(error)
        current = original.get('result', {}).get('state')
        attempt['profile_result_block'] = {**block, 'original_witness': witness,
            'evidence_state': ('corroborated' if original.get('profile_result_identity') == 'corroborated'
                and (current == block['state'] or witness['state'] == 'corroborated') else 'receipt-reported')}
    observed_unavailable = {}
    for name, output in unavailable.items():
        causes = [attempts[path] for path in output['blocked_by']]
        states = {entry['original_run'].get('original_failure', {}).get('state') for entry in causes}
        reservations = {entry['original_reservation']['state'] for entry in causes}
        reason_state = 'receipt-reported'
        if (states == {'corroborated'} and reservations <= {'corroborated', 'not_applicable'}
                and all(entry['reserved_input']['state'] == 'available' for entry in causes)):
            reason_state = 'corroborated'
        elif 'mismatch' in states | reservations or any(entry['reserved_input']['state'] == 'mismatch'
                                                        or entry['original_run']['state'] == 'mismatch' for entry in causes):
            reason_state = 'mismatch'
        observed_unavailable[name] = {**output, 'reason_state': reason_state}
    checkpoint, operator_route = _observe_route_checkpoint(directory, receipt, selectors, attempts, choices, recovery)
    follow_up = graph_followup._observe_fixed_follow_up(state, project, directory, composition, receipt, recovery,
                                        checkpoint, operator_route, attempts)
    consultation = graph_followup._observe_packaging_consultation(state, project, directory, composition, receipt, recovery,
                                                   checkpoint, operator_route, attempts)
    decisions = []
    for sequence, record in enumerate(route_records, 1):
        supervised = record['instance'] == receipt.get('pause_before_route')
        decisions.append(_observe_route(sequence, record, selectors[record['instance']], attempts, choices, status,
                          supervised=supervised, operator_route=operator_route if supervised else None,
                          follow_up=follow_up if supervised else None))
    if checkpoint is not None:
        recovery['route_checkpoint'] = checkpoint
    observed_blocks = []
    for path, block in flow_blocks.items():
        if path in attempts:
            raise ValueError('Blocked FlowMap consumer has an original Agent attempt')
        producer = block['producer']
        reason_state = 'receipt-reported'
        if producer is not None:
            original_path = flow_producers.get(path)
            observed = attempts.get(original_path)
            if observed is None or producer != {name: observed[name]
                    for name in ('instance', 'run_id', 'input_digest', 'result_sha256')}:
                raise ValueError('Saved FlowMap block differs from the original producer attempt')
            port = kernel.root_input_port(agent_nodes[path], nodes_by_path, 'task')
            if port is not None and original_path in flow_evidence:
                reason_state = leaf_inputs.flow_map_block_reason(path, inputs[port], flow_evidence[original_path], block)
        observed_blocks.append({**block, 'reason_state': reason_state})
    tool_runs = _tool_observations(state, project, receipt, nodes)
    recorded_paths = {'root', *attempts, *flow_blocks, *(item['instance'] for item in reads + decisions + tool_runs)}
    if follow_up is not None and follow_up.get('state') == 'corroborated':
        recorded_paths.add(follow_up['branch'])
    return {'schema_version': 1, 'kind': 'standalone-workflow-observation', 'project': project,
            'project_revision': receipt['project_revision'], 'root': receipt['root'], 'manifest_digest': manifest_digest,
            'graph_receipt': {'directory': str(directory), 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw),
                              'status': status, 'mode': receipt.get('mode', 'text-only'), 'input_ports': list(root['inputs']),
                              'recorded_output_ports': list(outputs or {})},
            'ordering': {'agent_attempts': 'graph_receipt_reservation_order', 'verification_reads': 'graph_receipt_read_order',
                         'route_decisions': 'graph_receipt_decision_order', 'nodes': 'frozen_manifest_order'},
            'nodes': [{'instance': node['path'], 'kind': node['kind'], 'depends_on': node['depends_on'],
                       'graph_record': 'recorded' if node['path'] in recorded_paths else 'not_recorded',
                       **({'blocked_by': branch_blocks[node['path']]} if node['path'] in blocked_dependents else {})}
                      for node in nodes],
            'agent_attempts': list(attempts.values()), 'verification_reads': reads, 'route_decisions': decisions,
            **({'tool_runs': tool_runs} if tool_runs else {}),
            **({'follow_up': follow_up} if follow_up is not None else {}),
            **({'packaging_consultation': consultation} if consultation is not None else {}),
            **({'unavailable_outputs': observed_unavailable} if observed_unavailable else {}),
            **({'flow_map_blocks': observed_blocks} if observed_blocks else {}),
            'recovery': recovery,
            'process_start': 'unknown',
            'stop_and_cleanup': 'unknown', 'formal_execution_authorized': False}
