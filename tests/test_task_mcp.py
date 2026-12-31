"""Task-scoped fixed resources and actual official SDK stdio connections."""

import asyncio
import base64
import builtins
import hashlib
import hmac
import importlib.util
import os
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import warnings
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
from dataclasses import replace
from functools import partial
from json import dumps, loads
from pathlib import Path

import jsonschema
import pytest
from fixtures.task_mcp_support import (
    READ,
    add_skill_attachment,
    checkout,
    commit_text,
    external_grant,
    external_scope,
    frozen_git_scope,
    global_hint_scope,
    grep_view,
    install_fan_in_workflow,
    json_lines,
    make_claim_scope,
    make_mounted_resources,
    make_scoped,
    make_snapshot_scope,
    native_attachment_reads,
    open_scope,
    read_step,
    read_transcript,
    record_result,
    record_review,
    repo_manifest,
    review_input,
    run_client,
    run_review,
    seal_repo_view,
    snapshot,
    stdio_session,
    synthetic_read_scope,
    tool_text,
    touch_mcp,
    truncate_first_tool_output,
    valid_cleanup_events,
    valid_native_events,
    valid_read_events,
)
from fixtures.task_mcp_support import (
    git as run_git,
)
from fixtures.workflow_support import canonical as _canonical_bytes
from fixtures.workflow_support import sha as _json_digest
from pytest import mark, raises

import ergora.agents.attempts.invocation as agents
import ergora.agents.mcp.audit as mcp_audit
import ergora.agents.mcp.resources as mcp_resources
import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.mcp.search as mcp_search
import ergora.agents.mcp.server as task_mcp
import ergora.agents.mcp.view as mcp_view
import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.definitions.workflows as workflows
from ergora._paths import IMPORT_ROOT
from ergora.agents import run_inspection
from ergora.agents.attempts import run_admission, run_delivery
from ergora.agents.backend_adapters import antigravity
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.base import Invocation
from ergora.agents.backend_adapters.registry import for_binding
from ergora.agents.mcp.audit import IncompleteResourceCoverageError, verify_native, verify_reads
from ergora.agents.mcp.scope import freeze as freeze_scope
from ergora.agents.mcp.server import launch as launch_server
from ergora.agents.mcp.view import ResourceView
from ergora.agents.repository import git_blobs, git_object_store, git_proxy, git_worker, repo_views
from ergora.agents.repository.repo_views import materialize_repo_view, verify_repo_materialization
from ergora.autopilot import handoff
from ergora.autopilot.coordination import engine, observer_input
from ergora.autopilot.inputs import _grants, _snapshots, _views
from ergora.autopilot.prompts import _capacity, _task_context, _upstream
from ergora.autopilot.state import _store
from ergora.definitions.workflows import OperatorEvidence, inspect_input
from ergora.evidence import git_commands, mcp_cleanup
from ergora.evidence.mcp_cleanup import parse_audit_events, verify_cleanup
from ergora.interfaces.cli import main
from ergora.runtime import landlock
from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS
from ergora.runtime.process import process_identity, processes
from ergora.storage import verification_cache
from ergora.storage.git import GitLimits
from ergora.storage.state import State

_linux_stdio = pytest.mark.skipif(sys.platform != "linux", reason="Native Task MCP requires Linux")
_landlock = pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux Landlock")


def test_task_mcp_isolated_launcher_disables_bytecode(tmp_path):
    scope = {"path": str(tmp_path / "scope"), "sha256": "a" * 64}
    audit = tmp_path / "audit"
    config = launch_server(scope, audit)
    assert config["args"][:4] == ["-I", "-B", "-m", "ergora.agents.mcp.server"]
    assert mcp_cleanup.launch_scope(config) == (Path(scope["path"]), scope["sha256"], audit)
    config["args"].remove("-B")
    with raises(ValueError, match="launcher"):
        mcp_cleanup.launch_scope(config)


def _sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def _read_json(path):
    return loads(Path(path).read_bytes())


def _assert_fields(document, **expected):
    """Require each named field, including exact JSON boolean and null types."""
    for key, value in expected.items():
        actual = document[key]
        if value is None or isinstance(value, bool):
            assert actual is value, key
        else:
            assert actual == value, key


def _input_cli(state, prepared, command, *args):
    return main(["--home", str(state.root), "workflow", "plumbing", command, "demo", prepared["path"], *args])


def _wire_size(payload: dict) -> int:
    """Count the server's compact UTF-8 JSON wire text."""
    return len(dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


scoped = pytest.fixture(make_scoped)


@pytest.fixture(name="state")
def _scoped_state(scoped):
    return scoped[0]


@pytest.fixture(name="prepared")
def _scoped_input(scoped):
    return scoped[1]


@pytest.fixture(name="scope")
def _scoped_resources(scoped):
    return scoped[2]


def test_all_ancestors_and_skill_attachments_are_fixed_without_exposing_siblings_or_unlisted_files(scoped):
    _, prepared, scope = scoped
    view = open_scope(scope)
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


@mark.parametrize("path", ["../scope.json", "/etc/passwd", "C:/secret", "\\\\server\\share", "definitions/../index.json",
                                  "definitions//agent", "definitions\0private", "workspace/README.md",
                                  "definitions/agent/sibling-reviewer/1.0.0/instructions.md"])
def test_tool_paths_cannot_escape_or_read_other_input_assets(scope, path):
    view = open_scope(scope)
    for operation in (view.read, view.list):
        with raises(ValueError, match="Task MCP resource requires a portable relative path|Unknown task resource"):
            operation(path)


def test_unknown_long_resource_skips_closest_match_and_bounds_error(claim_scope, monkeypatch):
    _, path, scope = claim_scope
    view = ResourceView.load(path, scope["sha256"])
    monkeypatch.setattr(mcp_view, "get_close_matches", lambda *a, **kw: pytest.fail("unexpected closest-match lookup"))
    with raises(ValueError, match="Unknown task resource") as unknown:
        view.read("x" * 4096)
    assert "x" * 256 in str(unknown.value) and "x" * 257 not in str(unknown.value)
    assert "..." in str(unknown.value) and "Call list()" in str(unknown.value)


def test_pages_reassemble_exact_bytes_and_keep_complete_metadata(scope):
    view = open_scope(scope)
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
    assert bytes(content) == view.contents[uri] and _sha256(content) == page["sha256"]
    with raises(ValueError, match="Read offset at /: -1 is less than the minimum of 0"):
        view.read(uri, offset=-1)
    with raises(ValueError, match="Read page size at /: True is not of type"):
        view.read(uri, max_bytes=True)
    with raises(ValueError, match="List page size at /: 101 is greater than the maximum of 100"):
        view.list(max_entries=101)


@mark.parametrize("scoped", [6_000], indirect=True)
def test_standalone_scope_uses_verified_original_snapshot(scoped, tmp_path, monkeypatch, capsys, source_task_mcp):
    from mcp.types import CallToolResult, TextContent

    state, prepared, inline = scoped
    original = open_scope(inline)
    binary = next(uri for uri in original.contents if uri.endswith("/leaf.bin"))
    cross_block = {"path": binary, "offset": 65_530, "max_bytes": 20}
    expected = original.read(**cross_block)

    def decode_text_result(result: CallToolResult) -> dict:
        assert not result.is_error
        block, = result.content
        assert isinstance(block, TextContent)
        return loads(block.text)

    async def read_native(config, stderr):
        async with stdio_session(config, stderr) as session:
            assert sorted(session.tools) == ["list", "read"]
            listing = await session.raw_call("list", {})
            assert decode_text_result(listing) == original.list()
            assert (await session.raw_call("read", {"path": "workspace/README.md"})).is_error
            ranged = await session.raw_call("read", cross_block)
            assert decode_text_result(ranged) == expected
            for entry in original.list()["files"]:
                if entry["inlined_in_prompt"]:
                    continue
                uri, offset = entry["uri"], 0
                while offset is not None:
                    result = await session.raw_call("read", {"path": uri, "offset": offset})
                    page = decode_text_result(result)
                    assert page == original.read(uri, offset)
                    offset = page["next_offset"]

    def local_agent(*args, task_mcp, **kwargs):
        run_client(read_native, tmp_path / "snapshot-native.stderr", task_mcp)
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(agents, "invoke", local_agent)
    assert _input_cli(state, prepared, "run-input", "--mode", "task-mcp", "--input-digest", prepared["digest"]) == 0
    run = loads(capsys.readouterr().out)
    assert not run["formal_execution_authorized"] and run["policy"]["requested_permissions"] == READ
    scope = run["task_mcp"]["scope"]
    scope_path = Path(scope["path"])
    document = _read_json(scope_path)
    assert document["input_digest"] == prepared["digest"] == scope["input_digest"]
    assert all("asset_path" in entry and "content_base64" not in entry for entry in document["files"].values())
    assert scope_path.stat().st_size < Path(inline["path"]).stat().st_size // 4
    native_audit = Path(run["task_mcp"]["native"]["receipt"]).read_bytes()
    coverage = verify_reads(document, native_audit)["attachments"]
    assert {uri for uri, row in coverage.items() if row["size"] == row["covered_bytes"]} == {
        entry["uri"] for entry in original.list()["files"] if not entry["inlined_in_prompt"]
    }
    assert verify_cleanup(native_audit, scope["sha256"])["state"] == "closed"

    detached = tmp_path / "detached"
    detached.mkdir()
    snapshot = Path(run["input_path"])
    cold_snapshot = detached / snapshot.name
    shutil.copytree(snapshot, cold_snapshot)
    cold_scope = detached / scope_path.name
    shutil.copyfile(scope_path, cold_scope)
    assert inspect_input(cold_snapshot)["digest"] == prepared["digest"]
    view = ResourceView.load(cold_scope, scope["sha256"])
    assert view.list() == original.list() and view.read(**cross_block) == expected
    mismatched_scope = cold_scope.with_name("0" * 32 + ".scope.json")
    shutil.copyfile(cold_scope, mismatched_scope)
    with raises(ValueError, match="original run"):
        ResourceView.load(mismatched_scope, scope["sha256"])

    changed = cold_snapshot / "assets" / document["files"][binary]["asset_path"]
    with changed.open("r+b") as stream:
        stream.seek(65_536)
        value = stream.read(1)[0]
        stream.seek(65_536)
        stream.write(bytes([value ^ 0xff]))
    with raises(ValueError, match="block changed"):
        view.read(**cross_block)
    with raises(ValueError, match="scope identity"):
        ResourceView.load(cold_scope, scope["sha256"])
    assert open_scope(inline).read(**cross_block) == expected


@mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_modified_resource_links_and_special_files_are_rejected(prepared, tmp_path, kind):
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
    reason = {
        "symlink": "Task MCP trees cannot contain symlinks or reparse points",
        "hardlink": "Task MCP resources must be ordinary files without hard links",
        "fifo": "Task MCP bundles cannot contain special files",
    }[kind]
    with raises((OSError, ValueError), match=reason):
        freeze_scope(prepared, "b" * 32, tmp_path / "refused-scope.json")
    assert not (tmp_path / "refused-scope.json").exists()


def test_replaced_file_between_inventory_and_open_is_not_followed(prepared, tmp_path, monkeypatch):
    original = mcp_cleanup.fixed_scope_bytes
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
    monkeypatch.setattr(mcp_cleanup, "fixed_scope_bytes", replaced)
    with raises(OSError, match="Too many levels of symbolic links"):
        freeze_scope(prepared, "b" * 32, tmp_path / "refused-scope.json")
    assert called and not (tmp_path / "refused-scope.json").exists()


def test_actual_official_sdk_stdio_roundtrip_and_missing_server(scope, tmp_path, source_task_mcp):
    audit = tmp_path / "preflight.jsonl"
    result = asyncio.run(task_mcp.probe(launch_server(scope, audit), tmp_path / "probe.stderr"))
    assert result["initialized"] and result["tools"] == ["list", "read"]
    assert verify_native(audit, scope["sha256"])["ready"]
    events = [loads(line) for line in audit.read_text().splitlines()]
    start = next(event for event in events if event.get("event") == "started")
    assert not any("KEY" in key or "TOKEN" in key or key == "PYTHONPATH" for key in start["environment_keys"])
    assert any(event.get("event") == "closed" for event in events)
    with raises(ValueError, match="preflight failed"):
        asyncio.run(task_mcp.probe({"command": str(tmp_path / "missing"), "args": []}, tmp_path / "failed.stderr"))


def test_probe_reports_nested_transport_error_and_failed_stage(scope, tmp_path, monkeypatch, source_task_mcp):
    from mcp import ClientSession

    async def broken_list(self):
        raise ExceptionGroup("transport", [ExceptionGroup("reader", [OSError("pipe closed")])])

    monkeypatch.setattr(ClientSession, "list_tools", broken_list)
    stderr = tmp_path / "attempt.mcp-preflight.stderr"
    with raises(ValueError) as error:
        asyncio.run(task_mcp.probe(launch_server(scope, tmp_path / "preflight.jsonl"), stderr))
    for detail in ("tools/list", "transport", "reader", "OSError", "pipe closed"):
        assert detail in str(error.value)
        assert detail in stderr.read_text()


@mark.parametrize(("platform", "message"), [("win32", "Linux or WSL2"), ("linux", "Linux Landlock LSM")])
def test_antigravity_task_mcp_requires_linux_landlock(monkeypatch, platform, message):
    backend = AntigravityBackend({"tool": "antigravity-cli"})
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(False, None, platform, "", 0, "off"))
    with raises(ValueError, match=message):
        backend.check_mode("task-mcp")
    policy = backend.composition_policy("task-mcp")["capabilities"]
    assert policy["backend_sandbox"]["status"] == policy["task_mcp"]["status"] == "unsupported"


@_landlock
def test_antigravity_task_mcp_private_registration_and_hook(prepared, tmp_path, monkeypatch):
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
    scope = freeze_scope(
        prepared, "a" * 32, tmp_path / "agy-scope.json", max_response_bytes=adapter.max_task_mcp_response_bytes(),
    )
    server = launch_server(scope, audit)
    request = Invocation("reviewer", "Inspect.", cwd, protocol, 10, None, "task-mcp", server)
    try:
        argv, stdin = adapter.command(request)
        notice = loads(stdin)["message"]["content"].split("\n\n", 1)[0]
        assert "mcp_ergora_task_list, mcp_ergora_task_read" in notice and "operator-evidence/0001" in notice
        assert argv[argv.index("--agent") + 1] == "ergora-task-mcp"
        assert "--disable-slash-commands" in argv and "--sandbox" not in argv
        settings = loads(argv[argv.index("--settings") + 1])
        assert settings["toolPermission"] == "request-review"
        assert settings["permissions"]["allow"] == ["mcp(ergora_task/list)", "mcp(ergora_task/read)"]
        assert set(settings["permissions"]["deny"]) == {
            "command(*)", "read_file(*)", "read_file(/)", "write_file(*)", "write_file(/)",
            "read_url(*)", "download_url(*)", "execute_url(*)", "unsandboxed(*)",
        }
        policy = _read_json(argv[argv.index('--policy-json') + 1])
        scratch = Path(policy["workspace"]).parent
        private = scratch / "home/.gemini"
        config = private / "config"
        registry = config / "mcp_config.json"
        assert stat.S_IMODE(registry.stat().st_mode) == 0o400 and not registry.is_symlink()
        assert _read_json(registry) == {"mcpServers": {"ergora_task": {
            **server, "enabledTools": ["list", "read"], "tools": {"list": {"eager": True}, "read": {"eager": True}},
            "timeoutSeconds": 10,
        }}}
        definition = private / "agents/ergora-task-mcp.md"
        assert definition.samefile(config / "agents/ergora-task-mcp.md")
        assert (definition.read_text() + stdin).count("Ergora task-mcp mode.") == 1
        assert 'tools: ["finish"]' in definition.read_text()
        for name in ("antigravity-oauth-token", "installation_id"):
            copy = private / "antigravity-cli" / name
            assert copy.read_bytes() == (account / name).read_bytes()
            assert stat.S_IMODE(copy.stat().st_mode) == 0o400 and not copy.samefile(account / name)
        assert not any(Path(p).is_relative_to(host) for p in policy["readonly_paths"] + policy["writable_paths"])
        assert list(cwd.iterdir()) == []
        hook, = _read_json(config / 'hooks.json').values()
        rule, = hook["PreToolUse"]
        assert rule["matcher"] == "*"
        command = shlex.split(rule["hooks"][0]["command"])
        allow = {"mcp_ergora_task_list", "mcp_ergora_task_read", "finish"}
        for name in (*allow, "manage_task", "list_resources", "read_resource", "run_command", "read_file",
                     "write_to_file", "mcp_other_read", "mcp_ergora_task_reader", None):
            result = subprocess.run(command, input=dumps({"toolCall": {"name": name}}),
                                    text=True, capture_output=True, check=True)
            assert loads(result.stdout)["decision"] == ("allow" if name in allow else "deny")
    finally:
        adapter.cleanup_invocation(request)
    assert not scratch.exists()
    assert all(file.read_bytes() == b"ambient fixture\n" for file in ambient.iterdir())
    assert not (host / ".gemini/agents").exists()
    audit.write_text("existing receipt")
    with raises(FileExistsError) as blocked:
        adapter.command(request)
    assert blocked.value.filename == str(audit) and audit.read_text() == "existing receipt"
    (cwd / "workspace-file").touch()
    with raises(ValueError, match="empty isolated working directory"):
        adapter.command(request)


