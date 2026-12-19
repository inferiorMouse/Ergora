"""Controlled native event-stream tests for invocation stage timing and run receipts."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fixtures import autopilot_support as support

import ergora.agents.attempts.invocation as agents
import ergora.agents.backend_adapters.registry as agent_backends
import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflow_definitions
from ergora.agents import run_inspection
from ergora.autopilot.dispatch import _invocation
from ergora.autopilot.policy._types import DispatchTicket, ExecContext
from ergora.autopilot.state import _store
from ergora.runtime.process import process_streams, processes
from ergora.storage.state import State


def _prepare_readonly_leaf(tmp_path: Path, *, name: str = "stage-leaf") -> tuple[State, Path, Path]:
    repo = tmp_path / f"{name}-repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / f"{name}-state")
    projects.create(state, "demo", repo)
    agent_dir = tmp_path / f"{name}-agent"
    agent_dir.mkdir()
    instructions = "Analyze the supplied workload and return one JSON object."
    (agent_dir / "instructions.md").write_text(instructions, encoding="utf-8", newline="\n")
    agent_doc = {
        "schema_version": 1,
        "id": "stage-analyst",
        "version": "1.0.0",
        "description": "Controlled test analyst",
        "roles": ["performance-analyst"],
        "specialties": ["profiling"],
        "backend": {"tool": "codex", "model": "test-model"},
        "resources": [
            {
                "id": "analyst-instructions",
                "kind": "instructions",
                "path": "instructions.md",
                "sha256": hashlib.sha256(instructions.encode("utf-8")).hexdigest(),
            }
        ],
    }
    (agent_dir / "agent.json").write_text(json.dumps(agent_doc), encoding="utf-8", newline="\n")
    imported_agent = agent_definitions.import_bundle(state, agent_dir)
    wf_dir = tmp_path / f"{name}-workflow"
    wf_dir.mkdir()
    wf_instructions = "Coordinate a single readonly leaf."
    (wf_dir / "instructions.md").write_text(wf_instructions, encoding="utf-8", newline="\n")
    wf_doc = {
        "schema_version": 1,
        "id": "stage-workflow",
        "version": "1.0.0",
        "description": "Controlled test workflow",
        "resources": [
            {
                "id": "workflow-instructions",
                "kind": "instructions",
                "path": "instructions.md",
                "sha256": hashlib.sha256(wf_instructions.encode("utf-8")).hexdigest(),
            }
        ],
        "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
        "limits": {"depth": 4, "instances": 8, "concurrency": 2, "material_bytes": 65536},
        "inputs": ["task"],
        "outputs": {"result": {"node": "profile", "output": "result"}},
        "nodes": [
            {
                "id": "profile",
                "ref": {
                    "kind": "agent",
                    "id": agent_doc["id"],
                    "version": agent_doc["version"],
                    "digest": imported_agent["digest"],
                },
                "role": "performance-analyst",
                "depends_on": [],
                "inputs": {"task": {"input": "task"}},
                "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
            }
        ],
    }
    (wf_dir / "workflow.json").write_text(json.dumps(wf_doc), encoding="utf-8", newline="\n")
    workflow_definitions.import_bundle(state, wf_dir)
    grant = {"schema_version": 1, "permissions": wf_doc["permissions"], "limits": wf_doc["limits"]}
    prepared_dir = tmp_path / f"{name}-input"
    workflow_definitions.prepare_input(
        state.root,
        wf_doc["id"],
        wf_doc["version"],
        "root/profile",
        grant,
        b"Analyze controlled event stream",
        prepared_dir,
        65536,
    )
    return state, repo, prepared_dir


def _make_fake_codex(tmp_path: Path, script_body: str, *, name: str = "fake-codex") -> Path:
    script = tmp_path / f"{name}.py"
    script.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8", newline="\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
@pytest.mark.parametrize("entry", ["cli", "web"])
@pytest.mark.parametrize("case", [
    ({}, False, "succeeded", None),
    ({"inactivity_timeout": 1}, False, "succeeded", None),
    ({"inactivity_timeout": 1}, True, "timed_out", "inactivity"),
    ({"timeout": 1}, False, "timed_out", None),
    ({"inactivity_timeout": 2, "timeout": 1}, False, "timed_out", None),
])
def test_independent_leaf_timeout_controls(tmp_path, monkeypatch, capsys, entry, case):
    limits, quiet, status, reason = case
    state, _, source = _prepare_readonly_leaf(tmp_path)
    fake = _make_fake_codex(tmp_path, f"""
import json, sys, time
from pathlib import Path

print(json.dumps({{"type": "turn.started"}}), flush=True)
if {quiet!r}:
    time.sleep(8)
for _ in range(12):
    print(json.dumps({{"type": "progress"}}), flush=True)
    time.sleep(0.15)
output = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
output.write_text(json.dumps({{"summary": "Done", "artifacts": {{"response": "One observation"}}}}))
print(json.dumps({{"type": "turn.completed"}}), flush=True)
""")
    (tmp_path / "codex").symlink_to(fake)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))

    if entry == "cli":
        from ergora.interfaces.cli import main

        command = ["--home", str(state.root), "workflow", "plumbing", "run-input", "demo", str(source), "--mode", "text-only"]
        for name, seconds in limits.items():
            command.extend(["--" + name.replace("_", "-"), str(seconds)])
        assert main(command) == (0 if status == "succeeded" else 1)
        run = json.loads(capsys.readouterr().out)
    else:
        client_module = pytest.importorskip("fastapi.testclient")
        from ergora.interfaces.http.web import create_app

        with client_module.TestClient(create_app(state.root), base_url="http://127.0.0.1",
                                      headers={"X-Ergora-Request": "1"}) as client:
            response = client.post("/api/projects/demo/composition-inputs/run", json={
                "directory": str(source), "mode": "text-only", "input_digest": workflow_definitions.inspect_input(source)["digest"],
                **limits,
            })
        assert response.status_code == 200
        run = response.json()

    assert run["status"] == status
    assert run.get("timeout_reason") == reason
    assert run.get("inactivity_timeout") == (limits.get("inactivity_timeout") if limits else 1200)
    assert run_inspection.inspect_run(state, "demo", run["id"])["run"]["status"] == status


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_startup_phase_cli_crash_records_stage_timing_and_stderr_error(tmp_path):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="startup-crash")
    fake_codex = _make_fake_codex(
        tmp_path,
        """
import sys
sys.stderr.write("error: unrecognized configuration flag\\n")
sys.stderr.flush()
raise SystemExit(2)
""",
    )
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10, codex_bin=str(fake_codex))
    assert run["status"] == "failed"
    assert run["returncode"] == 2
    timing = run["stage_timing"]
    assert timing["timing_source"] == "live_stream"
    assert timing["stage_durations_available"] is True
    assert timing["terminal_stage"] == "startup_failed"
    assert timing["terminal_error"] == "startup_failed: event process_exit rc=2 (see stderr.txt)"
    assert timing["error_reference"] == {
        "stage": "startup_failed",
        "event_type": "process_exit",
        "returncode": 2,
        "output_files": ["stderr.txt"],
    }
    assert "unrecognized configuration flag" not in json.dumps(timing)
    assert timing["stages"]["startup"]["process_launched"] is True
    assert timing["stages"]["first_model_event"] is None
    assert timing["stages"]["last_successful_read"] is None
    assert timing["stages"]["last_output"]["stream"] == "stderr"
    assert timing["stages"]["last_output"]["stderr_bytes"] > 0
    assert timing["stages"]["structured_result"] is None

    observed = run_inspection.inspect_run(state, "demo", run["id"])
    assert observed["run"] == run
    assert observed["stage_timing"]["available"] is True
    assert observed["stage_timing"]["state"] == "available"
    assert observed["stage_timing"]["sha256"] == run["stage_timing_sha256"]
    assert observed["stage_timing"]["terminal_stage"] == "startup_failed"


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_startup_phase_routing_turn_failed_preserves_event_order_and_error(tmp_path):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="routing-failed")
    fake_codex = _make_fake_codex(
        tmp_path,
        """
