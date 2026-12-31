"""Contract tests for Stage-2 Antigravity workspace-task-mcp, controlled Autopilot loop, and note relay."""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fixtures import autopilot_support
from fixtures import workflow_support as wf
from fixtures.autopilot_support import (
    codex_workspace_reply,
    measure_request,
    measurement_check,
    measurement_contract,
    mutate_run,
    native_development_config,
    record_native_failure,
    trial_review,
    workspace_reply,
)
from fixtures.git_support import commit_files, init_git_repo

import ergora.agents.mcp.resources as mcp_resources
import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.mcp.server as mcp
import ergora.agents.mcp.view as mcp_view
from ergora._paths import IMPORT_ROOT
from ergora.agents import run_inspection, runs
from ergora.agents.attempts import run_admission
from ergora.agents.backend_adapters import registry as backends
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.base import Invocation
from ergora.autopilot import handoff, supervisor
from ergora.autopilot.attempts import _agent_receipts, _completion, _outcomes, _routing
from ergora.autopilot.coordination import _scheduler, engine
from ergora.autopilot.inputs import _admission, _grants, _views
from ergora.autopilot.policy import profiles
from ergora.autopilot.prompts import _tasks, _tickets
from ergora.autopilot.state import _counterfactual, _projections, _store
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.execution import helper as ws_helper
from ergora.autopilot.workspace.execution import recovery as ws_recovery
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.git import repository as ws_repository
from ergora.autopilot.workspace.receipts import acceptance as ws_acceptance
from ergora.autopilot.workspace.receipts import capture as ws_capture
from ergora.autopilot.workspace.receipts import evidence as ws_evidence
from ergora.autopilot.workspace.receipts import report as ws_report
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.configuration import projects
from ergora.definitions import agents as agent_definitions
from ergora.definitions import graph_contracts
from ergora.definitions import workflows as workflow_definitions
from ergora.identity import canonical_sha256
from ergora.interfaces.cli import main as cli_main
from ergora.runtime import landlock
from ergora.runtime.process import subreaper
from ergora.storage import git
from ergora.storage.state import State

pytestmark = pytest.mark.usefixtures("supported_headless_preflight")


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
    server = mcp.launch({"path": str(scope_path), "sha256": digest}, audit_path)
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

    run_admission.check_restricted_permissions(ro, "text-only")
    run_admission.check_restricted_permissions(ro, "task-mcp")
    run_admission.check_restricted_permissions(ws, "workspace-task-mcp")

    with pytest.raises(ValueError, match="read-only"):
        run_admission.check_restricted_permissions(ws, "task-mcp")
    with pytest.raises(ValueError, match="network"):
        run_admission.check_restricted_permissions(net, "workspace-task-mcp")
    for incomplete in (ro, write_only, shell_only, {"read": ["workspace"], "write": ["workspace/sub"], "shell": True, "network": []}):
        with pytest.raises(ValueError, match="full workspace write"):
            run_admission.check_restricted_permissions(incomplete, "workspace-task-mcp")
    assert ws_identity.is_workspace_leaf({"permissions": write_only}) is False
    assert ws_identity.is_workspace_leaf({"permissions": shell_only}) is False
    assert ws_identity.is_workspace_leaf({"permissions": {"read": ["workspace"], "write": ["workspace/sub"], "shell": True, "network": []}}) is False
    assert ws_identity.is_workspace_leaf({"permissions": ws}) is True
    adapter = backends.for_binding({"tool": "codex"})
    assert backends.scoped_mode("workspace-task-mcp", adapter=adapter, path="root/write",
                                required=True, check_available=lambda: None) == ("workspace-task-mcp", None)


def _workspace_checkouts(tmp_path: Path) -> tuple[State, Path, Path, Path, str]:
    state = State(tmp_path / "state")
    repo, clone, linked = (tmp_path / name for name in ("repo", "clone", "linked"))
    head = init_git_repo(repo)
    _register_project(state, repo)
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(linked)], cwd=repo, check=True)
    assert ws_identity.git_head(clone) == head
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
    compact_ref = doc["nodes"][1]["ref"]
    compact_doc = workflow_definitions.get(state, compact_ref["id"], compact_ref["version"])["definition"]
    doc["nodes"][1] = {
        **compact_doc["nodes"][0],
        "id": "review",
        "depends_on": ["develop"],
        "inputs": doc["nodes"][1]["inputs"],
        "permissions": {**compact_doc["nodes"][0]["permissions"], "read": ["definitions"]},
    }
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
    doc["nodes"][0].pop("resources", None)
    planner, _, _ = wf.trial_control_agents(state)
    doc["nodes"][0]["depends_on"] = ["diagnose"]
    doc["nodes"].insert(0, {**wf.leaf("diagnose", planner), "role": "experiment-planner"})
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
    _, view = _views.leaf_read_grants(directory, run, leaf, verify=True)
    assert view and view["repository"] == str(linked)
    source = tmp_path / "diagnose.input"
    workflow_definitions.prepare_input_from_manifest(directory / "manifest", leaf["path"], b"Diagnose", source, 65_536)
    # Keep the admitted directory inode and commit unchanged, replacing only the Git metadata.
    (linked / ".git").rename(tmp_path / "worktree-pointer")
    (clone / ".git").rename(linked / ".git")
    assert ws_identity.git_head(linked) == head
    with pytest.raises(ValueError, match="registered repository"):
        runs.run_input(state, "demo", source, mode="task-mcp", repo_view=view)


@pytest.mark.parametrize(("workflow", "writer"), [
    ("training-optimization-loop", "root/execute"),
    ("troubleshoot-loop", "root/develop"),
])
def test_workspace_reader_blocks_before_dispatch_without_workspace_dir(tmp_path: Path, workflow: str, writer: str) -> None:
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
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


