"""Task-scoped fixed resources and actual official SDK stdio connections."""

import asyncio
import base64
import builtins
import hashlib
import importlib.util
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

import ergora.agents.invocation as agents
import ergora.agents.mcp as task_mcp
import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflows
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.base import Invocation
from ergora.interfaces.cli import main
from ergora.runtime import landlock, processes
from ergora.storage.assets import digest_tree
from ergora.storage.state import State

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
READ = {"read": ["definitions", "workspace"], "write": [], "shell": False, "network": []}
LIMITS = {"depth": 8, "instances": 128, "concurrency": 4, "material_bytes": 262144}


@pytest.fixture
def scoped(tmp_path, request):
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

    def ref(document, kind):
        return {"kind": kind, "id": document["definition"]["id"], "version": "1.0.0", "digest": document["digest"]}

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
    scope = task_mcp.freeze(prepared, "a" * 32, tmp_path / "scope.json")
    return state, prepared, scope


def test_all_ancestors_and_skill_attachments_are_fixed_without_exposing_siblings_or_unlisted_files(scoped):
    _, prepared, scope = scoped
    view = task_mcp.ResourceView.load(Path(scope["path"]), scope["sha256"])
    names = [item["uri"] for item in view.list()["files"]]
    for uri in ("definitions/workflow/outer/1.0.0/skills/outer-skill/attachment.txt",
                "definitions/workflow/inner/1.0.0/skills/inner-skill/attachment.txt"):
        assert "ancestor attachment" in view.read(uri)["content"]
    binary = "definitions/agent/architecture-reviewer/1.0.0/skills/architecture-evidence/references/leaf.bin"
    read = view.read(binary)
    assert read["encoding"] == "base64" and base64.b64decode(read["content"]) == b"\xff\0Leaf attachment.\r\n"
    assert all("sibling" not in uri and "undeclared" not in uri and "index.json" not in uri for uri in names)
    assert all(f"Read {identity} instructions." in prepared["prompt"] for identity in ("outer", "inner"))
    assert {source["instance"] for item in view.list()["files"] for source in item["sources"]} == {"root", "root/inner", "root/inner/review"}
    shutil.rmtree(prepared["path"])
    assert view.read(binary) == read


@pytest.mark.parametrize("path", ["../scope.json", "/etc/passwd", "C:/secret", "\\\\server\\share", "definitions/../index.json",
                                  "definitions//agent", "definitions\0private", "workspace/README.md",
                                  "definitions/agent/sibling-reviewer/1.0.0/instructions.md"])
def test_tool_paths_cannot_escape_or_read_other_input_assets(scoped, path):
    _, _, scope = scoped
    view = task_mcp.ResourceView.load(Path(scope["path"]), scope["sha256"])
    for operation in (view.read, view.list):
        with pytest.raises(ValueError):
            operation(path)


def test_unknown_long_resource_skips_closest_match_and_bounds_error(claim_scope, monkeypatch):
    _, path, scope = claim_scope
    view = task_mcp.ResourceView.load(path, scope["sha256"])
    monkeypatch.setattr(task_mcp, "get_close_matches", lambda *a, **kw: pytest.fail("unexpected closest-match lookup"))
    with pytest.raises(ValueError, match="Unknown task resource") as unknown:
        view.read("x" * 4096)
    assert "x" * 256 in str(unknown.value) and "x" * 257 not in str(unknown.value)
    assert "..." in str(unknown.value) and "Call list()" in str(unknown.value)


def test_pages_reassemble_exact_bytes_and_keep_complete_metadata(scoped):
    _, _, scope = scoped
    view = task_mcp.ResourceView.load(Path(scope["path"]), scope["sha256"])
    page, names, offset = None, [], 0
    while page is None or page["next_offset"] is not None:
        page = view.list(offset=offset, max_entries=1)
        names.extend(item["uri"] for item in page["files"])
        offset = page["next_offset"]
    assert names == sorted(view.contents)
    uri = next(name for name in names if name.endswith("attachment.txt"))
    content, offset = bytearray(), 0
    while offset is not None:
        page = view.read(uri, offset=offset, max_bytes=3)
        content.extend(page["content"].encode("utf-8") if page["encoding"] == "utf-8" else base64.b64decode(page["content"]))
        offset = page["next_offset"]
    assert bytes(content) == view.contents[uri] and hashlib.sha256(content).hexdigest() == page["sha256"]
    with pytest.raises(ValueError):
        view.read(uri, offset=-1)
    with pytest.raises(ValueError):
        view.read(uri, max_bytes=True)
    with pytest.raises(ValueError):
        view.list(max_entries=101)


@pytest.mark.parametrize("scoped", [6_000], indirect=True)
def test_standalone_scope_uses_verified_original_snapshot(scoped, tmp_path, monkeypatch, capsys):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import CallToolResult, TextContent

    state, prepared, inline = scoped
    original = task_mcp.ResourceView.load(Path(inline["path"]), inline["sha256"])
    binary = next(uri for uri in original.contents if uri.endswith("/leaf.bin"))
    cross_block = {"path": binary, "offset": 65_530, "max_bytes": 20}
    expected = original.read(**cross_block)

    def decode_text_result(result: CallToolResult) -> dict:
        assert not result.is_error
        block, = result.content
        assert isinstance(block, TextContent)
        return json.loads(block.text)

    async def read_native(config, stderr):
        async with (
            stdio_client(StdioServerParameters(**config), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            tools = await session.list_tools()
            assert sorted(tool.name for tool in tools.tools) == ["list", "read"]
            listing = await session.call_tool("list", {})
            assert decode_text_result(listing) == original.list()
            assert (await session.call_tool("read", {"path": "workspace/README.md"})).is_error
            ranged = await session.call_tool("read", cross_block)
            assert decode_text_result(ranged) == expected
            for entry in original.list()["files"]:
                if entry["inlined_in_prompt"]:
                    continue
                uri, offset = entry["uri"], 0
                while offset is not None:
                    result = await session.call_tool("read", {"path": uri, "offset": offset})
                    page = decode_text_result(result)
                    assert page == original.read(uri, offset)
                    offset = page["next_offset"]

    def local_agent(*args, task_mcp, **kwargs):
        with (tmp_path / "snapshot-native.stderr").open("w", encoding="utf-8") as stderr:
            asyncio.run(read_native(task_mcp, stderr))
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(agents, "invoke", local_agent)
    assert main(["--home", str(state.root), "workflow", "run-input", "demo", prepared["path"],
                 "--mode", "task-mcp", "--input-digest", prepared["digest"]]) == 0
    run = json.loads(capsys.readouterr().out)
    assert not run["formal_execution_authorized"] and run["policy"]["requested_permissions"] == READ
    scope = run["task_mcp"]["scope"]
    scope_path = Path(scope["path"])
    document = json.loads(scope_path.read_bytes())
    assert document["input_digest"] == prepared["digest"] == scope["input_digest"]
    assert all("asset_path" in entry and "content_base64" not in entry for entry in document["files"].values())
    assert scope_path.stat().st_size < Path(inline["path"]).stat().st_size // 4
    native_audit = Path(run["task_mcp"]["native"]["receipt"]).read_bytes()
    coverage = task_mcp.verify_reads(document, native_audit)["attachments"]
    assert {uri for uri, row in coverage.items() if row["size"] == row["covered_bytes"]} == {
        entry["uri"] for entry in original.list()["files"] if not entry["inlined_in_prompt"]
    }
    assert task_mcp.verify_cleanup(native_audit, scope["sha256"])["state"] == "closed"

    detached = tmp_path / "detached"
    detached.mkdir()
    snapshot = Path(run["input_path"])
    cold_snapshot = detached / snapshot.name
    shutil.copytree(snapshot, cold_snapshot)
    cold_scope = detached / scope_path.name
    shutil.copyfile(scope_path, cold_scope)
    assert workflows.inspect_input(cold_snapshot)["digest"] == prepared["digest"]
    view = task_mcp.ResourceView.load(cold_scope, scope["sha256"])
    assert view.list() == original.list() and view.read(**cross_block) == expected
    mismatched_scope = cold_scope.with_name("0" * 32 + ".scope.json")
    shutil.copyfile(cold_scope, mismatched_scope)
    with pytest.raises(ValueError, match="original run"):
        task_mcp.ResourceView.load(mismatched_scope, scope["sha256"])

    changed = cold_snapshot / "assets" / document["files"][binary]["asset_path"]
    with changed.open("r+b") as stream:
        stream.seek(65_536)
        value = stream.read(1)[0]
        stream.seek(65_536)
        stream.write(bytes([value ^ 0xff]))
    with pytest.raises(ValueError, match="block changed"):
        view.read(**cross_block)
    with pytest.raises(ValueError, match="scope identity"):
        task_mcp.ResourceView.load(cold_scope, scope["sha256"])
    assert task_mcp.ResourceView.load(Path(inline["path"]), inline["sha256"]).read(**cross_block) == expected


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_modified_resource_links_and_special_files_are_rejected(scoped, tmp_path, kind):
    _, prepared, _ = scoped
    agent = next(item for item in prepared["composition"]["instances"] if item["path"] == prepared["request"]["instance"])
    ref = agent["ref"]
    file = Path(prepared["path"]) / "assets/agent-definitions/objects" / ref["digest"] / "instructions.md"
    outside = tmp_path / "outside"
    file.rename(outside)
    if kind == "symlink":
        file.symlink_to(outside)
    elif kind == "hardlink":
        os.link(outside, file)
    else:
        os.mkfifo(file)
    with pytest.raises((OSError, ValueError)):
        task_mcp.freeze(prepared, "b" * 32, tmp_path / "refused-scope.json")
    assert not (tmp_path / "refused-scope.json").exists()


def test_replaced_file_between_inventory_and_open_is_not_followed(scoped, tmp_path, monkeypatch):
    _, prepared, _ = scoped
    original = task_mcp.fixed_scope_bytes
    called = False
    def replaced(root, name, expected):
        nonlocal called
        if not called:
            called = True
            target = root / name
            outside = tmp_path / "secret"
            outside.write_text("This must not become a tool response.")
            target.unlink()
            target.symlink_to(outside)
        return original(root, name, expected)
    monkeypatch.setattr(task_mcp, "fixed_scope_bytes", replaced)
    with pytest.raises(OSError):
        task_mcp.freeze(prepared, "b" * 32, tmp_path / "refused-scope.json")
    assert called and not (tmp_path / "refused-scope.json").exists()


def test_actual_official_sdk_stdio_roundtrip_and_missing_server(scoped, tmp_path):
    _, _, scope = scoped
    audit = tmp_path / "preflight.jsonl"
    result = asyncio.run(task_mcp.probe(task_mcp.launch(scope, audit), tmp_path / "probe.stderr"))
    assert result["initialized"] and result["tools"] == ["list", "read"]
    assert task_mcp.verify_native(audit, scope["sha256"])["ready"]
    events = [json.loads(line) for line in audit.read_text().splitlines()]
    start = next(event for event in events if event.get("event") == "started")
    assert not any("KEY" in key or "TOKEN" in key or key == "PYTHONPATH" for key in start["environment_keys"])
    assert any(event.get("event") == "closed" for event in events)
    with pytest.raises(ValueError, match="preflight failed"):
        asyncio.run(task_mcp.probe({"command": str(tmp_path / "missing"), "args": []}, tmp_path / "failed.stderr"))


def test_probe_reports_nested_transport_error_and_failed_stage(scoped, tmp_path, monkeypatch):
    from mcp import ClientSession

    async def broken_list(self):
        raise ExceptionGroup("transport", [ExceptionGroup("reader", [OSError("pipe closed")])])

    monkeypatch.setattr(ClientSession, "list_tools", broken_list)
    _, _, scope = scoped
    stderr = tmp_path / "attempt.mcp-preflight.stderr"
    with pytest.raises(ValueError) as error:
        asyncio.run(task_mcp.probe(task_mcp.launch(scope, tmp_path / "preflight.jsonl"), stderr))
    for detail in ("tools/list", "transport", "reader", "OSError", "pipe closed"):
        assert detail in str(error.value)
        assert detail in stderr.read_text()


@pytest.mark.parametrize(("platform", "message"), [("win32", "Linux or WSL2"), ("linux", "Linux Landlock LSM")])
def test_antigravity_task_mcp_requires_linux_landlock(monkeypatch, platform, message):
    backend = AntigravityBackend({"tool": "antigravity-cli"})
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(False, None, platform, "", 0, "off"))
    with pytest.raises(ValueError, match=message):
        backend.check_mode("task-mcp")
    policy = backend.composition_policy("task-mcp")["capabilities"]
    assert policy["backend_sandbox"]["status"] == policy["task_mcp"]["status"] == "unsupported"


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux Landlock")
def test_antigravity_task_mcp_private_registration_and_hook(scoped, tmp_path, monkeypatch):
    _, prepared, _ = scoped
    host = tmp_path / "account"
    account = host / ".gemini/antigravity-cli"
    ambient = host / ".gemini/config"
    for directory in (account, ambient):
        directory.mkdir(parents=True)
    for name in ("antigravity-oauth-token", "installation_id"):
        (account / name).write_bytes(b"private fixture\n")
    for name in ("mcp_config.json", "hooks.json", "skills.json", "plugins.json"):
        (ambient / name).write_bytes(b"ambient fixture\n")
    monkeypatch.setenv("HOME", str(host))
    cwd, protocol = tmp_path / "empty", tmp_path / "protocol"
    cwd.mkdir()
    protocol.mkdir()
    audit = protocol / "native.jsonl"
    adapter = AntigravityBackend({"tool": "antigravity-cli", "executable": sys.executable})
    scope = task_mcp.freeze(
        prepared, "a" * 32, tmp_path / "agy-scope.json", max_response_bytes=adapter.max_task_mcp_response_bytes(),
    )
    server = task_mcp.launch(scope, audit)
    request = Invocation("reviewer", "Inspect.", cwd, protocol, 10, None, "task-mcp", server)
    try:
        argv, stdin = adapter.command(request)
        notice = json.loads(stdin)["message"]["content"].split("\n\n", 1)[0]
        assert "mcp_ergora_task_list, mcp_ergora_task_read" in notice and "operator-evidence/0001" in notice
        assert argv[argv.index("--agent") + 1] == "ergora-task-mcp"
        assert "--disable-slash-commands" in argv and "--sandbox" not in argv
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings["toolPermission"] == "request-review"
        assert settings["permissions"]["allow"] == ["mcp(ergora_task/list)", "mcp(ergora_task/read)"]
        assert set(settings["permissions"]["deny"]) == {
            "command(*)", "read_file(*)", "read_file(/)", "write_file(*)", "write_file(/)",
            "read_url(*)", "download_url(*)", "execute_url(*)", "unsandboxed(*)",
        }
        policy = json.loads(Path(argv[argv.index("--policy-json") + 1]).read_bytes())
        scratch = Path(policy["workspace"]).parent
        private = scratch / "home/.gemini"
        config = private / "config"
        registry = config / "mcp_config.json"
        assert stat.S_IMODE(registry.stat().st_mode) == 0o600 and not registry.is_symlink()
        assert json.loads(registry.read_bytes()) == {"mcpServers": {"ergora_task": {
            **server, "enabledTools": ["list", "read"], "tools": {"list": {"eager": True}, "read": {"eager": True}},
            "timeoutSeconds": 10,
        }}}
        definition = private / "agents/ergora-task-mcp.md"
        assert definition.samefile(config / "agents/ergora-task-mcp.md")
        assert notice in definition.read_text()
        assert 'tools: ["finish"]' in definition.read_text()
        for name in ("antigravity-oauth-token", "installation_id"):
            copy = private / "antigravity-cli" / name
            assert copy.read_bytes() == (account / name).read_bytes()
            assert stat.S_IMODE(copy.stat().st_mode) == 0o400 and not copy.samefile(account / name)
        assert not any(Path(p).is_relative_to(host) for p in policy["readonly_paths"] + policy["writable_paths"])
        assert list(cwd.iterdir()) == []
        hook, = json.loads((config / "hooks.json").read_bytes()).values()
        rule, = hook["PreToolUse"]
        assert rule["matcher"] == "*"
        command = shlex.split(rule["hooks"][0]["command"])
        allow = {"mcp_ergora_task_list", "mcp_ergora_task_read", "finish"}
        for name in (*allow, "manage_task", "list_resources", "read_resource", "run_command", "read_file",
                     "write_to_file", "mcp_other_read", "mcp_ergora_task_reader", None):
            result = subprocess.run(command, input=json.dumps({"toolCall": {"name": name}}),
                                    text=True, capture_output=True, check=True)
            assert json.loads(result.stdout)["decision"] == ("allow" if name in allow else "deny")
    finally:
        adapter.cleanup_invocation(request)
    assert not scratch.exists()
    assert all(file.read_bytes() == b"ambient fixture\n" for file in ambient.iterdir())
    assert not (host / ".gemini/agents").exists()
    audit.write_text("existing receipt")
    with pytest.raises(FileExistsError) as blocked:
        adapter.command(request)
    assert blocked.value.filename == str(audit) and audit.read_text() == "existing receipt"
    (cwd / "workspace-file").touch()
    with pytest.raises(ValueError, match="empty isolated working directory"):
        adapter.command(request)


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux Landlock")
@pytest.mark.parametrize("shared", [False, True])
def test_antigravity_task_mcp_leaf_reads_frozen_attachments_under_landlock(
        scoped, mounted_resources, source_task_mcp, tmp_path, monkeypatch, shared):
    state, prepared, _ = scoped
    host = tmp_path / "account"
    host.mkdir()
    monkeypatch.setenv("HOME", str(host))
    decoy = tmp_path / "repo" / "workspace.txt"
    decoy.write_text("outside the frozen scope")
    mounts = {}
    if shared:
        repo, external = mounted_resources
        mounts = {"repo_view": repo, "external_artifacts": external}
        owner = tmp_path / "shared"
        manifest = owner / "manifest"
        chosen = workflows.prepare_manifest(state.root, "outer", "1.0.0", prepared["request"]["grant"], manifest)
        source = owner / "inputs" / "leaf"
        workflows.prepare_input_from_manifest(manifest, prepared["request"]["instance"], b"Review.", source, 30000,
            inventory_root=owner, manifest_digest=chosen["digest"])
        prepared = workflows.inspect_input(source, material=True)
        decoy = manifest / "manifest.json"
    expected_tools = ["grep", "list", "query", "read"] if shared else ["list", "read"]
    # Include the source interpreter in the platform runtime grants for the child.
    build = landlock.build_policy
    def with_interpreter(mode, *, extra_readonly_paths, **options):
        return build(mode, extra_readonly_paths=[*extra_readonly_paths, source_task_mcp], **options)
    monkeypatch.setattr(landlock, "build_policy", with_interpreter)
    fake = tmp_path / "agy"
    fake.write_text(f"""#!{sys.executable}
import asyncio, base64, hashlib, json, sys
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

def emit(kind, **fields):
    print(json.dumps({{"event": kind, "conversation_id": "test", kind: fields}}), flush=True)

def tool(name, output=None):
    extra = {{"tool_info": {{"name": "mcp_ergora_task_" + name, "output": output}}}} if output is not None else {{}}
    emit("step_update", step_type="tool", state="DONE", tool_name="mcp_ergora_task_" + name, **extra)

async def run():
    assert not list(Path.cwd().iterdir())
    cfg = Path.home() / ".gemini/config"
    server = json.loads((cfg / "mcp_config.json").read_bytes())["mcpServers"]["ergora_task"]
    scope, _, audit = server["args"][-3:]
    for path, mode in [(Path({str(decoy)!r}), "rb"), (Path(scope), "ab"),
                       (Path(audit).with_suffix(".other"), "xb"), (cfg / "hooks.json", "ab")]:
        try:
            with path.open(mode):
                raise AssertionError(f"Unexpected filesystem grant: {{path}}")
        except PermissionError:
            pass
    params = StdioServerParameters(command=server["command"], args=server["args"])
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        assert sorted(item.name for item in (await session.list_tools()).tools) == {expected_tools!r}
        if {shared!r}:
            assert not (await session.call_tool("grep", {{"literal": "Match"}})).is_error
            tool("grep")
            assert not (await session.call_tool("read", {{"path": "external/events"}})).is_error
            tool("read")
        listing = await session.call_tool("list", {{}})
        tool("list")
        digests = []
        for entry in json.loads(listing.content[0].text)["files"]:
            if entry["inlined_in_prompt"] or not entry.get("sources"):
                continue
            result = await session.call_tool("read", {{"path": entry["uri"]}})
            assert not result.is_error
            page = json.loads(result.content[0].text)
            data = base64.b64decode(page["content"]) if page["encoding"] == "base64" else page["content"].encode()
            assert hashlib.sha256(data).hexdigest() == entry["sha256"]
            digests.append(entry["sha256"])
            tool("read", result.content[0].text)
    return digests

assert json.loads(sys.stdin.readline())["event"] == "user"
emit("init", agent=sys.argv[sys.argv.index("--agent") + 1], cwd=str(Path.cwd()))
response = " ".join(asyncio.run(run()))
emit("result", conversation_id="test", status="SUCCESS", num_turns=1, response=response,
     structured_output={{"summary": "Reviewed", "decision": "approve", "artifacts": {{"response": response}}}})
""")
    fake.chmod(0o700)
    run = agent_runs.run_input(
        state, "demo", Path(prepared["path"]), timeout=30, mode="task-mcp",
        binding_override={"tool": "antigravity-cli", "executable": str(fake)}, allow_provider_switch=True,
        reason="Read the declared attachments", input_digest=prepared["digest"], **mounts,
    )
    assert run["status"] == "succeeded", run.get("error")
    scope = run["task_mcp"]["scope"]
    document = json.loads(Path(scope["path"]).read_bytes())
    assert all(("relative_path" if shared else "asset_path") in file for file in document["files"].values())
    receipt = run["task_mcp"]["native"]
    audit = Path(receipt["receipt"])
    assert run["task_mcp"]["preflight"]["initialized"]
    assert receipt == task_mcp.verify_native(audit, scope["sha256"]) and receipt["ready"]
    coverage = task_mcp.verify_reads(document, audit.read_bytes())["attachments"]
    assert coverage and all(item["covered_bytes"] == item["size"] for item in coverage.values())
    assert set(json.loads(Path(run["result"]).read_bytes())["artifacts"]["response"].split()) == {
        document["files"][uri]["sha256"] for uri in coverage
    }
    assert task_mcp.verify_cleanup(audit.read_bytes(), scope["sha256"])["state"] == "closed"
    assert decoy.is_file() and list(host.iterdir()) == []


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux Landlock")
@pytest.mark.parametrize("change", ["command", "scope-digest", "asset-link"])
def test_antigravity_task_mcp_refuses_unbound_files_before_launch(snapshot_scope, tmp_path, monkeypatch, change):
    prepared, run_id, path, _ = snapshot_scope
    path.unlink()
    adapter = AntigravityBackend({"tool": "antigravity-cli", "executable": sys.executable})
    digest = task_mcp.freeze(
        prepared, run_id, path, reference_input=True, max_response_bytes=adapter.max_task_mcp_response_bytes(),
    )["sha256"]
    cwd, protocol, account = (tmp_path / name for name in ("empty", "protocol", "account"))
    for directory in (cwd, protocol, account):
        directory.mkdir()
    monkeypatch.setenv("HOME", str(account))
    audit = protocol / "native.jsonl"
    server = task_mcp.launch({"path": str(path), "sha256": digest}, audit)
    if change == "command":
        server["command"] = "/bin/sh"
    elif change == "scope-digest":
        path.write_bytes(path.read_bytes() + b" ")
    else:
        entry = next(iter(json.loads(path.read_bytes())["files"].values()))
        asset = path.with_name(run_id + ".input") / "assets" / entry["asset_path"]
        target = asset.rename(tmp_path / "external-file")
        asset.symlink_to(target)
    with pytest.raises(ValueError, match="Task MCP scope launcher|digest mismatch|symlink"):
        adapter.command(Invocation("reviewer", "Inspect.", cwd, protocol, 10, None, "task-mcp", server))
    assert list(protocol.iterdir()) == [] and list(cwd.iterdir()) == []


def test_attachment_delivery_requires_continuous_actual_read_ranges(scoped, tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    _, _, scope = scoped
    audit = tmp_path / 'resource-ranges.jsonl'
    document = json.loads(Path(scope['path']).read_bytes())
    attachments = [uri for uri in document['files'] if uri.endswith(('attachment.txt', 'leaf.bin'))]

    async def exercise(stderr):
        async with (
            stdio_client(StdioServerParameters(**task_mcp.launch(scope, audit)), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            await session.list_tools()
            for uri in attachments:
                # Overlapping responses do not fill the missing byte at 3.
                for offset, size in ((0, 3), (0, 3), (4, 65536)):
                    response = await session.call_tool('read', {'path': uri, 'offset': offset, 'max_bytes': size})
                    assert not response.is_error
            with pytest.raises(ValueError, match='not completely read'):
                task_mcp.verify_reads(document, audit.read_bytes())
            for uri in attachments:
                response = await session.call_tool('read', {'path': uri, 'offset': 3, 'max_bytes': 1})
                assert not response.is_error
        return task_mcp.verify_reads(document, audit.read_bytes())

    with (tmp_path / "resource-ranges.stderr").open("w", encoding="utf-8") as stderr:
        coverage = asyncio.run(exercise(stderr))['attachments']
    assert coverage.keys() == set(attachments)
    assert all(item['size'] == item['covered_bytes'] for item in coverage.values())


@pytest.mark.parametrize("entry", ("cli", "http"))
def test_successful_model_cannot_substitute_for_missing_native_mcp_connection(scoped, monkeypatch, capsys, entry):
    state, prepared, _ = scoped
    async def preflight(*args):
        return {"initialized": True, "tools": ["list", "read"], "read_only_probe": "succeeded"}
    def model(*args, **kwargs):
        return {"status": "succeeded", "returncode": 0}
    monkeypatch.setattr(task_mcp, "probe", preflight)
    monkeypatch.setattr(agents, "invoke", model)
    if entry == "cli":
        assert main(["--home", str(state.root), "workflow", "run-input", "demo", prepared["path"], "--mode", "task-mcp"]) == 1
        run = json.loads(capsys.readouterr().out)
    else:
        client_module = pytest.importorskip("fastapi.testclient")
        from ergora.interfaces.web import create_app

        with client_module.TestClient(create_app(state.root), base_url="http://127.0.0.1",
                                      headers={"X-Ergora-Request": "1"}) as client:
            response = client.post("/api/projects/demo/composition-inputs/run", json={
                "directory": prepared["path"], "input_digest": prepared["digest"], "mode": "task-mcp",
            })
        assert response.status_code == 200, response.text
        run = response.json()
    assert run["policy"]["mode"] == "task-mcp"
    assert run["status"] == "failed" and run["finished"] and "receipt is missing" in run["error"]
    assert run == agent_runs.runs(State(state.root), "demo")[0]


def test_task_mcp_reports_missing_dependency_or_platform_before_a_model_call(monkeypatch):
    if sys.platform == "linux":
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
        expected = "optional dependency"
    else:
        expected = "requires Linux"
    with pytest.raises(ValueError, match=expected):
        task_mcp.check_available()


@pytest.mark.parametrize("backend", ["codex", "claude-code"])
@pytest.mark.parametrize("transport_failure", [True, False])
def test_native_transport_failure_cannot_be_hidden_by_a_valid_result_but_resource_rejection_can_recover(
        scoped, monkeypatch, capsys, backend, transport_failure):
    state, prepared, _ = scoped
    result = {"summary": "Review completed", "artifacts": {"response": "Evidence"}, "decision": "approve"}

    async def preflight(*args):
        return {"initialized": True, "tools": ["list", "read"], "read_only_probe": "succeeded"}

    def native(argv, cwd, output, *args, **kwargs):
        running = agent_runs.runs(state, "demo")[0]
        digest = running["task_mcp"]["scope"]["sha256"]
        audit = state.root / "runs" / (running["id"] + ".mcp-native.jsonl")
        audit.write_text(json.dumps({"scope_sha256": digest, "method": "tools/list", "success": True,
                                     "tools": ["list", "read"]}) + "\n", encoding="utf-8")
        # Shapes captured from the actual CLIs: both final results are valid.
        if backend == "codex":
            Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
            events = [{"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "ergora_task",
                "tool": "read", "status": "failed", "result": None if transport_failure else {
                    "content": [{"type": "text", "text": "Error executing tool read"}]},
                "error": {"message": "Transport closed"} if transport_failure else None}}]
        else:
            events = [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "call_1",
                    "name": "mcp__ergora_task__read", "input": {"path": "../forbidden"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "call_1",
                    "is_error": True, "content": "Connection closed" if transport_failure else "Error executing tool read"}]},
                 "tool_use_result": "Error: Connection closed" if transport_failure else {
                     "content": "Error: Error executing tool read", "_meta": {
                         "io.modelcontextprotocol/serverInfo": {"name": "ergora-task", "version": "1"}}}},
                {"type": "result", "is_error": False, "structured_output": result}]
        output.mkdir()
        (output / "stdout.txt").write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(task_mcp, "probe", preflight)
    monkeypatch.setattr(processes, "run", native)
    code = main(["--home", str(state.root), "workflow", "run-input", "demo", prepared["path"],
                 "--mode", "task-mcp", "--backend", backend])
    run = json.loads(capsys.readouterr().out)
    assert code == (1 if transport_failure else 0)
    assert run["status"] == ("failed" if transport_failure else "succeeded") and run["finished"]
    if transport_failure:
        assert "transport" in run["error"].lower() and not (Path(run["output"]) / "result.json").exists()
    else:
        assert json.loads(Path(run["result"]).read_text()) == result
    assert run == agent_runs.runs(State(state.root), "demo")[0]


