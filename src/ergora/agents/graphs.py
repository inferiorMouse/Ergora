"""Execute and observe explicitly selected standalone graphs through original leaf runs."""

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import uuid
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from sqlite3 import Error as StateError

from ergora.agents import backends, check_operations, runs, workflow_tools
from ergora.agents import packaging_consultation as packaging
from ergora.agents.flow_map import FlowMapBlocked, flow_map_producers, validate_flow_map_payload
from ergora.configuration import catalog as components
from ergora.configuration import routing as model_routing
from ergora.configuration import validation as contracts
from ergora.definitions import agents, bundles, workflows
from ergora.definitions.graph_contracts import RouteBlocked, fixed_check_review
from ergora.evidence import agent_sources
from ergora.graph import kernel
from ergora.runtime import action_observations, budget_clock
from ergora.storage.assets import fsync_tree, is_link, publish_directory, write_atomic_bytes
from ergora.storage.state import State, file_lock, resolve_home

RESULT_LIMIT = 8_388_608
_RECEIPT_LIMIT = 10_000_000
_GRAPH_MODES = {'enum': ['text-only', 'readonly-tools']}
_TERMINAL_STATUSES = ('succeeded', 'failed', 'cancelled', 'timed_out')
_VERIFICATION_NODES = ('verify-evidence', 'verify-fixed-check')
_RECOVERY_FIELDS = ('project', 'project_revision', 'root', 'manifest_digest', 'inputs', 'timeout', 'max_prompt_bytes')
_AWAITING_ROUTE = 'awaiting_route_decision'
_ROUTE_DECISION = 'route-operator-decision.json'
_FOLLOW_UP_MANIFEST = 'follow-up-manifest'
_FOLLOW_UP_INVOCATION = 'follow-up-invocation.json'
_ROUTE_ACTIONS = ('follow-up', 'finish', 'select')
_FIXED_READ_ATTEMPT = 'verification-attempt.json'
_FIXED_READ_COMPLETE = 'verification-complete.json'
_FIXED_OUTPUT_DIGESTS = ('receipt_sha256', 'fixed_results_sha256')


@dataclass(frozen=True)
class PinnedFixedReview:
    branch: str
    manifest: Path
    manifest_digest: str
    inputs: dict


class _UnknownFollowUp(ValueError):
    pass


class _TerminalFollowUp(ValueError):
    def __init__(self, observation):
        self.status = observation['terminal_status']
        super().__init__(f'Original follow-up {observation["id"]} reported {self.status}')


def _verify_sources(composition, inputs):
    from ergora.execution.verification import validate_fixed_check_source, validate_readback_source

    sources = {}
    nodes = {node['path']: node for node in composition['instances']}
    for node in nodes.values():
        if node['kind'] not in _VERIFICATION_NODES:
            continue
        binding = node['inputs']['source']
        parent = node['parent']
        while parent is not None:
            if 'input' not in binding:
                raise RouteBlocked(node['path'], 'Verification evidence source must come from a workflow root input')
            scope = nodes[parent]
            binding = scope['inputs'][binding['input']]
            parent = scope['parent']
        validate = validate_fixed_check_source if node['kind'] == 'verify-fixed-check' else validate_readback_source
        try:
            sources[node['path']] = validate(inputs[binding['input']])
        except ValueError as error:
            raise RouteBlocked(node['path'], str(error)) from error
    return sources


def _fixed_review_context(composition, inputs, manifest_digest):
    from ergora.agents.review_requests import task_identity

    selected = fixed_check_review(composition)
    if selected is None:
        return None
    _, leaf = selected
    task = inputs['task']
    try:
        task_sha256 = task_identity(task)
        packet_sha256 = task.get('source_sha256')
        if not isinstance(packet_sha256, str) or re.fullmatch('[a-f0-9]{64}', packet_sha256) is None:
            raise ValueError('Fixed-check review requires a source-bound task with its original packet digest')
    except ValueError as error:
        raise RouteBlocked(leaf['path'], str(error)) from error
    return {'manifest_digest': manifest_digest, 'instance': leaf['path'], 'task_sha256': task_sha256,
            'packet_sha256': packet_sha256}


def bounded_json(value, limit: int) -> bytes:
    encoded = bytearray()
    for part in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':')).iterencode(value):
        encoded.extend(part.encode('utf-8'))
        if len(encoded) > limit:
            raise workflows.PromptCapacityError(f'Complete workflow data exceeds {limit} bytes')
    return bytes(encoded)


def _graph_authority_sha(receipt):
    authority = [receipt[name] for name in _RECOVERY_FIELDS]
    if 'pause_before_route' in receipt:
        authority.append(receipt['pause_before_route'])
    for name in ('fixed_follow_up', 'follow_up_parent', 'packaging_consultation', 'leaf_bindings', 'mode', 'workspace',
                 'render_policy'):
        if name in receipt:
            authority.append([name, receipt[name]])
    return hashlib.sha256(bounded_json(authority, _RECEIPT_LIMIT)).hexdigest()


def _write_recovery_record(directory, name, record, *, preserve_order=False):
    encoded = bounded_json(record, _RECEIPT_LIMIT) if preserve_order else agent_sources.encode(record)
    write_atomic_bytes(directory / name, encoded + b'\n', exclusive=True)
    agent_sources.sync_directory_chain(directory)


def _enter_owner(stack, path):
    try:
        return stack.enter_context(file_lock(path, blocking=False))
    except BlockingIOError as error:
        raise ValueError('The original graph coordinator is still active') from error


def _owner_identity(stat_result):
    return [stat_result.st_dev, stat_result.st_ino]


def leaf_result_schema(node, *, flow_map_producer=False):
    routed = 'route_choices' in node
    schema = agents.result_schema(['response', 'route'] if routed else ['response'], review=node['role'] == 'reviewer')
    artifacts = schema['properties']['artifacts']
    if routed:
        artifacts['properties']['route'] = {'type': 'string', 'enum': node['route_choices']}
    if flow_map_producer:
        artifacts['properties']['response']['type'] = ['string', 'null']
    return schema


def _route_record(node, choice, source):
    selected = None if choice == 'none' else f"{node['parent']}/{choice}"
    return {'instance': node['path'], 'choice': choice, 'eligible': node['branches'], 'selected': selected,
            'skipped': [path for path in node['branches'] if path != selected],
            'source': {key: source[key] for key in ('instance', 'run_id', 'input_digest', 'result_sha256')}}


def _check_route_pause(composition, selector, recoverable):
    if not recoverable:
        raise ValueError('A route checkpoint requires an original recoverable graph')
    if not any(node['kind'] == 'choose-agent' and node['path'] == selector for node in composition['instances']):
        raise ValueError('Select an exact choose-agent instance from the frozen graph')


def _fixed_follow_up_binding(composition, selector, selection, max_prompt_bytes, *, preflight=False):
    nodes = {node['path']: node for node in composition['instances']}
    route = nodes.get(selector, {})
    if (route.get('kind') != 'choose-agent' or route['parent'] != 'root'
            or selection.branch not in route['branches']):
        raise ValueError('Fixed review follow-up must bind one original root route branch')
    selected = set(route['branches']) | set(route['depends_on']) | {selector, 'root'}
    if any(node['path'] not in selected and node['kind'] != 'join' for node in nodes.values()):
        raise ValueError('Fixed review follow-up requires one original analyzer and route')
    manifest = workflows.inspect_manifest(selection.manifest, material=True)
    if manifest['digest'] != selection.manifest_digest:
        raise ValueError('Fixed review follow-up manifest differs from its exact selection')
    child = manifest['composition']
    gate = fixed_check_review(child)
    if gate is None:
        raise ValueError('Fixed review follow-up requires the exact fixed-check review workflow')
    _, leaf = gate
    branch = nodes[selection.branch]
    if any(leaf[name] != branch[name] for name in ('ref', 'role', 'backend_request')):
        raise ValueError('Fixed review follow-up reviewer differs from the original branch')
    workflows._within(leaf['permissions'], branch['permissions'], selection.branch)
    workflows._within(child['grant']['permissions'], composition['grant']['permissions'], selection.branch)
    if any(value > composition['grant']['limits'][name]
           for name, value in child['grant']['limits'].items()):
        raise ValueError('Fixed review follow-up exceeds an original graph grant limit')
    encoded = _graph_inputs(child, selection.inputs, max_prompt_bytes, recoverable=True)
    inputs = json.loads(encoded)
    _verify_sources(child, inputs)
    _fixed_review_context(child, inputs, selection.manifest_digest)
    if preflight:
        _preflight_leaves(GraphLeafInputs(child, max_prompt_bytes, workflows.RENDER_POLICY_V2), inputs, None)
    if 'wait_seconds' in inputs['check']:
        raise ValueError('Fixed review follow-up requires a completed original check')
    root = child['instances'][0]
    projection = {'port': 'result', 'binding': root['outputs']['result'], 'producer': leaf['path']}
    return {'branch': selection.branch, 'manifest_digest': selection.manifest_digest, 'root': child['root'],
            'grant_sha256': agent_sources.sha(child['grant']), 'inputs': inputs, 'output_projection': projection}


def _follow_up_invocation(receipt, checkpoint, decision, result_limit):
    binding = receipt['fixed_follow_up']
    return {'parent_recovery_sha256': receipt['recovery_sha256'], 'route_checkpoint_sha256': checkpoint,
            'decision_sha256': decision, 'binding_sha256': agent_sources.sha(binding),
            'output_projection': binding['output_projection'], 'result_limit': result_limit}


def _recovery_run_id(receipt, path):
    return agent_sources.sha([receipt['recovery_sha256'], path])[:32]


def _reservation_witness(receipt, sequence, attempt):
    return {'schema_version': 1, 'sequence': sequence, 'recovery_sha256': receipt['recovery_sha256'],
            **{key: attempt.get(key) for key in ('instance', 'run_id', 'input_digest')}}


def _check_reservation(directory, receipt, sequence, attempt):
    raw = agent_sources.encode(_reservation_witness(receipt, sequence, attempt)) + b'\n'
    detail = f'Saved graph reservation witness differs from its original attempt: {attempt["instance"]}'
    try:
        observed = agent_sources.artifact(directory, f'reservation-{sequence}.json', len(raw))
    except (OSError, ValueError) as error:
        raise agent_sources.ArtifactIdentityError(detail) from error
    if observed != raw:
        raise agent_sources.ArtifactIdentityError(detail)


class GraphLeafInputs:
    """Compile, prepare and reconstruct workflow ports under the graph's opening policy."""

    def __init__(self, composition: dict, limit: int, policy: object, manifest_digest: str | None = None):
        self.manifest_digest = manifest_digest
        self.composition = composition
        self.limit = limit
        count = sum(node['kind'] == 'agent' for node in composition['instances'])
        self.scoped = workflows.uses_scoped_rendering(policy, latest=workflows.RENDER_POLICY_V3) and count > 1
        self.prefix = policy == workflows.RENDER_POLICY_V3

    @classmethod
    def from_receipt(cls, composition: dict, receipt: dict):
        return cls(composition, receipt['max_prompt_bytes'], receipt.get('render_policy'), receipt['manifest_digest'])

    def compile(self, path: str, task: bytes) -> tuple[dict, bytes]:
        return workflows.compile_input(self.composition, path, task, self.limit,
                                             input_origin='workflow-port', leaf_scope_note=self.scoped,
                                             shared_task_bytes=len(task) if self.prefix else None)

    def prepare(self, manifest, path, task, destination, digest):
        return workflows.prepare_input_from_manifest(manifest, path, task, destination, self.limit,
            manifest_digest=digest, inventory_root=manifest.parent, input_origin='workflow-port', leaf_scope_note=self.scoped,
            shared_task_bytes=len(task) if self.prefix else None)

    def reconstruct(self, source, path, task):
        prepared = workflows.inspect_input(source)
        expected, _ = self.compile(path, bounded_json(task, self.limit))
        request = dict(prepared['request'])
        inventory = request.pop('attachment_inventory', None)
        if inventory is not None and (prepared['inventory_root'] != str(source.parent.absolute())
                                      or inventory['manifest_sha256'] != self.manifest_digest):
            raise agent_sources.ArtifactIdentityError('Saved graph input differs from its original inventory')
        if agent_sources.encode(request) != agent_sources.encode(expected):
            raise agent_sources.ArtifactIdentityError(
                f'Saved graph input differs from its reconstructed task or manifest: {path}')
        return prepared

    def matches(self, request, instance):
        if not isinstance(request, dict) or self.prefix != ("shared_task_bytes" in request):
            return False
        expected = {key: self.composition[key] for key in ('root', 'grant', 'preview_sha256')}
        expected.update(instance=instance, input_origin='workflow-port', max_prompt_bytes=self.limit,
                        leaf_scope_note=True if self.scoped else None)
        return agent_sources.encode({key: request.get(key) for key in expected}) == agent_sources.encode(expected)

    def flow_map_task(self, path, original, result, task_sha256, producer):
        original_task = bounded_json(original, self.limit)
        flow = validate_flow_map_payload(
            original, result, expected_task_sha256=hashlib.sha256(original_task).hexdigest(),
            producer_task_sha256=task_sha256, producer=producer,
        )
        task = {'task': original, 'flow_map': flow, 'flow_map_producer': producer}
        try:
            bundles.check_document_tree(task, 'FlowMap profile input')
        except ValueError as error:
            raise FlowMapBlocked('oversize-flow-map', producer) from error
        try:
            self.compile(path, bounded_json(task, self.limit))
        except workflows.PromptCapacityError as error:
            raise FlowMapBlocked('oversize-flow-map', producer) from error
        except UnicodeEncodeError as error:
            raise FlowMapBlocked('invalid-flow-map', producer) from error
        return task

    def flow_map_block_reason(self, path, original, evidence, block):
        task_sha256, result = evidence
        if task_sha256 != hashlib.sha256(bounded_json(original, self.limit)).hexdigest():
            return 'receipt-reported'
        try:
            self.flow_map_task(path, original, result, task_sha256, block['producer'])
        except FlowMapBlocked as error:
            if str(error) != block['reason']:
                raise ValueError('Saved FlowMap block differs from the original producer evidence') from error
            return 'corroborated'
        raise ValueError('Original producer evidence does not establish the saved FlowMap block')


def _expected_leaf_binding(node, leaf_bindings=None):
    if leaf_bindings and node['path'] in leaf_bindings:
        return leaf_bindings[node['path']]['binding']
    return node['backend_request']


def _leaf_mode(path, bindings, default):
    return (bindings or {}).get(path, {}).get("mode", default)


def _uses_workspace(bindings, default):
    return default == "readonly-tools" or any(spec.get("mode") == "readonly-tools" for spec in (bindings or {}).values())


def _matches_leaf_policy(original, node, receipt):
    policy = original.get('policy')
    return (original.get('role') == node['role']
            and original.get('binding') == _expected_leaf_binding(node, receipt.get('leaf_bindings'))
            and isinstance(policy, dict) and policy.get('mode') == _leaf_mode(node['path'], receipt.get('leaf_bindings'), receipt.get('mode', 'text-only'))
            and (policy['mode'] != 'readonly-tools'
                 or agent_sources.encode(policy.get('workspace')) == agent_sources.encode(receipt['workspace'])))


