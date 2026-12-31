"""Regression tests for DEFECT-BENCH-03/04/06 backend gates and CLI file-path UX."""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ergora.agents.attempts import invocation as agents
from ergora.agents.backend_adapters import antigravity
from ergora.agents.backend_adapters import registry as agent_backends
from ergora.agents.backend_adapters.registry import Invocation
from ergora.configuration import catalog as components
from ergora.definitions import agents as agent_definitions
from ergora.interfaces import cli
from ergora.runtime import landlock

_VALID_AGY_RULE_RE = re.compile(
    r"^(command|read_file|write_file|read_url|mcp|execute_url|download_url|unsandboxed)\s*\(.*\)$"
)


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity restricted modes require Linux or WSL2")
@pytest.mark.parametrize("mode", ["text-only", "task-mcp"])
@pytest.mark.parametrize("size", [24, 190_000, 190_001])
def test_antigravity_restricted_command_checks_complete_utf8_prompt_before_setup(tmp_path, monkeypatch, mode, size):
    cwd = tmp_path / "cwd"
    protocol = tmp_path / "protocol"
    cwd.mkdir()
    protocol.mkdir()
    prompt = "验" * (size // 3) + "x" * (size % 3)
    assert len(prompt.encode("utf-8")) == size
    request = Invocation("reviewer", prompt, cwd, protocol, 30, None, mode=mode)
    adapter = agent_backends.for_binding({"tool": "antigravity-cli"})
    scoped_calls = []

    def prepare_task_mcp(self, request, argv):
        scoped_calls.append(request)
        return argv

    monkeypatch.setattr(antigravity.AntigravityBackend, "_prepare_task_mcp", prepare_task_mcp)
    if size > 190_000:
        with pytest.raises(ValueError, match="190,001 UTF-8 bytes.*190,000.*reprepare"):
            adapter.command(request)
        assert not scoped_calls and not list(cwd.iterdir()) and not list(protocol.iterdir())
    else:
        _, stdin = adapter.command(request)
        content = json.loads(stdin)["message"]["content"]
        assert content.partition("\n\n")[2].encode("utf-8") == prompt.encode("utf-8")
        assert scoped_calls == ([] if mode == "text-only" else [request])


def test_antigravity_effort_gate_uses_catalog_ssot_and_rejects_invalid_values(tmp_path):
    protocol = tmp_path / "protocol"
    protocol.mkdir()
    configured_efforts = tuple(components.COMPONENTS["antigravity-cli"]["configuration"]["properties"]["effort"]["enum"])
    assert "low" in configured_efforts and "xhigh" in configured_efforts

    # Omitted effort stays valid and emits no --effort flag.
    omitted = agent_backends.for_binding({"tool": "antigravity-cli"})
    if sys.platform == "linux":
        omitted.check_invocation()
    omitted_argv, _ = omitted.command(Invocation("reviewer", "Inspect.", tmp_path, protocol, 30, None))
    assert "--effort" not in omitted_argv

    for effort in configured_efforts:
        adapter = agent_backends.for_binding({"tool": "antigravity-cli", "effort": effort})
        if sys.platform == "linux":
            adapter.check_invocation()
        argv, _ = adapter.command(Invocation("reviewer", "Inspect diff.", tmp_path, protocol, 30, None))
        assert "--effort" in argv
        assert argv[argv.index("--effort") + 1] == effort

    for bad_effort in ("ultra", "ultracode", "", None, 42):
        adapter = agent_backends.for_binding({"tool": "antigravity-cli", "effort": bad_effort})
        if sys.platform == "linux":
            with pytest.raises(ValueError, match=re.escape(repr(bad_effort))):
                adapter.check_invocation()
        with pytest.raises(ValueError, match=re.escape(repr(bad_effort))):
            adapter.command(Invocation("reviewer", "Inspect diff.", tmp_path, protocol, 30, None))


def test_antigravity_command_refuses_a_nonstring_model_before_setting_up_the_call(tmp_path):
    adapter = agent_backends.for_binding({"tool": "antigravity-cli", "model": 42})
    request = Invocation("reviewer", "Inspect.", tmp_path, tmp_path / "protocol", 30, None, mode="text-only")
    with pytest.raises(ValueError, match="non-empty string"):
        adapter.command(request)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "model, effort, expected_effort",
    [
        ("gemini-4-neon-xhigh", "high", "xhigh"),
        ("gemini-4-hydrogen-medium", "high", "medium"),
        ("gemini-4-carbon-high", "medium", "high"),
    ],
)
def test_antigravity_command_rejects_conflicting_native_model_effort(tmp_path, model, effort, expected_effort):
    adapter = agent_backends.for_binding({"tool": "antigravity-cli", "model": model, "effort": effort})
    cwd, protocol = tmp_path / "cwd", tmp_path / "protocol"
    cwd.mkdir()
    protocol.mkdir()
    request = Invocation("reviewer", "Inspect.", cwd, protocol, 30, None, mode="text-only")
    error = re.escape(f"Antigravity model {model!r} conflicts with --effort={effort}. Use --effort={expected_effort}")

    with pytest.raises(ValueError, match=error):
        adapter.command(request)

    assert list(cwd.iterdir()) == []
    assert list(protocol.iterdir()) == []


@pytest.mark.parametrize(
    "model, effort, expect_effort_flag",
    [
        ("gemini-4-neon-xhigh", "xhigh", False),
        ("gemini-4-neon-xhigh", None, False),
        ("gemini-4-neon", "high", True),
        ("gemini-2.5-pro", "high", True),
        ("private-provider:gemini-4-neon-xhigh", "high", True),
        ("gemini-4-carbon-xhigh", "high", True),
    ],
)
def test_antigravity_command_preserves_model_and_matching_or_omitted_effort(
    tmp_path, model, effort, expect_effort_flag,
):
    binding = {"tool": "antigravity-cli", "model": model}
    if effort is not None:
        binding["effort"] = effort
    adapter = agent_backends.for_binding(binding)
    if sys.platform == "linux":
        adapter.check_invocation()
    argv, _ = adapter.command(Invocation("reviewer", "Inspect.", tmp_path, tmp_path / "protocol", 30, None))

    assert f"--model={model}" in argv
    if not expect_effort_flag:
        assert "--effort" not in argv
    else:
        assert argv[argv.index("--effort") + 1] == effort


