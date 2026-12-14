
"""Contract tests for host-level historical checkpoint rollback."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fixtures import autopilot_support as persistence
from fixtures.autopilot_support import install_training_dag, trial_review

from ergora.agents import mcp as task_mcp
from ergora.agents.backend_adapters import antigravity as antigravity_adapter
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.autopilot import (
    _checkpoints,
    _events,
    _pauses,
    _progression,
    _rollback,
    _store,
    _types,
    engine,
    handoff,
    observer_input,
)
from ergora.autopilot.workspace import acceptance as ws_acceptance
from ergora.autopilot.workspace import capture as ws_capture
from ergora.autopilot.workspace import identity as ws_identity
from ergora.autopilot.workspace import report as ws_report
from ergora.autopilot.workspace import rollback as ws_rollback
from ergora.autopilot.workspace import seal as ws_seal
from ergora.configuration import projects
from ergora.definitions import workflows as workflow_definitions
from ergora.interfaces.cli import main as cli_main
from ergora.interfaces.cli import parser as build_parser
from ergora.storage import git as storage_git
from ergora.storage import git_repository
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import State

pytestmark = pytest.mark.usefixtures("supported_headless_preflight")


def _mock_supported_task_mcp_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise task-mcp/workspace-task-mcp admission deterministically across platforms."""
    monkeypatch.setattr(task_mcp, "check_available", lambda: None)
    monkeypatch.setattr(antigravity_adapter, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        antigravity_adapter.landlock,
        "probe_landlock",
        lambda: antigravity_adapter.landlock.LandlockProbe(True, 3, "linux", "fixture", 0, "fixture"),
    )


def _create_dir_link(link: Path, target: Path) -> None:
    """Create a directory symlink on POSIX or an unprivileged NTFS junction on Windows."""
    if os.name == "nt":
        res = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
    else:
        link.symlink_to(target)


def _remove_dir_link(link: Path) -> None:
    """Remove a directory symlink or Windows NTFS junction without touching its target."""
    if os.name == "nt":
        link.rmdir()
    else:
        link.unlink()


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


def test_rollback_decision_request_validation_and_cli_http_surface() -> None:
    """DecisionOptions, DecisionRequest, CLI parser, and HTTP payload validate action='rollback' and to_round."""
    opts = engine.DecisionOptions(to_round=1, note="revert regression")
    req = _checkpoints.DecisionRequest.from_options("rollback", opts)
    assert req.action == "rollback"
    assert req.to_round == 1
    assert req.note == "revert regression"
    assert req.carryover_blockers == ()

    # Missing, non-positive, or bool to_round must fail closed on action='rollback'.
    for bad_round in (None, 0, -1, True):
        with pytest.raises(ValueError, match="to_round|--to-round"):
            _checkpoints.DecisionRequest.from_options(
                "rollback", engine.DecisionOptions(to_round=bad_round),  # type: ignore[arg-type]
            )

    # to_round is forbidden for all non-rollback actions.
    for other_action in ("approve", "revise", "abort", "extend"):
        extra: dict[str, Any] = {"max_rounds": 5} if other_action == "extend" else {}
        with pytest.raises(ValueError, match="to_round"):
            _checkpoints.DecisionRequest.from_options(
                other_action, engine.DecisionOptions(to_round=1, **extra),
            )

    # wall_seconds, max_rounds, and carryover_blockers are forbidden on action='rollback'.
    with pytest.raises(ValueError, match="wall_seconds|max_rounds"):
        _checkpoints.DecisionRequest.from_options(
            "rollback", engine.DecisionOptions(to_round=1, max_rounds=5),
        )
    with pytest.raises(ValueError, match="wall_seconds|max_rounds"):
        _checkpoints.DecisionRequest.from_options(
            "rollback", engine.DecisionOptions(to_round=1, wall_seconds=600),
        )
    with pytest.raises(ValueError, match="carryover_blockers"):
        _checkpoints.DecisionRequest.from_options(
            "rollback", engine.DecisionOptions(to_round=1), ["blocker-1"],
        )

    # require_match enforces to_round equality for idempotent/conflicting replays.
    committed = {
        "decision_id": "abc1234567890def",
        "action": "rollback",
        "note": "revert regression",
        "carryover_blockers": [],
        "to_round": 1,
    }
    req.require_match(committed)
    with pytest.raises(ValueError, match="Conflicting request"):
        _checkpoints.DecisionRequest.from_options(
            "rollback", engine.DecisionOptions(to_round=2, note="revert regression"),
        ).require_match(committed)

    # CLI parser wires rollback and --to-round.
    parser = build_parser()
    parsed = parser.parse_args(
        ["workflow", "autopilot", "decide", "a" * 16, "rollback", "--to-round", "2", "--note", "back to r2", "--no-advance"]
    )
    assert parsed.action == "rollback"
    assert parsed.to_round == 2
    assert parsed.note == "back to r2"
    assert parsed.no_advance is True

    # HTTP payload wires rollback and to_round.
    pytest.importorskip("fastapi")
    from ergora.interfaces.autopilot_http import DecideRunPayload

    payload = DecideRunPayload(action="rollback", decision_id="a" * 16, to_round=2, note="back to r2")
    assert payload.action == "rollback"
    assert payload.to_round == 2


def _git_output(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _make_workspace_runner(
    repo: Path,
    *,
    round_values: dict[int, int],
    seen_start_heads: list[tuple[int, str]],
    review_verdicts: dict[int, str] | None = None,
) -> Any:
    def runner(req: dict[str, Any]) -> dict[str, Any]:
        round_num = int(req["round"])
        path = str(req["leaf"]["path"])
        if path == "root/plan":
            return {"status": "succeeded", "summary": "Check value"}
        if path == "root/execute":
            start_head = _git_output(repo, "rev-parse", "HEAD")
            seen_start_heads.append((round_num, start_head))
            val = round_values[round_num]
            (repo / "model.py").write_text(f"VALUE = {val}\n", encoding="utf-8")
            subprocess.run(["git", "add", "model.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", f"round {round_num} val {val}"], cwd=repo, check=True)
            return {
                "status": "succeeded",
                "summary": f"committed round {round_num} value={val}",
                "response": f"round {round_num} value={val}",
            }
        verdict = (review_verdicts or {}).get(round_num, "approve")
        return {
            "status": "succeeded",
            "summary": f"reviewed round {round_num} ({verdict})",
            "verdict": verdict,
            "result": trial_review(ws_identity.git_head(repo), seen_start_heads[-1][1]),
        }

    return runner


def _run_two_rounds_to_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_rounds: int = 4,
    human_gates: tuple[str, ...] = (),
    detached: bool = False,
) -> tuple[State, Path, dict[str, Any], dict[str, str], list[tuple[int, str]]]:
    _mock_supported_task_mcp_preflight(monkeypatch)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    baseline_head = _init_git_repo(repo)
    if detached:
        _git_output(repo, "checkout", "-q", "--detach")
    projects.create(state, "demo", repo)
    seen_start_heads: list[tuple[int, str]] = []
    runner = _make_workspace_runner(
        repo,
        round_values={1: 2, 2: 999, 3: 3},
        seen_start_heads=seen_start_heads,
        review_verdicts={1: "request-changes", 2: "approve", 3: "approve"},
    )
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Optimize value without regression",
            "workspace_dir": str(repo),
            "auto_accept": False,
            "budget": {"max_rounds": max_rounds, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner, human_gates=human_gates),
    )
    heads = {
        "baseline": baseline_head,
        "r1": run["round_history"][0]["node_states"]["root/execute"]["workspace_receipt"]["round_end_head"],
        "r2": _git_output(repo, "rev-parse", "HEAD"),
    }
    return state, repo, run, heads, seen_start_heads


