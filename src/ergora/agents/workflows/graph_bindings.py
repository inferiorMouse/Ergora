"""Resolve standalone and Autopilot bindings and preflight the selected leaves."""

import json
from dataclasses import dataclass, field
from pathlib import Path

from ergora.agents.attempts import run_admission
from ergora.agents.backend_adapters import registry as backends
from ergora.agents.tools import workflow_tools
from ergora.agents.workflows import graph_inputs
from ergora.agents.workflows import packaging_consultation as packaging
from ergora.configuration import catalog as components
from ergora.configuration import routing as model_routing
from ergora.configuration import validation as contracts
from ergora.definitions import bundles, workflows
from ergora.definitions.graph_contracts import RouteBlocked, fixed_check_review, is_search_reader
from ergora.evidence import agent_sources
from ergora.graph import kernel
from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS
from ergora.storage.state import State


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
    workflows.within(leaf['permissions'], branch['permissions'], selection.branch)
    workflows.within(child['grant']['permissions'], composition['grant']['permissions'], selection.branch)
    if any(value > composition['grant']['limits'][name]
           for name, value in child['grant']['limits'].items()):
        raise ValueError('Fixed review follow-up exceeds an original graph grant limit')
    encoded = _graph_inputs(child, selection.inputs, max_prompt_bytes, recoverable=True)
    inputs = json.loads(encoded)
    graph_inputs._verify_sources(child, inputs)
    graph_inputs._fixed_review_context(child, inputs, selection.manifest_digest)
    if preflight:
        _preflight_leaves(graph_inputs.GraphLeafInputs(child, max_prompt_bytes), inputs, None)
    if 'wait_seconds' in inputs['check']:
        raise ValueError('Fixed review follow-up requires a completed original check')
    root = child['instances'][0]
    projection = {'port': 'result', 'binding': root['outputs']['result'], 'producer': leaf['path']}
    return {'branch': selection.branch, 'manifest_digest': selection.manifest_digest, 'root': child['root'],
            'grant_sha256': agent_sources.sha(child['grant']), 'inputs': inputs, 'output_projection': projection}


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
    fixed_follow_up: graph_inputs.PinnedFixedReview | None = None
    allowed_tools: tuple[str, ...] = ()
    review_packet: dict | None = None
    leaf_routes: dict = field(default_factory=dict)
    modes: dict = field(default_factory=dict)
    resolved_timeouts: dict = field(default_factory=dict)
    mode_paths: frozenset[str] = frozenset()
    fixtures: dict = field(default_factory=dict)

    backend_overrides: object = None
    use_project_bindings: bool = False
    allow_provider_switch: bool = False
    backend_reason: str | None = None

    def __post_init__(self):
        if self.route == "standalone":
            contracts.validate(self.timeout, {'type': 'integer', 'minimum': 1, 'maximum': MAX_AGENT_WALL_SECONDS}, 'Workflow timeout')
            contracts.validate(self.max_prompt_bytes, contracts.COMPOSITION_INPUT['properties']['max_prompt_bytes'], 'Input byte limit')
            if self.recoverable and self.codex_config is not None:
                raise ValueError('Recoverable graphs do not support an explicit Codex configuration')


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
            contracts.validate(value['mode'], graph_inputs._GRAPH_MODES, 'Leaf execution mode')
        backends.supported_modes(value['tool'])
    return overrides


def select_graph_leaf_binding(project, leaf, overrides, routing: RoundOptions):
    """Select the same binding for capability probes and round admission."""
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
        use_project_bindings=route.get("use_project_bindings", routing.use_project_bindings)))


def _resolve_graph_leaf_bindings(composition, project, routing: RoundOptions):
    leaves = {item['path']: item for item in composition['instances'] if item['kind'] == 'agent'}
    overrides = _validate_graph_overrides(routing.backend_overrides, leaves)
    if not (overrides or routing.use_project_bindings or routing.allow_provider_switch or routing.codex_config):
        return None
    reason = routing.backend_reason.strip() if isinstance(routing.backend_reason, str) else ''
    if routing.allow_provider_switch and not reason:
        raise ValueError('Provider switch requires an explicit non-empty backend reason')
    resolved = {}
    for path, leaf in leaves.items():
        binding, source = select_graph_leaf_binding(project, leaf, overrides, routing)
        mode = binding.pop('mode', None)
        selected = any(selector in overrides for selector in (path, f"role:{leaf['role']}", '*'))
        requested = components.binding_effort(binding) if selected else None
        try:
            effective = backends.effective_leaf_binding(binding, routing.codex_config, mode or routing.mode)
        except (OSError, ValueError) as error:
            raise RouteBlocked(path, str(error)) from error
        resolved[path] = {
            **({'mode': mode} if mode is not None else {}),
            'binding': effective,
            'requested_effort': requested,
            'reason': reason or source,
            'allow_provider_switch': bool(routing.allow_provider_switch),
        }
    return resolved


