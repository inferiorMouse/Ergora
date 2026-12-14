"""Resolve and verify the original FlowMap producer for a workflow input."""

from ergora.configuration import validation as contracts
from ergora.definitions import bundles

_FLOW_MAP_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'required': ['schema_version', 'kind', 'baseline_sha256', 'source_sha256', 'map'],
    'properties': {
        'schema_version': {'type': 'integer', 'const': 1},
        'kind': {'const': 'training-flow-map'},
        'baseline_sha256': {'type': 'string', 'minLength': 64, 'maxLength': 64, 'pattern': '^[a-f0-9]{64}$'},
        'source_sha256': {'type': 'string', 'minLength': 64, 'maxLength': 64, 'pattern': '^[a-f0-9]{64}$'},
        'map': {'type': 'string', 'pattern': r'\S'},
    },
}


class FlowMapBlocked(ValueError):
    """An original FlowMap cannot satisfy its consumer's declared input."""

    def __init__(self, reason: str, producer: dict | None = None):
        super().__init__(reason)
        self.producer = producer


def flow_map_producers(nodes: dict[str, dict]) -> dict[str, str]:
    """Resolve the original Agent behind each required named FlowMap port."""
    producers = {}
    for path, leaf in nodes.items():
        if 'required_flow_map' not in leaf:
            continue
        scope = nodes[leaf['parent']]
        binding, parent = scope['inputs'][leaf['required_flow_map']], scope['parent']
        while 'input' in binding and parent is not None:
            scope = nodes[parent]
            binding, parent = scope['inputs'][binding['input']], scope['parent']
        if 'node' not in binding or parent is None:
            continue
        flow = nodes[f"{parent}/{binding['node']}"]
        if flow['kind'] != 'workflow':
            continue
        result = flow['outputs'][binding['output']]
        if 'node' not in result or result['output'] != 'result':
            continue
        join = nodes[f"{flow['path']}/{result['node']}"]
        if join['kind'] != 'join' or len(join['depends_on']) != 1:
            continue
        producer, = join['depends_on']
        actor = nodes[producer]
        if actor['kind'] == 'agent' and actor['role'] == 'performance-analyst':
            producers[path] = producer
    return producers


def validate_flow_map_payload(original: object, result: dict, *, expected_task_sha256: str,
                              producer_task_sha256: str | None, producer: dict) -> dict:
    """Validate the payload against a verified producer attempt and the frozen task."""
    if not expected_task_sha256 or producer_task_sha256 != expected_task_sha256:
        raise FlowMapBlocked('original-task-mismatch', producer)
    try:
        flow = bundles.parse_json(result['artifacts']['response'], 'Training FlowMap', finite=True, bounded=True)
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise FlowMapBlocked('missing-flow-map', producer) from error
    try:
        contracts.validate(flow, _FLOW_MAP_SCHEMA, 'Training FlowMap')
    except (ValueError, RecursionError) as error:
        raise FlowMapBlocked('invalid-flow-map', producer) from error
    baseline = original.get('baseline') if isinstance(original, dict) else None
    source = original.get('source') if isinstance(original, dict) else None
    if not isinstance(baseline, dict) or not isinstance(source, dict):
        raise FlowMapBlocked('missing-original-identities', producer)
    if baseline.get('raw_sha256') != flow['baseline_sha256']:
        raise FlowMapBlocked('baseline-mismatch', producer)
    if source.get('source_sha256') != flow['source_sha256']:
        raise FlowMapBlocked('source-mismatch', producer)
    return flow
