"""pi 1.10 native JSONL, restricted composition and workflow routing contracts."""

import json
import os
import stat
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest
from fixtures.autopilot_support import make_project, write_stub_cli
from fixtures.review_support import make_restricted_composition_prepared

from ergora._paths import DATA_ROOT
from ergora.agents import run_inspection, runs
from ergora.agents.attempts import invocation, run_admission
from ergora.agents.backend_adapters import registry
from ergora.agents.backend_adapters.base import Invocation, TokenUsage
from ergora.agents.backend_adapters.pi import PiBackend
from ergora.agents.backend_adapters.quota import classify_provider_quota_failure
from ergora.agents.mcp import server
from ergora.autopilot.attempts import _routing
from ergora.autopilot.inputs import _review_rotation
from ergora.autopilot.policy import profiles
from ergora.configuration import catalog, projects, routing, validation
from ergora.definitions import agents, workflows
from ergora.identity import canonical_sha256, sha256_bytes
from ergora.runtime.process import processes

MODEL = "google-ai-ultra/gemini-4-neon"
BINDING = {"tool": "pi", "model": MODEL, "effort": "xhigh"}
SCHEMA = agents.result_schema(["response"])
RESULT = {"summary": "Done", "artifacts": {"response": "line\u2028one"}}
READ = "mcp__ergora_task__read"
LIST = "mcp__ergora_task__list"


@pytest.fixture
def source(tmp_path, monkeypatch):
    directory = tmp_path / "profile"
    directory.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(directory))
    for name in ("auth.json", "models.json", "settings.json", "mcp.json", "AGENTS.md"):
        (directory / name).write_bytes(b"{}")
    for name in ("extensions", "sessions", "skills"):
        (directory / name).mkdir()
    return directory


def _launcher(tmp_path: Path, tools: tuple[str, ...] = ("list", "read")) -> dict:
    scope = tmp_path / "scope.json"
    doc: dict = {"kind": "task-mcp-scope", "schema_version": 1, "run_id": "a" * 32,
                 "input_digest": "b" * 64, "instance": "root/author", "tools": tools,
                 "max_response_bytes": 20 * 1024, "files": {}}
    if "query" in tools:
        doc["external_artifacts"] = {"evidence/x": {"handle": {}, "grant_root": "grant", "block_table_dir": "blocks"}}
    if "grep" in tools:
        doc["repo_view"] = {"repository": "project", "root": "repo", "files": {}, "paths": [],
                            "commit": "c" * 40, "materialization_sha256": "d" * 64}
    raw = json.dumps(doc).encode()
    scope.write_bytes(raw)
    return server.launch({"path": str(scope), "sha256": sha256_bytes(raw)}, tmp_path / "audit.jsonl")


def _request(tmp_path: Path, mode: str = "text-only", *, role: str = "inspector",
             tools: tuple[str, ...] = ("list", "read")) -> Invocation:
    protocol, cwd = tmp_path / "runs" / "protocol", tmp_path / "cwd"
    protocol.mkdir(mode=0o700, parents=True)
    cwd.mkdir()
    launcher = _launcher(tmp_path, tools) if mode == "task-mcp" else None
    return Invocation(role, "Inspect.", cwd, protocol, 10, SCHEMA, mode, launcher)