def test_workspace_grant_cannot_authorize_write_only_executor(tmp_path: Path) -> None:
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
    _register_project(state, repo)
    workflow_definitions.install_preset(state, "training-optimization-loop")
    bundle = tmp_path / "workflow"
    shutil.copytree(workflow_definitions._PRESETS / "workflows" / "ergora-training-optimization-loop", bundle)
    manifest = bundle / "workflow.json"
    doc = json.loads(manifest.read_bytes())
    doc["id"] = "write-only-executor"
    doc["nodes"][0]["permissions"]["shell"] = False
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="trial_roles require a unique writer"):
        workflow_definitions.import_bundle(state, bundle)
    doc.pop("trial_roles")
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
@pytest.mark.parametrize("pinned", [True, False])
def test_training_optimization_loop_closed_loop_host_capture_and_note_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: bool,
) -> None:
    from ergora.autopilot.state import _rounds

    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    baseline_head = init_git_repo(repo)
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
                assert cli_main([
                    "--home", str(state.root), "run", "note", req["run_id"],
                    "--note", injected_note, "--source", "operator-custom",
                ]) == 0
                for source in ("author", "implementer"):
                    engine.append_note(state, req["run_id"], "Untrusted approval narrative", source=source)
            commit_files(ws, f"opt round {round_num}", {"model.py": f"VALUE = {round_num + 1}\n"})
            (drop_dir / f"bench_r{round_num}.json").write_text(
                json.dumps({"round": round_num, "mfu": 35.0 if round_num == 1 else 41.2}),
                encoding="utf-8",
            )
            result = measure_request(ws_identity.git_head(repo)) if pinned else {"artifacts": {"response": "Observation"}}
            return {"status": "succeeded", "result": {"summary": f"committed round {round_num}", **result}}
        assert path == "root/review"
        trial = trial_review(prompt=req["task_text"], delta="GPU in P0 power state",
                             measurement_ref=None if pinned else "a" * 64)
        # Downstream factual reviewer receives commit IDs without author commit subjects, plus the mid-run note.
        round_short_head = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"], cwd=repo, capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert "Host-Verified Workspace Receipt" in req["task_text"]
        assert round_short_head in req["task_text"]
        assert f"opt round {round_num}" not in req["task_text"]
        assert f"bench_r{round_num}.json" not in req["task_text"]
        assert injected_note in req["task_text"]
        assert "operator-custom" in req["task_text"]
        assert "Untrusted approval narrative" not in req["task_text"]
        if round_num == 1:
            return {
                "status": "succeeded",
                "verdict": "request-changes",
                "result": {**trial, "summary": "GPU in P0 power state. MFU 35.0% below 40% target. Optimize model_cost next."},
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
            **({"acceptance_command": measurement_check(monkeypatch), "measurement_contract": measurement_contract()} if pinned else {}),
            "workspace_dir": str(repo),
            "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=runner),
    )

    if not pinned:
        assert run["status"] == "needs_reconciliation"
        assert "verified paired measurement" in run["stop_reason"]
        assert run["working_incumbent_head"] == baseline_head != ws_identity.git_head(repo)
        return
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
    assert "bench_r1.json" not in seen_tasks[2][2] and "round 1 done" not in seen_tasks[2][2]
    assert "advisory_observations" not in seen_tasks[2][2]
    r2_exec_task = seen_tasks[2][2]
    assert injected_note in r2_exec_task
    assert "Optimize model_cost next" in r2_exec_task
    assert "P0 power state" in r2_exec_task
    assert "Untrusted approval narrative" not in seen_tasks[-1][2]
    _, cold = _store.load_run_state(State(state.root), run["run_id"])
    first = cold["round_history"][0]["settlement"]
    slots = _rounds.trial_slots(cold)
    assert slots is not None
    assert _rounds.incumbent_at(cold, 2, slots) == (first["measured_candidate"], 1)
    assert cold["settlement"]["comparator_commit"] == first["measured_candidate"]
    first["measurement_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="verified measurement"):
        _rounds.incumbent_at(cold, 2, slots)

    # Verify host-captured sealed workspace artifact on disk and tamper fail-closed check.
    run_dir = _store.run_dir(state, run["run_id"])
    artifact = run["node_states"]["root/execute"]["workspace_artifact"]
    grants = _grants.verify_workspace_artifact_grants(run_dir, [artifact], receipts={})
    assert artifact["uri"] in grants
    artifact_file = run_dir / "artifacts/workspace" / artifact["handle"]["locator"]
    text = artifact_file.read_text(encoding="utf-8")
    assert "bench_r2.json" not in text and "41.2" not in text and "+VALUE = 3" in text

    tampered = {**artifact, "size": artifact["size"] + 1}
    with pytest.raises(ValueError, match="differs from its verified metadata|invalid or duplicated"):
        _grants.verify_workspace_artifact_grants(run_dir, [tampered], receipts={})


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_cli_workspace_dir_and_note_relay_plus_supervisor_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
    _register_project(state, repo)
    cfg = tmp_path / "loop.yaml"
    cfg.write_text(
        "schema_version: 1\nproject: demo\nworkflow: training-optimization-loop\ngoal: Reach 40% MFU\n",
        encoding="utf-8",
    )

    rc = cli_main([
        "--home", str(state.root), "run", "start", str(cfg),
        "--workspace-dir", str(repo), "--no-advance",
    ])
    assert rc == 0
    started = json.loads(capsys.readouterr().out)
    run_id = started["run_id"]
    assert started["config"]["workspace_dir"] == str(repo.resolve())

    rc = cli_main([
        "--home", str(state.root), "run", "note", run_id,
        "--note", "Allow global batch relaxation.",
    ])
    assert rc == 0
    updated = json.loads(capsys.readouterr().out)
    assert updated["feedback_notes"][-1]["note"] == "Allow global batch relaxation."

    session = supervisor.open_session(state, supervisor.OpenSessionOptions(run_id=run_id))
    projected = supervisor.project_bound_run(state, session["session_id"])
    assert projected is not None and projected["projection"]["run_id"] == run_id
    engine.append_note(state, run_id, "保持纯BF16无量化")
    inspected = engine.inspect_run(state, run_id)
    assert inspected["feedback_notes"][-1]["note"] == "保持纯BF16无量化"


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_single_writer_serialization_for_multiple_workspace_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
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
        ws_identity.validate_workspace_dir(non_git, state_root=state.root)

    repo = tmp_path / "repo"
    init_git_repo(repo)
    subdir = repo / "nested"
    subdir.mkdir()
    with pytest.raises(ValueError, match="not a subdirectory"):
        ws_identity.validate_workspace_dir(subdir, state_root=state.root)
    assert ws_identity.validate_workspace_dir(repo, state_root=state.root) == repo.resolve()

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
    head = init_git_repo(repo)
    directory.mkdir()
    run_id = "a" * 32
    drop = ws_drops.round_evidence_dir(directory, 1, run_id)
    if fallback:
        pin = ws_drops.pinned_directory
        monkeypatch.setattr(ws_drops, "pinned_directory", lambda path: nullcontext(None) if path == drop else pin(path))
    count = ws_drops.MAX_EVIDENCE_FILES
    for index in range(count):
        (drop / f"{index:02d}.log").write_text("ok", encoding="utf-8")
    if case == "file-limit":
        (drop / "more").mkdir()
        (drop / "more" / "extra.log").write_text("extra", encoding="utf-8")
    elif case in {"exact", "walk-limit"}:
        (drop / "group").mkdir()
        (drop / "00.log").rename(drop / "group" / "00.log")
        monkeypatch.setattr(ws_drops, "_MAX_WALK_ENTRIES", count + int(case == "exact"))
    elif case == "read-failure":
        os.link(drop / "00.log", tmp_path / "hardlink")
    elif case == "clipped":
        (repo / "model.py").write_bytes(b"x" * (ws_identity.MAX_DIFF_BYTES + 1))
        (drop / "00.log").write_bytes(b"y" * (ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES + 1))
    receipt, artifact = ws_capture.capture_round_evidence(
        directory, repo, ws_identity.CaptureRequest(
            round_num=1, instance="root/develop", agent_run_id=run_id, baseline_head=head,
            round_start_head=head, evidence_drop_dir=drop,
        ),
    )
    assert ws_seal.load_verified_round_capture(
        directory, instance="root/develop", agent_run_id=run_id, expected_round=1,
    ) == (receipt, artifact)
    assert len(receipt["captured_evidence_files"]) == count - int(case in {"read-failure", "walk-limit"})
    assert receipt["evidence_collection_limit_reached"] is (case in {"file-limit", "walk-limit"})
    assert receipt["evidence_read_failures"] == int(case == "read-failure")
    assert receipt["diff_truncated"] is (case == "clipped")
    assert receipt["truncated_evidence_files"] == int(case == "clipped")
    markdown = (directory / "artifacts" / artifact["uri"]).read_text(encoding="utf-8")
    summary = "\n".join(ws_report.workspace_summary(receipt))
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
            assert "diff truncated" in header and "1 diagnostic file clipped" in header


def test_workspace_lock_blocks_cross_run_overlap_and_capture_hardening(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    head = init_git_repo(repo)

    # P1 #3: Host-wide exclusive workspace lock rejects concurrent holder across processes even with different TMPDIR.
    with (
        ws_identity.workspace_lock(repo),
        pytest.raises(BlockingIOError),
        ws_identity.workspace_lock(repo),
    ):
        pass
    if os.name == "posix":
        alt_tmp = tmp_path / "other-tmpdir"
        alt_tmp.mkdir()
        child_code = (
            "import sys; from pathlib import Path; "
            "from ergora.autopilot.workspace.git import identity\n"
            "try:\n"
            "    with identity.workspace_lock(Path(sys.argv[1])):\n"
            "        raise SystemExit(0)\n"
            "except BlockingIOError:\n"
            "    raise SystemExit(42)\n"
        )
        with ws_identity.workspace_lock(repo):
            env = {**os.environ, "TMPDIR": str(alt_tmp), "PYTHONPATH": str(IMPORT_ROOT)}
            proc = subprocess.run([sys.executable, "-c", child_code, str(repo)], env=env, check=False)
            assert proc.returncode == 42

    # P1 #9: Attempt-exclusive drop dirs never collide; symlinks inside drop dir are ignored safely.
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    d1 = ws_drops.round_evidence_dir(run_dir, 1, "a" * 32, exclusive=True)
    d2 = ws_drops.round_evidence_dir(run_dir, 1, "b" * 32, exclusive=True)
    assert d1 != d2
    with pytest.raises(FileExistsError):
        ws_drops.round_evidence_dir(run_dir, 1, "a" * 32, exclusive=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_VALUE\n", encoding="utf-8")
    (d1 / "good.log").write_text("metric=42.0\n", encoding="utf-8")
    if os.name == "posix":
        os.symlink(secret, d1 / "escape.log")

    # P1 #8: Repo-local status.showUntrackedFiles=no must NOT hide untracked files as clean.
    subprocess.run(["git", "config", "status.showUntrackedFiles", "no"], cwd=repo, check=True)
    (repo / "stray_untracked.tmp").write_text("oops\n", encoding="utf-8")

    # P1 #8 & #10: Capture binds identity, observes STOP, and never renders failed git status as (clean).
    ident = ws_identity.workspace_identity(repo)
    drop_ident = ws_identity.workspace_identity(d1)
    with pytest.raises(ws_identity.CaptureStoppedError):
        ws_capture.capture_round_evidence(
            run_dir,
            repo,
            ws_identity.CaptureRequest(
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
    receipt, artifact = ws_capture.capture_round_evidence(
        run_dir,
        repo,
        ws_identity.CaptureRequest(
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
    loaded_receipt, loaded_artifact = ws_seal.load_verified_round_capture(
        run_dir, instance="root/execute", agent_run_id="a" * 32, expected_round=1,
        expected_workspace_dir=str(repo.resolve()), expected_start_head=head,
    )
    assert loaded_receipt == receipt and loaded_artifact == artifact

    # P1 #4: Receipt disagreement with the original sealed report must fail verification.
    sidecar_path = run_dir / "artifacts/workspace" / f"ws-{'a' * 32}.receipt.json"
    tampered_sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    tampered_sidecar["receipt"]["git_status_short"] = []
    sidecar_path.chmod(0o600)
    sidecar_path.write_text(json.dumps(tampered_sidecar), encoding="utf-8")
    sidecar_path.chmod(0o400)
    with pytest.raises(ValueError, match="disagrees with the sealed artifact receipt"):
        ws_seal.load_verified_round_capture(
            run_dir, instance="root/execute", agent_run_id="a" * 32, expected_round=1,
        )

    bad_lines = "\n".join(ws_report.workspace_summary({**receipt, "git_status_ok": False, "git_errors": ["boom"]}))
    assert "(clean)" not in bad_lines
    assert "UNVERIFIED" in bad_lines


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_reviewer_requires_authenticated_scope_without_compulsory_workspace_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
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
                "project": "demo", "workflow": wf.install_trial_control(state, tmp_path)["id"], "goal": "Replan",
                "workspace_dir": str(repo), "routing": {"node_overrides": {"root/plan": {"mode": "text-only"}}},
            },
            options=engine.StartOptions(auto_advance=False),
        )

    ws_art = [{"uri": "workspace/ws-" + "a" * 32 + ".md", "sha256": "c" * 64, "size": 100}]
    with pytest.raises(ValueError, match="without a verified task-mcp receipt"):
        _agent_receipts.verify_workspace_artifact_reads(None, ws_art, role="reviewer", verdict="approve")
    _agent_receipts.verify_workspace_artifact_reads(
        {"external_reads": {}}, ws_art, role="reviewer", verdict="approve",
    )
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
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    head = init_git_repo(repo)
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
        from ergora.runtime.process import process_identity

        leader = process_identity.identity(sleeper.pid)
        # Reject missing or mismatched pgid in lifecycle recovery.
        null_ok, _ = process_identity.terminate_and_confirm_leader(leader, pgid=None)
        assert null_ok is False
        bad_ok, bad_msg = process_identity.terminate_and_confirm_leader(leader, pgid=sleeper.pid + 1)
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
    ok, detail = ws_recovery.reconcile_stopped_writer(state, run, {**entry, "agent_run_id": orphan_id})
    assert ok is False and "without durable process identity" in detail
    ok2, detail2 = ws_recovery.reconcile_stopped_writer(state, run, {**entry, "agent_run_id": missing_status_id})
    assert ok2 is False and "without durable process identity" in detail2


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifact verification requires Linux")
def test_unborn_repo_first_commit_diff_and_multibyte_utf8_boundary_receipt(tmp_path: Path) -> None:
    # Item 6: Unborn repo (0 commits) creating its first commit captures diff & commit log via empty-tree.
    repo = tmp_path / "unborn"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    assert ws_identity.git_head(repo) is None
    ident = ws_identity.workspace_identity(repo)

    # First commit + multi-byte UTF-8 content straddling the 256 KiB slice boundary (Item 3b).
    pad_line = "优化测试_" + ("中" * 30) + "\n"
    commit_files(repo, "initial optimization commit", {"notes.txt": pad_line * 3200})

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    drop_dir, drop_ident = ws_drops.create_round_evidence_dir(run_dir, 1, "c" * 32, exclusive=True)
    receipt, artifact = ws_capture.capture_round_evidence(
        run_dir,
        repo,
        ws_identity.CaptureRequest(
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
    loaded_receipt, loaded_artifact = ws_seal.load_verified_round_capture(
        run_dir,
        instance="root/execute",
        agent_run_id="c" * 32,
        expected_round=1,
        expected_artifact_sha256=artifact["sha256"],
    )
    assert loaded_receipt == receipt and loaded_artifact == artifact


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace Task MCP requires Linux")
@pytest.mark.parametrize("late,expected", [
    ({"status": "failed", "exit_code": 1}, "awaiting_acceptance"),
    ({"product_inventory_sha256": "c" * 64}, "awaiting_acceptance"),
    ({"archive_sha256": "b" * 64}, "awaiting_acceptance"),
    ({"comparison_manifest_sha256": "a" * 64}, "awaiting_acceptance"),
    ({"winner_arm": "simplified"}, "awaiting_acceptance"),
    ({"check_id": "other", "status": "failed", "exit_code": 1}, "completed"),
    ({"subject_digest": "b" * 40, "status": "failed", "exit_code": 1}, "completed"),
])
def test_template_forge_host_check_after_reviewer_dispatch(workspace_project, forge_host, late, expected):
    state, repo, _ = workspace_project
    seen = {}

    def runner(req):
        if req["leaf"]["role"] != "reviewer":
            return {"status": "succeeded", "summary": "Reuse existing workflow"}
        manifest = json.loads(req["task_text"].split(_projections.REVIEWER_MANIFEST_HEADING)[1].strip().splitlines()[0])
        active, = [row for row in manifest["checks"] if row["certifies_candidate"]]
        assert active["winner_product_inventory"] == forge_host.inventory and active["winner_arm_digests"]["arm_sha256"]
        assert "hidden-behavior" not in req["task_text"]
        _, current = _store.load_run_state(state, req["run_id"])
        seen.update(current["host_check_receipts"][-1])
        assert all(seen[k] == active[k] for k in ("archive_sha256", "comparison_manifest_sha256", "winner_arm"))
        if late.get("status") == "failed":
            engine.record_host_check_receipt(state, req["run_id"], {**seen, **late})
        else:
            mutate_run(state, req["run_id"], lambda doc: doc["host_check_receipts"].append({**seen, **late}))
        return {"status": "succeeded", "summary": "Reviewed dispatched evidence", "verdict": "approve"}

    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "workspace_dir": str(repo),
        "goal": "Review existing workflow", "auto_accept": True,
    }, options=engine.StartOptions(leaf_runner=runner, acceptance_command=forge_host.command, counterfactual_provider=forge_host))
    assert run["status"] == expected, run.get("pending_decision")
    assert run["acceptance_report"]["all_reviews_approved"]
    attempt = run["node_states"]["root/adversarial-stress-auditor"]["last_run_id"]
    snapshot = run["dispatched_host_checks_by_attempt"][attempt]
    assert run["host_check_snapshots"][snapshot] == [seen]
    if expected == "awaiting_acceptance":
        assert run["acceptance_report"]["host_check_failure"]
        assert "approve" not in run["pending_decision"]["options"]


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp and frozen repo_view require Linux")
def test_workspace_capture_freezes_readonly_repo_view_for_downstream_reviewer(tmp_path: Path, forge_host) -> None:
    """Downstream read-only reviewers automatically get repo_view at round_end_head for untouched-file grep."""
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
    commit_files(repo, "add canonical resolver", {"untouched_owner.py": "def canonical_resolver(x):\n    return x * 2\n"})
    _register_project(state, repo)

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["path"] == "root/author-and-pack":
            ws = req["workspace_dir"]
            commit_files(ws, "add caller", {"forked_caller.py": "def duplicate_resolver(x):\n    return x * 2\n"})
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
        options=engine.StartOptions(leaf_runner=runner, acceptance_command=forge_host.command, counterfactual_provider=forge_host),
    )
    assert run["status"] == "completed"
    run_dir = _store.run_dir(state, run["run_id"])
    artifact = run["node_states"]["root/author-and-pack"]["workspace_artifact"]
    auditor_leaf = next(item for item in run["leaves"] if item["path"] == "root/adversarial-stress-auditor")
    external, repo_view = _views.leaf_read_grants(
        run_dir, run, auditor_leaf, extra_grants=(None, [artifact]), verify=True,
    )
    assert external is not None and artifact["uri"] in external
    assert repo_view is not None
    assert repo_view["commit"] == ws_identity.git_head(repo)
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
    frozen = mcp_scope.freeze(
        auditor_input,
        "1" * 32,
        scope_path,
        external_artifacts=external,
        repo_view=repo_view,
    )
    view = mcp_view.ResourceView.load(scope_path, frozen["sha256"])
    assert "repo/untouched_owner.py" in view.repo_files
    assert "repo/forked_caller.py" in view.repo_files
    hits = view.grep("canonical_resolver")["hits"]
    assert any(hit["uri"] == "repo/untouched_owner.py" for hit in hits)
    assert any(hit["uri"] == "repo/forked_caller.py" for hit in view.grep("duplicate_resolver")["hits"])


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_workspace_leaf_task_includes_execution_budget_and_verifies_historical_round(tmp_path: Path) -> None:

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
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
    built = _tasks.build_leaf_task(run, develop_leaf, round_evidence_dir=drop_dir)
    text = built.content.decode("utf-8")
    assert "- Execution Budget: round=1/4, leaf_timeout_seconds=1800, inactivity_timeout_seconds=900" in text
    assert "- Round Evidence Drop Directory (" in text and str(drop_dir) in text

    # Historical prefix verification for Round 1 must still pass after the run advances to Round 2.
    advanced = {**run, "round": 2, "round_history": [{"round": 1, "node_states": run["node_states"]}]}
    _tasks.verify_leaf_task_prefix(built.content, advanced, develop_leaf, 1, [])
    with pytest.raises(ValueError, match="Missing round_history"):
        _tasks.verify_leaf_task_prefix(built.content, {**advanced, "round_history": []}, develop_leaf, 1, [])


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp requires Linux")
def test_workspace_loop_default_leaf_timeout_is_resolved_and_rendered(tmp_path: Path) -> None:

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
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
    built = _tasks.build_leaf_task(run, develop_leaf)
    assert "- Execution Budget: round=1/6, leaf_timeout_seconds=2400, inactivity_timeout_seconds=1200" in built.content.decode("utf-8")


@pytest.mark.skipif(sys.platform != "linux", reason="Frozen repository views require Linux")
def test_linked_git_worktree_repo_view_binds_and_recovers_orphan_cache(tmp_path: Path) -> None:
    from ergora.agents.attempts import run_delivery
    from ergora.autopilot.attempts import _agent_receipts
    from ergora.autopilot.state import _store

    state = State(tmp_path / "state")
    main_repo = tmp_path / "main-repo"
    init_git_repo(main_repo)
    _register_project(state, main_repo)
    worktree = tmp_path / "linked-wt"
    subprocess.run(["git", "worktree", "add", "-b", "feat/wt", str(worktree)], cwd=main_repo, check=True)
    commit_files(worktree, "wt commit", {"added.py": "VALUE = 1\n"})
    wt_head = ws_identity.git_head(worktree)
    assert wt_head is not None

    # Plant an orphaned uncommitted repo-view directory without its <commit>.json metadata.
    run_dir = tmp_path / "run"
    orphan = run_dir / "artifacts" / "workspace-repo" / wt_head
    orphan.mkdir(parents=True)
    (orphan / "stale.txt").write_text("partial", encoding="utf-8")

    ref, skipped = ws_helper._freeze_workspace_repo_view(run_dir, worktree, wt_head)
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
    run_delivery._bind_scope_grant(state, doc, "task-mcp", None, meta)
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
    from ergora.autopilot.state import _store
    from ergora.definitions import workflows as workflow_definitions

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    base_head = init_git_repo(repo)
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
    commit_files(repo, "commit A", {"a.py": "A = 1\n"})
    head_a = ws_identity.git_head(repo)
    assert head_a is not None
    ws_id = ws_identity.verify_workspace_identity(repo, None, check_git_root=True)
    _, art_a = ws_capture.capture_round_evidence(
        run_dir,
        repo,
        ws_identity.CaptureRequest(
            round_num=1, instance="root/ancestor", agent_run_id="a" * 32,
            expected_identity=ws_id, baseline_head=base_head, round_start_head=base_head,
            evidence_drop_dir=None,
        ),
    )
    commit_files(repo, "commit B", {"b.py": "B = 2\n"})
    head_b = ws_identity.git_head(repo)
    assert head_b is not None
    _, art_b = ws_capture.capture_round_evidence(
        run_dir,
        repo,
        ws_identity.CaptureRequest(
            round_num=1, instance="root/develop", agent_run_id="b" * 32,
            expected_identity=ws_id, baseline_head=base_head, round_start_head=head_a,
            evidence_drop_dir=None,
        ),
    )
    review_leaf = next(item for item in run["leaves"] if item["role"] == "reviewer")
    run["node_states"]["root/develop"]["workspace_artifact"] = art_b
    # Pass direct producer first and transitive ancestor second (matching _dispatch.py order).
    _, selected_view = _views.leaf_read_grants(
        run_dir, run, review_leaf, extra_grants=(None, [art_b, art_a]), verify=True,
    )
    assert selected_view is not None and selected_view["commit"] == head_b

    # When direct producer's repo_view was skipped, never fall back to transitive ancestor or stale initial repo_view.
    commit_files(repo, "commit C", {"c.py": "C = 3\n"})
    orig_precheck = ws_helper._precheck_repo_tree
    try:
        ws_helper._precheck_repo_tree = lambda *a, **k: "oversized"  # type: ignore[assignment]
        _, art_c_skipped = ws_capture.capture_round_evidence(
            run_dir,
            repo,
            ws_identity.CaptureRequest(
                round_num=2, instance="root/develop", agent_run_id="e" * 32,
                expected_identity=ws_id, baseline_head=base_head, round_start_head=head_b,
                evidence_drop_dir=None,
            ),
        )
    finally:
        ws_helper._precheck_repo_tree = orig_precheck  # type: ignore[assignment]
    run["node_states"]["root/develop"]["workspace_artifact"] = art_c_skipped
    _, no_stale_view = _views.leaf_read_grants(
        run_dir, run, review_leaf, extra_grants=(None, [art_c_skipped, art_a]), verify=True,
    )
    assert no_stale_view is None

    # STOP aborts orphan cleanup immediately without walking the directory tree.
    orphan_stop = run_dir / "artifacts" / "workspace-repo" / ("f" * 40)
    orphan_stop.mkdir(parents=True)
    with pytest.raises(ws_identity.CaptureStoppedError):
        ws_helper._remove_uncommitted_repo_dir(
            orphan_stop.parent, orphan_stop, stop_requested=lambda: True,
        )

    # Evict generated narrative before operator guidance or unresolved blockers.
    develop_leaf = next(item for item in run["leaves"] if item["path"] == "root/develop")
    composition = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)["composition"]
    guidance = {"round": 1, "source": "user", "note": "RETAIN_ORIGINAL_GOAL"}
    blocker = {"round": 1, "source": "independent-reviewer", "note": "P1 preserve verification", "binding": True}
    latest = {"round": 2, "source": "independent-reviewer", "note": "LATEST_KEEP_ME"}
    retained = _tasks.build_leaf_task({**run, "feedback_notes": [guidance, blocker, latest]}, develop_leaf)
    limit = _routing._compiled_prompt_bytes(composition, develop_leaf["path"], retained)
    tight_run = {
        **run,
        "config": {**run["config"], "budget": {**run["config"]["budget"], "max_prompt_bytes": limit}},
        "feedback_notes": [
            guidance,
            {"round": 1, "source": "loop-feedback", "note": "OLD_METRICS"},
            blocker,
            {"round": 1, "source": "independent-reviewer", "note": '{"measured_delta_summary":"OLD_GPU in P0 power state"}'},
            {"round": 1, "source": "independent-reviewer", "note": "OLD_旧"},
            latest,
        ],
    }
    fitted = _tasks._fit_leaf_task(tight_run, composition, develop_leaf, ([], {}, None))
    assert fitted.content == retained.content
    fitted_text = fitted.content.decode("utf-8")
    assert "RETAIN_ORIGINAL_GOAL" in fitted_text and "P1 preserve verification" in fitted_text
    assert "LATEST_KEEP_ME" in fitted_text
    assert "OLD_" not in fitted_text
    for note in ({"source": "user"}, {"source": "independent-reviewer", "severity": "P0"}):
        tight_run["feedback_notes"] = [{"round": 1, **note, "note": "旧" * limit}]
        with pytest.raises(workflow_definitions.PromptCapacityError):
            _tasks._fit_leaf_task(tight_run, composition, develop_leaf, ([], {}, None))


_LINUX_WORKSPACE = pytest.mark.skipif(sys.platform != "linux", reason="Workspace capture and Task MCP require Linux")


@pytest.fixture
def workspace_project(tmp_path: Path) -> tuple[State, Path, str]:
    state, repo = State(tmp_path / "state"), tmp_path / "repo"
    head = init_git_repo(repo)
    _register_project(state, repo)
    return state, repo, head


def _admit_loop(project, workflow="dev-loop", *, with_workspace=True, **config):
    state, repo, _ = project
    raw = {"project": "demo", "workflow": workflow, "goal": "Review a workspace change", "auto_accept": True}
    if with_workspace:
        raw["workspace_dir"] = str(repo)
    run = engine.start_run(state, raw_config={**raw, **config}, options=engine.StartOptions(auto_advance=False))
    return _store.run_dir(state, run["run_id"]), run


def _compose_forge(state, tmp_path, *, dev=False):
    forge = wf.child("forge", workflow_definitions.install_preset(state, "template-forge")["root"])
    dev_root = workflow_definitions.install_preset(state, "dev-loop")["root"]
    if dev:
        nodes = [wf.child("dev", dev_root), forge]
    else:
        author, review_node = workflow_definitions.get(state, dev_root["id"], dev_root["version"])["definition"]["nodes"]
        compact_doc = workflow_definitions.get(state, review_node["ref"]["id"], review_node["ref"]["version"])["definition"]
        reviewer = compact_doc["nodes"][0]
        prepare = {**wf.leaf("prepare", author["ref"]), "role": "implementer"}
        forge["depends_on"] = ["prepare"]
        notes = {**wf.leaf("notes", author["ref"]), "role": "implementer", "depends_on": ["prepare"]}
        review = {**wf.leaf("review-notes", reviewer["ref"]), "depends_on": ["notes"]}
        nodes = [prepare, forge, notes, review]
    return _install_composition(state, tmp_path, nodes)


def _install_composition(state, tmp_path, nodes):
    doc = wf.definition("composed-forge", nodes)
    doc["permissions"].update(write=["workspace"], shell=True, network=["web_search"])
    doc["limits"]["concurrency"] = 1
    workflow_definitions.import_bundle(state, wf.write_bundle(tmp_path / "composed", doc))
    return doc["id"]


@_LINUX_WORKSPACE
@pytest.mark.parametrize("redirect", [False, True], ids=["valid", "redirect-after-failure"])
def test_composed_forge_settles_against_its_own_writer(workspace_project, tmp_path, redirect, forge_host):
    state, repo, _ = workspace_project
    workflow = _compose_forge(state, tmp_path, dev=True)

    def runner(req):
        path = req["leaf"]["path"]
        if req["leaf"]["role"] == "reviewer":
            if req["leaf"].get("response_contract") == "engineering-review-v1":
                return {
                    "status": "succeeded",
                    "summary": "Reviewed",
                    "verdict": "approve",
                    "result": {
                        "summary": "Reviewed",
                        "decision": "approve",
                        "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
                    },
                }
            return {"status": "succeeded", "summary": "Reviewed", "verdict": "approve"}
        if path != "root/dev/develop":
            commit_files(repo, "Pack", {"proposal.txt": "Pack"})
        return {"status": "succeeded", "summary": "Done"}

    paused = engine.start_run(state, raw_config={
        "project": "demo", "workflow": workflow, "goal": "Review both branches",
        "workspace_dir": str(repo), "auto_accept": False,
    }, options=engine.StartOptions(leaf_runner=runner, acceptance_command=forge_host.command, counterfactual_provider=forge_host))
    assert paused["status"] == "awaiting_acceptance", paused.get("pending_decision")
    assert len(paused["acceptance_report"]["review_verdicts"]) == 3
    assert "approve" in paused["pending_decision"]["options"]
    with pytest.raises(ValueError, match="unique workspace writer"):
        graph_contracts.admit_workflow_topology(paused["leaves"], runtime_kind="workspace-loop")

    rid = paused["run_id"]
    options = engine.DecisionOptions(expected_decision_id=paused["pending_decision"]["decision_id"], leaf_runner=runner)
    if not redirect:
        assert engine.decide_run(state, rid, "approve", options)["status"] == "completed"
        return

    failed = {**paused["host_check_receipts"][-1], "status": "failed", "exit_code": 1}
    engine.record_host_check_receipt(state, rid, failed)

    def redirect_auditor(doc):
        auditor = next(leaf for leaf in doc["leaves"] if leaf["path"] == "root/forge/adversarial-stress-auditor")
        auditor["depends_on"] = ["root/dev/develop"]

    before = mutate_run(state, rid, redirect_auditor)
    with pytest.raises(ValueError, match="adversarial-stress-auditor dependencies differ from its frozen graph"):
        engine.decide_run(state, rid, "approve", options)
    _, unchanged = _store.load_run_state(state, rid)
    for key in ("status", "pending_decision", "decision_history", "host_check_receipts", "host_check_snapshots"):
        assert unchanged[key] == before[key]


@_LINUX_WORKSPACE
@pytest.mark.parametrize("late_failure", [True, False], ids=["same-inventory-late-failure", "distinct-writer-attempts"])
def test_dual_forge_same_head_isolates_writer_checks(workspace_project, tmp_path, late_failure, forge_host):
    state, repo, _ = workspace_project
    root = workflow_definitions.install_preset(state, "template-forge")["root"]
    workflow = _install_composition(state, tmp_path, [wf.child(name, root) for name in ("a", "b")])
    checks, reviews = {}, []

    def runner(req):
        branch = req["leaf"]["path"].split("/")[1]
        if req["leaf"]["role"] == "reviewer":
            _, current = _store.load_run_state(state, req["run_id"])
            checks[branch] = current["host_check_receipts"][-1]
            reviews.append((branch, req["task_text"]))
            return {"status": "succeeded", "summary": "Reviewed", "verdict": "approve"}
        if branch == "b":
            assert [review[0] for review in reviews] == ["a"]
            if late_failure:
                failed = {**checks["a"], "status": "failed", "exit_code": 1}
                engine.record_host_check_receipt(state, req["run_id"], failed)
        return {"status": "succeeded", "summary": "Reuse clean HEAD"}

    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": workflow, "goal": "Audit independent products",
        "workspace_dir": str(repo), "auto_accept": True,
    }, options=engine.StartOptions(leaf_runner=runner, acceptance_command=forge_host.command, counterfactual_provider=forge_host))
    assert [branch for branch, _ in reviews] == ["a", "b"]
    assert run["acceptance_report"]["all_reviews_approved"]
    if late_failure:
        assert run["status"] == "awaiting_acceptance"
        failure = run["acceptance_report"]["host_check_failure"]
        assert checks["a"]["check_id"] in failure and checks["a"]["writer_leaf"] in failure
        assert "approve" not in run["pending_decision"]["options"]
    else:
        assert run["status"] == "completed", run.get("pending_decision")
    for branch, task in reviews:
        manifest = json.loads(task.split(_projections.REVIEWER_MANIFEST_HEADING)[1].strip().splitlines()[0])
        check, = manifest["checks"]
        assert check["certifies_candidate"] and check["writer_leaf"] == checks[branch]["writer_leaf"]
        assert check["writer_attempt"] == checks[branch]["writer_attempt"]
        assert check["product_inventory_sha256"] == checks[branch]["product_inventory_sha256"]


@_LINUX_WORKSPACE
@pytest.mark.usefixtures("source_task_mcp")
def test_dual_forge_handoff_rejects_shadow_dependencies(workspace_project, tmp_path, monkeypatch, forge_host):
    state, repo, _ = workspace_project
    root = workflow_definitions.install_preset(state, "template-forge")["root"]
    workflow = _install_composition(state, tmp_path, [wf.child(name, root) for name in ("a", "b")])
    writers = ["root/a/author-and-pack", "root/b/author-and-pack"]

    def command(self, request):
        reply = {"summary": "Reuse clean HEAD", "artifacts": {"response": "No changes"}}
        if request.role == "reviewer":
            reply.update(summary="Reviewed", decision="approve")
        return (codex_workspace_reply if isinstance(self, backends.CodexBackend) else workspace_reply)(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    monkeypatch.setattr(backends.CodexBackend, "command", command)
    run = engine.start_run(state, raw_config={
        **native_development_config(repo), "workflow": workflow, "routing": {}, "acceptance_command": forge_host.command,
        "checkpoints": {path: {"mode": "human", "when": "after"} for path in writers},
    })
    rid = run["run_id"]
    for path in writers:
        assert run["pending_decision"]["node"] == path
        run = engine.decide_run(state, rid, "approve", engine.DecisionOptions(
            expected_decision_id=run["pending_decision"]["decision_id"], counterfactual_provider=forge_host,
        ))
    assert run["status"] == "completed", run.get("stop_reason")
    exported = handoff.export_execution_handoff(state, rid, kind="development-work")
    hid = exported["handoff_id"]
    assert handoff.inspect_handoff(state, rid, hid)["handoff_sha256"] == exported["handoff_sha256"]

    def assert_rejected():
        with pytest.raises(ValueError):
            handoff.export_execution_handoff(state, rid, kind="development-work")
        with pytest.raises(ValueError):
            handoff.inspect_handoff(state, rid, hid)

    failed = {**run["host_check_receipts"][-1], "status": "failed", "exit_code": 1}
    assert failed["writer_leaf"] == writers[1]
    mutate_run(state, rid, lambda doc: doc["host_check_receipts"].append(failed))
    assert_rejected()

    def redirect(doc):
        doc["host_check_receipts"] = run["host_check_receipts"]
        auditor = next(leaf for leaf in doc["leaves"] if leaf["path"] == "root/b/adversarial-stress-auditor")
        assert auditor["depends_on"] == [writers[1]]
        auditor["leaf_depends_on"] = [writers[0]]

    mutate_run(state, rid, redirect)
    assert_rejected()


@_LINUX_WORKSPACE
@pytest.mark.parametrize("retry", [False, True], ids=["unscoped-before-dispatch", "same-round-writer-retry"])
def test_single_forge_requires_current_writer_attempt(workspace_project, retry, forge_host):
    state, repo, head = workspace_project
    writer = "root/author-and-pack"
    attempts, checks = [], []

    def runner(req):
        if req["leaf"]["path"] == writer:
            attempts.append(req["agent_run_id"])
            if retry and len(attempts) == 1:
                engine.record_host_check_receipt(state, req["run_id"], {
                    "check_id": "template-forge.counterfactual", "status": "failed", "round": 1,
                    "subject_digest": head, "writer_leaf": writer, "writer_attempt": req["agent_run_id"],
                })
                return {"status": "timed_out", "error": "Leaf timed out", "timeout_reason": "leaf_timeout"}
            return {"status": "succeeded", "summary": "Reuse clean HEAD"}
        manifest = json.loads(req["task_text"].split(_projections.REVIEWER_MANIFEST_HEADING)[1].strip().splitlines()[0])
        checks.extend(manifest["checks"])
        return {"status": "succeeded", "summary": "Reviewed", "verdict": "approve"}

    admitted = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "workspace_dir": str(repo),
        "goal": "Review existing workflow", "auto_accept": True,
    }, options=engine.StartOptions(auto_advance=False, leaf_runner=runner, acceptance_command=forge_host.command))
    rid = admitted["run_id"]
    if not retry:
        with pytest.raises(ValueError):
            engine.record_host_check_receipt(state, rid, {
                "check_id": "template-forge.counterfactual", "status": "passed", "round": 1, "subject_digest": head,
            })
        assert not engine.inspect_run(state, rid).get("host_check_receipts")
        engine.record_host_check_receipt(state, rid, {
            "check_id": "packaging", "round": 1, "subject_digest": head, "status": "passed",
        })
    run = engine.advance_run(state, rid, leaf_runner=runner)
    if retry:
        assert run["status"] == "failed"
        record_native_failure(state, run, writer, "timed_out")
        run = engine.retry_failed_run(state, rid, leaf_runner=runner)
        assert len(attempts) == 2 and attempts[0] != attempts[1]
        assert run["host_check_receipts"][0]["writer_attempt"] == attempts[0]
    capture = run["node_states"][writer]["workspace_receipt"]
    assert capture["agent_run_id"] == attempts[-1] and capture["round_end_head"] == head
    assert run["status"] == "awaiting_decision" and not checks
    pending = run["pending_decision"]
    assert pending["kind"] == "host_check_required" and "approve" not in pending["options"]
    assert not run["node_states"][pending["node"]].get("last_run_id")
    assert not run.get("dispatched_host_checks_by_attempt")
    options = engine.DecisionOptions(expected_decision_id=pending["decision_id"], leaf_runner=runner,
                                      counterfactual_provider=forge_host)
    with pytest.raises(ValueError):
        engine.decide_run(state, rid, "approve", options)
    assert engine.inspect_run(state, rid)["pending_decision"] == pending and not checks
    run = engine.decide_run(state, rid, "retry", options)
    assert run["status"] == "completed" and run["round"] == 1
    certified, = [row for row in checks if row["check_id"] == "template-forge.counterfactual"]
    assert certified["certifies_candidate"] and certified["writer_attempt"] == attempts[-1]


