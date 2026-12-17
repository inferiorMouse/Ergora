"""Task MCP clients for native stdio and workspace recovery tests."""

import asyncio
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path

import pytest
from fixtures.git_support import init_git_repo
from fixtures.workflow_support import canonical as _canonical_bytes
from fixtures.workflow_support import definition, leaf, ref
from fixtures.workflow_support import sha as _json_digest

import ergora.agents.attempts.invocation as agents
import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflows
from ergora.agents.mcp.view import ResourceView
from ergora.agents.repository import repo_views
from ergora.evidence import mcp_cleanup
from ergora.storage.assets import digest_tree
from ergora.storage.state import State

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
READ = {"read": ["definitions", "workspace"], "write": [], "shell": False, "network": []}
LIMITS = {"depth": 8, "instances": 128, "concurrency": 4, "material_bytes": 262144}


class StdioClient:
    """Keep the exact SDK text for delivery checks alongside decoded tool results."""

    def __init__(self, session, tools, limit):
        self.raw_call = session.call_tool
        self.tools = {tool.name: tool for tool in tools}
        assert len(self.tools) == len(tools)
        self.limit = limit
        self.read_texts = []

    async def call(self, tool, **args):
        response = await self.raw_call(tool, args)
        assert not response.is_error, response.content
        text = tool_text(response)
        if tool == "read":
            if self.limit:
                assert len(text.encode()) <= self.limit
            self.read_texts.append(text)
        return json.loads(text)

    async def error(self, tool, **args):
        response = await self.raw_call(tool, args)
        assert response.is_error
        return tool_text(response)

    async def files(self, **args):
        return (await self.call("list", **args))["files"]

    async def read(self, path, **args):
        return await self.call("read", path=path, **args)

    async def attachments(self, *, sources_only=False, skip_evidence=False, paginate=False):
        files = await self.files()
        for entry in files:
            if sources_only and not entry.get("sources"):
                continue
            if entry["inlined_in_prompt"] or (skip_evidence and entry["uri"].startswith("operator-evidence/")):
                continue
            if paginate:
                offset = 0
                while offset is not None:
                    offset = (await self.read(entry["uri"], offset=offset))["next_offset"]
            else:
                await self.read(entry["uri"])
        return files

    async def search_artifact(self, uri, pattern, digest):
        result = await self.call("query", uri=uri, adapter="structured_filter", query={"mode": "regex", "pattern": pattern})
        assert result["receipt"]["artifact_sha256"] == digest
        return any(pattern in str(match) for match in result["result"]["matches"])