def _matches_original_leaf(observed, attempt, node, receipt):
    original, supplied = observed['run'], observed['input']
    return (original['id'] == attempt['run_id']
            and type(original.get('project_revision')) is int and original['project_revision'] == receipt['project_revision']
            and original.get('formal_execution_authorized') is False
            and _matches_leaf_policy(original, node, receipt)
            and supplied['available'] and supplied['digest'] == attempt['input_digest']
            and supplied['request']['instance'] == node['path'] and supplied['request']['input_origin'] == 'workflow-port'
            and observed['prompt']['available'])


def _recover_agent_result(observed, node, attempt, receipt):
    path = node['path']
    original, result = observed['run'], observed['result']
    if original['status'] != 'succeeded':
        raise ValueError(f'Graph recovery requires a proven successful original Agent outcome: {path}')
    if (not _matches_original_leaf(observed, attempt, node, receipt)
            or not result['available']
            or (('result_sha256' in attempt or attempt['status'] == 'succeeded')
                and attempt.get('result_sha256') != result['sha256'])):
        raise agent_sources.ArtifactIdentityError(
            f'Graph recovery requires matching original Agent input, prompt and result evidence: {path}')
    return result


def _route_checkpoint_record(receipt, recommendation):
    return {'schema_version': 1, 'recovery_sha256': receipt['recovery_sha256'], 'recommendation': recommendation}


def _checked_checkpoint_sha(receipt, recommendation):
    checkpoint = receipt.get('route_checkpoint')
    if (recommendation['selected'] is None or agent_sources.encode(checkpoint)
            != agent_sources.encode(_route_checkpoint_record(receipt, recommendation))):
        raise agent_sources.ArtifactIdentityError('Saved route checkpoint differs from its original analyzer evidence')
    return agent_sources.sha(checkpoint)


def _check_operator_decision(decision, checkpoint_sha, deadline_ns, timeout, *, now_ns=None):
    fields = {'schema_version', 'checkpoint_sha256', 'action', 'accepted_monotonic_ns'}
    if isinstance(decision, dict) and decision.get('action') == 'select':
        fields.add('branch')
    if (not isinstance(decision, dict) or decision.keys() != fields
            or type(decision['schema_version']) is not int or decision['schema_version'] != 1
            or decision['checkpoint_sha256'] != checkpoint_sha or decision['action'] not in _ROUTE_ACTIONS):
        raise agent_sources.ArtifactIdentityError('Saved operator decision differs from the original route checkpoint')
    accepted = decision['accepted_monotonic_ns']
    if (type(accepted) is not int or not deadline_ns - timeout * 1_000_000_000 <= accepted < deadline_ns
            or (now_ns is not None and accepted > now_ns)):
        raise ValueError('Saved operator decision is outside the original graph clock')


def _decided_route(node, recommendation, decision, *, fixed_follow_up=None):
    action = decision['action']
    if action == 'select':
        branch = decision['branch']
        if not isinstance(branch, str) or branch not in node['branches']:
            raise ValueError('Select an exact eligible Agent branch from the frozen route')
        if fixed_follow_up is not None and branch == fixed_follow_up['branch']:
            raise ValueError('A pinned fixed-review branch requires the original follow-up recommendation')
        choice = branch.rsplit('/', 1)[1]
    else:
        choice = recommendation['choice'] if action == 'follow-up' else 'none'
    return {**_route_record(node, choice, recommendation['source']), 'operator_decision_sha256': agent_sources.sha(decision)}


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
        digests.update(_FIXED_OUTPUT_DIGESTS)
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
            'evidence_sha256': hashlib.sha256(bounded_json(evidence, result_limit)).hexdigest(),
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


_FLOW_MAP_BLOCKS = {
    'unverified-producer', 'original-task-mismatch', 'missing-flow-map', 'invalid-flow-map',
    'missing-original-identities', 'baseline-mismatch', 'source-mismatch', 'oversize-flow-map',
}


def _flow_map_blocks(receipt, nodes):
    paths = {path for path, node in nodes.items() if 'required_flow_map' in node}
    values = _observed_attempts(receipt, 'flow_map_blocks', paths)
    for value in values:
        if (value.keys() != {'instance', 'reason', 'producer'} or not isinstance(value['reason'], str)
                or value['reason'] not in _FLOW_MAP_BLOCKS):
            raise ValueError('Invalid required FlowMap block record')
        producer = value['producer']
        if producer is not None and (not isinstance(producer, dict)
                or producer.keys() != {'instance', 'run_id', 'input_digest', 'result_sha256'}
                or any(not isinstance(item, str) for item in producer.values())):
            raise ValueError('Invalid required FlowMap producer record')
    return {value['instance']: value for value in values}


def _ordinary_exit_code(code):
    return type(code) is int and 0 < code <= 255


def _original_branch_failure(observed, attempt, node, receipt):
    original = observed['run']
    if (original['status'] == 'failed' and _ordinary_exit_code(original.get('returncode'))
            and original.get('result_sha256') is None and 'error' not in original
            and isinstance(original.get('finished'), str)
            and _matches_original_leaf(observed, attempt, node, receipt)):
        return {'returncode': original['returncode'], 'run_sha256': agent_sources.sha(original)}
    return None


def _profile_result_identity(observed, attempt, node, receipt):
    original = observed['run']
    if ('required_flow_map' in node and original['status'] == 'succeeded' and original.get('result_sha256')
            and attempt.get('result_sha256', original['result_sha256']) == original['result_sha256']
            and _matches_original_leaf(observed, attempt, node, receipt)):
        return {'run_sha256': agent_sources.sha(original), 'result_sha256': original['result_sha256']}
    return None


def _profile_result_block_shape(block):
    if (not isinstance(block, dict) or block.keys() != {'state', 'run_sha256', 'result_sha256'}
            or block['state'] not in ('missing', 'mismatch')):
        raise ValueError('Invalid original profile result block')
    digest = contracts.COMPOSITION_MANIFEST['$defs']['digest']
    for key in ('run_sha256', 'result_sha256'):
        contracts.validate(block[key], digest, 'Original profile result block SHA256')
    return block


def _branch_blocks(nodes, failures):
    # Frozen instance order visits each structural parent and each control dependency before its consumers.
    blocked = {}
    for path, node in nodes.items():
        causes = {cause for dependency in (node['parent'], *node['depends_on']) for cause in blocked.get(dependency, ())}
        if path in failures:
            if causes:
                raise ValueError(f'Blocked Workflow leaf has an original branch failure: {path}')
            causes.add(path)
        if causes:
            blocked[path] = sorted(causes)
    return blocked


def _unavailable_root_outputs(root, blocked):
    unavailable = {}
    for name, binding in root['outputs'].items():
        if 'node' in binding:
            producer = root['path'] + '/' + binding['node']
            if producer in blocked:
                unavailable[name] = {'producer': producer, 'blocked_by': blocked[producer]}
    return unavailable