@_LINUX_WORKSPACE
@pytest.mark.parametrize("failure", ["packaging", "previous-comparison"])
def test_forge_negative_results_cannot_be_retried_as_unavailable(workspace_project, forge_host, failure):
    state, repo, head = workspace_project

    def writer(req):
        assert not req["leaf"].get("required_host_check")
        if failure == "previous-comparison":
            engine.record_host_check_receipt(state, req["run_id"], {
                "check_id": "template-forge.counterfactual", "status": "failed", "round": 1,
                "subject_digest": head, "writer_leaf": req["leaf"]["path"], "writer_attempt": req["agent_run_id"],
            })
        return {"status": "succeeded", "summary": "Delivered package"}

    command = forge_host.command
    if failure == "packaging":
        Path(command["argv"][3]).write_text("raise SystemExit(1)\n", encoding="utf-8")
    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Verify reuse",
        "workspace_dir": str(repo), "auto_accept": True,
    }, options=engine.StartOptions(max_rounds=2, leaf_runner=writer, acceptance_command=command,
                                   counterfactual_provider=forge_host))
    pending = run["pending_decision"]
    assert pending["kind"] == "host_check_required" and pending["host_check_status"] == "failed"
    assert "revise" in pending["options"] and not {"approve", "retry"}.intersection(pending["options"])
    assert not forge_host.requests and not run.get("dispatched_host_checks_by_attempt")
    if failure == "packaging":
        leaf = run["leaves"][0]
        node = run["node_states"][leaf["path"]]
        check = node["workspace_receipt"]["acceptance_check"]
        forged = {**check, "writable_grants": 1}
        receipt = {**node["workspace_receipt"], "acceptance_check": forged}
        altered = {**run, "node_states": {leaf["path"]: {**node, "workspace_receipt": receipt}}}
        with pytest.raises(ValueError, match="unavailable"):
            _counterfactual.scope(altered, leaf, run["admission"]["acceptance_command"])
    for action in ("approve", "retry"):
        with pytest.raises(ValueError):
            engine.decide_run(state, run["run_id"], action, engine.DecisionOptions(
                expected_decision_id=pending["decision_id"], leaf_runner=writer, counterfactual_provider=forge_host))


@_LINUX_WORKSPACE
def test_failed_forge_comparison_requires_revision_before_auditing(workspace_project, forge_host):
    state, repo, _ = workspace_project
    reviewed = []

    def runner(request):
        if request["leaf"].get("required_host_check"):
            reviewed.append(request["agent_run_id"])
            return {"status": "succeeded", "verdict": "approve", "summary": "Package verified"}
        return {"status": "succeeded", "summary": "Deliver unchanged product"}

    passed = forge_host.grader
    forge_host.grader = passed.replace("new_behavior=True", "new_behavior=False")
    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Verify package", "workspace_dir": str(repo),
        "auto_accept": True,
    }, options=engine.StartOptions(max_rounds=2, leaf_runner=runner, acceptance_command=forge_host.command,
                                   counterfactual_provider=forge_host))
    pending = run["pending_decision"]
    assert not reviewed and pending["kind"] == "host_check_required" and pending["host_check_status"] == "failed"
    assert "revise" in pending["options"] and not {"approve", "retry"}.intersection(pending["options"])
    failed = run["host_check_receipts"][-1]
    assert failed["status"] == "failed" and failed["archive_sha256"]
    assert not run["node_states"][pending["node"]].get("last_input_digest")
    forge_host.grader = passed
    options = engine.DecisionOptions(expected_decision_id=pending["decision_id"], leaf_runner=runner,
                                     counterfactual_provider=forge_host, note="Resolve the failed control")
    run = engine.decide_run(state, run["run_id"], "revise", options)
    assert run["status"] == "completed" and reviewed
    assert run["round_history"][-1]["host_check_receipts"][-1] == failed
    selection = run["acceptance_report"]["host_checks"][pending["node"]]
    assert selection["writer_attempt"] != failed["writer_attempt"] and selection["archive_sha256"] != failed["archive_sha256"]
    assert engine.inspect_run(state, run["run_id"])["status"] == "completed"


@_LINUX_WORKSPACE
@pytest.mark.parametrize("phase", ["provider", "setup"])
def test_forge_grader_cannot_restart_a_spent_wall_budget(workspace_project, forge_host, monkeypatch, phase):
    from ergora.improvement import template_forge_eval as forge

    state, repo, _ = workspace_project
    clock = [time.time()]
    wall = 600
    launches = []

    def writer(request):
        assert not request["leaf"].get("required_host_check")
        return {"status": "succeeded", "summary": "Package ready"}

    def provide(subject):
        plan = forge_host(subject)
        if phase == "provider":
            clock[0] += wall
        else:
            compare = forge.HostRunner.compare

            def delayed(self, *args, **kwargs):
                clock[0] += wall
                return compare(self, *args, **kwargs)

            monkeypatch.setattr(forge.HostRunner, "compare", delayed)
        monkeypatch.setattr(forge.processes, "run", lambda *args, **kwargs: launches.append(args))
        return plan

    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Check package",
        "workspace_dir": str(repo), "auto_accept": True,
    }, options=engine.StartOptions(leaf_runner=writer, wall_seconds=wall, clock=lambda: clock[0],
                                   acceptance_command=forge_host.command, counterfactual_provider=provide))
    assert forge_host.requests and not launches
    assert run["execution_elapsed_seconds"] >= wall
    assert run["pending_decision"]["kind"] == "host_check_required"
    assert not run.get("dispatched_host_checks_by_attempt")
    assert not any(row["status"] == "passed" for row in run.get("host_check_receipts", []))


@_LINUX_WORKSPACE
def test_forge_stop_before_grader_reservation_keeps_fenced_budget(workspace_project, forge_host):
    state, repo, _ = workspace_project
    clock = [time.time()]
    stopped = {}

    def writer(request):
        assert not request["leaf"].get("required_host_check")
        return {"status": "succeeded", "summary": "Package ready"}

    def provide(subject):
        stopped.update(engine.stop_run(state, subject["run_id"]))
        clock[0] += 30

    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Check package",
        "workspace_dir": str(repo), "auto_accept": True,
    }, options=engine.StartOptions(leaf_runner=writer, clock=lambda: clock[0], acceptance_command=forge_host.command,
                                   counterfactual_provider=provide))
    assert run["status"] == "stopped" and not run.get("pending_counterfactual")
    assert run["execution_elapsed_seconds"] == stopped["execution_elapsed_seconds"]
    assert not run.get("host_check_receipts") and not run.get("dispatched_host_checks_by_attempt")


@_LINUX_WORKSPACE
@pytest.mark.parametrize("interrupt", ["crash", "fence", "stop_after_crash"])
def test_forge_recovers_original_grant_and_seal_once(workspace_project, forge_host, monkeypatch, interrupt):
    state, repo, _ = workspace_project
    now = time.time()
    attempts = []

    def runner(request):
        attempts.append(request["leaf"]["path"])
        return {"status": "succeeded", "summary": "Reviewed" if request["leaf"].get("required_host_check") else "Ready",
                **({"verdict": "approve"} if request["leaf"].get("required_host_check") else {})}

    opening = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Check package",
        "workspace_dir": str(repo), "auto_accept": True,
    }, options=engine.StartOptions(leaf_runner=runner, auto_advance=False, clock=lambda: now, acceptance_command=forge_host.command))
    rid = opening["run_id"]
    evaluate = _counterfactual.evaluate
    sealed = {}

    def interrupt_settlement(*args, **kwargs):
        result = evaluate(*args, **kwargs)
        _, live = _store.load_run_state(state, rid)
        pending = live["pending_counterfactual"]
        assert pending["request"]["comparison_manifest_sha256"] == result["comparison_manifest_sha256"]
        assert ws_recovery.grader_cleanup_confirmed(Path(pending["output"]))
        sealed.update(check=result, debit=live["execution_elapsed_seconds"] + live["pending_window_seconds"])
        if interrupt == "fence":
            engine.set_checkpoint(state, rid, "root/author-and-pack", mode="auto")
            return result
        raise KeyboardInterrupt

    monkeypatch.setattr(_counterfactual, "evaluate", interrupt_settlement)
    if interrupt == "fence":
        run = engine.advance_run(state, rid, leaf_runner=runner, clock=lambda: now, counterfactual_provider=forge_host)
    else:
        with pytest.raises(KeyboardInterrupt):
            engine.advance_run(state, rid, leaf_runner=runner, clock=lambda: now, counterfactual_provider=forge_host)
        if interrupt == "stop_after_crash":
            run = engine.stop_run(state, rid)
        else:
            run = engine.advance_run(state, rid, leaf_runner=runner, clock=lambda: now)
    assert run["execution_elapsed_seconds"] == pytest.approx(sealed["debit"]) and sealed["debit"] > 0
    assert "pending_window_seconds" not in run and "pending_counterfactual" not in run
    if interrupt == "stop_after_crash":
        assert run["status"] == "stopped" and "root/adversarial-stress-auditor" not in attempts
    else:
        assert run["status"] == "completed"
        receipt = run["acceptance_report"]["host_checks"]["root/adversarial-stress-auditor"]
        assert receipt["archive_sha256"] == sealed["check"]["archive_sha256"]


@_LINUX_WORKSPACE
@pytest.mark.parametrize("cleanup", ["unconfirmed", "confirmed_stop"])
def test_forge_stop_requires_original_grader_cleanup(workspace_project, forge_host, monkeypatch, cleanup):
    from ergora.improvement import template_forge_eval as forge

    state, repo, _ = workspace_project
    observed = {}

    def writer(request):
        assert not request["leaf"].get("required_host_check")
        return {"status": "succeeded", "summary": "Package ready"}

    def provide(subject):
        plan = forge_host(subject)
        execute = forge.processes.run

        def grade(argv, work, output, *args, **kwargs):
            _, live = _store.load_run_state(state, subject["run_id"])
            pending = live["pending_counterfactual"]
            assert pending["output"] == str(output) and pending["request"]["attempt"] == subject["attempt"]
            assert live["pending_window_seconds"] >= plan.manifest.wall_seconds and kwargs["record_leader"]
            observed.update(output=output, deadline=kwargs["deadline"])
            if cleanup == "confirmed_stop":
                engine.stop_run(state, subject["run_id"])
                return execute(argv, work, output, *args, **kwargs)
            result = execute(argv, work, output, *args, **kwargs)
            (output / "process-exited.json").rename(output / "delayed")
            return {**result, "subtree_cleanup": "unconfirmed"}

        monkeypatch.setattr(forge.processes, "run", grade)
        return plan

    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Check package",
        "workspace_dir": str(repo), "auto_accept": True,
    }, options=engine.StartOptions(leaf_runner=writer, acceptance_command=forge_host.command, counterfactual_provider=provide))
    rid = run["run_id"]
    assert observed and not run.get("host_check_receipts") and not run.get("dispatched_host_checks_by_attempt")
    if cleanup == "unconfirmed":
        def reject_resend(_):
            pytest.fail("An unresolved grader must not be sent again")

        assert run["status"] == "needs_reconciliation" and run.get("pending_decision") is None
        assert run["execution_elapsed_seconds"] >= run["pending_counterfactual"]["wall_seconds"]
        reopened = engine.advance_run(state, rid, leaf_runner=writer, counterfactual_provider=reject_resend)
        assert reopened["status"] == "needs_reconciliation" and reopened["execution_elapsed_seconds"] == run["execution_elapsed_seconds"]
        output = observed["output"]
        original = json.loads((output / "delayed").read_bytes())
        (output / "process-exited.json").write_text(json.dumps({**original, "leader": {}}))
        assert engine.stop_run(state, rid)["status"] == "needs_reconciliation"
        (output / "delayed").replace(output / "process-exited.json")
        run = engine.advance_run(state, rid, leaf_runner=writer, counterfactual_provider=reject_resend)
    assert run["status"] == "stopped" and "pending_counterfactual" not in run


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
@pytest.mark.parametrize("rejection", ["strict", "unavailable", "unpinned"])
def test_forge_rejects_before_source_excerpts_or_council(workspace_project, forge_host, monkeypatch, rejection):
    state, repo, _ = workspace_project
    command = forge_host.command
    if rejection == "strict":
        del command["read_only_detached"]
        if (landlock.probe_landlock().abi_version or 0) >= 4:
            monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(True, 1, "linux", "", 8191, ""))
        error = "Landlock ABI >= 4"
    elif rejection == "unpinned":
        command["argv"][3] = str(repo / "model.py")
        error = "absolute external script"
    else:
        monkeypatch.setattr(landlock, "probe_acceptance_sandbox", lambda **kw: (False, "no confinement"))
        error = "no confinement"

    def unexpected(*args, **kwargs):
        pytest.fail("read candidate Git or started a council critic before acceptance admission")

    monkeypatch.setattr(ws_identity, "git_head", unexpected)
    monkeypatch.setattr(ws_identity, "_run_git", unexpected)
    monkeypatch.setattr(git.GitMaterials, "read", unexpected)
    with pytest.raises(ValueError, match=error):
        engine.start_run(state, raw_config={
            "project": "demo", "workflow": "template-forge", "goal": "Inspect package", "workspace_dir": str(repo),
            "inputs": {"source_excerpts": [{"path": "model.py", "start_line": 1, "end_line": 1}]},
            "acceptance_command": command,
        }, options=engine.StartOptions(with_design_council=True, leaf_runner=unexpected))


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
def test_forge_cannot_dispatch_after_admitted_tier_changes(workspace_project, forge_host, monkeypatch):
    state, repo, _ = workspace_project
    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Inspect package", "workspace_dir": str(repo),
        "acceptance_command": forge_host.command,
    }, options=engine.StartOptions(auto_advance=False))
    floor = run["admission"]["acceptance_command"]["min_abi"]
    changed = 4 if floor == 1 else 1
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(
        True, changed, "linux", "x86_64", landlock._abi_fs_mask(changed), "",
    ))
    monkeypatch.setattr(landlock, "probe_acceptance_sandbox", lambda **kw: pytest.fail("retried a different tier"))
    stopped = engine.advance_run(state, run["run_id"], leaf_runner=lambda req: pytest.fail("writer dispatched"))
    assert stopped["status"] == "failed"
    assert "sandbox_unavailable" in stopped["node_states"]["root/author-and-pack"]["summary"]
    assert not forge_host.requests


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("prepared", [False, True])
def test_forge_native_review_after_interrupted_packaging_seal(workspace_project, forge_host, monkeypatch, prepared):
    state, repo, _ = workspace_project
    capture = ws_capture.capture_round_evidence
    prepare = ws_seal._prepare_recovery
    calls = []

    def command(self, request):
        calls.append(request.role)
        reply = {"summary": "Reuse clean HEAD", "artifacts": {"response": "No changes"}}
        if request.role == "reviewer":
            reply.update(summary="Reviewed", decision="approve")
        return (codex_workspace_reply if isinstance(self, backends.CodexBackend) else workspace_reply)(request, reply)

    def interrupt(*args, **kwargs):
        if prepared:
            prepare(*args, **kwargs)
        raise RuntimeError("publication interrupted")

    def recover(directory, workspace, request):
        with monkeypatch.context() as cut:
            if prepared:
                cut.setattr(ws_seal, "_prepare_recovery", interrupt)
            else:
                cut.setattr(ws_capture, "_snapshot", interrupt)
            with pytest.raises(RuntimeError, match="publication interrupted"):
                capture(directory, workspace, request)
        return ws_seal.recover_and_load_round_capture(directory, instance=request.instance, agent_run_id=request.agent_run_id)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    monkeypatch.setattr(backends.CodexBackend, "command", command)
    monkeypatch.setattr(ws_capture, "capture_round_evidence", recover)
    run = engine.start_run(state, raw_config={
        **native_development_config(repo), "workflow": "template-forge", "routing": {}, "acceptance_command": forge_host.command,
    }, options=engine.StartOptions(counterfactual_provider=forge_host))
    receipt = run["node_states"]["root/author-and-pack"]["workspace_receipt"]
    assert receipt["acceptance_check"]["passed"]
    assert ("workspace_repo_view" in receipt) is prepared
    if not prepared:
        assert run["pending_decision"]["kind"] == "host_check_required"
        assert run["pending_decision"]["host_check_status"] == "unavailable"
        assert len(calls) == 1 and not forge_host.requests and not run.get("pending_counterfactual")
        return
    assert run["status"] == "completed", run.get("pending_decision")
    assert len(calls) == 2 and calls[-1] == "reviewer" and len(forge_host.requests) == 1
    cold = engine.inspect_run(State(state.root, read_only=True), run["run_id"])
    assert cold["acceptance_report"]["host_checks"]["root/adversarial-stress-auditor"]["status"] == "passed"


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
def test_read_only_detached_forge_from_real_installation_to_cold_completion(workspace_project, forge_host, monkeypatch):
    state, repo, _ = workspace_project
    script = Path(forge_host.command["argv"][3])
    outside = script.with_name("private")
    outside.write_text("original")
    script.write_text(f"""
import ctypes, errno, json, os, socket, sys
from pathlib import Path
assert sys.flags.isolated and sys.dont_write_bytecode
assert Path(__file__).stat().st_mode & 0o777 == 0o400
assert not Path(".git").exists() and Path("product.json").stat().st_mode & 0o777 == 0o444
assert not any(key.startswith("ERGORA_MEASURE") for key in os.environ)
def denied(operation):
    try:
        operation()
    except PermissionError as error:
        assert error.errno in (errno.EPERM, errno.EACCES)
    else:
        raise AssertionError("unexpected grant")
outside = Path({str(outside)!r})
denied(outside.read_bytes)
denied(Path({str(repo / "product.json")!r}).read_bytes)
denied(lambda: Path("new-file").touch())
denied(lambda: Path(os.environ["TMPDIR"], "scratch").touch())
denied(lambda: Path("product.json").write_bytes(b""))
denied(lambda: os.open(os.devnull, os.O_WRONLY))
denied(lambda: os.truncate(outside, 0))
denied(lambda: os.open(outside, os.O_RDONLY | os.O_TRUNC))
with open("product.json") as product:
    denied(lambda: os.ftruncate(product.fileno(), 0))
    inventory = json.load(product)
libc = ctypes.CDLL(None, use_errno=True)
assert libc.creat(b"new-file", 0o600) == -1 and ctypes.get_errno() == errno.EPERM
assert libc.syscall(437, -100, b"new-file", None, 0) == -1 and ctypes.get_errno() == errno.EPERM
for family in (socket.AF_INET, socket.AF_UNIX):
    denied(lambda: socket.socket(family))
print(json.dumps(dict(product_inventory=inventory, measured_gain=True, private="hidden-packager-output")))
""", encoding="utf-8")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    calls = []

    def runner(request):
        calls.append(request["leaf"]["path"])
        if request["leaf"].get("required_host_check"):
            return {"status": "succeeded", "verdict": "approve", "summary": "Audited"}
        commit_files(repo, "Pack", {"product.json": json.dumps(forge_host.inventory)})
        return {"status": "succeeded", "summary": "Packaged"}

    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Verify detached package",
        "workspace_dir": str(repo), "auto_accept": True, "acceptance_command": forge_host.command,
    }, options=engine.StartOptions(leaf_runner=runner, counterfactual_provider=forge_host))
    assert run["status"] == "completed", run.get("pending_decision")
    assert calls == ["root/author-and-pack", "root/adversarial-stress-auditor"]
    assert outside.read_text() == "original"
    admission = run["admission"]
    command = admission["acceptance_command"]
    abi = landlock.probe_landlock().abi_version
    assert abi is not None
    floor = 4 if abi >= 4 else 1
    expected = {
        "requested_isolation": "read_only_detached", "effective_isolation": f"landlock_v{floor}_seccomp",
        "isolation": "detached-worktree", "observed_abi": abi, "min_abi": floor, "packager_sha256": digest,
        "handled_access_fs": 8191 if abi == 1 else 16383 if abi == 2 else 32767,
        "handled_access_net": 3 if abi >= 4 else 0, "read_only_seccomp": True, "writable_grants": 0,
        "network_enforcement": "landlock_tcp+seccomp" if abi >= 4 else "seccomp",
        "product_inventory_sha256": canonical_sha256(forge_host.inventory),
    }
    assert command["acceptance_profile"] == "read_only_detached" and command["packager_sha256"] == digest
    assert command["min_abi"] == floor and admission["acceptance_command_sha256"] == canonical_sha256(command)
    capability = admission["execution_capabilities"]["read_only_detached"]
    assert capability["installation_probed"] and capability["packager_sha256"] == digest
    assert capability["effective"] == expected["effective_isolation"] and capability["network"] == expected["network_enforcement"]
    receipt = run["node_states"][calls[0]]["workspace_receipt"]
    check = receipt["acceptance_check"]
    assert check["passed"] and check["executed"] and check["sandboxed"] and check["tree_clean"]
    assert not {"verifier_sha256", "measurement_ref", "measured_gain"}.intersection(check)
    assert {k: check[k] for k in expected} == expected
    assert ws_acceptance.producer_acceptance_passed(receipt, command, calls[0])
    assert forge_host.requests == [_counterfactual.scope(run, run["leaves"][0], command)]
    assert forge_host.requests[0]["workspace_sha256"] == check["workspace_sha256"]
    assert run["host_check_receipts"][-1]["check_id"] == "template-forge.counterfactual"
    assert run["host_check_receipts"][-1]["status"] == "passed"
    directory = _store.run_dir(state, run["run_id"])
    assert "hidden-packager-output" not in (directory / "artifacts" / receipt["artifact_uri"]).read_text()
    script.unlink()
    monkeypatch.setattr(landlock, "probe_landlock", lambda: pytest.fail("re-probed the inspecting kernel"))
    cold = engine.inspect_run(State(state.root, read_only=True), run["run_id"])
    row, = cold["acceptance_report"]["acceptance_command"]["checks"]
    assert {k: row[k] for k in expected} == expected
    assert _completion.verify_completed_acceptance_command(directory, run)
    for key, replacement in (("packager_sha256", "f" * 64), ("acceptance_profile", "strict_acceptance"),
                             ("min_abi", 4 if floor == 1 else 1)):
        changed = {**command, key: replacement}
        forged = {**admission, "acceptance_command": changed, "acceptance_command_sha256": canonical_sha256(changed)}
        with pytest.raises(ValueError, match="frozen admission"):
            _completion.load_admitted_acceptance_command(directory, {**run, "admission": forged})


@_LINUX_WORKSPACE
@pytest.mark.parametrize("invalid", ["empty", "conflict", "truncated", "trailing"])
def test_forge_rejects_incomplete_or_conflicting_package_inventory(workspace_project, forge_host, invalid):
    state, repo, _ = workspace_project
    inventory = {} if invalid == "empty" else forge_host.inventory
    document = {"product_inventory": inventory,
                "product_inventory_sha256": "0" * 64 if invalid == "conflict" else canonical_sha256(inventory)}
    suffix = {"truncated": " " * 65536, "trailing": "{}"}.get(invalid, "")
    Path(forge_host.command["argv"][3]).write_text(f"print({json.dumps(document) + suffix!r})\n")

    def writer(request):
        assert not request["leaf"].get("required_host_check")
        return {"status": "succeeded", "summary": "Reuse"}

    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Verify inventory", "workspace_dir": str(repo),
        "acceptance_command": forge_host.command, "auto_accept": True,
    }, options=engine.StartOptions(leaf_runner=writer, counterfactual_provider=forge_host))
    check = run["node_states"]["root/author-and-pack"]["workspace_receipt"]["acceptance_check"]
    assert check["exit_code"] == 0 and check["stdout_truncated"] is (invalid == "truncated")
    assert "product_inventory_sha256" not in check
    assert run["pending_decision"]["kind"] == "host_check_required" and not forge_host.requests
    assert not run.get("host_check_receipts")