import json, sys, time
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
emit({"type": "thread.started", "thread_id": "01a23531-4acf-71b0-ad88-733873449bf7"})
time.sleep(0.08)
emit({"type": "turn.started"})
time.sleep(0.08)
emit({"type": "error", "message": "Reconnecting... 1/5 (workspace routing discovery failed)"})
emit({"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": "transport fallback"}})
emit({"type": "turn.failed", "error": {"message": "workspace routing discovery failed"}})
raise SystemExit(1)
""",
    )
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10, codex_bin=str(fake_codex))
    assert run["status"] == "failed"
    assert run["returncode"] == 1
    timing = run["stage_timing"]
    assert timing["timing_source"] == "live_stream"
    assert timing["stage_durations_available"] is True
    assert timing["terminal_stage"] == "startup_failed"
    assert timing["terminal_error"] == (
        "startup_failed: event turn.failed: workspace routing discovery failed (see stdout.txt)"
    )
    assert timing["error_reference"] == {
        "stage": "startup_failed",
        "event_type": "turn.failed",
        "output_files": ["stdout.txt"],
    }
    first_event = timing["stages"]["first_model_event"]
    assert first_event["event_type"] == "thread.started"
    assert first_event["turn_started_offset_seconds"] >= first_event["offset_seconds"]
    assert timing["stages"]["last_successful_read"] is None
    assert timing["stages"]["last_output"]["event_type"] == "turn.failed"
    assert timing["stages"]["structured_result"] is None
    assert timing["events"]["terminal_event"]["type"] == "turn.failed"
    assert timing["events"]["non_error_model_items"] == 0

    output = Path(run["output"])
    raw_lines = (output / "stdout.txt").read_bytes().splitlines(keepends=True)
    assert len(raw_lines) == 5
    assert raw_lines[-1] == b'{"type": "turn.failed", "error": {"message": "workspace routing discovery failed"}}\n'
    observed = run_inspection.inspect_run(state, "demo", run["id"])["stage_timing"]
    assert observed["available"] is True
    assert observed["terminal_error"] == timing["terminal_error"]
    assert observed["sha256"] == hashlib.sha256((output / "stage-timing.json").read_bytes()).hexdigest()


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_missing_executable_records_pre_launch_startup_failure(tmp_path):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="missing-bin")
    missing = tmp_path / "does-not-exist-codex"
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=5, codex_bin=str(missing))
    assert run["status"] == "failed"
    timing = run["stage_timing"]
    assert timing["stage_durations_available"] is False
    assert timing["terminal_stage"] == "startup_failed"
    assert timing["stages"]["startup"]["process_launched"] is False
    assert timing["stages"]["first_model_event"] is None
    assert timing["terminal_error"] == "startup_failed: event pre_launch (FileNotFoundError)"
    assert str(missing) not in json.dumps(timing)
    observed = run_inspection.inspect_run(state, "demo", run["id"])
    assert observed["stage_timing"]["available"] is True
    assert observed["stage_timing"]["terminal_stage"] == "startup_failed"


def test_no_output_silence_starts_at_launch_and_stops_at_exit(monkeypatch):
    clock = iter([100.0, 103.0])
    monkeypatch.setattr(agents, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    tracker = agents._StageTimingTracker("codex", "text-only")
    tracker.on_launch(100.25)
    tracker.on_exit(101.75)
    timing = tracker.finalize({"status": "timed_out", "returncode": None})
    assert timing["stages"]["startup"]["process_launched_offset_seconds"] == 0.25
    assert timing["stages"]["last_output"] is None
    assert timing["silent_tail_seconds"] == 1.5


@pytest.fixture
def check_silent_tail(monkeypatch):
    # Measure process lifetime independently of setup, teardown and the nominal timeout.
    exits = []
    on_exit = agents._StageTimingTracker.on_exit

    def record_exit(tracker, mono_ts):
        exits.append(mono_ts - tracker.mono_start)
        on_exit(tracker, mono_ts)

    monkeypatch.setattr(agents._StageTimingTracker, "on_exit", record_exit)

    def check(timing):
        exit_offset, = exits
        last = timing["stages"]["last_output"]
        anchor = last["offset_seconds"] if last else timing["stages"]["startup"]["process_launched_offset_seconds"]
        assert 0 <= timing["silent_tail_seconds"] <= timing["duration_seconds"]
        if timing["status"] == "timed_out":
            assert timing["silent_tail_seconds"] > 0
        assert timing["silent_tail_seconds"] == pytest.approx(exit_offset - anchor, abs=1e-6)

    return check


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_post_read_silence_timeout_separates_stages_without_mtime_dependence(tmp_path, check_silent_tail):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="silent-after-reads")
    fake_codex = _make_fake_codex(
        tmp_path,
        """
import json, sys, time
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
emit({"type": "thread.started", "thread_id": "01a23539-0dc8-7612-8638-19afce4a684a"})
time.sleep(0.08)
emit({"type": "turn.started"})
time.sleep(0.08)
emit({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "reading resources"}})
emit({"type": "item.started", "item": {"id": "item_1", "type": "mcp_tool_call", "server": "ergora_task", "tool": "list", "status": "in_progress"}})
emit({"type": "item.completed", "item": {"id": "item_1", "type": "mcp_tool_call", "server": "ergora_task", "tool": "list", "status": "completed", "error": None, "result": {"content": []}}})
time.sleep(0.08)
for idx in (2, 3, 4):
    emit({"type": "item.started", "item": {"id": f"item_{idx}", "type": "mcp_tool_call", "server": "ergora_task", "tool": "read", "status": "in_progress"}})
    emit({"type": "item.completed", "item": {"id": f"item_{idx}", "type": "mcp_tool_call", "server": "ergora_task", "tool": "read", "status": "completed", "error": None, "result": {"content": [{"type": "text", "text": "ok"}]}}})
time.sleep(0.08)
emit({"type": "item.completed", "item": {"id": "item_5", "type": "mcp_tool_call", "server": "ergora_task", "tool": "read", "status": "completed", "error": None, "result": {"isError": True}}})
time.sleep(10)
""",
    )
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=2, codex_bin=str(fake_codex))
    assert run["status"] == "timed_out"
    assert run["returncode"] != 0
    timing = run["stage_timing"]
    assert timing["timing_source"] == "live_stream"
    assert timing["terminal_stage"] == "timed_out_after_reads"
    assert timing["terminal_error"] is None

    stages = timing["stages"]
    startup = stages["startup"]
    first = stages["first_model_event"]
    last_read = stages["last_successful_read"]
    last_out = stages["last_output"]
    assert startup["offset_seconds"] == 0.0
    assert startup["process_launched"] is True
    assert first["offset_seconds"] >= startup["process_launched_offset_seconds"]
    assert last_read["item_id"] == "item_4"
    assert last_read["server"] == "ergora_task"
    assert last_read["tool"] == "read"
    assert last_read["successful_reads"] == 3
    assert last_read["offset_seconds"] > first["offset_seconds"]
    assert last_out["offset_seconds"] >= last_read["offset_seconds"]
    assert stages["structured_result"] is None
    assert timing["events"]["successful_lists"] == 1
    assert timing["events"]["failed_reads"] == 1
    assert timing["events"]["in_progress_reads"] == 0
    assert timing["events"]["terminal_event"] is None
    check_silent_tail(timing)

    # Mutating stdout.txt mtime after completion must not alter the recorded receipt timing.
    stdout_path = Path(run["output"]) / "stdout.txt"
    os.utime(stdout_path, (1_700_000_000, 1_700_000_000))
    observed = run_inspection.inspect_run(state, "demo", run["id"])
    assert observed["stage_timing"]["available"] is True
    assert observed["stage_timing"]["silent_tail_seconds"] == timing["silent_tail_seconds"]
    assert observed["stage_timing"]["stages"]["last_output"]["at"] == last_out["at"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_builtin_list_mcp_resources_does_not_count_as_material_read(tmp_path, check_silent_tail):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="text-only-silence")
    fake_codex = _make_fake_codex(
        tmp_path,
        """