@asynccontextmanager
async def stdio_session(config, stderr, *, limit=None, list_tools=True):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async with (
        stdio_client(StdioServerParameters(**config), errlog=stderr) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        tools = (await session.list_tools()).tools if list_tools else []
        yield StdioClient(session, tools, limit)


def direct_workspace_server(config):
    """Keep each audit in its own process, but handle the workspace calls without SDK startup."""
    from ergora._paths import IMPORT_ROOT

    path, digest, audit = mcp_cleanup.launch_scope(config)
    bootstrap = (
        "import sys; sys.path[:0] = sys.argv[1:3]; "
        "from fixtures.task_mcp_support import _serve_workspace; _serve_workspace(*sys.argv[3:])"
    )
    return {"command": sys.executable, "args": [
        "-I", "-B", "-c", bootstrap, str(IMPORT_ROOT), str(Path(__file__).resolve().parents[1]),
        str(path), digest, str(audit),
    ]}


def _serve_workspace(path, digest, audit):
    from ergora.agents.mcp import server, view
    from ergora.runtime.process import process_identity

    with view.ResourceView.load(Path(path), digest) as resources, Path(audit).open("xb") as stream:
        writer = server._AuditWriter(stream, digest)
        writer.record(event="started", identity=process_identity.identity(os.getpid()))
        for line in sys.stdin:
            request = json.loads(line)
            if "id" not in request:
                continue
            method = request["method"]
            result = {}
            if method == "tools/call":
                name = request["params"]["name"]
                arguments = request["params"]["arguments"]
                page = {"list": resources.list, "read": resources.read}[name](**arguments)
                result = {"content": [{"type": "text", "text": json.dumps(page)}]}
                fields = server._audit_call(resources, name, True, result, arguments)
            elif method == "tools/list":
                fields = {"tools": resources.document["tools"]}
                result = {"tools": [{"name": name} for name in fields["tools"]]}
            else:
                assert method == "initialize"
                fields = {"protocol_version": request["params"]["protocolVersion"]}
                result = {"protocolVersion": fields["protocol_version"]}
            writer.record(method=method, success=True, **fields)
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
        stream.write(writer.closed)


async def workspace_probe(config, stderr, **kwargs):
    from ergora.agents.mcp import audit as mcp_audit

    scope, digest, audit = mcp_cleanup.launch_scope(config)
    tools = mcp_cleanup.read_scope(scope, digest)["tools"]
    child = direct_workspace_server(config)
    calls = [
        {"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"id": 1, "method": "tools/list"},
        {"id": 2, "method": "tools/call", "params": {"name": "list", "arguments": {}}},
    ]
    with stderr.open("wb") as log:
        result = subprocess.run([child["command"], *child["args"]], input=json_lines(calls),
                                stdout=subprocess.PIPE, stderr=log, timeout=30, check=True)
    initialized, inventory, listing = map(json.loads, result.stdout.splitlines())
    assert initialized["result"] == calls[0]["params"]
    assert [row["name"] for row in inventory["result"]["tools"]] == tools
    assert "files" in json.loads(listing["result"]["content"][0]["text"])
    return {
        "initialized": True, "tools": tools, "read_only_probe": "succeeded",
        "receipt": mcp_audit.verify_native(audit, digest, expected_tools=tools),
        "cleanup": mcp_cleanup.verify_cleanup(audit.read_bytes(), digest),
    }


def run_client(action, stderr_path, *args):
    with stderr_path.open("w", encoding="utf-8", newline="\n") as stderr:
        return asyncio.run(action(*args, stderr))


async def touch_mcp(server, stderr):
    async with stdio_session(server, stderr):
        pass


def repo_manifest(descriptor) -> Path:
    return Path(descriptor["root"]) / f".ergora-view-{descriptor['materialization_sha256']}.json"


def tool_text(result) -> str:
    from mcp.types import TextContent

    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


def make_scoped(tmp_path, request):
    if sys.platform != "linux" or importlib.util.find_spec("mcp") is None:
        pytest.skip("Creating fixed task MCP scopes requires Linux and the task-mcp extra")
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    source = tmp_path / "agent"
    shutil.copytree(EXAMPLES / "agents/architecture-reviewer", source)
    appendix = source / "skills/architecture-evidence/references"
    appendix.mkdir()
    leaf_bytes = b"\xff\0Leaf attachment.\r\n"
    (appendix / "leaf.bin").write_bytes(leaf_bytes * getattr(request, "param", 1))
    (source / "undeclared.txt").write_text("This same-directory file is not a resource.")
    doc = json.loads((source / "agent.json").read_text())
    doc["resources"][-1]["digest"] = digest_tree(source / "skills/architecture-evidence")[0]
    (source / "agent.json").write_text(json.dumps(doc))
    agent = agent_definitions.import_bundle(state, source)
    sibling_source = tmp_path / "sibling"
    shutil.copytree(source, sibling_source)
    doc["id"] = "sibling-reviewer"
    (sibling_source / "agent.json").write_text(json.dumps(doc))
    sibling = agent_definitions.import_bundle(state, sibling_source)

    def node(identity, document, kind):
        return {"id": identity, "ref": ref(document, kind), "depends_on": [], "inputs": {"task": {"input": "task"}},
                **({"role": "reviewer", "permissions": deepcopy(READ)} if kind == "agent" else {})}

    def workflow(identity, nodes):
        directory = tmp_path / identity
        skill = directory / "skills" / (identity + "-skill")
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_bytes(f"---\nname: {identity}-skill\ndescription: Scoped ancestor resource\n---\nRead {identity} instructions.\n".encode())
        (skill / "attachment.txt").write_bytes((identity + " ancestor attachment. 资料\r\n").encode())
        (directory / "workflow.json").write_text(json.dumps({"schema_version": 1, "id": identity, "version": "1.0.0",
            "description": "Scoped resource workflow", "permissions": READ, "limits": LIMITS,
            "inputs": ["task"], "outputs": {"result": {"node": nodes[0]["id"], "output": "result"}}, "nodes": nodes,
            "resources": [{"id": identity + "-skill", "kind": "skill", "path": "skills/" + skill.name,
                           "digest": digest_tree(skill)[0]}]}))
        return workflows.import_bundle(state, directory)

    inner = workflow("inner", [node("review", agent, "agent")])
    workflow("outer", [node("inner", inner, "workflow"), node("sibling", sibling, "agent")])
    source = tmp_path / "input"
    workflows.prepare_input(state.root, "outer", "1.0.0", "root/inner/review",
                            {"schema_version": 1, "permissions": READ, "limits": LIMITS}, b"Review the exact input.", source, 30000)
    prepared = workflows.inspect_input(source, material=True)
    scope = mcp_scope.freeze(prepared, "a" * 32, tmp_path / "scope.json")
    return state, prepared, scope


def synthetic_read_scope() -> tuple[dict, str, str, int]:
    uri = "definitions/agent/demo/1.0.0/skills/demo-skill/references/note.txt"
    payload = b"Attachment payload.\n"
    digest = hashlib.sha256(payload).hexdigest()
    scope = {
        "files": {
            uri: {
                "sha256": digest,
                "size": len(payload),
                "sources": [{"uri": "definitions/agent/demo/1.0.0/skills/demo-skill"}],
            },
        },
    }
    return scope, uri, digest, len(payload)


def valid_native_events(scope_sha: str, *, note: str = "ok") -> list[dict]:
    return [
        {"scope_sha256": scope_sha, "method": "initialize", "success": True, "note": note},
        {
            "scope_sha256": scope_sha,
            "method": "tools/list",
            "success": True,
            "tools": ["list", "read"],
            "protocol_version": "2025-03-26",
            "note": note,
        },
    ]


def valid_cleanup_events(scope_sha: str, *, note: str = "ok") -> list[dict]:
    identity = {
        "pid": 999_999_999,
        "start_ticks": "0",
        "boot_id": "00000000-0000-0000-0000-000000000000",
    }
    return [
        {
            "event": "started",
            "scope_sha256": scope_sha,
            "pid": identity["pid"],
            "identity": identity,
            "note": note,
        },
        {"event": "closed", "scope_sha256": scope_sha, "pid": identity["pid"], "note": note},
    ]


def valid_read_events(uri: str, digest: str, size: int, *, note: str = "ok") -> list[dict]:
    return [
        {
            "method": "tools/call",
            "success": True,
            "tool": "read",
            "note": note,
            "read": {"uri": uri, "sha256": digest, "size": size, "offset": 0, "bytes": size},
        },
    ]


def make_snapshot_scope(scoped, tmp_path: Path):
    _, prepared, _ = scoped
    run_id = "a" * 32
    runs = tmp_path / "sym_case" / "runs"
    runs.mkdir(parents=True)
    snapshot = runs / f"{run_id}.input"
    shutil.copytree(prepared["path"], snapshot)
    prepared = {**prepared, "path": str(snapshot)}
    path = runs / f"{run_id}.scope.json"
    scope = mcp_scope.freeze(prepared, run_id, path, reference_input=True)
    return prepared, run_id, path, scope["sha256"]


def make_claim_scope(base):
    from fixtures.workflow_support import grant, imported

    state, agent, root = base
    imported(base, definition("review", [leaf("left", agent), leaf("right", agent)]))
    owner = root / "review-run"
    manifest = owner / "manifest"
    chosen = workflows.prepare_manifest(state.root, "review", "1.0.0", grant(), manifest)
    run_id = "1" * 32
    snapshot = owner / (run_id + ".input")
    evidence = tuple(workflows.OperatorEvidence("data.txt", b) for b in (b"the first", b"the other"))
    workflows.prepare_input_from_manifest(manifest, "root/left", b"Review.", snapshot, 30_000,
        manifest_digest=chosen["digest"], inventory_root=owner, operator_evidence=evidence)
    path = owner / (run_id + ".scope.json")
    scope = mcp_scope.freeze(workflows.inspect_input(snapshot, material=True), run_id, path)
    return owner, path, scope


def make_mounted_resources(scoped, tmp_path):
    state, _, _ = scoped
    repo = Path(state.project("demo")["repo"])

    (repo / "app").write_bytes(b"x" * 65535 + b"Match MATCH")
    (repo / "notes").write_bytes(b"match" * 150)
    (repo / "link").symlink_to(tmp_path)
    git(repo, "add", "app", "notes", "link")
    git(repo, "commit", "-qm", "Add files")
    git(repo, "update-index", "--add", "--cacheinfo", "160000," + git(repo, "rev-parse", "HEAD") + ",nested")
    git(repo, "commit", "-qm", "Record nested repository")
    commit = git(repo, "rev-parse", "HEAD")
    (repo / "notes").write_text("uncommitted change")
    view = repo_views.materialize_repo_view(repo, commit, tmp_path / "snapshot")
    root, tables = tmp_path / "resources", tmp_path / "tables"
    root.mkdir()
    (root / "events").write_text("one\ntwo\n")
    grants = {"external/events": external_grant(root, tables, "events")}
    return view, grants


def install_fan_in_workflow(state: State, tmp_path: Path, name: str) -> tuple[str, str]:
    source = tmp_path / f"{name}-agent"
    shutil.copytree(EXAMPLES / "agents/architecture-reviewer", source)
    doc = json.loads((source / "agent.json").read_text(encoding="utf-8"))
    doc["id"] = f"{name}-reviewer"
    doc["roles"] = ["planner", "reviewer"]
    doc["resources"] = [r for r in doc["resources"] if r["kind"] != "skill"]
    (source / "agent.json").write_text(json.dumps(doc), encoding="utf-8")
    agent = agent_definitions.import_bundle(state, source)
    reviewer = ref(agent, "agent")
    wf_dir = tmp_path / f"{name}-wf"
    wf_dir.mkdir()
    specialists = ["spec-a", "spec-b"]
    nodes = [{**leaf(node, reviewer), "role": "planner", "permissions": READ} for node in specialists]
    nodes.append({**leaf("synth", reviewer), "permissions": READ, "depends_on": specialists})
    doc = definition(name, nodes)
    doc.update(permissions=READ, limits=LIMITS, description="Fan-in spill test workflow")
    (wf_dir / "workflow.json").write_text(json.dumps(doc), encoding="utf-8")
    wf = workflows.import_bundle(state, wf_dir)
    return name, wf["digest"]


def json_lines(events, *, separator="\n", end="\n", ensure_ascii=True) -> bytes:
    lines = (json.dumps(event, ensure_ascii=ensure_ascii) for event in events)
    return (separator.join(lines) + end).encode()


def read_step(cid, index, text, *, error=None, top_cid=None):
    tool = "mcp_ergora_task_read"
    info = {"name": tool}
    if text is not None:
        info["output"] = text
    if error is not None:
        info["error"] = error
    step = {"conversation_id": cid, "state": "DONE", "step_type": "tool", "tool_name": tool, "tool_info": info}
    if index is not None:
        step["step_index"] = index
    event = {"event": "step_update", "step_update": step}
    if top_cid is not None:
        event["conversation_id"] = top_cid
    return event


def read_transcript(cwd, cid, outputs, response="ok"):
    events = [{"event": "init", "conversation_id": cid, "init": {"cwd": str(cwd), "agent": "ergora-task-mcp"}}]
    events.extend(read_step(cid, index, text) for index, text in enumerate(outputs, 1))
    events.append({
        "event": "result", "conversation_id": cid,
        "result": {"conversation_id": cid, "status": "SUCCESS", "num_turns": 1, "response": response},
    })
    return json_lines(events)


def record_result(binding, output, prompt, result, transcript=None):
    protocol = output.with_suffix(".protocol")
    protocol.mkdir()
    (protocol / "prompt.txt").write_bytes(prompt.encode())
    output.mkdir()
    if transcript is not None:
        (output / "stdout.txt").write_bytes(transcript)
    (output / "result.json").write_bytes(result)
    document = {
        "status": "succeeded", "returncode": 0,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "result_sha256": hashlib.sha256(result).hexdigest(),
    }
    if binding is None:
        return document
    return agents.record_telemetry(document, output, agents.agent_backends.for_binding(binding))


def record_review(output, prompt, transcript=None):
    result = json.dumps({"summary": "ok", "decision": "approve", "artifacts": {"response": "ok"}}).encode()
    return record_result(None, output, prompt, result, transcript)


async def native_attachment_reads(server, stderr):
    async with stdio_session(server, stderr) as client:
        await client.attachments(paginate=True)
        return client.read_texts


def seal_repo_view(tmp_path: Path, name: str, payloads: dict[str, bytes], *, max_response_bytes: int = 65_536):
    repo_root = tmp_path / name
    repo_root.mkdir()
    repo_files: dict[str, dict] = {}
    for rel, raw in payloads.items():
        target = repo_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        target.chmod(0o400)
        repo_files[rel] = {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    repo_record = {
        "repository": str((tmp_path / f"{name}-origin").resolve()),
        "root": str(repo_root.resolve()),
        "commit": "a" * 40,
        "paths": None,
        "files": repo_files,
    }
    repo_view = {**repo_record, "materialization_sha256": _json_digest(repo_record)}
    manifest = repo_manifest(repo_view)
    manifest.write_bytes(_canonical_bytes(repo_record))
    manifest.chmod(0o400)
    return {
        "schema_version": 1,
        "kind": "task-mcp-scope",
        "run_id": "d" * 32,
        "input_digest": "e" * 64,
        "instance": "root/review",
        "tools": ["grep", "list", "outline", "read"],
        "max_response_bytes": max_response_bytes,
        "repo_view": repo_view,
        "files": {},
    }


def global_hint_scope(tmp_path):
    state = State(tmp_path / "home")
    source = tmp_path / "source"
    head_sha = init_git_repo(source, {"mod.py": "def keep():\n    return 2\n"}, message="head", branch="main")
    projects.create(state, "demo", source)

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "instructions.md").write_text("Review carefully.\n", encoding="utf-8")
    (agent_dir / "agent.json").write_text(json.dumps({
        "schema_version": 1,
        "id": "review-agent",
        "version": "1.0.0",
        "description": "Read-only reviewer",
        "roles": ["reviewer"],
        "specialties": ["code-review"],
        "backend": {"tool": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "high"},
        "resources": [{
            "id": "instr",
            "kind": "instructions",
            "path": "instructions.md",
            "sha256": hashlib.sha256(b"Review carefully.\n").hexdigest(),
        }],
    }), encoding="utf-8")
    agents_def = agent_definitions.import_bundle(state, agent_dir)
    wf_dir = tmp_path / "wf"
    wf_dir.mkdir()
    reviewer = leaf("review", ref(agents_def, "agent"))
    doc = definition("review-wf", [{**reviewer, "permissions": READ}])
    doc.update(permissions=READ, limits=LIMITS, description="Review workflow")
    (wf_dir / "workflow.json").write_text(json.dumps(doc), encoding="utf-8")
    workflows.import_bundle(state, wf_dir)
    grant = {
        "schema_version": 1,
        "permissions": READ,
        "limits": LIMITS,
    }
    ev1 = ("alpha-line\n" * 1100).encode("utf-8")  # > 9,216 B
    ev2 = (
        b"diff --git a/mod.py b/mod.py\n"
        b"--- a/mod.py\n+++ b/mod.py\n"
        b"@@ -1,3 +1,2 @@\n"
        b"-def removed_validator():\n"
        b"-    raise ValueError('guard')\n"
        b" def keep():\n"
        b"     return 2\n"
    )
    ev3 = ("gamma-line\n" * 20).encode("utf-8")
    inp_dir = tmp_path / "leaf.input"
    workflows.prepare_input(
        state.root, "review-wf", "1.0.0", "root/review", grant, b"Review attachments.", inp_dir, 65_536,
        operator_evidence=(
            workflows.OperatorEvidence("part1.txt", ev1),
            workflows.OperatorEvidence("patch.diff", ev2),
            workflows.OperatorEvidence("part3.txt", ev3),
        ),
    )
    prepared = workflows.inspect_input(inp_dir, material=True)
    repo_view = repo_views.materialize_repo_view(source, head_sha, tmp_path / "repo-view", paths=["mod.py"])
    scope_path = tmp_path / "global-hints.scope.json"
    frozen = mcp_scope.freeze(
        prepared, "7" * 32, scope_path, repo_view=repo_view, max_response_bytes=9_216,
    )
    scope_doc = mcp_cleanup.read_scope(scope_path, frozen["sha256"])
    return source, frozen, scope_path, scope_doc, ev2, ev3

def external_grant(root, tables, name, media="text/plain", **options):
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    handle = LocalReadOnlyArtifactStore().register(
        root, name, media_type=media, block_table_dir=tables, provenance={}, **options,
    )
    return {"handle": handle, "grant_root": str(root), "block_table_dir": str(tables)}


def external_scope(run_id, input_digest, grants, *, limit=9_216):
    return {
        "schema_version": 1, "kind": "task-mcp-scope", "instance": "root/review",
        "run_id": run_id, "input_digest": input_digest, "tools": ["list", "query", "read"],
        "max_response_bytes": limit, "external_artifacts": grants, "files": {},
    }


def review_input(scoped, path, task, evidence=()):
    state, direct, _ = scoped
    request = direct["request"]
    workflows.prepare_input(
        state.root, "outer", "1.0.0", request["instance"], request["grant"], task, path, 30_000,
        operator_evidence=evidence,
    )
    return workflows.inspect_input(path, material=True)


def run_review(state, path, binding, digest, reason):
    run = agent_runs.run_input(
        state, "demo", path, timeout=30, mode="task-mcp", binding_override=binding,
        allow_provider_switch=True, reason=reason, input_digest=digest,
    )
    assert run["status"] == "succeeded", run.get("error")
    return run


def truncate_first_tool_output(state, run_id):
    stdout = state.root / "runs" / run_id / "stdout.txt"
    events = [json.loads(line) for line in stdout.read_bytes().splitlines()]
    first = next(event["step_update"] for event in events if event["event"] == "step_update")
    first["tool_info"]["output"] = "The tool's output was truncated due to being too long."
    stdout.write_bytes(json_lines(events))


def git(repo, *args, data=None):
    command = ["git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.org",
               "-c", "commit.gpgsign=false", *args]
    return subprocess.check_output(command, input=data).decode().strip()


def commit_text(repo, path, text, message):
    (repo / path).write_text(text, encoding="utf-8")
    git(repo, "add", path)
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def checkout(repo, files, *, git_dir=None):
    repo.mkdir(parents=True, exist_ok=True)
    options = ["--separate-git-dir", git_dir] if git_dir else []
    git(repo, "init", "-q", *options)
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    return repo


def snapshot(tmp_path, repo, **options):
    return repo_views.materialize_repo_view(repo, git(repo, "rev-parse", "HEAD"), tmp_path / "snapshot", **options)


def frozen_git_scope(scoped, tmp_path, desc, **options):
    return mcp_scope.freeze(scoped[1], "8" * 32, tmp_path / "git.scope.json", repo_view=desc, **options)


def open_scope(scope):
    return ResourceView.load(Path(scope["path"]), scope["sha256"])

def grep_view(scoped, tmp_path, name, files, use_git):
    if use_git:
        desc = snapshot(tmp_path, checkout(tmp_path / name, files))
        return open_scope(frozen_git_scope(scoped, tmp_path, desc))
    return ResourceView(seal_repo_view(tmp_path, name, files))

def add_skill_attachment(document, name, raw):
    import base64

    prefix = "definitions/agent/architecture-reviewer/1.0.0/skills/architecture-evidence/references/"
    uri = prefix + name
    document["files"][uri] = {
        "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
        "content_base64": base64.b64encode(raw).decode("ascii"),
        "sources": deepcopy(document["files"][prefix + "leaf.bin"]["sources"]),
    }
    return uri