@pytest.mark.skipif(sys.platform != "linux", reason="Native CLI adapters require Linux")
def test_antigravity_text_only_enforces_pre_tool_hook_and_prefixes_transport_prompt(tmp_path):
    cwd_text = tmp_path / "cwd-text"
    cwd_text.mkdir()
    proto_text = tmp_path / "proto-text"
    proto_text.mkdir()
    adapter = agent_backends.for_binding({"tool": "antigravity-cli", "effort": "xhigh"})
    policy = adapter.composition_policy("text-only")
    assert "PreToolUse" in policy["model_tools"]
    assert "permissions.deny" in policy["model_tools"]
    assert "fail-closed post-run stream audit" in policy["model_tools"]
    assert "--settings" in policy["ambient_configuration"]

    original_prompt = "Check candidate patch.\r\n材料 ✨\n"
    text_argv, text_stdin = adapter.command(
        Invocation("reviewer", original_prompt, cwd_text, proto_text, 30, None, mode="text-only")
    )
    assert "--disable-slash-commands" in text_argv
    assert "--mode" not in text_argv
    assert "--settings" in text_argv
    settings = json.loads(text_argv[text_argv.index("--settings") + 1])
    deny = settings["permissions"]["deny"]
    assert all(_VALID_AGY_RULE_RE.match(rule) for rule in deny), deny
    assert {
        "command(*)",
        "read_file(*)",
        "read_file(/)",
        "write_file(*)",
        "write_file(/)",
        "mcp(*)",
        "read_url(*)",
        "download_url(*)",
        "execute_url(*)",
        "unsandboxed(*)",
    } <= set(deny)
    notice, separator, task = json.loads(text_stdin)["message"]["content"].partition("\n\n")
    assert separator == "\n\n"
    assert "No external tools are callable" in notice
    assert "Do not attempt to call tools" in notice
    assert "JSON" not in notice
    assert task == original_prompt

    # Verify generated .agents/hooks.json and execute the actual PreToolUse hook fail-closed.
    hooks_path = cwd_text / ".agents" / "hooks.json"
    hooks_doc = json.loads(hooks_path.read_text(encoding="utf-8"))
    hook_cmd = hooks_doc["ergora-text-only-deny"]["PreToolUse"][0]["hooks"][0]["command"]
    assert hooks_doc["ergora-text-only-deny"]["PreToolUse"][0]["matcher"] == "*"
    hook_argv = shlex.split(hook_cmd)
    assert hook_argv[:3] == [sys.executable, "-I", "-B"]
    for tool_name, expected in (
        ("finish", "allow"),
        ("search_web", "deny"),
        ("invoke_subagent", "deny"),
        ("read_file", "deny"),
        ("write_file", "deny"),
        ("run_command", "deny"),
        ("read_url_content", "deny"),
    ):
        proc = subprocess.run(
            hook_argv,
            input=json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": tool_name}}),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        assert json.loads(proc.stdout)["decision"] == expected, (tool_name, proc.stdout)
    for raw_payload in (
        "{not-json",
        "null",
        "[]",
        json.dumps({"toolCall": "run_command"}),
        json.dumps({"toolCall": {"name": 123}}),
        json.dumps({"toolCall": {"name": " finish "}}),
        json.dumps({"toolCall": {"name": ""}}),
    ):
        denied = subprocess.run(hook_argv, input=raw_payload, text=True, capture_output=True, check=True, timeout=10)
        assert denied.returncode == 0
        assert json.loads(denied.stdout)["decision"] == "deny", (raw_payload, denied.stdout)

    if os.name != "nt":
        assert stat.S_IMODE((cwd_text / ".agents").stat().st_mode) == 0o700
        assert stat.S_IMODE(hooks_path.stat().st_mode) == 0o400
        assert stat.S_IMODE((proto_text / "agy-text-only-hook.py").stat().st_mode) == 0o400

    # Refuses non-empty cwd (including repeated call in same cwd) and symlinked cwd with zero leftover files.
    proto_retry = tmp_path / "proto-retry"
    proto_retry.mkdir()
    with pytest.raises(ValueError, match="empty isolated working directory"):
        adapter.command(
            Invocation("reviewer", "Second call.", cwd_text, proto_retry, 30, None, mode="text-only")
        )
    assert not (proto_retry / "agy-text-only-hook.py").exists()

    cwd_nonempty = tmp_path / "cwd-nonempty"
    cwd_nonempty.mkdir()
    (cwd_nonempty / "existing.txt").write_text("keep", encoding="utf-8")
    proto_nonempty = tmp_path / "proto-nonempty"
    proto_nonempty.mkdir()
    with pytest.raises(ValueError, match="empty isolated working directory"):
        adapter.command(
            Invocation("reviewer", "Check.", cwd_nonempty, proto_nonempty, 30, None, mode="text-only")
        )
    assert not (cwd_nonempty / ".agents").exists()
    assert not (proto_nonempty / "agy-text-only-hook.py").exists()

    if os.name != "nt":
        cwd_real = tmp_path / "cwd-real"
        cwd_real.mkdir()
        cwd_link = tmp_path / "cwd-link"
        cwd_link.symlink_to(cwd_real)
        proto_link = tmp_path / "proto-link"
        proto_link.mkdir()
        with pytest.raises(ValueError, match="non-symlink working directory"):
            adapter.command(
                Invocation("reviewer", "Check.", cwd_link, proto_link, 30, None, mode="text-only")
            )
        assert not (cwd_real / ".agents").exists()
        assert not (proto_link / "agy-text-only-hook.py").exists()

    # Native mode does not install text-only hooks or deny settings.
    cwd_native = tmp_path / "cwd-native"
    cwd_native.mkdir()
    proto_native = tmp_path / "proto-native"
    proto_native.mkdir()
    native_argv, native_stdin = adapter.command(
        Invocation("inspector", "Inspect repo.", cwd_native, proto_native, 30, None, mode="native")
    )
    assert "--disable-slash-commands" not in native_argv
    assert "--settings" not in native_argv
    assert not (cwd_native / ".agents").exists()
    assert json.loads(native_stdin)["message"]["content"] == "Inspect repo."


@pytest.mark.skipif(sys.platform != "linux", reason="Native CLI adapters require Linux")
def test_antigravity_hook_install_preserves_an_existing_protocol_file(tmp_path):
    cwd = tmp_path / "cwd"
    protocol = tmp_path / "protocol"
    cwd.mkdir()
    protocol.mkdir()
    script = protocol / "agy-text-only-hook.py"
    script.write_bytes(b"original evidence")
    adapter = agent_backends.for_binding({"tool": "antigravity-cli"})
    request = Invocation("reviewer", "Check.", cwd, protocol, 30, None, mode="text-only")

    with pytest.raises(ValueError, match="Failed to install Antigravity text-only hooks safely"):
        adapter.command(request)

    assert script.read_bytes() == b"original evidence"
    assert list(cwd.iterdir()) == []


@pytest.mark.skipif(sys.platform != "linux", reason="Native CLI adapters require Linux")
@pytest.mark.parametrize(
    "case, mode, expect_ok",
    [
        ("clean_text_only", "text-only", True),
        ("tool_done", "text-only", False),
        ("tool_error_denied", "text-only", False),
        ("tool_denied_then_silent", "text-only", False),
        ("subagent_error_denied", "text-only", False),
        ("zero_steps_text_only", "text-only", False),
        ("zero_steps_native", "native", True),
    ],
)
def test_antigravity_stream_audit_and_first_gate_effort_rejection(tmp_path, case, mode, expect_ok):
    worktree = tmp_path / f"worktree-{case}"
    worktree.mkdir()
    original_prompt = "Original prompt text.\r\n冻结材料 ✨\n"
    cli_path = tmp_path / f"fake-agy-{case}"
    cli_path.write_text(
        f"""#!{sys.executable}
import json
import sys
import time
from pathlib import Path

case = {case!r}
mode = {mode!r}
args = sys.argv[1:]
assert ("--disable-slash-commands" in args) == (mode == "text-only")
assert ("--settings" in args) == (mode == "text-only")
if mode == "text-only":
    assert (Path.cwd() / ".agents" / "hooks.json").is_file()
incoming = json.loads(sys.stdin.readline())
task = incoming["message"]["content"]
if mode == "text-only":
    notice, separator, task = task.partition("\\n\\n")
    assert separator
    assert "No external tools are callable" in notice
    assert "JSON matching the supplied schema" in notice
assert task == {original_prompt!r}
cid = "conv-gate-1"
payload = {{"summary": "ok", "artifacts": {{"response": "checked"}}, "decision": "approve"}}
print(json.dumps({{"event": "init", "conversation_id": cid, "init": {{"cwd": str(Path.cwd())}}}}))
if case == "clean_text_only":
    for st in ("user_input", "agent_response", "finish"):
        print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_type": st, "state": "DONE"}}}}))
elif case == "tool_done":
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_type": "tool", "tool_name": "run_command", "state": "DONE"}}}}))
elif case == "tool_error_denied":
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_type": "tool", "tool_name": "search_web", "state": "ERROR"}}}}))
elif case == "tool_denied_then_silent":
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_type": "tool", "tool_name": "run_command", "state": "ERROR"}}}}), flush=True)
    time.sleep(30)
elif case == "subagent_error_denied":
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_type": "subagent", "tool_name": "invoke_subagent", "state": "ERROR"}}}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": cid, "status": "SUCCESS", "num_turns": 1, "structured_output": payload}}}}))
""",
        encoding="utf-8",
    )
    cli_path.chmod(0o700)
    schema = agent_definitions.result_schema(["response"], review=True)
    out_dir = tmp_path / f"run-{case}"
    report = agents.invoke(
        {"tool": "antigravity-cli", "executable": str(cli_path), "effort": "xhigh"},
        "reviewer",
        original_prompt,
        worktree,
        out_dir,
        10,
        schema,
        mode=mode,
        inactivity_timeout=1.5 if case == "tool_denied_then_silent" else None,
    )
    protocol = out_dir.with_name(out_dir.name + ".protocol")
    assert (protocol / "prompt.txt").read_bytes() == original_prompt.encode("utf-8")
    message = json.loads((out_dir / "stdin.txt").read_text(encoding="utf-8"))
    assert message["message"]["content"].encode("utf-8").endswith(original_prompt.encode("utf-8"))
    if expect_ok:
        assert report["status"] == "succeeded", report
    else:
        assert report["status"] == "failed", report
        if case == "zero_steps_text_only":
            assert "no auditable step_update events" in report["error"]
        else:
            assert "Antigravity text-only call executed disallowed step" in report["error"]
        if case == "tool_denied_then_silent":
            assert report["stage_timing"]["events"]["terminal_event"] is None
            assert report["returncode"] != 0


@pytest.mark.skipif(sys.platform != "linux", reason="Native CLI adapters require Linux")
@pytest.mark.parametrize(
    "model, effort, error",
    [
        ("gemini-4-neon", "ultra", "effort"),
        ("gemini-4-neon-xhigh", "high", "conflicts with --effort=high"),
    ],
)
def test_antigravity_invalid_effort_rejected_at_first_admission_gate(tmp_path, model, effort, error):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    schema = agent_definitions.result_schema(["response"], review=True)
    with pytest.raises(ValueError, match=error):
        agents.invoke(
            {"tool": "antigravity-cli", "model": model, "effort": effort, "executable": str(tmp_path / "should-not-start")},
            "reviewer",
            "Original prompt text.",
            worktree,
            tmp_path / "run-bad",
            10,
            schema,
            mode="text-only",
        )
    assert list(tmp_path.iterdir()) == [worktree]
    assert list(worktree.iterdir()) == []


@pytest.mark.parametrize(
    "argv, option",
    [
        (["workflow", "plumbing", "agent", "run", "--help"], "--prompt FILE"),
        (["workflow", "plumbing", "agent", "continue", "--help"], "--prompt FILE"),
        (["workflow", "plumbing", "prepare", "--help"], "--task FILE"),
        (["workflow", "plumbing", "prepare-from-manifest", "--help"], "--task FILE"),
    ],
)
def test_cli_prompt_and_task_help_explicitly_document_file_path(capsys, argv, option):
    with pytest.raises(SystemExit) as exc:
        cli.parser().parse_args(argv)
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert option in help_text
    assert "file" in help_text.lower()


@pytest.mark.parametrize(
    "make_argv, option",
    [
        (lambda home, bad: ["--home", str(home), "workflow", "plumbing", "agent", "run", "demo", "inspector", "--prompt", bad], "--prompt"),
        (
            lambda home, bad: [
                "--home",
                str(home),
                "workflow", "plumbing", "agent",
                "continue",
                "demo",
                "sess-1",
                "--parent",
                "run-1",
                "--prompt",
                bad,
                "--revision",
                "1",
                "--intent",
                "intent-1",
            ],
            "--prompt",
        ),
        (
            lambda home, bad: [
                "--home",
                str(home),
                "workflow", "plumbing", "prepare",
                "wf",
                "1.0.0",
                "root/leaf",
                "--grant",
                str(home / "grant.json"),
                "--task",
                bad,
                "--directory",
                str(home / "out"),
                "--max-prompt-bytes",
                "4096",
            ],
            "--task",
        ),
        (
            lambda home, bad: [
                "--home",
                str(home),
                "workflow", "plumbing", "prepare-from-manifest",
                str(home / "manifest"),
                "root/leaf",
                "--task",
                bad,
                "--directory",
                str(home / "out"),
                "--max-prompt-bytes",
                "4096",
            ],
            "--task",
        ),
    ],
)
def test_cli_prompt_and_task_reject_inline_text_missing_and_directory_cleanly(tmp_path, capsys, make_argv, option):
    home = tmp_path / "home"
    home.mkdir()
    inline_too_long = "Inline prompt text instead of file path: " + ("x" * 400)
    missing = str(tmp_path / "does-not-exist.md")
    directory = str(tmp_path)

    for bad_input in (inline_too_long, missing, directory):
        code = cli.main(make_argv(home, bad_input))
        captured = capsys.readouterr()
        assert code == 2
        assert f"ERROR: {option} expects a readable UTF-8 file path (pass a file path, not inline text):" in captured.err


def _minimal_task_mcp_server(root: Path, tag: str = "run-1") -> dict:
    import hashlib

    import ergora.agents.mcp.server as task_mcp
    from ergora.identity import canonical_json_bytes, canonical_sha256

    run_id = hashlib.sha256(tag.encode("utf-8")).hexdigest()[:32]
    scope_path = root / f"{run_id}.scope.json"
    scope_doc = {
        "schema_version": 1,
        "kind": "task-mcp-scope",
        "run_id": run_id,
        "input_digest": "a" * 64,
        "instance": "root/review",
        "tools": ["list", "read"],
        "max_response_bytes": 9_216,
        "files": {},
    }
    scope_path.write_bytes(canonical_json_bytes(scope_doc))
    scope = {**scope_doc, "path": str(scope_path), "sha256": canonical_sha256(scope_doc)}
    audit = root / f"{run_id}.mcp-native.jsonl"
    return task_mcp.launch(scope, audit)


@pytest.fixture
def antigravity_task(tmp_path, monkeypatch):
    fake_home = tmp_path / "fake-home"
    host_local_bin = fake_home / ".local" / "bin"
    host_local_share = fake_home / ".local" / "share" / "ergora"
    host_gemini_cli = fake_home / ".gemini" / "antigravity-cli"
    for directory in (host_local_bin, host_local_share, host_gemini_cli):
        directory.mkdir(parents=True)
    fake_agy = host_local_bin / "agy"
    fake_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_agy.chmod(0o755)
    (host_local_share / "ergora.sqlite3").write_text("private-state\n", encoding="utf-8")
    (host_gemini_cli / "antigravity-oauth-token").write_text("tok-secret\n", encoding="utf-8")
    (host_gemini_cli / "installation_id").write_text("inst-1\n", encoding="utf-8")
    (host_gemini_cli / "settings.json").write_text('{"unrelated": true}\n', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    adapter = agent_backends.for_binding({"tool": "antigravity-cli", "executable": str(fake_agy), "effort": "high"})

    cwd = tmp_path / "empty-cwd"
    cwd.mkdir()
    scope_dir = tmp_path / "scopes"
    scope_dir.mkdir()
    return adapter, cwd, scope_dir, fake_agy


def test_antigravity_task_mcp_refuses_unsupported_host(tmp_path, monkeypatch, antigravity_task):
    adapter, cwd, scope_dir, _ = antigravity_task
    assert not agent_backends.supports_mode("antigravity-cli", "readonly-tools")
    assert agent_backends.supports_mode("antigravity-cli", "task-mcp")
    with pytest.raises(ValueError, match="does not support readonly-tools"):
        adapter.check_mode("readonly-tools")

    # Refuse unsupported hosts before launch and report unsupported capabilities.
    monkeypatch.setattr(
        landlock,
        "probe_landlock",
        lambda: landlock.LandlockProbe(False, None, "linux", "x86_64", 0, "simulated disabled"),
    )
    policy_unavail = adapter.composition_policy("task-mcp")
    assert policy_unavail["mode"] == "task-mcp"
    assert policy_unavail["capabilities"]["backend_sandbox"]["status"] == "unsupported"
    assert policy_unavail["capabilities"]["host_isolation"]["status"] == "unsupported"
    assert policy_unavail["capabilities"]["workspace_read"] == {"status": "unsupported", "effective": []}
    assert policy_unavail["capabilities"]["shell"] == {"status": "unsupported", "effective": False}
    assert policy_unavail["capabilities"]["write"]["status"] == "unsupported"
    assert all(
        cap["status"] in ("enforced", "advisory", "unsupported")
        for cap in policy_unavail["capabilities"].values()
    )
    unsupported_host = "Linux Landlock LSM" if sys.platform == "linux" else "requires Linux or WSL2"
    with pytest.raises(ValueError, match=unsupported_host):
        adapter.check_mode("task-mcp")
    proto_fail = tmp_path / "proto-fail"
    proto_fail.mkdir()
    server = _minimal_task_mcp_server(scope_dir, "fail-1")
    with pytest.raises(ValueError, match=unsupported_host):
        adapter.command(Invocation("reviewer", "Inspect.", cwd, proto_fail, 30, None, mode="task-mcp", task_mcp=server))
    assert not (proto_fail / "landlock-readonly.json").exists()


@pytest.fixture
def supported_antigravity_task(antigravity_task, monkeypatch):
    if sys.platform != "linux":
        pytest.skip("Task MCP with Landlock requires Linux")
    monkeypatch.setattr(
        landlock,
        "probe_landlock",
        lambda: landlock.LandlockProbe(True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"),
    )
    return antigravity_task


def test_antigravity_task_mcp_isolated_launcher_and_settings(tmp_path, supported_antigravity_task):
    adapter, cwd, scope_dir, fake_agy = supported_antigravity_task
    host_local_bin = fake_agy.parent
    fake_home = Path.home()
    adapter.check_mode("task-mcp")
    policy_ok = adapter.composition_policy("task-mcp")
    assert policy_ok["capabilities"]["backend_sandbox"]["status"] == "enforced"
    assert policy_ok["capabilities"]["host_isolation"]["status"] == "enforced"
    assert policy_ok["capabilities"]["write"]["status"] == "unsupported"
    assert policy_ok["capabilities"]["shell"]["status"] == "unsupported"
    assert policy_ok["native_companion_tools"] == ["finish"]

    proto_ok = tmp_path / "proto-ok"
    proto_ok.mkdir()
    server_ok = _minimal_task_mcp_server(scope_dir, "ok-1")
    req_ok = Invocation("reviewer", "Inspect frozen materials.", cwd, proto_ok, 30, None, mode="task-mcp", task_mcp=server_ok)
    argv, stdin_text = adapter.command(req_ok)
    notice, separator, task = json.loads(stdin_text)["message"]["content"].partition("\n\n")
    assert separator and task == "Inspect frozen materials."
    assert "mcp_ergora_task_list" in notice
    assert list(cwd.iterdir()) == []
    assert argv[:4] == [sys.executable, "-I", "-B", str(Path(landlock.__file__).resolve())]
    nested = argv.index("--") + 1
    assert argv[nested:nested + 4] == [sys.executable, "-I", "-B", "-c"]
    assert "-m" not in argv[:6]
    assert "--sandbox" not in argv
    assert "--mode" not in argv
    assert "--disable-slash-commands" in argv
    assert "--policy-json" in argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    deny = settings["permissions"]["deny"]
    assert all(_VALID_AGY_RULE_RE.match(rule) for rule in deny), deny
    assert {"command(*)", "read_file(*)", "read_file(/)", "write_file(*)", "write_file(/)", "read_url(*)", "download_url(*)", "execute_url(*)", "unsandboxed(*)"} <= set(deny)

    policy_file = proto_ok / "landlock-readonly.json"
    saved_policy = json.loads(policy_file.read_text(encoding="utf-8"))
    scratch_dir = Path(saved_policy["workspace"]).parent
    iso_cli = scratch_dir / "home" / ".gemini" / "antigravity-cli"
    iso_config = iso_cli.parent / "config"
    assert saved_policy["mode"] == "landlock-workspace"
    assert "/etc" not in saved_policy["readonly_paths"]
    assert "/run" not in saved_policy["readonly_paths"]
    assert not scratch_dir.is_relative_to(proto_ok.resolve())
    assert str(fake_agy.resolve()) in argv
    assert str(cwd.resolve()) in saved_policy["readonly_paths"]
    assert str(fake_agy.resolve()) in saved_policy["readonly_paths"]
    assert str((fake_home / ".local").resolve()) not in saved_policy["readonly_paths"]
    assert str(host_local_bin.resolve()) not in saved_policy["readonly_paths"]
    assert str(proto_ok.parent.resolve()) not in saved_policy["readonly_paths"]
    assert str(cwd.resolve()) not in saved_policy["writable_paths"]
    assert str((fake_home / ".gemini").resolve()) not in saved_policy["writable_paths"]
    assert str((fake_home / ".gemini").resolve()) not in saved_policy["readonly_paths"]
    assert stat.S_IMODE(scratch_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(policy_file.stat().st_mode) == 0o600
    assert (iso_cli / "antigravity-oauth-token").read_bytes() == b"tok-secret\n"
    assert not (iso_cli / "antigravity-oauth-token").is_symlink()
    assert stat.S_IMODE((iso_cli / "antigravity-oauth-token").stat().st_mode) == 0o400
    assert stat.S_IMODE((iso_cli / "settings.json").stat().st_mode) == 0o400
    assert stat.S_IMODE((iso_config / "hooks.json").stat().st_mode) == 0o400
    assert stat.S_IMODE((iso_config / "ergora-task-mcp-hook.py").stat().st_mode) == 0o400
    assert stat.S_IMODE((iso_config / "mcp_config.json").stat().st_mode) == 0o400
    assert stat.S_IMODE((iso_config / "agents" / "ergora-task-mcp.md").stat().st_mode) == 0o400
    hooks = json.loads((iso_config / "hooks.json").read_text(encoding="utf-8"))
    command = hooks["ergora-task-mcp-allowlist"]["PreToolUse"][0]["hooks"][0]["command"]
    assert shlex.split(command)[:3] == [sys.executable, "-I", "-B"]
    assert sorted(p.name for p in proto_ok.iterdir()) == ["landlock-readonly.json"]
    adapter.cleanup_invocation(req_ok)
    assert not scratch_dir.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace MCP requires Linux")
def test_antigravity_workspace_launcher_disables_bytecode(tmp_path, antigravity_task):
    adapter, cwd, scope_dir, _ = antigravity_task
    protocol = tmp_path / "workspace-protocol"
    protocol.mkdir()
    request = Invocation("reviewer", "Inspect.", cwd, protocol, 30, None, mode="workspace-task-mcp",
                         task_mcp=_minimal_task_mcp_server(scope_dir))
    argv, _ = adapter.command(request)
    try:
        assert argv[:4] == [sys.executable, "-I", "-B", "-c"]
        # Verify ambient secret env vars are scrubbed while preserving Antigravity/Lingzhi vars and GIT_TERMINAL_PROMPT=0.
        probe_home = tmp_path / "probe-home"
        probe_tmp = tmp_path / "probe-tmp"
        probe_home.mkdir()
        probe_tmp.mkdir()
        probe_env = {
            **os.environ,
            "OPENAI_API_KEY": "sk-secret",
            "GITHUB_TOKEN": "ghp_secret",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "CUSTOM_SECRET": "shh",
            "SSH_AUTH_SOCK": "/tmp/agent.sock",
            "LINGZHI_API_KEY": "keep-lingzhi",
            "ANTIGRAVITY_TOKEN": "keep-agy",
        }
        proc = subprocess.run(
            [
                sys.executable, "-I", "-B", "-c", antigravity._AGY_WORKSPACE_EXEC_CODE,
                str(probe_home), str(probe_tmp),
                sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))",
            ],
            env=probe_env,
            capture_output=True,
            text=True,
            check=True,
        )
        child_env = json.loads(proc.stdout)
        for scrubbed in ("OPENAI_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "CUSTOM_SECRET", "SSH_AUTH_SOCK"):
            assert scrubbed not in child_env
        assert child_env["LINGZHI_API_KEY"] == "keep-lingzhi"
        assert child_env["ANTIGRAVITY_TOKEN"] == "keep-agy"  # noqa: S105
        assert child_env["GIT_TERMINAL_PROMPT"] == "0"
    finally:
        adapter.cleanup_invocation(request)


def test_antigravity_task_mcp_rejects_unsafe_paths_and_auth(tmp_path, monkeypatch, supported_antigravity_task):
    adapter, cwd, scope_dir, _ = supported_antigravity_task
    fake_home = Path.home()
    cwd_link = tmp_path / "cwd-link"
    cwd_link.symlink_to(cwd)
    proto_link = tmp_path / "proto-link"
    proto_link.mkdir()
    with pytest.raises(ValueError, match="non-symlink directory"):
        adapter.command(Invocation("reviewer", "Inspect.", cwd_link, proto_link, 30, None, mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "l1")))
    assert list(proto_link.iterdir()) == []

    nonempty_cwd = tmp_path / "nonempty-cwd"
    nonempty_cwd.mkdir()
    (nonempty_cwd / "stray.txt").write_text("x", encoding="utf-8")
    proto_nonempty = tmp_path / "proto-nonempty"
    proto_nonempty.mkdir()
    with pytest.raises(ValueError, match="empty isolated working directory"):
        adapter.command(Invocation("reviewer", "Inspect.", nonempty_cwd, proto_nonempty, 30, None, mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "ne1")))

    proto_in_cwd = cwd / "nested-proto"
    proto_in_cwd.mkdir()
    with pytest.raises(ValueError, match="must not overlap with the protocol directory"):
        adapter.command(Invocation("reviewer", "Inspect.", cwd, proto_in_cwd, 30, None, mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "ov1")))
    proto_in_cwd.rmdir()

    cwd_in_proto = tmp_path / "proto-parent" / "cwd-inside"
    cwd_in_proto.mkdir(parents=True)
    with pytest.raises(ValueError, match="must not overlap with the protocol directory"):
        adapter.command(
            Invocation("reviewer", "Inspect.", cwd_in_proto, cwd_in_proto.parent, 30, None, mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "ov2"))
        )

    proto_home = tmp_path / "proto-home"
    proto_home.mkdir()
    with pytest.raises(ValueError, match="user home directory"):
        adapter.command(Invocation("reviewer", "Inspect.", fake_home, proto_home, 30, None, mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "h1")))
    assert list(proto_home.iterdir()) == []

    # Reject non-executable file and expand ~/... executable paths cleanly without joining into cwd.
    non_exec = tmp_path / "non-exec-agy"
    non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    non_exec.chmod(0o644)
    proto_non_exec = tmp_path / "proto-non-exec"
    proto_non_exec.mkdir()
    with pytest.raises(ValueError, match="existing executable file"):
        agent_backends.for_binding({"tool": "antigravity-cli", "executable": str(non_exec)}).command(
            Invocation("reviewer", "Inspect.", cwd, proto_non_exec, 30, None, mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "nx1"))
        )
    home_bin = fake_home / "bin"
    home_bin.mkdir()
    tilde_exe = home_bin / "fake-agy"
    tilde_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tilde_exe.chmod(0o755)
    monkeypatch.setenv("HOME", str(fake_home))
    tilde_adapter = agent_backends.for_binding({"tool": "antigravity-cli", "executable": "~/bin/fake-agy"})
    proto_tilde = tmp_path / "proto-tilde"
    proto_tilde.mkdir()
    tilde_req = Invocation("reviewer", "Inspect.", cwd, proto_tilde, 30, None, mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "t1"))
    tilde_argv, _ = tilde_adapter.command(tilde_req)
    assert str(tilde_exe.resolve()) in tilde_argv
    tilde_adapter.cleanup_invocation(tilde_req)

    # Reject TMPDIR pointing at protocol_root.parent (e.g. $ERGORA_HOME/runs).
    state_runs = tmp_path / "ergora-runs"
    state_runs.mkdir()
    proto_in_runs = state_runs / "run-1.protocol"
    proto_in_runs.mkdir()
    with monkeypatch.context() as tmp_ctx:
        tmp_ctx.setenv("TMPDIR", str(state_runs))
        tmp_ctx.setattr(tempfile, "tempdir", None)
        with pytest.raises(ValueError, match="must not overlap with the protocol directory"):
            adapter.command(Invocation("reviewer", "Inspect.", cwd, proto_in_runs, 30, None, mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "tmp1")))
    assert list(proto_in_runs.iterdir()) == []

    # FIFO auth file in host ~/.gemini fails closed immediately without blocking.
    fifo_home = tmp_path / "fifo-home"
    fifo_cli = fifo_home / ".gemini" / "antigravity-cli"
    fifo_cli.mkdir(parents=True)
    os.mkfifo(fifo_cli / "antigravity-oauth-token")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fifo_home))
    proto_fifo = tmp_path / "proto-fifo"
    proto_fifo.mkdir()
    with pytest.raises(ValueError, match="invalid auth file"):
        adapter.command(Invocation("reviewer", "Inspect.", cwd, proto_fifo, 30, None, mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "f1")))
    assert list(proto_fifo.iterdir()) == []