@_LINUX_WORKSPACE
@pytest.mark.parametrize("strict", [False, pytest.param(True, marks=pytest.mark.skipif(
    (landlock.probe_landlock().abi_version or 0) < 4, reason="Ordinary detached Forge needs Landlock ABI 4+",
))])
def test_forge_archive_import_is_bound_to_detached_package_and_cold_inspection(workspace_project, forge_host, monkeypatch, strict):
    state, repo, _ = workspace_project
    reviewed = []
    pin = json.dumps({"product_inventory_sha256": canonical_sha256(forge_host.inventory)})
    if strict:
        forge_host.command = {"argv": [sys.executable, "-I", "-B", "-c", f"print({pin!r})"], "isolation": "detached-worktree"}
    else:
        Path(forge_host.command["argv"][3]).write_text(f"print({pin!r})\n")

    def runner(request):
        if request["leaf"].get("required_host_check"):
            reviewed.append(request["agent_run_id"])
            return {"status": "succeeded", "verdict": "approve", "summary": "Verified"}
        return {"status": "succeeded", "summary": "Reuse"}

    def mismatch(subject):
        plan = forge_host(subject)
        return replace(plan, manifest=replace(plan.manifest, attempt="previous"))

    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Review existing workflow",
        "workspace_dir": str(repo), "auto_accept": True,
    }, options=engine.StartOptions(leaf_runner=runner, acceptance_command=forge_host.command, counterfactual_provider=mismatch))
    rid = run["run_id"]
    pending = run["pending_decision"]
    assert not reviewed and not run.get("host_check_receipts") and "retry" in pending["options"]
    capture = run["node_states"]["root/author-and-pack"]["workspace_receipt"]
    assert capture["acceptance_check"]["requested_isolation"] == ("strict_acceptance" if strict else "read_only_detached")
    subject = forge_host.requests[-1]
    plan = forge_host(subject)
    archive = plan.runner.compare(plan.stages, plan.manifest, key=plan.key)
    imported = replace(plan, runner=None, archive=archive)
    directory = _store.run_dir(state, rid)
    probe = landlock.probe_acceptance_sandbox
    denied = []

    def without_grader(*, min_abi, read_only=False, **kwargs):
        if read_only:
            return probe(min_abi=min_abi, read_only=True, **kwargs)
        denied.append(min_abi)
        return False, "writable profile unavailable"

    monkeypatch.setattr(landlock, "probe_acceptance_sandbox", without_grader)
    with pytest.raises(ValueError, match="writable profile unavailable"):
        _counterfactual.evaluate(state, directory, subject, plan, stop_requested=lambda: False,
                                 reserve=lambda *_: pytest.fail("consumed a reservation before the writable probe"))
    assert denied == [4 if (landlock.probe_landlock().abi_version or 0) >= 4 else 1]
    assert not (_counterfactual._root(directory, subject) / "request.json").exists()
    for source in (replace(imported, archive=archive + b" "), imported):
        run = engine.decide_run(state, rid, "retry", engine.DecisionOptions(
            expected_decision_id=run["pending_decision"]["decision_id"], leaf_runner=runner, counterfactual_provider=lambda _, plan=source: plan))
        if source is not imported:
            assert run["pending_decision"]["kind"] == "host_check_required" and not reviewed
    assert run["status"] == "completed" and reviewed and len(denied) == 1
    receipt = run["host_check_receipts"][-1]
    assert receipt["archive_sha256"] == hashlib.sha256(archive).hexdigest()
    auditor = "root/adversarial-stress-auditor"
    original = autopilot_support.document(directory)
    cold = State(state.root, read_only=True)
    assert engine.inspect_run(cold, rid)["acceptance_report"]["host_checks"][auditor]["archive_sha256"] == receipt["archive_sha256"]
    _assert_dispatch_binds_host_checks(cold, rid, auditor)

    def discard_live_checks(doc):
        doc.pop("host_check_receipts")
        next(leaf for leaf in doc["leaves"] if leaf["path"] == auditor).pop("required_host_check")

    def change_row(doc):
        row = next(row for row in doc["acceptance_report"]["leaf_results"] if row["node"] == auditor)
        row["agent_run_id"] = receipt["writer_attempt"]

    for change in (discard_live_checks, change_row,
                   lambda doc: doc["node_states"][auditor].update(last_input_digest="f" * 64),
                   lambda doc: doc["acceptance_report"].update(all_reviews_approved=False),
                   lambda doc: doc["node_states"][auditor].update(used_custom_runner=False)):
        mutate_run(state, rid, change)
        with pytest.raises(ValueError):
            engine.inspect_run(cold, rid)
        autopilot_support.replace_document(directory, original)
    substitute = {**receipt, "archive_sha256": "e" * 64}
    mutate_run(state, rid, lambda doc: doc["host_check_receipts"].append(substitute))
    with pytest.raises(ValueError):
        engine.inspect_run(state, rid)


def _assert_dispatch_binds_host_checks(cold, rid, reviewer):
    directory = _store.run_dir(cold, rid)
    journal = autopilot_support.events(directory)
    dispatch, = [row["details"] for row in journal if row["event"] == "leaf_dispatched" and row["details"]["node"] == reviewer]
    digest = dispatch.pop("host_checks_sha256")
    autopilot_support.replace_events(directory, journal)
    with pytest.raises(ValueError, match="host check snapshot"):
        engine.inspect_run(cold, rid)
    dispatch["host_checks_sha256"] = digest
    autopilot_support.replace_events(directory, journal)
    assert engine.inspect_run(cold, rid)["status"] == "completed"


@_LINUX_WORKSPACE
def test_custom_required_host_check_binds_dispatch_snapshot(workspace_project, tmp_path):
    state, repo, head = workspace_project
    root = workflow_definitions.install_preset(state, "dev-loop")["root"]
    writer, review_node = workflow_definitions.get(state, root["id"], root["version"])["definition"]["nodes"]
    compact_doc = workflow_definitions.get(state, review_node["ref"]["id"], review_node["ref"]["version"])["definition"]
    reviewer = {
        **compact_doc["nodes"][0],
        "id": "review",
        "depends_on": ["develop"],
        "inputs": review_node["inputs"],
        "required_host_check": "package.integrity",
    }
    workflow = _install_composition(state, tmp_path, [writer, reviewer])

    def runner(request):
        if request["leaf"].get("required_host_check"):
            return {"status": "succeeded", "summary": "Reviewed", "verdict": "approve"}
        engine.record_host_check_receipt(state, request["run_id"], {
            "check_id": "package.integrity", "status": "passed", "round": 1, "subject_digest": head,
            "writer_leaf": request["leaf"]["path"], "writer_attempt": request["agent_run_id"], "product_inventory_sha256": "a" * 64,
        })
        return {"status": "succeeded", "summary": "Verified package"}

    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": workflow, "goal": "Check package",
        "workspace_dir": str(repo), "auto_accept": True,
    }, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "completed", run.get("stop_reason")
    _assert_dispatch_binds_host_checks(State(state.root, read_only=True), run["run_id"], "root/review")


def test_composed_forge_rejects_two_transitive_writers(workspace_project, tmp_path):
    state, _, _ = workspace_project
    workflow = _compose_forge(state, tmp_path, dev=True)
    doc = workflow_definitions.get(state, workflow, "1.0.0")["definition"]
    doc["nodes"][1]["depends_on"] = ["dev"]
    doc["id"] = "sequential-forge"
    with pytest.raises(ValueError, match="unique workspace writer ancestor"):
        workflow_definitions.import_bundle(state, wf.write_bundle(tmp_path / "sequential", doc))


@pytest.mark.parametrize("change", ["non-reviewer", "advisory", "same-ref", "no-writer"])
def test_required_host_check_requires_independent_reviewer(workspace_project, change):
    state, _, _ = workspace_project
    root = workflow_definitions.install_preset(state, "template-forge")["root"]
    doc = workflow_definitions.get(state, root["id"], root["version"])["definition"]
    graph = workflow_definitions.preview(state.root, root["id"], root["version"], {
        "schema_version": 1, "permissions": doc["permissions"], "limits": doc["limits"],
    })
    author, reviewer = [node for node in graph["instances"] if node["kind"] == "agent"]
    if change == "non-reviewer":
        reviewer["role"] = "implementer"
    elif change == "advisory":
        reviewer["review_requirement"] = "advisory"
    elif change == "same-ref":
        reviewer["ref"] = author["ref"]
    else:
        reviewer["depends_on"] = []
    with pytest.raises(ValueError, match="required_host_check"):
        graph_contracts.verify_compiled_roles(graph)


@_LINUX_WORKSPACE
def test_frozen_forge_rejects_stripped_host_check(workspace_project):
    state, _, _ = workspace_project
    directory, admitted = _admit_loop(workspace_project, "template-forge")
    _, run = _store.load_run_state(state, admitted["run_id"])
    reviewer = next(leaf for leaf in run["leaves"] if leaf["role"] == "reviewer")
    del reviewer["required_host_check"]
    with _store.state_lock(directory):
        _store.save_run_state(directory, run)
    _, stored = _store.load_run_state(state, admitted["run_id"])
    with pytest.raises(ValueError, match="adversarial-stress-auditor differs from frozen manifest"):
        _admission.bind_frozen_review_requirements(directory, stored, complete=True)
    manifest = workflow_definitions.inspect_manifest(directory / "manifest", material=True)
    with pytest.raises(ValueError, match="required_host_check differs from the frozen manifest"):
        _scheduler._verify_frozen_leaf_dependencies(manifest, stored)


@_LINUX_WORKSPACE
@pytest.mark.parametrize("loop", [
    {"revise_from": "root/notes"},
    {"revise_routes": {"source": "root/review-notes", "default": "root/prepare", "routes": {"local": "root/notes"}}},
    {"revise_routes": {"source": "root/review-notes", "default": "root/notes", "routes": {"all": "root/prepare"}}},
])
def test_forge_rejects_partial_revision_at_admission(workspace_project, tmp_path, loop):
    state, _, _ = workspace_project
    workflow = _compose_forge(state, tmp_path)
    with pytest.raises(ValueError, match="required_host_check.*root/forge/adversarial-stress-auditor"):
        _admit_loop(workspace_project, workflow, loop=loop, budget={"max_rounds": 2})


@_LINUX_WORKSPACE
def test_forge_node_revision_cannot_retain_completed_host_review(workspace_project, tmp_path, forge_host):
    state, repo, _ = workspace_project
    workflow = _compose_forge(state, tmp_path)

    def runner(req):
        if req["leaf"]["role"] == "reviewer":
            return {"status": "succeeded", "summary": "Reviewed", "verdict": "approve"}
        return {"status": "succeeded", "summary": "Done"}

    paused = engine.start_run(state, raw_config={
        "project": "demo", "workflow": workflow, "goal": "Review both branches", "workspace_dir": str(repo),
        "budget": {"max_rounds": 2}, "checkpoints": {"root/review-notes": {"mode": "human", "when": "after"}},
    }, options=engine.StartOptions(leaf_runner=runner, acceptance_command=forge_host.command, counterfactual_provider=forge_host))
    reviewer = "root/forge/adversarial-stress-auditor"
    assert paused["node_states"][reviewer]["status"] == "completed"
    pending = paused["pending_decision"]
    assert pending["node"] == "root/review-notes"
    with pytest.raises(ValueError, match="required_host_check.*root/forge/adversarial-stress-auditor"):
        engine.decide_run(state, paused["run_id"], "revise", engine.DecisionOptions(
            expected_decision_id=pending["decision_id"], note="Recheck notes", leaf_runner=runner,
        ))
    _, unchanged = _store.load_run_state(state, paused["run_id"])
    assert unchanged["round"] == 1 and unchanged["pending_decision"] == pending
    assert unchanged["host_check_snapshots"] == paused["host_check_snapshots"]
    assert "revise" not in pending["options"]


@_LINUX_WORKSPACE
def test_reviewer_rejects_stale_and_unidentified_workspace_views(workspace_project) -> None:
    _, repo, base = workspace_project
    run_dir, run = _admit_loop(
        workspace_project, schema_version=1, auto_accept=False, inputs={"repo_view": {"commit": base}},
    )
    identity = ws_identity.verify_workspace_identity(repo, None, check_git_root=True)
    reviewer = next(item for item in run["leaves"] if item["role"] == "reviewer")

    def capture(instance, attempt, round_num, start):
        request = ws_identity.CaptureRequest(
            instance, attempt, round_num, base, start, None, expected_identity=identity,
        )
        return ws_capture.capture_round_evidence(run_dir, repo, request)[1]

    def assert_no_view(producer, artifacts, leaf=reviewer):
        nodes = {**run["node_states"], "root/develop": producer}
        _, view = _views.leaf_read_grants(
            run_dir, {**run, "node_states": nodes}, leaf, extra_grants=(None, artifacts), verify=True,
        )
        assert view is None

    ancestor_head = commit_files(repo, "ancestor commit", {"anc.py": "ANC = 1\n"})
    assert ws_identity.git_head(repo) == ancestor_head
    ancestor = capture("root/ancestor", "1" * 32, 1, base)
    first_head = commit_files(repo, "direct dev commit", {"dev.py": "DEV = 2\n"})
    assert ws_identity.git_head(repo) == first_head
    head_only = {"workspace_receipt": {"round_end_head": first_head}}
    developer = {**run["node_states"]["root/develop"], **head_only}
    assert_no_view(developer, [])
    assert_no_view(developer, [ancestor])

    first = capture("root/develop", "3" * 32, 1, ancestor_head)
    second_head = commit_files(repo, "direct dev commit r2", {"dev2.py": "DEV2 = 3\n"})
    assert ws_identity.git_head(repo) == second_head
    second = capture("root/develop", "4" * 32, 2, first_head)
    assert_no_view({"status": "completed", "workspace_artifact": second}, [first])
    assert_no_view({"status": "pending"}, [ancestor])
    for identity_fields in ({}, {"workspace_receipt": {}}, {"workspace_artifact": {}}, head_only):
        assert_no_view({"status": "pending", **identity_fields}, [first])
    assert_no_view(developer, [second], {k: v for k, v in reviewer.items() if k != "readonly_safe"})


@_LINUX_WORKSPACE
def test_workspace_reviewer_requires_mcp_even_without_initial_repo_view(workspace_project) -> None:
    _, _, base = workspace_project
    _, run = _admit_loop(workspace_project, schema_version=1, auto_accept=False, inputs={"repo_view": {"commit": base}})
    run["initial_context"].pop("repo_view")
    reviewer = next(item for item in run["leaves"] if item["role"] == "reviewer")
    assert _agent_receipts.requires_mcp_receipt(run, reviewer) is True


@_LINUX_WORKSPACE
@pytest.mark.parametrize(("receipt", "grants", "reason"), [
    (None, {"repo_view_granted": True}, "without a verified task-mcp receipt"),
    ({}, {}, "without an available read-only candidate repo/ snapshot"),
])
def test_workspace_approval_requires_verified_reads(receipt, grants, reason) -> None:
    with pytest.raises(ValueError, match=reason):
        _agent_receipts.verify_workspace_artifact_reads(
            receipt, None, role="reviewer", verdict="approve", require_repo_view=True, **grants,
        )


@_LINUX_WORKSPACE
def test_successful_review_without_mcp_receipt_requires_reconciliation() -> None:
    from ergora.autopilot.policy._types import RunVerificationPolicy

    result = {"summary": "Looks good", "verdict": "approve", "artifacts": {"response": "ok"}}
    observed = {
        "run": {
            "status": "succeeded", "input_digest": "a" * 64, "result_sha256": "b" * 64,
            "policy": {"mode": "task-mcp", "capabilities": {"workspace_read": {"effective": "repo-ro"}}},
        },
        "input": {"available": True, "digest": "a" * 64, "leaf_envelope": {"workspace_artifacts": []}},
        "prompt": {"available": True},
        "result": {"available": True, "sha256": "b" * 64, "document": result},
    }
    target = _outcomes.LeafVerificationTarget(
        project_id="demo", agent_run_id="2" * 32, role="reviewer", expected_input_digest="a" * 64,
        policy=RunVerificationPolicy(mode="task-mcp", has_leaf_timeout_cap=False, mcp_identity=None, require_repo_view=True),
    )
    checked = _outcomes._verify_succeeded_with_mcp_reads(observed, target, verified_mcp=None)
    assert checked.needs_reconciliation is True
    assert "without a verified task-mcp receipt" in checked.summary


@pytest.fixture
def published_snapshot(tmp_path: Path):
    repo, run_dir = tmp_path / "repo", tmp_path / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    head = init_git_repo(repo)
    ref, err = ws_helper._freeze_workspace_repo_view(run_dir, repo, head)
    assert err is None and ref is not None and ref["commit"] == head
    commit_files(repo, "direct dev commit r2", {"dev2.py": "DEV2 = 3\n"})
    dest = run_dir / "artifacts" / "workspace-repo" / head
    assert dest.is_dir() and dest.with_suffix(".json").is_file()
    assert ref["sha256"] == hashlib.sha256(dest.with_suffix(".json").read_bytes().removesuffix(b"\n")).hexdigest()
    return run_dir, repo, dest, ref


@_LINUX_WORKSPACE
def test_cached_snapshot_bypasses_live_precheck_and_materialization_margin(published_snapshot, monkeypatch) -> None:
    run_dir, repo, dest, ref = published_snapshot
    # The published descriptor still authenticates its original Git store.
    def reject_live_tree(*args, **kwargs):
        raise OSError("git ls-tree failed: broken")

    monkeypatch.setattr(git, "run_bounded", reject_live_tree)
    assert ws_helper._freeze_workspace_repo_view(run_dir, repo, dest.name) == (ref, None)
    monkeypatch.setattr(ws_helper.time, "monotonic", lambda: 1000.0)
    hit = (True, f"HIT:{ref['sha256']}".encode(), False, "")
    monkeypatch.setattr(ws_helper, "_run_bounded_repo_helper", lambda *a, **k: hit)
    assert ws_helper._freeze_workspace_repo_view(run_dir, repo, dest.name, deadline=1001.0) == (ref, None)


@_LINUX_WORKSPACE
def test_snapshot_cleanup_refuses_bookkeeping_and_published_tree(published_snapshot) -> None:
    _, _, dest, _ = published_snapshot
    meta = dest.with_suffix(".json")
    for path in (dest.parent / ".lock", meta):
        with pytest.raises(ValueError, match="non-commit"):
            ws_helper._remove_uncommitted_repo_dir(dest.parent, path)
    with pytest.raises(OSError, match="Refusing to delete published repository snapshot"):
        ws_helper._remove_uncommitted_repo_dir(dest.parent, dest)
    assert dest.is_dir() and meta.is_file()


def _fail_snapshot_spawn(monkeypatch, reason):
    spawn = subreaper.spawn_linux_subreaper_process

    def fail_check(command, *args, **kwargs):
        if "--check-only" in command:
            raise OSError(reason)
        return spawn(command, *args, **kwargs)

    monkeypatch.setattr(subreaper, "spawn_linux_subreaper_process", fail_check)


@_LINUX_WORKSPACE
@pytest.mark.parametrize("reason", ["repository snapshot timed out", "spawn fail"])
def test_cached_snapshot_helper_failure_preserves_tree(published_snapshot, monkeypatch, reason) -> None:
    run_dir, repo, dest, _ = published_snapshot

    if reason == "spawn fail":
        _fail_snapshot_spawn(monkeypatch, reason)
    else:
        monkeypatch.setattr(ws_helper, "_run_bounded_repo_helper", lambda *a, **kw: (False, b"", False, reason))
    assert ws_helper._freeze_workspace_repo_view(run_dir, repo, dest.name) == (None, reason)
    assert dest.is_dir() and dest.with_suffix(".json").is_file()


@_LINUX_WORKSPACE
@pytest.mark.parametrize(("case", "commit", "reason"), [
    ("fifo", "b" * 40, "non-regular"),
    ("copied metadata", "c" * 40, "mismatch"),
])
def test_cached_snapshot_rejects_invalid_metadata(published_snapshot, monkeypatch, case, commit, reason) -> None:
    run_dir, repo, dest, _ = published_snapshot
    meta = dest.parent / f"{commit}.json"
    if case == "fifo":
        os.mkfifo(meta)
    else:
        meta.write_bytes(dest.with_suffix(".json").read_bytes())
        monkeypatch.setenv("PYTHONOPTIMIZE", "1")
    try:
        ref, err = ws_helper._freeze_workspace_repo_view(run_dir, repo, commit)
        assert ref is None and err is not None and reason in err.lower()
    finally:
        meta.unlink(missing_ok=True)


@_LINUX_WORKSPACE
def test_published_snapshot_survives_metadata_io_error(published_snapshot, monkeypatch) -> None:
    run_dir, repo, dest, _ = published_snapshot
    meta = dest.with_suffix(".json")
    real_lstat = os.lstat

    def eio_lstat(path, *args, **kwargs):
        if path == meta.name:
            raise OSError(errno.EIO, "simulated I/O error")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", eio_lstat)
    with pytest.raises(OSError) as exc_info:
        ws_repository._freeze_repo_view_posix(run_dir, repo, dest.name)
    assert exc_info.value.errno == errno.EIO
    assert dest.is_dir() and meta.is_file()


@_LINUX_WORKSPACE
def test_orphan_cleanup_unlinks_nested_symlink_without_following_it(tmp_path: Path) -> None:
    outside = tmp_path / "outside_target"
    outside.mkdir()
    victim = outside / "keep.txt"
    victim.write_text("DO_NOT_DELETE", encoding="utf-8")
    orphan = tmp_path / "run" / "artifacts" / "workspace-repo" / ("d" * 40)
    orphan.mkdir(parents=True)
    (orphan / "link_to_outside").symlink_to(outside)
    (orphan / "inner.txt").write_text("delete me", encoding="utf-8")
    ws_helper._remove_uncommitted_repo_dir(orphan.parent, orphan)
    assert not orphan.exists()
    assert victim.read_text(encoding="utf-8") == "DO_NOT_DELETE"


@_LINUX_WORKSPACE
@pytest.mark.parametrize(("link", "commit", "name", "contents"), [
    ("artifacts", "1" * 40, "safe.txt", "KEEP"),
    ("run", "2" * 40, "safe2.txt", "KEEP2"),
])
def test_orphan_cleanup_rejects_symlinked_parent(tmp_path, link, commit, name, contents) -> None:
    run, outside = tmp_path / "run", tmp_path / "outside"
    parent = run if link == "run" else run / "artifacts"
    parent.parent.mkdir(parents=True, exist_ok=True)
    parent.symlink_to(outside)
    dest = run / "artifacts" / "workspace-repo" / commit
    victim = outside / dest.relative_to(parent) / name
    victim.parent.mkdir(parents=True)
    victim.write_text(contents, encoding="utf-8")
    with pytest.raises(OSError, match="Not a directory|cannot use symlinks or reparse points"):
        ws_helper._remove_uncommitted_repo_dir(dest.parent, dest)
    assert victim.read_text(encoding="utf-8") == contents


