"""TDD contract tests for W20-1 host-level historical checkpoint rollback."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fixtures.autopilot_support import install_training_dag

from ergora.agents import mcp as task_mcp
from ergora.agents.backend_adapters import antigravity as antigravity_adapter
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.autopilot import _checkpoints, _events, _store, _workspace, engine, handoff, observer_input
from ergora.configuration import projects
from ergora.definitions import workflows as workflow_definitions
from ergora.interfaces.cli import main as cli_main
from ergora.interfaces.cli import parser as build_parser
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
    req = _checkpoints.DecisionRequest.normalized("rollback", opts)
    assert req.action == "rollback"
    assert req.to_round == 1
    assert req.note == "revert regression"
    assert req.carryover_blockers == ()

    # Missing, non-positive, or bool to_round must fail closed on action='rollback'.
    for bad_round in (None, 0, -1, True):
        with pytest.raises(ValueError, match="to_round|--to-round"):
            _checkpoints.DecisionRequest.normalized(
                "rollback", engine.DecisionOptions(to_round=bad_round),  # type: ignore[arg-type]
            )

    # to_round is forbidden for all non-rollback actions.
    for other_action in ("approve", "revise", "abort", "extend"):
        extra: dict[str, Any] = {"max_rounds": 5} if other_action == "extend" else {}
        with pytest.raises(ValueError, match="to_round"):
            _checkpoints.DecisionRequest.normalized(
                other_action, engine.DecisionOptions(to_round=1, **extra),
            )

    # wall_seconds, max_rounds, and carryover_blockers are forbidden on action='rollback'.
    with pytest.raises(ValueError, match="wall_seconds|max_rounds"):
        _checkpoints.DecisionRequest.normalized(
            "rollback", engine.DecisionOptions(to_round=1, max_rounds=5),
        )
    with pytest.raises(ValueError, match="wall_seconds|max_rounds"):
        _checkpoints.DecisionRequest.normalized(
            "rollback", engine.DecisionOptions(to_round=1, wall_seconds=600),
        )
    with pytest.raises(ValueError, match="carryover_blockers"):
        _checkpoints.DecisionRequest.normalized(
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
        _checkpoints.DecisionRequest.normalized(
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
            "response": f"round {round_num} verdict={verdict}",
        }

    return runner


def _run_two_rounds_to_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_rounds: int = 4,
    human_gates: tuple[str, ...] = (),
) -> tuple[State, Path, dict[str, Any], dict[str, str], list[tuple[int, str]]]:
    _mock_supported_task_mcp_preflight(monkeypatch)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    baseline_head = _init_git_repo(repo)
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
    assert rolled["loop_feedback"]["falsified_constraints"][0]["card_id"] == "c-r2"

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
    assert inspected["resource_meter"]["completed_leaves"] == 6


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
    """Tampered state.json/round_history round_end_head, tampered sidecar, tampered artifact, or non-commit OID all fail closed."""
    # Case A: Forged round_end_head in archived round blob (even with recomputed blob_sha256 + state_sha256!).
    state_a, repo_a, run_a, heads_a, _ = _run_two_rounds_to_acceptance(tmp_path / "tamper_state", monkeypatch)
    run_dir_a = _store.run_dir(state_a, run_a["run_id"])
    did_a = run_a["pending_decision"]["decision_id"]
    state_doc_a = json.loads((run_dir_a / "state.json").read_text(encoding="utf-8"))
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
    body_a = {k: v for k, v in state_doc_a.items() if k != "state_sha256"}
    state_doc_a["state_sha256"] = canonical_sha256(body_a)
    (run_dir_a / "state.json").write_bytes(canonical_json_bytes(state_doc_a) + b"\n")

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

    # Case D: Non-commit OID (tree OID) directly rejected by _workspace.rollback_workspace_to_commit.
    tree_oid = _git_output(repo_c, "rev-parse", "HEAD^{tree}")
    with pytest.raises(ValueError, match="does not exist in workspace repository|not a commit"):
        _workspace.rollback_workspace_to_commit(
            repo_c,
            _workspace.WorkspaceRollbackRequest(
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
        mp.setattr(_checkpoints, "verify_benchmark_history", lambda *_a, **_kw: None)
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
        options=engine.StartOptions(),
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
    with _workspace.workspace_lock(repo_lock_case), pytest.raises(engine.AutopilotConflictError, match="locked|already owned"):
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
    assert run_unborn["status"] == "awaiting_acceptance"
    assert run_unborn["node_states"]["root/execute"]["workspace_receipt"]["round_end_head"] is None
    with pytest.raises(ValueError, match="missing or invalid verified round_end_head"):
        engine.decide_run(
            state_unborn,
            run_unborn["run_id"],
            "rollback",
            engine.DecisionOptions(
                to_round=1,
                expected_decision_id=run_unborn["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace-task-mcp requires Linux")
def test_rollback_native_run_passes_observer_input_and_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native workspace run rolled back from a mid-round node_checkpoint passes observer_input.read() and handoff creation."""
    state = State(tmp_path / "native_state")
    repo = tmp_path / "native_repo"
    _init_git_repo(repo)
    projects.create(state, "demo", repo)
    exec_calls = [0]

    def stub_agy_cmd(_self: Any, request: Any) -> tuple[list[str], str]:
        cid = "conv-rollback-native"
        if request.role == "reviewer":
            verdict = "request-changes" if exec_calls[0] == 1 else "approve"
            reply = {"summary": f"Reviewed ({verdict})", "decision": verdict, "artifacts": {"response": f"verdict={verdict}"}}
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
    assert len(observed["attempts"]) == 5  # r1(exec+rev) + r2(exec) + r3(exec+rev)

    ho = handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")
    assert ho["run_id"] == run["run_id"]
    assert ho["round"] == 3
    inspected_ho = handoff.inspect_handoff(state, run["run_id"], ho["handoff_id"])
    assert inspected_ho["handoff_id"] == ho["handoff_id"]



