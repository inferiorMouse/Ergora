"""Regression tests for DEFECT-BENCH-03/04/06 backend gates and CLI file-path UX."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ergora.agents import backends as agent_backends
from ergora.agents import invocation as agents
from ergora.agents.backend_adapters import antigravity
from ergora.agents.backends import Invocation
from ergora.configuration import catalog as components
from ergora.definitions import agents as agent_definitions
from ergora.interfaces import cli
from ergora.runtime import landlock

_VALID_AGY_RULE_RE = re.compile(
    r"^(command|read_file|write_file|read_url|mcp|execute_url|download_url|unsandboxed)\s*\(.*\)$"
)


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity restricted modes require Linux or WSL2")
@pytest.mark.parametrize("mode", ["text-only", "readonly-tools", "task-mcp"])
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
    readonly_calls = []

    def prepare_readonly(self, request, argv):
        readonly_calls.append(request)
        return argv, ""

    monkeypatch.setattr(antigravity.AntigravityBackend, "_prepare_isolated_tools", prepare_readonly)
    if size > 190_000:
        with pytest.raises(ValueError, match="190,001 UTF-8 bytes.*190,000.*agy 1.5.22.*reprepare"):
            adapter.command(request)
        assert not readonly_calls and not list(cwd.iterdir()) and not list(protocol.iterdir())
    else:
        _, stdin = adapter.command(request)
        content = json.loads(stdin)["message"]["content"]
        assert content.partition("\n\n")[2].encode("utf-8") == prompt.encode("utf-8")
        assert readonly_calls == ([] if mode == "text-only" else [request])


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
    "model, effort",
    [
        ("gemini-4-neon-xhigh", "xhigh"),
        ("gemini-4-neon-xhigh", None),
        ("gemini-4-neon", "high"),
        ("gemini-2.5-pro", "high"),
        ("private-provider:gemini-4-neon-xhigh", "high"),
        ("gemini-4-carbon-xhigh", "high"),
    ],
)
def test_antigravity_command_preserves_model_and_matching_or_omitted_effort(tmp_path, model, effort):
    binding = {"tool": "antigravity-cli", "model": model}
    if effort is not None:
        binding["effort"] = effort
    adapter = agent_backends.for_binding(binding)
    if sys.platform == "linux":
        adapter.check_invocation()
    argv, _ = adapter.command(Invocation("reviewer", "Inspect.", tmp_path, tmp_path / "protocol", 30, None))

    assert f"--model={model}" in argv
    if effort is None:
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
        assert stat.S_IMODE(hooks_path.stat().st_mode) == 0o600
        assert stat.S_IMODE((proto_text / "agy-text-only-hook.py").stat().st_mode) == 0o600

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
        (["run", "agent", "run", "--help"], "--prompt FILE"),
        (["run", "agent", "continue", "--help"], "--prompt FILE"),
        (["workflow", "prepare", "--help"], "--task FILE"),
        (["workflow", "prepare-from-manifest", "--help"], "--task FILE"),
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
        (lambda home, bad: ["--home", str(home), "run", "agent", "run", "demo", "inspector", "--prompt", bad], "--prompt"),
        (
            lambda home, bad: [
                "--home",
                str(home),
                "run", "agent",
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
                "workflow",
                "prepare",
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
                "workflow",
                "prepare-from-manifest",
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


def test_antigravity_readonly_tools_contract_settings_and_fail_closed_guards(tmp_path, monkeypatch):
    assert agent_backends.supports_mode("antigravity-cli", "readonly-tools")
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

    # Refuse unsupported hosts before launch and report unsupported capabilities.
    monkeypatch.setattr(
        landlock,
        "probe_landlock",
        lambda: landlock.LandlockProbe(False, None, "linux", "x86_64", 0, "simulated disabled"),
    )
    policy_unavail = adapter.composition_policy("readonly-tools")
    assert policy_unavail["mode"] == "readonly-tools"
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
        adapter.check_mode("readonly-tools")
    proto_fail = tmp_path / "proto-fail"
    proto_fail.mkdir()
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "existing.py").write_text("VALUE = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match=unsupported_host):
        adapter.command(Invocation("reviewer", "Inspect.", ws, proto_fail, 30, None, mode="readonly-tools"))
    assert not (proto_fail / "readonly-scratch").exists()
    assert not (proto_fail / "landlock-readonly.json").exists()
    if sys.platform != "linux":
        return

    # Supported Landlock: verify isolated launcher (-I), narrow allowlists, isolated HOME, and zero ws pollution.
    monkeypatch.setattr(
        landlock,
        "probe_landlock",
        lambda: landlock.LandlockProbe(True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"),
    )
    adapter.check_mode("readonly-tools")
    policy_ok = adapter.composition_policy("readonly-tools")
    assert policy_ok["capabilities"]["backend_sandbox"]["status"] == "enforced"
    assert policy_ok["capabilities"]["host_isolation"]["status"] == "enforced"
    assert policy_ok["capabilities"]["write"]["status"] == "unsupported"
    assert policy_ok["capabilities"]["shell"]["status"] == "unsupported"
    assert "read_file" in policy_ok["native_companion_tools"]
    assert "run_command" not in policy_ok["native_companion_tools"]
    assert "PreToolUse allowlist" in policy_ok["ambient_configuration"]

    proto_ok = tmp_path / "proto-ok"
    proto_ok.mkdir()
    argv, stdin_text = adapter.command(
        Invocation("reviewer", "Inspect repo.", ws, proto_ok, 30, None, mode="readonly-tools")
    )
    notice, separator, task = json.loads(stdin_text)["message"]["content"].partition("\n\n")
    assert separator and task == "Inspect repo."
    assert "Do not invoke subagents" in notice
    assert sorted(p.name for p in ws.iterdir()) == ["existing.py"]
    assert argv[:3] == [sys.executable, "-I", str(Path(landlock.__file__).resolve())]
    assert "-m" not in argv[:5]
    assert "--sandbox" not in argv
    assert "--mode" not in argv
    assert "--disable-slash-commands" in argv
    assert "--policy-json" in argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    deny = settings["permissions"]["deny"]
    assert all(_VALID_AGY_RULE_RE.match(rule) for rule in deny), deny
    assert {"write_file(*)", "write_file(/)", "mcp(*)", "read_url(*)", "download_url(*)", "execute_url(*)", "unsandboxed(*)"} <= set(deny)
    assert "read_file(*)" not in deny and "command(*)" in deny

    policy_file = proto_ok / "landlock-readonly.json"
    saved_policy = json.loads(policy_file.read_text(encoding="utf-8"))
    scratch_dir = Path(saved_policy["workspace"])
    iso_cli = scratch_dir / "home" / ".gemini" / "antigravity-cli"
    iso_config = iso_cli.parent / "config"
    assert saved_policy["mode"] == "landlock-workspace"
    assert saved_policy["network_isolated"] is False
    assert not scratch_dir.is_relative_to(proto_ok.resolve())
    assert scratch_dir.name.startswith("ergora-agy-ro-")
    assert str(fake_agy.resolve()) in argv
    assert str(ws.resolve()) in saved_policy["readonly_paths"]
    assert str(fake_agy.resolve()) in saved_policy["readonly_paths"]
    assert str((fake_home / ".local").resolve()) not in saved_policy["readonly_paths"]
    assert str(host_local_bin.resolve()) not in saved_policy["readonly_paths"]
    assert str(proto_ok.parent.resolve()) not in saved_policy["readonly_paths"]
    assert str(ws.resolve()) not in saved_policy["writable_paths"]
    assert str((fake_home / ".gemini").resolve()) not in saved_policy["writable_paths"]
    assert str((fake_home / ".gemini").resolve()) not in saved_policy["readonly_paths"]
    assert str((host_gemini_cli / "antigravity-oauth-token").resolve()) in saved_policy["readonly_paths"]
    assert str((host_gemini_cli / "settings.json").resolve()) not in saved_policy["readonly_paths"]
    assert str(scratch_dir.resolve()) in saved_policy["writable_paths"]
    assert stat.S_IMODE(scratch_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(policy_file.stat().st_mode) == 0o600
    assert sorted(p.name for p in iso_cli.iterdir()) == ["antigravity-oauth-token", "installation_id", "settings.json"]
    assert json.loads((iso_cli / "settings.json").read_text(encoding="utf-8")) == {
        "enableTerminalSandbox": False,
        "toolPermission": "always-proceed",
    }
    assert (iso_cli / "antigravity-oauth-token").is_symlink()
    assert (iso_cli / "antigravity-oauth-token").resolve() == (host_gemini_cli / "antigravity-oauth-token").resolve()
    assert sorted(p.name for p in iso_config.iterdir()) == ["ergora-readonly-tools-hook.py", "hooks.json"]
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in iso_config.iterdir())
    assert "PreToolUse" in json.loads((iso_config / "hooks.json").read_text(encoding="utf-8"))[
        "ergora-readonly-tools-allowlist"
    ]
    assert sorted(p.name for p in proto_ok.iterdir()) == ["landlock-readonly.json"]
    shutil.rmtree(scratch_dir, ignore_errors=True)

    # Reject symlinked cwd, workspace/protocol bidirectional overlap, ws == HOME, PATH-hijack bare exe, and workspace hooks/settings.
    ws_link = tmp_path / "ws-link"
    ws_link.symlink_to(ws)
    proto_link = tmp_path / "proto-link"
    proto_link.mkdir()
    with pytest.raises(ValueError, match="non-symlink directory"):
        adapter.command(Invocation("reviewer", "Inspect.", ws_link, proto_link, 30, None, mode="readonly-tools"))
    assert list(proto_link.iterdir()) == []

    proto_in_ws = ws / "nested-proto"
    proto_in_ws.mkdir()
    with pytest.raises(ValueError, match="must not overlap with the protocol directory"):
        adapter.command(Invocation("reviewer", "Inspect.", ws, proto_in_ws, 30, None, mode="readonly-tools"))
    proto_in_ws.rmdir()

    ws_in_proto = tmp_path / "proto-parent" / "ws-inside"
    ws_in_proto.mkdir(parents=True)
    with pytest.raises(ValueError, match="must not overlap with the protocol directory"):
        adapter.command(
            Invocation("reviewer", "Inspect.", ws_in_proto, ws_in_proto.parent, 30, None, mode="readonly-tools")
        )

    proto_home = tmp_path / "proto-home"
    proto_home.mkdir()
    with pytest.raises(ValueError, match="user home directory"):
        adapter.command(Invocation("reviewer", "Inspect.", fake_home, proto_home, 30, None, mode="readonly-tools"))
    assert list(proto_home.iterdir()) == []

    # Reject bare executable resolving inside untrusted workspace (e.g. PATH containing workspace or '.').
    ws_rogue_agy = ws / "rogue-agy"
    ws_rogue_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ws_rogue_agy.chmod(0o755)
    monkeypatch.setenv("PATH", f"{ws}:{os.environ.get('PATH', '')}")
    bare_adapter = agent_backends.for_binding({"tool": "antigravity-cli", "executable": "rogue-agy"})
    proto_bare = tmp_path / "proto-bare"
    proto_bare.mkdir()
    with pytest.raises(ValueError, match="bare executable resolved inside the workspace"):
        bare_adapter.command(Invocation("reviewer", "Inspect.", ws, proto_bare, 30, None, mode="readonly-tools"))
    ws_rogue_agy.unlink()

    for rel in (
        ".agents/config.json",
        ".agents/hooks.json",
        ".agents/plugins.txt",
        ".agents/agents.txt",
        ".agents/sidecars",
        ".agent/plugins.json",
        ".agent/skills.txt",
        "_agents/mcp_config.json",
        ".gemini/config.json",
        ".gemini/plugins.txt",
        ".gemini/settings.json",
        ".gemini/antigravity-cli",
    ):
        bad_ws = tmp_path / f"bad-{rel.replace('/', '-')}"
        target = bad_ws / rel
        target.parent.mkdir(parents=True)
        target.write_text("{}\n", encoding="utf-8")
        proto_hook = tmp_path / f"proto-{rel.replace('/', '-')}"
        proto_hook.mkdir()
        with pytest.raises(ValueError, match="active workspace customization entry"):
            adapter.command(Invocation("reviewer", "Inspect.", bad_ws, proto_hook, 30, None, mode="readonly-tools"))
        assert list(proto_hook.iterdir()) == []

    # Reject non-executable file and expand ~/... executable paths cleanly without joining into workspace.
    non_exec = tmp_path / "non-exec-agy"
    non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    non_exec.chmod(0o644)
    proto_non_exec = tmp_path / "proto-non-exec"
    proto_non_exec.mkdir()
    with pytest.raises(ValueError, match="existing executable file"):
        agent_backends.for_binding({"tool": "antigravity-cli", "executable": str(non_exec)}).command(
            Invocation("reviewer", "Inspect.", ws, proto_non_exec, 30, None, mode="readonly-tools")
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
    tilde_req = Invocation("reviewer", "Inspect.", ws, proto_tilde, 30, None, mode="readonly-tools")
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
            adapter.command(Invocation("reviewer", "Inspect.", ws, proto_in_runs, 30, None, mode="readonly-tools"))
    assert list(proto_in_runs.iterdir()) == []

    # Symlinked .agents directory in workspace also fails closed.
    sym_ws = tmp_path / "sym-agents-ws"
    sym_ws.mkdir()
    (sym_ws / ".agents").symlink_to(tmp_path)
    proto_sym = tmp_path / "proto-sym"
    proto_sym.mkdir()
    with pytest.raises(ValueError, match="symlink workspace customization path"):
        adapter.command(Invocation("reviewer", "Inspect.", sym_ws, proto_sym, 30, None, mode="readonly-tools"))

    # FIFO auth file in host ~/.gemini fails closed immediately without blocking.
    fifo_home = tmp_path / "fifo-home"
    fifo_cli = fifo_home / ".gemini" / "antigravity-cli"
    fifo_cli.mkdir(parents=True)
    os.mkfifo(fifo_cli / "antigravity-oauth-token")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fifo_home))
    proto_fifo = tmp_path / "proto-fifo"
    proto_fifo.mkdir()
    with pytest.raises(ValueError, match="invalid auth file"):
        adapter.command(Invocation("reviewer", "Inspect.", ws, proto_fifo, 30, None, mode="readonly-tools"))
    assert list(proto_fifo.iterdir()) == []


@pytest.mark.parametrize("mode", ["readonly-tools", "task-mcp"])
def test_antigravity_isolated_stream_audit_allows_readonly_and_rejects_disallowed(tmp_path, mode):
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

    # Valid read-only tool calls pass.
    allowed = ["read_file"] if mode == "readonly-tools" else ["mcp_ergora_task_list", "mcp_ergora_task_read", "finish"]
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


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity restricted modes require Linux or WSL2")
def test_readonly_evidence_files_reject_unsupported_modes_and_unsafe_names(tmp_path, monkeypatch):
    monkeypatch.setattr(
        landlock, "probe_landlock",
        lambda: landlock.LandlockProbe(True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"),
    )
    cwd = tmp_path / "repo"
    cwd.mkdir()
    output = tmp_path / "output"
    manifest = ("manifest.json", b"{}")
    for backend, mode in (("codex", "text-only"), ("antigravity-cli", "native"), ("antigravity-cli", "text-only")):
        with pytest.raises(ValueError, match="require antigravity-cli in readonly-tools mode"):
            agents.invoke({"tool": backend}, "reviewer", "Inspect.", cwd, output, 10,
                          mode=mode, readonly_evidence_files=(manifest,))

    for files, error in (
        ((("segment.txt", b"body"),), "require manifest.json"),
        ((manifest, manifest), "filenames must be unique"),
        ((manifest, ("../outside.txt", b"body")), "ordinary filename"),
        ((manifest, ("fake\\segment.txt", b"body")), "ordinary filename"),
    ):
        with pytest.raises(ValueError, match=error):
            agents.invoke({"tool": "antigravity-cli"}, "reviewer", "Inspect.", cwd, output, 10,
                          mode="readonly-tools", readonly_evidence_files=files)
    assert list(tmp_path.iterdir()) == [cwd]


@pytest.mark.skipif(
    sys.platform != "linux" or not landlock.probe_landlock().supported,
    reason="Requires Linux kernel with Landlock LSM",
)
def test_antigravity_readonly_evidence_uses_sealed_sibling_and_preserves_frozen_prompt(tmp_path, monkeypatch):
    home = tmp_path / "source-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cwd = tmp_path / "repo"
    cwd.mkdir()
    (cwd / "source.txt").write_bytes(b"registered workspace")
    decoy = tmp_path / "outside.txt"
    decoy.write_bytes(b"outside evidence grant")
    fake_agy = tmp_path / "read-evidence"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, os, re, sys\n"
        "from pathlib import Path\n"
        "content = json.loads(sys.stdin.readline())['message']['content']\n"
        "notice, _, prompt = content.partition('\\n\\n')\n"
        "assert prompt == 'Inspect. 证据。'\n"
        "match = re.search(r'with read_file at (.+?)\\. Use it', notice)\n"
        "manifest = Path(json.loads(match[1]))\n"
        "evidence = manifest.parent\n"
        "runtime = Path.home().parent\n"
        "assert runtime.name == 'runtime' and evidence.name == 'evidence' and runtime.parent == evidence.parent\n"
        "assert (evidence.stat().st_mode & 0o777) == 0o500\n"
        "item = evidence / json.loads(manifest.read_bytes())['file']\n"
        "assert (item.stat().st_mode & 0o777) == 0o444\n"
        "assert item.read_bytes() == '原证据\\r\\n'.encode()\n"
        "assert (Path.cwd() / 'source.txt').read_bytes() == b'registered workspace'\n"
        "assert os.environ['TMPDIR'] == str(runtime / 'tmp')\n"
        "def denied(action):\n"
        "    try:\n"
        "        action()\n"
        "    except PermissionError:\n"
        "        return True\n"
        "    return False\n"
        "assert denied(lambda: item.write_bytes(b'overwrite'))\n"
        "assert denied(lambda: (evidence / 'new').write_bytes(b'new'))\n"
        "assert denied(lambda: (evidence.parent / 'new').write_bytes(b'new'))\n"
        f"assert denied(lambda: Path({str(decoy)!r}).read_bytes())\n"
        "cid = 'sealed-evidence-test'\n"
        "print(json.dumps({'event':'init','conversation_id':cid,'init':{'cwd':str(Path.cwd())}}))\n"
        "print(json.dumps({'event':'step_update','step_update':{'conversation_id':cid,'step_type':'tool','tool_name':'read_file','state':'DONE'}}))\n"
        "print(json.dumps({'event':'result','result':{'conversation_id':cid,'status':'SUCCESS','num_turns':1,'response':'verified'}}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o700)
    binding = {"tool": "antigravity-cli", "executable": str(fake_agy)}
    output = tmp_path / "output"
    prompt = "Inspect. 证据。"
    files = (("manifest.json", b'{"file":"segment.txt"}'), ("segment.txt", "原证据\r\n".encode()))
    result = agents.invoke(binding, "reviewer", prompt, cwd, output, 10,
                           mode="readonly-tools", readonly_evidence_files=files)
    assert result["status"] == "succeeded", (output / "stderr.txt").read_text()
    protocol = output.with_name("output.protocol")
    policy = json.loads((protocol / "landlock-readonly.json").read_text())
    runtime = Path(policy["workspace"])
    evidence = runtime.with_name("evidence")
    assert not runtime.parent.exists()
    assert str(evidence) in policy["readonly_paths"] and str(runtime) in policy["writable_paths"]
    assert str(runtime.parent) not in policy["writable_paths"]
    assert (protocol / "prompt.txt").read_bytes() == prompt.encode()
    assert not (protocol / "segment.txt").exists()
    assert decoy.read_bytes() == b"outside evidence grant"


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity readonly-tools requires Linux or WSL2")
def test_antigravity_readonly_evidence_cleanup_recovers_only_its_original_scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(
        landlock, "probe_landlock",
        lambda: landlock.LandlockProbe(True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"),
    )
    host_home = tmp_path / "home"
    host_home.mkdir()
    monkeypatch.setenv("HOME", str(host_home))
    cwd = tmp_path / "checkout"
    cwd.mkdir()
    protocol = tmp_path / "protocol"
    foreign_protocol = tmp_path / "foreign-protocol"
    ordinary_protocol = tmp_path / "ordinary-protocol"
    protocol.mkdir()
    foreign_protocol.mkdir()
    ordinary_protocol.mkdir()
    binding = {"tool": "antigravity-cli", "executable": sys.executable}
    files = (("manifest.json", b"{}"),)
    request = Invocation("reviewer", "Inspect.", cwd, protocol, 10, None,
                         mode="readonly-tools", readonly_evidence_files=files)
    foreign_request = Invocation("reviewer", "Inspect.", cwd, foreign_protocol, 10, None,
                                 mode="readonly-tools", readonly_evidence_files=files)
    ordinary_request = Invocation("reviewer", "Inspect.", cwd, ordinary_protocol, 10, None, mode="readonly-tools")
    original = agent_backends.for_binding(binding)
    recovered = agent_backends.for_binding(binding)
    policy_path = protocol / "landlock-readonly.json"
    stage_evidence = antigravity._stage_readonly_evidence

    def stage_after_publishing_cleanup_locator(evidence, staged_files):
        saved_runtime = Path(json.loads(policy_path.read_bytes())["workspace"])
        assert saved_runtime.parent == evidence.parent
        stage_evidence(evidence, staged_files)

    with monkeypatch.context() as staging:
        staging.setattr(antigravity, "_stage_readonly_evidence", stage_after_publishing_cleanup_locator)
        original.command(request)
    original.command(foreign_request)
    original.command(ordinary_request)
    original_bytes = policy_path.read_bytes()
    owned = Path(json.loads(original_bytes)["workspace"]).parent
    foreign_bytes = (foreign_protocol / "landlock-readonly.json").read_bytes()
    foreign = Path(json.loads(foreign_bytes)["workspace"]).parent
    ordinary_bytes = (ordinary_protocol / "landlock-readonly.json").read_bytes()
    ordinary = Path(json.loads(ordinary_bytes)["workspace"])
    outside = tmp_path / owned.name
    outside.mkdir()
    (outside / "runtime").mkdir()
    try:
        for unowned in (ordinary_bytes, foreign_bytes, json.dumps({"workspace": str(foreign)}).encode(),
                        json.dumps({"workspace": str(outside / "runtime")}).encode()):
            policy_path.write_bytes(unowned)
            recovered.cleanup_invocation(request)
            assert (foreign / "evidence" / "manifest.json").read_bytes() == b"{}"
            assert owned.exists() and outside.exists() and ordinary.exists()
        policy_path.write_bytes(original_bytes)
        recovered.cleanup_invocation(request)
        assert not owned.exists()
        assert foreign.exists() and outside.exists() and ordinary.exists()
    finally:
        policy_path.write_bytes(original_bytes)
        original.cleanup_invocation(request)
        original.cleanup_invocation(foreign_request)
        original.cleanup_invocation(ordinary_request)
    assert not foreign.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity readonly-tools requires Linux or WSL2")
def test_antigravity_ordinary_readonly_cleanup_preserves_sibling_evidence_scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(
        landlock, "probe_landlock",
        lambda: landlock.LandlockProbe(True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"),
    )
    host_home = tmp_path / "home"
    host_home.mkdir()
    monkeypatch.setenv("HOME", str(host_home))
    cwd = tmp_path / "checkout"
    cwd.mkdir()
    evidence_protocol = tmp_path / "evidence-protocol"
    ordinary_protocol = tmp_path / "ordinary-protocol"
    evidence_protocol.mkdir()
    ordinary_protocol.mkdir()
    binding = {"tool": "antigravity-cli", "executable": sys.executable}
    evidence_request = Invocation(
        "reviewer", "Inspect.", cwd, evidence_protocol, 10, None,
        mode="readonly-tools", readonly_evidence_files=(("manifest.json", b"{}"),),
    )
    ordinary_request = Invocation(
        "reviewer", "Inspect.", cwd, ordinary_protocol, 10, None, mode="readonly-tools",
    )
    original = agent_backends.for_binding(binding)
    recovered = agent_backends.for_binding(binding)
    original.command(evidence_request)
    original.command(ordinary_request)
    evidence_policy = evidence_protocol / "landlock-readonly.json"
    ordinary_policy = ordinary_protocol / "landlock-readonly.json"
    evidence_bytes = evidence_policy.read_bytes()
    ordinary_bytes = ordinary_policy.read_bytes()
    owned = Path(json.loads(evidence_bytes)["workspace"]).parent
    ordinary = Path(json.loads(ordinary_bytes)["workspace"])
    try:
        for tampered in (
            evidence_bytes,
            json.dumps({"workspace": str(owned / "runtime")}).encode("utf-8"),
            json.dumps({"workspace": str(owned)}).encode("utf-8"),
            json.dumps({"workspace": str(owned / "evidence")}).encode("utf-8"),
        ):
            ordinary_policy.write_bytes(tampered)
            recovered.cleanup_invocation(ordinary_request)
            assert (owned / "evidence" / "manifest.json").read_bytes() == b"{}"
            assert (owned / "runtime").exists()
            assert owned.exists() and ordinary.exists()
        ordinary_policy.write_bytes(ordinary_bytes)
        recovered.cleanup_invocation(ordinary_request)
        assert not ordinary.exists()
        assert owned.exists() and (owned / "evidence" / "manifest.json").read_bytes() == b"{}"
    finally:
        ordinary_policy.write_bytes(ordinary_bytes)
        original.cleanup_invocation(ordinary_request)
        original.cleanup_invocation(evidence_request)
    assert not owned.exists()


@pytest.mark.skipif(
    sys.platform != "linux" or not landlock.probe_landlock().supported,
    reason="Requires Linux kernel with Landlock LSM",
)
def test_antigravity_readonly_tools_kernel_enforces_readonly_workspace_and_allows_reads(tmp_path, monkeypatch):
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
    monkeypatch.setenv("ERGORA_A2A_PEER_TOKEN", "parent-a2a-secret")

    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "hello.txt").write_text("KERNEL_READ_OK\n", encoding="utf-8")
    # Decoy modules inside untrusted workspace must never hijack pre-Landlock Python startup.
    (ws / "ctypes.py").write_text("raise RuntimeError('HIJACKED_CTYPES')\n", encoding="utf-8")
    decoy_pkg = ws / "ergora" / "runtime"
    decoy_pkg.mkdir(parents=True)
    (decoy_pkg / "landlock.py").write_text("raise RuntimeError('HIJACKED_LANDLOCK')\n", encoding="utf-8")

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
        "hook = json.loads(hook_file.read_text())['ergora-readonly-tools-allowlist']['PreToolUse'][0]\n"
        "assert hook['matcher'] == '*'\n"
        "hook_argv = shlex.split(hook['hooks'][0]['command'])\n"
        "def gate(tool_call):\n"
        "    raw = json.dumps({'hookEventName': 'PreToolUse', 'toolCall': tool_call})\n"
        "    result = subprocess.check_output(hook_argv, input=raw, text=True, timeout=5)\n"
        "    return json.loads(result)['decision']\n"
        "assert gate({'name': 'read_file'}) == gate({'name': 'finish'}) == 'allow'\n"
        "for name in ('invoke_subagent', 'define_subagent', 'run_workflow', 'schedule', 'run_command',\n"
        "             'edit_file', 'write_file', 'search_web', 'mcp__other__read_file', ' read_file', 'READ_FILE'):\n"
        "    assert gate({'name': name}) == 'deny', name\n"
        "assert gate({'name': 42}) == gate(None) == 'deny'\n"
        "content = (cwd / 'hello.txt').read_text(encoding='utf-8').strip()\n"
        "cat_out = subprocess.check_output(['cat', 'hello.txt'], text=True).strip()\n"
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
        "leaked_env = [k for k in os.environ if k.startswith('ANTIGRAVITY_') or k == 'ERGORA_A2A_PEER_TOKEN']\n"
        "cid = 'cid-ro-kernel'\n"
        "print(json.dumps({'event': 'init', 'conversation_id': cid, 'init': {'cwd': str(cwd)}}))\n"
        "print(json.dumps({'event': 'step_update', 'conversation_id': cid, 'step_update': {'conversation_id': cid, 'step_type': 'tool', 'tool_name': 'read_file', 'tool_info': {'name': 'read_file'}, 'state': 'DONE'}}))\n"
        "if 'TRIGGER_SUBAGENT' in payload['message']['content']:\n"
        "    print(json.dumps({'event': 'step_update', 'conversation_id': cid, 'step_update': {'conversation_id': cid, 'step_type': 'subagent', 'tool_name': 'invoke_subagent', 'subagent_info': {'subagents': []}, 'state': 'ERROR'}}), flush=True)\n"
        "    time.sleep(30)\n"
        "print(json.dumps({'event': 'result', 'conversation_id': cid, 'result': {'conversation_id': cid, 'status': 'SUCCESS', 'num_turns': 1, 'response': json.dumps({'content': content, 'cat': cat_out, 'tmp_ok': tmp_ok, 'write_denied': write_denied, 'host_gemini_denied': host_gemini_denied, 'host_tok_write_denied': host_tok_write_denied, 'host_settings_read_denied': host_settings_read_denied, 'host_secret_denied': host_secret_denied, 'sibling_denied': sibling_denied, 'iso_tok': iso_tok, 'env_tmp_aligned': env_tmp_aligned, 'leaked_env': leaked_env})}}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    out_ok = tmp_path / "run-ok"
    doc = agents.invoke(
        {"tool": "antigravity-cli", "executable": str(fake_agy), "effort": "low"},
        "reviewer",
        "Inspect hello.txt safely.",
        ws,
        out_ok,
        30,
        mode="readonly-tools",
    )
    assert doc["status"] == "succeeded", doc
    assert not (ws / "evil.txt").exists()
    assert not (host_gemini / "poison.json").exists()
    assert sorted(p.name for p in ws.iterdir()) == ["ctypes.py", "ergora", "hello.txt"]
    proto_ok = out_ok.with_name(out_ok.name + ".protocol")
    assert all(not p.is_symlink() and p.name != "antigravity-oauth-token" for p in proto_ok.rglob("*"))
    saved_ok = json.loads((proto_ok / "landlock-readonly.json").read_text(encoding="utf-8"))
    assert not Path(saved_ok["workspace"]).exists()
    events = [json.loads(line) for line in (out_ok / "stdout.txt").read_text(encoding="utf-8").splitlines() if line.strip()]
    summary = json.loads(events[-1]["result"]["response"])
    assert summary == {
        "content": "KERNEL_READ_OK",
        "cat": "KERNEL_READ_OK",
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
        ws,
        out_bad,
        30,
        mode="readonly-tools",
        inactivity_timeout=3,
    )
    assert rejected["status"] == "failed"
    assert "disallowed step: subagent" in rejected["error"]
    assert rejected["returncode"] != 0
    assert rejected["stage_timing"]["events"]["terminal_event"] is None
    assert not (ws / "evil.txt").exists()
    proto_bad = out_bad.with_name(out_bad.name + ".protocol")
    assert all(not p.is_symlink() and p.name != "antigravity-oauth-token" for p in proto_bad.rglob("*"))
    saved_bad = json.loads((proto_bad / "landlock-readonly.json").read_text(encoding="utf-8"))
    assert not Path(saved_bad["workspace"]).exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity readonly-tools requires Linux Landlock LSM")
def test_antigravity_readonly_tools_host_cleanup_covers_failed_timeout_and_stop(tmp_path, monkeypatch):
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

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "hello.txt").write_text("ok\n", encoding="utf-8")

    fake_agy = tmp_path / "fake-agy-lifecycle"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "payload = json.loads(sys.stdin.readline())\n"
        "mode = payload['message']['content'].split('\\n\\n', 1)[1]\n"
        "home = Path(os.environ['HOME'])\n"
        "staged_token = home / '.gemini' / 'antigravity-cli' / 'antigravity-oauth-token'\n"
        "assert staged_token.is_symlink() and staged_token.read_text(encoding='utf-8') == 'synthetic-oauth-token\\n'\n"
        "if mode == 'FAIL':\n"
        "    sys.stderr.write('simulated crash\\n')\n"
        "    raise SystemExit(7)\n"
        "if mode == 'SUCCEED_ZERO_MODE':\n"
        "    zero_dir = home / 'zero_sub'\n"
        "    zero_dir.mkdir()\n"
        "    (zero_dir / 'leaf.txt').write_text('x', encoding='utf-8')\n"
        "    os.chmod(zero_dir, 0o000)\n"
        "    cid = 'c-zero'\n"
        "    print(json.dumps({'event': 'init', 'conversation_id': cid, 'init': {'cwd': os.getcwd()}}))\n"
        "    print(json.dumps({'event': 'step_update', 'conversation_id': cid, 'step_update': {'conversation_id': cid, 'step_type': 'tool', 'tool_name': 'read_file', 'tool_info': {'name': 'read_file'}, 'state': 'DONE'}}))\n"
        "    print(json.dumps({'event': 'result', 'conversation_id': cid, 'result': {'conversation_id': cid, 'status': 'SUCCESS', 'num_turns': 1, 'response': 'ok'}}))\n"
        "    raise SystemExit(0)\n"
        "if mode in ('TIMEOUT', 'STOP'):\n"
        "    zero_dir = home / 'zero_dir'\n"
        "    zero_dir.mkdir(exist_ok=True)\n"
        "    (zero_dir / 'marker.txt').write_text('x', encoding='utf-8')\n"
        "    os.chmod(zero_dir, 0o000)\n"
        "    ro_dir = home / 'ro_symlink_dir'\n"
        "    ro_dir.mkdir(exist_ok=True)\n"
        f"    os.symlink({str(external_target)!r}, ro_dir / 'ext-link')\n"
        "    os.chmod(ro_dir, 0o500)\n"
        "    if mode == 'TIMEOUT':\n"
        "        os.chmod(home.parent, 0o000)\n"
        "    sys.stdout.write(json.dumps({'event': 'init', 'conversation_id': 'c1', 'init': {'cwd': os.getcwd()}}) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(30)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    binding = {"tool": "antigravity-cli", "executable": str(fake_agy), "effort": "low"}

    # 1. Success with a 0o000 subdirectory inside scratch cleans up without TypeError or turning succeeded into failed.
    out_ok = tmp_path / "run-ok-zero"
    doc_ok = agents.invoke(binding, "reviewer", "SUCCEED_ZERO_MODE", ws, out_ok, 10, mode="readonly-tools")
    assert doc_ok["status"] == "succeeded", doc_ok
    saved_ok = json.loads((out_ok.with_name(out_ok.name + ".protocol") / "landlock-readonly.json").read_text(encoding="utf-8"))
    assert not Path(saved_ok["workspace"]).exists()

    # 2. Non-zero exit failure cleans up scratch and staged antigravity-oauth-token link.
    out_fail = tmp_path / "run-fail"
    doc_fail = agents.invoke(binding, "reviewer", "FAIL", ws, out_fail, 10, mode="readonly-tools")
    assert doc_fail["status"] == "failed"
    saved_fail = json.loads((out_fail.with_name(out_fail.name + ".protocol") / "landlock-readonly.json").read_text(encoding="utf-8"))
    assert not Path(saved_fail["workspace"]).exists()

    # 3. Ordinary timeout with 0o000 scratch root, 0o000 subdir, and 0o500 dir containing external symlink
    #    cleans up scratch completely without mutating scratch.parent (custom_tmp) or external_target permissions.
    for files in ((), (("manifest.json", b"{}"),)):
        out_timeout = tmp_path / ("run-timeout-evidence" if files else "run-timeout")
        doc_timeout = agents.invoke(binding, "reviewer", "TIMEOUT", ws, out_timeout, 1,
                                    mode="readonly-tools", readonly_evidence_files=files)
        assert doc_timeout["status"] == "timed_out"
        policy = out_timeout.with_name(out_timeout.name + ".protocol") / "landlock-readonly.json"
        runtime = Path(json.loads(policy.read_text(encoding="utf-8"))["workspace"])
        assert not (runtime.parent if files else runtime).exists()
    assert (custom_tmp.stat().st_mode & 0o7777) == 0o755
    assert external_target.read_text(encoding="utf-8") == "must-stay-intact\n"
    assert (external_target.stat().st_mode & 0o7777) == 0o600

    # 4. In-flight STOP cancels idle child and cleans up scratch after reap.
    out_stop = tmp_path / "run-stop"
    started = {"flag": False}

    def _on_start(_info):
        started["flag"] = True

    doc_stop = agents.invoke(
        binding,
        "reviewer",
        "STOP",
        ws,
        out_stop,
        15,
        mode="readonly-tools",
        supervised=True,
        on_start=_on_start,
        stop_requested=lambda: started["flag"],
    )
    assert doc_stop["status"] == "cancelled"
    saved_stop = json.loads((out_stop.with_name(out_stop.name + ".protocol") / "landlock-readonly.json").read_text(encoding="utf-8"))
    assert not Path(saved_stop["workspace"]).exists()

    # 5. Pre-spawn STOP also removes staged evidence before the native process starts.
    out_prespawn = tmp_path / "run-prespawn-stop"
    doc_prespawn = agents.invoke(
        binding,
        "reviewer",
        "STOP",
        ws,
        out_prespawn,
        15,
        mode="readonly-tools",
        stop_requested=lambda: True,
        readonly_evidence_files=(("manifest.json", b"{}"),),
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