import json, sys, time
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
emit({"type": "thread.started", "thread_id": "01a23534-0d8a-7ad0-b4e6-d014e241392f"})
emit({"type": "turn.started"})
emit({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "checking"}})
emit({"type": "item.completed", "item": {"id": "item_1", "type": "mcp_tool_call", "server": "codex", "tool": "list_mcp_resources", "status": "completed", "error": None}})
time.sleep(10)
""",
    )
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=1, codex_bin=str(fake_codex))
    assert run["status"] == "timed_out"
    timing = run["stage_timing"]
    assert timing["terminal_stage"] == "timed_out_after_model_event"
    assert timing["stages"]["last_successful_read"] is None
    check_silent_tail(timing)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_normal_completion_records_all_five_stages_and_survives_offline_relocation(tmp_path, monkeypatch, check_silent_tail):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="normal-complete")
    fake_codex = _make_fake_codex(
        tmp_path,
        """
import json, sys, time
from pathlib import Path
out_idx = sys.argv.index("--output-last-message") + 1
result_path = Path(sys.argv[out_idx])
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
emit({"type": "thread.started", "thread_id": "01a2353e-311c-7ae1-91bd-826251190fbe"})
time.sleep(0.08)
emit({"type": "turn.started"})
time.sleep(0.08)
emit({"type": "item.completed", "item": {"id": "item_1", "type": "mcp_tool_call", "server": "ergora_task", "tool": "list", "status": "completed", "error": None}})
emit({"type": "item.completed", "item": {"id": "item_2", "type": "mcp_tool_call", "server": "ergora_task", "tool": "read", "status": "completed", "error": None}})
time.sleep(0.08)
payload = {"summary": "Analysis complete", "artifacts": {"response": "Structured analysis findings"}}
result_path.write_text(json.dumps(payload), encoding="utf-8")
emit({"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": "done"}})
emit({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}})
""",
    )
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10, codex_bin=str(fake_codex))
    assert run["status"] == "succeeded"
    assert run["returncode"] == 0
    timing = run["stage_timing"]
    assert timing["timing_source"] == "live_stream"
    assert timing["terminal_stage"] == "completed"
    assert timing["terminal_error"] is None

    stages = timing["stages"]
    assert stages["startup"]["offset_seconds"] == 0.0
    assert stages["first_model_event"]["offset_seconds"] >= stages["startup"]["process_launched_offset_seconds"]
    assert stages["last_successful_read"]["offset_seconds"] > stages["first_model_event"]["offset_seconds"]
    assert stages["last_output"]["offset_seconds"] > stages["last_successful_read"]["offset_seconds"]
    assert stages["structured_result"]["offset_seconds"] >= stages["last_output"]["offset_seconds"]
    assert stages["structured_result"]["valid"] is True
    assert stages["structured_result"]["sha256"] == run["result_sha256"]
    assert timing["events"]["terminal_event"]["type"] == "turn.completed"
    check_silent_tail(timing)

    # Offline relocation verification with no live backend resolution.
    moved = tmp_path / "relocated-normal-state"
    shutil.copytree(state.root, moved)
    shutil.rmtree(state.root)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(agent_backends, "for_binding", lambda *a, **k: pytest.fail("No live backend during inspect"))
    observed = run_inspection.inspect_run(State(moved), "demo", run["id"])
    assert observed["run"] == run
    assert observed["result"]["available"] is True
    assert observed["stage_timing"]["available"] is True
    assert observed["stage_timing"]["state"] == "available"
    assert observed["stage_timing"]["stages"] == stages


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_invalid_structured_result_is_classified_distinctly(tmp_path):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="invalid-result")
    fake_codex = _make_fake_codex(
        tmp_path,
        """
import json, sys
from pathlib import Path
out_idx = sys.argv.index("--output-last-message") + 1
Path(sys.argv[out_idx]).write_text('{"summary": "missing artifacts"}', encoding="utf-8")
sys.stdout.write(json.dumps({"type": "thread.started", "thread_id": "01a2353e-311c-7ae1-91bd-826251190fbe"}) + "\\n")
sys.stdout.write(json.dumps({"type": "turn.started"}) + "\\n")
sys.stdout.write(json.dumps({"type": "turn.completed"}) + "\\n")
sys.stdout.flush()
""",
    )
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10, codex_bin=str(fake_codex))
    assert run["status"] == "failed"
    timing = run["stage_timing"]
    assert timing["terminal_stage"] == "invalid_structured_result"
    assert timing["stages"]["structured_result"]["valid"] is False
    assert timing["terminal_error"].startswith("invalid_structured_result: event structured_result")
    assert "stdout.txt" in timing["error_reference"]["output_files"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_original_stop_deadline_and_inactivity_owners_remain_intact(tmp_path):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="stop-and-deadline")
    marker = tmp_path / "ready-to-stop"
    fake_codex = _make_fake_codex(
        tmp_path,
        f"""
