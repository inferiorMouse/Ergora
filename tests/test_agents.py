import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal

import pytest

import ergora.agents.attempts.invocation as agents
import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.configuration.role_contracts as native_resources
import ergora.definitions.agents as agent_definitions
import ergora.improvement.kernel as kernel
import ergora.operations.tools as tools
from ergora._paths import DATA_ROOT
from ergora.agents import run_inspection
from ergora.agents.attempts import run_admission, run_delivery, run_records
from ergora.agents.sessions import continuations, session_dispatch, session_records
from ergora.agents.sessions.recipient_gate import RecipientBlocked, RecipientGate
from ergora.evidence import agent_sources
from ergora.improvement import document_corrections
from ergora.runtime import budget_clock
from ergora.runtime.process import processes
from ergora.storage.state import State


def project(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "data")
    projects.create(state, "demo", repo)
    return state, repo


def binding():
    return {"tool": "command", "argv": [sys.executable, str(Path(__file__).parent / "fixtures/stage_agent.py")],
            "protocol": "stage-json", "capabilities": agents.GENERAL_CAPABILITIES}


@pytest.mark.skipif(sys.platform != 'linux', reason='Original supervised Linux subtree owner')
@pytest.mark.parametrize('stop', [False, True])
def test_parent_analysis_monitor_and_original_reaper_record_actual_model_and_escaped_child(tmp_path, stop):
    model = tmp_path / 'model.py'
    model.write_text("import json,pathlib,subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],start_new_session=True)\n"
        "pathlib.Path('escaped-pid').write_text(str(child.pid))\n"
        "print(json.dumps({'summary':'controlled model','artifacts':{'response':'actual process tree'}}),flush=True)\n"
        + ('time.sleep(60)\n' if stop else ''))
    worker = r'''
import json,os,sys,time
from pathlib import Path
import ergora.agents.attempts.invocation as agents
import ergora.definitions.agents as agent_definitions
from ergora.runtime.process import process_tree
root=Path(sys.argv[1]);started=time.monotonic()
binding={'tool':'command','argv':[sys.executable,str(root/'model.py')],
         'protocol':'stage-json','capabilities':agents.GENERAL_CAPABILITIES}
try:
    result=agents.invoke(binding,'inspector','fixed packet',root,root/'output',30,
        agent_definitions.result_schema(['response']),supervised=True,record_lifecycle=True,
        stop_requested=lambda:sys.argv[2]=='True' and time.monotonic()-started>.3)
    print(json.dumps(result))
finally:
    process_tree.reap_children()
'''
    completed = subprocess.run([sys.executable, '-c', worker, str(tmp_path), str(stop)],
                               capture_output=True, text=True, timeout=10)
    assert completed.returncode == 0, completed.stderr
    observed = json.loads(completed.stdout)
    cleanup = json.loads((tmp_path / 'output/process-cleanup.json').read_bytes())
    escaped = int((tmp_path / 'escaped-pid').read_text())
    assert observed['status'] == ('cancelled' if stop else 'succeeded')
    assert cleanup['owner']['pid'] != os.getpid() and cleanup['model']['pid'] != cleanup['owner']['pid']
    assert cleanup['model_waited'] is True and cleanup['remaining_children'] == []
    child = next(value for value in cleanup['descendants'] if value['process']['pid'] == escaped)
    assert child['wait_pid'] == escaped and type(child['wait_status']) is int
    assert not Path('/proc/' + str(escaped)).exists()


def test_parent_stop_at_final_command_boundary_prevents_native_spawn(tmp_path, monkeypatch):
    checks = []

    def stopped():
        checks.append(True)
        return True

    monkeypatch.setattr(processes, 'run', lambda *a, **k: pytest.fail('Stopped analysis must not spawn'))
    result = agents.invoke(binding(), 'inspector', 'packet', tmp_path, tmp_path / 'output', 10,
                           agent_definitions.result_schema(['response']), stop_requested=stopped)
    assert result['status'] == 'cancelled' and checks and not (tmp_path / 'output').exists()


@pytest.mark.parametrize("kind", native_resources.TEMPLATES)
def test_template_roles_switch_actual_processes_without_template_edits(tmp_path, kind):
    state, repo = project(tmp_path)
    contract = native_resources.agent_contract(kind)
    before = json.dumps(contract, sort_keys=True)
    for role in contract["agents"]:
        first = binding()
        projects.bind(state, "demo", role, first, state.project("demo")["revision"])
        run = agent_runs.run_agent(state, "demo", role, "Inspect the same repository", template=kind)
        assert run["status"] == "succeeded"
        result = json.loads(Path(run["result"]).read_text())
        assert set(result["artifacts"]) == set(contract["agents"][role]["artifacts"])
        second = {**first, "argv": [sys.executable, "-c", "import json,sys;r=json.load(sys.stdin);print(json.dumps({'summary':'second','artifacts':{k:'second '+k for k in r['result_schema']['properties']['artifacts']['required']},**({'decision':'approve'} if 'decision' in r['result_schema']['required'] else {})}))"]}
        projects.bind(state, "demo", role, second, state.project("demo")["revision"])
        other = agent_runs.run_agent(state, "demo", role, "Inspect the same repository", template=kind)
        assert other["status"] == "succeeded"
        assert json.loads(Path(other["result"]).read_text())["summary"] == "second"
    assert json.dumps(native_resources.agent_contract(kind), sort_keys=True) == before
    assert not any(name in before.lower() for name in ("codex", "claude", "forgekernel", "/home/"))


def test_missing_capability_and_malformed_stage_result_are_visible(tmp_path):
    state, repo = project(tmp_path)
    with pytest.raises(ValueError, match="Unsupported|does not support"):
        projects.bind(state, "demo", "reviewer", {"tool": "mini-swe-agent", "model": "provider/model"}, 1)
    with pytest.raises(ValueError, match="lacks capabilities"):
        projects.bind(state, "demo", "planner", {**binding(), "capabilities": []}, 1)
    bad = {**binding(), "argv": [sys.executable, "-c", "print('{}')"]}
    projects.bind(state, "demo", "inspector", bad, 1)
    run = agent_runs.run_agent(state, "demo", "inspector", "Inspect", template="repository-governance")
    assert run["status"] == "failed" and "structured" in run["error"]
    assert run_inspection.runs(State(state.root), "demo")[0]["id"] == run["id"]


@pytest.mark.parametrize("tool", ["codex", "claude-code"])
@pytest.mark.parametrize("effort", [None, "low", "high"])
@pytest.mark.parametrize("mode", ["native", "text-only"])
@pytest.mark.skipif(os.name == "nt", reason="POSIX CLI shebang fixtures; Windows uses structured command fixtures")
def test_native_structured_output_normalization_uses_actual_process(tmp_path, monkeypatch, tool, effort, mode):
    programs = tmp_path / "bin"
    programs.mkdir()
    script = programs / ("codex" if tool == "codex" else "claude")
    script.write_text(f"#!{sys.executable}\nimport json,sys,pathlib\nargs=sys.argv\n" +
        "pathlib.Path('native-argv.json').write_text(json.dumps(args))\n" +
        ("schema=json.loads(pathlib.Path(args[args.index('--output-schema')+1]).read_text())\n" if tool == "codex" else
         "schema=json.loads(args[args.index('--json-schema')+1])\n") +
        "result={'summary':'native fixture','artifacts':{k:'evidence' for k in schema['properties']['artifacts']['required']},'decision':'approve'}\n" +
        ("pathlib.Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(result))\nprint('{}')\n" if tool == "codex" else
         "print(json.dumps({'structured_output':result,'is_error':False}))\n"))
    script.chmod(0o700)
    monkeypatch.setenv("PATH", str(programs) + os.pathsep + os.environ["PATH"])
    selected = {"tool": tool}
    if effort is not None:
        selected["reasoning_effort" if tool == "codex" else "effort"] = effort
    result = agents.invoke(selected, "reviewer", "Review", tmp_path, tmp_path / "output", 5,
                           agent_definitions.result_schema(["review-report"], True), mode=mode)
    assert result["status"] == "succeeded"
    assert json.loads(Path(result["result"]).read_text())["decision"] == "approve"
    argv = json.loads((tmp_path / "native-argv.json").read_text())
    if tool == "codex":
        settings = dict(argv[i + 1].split("=", 1) for i, item in enumerate(argv) if item == "-c")
        assert settings.get("model_reasoning_effort") == (json.dumps(effort) if effort is not None else None)
    else:
        assert ("--effort" in argv) == (effort is not None)
        if effort is not None:
            assert argv[argv.index("--effort") + 1] == effort


@pytest.mark.skipif(sys.platform != "linux", reason="Native CLI adapters require Linux")
@pytest.mark.parametrize("tool, terminal_case, schema_case", [
    (tool, case, structured)
    for tool, backend_cases in {
        "antigravity-cli": ["extra_user_turn"],
        "deepseek-cli": [
            "multiple_internal_turns", "fatal_error", "failed_last_turn",
            "turn_before_session", "session_inside_turn", "duplicate_turn",
        ],
    }.items()
    for case, structured in [
        ("success", False), ("success", True), ("error", False), ("wrong_identity", True),
        ("missing_terminal", True), ("invalid_result", True), ("wrong_cwd", False), ("wrong_cwd", True),
        *((case, structured) for case in backend_cases for structured in (False, True)),
    ]
])
def test_headless_implementer_requires_original_terminal(tmp_path, tool, terminal_case, schema_case):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    cli = tmp_path / "native-cli"
    cli.write_text(f"""#!{sys.executable}
import json
from pathlib import Path
import sys

tool = {tool!r}
case = {terminal_case!r}
structured = {schema_case!r}
args = sys.argv[1:]
stdin = sys.stdin.read()
result = {{"summary": "implemented", "artifacts": {{"check": "passed"}}}}
if case == "invalid_result":
    result["artifacts"].clear()
text = json.dumps(result) if structured else "Completed a source change."
identity = "different" if case == "wrong_identity" else "original"
cwd = str(Path.cwd().parent if case == "wrong_cwd" else Path.cwd())
steps = []
following = []

if tool == "antigravity-cli":
    assert "--sandbox" in args
    assert args[:4] == ["--input-format", "stream-json", "--output-format", "stream-json"]
    message = json.loads(stdin)
    assert message == {{"event": "user", "message": {{"content": "Implement this change."}}}}
    assert ("--json-schema" in args) == structured
    opening = {{"event": "init", "conversation_id": "original", "init": {{"cwd": cwd}}}}
    terminal = {{"event": "result", "result": {{"conversation_id": identity,
        "status": "ERROR" if case == "error" else "SUCCESS", "response": text,
        "num_turns": 2 if case == "extra_user_turn" else 1}}}}
    if structured:
        terminal["result"]["structured_output"] = result
else:
    assert args[:3] == ["--profile", "headless", "--patch"]
    overlay = Path(args[3])
    assert overlay.is_absolute()
    assert overlay.read_text().splitlines() == [
        "- id: headless-runner", "  inject: [headlessStartup]", "  config:",
        "    task: !!js ctx.headlessStartup.task",
        "    sessionId: !!js ctx.headlessStartup.sessionId",
        "    json: !!js ctx.headlessStartup.json",
    ]
    assert args[4:] == ["--permission-mode", "workspace-write", "--json", "-"]
    assert stdin.startswith("Implement this change.")
    if structured:
        schema = json.loads(stdin.split("JSON Schema:\\n", 1)[1])
        assert schema["properties"]["artifacts"]["required"] == ["check"]
    opening = {{"type": "session", "sessionId": "original", "cwd": cwd}}
    terminal = {{"type": "final", "sessionId": identity,
        "reason": {{"kind": "error" if case == "error" else "completed"}}, "text": text}}
    if case in ("multiple_internal_turns", "duplicate_turn"):
        steps.extend([
            {{"type": "status", "phase": "turn_start", "turn": 1}},
            {{"type": "status", "phase": "step_start", "turn": 1, "step": 1}},
            {{"type": "text", "text": "Intermediate response"}},
            {{"type": "status", "phase": "step_end", "turn": 1, "step": 1}},
            {{"type": "status", "phase": "turn_end", "turn": 1, "reason": {{"kind": "completed"}}}},
        ])
    turn = 2 if case == "multiple_internal_turns" else 1
    reason = {{"kind": "error"}} if case == "failed_last_turn" else terminal["reason"]
    steps.extend([
        {{"type": "status", "phase": "turn_start", "turn": turn}},
        {{"type": "status", "phase": "turn_end", "turn": turn, "reason": reason}},
    ])
    if case == "fatal_error":
        following.append({{"type": "error", "message": "native driver failure"}})

events = [opening, *steps]
if case == "turn_before_session":
    events = [*steps, opening]
elif case == "session_inside_turn":
    events = [steps[0], opening, *steps[1:]]
for event in events:
    print(json.dumps(event))
if case != "missing_terminal":
    print(json.dumps(terminal))
for event in following:
    print(json.dumps(event))
if case in ("success", "multiple_internal_turns"):
    Path("changed.txt").write_text("changed", encoding="utf-8")
""", encoding="utf-8")
    cli.chmod(0o700)
    schema = agent_definitions.result_schema(["check"]) if schema_case else None
    report = agents.invoke({"tool": tool, "executable": str(cli)}, "implementer",
                           "Implement this change.", worktree, tmp_path / "output", 5, schema)
    assert report["returncode"] == 0
    if terminal_case in ("success", "multiple_internal_turns"):
        assert report["status"] == "succeeded" and (worktree / "changed.txt").read_text() == "changed"
        if schema_case:
            assert json.loads(Path(report["result"]).read_text())["artifacts"] == {"check": "passed"}
    else:
        assert report["status"] == "failed" and "result" not in report
        assert (tmp_path / "output" / "stdout.txt").exists()


@pytest.fixture
def codex_schema_process(tmp_path):
    """A native-process substitute with the observed provider's reference restriction."""
    def create(payload):
        script = tmp_path / "codex-schema"
        script.write_text(f"#!{sys.executable}\n" +
            "import json,pathlib,sys\nfrom jsonschema import Draft202012Validator\n" +
            "args=sys.argv\n" +
            "schema=json.loads(pathlib.Path(args[args.index('--output-schema')+1]).read_text())\n" +
            "bounded=schema['properties'].get('bounded', {})\n" +
            "if '$ref' in bounded and 'minItems' in bounded:\n" +
            "    print('invalid_json_schema: $ref cannot have sibling minItems', file=sys.stderr)\n" +
            "    raise SystemExit(31)\n" +
            f"payload=json.loads({json.dumps(payload)!r})\n" +
            "pathlib.Path('transport-valid.json').write_text(json.dumps(Draft202012Validator(schema).is_valid(payload)))\n" +
            "pathlib.Path('transport-schema.json').write_text(json.dumps(schema))\n" +
            "pathlib.Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(payload))\n" +
            "print('{}')\n")
        script.chmod(0o700)
        return str(script)
    return create


@pytest.mark.parametrize("case,target_minimum,accepted", [
    ("valid", 0, True), ("minimum", 0, True), ("maximum", 0, True),
    ("empty", 0, False), ("duplicate", 0, False),
    ("overflow", 0, False), ("wrong-item", 0, False),
    ("extra-property", 0, False), ("missing-property", 0, False),
    ("wrong-literal", 0, False), ("wrong-enum", 0, False),
    ("stronger-target", 2, False), ("valid", 2, True),
])
@pytest.mark.skipif(os.name == "nt", reason="POSIX native CLI substitute; no provider calls")
def test_codex_array_reference_contract_survives_native_transport(tmp_path, codex_schema_process,
                                                                  case, target_minimum, accepted):
    maximum = 3
    schema = {"type": "object", "additionalProperties": False,
        "required": ["bounded", "shared", "details", "literal", "literal_enum"],
        "properties": {
            "bounded": {"$ref": "#/$defs/ids~1bounded~0", "minItems": 1},
            "shared": {"$ref": "#/$defs/ids~1bounded~0"},
            "details": {"type": "object", "properties": {"owner": {"type": "string"}},
                        "required": ["owner"], "additionalProperties": False},
            "literal": {"const": {"$ref": "data, not a schema reference", "minItems": 0}},
            "literal_enum": {"enum": [{"$ref": "enum data", "minItems": 0}]}},
        "$defs": {
            "ids/bounded~": {"type": "array", "minItems": target_minimum, "maxItems": maximum,
                             "items": {"$ref": "#/$defs/id"}, "uniqueItems": True},
            "id": {"type": "string", "pattern": "^[a-z]+$"}}}
    original = json.dumps(schema)
    payload = {"bounded": ["a", "b"], "shared": ["a", "b"] if target_minimum else [],
               "details": {"owner": "owner"}, "literal": schema["properties"]["literal"]["const"],
               "literal_enum": schema["properties"]["literal_enum"]["enum"][0]}
    if case == "minimum":
        payload["bounded"] = ["a"]
    elif case == "maximum":
        payload["bounded"] = list("abcdef"[:maximum])
    elif case == "empty":
        payload["bounded"] = []
    elif case == "duplicate":
        payload["bounded"] = ["a", "a"]
    elif case == "overflow":
        payload["bounded"] = list("abcdef"[:maximum + 1])
    elif case == "wrong-item":
        payload["bounded"] = ["invalid ID"]
    elif case == "extra-property":
        payload["details"]["extra"] = "forbidden"
    elif case == "missing-property":
        del payload["details"]["owner"]
    elif case == "wrong-literal":
        payload["literal"] = {"$ref": "different data", "minItems": 0}
    elif case == "wrong-enum":
        payload["literal_enum"] = {"$ref": "different data", "minItems": 0}
    elif case == "stronger-target":
        payload["bounded"] = ["a"]
    result = agents.invoke({"tool": "codex"}, "planner", "Return the supplied contract", tmp_path,
                           tmp_path / "output", 5, schema, codex_bin=codex_schema_process(payload))
    assert result["status"] == ("succeeded" if accepted else "failed"), result
    assert json.loads((tmp_path / "transport-valid.json").read_text()) is accepted
    assert json.dumps(schema) == original
    assert (tmp_path / "output.protocol/schema.json").read_text() == original
    if accepted:
        assert json.loads(Path(result["result"]).read_text()) == payload
    else:
        assert "Invalid structured agent result" in result["error"]
        assert not (tmp_path / "output/result.json").exists()


@pytest.mark.parametrize("failure", ["missing", "external", "non-array", "recursive", "scope", "extra-sibling"])
def test_codex_unsafe_array_reference_conversion_fails_before_process(tmp_path, monkeypatch, failure):
    schema = {"type": "object", "properties": {"bounded": {"$ref": "#/$defs/ids", "minItems": 1}},
              "$defs": {"ids": {"type": "array", "minItems": 0, "maxItems": 3,
                                "items": {"type": "string"}}}}
    target = schema["$defs"]["ids"]
    if failure == "missing":
        schema["$defs"].clear()
    elif failure == "external":
        schema["properties"]["bounded"]["$ref"] = "https://example.invalid/ids"
    elif failure == "non-array":
        schema["$defs"]["ids"] = {"type": "object", "additionalProperties": False}
    elif failure == "recursive":
        target["items"] = {"$ref": "#/$defs/ids"}
    elif failure == "scope":
        target["$id"] = "https://example.invalid/ids"
    else:
        schema["$defs"]["ids"] = {"type": "object", "additionalProperties": False}
        schema["properties"]["bounded"]["properties"] = {"added": {"type": "string"}}
    original = json.dumps(schema)
    monkeypatch.setattr(processes, "run", lambda *args, **kwargs: pytest.fail("Unsafe conversion started a process"))
    with pytest.raises(ValueError, match=r"Codex schema conversion unsupported at /properties/bounded.*\$ref.*minItems"):
        agents.invoke({"tool": "codex"}, "planner", "Unsupported conversion", tmp_path,
                      tmp_path / "output", 5, schema)
    assert json.dumps(schema) == original
    assert (tmp_path / "output.protocol/schema.json").read_text() == original


@pytest.mark.skipif(os.name == "nt", reason="POSIX native CLI substitute; no provider calls")
def test_codex_schema_without_array_conversion_keeps_original_behavior(tmp_path, codex_schema_process):
    schema = {"type": "object", "properties": {
        "value": {"$ref": "#/$defs/closed", "properties": {"other": {"type": "string"}}},
        "tree": {"$ref": "#/$defs/tree"}}, "required": ["value", "tree"], "additionalProperties": False,
        "$defs": {
            "closed": {"type": "object", "properties": {"owner": {"type": "string"}}, "additionalProperties": False},
            "tree": {"anyOf": [{"type": "null"}, {"type": "array", "items": {"$ref": "#/$defs/tree"}}]}}}
    payload = {"value": {"owner": "owner"}, "tree": [None, [None]]}
    result = agents.invoke({"tool": "codex"}, "planner", "Keep the original schema", tmp_path,
                           tmp_path / "output", 5, schema, codex_bin=codex_schema_process(payload))
    assert result["status"] == "succeeded", result
    assert json.loads((tmp_path / "transport-schema.json").read_text()) == schema
    assert json.loads(Path(result["result"]).read_text()) == payload


@pytest.mark.parametrize("effort", [None, "high"])
def test_formal_codex_config_cannot_override_role_sandbox(tmp_path, monkeypatch, effort):
    config = tmp_path / "codex.toml"
    config.write_text('approval_policy = "never"\nsandbox_mode = "danger-full-access"\n'
                      'model = "config-model"\nmodel_reasoning_effort = "low"\n[sandbox_workspace_write]\nnetwork_access = true\n'
                      '[model_providers.fixture]\nbase_url = "https://example.invalid/v1"\n', encoding="utf-8")
    options = ["--skip-git-repo-check"]
    schema = agent_definitions.result_schema(["review-report"], True)

    def run(argv, cwd, output, timeout, stdin, env, **kwargs):
        assert argv[0] == "configured-codex" and stdin == "Review exact candidate"
        assert argv[argv.index("--sandbox") + 1] == "read-only"
        assert "--ignore-user-config" in argv and "--ignore-rules" in argv
        assert [argv[i + 1] for i, value in enumerate(argv) if value == "--disable"] == ["plugins", "apps"]
        settings = [argv[i + 1] for i, value in enumerate(argv) if value == "-c"]
        assert settings == ['model="binding-model"', 'model_reasoning_effort=' + json.dumps(effort or "low"),
                            'model_providers.fixture.base_url="https://example.invalid/v1"']
        assert argv[argv.index("--model") + 1] == "binding-model"
        output.mkdir()
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(
            {"summary": "reviewed", "artifacts": {"review-report": "candidate evidence"}, "decision": "approve"}))
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(processes, "run", run)
    selected = {"tool": "codex", "model": "binding-model"}
    if effort is not None:
        selected["reasoning_effort"] = effort
    result = agents.invoke(selected, "reviewer", "Review exact candidate",
                           tmp_path, tmp_path / "output", 5, schema, codex_bin="configured-codex",
                           codex_options=options, codex_config=config)
    assert result["status"] == "succeeded" and options == ["--skip-git-repo-check"]


@pytest.mark.parametrize("payload", [
    {"is_error": True, "subtype": "success", "structured_output": {
        "summary": "claim", "artifacts": {"review-report": "claim"}, "decision": "approve"}},
    {"is_error": False},
    {"is_error": False, "structured_output": {"summary": "incomplete"}},
])
def test_claude_exit_zero_is_insufficient_for_structured_acceptance(tmp_path, monkeypatch, payload):
    def run(argv, cwd, output, *args, **kwargs):
        output.mkdir()
        (output / "stdout.txt").write_text(json.dumps(payload), encoding="utf-8")
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(processes, "run", run)
    result = agents.invoke({"tool": "claude-code"}, "reviewer", "Review", tmp_path,
                           tmp_path / "output", 5, agent_definitions.result_schema(["review-report"], True))
    assert result["status"] == "failed" and "Invalid structured agent result" in result["error"]
    assert not (tmp_path / "output/result.json").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="mini-swe-agent driver requires Linux/bash")
def test_mini_invocation_keeps_selected_interpreter_and_request(tmp_path, monkeypatch):
    selected = {"tool": "mini-swe-agent", "model": "fixture/model", "python": "selected-python",
                "step_limit": 4, "cost_limit": 1}

    def run(argv, cwd, output, timeout, stdin, env, **kwargs):
        assert argv[0] == "selected-python" and Path(argv[1]).name == "mini.py" and stdin == ""
        request = json.loads(Path(argv[2]).read_text())
        assert request["binding"] == selected and request["cwd"] == str(tmp_path)
        assert request["timeout"] == timeout == 7 and request["prompt"] == "Implement"
        assert Path(request["trajectory"]).parent == Path(argv[2]).parent
        output.mkdir()
        (output / "stdout.txt").write_text('{"summary":"candidate","artifacts":{"change-summary":"evidence"}}')
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(processes, "run", run)
    result = agents.invoke(selected, "implementer", "Implement", tmp_path, tmp_path / "output", 7,
                           agent_definitions.result_schema(["change-summary"]))
    assert result["status"] == "succeeded"


@pytest.mark.skipif(sys.platform != "linux", reason="ForgeKernel requires Linux or WSL2")
@pytest.mark.parametrize(
    ("output", "error_text"),
    [(b"[]", "must be a JSON object"), (b" " * 80, "byte")],
    ids=["non-object", "over-limit"],
)
def test_forge_invalid_native_response_retains_original_operation(tmp_path, monkeypatch, output, error_text):
    state, _ = project(tmp_path)
    checkout = tmp_path / "forge"
    config = checkout / "global_config"
    config.mkdir(parents=True)
    for name in ("models.toml", "loop.toml", "backends.toml"):
        (config / name).write_text("fixture = true", encoding="utf-8")
    projects.bind(
        state, "demo", "kernel",
        {"tool": "forgekernel", "checkout": str(checkout), "python": sys.executable, "task": str(checkout / "task")},
        state.project("demo")["revision"],
    )
    monkeypatch.setattr(kernel, "_source_identity", lambda *_args: (kernel.FORGE_COMMIT, True))
    monkeypatch.setattr(kernel, "_NATIVE_RESULT_LIMIT", 64, raising=False)

    def run_driver(_argv, _cwd, directory, _timeout, **_options):
        directory.mkdir()
        (directory / "stdout.txt").write_bytes(output)
        (directory / "stderr.txt").write_text("", encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(directory)}

    monkeypatch.setattr(processes, "run", run_driver)
    result = kernel.create(state, "demo", "prepare")
    assert result["status"] == "outcome_unknown"
    assert error_text in result["error"]
    assert result["requires_reconciliation"] is True
    operation, = result["operations"]
    assert operation["operation_id"] == result["last_operation_id"]
    assert operation["native_status"] == "outcome_unknown"
    assert kernel.get(State(state.root), "demo", result["id"]) == result