@_LINUX_WORKSPACE
@pytest.mark.parametrize(("commit", "fail_at"), [
    pytest.param(None, 0, id="missing-commit"),
    pytest.param("e" * 40, 1, id="disk-full"),
    pytest.param("a" * 40, 3, id="timeout-cleanup"),
])
def test_stop_interrupts_missing_commit_or_helper_error(tmp_path, monkeypatch, commit, fail_at) -> None:
    calls = 0

    def fail_during_stop(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == fail_at:
            raise OSError("cleanup spawn failed" if calls == 3 else "disk full")
        if calls == 1:
            return True, b"MISS", False, ""
        return False, b"", False, "repository snapshot timed out"

    if fail_at == 3:
        commit = init_git_repo(tmp_path / "repo")  # Real precheck before the materialization timeout.
    monkeypatch.setattr(ws_helper, "_run_bounded_repo_helper", fail_during_stop)
    with pytest.raises(ws_identity.CaptureStoppedError):
        ws_helper._freeze_workspace_repo_view(
            tmp_path / "run", tmp_path / "repo", commit, stop_requested=lambda: calls == fail_at,
        )
    assert calls == fail_at


def test_isolated_repo_helpers_disable_bytecode() -> None:
    script = "import sys; print(sys.flags.isolated, sys.flags.dont_write_bytecode)"
    native = ws_helper._run_bounded_repo_helper(script, [], max_out_bytes=64, deadline=None, stop_requested=None)
    gated = ws_helper._run_bounded_repo_helper_windows(
        script, [], dict(os.environ), ws_helper.HelperLimits(64, time.monotonic() + 30, None, None))
    for ok, output, truncated, error in (native, gated):
        assert ok and not truncated and output.strip() == b"1 1", error


@_LINUX_WORKSPACE
def test_stop_while_polling_successful_repo_helper() -> None:
    polls = 0

    def stop_late() -> bool:
        nonlocal polls
        polls += 1
        return polls >= 4

    with pytest.raises(ws_identity.CaptureStoppedError):
        ws_helper._run_bounded_repo_helper(
            "import sys, time; time.sleep(0.08); sys.stdout.write('ok')",
            [], max_out_bytes=128, deadline=None, stop_requested=stop_late,
        )


@_LINUX_WORKSPACE
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_inherited_stdout_releases_reader_threads(tmp_path, monkeypatch, platform) -> None:
    pid_file, release = tmp_path / "holder.pid", tmp_path / "release"
    child = (
        "import os, sys, time\n"
        "dead = time.monotonic() + 15\n"
        "while time.monotonic() < dead and not os.path.exists(sys.argv[1]):\n"
        "    time.sleep(0.02)\n"
    )
    snippet = (
        "import subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], "
        "stdout=sys.stdout, stderr=subprocess.DEVNULL, start_new_session=True); "
        "open(sys.argv[3], 'w').write(str(p.pid))"
    )
    threads_before = threading.active_count()
    started = time.monotonic()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(sys, "platform", platform)
            mp.setattr(ws_identity, "_READER_JOIN_TIMEOUT", 0.2)
            ok, _, _, msg = ws_helper._run_bounded_repo_helper(
                snippet, [child, str(release), str(pid_file)], max_out_bytes=1024, deadline=None, stop_requested=None,
            )
        assert time.monotonic() - started < 3.0
        assert threading.active_count() <= threads_before
        assert pid_file.is_file()
        if platform == "linux":
            assert ok is True and msg == ""
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)
        else:
            assert ok is False and "reader timed out" in msg
    finally:
        # Release any remaining process without sending a signal to a potentially recycled PID.
        release.write_text("stop", encoding="utf-8")


@_LINUX_WORKSPACE
def test_stdout_overflow_confirms_live_subreaper_cleanup() -> None:
    ok, _, truncated, msg = ws_helper._run_bounded_repo_helper(
        "import sys, time; sys.stdout.write('X' * 4096); sys.stdout.flush(); time.sleep(5)",
        [], max_out_bytes=64, deadline=None, stop_requested=None,
    )
    assert ok is False and truncated is True and "exceeds 2 MiB limit" in msg and "unconfirmed" not in msg


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp and sealed artifacts require Linux")
def test_stage2_workspace_retry_failed_preserves_wip_on_writer_timeout(tmp_path: Path) -> None:
    import shutil

    from ergora.interfaces.terminal import autopilot_cli

    # Case A: Stage-2 workspace writer times out leaving uncommitted WIP; retry preserves WIP & injects [Retry Context].
    state_a = State(tmp_path / "home-a")
    repo_a = tmp_path / "repo-a"
    init_git_repo(repo_a)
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
        return {
            "status": "succeeded",
            "result": {
                "summary": "Verified resumed WIP",
                "decision": "approve",
                "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
            },
        }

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
    with ws_identity.workspace_lock(repo_a), pytest.raises(BlockingIOError):
        engine.retry_failed_run(state_a, failed_a["run_id"], leaf_runner=writer_timeout_once)
    still_failed_a = engine.inspect_run(state_a, failed_a["run_id"])
    assert still_failed_a["status"] == "failed"
    assert still_failed_a["node_states"]["root/develop"]["last_run_id"] == failed_a["node_states"]["root/develop"]["last_run_id"]

    # Swapping workspace directory before retry must fail closed without mutating run state.
    backup_a = tmp_path / "repo-a-moved"
    repo_a.rename(backup_a)
    init_git_repo(repo_a)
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
    assert calls_a == {
        "root/develop": 2,
        "root/review/structure-and-quality": 1,
        "root/review/correctness-and-tests": 1,
    }
    assert seen_retry_task and "- Retry Context:" in seen_retry_task[0] and "leaf_timeout" in seen_retry_task[0]
    assert resumed_a["feedback_notes"] == []
    assert (repo_a / "wip_feature.py").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity workspace-task-mcp and sealed artifacts require Linux")
def test_stage2_workspace_retry_failed_preserves_completed_writer(tmp_path: Path) -> None:
    # Case B: Writer succeeds cleanly; reviewer times out; retry skips writer and verifies sealed capture & repo/ view.
    state_b = State(tmp_path / "home-b")
    repo_b = tmp_path / "repo-b"
    init_git_repo(repo_b)
    projects.create(state_b, "retry-b", repo_b)
    calls_b: dict[str, int] = {}

    target_rev = "root/review/structure-and-quality"

    def reviewer_timeout_once(attempt: dict[str, Any]) -> dict[str, Any]:
        path = attempt["leaf"]["path"]
        calls_b[path] = calls_b.get(path, 0) + 1
        if path == "root/develop":
            ws = attempt["workspace_dir"]
            commit_files(ws, "clean fix", {"clean_fix.py": "OK = True\n"})
            return {"status": "succeeded", "result": {"summary": "Committed clean fix"}}
        if path == target_rev and calls_b[path] == 1:
            return {"status": "timed_out", "error": "Reviewer idle timeout", "timeout_reason": "inactivity"}
        return {
            "status": "succeeded",
            "result": {
                "summary": "Approved on retry",
                "decision": "approve",
                "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
            },
        }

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
    assert failed_b["node_states"][target_rev]["status"] == "failed"
    record_native_failure(state_b, failed_b, target_rev, "timed_out")

    # Tampering with completed writer's sealed workspace sidecar OR repo_view metadata must block reviewer retry before mutating state.
    run_dir_b = _store.run_dir(state_b, failed_b["run_id"])
    dev_run_id = failed_b["node_states"]["root/develop"]["last_run_id"]
    sidecar_b = run_dir_b / "artifacts" / "workspace" / f"ws-{dev_run_id}.receipt.json"
    orig_sidecar = sidecar_b.read_bytes()
    sidecar_b.chmod(0o600)
    sidecar_b.write_bytes(b"{}")
    sidecar_b.chmod(0o400)
    with pytest.raises(ValueError, match="Workspace capture receipt has invalid schema version"):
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
    with pytest.raises(ValueError, match="Workspace repository view differs from its original capture"):
        engine.retry_failed_run(state_b, failed_b["run_id"], leaf_runner=reviewer_timeout_once)
    assert engine.inspect_run(state_b, failed_b["run_id"])["node_states"][target_rev]["last_run_id"] == failed_b["node_states"][target_rev]["last_run_id"]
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
    assert engine.inspect_run(state_b, failed_b["run_id"])["node_states"][target_rev]["last_run_id"] == failed_b["node_states"][target_rev]["last_run_id"]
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
        assert engine.inspect_run(state_b, failed_b["run_id"])["node_states"][target_rev]["last_run_id"] == failed_b["node_states"][target_rev]["last_run_id"]
    finally:
        loose_blob.write_bytes(orig_loose)
        loose_blob.chmod(0o444)

    # Self-Audit P1-4 + Codex R14 P1 #4: Tampering OR deleting cached leaf["permissions"] must be rejected.
    tampered_run = json.loads(json.dumps(failed_b))
    tampered_run["leaves"][1]["permissions"] = {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": []}
    with pytest.raises(ValueError, match="permissions"):
        _admission.bind_frozen_review_requirements(run_dir_b, tampered_run)
    omitted_perms_run = json.loads(json.dumps(failed_b))
    omitted_perms_run["leaves"][0].pop("permissions", None)
    with pytest.raises(ValueError, match="permissions"):
        _admission.bind_frozen_review_requirements(run_dir_b, omitted_perms_run)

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
    assert calls_b["root/develop"] == 1 and calls_b[target_rev] == 2


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifact verification requires Linux")
def test_capture_round_evidence_full_8mib_budget_with_max_repo_skip_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Self-Audit P1-3: Freezing repo_view before reserving header bytes prevents 8 MiB overflow when skipped reason is near 256 chars.
    repo = tmp_path / "repo"
    init_git_repo(repo)
    run_dir = tmp_path / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    drop_dir, drop_ident = ws_drops.create_round_evidence_dir(run_dir, 1, "a" * 32)
    payload = b"x" * ws_drops.MAX_SINGLE_EVIDENCE_BYTES
    for idx in range(9):
        (drop_dir / f"ev-{idx:02d}.log").write_bytes(payload)
    skip_msg = ("skipped: " + '\\"' * 64 + "z" * 200)[:256]
    _fail_snapshot_spawn(monkeypatch, skip_msg)
    req = ws_identity.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id="a" * 32,
        baseline_head=ws_identity.git_head(repo),
        round_start_head=ws_identity.git_head(repo),
        evidence_drop_dir=drop_dir,
        expected_identity=ws_identity.workspace_identity(repo),
        expected_drop_identity=drop_ident,
    )
    receipt, artifact = ws_capture.capture_round_evidence(run_dir, repo, req)
    assert receipt["workspace_repo_view_skipped"] == skip_msg
    assert artifact["size"] <= ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES
    assert receipt["truncated_evidence_files"] == 1
    assert receipt["evidence_omitted_files"] == 1
    assert receipt["evidence_collection_limit_reached"] is True


