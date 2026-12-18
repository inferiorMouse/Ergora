"""Small workflow graphs for exercising Autopilot dispatch and admission."""

import hashlib
import json
import secrets
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fixtures import workflow_support

from ergora.autopilot.state import _projections
from ergora.configuration import projects
from ergora.definitions import agents, workflows
from ergora.improvement import template_forge_eval as forge
from ergora.storage.state import State

RUN_FORMAT = {
    "schema_version": 1, "kind": "autopilot-run", "dependency_graph_version": 2,
    "render_policy": workflows.RENDER_POLICY, "projection_policy": _projections.PROJECTION_POLICY_V1,
}
DEMO_BASELINE_SHA = "a" * 64
DEMO_SOURCE_SHA = "b" * 64
DEMO_FLOW_MAP_RESPONSE = json.dumps(
    {
        "schema_version": 1,
        "kind": "training-flow-map",
        "baseline_sha256": DEMO_BASELINE_SHA,
        "source_sha256": DEMO_SOURCE_SHA,
        "map": "Step 1: forward -> backward -> optimizer overlap boundary verified",
    },
    sort_keys=True,
)
REVIEW_CONFIG = {"project": "demo-proj", "workflow": "engineering-review",
                  "goal": "Review candidate changes", "auto_accept": True}
CORRECTNESS = "root/correctness"
REPORT_RESPONSE = json.dumps({"markdown": "Results", "html": "", "sources": [], "limitations": []})
CLEAN_REVIEW = {"response": json.dumps({"findings": [], "evidence": [], "limitations": []})}


class ForgeHost:
    """Independent detached verifier and scheduled comparison for workspace integration tests."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir()
        manifest = workflow_support.readonly_proposal_manifest(State(root / "library"), root / "manifest")
        self.arms = {role: forge.StagedArm(role, role, manifest) for role in ("incumbent", "proposed")}
        self.inventory = self.arms["proposed"].digests()["product_inventory"]
        output = json.dumps({"product_inventory": self.inventory})
        packager = root / "package.py"
        packager.write_text(f"print({output!r})\n", encoding="utf-8")
        self.command = {"argv": [sys.executable, "-I", "-B", str(packager)], "isolation": "detached-worktree",
                        "read_only_detached": True}
        self.key = secrets.token_bytes(32)
        self.requests = []
        self.grader = """import json, sys
