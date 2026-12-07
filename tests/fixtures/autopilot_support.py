"""Small workflow graphs for exercising Autopilot dispatch and admission."""

from pathlib import Path

from fixtures import workflow_support

from ergora.definitions import agents, workflows
from ergora.storage.state import State


def install_training_dag(state: State, stage: Path, *, require_flow_map: bool = True) -> str:
    """Install flow, parallel analysis, kernel assessment and required review leaves."""
    suffix = "" if require_flow_map else "-exploratory"
    root_id = f"test-training-dag{suffix}"
    if any(item["id"] == root_id for item in workflows.definitions(state)):
        return root_id

    flow = workflows.install_preset(state, "training-flow-map")
    specialists = workflows.install_preset(state, "training-optimization")
    specialist_agents = {item["id"]: item for item in specialists["agents"]}

    def publish(document: dict) -> dict:
        source = workflow_support.write_bundle(stage / document["id"], document)
        return workflow_support.ref(workflows.import_bundle(state, source), "workflow")

    design = workflow_support.leaf("design", specialist_agents["ergora-experiment-designer"])
    design["role"] = "experiment-planner"
    profile = workflow_support.leaf("profile", flow["agents"][0])
    profile["role"] = "performance-analyst"
    if require_flow_map:
        profile["required_flow_map"] = "flow"
    analysis = workflow_support.definition(
        f"test-training-analysis{suffix}",
        [design, profile, {"id": "gather", "join": "all", "depends_on": ["design", "profile"]}],
    )
    analysis["inputs"].append("flow")

    assess = workflow_support.leaf("assess", specialist_agents["ergora-domain-kernels-compile-analyst"])
    assess["role"] = "kernel-tuner"
    review = workflow_support.leaf("review", specialist_agents["ergora-measurement-reviewer"])
    review["review_requirement"] = "required"
    flow_node = workflow_support.child("flow", flow["root"])
    analysis_node = workflow_support.child("analysis", publish(analysis))
    analysis_node["depends_on"] = ["flow"]
    analysis_node["inputs"]["flow"] = {"node": "flow", "output": "result"}
    kernel_node = workflow_support.child("kernel", publish(workflow_support.definition("test-training-kernel", [assess])))
    kernel_node["depends_on"] = ["analysis"]
    review_node = workflow_support.child("measurement", publish(workflow_support.definition("test-training-review", [review])))
    review_node["depends_on"] = ["flow", "analysis", "kernel"]
    publish(workflow_support.definition(root_id, [flow_node, analysis_node, kernel_node, review_node]))
    return root_id


def install_workspace_workflow(state: State, stage: Path) -> str:
    agent = workflow_support.ref(agents.import_bundle(state, workflow_support.EXAMPLES / "agents/validation-implementer"), "agent")
    node = workflow_support.leaf("implement", agent)
    node["role"] = "implementer"
    node["permissions"]["write"] = ["workspace"]
    document = workflow_support.definition("test-workspace-work", [node])
    document["permissions"]["write"] = ["workspace"]
    workflows.import_bundle(state, workflow_support.write_bundle(stage / document["id"], document))
    return document["id"]