import json, sys, time
from pathlib import Path
sys.stdout.write(json.dumps({{"type": "thread.started", "thread_id": "01a2353e-311c-7ae1-91bd-826251190fbe"}}) + "\\n")
sys.stdout.write(json.dumps({{"type": "turn.started"}}) + "\\n")
sys.stdout.flush()
Path({str(marker)!r}).write_text("ready", encoding="utf-8")
time.sleep(20)
""",
    )
    cancelled = agent_runs.run_input(
        state,
        "demo",
        prepared, mode="text-only",
        timeout=15,
        deadline=time.monotonic() + 15,
        codex_bin=str(fake_codex),
        stop_requested=marker.exists,
    )
    assert cancelled["status"] == "cancelled"
    assert cancelled["stage_timing"]["terminal_stage"] == "cancelled"
    assert cancelled["stage_timing"]["stages"]["first_model_event"]["event_type"] == "thread.started"

    marker.unlink()
    standalone = agent_runs.run_input(
        state, "demo", prepared, mode="text-only", codex_bin=str(fake_codex), stop_requested=marker.exists,
    )
    assert standalone["status"] == "cancelled"
    assert standalone["inactivity_timeout"] == 1200

    # Pre-spawn STOP with deadline preserves original cancelled status and records pre-launch timing.
    pre_stopped = agent_runs.run_input(
        state,
        "demo",
        prepared, mode="text-only",
        timeout=15,
        deadline=time.monotonic() + 15,
        codex_bin=str(fake_codex),
        stop_requested=lambda: True,
    )
    assert pre_stopped["status"] == "cancelled"
    assert pre_stopped["stage_timing"]["terminal_stage"] == "cancelled_before_launch"
    assert pre_stopped["stage_timing"]["stages"]["startup"]["process_launched"] is False
    observed_pre = run_inspection.inspect_run(state, "demo", pre_stopped["id"])
    assert observed_pre["stage_timing"]["available"] is True
    assert observed_pre["stage_timing"]["state"] == "pre_launch"

    # Pre-spawn STOP without deadline preserves original preparation-failure contract.
    pre_failed = agent_runs.run_input(
        state,
        "demo",
        prepared, mode="text-only",
        timeout=15,
        codex_bin=str(fake_codex),
        stop_requested=lambda: True,
    )
    assert pre_failed["status"] == "failed"
    assert pre_failed["stage_timing"]["terminal_stage"] == "startup_failed"
    assert pre_failed["stage_timing"]["stages"]["startup"]["process_launched"] is False

    # Explicit deadline is still enforced identically.
    marker.unlink()
    timed = agent_runs.run_input(
        state,
        "demo",
        prepared, mode="text-only",
        timeout=15,
        deadline=time.monotonic() + 0.8,
        codex_bin=str(fake_codex),
    )
    assert timed["status"] == "timed_out"
    assert timed["stage_timing"]["terminal_stage"] == "timed_out_after_model_event"
    assert timed["stage_timing"]["duration_seconds"] < 3.0

    # Inactivity timeout remains owned by processes._InactivityClock alongside live stage timing.
    inactivity_run = agents.invoke(
        {"tool": "codex", "model": "test-model"},
        "performance-analyst",
        "Analyze",
        tmp_path,
        tmp_path / "inactivity-output",
        10,
        codex_bin=str(fake_codex),
        inactivity_timeout=0.5,
    )
    assert inactivity_run["status"] == "timed_out"
    assert inactivity_run["timeout_reason"] == "inactivity"
    assert inactivity_run["stage_timing"]["terminal_stage"] == "timed_out_after_model_event"


def test_stream_observer_rejects_stdio_exchange_conflict(tmp_path):
    with pytest.raises(ValueError, match="synchronous stdio exchange"):
        processes.run(
            [sys.executable, "-c", "pass"],
            tmp_path,
            tmp_path / "conflict-output",
            5,
            supervised=True,
            stdio_exchange=lambda _p, _s: None,
            stream_observer=object(),
        )


def test_stage_timing_tracker_handles_claude_antigravity_and_malformed_chunks():
    tracker = agents._StageTimingTracker("claude-code", "task-mcp")
    t0 = tracker.mono_start
    tracker.on_launch(t0 + 0.01)
    # Split multi-byte UTF-8 and JSON line across chunks + malformed + oversized line.
    claude_lines = [
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps({
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "tu_1", "name": "mcp__ergora_task__list"},
                    {"type": "tool_use", "id": "tu_2", "name": "mcp__ergora_task__read"},
                ]
            },
        }),
        json.dumps({
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "tu_1", "is_error": False},
                    {"type": "tool_result", "tool_use_id": "tu_2", "is_error": False},
                ]
            },
        }),
        "not-json-noise-汉字",
        "{" + "a" * (agents._MAX_EVENT_LINE_BYTES + 16) + "}",
        json.dumps({"type": "result", "is_error": False}),
    ]
    payload = ("\n".join(claude_lines) + "\n").encode("utf-8")
    # Feed byte slices cutting across UTF-8 character boundaries.
    cut = payload.index("汉字".encode()) + 1
    tracker.on_output("stdout", payload[:cut], t0 + 0.2)
    tracker.on_output("stdout", payload[cut:], t0 + 0.4)
    tracker.on_exit(t0 + 0.5)
    timing = tracker.finalize({"status": "succeeded", "returncode": 0})
    assert timing["stages"]["first_model_event"]["event_type"] == "system.init"
    assert timing["stages"]["last_successful_read"]["server"] == "ergora_task"
    assert timing["stages"]["last_successful_read"]["tool"] == "read"
    assert timing["events"]["successful_lists"] == 1
    assert timing["events"]["successful_reads"] == 1
    assert timing["events"]["terminal_event"]["type"] == "result"
    assert timing["stages"]["last_output"]["stdout_bytes"] == len(payload)

    agy = agents._StageTimingTracker("antigravity-cli", "native")
    a0 = agy.mono_start
    agy.on_launch(a0 + 0.01)
    agy.on_output("stdout", (json.dumps({"event": "init"}) + "\n").encode(), a0 + 0.05)
    agy.on_output(
        "stdout",
        (json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "read_file", "state": "RUNNING"}}) + "\n").encode(),
        a0 + 0.10,
    )
    agy.on_output(
        "stdout",
        (json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "read_file", "state": "DONE"}}) + "\n").encode(),
        a0 + 0.15,
    )
    agy.on_output(
        "stdout",
        (json.dumps({"event": "step_update", "step_update": {"step_index": 2, "step_type": "tool", "tool_name": "read_file", "state": "ERROR"}}) + "\n").encode(),
        a0 + 0.20,
    )
    agy.on_output("stdout", (json.dumps({"event": "result", "result": {"status": "SUCCESS"}}) + "\n").encode(), a0 + 0.25)
    agy.on_exit(a0 + 0.26)
    agy_timing = agy.finalize({"status": "succeeded", "returncode": 0})
    assert agy_timing["stages"]["first_model_event"]["event_type"] == "init"
    assert agy_timing["stages"]["last_successful_read"]["tool"] == "read_file"
    assert agy_timing["stages"]["last_successful_read"]["item_id"] == "step_1"
    assert agy_timing["events"]["successful_reads"] == 1
    assert agy_timing["events"]["failed_reads"] == 1
    assert agy_timing["events"]["in_progress_reads"] == 0
    assert agy_timing["events"]["terminal_event"]["type"] == "result"

    # Claude single-JSON (--output-format json) records first_model_event and non_error_model_items.
    claude_single = agents._StageTimingTracker("claude-code", "text-only")
    c0 = claude_single.mono_start
    claude_single.on_launch(c0 + 0.01)
    claude_single.on_output("stdout", json.dumps({"type": "result", "is_error": False}).encode(), c0 + 0.1)
    claude_single.on_exit(c0 + 0.12)
    cs_timing = claude_single.finalize({"status": "succeeded", "returncode": 0})
    assert cs_timing["stages"]["first_model_event"]["event_type"] == "result"
    assert cs_timing["events"]["non_error_model_items"] == 1

    # DeepSeek CLI tracks text output so post-model failure is not misclassified as startup_failed.
    dsh = agents._StageTimingTracker("deepseek-cli", "native")
    d0 = dsh.mono_start
    dsh.on_launch(d0 + 0.01)
    dsh.on_output("stdout", (json.dumps({"type": "session"}) + "\n").encode(), d0 + 0.02)
    dsh.on_output("stdout", (json.dumps({"type": "status", "phase": "turn_start"}) + "\n").encode(), d0 + 0.03)
    dsh.on_output("stdout", (json.dumps({"type": "text", "text": "thinking"}) + "\n").encode(), d0 + 0.05)
    dsh.on_output("stdout", (json.dumps({"type": "final", "reason": {"kind": "error"}}) + "\n").encode(), d0 + 0.08)
    dsh.on_exit(d0 + 0.10)
    dsh_timing = dsh.finalize({"status": "failed", "returncode": 1})
    assert dsh_timing["terminal_stage"] == "failed_after_model_event"
    assert dsh_timing["terminal_error"] == "failed_after_model_event: event final (see stdout.txt)"

    # Non-protocol command backend business JSON is not misinterpreted as Codex/Antigravity events.
    cmd = agents._StageTimingTracker("command", "native")
    m0 = cmd.mono_start
    cmd.on_launch(m0 + 0.01)
    cmd.on_output("stdout", (json.dumps({"type": "turn.failed", "event": "init"}) + "\n").encode(), m0 + 0.05)
    cmd.on_exit(m0 + 0.06)
    cmd_timing = cmd.finalize({"status": "succeeded", "returncode": 0})
    assert cmd_timing["stages"]["first_model_event"] is None
    assert cmd_timing["events"]["terminal_event"] is None
    assert cmd_timing["terminal_error"] is None

    # Hostile types (list tool, NaN) and unterminated trailing line stay monotonic and finite-JSON-safe.
    hostile = agents._StageTimingTracker("codex", "task-mcp")
    h0 = hostile.mono_start
    hostile.on_launch(h0 + 0.01)
    hostile.on_output(
        "stdout",
        (
            b'{"type":"item.completed","item":{"type":"mcp_tool_call","server":"ergora_task","tool":["read"],"status":"completed"}}\n'
            b'{"type":"item.completed","item":{"type":"agent_message","score":NaN}}\n'
            b'{"type":"thread.started","thread_id":"01a2353e-311c-7ae1-91bd-826251190fbe"}'
        ),
        h0 + 0.10,
    )
    hostile.on_exit(h0 + 5.10)
    h_timing = hostile.finalize({"status": "timed_out", "returncode": -9})
    assert h_timing["stages"]["first_model_event"]["offset_seconds"] <= h_timing["stages"]["last_output"]["offset_seconds"]
    assert h_timing["silent_tail_seconds"] >= 4.9
    json.dumps(h_timing, allow_nan=False)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_inspect_run_detects_stage_timing_tampering_missing_symlink_and_legacy_records(tmp_path):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="tamper-check")
    fake_codex = _make_fake_codex(
        tmp_path,
        """