r = json.load(sys.stdin)
print(json.dumps(dict(violations=[], cost_micros=1, new_behavior=True, protected_behavior=True, regressions=[])))
"""

    def __call__(self, scope):
        self.requests.append(scope)
        runner = forge.HostRunner((sys.executable, "-I", "-c", self.grader), self.root / scope["attempt"], 10)
        manifest = forge.ComparisonManifest(
            **{k: v for k, v in scope.items() if k != "product_inventory_sha256"},
            objective="Check downstream delivery", environment="cpu",
            cases=(forge.CaseSpec("hidden-behavior", "9" * 64, "development"),),
            arms={role: stage.digests() for role, stage in self.arms.items()}, grant=workflow_support.grant(),
            grader_sha256=runner.grader_sha256(), model_id="test", routing_id="offline", reasoning_mode="fixed",
            effort="high", sampling={}, budget_micros=10, wall_seconds=30,
        )
        return forge.HostComparison(manifest, self.arms, self.key, runner=runner)


def report_document(**updates):
    return {"artifacts": {"response": json.dumps({**json.loads(REPORT_RESPONSE), **updates})}}


def report_success(summary="Report ready"):
    return {"status": "succeeded", "result": {"summary": summary, "artifacts": {"response": REPORT_RESPONSE}}}


def patch_supported_task_mcp_preflight(
    monkeypatch, *, abi: int = 5, mock_mcp_available: bool = True, linux_platform: bool = True,
) -> None:
    """Simulate admission only. Native launch tests must probe the real kernel."""
    from ergora.agents.backend_adapters import antigravity
    from ergora.agents.mcp import scope
    from ergora.runtime import landlock

    if mock_mcp_available:
        monkeypatch.setattr(scope, "check_available", lambda: None)
    if linux_platform:
        monkeypatch.setattr(antigravity, "sys", SimpleNamespace(platform="linux"))
    probe = landlock.LandlockProbe(
        supported=True, abi_version=abi, platform="linux", machine="x86_64",
        handled_access_fs=landlock._abi_fs_mask(abi), reason=f"Simulated Linux Landlock ABI v{abi}",
    )
    monkeypatch.setattr(landlock, "probe_landlock", lambda: probe)


def use_host_acceptance_abi(monkeypatch):
    """Test strict workflow plumbing with simulated v4 receipts and a real, lower-ABI child."""
    from ergora.autopilot.workspace.execution import sandbox
    from ergora.runtime import landlock

    probe = landlock.probe_landlock()
    abi = probe.abi_version
    if sys.platform != "linux" or not probe.supported or not abi or abi >= 4:
        return
    probe_sandbox = landlock.probe_acceptance_sandbox
    build = landlock.build_acceptance_policy
    wrap = landlock.wrap_command
    controls = sandbox.acceptance_controls

    def probe_host(**kwargs):
        return probe_sandbox(**{**kwargs, "min_abi": abi})

    def build_host(*args, **kwargs):
        return build(*args, **{**kwargs, "min_abi": abi, "restrict_tcp_network": False})

    def wrap_host(argv, policy, **kwargs):
        # The child still has to attest its actual grants before acknowledging exec.
        if "acceptance_controls" in kwargs:
            kwargs["acceptance_controls"] = landlock.acceptance_controls(abi, policy.min_abi, len(policy.writable_paths))
        return wrap(argv, policy, **kwargs)

    def simulated_controls(profile, observed, grants):
        return controls(profile, 4 if profile == "strict_acceptance" else observed, grants)

    monkeypatch.setattr(landlock, "probe_acceptance_sandbox", probe_host)
    monkeypatch.setattr(landlock, "build_acceptance_policy", build_host)
    monkeypatch.setattr(landlock, "wrap_command", wrap_host)
    monkeypatch.setattr(sandbox, "acceptance_controls", simulated_controls)


def make_project(tmp_path: Path, project_id: str = "demo-proj", *, notes="Step latency baseline: 420ms.\n") -> tuple[State, Path]:
    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Demo project\n", encoding="utf-8")
    (repo / "notes.md").write_text(notes, encoding="utf-8")
    projects.create(state, project_id, repo)
    return state, repo


def write_stub_cli(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def analysis_agent(state: State, stage: Path, role: str) -> dict:
    """Keep the mixed backend and role constraints independent of the bundled catalog."""
    source = stage / role
    source.mkdir(parents=True, exist_ok=True)
    backend = ({"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "high"}
               if role == "performance-analyst" else
               {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"})
    text = b"Trace the supplied workload."
    (source / "instructions.md").write_bytes(text)
    doc = {"schema_version": 1, "id": "test-" + role, "version": "1.0.0", "description": "Trace training",
           "roles": [role], "specialties": ["analysis"], "backend": backend, "invocation_minimum": backend,
           "resources": [{"id": "method", "kind": "instructions", "path": "instructions.md",
                          "sha256": hashlib.sha256(text).hexdigest()}]}
    (source / "agent.json").write_text(json.dumps(doc))
    return workflow_support.ref(agents.import_bundle(state, source), "agent")


def install_reader(state: State, stage: Path, node: str) -> str:
    """Publish one read-only role with workspace read access for scoped-input tests."""
    identity = "test-reader-" + node
    if not any(item["id"] == identity for item in workflows.definitions(state)):
        preset = "evidence-report" if node == "author" else "training-optimization-loop"
        role = {"plan": "experiment-planner", "review": "reviewer", "author": "inspector"}[node]
        agents = workflows.install_preset(state, preset)["agents"]
        reader = analysis_agent(state, stage, role) if node == "plan" else agents[-1]
        leaf = {**workflow_support.leaf(node, reader), "role": role}
        doc = workflow_support.definition(identity, [leaf])
        workflows.import_bundle(state, workflow_support.write_bundle(stage / identity, doc))
    return identity


def tool_node(provider, dependencies):
    return {"id": "measure", "operation": "tool", "capability": f"job.{provider}", "depends_on": dependencies,
            "inputs": {"request": {"input": "request"}}}


def install_job_workflow(base, provider, *, agents, identity="measure-workflow"):
    state, reviewer, directory = base
    repo = directory / "workspace"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    projects.create(state, "demo", repo)
    nodes = [tool_node(provider, ["plan"] if agents else [])]
    if agents:
        nodes = [workflow_support.leaf("plan", reviewer), *nodes, {**workflow_support.leaf("feedback", reviewer), "depends_on": ["measure"]}]
    doc = workflow_support.definition(identity, nodes)
    doc["inputs"] = ["task", "request"] if agents else ["request"]
    doc["permissions"]["shell"] = True
    workflow_support.imported(base, doc)
    return doc


def install_benchmark(state: State, stage: Path, capability: str = "job.local", *,
                      names=("benchmark", "plan", "review", "benchmark-request"), expose_plan=False) -> dict:
    measure, design, audit, port = names
    loop = workflows.install_preset(state, "training-optimization-loop")
    planner, reviewer = analysis_agent(state, stage, "experiment-planner"), loop["agents"][-1]
    job = {"id": measure, "operation": "tool", "capability": capability,
           "depends_on": [], "inputs": {"request": {"input": port}}}
    plan = {**workflow_support.leaf(design, planner), "role": "experiment-planner", "depends_on": [measure]}
    review = {**workflow_support.leaf(audit, reviewer), "depends_on": [measure, design],
              "review_requirement": "required"}
    doc = workflow_support.definition("measure-" + capability.split(".")[-1], [job, plan, review])
    if expose_plan:
        doc["outputs"]["answer"] = {"node": design, "output": "result"}
    doc["permissions"]["shell"] = True
    doc["inputs"].append(port)
    source = workflow_support.write_bundle(stage / doc["id"], doc, "Review original measurements.\nRedundant rule.\n")
    return workflow_support.ref(workflows.import_bundle(state, source), "workflow")


def install_flow_workflow(state: State, stage: Path, *, reviewed: bool = False) -> str:
    """Keep the nested flow/map address for prompt and checkpoint tests."""
    flow = workflow_support.leaf("map", analysis_agent(state, stage, "performance-analyst"))
    flow["role"] = "performance-analyst"
    inner = workflow_support.definition("test-map-only", [flow])
    installed = workflows.import_bundle(state, workflow_support.write_bundle(stage / inner["id"], inner))
    nodes = [workflow_support.child("flow", workflow_support.ref(installed, "workflow"))]
    if reviewed:
        reviewers = workflows.install_preset(state, "training-optimization-loop")["agents"]
        reviewer = next(item for item in reviewers if item["id"] == "ergora-measurement-reviewer")
        nodes.append({**workflow_support.leaf("review", reviewer), "depends_on": ["flow"], "review_requirement": "required"})
    identity = "test-reviewed-flow" if reviewed else "test-flow"
    doc = workflow_support.definition(identity, nodes)
    workflows.import_bundle(state, workflow_support.write_bundle(stage / identity, doc))
    return identity


def install_training_dag(state: State, stage: Path, *, require_flow_map: bool = True) -> str:
    """Install flow, parallel analysis, kernel assessment and required review leaves."""
    suffix = "" if require_flow_map else "-exploratory"
    root_id = f"test-training-dag{suffix}"
    if any(item["id"] == root_id for item in workflows.definitions(state)):
        return root_id

    loop = workflows.install_preset(state, "training-optimization-loop")
    readers = {item["id"]: item for item in loop["agents"]}
    flow_agent = analysis_agent(state, stage, "performance-analyst")
    kernel_agent = analysis_agent(state, stage, "kernel-tuner")

    def publish(document: dict) -> dict:
        source = workflow_support.write_bundle(stage / f"{document['id']}-{document['version']}", document)
        return workflow_support.ref(workflows.import_bundle(state, source), "workflow")

    flow_leaf = workflow_support.leaf("map", flow_agent)
    flow_leaf["role"] = "performance-analyst"
    flow_doc = workflow_support.definition(
        "test-flow-map",
        [flow_leaf, {"id": "gather", "join": "all", "depends_on": ["map"]}],
    )
    flow_root = publish(flow_doc)

    design = workflow_support.leaf("design", analysis_agent(state, stage, "experiment-planner"))
    design["role"] = "experiment-planner"
    profile = workflow_support.leaf("profile", flow_agent)
    profile["role"] = "performance-analyst"
    if require_flow_map:
        profile["required_flow_map"] = "flow"
    analysis = workflow_support.definition(
        f"test-training-analysis{suffix}",
        [design, profile, {"id": "gather", "join": "all", "depends_on": ["design", "profile"]}],
    )
    analysis["inputs"].append("flow")

    assess = workflow_support.leaf("assess", kernel_agent)
    assess["role"] = "kernel-tuner"
    review = workflow_support.leaf("review", readers["ergora-measurement-reviewer"])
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


def require_operator_ingestion(monkeypatch):
    """Opt recovery fixtures into an explicit exhaustive-ingestion contract."""
    from ergora.agents.mcp import scope

    freeze = scope.freeze

    def exhaustive(prepared, *args, **kwargs):
        uris = [entry["uri"] for entry in prepared["request"]["operator_evidence"]]
        assert uris
        return freeze(prepared, *args, exhaustive_ingestion=uris, **kwargs)

    monkeypatch.setattr(scope, "freeze", exhaustive)


def workspace_reply(
    request, reply, *, read=True, omit_last_byte=False, omit_evidence=False, usage=None,
    list_workspace=False, prelude: str = "", repo_path: str = "model.py", selected_submission: bytes | None = None,
):
    scope_path = Path(request.task_mcp["args"][-3]) if request.task_mcp else None
    cid = f"conv-{request.role}"
    init_ev: dict[str, Any] = {"event": "init", "conversation_id": cid, "init": {"cwd": str(request.cwd)}}
    if request.mode == "task-mcp":
        init_ev["init"]["agent"] = "ergora-task-mcp"
    mcp_argv = [request.task_mcp["command"], *request.task_mcp["args"]] if request.task_mcp else []
    req_uris: list[str] = []
    if read and scope_path is not None:
        scope_doc = json.loads(scope_path.read_text(encoding="utf-8"))
        req_uris = [
            *(uri for uri in scope_doc["files"] if uri.startswith("operator-evidence/")),
            *scope_doc.get("external_artifacts", ()),
            *([f"repo/{repo_path}"] if request.mode == "task-mcp" and "repo_view" in scope_doc else []),
        ]
    reads = [{"path": uri} for uri in req_uris if not (omit_evidence and uri.startswith("workspace/evidence-"))]
    if omit_last_byte:
        for args in reads:
            if args["path"].startswith("workspace/ws-"):
                args["max_bytes"] = scope_doc["external_artifacts"][args["path"]]["handle"]["size_bytes"] - 1
    discovery = ""
    if list_workspace and mcp_argv:
        # Exercise list -> read discovery in the provider process, without consulting host-side grant paths.
        discovery = (
            "listing = {'jsonrpc': '2.0', 'id': 'list-workspace', 'method': 'tools/call', 'params': {'name': 'list', 'arguments': {}}}; "
            "p.stdin.write(json.dumps(listing) + '\\n'); p.stdin.flush(); "
            "listed = json.loads(p.stdout.readline())['result']; "
            "files = (listed.get('structuredContent') or json.loads(listed['content'][0]['text']))['files']; "
            "req_uris.extend({'path': e['uri']} for e in files if e['uri'].startswith('workspace/')); "
        )
    select = verify = ""
    if selected_submission is not None:
        # The last read is chosen inside the provider using only the public index.
        assert list_workspace and not read
        select = (
            "req_uris.extend({'path': u['path'].rsplit('/',1)[0] + '/' + row.split(' | ')[0]} "
            "for row in json.loads(out)['content'].splitlines()[3:] "
            f"if row.split(' | ')[-1] == '{len(selected_submission)}') if u['path'].endswith('/INDEX.md') else None, "
        )
        verify = (
            "import hashlib; raw = json.loads(out); assert raw['untrusted_writer_submission'] is True; "
            f"assert hashlib.sha256(raw['content'].encode()).hexdigest() == '{hashlib.sha256(selected_submission).hexdigest()}'; "
        )
    program = (
        f"{prelude}import json, subprocess, sys; "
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
        f"{discovery}"
        "[("
        "p.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': i + 3, 'method': 'tools/call', 'params': {'name': 'read', 'arguments': u}}) + '\\n'), "
        "p.stdin.flush(), "
        "out := json.loads(p.stdout.readline())['result']['content'][0]['text'], "
        f"{select}"
        "print(json.dumps({'event': 'step_update', 'conversation_id': cid, 'step_update': {'conversation_id': cid, 'step_type': 'tool', 'state': 'DONE', 'tool_name': 'mcp_ergora_task_read', 'tool_info': {'name': 'mcp_ergora_task_read', 'output': out}}}), flush=True)"
        ") for i, u in enumerate(req_uris)] if p else None; "
        f"{verify}"
        "(p.stdin.close(), p.wait()) if p else None; "
        "print(json.dumps({'event': 'result', 'conversation_id': cid, 'result': {'conversation_id': cid, 'status': 'SUCCESS', 'num_turns': 1, 'structured_output': reply, **json.loads(sys.argv[6])}}), flush=True)"
    )
    return [
        sys.executable, "-c", program,
        json.dumps(mcp_argv), json.dumps(reads), cid, json.dumps(init_ev), json.dumps(reply), json.dumps({"usage": usage} if usage else {}),
    ], "\n"


def codex_workspace_reply(request, reply, **kwargs):
    """Exercise the same Task MCP client while reporting a native Codex result."""
    command, data = workspace_reply(request, reply, **kwargs)
    command[2] += (f"; import pathlib; pathlib.Path({str(request.protocol / 'result.json')!r}).write_text(json.dumps(reply)); "
                   "print(json.dumps({'type': 'turn.completed'}))")
    return command, data


def paired_measurement(candidate, comparator, **overrides):
    return {"measured_candidate": candidate, "comparator_commit": comparator, "metric": "latency",
            "unit": "ms", "comparison": "at_most", "profiled": False, "quality_passed": True,
            "window_sha256": hashlib.sha256(b"matched-workload").hexdigest(),
            "paired_samples": [[20, 18], [21, 19]], **overrides}


def measurement_contract(*, shots=12, **overrides):
    return {"shot_limit": shots, "configurations": {"matched": {"batch_size": 8}},
            "workload_digest": hashlib.sha256(b"fixture-workload").hexdigest(),
            "hardware_class": "fixture-cpu", "scoring_window_digest": hashlib.sha256(b"matched-workload").hexdigest(),
            "comparison_policy_digest": hashlib.sha256(b"comparison").hexdigest(),
            "metric": "latency", "unit": "ms", "direction": "at_most", **overrides}


def measure_request(candidate, purpose="milestone", *, configuration="matched"):
    return {"artifacts": {"response": json.dumps({"measure_request": {
        "candidate_commit": candidate, "configuration_ref": configuration, "purpose": purpose,
    }})}}


def measurement_check(monkeypatch, *, verifier=None, **overrides):
    """Replace only the verifier process. Reservation, sealing and replay use the real host."""
    from ergora.autopilot.workspace.execution import sandbox

    source = Path(__file__).resolve()
    command = [verifier] if verifier else [sys.executable, "-I", "-B", str(source)]

    def measure(launch, argv):
        if verifier:
            assert argv == command and launch.verifier is None
            document = paired_measurement(launch.candidate, launch.request.round_start_head, **overrides)
        else:
            assert argv == [sys.executable, "-I", "-B", str(launch.verifier)]
            assert launch.verifier.parent == launch.policy_dir and launch.verifier.read_bytes() == source.read_bytes()
            document = json.loads(launch.measurement_contract.read_bytes())
            for key in ("verifier_sha256", "operation_key", "configuration_ref", "configuration_sha256", "purpose", "amendable_rules", "comparison_rules"):
                document.pop(key, None)
            document.update(status="measured", cleanup_confirmed=True, quality_passed=True,
                            profiled=False, paired_samples=[[20, 18], [21, 19]])
            document.update(overrides)
        raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        spec = launch.request.acceptance_command
        profile = spec["acceptance_profile"]
        controls = sandbox.acceptance_controls(profile, spec["min_abi"], 1 if profile == "strict_acceptance" else 0)
        return sandbox._AcceptanceExecResult(0, False, False, 0.1, raw, False, b"", False, None, True, True, True,
                                             controls=controls)

    monkeypatch.setattr(sandbox, "probe_acceptance_host_sandbox", lambda _, **kw: (True, None))
    monkeypatch.setattr(sandbox, "_execute_acceptance_subprocess", measure)
    return {"argv": command, "timeout_seconds": 5, "expose_output": True}


def trial_review(disposition="advance_incumbent", *, prompt="", constraints=(), delta="", measurement_ref=None, **extensions):
    """Cite the authenticated digest exposed in the review task, without supplying scientific claims."""
    import re

    match = re.search(r"measurement_sha256=([a-f0-9]{64})", prompt)
    return {"artifacts": {"response": json.dumps({
        "candidate_disposition": disposition, "measurement_ref": measurement_ref or (match[1] if match else None),
        "measured_delta_summary": delta, "falsified_constraints": list(constraints), **extensions,
    })}}


def record_native_failure(
    state: State, run: dict[str, Any], path: str, status: str, *, digest: str | None = None,
) -> None:
    node = run["node_states"][path]
    record = {
        "kind": "composition-agent-run",
        "project": run["project"],
        "id": node["last_run_id"],
        "input_digest": digest or node["last_input_digest"],
        "status": status,
    }
    with state.connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO agent_runs VALUES (?, ?, ?)",
            (record["id"], record["project"], json.dumps(record)),
        )


def seed_run(directory: Path, run: dict | None = None, *, bindings=None) -> dict:
    state = State(directory.parents[2])
    directory.mkdir(parents=True, exist_ok=True)
    doc = {"kind": "autopilot-run", "schema_version": 1, "project": "demo", "status": "running",
           "run_id": directory.name, **(run or {})}
    doc.pop("fencing_epoch", None)
    with state.transaction() as db:
        db.execute("INSERT INTO autopilot_runs(run_id,project,status,document,admission_bindings,updated_at) "
                   "VALUES (?,?,?,?,?,?)", (directory.name, doc["project"], doc["status"], json.dumps(doc),
                                           json.dumps(bindings or {}), "initial"))
    return {**doc, "fencing_epoch": 1}


def document(directory: Path) -> dict:
    row = State(directory.parents[2], read_only=True).read_query(
        lambda db: db.execute("SELECT document, fencing_epoch FROM autopilot_runs WHERE run_id=?", (directory.name,)).fetchone()
    )
    return {**json.loads(row[0]), "fencing_epoch": row[1]}


def replace_document(directory: Path, doc: dict) -> None:
    body = {k: v for k, v in doc.items() if k != "fencing_epoch"}
    with State(directory.parents[2], existing_only=True).transaction() as db:
        assert db.execute("UPDATE autopilot_runs SET document=?,status=? WHERE run_id=?",
                          (json.dumps(body), body["status"], directory.name)).rowcount == 1


def events(directory: Path) -> list[dict]:
    return State(directory.parents[2], read_only=True).read_query(
        lambda db: [json.loads(row[0]) for row in db.execute(
            "SELECT document FROM autopilot_events WHERE run_id=? ORDER BY seq", (directory.name,))]
    )


def replace_events(directory: Path, items: list[dict]) -> None:
    with State(directory.parents[2], existing_only=True).transaction() as db:
        db.execute("DELETE FROM autopilot_events WHERE run_id=?", (directory.name,))
        db.executemany("INSERT INTO autopilot_events VALUES(?,?,?,?,?)", [
            (directory.name, item["seq"], item["event"], item["timestamp"], json.dumps(item)) for item in items
        ])


def mutate_run(state: State, run_id: str, mutator: Any) -> dict[str, Any]:
    directory = state.root / "autopilot" / "runs" / run_id
    doc = document(directory)
    mutator(doc)
    replace_document(directory, doc)
    return doc


def native_development_config(repo):
    return {"project": "demo", "workflow": "dev-loop", "goal": "Review a committed change", "auto_accept": True,
            "workspace_dir": str(repo), "budget": {"max_rounds": 1},
            "routing": {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "Local process fixture"}}


def install_asymmetric_dag_workflow(
    state: State,
    tmp_path: Path,
    workflow_id: str = "asymmetric-backfill-dag",
    *,
    slow_first: bool = False,
) -> str:
    agent = agents.import_bundle(state, workflow_support.EXAMPLES / "agents/architecture-reviewer")
    agent_ref = workflow_support.ref(agent, "agent")
    fast_a = workflow_support.leaf("fast-a", agent_ref)
    fast_b = {**workflow_support.leaf("fast-b", agent_ref), "depends_on": ["fast-a"]}
    slow_c = workflow_support.leaf("slow-c", agent_ref)
    final_join = {**workflow_support.leaf("final-join", agent_ref), "depends_on": ["fast-b", "slow-c"]}
    leaves = [slow_c, fast_a, fast_b, final_join] if slow_first else [fast_a, fast_b, slow_c, final_join]
    doc = workflow_support.definition(workflow_id, leaves)
    bundle_dir = workflow_support.write_bundle(tmp_path / f"{workflow_id}-bundle", doc, "Asymmetric DAG sliding-window test workflow.\n")
    workflows.import_bundle(state, bundle_dir)
    return workflow_id


def prepare_review_inputs(state, run):
    from ergora.autopilot.coordination import _scheduler
    from ergora.autopilot.dispatch import _dispatch
    from ergora.autopilot.policy import _types
    from ergora.autopilot.state import _store

    directory, frozen = _store.load_run_state(state, run["run_id"])
    with _store.state_lock(directory):
        tickets = _dispatch.prepare_tickets_locked(
            _types.ExecContext(state, directory), frozen, frozen["leaves"], verify_leaves=_scheduler.verify_dispatch_leaves,
        )
    assert tickets
    return tickets
