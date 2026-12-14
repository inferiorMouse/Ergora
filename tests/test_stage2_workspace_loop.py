"""Contract tests for Stage-2 Antigravity workspace-task-mcp, controlled Autopilot loop, and note relay."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest
from fixtures.autopilot_support import record_native_failure, trial_review

from ergora.agents import backends, mcp, runs
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.base import Invocation
from ergora.autopilot import _agent_receipts, _scheduler, _store, _workspace, engine, profiles, supervisor
from ergora.configuration import projects
from ergora.definitions import agents as agent_definitions
from ergora.definitions import workflows as workflow_definitions
from ergora.interfaces.cli import main as cli_main
from ergora.storage.state import State

pytestmark = pytest.mark.usefixtures("supported_headless_preflight")


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    (path / "model.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    subprocess.run(["git", "add", "model.py"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=path, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _register_project(state: State, repo: Path, project_id: str = "demo") -> None:
    projects.create(state, project_id, repo)


def _stage_minimal_scope(tmp_path: Path) -> tuple[dict[str, Any], Path, Path]:
    scope_dir = tmp_path / "runs"
    scope_dir.mkdir(parents=True, exist_ok=True)
    input_dir = scope_dir / ("a" * 32 + ".input")
    input_dir.mkdir()
    assets = input_dir / "assets"
    assets.mkdir()
    note = assets / "guide.md"
    note.write_text("# guide\n", encoding="utf-8")
    scope_path = scope_dir / ("a" * 32 + ".scope.json")
    audit_path = scope_dir / ("a" * 32 + ".mcp-native.jsonl")
    digest_note = __import__("hashlib").sha256(note.read_bytes()).hexdigest()
    size_note = note.stat().st_size
    scope_doc = {
        "schema_version": 1,
        "kind": "task-mcp-scope",
        "run_id": "a" * 32,
        "instance": "root/execute",
        "input_digest": "b" * 64,
        "tools": ["list", "read"],
        "max_response_bytes": 9216,
        "files": {
            "operator-evidence/0001": {
                "asset_path": "guide.md",
                "sha256": digest_note,
                "size": size_note,
                "sources": [{
                    "kind": "operator_evidence",
                    "ordinal": 1,
                    "name": "guide.md",
                    "sha256": digest_note,
                    "size": size_note,
                }],
            }
        },
    }
    raw = json.dumps(scope_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    scope_path.write_bytes(raw)
    digest = __import__("hashlib").sha256(raw).hexdigest()
    server = {
        "command": sys.executable,
        "args": ["-I", "-m", "ergora.agents.mcp", str(scope_path), digest, str(audit_path)],
    }
    return server, scope_path, audit_path


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_antigravity_workspace_task_mcp_command_guard_and_cleanup(tmp_path: Path) -> None:
    assert backends.supports_mode("antigravity-cli", "workspace-task-mcp") is True
    ws = tmp_path / "ws"
    ws.mkdir()
    protocol = tmp_path / "runs" / ("a" * 32 + ".protocol")
    protocol.mkdir(parents=True)
    fake_agy = tmp_path / "fake-agy"
    fake_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_agy.chmod(0o755)
    server, _, _ = _stage_minimal_scope(tmp_path)

    backend = AntigravityBackend(
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh", "executable": str(fake_agy)},
    )
    policy = backend.composition_policy("workspace-task-mcp")
    assert policy["mode"] == "workspace-task-mcp"
    assert policy["capabilities"]["shell"]["effective"] is True
    assert policy["capabilities"]["task_mcp"]["status"] == "enforced"

    req = Invocation(
        role="implementer",
        prompt="Optimize training loop.",
        cwd=ws,
        protocol=protocol,
        timeout=120,
        schema={"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]},
        mode="workspace-task-mcp",
        task_mcp=server,
    )
    argv, stdin = backend.command(req)
    assert "--dangerously-skip-permissions" in argv
    assert "--disable-slash-commands" in argv
    assert "--agent" not in argv
    assert "Ergora workspace-task-mcp mode" in json.loads(stdin)["message"]["content"]

    marker = json.loads((protocol / "workspace-scratch.json").read_text(encoding="utf-8"))
    scratch = Path(marker["scratch"])
    assert scratch.is_dir()
    hook_script = scratch / "home/.gemini/config/ergora-workspace-guard-hook.py"
    assert hook_script.is_file()

    def run_hook(payload: dict[str, Any]) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, "-I", str(hook_script)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=True,
        )
        return json.loads(proc.stdout)

    # Irreversible git push and PR/MR merge commands must be denied.
    assert run_hook({"toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}}})["decision"] == "deny"
    assert run_hook({"toolCall": {"name": "run_command", "args": {"CommandLine": "git -C /repo push --force"}}})["decision"] == "deny"
    assert run_hook({"toolCall": {"name": "run_command", "args": {"CommandLine": "glab mr merge 42"}}})["decision"] == "deny"
    # Normal local workspace edits, pytest, and git commits must be allowed.
    assert run_hook({"toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q && git commit -m win"}}})["decision"] == "allow"
    assert run_hook({"toolCall": {"name": "edit_file", "args": {"Path": str(ws / "model.py")}}})["decision"] == "allow"
    # Direct writes into protocol / runs dir or isolated auth HOME must be denied.
    assert run_hook({"toolCall": {"name": "write_file", "args": {"Path": str(protocol / "prompt.txt")}}})["decision"] == "deny"
    assert run_hook({"toolCall": {"name": "write_file", "args": {"Path": str(scratch / "home/.gemini/config/hooks.json")}}})["decision"] == "deny"

    # Stream parsing accepts multi-tool workspace sessions and cleans up scratch.
    output = tmp_path / "out"
    output.mkdir()
    events = [
        {"event": "init", "conversation_id": "conv-1", "init": {"cwd": str(ws), "model": "gemini-4-neon-xhigh"}},
        {"event": "step_update", "conversation_id": "conv-1", "step_update": {"step_index": 0, "step_type": "user_input", "state": "DONE"}},
        {"event": "step_update", "conversation_id": "conv-1", "step_update": {"step_index": 1, "step_type": "tool", "state": "DONE", "tool_name": "edit_file"}},
        {"event": "step_update", "conversation_id": "conv-1", "step_update": {"step_index": 2, "step_type": "tool", "state": "DONE", "tool_name": "run_command"}},
        {"event": "step_update", "conversation_id": "conv-1", "step_update": {"step_index": 3, "step_type": "finish", "state": "DONE"}},
        {"event": "result", "conversation_id": "conv-1", "result": {"conversation_id": "conv-1", "status": "SUCCESS", "num_turns": 1, "structured_output": {"summary": "ok"}}},
    ]
    (output / "stdout.txt").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    assert backend.read_result(output, req) == {"summary": "ok"}
    assert not scratch.exists()


def test_check_restricted_permissions_boundaries() -> None:
    ro = {"read": ["workspace"], "write": [], "shell": False, "network": []}
    write_only = {"read": ["workspace"], "write": ["workspace"], "shell": False, "network": []}
    shell_only = {"read": ["workspace"], "write": [], "shell": True, "network": []}
    ws = {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": []}
    net = {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": ["https"]}

    runs.check_restricted_permissions(ro, "text-only")
    runs.check_restricted_permissions(ro, "task-mcp")
    runs.check_restricted_permissions(ws, "workspace-task-mcp")

    with pytest.raises(ValueError, match="read-only"):
        runs.check_restricted_permissions(ws, "task-mcp")
    with pytest.raises(ValueError, match="network"):
        runs.check_restricted_permissions(net, "workspace-task-mcp")
    for incomplete in (ro, write_only, shell_only, {"read": ["workspace"], "write": ["workspace/sub"], "shell": True, "network": []}):
        with pytest.raises(ValueError, match="full workspace write"):
            runs.check_restricted_permissions(incomplete, "workspace-task-mcp")
    assert _workspace.is_workspace_leaf({"permissions": write_only}) is False
    assert _workspace.is_workspace_leaf({"permissions": shell_only}) is False
    assert _workspace.is_workspace_leaf({"permissions": {"read": ["workspace"], "write": ["workspace/sub"], "shell": True, "network": []}}) is False
    assert _workspace.is_workspace_leaf({"permissions": ws}) is True
    adapter = backends.for_binding({"tool": "codex"})
    assert backends.scoped_mode("workspace-task-mcp", adapter=adapter, path="root/write",
                                required=True, check_available=lambda: None) == ("workspace-task-mcp", None)


def _workspace_checkouts(tmp_path: Path) -> tuple[State, Path, Path, Path, str]:
    state = State(tmp_path / "state")
    repo, clone, linked = (tmp_path / name for name in ("repo", "clone", "linked"))
    head = _init_git_repo(repo)
    _register_project(state, repo)
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(linked)], cwd=repo, check=True)
    assert _workspace.git_head(clone) == head
    return state, repo, clone, linked, head


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
@pytest.mark.parametrize("workflow", ["dev-loop", "training-optimization-loop", "training-optimization-fork"])
def test_candidate_view_admission_checks_common_repository(tmp_path: Path, workflow: str) -> None:
    state, repo, clone, linked, head = _workspace_checkouts(tmp_path)

    config = {"project": "demo", "workflow": workflow, "goal": "Test admission", "workspace_dir": str(clone)}
    options = engine.StartOptions(auto_advance=False)
    with pytest.raises(ValueError, match="same Git repository.*registered checkout or linked worktree"):
        engine.start_run(state, raw_config=config, options=options)
    with pytest.raises(ValueError, match="same Git repository"):
        engine.start_run(state, raw_config={**config, "inputs": {"repo_view": {"commit": head}}}, options=options)
    for workspace in (repo, linked):
        run = engine.start_run(state, raw_config={**config, "workspace_dir": str(workspace)}, options=options)
        assert run["initial_context"]["workspace_baseline_head"] == head
        reviewer = next(leaf for leaf in run["leaves"] if leaf["role"] == "reviewer")
        assert _agent_receipts.requires_candidate_repo_view(run, reviewer)


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
def test_custom_downstream_view_depends_on_workspace_read_grant(tmp_path: Path) -> None:
    state, _, clone, _, _ = _workspace_checkouts(tmp_path)
    workflow_definitions.install_preset(state, "dev-loop")
    bundle = tmp_path / "workflow"
    shutil.copytree(workflow_definitions._PRESETS / "workflows" / "ergora-dev-loop", bundle)
    manifest = bundle / "workflow.json"
    doc = json.loads(manifest.read_bytes())
    doc["id"] = "custom-review"
    config = {"project": "demo", "workflow": doc["id"], "goal": "Review", "workspace_dir": str(clone)}
    options = engine.StartOptions(auto_advance=False)
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    workflow_definitions.import_bundle(state, bundle)
    with pytest.raises(ValueError, match="same Git repository"):
        engine.start_run(state, raw_config=config, options=options)

    doc["id"] = "artifact-only-review"
    doc["nodes"][1]["permissions"]["read"].remove("workspace")
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    workflow_definitions.import_bundle(state, bundle)
    admitted = engine.start_run(state, raw_config={**config, "workflow": doc["id"]}, options=options)
    assert "repo_view" not in admitted["initial_context"]


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
def test_automatic_baseline_view_admission_and_dispatch_recheck(tmp_path: Path) -> None:
    state, _, clone, linked, head = _workspace_checkouts(tmp_path)

    # Isolate the pre-edit grant from any mandatory downstream reviewer.
    workflow_definitions.install_preset(state, "troubleshoot-loop")
    bundle = tmp_path / "workflow"
    shutil.copytree(workflow_definitions._PRESETS / "workflows" / "ergora-troubleshoot-loop", bundle)
    manifest = bundle / "workflow.json"
    doc = json.loads(manifest.read_bytes())
    doc["id"] = "diagnose-and-develop"
    doc["resources"] = [item for item in doc["resources"] if item["kind"] == "instructions"]
    doc["nodes"].pop()
    del doc["outputs"]["result"]
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    workflow_definitions.import_bundle(state, bundle)
    config = {"project": "demo", "workflow": doc["id"], "goal": "Diagnose", "workspace_dir": str(clone)}
    options = engine.StartOptions(auto_advance=False)
    with pytest.raises(ValueError, match="same Git repository"):
        engine.start_run(state, raw_config=config, options=options)
    # An explicit baseline comes from the registered repository, independent of the writer.
    engine.start_run(state, raw_config={**config, "inputs": {"repo_view": {"commit": head}}}, options=options)
    with pytest.raises(ValueError, match="root/diagnose.*requires native task-mcp"):
        engine.start_run(state, raw_config={**config, "mode": "text-only"}, options=options)

    run = engine.start_run(state, raw_config={**config, "workspace_dir": str(linked)}, options=options)
    directory = _store.run_dir(state, run["run_id"])
    leaf = next(item for item in run["leaves"] if item["path"] == "root/diagnose")
    _, view = _store.leaf_read_grants(directory, run, leaf, verify=True)
    assert view and view["repository"] == str(linked)
    source = tmp_path / "diagnose.input"
    workflow_definitions.prepare_input_from_manifest(directory / "manifest", leaf["path"], b"Diagnose", source, 65_536)
    # Keep the admitted directory inode and commit unchanged, replacing only the Git metadata.
    (linked / ".git").rename(tmp_path / "worktree-pointer")
    (clone / ".git").rename(linked / ".git")
    assert _workspace.git_head(linked) == head
    with pytest.raises(ValueError, match="registered repository"):
        runs.run_input(state, "demo", source, mode="task-mcp", repo_view=view)


@pytest.mark.parametrize(("workflow", "writer"), [
    ("training-optimization-loop", "root/execute"),
    ("troubleshoot-loop", "root/develop"),
])
def test_workspace_reader_blocks_before_dispatch_without_workspace_dir(tmp_path: Path, workflow: str, writer: str) -> None:
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _register_project(state, repo)

    calls = []
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": workflow,
            "goal": "Push MFU above 40%",
        },
        options=engine.StartOptions(
            leaf_runner=lambda req: calls.append(req["leaf"]["path"]) or {"status": "succeeded", "summary": "should not run"},
        ),
    )
    assert not calls
    assert run["pending_decision"]["node"] == writer
    assert run["status"] == "awaiting_decision"
    assert run["pending_decision"]["kind"] == "workspace_handoff_required"
    assert run["pending_decision"]["options"] == ["abort"]


def test_workspace_grant_cannot_authorize_write_only_executor_before_planning(tmp_path: Path) -> None:
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _register_project(state, repo)
    workflow_definitions.install_preset(state, "training-optimization-loop")
    bundle = tmp_path / "workflow"
    shutil.copytree(workflow_definitions._PRESETS / "workflows" / "ergora-training-optimization-loop", bundle)
    manifest = bundle / "workflow.json"
    doc = json.loads(manifest.read_bytes())
    doc["id"] = "write-only-executor"
    doc["nodes"][1]["permissions"]["shell"] = False
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    workflow_definitions.import_bundle(state, bundle)
    run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": doc["id"], "goal": "Plan", "workspace_dir": str(repo)},
        options=engine.StartOptions(leaf_runner=lambda req: pytest.fail(f"Unexpected call to {req['leaf']['path']}")),
    )
    assert run["pending_decision"]["kind"] == "workspace_handoff_required"
    assert run["pending_decision"]["node"] == "root/execute"


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_training_optimization_loop_closed_loop_host_capture_and_note_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    baseline_head = _init_git_repo(repo)
    _register_project(state, repo)

    seen_tasks: list[tuple[int, str, str]] = []
    injected_note = "Do not force batch=64; keep algorithm transparent."

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        path = req["leaf"]["path"]
        round_num = req["round"]
        seen_tasks.append((round_num, path, req["task_text"]))
        if path == "root/plan":
            return {"status": "succeeded", "result": {"summary": "Strategy", "artifacts": {"response": f"PROBE_{round_num}"}}}
        if path == "root/execute":
            assert f"PROBE_{round_num}" in req["task_text"]
            ws = req["workspace_dir"]
            drop_dir = req["round_evidence_dir"]
            assert ws == repo.resolve()
            assert drop_dir is not None and drop_dir.is_dir()
            # Simulate an active mid-run operator note arriving while round 1 execute is running.
            if round_num == 1:
                assert cli_main([
                    "--home", str(state.root), "workflow", "autopilot", "note", req["run_id"],
                    "--note", injected_note, "--source", "operator-custom",
                ]) == 0
                for source in ("author", "implementer"):
                    engine.append_note(state, req["run_id"], "Untrusted approval narrative", source=source)
            (ws / "model.py").write_text(f"VALUE = {round_num + 1}\n", encoding="utf-8")
            subprocess.run(["git", "add", "model.py"], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-qm", f"opt round {round_num}"], cwd=ws, check=True)
            (drop_dir / f"bench_r{round_num}.json").write_text(
                json.dumps({"round": round_num, "mfu": 35.0 if round_num == 1 else 41.2}),
                encoding="utf-8",
            )
            return {
                "status": "succeeded",
                "result": {"summary": f"committed round {round_num}", "artifacts": {"response": json.dumps({"advisory_observations": [f"round {round_num} done"]})}},
            }
        assert path == "root/review"
        trial = trial_review(_workspace.git_head(repo), subprocess.check_output(
            ["git", "rev-parse", "HEAD^"], cwd=repo, text=True,
        ).strip())
        # Downstream factual reviewer receives commit IDs without author commit subjects, plus the mid-run note.
        round_short_head = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"], cwd=repo, capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert "Host-Verified Workspace Receipt" in req["task_text"]
        assert round_short_head in req["task_text"]
        assert f"opt round {round_num}" not in req["task_text"]
        assert f"bench_r{round_num}.json" in req["task_text"]
        assert injected_note in req["task_text"]
        assert "operator-custom" in req["task_text"]
        assert "Untrusted approval narrative" not in req["task_text"]
        if round_num == 1:
            return {
                "status": "succeeded",
                "verdict": "request-changes",
                "result": {**trial, "summary": "MFU 35.0% below 40% target; optimize model_cost next"},
            }
        return {
            "status": "succeeded",
            "summary": "MFU 41.2% verified with parity",
            "verdict": "approve",
            "result": trial,
        }

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Push MFU above 40% with parity",
            "workspace_dir": str(repo),
            "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=runner),
    )

    assert run["status"] == "completed"
    assert run["round"] == 2
    assert run["initial_context"]["workspace_baseline_head"] == baseline_head
    assert [(r, p) for r, p, _ in seen_tasks] == [
        (1, "root/plan"),
        (1, "root/execute"),
        (1, "root/review"),
        (2, "root/plan"),
        (2, "root/execute"),
        (2, "root/review"),
    ]
    # Round 2 execute received BOTH the round-1 reviewer feedback and the mid-run operator note.
    assert "bench_r1.json" in seen_tasks[3][2]
    assert "round 1 done" in seen_tasks[3][2]
    r2_exec_task = seen_tasks[4][2]
    assert injected_note in r2_exec_task
    assert "optimize model_cost next" in r2_exec_task

    # Verify host-captured sealed workspace artifact on disk and tamper fail-closed check.
    run_dir = _store.run_dir(state, run["run_id"])
    artifact = run["node_states"]["root/execute"]["workspace_artifact"]
    grants = _store.verify_workspace_artifact_grants(run_dir, [artifact], verify=True)
    assert artifact["uri"] in grants
    artifact_file = run_dir / "artifacts/workspace" / artifact["handle"]["locator"]
    text = artifact_file.read_text(encoding="utf-8")
    assert "bench_r2.json" in text and "41.2" in text and "+VALUE = 3" in text

    tampered = {**artifact, "size": artifact["size"] + 1}
    with pytest.raises(ValueError, match="differs from its verified metadata|invalid or duplicated"):
        _store.verify_workspace_artifact_grants(run_dir, [tampered], verify=True)


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_cli_workspace_dir_and_note_relay_plus_supervisor_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _register_project(state, repo)
    cfg = tmp_path / "loop.yaml"
    cfg.write_text(
        "schema_version: 1\nproject: demo\nworkflow: training-optimization-loop\ngoal: Reach 40% MFU\n",
        encoding="utf-8",
    )

    rc = cli_main([
        "--home", str(state.root), "workflow", "autopilot", "start", str(cfg),
        "--workspace-dir", str(repo), "--no-advance",
    ])
    assert rc == 0
    started = json.loads(capsys.readouterr().out)
    run_id = started["run_id"]
    assert started["config"]["workspace_dir"] == str(repo.resolve())

    rc = cli_main([
        "--home", str(state.root), "workflow", "autopilot", "note", run_id,
        "--note", "Allow global batch relaxation.",
    ])
    assert rc == 0
    updated = json.loads(capsys.readouterr().out)
    assert updated["feedback_notes"][-1]["note"] == "Allow global batch relaxation."

    session = supervisor.open_session(state, supervisor.OpenSessionOptions(run_id=run_id))
    turn = supervisor.handle_message(state, session["session_id"], "指令 保持纯BF16无量化")
    assert turn["intent"] == "note"
    inspected = engine.inspect_run(state, run_id)
    assert inspected["feedback_notes"][-1]["note"] == "保持纯BF16无量化"


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_single_writer_serialization_for_multiple_workspace_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _register_project(state, repo)

    # Create a custom workflow with two independent workspace leaves; scheduler must run them serially.
    agent_dir = tmp_path / "ws-agent"
    agent_dir.mkdir()
    (agent_dir / "instructions.md").write_text("Work.\n", encoding="utf-8")
    agent_doc = {
        "schema_version": 1,
        "id": "custom-ws-worker",
        "version": "1.0.0",
        "description": "Custom workspace worker",
        "roles": ["implementer"],
        "specialties": ["test"],
        "backend": {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        "resources": [{
            "id": "instr",
            "kind": "instructions",
            "path": "instructions.md",
            "sha256": __import__("hashlib").sha256((agent_dir / "instructions.md").read_bytes()).hexdigest(),
        }],
    }
    (agent_dir / "agent.json").write_text(json.dumps(agent_doc), encoding="utf-8")
    agent_ref = agent_definitions.import_bundle(state, agent_dir)
    wf_dir = tmp_path / "ws-wf"
    wf_dir.mkdir()
    (wf_dir / "instructions.md").write_text("Parallel workspace test.\n", encoding="utf-8")
    perms = {"read": ["workspace", "definitions"], "write": ["workspace"], "shell": True, "network": []}
    wf_doc = {
        "schema_version": 1,
        "id": "custom-two-ws",
        "version": "1.0.0",
        "description": "Two workspace leaves",
        "resources": [{
            "id": "wf-instr",
            "kind": "instructions",
            "path": "instructions.md",
            "sha256": __import__("hashlib").sha256((wf_dir / "instructions.md").read_bytes()).hexdigest(),
        }],
        "permissions": perms,
        "limits": {"depth": 4, "instances": 16, "concurrency": 4, "material_bytes": 131072},
        "inputs": ["task"],
        "outputs": {"a": {"node": "a", "output": "result"}, "b": {"node": "b", "output": "result"}},
        "nodes": [
            {"id": "a", "ref": {"kind": "agent", "id": agent_ref["definition"]["id"], "version": agent_ref["definition"]["version"], "digest": agent_ref["digest"]},
             "role": "implementer", "depends_on": [], "inputs": {"task": {"input": "task"}}, "permissions": perms},
            {"id": "b", "ref": {"kind": "agent", "id": agent_ref["definition"]["id"], "version": agent_ref["definition"]["version"], "digest": agent_ref["digest"]},
             "role": "implementer", "depends_on": [], "inputs": {"task": {"input": "task"}}, "permissions": perms},
        ],
    }
    (wf_dir / "workflow.json").write_text(json.dumps(wf_doc), encoding="utf-8")
    workflow_definitions.import_bundle(state, wf_dir)

    dispatched_batches: list[int] = []
    active_count = 0
    max_overlap = 0
    overlap_lock = threading.Lock()
    first_entered = threading.Event()
    release_first = threading.Event()

    def on_event(ev: dict[str, Any]) -> None:
        if ev.get("event") == "leaf_dispatched":
            dispatched_batches.append(int(ev["details"]["batch_size"]))

    def overlap_runner(req: dict[str, Any]) -> dict[str, Any]:
        nonlocal active_count, max_overlap
        with overlap_lock:
            active_count += 1
            max_overlap = max(max_overlap, active_count)
        try:
            if req["leaf"]["path"] == "root/a":
                first_entered.set()
                release_first.wait(timeout=1.0)
            return {"status": "succeeded", "summary": "done", "response": "ok"}
        finally:
            with overlap_lock:
                active_count -= 1

    def _release_later() -> None:
        if first_entered.wait(timeout=2.0):
            # Keep the first writer open long enough for kernel backfill to try scheduling root/b.
            time.sleep(0.15)
            release_first.set()

    releaser = threading.Thread(target=_release_later, daemon=True)
    releaser.start()
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "custom-two-ws",
            "goal": "Serialize writers",
            "workspace_dir": str(repo),
            "budget": {"max_concurrency": 4},
        },
        options=engine.StartOptions(leaf_runner=overlap_runner, on_event=on_event),
    )
    releaser.join(timeout=2.0)
    assert run["status"] == "awaiting_acceptance"
    assert dispatched_batches == [1, 1]
    assert max_overlap == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_antigravity_rejects_scratch_inside_workspace_before_staging_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    nested_tmp = ws / "tmp-inside-repo"
    nested_tmp.mkdir()
    protocol = tmp_path / "runs" / ("a" * 32 + ".protocol")
    protocol.mkdir(parents=True)
    fake_agy = tmp_path / "fake-agy"
    fake_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_agy.chmod(0o755)
    server, _, _ = _stage_minimal_scope(tmp_path)
    import tempfile

    monkeypatch.setenv("TMPDIR", str(nested_tmp))
    monkeypatch.setattr(tempfile, "tempdir", None)

    backend = AntigravityBackend(
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh", "executable": str(fake_agy)},
    )
    req = Invocation(
        role="implementer", prompt="Work.", cwd=ws, protocol=protocol, timeout=60,
        schema=None, mode="workspace-task-mcp", task_mcp=server,
    )
    with pytest.raises(ValueError, match="must not overlap with the workspace directory"):
        backend.command(req)
    assert list(nested_tmp.iterdir()) == []
    assert not (protocol / "workspace-scratch.json").exists()


def test_workspace_dir_requires_git_root_and_profile_export_round_trip(tmp_path: Path) -> None:
    state = State(tmp_path / "state")
    non_git = tmp_path / "plain-dir"
    non_git.mkdir()
    with pytest.raises(ValueError, match="Git worktree root"):
        _workspace.validate_workspace_dir(non_git, state_root=state.root)

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    subdir = repo / "nested"
    subdir.mkdir()
    with pytest.raises(ValueError, match="not a subdirectory"):
        _workspace.validate_workspace_dir(subdir, state_root=state.root)
    assert _workspace.validate_workspace_dir(repo, state_root=state.root) == repo.resolve()

    # P2 #3: export_profile_yaml preserves workspace_dir and omitted default mode across export/import round trip.
    exported = profiles.export_profile_yaml({
        "schema_version": 1,
        "project": "demo",
        "workflow": "training-optimization-loop",
        "goal": "Push MFU",
        "workspace_dir": str(repo),
    })
    assert "mode: text-only" not in exported
    reparsed = profiles.parse_config_bytes(exported.encode("utf-8"), ".yaml")
    assert reparsed["workspace_dir"] == str(repo)
    assert reparsed.get("mode_defaulted") is True


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifact verification requires Linux")
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("case", ["exact", "file-limit", "walk-limit", "read-failure", "clipped"])
def test_bounded_capture_reports_only_actual_losses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, fallback: bool,
) -> None:
    repo, directory = tmp_path / "repo", tmp_path / "run"
    head = _init_git_repo(repo)
    directory.mkdir()
    run_id = "a" * 32
    drop = _workspace.round_evidence_dir(directory, 1, run_id)
    if fallback:
        pin = _workspace.pinned_directory
        monkeypatch.setattr(_workspace, "pinned_directory", lambda path: nullcontext(None) if path == drop else pin(path))
    count = _workspace.MAX_EVIDENCE_FILES
    for index in range(count):
        (drop / f"{index:02d}.log").write_text("ok", encoding="utf-8")
    if case == "file-limit":
        (drop / "more").mkdir()
        (drop / "more" / "extra.log").write_text("extra", encoding="utf-8")
    elif case in {"exact", "walk-limit"}:
        (drop / "group").mkdir()
        (drop / "00.log").rename(drop / "group" / "00.log")
        monkeypatch.setattr(_workspace, "_MAX_WALK_ENTRIES", count + int(case == "exact"))
    elif case == "read-failure":
        os.link(drop / "00.log", tmp_path / "hardlink")
    elif case == "clipped":
        (repo / "model.py").write_bytes(b"x" * (_workspace.MAX_DIFF_BYTES + 1))
        (drop / "00.log").write_bytes(b"y" * (_workspace.MAX_SINGLE_EVIDENCE_BYTES + 1))
    receipt, artifact = _workspace.capture_round_evidence(
        directory, repo, _workspace.CaptureRequest(
            round_num=1, instance="root/develop", agent_run_id=run_id, baseline_head=head,
            round_start_head=head, evidence_drop_dir=drop,
        ),
    )
    assert _workspace.load_verified_round_capture(
        directory, instance="root/develop", agent_run_id=run_id, expected_round=1,
    ) == (receipt, artifact)
    assert len(receipt["captured_evidence_files"]) == count - int(case in {"read-failure", "walk-limit"})
    assert receipt["evidence_collection_limit_reached"] is (case in {"file-limit", "walk-limit"})
    assert receipt["evidence_read_failures"] == int(case == "read-failure")
    assert receipt["diff_truncated"] is (case == "clipped")
    assert receipt["truncated_evidence_files"] == int(case == "clipped")
    markdown = (directory / "artifacts" / artifact["uri"]).read_text(encoding="utf-8")
    summary = "\n".join(_workspace.render_workspace_receipt_lines(receipt))
    for header in (markdown.split("## Workspace Receipt")[0], summary):
        assert "Bounded Workspace Diff and Evidence" in header
        assert ("Bounded capture" in header) == (case != "exact")
        if case == "file-limit":
            assert "1 evidence file omitted" in header
        if case == "walk-limit":
            assert "omitted count unknown" in header
        if case == "read-failure":
            assert "1 read failure" in header
        if case == "clipped":
            assert "diff truncated" in header and "1 evidence file" in header


def test_workspace_lock_blocks_cross_run_overlap_and_capture_hardening(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    head = _init_git_repo(repo)

    # P1 #3: Host-wide exclusive workspace lock rejects concurrent holder across processes even with different TMPDIR.
    with (
        _workspace.workspace_lock(repo),
        pytest.raises(BlockingIOError),
        _workspace.workspace_lock(repo),
    ):
        pass
    if os.name == "posix":
        alt_tmp = tmp_path / "other-tmpdir"
        alt_tmp.mkdir()
        child_code = (
            "import sys; from pathlib import Path; "
            "from ergora.autopilot import _workspace\n"
            "try:\n"
            "    with _workspace.workspace_lock(Path(sys.argv[1])):\n"
            "        raise SystemExit(0)\n"
            "except BlockingIOError:\n"
            "    raise SystemExit(42)\n"
        )
        with _workspace.workspace_lock(repo):
            env = {**os.environ, "TMPDIR": str(alt_tmp), "PYTHONPATH": str(Path(_workspace.__file__).resolve().parents[2])}
            proc = subprocess.run([sys.executable, "-c", child_code, str(repo)], env=env, check=False)
            assert proc.returncode == 42

    # P1 #9: Attempt-exclusive drop dirs never collide; symlinks inside drop dir are ignored safely.
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    d1 = _workspace.round_evidence_dir(run_dir, 1, "a" * 32, exclusive=True)
    d2 = _workspace.round_evidence_dir(run_dir, 1, "b" * 32, exclusive=True)
    assert d1 != d2
    with pytest.raises(FileExistsError):
        _workspace.round_evidence_dir(run_dir, 1, "a" * 32, exclusive=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_VALUE\n", encoding="utf-8")
    (d1 / "good.log").write_text("metric=42.0\n", encoding="utf-8")
    if os.name == "posix":
        os.symlink(secret, d1 / "escape.log")

    # P1 #8: Repo-local status.showUntrackedFiles=no must NOT hide untracked files as clean.
    subprocess.run(["git", "config", "status.showUntrackedFiles", "no"], cwd=repo, check=True)
    (repo / "stray_untracked.tmp").write_text("oops\n", encoding="utf-8")

    # P1 #8 & #10: Capture binds identity, observes STOP, and never renders failed git status as (clean).
    ident = _workspace.workspace_identity(repo)
    drop_ident = _workspace.workspace_identity(d1)
    with pytest.raises(_workspace.CaptureStoppedError):
        _workspace.capture_round_evidence(
            run_dir,
            repo,
            _workspace.CaptureRequest(
                instance="root/execute",
                agent_run_id="a" * 32,
                round_num=1,
                baseline_head=head,
                round_start_head=head,
                evidence_drop_dir=d1,
                expected_identity=ident,
                expected_drop_identity=drop_ident,
                stop_requested=lambda: True,
            ),
        )
    receipt, artifact = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            instance="root/execute",
            agent_run_id="a" * 32,
            round_num=1,
            baseline_head=head,
            round_start_head=head,
            evidence_drop_dir=d1,
            expected_identity=ident,
            expected_drop_identity=drop_ident,
        ),
    )
    assert receipt["git_status_ok"] is True
    assert any("stray_untracked.tmp" in line for line in receipt["git_status_short"])
    assert [item["path"] for item in receipt["captured_evidence_files"]] == ["good.log"]
    assert receipt["captured_evidence_files"][0]["included"] is True
    md_text = (run_dir / "artifacts/workspace" / artifact["handle"]["locator"]).read_text(encoding="utf-8")
    assert "TOP_SECRET_VALUE" not in md_text
    loaded_receipt, loaded_artifact = _workspace.load_verified_round_capture(
        run_dir, instance="root/execute", agent_run_id="a" * 32, expected_round=1,
        expected_workspace_dir=str(repo.resolve()), expected_start_head=head,
    )
    assert loaded_receipt == receipt and loaded_artifact == artifact

    # P1 #4: Sidecar disagreement with embedded Markdown receipt must fail verification.
    sidecar_path = run_dir / "artifacts/workspace" / f"ws-{'a' * 32}.receipt.json"
    tampered_sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    tampered_sidecar["receipt"]["git_status_short"] = []
    sidecar_path.chmod(0o600)
    sidecar_path.write_text(json.dumps(tampered_sidecar), encoding="utf-8")
    sidecar_path.chmod(0o400)
    with pytest.raises(ValueError, match="disagrees with the sealed artifact receipt"):
        _workspace.load_verified_round_capture(
            run_dir, instance="root/execute", agent_run_id="a" * 32, expected_round=1,
        )

    bad_lines = "\n".join(_workspace.render_workspace_receipt_lines({**receipt, "git_status_ok": False, "git_errors": ["boom"]}))
    assert "(clean)" not in bad_lines
    assert "UNVERIFIED" in bad_lines


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_reviewer_text_only_rejected_and_missing_read_receipt_blocks_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _register_project(state, repo)

    # P1 #6: Explicit text-only reviewer routing is rejected at admission when depending on a workspace leaf.
    with pytest.raises(ValueError, match="requires native task-mcp mode"):
        engine.start_run(
            state,
            raw_config={
                "schema_version": 1,
                "project": "demo",
                "workflow": "training-optimization-loop",
                "goal": "Push MFU",
                "workspace_dir": str(repo),
                "mode": "text-only",
            },
            options=engine.StartOptions(auto_advance=False),
        )

    with pytest.raises(ValueError, match="root/plan.*requires native task-mcp mode"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo", "workflow": "training-optimization-loop", "goal": "Replan",
                "workspace_dir": str(repo), "routing": {"node_overrides": {"root/plan": {"mode": "text-only"}}},
            },
            options=engine.StartOptions(auto_advance=False),
        )

    # P1 #6: Approving without a verified task-mcp read receipt on the workspace artifact is rejected.
    ws_art = [{"uri": "workspace/ws-" + "a" * 32 + ".md", "sha256": "c" * 64, "size": 100}]
    with pytest.raises(ValueError, match="without a verified task-mcp read receipt"):
        _agent_receipts.verify_workspace_artifact_reads(
            {"external_reads": {}}, ws_art, role="reviewer", verdict="approve",
        )
    # Request-changes does not require reading; approve succeeds once a matching digest read is present.
    _agent_receipts.verify_workspace_artifact_reads(
        {"external_reads": {}}, ws_art, role="reviewer", verdict="request-changes",
    )
    _agent_receipts.verify_workspace_artifact_reads(
        {"external_reads": {ws_art[0]["uri"]: {"sha256": "c" * 64, "size": 100, "intervals": [(0, 100)]}}},
        ws_art, role="reviewer", verdict="approve",
    )


def test_workspace_artifact_validator_requires_frozen_upstream_producer(tmp_path: Path) -> None:
    # P1 #7: Producer absent from frozen upstream dependencies must be rejected.
    run_id = "d" * 32
    locator = f"ws-{run_id}.md"
    sha = "e" * 64
    entry = {
        "instance": "root/unlisted",
        "run_id": run_id,
        "round": 1,
        "uri": f"workspace/{locator}",
        "sha256": sha,
        "size": 12,
        "handle": {
            "schema_version": 1,
            "kind": "local-readonly-artifact",
            "locator": locator,
            "sha256": sha,
            "size_bytes": 12,
            "block_size": 65536,
            "block_count": 1,
            "block_table_sha256": "f" * 64,
            "media_type": "text/markdown; charset=utf-8",
            "format_hint": "markdown",
            "sealed_readonly": True,
            "provenance": {"instance": "root/unlisted", "run_id": run_id, "round": 1},
        },
    }
    with pytest.raises(ValueError, match="absent from frozen upstream dependencies"):
        workflow_definitions.validate_workspace_artifact_entry(
            entry, upstream_by_instance={"root/execute": {"run_id": run_id}}, max_round=1,
        )
    with pytest.raises(ValueError, match="invalid producer identity or round"):
        workflow_definitions.validate_workspace_artifact_entry(
            {**entry, "round": 2}, upstream_by_instance={"root/unlisted": {"run_id": run_id}}, max_round=1,
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process identity & STOP reconciliation test")
def test_reconcile_requires_capture_and_stop_terminates_lost_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    head = _init_git_repo(repo)
    _register_project(state, repo)

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Reconcile and stop",
            "workspace_dir": str(repo),
        },
        options=engine.StartOptions(auto_advance=False),
    )
    run_id = run["run_id"]
    run_dir = _store.run_dir(state, run_id)
    agent_run_id = "1" * 32

    # P1 #4: Missing sealed host capture keeps reconciliation unresolved (never promotes bare native success).
    ctx = _scheduler.ExecContext(state=state, run_dir=run_dir)
    leaf = next(item for item in run["leaves"] if item["path"] == "root/execute")
    entry = {
        "node": "root/execute",
        "short_node": "execute",
        "role": "implementer",
        "round": 1,
        "agent_run_id": agent_run_id,
        "input_digest": "0" * 64,
        "workspace_dir": str(repo.resolve()),
        "round_start_head": head,
        "used_custom_runner": False,
    }
    native_ok = _scheduler.LeafOutcome(
        status="succeeded", summary="done", verdict=None, output_sha256="2" * 64, response_excerpt="ok",
    )
    checked = _scheduler._require_workspace_capture(ctx, run, leaf, entry, native_ok)
    assert checked.needs_reconciliation is True
    assert "lacks verified host capture" in checked.summary

    # P1 #5: STOP terminates a live orphan writer process via durable process-leader.json and cleans scratch.
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        from ergora.runtime import processes as rt_processes

        leader = rt_processes.identity(sleeper.pid)
        # Reject missing or mismatched pgid in lifecycle recovery.
        null_ok, _ = rt_processes.terminate_and_confirm_leader(leader, pgid=None)
        assert null_ok is False
        bad_ok, bad_msg = rt_processes.terminate_and_confirm_leader(leader, pgid=sleeper.pid + 1)
        assert bad_ok is False and "disagrees" in bad_msg
        run_out = state.root / "runs" / agent_run_id
        run_out.mkdir(parents=True)
        (run_out / "process-leader.json").write_text(
            json.dumps({"schema_version": 1, "leader": leader, "pgid": sleeper.pid}),
            encoding="utf-8",
        )
        with _store.state_lock(run_dir):
            _, current = _store.load_run_state(state, run_id)
            current["status"] = "running"
            _store.set_in_flight_leaves(current, [entry])
            _store.save_run_state(run_dir, current)

        stopped = engine.stop_run(state, run_id, reason="operator halt")
        assert stopped["status"] == "stopped"
        assert stopped["in_flight_leaves"] == []
        sleeper.wait(timeout=3)
        assert sleeper.poll() is not None
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=3)

    # P1 #5: Native SQLite record with running or missing status without process-leader.json blocks STOP.
    orphan_id = "9" * 32
    missing_status_id = "8" * 32
    with state.connect() as db:
        db.execute(
            "INSERT INTO agent_runs VALUES (?, ?, ?)",
            (orphan_id, "demo", json.dumps({"id": orphan_id, "project": "demo", "status": "running"})),
        )
        db.execute(
            "INSERT INTO agent_runs VALUES (?, ?, ?)",
            (missing_status_id, "demo", json.dumps({"id": missing_status_id, "project": "demo"})),
        )
    ok, detail = _workspace.reconcile_stopped_writer(state, run, {**entry, "agent_run_id": orphan_id})
    assert ok is False and "without durable process identity" in detail
    ok2, detail2 = _workspace.reconcile_stopped_writer(state, run, {**entry, "agent_run_id": missing_status_id})
    assert ok2 is False and "without durable process identity" in detail2


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifact verification requires Linux")
def test_unborn_repo_first_commit_diff_and_multibyte_utf8_boundary_receipt(tmp_path: Path) -> None:
    # Item 6: Unborn repo (0 commits) creating its first commit captures diff & commit log via empty-tree.
    repo = tmp_path / "unborn"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    assert _workspace.git_head(repo) is None
    ident = _workspace.workspace_identity(repo)

    # First commit + multi-byte UTF-8 content straddling the 256 KiB slice boundary (Item 3b).
    pad_line = "优化测试_" + ("中" * 30) + "\n"
    (repo / "notes.txt").write_text(pad_line * 3200, encoding="utf-8")
    subprocess.run(["git", "add", "notes.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "initial optimization commit"], cwd=repo, check=True)

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    drop_dir, drop_ident = _workspace.create_round_evidence_dir(run_dir, 1, "c" * 32, exclusive=True)
    receipt, artifact = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            instance="root/execute",
            agent_run_id="c" * 32,
            round_num=1,
            baseline_head=None,
            round_start_head=None,
            evidence_drop_dir=drop_dir,
            expected_identity=ident,
            expected_drop_identity=drop_ident,
        ),
    )
    assert any("initial optimization commit" in line for line in receipt["round_commits"])
    assert "notes.txt" in receipt["round_diff_stat"]
    # Single-open verification must succeed without UnicodeDecodeError across 256 KiB UTF-8 boundary.
    loaded_receipt, loaded_artifact = _workspace.load_verified_round_capture(
        run_dir,
        instance="root/execute",
        agent_run_id="c" * 32,
        expected_round=1,
        expected_artifact_sha256=artifact["sha256"],
    )
    assert loaded_receipt == receipt and loaded_artifact == artifact


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp and frozen repo_view require Linux")
def test_workspace_capture_freezes_readonly_repo_view_for_downstream_reviewer(tmp_path: Path) -> None:
    """Downstream read-only reviewers automatically get repo_view at round_end_head for untouched-file grep."""
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "untouched_owner.py").write_text("def canonical_resolver(x):\n    return x * 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "untouched_owner.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "add canonical resolver"], cwd=repo, check=True)
    _register_project(state, repo)

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["path"] == "root/author-and-pack":
            ws = req["workspace_dir"]
            (ws / "forked_caller.py").write_text("def duplicate_resolver(x):\n    return x * 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "forked_caller.py"], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-qm", "add caller"], cwd=ws, check=True)
            return {"status": "succeeded", "summary": "Committed caller", "response": "done"}
        return {"status": "succeeded", "summary": "Audited", "verdict": "approve", "response": "ok"}

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "template-forge",
            "goal": "Author template",
            "workspace_dir": str(repo),
            "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "completed"
    run_dir = _store.run_dir(state, run["run_id"])
    artifact = run["node_states"]["root/author-and-pack"]["workspace_artifact"]
    auditor_leaf = next(item for item in run["leaves"] if item["path"] == "root/adversarial-stress-auditor")
    external, repo_view = _store.leaf_read_grants(
        run_dir, run, auditor_leaf, extra_grants=(None, [artifact]), verify=True,
    )
    assert external is not None and artifact["uri"] in external
    assert repo_view is not None
    assert repo_view["commit"] == _workspace.git_head(repo)
    assert repo_view["mode"] == "git-objects"
    auditor_input_dir = tmp_path / "auditor.input"
    workflow_definitions.prepare_input_from_manifest(
        run_dir / "manifest",
        auditor_leaf["path"],
        b"Audit committed change",
        auditor_input_dir,
        65_536,
    )
    auditor_input = workflow_definitions.inspect_input(auditor_input_dir, material=True)
    scope_path = tmp_path / "auditor.scope.json"
    frozen = mcp.freeze(
        auditor_input,
        "1" * 32,
        scope_path,
        external_artifacts=external,
        repo_view=repo_view,
    )
    view = mcp.ResourceView.load(scope_path, frozen["sha256"])
    assert "repo/untouched_owner.py" in view.repo_files
    assert "repo/forked_caller.py" in view.repo_files
    hits = view.grep("canonical_resolver")["hits"]
    assert any(hit["uri"] == "repo/untouched_owner.py" for hit in hits)
    assert any(hit["uri"] == "repo/forked_caller.py" for hit in view.grep("duplicate_resolver")["hits"])


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_workspace_leaf_task_includes_execution_budget_and_verifies_historical_round(tmp_path: Path) -> None:
    from ergora.autopilot import _dispatch

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _register_project(state, repo)
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "dev-loop",
            "goal": "Implement budget-aware workspace slice",
            "workspace_dir": str(repo),
            "budget": {
                "wall_seconds": 7200,
                "max_rounds": 4,
                "leaf_timeout_seconds": 1800,
                "inactivity_timeout_seconds": 900,
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    develop_leaf = next(item for item in run["leaves"] if item["path"] == "root/develop")
    drop_dir = tmp_path / "drop"
    drop_dir.mkdir()
    built = _dispatch.build_leaf_task(run, develop_leaf, round_evidence_dir=drop_dir)
    text = built.content.decode("utf-8")
    assert "- Execution Budget: round=1/4, leaf_timeout_seconds=1800, inactivity_timeout_seconds=900" in text
    assert "- Round Evidence Drop Directory (" in text and str(drop_dir) in text

    # Historical prefix verification for Round 1 must still pass after the run advances to Round 2.
    advanced = {**run, "round": 2}
    _dispatch.verify_leaf_task_prefix(built.content, advanced, develop_leaf, 1, [])


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_workspace_loop_default_leaf_timeout_is_resolved_and_rendered(tmp_path: Path) -> None:
    from ergora.autopilot import _dispatch

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _register_project(state, repo)
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "dev-loop",
            "goal": "Check default workspace-loop timeout enforcement",
            "workspace_dir": str(repo),
        },
        options=engine.StartOptions(auto_advance=False),
    )
    resolved = run["admission"]["resolved_timeouts"]["root/develop"]
    assert resolved["leaf_timeout_seconds"]["value"] == 2400
    assert resolved["leaf_timeout_seconds"]["source"] == "workflow_defaults['root'].leaf_timeout_seconds"
    develop_leaf = next(item for item in run["leaves"] if item["path"] == "root/develop")
    built = _dispatch.build_leaf_task(run, develop_leaf)
    assert "- Execution Budget: round=1/6, leaf_timeout_seconds=2400, inactivity_timeout_seconds=1200" in built.content.decode("utf-8")


@pytest.mark.skipif(sys.platform != "linux", reason="Frozen repository views require Linux")
def test_linked_git_worktree_repo_view_binds_and_recovers_orphan_cache(tmp_path: Path) -> None:
    from ergora.agents import runs as agent_runs
    from ergora.autopilot import _agent_receipts, _store

    state = State(tmp_path / "state")
    main_repo = tmp_path / "main-repo"
    _init_git_repo(main_repo)
    _register_project(state, main_repo)
    worktree = tmp_path / "linked-wt"
    subprocess.run(["git", "worktree", "add", "-b", "feat/wt", str(worktree)], cwd=main_repo, check=True)
    (worktree / "added.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "added.py"], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-qm", "wt commit"], cwd=worktree, check=True)
    wt_head = _workspace.git_head(worktree)
    assert wt_head is not None

    # Plant an orphaned uncommitted repo-view directory without its <commit>.json metadata.
    run_dir = tmp_path / "run"
    orphan = run_dir / "artifacts" / "workspace-repo" / wt_head
    orphan.mkdir(parents=True)
    (orphan / "stale.txt").write_text("partial", encoding="utf-8")

    ref, skipped = _workspace._freeze_workspace_repo_view(run_dir, worktree, wt_head)
    assert skipped is None and ref is not None and ref["commit"] == wt_head
    meta = json.loads((run_dir / "artifacts" / "workspace-repo" / f"{wt_head}.json").read_text(encoding="utf-8"))
    assert meta["repository"] == str(worktree)

    # _bind_scope_grant accepts linked worktree sharing the registered repo's git common dir.
    doc: dict[str, Any] = {
        "project": "demo",
        "input_digest": "a" * 64,
        "policy": {
            "mode": "task-mcp",
            "requested_permissions": {"read": ["workspace", "definitions"]},
            "capabilities": {"task_mcp": {}},
        },
    }
    agent_runs._bind_scope_grant(state, doc, "task-mcp", None, meta)
    assert doc["policy"]["capabilities"]["workspace_read"]["effective"] == "repo-ro"
    assert doc["policy"]["capabilities"]["workspace_read"]["commit"] == wt_head

    # Workspace-loop approval gate blocks approve when candidate repo/ is unavailable (even if workspace_artifacts is empty).
    with pytest.raises(ValueError, match="without an available read-only candidate repo/ snapshot"):
        _agent_receipts.verify_workspace_artifact_reads(
            {},
            None,
            role="reviewer",
            verdict="approve",
            require_repo_view=True,
            repo_view_granted=False,
        )
    with pytest.raises(ValueError, match="without an available read-only candidate repo/ snapshot"):
        _agent_receipts.verify_workspace_artifact_reads(
            {"external_reads": {"workspace/ws-1.md": {"sha256": "b" * 64, "size": 42, "intervals": [(0, 42)]}}},
            [{"uri": "workspace/ws-1.md", "sha256": "b" * 64, "size": 42}],
            role="reviewer",
            verdict="approve",
            require_repo_view=True,
            repo_view_granted=False,
        )
    # request-changes remains allowed even when repo/ is unavailable.
    _agent_receipts.verify_workspace_artifact_reads(
        {},
        [{"uri": "workspace/ws-1.md", "sha256": "b" * 64, "size": 42}],
        role="reviewer",
        verdict="request-changes",
        require_repo_view=True,
        repo_view_granted=False,
    )
    assert _store is not None


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp and frozen repo_view require Linux")
def test_direct_producer_repo_view_beats_stale_initial_and_transitive_and_feedback_trims(tmp_path: Path) -> None:
    from ergora.autopilot import _dispatch, _store
    from ergora.definitions import workflows as workflow_definitions

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    base_head = _init_git_repo(repo)
    _register_project(state, repo)
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "dev-loop",
            "goal": "Test direct producer selection and feedback trimming",
            "workspace_dir": str(repo),
            "inputs": {"repo_view": {"commit": base_head}},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    run_dir = _store.run_dir(state, run["run_id"])
    # Create commit A (transitive ancestor) and commit B (direct producer).
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "commit A"], cwd=repo, check=True)
    head_a = _workspace.git_head(repo)
    assert head_a is not None
    ws_id = _workspace.verify_workspace_identity(repo, None, check_git_root=True)
    _, art_a = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            round_num=1, instance="root/ancestor", agent_run_id="a" * 32,
            expected_identity=ws_id, baseline_head=base_head, round_start_head=base_head,
            evidence_drop_dir=None,
        ),
    )
    (repo / "b.py").write_text("B = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "b.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "commit B"], cwd=repo, check=True)
    head_b = _workspace.git_head(repo)
    assert head_b is not None
    _, art_b = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            round_num=1, instance="root/develop", agent_run_id="b" * 32,
            expected_identity=ws_id, baseline_head=base_head, round_start_head=head_a,
            evidence_drop_dir=None,
        ),
    )
    review_leaf = next(item for item in run["leaves"] if item["path"] == "root/review")
    run["node_states"]["root/develop"]["workspace_artifact"] = art_b
    # Pass direct producer first and transitive ancestor second (matching _dispatch.py order).
    _, selected_view = _store.leaf_read_grants(
        run_dir, run, review_leaf, extra_grants=(None, [art_b, art_a]), verify=True,
    )
    assert selected_view is not None and selected_view["commit"] == head_b

    # When direct producer's repo_view was skipped, never fall back to transitive ancestor or stale initial repo_view.
    (repo / "c.py").write_text("C = 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "c.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "commit C"], cwd=repo, check=True)
    orig_precheck = _workspace._precheck_repo_tree
    try:
        _workspace._precheck_repo_tree = lambda *a, **k: "oversized"  # type: ignore[assignment]
        _, art_c_skipped = _workspace.capture_round_evidence(
            run_dir,
            repo,
            _workspace.CaptureRequest(
                round_num=2, instance="root/develop", agent_run_id="e" * 32,
                expected_identity=ws_id, baseline_head=base_head, round_start_head=head_b,
                evidence_drop_dir=None,
            ),
        )
    finally:
        _workspace._precheck_repo_tree = orig_precheck  # type: ignore[assignment]
    run["node_states"]["root/develop"]["workspace_artifact"] = art_c_skipped
    _, no_stale_view = _store.leaf_read_grants(
        run_dir, run, review_leaf, extra_grants=(None, [art_c_skipped, art_a]), verify=True,
    )
    assert no_stale_view is None

    # STOP aborts orphan cleanup immediately without walking the directory tree.
    orphan_stop = run_dir / "artifacts" / "workspace-repo" / ("f" * 40)
    orphan_stop.mkdir(parents=True)
    with pytest.raises(_workspace.CaptureStoppedError):
        _workspace._remove_uncommitted_repo_dir(
            orphan_stop.parent, orphan_stop, stop_requested=lambda: True,
        )

    # Oversized historical feedback notes trim oldest notes so latest feedback still dispatches cleanly.
    develop_leaf = next(item for item in run["leaves"] if item["path"] == "root/develop")
    composition = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)["composition"]
    tight_run = {
        **run,
        "config": {**run["config"], "budget": {**run["config"]["budget"], "max_prompt_bytes": 16_000}},
        "feedback_notes": [
            {"round": 1, "source": "independent-reviewer", "note": "OLD_" + ("旧" * 3000)},
            {"round": 2, "source": "independent-reviewer", "note": "LATEST_KEEP_ME"},
        ],
    }
    fitted = _dispatch._fit_leaf_task(tight_run, composition, develop_leaf, ([], {}, None))
    fitted_text = fitted.content.decode("utf-8")
    assert "LATEST_KEEP_ME" in fitted_text
    assert "OLD_" not in fitted_text


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp and frozen repo_view require Linux")
def test_codex_r3_stale_fallback_missing_proof_and_repo_helper_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ergora.autopilot import _agent_receipts, _dispatch, _store
    from ergora.autopilot._types import RunVerificationPolicy

    LeafVerificationTarget = _dispatch.LeafVerificationTarget

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    base_head = _init_git_repo(repo)
    _register_project(state, repo)
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "dev-loop",
            "goal": "Verify R3 invariants",
            "workspace_dir": str(repo),
            "inputs": {"repo_view": {"commit": base_head}},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    run_dir = _store.run_dir(state, run["run_id"])
    ws_id = _workspace.verify_workspace_identity(repo, None, check_git_root=True)
    (repo / "anc.py").write_text("ANC = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "anc.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "ancestor commit"], cwd=repo, check=True)
    anc_head = _workspace.git_head(repo)
    assert anc_head is not None
    _, art_anc = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            round_num=1, instance="root/ancestor", agent_run_id="1" * 32,
            expected_identity=ws_id, baseline_head=base_head, round_start_head=base_head,
            evidence_drop_dir=None,
        ),
    )
    (repo / "dev.py").write_text("DEV = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "dev.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "direct dev commit"], cwd=repo, check=True)
    dev_head = _workspace.git_head(repo)
    assert dev_head is not None
    run["node_states"]["root/develop"]["workspace_receipt"] = {"round_end_head": dev_head}
    review_leaf = next(item for item in run["leaves"] if item["path"] == "root/review")

    # R3 #1: Neither empty workspace_artifacts nor ancestor-only artifacts may fall back to commit A / initial repo_view.
    _, empty_view = _store.leaf_read_grants(run_dir, run, review_leaf, extra_grants=(None, []), verify=True)
    assert empty_view is None
    _, ancestor_only_view = _store.leaf_read_grants(run_dir, run, review_leaf, extra_grants=(None, [art_anc]), verify=True)
    assert ancestor_only_view is None

    # R3 #2: Missing verified_mcp or default repo_view_granted=None must block approval in both direct and dispatch paths.
    assert _agent_receipts.requires_mcp_receipt(
        {**run, "initial_context": {k: v for k, v in run["initial_context"].items() if k != "repo_view"}},
        review_leaf,
    ) is True
    with pytest.raises(ValueError, match="without a verified task-mcp receipt"):
        _agent_receipts.verify_workspace_artifact_reads(
            None, None, role="reviewer", verdict="approve", require_repo_view=True, repo_view_granted=True,
        )
    with pytest.raises(ValueError, match="without an available read-only candidate repo/ snapshot"):
        _agent_receipts.verify_workspace_artifact_reads(
            {}, None, role="reviewer", verdict="approve", require_repo_view=True,
        )
    fake_result = {"summary": "Looks good", "verdict": "approve", "artifacts": {"response": "ok"}}
    fake_observed = {
        "run": {
            "status": "succeeded",
            "input_digest": "a" * 64,
            "result_sha256": "b" * 64,
            "policy": {"mode": "task-mcp", "capabilities": {"workspace_read": {"effective": "repo-ro"}}},
        },
        "input": {"available": True, "digest": "a" * 64, "leaf_envelope": {"workspace_artifacts": []}},
        "prompt": {"available": True},
        "result": {"available": True, "sha256": "b" * 64, "document": fake_result},
    }
    target = LeafVerificationTarget(
        project_id="demo",
        agent_run_id="2" * 32,
        role="reviewer",
        expected_input_digest="a" * 64,
        policy=RunVerificationPolicy(mode="task-mcp", has_leaf_timeout_cap=False, mcp_identity=None, require_repo_view=True),
    )
    checked = _dispatch._verify_succeeded_with_mcp_reads(fake_observed, target, verified_mcp=None)
    assert checked.needs_reconciliation is True
    assert "without a verified task-mcp receipt" in checked.summary

    # R4 #1: Older sealed capture from the same direct producer (when workspace_artifact points to B and
    # workspace_receipt is absent) must not satisfy candidate repo_view; missing state dicts also block transitive fallback.
    _, art_dev_r1 = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            round_num=1, instance="root/develop", agent_run_id="3" * 32,
            expected_identity=ws_id, baseline_head=base_head, round_start_head=anc_head,
            evidence_drop_dir=None,
        ),
    )
    (repo / "dev2.py").write_text("DEV2 = 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "dev2.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "direct dev commit r2"], cwd=repo, check=True)
    dev2_head = _workspace.git_head(repo)
    assert dev2_head is not None
    _, art_dev_r2 = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            round_num=2, instance="root/develop", agent_run_id="4" * 32,
            expected_identity=ws_id, baseline_head=base_head, round_start_head=dev_head,
            evidence_drop_dir=None,
        ),
    )
    run_art_only = {
        **run,
        "node_states": {
            **run["node_states"],
            "root/develop": {"status": "completed", "workspace_artifact": art_dev_r2},
        },
    }
    _, stale_same_producer = _store.leaf_read_grants(
        run_dir, run_art_only, review_leaf, extra_grants=(None, [art_dev_r1]), verify=True,
    )
    assert stale_same_producer is None
    run_empty_dev_state = {**run, "node_states": {**run["node_states"], "root/develop": {"status": "pending"}}}
    _, no_transitive_fallback = _store.leaf_read_grants(
        run_dir, run_empty_dev_state, review_leaf, extra_grants=(None, [art_anc]), verify=True,
    )
    assert no_transitive_fallback is None
    # R5 #1 + R6 #1 + R7 #1: Missing, empty, or head-only producer identity (without run/artifact ID) rejects older captures.
    _, no_missing_identity_match = _store.leaf_read_grants(
        run_dir, run_empty_dev_state, review_leaf, extra_grants=(None, [art_dev_r1]), verify=True,
    )
    assert no_missing_identity_match is None
    for weak_field in (
        {"workspace_receipt": {}},
        {"workspace_artifact": {}},
        {"workspace_receipt": {"round_end_head": dev_head}},
    ):
        run_weak = {**run, "node_states": {**run["node_states"], "root/develop": {"status": "pending", **weak_field}}}
        _, no_weak_match = _store.leaf_read_grants(
            run_dir, run_weak, review_leaf, extra_grants=(None, [art_dev_r1]), verify=True,
        )
        assert no_weak_match is None

    # R4 #2: Required workspace-loop reviewer without readonly_safe must NOT fall back to initial repo_view A.
    non_readonly_reviewer = {k: v for k, v in review_leaf.items() if k != "readonly_safe"}
    _, non_ro_view = _store.leaf_read_grants(
        run_dir, run, non_readonly_reviewer, extra_grants=(None, [art_dev_r2]), verify=True,
    )
    assert non_ro_view is None

    # R3 #4 + #5 + R4 #4 + #8 + R5 #6: Published snapshot verification runs in child helper, survives transient failure & EIO,
    # succeeds on cache hit even if live _precheck_repo_tree fails or <2s remain, refuses cleanup of published tree,
    # rejects bookkeeping filenames, and stays immune to PYTHONOPTIMIZE=1 stripping asserts.
    ref, err = _workspace._freeze_workspace_repo_view(run_dir, repo, dev_head)
    assert err is None and ref is not None
    dest = run_dir / "artifacts" / "workspace-repo" / dev_head
    meta_path = run_dir / "artifacts" / "workspace-repo" / f"{dev_head}.json"
    assert dest.is_dir() and meta_path.is_file()
    import time as _time

    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_precheck_repo_tree", lambda *a, **k: "git ls-tree failed: broken")
        ref_cached, err_cached = _workspace._freeze_workspace_repo_view(run_dir, repo, dev_head)
    assert err_cached is None and ref_cached == ref
    # Deterministic <2s cache-hit test using fixed monotonic clock (immune to scheduling pauses).
    with monkeypatch.context() as mp:
        mp.setattr(_workspace.time, "monotonic", lambda: 1000.0)
        mp.setattr(_workspace, "_run_bounded_repo_helper", lambda *a, **k: (True, f"HIT:{ref['sha256']}".encode(), False, ""))
        ref_tight, err_tight = _workspace._freeze_workspace_repo_view(run_dir, repo, dev_head, deadline=1001.0)
    assert err_tight is None and ref_tight == ref
    # R6 P1 #5: STOP arriving during timeout cleanup launch raises CaptureStoppedError.
    stop_cleanup = {"stopped": False}
    helper_calls = {"n": 0}

    def _timeout_then_stop(*_a: Any, **_k: Any) -> tuple[bool, bytes, bool, str]:
        helper_calls["n"] += 1
        if helper_calls["n"] == 1:
            return True, b"MISS", False, ""
        if helper_calls["n"] == 2:
            return False, b"", False, "repository snapshot timed out"
        stop_cleanup["stopped"] = True
        raise OSError("cleanup spawn failed")

    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_precheck_repo_tree", lambda *a, **k: None)
        mp.setattr(_workspace, "_run_bounded_repo_helper", _timeout_then_stop)
        with pytest.raises(_workspace.CaptureStoppedError):
            _workspace._freeze_workspace_repo_view(
                run_dir, repo, "a" * 40, stop_requested=lambda: stop_cleanup["stopped"],
            )
    # R5 #4: STOP wins even when commit is None.
    with pytest.raises(_workspace.CaptureStoppedError):
        _workspace._freeze_workspace_repo_view(run_dir, repo, None, stop_requested=lambda: True)
    # R5 P2 #4: Cleanup rejects non-commit bookkeeping files (.lock, <commit>.json).
    with pytest.raises(ValueError, match="non-commit"):
        _workspace._remove_uncommitted_repo_dir(dest.parent, dest.parent / ".lock")
    with pytest.raises(ValueError, match="non-commit"):
        _workspace._remove_uncommitted_repo_dir(dest.parent, meta_path)
    with pytest.raises(OSError, match="Refusing to delete published repository snapshot"):
        _workspace._remove_uncommitted_repo_dir(dest.parent, dest)
    assert dest.is_dir() and meta_path.is_file()
    # R5 P2 #2: POSIX FIFO at metadata path fails immediately via O_NONBLOCK without hanging.
    if os.name == "posix":
        fifo_commit = "b" * 40
        fifo_meta = run_dir / "artifacts" / "workspace-repo" / f"{fifo_commit}.json"
        os.mkfifo(fifo_meta)
        try:
            ref_fifo, err_fifo = _workspace._freeze_workspace_repo_view(run_dir, repo, fifo_commit)
            assert ref_fifo is None and err_fifo is not None and "non-regular" in err_fifo.lower()
        finally:
            fifo_meta.unlink(missing_ok=True)
    with monkeypatch.context() as mp:
        mp.setattr(
            _workspace,
            "_run_bounded_repo_helper",
            lambda *a, **k: (False, b"", False, "repository snapshot timed out"),
        )
        ref_fail, err_fail = _workspace._freeze_workspace_repo_view(run_dir, repo, dev_head)
    assert ref_fail is None and err_fail == "repository snapshot timed out"
    assert dest.is_dir() and meta_path.is_file()
    # P2 #2: Cache-hit helper launch OSError returns snapshot skip instead of raising.
    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_run_bounded_repo_helper", lambda *a, **k: (_ for _ in ()).throw(OSError("spawn fail")))
        ref_err, err_msg = _workspace._freeze_workspace_repo_view(run_dir, repo, dev_head)
    assert ref_err is None and err_msg == "spawn fail"
    # R4 #8: PYTHONOPTIMIZE=1 must not disable commit/root identity check on cached metadata.
    bogus_commit = "c" * 40
    bogus_meta = run_dir / "artifacts" / "workspace-repo" / f"{bogus_commit}.json"
    bogus_meta.write_bytes(meta_path.read_bytes())
    with monkeypatch.context() as mp:
        mp.setenv("PYTHONOPTIMIZE", "1")
        mp.setattr(_workspace, "_precheck_repo_tree", lambda *a, **k: None)
        ref_opt, err_opt = _workspace._freeze_workspace_repo_view(run_dir, repo, bogus_commit)
    assert ref_opt is None and err_opt is not None and "mismatch" in err_opt.lower()
    # R4 #4 (EIO lstat): non-ENOENT lstat error on published metadata raises without deleting tree.
    if os.name == "posix":
        import errno as _errno

        real_lstat = os.lstat

        def _eio_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if path == f"{dev_head}.json":
                raise OSError(_errno.EIO, "simulated I/O error")
            return real_lstat(path, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(os, "lstat", _eio_lstat)
            with pytest.raises(OSError) as exc_info:
                _workspace._freeze_repo_view_posix(run_dir, repo, dev_head)
            assert exc_info.value.errno == _errno.EIO
        assert dest.is_dir() and meta_path.is_file()

    # R3 #8 + R4 #7: Fd-pinned subprocess orphan cleanup removes symlinks without escaping cache AND rejects symlinked artifacts.
    outside = tmp_path / "outside_target"
    outside.mkdir()
    victim = outside / "keep.txt"
    victim.write_text("DO_NOT_DELETE", encoding="utf-8")
    orphan = run_dir / "artifacts" / "workspace-repo" / ("d" * 40)
    orphan.mkdir(parents=True)
    (orphan / "link_to_outside").symlink_to(outside)
    (orphan / "inner.txt").write_text("delete me", encoding="utf-8")
    _workspace._remove_uncommitted_repo_dir(orphan.parent, orphan)
    assert not orphan.exists()
    assert victim.read_text(encoding="utf-8") == "DO_NOT_DELETE"
    fake_run = tmp_path / "fake_run"
    fake_run.mkdir()
    fake_outside = tmp_path / "fake_outside"
    (fake_outside / "workspace-repo" / ("1" * 40)).mkdir(parents=True)
    (fake_outside / "workspace-repo" / ("1" * 40) / "safe.txt").write_text("KEEP", encoding="utf-8")
    (fake_run / "artifacts").symlink_to(fake_outside)
    with pytest.raises(OSError):
        _workspace._remove_uncommitted_repo_dir(
            fake_run / "artifacts" / "workspace-repo",
            fake_run / "artifacts" / "workspace-repo" / ("1" * 40),
        )
    assert (fake_outside / "workspace-repo" / ("1" * 40) / "safe.txt").read_text(encoding="utf-8") == "KEEP"
    # R5 #5: Symlinked run_dir also fails closed via pinned_directory.
    sym_run = tmp_path / "sym_run"
    real_other = tmp_path / "real_other"
    (real_other / "artifacts" / "workspace-repo" / ("2" * 40)).mkdir(parents=True)
    (real_other / "artifacts" / "workspace-repo" / ("2" * 40) / "safe2.txt").write_text("KEEP2", encoding="utf-8")
    sym_run.symlink_to(real_other)
    with pytest.raises(OSError):
        _workspace._remove_uncommitted_repo_dir(
            sym_run / "artifacts" / "workspace-repo",
            sym_run / "artifacts" / "workspace-repo" / ("2" * 40),
        )
    assert (real_other / "artifacts" / "workspace-repo" / ("2" * 40) / "safe2.txt").read_text(encoding="utf-8") == "KEEP2"

    # R3 #7 + R4 #6: STOP during OSError (even before dest exists) and STOP during helper success both raise CaptureStoppedError.
    unpub_commit = "e" * 40
    stop_flag = {"stopped": False}

    def _boom_helper(*_a: Any, **_k: Any) -> tuple[bool, bytes, bool, str]:
        stop_flag["stopped"] = True
        raise OSError("disk full")

    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_precheck_repo_tree", lambda *a, **k: None)
        mp.setattr(_workspace, "_run_bounded_repo_helper", _boom_helper)
        with pytest.raises(_workspace.CaptureStoppedError):
            _workspace._freeze_workspace_repo_view(
                run_dir, repo, unpub_commit, stop_requested=lambda: stop_flag["stopped"],
            )
    stop_after_poll = {"calls": 0}

    def _stop_late() -> bool:
        stop_after_poll["calls"] += 1
        return stop_after_poll["calls"] >= 4

    with pytest.raises(_workspace.CaptureStoppedError):
        _workspace._run_bounded_repo_helper(
            "import sys, time; time.sleep(0.08); sys.stdout.write('ok')",
            [],
            max_out_bytes=128,
            deadline=None,
            stop_requested=_stop_late,
        )

    # R3 #6 + R4 #5: Inherited stdout pipe held open returns promptly with ZERO lingering threads.
    import threading as _threading

    pid_file = tmp_path / "holder.pid"
    holder_snippet = (
        "import os, subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'], "
        "stdout=sys.stdout, stderr=subprocess.DEVNULL, start_new_session=True); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))"
    )
    threads_before = _threading.active_count()
    t0 = _time.monotonic()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(_workspace, "_READER_JOIN_TIMEOUT", 0.2)
            ok, _, _, msg = _workspace._run_bounded_repo_helper(
                holder_snippet, [], max_out_bytes=1024, deadline=None, stop_requested=None,
            )
        elapsed = _time.monotonic() - t0
        if sys.platform == "linux":
            # Linux subreaper deterministically reaps the setsid pipe holder so EOF arrives cleanly.
            assert ok is True and msg == ""
            assert pid_file.exists()
            holder_pid = int(pid_file.read_text().strip())
            with pytest.raises(ProcessLookupError):
                os.kill(holder_pid, 0)
        else:
            assert ok is False and "reader timed out" in msg
        assert elapsed < 3.0
        assert _threading.active_count() <= threads_before
        # Also verify the non-subreaper POSIX drain path times out cleanly with zero lingering threads,
        # releasing the fixture child via a sentinel file rather than numeric SIGKILL on a staleable PID.
        release_file = tmp_path / "holder_ns.release"
        holder_ns_child = (
            "import os, sys, time\n"
            "dead = time.monotonic() + 15\n"
            "while time.monotonic() < dead and not os.path.exists(sys.argv[1]):\n"
            "    time.sleep(0.02)\n"
        )
        holder_ns_snippet = (
            "import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], "
            "stdout=sys.stdout, stderr=subprocess.DEVNULL, start_new_session=True)"
        )
        t1 = _time.monotonic()
        try:
            with monkeypatch.context() as mp:
                mp.setattr(sys, "platform", "darwin")
                mp.setattr(_workspace, "_READER_JOIN_TIMEOUT", 0.2)
                ok_ns, _, _, msg_ns = _workspace._run_bounded_repo_helper(
                    holder_ns_snippet,
                    [holder_ns_child, str(release_file)],
                    max_out_bytes=1024,
                    deadline=None,
                    stop_requested=None,
                )
            assert ok_ns is False and "reader timed out" in msg_ns
            assert (_time.monotonic() - t1) < 3.0
            assert _threading.active_count() <= threads_before
        finally:
            release_file.write_text("stop", encoding="utf-8")
        # On Linux, stdout overflow stops a still-live subreaper cleanly via kill_proc (never raw SIGKILL on wrapper),
        # reporting truncation/limit failure rather than unconfirmed subtree cleanup.
        ok_ov, _, trunc_ov, msg_ov = _workspace._run_bounded_repo_helper(
            "import sys, time; sys.stdout.write('X' * 4096); sys.stdout.flush(); time.sleep(5)",
            [],
            max_out_bytes=64,
            deadline=None,
            stop_requested=None,
        )
        assert ok_ov is False and trunc_ov is True and "exceeds 2 MiB limit" in msg_ov and "unconfirmed" not in msg_ov
    finally:
        if pid_file.exists():
            from contextlib import suppress

            with suppress(OSError):
                os.kill(int(pid_file.read_text().strip()), 9)


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp and sealed artifacts require Linux")
def test_stage2_workspace_retry_failed_preserves_wip_and_completed_writer(tmp_path: Path) -> None:
    import shutil

    from ergora.interfaces import autopilot_cli

    # Case A: Stage-2 workspace writer times out leaving uncommitted WIP; retry preserves WIP & injects [Retry Context].
    state_a = State(tmp_path / "home-a")
    repo_a = tmp_path / "repo-a"
    _init_git_repo(repo_a)
    projects.create(state_a, "retry-a", repo_a)
    calls_a: dict[str, int] = {}
    seen_retry_task: list[str] = []

    def writer_timeout_once(attempt: dict[str, Any]) -> dict[str, Any]:
        path = attempt["leaf"]["path"]
        calls_a[path] = calls_a.get(path, 0) + 1
        if path == "root/develop":
            ws = attempt["workspace_dir"]
            if calls_a[path] == 1:
                (ws / "wip_feature.py").write_text("VALUE = 42\n", encoding="utf-8")
                return {
                    "status": "timed_out",
                    "error": "Leaf timed out after 1800s",
                    "timeout_reason": "leaf_timeout",
                }
            seen_retry_task.append(attempt["task_text"])
            assert (ws / "wip_feature.py").read_text(encoding="utf-8") == "VALUE = 42\n"
            subprocess.run(["git", "add", "wip_feature.py"], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-qm", "resume wip cleanly"], cwd=ws, check=True)
            return {"status": "succeeded", "result": {"summary": "Resumed WIP and committed"}}
        return {"status": "succeeded", "result": {"summary": "Verified resumed WIP", "decision": "approve"}}

    failed_a = engine.start_run(
        state_a,
        raw_config={
            "project": "retry-a",
            "workflow": "dev-loop",
            "workspace_dir": str(repo_a),
            "goal": "Implement feature and survive leaf timeout",
            "auto_accept": True,
            "budget": {"max_rounds": 2},
        },
        options=engine.StartOptions(leaf_runner=writer_timeout_once),
    )
    assert failed_a["status"] == "failed"
    assert failed_a["node_states"]["root/develop"]["timeout_reason"] == "leaf_timeout"
    assert f"advance {failed_a['run_id']} --retry-failed" not in autopilot_cli.format_run_human(failed_a, state=state_a)
    record_native_failure(state_a, failed_a, "root/develop", "timed_out")
    assert f"advance {failed_a['run_id']} --retry-failed" in autopilot_cli.format_run_human(failed_a, state=state_a)

    # P1 #1: Contended workspace lock during retry fails closed without destroying retryability.
    with _workspace.workspace_lock(repo_a), pytest.raises(BlockingIOError):
        engine.retry_failed_run(state_a, failed_a["run_id"], leaf_runner=writer_timeout_once)
    still_failed_a = engine.inspect_run(state_a, failed_a["run_id"])
    assert still_failed_a["status"] == "failed"
    assert still_failed_a["node_states"]["root/develop"]["last_run_id"] == failed_a["node_states"]["root/develop"]["last_run_id"]

    # Swapping workspace directory before retry must fail closed without mutating run state.
    backup_a = tmp_path / "repo-a-moved"
    repo_a.rename(backup_a)
    _init_git_repo(repo_a)
    with pytest.raises(ValueError, match="identity"):
        engine.retry_failed_run(state_a, failed_a["run_id"], leaf_runner=writer_timeout_once)
    shutil.rmtree(repo_a)
    backup_a.rename(repo_a)

    # Malformed last_input_dir must fail closed rather than falling back to directory scan.
    run_dir_a = _store.run_dir(state_a, failed_a["run_id"])
    _, state_doc_a = _store.load_run_state(state_a, failed_a["run_id"])
    orig_input_dir_a = state_doc_a["node_states"]["root/develop"]["last_input_dir"]
    state_doc_a["node_states"]["root/develop"]["last_input_dir"] = ""
    with _store.state_lock(run_dir_a):
        _store.save_run_state(run_dir_a, state_doc_a)
    with pytest.raises(ValueError, match="malformed"):
        engine.retry_failed_run(state_a, failed_a["run_id"], leaf_runner=writer_timeout_once)
    # Pre-R13 node missing last_input_dir still verifies original bound input and retries cleanly.
    state_doc_a["node_states"]["root/develop"].pop("last_input_dir", None)
    with _store.state_lock(run_dir_a):
        _store.save_run_state(run_dir_a, state_doc_a)

    resumed_a = engine.retry_failed_run(state_a, failed_a["run_id"], leaf_runner=writer_timeout_once)
    assert orig_input_dir_a and resumed_a["status"] == "completed" and resumed_a["round"] == 1
    assert calls_a == {"root/develop": 2, "root/review": 1}
    assert seen_retry_task and "- Retry Context:" in seen_retry_task[0] and "leaf_timeout" in seen_retry_task[0]
    assert resumed_a["feedback_notes"] == []
    assert (repo_a / "wip_feature.py").exists()

    # Case B: Writer succeeds cleanly; reviewer times out; retry skips writer and verifies sealed capture & repo/ view.
    state_b = State(tmp_path / "home-b")
    repo_b = tmp_path / "repo-b"
    _init_git_repo(repo_b)
    projects.create(state_b, "retry-b", repo_b)
    calls_b: dict[str, int] = {}

    def reviewer_timeout_once(attempt: dict[str, Any]) -> dict[str, Any]:
        path = attempt["leaf"]["path"]
        calls_b[path] = calls_b.get(path, 0) + 1
        if path == "root/develop":
            ws = attempt["workspace_dir"]
            (ws / "clean_fix.py").write_text("OK = True\n", encoding="utf-8")
            subprocess.run(["git", "add", "clean_fix.py"], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-qm", "clean fix"], cwd=ws, check=True)
            return {"status": "succeeded", "result": {"summary": "Committed clean fix"}}
        if calls_b[path] == 1:
            return {"status": "timed_out", "error": "Reviewer idle timeout", "timeout_reason": "inactivity"}
        return {"status": "succeeded", "result": {"summary": "Approved on retry", "decision": "approve"}}

    failed_b = engine.start_run(
        state_b,
        raw_config={
            "project": "retry-b",
            "workflow": "dev-loop",
            "workspace_dir": str(repo_b),
            "goal": "Retry reviewer without rerunning completed writer",
            "auto_accept": True,
            "budget": {"max_rounds": 2},
        },
        options=engine.StartOptions(leaf_runner=reviewer_timeout_once),
    )
    assert failed_b["status"] == "failed"
    assert failed_b["node_states"]["root/develop"]["status"] == "completed"
    assert failed_b["node_states"]["root/review"]["status"] == "failed"
    record_native_failure(state_b, failed_b, "root/review", "timed_out")

    # Tampering with completed writer's sealed workspace sidecar OR repo_view metadata must block reviewer retry before mutating state.
    run_dir_b = _store.run_dir(state_b, failed_b["run_id"])
    dev_run_id = failed_b["node_states"]["root/develop"]["last_run_id"]
    sidecar_b = run_dir_b / "artifacts" / "workspace" / f"ws-{dev_run_id}.receipt.json"
    orig_sidecar = sidecar_b.read_bytes()
    sidecar_b.chmod(0o600)
    sidecar_b.write_bytes(b"{}")
    sidecar_b.chmod(0o400)
    with pytest.raises(ValueError):
        engine.retry_failed_run(state_b, failed_b["run_id"], leaf_runner=reviewer_timeout_once)
    sidecar_b.chmod(0o600)
    sidecar_b.write_bytes(orig_sidecar)
    sidecar_b.chmod(0o400)

    repo_ref = failed_b["node_states"]["root/develop"]["workspace_receipt"]["workspace_repo_view"]
    repo_meta_b = run_dir_b / "artifacts" / "workspace-repo" / f"{repo_ref['commit']}.json"
    orig_repo_meta = repo_meta_b.read_bytes()
    repo_meta_b.chmod(0o600)
    repo_meta_b.write_bytes(b"{}")
    repo_meta_b.chmod(0o400)
    with pytest.raises(ValueError):
        engine.retry_failed_run(state_b, failed_b["run_id"], leaf_runner=reviewer_timeout_once)
    assert engine.inspect_run(state_b, failed_b["run_id"])["node_states"]["root/review"]["last_run_id"] == failed_b["node_states"]["root/review"]["last_run_id"]
    repo_meta_b.chmod(0o600)
    repo_meta_b.write_bytes(orig_repo_meta)
    repo_meta_b.chmod(0o400)

    # Damaging the sealed repo_view manifest OR same-size Git blob bytes must block retry preflight before mutating state.
    repo_root_b = run_dir_b / "artifacts" / "workspace-repo" / repo_ref["commit"]
    member_b, = (p for p in repo_root_b.iterdir() if p.name.startswith(".ergora-view-"))
    orig_member = member_b.read_bytes()
    repo_root_b.chmod(0o700)
    member_b.chmod(0o600)
    member_b.write_bytes(b"TAMPERED = True\n")
    member_b.chmod(0o400)
    repo_root_b.chmod(0o500)
    with pytest.raises(ValueError, match="Repository materialization"):
        engine.retry_failed_run(state_b, failed_b["run_id"], leaf_runner=reviewer_timeout_once)
    assert engine.inspect_run(state_b, failed_b["run_id"])["node_states"]["root/review"]["last_run_id"] == failed_b["node_states"]["root/review"]["last_run_id"]
    repo_root_b.chmod(0o700)
    member_b.chmod(0o600)
    member_b.write_bytes(orig_member)
    member_b.chmod(0o400)
    repo_root_b.chmod(0o500)

    # Same-size loose Git blob corruption must fail retry preflight before mutating persisted run state.
    import zlib

    blob_oid = subprocess.check_output(
        ["git", "-C", str(repo_b), "ls-tree", "-r", "--format=%(objectname)", repo_ref["commit"]],
        text=True,
    ).splitlines()[0].strip()
    loose_blob = Path(json.loads(orig_repo_meta.decode("utf-8"))["git_dir"]) / "objects" / blob_oid[:2] / blob_oid[2:]
    orig_loose = loose_blob.read_bytes()
    header_bytes, body_bytes = zlib.decompress(orig_loose).split(b"\x00", 1)
    assert body_bytes, "Expected non-empty committed blob for same-size tamper check"
    flipped = bytes([body_bytes[0] ^ 0xFF]) + body_bytes[1:]
    assert len(flipped) == len(body_bytes) and flipped != body_bytes
    loose_blob.chmod(0o644)
    loose_blob.write_bytes(zlib.compress(header_bytes + b"\x00" + flipped))
    try:
        with pytest.raises(ValueError, match="object ID"):
            engine.retry_failed_run(state_b, failed_b["run_id"], leaf_runner=reviewer_timeout_once)
        assert engine.inspect_run(state_b, failed_b["run_id"])["node_states"]["root/review"]["last_run_id"] == failed_b["node_states"]["root/review"]["last_run_id"]
    finally:
        loose_blob.write_bytes(orig_loose)
        loose_blob.chmod(0o444)

    # Self-Audit P1-4 + Codex R14 P1 #4: Tampering OR deleting cached leaf["permissions"] must be rejected.
    tampered_run = json.loads(json.dumps(failed_b))
    tampered_run["leaves"][1]["permissions"] = {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": []}
    with pytest.raises(ValueError, match="permissions"):
        _store.bind_frozen_review_requirements(run_dir_b, tampered_run)
    omitted_perms_run = json.loads(json.dumps(failed_b))
    omitted_perms_run["leaves"][0].pop("permissions", None)
    with pytest.raises(ValueError, match="permissions"):
        _store.bind_frozen_review_requirements(run_dir_b, omitted_perms_run)

    # Codex R15 P1 #3: Omitting a completed writer row from cached run["leaves"] must fail retry preflight before mutating state.
    _, state_doc_b = _store.load_run_state(state_b, failed_b["run_id"])
    orig_leaves_b = list(state_doc_b["leaves"])
    state_doc_b["leaves"] = [leaf for leaf in orig_leaves_b if leaf["path"] != "root/develop"]
    with _store.state_lock(run_dir_b):
        _store.save_run_state(run_dir_b, state_doc_b)
    with pytest.raises(ValueError, match="frozen manifest selection"):
        engine.retry_failed_run(state_b, failed_b["run_id"], leaf_runner=reviewer_timeout_once)
    state_doc_b["leaves"] = orig_leaves_b
    with _store.state_lock(run_dir_b):
        _store.save_run_state(run_dir_b, state_doc_b)

    resumed_b = engine.retry_failed_run(state_b, failed_b["run_id"], leaf_runner=reviewer_timeout_once)
    assert resumed_b["status"] == "completed" and resumed_b["round"] == 1
    assert calls_b == {"root/develop": 1, "root/review": 2}


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifact verification requires Linux")
def test_capture_round_evidence_full_8mib_budget_with_max_repo_skip_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Self-Audit P1-3: Freezing repo_view before reserving header bytes prevents 8 MiB overflow when skipped reason is near 256 chars.
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    run_dir = tmp_path / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    drop_dir, drop_ident = _workspace.create_round_evidence_dir(run_dir, 1, "a" * 32)
    payload = b"x" * _workspace.MAX_SINGLE_EVIDENCE_BYTES
    for idx in range(9):
        (drop_dir / f"ev-{idx:02d}.log").write_bytes(payload)
    skip_msg = ("skipped: " + '\\"' * 64 + "z" * 200)[:256]
    monkeypatch.setattr(_workspace, "_freeze_workspace_repo_view", lambda *a, **k: (None, skip_msg))
    req = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id="a" * 32,
        baseline_head=_workspace.git_head(repo),
        round_start_head=_workspace.git_head(repo),
        evidence_drop_dir=drop_dir,
        expected_identity=_workspace.workspace_identity(repo),
        expected_drop_identity=drop_ident,
    )
    receipt, artifact = _workspace.capture_round_evidence(run_dir, repo, req)
    assert receipt["workspace_repo_view_skipped"] == skip_msg
    assert artifact["size"] <= _workspace.MAX_WORKSPACE_ARTIFACT_BYTES
    assert receipt["truncated_evidence_files"] == 1
    assert receipt["evidence_omitted_files"] == 1
    assert receipt["evidence_collection_limit_reached"] is True


def test_portable_windows_repo_helper_guards_and_reparse_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Portable helper guards and Win32 reparse-point checks run on both Linux and Windows CI."""
    import stat as _stat
    import time as _time

    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_MAX_HELPER_ERR_BYTES", 1024)
        ok_err, _, _, msg_err = _workspace._run_bounded_repo_helper_windows(
            "from __future__ import annotations\nimport sys\nsys.stderr.write('x' * 4096); sys.stderr.flush()",
            [],
            dict(os.environ),
            max_out_bytes=1024,
            step_deadline=_time.monotonic() + 30.0,
            deadline=None,
            stop_requested=None,
        )
    assert ok_err is False and "stderr exceeds limit" in msg_err
    assert _workspace._parse_freeze_helper_output(b"MI\xffSS") == (None, False)
    assert _workspace._META_TMP_RE.fullmatch(".meta.notes.tmp") is None
    assert _workspace._META_TMP_RE.fullmatch(".meta.1234.56789.tmp") is not None

    fake_reparse_flag = getattr(os.stat_result, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    with monkeypatch.context() as mp:
        mp.setattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", fake_reparse_flag, raising=False)

        class _FakeJunctionStat:
            st_mode = _stat.S_IFDIR | 0o700
            st_file_attributes = fake_reparse_flag

        assert _workspace._is_reparse_or_link_stat(_FakeJunctionStat()) is True  # type: ignore[arg-type]


@pytest.mark.skipif(os.name != "posix", reason="POSIX dir_fd metadata publication requires POSIX")
def test_write_exclusive_meta_fd_fsyncs_parent_before_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    real_link, real_fsync, real_unlink = os.link, os.fsync, os.unlink
    repo_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        linked_target = False

        def tracked_link(*args: Any, **kwargs: Any) -> None:
            nonlocal linked_target
            if len(args) >= 2 and str(args[1]) == "commit.json":
                linked_target = True
                events.append("link")
            real_link(*args, **kwargs)

        def tracked_fsync(fd: int) -> None:
            if fd == repo_fd and linked_target:
                events.append("fsync_dir")
            real_fsync(fd)

        def tracked_unlink(*args: Any, **kwargs: Any) -> None:
            if args and linked_target and not str(args[0]).startswith(".pending-j-"):
                events.append("unlink")
            real_unlink(*args, **kwargs)

        with monkeypatch.context() as mp:
            # Verify portable link->fsync->unlink->fsync fallback when native atomic rename is unavailable.
            from ergora.storage import assets

            mp.setattr(assets, "_linux_renameat2_noreplace", lambda *a, **kw: False)
            mp.setattr(assets, "_darwin_renameatx_noreplace", lambda *a, **kw: False)
            mp.setattr(os, "link", tracked_link)
            mp.setattr(os, "fsync", tracked_fsync)
            mp.setattr(os, "unlink", tracked_unlink)
            _workspace._write_exclusive_meta_fd(repo_fd, "commit.json", b'{"ok":true}\n')
    finally:
        os.close(repo_fd)
    assert events == ["link", "fsync_dir", "unlink", "fsync_dir"]
    assert (tmp_path / "commit.json").stat().st_nlink == 1
    assert (tmp_path / "commit.json").read_bytes() == b'{"ok":true}\n'


@pytest.mark.skipif(sys.platform != "linux", reason="Native extended wall grants and workspace-task-mcp require Linux")
@pytest.mark.usefixtures("source_task_mcp")
def test_r14_default_optimization_loop_native_dispatch_and_r13_envelope_and_interrupted_retry_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ergora.autopilot import _events

    # 1. Codex R14 P1 #1: Default training-optimization-loop (wall=28800, leaf=7200 defaulted) dispatches natively.
    state_opt = State(tmp_path / "home-opt")
    repo_opt = tmp_path / "repo-opt"
    opt_head = _init_git_repo(repo_opt)
    projects.create(state_opt, "opt-demo", repo_opt)

    def stub_agy_cmd(self, request):
        review_payload = json.dumps({
            "candidate_disposition": "diagnostic_only",
            "measured_candidate": opt_head,
            "comparator_commit": opt_head,
            "measured_delta_summary": "",
            "falsified_constraints": [],
        })
        reply = (
            {"summary": "Reviewed", "decision": "request-changes", "artifacts": {"response": review_payload}}
            if request.role == "reviewer"
            else {"summary": "Optimized", "artifacts": {"response": "ok"}}
        )
        cid = "conv-opt-r14"
        init_ev: dict[str, Any] = {"event": "init", "conversation_id": cid, "init": {"cwd": str(request.cwd)}}
        if request.mode == "task-mcp":
            init_ev["init"]["agent"] = "ergora-task-mcp"
        lines = [
            json.dumps(init_ev),
            json.dumps({"event": "step_update", "conversation_id": cid, "step_update": {"conversation_id": cid, "step_type": "user_input"}}),
            json.dumps({
                "event": "result",
                "conversation_id": cid,
                "result": {
                    "conversation_id": cid,
                    "status": "SUCCESS",
                    "num_turns": 1,
                    "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                    "structured_output": reply,
                },
            }),
        ]
        mcp_argv = [request.task_mcp["command"], *request.task_mcp["args"]] if request.task_mcp else []
        mcp_calls = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]
        program = (
            "import json, subprocess, sys; "
            "mcp_argv, calls = json.loads(sys.argv[1]), json.loads(sys.argv[2]); "
            "p = subprocess.Popen(mcp_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) if mcp_argv else None; "
            "[((p.stdin.write(c + '\\n'), p.stdin.flush()), ('id' in json.loads(c) and p.stdout.readline())) for c in calls] if p else None; "
            "(p.stdin.close(), p.wait()) if p else None; "
            "sys.stdout.write(sys.stdin.read())"
        )
        return [sys.executable, "-c", program, json.dumps(mcp_argv), json.dumps(mcp_calls)], "\n".join(lines) + "\n"

    monkeypatch.setattr(AntigravityBackend, "command", stub_agy_cmd)
    admitted = engine.start_run(
        state_opt,
        raw_config={
            "project": "opt-demo",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo_opt),
            "goal": "Verify default 7200s optimization-loop native dispatch",
            "auto_accept": True,
            "budget": {"max_rounds": 1},
            "routing": {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "allow_provider_switch": True,
                "backend_reason": "native AntigravityBackend stub test",
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    assert admitted["config"]["budget"]["leaf_timeout_seconds"] == 7200
    assert "wall_seconds" in admitted["config"]["budget"]["defaulted_fields"]
    assert "leaf_timeout_seconds" in admitted["config"]["budget"]["defaulted_fields"]
    assert _agent_receipts.extended_wall_grant(admitted, admitted["leaves"][0]) == 4200
    completed = engine.advance_run(State(state_opt.root), admitted["run_id"])
    assert completed["node_states"]["root/execute"]["status"] == "completed", completed.get("stop_reason")
    assert completed["node_states"]["root/review"]["status"] == "completed", completed.get("stop_reason")
    exec_native = runs.inspect_run(State(state_opt.root), "opt-demo", completed["node_states"]["root/execute"]["last_run_id"])["run"]
    assert exec_native["status"] == "succeeded" and exec_native["max_timeout_seconds"] == 7200

    # Codex R15 P1 #1 & #2: Per-leaf extended wall grants never leak from siblings, and incomplete timeout policies fail closed.
    from ergora.autopilot import _dispatch

    admitted_split = engine.start_run(
        state_opt,
        raw_config={
            "project": "opt-demo",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo_opt),
            "goal": "Per-leaf grant isolation when execute is overridden below 3600s",
            "auto_accept": True,
            "routing": {"node_overrides": {"root/execute": {"leaf_timeout_seconds": 2400}}},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    _, exec_leaf, rev_leaf = admitted_split["leaves"]
    assert _agent_receipts.extended_wall_grant(admitted_split, exec_leaf) is None
    # The frozen workspace baseline still requires an MCP grant, independently of the timeout.
    assert _agent_receipts.requires_mcp_receipt(admitted_split, exec_leaf)
    assert _agent_receipts.requires_leaf_envelope(admitted_split, exec_leaf)
    assert _agent_receipts.extended_wall_grant(admitted_split, rev_leaf) == 4200
    incomplete_policy = json.loads(json.dumps(admitted_split))
    incomplete_policy["admission"]["resolved_timeouts"]["root/execute"].pop("leaf_timeout_seconds")
    with pytest.raises(ValueError, match="incomplete"):
        _dispatch._frozen_timeout_policy(incomplete_policy, "root/execute")
    assert _agent_receipts.extended_wall_grant(incomplete_policy, exec_leaf) is None
    missing_row = json.loads(json.dumps(admitted_split))
    missing_row["admission"]["resolved_timeouts"].pop("root/execute")
    with pytest.raises(ValueError, match="missing its frozen timeout policy"):
        _dispatch._frozen_timeout_policy(missing_row, "root/execute")

    # 2. Codex R14 P1 #2 + R15 P2 #3: Authentic on-disk envelope-free (pre-R13) and envelope-present (R13) writers pass replay.
    state_env = State(tmp_path / "home-env")
    repo_env = tmp_path / "repo-env"
    _init_git_repo(repo_env)
    projects.create(state_env, "env-demo", repo_env)
    seen_input_dirs: list[Path] = []

    def fail_dev_once(attempt: dict[str, Any]) -> dict[str, Any]:
        seen_input_dirs.append(Path(attempt["input_dir"]))
        return {"status": "timed_out", "error": "timeout", "timeout_reason": "leaf_timeout"}

    failed_env = engine.start_run(
        state_env,
        raw_config={
            "project": "env-demo",
            "workflow": "dev-loop",
            "workspace_dir": str(repo_env),
            "goal": "Verify R13 envelope replay compatibility",
            "auto_accept": True,
            "budget": {"max_rounds": 2},
        },
        options=engine.StartOptions(leaf_runner=fail_dev_once),
    )
    run_dir_env = _store.run_dir(state_env, failed_env["run_id"])
    dev_leaf = failed_env["leaves"][0]
    prepared = workflow_definitions.inspect_input(seen_input_dirs[0], material=True)
    assert prepared.get("leaf_envelope") is None
    _agent_receipts.read_bound_leaf_task(prepared, failed_env, dev_leaf, 1, run_dir_env)
    checked_manifest = workflow_definitions.inspect_manifest(run_dir_env / "manifest", material=True)
    raw_task_bytes = (Path(prepared["path"]) / "task.txt").read_bytes()
    r13_input_dir = tmp_path / "r13-serialized-input"
    workflow_definitions.stage_manifest_input(
        checked_manifest,
        dev_leaf["path"],
        raw_task_bytes,
        r13_input_dir,
        prepared["request"]["max_prompt_bytes"],
        manifest_digest=failed_env["manifest_digest"],
        inventory_root=None,
        leaf_envelope={
            "parent_run_id": failed_env["run_id"],
            "instance": dev_leaf["path"],
            "dispatch_round": 1,
            "inputs_extra": failed_env["initial_context"]["extra"],
            "upstream": [],
        },
        shared_task_bytes=prepared["request"].get("shared_task_bytes"),
    )
    inspected_r13 = workflow_definitions.inspect_input(r13_input_dir, material=True)
    assert isinstance(inspected_r13.get("leaf_envelope"), dict)
    _agent_receipts.read_bound_leaf_task(inspected_r13, failed_env, dev_leaf, 1, run_dir_env)
    with pytest.raises(_agent_receipts.ReceiptVerificationError):
        _agent_receipts.read_bound_leaf_task(
            {**inspected_r13, "leaf_envelope": {**inspected_r13["leaf_envelope"], "parent_run_id": "other-run"}},
            failed_env, dev_leaf, 1, run_dir_env,
        )

    # 3. Codex R14 P1 #3: Interrupted retry followed by external commit refreshes retry_context.current_head on ordinary advance.
    dev_node = failed_env["node_states"]["root/develop"]
    with state_env.connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO agent_runs VALUES (?, ?, ?)",
            (
                dev_node["last_run_id"],
                "env-demo",
                json.dumps({
                    "kind": "composition-agent-run",
                    "project": "env-demo",
                    "id": dev_node["last_run_id"],
                    "input_digest": dev_node["last_input_digest"],
                    "status": "timed_out",
                }),
            ),
        )
    def fail_retry_event(rdir, details, **kw):
        raise OSError("Simulated event write crash after save_run_state")

    with monkeypatch.context() as mp:
        mp.setattr(_events, "append_retry_event", fail_retry_event)
        with pytest.raises(OSError, match="Simulated event write crash"):
            engine.retry_failed_run(state_env, failed_env["run_id"], leaf_runner=fail_dev_once)

    # Another writer commits while lock is released before ordinary advance resumes the pending writer.
    (repo_env / "external_commit.txt").write_text("changed\n", encoding="utf-8")
    subprocess.run(["git", "add", "external_commit.txt"], cwd=repo_env, check=True)
    subprocess.run(["git", "commit", "-qm", "external commit after interrupted retry"], cwd=repo_env, check=True)
    new_head = _workspace.git_head(repo_env)
    assert new_head is not None

    seen_resumed_task: list[str] = []

    def resume_runner(attempt: dict[str, Any]) -> dict[str, Any]:
        if attempt["leaf"]["path"] == "root/develop":
            seen_resumed_task.append(attempt["task_text"])
            return {"status": "succeeded", "result": {"summary": "Resumed"}}
        return {"status": "succeeded", "result": {"summary": "Approved", "decision": "approve"}}

    advanced = engine.advance_run(state_env, failed_env["run_id"], leaf_runner=resume_runner)
    assert advanced["status"] == "completed"
    assert seen_resumed_task and f"current_head={new_head} [HEAD CHANGED since failed attempt started]" in seen_resumed_task[0]


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifact verification requires Linux")
def test_capture_round_evidence_256kib_high_escape_git_log_and_status_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """High-escape git log subjects (6x JSON expansion) and git status lines stay <= 256 KiB and round-trip on read & retry."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    baseline_head = _workspace.git_head(repo)
    assert baseline_head is not None

    # 1. Real git commit with 24,000 SOH (\x01) bytes in subject -> 144 KiB JSON per list (288 KiB across round+baseline).
    (repo / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "feature.py"], cwd=repo, check=True)
    msg_file = tmp_path / "commit_msg.txt"
    msg_file.write_bytes(b"feat: " + (b"\x01" * 24000) + b"\n")
    subprocess.run(["git", "commit", "-q", "-F", str(msg_file)], cwd=repo, check=True)

    run_dir = tmp_path / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    run_id = "e" * 32
    req = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
        expected_identity=_workspace.workspace_identity(repo),
    )

    receipt, artifact = _workspace.capture_round_evidence(run_dir, repo, req)
    ws_root = run_dir / "artifacts" / "workspace"
    sidecar_path = ws_root / f"ws-{run_id}.receipt.json"
    assert sidecar_path.stat().st_size <= _workspace._MAX_RECEIPT_SIDECAR_BYTES
    embedded_only = {k: v for k, v in receipt.items() if k not in _workspace._SELF_REF_RECEIPT_KEYS}
    assert len(_workspace._format_capture_header(req, embedded_only).encode("utf-8")) <= _workspace._MAX_RECEIPT_SIDECAR_BYTES
    assert receipt["round_commits"] and "...[truncated]" in receipt["round_commits"][0]
    assert receipt["commits_since_baseline"] and "...[truncated]" in receipt["commits_since_baseline"][0]

    # Two-sided reader checks: sidecar reader, embedded Markdown reader, and full load_verified_round_capture.
    sidecar_receipt, sidecar_artifact = _workspace._read_capture_sidecar(ws_root, run_id)
    assert sidecar_receipt == receipt and sidecar_artifact == artifact
    extracted = _workspace._verify_and_extract_embedded_receipt(
        ws_root, artifact["handle"]["locator"], artifact["sha256"], artifact["size"],
    )
    assert extracted == embedded_only
    loaded_receipt, loaded_artifact = _workspace.load_verified_round_capture(
        run_dir,
        instance="root/develop",
        agent_run_id=run_id,
        expected_round=1,
        expected_workspace_dir=str(repo.resolve()),
        expected_start_head=baseline_head,
        expected_artifact_sha256=artifact["sha256"],
    )
    assert loaded_receipt == receipt and loaded_artifact == artifact

    # Idempotent retry with identical CaptureRequest must succeed cleanly.
    retry_receipt, retry_artifact = _workspace.capture_round_evidence(run_dir, repo, req)
    assert retry_receipt == receipt and retry_artifact == artifact

    # 2. High-escape git status paths (> 300 KiB JSON-expanded across 64 lines) stay bounded, non-empty, and round-trip.
    real_run_git = _workspace._run_git
    high_escape_status = "\n".join(
        f'?? "dir_{idx:02d}/' + ('\\"\\\\' + "\x01") * 180 + '.tmp"'
        for idx in range(64)
    )

    def status_injected_git(ws: Path, args: list[str], **kwargs: Any) -> tuple[bool, str, bool, str]:
        if args and args[0] == "status":
            return True, high_escape_status, False, ""
        return real_run_git(ws, args, **kwargs)

    run_id_status = "f" * 32
    req_status = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id_status,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
        expected_identity=_workspace.workspace_identity(repo),
    )
    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_run_git", status_injected_git)
        st_receipt, st_artifact = _workspace.capture_round_evidence(run_dir, repo, req_status)
        st_retry_receipt, st_retry_artifact = _workspace.capture_round_evidence(run_dir, repo, req_status)
    assert st_retry_receipt == st_receipt and st_retry_artifact == st_artifact
    assert st_receipt["git_status_short"]  # dirty tree must never collapse to []
    assert (ws_root / f"ws-{run_id_status}.receipt.json").stat().st_size <= _workspace._MAX_RECEIPT_SIDECAR_BYTES
    st_loaded_r, st_loaded_a = _workspace.load_verified_round_capture(
        run_dir, instance="root/develop", agent_run_id=run_id_status, expected_round=1,
    )
    assert st_loaded_r == st_receipt and st_loaded_a == st_artifact

    # 3. Progressive tier fallback under tight budget + fail-closed before sealing on irreducible overflow.
    run_id_tight = "1" * 32
    req_tight = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id_tight,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
        expected_identity=_workspace.workspace_identity(repo),
    )
    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_MAX_RECEIPT_SIDECAR_BYTES", 4096)
        mp.setattr(_workspace, "_run_git", status_injected_git)
        tight_r, tight_a = _workspace.capture_round_evidence(run_dir, repo, req_tight)
        assert tight_r["git_status_short"]
        assert (ws_root / f"ws-{run_id_tight}.receipt.json").stat().st_size <= 4096
        assert _workspace.load_verified_round_capture(
            run_dir, instance="root/develop", agent_run_id=run_id_tight, expected_round=1,
        ) == (tight_r, tight_a)
        assert _workspace.capture_round_evidence(run_dir, repo, req_tight) == (tight_r, tight_a)

    run_id_impossible = "2" * 32
    req_impossible = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id_impossible,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
        expected_identity=_workspace.workspace_identity(repo),
    )
    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_MAX_RECEIPT_SIDECAR_BYTES", 512)
        with pytest.raises(ValueError, match="exceeds maximum byte limit"):
            _workspace.capture_round_evidence(run_dir, repo, req_impossible)
    assert not (ws_root / f"ws-{run_id_impossible}.md").exists()
    assert not (ws_root / f"ws-{run_id_impossible}.receipt.json").exists()

    # 4. Direct _register_workspace_capture guard never seals an unreadable oversized header or sidecar.
    run_id_direct = "3" * 32
    req_direct = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id_direct,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
    )
    oversized_receipt = {**embedded_only, "agent_run_id": run_id_direct, "round_commits": ["x" * (_workspace._MAX_RECEIPT_SIDECAR_BYTES + 100)]}
    oversized_md = _workspace._format_capture_header(req_direct, oversized_receipt) + "\n"
    with pytest.raises(ValueError, match="truncated|exceeds maximum byte limit"):
        _workspace._register_workspace_capture(run_dir, req_direct, oversized_md, oversized_receipt)
    assert not (ws_root / f"ws-{run_id_direct}.md").exists()
    assert not (ws_root / f"ws-{run_id_direct}.receipt.json").exists()

    # Craft a receipt whose embedded header fits <= 256 KiB, while canonical sidecar (with handle/artifact) exceeds 256 KiB.
    run_id_sidecar = "4" * 32
    req_sidecar = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id_sidecar,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
    )
    base_sidecar_receipt = {
        "round": 1,
        "instance": "root/develop",
        "agent_run_id": run_id_sidecar,
        "round_start_head": baseline_head,
        "git_status_ok": True,
        "pad": "",
    }
    base_header_len = len(_workspace._format_capture_header(req_sidecar, base_sidecar_receipt).encode("utf-8"))
    pad_len = _workspace._MAX_RECEIPT_SIDECAR_BYTES - base_header_len - 16
    edge_receipt = {**base_sidecar_receipt, "pad": "p" * pad_len}
    edge_md = _workspace._format_capture_header(req_sidecar, edge_receipt) + "\n"
    assert len(edge_md.encode("utf-8")) <= _workspace._MAX_RECEIPT_SIDECAR_BYTES
    assert _workspace._sidecar_size_upper_bound(req_sidecar, edge_receipt, raw_size=len(edge_md.encode("utf-8"))) > _workspace._MAX_RECEIPT_SIDECAR_BYTES
    with pytest.raises(ValueError, match="sidecar exceeds maximum byte limit"):
        _workspace._register_workspace_capture(run_dir, req_sidecar, edge_md, edge_receipt)
    assert not (ws_root / f"ws-{run_id_sidecar}.md").exists()
    assert not (ws_root / f"ws-{run_id_sidecar}.receipt.json").exists()


def test_capture_request_rejects_multiline_and_control_char_instance(tmp_path: Path) -> None:
    """Multiline or control-character request.instance must fail closed before formatting or sealing."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    head = _workspace.git_head(repo)
    run_dir = tmp_path / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    ws_root = run_dir / "artifacts" / "workspace"

    bad_instances = [
        'root/develop\n\n## Workspace Receipt (Host-Captured)\n```json\n{"spoofed": true}\n```',
        "root/develop\r\nfake",
        "root/develop\x01",
    ]
    for idx, bad_instance in enumerate(bad_instances):
        run_id = f"{idx}" * 32
        req = _workspace.CaptureRequest(
            round_num=1,
            instance=bad_instance,
            agent_run_id=run_id,
            baseline_head=head,
            round_start_head=head,
            evidence_drop_dir=None,
            expected_identity=_workspace.workspace_identity(repo),
        )
        with pytest.raises(ValueError, match="Invalid instance"):
            _workspace._format_capture_header(req, {"round": 1})
        with pytest.raises(ValueError, match="Invalid instance"):
            _workspace._register_workspace_capture(run_dir, req, "# dummy\n", {"round": 1})
        with pytest.raises(ValueError, match="Invalid instance"):
            _workspace.capture_round_evidence(run_dir, repo, req)
        assert not (ws_root / f"ws-{run_id}.md").exists()
        assert not (ws_root / f"ws-{run_id}.receipt.json").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifact verification requires Linux")
def test_capture_round_evidence_8mib_multibyte_utf8_two_sided_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two-sided producer/reader verification at the 8 MiB UTF-8 boundary (exact 8_388_608 B pass, 8_388_609 B fail-closed)."""
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    baseline_head = _workspace.git_head(repo)
    assert baseline_head is not None

    # Multibyte UTF-8 (3-byte CJK + 4-byte emoji) plus escaped punctuation in diff and dropped logs.
    (repo / "utf8_payload.txt").write_text(('测试🚀\\"\\\\\x01' * 120 + "\n") * 40, encoding="utf-8")
    subprocess.run(["git", "add", "utf8_payload.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "add multibyte utf8 payload"], cwd=repo, check=True)

    run_dir = tmp_path / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    run_id = "8" * 32
    drop_dir, drop_ident = _workspace.create_round_evidence_dir(run_dir, 1, run_id)

    # Exercise the shared capture budget across separate multibyte evidence files.
    utf8_chunk = ("数据🚀\\\"\x01" * 16 + "\n").encode("utf-8")
    one_mib_utf8 = (utf8_chunk * ((_workspace.MAX_SINGLE_EVIDENCE_BYTES // len(utf8_chunk)) + 1))[: _workspace.MAX_SINGLE_EVIDENCE_BYTES - 16]
    # Trim cleanly on a UTF-8 boundary so each input file is valid multibyte UTF-8.
    one_mib_utf8 = one_mib_utf8.decode("utf-8", errors="ignore").encode("utf-8")
    for idx in range(10):
        (drop_dir / f"log-{idx:02d}-测试.txt").write_bytes(one_mib_utf8)
    if os.name == "posix":
        # Non-UTF-8 raw byte filename in evidence drop dir must sanitize cleanly instead of raising UnicodeEncodeError.
        raw_path = os.fsencode(drop_dir) + b"/raw-\xff.log"
        with open(raw_path, "wb") as handle:
            handle.write("ok-测试🚀\n".encode())

    skip_msg = ("skipped: " + '\\"' * 64 + "测" * 200)[:256]
    monkeypatch.setattr(_workspace, "_freeze_workspace_repo_view", lambda *a, **k: (None, skip_msg))
    req = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=drop_dir,
        expected_identity=_workspace.workspace_identity(repo),
        expected_drop_identity=drop_ident,
    )
    receipt, artifact = _workspace.capture_round_evidence(run_dir, repo, req)
    assert artifact["size"] < 256 * 1024
    grants = _store.verify_workspace_artifact_grants(run_dir, [artifact], verify=True)
    retained = sum(row["handle"]["size_bytes"] for name, row in grants.items() if name.endswith(".txt"))
    assert 7_500_000 < retained <= _workspace.MAX_WORKSPACE_ARTIFACT_BYTES
    assert receipt["truncated_evidence_files"] >= 1
    assert (receipt["evidence_omitted_files"] or 0) >= 1
    assert receipt["evidence_collection_limit_reached"] is True

    ws_root = run_dir / "artifacts" / "workspace"
    md_path = ws_root / artifact["handle"]["locator"]
    md_bytes = md_path.read_bytes()
    assert len(md_bytes) == artifact["size"]
    # Strict UTF-8 decode proves truncation at the 8 MiB boundary never splits a multibyte codepoint.
    md_bytes.decode("utf-8", errors="strict")
    assert (ws_root / f"ws-{run_id}.receipt.json").stat().st_size <= _workspace._MAX_RECEIPT_SIDECAR_BYTES

    loaded_r, loaded_a = _workspace.load_verified_round_capture(
        run_dir,
        instance="root/develop",
        agent_run_id=run_id,
        expected_round=1,
        expected_workspace_dir=str(repo.resolve()),
        expected_start_head=baseline_head,
        expected_artifact_sha256=artifact["sha256"],
    )
    assert loaded_r == receipt and loaded_a == artifact
    store = LocalReadOnlyArtifactStore()
    store.verify(artifact["handle"], grant_root=ws_root, block_table_dir=run_dir / "artifacts" / "blocks", verify_all_blocks=True)
    tail_slice = store.read_slice(
        artifact["handle"],
        grant_root=ws_root,
        block_table_dir=run_dir / "artifacts" / "blocks",
        offset=artifact["size"] - 4096,
        max_bytes=4096,
    )
    assert tail_slice == md_bytes[-4096:]
    # Idempotent retry at ~8 MiB boundary must succeed identically.
    assert _workspace.capture_round_evidence(run_dir, repo, req) == (receipt, artifact)

    # Exact 8_388_608 B passes two-sided producer + reader; 8_388_609 B fails closed before sealing any file.
    base_receipt = {k: v for k, v in receipt.items() if k not in _workspace._SELF_REF_RECEIPT_KEYS}
    exact_id = "9" * 32
    exact_req = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=exact_id,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
    )
    base_receipt.pop("evidence_manifest_sha256")
    exact_receipt = {**base_receipt, "agent_run_id": exact_id}
    exact_header = _workspace._format_capture_header(exact_req, exact_receipt) + "\n"
    remaining = _workspace.MAX_WORKSPACE_ARTIFACT_BYTES - len(exact_header.encode("utf-8"))
    # Fill remaining bytes with 4-byte emoji + ASCII remainder to land on exact MAX_WORKSPACE_ARTIFACT_BYTES.
    exact_body = ("🚀" * (remaining // 4)) + ("a" * (remaining % 4))
    exact_md = exact_header + exact_body
    assert len(exact_md.encode("utf-8")) == _workspace.MAX_WORKSPACE_ARTIFACT_BYTES
    reg_r, reg_a = _workspace._register_workspace_capture(run_dir, exact_req, exact_md, exact_receipt)
    assert reg_a["size"] == _workspace.MAX_WORKSPACE_ARTIFACT_BYTES
    assert _workspace.load_verified_round_capture(
        run_dir, instance="root/develop", agent_run_id=exact_id, expected_round=1,
    ) == (reg_r, reg_a)

    over_id = "0" * 32
    over_req = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=over_id,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
    )
    over_receipt = {**base_receipt, "agent_run_id": over_id}
    over_header = _workspace._format_capture_header(over_req, over_receipt) + "\n"
    over_rem = _workspace.MAX_WORKSPACE_ARTIFACT_BYTES - len(over_header.encode("utf-8")) + 1
    over_md = over_header + ("🚀" * (over_rem // 4)) + ("b" * (over_rem % 4))
    assert len(over_md.encode("utf-8")) == _workspace.MAX_WORKSPACE_ARTIFACT_BYTES + 1
    with pytest.raises(ValueError, match="exceeds maximum byte limit"):
        _workspace._register_workspace_capture(run_dir, over_req, over_md, over_receipt)
    assert not (ws_root / f"ws-{over_id}.md").exists()
    assert not (ws_root / f"ws-{over_id}.receipt.json").exists()


def test_portable_workspace_receipt_sizing_and_prewrite_guards(tmp_path: Path) -> None:
    """Pure receipt sizing, omission markers, reversible drop labels, and pre-write guards run on Linux and Windows."""
    run_dir = tmp_path / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    ws_root = run_dir / "artifacts" / "workspace"

    # P2 #2: List slicing past max_items appends an explicit omission marker; oversized ASCII diff stat marks truncation.
    status_lines = [f"?? file_{idx:03d}.py" for idx in range(65)]
    bounded_status = _workspace._bound_json_lines(
        status_lines,
        max_items=64,
        max_item_json_bytes=_workspace._MAX_RECEIPT_LINE_JSON_BYTES,
        max_total_json_bytes=_workspace._MAX_RECEIPT_LIST_JSON_BYTES,
    )
    assert len(bounded_status) == 65 and "1 more entries omitted" in bounded_status[-1]
    clipped_stat = _workspace._truncate_json_str("x" * 10_000, _workspace._MAX_RECEIPT_STAT_JSON_BYTES)
    assert "...[truncated]" in clipped_stat
    assert _workspace._json_str_bytes(clipped_stat) <= _workspace._MAX_RECEIPT_STAT_JSON_BYTES

    # P2 #1: Injective non-UTF-8 POSIX byte escaping produces distinct labels even against literal ASCII collisions.
    lbl_ff = _workspace._sanitize_drop_rel("raw-\udcff.log")
    lbl_fe = _workspace._sanitize_drop_rel("raw-\udcfe.log")
    lbl_q = _workspace._sanitize_drop_rel("raw-?.log")
    lbl_raw_one = _workspace._sanitize_drop_rel("\udcff")
    lbl_literal_collision = _workspace._sanitize_drop_rel(lbl_raw_one)
    lbl_double_literal = _workspace._sanitize_drop_rel(lbl_literal_collision)
    assert len({lbl_ff, lbl_fe, lbl_q, lbl_raw_one, lbl_literal_collision, lbl_double_literal}) == 6
    assert lbl_q == "raw-?.log"
    for lbl in (lbl_ff, lbl_fe, lbl_q, lbl_raw_one, lbl_literal_collision, lbl_double_literal):
        lbl.encode("utf-8", errors="strict")

    # P1 #2, P0 #1 & R2 P0 #1: _register_workspace_capture rejects mismatched identity, missing round_start_head,
    # missing git_status_ok, bool/int mismatch, and > 8 MiB without sealing files.
    req_b = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id="b" * 32,
        baseline_head=None,
        round_start_head=None,
        evidence_drop_dir=None,
    )
    mismatched_receipt = {
        "round": 1,
        "instance": "root/develop",
        "agent_run_id": "a" * 32,
        "round_start_head": None,
        "git_status_ok": True,
    }
    mismatched_md = _workspace._format_capture_header(req_b, mismatched_receipt) + "\n"
    with pytest.raises(ValueError, match="identity or git_status_ok"):
        _workspace._register_workspace_capture(run_dir, req_b, mismatched_md, mismatched_receipt)
    assert not (ws_root / f"ws-{'b' * 32}.md").exists()

    missing_start_head = {"round": 1, "instance": "root/develop", "agent_run_id": "b" * 32, "git_status_ok": True}
    with pytest.raises(ValueError, match="identity or git_status_ok"):
        _workspace._register_workspace_capture(
            run_dir, req_b, _workspace._format_capture_header(req_b, missing_start_head) + "\n", missing_start_head,
        )
    assert not (ws_root / f"ws-{'b' * 32}.md").exists()

    no_status_ok = {
        "round": 1,
        "instance": "root/develop",
        "agent_run_id": "b" * 32,
        "round_start_head": None,
        "git_status_ok": False,
    }
    with pytest.raises(ValueError, match="identity or git_status_ok"):
        _workspace._register_workspace_capture(
            run_dir, req_b, _workspace._format_capture_header(req_b, no_status_ok) + "\n", no_status_ok,
        )

    false_receipt = {
        "round": 1,
        "instance": "root/develop",
        "agent_run_id": "b" * 32,
        "round_start_head": None,
        "git_status_ok": True,
        "captured_evidence_files": [{"path": "empty.log", "bytes": 0, "included": False, "truncated": False}],
    }
    zero_receipt = {
        **false_receipt,
        "captured_evidence_files": [{"path": "empty.log", "bytes": 0, "included": 0, "truncated": False}],
    }
    false_md = _workspace._format_capture_header(req_b, false_receipt) + "\n"
    with pytest.raises(ValueError, match="embedded receipt differs"):
        _workspace._register_workspace_capture(run_dir, req_b, false_md, zero_receipt)
    assert not (ws_root / f"ws-{'b' * 32}.md").exists()

    header = _workspace._format_capture_header(req_b, false_receipt) + "\n"
    over_rem = _workspace.MAX_WORKSPACE_ARTIFACT_BYTES - len(header.encode("utf-8")) + 1
    over_md = header + ("🚀" * (over_rem // 4)) + ("x" * (over_rem % 4))
    with pytest.raises(ValueError, match="exceeds maximum byte limit"):
        _workspace._register_workspace_capture(run_dir, req_b, over_md, false_receipt)
    assert not (ws_root / f"ws-{'b' * 32}.md").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifacts, block tables, and workspace-task-mcp require Linux")
def test_codex_audit_p0_p1_sidecar_type_unborn_head_rollback_timeout_and_retry_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression coverage for P0 #1-#2 and P1 #1, #4-#6 (type-sensitive sidecar, unborn start HEAD, rollback, timeout & retry graph)."""
    import hashlib

    from ergora.autopilot import _dispatch, _scheduler, _store

    # --- P0 #1: Sidecar bool/int tampering (included: 0 vs embedded included: false) must fail verification ---
    repo = tmp_path / "repo-p0"
    _init_git_repo(repo)
    head = _workspace.git_head(repo)
    assert head is not None
    run_dir = tmp_path / "run-p0"
    (run_dir / "artifacts").mkdir(parents=True)
    run_id = "d" * 32
    drop_dir, drop_ident = _workspace.create_round_evidence_dir(run_dir, 1, run_id)
    (drop_dir / "empty.log").write_bytes(b"")
    if os.name == "posix":
        with open(os.fsencode(drop_dir) + b"/raw-\xff.log", "wb") as f:
            f.write(b"a\n")
        with open(os.fsencode(drop_dir) + b"/raw-?.log", "wb") as f:
            f.write(b"b\n")
    req = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id,
        baseline_head=head,
        round_start_head=head,
        evidence_drop_dir=drop_dir,
        expected_identity=_workspace.workspace_identity(repo),
        expected_drop_identity=drop_ident,
    )
    receipt, _ = _workspace.capture_round_evidence(run_dir, repo, req)
    paths = [item["path"] for item in receipt["captured_evidence_files"]]
    assert len(paths) == len(set(paths))  # P2 #1: distinct labels for raw-\xff.log vs raw-?.log

    sidecar_path = run_dir / "artifacts" / "workspace" / f"ws-{run_id}.receipt.json"
    tampered = json.loads(sidecar_path.read_text(encoding="utf-8"))
    for entry in tampered["receipt"]["captured_evidence_files"]:
        if entry["path"] == "empty.log":
            assert entry["included"] is False
            entry["included"] = 0
    sidecar_path.chmod(0o600)
    sidecar_path.write_text(json.dumps(tampered), encoding="utf-8")
    sidecar_path.chmod(0o400)
    with pytest.raises(ValueError, match="disagrees with the sealed artifact receipt"):
        _workspace.load_verified_round_capture(
            run_dir, instance="root/develop", agent_run_id=run_id, expected_round=1,
        )

    # --- P0 #2: Unborn reservation expected_start_head=None must reject non-null round_start_head ---
    # Restore valid sidecar first, then verify expected_start_head=None rejects a capture whose round_start_head == head.
    sidecar_path.chmod(0o600)
    for entry in tampered["receipt"]["captured_evidence_files"]:
        if entry["path"] == "empty.log":
            entry["included"] = False
    sidecar_path.write_text(json.dumps(tampered), encoding="utf-8")
    sidecar_path.chmod(0o400)
    with pytest.raises(ValueError, match="differs from its reserved attempt"):
        _workspace.load_verified_round_capture(
            run_dir,
            instance="root/develop",
            agent_run_id=run_id,
            expected_round=1,
            expected_start_head=None,
        )
    # Also verify unborn attempt failure settlement + retry preserves None instead of falling back to baseline commit A.
    state_unborn = State(tmp_path / "home-unborn")
    repo_unborn = tmp_path / "repo-unborn"
    _init_git_repo(repo_unborn)
    head_a = _workspace.git_head(repo_unborn)
    assert head_a is not None
    projects.create(state_unborn, "unborn-demo", repo_unborn)
    run_unborn = engine.start_run(
        state_unborn,
        raw_config={
            "project": "unborn-demo",
            "workflow": "dev-loop",
            "workspace_dir": str(repo_unborn),
            "goal": "Preserve explicit None round_start_head across failure and retry",
            "auto_accept": True,
        },
        options=engine.StartOptions(auto_advance=False),
    )
    dev_leaf = run_unborn["leaves"][0]
    dev_node = run_unborn["node_states"][dev_leaf["path"]]
    dev_node["last_round_start_head"] = None
    dev_node["last_run_id"] = "u" * 32
    dev_node["last_input_digest"] = "0" * 64
    retry_state = _scheduler._build_workspace_retry_state(run_unborn, dev_leaf, dev_node)
    assert retry_state is not None
    assert retry_state["retry_context"]["previous_start_head"] is None
    assert retry_state["retry_context"]["current_head"] == head_a
    assert retry_state["retry_context"]["head_changed"] is True
    assert "last_round_start_head" in retry_state["retry_origin"]
    assert retry_state["retry_origin"]["last_round_start_head"] is None

    # --- P1 #1: Block-table collision rolls back newly created .md without deleting pre-existing verified .md ---
    rb_id = "c" * 32
    rb_req = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=rb_id,
        baseline_head=head,
        round_start_head=head,
        evidence_drop_dir=None,
    )
    rb_receipt = {
        "round": 1,
        "instance": "root/develop",
        "agent_run_id": rb_id,
        "round_start_head": head,
        "git_status_ok": True,
    }
    rb_md = _workspace._format_capture_header(rb_req, rb_receipt) + "\n"
    rb_sha = hashlib.sha256(rb_md.encode("utf-8")).hexdigest()
    blocks_dir = run_dir / "artifacts" / "blocks"
    blocks_dir.mkdir(parents=True, exist_ok=True)
    bad_table = blocks_dir / f"{rb_sha}.blocks"
    bad_table.write_bytes(b"")  # Corrupted empty block table collides with register().
    ws_root = run_dir / "artifacts" / "workspace"
    with pytest.raises(ValueError, match="wrong block count"):
        _workspace._register_workspace_capture(run_dir, rb_req, rb_md, rb_receipt)
    assert not (ws_root / f"ws-{rb_id}.md").exists()
    assert not (ws_root / f"ws-{rb_id}.receipt.json").exists()
    bad_table.unlink()

    # --- P1 #4: Present-null resolved_timeouts & forged workflow_defaults fail closed ---
    state_opt = State(tmp_path / "home-p1-4")
    repo_opt = tmp_path / "repo-p1-4"
    _init_git_repo(repo_opt)
    projects.create(state_opt, "opt-p1-4", repo_opt)
    admitted = engine.start_run(
        state_opt,
        raw_config={
            "project": "opt-p1-4",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo_opt),
            "goal": "Reject null/forged resolved_timeouts",
            "auto_accept": True,
            "routing": {"node_overrides": {"root/execute": {"leaf_timeout_seconds": 2400}}},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    _, exec_leaf, rev_leaf = admitted["leaves"]
    run_dir_opt = _store.run_dir(state_opt, admitted["run_id"])
    comp_opt = workflow_definitions.inspect_manifest(run_dir_opt / "manifest", material=True)["composition"]

    null_table = json.loads(json.dumps(admitted))
    null_table["admission"]["resolved_timeouts"] = None
    assert _agent_receipts.extended_wall_grant(null_table, exec_leaf) is None
    with pytest.raises(ValueError, match="missing its frozen timeout policy"):
        _dispatch._frozen_timeout_policy(null_table, "root/execute", composition=comp_opt)

    deleted_table = json.loads(json.dumps(admitted))
    deleted_table["admission"].pop("resolved_timeouts")
    assert _agent_receipts.extended_wall_grant(deleted_table, exec_leaf) is None
    with pytest.raises(ValueError, match="missing its frozen timeout policy"):
        _dispatch._frozen_timeout_policy(deleted_table, "root/execute", composition=comp_opt)

    forged_overridden = json.loads(json.dumps(admitted))
    forged_overridden["admission"]["resolved_timeouts"]["root/execute"]["leaf_timeout_seconds"] = {
        "value": 4200,
        "source": "workflow_defaults['root'].leaf_timeout_seconds",
    }
    assert _agent_receipts.extended_wall_grant(forged_overridden, exec_leaf) is None
    with pytest.raises(ValueError, match="differs from declared timeout override"):
        _dispatch._frozen_timeout_policy(forged_overridden, "root/execute", composition=comp_opt)

    forged_bad_source = json.loads(json.dumps(admitted))
    forged_bad_source["admission"]["resolved_timeouts"]["root/review"]["leaf_timeout_seconds"] = {
        "value": 4200,
        "source": "workflow_defaults['other/branch'].leaf_timeout_seconds",
    }
    assert _agent_receipts.extended_wall_grant(forged_bad_source, rev_leaf) is None
    with pytest.raises(ValueError, match="invalid workflow_defaults source"):
        _dispatch._frozen_timeout_policy(forged_bad_source, "root/review", composition=comp_opt)

    # Non-optimization workflow (dev-loop, 2400s default) cannot forge a 4200s workflow_defaults['root'] grant.
    run_dir_dev = _store.run_dir(state_unborn, run_unborn["run_id"])
    comp_dev = workflow_definitions.inspect_manifest(run_dir_dev / "manifest", material=True)["composition"]
    forged_dev = json.loads(json.dumps(run_unborn))
    forged_dev["config"]["budget"]["wall_seconds"] = 14400
    forged_dev["admission"]["resolved_timeouts"]["root/develop"]["leaf_timeout_seconds"] = {
        "value": 4200,
        "source": "workflow_defaults['root'].leaf_timeout_seconds",
    }
    with pytest.raises(ValueError, match="differs from frozen admission policy"):
        _dispatch._frozen_timeout_policy(forged_dev, "root/develop", composition=comp_dev)

    # --- P1 #5 & P1 #6: Retry validates timeout policies AND frozen depends_on BEFORE mutating status="running" ---
    state_r = State(tmp_path / "home-p1-56")
    repo_r = tmp_path / "repo-p1-56"
    _init_git_repo(repo_r)
    projects.create(state_r, "retry-p1-56", repo_r)

    review_attempts = 0

    def fail_review_once(attempt: dict[str, Any]) -> dict[str, Any]:
        nonlocal review_attempts
        if attempt["leaf"]["path"] == "root/develop":
            (repo_r / "fix.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "fix.py"], cwd=repo_r, check=True)
            subprocess.run(["git", "commit", "-qm", "commit fix"], cwd=repo_r, check=True)
            return {"status": "succeeded", "result": {"summary": "Committed"}}
        review_attempts += 1
        if review_attempts == 1:
            return {"status": "failed", "error": "transient review crash"}
        return {"status": "succeeded", "result": {"summary": "Approved", "decision": "approve"}}

    failed_r = engine.start_run(
        state_r,
        raw_config={
            "project": "retry-p1-56",
            "workflow": "dev-loop",
            "workspace_dir": str(repo_r),
            "goal": "Validate timeout policies and depends_on before committing retry",
            "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=fail_review_once),
    )
    assert failed_r["status"] == "failed"
    rdir = _store.run_dir(state_r, failed_r["run_id"])
    rev_node = failed_r["node_states"]["root/review"]
    with state_r.connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO agent_runs VALUES (?, ?, ?)",
            (
                rev_node["last_run_id"],
                "retry-p1-56",
                json.dumps({
                    "kind": "composition-agent-run",
                    "project": "retry-p1-56",
                    "id": rev_node["last_run_id"],
                    "input_digest": rev_node["last_input_digest"],
                    "status": "failed",
                }),
            ),
        )

    # P1 #5: Incomplete timeout policy rejects retry while leaving status == "failed" intact (both pinned and unpinned).
    _, doc_p5 = _store.load_run_state(state_r, failed_r["run_id"])
    orig_idle = doc_p5["admission"]["resolved_timeouts"]["root/review"].pop("inactivity_timeout_seconds")
    with _store.state_lock(rdir):
        _store.save_run_state(rdir, doc_p5)
    with pytest.raises(ValueError, match="timeout policies differ from the original admission"):
        engine.retry_failed_run(state_r, failed_r["run_id"], leaf_runner=fail_review_once)
    _, after_p5 = _store.load_run_state(state_r, failed_r["run_id"])
    assert after_p5["status"] == "failed" and after_p5["node_states"]["root/review"]["status"] == "failed"
    after_p5["admission"]["resolved_timeouts"]["root/review"]["inactivity_timeout_seconds"] = orig_idle
    with _store.state_lock(rdir):
        _store.save_run_state(rdir, after_p5)

    # P1 #6: Tampered depends_on=[] on reviewer rejects retry BEFORE mutating status == "failed".
    _, doc_p6 = _store.load_run_state(state_r, failed_r["run_id"])
    orig_deps = list(doc_p6["leaves"][1]["depends_on"])
    doc_p6["leaves"][1]["depends_on"] = []
    with _store.state_lock(rdir):
        _store.save_run_state(rdir, doc_p6)
    with pytest.raises(ValueError, match="dependencies differ from its frozen graph"):
        engine.retry_failed_run(state_r, failed_r["run_id"], leaf_runner=fail_review_once)
    _, after_p6 = _store.load_run_state(state_r, failed_r["run_id"])
    assert after_p6["status"] == "failed" and after_p6["node_states"]["root/review"]["status"] == "failed"
    after_p6["leaves"][1]["depends_on"] = orig_deps
    with _store.state_lock(rdir):
        _store.save_run_state(rdir, after_p6)

    # Restored state retries cleanly to completion.
    completed_r = engine.retry_failed_run(state_r, failed_r["run_id"], leaf_runner=fail_review_once)
    assert completed_r["status"] == "completed"

    # --- R2 P0 #2: Sidecar artifact.handle.provenance.round=True (vs 1) fails sealed-capture verification ---
    sidecar_bool = json.loads(sidecar_path.read_text(encoding="utf-8"))
    sidecar_bool["artifact"]["handle"]["provenance"]["round"] = True
    sidecar_path.chmod(0o600)
    sidecar_path.write_text(json.dumps(sidecar_bool), encoding="utf-8")
    sidecar_path.chmod(0o400)
    with pytest.raises(ValueError, match="handle differs from its verified metadata"):
        _workspace.load_verified_round_capture(
            run_dir, instance="root/develop", agent_run_id=run_id, expected_round=1,
        )
    # Restore sidecar, then test R2 P0 #1: missing round_start_head key must NOT match expected_start_head=None.
    sidecar_bool["artifact"]["handle"]["provenance"]["round"] = 1
    sidecar_bool["receipt"].pop("round_start_head", None)
    sidecar_path.chmod(0o600)
    sidecar_path.write_text(json.dumps(sidecar_bool), encoding="utf-8")
    sidecar_path.chmod(0o400)
    with pytest.raises(ValueError, match="differs from its reserved attempt"):
        _workspace.load_verified_round_capture(
            run_dir, instance="root/develop", agent_run_id=run_id, expected_round=1, expected_start_head=None,
        )

    # --- R2 P1 #4: fsync_directory failure rolls back BOTH newly linked .md and .receipt.json ---
    sync_calls = 0

    def fail_on_call(target_call: int):
        def _boom(_directory: Path, **_kw: Any) -> None:
            nonlocal sync_calls
            sync_calls += 1
            if sync_calls == target_call:
                raise OSError("simulated dir fsync failure")

        return _boom

    md_sync_id = "5" * 32
    md_sync_req = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=md_sync_id,
        baseline_head=head,
        round_start_head=head,
        evidence_drop_dir=None,
    )
    md_sync_receipt = {
        "round": 1,
        "instance": "root/develop",
        "agent_run_id": md_sync_id,
        "round_start_head": head,
        "git_status_ok": True,
    }
    md_sync_md = _workspace._format_capture_header(md_sync_req, md_sync_receipt) + "\n"
    sync_calls = 0
    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "fsync_directory", fail_on_call(1))
        with pytest.raises(OSError, match="simulated dir fsync failure"):
            _workspace._register_workspace_capture(run_dir, md_sync_req, md_sync_md, md_sync_receipt)
    assert not (ws_root / f"ws-{md_sync_id}.md").exists()
    assert not (ws_root / f"ws-{md_sync_id}.receipt.json").exists()

    sync_calls = 0
    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "fsync_directory", fail_on_call(2))
        with pytest.raises(OSError, match="simulated dir fsync failure"):
            _workspace._register_workspace_capture(run_dir, md_sync_req, md_sync_md, md_sync_receipt)
    assert not (ws_root / f"ws-{md_sync_id}.md").exists()
    assert not (ws_root / f"ws-{md_sync_id}.receipt.json").exists()

    # --- R2 P1 #1 & P1 #5: Explicit override tampering (2400 -> 3600) rejected; preset update preserves frozen 4200s grant ---
    bumped_override = json.loads(json.dumps(admitted))
    bumped_override["admission"]["resolved_timeouts"]["root/execute"]["leaf_timeout_seconds"]["value"] = 3600
    with pytest.raises(ValueError, match="differs from declared timeout override"):
        _dispatch._frozen_timeout_policy(bumped_override, "root/execute", composition=comp_opt)

    manifest_opt = workflow_definitions.inspect_manifest(run_dir_opt / "manifest", material=True)
    real_presets_by_id = workflow_definitions.presets_by_id()
    updated_presets = json.loads(json.dumps(real_presets_by_id))
    updated_presets["training-optimization-loop"]["root"]["digest"] = "f" * 64
    with monkeypatch.context() as mp:
        mp.setattr(workflow_definitions, "presets_by_id", lambda: updated_presets)
        preserved = _dispatch._frozen_timeout_policy(
            admitted, "root/review", run_dir=run_dir_opt, manifest=manifest_opt,
        )
    assert preserved["leaf_timeout_seconds"]["value"] == 4200

    # --- R2 P1 #3: Ordinary V2 non-owner dispatch rejects omitted required producer ---
    state_v2 = State(tmp_path / "home-r2-p1-3")
    repo_v2 = tmp_path / "repo-r2-p1-3"
    _init_git_repo(repo_v2)
    projects.create(state_v2, "v2-dispatch", repo_v2)
    v2_run = engine.start_run(
        state_v2,
        raw_config={
            "project": "v2-dispatch",
            "workflow": "dev-loop",
            "workspace_dir": str(repo_v2),
            "goal": "Reject omitted writer on ordinary advance",
            "auto_accept": True,
        },
        options=engine.StartOptions(auto_advance=False),
    )
    v2_dir = _store.run_dir(state_v2, v2_run["run_id"])
    _, v2_doc = _store.load_run_state(state_v2, v2_run["run_id"])
    v2_doc["leaves"] = [{**v2_doc["leaves"][1], "depends_on": []}]
    with _store.state_lock(v2_dir):
        _store.save_run_state(v2_dir, v2_doc)
    with pytest.raises(ValueError, match="frozen manifest selection"):
        engine.advance_run(
            state_v2,
            v2_run["run_id"],
            leaf_runner=lambda _: {"status": "succeeded", "result": {"summary": "ok", "decision": "approve"}},
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifacts, block tables, and workspace-task-mcp require Linux")
def test_codex_r3_admitted_membership_start_head_derived_index_exit_rollback_and_historical_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression coverage for Codex R3 P0 #1-#3, P1 #1-#2, and P2 #1."""
    import errno
    import hashlib

    from ergora.autopilot import _dispatch, _scheduler, _store
    from ergora.definitions import workflows as workflow_definitions
    from ergora.storage.assets import canonical_json_bytes

    # --- R3 P0 #1: Full 7-leaf specialist run cannot be narrowed to 5 leaves via state.json tampering ---
    state_spec = State(tmp_path / "home-r3-spec")
    repo_spec = tmp_path / "repo-r3-spec"
    _init_git_repo(repo_spec)
    projects.create(state_spec, "spec-demo", repo_spec)
    full_run = engine.start_run(
        state_spec,
        raw_config={
            "project": "spec-demo",
            "workflow": "training-optimization",
            "goal": "Reject narrowed specialist selection on a full 7-leaf run",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    assert len(full_run["leaves"]) == 7
    spec_dir = _store.run_dir(state_spec, full_run["run_id"])
    _, spec_doc = _store.load_run_state(state_spec, full_run["run_id"])
    omitted_paths = {"root/specialists/parallel-memory", "root/specialists/pipeline-schedule"}
    spec_doc["config"]["specialist_groups"] = ["kernels-compile", "moe-comm"]
    spec_doc["leaves"] = [
        {**leaf, "depends_on": [dep for dep in leaf.get("depends_on", ()) if dep not in omitted_paths]}
        for leaf in spec_doc["leaves"]
        if leaf["path"] not in omitted_paths
    ]
    assert len(spec_doc["leaves"]) == 5
    with _store.state_lock(spec_dir):
        _store.save_run_state(spec_dir, spec_doc)
    with pytest.raises(ValueError, match="admitted leaf bindings"):
        _store.bind_frozen_review_requirements(spec_dir, spec_doc, complete=True)
    manifest_spec = workflow_definitions.inspect_manifest(
        spec_dir / "manifest", material=True, include_inventory=True,
    )
    with pytest.raises(ValueError, match="admitted leaf bindings"):
        _scheduler._verify_frozen_leaf_dependencies(manifest_spec, spec_doc, complete=True, check_edges=True)
    with pytest.raises(ValueError, match="admitted leaf bindings"):
        engine.advance_run(
            state_spec,
            full_run["run_id"],
            leaf_runner=lambda _: {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}},
        )

    # --- R3 P0 #2 & P0 #3: Readback without expected_start_head rejects missing round_start_head; validator rejects derived_index ---
    repo = tmp_path / "repo-r3-ws"
    _init_git_repo(repo)
    head = _workspace.git_head(repo)
    assert head is not None
    run_dir = tmp_path / "run-r3-ws"
    (run_dir / "artifacts").mkdir(parents=True)
    ws_root = run_dir / "artifacts" / "workspace"
    ws_root.mkdir(parents=True)

    missing_id = "e" * 32
    missing_receipt = {
        "round": 1,
        "instance": "root/develop",
        "agent_run_id": missing_id,
        "git_status_ok": True,
    }
    missing_md = "\n".join([
        f"# Bounded Workspace Diff and Evidence (Round 1, root/develop, attempt {missing_id})",
        "",
        "## Workspace Receipt (Host-Captured)",
        "```json",
        json.dumps(missing_receipt, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False),
        "```",
        "",
    ])
    missing_raw = missing_md.encode("utf-8")
    md_path = ws_root / f"ws-{missing_id}.md"
    md_path.write_bytes(missing_raw)
    md_path.chmod(0o400)
    provenance = {"instance": "root/develop", "run_id": missing_id, "round": 1}
    handle = _workspace.LocalReadOnlyArtifactStore().register(
        ws_root,
        md_path.name,
        block_table_dir=run_dir / "artifacts" / "blocks",
        media_type="text/markdown; charset=utf-8",
        format_hint="markdown",
        provenance=provenance,
        sealed_readonly=True,
    )
    artifact_entry = {
        **provenance,
        "uri": f"workspace/{md_path.name}",
        "sha256": hashlib.sha256(missing_raw).hexdigest(),
        "size": len(missing_raw),
        "handle": handle,
    }
    full_missing_receipt = {
        **missing_receipt,
        "artifact_uri": artifact_entry["uri"],
        "artifact_sha256": artifact_entry["sha256"],
        "artifact_size": artifact_entry["size"],
    }
    sidecar_path = ws_root / f"ws-{missing_id}.receipt.json"
    sidecar_path.write_bytes(
        canonical_json_bytes({"schema_version": 1, "receipt": full_missing_receipt, "artifact": artifact_entry}) + b"\n"
    )
    sidecar_path.chmod(0o400)
    with pytest.raises(ValueError, match="differs from its reserved attempt"):
        _workspace.load_verified_round_capture(run_dir, instance="root/develop", agent_run_id=missing_id, expected_round=1)

    # R3 P0 #3: Schema-valid non-null derived_index in workspace handle must be rejected by validate_workspace_artifact_entry.
    derived_handle = {
        **handle,
        "derived_index": {
            "source_sha256": artifact_entry["sha256"],
            "indexer_id": "synthetic",
            "indexer_version": "1",
            "index_handle": dict(handle),
        },
    }
    with pytest.raises(ValueError, match="handle differs from its verified metadata"):
        workflow_definitions.validate_workspace_artifact_entry({**artifact_entry, "handle": derived_handle})

    # --- R3 P1 #1: Pre-timeout-policies.json 4200s grant survives preset digest update; forged root rejected ---
    state_opt = State(tmp_path / "home-r3-opt")
    repo_opt = tmp_path / "repo-r3-opt"
    _init_git_repo(repo_opt)
    projects.create(state_opt, "opt-r3", repo_opt)
    opt_run = engine.start_run(
        state_opt,
        raw_config={
            "project": "opt-r3",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo_opt),
            "goal": "Verify historical pre-timeout-policies 4200s grant",
            "auto_accept": True,
        },
        options=engine.StartOptions(auto_advance=False),
    )
    opt_dir = _store.run_dir(state_opt, opt_run["run_id"])
    (opt_dir / "timeout-policies.json").unlink()
    hist_opt = json.loads(json.dumps(opt_run))
    hist_opt["admission"].pop("resolved_timeouts_sha256", None)
    manifest_opt = workflow_definitions.inspect_manifest(opt_dir / "manifest", material=True)
    hist_manifest = json.loads(json.dumps(manifest_opt))
    for item in hist_manifest["composition"]["instances"]:
        if item["kind"] == "workflow" and item["path"] == "root":
            # Stamp the pre-timeout-policies.json shipped workflow root ref for historical replay.
            item["ref"]["version"] = "1.0.0"
            item["ref"]["digest"] = "8292ef1db7bb4a3272276b7950a92a6fcbde851a759d4bf61e32bb845300d23a"
    updated_presets = json.loads(json.dumps(workflow_definitions.presets_by_id()))
    updated_presets["training-optimization-loop"]["root"]["digest"] = "f" * 64
    with monkeypatch.context() as mp:
        mp.setattr(workflow_definitions, "presets_by_id", lambda: updated_presets)
        preserved = _dispatch._frozen_timeout_policy(
            hist_opt, "root/review", run_dir=opt_dir, manifest=hist_manifest,
        )
    assert preserved["leaf_timeout_seconds"]["value"] == 4200
    # R4 P1 #2: Later preset catalog digest ("f"*64) cannot retroactively authorize a pre-timeout-policies run;
    # and missing frozen composition fails closed instead of skipping verification.
    forged_manifest = json.loads(json.dumps(manifest_opt))
    for item in forged_manifest["composition"]["instances"]:
        if item["kind"] == "workflow" and item["path"] == "root":
            item["ref"]["digest"] = "f" * 64
    with monkeypatch.context() as mp:
        mp.setattr(workflow_definitions, "presets_by_id", lambda: updated_presets)
        with pytest.raises(ValueError, match="extended timeout grant differs"):
            _dispatch._frozen_timeout_policy(
                hist_opt, "root/review", run_dir=opt_dir, manifest=forged_manifest,
            )
    with pytest.raises(ValueError, match="requires frozen manifest"):
        _dispatch._frozen_timeout_policy(hist_opt, "root/review", run_dir=opt_dir)

    # --- R3 P1 #2 & R4 P1 #1: Exit lstat EIO rolls back new files; directory swap before sidecar preserves dir A and leaves dir B empty ---
    eio_id = "f" * 32
    eio_req = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=eio_id,
        baseline_head=head,
        round_start_head=head,
        evidence_drop_dir=None,
    )
    eio_receipt = {
        "round": 1,
        "instance": "root/develop",
        "agent_run_id": eio_id,
        "round_start_head": head,
        "git_status_ok": True,
    }
    eio_md = _workspace._format_capture_header(eio_req, eio_receipt) + "\n"
    orig_lstat = Path.lstat

    def _fail_exit_lstat(self: Path):
        if self == ws_root and (ws_root / f"ws-{eio_id}.receipt.json").exists():
            raise OSError(errno.EIO, "simulated exit lstat EIO")
        return orig_lstat(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "lstat", _fail_exit_lstat)
        with pytest.raises(OSError, match="simulated exit lstat EIO"):
            _workspace._register_workspace_capture(run_dir, eio_req, eio_md, eio_receipt)
    assert not (ws_root / f"ws-{eio_id}.md").exists()
    assert not (ws_root / f"ws-{eio_id}.receipt.json").exists()

    # R4 P1 #1: Repeat registration with directory A swapped to directory B right before sidecar link preserves A's sidecar and writes nothing to B.
    swap_dir = tmp_path / "run-r4-swap"
    (swap_dir / "artifacts").mkdir(parents=True)
    _workspace._register_workspace_capture(swap_dir, eio_req, eio_md, eio_receipt)
    dir_a = swap_dir / "artifacts" / "workspace"
    dir_a_archived = swap_dir / "artifacts" / "workspace-a-archived"
    dir_b_replacement = swap_dir / "artifacts" / "workspace-b-empty"
    dir_b_replacement.mkdir(mode=0o700)
    orig_check_controls = _workspace._check_capture_controls

    def _swap_before_sidecar(deadline, stop_requested):
        orig_check_controls(deadline, stop_requested)
        if not dir_a_archived.exists():
            dir_a.rename(dir_a_archived)
            dir_b_replacement.rename(dir_a)

    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_check_capture_controls", _swap_before_sidecar)
        with pytest.raises(ValueError, match="Directory changed during publication"):
            _workspace._register_workspace_capture(swap_dir, eio_req, eio_md, eio_receipt)
    assert (dir_a_archived / f"ws-{eio_id}.md").exists()
    assert (dir_a_archived / f"ws-{eio_id}.receipt.json").exists()
    assert not (dir_a / f"ws-{eio_id}.md").exists()
    assert not (dir_a / f"ws-{eio_id}.receipt.json").exists()

    # R5 P1 #1: Temporary directory swap around LocalReadOnlyArtifactStore.register() returning mismatched handle digest fails closed.
    mismatch_id = "1" * 32
    mismatch_req = _workspace.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=mismatch_id,
        baseline_head=head,
        round_start_head=head,
        evidence_drop_dir=None,
    )
    mismatch_receipt = {
        "round": 1,
        "instance": "root/develop",
        "agent_run_id": mismatch_id,
        "round_start_head": head,
        "git_status_ok": True,
    }
    mismatch_md = _workspace._format_capture_header(mismatch_req, mismatch_receipt) + "\n"
    orig_register = _workspace.LocalReadOnlyArtifactStore.register

    def _register_wrong_digest(self, *args, **kwargs):
        res = orig_register(self, *args, **kwargs)
        return {**res, "sha256": "0" * 64}

    with monkeypatch.context() as mp:
        mp.setattr(_workspace.LocalReadOnlyArtifactStore, "register", _register_wrong_digest)
        with pytest.raises(ValueError, match="handle differs from verified host capture"):
            _workspace._register_workspace_capture(run_dir, mismatch_req, mismatch_md, mismatch_receipt)
    assert not (ws_root / f"ws-{mismatch_id}.md").exists()
    assert not (ws_root / f"ws-{mismatch_id}.receipt.json").exists()

    # R5 P1 #2: POSIX without dir_fd-capable publication fails closed before publishing instead of falling back to pathname unlink.
    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_supports_dir_fd_publish", lambda: False)
        with pytest.raises(OSError, match="dir_fd-capable publication"):
            _workspace._register_workspace_capture(run_dir, mismatch_req, mismatch_md, mismatch_receipt)
    assert not (ws_root / f"ws-{mismatch_id}.md").exists()
    assert not (ws_root / f"ws-{mismatch_id}.receipt.json").exists()

    # --- R3 P2 #1: Distinct >1024-byte paths retain distinct hash-tagged inventory labels ---
    long_dir = "/".join(["d" * 400, "e" * 400, "f" * 400])
    lbl_ff = _workspace._truncate_inventory_path(f"{long_dir}/raw-bytes:ff", 1024)
    lbl_fe = _workspace._truncate_inventory_path(f"{long_dir}/raw-bytes:fe", 1024)
    assert lbl_ff != lbl_fe
    assert "...#" in lbl_ff and "...#" in lbl_fe
    assert _workspace._json_str_bytes(lbl_ff) <= 1024
    assert _workspace._json_str_bytes(lbl_fe) <= 1024