import json, sys
from pathlib import Path
out_idx = sys.argv.index("--output-last-message") + 1
Path(sys.argv[out_idx]).write_text(json.dumps({"summary": "ok", "artifacts": {"response": "verified"}}), encoding="utf-8")
sys.stdout.write(json.dumps({"type": "thread.started", "thread_id": "01a2353e-311c-7ae1-91bd-826251190fbe"}) + "\\n")
sys.stdout.write(json.dumps({"type": "turn.completed"}) + "\\n")
sys.stdout.flush()
""",
    )
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10, codex_bin=str(fake_codex))
    artifact = state.root / "runs" / run["id"] / "stage-timing.json"
    original_bytes = artifact.read_bytes()

    # 1. Disk artifact modified -> mismatch.
    artifact.write_bytes(original_bytes + b"\n")
    tampered_disk = run_inspection.inspect_run(state, "demo", run["id"])
    assert tampered_disk["stage_timing"]["available"] is False
    assert tampered_disk["stage_timing"]["state"] == "mismatch"

    # 2. Disk artifact deleted -> missing.
    artifact.unlink()
    missing_disk = run_inspection.inspect_run(state, "demo", run["id"])
    assert missing_disk["stage_timing"]["available"] is False
    assert missing_disk["stage_timing"]["state"] == "missing"

    # 3. Symlink replacement -> invalid (O_NOFOLLOW).
    decoy = tmp_path / "decoy-stage-timing.json"
    decoy.write_bytes(original_bytes)
    artifact.symlink_to(decoy)
    symlink_obs = run_inspection.inspect_run(state, "demo", run["id"])
    assert symlink_obs["stage_timing"]["available"] is False
    assert symlink_obs["stage_timing"]["state"] == "invalid"

    # Restore exact artifact, then tamper SQLite inline copy -> mismatch.
    artifact.unlink()
    artifact.write_bytes(original_bytes)
    altered_run = json.loads(json.dumps(run))
    altered_run["stage_timing"]["terminal_stage"] = "startup_failed"
    with state.connect() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(altered_run), run["id"]))
    tampered_db = run_inspection.inspect_run(state, "demo", run["id"])
    assert tampered_db["stage_timing"]["available"] is False
    assert tampered_db["stage_timing"]["state"] == "mismatch"

    # Stripping stage_timing_sha256 from a launched run -> invalid (fail closed).
    stripped_digest = {k: v for k, v in run.items() if k != "stage_timing_sha256"}
    with state.connect() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(stripped_digest), run["id"]))
    no_digest_obs = run_inspection.inspect_run(state, "demo", run["id"])
    assert no_digest_obs["stage_timing"]["available"] is False
    assert no_digest_obs["stage_timing"]["state"] == "invalid"

    # Stripping stage_timing_sha256 AND forging process_launched=False/pre_launch on a launched run -> still invalid.
    forged_pre = json.loads(json.dumps(stripped_digest))
    forged_pre["stage_timing"]["timing_source"] = "pre_launch"
    forged_pre["stage_timing"]["stages"]["startup"]["process_launched"] = False
    with state.connect() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(forged_pre), run["id"]))
    forged_pre_obs = run_inspection.inspect_run(state, "demo", run["id"])
    assert forged_pre_obs["stage_timing"]["available"] is False
    assert forged_pre_obs["stage_timing"]["state"] == "invalid"

    # Bool schema_version (True == 1) must be rejected by validate_stage_timing.
    bool_ver = json.loads(json.dumps(run["stage_timing"]))
    bool_ver["schema_version"] = True
    with pytest.raises(ValueError, match="Unsupported stage timing"):
        agents.validate_stage_timing(bool_ver)

    # Extra top-level keys (such as forged available/state/sha256/error) must fail closed in both sidecar and pre_launch.
    shadowed = json.loads(json.dumps(run["stage_timing"]))
    shadowed["available"] = False
    shadowed["state"] = "shadowed"
    shadowed_bytes = json.dumps(shadowed, sort_keys=True).encode("utf-8")
    artifact.write_bytes(shadowed_bytes)
    shadowed_run = {**run, "stage_timing": shadowed, "stage_timing_sha256": hashlib.sha256(shadowed_bytes).hexdigest()}
    with state.connect() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(shadowed_run), run["id"]))
    shadowed_obs = run_inspection.inspect_run(state, "demo", run["id"])
    assert shadowed_obs["stage_timing"]["available"] is False
    assert shadowed_obs["stage_timing"]["state"] == "invalid"

    # Unsigned pre_launch with injected top-level keys (sha256/bytes/error) must also fail closed.
    pre_extra = agents.build_pre_launch_stage_timing("codex", "text-only", "failed")
    pre_extra["sha256"] = "0" * 64
    pre_extra["error"] = "forged"
    pre_extra_run = {
        k: v for k, v in run.items()
        if k not in ("stage_timing_sha256", "returncode", "output", "result", "result_sha256")
    }
    pre_extra_run["status"] = "failed"
    pre_extra_run["stage_timing"] = pre_extra
    with state.connect() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(pre_extra_run), run["id"]))
    pre_extra_obs = run_inspection.inspect_run(state, "demo", run["id"])
    assert pre_extra_obs["stage_timing"]["available"] is False
    assert pre_extra_obs["stage_timing"]["state"] == "invalid"

    # Legacy run without stage_timing / stage_timing_sha256 -> not_recorded (backwards-compatible).
    legacy_run = {k: v for k, v in run.items() if k not in ("stage_timing", "stage_timing_sha256")}
    with state.connect() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(legacy_run), run["id"]))
    legacy_obs = run_inspection.inspect_run(state, "demo", run["id"])
    assert legacy_obs["stage_timing"]["available"] is False
    assert legacy_obs["stage_timing"]["state"] == "not_recorded"


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_silent_timeout_before_first_event_and_in_progress_read_tracking(tmp_path, check_silent_tail):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="pre-event-and-inflight")
    silent_codex = _make_fake_codex(tmp_path, "import time\ntime.sleep(10)", name="silent-codex")
    started = time.monotonic()
    run_silent = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=1, codex_bin=str(silent_codex))
    assert run_silent["status"] == "timed_out"
    assert started + 1.0 <= run_silent["deadline_monotonic"] <= time.monotonic()
    st = run_silent["stage_timing"]
    assert st["terminal_stage"] == "timed_out_before_first_event"
    assert st["stages"]["first_model_event"] is None
    assert st["stages"]["last_output"] is None
    check_silent_tail(st)

    inflight_codex = _make_fake_codex(
        tmp_path,
        """