class _GraphRun:
    def __init__(self, state, project, composition, directory, receipt, deadline, codex_config, stop_requested, fixed_review,
                 *, recovery=None, lock_fd=None):
        self.state, self.project = state, project
        self.composition = composition
        self.leaf_inputs = GraphLeafInputs.from_receipt(composition, receipt)
        self.nodes = {item['path']: item for item in composition['instances']}
        self.directory, self.receipt, self.deadline = directory, receipt, deadline
        self.codex_config = codex_config
        self.stop_requested = stop_requested
        self.plan = kernel.RoundPlan(composition['instances'])
        self.frame = kernel.RoundFrame(receipt['inputs'], _round_concurrency(composition))
        self.stop = self.frame.fence
        self.result_bytes = 0
        self.leaf_started = {}
        self.completed = self.frame.completed
        self.blocked = self.frame.blocked
        completion = self.nodes['root'].get('completion', {})
        self.continuing_branches = set(completion.get('continue_after_failure', ()))
        self.branch_failures = set()
        self.unavailable_outputs = {}
        self.leaf_task_hashes = {}
        self.flow_map_producers = flow_map_producers(self.nodes)
        self.flow_map_producer_paths = set(self.flow_map_producers.values())
        self.has_flow_map_gate = any('required_flow_map' in node for node in self.nodes.values())
        self.fixed_review = fixed_review
        self.recovery = recovery
        self.lock_fd = lock_fd
        self.result_limit = recovery['result_limit'] if recovery is not None else RESULT_LIMIT
        self.unreserved = None
        self.check_before_send = False
        self.resumed_wait = None
        self.pause_before_route = receipt.get('pause_before_route')
        self.route_checkpoint = None
        self.checkpoint_sha = None
        self.operator_decision = None
        self.follow_up_output = None
        self.packaging_selection = receipt.get('packaging_consultation')
        self.packaging_request = None
        self.recovered_packaging_reply = None

    def save(self):
        self.check_owner()
        write_atomic_bytes(self.directory / 'run.json', bounded_json(self.receipt, _RECEIPT_LIMIT) + b'\n')
        if self.recovery is not None:
            agent_sources.sync_directory_chain(self.directory.parent)

    def stop_signalled(self):
        return self.stop.is_set() or (self.stop_requested is not None and self.stop_requested())

    def recovery_clock_expired(self):
        return self.recovery is not None and budget_clock.remaining(self.recovery['clock'], self.receipt['timeout']) <= 0

    def should_stop(self):
        return self.stop_signalled() or self.recovery_clock_expired()

    def operation_stop(self):
        if 'follow_up_parent' in self.receipt:
            return self.stop_signalled()
        return self.should_stop()

    def check_active(self):
        self.check_owner()
        if self.stop_signalled():
            self.fence_stop()
            raise KeyboardInterrupt
        if time.monotonic() >= self.deadline or self.recovery_clock_expired():
            raise TimeoutError('The original workflow deadline expired')

    def fence_stop(self):
        if self.recovery is not None and not (self.directory / 'stop.json').exists():
            self.check_owner()
            _write_recovery_record(self.directory, 'stop.json', {'status': 'cancelled'})

    def check_owner(self):
        if self.recovery is not None:
            lock = self.directory / '.owner.lock'
            if _owner_identity(lock.stat(follow_symlinks=False)) != self.recovery['owner_identity']:
                raise ValueError('The original graph owner lock was replaced')

    def reservation_witness(self, sequence, attempt):
        return _reservation_witness(self.receipt, sequence, attempt)

    def check_reservations(self, names, leaves):
        witnesses = {name for name in names if name.startswith('reservation-')}
        expected = {f'reservation-{index}.json' for index in range(1, len(leaves) + 1)}
        if witnesses != expected:
            raise ValueError('Saved graph reservation witnesses differ from graph progress')
        for sequence, attempt in enumerate(leaves, 1):
            self.check_active()
            _check_reservation(self.directory, self.receipt, sequence, attempt)

    def check_leaf_admission(self):
        self.check_active()
        if self.result_bytes >= self.result_limit:
            raise ValueError('Workflow has no remaining result bytes')

    def reserve_leaf(self, node, task):
        if self.result_bytes >= self.result_limit:
            raise ValueError('Workflow has no remaining result bytes')
        path = node['path']
        if self.packaging_selection is not None and path == self.packaging_selection['recipient']:
            assert self.packaging_request is not None
            source = self.packaging_request['authority']['original_requester']
            requester = next(attempt for attempt in self.receipt['leaves'] if attempt['run_id'] == source['run_id'])
            observed = runs.inspect_run(self.state, self.project['id'], requester['run_id'],
                                        max_result_bytes=self.result_limit)
            self.confirm_packaging_source(requester, observed)
            marker = self.directory / packaging.REQUEST
            if os.path.lexists(marker):
                packaging.verify(self.directory, packaging.REQUEST, self.packaging_request, durable=True)
            else:
                self.publish_route_record(packaging.REQUEST, self.packaging_request)
        limit = self.receipt['max_prompt_bytes']
        mode = _leaf_mode(path, self.receipt.get('leaf_bindings'), self.receipt.get('mode', 'text-only'))
        options = {}
        _apply_leaf_binding_options(self.receipt, path, options)
        try:
            task_bytes = bounded_json(task, limit)
            request, _ = self.leaf_inputs.compile(path, task_bytes)
            runs.preflight_graph_leaf(
                node, self.codex_config, binding=options.get('binding_override'),
                allow_provider_switch=bool(options.get('allow_provider_switch')), mode=mode,
                prompt_bytes=request['prompt_bytes'],
            )
        finally:
            self.check_active()
        source = self.directory / f"input-{len(self.receipt['leaves']) + 1}"
        if self.unreserved is None:
            prepared = self.leaf_inputs.prepare(self.directory/'manifest', path, task_bytes, source, self.receipt['manifest_digest'])
        else:
            prepared = self.recovery_input(source, path, task)
            if (path, prepared['digest']) != self.unreserved:
                raise ValueError('Unreserved graph input changed before its original leaf was dispatched')
            self.unreserved = None
        if self.fixed_review is not None:
            gate, = self.nodes[node['parent']]['depends_on']
            options['_fixed_check_proof'] = self.completed[gate]['result']
        flow_map_producer = path in self.flow_map_producer_paths
        if 'route_choices' in node or flow_map_producer:
            options['result_schema'] = leaf_result_schema(node, flow_map_producer=flow_map_producer)
        if flow_map_producer:
            options['_allow_omitted_response'] = True
        self.check_leaf_admission()
        run_id = uuid.uuid4().hex if self.recovery is None else _recovery_run_id(self.receipt, path)
        attempt = {'instance': path, 'run_id': run_id, 'input_digest': prepared['digest'], 'status': 'attempted'}
        self.receipt['leaves'].append(attempt)
        try:
            if self.recovery is not None:
                # Keep immutable pre-send identity even if progress is restored from an older snapshot.
                sequence = len(self.receipt['leaves'])
                _write_recovery_record(self.directory, f'reservation-{sequence}.json',
                                       self.reservation_witness(sequence, attempt))
            self.save()
            self.check_before_send = True
        except BaseException:
            attempt['status'] = 'not_dispatched'
            raise
        if mode == 'readonly-tools':
            options['expected_workspace'] = self.receipt['workspace']
        self.leaf_started[run_id] = (time.monotonic(), request['prompt_bytes'])
        invoke = partial(runs.run_input, self.state, self.project['id'], source, self.receipt['timeout'],
            mode=mode,
            codex_config=self.codex_config, deadline=self.deadline, input_digest=prepared['digest'], run_id=attempt['run_id'],
            expected_revision=self.project['revision'], stop_requested=self.operation_stop, **options)
        return kernel.Ticket(path, (attempt, invoke))

    def finish_leaf(self, future, attempt):
        path = attempt['instance']
        started = self.leaf_started.pop(attempt['run_id'], None)
        if started is not None:
            elapsed = max(0.0, time.monotonic() - started[0])
            self.receipt.setdefault('resource_meter', {})[path] = kernel.resource_meter(
                elapsed, started[1], self.receipt['max_prompt_bytes'], 1)
        try:
            job = future.result()
        except (OSError, ValueError, RecursionError, KeyboardInterrupt, StateError) as error:
            # The caller can lose the outcome after the original owner stored it.
            try:
                job = agent_sources.record(self.state, self.project['id'], attempt['run_id'])
                if (job['kind'] != 'composition-agent-run' or job.get('input_digest') != attempt['input_digest']
                        or job['status'] in ('preparing', 'running')):
                    raise ValueError('No matching terminal Agent outcome')
            except (OSError, ValueError, KeyError, StateError):
                attempt['status'] = 'unknown'
                raise error from None
        attempt.update(status=job['status'], result_sha256=job.get('result_sha256'))
        if job['status'] != 'succeeded':
            if job['status'] == 'timed_out':
                raise TimeoutError(f'Workflow leaf reached its deadline: {path}')
            if job['status'] == 'cancelled':
                raise KeyboardInterrupt
            if (path in self.continuing_branches and not self.stop.is_set()
                    and job['status'] == 'failed' and _ordinary_exit_code(job.get('returncode'))):
                observed = runs.inspect_run(self.state, self.project['id'], attempt['run_id'])
                original = observed['run']
                failure = _original_branch_failure(observed, attempt, self.nodes[path], self.receipt)
                if (failure is None or agent_sources.encode(original)
                        != agent_sources.encode({key: job.get(key) for key in original})):
                    raise ValueError(f'Workflow leaf lacks matching original ordinary failure evidence: {path}')
                return self.record_branch_failure(attempt, failure)
            raise ValueError(f'Workflow leaf {path} reported {job["status"]}')
        remaining = self.result_limit - self.result_bytes
        if remaining <= 0:
            raise ValueError('Workflow has no remaining result bytes')
        observed = runs.inspect_run(self.state, self.project['id'], attempt['run_id'], max_result_bytes=remaining)
        result = observed['result']
        if not result['available']:
            if self.block_profile_result(self.nodes[path], attempt, observed):
                return self.completed[path]
            raise ValueError(f'Workflow leaf {path} cannot supply its original result within the remaining {remaining} bytes: '
                             + result['error'])
        if (not _matches_original_leaf(observed, attempt, self.nodes[path], self.receipt)
                or result['sha256'] != attempt['result_sha256']):
            raise ValueError(f'Original workflow leaf evidence is unavailable: {path}')
        self.result_bytes += result['bytes']
        if path in self.flow_map_producer_paths:
            self.leaf_task_hashes[path] = observed['input']['request']['task_sha256']
        if self.packaging_selection is not None and path == self.packaging_selection['recipient']:
            self.accept_packaging_reply(attempt, observed)
        return {'result': result['document']}

    def block_profile_result(self, node, attempt, observed, *, sequence=None):
        """Drain independent work after a checked profile run loses its output."""
        path = node['path']
        recorded = attempt.get('profile_result_block')
        saved = None
        if sequence is not None:
            marker = f'profile-result-block-{sequence}.json'
            if not os.path.lexists(self.directory / marker):
                if recorded is None:
                    # Reconstruct existing authority before resuming; later leaves may already be reserved.
                    return False
                raise ValueError(f'Saved profile result block is missing its original witness: {path}')
            saved = agent_sources.packet(self.directory, marker, confirm_durable=True)
            if not isinstance(saved, dict) or (recorded is not None and saved.get('result') != recorded):
                raise ValueError(f'Saved profile result block differs from its original witness: {path}')
        result = observed['result']
        missing = result.get('state') in ('missing', 'mismatch')
        if saved is None and not missing:
            return False
        identity = _profile_result_identity(observed, attempt, node, self.receipt)
        if identity is None and saved is None:
            return False
        self.check_active()
        if saved is not None:
            block = _profile_result_block_shape(saved.get('result'))
            if (identity != {key: block[key] for key in ('run_sha256', 'result_sha256')}
                    or saved != {**self.reservation_witness(sequence, attempt), 'result': block}):
                raise ValueError(f'Profile result block differs from its original attempt: {path}')
        else:
            assert identity is not None
            block = {'state': result['state'], **identity}
            if self.recovery is not None:
                sequence = next(index for index, leaf in enumerate(self.receipt['leaves'], 1) if leaf is attempt)
                _write_recovery_record(self.directory, f'profile-result-block-{sequence}.json',
                                       {**self.reservation_witness(sequence, attempt), 'result': block})
        attempt.update(status='succeeded', result_sha256=block['result_sha256'], profile_result_block=block)
        self.frame.block(path)
        return True

    def record_branch_failure(self, attempt, failure):
        self.check_active()
        path = attempt['instance']
        attempt.update(status='failed', result_sha256=None, original_failure=failure)
        self.branch_failures.add(path)
        self.blocked.add(path)
        return {'status': 'failed'}

    def check_fixed_read_cutoff(self, attempt):
        self.check_active()
        now = time.monotonic_ns()
        if now >= attempt['deadline_monotonic_ns']:
            raise TimeoutError('The original fixed-check read deadline expired')
        return now

    def prepare_verification(self, path, source):
        self.check_active()
        if self.resumed_wait is None:
            reads = self.receipt.setdefault('verification_reads', [])
            record = {'instance': path, 'source': source, 'status': 'attempted'}
            attempt = None
            if self.recovery is not None:
                attempt = _fixed_read_attempt(self.receipt, self.recovery, self.fixed_review, path, source, time.monotonic_ns())
                _write_recovery_record(self.directory, _FIXED_READ_ATTEMPT, attempt)
                record['attempt_sha256'] = agent_sources.sha(attempt)
            reads.append(record)
            self.save()
        else:
            record, attempt = self.resumed_wait
            self.resumed_wait = None
        return record, attempt

    def read_verification(self, kind, source, attempt):
        from ergora.agents.check_operations import read_candidate_verification, read_fixed_check_proof

        options = {'expected_revision': self.project['revision'], 'deadline': self.deadline,
                   'stop_requested': self.operation_stop}
        if attempt is not None:
            self.check_fixed_read_cutoff(attempt)
            options.update(deadline=attempt['deadline_monotonic_ns'] / 1_000_000_000, lock_fd=self.lock_fd)
        if kind == 'verify-fixed-check':
            return read_fixed_check_proof(self.state, self.project['id'], source, self.fixed_review, **options)
        try:
            evidence = read_candidate_verification(self.state, self.project['id'], source, **options)
        except RuntimeError as error:
            raise ValueError(f'Candidate verification evidence reader failed: {error}') from error
        if self.should_stop():
            raise KeyboardInterrupt
        if time.monotonic() >= self.deadline:
            raise TimeoutError('The original workflow deadline expired')
        return evidence

    def finish_verification(self, record, attempt, read, *, graph_expired=False, completed_before_fence=False):
        try:
            evidence = read()
            result_bytes = len(bounded_json(evidence, self.result_limit - self.result_bytes))
            if not completed_before_fence:
                self.check_active()
            if attempt is not None:
                _check_fixed_proof(self.receipt, self.fixed_review, record['source'], evidence)
                completion = _fixed_read_completion(attempt, evidence, self.check_fixed_read_cutoff(attempt), self.result_limit)
                _write_recovery_record(self.directory, _FIXED_READ_COMPLETE, completion, preserve_order=True)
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
        self.result_bytes += result_bytes
        record.update(status='validated', evidence=evidence)
        self.save()
        return {'result': evidence}

    def restore_fixed_read(self, inputs):
        if self.fixed_review is None:
            if ('verification_reads' in self.receipt
                    or any(os.path.lexists(self.directory / name) for name in (_FIXED_READ_ATTEMPT, _FIXED_READ_COMPLETE))):
                raise ValueError('Saved verification progress has no original fixed-check gate')
            return None
        gate, = (node['path'] for node in self.nodes.values() if node['kind'] == 'verify-fixed-check')
        reads = _observed_attempts(self.receipt, 'verification_reads', {gate})
        if len(reads) != 1:
            raise ValueError('Recovery requires the original completed fixed-check proof')
        try:
            attempt = agent_sources.packet(self.directory, _FIXED_READ_ATTEMPT, confirm_durable=True)
        except FileNotFoundError as error:
            raise ValueError('Recovery requires the immutable original fixed-check read attempt') from error
        source = inputs['check']
        expected = _fixed_attempt_progress(self.receipt, self.recovery, self.fixed_review, gate, source, attempt,
                                           now_ns=time.monotonic_ns())
        record, = reads
        pending = record.get('status') == 'attempted'
        if pending:
            _check_attempted_progress(self.receipt, record, expected)
            if any(path.name.startswith(('input-', 'reservation-')) for path in self.directory.iterdir()):
                raise ValueError('Saved fixed-check read is still attempted with dependent work already recorded')
        if not os.path.lexists(self.directory / _FIXED_READ_COMPLETE):
            if not pending or attempt['mode'] != 'wait':
                raise ValueError('Recovery requires the original completed fixed-check proof')
            self.check_fixed_read_cutoff(attempt)
            run_id = _recovery_run_id(self.receipt, self.fixed_review['instance'])
            try:
                entries = (self.state.root / 'runs').iterdir()
                if any(path.name == run_id or path.name.startswith(run_id + '.') for path in entries):
                    raise ValueError('Saved fixed-check wait has dependent Agent run artifacts')
            except FileNotFoundError:
                pass
            self.resumed_wait = record, attempt
            return None
        # A present completion must corroborate the proof, including after an interrupted write.
        completion = agent_sources.packet(self.directory, _FIXED_READ_COMPLETE, confirm_durable=True)
        validated = _fixed_completion_tick(attempt, completion)
        if validated > self.check_fixed_read_cutoff(attempt):
            raise ValueError('Saved fixed-check proof validation time is in the future')
        validated_record = _fixed_completed_progress(self.receipt, self.recovery, self.fixed_review,
                                                     attempt, expected, completion, validated)
        if not pending and agent_sources.encode(record) != agent_sources.encode(validated_record):
            raise ValueError('Saved verification progress differs from the original fixed-check witnesses')
        evidence = validated_record['evidence']
        self.result_bytes += len(bounded_json(evidence, self.result_limit - self.result_bytes))
        self.completed[gate] = {'result': evidence}
        return attempt, record, validated_record

    def recheck_fixed_read(self, restored):
        if restored is None:
            return
        from ergora.agents.check_operations import read_fixed_check_proof

        attempt, record, validated_record = restored
        source, saved = self.receipt['inputs']['check'], validated_record['evidence']
        wait_seconds = source.get('wait_seconds')
        locator = source
        options = {}
        if wait_seconds is not None:
            locator = {key: value for key, value in source.items() if key != 'wait_seconds'}
            locator.update({key: saved[key] for key in _FIXED_OUTPUT_DIGESTS})
            options['original_wait_seconds'] = wait_seconds
        self.check_fixed_read_cutoff(attempt)
        proof = read_fixed_check_proof(self.state, self.project['id'], locator, self.fixed_review,
            expected_revision=self.project['revision'], deadline=attempt['deadline_monotonic_ns'] / 1_000_000_000,
            stop_requested=self.operation_stop, lock_fd=self.lock_fd, **options)
        self.check_fixed_read_cutoff(attempt)
        if (not isinstance(proof, dict) or proof.keys() != saved.keys() - {'wait_seconds'}
                or bounded_json({**source, **proof}, self.result_limit) != bounded_json(saved, self.result_limit)):
            raise ValueError('Original native proof differs from the saved fixed-check proof')
        record.update(validated_record)

    def route_decision(self, node, source):
        analyzer = node['depends_on'][0]
        artifacts = source.get('artifacts')
        choice = artifacts.get('route') if isinstance(artifacts, dict) else None
        if choice not in self.nodes[analyzer]['route_choices']:
            raise ValueError(f'Original analyzer result lacks an eligible route choice: {analyzer}')
        attempt = next(item for item in self.receipt['leaves'] if item['instance'] == analyzer)
        return _route_record(node, choice, attempt)

    def choose_agent(self, node, record):
        self.check_active()
        if node['path'] == self.pause_before_route and record['selected'] is not None:
            record = self.check_route_checkpoint(record)
            if self.selects_follow_up(record):
                self.follow_up_output = self.fixed_follow_up(record, launch=True)
        self.receipt.setdefault('route_decisions', []).append(record)
        self.save()
        self.check_active()
        return record

    def check_route_checkpoint(self, recommendation):
        self.checkpoint_sha = _checked_checkpoint_sha(self.receipt, recommendation)
        if self.operator_decision is not None:
            assert self.recovery is not None
            _check_operator_decision(self.operator_decision, self.checkpoint_sha, self.recovery['deadline_monotonic_ns'],
                                     self.receipt['timeout'], now_ns=time.monotonic_ns())
            selector = self.nodes[self.pause_before_route]
            return _decided_route(selector, recommendation, self.operator_decision,
                                  fixed_follow_up=self.receipt.get('fixed_follow_up'))

    def publish_route_decision(self, decision):
        self.publish_route_record(_ROUTE_DECISION, decision)

    def publish_route_record(self, name, record):
        raw = agent_sources.encode(record) + b'\n'
        destination = self.directory / name
        staged = self.directory / f'.{name}.pending'
        # The original coordinator lock gives each retry exclusive use of this staging path.
        staged.unlink(missing_ok=True)
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                agent_sources.sync_descriptor(stream.fileno())
            self.check_active()
            os.link(staged, destination)
        finally:
            staged.unlink(missing_ok=True)
        saved = agent_sources.artifact(self.directory, name, len(raw), confirm_durable=True)
        if saved != raw:
            raise agent_sources.ArtifactIdentityError('Published route record differs from its complete packet')

    def accept_route_action(self, checkpoint_sha, action, branch):
        if checkpoint_sha != self.checkpoint_sha:
            raise ValueError('Select the exact original route checkpoint SHA256')
        if self.operator_decision is not None:
            if (self.operator_decision['action'], self.operator_decision.get('branch')) != (action, branch):
                raise ValueError('The original route checkpoint already has a different decision')
            return
        if self.receipt['status'] != _AWAITING_ROUTE:
            raise ValueError('The original graph is not awaiting a route decision')
        self.check_active()
        decision = {'schema_version': 1, 'checkpoint_sha256': checkpoint_sha, 'action': action,
                    'accepted_monotonic_ns': time.monotonic_ns()}
        if action == 'select':
            decision['branch'] = branch
            _decided_route(self.nodes[self.pause_before_route], self.receipt['route_checkpoint']['recommendation'],
                           decision, fixed_follow_up=self.receipt.get('fixed_follow_up'))
        assert self.recovery is not None
        _check_operator_decision(decision, checkpoint_sha, self.recovery['deadline_monotonic_ns'], self.receipt['timeout'])
        self.publish_route_decision(decision)
        self.operator_decision = decision
        self.check_active()

    def selects_follow_up(self, record):
        return ('fixed_follow_up' in self.receipt and record['instance'] == self.pause_before_route
                and record['selected'] == self.receipt['fixed_follow_up']['branch'])

    def fixed_follow_up(self, route, *, launch=False):
        binding = self.receipt['fixed_follow_up']
        manifest = self.directory / _FOLLOW_UP_MANIFEST
        selected = PinnedFixedReview(binding['branch'], manifest, binding['manifest_digest'], binding['inputs'])
        checked = _fixed_follow_up_binding(self.composition, self.pause_before_route, selected,
                                           self.receipt['max_prompt_bytes'])
        if agent_sources.encode(checked) != agent_sources.encode(binding):
            raise ValueError('Fixed review follow-up differs from the original binding')
        self.check_route_checkpoint(self.receipt['route_checkpoint']['recommendation'])
        decision = agent_sources.sha(self.operator_decision)
        if self.operator_decision is None or self.operator_decision['action'] != 'follow-up' or route['operator_decision_sha256'] != decision:
            raise ValueError('Fixed review follow-up requires its original operator decision')
        invocation_record = _follow_up_invocation(
            self.receipt, self.checkpoint_sha, decision, self.result_limit - self.result_bytes)
        child_id = agent_sources.sha(invocation_record)
        child = self.directory / ('follow-up-' + child_id)
        marker = self.directory / _FOLLOW_UP_INVOCATION
        if os.path.lexists(marker):
            observed = agent_sources.packet(self.directory, _FOLLOW_UP_INVOCATION, confirm_durable=True)
            if observed != invocation_record:
                raise ValueError('Saved follow-up invocation differs from the original selected route')
        elif launch and not os.path.lexists(child):
            self.check_active()
            self.publish_route_record(_FOLLOW_UP_INVOCATION, invocation_record)
            self.check_active()
            check = binding['inputs']['check']
            check_operations.register_action_observers()
            action = action_observations.FixedCheckStatus(check['operation_id'], check['job_sha256'])
            status = action_observations.observe(action, self.project, self.state.root, deadline=self.deadline,
                                                 stop_requested=self.stop_signalled)
            if (status['status'] != 'succeeded' or status['cleanup_confirmed'] is not True
                    or status['stop_requested'] is not False
                    or any(status.get(key) != value for key, value in check.items())):
                raise ValueError('Original follow-up fixed check does not support the bound review')
            self.check_active()
            _run_graph(self.state, self.project['id'], manifest, binding['manifest_digest'], binding['inputs'], child,
                       self.receipt['max_prompt_bytes'], self.receipt['timeout'], recoverable=True,
                       follow_up_parent=(self, child_id, invocation_record['result_limit']))
        else:
            raise ValueError('Original follow-up child has no saved invocation')
        return self.read_fixed_follow_up(child, child_id, invocation_record)

    def read_fixed_follow_up(self, child, child_id, invocation_record):
        self.check_active()
        observed, result = _read_fixed_follow_up(self.state, self.project['id'], self.receipt, self.recovery,
                                                  child, child_id, invocation_record)
        self.check_active()
        if result is None:
            if observed['terminal_status'] is not None:
                raise _TerminalFollowUp(observed)
            raise _UnknownFollowUp('Original follow-up attempt has no proven successful outcome')
        return result['document'], result['bytes']

    def route_outputs(self, record):
        outputs: dict[str, dict] = {record['instance']: {'result': {'choice': record['choice']}}}
        if self.selects_follow_up(record):
            if self.follow_up_output is None:
                self.follow_up_output = self.fixed_follow_up(record)
            selected = record['selected']
            output, size = self.follow_up_output
            if size > self.result_limit - self.result_bytes:
                raise ValueError('Original follow-up exceeds the remaining graph result size')
            self.result_bytes += size
            outputs[selected] = {'result': output}
        for branch in record['skipped']:
            outputs[branch] = {'status': 'skipped'}
        return outputs

    def flow_map_task(self, node, original, result):
        path = self.flow_map_producers.get(node['path'])
        if path is None or not isinstance(result, dict) or result.keys() != {path}:
            raise FlowMapBlocked('unverified-producer')
        produced = result[path]
        if not isinstance(produced, dict) or produced != self.completed.get(path):
            raise FlowMapBlocked('unverified-producer')
        attempt = next((row for row in self.receipt['leaves'] if row['instance'] == path), None)
        if attempt is None or attempt['status'] != 'succeeded' or attempt.get('result_sha256') is None:
            raise FlowMapBlocked('unverified-producer')
        producer = {key: attempt[key] for key in ('instance', 'run_id', 'input_digest', 'result_sha256')}
        return self.leaf_inputs.flow_map_task(node['path'], original, produced['result'],
                                              self.leaf_task_hashes.get(path), producer)

    def agent_task(self, node, ports):
        task = ports['task']
        if self.packaging_selection is not None:
            if node['path'] == self.packaging_selection['requester']:
                return packaging.requester_task(task, self.packaging_selection)
            if node['path'] == self.packaging_selection['recipient']:
                route = next(item for item in self.receipt['route_decisions'] if item['instance'] == self.pause_before_route)
                self.packaging_request = packaging.request(self.receipt, route, self.checkpoint_sha, self.recovery, task,
                                                           _recovery_run_id(self.receipt, node['path']))
                return packaging.task(self.packaging_request)
        if 'required_flow_map' in node:
            return self.flow_map_task(node, task, self.frame.opened[node['parent']][node['required_flow_map']])
        return task

    def confirm_packaging_source(self, attempt, observed):
        self.check_active()
        path = attempt['instance']
        result = _recover_agent_result(observed, self.nodes[path], attempt, self.receipt)
        sequence = next(index for index, leaf in enumerate(self.receipt['leaves'], 1) if leaf is attempt)
        _check_reservation(self.directory, self.receipt, sequence, attempt)
        prepared = workflows.inspect_input(self.directory / f'input-{sequence}', material=True)
        if prepared['digest'] != attempt['input_digest']:
            raise agent_sources.ArtifactIdentityError('Packaging graph input differs from its original reservation')
        runs.confirm_original_input(prepared, active=self.check_active)
        runs.confirm_original_result(self.state, observed, active=self.check_active)
        return result['document']

    def accept_packaging_reply(self, attempt, observed):
        self.check_active()
        result = self.confirm_packaging_source(attempt, observed)
        expected = packaging.reply(self.packaging_request, attempt, result)
        marker = self.directory / packaging.REPLY
        if os.path.lexists(marker):
            packaging.verify(self.directory, packaging.REPLY, expected, durable=True)
        else:
            self.publish_route_record(packaging.REPLY, expected)
        self.check_active()
        if expected['status'] == 'rejected':
            raise ValueError('Packaging consultation rejected the original recipient reply: ' + expected['reason'])
        return result

    def record_flow_map_block(self, path, error, *, original=None):
        record = {'instance': path, 'reason': str(error), 'producer': error.producer}
        if original is None:
            self.receipt.setdefault('flow_map_blocks', []).append(record)
        elif original != record:
            raise ValueError(f'Saved FlowMap block differs from its original artifact: {path}')
        self.frame.block(path)

    def recovery_input(self, source, path, task):
        return self.leaf_inputs.reconstruct(source, path, task)

    def recover_leaf(self, node, attempt, prepared, sequence):
        path, run_id = node['path'], attempt.get('run_id')
        if run_id != _recovery_run_id(self.receipt, path) or attempt.get('input_digest') != prepared['digest']:
            raise ValueError(f'Saved Agent reservation differs from its original identity: {path}')
        status = attempt.get('status')
        continuing = path in self.continuing_branches
        if status not in ('attempted', 'succeeded') and not (continuing and status == 'failed'):
            raise ValueError(f'Graph recovery is blocked by the prior {status!r} Agent attempt: {path}')
        remaining = self.result_limit - self.result_bytes
        if remaining <= 0:
            raise ValueError('Original leaves exceed the graph result capacity')
        observed = runs.inspect_run(self.state, self.project['id'], run_id, max_result_bytes=remaining)
        if continuing and observed['run']['status'] == 'failed' and status in ('attempted', 'failed'):
            failure = _original_branch_failure(observed, attempt, node, self.receipt)
            saved_failure_matches = (agent_sources.encode(attempt.get('original_failure')) == agent_sources.encode(failure)
                                     if status == 'failed' else 'original_failure' not in attempt)
            if (failure is None or attempt.get('result_sha256') is not None
                    or not saved_failure_matches):
                raise ValueError(f'Graph recovery requires matching original ordinary failure evidence: {path}')
            self.completed[path] = self.record_branch_failure(attempt, failure)
            return
        if status == 'failed' or 'original_failure' in attempt:
            raise ValueError(f'Saved branch failure differs from the original Agent outcome: {path}')
        if self.block_profile_result(node, attempt, observed, sequence=sequence):
            return
        result = _recover_agent_result(observed, node, attempt, self.receipt)
        flow_map_producer = path in self.flow_map_producer_paths
        agents.validate_result(result['document'], leaf_result_schema(node, flow_map_producer=flow_map_producer),
                                   allow_omitted_response=flow_map_producer)
        self.result_bytes += result['bytes']
        attempt.update(status='succeeded', result_sha256=result['sha256'])
        if path in self.flow_map_producer_paths:
            self.leaf_task_hashes[path] = prepared['request']['task_sha256']
        if self.packaging_selection is not None and path == self.packaging_selection['recipient']:
            self.recovered_packaging_reply = (attempt, observed)
            return
        self.completed[path] = {'result': result['document']}

    def recover(self):
        agent_nodes = {path: node for path, node in self.nodes.items() if node['kind'] == 'agent'}
        selectors = {path: node for path, node in self.nodes.items() if node['kind'] == 'choose-agent'}
        decisions = deque(_observed_attempts(self.receipt, 'route_decisions', selectors))
        leaves = _observed_attempts(self.receipt, 'leaves', agent_nodes, required=True)
        reserved = {item['instance'] for item in leaves}
        names = {entry.name for entry in self.directory.iterdir()}
        checkpoint_saved = 'route_checkpoint' in self.receipt
        if ((((self.receipt['status'] == _AWAITING_ROUTE or _ROUTE_DECISION in names) and not checkpoint_saved))
                or (checkpoint_saved and self.pause_before_route is None)):
            raise ValueError('Saved graph progress is missing original route checkpoint authority')
        if checkpoint_saved and self.receipt['status'] == 'incomplete' and _ROUTE_DECISION not in names:
            raise ValueError('Saved graph progress is missing the original operator decision')
        if _ROUTE_DECISION in names:
            self.operator_decision = agent_sources.packet(self.directory, _ROUTE_DECISION, confirm_durable=True)
            if not isinstance(self.operator_decision, dict):
                raise ValueError('Saved operator decision is invalid')
        self.check_reservations(names, leaves)
        expected_slots = {f'input-{index}' for index in range(1, len(leaves) + 1)}
        next_slot = f'input-{len(leaves) + 1}'
        slots = {name for name in names if name.startswith('input-')}
        if slots not in (expected_slots, expected_slots | {next_slot}):
            raise ValueError('Saved graph input slots differ from the original reservations')
        original_blocks = _flow_map_blocks(self.receipt, self.nodes)

        def advance_progress():
            while True:
                self.check_active()
                self.frame.progress(self.plan)
                if decisions:
                    record = decisions[0]
                    selector = selectors[record['instance']]
                    if self.frame.reachable(selector):
                        source = self.frame.bind(selector)['source']
                        expected = self.route_decision(selector, source)
                        authority = 'analyzer result'
                        if selector['path'] == self.pause_before_route and expected['selected'] is not None:
                            expected = self.check_route_checkpoint(expected)
                            if self.operator_decision is None:
                                raise ValueError('Saved route depends on a missing original operator decision')
                            authority = 'operator decision'
                        if agent_sources.encode(record) != agent_sources.encode(expected):
                            raise ValueError(f'Saved route decision differs from its original {authority}: {selector["path"]}')
                        decisions.popleft()
                        self.completed.update(self.route_outputs(expected))
                        continue
                if not self.has_flow_map_gate:
                    return
                for gated in self.nodes.values():
                    if 'required_flow_map' not in gated or not self.frame.reachable(gated):
                        continue
                    path = gated['path']
                    try:
                        self.agent_task(gated, self.frame.bind(gated))
                    except FlowMapBlocked as error:
                        self.record_flow_map_block(path, error, original=original_blocks.pop(path, None))
                        break
                    if path in original_blocks:
                        raise ValueError(f'Saved FlowMap block has no matching original artifact failure: {path}')
                else:
                    return

        def task_at(path):
            advance_progress()
            node = self.nodes.get(path)
            if node is None or node['kind'] != 'agent' or not self.frame.reachable(node):
                raise ValueError(f'Saved graph input is unreachable through its original dependencies: {path}')
            task = self.agent_task(node, self.frame.bind(node))
            if self.packaging_selection is not None and path == self.packaging_selection['recipient']:
                packaging.verify(self.directory, packaging.REQUEST, self.packaging_request, durable=True)
            return task

        for sequence, attempt in enumerate(leaves, 1):
            path = attempt['instance']
            prepared = self.recovery_input(self.directory / f'input-{sequence}', path, task_at(path))
            self.recover_leaf(agent_nodes[path], attempt, prepared, sequence)
        advance_progress()
        if original_blocks:
            raise ValueError('Saved FlowMap block is unreachable from its original producer')
        if decisions:
            raise ValueError(f'Saved route decision is unreachable through its original dependencies: {decisions[0]["instance"]}')
        if checkpoint_saved and self.checkpoint_sha is None:
            selector = self.nodes.get(self.pause_before_route)
            if selector is None or not self.frame.reachable(selector):
                raise ValueError('Saved route checkpoint is unreachable through its original dependencies')
            source = self.frame.bind(selector)['source']
            self.check_route_checkpoint(self.route_decision(selector, source))
        for path in agent_nodes.keys() - reserved:
            self.check_active()
            if agent_sources.run_id_exists(self.state, _recovery_run_id(self.receipt, path)):
                raise ValueError(f'An Agent run ID is already recorded outside the graph reservations: {path}')
        if next_slot in slots:
            source = self.directory / next_slot
            path = workflows.inspect_input(source)['request']['instance']
            prepared = self.recovery_input(source, path, task_at(path))
            self.unreserved = (path, prepared['digest'])
        if packaging.REPLY in names and self.recovered_packaging_reply is None:
            raise ValueError('Saved packaging reply has no verified original recipient attempt')

    def reserve_tool(self, node):
        path = node['path']
        binding = self.receipt['tool_bindings'][path]
        tool = workflow_tools.resolve(node['capability'])
        if self.deadline - time.monotonic() < 1:
            raise TimeoutError('Workflow budget exhausted before tool dispatch')
        record = {'instance': path, **binding, 'operation_id': uuid.uuid4().hex, 'status': 'attempted'}
        identity = workflow_tools.operation_identity(
            self.project['id'], self.project['revision'], binding['intent'], record['operation_id'],
        )
        def invoke():
            window = self.deadline, self.deadline - time.monotonic()
            try:
                return tool.invoke(self.state, identity, window, self.stop_signalled)
            except RuntimeError as error:
                raise ValueError(str(error)) from error

        ticket = kernel.Ticket(path, ((tool, record), invoke))
        self.receipt.setdefault('tool_runs', []).append(record)
        try:
            self.save()
            return ticket
        except BaseException:
            # The core cannot submit a reservation whose publication never returned.
            record['status'] = 'not_dispatched'
            raise

    def complete_tool(self, node, tool, record, terminal, *, draining=False):
        def record_terminal(value):
            record['status'] = value['status']
            self.save()
            self.check_active()

        if draining:
            record['status'] = terminal['status']
            self.save()
            return
        result = tool.finish(self.state, terminal, record_terminal)
        self.check_active()
        record['result_sha256'] = agent_sources.sha(result)
        self.completed[node['path']] = {'result': result}

    def reconcile_tool(self, node, tool, attempt):
        identity = workflow_tools.operation_identity(self.project['id'], self.project['revision'],
                                                     attempt['intent'], attempt['operation_id'])
        port = workflow_tools.root_input_port(node, self.nodes, 'request')
        request = self.receipt['inputs'][port]
        attempt['status'] = 'unknown'
        observed = (tool.reconcile(self.state, identity, request, cancel=True) if tool.reconcile is not None
                    else tool.observe(self.state, identity, request))
        if observed['native_status'] in tool.terminal_statuses:
            attempt['status'] = observed['native_status']

    def reconcile_unsettled_jobs(self):
        for attempt in self.receipt.get('tool_runs', []):
            tool = workflow_tools.resolve(attempt['capability'])
            if attempt['status'] == 'attempted' and tool.reconcile is not None:
                try:
                    self.reconcile_tool(self.nodes[attempt['instance']], tool, attempt)
                except (OSError, ValueError, StateError):
                    # Keep the original failure and an unknown status if native proof is unavailable.
                    attempt['status'] = 'unknown'

    def reserve_node(self, ready):
        node, ports = ready[0]
        path, kind = node['path'], node['kind']
        if kind == 'agent':
            try:
                task = self.agent_task(node, ports)
            except FlowMapBlocked as error:
                self.record_flow_map_block(path, error)
                self.save()
                return kernel.Reservation(effects=kernel.NodeEffects(blocked=[path]))
            ticket = self.reserve_leaf(node, task)
            self.frame.preferred_agent = None
        elif kind == 'tool':
            ticket = self.reserve_tool(node)
        elif kind in _VERIFICATION_NODES:
            record, attempt = self.prepare_verification(path, ports['source'])
            read = partial(self.read_verification, kind, ports['source'], attempt)
            ticket = kernel.Ticket(path, ((record, attempt), read))
        elif kind == 'choose-agent':
            ticket = kernel.Ticket(path, (None, partial(self.route_decision, node, ports['source'])))
        else:
            raise ValueError(f'Unsupported standalone workflow node: {path}')
        return kernel.Reservation([ticket])

    def settle_node(self, ticket, outcome):
        path = ticket.path
        node = self.nodes[path]
        kind = node['kind']
        record, _ = ticket.payload
        if not outcome.sent:
            if kind == 'agent':
                record['status'] = 'not_dispatched'
            elif kind == 'tool':
                record[1]['status'] = 'not_dispatched'
            elif kind in _VERIFICATION_NODES:
                record[0]['status'] = 'cancelled'
            return kernel.NodeEffects()
        if kind == 'choose-agent':
            if outcome.draining:
                return kernel.NodeEffects()
            recommendation = outcome.result()
            if path == self.pause_before_route and recommendation['selected'] is not None and self.operator_decision is None:
                self.route_checkpoint = _route_checkpoint_record(self.receipt, recommendation)
                return kernel.NodeEffects(waiting=[path])
            return kernel.NodeEffects(self.route_outputs(self.choose_agent(node, recommendation)))
        if kind == 'agent':
            try:
                output = self.finish_leaf(outcome, record)
            finally:
                if outcome.draining and record['status'] == 'attempted':
                    record['status'] = 'unknown'
        elif kind == 'tool':
            tool, attempt = record
            try:
                terminal = outcome.result()
            except kernel.SubmissionUncertain:
                self.reconcile_tool(node, tool, attempt)
            else:
                self.complete_tool(node, tool, attempt, terminal, draining=outcome.draining)
            output = self.completed.get(path, {})
        else:
            read, attempt = record
            output = self.finish_verification(read, attempt, outcome.result,
                graph_expired=isinstance(outcome.cause, TimeoutError) and time.monotonic() >= self.deadline,
                completed_before_fence=outcome.completed_before_fence)
        self.save()
        return kernel.NodeEffects({path: output})

    def workflow(self):
        if self.recovered_packaging_reply is not None:
            attempt, observed = self.recovered_packaging_reply
            result = self.accept_packaging_reply(attempt, observed)
            self.completed[attempt['instance']] = {'result': result}
        if self.unreserved:
            self.frame.preferred_agent = self.unreserved[0]

        def control():
            if self.check_before_send:
                self.check_before_send = False
                self.check_leaf_admission()
            self.check_active()
            return kernel.RoundControl()

        def dispatch(ticket, stop_requested):
            return ticket.payload[1]()

        result = kernel.run_round(self.plan, self.frame, reserve=self.reserve_node,
                                  dispatch=dispatch, settle=self.settle_node, control=control)
        if result.status == 'paused':
            self.receipt['route_checkpoint'] = self.route_checkpoint
            return None
        if result.status == 'failed' and self.blocked and not self.branch_failures:
            lost_profile = next((leaf['instance'] for leaf in self.receipt['leaves'] if 'profile_result_block' in leaf), None)
            if lost_profile:
                raise ValueError(f'Workflow leaf {lost_profile} cannot supply its original result')
            raise ValueError('Required training FlowMap evidence blocked a dependent Agent')
        if result.status != 'complete':
            raise ValueError(result.reason)
        if self.branch_failures:
            self.unavailable_outputs = _unavailable_root_outputs(self.nodes['root'], _branch_blocks(self.nodes, self.branch_failures))
        return result.outputs