def test_forge_native_cpu_campaign_and_scope(tmp_path):
    checkout = os.environ.get("ERGORA_FORGE_TEST_CHECKOUT")
    python = os.environ.get("ERGORA_FORGE_TEST_PYTHON")
    if not checkout or not python:
        pytest.skip("Explicit fixed ForgeKernel checkout and Python required; no GPU/model calls")
    state, _ = project(tmp_path)
    forge = {"tool": "forgekernel", "checkout": checkout, "python": python,
             "task": str(Path(checkout) / "tasks/rmsnorm")}
    projects.bind(state, "demo", "kernel", forge, 1)
    plan = kernel.create(state, "demo", "plan")
    assert plan["status"] == "observed", plan
    assert "budget:" in plan["native"]["plan"]
    prepared = kernel.create(state, "demo", "prepare")
    assert prepared["status"] == "prepared", prepared
    assert prepared["native"]["native_record"]["status"] == "created"
    projects.bind(state, "demo", "kernel", {"tool": "manual"}, 2)
    observed = kernel.operate(State(state.root), "demo", prepared["id"], "status")
    assert observed["campaign"] == prepared["campaign"]
    assert observed["binding"] == forge
    assert observed["native"]["native_record"]["snapshot_sha256"] == prepared["native"]["native_record"]["snapshot_sha256"]
    projects.create(state, "other", Path(state.project("demo")["repo"]))
    with pytest.raises(ValueError, match="Unknown kernel"):
        kernel.operate(state, "other", prepared["id"], "status")
    # Find the actual snapshotted description independently of the upstream directory name.
    description = next(Path(prepared["campaign"]).glob("*/description.md"))
    description.write_text(description.read_text() + "\nchanged")
    failed = kernel.operate(state, "demo", prepared["id"], "status")
    assert failed["status"] == "failed"


@pytest.mark.parametrize("action", ["complete", "timeout", "empty"])
def test_real_mini_sdk_driver_and_action_cancellation(tmp_path, action):
    python = os.environ.get("ERGORA_MINI_TEST_PYTHON")
    if not python:
        pytest.skip("Explicit installed mini-swe-agent Python required; deterministic SDK fixture only")
    from ergora.runtime.process import processes
    driver = DATA_ROOT / "drivers/mini.py"
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"binding": {"model": "openai/gpt-4o-mini", "cost_limit": 3, "step_limit": 3},
        "prompt": "Exercise the real SDK without a remote model", "cwd": str(tmp_path),
        "timeout": 30, "trajectory": str(tmp_path / "trajectory.json")}))
    fixture = Path(__file__).parent / "fixtures/mini_acceptance.py"
    result = processes.run([python, str(fixture), str(driver), str(request), action], tmp_path,
                           tmp_path / "output", 8 if action == "timeout" else 15)
    if action == "complete":
        assert result["status"] == "succeeded", (tmp_path / "output/stderr.txt").read_text()
        agent_definitions.validate_result(json.loads((tmp_path / "output/stdout.txt").read_text()), agent_definitions.result_schema(["change-summary"]))
        assert (tmp_path / "candidate.txt").read_text() == "fixture candidate"
        trajectory = json.loads((tmp_path / "trajectory.json").read_text())
        assert trajectory["info"]["exit_status"] == "Submitted"
        assert trajectory["info"]["model_stats"]["api_calls"] == 2
        assert trajectory["info"]["config"]["model_type"].endswith("LitellmModel")
    elif action == "timeout":
        assert result["status"] == "timed_out"
        pid = int((tmp_path / "action-ready").read_text())
        time.sleep(0.1)
        stat = Path(f"/proc/{pid}/stat")
        assert not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z"
        assert not (tmp_path / "late.txt").exists()
    else:
        assert result["status"] == "failed"
        assert not (tmp_path / "output/stdout.txt").read_text().strip()


def test_forge_failed_observation_preserves_crash_reconciliation(tmp_path, monkeypatch):
    checkout, python = os.environ.get("ERGORA_FORGE_TEST_CHECKOUT"), os.environ.get("ERGORA_FORGE_TEST_PYTHON")
    if not checkout or not python:
        pytest.skip("Explicit pinned Forge installation required; CPU only")
    state, _ = project(tmp_path)
    projects.bind(state, "demo", "kernel", {"tool": "forgekernel", "checkout": checkout, "python": python,
        "task": str(Path(checkout) / "tasks/rmsnorm")}, 1)
    prepared = kernel.create(state, "demo", "prepare")
    assert prepared["status"] == "prepared"
    prepared.update(status="running", last_action="run")
    kernel._store(state, "demo", prepared)
    monkeypatch.setenv("FK_DELIVERY", "invalid-for-probe")
    failed = kernel.operate(state, "demo", prepared["id"], "status")
    assert failed["status"] == "failed"
    assert failed["requires_reconciliation"] is True
    monkeypatch.delenv("FK_DELIVERY")
    with pytest.raises(ValueError, match="reconcile reason"):
        kernel.operate(State(state.root), "demo", prepared["id"], "run")


@pytest.mark.parametrize("relative", ["scripts/timeout-run.py", "src/forgekernel/ergora_untracked.py"])
def test_forge_runtime_source_drift_blocks_doctor_and_prepare(tmp_path, monkeypatch, relative):
    source, python = os.environ.get("ERGORA_FORGE_TEST_CHECKOUT"), os.environ.get("ERGORA_FORGE_TEST_PYTHON")
    if not source or not python:
        pytest.skip("Explicit pinned Forge installation required; CPU only")
    checkout = tmp_path / "forge-source"
    subprocess.run(["git", "clone", "--shared", source, str(checkout)], check=True, capture_output=True)
    monkeypatch.setenv("PYTHONPATH", str(checkout / "src"))
    state, _ = project(tmp_path)
    binding = {"tool": "forgekernel", "checkout": str(checkout), "python": python,
               "task": str(checkout / "tasks/rmsnorm")}
    projects.bind(state, "demo", "kernel", binding, 1)
    assert kernel.available(binding)["version"] == "pinned"
    path = checkout / relative
    with path.open("a") as stream:
        stream.write("\n# source identity regression; never executed\n")
    check = next(item for item in tools.doctor(state, "demo")["checks"] if item["layer"] == "kernel")
    assert check["version"] == "unsupported" and check["task_availability"] == "blocked"
    assert check["installed"] and not check["source_clean"]
    refused = kernel.create(state, "demo", "prepare")
    assert refused["status"] == "failed" and "execution scripts" in refused["error"]
    assert "operations" not in refused and "campaign" not in refused
    assert not (state.root / "kernel" / refused["id"] / "native").exists()


def test_forge_config_drift_and_cuda_candidate_identity(tmp_path, monkeypatch):
    source, python = os.environ.get("ERGORA_FORGE_TEST_CHECKOUT"), os.environ.get("ERGORA_FORGE_TEST_PYTHON")
    if not source or not python:
        pytest.skip("Explicit pinned Forge installation required; CPU only")
    checkout = tmp_path / "forge-source"
    subprocess.run(["git", "clone", "--shared", source, str(checkout)], check=True, capture_output=True)
    monkeypatch.setenv("PYTHONPATH", str(checkout / "src"))
    state, _ = project(tmp_path)
    task = tmp_path / "cuda-task"
    shutil.copytree(checkout / "tasks/rmsnorm", task)
    config = task / "task.toml"
    config.write_text(config.read_text().replace('language = "cutedsl"', 'language = "cuda"'))
    projects.bind(state, "demo", "kernel", {"tool": "forgekernel", "checkout": str(checkout), "python": python, "task": str(task)}, 1)
    prepared = kernel.create(state, "demo", "prepare")
    assert prepared["status"] == "prepared", prepared
    campaign = Path(prepared["campaign"])
    best = campaign / "best/kernel.cu"
    best.parent.mkdir()
    best.write_text("// CPU identity fixture, never compiled or executed\n")
    (campaign / "report.md").write_text("CPU candidate fixture only\n")
    observed = kernel.operate(state, "demo", prepared["id"], "status")
    assert observed["status"] == "observed", observed
    assert observed["native"]["artifacts"]["best/kernel.cu"]["sha256"] == hashlib.sha256(best.read_bytes()).hexdigest()
    for name in ("models.toml", "loop.toml"):
        defaults = checkout / "global_config" / name
        original = defaults.read_text()
        changed = original.replace("claude-opus-5-5", "changed-model-id") if name == "models.toml" else re.sub(r"(?m)^(hours\s*=\s*)[0-9.]+", r"\g<1>40", original)
        assert changed != original
        defaults.write_text(changed)
        refused = kernel.operate(state, "demo", prepared["id"], "status")
        assert refused["status"] == "failed"
        assert "frozen campaign identity" in refused["operations"][-1]["stderr_preview"]
        defaults.write_text(original)
        assert kernel.operate(state, "demo", prepared["id"], "status")["status"] == "observed"


def test_native_development_session_restores_exact_uuid_across_application_processes(native_session_case):
    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first change', timeout=10,
                           session_intent='development', expected_revision=revision, codex_config=config)
    assert first['status'] == 'succeeded', first
    assert first['execution_stopped'] is True and first['formal_execution_authorized'] is False
    assert (repo / 'turn-1.txt').read_text() == 'first change'
    assert session_records.sessions(state, 'demo')['sessions'][0]['sandbox'] == 'workspace-write'
    request = {'home': str(state.root), 'session': first['id'], 'parent': first['id'], 'revision': revision}
    code = ('import json,sys;from pathlib import Path;from ergora.agents.sessions import session_dispatch;from ergora.storage.state import State;'
            'q=json.loads(sys.argv[1]);r=session_dispatch.continue_session(State(Path(q["home"])),"demo",q["session"],q["parent"],'
            '"second change",expected_revision=q["revision"],intent_id="second",timeout=10);print(json.dumps(r))')
    fresh = subprocess.run([sys.executable, '-c', code, json.dumps(request)], capture_output=True, text=True, timeout=20)
    assert fresh.returncode == 0, fresh.stderr
    second = json.loads(fresh.stdout)
    assert second['status'] == 'succeeded', second
    third = session_dispatch.continue_session(State(state.root), 'demo', first['id'], second['id'], 'third change',
                                  expected_revision=revision, intent_id='third', timeout=10)
    assert third['status'] == 'succeeded', third
    calls = [json.loads(line) for line in (repo / 'native-calls.jsonl').read_text().splitlines()]
    assert len(calls) == 3 and len({call['id'] for call in calls}) == 1 and len({call['home'] for call in calls}) == 1
    assert '--ephemeral' not in calls[0]['argv'] and calls[0]['argv'][calls[0]['argv'].index('--sandbox') + 1] == 'workspace-write'
    assert calls[1]['argv'][calls[1]['argv'].index('resume') + 1] == first['native_session']['id']
    assert Path(third['result']).read_text() == 'fixture-original turn 3'
    observed = session_records.inspect_session(state, 'demo', first['id'])
    assert observed['can_continue'] and [t['session']['ordinal'] for t in observed['turns']] == [0, 1, 2]
    precise = session_records.sessions(state, 'demo', intent_id='development')['sessions']
    assert len(precise) == 1 and precise[0]['birth_intent'] == 'development' and precise[0]['id'] == first['id']
    assert session_records.sessions(state, 'demo', intent_id='not-recorded')['sessions'] == []
    assert runs.run_agent(state, 'demo', 'implementer', 'first change', timeout=10,
                          session_intent='development', expected_revision=revision, codex_config=config)['id'] == first['id']
    assert session_dispatch.continue_session(state, 'demo', first['id'], second['id'], 'third change',
                                  expected_revision=revision, intent_id='third', timeout=10)['id'] == third['id']
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 3


def test_session_keeps_template_context_and_configuration_after_source_changes(native_session_case):
    state, repo, config, runs = native_session_case
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10, template='repository-governance',
                          session_intent='template', expected_revision=state.project('demo')['revision'], codex_config=config)
    assert first['status'] == 'succeeded', first
    config.write_text('model = "different-model"\nmodel_reasoning_effort = "low"\n')
    second = session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'second',
                                  expected_revision=state.project('demo')['revision'], intent_id='second', timeout=10)
    assert second['status'] == 'succeeded' and second['binding']['model'] == 'gpt-6.3-astra'
    assert json.loads(Path(second['result']).read_text())['summary'] == 'fixture-original'
    calls = [json.loads(line) for line in (repo / 'native-calls.jsonl').read_text().splitlines()]
    assert 'Template role requirements' in calls[0]['prompt'] and 'Template role requirements' in calls[1]['prompt']
    assert calls[1]['argv'][calls[1]['argv'].index('--model') + 1] == 'gpt-6.3-astra'
    assert all('different-model' not in argument for argument in calls[1]['argv'])


def test_session_rejects_stale_parent_cross_project_and_changed_authority(native_session_case):
    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                          session_intent='authority', expected_revision=revision, codex_config=config)
    assert first['status'] == 'succeeded', first
    projects.create(state, 'other-session-project', repo)
    with pytest.raises(ValueError, match='Unknown session'):
        session_records.inspect_session(state, 'other-session-project', first['id'])
    second = session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'second',
                                  expected_revision=revision, intent_id='second', timeout=10)
    with pytest.raises(ValueError, match='latest stopped'):
        session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'stale',
                              expected_revision=revision, intent_id='stale')
    projects.bind(state, 'demo', 'implementer', {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}, revision)
    with pytest.raises(ValueError, match='revision'):
        session_dispatch.continue_session(state, 'demo', first['id'], second['id'], 'changed authority',
                              expected_revision=revision, intent_id='drift')
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 2
    assert session_records.inspect_session(state, 'demo', first['id'])['can_continue'] is False


@pytest.mark.parametrize('records_authority', [False, True])
def test_unrelated_binding_keeps_original_native_session_authorized(native_session_case, monkeypatch, records_authority):
    state, repo, config, runs = native_session_case
    if not records_authority:
        encode = agent_sources.encode

        def encode_original_context(value):
            if isinstance(value, dict) and 'authority_revision' in value:
                value = dict(value)
                del value['authority_revision']
            return encode(value)

        monkeypatch.setattr(agent_sources, 'encode', encode_original_context)
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'begin fixture', timeout=10,
                           session_intent='scope-check', expected_revision=revision, codex_config=config)
    assert first['status'] == 'succeeded'
    current = projects.bind(state, 'demo', 'reviewer',
                            {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}, revision)
    assert session_records.inspect_session(state, 'demo', first['id'])['can_continue']
    with pytest.raises(ValueError, match='current project revision'):
        session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'stale selector',
                              expected_revision=revision, intent_id='stale-selection', timeout=10)
    second = session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'same original authority',
                                   expected_revision=current['revision'], intent_id='original-continuation', timeout=10)
    assert second['status'] == 'succeeded' and second['project_revision'] == current['revision']
    assert second['native_session']['id'] == first['native_session']['id']

    projects.bind(state, 'demo', 'reviewer', {'tool': 'codex', 'model': 'other-reviewer'}, current['revision'])
    observed = session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'same original authority',
                                    expected_revision=current['revision'], intent_id='original-continuation', timeout=10)
    assert observed['id'] == second['id']
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 2


def test_related_binding_rebind_and_restore_does_not_restore_native_authority(native_session_case):
    state, repo, config, runs = native_session_case
    original = state.project('demo')
    first = runs.run_agent(state, 'demo', 'implementer', 'begin fixture', timeout=10,
                           session_intent='role-revocation', expected_revision=original['revision'], codex_config=config)
    assert first['status'] == 'succeeded'
    changed = projects.bind(state, 'demo', 'implementer',
                            {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}, original['revision'])
    current = projects.bind(state, 'demo', 'implementer', original['bindings']['implementer'], changed['revision'])
    summary = session_records.inspect_session(state, 'demo', first['id'])
    assert not summary['can_continue'] and 'authority revision' in summary['reason']
    with pytest.raises(session_records._SessionAuthorityRevoked) as revoked:
        session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'stale authority',
                              expected_revision=current['revision'], intent_id='stale-authority', timeout=10)
    assert str(revoked.value) == 'Project authority revision or repository identity changed; start a new session'
    context = session_records._read_session_context(state, first)
    older_project = projects.native_authority_revision(current, context['role']) + 1
    for changed in ({'repo_identity': [0, 0]}, {'authority_revision': older_project}):
        with pytest.raises(ValueError) as unverifiable:
            session_records._validate_session_authority(state, {**context, **changed})
        assert type(unverifiable.value) is ValueError and str(unverifiable.value) == str(revoked.value)
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1


def test_session_concurrent_parent_has_one_real_effect(native_session_case):
    from concurrent.futures import ThreadPoolExecutor
    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                          session_intent='concurrent', expected_revision=revision, codex_config=config)
    def call(intent):
        try:
            return session_dispatch.continue_session(State(state.root), 'demo', first['id'], first['id'], 'PAUSE next',
                                          expected_revision=revision, intent_id=intent, timeout=10)
        except (ValueError, BlockingIOError) as error:
            return str(error)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(call, ['one', 'two']))
    assert sum(isinstance(value, dict) and value['status'] == 'succeeded' for value in outcomes) == 1, outcomes
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 2


def test_campaign_recipient_rejects_a_consumed_parent_before_native_reservation(native_session_case, monkeypatch):
    from types import SimpleNamespace

    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    original = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                              session_intent='campaign-parent', expected_revision=revision, codex_config=config)
    parent = original['id']
    assert session_dispatch.continue_session(state, 'demo', parent, parent, 'already authorized follow-up',
        expected_revision=revision, intent_id='existing-turn', timeout=10)['status'] == 'succeeded'
    gate = SimpleNamespace(native_clock=None, require_open=lambda: None, require_turn_context=lambda *args: None)
    monkeypatch.setattr(RecipientGate, 'load', lambda *args: gate)
    with pytest.raises(RecipientBlocked, match='stale_parent'):
        session_dispatch.continue_session(state, 'demo', parent, parent, 'the frozen Campaign prompt', expected_revision=revision,
                              intent_id='campaign-intent', campaign_recipient={'original': True}, timeout=10, wait_for_slot=True)
    assert continuations.continuation_receipt(state, 'demo', parent, parent, 'campaign-intent')['dispatch'] == 'unrecorded'
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 2


@pytest.mark.parametrize(('altered', 'message'), [
    ({'context_digest': 'b' * 64}, 'frozen Campaign recipient'),
    ({'role': 'reviewer'}, 'frozen Campaign recipient'),
    ({'native_id': 'different-native'}, 'frozen Campaign recipient'),
    ({'expected_revision': 2}, 'frozen Campaign recipient'),
    ({'status': 'unknown'}, 'Select the latest stopped turn'),
    ({'execution_stopped': False}, 'Select the latest stopped turn'),
    ({'native_id': None}, 'Select the latest stopped turn'),
    ({'latest_id': 'successor'}, 'Select the latest stopped turn'),
    ({'latest_id': 'successor', 'unverified_authority': True}, 'Original repository identity is unavailable'),
    ({}, 'Original role generation advanced'),
])
def test_campaign_recipient_requires_original_parent_before_reporting_revocation(tmp_path, monkeypatch,
                                                                                altered, message):
    from contextlib import nullcontext

    from ergora.agents.sessions import continuations, session_dispatch, session_records

    gate = object.__new__(RecipientGate)
    gate.native_clock = None
    gate.binding = {'context_digest': 'a' * 64, 'role': 'implementer', 'native_id': 'original-native'}
    gate.attempt = {'native_run_id': continuations.continuation_run_id('session', 'intent')}
    gate.declaration = {'session_id': 'session', 'parent_run_id': 'parent', 'intent_id': 'intent',
                        'prompt': 'Read the result.', 'timeout_seconds': 20}
    gate.opening = {'project_revision': 1}
    gate.reference = {'original': True}
    gate.require_open = lambda **kwargs: None
    parent = {'id': 'parent', 'session': {'id': 'session'},
              'context_digest': altered.get('context_digest', gate.binding['context_digest']),
              'status': altered.get('status', 'succeeded'),
              'execution_stopped': altered.get('execution_stopped', True),
              'native_session': {'id': altered.get('native_id', gate.binding['native_id'])}}
    turns = [parent]
    if 'latest_id' in altered:
        turns.append({**parent, 'id': altered['latest_id']})
    authority_reads = []

    def observe_authority(*args):
        authority_reads.append(True)
        if altered.get('unverified_authority'):
            raise ValueError('Original repository identity is unavailable')
        raise session_records._SessionAuthorityRevoked('Original role generation advanced')

    monkeypatch.setattr(agent_sources, 'find_run',
                        lambda *args: parent if args[-1] == 'parent' else None)
    monkeypatch.setattr(RecipientGate, 'load', lambda *args: gate)
    monkeypatch.setattr(session_dispatch, 'file_lock', lambda *args, **kwargs: nullcontext())
    # This proof uses an inert slot, so supply the boot sample without a host clock.
    monkeypatch.setattr(budget_clock, '_clock', lambda: ('00000000-0000-4000-8000-000000000001', 1))
    monkeypatch.setattr(session_records, '_session_turns', lambda *args: turns)
    monkeypatch.setattr(session_records, '_read_session_context', lambda *args: {'role': altered.get('role', 'implementer')})
    monkeypatch.setattr(session_records, '_validate_session_authority', observe_authority)
    with pytest.raises(ValueError, match=message) as caught:
        session_dispatch.continue_session(State(tmp_path), 'demo', 'session', 'parent', 'Read the result.',
                              expected_revision=altered.get('expected_revision', 1), intent_id='intent',
                              timeout=20, wait_for_slot=True, campaign_recipient={'original': True})
    assert authority_reads == ([] if altered.keys() & {'context_digest', 'role'} else [True])
    assert type(caught.value) is (ValueError if altered else session_records._SessionAuthorityRevoked)
    assert not (tmp_path / 'runs').exists()


@pytest.mark.parametrize('route', ['ordinary', 'campaign-result', 'campaign-assignment', 'campaign-bound-assignment'])
def test_native_continuation_forwards_original_context_to_inert_reservation(tmp_path, monkeypatch, route):
    from contextlib import nullcontext

    from ergora.agents.sessions import continuations, recipient_gate, session_dispatch, session_records

    state = State(tmp_path)
    session, parent_id, intent_id = f'{route}-session', f'{route}-parent', 'original-intent'
    native_id, revision, timeout = f'{route}-native', 7, 23
    prompt = 'Use the frozen original evidence'
    digest = {'ordinary': 'a', 'campaign-result': 'b', 'campaign-assignment': 'c', 'campaign-bound-assignment': 'd'}[route] * 64
    native_run_id = continuations.continuation_run_id(session, intent_id)
    root = {'id': session, 'context_digest': digest}
    parent = {'id': parent_id, 'session': {'id': session}, 'status': 'succeeded', 'execution_stopped': True,
              'native_session': {'id': native_id}}
    context = {'role': 'implementer', 'repo': str(tmp_path), 'binding': {'tool': 'codex'}}
    wait_for_slot = route != 'ordinary'
    reference = {'campaign': 'original', 'attempt_sha256': 'd' * 64} if wait_for_slot else None
    clock, lock = {'original-clock': True}, object()
    gate = None
    order = []
    calls = []
    frozen_binding = {'role': 'implementer', 'context_digest': digest, 'native_id': native_id}
    if reference is not None:
        gate = object.__new__(RecipientGate)
        gate.reference = reference
        gate.binding = frozen_binding
        gate.attempt = {'native_run_id': native_run_id}
        gate.declaration = {'session_id': session, 'parent_run_id': parent_id, 'intent_id': intent_id,
                            'prompt': prompt, 'timeout_seconds': timeout}
        gate.independent = route in ('campaign-assignment', 'campaign-bound-assignment')
        gate.native_clock = clock if route == 'campaign-bound-assignment' else None
        gate.opening = {'project_revision': revision, 'plan': {'assignment': {
            'assignee': {'role': 'implementer', 'generation': 4}, 'next_task': {'task_id': 'independent'}}}}
        gate.require_open = lambda **kwargs: None
        expected_opening = gate.opening

        def read_campaign_authority(actual_state, opening):
            assert actual_state is state and opening is expected_opening
            order.append('campaign-authority')
            return {'revision': revision, 'native_authority_revisions': {'implementer': 4}}

        def load_gate(home, project, submitted_reference):
            assert (home, project, submitted_reference) == (tmp_path, 'demo', reference)
            return gate

        original_context_check = gate.require_turn_context

        def check_context(actual_digest, actual_role):
            original_context_check(actual_digest, actual_role)
            order.append('frozen-context')

        monkeypatch.setattr(recipient_gate, 'require_check_project', read_campaign_authority)
        monkeypatch.setattr(RecipientGate, 'load', load_gate)
        monkeypatch.setattr(gate, 'require_turn_context', check_context)

    def read_context(actual_state, selected_root):
        assert actual_state is state and selected_root is root
        return context

    def read_authority(actual_state, actual_context):
        assert actual_state is state and actual_context is context
        order.append('native-authority')

    submitted = {'parent_run': parent_id, 'prompt': prompt, 'expected_revision': revision,
                 'timeout': timeout, 'intent_id': intent_id}
    if reference is not None:
        submitted['campaign_recipient'] = reference

    expected_args = (state, 'demo', session, parent, native_run_id, 2, prompt, timeout, clock, context,
                     digest, submitted, lock)
    admitted = {'id': native_run_id, 'context_digest': digest}

    def reserve(*args, check_admission_deadline, gate):
        assert args == expected_args and args[3] is parent and args[9] is context
        assert check_admission_deadline is wait_for_slot
        if wait_for_slot:
            assert gate.binding is frozen_binding and gate.submission() == submitted
            assert gate.independent is (route in ('campaign-assignment', 'campaign-bound-assignment'))
        else:
            assert gate is None
        calls.append(args)
        order.append('inert-reserve')
        return admitted

    monkeypatch.setattr(agent_sources, 'find_run', lambda *args: parent if args[-1] == parent_id else None)
    monkeypatch.setattr(session_dispatch, 'file_lock', lambda *args, **kwargs: nullcontext(lock))
    monkeypatch.setattr(session_records, '_session_turns', lambda *args: [root, parent])
    monkeypatch.setattr(session_records, '_read_session_context', read_context)
    monkeypatch.setattr(session_records, '_validate_session_authority', read_authority)
    def authorize(_timeout):
        assert route != 'campaign-bound-assignment', 'A bound Campaign retry must keep its original clock'
        return clock

    monkeypatch.setattr(budget_clock, 'authorize', authorize)
    monkeypatch.setattr(session_dispatch, '_reserve_session_turn', reserve)
    actual = session_dispatch.continue_session(state, 'demo', session, parent_id, prompt, expected_revision=revision,
                                   intent_id=intent_id, timeout=timeout, wait_for_slot=wait_for_slot,
                                   campaign_recipient=reference)
    assert actual is admitted and calls == [expected_args]
    assert order == (['frozen-context', 'native-authority', 'frozen-context', 'campaign-authority', 'inert-reserve']
                     if wait_for_slot else ['native-authority', 'inert-reserve'])
    assert not (tmp_path / 'runs').exists()


def test_campaign_recipient_slot_timeout_leaves_the_original_intent_unreserved(native_session_case, monkeypatch):
    from types import SimpleNamespace

    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    original = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                              session_intent='held-campaign-parent', expected_revision=revision, codex_config=config)
    parent = original['id']
    gate = SimpleNamespace(native_clock=None, require_open=lambda: None, remaining=lambda: 90)
    monkeypatch.setattr(RecipientGate, 'load', lambda *args: gate)
    monkeypatch.setattr(budget_clock, 'remaining', lambda *args: 0)
    with session_dispatch.file_lock(state.root / 'runs' / f'{parent}.session.lock', blocking=False), pytest.raises(
        continuations._SessionSlotTimeout, match='original session slot'
    ):
        session_dispatch.continue_session(state, 'demo', parent, parent, 'the frozen Campaign prompt', expected_revision=revision,
                              intent_id='held-campaign-intent', campaign_recipient={'original': True}, timeout=10,
                              wait_for_slot=True)
    assert continuations.continuation_receipt(state, 'demo', parent, parent, 'held-campaign-intent')['dispatch'] == 'unrecorded'
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1