import json, sys, time
sys.stdout.write(json.dumps({"type": "thread.started", "thread_id": "01a2353e-311c-7ae1-91bd-826251190fbe"}) + "\\n")
sys.stdout.write(json.dumps({"type": "turn.started"}) + "\\n")
sys.stdout.write(json.dumps({"type": "item.started", "item": {"id": "item_9", "type": "mcp_tool_call", "server": "ergora_task", "tool": "read", "status": "in_progress"}}) + "\\n")
sys.stdout.flush()
time.sleep(10)
""",
        name="inflight-codex",
    )
    run_inflight = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=1, codex_bin=str(inflight_codex))
    assert run_inflight["status"] == "timed_out"
    inf = run_inflight["stage_timing"]
    assert inf["terminal_stage"] == "timed_out_after_model_event"
    assert inf["stages"]["last_successful_read"] is None
    assert inf["events"]["in_progress_reads"] == 1
    assert inf["events"]["successful_reads"] == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_sidecar_oserror_preserves_original_succeeded_run_and_result(tmp_path, monkeypatch):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="sidecar-fail")
    fake_codex = _make_fake_codex(
        tmp_path,
        """
import json, sys
from pathlib import Path
out_idx = sys.argv.index("--output-last-message") + 1
Path(sys.argv[out_idx]).write_text(json.dumps({"summary": "ok", "artifacts": {"response": "preserved"}}), encoding="utf-8")
sys.stdout.write(json.dumps({"type": "thread.started", "thread_id": "01a2353e-311c-7ae1-91bd-826251190fbe"}) + "\\n")
sys.stdout.write(json.dumps({"type": "turn.started"}) + "\\n")
sys.stdout.write(json.dumps({"type": "turn.completed"}) + "\\n")
sys.stdout.flush()
""",
    )

    def fail_sidecar(_output, _timing):
        raise OSError("simulated disk full on diagnostic sidecar")

    monkeypatch.setattr(agents, "write_stage_timing", fail_sidecar)
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10, codex_bin=str(fake_codex))
    assert run["status"] == "succeeded"
    assert run["returncode"] == 0
    assert run["result_sha256"]
    assert "stage_timing_sha256" not in run
    assert run["stage_timing"]["available"] is False
    assert run["stage_timing"]["state"] == "write_failed"
    assert "simulated disk full" not in run["stage_timing"]["error"]

    # SQLite record must reflect terminal succeeded state (never left as "running").
    with state.connect() as db:
        stored = json.loads(db.execute("SELECT document FROM agent_runs WHERE id=?", (run["id"],)).fetchone()[0])
    assert stored["status"] == "succeeded"
    assert stored["result_sha256"] == run["result_sha256"]

    observed = run_inspection.inspect_run(state, "demo", run["id"])
    assert observed["run"] == run
    assert observed["result"]["available"] is True
    assert observed["result"]["document"]["artifacts"]["response"] == "preserved"
    assert observed["stage_timing"]["available"] is False
    assert observed["stage_timing"]["state"] == "write_failed"


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_noisy_continuous_stdout_flood_cannot_starve_deadline_or_stop(tmp_path):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="stdout-flood")
    flood_codex = _make_fake_codex(
        tmp_path,
        """
import sys
chunk = "A" * 8192 + "\\n"
while True:
    sys.stdout.write(chunk)
    sys.stdout.flush()
""",
        name="flood-codex",
    )
    started = time.monotonic()
    timed = agent_runs.run_input(
        state,
        "demo",
        prepared, mode="text-only",
        timeout=15,
        deadline=started + 0.6,
        codex_bin=str(flood_codex),
    )
    elapsed = time.monotonic() - started
    assert timed["status"] == "timed_out"
    assert elapsed < 3.0

    stop_at = time.monotonic() + 0.4
    cancelled = agent_runs.run_input(
        state,
        "demo",
        prepared, mode="text-only",
        timeout=15,
        deadline=time.monotonic() + 15,
        stop_requested=lambda: time.monotonic() >= stop_at,
        codex_bin=str(flood_codex),
    )
    assert cancelled["status"] == "cancelled"
    assert cancelled["stage_timing"]["terminal_stage"] == "cancelled"


def test_post_run_fallback_preserves_event_order_without_fabricating_durations(tmp_path, monkeypatch):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="fallback-order")
    payload = {"summary": "fallback ok", "artifacts": {"response": "verified"}}

    def mocked_run(argv, cwd, output, *args, **kwargs):
        output.mkdir()
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(payload), encoding="utf-8")
        events = [
            {"type": "thread.started", "thread_id": "01a2353e-311c-7ae1-91bd-826251190fbe"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"id": "item_2", "type": "mcp_tool_call", "server": "ergora_task", "tool": "read", "status": "completed", "error": None}},
            {"type": "turn.completed"},
        ]
        (output / "stdout.txt").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", mocked_run)
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10)
    assert run["status"] == "succeeded"
    timing = run["stage_timing"]
    assert timing["timing_source"] == "post_run_fallback"
    assert timing["stage_durations_available"] is False
    assert timing["duration_seconds"] is None
    assert timing["silent_tail_seconds"] is None
    stages = timing["stages"]
    assert stages["startup"]["offset_seconds"] is None
    assert stages["startup"]["process_launched_offset_seconds"] is None
    assert stages["first_model_event"]["at"] is None
    assert stages["first_model_event"]["offset_seconds"] is None
    assert stages["last_successful_read"]["at"] is None
    assert stages["last_successful_read"]["offset_seconds"] is None
    assert stages["last_output"]["at"] is None
    assert stages["last_output"]["offset_seconds"] is None
    assert stages["structured_result"]["at"] is None
    assert stages["structured_result"]["offset_seconds"] is None
    assert stages["structured_result"]["valid"] is True
    # Provable event sequence order is strictly preserved.
    assert stages["first_model_event"]["sequence_index"] == 1
    assert stages["first_model_event"]["turn_started_sequence_index"] == 2
    assert stages["last_successful_read"]["sequence_index"] == 3
    assert timing["events"]["terminal_event"]["sequence_index"] == 4
    assert stages["last_output"]["sequence_index"] == 4


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
@pytest.mark.parametrize(
    "provider_message",
    [
        "CANARY_PROVIDER_TEXT_TOKEN",
        "workspace routing discovery failed\n\x1b[2J Authorization: Bearer CANARY_PROVIDER_TEXT_TOKEN",
    ],
    ids=["unrecognized-message", "diagnostic-with-untrusted-suffix"],
)
def test_error_summary_never_echoes_raw_stderr_or_provider_free_text(tmp_path, provider_message):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="no-raw-error-echo")
    fake_codex = _make_fake_codex(
        tmp_path,
        f"message = {provider_message!r}\n"
        """