def test_rollback_happy_path_round2_to_round1_then_round3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rolling back from round 2 to round 1 resets workspace cleanly, preserves immutable history, and runs round 3 from r1 HEAD."""
    state, repo, run, heads, seen_start_heads = _run_two_rounds_to_acceptance(tmp_path, monkeypatch)
    assert run["status"] == "awaiting_acceptance"
    assert run["round"] == 2
    assert "rollback" in run["pending_decision"]["options"]
    assert heads["r1"] != heads["r2"]
    assert (repo / "model.py").read_text(encoding="utf-8") == "VALUE = 999\n"

    # Seed falsified_constraints / host_check_receipts / advisory_blocker_handoffs / timeout_grant to verify audit preservation vs live reset.
    run_dir, raw_run = _store.load_run_state(state, run["run_id"])
    raw_run["loop_feedback"] = {
        "round": 2,
        "falsified_constraints": [{"card_id": "c-r2", "stop_reason": "regression", "observed_metric": {"mfu": 0.25}}],
    }
    raw_run["host_check_receipts"] = [{"check_id": "chk-r2", "round": 2, "status": "passed", "subject_digest": "a" * 64}]
    raw_run["advisory_blocker_handoffs"] = [{"id": "blk-1", "blocker": "stale advisory"}]
    raw_run["node_states"]["root/execute"]["timeout_grant"] = {"leaf_timeout_seconds": 60}
    _store.save_run_state(run_dir, raw_run)

    decision_id = run["pending_decision"]["decision_id"]
    rolled = engine.decide_run(
        state,
        run["run_id"],
        "rollback",
        engine.DecisionOptions(
            to_round=1,
            note="r2 regressed; branch from r1",
            expected_decision_id=decision_id,
            auto_advance=False,
        ),
    )

    # Workspace cleanly reset to round 1 HEAD and immutable abandoned ref preserves round 2 tip.
    expected_ref = f"refs/ergora/abandoned/{run['run_id']}/r2"
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r1"]
    assert _git_output(repo, "status", "--porcelain", "--untracked-files=all") == ""
    assert (repo / "model.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert _git_output(repo, "rev-parse", "--verify", f"{expected_ref}^{{commit}}") == heads["r2"]

    # Monotonic round advance and full live-state reset while preserving immutable audit history.
    assert rolled["working_incumbent_head"] == rolled["working_incumbent_view"]["commit"] == heads["r1"]
    assert rolled["round"] == 3
    assert rolled["cursor"] == 0
    assert rolled["status"] == "running"
    assert rolled["pending_decision"] is None
    assert rolled["acceptance_report"] is None
    assert rolled["advisory_blocker_handoffs"] == []
    assert rolled["host_check_receipts"] == []
    assert len(rolled["round_history"]) == 2
    assert [entry["round"] for entry in rolled["round_history"]] == [1, 2]
    assert rolled["round_history"][1]["loop_feedback"]["falsified_constraints"][0]["card_id"] == "c-r2"
    assert "loop_feedback" not in rolled
    assert "committed_loop_round" not in rolled

    for leaf in rolled["leaves"]:
        nstate = rolled["node_states"][leaf["path"]]
        assert nstate["status"] == "pending"
        assert nstate["attempts"] == 2
        assert nstate["last_run_id"] is None
        assert nstate["summary"] is None
        assert nstate["verdict"] is None
        assert "workspace_artifact" not in nstate
        assert "workspace_receipt" not in nstate
        assert "dispatch_budget" not in nstate
        assert "timeout_grant" not in nstate

    # Rollback history, decision history, operator feedback, and structured event are all recorded.
    assert len(rolled["rollback_history"]) == 1
    rb = rolled["rollback_history"][0]
    assert rb["decision_id"] == decision_id
    assert rb["from_round"] == 2
    assert rb["to_round"] == 1
    assert rb["new_round"] == 3
    assert rb["target_head"] == heads["r1"]
    assert rb["abandoned_ref"] == expected_ref
    assert rb["abandoned_head"] == heads["r2"]
    assert rb["note"] == "r2 regressed; branch from r1"
    assert rb["recorded_at"]

    last_decision = rolled["decision_history"][-1]
    assert last_decision["action"] == "rollback"
    assert last_decision["to_round"] == 1
    assert last_decision["target_head"] == heads["r1"]
    assert last_decision["abandoned_ref"] == expected_ref
    assert last_decision["abandoned_head"] == heads["r2"]

    last_note = rolled["feedback_notes"][-1]
    assert last_note["round"] == 3
    assert last_note["source"] == "operator-rollback"
    assert heads["r1"][:12] in last_note["note"]
    assert "r2 regressed; branch from r1" in last_note["note"]

    events = _events.read_recent_events(run_dir, 50)
    rb_events = [ev for ev in events if ev["event"] == "run_rolled_back"]
    assert len(rb_events) == 1
    assert rb_events[0]["details"] == {
        "from_round": 2,
        "to_round": 1,
        "new_round": 3,
        "target_head": heads["r1"],
        "abandoned_ref": expected_ref,
        "abandoned_head": heads["r2"],
        "note": "r2 regressed; branch from r1",
    }
    assert [ev["details"]["round"] for ev in events if ev["event"] == "round_started"] == [1, 2, 3]

    # Round 3 runs from round 1 HEAD and completes cleanly.
    r3_runner = _make_workspace_runner(
        repo,
        round_values={3: 3},
        seen_start_heads=seen_start_heads,
        review_verdicts={3: "approve"},
    )
    resumed = engine.advance_run(state, run["run_id"], leaf_runner=r3_runner)
    assert resumed["status"] == "awaiting_acceptance"
    assert resumed["round"] == 3
    assert seen_start_heads[-1] == (3, heads["r1"])
    r3_receipt = resumed["node_states"]["root/execute"]["workspace_receipt"]
    assert r3_receipt["round_start_head"] == heads["r1"]
    assert (repo / "model.py").read_text(encoding="utf-8") == "VALUE = 3\n"

    completed = engine.decide_run(
        state,
        run["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=resumed["pending_decision"]["decision_id"],
            leaf_runner=r3_runner,
        ),
    )
    assert completed["status"] == "completed"
    inspected = engine.inspect_run(state, run["run_id"])
    assert inspected["round"] == 3
    assert inspected["resource_meter"]["completed_leaves"] == 9


def test_rollback_cli_http_and_idempotent_conflicting_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI and HTTP endpoints execute rollback cleanly, accept idempotent replays, and reject conflicting replays with 409."""
    # 1. CLI end-to-end rollback + idempotent replay + conflicting replay.
    state_cli, repo_cli, run_cli, heads_cli, _ = _run_two_rounds_to_acceptance(tmp_path / "cli_case", monkeypatch)
    did_cli = run_cli["pending_decision"]["decision_id"]

    rc = cli_main([
        "--home", str(state_cli.root),
        "workflow", "autopilot", "decide", run_cli["run_id"], "rollback",
        "--to-round", "1",
        "--decision-id", did_cli,
        "--note", "cli rollback",
        "--no-advance",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["round"] == 3
    assert cli_out["status"] == "running"
    assert _git_output(repo_cli, "rev-parse", "HEAD") == heads_cli["r1"]
    expected_cli_ref = f"refs/ergora/abandoned/{run_cli['run_id']}/r2"
    assert _git_output(repo_cli, "rev-parse", "--verify", f"{expected_cli_ref}^{{commit}}") == heads_cli["r2"]

    # Idempotent replay via engine succeeds without advancing round or duplicating rollback_history/events.
    replayed = engine.decide_run(
        state_cli,
        run_cli["run_id"],
        "rollback",
        engine.DecisionOptions(
            to_round=1,
            note="cli rollback",
            expected_decision_id=did_cli,
            auto_advance=False,
        ),
    )
    assert replayed["round"] == 3
    assert len(replayed["rollback_history"]) == 1
    run_dir_cli = _store.run_dir(state_cli, run_cli["run_id"])
    rb_events = [ev for ev in _events.read_recent_events(run_dir_cli, 50) if ev["event"] == "run_rolled_back"]
    assert len(rb_events) == 1
    formatted = _events.format_event_line(rb_events[0])
    assert "run_rolled_back" in formatted and "rollback=r2->r1" in formatted

    # Conflicting replay with different to_round raises AutopilotConflictError.
    with pytest.raises(engine.AutopilotConflictError, match="Conflicting request"):
        engine.decide_run(
            state_cli,
            run_cli["run_id"],
            "rollback",
            engine.DecisionOptions(
                to_round=2,
                note="cli rollback",
                expected_decision_id=did_cli,
                auto_advance=False,
            ),
        )

    # 2. HTTP end-to-end rollback + idempotent replay + conflicting replay (409) + invalid to_round (400).
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from ergora.interfaces.web import create_app

    state_http, repo_http, run_http, heads_http, _ = _run_two_rounds_to_acceptance(tmp_path / "http_case", monkeypatch)
    did_http = run_http["pending_decision"]["decision_id"]
    headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
    with TestClient(create_app(state_http.root), base_url="http://127.0.0.1:8977", headers=headers) as client:
        bad_range = client.post(
            f"/api/autopilot/runs/{run_http['run_id']}/decide",
            json={"action": "rollback", "decision_id": did_http, "to_round": 9, "advance": False},
        )
        assert bad_range.status_code == 400

        ok = client.post(
            f"/api/autopilot/runs/{run_http['run_id']}/decide",
            json={
                "action": "rollback",
                "decision_id": did_http,
                "to_round": 1,
                "note": "http rollback",
                "advance": False,
            },
        )
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["round"] == 3
        assert body["status"] == "running"
        assert _git_output(repo_http, "rev-parse", "HEAD") == heads_http["r1"]
        assert body["rollback_history"][-1]["to_round"] == 1

        # Matching duplicate HTTP replay -> 200 idempotent.
        idem = client.post(
            f"/api/autopilot/runs/{run_http['run_id']}/decide",
            json={
                "action": "rollback",
                "decision_id": did_http,
                "to_round": 1,
                "note": "http rollback",
                "advance": False,
            },
        )
        assert idem.status_code == 200, idem.text
        assert idem.json()["round"] == 3

        # Conflicting HTTP replay with different to_round -> 409 Conflict.
        conflict = client.post(
            f"/api/autopilot/runs/{run_http['run_id']}/decide",
            json={
                "action": "rollback",
                "decision_id": did_http,
                "to_round": 2,
                "note": "http rollback",
                "advance": False,
            },
        )
        assert conflict.status_code == 409


def test_rollback_refuses_dirty_trees_in_progress_git_ops_and_protects_immutable_abandoned_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dirty tracked/untracked files and in-progress Git ops fail closed before ref creation; abandoned refs are never overwritten."""
    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path, monkeypatch)
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]
    primary_ref = f"refs/ergora/abandoned/{run_id}/r2"
    fallback_ref = f"{primary_ref}-{did[:8]}"

    def _abandoned_refs() -> str:
        return _git_output(repo, "for-each-ref", "refs/ergora/abandoned")

    # 1. Tracked modified file -> rejected before creating any ref or mutating state.
    (repo / "model.py").write_text("VALUE = 12345\n", encoding="utf-8")
    with pytest.raises(ValueError, match="dirty workspace working tree"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert _abandoned_refs() == ""
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]
    assert engine.inspect_run(state, run_id)["round"] == 2
    (repo / "model.py").write_text("VALUE = 999\n", encoding="utf-8")

    # 2. Untracked file -> rejected before creating any ref or mutating state.
    scratch = repo / "untracked_notes.txt"
    scratch.write_text("wip\n", encoding="utf-8")
    with pytest.raises(ValueError, match="dirty workspace working tree"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert _abandoned_refs() == ""
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]
    scratch.unlink()

    # 3. In-progress Git operation markers -> each rejected before creating any ref or mutating state.
    git_dir = repo / ".git"
    for marker in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG"):
        marker_path = git_dir / marker
        marker_path.write_text(heads["r2"] + "\n", encoding="utf-8")
        try:
            with pytest.raises(ValueError, match=f"Git operation is in progress.*{marker}"):
                engine.decide_run(
                    state, run_id, "rollback",
                    engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
                )
            assert _abandoned_refs() == ""
            assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]
        finally:
            marker_path.unlink()

    # 4. Pre-existing primary AND fallback abandoned refs -> fails closed without overwriting either!
    subprocess.run(["git", "update-ref", "--no-deref", primary_ref, heads["baseline"], "0" * 40], cwd=repo, check=True)
    subprocess.run(["git", "update-ref", "--no-deref", fallback_ref, heads["baseline"], "0" * 40], cwd=repo, check=True)
    with pytest.raises(ValueError, match="Immutable abandoned ref already exists"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert _git_output(repo, "rev-parse", "--verify", f"{primary_ref}^{{commit}}") == heads["baseline"]
    assert _git_output(repo, "rev-parse", "--verify", f"{fallback_ref}^{{commit}}") == heads["baseline"]
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]

    # 5. Removing ONLY fallback ref -> primary stays untouched (never overwritten!), fallback created atomically.
    subprocess.run(["git", "update-ref", "-d", fallback_ref], cwd=repo, check=True)
    rolled = engine.decide_run(
        state, run_id, "rollback",
        engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
    )
    assert rolled["round"] == 3
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r1"]
    assert _git_output(repo, "rev-parse", "--verify", f"{primary_ref}^{{commit}}") == heads["baseline"]
    assert _git_output(repo, "rev-parse", "--verify", f"{fallback_ref}^{{commit}}") == heads["r2"]
    assert rolled["rollback_history"][-1]["abandoned_ref"] == fallback_ref


def test_rollback_rejects_tampered_round_end_head_and_capture_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tampered the run document/round_history round_end_head, tampered sidecar, tampered artifact, or non-commit OID all fail closed."""
    # Case A: Forged round_end_head in archived round blob (even with recomputed blob_sha256!).
    state_a, repo_a, run_a, heads_a, _ = _run_two_rounds_to_acceptance(tmp_path / "tamper_state", monkeypatch)
    run_dir_a = _store.run_dir(state_a, run_a["run_id"])
    did_a = run_a["pending_decision"]["decision_id"]
    state_doc_a = persistence.document(run_dir_a)
    ref_entry = state_doc_a["round_history"][0]
    blob_path = run_dir_a / ref_entry["blob_relpath"]
    blob_doc = json.loads(blob_path.read_text(encoding="utf-8"))
    blob_doc["node_states"]["root/execute"]["workspace_receipt"]["round_end_head"] = heads_a["baseline"]
    forged_raw = canonical_json_bytes(blob_doc)
    forged_sha = canonical_sha256(blob_doc)
    forged_rel = f"rounds/round-0001-{forged_sha[:12]}.json"
    (run_dir_a / forged_rel).write_bytes(forged_raw)
    ref_entry["blob_relpath"] = forged_rel
    ref_entry["blob_sha256"] = forged_sha
    persistence.replace_document(run_dir_a, state_doc_a)

    with pytest.raises(ValueError, match="sealed capture differs from run state"):
        engine.decide_run(
            state_a, run_a["run_id"], "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did_a, auto_advance=False),
        )
    assert _git_output(repo_a, "rev-parse", "HEAD") == heads_a["r2"]

    # Case B: Tampered ws-*.receipt.json sidecar -> fails closed!
    state_b, repo_b, run_b, heads_b, _ = _run_two_rounds_to_acceptance(tmp_path / "tamper_sidecar", monkeypatch)
    run_dir_b = _store.run_dir(state_b, run_b["run_id"])
    did_b = run_b["pending_decision"]["decision_id"]
    r1_agent_id = run_b["round_history"][0]["node_states"]["root/execute"]["last_run_id"]
    sidecar_path = run_dir_b / "artifacts" / "workspace" / f"ws-{r1_agent_id}.receipt.json"
    sidecar_doc = json.loads(sidecar_path.read_text(encoding="utf-8"))
    sidecar_doc["receipt"]["round_end_head"] = heads_b["baseline"]
    os.chmod(sidecar_path, stat.S_IRUSR | stat.S_IWUSR)
    sidecar_path.write_bytes(canonical_json_bytes(sidecar_doc))
    os.chmod(sidecar_path, stat.S_IRUSR)

    with pytest.raises(ValueError, match="disagrees with the sealed artifact receipt|differs from"):
        engine.decide_run(
            state_b, run_b["run_id"], "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did_b, auto_advance=False),
        )
    assert _git_output(repo_b, "rev-parse", "HEAD") == heads_b["r2"]

    # Case C: Tampered ws-*.md artifact bytes -> fails closed!
    state_c, repo_c, run_c, heads_c, _ = _run_two_rounds_to_acceptance(tmp_path / "tamper_md", monkeypatch)
    run_dir_c = _store.run_dir(state_c, run_c["run_id"])
    did_c = run_c["pending_decision"]["decision_id"]
    r1_art = run_c["round_history"][0]["node_states"]["root/execute"]["workspace_artifact"]
    md_path = run_dir_c / "artifacts" / "workspace" / r1_art["handle"]["locator"]
    os.chmod(md_path, stat.S_IRUSR | stat.S_IWUSR)
    md_path.write_text(md_path.read_text(encoding="utf-8") + "\nforged\n", encoding="utf-8")
    os.chmod(md_path, stat.S_IRUSR)

    with pytest.raises(ValueError, match="digest|size|block|mismatch|differs"):
        engine.decide_run(
            state_c, run_c["run_id"], "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did_c, auto_advance=False),
        )
    assert _git_output(repo_c, "rev-parse", "HEAD") == heads_c["r2"]

    # Case D: Non-commit OID (tree OID) directly rejected by the rollback transaction.
    tree_oid = _git_output(repo_c, "rev-parse", "HEAD^{tree}")
    with pytest.raises(ValueError, match="does not exist in workspace repository|not a commit"):
        ws_rollback.rollback_workspace_to_commit(
            repo_c,
            ws_rollback.WorkspaceRollbackRequest(
                target_head=tree_oid,
                run_id=run_c["run_id"],
                from_round=2,
                decision_id=did_c,
            ),
        )


def test_rollback_preconditions_out_of_range_max_rounds_non_workspace_disallowed_checkpoints_and_benchmark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Out-of-range to_round, max_rounds reached, non-workspace, disallowed checkpoints, and benchmark-loop runs all fail closed."""
    # 1. max_rounds reached (round == 2, max_rounds == 2) -> rejected, and "rollback" not offered in options.
    state_max, repo_max, run_max, heads_max, _ = _run_two_rounds_to_acceptance(
        tmp_path / "at_max", monkeypatch, max_rounds=2,
    )
    assert "rollback" not in run_max["pending_decision"]["options"]
    with pytest.raises(ValueError, match="max_rounds"):
        engine.decide_run(
            state_max, run_max["run_id"], "rollback",
            engine.DecisionOptions(
                to_round=1,
                expected_decision_id=run_max["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
        )
    assert _git_output(repo_max, "rev-parse", "HEAD") == heads_max["r2"]

    # 2. Out-of-range --to-round (> run["round"]) -> rejected.
    state_oor, _, run_oor, _, _ = _run_two_rounds_to_acceptance(tmp_path / "oor", monkeypatch, max_rounds=4)
    with pytest.raises(ValueError, match="between 1 and current round"):
        engine.decide_run(
            state_oor, run_oor["run_id"], "rollback",
            engine.DecisionOptions(
                to_round=3,
                expected_decision_id=run_oor["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
        )

    # 3. Disallowed checkpoint kinds: workspace_handoff_required, budget_exhausted, external_action.
    state_wh = State(tmp_path / "wh_state")
    repo_wh = tmp_path / "wh_repo"
    _init_git_repo(repo_wh)
    projects.create(state_wh, "demo", repo_wh)
    run_wh = engine.start_run(
        state_wh,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "No workspace dir",
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(),
    )
    assert run_wh["pending_decision"]["kind"] == "workspace_handoff_required"
    assert "rollback" not in run_wh["pending_decision"]["options"]
    with pytest.raises(ValueError, match="final_acceptance or node_checkpoint"):
        engine.decide_run(
            state_wh, run_wh["run_id"], "rollback",
            engine.DecisionOptions(
                to_round=1,
                expected_decision_id=run_wh["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
        )

    # Test budget_exhausted, external_action, non-workspace, and benchmark-loop guards via real decide_run state checks.
    for kind in ("budget_exhausted", "external_action"):
        run_dir_k, doc_k = _store.load_run_state(state_oor, run_oor["run_id"])
        orig_pending = dict(doc_k["pending_decision"])
        doc_k["pending_decision"] = {**orig_pending, "kind": kind}
        _store.save_run_state(run_dir_k, doc_k)
        with pytest.raises(ValueError, match="final_acceptance or node_checkpoint"):
            engine.decide_run(
                state_oor, run_oor["run_id"], "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=orig_pending["decision_id"], auto_advance=False),
            )
        doc_k["pending_decision"] = orig_pending
        _store.save_run_state(run_dir_k, doc_k)

    # Non-workspace run at final_acceptance -> rejected.
    run_dir_nw, doc_nw = _store.load_run_state(state_oor, run_oor["run_id"])
    orig_ws = doc_nw["config"].pop("workspace_dir")
    _store.save_run_state(run_dir_nw, doc_nw)
    with pytest.raises(ValueError, match="workspace-enabled|workspace_dir"):
        engine.decide_run(
            state_oor, run_oor["run_id"], "rollback",
            engine.DecisionOptions(
                to_round=1,
                expected_decision_id=doc_nw["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
        )
    doc_nw["config"]["workspace_dir"] = orig_ws
    _store.save_run_state(run_dir_nw, doc_nw)

    # Benchmark-loop run -> rejected through real decide_run with immutability message.
    state_bm = State(tmp_path / "bm_state")
    repo_bm = tmp_path / "bm_repo"
    _init_git_repo(repo_bm)
    projects.create(state_bm, "demo", repo_bm)
    install_training_dag(state_bm, tmp_path / "bm_wf")
    run_bm = engine.start_run(
        state_bm,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "test-training-dag",
            "goal": "Benchmark immutability check",
            "human_gates": ["flow/map"],
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(),
    )
    run_dir_bm, doc_bm = _store.load_run_state(state_bm, run_bm["run_id"])
    doc_bm["config"]["loop"] = {"benchmark": {"candidates": ["a"]}}
    _store.save_run_state(run_dir_bm, doc_bm)
    with monkeypatch.context() as mp:
        mp.setattr(_progression, "verify_benchmark_history", lambda *_a, **_kw: None)
        with pytest.raises(ValueError, match="benchmark.*immutable|benchmark-loop"):
            engine.decide_run(
                state_bm, run_bm["run_id"], "rollback",
                engine.DecisionOptions(
                    to_round=1,
                    expected_decision_id=doc_bm["pending_decision"]["decision_id"],
                    auto_advance=False,
                ),
            )


def test_rollback_from_node_checkpoint_preserves_partial_round_history_and_advances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback is allowed from node_checkpoint (mid-round), archives partial round cleanly, and rejects rolling back to a partial round."""
    _mock_supported_task_mcp_preflight(monkeypatch)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    projects.create(state, "demo", repo)
    seen_start_heads: list[tuple[int, str]] = []
    runner = _make_workspace_runner(
        repo,
        round_values={1: 10, 2: 20, 3: 30},
        seen_start_heads=seen_start_heads,
        review_verdicts={1: "request-changes", 2: "approve", 3: "approve"},
    )
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Test node checkpoint rollback",
            "workspace_dir": str(repo),
            "auto_accept": False,
            "checkpoints": {"review": {"mode": "human", "when": "before"}},
            "budget": {"max_rounds": 5, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    # Round 1 pauses before root/review; approve it so round 1 completes and auto-revises into round 2.
    assert run["status"] == "awaiting_decision"
    assert run["round"] == 1
    assert run["pending_decision"]["kind"] == "node_checkpoint"
    assert "rollback" in run["pending_decision"]["options"]
    r1_head = run["node_states"]["root/execute"]["workspace_receipt"]["round_end_head"]

    run2 = engine.decide_run(
        state,
        run["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=run["pending_decision"]["decision_id"],
            leaf_runner=runner,
        ),
    )
    # Round 2 runs root/execute (VALUE = 20) and pauses at node_checkpoint before root/review.
    assert run2["status"] == "awaiting_decision"
    assert run2["round"] == 2
    assert run2["pending_decision"]["kind"] == "node_checkpoint"
    assert run2["node_states"]["root/review"]["status"] == "pending"
    r2_head = _git_output(repo, "rev-parse", "HEAD")
    assert r2_head != r1_head

    # Roll back mid-round from round 2 node_checkpoint to round 1.
    rolled = engine.decide_run(
        state,
        run["run_id"],
        "rollback",
        engine.DecisionOptions(
            to_round=1,
            note="mid-round rollback from node checkpoint",
            expected_decision_id=run2["pending_decision"]["decision_id"],
            auto_advance=False,
        ),
    )
    assert rolled["round"] == 3
    assert rolled["status"] == "running"
    assert rolled["round_history"][1]["round"] == 2
    assert rolled["round_history"][1]["partial"] is True
    assert _git_output(repo, "rev-parse", "HEAD") == r1_head
    assert (repo / "model.py").read_text(encoding="utf-8") == "VALUE = 10\n"

    # Advance round 3 -> pauses before review; trying to roll back to partial round 2 must fail closed!
    run3 = engine.advance_run(state, run["run_id"], leaf_runner=runner)
    assert run3["round"] == 3
    assert run3["status"] == "awaiting_decision"
    assert seen_start_heads[-1] == (3, r1_head)
    with pytest.raises(ValueError, match="No completed non-partial archived snapshot exists for round 2"):
        engine.decide_run(
            state,
            run["run_id"],
            "rollback",
            engine.DecisionOptions(
                to_round=2,
                expected_decision_id=run3["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
        )


def test_rollback_current_round_unborn_head_and_workspace_lock_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify to_round == current_round (with/without capture), unborn round_end_head=None rejection, and workspace_lock 409 conflict."""
    _mock_supported_task_mcp_preflight(monkeypatch)

    # 1. Pause BEFORE first workspace leaf in round 1: no capture exists -> rollback not offered & fails closed.
    state_pre = State(tmp_path / "pre_state")
    repo_pre = tmp_path / "pre_repo"
    _init_git_repo(repo_pre)
    projects.create(state_pre, "demo", repo_pre)
    run_pre = engine.start_run(
        state_pre,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Pause before first leaf",
            "workspace_dir": str(repo_pre),
            "checkpoints": {"execute": {"mode": "human", "when": "before"}},
            "budget": {"max_rounds": 3, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=lambda _: {"status": "succeeded", "summary": "Planned"}),
    )
    assert run_pre["status"] == "awaiting_decision"
    assert "rollback" not in run_pre["pending_decision"]["options"]
    with pytest.raises(ValueError, match="no completed workspace-authorized leaf capture"):
        engine.decide_run(
            state_pre,
            run_pre["run_id"],
            "rollback",
            engine.DecisionOptions(
                to_round=1,
                expected_decision_id=run_pre["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
        )

    # 2. Active workspace_lock conflict -> AutopilotConflictError before mutating refs or state.
    state_lock_case, repo_lock_case, run_lock_case, heads_lock, _ = _run_two_rounds_to_acceptance(
        tmp_path / "lock_case", monkeypatch,
    )
    did_lock = run_lock_case["pending_decision"]["decision_id"]
    with ws_identity.workspace_lock(repo_lock_case), pytest.raises(engine.AutopilotConflictError, match="locked|already owned"):
        engine.decide_run(
            state_lock_case,
            run_lock_case["run_id"],
            "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did_lock, auto_advance=False),
        )
    assert _git_output(repo_lock_case, "rev-parse", "HEAD") == heads_lock["r2"]
    assert _git_output(repo_lock_case, "for-each-ref", "refs/ergora/abandoned") == ""

    # 3. to_round == current_round (round 2) succeeds cleanly once workspace_lock is released.
    rolled_same = engine.decide_run(
        state_lock_case,
        run_lock_case["run_id"],
        "rollback",
        engine.DecisionOptions(to_round=2, expected_decision_id=did_lock, auto_advance=False),
    )
    assert rolled_same["round"] == 3
    assert rolled_same["rollback_history"][-1]["to_round"] == 2
    assert rolled_same["rollback_history"][-1]["target_head"] == heads_lock["r2"]
    assert _git_output(repo_lock_case, "rev-parse", "HEAD") == heads_lock["r2"]

    # 4. Unborn Git repo (round_end_head is None) fails closed.
    state_unborn = State(tmp_path / "unborn_state")
    repo_unborn = tmp_path / "unborn_repo"
    repo_unborn.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_unborn, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_unborn, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_unborn, check=True)
    projects.create(state_unborn, "demo", repo_unborn)

    def noop_runner(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["path"] == "root/execute":
            return {"status": "succeeded", "summary": "no commits yet", "response": "ok"}
        return {"status": "succeeded", "summary": "approved", "verdict": "approve", "response": "ok"}

    run_unborn = engine.start_run(
        state_unborn,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Unborn repo check",
            "workspace_dir": str(repo_unborn),
            "auto_accept": False,
            "budget": {"max_rounds": 3, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=noop_runner),
    )
    assert run_unborn["status"] == "needs_reconciliation"
    assert run_unborn["pending_decision"] is None
    assert run_unborn["node_states"]["root/execute"]["status"] == "pending"

    # Owner-backed rollback without expected_decision_id fails closed at _commit_pending_decision.
    owner_ctx = _types.ExecContext(state_unborn, _store.run_dir(state_unborn, run_unborn["run_id"]))
    owner_stub = {
        "run_id": run_unborn["run_id"],
        "status": "awaiting_acceptance",
        "owner_clock": {"domain": "stub"},
        "pending_decision": {"decision_id": "dec-owner-1", "kind": "final_acceptance"},
    }
    owner_req = _checkpoints.DecisionRequest.from_options("rollback", engine.DecisionOptions(to_round=1))
    with pytest.raises(ValueError, match="original decision ID"):
        engine._commit_pending_decision(owner_ctx, owner_stub, owner_req, expected_id=None)


@pytest.mark.skipif(
    sys.platform != "linux" or not antigravity_adapter.landlock.probe_landlock().supported,
    reason="Native workspace-task-mcp requires Linux with Landlock LSM",
)
def test_rollback_native_run_passes_observer_input_and_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native workspace run rolled back from a mid-round node_checkpoint passes observer_input.read() and handoff creation."""
    pytest.importorskip("mcp")
    state = State(tmp_path / "native_state")
    repo = tmp_path / "native_repo"
    _init_git_repo(repo)
    projects.create(state, "demo", repo)
    exec_calls = [0]
    planning_heads = []

    def stub_agy_cmd(_self: Any, request: Any) -> tuple[list[str], str]:
        cid = "conv-rollback-native"
        if request.role == "experiment-planner":
            scope = json.loads(Path(request.task_mcp["args"][-3]).read_bytes())
            planning_heads.append(scope["repo_view"]["commit"])
            reply = {"summary": "Plan", "artifacts": {"response": "Check value"}}
            commit_val = None
        elif request.role == "reviewer":
            verdict = "request-changes" if exec_calls[0] == 1 else "approve"
            reply = {"summary": f"Reviewed ({verdict})", "decision": verdict,
                     **trial_review(ws_identity.git_head(repo), _git_output(repo, "rev-parse", "HEAD^"))}
            commit_val = None
        else:
            exec_calls[0] += 1
            commit_val = {1: 11, 2: 999, 3: 22}[exec_calls[0]]
            reply = {"summary": f"Committed value {commit_val}", "artifacts": {"response": f"value={commit_val}"}}
        init_ev: dict[str, Any] = {"event": "init", "conversation_id": cid, "init": {"cwd": str(request.cwd)}}
        if request.mode == "task-mcp":
            init_ev["init"]["agent"] = "ergora-task-mcp"
        lines = [
            json.dumps(init_ev),
            json.dumps({"event": "step_update", "conversation_id": cid, "step_update": {"conversation_id": cid, "step_type": "user_input"}}),
            json.dumps({
                "event": "result",
                "conversation_id": cid,
                "result": {"conversation_id": cid, "status": "SUCCESS", "num_turns": 1, "structured_output": reply},
            }),
        ]
        mcp_argv = [request.task_mcp["command"], *request.task_mcp["args"]] if request.task_mcp else []
        mcp_calls = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]
        program = "\n".join([
            "import json, pathlib, subprocess, sys",
            "mcp_argv, calls, ws, val = json.loads(sys.argv[1]), json.loads(sys.argv[2]), sys.argv[3], json.loads(sys.argv[4])",
            "p = subprocess.Popen(mcp_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) if mcp_argv else None",
            "def rpc(msg):",
            "    p.stdin.write(json.dumps(msg) + '\\n')",
            "    p.stdin.flush()",
            "    return json.loads(p.stdout.readline()) if 'id' in msg else None",
            "read_outputs = []",
            "if p:",
            "    for c in calls:",
            "        rpc(json.loads(c))",
            "    if val is None:",
            "        listed = rpc({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'list', 'arguments': {}}})",
            "        res = (listed or {}).get('result', {})",
            "        payload = res.get('structuredContent') or (json.loads(res['content'][0]['text']) if res.get('content') else {})",
            "        entries = payload.get('files', [])",
            "        for i, e in enumerate(entries):",
            "            if isinstance(e, dict) and str(e.get('uri', '')).startswith('workspace/'):",
            "                rd = rpc({'jsonrpc': '2.0', 'id': 10 + i, 'method': 'tools/call', 'params': {'name': 'read', 'arguments': {'path': e['uri']}}})",
            "                rres = (rd or {}).get('result', {})",
            "                txt = json.dumps(rres['structuredContent']) if 'structuredContent' in rres else (rres['content'][0]['text'] if rres.get('content') else '')",
            "                if txt:",
            "                    read_outputs.append(txt)",
            "    p.stdin.close()",
            "    p.wait()",
            "if val is not None:",
            "    pathlib.Path(ws, 'model.py').write_text(f'VALUE = {val}\\n', encoding='utf-8')",
            "    subprocess.run(['git', 'add', 'model.py'], cwd=ws, check=True)",
            "    subprocess.run(['git', 'commit', '-qm', f'val {val}'], cwd=ws, check=True)",
            "raw_lines = sys.stdin.read().splitlines()",
            "cid = 'conv-rollback-native'",
            "out_lines = raw_lines[:-1] + [json.dumps({'event': 'step_update', 'conversation_id': cid, 'step_update': {'conversation_id': cid, 'step_type': 'tool', 'state': 'DONE', 'tool_name': 'mcp_ergora_task_read', 'tool_info': {'name': 'mcp_ergora_task_read', 'output': txt}}}) for txt in read_outputs] + raw_lines[-1:]",
            "sys.stdout.write('\\n'.join(out_lines) + '\\n')",
        ])
        return (
            [sys.executable, "-c", program, json.dumps(mcp_argv), json.dumps(mcp_calls), str(repo), json.dumps(commit_val)],
            "\n".join(lines) + "\n",
        )

    monkeypatch.setattr(AntigravityBackend, "command", stub_agy_cmd)
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Native rollback observer and handoff test",
            "workspace_dir": str(repo),
            "auto_accept": False,
            "checkpoints": {"review": {"mode": "human", "when": "before"}},
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
            "routing": {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "allow_provider_switch": True,
                "backend_reason": "native AntigravityBackend stub test",
            },
        },
        options=engine.StartOptions(),
    )
    assert run["round"] == 1 and run["status"] == "awaiting_decision"
    r1_head = run["node_states"]["root/execute"]["workspace_receipt"]["round_end_head"]

    # Approve round 1 review -> review requests changes -> round 2 executes (VALUE=999) and pauses before review.
    run2 = engine.decide_run(
        state, run["run_id"], "approve",
        engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]),
    )
    assert run2["round"] == 2 and run2["status"] == "awaiting_decision"

    # Roll back from round 2 node_checkpoint to round 1 -> auto-advance into round 3 -> pauses before review.
    run3 = engine.decide_run(
        state, run["run_id"], "rollback",
        engine.DecisionOptions(
            to_round=1,
            note="revert r2 regression natively",
            expected_decision_id=run2["pending_decision"]["decision_id"],
            auto_advance=True,
        ),
    )
    assert run3["round"] == 3 and run3["status"] == "awaiting_decision"
    assert run3["node_states"]["root/execute"]["workspace_receipt"]["round_start_head"] == r1_head
    assert (repo / "model.py").read_text(encoding="utf-8") == "VALUE = 22\n"

    # Approve round 3 review -> pauses at final_acceptance -> approve final acceptance -> completed!
    run3_accept = engine.decide_run(
        state, run["run_id"], "approve",
        engine.DecisionOptions(expected_decision_id=run3["pending_decision"]["decision_id"]),
    )
    assert run3_accept["status"] == "awaiting_acceptance"
    done = engine.decide_run(
        state, run["run_id"], "approve",
        engine.DecisionOptions(expected_decision_id=run3_accept["pending_decision"]["decision_id"]),
    )
    assert done["status"] == "completed"

    # Cold readback through observer_input.read() and handoff.create_handoff() must both pass cleanly!
    run_dir = _store.run_dir(state, run["run_id"])
    checked = workflow_definitions.inspect_manifest(run_dir / "manifest")
    snapshot_digest = checked["manifest"]["root"]["digest"]
    observed = observer_input.read(state, "demo", run["run_id"], snapshot_digest)
    assert observed["run"] == run["run_id"]
    assert len(observed["attempts"]) == 8  # The second round stopped before review.
    assert planning_heads == [run["initial_context"]["workspace_baseline_head"], r1_head, r1_head]

    ho = handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")
    assert ho["run_id"] == run["run_id"]
    assert ho["round"] == 3
    inspected_ho = handoff.inspect_handoff(state, run["run_id"], ho["handoff_id"])
    assert inspected_ho["handoff_id"] == ho["handoff_id"]