def _graph_inputs(composition, inputs, max_prompt_bytes, *, recoverable=False, leaf_bindings=None, mode='text-only'):
    contracts.validate(mode, graph_inputs._GRAPH_MODES, 'Standalone graph mode')
    bundles.check_document_tree(inputs, 'Workflow inputs')
    if not isinstance(inputs, dict) or inputs.keys() != composition['instances'][0]['inputs'].keys():
        raise RouteBlocked(composition['instances'][0]['path'], 'Workflow inputs must supply exactly the declared root ports')
    encoded_inputs = graph_inputs.bounded_json(inputs, max_prompt_bytes)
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
    for leaf in (item for item in composition['instances'] if item['kind'] == 'agent'):
        if any(leaf['permissions'][name] for name in ('write', 'shell', 'network')) and not is_search_reader(leaf):
            raise RouteBlocked(leaf['path'], 'Standalone workflow requires a read-only leaf')
        try:
            effective_mode = graph_inputs._leaf_mode(leaf['path'], leaf_bindings, mode)
            run_admission.check_restricted_permissions(leaf['permissions'], effective_mode, leaf=leaf)
        except ValueError as error:
            raise RouteBlocked(leaf['path'], str(error)) from error
        tool = graph_inputs._expected_leaf_binding(leaf, leaf_bindings)['tool']
        if not backends.supports_mode(tool, effective_mode):
            raise RouteBlocked(leaf['path'], f'Standalone workflow requires {effective_mode} support: {tool}')
    return encoded_inputs


def _preflight_leaves(leaf_inputs, inputs, codex_config, context=None, *, mode='text-only'):
    selected_packaging, leaf_bindings = context if isinstance(context, tuple) else (context, None)
    nodes = {node['path']: node for node in leaf_inputs.composition['instances']}
    branches = [path for node in nodes.values() if node['kind'] == 'choose-agent' for path in node['branches']]
    for path, leaf in nodes.items():
        if leaf['kind'] != 'agent' or any(path == branch or path.startswith(branch + '/') for branch in branches):
            continue
        try:
            spec = leaf_bindings.get(path) if leaf_bindings else None
            port = kernel.root_input_port(leaf, nodes, 'task')
            prompt_bytes = None
            if port is not None:
                task = inputs[port]
                if selected_packaging is not None and path == selected_packaging['requester']:
                    task = packaging.requester_task(task, selected_packaging)
                request, _ = leaf_inputs.compile(path, graph_inputs.bounded_json(task, leaf_inputs.limit))
                prompt_bytes = request['prompt_bytes']
            run_admission.preflight_graph_leaf(
                leaf, codex_config,
                mode=graph_inputs._leaf_mode(path, leaf_bindings, mode),
                binding=spec['binding'] if spec else None,
                allow_provider_switch=bool(spec.get('allow_provider_switch')) if spec else False,
                prompt_bytes=prompt_bytes,
            )
        except (OSError, ValueError) as error:
            raise RouteBlocked(path, str(error)) from error


def _check_consultation_mode(packaging_consultation, fixed_follow_up):
    if type(packaging_consultation) is not bool:
        raise ValueError('packaging_consultation must be a boolean')
    if packaging_consultation and fixed_follow_up is not None:
        raise ValueError('Select either the packaging consultation or a pinned fixed review')