import json, sys
sys.stderr.write("CANARY_RAW_STDERR_SECRET_TOKEN\\n")
sys.stderr.flush()
sys.stdout.write(json.dumps({"type": "thread.started", "thread_id": "01a23531-4acf-71b0-ad88-733873449bf7"}) + "\\n")
sys.stdout.write(json.dumps({"type": "turn.started"}) + "\\n")
sys.stdout.write(json.dumps({"type": "turn.failed", "error": {"message": message}}) + "\\n")
sys.stdout.flush()
raise SystemExit(1)
""",
    )
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10, codex_bin=str(fake_codex))
    sidecar_text = (Path(run["output"]) / "stage-timing.json").read_text(encoding="utf-8")
    assert "CANARY_RAW_STDERR_SECRET_TOKEN" not in sidecar_text
    assert "CANARY_PROVIDER_TEXT_TOKEN" not in sidecar_text
    timing = run["stage_timing"]
    assert timing["terminal_error"] == "startup_failed: event turn.failed (see stdout.txt, stderr.txt)"
    assert timing["error_reference"] == {
        "stage": "startup_failed",
        "event_type": "turn.failed",
        "output_files": ["stdout.txt", "stderr.txt"],
    }


def test_raising_stream_observer_cannot_affect_process_outcome(tmp_path):
    class BrokenObserver:
        def on_launch(self, _mono: float) -> None:
            raise RuntimeError("boom launch")

        def on_output(self, _stream: str, _chunk: bytes, _mono: float) -> None:
            raise RuntimeError("boom output")

        def on_exit(self, _mono: float) -> None:
            raise RuntimeError("boom exit")

    result = processes.run(
        [sys.executable, "-c", "print('hello-preserved')"],
        tmp_path,
        tmp_path / "broken-observer-out",
        10,
        stream_observer=BrokenObserver(),
    )
    assert result["status"] == "succeeded"
    assert result["returncode"] == 0
    assert (tmp_path / "broken-observer-out" / "stdout.txt").read_text(encoding="utf-8").strip() == "hello-preserved"


@pytest.mark.skipif(sys.platform != "linux", reason="Dedicated supervised Linux process owner")
def test_supervised_stdout_writing_grandchild_is_reaped_before_final_drain(tmp_path):
    grandchild = "import sys\nwhile True:\n    sys.stdout.write('G'*4096 + '\\n')\n    sys.stdout.flush()\n"
    child = f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', {grandchild!r}])\ntime.sleep(0.05)\n"
    controller = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from ergora.runtime.process import processes\n"
        "class Obs:\n"
        "    def __init__(self):\n"
        "        self.exited = False\n"
        "    def on_output(self, s, c, m):\n"
        "        pass\n"
        "    def on_exit(self, m):\n"
        "        self.exited = True\n"
        "obs = Obs()\n"
        f"res = processes.run([sys.executable, '-c', {child!r}], Path({str(tmp_path)!r}), Path({str(tmp_path / 'sup-out')!r}), 5, supervised=True, record_lifecycle=True, stream_observer=obs)\n"
        "print(json.dumps({'res': res, 'exited': obs.exited}))\n"
    )
    proc = subprocess.run([sys.executable, "-c", controller], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["res"]["status"] == "succeeded"
    assert parsed["exited"] is True
    cleanup = json.loads((tmp_path / "sup-out" / "process-cleanup.json").read_text(encoding="utf-8"))
    assert cleanup["remaining_children"] == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX chmod/symlink semantics")
def test_pre_launch_stage_timing_isolates_permission_error_and_dangling_symlink(tmp_path):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="prelaunch-perm")
    runs_dir = state.root / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    # 1. Pre-existing dangling stage-timing.json inside a pre-created output dir -> write_failed, still stores failed run.
    fixed_id = "prelaunch-dangling"
    pre_dir = runs_dir / fixed_id
    pre_dir.mkdir()
    (pre_dir / "stage-timing.json").symlink_to(tmp_path / "missing-target.json")
    failed_dangling = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10, run_id=fixed_id)
    assert failed_dangling["status"] == "failed"
    stored = run_inspection.inspect_run(state, "demo", fixed_id)
    assert stored["run"]["status"] == "failed"
    assert stored["run"]["finished"] is not None
    assert stored["stage_timing"]["available"] is False
    assert stored["stage_timing"]["state"] == "write_failed"

    # 2. Unsearchable 0o000 runs root -> PermissionError on BOTH mkdir and output.is_dir() must NOT skip _store().
    locked_id = "prelaunch-locked"
    runs_dir.chmod(0o000)
    try:
        failed_locked = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10, run_id=locked_id)
    finally:
        runs_dir.chmod(0o700)
    assert failed_locked["status"] == "failed"
    stored_locked = run_inspection.inspect_run(state, "demo", locked_id)
    assert stored_locked["run"]["status"] == "failed"
    assert stored_locked["run"]["finished"] is not None
    assert stored_locked["stage_timing"]["available"] is False
    assert stored_locked["stage_timing"]["state"] == "write_failed"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_post_run_fallback_ignores_symlinked_output_and_isolates_read_error(tmp_path, monkeypatch):
    real_out = tmp_path / "real-out"
    real_out.mkdir()
    (real_out / "stdout.txt").write_text('{"type": "turn.started"}\n', encoding="utf-8")
    link_out = tmp_path / "link-out"
    link_out.symlink_to(real_out)

    tracker_link = agents._StageTimingTracker("codex", "text-only")
    agents._backfill_stage_timing(tracker_link, link_out, {"status": "succeeded", "returncode": 0})
    assert tracker_link.stdout_bytes == 0
    assert tracker_link.first_model_event is None

    class BrokenHandle:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self, _n: int) -> bytes:
            raise OSError("simulated read error during fallback")

    monkeypatch.setattr(agents, "_open_regular_readonly", lambda _path: BrokenHandle())
    tracker_err = agents._StageTimingTracker("codex", "text-only")
    agents._backfill_stage_timing(tracker_err, real_out, {"status": "succeeded", "returncode": 0})
    assert tracker_err.stdout_bytes == 0


def test_final_drain_respects_time_budget_under_dense_json_flood(tmp_path):
    flood = "import sys\nline = '{\"type\":\"a\"}\\n' * 1000\nfor _ in range(300):\n    sys.stdout.write(line)\nsys.stdout.flush()\n"
    tracker = agents._StageTimingTracker("codex", "text-only")
    start = time.monotonic()
    result = processes.run(
        [sys.executable, "-c", flood],
        tmp_path,
        tmp_path / "dense-flood",
        10,
        stream_observer=tracker,
    )
    elapsed = time.monotonic() - start
    assert result["status"] == "succeeded"
    assert elapsed < 3.0


def test_tailer_open_failure_degrades_to_post_run_fallback_and_non_protocol_ignores_event_type(tmp_path, monkeypatch):
    state, _, prepared = _prepare_readonly_leaf(tmp_path, name="tailer-fallback")
    fake_codex = _make_fake_codex(
        tmp_path,
        """