def _apply_leaf_binding_options(receipt, path, options):
    leaf_spec = (receipt.get('leaf_bindings') or {}).get(path)
    if leaf_spec is None:
        return
    options['binding_override'] = leaf_spec['binding']
    options['reason'] = leaf_spec['reason']
    if leaf_spec.get('allow_provider_switch'):
        options['allow_provider_switch'] = True


@dataclass(frozen=True)
class RoundOptions:
    """Operator selections for a single execution route, before publishing run state."""

    route: str
    max_prompt_bytes: int
    mode: str = "text-only"
    timeout: int = 300
    max_concurrency: int | None = None
    manifest_digest: str | None = None
    recoverable: bool = False
    pause_before_route: str | None = None
    codex_config: Path | None = None
    packaging_consultation: bool = False
    fixed_follow_up: PinnedFixedReview | None = None
    allowed_tools: tuple[str, ...] = ()
    review_packet: dict | None = None
    leaf_routes: dict = field(default_factory=dict)
    modes: dict = field(default_factory=dict)
    resolved_timeouts: dict = field(default_factory=dict)
    mode_paths: frozenset[str] = frozenset()
    report_effort: bool = False
    fixtures: dict = field(default_factory=dict)

    backend_overrides: object = None
    use_project_bindings: bool = False
    routing_profile: str | None = None
    allow_provider_switch: bool = False
    backend_reason: str | None = None


