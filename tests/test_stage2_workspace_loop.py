"""Contract tests for Stage-2 Antigravity workspace-task-mcp, controlled Autopilot loop, and note relay."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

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
    assert backends.scoped_mode("workspace-task-mcp", external_artifacts={"a": {}}, repo_view=None) == "workspace-task-mcp"


def test_training_optimization_loop_blocks_without_workspace_dir(tmp_path: Path) -> None:
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _register_project(state, repo)

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Push MFU above 40%",
        },
        options=engine.StartOptions(
            leaf_runner=lambda _: {"status": "succeeded", "summary": "should not run"},
        ),
    )
    assert run["status"] == "awaiting_decision"
    assert run["pending_decision"]["kind"] == "workspace_handoff_required"
    assert run["pending_decision"]["options"] == ["abort"]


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
        if path == "root/execute":
            ws = req["workspace_dir"]
            drop_dir = req["round_evidence_dir"]
            assert ws == repo.resolve()
            assert drop_dir is not None and drop_dir.is_dir()
            # Simulate an active mid-run operator note arriving while round 1 execute is running.
            if round_num == 1:
                engine.append_note(state, req["run_id"], injected_note)
            (ws / "model.py").write_text(f"VALUE = {round_num + 1}\n", encoding="utf-8")
            subprocess.run(["git", "add", "model.py"], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-qm", f"opt round {round_num}"], cwd=ws, check=True)
            (drop_dir / f"bench_r{round_num}.json").write_text(
                json.dumps({"round": round_num, "mfu": 35.0 if round_num == 1 else 41.2}),
                encoding="utf-8",
            )
            return {"status": "succeeded", "summary": f"committed round {round_num}", "response": f"round {round_num} done"}
        assert path == "root/review"
        # Downstream reviewer must receive the host-verified workspace receipt and mid-run note.
        assert "Host-Verified Workspace Receipt" in req["task_text"]
        assert f"opt round {round_num}" in req["task_text"]
        assert f"bench_r{round_num}.json" in req["task_text"]
        assert injected_note in req["task_text"]
        if round_num == 1:
            return {
                "status": "succeeded",
                "summary": "MFU 35.0% below 40% target; optimize model_cost next",
                "verdict": "request-changes",
                "response": "Keep round 1 commit; next round reduce model_cost.",
            }
        return {
            "status": "succeeded",
            "summary": "MFU 41.2% verified with parity",
            "verdict": "approve",
            "response": "Target exceeded and verified.",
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
        (1, "root/execute"),
        (1, "root/review"),
        (2, "root/execute"),
        (2, "root/review"),
    ]
    # Round 2 execute received BOTH the round-1 reviewer feedback and the mid-run operator note.
    r2_exec_task = seen_tasks[2][2]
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

    # P1 #6: Approving without a verified task-mcp read receipt on the workspace artifact is rejected.
    ws_art = [{"uri": "workspace/ws-" + "a" * 32 + ".md", "sha256": "c" * 64}]
    with pytest.raises(ValueError, match="without a verified task-mcp read receipt"):
        _agent_receipts.verify_workspace_artifact_reads(
            {"external_reads": {}}, ws_art, role="reviewer", verdict="approve",
        )
    # Request-changes does not require reading; approve succeeds once a matching digest read is present.
    _agent_receipts.verify_workspace_artifact_reads(
        {"external_reads": {}}, ws_art, role="reviewer", verdict="request-changes",
    )
    _agent_receipts.verify_workspace_artifact_reads(
        {"external_reads": {ws_art[0]["uri"]: {"sha256": "c" * 64, "size": 100, "bytes_read": 100}}},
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
    assert "untouched_owner.py" in repo_view["files"]
    assert "forked_caller.py" in repo_view["files"]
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
    hits = view.grep("canonical_resolver")["hits"]
    assert any(hit["uri"] == "repo/untouched_owner.py" for hit in hits)
    assert any(hit["uri"] == "repo/forked_caller.py" for hit in view.grep("duplicate_resolver")["hits"])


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