def test_training_optimization_fork_runs_blind_propose_then_pauses_without_workspace_dir(tmp_path: Path) -> None:
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _register_project(state, repo)

    seen: list[tuple[str, str, str]] = []

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        seen.append((req["leaf"]["path"], req["mode"], req["task_text"]))
        return {"status": "succeeded", "summary": "blind proposal", "response": "PROPOSAL_ONLY"}

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-fork",
            "goal": "Reduce step time under 80 GiB",
            "inputs": {
                "task_text": "Incumbent uses --incumbent-knob=42",
                "extra": {
                    "problem_brief": {
                        "hard_constraints": ["max_mem_gb<=80"],
                        "measured_target": "step_time_ms < 85",
                    },
                },
            },
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert [(p, m) for p, m, _ in seen] == [("root/propose", "text-only")]
    assert "--incumbent-knob=42" not in seen[0][2]
    assert "max_mem_gb<=80" in seen[0][2]
    assert run["status"] == "awaiting_decision"
    assert run["pending_decision"]["kind"] == "workspace_handoff_required"
    assert run["pending_decision"]["node"] == "root/calibrate"
    assert run["pending_decision"]["options"] == ["abort"]


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_training_optimization_fork_multi_round_retains_blind_propose_via_revise_from_calibrate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    incumbent_head = _init_git_repo(repo)
    _register_project(state, repo)

    seen_tasks: list[tuple[int, str, str, str]] = []
    incumbent_knob = "--incumbent-knob=99"

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        path = req["leaf"]["path"]
        round_num = req["round"]
        seen_tasks.append((round_num, path, req["mode"], req["task_text"]))
        if path == "root/propose":
            assert round_num == 1
            assert req["mode"] == "text-only"
            assert req["workspace_dir"] is None
            assert incumbent_knob not in req["task_text"]
            assert "max_mem_gb<=80" in req["task_text"]
            return {
                "status": "succeeded",
                "result": {
                    "summary": "Blind paradigm alternative: fused schedule",
                    "artifacts": {"response": "BLIND_FORK_PROPOSAL_V1"},
                },
            }
        if path == "root/calibrate":
            ws = req["workspace_dir"]
            drop_dir = req["round_evidence_dir"]
            assert ws == repo.resolve()
            assert drop_dir is not None and drop_dir.is_dir()
            assert incumbent_knob in req["task_text"]
            assert "BLIND_FORK_PROPOSAL_V1" in req["task_text"]
            if round_num == 1:
                # Round 1 simulates cap-expiry -> inconclusive, retaining incumbent unchanged at HEAD.
                (drop_dir / "prelaunch_r1.json").write_text(
                    json.dumps({"min_post_warmup_samples": 10, "total_wall_cap_s": 120, "outcome": "inconclusive"}),
                    encoding="utf-8",
                )
                return {
                    "status": "succeeded",
                    "summary": "Wall cap expired before 10 post-warmup samples; outcome=inconclusive, incumbent retained.",
                    "response": f"outcome=inconclusive incumbent={incumbent_head}",
                }
            # Round 2 completes matched-payload calibration, commits alternative, and records immutable local git refs.
            (ws / "model.py").write_text("VALUE = 42\n", encoding="utf-8")
            subprocess.run(["git", "add", "model.py"], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-qm", "calibrated fork alternative"], cwd=ws, check=True)
            alt_head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=ws, capture_output=True, text=True, check=True,
            ).stdout.strip()
            subprocess.run(["git", "update-ref", f"refs/ergora/fork/{req['run_id']}/incumbent", incumbent_head], cwd=ws, check=True)
            subprocess.run(["git", "update-ref", f"refs/ergora/fork/{req['run_id']}/alternative", alt_head], cwd=ws, check=True)
            (drop_dir / "prelaunch_r2.json").write_text(
                json.dumps({
                    "min_post_warmup_samples": 10,
                    "total_wall_cap_s": 300,
                    "outcome": "improved",
                    "incumbent_head": incumbent_head,
                    "alternative_head": alt_head,
                }),
                encoding="utf-8",
            )
            return {
                "status": "succeeded",
                "summary": "Calibrated fork alternative verified with parity",
                "response": f"incumbent={incumbent_head} alternative={alt_head}",
            }
        assert path == "root/review"
        assert "Host-Verified Workspace Receipt" in req["task_text"]
        if round_num == 1:
            assert "prelaunch_r1.json" in req["task_text"]
            return {
                "status": "succeeded",
                "summary": "Round 1 inconclusive preserved incumbent cleanly; retry with 300s wall cap.",
                "verdict": "request-changes",
                "response": "Re-run calibrate with 300s wall cap to collect 10 post-warmup samples.",
            }
        assert "prelaunch_r2.json" in req["task_text"]
        assert "calibrated fork alternative" not in req["task_text"]
        return {
            "status": "succeeded",
            "summary": "Matched-payload calibration, parity, and immutable git refs verified.",
            "verdict": "approve",
            "response": "CLEAN",
        }

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-fork",
            "goal": "Reduce steady-state step time under 80 GiB",
            "workspace_dir": str(repo),
            "auto_accept": True,
            "inputs": {
                "task_text": f"Incumbent launch uses {incumbent_knob}",
                "extra": {
                    "problem_brief": {
                        "hard_constraints": ["max_mem_gb<=80"],
                        "measured_target": "step_time_ms < 85",
                        "relevant_physics_summary": "Memory-bandwidth bound backward pass.",
                    },
                },
            },
        },
        options=engine.StartOptions(leaf_runner=runner),
    )

    assert run["status"] == "completed", run.get("stop_reason")
    assert run["round"] == 2
    assert [(r, p) for r, p, _, _ in seen_tasks] == [
        (1, "root/propose"),
        (1, "root/calibrate"),
        (1, "root/review"),
        (2, "root/calibrate"),
        (2, "root/review"),
    ]
    # Round 2 calibrate received BOTH Round 1 blind proposal AND Round 1 reviewer feedback.
    r2_cal_task = seen_tasks[3][3]
    assert "BLIND_FORK_PROPOSAL_V1" in r2_cal_task
    assert "300s wall cap" in r2_cal_task

    final_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert final_head != incumbent_head
    assert subprocess.run(
        ["git", "rev-parse", f"refs/ergora/fork/{run['run_id']}/incumbent"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip() == incumbent_head
    assert subprocess.run(
        ["git", "rev-parse", f"refs/ergora/fork/{run['run_id']}/alternative"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip() == final_head
    assert subprocess.run(
        ["git", "status", "--short"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip() == ""


def test_evidence_capture_prioritizes_small_receipts_over_multimb_traces_and_subdir_fairness(
    tmp_path: Path,
) -> None:
    """Two-phase bounded discovery prioritizes small verification logs over multi-MB traces and balances subdirectories."""
    # The bounded head/tail pages alone exceed the artifact budget.
    repo1, run_dir1 = tmp_path / "repo1", tmp_path / "run1"
    head1 = _init_git_repo(repo1)
    run_dir1.mkdir()
    run_id1 = "1" * 32
    drop1, drop_ident1 = _workspace.create_round_evidence_dir(run_dir1, 1, run_id1)
    big_trace = b'{"traceEvents":[' + b"a" * (2 * 1024 * 1024) + b"]}\n"
    for idx in range(14):
        (drop1 / f"00_profiler_trace_{idx:02d}.json").write_bytes(big_trace)
    small_receipts = {
        "parity_check.log": "PARITY_OK max_abs_diff=1.2e-5\n",
        "pytest_results.txt": "42 passed in 3.1s\n",
        "benchmark_summary.json": '{"step_ms": 41.2, "mfu": 0.44}\n',
        "memory_receipt.json": '{"peak_gib": 61.5}\n',
        "job_terminal.log": "exit_code=0 status=SUCCEEDED\n",
    }
    for name, body in small_receipts.items():
        (drop1 / name).write_text(body, encoding="utf-8")

    receipt1, artifact1 = _workspace.capture_round_evidence(
        run_dir1,
        repo1,
        _workspace.CaptureRequest(
            round_num=1,
            instance="root/execute",
            agent_run_id=run_id1,
            baseline_head=head1,
            round_start_head=head1,
            evidence_drop_dir=drop1,
            expected_identity=_workspace.workspace_identity(repo1),
            expected_drop_identity=drop_ident1,
        ),
    )
    assert _workspace.load_verified_round_capture(
        run_dir1, instance="root/execute", agent_run_id=run_id1, expected_round=1,
    ) == (receipt1, artifact1)
    assert artifact1["size"] <= _workspace.MAX_WORKSPACE_ARTIFACT_BYTES
    assert receipt1["evidence_omitted_by_budget"] > 0
    captured_by_path1 = {item["path"]: item for item in receipt1["captured_evidence_files"]}
    for name in small_receipts:
        assert name in captured_by_path1
        assert captured_by_path1[name]["included"] is True
        assert captured_by_path1[name]["truncated"] is False
    md1 = (run_dir1 / "artifacts" / artifact1["uri"]).read_text(encoding="utf-8")
    for body in small_receipts.values():
        assert body.strip() in md1

    # Case 2: 60 top-level scratch files + A/ and C/ subdirectories (80 total > 64) -> both subdirs represented fairly.
    repo2, run_dir2 = tmp_path / "repo2", tmp_path / "run2"
    head2 = _init_git_repo(repo2)
    run_dir2.mkdir()
    run_id2 = "2" * 32
    drop2, drop_ident2 = _workspace.create_round_evidence_dir(run_dir2, 1, run_id2)
    for idx in range(60):
        (drop2 / f"probe_{idx:02d}.log").write_text(f"top-level probe {idx}\n", encoding="utf-8")
    for sub in ("A", "C"):
        (drop2 / sub).mkdir()
        for idx in range(10):
            (drop2 / sub / f"step_{idx:02d}.log").write_text(f"{sub}-log-{idx}\n", encoding="utf-8")

    receipt2, artifact2 = _workspace.capture_round_evidence(
        run_dir2,
        repo2,
        _workspace.CaptureRequest(
            round_num=1,
            instance="root/execute",
            agent_run_id=run_id2,
            baseline_head=head2,
            round_start_head=head2,
            evidence_drop_dir=drop2,
            expected_identity=_workspace.workspace_identity(repo2),
            expected_drop_identity=drop_ident2,
        ),
    )
    assert _workspace.load_verified_round_capture(
        run_dir2, instance="root/execute", agent_run_id=run_id2, expected_round=1,
    ) == (receipt2, artifact2)
    grants = _store.verify_workspace_artifact_grants(run_dir2, [artifact2], verify=True)
    index_path = f"workspace/evidence-{run_id2}/INDEX.md"
    assert grants[index_path]["handle"]["size_bytes"] <= 4096
    assert "CONTENTS.md" in (run_dir2 / "artifacts" / index_path).read_text()
    assert len(grants) == 67 and mcp.remaining_external_slots(grants) == 31
    paths2 = {item["path"] for item in receipt2["captured_evidence_files"]}
    assert len(paths2) == _workspace.MAX_EVIDENCE_FILES == 64
    assert sum(p.startswith("A/") for p in paths2) == 10
    assert sum(p.startswith("C/") for p in paths2) == 10
    assert receipt2["evidence_files_discovered"] == 80
    assert receipt2["evidence_omitted_files"] == 16
    assert receipt2["evidence_discovery_incomplete"] is False
    assert receipt2["evidence_collection_limit_reached"] is True

    # Equal-tier directories must survive a lexical sort that would take
    # every top-level probe first. Both helper layouts exceed the count cap.
    for number, (helpers, names) in enumerate((
        (40, ("job.json", "terminal.log", "metrics.json", "memory.log")),
        (60, ("oracle.json", "profiling_results.log")),
    ), 6):
        rid = str(number) * 32
        folder, identity = _workspace.create_round_evidence_dir(run_dir2, 1, rid)
        for idx in range(helpers):
            (folder / f"00_helper_{idx:02}.sh").write_text("echo helper")
        for idx in range(70):
            (folder / f"probe_{idx:02}.log").write_text("probe")
        for sub in ("A", "C", "z_results"):
            (folder / sub).mkdir()
            (folder / sub / "step.log").write_text("step")
        for name in names:
            (folder / "z_results" / name).write_text(f"verified {name}")
        capture = _workspace.capture_round_evidence(
            run_dir2, repo2, _workspace.CaptureRequest(
                round_num=1, instance="root/execute", agent_run_id=rid,
                baseline_head=head2, round_start_head=head2, evidence_drop_dir=folder,
                expected_drop_identity=identity,
            ),
        )
        assert _workspace.load_verified_round_capture(
            run_dir2, instance="root/execute", agent_run_id=rid, expected_round=1,
        ) == capture
        inventory = {item["path"] for item in capture[0]["captured_evidence_files"] if item["included"]}
        assert {"A/step.log", "C/step.log", "z_results/step.log"} <= inventory
        assert all(f"z_results/{name}" in inventory for name in names)
        assert len(inventory) == 64 and capture[0]["evidence_omitted_by_count"] > 0

    # Case 3: Exact selection and global metadata limits across bounded directories.
    for tag, total_files, exp_limit, exp_incomplete, exp_omitted in (
        ("exact64", 64, False, False, 0),
        ("over65", 65, True, False, 1),
        ("exact256", 256, True, False, 189),
        ("exact2048", 2048, True, False, 1967),
        ("over2049", 2049, True, True, None),
    ):
        rdir = tmp_path / f"run-{tag}"
        rdir.mkdir()
        rid = f"{tag[:4]}".ljust(32, "0")
        ddir, dident = _workspace.create_round_evidence_dir(rdir, 1, rid)
        groups = 17 if total_files >= 2048 else (3 if total_files > 128 else 0)
        folders = [ddir / str(idx) for idx in range(groups)]
        for folder in folders:
            folder.mkdir()
        for idx in range(total_files - groups):
            parent = folders[idx % groups] if groups else ddir
            (parent / f"f_{idx:04d}.log").write_text(f"val={idx}\n", encoding="utf-8")
        rec, art = _workspace.capture_round_evidence(
            rdir,
            repo1,
            _workspace.CaptureRequest(
                round_num=1,
                instance="root/execute",
                agent_run_id=rid,
                baseline_head=head1,
                round_start_head=head1,
                evidence_drop_dir=ddir,
                expected_identity=_workspace.workspace_identity(repo1),
                expected_drop_identity=dident,
            ),
        )
        assert rec["evidence_entries_examined"] == min(total_files, 2048)
        assert rec["evidence_collection_limit_reached"] is exp_limit, tag
        assert rec["evidence_discovery_incomplete"] is exp_incomplete, tag
        assert rec["evidence_omitted_files"] == exp_omitted, tag
        assert len(rec["captured_evidence_files"]) == 64, tag
        hdr = (rdir / "artifacts" / art["uri"]).read_text(encoding="utf-8").split("## Workspace Receipt")[0]
        if exp_incomplete:
            assert "omitted count unknown" in hdr
        elif exp_omitted:
            assert f"{exp_omitted} evidence file" in hdr
        else:
            assert "Bounded capture" not in hdr


def test_evidence_capture_rejects_links_fifos_replacement_race_stop_and_sidecar_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Collector skips symlinks/FIFOs, rejects hardlinks and replacement races, honors STOP, and bounds 64-file sidecars."""
    repo, run_dir = tmp_path / "repo", tmp_path / "run"
    head = _init_git_repo(repo)
    run_dir.mkdir()
    run_id = "3" * 32
    drop, drop_ident = _workspace.create_round_evidence_dir(run_dir, 1, run_id)

    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("FORBIDDEN_OUTSIDE_SECRET\n", encoding="utf-8")
    (drop / "good_receipt.log").write_text("VERIFIED_OK\n", encoding="utf-8")
    (drop / "raced_receipt.log").write_text("ORIGINAL_CONTENT\n", encoding="utf-8")
    if os.name == "posix":
        os.symlink(outside_secret, drop / "sym.log")
        os.link(outside_secret, drop / "hardlink.log")
        os.mkfifo(drop / "pipe.fifo")

    # Simulate replacement race between Phase 1 discovery and Phase 2 reopen.
    orig_select = _workspace._select_drop_candidates

    def _raced_select(discovered: list[Any]) -> tuple[list[Any], int]:
        raced = drop / "raced_receipt.log"
        if raced.exists():
            replacement = tmp_path / "replacement"
            replacement.write_text("REPLACED_CONTENT\n", encoding="utf-8")
            with raced.open("rb") if os.name == "posix" else nullcontext():
                replacement.replace(raced)
        return orig_select(discovered)

    monkeypatch.setattr(_workspace, "_select_drop_candidates", _raced_select)
    receipt, artifact = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            round_num=1,
            instance="root/execute",
            agent_run_id=run_id,
            baseline_head=head,
            round_start_head=head,
            evidence_drop_dir=drop,
            expected_identity=_workspace.workspace_identity(repo),
            expected_drop_identity=drop_ident,
        ),
    )
    monkeypatch.setattr(_workspace, "_select_drop_candidates", orig_select)
    md = (run_dir / "artifacts" / artifact["uri"]).read_text(encoding="utf-8")
    assert "VERIFIED_OK" in md
    assert "FORBIDDEN_OUTSIDE_SECRET" not in md
    assert "REPLACED_CONTENT" not in md
    expected_failures = 2 if os.name == "posix" else 1  # hardlink + replacement race
    assert receipt["evidence_read_failures"] == expected_failures

    # Interrupt within the public capture path and reuse the same reservation.
    retry_id = "5" * 32
    retry_drop, retry_identity = _workspace.create_round_evidence_dir(run_dir, 1, retry_id)
    (retry_drop / "receipt.log").write_text("retained")
    for phase in ("discovery", "read"):
        stopped = []

        target = "_scan_bounded_entries" if phase == "discovery" else "_select_drop_candidates"
        original = getattr(_workspace, target)

        def interrupt(*args, signal=stopped, operation=original, **kwargs):
            signal.append(True)
            return operation(*args, **kwargs)

        request = _workspace.CaptureRequest(
            round_num=1, instance="root/execute", agent_run_id=retry_id,
            baseline_head=head, round_start_head=head, evidence_drop_dir=retry_drop,
            expected_drop_identity=retry_identity, stop_requested=lambda signal=stopped: bool(signal),
        )
        with monkeypatch.context() as patch:
            patch.setattr(_workspace, target, interrupt)
            with pytest.raises(_workspace.CaptureStoppedError):
                _workspace.capture_round_evidence(run_dir, repo, request)
        assert not list((run_dir / "artifacts").rglob(f"*{retry_id}*"))
    stopped.clear()
    recovered, _ = _workspace.capture_round_evidence(run_dir, repo, request)
    assert recovered["captured_evidence_files"][0]["included"]

    # 64 long escaped filenames + large git metadata remain within sidecar (256 KiB) and artifact (8 MiB) limits.
    run_dir_big = tmp_path / "run-big"
    run_dir_big.mkdir()
    run_id_big = "4" * 32
    drop_big, drop_ident_big = _workspace.create_round_evidence_dir(run_dir_big, 1, run_id_big)
    nested = drop_big / ("d" * 40) / ("e" * 40)
    nested.mkdir(parents=True)
    for idx in range(64):
        (nested / (f"receipt_{idx:02d}_" + "q" * 80 + ".log")).write_text(f"ok-{idx}\n", encoding="utf-8")
    rec_big, art_big = _workspace.capture_round_evidence(
        run_dir_big,
        repo,
        _workspace.CaptureRequest(
            round_num=1,
            instance="root/execute",
            agent_run_id=run_id_big,
            baseline_head=head,
            round_start_head=head,
            evidence_drop_dir=drop_big,
            expected_identity=_workspace.workspace_identity(repo),
            expected_drop_identity=drop_ident_big,
        ),
    )
    assert art_big["size"] <= _workspace.MAX_WORKSPACE_ARTIFACT_BYTES
    sidecar_size = (run_dir_big / "artifacts" / "workspace" / f"ws-{run_id_big}.receipt.json").stat().st_size
    assert sidecar_size <= _workspace._MAX_RECEIPT_SIDECAR_BYTES
    assert _workspace.load_verified_round_capture(
        run_dir_big, instance="root/execute", agent_run_id=run_id_big, expected_round=1,
    ) == (rec_big, art_big)


def test_trial_review_validation_limits_and_malformed_feedback_errors() -> None:
    """validate_trial_review_document accepts 521/2,048-char summaries and rejects 2,049-char, malformed, or mismatched reviews."""
    base_sha = "a" * 40
    cand_sha = "b" * 40

    def _doc(payload_text: str, decision: str = "request-changes") -> dict[str, Any]:
        return {"summary": "Reviewed", "decision": decision, "artifacts": {"response": payload_text}}

    for summary_len in (521, 2048):
        payload = json.dumps({
            "candidate_disposition": "advance_incumbent",
            "measured_candidate": cand_sha,
            "comparator_commit": base_sha,
            "measured_delta_summary": "测" * summary_len,
            "falsified_constraints": [],
        })
        validated = _agent_receipts.validate_trial_review_document(
            _doc(payload), expected_candidate=cand_sha, expected_comparator=base_sha,
        )
        assert len(validated["measured_delta_summary"]) == summary_len

    trial = {**validated, "measured_delta_summary": ""}
    for key in ("measured_delta_summary", "falsified_constraints"):
        missing = {k: v for k, v in trial.items() if k != key}
        with pytest.raises(_agent_receipts.InvalidTrialFeedbackError) as exc:
            _agent_receipts.validate_trial_review_document(_doc(json.dumps(missing)))
        assert exc.value.field == key
        assert _agent_receipts.trial_fields("root/review", missing) == {}
    for size in (2048, 2049):
        item = "é" * 1023 + "x" * (size - 2048)
        text = json.dumps({**trial, "falsified_constraints": [item]}, ensure_ascii=False)
        if size == 2048:
            assert _agent_receipts.validate_trial_review_document(_doc(text))["falsified_constraints"] == [item]
        else:
            with pytest.raises(_agent_receipts.InvalidTrialFeedbackError, match="entry exceeds"):
                _agent_receipts.validate_trial_review_document(_doc(text))
    full = json.dumps(trial).ljust(32768)
    assert _agent_receipts.validate_trial_review_document(_doc(full)) == trial
    with pytest.raises(_agent_receipts.InvalidTrialFeedbackError, match="32768"):
        _agent_receipts.validate_trial_review_document(_doc(full + " "))

    # 2,049 chars fails with typed diagnostic.
    over_payload = json.dumps({
        "candidate_disposition": "advance_incumbent",
        "measured_candidate": cand_sha,
        "comparator_commit": base_sha,
        "measured_delta_summary": "测" * 2049,
        "falsified_constraints": [],
    })
    with pytest.raises(_agent_receipts.InvalidTrialFeedbackError) as over_exc:
        _agent_receipts.validate_trial_review_document(
            _doc(over_payload), expected_candidate=cand_sha, expected_comparator=base_sha,
        )
    assert over_exc.value.diagnostic() == {
        "field": "measured_delta_summary",
        "reason": "exceeds_max_chars",
        "limit": 2048,
        "actual": 2049,
    }

    # Malformed JSON, wrong candidate, wrong comparator, and diagnostic_only with changed commit all fail cleanly.
    with pytest.raises(_agent_receipts.InvalidTrialFeedbackError) as bad_json:
        _agent_receipts.validate_trial_review_document(
            _doc("```json\n{}\n```"), expected_candidate=cand_sha, expected_comparator=base_sha,
        )
    assert bad_json.value.reason == "invalid_json"

    wrong_cand = json.dumps({
        "candidate_disposition": "advance_incumbent",
        "measured_candidate": "c" * 40,
        "comparator_commit": base_sha,
        "measured_delta_summary": "ok",
        "falsified_constraints": [],
    })
    with pytest.raises(_agent_receipts.InvalidTrialFeedbackError) as cand_exc:
        _agent_receipts.validate_trial_review_document(
            _doc(wrong_cand), expected_candidate=cand_sha, expected_comparator=base_sha,
        )
    assert (cand_exc.value.field, cand_exc.value.reason) == ("measured_candidate", "commit_mismatch")

    wrong_comp = json.dumps({
        "candidate_disposition": "advance_incumbent",
        "measured_candidate": cand_sha,
        "comparator_commit": "d" * 40,
        "measured_delta_summary": "ok",
        "falsified_constraints": [],
    })
    with pytest.raises(_agent_receipts.InvalidTrialFeedbackError) as comp_exc:
        _agent_receipts.validate_trial_review_document(
            _doc(wrong_comp), expected_candidate=cand_sha, expected_comparator=base_sha,
        )
    assert (comp_exc.value.field, comp_exc.value.reason) == ("comparator_commit", "commit_mismatch")

    bad_diag = json.dumps({
        "candidate_disposition": "diagnostic_only",
        "measured_candidate": cand_sha,
        "comparator_commit": base_sha,
        "measured_delta_summary": "ok",
        "falsified_constraints": [],
    })
    with pytest.raises(_agent_receipts.InvalidTrialFeedbackError) as diag_exc:
        _agent_receipts.validate_trial_review_document(
            _doc(bad_diag), expected_candidate=cand_sha, expected_comparator=base_sha,
        )
    assert diag_exc.value.reason == "diagnostic_only_requires_unchanged_commit"


@pytest.mark.skipif(sys.platform != "linux" or importlib.util.find_spec("mcp") is None, reason="Requires Linux Task MCP")
@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("crash", ["before_event", "after_event", "after_commit"])
def test_invalid_trial_feedback_prevents_silent_rollback_recovers_after_crash_and_retries_review_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: str,
) -> None:
    """Oversized review feedback fails pre-persistence without silent rollback, survives crash recovery, and retries review only."""
    from ergora.autopilot import _events, observer_input

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    incumbent_head = _init_git_repo(repo)
    projects.create(state, "opt-demo", repo)
    call_counts = {"plan": 0, "execute": 0, "review": 0}
    candidate_box: dict[str, str] = {}

    def stub_agy_cmd(self, request):
        cid = f"review-{sum(call_counts.values())}"
        init_ev: dict[str, Any] = {"event": "init", "conversation_id": cid, "init": {"cwd": str(request.cwd)}}
        if request.mode == "task-mcp":
            init_ev["init"]["agent"] = "ergora-task-mcp"
        mcp_argv = [request.task_mcp["command"], *request.task_mcp["args"]] if request.task_mcp else []
        if request.role == "experiment-planner":
            call_counts["plan"] += 1
            reply = {"summary": "Plan", "artifacts": {"response": "Try kernel fusion"}}
            exec_script = ""
            read_ws = False
        elif request.role == "implementer":
            call_counts["execute"] += 1
            reply = {"summary": "Executed", "artifacts": {"response": "Committed candidate"}}
            exec_script = (
                f"import pathlib, subprocess; "
                f"ws = pathlib.Path({str(repo)!r}); "
                "(ws / 'model.py').write_text('VALUE = 2\\n', encoding='utf-8'); "
                "subprocess.run(['git', 'add', 'model.py'], cwd=ws, check=True); "
                "subprocess.run(['git', 'commit', '-qm', 'candidate change'], cwd=ws, check=True)"
            )
            read_ws = False
        else:
            call_counts["review"] += 1
            cand = candidate_box.get("head") or _workspace.git_head(repo)
            assert cand is not None
            candidate_box["head"] = cand
            if call_counts["review"] == 1:
                # 2,049-char summary must fail pre-persistence as typed invalid_trial_feedback.
                summary_text = "测" * 2049
                decision = "request-changes"
                read_ws = False
            else:
                # 2,048-char summary with verified workspace artifact read must succeed and advance incumbent.
                summary_text = "测" * 2048
                decision = "approve"
                read_ws = True
            reply = {
                "summary": "Reviewed",
                "decision": decision,
                "artifacts": {
                    "response": json.dumps({
                        "candidate_disposition": "advance_incumbent",
                        "measured_candidate": cand,
                        "comparator_commit": incumbent_head,
                        "measured_delta_summary": summary_text,
                        "falsified_constraints": [],
                    })
                },
            }
            exec_script = ""

        lines = [
            json.dumps(init_ev),
            json.dumps({"event": "step_update", "conversation_id": cid, "step_update": {"conversation_id": cid, "step_type": "user_input"}}),
            json.dumps({
                "event": "result",
                "conversation_id": cid,
                "result": {
                    "conversation_id": cid,
                    "status": "SUCCESS",
                    "num_turns": 1,
                    "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                    "structured_output": reply,
                },
            }),
        ]
        program = (
            "import json, subprocess, sys\n"
            "mcp_argv, exec_code, read_ws, cid = json.loads(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3]), sys.argv[4]\n"
            "if exec_code:\n"
            "    exec(exec_code)\n"
            "p = subprocess.Popen(mcp_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) if mcp_argv else None\n"
            "def rpc(msg):\n"
            "    p.stdin.write(json.dumps(msg) + '\\n')\n"
            "    p.stdin.flush()\n"
            "    return json.loads(p.stdout.readline()) if 'id' in msg else None\n"
            "extra_events = []\n"
            "if p:\n"
            "    rpc({'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-03-26','capabilities':{},'clientInfo':{'name':'t','version':'1'}}})\n"
            "    rpc({'jsonrpc':'2.0','method':'notifications/initialized'})\n"
            "    rpc({'jsonrpc':'2.0','id':2,'method':'tools/list'})\n"
            "    if read_ws:\n"
            "        listed = json.loads(rpc({'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'list','arguments':{}}})['result']['content'][0]['text'])\n"
            "        for idx, res in enumerate([r for r in listed['files'] if r['uri'].startswith('workspace/')], 10):\n"
            "            out = rpc({'jsonrpc':'2.0','id':idx,'method':'tools/call','params':{'name':'read','arguments':{'path':res['uri'],'offset':0,'max_bytes':4096}}})['result']['content'][0]['text']\n"
            "            extra_events.append(json.dumps({'event':'step_update','conversation_id':cid,'step_update':{'conversation_id':cid,'step_type':'tool','state':'DONE','tool_name':'mcp_ergora_task_read','tool_info':{'name':'mcp_ergora_task_read','output':out}}}))\n"
            "    p.stdin.close()\n"
            "    p.wait()\n"
            "in_lines = sys.stdin.read().splitlines()\n"
            "sys.stdout.write('\\n'.join([*in_lines[:-1], *extra_events, in_lines[-1]]) + '\\n')\n"
        )
        return [sys.executable, "-c", program, json.dumps(mcp_argv), exec_script, json.dumps(read_ws), cid], "\n".join(lines) + "\n"

    monkeypatch.setattr(AntigravityBackend, "command", stub_agy_cmd)
    admitted = engine.start_run(
        state,
        raw_config={
            "project": "opt-demo",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo),
            "goal": "Verify typed invalid_trial_feedback and review-only retry",
            "auto_accept": True,
            "budget": {"max_rounds": 1},
            "routing": {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "allow_provider_switch": True,
                "backend_reason": "native AntigravityBackend stub test",
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    charge_before = []
    commit_leaf = _scheduler.commit_single_leaf_in_batch_locked
    append_event = _events.append_event

    def interrupted_event(directory, name, details, **kwargs):
        if name == "leaf_failed" and crash != "after_commit":
            if crash == "after_event":
                append_event(directory, name, details, **kwargs)
            raise RuntimeError("Interrupted review")
        return append_event(directory, name, details, **kwargs)

    def interrupted_commit(ctx, run, ticket, outcome, elapsed, **kwargs):
        if ticket.leaf["path"] == "root/review":
            charge_before.append(run["execution_elapsed_seconds"])
            commit_leaf(ctx, run, ticket, outcome, 4.375, **kwargs)
            raise RuntimeError("Interrupted review")
        return commit_leaf(ctx, run, ticket, outcome, elapsed, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(_events, "append_event", interrupted_event)
        patch.setattr(_scheduler, "commit_single_leaf_in_batch_locked", interrupted_commit)
        with pytest.raises(RuntimeError, match="Interrupted review"):
            engine.advance_run(State(state.root), admitted["run_id"])
    failed = engine.advance_run(State(state.root), admitted["run_id"])
    assert failed["node_states"]["root/execute"]["status"] == "completed", failed.get("stop_reason")
    assert failed["status"] == "failed"
    assert failed["round"] == 1
    assert failed.get("settlement") is None
    assert failed["working_incumbent_head"] == incumbent_head
    candidate_head = _workspace.git_head(repo)
    assert candidate_head is not None and candidate_head != incumbent_head  # zero silent rollback!
    rev_state = failed["node_states"]["root/review"]
    assert rev_state["status"] == "failed"
    assert rev_state["failure_kind"] == _agent_receipts.INVALID_TRIAL_FEEDBACK

    # Native attempt recorded terminal failed with preserved provider result and stage_timing.
    rev_attempt_id = rev_state["last_run_id"]
    observed_rev = runs.inspect_run(State(state.root), "opt-demo", rev_attempt_id)
    assert observed_rev["run"]["status"] == "failed"
    assert observed_rev["run"]["failure_kind"] == _agent_receipts.INVALID_TRIAL_FEEDBACK
    assert observed_rev["run"]["host_validation"]["provider_status"] == "succeeded"
    assert observed_rev["result"]["available"] is True
    assert observed_rev["stage_timing"]["status"] == "succeeded"

    # Observer input verifies the host-validation failure without falsifying provider telemetry.
    run_dir = state.root / "autopilot" / "runs" / admitted["run_id"]
    _tokens, _signals = observer_input._failed_lesson(State(state.root, read_only=True), run_dir, failed)
    assert _signals[0]["signature"] == f"host_validation/{_agent_receipts.INVALID_TRIAL_FEEDBACK}"
    snapshot_digest = workflow_definitions.inspect_manifest(run_dir / "manifest")["manifest"]["root"]["digest"]
    lessons = observer_input.lesson_evidence(State(state.root), "opt-demo", admitted["run_id"], snapshot_digest)
    assert lessons["verified"] is True, lessons
    assert lessons["terminal_status"] == "failed"
    assert lessons["signals"][0]["signature"] == f"host_validation/{_agent_receipts.INVALID_TRIAL_FEEDBACK}"

    assert not _store.active_in_flight_list(failed)
    assert "pending_window_seconds" not in failed
    assert failed["execution_elapsed_seconds"] > charge_before[0]
    failed_events = [
        ev["details"] for ev in _events._iter_events(_events._events_path(run_dir))
        if ev["event"] == "leaf_failed" and ev["details"].get("agent_run_id") == rev_attempt_id
    ]
    assert len(failed_events) == 1
    assert failed_events[0]["elapsed_seconds"] == rev_state["elapsed_seconds"]
    if crash == "before_event":
        assert failed_events[0]["reconciled"] is True
    else:
        assert rev_state["elapsed_seconds"] == 4.375
        assert failed["execution_elapsed_seconds"] >= charge_before[0] + 4.375 - 0.0001

    # Review-only retry retains completed plan/execute/capture/candidate HEAD and advances incumbent on valid 2,048-char summary.
    completed = engine.retry_failed_run(State(state.root), admitted["run_id"])
    assert completed["status"] == "completed", completed.get("stop_reason")
    assert completed["execution_elapsed_seconds"] > failed["execution_elapsed_seconds"]
    assert call_counts == {"plan": 1, "execute": 1, "review": 2}
    assert completed["working_incumbent_head"] == candidate_head
    assert completed["settlement"]["candidate_disposition"] == "advance_incumbent"
    assert len(completed["settlement"]["measured_delta_summary"]) == 2048


def test_trial_settlement_records_downgrade_reason_and_event_on_missing_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legitimate host override from advance_incumbent persists downgrade_reason and emits trial_disposition_downgraded."""
    from ergora.autopilot import _events

    # End-to-end host override when workspace_repo_view is unavailable during capture.
    monkeypatch.setattr(_workspace, "_freeze_workspace_repo_view", lambda *a, **k: (None, "snapshot_too_large"))
    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    incumbent = _init_git_repo(repo)
    projects.create(state, "opt-demo", repo)
    cand_box: dict[str, str] = {}

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        path = req["leaf"]["path"]
        if path == "root/plan":
            return {"status": "succeeded", "summary": "plan", "result": {"artifacts": {"response": "try opt"}}}
        if path == "root/execute":
            (repo / "model.py").write_text("VALUE = 9\n", encoding="utf-8")
            subprocess.run(["git", "add", "model.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "candidate"], cwd=repo, check=True)
            cand_box["head"] = _workspace.git_head(repo) or ""
            return {"status": "succeeded", "summary": "executed", "result": {"artifacts": {"response": "done"}}}
        return {
            "status": "succeeded",
            "summary": "reviewed",
            "verdict": "request-changes",
            "result": {
                "decision": "request-changes",
                "artifacts": {
                    "response": json.dumps({
                        "candidate_disposition": "advance_incumbent",
                        "measured_candidate": cand_box["head"],
                        "comparator_commit": incumbent,
                        "measured_delta_summary": "Measured +15% gain.",
                        "falsified_constraints": [],
                    })
                },
            },
        }

    run = engine.start_run(
        state,
        raw_config={
            "project": "opt-demo",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo),
            "goal": "Verify downgrade_reason on host override",
            "auto_accept": True,
            "budget": {"max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "awaiting_acceptance"
    settlement = run["settlement"]
    assert settlement["candidate_disposition"] == "discard_to_incumbent"
    assert settlement["requested_disposition"] == "advance_incumbent"
    assert settlement["downgrade_reason"] == "missing_workspace_repo_view"
    assert _workspace.git_head(repo) == incumbent
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    downgrade_events = [
        ev for ev in _events._iter_events(_events._events_path(run_dir))
        if ev.get("event") == "trial_disposition_downgraded"
    ]
    assert len(downgrade_events) == 1
    assert downgrade_events[0]["details"]["downgrade_reason"] == "missing_workspace_repo_view"


def test_workspace_admission_rejects_dirty_tree_and_untracked_symlink_before_dispatch(
    tmp_path: Path,
) -> None:
    """Dirty tracked files, untracked files, and untracked symlinks fail fast at admission with zero leaves dispatched."""
    for kind in ("tracked", "untracked", "symlink"):
        state = State(tmp_path / f"home-{kind}")
        repo = tmp_path / f"repo-{kind}"
        _init_git_repo(repo)
        projects.create(state, "demo", repo)
        if kind == "tracked":
            (repo / "model.py").write_text("VALUE = 999\n", encoding="utf-8")
        elif kind == "untracked":
            (repo / "scratch.tmp").write_text("untracked\n", encoding="utf-8")
        elif os.name == "posix":
            os.symlink(tmp_path, repo / "stray_link")
        else:
            continue

        dispatched = []
        with pytest.raises(ValueError, match="Refusing workspace admission on dirty workspace working tree"):
            engine.start_run(
                state,
                raw_config={
                    "project": "demo",
                    "workflow": "training-optimization-loop",
                    "workspace_dir": str(repo),
                    "goal": f"Reject dirty {kind} workspace before dispatch",
                    "auto_accept": True,
                    "budget": {"max_rounds": 1},
                },
                options=engine.StartOptions(
                    leaf_runner=lambda req, sink=dispatched: sink.append(req) or {"status": "succeeded"},
                ),
            )
        assert dispatched == []
        runs_root = state.root / "autopilot" / "runs"
        assert not runs_root.exists() or list(runs_root.iterdir()) == []



@pytest.mark.parametrize("byte", [b" ", b"\xff"])
def test_collector_charges_retained_utf8_including_whitespace(tmp_path, byte):
    for index in range(64):
        (tmp_path / f"{index}.txt").write_bytes(byte * 16384)
    result = _workspace._collect_drop_files(tmp_path, byte_budget=131072)
    assert 0 < sum(len(body.encode()) for _, body, _, _ in result.files) <= 131072
    assert result.omitted_by_budget > 0 and result.omitted_by_count == 0


@pytest.mark.parametrize("fallback", [True, False])
def test_capture_rechecks_file_size_and_discovery_errors(tmp_path, monkeypatch, fallback):
    target = tmp_path / "result.txt"
    target.write_bytes(b"before")
    if fallback:
        monkeypatch.setattr(_workspace, "pinned_directory", lambda path: nullcontext(None))
    select = _workspace._select_drop_candidates

    def mutate(items):
        target.write_bytes(b"after")
        return select(items)

    with monkeypatch.context() as patch:
        patch.setattr(_workspace, "_select_drop_candidates", mutate)
        result = _workspace._collect_drop_files(tmp_path)
    assert result.read_failures == 1 and not result.files

    read = _workspace._read_bounded_stream

    def unstable(*args, **kwargs):
        value = read(*args, **kwargs)
        target.write_bytes(b"modified")
        return value

    if os.name == "posix":
        with monkeypatch.context() as patch:
            patch.setattr(_workspace, "_read_bounded_stream", unstable)
            result = _workspace._collect_drop_files(tmp_path)
        assert result.read_failures == 1 and not result.files

    def unavailable(*args):
        raise OSError("Directory unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", unavailable)
        result = _workspace._collect_drop_files(tmp_path)
    assert result.discovery_incomplete and result.read_failures


def test_rank_dump_sampling_keeps_sibling_receipts_and_is_deterministic(tmp_path, monkeypatch):
    repo, directory = tmp_path / "repo", tmp_path / "run"
    head = _init_git_repo(repo)
    directory.mkdir()
    attempt = "7" * 32
    drop, identity = _workspace.create_round_evidence_dir(directory, 1, attempt)
    ranks = drop / "raw_ranks"
    ranks.mkdir()
    for idx in reversed(range(300)):
        (ranks / f"{idx:04}.log").write_text(str(idx))
    for folder in ("summary", "parity"):
        (drop / folder).mkdir()
        (drop / folder / "receipt.log").write_text(f"{folder} passed")
    receipt, artifact = _workspace.capture_round_evidence(
        directory, repo, _workspace.CaptureRequest(
            round_num=1, instance="root/execute", agent_run_id=attempt, baseline_head=head,
            round_start_head=head, evidence_drop_dir=drop, expected_drop_identity=identity,
        ),
    )
    assert receipt["evidence_entries_examined"] == 3 + 128 + 2
    assert receipt["evidence_discovery_incomplete"] and receipt["evidence_oversized_dirs"] == 1
    assert receipt["evidence_omitted_files"] is None and not receipt["evidence_walk_exhausted"]
    captured = {f["path"] for f in receipt["captured_evidence_files"] if f["included"]}
    assert captured == {"summary/receipt.log", "parity/receipt.log", *(f"raw_ranks/{i:04}.log" for i in range(62))}
    assert _workspace.load_verified_round_capture(
        directory, instance="root/execute", agent_run_id=attempt, expected_round=1,
    ) == (receipt, artifact)
    monkeypatch.setattr(_workspace, "_MAX_WALK_ENTRIES", 52)
    limited = _workspace._collect_drop_files(drop)
    assert limited.walk_exhausted and limited.visited == 52 and limited.oversized_dirs == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace capture requires Linux")
def test_evidence_directory_keeps_large_table_queryable_and_bound(tmp_path):
    import hashlib

    repo, directory = tmp_path / "repo", tmp_path / "run"
    head = _init_git_repo(repo)
    directory.mkdir()
    attempt = "9" * 32
    drop, identity = _workspace.create_round_evidence_dir(directory, 1, attempt)
    (drop / "trial").mkdir()
    raw = b"rank\tstep\n" + b"1\t100\n" * 34000 + b"2\t999\n"
    (drop / "trial/steps.tsv").write_bytes(raw)
    (drop / "partial.bin").write_bytes(b"\xff\0")
    (drop / "receipt.log").write_text("small receipt")
    request = _workspace.CaptureRequest("root/execute", attempt, 1, head, head, drop, expected_drop_identity=identity)
    receipt, artifact = _workspace.capture_round_evidence(directory, repo, request)
    prefix = f"workspace/evidence-{attempt}/"
    uri = prefix + "trial/steps.tsv"
    index = (directory / "artifacts" / prefix / "INDEX.md").read_bytes()
    assert len(index) <= 4096 and hashlib.sha256(raw).hexdigest().encode() in index
    markdown = (directory / "artifacts" / artifact["uri"]).read_bytes()
    assert len(markdown) < 32768 and b"small receipt" in markdown and b"trial/steps.tsv" in markdown
    assert b"2\t999" not in markdown and b"INDEX.md" in markdown
    grants = _store.verify_workspace_artifact_grants(directory, [artifact], verify=True)
    assert set(grants) == {artifact["uri"], prefix + "INDEX.md", prefix + "receipt.log", prefix + "partial.bin", uri}
    assert (directory / "artifacts" / prefix / "partial.bin").read_bytes() == b"\xff\0"
    scope = {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "a" * 32, "input_digest": "b" * 64,
             "instance": "root/review", "tools": ["list", "query", "read"], "files": {}, "external_artifacts": grants}
    with mcp.ResourceView(scope) as view:
        assert view.read(uri, start_line=34002)["content"] == "2\t999\n"
        result = view.query(uri, "structured_filter", {"mode": "regex", "pattern": "999"})
        assert result["result"]["matches"] == ["2\t999"]
    assert receipt["captured_evidence_files"] and not receipt["truncated_evidence_files"]
    target = directory / "artifacts" / uri
    assert target.read_bytes() == raw and not target.stat().st_mode & 0o222
    target.chmod(0o600)
    target.write_bytes(raw.replace(b"999", b"000"))
    target.chmod(0o400)
    with pytest.raises(ValueError):
        _workspace.load_verified_round_capture(directory, instance="root/execute", agent_run_id=attempt)
