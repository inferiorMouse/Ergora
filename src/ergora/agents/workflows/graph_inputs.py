"""Compile and reconstruct frozen leaf inputs, route records and reservation identities."""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from ergora.agents.workflows.flow_map import FlowMapBlocked, validate_flow_map_payload
from ergora.configuration import catalog
from ergora.configuration import validation as contracts
from ergora.definitions import agents, bundles, workflows
from ergora.definitions.graph_contracts import RouteBlocked, fixed_check_review
from ergora.evidence import agent_sources
from ergora.storage.assets import write_atomic_bytes
from ergora.storage.state import file_lock

RESULT_LIMIT = 8_388_608
_RECEIPT_LIMIT = 10_000_000
_GRAPH_MODES = {'enum': ['text-only']}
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

    def __init__(self, composition: dict, limit: int, manifest_digest: str | None = None):
        self.manifest_digest = manifest_digest
        self.composition = composition
        self.limit = limit
        count = sum(node['kind'] == 'agent' for node in composition['instances'])
        self.scoped = count > 1

    @classmethod
    def from_receipt(cls, composition: dict, receipt: dict):
        return cls(composition, receipt['max_prompt_bytes'], receipt['manifest_digest'])

    def compile(self, path: str, task: bytes) -> tuple[dict, bytes]:
        return workflows.compile_input(self.composition, path, task, self.limit, input_origin='workflow-port')

    def prepare(self, manifest, path, task, destination, digest):
        return workflows.prepare_input_from_manifest(manifest, path, task, destination, self.limit,
            manifest_digest=digest, inventory_root=manifest.parent, input_origin='workflow-port')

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
        if not isinstance(request, dict) or type(request.get("shared_task_bytes")) is not int:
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


def _matches_leaf_policy(original, node, receipt):
    policy = original.get('policy')
    binding = _expected_leaf_binding(node, receipt.get('leaf_bindings'))
    selected = (receipt.get('leaf_bindings') or {}).get(node['path'], {})
    return (original.get('role') == node['role']
            and original.get('binding') == binding
            and original.get('requested_effort') == selected.get('requested_effort')
            and original.get('effective_effort') == catalog.binding_effort(binding)
            and isinstance(policy, dict) and policy.get('mode') == _leaf_mode(node['path'], receipt.get('leaf_bindings'), receipt.get('mode', 'text-only')))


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


def _apply_leaf_binding_options(receipt, path, options):
    leaf_spec = (receipt.get('leaf_bindings') or {}).get(path)
    if leaf_spec is None:
        return
    options['binding_override'] = leaf_spec['binding']
    options['_parent_effort'] = (leaf_spec['requested_effort'], catalog.binding_effort(leaf_spec['binding']))
    options['reason'] = leaf_spec['reason']
    if leaf_spec.get('allow_provider_switch'):
        options['allow_provider_switch'] = True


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