def _validate_graph_overrides(overrides, leaves):
    if overrides is None:
        return {}
    if not isinstance(overrides, dict):
        raise ValueError('Graph backend overrides must be a JSON object')
    for key, value in overrides.items():
        valid_role = isinstance(key, str) and key.startswith('role:') and key[5:] in components.ROLE_CAPABILITIES
        if key != '*' and key not in leaves and not valid_role:
            raise ValueError(f'Unknown workflow graph override selector: {key!r}')
        if not isinstance(value, dict) or not isinstance(value.get('tool'), str):
            raise ValueError(f'Invalid backend binding override for {key!r}')
        if 'mode' in value:
            contracts.validate(value['mode'], _GRAPH_MODES, 'Leaf execution mode')
        backends.supported_modes(value['tool'])
    return overrides


def _select_graph_leaf_binding(project, leaf, overrides, routing: RoundOptions):
    path = leaf['path']
    role_key = f"role:{leaf['role']}"
    if path in overrides:
        return dict(overrides[path]), f'leaf-override:{path}'
    if role_key in overrides:
        return dict(overrides[role_key]), f"role-override:{leaf['role']}"
    if '*' in overrides:
        return dict(overrides['*']), 'graph-override:*'
    route = routing.leaf_routes.get(path, {})
    return model_routing.resolve_leaf_binding(project, leaf, model_routing.LeafBindingRequest(
        backend=route.get("backend"), model=route.get("model"), effort=route.get("effort"),
        use_project_bindings=route.get("use_project_bindings", routing.use_project_bindings),
        routing_profile=route.get("routing_profile", routing.routing_profile)))


def _resolve_graph_leaf_bindings(composition, project, routing: RoundOptions):
    leaves = {item['path']: item for item in composition['instances'] if item['kind'] == 'agent'}
    overrides = _validate_graph_overrides(routing.backend_overrides, leaves)
    if not (overrides or routing.use_project_bindings or routing.routing_profile or routing.allow_provider_switch):
        return None
    if routing.use_project_bindings and routing.routing_profile is not None:
        raise ValueError('Choose either use_project_bindings or routing_profile for a workflow graph')
    reason = routing.backend_reason.strip() if isinstance(routing.backend_reason, str) else ''
    if routing.allow_provider_switch and not reason:
        raise ValueError('Provider switch requires an explicit non-empty backend reason')
    resolved = {}
    for path, leaf in leaves.items():
        binding, source = _select_graph_leaf_binding(project, leaf, overrides, routing)
        mode = binding.pop('mode', None)
        resolved[path] = {
            **({'mode': mode} if mode is not None else {}),
            'binding': binding,
            'reason': reason or source,
            'allow_provider_switch': bool(routing.allow_provider_switch),
        }
    return resolved


def _graph_inputs(composition, inputs, max_prompt_bytes, *, recoverable=False, leaf_bindings=None, mode='text-only'):
    contracts.validate(mode, _GRAPH_MODES, 'Standalone graph mode')
    bundles.check_document_tree(inputs, 'Workflow inputs')
    if not isinstance(inputs, dict) or inputs.keys() != composition['instances'][0]['inputs'].keys():
        raise RouteBlocked(composition['instances'][0]['path'], 'Workflow inputs must supply exactly the declared root ports')
    encoded_inputs = bounded_json(inputs, max_prompt_bytes)
    if 'completion' in composition['instances'][0]:
        unsupported = next((node for node in composition['instances']
                            if node['kind'] not in ('agent', 'workflow', 'join') or 'required_flow_map' in node), None)
        if unsupported is not None:
            raise RouteBlocked(unsupported['path'],
                               'Workflow completion policies require a static Agent, Workflow and all-join graph')
    if recoverable:
        allowed = {'agent', 'workflow', 'join', 'choose-agent', 'verify-fixed-check'}
        unsupported = next((node for node in composition['instances'] if node['kind'] not in allowed), None)
        if unsupported is not None:
            raise RouteBlocked(unsupported['path'],
                'Recoverable graphs support only Agent, Workflow, all-join, choose-agent and the fixed-check review gate')
        if any(node['kind'] == 'verify-fixed-check' for node in composition['instances']):
            fixed_check_review(composition)
    if _uses_workspace(leaf_bindings, mode):
        fixed_check = next((node for node in composition['instances'] if node['kind'] == 'verify-fixed-check'), None)
        if fixed_check is not None:
            raise RouteBlocked(fixed_check['path'], 'Fixed-check review graphs require text-only mode')
    for leaf in (item for item in composition['instances'] if item['kind'] == 'agent'):
        if any(leaf['permissions'][name] for name in ('write', 'shell', 'network')):
            raise RouteBlocked(leaf['path'], 'Standalone workflow requires a read-only leaf')
        try:
            effective_mode = _leaf_mode(leaf['path'], leaf_bindings, mode)
            runs.check_restricted_permissions(leaf['permissions'], effective_mode)
        except ValueError as error:
            raise RouteBlocked(leaf['path'], str(error)) from error
        tool = _expected_leaf_binding(leaf, leaf_bindings)['tool']
        if not backends.supports_mode(tool, effective_mode):
            raise RouteBlocked(leaf['path'], f'Standalone workflow requires {effective_mode} support: {tool}')
    return encoded_inputs


def graph_options(max_prompt_bytes, timeout, *, recoverable, codex_config):
    contracts.validate(timeout, {'type': 'integer', 'minimum': 1, 'maximum': 3600}, 'Workflow timeout')
    contracts.validate(max_prompt_bytes, contracts.COMPOSITION_INPUT['properties']['max_prompt_bytes'], 'Input byte limit')
    if recoverable and codex_config is not None:
        raise ValueError('Recoverable graphs do not support an explicit Codex configuration')


def _preflight_leaves(leaf_inputs, inputs, codex_config, context=None, *, mode='text-only'):
    selected_packaging, leaf_bindings = context if isinstance(context, tuple) else (context, None)
    nodes = {node['path']: node for node in leaf_inputs.composition['instances']}
    branches = [path for node in nodes.values() if node['kind'] == 'choose-agent' for path in node['branches']]
    for path, leaf in nodes.items():
        if leaf['kind'] != 'agent' or any(path == branch or path.startswith(branch + '/') for branch in branches):
            continue
        try:
            spec = leaf_bindings.get(path) if leaf_bindings else None
            port = workflow_tools.root_input_port(leaf, nodes, 'task')
            prompt_bytes = None
            if port is not None:
                task = inputs[port]
                if selected_packaging is not None and path == selected_packaging['requester']:
                    task = packaging.requester_task(task, selected_packaging)
                request, _ = leaf_inputs.compile(path, bounded_json(task, leaf_inputs.limit))
                prompt_bytes = request['prompt_bytes']
            runs.preflight_graph_leaf(
                leaf, codex_config,
                mode=_leaf_mode(path, leaf_bindings, mode),
                binding=spec['binding'] if spec else None,
                allow_provider_switch=bool(spec.get('allow_provider_switch')) if spec else False,
                prompt_bytes=prompt_bytes,
            )
        except (OSError, ValueError) as error:
            raise RouteBlocked(path, str(error)) from error


def _check_consultation_mode(packaging_consultation, fixed_follow_up, mode):
    if type(packaging_consultation) is not bool:
        raise ValueError('packaging_consultation must be a boolean')
    if packaging_consultation and fixed_follow_up is not None:
        raise ValueError('Select either the packaging consultation or a pinned fixed review')
    if mode == 'readonly-tools' and (packaging_consultation or fixed_follow_up is not None):
        raise ValueError('Packaging consultation and pinned fixed reviews require text-only mode')