@_landlock
@mark.parametrize("shared", [False, True])
@mark.usefixtures("landlocked_task_mcp")
def test_antigravity_task_mcp_leaf_reads_frozen_attachments_under_landlock(
        scoped, mounted_resources, tmp_path, monkeypatch, shared):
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
        prepared = inspect_input(source, material=True)
        decoy = manifest / "manifest.json"
    expected_tools = ["grep", "list", "outline", "query", "read"] if shared else ["list", "read"]
    fake = tmp_path / "agy"
    fake.write_text(f"""#!{sys.executable}
import asyncio, base64, hashlib, json, os, sys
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
    scope_doc = json.loads(Path(scope).read_bytes())
    blocked = [(Path({str(decoy)!r}), "rb"), (Path(scope), "ab"),
               (Path(audit).with_suffix(".other"), "xb"), (cfg / "hooks.json", "ab")]
    if {shared!r}:
        # Raw .git/config must be denied by Landlock while host-proxy reads succeed.
        blocked.append((Path(scope_doc["repo_view"]["git_dir"]) / "config", "rb"))
    for path, mode in blocked:
        try:
            with path.open(mode):
                raise AssertionError(f"Unexpected filesystem grant: {{path}}")
        except PermissionError:
            pass
    params = StdioServerParameters(
        command=server["command"],
        args=server["args"],
        env={{**os.environ, **(server.get("env") or {{}})}},
    )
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
    document = _read_json(scope['path'])
    assert all(("relative_path" if shared else "asset_path") in file for file in document["files"].values())
    receipt = run["task_mcp"]["native"]
    audit = Path(receipt["receipt"])
    assert "preflight" not in run["task_mcp"]
    assert stat.S_IMODE(Path(scope["path"]).stat().st_mode) == 0o400
    assert receipt == verify_native(audit, scope["sha256"]) and receipt["ready"]
    coverage = verify_reads(document, audit.read_bytes())["attachments"]
    assert coverage and all(item["covered_bytes"] == item["size"] for item in coverage.values())
    assert set(_read_json(run['result'])["artifacts"]["response"].split()) == {
        document["files"][uri]["sha256"] for uri in coverage
    }
    assert verify_cleanup(audit.read_bytes(), scope["sha256"])["state"] == "closed"
    assert decoy.is_file() and list(host.iterdir()) == []


@_landlock
@mark.parametrize("change", ["command", "scope-digest", "asset-link"])
def test_antigravity_task_mcp_refuses_unbound_files_before_launch(snapshot_scope, tmp_path, monkeypatch, change):
    prepared, run_id, path, _ = snapshot_scope
    path.unlink()
    adapter = AntigravityBackend({"tool": "antigravity-cli", "executable": sys.executable})
    digest = freeze_scope(
        prepared, run_id, path, reference_input=True, max_response_bytes=adapter.max_task_mcp_response_bytes(),
    )["sha256"]
    cwd, protocol, account = (tmp_path / name for name in ("empty", "protocol", "account"))
    for directory in (cwd, protocol, account):
        directory.mkdir()
    monkeypatch.setenv("HOME", str(account))
    audit = protocol / "native.jsonl"
    server = launch_server({"path": str(path), "sha256": digest}, audit)
    if change == "command":
        server["command"] = "/bin/sh"
    elif change == "scope-digest":
        path.chmod(0o600)
        path.write_bytes(path.read_bytes() + b" ")
    else:
        entry = next(iter(_read_json(path)["files"].values()))
        asset = path.with_name(run_id + ".input") / "assets" / entry["asset_path"]
        target = asset.rename(tmp_path / "external-file")
        asset.symlink_to(target)
    with raises(ValueError, match="Task MCP scope launcher|digest mismatch|symlink"):
        adapter.command(Invocation("reviewer", "Inspect.", cwd, protocol, 10, None, "task-mcp", server))
    assert list(protocol.iterdir()) == [] and list(cwd.iterdir()) == []


def test_attachment_delivery_observes_partial_and_overlapping_read_ranges(scope, tmp_path, source_task_mcp):
    audit = tmp_path / 'resource-ranges.jsonl'
    document = _read_json(scope['path'])
    attachments = [uri for uri in document['files'] if uri.endswith(('attachment.txt', 'leaf.bin'))]

    async def exercise(stderr):
        async with stdio_session(launch_server(scope, audit), stderr) as session:
            for uri in attachments:
                # Overlapping responses do not fill the missing byte at 3.
                for offset, size in ((0, 3), (0, 3), (4, 65536)):
                    response = await session.raw_call('read', {'path': uri, 'offset': offset, 'max_bytes': size})
                    assert not response.is_error
            coverage = verify_reads(document, audit.read_bytes())["attachments"]
            assert all(coverage[uri]["covered_bytes"] == document["files"][uri]["size"] - 1 for uri in attachments)
            for uri in attachments:
                response = await session.raw_call('read', {'path': uri, 'offset': 3, 'max_bytes': 1})
                assert not response.is_error
        return verify_reads(document, audit.read_bytes())

    coverage = run_client(exercise, tmp_path / "resource-ranges.stderr")['attachments']
    assert coverage.keys() == set(attachments)
    assert all(item['size'] == item['covered_bytes'] for item in coverage.values())


async def _standalone_preflight(configuration, stderr, *, stop_requested, remaining):
    assert 0 < remaining() <= MAX_AGENT_WALL_SECONDS
    return {"initialized": True, "tools": ["list", "read"], "read_only_probe": "succeeded"}


@mark.parametrize("entry", ("cli", "http"))
@mark.parametrize("explicit", [False, True])
def test_successful_model_cannot_substitute_for_missing_native_mcp_connection(scoped, monkeypatch, capsys, entry, explicit):
    state, prepared, _ = scoped
    def model(*args, **kwargs):
        return {"status": "succeeded", "returncode": 0}
    monkeypatch.setattr(task_mcp, "probe", _standalone_preflight)
    monkeypatch.setattr(agents, "invoke", model)
    if entry == "cli":
        mode = ["--mode", "task-mcp"] if explicit else []
        assert _input_cli(state, prepared, "run-input", *mode) == 1
        run = loads(capsys.readouterr().out)
    else:
        client_module = pytest.importorskip("fastapi.testclient")
        from ergora.interfaces.http.web import create_app

        with client_module.TestClient(create_app(state.root), base_url="http://127.0.0.1",
                                      headers={"X-Ergora-Request": "1"}) as client:
            response = client.post("/api/projects/demo/composition-inputs/run", json={
                "directory": prepared["path"], "input_digest": prepared["digest"],
                **({"mode": "task-mcp"} if explicit else {}),
            })
        assert response.status_code == 200, response.text
        run = response.json()
    assert run["policy"]["mode"] == "task-mcp"
    assert run["status"] == "unknown" and run["finished"] and "receipt is missing" in run["error"]
    assert run == run_inspection.runs(State(state.root), "demo")[0]


def test_task_mcp_reports_missing_dependency_or_platform_before_a_model_call(monkeypatch):
    if sys.platform == "linux":
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
        expected = "optional dependency"
    else:
        expected = "requires Linux"
    with raises(ValueError, match=expected):
        mcp_scope.check_available()


@mark.parametrize("backend", ["codex", "claude-code"])
@mark.parametrize("transport_failure", [True, False])
def test_native_transport_failure_cannot_be_hidden_by_a_valid_result_but_resource_rejection_can_recover(
        scoped, monkeypatch, capsys, backend, transport_failure, source_task_mcp):
    from fixtures.full_stage_resources import read_all

    state, prepared, _ = scoped
    result = {"summary": "Review completed", "artifacts": {"response": "Evidence"}, "decision": "approve"}

    def native(argv, cwd, output, *args, **kwargs):
        running = run_inspection.runs(state, "demo")[0]
        audit = state.root / "runs" / (running["id"] + ".mcp-native.jsonl")
        with capsys.disabled():
            asyncio.run(read_all(launch_server(running["task_mcp"]["scope"], audit)))
        # Shapes captured from the actual CLIs: both final results are valid.
        if backend == "codex":
            Path(argv[argv.index("--output-last-message") + 1]).write_text(dumps(result), encoding="utf-8")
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
        (output / "stdout.txt").write_text("".join(dumps(event) + "\n" for event in events), encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(task_mcp, "probe", _standalone_preflight)
    monkeypatch.setattr(processes, "run", native)
    code = _input_cli(state, prepared, "run-input", "--mode", "task-mcp", "--backend", backend)
    run = loads(capsys.readouterr().out)
    assert code == (1 if transport_failure else 0)
    assert run["status"] == ("failed" if transport_failure else "succeeded") and run["finished"]
    if transport_failure:
        assert "transport" in run["error"].lower() and not (Path(run["output"]) / "result.json").exists()
    else:
        assert loads(Path(run["result"]).read_text()) == result
    assert run == run_inspection.runs(State(state.root), "demo")[0]


@mark.parametrize("failure_mode", ["import-error", "init-error"])
def test_broken_optional_sdk_import_is_a_finished_failure_before_model_call(scoped, monkeypatch, capsys, failure_mode):
    state, prepared, _ = scoped
    if failure_mode == "import-error":
        # Even when find_spec succeeds, a failing import of mcp.server.stdio must fail before model launch.
        original = builtins.__import__

        def broken_import(name, *args, **kwargs):
            if name == "mcp.server.stdio":
                raise ModuleNotFoundError("Injected broken SDK submodule")
            return original(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", broken_import)
        expected = "working mcp 2.3.0"
    else:
        monkeypatch.setattr(task_mcp, "_build_server", lambda _view: (_ for _ in ()).throw(RuntimeError("boom init")))
        expected = "server initialization failed: boom init"

    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("Broken SDK must not call the model"))
    assert _input_cli(state, prepared, "run-input", "--mode", "task-mcp") == 1
    run = loads(capsys.readouterr().out)
    assert run["status"] == "failed" and run["finished"] and expected in run["error"]
    assert run == run_inspection.runs(State(state.root), "demo")[0]


@mark.parametrize("event", [
    {"type": "assistant", "message": {}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__ergora_task__read"}]}},
])
def test_malformed_native_stream_finishes_durably(scoped, monkeypatch, capsys, event):
    state, prepared, _ = scoped

    def native(argv, cwd, output, *args, **kwargs):
        output.mkdir()
        result = {"type": "result", "is_error": False, "structured_output": {
            "summary": "claim", "artifacts": {"response": "claim"}, "decision": "approve"}}
        (output / "stdout.txt").write_text(dumps(event) + "\n" + dumps(result) + "\n", encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(task_mcp, "probe", _standalone_preflight)
    monkeypatch.setattr(processes, "run", native)
    assert _input_cli(state, prepared, "run-input", "--mode", "task-mcp", "--backend", "claude-code") == 1
    run = loads(capsys.readouterr().out)
    assert run["status"] == "failed" and run["finished"] and "Invalid structured" in run["error"]
    assert not (Path(run["output"]) / "result.json").exists()
    assert run == run_inspection.runs(State(state.root), "demo")[0]


@mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_replaced_scope_links_and_fifo_fail_without_blocking(scope, tmp_path, kind, source_task_mcp):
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
    program = ("from pathlib import Path;import sys;from ergora.agents.mcp.view import ResourceView\n"
               "try: ResourceView.load(Path(sys.argv[1]),sys.argv[2])\n"
               "except (OSError,ValueError): print('refused')\n"
               "else: print('accepted')\n")
    result = subprocess.run([sys.executable, "-I", "-c", program, str(target), scope["sha256"]],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0 and result.stdout.strip() == "refused", result.stderr


def test_interrupt_during_preflight_is_a_durable_cancelled_run(scoped, monkeypatch, capsys):
    state, prepared, _ = scoped

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(mcp_scope, "freeze", interrupted)
    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("Interrupted preparation must not call the model"))
    assert _input_cli(state, prepared, "run-input", "--mode", "task-mcp") == 1
    run = loads(capsys.readouterr().out)
    assert run["status"] == "cancelled" and run["finished"]
    assert run == run_inspection.runs(State(state.root), "demo")[0]


@mark.parametrize("backend", ["codex", "claude-code"])
@mark.parametrize("mode", ["text-only", "task-mcp"])
def test_capability_check_has_complete_ceilings_and_resources_without_starting_a_run(scoped, monkeypatch, capsys, backend, mode):
    state, prepared, _ = scoped
    revision = state.project("demo")["revision"]

    def not_called(*args, **kwargs):
        pytest.fail("Admission must not freeze scope, probe servers or invoke a model")

    monkeypatch.setattr(mcp_scope, "freeze", not_called)
    monkeypatch.setattr(task_mcp, "probe", not_called)
    monkeypatch.setattr(agents, "invoke", not_called)
    assert _input_cli(state, prepared, "check-input", "--mode", mode, "--backend", backend, "--model", "selected-model", "--backend-reason", "Review diversity") == 0
    admission = loads(capsys.readouterr().out)
    policy = admission["policy"]
    _assert_fields(
        admission,
        kind='composition-admission',
        formal_execution_authorized=False,
        binding={'tool': backend, 'model': 'selected-model'},
        backend_reason='Review diversity',
    )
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
    assert run_inspection.runs(state, "demo") == [] and not (state.root / "runs").exists()
    assert state.project("demo")["revision"] == revision


def test_list_marks_inlined_prompt_resources_vs_skill_attachments_matching_verify_reads(scope, tmp_path):
    scope_doc = loads(Path(scope["path"]).read_text(encoding="utf-8"))
    view = open_scope(scope)
    listed = view.list()["files"]
    assert listed
    inlined = {item["uri"] for item in listed if item["inlined_in_prompt"] is True}
    attachments = {item["uri"] for item in listed if item["inlined_in_prompt"] is False}
    assert inlined and attachments
    assert inlined.isdisjoint(attachments)

    def _audit_for(document: dict, uris: set[str]) -> bytes:
        lines = [
            dumps({
                "scope_sha256": _sha256(dumps(document, sort_keys=True, ensure_ascii=False).encode()),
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
    verified = verify_reads(scope_doc, _audit_for(scope_doc, attachments))
    assert set(verified["attachments"]) == attachments
    assert {
        "definitions/workflow/outer/1.0.0/skills/outer-skill/attachment.txt",
        "definitions/workflow/inner/1.0.0/skills/inner-skill/attachment.txt",
        "definitions/agent/architecture-reviewer/1.0.0/skills/architecture-evidence/references/leaf.bin",
    } == attachments

    # Nested references/SKILL.md inside a Skill directory is NOT inlined in prompt.txt (unlike top-level SKILL.md).
    nested_scope = deepcopy(scope_doc)
    nested_uri = add_skill_attachment(nested_scope, "SKILL.md", b"# Nested reference named SKILL.md\n")
    nested_scope["exhaustive_ingestion"] = [nested_uri]
    nested_raw = dumps(nested_scope, sort_keys=True).encode("utf-8")
    nested_path = tmp_path / "nested-skill-scope.json"
    nested_path.write_bytes(nested_raw)
    nested_view = ResourceView.load(nested_path, _sha256(nested_raw))
    nested_by_uri = {item["uri"]: item["inlined_in_prompt"] for item in nested_view.list()["files"]}
    assert nested_by_uri["definitions/agent/architecture-reviewer/1.0.0/skills/architecture-evidence/SKILL.md"] is True
    assert nested_by_uri[nested_uri] is False
    with raises(ValueError, match="references/SKILL.md"):
        verify_reads(nested_scope, _audit_for(nested_scope, attachments))
    nested_verified = verify_reads(nested_scope, _audit_for(nested_scope, attachments | {nested_uri}))
    assert set(nested_verified["attachments"]) == attachments | {nested_uri}

    # MCP server tool metadata also surfaces inlined_in_prompt guidance to models.
    tools = asyncio.run(task_mcp._build_server(view).list_tools())
    descriptions = {tool.name: tool.description or "" for tool in tools}
    assert "inlined_in_prompt=true" in descriptions["list"]
    assert "inlined_in_prompt=false" in descriptions["read"]


def test_check_input_cli_and_http_distinguish_omitted_vs_explicit_codex_config(scoped, tmp_path, monkeypatch, capsys):
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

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

    assert _input_cli(state, prepared, "check-input", "--mode", "text-only", "--backend", "codex") == 0
    without_cfg_raw = capsys.readouterr().out
    without_cfg = loads(without_cfg_raw)

    assert _input_cli(state, prepared, "check-input", "--mode", "text-only", "--backend", "codex", "--codex-config", str(explicit)) == 0
    with_cfg_raw = capsys.readouterr().out
    with_cfg = loads(with_cfg_raw)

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


@mark.parametrize("newline", ["\n", "\r\n"])
def test_mcp_audit_verifiers_accept_unescaped_unicode_separators_in_strings(tmp_path: Path, newline: str):
    scope_sha = "a" * 64
    unicode_note = "line\u2028paragraph\u2029nel\u0085escaped\x0b\x0cend"

    native_raw = json_lines(valid_native_events(scope_sha, note=unicode_note), separator=newline, end=newline, ensure_ascii=False)
    assert b"\xe2\x80\xa8" in native_raw and b"\xe2\x80\xa9" in native_raw and b"\xc2\x85" in native_raw
    audit_path = tmp_path / "native-unicode.jsonl"
    audit_path.write_bytes(native_raw)
    native = verify_native(audit_path, scope_sha)
    _assert_fields(
        native,
        ready=True,
        handshake_observed=True,
        protocol_version='2025-03-26',
        tools=['list', 'read'],
        receipt=str(audit_path),
        receipt_sha256=_sha256(native_raw),
    )

    cleanup_raw = json_lines(valid_cleanup_events(scope_sha, note=unicode_note), separator=newline, end=newline, ensure_ascii=False)
    cleanup = verify_cleanup(cleanup_raw, scope_sha)
    _assert_fields(cleanup, state='closed', audit_sha256=_sha256(cleanup_raw))

    scope_doc, uri, digest, size = synthetic_read_scope()
    reads_raw = json_lines(valid_read_events(uri, digest, size, note=unicode_note), separator=newline, end=newline, ensure_ascii=False)
    reads = verify_reads(scope_doc, reads_raw)
    assert reads["attachments"][uri] == {"sha256": digest, "size": size, "covered_bytes": size}


@mark.parametrize("separator", ["\r", "\x0b", "\x0c", "\u0085", "\u2028", "\u2029"])
def test_mcp_audit_verifiers_reject_non_lf_record_separators(tmp_path: Path, separator: str):
    scope_sha = "b" * 64
    scope_doc, uri, digest, size = synthetic_read_scope()

    reason = "invalid non-LF record separator" if separator == "\r" else "Extra data: line 1"
    native_raw = json_lines(valid_native_events(scope_sha), separator=separator, ensure_ascii=False)
    audit_path = tmp_path / "bad-sep-native.jsonl"
    audit_path.write_bytes(native_raw)
    with raises(ValueError, match=reason):
        verify_native(audit_path, scope_sha)

    cleanup_raw = json_lines(valid_cleanup_events(scope_sha), separator=separator, ensure_ascii=False)
    with raises(ValueError, match=reason):
        verify_cleanup(cleanup_raw, scope_sha)

    read_pair = [
        {"method": "initialize", "success": True},
        *valid_read_events(uri, digest, size),
    ]
    reads_raw = json_lines(read_pair, separator=separator, ensure_ascii=False)
    with raises(ValueError, match=reason):
        verify_reads(scope_doc, reads_raw)


def test_verify_native_reads_once_without_toctou_and_rejects_fs_hazards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    import ergora.storage.assets as storage_assets

    scope_sha = "c" * 64
    original_raw = json_lines(valid_native_events(scope_sha))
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

    receipt = verify_native(audit_path, scope_sha)
    assert read_calls == 1
    assert receipt["receipt_sha256"] == _sha256(original_raw)
    assert receipt["receipt_sha256"] != _sha256(b'{"tampered": true}\n')

    monkeypatch.undo()

    # Missing file preserves the expected missing-receipt error.
    with raises(ValueError, match="receipt is missing"):
        verify_native(tmp_path / "missing.jsonl", scope_sha)

    # Directory is rejected with ValueError.
    directory = tmp_path / "audit-dir"
    directory.mkdir()
    with raises(ValueError, match="Expected a regular file: audit-dir"):
        verify_native(directory, scope_sha)

    from ergora.evidence.mcp_cleanup import MAX_AUDIT_BYTES

    assert MAX_AUDIT_BYTES == 16 * 1024 * 1024
    oversized_bytes = b'{"scope_sha256":"' + scope_sha.encode("ascii") + b'","pad":"' + (b"x" * MAX_AUDIT_BYTES) + b'"}\n'
    oversized_path = tmp_path / "oversized.jsonl"
    oversized_path.write_bytes(oversized_bytes)
    with raises(ValueError, match=f"File exceeds {MAX_AUDIT_BYTES} byte limit"):
        verify_native(oversized_path, scope_sha)
    with raises(ValueError, match=f"Task MCP lifecycle exceeds {MAX_AUDIT_BYTES} byte limit"):
        verify_cleanup(oversized_bytes, scope_sha)
    scope_doc, _, _, _ = synthetic_read_scope()
    with raises(ValueError, match=f"Native resource read audit exceeds {MAX_AUDIT_BYTES} byte limit"):
        verify_reads(scope_doc, oversized_bytes)

    if os.name == "posix":
        # Symlink to valid audit file is refused without following.
        real_target = tmp_path / "real-audit.jsonl"
        real_target.write_bytes(original_raw)
        link_path = tmp_path / "symlink-audit.jsonl"
        link_path.symlink_to(real_target)
        with raises(ValueError, match="Refusing symlink path: symlink-audit"):
            verify_native(link_path, scope_sha)

        # Dangling symlink is refused without following.
        dangling = tmp_path / "dangling-audit.jsonl"
        dangling.symlink_to(tmp_path / "nonexistent-target.jsonl")
        with raises(ValueError, match="Refusing symlink path: dangling-audit"):
            verify_native(dangling, scope_sha)

        # FIFO is refused immediately without blocking.
        fifo_path = tmp_path / "fifo-audit.jsonl"
        os.mkfifo(fifo_path)
        with raises(ValueError, match="Expected a regular file: fifo-audit"):
            verify_native(fifo_path, scope_sha)

        # Unix domain socket (ENXIO on Linux open) translates to ValueError, matching pre-patch is_file().
        import tempfile

        with tempfile.TemporaryDirectory(prefix="erg-mcp-sock-") as sock_dir:
            sock_path = Path(sock_dir) / "audit.sock"
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(str(sock_path))
                with raises(ValueError, match="receipt is missing or oversized"):
                    verify_native(sock_path, scope_sha)
            finally:
                sock.close()

    # Non-ENXIO OSError (e.g. EACCES) still propagates as OSError rather than being masked as missing.
    import errno

    def deny_read(path: Path, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(storage_assets, "read_regular_bytes", deny_read)
    with raises(PermissionError):
        verify_native(audit_path, scope_sha)


@mark.parametrize(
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
    scope_doc, uri, digest, size = synthetic_read_scope()

    native_lines = [dumps(event) for event in valid_native_events(scope_sha)]
    bad_native_bytes = (native_lines[0] + "\n" + inject(native_lines[1])).encode("utf-8")
    audit_path = tmp_path / f"strict-native-{case}.jsonl"
    audit_path.write_bytes(bad_native_bytes)
    reason = {
        "duplicate-key": "Duplicate JSON key",
        "nan": "Non-finite JSON number",
        "infinity": "Non-finite JSON number",
        "neg-infinity": "Non-finite JSON number",
        "depth-bound-70": "exceeds 64 levels / 100000 values",
        # Depending on the Python build, the decoder or the structural depth check rejects this record.
        "recursion-depth-2000": None,
    }[case]
    with raises(ValueError, match=reason):
        verify_native(audit_path, scope_sha)

    cleanup_lines = [dumps(event) for event in valid_cleanup_events(scope_sha)]
    bad_cleanup_bytes = (cleanup_lines[0] + "\n" + inject(cleanup_lines[1])).encode("utf-8")
    with raises(ValueError, match=reason):
        verify_cleanup(bad_cleanup_bytes, scope_sha)

    read_line = dumps(valid_read_events(uri, digest, size)[0])
    bad_read_bytes = inject(read_line).encode("utf-8")
    with raises(ValueError, match=reason):
        verify_reads(scope_doc, bad_read_bytes)


@mark.parametrize(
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
    scope_doc, uri, digest, size = synthetic_read_scope()

    valid_native = json_lines(valid_native_events(scope_sha))
    valid_cleanup = json_lines(valid_cleanup_events(scope_sha))
    valid_reads = json_lines(valid_read_events(uri, digest, size))

    baseline_path = tmp_path / f"valid-{case}.jsonl"
    baseline_path.write_bytes(valid_native)
    assert verify_native(baseline_path, scope_sha)["ready"] is True
    assert verify_cleanup(valid_cleanup, scope_sha)["state"] == "closed"
    assert uri in verify_reads(scope_doc, valid_reads)["attachments"]

    audit_path = tmp_path / f"bad-{case}.jsonl"
    audit_path.write_bytes(mutate(valid_native))
    with raises(ValueError, match=expected_match):
        verify_native(audit_path, scope_sha)
    with raises(ValueError, match=expected_match):
        verify_cleanup(mutate(valid_cleanup), scope_sha)
    with raises(ValueError, match=expected_match):
        verify_reads(scope_doc, mutate(valid_reads))


def test_mcp_audit_verifiers_reject_malformed_field_types(tmp_path: Path):
    scope_sha = "e" * 64
    one_byte_uri = "definitions/agent/demo/1.0.0/skills/demo-skill/references/one.txt"
    one_byte_digest = _sha256(b'x')
    scope_doc = {
        "exhaustive_ingestion": [one_byte_uri],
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
        dumps({"scope_sha256": scope_sha, "method": "tools/list", "success": "false", "tools": ["list", "read"]})
        + "\n",
        encoding="utf-8",
    )
    with raises(ValueError, match="tools/list did not succeed"):
        verify_native(bad_native, scope_sha)

    # Missing pid / non-dict identity must fail closed with ValueError (never KeyError/TypeError).
    missing_lifecycle = "Original task MCP server has no complete closed lifecycle"
    for fields, reason in (
        ({}, missing_lifecycle),
        ({"pid": True, "identity": {"pid": True}}, missing_lifecycle),
        ({"pid": 42, "identity": "not-a-dict"}, "lifecycle differs from its original process"),
    ):
        closed = {"pid": fields["pid"]} if fields else {}
        raw = json_lines([
            {"event": "started", "scope_sha256": scope_sha, **fields},
            {"event": "closed", "scope_sha256": scope_sha, **closed},
        ])
        with raises(ValueError, match=reason):
            verify_cleanup(raw, scope_sha)

    # JSON booleans and integers compare equal in Python but are not interchangeable on the wire.
    read = {"uri": one_byte_uri, "sha256": one_byte_digest, "size": 1, "offset": 0, "bytes": 1}
    mismatch = "Native resource read differs from its fixed scope"
    for payload, success, reason in (
        ("not-a-dict", True, mismatch),
        ({**read, "size": True}, True, mismatch),
        (read, "false", "Required scoped resource was not completely read"),
    ):
        raw = json_lines([{"method": "tools/call", "success": success, "tool": "read", "read": payload}])
        with raises(ValueError, match=reason):
            verify_reads(scope_doc, raw)


def test_verify_cleanup_rejects_forged_pid_and_identity_before_liveness_check(monkeypatch: pytest.MonkeyPatch):
    scope_sha = "f" * 64
    live_pid = os.getpid()
    live_identity = (
        process_identity.identity(live_pid)
        if sys.platform == "linux"
        else {"pid": live_pid, "start_ticks": "42", "boot_id": "00000000-0000-0000-0000-000000000000"}
    )
    boot_id = live_identity["boot_id"]

    def _encode(started_pid, identity, closed_pid) -> bytes:
        events = [
            {"event": "started", "scope_sha256": scope_sha, "pid": started_pid, "identity": identity},
            {"event": "closed", "scope_sha256": scope_sha, "pid": closed_pid},
        ]
        return json_lines(events)

    # Baseline on Linux proves the unmutated live identity really triggers the live-process refusal.
    if sys.platform == "linux":
        with raises(ValueError, match="still alive"):
            verify_cleanup(_encode(live_pid, live_identity, live_pid), scope_sha)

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
        process_identity,
        "identity",
        lambda pid: pytest.fail(f"verify_cleanup must reject forged pid/identity before probing /proc for {pid!r}"),
    )
    for case, started_pid, identity, closed_pid in forged_cases:
        with raises(ValueError) as exc_info:
            verify_cleanup(_encode(started_pid, identity, closed_pid), scope_sha)
        assert "still alive" not in str(exc_info.value), f"{case} unexpectedly reached liveness check"


snapshot_scope = pytest.fixture(make_snapshot_scope)


@mark.parametrize("operation", ["load", "read", "freeze"])
def test_snapshot_rejects_symlink_above_runs(scoped, snapshot_scope, operation: str):
    import errno

    prepared, run_id, path, digest = snapshot_scope
    view = ResourceView.load(path, digest)
    if operation == "load":
        # An inline scope has no asset reads that could mask an unsafe scope-file open.
        _, _, inline = scoped
        path.chmod(0o600)
        path.write_bytes(Path(inline["path"]).read_bytes())
        digest = inline["sha256"]
    elif operation == "freeze":
        path.unlink()

    case = path.parent.parent
    original = case.with_name("original_case")
    case.rename(original)
    case.symlink_to(original, target_is_directory=True)
    with raises(OSError) as exc_info:
        if operation == "load":
            ResourceView.load(path, digest)
        elif operation == "read":
            view.read(next(iter(view.contents)))
        else:
            freeze_scope(prepared, run_id, path, reference_input=True)
    assert exc_info.value.errno in {errno.ELOOP, errno.ENOTDIR}


def test_snapshot_accepts_traverse_only_ancestor_above_runs(snapshot_scope):
    prepared, run_id, path, digest = snapshot_scope
    original = ResourceView.load(path, digest)
    uri = next(name for name in original.contents if name.endswith("/leaf.bin"))
    expected = original.read(uri)
    ancestor = path.parent.parent
    ancestor.chmod(0o111)
    try:
        view = ResourceView.load(path, digest)
        assert view.read(uri) == expected
        path.unlink()
        frozen = freeze_scope(prepared, run_id, path, reference_input=True)
        assert frozen["sha256"] == digest
    finally:
        ancestor.chmod(0o700)


@mark.skipif(sys.platform != "linux", reason="Requires Linux snapshot reads")
def test_snapshot_rejects_non_directory_ancestor(tmp_path: Path):
    ancestor = tmp_path / "not-a-directory"
    ancestor.touch()
    with raises(NotADirectoryError) as exc_info:
        ResourceView.load(ancestor / "runs" / "scope.json", "0" * 64)
    assert exc_info.value.filename == ancestor.name


@mark.parametrize("reference_input", [False, True])
def test_freeze_rejects_symlinked_assets(snapshot_scope, reference_input: bool):
    prepared, run_id, path, _ = snapshot_scope
    path.unlink()
    assets = Path(prepared["path"]) / "assets"
    original = assets.rename(assets.with_name("original-assets"))
    assets.symlink_to(original, target_is_directory=True)
    if reference_input:
        leaf = {"path": prepared["request"]["instance"], "resources": []}
        prepared = {**prepared, "composition": {"instances": [leaf]}}
        with raises(NotADirectoryError) as exc_info:
            freeze_scope(prepared, run_id, path, reference_input=True)
        assert exc_info.value.filename == assets.name
    else:
        with raises(ValueError, match="real directory without symlinks"):
            freeze_scope(prepared, run_id, path)
    assert not path.exists()


@mark.skipif(sys.platform != "linux", reason="Requires Linux pinned audit reads")
def test_verify_native_rejects_symlinked_receipt_parent(tmp_path: Path):
    scope_sha = "c" * 64
    real_parent = tmp_path / "receipts"
    real_parent.mkdir()
    receipt = real_parent / "native.jsonl"
    receipt.write_text("".join(dumps(event) + "\n" for event in valid_native_events(scope_sha)), encoding="utf-8")
    assert verify_native(receipt, scope_sha)["ready"]
    link = tmp_path / "linked-receipts"
    link.symlink_to(real_parent, target_is_directory=True)
    with raises(ValueError, match="Refusing symlink or non-directory ancestor"):
        verify_native(link / receipt.name, scope_sha)


def test_snapshot_scope_rejects_parent_traversal(snapshot_scope):
    _, _, path, digest = snapshot_scope
    with raises(ValueError, match="without traversal segments"):
        ResourceView.load(path.parent / ".." / "runs" / path.name, digest)


@mark.skipif(sys.platform != "linux", reason="Requires Linux snapshot reads")
def test_snapshot_scope_rejects_drive_relative_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    path = Path("C:relative") / "scope.json"
    path.parent.mkdir()
    data = b"{}"
    path.write_bytes(data)
    with raises(ValueError, match="without traversal segments"):
        ResourceView.load(path, _sha256(data))


@mark.parametrize("kind", ["hardlink", "fifo", "symlink"])
def test_snapshot_rejects_replaced_asset_leaf(snapshot_scope, monkeypatch: pytest.MonkeyPatch, kind: str):
    import errno

    _, run_id, path, digest = snapshot_scope
    view = ResourceView.load(path, digest)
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
        with raises(OSError) as read_error:
            view.read(uri)
        assert read_error.value.errno == errno.ELOOP
        with raises(OSError) as load_error:
            ResourceView.load(path, digest)
        assert load_error.value.errno == errno.ELOOP
    else:
        with raises(ValueError, match="ordinary files without hard links"):
            view.read(uri)
        with raises(ValueError, match="ordinary files without hard links"):
            ResourceView.load(path, digest)


@mark.skipif(sys.platform != "linux", reason="Requires Linux snapshot reads and descriptor inspection")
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
        with raises(RuntimeError, match="injected fdopen failure"):
            ResourceView.load(path, "0" * 64)
        with raises(OSError) as closed:
            os.fstat(opened[-1])
        assert closed.value.errno == errno.EBADF
    assert len(os.listdir("/proc/self/fd")) == before


@mark.parametrize("missing_flag", ["O_PATH", "O_DIRECTORY", "O_NOFOLLOW"])
def test_snapshot_scope_requires_linux_descriptors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  missing_flag: str):
    with monkeypatch.context() as platform:
        platform.setattr(sys, "platform", "linux")
        platform.delattr(os, missing_flag, raising=False)
        with raises(ValueError, match="require Linux no-follow directory descriptors"):
            ResourceView.load(tmp_path / "scope.json", "0" * 64)


def test_snapshot_block_reassembles_short_reads_and_rejects_eof(snapshot_scope, monkeypatch: pytest.MonkeyPatch):
    _, _, path, digest = snapshot_scope
    view = ResourceView.load(path, digest)
    uri = next(name for name in view.contents if name.endswith("/leaf.bin"))
    expected = view.read(uri)
    pread = os.pread

    def short_read(fd: int, count: int, offset: int) -> bytes:
        return pread(fd, min(count, 3), offset)

    monkeypatch.setattr(os, "pread", short_read)
    assert view.read(uri) == expected
    monkeypatch.setattr(os, "pread", lambda fd, count, offset: b"")
    with raises(ValueError, match="snapshot resource size changed"):
        view.read(uri)


@mark.parametrize("reference_input", [False, True])
def test_operator_evidence_read_pages_and_provenance(scoped, tmp_path, reference_input):
    state, direct, _ = scoped
    run_id = "b" * 32
    source = tmp_path / (run_id + ".input")
    raw = "证据\r\n".encode()
    evidence = (OperatorEvidence("metrics.txt", raw), OperatorEvidence("metrics.txt", b"second"),
                OperatorEvidence("metrics.txt", raw))
    request = direct["request"]
    workflows.prepare_input(state.root, "outer", "1.0.0", request["instance"], request["grant"], b"Read evidence.",
                            source, 30_000, operator_evidence=evidence)
    with raises(ValueError, match="through task-mcp"):
        run_admission.check_input(state, "demo", source, mode="text-only")
    prepared = inspect_input(source, material=True)
    scope_path = tmp_path / (run_id + ".scope.json")
    scope = freeze_scope(prepared, run_id, scope_path, reference_input=reference_input)
    view = ResourceView.load(scope_path, scope["sha256"])
    assert scope["input_digest"] == prepared["digest"]
    for ordinal, item in enumerate(evidence, 1):
        digest = _sha256(item.content)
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
    _assert_fields(split, encoding='base64', next_offset=1)
    tail = view.read(first, offset=1)
    _assert_fields(tail, encoding='base64', next_offset=None)
    assert base64.b64decode(split["content"]) + base64.b64decode(tail["content"]) == raw
    with raises(ValueError, match="Unknown task resource"):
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
    publish_directory = workflows.publish_directory

    def publish(member, path, **options):
        if path.parent == owner / "attachments":
            publications.append(member.stat().st_size)
        return publish_directory(member, path, **options)

    monkeypatch.setattr(workflows, "publish_directory", publish)
    runs = directory / "runs"
    runs.mkdir()
    audits = []
    sizes = []
    legacy_bytes = 0
    for index, (role, unique_size) in enumerate(zip(roles, (1699, 2036, 1503), strict=True), 1):
        bodies = [*shared, b"!" * unique_size]
        evidence = tuple(OperatorEvidence("sample.txt", body) for body in bodies)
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
        reopened = inspect_input(snapshot, material=True)
        assert reopened["digest"] == original["digest"]
        assert reopened["prompt"].encode() == (legacy / "prompt.txt").read_bytes()
        scope_path = runs / (run_id + ".scope.json")
        scope = freeze_scope(reopened, run_id, scope_path, exhaustive_ingestion=[
            workflows.operator_evidence_uri(i, _sha256(body)) for i, body in enumerate(bodies, 1)
        ])
        view = ResourceView.load(scope_path, scope["sha256"])
        assert all(set(entry) == {"sha256", "size", "relative_path", "sources"} for entry in view.document["files"].values())
        assert {p.name for p in snapshot.iterdir()} == {p.name for p in prepared.iterdir()} == {
            "request.json", "task.txt", "prompt.txt",
        }
        entries = view.list("operator-evidence")["files"]
        assert len(entries) == 28
        events = []
        expected = {}
        for ordinal, (entry, body) in enumerate(zip(entries, bodies, strict=True), 1):
            digest = _sha256(body)
            uri = workflows.operator_evidence_uri(ordinal, digest)
            assert entry["uri"] == uri and entry["sources"][0]["ordinal"] == ordinal
            assert entry["sources"][0]["name"] == "sample.txt" and not entry["inlined_in_prompt"]
            expected[uri] = {"sha256": digest, "size": len(body), "covered_bytes": len(body)}
            offset = 0
            while offset < len(body):
                page = view.read(uri, offset=offset, max_bytes=20_000)
                data = page["content"].encode()
                assert data == body[offset:offset + 20_000]
                events.append(dumps({"scope_sha256": scope["sha256"], "method": "tools/call", "success": True,
                    "tool": "read", "read": {"uri": uri, "sha256": digest, "size": len(body),
                                             "offset": offset, "bytes": len(data)}}).encode())
                offset += len(data)
        audit = b"\n".join(events)
        assert verify_reads(view.document, audit)["attachments"] == expected
        with raises(ValueError, match="not completely read"):
            verify_reads(view.document, b"\n".join(events[:1] + events[2:]))
        with raises(ValueError, match="not completely read"):
            verify_reads(view.document, dumps({"scope_sha256": scope["sha256"], "method": "tools/call",
                                                           "success": True, "tool": "list"}).encode())
        if audits:
            with raises(ValueError, match="different task scope"):
                verify_reads(view.document, audits[-1])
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


claim_scope = pytest.fixture(make_claim_scope)


def test_native_inventory_locator_rejects_escape_and_reads_absolute_receipts(claim_scope, tmp_path):
    import shutil

    owner, path, _ = claim_scope
    scope = _read_json(path)
    snapshot = path.with_name(scope["run_id"] + ".input")
    storage = tmp_path / "runs"
    storage.mkdir()
    native = storage / snapshot.name
    prepared = inspect_input(snapshot)
    shutil.copytree(snapshot, native)
    workflows.bind_input_inventory(native, prepared)
    locator = native.with_suffix(".inventory.json")
    location = _read_json(locator)
    assert location["root"] == "control:" + owner.relative_to(tmp_path).as_posix()
    original = {"root": str(owner), "input_digest": prepared["digest"]}

    def replace_location(record):
        locator.chmod(0o600)
        locator.write_text(dumps(record))
        locator.chmod(0o400)

    replace_location(original)
    view = ResourceView({**scope, "inventory_root": str(owner)}, scope=storage / path.name)
    assert view.read(view.list("operator-evidence")["files"][0]["uri"])["content"] == "the first"
    for relative in ("../" + owner.name, str(owner), "dir/../" + owner.name, r"C:\outside"):
        replace_location({**original, "root": "control:" + relative})
        with raises(ValueError, match="relative path"):
            inspect_input(native)
    if os.name != "nt":
        (tmp_path / "alias").symlink_to(owner, target_is_directory=True)
        replace_location({**original, "root": "control:alias"})
        with raises(ValueError, match="symlink"):
            inspect_input(native)


def test_reopened_scope_checks_original_leaf_and_verifies_replaced_pages(claim_scope):
    owner, path, scope = claim_scope
    view = ResourceView.load(path, scope["sha256"])
    first, second = view.list("operator-evidence")["files"]
    assert first["uri"] != second["uri"] and first["sha256"] != second["sha256"]
    assert view.read(first["uri"])["content"] == "the first"
    assert view.read(second["uri"])["content"] == "the other"
    for changed in ({"instance": "root/right"}, {"input_digest": "0" * 64},
                    {"files": {first["uri"]: view.document["files"][first["uri"]]}}):
        with raises(ValueError, match="authorized leaf|selected digest"):
            ResourceView({**view.document, **changed}, scope=path)
    body = owner / view.document["files"][first["uri"]]["relative_path"]
    body.chmod(0o600)
    body.unlink()
    body.write_bytes(b"the other")
    with raises(ValueError, match="Published attachment is writable"):
        view.read(first["uri"])
    with raises(ValueError, match="Published attachment is writable"):
        ResourceView.load(path, scope["sha256"])


@mark.skipif(sys.platform != "linux" or not importlib.util.find_spec("mcp"), reason="Native task MCP requires Linux and the SDK")
def test_claim_scope_serves_verified_bytes_over_sdk_stdio(claim_scope, tmp_path, source_task_mcp):
    _, path, scope = claim_scope
    view = ResourceView.load(path, scope["sha256"])
    uri = view.list("operator-evidence")["files"][0]["uri"]
    typo = uri + "x"
    with raises(ValueError, match="Unknown task resource") as unknown:
        view.read(typo)
    assert repr(typo) in str(unknown.value) and "Call list()" in str(unknown.value)
    assert f"Closest available URI: {uri}" in str(unknown.value)
    audit = tmp_path / "audit.jsonl"
    config = launch_server(scope, audit)

    async def read(stderr):
        async with stdio_session(config, stderr) as session:
            assert str(unknown.value) in await session.error("read", path=typo)
            files = await session.files(path="operator-evidence")
            for row, body in zip(files, ("the first", "the other"), strict=True):
                assert (await session.read(row["uri"]))["content"] == body

    run_client(read, tmp_path / "stdio.stderr")
    assert verify_native(audit, scope["sha256"])["ready"]
    coverage = verify_reads(_read_json(path), audit.read_bytes())
    assert len(coverage["attachments"]) == 2


def test_missing_experiment_catalog_over_stdio(prepared, mounted_resources, tmp_path, source_task_mcp):
    repo, _ = mounted_resources
    run_id = "b" * 32
    scope = freeze_scope(prepared, run_id, tmp_path / f"{run_id}.scope.json", repo_view=repo)
    audit = tmp_path / f"{run_id}.mcp-native.jsonl"

    async def exercise(stderr):
        async with stdio_session(launch_server(scope, audit), stderr) as session:
            assert await session.files(path="experiments") == []
            uri = "experiments/r1/m1/worker.log"
            assert "Unknown experiment catalog" in await session.error("read", path=uri)
            assert "Unknown repository path" in await session.error("grep", literal="loss", path=uri)

    run_client(exercise, tmp_path / "stdio.stderr")
    assert verify_native(audit, scope["sha256"])["ready"]


def test_experiment_catalog_sdk_stdio_disclosure_and_partial_read_audit(prepared, tmp_path, source_task_mcp):
    from ergora.autopilot.workspace.receipts import catalog

    root, tables = tmp_path / "droproot", tmp_path / "tables"
    (root / "notes").mkdir(parents=True)

    def sealed(name, raw):
        (root / name).write_bytes(raw)
        (root / name).chmod(0o400)
        return external_grant(root, tables, name, sealed_readonly=True)

    manifest = {"run_id": "a" * 32, "round": 3, "ordinal": 2, "grant_root": str(root), "block_table_dir": str(tables),
                "members": {
                    "host.log": {"producer": "host", "handle": sealed("host.log", b"verified")["handle"]},
                    "winning-trial.log": {"producer": "writer", "handle": sealed("winning-trial.log", b"raw bytes")["handle"]},
                    "notes/verdict": {"producer": "writer", "handle": sealed("notes/verdict", b"PRIVATE")["handle"]},
                }}
    location = "experiments/r3/m2"

    async def exercise(stderr):
        run_id = "1" * 32
        def publish(digest, raw):
            sealed(digest + ".json", raw)

        packed = catalog.build_experiment_catalog([manifest], audience="blind_reviewer", publish=publish)
        path, audit = tmp_path / f"{run_id}.scope.json", tmp_path / f"{run_id}.mcp-native.jsonl"
        scope = freeze_scope(prepared, run_id, path, max_response_bytes=4096,
                             external_artifacts={"experiments": sealed("catalog", _canonical_bytes(packed))})
        async with stdio_session(launch_server(scope, audit), stderr, limit=4096) as session:
            roots = []
            offset = 0
            while offset is not None:
                listing = await session.call("list", offset=offset)
                roots.extend(listing["files"])
                offset = listing["next_offset"]
            assert {"uri": "experiments", "kind": "directory"} in roots
            assert await session.files(path="experiments/") == [{"uri": "experiments/r3", "kind": "directory"}]
            assert await session.files(path="experiments/r3") == [{"uri": location, "kind": "directory"}]
            page = await session.call("list", path=location)
            assert not any(word in dumps(page) for word in ("winning-trial", "notes/", "PRIVATE", "raw bytes", str(root)))
            item, = page["opaque_inventory"]
            assert item == {"opaque_id": item["opaque_id"], "size_bytes": 9, "detected_format": "text"}
            uri = location + "/" + item["opaque_id"]
            assert "Unknown experiment" in await session.error("read", path=location + "/winning-trial.log")
            assert (await session.read(location + "/host.log", offset=1, max_bytes=3))["content"] == "eri"
            result = await session.read(uri, offset=1, max_bytes=3)
            assert result["content"] == "aw "
            assert result["untrusted_writer_submission"] is True
            assert "required_remaining" not in result and "unread_ranges" not in result
        assert verify_native(audit, scope["sha256"])["ready"]
        raw = audit.read_bytes()
        events = [loads(line) for line in raw.splitlines()]
        assert all("winning-trial" not in dumps(row) for row in events if row.get("success"))
        assert b"notes/verdict" not in raw and b"raw bytes" not in raw
        assert verify_reads(_read_json(path), raw)["attachments"] == {}
        assert run_delivery.external_delivery(_read_json(path), raw, None)["external_reads"][uri]["intervals"] == [(1, 4)]

    run_client(exercise, tmp_path / "stdio.stderr")


def test_external_scope_slice_query_and_audit_over_stdio(prepared, tmp_path, source_task_mcp):
    import sqlite3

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
    (root / "samples").write_text('{"ms":3}\n{"ms":21}\n')
    tables = tmp_path / "tables"
    grants = {}
    for name, media in (("profile", "application/vnd.sqlite3"), ("large", "text/plain"), ("samples", "application/x-ndjson")):
        grants["external/" + name] = external_grant(root, tables, name, media)
    path = tmp_path / "external.scope.json"
    scope = freeze_scope(prepared, "b" * 32, path, external_artifacts=grants)
    document = _read_json(path)
    config = launch_server(scope, tmp_path / "audit")
    sql = "SELECT max(us) AS slowest FROM durations WHERE us > :minimum"

    async def exercise(stderr):
        async with stdio_session(config, stderr) as session:
            assert sorted(session.tools) == ["list", "query", "read"]
            schema = session.tools["query"].input_schema
            assert set(schema["properties"]["adapter"]["enum"]) == {"sqlite_ro", "structured_filter"}
            validator = jsonschema.Draft202012Validator(schema)
            args_sql = {"uri": "external/profile", "adapter": "sqlite_ro", "query": sql, "params": {"minimum": 3}}
            args_filter = {"uri": "external/samples", "adapter": "structured_filter",
                           "query": {"mode": "ndjson_filter", "filter": {"key": "ms", "op": "gt", "value": 5}}}
            for example in (args_sql, args_filter, {**args_filter, "target": "raw"}, {**args_sql, "target": "derived_index"}):
                validator.validate(example)
            for invalid in ({"adapter": "sql"}, {"target": "file"}, {"query": []}):
                assert not validator.is_valid({**args_sql, **invalid})

            listing = await session.call("list", path="external")
            assert listing["files"][0] == {"uri": "external/large", "kind": "external_artifact", "size": size,
                                           "sha256": grants["external/large"]["handle"]["sha256"],
                                           "media_type": "text/plain", "format_hint": None, "has_derived_index": False,
                                           "inlined_in_prompt": False}
            assert [r["uri"] for r in listing["files"]] == sorted(grants)
            args = {"path": "external/large", "offset": width - 3, "max_bytes": 6}
            page = await session.call("read", **args)
            _assert_fields(page, content='across', next_offset=width + 3)
            result = await session.call("query", **args_sql)
            assert result["result"] == {"columns": ["slowest"], "rows": [[21]], "truncated": False}
            filtered = await session.call("query", **args_filter)
            assert filtered["result"]["matches"] == [{"ms": 21}]
            assert filtered["receipt"]["query_sha256"] == _json_digest(args_filter["query"])
            receipt = result["receipt"]
            _assert_fields(
                receipt,
                query_sha256=_json_digest(sql),
                params_sha256=_json_digest(args_sql["params"]),
                output_sha256=_json_digest(result['result']),
                artifact_sha256=grants['external/profile']['handle']['sha256'],
            )
            with log.open("r+b") as writer:
                writer.seek(width + 4)
                writer.write(b"!")
            assert (await session.raw_call("read", args)).is_error
            for row in await session.files():
                if row["uri"] in document["files"] and not row["inlined_in_prompt"]:
                    await session.read(row["uri"])
            return receipt, filtered["receipt"]

    receipt, filtered_receipt = run_client(exercise, tmp_path / "sdk.stderr")
    raw = (tmp_path / "audit").read_bytes()
    events = parse_audit_events(raw, "Task MCP audit")
    delivery, = [e["read"] for e in events if e.get("read", {}).get("kind") == "external_artifact"]
    _assert_fields(delivery, offset=width - 3, bytes=6, slice_sha256=_sha256(b'across'))
    recorded, filter_event = [e for e in events if e.get("tool") == "query"]
    assert recorded["receipt"] == receipt and filter_event["receipt"] == filtered_receipt
    with raises(ValueError, match="tools/list"):
        verify_native(tmp_path / "audit", scope["sha256"])
    native = verify_native(tmp_path / "audit", scope["sha256"], expected_tools=document["tools"])
    assert native["tools"] == ["list", "query", "read"]
    assert verify_cleanup(raw, scope["sha256"])["state"] == "closed"
    for key, value in (("output_sha256", "1" * 64), ("target", "derived_index"), ("output_bytes", True)):
        bad = {**recorded, "receipt": {**receipt, key: value}}
        if key != "output_sha256":
            bad["receipt_sha256"] = _json_digest(bad["receipt"])
        with raises(ValueError, match="receipt"):
            parse_audit_events(dumps(bad).encode(), "Task MCP audit")
    for field, value in (("uri", "external/missing"), ("artifact_sha256", "1" * 64)):
        forged = {**receipt, field: value}
        bad = {**recorded, "receipt": forged, "receipt_sha256": _json_digest(forged)}
        with raises(ValueError, match="fixed scope"):
            verify_reads(document, dumps(bad).encode())
    coverage = verify_reads(document, raw)["attachments"]
    assert coverage and not coverage.keys() & grants.keys()
    assert all(item["covered_bytes"] == item["size"] for item in coverage.values())
    report = mcp_audit.summarize_read_coverage(document, raw)
    assert report["tool_counts"]["query"] == 2
    item = report["resources"][delivery["uri"]]
    assert item["kind"] == "external_artifact" and item["spans"] == [[width - 3, width + 3]]
    assert item["missing_bytes"] == size - 6
    # The server observed a valid page before the change. Reopening the grant verifies even unread bytes.
    with raises(ValueError, match="content or block hashes changed"):
        mcp_resources.verify_scope_readback(document, scope_path=path)


def test_external_grant_admission_and_query_attempt_quota(prepared, tmp_path):
    (tmp_path / "source").write_text("one\ntwo\n")
    descriptor = external_grant(tmp_path, tmp_path / "tables", "source")
    path = tmp_path / "mounted.json"
    def freeze(grants):
        return freeze_scope(prepared, "d" * 32, path, external_artifacts=grants)
    with raises(ValueError, match="Combined external artifacts exceed handle limit"):
        freeze({f"external/{i}": descriptor for i in range(33)})
    with raises(ValueError, match="relative path"):
        freeze({"../source": descriptor})
    scope = freeze({"external/log": descriptor})
    def reopen():
        return ResourceView.load(path, scope["sha256"])
    with raises(ValueError, match="Unknown external"):
        reopen().query("unknown", "structured_filter", {"mode": "lines"})
    with raises(ValueError, match="Unsupported artifact adapter"):
        reopen().query("external/log", "unknown", {"mode": "lines"})
    # Pre-consume the first 254 durable slots. Two new servers must claim the last two independently.
    budget = path.with_name("d" * 32 + ".queries")
    for slot in range(254):
        (budget / str(slot)).touch(exist_ok=False)
    for _ in range(2):
        assert reopen().query("external/log", "structured_filter", {"mode": "lines"})["result"]["matches"] == ["one", "two"]
    with raises(ValueError, match="count limit"):
        reopen().query("external/log", "structured_filter", {"mode": "lines"})


def test_external_descriptors_have_their_own_byte_budget(scoped, tmp_path, monkeypatch):
    _, prepared, inline = scoped
    inline_bytes = Path(inline["path"]).stat().st_size
    (tmp_path / "events").write_bytes(b"event\n")
    descriptor = external_grant(tmp_path, tmp_path / "tables", "events")
    handle = descriptor["handle"]
    grants = {"external/events": descriptor}
    path = tmp_path / "full-scope.json"

    monkeypatch.setattr(mcp_cleanup, "MAX_INLINE_SCOPE_BYTES", inline_bytes)
    handle["provenance"]["note"] = ""
    handle["provenance"]["note"] = "x" * (mcp_cleanup.EXTERNAL_DESCRIPTOR_BYTES - len(dumps(grants).encode()))
    scope = freeze_scope(prepared, "e" * 32, path, external_artifacts=grants)
    assert inline_bytes < path.stat().st_size <= mcp_cleanup.MAX_SCOPE_BYTES
    view = ResourceView.load(path, scope["sha256"])
    assert view.query("external/events", "structured_filter", {"mode": "lines"})["result"]["matches"] == ["event"]
    handle["provenance"]["note"] += "x"
    with raises(ValueError, match="descriptor budget"):
        freeze_scope(prepared, "f" * 32, tmp_path / "oversized.json", external_artifacts=grants)
    handle["provenance"].clear()
    handle["format_hint"] = "m" * git_blobs._PAGE_BYTES
    with raises(ValueError, match="list page"):
        freeze_scope(prepared, "f" * 32, tmp_path / "oversized.json", external_artifacts=grants)


mounted_resources = pytest.fixture(make_mounted_resources)


def _collect_grep(view, literal, *, limit, reload_scope=None, **options):
    hits, scanned, pages = [], 0, 0
    cursor = 0
    while cursor is not None:
        current = ResourceView(reload_scope) if reload_scope else view
        page = current.grep(literal, cursor=cursor, **options)
        assert _wire_size(page) <= limit, (cursor, _wire_size(page), page["scanned_bytes"], page["next_cursor"])
        if "max_scan_bytes" in options:
            assert page["scanned_bytes"] <= options["max_scan_bytes"]
        if "max_hits" in options:
            assert len(page["hits"]) <= options["max_hits"]
        hits.extend(page["hits"])
        scanned += page["scanned_bytes"]
        assert page["next_cursor"] is None or page["next_cursor"] > cursor
        cursor = page["next_cursor"]
        pages += 1
    return hits, scanned, pages


def test_frozen_repository_pages_search_limits_and_tampering(prepared, mounted_resources, tmp_path, monkeypatch):
    repo, _ = mounted_resources
    scope = freeze_scope(prepared, "b" * 32, tmp_path / "repo.scope.json", repo_view=repo)
    view = open_scope(scope)
    listing = view.list("repo", max_entries=1)
    item, = listing["files"]
    _assert_fields(item, uri='repo/app', kind='repo_file', commit=repo['commit'])
    assert [row["uri"] for row in view.list("repo", listing["next_offset"])["files"]] == ["repo/notes"]
    assert view.read("repo/app", 65535)["content"] == "Match MATCH"
    assert view.read("repo/notes")["content"] == "match" * 150
    assert set(view.repo_files) == {"repo/app", "repo/notes"}
    assert repo["mode"] == "git-objects"
    assert [p.name for p in Path(repo["root"]).iterdir()] == [repo_manifest(repo).name]
    for bad in ("repo/link", "repo/nested", "repo/.git/config", "repo/../notes", repo["root"] + "/app"):
        with raises(ValueError, match="Unknown task resource|Task MCP resource requires a portable relative path"):
            view.read(bad)
    rows, _, _ = _collect_grep(view, "match", limit=65_536, ignore_case=True, max_scan_bytes=32770, max_hits=7)
    hits = [(row["uri"], row["offset"]) for row in rows]
    assert hits == [("repo/app", 65535), ("repo/app", 65541), *(("repo/notes", i * 5) for i in range(150))]
    assert len(view.grep("match")["hits"]) == 100
    cases: tuple[dict, ...] = ({"max_hits": 101}, {"max_scan_bytes": (8 << 20) + 1}, {"cursor": -1})
    for invalid in cases:
        reason = {"max_hits": "Hit count at /: 101 is greater", "max_scan_bytes": "Scan bytes at /: 8388609 is greater",
                  "cursor": "Search cursor at /: -1 is less"}[next(iter(invalid))]
        with raises(ValueError, match=reason):
            view.grep("match", **invalid)
    view.close()
    # Force the same fallback used for oversized blobs and detect on-disk tampering.
    with monkeypatch.context() as bounded:
        bounded.setattr(git_blobs, "_GIT_LRU_SINGLE_MAX", 1)
        sealed = materialize_repo_view(Path(repo["repository"]), repo["commit"], tmp_path / "sealed-snap")
    assert set(sealed["files"]) == {"app", "notes"}
    with raises(ValueError, match="Repository descriptor differs from its materialization"):
        freeze_scope(prepared, "c" * 32, tmp_path / "bad.scope.json", repo_view={
            **sealed, "files": {".Git/config": sealed["files"]["app"]}})
    sealed_scope = freeze_scope(prepared, "d" * 32, tmp_path / "sealed.scope.json", repo_view=sealed)
    sealed_view = open_scope(sealed_scope)
    source = Path(sealed["root"]) / "app"
    source.chmod(0o600)
    with source.open("r+b") as stream:
        stream.write(b"y")
    source.chmod(0o400)
    with raises(ValueError, match="block changed"):
        sealed_view.grep("y")
    with raises(ValueError, match="identity"):
        open_scope(sealed_scope)
    sealed_path = Path(sealed_scope["path"])
    with raises(ValueError, match="identity"):
        mcp_resources.verify_scope_readback(mcp_cleanup.read_scope(sealed_path, sealed_scope["sha256"]), scope_path=sealed_path)


def test_materialized_repo_selection_and_origin(scoped, mounted_resources, tmp_path):
    state, prepared, _ = scoped
    original, _ = mounted_resources
    repository = Path(original["repository"])
    historical = subprocess.check_output(["git", "-C", str(repository), "rev-parse", "HEAD^"]).decode().strip()
    view = materialize_repo_view(repository, historical, tmp_path / "selected", paths=["notes"])
    _assert_fields(view, mode='git-objects', paths=['notes'], commit=historical)
    selected_scope = freeze_scope(prepared, "e" * 32, tmp_path / "selected.scope.json", repo_view=view)
    with open_scope(selected_scope) as mounted:
        assert set(mounted.repo_files) == {"repo/notes"}
    run_admission.check_input(state, "demo", Path(prepared["path"]), repo_view=view)
    for changed in ({"commit": original["commit"]}, {"tree_sha": "0" * 40}, {"overlay_sha256": "e" * 64}, {"paths": []}):
        with raises(ValueError, match="Repository descriptor differs from its materialization"):
            run_admission.check_input(state, "demo", Path(prepared["path"]), repo_view={**view, **changed})
    with raises(ValueError, match="no ordinary files"):
        materialize_repo_view(repository, historical, tmp_path / "absent", paths=["notes", "absent"])
    empty = materialize_repo_view(repository, historical, tmp_path / "empty", paths=[])
    empty_scope = freeze_scope(prepared, "f" * 32, tmp_path / "empty.scope.json", repo_view=empty)
    with open_scope(empty_scope) as empty_view:
        assert empty_view.repo_files == {}
    # Even a self-consistent local manifest must match the registered Git objects on admission.
    root = tmp_path / "unverified"
    root.mkdir()
    record = {k: v for k, v in view.items() if k != "materialization_sha256"}
    record.update(root=str(root), tree_sha=original["tree_sha"])
    fabricated = {**record, "materialization_sha256": _json_digest(record)}
    marker = repo_manifest(fabricated)
    marker.write_bytes(_canonical_bytes(record))
    marker.chmod(0o400)
    with raises(ValueError, match="reserved Git objects"):
        run_admission.check_input(state, "demo", Path(prepared["path"]), repo_view=fabricated)


def test_repository_publication_stays_in_pinned_parent(mounted_resources, tmp_path, monkeypatch):
    view, _ = mounted_resources
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    renamed = tmp_path / "original-parent"
    publish = repo_views.rename_exclusive
    def moved(staged, destination, *, dir_fd):
        parent.rename(renamed)
        parent.mkdir()
        publish(staged, destination, dir_fd=dir_fd)
    monkeypatch.setattr(repo_views, "rename_exclusive", moved)
    with raises(ValueError, match="changed during publication"):
        materialize_repo_view(Path(view["repository"]), view["commit"], parent / "snapshot", paths=["app"])
    assert not (parent / "snapshot").exists()
    published_files = list((renamed / "snapshot").iterdir())
    assert len(published_files) == 1 and published_files[0].name.startswith(".ergora-view-")
    assert not (renamed / "snapshot/app").exists()


def test_audit_limit_retains_capacity_and_close(tmp_path):
    from ergora.evidence.mcp_cleanup import MAX_AUDIT_BYTES, parse_audit_events

    path = tmp_path / "audit"
    with path.open("ab", buffering=0) as stream:
        writer = task_mcp._AuditWriter(stream, "a" * 64)
        writer.record(event="started")
        writer.record(method="tools/list", success=True, tools=["grep", "list", "outline", "read"])
        with raises(ValueError, match="capacity"):
            while True:
                writer.record(method="tools/call", tool="grep", success=True)
        with raises(ValueError, match="capacity"):
            writer.record(method="tools/call", tool="read", success=True)
        stream.write(writer.closed)
    raw = mcp_audit.read_audit(path)
    assert len(raw) <= MAX_AUDIT_BYTES
    events = parse_audit_events(raw, "Task calls")
    assert [event["event"] for event in events[-2:]] == ["audit_capacity", "closed"]
    assert mcp_audit.native_receipt(raw, path, "a" * 64, expected_tools=["grep", "list", "outline", "read"])["audit_capacity_reached"]
    summary = mcp_audit.summarize_read_coverage({"files": {}}, raw)
    assert summary["audit_capacity_reached"] and summary["tool_counts"] == {"grep": len(events) - 4}
    assert not summary["resources"] and not summary["server_issued_covered_bytes"]


def test_grep_audit_capacity_closes_stdio(prepared, mounted_resources, source_task_mcp, tmp_path):
    from mcp_types import (
        CLIENT_CAPABILITIES_META_KEY,
        CLIENT_INFO_META_KEY,
        PROTOCOL_VERSION_META_KEY,
    )
    from mcp_types.version import MODERN_PROTOCOL_VERSIONS

    repo, _ = mounted_resources
    scope = freeze_scope(prepared, "b" * 32, tmp_path / "grep.scope.json", repo_view=repo)
    audit = tmp_path / "grep.jsonl"
    # Reduce the ceiling in this child so a few real pages reach the terminal boundary.
    script = ("import sys; from pathlib import Path; import ergora.agents.mcp.server as mcp; from ergora.evidence import mcp_cleanup; "
              "mcp_cleanup.MAX_AUDIT_BYTES=3200; mcp.serve(Path(sys.argv[1]),sys.argv[2],Path(sys.argv[3]))")
    import select

    with subprocess.Popen([sys.executable, "-I", "-c", script, scope["path"], scope["sha256"], str(audit)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        assert child.stdin is not None and child.stdout is not None
        try:
            for ordinal in range(16):
                params: dict = {"_meta": {PROTOCOL_VERSION_META_KEY: MODERN_PROTOCOL_VERSIONS[-1],
                          CLIENT_INFO_META_KEY: {"name": "reader", "version": "1"}, CLIENT_CAPABILITIES_META_KEY: {}}}
                if ordinal:
                    params.update(name="grep", arguments={"literal": "MATCH", "max_hits": 1})
                request = {"jsonrpc": "2.0", "id": ordinal, "method": "tools/call" if ordinal else "tools/list",
                           "params": params}
                child.stdin.write(dumps(request).encode() + b"\n")
                child.stdin.flush()
                assert select.select([child.stdout], [], [], 10)[0], "Server blocked on an open client pipe"
                reply = child.stdout.readline()
                if not reply or "error" in loads(reply):
                    break
            assert child.wait(timeout=5) == 0
        finally:
            if child.poll() is None:
                child.kill()
    raw = mcp_audit.read_audit(audit)
    assert len(raw) <= 3200 and b'"audit_capacity"' in raw and b'"tool": "grep"' in raw
    assert verify_cleanup(raw, scope["sha256"])["state"] == "closed"


@mark.parametrize("backend,event", [
    ("codex", {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "other", "tool": "read"}}),
    ("codex", {"type": "item.started", "item": {"type": "mcp_tool_call", "server": "ergora_task", "tool": "grep"}}),
    ("codex", {"type": "item.completed", "item": {"type": "command_execution"}}),
    ("claude-code", {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "1", "name": "Bash"}]}}),
    ("claude-code", {"type": "stream_event", "event": {"type": "content_block_start", "content_block": {
        "type": "server_tool_use", "name": "web_search", "id": "2"}}}),
])
def test_restricted_transcript_requires_granted_tools(scope, tmp_path, backend, event):
    config = launch_server(scope, tmp_path / "audit")
    request = Invocation("reviewer", "Review.", tmp_path, tmp_path, 10, {}, "task-mcp", config)
    result = {"summary": "Reviewed"}
    (tmp_path / "result.json").write_text(dumps(result))
    allowed = ({"type": "item.completed", "item": {"type": "agent_message"}} if backend == "codex" else
               {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "9", "name": "StructuredOutput"}]}})
    def transcript(events):
        (tmp_path / "stdout.txt").write_text("".join(dumps(e) + "\n" for e in [
            *events, {"type": "result", "structured_output": result}]))
    adapter = for_binding({"tool": backend})
    transcript([allowed])
    assert adapter.read_result(tmp_path, request) == result
    transcript([event, allowed])
    with raises(ValueError, match="outside the Task MCP grant"):
        adapter.read_result(tmp_path, request)
    for altered in ({"command": "other"}, {"env": {}}, {"args": config["args"] + ["extra"]}):
        with raises(ValueError, match="launcher"):
            mcp_cleanup.launch_tools({**config, **altered})


@mark.parametrize(("external", "repository"), [(False, False), (True, False), (False, True), (True, True)])
def test_native_adapters_select_exact_frozen_operations(prepared, mounted_resources, tmp_path, monkeypatch, external, repository):
    repo, grants = mounted_resources
    scope = freeze_scope(prepared, "b" * 32, tmp_path / "tools.json",
                            external_artifacts=grants if external else None, repo_view=repo if repository else None)
    expected = sorted(["list", "read"] + (["grep", "outline"] if repository else []) + (["query"] if external else []))
    cwd, protocol = tmp_path / "empty", tmp_path / "protocol"
    cwd.mkdir()
    protocol.mkdir()
    launch = launch_server(scope, protocol / "native.jsonl")
    invocation = Invocation("reviewer", "inspect", cwd, protocol, 10, None, "task-mcp", launch)
    codex, _ = for_binding({"tool": "codex"}).command(invocation)
    assert 'features.shell_tool=false' in codex
    assert "mcp_servers.ergora_task.enabled_tools=" + dumps(expected) in codex
    claude, _ = for_binding({"tool": "claude-code"}).command(invocation)
    assert claude[claude.index("--tools") + 1] == ""
    assert [name for name in claude if name.startswith("mcp__")] == ["mcp__ergora_task__" + t for t in expected]

    if landlock.probe_landlock().supported:
        monkeypatch.setenv("HOME", str(tmp_path / "account"))
        adapter = AntigravityBackend({"tool": "antigravity-cli", "executable": sys.executable})
        agy_scope = freeze_scope(
            prepared, "b" * 32, tmp_path / "agy-tools.json",
            external_artifacts=grants if external else None, repo_view=repo if repository else None,
            max_response_bytes=adapter.max_task_mcp_response_bytes(),
        )
        agy_launch = launch_server(agy_scope, protocol / "agy-native.jsonl")
        agy_invocation = Invocation("reviewer", "inspect", cwd, protocol, 10, None, "task-mcp", agy_launch)
        try:
            argv, _ = adapter.command(agy_invocation)
            policy = _read_json(argv[argv.index('--policy-json') + 1])
            settings = loads(argv[argv.index("--settings") + 1])
            assert settings["permissions"]["allow"] == [f"mcp(ergora_task/{t})" for t in expected]
            cfg = Path(policy["workspace"]).parent / "home/.gemini/config"
            registry = _read_json(cfg / 'mcp_config.json')["mcpServers"]["ergora_task"]
            assert registry["enabledTools"] == list(registry["tools"]) == expected
            hook = (cfg / "ergora-task-mcp-hook.py").read_text()
            for tool in ("query", "grep"):
                assert ("mcp_ergora_task_" + tool in hook) == (tool in expected)
            if repository:
                assert str(repo_manifest(repo)) in policy["readonly_paths"]
                assert repo["git_dir"] not in policy["readonly_paths"]
                assert repo["repository"] not in policy["readonly_paths"]
                sock_path = Path(registry["env"][git_proxy.GIT_STORE_SOCKET_ENV])
                assert sock_path.parent == Path(policy["workspace"]) / "git-proxy"
                assert (sock_path.parent.stat().st_mode & 0o777) == 0o700
                assert (sock_path.stat().st_mode & 0o777) == 0o600
            if external:
                expected_env = {"TMPDIR": str(Path(policy["workspace"]) / "tmp")}
                if repository:
                    expected_env[git_proxy.GIT_STORE_SOCKET_ENV] = str(Path(policy["workspace"]) / "git-proxy" / "git-repo.sock")
                    assert git_proxy.GIT_STORE_AUTH_ENV in registry["env"]
                    assert len(registry["env"][git_proxy.GIT_STORE_AUTH_ENV]) == 64
                    expected_env[git_proxy.GIT_STORE_AUTH_ENV] = registry["env"][git_proxy.GIT_STORE_AUTH_ENV]
                assert registry["env"] == expected_env
                assert str(tmp_path / "resources/events") in policy["readonly_paths"]
                assert str(tmp_path / ("b" * 32 + ".queries")) in policy["writable_paths"]
                assert str(tmp_path) not in policy["writable_paths"]
        finally:
            adapter.cleanup_invocation(agy_invocation)


def test_preflight_stop_closes_the_original_server(scope, source_task_mcp, tmp_path):
    audit = tmp_path / "stopped.jsonl"
    def stopped():
        return audit.exists() and audit.stat().st_size > 0
    with raises(ValueError, match="Parent stopped"):
        asyncio.run(task_mcp.probe(launch_server(scope, audit), tmp_path / "stderr",
                                   stop_requested=stopped, remaining=lambda: 10))
    assert verify_cleanup(mcp_audit.read_audit(audit), scope["sha256"])["state"] == "closed"


def test_scoped_run_and_owner_readback_over_stdio(scoped, mounted_resources, tmp_path, monkeypatch, source_task_mcp):
    state, prepared, inline = scoped
    repo, grants = mounted_resources
    baseline = tmp_path / "ordinary.scope.json"
    repeated = freeze_scope(prepared, "a" * 32, baseline, external_artifacts=None, repo_view=None)
    assert baseline.read_bytes() == Path(inline["path"]).read_bytes() and repeated["sha256"] == inline["sha256"]
    before_prompt = (Path(prepared["path"]) / "prompt.txt").read_bytes()
    instance, parent = prepared["request"]["instance"], "d" * 32
    manifest, source = tmp_path / "manifest", tmp_path / "selected"
    workflows.prepare_manifest(state.root, "outer", "1.0.0", prepared["request"]["grant"], manifest)
    workflows.prepare_input_from_manifest(manifest, instance, b"Review the exact input.", source, 30000,
        input_origin="operator-supplied", leaf_envelope={"parent_run_id": parent, "instance": instance,
        "dispatch_round": 2, "inputs_extra": {}, "upstream": []})
    original = inspect_input(source, material=True)
    assert original["prompt"].encode() == before_prompt
    with raises(ValueError, match="text-only"):
        agent_runs.run_input(state, "demo", source, mode="text-only", repo_view=repo)
    with raises(ValueError, match="registered repository"):
        agent_runs.run_input(state, "demo", source, repo_view={**repo, "repository": str(tmp_path)})

    async def native(server, stderr):
        async with stdio_session(server, stderr) as session:
            listed_tools = session.tools
            assert sorted(listed_tools) == ["grep", "list", "outline", "query", "read"]
            grep_desc = (listed_tools["grep"].description or "").lower()
            assert "line" in grep_desc and "preview" in grep_desc

            await session.attachments(sources_only=True)
            assert (await session.read("repo/app", offset=65535))["content"] == "Match MATCH"
            assert (await session.call("grep", literal="MATCH"))["hits"] == [
                {"uri": "repo/app", "offset": 65541, "line": 1, "preview": "..." + "x" * 149 + "Match MATCH"},
            ]
            query = await session.call("query", uri="external/events", adapter="structured_filter", query={"mode": "lines"})
            assert query["result"]["matches"] == ["one", "two"]

    def invoke(*args, task_mcp, **kwargs):
        assert args[2].encode() == before_prompt
        run_client(native, tmp_path / "sdk.stderr", task_mcp)
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(agents, "invoke", invoke)
    run = agent_runs.run_input(state, "demo", source, external_artifacts=grants, repo_view=repo,
                               input_digest=original["digest"])
    assert run["status"] == "succeeded", run.get("error")
    grant = _json_digest({"external_artifacts": grants, "repo_view": repo})
    assert run["scope_grant_sha256"] == grant and run["native_input_sha256"] != original["digest"]
    assert run["policy"]["requested_mode"] is None and run["policy"]["effective_mode"] == "task-mcp"
    assert run["policy"]["capabilities"]["workspace_read"]["commit"] == repo["commit"]
    expected = {"input_digest": original["digest"], "instance": instance, "parent_run_id": parent,
                "dispatch_round": 2, "grant_sha256": grant}
    def verify(**changes):
        return run_delivery.verify_task_mcp_receipt(state, "demo", run["id"], **{**expected, **changes})
    verified = verify()
    observed = run_inspection.inspect_run(state, "demo", run["id"])
    leaf = next(item for item in original["composition"]["instances"] if item["path"] == instance)
    inventory = observer_input._resources(state, observed, leaf, run["id"], "task-mcp")
    assert verified["coverage"]["attachments"].keys() <= inventory.keys()
    assert verified["native"]["tools"] == ["grep", "list", "outline", "query", "read"]
    assert verified["cleanup"]["audit_sha256"] == verified["native"]["receipt_sha256"]
    assert verified["coverage"]["attachments"] and verified["cleanup"]["state"] == "closed"
    audit = Path(verified["native"]["receipt"])
    assert verify_native(audit, verified["scope_sha256"]) == verified["native"]
    for changes in ({"parent_run_id": "e" * 32}, {"dispatch_round": 3}, {"instance": "root/sibling"},
                    {"grant_sha256": _json_digest({"external_artifacts": {}, "repo_view": None})}, {"input_digest": "1" * 64}):
        reason = {"grant_sha256": "Task MCP scope differs from the reserved input or frozen grant",
                  "input_digest": "Composition input differs from the explicitly selected digest"}.get(
                      next(iter(changes)), "Task MCP attempt differs from the original run, round or leaf input")
        with raises(ValueError, match=reason):
            verify(**changes)
    raw = audit.read_bytes()
    events = parse_audit_events(raw, "Native operations")
    operations = [e["operation"] for e in events if e.get("method") == "tools/call"]
    assert {op["tool"] for op in operations} == {"list", "read", "query", "grep"}
    assert all(op["attempt"] == run["id"] and op["commit"] == repo["commit"] for op in operations)
    for op in operations:
        assert len(op["arguments_sha256"]) == len(op["output_sha256"]) == 64
    original_scope = _read_json(run['task_mcp']['scope']['path'])
    changed = deepcopy(events)
    next(e for e in changed if e.get("tool") == "grep")["operation"]["output_sha256"] = "0" * 64
    with raises(ValueError, match="audit receipt"):
        verify_reads(original_scope, b"\n".join(dumps(e).encode() for e in changed))
    audit.write_bytes(raw[:raw.rfind(b"\n", 0, -1) + 1])
    with raises(ValueError, match="audit"):
        verify()
    audit.write_bytes(raw)
    (tmp_path / "resources/events").write_text("xne\ntwo\n")
    with raises(ValueError, match="changed"):
        verify()


def test_repository_search_resumes_at_scan_and_response_boundaries(scoped, tmp_path):
    state, prepared, _ = scoped
    root = tmp_path / "frozen"
    name = "/".join(["files" + "x" * 195] * 5)
    limit = 8 << 20
    data = b"." * (limit - 2) + b"Find" * 130
    repository = Path(state.project("demo")["repo"])
    run_git(repository, "commit", "--allow-empty", "-qm", "Initial")
    commit = run_git(repository, "rev-parse", "HEAD")
    blob = run_git(repository, "hash-object", "-w", "--stdin", data=data)
    repo = materialize_repo_view(repository, commit, root, paths=[name], overlay={name: blob})
    admitted = run_admission.check_input(state, "demo", Path(prepared["path"]), repo_view=repo)
    assert admitted["policy"]["capabilities"]["workspace_read"]["overlay_sha256"] == repo["overlay_sha256"]
    denied = deepcopy(prepared)
    leaf = next(item for item in denied["composition"]["instances"] if item["path"] == prepared["request"]["instance"])
    leaf["permissions"]["read"].remove("workspace")
    path = tmp_path / "repo.json"
    with raises(ValueError, match="workspace read grant"):
        freeze_scope(denied, "c" * 32, path, repo_view=repo)
    scope = freeze_scope(prepared, "c" * 32, path, repo_view=repo)
    view = ResourceView.load(path, scope["sha256"])
    page = view.grep("find", ignore_case=True)
    assert not page["hits"] and 0 < page["scanned_bytes"] <= limit and page["next_cursor"] <= limit - 2
    offsets = []
    while page["next_cursor"] is not None:
        page = view.grep("find", ignore_case=True, cursor=page["next_cursor"])
        assert _wire_size(page) <= 65536 and len(page["hits"]) < 100
        offsets.extend(hit["offset"] for hit in page["hits"])
    assert offsets == list(range(limit - 2, len(data), 4))


def _approve_pending(state, rid):
    pending = engine.advance_run(State(state.root), rid)
    assert pending["status"] == "awaiting_acceptance", pending.get("stop_reason") or pending["node_states"]
    decision = pending["pending_decision"]["decision_id"]
    engine.decide_run(state, rid, "approve", engine.DecisionOptions(expected_decision_id=decision))
    return pending


def _export_review(state, rid):
    record = handoff.export_execution_handoff(state, rid, kind="development-work")

    def reopen():
        return handoff.inspect_handoff(State(state.root), rid, record["handoff_id"])

    return reopen


def _flip_first_byte(path):
    path.chmod(0o600)
    data = bytearray(path.read_bytes())
    data[0] ^= 0x01
    path.write_bytes(bytes(data))
    path.chmod(0o400)


@_linux_stdio
def test_autopilot_owner_retains_spilled_context_and_pinned_tree(state, mounted_resources, tmp_path, monkeypatch, source_task_mcp):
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
        async with stdio_session(server, stderr) as session:
            assert sorted(session.tools) == ["grep", "list", "outline", "query", "read"]
            await session.attachments(sources_only=True)
            for uri, offset, expected in ((spilled["uri"], 65536, "end"), ("repo/notes", 0, "match" * 150)):
                assert (await session.read(uri, offset=offset))["content"] == expected

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        assert 5300 < timeout <= 5400 and str(state.root) not in prompt
        assert spilled["uri"] in prompt and view["commit"] in prompt
        run_client(read_resources, tmp_path / "client.stderr", task_mcp)
        raw = dumps({"summary": "Reviewed", "decision": "approve", "artifacts": {"response": "Approved"}}).encode()
        return record_result(binding, output, prompt, raw)

    monkeypatch.setattr(agents, "invoke", invoke)
    rid = run["run_id"]
    pending = _approve_pending(state, rid)
    reopen = _export_review(state, rid)
    original = reopen()
    receipt, = original["leaf_receipts"]
    assert receipt["grant_sha256"] == pending["node_states"]["root/review"]["grant_sha256"]
    audit = state.root / "runs" / (receipt["agent_run_id"] + ".mcp-native.jsonl")
    native = audit.read_bytes()
    audit.write_bytes(native.splitlines(keepends=True)[0])
    with raises(ValueError, match="Required native task MCP tools/list did not succeed"):
        reopen()
    audit.write_bytes(native)
    retained = state.root / "autopilot/runs" / rid / "artifacts" / spilled["uri"]
    retained.chmod(0o600)
    retained.write_bytes(b"b" * spilled["handle"]["size_bytes"])
    retained.chmod(0o400)
    with raises(ValueError, match="changed"):
        reopen()


@_linux_stdio
def test_processes_run_allows_clean_task_mcp_child_closed_event(scope, tmp_path: Path, source_task_mcp):
    """Clean CLI exit gives a Task MCP descendant a short SIGTERM grace window to flush its closed event."""
    import textwrap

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
            mcp_cmd = [mcp_python, "-I", "-B", "-m", "ergora.agents.mcp.server", scope_path, scope_sha, audit_path]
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
    src_root = str(IMPORT_ROOT)
    out_dir = tmp_path / "proc-out"
    result = processes.run([sys.executable, str(fake_cli), mcp_python, str(scope_path), scope_sha, str(audit_path)], tmp_path, out_dir, 30)
    assert result["status"] == "succeeded" and result["returncode"] == 0, (out_dir / "stderr.txt").read_text(encoding="utf-8")
    raw = audit_path.read_bytes()
    cleanup = verify_cleanup(raw, scope_sha)
    assert cleanup["state"] == "closed"
    receipt = verify_native(audit_path, scope_sha)
    assert receipt["ready"] is True

    # Also verify supervised=True in an isolated child process (to avoid mutating pytest's subreaper flag).
    sup_audit = tmp_path / "sup.mcp-native.jsonl"
    sup_out = tmp_path / "sup-out"
    sup_script = textwrap.dedent(
        """\
        import sys
        from pathlib import Path
        sys.path.insert(0, sys.argv[6])
        from ergora.runtime.process import processes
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
    assert verify_cleanup(sup_audit.read_bytes(), scope_sha)["state"] == "closed"

    # Non-zero exit still escalates immediately to SIGKILL (no grace delay) and kills SIGTERM-ignoring descendants.
    stubborn = tmp_path / "stubborn.py"
    stubborn.write_text(
        "import signal, subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    bad = processes.run([sys.executable, str(stubborn)], tmp_path, tmp_path / "bad-out", 10)
    _assert_fields(bad, status='failed', returncode=1)


@_linux_stdio
def test_oversized_review_packet_spills_to_sealed_artifact_handle_readable_and_queryable_via_task_mcp(
    state, tmp_path: Path, monkeypatch, source_task_mcp,
):
    """A >2 MiB review packet spills oversized diff entries to sealed ArtifactHandles readable & queryable via Task MCP."""

    from ergora.review import packets as review_packets

    repo = Path(state.project("demo")["repo"])
    base_sha = commit_text(repo, "large_module.py", "HEADER = 'base'\n", "base")

    # Build a >2.2 MiB diff (36+ 64 KiB chunks, exceeding the 32-attachment inline Task MCP ceiling).
    filler_line = "VALUE = '" + ("x" * 100) + "'\n"
    needle = "DEEP_SENTINEL_BUG_MARKER_2026 = 99991\n"
    body = (filler_line * 21_500) + needle + (filler_line * 100)
    assert len(body.encode("utf-8")) > 2_300_000
    head_sha = commit_text(repo, "large_module.py", body, "large-change")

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
    with raises(ValueError, match="exceed"):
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
        async with stdio_session(server, stderr) as session:
            tool_names = sorted(session.tools)
            assert tool_names == ["list", "outline", "query", "read"]
            listing = await session.attachments(sources_only=True)
            entry = next(entry for entry in listing if entry["uri"] == "evidence/0000")
            assert entry["size"] == diff_item["size"]
            page = await session.read("evidence/0000", offset=0, max_bytes=512)
            assert "large_module.py" in page["content"] and page["next_offset"] == 512
            assert await session.search_artifact("evidence/0000", "DEEP_SENTINEL_BUG_MARKER_2026", diff_item["handle"]["sha256"])

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        assert "evidence/0000" in prompt and diff_item["handle"]["sha256"] in prompt
        run_client(exercise_mcp, tmp_path / "ev-client.stderr", task_mcp)
        raw = dumps({"summary": "Found sentinel", "decision": "approve", "artifacts": {"response": "Approved"}}).encode()
        return record_result(binding, output, prompt, raw)

    monkeypatch.setattr(agents, "invoke", invoke)
    rid = run["run_id"]
    _approve_pending(state, rid)
    reopen = _export_review(state, rid)
    assert reopen()

    # 4. Tampering one byte of the sealed spilled evidence or flipping sealed_readonly fails closed everywhere.
    run_dir = state.root / "autopilot/runs" / rid
    assert _grants.external_context(run_dir, run["initial_context"], verify=True)
    bad_ctx = deepcopy(run["initial_context"])
    bad_ctx["spilled_evidence"][0]["handle"]["sealed_readonly"] = False
    with raises(ValueError, match="differs from its frozen source"):
        _grants.external_context(run_dir, bad_ctx, verify=True)
    with raises(ValueError, match="malformed|handle object"):
        _grants.external_context(run_dir, {**run["initial_context"], "spilled_evidence": ["bad"]}, verify=True)
    spilled_path = run_dir / "artifacts/evidence/0000"
    _flip_first_byte(spilled_path)
    with raises(ValueError, match="changed|digest"):
        _grants.external_context(run_dir, run["initial_context"], verify=True)
    with raises(ValueError, match="changed|digest"):
        reopen()


@_linux_stdio
@mark.parametrize("owner_receipts", [True, False])
def test_task_mcp_spills_oversized_upstream_leaf_responses_and_verifies_cold(
    state, tmp_path: Path, monkeypatch, source_task_mcp, owner_receipts: bool,
):
    """Oversized multi-specialist upstream outputs spill to sealed ArtifactHandles in task-mcp mode."""

    from ergora.autopilot.attempts import _agent_receipts
    from ergora.autopilot.coordination import engine, observer_input

    wf_id, wf_digest = install_fan_in_workflow(state, tmp_path, f"fanin-{'owner' if owner_receipts else 'std'}")
    filler = "Analysis finding line " + ("z" * 80) + "\n"
    spec_a_body = "# Kernel Specialist\n" + (filler * 460) + "SENTINEL_ALPHA_KERNEL_OPT = 42\n"
    spec_b_body = "# Memory Specialist\n" + (filler * 450) + "SENTINEL_BETA_MEMORY_OPT = 99\n"
    assert len(spec_a_body.encode("utf-8")) > 46_000 and len(spec_b_body.encode("utf-8")) > 45_000

    upstream_uris: list[str] = []

    async def exercise_synth_mcp(server, stderr):
        async with stdio_session(server, stderr) as session:
            tool_names = sorted(session.tools)
            assert tool_names == ["list", "query", "read"]
            listing = await session.files(path="upstream")
            assert len(listing) >= 1
            uris = [entry["uri"] for entry in listing]
            upstream_uris.extend(uris)
            found_alpha = False
            for entry in listing:
                uri = entry["uri"]
                assert uri.startswith("upstream/run-") and uri.endswith(".md")
                page = await session.read(uri, offset=0, max_bytes=512)
                assert page["content"] and page["next_offset"] == 512
                if await session.search_artifact(uri, "SENTINEL_ALPHA_KERNEL_OPT", entry["sha256"]):
                    found_alpha = True
            assert found_alpha

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        if "Target Leaf: root/spec-a" in prompt:
            run_client(touch_mcp, tmp_path / f"spec-a-{owner_receipts}.stderr", task_mcp)
            raw = dumps({"summary": "Kernel specialist findings", "artifacts": {"response": spec_a_body}}).encode()
        elif "Target Leaf: root/spec-b" in prompt:
            run_client(touch_mcp, tmp_path / f"spec-b-{owner_receipts}.stderr", task_mcp)
            raw = dumps({"summary": "Memory specialist findings", "artifacts": {"response": spec_b_body}}).encode()
        else:
            assert "Target Leaf: root/synth" in prompt
            assert len(prompt.encode("utf-8")) <= 65_536
            assert "SENTINEL_ALPHA_KERNEL_OPT" not in prompt
            run_client(exercise_synth_mcp, tmp_path / f"synth-{owner_receipts}.stderr", task_mcp)
            assert all(uri in prompt for uri in upstream_uris)
            raw = dumps({
                "summary": "Synthesized both specialists", "decision": "approve",
                "artifacts": {"response": "Approved synthesis after reading spilled upstream artifacts."},
            }).encode()
        return record_result(binding, output, prompt, raw, transcript=b"")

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
    assert upstream_uris

    # Cold verification succeeds across handoff, observer_input, and _agent_receipts.
    reopen = _export_review(state, rid)
    assert reopen()
    observed = observer_input.read(State(state.root), "demo", rid, wf_digest)
    assert observed["run"] == rid

    # 1-byte tamper on the spilled upstream artifact fails closed everywhere.
    run_dir = state.root / "autopilot/runs" / rid
    spilled_files = sorted((run_dir / "artifacts/upstream").glob("run-*.md"))
    assert spilled_files
    spilled_path = spilled_files[0]
    _flip_first_byte(spilled_path)
    synth_leaf = next(leaf for leaf in run["leaves"] if leaf["path"] == "root/synth")
    with raises(ValueError, match="changed|digest"):
        _agent_receipts.verify_agent_leaf(State(state.root), run, synth_leaf)
    with raises(ValueError, match="changed|digest"):
        reopen()
    with raises(ValueError, match="changed|digest"):
        observer_input.read(State(state.root), "demo", rid, wf_digest)


@_linux_stdio
def test_text_only_and_manifest_overflow_fail_closed_without_spilling(state, tmp_path: Path, monkeypatch, source_task_mcp):
    """text-only mode and sub-manifest prompt ceilings still fail closed with PromptCapacityError."""

    wf_id, _ = install_fan_in_workflow(state, tmp_path, "fanin-failclosed")
    big_body = "Finding " + ("q" * 45_000)

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp=None, **kwargs):
        if task_mcp is not None:
            run_client(touch_mcp, tmp_path / f"fc-{output.name}.stderr", task_mcp)
        raw = dumps({"summary": "Big specialist output", "artifacts": {"response": big_body}}).encode()
        return record_result(binding, output, prompt, raw, transcript=b"")

    monkeypatch.setattr(agents, "invoke", invoke)
    def start(goal, *, mode="task-mcp", limit=65_536, advance=True):
        return engine.start_run(
            state,
            raw_config={"project": "demo", "workflow": wf_id, "goal": goal, "mode": mode,
                        "budget": {"max_prompt_bytes": limit}, "auto_accept": True},
            options=engine.StartOptions(auto_advance=advance),
        )

    def assert_no_spill(run):
        assert run["status"] == "failed", run.get("stop_reason")
        assert "prompt limit" in (run.get("stop_reason") or "").lower()
        assert not (state.root / "autopilot/runs" / run["run_id"] / "artifacts/upstream").exists()

    assert_no_spill(start("Overflow in text-only", mode="text-only"))
    probe_run = start("Tight manifest ceiling check", advance=False)
    composition = workflows.inspect_manifest(
        state.root / "autopilot/runs" / probe_run["run_id"] / "manifest", material=True,
    )["composition"]
    synth_leaf = next(leaf for leaf in probe_run["leaves"] if leaf["path"] == "root/synth")
    base_bytes = _capacity.compute_leaf_prompt_budget(probe_run, composition, synth_leaf)["base_compiled_bytes"]
    assert_no_spill(start("Tight manifest ceiling check", limit=base_bytes + 128))

    # 3. Spill candidate filter excludes tool leaves, net-negative tiny responses, and >16 MiB cumulative spills.
    from ergora.autopilot.attempts import _agent_receipts

    def _entry(path: str, run_id: str, text: str, *, capability: str | None = None):
        ref = {"instance": path, "run_id": run_id, "input_digest": "a" * 64, "result_sha256": "b" * 64}
        doc = {"summary": "s", "artifacts": {"response": text}}
        leaf_doc: dict = {"path": path, "role": "planner", **({"capability": capability} if capability else {})}
        orig = _agent_receipts.VerifiedLeafReceipt(ref, doc, {}, b"", 1)
        inline = _upstream.render_original_upstream(ref, doc, "planner")
        return _upstream._UpstreamEntry(leaf_doc, run_id, inline, ref, orig, text, len(text.encode("utf-8")))

    e_tool = _entry("root/job", "1" * 32, "T" * 10_000, capability="job.local")
    e_tiny = _entry("root/tiny", "2" * 32, "short")
    e_big = _entry("root/big", "3" * 32, "B" * 20_000)
    assert _upstream._eligible_spill_candidates([e_tool, e_tiny, e_big]) == [2]

    # Cumulative byte cap check (monkeypatched cap) fails closed with PromptCapacityError without writing files.
    cap_run = start("Cumulative spill cap check", advance=False)
    with monkeypatch.context() as mp:
        mp.setattr(_grants, "MAX_SPILLED_UPSTREAM_BYTES", 40_000)
        cap_done = engine.advance_run(state, cap_run["run_id"])
    assert_no_spill(cap_done)


def test_bounded_task_mcp_responses_stay_within_ceiling(scoped, tmp_path: Path):
    import sqlite3

    limit = 9_216
    bounded_desc = task_mcp._read_tool_description(limit)
    assert str(limit) in bounded_desc and "operator-evidence/0001" in bounded_desc
    assert "max_bytes=65536" not in bounded_desc
    unbounded_desc = task_mcp._read_tool_description(65_536)
    assert "max_bytes=65536" in unbounded_desc and "operator-evidence/0001" in unbounded_desc

    # Materialize a sealed repository view covering read(), list(), and grep() ceiling cases.
    payloads = {
        "read/escaped.txt": b'"\\\n\t' * 2_500,
        "read/multibyte.txt": ("中文边界测试😀\n" * 3_500).encode("utf-8"),
        "read/binary.bin": bytes(range(256)) * 80,
        # Exact digit-growth case: small file with 90 hits followed by a large non-matching file.
        "a" + "x" * 42 + ".txt": b"hit " * 90,
        "z_big.txt": b"z" * 120_000,
    }
    assert len(payloads["read/multibyte.txt"]) > 65_536
    for idx in range(80):
        payloads[f"long/{'segment-' * 10}{idx:03d}.txt"] = (f"line-{idx} hit\n" * 4).encode("utf-8")

    scope_doc = seal_repo_view(tmp_path, "repo-view", payloads, max_response_bytes=limit)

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
    external = {}
    for name, media in (("quotes.txt", "text/plain"), ("quotes.sqlite", "application/vnd.sqlite3")):
        external["external/" + name] = external_grant(grant_root, tables_dir, name, media)

    scope_doc.update(tools=["grep", "list", "outline", "query", "read"], external_artifacts=external)
    view = ResourceView(scope_doc)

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
            size = _wire_size(page)
            assert size <= limit < 10_240, (uri, offset, size)
            assert page["encoding"] == expected_enc, (uri, offset, page["encoding"])
            chunk = page["content"].encode("utf-8") if page["encoding"] == "utf-8" else base64.b64decode(page["content"])
            assert len(chunk) > 0
            reassembled.extend(chunk)
            offset = page["next_offset"]
            pages += 1
        assert pages >= 2
        assert bytes(reassembled) == payloads[rel]
        assert _sha256(reassembled) == page["sha256"] == scope_doc["repo_view"]["files"][rel]["sha256"]

    # 2. list() pagination under max_response_bytes=9216 returns every entry without loss.
    listed_uris: list[str] = []
    list_offset: int | None = 0
    list_pages = 0
    while list_offset is not None:
        page = view.list(offset=list_offset)
        assert _wire_size(page) <= limit
        listed_uris.extend(entry["uri"] for entry in page["files"])
        list_offset = page["next_offset"]
        list_pages += 1
    assert list_pages >= 3
    assert listed_uris == sorted([*external, *("repo/" + name for name in payloads)])

    # 3. grep() pagination under max_response_bytes=9216 stays <= 9216 across digit-width growth and returns all hits.
    expected_hits = []
    for rel in sorted(payloads):
        raw = payloads[rel]
        pos = 0
        while (idx := raw.find(b"hit", pos)) >= 0:
            expected_hits.append({"uri": "repo/" + rel, "offset": idx, "line": 1 + raw.count(b"\n", 0, idx)})
            pos = idx + 1
    collected_hits, _, grep_pages = _collect_grep(view, "hit", limit=limit)
    assert grep_pages >= 2
    assert [{"uri": h["uri"], "offset": h["offset"], "line": h["line"]} for h in collected_hits] == expected_hits
    assert all(
        isinstance(h["preview"], str) and "hit" in h["preview"]
        and "\n" not in h["preview"] and "\r" not in h["preview"]
        for h in collected_hits
    )

    # 4. query() under max_response_bytes=9216 bounds both structured_filter and sqlite_ro outputs.
    sf = view.query("external/quotes.txt", "structured_filter", {"mode": "lines"})
    assert _wire_size(sf) <= limit
    assert sf["result"]["matches"] and sf["result"]["truncated"] is True

    sq = view.query("external/quotes.sqlite", "sqlite_ro", "SELECT id, label FROM items ORDER BY id")
    assert _wire_size(sq) <= limit
    assert sq["result"]["rows"] and sq["result"]["truncated"] is True

    for bad_limit in (True, 0, 999_999):
        with raises(ValueError, match="max_output_bytes"):
            view.query("external/quotes.txt", "structured_filter", {"mode": "lines"}, max_output_bytes=bad_limit)


def test_antigravity_truncated_read_needs_intact_rereads_across_entire_gap(scoped, tmp_path):
    _, prepared, _ = scoped
    evidence = b"E" * 65_504
    digest = _sha256(evidence)
    uri = f"operator-evidence/0001/{digest}.txt"
    identity = {"size": len(evidence), "sha256": digest}
    scope = {
        "schema_version": 1, "kind": "task-mcp-scope", "run_id": "e" * 32,
        "input_digest": "f" * 64, "instance": prepared["request"]["instance"],
        "tools": ["list", "read"], "max_response_bytes": 9_216,
        "files": {uri: {
            **identity, "content_base64": base64.b64encode(evidence).decode("ascii"),
            "sources": [{"kind": "operator_evidence", "ordinal": 1, "name": "report.txt", **identity}],
        }},
    }
    with ResourceView(scope) as view:
        assert "exhaustive_ingestion" not in view.list()["files"][0]
    scope["exhaustive_ingestion"] = [uri]
    with ResourceView(scope) as view:
        assert view.list()["files"][0]["exhaustive_ingestion"] is True
    scope_sha = _sha256(dumps(scope, sort_keys=True, ensure_ascii=False).encode())
    common = {"pid": 12345, "scope_sha256": scope_sha, "success": True}
    audit = [{**common, "method": "tools/list", "tools": ["list", "read"]}]
    outputs = []

    def record_read(offset, length):
        end = offset + length
        response = {
            "uri": uri, **identity, "offset": offset, "encoding": "utf-8",
            "content": evidence[offset:end].decode(), "next_offset": end if end < len(evidence) else None,
        }
        operation = {
            "attempt": scope["run_id"], "commit": None, "tool": "read", "success": True,
            "uri": uri, "offset": offset,
            "arguments_sha256": _json_digest({"path": uri, "offset": offset, "max_bytes": length}),
            "output_sha256": _json_digest(response),
        }
        audit.append({
            **common, "method": "tools/call", "protocol_version": "2024-11-05", "tool": "read",
            "operation": operation, "operation_sha256": _json_digest(operation),
            "read": {"uri": uri, **identity, "offset": offset, "bytes": length},
        })
        outputs.append(dumps(response, indent=2))
        return operation["output_sha256"]

    def delivered():
        (tmp_path / "stdout.txt").write_bytes(read_transcript(tmp_path, "cid-trunc-replay", outputs, "done"))
        return AntigravityBackend.native_read_output_digests(tmp_path)

    full = record_read(0, 65_504)
    outputs[0] = (
        "The tool's output was truncated due to being too long. "
        f"You can find the full output in a file at {(tmp_path / 'scratch/output.txt').as_uri()}.\n\n"
        'Here is a preview with the middle of the output truncated:\n{"uri": ...'
    )
    head = record_read(0, 7_500)
    tail = record_read(25_000, 40_504)
    digests = delivered()
    assert full not in digests and digests == {head, tail}
    with raises(ValueError, match="Required scoped resource was not completely read"):
        verify_reads(scope, json_lines(audit), delivered_output_digests=digests)

    record_read(7_500, 8_750)
    record_read(16_250, 8_750)
    coverage = verify_reads(scope, json_lines(audit), delivered_output_digests=delivered())
    assert coverage["attachments"][uri]["covered_bytes"] == 65_504
    assert "intact native read responses" in coverage["basis"]


def test_antigravity_receipts_enforce_native_delivery_only_for_bounded_scopes(
    scoped, tmp_path, monkeypatch, source_task_mcp,
):
    state, direct, _ = scoped
    request = direct["request"]
    source_dir = tmp_path / "run-input"
    prepared = review_input(scoped, source_dir, b"Review evidence.")
    digest = prepared["digest"]
    binding = {"tool": "antigravity-cli", "executable": sys.executable}

    def run(*, historical):
        def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
            texts = run_client(native_attachment_reads, tmp_path / f"native-{output.name}.stderr", task_mcp)
            outputs = [None] * len(texts) if historical else texts
            return record_review(output, prompt, read_transcript(cwd, "cid-run", outputs))

        with monkeypatch.context() as patch:
            patch.setattr(agents, "invoke", invoke)
            if historical:
                # Only capture omits the ceiling. Reopen the receipt with the current backend.
                patch.setattr(AntigravityBackend, "max_task_mcp_response_bytes", lambda self: None)
            receipt = run_review(state, source_dir, binding, digest, "Verify native receipt")
        return receipt["id"], _read_json(receipt['task_mcp']['scope']['path'])

    def verify(run_id):
        return run_delivery.verify_task_mcp_receipt(
            state, "demo", run_id, input_digest=digest, instance=request["instance"],
        )["coverage"]

    bounded_id, bounded = run(historical=False)
    assert bounded["max_response_bytes"] == 9_216
    coverage = verify(bounded_id)
    assert "intact native read responses" in coverage["basis"]
    truncate_first_tool_output(state, bounded_id)
    assert verify(bounded_id)["attachments"].keys() < coverage["attachments"].keys()

    historical_id, historical = run(historical=True)
    assert "max_response_bytes" not in historical
    directory = state.root / "runs" / historical_id
    assert AntigravityBackend(binding).delivered_task_mcp_read_digests(directory, historical) is None
    assert "successful server reads" in verify(historical_id)["basis"]


def test_antigravity_bounded_receipt_audits_and_fails_closed_on_truncated_optional_reference(
    tmp_path, monkeypatch, source_task_mcp,
):
    from fixtures.git_support import init_git_repo

    state = State(tmp_path / "opt-native-state")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "demo\n"}, message="init")
    projects.create(state, "demo", repo)
    root = workflows.install_preset(state, "training-optimization-loop")["root"]
    definition = workflows.get(state, root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    manifest = tmp_path / "manifest"
    overlay = tmp_path / "overlay"
    workflows.stage_leaf_skills(overlay, {"root/review": ["ergora-optimization-report"]}, indexed_leaves=set())
    workflows.prepare_manifest(state.root, root["id"], root["version"], grant, manifest, leaf_skill_root=overlay)
    source_dir = tmp_path / "plan-input"
    workflows.prepare_input_from_manifest(
        manifest, "root/review", b'{"goal":"Verify optional card native delivery"}', source_dir, 65_536,
    )
    digest = inspect_input(source_dir, material=True)["digest"]
    binding = {
        "tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh", "executable": sys.executable,
    }

    async def read_one_optional_card(server, stderr):

        async with stdio_session(server, stderr) as session:
            listed = await session.files()
            card = next(entry for entry in listed if entry.get("optional_reference") is True)
            await session.read(card["uri"], start_line=1, end_line=5)
            return card["uri"], session.read_texts

    read_uri = {}

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        uri, texts = run_client(read_one_optional_card, tmp_path / f"native-{output.name}.stderr", task_mcp)
        read_uri["uri"] = uri
        return record_review(output, prompt, read_transcript(cwd, "cid-opt", texts))

    monkeypatch.setattr(agents, "invoke", invoke)
    receipt = run_review(state, source_dir, binding, digest, "Verify optional native receipt")
    with verification_cache.scope():
        verified = run_delivery.verify_task_mcp_receipt(
            state, "demo", receipt["id"], input_digest=digest, instance="root/review",
        )
        assert verified["coverage"]["optional_references_read"][read_uri["uri"]]["read_bytes"] > 0
        optional_uris = partial(run_delivery.verified_optional_uris, state, "demo", receipt["id"],
                                input_digest=digest, instance="root/review", scope_sha256=verified["scope_sha256"])
        assert optional_uris() == {read_uri["uri"]}
        with raises(ValueError, match="original run, round or leaf input"):
            optional_uris(instance="root/other")
        with raises(ValueError, match="original run, round or leaf input"):
            optional_uris(dispatch_round=2)
        with raises(ValueError, match="selected digest"):
            optional_uris(input_digest="a" * 64)
        with raises(ValueError, match="frozen grant"):
            optional_uris(grant_sha256="a" * 64)
        with raises(ValueError, match="scope changed"):
            optional_uris(scope_sha256="a" * 64)

    truncate_first_tool_output(state, receipt["id"])
    with raises(ValueError, match="Optional reference read lacks intact native delivery"):
        run_delivery.verify_task_mcp_receipt(
            state, "demo", receipt["id"], input_digest=digest, instance="root/review",
        )


@_linux_stdio
def test_operator_evidence_selector_resolution_audit_and_fail_closed(
    scoped, tmp_path: Path, monkeypatch, source_task_mcp,
):
    state, direct, _ = scoped
    request = direct["request"]
    evidence = (
        OperatorEvidence("notes.txt", b"first notes body"),
        OperatorEvidence("notes.txt", b"second notes body"),
        OperatorEvidence("summary.txt", b"third summary body"),
    )
    source_dir = tmp_path / "selector-input"
    prepared = review_input(scoped, source_dir, b"Inspect sealed operator evidence.", evidence)
    expected_canonical = {
        ordinal: (
            f"operator-evidence/{ordinal:04d}",
            f"operator-evidence/{ordinal:04d}/{_sha256(item.content)}.txt",
            _sha256(item.content),
            item.content,
        )
        for ordinal, item in enumerate(evidence, 1)
    }

    async def exercise(server, stderr):
        async with stdio_session(server, stderr) as session:

            ev_list = await session.files(path="operator-evidence")
            assert [entry["selector"] for entry in ev_list] == [
                "operator-evidence/0001", "operator-evidence/0002", "operator-evidence/0003",
            ]
            assert [entry["uri"] for entry in ev_list] == [expected_canonical[i][1] for i in (1, 2, 3)]

            # Read each operator evidence item strictly by exact scope-local selector (including duplicate display names).
            for ordinal in (1, 2, 3):
                selector, canonical_uri, digest, raw = expected_canonical[ordinal]
                page = await session.read(selector)
                _assert_fields(page, uri=canonical_uri, sha256=digest)
                assert page["content"].encode("utf-8") == raw

            await session.attachments(skip_evidence=True)
            error = await session.error("read", path="operator-evidence/0099")
            assert "Unknown task resource" in error and "first notes" not in error and "second notes" not in error
            for typo, ordinal in ((expected_canonical[2][1].replace(".txt", "a.txt"), 2), ("operator-evidence/001", 1)):
                selector, uri, _, raw = expected_canonical[ordinal]
                error = await session.error("read", path=typo)
                assert "Unknown task resource" in error
                assert f"Closest available URI: {uri} (selector: {selector})" in error
                assert raw.decode() not in error
            return session.read_texts

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        read_outputs = run_client(exercise, tmp_path / "selector.stderr", task_mcp)
        return record_review(output, prompt, read_transcript(cwd, "cid-sel", read_outputs))

    monkeypatch.setattr(agents, "invoke", invoke)
    run = run_review(state, source_dir, {"tool": "antigravity-cli", "executable": sys.executable},
                      prepared["digest"], "Verify operator evidence selectors")

    scope_info = run["task_mcp"]["scope"]
    scope_doc = _read_json(scope_info['path'])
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

    assert verify_native(audit_path, scope_info["sha256"])["ready"] is True
    assert verify_reads(scope_doc, audit_raw)["attachments"].keys() >= {
        expected_canonical[i][1] for i in (1, 2, 3)
    }
    verified = run_delivery.verify_task_mcp_receipt(
        state, "demo", run["id"], input_digest=prepared["digest"], instance=request["instance"],
    )
    assert {expected_canonical[i][1] for i in (1, 2, 3)} <= verified["coverage"]["attachments"].keys()


def test_antigravity_native_read_digests_unicode_sep_errors_and_turn_boundaries(tmp_path: Path):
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

    def step(idx, payload, *, step_cid=cid, top_cid=None, error=None, ensure_ascii=True):
        return read_step(step_cid, idx, dumps(payload, ensure_ascii=ensure_ascii), error=error, top_cid=top_cid)

    init_ev = {"event": "init", "conversation_id": cid, "init": {"cwd": str(tmp_path), "agent": "ergora-task-mcp"}}
    result_ev = {
        "event": "result",
        "conversation_id": cid,
        "result": {"conversation_id": cid, "status": "SUCCESS", "num_turns": 1, "response": "ok"},
    }

    def write_raw(name: str, events: list[dict]) -> Path:
        out = tmp_path / name
        out.mkdir()
        raw = json_lines(events, ensure_ascii=False)
        (out / "stdout.txt").write_bytes(raw)
        return out

    # Unescaped U+2028/U+2029 stays LF-framed; error steps and outside-turn steps earn zero credit.
    out_ok = write_raw("ok", [
        step(0, pre_payload),
        init_ev,
        step(1, ok_payload, ensure_ascii=False),
        step(2, err_payload, error={"type": "TOOL_ERROR", "message": "failed"}),
        result_ev,
        step(3, post_payload),
    ])
    raw_bytes = (out_ok / "stdout.txt").read_bytes()
    assert "\u2028".encode() in raw_bytes and "\u2029".encode() in raw_bytes
    digests = AntigravityBackend.native_read_output_digests(out_ok)
    assert digests == frozenset({_json_digest(ok_payload)})
    assert _json_digest(err_payload) not in digests
    assert _json_digest(pre_payload) not in digests
    assert _json_digest(post_payload) not in digests

    # Mismatched top-level or nested conversation_id fails closed.
    out_bad_top = write_raw("bad-top", [init_ev, step(1, ok_payload, top_cid="cid-foreign"), result_ev])
    with raises(ValueError, match="unknown conversation"):
        AntigravityBackend.native_read_output_digests(out_bad_top)

    out_bad_step = write_raw("bad-step", [init_ev, step(1, ok_payload, step_cid="cid-foreign"), result_ev])
    with raises(ValueError, match="unknown conversation"):
        AntigravityBackend.native_read_output_digests(out_bad_step)


@mark.skipif(sys.platform != "linux", reason="External artifact block verification uses Linux descriptors")
def test_bounded_query_validation_slot_preservation_and_shared_deadline(tmp_path: Path, monkeypatch):
    grant_root = tmp_path / "grant"
    grant_root.mkdir()
    tables_dir = tmp_path / "tables"
    (grant_root / "rows.txt").write_bytes(b"alpha\nbeta\n")
    grant = external_grant(grant_root, tables_dir, "rows.txt")
    handle = grant["handle"]
    run_id = "1" * 32
    scope_path = tmp_path / f"{run_id}.scope.json"
    queries_dir = tmp_path / f"{run_id}.queries"
    queries_dir.mkdir(mode=0o700)
    scope_doc = external_scope(run_id, "2" * 64, {"external/rows.txt": grant})
    view = ResourceView(scope_doc, scope=scope_path)

    # Invalid max_output_bytes and timeout_seconds fail BEFORE claiming any .queries slot.
    for bad_output in (True, 0, 999_999):
        with raises(ValueError, match="max_output_bytes"):
            view.query("external/rows.txt", "structured_filter", {"mode": "lines"}, max_output_bytes=bad_output)
    for bad_timeout in (True, 0, -1, 31, float("nan")):
        with raises(ValueError, match="timeout_seconds"):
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

    monkeypatch.setattr(mcp_view.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(mcp_view, "query_artifact", fake_query_artifact)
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

    monkeypatch.setattr(mcp_view, "query_artifact", slow_query_artifact)
    with raises(ValueError, match="Artifact query timed out"):
        view.query("external/rows.txt", "structured_filter", {"mode": "lines"}, timeout_seconds=1.0)
    assert exhaust_calls == 1


@mark.skipif(sys.platform != "linux", reason="External artifact block verification uses Linux descriptors")
def test_resource_view_rejects_oversized_list_entry_beyond_page_zero_and_null_width(tmp_path: Path):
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
    body_sha = _sha256(body)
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
    with raises(ValueError, match="Task resource metadata exceeds the list page limit"):
        ResourceView(doc_oversized)

    # External entry whose serialized size fits next_offset=1 by 1-2 bytes but exceeds next_offset=null/1000.
    grant_root = tmp_path / "grant"
    grant_root.mkdir()
    tables_dir = tmp_path / "tables"
    (grant_root / "item.txt").write_bytes(b"hello")
    grant = external_grant(grant_root, tables_dir, "item.txt")
    handle = grant["handle"]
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
    base_len_1 = _wire_size({"files": [base_entry], "next_offset": 1})
    # Pick a URI with 4-byte UTF-8 emoji so compact UTF-8 JSON length lands 1 byte under 4096 for next_offset=1
    # and 2 bytes over 4096 for next_offset=null/1000 (within the 1100-char schema propertyNames limit).
    pad_needed = 4_095 - base_len_1
    u_count, ascii_rem = divmod(pad_needed, 4)
    uri = "ext/" + ("😀" * u_count) + ("a" * ascii_rem)
    assert len(uri) <= 1100
    tight_entry = {**base_entry, "uri": uri}
    assert _wire_size({"files": [tight_entry], "next_offset": 1}) == 4_095
    assert _wire_size({"files": [tight_entry], "next_offset": None}) == 4_098
    doc_tight = external_scope("6" * 32, "7" * 64, {uri: grant}, limit=4_096)
    with raises(ValueError, match="Task resource metadata exceeds the list page limit"):
        ResourceView(doc_tight)


@_linux_stdio
def test_task_mcp_receipt_verification_rejects_malformed_run_binding(
    scoped, tmp_path: Path, monkeypatch, source_task_mcp,
):
    state, direct, _ = scoped
    request = direct["request"]
    source_dir = tmp_path / "binding-check-input"
    prepared = review_input(scoped, source_dir, b"Check binding.")

    async def read_all(server, stderr):
        async with stdio_session(server, stderr) as session:
            await session.attachments()

    def invoke(binding, role, prompt, cwd, output, timeout, schema, *, task_mcp, **kwargs):
        run_client(read_all, tmp_path / "binding-native.stderr", task_mcp)
        return record_review(output, prompt)

    monkeypatch.setattr(agents, "invoke", invoke)
    run = run_review(state, source_dir, {"tool": "codex"}, prepared["digest"], "Test binding guard")
    run_id = run["id"]
    with state.connect() as db:
        original_doc = loads(db.execute("SELECT document FROM agent_runs WHERE id=?", (run_id,)).fetchone()[0])

    leaf = next(i for i in prepared["composition"]["instances"] if i["path"] == request["instance"])
    snapshot_prepared = inspect_input(state.root / "runs" / (run_id + ".input"), material=True)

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
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (dumps(mutated), run_id))
        with raises(ValueError, match="Invalid run binding"):
            run_delivery.verify_task_mcp_receipt(
                state, "demo", run_id, input_digest=prepared["digest"], instance=request["instance"],
            )
        with raises(ValueError, match="Invalid run binding"):
            observer_input._resources(state, {"run": mutated, "input": snapshot_prepared}, leaf, run_id, "workspace-task-mcp")


def test_repo_line_grounding_requires_utf8_text(tmp_path: Path):
    prefix = b"x" * (git_blobs._PAGE_BYTES - 1)
    files = {"assets/logo.png": prefix + b"\n\x00data", "invalid": b"header\n\xc2", "text": prefix + "正常\r\n".encode()}
    with ResourceView(seal_repo_view(tmp_path, "grounding", files)) as view:
        assert not view.has_repo_line("assets/logo.png", 1)
        assert not view.has_repo_line("invalid", 1)
        assert view.has_repo_line("text", 1) and not view.has_repo_line("text", 2)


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
    assert len(multi_block) > 2 * git_blobs._PAGE_BYTES

    # Separate file with a mixed-case match straddling the exact first 64 KiB block boundary (byte 65534..65539).
    first_boundary_prefix = b"line1\nline2\r\nline3\r"
    first_boundary_line = b"z" * (65_534 - len(first_boundary_prefix)) + b"ToKeN end\n"
    first_boundary_file = first_boundary_prefix + first_boundary_line
    assert first_boundary_file[65_534:65_539] == b"ToKeN"

    scope_doc = seal_repo_view(
        tmp_path,
        "grep-lines",
        {
            "01_multiline.txt": multiline,
            "02_cr_only.txt": cr_only,
            "03_multiblock.txt": multi_block,
            "04_boundary.txt": first_boundary_file,
        },
    )
    view = ResourceView(scope_doc)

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
    _assert_fields(straddle_hit, offset=131070, line=2373)
    assert straddle_hit["preview"].startswith("...") and straddle_hit["preview"].endswith("ToKeN after-boundary")
    assert (mb_hits[-1]["line"], mb_hits[-1]["preview"]) == (2_374, "final TOKEN")

    boundary_hit, = [hit for hit in full_hits if hit["uri"] == "repo/04_boundary.txt"]
    _assert_fields(boundary_hit, offset=65534, line=4, preview='...' + 'z' * 151 + 'ToKeN end')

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
    def collect_all(active_view, *, max_hits=100, max_scan_bytes=git_blobs._SCAN_BYTES, reload_each_page=False):
        hits, _, pages = _collect_grep(
            active_view, "token", limit=active_view.max_response_bytes, ignore_case=True,
            max_hits=max_hits, max_scan_bytes=max_scan_bytes, reload_scope=scope_doc if reload_each_page else None,
        )
        return hits, pages

    assert collect_all(view, max_hits=1)[0] == full_hits
    assert collect_all(view, max_hits=2, max_scan_bytes=1_024)[0] == full_hits
    assert collect_all(view, max_hits=1, max_scan_bytes=32_770, reload_each_page=True)[0] == full_hits

    tight_doc = {**scope_doc, "max_response_bytes": 4_096}
    tight_view = ResourceView(tight_doc)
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
    scope_doc = seal_repo_view(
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
    view = ResourceView(scope_doc)

    hits = []
    cursor = 0
    while cursor is not None:
        page = view.grep("NEEDLE", cursor=cursor)
        assert _wire_size(page) <= limit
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
    assert len(ascii_hits[1]["preview"]) <= mcp_search._GREP_PREVIEW_BYTES + 6

    # Long single-line multi-byte UTF-8: clean UTF-8 boundary clipping with zero replacement chars.
    utf8_hit, = by_uri["repo/02_long_utf8.txt"]
    assert utf8_hit["line"] == 1
    assert utf8_hit["preview"].startswith("...") and utf8_hit["preview"].endswith("...")
    assert "NEEDLE" in utf8_hit["preview"] and "\ufffd" not in utf8_hit["preview"]

    # NUL marks the entire file, including matches beyond its first block.
    assert "repo/03_binary.bin" not in by_uri
    assert page["skipped_files"] == [{"uri": "repo/03_binary.bin", "size": len(binary_multiline), "reason": "binary"}]

    # Genuinely malformed bytes at exact clip boundaries emit replacement chars instead of being dropped.
    edge_hits = by_uri["repo/04_malformed_edges.bin"]
    assert [h["line"] for h in edge_hits] == [1, 2]
    assert edge_hits[0]["preview"] == "NEEDLE" + "a" * 153 + "\ufffd..."
    assert edge_hits[1]["preview"] == "...\ufffd" + "a" * 153 + "NEEDLE"


@mark.parametrize(
    ("limit", "rel_path"),
    [
        (4_096, "/".join(["😀" * 60] * 14)),
    ],
)
@mark.parametrize("match_at_end", [False, True])
def test_grep_shrinks_single_hit_preview_when_long_escaped_uri_fits_list_admission(
    tmp_path: Path, limit: int, rel_path: str, match_at_end: bool,
):
    payload = (b"\x01" * 70_000 + b"X") if match_at_end else (b"X" + b"\x01" * 70_000)
    scope_doc = seal_repo_view(
        tmp_path,
        f"grep-tight-{limit}-{'end' if match_at_end else 'start'}",
        {rel_path: payload},
        max_response_bytes=limit,
    )
    view = ResourceView(scope_doc)

    page = view.grep("X")
    assert _wire_size(page) <= limit
    hit, = page["hits"]
    expected_offset = 70_000 if match_at_end else 0
    _assert_fields(hit, uri='repo/' + rel_path, offset=expected_offset, line=1)
    assert "X" in hit["preview"] and len(hit["preview"]) < mcp_search._GREP_PREVIEW_BYTES
    if match_at_end:
        assert hit["preview"].startswith("...") and hit["preview"].endswith("X")
    else:
        assert hit["preview"].startswith("X") and hit["preview"].endswith("...")


def test_grep_reuses_verified_blocks_per_call_and_detects_preview_block_tampering(tmp_path: Path):
    payload = b"x" * 131_072
    sparse = b"MATCH" + b"." * (6 * git_blobs._PAGE_BYTES - 10) + b"MATCH"
    scope_doc = seal_repo_view(tmp_path, "grep-cache", {"dense.txt": payload, "sparse.txt": sparse})
    view = ResourceView(scope_doc)
    resource = view.contents["repo/dense.txt"]
    assert isinstance(resource, mcp_resources._SnapshotResource)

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
    def track_cache(resource):
        assert isinstance(resource, mcp_resources._SnapshotResource)
        read_cached = resource.read_cached
        sizes = []

        def track(start, end, cache):
            result = read_cached(start, end, cache)
            sizes.append(len(cache))
            return result

        resource.read_cached = track
        return sizes

    sizes = track_cache(view.contents["repo/sparse.txt"])
    sparse_page = view.grep("MATCH", cursor=len(payload))
    assert sparse_page["next_cursor"] is None and len(sparse_page["hits"]) == 2
    assert 1 <= max(sizes) <= 3

    # Resumed scan at cursor=B-1 with a hit at 3*B-10 whose preview reaches block 3 must still peak at <= 3 blocks.
    resumed_sparse = b"." * (3 * git_blobs._PAGE_BYTES - 10) + b"X" + b"." * (3 * git_blobs._PAGE_BYTES + 9)
    resumed_doc = seal_repo_view(tmp_path, "grep-cache-resumed", {"resumed.txt": resumed_sparse})
    resumed_view = ResourceView(resumed_doc)
    resumed_sizes = track_cache(resumed_view.contents["repo/resumed.txt"])
    resumed_page = resumed_view.grep("X", cursor=git_blobs._PAGE_BYTES - 1)
    assert resumed_page["next_cursor"] is None and len(resumed_page["hits"]) == 1
    assert resumed_page["hits"][0]["offset"] == 3 * git_blobs._PAGE_BYTES - 10
    assert 1 <= max(resumed_sizes) <= 3

    # Mutate block 0 used by the sniff and preview. The next call must detect it.
    target = Path(scope_doc["repo_view"]["root"]) / "dense.txt"
    target.chmod(0o600)
    with target.open("r+b") as stream:
        stream.write(b"y")
    target.chmod(0o400)
    with raises(ValueError, match="block changed"):
        view.grep("x", cursor=65_536, max_scan_bytes=100)


def test_read_line_native_paging_snapping_and_edge_cases(tmp_path: Path):
    limit = 9_216
    split_crlf = b"a" * 65_535 + b"\r\nline2\n"
    assert split_crlf[65_535:65_537] == b"\r\n"

    long_single_utf8 = ("中文长行数据" * 2_500 + "\r\ntail line\n").encode("utf-8")
    assert len(long_single_utf8) > 20_000
    long_single_over_64k = b"z" * 70_000 + b"\nafter64k\n"
    multiline_utf8 = "".join(f"line-{i:04d} 中文测试 \"escaped\" \\val\n" for i in range(1, 401)).encode("utf-8")
    mixed_corrupt = b"good-1\ngood-2\n\xff\xfe-bad-line\ngood-4\n"

    scope_doc = seal_repo_view(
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
    view = ResourceView(scope_doc)

    # 1. Empty file: total_lines=0, eof=True; start_line=1 allowed, start_line=2 rejected.
    empty_cases: tuple[dict, ...] = ({}, {"start_line": 1}, {"start_line": 1, "end_line": 5}, {"offset": 0})
    for call_kwargs in empty_cases:
        empty_page = view.read("repo/empty.txt", **call_kwargs)
        _assert_fields(
            empty_page,
            content='',
            encoding='utf-8',
            start_line=None,
            end_line=None,
            total_lines=0,
            next_line=None,
            next_offset=None,
            eof=True,
        )
        assert "unread_ranges" not in empty_page
    with raises(ValueError, match="exceeds file line count"):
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
        _assert_fields(p1, content=expected_lines[0], start_line=1, end_line=1, total_lines=total, next_line=2, eof=False)
        p_rest = view.read(uri, start_line=2, end_line=999)
        _assert_fields(
            p_rest,
            content=''.join(expected_lines[1:]),
            start_line=2,
            end_line=total,
            total_lines=total,
            next_line=None,
            eof=True,
        )
        with raises(ValueError, match="exceeds file line count"):
            view.read(uri, start_line=total + 1)

    # 3. Validation errors: bool, <=0, end_line < start_line, combining start_line/end_line with offset.
    for bad_kwargs, reason in (
        ({"start_line": 0}, "Read start_line at /: 0 is less"),
        ({"start_line": -3}, "Read start_line at /: -3 is less"),
        ({"start_line": True}, "Read start_line at /: True is not of type"),
        ({"end_line": 0}, "Read end_line at /: 0 is less"),
        ({"end_line": False}, "Read end_line at /: False is not of type"),
        ({"start_line": 2, "end_line": 1},
         r"Read end_line must be greater than or equal to start_line.*inclusive 1-based ending line number, not a line count"),
        ({"start_line": 1, "offset": 0}, "Cannot combine start_line/end_line with offset"),
        ({"end_line": 1, "offset": 0}, "Cannot combine start_line/end_line with offset"),
    ):
        with raises(ValueError, match=reason):
            view.read(
                "repo/lf_trailing.txt", start_line=bad_kwargs.get("start_line"),
                end_line=bad_kwargs.get("end_line"), offset=bad_kwargs.get("offset"),
            )

    # 4. Split CRLF right across the 64 KiB block boundary: start_line=2 seeks cleanly to byte 65537.
    split_l2 = view.read("repo/split_crlf.txt", start_line=2)
    _assert_fields(split_l2, offset=65537, content='line2\n', start_line=2, end_line=2, total_lines=2, eof=True)

    # Unbounded view (omitted max_response_bytes) snaps UTF-8 and never splits the cross-block CRLF.
    unbounded_doc = {k: v for k, v in scope_doc.items() if k != "max_response_bytes"}
    unbounded_view = ResourceView(unbounded_doc)
    unbounded_p1 = unbounded_view.read("repo/split_crlf.txt")
    _assert_fields(unbounded_p1, offset=0, next_offset=65535, line_truncated=True, next_line=None)
    unbounded_p2 = unbounded_view.read("repo/split_crlf.txt", offset=unbounded_p1["next_offset"])
    _assert_fields(unbounded_p2, content='\r\nline2\n', eof=True)
    assert unbounded_p1["content"].encode() + unbounded_p2["content"].encode() == split_crlf

    # Explicit max_response_bytes=65536 strictly enforces the serialized ceiling even on a 65536-byte line.
    explicit_64k = ResourceView({**scope_doc, "max_response_bytes": 65_536})
    p64 = explicit_64k.read("repo/long_over_64k.txt")
    assert _wire_size(p64) <= 65_536
    assert p64["line_truncated"] is True and p64["next_offset"] < 65_536

    _check_line_snapping(view, scope_doc, limit, multiline_utf8, long_single_utf8, long_single_over_64k)


def _check_line_snapping(view, scope_doc, limit, multiline_utf8, long_single_utf8, long_single_over_64k):
    # 5. Complete-line snapping under max_response_bytes=9216 (and 4096): zero mid-line splits, exact reassembly.
    for page_limit in (9_216, 4_096):
        paged_view = ResourceView({**scope_doc, "max_response_bytes": page_limit})
        reassembled = bytearray()
        next_line: int | None = 1
        pages = 0
        while next_line is not None:
            page = paged_view.read("repo/multiline.txt") if pages == 0 else paged_view.read(
                "repo/multiline.txt", start_line=next_line,
            )
            assert _wire_size(page) <= page_limit
            _assert_fields(page, encoding='utf-8', total_lines=400)
            assert page["content"].endswith("\n") and "line_truncated" not in page
            assert page["start_line"] == next_line
            assert page["content"].count("\n") == page["end_line"] - page["start_line"] + 1
            reassembled.extend(page["content"].encode("utf-8"))
            if page["eof"]:
                _assert_fields(page, next_line=None, next_offset=None)
            else:
                _assert_fields(
                    page,
                    next_line=page['end_line'] + 1,
                    next_offset=page['offset'] + len(page['content'].encode('utf-8')),
                )
            next_line = page["next_line"]
            pages += 1
        assert pages >= (2 if page_limit == 9_216 else 3) and bytes(reassembled) == multiline_utf8

    # Bounded end_line request truncates cleanly to complete lines before requested end_line.
    sub_page = view.read("repo/multiline.txt", start_line=10, end_line=350)
    assert _wire_size(sub_page) <= limit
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
            assert _wire_size(page) <= limit
            assert page["encoding"] == "utf-8" and len(page["content"]) > 0
            chunk = page["content"].encode("utf-8")
            reassembled.extend(chunk)
            if page.get("line_truncated"):
                saw_truncated = True
                _assert_fields(page, next_line=None, eof=False)
                assert page["next_offset"] is not None and page["next_offset"] > page["offset"]
                assert not (chunk.endswith(b"\r") and expected_raw[page["next_offset"]:page["next_offset"] + 1] == b"\n")
                page = view.read(uri, offset=page["next_offset"])
            elif page["next_line"] is not None:
                saw_line_resume = True
                page = view.read(uri, start_line=page["next_line"])
            else:
                _assert_fields(page, eof=True, next_offset=None)
                break
        assert saw_truncated and bytes(reassembled) == expected_raw
        if rel == "long_over_64k.txt":
            assert saw_line_resume or reassembled.endswith(b"after64k\n")

    # 7. Binary & mixed-corrupt files: graceful base64 fallback on bad lines, clean UTF-8 on valid lines.
    bin_page = view.read("repo/binary.bin")
    assert _wire_size(bin_page) <= limit
    _assert_fields(bin_page, encoding='base64', eof=False, start_line=None, end_line=None, total_lines=None, next_line=None)
    bin_line_fallback = view.read("repo/mixed_corrupt.txt", start_line=3, end_line=3)
    assert bin_line_fallback["encoding"] == "base64"
    assert base64.b64decode(bin_line_fallback["content"]) == b"\xff\xfe-bad-line\n"
    good_before = view.read("repo/mixed_corrupt.txt", start_line=1, end_line=2)
    _assert_fields(
        good_before,
        encoding='utf-8',
        content='good-1\ngood-2\n',
        start_line=1,
        end_line=2,
        total_lines=4,
        next_line=3,
    )
    good_after = view.read("repo/mixed_corrupt.txt", start_line=4, end_line=4)
    _assert_fields(good_after, encoding='utf-8', content='good-4\n', eof=True)


@mark.skipif(sys.platform != "linux", reason="External artifact handles require Linux")
def test_external_line_paging_and_tamper_detection(tmp_path):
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
    grants = {"external/" + name: external_grant(grant_root, tables, name) for name in ("spilled.txt", "huge.log")}
    ext_view = ResourceView(external_scope("e" * 32, "f" * 64, grants))
    sp_p = ext_view.read("external/spilled.txt", start_line=2, end_line=2)
    _assert_fields(sp_p, content='ext-2\n', start_line=2, end_line=2, total_lines=3, next_line=3)
    # Tampering after line index creation is still caught on subsequent reads.
    spilled.write_bytes(b"ext-1\nTAMPR\next-3\n")
    with raises(ValueError, match="block|changed"):
        ext_view.read("external/spilled.txt", start_line=2, end_line=2)
    # > 10 MiB external artifact rejects explicit start_line cleanly but still supports default/offset reads.
    with raises(ValueError, match="10 MiB"):
        ext_view.read("external/huge.log", start_line=1)
    huge_p = ext_view.read("external/huge.log")
    _assert_fields(huge_p, offset=0, total_lines=None, next_line=None, start_line=1, eof=False)


def _check_out_of_order_line_gaps(scope_path, scope, scope_doc):
    # Part 1: Direct ResourceView out-of-order reads, partial-line gap, and >16 gap coalescing.
    direct_view = ResourceView.load(scope_path, scope["sha256"])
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
    tight_view = ResourceView({**scope_doc, "max_response_bytes": 4_096})
    gap_page = None
    for line_no in range(2, 60, 2):
        gap_page = tight_view.read("operator-evidence/0001", start_line=line_no, end_line=line_no)
        assert _wire_size(gap_page) <= 4_096
    assert gap_page is not None
    assert len(gap_page["unread_ranges"]) == 16
    assert gap_page["unread_ranges"][0] == [1, 1] and gap_page["unread_ranges"][-1][1] == 600


@_linux_stdio
def test_required_resource_line_paging_unread_ranges_and_full_coverage_over_stdio(
    scoped, tmp_path: Path, source_task_mcp,
):
    # 23+ KiB multi-line evidence (reproducing the >8.5 KiB multi-page incident), empty evidence, and 20+ KiB single line.
    ev_multiline = "".join(f"metric_row_{i:04d} latency_ms={100 + i * 0.1:.1f} rank=0\n" for i in range(1, 601)).encode("utf-8")
    assert len(ev_multiline) > 23_000
    ev_empty = b""
    ev_long_line = (b"single_long_token_" * 1_200)
    assert len(ev_long_line) > 20_000 and b"\n" not in ev_long_line

    source_dir = tmp_path / "line-cov-input"
    prepared = review_input(scoped, source_dir, b"Inspect paged required evidence.", (
        OperatorEvidence("metrics.txt", ev_multiline),
        OperatorEvidence("empty.txt", ev_empty),
        OperatorEvidence("wide.txt", ev_long_line),
    ))
    run_id = "f" * 32
    scope_path = tmp_path / f"{run_id}.scope.json"
    scope = freeze_scope(prepared, run_id, scope_path, max_response_bytes=9_216, exhaustive_ingestion=[
        workflows.operator_evidence_uri(i, _sha256(body))
        for i, body in enumerate((ev_multiline, ev_empty, ev_long_line), 1)
    ])
    scope_doc = _read_json(scope_path)

    _check_out_of_order_line_gaps(scope_path, scope, scope_doc)

    # Part 2: Full end-to-end stdio MCP round-trip with line-native paging + verify_reads + Antigravity digest crosscheck.
    audit_path = tmp_path / "line-cov.mcp-native.jsonl"

    async def exercise(stderr):
        async with stdio_session(launch_server(scope, audit_path), stderr, limit=9_216) as session:
            tools = session.tools
            read_props = list(tools["read"].input_schema["properties"])
            assert read_props[:3] == ["path", "start_line", "end_line"]
            end_line_desc = tools["read"].input_schema["properties"]["end_line"]["description"]
            assert "inclusive 1-based" in end_line_desc.lower() and "not a line count" in end_line_desc.lower()
            assert "not a line count" in (tools["read"].description or "").lower()
            err_text = await session.error("read", path="operator-evidence/0001", start_line=50, end_line=10)
            assert "inclusive 1-based ending line number, not a line count" in err_text

            # Page operator-evidence/0001 purely with start_line=next_line.
            rebuilt_multi = bytearray()
            page_count = 0
            cur_line: int | None = None
            while True:
                args = {"path": "operator-evidence/0001"} if cur_line is None else {
                    "path": "operator-evidence/0001", "start_line": cur_line,
                }
                page = await session.call("read", **args)
                rebuilt_multi.extend(page["content"].encode("utf-8"))
                page_count += 1
                if page["eof"]:
                    _assert_fields(page, next_line=None, unread_ranges=[])
                    break
                assert page["unread_ranges"] == [[page["next_line"], 600]]
                cur_line = page["next_line"]
            assert page_count >= 3 and bytes(rebuilt_multi) == ev_multiline

            # Verify empty required evidence fails verify_reads BEFORE reading, then passes AFTER reading.
            await session.attachments(skip_evidence=True, paginate=True)
            # Wide lines resume by byte offset.
            rebuilt_wide = bytearray()
            w_page = await session.read("operator-evidence/0003")
            while True:
                rebuilt_wide.extend(w_page["content"].encode("utf-8"))
                if w_page["eof"]:
                    assert w_page["unread_ranges"] == []
                    break
                _assert_fields(w_page, line_truncated=True, next_line=None, unread_ranges=[[1, 1]])
                w_page = await session.read("operator-evidence/0003", offset=w_page["next_offset"])
            assert bytes(rebuilt_wide) == ev_long_line

            # Still missing empty operator-evidence/0002 -> verify_reads fails closed!
            with raises(ValueError, match="operator-evidence/0002"):
                verify_reads(scope_doc, audit_path.read_bytes())

            # Now read empty operator-evidence/0002 -> unread_ranges=[], total_lines=0, eof=True.
            page = await session.read("operator-evidence/0002")
            _assert_fields(page, total_lines=0, eof=True, unread_ranges=[])
            return session.read_texts

    read_texts = run_client(exercise, tmp_path / "line-cov.stderr")

    audit_raw = audit_path.read_bytes()
    events = parse_audit_events(audit_raw, "Line-paged audit")
    # Every start_line read recorded exact matching operation.offset == read.offset.
    read_events = [e for e in events if e.get("tool") == "read" and e.get("success") is True]
    assert any(e["read"]["offset"] > 0 for e in read_events)
    assert all(e["operation"]["offset"] == e["read"]["offset"] for e in read_events)

    assert verify_native(audit_path, scope["sha256"], expected_tools=scope_doc["tools"])["ready"]
    assert verify_cleanup(audit_raw, scope["sha256"])["state"] == "closed"

    # Cross-check intact native read digests (simulating Antigravity stdout.txt).
    delivered = frozenset(_json_digest(loads(text)) for text in read_texts)
    coverage = verify_reads(scope_doc, audit_raw, delivered_output_digests=delivered)["attachments"]
    assert len(coverage) == 6
    assert all(item["covered_bytes"] == item["size"] for item in coverage.values())


@_linux_stdio
def test_grep_scoped_path_filtering_pagination_and_security_over_stdio(
    scoped, tmp_path: Path, source_task_mcp,
):
    limit = 4_096
    payloads = {
        "README.md": b"intro TOKEN top\n",
        "nav.py": b"# header\ndef f():\n    return 1\npass\n",
        "src/a.py": "".join(f"a_line_{i:03d} TOKEN value\n" for i in range(1, 75)).encode("utf-8"),
        "src/sub/b.py": b"sub-1\nsub-2 TOKEN nested\n",
        "src_extra/c.py": b"sibling TOKEN must not match repo/src\n",
        "tests/test_a.py": b"test TOKEN elsewhere\n",
    }
    scope_doc = seal_repo_view(tmp_path, "scoped-grep", payloads, max_response_bytes=limit)
    view = ResourceView(scope_doc)

    def collect(path="", **options):
        return _collect_grep(view, "TOKEN", limit=limit, path=path, **options)

    all_hits, _, _ = collect()
    repo_hits, _, _ = collect("repo")
    assert all_hits == repo_hits and len(all_hits) == 78

    # Directory prefix filtering excludes sibling prefix `repo/src_extra/c.py` and never reads outside files.
    other_res = view.contents["repo/tests/test_a.py"]
    assert isinstance(other_res, mcp_resources._SnapshotResource)
    orig_read = other_res.read
    other_res.read = lambda s, e: pytest.fail("grep(path='repo/src') must not read outside files")  # type: ignore[method-assign]
    src_hits, src_scanned, src_pages = collect("repo/src")
    other_res.read = orig_read  # type: ignore[method-assign]

    assert src_pages >= 2
    assert src_hits == [h for h in all_hits if h["uri"].startswith("repo/src/")]
    assert all(h["uri"] in ("repo/src/a.py", "repo/src/sub/b.py") for h in src_hits)
    assert src_scanned > 0
    full_src_page = ResourceView({**scope_doc, "max_response_bytes": 65_536}).grep("TOKEN", path="repo/src")
    assert full_src_page["scanned_bytes"] == len(payloads["src/a.py"]) + len(payloads["src/sub/b.py"])

    # Exact single-file scope + small max_hits pagination.
    file_hits, _, file_pages = collect("repo/src/sub/b.py", max_hits=1)
    assert file_pages == 2
    assert file_hits == [{"uri": "repo/src/sub/b.py", "offset": 12, "line": 2, "preview": "sub-2 TOKEN nested"}]
    with raises(ValueError, match="Search cursor at /: 26 is greater than the maximum of 25"):
        view.grep("TOKEN", path="repo/src/sub/b.py", cursor=len(payloads["src/sub/b.py"]) + 1)

    # Empty repo_view accepts path="" and path="repo".
    empty_repo_view = ResourceView(seal_repo_view(tmp_path, "empty-grep", {}, max_response_bytes=limit))
    for p in ("", "repo"):
        assert empty_repo_view.grep("TOKEN", path=p) == {"hits": [], "scanned_bytes": 0, "next_cursor": None}

    # Path traversal, outside-scope namespaces, missing repo/ prefix, unknown paths, and bad types fail closed.
    for bad_path in (
        "../secret",
        "/etc/passwd",
        "C:/secret",
        "repo/../src",
        "repo//src",
        "repo/src//",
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
        with raises(ValueError, match="Task MCP resource requires a portable relative path|Unknown repository path|Expected a valid repository path"):
            view.grep("TOKEN", path=bad_path)
    with raises(ValueError, match="did you mean 'repo/src/a.py'"):
        view.grep("TOKEN", path="src/a.py")
    with raises(ValueError, match="Expected a valid repository path"):
        view.grep("TOKEN", path=123)  # type: ignore[arg-type]

    # End-to-end stdio MCP round-trip verifying tool schema, scoped grep, error handling, and audit receipts.
    scope_path = tmp_path / "scoped-grep.scope.json"
    scope_bytes = dumps(scope_doc, sort_keys=True, ensure_ascii=False).encode("utf-8")
    scope_path.write_bytes(scope_bytes)
    scope_sha = _sha256(scope_bytes)
    audit_path = tmp_path / "scoped-grep.mcp-native.jsonl"

    async def exercise(stderr):
        cfg = launch_server({"path": str(scope_path), "sha256": scope_sha}, audit_path)
        async with stdio_session(cfg, stderr) as session:
            tools = session.tools
            assert {"path", "path_glob"} <= tools["grep"].input_schema["properties"].keys()
            assert "path_glob" in tools["grep"].description
            assert "symbol" in tools["read"].input_schema["properties"]
            assert (await session.call("outline", path="repo/nav.py"))["symbols"][0]["name"] == "f"
            assert (await session.read("repo/nav.py", symbol="f"))["content"] == "def f():\n    return 1\n"
            assert (await session.call("grep", literal="TOKEN", path="repo/src/sub"))["hits"] == file_hits
            assert (await session.call("grep", literal="TOKEN", path=""))["hits"]
            assert (await session.call("grep", literal="TOKEN", path="repo/src", path_glob="src/*/b.py"))["hits"] == file_hits
            await session.error("grep", literal="TOKEN", path="../escape")
            assert "path_glob" in await session.error("grep", literal="TOKEN", path_glob="../*")

    run_client(exercise, tmp_path / "scoped-grep.stderr")

    audit_raw = audit_path.read_bytes()
    events = parse_audit_events(audit_raw, "Scoped grep audit")
    outline_event, = [e for e in events if e.get("tool") == "outline"]
    assert "read" not in outline_event
    symbol_event, = [e for e in events if e.get("tool") == "read"]
    assert symbol_event["read"]["offset"] == 9 and symbol_event["read"]["bytes"] == len(b"def f():\n    return 1\n")
    assert verify_reads(scope_doc, audit_raw)["attachments"] == {}
    symbol_event["read"]["slice_sha256"] = "0" * 64
    symbol_event["receipt_sha256"] = _json_digest(symbol_event["read"])
    with raises(ValueError, match="fixed scope"):
        verify_reads(scope_doc, b"".join(_canonical_bytes(e) + b"\n" for e in events))
    grep_ops = [e["operation"] for e in events if e.get("tool") == "grep"]
    assert [(op["success"], op["uri"]) for op in grep_ops] == [
        (True, "repo/src/sub"),
        (True, "repo"),
        (True, "repo/src"),
        (False, "../escape"),
        (False, "repo"),
    ]
    assert verify_native(audit_path, scope_sha, expected_tools=scope_doc["tools"])["ready"]
    assert verify_cleanup(audit_raw, scope_sha)["state"] == "closed"


def test_wave19a_audit_edge_cases_empty_reopen_utf8_bounds(scoped, tmp_path: Path):
    state, direct, _ = scoped
    request = direct["request"]

    # 1. File-backed empty required resource removed after load MUST fail closed (never earn coverage).
    empty_input = tmp_path / "empty-reopen-input"
    workflows.prepare_input(
        state.root, "outer", "1.0.0", request["instance"], request["grant"],
        b"Check empty file verification.", empty_input, 30_000,
        operator_evidence=(OperatorEvidence("empty.txt", b""),),
    )
    run_id = "9" * 32
    run_input = tmp_path / f"{run_id}.input"
    shutil.copytree(empty_input, run_input)
    empty_prepared = inspect_input(run_input, material=True)
    empty_scope_path = tmp_path / f"{run_id}.scope.json"
    empty_scope = freeze_scope(empty_prepared, run_id, empty_scope_path, reference_input=True, max_response_bytes=9_216)
    empty_view = ResourceView.load(empty_scope_path, empty_scope["sha256"])
    empty_uri = empty_view._evidence_selectors["operator-evidence/0001"]
    (run_input / "assets" / empty_uri).unlink()
    with raises((ValueError, FileNotFoundError), match="No such file or directory"):
        empty_view.read("operator-evidence/0001")
    assert empty_uri not in empty_view._read_spans

    # 2. Malformed byte before newline is NOT trimmed as incomplete UTF-8; 1-byte line-mode refuses split CRLF/UTF-8.
    edge_doc = seal_repo_view(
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
    edge_view = ResourceView(edge_doc)
    bad_line = edge_view.read("repo/bad_tail.txt", start_line=1, end_line=1)
    assert bad_line["encoding"] == "base64" and base64.b64decode(bad_line["content"]) == b"ok\xff\n"
    assert bad_line["next_offset"] == 4 and "line_truncated" not in bad_line
    with raises(ValueError, match="too small"):
        edge_view.read("repo/crlf_start.txt", start_line=1, max_bytes=1)
    with raises(ValueError, match="too small"):
        edge_view.read("repo/utf8_start.txt", start_line=1, max_bytes=1)
    # Malformed lead byte (b"\xc3A\n") is not a valid split UTF-8 char and falls back cleanly to base64.
    bad_lead = edge_view.read("repo/bad_lead.txt", start_line=1, max_bytes=1)
    assert bad_lead["encoding"] == "base64" and base64.b64decode(bad_lead["content"]) == b"\xc3"
    # Explicit byte-mode preserves exact requested 2-byte base64 window even under an explicit response limit.
    raw_byte = edge_view.read("repo/byte_utf8.txt", offset=0, max_bytes=2)
    assert raw_byte["encoding"] == "base64" and base64.b64decode(raw_byte["content"]) == "Aé".encode()[:2]
    assert raw_byte["next_offset"] == 2

    # 3. Non-monotone unread_ranges transition: closing a gap makes 2 complete lines fit even when 1 line exceeds limit.
    non_mono_body = ("x" * 3_746 + "\n" + "\n" + "z" * 80 + "\n" + "d\n" + "e\n").encode("utf-8")
    nm_input = tmp_path / "non-mono-input"
    prepared = review_input(scoped, nm_input, b"Test non-monotone gap closure.", (OperatorEvidence("gap.txt", non_mono_body),))
    nm_scope_path = tmp_path / "non-mono.scope.json"
    freeze_scope(prepared, "8" * 32, nm_scope_path, max_response_bytes=4_096)
    nm_doc = _read_json(nm_scope_path)
    mixed_uri = add_skill_attachment(nm_doc, "mixed.bin", b"a\n\xff\n")
    nm_doc["exhaustive_ingestion"] = [workflows.operator_evidence_uri(1, _sha256(non_mono_body)), mixed_uri]
    nm_view = ResourceView(nm_doc)
    nm_view.read("operator-evidence/0001", start_line=3, end_line=4)
    p12 = nm_view.read("operator-evidence/0001", start_line=1)
    assert _wire_size(p12) <= 4_096
    _assert_fields(p12, start_line=1, end_line=2)
    assert "line_truncated" not in p12 and p12["unread_ranges"] == [[5, 5]]

    # 4. Base64 page on required mixed resource reports unread_ranges=[] once complete.
    m1 = nm_view.read(mixed_uri, start_line=1, end_line=1)
    _assert_fields(m1, encoding='utf-8', unread_ranges=[[2, 2]])
    m2 = nm_view.read(mixed_uri, start_line=2, end_line=2)
    _assert_fields(m2, encoding='base64', unread_ranges=[])

    # 5. Scope admission rejects an oversized UTF-8 URI whose read envelope exceeds 4096 B,
    # while admitting a slightly shorter UTF-8 URI that fits within 4096 B.
    long_rel = "/".join(["😀" * 60] * 16 + ["😀" * 20])
    unreadable_doc = seal_repo_view(tmp_path, "unreadable-uri", {long_rel: b"X"}, max_response_bytes=4_096)
    with raises(ValueError, match="Task (resource|MCP read response) metadata exceeds"):
        ResourceView(unreadable_doc)
    readable_rel = "/".join(["😀" * 60] * 16)
    readable_view = ResourceView(
        seal_repo_view(tmp_path, "readable-uri", {readable_rel: b"X"}, max_response_bytes=4_096)
    )
    readable_page = readable_view.read("repo/" + readable_rel)
    assert readable_page["content"] == "X" and _wire_size(readable_page) <= 4_096

    # 6. Failed grep with falsy non-string path records uri=None, and long unknown path error is bounded.
    bad_grep_audit = task_mcp._audit_call(edge_view, "grep", False, {"content": []}, {"literal": "x", "path": False})
    assert bad_grep_audit["operation"]["uri"] is None
    with raises(ValueError, match=r"\.\.\.") as long_grep_err:
        edge_view.grep("x", path="repo/" + "😀" * 1_090)
    assert len(str(long_grep_err.value).encode("utf-8")) < 2_048


@mark.skipif(sys.platform != "linux", reason="External artifact handles require Linux")
def test_external_line_index_reads_each_block_once_at_size_limit(tmp_path):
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
    grants = {
        "external/oneblock.txt": external_grant(grant_root, tables, "oneblock.txt", block_bytes=262_144),
        "external/ten_million_one.txt": external_grant(grant_root, tables, "ten_million_one.txt"),
        "external/over_10mib.txt": external_grant(grant_root, tables, "over_10mib.txt"),
    }
    ext_view = ResourceView(external_scope("7" * 32, "6" * 64, grants))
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
    with raises(ValueError, match="10 MiB"):
        ext_view.read("external/over_10mib.txt", start_line=1)


def test_git_objects_repo_view_lifts_4096_file_limit_with_compact_scope_and_fast_grep(prepared, tmp_path):
    repo = tmp_path / "monorepo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    stream_lines = [
        "commit refs/heads/main",
        "committer Tester <test@example.org> 1700000000 +0000",
        "data 4",
        "init",
    ]
    total_files = 5000
    for idx in range(total_files):
        body = f"line1_{idx}\nNEEDLE_AT_END\n" if idx == total_files - 1 else f"filler line {idx}\n"
        encoded = body.encode("utf-8")
        rel = f"dir_{idx // 100:02d}/file_{idx:04d}.txt"
        stream_lines.append(f"M 100644 inline {rel}")
        stream_lines.append(f"data {len(encoded)}")
        stream_lines.append(body.rstrip("\n"))
    stream_lines.append("")
    payload = ("\n".join(stream_lines) + "\n").encode("utf-8")
    subprocess.run(["git", "-C", str(repo), "fast-import", "--quiet"], input=payload, check=True)
    commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "refs/heads/main"]).decode().strip()

    snap = tmp_path / "mono-snap"
    descriptor = materialize_repo_view(repo, commit, snap)
    assert descriptor["mode"] == "git-objects"
    assert len(dumps(descriptor).encode("utf-8")) < 1024
    assert [p.name for p in snap.iterdir()] == [repo_manifest(descriptor).name]

    scope = freeze_scope(prepared, "1" * 32, tmp_path / "mono.scope.json", repo_view=descriptor)
    with open_scope(scope) as view:
        assert len(view.repo_files) == total_files
        first_page = view.list("repo", max_entries=10)
        assert len(first_page["files"]) == 10 and first_page["next_offset"] == 10
        target_uri = "repo/dir_49/file_4999.txt"
        read_page = view.read(target_uri, start_line=1, end_line=2)
        _assert_fields(read_page, content='line1_4999\nNEEDLE_AT_END\n', sha256=_sha256(b'line1_4999\nNEEDLE_AT_END\n'))
        hits, _, pages = _collect_grep(view, "NEEDLE_AT_END", limit=view.max_response_bytes or 65_536)
        assert pages > 1
        assert len(hits) == 1
        assert hits[0]["uri"] == target_uri
        assert hits[0]["line"] == 2
        assert "NEEDLE_AT_END" in hits[0]["preview"]
        assert isinstance(view._git_store, git_object_store._GitObjectStore)
        store = view._git_store
    assert store._proc_box[0] is None


def test_git_objects_overlay_aware_grep_and_multiline_fallback(prepared, tmp_path):
    repo = checkout(tmp_path / "overlay-repo", {
        "keep.py": b"STALE_TOKEN\nline1\nline2\n", "override.py": b"STALE_TOKEN\nold\n",
    })
    commit = run_git(repo, "rev-parse", "HEAD")
    override_blob = run_git(repo, "hash-object", "-w", "--stdin", data=b"FRESH_OVERLAY_TOKEN\nupdated\n")
    added_blob = run_git(repo, "hash-object", "-w", "--stdin", data=b"FRESH_OVERLAY_TOKEN\nadded\n")

    descriptor = materialize_repo_view(
        repo, commit, tmp_path / "ov-snap",
        overlay={"override.py": override_blob, "added.py": added_blob},
    )
    scope = freeze_scope(prepared, "2" * 32, tmp_path / "ov.scope.json", repo_view=descriptor)
    with open_scope(scope) as view:
        stale_hits = view.grep("STALE_TOKEN")["hits"]
        assert [h["uri"] for h in stale_hits] == ["repo/keep.py"]
        fresh_hits = view.grep("FRESH_OVERLAY_TOKEN")["hits"]
        assert [h["uri"] for h in fresh_hits] == ["repo/added.py", "repo/override.py"]
        multiline_hits = view.grep("line1\nline2")["hits"]
        assert [h["uri"] for h in multiline_hits] == ["repo/keep.py"]
        overridden = view.read("repo/override.py")
        _assert_fields(
            overridden,
            content='FRESH_OVERLAY_TOKEN\nupdated\n',
            sha256=_sha256(b'FRESH_OVERLAY_TOKEN\nupdated\n'),
        )


def test_git_objects_linked_worktree_landlock_and_fail_closed_missing_commit(prepared, tmp_path, monkeypatch):
    main_repo = checkout(tmp_path / "main-repo", {"base.py": b"BASE_LINE\n"})
    wt = tmp_path / "linked-wt"
    run_git(main_repo, "worktree", "add", "-q", wt)
    wt_commit = commit_text(wt, "wt_only.py", "WORKTREE_TOKEN\n", "wt commit")

    descriptor = materialize_repo_view(wt, wt_commit, tmp_path / "wt-snap")
    assert descriptor["mode"] == "git-objects"
    assert "common_dir" in descriptor and descriptor["common_dir"] != descriptor["git_dir"]
    scope = freeze_scope(prepared, "3" * 32, tmp_path / "wt.scope.json", repo_view=descriptor)
    with open_scope(scope) as view:
        assert view.read("repo/wt_only.py")["content"] == "WORKTREE_TOKEN\n"
        assert [h["uri"] for h in view.grep("WORKTREE_TOKEN")["hits"]] == ["repo/wt_only.py"]

    if landlock.probe_landlock().supported:
        monkeypatch.setenv("HOME", str(tmp_path / "account"))
        adapter = AntigravityBackend({"tool": "antigravity-cli", "executable": sys.executable})
        cwd, protocol = tmp_path / "empty-cwd", tmp_path / "proto"
        cwd.mkdir()
        protocol.mkdir()
        agy_scope = freeze_scope(
            prepared, "4" * 32, tmp_path / "wt-agy.scope.json",
            repo_view=descriptor, max_response_bytes=adapter.max_task_mcp_response_bytes(),
        )
        agy_launch = launch_server(agy_scope, protocol / "agy.jsonl")
        inv = Invocation("reviewer", "inspect", cwd, protocol, 10, None, "task-mcp", agy_launch)
        try:
            argv, _ = adapter.command(inv)
            policy = _read_json(argv[argv.index('--policy-json') + 1])
            assert descriptor["git_dir"] not in policy["readonly_paths"]
            assert descriptor["common_dir"] not in policy["readonly_paths"]
            assert str(wt.resolve()) not in policy["readonly_paths"]
            cfg = Path(policy["workspace"]).parent / "home/.gemini/config"
            registry = _read_json(cfg / 'mcp_config.json')["mcpServers"]["ergora_task"]
            sock_path = Path(registry["env"][git_proxy.GIT_STORE_SOCKET_ENV])
            assert sock_path.parent == Path(policy["workspace"]) / "git-proxy"
            assert (sock_path.parent.stat().st_mode & 0o777) == 0o700
            assert (sock_path.stat().st_mode & 0o777) == 0o600
        finally:
            adapter.cleanup_invocation(inv)

    # Prune an unreachable commit and verify fail-closed detection.
    eph_commit = commit_text(wt, "ephemeral.py", "EPHEMERAL\n", "ephemeral")
    eph_desc = materialize_repo_view(wt, eph_commit, tmp_path / "eph-snap")
    eph_scope = freeze_scope(prepared, "5" * 32, tmp_path / "eph.scope.json", repo_view=eph_desc)
    run_git(wt, "reset", "--hard", "-q", wt_commit)
    run_git(main_repo, "reflog", "expire", "--expire=now", "--all")
    run_git(main_repo, "gc", "--prune=now", "-q")
    with raises(ValueError, match="Git commit differs from its pinned inventory"):
        verify_repo_materialization(eph_desc, check_git=True)
    with raises(ValueError, match="Git commit differs from its pinned inventory"):
        open_scope(eph_scope)


@_linux_stdio
def test_git_objects_stdio_audit_receipts_pass_verify_native_and_verify_reads(prepared, mounted_resources, source_task_mcp, tmp_path):
    repo, _ = mounted_resources
    work = Path(repo["repository"])
    commit = commit_text(work, "nav.py", "class First:\n    def run(self):\n        return 1\n", "navigation")
    repo = materialize_repo_view(work, commit, tmp_path / "selected", paths=["nav.py", "notes"])
    assert repo["mode"] == "git-objects"
    run_id = "6" * 32
    scope_path = tmp_path / f"{run_id}.scope.json"
    audit_path = tmp_path / f"{run_id}.mcp-native.jsonl"
    scope = freeze_scope(prepared, run_id, scope_path, repo_view=repo)
    launch_cfg = launch_server(scope, audit_path)

    async def exercise(stderr):
        async with stdio_session(launch_cfg, stderr) as session:
            await session.files(path="repo")
            await session.error("outline", path="repo/app")
            await session.call("outline", path="repo/nav.py")
            assert (await session.read("repo/nav.py", symbol="First.run"))["content"] == "    def run(self):\n        return 1\n"
            await session.read("repo/notes", start_line=1, end_line=1)
            await session.call("grep", literal="match")
            await session.attachments(sources_only=True, paginate=True)

    run_client(exercise, tmp_path / "stderr.txt")
    raw = mcp_audit.read_audit(audit_path)
    receipt = verify_native(audit_path, scope["sha256"])
    assert receipt["ready"] is True
    assert verify_cleanup(raw, scope["sha256"])["state"] == "closed"
    doc = mcp_cleanup.read_scope(scope_path, scope["sha256"])
    events = parse_audit_events(raw, "Git navigation")
    reads = [e for e in events if e.get("read")]
    digests = frozenset(e["operation"]["output_sha256"] for e in reads)
    coverage = verify_reads(doc, raw, delivered_output_digests=digests)
    assert coverage["attachments"] and not any(uri.startswith("repo/") for uri in coverage["attachments"])
    symbol = next(e for e in reads if e["read"]["uri"] == "repo/nav.py")
    remaining = digests - {symbol["operation"]["output_sha256"]}
    report = mcp_audit.summarize_read_coverage(doc, raw, delivered_output_digests=remaining)
    row = report["resources"]["repo/nav.py"]
    assert row["kind"] == "repo_file" and row["native_matched_covered_bytes"] == 0
    assert row["server_issued_covered_bytes"] == symbol["read"]["bytes"]
    assert report["tool_counts"]["outline"] == report["tool_counts"]["grep"] == 1
    with raises(ValueError, match="intact native delivery"):
        verify_reads(doc, raw, delivered_output_digests=remaining)

    def encode(rows):
        return b"".join(_canonical_bytes(e) + b"\n" for e in rows)

    assert verify_reads(doc, encode(e for e in events if not e.get("read")))["attachments"] == {}
    outline = next(e for e in events if e.get("tool") == "outline" and e["success"])
    original = deepcopy(outline)
    outline["operation"]["uri"] = "repo/app"
    outline["operation_sha256"] = _json_digest(outline["operation"])
    with raises(ValueError, match="Outline differs"):
        verify_reads(doc, encode(events))
    outline.update(original)
    symbol["read"]["slice_sha256"] = "0" * 64
    symbol["receipt_sha256"] = _json_digest(symbol["read"])
    with raises(ValueError, match="fixed scope"):
        verify_reads(doc, encode(events))


_requires_task_mcp = pytest.mark.skipif(
    sys.platform != "linux" or importlib.util.find_spec("mcp") is None, reason="Requires Linux Task MCP",
)
_TARGET = b"LITERAL_DIR_HIT\n"
_EXCLUDED = b"EXCLUDED_SECRET\n"
_BASE = b"BASE_FILLER_DATA\n" * 4000
_ALPHA = b"ALPHA_CONTENT\n"
_BETA = b"BETA_CONTENT_LONGER\n"
_COLD = b"FILLER_BIG_DATA\n" * 16_000


@pytest.fixture
def literal_repo(tmp_path):
    repo = checkout(tmp_path / "literal", {
        "sub[1]/target.py": _TARGET, "secret_other.py": _EXCLUDED, "big_base.py": _BASE,
    })
    overlay = run_git(repo, "hash-object", "-w", "--stdin", data=b"TINY_OVERLAY_HIT\n")
    desc = snapshot(tmp_path, repo, paths=["sub[1]", "big_base.py"], overlay={"big_base.py": overlay})
    oids = {name: run_git(repo, "rev-parse", "HEAD:" + name)
            for name in ("sub[1]", "sub[1]/target.py", "secret_other.py", "big_base.py")}
    return desc, oids


@pytest.fixture
def literal_scope(scoped, tmp_path, literal_repo):
    desc, _ = literal_repo
    return frozen_git_scope(scoped, tmp_path, desc)


def test_git_objects_literal_selection_and_overlay_bound_physical_reads(literal_repo, literal_scope):
    desc, _ = literal_repo
    assert mcp_cleanup.verify_git_repo_store_grant(desc) == (Path(desc["git_dir"]), None)
    with open_scope(literal_scope) as view:
        hits = view.grep("LITERAL_DIR_HIT", path="repo/sub[1]")["hits"]
        assert [h["uri"] for h in hits] == ["repo/sub[1]/target.py"]
        assert [h["uri"] for h in view.grep("TINY_OVERLAY_HIT")["hits"]] == ["repo/big_base.py"]
        assert view._git_store is not None and view._git_store.bytes_read < 1024
        assert "repo/secret_other.py" not in view.repo_files


def test_readback_reuses_only_an_exact_git_index_within_one_call(literal_repo, literal_scope, monkeypatch):
    desc, _ = literal_repo
    path = Path(literal_scope["path"])
    scope = mcp_cleanup.read_scope(path, literal_scope["sha256"])
    builds = []
    index_objects = git_object_store._GitObjectStore.index_objects

    def record_build(store, *args, **kwargs):
        builds.append(store.git_dir)
        return index_objects(store, *args, **kwargs)

    monkeypatch.setattr(git_object_store._GitObjectStore, "index_objects", record_build)
    assert verification_cache.current() is None
    with verification_cache.scope():
        mcp_resources.verify_scope_readback(scope, scope_path=path)
        mcp_resources.verify_scope_readback(deepcopy(scope), scope_path=path)
        assert builds == [Path(desc["git_dir"])]
        with verification_cache.scope():
            mcp_resources.verify_scope_readback(scope, scope_path=path)
        assert len(builds) == 2
        with closing(git_object_store._GitObjectStore(Path(desc["git_dir"]))) as store:
            index = repo_views.verified_git_index(desc, store)
            assert set(index) == {"sub[1]/target.py", "big_base.py"}
            assert len(builds) == 2
            for change, reason in (({"tree_sha": "f" * 40}, "reserved Git objects"),
                                   ({"inventory_sha256": "a" * 64}, "inventory differs"),
                                   ({"paths": ["big_base.py"]}, "inventory differs"),
                                   ({"overlay": {}}, "overlay differs")):
                with raises(ValueError, match=reason):
                    repo_views.verified_git_index({**desc, **change}, store)
        # A cached tree cannot authenticate a different materialization or bypass the live manifest.
        manifest = repo_manifest(desc)
        _flip_first_byte(manifest)
        with raises(ValueError, match="materialization record differs"):
            mcp_resources.verify_scope_readback(scope, scope_path=path)
    assert verification_cache.current() is None


def test_git_line_index_is_packed_and_bounded_during_construction(literal_scope):
    with open_scope(literal_scope) as view:
        resource = view.contents["repo/sub[1]/target.py"]
        assert isinstance(resource, mcp_resources._GitBlobResource)
        assert resource.line_index.line_offsets.typecode == "I"
    with raises(ValueError, match="memory bound"):
        git_blobs._build_line_index(65_536 * 4, lambda s, e: b"a\n" * ((e - s) // 2), max_entries=2)


@mark.parametrize(("read_changes", "operation_changes"), [
    pytest.param({"slice_sha256": "f" * 64}, {}, id="slice-digest"),
    pytest.param({}, {"offset": 1}, id="operation-offset"),
    pytest.param({"uri": "repo/does_not_exist.py"}, {"uri": "repo/does_not_exist.py"}, id="missing-file"),
    pytest.param({"sha256": "a" * 64}, {}, id="file-digest"),
])
def test_git_read_audit_rejects_resigned_forgeries(literal_scope, read_changes, operation_changes):
    scope = mcp_cleanup.read_scope(Path(literal_scope["path"]), literal_scope["sha256"])
    read = {
        "uri": "repo/sub[1]/target.py", "kind": "repo_file", "size": len(_TARGET), "offset": 0, "bytes": 7,
        "sha256": _sha256(_TARGET), "slice_sha256": _sha256(_TARGET[:7]),
    }
    operation = {
        "attempt": "8" * 32, "commit": scope["repo_view"]["commit"], "tool": "read", "success": True,
        "uri": read["uri"], "offset": 0, "arguments_sha256": "0" * 64, "output_sha256": "0" * 64,
    }

    def scoped_reads(receipt, op):
        event = {
            "method": "tools/call", "tool": "read", "success": True, "scope_sha256": literal_scope["sha256"],
            "operation": op, "read": receipt, "receipt_sha256": _json_digest(receipt),
        }
        return list(mcp_audit._scoped_reads(scope, [event]))

    assert scoped_reads(read, operation) == [("repo/sub[1]/target.py", None, "0" * 64, len(_TARGET[:7]))]
    with raises(ValueError, match="fixed scope"):
        scoped_reads({**read, **read_changes}, {**operation, **operation_changes})


def _loose_object(desc, oid):
    return Path(desc["git_dir"]) / "objects" / oid[:2] / oid[2:]


def test_git_objects_reject_corrupt_tree_then_same_size_blob_then_pruned_member(literal_repo, literal_scope):
    desc, oids = literal_repo
    target_oid = oids["sub[1]/target.py"]
    tree = _loose_object(desc, oids["sub[1]"])
    original = tree.read_bytes()
    raw = zlib.decompress(original)
    swapped = raw.replace(bytes.fromhex(target_oid), bytes.fromhex(oids["secret_other.py"]))
    assert swapped != raw
    tree.chmod(0o644)
    tree.write_bytes(zlib.compress(swapped))
    with raises(ValueError, match="object ID"):
        open_scope(literal_scope)
    path = Path(literal_scope["path"])
    with raises(ValueError, match="object ID"):
        mcp_resources.verify_scope_readback(mcp_cleanup.read_scope(path, literal_scope["sha256"]), scope_path=path)
    tree.write_bytes(original)
    tree.chmod(0o444)

    blob = _loose_object(desc, target_oid)
    original = blob.read_bytes()
    forged = b"XXXXXXX_DIR_HIT\n"
    assert len(forged) == len(_TARGET)
    blob.chmod(0o644)
    blob.write_bytes(zlib.compress(f"blob {len(forged)}\0".encode() + forged))
    with open_scope(literal_scope) as view, raises(ValueError, match="object ID"):
        view.read("repo/sub[1]/target.py")
    with open_scope(literal_scope) as view, raises(ValueError, match="object ID"):
        view.grep("LITERAL_DIR_HIT", path="repo/sub[1]")
    blob.write_bytes(original)
    blob.unlink()
    with raises(ValueError, match="authorized|authorization"):
        verify_repo_materialization(desc, check_git=True)


@pytest.fixture
def budget_repo(tmp_path):
    return checkout(tmp_path / "budget", {
        "01_cold_big.txt": _COLD, "02_small_target.txt": b"LATER_FILE_HIT\n",
        "src/keep.py": b"SELECTED_KEEP\n", "weird\\sibling.txt": b"UNSELECTED\n",
    })


@pytest.fixture
def budget_desc(budget_repo, tmp_path):
    return snapshot(tmp_path, budget_repo, paths=["01_cold_big.txt", "02_small_target.txt"])


def _tree(repo, *entries):
    return run_git(repo, "mktree", data="".join(f"{mode} {oid}\t{name}\n" for mode, oid, name in entries).encode())


def test_git_selection_only_rejects_invalid_components_inside_grant(scoped, tmp_path, budget_repo):
    desc = snapshot(tmp_path, budget_repo, paths=["src"])
    with open_scope(frozen_git_scope(scoped, tmp_path, desc)) as view:
        assert list(view.repo_files) == ["repo/src/keep.py"]
    oid = run_git(budget_repo, "rev-parse", "HEAD:src/keep.py")
    src = _tree(budget_repo, ("100644 blob", oid, "keep.py"), ("100644 blob", oid, "bad\\inside.py"))
    root = _tree(budget_repo, ("040000 tree", src, "src"))
    commit = run_git(budget_repo, "commit-tree", root, "-m", "bad inside selected dir")
    with raises(ValueError, match="Invalid Git tree entry path component"):
        materialize_repo_view(budget_repo, commit, tmp_path / "bad", paths=["src"])


def test_git_grep_skips_oversized_cold_blob_without_fetching(scoped, tmp_path, budget_desc):
    with open_scope(frozen_git_scope(scoped, tmp_path, budget_desc)) as view:
        page = view.grep("LATER_FILE_HIT", max_scan_bytes=65_536)
        assert page["next_cursor"] is None
        assert [h["uri"] for h in page["hits"]] == ["repo/02_small_target.txt"]
        assert page["skipped_files"] == [
            {"uri": "repo/01_cold_big.txt", "size": len(_COLD), "reason": "exceeds_max_scan_bytes"}
        ]
        assert view._git_store is not None and view._git_store.bytes_read < 4096


def test_concurrent_git_index_builds_charge_cache_once(scoped, tmp_path, budget_desc, monkeypatch):
    barrier = threading.Barrier(2)
    build = git_blobs._build_line_index
    calls = []

    def synchronized_build(*args, **kwargs):
        calls.append(threading.get_ident())
        barrier.wait(timeout=5)
        return build(*args, **kwargs)

    with open_scope(frozen_git_scope(scoped, tmp_path, budget_desc)) as view:
        store = view._git_store
        assert store is not None
        entry = view.repo_files["repo/02_small_target.txt"]
        oid, size = entry["git_object"], entry["size"]
        monkeypatch.setattr(git_blobs, "_build_line_index", synchronized_build)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(store.read_blob_line_index, oid, size) for _ in range(2)]
            indexes = [f.result(timeout=5) for f in futures]
        assert len(calls) == len(set(calls)) == 2
        assert all(idx.total_lines == 1 for idx in indexes)
        cached = store._cache[oid]
        assert cached.line_index is not None
        assert cached.weight == size + 256 + 128 + memoryview(cached.line_index.line_offsets).nbytes
        assert store._cache_bytes == sum(row.weight for row in store._cache.values())


@pytest.fixture
def tail_files():
    return {
        "01_a.txt": b"A" * 99_980 + b"\nTAIL_MARKER_A\n",
        "02_b.txt": b"B" * 99_980 + b"\nTAIL_MARKER_B\n",
        **{f"03_skip_{idx:02d}_" + "x" * 58 + ".txt": b"S" * 70_000 for idx in range(29)},
        "04_hit.txt": b"EXACT_ONCE_HIT " + b"Z" * 500 + b"\n",
    }


def test_git_grep_near_eof_charges_entire_cold_blob(scoped, tmp_path, tail_files):
    repo = checkout(tmp_path / "tail", tail_files)
    desc = snapshot(tmp_path, repo, paths=["01_a.txt", "02_b.txt"])
    with open_scope(frozen_git_scope(scoped, tmp_path, desc)) as view:
        first = view.grep("TAIL_MARKER", cursor=len(tail_files["01_a.txt"]) - 30, max_scan_bytes=120_000)
        assert [h["uri"] for h in first["hits"]] == ["repo/01_a.txt"]
        assert first["next_cursor"] is not None
        assert view._git_store is not None and view._git_store.bytes_read <= 120_000
        second = view.grep("TAIL_MARKER", cursor=first["next_cursor"], max_scan_bytes=120_000)
        assert [h["uri"] for h in second["hits"]] == ["repo/02_b.txt"]
        assert second["next_cursor"] is None


def test_git_grep_defers_first_hit_when_skip_records_fill_page(scoped, tmp_path, tail_files):
    repo = checkout(tmp_path / "tail", tail_files)
    paths = [name for name in tail_files if name.startswith(("03_", "04_"))]
    desc = snapshot(tmp_path, repo, paths=paths)
    scope = frozen_git_scope(scoped, tmp_path, desc, max_response_bytes=4096)
    with open_scope(scope) as view:
        first = view.grep("EXACT_ONCE_HIT", cursor=0, max_scan_bytes=65_536)
        assert _wire_size(first) <= 4096 and first["hits"] == []
        assert len(first["skipped_files"]) == 29
        assert first["next_cursor"] == 29 * 70_000
        second = view.grep("EXACT_ONCE_HIT", cursor=first["next_cursor"], max_scan_bytes=65_536)
        assert _wire_size(second) <= 4096
        assert [h["uri"] for h in second["hits"]] == ["repo/04_hit.txt"]
        assert second.get("skipped_files") is None and second["next_cursor"] is None


@_requires_task_mcp
def test_git_objects_oversize_falls_back_to_sealed_files(budget_repo, tmp_path, monkeypatch):
    monkeypatch.setattr(git_blobs, "_GIT_LRU_SINGLE_MAX", 4096)
    commit = run_git(budget_repo, "rev-parse", "HEAD")
    paths = ["01_cold_big.txt"]
    with raises(git_blobs._OversizedGitBlobError):
        repo_views._build_git_object_record(budget_repo.resolve(), commit, tmp_path / "direct", {"paths": paths})
    desc = snapshot(tmp_path, budget_repo, paths=paths)
    assert desc.get("mode") != "git-objects" and "01_cold_big.txt" in desc["files"]


@_requires_task_mcp
def test_git_pending_directory_prefixes_count_towards_inventory_limit(tmp_path, monkeypatch):
    repo = checkout(tmp_path / "wide", {"p" * 40 + f"_{i}/f.txt": b"ok\n" for i in range(6)})
    monkeypatch.setattr(git_object_store, "_GIT_MAX_PATH_BYTES", 100)
    with raises(ValueError, match="bounded inventory"):
        snapshot(tmp_path, repo)


@pytest.fixture
def inventory_repo(tmp_path):
    return checkout(tmp_path / "inventory", {"a.txt": _ALPHA, "b.txt": _BETA, "sub/nested.txt": b"NESTED_HIT\n"})


@pytest.fixture
def inventory(tmp_path, inventory_repo):
    desc = snapshot(tmp_path, inventory_repo)
    assert "inventory_sha256" in desc
    return desc, run_git(inventory_repo, "rev-parse", "HEAD:a.txt"), run_git(inventory_repo, "rev-parse", "HEAD:b.txt")


@_requires_task_mcp
@mark.parametrize(("name", "second_mode", "paths"), [
    ("dup.txt", "100644 blob", None),
    ("clash", "040000 tree", ["clash/child.txt"]),
    ("link_clash", "120000 blob", None),
])
def test_git_rejects_duplicate_tree_entries(tmp_path, inventory_repo, name, second_mode, paths):
    a_oid = run_git(inventory_repo, "rev-parse", "HEAD:a.txt")
    b_oid = run_git(inventory_repo, "rev-parse", "HEAD:b.txt")
    if second_mode == "040000 tree":
        b_oid = _tree(inventory_repo, ("100644 blob", a_oid, "child.txt"))
    root = _tree(inventory_repo, ("100644 blob", a_oid, name), (second_mode, b_oid, name))
    commit = run_git(inventory_repo, "commit-tree", root, "-m", "duplicate")
    with raises(ValueError, match="Duplicate or conflicting Git tree entry"):
        materialize_repo_view(inventory_repo, commit, tmp_path / "snapshot", paths=paths)


@_requires_task_mcp
@mark.parametrize(("path", "source"), [("sub", "a.txt"), ("a.txt/child.txt", "b.txt")])
def test_git_rejects_overlay_file_directory_collisions(tmp_path, inventory_repo, path, source):
    oid = run_git(inventory_repo, "rev-parse", "HEAD:" + source)
    with raises(ValueError, match="collision between file and directory"):
        snapshot(tmp_path, inventory_repo, overlay={path: oid})


@_requires_task_mcp
def test_git_inventory_verification_streams_past_sealed_file_limit(inventory, monkeypatch):
    desc, _, _ = inventory
    monkeypatch.setattr(repo_views, "MAX_REPO_BYTES", 10)
    verify_repo_materialization(desc, check_git=True, verify_blobs=True)


@_requires_task_mcp
def test_git_inventory_verification_spans_multiple_pipe_chunks(tmp_path):
    repo = checkout(tmp_path / "stream", {"large.bin": b"ABCD1234" * 20_000})
    verify_repo_materialization(snapshot(tmp_path, repo), check_git=True, verify_blobs=True)


def test_git_grep_preview_survives_cache_eviction_without_refetch(scoped, tmp_path, inventory, monkeypatch):
    desc, _, _ = inventory
    with open_scope(frozen_git_scope(scoped, tmp_path, desc)) as view:
        store = view._git_store
        assert store is not None
        preview = mcp_search._grep_preview_parts

        def evicting_preview(*args):
            with store._lock:
                store._cache.clear()
                store._cache_bytes = 0
            return preview(*args)

        monkeypatch.setattr(mcp_search, "_grep_preview_parts", evicting_preview)
        page = view.grep("ALPHA_CONTENT", path="repo/a.txt", max_scan_bytes=65_536)
        assert [h["uri"] for h in page["hits"]] == ["repo/a.txt"]
        assert store.bytes_read == len(_ALPHA)


@pytest.fixture
def bare_store(tmp_path):
    store = tmp_path / "bare"
    run_git(tmp_path, "--git-dir", store, "init", "--bare", "-q")
    return store.resolve()


@_requires_task_mcp
def test_git_store_cannot_contain_its_live_checkout(tmp_path, bare_store):
    checkout = bare_store / "checkout"
    checkout.mkdir()
    run_git(bare_store, "config", "core.bare", "false")
    run_git(bare_store, "config", "core.worktree", checkout)
    (checkout / ".git").write_text(f"gitdir: {bare_store}\n")
    (checkout / "secret.txt").write_bytes(b"LIVE_SECRET\n")
    run_git(checkout, "add", "secret.txt")
    run_git(checkout, "commit", "-qm", "init")
    with raises(ValueError, match="live working tree"):
        snapshot(tmp_path, checkout)
    with raises(ValueError, match="live working tree"):
        mcp_cleanup.verify_git_store_isolation(bare_store, None, worktree=checkout)


@_requires_task_mcp
@mark.parametrize(("relative", "contents", "error"), [
    ("worktrees/nested/gitdir", "../../nested-checkout/.git\n", "live working tree"),
    ("worktrees/broken", None, "missing its gitdir pointer"),
    ("config", "[broken\n", "core.worktree"),
])
def test_git_store_rejects_unsafe_worktree_metadata(bare_store, relative, contents, error):
    path = bare_store / relative
    if contents is None:
        path.mkdir(parents=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    with raises(ValueError, match=error):
        mcp_cleanup.verify_git_store_isolation(bare_store, None)


@_requires_task_mcp
def test_git_store_bounds_linked_worktree_count(tmp_path, bare_store):
    for i in range(1025):
        admin = bare_store / "worktrees" / f"w{i}"
        admin.mkdir(parents=True)
        (admin / "gitdir").write_text(f"{tmp_path / f'ext-wt-{i}' / '.git'}\n")
    with raises(ValueError, match="bounded"):
        mcp_cleanup.verify_git_store_isolation(bare_store, None)


@_requires_task_mcp
def test_git_worktree_discovery_bounds_config_output(tmp_path, monkeypatch):
    run_git(tmp_path, "init", "-q")
    # A real 64 KiB worktree path fails chdir before Git can return the config value.
    run_git(tmp_path, "config", "core.worktree", tmp_path)
    monkeypatch.setattr(mcp_cleanup, "_MAX_GIT_CONFIG_STDOUT_BYTES", 8)
    store = (tmp_path / ".git").resolve()
    with raises(ValueError, match="bounded limit"):
        mcp_cleanup._git_recorded_worktrees(store, store)


@_requires_task_mcp
def test_bare_git_repository_verifies_without_checkout(tmp_path, inventory_repo):
    bare = tmp_path / "bare.git"
    run_git(tmp_path, "clone", "-q", "--bare", inventory_repo, bare)
    desc = materialize_repo_view(bare, run_git(inventory_repo, "rev-parse", "HEAD"), tmp_path / "snap")
    verify_repo_materialization(desc, check_git=True, verify_blobs=True)


def _reject_landlock_grant(scoped, tmp_path, monkeypatch, desc, grant):
    monkeypatch.setenv("HOME", str(tmp_path / "account"))
    cwd, protocol = tmp_path / "cwd", tmp_path / "protocol"
    runtime, home = tmp_path / "runtime", tmp_path / "home"
    for path in (cwd, protocol, runtime / "tmp", home / ".gemini/config", home / ".gemini/antigravity-cli"):
        path.mkdir(parents=True)
    scope = frozen_git_scope(scoped, tmp_path, desc, max_response_bytes=9_216)
    launch = launch_server(scope, protocol / "audit.jsonl")
    invocation = Invocation("reviewer", "inspect", cwd, protocol, 10, None, "task-mcp", launch)
    with ExitStack() as rollback, raises(ValueError, match="overlaps raw Git metadata"):
        antigravity._task_mcp_landlock(invocation, runtime, home, [grant], rollback)


@pytest.fixture
def landlock_grant(scoped, tmp_path, monkeypatch):
    if not landlock.probe_landlock().supported:
        pytest.skip("Requires Landlock")
    return lambda desc, grant: _reject_landlock_grant(scoped, tmp_path, monkeypatch, desc, grant)


def test_landlock_rejects_parent_of_selected_repository(landlock_grant, tmp_path, budget_repo):
    landlock_grant(snapshot(tmp_path, budget_repo, paths=["src"]), budget_repo.parent)


def test_landlock_protects_raw_store_after_sealed_fallback(landlock_grant, tmp_path, monkeypatch):
    repo = checkout(tmp_path / "fallback", {"small.txt": b"hi\n"})
    with monkeypatch.context() as patch:
        patch.setattr(git_blobs, "_GIT_LRU_SINGLE_MAX", 1)
        desc = snapshot(tmp_path, repo)
    assert "files" in desc
    landlock_grant(desc, repo / ".git")


def test_landlock_protects_separate_checkout_with_uncommitted_files(landlock_grant, tmp_path):
    repo = checkout(tmp_path / "holder/work", {"ok.txt": b"OK\n"}, git_dir=tmp_path / "store")
    (repo / "uncommitted.txt").write_bytes(b"SECRET\n")
    landlock_grant(snapshot(tmp_path, repo), repo.parent)


def test_landlock_rejects_trailing_space_grant_alias(landlock_grant, tmp_path):
    repo = checkout(tmp_path / "parent/src", {"ok.txt": b"SPACE_OK\n"})
    decoy = repo.with_name("src ")
    decoy.mkdir()
    landlock_grant(snapshot(tmp_path, repo), decoy)


def _redirect(path, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    path.rename(target)
    path.symlink_to(target)
    return target


def test_landlock_protects_symlinked_object_store(landlock_grant, tmp_path):
    repo = checkout(tmp_path / "symlink", {"a.txt": b"SYM_OBJ\n"})
    objects = _redirect(repo / ".git/objects", tmp_path / "outside/objects")
    desc = snapshot(tmp_path, repo)
    assert objects.resolve() in mcp_cleanup.resolve_git_physical_store_dirs(Path(desc["git_dir"]), None)
    landlock_grant(desc, objects.parent)


def test_landlock_protects_shared_clone_alternates(landlock_grant, tmp_path):
    base = checkout(tmp_path / "source", {"base.txt": b"ALT_BASE\n"})
    clone = tmp_path / "holder/clone"
    clone.parent.mkdir()
    run_git(tmp_path, "clone", "-q", "--shared", base, clone)
    desc = snapshot(tmp_path, clone)
    assert (base / ".git/objects").resolve() in mcp_cleanup.resolve_git_physical_store_dirs(Path(desc["git_dir"]), None)
    landlock_grant(desc, base / ".git")


@mark.parametrize("grant", ["pack", "fanout"])
def test_git_store_tracks_both_redirected_pack_and_loose_fanout(scoped, tmp_path, monkeypatch, grant):
    repo = checkout(tmp_path / "redirect", {"x.txt": b"LOOSE_FANOUT_DATA\n"})
    objects = repo / ".git/objects"
    loose = next(path for path in objects.iterdir() if len(path.name) == 2 and path.is_dir())
    pack = _redirect(objects / "pack", tmp_path / "pack/pack")
    fanout = _redirect(loose, tmp_path / "fanout" / loose.name)
    desc = snapshot(tmp_path, repo)
    dirs = mcp_cleanup.resolve_git_physical_store_dirs(Path(desc["git_dir"]), None)
    assert {pack.resolve(), fanout.resolve()} <= set(dirs)
    if landlock.probe_landlock().supported:
        _reject_landlock_grant(scoped, tmp_path, monkeypatch, desc, tmp_path / grant)


def test_git_store_protects_symlinked_config_parent(scoped, tmp_path, monkeypatch):
    repo = checkout(tmp_path / "meta", {"m.txt": b"META_OK\n"})
    config = _redirect(repo / ".git/config", tmp_path / "external/config")
    desc = snapshot(tmp_path, repo)
    assert config.parent.resolve() in mcp_cleanup.resolve_git_physical_store_dirs(Path(desc["git_dir"]), None)
    if landlock.probe_landlock().supported:
        _reject_landlock_grant(scoped, tmp_path, monkeypatch, desc, config.parent)


@_requires_task_mcp
def test_git_shared_common_dir_reads_alternates_once(inventory_repo, monkeypatch):
    calls = []
    store = (inventory_repo / ".git").resolve()
    alternates = store / "objects/info/alternates"
    alternates.write_bytes(b"")
    read = mcp_cleanup.read_regular_bytes

    def count(path, **kwargs):
        if path == alternates:
            calls.append(path.parent.parent)
        return read(path, **kwargs)

    monkeypatch.setattr(mcp_cleanup, "read_regular_bytes", count)
    mcp_cleanup.resolve_git_physical_store_dirs(store, store)
    assert calls == [store / "objects"]


@_requires_task_mcp
def test_git_rejects_quoted_alternates(bare_store, tmp_path):
    (bare_store / "objects/info/alternates").write_text(f'"{tmp_path / "quoted"}"\n')
    with raises(ValueError, match="Unsupported quoted"):
        mcp_cleanup.resolve_git_physical_store_dirs(bare_store, None)


@_requires_task_mcp
def test_git_follows_alternates_already_seen_as_loose_symlinks(tmp_path):
    run_git(tmp_path, "init", "-q")
    store = (tmp_path / ".git").resolve()
    objects = store / "objects"
    loose, first, second = tmp_path / "loose", tmp_path / "first", tmp_path / "second"
    for path in (loose, first / "info", second, objects / "ab"):
        path.mkdir(parents=True)
    (loose / "obj").write_bytes(b"x")
    (objects / "ab" / ("c" * 38)).symlink_to(loose / "obj")
    (objects / "cd").symlink_to(first)
    (objects / "info/alternates").write_text(f"{first}\n")
    (first / "info/alternates").write_text(f"{second}\n")
    assert {p.resolve() for p in (loose, first, second)} <= set(mcp_cleanup.resolve_git_physical_store_dirs(store, store))


@pytest.fixture
def redirected_worktree(tmp_path):
    repo = checkout(tmp_path / "main", {"n.txt": b"NESTED_OK\n"})
    wt = tmp_path / "linked"
    run_git(repo, "worktree", "add", "-q", "--detach", wt)
    store = repo / ".git"
    refs = _redirect(store / "refs", tmp_path / "refs")
    admin = next((store / "worktrees").iterdir())
    index = _redirect(admin / "index", tmp_path / "external-index/index")
    marker, graph = tmp_path / "leaf/marker", tmp_path / "external-info/commit-graph"
    for file, content, link in (
        (marker, b"leaf\n", refs / "nested-link"),
        (graph, b"CGPH", store / "objects/info/commit-graph"),
    ):
        file.parent.mkdir()
        file.write_bytes(content)
        link.symlink_to(file)
    dirs = mcp_cleanup.resolve_git_physical_store_dirs(store, None)
    assert {p.resolve() for p in (refs, marker.parent, graph.parent, index.parent)} <= set(dirs)

    midx = tmp_path / "external-midx/midx.idx"
    midx.parent.mkdir()
    midx.write_bytes(b"MIDX")
    pack = store / "objects/pack/multi-pack-index.d"
    pack.mkdir()
    (pack / "redir.idx").symlink_to(midx)
    assert midx.parent.resolve() in mcp_cleanup.resolve_git_physical_store_dirs(store, None)
    return repo, wt


@_requires_task_mcp
def test_linked_worktree_isolation_protects_main_and_redirected_metadata(redirected_worktree, tmp_path):
    repo, wt = redirected_worktree
    dirs = mcp_cleanup.resolve_repo_isolation_dirs(snapshot(tmp_path, wt))
    assert {repo.resolve(), wt.resolve()} <= set(dirs)


@_requires_task_mcp
def test_git_empty_selection_still_authenticates_root_tree(redirected_worktree, tmp_path):
    repo, wt = redirected_worktree
    commit = run_git(wt, "rev-parse", "HEAD")
    desc = materialize_repo_view(repo, commit, tmp_path / "empty", paths=[])
    corrupt = "0" * len(desc["tree_sha"])
    with (
        closing(git_object_store._GitObjectStore(Path(desc["git_dir"]))) as store,
        raises(ValueError, match="differs from its reserved Git objects"),
    ):
        store.index_objects(commit, [], {}, corrupt)
    with closing(git_object_store._GitObjectStore(Path(desc["git_dir"]))) as store, store._lock, raises(ValueError, match="Git tree differs from its pinned inventory"):
        store._walk_verified_tree(corrupt, None, [])


@_requires_task_mcp
def test_sealed_isolation_protects_checkout_root_and_requires_live_source(tmp_path, inventory_repo):
    dirs = mcp_cleanup.resolve_repo_isolation_dirs({"mode": "sealed-files", "repository": str(inventory_repo / "sub")})
    assert inventory_repo.resolve() in dirs
    with raises(ValueError, match="unavailable for Landlock isolation"):
        mcp_cleanup.resolve_repo_isolation_dirs({"repository": str(tmp_path / "deleted-source-repo"), "files": {}})


@pytest.fixture
def protected_checkout(tmp_path):
    repo = tmp_path / "protected"
    (repo / "src").mkdir(parents=True)
    (repo / "src/secret.txt").write_bytes(b"HARDLINK_SECRET\n")
    return repo.resolve()


@_requires_task_mcp
@mark.parametrize("grant", ["direct", "nested", "grant\u2028alias", "grant\ralias", "submount"])
def test_landlock_rejects_bind_mount_aliases(protected_checkout, tmp_path, monkeypatch, grant):
    source = protected_checkout / "src"
    mounts = [tmp_path / name for name in ("direct", "nested/peek", "grant\u2028alias", "grant\ralias")]
    submount = tmp_path / "submount"
    for directory in [*mounts, submount]:
        directory.mkdir(parents=True)
    records = [
        "1 0 0:99 / / rw - ext4 /dev/vda1 rw",
        *(f"{i} 1 0:99 {source} {target.resolve()} rw - ext4 /dev/vda1 rw" for i, target in enumerate(mounts, 2)),
        f"6 1 0:88 /sub {source} rw - ext4 /dev/vdb1 rw",
        f"7 1 0:88 /sub {submount.resolve()} rw - ext4 /dev/vdb1 rw",
    ]
    parsed = antigravity._parse_mountinfo_entries(os.fsencode("\n".join(records)))
    monkeypatch.setattr(antigravity, "_read_mountinfo", lambda: parsed)
    with raises(ValueError, match="overlaps raw Git metadata"):
        antigravity._check_landlock_excludes_git_store((protected_checkout,), [tmp_path / grant])


@_requires_task_mcp
def test_landlock_checks_hard_links_and_keeps_user_prefix_in_scope(protected_checkout, tmp_path):
    grant = tmp_path / "hardlink-grant"
    grant.mkdir()
    os.link(protected_checkout / "src/secret.txt", grant / "linked_secret.txt")
    with raises(ValueError, match="hard link"):
        antigravity._check_landlock_excludes_git_store((protected_checkout,), [grant])
    roots = (protected_checkout / "src", protected_checkout, protected_checkout / ".git")
    assert antigravity._minimal_non_overlapping_roots(roots) == [protected_checkout]
    if os.geteuid() != 0 and os.access(sys.prefix, os.W_OK):
        assert Path(sys.prefix).resolve() not in antigravity._root_owned_os_roots()


@_requires_task_mcp
def test_separate_dotgit_parent_cannot_impersonate_main_checkout(tmp_path):
    parent = tmp_path / "holder"
    parent.mkdir()
    repo = checkout(tmp_path / "real", {"f.txt": b"REAL_MAIN\n", "sub/nested.txt": b"REAL_NESTED\n"},
                     git_dir=parent / ".git")
    linked = tmp_path / "linked"
    run_git(repo, "worktree", "add", "-q", linked, "-b", "lk")
    os.link(repo / "f.txt", parent / "f.txt")
    (parent / "sub").symlink_to(repo / "sub")
    with raises(ValueError, match="Cannot locate main checkout"):
        snapshot(tmp_path, linked)


@_requires_task_mcp
def test_git_index_device_drift_preserves_main_checkout_protection(tmp_path):
    main = checkout(tmp_path / "main", {"f.txt": b"DRIFT_OK\n"})
    linked = tmp_path / "linked"
    run_git(main, "worktree", "add", "-q", linked, "-b", "lk")
    index = main / ".git/index"
    raw = bytearray(index.read_bytes())
    # The device field follows the index header and the first entry's ctime and mtime.
    device = struct.unpack_from(">I", raw, 12 + 16)[0]
    struct.pack_into(">I", raw, 12 + 16, device ^ 0x1F)
    index.write_bytes(raw)
    assert main.resolve() in mcp_cleanup.resolve_repo_isolation_dirs(snapshot(tmp_path, linked))


@_requires_task_mcp
@mark.parametrize("path", [b"../escape/f.txt", b"/abs/f.txt"])
def test_git_index_paths_cannot_escape(path):
    assert mcp_cleanup._safe_index_rel_parts(path) is None


@_requires_task_mcp
@mark.skipif(not hasattr(os, "mkfifo"), reason="Requires POSIX FIFOs")
def test_git_fifo_index_does_not_block_checkout_discovery(tmp_path):
    index = tmp_path / "index"
    os.mkfifo(index)
    assert mcp_cleanup._iter_index_stat_entries(index, 20) == []


@_requires_task_mcp
def test_separate_store_requires_authoritative_worktree_preserving_trailing_spaces(tmp_path):
    store = tmp_path / "nonbare-store "
    main = checkout(tmp_path / "nonbare-main ", {"f.txt": b"SEP_MAIN\n"}, git_dir=store)
    linked = tmp_path / "linked"
    run_git(main, "worktree", "add", "-q", linked, "-b", "linked")
    with raises(ValueError, match="Cannot locate main checkout"):
        snapshot(tmp_path, linked)
    with raises(ValueError, match="Cannot locate main checkout"):
        mcp_cleanup.resolve_repo_isolation_dirs({"mode": "sealed-files", "repository": str(store)})
    run_git(tmp_path, "--git-dir", store, "config", "core.worktree", main)
    desc = snapshot(tmp_path, linked)
    assert {main.resolve(), store.resolve()} <= set(mcp_cleanup.resolve_repo_isolation_dirs(desc))
    run_git(tmp_path, "--git-dir", store, "config", "--unset", "core.worktree")
    with raises(ValueError, match="Cannot locate main checkout"):
        mcp_cleanup.resolve_repo_isolation_dirs(desc)


@pytest.fixture
def proxy_path(tmp_path):
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return directory / "proxy.sock"


def _proxy_client(path, token, desc):
    return git_proxy._RemoteGitObjectStore(path, token=token, materialization_sha256=desc["materialization_sha256"])


def _proxy_inventory(client, desc):
    return client.index_objects(desc["commit"], desc["paths"], desc.get("overlay", {}), desc["tree_sha"])


@_requires_task_mcp
def test_git_proxy_refuses_existing_paths_and_shared_directories(literal_repo, proxy_path):
    desc, _ = literal_repo
    proxy_path.write_bytes(b"keep-me")
    with raises(ValueError, match="already exists"):
        git_proxy.GitObjectProxyServer(desc, proxy_path)
    assert proxy_path.read_bytes() == b"keep-me"
    proxy_path.parent.chmod(0o770)
    with raises(ValueError, match="private and owned"):
        git_proxy.GitObjectProxyServer(desc, proxy_path.with_name("new.sock"))


@_requires_task_mcp
def test_git_proxy_binds_granted_objects_and_descriptor(literal_repo, proxy_path):
    desc, oids = literal_repo
    target = oids["sub[1]/target.py"]
    with closing(git_proxy.GitObjectProxyServer(desc, proxy_path)) as proxy:
        client = _proxy_client(proxy_path, proxy.token, desc)
        objects = _proxy_inventory(client, desc)
        assert "sub[1]/target.py" in objects and "secret_other.py" not in objects
        assert client.read_blob_bytes(target, len(_TARGET)) == _TARGET
        for path, body in (("secret_other.py", _EXCLUDED), ("big_base.py", _BASE)):
            with raises(ValueError, match="ungranted blob"):
                client.read_blob_bytes(oids[path], len(body))
        for token, binding in (("0" * 64, desc), (proxy.token, {"materialization_sha256": "f" * 64})):
            with raises(ValueError, match="mutual authentication"):
                _proxy_inventory(_proxy_client(proxy_path, token, binding), desc)
        with raises(ValueError, match="descriptor mismatch"):
            client.index_objects(desc["commit"], None, {}, desc["tree_sha"])
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw:
            git_proxy._connect_unix_socket(raw, proxy_path)
            request = {
                "op": "inventory", "materialization_sha256": desc["materialization_sha256"],
                "nonce": "a" * 32, "mac": "é" * 64,
            }
            raw.sendall(dumps(request, ensure_ascii=False).encode() + b"\n")
            assert loads(raw.recv(4096)) == {"ok": False, "error": "unauthorized"}
        client.close()
        with raises(ValueError, match="closed"):
            client.read_blob_bytes(target, len(_TARGET))


@_requires_task_mcp
def test_git_proxy_close_drains_accepted_partial_request(literal_repo, proxy_path):
    desc, oids = literal_repo
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as idle:
        proxy = git_proxy.GitObjectProxyServer(desc, proxy_path)
        try:
            git_proxy._connect_unix_socket(idle, proxy_path)
            idle.sendall(b'{"op":')
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with proxy._clients_lock:
                    if proxy._active_conns:
                        break
                time.sleep(0.01)
            with proxy._clients_lock:
                assert proxy._active_conns
        finally:
            start = time.monotonic()
            proxy.close()
        assert time.monotonic() - start < 1.5
        with raises(ValueError, match="closed"):
            proxy._store.read_blob_bytes(oids["sub[1]/target.py"], len(_TARGET))


@_requires_task_mcp
def test_git_proxy_pages_large_unicode_selection_by_escaped_wire_size(proxy_path, tmp_path, monkeypatch):
    files = {f"dir_{i:03d}_" + "a" * 52 + f"/文件_{i:03d}_αβγ.txt": f"row-{i}\n".encode() for i in range(260)}
    paths = list(files)
    assert len(dumps(paths).encode()) > 16_384
    repo = checkout(tmp_path / "many", files)
    desc = snapshot(tmp_path, repo, paths=paths)
    monkeypatch.setattr(git_proxy, "_PROXY_FRAME_LIMIT", 4096)
    with (
        closing(git_proxy.GitObjectProxyServer(desc, proxy_path)) as proxy,
        closing(_proxy_client(proxy_path, proxy.token, desc)) as client,
    ):
        assert set(_proxy_inventory(client, desc)) == set(paths)


@contextmanager
def _inventory_reply(path, desc, token, objects, *, next_offset=None, signed=True):
    def serve():
        connection, _ = listener.accept()
        connection.settimeout(3)
        with connection, connection.makefile("rb") as stream:
            request = loads(stream.readline(8192))
            reply = {
                "ok": True, "nonce": request["nonce"], "materialization_sha256": desc["materialization_sha256"],
                "commit": desc["commit"], "tree_sha": desc["tree_sha"], "offset": 0,
                "objects": objects, "next_offset": next_offset,
            }
            body = b"resp:" + _canonical_bytes(reply)
            reply["mac"] = hmac.new(token.encode(), body, hashlib.sha256).hexdigest() if signed else "0" * 64
            connection.sendall(_canonical_bytes(reply) + b"\n")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener, ThreadPoolExecutor(max_workers=1) as pool:
        git_proxy._bind_unix_socket(listener, path)
        listener.listen(1)
        listener.settimeout(3)
        future = pool.submit(serve)
        try:
            yield
        finally:
            future.result(timeout=3)


@_requires_task_mcp
@mark.parametrize(("signed", "next_offset", "error"), [
    (False, None, "mutual authentication"),
    (True, 1, "invalid inventory cursor"),
])
def test_git_proxy_rejects_forged_or_advancing_empty_page(budget_desc, proxy_path, signed, next_offset, error):
    token = ("2" if signed else "1") * 64
    with (
        _inventory_reply(proxy_path, budget_desc, token, [], signed=signed, next_offset=next_offset),
        raises(ValueError, match=error),
    ):
        _proxy_inventory(_proxy_client(proxy_path, token, budget_desc), budget_desc)


def test_git_proxy_valid_signature_cannot_substitute_inventory(scoped, tmp_path, proxy_path, inventory, monkeypatch):
    desc, a_oid, b_oid = inventory
    scope = frozen_git_scope(scoped, tmp_path, desc)
    token = "a" * 64
    rows = [
        ["a.txt", b_oid, len(_BETA)], ["b.txt", a_oid, len(_ALPHA)], ["sub/nested.txt", a_oid, len(_ALPHA)],
    ]
    monkeypatch.setenv(git_proxy.GIT_STORE_SOCKET_ENV, str(proxy_path))
    monkeypatch.setenv(git_proxy.GIT_STORE_AUTH_ENV, token)
    with _inventory_reply(proxy_path, desc, token, rows), raises(ValueError, match="sealed descriptor"):
        open_scope(scope)


@_requires_task_mcp
def test_git_proxy_byte_drip_cannot_extend_absolute_deadline(proxy_path, budget_desc, monkeypatch):
    monkeypatch.setattr(git_proxy, "_PROXY_REQUEST_TIMEOUT", 0.25)
    with closing(git_proxy.GitObjectProxyServer(budget_desc, proxy_path)), socket.socket(socket.AF_UNIX) as drip:
        start = time.monotonic()
        git_proxy._connect_unix_socket(drip, proxy_path)
        drip.settimeout(2)
        while time.monotonic() - start < 1.5:
            try:
                drip.sendall(b" ")
                time.sleep(0.05)
                drip.setblocking(False)
                drip.recv(1024)
                break
            except BlockingIOError:
                drip.setblocking(True)
            except OSError:
                break
        assert time.monotonic() - start < 1.2


@_requires_task_mcp
def test_git_proxy_line_limit_includes_final_newline():
    sender, receiver = socket.socketpair()
    with sender, receiver:
        sender.sendall(b"0123456789abcdef\n")
        with raises(ValueError, match="exceeded limit"):
            git_proxy._sock_read_line(receiver, bytearray(), max_bytes=16, deadline=time.monotonic() + 2)


@_requires_task_mcp
def test_git_proxy_survives_deep_json_and_bounds_read_and_close_under_lock(proxy_path, inventory, monkeypatch):
    desc, a_oid, _ = inventory
    monkeypatch.setattr(git_proxy, "_PROXY_REQUEST_TIMEOUT", 0.3)
    monkeypatch.setattr(git_proxy, "_PROXY_CLOSE_TIMEOUT", 0.3)
    with closing(git_proxy.GitObjectProxyServer(desc, proxy_path)) as proxy:
        with socket.socket(socket.AF_UNIX) as conn:
            git_proxy._connect_unix_socket(conn, proxy_path)
            conn.settimeout(2)
            conn.sendall(b"[" * 2000 + b"]" * 2000 + b"\n")
            assert loads(conn.recv(4096))["ok"] is False
        with proxy._store._lock:
            start = time.monotonic()
            client = _proxy_client(proxy_path, proxy.token, desc)
            with raises(ValueError, match="proxy error|timed out|rejected|mutual authentication"):
                client.read_blob_bytes(a_oid, len(_ALPHA))
            assert time.monotonic() - start < 2
            start = time.monotonic()
            with raises(ValueError, match="worker I/O remained active"):
                proxy.close()
            assert time.monotonic() - start < 2


@contextmanager
def _proxied_view(scoped, tmp_path, monkeypatch, desc):
    scope = frozen_git_scope(scoped, tmp_path, desc)
    path = tmp_path / "view.sock"
    with closing(git_proxy.GitObjectProxyServer(desc, path)) as proxy:
        monkeypatch.setenv(git_proxy.GIT_STORE_SOCKET_ENV, str(path))
        monkeypatch.setenv(git_proxy.GIT_STORE_AUTH_ENV, proxy.token)
        with open_scope(scope) as view:
            assert isinstance(view._git_store, git_proxy._RemoteGitObjectStore)
            yield view, view._git_store, proxy


@mark.parametrize(("max_reads", "delay"), [(8, 0), (512, 0.05)], ids=["read-limit", "page-deadline"])
def test_git_proxy_grep_resumes_cold_pages(scoped, tmp_path, monkeypatch, max_reads, delay):
    files = {f"f_{i:02d}.txt": f"file {i:02d} filler payload line\n".encode() for i in range(25)}
    files["f_24.txt"] += b"PROXY_TARGET_HIT\n"
    desc = snapshot(tmp_path, checkout(tmp_path / "cold", files))
    if delay:
        assert max_reads == mcp_search._GIT_GREP_MAX_COLD_READS
        monkeypatch.setattr(mcp_search, "_GIT_GREP_PAGE_BUDGET_SECONDS", 0.12)
    else:
        monkeypatch.setattr(mcp_search, "_GIT_GREP_MAX_COLD_READS", max_reads)
    with _proxied_view(scoped, tmp_path, monkeypatch, desc) as (view, remote, _):
        fetch = remote._fetch_verified_blob
        requests = 0

        def count_fetch(*args, **kwargs):
            nonlocal requests
            requests += 1
            if delay:
                time.sleep(delay)
            return fetch(*args, **kwargs)

        monkeypatch.setattr(remote, "_fetch_verified_blob", count_fetch)
        hits, page_counts = [], []
        cursor = 0
        while cursor is not None:
            before = requests
            start = time.monotonic()
            page = view.grep("PROXY_TARGET_HIT", cursor=cursor)
            if delay and cursor == 0:
                assert time.monotonic() - start < 1
                assert page["next_cursor"] is not None
            page_counts.append(requests - before)
            hits.extend(page["hits"])
            assert page["next_cursor"] is None or page["next_cursor"] > cursor
            cursor = page["next_cursor"]
        if not delay:
            assert len(page_counts) == 4 and all(1 <= count <= 8 for count in page_counts)
        assert [hit["uri"] for hit in hits] == ["repo/f_24.txt"]


def test_git_proxy_grep_preserves_hits_after_receive_timeout(scoped, tmp_path, monkeypatch, inventory):
    desc, _, _ = inventory
    with _proxied_view(scoped, tmp_path, monkeypatch, desc) as (view, remote, _):
        fetch = remote._fetch_verified_blob
        calls = 0

        def timeout_on_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise TimeoutError("timed out in recv")
            return fetch(*args, **kwargs)

        monkeypatch.setattr(remote, "_fetch_verified_blob", timeout_on_second)
        page = view.grep("ALPHA_CONTENT", cursor=0)
        assert calls == 2
        assert [hit["uri"] for hit in page["hits"]] == ["repo/a.txt"]
        assert page["next_cursor"] is not None and page["next_cursor"] > 0


def test_git_proxy_grep_preserves_scanned_bytes_after_signed_host_timeout(scoped, tmp_path, monkeypatch, inventory):
    desc, a_oid, _ = inventory
    with _proxied_view(scoped, tmp_path, monkeypatch, desc) as (view, _, proxy):
        read = proxy._store.read_blob_bytes

        def timeout_after_first(oid, size, *, deadline=None):
            if oid == a_oid:
                return read(oid, size, deadline=deadline)
            if deadline is not None and (remaining := deadline - time.monotonic()) > 0:
                time.sleep(min(remaining + 0.05, 0.35))
            raise TimeoutError("simulated elapsed host store deadline")

        monkeypatch.setattr(git_proxy, "_PROXY_REQUEST_TIMEOUT", 0.2)
        monkeypatch.setattr(proxy._store, "read_blob_bytes", timeout_after_first)
        page = view.grep("CONTENT", "repo")
        assert [hit["uri"] for hit in page["hits"]] == ["repo/a.txt"]
        assert page["next_cursor"] is not None and page["scanned_bytes"] == len(_ALPHA)


@_requires_task_mcp
def test_git_proxy_start_failure_closes_bound_socket(tmp_path, inventory, monkeypatch):
    desc, _, _ = inventory
    bound = []
    listen = socket.socket.listen
    start = threading.Thread.start

    def track_listen(sock, backlog):
        listen(sock, backlog)
        bound.append(sock)

    def fail_after_bind(thread):
        if bound:
            raise RuntimeError("thread cap")
        return start(thread)

    monkeypatch.setattr(socket.socket, "listen", track_listen)
    monkeypatch.setattr(threading.Thread, "start", fail_after_bind)
    with raises(RuntimeError, match="thread cap"):
        git_proxy.GitObjectProxyServer(desc, tmp_path / "fail-start.sock")
    assert len(bound) == 1 and bound[0].fileno() == -1


@_requires_task_mcp
def test_antigravity_removes_staged_credentials_even_if_proxy_close_fails(tmp_path):
    cwd, protocol = tmp_path / "cwd", tmp_path / "proto"
    scratch = (tmp_path / f"{antigravity._AGY_SCRATCH_PREFIX}cleanup-test").resolve()
    for directory in (cwd, protocol, scratch):
        directory.mkdir()
    (scratch / "creds.json").write_text("secret")
    backend = AntigravityBackend({"tool": "antigravity-cli", "executable": sys.executable})
    backend._readonly_scratches[protocol.resolve()] = scratch

    class FailingProxy:
        def close(self):
            raise ValueError("simulated proxy close failure")

    antigravity._ACTIVE_GIT_PROXIES[protocol.resolve()] = FailingProxy()  # type: ignore[assignment]
    request = Invocation("reviewer", "Inspect.", cwd, protocol, 10, None, "task-mcp", None)
    with raises(ValueError, match="simulated proxy close failure"):
        backend.cleanup_invocation(request)
    assert not scratch.exists() and protocol.resolve() not in backend._readonly_scratches


def _git_command(script, limits):
    return git_commands.run([sys.executable, "-c", script], dict(os.environ), limits)


@_requires_task_mcp
@mark.parametrize(("script", "timeout"), [
    pytest.param("import time; time.sleep(30)", 0.25, id="stalled-command"),
    pytest.param(
        "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']).wait()",
        0.35, id="descendant-holds-stdout",
    ),
])
def test_git_runner_stops_at_wall_deadline(script, timeout):
    start = time.monotonic()
    with raises(ValueError, match="timed out"):
        _git_command(script, GitLimits(65_536, timeout))
    assert time.monotonic() - start < 3


@_requires_task_mcp
def test_git_runner_returns_after_leader_exits_with_inherited_stderr():
    start = time.monotonic()
    code, out, _ = _git_command(
        "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "stdout=subprocess.DEVNULL); sys.stdout.buffer.write(b'ok\\n')",
        GitLimits(65_536, 5),
    )
    assert code == 0 and out == b"ok\n" and time.monotonic() - start < 3


@_requires_task_mcp
def test_git_output_overflow_reaps_descendant_holding_stderr(tmp_path):
    pid_file = tmp_path / "child.pid"
    script = (
        "import subprocess, sys; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], stdout=subprocess.DEVNULL); "
        f"open({str(pid_file)!r}, 'w').write(str(child.pid)); "
        "sys.stdout.buffer.write(b'X' * 128); sys.stdout.buffer.flush()"
    )
    start = time.monotonic()
    with raises(ValueError, match="bounded limit"):
        _git_command(script, GitLimits(16))
    assert time.monotonic() - start < 5
    child_pid = int(pid_file.read_text())
    try:
        state = Path(f"/proc/{child_pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return
    assert state == "Z"


@_requires_task_mcp
def test_git_subreaper_preserves_exit_codes_with_ignored_sigchld():
    script = (
        "import os, signal, sys\n"
        "from ergora.evidence import git_commands\n"
        "from ergora.storage.git import GitLimits\n"
        "signal.signal(signal.SIGCHLD, signal.SIG_IGN)\n"
        "for code in ('print(\\\"ok\\\", end=\\\"\\\")', 'raise SystemExit(7)'):\n"
        "    rc, out, _ = git_commands.run([sys.executable, '-c', code], dict(os.environ), GitLimits(65536, 10))\n"
        "    print(rc, out)\n"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["0 b'ok'", "7 b''"]


@_requires_task_mcp
@mark.skipif(not (hasattr(os, "waitid") and hasattr(os, "WNOWAIT")), reason="Requires non-reaping wait")
def test_git_auto_reaped_child_has_no_exit_status_and_cannot_be_signaled(monkeypatch):
    signals = []

    def auto_reaped(*args, **kwargs):
        raise ChildProcessError("auto-reaped")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "waitid", auto_reaped)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: signals.append(("killpg", pid)))
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(("kill", pid)))
    with raises(ValueError, match="exit status unavailable"):
        _git_command("import sys; sys.stdout.buffer.write(b'ign-ok\\n')", GitLimits(65_536, 5))
    assert signals == []


@_requires_task_mcp
@mark.parametrize(("reply", "blocking", "error"), [
    pytest.param(b"short-reply\n", True, None, id="blocking-short-read"),
    pytest.param(b"0123456789abcdef\n", False, "header exceeded limit", id="over-limit-with-newline"),
    pytest.param(None, True, "timed out", id="blocking-watchdog"),
])
def test_git_pipe_channel_bounded_reads(reply, blocking, error):
    script = "import time; time.sleep(30)" if reply is None else (
        f"import sys, time; sys.stdout.buffer.write({reply!r}); sys.stdout.buffer.flush(); time.sleep(10)"
    )
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    worker = git_worker._ManagedGitWorker(process)
    try:
        channel = git_worker._GitPipeChannel(worker)
        if blocking:
            channel._posix = False
            assert process.stdout is not None
            os.set_blocking(process.stdout.fileno(), True)
        start = time.monotonic()
        if error is None:
            assert channel.readline(start + 2) == reply
        elif reply is None:
            with raises(ValueError, match=error):
                channel.readline(start + 0.2)
            assert time.monotonic() - start < 2
        else:
            with raises(ValueError, match=error):
                channel.readline(start + 2, max_bytes=16)
    finally:
        worker.close(force=True)


@_requires_task_mcp
def test_git_worker_never_signals_reaped_process_group(monkeypatch):
    process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    worker = git_worker._ManagedGitWorker(process)
    deadline = time.monotonic() + 5
    while worker.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not worker.is_alive() and not worker._reaped
    signals = []
    killpg = os.killpg

    def record(pgid, sig):
        signals.append((pgid, worker._reaped))
        killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", record)
    worker.kill_tree()
    assert not worker._reaped
    worker.close(force=True)
    assert worker._reaped
    worker.kill_tree()
    worker.close(force=True)
    assert signals == [(process.pid, False)] * 2


@_requires_task_mcp
def test_git_job_cleanup_failure_propagates_after_success(monkeypatch):
    from ergora.runtime.process.windows_job import Job

    class FailingCloseJob(Job):
        def __init__(self):
            pass

        def terminate(self):
            pass

        def close(self):
            raise TimeoutError("job still active")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(git_commands, "spawn_in_process_job", lambda factory: (factory(0), FailingCloseJob()))
    with raises(ValueError, match="Job cleanup failed"):
        _git_command("pass", GitLimits(65_536, 5))
    process = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    worker = git_worker._ManagedGitWorker(process, job=FailingCloseJob())
    with raises(ValueError, match="Managed Git worker Job cleanup failed"):
        worker.close(force=True)


@pytest.fixture
def inventory_store(inventory):
    desc, a_oid, b_oid = inventory
    return git_object_store._GitObjectStore(Path(desc["git_dir"])), a_oid, b_oid


@pytest.fixture
def unconfirmed_stop(monkeypatch):
    from ergora.runtime.process import subreaper

    stop = subreaper.stop_linux_subreaper_process

    def install(*, before_stop=None):
        def unconfirmed(*args, **kwargs):
            if before_stop is not None:
                before_stop()
            stop(*args, **kwargs)
            return False

        monkeypatch.setattr(subreaper, "stop_linux_subreaper_process", unconfirmed)

    return install


@_requires_task_mcp
def test_git_store_close_requires_subreaper_confirmation(inventory_store, unconfirmed_stop):
    store, _, _ = inventory_store
    with store._lock:
        store._ensure_channel()
    unconfirmed_stop()
    with raises(ValueError, match="cleanup could not be confirmed"):
        store.close()


@_requires_task_mcp
def test_git_worker_survives_original_spawning_thread(inventory_store):
    store, a_oid, b_oid = inventory_store

    def warm():
        assert store.read_blob_bytes(a_oid, len(_ALPHA)) == _ALPHA
        worker = store._proc_box[0]
        assert worker is not None
        return worker.proc.pid

    with closing(store):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pid = pool.submit(warm).result(timeout=10)
        assert store.read_blob_bytes(b_oid, len(_BETA)) == _BETA
        assert store._proc_box[0] is not None and store._proc_box[0].proc.pid == pid


@_requires_task_mcp
def test_git_store_close_leaves_active_readers_descriptors_open(inventory_store):
    store, a_oid, _ = inventory_store
    store.read_blob_bytes(a_oid, len(_ALPHA))
    worker = store._proc_box[0]
    assert worker is not None and worker.proc.stdout is not None
    with closing(store), store._lock:
        with raises(ValueError, match="worker I/O remained active"):
            store.close(timeout=0.05)
        assert not worker.proc.stdout.closed


@_requires_task_mcp
def test_git_store_close_surfaces_cleanup_failure_after_concurrent_drain(inventory_store, unconfirmed_stop):
    store, a_oid, _ = inventory_store
    store.read_blob_bytes(a_oid, len(_ALPHA))
    entered, release = threading.Event(), threading.Event()

    def pause_stop():
        entered.set()
        release.wait(timeout=5)

    def drain():
        with store._lock:
            store._on_lock_release_locked()

    unconfirmed_stop(before_stop=pause_stop)
    store.abort()
    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(drain)
        try:
            # The handler has popped the worker but has yet to record the cleanup error.
            assert entered.wait(timeout=5)
            assert store._proc_box[0] is None
            start = time.monotonic()
            with raises(ValueError, match="worker I/O remained active"):
                store.close(timeout=0.05)
            assert time.monotonic() - start < 1
        finally:
            release.set()
        with raises(ValueError, match="cleanup could not be confirmed"):
            holder.result(timeout=5)
    with raises(ValueError, match="cleanup could not be confirmed"):
        store.close()


@mark.skipif(sys.platform != "linux" or importlib.util.find_spec("mcp") is None, reason="Requires Linux Task MCP")
def test_global_next_required_hints_bounded_9216_unread_final_byte_and_repo_deleted_hunk_coverage(
    tmp_path: Path, source_task_mcp,
) -> None:
    """Global next_required/required_remaining guides multi-attachment reads under 9,216 B without exempting deleted hunks."""

    source, frozen, scope_path, scope_doc, ev2, ev3 = global_hint_scope(tmp_path)

    with ResourceView(scope_doc, scope=scope_path) as view:
        # 1. Read operator-evidence/0002 completely first (out of order) -> eof=True points to 0001 offset 0.
        r2 = view.read("operator-evidence/0002")
        assert _wire_size(r2) <= 9_216
        _assert_fields(r2, eof=True, required_remaining=2, next_required={'selector': 'operator-evidence/0001', 'offset': 0})

        # 2. Read operator-evidence/0001 skipping bytes [0, 4096) all the way to EOF -> eof=True STILL points to 0001 offset 0.
        offset = 4096
        while True:
            page = view.read("operator-evidence/0001", offset=offset)
            assert _wire_size(page) <= 9_216
            if page["eof"]:
                _assert_fields(page, required_remaining=2, next_required={'selector': 'operator-evidence/0001', 'offset': 0})
                break
            offset = page["next_offset"]

        # 3. Close the [0, 4096) gap in 0001 -> unread_ranges=[] transitions next_required to 0003!
        gap_page = view.read("operator-evidence/0001", offset=0, max_bytes=4096)
        assert _wire_size(gap_page) <= 9_216
        _assert_fields(
            gap_page,
            unread_ranges=[],
            required_remaining=1,
            next_required={'selector': 'operator-evidence/0003', 'offset': 0},
        )

        # 4. Read 0003 completely -> required_remaining == 0, next_required is None.
        r3 = view.read("operator-evidence/0003")
        assert _wire_size(r3) <= 9_216
        _assert_fields(r3, eof=True, required_remaining=0, next_required=None)

    audit = tmp_path / "hints.jsonl"

    async def exercise(stderr):
        async with stdio_session(launch_server(frozen, audit), stderr, limit=9_216, list_tools=False) as session:
            read = session.read
            offset = 0
            while True:
                page = await read("operator-evidence/0001", offset=offset)
                if page["eof"]:
                    break
                offset = page["next_offset"]
            await read("repo/mod.py")
            begin, end = ev2.index(b"-def"), ev2.index(b" def keep")
            await read("operator-evidence/0002", max_bytes=begin)
            await read("operator-evidence/0002", offset=end)
            await read("operator-evidence/0003", max_bytes=len(ev3) - 1)
            with raises(IncompleteResourceCoverageError) as gaps:
                verify_reads(scope_doc, audit.read_bytes())
            # Both sides of a gap count, but a gap still fails exhaustive ingestion.
            assert sorted(item["missing_bytes"] for item in gaps.value.missing) == [1, end - begin]
            await read("operator-evidence/0002", offset=begin, max_bytes=end - begin)
            with raises(IncompleteResourceCoverageError) as last:
                verify_reads(scope_doc, audit.read_bytes())
            assert len(last.value.missing) == 1 and last.value.missing[0]["missing_bytes"] == 1
            await read("operator-evidence/0003", offset=len(ev3) - 1)

    run_client(exercise, tmp_path / "hints.stderr")
    audit_complete_server = audit.read_bytes()
    verify_reads(scope_doc, audit_complete_server)

    # Case C: truncated native tool output earns zero delivery credit even when server audit recorded complete read.
    cid = "conv-trunc-credit"
    trunc_dir = tmp_path / "trunc-out"
    trunc_dir.mkdir()
    (trunc_dir / "stdout.txt").write_bytes(json_lines([
        {"event": "init", "conversation_id": cid, "init": {"cwd": str(source)}},
        read_step(cid, None, "Output truncated to scratch file", top_cid=cid),
        {"event": "result", "conversation_id": cid, "result": {"conversation_id": cid, "status": "SUCCESS", "num_turns": 1}},
    ]))
    delivered_empty = AntigravityBackend.native_read_output_digests(trunc_dir)
    assert delivered_empty == frozenset()
    with raises(ValueError, match="Repository read lacks intact native delivery"):
        verify_reads(scope_doc, audit_complete_server, delivered_output_digests=delivered_empty)
    repo_reads = frozenset(event["operation"]["output_sha256"] for event in map(loads, audit_complete_server.splitlines())
                           if event.get("read", {}).get("kind") == "repo_file")
    with raises(IncompleteResourceCoverageError) as exc_trunc:
        verify_reads(scope_doc, audit_complete_server, delivered_output_digests=repo_reads)
    assert len(exc_trunc.value.missing) == 3


@mark.skipif(importlib.util.find_spec("mcp") is None, reason="Requires MCP SDK")
def test_sdk_rejects_obsolete_tool_inventory(tmp_path):
    document = seal_repo_view(tmp_path, "historical", {"a.py": b"pass"})
    document["tools"] = ["grep", "list", "read"]
    with ResourceView(document) as view, raises(ValueError, match="current grant"):
        task_mcp._build_server(view)


def test_undelivered_repository_read_precedes_incomplete_attachment(tmp_path):
    doc = seal_repo_view(tmp_path, "source", {"test.py": b"pass\n"})
    with ResourceView(doc) as view:
        result = view.read("repo/test.py")
        fields = task_mcp._audit_call(view, "read", True, {"content": [{"text": dumps(result)}]}, {"path": "repo/test.py"})
    doc["files"]["operator-evidence/example"] = {"size": 100, "sha256": "e" * 64, "sources": []}
    digest = _sha256(dumps(doc, sort_keys=True, ensure_ascii=False).encode())
    event = {"scope_sha256": digest, "method": "tools/call", "success": True, **fields}
    with raises(ValueError, match="Repository read lacks intact native delivery"):
        verify_reads(doc, dumps(event).encode(), delivered_output_digests=frozenset())


def test_python_outline_does_not_emit_target_escape_warnings(tmp_path):
    source = b"def pattern():\n    return '\\-\\ '\n"
    document = seal_repo_view(tmp_path, "escapes", {"pattern.py": source}, max_response_bytes=4096)
    with ResourceView(document) as view, warnings.catch_warnings(record=True) as emitted:
        warnings.simplefilter("always")
        outline = view.outline("repo/pattern.py")
        assert outline["parser"] == "python" and outline["symbols"][0]["name"] == "pattern"
        assert view.read("repo/pattern.py", symbol="pattern")["content"] == source.decode()
        assert not emitted


def test_structural_navigation_preserves_exact_bytes_scope_and_cache(tmp_path, monkeypatch):
    source = (
        "raise RuntimeError('must not execute')\r\n"
        "class First:\r\n"
        "    @decorator\r\n"
        "    async def run(self):\r\n"
        "        def nested():\r\n"
        "            return 'π'\r\n"
        "        return nested()\r\n"
        "class Second:\r\n"
        "    def run(self): pass\r\n"
    ).encode()
    files = {"src/a.py": source, "src/same.py": source, "bad.py": b"def incomplete(:\n",
             "big.py": b"x" * (mcp_resources._MAX_OUTLINE_BYTES + 1), "binary": b"\0def hidden(): pass",
             "dup.py": b"def f(): pass\ndef f(): pass\n"}
    document = seal_repo_view(tmp_path, "nav", files, max_response_bytes=4096)
    view = ResourceView(document)
    path = "repo/src/a.py"
    outline = view.outline(path)
    _assert_fields(outline, parser='python', next_offset=None)
    assert [row["name"] for row in outline["symbols"]] == [
        "First", "First.run", "First.run.nested", "Second", "Second.run",
    ]
    assert view._read_spans == {}
    historical = {**document, "tools": ["grep", "list", "read"]}
    with ResourceView(historical) as replay:
        assert replay.read(path, start_line=3, end_line=7) == view.read(path, symbol="First.run")
    with monkeypatch.context() as patch:
        import ast

        patch.setattr(ast, "parse", lambda *a, **kw: pytest.fail("same content parsed again"))
        outline["symbols"][0]["name"] = "forged"
        assert view.outline("repo/src/same.py")["symbols"][0]["name"] == "First"
        assert view.read(path, symbol="First.run") == view.read(path, start_line=3, end_line=7)
        assert view.read(path, symbol="nested") == view.read(path, start_line=5, end_line=6)
        assert view.read(path, symbol="First.run.nested", max_bytes=12) == view.read(
            path, start_line=5, end_line=6, max_bytes=12)
    assert view.read(path, symbol="First", end_line=7) == view.read(path, start_line=2, end_line=7)
    for expr in ({"offset": 0}, {"start_line": 1}, {"end_line": 8}):
        with raises(ValueError, match="outside symbol"):
            view.read(path, symbol="First", **expr)
    for uri, name in [(path, "run"), ("repo/dup.py", "f")]:
        with raises(ValueError, match="Ambiguous"):
            view.read(uri, symbol=name)
    for name in ("", "First..run", "First.run()", "missing"):
        with raises(ValueError, match="Unknown symbol" if name == "missing" else "Expected a qualified symbol name"):
            view.read(path, symbol=name)
    for uri in ("repo/excluded.py", "repo/../a.py", "src/a.py", "operator-evidence/0001", "repo/big.py", "repo/binary"):
        reason = {"repo/big.py": "File exceeds outline limit", "repo/binary": "Outline requires a text file"}.get(
            uri, "Structural navigation requires an authorized frozen repo/ file")
        with raises(ValueError, match=reason):
            view.outline(uri)
        with raises(ValueError, match=reason):
            view.read(uri, symbol="run")
    assert view.outline("repo/bad.py")["parser"] == "lexical"
    assert view.read("repo/bad.py", symbol="incomplete")["content"] == "def incomplete(:\n"
    assert view.list("repo/src/") == view.list("repo/src")
    assert view.grep("run", path="repo/src/") == view.grep("run", path="repo/src")
    with raises(ValueError, match=r"read\(path="):
        view.list(path)
    for bad in ("/", "//", "/repo/", "repo//", "repo//src/", "repo/../src/"):
        with raises(ValueError, match="Task MCP resource requires a portable relative path"):
            view.list(bad)
        with raises(ValueError, match="Task MCP resource requires a portable relative path"):
            view.grep("run", path=bad)


def test_outline_pages_and_compact_list_are_bounded_and_lossless(tmp_path):
    many = b"".join(f"def fn_{i}(): pass\n".encode() for i in range(mcp_resources._MAX_SYMBOLS))
    files = {f"src/code{i}.py": many for i in range(6)}
    files["too_many.py"] = many + b"def fn_0(): pass\n"
    view = ResourceView(seal_repo_view(tmp_path, "pages", files, max_response_bytes=4096))
    page = view.list("repo/src")
    expanded = view.list("repo/src", compact=False)
    assert _wire_size(page) < _wire_size(expanded)
    assert [{**row, "kind": page["kind"], "commit": page["commit"]} for row in page["files"]] == expanded["files"]
    names = []
    cursor = 0
    while cursor is not None:
        result = view.outline("repo/src/code0.py", cursor)
        assert _wire_size(result) <= 4096
        names.extend(row["name"] for row in result["symbols"])
        cursor = result["next_offset"]
    assert names == [f"fn_{i}" for i in range(mcp_resources._MAX_SYMBOLS)]
    with raises(ValueError, match="count"):
        view.read("repo/too_many.py", symbol="fn_0")


def test_context_file_cli_spills_text_with_bounded_navigation_and_size_guard(state, tmp_path, capsys):
    repo = Path(state.project("demo")["repo"])
    config = tmp_path / "run.json"
    config.write_text(dumps({"project": "demo", "workflow": "inner", "goal": "Read sources"}))
    code = repo / "code.py"
    code.write_text("#" * 65536 + "\nclass Model:\n    def forward(self):\n        return 7\n")
    notes = repo / "notes.md"
    notes.write_text("# Measurements\n" + "x" * 65536 + "\n## Method\n")
    args = ["--home", str(state.root), "run", "start", str(config), "--no-advance",
            "--context-file", code.name, "--context-file", notes.name]
    assert main([*args, "--mode", "text-only"]) == 2
    assert "requires a native task-mcp" in capsys.readouterr().err
    assert main([*args, "--mode", "task-mcp"]) == 0
    run = loads(capsys.readouterr().out)
    leaf = run["leaves"][0]
    prefix = _task_context.shared_task_prefix(run, leaf["path"])
    assert b"Model.forward" in prefix and b"L3 ## Method" in prefix and len(prefix) < 4096
    code.unlink()
    notes.unlink()
    grants = _grants.external_context(_store.run_dir(state, run["run_id"]), run["initial_context"], verify=True)
    scope = {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "a" * 32, "input_digest": "b" * 64,
             "instance": leaf["path"], "tools": ["list", "outline", "query", "read"], "files": {}, "external_artifacts": grants}
    with ResourceView(scope) as view:
        tools = asyncio.run(task_mcp._build_server(view).list_tools())
        description = next(tool.description or "" for tool in tools if tool.name == "read")
        assert description.count("Use symbol") == 1 and "context/" in description
        assert "outline" in description and "repo/" not in description and "packet/" not in description
        assert view.read("context/0000", symbol="Model.forward")["content"] == "    def forward(self):\n        return 7\n"
        assert view.read("context/0001", start_line=3)["content"] == "## Method\n"
    raw = _read_json(config)
    raw.update(mode="task-mcp", inputs={"context_files": [code.name]})
    for payload, message in [(b"x" * (8 * 1024 * 1024 + 1), "8 MiB"), (b"x" * 65536 + b"\xff", "UTF-8")]:
        code.write_bytes(payload)
        with raises(ValueError, match=message):
            engine.start_run(state, raw_config=raw, options=engine.StartOptions(auto_advance=False))


def test_optional_packet_sides_bind_divergent_commits_and_never_cover_required_bytes(prepared, tmp_path):
    from fixtures.review_support import make_packet_source, packet_commit, packet_git

    from ergora.autopilot.state import _projections
    from ergora.review import packets

    directory = tmp_path / "checkout"
    directory.mkdir()
    repo, anchor, options = make_packet_source(directory)
    (repo / "src/train.py").write_text("def total():\n    return 'π'\n\ndef other(): pass\n", encoding="utf-8")
    packet_git(repo, "add", ".")
    options["head"] = packet_commit(repo, "Add example")
    packet = tmp_path / "packet"
    packets.prepare(repo, destination=packet, **options)
    _, meta = _snapshots._snapshot_review_packet(packet, staging=tmp_path / "artifacts")
    shutil.rmtree(packet)
    shutil.rmtree(repo)
    run = {"projection_policy": _projections.PROJECTION_POLICY_V1, "initial_context": {"review_packet": meta}}
    leaf = {"path": "root/inner/review", "permissions": {"read": ["workspace"]}}
    projection = _projections.effective_run_projection(run, leaf)
    grants = _views._packet_grants(tmp_path, run, leaf, projection)
    narrow = {**leaf, "permissions": {"read": ["workspace/src"]}}
    extra = {"attachment_scopes": {"src/deleted.py": {"exclude_projections": ["default"]}}}
    restricted = {"projection_policy": _projections.PROJECTION_POLICY_V1, "config": {"inputs": {"extra": extra}},
                  "initial_context": {**run["initial_context"], "extra": extra}}
    selected = _views._packet_grants(tmp_path, restricted, narrow, projection)
    assert "packet/head/src/train.py" in selected
    assert all("/src/" in uri and not uri.endswith("deleted.py") for uri in selected)
    assert "packet/head/src/deleted.py" not in grants
    scope = freeze_scope(prepared, "b" * 32, tmp_path / "side.json", external_artifacts=grants, max_response_bytes=4096)
    with open_scope(scope) as view:
        base = view.read("packet/base/config.toml", start_line=1)
        before = view.read("packet/diff_base/config.toml")
        _assert_fields(before, content='target = 1\n', commit=anchor)
        _assert_fields(base, content='target = 2\n', commit=options['base'])
        assert view.read("packet/diff_base/src/deleted.py")["content"] == "DELETE = True\n"
        path = "packet/head/src/train.py"
        assert view.read(path, max_bytes=3)["content"] == "def"
        with raises(ValueError, match="Read page size at /: 65537 is greater than the maximum of 65536"):
            view.read(path, max_bytes=65537)
        with raises(ValueError, match="Unknown task resource"):
            view.read("packet/head/src/deleted.py")
        assert not view.external and "repo_view" not in view.document
        server = task_mcp._build_server(view)
        tool = next(tool for tool in asyncio.run(server.list_tools()) if tool.name == "read")
        assert "symbol" in tool.input_schema["properties"] and "packet/" in (tool.description or "")
        description = tool.description or ""
        assert description.count("Use symbol") == 1
        assert "outline" in description and "repo/" not in description
        result = loads(tool_text(asyncio.run(server.call_tool("read", {"path": path, "symbol": "total"}))))
        _assert_fields(
            result,
            content="def total():\n    return 'π'\n",
            commit=options['head'],
            packet_sha256=meta['packet_sha256'],
        )
        payload = {"content": [{"text": dumps(result)}]}
        fields = task_mcp._audit_call(view, "read", True, payload, {"path": path, "symbol": "total"})
        event = {"scope_sha256": scope["sha256"], "method": "tools/call", "success": True, **fields}
        assert fields["read"]["bytes"] == len(result["content"].encode())
        assert verify_reads(view.document, dumps(event).encode())["attachments"] == {}
        row = mcp_audit.summarize_read_coverage(view.document, dumps(event).encode())["resources"][path]
        assert row["kind"] == "packet_file" and row["spans"] == [[0, len(result["content"].encode())]]
        assert row["native_matched_covered_bytes"] is None
        assert view._read_spans == {
            "packet/base/config.toml": [(0, len(base["content"].encode()))],
            "packet/diff_base/config.toml": [(0, len(before["content"].encode()))],
            "packet/diff_base/src/deleted.py": [(0, len(b"DELETE = True\n"))],
            path: [(0, len(result["content"].encode()))],
        }


@mark.parametrize("git", [False, True])
def test_grep_binary_resume_and_text_cursor(scoped, tmp_path, git):
    mesh = b"hit" + b"." * 8192 + b"\0" + b"." * 70000 + b"hit"
    files = {"a.stl": mesh, "b.txt": b"hit hit"}
    with grep_view(scoped, tmp_path, "mesh", files, git) as view:
        for cursor in (0, 65536, len(mesh) - 1):
            first = view.grep("hit", cursor=cursor, max_hits=1, max_scan_bytes=len(mesh) + 7 if git else 7)
            _assert_fields(
                first,
                skipped_files=[{'uri': 'repo/a.stl', 'size': len(mesh), 'reason': 'binary'}],
                scanned_bytes=7,
                next_cursor=len(mesh) + 1,
            )
            last = view.grep("hit", cursor=first["next_cursor"])
            assert last["next_cursor"] is None and "skipped_files" not in last
            assert [(h["uri"], h["offset"]) for h in first["hits"] + last["hits"]] == [
                ("repo/b.txt", 0), ("repo/b.txt", 4),
            ]


@mark.parametrize("git", [False, True])
def test_grep_classifies_binary_shorter_than_literal(scoped, tmp_path, git):
    files = {"binary": b"\0x", "text": b"ab"}
    with grep_view(scoped, tmp_path, "short", files, git) as view:
        page = view.grep("abc")
        _assert_fields(
            page,
            skipped_files=[{'uri': 'repo/binary', 'size': 2, 'reason': 'binary'}],
            hits=[],
            next_cursor=None,
        )


def test_git_grep_defers_cold_timeout_after_short_text(scoped, tmp_path, monkeypatch):
    with grep_view(scoped, tmp_path, "short-timeout", {"a": b"ab", "b": b"needle"}, True) as view:
        store = view._git_store
        assert store is not None
        read = store.read_blob_with_budget

        def expire_second(oid, size, budget):
            return read(oid, size, replace(budget, deadline=0) if size == 6 else budget)

        with monkeypatch.context() as patch:
            patch.setattr(store, "read_blob_with_budget", expire_second)
            first = view.grep("needle")
            assert first["next_cursor"] == 2 and first["hits"] == []
            with raises(ValueError, match="Git material read timed out"):
                view.grep("needle", cursor=first["next_cursor"])
        last = view.grep("needle", cursor=first["next_cursor"])
        assert last["next_cursor"] is None
        assert [(hit["uri"], hit["offset"]) for hit in last["hits"]] == [("repo/b", 0)]


def test_symbol_pages_are_absolute_and_bounded(tmp_path):
    prefix = b"# preamble\r\n"
    body = "def f():\r\n    x = 'ππππππππππ'\r\n    return x\r\n".encode()
    path = "repo/sample.py"
    with ResourceView(seal_repo_view(tmp_path, "sym", {"sample.py": prefix + body + b"other = 1\n"})) as view:
        first = view.read(path, symbol="f", max_bytes=13)
        assert first["truncated"] and first["next_line"] == 3
        assert view.read(path, symbol="f", start_line=first["next_line"])["content"].encode() == body.split(b"\n", 1)[1]
        assert view.read(path, symbol="f", start_line=3, end_line=3)["content"].encode() == body.splitlines(True)[1]
        page = first
        chunks = []
        while True:
            assert page["offset"] == len(prefix) + sum(map(len, chunks))
            chunks.append(page["content"].encode())
            if not page["truncated"]:
                break
            page = view.read(path, symbol="f", offset=page["next_offset"], max_bytes=13)
        assert b"".join(chunks) == body and not page["eof"]
        end = len(prefix) + len(body)
        assert view.read(path, symbol="f", offset=end)["content"] == ""
        for bad in (len(prefix) - 1, end + 1):
            with raises(ValueError, match="symbol byte range"):
                view.read(path, symbol="f", offset=bad)
        with raises(ValueError, match="Cannot combine"):
            view.read(path, symbol="f", offset=len(prefix), start_line=2)


def test_claude_restricted_command_keeps_exact_tools_without_turn_cap(prepared, tmp_path):
    from ergora.agents.backend_adapters.claude import ClaudeCodeBackend

    adapter = ClaudeCodeBackend({"tool": "claude-code"}, {})
    scope = freeze_scope(prepared, "a" * 32, tmp_path / "claude.scope.json")
    server = launch_server(scope, tmp_path / "native.jsonl")
    for mode, config in (("task-mcp", server), ("text-only", None)):
        request = Invocation("reviewer", "Inspect.", tmp_path, tmp_path, 10, None, mode, config)
        argv, prompt = adapter.command(request)
        assert "--max-turns" not in argv and "--strict-mcp-config" in argv and prompt == request.prompt
        if config:
            assert argv[argv.index("--allowedTools") + 1:] == ["mcp__ergora_task__list", "mcp__ergora_task__read"]
        else:
            assert "--safe-mode" in argv


@mark.parametrize("git", [False, True])
def test_path_glob_preserves_overlap_and_filtered_cold_cursors(scoped, tmp_path, git):
    files = {"src/a.rs": b"aaaa", "src/b.py": b"\0aaaa", "src/sub/c.rs": b"xaaa",
             "src_more/a.rs": b"aaaa", "src/d.RS": b"aaaa"}
    with grep_view(scoped, tmp_path, "filtered", files, git) as view:
        options = {"path": "repo/src/", "path_glob": "src/*.[r]s", "max_scan_bytes": 4}
        first = view.grep("aa", **options)
        assert first["next_cursor"] == 4 and first["scanned_bytes"] == 4
        assert [(h["uri"], h["offset"]) for h in first["hits"]] == [("repo/src/a.rs", i) for i in (0, 1, 2)]
        with ResourceView(view.document) as cold:
            last = cold.grep("aa", cursor=first["next_cursor"], **options)
            assert last["next_cursor"] is None and "skipped_files" not in last
            assert [(h["uri"], h["offset"]) for h in last["hits"]] == [("repo/src/sub/c.rs", i) for i in (1, 2)]
        hits, _, pages = _collect_grep(view, "aa", limit=65536, max_hits=1, **options)
        assert pages > 2 and hits == first["hits"] + last["hits"]
        assert view.grep("aa", path_glob="repo/src/?.rs")["hits"] == first["hits"]
        with raises(ValueError, match="Search cursor"):
            view.grep("aa", cursor=9, **options)


def test_path_glob_filters_only_granted_uris_before_reads(tmp_path, monkeypatch):
    document = seal_repo_view(tmp_path, "filtered", {"src/a.rs": b"public", "notes.txt": b"secret"})
    with ResourceView(document) as view:
        (tmp_path / "filtered" / "unlisted.rs").write_bytes(b"secret")
        monkeypatch.setattr(view.contents["repo/notes.txt"], "read", lambda *args: pytest.fail("filtered file opened"))
        assert view.grep("secret", path_glob="*.rs") == {"hits": [], "scanned_bytes": 6, "next_cursor": None}
        assert view.grep("secret", path_glob="unlisted*") == {"hits": [], "scanned_bytes": 0, "next_cursor": None}


@mark.parametrize("pattern", [
    "", "../*", "repo/../x", "./x", "/etc/*", "repo//*.rs", "src/./*.rs", "src/..",
    "src\\*", "C:/*", "*.rs\x00", "*\n", "*" * 257, False, [],
])
def test_path_glob_rejects_non_relative_or_oversized_patterns(tmp_path, pattern):
    with ResourceView(seal_repo_view(tmp_path, "invalid-globs", {})) as view, raises(ValueError, match="path_glob"):
        view.grep("x", path_glob=pattern)


def test_codex_task_mcp_allows_code_mode_exec_wait_and_rejects_other_tools(tmp_path):
    from ergora.agents.backend_adapters import codex as codex_adapter
    from ergora.agents.backend_adapters import registry as backend_registry
    from ergora.agents.backend_adapters.base import Invocation

    assert "features.code_mode" not in codex_adapter._CODEX_RESTRICTED_DEFAULTS
    assert "features.code_mode_host" not in codex_adapter._CODEX_RESTRICTED_DEFAULTS
    backend = backend_registry.for_binding({"tool": "codex", "model": "gpt-6.3-astra"})
    assert isinstance(backend, codex_adapter.CodexBackend)
    opts = backend._options("task-mcp")
    assert "features.shell_tool=false" in opts
    assert "features.code_mode_host=false" not in opts
    policy = backend.composition_policy("task-mcp")
    assert set(codex_adapter._CODEX_CODE_MODE_COMPANION_TOOLS) <= set(policy["native_companion_tools"])

    cwd = tmp_path / "cwd"
    protocol = tmp_path / "protocol"
    output = tmp_path / "output"
    cwd.mkdir()
    protocol.mkdir()
    output.mkdir()
    (protocol / "result.json").write_text(
        dumps({"decision": "approve", "summary": "ok", "artifacts": {"response": "ok"}}),
        encoding="utf-8",
    )
    scope_file = tmp_path / "scope.json"
    scope_doc = {
        "schema_version": 2,
        "kind": "task-mcp-scope",
        "run_id": "a" * 32,
        "input_digest": "b" * 64,
        "instance": "root/review",
        "inventory_root": str(tmp_path),
        "tools": ["list", "read"],
        "files": {},
    }
    scope_bytes = dumps(scope_doc, sort_keys=True).encode("utf-8")
    scope_file.write_bytes(scope_bytes)
    scope_sha = hashlib.sha256(scope_bytes).hexdigest()
    request = Invocation(
        role="reviewer",
        prompt="inspect",
        cwd=cwd,
        protocol=protocol,
        timeout=10,
        schema=None,
        mode="task-mcp",
        task_mcp={
            "command": sys.executable,
            "args": ["-I", "-B", "-m", "ergora.agents.mcp.server", str(scope_file), scope_sha, str(protocol / "native.jsonl")],
        },
    )

    valid_events = [
        {"type": "item.started", "item": {"id": "item_0", "type": "tool_call", "tool": "exec"}},
        {"type": "item.completed", "item": {"id": "item_1", "type": "mcp_tool_call", "server": "ergora_task", "tool": "read", "error": None}},
        {"type": "item.completed", "item": {"id": "item_2", "type": "tool_call", "tool": "wait"}},
        {"type": "item.completed", "item": {"id": "item_0", "type": "tool_call", "tool": "exec"}},
    ]
    (output / "stdout.txt").write_text("\n".join(dumps(ev) for ev in valid_events) + "\n", encoding="utf-8")
    parsed = backend.read_result(output, request)
    assert parsed["decision"] == "approve"

    for bad_tool in ("shell", "sleep", "browser_use", None):
        bad_events = [{"type": "item.completed", "item": {"id": "item_0", "type": "tool_call", "tool": bad_tool}}]
        (output / "stdout.txt").write_text("\n".join(dumps(ev) for ev in bad_events) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="outside the Task MCP grant"):
            backend.read_result(output, request)

    for bad_kind in ("command_execution", "file_change"):
        bad_events = [{"type": "item.completed", "item": {"id": "item_0", "type": bad_kind}}]
        (output / "stdout.txt").write_text("\n".join(dumps(ev) for ev in bad_events) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="outside the Task MCP grant"):
            backend.read_result(output, request)


def test_mcp_utf8_ensure_ascii_false_and_slim_read_envelope(scoped, tmp_path):
    _, prepared, _ = scoped
    repo_dir = tmp_path / "utf8-repo"
    repo_dir.mkdir()
    run_git(repo_dir, "init", "-q")
    run_git(repo_dir, "config", "user.email", "t@example.invalid")
    run_git(repo_dir, "config", "user.name", "Test")
    zh = "中文性能分析：核心指标与吞吐量验证。\n" * 40
    (repo_dir / "notes.md").write_text(zh, encoding="utf-8")
    run_git(repo_dir, "add", "notes.md")
    run_git(repo_dir, "commit", "-qm", "init")
    commit = run_git(repo_dir, "rev-parse", "HEAD").strip()
    view_desc = materialize_repo_view(repo_dir, commit, tmp_path / "repo-snap")
    scope_path = tmp_path / "utf8.scope.json"
    frozen = freeze_scope(prepared, "a" * 32, scope_path, repo_view=view_desc, max_response_bytes=4096)
    assert stat.S_IMODE(scope_path.stat().st_mode) == 0o400
    with ResourceView.load(scope_path, frozen["sha256"]) as view:
        page = view.read("repo/notes.md")
        # Redundant per-chunk hashes are stripped from model-facing read() while sha256 stays for audit/integrity.
        assert "sha256" in page
        for stripped in ("commit", "overlay_sha256", "git_object", "packet_sha256"):
            assert stripped not in page
        # Server wire encoding emits raw UTF-8 instead of 6-byte \uXXXX escapes.
        wrapped = task_mcp._client_errors(lambda: page)
        wire = wrapped()
        assert "中文性能分析" in wire and "\\u4e2d" not in wire
        assert len(wire.encode("utf-8")) <= 4096


def test_mcp_multi_literal_grep_single_pass_overlap_and_resume(scoped, tmp_path):
    _, prepared, _ = scoped
    repo_dir = tmp_path / "ml-repo"
    repo_dir.mkdir()
    run_git(repo_dir, "init", "-q")
    run_git(repo_dir, "config", "user.email", "t@example.invalid")
    run_git(repo_dir, "config", "user.name", "Test")
    # Place hits across a 64 KiB chunk boundary with differing literal lengths (short vs long) and same-offset tie.
    pad = "x" * (65536 - 5)
    body = "alpha_start\n" + pad + "foobar_boundary\n" + "BETA_END\n"
    (repo_dir / "code.py").write_text(body, encoding="utf-8")
    run_git(repo_dir, "add", "code.py")
    run_git(repo_dir, "commit", "-qm", "init")
    commit = run_git(repo_dir, "rev-parse", "HEAD").strip()
    view_desc = materialize_repo_view(repo_dir, commit, tmp_path / "ml-snap")
    scope_path = tmp_path / "ml.scope.json"
    frozen = freeze_scope(prepared, "b" * 32, scope_path, repo_view=view_desc)
    with ResourceView.load(scope_path, frozen["sha256"]) as view:
        # Validation checks
        with raises(ValueError, match="Cannot combine literal and literals"):
            view.grep(literal="alpha", literals=["beta"])
        with raises(ValueError, match="Expected a literal"):
            view.grep()
        with raises(ValueError, match="1–8"):
            view.grep(literals=[])
        with raises(ValueError, match="1–8"):
            view.grep(literals=[f"k{i}" for i in range(9)])

        # Multi-literal single pass with case-insensitive matching and overlapping same-offset needles ("foo" vs "foobar")
        res = view.grep(literals=["alpha_start", "foo", "foobar_boundary", "beta_end"], ignore_case=True)
        assert res["next_cursor"] is None
        assert len(res["hits"]) == 3
        assert [h["line"] for h in res["hits"]] == [1, 2, 3]
        assert "alpha_start" in res["hits"][0]["preview"]
        assert "foobar_boundary" in res["hits"][1]["preview"]
        assert "BETA_END" in res["hits"][2]["preview"]

        # Pagination resume with max_hits=1 produces the exact same ordered hits with zero duplicates/gaps.
        collected, cursor = [], 0
        while True:
            page = view.grep(
                literals=["alpha_start", "foo", "foobar_boundary", "beta_end"],
                ignore_case=True,
                cursor=cursor,
                max_hits=1,
            )
            collected.extend(page["hits"])
            if page["next_cursor"] is None:
                break
            cursor = page["next_cursor"]
        assert collected == res["hits"]


@mark.parametrize(
    ("literals", "payload"),
    [
        # Bug 1: ["abc", "b"] where chunk ends in "ab" and next chunk starts with "c" (at 64 KiB boundary & small chunks).
        (["abc", "b"], ("." * (65536 - 2) + "abc" + "." * 10 + "ab" + "c" + "b" + "abc").encode("utf-8")),
        # Bug 2: ["a", "abc"] straddling "a | bc" across chunk boundary and scan-budget boundaries.
        (["a", "abc"], ("." * (65536 - 1) + "abc" + "a" + "abc" + "." * 5 + "ab" + "a").encode("utf-8")),
        # Multiple overlapping lengths across chunk boundary + EOF tail.
        (["ab", "abc", "bc", "c"], ("." * (65536 - 2) + "abccba" + "abc" * 5 + "ab").encode("utf-8")),
    ],
)
def test_mcp_multi_literal_grep_chunk_boundary_equivalence(tmp_path, literals, payload):
    # Compute exact single-buffer reference: for every offset, emit longest matching literal once in ascending offset order.
    needles = [lit.encode("utf-8") for lit in literals]
    expected_offsets = []
    for off in range(len(payload)):
        matched = [len(n) for n in needles if payload.startswith(n, off)]
        if matched:
            expected_offsets.append(off)

    # Check both default response budget and tight 4096-byte response budget across scan/hit pagination matrices.
    reference_hits = None
    for resp_limit in (65_536, 4_096):
        scope_doc = seal_repo_view(
            tmp_path,
            f"boundary-{resp_limit}-{len(payload)}",
            {"data.txt": payload},
            max_response_bytes=resp_limit,
        )
        with ResourceView(scope_doc) as view:
            if resp_limit == 65_536:
                reference = view.grep(literals=literals)
                assert reference["next_cursor"] is None
                reference_hits = reference["hits"]
                assert [h["offset"] for h in reference_hits] == expected_offsets

            for max_hits, max_scan_bytes in (
                (1, 65_536),
                (1, 4_096),
                (2, 5_000),
                (100, 65_536),
                (100, 17_000),
                (1, 65_535),
                (1, 11),
            ):
                collected, cursor = [], 0
                for _ in range(10_000):
                    page = view.grep(
                        literals=literals,
                        cursor=cursor,
                        max_hits=max_hits,
                        max_scan_bytes=max_scan_bytes,
                    )
                    collected.extend(page["hits"])
                    if page["next_cursor"] is None:
                        break
                    assert page["next_cursor"] > cursor
                    cursor = page["next_cursor"]
                else:
                    pytest.fail("Pagination did not terminate")
                assert [h["offset"] for h in collected] == expected_offsets
                assert collected == reference_hits


def test_readonly_leaves_share_stable_0500_ro_cwd(scoped, monkeypatch):
    state, prepared, _ = scoped
    observed_cwds = []

    def fake_invoke(binding, role, prompt, cwd, output, *args, **kwargs):
        observed_cwds.append(cwd)
        output.mkdir(parents=True, exist_ok=True)
        result_path = output / "result.json"
        raw = dumps({"summary": "ok", "decision": "approve", "artifacts": {"response": "done"}}).encode("utf-8")
        result_path.write_bytes(raw)
        return {"status": "succeeded", "returncode": 0, "result_sha256": hashlib.sha256(raw).hexdigest()}

    monkeypatch.setattr(agents, "invoke", fake_invoke)
    for _ in range(2):
        run = agent_runs.run_input(state, "demo", Path(prepared["path"]), mode="text-only", backend="codex")
        assert run["status"] == "succeeded", run.get("error")
    assert len(observed_cwds) == 2
    assert observed_cwds[0] == observed_cwds[1] == state.root / "ro-cwd"
    assert stat.S_IMODE(observed_cwds[0].stat().st_mode) == 0o500
    assert list(observed_cwds[0].iterdir()) == []