@pytest.mark.skipif(sys.platform != 'linux', reason='Requires the original Linux process semantics')
def test_gated_reaper_freezes_stop_before_cleanup_publication(tmp_path):
    helper = '''
import json, os, shutil, sys, time
from pathlib import Path
from ergora.runtime.process import processes

working = Path(sys.argv[1])
program = shutil.which('sleep')
executable = os.stat(program)
observed = {'started': False, 'publishing': False, 'late_samples': 0}
publish = processes._write_lifecycle_record
def started(_):
    observed['started'] = True
def original_stop():
    if observed['publishing']:
        observed['late_samples'] += 1
    return observed['started']
def delayed_cleanup(directory, name, receipt):
    if name != 'process-cleanup.json':
        return publish(directory, name, receipt)
    assert receipt['model_waited'] and receipt['remaining_children'] == []
    observed['publishing'] = True
    publish(directory, name, receipt)
processes._write_lifecycle_record = delayed_cleanup
before = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
outcome = processes.run([program, '20'], working, working / 'output', 10, supervised=True,
                        record_lifecycle=True, stop_requested=original_stop, on_start=started,
                        payload_executable=(executable.st_dev, executable.st_ino))
assert before <= outcome['payload_exec']['observed_boottime_ns'] <= time.clock_gettime_ns(time.CLOCK_BOOTTIME)
print(json.dumps({'status': outcome['status'], 'late_samples': observed['late_samples']}))
'''
    result = subprocess.run([sys.executable, '-P', '-c', helper, str(tmp_path)], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'status': 'cancelled', 'late_samples': 0}


@pytest.mark.parametrize('fault', [None, 'other_boot', 'different_process', 'before_authorization', 'missing_sample'])
def test_native_payload_timing_joins_the_original_clock_and_process(fault):
    from ergora.agents.sessions.continuations import _payload_timing

    process = {'pid': 72, 'start_ticks': '200', 'boot_id': 'original'}
    clock = {'boot_id': 'other' if fault == 'other_boot' else 'original', 'boottime_ns': 10}
    payload = {'status': 'observed', 'direct_child': process,
               'observed_at_ns': 1, 'observed_boottime_ns': 9 if fault == 'before_authorization' else 15}
    if fault == 'different_process':
        payload['direct_child'] = {**process, 'pid': 73}
    if fault == 'missing_sample':
        payload.pop('observed_boottime_ns')
    expected = {'clock': 'linux_boottime', 'authorization_to_observed_exec_ns': 5} if fault is None else None
    assert _payload_timing({'clock': clock}, {'payload_exec': payload}, process) == expected


@pytest.mark.parametrize('end', ['release', 'expiry'])
def test_continuation_cli_waits_for_original_slot_within_turn_timeout(
        native_session_case, tmp_path, monkeypatch, capsys, end):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing, contextmanager
    from threading import Event

    from ergora.interfaces import cli

    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    prompt = tmp_path / 'successor.md'
    prompt.write_text('Continue the original task', encoding='utf-8')
    contended = Event()
    proceed = Event()
    original_lock = session_dispatch.file_lock

    @contextmanager
    def observe_lock(*args, **kwargs):
        try:
            with original_lock(*args, **kwargs) as lock:
                yield lock
        except BlockingIOError:
            if not contended.is_set():
                contended.set()
                assert proceed.wait(4)
            raise

    monkeypatch.setattr(session_dispatch, 'file_lock', observe_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        active = pool.submit(runs.run_agent, state, 'demo', 'implementer', 'SLEEP original',
                             timeout=15, session_intent='slot-parent', expected_revision=revision, codex_config=config)
        limit = time.monotonic() + 8
        while not (repo / 'native-ready').exists() and not active.done() and time.monotonic() < limit:
            time.sleep(.02)
        assert (repo / 'native-ready').exists()
        session = session_records.sessions(state, 'demo')['sessions'][0]
        root, parent = session['id'], session['latest_run']
        timeout = 1 if end == 'expiry' else 10
        command = ['--home', str(state.root), 'workflow', 'plumbing', 'agent', 'continue', 'demo', root, '--parent', parent,
                   '--prompt', str(prompt), '--revision', str(revision), '--intent', 'slot-successor',
                   '--wait-for-slot', '--timeout', str(timeout)]
        result = pool.submit(cli.main, command)
        selection = (state, 'demo', root, parent, 'slot-successor')
        try:
            assert contended.wait(3)
            assert continuations.continuation_receipt(*selection)['dispatch'] == 'unrecorded'
            if end == 'expiry':
                with closing(sqlite3.connect(state.root / 'ergora.sqlite3')) as db:
                    db.execute('BEGIN EXCLUSIVE')
                    proceed.set()
                    assert result.result(timeout=3) == 2
                assert 'Timed out waiting for the original session slot' in capsys.readouterr().err
                assert not active.done()
        finally:
            proceed.set()
            session_dispatch.stop_session(state, 'demo', root, parent, intent_id='stop-slot-parent')
        original = active.result(timeout=10)
        assert original['execution_stopped'] is True
        assert not Path('/proc', (repo / 'escape-pid').read_text()).exists()
        if end == 'release':
            assert result.result(timeout=10) == 0
            successor = json.loads(capsys.readouterr().out)
            assert successor['status'] == 'succeeded' and successor['session']['parent_run'] == parent
            assert successor['native_session']['id'] == original['native_session']['id']
            request = agent_sources.packet(agent_sources.turn_folder(state, successor['id']), 'request.json')
            assert request['clock']['authorized_at'] < original['finished']
            assert request['timeout'] == timeout
            receipt = continuations.continuation_receipt(*selection)
            assert receipt['dispatch'] == 'accepted' and receipt['native_start']['status'] == 'started'
            assert cli.main(command) == 0 and json.loads(capsys.readouterr().out)['id'] == successor['id']
        else:
            assert continuations.continuation_receipt(*selection)['dispatch'] == 'unrecorded'
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == (2 if end == 'release' else 1)


@pytest.mark.parametrize('binding_changes', [False, True])
def test_continuation_reconciles_duplicate_committed_before_slot_acquisition(
        native_session_case, monkeypatch, binding_changes):
    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                           session_intent='duplicate-race-root', expected_revision=revision, codex_config=config)
    request = (state, 'demo', first['id'], first['id'], 'same intent')
    options = {'expected_revision': revision, 'intent_id': 'duplicate-race', 'timeout': 10}
    original_find = agent_sources.find_run
    selected = continuations.continuation_run_id(first['id'], options['intent_id'])
    concurrent = []

    def find_after_concurrent_reservation(state, project, ident):
        saved = original_find(state, project, ident)
        if ident == selected and not concurrent:
            concurrent.append(None)
            concurrent[0] = session_dispatch.continue_session(*request, **options)
            if binding_changes:
                projects.bind(state, 'demo', 'implementer',
                              {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}, revision)
        return saved

    monkeypatch.setattr(agent_sources, 'find_run', find_after_concurrent_reservation)
    result = session_dispatch.continue_session(*request, **options, wait_for_slot=binding_changes)
    assert concurrent[0]['status'] == result['status'] == 'succeeded'
    assert concurrent[0]['id'] == result['id'] == selected
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 2


def test_session_missing_final_is_unknown_and_never_replays(native_session_case):
    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                          session_intent='unknown', expected_revision=revision, codex_config=config)
    final = state.root / 'runs' / (first['id'] + '.session-turn') / 'final'
    final.rename(final.with_name('saved-final'))
    observed = session_records.inspect_session(state, 'demo', first['id'])
    assert observed['status'] == 'unknown' and observed['can_continue'] is False
    again = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                           session_intent='unknown', expected_revision=revision, codex_config=config)
    assert again['status'] == 'unknown'
    with pytest.raises(ValueError, match='latest stopped'):
        session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'not authorized replay',
                              expected_revision=revision, intent_id='new')
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1


def test_continuation_receipt_distinguishes_original_dispatch_evidence(native_session_case, monkeypatch):
    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                          session_intent='first-receipt', expected_revision=revision, codex_config=config)
    selection = (state, 'demo', first['id'], first['id'], 'one-continuation')
    absent = continuations.continuation_receipt(*selection)
    assert absent['dispatch'] == 'unrecorded' and absent['run'] is None
    publish = run_records._publish_session_packet
    before_launch = []

    def observe_attempt(path, values):
        if path.name == 'attempt':
            before_launch.append(continuations.continuation_receipt(*selection)['dispatch'])
        publish(path, values)
        if path.name == 'attempt':
            before_launch.append(continuations.continuation_receipt(*selection)['dispatch'])

    with monkeypatch.context() as patch:
        patch.setattr(run_records, '_publish_session_packet', observe_attempt)
        run = session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'next', expected_revision=revision,
                                    intent_id=selection[-1], timeout=10)
    assert before_launch == ['reserved', 'attempted']
    assert run['status'] == 'succeeded' and run['id'] == absent['run_id']
    receipt = continuations.continuation_receipt(*selection)
    assert receipt['dispatch'] == 'accepted' and receipt['run']['status'] == 'succeeded'
    assert receipt['native_start']['status'] == 'started'
    with pytest.raises(ValueError, match='selected session, parent or intent'):
        continuations.continuation_receipt(state, 'demo', first['id'], 'other-parent', selection[-1])
    with state.connect() as db:
        original_run, = db.execute('SELECT document FROM agent_runs WHERE id=?', (run['id'],)).fetchone()
        db.execute("UPDATE agent_runs SET document='null' WHERE id=?", (run['id'],))
    with pytest.raises(ValueError, match='Saved native session run differs'):
        continuations.continuation_receipt(*selection)
    with state.connect() as db:
        db.execute('UPDATE agent_runs SET document=? WHERE id=?', (original_run, run['id']))

    folder = state.root / 'runs' / (run['id'] + '.session-turn')
    native_start = folder / 'native-start' / 'record.json'
    original_start = native_start.read_bytes()
    start_record = json.loads(original_start)
    earlier_ticks = str(int(start_record['owner']['start_ticks']) - 1)
    for change in ({'request_sha256': 'f' * 64}, {'process': {**start_record['process'], 'start_ticks': 'damaged'}},
                   {'process': {**start_record['process'], 'start_ticks': earlier_ticks}}):
        native_start.write_text(json.dumps({**start_record, **change}), encoding='utf-8')
        receipt = continuations.continuation_receipt(*selection)
        assert receipt['dispatch'] == 'accepted' and receipt['run']['status'] == 'succeeded'
        assert receipt['native_start']['status'] == 'incomplete'
    native_start.write_bytes(original_start)
    result = state.root / 'runs' / run['id'] / 'result.txt'
    retained = result.with_name('retained-result.txt')
    result.rename(retained)
    receipt = continuations.continuation_receipt(*selection)
    assert receipt['dispatch'] == 'accepted' and receipt['run']['status'] == 'unknown'
    assert 'Original outcome unavailable' in receipt['run']['error']
    retained.rename(result)
    final = folder / 'final' / 'record.json'
    original = final.read_bytes()
    final.write_text('[]', encoding='utf-8')
    receipt = continuations.continuation_receipt(*selection)
    assert receipt['dispatch'] == 'accepted' and receipt['run']['status'] == 'unknown'
    final.write_bytes(original)
    for name in ('owner', 'attempt'):
        (folder / name).rename(folder / ('retained-' + name))
    receipt = continuations.continuation_receipt(*selection)
    assert receipt['dispatch'] == 'incomplete' and receipt['run']['status'] == 'succeeded'
    assert 'no original attempt' in receipt['dispatch_error']
    for name in ('owner', 'attempt'):
        (folder / ('retained-' + name)).rename(folder / name)
    (folder / 'owner').rename(folder / 'retained-owner')
    final.write_text(json.dumps({**json.loads(original), 'status': 'unknown'}), encoding='utf-8')
    receipt = continuations.continuation_receipt(*selection)
    assert receipt['dispatch'] == 'incomplete' and receipt['run']['status'] == 'unknown'
    assert 'no original owner' in receipt['dispatch_error']
    (folder / 'retained-owner').rename(folder / 'owner')
    final.write_bytes(original)
    attempt_record = folder / 'attempt' / 'record.json'
    attempt_record.rename(attempt_record.with_name('retained.json'))
    assert 'attempt receipt is incomplete' in continuations.continuation_receipt(*selection)['dispatch_error']
    attempt_record.with_name('retained.json').rename(attempt_record)
    assert continuations.continuation_receipt(*selection)['run']['status'] == 'succeeded'

    # A supervisor launch failure follows the attempt and has no owner.
    def refuse_launch(*args, **kwargs):
        raise OSError('fixture owner launch refused')

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, 'Popen', refuse_launch)
        failed = session_dispatch.continue_session(state, 'demo', first['id'], run['id'], 'failed launcher',
                                      expected_revision=revision, intent_id='failed-launch', timeout=10)
    receipt = continuations.continuation_receipt(state, 'demo', first['id'], run['id'], 'failed-launch')
    assert failed['status'] == receipt['run']['status'] == 'failed' and receipt['dispatch'] == 'attempted'
    assert receipt['native_start']['status'] == 'unrecorded'
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 2


@pytest.mark.parametrize('end', ['stop', 'deadline', 'stalled-receipt'])
def test_continuation_receipt_identifies_live_native_process_until_original_stop(native_session_case, monkeypatch, tmp_path, end):
    from concurrent.futures import ThreadPoolExecutor

    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                          session_intent='native-start-parent', expected_revision=revision, codex_config=config)
    gate, witness = tmp_path / 'allow-native-start', tmp_path / 'start-witness.json'
    ready = tmp_path / "owner-ready"
    code = f'''import time
from pathlib import Path
from ergora.agents.attempts import run_records
from ergora.agents.sessions import session_worker
invoke = session_worker.agents.invoke
def wait_before_native(*args, **kwargs):
    Path({str(ready)!r}).touch()
    while not Path({str(gate)!r}).exists() and not kwargs['stop_requested']():
        time.sleep(.01)
    return invoke(*args, **kwargs)
session_worker.agents.invoke = wait_before_native
publish = run_records._publish_session_packet
def maybe_stall(path, values):
    if {end == 'stalled-receipt'!r} and path.name == 'native-start':
        Path({str(witness)!r}).write_bytes(values['record.json'])
        time.sleep(12)
    return publish(path, values)
run_records._publish_session_packet = maybe_stall
session_worker.session_main()
'''
    spawn = subprocess.Popen

    def inject(argv, *args, **kwargs):
        if len(argv) > 2 and argv[1] == '-c' and 'session_main' in argv[2]:
            argv = [*argv[:2], code, *argv[3:]]
        return spawn(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', inject)
    selection = (state, 'demo', first['id'], first['id'], 'live-native-start')
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(session_dispatch.continue_session, state, 'demo', first['id'], first['id'], 'SLEEP original',
                                  expected_revision=revision, intent_id=selection[-1], timeout=15 if end == 'stop' else 6)
        # Synchronize with the owner before querying SQLite so the observer cannot starve reservation.
        while not ready.exists() and not pending.done():
            time.sleep(.02)
        receipt = continuations.continuation_receipt(*selection)
        assert receipt['dispatch'] == 'accepted' and receipt['native_start']['status'] == 'unrecorded'
        gate.touch()
        while not (repo / 'native-ready').is_file() and not pending.done():
            time.sleep(.02)
        assert (repo / 'native-ready').is_file()
        receipt = continuations.continuation_receipt(*selection)
        if end == 'stalled-receipt':
            assert witness.is_file()
        else:
            assert receipt['native_start']['status'] == 'running'
        process = (json.loads(witness.read_bytes()) if end == 'stalled-receipt' else receipt['native_start'])['process']
        assert process['pid'] != receipt['run']['owner']['pid']
        if end == 'stop':
            stopped = session_dispatch.stop_session(state, 'demo', first['id'], receipt['run_id'], intent_id='original-stop')
            assert stopped['stop_requested'] is True
        result = pending.result(timeout=9 if end == 'stalled-receipt' else 15)
    after = continuations.continuation_receipt(*selection)
    assert after['run_id'] == result['id'] and result['execution_stopped'] is True
    if end != 'stop':
        folder = agent_sources.turn_folder(state, result['id'])
        request = agent_sources.packet(folder, 'request.json')
        assert budget_clock.remaining(request['clock'], request['timeout']) <= 0
        assert after['run']['stop_request'] is None and after['run']['status'] in ('timed_out', 'cancelled')
    else:
        assert after['run']['status'] == 'cancelled'
    if end == 'stalled-receipt':
        assert after['native_start']['status'] == 'incomplete' and 'pending' in after['native_start']['error']
    else:
        assert after['native_start'] == {'status': 'started', 'process': process}
    assert not Path('/proc', str(process['pid'])).exists()
    assert not Path('/proc', (repo/'escape-pid').read_text()).exists()
    assert len((repo/'native-calls.jsonl').read_text().splitlines()) == 2


def test_continuation_start_receipt_write_failure_keeps_original_reaper(native_session_case, monkeypatch, tmp_path):
    state, _, config, runs = native_session_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                          session_intent='receipt-failure-parent', expected_revision=revision, codex_config=config)
    witnessed = tmp_path / 'start-witness.jsonl'
    code = f'''from pathlib import Path
from ergora.agents.attempts import run_records
from ergora.agents.sessions import session_worker
publish = run_records._publish_session_packet
def fail_start(path, values):
    if path.name == 'native-start':
        with Path({str(witnessed)!r}).open('ab') as stream:
            stream.write(values['record.json'] + b'\\n')
        raise OSError('fixture start receipt write failed')
    return publish(path, values)
run_records._publish_session_packet = fail_start
session_worker.session_main()
'''
    spawn = subprocess.Popen

    def inject(argv, *args, **kwargs):
        if len(argv) > 2 and argv[1] == '-c' and 'session_main' in argv[2]:
            argv = [*argv[:2], code, *argv[3:]]
        return spawn(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', inject)
    kwargs = {'expected_revision': revision, 'intent_id': 'receipt-write-failure', 'timeout': 10}
    result = session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'short continuation', **kwargs)
    assert result['status'] == 'succeeded' and result['execution_stopped'] is True
    receipt = continuations.continuation_receipt(state, 'demo', first['id'], first['id'], kwargs['intent_id'])
    assert receipt['dispatch'] == 'accepted' and receipt['native_start'] == {
        'status': 'incomplete', 'error': 'fixture start receipt write failed'}
    assert session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'short continuation', **kwargs)['id'] == result['id']
    records = witnessed.read_text(encoding='utf-8').splitlines()
    assert len(records) == 1
    assert not Path('/proc', str(json.loads(records[0])['process']['pid'])).exists()


@pytest.mark.parametrize('fault', [OSError, RecursionError])
def test_session_reservation_survives_attempt_publication_failure_without_dispatch(native_session_case, monkeypatch, fault):
    state, repo, config, runs = native_session_case
    publish = run_records._publish_session_packet
    def fail_attempt(path, values):
        if path.name == 'attempt':
            raise fault('fixture attempt fsync failure')
        return publish(path, values)
    monkeypatch.setattr(run_records, '_publish_session_packet', fail_attempt)
    with pytest.raises(fault, match='fsync'):
        runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                       session_intent='reserved', expected_revision=state.project('demo')['revision'], codex_config=config)
    again = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                           session_intent='reserved', expected_revision=state.project('demo')['revision'], codex_config=config)
    assert again['status'] == 'unknown' and not (repo / 'native-calls.jsonl').exists()
    saved, = run_inspection.runs(State(state.root), 'demo')
    assert saved['id'] == again['id'] and saved['status'] == 'unknown'
    assert 'fixture attempt fsync failure' in saved['error'] and 'finished' not in saved
    folder = agent_sources.turn_folder(state, saved['id'])
    assert not (folder / 'attempt').exists() and not (folder / 'final').exists()


def test_native_session_child_exception_publishes_original_unknown_without_replay(native_session_case, monkeypatch):
    state, repo, config, runs = native_session_case
    marker = repo.parent / 'worker-error.txt'
    worker = f'''from pathlib import Path
from ergora.agents.attempts import run_records
from ergora.agents.sessions import session_worker
invoke = session_worker.agents.invoke
def lose_outcome(*args, **kwargs):
    invoke(*args, **kwargs)
    raise RuntimeError('fixture lost native outcome')
session_worker.agents.invoke = lose_outcome
try:
    session_worker.session_main()
except RuntimeError as error:
    Path({str(marker)!r}).write_text(str(error), encoding='utf-8')
    raise
'''
    original_popen = subprocess.Popen

    def launch_worker(argv, *args, **kwargs):
        if len(argv) > 2 and argv[1] == '-c' and 'session_main' in argv[2]:
            argv = [*argv[:2], worker, *argv[3:]]
        return original_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', launch_worker)
    options = {'session_intent': 'lost-child', 'expected_revision': state.project('demo')['revision'],
               'codex_config': config, 'timeout': 10}
    attempted = runs.run_agent(state, 'demo', 'implementer', 'one original effect', **options)
    assert marker.read_text(encoding='utf-8') == 'fixture lost native outcome'
    saved, = run_inspection.runs(State(state.root), 'demo')
    assert saved['id'] == attempted['id'] and saved['status'] == 'unknown' and saved['finished']
    assert 'fixture lost native outcome' in saved['error'] and saved['execution_stopped'] is False
    folder = agent_sources.turn_folder(state, saved['id'])
    assert agent_sources.packet(folder / 'final') == saved
    assert agent_sources.packet(folder / 'attempt')['request_sha256'] == saved['request_sha256']
    assert runs.run_agent(state, 'demo', 'implementer', 'one original effect', **options)['id'] == saved['id']
    assert session_records.inspect_session(state, 'demo', saved['id'])['can_continue'] is False
    assert len((repo / 'native-calls.jsonl').read_text(encoding='utf-8').splitlines()) == 1


@pytest.mark.parametrize('end', ['deadline', 'stop'])
def test_session_original_reaper_stops_escape_child_and_does_not_reopen_turn(native_session_case, end):
    from concurrent.futures import ThreadPoolExecutor
    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(runs.run_agent, state, 'demo', 'implementer', 'SLEEP original turn', 1 if end == 'deadline' else 10,
                             session_intent='cleanup', expected_revision=revision, codex_config=config)
        limit = time.monotonic() + 10
        while not (repo / 'native-ready').exists() and not future.done() and time.monotonic() < limit:
            time.sleep(.02)
        assert (repo / 'native-ready').exists()
        if end == 'stop':
            session = session_records.sessions(State(state.root), 'demo')['sessions'][0]
            stopped = session_dispatch.stop_session(State(state.root), 'demo', session['id'], session['latest_run'], intent_id='explicit-stop')
            assert stopped['stop_requested']
            assert stopped['run']['stop_request']['intent_id'] == 'explicit-stop'
        result = future.result(timeout=15)
    if result['status'] == 'unknown':
        # The original reaper may have returned while a later durability
        # operation failed. Keep that outcome unknown, rather than inventing a
        # timeout receipt; this test still requires actual owned-child closure.
        assert result['execution_stopped'] is True
        assert result['error'].startswith('Native artifacts lack durable confirmation:'), result
    else:
        assert result['status'] in ('timed_out', 'cancelled'), result
    assert result['execution_stopped'] is True
    escaped = int((repo / 'escape-pid').read_text())
    assert not Path('/proc', str(escaped)).exists(), 'The original subreaper must reap even a new-session child'
    again = runs.run_agent(state, 'demo', 'implementer', 'SLEEP original turn', 1 if end == 'deadline' else 10,
                           session_intent='cleanup', expected_revision=revision, codex_config=config)
    assert again['id'] == result['id'] and len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    continued = session_dispatch.continue_session(state, 'demo', result['session']['id'], result['id'], 'new explicit work',
                                      expected_revision=revision, intent_id='after-stop', timeout=10)
    assert continued['status'] == 'succeeded', continued
    assert continued['native_session']['id'] == result['native_session']['id']
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 2


def test_session_prebirth_rejection_is_distinct_from_consumed_attempt_failure(native_session_case, monkeypatch):
    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    with pytest.raises(session_records.SessionRejected) as rejected:
        runs.run_agent(state, 'demo', 'implementer', 'bad\0prompt', session_intent='rejected',
                       expected_revision=revision, codex_config=config)
    assert rejected.value.intent_id == 'rejected' and session_records.sessions(state, 'demo', intent_id='rejected')['sessions'] == []
    original = subprocess.Popen
    def refuse_helper(argv, *args, **kwargs):
        if len(argv) > 2 and argv[1] == '-c' and 'session_main' in argv[2]:
            raise OSError('fixture helper creation failed after durable attempt')
        return original(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'Popen', refuse_helper)
    attempted = runs.run_agent(state, 'demo', 'implementer', 'no effect', session_intent='consumed-popen',
                               expected_revision=revision, codex_config=config)
    assert attempted['status'] == 'failed' and attempted['execution_stopped'] is True
    assert (state.root / 'runs' / (attempted['id'] + '.session-turn') / 'attempt').is_dir()
    assert not (repo / 'native-calls.jsonl').exists()
    assert runs.run_agent(state, 'demo', 'implementer', 'no effect', session_intent='consumed-popen',
                          expected_revision=revision, codex_config=config)['id'] == attempted['id']


def test_session_skill_context_is_frozen_internally_and_complete_result_is_readable(native_session_case):
    import ergora.definitions.skills as skill_assets
    state, repo, config, runs = native_session_case
    skill = repo.parent / 'session-evidence'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('---\nname: session-evidence\ndescription: frozen selected evidence\n---\nORIGINAL RESOURCE\n')
    (skill / 'attachment.txt').write_text('complete attachment bytes')
    imported = skill_assets.import_bundle(state, 'demo', skill)
    first = runs.run_agent(state, 'demo', 'implementer', 'first', 10, ['session-evidence'],
                          session_intent='resource', expected_revision=state.project('demo')['revision'], codex_config=config)
    assert first['status'] == 'succeeded', first
    actual = skill_assets.get(state, 'demo', imported['digest'])
    Path(actual['path'], 'SKILL.md').write_text('CURRENT SOURCE CHANGED')
    second = session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'second',
                                  expected_revision=state.project('demo')['revision'], intent_id='second', timeout=10)
    assert second['status'] == 'succeeded', second
    calls = [json.loads(line) for line in (repo / 'native-calls.jsonl').read_text().splitlines()]
    assert all('ORIGINAL RESOURCE' in call['prompt'] and 'CURRENT SOURCE CHANGED' not in call['prompt'] for call in calls)
    context = state.root / 'runs' / (first['id'] + '.session') / 'context'
    assert (context / 'skills/session-evidence/attachment.txt').read_text() == 'complete attachment bytes'
    observed = run_inspection.output(state, 'demo', second['id'])['result']
    assert observed['available'] and observed['text'] == 'fixture-original turn 2'
    assert observed['sha256'] == second['result_sha256']