def preflight_graph(composition, inputs, max_prompt_bytes, *, manifest_digest=None, recoverable=False,
                    pause_before_route=None, codex_config=None, packaging_consultation=False, fixed_follow_up=None,
                    leaf_bindings=None, mode='text-only'):
    """Validate the same selected graph and declared port values before reserving a run."""
    if pause_before_route is not None:
        _check_route_pause(composition, pause_before_route, recoverable)
    encoded = _graph_inputs(composition, inputs, max_prompt_bytes, recoverable=recoverable, leaf_bindings=leaf_bindings,
                            mode=mode)
    _check_consultation_mode(packaging_consultation, fixed_follow_up, 'readonly-tools' if _uses_workspace(leaf_bindings, mode) else mode)
    selected_packaging = packaging.binding(composition, inputs, pause_before_route) if packaging_consultation else None
    _verify_sources(composition, inputs)
    fixed = None
    if any(node['kind'] == 'verify-fixed-check' for node in composition['instances']):
        fixed = _fixed_review_context(composition, json.loads(encoded), manifest_digest)
    options: dict = {'render_policy': workflows.RENDER_POLICY_V3}
    leaf_inputs = GraphLeafInputs(composition, max_prompt_bytes, options['render_policy'])
    _preflight_leaves(leaf_inputs, inputs, codex_config, (selected_packaging, leaf_bindings), mode=mode)
    if leaf_bindings is not None:
        options['leaf_bindings'] = leaf_bindings
    # The implicit default keeps the original text-only recovery digest and run IDs.
    if mode != 'text-only':
        options['mode'] = mode
    if selected_packaging is not None:
        options['packaging_consultation'] = selected_packaging
    if fixed_follow_up is not None:
        if pause_before_route is None:
            raise ValueError('A fixed review follow-up requires its original supervisor checkpoint')
        try:
            options['fixed_follow_up'] = _fixed_follow_up_binding(
                composition, pause_before_route, fixed_follow_up, max_prompt_bytes, preflight=True)
        except RouteBlocked:
            raise
        except (OSError, ValueError) as error:
            raise RouteBlocked(pause_before_route, str(error)) from error
    return encoded, fixed, options


def effective_leaf_model(binding, codex_config, mode):
    """Resolve a model delegated to an explicit inference config at the native selection boundary."""
    if binding.get("model") or binding["tool"] != "codex" or codex_config is None:
        return binding.get("model")
    adapter = backends.for_binding(binding, {"codex": {"config": codex_config}})
    return (adapter.inference_routing(mode) or {}).get("effective_model")


def _autopilot_bindings(project, leaves, options):
    selections = []
    for leaf in leaves:
        path = leaf["path"]
        if leaf["kind"] != "agent":
            continue
        if path not in options.leaf_routes and any(leaf["permissions"][key] for key in ("write", "shell", "network")):
            continue
        role = leaf["role"]
        mode = options.modes.get(path, options.mode)
        route = options.leaf_routes.get(path, {"codex_config": options.codex_config,
                                               "allow_provider_switch": options.allow_provider_switch, "effort": None})
        try:
            binding, source = _select_graph_leaf_binding(project, leaf, {}, options)
            if not backends.supports_mode(binding["tool"], mode):
                raise ValueError(f"{binding['tool']} does not support {mode} composition calls")
        except ValueError as error:
            raise ValueError(f"Autopilot leaf {path} (role={role}) cannot use {mode}: {error}") from error
        selections.append((leaf, route, binding, source, mode))

    # Check every mode before local runtime prerequisites can hide an incompatible downstream leaf.
    admitted, pins = [], {}
    for leaf, route, binding, source, mode in selections:
        path, tool = leaf["path"], binding["tool"]
        try:
            if model := effective_leaf_model(binding, route["codex_config"], mode):
                binding = {**binding, "model": model}
            runs.preflight_graph_leaf(
                leaf, route["codex_config"], binding=binding,
                allow_provider_switch=route["allow_provider_switch"], mode=mode,
            )
        except (OSError, ValueError) as error:
            raise ValueError(f"Autopilot leaf {path} (role={leaf['role']}) cannot use {tool} in {mode}: {error}") from error
        row: dict = {"path": path, "tool": tool, "source": source, "mode": mode}
        if options.report_effort:
            spec = components.tool_effort_spec(tool)
            row.update(requested_effort=route["effort"], effective_effort=binding.get(spec[0]) if spec else None)
        if options.mode_paths:
            row["mode_source"] = "routing.node_overrides" if path in options.mode_paths else "mode"
        if "model" in binding:
            row["model"] = binding["model"]
        admitted.append(row)
        pins[path] = {"binding": binding, "mode": mode}
    return admitted, pins


def _check_replay_ports(nodes, inputs, fixtures):
    from ergora.agents.workflow_tools import root_input_port
    from ergora.storage.assets import canonical_sha256

    by_path = {n["path"]: n for n in nodes}
    if not isinstance(inputs, dict) or set(inputs) != set(by_path["root"]["inputs"]):
        raise ValueError("Replay inputs differ from the complete workflow ports")
    shell_scopes = set()
    if fixtures.keys() != {node["path"] for node in nodes if node["kind"] == "tool"}:
        raise ValueError("Replay fixtures differ from the frozen workflow tools")
    for path, fixture in fixtures.items():
        node = by_path[path]
        port = root_input_port(node, by_path, "request")
        if port not in inputs or canonical_sha256(inputs[port]) != fixture["request_sha256"]:
            raise ValueError(f"Replay inputs differ from the original tool request at {path}")
        while node:
            shell_scopes.add(node["path"])
            node = by_path.get(node["parent"])
    for node in nodes:
        permissions = node["permissions"]
        scope = node["parent"] if node["kind"] == "join" else node["path"]
        if (node["kind"] not in {"agent", "workflow", "join", "tool"} or node.get("required_flow_map")
                or permissions["write"] or permissions["network"] or (permissions["shell"] and scope not in shell_scopes)):
            raise ValueError("This graph requires capabilities outside data-only replay")


@dataclass(frozen=True)
class BoundRoundOptions:
    bindings: list[dict]
    concurrency: int
    tool_bindings: dict = field(default_factory=dict)
    workspace: dict | None = None
    resolved_timeouts: dict = field(default_factory=dict)
    encoded_inputs: bytes = b""
    fixed_review: dict | None = None
    receipt_options: dict = field(default_factory=dict)
    leaf_bindings: dict = field(default_factory=dict)


def _round_concurrency(composition, requested=None):
    cap = min(composition["grant"]["limits"]["concurrency"], composition["instances"][0]["limits"]["concurrency"])
    if requested is None:
        return cap
    if type(requested) is not int or requested < 1:
        raise ValueError("Graph concurrency must be positive")
    return min(requested, cap)


def bind_round_options(composition, inputs, options: RoundOptions, *, native: tuple[State, dict] | None = None,
                       selected_paths=None) -> BoundRoundOptions:
    """Resolve effective leaf policy and capabilities against the selected immutable composition."""
    nodes = composition["instances"]
    leaves = [node for node in nodes if selected_paths is None or node["path"] in selected_paths]
    cap = _round_concurrency(composition, options.max_concurrency)
    if options.route == "replay":
        _check_replay_ports(nodes, inputs, options.fixtures)
        return BoundRoundOptions([{"instance": node["path"], "mode": "text-only"}
                                  for node in leaves if node["kind"] == "agent"], cap, options.fixtures)
    if native is None:
        raise ValueError("Native round admission requires the selected state and project")
    state, project = native
    if options.route == "autopilot":
        if nodes[0].get("completion", {}).get("continue_after_failure"):
            raise ValueError("Autopilot cannot honor continue_after_failure; run via `ergora workflow run`")
        tools = workflow_tools.admit_tools(state, project, composition, inputs, options.allowed_tools,
                                          review_packet=options.review_packet, include_request=True)
        routes, pins = _autopilot_bindings(project, leaves, options)
        workspace = runs.readonly_tools_workspace(project) if (
            "readonly-tools" in options.modes.values() or any(row["mode"] == "readonly-tools" for row in routes)) else None
        return BoundRoundOptions(routes, cap, tools, workspace, options.resolved_timeouts, leaf_bindings=pins)
    if options.route != "standalone":
        raise ValueError(f"Unknown round execution route: {options.route}")
    graph_options(options.max_prompt_bytes, options.timeout, recoverable=options.recoverable, codex_config=options.codex_config)
    bindings = _resolve_graph_leaf_bindings(composition, project, options)
    encoded, fixed, receipt = preflight_graph(composition, inputs, options.max_prompt_bytes,
        manifest_digest=options.manifest_digest, recoverable=options.recoverable, pause_before_route=options.pause_before_route,
        codex_config=options.codex_config, packaging_consultation=options.packaging_consultation,
        fixed_follow_up=options.fixed_follow_up, leaf_bindings=bindings, mode=options.mode)
    workspace = runs.readonly_tools_workspace(project) if _uses_workspace(bindings, options.mode) else None
    tools = workflow_tools.admit_tools(state, project, composition, inputs, options.allowed_tools)
    rows = [{"instance": node["path"], "role": node["role"], "mode": _leaf_mode(node["path"], bindings, options.mode),
             **{k: v for k, v in _expected_leaf_binding(node, bindings).items()
                if k in ("tool", "model", "effort", "reasoning_effort")}} for node in leaves if node["kind"] == "agent"]
    return BoundRoundOptions(rows, cap, tools, workspace, encoded_inputs=encoded, fixed_review=fixed, receipt_options=receipt)


def _execute_graph(run):
    receipt = run.receipt
    try:
        outputs = run.workflow()
        if outputs is not None:
            bounded_json(outputs, run.result_limit)
        run.check_active()
        if outputs is None:
            receipt['status'] = _AWAITING_ROUTE
        else:
            receipt.update(status='succeeded', outputs=outputs)
            if run.unavailable_outputs:
                receipt['unavailable_outputs'] = run.unavailable_outputs
    except InterruptedError as error:
        receipt.update(status='cancelled' if run.stop_signalled() else 'failed', error=str(error))
    except TimeoutError as error:
        receipt.update(status='timed_out', error=str(error))
    except KeyboardInterrupt:
        run.fence_stop()
        receipt.update(status='cancelled', error='Workflow interrupted')
    except _UnknownFollowUp:
        raise
    except _TerminalFollowUp as error:
        if error.status == 'cancelled':
            run.fence_stop()
        receipt.update(status=error.status, error=str(error))
    except (OSError, ValueError, RecursionError, StateError) as error:
        receipt.update(status='failed', error=str(error))
    if receipt['status'] in ('cancelled', 'failed', 'timed_out'):
        run.reconcile_unsettled_jobs()
    run.save()
    return receipt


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
            or recovery['authority_sha256'] != _graph_authority_sha(receipt)
            or receipt.get('recovery_sha256') != agent_sources.sha(recovery)):
        raise agent_sources.ArtifactIdentityError(detail)


def _check_recovery_result_limit(recovery):
    limit = recovery['result_limit']
    if type(limit) is not int or not 1 <= limit <= RESULT_LIMIT:
        raise ValueError('Saved graph result capacity is unsupported')


def run_graph(state: State, project_id: str, manifest: Path, manifest_digest: str, inputs: dict, directory: Path,
              max_prompt_bytes: int, timeout: int, *, codex_config: Path | None = None, stop_requested=None,
              recoverable=False, pause_before_route: str | None = None, fixed_follow_up: PinnedFixedReview | None = None,
              packaging_consultation=False, backend_overrides: dict | None = None,
              use_project_bindings: bool = False, routing_profile: str | None = None,
              allow_provider_switch: bool = False, backend_reason: str | None = None, allowed_tools=(),
              mode: str = 'text-only') -> dict:
    """Run a bounded, dependency-ready read-only graph with no resubmission through this entry."""
    return _run_graph(state, project_id, manifest, manifest_digest, inputs, directory, max_prompt_bytes, timeout,
                      codex_config=codex_config, stop_requested=stop_requested, recoverable=recoverable,
                      pause_before_route=pause_before_route, fixed_follow_up=fixed_follow_up,
                      packaging_consultation=packaging_consultation, backend_overrides=backend_overrides,
                      use_project_bindings=use_project_bindings, routing_profile=routing_profile,
                      allow_provider_switch=allow_provider_switch, backend_reason=backend_reason,
                      allowed_tools=allowed_tools, mode=mode)


def _run_graph(state, project_id, manifest, manifest_digest, inputs, directory, max_prompt_bytes, timeout, *,
               codex_config=None, stop_requested=None, recoverable=False, pause_before_route=None,
               fixed_follow_up=None, follow_up_parent=None, packaging_consultation=False,
               backend_overrides=None, use_project_bindings=False, routing_profile=None,
               allow_provider_switch=False, backend_reason=None, allowed_tools=(), mode='text-only'):
    graph_options(max_prompt_bytes, timeout, recoverable=recoverable, codex_config=codex_config)
    deadline = time.monotonic() + timeout
    recovery = None
    if recoverable:
        if follow_up_parent is None:
            deadline_ns = time.monotonic_ns() + timeout * 1_000_000_000
            recovery = {'schema_version': 2, 'clock': budget_clock.authorize(timeout), 'deadline_monotonic_ns': deadline_ns,
                        'result_limit': RESULT_LIMIT}
        else:
            parent, _, child_limit = follow_up_parent
            parent.check_active()
            recovery = {'schema_version': 2, 'clock': parent.recovery['clock'],
                        'deadline_monotonic_ns': parent.recovery['deadline_monotonic_ns'], 'result_limit': child_limit}
            _check_recovery_result_limit(recovery)

            def _follow_up_stop():
                return os.path.lexists(parent.directory / 'stop.json') or parent.stop_signalled()

            stop_requested = _follow_up_stop
        deadline = _graph_deadline(recovery, timeout)
    project = state.project(project_id)
    if follow_up_parent is not None and project['revision'] != follow_up_parent[0].project['revision']:
        raise ValueError('Project changed before original follow-up admission')
    checked = workflows.inspect_manifest(manifest, material=True)
    if checked['digest'] != manifest_digest:
        raise ValueError('Workflow manifest differs from the explicitly selected digest')
    composition = checked['composition']
    bound = bind_round_options(composition, inputs, RoundOptions("standalone", max_prompt_bytes, mode=mode,
        timeout=timeout, manifest_digest=manifest_digest, recoverable=recoverable, pause_before_route=pause_before_route,
        codex_config=codex_config, packaging_consultation=packaging_consultation, fixed_follow_up=fixed_follow_up,
        backend_overrides=backend_overrides, use_project_bindings=use_project_bindings, routing_profile=routing_profile,
        allow_provider_switch=allow_provider_switch, backend_reason=backend_reason, allowed_tools=tuple(allowed_tools or ())),
        native=(state, project))
    encoded_inputs, fixed_review, options = bound.encoded_inputs, bound.fixed_review, bound.receipt_options
    if bound.workspace is not None:
        options['workspace'] = bound.workspace
    if fixed_review is not None:
        inputs = json.loads(encoded_inputs)
    directory = directory.expanduser().absolute()
    manifest = Path(checked['path'])
    if directory.exists() or directory.is_symlink():
        raise ValueError('Choose a new workflow directory; the original run is retained')
    assets = [agents.library(state.root).store, workflows.library(state.root).store, manifest]
    if any(directory.resolve().is_relative_to(path.resolve()) for path in assets):
        raise ValueError('Workflow execution directory cannot be inside immutable source assets')
    receipt = {'schema_version': 1, 'kind': 'standalone-workflow-run', 'status': 'incomplete',
               'project': project_id, 'project_revision': project['revision'], 'root': composition['root'],
               'manifest_digest': manifest_digest, 'inputs': inputs, 'timeout': timeout,
               'max_prompt_bytes': max_prompt_bytes, 'leaves': [], 'formal_execution_authorized': False}
    if pause_before_route is not None:
        receipt['pause_before_route'] = pause_before_route
    receipt.update(options)
    if bound.tool_bindings:
        receipt['tool_bindings'] = bound.tool_bindings
    if follow_up_parent is not None:
        receipt['follow_up_parent'] = follow_up_parent[1]
    if recovery is not None:
        directory = directory.resolve()
        receipt['inputs'] = inputs = json.loads(encoded_inputs)
        recovery.update(directory=str(directory), state_home=str(state.root.resolve()),
                        authority_sha256=_graph_authority_sha(receipt))
    directory.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as owner:
        lock_fd = None
        with tempfile.TemporaryDirectory(prefix='.workflow-run-', dir=directory.parent) as temporary:
            staged = Path(temporary)/'run'
            staged.mkdir(mode=0o700)
            if recovery is not None:
                lock = _enter_owner(owner, staged / '.owner.lock')
                lock_fd = lock.fileno()
                recovery['owner_identity'] = _owner_identity(os.fstat(lock_fd))
                receipt['recovery_sha256'] = agent_sources.sha(recovery)
                _write_recovery_record(staged, 'recovery.json', recovery)
            shutil.copytree(manifest, staged/'manifest', symlinks=True, copy_function=workflows.copy_input_member)
            fsync_tree(staged / 'manifest')
            if workflows.inspect_manifest(staged/'manifest')['digest'] != manifest_digest:
                raise ValueError('Workflow manifest changed while freezing the run')
            if fixed_follow_up is not None:
                target = staged / _FOLLOW_UP_MANIFEST
                shutil.copytree(fixed_follow_up.manifest, target, symlinks=True, copy_function=workflows.copy_input_member)
                if workflows.inspect_manifest(target)['digest'] != fixed_follow_up.manifest_digest:
                    raise ValueError('Fixed review follow-up manifest changed while freezing the run')
            run = _GraphRun(state, project, composition, staged, receipt, deadline, codex_config, stop_requested,
                            fixed_review, recovery=recovery, lock_fd=lock_fd)
            run.check_active()
            run.save()
            publish_directory(staged, directory)
        run.directory = directory
        if recoverable:
            agent_sources.sync_directory_chain(directory)
        return _execute_graph(run)


