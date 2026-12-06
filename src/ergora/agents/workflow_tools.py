"""Installed tool operations shared by standalone graph execution and its catalog."""

from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path
from typing import TypedDict, Unpack

from ergora.agents import job_tool
from ergora.configuration import catalog
from ergora.definitions.graph_contracts import RouteBlocked
from ergora.development.review import hotspot_tool
from ergora.evidence import agent_sources
from ergora.graph.kernel import WorkflowTool
from ergora.improvement import kernel


def operation_identity(project: str, revision: int, intent: dict, operation_id: str) -> dict:
    return {"project": project, "project_revision": revision, "intent": intent, "operation_id": operation_id}


def _build_tool_registry(tools: Iterable[WorkflowTool]) -> dict[str, WorkflowTool]:
    registry: dict[str, WorkflowTool] = {}
    for tool in tools:
        capability = tool.node["capability"]
        if capability in registry:
            raise ValueError(f"Duplicate workflow tool capability: {capability}")
        registry[capability] = tool
    return registry


_TOOLS = _build_tool_registry(
    (
        job_tool.registration("local"),
        job_tool.registration("k8s"),
        WorkflowTool("forgekernel", catalog.COMPONENTS["forgekernel"]["workflow_nodes"][0],
                     kernel.candidate_request, kernel.run_candidate, kernel.candidate_output,
                     kernel.observe_candidate, terminal_statuses=("native_finished", "native_failed", "outcome_unknown"),
                     result_status="native_finished", observation_field="candidate_evidence"),
        WorkflowTool("review-hotspots", hotspot_tool.WORKFLOW_NODE, hotspot_tool.prepare,
                     hotspot_tool.run, hotspot_tool.result, hotspot_tool.observe,
                     terminal_statuses=hotspot_tool.TERMINAL_STATUSES, result_status="succeeded"),
    )
)


def resolve(capability: str) -> WorkflowTool:
    try:
        return _TOOLS[capability]
    except KeyError:
        raise ValueError(f"Unknown workflow tool capability: {capability}") from None


def is_read_only_analyzer(capability: str) -> bool:
    """Only registered operations with a verified read grant can use packet-based admission."""
    tool = resolve(capability)
    return tool.node["authorization"] == "selected_review_packet" and not tool.requires_shell


def catalog_nodes() -> dict[str, list[dict]]:
    """Project registered capabilities into the existing workflow-node catalog shape."""
    nodes: dict[str, list[dict]] = {}
    for tool in _TOOLS.values():
        nodes.setdefault(tool.provider, []).append(deepcopy(tool.node))
    return nodes


def root_input_port(node, nodes, port):
    binding, parent = node['inputs'][port], node['parent']
    while 'input' in binding:
        if parent == 'root':
            return binding['input']
        scope = nodes[parent]
        binding = scope['inputs'][binding['input']]
        parent = scope['parent']
    return None


class _ReadGrants(TypedDict, total=False):
    include_request: bool
    review_packet: dict | None


def _tool_request(node, nodes, inputs, allowed_tools, review_packet):
    capability = node["capability"]
    if review_packet is not None and is_read_only_analyzer(capability):
        port = root_input_port(node, nodes, 'request') if 'request' in node['inputs'] else None
        request = hotspot_tool.packet_selection(Path(review_packet["directory"]),
                                                  packet_sha256=review_packet["packet_sha256"])
        if port in inputs and inputs[port] != request:
            raise ValueError("Tool request differs from the selected review packet")
    else:
        if capability not in allowed_tools:
            raise ValueError(f'Confirm tool execution with --allow-tool {capability}')
        port = root_input_port(node, nodes, 'request')
        if port is None:
            raise ValueError('Tool request must come from a selected root input')
        if port not in inputs:
            raise ValueError(f"Missing tool request at root input {port}")
        request = inputs[port]
    return request


def admit_tools(state, project, composition, inputs, allowed_tools, **grants: Unpack[_ReadGrants]):
    """Bind each capability to its operator-selected source before dispatch."""
    if unknown := grants.keys() - _ReadGrants.__annotations__.keys():
        raise TypeError(f'Unknown workflow tool grants: {sorted(unknown)}')
    nodes = {item['path']: item for item in composition['instances']}
    bindings, selections = {}, set()
    for path, node in nodes.items():
        if node['kind'] != 'tool':
            continue
        capability = node['capability']
        try:
            tool = resolve(capability)
        except ValueError as error:
            raise RouteBlocked(path, str(error)) from error
        if tool.requires_shell and node["permissions"].get("shell") is not True:
            raise RouteBlocked(path, "A command Job requires the frozen shell permission")
        try:
            request = _tool_request(node, nodes, inputs, allowed_tools, grants.get("review_packet"))
            intent = tool.prepare(state, project['id'], project['revision'], request)
        except (OSError, ValueError) as error:
            raise RouteBlocked(path, str(error)) from error
        identity = (capability, agent_sources.sha(intent))
        if identity in selections:
            raise RouteBlocked(path, 'An original tool selection can supply only one instance per workflow')
        selections.add(identity)
        bindings[path] = {'capability': capability, 'intent': intent, 'input_sha256': agent_sources.sha(request)}
        if grants.get("include_request"):
            bindings[path]["request"] = request
    return bindings