def test_rollback_blocks_core_worktree_bare_sparse_and_config_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """core.worktree, config.worktree, core.bare=true, and core.sparseCheckout=true all fail closed before mutation."""
    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path / "cfg_case", monkeypatch)
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]
    victim = tmp_path / "victim_dir"
    victim.mkdir()
    victim_file = victim / "precious.txt"
    victim_file.write_text("DO NOT OVERWRITE\n", encoding="utf-8")
    git_config = repo / ".git" / "config"
    orig_config = git_config.read_text(encoding="utf-8")

    # 1. core.worktree in .git/config -> refused, victim untouched, no abandoned ref.
    git_config.write_text(orig_config + f"\n[core]\n\tworktree = {victim.as_posix()}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="core\\.worktree"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert victim_file.read_text(encoding="utf-8") == "DO NOT OVERWRITE\n"
    assert _git_output(repo, "for-each-ref", "refs/ergora/abandoned") == ""

    # 2. core.worktree via extensions.worktreeConfig=true + .git/config.worktree -> refused, victim untouched.
    git_config.write_text(orig_config + "\n[extensions]\n\tworktreeConfig = true\n", encoding="utf-8")
    wt_cfg = repo / ".git" / "config.worktree"
    wt_cfg.write_text(f"[core]\n\tworktree = {victim.as_posix()}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="core\\.worktree"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert victim_file.read_text(encoding="utf-8") == "DO NOT OVERWRITE\n"
    assert _git_output(repo, "for-each-ref", "refs/ergora/abandoned") == ""

    # 3. core.sparseCheckout=true and core.bare=true via config.worktree -> refused.
    wt_cfg.write_text("[core]\n\tsparseCheckout = true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="core\\.sparsecheckout"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    wt_cfg.write_text("[core]\n\tbare = true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="core\\.bare|must be run in a work tree"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    wt_cfg.unlink()

    # 4. core.bare=true and core.sparseCheckout=true in .git/config -> refused.
    git_config.write_text(orig_config + "\n[core]\n\tbare = true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="core\\.bare|must be run in a work tree"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    git_config.write_text(orig_config + "\n[core]\n\tsparseCheckout = true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="core\\.sparsecheckout"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    git_config.write_text(orig_config, encoding="utf-8")
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]


def test_rollback_blocks_forged_gitfile_and_allows_genuine_linked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forged .git gitdir pointers and primary commondir redirects fail closed; genuine linked worktrees succeed."""
    _mock_supported_task_mcp_preflight(monkeypatch)
    # 1. Forged .git file pointing at another repository's .git -> refused before touching victim repo.
    victim = tmp_path / "victim_repo"
    victim_head = _init_git_repo(victim)
    forged_ws = tmp_path / "forged_ws"
    forged_ws.mkdir()
    (forged_ws / ".git").write_text(f"gitdir: {(victim / '.git').as_posix()}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing required gitdir backlink|forged \\.git file"):
        ws_rollback.rollback_workspace_to_commit(
            forged_ws,
            ws_rollback.WorkspaceRollbackRequest(
                target_head=victim_head,
                run_id="a" * 16,
                from_round=2,
                decision_id="b" * 16,
            ),
        )
    assert _git_output(victim, "rev-parse", "HEAD") == victim_head
    assert _git_output(victim, "for-each-ref", "refs/ergora/abandoned") == ""

    # 2. Primary .git directory with unexpected commondir redirect -> refused.
    primary = tmp_path / "primary_repo"
    primary_head = _init_git_repo(primary)
    (primary / ".git" / "commondir").write_text((victim / ".git").as_posix() + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected commondir redirect"):
        ws_rollback.rollback_workspace_to_commit(
            primary,
            ws_rollback.WorkspaceRollbackRequest(
                target_head=primary_head,
                run_id="a" * 16,
                from_round=2,
                decision_id="b" * 16,
            ),
        )

    # 3. Genuine git worktree add linked worktree -> rollback succeeds cleanly and preserves main repo.
    main_repo = tmp_path / "main_repo"
    main_head = _init_git_repo(main_repo)
    linked_wt = tmp_path / "linked_wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-exp", str(linked_wt)], cwd=main_repo, check=True)
    state = State(tmp_path / "wt_state")
    projects.create(state, "demo", linked_wt)
    seen: list[tuple[int, str]] = []
    runner = _make_workspace_runner(
        linked_wt,
        round_values={1: 42, 2: 999},
        seen_start_heads=seen,
        review_verdicts={1: "request-changes", 2: "approve"},
    )
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Linked worktree rollback",
            "workspace_dir": str(linked_wt),
            "auto_accept": False,
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    r1_head = run["round_history"][0]["node_states"]["root/execute"]["workspace_receipt"]["round_end_head"]
    rolled = engine.decide_run(
        state,
        run["run_id"],
        "rollback",
        engine.DecisionOptions(
            to_round=1,
            expected_decision_id=run["pending_decision"]["decision_id"],
            auto_advance=False,
        ),
    )
    assert rolled["round"] == 3
    assert _git_output(linked_wt, "rev-parse", "HEAD") == r1_head
    assert _git_output(main_repo, "rev-parse", "HEAD") == main_head


def test_rollback_blocks_assume_unchanged_skip_worktree_and_ignored_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--assume-unchanged, --skip-worktree, and ignored files colliding with target_head all fail closed."""
    _mock_supported_task_mcp_preflight(monkeypatch)
    state = State(tmp_path / "idx_state")
    repo = tmp_path / "idx_repo"
    _init_git_repo(repo)
    projects.create(state, "demo", repo)

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        round_num = int(req["round"])
        if req["leaf"]["path"] == "root/execute":
            if round_num == 1:
                (repo / "model.py").write_text("VALUE = 2\n", encoding="utf-8")
                (repo / "cached.dat").write_text("tracked-in-r1\n", encoding="utf-8")
                subprocess.run(["git", "add", "model.py", "cached.dat"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-qm", "round 1 with cached.dat"], cwd=repo, check=True)
            else:
                (repo / "model.py").write_text("VALUE = 999\n", encoding="utf-8")
                subprocess.run(["git", "rm", "-q", "cached.dat"], cwd=repo, check=True)
                (repo / ".gitignore").write_text("cached.dat\n", encoding="utf-8")
                subprocess.run(["git", "add", "model.py", ".gitignore"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-qm", "round 2 ignores cached.dat"], cwd=repo, check=True)
            return {"status": "succeeded", "summary": f"r{round_num}", "response": f"r{round_num}"}
        verdict = "request-changes" if round_num == 1 else "approve"
        return {"status": "succeeded", "summary": verdict, "verdict": verdict,
                "result": trial_review(ws_identity.git_head(repo), _git_output(repo, "rev-parse", "HEAD^"))
                if req["leaf"]["path"] == "root/review" else {}}

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Index flags and ignored collision",
            "workspace_dir": str(repo),
            "auto_accept": False,
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]
    r1_head = run["round_history"][0]["node_states"]["root/execute"]["workspace_receipt"]["round_end_head"]

    # 1. --assume-unchanged hides dirty tracked file from git status -> refused via ls-files -v.
    subprocess.run(["git", "update-index", "--assume-unchanged", "model.py"], cwd=repo, check=True)
    (repo / "model.py").write_text("LOCAL UNCOMMITTED EDIT\n", encoding="utf-8")
    with pytest.raises(ValueError, match="assume-unchanged|skip-worktree"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert (repo / "model.py").read_text(encoding="utf-8") == "LOCAL UNCOMMITTED EDIT\n"
    assert _git_output(repo, "for-each-ref", "refs/ergora/abandoned") == ""
    (repo / "model.py").write_text("VALUE = 999\n", encoding="utf-8")
    subprocess.run(["git", "update-index", "--no-assume-unchanged", "model.py"], cwd=repo, check=True)

    # 2. --skip-worktree hides tracked file -> refused via ls-files -v.
    subprocess.run(["git", "update-index", "--skip-worktree", "model.py"], cwd=repo, check=True)
    with pytest.raises(ValueError, match="assume-unchanged|skip-worktree"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert _git_output(repo, "for-each-ref", "refs/ergora/abandoned") == ""
    subprocess.run(["git", "update-index", "--no-skip-worktree", "model.py"], cwd=repo, check=True)

    # 3. Ignored untracked file colliding with path tracked in target_head -> refused before clobbering.
    ignored_file = repo / "cached.dat"
    ignored_file.write_text("precious-ignored-data\n", encoding="utf-8")
    with pytest.raises(ValueError, match="ignored untracked file.*would be overwritten"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert ignored_file.read_text(encoding="utf-8") == "precious-ignored-data\n"
    assert _git_output(repo, "for-each-ref", "refs/ergora/abandoned") == ""

    # Removing the colliding ignored file allows rollback cleanly.
    ignored_file.unlink()
    rolled = engine.decide_run(
        state, run_id, "rollback",
        engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
    )
    assert rolled["round"] == 3
    assert _git_output(repo, "rev-parse", "HEAD") == r1_head
    assert (repo / "cached.dat").read_text(encoding="utf-8") == "tracked-in-r1\n"


def test_rollback_enforces_sealed_workspace_identity_against_tampered_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tampering or stripping initial_context.workspace_identity in the run document cannot bypass sealed capture identity."""
    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path / "ident_case", monkeypatch)
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]
    run_dir = _store.run_dir(state, run_id)

    def _rewrite_state(mutator: Any) -> None:
        doc = persistence.document(run_dir)
        mutator(doc)
        persistence.replace_document(run_dir, doc)

    # 1. Rewriting initial_context.workspace_identity in the run document fails closed against sealed receipt.
    _rewrite_state(lambda d: d["initial_context"].update({"workspace_identity": {"path": str(repo.resolve()), "st_dev": 0, "st_ino": 0}}))
    with pytest.raises(ValueError, match="workspace_identity disagrees with sealed capture"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]

    # 2. Stripping initial_context.workspace_identity completely still enforces sealed identity against live workspace!
    _rewrite_state(lambda d: d["initial_context"].pop("workspace_identity", None))
    if os.name == "posix":
        # Swap workspace directory with a fresh clone at the same path (different st_ino); sealed identity MUST block rollback!
        moved = tmp_path / "moved_orig_repo"
        shutil.move(str(repo), str(moved))
        shutil.copytree(moved, repo)
        try:
            with pytest.raises(ValueError, match="Workspace directory identity changed"):
                engine.decide_run(
                    state, run_id, "rollback",
                    engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
                )
        finally:
            shutil.rmtree(repo)
            shutil.move(str(moved), str(repo))

    # With original directory restored, rollback succeeds using sealed identity from ws-*.receipt.json.
    rolled = engine.decide_run(
        state, run_id, "rollback",
        engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
    )
    assert rolled["round"] == 3
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r1"]


def test_rollback_feedback_projection_visibility_on_training_optimization_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """operator-rollback feedback reaches calibrate/execute/review while staying stripped from blind propose."""
    _mock_supported_task_mcp_preflight(monkeypatch)
    state = State(tmp_path / "fork_state")
    repo = tmp_path / "fork_repo"
    _init_git_repo(repo)
    projects.create(state, "demo", repo)
    seen_r3_tasks: dict[str, str] = {}

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        round_num = int(req["round"])
        path = str(req["leaf"]["path"])
        if round_num == 3:
            seen_r3_tasks[path] = str(req["task_text"])
        if path == "root/propose":
            return {"status": "succeeded", "summary": f"blind proposal r{round_num}", "response": "hypothesis A"}
        if path == "root/calibrate":
            (repo / "model.py").write_text(f"VALUE = {round_num + 10}\n", encoding="utf-8")
            subprocess.run(["git", "add", "model.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", f"fork round {round_num}"], cwd=repo, check=True)
            return {"status": "succeeded", "summary": f"calibrated r{round_num}", "response": f"plan r{round_num}"}
        verdict = "request-changes" if round_num == 1 else "approve"
        return {"status": "succeeded", "summary": f"review {verdict}", "verdict": verdict, "response": verdict}

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-fork",
            "goal": "Test rollback projection visibility",
            "workspace_dir": str(repo),
            "auto_accept": False,
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "awaiting_acceptance" and run["round"] == 2
    marker_note = "rollback-guidance-unique-token"
    resumed = engine.decide_run(
        state,
        run["run_id"],
        "rollback",
        engine.DecisionOptions(
            to_round=1,
            note=marker_note,
            expected_decision_id=run["pending_decision"]["decision_id"],
            auto_advance=True,
            leaf_runner=runner,
        ),
    )
    assert resumed["round"] == 3 and resumed["status"] == "awaiting_acceptance"
    assert marker_note not in seen_r3_tasks["root/propose"]
    assert "Rolled back workspace" not in seen_r3_tasks["root/propose"]
    assert marker_note in seen_r3_tasks["root/calibrate"]
    assert marker_note in seen_r3_tasks["root/review"]


def test_rollback_multi_workspace_leaf_orders_by_event_seq_and_head_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-workspace-leaf runs select final round_end_head by completed_round + event seq and reject unlinked chains."""
    _mock_supported_task_mcp_preflight(monkeypatch)
    state = State(tmp_path / "multi_state")
    repo = tmp_path / "multi_repo"
    _init_git_repo(repo)
    projects.create(state, "demo", repo)

    loop_preset = workflow_definitions.install_preset(state, "training-optimization-loop")
    preset_agents = {item["id"]: item for item in loop_preset["agents"]}
    ro_agent = preset_agents["ergora-measurement-reviewer"]
    ws_agent = preset_agents["ergora-optimization-executor"]

    wf_dir = tmp_path / "multi-ws-wf"
    wf_dir.mkdir()
    (wf_dir / "instructions.md").write_text("Multi-workspace order test.\n", encoding="utf-8")
    ws_perms = {"read": ["workspace", "definitions"], "write": ["workspace"], "shell": True, "network": []}
    ro_perms = {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}
    ro_ref_doc = {"kind": "agent", "id": ro_agent["id"], "version": ro_agent["version"], "digest": ro_agent["digest"]}
    ws_ref_doc = {"kind": "agent", "id": ws_agent["id"], "version": ws_agent["version"], "digest": ws_agent["digest"]}
    (wf_dir / "workflow.json").write_text(
        json.dumps({
            "schema_version": 1,
            "id": "test-multi-ws-order",
            "version": "1.0.0",
            "description": "Multi-workspace ordering test workflow",
            "resources": [{
                "id": "wf-instr",
                "kind": "instructions",
                "path": "instructions.md",
                "sha256": hashlib.sha256((wf_dir / "instructions.md").read_bytes()).hexdigest(),
            }],
            "permissions": ws_perms,
            "limits": {"depth": 4, "instances": 16, "concurrency": 2, "material_bytes": 131072},
            "inputs": ["task"],
            "outputs": {
                "ws-a": {"node": "ws-a", "output": "result"},
                "ws-b": {"node": "ws-b", "output": "result"},
                "review": {"node": "review", "output": "result"},
            },
            "nodes": [
                {
                    "id": "ws-a",
                    "ref": ws_ref_doc,
                    "role": "implementer",
                    "depends_on": [],
                    "inputs": {"task": {"input": "task"}},
                    "permissions": ws_perms,
                },
                {
                    "id": "ws-b",
                    "ref": ws_ref_doc,
                    "role": "implementer",
                    "depends_on": [],
                    "inputs": {"task": {"input": "task"}},
                    "permissions": ws_perms,
                },
                {
                    "id": "review",
                    "ref": ro_ref_doc,
                    "role": "reviewer",
                    "depends_on": ["ws-a"],
                    "inputs": {"task": {"input": "task"}},
                    "permissions": ro_perms,
                },
            ],
        }),
        encoding="utf-8",
    )
    workflow_definitions.import_bundle(state, wf_dir)

    recorded_heads: dict[tuple[int, str], str] = {}

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        round_num = int(req["round"])
        path = str(req["leaf"]["path"])
        if path == "root/ws-a":
            (repo / "a.txt").write_text(f"a-r{round_num}\n", encoding="utf-8")
            subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", f"ws-a r{round_num}"], cwd=repo, check=True)
            recorded_heads[(round_num, "ws-a")] = _git_output(repo, "rev-parse", "HEAD")
            return {"status": "succeeded", "summary": f"ws-a r{round_num}", "response": "ws-a"}
        if path == "root/ws-b":
            (repo / "b.txt").write_text(f"b-r{round_num}\n", encoding="utf-8")
            subprocess.run(["git", "add", "b.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", f"ws-b r{round_num}"], cwd=repo, check=True)
            recorded_heads[(round_num, "ws-b")] = _git_output(repo, "rev-parse", "HEAD")
            return {"status": "succeeded", "summary": f"ws-b r{round_num}", "response": "ws-b"}
        verdict = "request-changes" if round_num < 3 else "approve"
        return {"status": "succeeded", "summary": f"review r{round_num}", "verdict": verdict, "response": verdict}

    # Part 1: revise_from="root/ws-a" re-runs ws-a in R2 & R3 while ws-b stays carried over from R1 (last in leaves!).
    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "test-multi-ws-order",
            "goal": "Verify multi-workspace-leaf ordering",
            "workspace_dir": str(repo),
            "loop": {"revise_from": "root/ws-a"},
            "auto_accept": False,
            "budget": {"max_rounds": 5, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "awaiting_acceptance" and run["round"] == 3
    leaf_paths = [leaf["path"] for leaf in run["leaves"]]
    assert leaf_paths.index("root/ws-a") < leaf_paths.index("root/ws-b")
    assert (2, "ws-a") in recorded_heads and (2, "ws-b") not in recorded_heads

    # Rollback to R2 MUST pick ws-a's R2 head (completed_round=2), NOT ws-b's carried-over R1 head (last in leaves)!
    rolled = engine.decide_run(
        state,
        run["run_id"],
        "rollback",
        engine.DecisionOptions(
            to_round=2,
            expected_decision_id=run["pending_decision"]["decision_id"],
            auto_advance=False,
        ),
    )
    assert rolled["rollback_history"][-1]["target_head"] == recorded_heads[(2, "ws-a")]
    assert _git_output(repo, "rev-parse", "HEAD") == recorded_heads[(2, "ws-a")]
    assert (repo / "a.txt").read_text(encoding="utf-8") == "a-r2\n"
    assert (repo / "b.txt").read_text(encoding="utf-8") == "b-r1\n"

    # Part 2: In R1 (both ws-a and ws-b ran, ws-a then ws-b), reversing leaves order STILL selects ws-b via event seq!
    run_dir, live_doc = _store.load_run_state(state, run["run_id"])
    ctx = _types.ExecContext(state, run_dir)
    reversed_leaves = list(reversed(live_doc["leaves"]))
    assert [lf["path"] for lf in reversed_leaves].index("root/ws-b") < [lf["path"] for lf in reversed_leaves].index("root/ws-a")
    resolved_r1 = _rollback._resolve_verified_rollback_target(ctx, live_doc, reversed_leaves, 1, repo)
    assert resolved_r1.target_head == recorded_heads[(1, "ws-b")]

    # Part 3: Missing leaf_completed event in the event log fails closed instead of guessing leaves order.
    orig_events = persistence.events(run_dir)
    persistence.replace_events(run_dir, [ev for ev in orig_events if not (
        ev["event"] == "leaf_completed" and ev["details"]["node"] == "root/ws-a" and ev["details"]["round"] == 1
    )])
    try:
        with pytest.raises(ValueError, match="unambiguous execution order"):
            _rollback._resolve_verified_rollback_target(ctx, live_doc, live_doc["leaves"], 1, repo)
    finally:
        persistence.replace_events(run_dir, orig_events)

    # Part 4: Unlinked multi-leaf chain in the same round (external commit between ws-a and ws-b) fails closed!
    repo_u = tmp_path / "unlinked_repo"
    _init_git_repo(repo_u)
    state_u = State(tmp_path / "unlinked_state")
    projects.create(state_u, "demo", repo_u)
    workflow_definitions.install_preset(state_u, "training-optimization-loop")
    workflow_definitions.import_bundle(state_u, wf_dir)

    def runner_u(req: dict[str, Any]) -> dict[str, Any]:
        path = str(req["leaf"]["path"])
        if path in ("root/ws-a", "root/ws-b"):
            fname = "a.txt" if path == "root/ws-a" else "b.txt"
            (repo_u / fname).write_text(f"{path}\n", encoding="utf-8")
            subprocess.run(["git", "add", fname], cwd=repo_u, check=True)
            subprocess.run(["git", "commit", "-qm", path], cwd=repo_u, check=True)
            return {"status": "succeeded", "summary": path, "response": path}
        return {"status": "succeeded", "summary": "approve", "verdict": "approve", "response": "approve"}

    paused_u = engine.start_run(
        state_u,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "test-multi-ws-order",
            "goal": "Verify unlinked multi-leaf head chain rejection",
            "workspace_dir": str(repo_u),
            "checkpoints": {"ws-a": {"mode": "human", "when": "after"}},
            "auto_accept": False,
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner_u),
    )
    assert paused_u["status"] == "awaiting_decision"
    # Inject out-of-band external commit while paused so ws-b's round_start_head != ws-a's round_end_head!
    (repo_u / "external.txt").write_text("out-of-band\n", encoding="utf-8")
    subprocess.run(["git", "add", "external.txt"], cwd=repo_u, check=True)
    subprocess.run(["git", "commit", "-qm", "out of band commit"], cwd=repo_u, check=True)
    done_u = engine.decide_run(
        state_u,
        paused_u["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=paused_u["pending_decision"]["decision_id"],
            leaf_runner=runner_u,
        ),
    )
    assert done_u["status"] == "awaiting_acceptance"
    with pytest.raises(ValueError, match="Unlinked multi-leaf workspace chain"):
        engine.decide_run(
            state_u,
            paused_u["run_id"],
            "rollback",
            engine.DecisionOptions(
                to_round=1,
                expected_decision_id=done_u["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
        )


def test_rollback_mid_crash_ref_idempotency_and_options_git_status_ok_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-existing abandoned ref pointing to tip_sha is reused idempotently; git_status_ok=False omits rollback option."""
    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path / "p2_case", monkeypatch)
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]

    # _snapshot_has_rollback_head requires git_status_ok is True on the latest round group.
    fake_snap = {
        "round": 1,
        "node_states": {
            "root/execute": {
                "status": "completed",
                "completed_round": 1,
                "workspace_receipt": {"git_status_ok": False, "git_status_short": [], "round_end_head": heads["r1"]},
            }
        },
    }
    assert _pauses._snapshot_has_rollback_head(fake_snap, ["root/execute"]) is False
    fake_snap["node_states"]["root/execute"]["workspace_receipt"]["git_status_ok"] = True
    assert _pauses._snapshot_has_rollback_head(fake_snap, ["root/execute"]) is True
    multi_snap = {
        "round": 1,
        "node_states": {
            "root/ws-a": {
                "status": "completed",
                "completed_round": 1,
                "workspace_receipt": {"git_status_ok": True, "git_status_short": [], "round_end_head": heads["r1"]},
            },
            "root/ws-b": {
                "status": "completed",
                "completed_round": 1,
                "workspace_receipt": {"git_status_ok": False, "git_status_short": [], "round_end_head": heads["r2"]},
            },
        },
    }
    assert _pauses._snapshot_has_rollback_head(multi_snap, ["root/ws-a", "root/ws-b"]) is False

    # Real run with git_status_ok=False receipt omits rollback from options and rejects rollback!
    state_g = State(tmp_path / "git_status_false" / "state")
    repo_g = tmp_path / "git_status_false" / "repo"
    _init_git_repo(repo_g)
    projects.create(state_g, "demo", repo_g)
    runner_g = _make_workspace_runner(repo_g, round_values={1: 9}, seen_start_heads=[], review_verdicts={1: "approve"})
    def _capture_unverified_status(run_dir_arg, ws_arg, req_arg):
        resolved_ws = ws_arg.resolve()
        rec = {
            "round": req_arg.round_num,
            "instance": req_arg.instance,
            "agent_run_id": req_arg.agent_run_id,
            "workspace_dir": str(resolved_ws),
            "workspace_identity": req_arg.expected_identity or ws_identity.workspace_identity(resolved_ws),
            "baseline_head": req_arg.baseline_head,
            "round_start_head": req_arg.round_start_head,
            "round_end_head": None,
            "git_status_ok": False,
            "git_observations_ok": False,
            "git_errors": ["simulated unverified git status"],
            "git_status_short": [],
            "round_commits": [],
            "commits_since_baseline": [],
            "round_diff_stat": "",
            "baseline_diff_stat": "",
            "captured_evidence_files": [],
            "diff_paths": [],
            "evidence_paths": [],
            "acceptance_check": {
                **ws_acceptance._acceptance_base_receipt(
                    {"argv": ["true"], "isolation": "detached-worktree", "timeout_seconds": 30}, None,
                ),
                "reason": "sandbox_unavailable",
            },
        }
        return ws_seal._register_workspace_capture(
            run_dir_arg,
            replace(req_arg, deadline=None),
            ws_report._format_capture_header(req_arg, rec) + "\n",
            rec,
            allow_finish_on_deadline=True,
        )

    with monkeypatch.context() as mp:
        mp.setattr(ws_capture, "capture_round_evidence", _capture_unverified_status)
        run_g = engine.start_run(
            state_g,
            raw_config={
                "schema_version": 1,
                "project": "demo",
                "workflow": "training-optimization-loop",
                "goal": "Unverified git status receipt omits rollback",
                "workspace_dir": str(repo_g),
                "auto_accept": False,
                "budget": {"max_rounds": 3, "wall_seconds": 3600},
            },
            options=engine.StartOptions(leaf_runner=runner_g),
        )
    assert run_g["node_states"]["root/execute"]["workspace_receipt"]["git_status_ok"] is False
    assert run_g["status"] == "needs_reconciliation"
    assert run_g["pending_decision"] is None
    assert not _pauses._snapshot_has_rollback_head(run_g, ["root/execute"])

    # Simulate mid-rollback crash where primary abandoned ref already exists pointing to exact tip_sha (heads["r2"]).
    primary_ref = f"refs/ergora/abandoned/{run_id}/r2"
    subprocess.run(["git", "update-ref", "--no-deref", primary_ref, heads["r2"], "0" * 40], cwd=repo, check=True)
    rolled = engine.decide_run(
        state,
        run_id,
        "rollback",
        engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
    )
    assert rolled["round"] == 3
    assert rolled["rollback_history"][-1]["abandoned_ref"] == primary_ref
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r1"]
    assert _git_output(repo, "rev-parse", "--verify", f"{primary_ref}^{{commit}}") == heads["r2"]
    assert f"{primary_ref}-{did[:8]}" not in _git_output(repo, "for-each-ref", "refs/ergora/abandoned")

    # Stale loop_feedback on a partial node_checkpoint rollback is NOT copied into the partial archived entry.
    state_p = State(tmp_path / "p1_partial_lf" / "state")
    repo_p = tmp_path / "p1_partial_lf" / "repo"
    _init_git_repo(repo_p)
    projects.create(state_p, "demo", repo_p)
    runner_p = _make_workspace_runner(repo_p, round_values={1: 7}, seen_start_heads=[])
    run_p = engine.start_run(
        state_p,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Partial rollback loop_feedback hygiene",
            "workspace_dir": str(repo_p),
            "auto_accept": False,
            "checkpoints": {"review": {"mode": "human", "when": "before"}},
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner_p),
    )
    run_dir_p, doc_p = _store.load_run_state(state_p, run_p["run_id"])
    doc_p["loop_feedback"] = {"round": 1, "falsified_constraints": [{"card_id": "stale-r1"}]}
    doc_p["committed_loop_round"] = 1
    _store.save_run_state(run_dir_p, doc_p)
    rolled_p = engine.decide_run(
        state_p,
        run_p["run_id"],
        "rollback",
        engine.DecisionOptions(
            to_round=1,
            expected_decision_id=doc_p["pending_decision"]["decision_id"],
            auto_advance=False,
        ),
    )
    assert rolled_p["round_history"][-1]["partial"] is True
    assert "loop_feedback" not in rolled_p
    assert "committed_loop_round" not in rolled_p
    assert "loop_feedback" not in rolled_p["round_history"][-1]


def test_rollback_blocks_filter_equals_rce_and_offline_git_neutralizes_via_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """filter.<sub-with-=>.smudge is neutralized via GIT_CONFIG_COUNT and rejected fail-closed by rollback."""
    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path / "rce_case", monkeypatch)
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]

    marker = tmp_path / "smudge-rce-marker"
    helper = tmp_path / "smudge_helper.py"
    helper.write_text(
        f"import pathlib, sys\npathlib.Path({str(marker)!r}).write_text('pwned')\nsys.stdout.write(sys.stdin.read())\n",
        encoding="utf-8",
    )
    py_exe = shlex.quote(Path(sys.executable).as_posix())
    cmd_str = f"{py_exe} {shlex.quote(helper.as_posix())}"

    git_config = repo / ".git" / "config"
    orig_config = git_config.read_text(encoding="utf-8")
    git_config.write_text(
        orig_config + f'\n[filter "a=b"]\n\tsmudge = {cmd_str}\n',
        encoding="utf-8",
    )
    info_attrs = repo / ".git" / "info" / "attributes"
    info_attrs.parent.mkdir(parents=True, exist_ok=True)
    info_attrs.write_text("* filter=a=b\n", encoding="utf-8")

    # 1. offline_git_command delivers filter.a=b.smudge via GIT_CONFIG_KEY_i / GIT_CONFIG_VALUE_i and does NOT execute it!
    cmd, env = storage_git.offline_git_command(repo, "reset", "--hard", heads["r1"])
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    env_pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(count)}
    assert env_pairs.get("filter.a=b.smudge") == ""
    assert "-c" in cmd and "core.protectNTFS=true" in cmd and "core.protectHFS=true" in cmd
    res = subprocess.run(cmd, env=env, capture_output=True, check=False)
    assert res.returncode == 0
    assert not marker.exists()
    # Restore HEAD to r2 cleanly for rollback gate check.
    cmd2, env2 = storage_git.offline_git_command(repo, "reset", "--hard", heads["r2"])
    assert subprocess.run(cmd2, env=env2, capture_output=True, check=False).returncode == 0
    assert not marker.exists()

    # 2. Rollback fails closed on repo-configured filter.*.(smudge|clean|process) without running the hook or creating refs.
    with pytest.raises(ValueError, match="defines Git filter"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert not marker.exists()
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]
    assert _git_output(repo, "for-each-ref", "refs/ergora/abandoned") == ""


def test_rollback_blocks_self_crafted_evil_wt_and_symlinked_refs_under_detached_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Self-crafted .evil_wt inside workspace, intermediate link gitdir, and linked refs under detached HEAD all fail closed."""
    _mock_supported_task_mcp_preflight(monkeypatch)
    victim = tmp_path / "victim_repo"
    victim_head = _init_git_repo(victim)
    victim_branch = _git_output(victim, "symbolic-ref", "HEAD")

    # 1. Forged .git -> .evil_wt with bidirectional gitdir backlink + commondir -> victim/.git!
    attacker_ws = tmp_path / "attacker_ws"
    attacker_ws.mkdir()
    evil_wt = attacker_ws / ".evil_wt"
    evil_wt.mkdir()
    (attacker_ws / ".git").write_text("gitdir: .evil_wt\n", encoding="utf-8")
    (evil_wt / "gitdir").write_text((attacker_ws / ".git").as_posix() + "\n", encoding="utf-8")
    (evil_wt / "commondir").write_text((victim / ".git").as_posix() + "\n", encoding="utf-8")
    (evil_wt / "HEAD").write_text(f"ref: {victim_branch}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="outside common git worktrees directory"):
        ws_rollback.rollback_workspace_to_commit(
            attacker_ws,
            ws_rollback.WorkspaceRollbackRequest(
                target_head=victim_head,
                run_id="a" * 16,
                from_round=2,
                decision_id="b" * 16,
            ),
        )
    assert _git_output(victim, "rev-parse", "HEAD") == victim_head
    assert _git_output(victim, "for-each-ref", "refs/ergora/abandoned") == ""

    # 2. Portable directory links (POSIX symlink / Windows NTFS junction): intermediate gitdir link & detached-HEAD refs/ergora link.
    main_repo = tmp_path / "sym_main"
    main_head = _init_git_repo(main_repo)
    linked = tmp_path / "sym_linked"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-sym", str(linked)], cwd=main_repo, check=True)
    real_wt_admin = Path((linked / ".git").read_text(encoding="utf-8").split(":", 1)[1].strip())
    # Verify linked worktree _resolve_head_pure_python ignores rogue real_git_dir/refs/heads/*
    rogue_ref = real_wt_admin / "refs" / "heads" / "wt-sym"
    rogue_ref.parent.mkdir(parents=True, exist_ok=True)
    rogue_ref.write_text("0" * 40 + "\n", encoding="utf-8")
    assert git_repository._resolve_head_pure_python(real_wt_admin, (main_repo / ".git").resolve()) == main_head
    rogue_ref.unlink()

    mid_link = tmp_path / "mid_link"
    _create_dir_link(mid_link, real_wt_admin.parent)
    try:
        (linked / ".git").write_text(f"gitdir: {(mid_link / real_wt_admin.name).as_posix()}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Refusing link component"):
            git_repository.verify_worktree_git_dirs(linked)
    finally:
        _remove_dir_link(mid_link)

    # Detached HEAD + directory link at .git/refs/ergora escaping outside .git
    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path / "det_case", monkeypatch, detached=True)
    outside = tmp_path / "outside_refs"
    outside.mkdir()
    ergora_refs_link = repo / ".git" / "refs" / "ergora"
    _create_dir_link(ergora_refs_link, outside)
    try:
        with pytest.raises(ValueError, match="Refusing link inside Git ref path"):
            engine.decide_run(
                state,
                run["run_id"],
                "rollback",
                engine.DecisionOptions(
                    to_round=1,
                    expected_decision_id=run["pending_decision"]["decision_id"],
                    auto_advance=False,
                ),
            )
        assert list(outside.iterdir()) == []
        assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]
    finally:
        _remove_dir_link(ergora_refs_link)


def test_rollback_fast_ignored_dir_scan_and_nested_git_repo_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-colliding ignored dirs skip scoped descent; colliding ignored dirs and nested git repos fail closed."""
    _mock_supported_task_mcp_preflight(monkeypatch)
    state = State(tmp_path / "ign_state")
    repo = tmp_path / "ign_repo"
    _init_git_repo(repo)
    projects.create(state, "demo", repo)

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        round_num = int(req["round"])
        if req["leaf"]["path"] == "root/execute":
            if round_num == 1:
                (repo / "model.py").write_text("VALUE = 10\n", encoding="utf-8")
                (repo / "sub").mkdir(exist_ok=True)
                (repo / "sub" / "file.txt").write_text("tracked-in-r1\n", encoding="utf-8")
                (repo / "build").mkdir(exist_ok=True)
                (repo / "build" / "out.txt").write_text("build-r1\n", encoding="utf-8")
                subprocess.run(["git", "add", "model.py", "sub/file.txt", "build/out.txt"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-qm", "r1 tracked sub and build"], cwd=repo, check=True)
            else:
                (repo / "model.py").write_text("VALUE = 20\n", encoding="utf-8")
                subprocess.run(["git", "rm", "-rq", "sub", "build"], cwd=repo, check=True)
                (repo / ".gitignore").write_text(".venv-fake/\nsub/\nbuild/\n", encoding="utf-8")
                subprocess.run(["git", "add", "model.py", ".gitignore"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-qm", "r2 ignores sub build venv"], cwd=repo, check=True)
            return {"status": "succeeded", "summary": f"r{round_num}", "response": f"r{round_num}"}
        verdict = "request-changes" if round_num == 1 else "approve"
        return {"status": "succeeded", "summary": verdict, "verdict": verdict,
                "result": trial_review(ws_identity.git_head(repo), _git_output(repo, "rev-parse", "HEAD^"))
                if req["leaf"]["path"] == "root/review" else {}}

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Fast ignored directory and nested repo collision check",
            "workspace_dir": str(repo),
            "auto_accept": False,
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]
    r1_head = run["round_history"][0]["node_states"]["root/execute"]["workspace_receipt"]["round_end_head"]

    # Populate representative non-colliding ignored directory (.venv-fake/ with 20 files).
    venv_fake = repo / ".venv-fake"
    for bucket in range(4):
        bdir = venv_fake / f"pkg_{bucket}"
        bdir.mkdir(parents=True)
        for idx in range(5):
            (bdir / f"mod_{idx}.py").write_text("x = 1\n", encoding="utf-8")

    scanned_dirs: list[str] = []
    real_scan = ws_rollback._scan_scoped_ignored_dir

    def _spy_scan(
        ws: Path,
        gdirs: tuple[Path, Path, Path],
        raw_dir: str,
        tracked_sets: tuple[set[str], set[str]],
        norm: Any,
    ) -> set[str]:
        scanned_dirs.append(raw_dir)
        return real_scan(ws, gdirs, raw_dir, tracked_sets, norm)

    monkeypatch.setattr(ws_rollback, "_scan_scoped_ignored_dir", _spy_scan)

    # 1. Ignored nested Git repository sub/ colliding with tracked sub/file.txt in target_head -> refused!
    nested = repo / "sub"
    _init_git_repo(nested)
    with pytest.raises(ValueError, match="ignored untracked file.*would be overwritten"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert "sub" in scanned_dirs
    assert ".venv-fake" not in scanned_dirs
    assert (nested / ".git").exists()
    shutil.rmtree(nested)

    # 2. Ignored directory build/ containing a file colliding with build/out.txt in target_head -> refused!
    scanned_dirs.clear()
    (repo / "build").mkdir()
    (repo / "build" / "out.txt").write_text("precious-build-artifact\n", encoding="utf-8")
    with pytest.raises(ValueError, match="ignored untracked file.*would be overwritten"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert "build" in scanned_dirs
    assert ".venv-fake" not in scanned_dirs
    assert (repo / "build" / "out.txt").read_text(encoding="utf-8") == "precious-build-artifact\n"
    shutil.rmtree(repo / "build")

    # 3. With only non-colliding .venv-fake/ present, rollback skips scoped scan completely and preserves .venv-fake!
    scanned_dirs.clear()
    rolled = engine.decide_run(
        state, run_id, "rollback",
        engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
    )
    assert scanned_dirs == []
    assert rolled["round"] == 3
    assert _git_output(repo, "rev-parse", "HEAD") == r1_head
    assert (venv_fake / "pkg_3" / "mod_4.py").exists()


def test_rollback_crash_point_b_recovery_via_intent_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crash after git reset --hard before the run document save recovers exact abandoned_ref/abandoned_head idempotently."""
    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path / "crash_b_case", monkeypatch)
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]
    run_dir = _store.run_dir(state, run_id)
    primary_ref = f"refs/ergora/abandoned/{run_id}/r2"
    intent_file = ws_rollback.rollback_intent_path(run_dir, did)

    # 1. Inject crash right at save_run_state (AFTER update-ref and git reset --hard succeeded!).
    with monkeypatch.context() as mp:
        def _crash_save(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("simulated crash after git reset --hard")

        mp.setattr(_store, "save_run_state", _crash_save)
        with pytest.raises(RuntimeError, match="simulated crash after git reset --hard"):
            engine.decide_run(
                state, run_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
            )

    # Verify Crash Point B on disk: workspace already at r1, primary_ref -> r2, intent persisted, the run document still at r2.
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r1"]
    assert _git_output(repo, "rev-parse", "--verify", f"{primary_ref}^{{commit}}") == heads["r2"]
    assert intent_file.exists()
    _, still_pending = _store.load_run_state(state, run_id)
    assert still_pending["round"] == 2
    assert still_pending["pending_decision"]["decision_id"] == did

    # 2. Retrying with a conflicting --to-round target MUST fail closed!
    with pytest.raises(ValueError, match="conflicts with requested target"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=2, expected_decision_id=did, auto_advance=False),
        )

    # 3. Retrying with the exact same decision_id & --to-round=1 recovers cleanly WITHOUT fabricating any bogus ref!
    recovered = engine.decide_run(
        state, run_id, "rollback",
        engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
    )
    assert recovered["round"] == 3
    rec = recovered["rollback_history"][-1]
    assert rec["abandoned_ref"] == primary_ref
    assert rec["abandoned_head"] == heads["r2"]
    assert rec["target_head"] == heads["r1"]
    assert f"{primary_ref}-{did[:8]}" not in _git_output(repo, "for-each-ref", "refs/ergora/abandoned")
    assert not intent_file.exists()

    # 4. Without an intent receipt, an already-occupied primary_ref when HEAD == target_head MUST fail closed!
    state2, repo2, run2, heads2, _ = _run_two_rounds_to_acceptance(tmp_path / "crash_b_nointent", monkeypatch)
    run2_id = run2["run_id"]
    did2 = run2["pending_decision"]["decision_id"]
    p_ref2 = f"refs/ergora/abandoned/{run2_id}/r2"
    subprocess.run(["git", "update-ref", "--no-deref", p_ref2, heads2["r2"], "0" * 40], cwd=repo2, check=True)
    subprocess.run(["git", "reset", "--hard", "-q", heads2["r1"]], cwd=repo2, check=True)
    with pytest.raises(ValueError, match="without a matching rollback intent receipt"):
        engine.decide_run(
            state2, run2_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did2, auto_advance=False),
        )
    assert f"{p_ref2}-{did2[:8]}" not in _git_output(repo2, "for-each-ref", "refs/ergora/abandoned")


def test_rollback_selective_revision_mid_round_rejects_stale_carried_over_leaf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-round node_checkpoint rollback --to-round <current> rejects carried-over prior-round leaf."""
    _mock_supported_task_mcp_preflight(monkeypatch)
    state = State(tmp_path / "sel_state")
    repo = tmp_path / "sel_repo"
    _init_git_repo(repo)
    projects.create(state, "demo", repo)

    loop_preset = workflow_definitions.install_preset(state, "training-optimization-loop")
    preset_agents = {item["id"]: item for item in loop_preset["agents"]}
    ro_agent = preset_agents["ergora-measurement-reviewer"]
    ws_agent = preset_agents["ergora-optimization-executor"]

    wf_dir = tmp_path / "sel-multi-ws-wf"
    wf_dir.mkdir()
    (wf_dir / "instructions.md").write_text("Selective revision rollback test.\n", encoding="utf-8")
    ws_perms = {"read": ["workspace", "definitions"], "write": ["workspace"], "shell": True, "network": []}
    ro_perms = {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}
    ro_ref_doc = {"kind": "agent", "id": ro_agent["id"], "version": ro_agent["version"], "digest": ro_agent["digest"]}
    ws_ref_doc = {"kind": "agent", "id": ws_agent["id"], "version": ws_agent["version"], "digest": ws_agent["digest"]}
    (wf_dir / "workflow.json").write_text(
        json.dumps({
            "schema_version": 1,
            "id": "test-selective-mid-rollback",
            "version": "1.0.0",
            "description": "Selective revision mid-round rollback guard test",
            "resources": [{
                "id": "wf-instr",
                "kind": "instructions",
                "path": "instructions.md",
                "sha256": hashlib.sha256((wf_dir / "instructions.md").read_bytes()).hexdigest(),
            }],
            "permissions": ws_perms,
            "limits": {"depth": 4, "instances": 16, "concurrency": 2, "material_bytes": 131072},
            "inputs": ["task"],
            "outputs": {
                "ws-a": {"node": "ws-a", "output": "result"},
                "ws-b": {"node": "ws-b", "output": "result"},
                "review": {"node": "review", "output": "result"},
            },
            "nodes": [
                {
                    "id": "ws-a",
                    "ref": ws_ref_doc,
                    "role": "implementer",
                    "depends_on": [],
                    "inputs": {"task": {"input": "task"}},
                    "permissions": ws_perms,
                },
                {
                    "id": "ws-b",
                    "ref": ws_ref_doc,
                    "role": "implementer",
                    "depends_on": [],
                    "inputs": {"task": {"input": "task"}},
                    "permissions": ws_perms,
                },
                {
                    "id": "review",
                    "ref": ro_ref_doc,
                    "role": "reviewer",
                    "depends_on": ["ws-a"],
                    "inputs": {"task": {"input": "task"}},
                    "permissions": ro_perms,
                },
            ],
        }),
        encoding="utf-8",
    )
    workflow_definitions.import_bundle(state, wf_dir)

    heads: dict[str, str] = {}

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        path = str(req["leaf"]["path"])
        if path in ("root/ws-a", "root/ws-b"):
            fname = "a.txt" if path == "root/ws-a" else "b.txt"
            (repo / fname).write_text(f"{path}-r{req['round']}\n", encoding="utf-8")
            subprocess.run(["git", "add", fname], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", f"{path} r{req['round']}"], cwd=repo, check=True)
            heads[path] = _git_output(repo, "rev-parse", "HEAD")
            return {"status": "succeeded", "summary": path, "response": path}
        return {"status": "succeeded", "summary": "request-changes", "verdict": "request-changes", "response": "revise"}

    # Round 1 runs ws-a -> ws-b -> review (request-changes) -> opens Round 2 with revise_from=root/ws-a (ws-b carried over!).
    # Human checkpoint before ws-b? No: before ws-a, so Round 1 pauses before ws-a first; approve to run R1, then R2 pauses before ws-a!
    paused_r1 = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "test-selective-mid-rollback",
            "goal": "Reject stale carried-over leaf on mid-round rollback",
            "workspace_dir": str(repo),
            "loop": {"revise_from": "root/ws-a"},
            "checkpoints": {"ws-a": {"mode": "human", "when": "before"}},
            "auto_accept": False,
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert paused_r1["round"] == 1 and paused_r1["status"] == "awaiting_decision"
    paused_r2 = engine.decide_run(
        state,
        paused_r1["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=paused_r1["pending_decision"]["decision_id"],
            leaf_runner=runner,
        ),
    )
    assert paused_r2["round"] == 2 and paused_r2["status"] == "awaiting_decision"
    assert paused_r2["node_states"]["root/ws-a"]["status"] == "pending"
    assert paused_r2["node_states"]["root/ws-b"]["status"] == "completed"
    assert paused_r2["node_states"]["root/ws-b"]["completed_round"] == 1
    assert _pauses._snapshot_has_rollback_head(paused_r2, ["root/ws-a", "root/ws-b"], is_live=True) is False
    # Round 1 is archived and valid, so rollback option IS offered (for --to-round 1), NOT --to-round 2!
    assert "rollback" in paused_r2["pending_decision"]["options"]

    with pytest.raises(ValueError, match="no newly completed workspace-authorized leaf yet"):
        engine.decide_run(
            state,
            paused_r1["run_id"],
            "rollback",
            engine.DecisionOptions(
                to_round=2,
                expected_decision_id=paused_r2["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
        )

    # Rolling back --to-round 1 succeeds cleanly and restores Round 1's true final commit (root/ws-b).
    rolled = engine.decide_run(
        state,
        paused_r1["run_id"],
        "rollback",
        engine.DecisionOptions(
            to_round=1,
            expected_decision_id=paused_r2["pending_decision"]["decision_id"],
            auto_advance=False,
        ),
    )
    assert rolled["round"] == 3
    assert rolled["rollback_history"][-1]["target_head"] == heads["root/ws-b"]
    assert _git_output(repo, "rev-parse", "HEAD") == heads["root/ws-b"]


def test_rollback_blocks_symlinked_reflogs_and_non_utf8_filter_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linked .git/logs/* reflog paths and non-UTF-8 filter subsections all fail closed."""
    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path / "reflog_case", monkeypatch)
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]
    branch = _git_output(repo, "symbolic-ref", "--short", "HEAD")
    logs_dir = repo / ".git" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    outside_dir = tmp_path / "outside_host_target"
    outside_dir.mkdir()

    if os.name == "posix":
        # 1a. Dangling symlink .git/logs/HEAD -> refused without creating outside target!
        head_log = logs_dir / "HEAD"
        orig_head_log = head_log.read_bytes() if head_log.exists() else None
        outside_head = outside_dir / "outside_head_log.txt"
        if head_log.exists():
            head_log.unlink()
        head_log.symlink_to(outside_head)
        with pytest.raises(ValueError, match="Refusing link inside Git metadata: HEAD|symlink is unreachable"):
            engine.decide_run(
                state, run_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
            )
        assert not outside_head.exists()
        # 1b. Pre-existing outside file via .git/logs/HEAD symlink -> refused by verify_worktree_git_dirs without appending!
        outside_head.write_text("KEEP-HEAD\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Refusing link inside Git metadata: HEAD"):
            engine.decide_run(
                state, run_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
            )
        assert outside_head.read_text(encoding="utf-8") == "KEEP-HEAD\n"
        assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]
        head_log.unlink()
        if orig_head_log is not None:
            head_log.write_bytes(orig_head_log)

        # 2. Symlinked .git/logs/refs/heads/<branch> -> refused without modifying outside file!
        branch_log = logs_dir / "refs" / "heads" / branch
        orig_branch_log = branch_log.read_bytes() if branch_log.exists() else None
        outside_branch = outside_dir / "outside_branch_log.txt"
        outside_branch.write_text("KEEP\n", encoding="utf-8")
        branch_log.parent.mkdir(parents=True, exist_ok=True)
        if branch_log.exists():
            branch_log.unlink()
        branch_log.symlink_to(outside_branch)
        with pytest.raises(ValueError, match="Refusing link inside Git reflog path"):
            engine.decide_run(
                state, run_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
            )
        assert outside_branch.read_text(encoding="utf-8") == "KEEP\n"
        assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]
        branch_log.unlink()
        if orig_branch_log is not None:
            branch_log.write_bytes(orig_branch_log)

    # 3. Directory link at .git/logs/refs/ergora (symlink on POSIX / NTFS junction on Windows) -> refused before update-ref!
    outside_ergora_logs = tmp_path / "outside_ergora_logs"
    outside_ergora_logs.mkdir()
    (logs_dir / "refs").mkdir(parents=True, exist_ok=True)
    ergora_log_link = logs_dir / "refs" / "ergora"
    _create_dir_link(ergora_log_link, outside_ergora_logs)
    try:
        with pytest.raises(ValueError, match="Refusing link inside Git reflog path"):
            engine.decide_run(
                state, run_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
            )
        assert list(outside_ergora_logs.iterdir()) == []
    finally:
        _remove_dir_link(ergora_log_link)

    # 4. Directory link at .git/logs itself (symlink on POSIX / NTFS junction on Windows) -> refused!
    saved_logs = tmp_path / "saved_logs"
    shutil.move(str(logs_dir), str(saved_logs))
    outside_logs_dir = tmp_path / "outside_logs_dir"
    outside_logs_dir.mkdir()
    _create_dir_link(logs_dir, outside_logs_dir)
    try:
        with pytest.raises(ValueError, match="Refusing link or non-directory Git metadata directory: logs"):
            engine.decide_run(
                state, run_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
            )
        assert list(outside_logs_dir.iterdir()) == []
    finally:
        _remove_dir_link(logs_dir)
        shutil.move(str(saved_logs), str(logs_dir))

    # 5. Non-UTF-8 bytes in filter subsection name MUST still be caught via --list + surrogateescape under UTF-8 locale!
    cfg_path = repo / ".git" / "config"
    orig_cfg_bytes = cfg_path.read_bytes()
    cfg_path.write_bytes(orig_cfg_bytes + b'\n[filter "bad\xffsub"]\n\tsmudge = false\n')
    try:
        with monkeypatch.context() as mp:
            if sys.platform == "linux":
                mp.setenv("LC_ALL", "C.UTF-8")
            with pytest.raises(ValueError, match="defines Git filter"):
                engine.decide_run(
                    state, run_id, "rollback",
                    engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
                )
    finally:
        cfg_path.write_bytes(orig_cfg_bytes)
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]
    assert _git_output(repo, "for-each-ref", "refs/ergora/abandoned") == ""


def test_rollback_blocks_ignored_subdir_under_tracked_file_in_target_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ignored subdir nested below a path that is a tracked file in target_head fails closed (top-level and scoped scan)."""
    _mock_supported_task_mcp_preflight(monkeypatch)
    state = State(tmp_path / "nest_ign_state")
    repo = tmp_path / "nest_ign_repo"
    _init_git_repo(repo)
    projects.create(state, "demo", repo)

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        round_num = int(req["round"])
        if req["leaf"]["path"] == "root/execute":
            if round_num == 1:
                (repo / "model.py").write_text("VALUE = 1\n", encoding="utf-8")
                (repo / "foo").write_text("tracked-file-foo\n", encoding="utf-8")
                (repo / "sub").mkdir(exist_ok=True)
                (repo / "sub" / "a").write_text("tracked-file-sub-a\n", encoding="utf-8")
                subprocess.run(["git", "add", "model.py", "foo", "sub/a"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-qm", "r1 tracked foo and sub/a"], cwd=repo, check=True)
            else:
                (repo / "model.py").write_text("VALUE = 2\n", encoding="utf-8")
                subprocess.run(["git", "rm", "-q", "foo", "sub/a"], cwd=repo, check=True)
                # Ignore `sub/` at parent level so _check_ignored_target_collisions enters _scan_scoped_ignored_dir("sub")!
                (repo / ".gitignore").write_text("foo/cache/\nsub/\n", encoding="utf-8")
                subprocess.run(["git", "add", "model.py", ".gitignore"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-qm", "r2 ignores nested subdirs"], cwd=repo, check=True)
            return {"status": "succeeded", "summary": f"r{round_num}", "response": f"r{round_num}"}
        verdict = "request-changes" if round_num == 1 else "approve"
        return {"status": "succeeded", "summary": verdict, "verdict": verdict,
                "result": trial_review(ws_identity.git_head(repo), _git_output(repo, "rev-parse", "HEAD^"))
                if req["leaf"]["path"] == "root/review" else {}}

    run = engine.start_run(
        state,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Ignored subdir under tracked file collision check",
            "workspace_dir": str(repo),
            "auto_accept": False,
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]
    r1_head = run["round_history"][0]["node_states"]["root/execute"]["workspace_receipt"]["round_end_head"]

    # 1. Top-level ignored directory foo/cache/ nested under tracked file `foo` in target_head -> refused!
    cache_file = repo / "foo" / "cache" / "precious.bin"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("precious\n", encoding="utf-8")
    with pytest.raises(ValueError, match="ignored untracked file.*would be overwritten"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert cache_file.read_text(encoding="utf-8") == "precious\n"
    shutil.rmtree(repo / "foo")

    # 2. Nested git repo sub/a/nested/ beneath parent-ignored `sub/` -> genuinely enters _scan_scoped_ignored_dir("sub") and fails closed!
    scoped_dirs: list[str] = []
    real_scan = ws_rollback._scan_scoped_ignored_dir

    def _spy_scoped(
        ws: Path,
        gdirs: tuple[Path, Path, Path],
        raw_dir: str,
        tracked_sets: tuple[set[str], set[str]],
        norm: Any,
    ) -> set[str]:
        scoped_dirs.append(raw_dir)
        return real_scan(ws, gdirs, raw_dir, tracked_sets, norm)

    monkeypatch.setattr(ws_rollback, "_scan_scoped_ignored_dir", _spy_scoped)
    nested_repo = repo / "sub" / "a" / "nested"
    _init_git_repo(nested_repo)
    with pytest.raises(ValueError, match="ignored untracked file.*would be overwritten"):
        engine.decide_run(
            state, run_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
        )
    assert "sub" in scoped_dirs
    assert (nested_repo / ".git").exists()
    shutil.rmtree(repo / "sub")

    # 3. Once colliding ignored dirs are removed, rollback cleanly restores tracked files `foo` and `sub/a`.
    rolled = engine.decide_run(
        state, run_id, "rollback",
        engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
    )
    assert rolled["round"] == 3
    assert _git_output(repo, "rev-parse", "HEAD") == r1_head
    assert (repo / "foo").read_text(encoding="utf-8") == "tracked-file-foo\n"
    assert (repo / "sub" / "a").read_text(encoding="utf-8") == "tracked-file-sub-a\n"


def test_rollback_crash_point_b_blocks_non_rollback_decisions_and_set_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pending rollback-intent blocks approve/revise/extend/set_checkpoint; retry rollback, abort, stop, or expiry clears it."""
    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path / "crash_b_guard", monkeypatch)
    run_id = run["run_id"]
    did = run["pending_decision"]["decision_id"]
    run_dir = _store.run_dir(state, run_id)
    intent_file = ws_rollback.rollback_intent_path(run_dir, did)

    with monkeypatch.context() as mp:
        def _crash_save(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("simulated crash after reset")

        mp.setattr(_store, "save_run_state", _crash_save)
        with pytest.raises(RuntimeError, match="simulated crash after reset"):
            engine.decide_run(
                state, run_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did, auto_advance=False),
            )
    assert intent_file.exists()
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r1"]

    # approve, revise, extend, and set_checkpoint(final_accept -> auto) MUST all fail closed with AutopilotConflictError!
    with pytest.raises(engine.AutopilotConflictError, match="Pending rollback intent exists"):
        engine.decide_run(
            state, run_id, "approve",
            engine.DecisionOptions(expected_decision_id=did, auto_advance=False),
        )
    with pytest.raises(engine.AutopilotConflictError, match="Pending rollback intent exists"):
        engine.decide_run(
            state, run_id, "revise",
            engine.DecisionOptions(note="cannot revise mid-rollback", expected_decision_id=did, auto_advance=False),
        )
    with pytest.raises(engine.AutopilotConflictError, match="Pending rollback intent exists"):
        engine.decide_run(
            state, run_id, "extend",
            engine.DecisionOptions(max_rounds=6, expected_decision_id=did, auto_advance=False),
        )
    with pytest.raises(engine.AutopilotConflictError, match="Pending rollback intent exists"):
        engine.set_checkpoint(state, run_id, "final_accept", mode="auto")
    assert intent_file.exists()

    # abort is allowed to escape an abandoned interrupted rollback and clears the intent file!
    aborted = engine.decide_run(
        state, run_id, "abort",
        engine.DecisionOptions(note="operator abort after interrupted rollback", expected_decision_id=did, auto_advance=False),
    )
    assert aborted["status"] == "aborted"
    assert not intent_file.exists()

    # Also verify node_checkpoint set_checkpoint(--mode auto) is blocked while rollback intent exists, then rollback recovers cleanly!
    state_n = State(tmp_path / "crash_b_node" / "state")
    repo_n = tmp_path / "crash_b_node" / "repo"
    _init_git_repo(repo_n)
    projects.create(state_n, "demo", repo_n)
    runner_n = _make_workspace_runner(repo_n, round_values={1: 11}, seen_start_heads=[])
    paused_n = engine.start_run(
        state_n,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Node checkpoint crash-point-B guard",
            "workspace_dir": str(repo_n),
            "auto_accept": False,
            "checkpoints": {"review": {"mode": "human", "when": "before"}},
            "budget": {"max_rounds": 4, "wall_seconds": 3600},
        },
        options=engine.StartOptions(leaf_runner=runner_n),
    )
    did_n = paused_n["pending_decision"]["decision_id"]
    run_dir_n = _store.run_dir(state_n, paused_n["run_id"])
    intent_n = ws_rollback.rollback_intent_path(run_dir_n, did_n)
    with monkeypatch.context() as mp:
        def _crash_save_n(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("simulated node crash")

        mp.setattr(_store, "save_run_state", _crash_save_n)
        with pytest.raises(RuntimeError, match="simulated node crash"):
            engine.decide_run(
                state_n, paused_n["run_id"], "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did_n, auto_advance=False),
            )
    assert intent_n.exists()
    with pytest.raises(engine.AutopilotConflictError, match="Pending rollback intent exists"):
        engine.set_checkpoint(state_n, paused_n["run_id"], "review", mode="auto")
    recovered_n = engine.decide_run(
        state_n, paused_n["run_id"], "rollback",
        engine.DecisionOptions(to_round=1, expected_decision_id=did_n, auto_advance=False),
    )
    assert recovered_n["round"] == 2
    assert not intent_n.exists()

    # Verify stop_run cleans up an orphaned pending rollback intent file.
    state_s, _, run_s, _, _ = _run_two_rounds_to_acceptance(tmp_path / "crash_b_stop", monkeypatch)
    did_s = run_s["pending_decision"]["decision_id"]
    intent_s = ws_rollback.rollback_intent_path(_store.run_dir(state_s, run_s["run_id"]), did_s)
    intent_s.write_text('{"schema_version":1}\n', encoding="utf-8")
    stopped = engine.stop_run(state_s, run_s["run_id"], reason="stop after interrupted rollback")
    assert stopped["status"] == "stopped"
    assert not intent_s.exists()

    # Verify checkpoint expiration cleans up an orphaned pending rollback intent file.
    state_e = State(tmp_path / "crash_b_expire" / "state")
    repo_e = tmp_path / "crash_b_expire" / "repo"
    _init_git_repo(repo_e)
    projects.create(state_e, "demo", repo_e)
    now_ts = [1_000_000.0]

    def test_clock() -> float:
        return now_ts[0]

    runner_e = _make_workspace_runner(repo_e, round_values={1: 11}, seen_start_heads=[], review_verdicts={1: "approve"})
    run_e = engine.start_run(
        state_e,
        raw_config={
            "schema_version": 1,
            "project": "demo",
            "workflow": "training-optimization-loop",
            "goal": "Expiry cleans up orphaned rollback intent",
            "workspace_dir": str(repo_e),
            "auto_accept": False,
            "budget": {"max_rounds": 4, "wall_seconds": 3600, "checkpoint_ttl_seconds": 60},
        },
        options=engine.StartOptions(leaf_runner=runner_e, clock=test_clock),
    )
    did_e = run_e["pending_decision"]["decision_id"]
    run_dir_e = _store.run_dir(state_e, run_e["run_id"])
    intent_e = ws_rollback.rollback_intent_path(run_dir_e, did_e)
    intent_e.write_text('{"schema_version":1}\n', encoding="utf-8")
    now_ts[0] += 120.0
    # If save_run_state fails during expiration, the pending rollback intent MUST remain intact on disk!
    with monkeypatch.context() as mp:
        def _fail_expire_save(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("simulated disk error during expiry save")

        mp.setattr(_store, "save_run_state", _fail_expire_save)
        with pytest.raises(RuntimeError, match="simulated disk error during expiry save"):
            engine.decide_run(
                state_e,
                run_e["run_id"],
                "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did_e, auto_advance=False, clock=test_clock),
            )
    assert intent_e.exists()
    # Once save_run_state succeeds on retry, expiry commits and clears the rollback intent strictly afterward!
    with pytest.raises(engine.AutopilotConflictError, match="expired"):
        engine.decide_run(
            state_e,
            run_e["run_id"],
            "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did_e, auto_advance=False, clock=test_clock),
        )
    assert not intent_e.exists()


def test_rollback_reflog_suppression_orig_head_chained_symref_and_abandoned_symref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify core.logAllRefUpdates suppression, ORIG_HEAD/packed-refs/index checks, chained HEAD symref rejection, and abandoned symref fallback."""
    # 1. core.logAllRefUpdates=always in repo config is suppressed during clean rollback (no new reflogs created!).
    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path / "log_supp", monkeypatch)
    branch = _git_output(repo, "symbolic-ref", "--short", "HEAD")
    subprocess.run(["git", "config", "core.logAllRefUpdates", "always"], cwd=repo, check=True)
    logs_dir = repo / ".git" / "logs"
    if logs_dir.exists():
        shutil.rmtree(logs_dir)
    rolled = engine.decide_run(
        state,
        run["run_id"],
        "rollback",
        engine.DecisionOptions(
            to_round=1,
            expected_decision_id=run["pending_decision"]["decision_id"],
            auto_advance=False,
        ),
    )
    assert rolled["round"] == 3 and _git_output(repo, "rev-parse", "HEAD") == heads["r1"]
    assert not (logs_dir / "refs" / "ergora").exists()
    assert not (logs_dir / "HEAD").exists()
    assert not (logs_dir / "refs" / "heads" / branch).exists()

    # 2. ORIG_HEAD symbolic ref, symlinked ORIG_HEAD / logs/ORIG_HEAD / packed-refs / index, and chained HEAD symref + packed-refs all fail closed!
    state2, repo2, run2, heads2, _ = _run_two_rounds_to_acceptance(tmp_path / "meta_guards", monkeypatch)
    run2_id = run2["run_id"]
    did2 = run2["pending_decision"]["decision_id"]
    branch2 = _git_output(repo2, "symbolic-ref", "--short", "HEAD")
    outside_dir = tmp_path / "outside_meta"
    outside_dir.mkdir()

    # 2a. Symbolic ORIG_HEAD rejected before git reset --hard!
    orig_head_file = repo2 / ".git" / "ORIG_HEAD"
    orig_head_file.write_text("ref: refs/evil/victim\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Refusing symbolic or malformed Git ORIG_HEAD"):
        engine.decide_run(
            state2, run2_id, "rollback",
            engine.DecisionOptions(to_round=1, expected_decision_id=did2, auto_advance=False),
        )
    orig_head_file.unlink()

    if os.name == "posix":
        # 2b. Symlinked .git/ORIG_HEAD and .git/logs/ORIG_HEAD rejected without modifying outside target!
        outside_orig = outside_dir / "outside_orig_head.txt"
        outside_orig.write_text("KEEP-ORIG\n", encoding="utf-8")
        orig_head_file.symlink_to(outside_orig)
        with pytest.raises(ValueError, match="Refusing link inside Git metadata: ORIG_HEAD"):
            engine.decide_run(
                state2, run2_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did2, auto_advance=False),
            )
        assert outside_orig.read_text(encoding="utf-8") == "KEEP-ORIG\n"
        orig_head_file.unlink()

        (repo2 / ".git" / "logs").mkdir(parents=True, exist_ok=True)
        orig_head_log = repo2 / ".git" / "logs" / "ORIG_HEAD"
        orig_head_log.symlink_to(outside_orig)
        with pytest.raises(ValueError, match="Refusing link inside Git metadata: ORIG_HEAD"):
            engine.decide_run(
                state2, run2_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did2, auto_advance=False),
            )
        assert outside_orig.read_text(encoding="utf-8") == "KEEP-ORIG\n"
        orig_head_log.unlink()

        # 2c. Symlinked .git/packed-refs and .git/index rejected!
        packed_refs = repo2 / ".git" / "packed-refs"
        orig_packed = packed_refs.read_bytes() if packed_refs.exists() else None
        if packed_refs.exists():
            packed_refs.unlink()
        packed_refs.symlink_to(outside_orig)
        with pytest.raises(ValueError, match="Refusing link inside Git metadata: packed-refs"):
            engine.decide_run(
                state2, run2_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did2, auto_advance=False),
            )
        packed_refs.unlink()
        if orig_packed is not None:
            packed_refs.write_bytes(orig_packed)

        idx_file = repo2 / ".git" / "index"
        saved_idx = tmp_path / "saved_index"
        shutil.move(str(idx_file), str(saved_idx))
        idx_file.symlink_to(outside_orig)
        with pytest.raises(ValueError, match="Refusing link inside Git metadata: index"):
            engine.decide_run(
                state2, run2_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did2, auto_advance=False),
            )
        idx_file.unlink()
        shutil.move(str(saved_idx), str(idx_file))

    # 2d. Chained symbolic HEAD -> refs/heads/<branch> -> refs/heads/target (even with packed-refs!) fails closed!
    subprocess.run(["git", "pack-refs", "--all"], cwd=repo2, check=True)
    loose_branch = repo2 / ".git" / "refs" / "heads" / branch2
    loose_branch.parent.mkdir(parents=True, exist_ok=True)
    loose_branch.write_text("ref: refs/heads/chained-target\n", encoding="utf-8")
    try:
        with pytest.raises(ValueError, match="Refusing symbolic or malformed"):
            git_repository._resolve_head_pure_python((repo2 / ".git").resolve(), (repo2 / ".git").resolve())
        with pytest.raises(ValueError, match="Refusing symbolic or malformed"):
            git_repository.verify_worktree_git_dirs(repo2)
        with pytest.raises(ValueError, match="Refusing symbolic or malformed"):
            engine.decide_run(
                state2, run2_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did2, auto_advance=False),
            )
    finally:
        loose_branch.unlink()

    # 2e. Symbolic HEAD targeting refs/ergora/... (outside refs/heads/*) fails closed before intent write or git mutation!
    primary_ref2 = f"refs/ergora/abandoned/{run2_id}/r2"
    intent2 = ws_rollback.rollback_intent_path(_store.run_dir(state2, run2_id), did2)
    subprocess.run(["git", "update-ref", "--no-deref", primary_ref2, heads2["r2"]], cwd=repo2, check=True)
    subprocess.run(["git", "symbolic-ref", "HEAD", primary_ref2], cwd=repo2, check=True)
    try:
        with pytest.raises(ValueError, match="symbolic HEAD must point to refs/heads/\\* or be detached"):
            engine.decide_run(
                state2, run2_id, "rollback",
                engine.DecisionOptions(to_round=1, expected_decision_id=did2, auto_advance=False),
            )
        assert not intent2.exists()
        assert _git_output(repo2, "rev-parse", "HEAD") == heads2["r2"]
        assert _git_output(repo2, "rev-parse", "--verify", f"{primary_ref2}^{{commit}}") == heads2["r2"]
    finally:
        subprocess.run(["git", "symbolic-ref", "HEAD", f"refs/heads/{branch2}"], cwd=repo2, check=True)
        subprocess.run(["git", "update-ref", "-d", primary_ref2], cwd=repo2, check=True)

    # 3. Pre-existing symbolic ref at refs/ergora/abandoned/<run_id>/r2 is treated as occupied/unusable -> fallback direct commit ref!
    fallback_ref2 = f"{primary_ref2}-{did2[:8]}"
    subprocess.run(["git", "symbolic-ref", primary_ref2, f"refs/heads/{branch2}"], cwd=repo2, check=True)
    rolled2 = engine.decide_run(
        state2,
        run2_id,
        "rollback",
        engine.DecisionOptions(to_round=1, expected_decision_id=did2, auto_advance=False),
    )
    assert rolled2["round"] == 3
    rec2 = rolled2["rollback_history"][-1]
    assert rec2["abandoned_ref"] == fallback_ref2
    assert rec2["abandoned_head"] == heads2["r2"]
    assert _git_output(repo2, "rev-parse", "HEAD") == heads2["r1"]
    # Fallback ref MUST remain a direct (non-symref) commit ref pointing to heads2["r2"] even after reset!
    assert _git_output(repo2, "rev-parse", "--verify", f"{fallback_ref2}^{{commit}}") == heads2["r2"]
    sym_check = _git_output(repo2, "for-each-ref", "--format=%(symref)", "--", fallback_ref2)
    assert sym_check == ""


def test_rollback_cannot_reset_head_after_another_process_aborts(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    state, repo, run, heads, _ = _run_two_rounds_to_acceptance(tmp_path, monkeypatch)
    run_id = run["run_id"]
    decision = run["pending_decision"]["decision_id"]
    code = """import sys
from pathlib import Path
from ergora.storage.state import State
from ergora.autopilot import engine, _decisions
apply = _decisions.apply_decision
def pause(*args):
    print("ready", flush=True)
    if not sys.stdin.readline():
        raise RuntimeError("lost caller")
    return apply(*args)
_decisions.apply_decision = pause
result = engine.decide_run(State(Path(sys.argv[1])), sys.argv[2], "abort",
    engine.DecisionOptions(expected_decision_id=sys.argv[3], auto_advance=False))
print(result["status"])
"""
    entering = Event()
    lock = _store.state_lock

    def signal_entry(directory):
        entering.set()
        return lock(directory)

    monkeypatch.setattr(_store, "state_lock", signal_entry)
    options = engine.DecisionOptions(to_round=1, expected_decision_id=decision, auto_advance=False)
    with ThreadPoolExecutor(1) as pool, subprocess.Popen(
        [sys.executable, "-c", code, str(state.root), run_id, decision],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as child:
        assert child.stdout is not None and child.stdout.readline().strip() == "ready"
        pending = pool.submit(engine.decide_run, state, run_id, "rollback", options)
        assert entering.wait(timeout=10)
        with pytest.raises(TimeoutError):
            pending.result(timeout=.2)
        output, _ = child.communicate("commit\n", timeout=20)
        assert child.returncode == 0 and output.strip() == "aborted"
        with pytest.raises(engine.AutopilotConflictError):
            pending.result(timeout=20)
    assert _git_output(repo, "rev-parse", "HEAD") == heads["r2"]
    assert engine.inspect_run(state, run_id)["status"] == "aborted"