def test_new_native_turn_projects_only_current_original_memories(native_session_case, monkeypatch):
    from ergora.definitions import skills
    from ergora.improvement import memory
    from ergora.storage.assets import inventory_tree

    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    birth_time = '2026-11-26T04:00:00+00:00'
    expiry = '2026-11-26T04:05:00+00:00'
    monkeypatch.setattr(memory, 'now', lambda: birth_time)
    source = {'uri': 'git:ops/ingress.md', 'revision': 'source-original'}
    expiring = memory.save(state, 'demo', 'ingress observation 缓存', source, expires_at=expiry)
    changed = memory.save(state, 'demo', 'ingress historical port', source)
    valid = memory.save(state, 'demo', 'ingress current health', source)

    # A Skill can independently contain the same heading as the renderer.
    decoy = '\n\nProject observations with provenance (verify their applicability):\nUnrelated Skill example.'
    skill = repo.parent / 'scope-skill'
    skill.mkdir()
    (skill / 'SKILL.md').write_text(
        '---\nname: scope-skill\ndescription: required context\n---\nScope guidance.' + decoy)
    skills.import_bundle(state, 'demo', skill)
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10, skill_names=['scope-skill'],
                           recall='ingress', template='repository-governance', session_intent='initial-memory',
                           expected_revision=revision, codex_config=config)
    assert first['status'] == 'succeeded'
    root = first['id']
    context = agent_sources.session_folder(state, root) / 'context'
    frozen_inventory = inventory_tree(context)
    birth_source = agent_sources.request(state, 'demo', root)

    def continue_from(parent, intent):
        return session_dispatch.continue_session(state, 'demo', root, parent, intent, expected_revision=revision,
                                     intent_id=intent, timeout=10)

    before = continue_from(root, 'still-current')
    assert before['status'] == 'succeeded'
    before_source = agent_sources.request(state, 'demo', before['id'])
    assert before_source['request']['prompt'].removeprefix('still-current') == (
        birth_source['request']['prompt'].removeprefix('first'))

    monkeypatch.setattr(memory, 'now', lambda: expiry)
    new = memory.save(state, 'demo', 'ingress replacement port', {'uri': source['uri'], 'revision': 'source-next'},
                      changed['id'], changed['revision'])
    assert {record['id'] for record in memory.search(state, 'demo', 'ingress')['results']} == {new['id'], valid['id']}

    def unexpected_search(*args, **kwargs):
        pytest.fail('A new turn must not re-search or replace originally selected memory')
    monkeypatch.setattr(memory, 'search', unexpected_search)

    after = continue_from(before['id'], 'after-expiry')
    assert after['status'] == 'succeeded'
    after_source = agent_sources.request(state, 'demo', after['id'])
    after_prompt = after_source['request']['prompt']
    heading = '\n\nProject observations with provenance (verify their applicability):\n'
    template = '\n\nTemplate role requirements (return exactly one matching JSON object):\n'
    before_prompt = before_source['request']['prompt']
    after_recall, after_template = after_prompt.rsplit(heading, 1)[1].split(template, 1)
    assert after_template == before_prompt.split(template, 1)[1]
    assert decoy in after_prompt and 'Earlier native turns may contain historical project memories' in after_prompt
    projected = json.loads(after_recall)
    assert projected['results'] == [valid]
    assert projected['observed_at'] == birth_time and projected['validity_observed_at'] == expiry
    assert all(record['text'] not in after_prompt for record in (expiring, changed, new))

    memory.delete(state, 'demo', valid['id'], valid['revision'])
    empty = continue_from(after['id'], 'no-current-memory')
    empty_source = agent_sources.request(state, 'demo', empty['id'])
    assert empty['status'] == 'succeeded' and 'historical project memories' in empty_source['request']['prompt']
    assert empty_source['request']['prompt'].count(heading) == 1  # Skill example only.
    assert empty_source['request']['prompt'].split(template, 1)[1] == after_template
    assert valid['text'] not in empty_source['request']['prompt']

    monkeypatch.setattr(memory, 'catalog', lambda *args: pytest.fail('Original intent observation must not read live memory'))
    assert continue_from(before['id'], 'after-expiry')['id'] == after['id']
    assert agent_sources.request(state, 'demo', root) == birth_source
    assert agent_sources.request(state, 'demo', after['id']) == after_source
    assert inventory_tree(context) == frozen_inventory
    calls = [json.loads(line) for line in (repo / 'native-calls.jsonl').read_text().splitlines()]
    assert len(calls) == 4 and {item['id'] for item in calls} == {first['native_session']['id']}
    assert [item['prompt'] for item in calls] == [
        item['request']['prompt'] for item in (birth_source, before_source, after_source, empty_source)]


@pytest.mark.parametrize('failure', ['malformed-recall', 'malformed-catalog', 'unavailable-catalog'])
def test_invalid_native_recall_source_leaves_new_intent_unreserved(native_session_case, monkeypatch, failure):
    import sqlite3

    from ergora.improvement import memory

    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    memory.save(state, 'demo', 'ingress observation', {'uri': 'git:ops/ingress.md', 'revision': 'original'})
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10, recall='ingress',
                           session_intent='first-with-memory', expected_revision=revision, codex_config=config)
    assert first['status'] == 'succeeded'
    root = first['id']
    source = agent_sources.request(state, 'demo', root)

    with monkeypatch.context() as injected:
        if failure == 'malformed-recall':
            original = session_records._read_session_context(state, first)
            injected.setattr(session_records, '_read_session_context', lambda *_: {**original, 'suffix': 'Unbound memory'})
            error = 'Frozen session recall'
        else:
            def catalog(*_):
                if failure == 'unavailable-catalog':
                    raise sqlite3.OperationalError('memory database unavailable')
                return {'project': 'demo', 'observed_at': memory.now(), 'records': [None]}
            injected.setattr(memory, 'catalog', catalog)
            error = 'Cannot validate the original memory selection'
        with pytest.raises(ValueError, match=error):
            session_dispatch.continue_session(state, 'demo', root, root, 'next', expected_revision=revision,
                                  intent_id='next', timeout=10)

    assert continuations.continuation_receipt(state, 'demo', root, root, 'next')['dispatch'] == 'unrecorded'
    assert agent_sources.request(state, 'demo', root) == source
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    second = session_dispatch.continue_session(state, 'demo', root, root, 'next', expected_revision=revision,
                                   intent_id='next', timeout=10)
    assert second['status'] == 'succeeded' and second['native_session']['id'] == first['native_session']['id']


def test_session_result_fsync_failure_keeps_stopped_execution_and_unknown_outcome(native_session_case, monkeypatch):
    state, repo, config, runs = native_session_case
    original = subprocess.Popen
    code = '''import os
from ergora.agents.sessions.session_worker import session_main
real = os.fsync
def fail_result(descriptor):
    if os.readlink('/proc/self/fd/' + str(descriptor)).endswith('/result.txt'):
        raise OSError('fixture result fsync failure')
    return real(descriptor)
os.fsync = fail_result
session_main()
'''
    def inject_in_helper(argv, *args, **kwargs):
        if len(argv) > 2 and argv[1] == '-c' and 'session_main' in argv[2]:
            argv = [*argv[:2], code, *argv[3:]]
        return original(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'Popen', inject_in_helper)
    result = runs.run_agent(state, 'demo', 'implementer', 'one effect', 10,
                           session_intent='result-fsync', expected_revision=state.project('demo')['revision'], codex_config=config)
    assert result['status'] == 'unknown' and result['execution_stopped'] is True
    assert 'durable confirmation' in result['error'] and (repo / 'turn-1.txt').exists()
    observed = session_records.inspect_session(state, 'demo', result['session']['id'])
    assert observed['can_continue'] is False and 'fsync' in observed['reason']
    again = runs.run_agent(state, 'demo', 'implementer', 'one effect', 10,
                          session_intent='result-fsync', expected_revision=state.project('demo')['revision'], codex_config=config)
    assert again['id'] == result['id'] and len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    with pytest.raises(ValueError, match='unknown parents'):
        session_dispatch.continue_session(state, 'demo', result['session']['id'], result['id'], 'do not repeat the unknown effect',
                              expected_revision=state.project('demo')['revision'], intent_id='blocked')


def test_session_turn_capacity_keeps_every_admitted_chain_readable_and_existing_intents_observable(tmp_path, monkeypatch):
    import sqlite3
    import uuid
    from contextlib import contextmanager, nullcontext

    from ergora.agents.sessions import session_dispatch, session_records
    database = sqlite3.connect(':memory:')
    database.execute('CREATE TABLE agent_runs (id TEXT PRIMARY KEY, project TEXT, document TEXT)')
    @contextmanager
    def connect():
        yield database
    state = State(tmp_path)
    monkeypatch.setattr(state, "connect", connect)
    monkeypatch.setattr(state, "project", lambda name: {"id": name})
    root = 'capacity-root'
    limit = session_records._MAX_SESSION_TURNS
    previous = None
    for ordinal in range(limit - 1):
        ident = root if ordinal == 0 else 'turn-' + str(ordinal)
        document = {'id': ident, 'project': 'demo', 'session': {'id': root, 'parent_run': previous, 'ordinal': ordinal},
                    'status': 'succeeded', 'execution_stopped': True, 'native_session': {'id': 'fixed-native'},
                    'submitted': {'intent_id': 'birth' if ordinal == 0 else 'existing-' + str(ordinal)}, 'context_digest': '0' * 64}
        database.execute('INSERT INTO agent_runs VALUES (?,?,?)', (ident, 'demo', json.dumps(document)))
        previous = ident
    assert previous is not None
    context = {'repo': str(tmp_path), 'role': 'implementer', 'binding': {'tool': 'codex'},
               'sandbox': 'workspace-write', 'project_revision': 1}
    monkeypatch.setattr(session_records, '_observe_session_run', lambda state, document: document)
    monkeypatch.setattr(session_records, '_read_session_context', lambda state, root: context)
    monkeypatch.setattr(session_records, '_validate_session_authority', lambda state, context: None)
    monkeypatch.setattr(session_dispatch, 'file_lock', lambda *args, **kwargs: nullcontext(None))
    monkeypatch.setattr(budget_clock, 'authorize', lambda timeout: {'unused_by_effect_stub': True})
    admitted = []
    def reserve(_state, _project, _root, _parent, _ident, ordinal, *args, check_admission_deadline=False, gate=None):
        admitted.append(ordinal)
    monkeypatch.setattr(session_dispatch, '_reserve_session_turn', reserve)
    assert session_records.inspect_session(state, 'demo', root)['can_continue'] is True
    session_dispatch.continue_session(state, 'demo', root, previous, 'last allowed new turn', expected_revision=1, intent_id='last')
    assert admitted == [limit - 1]
    ident = uuid.uuid5(uuid.NAMESPACE_URL, 'ergora:native-turn:' + root + ':existing-final').hex
    submitted = {'parent_run': previous, 'prompt': 'existing final', 'expected_revision': 1,
                 'timeout': 300, 'intent_id': 'existing-final'}
    final = {'id': ident, 'project': 'demo', 'session': {'id': root, 'parent_run': previous, 'ordinal': limit - 1},
             'status': 'succeeded', 'execution_stopped': True, 'native_session': {'id': 'fixed-native'}, 'submitted': submitted}
    database.execute('INSERT INTO agent_runs VALUES (?,?,?)', (ident, 'demo', json.dumps(final)))
    observed = session_records.inspect_session(state, 'demo', root)
    assert observed['can_continue'] is False and str(limit) in observed['reason']
    assert session_records.sessions(state, 'demo')['sessions'][0]['id'] == root
    with pytest.raises(ValueError, match='no new turn was reserved'):
        session_dispatch.continue_session(state, 'demo', root, ident, 'over capacity', expected_revision=1, intent_id='over-limit')
    assert admitted == [limit - 1] and database.execute('SELECT COUNT(*) FROM agent_runs').fetchone()[0] == limit
    assert session_dispatch.continue_session(state, 'demo', root, previous, 'existing final',
                                  expected_revision=1, intent_id='existing-final') == final
    database.close()


def test_published_final_requires_successful_sync_and_stable_readback_before_terminal_observation(native_session_case, monkeypatch):
    state, repo, config, runs = native_session_case
    marker = repo.parent / 'final-sync-failure.json'
    worker = '''import json
from pathlib import Path
from ergora.agents.sessions import session_worker
from ergora.evidence import agent_sources
original = agent_sources.sync_directory_chain
def fail_final(directory):
    if directory.name == 'final':
        Path(__MARKER__).write_text(json.dumps({'visible': True, 'status': json.loads((directory/'record.json').read_bytes())['status']}))
        raise OSError('fixture post-publication final directory fsync failure')
    return original(directory)
agent_sources.sync_directory_chain = fail_final
session_worker.session_main()
'''.replace('__MARKER__', repr(str(marker)))
    original_popen = subprocess.Popen
    original_sync = agent_sources.sync_directory_chain
    confirmations = []
    def invoke_worker(argv, *args, **kwargs):
        if len(argv) > 2 and argv[1] == '-c' and 'session_main' in argv[2]:
            argv = [*argv[:2], worker, *argv[3:]]
        return original_popen(argv, *args, **kwargs)
    def fail_observer(directory):
        if directory.name == 'final':
            confirmations.append(str(directory))
            raise OSError('fixture persistent final directory fsync failure')
        return original_sync(directory)
    monkeypatch.setattr(subprocess, 'Popen', invoke_worker)
    monkeypatch.setattr(agent_sources, 'sync_directory_chain', fail_observer)
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'one actual fake effect', 10,
                           session_intent='final-publication', expected_revision=revision, codex_config=config)
    assert json.loads(marker.read_text()) == {'visible': True, 'status': 'succeeded'}
    assert first['status'] == 'unknown' and first['execution_stopped'] is False and confirmations
    assert session_records.inspect_session(state, 'demo', first['id'])['can_continue'] is False
    again = runs.run_agent(state, 'demo', 'implementer', 'one actual fake effect', 10,
                           session_intent='final-publication', expected_revision=revision, codex_config=config)
    assert again['status'] == 'unknown' and len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    # An explicit observer can finish durability confirmation of the exact
    # existing packet after storage recovers. It never repeats native work.
    monkeypatch.setattr(agent_sources, 'sync_directory_chain', original_sync)
    confirmed = session_records.inspect_session(state, 'demo', first['id'])
    assert confirmed['status'] == 'succeeded' and confirmed['can_continue'] is True
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    # Identical bytes on a replaced inode during confirmation are not the held
    # original object and cannot grant a terminal observation either.
    def replace_final(directory):
        original_sync(directory)
        if directory.name == 'final':
            path = directory / 'record.json'
            replacement = directory / 'replacement.json'
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
    monkeypatch.setattr(agent_sources, 'sync_directory_chain', replace_final)
    changed = session_records.inspect_session(state, 'demo', first['id'])
    assert changed['status'] == 'unknown' and changed['can_continue'] is False


def test_supervised_cleanup_exception_retains_unknown_and_never_claims_the_owned_subtree_stopped(native_session_case):
    state, repo, config, _ = native_session_case
    code = r'''
import json,os,signal,subprocess,sys
from pathlib import Path
import ergora.agents.runs as agent_runs
from ergora.runtime.process import process_tree, process_identity
from ergora.agents.sessions import session_records
from ergora.storage.state import State
state=State(Path(sys.argv[1]));repo=Path(sys.argv[2]);config=Path(sys.argv[3])
process_tree.prepare_supervised() # probe-only outer owner for exact final cleanup
original=subprocess.Popen
worker="from ergora.agents.sessions import session_worker; from ergora.runtime.process import process_tree\ndef fail():\n raise OSError('fixture original reaper failed before confirmation')\nprocess_tree.reap_children=fail\nsession_worker.session_main()"
def inject(argv,*args,**kwargs):
    if len(argv)>2 and argv[1]=='-c' and 'session_main' in argv[2]:
        argv=[*argv[:2],worker,*argv[3:]]
    return original(argv,*args,**kwargs)
subprocess.Popen=inject
escaped=None
try:
    result=agent_runs.run_agent(state,'demo','implementer','SLEEP actual owned escape',1,
        session_intent='cleanup-unconfirmed',expected_revision=state.project('demo')['revision'],codex_config=config)
    escaped=int((repo/'escape-pid').read_text())
    identity=process_identity.identity(escaped)
    assert result['status']=='unknown' and result['execution_stopped'] is False,result
    assert 'original reaper failed' in result['error']
    assert session_records.inspect_session(state,'demo',result['session']['id'])['can_continue'] is False
finally:
    if escaped is not None:
        try:process_identity.notify_identity(process_identity.identity(escaped),signal.SIGKILL)
        except (FileNotFoundError,ProcessLookupError,ValueError):pass
        os.waitpid(escaped,0)
print(json.dumps({'original_cleanup_unconfirmed':True,'owned_escape_observed_live':bool(identity),
                  'probe_owned_child_reaped':not Path('/proc',str(escaped)).exists()}))
'''
    result = subprocess.run([sys.executable, '-c', code, str(state.root), str(repo), str(config)],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {'original_cleanup_unconfirmed': True, 'owned_escape_observed_live': True,
                                        'probe_owned_child_reaped': True}


def test_complete_encoded_request_is_bounded_before_birth_or_continuation_reservation(native_session_case, monkeypatch):
    state, repo, config, runs = native_session_case
    revision = state.project('demo')['revision']
    prompt = chr(1) * 1_000_000
    session_records._session_prompt(prompt, 10) # public UTF-8 bound is unchanged
    original_store = run_records._store
    stored = []
    def capture_store(state, document):
        stored.append(document['id'])
        return original_store(state, document)
    monkeypatch.setattr(run_records, '_store', capture_store)
    with pytest.raises(session_records.SessionRejected, match='Complete encoded session packet') as rejected:
        runs.run_agent(state, 'demo', 'implementer', prompt, 10, session_intent='encoded-birth',
                       expected_revision=revision, codex_config=config)
    assert rejected.value.intent_id == 'encoded-birth' and stored == []
    assert session_records.sessions(state, 'demo', intent_id='encoded-birth')['sessions'] == []
    assert list((state.root / 'runs').glob('*.session-turn')) == [] and not (repo / 'native-calls.jsonl').exists()
    first = runs.run_agent(state, 'demo', 'implementer', 'valid original parent', 10,
                           session_intent='encoded-parent', expected_revision=revision, codex_config=config)
    before = list(stored)
    with pytest.raises(session_records.SessionRejected, match='Complete encoded session packet') as rejected:
        session_dispatch.continue_session(state, 'demo', first['id'], first['id'], prompt,
                              expected_revision=revision, intent_id='encoded-child', timeout=10)
    assert rejected.value.intent_id == 'encoded-child' and stored == before
    observed = session_records.inspect_session(state, 'demo', first['id'])
    assert observed['latest_run'] == first['id'] and observed['can_continue'] is True
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1


@pytest.mark.parametrize('resource_characters', [1_450_000, 1_700_000])
def test_frozen_context_encoded_and_aggregate_capacity_are_checked_before_publication(native_session_case, monkeypatch, resource_characters):
    import ergora.definitions.skills as skill_assets
    state, repo, config, runs = native_session_case
    skill = repo.parent / 'encoded-context'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('---\nname: encoded-context\ndescription: bounded complete context\n---\n' + chr(1) * resource_characters)
    skill_assets.import_bundle(state, 'demo', skill)
    published = []
    publisher = run_records.publish_directory
    def capture(staged, destination):
        published.append(destination.name)
        return publisher(staged, destination)
    monkeypatch.setattr(run_records, 'publish_directory', capture)
    with pytest.raises(session_records.SessionRejected, match='exceeds'):
        runs.run_agent(state, 'demo', 'implementer', 'small legal public prompt', 10, ['encoded-context'],
                       session_intent='context-capacity', expected_revision=state.project('demo')['revision'], codex_config=config)
    assert 'context' not in published and run_inspection.runs(state, 'demo') == []
    assert not (repo / 'native-calls.jsonl').exists()


def native_document_request(repo, ordinal=0):
    calls = [json.loads(line) for line in (repo / 'native-calls.jsonl').read_text().splitlines()]
    prompt = calls[ordinal]['prompt']
    body = prompt.split('ERGORA_DOCUMENT_REQUEST\n', 1)[1]
    task, end = json.JSONDecoder().raw_decode(body)
    assert body[end:].lstrip().startswith('END_ERGORA_DOCUMENT_REQUEST')
    return task


def native_document_history(state):
    directory = state.root / 'retrospectives' / 'documents'
    return {path.relative_to(directory).as_posix(): path.read_bytes() for path in directory.rglob('*') if path.is_file()}


def test_continuation_receipt_preserves_partial_request_before_reservation(native_correction_case, monkeypatch):
    state, repo, config, runs, _ = native_correction_case
    projects.create(state, 'other', repo)
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                          session_intent='partial-parent', expected_revision=revision, codex_config=config)
    assert first['status'] == 'succeeded' and first['correction_suggestion']['available'] is True
    parent = first['id']
    intent = 'partial-successor'
    selection = (state, 'demo', parent, parent)
    absent = continuations.continuation_receipt(*selection, intent)
    assert absent['dispatch'] == 'unrecorded' and absent['run'] is None
    ident = absent['run_id']
    turn = agent_sources.turn_folder(state, ident)
    request = turn / 'request.json'

    def lose_after_request(owner, document):
        assert document['id'] == ident and request.is_file()
        raise OSError('Fixture database reservation failure after native request publication')

    with monkeypatch.context() as patch:
        patch.setattr(run_records, '_store', lose_after_request)
        with pytest.raises(OSError, match='reservation failure'):
            session_dispatch.continue_session(*selection, 'second original turn', expected_revision=revision,
                                  intent_id=intent, timeout=10)

    original = request.read_bytes(), request.stat().st_ino
    original_input = json.loads(original[0])
    assert original_input['correction_suggestion']['proposal_id'] is not None
    documents = native_document_history(state)
    control = State(state.root, read_only=True)
    receipt = continuations.continuation_receipt(control, 'demo', parent, parent, intent)
    assert receipt == dict(absent, dispatch='incomplete',
                           dispatch_error='Original continuation request has no verified reservation')
    assert continuations.continuation_receipt(control, 'other', parent, parent, intent) == absent
    with pytest.raises(ValueError, match='selected project, session, parent or intent'):
        continuations.continuation_receipt(control, 'demo', parent, 'other-parent', intent)
    assert continuations.continuation_receipt(control, 'demo', parent, parent, 'other-intent')['dispatch'] == 'unrecorded'
    assert continuations.continuation_receipt(control, 'demo', 'other-session', parent, intent)['dispatch'] == 'unrecorded'

    def unexpected_effect(*args, **kwargs):
        pytest.fail('An unverified reservation can only be observed')

    with monkeypatch.context() as patch:
        patch.setattr(document_corrections, 'prepare_native', unexpected_effect)
        patch.setattr(run_records, '_publish_session_packet', unexpected_effect)
        patch.setattr(run_records, '_store', unexpected_effect)
        patch.setattr(subprocess, 'Popen', unexpected_effect)
        for wait_for_slot, prompt in ((False, 'second original turn'), (True, 'different submitted prompt')):
            with pytest.raises(ValueError, match='no verified reservation') as error:
                session_dispatch.continue_session(*selection, prompt, expected_revision=revision, intent_id=intent,
                                      timeout=10, wait_for_slot=wait_for_slot)
            assert not isinstance(error.value, session_records.SessionRejected)
    assert continuations.continuation_receipt(control, 'demo', parent, parent, intent) == receipt
    assert (request.read_bytes(), request.stat().st_ino) == original
    assert list(turn.iterdir()) == [request]
    assert agent_sources.find_run(control, 'demo', ident) is None
    assert native_document_history(state) == documents
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1


@pytest.mark.parametrize('expire_during', ['authority', 'correction'])
def test_slot_wait_expires_before_first_durable_admission(native_correction_case, monkeypatch, expire_during):
    state, repo, config, runs, _ = native_correction_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10,
                          session_intent='slot-admission-parent', expected_revision=revision, codex_config=config)
    assert first['status'] == 'succeeded'
    initial_history = native_document_history(state)
    expired = False
    checks = 0
    remaining = budget_clock.remaining
    validate = session_records._validate_session_authority
    snapshot = document_corrections._snapshot

    def late_authority(context_state, context):
        nonlocal checks, expired
        result = validate(context_state, context)
        checks += 1
        if expire_during == 'authority' and checks == 2:
            expired = True
        return result

    def late_snapshot(*args, **kwargs):
        nonlocal expired
        result = snapshot(*args, **kwargs)
        if expire_during == 'correction':
            expired = True
        return result

    monkeypatch.setattr(session_records, '_validate_session_authority', late_authority)
    monkeypatch.setattr(document_corrections, '_snapshot', late_snapshot)
    monkeypatch.setattr(budget_clock, 'remaining',
                        lambda *args, **kwargs: 0 if expired else remaining(*args, **kwargs))

    selection = (state, 'demo', first['id'], first['id'])
    intent = 'slot-admission-expired'
    with pytest.raises(TimeoutError, match='Timed out waiting for the original session slot'):
        session_dispatch.continue_session(*selection, 'keep checking the contract', expected_revision=revision,
                              intent_id=intent, timeout=10, wait_for_slot=True)
    assert continuations.continuation_receipt(*selection, intent)['dispatch'] == 'unrecorded'
    assert native_document_history(state) == initial_history
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1


def test_changed_native_recall_rejects_before_first_correction_write(native_correction_case, monkeypatch):
    from ergora.improvement import document_corrections, memory
    from ergora.storage.assets import inventory_tree

    state, repo, config, runs, before = native_correction_case
    observed = '2026-11-26T04:00:00+00:00'
    expiry = '2026-11-26T04:05:00+00:00'
    monkeypatch.setattr(memory, 'now', lambda: observed)
    source = {'uri': 'git:ops/ingress.md', 'revision': 'original'}
    expiring = memory.save(state, 'demo', 'ingress expiring evidence', source, expires_at=expiry)
    changed = memory.save(state, 'demo', 'ingress superseded evidence', source)
    retained = memory.save(state, 'demo', 'ingress current evidence', source)
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10, recall='ingress',
                           session_intent='recall-correction-birth', expected_revision=revision, codex_config=config)
    assert first['status'] == 'succeeded' and first['correction_suggestion']['can_apply'] is True
    root = first['id']
    frozen_request = agent_sources.request(state, 'demo', root)
    context_path = agent_sources.session_folder(state, root) / 'context'
    frozen_context = inventory_tree(context_path)
    corrections = native_document_history(state)
    intent = 'recall-correction-next'
    snapshot = document_corrections._snapshot

    def late_snapshot(*args, **kwargs):
        nonlocal observed
        material = snapshot(*args, **kwargs)
        observed = expiry
        memory.save(state, 'demo', 'ingress replacement evidence', source, changed['id'], changed['revision'])
        return material

    with monkeypatch.context() as injected:
        injected.setattr(document_corrections, '_snapshot', late_snapshot)
        with pytest.raises(session_records.SessionRejected, match='selected memory changed') as rejected:
            session_dispatch.continue_session(state, 'demo', root, root, 'next', expected_revision=revision, intent_id=intent, timeout=10)
    assert rejected.value.intent_id == intent
    receipt = continuations.continuation_receipt(state, 'demo', root, root, intent)
    assert receipt['dispatch'] == 'unrecorded' and receipt['run'] is None
    assert not agent_sources.turn_folder(state, receipt['run_id']).exists()
    assert native_document_history(state) == corrections
    assert inventory_tree(context_path) == frozen_context and (repo / 'AGENTS.md').read_bytes() == before
    assert agent_sources.request(state, 'demo', root) == frozen_request
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1

    second = session_dispatch.continue_session(state, 'demo', root, root, 'next', expected_revision=revision, intent_id=intent, timeout=10)
    assert second['id'] == receipt['run_id'] and second['status'] == 'succeeded'
    assert second['native_session']['id'] == first['native_session']['id']
    saved = agent_sources.request(state, 'demo', second['id'])
    prompt = saved['request']['prompt']
    assert retained['text'] in prompt and 'ERGORA_DOCUMENT_REQUEST' in prompt
    assert all(record['text'] not in prompt for record in (expiring, changed))
    assert 'ingress replacement evidence' not in prompt
    retry = session_dispatch.continue_session(state, 'demo', root, root, 'next', expected_revision=revision, intent_id=intent, timeout=10)
    assert retry['id'] == second['id'] and agent_sources.request(state, 'demo', second['id']) == saved
    calls = [json.loads(line) for line in (repo / 'native-calls.jsonl').read_text().splitlines()]
    assert len(calls) == 2 and calls[-1]['prompt'] == prompt


