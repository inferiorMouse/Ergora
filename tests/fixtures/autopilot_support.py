"""Small workflow graphs for exercising Autopilot dispatch and admission."""

from pathlib import Path

from fixtures import workflow_support

from ergora.definitions import agents, workflows
from ergora.storage.state import State


def install_training_dag(state: State, stage: Path, *, require_flow_map: bool = True) -> str:
    """Install flow, parallel analysis, kernel assessment and required review leaves."""
    import json
    import shutil

    suffix = "" if require_flow_map else "-exploratory"
    root_id = f"test-training-dag{suffix}"
    if any(item["id"] == root_id for item in workflows.definitions(state)):
        return root_id

    flow_preset = workflows.install_preset(state, "training-flow-map")
    specialists = workflows.install_preset(state, "training-optimization")
    specialist_agents = {item["id"]: item for item in specialists["agents"]}

    # Keep a dedicated Codex flow-analyst fixture so mixed-backend DAG tests exercise both Codex and Antigravity.
    codex_stage = stage / "test-codex-flow-analyst"
    if not codex_stage.exists():
        flow_installed = agents.get(state, flow_preset["agents"][0]["id"], flow_preset["agents"][0]["version"])
        shutil.copytree(Path(flow_installed["path"]), codex_stage)
        agent_doc = json.loads((codex_stage / "agent.json").read_text(encoding="utf-8"))
        codex_binding = {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "high"}
        agent_doc["version"] = "1.1.3"
        agent_doc["backend"] = dict(codex_binding)
        agent_doc["invocation_minimum"] = {"model": "gpt-6.2-sol", "reasoning_effort": "high"}
        (codex_stage / "agent.json").write_text(json.dumps(agent_doc, indent=2) + "\n", encoding="utf-8")
    codex_flow_agent = workflow_support.ref(agents.import_bundle(state, codex_stage), "agent")

    def publish(document: dict) -> dict:
        source = workflow_support.write_bundle(stage / f"{document['id']}-{document['version']}", document)
        return workflow_support.ref(workflows.import_bundle(state, source), "workflow")

    flow_leaf = workflow_support.leaf("map", codex_flow_agent)
    flow_leaf["role"] = "performance-analyst"
    flow_doc = workflow_support.definition(
        "ergora-training-flow-map",
        [flow_leaf, {"id": "gather", "join": "all", "depends_on": ["map"]}],
    )
    flow_doc["version"] = "1.1.4"
    flow_root = publish(flow_doc)

    design = workflow_support.leaf("design", specialist_agents["ergora-experiment-designer"])
    design["role"] = "experiment-planner"
    profile = workflow_support.leaf("profile", codex_flow_agent)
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
    flow_node = workflow_support.child("flow", flow_root)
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