import json, sys
from pathlib import Path
out_idx = sys.argv.index("--output-last-message") + 1
Path(sys.argv[out_idx]).write_text(json.dumps({"summary": "ok", "artifacts": {"response": "done"}}), encoding="utf-8")
sys.stdout.write(json.dumps({"type": "thread.started", "thread_id": "01a2353e-311c-7ae1-91bd-826251190fbe"}) + "\\n")
sys.stdout.write(json.dumps({"type": "turn.started"}) + "\\n")
sys.stdout.write(json.dumps({"type": "turn.completed"}) + "\\n")
sys.stdout.flush()
""",
    )
    original_command = agent_backends.CodexBackend.command

    def python_command(backend, request):
        argv, stdin = original_command(backend, request)
        return [sys.executable, *argv], stdin

    def fail_tailer_open(*_args, **_kwargs):
        raise OSError("simulated live tailer open failure")

    monkeypatch.setattr(agent_backends.CodexBackend, "command", python_command)
    monkeypatch.setattr(process_streams, "_OutputTailer", fail_tailer_open)
    run = agent_runs.run_input(state, "demo", prepared, mode="text-only", timeout=10, codex_bin=str(fake_codex))
    assert run["status"] == "succeeded", run.get("error")
    timing = run["stage_timing"]
    assert timing["timing_source"] == "post_run_fallback"
    assert timing["stage_durations_available"] is False
    assert timing["duration_seconds"] is None
    assert timing["events"]["stdout_lines"] == 3

    non_proto = agents._StageTimingTracker("command", "native")
    non_proto.on_launch(non_proto.mono_start + 0.01)
    non_proto.on_output("stdout", b'{"type": "business_secret_event", "event": "custom"}\n', non_proto.mono_start + 0.02)
    non_proto.on_exit(non_proto.mono_start + 0.03)
    finalized = non_proto.finalize({"status": "succeeded", "returncode": 0})
    assert finalized["stages"]["last_output"]["event_type"] is None
    assert finalized["stages"]["first_model_event"] is None


def _tool_update(index, tool, state, **info):
    step = {"step_type": "tool", "step_index": index, "state": state, "tool_name": tool, "tool_info": info}
    return (json.dumps({"event": "step_update", "step_update": step}) + "\n").encode()


@pytest.mark.parametrize(("states", "error", "expected"), [
    (["RUNNING", "DONE"], None, 1),
    (["DONE"], "tool failed", 0),
    (["ERROR"], None, 0),
    (["RUNNING"], None, 0),
    (["DONE", "DONE"], None, 1),
    (["ERROR", "DONE"], None, 0),
])
def test_antigravity_terminal_list_accounting(states, error, expected):
    tracker = agents._StageTimingTracker("antigravity-cli", "native")
    tracker.on_launch(tracker.mono_start)
    for state in states:
        tracker.on_output("stdout", _tool_update(1, "mcp_ergora_task_list", state, error=error), time.monotonic())
    tracker.on_output("stdout", _tool_update(2, "mcp_ergora_task_list_extra", "DONE"), time.monotonic())
    tracker.on_output("stdout", _tool_update(3, "mcp_ergora_task_list", "DONE"), time.monotonic())
    for index, name in enumerate(("read", "grep", "outline", "read_symbol"), start=4):
        tracker.on_output("stdout", _tool_update(index, "mcp_ergora_task_" + name, "DONE"), time.monotonic())
    tracker.on_exit(time.monotonic())
    events = tracker.finalize({"status": "succeeded", "returncode": 0})["events"]
    assert events["successful_lists"] == expected + 1
    assert events["successful_reads"] == 4 and events["failed_reads"] == events["in_progress_reads"] == 0


@pytest.mark.parametrize(("interval", "expected_ticks"), [(None, [1, 4, 5, 8]), (0.01, list(range(1, 9)))])
def test_leaf_heartbeat_coalesces_progress_and_backs_off_idle(tmp_path, monkeypatch, interval, expected_ticks):
    state = State(tmp_path / "home")
    directory = _store.run_dir(state, "b" * 16, create=True)
    support.seed_run(directory)
    tick = 0
    ctx = ExecContext(state, directory, clock=lambda: float(tick), heartbeat_interval_seconds=interval)
    ticket = DispatchTicket(
        {"path": "root/review", "short_path": "review", "role": "reviewer"}, "a" * 32, directory, "d" * 64,
        "Review", 60, 60, 30, "text-only",
        {"binding_override": {"tool": "antigravity-cli"}, "backend_reason": "test", "codex_config": None,
         "allow_provider_switch": False}, 1, "demo", directory.name,
    )
    monitor = _invocation._AttemptMonitor(lambda: False)

    def native(*args, on_progress, **kwargs):
        backend = agent_backends.for_binding({"tool": "antigravity-cli"})
        progress = agents._LiveProgress(tmp_path / ticket.agent_run_id, backend, on_progress)
        tracker = agents._StageTimingTracker("antigravity-cli", "native", progress)
        for i, (tool, status) in enumerate((("list", "DONE"), ("read", "DONE"), ("read", "ERROR"))):
            data = _tool_update(i, "mcp_ergora_task_" + tool, status, filename="private.txt", contents="private-output")
            tracker.on_output("stdout", data, time.monotonic())
        return {"status": "failed", "error": "end of simulated stream"}

    def wait(timeout):
        nonlocal tick
        tick += 1
        if tick == 5:
            monitor.observe({"kind": "stdout", "attempt_id": ticket.agent_run_id,
                             "monotonic_seconds": time.monotonic(), "source": "antigravity-cli"})
        return tick > 8

    monkeypatch.setattr(agent_runs, "run_input", native)
    _invocation._invoke_agent_backend(ctx, ticket, monitor)
    assert not support.events(directory)
    threading = SimpleNamespace(Thread=_invocation.threading.Thread, Event=lambda: SimpleNamespace(wait=wait))
    monkeypatch.setattr(_invocation, "threading", threading)
    _, worker = _invocation._start_heartbeat_worker(ctx, ticket, 0, monitor)
    assert worker is not None
    worker.join(timeout=3)
    assert not worker.is_alive()
    events = support.events(directory)
    assert all(event["event"] == "leaf_heartbeat" for event in events) and "private" not in json.dumps(events)
    details = [event["details"] for event in events]
    assert [row["elapsed_seconds"] for row in details] == expected_ticks
    for row in details:
        assert row["progress_events"] == (6 if row["elapsed_seconds"] < 5 else 7)
        assert row["successful_lists"] == row["successful_reads"] == row["failed_reads"] == 1
        assert row["seconds_since_progress"] >= 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fake codex driver")
def test_persistent_silence_uses_wall_and_preserves_stop_and_operator_cap(tmp_path):
    state, _, source = _prepare_readonly_leaf(tmp_path)
    marker = tmp_path / "silent"
    fake = _make_fake_codex(tmp_path, f"""
import pathlib, sys, time
assert 'model_reasoning_effort="persistent"' in sys.argv
pathlib.Path({str(marker)!r}).touch()
time.sleep(60)
""")
    options: dict = {"mode": "text-only", "codex_bin": str(fake), "effort": "persistent", "model": "gpt-6.3-astra"}
    stopped = agent_runs.run_input(state, "demo", source, **options, stop_requested=marker.exists)
    assert stopped["status"] == "cancelled"
    assert stopped["inactivity_timeout"] == stopped["max_timeout_seconds"] == 86_400
    assert stopped["stage_timing"]["silent_tail_seconds"] is not None
    idle = agent_runs.run_input(state, "demo", source, **options, timeout=7200, inactivity_timeout=1)
    assert idle["status"] == "timed_out" and idle["timeout_reason"] == "inactivity"
    assert idle["inactivity_timeout"] == 1 and idle["stage_timing"]["silent_tail_seconds"] > 0
    wall = agent_runs.run_input(state, "demo", source, **options, timeout=2)
    assert wall["status"] == "timed_out" and wall.get("timeout_reason") != "inactivity"
    assert wall["inactivity_timeout"] == 2 and wall["stage_timing"]["silent_tail_seconds"] > 0
    with pytest.raises(ValueError):
        agent_runs.run_input(state, "demo", source, **options, timeout=86_401)