@pytest.mark.parametrize('slow_read', [1, 2], ids=['projection', 'admission'])
def test_default_native_recall_cutoff_leaves_original_intent_unrecorded(native_session_case, monkeypatch, slow_read):
    from ergora.improvement import memory

    state, repo, config, runs = native_session_case
    memory.save(state, 'demo', 'ingress observation', {'uri': 'git:ops/ingress.md', 'revision': 'original'})
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'first', timeout=10, recall='ingress',
                           template='repository-governance', session_intent='cutoff-parent',
                           expected_revision=revision, codex_config=config)
    assert first['status'] == 'succeeded'
    root = first['id']
    saved = agent_sources.request(state, 'demo', root)
    catalog = memory.catalog
    calls = 0

    def slow_catalog(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == slow_read:
            time.sleep(1.1)
        return catalog(*args, **kwargs)

    monkeypatch.setattr(memory, 'catalog', slow_catalog)
    intent = 'cutoff-child'
    with pytest.raises(session_records.SessionRejected, match='Original turn expired') as expired:
        session_dispatch.continue_session(state, 'demo', root, root, 'next', expected_revision=revision, intent_id=intent, timeout=1)
    assert expired.value.intent_id == intent and calls == slow_read
    receipt = continuations.continuation_receipt(state, 'demo', root, root, intent)
    assert receipt['dispatch'] == 'unrecorded' and receipt['run'] is None
    assert not agent_sources.turn_folder(state, receipt['run_id']).exists()
    assert agent_sources.request(state, 'demo', root) == saved
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1


def test_native_correction_original_source_preview_continuation_and_exact_apply(native_correction_case):
    from fixtures.document_corrections_support import consent

    from ergora.improvement import document_corrections as documents

    state, repo, config, runs, before = native_correction_case
    revision = state.project('demo')['revision']
    raw = 'Correction: preserve café and 中文.\r\nUse the actual contract, not an assumption.\r\n'
    first = runs.run_agent(state, 'demo', 'implementer', raw, timeout=10,
                           session_intent='correction-original', expected_revision=revision, codex_config=config)
    assert first['status'] == 'succeeded' and first['execution_stopped'] is True, first
    assert first['submitted']['prompt'] == raw
    suggestion = first['correction_suggestion']
    assert suggestion['enabled'] is True and suggestion['available'] is True and suggestion['can_apply'] is True
    preview = suggestion['preview']
    task = native_document_request(repo)
    request_path = state.root / 'runs' / (first['id'] + '.session-turn') / 'request.json'
    request_bytes = request_path.read_bytes()
    request = json.loads(request_bytes)
    assert request['schema'] is None and request['submitted']['prompt'] == raw
    assert request['prompt'].startswith(raw)
    assert task == preview['request'] and task['correction']['text'] == raw
    assert task['correction']['sha256'] == hashlib.sha256(raw.encode('utf-8')).hexdigest()
    source = task['correction']['native']
    assert {name: source[name] for name in ('session_id', 'run_id', 'parent_run_id', 'ordinal', 'intent_id', 'project_revision')} == {
        'session_id': first['id'], 'run_id': first['id'], 'parent_run_id': None, 'ordinal': 0,
        'intent_id': 'correction-original', 'project_revision': revision}
    assert source['raw_prompt_sha256'] == hashlib.sha256(raw.encode('utf-8')).hexdigest()
    submitted_bytes = json.dumps(first['submitted'], ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    assert source['submitted_sha256'] == hashlib.sha256(submitted_bytes).hexdigest()
    assert source['clock'] == request['clock']
    result_bytes = Path(first['result']).read_bytes()
    assert result_bytes == (repo / 'native-reply-1.txt').read_bytes()
    assert result_bytes.startswith(b'fixture-original turn 1\nERGORA_DOCUMENT_PROPOSAL ')
    assert hashlib.sha256(result_bytes).hexdigest() == first['result_sha256']
    assert preview['source']['native_request_sha256'] == first['request_sha256'] == hashlib.sha256(request_bytes).hexdigest()
    assert preview['source']['native_prompt_sha256'] == first['prompt_sha256'] == hashlib.sha256(request['prompt'].encode('utf-8')).hexdigest()
    assert preview['source']['native_result_sha256'] == first['result_sha256']
    assert preview['source']['document_request_sha256'] == task['request_sha256']
    proposal_bytes = result_bytes.split(('ERGORA_DOCUMENT_PROPOSAL ' + task['request_sha256'] + '\n').encode('utf-8'), 1)[1]
    proposal_bytes = proposal_bytes.split(('\nEND_ERGORA_DOCUMENT_PROPOSAL ' + task['request_sha256']).encode('utf-8'), 1)[0]
    assert preview['source']['proposal_span_sha256'] == hashlib.sha256(proposal_bytes).hexdigest()
    eligibility_slot = state.root / 'retrospectives/documents/demo' / suggestion['proposal_id']
    eligibility = documents._record(eligibility_slot / 'native-eligibility')
    assert eligibility['candidate_digest'] == preview['candidate_digest']
    assert eligibility['document_request_sha256'] == task['request_sha256']
    assert eligibility['native_request_sha256'] == first['request_sha256']
    assert eligibility['native_prompt_sha256'] == first['prompt_sha256']
    assert eligibility['native_result_sha256'] == first['result_sha256']
    assert eligibility['remaining_seconds'] > 0
    assert preview['change']['path'] == 'AGENTS.md' and preview['change']['before']['text'].encode('utf-8') == before
    assert preview['change']['before']['mode'] == preview['change']['after']['mode'] == 0o754
    assert preview['change']['after']['text'] and preview['change']['diff'] and preview['lesson'] and preview['applicability']
    assert preview['scope']['project'] == 'demo' and preview['scope']['proposal_id'] == suggestion['proposal_id']
    assert (repo / 'AGENTS.md').read_bytes() == before
    frozen = native_document_history(state)
    for _ in range(2):
        light = documents.inspect_proposal(state, 'demo', suggestion['proposal_id'])
        assert light['preview'] is None and light['candidate_digest'] == preview['candidate_digest']
        assert documents.get_preview(state, 'demo', suggestion['proposal_id']) == preview
        observed = session_records.inspect_session(state, 'demo', first['id'])['turns'][0]['correction_suggestion']
        assert observed['preview'] is None and observed['candidate_digest'] == preview['candidate_digest']
        assert run_inspection.output(state, 'demo', first['id'])['result']['sha256'] == first['result_sha256']
        completed = documents.complete_native(state, 'demo', suggestion['proposal_id'], first['id'], remaining=lambda: 0)
        assert completed['preview'] is None and completed['candidate_digest'] == preview['candidate_digest']
    assert native_document_history(state) == frozen
    current = projects.bind(state, 'demo', 'reviewer', {'tool': 'codex', 'model': 'gpt-6.2-sol'}, revision)
    second_raw = 'Next correction: scope the rule to this project.\r\nDo not infer approval.\r\n'
    second = session_dispatch.continue_session(state, 'demo', first['id'], first['id'], second_raw,
                                  expected_revision=current['revision'], intent_id='correction-next', timeout=10)
    assert second['status'] == 'succeeded' and second['submitted']['prompt'] == second_raw, second
    second_suggestion = second['correction_suggestion']
    assert second_suggestion['can_apply'] is True and second_suggestion['proposal_id'] != suggestion['proposal_id']
    second_task = native_document_request(repo, 1)
    assert second_task['correction']['text'] == second_raw
    assert second_task['parent']['proposal_id'] == suggestion['proposal_id']
    assert second_task['parent']['outcome'] == 'ready' and second_task['parent']['observation_sha256']
    assert second_task['correction']['native']['parent_run_id'] == first['id']
    assert second_task['correction']['native']['run_id'] == second['id']
    assert second_task['correction']['native']['ordinal'] == 1
    assert second_task['correction']['native']['project_revision'] == second['project_revision'] == current['revision']
    assert runs.run_agent(state, 'demo', 'implementer', raw, timeout=10,
                          session_intent='correction-original', expected_revision=revision, codex_config=config)['id'] == first['id']
    assert session_dispatch.continue_session(state, 'demo', first['id'], first['id'], second_raw,
                                 expected_revision=current['revision'], intent_id='correction-next', timeout=10)['id'] == second['id']
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 2
    assert len(list((state.root / 'retrospectives/documents/demo').glob('*/record.json'))) == 2
    second_preview = documents.get_preview(state, 'demo', second_suggestion['proposal_id'])
    applied = documents.apply(state, 'demo', second_preview, **consent(second_preview))
    assert applied['status'] == 'applied'
    assert (repo / 'AGENTS.md').read_bytes() == second_preview['change']['after']['text'].encode('utf-8')
    assert (repo / 'AGENTS.md').stat().st_mode & 0o777 == 0o754
    assert (repo / 'guide.md').read_bytes() == b'# Ordinary project guide\nKeep this file intact.\n'
    assert Path(first['result']).read_bytes() == result_bytes
    assert documents.inspect_proposal(state, 'demo', second_suggestion['proposal_id'])['can_apply'] is False


@pytest.mark.parametrize('mode', ['null', 'absent', 'malformed', 'duplicate', 'foreign-digest', 'foreign-request', 'model-consent'])
def test_native_correction_optional_segments_never_create_consent_or_rewrite_result(native_correction_case, mode):
    from ergora.improvement import document_corrections as documents

    state, repo, config, runs, before = native_correction_case
    (repo / 'correction-response-mode').write_text(mode)
    result = runs.run_agent(state, 'demo', 'implementer', 'This correction is only a controlled parser input.', timeout=10,
                            session_intent='segment-' + mode, expected_revision=state.project('demo')['revision'], codex_config=config)
    assert result['status'] == 'succeeded' and result['execution_stopped'] is True, result
    suggestion = result['correction_suggestion']
    assert suggestion['preview'] is None and suggestion['can_apply'] is False
    if mode not in ('null', 'absent'):
        assert suggestion['available'] is False and suggestion['reason']
    assert Path(result['result']).read_bytes() == (repo / 'native-reply-1.txt').read_bytes()
    assert hashlib.sha256(Path(result['result']).read_bytes()).hexdigest() == result['result_sha256']
    assert (repo / 'AGENTS.md').read_bytes() == before
    if suggestion.get('proposal_id'):
        original = native_document_history(state)
        observed = documents.inspect_proposal(state, 'demo', suggestion['proposal_id'])
        assert observed['preview'] is None and observed['can_apply'] is False
        assert native_document_history(state) == original
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1


def test_native_correction_optout_preserves_revision_admission_and_starts_without_preparation(native_correction_case):
    from ergora.improvement import document_corrections as documents

    state, repo, config, runs, before = native_correction_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'Default suggestion.', timeout=10,
                           session_intent='before-optout', expected_revision=revision, codex_config=config)
    assert first['correction_suggestion']['can_apply'] is True
    frozen = native_document_history(state)
    updated = projects.set_correction_suggestions(state, 'demo', False, revision)
    assert updated['revision'] == revision + 1
    with pytest.raises(ValueError, match='revision'):
        session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'Do not bypass the old revision.',
                              expected_revision=revision, intent_id='old-after-optout', timeout=10)
    assert session_records.inspect_session(state, 'demo', first['id'])['can_continue'] is False
    second = runs.run_agent(state, 'demo', 'implementer', 'Ordinary development still works.', timeout=10,
                            session_intent='opted-out', expected_revision=updated['revision'], codex_config=config)
    assert second['status'] == 'succeeded' and second['correction_suggestion']['enabled'] is False, second
    assert second['correction_suggestion']['preview'] is None and second['correction_suggestion']['can_apply'] is False
    calls = [json.loads(line) for line in (repo / 'native-calls.jsonl').read_text().splitlines()]
    assert len(calls) == 2 and 'ERGORA_DOCUMENT_REQUEST\n' not in calls[1]['prompt']
    assert native_document_history(state) == frozen
    assert documents.inspect_proposal(state, 'demo', first['correction_suggestion']['proposal_id'])['can_apply'] is False
    assert (repo / 'AGENTS.md').read_bytes() == before


@pytest.mark.parametrize('unsupported', ['template', 'minimum', 'missing-target'])
def test_native_correction_unsupported_modes_preserve_original_native_contract(native_correction_case, unsupported):
    state, repo, config, runs, before = native_correction_case
    options = {}
    if unsupported == 'template':
        options['template'] = 'repository-governance'
    elif unsupported == 'minimum':
        projects.bind(state, 'demo', 'implementer', {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'low'},
                      state.project('demo')['revision'])
    else:
        (repo / 'AGENTS.md').unlink()
    result = runs.run_agent(state, 'demo', 'implementer', 'Ordinary authorized native work.', timeout=10,
                            session_intent='unsupported-' + unsupported, expected_revision=state.project('demo')['revision'],
                            codex_config=config, **options)
    assert result['status'] == 'succeeded' and result['execution_stopped'] is True, result
    suggestion = result['correction_suggestion']
    assert suggestion['enabled'] is True and suggestion['available'] is False and suggestion['reason']
    assert suggestion['preview'] is None and suggestion['can_apply'] is False
    calls = [json.loads(line) for line in (repo / 'native-calls.jsonl').read_text().splitlines()]
    assert len(calls) == 1 and 'ERGORA_DOCUMENT_REQUEST\n' not in calls[0]['prompt']
    raw = Path(result['result']).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == result['result_sha256']
    if unsupported == 'template':
        value = json.loads(raw)
        contract = native_resources.agent_contract('repository-governance')['agents']['implementer']
        assert value['summary'] == 'fixture-original' and set(value['artifacts']) == set(contract['artifacts'])
        assert '--output-schema' in calls[0]['argv']
    else:
        assert raw == b'fixture-original turn 1'
        assert '--output-schema' not in calls[0]['argv']
    if unsupported != 'missing-target':
        assert (repo / 'AGENTS.md').read_bytes() == before
    assert native_document_history(state) == {}


def test_native_correction_older_frozen_sessions_are_not_backfilled(native_correction_case, monkeypatch):
    state, repo, config, runs, before = native_correction_case
    policy = session_records._correction_policy
    monkeypatch.setattr(session_records, '_correction_policy', lambda project, binding, template: None)
    first = runs.run_agent(state, 'demo', 'implementer', 'Original session without a learning policy.', timeout=10,
                           session_intent='older-frozen', expected_revision=state.project('demo')['revision'], codex_config=config)
    assert first['status'] == 'succeeded', first
    monkeypatch.setattr(session_records, '_correction_policy', policy)
    second = session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'No historical learning backfill.',
                                  expected_revision=state.project('demo')['revision'], intent_id='older-next', timeout=10)
    assert second['status'] == 'succeeded', second
    assert first.get('correction_suggestion') is None and second.get('correction_suggestion') is None
    calls = [json.loads(line) for line in (repo / 'native-calls.jsonl').read_text().splitlines()]
    assert len(calls) == 2 and all('ERGORA_DOCUMENT_REQUEST\n' not in call['prompt'] for call in calls)
    assert native_document_history(state) == {} and (repo / 'AGENTS.md').read_bytes() == before


def test_native_correction_preference_drift_suppresses_original_inflight_preview(native_correction_case):
    from concurrent.futures import ThreadPoolExecutor

    state, repo, config, runs, before = native_correction_case
    revision = state.project('demo')['revision']
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(runs.run_agent, state, 'demo', 'implementer', 'PAUSE this original correction.', 10,
                             session_intent='inflight-optout', expected_revision=revision, codex_config=config)
        limit = time.monotonic() + 10
        while not (repo / 'native-calls.jsonl').exists() and not future.done() and time.monotonic() < limit:
            time.sleep(.01)
        assert (repo / 'native-calls.jsonl').exists() and not future.done()
        projects.set_correction_suggestions(State(state.root), 'demo', False, revision)
        result = future.result(timeout=15)
    assert result['status'] == 'succeeded' and result['execution_stopped'] is True, result
    suggestion = result['correction_suggestion']
    assert suggestion['preview'] is None and suggestion['can_apply'] is False and suggestion['reason']
    assert (repo / 'AGENTS.md').read_bytes() == before
    assert Path(result['result']).read_bytes() == (repo / 'native-reply-1.txt').read_bytes()
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1


@pytest.mark.parametrize('allowances', [[0], [1, 0]])
def test_native_correction_completion_uses_original_remaining_allowance_without_late_retry(native_correction_case, monkeypatch, allowances):
    from ergora.improvement import document_corrections as documents

    state, repo, config, runs, before = native_correction_case
    original_popen = subprocess.Popen
    worker = '''from ergora.agents.sessions import session_worker
from ergora.improvement import document_corrections as documents
original = documents.complete_native
allowances = iter(__ALLOWANCES__)
def remaining():
    return next(allowances, 0)
def bounded(*args, **kwargs):
    kwargs['remaining'] = remaining
    return original(*args, **kwargs)
documents.complete_native = bounded
session_worker.session_main()
'''.replace('__ALLOWANCES__', repr(allowances))
    def inject(argv, *args, **kwargs):
        if len(argv) > 2 and argv[1] == '-c' and 'session_main' in argv[2]:
            argv = [*argv[:2], worker, *argv[3:]]
        return original_popen(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'Popen', inject)
    result = runs.run_agent(state, 'demo', 'implementer', 'Finish ordinary work before learning allowance expires.', timeout=10,
                            session_intent='remaining-' + str(len(allowances)), expected_revision=state.project('demo')['revision'], codex_config=config)
    assert result['status'] == 'succeeded' and result['execution_stopped'] is True, result
    suggestion = result['correction_suggestion']
    assert suggestion['preview'] is None and suggestion['can_apply'] is False and suggestion['reason']
    frozen = native_document_history(state)
    if suggestion.get('proposal_id'):
        again = documents.complete_native(state, 'demo', suggestion['proposal_id'], result['id'], remaining=lambda: 10)
        assert again['preview'] is None and again['can_apply'] is False
        assert native_document_history(state) == frozen
    assert (repo / 'AGENTS.md').read_bytes() == before
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    assert Path(result['result']).read_bytes() == (repo / 'native-reply-1.txt').read_bytes()


def test_native_correction_missing_original_final_remains_unknown_and_cannot_apply(native_correction_case):
    from fixtures.document_corrections_support import consent

    from ergora.improvement import document_corrections as documents

    state, repo, config, runs, before = native_correction_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'Keep the original final as evidence.', timeout=10,
                           session_intent='missing-correction-final', expected_revision=revision, codex_config=config)
    preview = first['correction_suggestion']['preview']
    assert preview is not None and first['correction_suggestion']['can_apply'] is True
    final = state.root / 'runs' / (first['id'] + '.session-turn') / 'final'
    final.rename(final.with_name('saved-final'))
    observed = session_records.inspect_session(state, 'demo', first['id'])
    assert observed['status'] == 'unknown' and observed['can_continue'] is False
    assert observed['turns'][0]['correction_suggestion']['can_apply'] is False
    again = runs.run_agent(state, 'demo', 'implementer', 'Keep the original final as evidence.', timeout=10,
                           session_intent='missing-correction-final', expected_revision=revision, codex_config=config)
    assert again['status'] == 'unknown' and again['correction_suggestion']['can_apply'] is False
    with pytest.raises((OSError, ValueError)):
        documents.apply(state, 'demo', preview, **consent(preview))
    assert (repo / 'AGENTS.md').read_bytes() == before
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    assert len(list((state.root / 'retrospectives/documents/demo').glob('*/record.json'))) == 1


def test_native_correction_stopped_original_turn_never_publishes_actionable_learning(native_correction_case):

    state, repo, config, runs, before = native_correction_case
    result = runs.run_agent(state, 'demo', 'implementer', 'SLEEP this original correction until its original deadline.', 1,
                            session_intent='stopped-correction', expected_revision=state.project('demo')['revision'], codex_config=config)
    original = agent_sources.packet(agent_sources.turn_folder(state, result['id']) / 'final')
    # Caller notification can reach the original owner before its deadline poll.
    assert result['status'] == original['status'] in ('timed_out', 'cancelled'), result
    assert result['execution_stopped'] is original['execution_stopped'] is True
    suggestion = result['correction_suggestion']
    assert suggestion['preview'] is None and suggestion['can_apply'] is False and suggestion['reason']
    assert (repo / 'AGENTS.md').read_bytes() == before
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    escaped = int((repo / 'escape-pid').read_text())
    assert not Path('/proc', str(escaped)).exists()


def test_native_correction_light_observers_read_no_preview_body_or_git(native_correction_case, monkeypatch):
    from ergora.improvement import document_corrections as documents

    state, repo, config, runs, before = native_correction_case
    first = runs.run_agent(state, 'demo', 'implementer', 'One concrete first preview.', timeout=10,
                           session_intent='light-observation', expected_revision=state.project('demo')['revision'],
                           codex_config=config)
    suggestion = first['correction_suggestion']
    preview = suggestion['preview']
    assert preview and preview['change']['diff']
    slot = state.root / 'retrospectives/documents/demo' / suggestion['proposal_id']
    original_record = documents._record
    original_authority = documents._authority
    authority_reads = []

    def small_records_only(directory, *, confirm_durable=False):
        assert directory not in (slot, slot / 'candidate'), 'ordinary polling must not reload full request/preview'
        return original_record(directory, confirm_durable=confirm_durable)

    def live_authority(root):
        authority_reads.append(root)
        return original_authority(root)

    def no_generation(*args, **kwargs):
        pytest.fail('ordinary observation cannot generate, compute or fetch a full proposal')

    frozen = native_document_history(state)
    monkeypatch.setattr(documents, '_record', small_records_only)
    monkeypatch.setattr(documents, '_authority', live_authority)
    monkeypatch.setattr(documents, 'get_preview', no_generation)
    monkeypatch.setattr(documents, '_snapshot', no_generation)
    monkeypatch.setattr(documents, 'check_native', no_generation)
    monkeypatch.setattr(documents, '_publish', no_generation)
    for _ in range(3):
        light = documents.inspect_proposal(state, 'demo', suggestion['proposal_id'])
        assert light['preview'] is None and light['candidate_digest'] == preview['candidate_digest']
        turn = session_records.inspect_session(state, 'demo', first['id'])['turns'][0]
        assert turn['correction_suggestion']['preview'] is None
        assert turn['correction_suggestion']['candidate_digest'] == preview['candidate_digest']
    assert len(authority_reads) >= 6, 'live authority checks cannot be replaced by a cross-call cache'
    assert native_document_history(state) == frozen
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    assert (repo / 'AGENTS.md').read_bytes() == before


@pytest.mark.parametrize('failure', ['once', 'persistent', 'other'])
def test_native_correction_durable_sync_retries_only_same_open_fd(native_session_case, monkeypatch, failure):
    state, repo, config, runs = native_session_case
    marker = repo.parent / ('sync-' + failure + '.json')
    worker = '''import errno,json,os
from pathlib import Path
from ergora.agents.sessions import session_worker
original = os.fsync
seen = []
def controlled(descriptor):
    name = Path(os.readlink('/proc/self/fd/' + str(descriptor)))
    if name.name == 'result.txt' and name.parent.parent.name == 'runs' and not name.parent.name.endswith('.protocol'):
        details = os.fstat(descriptor)
        seen.append({'fd':descriptor,'device':details.st_dev,'inode':details.st_ino})
        Path(__MARKER__).write_text(json.dumps(seen))
        if __FAILURE__ == 'other':
            raise OSError(errno.EIO, 'controlled durable read error')
        if __FAILURE__ == 'persistent' or len(seen) == 1:
            raise InterruptedError(errno.EINTR, 'controlled interrupted sync')
    return original(descriptor)
os.fsync = controlled
session_worker.session_main()
'''.replace('__MARKER__', repr(str(marker))).replace('__FAILURE__', repr(failure))
    original_popen = subprocess.Popen

    def substitute(argv, *args, **kwargs):
        if len(argv) > 2 and argv[1] == '-c' and 'session_main' in argv[2]:
            argv = [*argv[:2], worker, *argv[3:]]
        return original_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', substitute)
    first = runs.run_agent(state, 'demo', 'implementer', 'Original native effect, no retry.', timeout=10,
                           session_intent='sync-' + failure, expected_revision=state.project('demo')['revision'],
                           codex_config=config)
    witnessed = json.loads(marker.read_text())
    assert len(witnessed) == (1 if failure == 'other' else 2)
    assert all(item == witnessed[0] for item in witnessed), 'only the same already-open object may be retried'
    assert first['execution_stopped'] is True
    if failure == 'once':
        assert first['status'] == 'succeeded', first
    else:
        assert first['status'] == 'unknown', first
        assert first['error'].startswith('Native artifacts lack durable confirmation:')
        assert session_records.inspect_session(state, 'demo', first['id'])['can_continue'] is False
    again = runs.run_agent(state, 'demo', 'implementer', 'Original native effect, no retry.', timeout=10,
                           session_intent='sync-' + failure, expected_revision=state.project('demo')['revision'],
                           codex_config=config)
    assert again['id'] == first['id'] and again['status'] == first['status']
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1

def test_native_correction_new_turn_surfaces_original_unknown_parent(native_correction_case, monkeypatch):
    from fixtures.document_corrections_support import consent

    from ergora.improvement import document_corrections as documents

    state, repo, config, runs, before = native_correction_case
    revision = state.project('demo')['revision']
    first = runs.run_agent(state, 'demo', 'implementer', 'First project correction.', timeout=10,
                           session_intent='parent-correction', expected_revision=revision, codex_config=config)
    parent = first['correction_suggestion']['preview']
    original_publish = documents._publish

    def interrupt_after_attempt(path, value):
        original_publish(path, value)
        if path.name == 'attempt':
            raise OSError('controlled parent interruption after original attempt')

    monkeypatch.setattr(documents, '_publish', interrupt_after_attempt)
    with pytest.raises(OSError, match='controlled parent interruption'):
        documents.apply(state, 'demo', parent, **consent(parent))
    monkeypatch.setattr(documents, '_publish', original_publish)
    assert documents.status(state, 'demo', parent)['status'] == 'unknown'
    assert (repo / 'AGENTS.md').read_bytes() == before
    second = session_dispatch.continue_session(state, 'demo', first['id'], first['id'], 'Explicit new correction after that original outcome.',
        expected_revision=revision, intent_id='new-parent-aware-correction', timeout=10)
    child = second['correction_suggestion']['preview']
    assert child['request']['parent']['proposal_id'] == parent['request']['proposal_id']
    assert child['request']['parent']['outcome'] == 'unknown'
    assert child['request']['parent']['observation_sha256']
    assert documents.apply(state, 'demo', child, **consent(child))['status'] == 'applied'
    assert documents.status(state, 'demo', parent)['status'] == 'unknown'
    assert (repo / 'AGENTS.md').read_bytes() == child['change']['after']['text'].encode('utf-8')
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 2