def _option(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


@pytest.mark.parametrize(("mode", "tools"), [
    ("text-only", ()), ("task-mcp", ("list", "read")), ("task-mcp", ("grep", "list", "outline", "query", "read")),
])
def test_restricted_command_only_stages_allowed_resources(tmp_path, source, mode, tools, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(tempfile, "tempdir", None)
    call = replace(_request(tmp_path, mode, tools=tools), prompt="x" * profiles.DEFAULT_MAX_PROMPT_BYTES)
    adapter = registry.for_binding(BINDING)
    assert isinstance(adapter, PiBackend)
    argv, prompt = adapter.command(call)
    directory = Path(_option(argv, "--agent-dir"))
    try:
        assert directory.parent.parent == scratch
        assert argv[:5] == ["pi", "--print", "--mode", "json", "--no-session"]
        assert (_option(argv, "--provider"), _option(argv, "--model"), _option(argv, "--thinking")) == (
            "google-ai-ultra", "gemini-4-neon", "xhigh")
        assert {"--no-extensions", "--no-skills", "--no-prompt-templates", "--no-approve",
                "--no-context-files", "--system-prompt"} <= set(argv)
        system = Path(_option(argv, "--system-prompt")).read_text(encoding="utf-8")
        assert prompt == call.prompt
        assert system.splitlines()[-1] == json.dumps(SCHEMA, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        assert adapter.task_prompt_framing_bytes(mode, list(tools)) == 0
        cwd = adapter.invocation_cwd(call)
        assert cwd not in (call.cwd, directory) and not list(cwd.iterdir())
        assert str(source) not in " ".join(argv) + prompt
        if os.name == "posix":
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
            assert stat.S_IMODE(cwd.stat().st_mode) == 0o500
        expected = {"auth.json", "models.json"}
        for name in expected:
            target = directory / name
            assert target.is_file() and not target.samefile(source / name)
            if os.name == "posix":
                assert stat.S_IMODE(target.stat().st_mode) == 0o600
        if mode == "task-mcp":
            assert "--no-builtin-tools" in argv and "--no-tools" not in argv
            assert _option(argv, "-e") == "builtin:mcp"
            assert _option(argv, "--tools").split(",") == [f"mcp__ergora_task__{name}" for name in tools]
            expected.add("mcp.json")
            assert call.task_mcp
            config = json.loads((directory / "mcp.json").read_bytes())
            assert config == {"mcpServers": {"ergora_task": {**call.task_mcp, "exposure": "hidden",
                              "toolExposure": dict.fromkeys(tools, "direct")}}}
        else:
            assert "--no-tools" in argv and not {"--tools", "-e"} & set(argv)
        assert {item.name for item in directory.iterdir()} == expected
    finally:
        adapter.cleanup_invocation(call)
    assert not directory.parent.exists() and cwd.exists() and not list(cwd.iterdir()) and (source / "auth.json").is_file()


@pytest.mark.parametrize("location", ["runs", "runs/protocol", "cwd"])
def test_reject_scratch_inside_run_storage_or_workspace(tmp_path, source, monkeypatch, location):
    call = _request(tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path / location))
    monkeypatch.setattr(tempfile, "tempdir", None)
    adapter = PiBackend(BINDING, {})
    with pytest.raises(ValueError, match="outside run storage and the workspace"):
        adapter.command(call)
    assert not list(tmp_path.rglob("ergora-pi-*"))
    assert list(tmp_path.rglob("auth.json")) == [source / "auth.json"]


def test_home_fallback_and_no_stored_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    directory = tmp_path / ".pi" / "agent"
    directory.mkdir(parents=True)
    models = b'\xef\xbb\xbf{"providers":{"example":{"baseUrl":"https://example.invalid/",}},// comment\n}'
    (directory / "models.json").write_bytes(models)
    call = _request(tmp_path)
    adapter = PiBackend({"tool": "pi", "model": "custom/org/nested-model"}, {})
    argv, _ = adapter.command(call)
    try:
        assert _option(argv, "--provider") == "custom" and _option(argv, "--model") == "org/nested-model"
        assert "--thinking" not in argv
        assert [p.name for p in Path(_option(argv, "--agent-dir")).iterdir()] == ["models.json"]
        assert (Path(_option(argv, "--agent-dir")) / "models.json").read_bytes() == models
    finally:
        adapter.cleanup_invocation(call)


@pytest.mark.parametrize("mode", ["text-only", "task-mcp"])
def test_credential_staging_rolls_back_on_invalid_profile(tmp_path, source, monkeypatch, mode):
    call = _request(tmp_path, mode)
    (source / "models.json").unlink()
    (source / "models.json").mkdir()
    directories = []
    original = tempfile.TemporaryDirectory.cleanup

    def cleanup(self):
        directories.append(Path(self.name))
        assert (directories[-1] / "agent" / "auth.json").exists()
        original(self)

    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", cleanup)
    with pytest.raises(ValueError, match="Cannot stage pi models.json"):
        PiBackend(BINDING, {}).command(call)
    assert len(directories) == 1 and not directories[0].exists()
    assert (source / "auth.json").is_file()


@pytest.mark.parametrize("mode", ["text-only", "native"])
@pytest.mark.parametrize("name", ["auth.json", "models.json"])
def test_invalid_configuration_is_rejected_without_echoing_input(tmp_path, source, name, mode):
    (source / name).write_text('{"providers":invalid-private-value}')
    with pytest.raises(ValueError, match="Cannot stage pi") as exc:
        PiBackend(BINDING, {}).command(_request(tmp_path, mode))
    assert "invalid-private-value" not in str(exc.value) and str(source) not in str(exc.value)


def test_task_mcp_rejects_untrusted_launcher_and_changed_scope(tmp_path, source):
    call = _request(tmp_path, "task-mcp")
    adapter = PiBackend(BINDING, {})
    with pytest.raises(ValueError, match="frozen Task MCP scope launcher"):
        adapter.command(replace(call, task_mcp={"command": "other"}))
    (tmp_path / "scope.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="scope (digest mismatch|identity changed)"):
        adapter.command(call)


@pytest.mark.parametrize("role", ["implementer", "reviewer", "inspector"])
def test_native_workspace_authority_and_schema(tmp_path, source, role):
    call = _request(tmp_path, "native", role=role)
    adapter = PiBackend(BINDING, {})
    argv, prompt = adapter.command(call)
    profile = Path(_option(argv, "--agent-dir"))
    try:
        assert adapter.invocation_cwd(call) == call.cwd
        assert profile != source and {item.name for item in profile.iterdir()} == {"auth.json", "models.json"}
        assert {"--no-context-files", "--no-skills", "--no-extensions", "--no-approve"} <= set(argv)
        system = Path(_option(argv, "--system-prompt")).read_text(encoding="utf-8")
        assert prompt == call.prompt and json.loads(system.splitlines()[-1]) == SCHEMA
    finally:
        adapter.cleanup_invocation(call)
    assert argv[:5] == ["pi", "--print", "--mode", "json", "--no-session"]
    assert not profile.exists() and (source / "auth.json").is_file()
    if role == "implementer":
        assert not {"--tools", "--no-tools", "--no-builtin-tools"} & set(argv)
    else:
        assert _option(argv, "--tools") == "read,grep,find,ls"
        assert {"--no-mcp", "--no-extensions"} <= set(argv)


def _assistant(*, text: str = json.dumps(RESULT, ensure_ascii=False), reason: str = "stop", **extra) -> dict:
    return {"type": "message_end", "message": {"role": "assistant", "provider": "google-ai-ultra",
            "model": "gemini-4-neon", "thinkingLevel": "xhigh", "stopReason": reason, "content": [
                {"type": "thinking", "thinking": "Not the answer"}, {"type": "text", "text": text}], **extra}}


def _lines(*events: dict) -> bytes:
    return b"".join(json.dumps(e, ensure_ascii=False).encode() + b"\n" for e in events)


def _system(*added: str, removed: tuple[str, ...] = ()) -> dict:
    return {"type": "message_end", "message": {"role": "system", "content": "",
            "toolsAdded": [{"name": name} for name in added], "toolsRemoved": [{"name": name} for name in removed]}}


def _stream(cwd: Path, *events: dict, aborted: bool = False, mcp: bool = False) -> bytes:
    if mcp:
        events = (_system(LIST, READ), *events)
    return _lines({"type": "session", "id": "test", "cwd": str(cwd.resolve())}, {"type": "agent_start"},
                  {"type": "turn_start"}, *events, {"type": "agent_end", "willRetry": False,
                  "messages": [e["message"] for e in events if e["type"] == "message_end"]},
                  {"type": "agent_settled", "aborted": aborted})


def _tool(name: str = READ, *, failed: bool = False, transport: bool = False, page: int = 1) -> list[dict]:
    call = {"type": "toolCall", "id": f"call-{page}", "name": name, "arguments": {}}
    identity = {"toolName": name, "toolCallId": call["id"]}
    payload = {"details": {} if transport else {"server": "ergora_task", "tool": name.split("__")[-1]},
               "content": [{"type": "text", "text": json.dumps({"page": page})}]}
    execution = {**payload, "structuredContent": {"content": [{"type": "text", "text": '{"page": 99}'}]}}
    return [_assistant(reason="toolUse", content=[call]),
            {"type": "tool_execution_start", **identity, "args": {}},
            {"type": "tool_execution_end", **identity, "isError": failed, "result": execution},
            {"type": "message_end", "message": {"role": "toolResult", **identity, **payload, "isError": failed}}]


@pytest.mark.parametrize("mode", ["text-only", "task-mcp", "native"])
@pytest.mark.parametrize("failure", ["success", "before-spawn", "spawn", "malformed", "timeout"])
def test_invoke_scrubs_credentials_on_every_exit(tmp_path, monkeypatch, source, failure, mode):
    adapter = PiBackend(BINDING, {})
    directories = []
    original = adapter.command

    def command(call):
        argv, prompt = original(call)
        directories.append(Path(_option(argv, "--agent-dir")))
        return argv, prompt

    def run(argv, cwd, output, *args, **kwargs):
        assert (directories[0] / "auth.json").is_file()
        if failure == "spawn":
            raise OSError("launch failed")
        output.mkdir()
        raw = _stream(cwd, _assistant(), mcp=mode == "task-mcp") if failure == "success" else b"{"
        (output / "stdout.txt").write_bytes(raw)
        return {"status": "timed_out" if failure == "timeout" else "succeeded", "returncode": 0}

    monkeypatch.setattr(registry, "for_binding", lambda *_: adapter)
    monkeypatch.setattr(adapter, "command", command)
    monkeypatch.setattr(processes, "run", run)
    args = (BINDING, "inspector", "Test", tmp_path, tmp_path / "out", 10, SCHEMA)
    launcher = _launcher(tmp_path) if mode == "task-mcp" else None
    if failure == "spawn":
        with pytest.raises(OSError, match="launch failed"):
            invocation.invoke(*args, mode=mode, task_mcp=launcher)
    else:
        result = invocation.invoke(*args, mode=mode, task_mcp=launcher, stop_requested=lambda: failure == "before-spawn")
        assert result["status"] == {"success": "succeeded", "malformed": "failed", "timeout": "timed_out",
                                    "before-spawn": "cancelled"}[failure]
        if failure == "success":
            assert json.loads(Path(result["result"]).read_bytes()) == RESULT
    assert len(directories) == 1 and not directories[0].exists()
    assert list(tmp_path.rglob("auth.json")) == [source / "auth.json"]


def test_explicit_environment_does_not_inherit_parent_login(tmp_path, monkeypatch, source):
    profile = tmp_path / "alternative"
    profile.mkdir()
    (profile / "models.json").write_bytes(b"{}")

    def run(argv, cwd, output, *args, **kwargs):
        directory = Path(_option(argv, "--agent-dir"))
        assert [item.name for item in directory.iterdir()] == ["models.json"]
        output.mkdir()
        (output / "stdout.txt").write_bytes(_stream(cwd, _assistant()))
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(processes, "run", run)
    doc = invocation.invoke(BINDING, "inspector", "Test", tmp_path, tmp_path / "out", 10, SCHEMA,
                            mode="text-only", env={"PI_CODING_AGENT_DIR": str(profile)})
    assert doc["status"] == "succeeded"
    assert (source / "auth.json").is_file()


@pytest.mark.parametrize("case", ["transient", "persistent", "cancelled", "spawn"])
def test_cleanup_failure_never_silently_leaves_a_login(tmp_path, monkeypatch, source, case):
    attempts = []
    original = tempfile.TemporaryDirectory.cleanup

    def cleanup(directory):
        attempts.append(directory)
        if len(attempts) == 1 or case != "transient":
            raise OSError("private-filesystem-detail")
        original(directory)

    def run(argv, cwd, output, *args, **kwargs):
        if case == "spawn":
            raise OSError("spawn failed")
        output.mkdir()
        (output / "stdout.txt").write_bytes(_stream(cwd, _assistant()))
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", cleanup)
    monkeypatch.setattr(processes, "run", run)

    def invoke():
        return invocation.invoke(BINDING, "inspector", "Test", tmp_path, tmp_path / "out", 10, SCHEMA,
                                 mode="text-only", stop_requested=lambda: case == "cancelled")

    try:
        if case == "spawn":
            with pytest.raises(OSError, match="spawn failed") as exc:
                invoke()
            assert "cleanup is unconfirmed" in exc.value.__notes__[0]
        else:
            result = invoke()
            assert result["status"] == {"transient": "succeeded", "persistent": "unknown", "cancelled": "cancelled"}[case]
            if case != "transient":
                assert "cleanup is unconfirmed" in result["error"] and "private-filesystem-detail" not in result["error"]
        assert len(attempts) == 2
        root = Path(attempts[0].name)
        assert not list(root.rglob("auth.json")) and not list(root.rglob("models.json"))
        assert (source / "auth.json").is_file()
    finally:
        if attempts:
            original(attempts[0])


@pytest.mark.parametrize("mode", ["native", "text-only"])
def test_failed_launch_receipt_retains_only_the_trusted_cleanup_warning(tmp_path, monkeypatch, source, mode):
    state, _, prepared = make_restricted_composition_prepared(tmp_path)(binding=BINDING)
    projects.bind_roles(state, "demo", {"reviewer": BINDING}, state.project("demo")["revision"])

    def fail_launch(*args, **kwargs):
        error = OSError("launch failed")
        error.add_note("private launch detail")
        raise error

    original = PiBackend.cleanup_invocation

    def fail_cleanup(self, call):
        original(self, call)
        raise OSError("private cleanup detail")

    monkeypatch.setattr(processes, "run", fail_launch)
    monkeypatch.setattr(PiBackend, "cleanup_invocation", fail_cleanup)
    if mode == "native":
        result = runs.run_agent(state, "demo", "reviewer", "Review.")
    else:
        result = runs.run_input(state, "demo", prepared, mode=mode)
    receipt, = run_inspection.runs(state, "demo")
    assert receipt["id"] == result["id"] and receipt["status"] == "failed"
    assert receipt["error"] == "launch failed\nAgent invocation scratch cleanup is unconfirmed"


@pytest.mark.parametrize("event", [
    {"type": "tool_execution_start", "toolName": READ},
    {"type": "message_update", "assistantMessageEvent": {"type": "toolcall_start", "toolName": "bash"}},
    {"type": "message_update", "assistantMessageEvent": {"type": "toolcall_delta", "delta": "{}"}},
    {"type": "message_update", "assistantMessageEvent": {"type": "toolcall_end", "toolCall": {"name": READ}}},
    {"type": "message_update", "assistantMessageEvent": {"type": "done", "message": _tool()[0]["message"]}},
    {"type": "message_end", "message": {"role": "system", "toolsAdded": [{"name": "read"}]}},
    {"type": "message_end", "message": {"role": "bashExecution"}},
    _assistant(reason="toolUse", content=[{"type": "toolCall", "name": "read"}]),
])
def test_text_only_rejects_even_partial_tool_activity(tmp_path, event):
    call = _request(tmp_path)
    (tmp_path / "stdout.txt").write_bytes(_stream(call.cwd, event, _assistant()))
    with pytest.raises(ValueError, match="outside the invocation grant"):
        PiBackend(BINDING, {}).read_result(tmp_path, call)


@pytest.mark.parametrize("name", ["bash", "read", "codemode", "tool_search", "mcp__other__read",
                                  "mcp__ergora_task__query", "mcp__ergora_task__read_more", "mcp_ergora_task_read"])
def test_task_mcp_rejects_every_ungranted_namespace_and_tool(tmp_path, name):
    call = _request(tmp_path, "task-mcp")
    (tmp_path / "stdout.txt").write_bytes(_stream(call.cwd, *_tool(name), _assistant(), mcp=True))
    with pytest.raises(ValueError, match="outside the invocation grant"):
        PiBackend(BINDING, {}).read_result(tmp_path, call)


@pytest.mark.parametrize("events", [
    [], [_system()], [_system(LIST)], [_system(READ)], [_system(LIST, READ), _system(removed=(READ,))],
    [_system(LIST), *_tool(), _system(READ)],
])
def test_task_mcp_rejects_silent_connection_failure_or_dropped_tools(tmp_path, events):
    call = _request(tmp_path, "task-mcp")
    (tmp_path / "stdout.txt").write_bytes(_stream(call.cwd, *events, _assistant()))
    with pytest.raises(ValueError, match="transport did not expose"):
        PiBackend(BINDING, {}).read_result(tmp_path, call)


def test_task_mcp_applies_system_tool_changes_before_each_turn(tmp_path):
    call = _request(tmp_path, "task-mcp")
    events = [_system(LIST), _system(READ), *_tool(), _system(READ, removed=(READ,)), _assistant()]
    (tmp_path / "stdout.txt").write_bytes(_stream(call.cwd, *events))
    assert PiBackend(BINDING, {}).read_result(tmp_path, call) == RESULT


def test_task_mcp_accepts_a_tool_name_delivered_after_the_first_delta(tmp_path):
    call = _request(tmp_path, "task-mcp")
    events = _tool()
    updates = [{"type": "message_update", "assistantMessageEvent": {"contentIndex": 0, **part}} for part in (
        {"type": "toolcall_start", "id": "call-1", "toolName": ""},
        {"type": "toolcall_delta", "delta": "{}"},
        {"type": "toolcall_end", "toolCall": events[0]["message"]["content"][0]},
    )]
    (tmp_path / "stdout.txt").write_bytes(_stream(call.cwd, *updates, *events, _assistant(), mcp=True))
    assert PiBackend(BINDING, {}).read_result(tmp_path, call) == RESULT


@pytest.mark.parametrize(("mode", "name", "success"), [
    ("native", "read", True), ("task-mcp", "read", False), ("text-only", READ, False),
])
def test_read_tracking_only_credits_the_current_mode(tmp_path, monkeypatch, source, mode, name, success):
    call = _request(tmp_path, mode)

    def run(argv, cwd, output, *args, **kwargs):
        output.mkdir()
        (output / "stdout.txt").write_bytes(_stream(cwd, *_tool(name), _assistant(), mcp=mode == "task-mcp"))
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(processes, "run", run)
    doc = invocation.invoke(BINDING, call.role, call.prompt, call.cwd, tmp_path / "out", 10, SCHEMA,
                            mode=mode, task_mcp=call.task_mcp)
    assert doc["status"] == ("succeeded" if success else "failed")
    assert doc["stage_timing"]["events"]["successful_reads"] == int(success)


@pytest.mark.parametrize("case", ["undeclared", "unfinished", "missing-result", "nested", "wrong-result",
                                  "bad-server", "wrong-execution", "wrong-status", "hidden-tool"])
def test_task_mcp_audits_the_entire_execution_even_after_a_granted_call(tmp_path, case):
    call = _request(tmp_path, "task-mcp")
    tools = _tool()
    if case == "undeclared":
        tools.pop(0)
    elif case == "unfinished":
        tools = tools[:1]
    elif case == "missing-result":
        tools.pop()
    elif case == "nested":
        tools[-1]["message"]["nestedCalls"] = {"calls": [{"name": "bash"}], "complete": True}
    elif case == "wrong-result":
        tools[-1]["message"]["toolCallId"] = "other"
    elif case == "bad-server":
        tools[2]["result"]["details"]["server"] = "other"
    elif case == "wrong-execution":
        tools[1]["toolName"] = "bash"
    elif case == "wrong-status":
        tools[-1]["message"]["isError"] = True
    elif case == "hidden-tool":
        tools.append({"type": "turn_end", "message": _tool("write")[0]["message"]})
    (tmp_path / "stdout.txt").write_bytes(_stream(call.cwd, *tools, _assistant(), mcp=True))
    with pytest.raises(ValueError, match="transport|tool execution|outside the invocation grant"):
        PiBackend(BINDING, {}).read_result(tmp_path, call)


@pytest.mark.parametrize("case", ["transport", "missing-end", "different-id", "truncated", "server-error"])
def test_task_mcp_transport_cannot_be_hidden_by_a_valid_answer(tmp_path, case):
    call = _request(tmp_path, "task-mcp")
    tools = _tool(failed=case in ("transport", "server-error"), transport=case == "transport")
    if case == "missing-end":
        del tools[2]
    elif case == "different-id":
        tools[2]["toolCallId"] = "different"
    elif case == "truncated":
        tools[2]["result"]["details"]["fullOutputPath"] = "truncated.txt"
    (tmp_path / "stdout.txt").write_bytes(_stream(call.cwd, *tools, _assistant(), mcp=True))
    adapter = PiBackend(BINDING, {})
    if case == "server-error":
        assert adapter.read_result(tmp_path, call) == RESULT
        assert not adapter.delivered_task_mcp_read_digests(tmp_path, {})
    else:
        with pytest.raises(ValueError, match="transport|tool execution"):
            adapter.read_result(tmp_path, call)


@pytest.mark.skipif(os.name != "posix", reason="Uses a POSIX executable test fixture")
def test_invocation_counts_execution_once_and_verifies_model_facing_bytes(tmp_path, monkeypatch, source):
    call = _request(tmp_path, "task-mcp")
    events = [*_tool(LIST, page=2), *_tool(failed=True, page=3), *_tool(), _assistant()]
    raw = _stream(call.cwd, *events, mcp=True)
    write_stub_cli(tmp_path, "pi", "import os, sys\n"
                   f"sys.stdout.buffer.write({raw!r}.replace({str(call.cwd).encode()!r}, os.getcwdb()))")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    progress = []
    output = tmp_path / "out"
    doc = invocation.invoke(BINDING, call.role, call.prompt, call.cwd, output, 10, SCHEMA, mode=call.mode,
                            task_mcp=call.task_mcp, on_progress=progress.append)
    assert doc["status"] == "succeeded"
    counts = doc["stage_timing"]["events"]
    assert (counts["successful_reads"], counts["successful_lists"], counts["failed_reads"], counts["in_progress_reads"]) == (1, 1, 1, 0)
    assert counts["terminal_event"]["type"] == "agent_settled"
    assert doc["stage_timing"]["stages"]["last_successful_read"]["server"] == "ergora_task"
    assert any(p["kind"] == "provider_progress" and p["successful_reads"] == 1 for p in progress)
    adapter = PiBackend(BINDING, {})
    assert adapter.max_task_mcp_response_bytes() == 20 * 1024
    expected = doc["telemetry"]["source_sha256"]
    assert adapter.delivered_task_mcp_read_digests(output, {}, expected_sha256=expected) == {canonical_sha256({"page": 1})}
    interrupted = _stream(call.cwd, *_tool(), *_tool(page=4)[:3], mcp=True).split(b'{"type": "agent_end"')[0] + b'{"type":'
    (output / "stdout.txt").write_bytes(interrupted)
    assert adapter.delivered_task_mcp_read_digests(output, {}, interrupted=True) == {canonical_sha256({"page": 1})}
    with pytest.raises(ValueError, match="differs from the original"):
        adapter.delivered_task_mcp_read_digests(output, {}, expected_sha256=expected, interrupted=True)
    command = json.loads((tmp_path / "out.protocol" / "command.json").read_bytes())
    assert not Path(_option(command, "--agent-dir")).exists()


def test_usage_sums_completed_assistant_messages_without_delta_or_turn_double_counting():
    first = _assistant(reason="toolUse", usage={"input": 10, "cacheRead": 2, "cacheWrite": 3,
                                              "output": 5, "reasoning": 2, "totalTokens": 20})
    last = _assistant(usage={"input": 7, "cacheRead": 20, "cacheWrite": 0,
                             "output": 9, "reasoning": 5, "totalTokens": 36})
    raw = _lines({"type": "message_update", "usage": first["message"]["usage"]}, first,
                 {"type": "turn_end", "message": first["message"]},
                 {"type": "tool_execution_end", "result": {"usage": {"input": 100}}},
                 last, {"type": "agent_end", "messages": [first["message"], last["message"]]})
    metrics = PiBackend.provider_metrics(raw)
    assert metrics.observed_model_id == "gemini-4-neon"
    assert metrics.usage == TokenUsage(17, 22, 14, False)
    assert metrics.total_tokens == 56
    assert metrics.normalized_tokens() == {
        "total_input_tokens": 42, "uncached_input_tokens": 17, "cache_read_tokens": 22, "cache_write_tokens": 3, "output_tokens": 14,
        "visible_output_tokens": 7, "reasoning_tokens": 7, "total_tokens": 56, "normalized_total": 56,
    }


def test_usage_includes_summaries_and_nested_inference_and_reports_observed_model():
    usage = {"input": 3, "output": 1, "cacheRead": 1, "cacheWrite": 0, "totalTokens": 5}
    assistant = _assistant(usage=usage, responseModel="concrete-snapshot")
    summary = {"type": "compaction_end", "reason": "threshold", "willRetry": False, "aborted": False,
               "result": {"tokensBefore": 10000, "estimatedTokensAfter": 2000, "usage": usage}}
    tool = {"type": "message_end", "message": {"role": "toolResult", "usage": usage}}
    metrics = PiBackend.provider_metrics(_lines(assistant, summary, tool))
    assert metrics.observed_model_id == "concrete-snapshot"
    assert metrics.usage == TokenUsage(9, 3, 3, False) and metrics.total_tokens == 15
    assert PiBackend.provider_metrics(_lines(assistant, _assistant(usage=usage))).observed_model_id is None
    del summary["result"]["usage"]
    assert PiBackend.provider_metrics(_lines(assistant, summary)).total_tokens is None


@pytest.mark.parametrize("missing", [None, {}, {"input": 0, "cacheRead": 0, "cacheWrite": 0, "output": 0, "totalTokens": 0}])
def test_unreported_or_incomplete_usage_never_becomes_zero_or_a_partial_total(missing):
    raw = _lines(_assistant(usage={"input": 1, "output": 2, "totalTokens": 3}), _assistant(usage=missing))
    metrics = PiBackend.provider_metrics(raw)
    assert metrics.usage == TokenUsage() and metrics.total_tokens is None
    partial = PiBackend.provider_metrics(_lines(_assistant(usage={"input": 17})))
    assert partial.usage == TokenUsage(17, None, None, False) and partial.total_tokens is None
    # Mixed-completeness cacheWrite across messages must never silently drop known cacheWrite tokens
    # and publish an undercounted total_input_tokens.
    mixed_cache = PiBackend.provider_metrics(_lines(
        _assistant(reason="toolUse", usage={"input": 10, "cacheRead": 2, "cacheWrite": 3, "output": 5, "totalTokens": 20}),
        _assistant(usage={"input": 7, "cacheRead": 20, "output": 9, "totalTokens": 36}),
    ))
    assert mixed_cache.cache_tokens_incomplete is True
    assert mixed_cache.cache_write_tokens is None
    assert mixed_cache.normalized_tokens()["total_input_tokens"] is None
    with pytest.raises(ValueError, match="counter"):
        PiBackend.provider_metrics(_lines(_assistant(usage={"input": False})))


@pytest.mark.parametrize("case", ["error", "aborted", "length", "pending", "deferred", "toolUse", "empty",
                                  "session-abort", "unsettled", "missing", "trailing", "wrong-cwd"])
def test_structured_and_plain_calls_require_a_complete_successful_response(tmp_path, case):
    call = _request(tmp_path)
    messages = [] if case == "missing" else [_assistant(text="" if case == "empty" else "{}",
        reason=case if case in ("error", "aborted", "length", "pending", "deferred", "toolUse") else "stop")]
    raw = _stream(tmp_path if case == "wrong-cwd" else call.cwd, *messages, aborted=case == "session-abort")
    if case == "unsettled":
        raw = raw.rsplit(b"\n", 2)[0] + b"\n"
    elif case == "trailing":
        raw += _lines(_assistant())
    (tmp_path / "stdout.txt").write_bytes(raw)
    adapter = PiBackend(BINDING, {})
    for method in (adapter.read_result, adapter.validate_native_completion):
        with pytest.raises(ValueError, match="terminal|response|session|working directory"):
            method(tmp_path, call)


@pytest.mark.parametrize("change", [{"provider": "other"}, {"model": "other"}, {"thinkingLevel": "high"},
                                     {"thinkingLevel": None}])
def test_clamped_effort_or_changed_model_is_not_an_admitted_turn(tmp_path, change):
    call = _request(tmp_path, "task-mcp")
    events = _tool()
    events[0]["message"].update(change)
    output = tmp_path / "stdout.txt"
    adapter = PiBackend(BINDING, {})
    for turns in ([*events, _assistant()], [_assistant(**change)]):
        output.write_bytes(_stream(call.cwd, *turns, mcp=True))
        with pytest.raises(ValueError, match="provider or model|thinking level"):
            adapter.read_result(tmp_path, call)
    if "thinkingLevel" in change:
        assert PiBackend({"tool": "pi", "model": MODEL}, {}).read_result(tmp_path, call) == RESULT


@pytest.mark.parametrize("content", [None, {}, [None], [{"type": "text"}], [{"type": "text", "text": []}]])
def test_malformed_native_response_fails_as_a_decode_error(tmp_path, content):
    call = _request(tmp_path, "native", role="implementer")
    (tmp_path / "stdout.txt").write_bytes(_stream(call.cwd, _assistant(content=content)))
    with pytest.raises(ValueError, match="Invalid pi"):
        PiBackend(BINDING, {}).validate_native_completion(tmp_path, call)


@pytest.mark.parametrize("text", ['\x60\x60\x60json\n{}\n\x60\x60\x60', 'prefix {}', '{"a":1,"a":2}', '{"a":NaN}', '{}{}', '[]', 'null'])
def test_strict_json_contract(tmp_path, text):
    call = _request(tmp_path)
    (tmp_path / "stdout.txt").write_bytes(_stream(call.cwd, _assistant(text=text)))
    with pytest.raises(ValueError, match="Expecting|Duplicate|Non-finite|Extra data|JSON object"):
        PiBackend(BINDING, {}).read_result(tmp_path, call)


def test_provider_quota_only_uses_provider_diagnostics_and_honors_successful_retry(tmp_path):
    call = _request(tmp_path)
    adapter = PiBackend(BINDING, {})
    failure = _assistant(reason="error", errorMessage="429 Too Many Requests")
    output = tmp_path / "stdout.txt"
    output.write_bytes(_stream(call.cwd, failure))
    document = {"status": "failed", "returncode": 0}
    quota = classify_provider_quota_failure(adapter, document, tmp_path, call)
    assert quota and quota["backend"] == "pi" and quota["signal"] == "rate_limit_exceeded"
    assert not adapter.provider_completed_turn(tmp_path, call)
    output.write_bytes(_stream(call.cwd, failure, {"type": "auto_retry_start", "errorMessage": "429 Too Many Requests"},
                               _assistant(), {"type": "auto_retry_end", "success": True}))
    assert adapter.provider_error_records(tmp_path, call)
    assert not adapter.provider_terminal_error_records(tmp_path, call)
    assert adapter.provider_completed_turn(tmp_path, call)
    assert adapter.read_result(tmp_path, call) == RESULT
    assert not classify_provider_quota_failure(adapter, document, tmp_path, call)
    # A 429 retry that subsequently truncates with stopReason=="length" must keep the length failure
    # rather than clearing it on auto_retry_end(success=True) and misclassifying as quota exhaustion.
    output.write_bytes(_stream(call.cwd, failure, {"type": "auto_retry_start", "errorMessage": "429 Too Many Requests"},
                               _assistant(reason="length"), {"type": "auto_retry_end", "success": True}))
    assert adapter.provider_terminal_error_records(tmp_path, call) == [{"message": "length"}]
    assert not adapter.provider_completed_turn(tmp_path, call)
    assert not classify_provider_quota_failure(adapter, document, tmp_path, call)
    output.write_bytes(_stream(call.cwd, _assistant(reason="aborted", text="quota exceeded")))
    assert not classify_provider_quota_failure(adapter, document, tmp_path, call)
    ultra_msg = (
        "429 You've reached your monthly Google AI Ultra allowance in third-party apps. "
        "Switch to a Gemini API key (https://aistudio.google.com/apikey) or wait for it to reset."
    )
    output.write_bytes(_stream(call.cwd, _assistant(reason="error", errorMessage=ultra_msg)))
    ultra = classify_provider_quota_failure(adapter, document, tmp_path, call)
    assert ultra and ultra["signal"] == "usage_limit"
    output.write_bytes(_stream(call.cwd, _assistant(reason="error", errorMessage="402 Your prepayment credits are depleted.")))
    depleted = classify_provider_quota_failure(adapter, document, tmp_path, call)
    assert depleted and depleted["signal"] == "quota_exceeded"
    output.write_bytes(_stream(call.cwd, _assistant(reason="error", errorMessage="You reached your retry limit.")))
    assert not classify_provider_quota_failure(adapter, document, tmp_path, call)
    output.write_bytes(_stream(call.cwd, _assistant(reason="error", errorMessage="You reached your monthly Google Drive storage limit.")))
    assert not classify_provider_quota_failure(adapter, document, tmp_path, call)


@pytest.mark.parametrize("reason", ["error", "length"])
@pytest.mark.parametrize("recovery", ["complete", "missing-answer", "aborted", "threshold", "transport"])
def test_overflow_recovery_requires_confirmed_compaction_and_a_new_answer(tmp_path, reason, recovery):
    call = _request(tmp_path)
    adapter = PiBackend(BINDING, {})
    failed = _assistant(reason=reason, errorMessage="context overflow")
    events = [failed, {"type": "agent_end", "messages": [failed["message"]], "willRetry": False},
              {"type": "compaction_start", "reason": "overflow"},
              {"type": "compaction_end", "reason": "threshold" if recovery == "threshold" else "overflow",
               "aborted": recovery == "aborted", "willRetry": recovery != "threshold", "result": {"summary": "short"}}]
    if recovery == "transport":
        events.insert(0, {"type": "error", "message": "transport failed"})
    if recovery != "missing-answer":
        events.extend([{"type": "agent_start"}, {"type": "turn_start"}, _assistant()])
    (tmp_path / "stdout.txt").write_bytes(_stream(call.cwd, *events))
    assert adapter.provider_completed_turn(tmp_path, call) == (recovery == "complete")
    if recovery == "complete":
        assert not adapter.provider_terminal_error_records(tmp_path, call)
        assert adapter.read_result(tmp_path, call) == RESULT
    else:
        with pytest.raises(ValueError, match="terminal"):
            adapter.read_result(tmp_path, call)


def test_pi_role_matrix_model_catalog_and_definition_floor(tmp_path, monkeypatch):
    for role in catalog.ROLE_CAPABILITIES:
        invocation.validate_binding(role, BINDING, formal=True)
    assert routing.parse_role_spec(f"reviewer=pi:{MODEL}:xhigh") == ("reviewer", BINDING)
    catalog_view = routing.model_catalog()
    registry.enrich_model_catalog(catalog_view)
    pi = catalog_view["pi"]
    assert pi["invocation_modes"] == ["native", "text-only", "task-mcp"]
    assert pi["suggested_models"] == [MODEL, "google-ai-ultra/gemini-4-carbon",
                                      "google-ai-ultra/gemini-4-hydrogen", "google-ai-ultra/gemini-3.5-flash-lite"]
    assert pi["effort_choices"] == ["low", "medium", "high", "xhigh", "max"]
    assert catalog.binding_effort(BINDING) == "xhigh"
    invocation.validate_binding("inspector", {"tool": "pi", "model": "custom/org/new-model:free"})
    for suffix, settings in (("", {}), (":high", {"effort": "high"})):
        assert routing.parse_role_spec(f"reviewer=pi:custom/org/new-model:free{suffix}") == (
            "reviewer", {"tool": "pi", "model": "custom/org/new-model:free", **settings})
    minimum_spec = validation.AGENT_DEFINITION["properties"]["invocation_minimum"]
    validation.validate(BINDING, {**minimum_spec, "$defs": validation.AGENT_DEFINITION["$defs"]}, "pi minimum")
    catalog.validate_agent_minimum({**BINDING, "effort": "max"}, BINDING)
    adapter = registry.for_binding(BINDING)
    monkeypatch.setattr(processes, "resolve_program", lambda program, cwd: program)
    assert adapter.probe_commands(tmp_path) == [("version", ["pi", "--version"])]
    assert adapter.composition_policy("task-mcp")["capabilities"]["task_mcp"]["status"] == "enforced"
    assert adapter.composition_policy("text-only")["capabilities"]["workspace_read"]["status"] == "unsupported"
    with pytest.raises(ValueError, match="does not support"):
        adapter.check_mode("workspace-task-mcp")


@pytest.mark.parametrize("model", ["unqualified", "/model", "provider/", "-x/model", "provider/--no-tools",
                                   "provider/with space", "provider/line\n", "provider/null\x00"])
def test_binding_requires_an_explicit_provider_and_model(model):
    with pytest.raises(ValueError, match="binding"):
        invocation.validate_binding("reviewer", {**BINDING, "model": model})


@pytest.mark.parametrize(("preset", "leaf", "expected_model", "floor", "below_floor"), [
    ("engineering-review", "architecture", "gemini-4-neon-high", "high", "medium"),
    ("ergora-design-council", "reliability", "gemini-4-neon-xhigh", "xhigh", "high"),
    ("training-optimization-loop", "review", "gemini-4-neon-high", "high", "medium"),
    ("training-optimization-fork", "propose", "gemini-4-neon-xhigh", "xhigh", "high"),
    ("template-forge", "adversarial-stress-auditor", "gemini-4-neon-xhigh", "xhigh", "high"),
    ("troubleshoot-loop", "review/structure-and-quality", "gemini-4-neon-high", "high", "medium"),
    ("evidence-report", "author", "gemini-4-neon-high", "high", "medium"),
])
def test_pi_admission_on_bundled_gemini_leaves_preserves_switch_and_effort_floor(
    tmp_path, preset, leaf, expected_model, floor, below_floor,
):
    state, _ = make_project(tmp_path)
    root = workflows.install_preset(state, preset)["root"]
    workflow = workflows.get(state, root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": workflow["permissions"], "limits": workflow["limits"]}
    source = tmp_path / "input"
    workflows.prepare_input(state.root, root["id"], root["version"], "root/" + leaf, grant,
                            b"Check the supplied evidence.", source, 1_000_000)
    config = profiles.normalize_config({"project": "demo-proj", "workflow": preset, "goal": "Review",
        "routing": {"node_overrides": {"root/" + leaf: {"backend": "pi", "model": MODEL, "effort": "xhigh"}}}})
    preview = workflows.preview(state.root, root["id"], root["version"], grant)
    role = next(node["role"] for node in preview["instances"] if node["path"] == "root/" + leaf)
    route = _routing.routing_for_leaf(config["routing"], role, leaf_path="root/" + leaf)
    route["reason"] = route.pop("backend_reason")
    doc = run_admission.check_input(state, "demo-proj", source, mode="text-only", **route)
    assert doc["requested_binding"]["model"] == expected_model
    assert doc["binding"] == BINDING and doc["effective_effort"] == "xhigh" and doc["provider_switch_authorized"]
    with pytest.raises(ValueError, match=f"at least {floor}"):
        run_admission.check_input(state, "demo-proj", source, mode="text-only", **{**route, "effort": below_floor})
    with pytest.raises(ValueError, match="allow-provider-switch"):
        run_admission.check_input(state, "demo-proj", source, mode="text-only", **{**route, "allow_provider_switch": False})


def test_pi_review_rotation_uses_model_family_and_declared_floor():
    agent = DATA_ROOT / "presets" / "agents" / "ergora-review-triage-reviewer" / "agent.json"
    minimum = json.loads(agent.read_bytes())["invocation_minimum"]
    catalog.validate_agent_minimum({**BINDING, "effort": "high"}, minimum, allow_provider_switch=True)
    catalog.validate_agent_minimum({**BINDING, "effort": "xhigh"}, minimum, allow_provider_switch=True)
    with pytest.raises(ValueError, match="at least high"):
        catalog.validate_agent_minimum({**BINDING, "effort": "medium"}, minimum, allow_provider_switch=True)
    gpt = {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "high"}
    graph = {"instances": [{"kind": "agent", "role": "reviewer", "path": f"root/{index}",
                            "backend_request": binding, "invocation_minimum": binding}
                           for index, binding in enumerate([BINDING, {**gpt, "reasoning_effort": "xhigh"}])]}
    config = {"routing": {"swap_review_models": True, "allowed_backends": ["pi", "codex"]}}
    active, = _review_rotation.rotate_review_models(config, graph)
    assert active["axes"]["root/1"]["to"] == "gemini"
    assert config["routing"]["node_overrides"]["root/1"] == {"backend": "pi", "model": MODEL, "effort": "xhigh"}
    assert not _review_rotation.achieved_rotation(
        {"effective_backend": "antigravity-cli", "effective_model": "gemini-4-neon-xhigh"},
        {"effective_backend": "pi", "effective_model": MODEL})


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode/symlink anchor test")
def test_pi_readonly_cwd_anchor_stability_and_unsafe_fallback(tmp_path, source, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(tempfile, "tempdir", None)
    adapter = PiBackend(BINDING, {})

    # 1. Two sequential invocations share the exact same stable 0o500 anchor.
    call1 = _request(tmp_path, "text-only")
    call2 = replace(call1, protocol=tmp_path / "runs" / "protocol2")
    call2.protocol.mkdir(mode=0o700, parents=True)
    adapter.command(call1)
    cwd1 = adapter.invocation_cwd(call1)
    adapter.cleanup_invocation(call1)
    adapter.command(call2)
    cwd2 = adapter.invocation_cwd(call2)
    adapter.cleanup_invocation(call2)
    assert cwd1 == cwd2 == scratch / f"ergora-pi-ro-cwd-{os.getuid()}"
    assert stat.S_IMODE(cwd1.stat().st_mode) == 0o500

    # 2. If the shared anchor is non-empty, fall back cleanly to a private 0o500 dir inside TemporaryDirectory.
    cwd1.chmod(0o700)
    (cwd1 / "dirty.txt").write_text("x", encoding="utf-8")
    call3 = replace(call1, protocol=tmp_path / "runs" / "protocol3")
    call3.protocol.mkdir(mode=0o700, parents=True)
    adapter.command(call3)
    try:
        fallback_cwd = adapter.invocation_cwd(call3)
        assert fallback_cwd != cwd1 and fallback_cwd.parent.parent == scratch
        assert stat.S_IMODE(fallback_cwd.stat().st_mode) == 0o500
        assert list(fallback_cwd.iterdir()) == []
    finally:
        adapter.cleanup_invocation(call3)
    assert not fallback_cwd.exists()

    # 3. If the shared anchor is replaced by a symlink, never follow or reuse it.
    (cwd1 / "dirty.txt").unlink()
    cwd1.rmdir()
    decoy = tmp_path / "decoy-dir"
    decoy.mkdir()
    cwd1.symlink_to(decoy, target_is_directory=True)
    call4 = replace(call1, protocol=tmp_path / "runs" / "protocol4")
    call4.protocol.mkdir(mode=0o700, parents=True)
    adapter.command(call4)
    try:
        symlink_fallback = adapter.invocation_cwd(call4)
        assert symlink_fallback not in (cwd1, decoy)
        assert stat.S_IMODE(symlink_fallback.stat().st_mode) == 0o500
    finally:
        adapter.cleanup_invocation(call4)
    assert not symlink_fallback.exists()