def test_broken_optional_sdk_import_is_a_finished_failure_before_model_call(scoped, monkeypatch, capsys):
    state, prepared, _ = scoped
    original = builtins.__import__

    def imported(name, *args, **kwargs):
        if name == "mcp.client.stdio":
            raise ModuleNotFoundError("Injected missing SDK submodule")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", imported)
    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("Broken SDK must not call the model"))
    assert main(["--home", str(state.root), "workflow", "run-input", "demo", prepared["path"],
                 "--mode", "task-mcp"]) == 1
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == "failed" and run["finished"] and "working mcp 2.3.0" in run["error"]
    assert run == agent_runs.runs(State(state.root), "demo")[0]


@pytest.mark.parametrize("event", [
    {"type": "assistant", "message": {}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__ergora_task__read"}]}},
])
def test_malformed_native_stream_finishes_durably(scoped, monkeypatch, capsys, event):
    state, prepared, _ = scoped

    async def preflight(*args):
        return {"initialized": True, "tools": ["list", "read"]}

    def native(argv, cwd, output, *args, **kwargs):
        output.mkdir()
        result = {"type": "result", "is_error": False, "structured_output": {
            "summary": "claim", "artifacts": {"response": "claim"}, "decision": "approve"}}
        (output / "stdout.txt").write_text(json.dumps(event) + "\n" + json.dumps(result) + "\n", encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(task_mcp, "probe", preflight)
    monkeypatch.setattr(processes, "run", native)
    assert main(["--home", str(state.root), "workflow", "run-input", "demo", prepared["path"],
                 "--mode", "task-mcp", "--backend", "claude-code"]) == 1
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == "failed" and run["finished"] and "Invalid structured" in run["error"]
    assert not (Path(run["output"]) / "result.json").exists()
    assert run == agent_runs.runs(State(state.root), "demo")[0]


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_replaced_scope_links_and_fifo_fail_without_blocking(scoped, tmp_path, kind):
    _, _, scope = scoped
    target = Path(scope["path"])
    original = tmp_path / "original-scope.json"
    target.rename(original)
    if kind == "symlink":
        target.symlink_to(original)
    elif kind == "hardlink":
        os.link(original, target)
    else:
        os.mkfifo(target)
    # A process deadline also catches the old blocking FIFO open. The native
    # service uses this same installed module under isolated Python execution.
    program = ("from pathlib import Path;import sys;from ergora.agents.mcp import ResourceView\n"
               "try: ResourceView.load(Path(sys.argv[1]),sys.argv[2])\n"
               "except (OSError,ValueError): print('refused')\n"
               "else: print('accepted')\n")
    result = subprocess.run([sys.executable, "-I", "-c", program, str(target), scope["sha256"]],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0 and result.stdout.strip() == "refused", result.stderr


def test_interrupt_during_preflight_is_a_durable_cancelled_run(scoped, monkeypatch, capsys):
    state, prepared, _ = scoped

    async def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(task_mcp, "probe", interrupted)
    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("Interrupted preflight must not call the model"))
    assert main(["--home", str(state.root), "workflow", "run-input", "demo", prepared["path"],
                 "--mode", "task-mcp"]) == 1
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == "cancelled" and run["finished"]
    assert run == agent_runs.runs(State(state.root), "demo")[0]


@pytest.mark.parametrize("backend", ["codex", "claude-code"])
@pytest.mark.parametrize("mode", ["text-only", "task-mcp"])
def test_capability_check_has_complete_ceilings_and_resources_without_starting_a_run(scoped, monkeypatch, capsys, backend, mode):
    state, prepared, _ = scoped
    revision = state.project("demo")["revision"]

    def not_called(*args, **kwargs):
        pytest.fail("Admission must not freeze scope, probe servers or invoke a model")

    monkeypatch.setattr(task_mcp, "freeze", not_called)
    monkeypatch.setattr(task_mcp, "probe", not_called)
    monkeypatch.setattr(agents, "invoke", not_called)
    assert main(["--home", str(state.root), "workflow", "check-input", "demo", prepared["path"],
                 "--mode", mode, "--backend", backend, "--model", "selected-model", "--backend-reason", "Review diversity"]) == 0
    admission = json.loads(capsys.readouterr().out)
    policy = admission["policy"]
    assert admission["kind"] == "composition-admission" and admission["formal_execution_authorized"] is False
    assert admission["binding"] == {"tool": backend, "model": "selected-model"} and admission["backend_reason"] == "Review diversity"
    assert policy["requested_permissions"] == READ
    assert [item["path"] for item in policy["permission_ceilings"]] == ["supplied-grant", "root", "root/inner", "root/inner/review"]
    assert all(item["permissions"] == READ for item in policy["permission_ceilings"])
    capabilities = policy["capabilities"]
    assert capabilities["fixed_resource_read"]["status"] == ("enforced" if mode == "task-mcp" else "unsupported")
    assert capabilities["task_mcp"]["tools"] == (["list", "read"] if mode == "task-mcp" else [])
    assert all(capabilities[name]["status"] == "unsupported" for name in (
        "workspace_read", "write", "shell", "tool_network_origins", "external_mcp", "host_isolation"))
    if backend == "claude-code" and mode == "task-mcp":
        assert "OAuth/keychain are not read" in policy["authentication"]
    assert capabilities["backend_sandbox"]["status"] == ("advisory" if backend == "codex" else "unsupported")
    assert {source["instance"] for resource in admission["context"]["resources"] for source in resource["sources"]} == {
        "root", "root/inner", "root/inner/review"}
    assert all("text" not in resource for resource in admission["context"]["resources"])
    assert agent_runs.runs(state, "demo") == [] and not (state.root / "runs").exists()
    assert state.project("demo")["revision"] == revision


def test_list_marks_inlined_prompt_resources_vs_skill_attachments_matching_verify_reads(scoped, tmp_path):
    _, _, scope = scoped
    scope_doc = json.loads(Path(scope["path"]).read_text(encoding="utf-8"))
    view = task_mcp.ResourceView.load(Path(scope["path"]), scope["sha256"])
    listed = view.list()["files"]
    assert listed
    inlined = {item["uri"] for item in listed if item["inlined_in_prompt"] is True}
    attachments = {item["uri"] for item in listed if item["inlined_in_prompt"] is False}
    assert inlined and attachments
    assert inlined.isdisjoint(attachments)

    def _audit_for(document: dict, uris: set[str]) -> bytes:
        lines = [
            json.dumps({
                "scope_sha256": hashlib.sha256(json.dumps(document, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                "method": "tools/call",
                "success": True,
                "tool": "read",
                "read": {
                    "uri": uri,
                    "sha256": document["files"][uri]["sha256"],
                    "size": document["files"][uri]["size"],
                    "offset": 0,
                    "bytes": document["files"][uri]["size"],
                },
            })
            for uri in sorted(uris)
        ]
        return ("\n".join(lines) + "\n").encode("utf-8")

    # Reading only inlined_in_prompt=False URIs satisfies verify_reads() 1:1 without rereading inlined prompt text.
    verified = task_mcp.verify_reads(scope_doc, _audit_for(scope_doc, attachments))
    assert set(verified["attachments"]) == attachments
    assert {
        "definitions/workflow/outer/1.0.0/skills/outer-skill/attachment.txt",
        "definitions/workflow/inner/1.0.0/skills/inner-skill/attachment.txt",
        "definitions/agent/architecture-reviewer/1.0.0/skills/architecture-evidence/references/leaf.bin",
    } == attachments

    # Nested references/SKILL.md inside a Skill directory is NOT inlined in prompt.txt (unlike top-level SKILL.md).
    nested_scope = deepcopy(scope_doc)
    nested_uri = "definitions/agent/architecture-reviewer/1.0.0/skills/architecture-evidence/references/SKILL.md"
    nested_bytes = b"# Nested reference named SKILL.md\n"
    nested_scope["files"][nested_uri] = {
        "size": len(nested_bytes),
        "sha256": hashlib.sha256(nested_bytes).hexdigest(),
        "content_base64": base64.b64encode(nested_bytes).decode("ascii"),
        "sources": deepcopy(
            nested_scope["files"][
                "definitions/agent/architecture-reviewer/1.0.0/skills/architecture-evidence/references/leaf.bin"
            ]["sources"]
        ),
    }
    nested_raw = json.dumps(nested_scope, sort_keys=True).encode("utf-8")
    nested_path = tmp_path / "nested-skill-scope.json"
    nested_path.write_bytes(nested_raw)
    nested_view = task_mcp.ResourceView.load(nested_path, hashlib.sha256(nested_raw).hexdigest())
    nested_by_uri = {item["uri"]: item["inlined_in_prompt"] for item in nested_view.list()["files"]}
    assert nested_by_uri["definitions/agent/architecture-reviewer/1.0.0/skills/architecture-evidence/SKILL.md"] is True
    assert nested_by_uri[nested_uri] is False
    with pytest.raises(ValueError, match="references/SKILL.md"):
        task_mcp.verify_reads(nested_scope, _audit_for(nested_scope, attachments))
    nested_verified = task_mcp.verify_reads(nested_scope, _audit_for(nested_scope, attachments | {nested_uri}))
    assert set(nested_verified["attachments"]) == attachments | {nested_uri}

    # MCP server tool metadata also surfaces inlined_in_prompt guidance to models.
    tools = asyncio.run(task_mcp._build_server(view).list_tools())
    descriptions = {tool.name: tool.description or "" for tool in tools}
    assert "inlined_in_prompt=true" in descriptions["list"]
    assert "inlined_in_prompt=false" in descriptions["read"]


def test_check_input_cli_and_http_distinguish_omitted_vs_explicit_codex_config(scoped, tmp_path, monkeypatch, capsys):
    from fastapi.testclient import TestClient

    from ergora.interfaces.web import create_app

    state, prepared, _ = scoped
    ambient = tmp_path / "ambient-codex"
    ambient.mkdir()
    (ambient / "config.toml").write_text('model_provider = "ambient_custom"\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(ambient))

    explicit = tmp_path / "explicit-codex.toml"
    explicit.write_text(
        'model_provider = "explicit_gw"\n'
        '[model_providers.explicit_gw]\n'
        'base_url = "https://gw.example.test/v1"\n'
        'wire_api = "responses"\n'
        'supports_websockets = false\n'
        'env_key = "EXPLICIT_GW_KEY"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("EXPLICIT_GW_KEY", "secret-val-do-not-print")

    assert main(["--home", str(state.root), "workflow", "check-input", "demo", prepared["path"],
                 "--mode", "text-only", "--backend", "codex"]) == 0
    without_cfg_raw = capsys.readouterr().out
    without_cfg = json.loads(without_cfg_raw)

    assert main(["--home", str(state.root), "workflow", "check-input", "demo", prepared["path"],
                 "--mode", "text-only", "--backend", "codex", "--codex-config", str(explicit)]) == 0
    with_cfg_raw = capsys.readouterr().out
    with_cfg = json.loads(with_cfg_raw)

    assert without_cfg_raw != with_cfg_raw
    assert without_cfg["inference_routing"]["source"] == "default-ignore-user-config"
    assert without_cfg["inference_routing"]["ambient_model_provider"] == "ambient_custom"
    assert with_cfg["inference_routing"]["source"] == "explicit-codex-config"
    assert with_cfg["inference_routing"]["model_provider"] == "explicit_gw"
    assert with_cfg["inference_routing"]["supports_websockets"] is False
    assert with_cfg["inference_routing"]["env_key_configured"] is True
    assert "secret-val-do-not-print" not in with_cfg_raw

    # Web HTTP /composition-inputs/check exposes the exact same inference_routing diagnostics without mutating state.
    revision = state.project("demo")["revision"]
    with TestClient(
        create_app(state.root),
        base_url="http://127.0.0.1:8977",
        headers={"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"},
    ) as client:
        http_without = client.post(
            "/api/projects/demo/composition-inputs/check",
            json={"directory": prepared["path"], "input_digest": prepared["digest"], "backend": "codex"},
        )
        assert http_without.status_code == 200, http_without.text
        assert http_without.json()["inference_routing"] == without_cfg["inference_routing"]

        http_mcp = client.post("/api/projects/demo/composition-inputs/check", json={
            "directory": prepared["path"], "input_digest": prepared["digest"], "backend": "codex", "mode": "task-mcp",
        })
        assert http_mcp.status_code == 200, http_mcp.text
        assert http_mcp.json()["policy"]["mode"] == "task-mcp"
        http_with = client.post(
            "/api/projects/demo/composition-inputs/check",
            json={
                "directory": prepared["path"],
                "input_digest": prepared["digest"],
                "backend": "codex",
                "codex_config": str(explicit),
            },
        )
        assert http_with.status_code == 200, http_with.text
        assert http_with.json()["inference_routing"] == with_cfg["inference_routing"]
        assert "secret-val-do-not-print" not in http_with.text
    assert state.project("demo")["revision"] == revision


def _synthetic_read_scope() -> tuple[dict, str, str, int]:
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


def _valid_native_events(scope_sha: str, *, note: str = "ok") -> list[dict]:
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


def _valid_cleanup_events(scope_sha: str, *, note: str = "ok") -> list[dict]:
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


def _valid_read_events(uri: str, digest: str, size: int, *, note: str = "ok") -> list[dict]:
    return [
        {
            "method": "tools/call",
            "success": True,
            "tool": "read",
            "note": note,
            "read": {"uri": uri, "sha256": digest, "size": size, "offset": 0, "bytes": size},
        },
    ]


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_mcp_audit_verifiers_accept_unescaped_unicode_separators_in_strings(tmp_path: Path, newline: str):
    scope_sha = "a" * 64
    unicode_note = "line\u2028paragraph\u2029nel\u0085escaped\x0b\x0cend"

    native_raw = (
        newline.join(json.dumps(event, ensure_ascii=False) for event in _valid_native_events(scope_sha, note=unicode_note))
        + newline
    ).encode("utf-8")
    assert b"\xe2\x80\xa8" in native_raw and b"\xe2\x80\xa9" in native_raw and b"\xc2\x85" in native_raw
    audit_path = tmp_path / "native-unicode.jsonl"
    audit_path.write_bytes(native_raw)
    native = task_mcp.verify_native(audit_path, scope_sha)
    assert native["ready"] is True
    assert native["handshake_observed"] is True
    assert native["protocol_version"] == "2025-03-26"
    assert native["tools"] == ["list", "read"]
    assert native["receipt"] == str(audit_path)
    assert native["receipt_sha256"] == hashlib.sha256(native_raw).hexdigest()

    cleanup_raw = (
        newline.join(json.dumps(event, ensure_ascii=False) for event in _valid_cleanup_events(scope_sha, note=unicode_note))
        + newline
    ).encode("utf-8")
    cleanup = task_mcp.verify_cleanup(cleanup_raw, scope_sha)
    assert cleanup["state"] == "closed"
    assert cleanup["audit_sha256"] == hashlib.sha256(cleanup_raw).hexdigest()

    scope_doc, uri, digest, size = _synthetic_read_scope()
    reads_raw = (
        newline.join(
            json.dumps(event, ensure_ascii=False) for event in _valid_read_events(uri, digest, size, note=unicode_note)
        )
        + newline
    ).encode("utf-8")
    reads = task_mcp.verify_reads(scope_doc, reads_raw)
    assert reads["attachments"][uri] == {"sha256": digest, "size": size, "covered_bytes": size}


@pytest.mark.parametrize("separator", ["\r", "\x0b", "\x0c", "\u0085", "\u2028", "\u2029"])
def test_mcp_audit_verifiers_reject_non_lf_record_separators(tmp_path: Path, separator: str):
    scope_sha = "b" * 64
    scope_doc, uri, digest, size = _synthetic_read_scope()

    native_raw = (
        separator.join(json.dumps(event, ensure_ascii=False) for event in _valid_native_events(scope_sha)) + "\n"
    ).encode("utf-8")
    audit_path = tmp_path / "bad-sep-native.jsonl"
    audit_path.write_bytes(native_raw)
    with pytest.raises(ValueError):
        task_mcp.verify_native(audit_path, scope_sha)

    cleanup_raw = (
        separator.join(json.dumps(event, ensure_ascii=False) for event in _valid_cleanup_events(scope_sha)) + "\n"
    ).encode("utf-8")
    with pytest.raises(ValueError):
        task_mcp.verify_cleanup(cleanup_raw, scope_sha)

    read_pair = [
        {"method": "initialize", "success": True},
        *_valid_read_events(uri, digest, size),
    ]
    reads_raw = (separator.join(json.dumps(event, ensure_ascii=False) for event in read_pair) + "\n").encode("utf-8")
    with pytest.raises(ValueError):
        task_mcp.verify_reads(scope_doc, reads_raw)


def test_verify_native_reads_once_without_toctou_and_rejects_fs_hazards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    import ergora.storage.assets as storage_assets

    scope_sha = "c" * 64
    original_raw = (
        "\n".join(json.dumps(event) for event in _valid_native_events(scope_sha)) + "\n"
    ).encode("utf-8")
    audit_path = tmp_path / "native.jsonl"
    audit_path.write_bytes(original_raw)

    # Single-read TOCTOU check: mutate the file immediately after the single read and forbid Path.read_bytes/read_text.
    real_reader = storage_assets.read_regular_bytes
    read_calls = 0

    def spy_reader(path: Path, **kwargs):
        nonlocal read_calls
        read_calls += 1
        data = real_reader(path, **kwargs)
        audit_path.write_bytes(b'{"tampered": true}\n')
        return data

    monkeypatch.setattr(storage_assets, "read_regular_bytes", spy_reader)
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("verify_native must not call Path.read_bytes"))
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: pytest.fail("verify_native must not call Path.read_text"))

    receipt = task_mcp.verify_native(audit_path, scope_sha)
    assert read_calls == 1
    assert receipt["receipt_sha256"] == hashlib.sha256(original_raw).hexdigest()
    assert receipt["receipt_sha256"] != hashlib.sha256(b'{"tampered": true}\n').hexdigest()

    monkeypatch.undo()

    # Missing file preserves the expected missing-receipt error.
    with pytest.raises(ValueError, match="receipt is missing"):
        task_mcp.verify_native(tmp_path / "missing.jsonl", scope_sha)

    # Directory is rejected with ValueError.
    directory = tmp_path / "audit-dir"
    directory.mkdir()
    with pytest.raises(ValueError):
        task_mcp.verify_native(directory, scope_sha)

    # Oversized (> 1_000_000 bytes) audit is rejected across verify_native, verify_cleanup, and verify_reads.
    oversized_bytes = b'{"scope_sha256":"' + scope_sha.encode("ascii") + b'","pad":"' + (b"x" * 1_000_001) + b'"}\n'
    oversized_path = tmp_path / "oversized.jsonl"
    oversized_path.write_bytes(oversized_bytes)
    with pytest.raises(ValueError):
        task_mcp.verify_native(oversized_path, scope_sha)
    with pytest.raises(ValueError):
        task_mcp.verify_cleanup(oversized_bytes, scope_sha)
    scope_doc, _, _, _ = _synthetic_read_scope()
    with pytest.raises(ValueError):
        task_mcp.verify_reads(scope_doc, oversized_bytes)

    if os.name == "posix":
        # Symlink to valid audit file is refused without following.
        real_target = tmp_path / "real-audit.jsonl"
        real_target.write_bytes(original_raw)
        link_path = tmp_path / "symlink-audit.jsonl"
        link_path.symlink_to(real_target)
        with pytest.raises(ValueError):
            task_mcp.verify_native(link_path, scope_sha)

        # Dangling symlink is refused without following.
        dangling = tmp_path / "dangling-audit.jsonl"
        dangling.symlink_to(tmp_path / "nonexistent-target.jsonl")
        with pytest.raises(ValueError):
            task_mcp.verify_native(dangling, scope_sha)

        # FIFO is refused immediately without blocking.
        fifo_path = tmp_path / "fifo-audit.jsonl"
        os.mkfifo(fifo_path)
        with pytest.raises(ValueError):
            task_mcp.verify_native(fifo_path, scope_sha)

        # Unix domain socket (ENXIO on Linux open) translates to ValueError, matching pre-patch is_file().
        import socket
        import tempfile

        with tempfile.TemporaryDirectory(prefix="erg-mcp-sock-") as sock_dir:
            sock_path = Path(sock_dir) / "audit.sock"
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(str(sock_path))
                with pytest.raises(ValueError, match="receipt is missing or oversized"):
                    task_mcp.verify_native(sock_path, scope_sha)
            finally:
                sock.close()

    # Non-ENXIO OSError (e.g. EACCES) still propagates as OSError rather than being masked as missing.
    import errno

    def deny_read(path: Path, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(storage_assets, "read_regular_bytes", deny_read)
    with pytest.raises(PermissionError):
        task_mcp.verify_native(audit_path, scope_sha)


@pytest.mark.parametrize(
    "case,inject",
    [
        ("duplicate-key", lambda base: base[:-1] + ',"extra":1,"extra":2}\n'),
        ("nan", lambda base: base[:-1] + ',"metric":NaN}\n'),
        ("infinity", lambda base: base[:-1] + ',"metric":Infinity}\n'),
        ("neg-infinity", lambda base: base[:-1] + ',"metric":-Infinity}\n'),
        ("depth-bound-70", lambda base: base[:-1] + ',"nested":' + '{"a":' * 70 + "1" + "}" * 70 + "}\n"),
        ("recursion-depth-2000", lambda base: base[:-1] + ',"nested":' + '{"a":' * 2000 + "1" + "}" * 2000 + "}\n"),
    ],
)
def test_mcp_audit_verifiers_reject_strict_json_violations_on_otherwise_valid_audits(
    tmp_path: Path, case: str, inject,
):
    scope_sha = "d" * 64
    scope_doc, uri, digest, size = _synthetic_read_scope()

    native_lines = [json.dumps(event) for event in _valid_native_events(scope_sha)]
    bad_native_bytes = (native_lines[0] + "\n" + inject(native_lines[1])).encode("utf-8")
    audit_path = tmp_path / f"strict-native-{case}.jsonl"
    audit_path.write_bytes(bad_native_bytes)
    with pytest.raises(ValueError):
        task_mcp.verify_native(audit_path, scope_sha)

    cleanup_lines = [json.dumps(event) for event in _valid_cleanup_events(scope_sha)]
    bad_cleanup_bytes = (cleanup_lines[0] + "\n" + inject(cleanup_lines[1])).encode("utf-8")
    with pytest.raises(ValueError):
        task_mcp.verify_cleanup(bad_cleanup_bytes, scope_sha)

    read_line = json.dumps(_valid_read_events(uri, digest, size)[0])
    bad_read_bytes = inject(read_line).encode("utf-8")
    with pytest.raises(ValueError):
        task_mcp.verify_reads(scope_doc, bad_read_bytes)


@pytest.mark.parametrize(
    "case,mutate,expected_match",
    [
        ("blank-line", lambda raw: raw + b"\n", None),
        ("whitespace-only-line", lambda raw: raw + b"   \n", None),
        ("utf8-bom", lambda raw: b"\xef\xbb\xbf" + raw, None),
        ("bare-cr-at-eof", lambda raw: raw.removesuffix(b"\n") + b"\r", "non-LF record separator"),
        ("trailing-bare-cr-line", lambda raw: raw + b"\r", "non-LF record separator"),
        ("bare-cr-inside-json", lambda raw: raw.replace(b":", b":\r", 1), "non-LF record separator"),
        ("double-cr-before-lf", lambda raw: raw.removesuffix(b"\n") + b"\r\r\n", "non-LF record separator"),
        ("non-dict-list", lambda raw: b"[1, 2, 3]\n" + raw, "JSON objects"),
        ("non-dict-null", lambda raw: b"null\n" + raw, "JSON objects"),
        ("non-dict-string", lambda raw: b'"just-a-string"\n' + raw, "JSON objects"),
        ("invalid-utf8", lambda raw: raw + b"\xff\xfe\n", "valid UTF-8"),
    ],
)
def test_mcp_audit_verifiers_fail_closed_on_malformed_records(
    tmp_path: Path, case: str, mutate, expected_match: str | None,
):
    scope_sha = "d" * 64
    scope_doc, uri, digest, size = _synthetic_read_scope()

    valid_native = ("\n".join(json.dumps(event) for event in _valid_native_events(scope_sha)) + "\n").encode("utf-8")
    valid_cleanup = ("\n".join(json.dumps(event) for event in _valid_cleanup_events(scope_sha)) + "\n").encode("utf-8")
    valid_reads = ("\n".join(json.dumps(event) for event in _valid_read_events(uri, digest, size)) + "\n").encode(
        "utf-8",
    )

    baseline_path = tmp_path / f"valid-{case}.jsonl"
    baseline_path.write_bytes(valid_native)
    assert task_mcp.verify_native(baseline_path, scope_sha)["ready"] is True
    assert task_mcp.verify_cleanup(valid_cleanup, scope_sha)["state"] == "closed"
    assert uri in task_mcp.verify_reads(scope_doc, valid_reads)["attachments"]

    audit_path = tmp_path / f"bad-{case}.jsonl"
    audit_path.write_bytes(mutate(valid_native))
    with pytest.raises(ValueError, match=expected_match):
        task_mcp.verify_native(audit_path, scope_sha)
    with pytest.raises(ValueError, match=expected_match):
        task_mcp.verify_cleanup(mutate(valid_cleanup), scope_sha)
    with pytest.raises(ValueError, match=expected_match):
        task_mcp.verify_reads(scope_doc, mutate(valid_reads))


def test_mcp_audit_verifiers_reject_malformed_field_types(tmp_path: Path):
    scope_sha = "e" * 64
    one_byte_uri = "definitions/agent/demo/1.0.0/skills/demo-skill/references/one.txt"
    one_byte_digest = hashlib.sha256(b"x").hexdigest()
    scope_doc = {
        "files": {
            one_byte_uri: {
                "sha256": one_byte_digest,
                "size": 1,
                "sources": [{"uri": "definitions/agent/demo/1.0.0/skills/demo-skill"}],
            },
        },
    }

    # String "false" must not be treated as truthy success in verify_native.
    bad_native = tmp_path / "truthy-str.jsonl"
    bad_native.write_text(
        json.dumps({"scope_sha256": scope_sha, "method": "tools/list", "success": "false", "tools": ["list", "read"]})
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="tools/list did not succeed"):
        task_mcp.verify_native(bad_native, scope_sha)

    # Missing pid / non-dict identity must fail closed with ValueError (never KeyError/TypeError).
    for bad_cleanup in (
        [{"event": "started", "scope_sha256": scope_sha}, {"event": "closed", "scope_sha256": scope_sha}],
        [
            {"event": "started", "scope_sha256": scope_sha, "pid": True, "identity": {"pid": True}},
            {"event": "closed", "scope_sha256": scope_sha, "pid": True},
        ],
        [
            {"event": "started", "scope_sha256": scope_sha, "pid": 42, "identity": "not-a-dict"},
            {"event": "closed", "scope_sha256": scope_sha, "pid": 42},
        ],
    ):
        raw = ("\n".join(json.dumps(event) for event in bad_cleanup) + "\n").encode("utf-8")
        with pytest.raises(ValueError):
            task_mcp.verify_cleanup(raw, scope_sha)

    # Non-dict read payload, bool size (True == 1), or truthy string success must fail closed with ValueError.
    for bad_read in (
        {"method": "tools/call", "success": True, "tool": "read", "read": "not-a-dict"},
        {
            "method": "tools/call",
            "success": True,
            "tool": "read",
            "read": {"uri": one_byte_uri, "sha256": one_byte_digest, "size": True, "offset": 0, "bytes": 1},
        },
        {
            "method": "tools/call",
            "success": "false",
            "tool": "read",
            "read": {"uri": one_byte_uri, "sha256": one_byte_digest, "size": 1, "offset": 0, "bytes": 1},
        },
    ):
        raw = (json.dumps(bad_read) + "\n").encode("utf-8")
        with pytest.raises(ValueError):
            task_mcp.verify_reads(scope_doc, raw)


def test_verify_cleanup_rejects_forged_pid_and_identity_before_liveness_check(monkeypatch: pytest.MonkeyPatch):
    scope_sha = "f" * 64
    live_pid = os.getpid()
    live_identity = (
        processes.identity(live_pid)
        if sys.platform == "linux"
        else {"pid": live_pid, "start_ticks": "42", "boot_id": "00000000-0000-0000-0000-000000000000"}
    )
    boot_id = live_identity["boot_id"]

    def _encode(started_pid, identity, closed_pid) -> bytes:
        events = [
            {"event": "started", "scope_sha256": scope_sha, "pid": started_pid, "identity": identity},
            {"event": "closed", "scope_sha256": scope_sha, "pid": closed_pid},
        ]
        return ("\n".join(json.dumps(event) for event in events) + "\n").encode("utf-8")

    # Baseline on Linux proves the unmutated live identity really triggers the live-process refusal.
    if sys.platform == "linux":
        with pytest.raises(ValueError, match="still alive"):
            task_mcp.verify_cleanup(_encode(live_pid, live_identity, live_pid), scope_sha)

    forged_cases = [
        # Float pid variants on a live process must not bypass liveness check via int/float equality.
        ("float-identity-pid", live_pid, {**live_identity, "pid": float(live_pid)}, live_pid),
        ("float-closed-pid", live_pid, live_identity, float(live_pid)),
        ("float-started-pid", float(live_pid), live_identity, live_pid),
        ("float-all-pids", float(live_pid), {**live_identity, "pid": float(live_pid)}, float(live_pid)),
        # Bool pid variants for pid=1 (True == 1 in Python) must be rejected strictly.
        ("bool-identity-pid", 1, {"pid": True, "start_ticks": "0", "boot_id": boot_id}, 1),
        ("bool-closed-pid", 1, {"pid": 1, "start_ticks": "0", "boot_id": boot_id}, True),
        ("bool-started-pid", True, {"pid": 1, "start_ticks": "0", "boot_id": boot_id}, 1),
        # Non-positive pids must fail closed rather than falling through processes.identity() ValueError.
        ("zero-pid", 0, {"pid": 0, "start_ticks": "0", "boot_id": boot_id}, 0),
        ("negative-pid", -1, {"pid": -1, "start_ticks": "0", "boot_id": boot_id}, -1),
        # Truncated or malformed identities for a live PID must fail closed before liveness comparison.
        ("missing-start-ticks", live_pid, {"pid": live_pid, "boot_id": boot_id}, live_pid),
        ("missing-boot-id", live_pid, {"pid": live_pid, "start_ticks": live_identity["start_ticks"]}, live_pid),
        ("pid-only-identity", live_pid, {"pid": live_pid}, live_pid),
        ("non-numeric-start-ticks", live_pid, {**live_identity, "start_ticks": "abc"}, live_pid),
        ("empty-start-ticks", live_pid, {**live_identity, "start_ticks": ""}, live_pid),
        ("int-start-ticks", live_pid, {**live_identity, "start_ticks": int(live_identity["start_ticks"])}, live_pid),
        ("non-ascii-start-ticks", live_pid, {**live_identity, "start_ticks": "١٢٣"}, live_pid),
        ("leading-zero-start-ticks", live_pid, {**live_identity, "start_ticks": "0" + live_identity["start_ticks"]}, live_pid),
        ("empty-boot-id", live_pid, {**live_identity, "boot_id": ""}, live_pid),
        ("non-uuid-boot-id", live_pid, {**live_identity, "boot_id": "not-a-uuid"}, live_pid),
        ("uppercase-boot-id", live_pid, {**live_identity, "boot_id": "00000000-0000-0000-0000-00000000000A"}, live_pid),
        ("extra-identity-key", live_pid, {**live_identity, "extra": 1}, live_pid),
    ]

    # Prove every forged payload fails BEFORE processes.identity() is even probed.
    monkeypatch.setattr(
        processes,
        "identity",
        lambda pid: pytest.fail(f"verify_cleanup must reject forged pid/identity before probing /proc for {pid!r}"),
    )
    for case, started_pid, identity, closed_pid in forged_cases:
        with pytest.raises(ValueError) as exc_info:
            task_mcp.verify_cleanup(_encode(started_pid, identity, closed_pid), scope_sha)
        assert "still alive" not in str(exc_info.value), f"{case} unexpectedly reached liveness check"


@pytest.fixture
def snapshot_scope(scoped, tmp_path: Path):
    _, prepared, _ = scoped
    run_id = "a" * 32
    runs = tmp_path / "sym_case" / "runs"
    runs.mkdir(parents=True)
    snapshot = runs / f"{run_id}.input"
    shutil.copytree(prepared["path"], snapshot)
    prepared = {**prepared, "path": str(snapshot)}
    path = runs / f"{run_id}.scope.json"
    scope = task_mcp.freeze(prepared, run_id, path, reference_input=True)
    return prepared, run_id, path, scope["sha256"]


@pytest.mark.parametrize("operation", ["load", "read", "freeze"])
def test_snapshot_rejects_symlink_above_runs(scoped, snapshot_scope, operation: str):
    import errno

    prepared, run_id, path, digest = snapshot_scope
    view = task_mcp.ResourceView.load(path, digest)
    if operation == "load":
        # An inline scope has no asset reads that could mask an unsafe scope-file open.
        _, _, inline = scoped
        path.write_bytes(Path(inline["path"]).read_bytes())
        digest = inline["sha256"]
    elif operation == "freeze":
        path.unlink()

    case = path.parent.parent
    original = case.with_name("original_case")
    case.rename(original)
    case.symlink_to(original, target_is_directory=True)
    with pytest.raises(OSError) as exc_info:
        if operation == "load":
            task_mcp.ResourceView.load(path, digest)
        elif operation == "read":
            view.read(next(iter(view.contents)))
        else:
            task_mcp.freeze(prepared, run_id, path, reference_input=True)
    assert exc_info.value.errno in {errno.ELOOP, errno.ENOTDIR}


def test_snapshot_accepts_traverse_only_ancestor_above_runs(snapshot_scope):
    prepared, run_id, path, digest = snapshot_scope
    original = task_mcp.ResourceView.load(path, digest)
    uri = next(name for name in original.contents if name.endswith("/leaf.bin"))
    expected = original.read(uri)
    ancestor = path.parent.parent
    ancestor.chmod(0o111)
    try:
        view = task_mcp.ResourceView.load(path, digest)
        assert view.read(uri) == expected
        path.unlink()
        frozen = task_mcp.freeze(prepared, run_id, path, reference_input=True)
        assert frozen["sha256"] == digest
    finally:
        ancestor.chmod(0o700)


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux snapshot reads")
def test_snapshot_rejects_non_directory_ancestor(tmp_path: Path):
    ancestor = tmp_path / "not-a-directory"
    ancestor.touch()
    with pytest.raises(NotADirectoryError) as exc_info:
        task_mcp.ResourceView.load(ancestor / "runs" / "scope.json", "0" * 64)
    assert exc_info.value.filename == ancestor.name


@pytest.mark.parametrize("reference_input", [False, True])
def test_freeze_rejects_symlinked_assets(snapshot_scope, reference_input: bool):
    prepared, run_id, path, _ = snapshot_scope
    path.unlink()
    assets = Path(prepared["path"]) / "assets"
    original = assets.rename(assets.with_name("original-assets"))
    assets.symlink_to(original, target_is_directory=True)
    if reference_input:
        leaf = {"path": prepared["request"]["instance"], "resources": []}
        prepared = {**prepared, "composition": {"instances": [leaf]}}
        with pytest.raises(NotADirectoryError) as exc_info:
            task_mcp.freeze(prepared, run_id, path, reference_input=True)
        assert exc_info.value.filename == assets.name
    else:
        with pytest.raises(ValueError, match="real directory without symlinks"):
            task_mcp.freeze(prepared, run_id, path)
    assert not path.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux pinned audit reads")
def test_verify_native_rejects_symlinked_receipt_parent(tmp_path: Path):
    scope_sha = "c" * 64
    real_parent = tmp_path / "receipts"
    real_parent.mkdir()
    receipt = real_parent / "native.jsonl"
    receipt.write_text("".join(json.dumps(event) + "\n" for event in _valid_native_events(scope_sha)), encoding="utf-8")
    assert task_mcp.verify_native(receipt, scope_sha)["ready"]
    link = tmp_path / "linked-receipts"
    link.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(ValueError, match="Refusing symlink or non-directory ancestor"):
        task_mcp.verify_native(link / receipt.name, scope_sha)


def test_snapshot_scope_rejects_parent_traversal(snapshot_scope):
    _, _, path, digest = snapshot_scope
    with pytest.raises(ValueError, match="without traversal segments"):
        task_mcp.ResourceView.load(path.parent / ".." / "runs" / path.name, digest)


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux snapshot reads")
def test_snapshot_scope_rejects_drive_relative_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    path = Path("C:relative") / "scope.json"
    path.parent.mkdir()
    data = b"{}"
    path.write_bytes(data)
    with pytest.raises(ValueError, match="without traversal segments"):
        task_mcp.ResourceView.load(path, hashlib.sha256(data).hexdigest())


@pytest.mark.parametrize("kind", ["hardlink", "fifo", "symlink"])
def test_snapshot_rejects_replaced_asset_leaf(snapshot_scope, monkeypatch: pytest.MonkeyPatch, kind: str):
    import errno

    _, run_id, path, digest = snapshot_scope
    view = task_mcp.ResourceView.load(path, digest)
    uri = next(name for name in view.contents if name.endswith("/leaf.bin"))
    asset = path.with_name(f"{run_id}.input") / "assets" / view.document["files"][uri]["asset_path"]
    original = asset.rename(asset.with_name("original.bin"))
    if kind == "hardlink":
        os.link(original, asset)
    elif kind == "symlink":
        asset.symlink_to(original)
    else:
        os.mkfifo(asset)
        open_file = os.open

        def check_nonblocking(name: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if Path(name).name == asset.name:
                assert flags & os.O_NONBLOCK
            return open_file(name, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", check_nonblocking)

    if kind == "symlink":
        with pytest.raises(OSError) as read_error:
            view.read(uri)
        assert read_error.value.errno == errno.ELOOP
        with pytest.raises(OSError) as load_error:
            task_mcp.ResourceView.load(path, digest)
        assert load_error.value.errno == errno.ELOOP
    else:
        with pytest.raises(ValueError):
            view.read(uri)
        with pytest.raises(ValueError):
            task_mcp.ResourceView.load(path, digest)


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux snapshot reads and descriptor inspection")
def test_snapshot_scope_closes_descriptors_when_fdopen_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import errno

    path = tmp_path / "scope.json"
    path.write_bytes(b"{}")
    opened: list[int] = []

    def fail_fdopen(fd: int, mode: str, **kwargs: object) -> None:
        opened.append(fd)
        raise RuntimeError("injected fdopen failure")

    before = len(os.listdir("/proc/self/fd"))
    monkeypatch.setattr(os, "fdopen", fail_fdopen)
    for _ in range(5):
        with pytest.raises(RuntimeError, match="injected fdopen failure"):
            task_mcp.ResourceView.load(path, "0" * 64)
        with pytest.raises(OSError) as closed:
            os.fstat(opened[-1])
        assert closed.value.errno == errno.EBADF
    assert len(os.listdir("/proc/self/fd")) == before


@pytest.mark.parametrize("missing_flag", ["O_PATH", "O_DIRECTORY", "O_NOFOLLOW"])
def test_snapshot_scope_requires_linux_descriptors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  missing_flag: str):
    with monkeypatch.context() as platform:
        platform.setattr(sys, "platform", "linux")
        platform.delattr(os, missing_flag, raising=False)
        with pytest.raises(ValueError, match="require Linux no-follow directory descriptors"):
            task_mcp.ResourceView.load(tmp_path / "scope.json", "0" * 64)


def test_snapshot_block_reassembles_short_reads_and_rejects_eof(snapshot_scope, monkeypatch: pytest.MonkeyPatch):
    _, _, path, digest = snapshot_scope
    view = task_mcp.ResourceView.load(path, digest)
    uri = next(name for name in view.contents if name.endswith("/leaf.bin"))
    expected = view.read(uri)
    pread = os.pread

    def short_read(fd: int, count: int, offset: int) -> bytes:
        return pread(fd, min(count, 3), offset)

    monkeypatch.setattr(os, "pread", short_read)
    assert view.read(uri) == expected
    monkeypatch.setattr(os, "pread", lambda fd, count, offset: b"")
    with pytest.raises(ValueError, match="snapshot resource size changed"):
        view.read(uri)


@pytest.mark.parametrize("reference_input", [False, True])
def test_operator_evidence_read_pages_and_provenance(scoped, tmp_path, reference_input):
    state, direct, _ = scoped
    run_id = "b" * 32
    source = tmp_path / (run_id + ".input")
    raw = "证据\r\n".encode()
    evidence = (workflows.OperatorEvidence("metrics.txt", raw), workflows.OperatorEvidence("metrics.txt", b"second"),
                workflows.OperatorEvidence("metrics.txt", raw))
    request = direct["request"]
    workflows.prepare_input(state.root, "outer", "1.0.0", request["instance"], request["grant"], b"Read evidence.",
                            source, 30_000, operator_evidence=evidence)
    with pytest.raises(ValueError, match="through task-mcp"):
        agent_runs.check_input(state, "demo", source, mode="text-only")
    prepared = workflows.inspect_input(source, material=True)
    scope_path = tmp_path / (run_id + ".scope.json")
    scope = task_mcp.freeze(prepared, run_id, scope_path, reference_input=reference_input)
    view = task_mcp.ResourceView.load(scope_path, scope["sha256"])
    assert scope["input_digest"] == prepared["digest"]
    for ordinal, item in enumerate(evidence, 1):
        digest = hashlib.sha256(item.content).hexdigest()
        uri = f"operator-evidence/{ordinal:04d}/{digest}.txt"
        page = view.list("operator-evidence", offset=ordinal - 1, max_entries=1)
        assert page["next_offset"] == (ordinal if ordinal < len(evidence) else None)
        entry, = page["files"]
        assert entry == {"uri": uri, "selector": f"operator-evidence/{ordinal:04d}",
                         "size": len(item.content), "sha256": digest, "inlined_in_prompt": False,
                         "sources": [{"kind": "operator_evidence", "ordinal": ordinal, "name": item.name,
                                      "sha256": digest, "size": len(item.content)}]}
        assert view.read(uri)["content"].encode() == item.content
    first = view.list("operator-evidence")["files"][0]["uri"]
    split = view.read(first, max_bytes=1)
    assert split["encoding"] == "base64" and split["next_offset"] == 1
    tail = view.read(first, offset=1)
    assert tail["encoding"] == "base64" and tail["next_offset"] is None
    assert base64.b64decode(split["content"]) + base64.b64decode(tail["content"]) == raw
    with pytest.raises(ValueError, match="Unknown task resource"):
        view.read(first.replace("0001", "0004"))


def test_shared_inventory_preserves_three_complete_leaf_scopes(base, monkeypatch):
    from fixtures.workflow_support import definition, grant, imported, leaf

    state, agent, directory = base
    roles = ("first", "second", "third")
    imported(base, definition("panels", [leaf(role, agent) for role in roles]))
    owner = directory / "review"
    manifest = owner / "manifest"
    selected = workflows.prepare_manifest(state.root, "panels", "1.0.0", grant(), manifest)
    shared = [bytes([65 + i]) * size for i, size in enumerate([55_000] * 26 + [45_257])]
    publications = []
    write = workflows._publish_frozen_bytes

    def publish(path, data, **options):
        if path.parent == owner / "attachments":
            publications.append(len(data))
        return write(path, data, **options)

    monkeypatch.setattr(workflows, "_publish_frozen_bytes", publish)
    runs = directory / "runs"
    runs.mkdir()
    audits = []
    sizes = []
    legacy_bytes = 0
    for index, (role, unique_size) in enumerate(zip(roles, (1699, 2036, 1503), strict=True), 1):
        bodies = [*shared, b"!" * unique_size]
        evidence = tuple(workflows.OperatorEvidence("sample.txt", body) for body in bodies)
        task = b"Read every attachment."
        path = "root/" + role
        legacy = directory / ("full-" + role)
        workflows.prepare_input_from_manifest(manifest, path, task, legacy, 30_000, operator_evidence=evidence)
        legacy_snapshot = directory / ("full-run-" + role)
        shutil.copytree(legacy, legacy_snapshot)
        for full in (legacy, legacy_snapshot):
            legacy_bytes += sum(p.stat().st_size for p in (full / "assets/operator-evidence").rglob("*.txt"))
        prepared = owner / ("input-" + role)
        original = workflows.prepare_input_from_manifest(
            manifest, path, task, prepared, 30_000, operator_evidence=evidence,
            inventory_root=owner, manifest_digest=selected["digest"],
        )
        run_id = f"{index:032x}"
        snapshot = runs / (run_id + ".input")
        workflows.bind_input_inventory(snapshot, original)
        shutil.copytree(prepared, snapshot, copy_function=workflows.copy_input_member)
        reopened = workflows.inspect_input(snapshot, material=True)
        assert reopened["digest"] == original["digest"]
        assert reopened["prompt"].encode() == (legacy / "prompt.txt").read_bytes()
        scope_path = runs / (run_id + ".scope.json")
        scope = task_mcp.freeze(reopened, run_id, scope_path)
        view = task_mcp.ResourceView.load(scope_path, scope["sha256"])
        assert all(set(entry) == {"sha256", "size", "relative_path", "sources"} for entry in view.document["files"].values())
        assert {p.name for p in snapshot.iterdir()} == {p.name for p in prepared.iterdir()} == {
            "request.json", "task.txt", "prompt.txt",
        }
        entries = view.list("operator-evidence")["files"]
        assert len(entries) == 28
        events = []
        expected = {}
        for ordinal, (entry, body) in enumerate(zip(entries, bodies, strict=True), 1):
            digest = hashlib.sha256(body).hexdigest()
            uri = workflows.operator_evidence_uri(ordinal, digest)
            assert entry["uri"] == uri and entry["sources"][0]["ordinal"] == ordinal
            assert entry["sources"][0]["name"] == "sample.txt" and not entry["inlined_in_prompt"]
            expected[uri] = {"sha256": digest, "size": len(body), "covered_bytes": len(body)}
            offset = 0
            while offset < len(body):
                page = view.read(uri, offset=offset, max_bytes=20_000)
                data = page["content"].encode()
                assert data == body[offset:offset + 20_000]
                events.append(json.dumps({"scope_sha256": scope["sha256"], "method": "tools/call", "success": True,
                    "tool": "read", "read": {"uri": uri, "sha256": digest, "size": len(body),
                                             "offset": offset, "bytes": len(data)}}).encode())
                offset += len(data)
        audit = b"\n".join(events)
        assert task_mcp.verify_reads(view.document, audit)["attachments"] == expected
        with pytest.raises(ValueError, match="not completely read"):
            task_mcp.verify_reads(view.document, b"\n".join(events[:1] + events[2:]))
        with pytest.raises(ValueError, match="not completely read"):
            task_mcp.verify_reads(view.document, json.dumps({"scope_sha256": scope["sha256"], "method": "tools/call",
                                                           "success": True, "tool": "list"}).encode())
        if audits:
            with pytest.raises(ValueError, match="different task scope"):
                task_mcp.verify_reads(view.document, audits[-1])
        audits.append(audit)
        sizes.append(sum(row["covered_bytes"] for row in expected.values()))
    assert sizes == [1_476_956, 1_477_293, 1_476_760]
    stored = [p for p in (owner / "attachments").iterdir() if not p.name.startswith(".")]
    assert sorted(publications) == sorted(p.stat().st_size for p in stored)
    assert len(stored) == len(publications) == 30
    assert legacy_bytes == 2 * sum(sizes) == 8_862_018
    assert sum(publications) == 1_480_495
    assert sum(sizes) - sum(publications) == 2_950_514
    assert legacy_bytes - sum(publications) == 7_381_523


@pytest.fixture
def claim_scope(base):
    from fixtures.workflow_support import definition, grant, imported, leaf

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
    scope = task_mcp.freeze(workflows.inspect_input(snapshot, material=True), run_id, path)
    return owner, path, scope


def test_native_inventory_locator_rejects_escape_and_reads_absolute_receipts(claim_scope, tmp_path):
    import shutil

    owner, path, _ = claim_scope
    scope = json.loads(path.read_bytes())
    snapshot = path.with_name(scope["run_id"] + ".input")
    storage = tmp_path / "runs"
    storage.mkdir()
    native = storage / snapshot.name
    prepared = workflows.inspect_input(snapshot)
    shutil.copytree(snapshot, native)
    workflows.bind_input_inventory(native, prepared)
    locator = native.with_suffix(".inventory.json")
    location = json.loads(locator.read_bytes())
    assert location["root"] == "control:" + owner.relative_to(tmp_path).as_posix()
    original = {"root": str(owner), "input_digest": prepared["digest"]}

    def replace_location(record):
        locator.chmod(0o600)
        locator.write_text(json.dumps(record))
        locator.chmod(0o400)

    replace_location(original)
    view = task_mcp.ResourceView({**scope, "inventory_root": str(owner)}, scope=storage / path.name)
    assert view.read(view.list("operator-evidence")["files"][0]["uri"])["content"] == "the first"
    for relative in ("../" + owner.name, str(owner), "dir/../" + owner.name, r"C:\outside"):
        replace_location({**original, "root": "control:" + relative})
        with pytest.raises(ValueError, match="relative path"):
            workflows.inspect_input(native)
    if os.name != "nt":
        (tmp_path / "alias").symlink_to(owner, target_is_directory=True)
        replace_location({**original, "root": "control:alias"})
        with pytest.raises(ValueError, match="symlink"):
            workflows.inspect_input(native)


def test_reopened_scope_checks_original_leaf_and_verifies_replaced_pages(claim_scope):
    owner, path, scope = claim_scope
    view = task_mcp.ResourceView.load(path, scope["sha256"])
    first, second = view.list("operator-evidence")["files"]
    assert first["uri"] != second["uri"] and first["sha256"] != second["sha256"]
    assert view.read(first["uri"])["content"] == "the first"
    assert view.read(second["uri"])["content"] == "the other"
    for changed in ({"instance": "root/right"}, {"input_digest": "0" * 64},
                    {"files": {first["uri"]: view.document["files"][first["uri"]]}}):
        with pytest.raises(ValueError, match="authorized leaf|selected digest"):
            task_mcp.ResourceView({**view.document, **changed}, scope=path)
    body = owner / view.document["files"][first["uri"]]["relative_path"]
    body.chmod(0o600)
    body.unlink()
    body.write_bytes(b"the other")
    with pytest.raises(ValueError):
        view.read(first["uri"])
    with pytest.raises(ValueError):
        task_mcp.ResourceView.load(path, scope["sha256"])


@pytest.mark.skipif(sys.platform != "linux" or not importlib.util.find_spec("mcp"), reason="Native task MCP requires Linux and the SDK")
def test_claim_scope_serves_verified_bytes_over_sdk_stdio(claim_scope, tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    from ergora._paths import IMPORT_ROOT

    _, path, scope = claim_scope
    view = task_mcp.ResourceView.load(path, scope["sha256"])
    uri = view.list("operator-evidence")["files"][0]["uri"]
    typo = uri + "x"
    with pytest.raises(ValueError, match="Unknown task resource") as unknown:
        view.read(typo)
    assert repr(typo) in str(unknown.value) and "Call list()" in str(unknown.value)
    assert f"Closest available URI: {uri}" in str(unknown.value)
    audit = tmp_path / "audit.jsonl"
    config = task_mcp.launch(scope, audit)
    # Exercise this checkout even when the isolated interpreter has a different installed wheel.
    entry = "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('ergora.agents.mcp',run_name='__main__')"
    config["args"] = ["-I", "-c", entry, str(IMPORT_ROOT), *config["args"][3:]]

    async def read(stderr):
        async with (
            stdio_client(StdioServerParameters(**config), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            await session.list_tools()
            refused = await session.call_tool("read", {"path": typo})
            assert refused.is_error and isinstance(refused.content[0], TextContent)
            assert str(unknown.value) in refused.content[0].text
            listing = await session.call_tool("list", {"path": "operator-evidence"})
            assert isinstance(listing.content[0], TextContent)
            files = json.loads(listing.content[0].text)["files"]
            for row, body in zip(files, ("the first", "the other"), strict=True):
                result = await session.call_tool("read", {"path": row["uri"]})
                assert isinstance(result.content[0], TextContent)
                assert json.loads(result.content[0].text)["content"] == body

    with (tmp_path / "stdio.stderr").open("w", encoding="utf-8") as stderr:
        asyncio.run(read(stderr))
    assert task_mcp.verify_native(audit, scope["sha256"])["ready"]
    coverage = task_mcp.verify_reads(json.loads(path.read_bytes()), audit.read_bytes())
    assert len(coverage["attachments"]) == 2


def test_external_scope_slice_query_and_audit_over_stdio(scoped, tmp_path):
    import sqlite3
    from contextlib import closing

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    from ergora._paths import IMPORT_ROOT
    from ergora.evidence.mcp_cleanup import parse_audit_events
    from ergora.identity import canonical_sha256
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    _, prepared, _ = scoped
    root = tmp_path / "grant"
    root.mkdir()
    log = root / "large"
    width, size = 1 << 20, 128 << 20
    with log.open("wb") as stream:
        stream.truncate(size)
        stream.seek(width - 3)
        stream.write(b"across")
    with closing(sqlite3.connect(root / "profile")) as db:
        db.execute("CREATE TABLE durations(us INTEGER)")
        db.executemany("INSERT INTO durations VALUES (?)", [(3,), (21,)])
        db.commit()
    store = LocalReadOnlyArtifactStore()
    tables = tmp_path / "tables"
    grants = {}
    for name, media in (("profile", "application/vnd.sqlite3"), ("large", "text/plain")):
        handle = store.register(root, name, media_type=media, block_table_dir=tables, provenance={})
        grants["external/" + name] = {"handle": handle, "grant_root": str(root), "block_table_dir": str(tables)}
    path = tmp_path / "external.scope.json"
    scope = task_mcp.freeze(prepared, "b" * 32, path, external_artifacts=grants)
    document = json.loads(path.read_bytes())
    config = task_mcp.launch(scope, tmp_path / "audit")
    entry = "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('ergora.agents.mcp',run_name='__main__')"
    config["args"] = ["-I", "-c", entry, str(IMPORT_ROOT), *config["args"][3:]]
    sql = "SELECT max(us) AS slowest FROM durations"

    async def exercise(stderr):
        async with (
            stdio_client(StdioServerParameters(**config), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            assert sorted(t.name for t in (await session.list_tools()).tools) == ["list", "query", "read"]

            async def call(name, args):
                result = await session.call_tool(name, args)
                assert not result.is_error and isinstance(result.content[0], TextContent)
                return json.loads(result.content[0].text)

            listing = await call("list", {"path": "external"})
            assert listing["files"][0] == {"uri": "external/large", "kind": "external_artifact", "size": size,
                                           "sha256": grants["external/large"]["handle"]["sha256"],
                                           "media_type": "text/plain", "format_hint": None, "has_derived_index": False,
                                           "inlined_in_prompt": False}
            assert [r["uri"] for r in listing["files"]] == sorted(grants)
            args = {"path": "external/large", "offset": width - 3, "max_bytes": 6}
            page = await call("read", args)
            assert page["content"] == "across" and page["next_offset"] == width + 3
            result = await call("query", {"uri": "external/profile", "adapter": "sqlite_ro", "query": sql})
            assert result["result"] == {"columns": ["slowest"], "rows": [[21]], "truncated": False}
            receipt = result["receipt"]
            assert receipt["query_sha256"] == canonical_sha256(sql)
            assert receipt["output_sha256"] == canonical_sha256(result["result"])
            assert receipt["artifact_sha256"] == grants["external/profile"]["handle"]["sha256"]
            with log.open("r+b") as writer:
                writer.seek(width + 4)
                writer.write(b"!")
            assert (await session.call_tool("read", args)).is_error
            for row in (await call("list", {}))["files"]:
                if row["uri"] in document["files"] and not row["inlined_in_prompt"]:
                    await call("read", {"path": row["uri"]})
            return receipt

    with (tmp_path / "sdk.stderr").open("w", encoding="utf-8") as stderr:
        receipt = asyncio.run(exercise(stderr))
    raw = (tmp_path / "audit").read_bytes()
    events = parse_audit_events(raw, "Task MCP audit")
    delivery, = [e["read"] for e in events if e.get("read", {}).get("kind") == "external_artifact"]
    assert (delivery["offset"], delivery["bytes"], delivery["slice_sha256"]) == (
        width - 3, 6, hashlib.sha256(b"across").hexdigest())
    recorded, = [e for e in events if e.get("tool") == "query"]
    assert recorded["receipt"] == receipt
    with pytest.raises(ValueError, match="tools/list"):
        task_mcp.verify_native(tmp_path / "audit", scope["sha256"])
    native = task_mcp.verify_native(tmp_path / "audit", scope["sha256"], expected_tools=document["tools"])
    assert native["tools"] == ["list", "query", "read"]
    assert task_mcp.verify_cleanup(raw, scope["sha256"])["state"] == "closed"
    for key, value in (("output_sha256", "1" * 64), ("target", "derived_index"), ("output_bytes", True)):
        bad = {**recorded, "receipt": {**receipt, key: value}}
        if key != "output_sha256":
            bad["receipt_sha256"] = canonical_sha256(bad["receipt"])
        with pytest.raises(ValueError, match="receipt"):
            parse_audit_events(json.dumps(bad).encode(), "Task MCP audit")
    for field, value in (("uri", "external/missing"), ("artifact_sha256", "1" * 64)):
        forged = {**receipt, field: value}
        bad = {**recorded, "receipt": forged, "receipt_sha256": canonical_sha256(forged)}
        with pytest.raises(ValueError, match="fixed scope"):
            task_mcp.verify_reads(document, json.dumps(bad).encode())
    coverage = task_mcp.verify_reads(document, raw)["attachments"]
    assert coverage and not coverage.keys() & grants.keys()
    assert all(item["covered_bytes"] == item["size"] for item in coverage.values())


def test_external_grant_admission_and_query_attempt_quota(scoped, tmp_path, monkeypatch):
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    _, prepared, _ = scoped
    (tmp_path / "source").write_text("one\ntwo\n")
    handle = LocalReadOnlyArtifactStore().register(tmp_path, "source", media_type="text/plain", provenance={},
                                                 block_table_dir=tmp_path / "tables")
    descriptor = {"handle": handle, "grant_root": str(tmp_path), "block_table_dir": str(tmp_path / "tables")}
    path = tmp_path / "mounted.json"
    def freeze(grants):
        return task_mcp.freeze(prepared, "d" * 32, path, external_artifacts=grants)
    with pytest.raises(ValueError):
        freeze({f"external/{i}": descriptor for i in range(33)})
    with pytest.raises(ValueError, match="relative path"):
        freeze({"../source": descriptor})
    scope = freeze({"external/log": descriptor})
    monkeypatch.setattr(task_mcp, "_MAX_QUERIES", 2)
    def reopen():
        return task_mcp.ResourceView.load(path, scope["sha256"])
    with pytest.raises(ValueError, match="Unknown external"):
        reopen().query("unknown", "structured_filter", {"mode": "lines"})
    with pytest.raises(ValueError, match="Unsupported artifact adapter"):
        reopen().query("external/log", "unknown", {"mode": "lines"})
    for _ in range(2):
        assert reopen().query("external/log", "structured_filter", {"mode": "lines"})["result"]["matches"] == ["one", "two"]
    with pytest.raises(ValueError, match="count limit"):
        reopen().query("external/log", "structured_filter", {"mode": "lines"})


def test_external_descriptors_have_their_own_byte_budget(scoped, tmp_path, monkeypatch):
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    _, prepared, inline = scoped
    inline_bytes = Path(inline["path"]).stat().st_size
    (tmp_path / "events").write_bytes(b"event\n")
    handle = LocalReadOnlyArtifactStore().register(tmp_path, "events", media_type="text/plain",
                                                 block_table_dir=tmp_path / "tables", provenance={})
    descriptor = {"handle": handle, "grant_root": str(tmp_path), "block_table_dir": str(tmp_path / "tables")}
    grants = {"external/events": descriptor}
    path = tmp_path / "full-scope.json"
    from ergora.evidence import mcp_cleanup

    monkeypatch.setattr(mcp_cleanup, "MAX_INLINE_SCOPE_BYTES", inline_bytes)
    handle["provenance"]["note"] = ""
    handle["provenance"]["note"] = "x" * (mcp_cleanup.EXTERNAL_DESCRIPTOR_BYTES - len(json.dumps(grants).encode()))
    scope = task_mcp.freeze(prepared, "e" * 32, path, external_artifacts=grants)
    assert inline_bytes < path.stat().st_size <= task_mcp.MAX_SCOPE_BYTES
    view = task_mcp.ResourceView.load(path, scope["sha256"])
    assert view.query("external/events", "structured_filter", {"mode": "lines"})["result"]["matches"] == ["event"]
    handle["provenance"]["note"] += "x"
    with pytest.raises(ValueError, match="descriptor budget"):
        task_mcp.freeze(prepared, "f" * 32, tmp_path / "oversized.json", external_artifacts=grants)
    handle["provenance"].clear()
    handle["format_hint"] = "m" * task_mcp._PAGE_BYTES
    with pytest.raises(ValueError, match="list page"):
        task_mcp.freeze(prepared, "f" * 32, tmp_path / "oversized.json", external_artifacts=grants)


@pytest.fixture
def mounted_resources(scoped, tmp_path):
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    state, _, _ = scoped
    repo = Path(state.project("demo")["repo"])

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Tester",
                                        "-c", "user.email=tester@example.com", "-c", "commit.gpgsign=false", *args])

    (repo / "app").write_bytes(b"x" * 65535 + b"Match MATCH")
    (repo / "notes").write_bytes(b"match" * 150)
    (repo / "link").symlink_to(tmp_path)
    git("add", "app", "notes", "link")
    git("commit", "-qm", "Add files")
    git("update-index", "--add", "--cacheinfo", "160000," + git("rev-parse", "HEAD").decode().strip() + ",nested")
    git("commit", "-qm", "Record nested repository")
    commit = git("rev-parse", "HEAD").decode().strip()
    (repo / "notes").write_text("uncommitted change")
    view = task_mcp.materialize_repo_view(repo, commit, tmp_path / "snapshot")
    store = LocalReadOnlyArtifactStore()
    root, tables = tmp_path / "resources", tmp_path / "tables"
    root.mkdir()
    (root / "events").write_text("one\ntwo\n")
    handle = store.register(root, "events", media_type="text/plain", provenance={}, block_table_dir=tables)
    grants = {"external/events": {"handle": handle, "grant_root": str(root), "block_table_dir": str(tables)}}
    return view, grants


def test_frozen_repository_pages_search_limits_and_tampering(scoped, mounted_resources, tmp_path):
    _, prepared, _ = scoped
    repo, _ = mounted_resources
    scope = task_mcp.freeze(prepared, "b" * 32, tmp_path / "repo.scope.json", repo_view=repo)
    view = task_mcp.ResourceView.load(Path(scope["path"]), scope["sha256"])
    listing = view.list("repo", max_entries=1)
    item, = listing["files"]
    assert (item["uri"], item["kind"], item["commit"]) == ("repo/app", "repo_file", repo["commit"])
    assert [row["uri"] for row in view.list("repo", listing["next_offset"])["files"]] == ["repo/notes"]
    assert view.read("repo/app", 65535)["content"] == "Match MATCH"
    assert view.read("repo/notes")["content"] == "match" * 150
    assert set(repo["files"]) == {"app", "notes"}
    for bad in ("repo/link", "repo/nested", "repo/.git/config", "repo/../notes", repo["root"] + "/app"):
        with pytest.raises(ValueError):
            view.read(bad)
    hits, cursor = [], 0
    while cursor is not None:
        page = view.grep("match", ignore_case=True, cursor=cursor, max_scan_bytes=32770, max_hits=7)
        assert page["scanned_bytes"] <= 32770 and len(page["hits"]) <= 7
        assert len(json.dumps(page).encode()) <= 65536
        hits.extend((row["uri"], row["offset"]) for row in page["hits"])
        assert page["next_cursor"] is None or page["next_cursor"] > cursor
        cursor = page["next_cursor"]
    assert hits == [("repo/app", 65535), ("repo/app", 65541), *(("repo/notes", i * 5) for i in range(150))]
    assert len(view.grep("match")["hits"]) == 100
    for invalid in ({"max_hits": 101}, {"max_scan_bytes": (8 << 20) + 1}, {"cursor": -1}):
        with pytest.raises(ValueError):
            view.grep("match", **invalid)
    with pytest.raises(ValueError):
        task_mcp.freeze(prepared, "c" * 32, tmp_path / "bad.scope.json", repo_view={
            **repo, "files": {".Git/config": repo["files"]["app"]}})
    source = Path(repo["root"]) / "app"
    source.chmod(0o600)
    with source.open("r+b") as stream:
        stream.write(b"y")
    source.chmod(0o400)
    with pytest.raises(ValueError, match="block changed"):
        view.grep("y")
    with pytest.raises(ValueError, match="identity"):
        task_mcp.ResourceView.load(Path(scope["path"]), scope["sha256"])


def test_materialized_repo_selection_and_origin(scoped, mounted_resources, tmp_path):
    from ergora.identity import canonical_json_bytes, canonical_sha256

    state, prepared, _ = scoped
    original, _ = mounted_resources
    repository = Path(original["repository"])
    historical = subprocess.check_output(["git", "-C", str(repository), "rev-parse", "HEAD^"]).decode().strip()
    view = task_mcp.materialize_repo_view(repository, historical, tmp_path / "selected", paths=["notes"])
    assert view["files"].keys() == {"notes"} and view["commit"] == historical
    agent_runs.check_input(state, "demo", Path(prepared["path"]), repo_view=view)
    for changed in ({"commit": original["commit"]}, {"files": {}}, {"overlay_sha256": "e" * 64}, {"paths": []}):
        with pytest.raises(ValueError):
            agent_runs.check_input(state, "demo", Path(prepared["path"]), repo_view={**view, **changed})
    with pytest.raises(ValueError, match="no ordinary files"):
        task_mcp.materialize_repo_view(repository, historical, tmp_path / "absent", paths=["notes", "absent"])
    empty = task_mcp.materialize_repo_view(repository, historical, tmp_path / "empty", paths=[])
    assert empty["files"] == {}
    # Even a self-consistent local manifest must match the registered Git objects on admission.
    root = tmp_path / "unverified"
    root.mkdir()
    record = {k: v for k, v in view.items() if k != "materialization_sha256"}
    record.update(root=str(root), files=original["files"])
    fabricated = {**record, "materialization_sha256": canonical_sha256(record)}
    marker = task_mcp.repo_manifest_path(fabricated)
    marker.write_bytes(canonical_json_bytes(record))
    marker.chmod(0o400)
    with pytest.raises(ValueError, match="reserved Git objects"):
        agent_runs.check_input(state, "demo", Path(prepared["path"]), repo_view=fabricated)


def test_repository_publication_stays_in_pinned_parent(mounted_resources, tmp_path, monkeypatch):
    view, _ = mounted_resources
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    renamed = tmp_path / "original-parent"
    publish = task_mcp.rename_exclusive
    def moved(staged, destination, *, dir_fd):
        parent.rename(renamed)
        parent.mkdir()
        publish(staged, destination, dir_fd=dir_fd)
    monkeypatch.setattr(task_mcp, "rename_exclusive", moved)
    with pytest.raises(ValueError, match="changed during publication"):
        task_mcp.materialize_repo_view(Path(view["repository"]), view["commit"], parent / "snapshot", paths=["app"])
    assert not (parent / "snapshot").exists()
    assert (renamed / "snapshot/app").is_file()


def test_audit_limit_retains_capacity_and_close(tmp_path):
    from ergora.evidence.mcp_cleanup import MAX_AUDIT_BYTES, parse_audit_events

    path = tmp_path / "audit"
    with path.open("ab", buffering=0) as stream:
        writer = task_mcp._AuditWriter(stream, "a" * 64)
        writer.record(event="started")
        writer.record(method="tools/list", success=True, tools=["grep", "list", "read"])
        with pytest.raises(ValueError, match="capacity"):
            while True:
                writer.record(method="tools/call", tool="grep", success=True)
        with pytest.raises(ValueError, match="capacity"):
            writer.record(method="tools/call", tool="read", success=True)
        stream.write(writer.closed)
    raw = task_mcp.read_audit(path)
    assert len(raw) <= MAX_AUDIT_BYTES
    events = parse_audit_events(raw, "Task calls")
    assert [event["event"] for event in events[-2:]] == ["audit_capacity", "closed"]
    assert task_mcp.native_receipt(raw, path, "a" * 64, expected_tools=["grep", "list", "read"])["audit_capacity_reached"]


def test_grep_audit_capacity_closes_stdio(scoped, mounted_resources, source_task_mcp, tmp_path):
    from mcp.client.session import (
        CLIENT_CAPABILITIES_META_KEY,
        CLIENT_INFO_META_KEY,
        MODERN_PROTOCOL_VERSIONS,
        PROTOCOL_VERSION_META_KEY,
    )

    _, prepared, _ = scoped
    repo, _ = mounted_resources
    scope = task_mcp.freeze(prepared, "b" * 32, tmp_path / "grep.scope.json", repo_view=repo)
    audit = tmp_path / "grep.jsonl"
    # Reduce the ceiling in this child so a few real pages reach the terminal boundary.
    script = ("import sys; from pathlib import Path; from ergora.agents import mcp; "
              "mcp.MAX_AUDIT_BYTES=3200; mcp.serve(Path(sys.argv[1]),sys.argv[2],Path(sys.argv[3]))")
    import select

    with subprocess.Popen([sys.executable, "-I", "-c", script, scope["path"], scope["sha256"], str(audit)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        assert child.stdin is not None and child.stdout is not None
        try:
            for ordinal in range(16):
                params = {"_meta": {PROTOCOL_VERSION_META_KEY: MODERN_PROTOCOL_VERSIONS[-1],
                          CLIENT_INFO_META_KEY: {"name": "reader", "version": "1"}, CLIENT_CAPABILITIES_META_KEY: {}}}
                if ordinal:
                    params.update(name="grep", arguments={"literal": "MATCH", "max_hits": 1})
                request = {"jsonrpc": "2.0", "id": ordinal, "method": "tools/call" if ordinal else "tools/list",
                           "params": params}
                child.stdin.write(json.dumps(request).encode() + b"\n")
                child.stdin.flush()
                assert select.select([child.stdout], [], [], 10)[0], "Server blocked on an open client pipe"
                reply = child.stdout.readline()
                if not reply or "error" in json.loads(reply):
                    break
            assert child.wait(timeout=5) == 0
        finally:
            if child.poll() is None:
                child.kill()
    raw = task_mcp.read_audit(audit)
    assert len(raw) <= 3200 and b'"audit_capacity"' in raw and b'"tool": "grep"' in raw
    assert task_mcp.verify_cleanup(raw, scope["sha256"])["state"] == "closed"


@pytest.mark.parametrize("backend,event", [
    ("codex", {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "other", "tool": "read"}}),
    ("codex", {"type": "item.started", "item": {"type": "mcp_tool_call", "server": "ergora_task", "tool": "grep"}}),
    ("codex", {"type": "item.completed", "item": {"type": "command_execution"}}),
    ("claude-code", {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "1", "name": "Bash"}]}}),
    ("claude-code", {"type": "stream_event", "event": {"type": "content_block_start", "content_block": {
        "type": "server_tool_use", "name": "web_search", "id": "2"}}}),
])
def test_restricted_transcript_requires_granted_tools(scoped, tmp_path, backend, event):
    from ergora.agents.backends import for_binding

    _, _, scope = scoped
    config = task_mcp.launch(scope, tmp_path / "audit")
    request = Invocation("reviewer", "Review.", tmp_path, tmp_path, 10, {}, "task-mcp", config)
    result = {"summary": "Reviewed"}
    (tmp_path / "result.json").write_text(json.dumps(result))
    allowed = ({"type": "item.completed", "item": {"type": "agent_message"}} if backend == "codex" else
               {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "9", "name": "StructuredOutput"}]}})
    def transcript(events):
        (tmp_path / "stdout.txt").write_text("".join(json.dumps(e) + "\n" for e in [
            *events, {"type": "result", "structured_output": result}]))
    adapter = for_binding({"tool": backend})
    transcript([allowed])
    assert adapter.read_result(tmp_path, request) == result
    transcript([event, allowed])
    with pytest.raises(ValueError, match="outside the Task MCP grant"):
        adapter.read_result(tmp_path, request)
    for altered in ({"command": "other"}, {"env": {}}, {"args": config["args"] + ["extra"]}):
        with pytest.raises(ValueError, match="launcher"):
            task_mcp.launch_tools({**config, **altered})


@pytest.mark.parametrize(("external", "repository"), [(False, False), (True, False), (False, True), (True, True)])
def test_native_adapters_select_exact_frozen_operations(scoped, mounted_resources, tmp_path, monkeypatch, external, repository):
    from ergora.agents.backends import for_binding
    from ergora.data.drivers.deepseek import verify_mcp_tools

    _, prepared, _ = scoped
    repo, grants = mounted_resources
    scope = task_mcp.freeze(prepared, "b" * 32, tmp_path / "tools.json",
                            external_artifacts=grants if external else None, repo_view=repo if repository else None)
    expected = sorted(["list", "read"] + (["grep"] if repository else []) + (["query"] if external else []))
    cwd, protocol = tmp_path / "empty", tmp_path / "protocol"
    cwd.mkdir()
    protocol.mkdir()
    launch = task_mcp.launch(scope, protocol / "native.jsonl")
    invocation = Invocation("reviewer", "inspect", cwd, protocol, 10, None, "task-mcp", launch)
    codex, _ = for_binding({"tool": "codex"}).command(invocation)
    assert 'features.shell_tool=false' in codex
    assert "mcp_servers.ergora_task.enabled_tools=" + json.dumps(expected) in codex
    claude, _ = for_binding({"tool": "claude-code"}).command(invocation)
    assert claude[claude.index("--tools") + 1] == ""
    assert [name for name in claude if name.startswith("mcp__")] == ["mcp__ergora_task__" + t for t in expected]
    deepseek, _ = for_binding({"tool": "deepseek-harness", "python": sys.executable}).command(invocation)
    sdk = json.loads(Path(deepseek[-1]).read_bytes())
    assert sdk["task_tools"] == expected and sdk["task_mcp"] == launch
    for tool in ("list", "read", "query", "grep"):
        events = [{"type": "tool/call", "data": {"name": "mcp__ergora_task__" + tool, "callId": "call-1"}},
                  {"type": "tool/result", "data": {"message": {"toolCallId": "call-1"}}}]
        if tool in expected:
            verify_mcp_tools(events, sdk["task_tools"])
        else:
            with pytest.raises(ValueError, match="outside"):
                verify_mcp_tools(events, sdk["task_tools"])

    if landlock.probe_landlock().supported:
        monkeypatch.setenv("HOME", str(tmp_path / "account"))
        adapter = AntigravityBackend({"tool": "antigravity-cli", "executable": sys.executable})
        agy_scope = task_mcp.freeze(
            prepared, "b" * 32, tmp_path / "agy-tools.json",
            external_artifacts=grants if external else None, repo_view=repo if repository else None,
            max_response_bytes=adapter.max_task_mcp_response_bytes(),
        )
        agy_launch = task_mcp.launch(agy_scope, protocol / "agy-native.jsonl")
        agy_invocation = Invocation("reviewer", "inspect", cwd, protocol, 10, None, "task-mcp", agy_launch)
        try:
            argv, _ = adapter.command(agy_invocation)
            policy = json.loads(Path(argv[argv.index("--policy-json") + 1]).read_bytes())
            settings = json.loads(argv[argv.index("--settings") + 1])
            assert settings["permissions"]["allow"] == [f"mcp(ergora_task/{t})" for t in expected]
            cfg = Path(policy["workspace"]).parent / "home/.gemini/config"
            registry = json.loads((cfg / "mcp_config.json").read_bytes())["mcpServers"]["ergora_task"]
            assert registry["enabledTools"] == list(registry["tools"]) == expected
            hook = (cfg / "ergora-task-mcp-hook.py").read_text()
            for tool in ("query", "grep"):
                assert ("mcp_ergora_task_" + tool in hook) == (tool in expected)
            if repository:
                assert str(Path(repo["root"]) / "app") in policy["readonly_paths"]
            if external:
                assert registry["env"] == {"TMPDIR": str(Path(policy["workspace"]) / "tmp")}
                assert str(tmp_path / "resources/events") in policy["readonly_paths"]
                assert str(tmp_path / ("b" * 32 + ".queries")) in policy["writable_paths"]
                assert str(tmp_path) not in policy["writable_paths"]
        finally:
            adapter.cleanup_invocation(agy_invocation)


def test_preflight_stop_closes_the_original_server(scoped, source_task_mcp, tmp_path):
    _, _, scope = scoped
    audit = tmp_path / "stopped.jsonl"
    def stopped():
        return audit.exists() and audit.stat().st_size > 0
    with pytest.raises(ValueError, match="Parent stopped"):
        asyncio.run(task_mcp.probe(task_mcp.launch(scope, audit), tmp_path / "stderr",
                                   stop_requested=stopped, remaining=lambda: 10))
    assert task_mcp.verify_cleanup(task_mcp.read_audit(audit), scope["sha256"])["state"] == "closed"


def test_scoped_run_and_owner_readback_over_stdio(scoped, mounted_resources, tmp_path, monkeypatch, source_task_mcp):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    from ergora.autopilot import observer_input
    from ergora.evidence.mcp_cleanup import parse_audit_events

    state, prepared, inline = scoped
    repo, grants = mounted_resources
    baseline = tmp_path / "ordinary.scope.json"
    repeated = task_mcp.freeze(prepared, "a" * 32, baseline, external_artifacts=None, repo_view=None)
    assert baseline.read_bytes() == Path(inline["path"]).read_bytes() and repeated["sha256"] == inline["sha256"]
    before_prompt = (Path(prepared["path"]) / "prompt.txt").read_bytes()
    instance, parent = prepared["request"]["instance"], "d" * 32
    manifest, source = tmp_path / "manifest", tmp_path / "selected"
    workflows.prepare_manifest(state.root, "outer", "1.0.0", prepared["request"]["grant"], manifest)
    workflows.prepare_input_from_manifest(manifest, instance, b"Review the exact input.", source, 30000,
        input_origin="operator-supplied", leaf_envelope={"parent_run_id": parent, "instance": instance,
        "dispatch_round": 2, "inputs_extra": {}, "upstream": []})
    original = workflows.inspect_input(source, material=True)
    assert original["prompt"].encode() == before_prompt
    with pytest.raises(ValueError, match="text-only"):
        agent_runs.run_input(state, "demo", source, mode="text-only", repo_view=repo)
    with pytest.raises(ValueError, match="registered repository"):
        agent_runs.run_input(state, "demo", source, repo_view={**repo, "repository": str(tmp_path)})

    async def native(server, stderr):
        async with (
            stdio_client(StdioServerParameters(**server), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            listed_tools = {t.name: t for t in (await session.list_tools()).tools}
            assert sorted(listed_tools) == ["grep", "list", "query", "read"]
            grep_desc = (listed_tools["grep"].description or "").lower()
            assert "line" in grep_desc and "preview" in grep_desc

            async def call(tool, args):
                response = await session.call_tool(tool, args)
                block = response.content[0]
                assert isinstance(block, TextContent) and not response.is_error, block
                return json.loads(block.text)

            for item in (await call("list", {}))["files"]:
                if item.get("sources") and not item["inlined_in_prompt"]:
                    await call("read", {"path": item["uri"]})
            assert (await call("read", {"path": "repo/app", "offset": 65535}))["content"] == "Match MATCH"
            assert (await call("grep", {"literal": "MATCH"}))["hits"] == [
                {"uri": "repo/app", "offset": 65541, "line": 1, "preview": "..." + "x" * 149 + "Match MATCH"},
            ]
            assert (await call("query", {"uri": "external/events", "adapter": "structured_filter",
                                         "query": {"mode": "lines"}}))["result"]["matches"] == ["one", "two"]

    def invoke(*args, task_mcp, **kwargs):
        assert args[2].encode() == before_prompt
        with (tmp_path / "sdk.stderr").open("w") as stderr:
            asyncio.run(native(task_mcp, stderr))
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(agents, "invoke", invoke)
    run = agent_runs.run_input(state, "demo", source, external_artifacts=grants, repo_view=repo,
                               input_digest=original["digest"])
    assert run["status"] == "succeeded", run.get("error")
    grant = agent_runs.task_mcp_grant_digest(external_artifacts=grants, repo_view=repo)
    assert run["scope_grant_sha256"] == grant and run["native_input_sha256"] != original["digest"]
    assert run["policy"]["requested_mode"] is None and run["policy"]["effective_mode"] == "task-mcp"
    assert run["policy"]["capabilities"]["workspace_read"]["commit"] == repo["commit"]
    expected = {"input_digest": original["digest"], "instance": instance, "parent_run_id": parent,
                "dispatch_round": 2, "grant_sha256": grant}
    def verify(**changes):
        return agent_runs.verify_task_mcp_receipt(state, "demo", run["id"], **{**expected, **changes})
    verified = verify()
    observed = agent_runs.inspect_run(state, "demo", run["id"])
    leaf = next(item for item in original["composition"]["instances"] if item["path"] == instance)
    inventory = observer_input._resources(state, observed, leaf, run["id"], "task-mcp")
    assert verified["coverage"]["attachments"].keys() <= inventory.keys()
    assert verified["native"]["tools"] == ["grep", "list", "query", "read"]
    assert verified["cleanup"]["audit_sha256"] == verified["native"]["receipt_sha256"]
    assert verified["coverage"]["attachments"] and verified["cleanup"]["state"] == "closed"
    audit = Path(verified["native"]["receipt"])
    assert task_mcp.verify_native(audit, verified["scope_sha256"]) == verified["native"]
    for changes in ({"parent_run_id": "e" * 32}, {"dispatch_round": 3}, {"instance": "root/sibling"},
                    {"grant_sha256": agent_runs.task_mcp_grant_digest()}, {"input_digest": "1" * 64}):
        with pytest.raises(ValueError):
            verify(**changes)
    probe_audit = Path(run["task_mcp"]["preflight"]["receipt"]["receipt"])
    probe_raw = probe_audit.read_bytes()
    probe_audit.write_bytes(b"\n".join(probe_raw.splitlines()[:-1]) + b"\n")
    with pytest.raises(ValueError, match="closed lifecycle"):
        verify()
    probe_audit.write_bytes(probe_raw)
    raw = audit.read_bytes()
    events = parse_audit_events(raw, "Native operations")
    operations = [e["operation"] for e in events if e.get("method") == "tools/call"]
    assert {op["tool"] for op in operations} == {"list", "read", "query", "grep"}
    assert all(op["attempt"] == run["id"] and op["commit"] == repo["commit"] for op in operations)
    for op in operations:
        assert len(op["arguments_sha256"]) == len(op["output_sha256"]) == 64
    original_scope = json.loads(Path(run["task_mcp"]["scope"]["path"]).read_bytes())
    changed = deepcopy(events)
    next(e for e in changed if e.get("tool") == "grep")["operation"]["output_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="audit receipt"):
        task_mcp.verify_reads(original_scope, b"\n".join(json.dumps(e).encode() for e in changed))
    audit.write_bytes(raw[:raw.rfind(b"\n", 0, -1) + 1])
    with pytest.raises(ValueError, match="audit"):
        verify()
    audit.write_bytes(raw)
    (tmp_path / "resources/events").write_text("xne\ntwo\n")
    with pytest.raises(ValueError, match="changed"):
        verify()


def test_repository_search_resumes_at_scan_and_response_boundaries(scoped, tmp_path):
    state, prepared, _ = scoped
    root = tmp_path / "frozen"
    name = "/".join(["files" + "x" * 195] * 5)
    limit = 8 << 20
    data = b"." * (limit - 2) + b"Find" * 130
    repository = Path(state.project("demo")["repo"])
    git = ["git", "-C", str(repository), "-c", "user.email=test@example.org", "-c", "user.name=Tester",
           "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "commit", "--allow-empty", "-qm", "Initial"], check=True)
    commit = subprocess.check_output([*git, "rev-parse", "HEAD"]).decode().strip()
    blob = subprocess.check_output([*git, "hash-object", "-w", "--stdin"], input=data).decode().strip()
    repo = task_mcp.materialize_repo_view(repository, commit, root, paths=[name], overlay={name: blob})
    admitted = agent_runs.check_input(state, "demo", Path(prepared["path"]), repo_view=repo)
    assert admitted["policy"]["capabilities"]["workspace_read"]["overlay_sha256"] == repo["overlay_sha256"]
    denied = deepcopy(prepared)
    leaf = next(item for item in denied["composition"]["instances"] if item["path"] == prepared["request"]["instance"])
    leaf["permissions"]["read"].remove("workspace")
    path = tmp_path / "repo.json"
    with pytest.raises(ValueError, match="workspace read grant"):
        task_mcp.freeze(denied, "c" * 32, path, repo_view=repo)
    scope = task_mcp.freeze(prepared, "c" * 32, path, repo_view=repo)
    view = task_mcp.ResourceView.load(path, scope["sha256"])
    page = view.grep("find", ignore_case=True)
    assert not page["hits"] and 0 < page["scanned_bytes"] <= limit and page["next_cursor"] <= limit - 2
    offsets = []
    while page["next_cursor"] is not None:
        page = view.grep("find", ignore_case=True, cursor=page["next_cursor"])
        assert len(json.dumps(page, indent=2).encode()) <= 65536 and len(page["hits"]) < 100
        offsets.extend(hit["offset"] for hit in page["hits"])
    assert offsets == list(range(limit - 2, len(data), 4))


@pytest.mark.skipif(sys.platform != "linux", reason="Audited native Task MCP requires Linux")
def test_autopilot_owner_retains_spilled_context_and_pinned_tree(scoped, mounted_resources, tmp_path, monkeypatch, source_task_mcp):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from ergora.autopilot import engine, handoff

    state, _, _ = scoped
    repository = Path(state.project("demo")["repo"])
    view, _ = mounted_resources
    trace = repository / "trace.log"
    trace.write_bytes(b"a" * 65536 + b"end")
    config = {"project": "demo", "workflow": "inner", "goal": "Review frozen evidence",
              "budget": {"wall_seconds": 7200, "leaf_timeout_seconds": 5400},
              "inputs": {"context_files": [trace.name], "repo_view": {"commit": view["commit"], "paths": ["notes"]}}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(owner_receipts=True, auto_advance=False))
    spilled, = run["initial_context"]["context_files"]
    assert spilled["handle"]["size_bytes"] == trace.stat().st_size and "text" not in spilled
    assert run["admission"]["routes"][0]["effective_mode"] == "task-mcp"
    trace.unlink()

    async def read_resources(server, stderr):
        async with (
            stdio_client(StdioServerParameters(**server), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            assert sorted(item.name for item in (await session.list_tools()).tools) == ["grep", "list", "query", "read"]
            listing = await session.call_tool("list", {})
            for entry in json.loads(listing.content[0].text)["files"]:
                if entry.get("sources") and not entry["inlined_in_prompt"]:
                    assert not (await session.call_tool("read", {"path": entry["uri"]})).is_error
            for uri, offset, expected in ((spilled["uri"], 65536, "end"), ("repo/notes", 0, "match" * 150)):
                result = await session.call_tool("read", {"path": uri, "offset": offset})
                assert json.loads(result.content[0].text)["content"] == expected

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        assert 5300 < timeout <= 5400 and str(state.root) not in prompt
        assert spilled["uri"] in prompt and view["commit"] in prompt
        with (tmp_path / "client.stderr").open("w", encoding="utf-8", newline="\n") as stderr:
            asyncio.run(read_resources(task_mcp, stderr))
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        output.mkdir()
        raw = json.dumps({"summary": "Reviewed", "decision": "approve", "artifacts": {"response": "Approved"}}).encode()
        (output / "result.json").write_bytes(raw)
        return {"status": "succeeded", "returncode": 0, "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                "result_sha256": hashlib.sha256(raw).hexdigest()}

    monkeypatch.setattr(agents, "invoke", invoke)
    rid = run["run_id"]
    pending = engine.advance_run(State(state.root), rid)
    assert pending["status"] == "awaiting_acceptance", pending.get("stop_reason") or pending["node_states"]
    engine.decide_run(state, rid, "approve", engine.DecisionOptions(expected_decision_id=pending["pending_decision"]["decision_id"]))
    record = handoff.export_execution_handoff(state, rid, kind="development-work")
    original = handoff.inspect_handoff(State(state.root), rid, record["handoff_id"])
    receipt, = original["leaf_receipts"]
    assert receipt["grant_sha256"] == pending["node_states"]["root/review"]["grant_sha256"]
    audit = state.root / "runs" / (receipt["agent_run_id"] + ".mcp-native.jsonl")
    native = audit.read_bytes()
    audit.write_bytes(native.splitlines(keepends=True)[0])
    with pytest.raises(ValueError):
        handoff.inspect_handoff(State(state.root), rid, record["handoff_id"])
    audit.write_bytes(native)
    retained = state.root / "autopilot/runs" / rid / "artifacts" / spilled["uri"]
    retained.chmod(0o600)
    retained.write_bytes(b"b" * spilled["handle"]["size_bytes"])
    retained.chmod(0o400)
    with pytest.raises(ValueError, match="changed"):
        handoff.inspect_handoff(State(state.root), rid, record["handoff_id"])


@pytest.mark.skipif(sys.platform != "linux", reason="Native Task MCP requires Linux")
def test_processes_run_allows_clean_task_mcp_child_closed_event(scoped, tmp_path: Path, source_task_mcp):
    """Clean CLI exit gives a Task MCP descendant a short SIGTERM grace window to flush its closed event."""
    import textwrap

    _, _, scope = scoped
    scope_path = Path(scope["path"])
    scope_sha = scope["sha256"]
    audit_path = tmp_path / "run.mcp-native.jsonl"

    # Fake agent CLI: spawn real task-mcp server, run initialize + tools/list, then exit 0
    # immediately without waiting for the MCP child (mirroring codex exec exit timing).
    fake_cli = tmp_path / "fake_cli.py"
    fake_cli.write_text(
        textwrap.dedent(
            """\
            import json, os, subprocess, sys

            mcp_python, scope_path, scope_sha, audit_path = sys.argv[1:5]
            mcp_cmd = [mcp_python, "-I", "-m", "ergora.agents.mcp", scope_path, scope_sha, audit_path]
            child = subprocess.Popen(mcp_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert child.stdin is not None and child.stdout is not None
            def send(msg):
                child.stdin.write((json.dumps(msg) + "\\n").encode("utf-8"))
                child.stdin.flush()
            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "fake", "version": "1"}}})
            assert json.loads(child.stdout.readline().decode("utf-8"))["id"] == 1
            send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            resp = json.loads(child.stdout.readline().decode("utf-8"))
            assert resp["id"] == 2 and resp["result"]["tools"]
            # Leave stdin open via a background sleeper so the MCP child relies on SIGTERM grace, not just EOF.
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"], stdin=child.stdin)
            os._exit(0)
            """
        ),
        encoding="utf-8",
    )
    mcp_python = str(source_task_mcp / "bin" / "python")
    src_root = str(Path(task_mcp.__file__).resolve().parents[2])
    out_dir = tmp_path / "proc-out"
    result = processes.run([sys.executable, str(fake_cli), mcp_python, str(scope_path), scope_sha, str(audit_path)], tmp_path, out_dir, 30)
    assert result["status"] == "succeeded" and result["returncode"] == 0, (out_dir / "stderr.txt").read_text(encoding="utf-8")
    raw = audit_path.read_bytes()
    cleanup = task_mcp.verify_cleanup(raw, scope_sha)
    assert cleanup["state"] == "closed"
    receipt = task_mcp.verify_native(audit_path, scope_sha)
    assert receipt["ready"] is True

    # Also verify supervised=True in an isolated child process (to avoid mutating pytest's subreaper flag).
    sup_audit = tmp_path / "sup.mcp-native.jsonl"
    sup_out = tmp_path / "sup-out"
    sup_script = textwrap.dedent(
        """\
        import sys
        from pathlib import Path
        sys.path.insert(0, sys.argv[6])
        from ergora.runtime import processes
        res = processes.run(
            [sys.executable, sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]],
            Path(sys.argv[7]), Path(sys.argv[8]), None, supervised=True,
        )
        assert res["status"] == "succeeded" and res["returncode"] == 0, res
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", sup_script, str(fake_cli), mcp_python, str(scope_path), scope_sha, str(sup_audit), src_root, str(tmp_path), str(sup_out)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert task_mcp.verify_cleanup(sup_audit.read_bytes(), scope_sha)["state"] == "closed"

    # Non-zero exit still escalates immediately to SIGKILL (no grace delay) and kills SIGTERM-ignoring descendants.
    stubborn = tmp_path / "stubborn.py"
    stubborn.write_text(
        "import signal, subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    bad = processes.run([sys.executable, str(stubborn)], tmp_path, tmp_path / "bad-out", 10)
    assert bad["status"] == "failed" and bad["returncode"] == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Native Task MCP requires Linux")
def test_oversized_review_packet_spills_to_sealed_artifact_handle_readable_and_queryable_via_task_mcp(
    scoped, tmp_path: Path, monkeypatch, source_task_mcp,
):
    """A >2 MiB review packet spills oversized diff entries to sealed ArtifactHandles readable & queryable via Task MCP."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from ergora.autopilot import _store, engine, handoff
    from ergora.development.review import packets as review_packets

    state, _, _ = scoped
    repo = Path(state.project("demo")["repo"])
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    big_file = repo / "large_module.py"
    big_file.write_text("HEADER = 'base'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "large_module.py"], check=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, env=git_env)
    base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    # Build a >2.2 MiB diff (36+ 64 KiB chunks, exceeding the 32-attachment inline Task MCP ceiling).
    filler_line = "VALUE = '" + ("x" * 100) + "'\n"
    needle = "DEEP_SENTINEL_BUG_MARKER_2026 = 99991\n"
    body = (filler_line * 21_500) + needle + (filler_line * 100)
    assert len(body.encode("utf-8")) > 2_300_000
    big_file.write_text(body, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "large_module.py"], check=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "large-change"], check=True, env=git_env)
    head_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    req_file = tmp_path / "req.md"
    req_file.write_text("# Review Request\nFind the deep sentinel bug.\n", encoding="utf-8")
    packet_dir = tmp_path / "large-packet"
    review_packets.prepare(
        repo,
        repository_id="demo",
        base=base_sha,
        head=head_sha,
        requirements=req_file,
        destination=packet_dir,
        max_source_bytes=4_000_000,
    )

    # 1. Explicit mode=text-only still fails closed for an oversized (>2 MiB) packet.
    with pytest.raises(ValueError, match="exceed"):
        engine.start_run(
            state,
            raw_config={"project": "demo", "workflow": "inner", "goal": "Review large diff", "mode": "text-only"},
            options=engine.StartOptions(review_packet=packet_dir, auto_advance=False),
        )

    # 2. Omitting mode auto-upgrades to task-mcp and spills the >2.2 MiB diff to a sealed ArtifactHandle.
    run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": "inner", "goal": "Review large diff"},
        options=engine.StartOptions(review_packet=packet_dir, auto_advance=False),
    )
    assert run["admission"]["routes"][0]["mode"] == "task-mcp"
    spilled = run["initial_context"]["spilled_evidence"]
    assert len(spilled) == 1
    diff_item = spilled[0]
    assert diff_item["uri"] == "evidence/0000"
    assert diff_item["name"].endswith("-diff.patch")
    assert diff_item["size"] > 2_300_000
    assert diff_item["handle"]["sealed_readonly"] is True
    assert any(item["name"].endswith("-summary.md") for item in run["initial_context"]["evidence_files"])

    # 3. Real Task MCP server exposes both read() and query() over evidence/0000 (finding needle past 2 MiB).
    async def exercise_mcp(server, stderr):
        async with (
            stdio_client(StdioServerParameters(**server), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            tool_names = sorted(item.name for item in (await session.list_tools()).tools)
            assert tool_names == ["list", "query", "read"]
            listing = json.loads((await session.call_tool("list", {})).content[0].text)["files"]
            for entry in listing:
                if entry.get("sources") and not entry["inlined_in_prompt"]:
                    assert not (await session.call_tool("read", {"path": entry["uri"]})).is_error
            ev_entry = next(entry for entry in listing if entry["uri"] == "evidence/0000")
            assert ev_entry["size"] == diff_item["size"]
            head_page = json.loads((await session.call_tool("read", {"path": "evidence/0000", "offset": 0, "max_bytes": 512})).content[0].text)
            assert "large_module.py" in head_page["content"] and head_page["next_offset"] == 512
            q_res = await session.call_tool(
                "query",
                {
                    "uri": "evidence/0000",
                    "adapter": "structured_filter",
                    "query": {"mode": "regex", "pattern": "DEEP_SENTINEL_BUG_MARKER_2026"},
                },
            )
            assert not q_res.is_error, q_res.content
            q_payload = json.loads(q_res.content[0].text)
            assert q_payload["receipt"]["artifact_sha256"] == diff_item["handle"]["sha256"]
            assert any("DEEP_SENTINEL_BUG_MARKER_2026" in str(m) for m in q_payload["result"]["matches"])

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        assert "evidence/0000" in prompt and diff_item["handle"]["sha256"] in prompt
        with (tmp_path / "ev-client.stderr").open("w", encoding="utf-8", newline="\n") as stderr:
            asyncio.run(exercise_mcp(task_mcp, stderr))
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        output.mkdir()
        raw = json.dumps({"summary": "Found sentinel", "decision": "approve", "artifacts": {"response": "Approved"}}).encode()
        (output / "result.json").write_bytes(raw)
        return {
            "status": "succeeded",
            "returncode": 0,
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "result_sha256": hashlib.sha256(raw).hexdigest(),
        }

    monkeypatch.setattr(agents, "invoke", invoke)
    rid = run["run_id"]
    pending = engine.advance_run(State(state.root), rid)
    assert pending["status"] == "awaiting_acceptance", pending.get("stop_reason") or pending["node_states"]
    engine.decide_run(state, rid, "approve", engine.DecisionOptions(expected_decision_id=pending["pending_decision"]["decision_id"]))
    record = handoff.export_execution_handoff(state, rid, kind="development-work")
    assert handoff.inspect_handoff(State(state.root), rid, record["handoff_id"])

    # 4. Tampering one byte of the sealed spilled evidence or flipping sealed_readonly fails closed everywhere.
    run_dir = state.root / "autopilot/runs" / rid
    assert _store.external_context(run_dir, run["initial_context"], verify=True)
    bad_ctx = deepcopy(run["initial_context"])
    bad_ctx["spilled_evidence"][0]["handle"]["sealed_readonly"] = False
    with pytest.raises(ValueError, match="differs from its frozen source"):
        _store.external_context(run_dir, bad_ctx, verify=True)
    with pytest.raises(ValueError, match="malformed|handle object"):
        _store.external_context(run_dir, {**run["initial_context"], "spilled_evidence": ["bad"]}, verify=True)
    spilled_path = run_dir / "artifacts/evidence/0000"
    spilled_path.chmod(0o600)
    data = bytearray(spilled_path.read_bytes())
    data[0] ^= 0x01
    spilled_path.write_bytes(bytes(data))
    spilled_path.chmod(0o400)
    with pytest.raises(ValueError, match="changed|digest"):
        _store.external_context(run_dir, run["initial_context"], verify=True)
    with pytest.raises(ValueError, match="changed|digest"):
        handoff.inspect_handoff(State(state.root), rid, record["handoff_id"])


def _install_fan_in_workflow(state: State, tmp_path: Path, name: str) -> tuple[str, str]:
    source = tmp_path / f"{name}-agent"
    shutil.copytree(EXAMPLES / "agents/architecture-reviewer", source)
    doc = json.loads((source / "agent.json").read_text(encoding="utf-8"))
    doc["id"] = f"{name}-reviewer"
    doc["roles"] = ["planner", "reviewer"]
    doc["resources"] = [r for r in doc["resources"] if r["kind"] != "skill"]
    (source / "agent.json").write_text(json.dumps(doc), encoding="utf-8")
    agent = agent_definitions.import_bundle(state, source)
    ref = {"kind": "agent", "id": agent["definition"]["id"], "version": "1.0.0", "digest": agent["digest"]}
    wf_dir = tmp_path / f"{name}-wf"
    wf_dir.mkdir()
    nodes = [
        {"id": "spec-a", "ref": ref, "role": "planner", "permissions": deepcopy(READ),
         "depends_on": [], "inputs": {"task": {"input": "task"}}},
        {"id": "spec-b", "ref": ref, "role": "planner", "permissions": deepcopy(READ),
         "depends_on": [], "inputs": {"task": {"input": "task"}}},
        {"id": "synth", "ref": ref, "role": "reviewer", "permissions": deepcopy(READ),
         "depends_on": ["spec-a", "spec-b"], "inputs": {"task": {"input": "task"}}},
    ]
    (wf_dir / "workflow.json").write_text(json.dumps({
        "schema_version": 1, "id": name, "version": "1.0.0", "description": "Fan-in spill test workflow",
        "permissions": READ, "limits": LIMITS, "inputs": ["task"],
        "outputs": {"result": {"node": "synth", "output": "result"}}, "nodes": nodes, "resources": [],
    }), encoding="utf-8")
    wf = workflows.import_bundle(state, wf_dir)
    return name, wf["digest"]


@pytest.mark.skipif(sys.platform != "linux", reason="Native Task MCP requires Linux")
@pytest.mark.parametrize("owner_receipts", [True, False])
def test_task_mcp_spills_oversized_upstream_leaf_responses_and_verifies_cold(
    scoped, tmp_path: Path, monkeypatch, source_task_mcp, owner_receipts: bool,
):
    """Oversized multi-specialist upstream outputs spill to sealed ArtifactHandles in task-mcp mode."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from ergora.autopilot import _agent_receipts, engine, handoff, observer_input

    state, _, _ = scoped
    wf_id, wf_digest = _install_fan_in_workflow(state, tmp_path, f"fanin-{'owner' if owner_receipts else 'std'}")
    filler = "Analysis finding line " + ("z" * 80) + "\n"
    spec_a_body = "# Kernel Specialist\n" + (filler * 460) + "SENTINEL_ALPHA_KERNEL_OPT = 42\n"
    spec_b_body = "# Memory Specialist\n" + (filler * 450) + "SENTINEL_BETA_MEMORY_OPT = 99\n"
    assert len(spec_a_body.encode("utf-8")) > 46_000 and len(spec_b_body.encode("utf-8")) > 45_000

    observed_synth: dict[str, object] = {}

    async def exercise_synth_mcp(server, stderr):
        async with (
            stdio_client(StdioServerParameters(**server), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            tool_names = sorted(item.name for item in (await session.list_tools()).tools)
            assert tool_names == ["list", "query", "read"]
            listing = json.loads((await session.call_tool("list", {"path": "upstream"})).content[0].text)["files"]
            assert len(listing) >= 1
            uris = [entry["uri"] for entry in listing]
            observed_synth["uris"] = uris
            found_alpha = False
            for entry in listing:
                uri = entry["uri"]
                assert uri.startswith("upstream/run-") and uri.endswith(".md")
                page = json.loads((await session.call_tool("read", {"path": uri, "offset": 0, "max_bytes": 512})).content[0].text)
                assert page["content"] and page["next_offset"] == 512
                q_res = await session.call_tool(
                    "query",
                    {
                        "uri": uri,
                        "adapter": "structured_filter",
                        "query": {"mode": "regex", "pattern": "SENTINEL_ALPHA_KERNEL_OPT"},
                    },
                )
                assert not q_res.is_error, q_res.content
                q_payload = json.loads(q_res.content[0].text)
                assert q_payload["receipt"]["artifact_sha256"] == entry["sha256"]
                if any("SENTINEL_ALPHA_KERNEL_OPT" in str(m) for m in q_payload["result"]["matches"]):
                    found_alpha = True
            assert found_alpha

    async def touch_mcp(server, stderr):
        async with (
            stdio_client(StdioServerParameters(**server), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            await session.list_tools()

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        if "Target Leaf: root/spec-a" in prompt:
            with (tmp_path / f"spec-a-{owner_receipts}.stderr").open("w", encoding="utf-8", newline="\n") as stderr:
                asyncio.run(touch_mcp(task_mcp, stderr))
            raw = json.dumps({"summary": "Kernel specialist findings", "artifacts": {"response": spec_a_body}}).encode()
        elif "Target Leaf: root/spec-b" in prompt:
            with (tmp_path / f"spec-b-{owner_receipts}.stderr").open("w", encoding="utf-8", newline="\n") as stderr:
                asyncio.run(touch_mcp(task_mcp, stderr))
            raw = json.dumps({"summary": "Memory specialist findings", "artifacts": {"response": spec_b_body}}).encode()
        else:
            assert "Target Leaf: root/synth" in prompt
            assert len(prompt.encode("utf-8")) <= 65_536
            assert "Verified Response Spilled to Task MCP" in prompt
            assert "SENTINEL_ALPHA_KERNEL_OPT" not in prompt
            observed_synth["prompt_bytes"] = len(prompt.encode("utf-8"))
            with (tmp_path / f"synth-{owner_receipts}.stderr").open("w", encoding="utf-8", newline="\n") as stderr:
                asyncio.run(exercise_synth_mcp(task_mcp, stderr))
            raw = json.dumps({
                "summary": "Synthesized both specialists", "decision": "approve",
                "artifacts": {"response": "Approved synthesis after reading spilled upstream artifacts."},
            }).encode()
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        output.mkdir()
        (output / "result.json").write_bytes(raw)
        (output / "stdout.txt").write_bytes(b"")
        return {
            "status": "succeeded",
            "returncode": 0,
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "result_sha256": hashlib.sha256(raw).hexdigest(),
        }

    monkeypatch.setattr(agents, "invoke", invoke)
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo", "workflow": wf_id, "goal": "Synthesize large specialist reports",
            "mode": "task-mcp", "budget": {"max_prompt_bytes": 65_536},
            "auto_accept": not owner_receipts,
        },
        options=engine.StartOptions(owner_receipts=owner_receipts),
    )
    rid = run["run_id"]
    if owner_receipts:
        assert run["status"] == "awaiting_acceptance", run.get("stop_reason") or run["node_states"]
        run = engine.decide_run(
            state, rid, "approve",
            engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]),
        )
    assert run["status"] == "completed", run.get("stop_reason") or run["node_states"]
    assert observed_synth.get("uris")

    # Cold verification succeeds across handoff, observer_input, and _agent_receipts.
    record = handoff.export_execution_handoff(state, rid, kind="development-work")
    assert handoff.inspect_handoff(State(state.root), rid, record["handoff_id"])
    observed = observer_input.read(State(state.root), "demo", rid, wf_digest)
    assert observed["run"] == rid

    # 1-byte tamper on the spilled upstream artifact fails closed everywhere.
    run_dir = state.root / "autopilot/runs" / rid
    spilled_files = sorted((run_dir / "artifacts/upstream").glob("run-*.md"))
    assert spilled_files
    spilled_path = spilled_files[0]
    spilled_path.chmod(0o600)
    data = bytearray(spilled_path.read_bytes())
    data[0] ^= 0x01
    spilled_path.write_bytes(bytes(data))
    spilled_path.chmod(0o400)
    synth_leaf = next(leaf for leaf in run["leaves"] if leaf["path"] == "root/synth")
    with pytest.raises(ValueError, match="changed|digest"):
        _agent_receipts.verify_agent_leaf(State(state.root), run, synth_leaf)
    with pytest.raises(ValueError, match="changed|digest"):
        handoff.inspect_handoff(State(state.root), rid, record["handoff_id"])
    with pytest.raises(ValueError, match="changed|digest"):
        observer_input.read(State(state.root), "demo", rid, wf_digest)


@pytest.mark.skipif(sys.platform != "linux", reason="Native Task MCP requires Linux")
def test_text_only_and_manifest_overflow_fail_closed_without_spilling(scoped, tmp_path: Path, monkeypatch, source_task_mcp):
    """text-only mode and sub-manifest prompt ceilings still fail closed with PromptCapacityError."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from ergora.autopilot import _dispatch, engine

    state, _, _ = scoped
    wf_id, _ = _install_fan_in_workflow(state, tmp_path, "fanin-failclosed")
    big_body = "Finding " + ("q" * 45_000)

    async def touch_mcp(server, stderr):
        async with (
            stdio_client(StdioServerParameters(**server), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            await session.list_tools()

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp=None, **kwargs):
        if task_mcp is not None:
            with (tmp_path / f"fc-{output.name}.stderr").open("w", encoding="utf-8", newline="\n") as stderr:
                asyncio.run(touch_mcp(task_mcp, stderr))
        raw = json.dumps({"summary": "Big specialist output", "artifacts": {"response": big_body}}).encode()
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        output.mkdir()
        (output / "result.json").write_bytes(raw)
        (output / "stdout.txt").write_bytes(b"")
        return {
            "status": "succeeded",
            "returncode": 0,
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "result_sha256": hashlib.sha256(raw).hexdigest(),
        }

    monkeypatch.setattr(agents, "invoke", invoke)
    # 1. text-only never spills and fails closed on upstream prompt capacity overflow.
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo", "workflow": wf_id, "goal": "Overflow in text-only",
            "mode": "text-only", "budget": {"max_prompt_bytes": 65_536}, "auto_accept": True,
        },
    )
    assert run["status"] == "failed"
    assert "prompt limit" in (run.get("stop_reason") or "").lower()
    assert not (state.root / "autopilot/runs" / run["run_id"] / "artifacts/upstream").exists()

    # 2. task-mcp where even compact manifest cannot fit leaves zero spilled files and fails closed.
    probe_run = engine.start_run(
        state,
        raw_config={
            "project": "demo", "workflow": wf_id, "goal": "Tight manifest ceiling check",
            "mode": "task-mcp", "budget": {"max_prompt_bytes": 65_536}, "auto_accept": True,
        },
        options=engine.StartOptions(auto_advance=False),
    )
    composition = workflows.inspect_manifest(
        state.root / "autopilot/runs" / probe_run["run_id"] / "manifest", material=True,
    )["composition"]
    synth_leaf = next(leaf for leaf in probe_run["leaves"] if leaf["path"] == "root/synth")
    base_bytes = _dispatch.compute_leaf_prompt_budget(probe_run, composition, synth_leaf)["base_compiled_bytes"]
    tight_run = engine.start_run(
        state,
        raw_config={
            "project": "demo", "workflow": wf_id, "goal": "Tight manifest ceiling check",
            "mode": "task-mcp", "budget": {"max_prompt_bytes": base_bytes + 128}, "auto_accept": True,
        },
    )
    assert tight_run["status"] == "failed", tight_run.get("stop_reason")
    assert "prompt limit" in (tight_run.get("stop_reason") or "").lower()
    assert not (state.root / "autopilot/runs" / tight_run["run_id"] / "artifacts/upstream").exists()

    # 3. Spill candidate filter excludes tool leaves, net-negative tiny responses, and >16 MiB cumulative spills.
    from ergora.autopilot import _agent_receipts, _store

    def _entry(path: str, run_id: str, text: str, *, capability: str | None = None):
        ref = {"instance": path, "run_id": run_id, "input_digest": "a" * 64, "result_sha256": "b" * 64}
        doc = {"summary": "s", "artifacts": {"response": text}}
        leaf_doc: dict = {"path": path, "role": "planner", **({"capability": capability} if capability else {})}
        orig = _agent_receipts.VerifiedLeafReceipt(run_id, "a" * 64, "b" * 64, doc, None)
        inline = _dispatch.render_original_upstream(ref, doc, "planner")
        return _dispatch._UpstreamEntry(leaf_doc, run_id, inline, ref, orig, text, len(text.encode("utf-8")))

    e_tool = _entry("root/job", "1" * 32, "T" * 10_000, capability="job.local")
    e_tiny = _entry("root/tiny", "2" * 32, "short")
    e_big = _entry("root/big", "3" * 32, "B" * 20_000)
    assert _dispatch._eligible_spill_candidates([e_tool, e_tiny, e_big]) == [2]

    # Cumulative byte cap check (monkeypatched cap) fails closed with PromptCapacityError without writing files.
    cap_run = engine.start_run(
        state,
        raw_config={
            "project": "demo", "workflow": wf_id, "goal": "Cumulative spill cap check",
            "mode": "task-mcp", "budget": {"max_prompt_bytes": 65_536}, "auto_accept": True,
        },
        options=engine.StartOptions(auto_advance=False),
    )
    with monkeypatch.context() as mp:
        mp.setattr(_store, "MAX_SPILLED_UPSTREAM_BYTES", 40_000)
        cap_done = engine.advance_run(state, cap_run["run_id"])
    assert cap_done["status"] == "failed"
    assert "prompt limit" in (cap_done.get("stop_reason") or "").lower()
    assert not (state.root / "autopilot/runs" / cap_run["run_id"] / "artifacts/upstream").exists()


def test_bounded_task_mcp_responses_stay_within_ceiling(scoped, tmp_path: Path):
    import sqlite3
    from contextlib import closing

    from ergora.identity import canonical_json_bytes, canonical_sha256
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    limit = 9_216
    bounded_desc = task_mcp._read_tool_description(limit)
    assert str(limit) in bounded_desc and "operator-evidence/0001" in bounded_desc
    assert "max_bytes=65536" not in bounded_desc
    unbounded_desc = task_mcp._read_tool_description(65_536)
    assert "max_bytes=65536" in unbounded_desc and "operator-evidence/0001" in unbounded_desc

    def serialized_bytes(payload: dict) -> int:
        return len(json.dumps(payload, indent=2, ensure_ascii=True).encode("utf-8"))

    # Materialize a sealed repository view covering read(), list(), and grep() ceiling cases.
    repo_root = tmp_path / "repo-view"
    repo_root.mkdir()
    payloads = {
        "read/escaped.txt": b'"\\\n\t' * 2_500,
        "read/multibyte.txt": ("中文边界测试😀\n" * 3_500).encode("utf-8"),
        "read/binary.bin": bytes(range(256)) * 80,
        # Exact digit-growth case: small file with 90 hits followed by a large non-matching file.
        "a" + "x" * 42 + ".txt": b"hit " * 90,
        "z_big.txt": b"z" * 120_000,
    }
    assert len(payloads["read/multibyte.txt"]) > 65_536
    for idx in range(55):
        payloads[f"long/{'segment-' * 10}{idx:03d}.txt"] = (f"line-{idx} hit\n" * 4).encode("utf-8")

    repo_files: dict[str, dict] = {}
    for rel, raw in payloads.items():
        target = repo_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        target.chmod(0o400)
        repo_files[rel] = {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}

    repo_record = {
        "repository": str((tmp_path / "source-repo").resolve()),
        "root": str(repo_root.resolve()),
        "commit": "a" * 40,
        "paths": None,
        "files": repo_files,
    }
    repo_view = {**repo_record, "materialization_sha256": canonical_sha256(repo_record)}
    manifest = repo_root / task_mcp.repo_manifest_path(repo_view).name
    manifest.write_bytes(canonical_json_bytes(repo_record))
    manifest.chmod(0o400)

    # Register quote-heavy text and SQLite external artifacts for query() ceiling checks.
    grant_root = tmp_path / "external-grant"
    grant_root.mkdir()
    tables_dir = tmp_path / "external-tables"
    quote_line = '"quoted\\\\field"\t中文\n'
    (grant_root / "quotes.txt").write_bytes((quote_line * 800).encode("utf-8"))
    with closing(sqlite3.connect(grant_root / "quotes.sqlite")) as db:
        db.execute("CREATE TABLE items(id INTEGER, label TEXT)")
        db.executemany(
            "INSERT INTO items VALUES (?, ?)",
            [(i, f'row-{i} "quoted\\text"\t中文') for i in range(600)],
        )
        db.commit()
    store = LocalReadOnlyArtifactStore()
    external = {}
    for name, media in (("quotes.txt", "text/plain"), ("quotes.sqlite", "application/vnd.sqlite3")):
        handle = store.register(grant_root, name, media_type=media, block_table_dir=tables_dir, provenance={})
        external["external/" + name] = {"handle": handle, "grant_root": str(grant_root), "block_table_dir": str(tables_dir)}

    scope_doc = {
        "schema_version": 1,
        "kind": "task-mcp-scope",
        "run_id": "c" * 32,
        "input_digest": "d" * 64,
        "instance": "root/review",
        "tools": ["grep", "list", "query", "read"],
        "max_response_bytes": limit,
        "repo_view": repo_view,
        "external_artifacts": external,
        "files": {},
    }
    view = task_mcp.ResourceView(scope_doc)

    # 1. read() pagination under max_response_bytes=9216 for escaped ASCII, multi-byte UTF-8, and binary.
    for rel, expected_enc in (
        ("read/escaped.txt", "utf-8"),
        ("read/multibyte.txt", "utf-8"),
        ("read/binary.bin", "base64"),
    ):
        uri = "repo/" + rel
        reassembled = bytearray()
        offset: int | None = 0
        pages = 0
        while offset is not None:
            page = view.read(uri, offset=offset)
            size = serialized_bytes(page)
            assert size <= limit < 10_240, (uri, offset, size)
            assert page["encoding"] == expected_enc, (uri, offset, page["encoding"])
            chunk = page["content"].encode("utf-8") if page["encoding"] == "utf-8" else base64.b64decode(page["content"])
            assert len(chunk) > 0
            reassembled.extend(chunk)
            offset = page["next_offset"]
            pages += 1
        assert pages >= 2
        assert bytes(reassembled) == payloads[rel]
        assert hashlib.sha256(reassembled).hexdigest() == repo_files[rel]["sha256"]

    # 2. list() pagination under max_response_bytes=9216 returns every entry without loss.
    listed_uris: list[str] = []
    list_offset: int | None = 0
    list_pages = 0
    while list_offset is not None:
        page = view.list(offset=list_offset)
        assert serialized_bytes(page) <= limit
        listed_uris.extend(entry["uri"] for entry in page["files"])
        list_offset = page["next_offset"]
        list_pages += 1
    assert list_pages >= 3
    assert listed_uris == sorted({*view.contents, *view.external})

    # 3. grep() pagination under max_response_bytes=9216 stays <= 9216 across digit-width growth and returns all hits.
    expected_hits = []
    for rel in sorted(payloads):
        raw = payloads[rel]
        pos = 0
        while (idx := raw.find(b"hit", pos)) >= 0:
            expected_hits.append({"uri": "repo/" + rel, "offset": idx, "line": 1 + raw.count(b"\n", 0, idx)})
            pos = idx + 1
    collected_hits: list[dict] = []
    cursor: int | None = 0
    grep_pages = 0
    while cursor is not None:
        page = view.grep("hit", cursor=cursor)
        assert serialized_bytes(page) <= limit, (cursor, serialized_bytes(page), page["scanned_bytes"], page["next_cursor"])
        collected_hits.extend(page["hits"])
        cursor = page["next_cursor"]
        grep_pages += 1
    assert grep_pages >= 2
    assert [{"uri": h["uri"], "offset": h["offset"], "line": h["line"]} for h in collected_hits] == expected_hits
    assert all(
        isinstance(h["preview"], str) and "hit" in h["preview"]
        and "\n" not in h["preview"] and "\r" not in h["preview"]
        for h in collected_hits
    )

    # 4. query() under max_response_bytes=9216 bounds both structured_filter and sqlite_ro outputs.
    sf = view.query("external/quotes.txt", "structured_filter", {"mode": "lines"})
    assert serialized_bytes(sf) <= limit
    assert sf["result"]["matches"] and sf["result"]["truncated"] is True

    sq = view.query("external/quotes.sqlite", "sqlite_ro", "SELECT id, label FROM items ORDER BY id")
    assert serialized_bytes(sq) <= limit
    assert sq["result"]["rows"] and sq["result"]["truncated"] is True

    for bad_limit in (True, 0, 999_999):
        with pytest.raises(ValueError, match="max_output_bytes"):
            view.query("external/quotes.txt", "structured_filter", {"mode": "lines"}, max_output_bytes=bad_limit)


@pytest.mark.skipif(sys.platform != "linux", reason="Audited native Task MCP requires Linux")
def test_antigravity_native_read_delivery_crosscheck_and_historical_receipt_preservation(
    scoped, tmp_path: Path, monkeypatch, source_task_mcp,
):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from ergora.identity import canonical_sha256

    state, direct, _ = scoped
    request = direct["request"]

    # Part 1: Replay truncated native read output [0, 65504) with partial intact rereads leaving a 17,500-byte gap.
    evidence_bytes = b"E" * 65_504
    evidence_sha = hashlib.sha256(evidence_bytes).hexdigest()
    evidence_uri = workflows.operator_evidence_uri(1, evidence_sha)
    replay_run_id = "e" * 32
    replay_scope = {
        "schema_version": 1,
        "kind": "task-mcp-scope",
        "run_id": replay_run_id,
        "input_digest": "f" * 64,
        "instance": request["instance"],
        "tools": ["list", "read"],
        "max_response_bytes": 9_216,
        "files": {
            evidence_uri: {
                "size": len(evidence_bytes),
                "sha256": evidence_sha,
                "content_base64": base64.b64encode(evidence_bytes).decode("ascii"),
                "sources": [{
                    "kind": "operator_evidence",
                    "ordinal": 1,
                    "name": "report.txt",
                    "sha256": evidence_sha,
                    "size": len(evidence_bytes),
                }],
            }
        },
    }
    scope_sha = hashlib.sha256(json.dumps(replay_scope, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    def make_read_event(offset: int, length: int) -> tuple[dict, str]:
        chunk = evidence_bytes[offset:offset + length]
        end = offset + length
        response = {
            "uri": evidence_uri,
            "sha256": evidence_sha,
            "size": len(evidence_bytes),
            "offset": offset,
            "encoding": "utf-8",
            "content": chunk.decode("utf-8"),
            "next_offset": end if end < len(evidence_bytes) else None,
        }
        arguments = {"path": evidence_uri, "offset": offset, "max_bytes": length}
        operation = {
            "attempt": replay_run_id,
            "commit": None,
            "tool": "read",
            "success": True,
            "uri": evidence_uri,
            "offset": offset,
            "arguments_sha256": canonical_sha256(arguments),
            "output_sha256": canonical_sha256(response),
        }
        audit_ev = {
            "pid": 12345,
            "scope_sha256": scope_sha,
            "method": "tools/call",
            "protocol_version": "2024-11-05",
            "success": True,
            "tool": "read",
            "operation": operation,
            "operation_sha256": canonical_sha256(operation),
            "read": {
                "uri": evidence_uri,
                "sha256": evidence_sha,
                "size": len(evidence_bytes),
                "offset": offset,
                "bytes": length,
            },
        }
        return audit_ev, json.dumps(response, indent=2, ensure_ascii=True)

    full_ev, _ = make_read_event(0, 65_504)
    head_ev, head_text = make_read_event(0, 7_500)
    tail_ev, tail_text = make_read_event(25_000, 40_504)
    gap1_ev, gap1_text = make_read_event(7_500, 8_750)
    gap2_ev, gap2_text = make_read_event(16_250, 8_750)

    def encode_jsonl(events: list[dict]) -> bytes:
        return "".join(json.dumps(e) + "\n" for e in events).encode("utf-8")

    cid = "cid-trunc-replay"
    base_stdout = [
        {"event": "init", "conversation_id": cid, "init": {"cwd": str(tmp_path), "agent": "ergora-task-mcp"}},
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": cid,
                "step_index": 1,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "mcp_ergora_task_read",
                "tool_info": {
                    "name": "mcp_ergora_task_read",
                    "output": (
                        "The tool's output was truncated due to being too long. "
                        "You can find the full output in a file at file:///tmp/scratch/output.txt.\n\n"
                        "Here is a preview with the middle of the output truncated:\n{\"uri\": ..."
                    ),
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": cid,
                "step_index": 2,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "mcp_ergora_task_read",
                "tool_info": {"name": "mcp_ergora_task_read", "output": head_text},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": cid,
                "step_index": 3,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "mcp_ergora_task_read",
                "tool_info": {"name": "mcp_ergora_task_read", "output": tail_text},
            },
        },
    ]
    terminal_ev = {
        "event": "result",
        "conversation_id": cid,
        "result": {"conversation_id": cid, "status": "SUCCESS", "num_turns": 1, "response": "done"},
    }

    replay_out = tmp_path / "replay-out"
    replay_out.mkdir()
    (replay_out / "stdout.txt").write_bytes(encode_jsonl([*base_stdout, terminal_ev]))
    gapped_audit = encode_jsonl([
        {"pid": 12345, "scope_sha256": scope_sha, "method": "tools/list", "success": True, "tools": ["list", "read"]},
        full_ev,
        head_ev,
        tail_ev,
    ])
    digests_gapped = AntigravityBackend.native_read_output_digests(replay_out)
    assert full_ev["operation"]["output_sha256"] not in digests_gapped
    assert head_ev["operation"]["output_sha256"] in digests_gapped
    assert tail_ev["operation"]["output_sha256"] in digests_gapped
    with pytest.raises(ValueError, match="Required scoped resource was not completely read"):
        task_mcp.verify_reads(replay_scope, gapped_audit, delivered_output_digests=digests_gapped)

    # Adding intact DONE rereads covering [7500, 25000) closes the gap and passes verify_reads.
    complete_stdout = [
        *base_stdout,
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": cid,
                "step_index": 4,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "mcp_ergora_task_read",
                "tool_info": {"name": "mcp_ergora_task_read", "output": gap1_text},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": cid,
                "step_index": 5,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "mcp_ergora_task_read",
                "tool_info": {"name": "mcp_ergora_task_read", "output": gap2_text},
            },
        },
        terminal_ev,
    ]
    (replay_out / "stdout.txt").write_bytes(encode_jsonl(complete_stdout))
    complete_audit = encode_jsonl([
        {"pid": 12345, "scope_sha256": scope_sha, "method": "tools/list", "success": True, "tools": ["list", "read"]},
        full_ev,
        head_ev,
        tail_ev,
        gap1_ev,
        gap2_ev,
    ])
    coverage = task_mcp.verify_reads(
        replay_scope,
        complete_audit,
        delivered_output_digests=AntigravityBackend.native_read_output_digests(replay_out),
    )
    assert coverage["attachments"][evidence_uri]["covered_bytes"] == 65_504
    assert "intact native read responses" in coverage["basis"]

    # Part 2: verify_task_mcp_receipt enforces native delivery when max_response_bytes is present,
    # and preserves pre-change historical scopes without max_response_bytes.
    source_dir = tmp_path / "run-input"
    workflows.prepare_input(
        state.root, "outer", "1.0.0", request["instance"], request["grant"], b"Review evidence.", source_dir, 30_000,
    )
    prepared = workflows.inspect_input(source_dir, material=True)

    def make_invoker(*, include_read_outputs: bool):
        async def drive(server, stderr):
            read_texts: list[str] = []
            async with (
                stdio_client(StdioServerParameters(**server), errlog=stderr) as (reader, writer),
                ClientSession(reader, writer) as session,
            ):
                await session.initialize()
                await session.list_tools()
                listing = json.loads((await session.call_tool("list", {})).content[0].text)["files"]
                for entry in listing:
                    if entry["inlined_in_prompt"]:
                        continue
                    offset = 0
                    while offset is not None:
                        res = await session.call_tool("read", {"path": entry["uri"], "offset": offset})
                        assert not res.is_error
                        raw_text = res.content[0].text
                        read_texts.append(raw_text)
                        offset = json.loads(raw_text)["next_offset"]
            return read_texts

        def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
            with (tmp_path / f"native-{output.name}.stderr").open("w", encoding="utf-8") as stderr:
                read_texts = asyncio.run(drive(task_mcp, stderr))
            protocol = output.with_suffix(".protocol")
            protocol.mkdir()
            (protocol / "prompt.txt").write_bytes(prompt.encode("utf-8"))
            output.mkdir()
            stream_events = [
                {"event": "init", "conversation_id": "cid-run", "init": {"cwd": str(cwd), "agent": "ergora-task-mcp"}},
                *[
                    {
                        "event": "step_update",
                        "step_update": {
                            "conversation_id": "cid-run",
                            "step_index": i,
                            "state": "DONE",
                            "step_type": "tool",
                            "tool_name": "mcp_ergora_task_read",
                            "tool_info": (
                                {"name": "mcp_ergora_task_read", "output": text}
                                if include_read_outputs
                                else {"name": "mcp_ergora_task_read"}
                            ),
                        },
                    }
                    for i, text in enumerate(read_texts, 1)
                ],
                {
                    "event": "result",
                    "conversation_id": "cid-run",
                    "result": {"conversation_id": "cid-run", "status": "SUCCESS", "num_turns": 1, "response": "ok"},
                },
            ]
            (output / "stdout.txt").write_bytes(encode_jsonl(stream_events))
            result_bytes = json.dumps({"summary": "ok", "decision": "approve", "artifacts": {"response": "ok"}}).encode()
            (output / "result.json").write_bytes(result_bytes)
            return {
                "status": "succeeded",
                "returncode": 0,
                "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "result_sha256": hashlib.sha256(result_bytes).hexdigest(),
            }

        return invoke

    binding = {"tool": "antigravity-cli", "executable": sys.executable}
    monkeypatch.setattr(agents, "invoke", make_invoker(include_read_outputs=True))
    bounded_run = agent_runs.run_input(
        state, "demo", source_dir, timeout=30, mode="task-mcp",
        binding_override=binding, allow_provider_switch=True, reason="Verify bounded native receipt",
        input_digest=prepared["digest"],
    )
    assert bounded_run["status"] == "succeeded", bounded_run.get("error")
    bounded_scope = json.loads(Path(bounded_run["task_mcp"]["scope"]["path"]).read_bytes())
    assert bounded_scope["max_response_bytes"] == 9_216
    verified_bounded = agent_runs.verify_task_mcp_receipt(
        state, "demo", bounded_run["id"], input_digest=prepared["digest"], instance=request["instance"],
    )
    assert "intact native read responses" in verified_bounded["coverage"]["basis"]

    # Truncating a native read output in stdout.txt makes verify_task_mcp_receipt fail closed.
    bounded_stdout = state.root / "runs" / bounded_run["id"] / "stdout.txt"
    stdout_events = [json.loads(line) for line in bounded_stdout.read_text(encoding="utf-8").splitlines()]
    first_read_step = next(e for e in stdout_events if e.get("event") == "step_update")
    first_read_step["step_update"]["tool_info"]["output"] = "The tool's output was truncated due to being too long."
    bounded_stdout.write_bytes(encode_jsonl(stdout_events))
    with pytest.raises(ValueError, match="Required scoped resource was not completely read"):
        agent_runs.verify_task_mcp_receipt(
            state, "demo", bounded_run["id"], input_digest=prepared["digest"], instance=request["instance"],
        )

    # Pre-change historical scope (omitting max_response_bytes) preserves readback without native output digests.
    monkeypatch.setattr(agents, "invoke", make_invoker(include_read_outputs=False))
    with monkeypatch.context() as mp:
        mp.setattr(AntigravityBackend, "max_task_mcp_response_bytes", lambda self: None)
        historical_run = agent_runs.run_input(
            state, "demo", source_dir, timeout=30, mode="task-mcp",
            binding_override=binding, allow_provider_switch=True, reason="Historical receipt check",
            input_digest=prepared["digest"],
        )
    assert historical_run["status"] == "succeeded", historical_run.get("error")
    historical_scope = json.loads(Path(historical_run["task_mcp"]["scope"]["path"]).read_bytes())
    assert "max_response_bytes" not in historical_scope
    adapter = AntigravityBackend(binding)
    assert adapter.delivered_task_mcp_read_digests(state.root / "runs" / historical_run["id"], historical_scope) is None
    verified_hist = agent_runs.verify_task_mcp_receipt(
        state, "demo", historical_run["id"], input_digest=prepared["digest"], instance=request["instance"],
    )
    assert "continuous successful native read responses" in verified_hist["coverage"]["basis"]


@pytest.mark.skipif(sys.platform != "linux", reason="Audited native Task MCP requires Linux")
def test_operator_evidence_selector_resolution_audit_and_fail_closed(
    scoped, tmp_path: Path, monkeypatch, source_task_mcp,
):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    from ergora.evidence.mcp_cleanup import parse_audit_events

    def text_of(result) -> str:
        block = result.content[0]
        assert isinstance(block, TextContent)
        return block.text

    state, direct, _ = scoped
    request = direct["request"]
    evidence = (
        workflows.OperatorEvidence("notes.txt", b"first notes body"),
        workflows.OperatorEvidence("notes.txt", b"second notes body"),
        workflows.OperatorEvidence("summary.txt", b"third summary body"),
    )
    source_dir = tmp_path / "selector-input"
    workflows.prepare_input(
        state.root, "outer", "1.0.0", request["instance"], request["grant"],
        b"Inspect sealed operator evidence.", source_dir, 30_000, operator_evidence=evidence,
    )
    prepared = workflows.inspect_input(source_dir, material=True)
    expected_canonical = {
        ordinal: (
            f"operator-evidence/{ordinal:04d}",
            workflows.operator_evidence_uri(ordinal, hashlib.sha256(item.content).hexdigest()),
            hashlib.sha256(item.content).hexdigest(),
            item.content,
        )
        for ordinal, item in enumerate(evidence, 1)
    }

    async def exercise(server, stderr):
        read_outputs: list[str] = []
        async with (
            stdio_client(StdioServerParameters(**server), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            await session.list_tools()

            ev_list = json.loads((await session.call_tool("list", {"path": "operator-evidence"})).content[0].text)["files"]
            assert [entry["selector"] for entry in ev_list] == [
                "operator-evidence/0001", "operator-evidence/0002", "operator-evidence/0003",
            ]
            assert [entry["uri"] for entry in ev_list] == [expected_canonical[i][1] for i in (1, 2, 3)]

            # Read each operator evidence item strictly by exact scope-local selector (including duplicate display names).
            for ordinal in (1, 2, 3):
                selector, canonical_uri, digest, raw = expected_canonical[ordinal]
                res = await session.call_tool("read", {"path": selector})
                assert not res.is_error, res.content
                text = res.content[0].text
                page = json.loads(text)
                assert page["uri"] == canonical_uri and page["sha256"] == digest
                assert page["content"].encode("utf-8") == raw
                read_outputs.append(text)

            # Read remaining non-inlined skill attachments so verify_task_mcp_receipt checks complete coverage.
            for entry in json.loads((await session.call_tool("list", {})).content[0].text)["files"]:
                if entry["inlined_in_prompt"] or entry["uri"].startswith("operator-evidence/"):
                    continue
                res = await session.call_tool("read", {"path": entry["uri"]})
                assert not res.is_error
                read_outputs.append(res.content[0].text)

            # Unknown ordinal and mistyped 65-hex URI fail closed; fuzzy hint suggests canonical URI + selector only.
            bad_ordinal = await session.call_tool("read", {"path": "operator-evidence/0099"})
            assert bad_ordinal.is_error
            assert "Unknown task resource" in bad_ordinal.content[0].text
            assert "first notes" not in bad_ordinal.content[0].text and "second notes" not in bad_ordinal.content[0].text

            _, canonical_2, _, _ = expected_canonical[2]
            mistyped_65_hex = canonical_2.replace(".txt", "a.txt")
            bad_hash = await session.call_tool("read", {"path": mistyped_65_hex})
            assert bad_hash.is_error
            err_text = bad_hash.content[0].text
            assert "Unknown task resource" in err_text
            assert f"Closest available URI: {canonical_2} (selector: operator-evidence/0002)" in err_text
            assert "second notes body" not in err_text

            # Mistyped short selector surfaces canonical URI + exact selector suggestion without auto-selecting.
            _, canonical_1, _, _ = expected_canonical[1]
            bad_short = await session.call_tool("read", {"path": "operator-evidence/001"})
            assert bad_short.is_error
            short_err = bad_short.content[0].text
            assert "Unknown task resource" in short_err
            assert f"Closest available URI: {canonical_1} (selector: operator-evidence/0001)" in short_err
            assert "first notes body" not in short_err
        return read_outputs

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        with (tmp_path / "selector.stderr").open("w", encoding="utf-8") as stderr:
            read_outputs = asyncio.run(exercise(task_mcp, stderr))
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode("utf-8"))
        output.mkdir()
        events = [
            {"event": "init", "conversation_id": "cid-sel", "init": {"cwd": str(cwd), "agent": "ergora-task-mcp"}},
            *[
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "cid-sel",
                        "step_index": i,
                        "state": "DONE",
                        "step_type": "tool",
                        "tool_name": "mcp_ergora_task_read",
                        "tool_info": {"name": "mcp_ergora_task_read", "output": text},
                    },
                }
                for i, text in enumerate(read_outputs, 1)
            ],
            {
                "event": "result",
                "conversation_id": "cid-sel",
                "result": {"conversation_id": "cid-sel", "status": "SUCCESS", "num_turns": 1, "response": "ok"},
            },
        ]
        (output / "stdout.txt").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        result_bytes = json.dumps({"summary": "ok", "decision": "approve", "artifacts": {"response": "ok"}}).encode()
        (output / "result.json").write_bytes(result_bytes)
        return {
            "status": "succeeded",
            "returncode": 0,
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "result_sha256": hashlib.sha256(result_bytes).hexdigest(),
        }

    monkeypatch.setattr(agents, "invoke", invoke)
    run = agent_runs.run_input(
        state, "demo", source_dir, timeout=30, mode="task-mcp",
        binding_override={"tool": "antigravity-cli", "executable": sys.executable},
        allow_provider_switch=True, reason="Verify operator evidence selectors",
        input_digest=prepared["digest"],
    )
    assert run["status"] == "succeeded", run.get("error")

    scope_info = run["task_mcp"]["scope"]
    scope_doc = json.loads(Path(scope_info["path"]).read_bytes())
    audit_path = Path(run["task_mcp"]["native"]["receipt"])
    audit_raw = audit_path.read_bytes()
    audit_events = parse_audit_events(audit_raw, "Selector audit")

    # Every successful operator-evidence read via selector records canonical URI + full SHA-256 in operation and read.
    ev_reads = [
        e for e in audit_events
        if e.get("method") == "tools/call" and e.get("tool") == "read" and e.get("success") is True
        and e.get("read", {}).get("uri", "").startswith("operator-evidence/")
    ]
    assert len(ev_reads) == 3
    for ordinal, event in zip((1, 2, 3), ev_reads, strict=True):
        _, canonical_uri, digest, _ = expected_canonical[ordinal]
        assert event["operation"]["uri"] == event["read"]["uri"] == canonical_uri
        assert event["read"]["sha256"] == digest

    # Failed selector/URI attempts are recorded as unsuccessful and never credit coverage.
    failed_reads = [
        e for e in audit_events
        if e.get("method") == "tools/call" and e.get("tool") == "read" and e.get("success") is False
    ]
    assert len(failed_reads) == 3

    assert task_mcp.verify_native(audit_path, scope_info["sha256"])["ready"] is True
    assert task_mcp.verify_reads(scope_doc, audit_raw)["attachments"].keys() >= {
        expected_canonical[i][1] for i in (1, 2, 3)
    }
    verified = agent_runs.verify_task_mcp_receipt(
        state, "demo", run["id"], input_digest=prepared["digest"], instance=request["instance"],
    )
    assert {expected_canonical[i][1] for i in (1, 2, 3)} <= verified["coverage"]["attachments"].keys()


def test_antigravity_native_read_digests_unicode_sep_errors_and_turn_boundaries(tmp_path: Path):
    from ergora.identity import canonical_sha256

    cid = "cid-unicode-guard"
    ok_payload = {
        "uri": "operator-evidence/0001-" + ("a" * 64) + ".txt",
        "sha256": "a" * 64,
        "size": 12,
        "offset": 0,
        "encoding": "utf-8",
        "content": "line1\u2028line2\u2029",
        "next_offset": None,
    }
    err_payload = {**ok_payload, "content": "error-step"}
    pre_payload = {**ok_payload, "content": "before-init"}
    post_payload = {**ok_payload, "content": "after-result"}

    def read_step(idx: int, payload: dict, *, step_cid: str | None = cid, top_cid: str | None = None,
                  error: object = None, ensure_ascii: bool = True) -> dict:
        tool_info: dict[str, object] = {
            "name": "mcp_ergora_task_read",
            "output": json.dumps(payload, ensure_ascii=ensure_ascii),
        }
        if error is not None:
            tool_info["error"] = error
        step: dict[str, object] = {
            "step_index": idx,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "mcp_ergora_task_read",
            "tool_info": tool_info,
        }
        if step_cid is not None:
            step["conversation_id"] = step_cid
        event: dict[str, object] = {"event": "step_update", "step_update": step}
        if top_cid is not None:
            event["conversation_id"] = top_cid
        return event

    init_ev = {"event": "init", "conversation_id": cid, "init": {"cwd": str(tmp_path), "agent": "ergora-task-mcp"}}
    result_ev = {
        "event": "result",
        "conversation_id": cid,
        "result": {"conversation_id": cid, "status": "SUCCESS", "num_turns": 1, "response": "ok"},
    }

    def write_raw(name: str, events: list[dict]) -> Path:
        out = tmp_path / name
        out.mkdir()
        raw = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode("utf-8")
        (out / "stdout.txt").write_bytes(raw)
        return out

    # Unescaped U+2028/U+2029 stays LF-framed; error steps and outside-turn steps earn zero credit.
    out_ok = write_raw("ok", [
        read_step(0, pre_payload),
        init_ev,
        read_step(1, ok_payload, ensure_ascii=False),
        read_step(2, err_payload, error={"type": "TOOL_ERROR", "message": "failed"}),
        result_ev,
        read_step(3, post_payload),
    ])
    raw_bytes = (out_ok / "stdout.txt").read_bytes()
    assert "\u2028".encode() in raw_bytes and "\u2029".encode() in raw_bytes
    digests = AntigravityBackend.native_read_output_digests(out_ok)
    assert digests == frozenset({canonical_sha256(ok_payload)})
    assert canonical_sha256(err_payload) not in digests
    assert canonical_sha256(pre_payload) not in digests
    assert canonical_sha256(post_payload) not in digests

    # Mismatched top-level or nested conversation_id fails closed.
    out_bad_top = write_raw("bad-top", [init_ev, read_step(1, ok_payload, top_cid="cid-foreign"), result_ev])
    with pytest.raises(ValueError, match="unknown conversation"):
        AntigravityBackend.native_read_output_digests(out_bad_top)

    out_bad_step = write_raw("bad-step", [init_ev, read_step(1, ok_payload, step_cid="cid-foreign"), result_ev])
    with pytest.raises(ValueError, match="unknown conversation"):
        AntigravityBackend.native_read_output_digests(out_bad_step)


@pytest.mark.skipif(sys.platform != "linux", reason="External artifact block verification uses Linux descriptors")
def test_bounded_query_validation_slot_preservation_and_shared_deadline(tmp_path: Path, monkeypatch):
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    grant_root = tmp_path / "grant"
    grant_root.mkdir()
    tables_dir = tmp_path / "tables"
    (grant_root / "rows.txt").write_bytes(b"alpha\nbeta\n")
    handle = LocalReadOnlyArtifactStore().register(
        grant_root, "rows.txt", media_type="text/plain", block_table_dir=tables_dir, provenance={},
    )
    run_id = "1" * 32
    scope_path = tmp_path / f"{run_id}.scope.json"
    queries_dir = tmp_path / f"{run_id}.queries"
    queries_dir.mkdir(mode=0o700)
    scope_doc = {
        "schema_version": 1,
        "kind": "task-mcp-scope",
        "run_id": run_id,
        "input_digest": "2" * 64,
        "instance": "root/review",
        "tools": ["list", "query", "read"],
        "max_response_bytes": 9_216,
        "external_artifacts": {
            "external/rows.txt": {"handle": handle, "grant_root": str(grant_root), "block_table_dir": str(tables_dir)},
        },
        "files": {},
    }
    view = task_mcp.ResourceView(scope_doc, scope=scope_path)

    # Invalid max_output_bytes and timeout_seconds fail BEFORE claiming any .queries slot.
    for bad_output in (True, 0, 999_999):
        with pytest.raises(ValueError, match="max_output_bytes"):
            view.query("external/rows.txt", "structured_filter", {"mode": "lines"}, max_output_bytes=bad_output)
    for bad_timeout in (True, 0, -1, 31, float("nan")):
        with pytest.raises(ValueError, match="timeout_seconds"):
            view.query("external/rows.txt", "structured_filter", {"mode": "lines"}, timeout_seconds=bad_timeout)
    assert list(queries_dir.iterdir()) == []

    # Shared monotonic deadline across bounded retry updates wall_ms to total elapsed and decrements timeout_seconds.
    clock = [100.0]
    seen_calls: list[dict] = []

    def fake_monotonic() -> float:
        return clock[0]

    def fake_query_artifact(*args, **kwargs):
        seen_calls.append({"max_output_bytes": kwargs["max_output_bytes"], "timeout_seconds": kwargs["timeout_seconds"]})
        if len(seen_calls) == 1:
            clock[0] += 0.4
            payload = "X" * 12_000
            attempt_ms = 400
        else:
            clock[0] += 0.3
            payload = "ok"
            attempt_ms = 300
        return {
            "result": {"match_count": 1, "matches": [payload], "truncated": True},
            "receipt": {
                "tool": "artifact_query",
                "artifact_sha256": handle["sha256"],
                "derived_index_sha256": None,
                "target": "raw",
                "adapter": "structured_filter",
                "query_sha256": "3" * 64,
                "params_sha256": "4" * 64,
                "output_sha256": "5" * 64,
                "output_bytes": len(payload),
                "truncated": True,
                "wall_ms": attempt_ms,
            },
        }

    monkeypatch.setattr(task_mcp.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(task_mcp, "query_artifact", fake_query_artifact)
    response = view.query("external/rows.txt", "structured_filter", {"mode": "lines"}, timeout_seconds=1.0)
    assert len(seen_calls) == 2
    assert seen_calls[0]["timeout_seconds"] == pytest.approx(1.0)
    assert seen_calls[1]["timeout_seconds"] == pytest.approx(0.6)
    assert seen_calls[1]["max_output_bytes"] < seen_calls[0]["max_output_bytes"]
    assert response["receipt"]["wall_ms"] == 700
    assert len(list(queries_dir.iterdir())) == 1

    # Exhausting the shared deadline on attempt 1 fails closed without a second attempt.
    exhaust_calls = 0

    def slow_query_artifact(*args, **kwargs):
        nonlocal exhaust_calls
        exhaust_calls += 1
        clock[0] += 1.0
        return {
            "result": {"match_count": 1, "matches": ["X" * 12_000], "truncated": True},
            "receipt": {"tool": "artifact_query", "wall_ms": 1000},
        }

    monkeypatch.setattr(task_mcp, "query_artifact", slow_query_artifact)
    with pytest.raises(ValueError, match="Artifact query timed out"):
        view.query("external/rows.txt", "structured_filter", {"mode": "lines"}, timeout_seconds=1.0)
    assert exhaust_calls == 1


@pytest.mark.skipif(sys.platform != "linux", reason="External artifact block verification uses Linux descriptors")
def test_resource_view_rejects_oversized_list_entry_beyond_page_zero_and_null_width(tmp_path: Path):
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    def def_source(idx: int) -> dict:
        return {
            "instance": f"root/branch-{idx:03d}/leaf",
            "definition": {"kind": "agent", "id": "reviewer", "version": "1.0.0", "digest": "a" * 64},
            "resource_id": f"res-{idx:03d}",
            "path": f"skills/guide/ref-{idx:03d}.md",
            "uri": f"definitions/agent/reviewer/1.0.0/skills/guide/ref-{idx:03d}.md",
        }

    body = b"small"
    body_b64 = base64.b64encode(body).decode("ascii")
    body_sha = hashlib.sha256(body).hexdigest()
    files = {
        f"a-{i:03d}.txt": {"size": len(body), "sha256": body_sha, "content_base64": body_b64, "sources": [def_source(0)]}
        for i in range(40)
    }
    # Entry beyond page 0 with many sources exceeds max_response_bytes=4096.
    files["z-oversized.txt"] = {
        "size": len(body),
        "sha256": body_sha,
        "content_base64": body_b64,
        "sources": [def_source(i) for i in range(25)],
    }
    doc_oversized = {
        "schema_version": 1,
        "kind": "task-mcp-scope",
        "run_id": "4" * 32,
        "input_digest": "5" * 64,
        "instance": "root/review",
        "tools": ["list", "read"],
        "max_response_bytes": 4_096,
        "files": files,
    }
    with pytest.raises(ValueError, match="Task resource metadata exceeds the list page limit"):
        task_mcp.ResourceView(doc_oversized)

    # External entry whose serialized size fits next_offset=1 by 1-2 bytes but exceeds next_offset=null/1000.
    grant_root = tmp_path / "grant"
    grant_root.mkdir()
    tables_dir = tmp_path / "tables"
    (grant_root / "item.txt").write_bytes(b"hello")
    handle = LocalReadOnlyArtifactStore().register(
        grant_root, "item.txt", media_type="text/plain", block_table_dir=tables_dir, provenance={},
    )
    base_entry = {
        "uri": "ext/",
        "kind": "external_artifact",
        "size": handle["size_bytes"],
        "sha256": handle["sha256"],
        "media_type": handle["media_type"],
        "format_hint": handle["format_hint"],
        "has_derived_index": False,
        "inlined_in_prompt": False,
    }
    base_len_1 = task_mcp._serialized_response_bytes({"files": [base_entry], "next_offset": 1})
    # Pick a URI with Unicode characters so escaped JSON length lands 1 byte under 4096 for next_offset=1
    # and 2 bytes over 4096 for next_offset=null/1000 (within the 1100-char schema propertyNames limit).
    pad_needed = 4_095 - base_len_1
    u_count, ascii_rem = divmod(pad_needed, 6)
    uri = "ext/" + ("\u00e9" * u_count) + ("a" * ascii_rem)
    assert len(uri) <= 1100
    tight_entry = {**base_entry, "uri": uri}
    assert task_mcp._serialized_response_bytes({"files": [tight_entry], "next_offset": 1}) == 4_095
    assert task_mcp._serialized_response_bytes({"files": [tight_entry], "next_offset": None}) == 4_098
    doc_tight = {
        "schema_version": 1,
        "kind": "task-mcp-scope",
        "run_id": "6" * 32,
        "input_digest": "7" * 64,
        "instance": "root/review",
        "tools": ["list", "query", "read"],
        "max_response_bytes": 4_096,
        "external_artifacts": {
            uri: {"handle": handle, "grant_root": str(grant_root), "block_table_dir": str(tables_dir)},
        },
        "files": {},
    }
    with pytest.raises(ValueError, match="Task resource metadata exceeds the list page limit"):
        task_mcp.ResourceView(doc_tight)


@pytest.mark.skipif(sys.platform != "linux", reason="Audited native Task MCP requires Linux")
def test_task_mcp_receipt_verification_rejects_malformed_run_binding(
    scoped, tmp_path: Path, monkeypatch, source_task_mcp,
):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from ergora.autopilot import observer_input

    state, direct, _ = scoped
    request = direct["request"]
    source_dir = tmp_path / "binding-check-input"
    workflows.prepare_input(
        state.root, "outer", "1.0.0", request["instance"], request["grant"], b"Check binding.", source_dir, 30_000,
    )
    prepared = workflows.inspect_input(source_dir, material=True)

    async def read_all(server, stderr):
        async with (
            stdio_client(StdioServerParameters(**server), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            await session.list_tools()
            for entry in json.loads((await session.call_tool("list", {})).content[0].text)["files"]:
                if not entry["inlined_in_prompt"]:
                    assert not (await session.call_tool("read", {"path": entry["uri"]})).is_error

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        with (tmp_path / "binding-native.stderr").open("w", encoding="utf-8") as stderr:
            asyncio.run(read_all(task_mcp, stderr))
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode("utf-8"))
        output.mkdir()
        result_bytes = json.dumps({"summary": "ok", "decision": "approve", "artifacts": {"response": "ok"}}).encode()
        (output / "result.json").write_bytes(result_bytes)
        return {
            "status": "succeeded",
            "returncode": 0,
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "result_sha256": hashlib.sha256(result_bytes).hexdigest(),
        }

    monkeypatch.setattr(agents, "invoke", invoke)
    run = agent_runs.run_input(
        state, "demo", source_dir, timeout=30, mode="task-mcp",
        binding_override={"tool": "codex"}, allow_provider_switch=True, reason="Test binding guard",
        input_digest=prepared["digest"],
    )
    assert run["status"] == "succeeded", run.get("error")
    run_id = run["id"]
    with state.connect() as db:
        original_doc = json.loads(db.execute("SELECT document FROM agent_runs WHERE id=?", (run_id,)).fetchone()[0])

    leaf = next(i for i in prepared["composition"]["instances"] if i["path"] == request["instance"])
    snapshot_prepared = workflows.inspect_input(state.root / "runs" / (run_id + ".input"), material=True)
    inventory = observer_input._resource_inventory(snapshot_prepared, leaf)

    missing_binding = object()
    malformed_bindings = (
        missing_binding,
        None,
        "codex",
        {},
        {"tool": None},
        {"tool": ["bad"]},
        {"tool": "unknown-backend"},
        {"tool": "github"},
    )
    for bad_binding in malformed_bindings:
        mutated = deepcopy(original_doc)
        if bad_binding is missing_binding:
            mutated.pop("binding", None)
        else:
            mutated["binding"] = bad_binding
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(mutated), run_id))
        with pytest.raises(ValueError, match="Invalid run binding"):
            agent_runs.verify_task_mcp_receipt(
                state, "demo", run_id, input_digest=prepared["digest"], instance=request["instance"],
            )
        with pytest.raises(ValueError, match="Invalid run binding"):
            observer_input._verify_workspace_mcp(state, mutated, snapshot_prepared, leaf, run_id, inventory)


def _seal_repo_view(tmp_path: Path, name: str, payloads: dict[str, bytes], *, max_response_bytes: int = 65_536):
    from ergora.identity import canonical_json_bytes, canonical_sha256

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
    repo_view = {**repo_record, "materialization_sha256": canonical_sha256(repo_record)}
    manifest = repo_root / task_mcp.repo_manifest_path(repo_view).name
    manifest.write_bytes(canonical_json_bytes(repo_record))
    manifest.chmod(0o400)
    return {
        "schema_version": 1,
        "kind": "task-mcp-scope",
        "run_id": "d" * 32,
        "input_digest": "e" * 64,
        "instance": "root/review",
        "tools": ["grep", "list", "read"],
        "max_response_bytes": max_response_bytes,
        "repo_view": repo_view,
        "files": {},
    }


def test_grep_line_numbers_previews_pagination_and_boundaries(tmp_path: Path):
    exact_160 = b"a" * 77 + b"TOKEN" + b"b" * 78
    assert len(exact_160) == 160
    over_161_left = b"c" * 78 + b"TOKEN" + b"d" * 78
    assert len(over_161_left) == 161
    over_161_right = b"TOKEN" + b"e" * 156
    assert len(over_161_right) == 161

    multiline = (
        b"first line\n"
        b"second Token here and token again\n"
        b"third crlf TOKEN line\r\n"
        b"fourth\rTOKEN\rsegment\n"
        + exact_160 + b"\n"
        + over_161_left + b"\n"
        + over_161_right + b"\n"
        b"alpha\nbeta"
    )
    cr_only = b"first\rTOKEN\rsecond TOKEN"

    # Multi-block file (> 2 * 64 KiB) with:
    # - a CRLF split right across block 0/1 (byte 65535 == \r, byte 65536 == \n),
    # - a mixed-case match straddling block 1/2 (byte 131070..131075),
    # - enough hits to force multi-page response-ceiling pagination at 4,096 bytes.
    block0_lines = [f"b0-row-{idx:04d} padding-value\n".encode() for idx in range(2_340)]
    block0_prefix = b"".join(block0_lines)
    assert len(block0_prefix) < 65_535
    split_pad = b"p" * (65_535 - len(block0_prefix))
    block0 = block0_prefix + split_pad + b"\r"
    assert len(block0) == 65_536
    # Line 2341 ends with split CRLF (bytes 65535..65536); line 2342 starts at byte 65537.
    block1_start = b"\npost-split TOKEN\n"
    block1_hits = b"".join(f"b1-hit-{idx:02d} TOKEN padding-line\n".encode() for idx in range(30))
    pre_straddle_len = len(block1_start) + len(block1_hits)
    straddle_pad = b"q" * (65_534 - pre_straddle_len)
    # Mixed-case match starts at global byte 131070 (65536 + 65534), straddling 131072 (block 1 -> block 2).
    straddle_tail = b"ToKeN after-boundary\nfinal TOKEN\n"
    multi_block = block0 + block1_start + block1_hits + straddle_pad + straddle_tail
    assert multi_block[65_535:65_537] == b"\r\n"
    assert multi_block[131_070:131_075] == b"ToKeN"
    assert len(multi_block) > 2 * task_mcp._PAGE_BYTES

    # Separate file with a mixed-case match straddling the exact first 64 KiB block boundary (byte 65534..65539).
    first_boundary_prefix = b"line1\nline2\r\nline3\r"
    first_boundary_line = b"z" * (65_534 - len(first_boundary_prefix)) + b"ToKeN end\n"
    first_boundary_file = first_boundary_prefix + first_boundary_line
    assert first_boundary_file[65_534:65_539] == b"ToKeN"

    scope_doc = _seal_repo_view(
        tmp_path,
        "grep-lines",
        {
            "01_multiline.txt": multiline,
            "02_cr_only.txt": cr_only,
            "03_multiblock.txt": multi_block,
            "04_boundary.txt": first_boundary_file,
        },
    )
    view = task_mcp.ResourceView(scope_doc)

    # 1. Exact 1-based line numbers (consistent across LF, CRLF, and bare CR), original-case preview, and 160/161 clipping.
    full_hits = view.grep("token", ignore_case=True)["hits"]
    first_file_hits = [hit for hit in full_hits if hit["uri"] == "repo/01_multiline.txt"]
    assert [(h["line"], h["preview"]) for h in first_file_hits] == [
        (2, "second Token here and token again"),
        (2, "second Token here and token again"),
        (3, "third crlf TOKEN line"),
        (5, "TOKEN"),
        (7, exact_160.decode("utf-8")),
        (8, "..." + over_161_left[1:].decode("utf-8")),
        (9, over_161_right[:160].decode("utf-8") + "..."),
    ]
    for hit in first_file_hits:
        assert "\n" not in hit["preview"] and "\r" not in hit["preview"]

    cr_hits = [hit for hit in full_hits if hit["uri"] == "repo/02_cr_only.txt"]
    assert [(h["offset"], h["line"], h["preview"]) for h in cr_hits] == [
        (6, 2, "TOKEN"),
        (19, 3, "second TOKEN"),
    ]

    # Exact fixed line numbers after split CRLF (2340 + 1 split CRLF -> line 2342) and straddling block boundary.
    mb_hits = [hit for hit in full_hits if hit["uri"] == "repo/03_multiblock.txt"]
    assert (mb_hits[0]["offset"], mb_hits[0]["line"], mb_hits[0]["preview"]) == (65_548, 2_342, "post-split TOKEN")
    straddle_hit = mb_hits[-2]
    assert straddle_hit["offset"] == 131_070
    assert straddle_hit["line"] == 2_373
    assert straddle_hit["preview"].startswith("...") and straddle_hit["preview"].endswith("ToKeN after-boundary")
    assert (mb_hits[-1]["line"], mb_hits[-1]["preview"]) == (2_374, "final TOKEN")

    boundary_hit, = [hit for hit in full_hits if hit["uri"] == "repo/04_boundary.txt"]
    assert boundary_hit["offset"] == 65_534
    assert boundary_hit["line"] == 4
    assert boundary_hit["preview"] == "..." + "z" * 151 + "ToKeN end"

    # Multi-line literal stays strictly single-line in preview, including when starting on the LF of CRLF (and split across blocks).
    nl_hit, = view.grep("alpha\nbeta")["hits"]
    assert nl_hit == {"uri": "repo/01_multiline.txt", "offset": multiline.index(b"alpha\nbeta"), "line": 10, "preview": "alpha"}

    split_lf_expected = {
        "uri": "repo/03_multiblock.txt",
        "offset": 65_536,
        "line": 2_341,
        "preview": "..." + "p" * 160,
    }
    assert view.grep("\npost-split")["hits"] == [split_lf_expected]
    # Resuming right at the split LF byte (65536) must yield the identical line and preview.
    mb_base = len(multiline) + len(cr_only)
    assert view.grep("\npost-split", cursor=mb_base + 65_536)["hits"] == [split_lf_expected]
    crlf_lf_hit, = view.grep("\nfourth")["hits"]
    assert crlf_lf_hit == {
        "uri": "repo/01_multiline.txt",
        "offset": multiline.index(b"\nfourth"),
        "line": 3,
        "preview": "third crlf TOKEN line",
    }

    # 2. Mid-file cursor pagination resume matches unpaginated scan identically across every boundary.
    def collect_all(active_view: task_mcp.ResourceView, *, max_hits: int = 100, max_scan_bytes: int = task_mcp._SCAN_BYTES,
                    reload_each_page: bool = False) -> tuple[list[dict], int]:
        collected: list[dict] = []
        cursor: int | None = 0
        pages = 0
        while cursor is not None:
            current = task_mcp.ResourceView(scope_doc) if reload_each_page else active_view
            page = current.grep("token", ignore_case=True, cursor=cursor, max_hits=max_hits, max_scan_bytes=max_scan_bytes)
            assert page["scanned_bytes"] <= max_scan_bytes
            assert task_mcp._serialized_response_bytes(page) <= current.max_response_bytes
            collected.extend(page["hits"])
            assert page["next_cursor"] is None or page["next_cursor"] > cursor
            cursor = page["next_cursor"]
            pages += 1
        return collected, pages

    assert collect_all(view, max_hits=1)[0] == full_hits
    assert collect_all(view, max_hits=2, max_scan_bytes=1_024)[0] == full_hits
    assert collect_all(view, max_hits=1, max_scan_bytes=32_770, reload_each_page=True)[0] == full_hits

    tight_doc = {**scope_doc, "max_response_bytes": 4_096}
    tight_view = task_mcp.ResourceView(tight_doc)
    tight_hits, tight_pages = collect_all(tight_view, max_hits=100)
    assert tight_pages >= 2
    assert tight_hits == full_hits


def test_grep_long_single_line_utf8_malformed_edges_and_binary_stay_within_ceiling(tmp_path: Path):
    limit = 9_216
    long_ascii = b"NEEDLE" + b"a" * 35_000 + b"NEEDLE" + b"b" * 35_000 + b"NEEDLE"
    assert len(long_ascii) > 65_536 and b"\n" not in long_ascii

    utf8_unit = "中文边界😀".encode()
    long_utf8 = utf8_unit * 4_500 + b"NEEDLE" + utf8_unit * 4_500
    assert len(long_utf8) > 65_536 and b"\n" not in long_utf8

    # Malformed UTF-8 bytes directly at right clip boundary (0xC2 followed by ASCII 'Z')
    # and left clip boundary (isolated continuation 0x80 preceded by ASCII 'Z').
    malformed_right = b"NEEDLE" + b"a" * 153 + b"\xc2Z"
    assert len(malformed_right) == 161
    malformed_left = b"Z\x80" + b"a" * 153 + b"NEEDLE"
    assert len(malformed_left) == 161

    binary_multiline = (
        b"ok line\n"
        b"\xff\xfe\x80\x81 prefix NEEDLE \xc0\xc1\xff\x00\n"
        + b"\xff\xfe" * 35_000 + b"NEEDLE" + b"\x80\x81" * 500
    )
    scope_doc = _seal_repo_view(
        tmp_path,
        "grep-ceiling",
        {
            "01_long_ascii.txt": long_ascii,
            "02_long_utf8.txt": long_utf8,
            "03_binary.bin": binary_multiline,
            "04_malformed_edges.bin": malformed_right + b"\n" + malformed_left,
        },
        max_response_bytes=limit,
    )
    view = task_mcp.ResourceView(scope_doc)

    hits: list[dict] = []
    cursor: int | None = 0
    while cursor is not None:
        page = view.grep("NEEDLE", cursor=cursor)
        assert task_mcp._serialized_response_bytes(page) <= limit
        hits.extend(page["hits"])
        cursor = page["next_cursor"]

    by_uri: dict[str, list[dict]] = {}
    for hit in hits:
        by_uri.setdefault(hit["uri"], []).append(hit)
        assert "\n" not in hit["preview"] and "\r" not in hit["preview"]

    # Long single-line ASCII (> 65 KiB, zero newlines): start, middle, and end clipping.
    ascii_hits = by_uri["repo/01_long_ascii.txt"]
    assert [h["line"] for h in ascii_hits] == [1, 1, 1]
    assert ascii_hits[0]["preview"].startswith("NEEDLE") and ascii_hits[0]["preview"].endswith("...")
    assert not ascii_hits[0]["preview"].startswith("...")
    assert ascii_hits[1]["preview"].startswith("...") and ascii_hits[1]["preview"].endswith("...")
    assert "NEEDLE" in ascii_hits[1]["preview"]
    assert ascii_hits[2]["preview"].startswith("...") and ascii_hits[2]["preview"].endswith("NEEDLE")
    assert len(ascii_hits[1]["preview"]) <= task_mcp._GREP_PREVIEW_BYTES + 6

    # Long single-line multi-byte UTF-8: clean UTF-8 boundary clipping with zero replacement chars.
    utf8_hit, = by_uri["repo/02_long_utf8.txt"]
    assert utf8_hit["line"] == 1
    assert utf8_hit["preview"].startswith("...") and utf8_hit["preview"].endswith("...")
    assert "NEEDLE" in utf8_hit["preview"] and "\ufffd" not in utf8_hit["preview"]

    # Binary / non-UTF-8 surrounding bytes decode safely via errors="replace" without blowing page limit.
    bin_hits = by_uri["repo/03_binary.bin"]
    assert [h["line"] for h in bin_hits] == [2, 3]
    assert "prefix NEEDLE" in bin_hits[0]["preview"] and "\ufffd" in bin_hits[0]["preview"]
    assert bin_hits[1]["preview"].startswith("...") and "NEEDLE" in bin_hits[1]["preview"]
    assert "\ufffd" in bin_hits[1]["preview"]

    # Genuinely malformed bytes at exact clip boundaries emit replacement chars instead of being dropped.
    edge_hits = by_uri["repo/04_malformed_edges.bin"]
    assert [h["line"] for h in edge_hits] == [1, 2]
    assert edge_hits[0]["preview"] == "NEEDLE" + "a" * 153 + "\ufffd..."
    assert edge_hits[1]["preview"] == "...\ufffd" + "a" * 153 + "NEEDLE"


@pytest.mark.parametrize(
    ("limit", "rel_path"),
    [
        (4_096, "/".join(["界" * 60] * 10)),
        (9_216, "/".join(["😀" * 60] * 12)),
    ],
)
@pytest.mark.parametrize("match_at_end", [False, True])
def test_grep_shrinks_single_hit_preview_when_long_escaped_uri_fits_list_admission(
    tmp_path: Path, limit: int, rel_path: str, match_at_end: bool,
):
    payload = (b"\x00" * 70_000 + b"X") if match_at_end else (b"X" + b"\x00" * 70_000)
    scope_doc = _seal_repo_view(
        tmp_path,
        f"grep-tight-{limit}-{'end' if match_at_end else 'start'}",
        {rel_path: payload},
        max_response_bytes=limit,
    )
    view = task_mcp.ResourceView(scope_doc)

    page = view.grep("X")
    assert task_mcp._serialized_response_bytes(page) <= limit
    hit, = page["hits"]
    expected_offset = 70_000 if match_at_end else 0
    assert (hit["uri"], hit["offset"], hit["line"]) == ("repo/" + rel_path, expected_offset, 1)
    assert "X" in hit["preview"] and len(hit["preview"]) < task_mcp._GREP_PREVIEW_BYTES
    if match_at_end:
        assert hit["preview"].startswith("...") and hit["preview"].endswith("X")
    else:
        assert hit["preview"].startswith("X") and hit["preview"].endswith("...")


def test_grep_reuses_verified_blocks_per_call_and_detects_preview_block_tampering(tmp_path: Path):
    payload = b"x" * 131_072
    sparse = b"MATCH" + b"." * (6 * task_mcp._PAGE_BYTES - 10) + b"MATCH"
    scope_doc = _seal_repo_view(tmp_path, "grep-cache", {"dense.txt": payload, "sparse.txt": sparse})
    view = task_mcp.ResourceView(scope_doc)
    resource = view.contents["repo/dense.txt"]
    assert isinstance(resource, task_mcp._SnapshotResource)

    read_calls: list[tuple[int, int]] = []
    original_read = resource.read

    def counting_read(start: int, end: int) -> bytes:
        read_calls.append((start, end))
        return original_read(start, end)

    resource.read = counting_read  # type: ignore[method-assign]
    page = view.grep("x", cursor=65_536, max_scan_bytes=100)
    assert len(page["hits"]) == 100 and page["scanned_bytes"] == 100
    # Block 1 for the scan chunk and block 0 once for previews crossing the 64 KiB boundary (never 201 reads).
    assert len(read_calls) == 2

    # Sparse 6-block scan in a single call must evict old blocks via _prune_block_cache (constant peak <= 3 blocks).
    sparse_resource = view.contents["repo/sparse.txt"]
    assert isinstance(sparse_resource, task_mcp._SnapshotResource)
    peak_cached = 0
    original_read_cached = sparse_resource.read_cached

    def tracking_read_cached(start: int, end: int, cache: dict[int, bytes]) -> bytes:
        nonlocal peak_cached
        result = original_read_cached(start, end, cache)
        peak_cached = max(peak_cached, len(cache))
        return result

    sparse_resource.read_cached = tracking_read_cached  # type: ignore[method-assign]
    sparse_page = view.grep("MATCH", cursor=len(payload))
    assert sparse_page["next_cursor"] is None and len(sparse_page["hits"]) == 2
    assert 1 <= peak_cached <= 3

    # Resumed scan at cursor=B-1 with a hit at 3*B-10 whose preview reaches block 3 must still peak at <= 3 blocks.
    resumed_sparse = b"." * (3 * task_mcp._PAGE_BYTES - 10) + b"X" + b"." * (3 * task_mcp._PAGE_BYTES + 9)
    resumed_doc = _seal_repo_view(tmp_path, "grep-cache-resumed", {"resumed.txt": resumed_sparse})
    resumed_view = task_mcp.ResourceView(resumed_doc)
    resumed_resource = resumed_view.contents["repo/resumed.txt"]
    assert isinstance(resumed_resource, task_mcp._SnapshotResource)
    resumed_peak = 0
    orig_resumed_cached = resumed_resource.read_cached

    def track_resumed(start: int, end: int, cache: dict[int, bytes]) -> bytes:
        nonlocal resumed_peak
        result = orig_resumed_cached(start, end, cache)
        resumed_peak = max(resumed_peak, len(cache))
        return result

    resumed_resource.read_cached = track_resumed  # type: ignore[method-assign]
    resumed_page = resumed_view.grep("X", cursor=task_mcp._PAGE_BYTES - 1)
    assert resumed_page["next_cursor"] is None and len(resumed_page["hits"]) == 1
    assert resumed_page["hits"][0]["offset"] == 3 * task_mcp._PAGE_BYTES - 10
    assert 1 <= resumed_peak <= 3

    # Mutate block 0 (reached ONLY by preview, not by the [65536, 65636) scan); next grep call must detect it.
    target = Path(scope_doc["repo_view"]["root"]) / "dense.txt"
    target.chmod(0o600)
    with target.open("r+b") as stream:
        stream.write(b"y")
    target.chmod(0o400)
    with pytest.raises(ValueError, match="block changed"):
        view.grep("x", cursor=65_536, max_scan_bytes=100)


def test_read_line_native_paging_snapping_and_edge_cases(tmp_path: Path):
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    limit = 9_216
    split_crlf = b"a" * 65_535 + b"\r\nline2\n"
    assert split_crlf[65_535:65_537] == b"\r\n"

    long_single_utf8 = ("中文长行数据" * 2_500 + "\r\ntail line\n").encode("utf-8")
    assert len(long_single_utf8) > 20_000
    long_single_over_64k = b"z" * 70_000 + b"\nafter64k\n"
    multiline_utf8 = "".join(f"line-{i:04d} 中文测试 \"escaped\" \\val\n" for i in range(1, 401)).encode("utf-8")
    mixed_corrupt = b"good-1\ngood-2\n\xff\xfe-bad-line\ngood-4\n"

    scope_doc = _seal_repo_view(
        tmp_path,
        "line-native",
        {
            "empty.txt": b"",
            "lf_trailing.txt": b"alpha\nbeta\n",
            "lf_no_trailing.txt": b"alpha\nbeta",
            "crlf.txt": b"one\r\ntwo\r\nthree",
            "cr_only.txt": b"first\rsecond\r",
            "split_crlf.txt": split_crlf,
            "multiline.txt": multiline_utf8,
            "long_single.txt": long_single_utf8,
            "long_over_64k.txt": long_single_over_64k,
            "binary.bin": bytes(range(256)) * 60,
            "mixed_corrupt.txt": mixed_corrupt,
        },
        max_response_bytes=limit,
    )
    view = task_mcp.ResourceView(scope_doc)

    # 1. Empty file: total_lines=0, eof=True; start_line=1 allowed, start_line=2 rejected.
    for call_kwargs in ({}, {"start_line": 1}, {"start_line": 1, "end_line": 5}, {"offset": 0}):
        empty_page = view.read("repo/empty.txt", **call_kwargs)
        assert empty_page["content"] == ""
        assert empty_page["encoding"] == "utf-8"
        assert (empty_page["start_line"], empty_page["end_line"], empty_page["total_lines"]) == (None, None, 0)
        assert empty_page["next_line"] is None and empty_page["next_offset"] is None and empty_page["eof"] is True
        assert "unread_ranges" not in empty_page
    with pytest.raises(ValueError, match="exceeds file line count"):
        view.read("repo/empty.txt", start_line=2)

    # 2. Trailing newline vs no trailing newline, CRLF, bare CR, end_line clamping & default start_line=1.
    for rel, expected_lines in (
        ("lf_trailing.txt", ["alpha\n", "beta\n"]),
        ("lf_no_trailing.txt", ["alpha\n", "beta"]),
        ("crlf.txt", ["one\r\n", "two\r\n", "three"]),
        ("cr_only.txt", ["first\r", "second\r"]),
    ):
        uri = "repo/" + rel
        total = len(expected_lines)
        p1 = view.read(uri, end_line=1)
        assert (p1["content"], p1["start_line"], p1["end_line"], p1["total_lines"], p1["next_line"], p1["eof"]) == (
            expected_lines[0], 1, 1, total, 2, False,
        )
        p_rest = view.read(uri, start_line=2, end_line=999)
        assert p_rest["content"] == "".join(expected_lines[1:])
        assert (p_rest["start_line"], p_rest["end_line"], p_rest["total_lines"], p_rest["next_line"], p_rest["eof"]) == (
            2, total, total, None, True,
        )
        with pytest.raises(ValueError, match="exceeds file line count"):
            view.read(uri, start_line=total + 1)

    # 3. Validation errors: bool, <=0, end_line < start_line, combining start_line/end_line with offset.
    for bad_kwargs in (
        {"start_line": 0},
        {"start_line": -3},
        {"start_line": True},
        {"end_line": 0},
        {"end_line": False},
        {"start_line": 2, "end_line": 1},
        {"start_line": 1, "offset": 0},
        {"end_line": 1, "offset": 0},
    ):
        with pytest.raises(ValueError):
            view.read("repo/lf_trailing.txt", **bad_kwargs)

    # 4. Split CRLF right across the 64 KiB block boundary: start_line=2 seeks cleanly to byte 65537.
    split_l2 = view.read("repo/split_crlf.txt", start_line=2)
    assert split_l2["offset"] == 65_537 and split_l2["content"] == "line2\n"
    assert (split_l2["start_line"], split_l2["end_line"], split_l2["total_lines"], split_l2["eof"]) == (2, 2, 2, True)

    # Unbounded view (omitted max_response_bytes) snaps UTF-8 and never splits the cross-block CRLF.
    unbounded_doc = {k: v for k, v in scope_doc.items() if k != "max_response_bytes"}
    unbounded_view = task_mcp.ResourceView(unbounded_doc)
    unbounded_p1 = unbounded_view.read("repo/split_crlf.txt")
    assert unbounded_p1["offset"] == 0 and unbounded_p1["next_offset"] == 65_535
    assert unbounded_p1["line_truncated"] is True and unbounded_p1["next_line"] is None
    unbounded_p2 = unbounded_view.read("repo/split_crlf.txt", offset=unbounded_p1["next_offset"])
    assert unbounded_p2["content"] == "\r\nline2\n" and unbounded_p2["eof"] is True
    assert unbounded_p1["content"].encode() + unbounded_p2["content"].encode() == split_crlf

    # Explicit max_response_bytes=65536 strictly enforces the serialized ceiling even on a 65536-byte line.
    explicit_64k = task_mcp.ResourceView({**scope_doc, "max_response_bytes": 65_536})
    p64 = explicit_64k.read("repo/long_over_64k.txt")
    assert task_mcp._serialized_response_bytes(p64) <= 65_536
    assert p64["line_truncated"] is True and p64["next_offset"] < 65_536

    # 5. Complete-line snapping under max_response_bytes=9216 (and 4096): zero mid-line splits, exact reassembly.
    for page_limit in (9_216, 4_096):
        paged_view = task_mcp.ResourceView({**scope_doc, "max_response_bytes": page_limit})
        reassembled = bytearray()
        next_line: int | None = 1
        pages = 0
        while next_line is not None:
            page = paged_view.read("repo/multiline.txt") if pages == 0 else paged_view.read(
                "repo/multiline.txt", start_line=next_line,
            )
            assert task_mcp._serialized_response_bytes(page) <= page_limit
            assert page["encoding"] == "utf-8" and page["total_lines"] == 400
            assert page["content"].endswith("\n") and "line_truncated" not in page
            assert page["start_line"] == next_line
            assert page["content"].count("\n") == page["end_line"] - page["start_line"] + 1
            reassembled.extend(page["content"].encode("utf-8"))
            if page["eof"]:
                assert page["next_line"] is None and page["next_offset"] is None
            else:
                assert page["next_line"] == page["end_line"] + 1
                assert page["next_offset"] == page["offset"] + len(page["content"].encode("utf-8"))
            next_line = page["next_line"]
            pages += 1
        assert pages >= 3 and bytes(reassembled) == multiline_utf8

    # Bounded end_line request truncates cleanly to complete lines before requested end_line.
    sub_page = view.read("repo/multiline.txt", start_line=10, end_line=350)
    assert task_mcp._serialized_response_bytes(sub_page) <= limit
    assert sub_page["start_line"] == 10 and 10 <= sub_page["end_line"] < 350
    assert sub_page["content"].endswith("\n") and sub_page["next_line"] == sub_page["end_line"] + 1
    assert sub_page["eof"] is False

    # 6. Pathological single long line (> 9216 B UTF-8 and > 64 KiB ASCII): guaranteed forward progress, no CRLF/UTF-8 split.
    for rel, expected_raw in (("long_single.txt", long_single_utf8), ("long_over_64k.txt", long_single_over_64k)):
        uri = "repo/" + rel
        reassembled = bytearray()
        page = view.read(uri)
        saw_truncated = False
        saw_line_resume = False
        while True:
            assert task_mcp._serialized_response_bytes(page) <= limit
            assert page["encoding"] == "utf-8" and len(page["content"]) > 0
            chunk = page["content"].encode("utf-8")
            reassembled.extend(chunk)
            if page.get("line_truncated"):
                saw_truncated = True
                assert page["next_line"] is None and page["eof"] is False
                assert page["next_offset"] is not None and page["next_offset"] > page["offset"]
                assert not (chunk.endswith(b"\r") and expected_raw[page["next_offset"]:page["next_offset"] + 1] == b"\n")
                page = view.read(uri, offset=page["next_offset"])
            elif page["next_line"] is not None:
                saw_line_resume = True
                page = view.read(uri, start_line=page["next_line"])
            else:
                assert page["eof"] is True and page["next_offset"] is None
                break
        assert saw_truncated and bytes(reassembled) == expected_raw
        if rel == "long_over_64k.txt":
            assert saw_line_resume or reassembled.endswith(b"after64k\n")

    # 7. Binary & mixed-corrupt files: graceful base64 fallback on bad lines, clean UTF-8 on valid lines.
    bin_page = view.read("repo/binary.bin")
    assert task_mcp._serialized_response_bytes(bin_page) <= limit
    assert bin_page["encoding"] == "base64" and bin_page["eof"] is False
    assert (bin_page["start_line"], bin_page["end_line"], bin_page["total_lines"], bin_page["next_line"]) == (
        None, None, None, None,
    )
    bin_line_fallback = view.read("repo/mixed_corrupt.txt", start_line=3, end_line=3)
    assert bin_line_fallback["encoding"] == "base64"
    assert base64.b64decode(bin_line_fallback["content"]) == b"\xff\xfe-bad-line\n"
    good_before = view.read("repo/mixed_corrupt.txt", start_line=1, end_line=2)
    assert good_before["encoding"] == "utf-8" and good_before["content"] == "good-1\ngood-2\n"
    assert (good_before["start_line"], good_before["end_line"], good_before["total_lines"], good_before["next_line"]) == (
        1, 2, 4, 3,
    )
    good_after = view.read("repo/mixed_corrupt.txt", start_line=4, end_line=4)
    assert good_after["encoding"] == "utf-8" and good_after["content"] == "good-4\n" and good_after["eof"] is True

    # 8. External artifacts: <= 10 MiB supports line-native read & tamper detection; > 10 MiB rejects start_line cleanly.
    if sys.platform == "linux":
        grant_root = tmp_path / "ext-grant"
        grant_root.mkdir()
        tables = tmp_path / "ext-tables"
        spilled = grant_root / "spilled.txt"
        spilled.write_bytes(b"ext-1\next-2\next-3\n")
        huge = grant_root / "huge.log"
        with huge.open("wb") as stream:
            stream.truncate(11_000_000)
            stream.seek(0)
            stream.write(b"first-huge-line\nsecond-huge-line\n")
        store = LocalReadOnlyArtifactStore()
        ext_scope = {
            "schema_version": 1,
            "kind": "task-mcp-scope",
            "run_id": "e" * 32,
            "input_digest": "f" * 64,
            "instance": "root/review",
            "tools": ["list", "query", "read"],
            "max_response_bytes": limit,
            "external_artifacts": {
                "external/spilled.txt": {
                    "handle": store.register(grant_root, "spilled.txt", media_type="text/plain", block_table_dir=tables, provenance={}),
                    "grant_root": str(grant_root),
                    "block_table_dir": str(tables),
                },
                "external/huge.log": {
                    "handle": store.register(grant_root, "huge.log", media_type="text/plain", block_table_dir=tables, provenance={}),
                    "grant_root": str(grant_root),
                    "block_table_dir": str(tables),
                },
            },
            "files": {},
        }
        ext_view = task_mcp.ResourceView(ext_scope)
        sp_p = ext_view.read("external/spilled.txt", start_line=2, end_line=2)
        assert (sp_p["content"], sp_p["start_line"], sp_p["end_line"], sp_p["total_lines"], sp_p["next_line"]) == (
            "ext-2\n", 2, 2, 3, 3,
        )
        # Tampering after line index creation is still caught on subsequent reads.
        spilled.write_bytes(b"ext-1\nTAMPR\next-3\n")
        with pytest.raises(ValueError, match="block|changed"):
            ext_view.read("external/spilled.txt", start_line=2, end_line=2)
        # > 10 MiB external artifact rejects explicit start_line cleanly but still supports default/offset reads.
        with pytest.raises(ValueError, match="10 MiB"):
            ext_view.read("external/huge.log", start_line=1)
        huge_p = ext_view.read("external/huge.log")
        assert huge_p["offset"] == 0 and huge_p["total_lines"] is None and huge_p["next_line"] is None
        assert huge_p["start_line"] == 1 and huge_p["eof"] is False


@pytest.mark.skipif(sys.platform != "linux", reason="Audited native Task MCP requires Linux")
def test_required_resource_line_paging_unread_ranges_and_full_coverage_over_stdio(
    scoped, tmp_path: Path, source_task_mcp,
):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    from ergora.evidence.mcp_cleanup import parse_audit_events

    def text_of(result) -> str:
        block = result.content[0]
        assert isinstance(block, TextContent)
        return block.text

    state, direct, _ = scoped
    request = direct["request"]
    # 23+ KiB multi-line evidence (reproducing the >8.5 KiB multi-page incident), empty evidence, and 20+ KiB single line.
    ev_multiline = "".join(f"metric_row_{i:04d} latency_ms={100 + i * 0.1:.1f} rank=0\n" for i in range(1, 601)).encode("utf-8")
    assert len(ev_multiline) > 23_000
    ev_empty = b""
    ev_long_line = (b"single_long_token_" * 1_200)
    assert len(ev_long_line) > 20_000 and b"\n" not in ev_long_line

    source_dir = tmp_path / "line-cov-input"
    workflows.prepare_input(
        state.root, "outer", "1.0.0", request["instance"], request["grant"],
        b"Inspect paged required evidence.", source_dir, 30_000,
        operator_evidence=(
            workflows.OperatorEvidence("metrics.txt", ev_multiline),
            workflows.OperatorEvidence("empty.txt", ev_empty),
            workflows.OperatorEvidence("wide.txt", ev_long_line),
        ),
    )
    prepared = workflows.inspect_input(source_dir, material=True)
    run_id = "f" * 32
    scope_path = tmp_path / f"{run_id}.scope.json"
    scope = task_mcp.freeze(prepared, run_id, scope_path, max_response_bytes=9_216)
    scope_doc = json.loads(scope_path.read_bytes())

    # Part 1: Direct ResourceView out-of-order reads, partial-line gap, and >16 gap coalescing.
    direct_view = task_mcp.ResourceView.load(scope_path, scope["sha256"])
    # Inlined resource does NOT report unread_ranges.
    inlined_uri = next(item["uri"] for item in direct_view.list()["files"] if item["inlined_in_prompt"])
    assert "unread_ranges" not in direct_view.read(inlined_uri)

    # Read lines 1..100, skip 101..120, read 121..600 -> eof=True still reports exact unread_ranges=[[101, 120]].
    r1 = direct_view.read("operator-evidence/0001", start_line=1, end_line=100)
    assert r1["unread_ranges"] == [[101, 600]]
    next_l: int | None = 121
    last_tail = None
    while next_l is not None:
        last_tail = direct_view.read("operator-evidence/0001", start_line=next_l)
        next_l = last_tail["next_line"]
    assert last_tail is not None and last_tail["eof"] is True
    assert last_tail["unread_ranges"] == [[101, 120]]

    # Reading 101..119 leaves [120, 120]; reading half of line 120 STILL keeps [120, 120] until all bytes are covered.
    r_mid = direct_view.read("operator-evidence/0001", start_line=101, end_line=119)
    assert r_mid["unread_ranges"] == [[120, 120]]
    line_120_offset = r_mid["next_offset"]
    assert line_120_offset is not None
    r_half = direct_view.read("operator-evidence/0001", offset=line_120_offset, max_bytes=10)
    assert r_half["unread_ranges"] == [[120, 120]]
    r_fill = direct_view.read("operator-evidence/0001", start_line=120, end_line=120)
    assert r_fill["unread_ranges"] == []

    # Adversarial 25 disjoint gaps coalesce cleanly to <= 16 entries and stay strictly within 4096 bytes.
    tight_view = task_mcp.ResourceView({**scope_doc, "max_response_bytes": 4_096})
    gap_page = None
    for line_no in range(2, 60, 2):
        gap_page = tight_view.read("operator-evidence/0001", start_line=line_no, end_line=line_no)
        assert task_mcp._serialized_response_bytes(gap_page) <= 4_096
    assert gap_page is not None
    assert len(gap_page["unread_ranges"]) == task_mcp._MAX_UNREAD_RANGES
    assert gap_page["unread_ranges"][0] == [1, 1] and gap_page["unread_ranges"][-1][1] == 600

    # Part 2: Full end-to-end stdio MCP round-trip with line-native paging + verify_reads + Antigravity digest crosscheck.
    audit_path = tmp_path / "line-cov.mcp-native.jsonl"

    async def exercise(stderr):
        read_texts: list[str] = []
        async with (
            stdio_client(StdioServerParameters(**task_mcp.launch(scope, audit_path)), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
            read_props = list(tools["read"].input_schema["properties"])
            assert read_props[:3] == ["path", "start_line", "end_line"]

            # Page operator-evidence/0001 purely with start_line=next_line.
            rebuilt_multi = bytearray()
            page_count = 0
            cur_line: int | None = None
            while True:
                args = {"path": "operator-evidence/0001"} if cur_line is None else {
                    "path": "operator-evidence/0001", "start_line": cur_line,
                }
                res = await session.call_tool("read", args)
                assert not res.is_error, res.content
                raw_text = text_of(res)
                read_texts.append(raw_text)
                page = json.loads(raw_text)
                assert task_mcp._serialized_response_bytes(page) <= 9_216
                rebuilt_multi.extend(page["content"].encode("utf-8"))
                page_count += 1
                if page["eof"]:
                    assert page["next_line"] is None and page["unread_ranges"] == []
                    break
                assert page["unread_ranges"] == [[page["next_line"], 600]]
                cur_line = page["next_line"]
            assert page_count >= 3 and bytes(rebuilt_multi) == ev_multiline

            # Verify empty required evidence fails verify_reads BEFORE reading, then passes AFTER reading.
            for entry in json.loads(text_of(await session.call_tool("list", {})))["files"]:
                if entry["inlined_in_prompt"] or entry["uri"].startswith("operator-evidence/"):
                    continue
                offset: int | None = 0
                while offset is not None:
                    res = await session.call_tool("read", {"path": entry["uri"], "offset": offset})
                    assert not res.is_error
                    raw_text = text_of(res)
                    read_texts.append(raw_text)
                    offset = json.loads(raw_text)["next_offset"]

            # Page wide single-line evidence via offset=next_offset when line_truncated=True.
            rebuilt_wide = bytearray()
            w_res = await session.call_tool("read", {"path": "operator-evidence/0003"})
            assert not w_res.is_error
            while True:
                raw_text = text_of(w_res)
                read_texts.append(raw_text)
                w_page = json.loads(raw_text)
                assert task_mcp._serialized_response_bytes(w_page) <= 9_216
                rebuilt_wide.extend(w_page["content"].encode("utf-8"))
                if w_page["eof"]:
                    assert w_page["unread_ranges"] == []
                    break
                assert w_page["line_truncated"] is True and w_page["next_line"] is None
                assert w_page["unread_ranges"] == [[1, 1]]
                w_res = await session.call_tool("read", {"path": "operator-evidence/0003", "offset": w_page["next_offset"]})
                assert not w_res.is_error
            assert bytes(rebuilt_wide) == ev_long_line

            # Still missing empty operator-evidence/0002 -> verify_reads fails closed!
            with pytest.raises(ValueError, match="operator-evidence/0002"):
                task_mcp.verify_reads(scope_doc, audit_path.read_bytes())

            # Now read empty operator-evidence/0002 -> unread_ranges=[], total_lines=0, eof=True.
            e_res = await session.call_tool("read", {"path": "operator-evidence/0002"})
            assert not e_res.is_error
            e_text = text_of(e_res)
            read_texts.append(e_text)
            e_page = json.loads(e_text)
            assert (e_page["total_lines"], e_page["eof"], e_page["unread_ranges"]) == (0, True, [])

        return read_texts

    with (tmp_path / "line-cov.stderr").open("w", encoding="utf-8") as stderr:
        read_texts = asyncio.run(exercise(stderr))

    audit_raw = audit_path.read_bytes()
    events = parse_audit_events(audit_raw, "Line-paged audit")
    # Every start_line read recorded exact matching operation.offset == read.offset.
    read_events = [e for e in events if e.get("tool") == "read" and e.get("success") is True]
    assert any(e["read"]["offset"] > 0 for e in read_events)
    assert all(e["operation"]["offset"] == e["read"]["offset"] for e in read_events)

    assert task_mcp.verify_native(audit_path, scope["sha256"], expected_tools=scope_doc["tools"])["ready"]
    assert task_mcp.verify_cleanup(audit_raw, scope["sha256"])["state"] == "closed"

    # Cross-check intact native read digests (simulating Antigravity stdout.txt).
    from ergora.identity import canonical_sha256

    delivered = frozenset(canonical_sha256(json.loads(text)) for text in read_texts)
    coverage = task_mcp.verify_reads(scope_doc, audit_raw, delivered_output_digests=delivered)["attachments"]
    assert len(coverage) == 6
    assert all(item["covered_bytes"] == item["size"] for item in coverage.values())


@pytest.mark.skipif(sys.platform != "linux", reason="Audited native Task MCP requires Linux")
def test_grep_scoped_path_filtering_pagination_and_security_over_stdio(
    scoped, tmp_path: Path, source_task_mcp,
):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    from ergora.evidence.mcp_cleanup import parse_audit_events

    def text_of(result) -> str:
        block = result.content[0]
        assert isinstance(block, TextContent)
        return block.text

    limit = 4_096
    payloads = {
        "README.md": b"intro TOKEN top\n",
        "src/a.py": "".join(f"a_line_{i:03d} TOKEN value\n" for i in range(1, 45)).encode("utf-8"),
        "src/sub/b.py": b"sub-1\nsub-2 TOKEN nested\n",
        "src_extra/c.py": b"sibling TOKEN must not match repo/src\n",
        "tests/test_a.py": b"test TOKEN elsewhere\n",
    }
    scope_doc = _seal_repo_view(tmp_path, "scoped-grep", payloads, max_response_bytes=limit)
    view = task_mcp.ResourceView(scope_doc)

    def collect(path: str = "", **kwargs) -> tuple[list[dict], int, int]:
        hits: list[dict] = []
        cursor: int | None = 0
        scanned = 0
        pages = 0
        while cursor is not None:
            page = view.grep("TOKEN", path=path, cursor=cursor, **kwargs)
            assert task_mcp._serialized_response_bytes(page) <= limit
            hits.extend(page["hits"])
            scanned += page["scanned_bytes"]
            assert page["next_cursor"] is None or page["next_cursor"] > cursor
            cursor = page["next_cursor"]
            pages += 1
        return hits, scanned, pages

    all_hits, _, _ = collect()
    repo_hits, _, _ = collect("repo")
    assert all_hits == repo_hits and len(all_hits) == 48

    # Directory prefix filtering excludes sibling prefix `repo/src_extra/c.py` and never reads outside files.
    other_res = view.contents["repo/tests/test_a.py"]
    assert isinstance(other_res, task_mcp._SnapshotResource)
    orig_read = other_res.read
    other_res.read = lambda s, e: pytest.fail("grep(path='repo/src') must not read outside files")  # type: ignore[method-assign]
    src_hits, src_scanned, src_pages = collect("repo/src")
    other_res.read = orig_read  # type: ignore[method-assign]

    assert src_pages >= 2
    assert src_hits == [h for h in all_hits if h["uri"].startswith("repo/src/")]
    assert all(h["uri"] in ("repo/src/a.py", "repo/src/sub/b.py") for h in src_hits)
    assert src_scanned > 0
    full_src_page = task_mcp.ResourceView({**scope_doc, "max_response_bytes": 65_536}).grep("TOKEN", path="repo/src")
    assert full_src_page["scanned_bytes"] == len(payloads["src/a.py"]) + len(payloads["src/sub/b.py"])

    # Exact single-file scope + small max_hits pagination.
    file_hits, _, file_pages = collect("repo/src/sub/b.py", max_hits=1)
    assert file_pages == 2
    assert file_hits == [{"uri": "repo/src/sub/b.py", "offset": 12, "line": 2, "preview": "sub-2 TOKEN nested"}]
    with pytest.raises(ValueError):
        view.grep("TOKEN", path="repo/src/sub/b.py", cursor=len(payloads["src/sub/b.py"]) + 1)

    # Empty repo_view accepts path="" and path="repo".
    empty_repo_view = task_mcp.ResourceView(_seal_repo_view(tmp_path, "empty-grep", {}, max_response_bytes=limit))
    for p in ("", "repo"):
        assert empty_repo_view.grep("TOKEN", path=p) == {"hits": [], "scanned_bytes": 0, "next_cursor": None}

    # Path traversal, outside-scope namespaces, missing repo/ prefix, unknown paths, and bad types fail closed.
    for bad_path in (
        "../secret",
        "/etc/passwd",
        "C:/secret",
        "repo/../src",
        "repo//src",
        "repo/src/",
        "repo\x00src",
        "repo/.git/config",
        "definitions",
        "definitions/agent/foo/1.0.0/instructions.md",
        "operator-evidence",
        "operator-evidence/0001",
        "external/events",
        "repo/nonexistent",
        "a" * 1_200,
    ):
        with pytest.raises(ValueError):
            view.grep("TOKEN", path=bad_path)
    with pytest.raises(ValueError, match="did you mean 'repo/src/a.py'"):
        view.grep("TOKEN", path="src/a.py")
    with pytest.raises(ValueError):
        view.grep("TOKEN", path=123)  # type: ignore[arg-type]

    # End-to-end stdio MCP round-trip verifying tool schema, scoped grep, error handling, and audit receipts.
    scope_path = tmp_path / "scoped-grep.scope.json"
    scope_bytes = json.dumps(scope_doc, sort_keys=True, ensure_ascii=False).encode("utf-8")
    scope_path.write_bytes(scope_bytes)
    scope_sha = hashlib.sha256(scope_bytes).hexdigest()
    audit_path = tmp_path / "scoped-grep.mcp-native.jsonl"

    async def exercise(stderr):
        cfg = task_mcp.launch({"path": str(scope_path), "sha256": scope_sha}, audit_path)
        async with (
            stdio_client(StdioServerParameters(**cfg), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert "path" in tools["grep"].input_schema["properties"]

            res_scoped = await session.call_tool("grep", {"literal": "TOKEN", "path": "repo/src/sub"})
            assert not res_scoped.is_error
            assert json.loads(text_of(res_scoped))["hits"] == file_hits

            res_empty = await session.call_tool("grep", {"literal": "TOKEN", "path": ""})
            assert not res_empty.is_error and json.loads(text_of(res_empty))["hits"]

            res_bad = await session.call_tool("grep", {"literal": "TOKEN", "path": "../escape"})
            assert res_bad.is_error

    with (tmp_path / "scoped-grep.stderr").open("w", encoding="utf-8") as stderr:
        asyncio.run(exercise(stderr))

    audit_raw = audit_path.read_bytes()
    events = parse_audit_events(audit_raw, "Scoped grep audit")
    grep_ops = [e["operation"] for e in events if e.get("tool") == "grep"]
    assert [(op["success"], op["uri"]) for op in grep_ops] == [
        (True, "repo/src/sub"),
        (True, "repo"),
        (False, "../escape"),
    ]
    assert task_mcp.verify_native(audit_path, scope_sha, expected_tools=scope_doc["tools"])["ready"]
    assert task_mcp.verify_cleanup(audit_raw, scope_sha)["state"] == "closed"


def test_wave19a_audit_edge_cases_empty_reopen_utf8_bounds_and_external_blocks(scoped, tmp_path: Path):
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    state, direct, _ = scoped
    request = direct["request"]

    # 1. File-backed empty required resource removed after load MUST fail closed (never earn coverage).
    empty_input = tmp_path / "empty-reopen-input"
    workflows.prepare_input(
        state.root, "outer", "1.0.0", request["instance"], request["grant"],
        b"Check empty file verification.", empty_input, 30_000,
        operator_evidence=(workflows.OperatorEvidence("empty.txt", b""),),
    )
    run_id = "9" * 32
    run_input = tmp_path / f"{run_id}.input"
    shutil.copytree(empty_input, run_input)
    empty_prepared = workflows.inspect_input(run_input, material=True)
    empty_scope_path = tmp_path / f"{run_id}.scope.json"
    empty_scope = task_mcp.freeze(empty_prepared, run_id, empty_scope_path, reference_input=True, max_response_bytes=9_216)
    empty_view = task_mcp.ResourceView.load(empty_scope_path, empty_scope["sha256"])
    empty_uri = empty_view._evidence_selectors["operator-evidence/0001"]
    (run_input / "assets" / empty_uri).unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        empty_view.read("operator-evidence/0001")
    assert empty_uri not in empty_view._read_spans

    # 2. Malformed byte before newline is NOT trimmed as incomplete UTF-8; 1-byte line-mode refuses split CRLF/UTF-8.
    edge_doc = _seal_repo_view(
        tmp_path,
        "edge-utf8",
        {
            "bad_tail.txt": b"ok\xff\nnext\n",
            "crlf_start.txt": b"\r\nx",
            "utf8_start.txt": "é\n".encode(),
            "bad_lead.txt": b"\xc3A\n",
            "byte_utf8.txt": "Aé".encode(),
        },
        max_response_bytes=4_096,
    )
    edge_view = task_mcp.ResourceView(edge_doc)
    bad_line = edge_view.read("repo/bad_tail.txt", start_line=1, end_line=1)
    assert bad_line["encoding"] == "base64" and base64.b64decode(bad_line["content"]) == b"ok\xff\n"
    assert bad_line["next_offset"] == 4 and "line_truncated" not in bad_line
    with pytest.raises(ValueError, match="too small"):
        edge_view.read("repo/crlf_start.txt", start_line=1, max_bytes=1)
    with pytest.raises(ValueError, match="too small"):
        edge_view.read("repo/utf8_start.txt", start_line=1, max_bytes=1)
    # Malformed lead byte (b"\xc3A\n") is not a valid split UTF-8 char and falls back cleanly to base64.
    bad_lead = edge_view.read("repo/bad_lead.txt", start_line=1, max_bytes=1)
    assert bad_lead["encoding"] == "base64" and base64.b64decode(bad_lead["content"]) == b"\xc3"
    # Explicit byte-mode preserves exact requested 2-byte base64 window even under an explicit response limit.
    raw_byte = edge_view.read("repo/byte_utf8.txt", offset=0, max_bytes=2)
    assert raw_byte["encoding"] == "base64" and base64.b64decode(raw_byte["content"]) == "Aé".encode()[:2]
    assert raw_byte["next_offset"] == 2

    # 3. Non-monotone unread_ranges transition: closing a gap makes 2 complete lines fit even when 1 line exceeds limit.
    non_mono_body = ("x" * 3_640 + "\n" + "\n" + "z" * 80 + "\n" + "d\n" + "e\n").encode("utf-8")
    nm_input = tmp_path / "non-mono-input"
    workflows.prepare_input(
        state.root, "outer", "1.0.0", request["instance"], request["grant"],
        b"Test non-monotone gap closure.", nm_input, 30_000,
        operator_evidence=(workflows.OperatorEvidence("gap.txt", non_mono_body),),
    )
    nm_scope_path = tmp_path / "non-mono.scope.json"
    task_mcp.freeze(workflows.inspect_input(nm_input, material=True), "8" * 32, nm_scope_path, max_response_bytes=4_096)
    nm_doc = json.loads(nm_scope_path.read_bytes())
    mixed_uri = "definitions/agent/architecture-reviewer/1.0.0/skills/architecture-evidence/references/mixed.bin"
    mixed_raw = b"a\n\xff\n"
    nm_doc["files"][mixed_uri] = {
        "size": len(mixed_raw),
        "sha256": hashlib.sha256(mixed_raw).hexdigest(),
        "content_base64": base64.b64encode(mixed_raw).decode("ascii"),
        "sources": deepcopy(
            nm_doc["files"]["definitions/agent/architecture-reviewer/1.0.0/skills/architecture-evidence/references/leaf.bin"]["sources"]
        ),
    }
    nm_view = task_mcp.ResourceView(nm_doc)
    nm_view.read("operator-evidence/0001", start_line=3, end_line=4)
    p12 = nm_view.read("operator-evidence/0001", start_line=1)
    assert task_mcp._serialized_response_bytes(p12) <= 4_096
    assert (p12["start_line"], p12["end_line"]) == (1, 2)
    assert "line_truncated" not in p12 and p12["unread_ranges"] == [[5, 5]]

    # 4. Base64 page on required mixed resource reports unread_ranges=[] once complete.
    m1 = nm_view.read(mixed_uri, start_line=1, end_line=1)
    assert m1["encoding"] == "utf-8" and m1["unread_ranges"] == [[2, 2]]
    m2 = nm_view.read(mixed_uri, start_line=2, end_line=2)
    assert m2["encoding"] == "base64" and m2["unread_ranges"] == []

    # 5. Scope admission rejects a 65-CJK-tail unreadable URI but admits a 63-CJK-tail readable UTF-8 URI.
    long_rel = "/".join(["界" * 80] * 7 + ["界" * 65])
    unreadable_doc = _seal_repo_view(tmp_path, "unreadable-uri", {long_rel: b"X"}, max_response_bytes=4_096)
    with pytest.raises(ValueError, match="Task MCP read response metadata exceeds response byte limit"):
        task_mcp.ResourceView(unreadable_doc)
    readable_rel = "/".join(["界" * 80] * 7 + ["界" * 63])
    readable_view = task_mcp.ResourceView(
        _seal_repo_view(tmp_path, "readable-uri", {readable_rel: b"X"}, max_response_bytes=4_096)
    )
    readable_page = readable_view.read("repo/" + readable_rel)
    assert readable_page["content"] == "X" and task_mcp._serialized_response_bytes(readable_page) <= 4_096

    # 6. Failed grep with falsy non-string path records uri=None, and long unknown path error is bounded.
    bad_grep_audit = task_mcp._audit_call(edge_view, "grep", False, {"content": []}, {"literal": "x", "path": False})
    assert bad_grep_audit["operation"]["uri"] is None
    with pytest.raises(ValueError, match=r"\.\.\.") as long_grep_err:
        edge_view.grep("x", path="repo/" + "😀" * 1_090)
    assert len(str(long_grep_err.value).encode("utf-8")) < 2_048

    # 7. External line indexing streams each storage block once (not 64 KiB at a time) and uses exact 10 MiB cutoff.
    if sys.platform == "linux":
        grant_root = tmp_path / "ext-block-grant"
        grant_root.mkdir()
        tables = tmp_path / "ext-block-tables"
        big_block_file = grant_root / "oneblock.txt"
        big_block_file.write_bytes(b"line1\n" + b"a" * 200_000 + b"\nline3\n")
        exact_10m_plus = grant_root / "ten_million_one.txt"
        with exact_10m_plus.open("wb") as stream:
            stream.truncate(10_000_001)
            stream.seek(0)
            stream.write(b"row1\nrow2\n")
        over_10mib = grant_root / "over_10mib.txt"
        with over_10mib.open("wb") as stream:
            stream.truncate((10 << 20) + 1)
            stream.seek(0)
            stream.write(b"row1\n")
        store = LocalReadOnlyArtifactStore()
        ext_doc = {
            "schema_version": 1,
            "kind": "task-mcp-scope",
            "run_id": "7" * 32,
            "input_digest": "6" * 64,
            "instance": "root/review",
            "tools": ["list", "query", "read"],
            "max_response_bytes": 9_216,
            "external_artifacts": {
                "external/oneblock.txt": {
                    "handle": store.register(
                        grant_root, "oneblock.txt", media_type="text/plain",
                        block_table_dir=tables, provenance={}, block_bytes=262_144,
                    ),
                    "grant_root": str(grant_root),
                    "block_table_dir": str(tables),
                },
                "external/ten_million_one.txt": {
                    "handle": store.register(grant_root, "ten_million_one.txt", media_type="text/plain", block_table_dir=tables, provenance={}),
                    "grant_root": str(grant_root),
                    "block_table_dir": str(tables),
                },
                "external/over_10mib.txt": {
                    "handle": store.register(grant_root, "over_10mib.txt", media_type="text/plain", block_table_dir=tables, provenance={}),
                    "grant_root": str(grant_root),
                    "block_table_dir": str(tables),
                },
            },
            "files": {},
        }
        ext_view = task_mcp.ResourceView(ext_doc)
        ext_res = ext_view.external["external/oneblock.txt"]
        calls: list[tuple[int, int]] = []
        orig_ext_read = ext_res.read

        def counting_ext_read(start: int, end: int) -> bytes:
            calls.append((start, end))
            return orig_ext_read(start, end)

        ext_res.read = counting_ext_read  # type: ignore[method-assign]
        p_l3 = ext_view.read("external/oneblock.txt", start_line=3, end_line=3)
        assert p_l3["content"] == "line3\n"
        # Indexing performed 1 single 262144-byte storage-block read (not 4 separate 64 KiB reads).
        assert calls[0] == (0, big_block_file.stat().st_size)
        assert len(calls) <= 3

        # 10,000,001 bytes (< 10 MiB) succeeds with start_line=1; 10 MiB + 1 rejects with "10 MiB".
        assert ext_view.read("external/ten_million_one.txt", start_line=1, end_line=2)["content"] == "row1\nrow2\n"
        with pytest.raises(ValueError, match="10 MiB"):
            ext_view.read("external/over_10mib.txt", start_line=1)