@pytest.mark.parametrize('fault', ['deadline-after-outcome', 'eligibility-publication-fails', 'crash-after-outcome'])
def test_native_correction_provisional_outcome_never_grants_eligibility(native_correction_case, monkeypatch, fault):
    from fixtures.document_corrections_support import consent

    from ergora.improvement import document_corrections as documents

    state, repo, config, runs, before = native_correction_case
    original_popen = subprocess.Popen
    worker = '''from ergora.agents.sessions import session_worker
from ergora.improvement import document_corrections as documents
original_publish = documents._publish
original_complete = documents.complete_native
ready_outcome = False
fault = __FAULT__
def publish(path, value):
    global ready_outcome
    if path.name == 'native-eligibility' and fault == 'eligibility-publication-fails':
        raise OSError('controlled final positive witness publication failure')
    if path.name == 'native-expired':
        raise OSError('negative expiry publication cannot be a safety barrier')
    original_publish(path, value)
    if path.name == 'native-outcome' and value['status'] == 'ready':
        ready_outcome = True
        if fault == 'crash-after-outcome':
            raise SystemExit(73)
def complete(*args, **kwargs):
    kwargs['remaining'] = lambda: 0 if ready_outcome and fault == 'deadline-after-outcome' else 10
    return original_complete(*args, **kwargs)
documents._publish = publish
documents.complete_native = complete
session_worker.session_main()
'''.replace('__FAULT__', repr(fault))

    def substitute(argv, *args, **kwargs):
        if len(argv) > 2 and argv[1] == '-c' and 'session_main' in argv[2]:
            argv = [*argv[:2], worker, *argv[3:]]
        return original_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', substitute)
    result = runs.run_agent(state, 'demo', 'implementer', 'One original native turn with finalization fault.', timeout=10,
        session_intent='terminal-' + fault, expected_revision=state.project('demo')['revision'], codex_config=config)
    assert result['status'] == 'succeeded' and result['execution_stopped'] is True
    suggestion = result['correction_suggestion']
    assert suggestion['status'] == 'unknown' and suggestion['preview'] is None and suggestion['can_apply'] is False
    slot = state.root / 'retrospectives/documents/demo' / suggestion['proposal_id']
    assert documents._record(slot / 'native-outcome')['status'] == 'ready', 'the old provisional state must be reached'
    assert not (slot / 'native-eligibility').exists()
    provisional = documents._record(slot / 'candidate')
    with pytest.raises((OSError, ValueError)):
        documents.get_preview(state, 'demo', suggestion['proposal_id'])
    with pytest.raises((OSError, ValueError)):
        documents.apply(state, 'demo', provisional, **consent(provisional))
    frozen = native_document_history(state)
    again = documents.complete_native(state, 'demo', suggestion['proposal_id'], result['id'], remaining=lambda: 10)
    assert again['status'] == 'unknown' and again['can_apply'] is False
    assert documents.inspect_proposal(state, 'demo', suggestion['proposal_id'])['can_apply'] is False
    assert native_document_history(state) == frozen
    assert (repo / 'AGENTS.md').read_bytes() == before
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    assert Path(result['result']).read_bytes() == (repo / 'native-reply-1.txt').read_bytes()


def test_native_correction_published_eligibility_requires_durable_confirmation(native_correction_case, monkeypatch):
    from fixtures.document_corrections_support import consent

    from ergora.improvement import document_corrections as documents

    state, repo, config, runs, before = native_correction_case
    original_popen = subprocess.Popen
    marker = repo / 'eligibility-sync-failure'
    worker = '''from pathlib import Path
from ergora.agents.sessions import session_worker
from ergora.evidence import agent_sources
from ergora.improvement import document_corrections as documents
original_sync = documents._sync_directory
original_chain = agent_sources.sync_directory_chain
def sync(directory):
    if (directory / 'native-eligibility').is_dir():
        Path(__MARKER__).write_text('positive witness published before parent sync failure')
        raise OSError('controlled post-rename eligibility sync failure')
    return original_sync(directory)
def chain(directory):
    if directory.name == 'native-eligibility':
        raise OSError('controlled persistent eligibility durable-confirmation failure')
    return original_chain(directory)
documents._sync_directory = sync
agent_sources.sync_directory_chain = chain
session_worker.session_main()
'''.replace('__MARKER__', repr(str(marker)))

    def substitute(argv, *args, **kwargs):
        if len(argv) > 2 and argv[1] == '-c' and 'session_main' in argv[2]:
            argv = [*argv[:2], worker, *argv[3:]]
        return original_popen(argv, *args, **kwargs)

    original_chain = agent_sources.sync_directory_chain
    observed = []

    def unavailable(directory):
        if directory.name == 'native-eligibility':
            observed.append(directory)
            raise OSError('controlled persistent eligibility durable-confirmation failure')
        return original_chain(directory)

    monkeypatch.setattr(subprocess, 'Popen', substitute)
    monkeypatch.setattr(agent_sources, 'sync_directory_chain', unavailable)
    result = runs.run_agent(state, 'demo', 'implementer', 'One native turn with interrupted eligibility sync.', timeout=10,
        session_intent='published-eligibility', expected_revision=state.project('demo')['revision'], codex_config=config)
    assert result['status'] == 'succeeded' and result['execution_stopped'] is True
    suggestion = result['correction_suggestion']
    assert suggestion['status'] == 'unknown' and suggestion['preview'] is None and suggestion['can_apply'] is False
    slot = state.root / 'retrospectives/documents/demo' / suggestion['proposal_id']
    positive = (slot / 'native-eligibility/record.json').read_bytes()
    assert marker.read_text() == 'positive witness published before parent sync failure'
    assert documents._record(slot / 'native-outcome')['status'] == 'ready'
    provisional = documents._record(slot / 'candidate')
    with pytest.raises(OSError, match='persistent eligibility'):
        documents.get_preview(state, 'demo', suggestion['proposal_id'])
    with pytest.raises(OSError, match='persistent eligibility'):
        documents.apply(state, 'demo', provisional, **consent(provisional))
    frozen = native_document_history(state)
    assert documents.complete_native(state, 'demo', suggestion['proposal_id'], result['id'],
        remaining=lambda: pytest.fail('Issued eligibility must not repeat final admission'))['can_apply'] is False
    assert observed and native_document_history(state) == frozen
    assert (repo / 'AGENTS.md').read_bytes() == before
    monkeypatch.setattr(agent_sources, 'sync_directory_chain', original_chain)
    recovered = documents.get_preview(state, 'demo', suggestion['proposal_id'])
    assert recovered == provisional
    assert documents.inspect_proposal(state, 'demo', suggestion['proposal_id'])['can_apply'] is True
    assert native_document_history(state) == frozen
    assert (slot / 'native-eligibility/record.json').read_bytes() == positive
    assert documents.apply(state, 'demo', recovered, **consent(recovered))['status'] == 'applied'
    assert (repo / 'AGENTS.md').read_bytes() == recovered['change']['after']['text'].encode('utf-8')
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1
    assert Path(result['result']).read_bytes() == (repo / 'native-reply-1.txt').read_bytes()


def test_native_correction_missing_final_eligibility_is_not_recreated(native_correction_case):
    from fixtures.document_corrections_support import consent

    from ergora.improvement import document_corrections as documents

    state, repo, config, runs, before = native_correction_case
    result = runs.run_agent(state, 'demo', 'implementer', 'Keep the original eligibility proof.', timeout=10,
        session_intent='lost-final-eligibility', expected_revision=state.project('demo')['revision'], codex_config=config)
    suggestion = result['correction_suggestion']
    preview = suggestion['preview']
    assert preview is not None and suggestion['can_apply'] is True
    slot = state.root / 'retrospectives/documents/demo' / suggestion['proposal_id']
    eligibility = slot / 'native-eligibility'
    eligibility.rename(eligibility.with_name('preserved-native-eligibility'))
    frozen = native_document_history(state)
    assert documents.inspect_proposal(state, 'demo', suggestion['proposal_id'])['status'] == 'unknown'
    with pytest.raises((OSError, ValueError)):
        documents.apply(state, 'demo', preview, **consent(preview))
    assert documents.complete_native(state, 'demo', suggestion['proposal_id'], result['id'], remaining=lambda: 10)['can_apply'] is False
    assert native_document_history(state) == frozen and not eligibility.exists()
    assert (repo / 'AGENTS.md').read_bytes() == before
    assert len((repo / 'native-calls.jsonl').read_text().splitlines()) == 1


@pytest.mark.skipif(sys.platform != 'linux', reason='Persistent native sessions require the Linux/WSL2 process owner')
@pytest.mark.parametrize('case', ['ack_only', 'matching_item', 'unicode_item', 'wrong_turn', 'duplicate_items'])
def test_active_fixed_check_reconciles_only_one_exact_original_item(tmp_path, case):
    import uuid
    from types import SimpleNamespace

    from ergora.agents.attempts import run_records
    from ergora.agents.checks import active_fixed_check as active

    def identity():
        return str(uuid.uuid4())
    state = SimpleNamespace(root=tmp_path)
    locator = {'operation_id': 'check-original', 'job_sha256': 'a' * 64,
               'request_file_sha256': 'b' * 64, 'candidate_sha': 'c' * 40}
    document = {'id': 'original-run', 'project': 'demo', 'role': 'reviewer',
                'session': {'id': 'original-run'}, 'request_sha256': 'd' * 64}
    request = {'submitted': {'active_fixed_check': locator}}
    folder = agent_sources.turn_folder(state, document['id'])
    home = agent_sources.session_folder(state, document['id']) / 'native-home'
    home.mkdir(parents=True)
    path = home / 'rollout.jsonl'
    owner = {'thread_id': identity(), 'turn_id': identity(), 'rollout': path.name,
             'request_sha256': document['request_sha256']}
    client_id, text = identity(), 'Original fixed-check notice'
    if case == 'unicode_item':
        text += ' with separators \u2028between\u2029sentences\u0085in one record'
    frame = {'id': 5, 'method': 'turn/steer', 'params': {
        'threadId': owner['thread_id'], 'expectedTurnId': owner['turn_id'],
        'clientUserMessageId': client_id, 'input': [{'type': 'text', 'text': text}],
    }}
    intent = {'owner': owner, 'frame': frame}
    frame_sha = agent_sources.sha(frame)

    def save(destination, value):
        run_records._publish_session_packet(destination, {'record.json': agent_sources.encode(value)})

    save(folder / 'active-owner', owner)
    save(folder / 'active-intent', intent)
    save(active._scope(state, document, locator),
         {'run_id': document['id'], 'intent_sha256': agent_sources.sha(intent), 'frame_sha256': frame_sha})
    save(folder / 'active-ack', {'frame_sha256': frame_sha, 'response': {'id': 5, 'result': {'turnId': owner['turn_id']}}})
    session = {'type': 'session_meta', 'payload': {'id': owner['thread_id']}}
    item = {'type': 'UserMessage', 'id': identity(), 'client_id': client_id,
            'content': [{'type': 'text', 'text': text}]}
    event = {'type': 'event_msg', 'payload': {'type': 'item_completed', 'thread_id': owner['thread_id'],
            'turn_id': identity() if case == 'wrong_turn' else owner['turn_id'], 'item': item}}
    entries = [session]
    if case != 'ack_only':
        entries.append(event)
    if case == 'duplicate_items':
        entries.append({**event, 'payload': {**event['payload'], 'item': {**item, 'id': identity()}}})
    path.write_bytes(b'\n'.join(json.dumps(entry, ensure_ascii=False).encode("utf-8") for entry in entries) + b'\n')

    observed = active.receipt(state, document, request, folder)
    assert observed['rpc_acknowledged'] is True
    delivered = case in ('matching_item', 'unicode_item')
    assert observed['status'] == ('delivered' if delivered else 'unresolved')
    assert observed.get('native_item_id') == (item['id'] if delivered else None)
    assert observed['payload_sha256'] == hashlib.sha256(text.encode()).hexdigest()

    different_session = {**document, 'id': 'second-run'}
    blocked = active.receipt(state, different_session, request, agent_sources.turn_folder(state, 'second-run'))
    assert blocked == {'status': 'blocked', 'source': locator, 'reason': 'original_notice_attempt_exists'}


@pytest.mark.skipif(sys.platform != 'linux', reason='Persistent native sessions require the Linux/WSL2 process owner')
def test_active_fixed_check_already_terminal_refuses_before_app_server_spawn(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ergora.agents.attempts import run_records
    from ergora.agents.checks import active_fixed_check as active

    state = SimpleNamespace(root=tmp_path)
    locator = {'operation_id': 'check-original', 'job_sha256': 'a' * 64,
               'request_file_sha256': 'b' * 64, 'candidate_sha': 'c' * 40}
    document = {'id': 'original-run', 'project': 'demo', 'role': 'reviewer', 'request_sha256': 'd' * 64}
    request = {'submitted': {'active_fixed_check': locator}, 'prompt': 'One finite authorized turn'}
    context = {'native_home': str(tmp_path / 'home'), 'repo': str(tmp_path), 'inference': {
        'binding': {'tool': 'codex'}, 'version': 'codex-cli 0.172.0', 'sandbox': 'read-only',
        'executable': '/usr/bin/true', 'arguments': ['-c', 'model_provider="fixture"',
            '-c', 'model_providers.fixture.base_url="http://127.0.0.1:1/v1"',
            '-c', 'model_providers.fixture.wire_api="responses"',
            '-c', 'model_providers.fixture.requires_openai_auth=false'],
    }}
    terminal = {'status': 'succeeded', 'cleanup_confirmed': True}
    monkeypatch.setattr(active, '_observe', lambda *_: (terminal, 'f' * 64, {'status': 'succeeded'}))
    monkeypatch.setattr(active.processes, 'run', lambda *a, **kw: pytest.fail('App Server must stay unstarted'))
    result = active.run(state, document, request, context, {}, -1, 5,
                        should_stop=lambda: False, check_authority=lambda: {},
                        publish=run_records._publish_session_packet)
    turn = agent_sources.turn_folder(state, document['id'])
    assert agent_sources.packet(turn / 'active-source')['observation'] == terminal
    assert result == {'status': 'failed', 'error': 'Original fixed-check must be pending at App Server preflight'}
    assert not (turn / 'active-owner').exists() and not (turn / 'active-intent').exists()
    assert not active._scope(state, document, locator).exists()


def test_codex_restricted_options_preserve_transport_and_context_window_while_stripping_unsafe_keys(tmp_path):
    from ergora.agents.backend_adapters import registry as agent_backends

    config_file = tmp_path / 'codex.toml'
    config_file.write_text(
        'model = "test-model"\n'
        'model_provider = "custom_gw"\n'
        'model_reasoning_effort = "high"\n'
        'model_context_window = 262144\n'
        'approval_policy = "never"\n'
        'sandbox_mode = "danger-full-access"\n'
        '\n'
        '[model_providers.custom_gw]\n'
        'name = "Custom Gateway"\n'
        'base_url = "https://user:secret@gw.example.test:8443/v1?token=leak"\n'
        'env_key = "TEST_CUSTOM_GW_KEY"\n'
        'wire_api = "responses"\n'
        'supports_websockets = false\n'
        'requires_openai_auth = false\n'
        'unsafe_provider_flag = true\n',
        encoding='utf-8',
    )
    adapter = agent_backends.for_binding(
        {'tool': 'codex', 'model': 'test-model', 'reasoning_effort': 'max'},
        {'codex': {'config': config_file}},
    )
    assert isinstance(adapter, agent_backends.CodexBackend)
    opts = adapter._options('task-mcp')
    assert '--ignore-user-config' in opts
    assert 'model_context_window=262144' in opts
    assert 'model_providers.custom_gw.supports_websockets=false' in opts
    assert 'model_providers.custom_gw.wire_api="responses"' in opts
    assert 'model_reasoning_effort="max"' in opts
    assert not any('approval_policy' in token for token in opts)
    assert not any('sandbox_mode' in token for token in opts)
    assert not any('unsafe_provider_flag' in token for token in opts)


@pytest.mark.parametrize("mode", ["native", "text-only", "task-mcp"])
def test_selected_codex_profile_is_resolved_before_routing_and_command(tmp_path, mode):
    from ergora.agents.backend_adapters import registry

    path = tmp_path / "codex.toml"
    config = {"codex": {"config": path}}
    binding = {"tool": "codex"}
    request = registry.Invocation("reviewer", "Check", tmp_path, tmp_path, 60, None, mode=mode)
    path.write_text(
        'profile = "custom"\nmodel_provider = "openai"\nmodel = "root-default"\nmodel_reasoning_effort = "low"\n'
        '[profiles.unused]\nmodel_reasoning_effort = "persistent"\n'
        '[profiles.custom]\nmodel_provider = "gateway"\nmodel = "gpt-6.3-astra"\nmodel_reasoning_effort = "high"\n'
        '[model_providers.gateway]\nname = "Gateway"\nbase_url = "https://example.invalid/v1"\n'
        '[model_providers.unused]\nbase_url = "https://unused.invalid/v1"\nenv_key = "unused-invalid-name"\n'
    )
    backend = registry.for_binding(binding, config)
    routing = backend.inference_routing(mode)
    assert routing is not None
    assert routing["effective_model"] == "gpt-6.3-astra" and routing["effective_reasoning_effort"] == "high"
    if mode != "native":
        assert routing["model_provider"] == "gateway" and not routing["provider_table_missing"]
    argv, _ = backend.command(request)
    assert {'model="gpt-6.3-astra"', 'model_provider="gateway"', 'model_reasoning_effort="high"'} <= set(argv)
    assert not any(word in arg for arg in argv for word in ("profile", "persistent", "root-default", "unused"))
    path.write_text(path.read_text().replace('"high"', '"persistent"'))
    for call in (lambda: backend.check_mode(mode), lambda: backend.inference_routing(mode), lambda: backend.command(request)):
        with pytest.raises(ValueError, match="persistent"):
            call()
    override = registry.for_binding({**binding, "reasoning_effort": "high"}, config)
    argv, _ = override.command(request)
    assert 'model_reasoning_effort="high"' in argv and "persistent" not in str(argv)
    path.write_text('profile = "missing"\n')
    with pytest.raises(ValueError, match="profile"):
        backend.check_mode(mode)


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_native_codex_profile_uses_only_selected_inference_settings(tmp_path, monkeypatch, bound, explicit):
    from ergora.agents.backend_adapters import registry

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    path.write_text(
        'profile = "custom"\nmodel_provider = "openai"\nmodel = "root-model"\nmodel_reasoning_effort = "low"\n'
        '[profiles.custom]\nmodel_provider = "gateway"\nmodel = "review-model"\nmodel_reasoning_effort = "high"\n'
        '[model_providers.gateway]\nname = "Gateway"\nbase_url = "https://example.invalid/v1"\nenv_key = "GATEWAY_KEY"\n'
        '[model_providers.unused]\nbase_url = "https://unused.invalid/?token=private"\n'
        '[mcp_servers.other]\ncommand = "unused-tool"\n'
    )
    binding = {"tool": "codex"}
    if bound:
        binding.update(model="bound-model", reasoning_effort="medium")
    adapter = registry.for_binding(binding, {"codex": {"config": path}} if explicit else None)
    request = registry.Invocation("reviewer", "Check", tmp_path, tmp_path, 60, None, mode="native")
    argv, _ = adapter.command(request)
    assert "--ignore-user-config" in argv and ("--ignore-rules" in argv) == explicit
    assert {'model_provider="gateway"', 'model_providers.gateway.env_key="GATEWAY_KEY"'} <= set(argv)
    assert ('model="bound-model"' if bound else 'model="review-model"') in argv
    assert ('model_reasoning_effort="medium"' if bound else 'model_reasoning_effort="high"') in argv
    assert not any(key in str(argv) for key in ("profile", "unused", "private", "root-model"))
    path.write_text(path.read_text().replace("https://example.invalid/v1", "https://example.invalid/?token=private"))
    with pytest.raises(ValueError, match="provider URL"):
        adapter.check_mode("native")
    path.write_text('profile = "custom"\n[profiles.custom]\nmodel_provider = "missing"\n')
    with pytest.raises(ValueError, match="model_providers"):
        adapter.command(request)


@pytest.mark.parametrize("mode", ["text-only", "task-mcp"])
def test_restricted_codex_admission_ignores_native_persistent_default(tmp_path, monkeypatch, mode):
    from ergora.agents.backend_adapters import registry

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('profile = "custom"\n[profiles.custom]\nmodel_reasoning_effort = "persistent"\n')
    adapter = registry.for_binding({"tool": "codex"})
    assert registry.scoped_mode(mode, adapter=adapter, path="root/review", required=False,
                                check_available=lambda: None) == (mode, None)
    routing = adapter.inference_routing(mode)
    assert routing is not None and routing["effective_reasoning_effort"] is None
    argv, _ = adapter.command(registry.Invocation("reviewer", "Check", tmp_path, tmp_path, 60, None, mode=mode))
    assert "--ignore-user-config" in argv and "persistent" not in str(argv)
    with pytest.raises(ValueError, match="persistent"):
        adapter.check_mode("native")
    (tmp_path / "config.toml").write_text('profile = "missing"\n')
    routing = adapter.inference_routing(mode)
    assert routing is not None and routing["ambient_model_provider"] is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinked home mount")
@pytest.mark.parametrize("use_codex_home", [False, True])
def test_codex_allows_symlinked_home_mount_but_pins_dotfiles(tmp_path, monkeypatch, use_codex_home):
    from ergora.agents.backend_adapters import registry

    mount = tmp_path / "home"
    storage = tmp_path / "mounted"
    storage.mkdir()
    mount.symlink_to(storage, target_is_directory=True)
    home = mount / "user"
    base = home / ("codex" if use_codex_home else ".codex")
    base.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    if use_codex_home:
        monkeypatch.setenv("CODEX_HOME", str(base))
    else:
        monkeypatch.delenv("CODEX_HOME", raising=False)
    path = base / "config.toml"
    path.write_text('profile = "work"\n[profiles.work]\nmodel = "gpt-6.3-astra"\nmodel_reasoning_effort = "high"\n')
    binding = {"tool": "codex"}
    assert registry.effective_leaf_binding(binding, None, "native") == {
        **binding, "model": "gpt-6.3-astra", "reasoning_effort": "high",
    }
    target = path.rename(home / "other.toml")
    path.symlink_to(target)
    with pytest.raises(ValueError, match="Cannot verify native"):
        registry.effective_leaf_binding(binding, None, "native")
    path.unlink()
    target.rename(path)
    actual = base.rename(home / "other")
    base.symlink_to(actual, target_is_directory=True)
    with pytest.raises(ValueError, match="Cannot verify native"):
        registry.effective_leaf_binding(binding, None, "native")


def test_codex_composition_policy_inference_routing_exposes_default_vs_explicit_without_leaking_secrets(
    tmp_path, monkeypatch
):
    from ergora.agents.backend_adapters import registry as agent_backends

    ambient_dir = tmp_path / 'ambient-codex'
    ambient_dir.mkdir()
    (ambient_dir / 'config.toml').write_text(
        'model_provider = "corp_proxy"\n'
        '[model_providers.corp_proxy]\n'
        'base_url = "https://proxy.example.test/v1"\n'
        'env_key = "CORP_PROXY_KEY"\n',
        encoding='utf-8',
    )
    monkeypatch.setenv('CODEX_HOME', str(ambient_dir))
    monkeypatch.delenv('TEST_CUSTOM_GW_KEY', raising=False)
    monkeypatch.delenv('TEST_CUSTOM_HDR_KEY', raising=False)

    # Without --codex-config: detects ambient provider without loading it into options or mutating canonical policy keys.
    default_adapter = agent_backends.for_binding({'tool': 'codex', 'model': 'test-model', 'reasoning_effort': 'max'})
    assert isinstance(default_adapter, agent_backends.CodexBackend)
    default_policy = default_adapter.composition_policy('text-only')
    assert 'inference_routing' not in default_policy
    default_routing = default_adapter.inference_routing('text-only')
    assert default_routing is not None
    assert default_routing['source'] == 'default-ignore-user-config'
    assert default_routing['user_config_ignored'] is True
    assert default_routing['config_path'] is None
    assert default_routing['model_provider'] is None
    assert default_routing['ambient_user_config_detected'] is True
    assert default_routing['ambient_model_provider'] == 'corp_proxy'
    assert default_routing['ambient_custom_provider_ignored'] is True
    assert 'corp_proxy' in default_routing['warning']
    assert '--codex-config' in default_routing['remediation']
    assert not any('corp_proxy' in token for token in default_adapter._options('text-only'))
    assert default_adapter.inference_routing('native') is None
    with pytest.raises(ValueError, match='does not support'):
        default_adapter.inference_routing('unsupported-mode')

    builtin_dir = tmp_path / 'ambient-builtin'
    builtin_dir.mkdir()
    monkeypatch.setenv('CODEX_HOME', str(builtin_dir))
    for provider in ('openai', 'oss'):
        (builtin_dir / 'config.toml').write_text(f'model_provider = "{provider}"\n', encoding='utf-8')
        builtin_routing = default_adapter.inference_routing('text-only')
        assert builtin_routing is not None
        assert builtin_routing['ambient_model_provider'] == provider
        assert builtin_routing['ambient_custom_provider_ignored'] is False

    # Symlinked ambient config file and symlinked CODEX_HOME directory are both ignored without dereferencing.
    sym_dir = tmp_path / 'sym-codex'
    sym_dir.mkdir()
    (sym_dir / 'config.toml').symlink_to(ambient_dir / 'config.toml')
    monkeypatch.setenv('CODEX_HOME', str(sym_dir))
    sym_routing = default_adapter.inference_routing('text-only')
    assert sym_routing is not None
    assert sym_routing['ambient_user_config_detected'] is False
    assert sym_routing['ambient_model_provider'] is None
    assert sym_routing['ambient_custom_provider_ignored'] is False

    sym_parent = tmp_path / 'sym-codex-dir'
    sym_parent.symlink_to(ambient_dir, target_is_directory=True)
    monkeypatch.setenv('CODEX_HOME', str(sym_parent))
    sym_parent_routing = default_adapter.inference_routing('text-only')
    assert sym_parent_routing is not None
    assert sym_parent_routing['ambient_user_config_detected'] is False
    assert sym_parent_routing['ambient_model_provider'] is None

    # Missing HOME (RuntimeError from Path.home()) or unexpandable CODEX_HOME degrades safely.
    monkeypatch.delenv('CODEX_HOME', raising=False)
    monkeypatch.delenv('HOME', raising=False)
    with monkeypatch.context() as no_home_ctx:
        no_home_ctx.setattr(
            Path,
            'home',
            classmethod(lambda cls: (_ for _ in ()).throw(RuntimeError('Could not determine home directory.'))),
        )
        no_home_routing = default_adapter.inference_routing('text-only')
    assert no_home_routing is not None
    assert no_home_routing['ambient_user_config_detected'] is False
    monkeypatch.setenv('CODEX_HOME', '~nonexistent_ergora_user_99999')
    bad_tilde_routing = default_adapter.inference_routing('text-only')
    assert bad_tilde_routing is not None
    assert bad_tilde_routing['ambient_user_config_detected'] is False

    # Explicit --codex-config: single-parse, tilde expansion, sanitized metadata, env_key + env_http_headers checks.
    fake_home = tmp_path / 'fake-home'
    fake_home.mkdir()
    monkeypatch.setenv('HOME', str(fake_home))
    monkeypatch.setenv('USERPROFILE', str(fake_home))
    monkeypatch.setenv('CODEX_HOME', str(ambient_dir))
    explicit_cfg = fake_home / 'explicit.toml'
    explicit_cfg.write_text(
        'model_provider = "custom_gw"\n'
        'model_context_window = 131072\n'
        '[model_providers.custom_gw]\n'
        'base_url = "https://alice:topsecret@gw.example.test:8443/v1;api_key=semileak?api_key=leak#frag"\n'
        'env_key = "TEST_CUSTOM_GW_KEY"\n'
        'wire_api = "responses"\n'
        'supports_websockets = false\n'
        '[model_providers.custom_gw.env_http_headers]\n'
        'X-Gateway-Auth = "TEST_CUSTOM_HDR_KEY"\n',
        encoding='utf-8',
    )
    explicit_adapter = agent_backends.for_binding(
        {'tool': 'codex', 'model': 'test-model', 'reasoning_effort': 'high'},
        {'codex': {'config': '~/explicit.toml'}},
    )
    assert isinstance(explicit_adapter, agent_backends.CodexBackend)
    parse_calls = 0
    original_parsed = explicit_adapter._parsed_config

    def counting_parsed():
        nonlocal parse_calls
        parse_calls += 1
        return original_parsed()

    monkeypatch.setattr(explicit_adapter, '_parsed_config', counting_parsed)
    unset_routing = explicit_adapter.inference_routing('task-mcp')
    assert parse_calls == 1
    assert unset_routing is not None
    assert unset_routing['source'] == 'explicit-codex-config'
    assert unset_routing['config_path'] == str(explicit_cfg)
    assert unset_routing['model_provider'] == 'custom_gw'
    assert unset_routing['ambient_custom_provider_ignored'] is False
    assert unset_routing['provider_base_url'] == 'https://gw.example.test:8443/v1'
    assert unset_routing['supports_websockets'] is False
    assert unset_routing['model_context_window'] == 131072
    assert unset_routing['env_key'] == 'TEST_CUSTOM_GW_KEY'
    assert unset_routing['env_key_configured'] is False
    assert unset_routing['env_http_headers_configured'] == {'TEST_CUSTOM_HDR_KEY': False}
    assert 'TEST_CUSTOM_GW_KEY' in unset_routing['warning']
    assert 'TEST_CUSTOM_HDR_KEY' in unset_routing['warning']
    assert 'topsecret' not in json.dumps(unset_routing)
    assert 'semileak' not in json.dumps(unset_routing)
    assert 'leak' not in json.dumps(unset_routing)

    monkeypatch.setenv('TEST_CUSTOM_GW_KEY', 'super-secret-token-value')
    monkeypatch.setenv('TEST_CUSTOM_HDR_KEY', 'super-secret-header-value')
    set_routing = explicit_adapter.inference_routing('task-mcp')
    assert set_routing is not None
    assert set_routing['env_key_configured'] is True
    assert set_routing['env_http_headers_configured'] == {'TEST_CUSTOM_HDR_KEY': True}
    assert set_routing['warning'] is None
    assert set_routing['remediation'] is None
    assert 'super-secret-token-value' not in json.dumps(set_routing)
    assert 'super-secret-header-value' not in json.dumps(set_routing)

    # Non-built-in provider missing its table warns; built-in provider without table does not.
    missing_table_cfg = tmp_path / 'missing-table.toml'
    missing_table_cfg.write_text('model_provider = "missing_gw"\n', encoding='utf-8')
    missing_table_routing = agent_backends.for_binding(
        {'tool': 'codex'}, {'codex': {'config': missing_table_cfg}}
    ).inference_routing('text-only')
    assert missing_table_routing is not None
    assert 'model_providers.missing_gw' in missing_table_routing['warning']

    builtin_cfg = tmp_path / 'builtin.toml'
    builtin_cfg.write_text('model_provider = "openai"\n', encoding='utf-8')
    builtin_routing = agent_backends.for_binding(
        {'tool': 'codex'}, {'codex': {'config': builtin_cfg}}
    ).inference_routing('text-only')
    assert builtin_routing is not None and builtin_routing['warning'] is None

    # Non-HTTP(S) scheme and malformed URL port both sanitize safely to None.
    for raw_url in ('https://gw.example.test:notaport/v1', 'file:///etc/passwd', 'ftp://gw.example.test/v1'):
        bad_url_cfg = tmp_path / 'bad-url.toml'
        bad_url_cfg.write_text(
            f'model_provider = "bad"\n[model_providers.bad]\nbase_url = "{raw_url}"\n',
            encoding='utf-8',
        )
        bad_url_routing = agent_backends.for_binding(
            {'tool': 'codex'}, {'codex': {'config': bad_url_cfg}}
        ).inference_routing('text-only')
        assert bad_url_routing is not None and bad_url_routing['provider_base_url'] is None


@pytest.mark.parametrize(
    ('toml_body', 'expected_error'),
    [
        ('model_context_window = true\n', 'positive integer'),
        ('model_context_window = 0\n', 'positive integer'),
        ('model_context_window = -64\n', 'positive integer'),
        ('model_context_window = "262144"\n', 'positive integer'),
        ('[model_context_window]\nnested = 1\n', 'positive integer'),
        ('[model_providers.gw]\nsupports_websockets = "false"\n', 'boolean'),
        ('[model_providers.gw]\nsupports_websockets = 0\n', 'boolean'),
        ('[model_providers.gw]\nrequires_openai_auth = "false"\n', 'boolean'),
        ('[model]\nnested = 1\n', 'must be a string'),
        ('model = 123\n', 'must be a string'),
        ('model = 2026-11-09\n', 'JSON-compatible'),
        ('model = nan\n', 'JSON-compatible'),
        ('[model_providers.gw]\nenv_key = "sk-live-secret-token"\n', 'environment variable names'),
        ('[model_providers.gw.env_http_headers]\nAuthorization = "sk-live-header-secret"\n', 'environment variable names'),
    ],
)
def test_codex_restricted_config_rejects_invalid_types_and_literal_credentials(tmp_path, toml_body, expected_error):
    from ergora.agents.backend_adapters import registry as agent_backends

    cfg = tmp_path / 'invalid.toml'
    cfg.write_text(toml_body, encoding='utf-8')
    adapter = agent_backends.for_binding({'tool': 'codex'}, {'codex': {'config': cfg}})
    with pytest.raises(ValueError, match=expected_error) as exc_info:
        adapter.inference_routing('task-mcp')
    assert 'sk-live-' not in str(exc_info.value)


def test_codex_invalid_tilde_config_path_raises_value_error(monkeypatch):
    from ergora.agents.backend_adapters import registry as agent_backends

    def fail_home_expansion(path: Path) -> Path:
        raise RuntimeError(f'Could not expand home directory in {path}')

    adapter = agent_backends.for_binding(
        {'tool': 'codex'}, {'codex': {'config': '~nonexistent_ergora_user_99999/codex.toml'}}
    )
    monkeypatch.setattr(Path, 'expanduser', fail_home_expansion)
    with pytest.raises(ValueError, match='Invalid Codex configuration path') as error:
        adapter.inference_routing('text-only')
    assert isinstance(error.value.__cause__, RuntimeError)


@pytest.mark.skipif(sys.platform != 'linux', reason='Persistent native sessions require Linux/WSL2')
def test_codex_session_configuration_admits_context_window_and_supports_websockets(tmp_path):
    from ergora.agents.backend_adapters import registry as agent_backends
    from ergora.agents.checks import active_fixed_check

    fake_bin = tmp_path / 'fake-codex'
    fake_bin.write_text('#!/bin/sh\necho "codex-cli 0.177.3"\n', encoding='utf-8')
    fake_bin.chmod(0o755)
    cfg = tmp_path / 'session-codex.toml'
    cfg.write_text(
        'model = "test-model"\n'
        'model_provider = "gw"\n'
        'model_reasoning_effort = "high"\n'
        'model_context_window = 262144\n'
        '[model_providers.gw]\n'
        'base_url = "https://gw.example.test/v1"\n'
        'env_key = "TEST_SESSION_GW_KEY"\n'
        'requires_openai_auth = false\n'
        'wire_api = "responses"\n'
        'supports_websockets = false\n',
        encoding='utf-8',
    )
    adapter = agent_backends.for_binding(
        {'tool': 'codex'}, {'codex': {'config': cfg, 'executable': str(fake_bin)}}
    )
    assert isinstance(adapter, agent_backends.CodexBackend)
    frozen = adapter.session_configuration(tmp_path)
    assert 'model_context_window=262144' in frozen['arguments']
    assert 'model_providers.gw.supports_websockets=false' in frozen['arguments']
    assert 'app-server' in active_fixed_check.command(frozen)
    for invalid in ({"version": "codex-cli unexpected"}, {"sandbox": "workspace-write"}, {"arguments": []}):
        with pytest.raises(ValueError):
            active_fixed_check.command({**frozen, **invalid})

    bad_cfg = tmp_path / 'bad-session-codex.toml'
    bad_cfg.write_text('model = "test-model"\nmodel_reasoning_effort = "high"\nmodel_context_window = true\n', encoding='utf-8')
    bad_adapter = agent_backends.for_binding(
        {'tool': 'codex'}, {'codex': {'config': bad_cfg, 'executable': str(fake_bin)}}
    )
    assert isinstance(bad_adapter, agent_backends.CodexBackend)
    with pytest.raises(ValueError, match='positive integer'):
        bad_adapter.session_configuration(tmp_path)


def _import_skill_attachment_workflow(
    state: State,
    stage: Path,
    *,
    workflow_id: str,
    with_attachments: bool,
    inline_template: bool = False,
    workflow_shadow_kind: Literal["context", "skill"] | None = None,
) -> dict:
    import ergora.definitions.agents as agent_definitions
    import ergora.definitions.workflows as workflow_definitions
    from ergora.storage.assets import digest_tree

    agent_dir = stage / f"{workflow_id}-agent"
    skill_dir = agent_dir / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "instructions.md").write_text("Review strictly.\n", encoding="utf-8")
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo skill.\n---\nFollow the checklist.\n",
        encoding="utf-8",
    )
    if with_attachments:
        (skill_dir / "references").mkdir(parents=True, exist_ok=True)
        (skill_dir / "assets").mkdir(parents=True, exist_ok=True)
        (skill_dir / "references" / "guide.md").write_text("Detailed guide.\n", encoding="utf-8")
        (skill_dir / "assets" / "template.md").write_text("Template.\n", encoding="utf-8")
    skill_digest, _ = digest_tree(skill_dir)
    agent_doc = {
        "schema_version": 1,
        "id": f"{workflow_id}-agent",
        "version": "1.0.0",
        "description": "Synthetic reviewer with optional skill attachments.",
        "roles": ["reviewer"],
        "specialties": ["review"],
        "backend": {"tool": "codex"},
        "resources": [
            {
                "id": "inst",
                "kind": "instructions",
                "path": "instructions.md",
                "sha256": hashlib.sha256((agent_dir / "instructions.md").read_bytes()).hexdigest(),
            },
            {
                "id": "demo-skill",
                "kind": "skill",
                "path": "skills/demo-skill",
                "digest": skill_digest,
            },
        ],
    }
    if inline_template:
        agent_doc["resources"].append({
            "id": "demo-template", "kind": "context", "path": "skills/demo-skill/assets/template.md",
            "sha256": hashlib.sha256((skill_dir / "assets" / "template.md").read_bytes()).hexdigest(),
        })
    (agent_dir / "agent.json").write_text(json.dumps(agent_doc, indent=2) + "\n", encoding="utf-8")
    imported_agent = agent_definitions.import_bundle(state, agent_dir)

    wf_dir = stage / workflow_id
    wf_dir.mkdir(parents=True, exist_ok=True)
    read_perms = {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}
    limits = {"depth": 8, "instances": 32, "concurrency": 2, "material_bytes": 262144}
    wf_doc = {
        "schema_version": 1,
        "id": workflow_id,
        "version": "1.0.0",
        "description": "Synthetic workflow for skill attachment checks.",
        "resources": [],
        "permissions": read_perms,
        "limits": limits,
        "inputs": ["task"],
        "outputs": {"result": {"node": "review", "output": "result"}},
        "nodes": [
            {
                "id": "review",
                "ref": {
                    "kind": "agent",
                    "id": imported_agent["definition"]["id"],
                    "version": imported_agent["definition"]["version"],
                    "digest": imported_agent["digest"],
                },
                "role": "reviewer",
                "depends_on": [],
                "inputs": {"task": {"input": "task"}},
                "permissions": read_perms,
            }
        ],
    }
    if workflow_shadow_kind is not None:
        shadow = wf_dir / "skills" / "demo-skill" / "references" / "guide.md"
        shadow.parent.mkdir(parents=True, exist_ok=True)
        shadow.write_text("Workflow-owned shadow guide with different digest.\n", encoding="utf-8")
        if workflow_shadow_kind == "skill":
            workflow_skill = wf_dir / "skills"
            (workflow_skill / "SKILL.md").write_text(
                "---\nname: skills\ndescription: Workflow skill.\n---\nReview the guide.\n",
                encoding="utf-8",
            )
            workflow_digest, _ = digest_tree(workflow_skill)
            wf_doc["resources"].append({
                "id": "workflow-skill", "kind": "skill", "path": "skills", "digest": workflow_digest,
            })
        else:
            wf_doc["resources"].append({
                "id": "wf-shadow-guide", "kind": "context", "path": "skills/demo-skill/references/guide.md",
                "sha256": hashlib.sha256(shadow.read_bytes()).hexdigest(),
            })
    (wf_dir / "workflow.json").write_text(json.dumps(wf_doc, indent=2) + "\n", encoding="utf-8")
    return workflow_definitions.import_bundle(state, wf_dir)