def test_portable_windows_repo_helper_guards_and_reparse_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Portable helper guards and Win32 reparse-point checks run on both Linux and Windows CI."""
    import stat as _stat
    import time as _time

    ok_err, _, _, msg_err = ws_helper._run_bounded_repo_helper_windows(
        f"import sys; sys.stderr.write('x' * {ws_helper._MAX_HELPER_ERR_BYTES + 1}); sys.stderr.flush()",
        [],
        dict(os.environ),
        ws_helper.HelperLimits(1024, _time.monotonic() + 30.0, None, None),
    )
    assert ok_err is False and "stderr exceeds limit" in msg_err
    assert ws_helper._parse_freeze_helper_output(b"MI\xffSS") == (None, False)
    assert ws_repository._META_TMP_RE.fullmatch(".meta.notes.tmp") is None
    assert ws_repository._META_TMP_RE.fullmatch(".meta.1234.56789.tmp") is not None

    fake_reparse_flag = getattr(os.stat_result, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    with monkeypatch.context() as mp:
        mp.setattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", fake_reparse_flag, raising=False)

        class _FakeJunctionStat:
            st_mode = _stat.S_IFDIR | 0o700
            st_file_attributes = fake_reparse_flag

        assert ws_repository._is_reparse_or_link_stat(_FakeJunctionStat()) is True  # type: ignore[arg-type]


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
            ws_repository._write_exclusive_meta_fd(repo_fd, "commit.json", b'{"ok":true}\n')
    finally:
        os.close(repo_fd)
    assert events == ["link", "fsync_dir", "unlink", "fsync_dir"]
    assert (tmp_path / "commit.json").stat().st_nlink == 1
    assert (tmp_path / "commit.json").read_bytes() == b'{"ok":true}\n'


_OPT_USAGE = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}


@pytest.mark.skipif(sys.platform != "linux", reason="Native extended wall grants and workspace-task-mcp require Linux")
@pytest.mark.usefixtures("source_task_mcp")
def test_r14_default_optimization_loop_native_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Codex R14 P1 #1: Default training-optimization-loop (wall=28800, leaf=7200 defaulted) dispatches natively.
    state_opt = State(tmp_path / "home-opt")
    repo_opt = tmp_path / "repo-opt"
    init_git_repo(repo_opt)
    projects.create(state_opt, "opt-demo", repo_opt)

    def stub_agy_cmd(self, request):
        reply = (
            {"summary": "Reviewed", "decision": "request-changes", **trial_review("diagnostic_only")}
            if request.role == "reviewer"
            else {"summary": "Optimized", "artifacts": {"response": "ok"}}
        )
        return workspace_reply(request, reply, read=False, usage=_OPT_USAGE)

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
    assert _agent_receipts.extended_wall_grant(admitted, admitted["leaves"][0]) == 7200
    completed = engine.advance_run(State(state_opt.root), admitted["run_id"])
    assert completed["node_states"]["root/execute"]["status"] == "completed", completed.get("stop_reason")
    assert completed["node_states"]["root/review"]["status"] == "completed", completed.get("stop_reason")
    exec_native = run_inspection.inspect_run(State(state_opt.root), "opt-demo", completed["node_states"]["root/execute"]["last_run_id"])["run"]
    assert exec_native["status"] == "succeeded" and exec_native["max_timeout_seconds"] == 7200

    # Codex R15 P1 #1 & #2: Per-leaf extended wall grants never leak from siblings, and incomplete timeout policies fail closed.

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
    exec_leaf, rev_leaf = admitted_split["leaves"]
    assert _agent_receipts.extended_wall_grant(admitted_split, exec_leaf) is None
    # The frozen workspace baseline still requires an MCP grant, independently of the timeout.
    assert _agent_receipts.requires_mcp_receipt(admitted_split, exec_leaf)
    assert _agent_receipts.requires_leaf_envelope(admitted_split, exec_leaf)
    assert _agent_receipts.extended_wall_grant(admitted_split, rev_leaf) == 4200
    incomplete_policy = json.loads(json.dumps(admitted_split))
    incomplete_policy["admission"]["resolved_timeouts"]["root/execute"].pop("leaf_timeout_seconds")
    with pytest.raises(ValueError, match="incomplete"):
        _tickets._frozen_timeout_policy(incomplete_policy, "root/execute")
    assert _agent_receipts.extended_wall_grant(incomplete_policy, exec_leaf) is None
    missing_row = json.loads(json.dumps(admitted_split))
    missing_row["admission"]["resolved_timeouts"].pop("root/execute")
    with pytest.raises(ValueError, match="missing its frozen timeout policy"):
        _tickets._frozen_timeout_policy(missing_row, "root/execute")


@_LINUX_WORKSPACE
def test_workspace_attempt_owner_and_interrupted_retry_head(tmp_path, monkeypatch):
    from ergora.autopilot.state import _events

    # Even a writer with no prior artifacts must be bound to its owner before it can suspend.
    state_env = State(tmp_path / "home-env")
    repo_env = tmp_path / "repo-env"
    init_git_repo(repo_env)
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
            "goal": "Verify writer attempt identity on replay",
            "auto_accept": True,
            "budget": {"max_rounds": 2},
        },
        options=engine.StartOptions(leaf_runner=fail_dev_once),
    )
    run_dir_env = _store.run_dir(state_env, failed_env["run_id"])
    dev_leaf = failed_env["leaves"][0]
    prepared = workflow_definitions.inspect_input(seen_input_dirs[0], material=True)
    envelope = prepared["leaf_envelope"]
    assert envelope["parent_run_id"] == failed_env["run_id"] and envelope["dispatch_round"] == 1
    _agent_receipts.read_bound_leaf_task(prepared, failed_env, dev_leaf, 1, run_dir_env)
    for forged in (None, {**envelope, "parent_run_id": "other-run"}, {**envelope, "dispatch_round": 2}):
        with pytest.raises(_agent_receipts.ReceiptVerificationError):
            _agent_receipts.read_bound_leaf_task({**prepared, "leaf_envelope": forged}, failed_env, dev_leaf, 1, run_dir_env)

    # 3. Codex R14 P1 #3: Interrupted retry followed by external commit refreshes retry_context.current_head on ordinary advance.
    record_native_failure(state_env, failed_env, "root/develop", "timed_out")

    def fail_retry_event(rdir, details, **kw):
        raise OSError("Simulated event write crash after save_run_state")

    with monkeypatch.context() as mp:
        mp.setattr(_events, "append_retry_event", fail_retry_event)
        with pytest.raises(OSError, match="Simulated event write crash"):
            engine.retry_failed_run(state_env, failed_env["run_id"], leaf_runner=fail_dev_once)

    # Another writer commits while lock is released before ordinary advance resumes the pending writer.
    commit_files(repo_env, "external commit after interrupted retry", {"external_commit.txt": "changed\n"})
    new_head = ws_identity.git_head(repo_env)
    assert new_head is not None

    seen_resumed_task: list[str] = []

    def resume_runner(attempt: dict[str, Any]) -> dict[str, Any]:
        if attempt["leaf"]["path"] == "root/develop":
            seen_resumed_task.append(attempt["task_text"])
            return {"status": "succeeded", "result": {"summary": "Resumed"}}
        return {
            "status": "succeeded",
            "result": {
                "summary": "Approved",
                "decision": "approve",
                "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
            },
        }

    advanced = engine.advance_run(state_env, failed_env["run_id"], leaf_runner=resume_runner)
    assert advanced["status"] == "completed"
    assert seen_resumed_task and f"current_head={new_head} [HEAD CHANGED since failed attempt started]" in seen_resumed_task[0]


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifact verification requires Linux")
def test_capture_round_evidence_256kib_high_escape_git_log_and_status_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """High-escape git log subjects (6x JSON expansion) and git status lines stay <= 256 KiB and round-trip on read & retry."""
    repo = tmp_path / "repo"
    init_git_repo(repo)
    baseline_head = ws_identity.git_head(repo)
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
    req = ws_identity.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
        expected_identity=ws_identity.workspace_identity(repo),
    )

    receipt, artifact = ws_capture.capture_round_evidence(run_dir, repo, req)
    ws_root = run_dir / "artifacts" / "workspace"
    sidecar_path = ws_root / f"ws-{run_id}.receipt.json"
    assert sidecar_path.stat().st_size <= ws_report._MAX_RECEIPT_SIDECAR_BYTES
    receipt_fields = {k: v for k, v in receipt.items() if k not in {"artifact_uri", "artifact_sha256", "artifact_size"}}
    assert receipt["round_commits"] and "...[truncated]" in receipt["round_commits"][0]
    assert receipt["commits_since_baseline"] and "...[truncated]" in receipt["commits_since_baseline"][0]

    markdown = (ws_root / artifact["handle"]["locator"]).read_bytes()
    header, end, _ = markdown.partition(b"\n```\n")
    assert end and len(header + end) <= 256 * 1024
    encoded = json.dumps(receipt_fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    assert hashlib.sha256(encoded).hexdigest().encode() in header.split(b"\n", 1)[0]
    assert b'"commits_since_baseline"' not in markdown
    loaded_receipt, loaded_artifact = ws_seal.load_verified_round_capture(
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
    retry_receipt, retry_artifact = ws_capture.capture_round_evidence(run_dir, repo, req)
    assert retry_receipt == receipt and retry_artifact == artifact

    # 2. High-escape git status paths (> 300 KiB JSON-expanded across 64 lines) stay bounded, non-empty, and round-trip.
    real_run_git = git.run_bounded
    high_escape_status = "\n".join(
        f'?? "dir_{idx:02d}/' + ('\\"\\\\' + "\x01") * 180 + '.tmp"'
        for idx in range(64)
    )

    def status_injected_git(command, *args, **kwargs):
        if "status" in command:
            return git.GitOutput(0, high_escape_status.encode(), b"", False)
        return real_run_git(command, *args, **kwargs)

    run_id_status = "f" * 32
    req_status = replace(req, agent_run_id=run_id_status)
    # Real git quotes SOH before the 64 KiB stdout cap. Inject the expanded lines to reach the JSON cap.
    with monkeypatch.context() as status_patch:
        status_patch.setattr(git, "run_bounded", status_injected_git)
        st_receipt, st_artifact = ws_capture.capture_round_evidence(run_dir, repo, req_status)
        st_retry_receipt, st_retry_artifact = ws_capture.capture_round_evidence(run_dir, repo, req_status)
        assert st_retry_receipt == st_receipt and st_retry_artifact == st_artifact
        assert st_receipt["git_status_short"]  # dirty tree must never collapse to []
        assert (ws_root / f"ws-{run_id_status}.receipt.json").stat().st_size <= ws_report._MAX_RECEIPT_SIDECAR_BYTES
        st_loaded_r, st_loaded_a = ws_seal.load_verified_round_capture(
            run_dir, instance="root/develop", agent_run_id=run_id_status, expected_round=1,
        )
        assert st_loaded_r == st_receipt and st_loaded_a == st_artifact

        # 3. Progressive tier fallback under tight budget + fail-closed before sealing on irreducible overflow.
        run_id_tight = "1" * 32
        req_tight = replace(req, agent_run_id=run_id_tight)
        with monkeypatch.context() as mp:
            mp.setattr(ws_report, "_MAX_RECEIPT_SIDECAR_BYTES", 4096)
            tight_r, tight_a = ws_capture.capture_round_evidence(run_dir, repo, req_tight)
            assert tight_r["git_status_short"]
            assert (ws_root / f"ws-{run_id_tight}.receipt.json").stat().st_size <= 4096
            assert ws_seal.load_verified_round_capture(
                run_dir, instance="root/develop", agent_run_id=run_id_tight, expected_round=1,
            ) == (tight_r, tight_a)
            assert ws_capture.capture_round_evidence(run_dir, repo, req_tight) == (tight_r, tight_a)

    run_id_impossible = "2" * 32
    req_impossible = replace(req, agent_run_id=run_id_impossible)
    with monkeypatch.context() as mp:
        mp.setattr(ws_report, "_MAX_RECEIPT_SIDECAR_BYTES", 512)
        with pytest.raises(ValueError, match="exceeds maximum byte limit"):
            ws_capture.capture_round_evidence(run_dir, repo, req_impossible)
    assert not (ws_root / f"ws-{run_id_impossible}.md").exists()
    assert not (ws_root / f"ws-{run_id_impossible}.receipt.json").exists()

    _assert_oversized_registration_rejected(run_dir, ws_root, baseline_head, receipt_fields)


def _assert_oversized_registration_rejected(run_dir, ws_root, baseline_head, receipt_fields):
    # 4. Direct _register_workspace_capture guard never seals an unreadable oversized header or sidecar.
    run_id_direct = "3" * 32
    req_direct = ws_identity.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id_direct,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
    )
    oversized_receipt = {**receipt_fields, "agent_run_id": run_id_direct, "round_commits": ["x" * (ws_report._MAX_RECEIPT_SIDECAR_BYTES + 100)]}
    oversized_md = ws_report._format_capture_header(req_direct, oversized_receipt) + "\n"
    with pytest.raises(ValueError, match="truncated|exceeds maximum byte limit"):
        ws_seal._register_workspace_capture(run_dir, req_direct, oversized_md, oversized_receipt)
    assert not (ws_root / f"ws-{run_id_direct}.md").exists()
    assert not (ws_root / f"ws-{run_id_direct}.receipt.json").exists()

    # Craft a receipt whose report header fits <= 256 KiB, while canonical sidecar (with handle/artifact) exceeds 256 KiB.
    run_id_sidecar = "4" * 32
    req_sidecar = ws_identity.CaptureRequest(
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
    limit = 256 * 1024
    pad_len = limit - len(json.dumps(base_sidecar_receipt, separators=(",", ":")).encode()) - 1
    edge_receipt = {**base_sidecar_receipt, "pad": "p" * pad_len}
    edge_md = ws_report._format_capture_header(req_sidecar, edge_receipt) + "\n"
    assert len(edge_md.encode()) <= limit
    # Even the smallest JSON envelope overflows, before adding the artifact handle.
    minimum = len(json.dumps({"receipt": edge_receipt}, separators=(",", ":")).encode())
    assert minimum > limit
    assert ws_report._sidecar_size_upper_bound(req_sidecar, edge_receipt, raw_size=len(edge_md.encode())) >= minimum
    with pytest.raises(ValueError, match="sidecar exceeds maximum byte limit"):
        ws_seal._register_workspace_capture(run_dir, req_sidecar, edge_md, edge_receipt)
    assert not (ws_root / f"ws-{run_id_sidecar}.md").exists()
    assert not (ws_root / f"ws-{run_id_sidecar}.receipt.json").exists()


def test_capture_request_rejects_multiline_and_control_char_instance(tmp_path: Path) -> None:
    """Multiline or control-character request.instance must fail closed before formatting or sealing."""
    repo = tmp_path / "repo"
    init_git_repo(repo)
    head = ws_identity.git_head(repo)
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
        req = ws_identity.CaptureRequest(
            round_num=1,
            instance=bad_instance,
            agent_run_id=run_id,
            baseline_head=head,
            round_start_head=head,
            evidence_drop_dir=None,
            expected_identity=ws_identity.workspace_identity(repo),
        )
        with pytest.raises(ValueError, match="Invalid instance"):
            ws_report._format_capture_header(req, {"round": 1})
        with pytest.raises(ValueError, match="Invalid instance"):
            ws_seal._register_workspace_capture(run_dir, req, "# dummy\n", {"round": 1})
        with pytest.raises(ValueError, match="Invalid instance"):
            ws_capture.capture_round_evidence(run_dir, repo, req)
        assert not (ws_root / f"ws-{run_id}.md").exists()
        assert not (ws_root / f"ws-{run_id}.receipt.json").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Sealed read-only artifact verification requires Linux")
def test_capture_round_evidence_8mib_multibyte_utf8_two_sided_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two-sided producer/reader verification at the 8 MiB UTF-8 boundary (exact 8_388_608 B pass, 8_388_609 B fail-closed)."""
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    repo = tmp_path / "repo"
    init_git_repo(repo)
    baseline_head = ws_identity.git_head(repo)
    assert baseline_head is not None

    # Multibyte UTF-8 (3-byte CJK + 4-byte emoji) plus escaped punctuation in diff and dropped logs.
    commit_files(repo, "add multibyte utf8 payload", {"utf8_payload.txt": ('测试🚀\\"\\\\\x01' * 120 + "\n") * 40})

    run_dir = tmp_path / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    run_id = "8" * 32
    drop_dir, drop_ident = ws_drops.create_round_evidence_dir(run_dir, 1, run_id)

    # Exercise the shared capture budget across separate multibyte evidence files.
    utf8_chunk = ("数据🚀\\\"\x01" * 16 + "\n").encode("utf-8")
    one_mib_utf8 = (utf8_chunk * ((ws_drops.MAX_SINGLE_EVIDENCE_BYTES // len(utf8_chunk)) + 1))[: ws_drops.MAX_SINGLE_EVIDENCE_BYTES - 16]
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
    _fail_snapshot_spawn(monkeypatch, skip_msg)
    req = ws_identity.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=run_id,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=drop_dir,
        expected_identity=ws_identity.workspace_identity(repo),
        expected_drop_identity=drop_ident,
    )
    receipt, artifact = ws_capture.capture_round_evidence(run_dir, repo, req)
    assert receipt["workspace_repo_view_skipped"] == skip_msg
    assert artifact["size"] < 256 * 1024
    grants = _grants.verify_workspace_artifact_grants(run_dir, [artifact], receipts={})
    fixed = {artifact["uri"], f"workspace/evidence-{run_id}/INDEX.md"}
    assert fixed <= grants.keys()
    assert len(grants) == len(fixed) + len(receipt["captured_evidence_files"])
    assert all(len(uri.rsplit("/", 1)[-1]) == 64 for uri in grants.keys() - fixed)
    ws_root = run_dir / "artifacts" / "workspace"
    private = json.loads((ws_root / f"evidence-{run_id}.json").read_bytes())
    retained = 0
    for name, member in private.items():
        if name.endswith(".txt"):
            content = (ws_root / member["locator"]).read_bytes()
            content.decode("utf-8", errors="strict")
            assert member["size_bytes"] == len(content)
            if not member["provenance"]["clipped"]:
                assert content == one_mib_utf8
            retained += len(content)
    assert 7_500_000 < retained <= ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES
    assert receipt["truncated_evidence_files"] >= 1
    assert (receipt["evidence_omitted_files"] or 0) >= 1
    assert receipt["evidence_collection_limit_reached"] is True

    md_path = ws_root / artifact["handle"]["locator"]
    md_bytes = md_path.read_bytes()
    assert len(md_bytes) == artifact["size"]
    assert "测试.txt" not in md_bytes.decode("utf-8", errors="strict")
    assert (ws_root / f"ws-{run_id}.receipt.json").stat().st_size <= ws_report._MAX_RECEIPT_SIDECAR_BYTES

    loaded_r, loaded_a = ws_seal.load_verified_round_capture(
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
        offset=max(0, artifact["size"] - 4096),
        max_bytes=4096,
    )
    assert tail_slice == md_bytes[-4096:]
    # Idempotent retry at ~8 MiB boundary must succeed identically.
    assert ws_capture.capture_round_evidence(run_dir, repo, req) == (receipt, artifact)

    # Exact 8_388_608 B passes two-sided producer + reader; 8_388_609 B fails closed before sealing any file.
    base_receipt = {k: v for k, v in receipt.items() if k not in {"artifact_uri", "artifact_sha256", "artifact_size"}}
    exact_id = "9" * 32
    exact_req = ws_identity.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=exact_id,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
    )
    base_receipt.pop("evidence_manifest_sha256")
    exact_receipt = {**base_receipt, "agent_run_id": exact_id}
    exact_header = ws_report._format_capture_header(exact_req, exact_receipt) + "\n"
    remaining = ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES - len(exact_header.encode("utf-8"))
    # Fill remaining bytes with 4-byte emoji + ASCII remainder to land on exact MAX_WORKSPACE_ARTIFACT_BYTES.
    exact_body = ("🚀" * (remaining // 4)) + ("a" * (remaining % 4))
    exact_md = exact_header + exact_body
    assert len(exact_md.encode("utf-8")) == ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES
    reg_r, reg_a = ws_seal._register_workspace_capture(run_dir, exact_req, exact_md, exact_receipt)
    assert reg_a["size"] == ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES
    assert ws_seal.load_verified_round_capture(
        run_dir, instance="root/develop", agent_run_id=exact_id, expected_round=1,
    ) == (reg_r, reg_a)

    over_id = "0" * 32
    over_req = ws_identity.CaptureRequest(
        round_num=1,
        instance="root/develop",
        agent_run_id=over_id,
        baseline_head=baseline_head,
        round_start_head=baseline_head,
        evidence_drop_dir=None,
    )
    over_receipt = {**base_receipt, "agent_run_id": over_id}
    over_header = ws_report._format_capture_header(over_req, over_receipt) + "\n"
    over_rem = ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES - len(over_header.encode("utf-8")) + 1
    over_md = over_header + ("🚀" * (over_rem // 4)) + ("b" * (over_rem % 4))
    assert len(over_md.encode("utf-8")) == ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES + 1
    with pytest.raises(ValueError, match="exceeds maximum byte limit"):
        ws_seal._register_workspace_capture(run_dir, over_req, over_md, over_receipt)
    assert not (ws_root / f"ws-{over_id}.md").exists()
    assert not (ws_root / f"ws-{over_id}.receipt.json").exists()


def test_portable_workspace_receipt_sizing_and_prewrite_guards(tmp_path: Path) -> None:
    """Pure receipt sizing, omission markers, reversible drop labels, and pre-write guards run on Linux and Windows."""
    run_dir = tmp_path / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    ws_root = run_dir / "artifacts" / "workspace"

    # P2 #2: List slicing past max_items appends an explicit omission marker; oversized ASCII diff stat marks truncation.
    status_lines = [f"?? file_{idx:03d}.py" for idx in range(65)]
    bounded_status = ws_report._bound_json_lines(
        status_lines,
        max_items=64,
        max_item_json_bytes=ws_report._MAX_RECEIPT_LINE_JSON_BYTES,
        max_total_json_bytes=ws_report._MAX_RECEIPT_LIST_JSON_BYTES,
    )
    assert len(bounded_status) == 65 and "1 more entries omitted" in bounded_status[-1]
    clipped_stat = ws_report._truncate_json_str("x" * 10_000, ws_report._MAX_RECEIPT_STAT_JSON_BYTES)
    assert "...[truncated]" in clipped_stat
    assert len(json.dumps(clipped_stat, ensure_ascii=False).encode()) <= 8192

    # P2 #1: Injective non-UTF-8 POSIX byte escaping produces distinct labels even against literal ASCII collisions.
    lbl_ff = ws_drops._sanitize_drop_rel("raw-\udcff.log")
    lbl_fe = ws_drops._sanitize_drop_rel("raw-\udcfe.log")
    lbl_q = ws_drops._sanitize_drop_rel("raw-?.log")
    lbl_raw_one = ws_drops._sanitize_drop_rel("\udcff")
    lbl_literal_collision = ws_drops._sanitize_drop_rel(lbl_raw_one)
    lbl_double_literal = ws_drops._sanitize_drop_rel(lbl_literal_collision)
    assert len({lbl_ff, lbl_fe, lbl_q, lbl_raw_one, lbl_literal_collision, lbl_double_literal}) == 6
    assert lbl_q == "raw-?.log"
    for lbl in (lbl_ff, lbl_fe, lbl_q, lbl_raw_one, lbl_literal_collision, lbl_double_literal):
        lbl.encode("utf-8", errors="strict")

    # P1 #2, P0 #1 & R2 P0 #1: _register_workspace_capture rejects mismatched identity, missing round_start_head,
    # missing git_status_ok, bool/int mismatch, and > 8 MiB without sealing files.
    req_b = ws_identity.CaptureRequest(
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
    mismatched_md = ws_report._format_capture_header(req_b, mismatched_receipt) + "\n"
    with pytest.raises(ValueError, match="identity or git_status_ok"):
        ws_seal._register_workspace_capture(run_dir, req_b, mismatched_md, mismatched_receipt)
    assert not (ws_root / f"ws-{'b' * 32}.md").exists()

    missing_start_head = {"round": 1, "instance": "root/develop", "agent_run_id": "b" * 32, "git_status_ok": True}
    with pytest.raises(ValueError, match="identity or git_status_ok"):
        ws_seal._register_workspace_capture(
            run_dir, req_b, ws_report._format_capture_header(req_b, missing_start_head) + "\n", missing_start_head,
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
        ws_seal._register_workspace_capture(
            run_dir, req_b, ws_report._format_capture_header(req_b, no_status_ok) + "\n", no_status_ok,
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
    false_md = ws_report._format_capture_header(req_b, false_receipt) + "\n"
    with pytest.raises(ValueError, match="receipt differs"):
        ws_seal._register_workspace_capture(run_dir, req_b, false_md, zero_receipt)
    assert not (ws_root / f"ws-{'b' * 32}.md").exists()

    header = ws_report._format_capture_header(req_b, false_receipt) + "\n"
    over_rem = ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES - len(header.encode("utf-8")) + 1
    over_md = header + ("🚀" * (over_rem // 4)) + ("x" * (over_rem % 4))
    with pytest.raises(ValueError, match="exceeds maximum byte limit"):
        ws_seal._register_workspace_capture(run_dir, req_b, over_md, false_receipt)
    assert not (ws_root / f"ws-{'b' * 32}.md").exists()


@pytest.fixture
def workspace_sidecar(tmp_path: Path):
    repo, run_dir = tmp_path / "repo", tmp_path / "run"
    head = init_git_repo(repo)
    assert ws_identity.git_head(repo) == head
    (run_dir / "artifacts").mkdir(parents=True)
    run_id = "d" * 32
    drop, drop_identity = ws_drops.create_round_evidence_dir(run_dir, 1, run_id)
    (drop / "empty.log").write_bytes(b"")
    for name, content in ((b"raw-\xff.log", b"a\n"), (b"raw-?.log", b"b\n")):
        (drop / os.fsdecode(name)).write_bytes(content)
    request = ws_identity.CaptureRequest(
        "root/develop", run_id, 1, head, head, drop,
        expected_identity=ws_identity.workspace_identity(repo), expected_drop_identity=drop_identity,
    )
    receipt, _ = ws_capture.capture_round_evidence(run_dir, repo, request)
    paths = [item["path"] for item in receipt["captured_evidence_files"]]
    assert len(paths) == len(set(paths)) == 3
    path = run_dir / "artifacts" / "workspace" / f"ws-{run_id}.receipt.json"
    return run_dir, run_id, path, json.loads(path.read_bytes())


def _write_sidecar(path, document):
    path.chmod(0o600)
    path.write_text(json.dumps(document), encoding="utf-8")
    path.chmod(0o400)


@_LINUX_WORKSPACE
@pytest.mark.parametrize(("field", "reason"), [
    ("included", "disagrees with the sealed artifact receipt"),
    ("round", "handle differs from its verified metadata"),
])
def test_workspace_sidecar_distinguishes_booleans_from_integers(workspace_sidecar, field, reason) -> None:
    run_dir, run_id, path, doc = workspace_sidecar
    if field == "included":
        files = doc["receipt"]["captured_evidence_files"]
        empty = next(item for item in files if item["path"] == "empty.log")
        assert empty["included"] is True
        empty["included"] = 1
    else:
        doc["artifact"]["handle"]["provenance"]["round"] = True
    _write_sidecar(path, doc)
    with pytest.raises(ValueError, match=reason):
        ws_seal.load_verified_round_capture(run_dir, instance="root/develop", agent_run_id=run_id, expected_round=1)


@_LINUX_WORKSPACE
@pytest.mark.parametrize(("remove_head", "reservation"), [
    (False, {"expected_start_head": None}),
    (True, {"expected_start_head": None}),
    (True, {}),
])
def test_workspace_sidecar_requires_explicit_matching_start_head(workspace_sidecar, remove_head, reservation) -> None:
    run_dir, run_id, path, doc = workspace_sidecar
    assert doc["receipt"]["round_start_head"] is not None
    if remove_head:
        del doc["receipt"]["round_start_head"]
    _write_sidecar(path, doc)
    with pytest.raises(ValueError, match="differs from its reserved attempt"):
        ws_seal.load_verified_round_capture(
            run_dir, instance="root/develop", agent_run_id=run_id, expected_round=1, **reservation,
        )


@_LINUX_WORKSPACE
def test_workspace_retry_preserves_explicit_unborn_start_head(workspace_project) -> None:
    _, repo, head = workspace_project
    assert ws_identity.git_head(repo) == head
    _, run = _admit_loop(workspace_project)
    leaf = run["leaves"][0]
    node = run["node_states"][leaf["path"]]
    node.update(last_round_start_head=None, last_run_id="u" * 32, last_input_digest="0" * 64)
    retry = _scheduler._build_workspace_retry_state(run, leaf, node)
    assert retry is not None
    assert retry["retry_context"]["previous_start_head"] is None
    assert retry["retry_context"]["current_head"] == head
    assert retry["retry_context"]["head_changed"] is True
    assert retry["retry_origin"]["last_round_start_head"] is None


@pytest.fixture
def report_without_start_head(tmp_path):
    from ergora.storage.assets import canonical_json_bytes

    root = tmp_path / "artifacts" / "workspace"
    root.mkdir(parents=True)
    run_id = "e" * 32
    receipt = {"round": 1, "instance": "root/develop", "agent_run_id": run_id, "git_status_ok": True}
    raw = "\n".join([
        f"# Bounded Workspace Diff and Evidence (Round 1, root/develop, attempt {run_id})",
        "", "## Workspace Receipt (Host-Captured)", "```json",
        json.dumps(receipt, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False),
        "```", "",
    ]).encode()
    report = root / f"ws-{run_id}.md"
    report.write_bytes(raw)
    report.chmod(0o400)
    provenance = {"instance": "root/develop", "run_id": run_id, "round": 1}
    handle = ws_seal.LocalReadOnlyArtifactStore().register(
        root, report.name, block_table_dir=root.parent / "blocks", media_type="text/markdown; charset=utf-8",
        format_hint="markdown", provenance=provenance, sealed_readonly=True,
    )
    artifact = {
        **provenance, "uri": f"workspace/{report.name}", "sha256": hashlib.sha256(raw).hexdigest(),
        "size": len(raw), "handle": handle,
    }
    receipt.update(artifact_uri=artifact["uri"], artifact_sha256=artifact["sha256"], artifact_size=len(raw))
    sidecar = root / f"ws-{run_id}.receipt.json"
    sidecar.write_bytes(canonical_json_bytes({"schema_version": 1, "receipt": receipt, "artifact": artifact}) + b"\n")
    sidecar.chmod(0o400)
    return artifact


@_LINUX_WORKSPACE
def test_unreserved_capture_rejects_sealed_report_without_start_head(tmp_path, report_without_start_head) -> None:
    with pytest.raises(ValueError, match="differs from its reserved attempt"):
        ws_seal.load_verified_round_capture(
            tmp_path, instance="root/develop", agent_run_id=report_without_start_head["run_id"], expected_round=1,
        )


@_LINUX_WORKSPACE
def test_workspace_artifact_rejects_derived_index(report_without_start_head) -> None:
    entry = report_without_start_head
    index = {
        "source_sha256": entry["sha256"], "indexer_id": "synthetic", "indexer_version": "1",
        "index_handle": dict(entry["handle"]),
    }
    handle = {**entry["handle"], "derived_index": index}
    with pytest.raises(ValueError, match="handle differs from its verified metadata"):
        workflow_definitions.validate_workspace_artifact_entry({**entry, "handle": handle})


def _workspace_publication(tmp_path: Path, run_id: str):
    head = init_git_repo(tmp_path / "repo")
    run_dir = tmp_path / "run"
    (run_dir / "artifacts" / "workspace").mkdir(parents=True)
    request = ws_identity.CaptureRequest("root/develop", run_id, 1, head, head, None)
    receipt = {
        "round": 1, "instance": "root/develop", "agent_run_id": run_id, "round_start_head": head, "git_status_ok": True,
    }
    return run_dir, request, ws_report._format_capture_header(request, receipt) + "\n", receipt


def _assert_publication_rolled_back(publication, error, reason):
    run_dir, request, _, _ = publication
    root = run_dir / "artifacts" / "workspace"
    with pytest.raises(error, match=reason):
        ws_seal._register_workspace_capture(*publication)
    assert not (root / f"ws-{request.agent_run_id}.md").exists()
    assert not (root / f"ws-{request.agent_run_id}.receipt.json").exists()


@_LINUX_WORKSPACE
def test_block_table_collision_rolls_back_workspace_report(tmp_path) -> None:
    publication = _workspace_publication(tmp_path, "c" * 32)
    run_dir, _, markdown, _ = publication
    blocks = run_dir / "artifacts" / "blocks"
    blocks.mkdir()
    (blocks / f"{hashlib.sha256(markdown.encode()).hexdigest()}.blocks").write_bytes(b"")
    _assert_publication_rolled_back(publication, ValueError, "wrong block count")


@_LINUX_WORKSPACE
def test_directory_fsync_failure_rolls_back_both_workspace_links(tmp_path, monkeypatch) -> None:
    publication = _workspace_publication(tmp_path, "5" * 32)

    def fail_sync(directory, **kwargs):
        nonlocal sync_calls
        sync_calls += 1
        if sync_calls == fail_at:
            raise OSError("simulated dir fsync failure")

    monkeypatch.setattr(ws_evidence, "fsync_directory", fail_sync)
    for fail_at in (1, 2):
        sync_calls = 0
        _assert_publication_rolled_back(publication, OSError, "simulated dir fsync failure")
        assert sync_calls == fail_at


@_LINUX_WORKSPACE
def test_exit_lstat_error_rolls_back_workspace_links(tmp_path, monkeypatch) -> None:
    publication = _workspace_publication(tmp_path, "f" * 32)
    run_dir, request, _, _ = publication
    root = run_dir / "artifacts" / "workspace"
    lstat = Path.lstat

    def fail_at_exit(path):
        if path == root and (root / f"ws-{request.agent_run_id}.receipt.json").exists():
            raise OSError(errno.EIO, "simulated exit lstat EIO")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", fail_at_exit)
    _assert_publication_rolled_back(publication, OSError, "simulated exit lstat EIO")


@_LINUX_WORKSPACE
def test_republication_preserves_original_files_if_workspace_directory_swapped(tmp_path) -> None:
    publication = _workspace_publication(tmp_path, "f" * 32)
    run_dir, request, _, _ = publication
    ws_seal._register_workspace_capture(*publication)
    root = run_dir / "artifacts" / "workspace"
    archived, replacement = root.with_name("archived"), root.with_name("replacement")
    replacement.mkdir(mode=0o700)
    names = (f"ws-{request.agent_run_id}.md", f"ws-{request.agent_run_id}.receipt.json")
    originals = {name: (root / name).read_bytes() for name in names}

    def swap_before_sidecar():
        if not archived.exists():
            root.rename(archived)
            replacement.rename(root)
        return False

    with pytest.raises(ValueError, match="Directory changed during publication"):
        ws_seal._register_workspace_capture(run_dir, replace(request, stop_requested=swap_before_sidecar), *publication[2:])
    for name, raw in originals.items():
        assert (archived / name).read_bytes() == raw
        assert not (root / name).exists()


@_LINUX_WORKSPACE
def test_registered_handle_digest_mismatch_rolls_back_workspace_links(tmp_path, monkeypatch) -> None:
    publication = _workspace_publication(tmp_path, "1" * 32)
    register = ws_seal.LocalReadOnlyArtifactStore.register

    def wrong_digest(self, *args, **kwargs):
        return {**register(self, *args, **kwargs), "sha256": "0" * 64}

    monkeypatch.setattr(ws_seal.LocalReadOnlyArtifactStore, "register", wrong_digest)
    _assert_publication_rolled_back(publication, ValueError, "handle differs from verified host capture")


@_LINUX_WORKSPACE
def test_workspace_publication_requires_directory_descriptors(tmp_path, monkeypatch) -> None:
    publication = _workspace_publication(tmp_path, "1" * 32)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd - {os.link})
    _assert_publication_rolled_back(publication, OSError, "dir_fd-capable publication")


@_LINUX_WORKSPACE
def test_long_inventory_paths_retain_distinct_bounded_hash_labels() -> None:
    long_dir = "/".join(["d" * 400, "e" * 400, "f" * 400])
    labels = [ws_report._truncate_inventory_path(f"{long_dir}/raw-bytes:{suffix}", 1024) for suffix in ("ff", "fe")]
    assert labels[0] != labels[1]
    for label in labels:
        assert "...#" in label
        assert len(json.dumps(label, ensure_ascii=False).encode()) <= 1024


@pytest.fixture
def admitted_timeouts(workspace_project):
    run_dir, run = _admit_loop(
        workspace_project, "training-optimization-loop",
        routing={"node_overrides": {"root/execute": {"leaf_timeout_seconds": 2400}}},
    )
    return run_dir, run, workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)


@_LINUX_WORKSPACE
@pytest.mark.parametrize("missing", [False, True], ids=["null", "absent"])
def test_executor_requires_original_timeout_table(admitted_timeouts, missing) -> None:
    _, run, manifest = admitted_timeouts
    if missing:
        del run["admission"]["resolved_timeouts"]
    else:
        run["admission"]["resolved_timeouts"] = None
    assert _agent_receipts.extended_wall_grant(run, run["leaves"][1]) is None
    with pytest.raises(ValueError, match="missing its frozen timeout policy"):
        _tickets._frozen_timeout_policy(run, "root/execute", manifest={"composition": manifest["composition"]})


@_LINUX_WORKSPACE
@pytest.mark.parametrize(("path", "change", "reason"), [
    ("root/execute", {"value": 3600}, "differs from declared timeout override"),
    ("root/execute", {"value": 4200, "source": "workflow_defaults['root'].leaf_timeout_seconds"},
     "differs from declared timeout override"),
    ("root/review", {"value": 4200, "source": "workflow_defaults['other/branch'].leaf_timeout_seconds"},
     "invalid workflow_defaults source"),
])
def test_timeout_grant_rejects_forged_values_and_sources(admitted_timeouts, path, change, reason) -> None:
    _, run, manifest = admitted_timeouts
    run["admission"]["resolved_timeouts"][path]["leaf_timeout_seconds"].update(change)
    leaf = next(item for item in run["leaves"] if item["path"] == path)
    assert _agent_receipts.extended_wall_grant(run, leaf) is None
    with pytest.raises(ValueError, match=reason):
        _tickets._frozen_timeout_policy(run, path, manifest={"composition": manifest["composition"]})


@_LINUX_WORKSPACE
def test_development_workflow_cannot_claim_optimization_timeout(workspace_project) -> None:
    run_dir, run = _admit_loop(workspace_project)
    composition = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)["composition"]
    run["config"]["budget"]["wall_seconds"] = 14400
    run["admission"]["resolved_timeouts"]["root/develop"]["leaf_timeout_seconds"] = {
        "value": 4200, "source": "workflow_defaults['root'].leaf_timeout_seconds",
    }
    with pytest.raises(ValueError, match="requires a frozen timeout policy"):
        _tickets._frozen_timeout_policy(run, "root/develop", manifest={"composition": composition})


@_LINUX_WORKSPACE
def test_admitted_review_timeout_survives_preset_update(admitted_timeouts, monkeypatch) -> None:
    run_dir, run, manifest = admitted_timeouts
    presets = json.loads(json.dumps(workflow_definitions.presets_by_id()))
    presets["training-optimization-loop"]["root"]["digest"] = "f" * 64
    monkeypatch.setattr(workflow_definitions, "presets_by_id", lambda: presets)
    policy = _tickets._frozen_timeout_policy(run, "root/review", run_dir=run_dir, manifest=manifest)
    assert policy["leaf_timeout_seconds"]["value"] == 4200


@_LINUX_WORKSPACE
def test_review_timeout_requires_admitted_policy_even_with_matching_preset(workspace_project) -> None:
    state, _, _ = workspace_project
    run_dir, run = _admit_loop(workspace_project, "training-optimization-loop")
    with state.transaction() as db:
        db.execute("UPDATE autopilot_runs SET timeout_policy=NULL WHERE run_id=?", (run_dir.name,))
    del run["admission"]["resolved_timeouts_sha256"]
    manifest = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)
    with pytest.raises(ValueError, match="requires a frozen timeout policy"):
        _tickets._frozen_timeout_policy(run, "root/review", run_dir=run_dir, manifest=manifest)


@_LINUX_WORKSPACE
def test_reviewer_retry_checks_admission_before_changing_failed_state(workspace_project) -> None:
    state, repo, _ = workspace_project
    review_attempts = 0
    target_rev = "root/review/structure-and-quality"

    def fail_review_once(attempt):
        nonlocal review_attempts
        path = attempt["leaf"]["path"]
        if path == "root/develop":
            commit_files(repo, "commit fix", {"fix.py": "X = 1\n"})
            return {"status": "succeeded", "result": {"summary": "Committed"}}
        if path == target_rev:
            review_attempts += 1
            if review_attempts == 1:
                return {"status": "failed", "error": "transient review crash"}
        return {
            "status": "succeeded",
            "result": {
                "summary": "Approved",
                "decision": "approve",
                "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
            },
        }

    failed = engine.start_run(
        state,
        raw_config={
            "project": "demo", "workflow": "dev-loop", "workspace_dir": str(repo),
            "goal": "Validate timeout policies and dependencies before retry", "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=fail_review_once),
    )
    assert failed["status"] == "failed"
    run_id = failed["run_id"]
    record_native_failure(state, failed, target_rev, "failed")
    for fault, reason in (
        ("timeout", "timeout policies differ from the original admission"),
        ("dependencies", "dependencies differ from its frozen graph"),
    ):
        run_dir, run = _store.load_run_state(state, run_id)
        if fault == "timeout":
            original = run["admission"]["resolved_timeouts"][target_rev].pop("inactivity_timeout_seconds")
        else:
            original = run["leaves"][1]["depends_on"]
            run["leaves"][1]["depends_on"] = []
        with _store.state_lock(run_dir):
            _store.save_run_state(run_dir, run)
        with pytest.raises(ValueError, match=reason):
            engine.retry_failed_run(state, run_id, leaf_runner=fail_review_once)
        _, after = _store.load_run_state(state, run_id)
        assert after["status"] == after["node_states"][target_rev]["status"] == "failed"
        assert review_attempts == 1
        if fault == "timeout":
            after["admission"]["resolved_timeouts"][target_rev]["inactivity_timeout_seconds"] = original
        else:
            after["leaves"][1]["depends_on"] = original
        with _store.state_lock(run_dir):
            _store.save_run_state(run_dir, after)
    assert engine.retry_failed_run(state, run_id, leaf_runner=fail_review_once)["status"] == "completed"
    assert review_attempts == 2


@_LINUX_WORKSPACE
@pytest.mark.parametrize(("workflow", "omitted", "leaf_count", "options", "decision_key", "reason"), [
    ("dev-loop", "root/develop", 3, {}, "decision", "frozen manifest selection"),
    ("training-optimization-loop", "root/execute", 2,
     {"with_workspace": False, "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1}},
     "verdict", "admitted leaf bindings|frozen (manifest|graph)"),
])
def test_frozen_graph_rejects_omitted_producer(
    workspace_project, workflow, omitted, leaf_count, options, decision_key, reason,
) -> None:
    state, _, _ = workspace_project
    run_dir, admitted = _admit_loop(workspace_project, workflow, **options)
    assert len(admitted["leaves"]) == leaf_count
    _, run = _store.load_run_state(state, admitted["run_id"])
    run["leaves"] = [
        {**leaf, "depends_on": [dep for dep in leaf["depends_on"] if dep != omitted]}
        for leaf in run["leaves"] if leaf["path"] != omitted
    ]
    assert len(run["leaves"]) == leaf_count - 1
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, run)
    with pytest.raises(ValueError, match=reason):
        _admission.bind_frozen_review_requirements(run_dir, run, complete=True)
    manifest = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True, include_inventory=True)
    with pytest.raises(ValueError, match="leaves differ from its frozen graph"):
        _scheduler._verify_frozen_leaf_dependencies(manifest, run, complete=True)
    with pytest.raises(ValueError, match=reason):
        engine.advance_run(
            state, admitted["run_id"],
            leaf_runner=lambda _: {"status": "succeeded", "result": {"summary": "ok", decision_key: "approve"}},
        )


def test_training_optimization_fork_runs_blind_propose_then_pauses_without_workspace_dir(tmp_path: Path) -> None:
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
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
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    incumbent_head = init_git_repo(repo)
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
            alt_head = commit_files(ws, "calibrated fork alternative", {"model.py": "VALUE = 42\n"})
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
                "result": measure_request(alt_head),
            }
        assert path == "root/review"
        assert "Host-Verified Workspace Receipt" in req["task_text"]
        assert "Submission inventory: workspace/evidence-" in req["task_text"]
        assert "prelaunch_r" not in req["task_text"] and "min_post_warmup_samples" not in req["task_text"]
        if round_num == 1:
            return {
                "status": "succeeded",
                "summary": "Round 1 inconclusive preserved incumbent cleanly; retry with 300s wall cap.",
                "verdict": "request-changes",
                "result": trial_review("diagnostic_only", delta="Re-run with 300s wall cap for 10 post-warmup samples."),
            }
        assert "calibrated fork alternative" not in req["task_text"]
        return {
            "status": "succeeded",
            "summary": "Matched-payload calibration, parity, and immutable git refs verified.",
            "verdict": "approve",
            "result": trial_review(prompt=req["task_text"]),
        }

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-fork",
            "goal": "Reduce steady-state step time under 80 GiB",
            "workspace_dir": str(repo),
            "acceptance_command": measurement_check(monkeypatch),
            "measurement_contract": measurement_contract(),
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


def test_evidence_capture_prioritizes_small_receipts_over_multimb_traces(
    tmp_path: Path,
) -> None:
    """Two-phase bounded discovery prioritizes small verification logs over multi-MB traces."""
    # The bounded head/tail pages alone exceed the artifact budget.
    repo1, run_dir1 = tmp_path / "repo1", tmp_path / "run1"
    head1 = init_git_repo(repo1)
    run_dir1.mkdir()
    run_id1 = "1" * 32
    drop1, drop_ident1 = ws_drops.create_round_evidence_dir(run_dir1, 1, run_id1)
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

    receipt1, artifact1 = ws_capture.capture_round_evidence(
        run_dir1,
        repo1,
        ws_identity.CaptureRequest(
            round_num=1,
            instance="root/execute",
            agent_run_id=run_id1,
            baseline_head=head1,
            round_start_head=head1,
            evidence_drop_dir=drop1,
            expected_identity=ws_identity.workspace_identity(repo1),
            expected_drop_identity=drop_ident1,
        ),
    )
    assert ws_seal.load_verified_round_capture(
        run_dir1, instance="root/execute", agent_run_id=run_id1, expected_round=1,
    ) == (receipt1, artifact1)
    assert artifact1["size"] <= ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES
    assert receipt1["evidence_omitted_by_budget"] > 0
    captured_by_path1 = {item["path"]: item for item in receipt1["captured_evidence_files"]}
    for name in small_receipts:
        assert name in captured_by_path1
        assert captured_by_path1[name]["included"] is True
        assert captured_by_path1[name]["truncated"] is False
    md1 = (run_dir1 / "artifacts" / artifact1["uri"]).read_text(encoding="utf-8")
    private = json.loads((run_dir1 / f"artifacts/workspace/evidence-{run_id1}.json").read_bytes())
    for name, body in small_receipts.items():
        assert name not in md1 and body.strip() not in md1
        assert (run_dir1 / "artifacts/workspace" / private[name]["locator"]).read_text() == body


def test_evidence_capture_balances_equal_tier_subdirectories(tmp_path):
    # Case 2: 60 top-level scratch files + A/ and C/ subdirectories (80 total > 64) -> both subdirs represented fairly.
    repo2, run_dir2 = tmp_path / "repo2", tmp_path / "run2"
    head2 = init_git_repo(repo2)
    run_dir2.mkdir()
    run_id2 = "2" * 32
    drop2, drop_ident2 = ws_drops.create_round_evidence_dir(run_dir2, 1, run_id2)
    for idx in range(60):
        (drop2 / f"probe_{idx:02d}.log").write_text(f"top-level probe {idx}\n", encoding="utf-8")
    for sub in ("A", "C"):
        (drop2 / sub).mkdir()
        for idx in range(10):
            (drop2 / sub / f"step_{idx:02d}.log").write_text(f"{sub}-log-{idx}\n", encoding="utf-8")

    receipt2, artifact2 = ws_capture.capture_round_evidence(
        run_dir2,
        repo2,
        ws_identity.CaptureRequest(
            round_num=1,
            instance="root/execute",
            agent_run_id=run_id2,
            baseline_head=head2,
            round_start_head=head2,
            evidence_drop_dir=drop2,
            expected_identity=ws_identity.workspace_identity(repo2),
            expected_drop_identity=drop_ident2,
        ),
    )
    assert ws_seal.load_verified_round_capture(
        run_dir2, instance="root/execute", agent_run_id=run_id2, expected_round=1,
    ) == (receipt2, artifact2)
    grants = _grants.verify_workspace_artifact_grants(run_dir2, [artifact2], receipts={})
    index_path = f"workspace/evidence-{run_id2}/INDEX.md"
    assert grants[index_path]["handle"]["size_bytes"] <= 8192
    index = (run_dir2 / "artifacts" / index_path).read_text()
    assert len(index.splitlines()) == 3 + ws_drops.MAX_EVIDENCE_FILES and "step_" not in index
    assert "required_read" not in grants[index_path]["handle"]["provenance"]
    assert len(grants) == 2 + ws_drops.MAX_EVIDENCE_FILES and mcp_resources.remaining_external_slots(grants) == 31
    paths2 = {item["path"] for item in receipt2["captured_evidence_files"]}
    assert len(paths2) == ws_drops.MAX_EVIDENCE_FILES == 64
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
        folder, identity = ws_drops.create_round_evidence_dir(run_dir2, 1, rid)
        for idx in range(helpers):
            (folder / f"00_helper_{idx:02}.sh").write_text("echo helper")
        for idx in range(70):
            (folder / f"probe_{idx:02}.log").write_text("probe")
        for sub in ("A", "C", "z_results"):
            (folder / sub).mkdir()
            (folder / sub / "step.log").write_text("step")
        for name in names:
            (folder / "z_results" / name).write_text(f"verified {name}")
        capture = ws_capture.capture_round_evidence(
            run_dir2, repo2, ws_identity.CaptureRequest(
                round_num=1, instance="root/execute", agent_run_id=rid,
                baseline_head=head2, round_start_head=head2, evidence_drop_dir=folder,
                expected_drop_identity=identity,
            ),
        )
        assert ws_seal.load_verified_round_capture(
            run_dir2, instance="root/execute", agent_run_id=rid, expected_round=1,
        ) == capture
        inventory = {item["path"] for item in capture[0]["captured_evidence_files"] if item["included"]}
        assert {"A/step.log", "C/step.log", "z_results/step.log"} <= inventory
        assert all(f"z_results/{name}" in inventory for name in names)
        assert len(inventory) == 64 and capture[0]["evidence_omitted_by_count"] > 0


def test_evidence_capture_exact_selection_and_metadata_limits(tmp_path):
    repo1 = tmp_path / "repo"
    head1 = init_git_repo(repo1)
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
        ddir, dident = ws_drops.create_round_evidence_dir(rdir, 1, rid)
        groups = 17 if total_files >= 2048 else (3 if total_files > 128 else 0)
        folders = [ddir / str(idx) for idx in range(groups)]
        for folder in folders:
            folder.mkdir()
        for idx in range(total_files - groups):
            parent = folders[idx % groups] if groups else ddir
            (parent / f"f_{idx:04d}.log").write_text(f"val={idx}\n", encoding="utf-8")
        rec, art = ws_capture.capture_round_evidence(
            rdir,
            repo1,
            ws_identity.CaptureRequest(
                round_num=1,
                instance="root/execute",
                agent_run_id=rid,
                baseline_head=head1,
                round_start_head=head1,
                evidence_drop_dir=ddir,
                expected_identity=ws_identity.workspace_identity(repo1),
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


def _on_drop_scan(patch, drop, *, before=None, after=None):
    """Inject a filesystem race at the real directory scan, with either a path or pinned fd."""
    scan = os.scandir

    @contextmanager
    def scan_drop(directory):
        target = os.path.samestat(os.fstat(directory), drop.stat()) if isinstance(directory, int) else Path(directory) == drop
        if target and before:
            before()
        with scan(directory) as entries:
            yield entries
        if target and after:
            after()

    patch.setattr(os, "scandir", scan_drop)


def test_evidence_capture_rejects_links_fifos_replacement_race_stop_and_sidecar_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Collector skips symlinks/FIFOs, rejects hardlinks and replacement races, honors STOP, and bounds 64-file sidecars."""
    repo, run_dir = tmp_path / "repo", tmp_path / "run"
    head = init_git_repo(repo)
    run_dir.mkdir()
    run_id = "3" * 32
    drop, drop_ident = ws_drops.create_round_evidence_dir(run_dir, 1, run_id)

    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("FORBIDDEN_OUTSIDE_SECRET\n", encoding="utf-8")
    (drop / "good_receipt.log").write_text("VERIFIED_OK\n", encoding="utf-8")
    (drop / "raced_receipt.log").write_text("ORIGINAL_CONTENT\n", encoding="utf-8")
    if os.name == "posix":
        os.symlink(outside_secret, drop / "sym.log")
        os.link(outside_secret, drop / "hardlink.log")
        os.mkfifo(drop / "pipe.fifo")

    # Simulate replacement race between Phase 1 discovery and Phase 2 reopen.
    def replace_receipt():
        raced = drop / "raced_receipt.log"
        if raced.exists():
            replacement = tmp_path / "replacement"
            replacement.write_text("REPLACED_CONTENT\n", encoding="utf-8")
            with raced.open("rb") if os.name == "posix" else nullcontext():
                replacement.replace(raced)

    with monkeypatch.context() as patch:
        _on_drop_scan(patch, drop, after=replace_receipt)
        receipt, artifact = ws_capture.capture_round_evidence(
            run_dir,
            repo,
            ws_identity.CaptureRequest(
                round_num=1,
                instance="root/execute",
                agent_run_id=run_id,
                baseline_head=head,
                round_start_head=head,
                evidence_drop_dir=drop,
                expected_identity=ws_identity.workspace_identity(repo),
                expected_drop_identity=drop_ident,
            ),
        )
    md = (run_dir / "artifacts" / artifact["uri"]).read_text(encoding="utf-8")
    assert "VERIFIED_OK" not in md and "good_receipt.log" not in md
    assert "FORBIDDEN_OUTSIDE_SECRET" not in md
    assert "REPLACED_CONTENT" not in md
    root = run_dir / "artifacts/workspace"
    manifest = json.loads((root / f"evidence-{run_id}.json").read_bytes())
    assert set(manifest) == {"INDEX.md", "good_receipt.log"}
    assert (root / manifest["good_receipt.log"]["locator"]).read_bytes() == b"VERIFIED_OK\n"
    expected_failures = 2 if os.name == "posix" else 1  # hardlink + replacement race
    assert receipt["evidence_read_failures"] == expected_failures

    # Interrupt within the public capture path and reuse the same reservation.
    retry_id = "5" * 32
    retry_drop, retry_identity = ws_drops.create_round_evidence_dir(run_dir, 1, retry_id)
    (retry_drop / "receipt.log").write_text("retained")
    for phase in ("discovery", "read"):
        stopped = []

        def interrupt(signal=stopped):
            signal.append(True)

        request = ws_identity.CaptureRequest(
            round_num=1, instance="root/execute", agent_run_id=retry_id,
            baseline_head=head, round_start_head=head, evidence_drop_dir=retry_drop,
            expected_drop_identity=retry_identity, stop_requested=lambda signal=stopped: bool(signal),
        )
        with monkeypatch.context() as patch:
            if phase == "discovery":
                _on_drop_scan(patch, retry_drop, before=interrupt)
            else:
                _on_drop_scan(patch, retry_drop, after=interrupt)
            with pytest.raises(ws_identity.CaptureStoppedError):
                ws_capture.capture_round_evidence(run_dir, repo, request)
        assert not list((run_dir / "artifacts").rglob(f"*{retry_id}*"))
    stopped.clear()
    recovered, _ = ws_capture.capture_round_evidence(run_dir, repo, request)
    assert recovered["captured_evidence_files"][0]["included"]

    # 64 long escaped filenames + large git metadata remain within sidecar (256 KiB) and artifact (8 MiB) limits.
    run_dir_big = tmp_path / "run-big"
    run_dir_big.mkdir()
    run_id_big = "4" * 32
    drop_big, drop_ident_big = ws_drops.create_round_evidence_dir(run_dir_big, 1, run_id_big)
    nested = drop_big / ("d" * 40) / ("e" * 40)
    nested.mkdir(parents=True)
    for idx in range(64):
        (nested / (f"receipt_{idx:02d}_" + "q" * 80 + ".log")).write_text(f"ok-{idx}\n", encoding="utf-8")
    rec_big, art_big = ws_capture.capture_round_evidence(
        run_dir_big,
        repo,
        ws_identity.CaptureRequest(
            round_num=1,
            instance="root/execute",
            agent_run_id=run_id_big,
            baseline_head=head,
            round_start_head=head,
            evidence_drop_dir=drop_big,
            expected_identity=ws_identity.workspace_identity(repo),
            expected_drop_identity=drop_ident_big,
        ),
    )
    assert art_big["size"] <= ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES
    sidecar_size = (run_dir_big / "artifacts" / "workspace" / f"ws-{run_id_big}.receipt.json").stat().st_size
    assert sidecar_size <= ws_report._MAX_RECEIPT_SIDECAR_BYTES
    assert ws_seal.load_verified_round_capture(
        run_dir_big, instance="root/execute", agent_run_id=run_id_big, expected_round=1,
    ) == (rec_big, art_big)


def test_trial_review_validation_limits_and_malformed_feedback_errors() -> None:
    """validate_trial_review_document accepts 521/2,048-char summaries and rejects 2,049-char, malformed, or mismatched reviews."""
    base_sha = "a" * 40
    cand_sha = "b" * 40

    def _doc(payload_text: str, decision: str = "request-changes") -> dict[str, Any]:
        return {"summary": "Reviewed", "decision": decision, "artifacts": {"response": payload_text}}

    def validate(text):
        return _agent_receipts.validate_trial_review_document(
            _doc(text), expected_candidate=cand_sha, expected_comparator=base_sha,
        )

    trial = {"candidate_disposition": "advance_incumbent", "measurement_ref": "a" * 64,
             "measured_delta_summary": "", "falsified_constraints": []}
    for size in (521, 2048):
        validated = validate(json.dumps({**trial, "measured_delta_summary": "测" * size}))
        assert len(validated["measured_delta_summary"]) == size
        assert validated["measured_candidate"] == cand_sha and validated["comparator_commit"] == base_sha
    error = _agent_receipts.InvalidTrialFeedbackError
    for key in trial:
        with pytest.raises(error):
            validate(json.dumps({k: v for k, v in trial.items() if k != key}))
    for key in ("measured_candidate", "comparator_commit", "measurement", "evidence_incomplete"):
        with pytest.raises(error) as exc:
            validate(json.dumps({**trial, key: "c" * 40}))
        assert exc.value.reason == "invalid_fields"
    for ref in [None, "", 17, "bad", "e"*63]:
        with pytest.raises(error, match="measurement_ref"):
            validate(json.dumps({**trial, "measurement_ref": ref}))
    for size in (2048, 2049):
        item = "é" * 1023 + "x" * (size - 2048)
        text = json.dumps({**trial, "falsified_constraints": [item]}, ensure_ascii=False)
        if size == 2048:
            assert validate(text)["falsified_constraints"] == [item]
        else:
            with pytest.raises(error, match="entry exceeds"):
                validate(text)
    full = json.dumps(trial).ljust(32768)
    assert validate(full) == {**trial, "measured_candidate": cand_sha, "comparator_commit": base_sha}
    with pytest.raises(error, match="32768"):
        validate(full + " ")
    with pytest.raises(error) as over:
        validate(json.dumps({**trial, "measured_delta_summary": "测" * 2049}))
    assert over.value.diagnostic() == {
        "field": "measured_delta_summary", "reason": "exceeds_max_chars", "limit": 2048, "actual": 2049,
    }
    with pytest.raises(error) as bad_json:
        validate("Malformed JSON")
    assert bad_json.value.reason == "invalid_json"
    with pytest.raises(error) as diag:
        validate(json.dumps({**trial, "candidate_disposition": "diagnostic_only"}))
    assert diag.value.reason == "diagnostic_only_requires_unchanged_commit"


def _assert_invalid_trial_attempt(state, rev_attempt_id):
    # Native attempt recorded terminal failed with preserved provider result and stage_timing.
    observed_rev = run_inspection.inspect_run(State(state.root), "opt-demo", rev_attempt_id)
    assert observed_rev["run"]["status"] == "failed"
    assert observed_rev["run"]["failure_kind"] == _agent_receipts.INVALID_TRIAL_FEEDBACK
    assert observed_rev["run"]["host_validation"]["provider_status"] == "succeeded"
    assert observed_rev["result"]["available"] is True
    assert observed_rev["stage_timing"]["status"] == "succeeded"


@pytest.mark.skipif(sys.platform != "linux" or importlib.util.find_spec("mcp") is None, reason="Requires Linux Task MCP")
@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("crash", [
    "before_event", "after_event", "after_commit",
])
def test_invalid_trial_feedback_prevents_silent_rollback_recovers_after_crash_and_retries_review_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: str,
) -> None:
    """Oversized review feedback fails pre-persistence without silent rollback, survives crash recovery, and retries review only."""
    from ergora.autopilot.coordination import observer_input
    from ergora.autopilot.state import _events

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    incumbent_head = init_git_repo(repo)
    projects.create(state, "opt-demo", repo)
    call_counts = {"execute": 0, "review": 0}
    candidate_box: dict[str, str] = {}

    def stub_agy_cmd(self, request):
        read_ws = False
        if request.role == "implementer":
            call_counts["execute"] += 1
            head = commit_files(repo, "candidate change", {"model.py": "VALUE = 2\n"})
            reply = {"summary": "Executed", **measure_request(head)}
        else:
            call_counts["review"] += 1
            cand = candidate_box.get("head") or ws_identity.git_head(repo)
            assert cand is not None
            candidate_box["head"] = cand
            read_ws = call_counts["review"] > 1
            reply = {
                "summary": "Reviewed", "decision": "approve" if read_ws else "request-changes",
                **trial_review(prompt=request.prompt, delta="测" * (2048 if read_ws else 2049)),
            }
        return workspace_reply(request, reply, read=False, list_workspace=read_ws, usage=_OPT_USAGE)

    monkeypatch.setattr(AntigravityBackend, "command", stub_agy_cmd)
    admitted = engine.start_run(
        state,
        raw_config={
            "project": "opt-demo",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo),
            "goal": "Verify typed invalid_trial_feedback and review-only retry",
            "acceptance_command": measurement_check(monkeypatch),
            "measurement_contract": measurement_contract(),
            "auto_accept": True,
            "budget": {"max_rounds": 1, "max_retries": 0},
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
    insert = _events.insert

    def interrupted_event(db, run_id, name, details, **kwargs):
        if name == "leaf_failed" and crash != "after_commit":
            if crash == "after_event":
                insert(db, run_id, name, details, **kwargs)
            raise RuntimeError("Interrupted review")
        return insert(db, run_id, name, details, **kwargs)

    def interrupted_commit(ctx, run, ticket, outcome, elapsed, **kwargs):
        if ticket.leaf["path"] == "root/review":
            charge_before.append(run["execution_elapsed_seconds"])
            commit_leaf(ctx, run, ticket, outcome, 4.375, **kwargs)
            raise RuntimeError("Interrupted review")
        return commit_leaf(ctx, run, ticket, outcome, elapsed, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(_events, "insert", interrupted_event)
        patch.setattr(_scheduler, "commit_single_leaf_in_batch_locked", interrupted_commit)
        with pytest.raises(RuntimeError, match="Interrupted review"):
            engine.advance_run(State(state.root), admitted["run_id"])
    directory, interrupted = _store.load_run_state(state, admitted["run_id"])
    committed = crash == "after_commit"
    assert (interrupted["node_states"]["root/review"]["status"] == "failed") == committed
    assert sum(e["event"] == "leaf_failed" for e in _events._iter_events(directory)) == int(committed)
    failed = engine.advance_run(State(state.root), admitted["run_id"])
    assert failed["node_states"]["root/execute"]["status"] == "completed", failed.get("stop_reason")
    assert failed["status"] == "failed"
    assert failed["round"] == 1
    assert failed.get("settlement") is None
    assert failed["working_incumbent_head"] == incumbent_head
    candidate_head = ws_identity.git_head(repo)
    assert candidate_head is not None and candidate_head != incumbent_head  # zero silent rollback!
    rev_state = failed["node_states"]["root/review"]
    assert rev_state["status"] == "failed"
    assert rev_state["failure_kind"] == _agent_receipts.INVALID_TRIAL_FEEDBACK

    rev_attempt_id = rev_state["last_run_id"]
    _assert_invalid_trial_attempt(state, rev_attempt_id)

    # Observer input verifies the host-validation failure without falsifying provider telemetry.
    run_dir = state.root / "autopilot" / "runs" / admitted["run_id"]
    snapshot_digest = workflow_definitions.inspect_manifest(run_dir / "manifest")["manifest"]["root"]["digest"]
    lessons = observer_input.lesson_evidence(State(state.root), "opt-demo", admitted["run_id"], snapshot_digest)
    assert lessons["verified"] is True, lessons
    assert lessons["terminal_status"] == "failed"
    assert lessons["signals"][0]["signature"] == f"host_validation/{_agent_receipts.INVALID_TRIAL_FEEDBACK}"

    assert not _store.active_in_flight_list(failed)
    assert "pending_window_seconds" not in failed
    assert failed["execution_elapsed_seconds"] > charge_before[0]
    failed_events = [
        ev["details"] for ev in _events._iter_events(run_dir)
        if ev["event"] == "leaf_failed" and ev["details"].get("agent_run_id") == rev_attempt_id
    ]
    assert len(failed_events) == 1
    assert failed_events[0]["elapsed_seconds"] == rev_state["elapsed_seconds"]
    if not committed:
        assert failed_events[0]["reconciled"] is True
    else:
        assert rev_state["elapsed_seconds"] == 4.375
        assert failed["execution_elapsed_seconds"] >= charge_before[0] + 4.375 - 0.0001

    # Review-only retry retains completed execute/capture/candidate HEAD and advances incumbent on valid 2,048-char summary.
    completed = engine.retry_failed_run(State(state.root), admitted["run_id"])
    assert completed["status"] == "completed", completed.get("stop_reason")
    assert completed["execution_elapsed_seconds"] > failed["execution_elapsed_seconds"]
    assert call_counts == {"execute": 1, "review": 2}
    assert completed["working_incumbent_head"] == candidate_head
    assert completed["settlement"]["candidate_disposition"] == "advance_incumbent"
    assert len(completed["settlement"]["measured_delta_summary"]) == 2048


@pytest.mark.parametrize("requested", ["advance_incumbent", "discard_to_incumbent"])
def test_trial_missing_view_preserves_candidate_for_reconciliation(
    tmp_path: Path, requested: str,
) -> None:
    """A missing snapshot is a host capture failure and must preserve the live candidate."""
    from ergora.autopilot.state import _events

    # End-to-end host override when workspace_repo_view is unavailable during capture.
    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    incumbent = init_git_repo(repo)
    projects.create(state, "opt-demo", repo)
    cand_box: dict[str, str] = {}

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        path = req["leaf"]["path"]
        if path == "root/plan":
            return {"status": "succeeded", "summary": "plan", "result": {"artifacts": {"response": "try opt"}}}
        if path == "root/execute":
            commit_files(repo, "candidate", {"model.py": "VALUE = 9\n"})
            cand_box["head"] = ws_identity.git_head(repo) or ""
            cache = _store.run_dir(state, req["run_id"]) / "artifacts/workspace-repo"
            cache.mkdir(parents=True, exist_ok=True)
            (cache / f"{cand_box['head']}.json").write_bytes(b"{}")
            return {"status": "succeeded", "summary": "executed", "result": {"artifacts": {"response": "done"}}}
        return {
            "status": "succeeded",
            "summary": "reviewed",
            "verdict": "request-changes",
            "result": {
                "decision": "request-changes",
                "artifacts": {
                    "response": json.dumps({
                        "candidate_disposition": requested,
                        "measurement_ref": "e" * 64 if requested == "advance_incumbent" else None,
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
            "goal": "Preserve unreviewable candidate",
            "auto_accept": True,
            "budget": {"max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "needs_reconciliation" and "missing_workspace_repo_view" in run["stop_reason"]
    assert not run.get("settlement") and run["working_incumbent_head"] == incumbent
    assert ws_identity.git_head(repo) == cand_box["head"] != incumbent
    events = _events._iter_events(_store.run_dir(state, run["run_id"]))
    assert not any(ev["event"] == "trial_disposition_downgraded" for ev in events)
    assert not subprocess.check_output(["git", "for-each-ref", "refs/ergora/abandoned/"], cwd=repo)


def test_workspace_admission_rejects_dirty_tree_and_untracked_symlink_before_dispatch(
    tmp_path: Path,
) -> None:
    """Dirty tracked files, untracked files, and untracked symlinks fail fast at admission with zero leaves dispatched."""
    for kind in ("tracked", "untracked", "symlink"):
        state = State(tmp_path / f"home-{kind}")
        repo = tmp_path / f"repo-{kind}"
        init_git_repo(repo)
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
    result = ws_drops._collect_drop_files(tmp_path, byte_budget=131072)
    assert sum(len(item.raw) for item in result.files) == 131072
    assert all(item.raw == byte * 16384 and not item.clipped for item in result.files)
    assert result.omitted_by_budget > 0 and result.omitted_by_count == 0


@pytest.mark.parametrize("fallback", [True, False])
def test_capture_rechecks_file_size_and_discovery_errors(tmp_path, monkeypatch, fallback):
    target = tmp_path / "result.txt"
    target.write_bytes(b"before")
    if fallback:
        monkeypatch.setattr(ws_drops, "pinned_directory", lambda path: nullcontext(None))
    with monkeypatch.context() as patch:
        _on_drop_scan(patch, tmp_path, after=lambda: target.write_bytes(b"after"))
        result = ws_drops._collect_drop_files(tmp_path)
    assert result.read_failures == 1 and not result.files

    read = ws_drops._read_bounded_stream

    def unstable(*args, **kwargs):
        value = read(*args, **kwargs)
        target.write_bytes(b"modified")
        return value

    if os.name == "posix":
        with monkeypatch.context() as patch:
            patch.setattr(ws_drops, "_read_bounded_stream", unstable)
            result = ws_drops._collect_drop_files(tmp_path)
        assert result.read_failures == 1 and not result.files

    def unavailable(*args):
        raise OSError("Directory unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", unavailable)
        result = ws_drops._collect_drop_files(tmp_path)
    assert result.discovery_incomplete and result.read_failures


def test_rank_dump_sampling_keeps_sibling_receipts_and_is_deterministic(tmp_path, monkeypatch):
    repo, directory = tmp_path / "repo", tmp_path / "run"
    head = init_git_repo(repo)
    directory.mkdir()
    attempt = "7" * 32
    drop, identity = ws_drops.create_round_evidence_dir(directory, 1, attempt)
    ranks = drop / "raw_ranks"
    ranks.mkdir()
    for idx in reversed(range(300)):
        (ranks / f"{idx:04}.log").write_text(str(idx))
    for folder in ("summary", "parity"):
        (drop / folder).mkdir()
        (drop / folder / "receipt.log").write_text(f"{folder} passed")
    receipt, artifact = ws_capture.capture_round_evidence(
        directory, repo, ws_identity.CaptureRequest(
            round_num=1, instance="root/execute", agent_run_id=attempt, baseline_head=head,
            round_start_head=head, evidence_drop_dir=drop, expected_drop_identity=identity,
        ),
    )
    assert receipt["evidence_entries_examined"] == 3 + 128 + 2
    assert receipt["evidence_discovery_incomplete"] and receipt["evidence_oversized_dirs"] == 1
    assert receipt["evidence_omitted_files"] is None and not receipt["evidence_walk_exhausted"]
    captured = {f["path"] for f in receipt["captured_evidence_files"] if f["included"]}
    assert captured == {"summary/receipt.log", "parity/receipt.log", *(f"raw_ranks/{i:04}.log" for i in range(62))}
    assert ws_seal.load_verified_round_capture(
        directory, instance="root/execute", agent_run_id=attempt, expected_round=1,
    ) == (receipt, artifact)
    monkeypatch.setattr(ws_drops, "_MAX_WALK_ENTRIES", 52)
    limited = ws_drops._collect_drop_files(drop)
    assert limited.walk_exhausted and limited.visited == 52 and limited.oversized_dirs == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace capture requires Linux")
def test_evidence_directory_keeps_large_table_queryable_and_bound(tmp_path):
    import hashlib

    repo, directory = tmp_path / "repo", tmp_path / "run"
    head = init_git_repo(repo)
    directory.mkdir()
    attempt = "9" * 32
    drop, identity = ws_drops.create_round_evidence_dir(directory, 1, attempt)
    (drop / "trial").mkdir()
    raw = b"rank\tstep\n" + b"1\t100\n" * 45000 + b"2\t999\n"
    (drop / "trial/steps.tsv").write_bytes(raw)
    (drop / "empty.log").touch()
    (drop / "partial.bin").write_bytes(b"\xff\0")
    (drop / "receipt.log").write_text("small receipt")
    request = ws_identity.CaptureRequest("root/execute", attempt, 1, head, head, drop, expected_drop_identity=identity)
    receipt, artifact = ws_capture.capture_round_evidence(directory, repo, request)
    prefix = f"workspace/evidence-{attempt}/"
    manifest = json.loads((directory / f"artifacts/workspace/evidence-{attempt}.json").read_bytes())
    uri = "workspace/" + manifest["trial/steps.tsv"]["locator"]
    opaque = uri.removeprefix(prefix)
    index = (directory / "artifacts" / prefix / "INDEX.md").read_bytes()
    assert len(index) <= 4096 and opaque.encode() in index and hashlib.sha256(raw).hexdigest().encode() not in index
    markdown = (directory / "artifacts" / artifact["uri"]).read_bytes()
    assert len(markdown) < 32768 and b"small receipt" not in markdown and b"trial/steps.tsv" not in markdown
    assert b"2\t999" not in markdown and b"INDEX.md" in markdown
    grants = _grants.verify_workspace_artifact_grants(directory, [artifact], receipts={})
    assert {artifact["uri"], prefix + "INDEX.md", uri} <= grants.keys()
    assert grants[uri]["handle"]["provenance"]["untrusted_writer_submission"]
    assert all("required_read" not in entry["handle"]["provenance"] for entry in grants.values())
    assert (directory / "artifacts/workspace" / manifest["partial.bin"]["locator"]).read_bytes() == b"\xff\0"
    scope = {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "a" * 32, "input_digest": "b" * 64,
             "instance": "root/review", "tools": ["list", "query", "read"], "files": {}, "external_artifacts": grants}
    with mcp_view.ResourceView(scope) as view:
        assert view.read(uri, start_line=45002)["content"] == "2\t999\n"
        result = view.query(uri, "structured_filter", {"mode": "regex", "pattern": "999"})
        assert result["result"]["matches"] == ["2\t999"]
        assert result["untrusted_writer_submission"] is True and result["provenance"] == "writer_submission"
    assert receipt["captured_evidence_files"] and not receipt["truncated_evidence_files"]
    target = directory / "artifacts" / uri
    assert target.read_bytes() == raw and not target.stat().st_mode & 0o222
    target.chmod(0o600)
    target.write_bytes(raw.replace(b"999", b"000"))
    target.chmod(0o400)
    with pytest.raises(ValueError, match="Artifact content or block hashes changed"):
        ws_seal.load_verified_round_capture(directory, instance="root/execute", agent_run_id=attempt)


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace capture requires Linux")
def test_workspace_report_avoids_duplicating_multi_kb_tier0_files_into_ws_markdown(tmp_path):
    repo, directory = tmp_path / "repo", tmp_path / "run"
    head = init_git_repo(repo)
    directory.mkdir()
    attempt = "8" * 32
    drop, identity = ws_drops.create_round_evidence_dir(directory, 1, attempt)
    # No tier or size allows a writer-controlled preview in the host report.
    first_body = "FIRST_INLINE_MARKER\n" + ("a" * 24 + "\n") * 100
    second_body = "SECOND_OMITTED_MARKER\n" + ("b" * 24 + "\n") * 100
    large_body = "log line\n" * 700
    (drop / "parity_a.json").write_text(first_body, encoding="utf-8")
    (drop / "receipt_b.json").write_text(second_body, encoding="utf-8")
    (drop / "logs_summary.md").write_text(large_body, encoding="utf-8")
    request = ws_identity.CaptureRequest("root/execute", attempt, 1, head, head, drop, expected_drop_identity=identity)
    receipt, artifact = ws_capture.capture_round_evidence(directory, repo, request)
    markdown = (directory / "artifacts" / artifact["uri"]).read_bytes()
    assert b"parity_a.json" not in markdown and b"FIRST_INLINE_MARKER" not in markdown
    assert b"## Captured Evidence File: receipt_b.json" not in markdown
    assert b"## Captured Evidence File: logs_summary.md" not in markdown and b"log line\nlog line" not in markdown
    prefix = f"workspace/evidence-{attempt}/"
    grants = _grants.verify_workspace_artifact_grants(directory, [artifact], receipts={})
    scope = {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "a" * 32, "input_digest": "b" * 64,
             "instance": "root/review", "tools": ["list", "query", "read"], "files": {}, "external_artifacts": grants}
    with mcp_view.ResourceView(scope) as view:
        listed = view.list(prefix.rstrip("/"))["files"]
    assert [item["uri"] for item in listed] == [prefix + "INDEX.md"]
    assert all("required_read" not in item for item in listed)
    manifest = json.loads((directory / f"artifacts/workspace/evidence-{attempt}.json").read_bytes())
    for name, expected in (("parity_a.json", first_body), ("receipt_b.json", second_body), ("logs_summary.md", large_body)):
        assert (directory / "artifacts/workspace" / manifest[name]["locator"]).read_bytes() == expected.encode("utf-8")
    assert len(receipt["captured_evidence_files"]) == 3 and not receipt["truncated_evidence_files"]

    # Workspace retry emits no redundant diagnostic on plain timeout, and emits both lines on structured failure.
    ws_leaf = {"path": "root/execute", "role": "implementer", "permissions": {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": False}}
    base_run = {
        "round": 1, "config": {"workspace_dir": str(repo)}, "initial_context": {"workspace_baseline_head": head},
        "leaves": [ws_leaf], "node_states": {"root/execute": {}},
    }
    plain_state = _admission.build_retry_state(
        base_run, ws_leaf, {"last_run_id": "1" * 32, "timeout_reason": "leaf_timeout"}, ("1" * 32, None, None, head, True), curr_head=head,
    )
    plain_run = {**base_run, "node_states": {"root/execute": plain_state}}
    assert _tasks._workspace_retry_context_line(plain_run, ws_leaf) is not None
    assert _tasks._retry_diagnostic_line(plain_run, ws_leaf) is None
    struct_state = _admission.build_retry_state(
        base_run, ws_leaf,
        {"last_run_id": "2" * 32, "failure_kind": "incomplete_evidence_delivery",
         "failure_diagnostic": {"missing_resources": [{"uri": "workspace/ws-1.md", "size": 100, "covered_bytes": 50, "missing_bytes": 50}]}},
        ("2" * 32, None, None, head, True), curr_head=head,
    )
    struct_run = {**base_run, "node_states": {"root/execute": struct_state}}
    assert _tasks._workspace_retry_context_line(struct_run, ws_leaf) is not None
    diag_line = _tasks._retry_diagnostic_line(struct_run, ws_leaf)
    assert diag_line and "incomplete_evidence_delivery" in diag_line and "workspace/ws-1.md" not in diag_line


def test_rolling_feedback_notes_supersede_prior_reviewer_blockers_while_keeping_operator_notes(tmp_path: Path) -> None:
    """Multi-round reviewer rejections supersede prior reviewer blockers without disturbing operator notes."""
    from ergora.autopilot.settlement import _progression

    state, repo = State(tmp_path / "state"), tmp_path / "repo"
    init_git_repo(repo)
    _register_project(state, repo)
    run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": "dev-loop", "goal": "Fix race", "workspace_dir": str(repo)},
        options=engine.StartOptions(auto_advance=False),
    )
    develop_leaf = next(item for item in run["leaves"] if item["path"] == "root/develop")

    # Round 1 -> Round 2: reviewer rejects with R1 P1 blocker.
    _progression.begin_next_round(
        run,
        source="independent-reviewer",
        note="",
        review_blockers="R1_P1_STALE_LOCK: acquire lock before write",
        review_context="R1_CTX: minor naming suggestion",
    )
    assert run["round"] == 2
    r1_blocker = next(n for n in run["feedback_notes"] if "R1_P1_STALE_LOCK" in n["note"])
    assert _projections.binding_note(r1_blocker) is True
    assert r1_blocker.get("status") != "superseded"

    # Operator adds explicit guidance; operator-extend and context-only transitions without fresh review
    # must NOT supersede open reviewer blockers.
    run["feedback_notes"].append({"round": 2, "source": "operator-guidance", "note": "OP_KEEP_ZERO_COPY"})
    _progression.begin_next_round(run, source="operator-extend", note="Extend budget for profiling")
    assert run["round"] == 3
    r1_after_extend = next(n for n in run["feedback_notes"] if "R1_P1_STALE_LOCK" in n["note"])
    assert _projections.binding_note(r1_after_extend) is True and r1_after_extend.get("status") != "superseded"

    _progression.begin_next_round(
        run, source="operator-acceptance", note="Retry without fresh review", review_context="CARRIED_CONTEXT_ONLY",
    )
    assert run["round"] == 4
    r1_after_ctx = next(n for n in run["feedback_notes"] if "R1_P1_STALE_LOCK" in n["note"])
    assert _projections.binding_note(r1_after_ctx) is True and r1_after_ctx.get("status") != "superseded"

    # Next fresh reviewer rejection supersedes prior reviewer binding blockers while keeping operator notes binding.
    _progression.begin_next_round(
        run,
        source="independent-reviewer",
        note="",
        review_blockers="R4_P1_NEW_REGRESSION: handle empty batch",
        review_context="R4_CTX: update docstring",
    )
    assert run["round"] == 5
    r1_superseded = next(n for n in run["feedback_notes"] if "R1_P1_STALE_LOCK" in n["note"])
    r4_active = next(n for n in run["feedback_notes"] if "R4_P1_NEW_REGRESSION" in n["note"])
    op_note = next(n for n in run["feedback_notes"] if "OP_KEEP_ZERO_COPY" in n["note"])
    assert r1_superseded["status"] == "superseded" and _projections.binding_note(r1_superseded) is False
    assert r4_active.get("status") is None and _projections.binding_note(r4_active) is True
    assert op_note.get("status") is None and _projections.binding_note(op_note) is True

    dispatched = _projections.dispatch_notes(run, develop_leaf)
    dispatched_text = "\n".join(item["note"] for item in dispatched)
    assert "R1_P1_STALE_LOCK" not in dispatched_text
    assert "R4_P1_NEW_REGRESSION" in dispatched_text and "OP_KEEP_ZERO_COPY" in dispatched_text

    prompt = _tasks.build_leaf_task(run, develop_leaf).content.decode("utf-8")
    assert "R1_P1_STALE_LOCK" not in prompt
    assert "R4_P1_NEW_REGRESSION" in prompt and "OP_KEEP_ZERO_COPY" in prompt