def resume_graph(home: Path | None, project_id: str, directory: Path, manifest_digest: str, *, stop_requested=None,
                 route_checkpoint: str | None = None, route_action: str | None = None,
                 route_branch: str | None = None) -> dict:
    """Continue only the original, unexpired graph after verifying all its saved attempts."""
    if route_checkpoint is not None or route_action is not None or route_branch is not None:
        contracts.validate(route_checkpoint, contracts.COMPOSITION_MANIFEST['$defs']['digest'], 'Route checkpoint SHA256')
        if route_action not in _ROUTE_ACTIONS:
            raise ValueError('Select follow-up, finish or select for the original route checkpoint')
        if route_action == 'select' and (not isinstance(route_branch, str) or not route_branch):
            raise ValueError('The select action requires an exact route branch')
        if route_action != 'select' and route_branch is not None:
            raise ValueError('Only the select action accepts a route branch')
    directory = directory.expanduser().resolve()
    state_home = resolve_home(home)
    lock = directory / '.owner.lock'
    if is_link(lock) or not lock.is_file():
        raise ValueError('Select an original recoverable graph directory')
    with ExitStack() as owner:
        original_lock = _enter_owner(owner, lock)
        _, receipt = _read_graph_receipt(project_id, directory, manifest_digest)
        if 'follow_up_parent' in receipt:
            raise ValueError('Resume a bound child through its original parent graph')
        if receipt.get('status') not in ('incomplete', _AWAITING_ROUTE) or os.path.lexists(directory / 'stop.json'):
            raise ValueError('A terminal or explicitly stopped graph cannot resume')
        if {'outputs', 'unavailable_outputs', 'error'} & receipt.keys():
            raise ValueError('Saved graph progress differs from the supported incomplete recovery state')
        if any(field not in receipt for field in _RECOVERY_FIELDS):
            raise ValueError('Saved recovery is missing original graph authority')
        recovery = agent_sources.packet(directory, 'recovery.json')
        _check_recovery_authority(receipt, recovery, directory, state_home, _owner_identity(os.fstat(original_lock.fileno())))
        contracts.validate(receipt['timeout'], {'type': 'integer', 'minimum': 1, 'maximum': 3600}, 'Receipt workflow timeout')
        contracts.validate(receipt['max_prompt_bytes'], contracts.COMPOSITION_INPUT['properties']['max_prompt_bytes'],
                           'Receipt input byte limit')
        _check_recovery_result_limit(recovery)
        deadline = _graph_deadline(recovery, receipt['timeout'])
        state = State(state_home, read_only=True)
        project = state.project(project_id)
        if type(receipt['project_revision']) is not int or receipt['project_revision'] != project['revision']:
            raise ValueError('Project revision differs from the original graph authorization')
        checked = workflows.inspect_manifest(directory / 'manifest', material=True)
        if checked['digest'] != manifest_digest or receipt['root'] != checked['manifest']['root']:
            raise ValueError('Saved graph manifest differs from the receipt or explicitly selected digest')
        composition, inputs = checked['composition'], receipt['inputs']
        if 'pause_before_route' in receipt:
            _check_route_pause(composition, receipt['pause_before_route'], True)
        _graph_inputs(composition, inputs, receipt['max_prompt_bytes'], recoverable=True,
                      leaf_bindings=receipt.get('leaf_bindings'), mode=receipt.get('mode', 'text-only'))
        if 'workspace' in receipt and runs.readonly_tools_workspace(project) != receipt['workspace']:
            raise agent_sources.ArtifactIdentityError('Registered workspace differs from the original graph authority')
        if ('packaging_consultation' in receipt and receipt['packaging_consultation']
                != packaging.binding(composition, inputs, receipt['pause_before_route'], admit=False)):
            raise ValueError('Saved packaging consultation differs from its original selection')
        _verify_sources(composition, inputs)
        fixed_review = _fixed_review_context(composition, inputs, manifest_digest)
        run = _GraphRun(state, project, composition, directory, receipt, deadline, None, stop_requested, fixed_review,
                        recovery=recovery, lock_fd=original_lock.fileno())
        try:
            restored = run.restore_fixed_read(inputs)
            run.recover()
            run.recheck_fixed_read(restored)
            if state.project(project_id)['revision'] != project['revision']:
                raise ValueError('Project revision changed during graph recovery')
            run.check_active()
            if route_checkpoint is not None:
                run.accept_route_action(route_checkpoint, route_action, route_branch)
        except KeyboardInterrupt:
            run.fence_stop()
            raise
        if receipt['status'] == _AWAITING_ROUTE and run.operator_decision is None:
            return receipt
        run.state = State(state_home)
        receipt['status'] = 'incomplete'
        run.save()
        return _execute_graph(run)