def test_uninlined_skill_attachments_and_remediation_matrix(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import ergora.agents.mcp.scope as mcp_scope
    import ergora.definitions.workflows as workflow_definitions

    state, _ = project(tmp_path)
    wf_with = _import_skill_attachment_workflow(state, tmp_path / "stage", workflow_id="wf-with-attach", with_attachments=True)
    _import_skill_attachment_workflow(state, tmp_path / "stage", workflow_id="wf-only-skill", with_attachments=False)
    grant = {
        "schema_version": 1,
        "permissions": wf_with["definition"]["permissions"],
        "limits": wf_with["definition"]["limits"],
    }
    preview_with = workflow_definitions.preview(state.root, "wf-with-attach", "1.0.0", grant)
    preview_only = workflow_definitions.preview(state.root, "wf-only-skill", "1.0.0", grant)
    leaf_with = next(item for item in preview_with["instances"] if item["kind"] == "agent")
    leaf_only = next(item for item in preview_only["instances"] if item["kind"] == "agent")

    # Cross-platform helper MUST NOT invoke Linux-only check_available() even on win32.
    monkeypatch.setattr(mcp_scope, "check_available", lambda: pytest.fail("must not call check_available"))
    monkeypatch.setattr(mcp_scope, "sys", SimpleNamespace(platform="win32"))
    assert mcp_scope.uninlined_skill_attachments(state.root, leaf_with) == [
        "skills/demo-skill/assets/template.md",
        "skills/demo-skill/references/guide.md",
    ]
    assert mcp_scope.uninlined_skill_attachments(state.root, leaf_only) == []

    # Backend x OS remediation matrix: never suggest task-mcp or readonly-tools where unsupported.
    for platform_name in ("win32", "darwin"):
        monkeypatch.setattr(mcp_scope, "sys", SimpleNamespace(platform=platform_name))
        for tool in ("codex", "claude-code", "deepseek-harness", "antigravity-cli"):
            non_linux_rem = mcp_scope.text_only_skill_attachment_remediation(tool)
            assert "task-mcp" not in non_linux_rem
            assert "readonly-tools" not in non_linux_rem
            assert "SKILL.md" in non_linux_rem
            assert "Linux/WSL2" in non_linux_rem
        for tool in ("deepseek-cli", "command", "mini-swe-agent"):
            non_linux_no_mcp = mcp_scope.text_only_skill_attachment_remediation(tool)
            assert "task-mcp" not in non_linux_no_mcp
            assert "readonly-tools" not in non_linux_no_mcp
            assert "SKILL.md" in non_linux_no_mcp
            assert "Linux/WSL2" in non_linux_no_mcp
            assert "attachment-capable backend" in non_linux_no_mcp
            assert f"{tool} does not expose fixed Skill attachments" in non_linux_no_mcp

    monkeypatch.setattr(mcp_scope, "sys", SimpleNamespace(platform="linux"))
    for tool in ("codex", "claude-code", "deepseek-harness", "antigravity-cli"):
        linux_mcp_rem = mcp_scope.text_only_skill_attachment_remediation(tool)
        assert "task-mcp" in linux_mcp_rem
        assert "readonly-tools" not in linux_mcp_rem
        assert "SKILL.md" in linux_mcp_rem

    for tool in ("deepseek-cli", "command", "mini-swe-agent"):
        linux_no_mcp_rem = mcp_scope.text_only_skill_attachment_remediation(tool)
        assert "task-mcp" not in linux_no_mcp_rem
        assert "readonly-tools" not in linux_no_mcp_rem
        assert "SKILL.md" in linux_no_mcp_rem

    # Malformed skill metadata MUST fail closed with ValueError (never raw KeyError/TypeError/AttributeError).
    agent_ref = leaf_with["ref"]
    for bad_leaf, expected_msg in (
        ({"resources": [{"kind": "skill"}]}, "valid sources list"),
        ({"resources": [{"kind": "skill", "sources": "not-a-list"}]}, "valid sources list"),
        ({"resources": [{"kind": "skill", "sources": []}]}, "valid sources list"),
        (
            {"resources": [{"kind": "skill", "path": "skills/demo-skill"}], "files": {"skills/demo-skill/SKILL.md": {}}},
            "valid sources list",
        ),
        ({"resources": [{"kind": "skill", "sources": ["not-a-dict"]}]}, "Invalid Skill attachment source entry"),
        (
            {"resources": [{"kind": "skill", "sources": [{"path": "skills/demo-skill"}]}]},
            "Invalid Skill attachment source metadata",
        ),
        (
            {"resources": [{"kind": "skill", "sources": [{"definition": agent_ref}]}]},
            "Invalid Skill attachment source metadata",
        ),
        (
            {"resources": [{"kind": "skill", "sources": [{"definition": "bad", "path": "skills/demo-skill"}]}]},
            "Invalid Skill attachment source metadata",
        ),
        (
            {"resources": [{"kind": "skill", "sources": [{"definition": agent_ref, "path": "skills/nonexistent"}]}]},
            "missing required SKILL.md",
        ),
    ):
        with pytest.raises(ValueError, match=expected_msg):
            mcp_scope.uninlined_skill_attachments(state.root, bad_leaf)

    # Tampering a stored bundle digest must fail closed instead of returning forged paths.
    target_guide = (
        state.root / "agent-definitions" / "objects" / agent_ref["digest"]
        / "skills" / "demo-skill" / "references" / "guide.md"
    )
    target_guide.write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Skill attachment definition identity changed"):
        mcp_scope.uninlined_skill_attachments(state.root, leaf_with)


@pytest.mark.usefixtures("supported_headless_preflight")
def test_check_input_text_only_skill_attachment_diagnostic_is_non_blocking_and_portable(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import ergora.agents.mcp.scope as mcp_scope
    import ergora.definitions.workflows as workflow_definitions

    state, _ = project(tmp_path)
    wf_with = _import_skill_attachment_workflow(state, tmp_path / "stage", workflow_id="wf-ci-attach", with_attachments=True)
    _import_skill_attachment_workflow(state, tmp_path / "stage", workflow_id="wf-ci-clean", with_attachments=False)
    grant = {
        "schema_version": 1,
        "permissions": wf_with["definition"]["permissions"],
        "limits": wf_with["definition"]["limits"],
    }
    prepared_with = workflow_definitions.prepare_input(
        state.root, "wf-ci-attach", "1.0.0", "root/review", grant, b"Check carefully.\n", tmp_path / "in-with", 65_536
    )
    prepared_only = workflow_definitions.prepare_input(
        state.root, "wf-ci-clean", "1.0.0", "root/review", grant, b"Check carefully.\n", tmp_path / "in-only", 65_536
    )

    # Clean skill without attachments keeps check_input schema 100% unchanged (no diagnostics key).
    clean_doc = run_admission.check_input(state, "demo", Path(prepared_only["path"]), mode="text-only")
    assert "diagnostics" not in clean_doc

    # Linux + codex text-only emits non-blocking warning with task-mcp + SKILL.md remediation.
    monkeypatch.setattr(mcp_scope, "sys", SimpleNamespace(platform="linux"))
    linux_codex = run_admission.check_input(state, "demo", Path(prepared_with["path"]), mode="text-only", backend="codex")
    diags = linux_codex.get("diagnostics")
    assert isinstance(diags, list) and len(diags) == 1
    diag = diags[0]
    assert diag["code"] == "text_only_unreadable_skill_attachments"
    assert diag["severity"] == "warning"
    assert diag["leaf"] == "root/review"
    assert diag["attachments"] == ["skills/demo-skill/assets/template.md", "skills/demo-skill/references/guide.md"]
    assert "root/review" in diag["message"] and "skills/demo-skill/references/guide.md" in diag["message"]
    assert "task-mcp" in diag["remediation"] and "readonly-tools" not in diag["remediation"]

    # Antigravity can deliver fixed attachments through its scoped server on Linux.
    linux_agy = run_admission.check_input(
        state, "demo", Path(prepared_with["path"]), mode="text-only",
        backend="antigravity-cli", allow_provider_switch=True, reason="test agy remediation",
    )
    agy_diag = linux_agy["diagnostics"][0]
    assert agy_diag["code"] == "text_only_unreadable_skill_attachments"
    assert "--mode task-mcp with antigravity-cli" in agy_diag["remediation"]
    assert "readonly-tools" not in agy_diag["remediation"]
    assert "SKILL.md" in agy_diag["remediation"]

    # task-mcp mode exposes fixed Skill attachments, so no text_only_unreadable_skill_attachments warning is emitted.
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    task_mcp_doc = run_admission.check_input(state, "demo", Path(prepared_with["path"]), mode="task-mcp", backend="codex")
    assert "diagnostics" not in task_mcp_doc

    # Windows (win32) + codex text-only succeeds without check_available() and never suggests task-mcp or readonly-tools.
    monkeypatch.setattr(mcp_scope, "check_available", lambda: pytest.fail("text-only must not call check_available"))
    monkeypatch.setattr(mcp_scope, "sys", SimpleNamespace(platform="win32"))
    win_codex = run_admission.check_input(state, "demo", Path(prepared_with["path"]), mode="text-only", backend="codex")
    win_diag = win_codex["diagnostics"][0]
    assert win_diag["code"] == "text_only_unreadable_skill_attachments"
    assert "task-mcp" not in win_diag["remediation"]
    assert "readonly-tools" not in win_diag["remediation"]
    assert "SKILL.md" in win_diag["remediation"]

    # check_input appends text-only diagnostics non-destructively when earlier admission diagnostics exist.
    existing = {"code": "prior_notice", "severity": "info", "message": "retained"}
    orig_bind_scope = run_delivery._bind_scope_grant

    def _inject_prior_diag(st, doc, requested, external_artifacts, repo_view):
        doc["diagnostics"] = [existing]
        return orig_bind_scope(st, doc, requested, external_artifacts, repo_view)

    monkeypatch.setattr(run_delivery, "_bind_scope_grant", _inject_prior_diag)
    preserved = run_admission.check_input(state, "demo", Path(prepared_with["path"]), mode="text-only", backend="codex")
    assert len(preserved["diagnostics"]) == 2
    assert preserved["diagnostics"][0] == existing
    assert preserved["diagnostics"][1]["code"] == "text_only_unreadable_skill_attachments"


def test_optimization_report_template_and_sibling_attachment_visibility(tmp_path):
    import ergora.agents.mcp.scope as mcp_scope
    import ergora.definitions.workflows as workflow_definitions

    state, _ = project(tmp_path)
    root = workflow_definitions.install_preset(state, "evidence-report")["root"]
    defn = workflow_definitions.get(state, root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": defn["permissions"], "limits": defn["limits"]}
    stage = tmp_path / "stage-skills"
    workflow_definitions.stage_leaf_skills(stage, {"root/author": ["ergora-optimization-report"]}, indexed_leaves=set())
    manifest = tmp_path / "manifest"
    workflow_definitions.prepare_manifest(state.root, root["id"], root["version"], grant, manifest, leaf_skill_root=stage)
    prepared = workflow_definitions.prepare_input_from_manifest(
        manifest, "root/author", b"Report.\n", tmp_path / "report-input", 131_072,
        inventory_root=tmp_path, manifest_digest=workflow_definitions.inspect_manifest(manifest)["digest"],
    )
    inspected = workflow_definitions.inspect_input(Path(prepared["path"]), material=True)
    attachment = "references/optimization-report-template.md"
    resources = inspected["request"]["attachment_inventory"]["files"]
    assert any(uri.endswith(attachment) for uri in resources)
    assert "# Optimization decision" not in inspected["prompt"]
    checked = run_admission.check_input(
        state, "demo", Path(prepared["path"]), mode="text-only",
        backend="codex", model="gpt-6.2-astra", effort="xhigh",
        allow_provider_switch=True, reason="Check optimization report template visibility",
    )
    assert "diagnostics" not in checked

    # Same-bundle context excludes template.md; workflow-owned same-named context does NOT mask agent's guide.md.
    wf = _import_skill_attachment_workflow(
        state, tmp_path / "stage", workflow_id="wf-dual-sibling",
        with_attachments=True, inline_template=True, workflow_shadow_kind="context",
    )
    grant = {"schema_version": 1, "permissions": wf["definition"]["permissions"], "limits": wf["definition"]["limits"]}
    prepared = workflow_definitions.prepare_input(
        state.root, "wf-dual-sibling", "1.0.0", "root/review", grant, b"Check.\n", tmp_path / "in-dual", 65_536,
    )
    checked = run_admission.check_input(state, "demo", Path(prepared["path"]), mode="text-only", backend="codex")
    diags = checked["diagnostics"]
    assert len(diags) == 1 and diags[0]["code"] == "text_only_unreadable_skill_attachments"
    assert diags[0]["attachments"] == ["skills/demo-skill/references/guide.md"]

    # Explicit "uri": None fails closed with ValueError.
    inspected = workflow_definitions.inspect_input(Path(prepared["path"]), material=True)
    leaf = next(i for i in inspected["composition"]["instances"] if i["path"] == "root/review")
    bad_leaf = {"resources": [{"kind": "skill", "sources": [{"definition": leaf["ref"], "path": "skills/demo-skill", "uri": None}]}]}
    with pytest.raises(ValueError, match="Invalid Skill attachment source metadata"):
        mcp_scope.uninlined_skill_attachments(Path(prepared["path"]) / "assets", bad_leaf)


def test_text_only_check_reports_both_uninlined_attachments_with_the_same_path(tmp_path):
    import ergora.definitions.workflows as workflows

    state, _ = project(tmp_path)
    workflow_id = "wf-skill-collision"
    wf = _import_skill_attachment_workflow(
        state, tmp_path / "stage", workflow_id=workflow_id,
        with_attachments=True, inline_template=True, workflow_shadow_kind="skill",
    )
    grant = {"schema_version": 1, "permissions": wf["definition"]["permissions"], "limits": wf["definition"]["limits"]}
    prepared = workflows.prepare_input(
        state.root, workflow_id, "1.0.0", "root/review", grant, b"Check.", tmp_path / "input", 65_536,
    )

    checked = run_admission.check_input(state, "demo", Path(prepared["path"]), mode="text-only")
    diagnostic, = checked["diagnostics"]
    shared_path = "skills/demo-skill/references/guide.md"
    assert diagnostic["code"] == "text_only_unreadable_skill_attachments"
    assert diagnostic["attachments"] == [
        f"definitions/agent/{workflow_id}-agent/1.0.0/{shared_path}",
        f"definitions/workflow/{workflow_id}/1.0.0/{shared_path}",
    ]
    assert "cannot read 2 uninlined Skill attachment(s)" in diagnostic["message"]


def test_linux_task_mcp_remediation_reflects_optional_dependency(tmp_path, monkeypatch):
    import importlib.util
    from types import SimpleNamespace

    import ergora.agents.mcp.scope as mcp_scope
    import ergora.definitions.workflows as workflow_definitions

    state, _ = project(tmp_path)
    wf = _import_skill_attachment_workflow(state, tmp_path / "stage", workflow_id="wf-mcp-dep", with_attachments=True)
    grant = {"schema_version": 1, "permissions": wf["definition"]["permissions"], "limits": wf["definition"]["limits"]}
    prepared = workflow_definitions.prepare_input(
        state.root, "wf-mcp-dep", "1.0.0", "root/review", grant, b"Check.\n", tmp_path / "in-dep", 65_536,
    )
    monkeypatch.setattr(mcp_scope, "sys", SimpleNamespace(platform="linux"))
    real_find_spec = importlib.util.find_spec

    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **kw: None if name == "mcp" else real_find_spec(name, *a, **kw))
    codex_missing = run_admission.check_input(state, "demo", Path(prepared["path"]), mode="text-only", backend="codex")["diagnostics"][0]["remediation"]
    assert "pip install 'ergora[task-mcp]'" in codex_missing and "--mode task-mcp" in codex_missing
    assert "SKILL.md" in codex_missing and "readonly-tools" not in codex_missing
    agy_missing = run_admission.check_input(
        state, "demo", Path(prepared["path"]), mode="text-only",
        backend="antigravity-cli", allow_provider_switch=True, reason="test mcp missing",
    )["diagnostics"][0]["remediation"]
    assert "pip install 'ergora[task-mcp]'" in agy_missing and "SKILL.md" in agy_missing
    assert "--mode task-mcp with antigravity-cli" in agy_missing and "readonly-tools" not in agy_missing

    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **kw: object() if name == "mcp" else real_find_spec(name, *a, **kw))
    codex_present = run_admission.check_input(state, "demo", Path(prepared["path"]), mode="text-only", backend="codex")["diagnostics"][0]["remediation"]
    assert codex_present.startswith("Use --mode task-mcp with codex") and "ergora[task-mcp]" not in codex_present
    agy_present = run_admission.check_input(
        state, "demo", Path(prepared["path"]), mode="text-only",
        backend="antigravity-cli", allow_provider_switch=True, reason="test mcp present",
    )["diagnostics"][0]["remediation"]
    assert agy_present.startswith("Use --mode task-mcp with antigravity-cli") and "ergora[task-mcp]" not in agy_present


def test_native_leaf_timeout_uses_explicit_run_wall_grant(tmp_path, monkeypatch, source_task_mcp):
    from ergora.definitions import workflows

    state, _ = project(tmp_path)
    workflow = _import_skill_attachment_workflow(state, tmp_path / "stage", workflow_id="timed", with_attachments=False)
    grant = {"schema_version": 1, **{k: workflow["definition"][k] for k in ("permissions", "limits")}}
    source = tmp_path / "input"
    manifest = tmp_path / "manifest"
    workflows.prepare_manifest(state.root, "timed", "1.0.0", grant, manifest)
    parent, instance = "b" * 16, "root/review"
    workflows.prepare_input_from_manifest(manifest, instance, b"Inspect.", source, 65536, input_origin="operator-supplied",
        leaf_envelope={"instance": instance, "parent_run_id": parent, "dispatch_round": 1, "inputs_extra": {}, "upstream": []})
    digest = workflows.inspect_input(source)["digest"]
    windows = []

    def invoke(binding, role, prompt, cwd, output, timeout, schema, **options):
        windows.append((timeout, options.get("inactivity_timeout"), options.get("deadline")))
        if options.get("task_mcp"):
            import asyncio

            from fixtures.full_stage_resources import read_all

            asyncio.run(read_all(options["task_mcp"]))
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(agent_runs.agents, "invoke", invoke)
    for limit in (None, 5399, 7200, 86401, True):
        with pytest.raises(ValueError, match="Run wall grant|Agent timeout"):
            agent_runs.run_input(state, "demo", source, timeout=5400, max_timeout_seconds=limit)
    run = agent_runs.run_input(state, "demo", source, remaining=lambda: 9000, deadline=time.monotonic() + 8000)
    assert run["max_timeout_seconds"] == 3600 and 0 < windows[-1][0] <= 3600
    assert windows[-1][2] == run["deadline_monotonic"]
    bounded = agent_runs.run_input(state, "demo", source)
    timeout, idle, deadline = windows[-1]
    assert 0 < timeout <= bounded["max_timeout_seconds"] == 3600
    assert idle == run_admission.DEFAULT_LEAF_INACTIVITY_TIMEOUT and deadline == bounded["deadline_monotonic"]
    # A generous remaining callback cannot renew a wall exhausted by the snapshot copy.
    from types import SimpleNamespace

    ticks = [100.0]
    copy = workflows.copy_input_member
    def delayed_copy(*args):
        ticks[0] += 31
        return copy(*args)
    with monkeypatch.context() as clock:
        clock.setattr(agent_runs, "time", SimpleNamespace(monotonic=lambda: ticks[0]))
        clock.setattr(workflows, "copy_input_member", delayed_copy)
        expired = agent_runs.run_input(state, "demo", source, max_timeout_seconds=30, remaining=lambda: 9000)
    assert expired["status"] == "timed_out" and len(windows) == 2
    if sys.platform != "linux":
        return
    for index, parent_remaining in enumerate((7200, 30)):
        ident = str(index) * 32
        booked = time.monotonic() + 5300
        options = {"input_digest": digest, "parent_run_id": parent, "dispatch_round": 1,
                   "instance": instance, "max_timeout_seconds": 7200, "deadline": booked}
        run_delivery.reserve_input_wall(state, "demo", ident, **options)
        with pytest.raises(ValueError, match="immutable|Immutable"):
            run_delivery.reserve_input_wall(state, "demo", ident, **{**options, "deadline": booked + 5})
        run = agent_runs.run_input(state, "demo", source, run_id=ident, timeout=5400 if index == 0 else None,
                                   max_timeout_seconds=7200, inactivity_timeout=7000,
                                   remaining=lambda value=parent_remaining: value)
        timeout, idle, deadline = windows[-1]
        assert run["status"] == "succeeded" and run["max_timeout_seconds"] == 7200
        assert run["wall_reservation"]["input_digest"] == digest
        assert 0 < timeout == idle <= min(5300, parent_remaining) and deadline <= booked
    run_delivery.reserve_input_wall(state, "demo", "c" * 32, **{**options, "dispatch_round": 2})
    with pytest.raises(ValueError, match="original attempt"):
        agent_runs.run_input(state, "demo", source, run_id="c" * 32, max_timeout_seconds=7200)


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP requires Linux")
@pytest.mark.parametrize("shared_inventory", [False, True])
def test_task_mcp_preflight_readback_from_original_audit(tmp_path, monkeypatch, shared_inventory):
    import ergora.agents.mcp.audit as mcp_audit
    import ergora.agents.mcp.server as mcp
    from ergora.definitions import workflows
    from ergora.evidence import mcp_cleanup

    pytest.importorskip("mcp")
    state, _ = project(tmp_path)
    workflow = _import_skill_attachment_workflow(state, tmp_path, workflow_id="inspection", with_attachments=False)
    grant = {"schema_version": 1, **{k: workflow["definition"][k] for k in ("permissions", "limits")}}
    owner = tmp_path / "graph"
    manifest = owner / "manifest"
    selected = workflows.prepare_manifest(state.root, "inspection", "1.0.0", grant, manifest)
    source = owner / "inputs" / "leaf"
    workflows.prepare_input_from_manifest(manifest, "root/review", b"Inspect.", source, 65536,
        inventory_root=owner if shared_inventory else None, manifest_digest=selected["digest"])

    def write_audit(server):
        digest, path = server["args"][-2:]
        process = {"pid": 2147483647, "start_ticks": "1", "boot_id": "00000000-0000-4000-8000-000000000000"}
        events = [{"event": "started", "identity": process, "environment_keys": []},
                  {"method": "initialize", "success": True, "protocol_version": "2025-11-25"},
                  {"method": "tools/list", "success": True, "tools": ["list", "read"], "protocol_version": "2025-11-25"},
                  {"method": "tools/call", "tool": "list", "success": True, "protocol_version": "2025-11-25"},
                  {"event": "closed"}]
        Path(path).write_text("".join(json.dumps({"pid": process["pid"], "scope_sha256": digest, **e}) + "\n" for e in events))

    async def probe(server, stderr, **kwargs):
        write_audit(server)
        return {"initialized": True, "tools": ["list", "read"], "read_only_probe": "succeeded"}

    def invoke(*args, task_mcp, **kwargs):
        write_audit(task_mcp)
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(mcp, "probe", probe)
    monkeypatch.setattr(agent_runs.agents, "invoke", invoke)
    run = agent_runs.run_input(state, "demo", source, mode="task-mcp")
    assert run["status"] == "succeeded", run.get("error")
    native = run["task_mcp"]
    scope = json.loads(Path(native["scope"]["path"]).read_bytes())
    assert scope["schema_version"] == (2 if shared_inventory else 1) and scope["tools"] == ["list", "read"]
    def verify():
        return run_delivery.verify_task_mcp_receipt(state, "demo", run["id"], input_digest=run["input_digest"], instance="root/review")

    path = state.root / "runs" / (run["id"] + ".mcp-preflight.jsonl")
    raw, digest = path.read_bytes(), native["scope"]["sha256"]
    cleanup = mcp_cleanup.verify_cleanup(raw, digest)
    if shared_inventory:
        with pytest.raises(ValueError, match="preflight audit"):
            verify()
    else:
        assert verify()["preflight_cleanup"] == cleanup
        path.write_bytes(raw.replace(b'"tools": ["list", "read"]', b'"tools": ["list"]'))
        with pytest.raises(ValueError, match="tools/list"):
            verify()
        path.unlink()
        with pytest.raises(ValueError, match="missing"):
            verify()
        path.write_bytes(raw)

    for key, value in (("cleanup", cleanup), ("receipt", mcp_audit.native_receipt(raw, path, digest))):
        native["preflight"][key] = value
        run_records._store(state, run)
        with pytest.raises(ValueError, match="preflight audit"):
            verify()
        del native["preflight"][key]


def test_standalone_and_nested_report_validation_at_native_boundary(tmp_path, monkeypatch):
    from fixtures import workflow_support
    from fixtures.autopilot_support import REPORT_RESPONSE, workspace_reply

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.autopilot.coordination import _scheduler
    from ergora.autopilot.inputs import _admission, _receipt_inputs
    from ergora.definitions import workflows

    state, _ = project(tmp_path)
    root = workflows.install_preset(state, "evidence-report")["root"]
    author, = workflows.get(state, root["id"], root["version"])["definition"]["nodes"]
    parent = workflow_support.definition("paired", [
        workflow_support.child("report", root), {**author, "id": "plain"},
    ])
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "paired", parent))
    grant = workflow_support.grant()
    manifest = tmp_path / "manifest"
    workflows.prepare_manifest(state.root, "paired", "1.0.0", grant, manifest)
    composition = workflows.inspect_manifest(manifest, material=True)["composition"]
    nested, plain = "root/report/author", "root/plain"
    contracts = {item["path"]: item.get("response_contract") for item in composition["instances"]}
    assert contracts == {"root": None, plain: None, "root/report": "evidence-report-v1", nested: "evidence-report-v1"}
    leaves = {item["path"]: item for item in _scheduler.extract_leaves(composition)}
    assert leaves[nested]["response_contract"] == "evidence-report-v1" and "response_contract" not in leaves[plain]
    run = {"config": {"mode": "task-mcp"}, "initial_context": {}, "workflow": composition}
    assert _receipt_inputs.requires_mcp_receipt(run, leaves[nested])
    # Both native readers must replay a rejected final answer against their own grant.
    # Only the nested author enforces the report contract on the inner response.
    assert _receipt_inputs.requires_mcp_receipt(run, leaves[plain])
    assert not _receipt_inputs.requires_mcp_receipt(run, leaves[plain], native=False)
    assert not _receipt_inputs.requires_mcp_receipt({**run, "config": {"mode": "text-only"}}, leaves[plain])
    forged = [{**item, "response_contract": "evidence-report-v1"} for item in leaves.values()]
    with pytest.raises(ValueError, match="response_contract"):
        _admission.verify_manifest_roles(composition, {**run, "leaves": forged}, list(leaves.values()))

    def command(self, request):
        return workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    path = "/home/alice/secret.py"
    for index, (instance, task, summary, response, reason) in enumerate([
        ("root/author", b"Report", "Done", "{}", "expected_four_fields"),
        ("root/author", b"Report", path, REPORT_RESPONSE, None),
        ("root/author", b'\xef\xbb\xbf{"audience":"external"}', path, REPORT_RESPONSE, "private_path_in_public_report"),
        ("root/author", b'{"inputs":{"audience":"external"}}', path, REPORT_RESPONSE, "private_path_in_public_report"),
        ("root/author", b"Audience: public", "Done", REPORT_RESPONSE.replace("Results", path), "private_path_in_public_report"),
        (nested, b"Report", "Done", "ordinary prose", "invalid_json"),
        (plain, b"Report", "Done", "ordinary prose", None),
    ]):
        reply = {"summary": summary, "artifacts": {"response": response}}
        source = tmp_path / f"input-{index}"
        if instance == "root/author":
            workflows.prepare_input(state.root, root["id"], root["version"], instance, grant, task, source, 100_000)
        else:
            workflows.prepare_input_from_manifest(manifest, instance, task, source, 100_000)
        saved = workflows.inspect_input(source, material=True)
        assert saved["task"] == task.decode("utf-8-sig")
        assert saved["request"]["task_sha256"] == hashlib.sha256(task).hexdigest()
        result = agent_runs.run_input(state, "demo", source, mode="text-only")
        if reason:
            assert result["status"] == "failed" and result["failure_kind"] == "invalid_evidence_report", result
            assert result["failure_diagnostic"]["reason"] == reason
            assert result["host_validation"]["provider_status"] == "succeeded"
        else:
            assert result["status"] == "succeeded", result
        raw = (state.root / "runs" / result["id"] / "result.json").read_bytes()
        assert hashlib.sha256(raw).hexdigest() == result["result_sha256"] and json.loads(raw) == reply