def test_antigravity_isolated_stream_audit_allows_task_mcp_and_rejects_disallowed(tmp_path):
    mode = "task-mcp"
    adapter = agent_backends.for_binding({"tool": "antigravity-cli"})
    ws = tmp_path / "ws"
    ws.mkdir()
    proto = tmp_path / "proto"
    proto.mkdir()
    req = Invocation("reviewer", "Inspect.", ws, proto, 30, None, mode=mode)

    def write_stream(name: str, events: list[dict]) -> Path:
        out = tmp_path / name
        out.mkdir()
        (out / "stdout.txt").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        return out

    init_ev = {"event": "init", "conversation_id": "cid-1", "init": {"cwd": str(ws), "agent": "ergora-task-mcp"}}
    ok_res = {"event": "result", "conversation_id": "cid-1", "result": {"conversation_id": "cid-1", "status": "SUCCESS", "num_turns": 1, "response": "ok"}}

    # Valid task-mcp tool calls pass.
    allowed = ["mcp_ergora_task_list", "mcp_ergora_task_read", "finish"]
    valid_out = write_stream(
        "out-valid",
        [
            init_ev,
            *({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": name, "tool_info": {"name": name}}}
              for name in allowed),
            {"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "agent_response", "state": "DONE"}},
            ok_res,
        ],
    )
    adapter.validate_native_completion(valid_out, req)

    # Disallowed tools, missing/conflicting/malformed tool_info, non-tool tool metadata, and zero steps fail closed.
    bad_cases = [
        ("write-tool", [{"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "tool", "tool_name": "write_file", "state": "ERROR"}}], "disallowed tool"),
        ("edit-tool", [{"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "tool", "tool_name": "edit_file", "state": "DONE"}}], "disallowed tool"),
        ("web-tool", [{"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "tool", "tool_name": "search_web", "state": "DONE"}}], "disallowed tool"),
        ("command-tool", [{"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "tool", "tool_name": "run_command", "state": "DONE"}}], "disallowed tool"),
        ("subagent-tool", [{"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "tool", "tool_name": "invoke_subagent", "state": "DONE"}}], "disallowed tool"),
        ("missing-tool-name", [{"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "tool", "state": "DONE"}}], "missing a valid tool_name"),
        ("malformed-tool-info", [{"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "tool", "tool_name": "read_file", "tool_info": ["write_file"], "state": "DONE"}}], "malformed tool_info"),
        ("conflicting-tool-name", [{"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "tool", "tool_name": "read_file", "tool_info": {"name": "write_file"}, "state": "DONE"}}], "conflicting tool_name"),
        ("nontool-with-tool-meta", [{"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "agent_response", "tool_name": "write_file", "state": "DONE"}}], "unexpected tool metadata"),
        ("disallowed-step", [{"event": "step_update", "conversation_id": "cid-1", "step_update": {"conversation_id": "cid-1", "step_type": "subagent", "state": "DONE"}}], "disallowed step"),
        ("zero-steps", [], "no auditable step_update events"),
    ]
    for label, middle, pattern in bad_cases:
        out = write_stream(f"out-{label}", [init_ev, *middle, ok_res])
        with pytest.raises(ValueError, match=pattern):
            adapter.validate_native_completion(out, req)
    if mode == "task-mcp":
        for name in ("manage_task", "list_resources", "read_resource", "read_file", "mcp_other_read"):
            step = {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": name}}
            with pytest.raises(ValueError, match="disallowed tool"):
                adapter.validate_native_completion(write_stream(name, [init_ev, step, ok_res]), req)


@pytest.mark.parametrize("terminal,accepted", [
    ({"state": "ERROR"}, True),
    ({"state": "DONE"}, False),
    (None, False),
    ({"state": "ERROR", "tool_info": {"error": {"type": "TOOL_ERROR", "message": "tool call denied by pre-tool hook: other hook"}}}, False),
    ({"state": "ERROR", "step_index": 34}, False),
    ({"state": "ERROR", "tool_name": "read_resource"}, False),
    ({"state": "DONE", "step_type": "agent_response", "tool_name": None}, False),
])
def test_antigravity_hook_denial_stream_and_transcript(tmp_path, terminal, accepted):
    tracker = agents._StageTimingTracker("antigravity-cli", "task-mcp", task_tools=["list", "read"])
    active = {"step_index": 33, "step_type": "tool", "tool_name": "list_resources", "state": "ACTIVE"}
    events = [{"event": "init", "conversation_id": "cid", "init": {"cwd": str(tmp_path), "agent": "ergora-task-mcp"}}]

    def observe(step):
        event = {"event": "step_update", "step_update": step}
        events.append(event)
        tracker.on_output("stdout", (json.dumps(event) + "\n").encode(), tracker.mono_start)

    observe(active)
    assert tracker.disallowed_tool_error is None
    if terminal is not None:
        info = {"name": "list_resources", "parameters": {}, "error": {"type": "TOOL_ERROR", "message":
                "tool call denied by pre-tool hook: Tool is outside the Ergora task-mcp allowlist"}}
        observe({**active, "tool_info": info, **terminal})
        if terminal.get("step_index", 33) == 33:
            assert (tracker.disallowed_tool_error is None) == accepted
    tracker.on_exit(tracker.mono_start)
    assert (tracker.disallowed_tool_error is None) == accepted
    if not accepted:
        assert tracker.last_stream_error_event == "step_update"

    events.append({"event": "result", "result": {"conversation_id": "cid", "status": "SUCCESS",
                                                  "num_turns": 1, "response": "ok"}})
    (tmp_path / "stdout.txt").write_text("".join(json.dumps(event) + "\n" for event in events))
    backend = agent_backends.for_binding({"tool": "antigravity-cli"})
    request = Invocation("reviewer", "Inspect.", tmp_path, tmp_path, 30, None, mode="task-mcp")
    if accepted:
        backend.validate_native_completion(tmp_path, request)
    else:
        with pytest.raises(ValueError, match="disallowed tool"):
            backend.validate_native_completion(tmp_path, request)


@pytest.mark.parametrize("index,error_type,extra_info", [
    (None, "TOOL_ERROR", {}),
    (-1, "TOOL_ERROR", {}),
    (False, "TOOL_ERROR", {}),
    (0, "OTHER_ERROR", {}),
    (0, "TOOL_ERROR", {"output": ""}),
])
def test_antigravity_rejects_malformed_hook_denial(index, error_type, extra_info):
    audit = antigravity.ReadonlyToolAudit("task-mcp", ["list", "read"])
    step = {"state": "ERROR", "step_type": "tool", "tool_name": "list_resources",
            "tool_info": {"name": "list_resources", "parameters": {},
                          "error": {"type": error_type, "message": audit.denial}, **extra_info}}
    if index is not None:
        step["step_index"] = index
    with pytest.raises(ValueError, match="disallowed tool"):
        audit.observe(step)


def test_antigravity_rejects_active_tool_step_with_unexpected_output_keys():
    audit = antigravity.ReadonlyToolAudit("task-mcp", ["list", "read"])
    step = {"step_index": 0, "state": "ACTIVE", "step_type": "tool", "tool_name": "list_resources",
            "tool_info": {"name": "list_resources", "parameters": {}, "output": "leaked"}}
    with pytest.raises(ValueError, match="disallowed tool"):
        audit.observe(step)


def test_antigravity_result_attributes_unresolved_active_tool_to_step_update():
    tracker = agents._StageTimingTracker("antigravity-cli", "task-mcp", task_tools=["list", "read"])
    active = {"step_index": 0, "step_type": "tool", "tool_name": "list_resources", "state": "ACTIVE"}
    for event in ({"event": "step_update", "step_update": active}, {"event": "result", "result": {"status": "SUCCESS"}}):
        tracker.on_output("stdout", (json.dumps(event) + "\n").encode(), tracker.mono_start)
    assert tracker.disallowed_tool_error and "lacks a hook denial" in tracker.disallowed_tool_error
    assert tracker.last_stream_error_event == "step_update"


@pytest.mark.skipif(
    sys.platform != "linux" or not landlock.probe_landlock().supported,
    reason="Requires Linux kernel with Landlock LSM",
)
@pytest.mark.usefixtures("landlocked_task_mcp")
def test_antigravity_task_mcp_kernel_enforces_isolation_and_hook_allowlist(tmp_path, monkeypatch):
    fake_home = tmp_path / "host-home"
    host_gemini = fake_home / ".gemini" / "antigravity-cli"
    host_gemini.mkdir(parents=True)
    (host_gemini / "antigravity-oauth-token").write_text("tok-isolated\n", encoding="utf-8")
    (host_gemini / "settings.json").write_text('{"private": true}\n', encoding="utf-8")
    host_secret = fake_home / ".local" / "share" / "ergora" / "ergora.sqlite3"
    host_secret.parent.mkdir(parents=True)
    host_secret.write_text("host-ergora-secret\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("PYTHONPATH", "src")
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(host_gemini))
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:41999")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "parent-csrf-secret")
    monkeypatch.setenv("ERGORA_PRIVATE_TOKEN", "parent-private-value")

    cwd = tmp_path / "empty-cwd"
    cwd.mkdir()
    scope_dir = tmp_path / "scopes"
    scope_dir.mkdir()
    sibling_secret = tmp_path / "sibling-secret.txt"
    sibling_secret.write_text("SIBLING_SECRET\n", encoding="utf-8")
    fake_agy = tmp_path / "fake-agy.py"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, os, shlex, subprocess, sys, tempfile, time\n"
        "from pathlib import Path\n"
        "payload = json.loads(sys.stdin.readline())\n"
        "cwd = Path.cwd()\n"
        "hook_file = Path.home() / '.gemini' / 'config' / 'hooks.json'\n"
        "hook = json.loads(hook_file.read_text())['ergora-task-mcp-allowlist']['PreToolUse'][0]\n"
        "assert hook['matcher'] == '*'\n"
        "hook_argv = shlex.split(hook['hooks'][0]['command'])\n"
        "def gate(tool_call):\n"
        "    raw = json.dumps({'hookEventName': 'PreToolUse', 'toolCall': tool_call})\n"
        "    result = subprocess.check_output(hook_argv, input=raw, text=True, timeout=5)\n"
        "    return json.loads(result)['decision']\n"
        "assert gate({'name': 'mcp_ergora_task_list'}) == gate({'name': 'mcp_ergora_task_read'}) == gate({'name': 'finish'}) == 'allow'\n"
        "for name in ('read_file', 'invoke_subagent', 'define_subagent', 'run_workflow', 'schedule', 'run_command',\n"
        "             'edit_file', 'write_file', 'search_web', 'mcp__other__read_file', ' mcp_ergora_task_list'):\n"
        "    assert gate({'name': name}) == 'deny', name\n"
        "assert gate({'name': 42}) == gate(None) == 'deny'\n"
        "with tempfile.NamedTemporaryFile('w', delete=True) as handle:\n"
        "    handle.write('scratch-ok')\n"
        "    tmp_ok = True\n"
        "def blocked(fn):\n"
        "    try:\n"
        "        fn()\n"
        "        return False\n"
        "    except PermissionError:\n"
        "        return True\n"
        "write_denied = blocked(lambda: (cwd / 'evil.txt').write_text('blocked', encoding='utf-8'))\n"
        f"host_gemini_denied = blocked(lambda: Path({str(host_gemini / 'poison.json')!r}).write_text('x', encoding='utf-8'))\n"
        f"host_tok_write_denied = blocked(lambda: Path({str(host_gemini / 'antigravity-oauth-token')!r}).write_text('x', encoding='utf-8'))\n"
        f"host_settings_read_denied = blocked(lambda: Path({str(host_gemini / 'settings.json')!r}).read_text(encoding='utf-8'))\n"
        f"host_secret_denied = blocked(lambda: Path({str(host_secret)!r}).read_text(encoding='utf-8'))\n"
        f"sibling_denied = blocked(lambda: Path({str(sibling_secret)!r}).read_text(encoding='utf-8'))\n"
        "iso_tok = (Path(os.environ['HOME']) / '.gemini' / 'antigravity-cli' / 'antigravity-oauth-token').read_text(encoding='utf-8').strip()\n"
        "env_tmp_aligned = os.environ['TMPDIR'] == os.environ['TMP'] == os.environ['TEMP']\n"
        "leaked_env = [k for k in os.environ if k.startswith('ANTIGRAVITY_') or k == 'ERGORA_PRIVATE_TOKEN']\n"
        "cid = 'cid-mcp-kernel'\n"
        "print(json.dumps({'event': 'init', 'conversation_id': cid, 'init': {'cwd': str(cwd), 'agent': 'ergora-task-mcp'}}))\n"
        "print(json.dumps({'event': 'step_update', 'conversation_id': cid, 'step_update': {'conversation_id': cid, 'step_type': 'tool', 'tool_name': 'mcp_ergora_task_list', 'tool_info': {'name': 'mcp_ergora_task_list'}, 'state': 'DONE'}}))\n"
        "if 'TRIGGER_SUBAGENT' in payload['message']['content']:\n"
        "    print(json.dumps({'event': 'step_update', 'conversation_id': cid, 'step_update': {'conversation_id': cid, 'step_type': 'subagent', 'tool_name': 'invoke_subagent', 'subagent_info': {'subagents': []}, 'state': 'ERROR'}}), flush=True)\n"
        "    time.sleep(30)\n"
        "print(json.dumps({'event': 'result', 'conversation_id': cid, 'result': {'conversation_id': cid, 'status': 'SUCCESS', 'num_turns': 1, 'response': json.dumps({'tmp_ok': tmp_ok, 'write_denied': write_denied, 'host_gemini_denied': host_gemini_denied, 'host_tok_write_denied': host_tok_write_denied, 'host_settings_read_denied': host_settings_read_denied, 'host_secret_denied': host_secret_denied, 'sibling_denied': sibling_denied, 'iso_tok': iso_tok, 'env_tmp_aligned': env_tmp_aligned, 'leaked_env': leaked_env})}}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    out_ok = tmp_path / "run-ok"
    doc = agents.invoke(
        {"tool": "antigravity-cli", "executable": str(fake_agy), "effort": "low"},
        "reviewer",
        "Inspect frozen task safely.",
        cwd,
        out_ok,
        30,
        mode="task-mcp",
        task_mcp=_minimal_task_mcp_server(scope_dir, "k-ok"),
    )
    assert doc["status"] == "succeeded", doc
    assert not (cwd / "evil.txt").exists()
    assert not (host_gemini / "poison.json").exists()
    assert list(cwd.iterdir()) == []
    proto_ok = out_ok.with_name(out_ok.name + ".protocol")
    assert all(not p.is_symlink() and p.name != "antigravity-oauth-token" for p in proto_ok.rglob("*"))
    saved_ok = json.loads((proto_ok / "landlock-readonly.json").read_text(encoding="utf-8"))
    assert not Path(saved_ok["workspace"]).parent.exists()
    events = [json.loads(line) for line in (out_ok / "stdout.txt").read_text(encoding="utf-8").splitlines() if line.strip()]
    summary = json.loads(events[-1]["result"]["response"])
    assert summary == {
        "tmp_ok": True,
        "write_denied": True,
        "host_gemini_denied": True,
        "host_tok_write_denied": True,
        "host_settings_read_denied": True,
        "host_secret_denied": True,
        "sibling_denied": True,
        "iso_tok": "tok-isolated",
        "env_tmp_aligned": True,
        "leaked_env": [],
    }

    out_bad = tmp_path / "run-bad"
    rejected = agents.invoke(
        {"tool": "antigravity-cli", "executable": str(fake_agy), "effort": "low"},
        "reviewer",
        "TRIGGER_SUBAGENT",
        cwd,
        out_bad,
        30,
        mode="task-mcp",
        task_mcp=_minimal_task_mcp_server(scope_dir, "k-bad"),
        inactivity_timeout=3,
    )
    assert rejected["status"] == "failed"
    assert "disallowed step: subagent" in rejected["error"]
    assert rejected["returncode"] != 0
    assert rejected["stage_timing"]["events"]["terminal_event"] is None
    assert not (cwd / "evil.txt").exists()
    proto_bad = out_bad.with_name(out_bad.name + ".protocol")
    assert all(not p.is_symlink() and p.name != "antigravity-oauth-token" for p in proto_bad.rglob("*"))
    saved_bad = json.loads((proto_bad / "landlock-readonly.json").read_text(encoding="utf-8"))
    assert not Path(saved_bad["workspace"]).parent.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity task-mcp requires Linux Landlock LSM")
@pytest.mark.usefixtures("landlocked_task_mcp")
def test_antigravity_task_mcp_host_cleanup_covers_failed_timeout_and_stop(tmp_path, monkeypatch):
    if not landlock.probe_landlock().supported:
        pytest.skip("Linux Landlock LSM is unavailable in this kernel")

    fake_home = tmp_path / "host-home"
    host_cli = fake_home / ".gemini" / "antigravity-cli"
    host_cli.mkdir(parents=True)
    host_token = host_cli / "antigravity-oauth-token"
    host_token.write_text("synthetic-oauth-token\n", encoding="utf-8")
    host_token.chmod(0o600)
    monkeypatch.setenv("HOME", str(fake_home))

    external_target = tmp_path / "external-secret.txt"
    external_target.write_text("must-stay-intact\n", encoding="utf-8")
    external_target.chmod(0o600)

    custom_tmp = tmp_path / "custom-tmpdir"
    custom_tmp.mkdir()
    custom_tmp.chmod(0o755)
    monkeypatch.setenv("TMPDIR", str(custom_tmp))
    monkeypatch.setattr(tempfile, "tempdir", None)

    cwd = tmp_path / "empty-cwd"
    cwd.mkdir()
    scope_dir = tmp_path / "scopes"
    scope_dir.mkdir()

    fake_agy = tmp_path / "fake-agy-lifecycle"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "payload = json.loads(sys.stdin.readline())\n"
        "mode = payload['message']['content'].split('\\n\\n', 1)[1]\n"
        "home = Path(os.environ['HOME'])\n"
        "cache = home / '.gemini' / 'antigravity-cli' / 'cache'\n"
        "staged_token = home / '.gemini' / 'antigravity-cli' / 'antigravity-oauth-token'\n"
        "assert not staged_token.is_symlink() and staged_token.read_text(encoding='utf-8') == 'synthetic-oauth-token\\n'\n"
        "if mode == 'FAIL':\n"
        "    sys.stderr.write('simulated crash\\n')\n"
        "    raise SystemExit(7)\n"
        "if mode == 'SUCCEED_ZERO_MODE':\n"
        "    zero_dir = cache / 'zero_sub'\n"
        "    zero_dir.mkdir()\n"
        "    (zero_dir / 'leaf.txt').write_text('x', encoding='utf-8')\n"
        "    os.chmod(zero_dir, 0o000)\n"
        "    cid = 'c-zero'\n"
        "    print(json.dumps({'event': 'init', 'conversation_id': cid, 'init': {'cwd': os.getcwd(), 'agent': 'ergora-task-mcp'}}))\n"
        "    print(json.dumps({'event': 'step_update', 'conversation_id': cid, 'step_update': {'conversation_id': cid, 'step_type': 'tool', 'tool_name': 'mcp_ergora_task_list', 'tool_info': {'name': 'mcp_ergora_task_list'}, 'state': 'DONE'}}))\n"
        "    print(json.dumps({'event': 'result', 'conversation_id': cid, 'result': {'conversation_id': cid, 'status': 'SUCCESS', 'num_turns': 1, 'response': 'ok'}}))\n"
        "    raise SystemExit(0)\n"
        "if mode in ('TIMEOUT', 'STOP'):\n"
        "    zero_dir = cache / 'zero_dir'\n"
        "    zero_dir.mkdir(exist_ok=True)\n"
        "    (zero_dir / 'marker.txt').write_text('x', encoding='utf-8')\n"
        "    os.chmod(zero_dir, 0o000)\n"
        "    ro_dir = cache / 'ro_symlink_dir'\n"
        "    ro_dir.mkdir(exist_ok=True)\n"
        f"    os.symlink({str(external_target)!r}, ro_dir / 'ext-link')\n"
        "    os.chmod(ro_dir, 0o500)\n"
        "    if mode == 'TIMEOUT':\n"
        "        os.chmod(cache, 0o000)\n"
        "    sys.stdout.write(json.dumps({'event': 'init', 'conversation_id': 'c1', 'init': {'cwd': os.getcwd(), 'agent': 'ergora-task-mcp'}}) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(30)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    binding = {"tool": "antigravity-cli", "executable": str(fake_agy), "effort": "low"}

    # 1. Success with a 0o000 subdirectory inside scratch cleans up without TypeError or turning succeeded into failed.
    out_ok = tmp_path / "run-ok-zero"
    doc_ok = agents.invoke(binding, "reviewer", "SUCCEED_ZERO_MODE", cwd, out_ok, 10,
                           mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "lc-ok"))
    assert doc_ok["status"] == "succeeded", doc_ok
    saved_ok = json.loads((out_ok.with_name(out_ok.name + ".protocol") / "landlock-readonly.json").read_text(encoding="utf-8"))
    assert not Path(saved_ok["workspace"]).parent.exists()

    # 2. Non-zero exit failure cleans up scratch and staged antigravity-oauth-token copy.
    out_fail = tmp_path / "run-fail"
    doc_fail = agents.invoke(binding, "reviewer", "FAIL", cwd, out_fail, 10,
                             mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "lc-fail"))
    assert doc_fail["status"] == "failed"
    saved_fail = json.loads((out_fail.with_name(out_fail.name + ".protocol") / "landlock-readonly.json").read_text(encoding="utf-8"))
    assert not Path(saved_fail["workspace"]).parent.exists()

    # 3. Ordinary timeout with 0o000 subdir and 0o500 dir containing external symlink
    #    cleans up scratch completely without mutating scratch.parent (custom_tmp) or external_target permissions.
    out_timeout = tmp_path / "run-timeout"
    doc_timeout = agents.invoke(binding, "reviewer", "TIMEOUT", cwd, out_timeout, 1,
                                mode="task-mcp", task_mcp=_minimal_task_mcp_server(scope_dir, "lc-to"))
    assert doc_timeout["status"] == "timed_out"
    policy = out_timeout.with_name(out_timeout.name + ".protocol") / "landlock-readonly.json"
    runtime = Path(json.loads(policy.read_text(encoding="utf-8"))["workspace"])
    assert not runtime.parent.exists()
    assert (custom_tmp.stat().st_mode & 0o7777) == 0o755
    assert external_target.read_text(encoding="utf-8") == "must-stay-intact\n"
    assert (external_target.stat().st_mode & 0o7777) == 0o600

    # 4. Give in-flight STOP a dedicated supervisor so it cannot reap pytest's other children.
    out_stop = tmp_path / "run-stop"
    controller = """
import json, sys
from pathlib import Path
from ergora.agents.attempts import invocation

binding, server = json.load(sys.stdin)
started = []
result = invocation.invoke(binding, "reviewer", "STOP", Path(sys.argv[1]), Path(sys.argv[2]), 15,
                           mode="task-mcp", task_mcp=server, supervised=True,
                           on_start=started.append, stop_requested=lambda: bool(started))
print(json.dumps([result["status"], len(started)]))
"""
    stopped = subprocess.run(
        [sys.executable, "-c", controller, str(cwd), str(out_stop)],
        input=json.dumps([binding, _minimal_task_mcp_server(scope_dir, "lc-stop")]),
        capture_output=True, text=True, timeout=30,
    )
    assert stopped.returncode == 0, stopped.stderr
    assert json.loads(stopped.stdout) == ["cancelled", 1]
    saved_stop = json.loads((out_stop.with_name(out_stop.name + ".protocol") / "landlock-readonly.json").read_text(encoding="utf-8"))
    assert not Path(saved_stop["workspace"]).parent.exists()

    # 5. Pre-spawn STOP also removes staged scratch before the native process starts.
    out_prespawn = tmp_path / "run-prespawn-stop"
    doc_prespawn = agents.invoke(
        binding,
        "reviewer",
        "STOP",
        cwd,
        out_prespawn,
        15,
        mode="task-mcp",
        task_mcp=_minimal_task_mcp_server(scope_dir, "lc-pre"),
        stop_requested=lambda: True,
    )
    assert doc_prespawn["status"] == "cancelled"
    saved_prespawn = json.loads((out_prespawn.with_name(out_prespawn.name + ".protocol") / "landlock-readonly.json").read_text(encoding="utf-8"))
    runtime = Path(saved_prespawn["workspace"])
    assert runtime.name == "runtime" and not runtime.parent.exists()

    # Original host auth token remains intact with original 0o600 permissions throughout all lifecycle paths.
    assert host_token.read_text(encoding="utf-8") == "synthetic-oauth-token\n"
    assert (host_token.stat().st_mode & 0o7777) == 0o600

    # 6. Deeply nested (>1100 levels) scratch tree cleans up iteratively in O(1) FDs without RecursionError or EMFILE.
    deep_scratch = custom_tmp / "ergora-agy-ro-deep-nesting"
    deep_scratch.mkdir(mode=0o700)
    cur_fd = os.open(deep_scratch, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for _ in range(1100):
            os.mkdir("d", 0o700, dir_fd=cur_fd)
            next_fd = os.open("d", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
        leaf_fd = os.open("leaf.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=cur_fd)
        os.close(leaf_fd)
    finally:
        os.close(cur_fd)
    antigravity._rmtree_readonly_scratch(deep_scratch)
    assert not deep_scratch.exists()

    # 7. BaseException / MemoryError during ascent or descent never leaks FDs or masks KeyboardInterrupt with EBADF.
    kb_scratch = custom_tmp / "ergora-agy-ro-kb-interrupt"
    (kb_scratch / "sub").mkdir(parents=True)
    before_fds = set(os.listdir("/proc/self/fd"))
    orig_fstat = os.fstat
    fstat_calls = {"count": 0}

    def _interrupt_on_second_fstat(fd: int):
        fstat_calls["count"] += 1
        if fstat_calls["count"] == 2:
            raise KeyboardInterrupt("simulated interrupt during ascent")
        return orig_fstat(fd)

    with monkeypatch.context() as kb_ctx:
        kb_ctx.setattr(os, "fstat", _interrupt_on_second_fstat)
        with pytest.raises(KeyboardInterrupt, match="simulated interrupt during ascent"):
            antigravity._rmtree_readonly_scratch(kb_scratch)
    assert set(os.listdir("/proc/self/fd")) == before_fds

    orig_listdir = os.listdir
    listdir_calls = {"count": 0}

    def _oom_on_second_listdir(target):
        listdir_calls["count"] += 1
        if listdir_calls["count"] == 2:
            raise MemoryError("simulated oom during descent")
        return orig_listdir(target)

    with monkeypatch.context() as oom_ctx:
        oom_ctx.setattr(os, "listdir", _oom_on_second_listdir)
        with pytest.raises(MemoryError, match="simulated oom during descent"):
            antigravity._rmtree_readonly_scratch(kb_scratch)
    assert set(os.listdir("/proc/self/fd")) == before_fds
    antigravity._rmtree_readonly_scratch(kb_scratch)
    assert not kb_scratch.exists()
    monkeypatch.setattr(tempfile, "tempdir", None)


@pytest.mark.parametrize("mode", ["text-only", "task-mcp"])
def test_antigravity_restricted_system_message_must_be_inert_and_bound(tmp_path, mode):
    req = Invocation("reviewer", "Inspect.", tmp_path, tmp_path / "proto", 30, None, mode=mode)
    req.protocol.mkdir()
    step = {"conversation_id": "turn", "step_index": 1, "step_type": "system_message",
            "state": "DONE", "duration_seconds": 0.000044674}
    events = [
        {"event": "init", "conversation_id": "turn", "init": {"cwd": str(tmp_path), "agent": "ergora-task-mcp"}},
        {"event": "step_update", "step_update": step},
        {"event": "result", "result": {"conversation_id": "turn", "status": "SUCCESS", "num_turns": 1}},
    ]

    def terminal(update):
        events[1]["step_update"] = {**step, **update}
        (tmp_path / "stdout.txt").write_text("".join(json.dumps(event) + "\n" for event in events))
        return antigravity.AntigravityBackend._terminal(tmp_path, req)

    assert terminal({})["status"] == "SUCCESS"
    for update, reason in [
        ({"tool_name": "mcp_ergora_task_read"}, "unexpected tool metadata"),
        ({"tool_info": {}}, "unexpected tool metadata"),
        ({"subagent_info": {}}, "unexpected metadata"),
        ({"delegation": "worker"}, "unexpected metadata"),
        ({"conversation_id": "foreign"}, "unknown conversation"),
        ({"conversation_id": None}, "unknown conversation"),
    ]:
        with pytest.raises(ValueError, match=reason):
            terminal(update)


def test_antigravity_checkpoint_step_allowed_in_task_mcp_only_without_tool_metadata(tmp_path):
    ws = tmp_path / "ws"
    proto = tmp_path / "proto"
    ws.mkdir()
    proto.mkdir()
    cid = "cid-checkpoint-1"
    payload = {"summary": "Reviewed", "decision": "approve", "artifacts": {"response": "Verified"}}
    checkpoint_step = {
        "conversation_id": cid,
        "step_index": 230,
        "state": "DONE",
        "step_type": "checkpoint",
        "duration_seconds": 60.6,
        "usage": {
            "input_tokens": 23007,
            "output_tokens": 6830,
            "cache_read_tokens": 502889,
            "total_tokens": 29837,
        },
    }
    init_ev = {"event": "init", "conversation_id": cid, "init": {"cwd": str(ws), "agent": "ergora-task-mcp"}}
    read_ev = {
        "event": "step_update",
        "step_update": {
            "conversation_id": cid,
            "step_index": 229,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "mcp_ergora_task_read",
            "tool_info": {"name": "mcp_ergora_task_read"},
        },
    }
    checkpoint_ev = {"event": "step_update", "step_update": checkpoint_step}
    result_ev = {
        "event": "result",
        "conversation_id": cid,
        "result": {
            "conversation_id": cid,
            "status": "SUCCESS",
            "num_turns": 1,
            "response": "Verified",
            "structured_output": payload,
        },
    }

    def write_stream(name: str, events: list[dict]) -> Path:
        out = tmp_path / name
        out.mkdir()
        (out / "stdout.txt").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        return out

    adapter = agent_backends.for_binding({"tool": "antigravity-cli"})
    schema = agent_definitions.result_schema(["response"], review=True)
    req_task_mcp = Invocation("reviewer", "Inspect.", ws, proto, 30, schema, mode="task-mcp")

    # 1. Valid checkpoint step in task-mcp passes _terminal, read_result, and live stream tracker.
    ok_events = [init_ev, read_ev, checkpoint_ev, result_ev]
    ok_out = write_stream("out-checkpoint-ok", ok_events)
    assert antigravity.AntigravityBackend._terminal(ok_out, req_task_mcp)["status"] == "SUCCESS"
    assert adapter.read_result(ok_out, req_task_mcp) == payload
    tracker = agents._StageTimingTracker("antigravity-cli", "task-mcp", task_tools=["list", "read"])
    for event in ok_events:
        tracker.on_output("stdout", (json.dumps(event) + "\n").encode("utf-8"), tracker.mono_start)
    tracker.on_exit(tracker.mono_start)
    assert tracker.disallowed_tool_error is None

    # 2. checkpoint carrying tool_name or tool_info fails closed in task-mcp.
    for label, extra in (
        ("with-tool-name", {"tool_name": "mcp_ergora_task_read"}),
        ("with-tool-info", {"tool_info": {"name": "mcp_ergora_task_read"}}),
    ):
        bad_out = write_stream(
            f"out-checkpoint-{label}",
            [init_ev, {"event": "step_update", "step_update": {**checkpoint_step, **extra}}, result_ev],
        )
        with pytest.raises(ValueError, match="non-tool step carried unexpected tool metadata"):
            adapter.read_result(bad_out, req_task_mcp)

    # 3. checkpoint remains forbidden in text-only mode.
    req_text_only = Invocation("reviewer", "Inspect.", ws, proto, 30, schema, mode="text-only")
    text_init = {"event": "init", "conversation_id": cid, "init": {"cwd": str(ws)}}
    text_out = write_stream("out-checkpoint-text-only", [text_init, checkpoint_ev, result_ev])
    with pytest.raises(ValueError, match="executed disallowed step: checkpoint"):
        adapter.read_result(text_out, req_text_only)

    # 4. Transient non-tool error_message steps (emitted on long task-mcp retries) follow the same boundary.
    err_step = {
        "conversation_id": cid,
        "step_index": 231,
        "state": "DONE",
        "step_type": "error_message",
        "duration_seconds": 0,
    }
    err_ev = {"event": "step_update", "step_update": err_step}
    err_ok_out = write_stream("out-error-message-ok", [init_ev, read_ev, err_ev, result_ev])
    assert antigravity.AntigravityBackend._terminal(err_ok_out, req_task_mcp)["status"] == "SUCCESS"
    assert adapter.read_result(err_ok_out, req_task_mcp) == payload
    err_bad_out = write_stream(
        "out-error-message-tool",
        [init_ev, {"event": "step_update", "step_update": {**err_step, "tool_name": "mcp_ergora_task_read"}}, result_ev],
    )
    with pytest.raises(ValueError, match="non-tool step carried unexpected tool metadata"):
        adapter.read_result(err_bad_out, req_task_mcp)
    err_text_out = write_stream("out-error-message-text-only", [text_init, err_ev, result_ev])
    with pytest.raises(ValueError, match="executed disallowed step: error_message"):
        adapter.read_result(err_text_out, req_text_only)


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity task-mcp requires Linux Landlock LSM")
def test_antigravity_task_mcp_rejects_oversized_scope_response_limit(tmp_path, monkeypatch):
    import ergora.agents.mcp.server as task_mcp
    from ergora.identity import canonical_json_bytes, canonical_sha256

    monkeypatch.setattr(
        landlock,
        "probe_landlock",
        lambda: landlock.LandlockProbe(True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"),
    )
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    fake_agy = tmp_path / "fake-agy"
    fake_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_agy.chmod(0o755)

    adapter = agent_backends.for_binding({"tool": "antigravity-cli", "executable": str(fake_agy)})
    assert adapter.max_task_mcp_response_bytes() == 9_216

    def make_server(run_id: str, limit: int | None) -> dict:
        scope_path = tmp_path / f"{run_id}.scope.json"
        doc = {
            "schema_version": 1,
            "kind": "task-mcp-scope",
            "run_id": run_id,
            "input_digest": "a" * 64,
            "instance": "root/review",
            "tools": ["list", "read"],
            "files": {},
        }
        if limit is not None:
            doc["max_response_bytes"] = limit
        scope_path.write_bytes(canonical_json_bytes(doc))
        return task_mcp.launch(
            {**doc, "path": str(scope_path), "sha256": canonical_sha256(doc)},
            tmp_path / f"{run_id}.mcp-native.jsonl",
        )

    cwd, proto_bad, proto_missing, proto_ok = (
        tmp_path / "cwd", tmp_path / "proto-bad", tmp_path / "proto-missing", tmp_path / "proto-ok",
    )
    for directory in (cwd, proto_bad, proto_missing, proto_ok):
        directory.mkdir()

    with pytest.raises(ValueError, match="requires max_response_bytes within CLI truncation ceiling"):
        adapter.command(
            Invocation("reviewer", "Inspect.", cwd, proto_bad, 30, None, mode="task-mcp", task_mcp=make_server("1" * 32, 9_217))
        )
    assert list(proto_bad.iterdir()) == [] and list(cwd.iterdir()) == []

    with pytest.raises(ValueError, match="requires max_response_bytes within CLI truncation ceiling"):
        adapter.command(
            Invocation("reviewer", "Inspect.", cwd, proto_missing, 30, None, mode="task-mcp", task_mcp=make_server("3" * 32, None))
        )
    assert list(proto_missing.iterdir()) == [] and list(cwd.iterdir()) == []

    req_ok = Invocation("reviewer", "Inspect.", cwd, proto_ok, 30, None, mode="task-mcp", task_mcp=make_server("2" * 32, 9_216))
    try:
        adapter.command(req_ok)
    finally:
        adapter.cleanup_invocation(req_ok)


@pytest.mark.skipif(sys.platform != "linux", reason="The isolated Antigravity launcher targets Linux")
def test_antigravity_isolated_launcher_forwards_proxy_case_variants(tmp_path):
    names = ("http_proxy", "https_proxy", "no_proxy", "all_proxy")
    proxies = {key: key for name in names for key in (name, name.upper())}
    result = subprocess.run(
        [sys.executable, "-c", antigravity._AGY_ISOLATED_EXEC_CODE, str(tmp_path / "home"), str(tmp_path / "tmp"),
         "task-mcp", sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        env={**os.environ, **proxies, "UNRELATED_TEST_VARIABLE": "omitted"},
        check=True, capture_output=True, timeout=15,
    )
    observed = json.loads(result.stdout)
    assert proxies.items() <= observed.items() and "UNRELATED_TEST_VARIABLE" not in observed