def _observed_attempts(receipt, name, paths, *, required=False):
    attempts = receipt.get(name, None if required else [])
    if not isinstance(attempts, list) or len(attempts) > len(paths):
        raise ValueError(f'Invalid graph receipt {name}')
    seen = set()
    for attempt in attempts:
        path = attempt.get('instance') if isinstance(attempt, dict) else None
        if not isinstance(path, str) or path not in paths or path in seen:
            raise ValueError(f'Unexpected or repeated instance in graph receipt {name}')
        seen.add(path)
    return attempts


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
        observed = runs.inspect_run(state, project, attempt['run_id'], max_result_bytes=max(1, remaining_result_bytes))
    except agent_sources.RunNotFound as error:
        return {'state': 'missing', 'error': str(error)}, 0, None
    except (OSError, StateError) as error:
        return {'state': 'unknown', 'error': str(error)}, 0, None
    except (ValueError, RecursionError) as error:
        return {'state': 'invalid', 'error': str(error)}, 0, None
    run = observed['run']
    if run.get('status') not in (*_TERMINAL_STATUSES, 'preparing', 'running', 'unknown'):
        return {'state': 'invalid', 'error': 'Original Agent run has an unsupported status'}, 0, None
    if (run.get('input_digest') != attempt['input_digest']
            or type(run.get('project_revision')) is not int
            or run.get('project_revision') != receipt['project_revision']
            or run.get('formal_execution_authorized') is not False
            or not _matches_leaf_policy(run, node, receipt)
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
        failure = _original_branch_failure(observed, attempt, node, receipt)
        source['original_failure'] = {
            'state': 'corroborated' if failure == attempt['original_failure'] else 'mismatch',
        }
    if 'profile_result_block' in attempt:
        block = attempt['profile_result_block']
        original = _profile_result_identity(observed, attempt, node, receipt)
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
    return observation, _route_record(selector, choice, source)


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
    decision_exists = os.path.lexists(directory / _ROUTE_DECISION)
    checkpoint = receipt.get('route_checkpoint')
    if 'pause_before_route' not in receipt and not decision_exists and 'route_checkpoint' not in receipt:
        return None, None
    if not isinstance(target, str) or target not in selectors or recovery['authorization']['state'] != 'corroborated':
        return {'state': 'mismatch', 'proof': 'recovery_authority'}, None
    if checkpoint is None:
        if decision_exists or receipt['status'] == _AWAITING_ROUTE:
            return {'state': 'missing', 'proof': 'route_checkpoint'}, None
        return {'state': 'not_recorded', 'instance': target}, None
    if not isinstance(checkpoint, dict) or not isinstance(checkpoint.get('recommendation'), dict):
        return {'state': 'invalid', 'proof': 'route_checkpoint'}, None
    selector = selectors[target]
    observation, recommendation = _observe_route_recommendation(checkpoint['recommendation'], selector, attempts, choices)
    if recommendation is None:
        return observation, None
    try:
        checkpoint_sha = _checked_checkpoint_sha(receipt, recommendation)
        observation = {**observation, 'sha256': checkpoint_sha, 'recommendation': recommendation}
        if decision_exists:
            clock = recovery['clock']
            deadline_ns = clock.get('deadline_monotonic_ns')
            if type(deadline_ns) is not int or clock['state'] == 'invalid':
                return {**observation, 'state': 'invalid', 'proof': 'clock'}, None
            decision = agent_sources.packet(directory, _ROUTE_DECISION)
            now = time.monotonic_ns() if clock['state'] in ('within_deadline', 'expired') else None
            _check_operator_decision(decision, checkpoint_sha, deadline_ns, receipt['timeout'], now_ns=now)
            route = _decided_route(selector, recommendation, decision, fixed_follow_up=receipt.get('fixed_follow_up'))
            return {**observation, 'state': 'decided', 'decision': decision,
                    'decision_sha256': route['operator_decision_sha256']}, route
    except (OSError, ValueError, RecursionError) as error:
        return {**observation, 'state': _local_evidence_state(error)}, None
    if receipt['status'] in ('incomplete', 'succeeded') or any(
            record['instance'] == target for record in receipt.get('route_decisions', ())):
        return {**observation, 'state': 'missing', 'proof': 'operator_decision'}, None
    available = (receipt['status'] == _AWAITING_ROUTE and recovery['clock']['state'] == 'within_deadline'
                 and recovery['stop']['state'] == 'not_recorded' and recovery['project_revision']['state'] == 'matching')
    return {**observation, 'state': 'awaiting' if available else 'closed'}, None


def _read_graph_receipt(project, directory, manifest_digest):
    contracts.validate(manifest_digest, contracts.COMPOSITION_MANIFEST['$defs']['digest'], 'Manifest SHA256')
    raw = agent_sources.artifact(directory, 'run.json', _RECEIPT_LIMIT + 1)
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
    mode = receipt.get('mode', 'text-only')
    contracts.validate(mode, _GRAPH_MODES, 'Receipt standalone graph mode')
    if _uses_workspace(receipt.get('leaf_bindings'), mode):
        workspace = receipt.get('workspace')
        if (not isinstance(workspace, dict) or workspace.keys() != {'path', 'identity'}
                or not isinstance(workspace['path'], str) or not Path(workspace['path']).is_absolute()
                or not isinstance(workspace['identity'], list) or len(workspace['identity']) != 2
                or any(type(value) is not int or value < 0 for value in workspace['identity'])):
            raise ValueError('Read-only tools graph receipt requires its original workspace identity')
    elif 'workspace' in receipt:
        raise ValueError('Only read-only tools graph receipts bind a workspace')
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
        present = any(os.path.lexists(directory / name) for name in (_FIXED_READ_ATTEMPT, _FIXED_READ_COMPLETE))
        return {**observation, 'state': 'missing' if present else 'not_recorded'}
    observation['progress_status'] = record['status']
    try:
        _saved_graph_deadline(recovery, receipt['timeout'])
        attempt = agent_sources.packet(directory, _FIXED_READ_ATTEMPT)
        if now is not None:
            now = time.monotonic_ns()
        expected = _fixed_attempt_progress(receipt, recovery, review, gate, receipt['inputs']['check'], attempt, now_ns=now)
        started, deadline_ns = attempt['started_monotonic_ns'], attempt['deadline_monotonic_ns']
        cutoff = 'not_checked' if now is None else 'expired' if now >= deadline_ns else 'within_deadline'
        observation.update(mode=attempt['mode'], attempt_sha256=expected['attempt_sha256'], started_monotonic_ns=started,
                           read_cutoff={'state': cutoff, 'deadline_monotonic_ns': deadline_ns})
        pending = record['status'] == 'attempted'
        if pending:
            _check_attempted_progress(receipt, record, expected)
        if not os.path.lexists(directory / _FIXED_READ_COMPLETE):
            if record['status'] == 'validated':
                return {**observation, 'state': 'missing'}
            if agent_sources.encode(record) != agent_sources.encode({**expected, 'status': record['status']}):
                raise agent_sources.ArtifactIdentityError('Saved verification progress differs from the original attempt')
            return {**observation, 'state': 'attempted'}
        completion = agent_sources.packet(directory, _FIXED_READ_COMPLETE)
        validated = _fixed_completion_tick(attempt, completion)
        if now is not None and validated > time.monotonic_ns():
            raise ValueError('Saved fixed-check proof validation time is in the future')
        completed = _fixed_completed_progress(receipt, recovery, review, attempt, expected, completion, validated)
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
    observation = {'owner_activity': 'unknown', 'terminal_status': status if status in _TERMINAL_STATUSES else None,
                   'project_revision': {'state': revision_state, 'original': receipt['project_revision']},
                   'stop': _observe_recovery_stop(directory), 'clock': {'state': 'not_checked'},
                   'fixed_check': {'state': 'not_checked' if review is not None else 'not_applicable'}}
    if type(revision) is int:
        observation['project_revision']['current'] = revision
    if 'recovery_sha256' not in receipt and not any(os.path.lexists(directory / name) for name in
            ('recovery.json', '.owner.lock', 'stop.json', _FIXED_READ_ATTEMPT, _FIXED_READ_COMPLETE)):
        return {**observation, 'authorization': {'state': 'ordinary'}}
    try:
        recovery = agent_sources.packet(directory, 'recovery.json')
        lock = directory / '.owner.lock'
        details = lock.stat(follow_symlinks=False)
        if is_link(lock) or not stat.S_ISREG(details.st_mode):
            raise ValueError('Original graph lock entry is invalid')
        identity = _owner_identity(details)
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
        if attempt['run_id'] != _recovery_run_id(receipt, path):
            raise agent_sources.ArtifactIdentityError(f'Saved branch failure differs from its allocated run ID: {path}')
        _check_reservation(directory, receipt, attempt['sequence'], attempt)
    except agent_sources.ArtifactIdentityError as error:
        origin = error.__cause__
        state = _local_evidence_state(origin) if isinstance(origin, OSError) else 'mismatch'
        return {'state': state, 'error': str(error)}
    return {'state': 'corroborated'}


def _read_fixed_follow_up(state, project, parent_receipt, parent_recovery, child, child_id, invocation_record):
    binding = parent_receipt['fixed_follow_up']
    projection = invocation_record['output_projection']
    observation = {'id': child_id, 'directory': str(child), 'manifest_digest': binding['manifest_digest'],
                   'projection': projection, 'terminal_status': None, 'state': 'unknown'}
    if not os.path.lexists(child):
        return observation, None
    if is_link(child) or not child.is_dir():
        raise agent_sources.ArtifactIdentityError('Original follow-up directory was replaced')
    raw, receipt = _read_graph_receipt(project, child, binding['manifest_digest'])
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
    review = _fixed_review_context(composition, binding['inputs'], binding['manifest_digest'])
    reads = _observed_attempts(receipt, 'verification_reads', {gate['path']})
    authority = _observe_graph_recovery(child, state.root, receipt, {'revision': parent_receipt['project_revision']},
                                         review, gate['path'], reads)
    if authority['authorization']['state'] != 'corroborated':
        raise agent_sources.ArtifactIdentityError('Original follow-up graph authority is not corroborated')
    status, outputs = receipt.get('status'), receipt.get('outputs')
    if (status not in ('incomplete', *_TERMINAL_STATUSES)
            or (status == 'succeeded' and (not isinstance(outputs, dict)
                or outputs.keys() != composition['instances'][0]['outputs'].keys()))
            or (status != 'succeeded' and 'outputs' in receipt)):
        raise agent_sources.ArtifactIdentityError('Original follow-up status or output ports are inconsistent')
    terminal = status if status in _TERMINAL_STATUSES else None
    if (authority['stop']['state'] not in ('not_recorded', 'recorded')
            or (terminal is not None and (terminal == 'cancelled') != (authority['stop']['state'] == 'recorded'))):
        raise agent_sources.ArtifactIdentityError('Original follow-up STOP contradicts its saved outcome')
    observation.update(terminal_status=terminal, receipt_sha256=hashlib.sha256(raw).hexdigest(),
                       stop=authority['stop'], state='corroborated' if terminal is not None else 'unknown')
    leaves = _observed_attempts(receipt, 'leaves', {projection['producer']}, required=True)
    attempt = None
    if leaves:
        attempt, = leaves
        if attempt['run_id'] != _recovery_run_id(receipt, leaf['path']):
            raise agent_sources.ArtifactIdentityError('Original follow-up output producer differs from its reservation')
        _check_reservation(child, receipt, 1, attempt)
        leaf_inputs = GraphLeafInputs.from_receipt(composition, receipt)
        prepared = leaf_inputs.reconstruct(child / 'input-1', leaf['path'], binding['inputs']['task'])
        if prepared['digest'] != attempt['input_digest']:
            raise agent_sources.ArtifactIdentityError('Original follow-up input differs from its reservation')
        observation['source'] = {key: attempt.get(key)
                                 for key in ('instance', 'run_id', 'input_digest', 'result_sha256', 'status')}
    if status != 'succeeded':
        return observation, None
    assert isinstance(outputs, dict)
    if (attempt is None or attempt['status'] != 'succeeded' or authority['fixed_check']['state'] != 'recorded_complete'
            or len(reads) != 1 or agent_sources.encode(outputs['proof']) != agent_sources.encode(reads[0].get('evidence'))):
        raise agent_sources.ArtifactIdentityError('Original follow-up Agent and fixed-check receipts are not corroborated')
    observed = runs.inspect_run(state, project, attempt['run_id'], max_result_bytes=invocation_record['result_limit'])
    result = _recover_agent_result(observed, leaf, attempt, receipt)
    agents.validate_result(result['document'], leaf_result_schema(leaf))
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
    marker = directory / _FOLLOW_UP_INVOCATION
    if route is None or route['selected'] != binding.get('branch'):
        return {'state': 'mismatch', 'proof': 'operator_decision'} if os.path.lexists(marker) else None
    observation = {'branch': route['selected'], 'proof': 'follow_up'}
    try:
        selected = PinnedFixedReview(binding['branch'], directory / _FOLLOW_UP_MANIFEST,
                                     binding['manifest_digest'], binding['inputs'])
        original = _fixed_follow_up_binding(composition, route['instance'], selected, receipt['max_prompt_bytes'])
        if original != binding:
            raise agent_sources.ArtifactIdentityError('Fixed review follow-up differs from the original binding')
        if not os.path.lexists(marker):
            return {**observation, 'state': 'missing'}
        parent = agent_sources.packet(directory, 'recovery.json')
        if agent_sources.sha(parent) != recovery['authorization'].get('sha256'):
            raise agent_sources.ArtifactIdentityError('Original parent authority changed during follow-up readback')
        analyzer = attempts[route['source']['instance']]['original_run']['result']
        expected = _follow_up_invocation(receipt, checkpoint['sha256'], route['operator_decision_sha256'],
                                        parent['result_limit'] - analyzer['bytes'])
        if agent_sources.packet(directory, _FOLLOW_UP_INVOCATION) != expected:
            raise agent_sources.ArtifactIdentityError('Saved follow-up invocation differs from the original selected route')
        child_id = agent_sources.sha(expected)
        child = directory / ('follow-up-' + child_id)
        observation.update(id=child_id, directory=str(child), projection=expected['output_projection'])
        readback, _ = _read_fixed_follow_up(state, project, receipt, parent, child, child_id, expected)
        return {**observation, **readback}
    except (OSError, ValueError, TypeError, KeyError, RecursionError, StateError) as error:
        return {**observation, 'state': _local_evidence_state(error), 'error': str(error)}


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
        _check_reservation(directory, receipt, requester['sequence'], requester)
        leaf_inputs = GraphLeafInputs.from_receipt(composition, receipt)
        requester_input = leaf_inputs.reconstruct(directory / f"input-{requester['sequence']}", requester['instance'],
                                                  packaging.requester_task(receipt['inputs']['task'], binding))
        if requester_input['digest'] != requester['input_digest']:
            raise agent_sources.ArtifactIdentityError('Saved packaging question differs from its original requester attempt')
        limit = original['result_limit']
        caller = runs.inspect_run(state, project, requester['run_id'], max_result_bytes=limit)
        result = _recover_agent_result(caller, nodes[binding['requester']], requester, receipt)
        expected = packaging.request(receipt, route, checkpoint['sha256'], original, result['document'],
                                     _recovery_run_id(receipt, binding['recipient']))
        packaging.verify(directory, packaging.REQUEST, expected)
        issued = {'request_id': expected['request_id'], 'recipient': binding['recipient'],
                  'action': binding['action'], 'deadline_monotonic_ns': original['deadline_monotonic_ns']}
        if not has_reply:
            if receipt['status'] == 'succeeded':
                return {**issued, 'state': 'missing', 'proof': 'reply'}
            return {**issued, 'state': 'issued'}
        if recipient is None:
            raise agent_sources.ArtifactIdentityError('Packaging reply has no original recipient attempt')
        _check_reservation(directory, receipt, recipient['sequence'], recipient)
        prepared = leaf_inputs.reconstruct(directory / f"input-{recipient['sequence']}", recipient['instance'],
                                           packaging.task(expected))
        if prepared['digest'] != recipient['input_digest']:
            raise agent_sources.ArtifactIdentityError('Saved packaging input differs from its original recipient attempt')
        specialist = runs.inspect_run(state, project, recipient['run_id'], max_result_bytes=limit - result['bytes'])
        # The immutable reply may survive a coordinator loss before progress was written.
        attempt = {**recipient}
        if attempt['status'] == 'attempted' and attempt['result_sha256'] is None:
            del attempt['result_sha256']
        reply = _recover_agent_result(specialist, nodes[binding['recipient']], attempt, receipt)
        attempt['result_sha256'] = reply['sha256']
        checked = packaging.verify(directory, packaging.REPLY, packaging.reply(expected, attempt, reply['document']))
        if receipt['status'] == 'succeeded' and checked['status'] != 'accepted':
            raise agent_sources.ArtifactIdentityError('Successful graph lacks an accepted original packaging reply')
        return {**issued, 'state': 'corroborated', 'reply': checked}
    except (OSError, ValueError, TypeError, KeyError, RecursionError, StateError) as error:
        return {**issued, **agent_sources.observation_failure(error)}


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
        port = workflow_tools.root_input_port(node, by_path, 'request')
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
    raw, receipt = _read_graph_receipt(project, directory, manifest_digest)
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
            or status not in ('incomplete', _AWAITING_ROUTE, *_TERMINAL_STATUSES)
            or (status == 'succeeded' and (not isinstance(outputs, dict)
                                           or outputs.keys() != root['outputs'].keys() - unavailable.keys()))
            or (status != 'succeeded' and 'outputs' in receipt)):
        raise ValueError('Graph receipt status or ports differ from the frozen graph')
    contracts.validate(receipt.get('project_revision'), {'type': 'integer', 'minimum': 1}, 'Receipt project revision')
    contracts.validate(receipt.get('max_prompt_bytes'), contracts.COMPOSITION_INPUT['properties']['max_prompt_bytes'],
                       'Receipt input byte limit')
    contracts.validate(receipt.get('timeout'), {'type': 'integer', 'minimum': 1, 'maximum': 3600}, 'Receipt workflow timeout')
    bounded_json(inputs, receipt['max_prompt_bytes'])
    if outputs is not None:
        bounded_json(outputs, RESULT_LIMIT)
    sources = _verify_sources(composition, inputs)
    review = fixed_review = _fixed_review_context(composition, inputs, manifest_digest)
    if fixed_review is not None:
        revision = receipt['project_revision']
        if type(revision) is not int:
            raise ValueError('Fixed-check graph receipt requires an integer project revision')
        fixed_review = {**fixed_review, 'project_revision': revision}
    leaf_inputs = GraphLeafInputs.from_receipt(composition, receipt)
    agent_nodes = {node['path']: node for node in nodes if node['kind'] == 'agent'}
    selectors = {node['path']: node for node in nodes if node['kind'] == 'choose-agent'}
    leaves = _observed_attempts(receipt, 'leaves', agent_nodes, required=True)
    verification_reads = _observed_attempts(receipt, 'verification_reads', sources)
    route_records = _observed_attempts(receipt, 'route_decisions', selectors)
    flow_blocks = _flow_map_blocks(receipt, agent_nodes)
    if status == 'succeeded' and flow_blocks:
        raise ValueError('Successful graph receipt contains a required FlowMap block')
    attempts, choices, run_ids, remaining = {}, {}, set(), RESULT_LIMIT
    nodes_by_path = {node['path']: node for node in nodes}
    flow_producers = flow_map_producers(nodes_by_path) if flow_blocks else {}
    flow_producer_paths = set(flow_producers.values())
    flow_evidence = {}
    digest_contract = contracts.COMPOSITION_MANIFEST['$defs']['digest']
    for sequence, leaf in enumerate(leaves, 1):
        run_id, input_digest, leaf_status = (leaf.get(name) for name in ('run_id', 'input_digest', 'status'))
        if not isinstance(run_id, str) or re.fullmatch('[a-f0-9]{32}', run_id) is None or run_id in run_ids:
            raise ValueError('Invalid or repeated Agent run ID in graph receipt')
        if leaf_status not in (*_TERMINAL_STATUSES, 'attempted', 'not_dispatched', 'unknown'):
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
                    or not _ordinary_exit_code(failure['returncode'])):
                raise ValueError('Invalid original branch failure record')
            contracts.validate(failure['run_sha256'], digest_contract, 'Original branch failure SHA256')
            attempt['original_failure'] = failure
        if 'profile_result_block' in leaf:
            block = _profile_result_block_shape(leaf['profile_result_block'])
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
    branch_blocks = _branch_blocks(nodes_by_path, branch_failures) if branch_failures else {}
    blocked_dependents = branch_blocks.keys() - branch_failures
    if attempts.keys() & blocked_dependents:
        raise ValueError('A blocked workflow consumer has an original Agent attempt')
    if (continuing_branches and status == 'succeeded'
            and (attempts.keys() != agent_nodes.keys() - blocked_dependents
                 or any(attempt['status'] != 'succeeded' for path, attempt in attempts.items() if path not in branch_failures)
                 or agent_sources.encode(unavailable) != agent_sources.encode(_unavailable_root_outputs(root, branch_blocks)))):
        raise ValueError('Saved successful outputs differ from the original workflow branch outcomes')
    reads = [_observe_verification(project, sequence, read, sources[read['instance']], fixed_review=fixed_review)
             for sequence, read in enumerate(verification_reads, 1)]
    gate = next((node['path'] for node in nodes if node['kind'] == 'verify-fixed-check'), None)
    recovery = _observe_graph_recovery(directory, state.root, receipt, selected_project, review, gate, verification_reads)
    for path in branch_failures:
        attempt = attempts[path]
        attempt['original_reservation'] = _observe_branch_failure_reservation(
            directory, receipt, recovery['authorization']['state'], attempt)
    for attempt in attempts.values():
        if 'profile_result_block' not in attempt:
            continue
        block = attempt['profile_result_block']
        original = attempt['original_run']
        witness = _observe_branch_failure_reservation(directory, receipt, recovery['authorization']['state'], attempt)
        if witness['state'] == 'corroborated':
            expected = {**_reservation_witness(receipt, attempt['sequence'], attempt), 'result': block}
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
    follow_up = _observe_fixed_follow_up(state, project, directory, composition, receipt, recovery,
                                        checkpoint, operator_route, attempts)
    consultation = _observe_packaging_consultation(state, project, directory, composition, receipt, recovery,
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
            port = workflow_tools.root_input_port(agent_nodes[path], nodes_by_path, 'task')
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
                              **({'workspace': receipt['workspace']} if 'workspace' in receipt else {}),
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