def test_native_report_root_keeps_nested_engineering_review_contract(tmp_path, monkeypatch):
    from fixtures import workflow_support
    from fixtures.autopilot_support import CLEAN_REVIEW, workspace_reply

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.definitions import workflows

    state, _ = project(tmp_path)
    name = workflow_support.install_report_with_nested_review(state, tmp_path)
    manifest = tmp_path / "manifest"
    workflows.prepare_manifest(state.root, name, "1.0.0", workflow_support.grant(), manifest)

    def command(self, request):
        reply = {"summary": "Reviewed", "artifacts": CLEAN_REVIEW}
        if request.role == "reviewer":
            reply["decision"] = "approve"
        return workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)

    def run(instance):
        source = tmp_path / instance
        workflows.prepare_input_from_manifest(manifest, instance, b"Review", source, 100_000)
        return agent_runs.run_input(state, "demo", source, mode="text-only")

    review = run("root/review/architecture")
    assert review["status"] == "succeeded", review
    author = run("root/author")
    assert author["failure_kind"] == "invalid_evidence_report"
    assert author["failure_diagnostic"]["reason"] == "expected_four_fields"

    envelope = {"parent_run_id": "a" * 12, "instance": "root/author", "dispatch_round": 1,
                "inputs_extra": {}, "upstream": [], "public_audience": 1}
    with pytest.raises(ValueError, match="Invalid frozen leaf envelope"):
        workflows.prepare_input_from_manifest(manifest, "root/author", b"Report", tmp_path / "bad", 100_000, leaf_envelope=envelope)


@pytest.mark.parametrize("audience,public", [("public", True), ("internal", False)])
def test_standalone_report_rejects_contradictory_leaf_audience(tmp_path, monkeypatch, audience, public):
    from fixtures import workflow_support
    from fixtures.autopilot_support import REPORT_RESPONSE, workspace_reply

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.definitions import workflows
    from ergora.storage.assets import canonical_json_bytes

    state, _ = project(tmp_path)
    root = workflows.install_preset(state, "evidence-report")["root"]
    manifest, source = tmp_path / "manifest", tmp_path / "input"
    workflows.prepare_manifest(state.root, root["id"], root["version"], workflow_support.grant(), manifest)
    envelope = {"parent_run_id": "a" * 12, "instance": "root/author", "dispatch_round": 1,
                "inputs_extra": {"audience": audience}, "upstream": [], "public_audience": public}
    conflicting = {**envelope, "public_audience": not public}
    calls = []

    def command(self, request):
        calls.append(request.role)
        return workspace_reply(request, {"summary": "Done", "artifacts": {"response": REPORT_RESPONSE}})

    monkeypatch.setattr(AntigravityBackend, "command", command)
    workflows.prepare_input_from_manifest(manifest, "root/author", b"Report", source, 100_000, leaf_envelope=envelope)
    assert workflows.inspect_input(source, material=True)["leaf_envelope"] == envelope
    assert agent_runs.run_input(state, "demo", source, mode="text-only")["status"] == "succeeded"

    (source / "leaf-envelope.json").write_bytes(canonical_json_bytes(conflicting))
    with pytest.raises(ValueError, match="public_audience"):
        workflows.inspect_input(source)
    with pytest.raises(ValueError, match="public_audience"):
        agent_runs.run_input(state, "demo", source, mode="text-only")
    assert calls == ["inspector"]
    with pytest.raises(ValueError, match="public_audience"):
        workflows.prepare_input_from_manifest(manifest, "root/author", b"Report", tmp_path / "bad", 100_000,
                                              leaf_envelope=conflicting)


@pytest.mark.parametrize("task", [b'{"audience":"external"}', b'{"inputs":{"public":true}}'])
def test_standalone_report_checks_task_audience_before_launch(tmp_path, monkeypatch, task):
    from fixtures import workflow_support
    from fixtures.autopilot_support import REPORT_RESPONSE, workspace_reply

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.definitions import workflows

    state, _ = project(tmp_path)
    root = workflows.install_preset(state, "evidence-report")["root"]
    manifest = tmp_path / "manifest"
    workflows.prepare_manifest(state.root, root["id"], root["version"], workflow_support.grant(), manifest)
    calls = []

    def command(self, request):
        calls.append(request.role)
        return workspace_reply(request, {"summary": summary, "artifacts": {"response": REPORT_RESPONSE}})

    def prepare(public):
        source = tmp_path / str(public)
        envelope = {"parent_run_id": "a" * 12, "instance": "root/author", "dispatch_round": 1,
                    "inputs_extra": {}, "upstream": [], "public_audience": public}
        workflows.prepare_input_from_manifest(manifest, "root/author", task, source, 100_000, leaf_envelope=envelope)
        return source

    monkeypatch.setattr(AntigravityBackend, "command", command)
    summary = "Done"
    conflicting = prepare(False)
    with pytest.raises(ValueError, match="Invalid frozen leaf envelope: public_audience"):
        agent_runs.run_input(state, "demo", conflicting, mode="text-only")
    assert not calls
    matching = prepare(True)
    assert agent_runs.run_input(state, "demo", matching, mode="text-only")["status"] == "succeeded"
    summary = "/home/alice/private.py"
    rejected = agent_runs.run_input(state, "demo", matching, mode="text-only")
    assert rejected["failure_kind"] == "invalid_evidence_report"
    assert rejected["failure_diagnostic"] == {"field": "summary", "reason": "private_path_in_public_report"}


def test_saved_session_freezes_reasoning_override_without_changing_role_authority(native_session_case):
    state, repo, config, runs = native_session_case
    revision = state.project("demo")["revision"]
    options = {"session_intent": "reasoning", "expected_revision": revision, "codex_config": config, "timeout": 86_400}
    first = runs.run_agent(state, "demo", "implementer", "start", effort="persistent", **options)
    assert first["status"] == "succeeded", first
    assert first["effective_effort"] == first["requested_effort"] == "persistent"
    with pytest.raises(ValueError, match="different request"):
        runs.run_agent(state, "demo", "implementer", "start", effort="high", **options)
    continued = session_dispatch.continue_session(state, "demo", first["id"], first["id"], "again",
        expected_revision=revision, intent_id="next-reasoning", timeout=7200)
    assert continued["status"] == "succeeded" and continued["effective_effort"] == "persistent"
    assert state.project("demo")["bindings"]["implementer"]["reasoning_effort"] == "xhigh"
    for line in (repo / "native-calls.jsonl").read_text().splitlines():
        assert 'model_reasoning_effort="persistent"' in json.loads(line)["argv"]


def test_saved_session_pins_ambient_dotfiles_below_linked_home(native_session_case, monkeypatch):
    state, repo, config, runs = native_session_case
    mount = repo.parent / "mount"
    storage = repo.parent / "storage"
    storage.mkdir()
    mount.symlink_to(storage, target_is_directory=True)
    home = mount / "user"
    base = home / ".codex"
    base.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)

    def start(intent):
        return runs.run_agent(state, "demo", "reviewer", "review", session_intent=intent,
                              expected_revision=state.project("demo")["revision"])

    path = base / "config.toml"
    path.symlink_to(config)
    with pytest.raises(session_records.SessionRejected):
        start("linked-file")
    path.unlink()
    path.write_bytes(config.read_bytes())
    target = base.rename(home / "other")
    base.symlink_to(target, target_is_directory=True)
    with pytest.raises(session_records.SessionRejected):
        start("linked-directory")
    assert not (repo / "native-calls.jsonl").exists()
    base.unlink()
    target.rename(base)
    path.write_text(
        'profile = "work"\n[profiles.work]\nmodel = "gpt-6.3-astra"\nmodel_reasoning_effort = "persistent"\n'
        '[model_providers.unused]\nenv_key = "unused-invalid-name"\n'
    )
    with pytest.raises(session_records.SessionRejected):
        start("inherited-persistent")
    path.write_text(path.read_text().replace('"persistent"', '"high"'))
    assert start("linked-home")["status"] == "succeeded"
    argv = json.loads((repo / "native-calls.jsonl").read_text())["argv"]
    assert "--ignore-user-config" in argv and 'model_reasoning_effort="high"' in argv
    assert not any(arg.startswith(("profile=", "profiles.")) for arg in argv)


def test_one_shot_records_delegated_effort_before_backend_entry(native_session_case, monkeypatch):
    state, _, config, runs = native_session_case
    config.write_text('profile = "review"\n[profiles.review]\nmodel = "gpt-6.3-astra"\nmodel_reasoning_effort = "high"\n')
    observed = []

    def invoke(binding, role, prompt, cwd, output, *args, **kwargs):
        row = agent_sources.find_run(State(state.root), "demo", output.name)
        assert row is not None
        assert row["status"] == "running" and row["binding"] == binding
        assert row["binding"]["model"] == "gpt-6.3-astra"
        assert row["effective_effort"] == binding["reasoning_effort"] == "high"
        assert row["requested_effort"] is None
        observed.append(row["id"])
        raise KeyboardInterrupt

    monkeypatch.setattr(agents, "invoke", invoke)
    with pytest.raises(KeyboardInterrupt):
        runs.run_agent(state, "demo", "reviewer", "review", codex_config=config)
    interrupted = agent_sources.find_run(state, "demo", observed[0])
    assert interrupted is not None
    assert interrupted["status"] == "unknown" and interrupted["effective_effort"] == "high"


def test_one_shot_and_saved_reviewer_do_not_inherit_persistent(native_session_case, monkeypatch):
    state, repo, config, runs = native_session_case
    projects.bind(state, "demo", "implementer", {
        "tool": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "persistent",
    }, state.project("demo")["revision"])
    invoked = []

    def invoke(binding, role, *args, **kwargs):
        invoked.append((role, binding))
        return {"status": "succeeded"}

    monkeypatch.setattr(agents, "invoke", invoke)
    result = runs.run_agent(state, "demo", "reviewer", "review", codex_config=config)
    assert result["requested_effort"] is None and result["effective_effort"] == "xhigh"
    assert invoked == [("reviewer", result["binding"])]
    config.write_text('model = "gpt-6.3-astra"\nmodel_reasoning_effort = "persistent"\n')
    blocked = runs.run_agent(state, "demo", "reviewer", "review", codex_config=config)
    assert blocked["status"] == "failed" and len(invoked) == 1
    with pytest.raises(session_records.SessionRejected):
        runs.run_agent(state, "demo", "reviewer", "review", session_intent="shared-config",
                       expected_revision=state.project("demo")["revision"], codex_config=config)
    assert not (repo / "native-calls.jsonl").exists()
    explicit = runs.run_agent(state, "demo", "reviewer", "review", effort="high", codex_config=config)
    assert explicit["effective_effort"] == explicit["requested_effort"] == "high"
    assert invoked[-1][1]["reasoning_effort"] == "high"

    ambient = repo.parent / "codex-defaults"
    ambient.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(ambient))
    for options in ("", 'profile = "custom"\n[profiles.custom]\n'):
        (ambient / "config.toml").write_text(options + 'model_reasoning_effort = "persistent"\n')
        assert runs.run_agent(state, "demo", "reviewer", "review")["status"] == "failed"
    assert len(invoked) == 2
    (ambient / "config.toml").write_text('model_reasoning_effort = "medium"\n')
    result = runs.run_agent(state, "demo", "reviewer", "review")
    assert result["effective_effort"] == invoked[-1][1]["reasoning_effort"] == "medium"
    assert result["requested_effort"] is None

    raw = ambient / "config.toml"
    for unsafe in ('bad = "', '#' * (1024 * 1024 + 1)):
        raw.write_text(unsafe)
        assert runs.run_agent(state, "demo", "reviewer", "review")["status"] == "failed"
    raw.unlink()
    raw.symlink_to(config)
    assert runs.run_agent(state, "demo", "reviewer", "review")["status"] == "failed"
    assert len(invoked) == 3
    assert runs.run_agent(state, "demo", "reviewer", "review", effort="high")["effective_effort"] == "high"
    raw.unlink()
    assert runs.run_agent(state, "demo", "reviewer", "review")["status"] == "succeeded"


def test_native_corrections_require_explicit_project_opt_in(native_session_case):
    state, repo, config, runs = native_session_case
    (repo / "AGENTS.md").write_text("Private project guidance.\n")
    revision = state.project("demo")["revision"]
    first = runs.run_agent(state, "demo", "implementer", "Check this project.", timeout=10,
                           session_intent="ordinary-session", expected_revision=revision, codex_config=config)
    second = session_dispatch.continue_session(state, "demo", first["id"], first["id"], "Continue.",
                                                expected_revision=revision, intent_id="ordinary-next", timeout=10)
    for turn in first, second:
        assert turn["status"] == "succeeded"
        request = agent_sources.request(state, "demo", turn["id"])["request"]
        assert "correction_suggestion" not in request and "ERGORA_DOCUMENT_REQUEST" not in request["prompt"]
    assert native_document_history(state) == {}