def _preflight_graph(composition, inputs, selection: RoundOptions, leaf_bindings):
    """Validate the selected graph and declared port values before reserving a run."""
    max_prompt_bytes, mode = selection.max_prompt_bytes, selection.mode
    pause_before_route, recoverable = selection.pause_before_route, selection.recoverable
    packaging_consultation, fixed_follow_up = selection.packaging_consultation, selection.fixed_follow_up
    manifest_digest, codex_config = selection.manifest_digest, selection.codex_config
    if pause_before_route is not None:
        graph_inputs._check_route_pause(composition, pause_before_route, recoverable)
    encoded = _graph_inputs(composition, inputs, max_prompt_bytes, recoverable=recoverable, leaf_bindings=leaf_bindings,
                            mode=mode)
    _check_consultation_mode(packaging_consultation, fixed_follow_up)
    selected_packaging = packaging.binding(composition, inputs, pause_before_route) if packaging_consultation else None
    graph_inputs._verify_sources(composition, inputs)
    fixed = None
    if any(node['kind'] == 'verify-fixed-check' for node in composition['instances']):
        fixed = graph_inputs._fixed_review_context(composition, json.loads(encoded), manifest_digest)
    options: dict = {'render_policy': workflows.RENDER_POLICY}
    leaf_inputs = graph_inputs.GraphLeafInputs(composition, max_prompt_bytes)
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
            binding, source = select_graph_leaf_binding(project, leaf, {}, options)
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
            binding = backends.effective_leaf_binding(binding, route["codex_config"], mode)
            run_admission.preflight_graph_leaf(
                leaf, route["codex_config"], binding=binding,
                allow_provider_switch=route["allow_provider_switch"], mode=mode,
            )
        except (OSError, ValueError) as error:
            raise ValueError(f"Autopilot leaf {path} (role={leaf['role']}) cannot use {tool} in {mode}: {error}") from error
        row: dict = {"path": path, "tool": tool, "source": source, "mode": mode,
                     "requested_effort": route["effort"], "effective_effort": components.binding_effort(binding)}
        if options.mode_paths:
            row["mode_source"] = "routing.node_overrides" if path in options.mode_paths else "mode"
        if "model" in binding:
            row["model"] = binding["model"]
        admitted.append(row)
        pins[path] = {"binding": binding, "mode": mode, "requested_effort": route["effort"]}
    return admitted, pins


def _check_replay_ports(nodes, inputs, fixtures):
    from ergora.storage.assets import canonical_sha256

    by_path = {n["path"]: n for n in nodes}
    if not isinstance(inputs, dict) or set(inputs) != set(by_path["root"]["inputs"]):
        raise ValueError("Replay inputs differ from the complete workflow ports")
    shell_scopes = set()
    if fixtures.keys() != {node["path"] for node in nodes if node["kind"] == "tool"}:
        raise ValueError("Replay fixtures differ from the frozen workflow tools")
    for path, fixture in fixtures.items():
        node = by_path[path]
        port = kernel.root_input_port(node, by_path, "request")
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
    resolved_timeouts: dict = field(default_factory=dict)
    encoded_inputs: bytes = b""
    fixed_review: dict | None = None
    receipt_options: dict = field(default_factory=dict)
    leaf_bindings: dict = field(default_factory=dict)


def bind_round_options(composition, inputs, options: RoundOptions, *, native: tuple[State, dict] | None = None,
                       selected_paths=None) -> BoundRoundOptions:
    """Resolve effective leaf policy and capabilities against the selected immutable composition."""
    nodes = composition["instances"]
    leaves = [node for node in nodes if selected_paths is None or node["path"] in selected_paths]
    cap = kernel.concurrency(options.max_concurrency, composition)
    if options.route == "replay":
        _check_replay_ports(nodes, inputs, options.fixtures)
        return BoundRoundOptions([{"instance": node["path"], "mode": "text-only"}
                                  for node in leaves if node["kind"] == "agent"], cap, options.fixtures)
    if native is None:
        raise ValueError("Native round admission requires the selected state and project")
    state, project = native
    if options.route == "autopilot":
        if nodes[0].get("completion", {}).get("continue_after_failure"):
            raise ValueError("Autopilot cannot honor continue_after_failure; run via `ergora workflow plumbing run`")
        tools = workflow_tools.admit_tools(state, project, composition, inputs, options.allowed_tools,
                                          review_packet=options.review_packet, include_request=True)
        routes, pins = _autopilot_bindings(project, leaves, options)
        return BoundRoundOptions(routes, cap, tools, options.resolved_timeouts, leaf_bindings=pins)
    if options.route != "standalone":
        raise ValueError(f"Unknown round execution route: {options.route}")
    bindings = _resolve_graph_leaf_bindings(composition, project, options)
    encoded, fixed, receipt = _preflight_graph(composition, inputs, options, bindings)
    tools = workflow_tools.admit_tools(state, project, composition, inputs, options.allowed_tools)
    rows = []
    for node in leaves:
        if node["kind"] != "agent":
            continue
        path = node["path"]
        mode = graph_inputs._leaf_mode(path, bindings, options.mode)
        binding = graph_inputs._expected_leaf_binding(node, bindings)
        rows.append({"instance": path, "role": node["role"], "mode": mode,
                     "requested_effort": bindings[path]["requested_effort"] if bindings else None,
                     "effective_effort": components.binding_effort(binding),
                     **{k: v for k, v in binding.items() if k in ("tool", "model", "effort", "reasoning_effort")}})
    return BoundRoundOptions(rows, cap, tools, encoded_inputs=encoded, fixed_review=fixed, receipt_options=receipt)
