"""Small workflow graphs for exercising Autopilot dispatch and admission."""

import json
import sys
from pathlib import Path
from typing import Any

from fixtures import workflow_support

from ergora.definitions import agents, workflows
from ergora.storage.state import State


def install_training_dag(state: State, stage: Path, *, require_flow_map: bool = True) -> str:
    """Install flow, parallel analysis, kernel assessment and required review leaves."""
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


def workspace_reply(request, reply, *, read=True):
    scope_path = Path(request.task_mcp["args"][-3]) if request.task_mcp else None
    cid = f"conv-{request.role}"
    init_ev: dict[str, Any] = {"event": "init", "conversation_id": cid, "init": {"cwd": str(request.cwd)}}
    if request.mode == "task-mcp":
        init_ev["init"]["agent"] = "ergora-task-mcp"
    mcp_argv = [request.task_mcp["command"], *request.task_mcp["args"]] if request.task_mcp else []
    req_uris: list[str] = []
    if read and request.mode == "task-mcp" and scope_path is not None:
        scope_doc = json.loads(scope_path.read_text(encoding="utf-8"))
        req_uris = [
            *(uri for uri in scope_doc["files"] if uri.startswith("operator-evidence/")),
            *scope_doc.get("external_artifacts", ()),
            *(["repo/model.py"] if "repo_view" in scope_doc else []),
        ]
    program = (
        "import json, subprocess, sys; "
        "mcp_argv, req_uris, cid, init_ev, reply = "
        "json.loads(sys.argv[1]), json.loads(sys.argv[2]), sys.argv[3], json.loads(sys.argv[4]), json.loads(sys.argv[5]); "
        "sys.stdin.read(); "
        "print(json.dumps(init_ev), flush=True); "
        "print(json.dumps({'event': 'step_update', 'conversation_id': cid, 'step_update': {'conversation_id': cid, 'step_type': 'user_input'}}), flush=True); "
        "p = subprocess.Popen(mcp_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) if mcp_argv else None; "
        "calls = ["
        "{'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}}},"
        "{'jsonrpc': '2.0', 'method': 'notifications/initialized'},"
        "{'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},"
        "]; "
        "[(p.stdin.write(json.dumps(c) + '\\n'), p.stdin.flush(), ('id' in c and p.stdout.readline())) for c in calls] if p else None; "
        "[("
        "p.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': i + 3, 'method': 'tools/call', 'params': {'name': 'read', 'arguments': {'path': u}}}) + '\\n'), "
        "p.stdin.flush(), "
        "out := json.loads(p.stdout.readline())['result']['content'][0]['text'], "
        "print(json.dumps({'event': 'step_update', 'conversation_id': cid, 'step_update': {'conversation_id': cid, 'step_type': 'tool', 'state': 'DONE', 'tool_name': 'mcp_ergora_task_read', 'tool_info': {'name': 'mcp_ergora_task_read', 'output': out}}}), flush=True)"
        ") for i, u in enumerate(req_uris)] if p else None; "
        "(p.stdin.close(), p.wait()) if p else None; "
        "print(json.dumps({'event': 'result', 'conversation_id': cid, 'result': {'conversation_id': cid, 'status': 'SUCCESS', 'num_turns': 1, 'structured_output': reply}}), flush=True)"
    )
    return [
        sys.executable, "-c", program,
        json.dumps(mcp_argv), json.dumps(req_uris), cid, json.dumps(init_ev), json.dumps(reply),
    ], "\n"


def trial_review(candidate, comparator, disposition="advance_incumbent", *, constraints=(), delta=""):
    return {"artifacts": {"response": json.dumps({
        "candidate_disposition": disposition, "measured_candidate": candidate, "comparator_commit": comparator,
        "measured_delta_summary": delta, "falsified_constraints": list(constraints),
    })}}


def record_native_failure(state: State, run: dict[str, Any], path: str, status: str) -> None:
    node = run["node_states"][path]
    record = {
        "kind": "composition-agent-run",
        "project": run["project"],
        "id": node["last_run_id"],
        "input_digest": node["last_input_digest"],
        "status": status,
    }
    with state.connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO agent_runs VALUES (?, ?, ?)",
            (record["id"], record["project"], json.dumps(record)),
        )
