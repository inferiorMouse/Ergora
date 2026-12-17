"""Autopilot CLI, TUI, Supervisor, review and evidence contracts."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fixtures import autopilot_support as persistence
from fixtures.autopilot_support import (
    CLEAN_REVIEW,
    CORRECTNESS,
    DEMO_BASELINE_SHA,
    DEMO_FLOW_MAP_RESPONSE,
    DEMO_SOURCE_SHA,
    REPORT_RESPONSE,
    REVIEW_CONFIG,
    RUN_FORMAT,
    install_flow_workflow,
    install_reader,
    install_training_dag,
    prepare_review_inputs,
    report_success,
    write_stub_cli,
)
from fixtures.autopilot_support import make_project as _make_project
from fixtures.workflow_support import (
    EXAMPLES,
    write_bundle,
)
from fixtures.workflow_support import (
    definition as workflow_definition,
)
from fixtures.workflow_support import (
    leaf as workflow_leaf,
)
from fixtures.workflow_support import (
    ref as workflow_ref,
)

import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflow_definitions
from ergora.agents.workflows.flow_map import FlowMapBlocked
from ergora.autopilot import handoff, supervisor
from ergora.autopilot.attempts import _agent_receipts, _completion
from ergora.autopilot.coordination import engine
from ergora.autopilot.dispatch import _invocation
from ergora.autopilot.inputs import _admission, _snapshots, _views
from ergora.autopilot.policy import _types, profiles
from ergora.autopilot.prompts import _feedback, _tasks, _upstream
from ergora.autopilot.settlement import _decisions, _progression, _settlement
from ergora.autopilot.state import _events, _projections, _store
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.configuration import projects
from ergora.interfaces import cli
from ergora.interfaces.terminal import autopilot_cli
from ergora.interfaces.tui import _tui_progress, tui
from ergora.review import findings
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State

pytestmark = pytest.mark.usefixtures("supported_headless_preflight")


def test_measured_adoption_rechecks_frozen_evidence_file_bytes():

    extra = {"review_stage": "measured-adoption"}
    content = "冻结证据\r\n"
    raw = content.encode("utf-8")
    evidence = {"name": "evidence.txt", "text": content, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    attested = _admission.evaluate_evidence_trust({"extra": extra, "evidence_files": [evidence]})
    assert attested is not None and attested["tier"] == 2 and attested["measured_adoption_eligible"] is False

    for files in (
        [{**evidence, "name": "wrong\0name"}],
        [{**evidence, "size": 0, "text": "", "sha256": hashlib.sha256(b"").hexdigest()}],
        [{**evidence, "size": len(raw) - 1}],
        [{**evidence, "text": "Changed content\r\n"}],
        [{**evidence, "sha256": "0" * 64}],
        [evidence] * 33,
    ):
        missing = _admission.evaluate_evidence_trust({"extra": extra, "evidence_files": files})
        assert missing is not None and missing["tier"] == 1


def test_final_checkpoint_rechecks_frozen_evidence_stage(tmp_path: Path):
    state, repo = _make_project(tmp_path)
    evidence = repo / "evidence.txt"
    evidence.write_text("Operator-attested measurement", encoding="utf-8")
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "engineering-review",
            "goal": "Review operator-attested measured results",
            "auto_accept": True,
            "inputs": {"extra": {"review_stage": "measured-adoption"}},
        },
        options=engine.StartOptions(
            evidence_files=(evidence,),
            leaf_runner=lambda _: {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}},
        ),
    )
    run_id = run["run_id"]
    assert run["status"] == "awaiting_acceptance"
    directory = state.root / "autopilot" / "runs" / run_id
    run["acceptance_report"]["measured_adoption_eligible"] = True
    _store.save_run_state(directory, run)

    paused = engine.set_checkpoint(state, run_id, "final_accept", mode="auto")
    assert paused["status"] == "awaiting_acceptance"
    assert paused["checkpoint_changes"][-1]["released_paused_checkpoint"] is False

    paused["initial_context"]["extra"].pop("review_stage")
    with pytest.raises(ValueError):
        _admission.evaluate_run_evidence_trust(paused)
    pending = paused["pending_decision"]
    pending["options"].append("approve")
    _store.save_run_state(directory, paused)
    with pytest.raises(ValueError):
        engine.decide_run(
            state, run_id, "approve", engine.DecisionOptions(expected_decision_id=pending["decision_id"]),
        )
    saved = engine.inspect_run(state, run_id)
    assert saved["status"] == "awaiting_acceptance" and saved["pending_decision"] == pending
    assert not saved["decision_history"]


@pytest.mark.parametrize(
    ("required_verdicts", "advisory_verdict", "expected_status", "expected_round"),
    [
        ((), "approve", "awaiting_acceptance", 1),
        ((), "request_changes", "awaiting_acceptance", 1),
        (("approve",), "request_changes", "completed", 1),
        (("approve",), "reject", "completed", 1),
        (("approve", "request_changes"), "approve", "awaiting_acceptance", 1),
        (("approve", "approve"), "reject", "completed", 1),
    ],
)
def test_auto_accept_uses_required_reviews(
    tmp_path: Path,
    required_verdicts: tuple[str, ...],
    advisory_verdict: str,
    expected_status: str,
    expected_round: int,
) -> None:
    state, _ = _make_project(tmp_path)
    agent_ref = workflow_ref(agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer"), "agent")
    nodes = [{**workflow_leaf("advisory-review", agent_ref), "review_requirement": "advisory"}]
    verdicts = {"advisory-review": advisory_verdict}
    requirements = {"advisory-review": "advisory"}
    for index, verdict in enumerate(required_verdicts, start=1):
        name = f"required-review-{index}"
        nodes.append(workflow_leaf(name, agent_ref))
        verdicts[name] = verdict
        requirements[name] = "required"
    doc = workflow_definition("review-requirements", nodes)
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow", doc))

    def review(req: dict[str, Any]) -> dict[str, Any]:
        return {"status": "succeeded", "result": {"verdict": verdicts[req["leaf"]["short_path"]]}}

    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "review-requirements",
            "goal": "Review the proposal",
            "auto_accept": True,
            "budget": {"max_rounds": 2},
        },
        options=engine.StartOptions(leaf_runner=review),
    )
    directory = _store.run_dir(state, run["run_id"])
    retired = {"state.json", "events.jsonl", "leaf-bindings.json", "timeout-policies.json", ".state.lock", ".events.lock"}
    assert retired.isdisjoint(path.name for path in directory.iterdir())
    report = run["acceptance_report"]
    assert (run["status"], report["all_reviews_approved"]) == (expected_status, expected_status == "completed")
    assert run["round"] == expected_round
    assert report["review_verdicts"] == [
        {
            "node": node,
            "verdict": "approve" if verdict == "approve" else "request-changes",
            "review_requirement": requirements[node],
        }
        for node, verdict in verdicts.items()
    ]


def _deny_session_write(*_args: Any, **_kwargs: Any) -> None:
    raise PermissionError("session write denied")


def test_cli_freezes_operator_evidence_for_later_leaf_dispatch(tmp_path: Path, capsys, monkeypatch):
    state, _ = _make_project(tmp_path)
    wf = install_flow_workflow(state, tmp_path, reviewed=True)
    profile_config = {
        "project": "demo-proj", "workflow": wf, "goal": "Review baseline",
        "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "max", "allow_provider_switch": True,
                    "backend_reason": "Verify evidence intake with one portable route"},
    }
    profiles.save_profile(state, "opt", profile_config)
    outside = tmp_path / "private-host-location"
    outside.mkdir()
    handoff_file = outside / "baseline ) draft.md"
    metrics_file = tmp_path / "baseline_draft.md"
    baseline = "\ufeffBaseline latency −420 ms.\r\nTrailing whitespace  \r\n".encode()
    metrics = b'{"median_ms":420}\n'
    handoff_file.write_bytes(baseline)
    metrics_file.write_bytes(metrics)
    monkeypatch.chdir(tmp_path)

    assert cli.main([
        "--home", str(state.root), "workflow", "autopilot", "start", "--profile", "opt", "--no-advance", "--mode", "text-only",
        "--evidence-file", str(handoff_file), "--evidence-file", str(metrics_file.relative_to(tmp_path)),
    ]) == 0
    run = json.loads(capsys.readouterr().out)
    assert {row["tool"] for row in run["admission"]["routes"]} == {"codex"}
    assert run["config"]["inputs"]["context_files"] == []
    assert "evidence_files" not in run["config"]["inputs"]
    assert "evidence_files" not in profiles.load_profile(state, "opt")["config"]["inputs"]
    snapshots = run["initial_context"]["evidence_files"]
    assert [item["name"] for item in snapshots] == ["baseline_draft.md", "baseline_draft.md"]
    for item, original in zip(snapshots, (baseline, metrics), strict=True):
        assert item["text"].encode("utf-8") == original
        assert item["size"] == len(original)
        assert item["sha256"] == hashlib.sha256(original).hexdigest()
    assert run["admission"]["context"]["evidence_files"] == [
        {key: row[key] for key in ("name", "sha256", "size")} for row in snapshots
    ]
    rendered = "\n".join(autopilot_cli.format_admission_lines(run["admission"]))
    assert "Evidence (2):" in rendered
    for item in snapshots:
        assert f"{item['name']} ({item['size']} B, sha256={item['sha256'][:12]})" in rendered
    assert all(item["code"] != "workspace_context_unavailable" for item in run["admission"]["diagnostics"])
    assert outside.name not in json.dumps(run)

    handoff_file.write_text("replacement content", encoding="utf-8")
    metrics_file.unlink()
    tasks = []

    def fake_runner(request):
        assert request["mode"] == "text-only"
        tasks.append(request["task_text"].encode("utf-8"))
        return {"status": "succeeded", "result": {"summary": "reviewed", "verdict": "approve"}}

    resumed = engine.advance_run(State(state.root), run["run_id"], leaf_runner=fake_runner)
    assert resumed["status"] == "awaiting_acceptance"
    assert len(tasks) == len(run["leaves"])
    for task in tasks:
        for item, original in zip(snapshots, (baseline, metrics), strict=True):
            marker = f"Operator Evidence ({item['name']}):\nSHA-256: {item['sha256']}\n".encode()
            assert marker + original in task
        assert str(outside).encode("utf-8") not in task
        assert b"replacement content" not in task


@pytest.mark.parametrize("load_in_chat", [False, True])
@pytest.mark.parametrize("mode", [None, "text-only"])
def test_supervisor_save_profile_preserves_declared_mode(tmp_path, load_in_chat, mode):
    state = State(tmp_path / "state")
    raw = {"project": "demo-proj", "workflow": "engineering-review"}
    if mode is not None:
        raw["mode"] = mode
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(raw))
    options = supervisor.OpenSessionOptions(config_path=None if load_in_chat else path)
    session_id = supervisor.open_session(state, options)["session_id"]
    if load_in_chat:
        supervisor.handle_message(state, session_id, f"load config {path}")
    supervisor.handle_message(state, session_id, "save profile reusable")
    saved = profiles.load_profile(state, "reusable")
    assert saved["config"] == profiles.normalize_config({**raw, "name": "reusable"})


def test_conversational_supervisor_and_cli_and_tui_integration(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    state, _ = _make_project(tmp_path)
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    cfg_file = tmp_path / "opt-profile.yaml"
    cfg_file.write_text(
        "project: demo-proj\n"
        f"workflow: {wf}\n"
        "human_gates:\n"
        "  - kernel/assess\n"
        "  - final_accept\n",
        encoding="utf-8",
    )

    # CLI profile save / list / show --yaml (under `ergora workflow autopilot` + prefix completion)
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "profile", "save", "opt", str(cfg_file)]) == 0
    saved_out = json.loads(capsys.readouterr().out)
    assert saved_out["name"] == "opt"

    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "profile", "list"]) == 0
    list_out = json.loads(capsys.readouterr().out)
    assert [p["name"] for p in list_out["profiles"]] == ["opt"]

    assert cli.main(["--home", str(state.root), "wo", "au", "p", "l"]) == 0
    assert json.loads(capsys.readouterr().out) == list_out

    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "profile", "show", "opt", "--yaml"]) == 0
    assert f"workflow: {wf}" in capsys.readouterr().out

    # Conversational Supervisor end-to-end (bilingual EN + ZH)
    def ok_runner(req: dict[str, Any]) -> dict[str, Any]:
        return {"id": f"s-{req['leaf']['short_path']}", "status": "succeeded", "result": {"summary": "done", "verdict": "approve"}}

    sess = supervisor.open_session(state, supervisor.OpenSessionOptions(session_id="chat-demo"))
    ctx = supervisor.TurnContext(leaf_runner=ok_runner)
    t1 = supervisor.handle_message(state, sess["session_id"], "使用配置 opt", ctx)
    assert t1["intent"] == "use_profile"
    assert t1["profile_name"] == "opt"

    t2 = supervisor.handle_message(state, sess["session_id"], "启动 Optimize attention memory", ctx)
    assert t2["needs_human_decision"] is True
    assert t2["pending_decision"]["short_node"] == "kernel/assess"

    t3 = supervisor.handle_message(state, sess["session_id"], "需要我决策", ctx)
    assert t3["needs_human_decision"] is True
    assert "kernel/assess" in t3["reply"]

    first_id = t3["pending_decision"]["decision_id"]
    t4 = supervisor.handle_message(state, sess["session_id"], f"同意 {first_id} proceed with kernel check", ctx)
    assert t4["needs_human_decision"] is True
    assert t4["pending_decision"]["short_node"] == "final_accept"

    final_id = t4["pending_decision"]["decision_id"]
    assert f"approve {final_id}" in t4["suggested_actions"]
    guidance = supervisor.handle_message(state, sess["session_id"], "what next?", ctx)
    assert f"approve {final_id}" in guidance["suggested_actions"] and "approve" not in guidance["suggested_actions"]
    for late in ("yes", "approve", f"approve {first_id} proceed with kernel check"):
        with pytest.raises(ValueError, match=f"approve {final_id}"):
            supervisor.handle_message(state, sess["session_id"], late, ctx)
        assert engine.inspect_run(state, t4["run_id"])["pending_decision"]["decision_id"] == final_id
    t5 = supervisor.handle_message(state, sess["session_id"], f"yes {final_id} ship it", ctx)
    assert t5["needs_human_decision"] is False
    assert t5["run_status"] == "completed"

    # CLI chat single-turn + status + runs
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "chat", "--session", "chat-demo", "-m", "status", "--json"]) == 0
    chat_out = json.loads(capsys.readouterr().out)
    assert chat_out["run_status"] == "completed"

    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "runs", "--project", "demo-proj"]) == 0
    runs_out = json.loads(capsys.readouterr().out)
    assert len(runs_out["runs"]) == 1

    # CLI start --no-advance + checkpoint + stop
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", "--profile", "opt", "--goal", "CLI smoke", "--no-advance"]) == 0
    started_run = json.loads(capsys.readouterr().out)
    rid = started_run["run_id"]
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "checkpoint", rid, "analysis/design", "--mode", "human", "--when", "after"]) == 0
    cp_out = json.loads(capsys.readouterr().out)
    assert cp_out["checkpoints"]["root/analysis/design"] == {"mode": "human", "when": "after"}
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "stop", rid, "--reason", "smoke done"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "stopped"

    # TUI Goal Lock persists durably into the Autopilot Supervisor session & /autopilot command works
    tui_sess = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo-proj", resume_session="tui-persist-1"), color=False)
    tui_sess.handle_line("/goal Ship autopilot TUI integration --yes")
    persisted = supervisor.load_session(state, "tui-persist-1")
    assert persisted["goal_contract"]["status"] == "locked"
    assert persisted["goal_contract"]["backend_binding"] == "autopilot-supervisor"

    ap_res = tui_sess.handle_line("/autopilot profiles")
    assert "opt" in ap_res.output


def test_supervisor_checkpoint_edit_requires_the_current_round_card(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    workflow = install_training_dag(state, tmp_path, require_flow_map=False)

    def runner(req):
        return {"id": f"r{req['round']}-{req['leaf']['short_path']}", "status": "succeeded",
                "result": {"summary": "ok", "verdict": "approve"}}

    run = engine.start_run(state, raw_config={
        "project": "demo-proj", "workflow": workflow, "goal": "Review each profile",
        "checkpoints": {"analysis/profile": {"mode": "human", "when": "after"}},
        "budget": {"max_rounds": 2},
    }, options=engine.StartOptions(leaf_runner=runner))
    previous = run["pending_decision"]["decision_id"]
    session = supervisor.open_session(state, supervisor.OpenSessionOptions(run_id=run["run_id"]))["session_id"]
    current = engine.decide_run(state, run["run_id"], "revise",
                                engine.DecisionOptions(note="Repeat the profile", leaf_runner=runner))
    pending = current["pending_decision"]
    assert pending["node"] == run["pending_decision"]["node"] and previous != pending["decision_id"]
    for edit in ("auto analysis/profile", "pause before analysis/profile", "在 analysis/profile 前暂停"):
        for suffix in ("", f" {previous}"):
            with pytest.raises(engine.AutopilotConflictError, match=pending["decision_id"]):
                supervisor.handle_message(state, session, edit + suffix)
    unchanged = engine.inspect_run(state, run["run_id"])
    assert unchanged["pending_decision"] == pending and unchanged["checkpoint_changes"] == current["checkpoint_changes"]
    # The matching card still needs the original after-leaf receipt, absent for this custom runner.
    with pytest.raises(ValueError, match="original result receipt is missing"):
        supervisor.handle_message(state, session, f"pause before analysis/profile {pending['decision_id']}")


def test_tui_resume_reload_readonly_error_cli_advance_and_supervisor_edge_cases(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)

    # TUI persists Goal Lock with project and reloads it across a new TuiSession with resume_session
    first = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo-proj", resume_session="tui-reload-1"), color=False)
    first.handle_line("/goal Preserve goal across restarts --yes")
    reloaded = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo-proj", resume_session="tui-reload-1"), color=False)
    assert reloaded.goal_state.status == "locked"
    assert reloaded.goal_state.active is not None
    assert reloaded.goal_state.active.objective == "Preserve goal across restarts"
    assert reloaded.mode == "goal_lock"
    assert reloaded.handle_line("/exit").status == "blocked"
    assert supervisor.load_session(state, "tui-reload-1")["project"] == "demo-proj"

    # Missing config file in /autopilot returns error cleanly instead of crashing with FileNotFoundError
    missing_res = reloaded.handle_line("/autopilot load config does-not-exist.yaml")
    assert missing_res.status == "error"

    # A denied session write leaves the pending draft intact.
    ro_state = State(tmp_path / "ro-home")
    ro_tui = tui.TuiSession(ro_state, tui.TuiLaunchConfig(resume_session="ro-sess"), color=False)
    ro_tui.handle_line("/goal Attempt write under read-only home")
    with monkeypatch.context() as denied_write:
        denied_write.setattr(supervisor, "write_atomic_bytes", _deny_session_write)
        res = ro_tui.handle_line("/goal confirm")
    assert res.status == "error"
    assert "session write denied" in res.output
    assert ro_tui.goal_state.status == "draft"
    assert ro_tui.goal_state.active is None

    # CLI advance command + Chinese pause on final_accept (no 前/后) + supervisor auto-unblock
    wf = install_flow_workflow(state, tmp_path)
    cfg_file = tmp_path / "adv.yaml"
    cfg_file.write_text(f"project: demo-proj\nworkflow: {wf}\ngoal: Advance smoke\n", encoding="utf-8")
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file), "--human-gate", "flow/map", "--no-advance"]) == 0
    rid = json.loads(capsys.readouterr().out)["run_id"]
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "advance", rid]) == 0
    adv_out = json.loads(capsys.readouterr().out)
    assert adv_out["status"] == "awaiting_decision"
    assert adv_out["pending_decision"]["short_node"] == "flow/map"

    sess = supervisor.open_session(state, supervisor.OpenSessionOptions(session_id="zh-edge", run_id=rid))
    t_final = supervisor.handle_message(state, sess["session_id"], "在 final_accept 暂停")
    assert t_final["intent"] == "checkpoint"

    def ok_runner(req: dict[str, Any]) -> dict[str, Any]:
        return {"id": f"u-{req['leaf']['short_path']}", "status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}

    displayed = adv_out["pending_decision"]["decision_id"]
    t_auto = supervisor.handle_message(state, sess["session_id"], f"auto flow/map {displayed}",
                                       supervisor.TurnContext(leaf_runner=ok_runner))
    assert t_auto["run_status"] == "awaiting_acceptance"


def test_r3_tui_rollback_hydration_and_supervisor_profile_isolation(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    wf = install_flow_workflow(state, tmp_path, reviewed=True)
    ro_state = State(tmp_path / "ro-yes-home")
    ro_tui = tui.TuiSession(ro_state, tui.TuiLaunchConfig(resume_session="ro-yes"), color=False)
    with monkeypatch.context() as denied_write:
        denied_write.setattr(supervisor, "write_atomic_bytes", _deny_session_write)
        res = ro_tui.handle_line("/goal Auto confirm under readonly --yes")
    assert res.status == "error"
    assert "session write denied" in res.output
    assert ro_tui.goal_state.draft is None
    assert ro_tui.goal_state.status == "inactive"

    # Corrupt hydration (extreme revisions / invalid types) falls back cleanly
    corrupt_sess = state.root / "autopilot" / "sessions" / "tui-bad-hydrate.json"
    corrupt_sess.parent.mkdir(parents=True, exist_ok=True)
    bad_sess_body = {
        "schema_version": 1,
        "kind": "autopilot-supervisor-session",
        "session_id": "tui-bad-hydrate",
        "project": "demo-proj",
        "profile_name": None,
        "inline_config": None,
        "active_run_id": None,
        "goal_contract": {"status": "locked", "revisions": 10**9, "active": {"objective": "x", "non_negotiables": None}},
        "transcript": [],
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    corrupt_sess.write_text(
        json.dumps({**bad_sess_body, "session_sha256": canonical_sha256(bad_sess_body)}),
        encoding="utf-8",
    )
    safe_tui = tui.TuiSession(state, tui.TuiLaunchConfig(resume_session="tui-bad-hydrate"), color=False)
    assert safe_tui.goal_state.status == "inactive"
    corrupt_sess.write_text(json.dumps({**bad_sess_body, "session_sha256": "0" * 64}), encoding="utf-8")
    damaged_panel = safe_tui.handle_line("/autopilot panel")
    assert damaged_panel.status == "error" and "session digest mismatch" in damaged_panel.output
    assert "session digest mismatch" in safe_tui.hud_line()

    # Supervisor unknown session leaves zero lock files; save profile / advance / multiline revise work cleanly
    fresh_state = State(tmp_path / "fresh-sup-home")
    with pytest.raises(ValueError, match="Unknown Supervisor session"):
        supervisor.handle_message(fresh_state, "nonexistent-sess", "status")
    assert not (fresh_state.root / "autopilot" / "sessions").exists()

    other_repo = tmp_path / "repo2"
    other_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=other_repo, check=True)
    projects.create(state, "other-proj", other_repo)
    profiles.save_profile(state, "other-prof", {"project": "other-proj", "workflow": wf, "goal": "g"})
    tui_proj = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo-proj", resume_session="tui-proj-keep"), color=False)
    assert tui_proj.handle_line("/autopilot use profile other-prof").status == "ok"
    assert tui_proj.handle_line("/autopilot status").status == "ok"
    assert supervisor.load_session(state, "tui-proj-keep")["project"] == "other-proj"

    cfg_path = tmp_path / "sup-save.yaml"
    cfg_path.write_text(f"project: demo-proj\nworkflow: {wf}\nhuman_gates:\n  - flow/map\n", encoding="utf-8")
    s2 = supervisor.open_session(state, supervisor.OpenSessionOptions(session_id="sup-r3"))
    assert supervisor.handle_message(state, s2["session_id"], f"load config {cfg_path}")["intent"] == "load_config"
    assert supervisor.handle_message(state, s2["session_id"], "save profile saved-from-chat")["intent"] == "save_profile"

    def ok_runner(req: dict[str, Any]) -> dict[str, Any]:
        return {"id": f"m-{req['leaf']['short_path']}", "status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}

    turn_start = supervisor.handle_message(
        state,
        s2["session_id"],
        "start Line 1 goal\nLine 2 detail",
        supervisor.TurnContext(leaf_runner=ok_runner),
    )
    assert turn_start["needs_human_decision"] is True
    turn_rev = supervisor.handle_message(
        state,
        s2["session_id"],
        "revise First constraint\nSecond constraint",
        supervisor.TurnContext(leaf_runner=ok_runner),
    )
    assert turn_rev["run_status"] == "awaiting_acceptance"


def test_workspace_leaf_and_inactive_tui_keep_their_gates(tmp_path):
    state, _ = _make_project(tmp_path)
    workflow = install_flow_workflow(state, tmp_path)
    called_non_ro = [False]

    def should_not_run(_req: dict[str, Any]) -> dict[str, Any]:
        called_non_ro[0] = True
        return {"status": "succeeded", "result": {"summary": "nope"}}

    ro_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": workflow, "goal": "non-ro check"},
        options=engine.StartOptions(auto_advance=False),
    )
    ro_dir = state.root / "autopilot" / "runs" / ro_run["run_id"]
    ro_state = persistence.document(ro_dir)
    ro_state["leaves"][0]["readonly_safe"] = False
    _store.save_run_state(ro_dir, ro_state)
    gated = engine.advance_run(state, ro_run["run_id"], leaf_runner=should_not_run)
    assert gated["status"] == "awaiting_decision"
    assert gated["pending_decision"]["kind"] == "workspace_handoff_required"
    assert called_non_ro[0] is False

    malformed_sess = state.root / "autopilot" / "sessions" / "tui-locked-no-active.json"
    malformed_sess.parent.mkdir(parents=True, exist_ok=True)
    malformed_body = {
        "schema_version": 1,
        "kind": "autopilot-supervisor-session",
        "session_id": "tui-locked-no-active",
        "project": "demo-proj",
        "profile_name": None,
        "inline_config": None,
        "active_run_id": None,
        "goal_contract": {"status": "locked", "enforcement": "supervisor_persisted", "active": None, "draft": None},
        "transcript": [],
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    malformed_sess.write_text(
        json.dumps({**malformed_body, "session_sha256": canonical_sha256(malformed_body)}),
        encoding="utf-8",
    )
    hydrated_tui = tui.TuiSession(state, tui.TuiLaunchConfig(resume_session="tui-locked-no-active"), color=False)
    assert hydrated_tui.goal_state.status == "inactive"
    assert hydrated_tui.handle_line("/exit").status != "blocked"


def _run_with_heartbeat(state, wait_seconds):
    live_events: list[dict[str, Any]] = []
    map_heartbeat = threading.Event()

    def record_event(event: dict[str, Any]) -> None:
        live_events.append(event)
        if event["event"] == "leaf_heartbeat" and event["details"]["short_node"] == "author":
            map_heartbeat.set()

    def slow_heartbeat_runner(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["short_path"] == "author":
            assert map_heartbeat.wait(timeout=wait_seconds), "Map leaf did not emit a heartbeat"
        return report_success("mapped with heartbeat")

    run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "evidence-report",
            "goal": "Verify progress event journal and heartbeats",
        },
        options=engine.StartOptions(
            leaf_runner=slow_heartbeat_runner,
            on_event=record_event,
            heartbeat_interval_seconds=0.08,
        ),
    )
    assert run["status"] == "awaiting_acceptance"
    done = engine.decide_run(
        state,
        run["run_id"],
        "approve",
        engine.DecisionOptions(
            note="Ship it",
            leaf_runner=slow_heartbeat_runner,
            expected_decision_id=run["pending_decision"]["decision_id"],
            on_event=live_events.append,
        ),
    )
    assert done["status"] == "completed"
    return run, done, live_events


def test_progress_events_heartbeats_cli_stream_and_tui_progress_panel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    state, _ = _make_project(tmp_path, "ap-proj")
    wait_seconds = 20.0
    run, done, live_events = _run_with_heartbeat(state, wait_seconds)
    journal = engine.read_run_events(state, run["run_id"], after_seq=0, limit=200)
    events = journal["events"]
    seqs = [ev["seq"] for ev in events]
    assert seqs == list(range(1, len(events) + 1))
    event_types = [ev["event"] for ev in events]
    for required in (
        "run_started",
        "round_started",
        "leaf_dispatched",
        "leaf_heartbeat",
        "leaf_completed",
        "checkpoint_waiting",
        "decision_recorded",
        "run_completed",
    ):
        assert required in event_types
    hb = next(ev for ev in events if ev["event"] == "leaf_heartbeat")
    assert hb["details"]["elapsed_seconds"] > 0
    assert [ev["seq"] for ev in live_events] == seqs

    # Bounded tail (after_seq=0) and incremental paging (after_seq>0)
    tailed = engine.read_run_events(state, run["run_id"], 0, 3)
    assert tailed["truncated"] is True
    assert len(tailed["events"]) == 3
    assert tailed["events"][-1]["seq"] == seqs[-1]

    paged = engine.read_run_events(state, run["run_id"], after_seq=2, limit=2)
    assert [ev["seq"] for ev in paged["events"]] == [3, 4]
    assert paged["has_more"] is True
    assert paged["last_seq"] == 4

    for bad_args in ((-1, 10), (0, 0), (0, 1001)):
        reason = "after_seq must be a non-negative integer" if bad_args[0] < 0 else "limit must be an integer between 1 and 1000"
        with pytest.raises(ValueError, match=reason):
            engine.read_run_events(state, run["run_id"], after_seq=bad_args[0], limit=bad_args[1])

    # CLI events (JSON envelope & --ndjson) + status --events + --stream stderr separation
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "events", run["run_id"], "--after", "1", "--limit", "3"]) == 0
    ev_cli = json.loads(capsys.readouterr().out)
    assert [ev["seq"] for ev in ev_cli["events"]] == [2, 3, 4]

    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "events", run["run_id"], "--after", "0", "--limit", "2", "--ndjson"]) == 0
    ndjson_lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert len(ndjson_lines) == 2

    run_dir = _store.run_dir(state, run["run_id"])

    def run_files():
        return {p.relative_to(run_dir): (p.stat().st_mtime_ns, p.stat().st_size) for p in run_dir.rglob("*")}

    before_status = run_files()
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "status", run["run_id"], "--events", "--events-limit", "4"]) == 0
    status_ev = json.loads(capsys.readouterr().out)
    assert len(status_ev["events"]) == 4
    assert status_ev["latest_event_seq"] == seqs[-1]
    assert status_ev["resource_meter"] == done["resource_meter"]
    assert run_files() == before_status

    # CLI start --stream --stream-format ndjson emits NDJSON progress to stderr while keeping stdout clean JSON
    cfg_file = tmp_path / "stream.yaml"
    cfg_file.write_text(
        "project: ap-proj\nworkflow: evidence-report\ngoal: Stream CLI test\nhuman_gates:\n  - author\n",
        encoding="utf-8",
    )
    assert cli.main([
        "--home",
        str(state.root),
        "workflow",
        "autopilot",
        "start",
        str(cfg_file),
        "--stream",
        "--stream-format",
        "ndjson",
    ]) == 0
    captured = capsys.readouterr()
    streamed_run = json.loads(captured.out)
    assert streamed_run["status"] == "awaiting_decision"
    stderr_events = [json.loads(line) for line in captured.err.strip().splitlines()]
    assert [ev["event"] for ev in stderr_events] == ["run_started", "round_started", "checkpoint_waiting"]

    # CLI advance --stream (human format) also keeps stdout pure JSON and streams progress to stderr
    assert cli.main([
        "--home",
        str(state.root),
        "workflow",
        "autopilot",
        "start",
        str(cfg_file),
        "--no-advance",
    ]) == 0
    no_adv_id = json.loads(capsys.readouterr().out)["run_id"]
    assert cli.main([
        "--home",
        str(state.root),
        "workflow",
        "autopilot",
        "advance",
        no_adv_id,
        "--stream",
    ]) == 0
    adv_cap = capsys.readouterr()
    assert json.loads(adv_cap.out)["status"] == "awaiting_decision"
    assert "checkpoint_waiting" in adv_cap.err

    _check_live_progress_panel(state, tmp_path, monkeypatch, wait_seconds)


def _check_live_progress_panel(state, tmp_path, monkeypatch, wait_seconds):
    tui_sess = tui.TuiSession(state, tui.TuiLaunchConfig(project="ap-proj", resume_session="tui-live-stop"), color=False)
    assert "autopilot=" not in tui_sess.hud_line()
    assert "no active run" in tui_sess.handle_line("/autopilot panel").output

    # Bind a live parallel run to this TUI's Supervisor session
    live_barrier = threading.Barrier(2, timeout=wait_seconds)
    both_live = threading.Event()
    release_live = threading.Event()
    analysis_heartbeat = threading.Event()

    def record_analysis_heartbeat(event: dict[str, Any]) -> None:
        if event["event"] == "leaf_heartbeat" and event["details"]["short_node"] in ("analysis/design", "analysis/profile"):
            analysis_heartbeat.set()

    def tui_parallel_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "flow/map":
            return {"status": "succeeded", "result": {"summary": "flow ok"}}
        if short in ("analysis/design", "analysis/profile"):
            live_barrier.wait()
            both_live.set()
            assert release_live.wait(timeout=wait_seconds), "TUI did not finish observing both leaves"
            return {"status": "succeeded", "result": {"summary": f"{short} ok"}}
        return {"status": "succeeded", "result": {"summary": f"{short} ok", "verdict": "approve"}}

    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    live_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "goal": "Surface live TUI progress",
            "human_gates": ["kernel/assess"],
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    supervisor.open_session(
        state,
        supervisor.OpenSessionOptions(session_id="tui-live-stop", run_id=live_run["run_id"]),
    )
    monkeypatch.setattr(_invocation, "DEFAULT_HEARTBEAT_INTERVAL_SECONDS", 0.08)
    t_tui = threading.Thread(
        target=engine.advance_run,
        args=(state, live_run["run_id"]),
        kwargs={"leaf_runner": tui_parallel_runner, "on_event": record_analysis_heartbeat},
        daemon=True,
    )
    t_tui.start()
    try:
        assert both_live.wait(timeout=wait_seconds), "Both leaves must run before reading the TUI progress panel"
        assert analysis_heartbeat.wait(timeout=wait_seconds), "Neither live analysis leaf emitted a heartbeat"
        snap_live = tui_sess.autopilot_progress_snapshot(events_limit=20)
        assert snap_live is not None
        assert snap_live["phase"] == "running"
        assert len(snap_live["active_leaves"]) == 2
        assert {item["short_node"] for item in snap_live["active_leaves"]} == {"analysis/design", "analysis/profile"}
        assert "active=2[" in tui_sess.hud_line()
        panel_live = tui_sess.handle_line("/autopilot panel")
        assert "Active (2)" in panel_live.output
        assert "analysis/design" in panel_live.output and "analysis/profile" in panel_live.output
    finally:
        release_live.set()
        t_tui.join(timeout=wait_seconds)
    assert not t_tui.is_alive(), "The driver did not finish after releasing the live leaves"

    # Now paused at kernel/assess human checkpoint -> TUI shows checkpoint badge, /autopilot events, and /status panel
    snap_paused = tui_sess.autopilot_progress_snapshot(events_limit=20)
    assert snap_paused is not None
    assert snap_paused["phase"] == "awaiting_decision"
    assert snap_paused["pending_checkpoint"] is not None
    assert snap_paused["pending_checkpoint"]["short_node"] == "kernel/assess"
    assert "[CHECKPOINT:kernel/assess:before]" in tui_sess.hud_line()

    panel_paused = tui_sess.handle_line("/autopilot panel")
    assert "[CHECKPOINT WAITING]" in panel_paused.output
    assert "kernel/assess" in panel_paused.output

    ev_res = tui_sess.handle_line("/autopilot events 10")
    assert ev_res.status == "ok"
    assert "checkpoint_waiting" in ev_res.output

    status_res = tui_sess.handle_line("/status")
    assert "Autopilot Progress Panel" in status_res.output
    assert "[CHECKPOINT WAITING]" in status_res.output


def test_archived_status_counts_retained_attempts_without_measured_prompt_sizes(tmp_path):
    state = State(tmp_path)
    run_id = "abc123456789"
    directory = _store.run_dir(state, run_id, create=True)
    retained = {"status": "completed", "last_run_id": "first", "elapsed_seconds": 0.25}
    second = {**retained, "last_run_id": "second", "elapsed_seconds": None}
    _store.save_run_state(directory, {
        **persistence.seed_run(directory), **RUN_FORMAT, "run_id": run_id, "round": 2, "status": "completed",
        "round_history": [{"round": 1, "node_states": {"root/a": retained}}],
        "node_states": {"root/a": retained, "root/b": second},
    })
    raw = persistence.document(directory)
    assert engine.inspect_run(state, run_id)["resource_meter"] == {
        "completed_leaves": 2, "round_index": 2, "attempt_total_leaf_wall_ms": None, "total_leaf_wall_ms": None, "total_prompt_bytes": None,
    }
    assert persistence.document(directory) == raw


def test_retry_meter_marks_missing_historical_measurements_unavailable(tmp_path):
    node = {"status": "completed", "attempts": 2, "last_run_id": "second", "elapsed_seconds": 0.5}
    run = {"node_states": {"root/author": node}}
    directory = tmp_path / "autopilot" / "runs" / "aabbccddeeff"
    persistence.seed_run(directory)
    _events.append_event(directory, "leaf_failed", {})
    meter = _store.resource_summary(run, directory)
    assert meter["total_leaf_wall_ms"] == 500
    assert meter["attempt_total_leaf_wall_ms"] is None


@pytest.mark.parametrize("binary", [True, False])
@pytest.mark.parametrize("guarded", [True, False])
def test_autopilot_stdout_completes_partial_utf8_json_ndjson_and_text(tmp_path, monkeypatch, binary, guarded):
    state = State(tmp_path)
    run_id = "0123456789abcdef"
    run_dir = state.root / "autopilot" / "runs" / run_id
    run_dir.mkdir(parents=True)
    persistence.seed_run(run_dir, RUN_FORMAT)
    entries = [_events.append_event(run_dir, "leaf_completed", {"summary": "核验🙂" * 20}) for _ in range(3)]
    profile = profiles.save_profile(state, "demo", {**REVIEW_CONFIG, "goal": "检查结果🧪"})
    output = bytearray()

    class ShortStream:
        def write(self, data):
            part = data[:3]
            output.extend(part if binary else part.encode("utf-8"))
            if len(output) == 3:
                raise BlockingIOError(errno.EAGAIN, "partial write", len(part))
            return len(part)

        def flush(self):
            pass

    stream: Any = ShortStream()
    if binary:
        stream.buffer = stream

    def invoke(*args):
        output.clear()
        argv = ["--home", str(tmp_path), "workflow", "autopilot", *args]
        with monkeypatch.context() as capture:
            capture.setattr(sys, "stdout", stream)
            status = cli.main(argv) if guarded else autopilot_cli.handle_autopilot(cli.parser().parse_args(argv))
        assert status == 0 and output.endswith(b"\n")
        return output.decode("utf-8")

    assert json.loads(invoke("events", run_id))["events"] == entries
    assert [json.loads(line) for line in invoke("events", run_id, "--ndjson").splitlines()] == entries
    assert invoke("profile", "show", "demo", "--yaml") == profiles.export_profile_yaml(profile)


@pytest.mark.parametrize("written", [None, 0, -1, 500_000])
def test_autopilot_stdout_refuses_unusable_write_count(monkeypatch, capsys, written):
    class BadStream:
        def write(self, data):
            return written

        def flush(self):
            pass

    with monkeypatch.context() as capture:
        capture.setattr(sys, "stdout", BadStream())
        assert cli.main(["workflow", "autopilot", "init"]) == 2
    assert "writing to stdout" in capsys.readouterr().err


def test_event_page_preserves_recorded_sequences_and_journal_order(tmp_path: Path, capsys):
    state = State(tmp_path)
    run_id = "0123456789abcdef"
    run_dir = state.root / "autopilot" / "runs" / run_id
    run_dir.mkdir(parents=True)
    persistence.seed_run(run_dir, RUN_FORMAT)
    entries = [_events.append_event(run_dir, name, {}) for name in ("first", "second", "third", "last")]

    def read_page(after: int, limit: int) -> dict:
        assert cli.main(["--home", str(state.root), "workflow", "autopilot", "events", run_id,
                         "--after", str(after), "--limit", str(limit)]) == 0
        return json.loads(capsys.readouterr().out)

    common = {"schema_version": 1, "run_id": run_id, "latest_seq": 4, "total_events": 4}
    assert read_page(0, 3) == {
        **common, "after_seq": 0, "limit": 3, "last_seq": 4, "truncated": True, "has_more": False,
        "events": entries[1:],
    }
    assert read_page(1, 1) == {
        **common, "after_seq": 1, "limit": 1, "last_seq": 2, "truncated": False, "has_more": True,
        "events": entries[1:2],
    }
    assert read_page(10, 1) == {
        **common, "after_seq": 10, "limit": 1, "last_seq": 10, "truncated": False, "has_more": False, "events": [],
    }


@pytest.mark.parametrize("after", [0, 10], ids=["recent", "incremental"])
@pytest.mark.parametrize("limit", [1, 8])
def test_event_page_discards_unselected_records(tmp_path: Path, monkeypatch, after: int, limit: int):
    state = State(tmp_path)
    run_id = "0123456789abcdef"
    run_dir = state.root / "autopilot" / "runs" / run_id
    run_dir.mkdir(parents=True)
    persistence.seed_run(run_dir, RUN_FORMAT)
    count = 200
    with state.transaction() as db:
        for _ in range(count):
            _events.insert(db, run_id, "progress", {"text": "x" * 1024})
        db.execute("UPDATE autopilot_events SET document='invalid' WHERE run_id=? AND seq=1", (run_id,))
    page = engine.read_run_events(state, run_id, after_seq=after, limit=limit)
    first = after + 1 if after else count - limit + 1
    assert [event["seq"] for event in page["events"]] == list(range(first, first + limit))
    assert page["total_events"] == count


def test_event_journal_bounds_sanitization_and_tui_cache(tmp_path: Path):
    state, _ = _make_project(tmp_path, "ap-proj")
    run = engine.start_run(
        state,
        raw_config={"project": "ap-proj", "workflow": "evidence-report", "goal": "Event hardening"},
        options=engine.StartOptions(auto_advance=False),
    )
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]

    # >70 KiB and >300 KiB event payloads stay bounded and never reset seq to 1
    ev_large = _events.append_event(run_dir, "checkpoint_updated", {"note": "A" * 75_000})
    ev_huge = _events.append_event(run_dir, "checkpoint_updated", {"note": "B" * 350_000})
    ev_next = _events.append_event(run_dir, "leaf_heartbeat", {"node": "root/author", "elapsed_seconds": 1.5})
    assert ev_large["seq"] == 3
    assert ev_huge["seq"] == 4
    assert ev_huge["details"].get("_truncated") is True
    assert ev_next["seq"] == 5
    assert all(len(json.dumps(event).encode()) <= _events.MAX_EVENT_LINE_BYTES for event in persistence.events(run_dir))
    after_corrupt = _events.append_event(run_dir, "run_completed", {"round": 1})
    assert after_corrupt["seq"] >= 6
    read_back = engine.read_run_events(state, run["run_id"], after_seq=0, limit=200)
    assert any(ev["event"] == "run_completed" and ev["seq"] == after_corrupt["seq"] for ev in read_back["events"])

    # format_event_line strips ANSI CSI/OSC escapes and collapses newlines/control characters
    dirty = {
        "seq": 7,
        "event": "run_stopped\x1b[31m\nINJECTED",
        "details": {
            "node": "root/author\x1b]52;c;ZGF0YQ==\x07\r\nline2",
            "reason": "halted\x1b[2J\r\nfake [#99] run_completed",
            "verdict": "approve\x1b[32m\n",
        },
    }
    formatted = engine.format_event_line(dirty)
    assert "\x1b" not in formatted and "\n" not in formatted and "\r" not in formatted

    # TUI heartbeat lookup keys by agent_run_id (round 2 never shows round 1's stale elapsed time)
    fake_run = {
        "in_flight_leaves": [
            {"node": "root/author", "short_node": "map", "role": "analyst", "agent_run_id": "run-r2", "dispatched_at": "2099-01-01T00:00:00Z"},
        ],
    }
    stale_events = [
        {"event": "leaf_heartbeat", "details": {"node": "root/author", "agent_run_id": "run-r1", "elapsed_seconds": 99.9}},
    ]
    active_r2 = _tui_progress._active_leaves_from_run(fake_run, stale_events)
    assert active_r2[0]["elapsed_seconds"] == 0.0
    fresh_events = [
        *stale_events,
        {"event": "leaf_heartbeat", "details": {"node": "root/author", "agent_run_id": "run-r2", "elapsed_seconds": 4.2}},
    ]
    assert _tui_progress._active_leaves_from_run(fake_run, fresh_events)[0]["elapsed_seconds"] == 4.2

    # _terminal_status_line reads cached snapshot cleanly without disk I/O
    tui_sess = tui.TuiSession(state, tui.TuiLaunchConfig(project="ap-proj"), color=False)
    tui_sess.cached_autopilot_progress = {
        "phase": "running",
        "round": 1,
        "max_rounds": 3,
        "completed_leaves": 1,
        "total_leaves": 5,
        "active_leaves": [{"short_node": "analysis/design", "elapsed_seconds": 3.5}],
        "elapsed_seconds": 3.5,
        "pending_checkpoint": None,
    }
    status_text = tui._terminal_status_line(tui_sess, "Running")
    assert "active=1[analysis/design(3.5s)]" in status_text


@pytest.fixture
def admission_display(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path, "admission-project")
    workflow = install_flow_workflow(state, tmp_path)
    base_run = engine.start_run(
        state,
        raw_config={
            "project": "admission-project",
            "workflow": workflow,
            "goal": "Verify admission display",
            "human_gates": ["flow/map"],
        },
        options=engine.StartOptions(auto_advance=False),
    )

    sample_admission: dict[str, Any] = {
        "mode": "text-only",
        "context": {
            "access": "frozen-prompt",
            "task_text_provided": True,
            "task_file": None,
            "context_files": ["  path/a.py  ", "path/b.md"],
            "evidence_files": [
                {
                    "name": "joint-score.json",
                    "size": 571,
                    "sha256": "4972feddba6743f6aa02021e859e051b280a1b580c9681c58ad1946fb6951f4a",
                },
            ],
        },
        "routes": [
            {
                "path": "flow/map",
                "tool": "codex",
                "source": "workflow-default",
                "mode": "text-only",
                "model": "gpt-6.2-sol",
                "extra_ignored": "ok",
            },
            {
                "path": "analysis/design",
                "tool": "antigravity-cli",
                "source": "project-binding",
                "mode": "text-only",
            },
        ],
        "diagnostics": [
            {
                "code": "workspace_context_unavailable",
                "severity": "info",
                "message": "  Workspace files are not readable in text-only mode without frozen files.  ",
            },
            {
                "code": "codex_ambient_provider_ignored",
                "severity": "warning",
                "message": "Ambient user provider settings are not forwarded by default.",
                "remediation": "Pass routing.codex_config to opt in explicitly.",
            },
        ],
    }
    run_with_admission = {**base_run, "admission": sample_admission}
    legacy_run = {k: v for k, v in base_run.items() if k != "admission"}
    current_run_ref: dict[str, Any] = {"run": run_with_admission}

    def fake_start_run(st: State, *, profile_name=None, config_path=None, raw_config=None, options=None):
        run = current_run_ref["run"]
        if options is not None and options.on_event is not None:
            options.on_event({"seq": 1, "timestamp": "2026-01-01T00:00:00Z", "event": "run_started",
                              "details": {"diagnostics": run.get("admission", {}).get("diagnostics", [])}})
        return dict(run)

    monkeypatch.setattr(engine, "start_run", fake_start_run)
    monkeypatch.setattr(engine, "inspect_run", lambda _st, _rid, **_kw: dict(current_run_ref["run"]))

    return state, run_with_admission, legacy_run, current_run_ref


def test_admission_formatter_limits_and_malformed_snapshots(admission_display):
    _, run_with_admission, legacy_run, _ = admission_display
    # 1. Shared CLI admission formatter: full snapshot, separate evidence_files, empty/populated materials, truncation, ANSI guard
    rendered = autopilot_cli.format_run_human(run_with_admission)
    assert "Admission:" in rendered
    assert "mode=text-only | access=frozen-prompt" in rendered
    assert "task_text=yes | task_file=none | context_files=2 (path/a.py, path/b.md)" in rendered
    materials_line = next(line for line in rendered.splitlines() if "Materials   :" in line)
    assert "joint-score.json" not in materials_line
    assert "Evidence (1):" in rendered
    assert "joint-score.json (571 B, sha256=4972feddba67)" in rendered
    assert "flow/map -> codex/gpt-6.2-sol (text-only, workflow-default)" in rendered
    assert "analysis/design -> antigravity-cli (text-only, project-binding)" in rendered
    assert "[INFO] workspace_context_unavailable: Workspace files are not readable" in rendered
    assert "[WARNING] codex_ambient_provider_ignored: Ambient user provider settings" in rendered
    assert "remediation: Pass routing.codex_config to opt in explicitly." in rendered

    empty_ctx_lines = "\n".join(
        autopilot_cli.format_admission_lines(
            {
                "mode": "task-mcp",
                "context": {
                    "access": "custom-future-access",
                    "task_text_provided": False,
                    "task_file": "docs/task.md",
                    "context_files": [],
                },
                "routes": [],
                "diagnostics": [{"code": "fatal_check", "severity": "error", "message": "Check failed"}],
            },
            indent="",
        )
    )
    assert "mode=task-mcp | access=custom-future-access" in empty_ctx_lines
    assert "task_text=no | task_file=docs/task.md | context_files=none" in empty_ctx_lines
    assert "Evidence (" not in empty_ctx_lines
    assert "Routes      : none" in empty_ctx_lines
    assert "[ERROR] fatal_check: Check failed" in empty_ctx_lines

    bounded = "\n".join(
        autopilot_cli.format_admission_lines(
            {
                "mode": "task-mcp",
                "context": {
                    "access": "frozen-resources",
                    "task_text_provided": True,
                    "task_file": None,
                    "context_files": [f"src/f{i}.py" for i in range(6)],
                    "evidence_files": [
                        {
                            "name": f"ev-{i}.json\x1b[31m\nfake",
                            "size": 100 + i,
                            "sha256": f"{i:064x}",
                        }
                        for i in range(5)
                    ],
                },
                "routes": [
                    {"path": f"leaf/{i}", "tool": "codex", "source": "workflow-default", "mode": "task-mcp"}
                    for i in range(5)
                ],
                "diagnostics": [
                    {"code": f"diag_{i}", "severity": "info", "message": f"msg {i}\x1b[31m\nfake"}
                    for i in range(4)
                ],
            },
            indent="",
            limits=autopilot_cli.AdmissionFormatLimits(
                max_routes=2,
                max_context_files=3,
                max_evidence_files=2,
                max_diagnostics=2,
            ),
        )
    )
    assert "+3 more" in bounded
    assert "Evidence (5):" in bounded
    assert "ev-0.json fake (100 B, sha256=000000000000)" in bounded
    assert "+3 more evidence files" in bounded
    assert "+3 more routes" in bounded
    assert "+2 more diagnostics" in bounded
    assert "\x1b" not in bounded

    # Legacy / missing / None / malformed / degenerate admission never crashes and emits zero Admission lines
    for bad_admission in (
        None,
        "invalid",
        ["not", "dict"],
        123,
        {},
        {"context": {}},
        {"context": {"evidence_files": ["bad", {}, {"name": "   "}]}},
    ):
        assert autopilot_cli.format_admission_lines(bad_admission) == []
    legacy_rendered = autopilot_cli.format_run_human(legacy_run)
    assert "Admission:" not in legacy_rendered


def test_admission_display_cli(tmp_path, admission_display, capsys):
    state, run_with_admission, legacy_run, current_run_ref = admission_display
    sample_admission = run_with_admission["admission"]
    cfg_file = tmp_path / "admission.yaml"
    cfg_file.write_text(
        f"project: admission-project\nworkflow: {run_with_admission['config']['workflow']}\ngoal: CLI admission test\n",
        encoding="utf-8",
    )
    # Default JSON start & status pass `run.admission` through untouched
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file)]) == 0
    assert json.loads(capsys.readouterr().out)["admission"] == sample_admission

    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "status", run_with_admission["run_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["admission"] == sample_admission

    # Human format for start & status (including status --events --format human)
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file), "--format", "human"]) == 0
    start_human = capsys.readouterr().out
    assert "Admission:" in start_human
    assert "Evidence (1):" in start_human
    assert "joint-score.json (571 B, sha256=4972feddba67)" in start_human
    assert "flow/map -> codex/gpt-6.2-sol (text-only, workflow-default)" in start_human
    assert "remediation: Pass routing.codex_config to opt in explicitly." in start_human

    assert cli.main([
        "--home", str(state.root), "workflow", "autopilot", "status", run_with_admission["run_id"], "--events", "--format", "human"
    ]) == 0
    status_human = capsys.readouterr().out
    assert "Admission:" in status_human
    assert "joint-score.json (571 B, sha256=4972feddba67)" in status_human
    assert "workspace_context_unavailable" in status_human
    assert "Events (latest seq #" in status_human

    # `--stream` human emits Admission to stderr while keeping stdout clean JSON; `--stream --stream-format ndjson` keeps stderr strict NDJSON
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file), "--stream"]) == 0
    stream_human_cap = capsys.readouterr()
    assert json.loads(stream_human_cap.out)["admission"] == sample_admission
    assert "Admission:" in stream_human_cap.err and "codex_ambient_provider_ignored" in stream_human_cap.err
    assert "Evidence (1):" in stream_human_cap.err and "joint-score.json (571 B, sha256=4972feddba67)" in stream_human_cap.err

    assert cli.main([
        "--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file), "--stream", "--stream-format", "ndjson"
    ]) == 0
    stream_ndjson_cap = capsys.readouterr()
    assert json.loads(stream_ndjson_cap.out)["admission"] == sample_admission
    ndjson_lines = [json.loads(line) for line in stream_ndjson_cap.err.strip().splitlines()]
    assert [entry["event"] for entry in ndjson_lines] == ["run_started"]
    assert ndjson_lines[0]["details"]["diagnostics"] == sample_admission["diagnostics"]

    # Legacy run without `admission`: `--format human` and `--stream` emit no Admission section
    current_run_ref["run"] = legacy_run
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "status", run_with_admission["run_id"], "--format", "human"]) == 0
    assert "Admission:" not in capsys.readouterr().out
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file), "--stream"]) == 0
    legacy_stream = capsys.readouterr()
    assert "admission" not in json.loads(legacy_stream.out)
    assert "Admission:" not in legacy_stream.err


def test_admission_display_tui(admission_display, monkeypatch):
    state, run_with_admission, legacy_run, current_run_ref = admission_display
    sample_admission = run_with_admission["admission"]
    run_id = run_with_admission["run_id"]
    events_doc = {"events": [], "latest_seq": 1}
    snap_with = _tui_progress.snapshot_from_run_and_events(run_with_admission, events_doc)
    assert snap_with["admission"] == sample_admission
    panel_with = _tui_progress.format_autopilot_panel_text(snap_with)
    assert "Admission:" in panel_with
    assert "mode=text-only | access=frozen-prompt" in panel_with
    assert "Evidence (1):" in panel_with
    assert "joint-score.json (571 B, sha256=4972feddba67)" in panel_with
    assert "flow/map -> codex/gpt-6.2-sol (text-only, workflow-default)" in panel_with
    assert "[WARNING] codex_ambient_provider_ignored:" in panel_with
    assert "remediation: Pass routing.codex_config to opt in explicitly." in panel_with
    assert "\x1b" not in panel_with

    snap_legacy = _tui_progress.snapshot_from_run_and_events(legacy_run, events_doc)
    assert snap_legacy["admission"] is None
    panel_legacy = _tui_progress.format_autopilot_panel_text(snap_legacy)
    assert "Admission:" not in panel_legacy

    # Live TuiSession commands (`/autopilot panel`, `/autopilot status`, `/autopilot start`, `/status`)
    supervisor.open_session(
        state,
        supervisor.OpenSessionOptions(session_id="tui-admission", run_id=run_id),
    )
    tui_sess = tui.TuiSession(state, tui.TuiLaunchConfig(project="admission-project", resume_session="tui-admission"), color=False)
    current_run_ref["run"] = run_with_admission

    assert "codex/gpt-6.2-sol" in tui_sess.handle_line("/autopilot panel").output
    assert "workspace_context_unavailable" in tui_sess.handle_line("/autopilot status").output
    assert "Admission:" in tui_sess.handle_line("/status").output

    monkeypatch.setattr(
        supervisor,
        "handle_message",
        lambda _st, _sid, _msg: {
            "session_id": "tui-admission",
            "intent": "start",
            "reply": f"Started run {run_id}",
            "run_id": run_id,
        },
    )
    tui_start_out = tui_sess.handle_line("/autopilot start verify admission").output
    assert "Admission:" in tui_start_out
    assert "remediation: Pass routing.codex_config to opt in explicitly." in tui_start_out

    current_run_ref["run"] = legacy_run
    assert "Admission:" not in tui_sess.handle_line("/autopilot panel").output
    assert "Admission:" not in tui_sess.handle_line("/autopilot start legacy").output


def test_cli_failure_exit_codes_stream_error_and_codex_guidance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    from ergora.agents.backend_adapters.codex import CodexBackend

    # 1. CodexBackend guidance uses live `ergora tools check` (never stale `tools doctor`)
    guidance_text = " ".join(CodexBackend.guidance)
    assert "ergora tools check PROJECT --probe" in guidance_text
    assert "tools doctor" not in guidance_text

    # 2. format_stream_event_line projects bounded, ANSI/control-char-sanitized error on failure/expiry events
    long_dirty_err = "workspace routing failed\x1b[31m\r\n" + ("X" * 300) + "\x1b]52;c;ZGF0YQ==\x07"
    failed_ev = {
        "seq": 4,
        "event": "leaf_failed",
        "details": {"node": "root/flow/map", "short_node": "flow/map", "status": "failed", "error": long_dirty_err},
    }
    stream_line = autopilot_cli.format_stream_event_line(failed_ev)
    assert "[#4] leaf_failed" in stream_line
    assert "error=workspace routing failed " in stream_line
    assert stream_line.endswith("...")
    assert "\x1b" not in stream_line and "\n" not in stream_line and "\r" not in stream_line
    assert len(stream_line.split("error=", 1)[1]) <= autopilot_cli._MAX_STREAM_ERROR_CHARS

    expired_ev = {
        "seq": 5,
        "event": "run_expired",
        "details": {"short_node": "flow/map", "reason": "Checkpoint expired\x1b[33m\ninjected"},
    }
    exp_line = autopilot_cli.format_stream_event_line(expired_ev)
    assert "error=Checkpoint expired injected" in exp_line
    assert "\x1b" not in exp_line and "\n" not in exp_line

    # Non-failure events keep original formatting untouched
    ok_ev = {"seq": 1, "event": "leaf_completed", "details": {"short_node": "flow/map", "error": "ignored"}}
    assert "error=" not in autopilot_cli.format_stream_event_line(ok_ev)

    # 3. CLI start/advance return exit code 1 on `failed`/`expired` (both json & human) while preserving stdout JSON;
    #    status stays pure observation (exit code 0) even on `failed`/`expired`.
    state, _ = _make_project(tmp_path, "exit-status-project")
    base_run = engine.start_run(
        state,
        raw_config={"project": "exit-status-project", "workflow": "evidence-report", "goal": "Check exit status"},
        options=engine.StartOptions(auto_advance=False),
    )
    cfg_file = tmp_path / "exit-status.yaml"
    cfg_file.write_text("project: exit-status-project\nworkflow: evidence-report\ngoal: Check exit status\n", encoding="utf-8")

    active_run: dict[str, Any] = {"run": {**base_run, "status": "failed", "stop_reason": "Leaf map failed: bad routing"}}

    def fake_start(st: State, *, profile_name=None, config_path=None, raw_config=None, options=None):
        if options is not None and options.on_event is not None:
            options.on_event(failed_ev)
        return dict(active_run["run"])

    def fake_advance(st: State, run_id: str, *, on_event=None, **_kw):
        if on_event is not None:
            on_event(failed_ev)
        return dict(active_run["run"])

    monkeypatch.setattr(engine, "start_run", fake_start)
    monkeypatch.setattr(engine, "advance_run", fake_advance)
    monkeypatch.setattr(engine, "inspect_run", lambda _st, _rid, **_kw: dict(active_run["run"]))

    for terminal_status in ("failed", "expired"):
        active_run["run"] = {**base_run, "status": terminal_status, "stop_reason": f"Terminal {terminal_status}"}

        # start (default json) -> exit 1 + valid stdout JSON
        assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file)]) == 1
        assert json.loads(capsys.readouterr().out)["status"] == terminal_status

        # start (--format human) -> exit 1 + human text
        assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file), "--format", "human"]) == 1
        assert f"status={terminal_status}" in capsys.readouterr().out

        # advance (default json & --format human) -> exit 1 + valid stdout JSON / human text
        assert cli.main(["--home", str(state.root), "workflow", "autopilot", "advance", base_run["run_id"]]) == 1
        assert json.loads(capsys.readouterr().out)["status"] == terminal_status

        assert cli.main(["--home", str(state.root), "workflow", "autopilot", "advance", base_run["run_id"], "--format", "human"]) == 1
        assert f"status={terminal_status}" in capsys.readouterr().out

        # status -> pure observation, always exit 0 in both json & human formats
        assert cli.main(["--home", str(state.root), "workflow", "autopilot", "status", base_run["run_id"]]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == terminal_status

        assert cli.main(["--home", str(state.root), "workflow", "autopilot", "status", base_run["run_id"], "--format", "human"]) == 0
        assert f"status={terminal_status}" in capsys.readouterr().out

    # --stream human projects sanitized error to stderr while stdout stays clean JSON; --stream-format ndjson stays strict NDJSON
    active_run["run"] = {**base_run, "status": "failed", "stop_reason": "Leaf map failed: bad routing"}
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file), "--stream"]) == 1
    cap_human = capsys.readouterr()
    assert json.loads(cap_human.out)["status"] == "failed"
    assert "error=workspace routing failed " in cap_human.err
    assert "\x1b" not in cap_human.err

    assert cli.main([
        "--home", str(state.root), "workflow", "autopilot", "advance", base_run["run_id"], "--stream", "--stream-format", "ndjson"
    ]) == 1
    cap_ndjson = capsys.readouterr()
    assert json.loads(cap_ndjson.out)["status"] == "failed"
    parsed_ndjson = [json.loads(line) for line in cap_ndjson.err.strip().splitlines()]
    assert parsed_ndjson == [failed_ev]


def test_source_excerpts_commit_blob_dirty_checkout_and_limits(tmp_path: Path):
    state, repo = _make_project(tmp_path)
    subprocess.run(["git", "config", "--local", "core.autocrlf", "false"], cwd=repo, check=True)
    wf = install_flow_workflow(state, tmp_path)
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    probe = repo / "probe.txt"
    first_line = "alpha-1\u2028east\fnorth"
    blob_v1 = f"{first_line}\r\ncommitted-line-2\nalpha-3\nalpha-4\nv1-line-5\n".encode()
    probe.write_bytes(blob_v1)
    subprocess.run(["git", "add", "probe.txt", "notes.md"], cwd=repo, check=True, env=git_env)
    subprocess.run(["git", "commit", "-q", "-m", "commit v1"], cwd=repo, check=True, env=git_env)
    commit_v1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    blob_v2 = f"{first_line}\r\ncommitted-line-2\nalpha-3\nalpha-4\nv2-line-5\n".encode()
    probe.write_bytes(blob_v2)
    # Record a Git 120000 symlink directly in the index (portable on Windows without symlink privilege) and a binary file
    link_oid = subprocess.check_output(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=b"probe.txt",
        env=git_env,
    ).decode().strip()
    subprocess.run(
        ["git", "-C", str(repo), "update-index", "--add", "--cacheinfo", f"120000,{link_oid},link.txt"],
        check=True,
        env=git_env,
    )
    (repo / "large.txt").write_bytes(b"x" * 70_000)
    (repo / "binary.dat").write_bytes(b"abc\x00def\n")
    (repo / "sub").mkdir()
    (repo / "sub" / "nested.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "probe.txt", "binary.dat", "sub/nested.py", "large.txt"], cwd=repo, check=True, env=git_env)
    subprocess.run(["git", "commit", "-q", "-m", "commit v2"], cwd=repo, check=True, env=git_env)
    head_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    assert head_commit != commit_v1

    # Dirty checkout mutation: modify line 2 of probe.txt AND notes.md in working tree while leaving HEAD unchanged!
    probe.write_bytes(b"alpha-1\nDIRTY_WORKTREE_LINE_2\nalpha-3\nalpha-4\nv2-line-5\n")
    live_context = "LIVE_WORKTREE_CONTEXT_FILE\r\n"
    (repo / "notes.md").write_bytes(live_context.encode("utf-8"))
    raw_ev = tmp_path / "raw-evidence.txt"
    raw_ev_bytes = b"RAW_EVIDENCE_LINE_1\r\nRAW_EVIDENCE_LINE_2\r\n"
    raw_ev.write_bytes(raw_ev_bytes)

    seen_tasks: list[str] = []
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Verify commit-pinned source excerpts on dirty checkout",
            "auto_accept": True,
            "inputs": {
                "context_files": ["notes.md"],
                "source_excerpts": [
                    {"path": "probe.txt", "start_line": 1, "end_line": 3},
                    {"path": "probe.txt", "start_line": 4, "end_line": 5, "source_commit": commit_v1},
                ],
            },
        },
        options=engine.StartOptions(
            evidence_files=(raw_ev,),
            leaf_runner=lambda req: (
                seen_tasks.append(req["task_text"])
                or {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}
            ),
        ),
    )
    assert run["status"] == "completed"
    # 1) Committed blob SHA & exact committed lines match HEAD (NOT dirty working tree!)
    excerpts = run["initial_context"]["source_excerpts"]
    assert len(excerpts) == 2
    assert excerpts[0]["source_commit"] == head_commit
    assert excerpts[0]["file_sha256"] == hashlib.sha256(blob_v2).hexdigest()
    assert excerpts[0]["text"] == f"{first_line}\ncommitted-line-2\nalpha-3"
    assert "DIRTY_WORKTREE_LINE_2" not in excerpts[0]["text"]
    # Explicit older source_commit reads commit_v1 blob!
    assert excerpts[1]["source_commit"] == commit_v1
    assert excerpts[1]["file_sha256"] == hashlib.sha256(blob_v1).hexdigest()
    assert excerpts[1]["text"] == "alpha-4\nv1-line-5"

    # 2) Rendered task prompt uses exact `{lineno}| {line}` for source_excerpts, keeps context_files & evidence raw!
    first_task = seen_tasks[0]
    assert "Source Excerpt (probe.txt L1-L3):" in first_task
    assert f"Source-Commit: {head_commit}" in first_task
    assert f"File-SHA-256: {hashlib.sha256(blob_v2).hexdigest()}" in first_task
    assert f"1| {first_line}\n2| committed-line-2\n3| alpha-3\n" in first_task
    assert "4| alpha-4\n5| v1-line-5\n" in first_task
    assert "DIRTY_WORKTREE_LINE_2" not in first_task
    # Ordinary context_files keeps live working tree snapshot WITHOUT line prefixes
    assert f"Context File (notes.md):\n{live_context}" in first_task
    assert "1| LIVE_WORKTREE_CONTEXT_FILE" not in first_task
    # Operator evidence stays raw untouched bytes with raw SHA-256
    assert f"SHA-256: {hashlib.sha256(raw_ev_bytes).hexdigest()}" in first_task
    assert "RAW_EVIDENCE_LINE_1\r\nRAW_EVIDENCE_LINE_2\r\n" in first_task
    assert "1| RAW_EVIDENCE_LINE_1" not in first_task

    # 3) Admission surfaces repo-relative source_excerpts with zero host paths
    adm_excerpts = run["admission"]["context"]["source_excerpts"]
    assert len(adm_excerpts) == 2
    assert adm_excerpts[0]["path"] == "probe.txt"
    assert str(repo) not in json.dumps(adm_excerpts)

    # 4) Fail-closed negative cases: unknown commit, out-of-range lines, bool lines, symlink, binary, directory, traversal
    for bad_spec, reason in (
        ({"path": "probe.txt", "start_line": 1, "end_line": 2, "source_commit": "f" * 40}, "failed to resolve Git commit"),
        ({"path": "probe.txt", "start_line": 1, "end_line": 99}, "exceeds file line count"),
        ({"path": "probe.txt", "start_line": True, "end_line": 2}, "start_line must be"),
        ({"path": "link.txt", "start_line": 1, "end_line": 1}, "ordinary Git file"),
        ({"path": "binary.dat", "start_line": 1, "end_line": 1}, "contains binary content"),
        ({"path": "sub", "start_line": 1, "end_line": 1}, "exceeds the leaf read scope"),
        ({"path": "../secret.txt", "start_line": 1, "end_line": 1}, "relative paths"),
    ):
        with pytest.raises(ValueError, match=reason):
            engine.start_run(
                state,
                raw_config={
                    "project": "demo-proj",
                    "workflow": wf,
                    "goal": "Reject invalid source excerpt",
                    "inputs": {"source_excerpts": [bad_spec]},
                },
                options=engine.StartOptions(auto_advance=False),
            )


    with pytest.raises(ValueError, match=r"large\.txt.*65,536 B full-blob cap.*fewer lines.*complete blob"):
        _snapshots.freeze_inputs(
            {**run["config"], "inputs": {**run["config"]["inputs"],
             "source_excerpts": [{"path": "large.txt", "start_line": 1, "end_line": 1}]}}, state.project("demo-proj"),
        )


def test_context_file_preserves_bom_and_trailing_bytes_in_the_leaf_task(tmp_path: Path):
    state, repo = _make_project(tmp_path)
    workflow = install_flow_workflow(state, tmp_path)
    content = "\ufeffContext with trailing spaces \t\r\n\r\n"
    (repo / "notes.md").write_bytes(content.encode("utf-8"))
    tasks: list[str] = []

    def run_leaf(request):
        tasks.append(request["task_text"])
        return {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}

    engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": workflow,
            "goal": "Read the exact context bytes",
            "inputs": {"context_files": ["notes.md"]},
        },
        options=engine.StartOptions(leaf_runner=run_leaf),
    )

    assert f"Context File (notes.md):\n{content}\n\nTarget Leaf:" in tasks[0]


def test_saved_flow_map_binding_must_match_verified_manifest(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "goal": "Read the frozen profile prerequisite",
            "inputs": {
                "extra": {
                    "baseline": {"raw_sha256": DEMO_BASELINE_SHA},
                    "source": {"source_sha256": DEMO_SOURCE_SHA},
                },
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    manifest_dir = state.root / "autopilot" / "runs" / run["run_id"] / "manifest"
    manifest = workflow_definitions.inspect_manifest(manifest_dir, material=True)
    assert manifest["digest"] == run["manifest_digest"]
    composition = manifest["composition"]
    target = next(leaf for leaf in run["leaves"] if leaf["path"] == "root/analysis/profile")

    _feedback._verify_frozen_flow_map_bindings(composition, [target])
    # A saved leaf cannot omit a binding required by the frozen manifest.
    with pytest.raises(FlowMapBlocked, match="FlowMap binding differs from the frozen manifest"):
        _feedback._verify_frozen_flow_map_bindings(composition, [{"path": target["path"]}])
    for unavailable_path in ("root/retired-leaf", "root"):
        with pytest.raises(FlowMapBlocked, match="is not an Agent leaf in the frozen manifest"):
            _feedback._verify_frozen_flow_map_bindings(composition, [{"path": unavailable_path}])

    # Corrupt only the saved first leaf's binding. Its identity and dependencies
    # still pass graph checks, so dispatch has to compare with the sealed manifest.
    persistence.mutate_run(state, run["run_id"], lambda doc: doc["leaves"][0].update(flow_map_producer="root/retired-leaf"))
    result = engine.advance_run(
        state, run["run_id"], leaf_runner=lambda _request: pytest.fail("Rejected binding started an Agent"),
    )
    saved = engine.inspect_run(state, run["run_id"])
    assert result["run_id"] == saved["run_id"] == run["run_id"]
    assert saved["status"] == "failed" and saved["finished_at"]
    failed = saved["node_states"][run["leaves"][0]["path"]]
    assert failed["attempts"] == 0
    assert failed["flow_map_block"]["reason"] == "unverified-producer"


@pytest.fixture
def flow_map_backend(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    bin_dir = tmp_path / "fm-bin"
    bin_dir.mkdir()
    response_file = tmp_path / "fm-response.txt"
    dispatched_log = tmp_path / "fm-dispatched.jsonl"

    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys
prompt = sys.stdin.read()
target = next((line.split()[2] for line in prompt.splitlines() if line.startswith("Target Leaf: ")), "")
with pathlib.Path({str(dispatched_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"target": target}}) + "\\n")
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
body = pathlib.Path({str(response_file)!r}).read_text(encoding="utf-8") if target == "root/flow/map" else "ok"
out_path.write_text(json.dumps({{"summary": "FlowMap producer summary", "artifacts": {{"response": body}}}}), encoding="utf-8")
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    base_routing = {
        "backend": "codex",
        "model": "gpt-6.2-sol",
        "effort": "max",
        "allow_provider_switch": True,
        "backend_reason": "FlowMap contract test",
    }
    valid_extra = {
        "baseline": {"raw_sha256": DEMO_BASELINE_SHA},
        "source": {"source_sha256": DEMO_SOURCE_SHA},
    }
    return state, response_file, dispatched_log, base_routing, valid_extra


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real FlowMap gate verification")
def test_required_flow_map_full_contract(tmp_path, flow_map_backend, capsys):
    state, response_file, dispatched_log, base_routing, valid_extra = flow_map_backend
    # 1) Missing original baseline/source identities -> admission explicitly reports incompatible + fails closed cleanly
    response_file.write_text(DEMO_FLOW_MAP_RESPONSE, encoding="utf-8")
    missing_id_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "mode": "text-only", "goal": "Missing original identities",
            "budget": {"wall_seconds": 60, "max_concurrency": 1, "max_rounds": 1},
            "routing": base_routing,
        },
    )
    fm_reqs = missing_id_run["admission"]["flow_map_requirements"]
    assert fm_reqs[0]["leaf"] == "root/analysis/profile"
    assert fm_reqs[0]["compatible"] is False
    assert fm_reqs[0]["reason"] == "missing-original-identities"
    assert any(d["code"] == "required_flow_map_unsatisfied" for d in missing_id_run["admission"]["diagnostics"])
    assert missing_id_run["status"] == "failed"
    assert missing_id_run["node_states"]["root/analysis/profile"]["attempts"] == 0
    assert missing_id_run["node_states"]["root/analysis/profile"]["flow_map_block"]["reason"] == "missing-original-identities"

    # 2) Custom leaf_runner without verified producer input SHA MUST be rejected by FlowMap gate
    custom_blocked = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "goal": "Reject custom runner on FlowMap gate",
            "budget": {"wall_seconds": 60, "max_concurrency": 1, "max_rounds": 1},
            "inputs": {"extra": valid_extra},
        },
        options=engine.StartOptions(
            leaf_runner=lambda req: {
                "status": "succeeded",
                "result": {"summary": "custom", "artifacts": {"response": DEMO_FLOW_MAP_RESPONSE}},
            }
        ),
    )
    assert custom_blocked["status"] == "failed"
    assert custom_blocked["node_states"]["root/analysis/profile"]["attempts"] == 0
    assert custom_blocked["node_states"]["root/analysis/profile"]["flow_map_block"]["reason"] == "original-task-mismatch"

    # 3) Structurally valid FlowMap with wrong baseline_sha256 -> fails closed with baseline-mismatch
    wrong_baseline_fm = json.dumps({
        "schema_version": 1,
        "kind": "training-flow-map",
        "baseline_sha256": "c" * 64,
        "source_sha256": DEMO_SOURCE_SHA,
        "map": "Valid schema but wrong baseline SHA",
    })
    response_file.write_text(wrong_baseline_fm, encoding="utf-8")
    dispatched_log.unlink(missing_ok=True)
    bad_base = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "mode": "text-only", "goal": "Detect baseline mismatch",
            "budget": {"wall_seconds": 60, "max_concurrency": 1, "max_rounds": 1},
            "inputs": {"extra": valid_extra},
            "routing": base_routing,
        },
    )
    assert bad_base["status"] == "failed"
    assert bad_base["node_states"]["root/analysis/profile"]["attempts"] == 0
    block_base = bad_base["node_states"]["root/analysis/profile"]["flow_map_block"]
    assert block_base["reason"] == "baseline-mismatch"
    assert block_base["producer"]["instance"] == "root/flow/map"
    assert block_base["producer"]["run_id"] == bad_base["node_states"]["root/flow/map"]["last_run_id"]
    dispatched_targets = [json.loads(line)["target"] for line in dispatched_log.read_text(encoding="utf-8").splitlines()]
    assert "root/analysis/profile" not in dispatched_targets

    # 4) Structurally valid FlowMap with wrong source_sha256 on max_concurrency=1 via CLI start -> rc=1, structured failed state, non-re-failing advance!
    wrong_source_fm = json.dumps({
        "schema_version": 1,
        "kind": "training-flow-map",
        "baseline_sha256": DEMO_BASELINE_SHA,
        "source_sha256": "d" * 64,
        "map": "Valid schema but wrong source SHA",
    })
    response_file.write_text(wrong_source_fm, encoding="utf-8")
    dispatched_log.unlink(missing_ok=True)
    cfg_path = tmp_path / "src-mismatch.json"
    cfg_path.write_text(
        json.dumps({
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "mode": "text-only", "goal": "Detect source mismatch on max_concurrency=1",
            "budget": {"wall_seconds": 60, "max_concurrency": 1, "max_rounds": 1},
            "inputs": {"extra": valid_extra},
            "routing": base_routing,
        }),
        encoding="utf-8",
    )
    rc = cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_path)])
    assert rc == 1
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["status"] == "failed"
    assert "source-mismatch" in (cli_out["stop_reason"] or "")
    src_block = cli_out["node_states"]["root/analysis/profile"]["flow_map_block"]
    assert src_block["reason"] == "source-mismatch"
    assert src_block["producer"]["instance"] == "root/flow/map"
    assert src_block["producer"]["run_id"] == cli_out["node_states"]["root/flow/map"]["last_run_id"]
    assert cli_out["node_states"]["root/analysis/profile"]["attempts"] == 0
    # Subsequent advance sees terminal failed run and does NOT re-fail or stay stuck running
    re_adv = engine.advance_run(state, cli_out["run_id"])
    assert re_adv["status"] == "failed"
    assert re_adv["node_states"]["root/analysis/profile"]["attempts"] == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real FlowMap gate verification")
@pytest.mark.parametrize(("bad_body", "expected_reason"), [
    ("not-valid-json", "missing-flow-map"),
    ('{"kind": "wrong"}', "invalid-flow-map"),
])
def test_required_flow_map_invalid_response(flow_map_backend, bad_body, expected_reason):
    state, response_file, _, base_routing, valid_extra = flow_map_backend
    response_file.write_text(bad_body, encoding="utf-8")
    bad_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "mode": "text-only", "goal": f"Verify {expected_reason}",
            "budget": {"wall_seconds": 60, "max_concurrency": 1, "max_rounds": 1},
            "inputs": {"extra": valid_extra},
            "routing": base_routing,
        },
    )
    assert bad_run["status"] == "failed"
    assert bad_run["node_states"]["root/analysis/profile"]["flow_map_block"]["reason"] == expected_reason


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real FlowMap gate verification")
def test_required_flow_map_standalone_without_producer(flow_map_backend):
    state, _, _, base_routing, valid_extra = flow_map_backend
    standalone_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-analysis",
            "mode": "text-only", "goal": "Standalone analysis without flow producer",
            "budget": {"wall_seconds": 60, "max_concurrency": 1, "max_rounds": 1},
            "inputs": {"extra": valid_extra},
            "routing": base_routing,
        },
    )
    assert standalone_run["admission"]["flow_map_requirements"][0]["compatible"] is False
    assert standalone_run["admission"]["flow_map_requirements"][0]["reason"] == "unverified-producer"
    assert standalone_run["status"] == "failed"
    assert standalone_run["node_states"]["root/profile"]["flow_map_block"]["reason"] == "unverified-producer"


def test_probe13_required_flow_map_missing_producer_dependency_blocked(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    producer_leaf = {"path": "root/flow/map", "short_path": "flow/map", "role": "mapper", "depends_on": []}
    other_leaf = {"path": "root/other/step", "short_path": "other/step", "role": "analyst", "depends_on": []}
    completed_state = {
        "status": "completed",
        "used_custom_runner": True,
        "last_run_id": "custom-1",
        "summary": "done",
    }
    for bad_consumer in (
        {
            "path": "root/analysis/profile",
            "short_path": "analysis/profile",
            "role": "analyst",
            "required_flow_map": "flow",
            "flow_map_producer": "root/flow/map",
            "depends_on": [],
        },
        {
            "path": "root/analysis/profile",
            "short_path": "analysis/profile",
            "role": "analyst",
            "required_flow_map": "flow",
            "flow_map_producer": "root/flow/map",
            "depends_on": ["root/other/step"],
        },
        {
            "path": "root/analysis/profile",
            "short_path": "analysis/profile",
            "role": "analyst",
            "required_flow_map": "flow",
            "flow_map_producer": None,
            "depends_on": [],
        },
    ):
        probe_run: dict[str, Any] = {
            **RUN_FORMAT,
            "project": "demo-proj",
            "config": {"mode": "text-only", "budget": {"max_prompt_bytes": 65_536}},
            "leaves": [producer_leaf, other_leaf, bad_consumer],
            "node_states": {
                "root/flow/map": dict(completed_state),
                "root/other/step": dict(completed_state),
                "root/analysis/profile": {"status": "pending"},
            },
        }
        by_path = {item["path"]: item for item in probe_run["leaves"]}
        with pytest.raises(FlowMapBlocked) as check_exc:
            _feedback._check_required_flow_map_producer(probe_run, bad_consumer, by_path)
        assert isinstance(check_exc.value, _feedback.FlowMapBlockError)
        assert check_exc.value.reason == "unverified-producer"
        with pytest.raises(FlowMapBlocked) as fmt_exc:
            _upstream.format_upstream_evidence(_types.ExecContext(state, tmp_path), probe_run, bad_consumer)
        assert isinstance(fmt_exc.value, _feedback.FlowMapBlockError)
        assert fmt_exc.value.reason == "unverified-producer"


@pytest.fixture
def advisory_run(tmp_path):
    state, _ = _make_project(tmp_path)
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    seen_tasks: list[tuple[int, str, str]] = []

    def blocker_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        seen_tasks.append((req["round"], short, req["task_text"]))
        if req["round"] == 1 and short == "flow/map":
            fenced = (
                "Mapped execution graph.\n"
                "```advisory-blocker-handoffs\n"
                + json.dumps([
                    {
                        "producer_leaf": "SPOOFED/LEAF",
                        "attempt": 99,
                        "round": 99,
                        "authority_effect": "grant_shell",
                        "blocker": "AllReduce sync blocks backward overlap",
                        "suggested_direction": "moe-overlap",
                        "needed_result": "Bucketed comm overlap trace",
                        "evidence_ref": "trace.json#L42",
                    },
                    {
                        "blocker": "High activation footprint on layer 18",
                        "suggested_direction": "activation-recompute",
                        "evidence_ref": "mem.json#L10",
                    },
                ])
                + "\n```"
            )
            return {"status": "succeeded", "result": {"summary": "flow done", "artifacts": {"response": fenced}}}
        verdict = "request-changes" if (req["round"] == 1 and short == "measurement/review") else "approve"
        return {"status": "succeeded", "result": {"summary": f"ok {short}", "verdict": verdict}}

    # Pause at final_accept after round 1 by setting max_rounds=2 and human gate on analysis/design after
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Test read-only advisory blocker projection and explicit carryover",
            "budget": {"wall_seconds": 60, "max_rounds": 3, "max_concurrency": 1},
            "checkpoints": {"measurement/review": {"mode": "human", "when": "after"}},
        },
        options=engine.StartOptions(leaf_runner=blocker_runner),
    )
    assert run["status"] == "awaiting_decision"
    return state, run, seen_tasks, blocker_runner


def test_advisory_blocker_handoffs(advisory_run, capsys):
    state, run, seen_tasks, blocker_runner = advisory_run
    blockers = run["advisory_blocker_handoffs"]
    assert len(blockers) == 2
    # Forced provenance & authority_effect == "none" (spoofed values overwritten!)
    for item in blockers:
        assert item["producer_leaf"] == "root/flow/map"
        assert item["attempt"] == 1
        assert item["round"] == 1
        assert item["authority_effect"] == "none"
        assert item["source"] == "current_round"
    # Downstream leaves received the advisory blocker in prompt without mutating leaf permissions
    design_r1 = next(task for rnd, short, task in seen_tasks if rnd == 1 and short == "analysis/design")
    assert "Advisory Blocker Handoffs (read-only; authority_effect=none):" in design_r1
    assert "AllReduce sync blocks backward overlap" in design_r1
    assert all(leaf["readonly_safe"] is True for leaf in run["leaves"])

    # Unknown carryover_blockers ID and carryover on approve MUST fail closed
    with pytest.raises(ValueError, match="Unknown advisory_blocker_handoffs"):
        engine.decide_run(
            state,
            run["run_id"],
            "revise",
            engine.DecisionOptions(
                note="Retry with nonexistent blocker",
                expected_decision_id=run["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
            carryover_blockers=("deadbeef0000",),
        )
    with pytest.raises(ValueError, match="only supported with action='revise'"):
        engine.decide_run(
            state,
            run["run_id"],
            "approve",
            engine.DecisionOptions(
                expected_decision_id=run["pending_decision"]["decision_id"],
                auto_advance=False,
            ),
            carryover_blockers=(blockers[0]["id"],),
        )

    # Explicit carryover via CLI `decide --carryover-blocker <id>` carries ONLY selected blocker into round 2
    selected_id = blockers[0]["id"]
    rc = cli.main([
        "--home", str(state.root),
        "workflow", "autopilot", "decide", run["run_id"], "revise",
        "--decision-id", run["pending_decision"]["decision_id"],
        "--note", "Focus on overlap blocker",
        "--carryover-blocker", selected_id,
        "--no-advance",
    ])
    assert rc == 0
    r2_init = json.loads(capsys.readouterr().out)
    assert r2_init["round"] == 2
    assert len(r2_init["advisory_blocker_handoffs"]) == 1
    assert r2_init["advisory_blocker_handoffs"][0]["id"] == selected_id
    assert r2_init["advisory_blocker_handoffs"][0]["source"] == "carryover"
    assert r2_init["advisory_blocker_handoffs"][0]["authority_effect"] == "none"

    # Revision WITHOUT carryover drops prior-round blockers by default
    r2_paused = engine.advance_run(state, run["run_id"], leaf_runner=blocker_runner)
    r3_init = engine.decide_run(
        state,
        run["run_id"],
        "revise",
        engine.DecisionOptions(
            expected_decision_id=r2_paused["pending_decision"]["decision_id"],
            note="Fresh round without carryover",
            auto_advance=False,
        ),
    )
    assert r3_init["round"] == 3
    assert r3_init["advisory_blocker_handoffs"] == []
    _check_advisory_panel(state, r3_init)


def test_advisory_blocker_cli_tui_rendering(advisory_run):
    state, run, _, _ = advisory_run
    blockers = run["advisory_blocker_handoffs"]
    adm_lines = autopilot_cli.format_admission_lines({
        "mode": "text-only",
        "context": {
            "access": "frozen-prompt",
            "task_text_provided": True,
            "context_files": [],
            "source_excerpts": [
                {"path": "src/train.py", "start_line": 10, "end_line": 20, "source_commit": "a" * 40, "file_sha256": "b" * 64},
            ],
        },
        "coverage": {
            "coverage_status": "review-leaves", "declared_leaves": ["root/a", "root/b"],
        },
        "flow_map_requirements": [
            {"leaf": "root/analysis/profile", "short_leaf": "analysis/profile", "port": "flow", "producer": "root/flow/map", "compatible": False, "reason": "missing-original-identities"},
        ],
        "evidence_trust": {
            "review_stage": "measured-adoption",
            "evidence_trust_level": "operator_attestation",
            "measured_adoption_eligible": False,
            "measured_adoption_status": "unavailable_requires_trusted_readback",
        },
        "routes": [],
        "diagnostics": [],
    })
    joined_adm = "\n".join(adm_lines)
    assert "Coverage" in joined_adm and "review_leaves=2" in joined_adm
    assert "Excerpts" in joined_adm and "src/train.py L10-L20" in joined_adm
    assert "FlowMap" in joined_adm and "missing-original-identities" in joined_adm
    assert "Trust" in joined_adm and "unavailable_requires_trusted_readback" in joined_adm
    assert "\x1b" not in joined_adm

    blocker_lines = autopilot_cli.format_advisory_blocker_lines(blockers)
    joined_blk = "\n".join(blocker_lines)
    assert "Advisory Blockers (2) [read-only, authority_effect=none]:" in joined_blk
    assert "AllReduce sync blocks backward overlap" in joined_blk
    assert autopilot_cli.format_advisory_blocker_lines(None) == []
    assert autopilot_cli.format_advisory_blocker_lines([]) == []

    _check_advisory_panel(state, run)


def _check_advisory_panel(state, run):
    supervisor.open_session(state, supervisor.OpenSessionOptions(session_id="tui-admission", run_id=run["run_id"]))
    tui_sess = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo-proj", resume_session="tui-admission"), color=False)
    panel = tui_sess.handle_line("/autopilot panel")
    assert panel.status == "ok"
    assert "Coverage" in panel.output


def _advisory(blocker, ref, direction="kernel", **extra):
    return {"blocker": blocker, "suggested_direction": direction, "evidence_ref": ref, **extra}


def _reference(**overrides):
    return {"producer_leaf": "root/a", "run": "r1", "round": 1, "local_id": "E1", **overrides}


def _json_fence(payload, tag="json"):
    return f"```{tag}\n{json.dumps(payload)}\n```\n"


def _flow_advisories(tmp_path, response):
    state, _ = _make_project(tmp_path)
    workflow = install_flow_workflow(state, tmp_path, reviewed=True)

    def runner(request):
        short = request["leaf"]["short_path"]
        if short == "flow/map":
            return {"status": "succeeded", "result": {"summary": "mapped", "artifacts": {"response": response}}}
        return {"status": "succeeded", "result": {"summary": f"ok {short}", "verdict": "approve"}}

    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj", "workflow": workflow, "goal": "Extract read-only advisory blockers",
            "auto_accept": True, "budget": {"wall_seconds": 60, "max_rounds": 1, "max_concurrency": 1},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "completed"
    blockers = run["advisory_blocker_handoffs"]
    for item in blockers:
        assert item["producer_leaf"] == "root/flow/map"
        assert item["authority_effect"] == "none"
        assert item["source"] == "current_round"
    return blockers


def test_advisory_blockers_extracted_from_standard_json_fence(tmp_path):
    valid = _advisory("FP8 scale cast stalls backward stream", "src/train.py#L88", "kernels-compile",
                      needed_result="Fused epilogue trace")
    wrapped = {"advisory_blocker_handoffs": [
        {**valid, "producer_leaf": "SPOOFED/PRODUCER", "authority_effect": "grant_write"},
        {**valid, "blocker": "Malformed advisory metadata", "needed_result": "invalid\0metadata"},
    ]}
    response = (
        "Unrelated metrics block:\n" + _json_fence({"step_ms": 340.5, "notes": "ignore unrelated json fence"})
        + "Unrelated bare list:\n" + _json_fence([{"step_ms": 340.5, "rank": 0}, {"blocker": "incomplete shape must be ignored"}])
        + "Structured handoff payload:\n" + _json_fence(wrapped, "JSON")
        + "Malformed fence:\n```json\n{not-json\n```\n"
    )
    blocker, = _flow_advisories(tmp_path, response)
    assert {name: blocker[name] for name in valid} == valid


def _invalid_advisories():
    return [
        *(_advisory(f"{name} round rejected", _reference(round=value)) for name, value in [
            ("Bool", True), ("Zero string", "0"), ("Negative string", "-5"),
            ("Non-digit string", "true"), ("Newline", "1\nFake"),
        ]),
        _advisory("NUL in dict evidence_ref rejected", _reference(local_id="E1\x00bad")),
        _advisory("Control char in dict evidence_ref rejected", _reference(local_id="E1\nspoof")),
        _advisory("Control char in string evidence_ref rejected", "src/train.py#L1\nspoof"),
        _advisory("Unknown extra key in dict evidence_ref rejected", _reference(extra="forged")),
        _advisory("Non-string part rejected", _reference(producer_leaf=123)),
        _advisory("Oversized dict evidence_ref rejected", _reference(producer_leaf="a" * 120, run="b" * 120, local_id="c" * 30)),
        _advisory("Oversized string evidence_ref rejected", "x" * 257),
        _advisory("Conflicting alias keys rejected", _reference(leaf="root/b")),
        _advisory("Non-string needed_result rejected", "ok.py#L1", needed_result=True),
    ]


def test_advisory_blockers_bare_json_list_and_structured_evidence_ref(tmp_path):
    metric = {"metric": "mfu", "value": 0.2129}
    mixed = _advisory("Ignore heterogeneous object array", "src/train.py#L9", "kernels-compile")
    decision = _advisory("Decision record must not be extracted", "src/train.py#L10", "kernels-compile")
    bare = [
        _advisory("AllGather overlaps poorly with LayerNorm backward",
                  _reference(producer_leaf="root/probe/inventory", run="run-abc"), "moe-overlap",
                  producer_leaf="SPOOFED/LEAF", authority_effect="grant_shell", needed_result="Stream overlap timeline"),
        _advisory("Fused epilogue missing BF16 cast path",
                  {"leaf": "root/flow/map", "run_id": "run-def", "round": 2, "id": "H2"}, "kernels-compile"),
        _advisory("Plain string evidence ref in bare json list", "src/train.py#L42", "memory-tuning"),
        *_invalid_advisories(),
    ]
    wrapped = _advisory("Wrapped blocker_handoffs item", _reference(
        producer_leaf="root/flow/map", run="r9", round="01", local_id="G4"), "cuda-graphs")
    response = "".join(f"{label}:\n" + _json_fence(payload) for label, payload in [
        ("Unrelated primitive array", [1, 2, 3]),
        ("Unrelated object array", [metric]),
        ("Mixed non-dict array", [1, _advisory("ignore mixed", "x#L1")]),
        ("Heterogeneous object array", [metric, mixed]),
        ("Unrelated decisions", {"advisory_blocker_handoffs_decisions": [decision]}),
        ("Bare list", bare),
        ("Wrapped blocker_handoffs", {"blocker_handoffs": [wrapped]}),
    ])
    blockers = _flow_advisories(tmp_path, response)
    assert [item["evidence_ref"] for item in blockers] == [
        "root/probe/inventory@run-abc/1:E1", "root/flow/map@run-def/2:H2", "src/train.py#L42", "root/flow/map@r9/1:G4",
    ]


def test_advisory_aliases_and_leading_zero_round_share_one_identity():
    canonical = "root/probe/inventory@run-abc/1:E1"
    entries = [_advisory("Shared overlap bottleneck", ref, "moe-overlap") for ref in (
        canonical,
        _reference(producer_leaf="root/probe/inventory", run="run-abc"),
        {"leaf": "root/probe/inventory", "run_id": "run-abc", "round": "01", "id": "E1"},
    )]
    deduped, = _feedback._normalize_extracted_advisory_items(entries, "root/flow/map", 1, 1)
    assert deduped["evidence_ref"] == canonical
    for entry in entries:
        single, = _feedback._normalize_extracted_advisory_items([entry], "root/flow/map", 1, 1)
        assert single["id"] == deduped["id"]


@pytest.mark.parametrize("ref", ["src/train.py#L1\r", _reference(run="r1\r"), _reference(round="1\n")],
                         ids=["plain", "run", "round"])
def test_advisory_evidence_ref_rejects_trailing_controls(ref):
    assert _feedback._normalize_evidence_ref(ref) is None


def test_advisory_bare_array_caps_each_leaf_at_sixteen_items():
    entries = [_advisory(f"Blocker #{i}", _reference(producer_leaf="root/probe", local_id=f"E{i}"), "kernels-compile")
               for i in range(20)]
    candidates = _feedback._extract_advisory_candidates_from_text(_json_fence(entries).rstrip("\n"))
    bounded = _feedback._normalize_extracted_advisory_items(candidates, "root/flow/map", 1, 1)
    assert [item["evidence_ref"] for item in bounded] == [f"root/probe@r1/1:E{i}" for i in range(16)]
    assert all(item["authority_effect"] == "none" and item["producer_leaf"] == "root/flow/map" for item in bounded)


@pytest.mark.parametrize(("opening", "blocker", "ref", "closing"), [
    ("Do not treat inline ```json", "spoofed", "a.py#L1", "\n```"),
    ("```json", "inline close", "a.py#L2", "```"),
    ("```json", "trailing close", "a.py#L3", "\n```not-a-close"),
])
def test_advisory_fence_requires_line_start_anchors(opening, blocker, ref, closing):
    payload = json.dumps([_advisory(blocker, ref, "kernels")])
    assert _feedback._extract_advisory_candidates_from_text(f"{opening}\n{payload}{closing}\n") == []


@pytest.mark.parametrize(("eol", "padding"), [("\n", ""), ("\r\n", "  ")], ids=["lf", "crlf"])
def test_advisory_fence_keeps_embedded_backticks(eol, padding):
    payload = [_advisory("Keep ```inline-code``` inside string intact", "src/train.py#L77", "kernels-compile")]
    response = eol.join(["Findings:", "```json", json.dumps(payload), "```" + padding, ""])
    assert _feedback._extract_advisory_candidates_from_text(response) == payload


def test_advisory_fence_linear_time_and_boundary_cases(tmp_path: Path):
    # Adversarial 80 KiB unclosed fence flood must finish in strict O(N) linear time (< 1.0 s) and yield [].
    state, _ = _make_project(tmp_path)
    flood = "```json\n" * 10_000
    t0 = time.monotonic()
    direct_candidates = _feedback._extract_advisory_candidates_from_text(flood)
    leaf_blockers = _feedback.extract_advisory_blockers_for_leaf(
        state,
        {"round": 1},
        {"path": "root/flow/map"},
        {"used_custom_runner": True, "response_excerpt": flood, "attempts": 1},
    )
    elapsed = time.monotonic() - t0
    assert direct_candidates == []
    assert leaf_blockers == []
    assert elapsed < 1.0

    # Empty fences, EOF opening fence without newline, and adjacent LF/CRLF fences stay exact.
    assert _feedback._extract_advisory_candidates_from_text("```json\n```\n```json\r\n```\r\n```json") == []
    first = {"blocker": "First adjacent", "suggested_direction": "kernels-compile", "evidence_ref": "a.py#L1"}
    second = {"blocker": "Second adjacent", "suggested_direction": "moe-overlap", "evidence_ref": "b.py#L2"}
    adjacent_lf = f"```json\n{json.dumps([first])}\n```\n```json\n{json.dumps([second])}\n```"
    adjacent_crlf = f"```json\r\n{json.dumps([first])}\r\n```\r\n```json\r\n{json.dumps([second])}\r\n```"
    assert _feedback._extract_advisory_candidates_from_text(adjacent_lf) == [first, second]
    assert _feedback._extract_advisory_candidates_from_text(adjacent_crlf) == [first, second]


def test_advisory_fence_ignores_unencodable_raw_text_and_keeps_next_block():
    valid = {"blocker": "重叠检查 𠮷", "suggested_direction": "kernels-compile", "evidence_ref": "notes.md#L1"}
    unencodable = {**valid, "blocker": "Incomplete character " + chr(0xD800)}
    raw_bad = json.dumps([unencodable], ensure_ascii=False)
    raw_good = json.dumps([valid], ensure_ascii=False)
    response = f"```json\n{raw_bad}\n```\n```json\n{raw_good}\n```"

    assert _feedback._extract_advisory_candidates_from_text(response) == [valid]


def test_unencodable_optional_advisories_preserve_durable_leaf_completion(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    valid = {
        "blocker": "保留原文 e\u0301 𠮷",
        "suggested_direction": "记录方向",
        "needed_result": "原样读回",
        "evidence_ref": "复盘.md#L1",
    }
    incomplete_character = chr(0xD800)
    entries = [
        {**valid, "blocker": "Incomplete character " + incomplete_character},
        valid,
        {**valid, "suggested_direction": incomplete_character},
        {**valid, "needed_result": "x" * 512 + incomplete_character},
        {**valid, "evidence_ref": {
            "producer_leaf": "root/author", "run": "r1", "round": 1, "local_id": incomplete_character,
        }},
    ]
    response = "```json\n" + json.dumps(entries, ensure_ascii=True) + "\n```"

    run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": install_reader(state, tmp_path, "author"), "goal": "Verify original Unicode"},
        options=engine.StartOptions(
            leaf_runner=lambda _: {
                "status": "succeeded",
                "result": {"summary": "完整结果", "artifacts": {"response": response}},
            },
        ),
    )

    original = engine.inspect_run(state, run["run_id"])
    assert original["status"] == "awaiting_acceptance"
    completed = original["node_states"]["root/author"]
    assert completed["status"] == "completed" and completed["last_run_id"]
    assert completed["summary"] == "完整结果"
    assert completed["response_excerpt"] == response
    retained, = original["advisory_blocker_handoffs"]
    assert {name: retained[name] for name in valid} == valid
    assert retained["authority_effect"] == "none"


@pytest.mark.parametrize(
    ("mode", "mismatch"),
    [
        ("text-only", True),
        pytest.param(
            "task-mcp",
            False,
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Task MCP scope admission requires Linux or WSL2"),
        ),
    ],
)
def test_start_run_with_review_packet_verifies_and_freezes_candidate_evidence(tmp_path: Path, mode, mismatch):
    from ergora.review import packets as review_packets

    state, repo = _make_project(tmp_path)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True, env=env)
    (repo / "AGENTS.md").write_text("# Repo guide\n", encoding="utf-8", newline="\n")
    (repo / "app.py").write_text("def compute(x):\n    return x + 1\n", encoding="utf-8", newline="\n")
    (repo / "caller.py").write_text("from app import compute\nVALUE = compute(1)\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True, env=env)
    base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    (repo / "app.py").write_text("def compute(x):\n    return x * 2\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "candidate"], cwd=repo, check=True, capture_output=True, env=env)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    req_file = tmp_path / "requirements.md"
    req_file.write_text("Double x instead of adding 1.\n", encoding="utf-8", newline="\n")
    check_log = tmp_path / "pytest.log"
    declared = (base_sha if mismatch else head_sha)[:9]
    log_text = f"HEAD={declared}\n1 passed in 0.05s\n"
    check_log.write_text(log_text, encoding="utf-8", newline="\n")
    packet_dir = tmp_path / "review-packet"
    prepared = review_packets.prepare(
        repo,
        repository_id="demo-proj",
        base=base_sha,
        head=head_sha,
        requirements=req_file,
        destination=packet_dir,
        context_paths=["caller.py"],
        evidence=[check_log],
    )

    started = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "engineering-review",
            "goal": "Review prepared local packet",
            "mode": mode,
        },
        options=engine.StartOptions(auto_advance=False, review_packet=packet_dir, review_tier="full"),
    )
    meta = started["initial_context"]["review_packet"]
    assert meta["packet_sha256"] == prepared["packet_sha256"]
    assert meta["changed_paths"] == ["app.py"]
    assert meta["context_paths"] == ["caller.py"]
    assert meta["evidence_names"] == ["pytest.log"]
    ev_names = [item["name"] for item in started["initial_context"]["evidence_files"]]
    assert any(name.endswith("-summary.md") for name in ev_names)
    assert any(name.endswith("-diff.patch") for name in ev_names)
    assert any("pytest.log" in name for name in ev_names)
    assert started["admission"]["context"]["review_packet"]["packet_sha256"] == prepared["packet_sha256"]

    diagnostics = [d for d in started["admission"]["diagnostics"] if d["code"] == "evidence_head_mismatch"]
    assert len(diagnostics) == int(mismatch)
    summary = next(item["text"] for item in started["initial_context"]["evidence_files"] if item["name"].endswith("-summary.md"))
    if mismatch:
        assert all(value in diagnostics[0]["message"] for value in ("pytest.log", declared, head_sha))
        assert diagnostics[0]["message"] in summary
    assert "operator-supplied-unverified" in summary
    original = (repo / "caller.py").read_bytes()
    (repo / "caller.py").unlink()
    inspected = []

    def inspect_material(attempt):
        prepared = workflow_definitions.inspect_input(attempt["input_dir"], material=True)
        if mode == "task-mcp":
            request = prepared["request"]
            entry, = (item for item in request["operator_evidence"] if item["name"].endswith("caller.py"))
            handle = request["attachment_inventory"]["files"][entry["uri"]]
            assert workflow_definitions.read_attachment(Path(prepared["inventory_root"]), handle) == original
        else:
            prompt = (attempt["input_dir"] / "prompt.txt").read_bytes()
            assert original in prompt and log_text.encode() in prompt
        inspected.append(attempt["leaf"]["path"])
        return {"status": "succeeded", "result": {"summary": "checked", "verdict": "approve"}}

    for ticket in prepare_review_inputs(state, started):
        inspect_material(vars(ticket))
    assert len(inspected) == 4

    # Tampering with packet.json must fail closed before reserving any run.
    (packet_dir / "packet.json").write_text('{"tampered": true}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Local review packet at /: Additional properties are not allowed.*tampered"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "engineering-review",
                "goal": "Reject tampered packet",
            },
            options=engine.StartOptions(auto_advance=False, review_packet=packet_dir),
        )


def test_group_review_findings_groups_by_file_and_severity_without_lossy_merge():
    grouped = autopilot_cli.group_review_findings([
        {"file": "b.py", "line": 42, "severity": "P2", "leaf": "code-quality", "agent_run_id": "r1", "summary": "nit"},
        {"file": "a.py", "line": 10, "severity": "P1", "leaf": "architecture", "agent_run_id": "r2", "summary": "boundary"},
        {"file": "a.py", "line": 10, "severity": "P0", "leaf": "correctness", "agent_run_id": "r3", "summary": "crash"},
        {"file": "", "line": 0, "severity": "high", "leaf": "test-quality", "agent_run_id": "r4", "summary": "missing test"},
    ])
    assert [group["file"] for group in grouped] == ["a.py", "b.py", "(general)"]
    assert [(item["severity"], item["leaf"], item["agent_run_id"]) for item in grouped[0]["findings"]] == [
        ("P0", "correctness", "r3"),
        ("P1", "architecture", "r2"),
    ]


_FINDING = {"trigger": "Load a narrow input into a wide layer", "file": "shape.py", "line": 12, "severity": "P1", "summary": "Width mismatch", "fix": "Project width"}
def test_review_findings_merge_only_exact_matches_and_preserve_sources():
    first = {**_FINDING, "axis": "architecture", "leaf": "root/architecture", "agent_run_id": "r1"}
    second = {**_FINDING, "axis": "correctness", "leaf": CORRECTNESS, "agent_run_id": "r2"}
    variations = [{"trigger": "Load a wide input into a narrow layer"}, {"severity": "P0"}, {"summary": "Loses tokens"}, {"fix": "Reject input"}, {"line": 13},
                  {"summary": "Width  mismatch"}, {"fix": "project width"}, {"file": " shape.py"}]
    rows = [first, second, {**second, "agent_run_id": "r3"}, *({**second, **change} for change in variations)]
    grouped = autopilot_cli.group_review_findings(rows)
    entries = [item for group in grouped for item in group["findings"]]
    assert len(entries) == 1 + len(variations)
    merged, = [item for item in entries if all(item[k] == v for k, v in _FINDING.items())]
    assert merged["axes"] == ["architecture", "correctness"]
    assert merged["leaves"] == ["root/architecture", CORRECTNESS]
    assert merged["agent_run_ids"] == ["r1", "r2", "r3"]
    assert (merged["leaf"], merged["agent_run_id"]) == ("root/architecture", "r1")
    assert "axes" not in first and "axes" not in second


def test_review_finding_ids_stay_bound_to_their_sources_after_grouping():
    rows = [{**_FINDING, "leaf": path, "agent_run_id": run_id, "finding_id": key * 64}
            for path, run_id, keys in [(CORRECTNESS, "r1", "ab"), ("root/architecture", "r2", "c")] for key in keys]
    summary = "\n".join(autopilot_cli._finding_lines(rows, {}))
    assert summary.count(_FINDING["summary"]) == 1
    for key in "ab":
        assert f"(root/correctness | r1) finding_id={key * 64}" in summary
    assert f"(root/architecture | r2) finding_id={'c' * 64}" in summary


@pytest.mark.parametrize("response", ["{broken", "## Review", "[]", "{}", '{"findings": {}}',
                                      '{"findings": [false]}', {"omitted": True}, None])
def test_malformed_review_findings_visible_only_for_expected_json(response):
    run = {"workflow": {"response_contract": "engineering-review-v1"},
           "leaves": [{"path": CORRECTNESS, "role": "reviewer", "response_contract": "engineering-review-v1"}],
           "node_states": {CORRECTNESS: {"status": "completed", "last_run_id": "r1", "response_excerpt": response}}}
    assert "malformed JSON findings from root/correctness (r1)" in autopilot_cli.format_run_human(run)


def test_surrogate_axis_cannot_break_human_review_status():
    leaf = "root/structure-and-quality"
    bad = {**_FINDING, "axis": "\ud800", "summary": "Invalid axis"}
    payload = json.dumps({"findings": [bad, {**_FINDING, "axis": "architecture"}], "evidence": [], "limitations": []})
    run = {"workflow": {"preset": "engineering-review", "id": "ergora-orthogonal-review-compact",
                        "response_contract": "engineering-review-v1"},
           "leaves": [{"path": leaf, "role": "reviewer", "response_contract": "engineering-review-v1"}],
           "node_states": {leaf: {"status": "completed", "last_run_id": "r1", "response_excerpt": payload}}}
    rendered = autopilot_cli.format_run_human(run).encode("utf-8")
    assert b"malformed JSON findings" in rendered and b"Invalid axis" not in rendered
    assert b"root/structure-and-quality [architecture]" in rendered
    grouped, = autopilot_cli.group_review_findings([{**bad, "leaf": leaf}])
    assert grouped["findings"][0]["leaf_labels"] == [leaf]


def test_other_workflows_allow_reviewer_markdown_but_surface_broken_json():
    node = {"status": "completed", "last_run_id": "r1", "response_excerpt": "## Review"}
    run = {"workflow": {"preset": "dev-loop"}, "leaves": [{"path": "root/review", "role": "reviewer"}],
           "node_states": {"root/review": node}, "round": 1,
           "acceptance_report": {"round": 1, "leaf_results": [{"node": "root/review", "agent_run_id": "r1"}]}}
    assert "Review findings:" not in autopilot_cli.format_run_human(run)
    node["response_excerpt"] = "{broken"
    assert "malformed JSON findings from root/review (r1)" in autopilot_cli.format_run_human(run)


@pytest.mark.parametrize(("bad_file", "line"), [
    ("operator-evidence/0001/" + "a" * 64 + ".txt", 186),
    ("operator-evidence/0001", 0),
    ("", 12),
    ("   ", 0),
])
def test_orthogonal_review_flags_opaque_or_invalid_finding_file_paths(bad_file, line):
    payload = json.dumps({"findings": [{**_FINDING, "axis": "correctness", "file": bad_file, "line": line}],
                          "evidence": [], "limitations": []})
    run = {"workflow": {"response_contract": "engineering-review-v1"},
           "leaves": [{"path": CORRECTNESS, "role": "reviewer", "response_contract": "engineering-review-v1"}],
           "node_states": {CORRECTNESS: {"status": "completed", "last_run_id": "r1", "response_excerpt": payload}}}
    rendered = autopilot_cli.format_run_human(run)
    assert "malformed JSON findings from root/correctness (r1)" in rendered
    assert "Width mismatch" in rendered


def test_orthogonal_review_accepts_canonical_repo_packet_and_general_finding_paths():
    packet_finding = {**_FINDING, "file": "review-packet-decc0bc5802d-summary.md", "line": 186}
    general_finding = {**_FINDING, "file": "", "line": 0, "summary": "Missing verified CI check", "fix": "Attach log"}
    correctness = json.dumps({"findings": [{**_FINDING, "axis": "correctness"}, {**packet_finding, "axis": "correctness"},
                                           {**general_finding, "axis": "correctness"}],
                              "evidence": [], "limitations": []})
    test_quality = json.dumps({"findings": [{**packet_finding, "axis": "test-quality"}],
                               "evidence": [], "limitations": []})
    run = {"workflow": {"response_contract": "engineering-review-v1"},
           "leaves": [{"path": path, "role": "reviewer", "response_contract": "engineering-review-v1"}
                      for path in (CORRECTNESS, "root/test-quality")],
           "node_states": {
               CORRECTNESS: {"status": "completed", "last_run_id": "r1", "response_excerpt": correctness},
               "root/test-quality": {"status": "completed", "last_run_id": "r2", "response_excerpt": test_quality},
           }}
    rendered = autopilot_cli.format_run_human(run)
    assert "malformed JSON findings" not in rendered
    assert "  review-packet-decc0bc5802d-summary.md\n" in rendered
    assert "  (general)\n" in rendered
    packet_line = next(line for line in rendered.splitlines() if "line 186" in line)
    assert "root/correctness, root/test-quality" in packet_line and "r1, r2" in packet_line


@pytest.mark.parametrize("inline", [False, True])
def test_shell_free_hotspot_from_selected_review_packet(tmp_path, monkeypatch, inline):
    from fixtures.review_support import make_packet_source

    from ergora.review import packets

    repo, _, options = make_packet_source(tmp_path)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    directory = tmp_path / "packet"
    selected = packets.prepare(repo, destination=directory, **options)
    doc = workflow_definition("packet-analysis", [{"id": "scan", "operation": "tool", "capability": "review.hotspots",
              "depends_on": [], "inputs": {"request": {"input": "request"}}}])
    doc["inputs"] = ["request"]
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow", doc))
    config = {"project": "demo", "workflow": doc["id"], "goal": "Analyze the packet"}
    if inline:
        import tempfile

        client = pytest.importorskip("fastapi.testclient")
        from ergora.interfaces.http.web import create_app

        link = tmp_path / "linked-temp"
        link.symlink_to(tmp_path, target_is_directory=True)
        monkeypatch.setenv("TMPDIR", str(link))
        monkeypatch.setattr(tempfile, "tempdir", None)
        assert Path(tempfile.gettempdir()) == link
        with client.TestClient(create_app(state.root), base_url="http://127.0.0.1", headers={"X-Ergora-Request": "1"}) as http:
            url = "/api/autopilot/runs"
            response = http.post(url, json={"config": config, "review_packet": json.loads((directory / "packet.json").read_bytes()),
                                            "advance": False})
            assert response.status_code == 200, response.text
            run_id = response.json()["run_id"]
            assert response.json()["node_states"]["root/scan"]["status"] != "completed"
            advanced = http.post(f"{url}/{run_id}/advance")
            assert advanced.status_code == 200, advanced.text
            run = advanced.json()
    else:
        run = engine.start_run(state, raw_config=config, options=engine.StartOptions(review_packet=directory))
    frozen = _store.run_dir(state, run["run_id"]) / "artifacts" / f"review-packet-{selected['packet_sha256'][:12]}"
    assert (frozen / "packet.json").read_bytes() == (directory / "packet.json").read_bytes()
    assert run["pending_decision"]["kind"] == "final_acceptance"
    assert run["node_states"]["root/scan"]["status"] == "completed"
    binding = run["admission"]["tool_bindings"]["root/scan"]
    assert binding["request"] == {"directory": str(frozen), "packet_sha256": selected["packet_sha256"]}
    assert not run["leaves"][0]["permissions"]["shell"]


def test_hotspot_packets_survive_admission_rollback_and_share_only_identical_snapshots(tmp_path, monkeypatch):
    from fixtures.review_support import make_packet_source

    from ergora.review import packets

    repo, _, options = make_packet_source(tmp_path)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    requests = {}
    for name in ("first", "second"):
        directory = tmp_path / name
        options["requirements"].write_text(f"Review {name}")
        selected = packets.prepare(repo, destination=directory, **options)
        requests[name] = {"directory": str(directory), "packet_sha256": selected["packet_sha256"]}
    duplicate = tmp_path / "duplicate"
    duplicate.mkdir()
    (duplicate / "packet.json").write_bytes((tmp_path / "first" / "packet.json").read_bytes())
    requests["again"] = {**requests["first"], "directory": str(duplicate)}
    doc = workflow_definition("packet-analysis", [
        {"id": name, "operation": "tool", "capability": "review.hotspots",
         "depends_on": [], "inputs": {"request": {"input": name}}} for name in requests
    ])
    doc["inputs"] = list(requests)
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow", doc))
    config = {"project": "demo", "workflow": doc["id"], "goal": "Compare", "inputs": {"extra": requests}}
    original = json.loads(json.dumps(config))
    opts = engine.StartOptions(allowed_tools=("review.hotspots",), auto_advance=False)

    def fail_manifest(*args, **kwargs):
        raise OSError("Cannot publish manifest")

    with monkeypatch.context() as patch:
        patch.setattr(workflow_definitions, "prepare_manifest", fail_manifest)
        with pytest.raises(OSError, match="Cannot publish manifest"):
            engine.start_run(state, raw_config=config, options=opts)
    assert config == original and not engine.list_runs(state)
    run = engine.start_run(state, raw_config=config, options=opts)
    assert config == original
    artifacts = _store.run_dir(state, run["run_id"]) / "artifacts"
    assert len(list(artifacts.glob("review-packet-*"))) == 2
    for name, request in requests.items():
        binding = run["admission"]["tool_bindings"][f"root/{name}"]
        frozen = artifacts / f"review-packet-{request['packet_sha256'][:12]}"
        assert binding["intent"]["directory"] == binding["request"]["directory"] == str(frozen)
        assert (frozen / "packet.json").read_bytes() == (Path(request["directory"]) / "packet.json").read_bytes()
    advanced = engine.advance_run(state, run["run_id"])
    assert all(node["status"] == "completed" for node in advanced["node_states"].values())


@pytest.mark.skipif(sys.platform != "linux", reason="Frozen repository views require Linux")
def test_repo_view_packet_head_config_and_cli(tmp_path, capsys):
    from fixtures.review_support import make_packet_source, packet_git

    import ergora.agents.mcp.scope as mcp_scope
    import ergora.agents.mcp.view as mcp_view
    from ergora.agents.repository import repo_views
    from ergora.review import packets

    repo, anchor, options = make_packet_source(tmp_path)
    directory = tmp_path / "packet"
    packets.prepare(repo, destination=directory, **options)
    packet_git(repo, "checkout", "--detach", anchor)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    config = {"project": "demo", "workflow": "engineering-review", "goal": "Review selected source"}
    view = {"commit": "packet-head", "paths": ["caller.py"]}
    selected = {**config, "inputs": {"repo_view": view}}
    with pytest.raises(ValueError, match="packet-head requires --review-packet"):
        engine.start_run(state, raw_config=selected)
    with pytest.raises(ValueError, match="view differs from packet head"):
        engine.start_run(state, raw_config=selected,
                         options=engine.StartOptions(review_packet=directory, repo_view=anchor, auto_advance=False))
    run = engine.start_run(state, raw_config=selected, options=engine.StartOptions(review_packet=directory, auto_advance=False))
    file = tmp_path / "review.json"
    file.write_text(json.dumps(config))
    args = ["--home", str(state.root), "workflow", "autopilot", "start", str(file), "--no-advance", "--repo-view"]
    assert cli.main(args) != 0
    assert "requires --review-packet" in capsys.readouterr().err
    assert cli.main([*args, "--review-packet", str(directory)]) == 0
    cli_run = json.loads(capsys.readouterr().out)
    for idx, (admitted, paths) in enumerate(((run, ["caller.py"]), (cli_run, None))):
        frozen = admitted["initial_context"]["repo_view"]
        assert frozen["commit"] == admitted["config"]["inputs"]["repo_view"]["commit"] == options["head"]
        root = _store.run_dir(state, admitted["run_id"])
        descriptor = json.loads((root / "artifacts/repo-view.json").read_bytes())
        assert descriptor["paths"] == paths
        assert descriptor["mode"] == "git-objects"
        assert not (root / "artifacts/repo/caller.py").exists()
        repo_views.verify_repo_materialization(descriptor, check_git=True)
        leaf_in = tmp_path / f"rv-{idx}.input"
        workflow_definitions.prepare_input_from_manifest(
            root / "manifest", admitted["leaves"][0]["path"], b"Review", leaf_in, 65_536,
        )
        scope_file = tmp_path / f"rv-{idx}.scope.json"
        frozen_scope = mcp_scope.freeze(
            workflow_definitions.inspect_input(leaf_in, material=True),
            f"{idx + 1}" * 32,
            scope_file,
            repo_view=descriptor,
        )
        with mcp_view.ResourceView.load(scope_file, frozen_scope["sha256"]) as mounted:
            assert mounted.read("repo/caller.py")["content"].encode() == packet_git(repo, "show", f"{options['head']}:caller.py")
            if paths is None:
                assert (
                    mounted.read("repo/src/train.py")["content"].encode()
                    == packet_git(repo, "show", f"{options['head']}:src/train.py")
                    != (repo / "src/train.py").read_bytes()
                )
    profiles.save_profile(state, "review", config)
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", "--profile", "review",
                     "--repo-view", anchor, "--no-advance"]) == 0
    assert json.loads(capsys.readouterr().out)["initial_context"]["repo_view"]["commit"] == anchor
    other = tmp_path / "unrelated"
    other.mkdir()
    packet_git(other, "init", "-q")
    projects.create(state, "other", other)
    with pytest.raises(ValueError, match="Cannot freeze repo_view"):
        engine.start_run(state, raw_config={**selected, "project": "other"}, options=engine.StartOptions(review_packet=directory))


@pytest.mark.parametrize("preset", ["evidence-report"])
def test_bundled_proposal_coverage(tmp_path, preset):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": preset, "goal": "Classify leaves"},
                           options=engine.StartOptions(auto_advance=False))
    admission = run["admission"]
    assert admission["coverage"]["coverage_status"] == "proposal-leaves"
    assert admission["coverage"]["declared_leaves"] == [leaf["path"] for leaf in run["leaves"]]
    assert not any(row["code"] == "workflow_coverage_unclassified" for row in admission["diagnostics"])


@pytest.mark.skipif(sys.platform != "linux", reason="Stage-2 workspace-task-mcp requires Linux")
@pytest.mark.parametrize(
    ("preset", "expected_status"),
    [
        ("template-forge", "workspace-loop"),
        ("training-optimization-loop", "optimization-loop"),
        ("dev-loop", "workspace-loop"),
    ],
)
def test_bundled_workspace_loop_coverage(tmp_path, preset, expected_status):
    from fixtures.review_support import packet_commit, packet_git

    state, repo = _make_project(tmp_path)
    packet_git(repo, "add", ".")
    packet_commit(repo, "Clean workspace baseline")
    run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": preset, "goal": "Classify workspace leaves", "workspace_dir": str(repo)},
        options=engine.StartOptions(auto_advance=False),
    )
    admission = run["admission"]
    assert admission["coverage"]["coverage_status"] == expected_status
    assert admission["coverage"]["declared_leaves"] == [leaf["path"] for leaf in run["leaves"]]
    assert not any(row["code"] == "workflow_coverage_unclassified" for row in admission["diagnostics"])


def _rca_project(tmp_path):
    state, repo = _make_project(tmp_path)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "untouched.py").write_text("CANONICAL_OWNER = 42\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "add untouched owner"], cwd=repo, check=True)

    rca_skills = {
        "root/develop": "ergora-root-cause-diagnosis",
        "root/review": "ergora-root-cause-diagnosis",
    }
    cfg = profiles.normalize_config(
        {
            "project": "demo-proj",
            "workflow": "dev-loop",
            "goal": "Fix root cause",
            "workspace_dir": str(repo),
            "leaf_skills": rca_skills,
        },
    )
    return state, repo, rca_skills, cfg


@pytest.mark.skipif(sys.platform != "linux", reason="Stage-2 workspace-task-mcp and frozen repo_view require Linux")
def test_dev_loop_with_rca_leaf_skills_budget_revision_and_diagnosis_only(tmp_path):
    import ergora.agents.mcp.scope as mcp_scope
    import ergora.agents.mcp.view as mcp_view
    from ergora.autopilot.state import _store

    state, repo, rca_skills, cfg = _rca_project(tmp_path)
    assert cfg["budget"]["wall_seconds"] == 7200
    assert cfg["budget"]["max_rounds"] == 6
    assert cfg["budget"]["leaf_timeout_seconds"] == 2400

    # Fail closed with workspace_handoff_required when workspace_dir is omitted.
    blocked = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "dev-loop",
            "goal": "Fix without workspace",
            "leaf_skills": rca_skills,
        },
        options=engine.StartOptions(
            leaf_runner=lambda _: {"status": "succeeded", "summary": "should not run"},
        ),
    )
    assert blocked["status"] == "awaiting_decision"
    assert blocked["pending_decision"]["kind"] == "workspace_handoff_required"
    assert blocked["pending_decision"]["options"] == ["abort"]

    seen: list[tuple[int, str]] = []

    def fix_runner(attempt):
        seen.append((attempt["round"], attempt["leaf"]["path"]))
        if attempt["leaf"]["path"] == "root/develop":
            ws = attempt["workspace_dir"]
            if attempt["round"] == 1:
                (ws / "buggy.py").write_text("# [DEBUG-probe] temp\ndef fix(): return 0\n", encoding="utf-8")
                subprocess.run(["git", "add", "buggy.py"], cwd=ws, check=True)
                subprocess.run(["git", "commit", "-qm", "r1 decoy"], cwd=ws, check=True)
                return {"status": "succeeded", "result": {"summary": "r1 attempt"}}
            (ws / "buggy.py").write_text("def fix(): return 42\n", encoding="utf-8")
            subprocess.run(["git", "add", "buggy.py"], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-qm", "fix true root cause"], cwd=ws, check=True)
            drop = attempt.get("round_evidence_dir")
            if drop is not None:
                head = ws_identity.git_head(ws)
                (drop / "verify.txt").write_text(f"HEAD={head}\nEXIT=0\n", encoding="utf-8")
            return {"status": "succeeded", "result": {"summary": "r2 root cause fixed"}}
        if attempt["round"] == 1:
            return {
                "status": "succeeded",
                "result": {
                    "summary": "Leftover [DEBUG-probe] and missing RED repro",
                    "decision": "request-changes",
                    "artifacts": {"response": "BLOCKER: buggy.py:1 leaves [DEBUG-probe]"},
                },
            }
        return {"status": "succeeded", "result": {"summary": "Verified RED->GREEN fix", "decision": "approve"}}

    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Diagnose and fix root cause",
            "leaf_skills": rca_skills,
            "auto_accept": True,
            "budget": {"max_rounds": 3},
        },
        options=engine.StartOptions(leaf_runner=fix_runner),
    )
    assert run["status"] == "completed" and run["round"] == 2
    assert set(run["admission"]["leaf_skills"]) == {"root/develop", "root/review"}
    assert seen == [
        (1, "root/develop"),
        (1, "root/review"),
        (2, "root/develop"),
        (2, "root/review"),
    ]
    run_dir = _store.run_dir(state, run["run_id"])
    artifact = run["node_states"]["root/develop"]["workspace_artifact"]
    reviewer_leaf = next(item for item in run["leaves"] if item["path"] == "root/review")
    external, repo_view = _views.leaf_read_grants(
        run_dir, run, reviewer_leaf, extra_grants=(None, [artifact]), verify=True,
    )
    assert external is not None and artifact["uri"] in external
    assert repo_view is not None and repo_view["commit"] == ws_identity.git_head(repo)
    assert repo_view["mode"] == "git-objects"
    review_in = tmp_path / "debug-review.input"
    workflow_definitions.prepare_input_from_manifest(
        run_dir / "manifest", reviewer_leaf["path"], b"Audit debug fix", review_in, 65_536,
    )
    scope_path = tmp_path / "debug-review.scope.json"
    frozen = mcp_scope.freeze(
        workflow_definitions.inspect_input(review_in, material=True),
        "3" * 32,
        scope_path,
        external_artifacts=external,
        repo_view=repo_view,
    )
    view = mcp_view.ResourceView.load(scope_path, frozen["sha256"])
    assert {"repo/untouched.py", "repo/buggy.py"}.issubset(view.repo_files)
    assert any(hit["uri"] == "repo/untouched.py" for hit in view.grep("CANONICAL_OWNER")["hits"])
    assert view.grep("[DEBUG-")["hits"] == []

    # Diagnosis-only mode via attached RCA Skill: unchanged HEAD + dropped receipt freezes repo_view and approves.
    head_before = ws_identity.git_head(repo)

    def diag_runner(attempt):
        if attempt["leaf"]["path"] == "root/develop":
            drop = attempt.get("round_evidence_dir")
            if drop is not None:
                (drop / "diagnosis.txt").write_text(f"HEAD={head_before}\nRED_REPRO=failed_as_reported\n", encoding="utf-8")
            return {"status": "succeeded", "result": {"summary": "Diagnosis proven; code untouched"}}
        return {"status": "succeeded", "result": {"summary": "Diagnosis verified", "decision": "approve"}}

    diag_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Diagnosis-only: prove root cause without modifying code",
            "leaf_skills": rca_skills,
            "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=diag_runner),
    )
    assert diag_run["status"] == "completed" and diag_run["round"] == 1
    assert ws_identity.git_head(repo) == head_before
    diag_receipt = diag_run["node_states"]["root/develop"]["workspace_receipt"]
    assert diag_receipt["round_start_head"] == diag_receipt["round_end_head"] == head_before
    assert diag_receipt["git_status_short"] == []
    assert any(item["path"] == "diagnosis.txt" and item["included"] for item in diag_receipt["captured_evidence_files"])


def test_revise_from_requires_an_admitted_leaf(tmp_path):
    state, _ = _make_project(tmp_path)
    with pytest.raises(ValueError, match="revise_from must select an admitted leaf"):
        engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report",
                         "goal": "Revise selected leaves",
                         "loop": {"revise_from": "root/group/parallel-memory"}})


def test_human_pending_card_without_budget():
    run = {"status": "awaiting_decision", "pending_decision": {"decision_card": {"kind": "assumption_challenge"}}}
    human = autopilot_cli.format_run_human(run)
    assert "assumption_challenge" in human and "Budget left" not in human


def test_human_final_accept_wait_reason(tmp_path):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report",
                           "goal": "Report the evidence", "auto_accept": False},
                           options=engine.StartOptions(leaf_runner=lambda _: report_success("Report ready")))
    assert run["status"] == "awaiting_acceptance"
    waiting, = [row for row in engine.read_run_events(state, run["run_id"])["events"] if row["event"] == "checkpoint_waiting"]
    assert run["pending_decision"]["summary"] in autopilot_cli.format_stream_event_line(waiting)
    waiting["details"]["summary"] = "\x1b[31mReason\x1b[0m\n" + "a" * 400
    line = autopilot_cli.format_stream_event_line(waiting)
    assert "reason=Reason " in line and line.endswith("...") and "\x1b" not in line and "\n" not in line


def test_selective_revision_requires_fresh_feedback(tmp_path):
    state, _ = _make_project(tmp_path)
    config = {"project": "demo-proj", "workflow": "engineering-review",
              "goal": "Review the design", "loop": {"revise_from": "root/architecture"}, "auto_accept": True,
              "budget": {"max_rounds": 2}}
    metric = {"feedback_node": "root/correctness", "metric": "checks", "target": 1, "comparison": "at_least"}
    with pytest.raises(ValueError, match="must rerun the loop feedback_node"):
        engine.start_run(state, raw_config={**config, "loop": {**config["loop"], **metric}})

    def review(attempt):
        decision = "request-changes" if attempt["leaf"]["path"] == "root/correctness" else "approve"
        rows = [{**_FINDING, "axis": "correctness"}] if decision == "request-changes" else []
        response = json.dumps({"findings": rows, "evidence": [], "limitations": []})
        return {"status": "succeeded", "result": {"summary": decision, "decision": decision,
                                                 "artifacts": {"response": response}}}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=review))
    assert run["status"] == "awaiting_acceptance" and run["round"] == 1
    assert "root/correctness" in run["pending_decision"]["summary"]
    assert "revise" in run["pending_decision"]["options"]


def test_review_only_workflow_does_not_auto_loop_even_with_higher_max_rounds(tmp_path):
    state, _ = _make_project(tmp_path)
    calls: list[tuple[int, str]] = []

    def review(attempt):
        calls.append((attempt["round"], attempt["leaf"]["path"]))
        decision = "request-changes" if attempt["leaf"]["path"] == "root/correctness" else "approve"
        axis = attempt["leaf"]["short_path"]
        rows = [{**_FINDING, "axis": axis}] if axis in ("architecture", "correctness") else []
        if axis == "test-quality":
            rows = [{**_FINDING, "axis": axis, "line": True}, {**_FINDING, "axis": axis, "summary": "Loses tokens"}]
        response = json.dumps({"findings": rows, "evidence": ["shape.py"], "limitations": []})
        return {"status": "succeeded", "result": {"summary": f"verdict={decision}", "decision": decision,
                                                  "artifacts": {"response": response}}}

    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "engineering-review",
            "goal": "Review frozen candidate without pointless re-loops",
            "auto_accept": True,
            "budget": {"max_rounds": 3},
        },
        options=engine.StartOptions(leaf_runner=review),
    )
    assert run["status"] == "awaiting_acceptance"
    assert run["round"] == 1
    assert len(calls) == 4
    assert "contradictory engineering review" in run["pending_decision"]["summary"]
    before = canonical_sha256(run)
    rendered = autopilot_cli.format_run_human(run)
    assert canonical_sha256(run) == before
    assert rendered.count("Width mismatch") == 1 and "Loses tokens" in rendered
    merged = next(line for line in rendered.splitlines() if "Width mismatch" in line)
    for path in ("root/architecture", CORRECTNESS):
        assert path in merged and run["node_states"][path]["last_run_id"] in merged
    assert rendered.count("malformed JSON findings") == 2
    assert "malformed JSON findings from root/architecture" in rendered
    assert "malformed JSON findings from root/test-quality" in rendered
    assert "verdict=request-changes" in rendered and "verdict=approve" in rendered
    assert run["acceptance_report"]["all_reviews_approved"] is False


def _forge_project(tmp_path):
    from fixtures.review_support import packet_commit, packet_git

    state, repo = _make_project(tmp_path)
    packet_git(repo, "add", ".")
    return state, repo, packet_commit(repo, "Clean workspace baseline")


@pytest.mark.skipif(sys.platform != "linux", reason="Stage-2 workspace-task-mcp requires Linux")
def test_mixed_workspace_workflow_revise_from_reviewer_only_does_not_auto_loop(tmp_path):
    state, repo, head = _forge_project(tmp_path)
    mixed_calls: list[tuple[int, str]] = []

    def mixed_review(attempt):
        mixed_calls.append((attempt["round"], attempt["leaf"]["path"]))
        if attempt["leaf"]["role"] == "reviewer":
            return {"status": "succeeded", "result": {"summary": "blocked", "verdict": "request-changes"}}
        engine.record_host_check_receipt(state, attempt["run_id"], persistence.forge_writer_check(attempt, head))
        return {"status": "succeeded", "result": {"summary": "authored"}}

    mixed_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "template-forge",
            "workspace_dir": str(repo),
            "goal": "Revise_from pointing only at reviewer should not auto-loop",
            "auto_accept": True,
            "loop": {"revise_from": "root/adversarial-stress-auditor"},
            "budget": {"max_rounds": 3},
        },
        options=engine.StartOptions(leaf_runner=mixed_review),
    )
    assert mixed_run["status"] == "awaiting_acceptance"
    assert mixed_run["round"] == 1
    assert len(mixed_calls) == 2
    assert "review-only workflow" in mixed_run["pending_decision"]["summary"]


@pytest.mark.skipif(sys.platform != "linux", reason="Stage-2 workspace-task-mcp requires Linux")
def test_independent_reviewer_revision_guards_for_author_and_reviewer(tmp_path):

    state, repo, head = _forge_project(tmp_path)
    seen_tasks: dict[tuple[int, str], str] = {}

    def runner(attempt):
        key = (attempt["round"], attempt["leaf"]["path"])
        seen_tasks[key] = attempt["task_text"]
        if attempt["leaf"]["role"] == "reviewer":
            verdict = "request-changes" if attempt["round"] == 1 else "approve"
            return {"status": "succeeded", "result": {"summary": f"round {attempt['round']} verdict", "verdict": verdict}}
        engine.record_host_check_receipt(state, attempt["run_id"], persistence.forge_writer_check(attempt, head))
        return {"status": "succeeded", "result": {"summary": f"round {attempt['round']} proposal"}}

    run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "template-forge", "workspace_dir": str(repo),
                    "goal": "Harden loop", "auto_accept": True, "budget": {"max_rounds": 2}},
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "completed" and run["round"] == 2
    author_path = "root/author-and-pack"
    reviewer_path = "root/adversarial-stress-auditor"
    author_r1 = seen_tasks[(1, author_path)]
    author_r2 = seen_tasks[(2, author_path)]
    reviewer_r2 = seen_tasks[(2, reviewer_path)]

    # Round 1 has no revision feedback guard
    assert _projections.AUTHOR_REVISION_GUARD not in author_r1
    assert _projections.REVIEWER_REVISION_GUARD not in seen_tasks[(1, reviewer_path)]
    # Round 2 injects role-specific guards alongside independent-reviewer notes
    assert _projections.AUTHOR_REVISION_GUARD in author_r2
    assert _projections.REVIEWER_REVISION_GUARD not in author_r2
    assert _projections.REVIEWER_REVISION_GUARD in reviewer_r2
    assert _projections.AUTHOR_REVISION_GUARD not in reviewer_r2

    # Prefix verifier still accepts Round-2 guarded tasks; operator-only / loop-feedback notes stay unguarded
    author_leaf = next(item for item in run["leaves"] if item["path"] == author_path)
    reviewer_leaf = next(item for item in run["leaves"] if item["path"] == reviewer_path)
    _tasks.verify_leaf_task_prefix(seen_tasks[(2, author_path)].encode("utf-8"), run, author_leaf, 2, [])
    upstream_sample = ["", _tasks.UPSTREAM_HEADING, f"- {author_path}: round 2 proposal"]
    rev_built = _tasks.build_leaf_task(run, reviewer_leaf, upstream=upstream_sample)
    assert _projections.REVIEWER_REVISION_GUARD in rev_built.content.decode("utf-8")
    _tasks.verify_leaf_task_prefix(rev_built.content, run, reviewer_leaf, 2, upstream_sample)

    for source in ("operator-checkpoint", "loop-feedback"):
        non_rev = {**run, "feedback_notes": [{"round": 2, "source": source, "note": "Keep strict cap"}]}
        rendered = _tasks.build_leaf_task(non_rev, author_leaf).content.decode("utf-8")
        assert _projections.AUTHOR_REVISION_GUARD not in rendered
        assert f"[round 2 / {source}] Keep strict cap" in rendered

    # Operator-triggered Round 3 lifts reviewer scope freeze while retaining author guard for historical reviewer notes
    op_round3 = {
        **run,
        "round": 3,
        "feedback_notes": [
            *run["feedback_notes"],
            {"round": 3, "source": "operator-acceptance", "note": "Add new requirement"},
        ],
    }
    assert _projections.REVIEWER_REVISION_GUARD not in _tasks.build_leaf_task(op_round3, reviewer_leaf).content.decode("utf-8")
    assert _projections.AUTHOR_REVISION_GUARD in _tasks.build_leaf_task(op_round3, author_leaf).content.decode("utf-8")
    assert _projections.reviewer_feedback_guard(author_leaf, run["feedback_notes"], 2, receipt_backed=True) is None


def test_auto_accept_matrix_for_reviewerless_and_reviewed_workflows(tmp_path):
    from fixtures.workflow_support import definition, imported

    from ergora.autopilot.state import _store

    state, _ = _make_project(tmp_path)

    def ok_runner(attempt):
        if attempt["leaf"]["role"] == "reviewer":
            return {"status": "succeeded", "result": {"summary": "advisory ok", "verdict": "approve"}}
        return report_success("mapped cleanly")

    # 1. Pure read-only 0-reviewer workflow (evidence-report) auto-completes when auto_accept=True,
    # while keeping all_reviews_approved strictly False and still blocking execution handoff.
    auto_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Map flow", "auto_accept": True},
        options=engine.StartOptions(leaf_runner=ok_runner),
    )
    assert auto_run["status"] == "completed"
    assert auto_run["acceptance_report"]["all_reviews_approved"] is False
    assert auto_run["acceptance_report"]["review_verdicts"] == []
    with pytest.raises(ValueError, match="final acceptance|independent reviewer approval"):
        handoff.export_execution_handoff(state, auto_run["run_id"], kind="development-work")

    # 2. Same workflow with auto_accept=False pauses with clear no-reviewer reason; releasing final_accept->auto works
    # when the leaf receipt is verified (and still fails closed if custom-runner receipts are unverified).
    paused_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Map flow", "auto_accept": False},
        options=engine.StartOptions(leaf_runner=ok_runner),
    )
    assert paused_run["status"] == "awaiting_acceptance"
    assert "no reviewer leaf declared" in paused_run["pending_decision"]["summary"]
    run_dir, loaded = _store.load_run_state(state, paused_run["run_id"])
    loaded["checkpoints"]["final_accept"] = {"mode": "auto", "when": "after"}
    assert _decisions.release_pending_checkpoint_if_unblocked(
        engine.ExecContext(state, run_dir, leaf_runner=ok_runner),
        loaded,
        "final_accept",
        {"mode": "auto", "when": "after"},
        engine.CheckpointOptions(expected_decision_id=paused_run["pending_decision"]["decision_id"]),
    ) is True
    assert loaded["status"] == "running" and loaded["pending_decision"] is None
    _store.save_run_state(run_dir, loaded)
    finished = engine.advance_run(state, paused_run["run_id"], leaf_runner=ok_runner)
    assert finished["status"] == "completed"
    assert finished["acceptance_report"]["all_reviews_approved"] is False

    # 3. Workflow with an advisory-only reviewer leaf STILL pauses under auto_accept=True.
    reviewer_ref = workflow_ref(agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer"), "agent")
    advisory_wf = definition("advisory-only-wf", [{**workflow_leaf("adv", reviewer_ref), "review_requirement": "advisory"}])
    imported((state, reviewer_ref, tmp_path), advisory_wf)
    advisory_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "advisory-only-wf", "goal": "Advisory check", "auto_accept": True},
        options=engine.StartOptions(leaf_runner=ok_runner),
    )
    assert advisory_run["status"] == "awaiting_acceptance"
    assert advisory_run["acceptance_report"]["all_reviews_approved"] is False

    # 4. Non-readonly, tool-capability, measured-adoption, and benchmark 0-reviewer shapes NEVER auto-accept.
    base_report = {
        "all_reviews_approved": False,
        "review_verdicts": [],
        "leaf_results": [{"node": "root/step", "status": "completed"}],
    }
    base_run = {"config": {"loop": {}}}
    ro_leaf = {"path": "root/step", "readonly_safe": True}
    assert _settlement._can_auto_accept(base_run, [ro_leaf], base_report, None) is True
    assert _settlement._can_auto_accept(base_run, [{"path": "root/step", "readonly_safe": False}], base_report, None) is False
    assert _settlement._can_auto_accept(base_run, [{**ro_leaf, "capability": "job.local"}], base_report, None) is False
    assert _settlement._can_auto_accept({"config": {"loop": {"benchmark": {}}}}, [ro_leaf], base_report, None) is False
    assert _settlement._can_auto_accept(base_run, [ro_leaf], base_report, {"measured_adoption_eligible": False}) is False
    unverified_report = {**base_report, "leaf_results": [{"node": "root/step", "status": "unverified"}]}
    assert _settlement._can_auto_accept(base_run, [ro_leaf], unverified_report, None) is False


@pytest.mark.skipif(sys.platform != "linux", reason="Stage-2 workspace-task-mcp requires Linux")
def test_reviewer_rejection_feedback_includes_bounded_excerpt_and_receipt_ref(tmp_path):

    state, repo, head = _forge_project(tmp_path)
    seen_tasks: dict[tuple[int, str], str] = {}
    detailed_finding = "BLOCKER: src/core.py:42 leaks state across rounds.\n" + ("evidence-line\n" * 1000)

    def runner(attempt):
        seen_tasks[(attempt["round"], attempt["leaf"]["path"])] = attempt["task_text"]
        if attempt["leaf"]["role"] == "reviewer":
            if attempt["round"] == 1:
                return {
                    "status": "succeeded",
                    "result": {
                        "summary": "Found blocking state leak",
                        "decision": "request-changes",
                        "artifacts": {"response": detailed_finding},
                    },
                }
            return {"status": "succeeded", "result": {"summary": "Fix verified", "decision": "approve", "artifacts": {"response": "OK"}}}
        engine.record_host_check_receipt(state, attempt["run_id"], persistence.forge_writer_check(attempt, head))
        return {"status": "succeeded", "result": {"summary": f"proposal r{attempt['round']}"}}

    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "template-forge",
            "workspace_dir": str(repo),
            "goal": "Carry concrete findings into revision round",
            "auto_accept": True,
            "budget": {"max_rounds": 2},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "completed" and run["round"] == 2
    note = run["feedback_notes"][0]["note"]
    assert "[run=" in note and "sha256=" in note
    assert "Found blocking state leak" in note
    assert "Findings excerpt:\nBLOCKER: src/core.py:42 leaks state across rounds." in note
    assert "[truncated]" in note
    assert len(note) <= _progression._MAX_TOTAL_REVIEWER_FEEDBACK_CHARS
    author_r2 = seen_tasks[(2, "root/author-and-pack")]
    assert "BLOCKER: src/core.py:42 leaks state across rounds." in author_r2
    author_leaf = next(item for item in run["leaves"] if item["path"] == "root/author-and-pack")
    _tasks.verify_leaf_task_prefix(author_r2.encode("utf-8"), run, author_leaf, 2, [])

    # Multi-reviewer rejections reserve every reviewer header/summary before dividing excerpt budget.
    three_leaves = [{"path": f"root/r{i}", "short_path": f"r{i}", "role": "reviewer"} for i in (1, 2, 3)]
    three_report = {
        "leaf_results": [
            {"node": f"root/r{i}", "short_node": f"r{i}", "verdict": "request-changes", "summary": f"summary-{i}",
             "agent_run_id": f"{i:032x}", "output_sha256": f"{i:064x}"}
            for i in (1, 2, 3)
        ],
    }
    three_run = {"node_states": {f"root/r{i}": {"status": "completed"} for i in (1, 2, 3)}}
    three_ctx = engine.ExecContext(state, tmp_path)
    orig_excerpt = _progression._verified_reviewer_response
    try:
        _progression._verified_reviewer_response = lambda _ctx, _run, leaf: f"detail-{leaf['short_path']}-" + ("z" * 5000)
        multi_note, blockers = _progression._reviewer_rejection_notes(three_ctx, three_run, three_leaves, three_report)
    finally:
        _progression._verified_reviewer_response = orig_excerpt
    assert not blockers and len(multi_note) <= _progression._MAX_TOTAL_REVIEWER_FEEDBACK_CHARS
    for idx in (1, 2, 3):
        assert f"r{idx} [" in multi_note and f": summary-{idx}" in multi_note and f"detail-r{idx}-" in multi_note


@pytest.mark.skipif(sys.platform != "linux", reason="Requires a workspace writer")
@pytest.mark.parametrize("case", ["late", "metric", "mixed", "oversize"])
def test_revision_preserves_full_priority_finding_before_display_clipping(tmp_path, case):
    state, repo, head = _forge_project(tmp_path)
    config = {"project": "demo-proj", "workflow": "template-forge", "workspace_dir": str(repo),
              "goal": "Preserve blockers", "budget": {"max_rounds": 2}, "auto_accept": True}
    if case == "metric":
        config["loop"] = {"feedback_node": "root/author-and-pack", "metric": "checks", "target": 2, "comparison": "at_least"}
    seen = []
    blocker = "core.py:42 must preserve committed state"
    if case in {"mixed", "metric"}:
        response = json.dumps({"details": "large " * 3000 if case == "metric" else "",
                               "limitations": ["GPU trace unavailable"], "notes": "Lock was released too early", "findings": [
            {"severity": "P1", "status": "resolved", "summary": "old resolved issue"},
            {"severity": "P0" if case == "metric" else "P1", "summary": blocker, "fix": "Restore the missing write."},
            {"severity": "P2", "summary": "Reduce redundant writes"},
        ]})
    else:
        response = "background\n" * 1200 + "P1 " + blocker + "\nRestore the missing write."
        if case == "oversize":
            response += "x" * 300_000
            config["budget"]["max_prompt_bytes"] = 131072

    def runner(attempt):
        number = attempt["round"]
        if number == 2:
            seen.append(attempt["task_text"])
        if attempt["leaf"]["role"] == "reviewer":
            return {"status": "succeeded", "result": {"summary": "Reviewed",
                    "decision": "request-changes" if number == 1 else "approve",
                    "artifacts": {"response": response if number == 1 else "Cleared"}}}
        engine.record_host_check_receipt(state, attempt["run_id"], persistence.forge_writer_check(attempt, head))
        feedback = {"metrics": {"checks": number}, "experiment_cards": [], "falsified_constraints": []}
        return {"status": "succeeded", "result": {"summary": "Written", "artifacts": {"response": json.dumps(feedback)}}}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    if case == "oversize":
        assert not seen and run["status"] == "failed" and "capacity" in run["stop_reason"]
        return
    assert run["status"] == "completed" and seen, run.get("stop_reason")
    assert all(blocker in task and "Restore the missing write." in task and "old resolved issue" not in task for task in seen)
    protected, = [item for item in run["feedback_notes"] if _projections.binding_note(item)]
    assert protected["binding"] is True and protected["source"] == "independent-reviewer" and blocker in protected["note"]
    assert "background" not in protected["note"] and "large " not in protected["note"]
    if case in {"mixed", "metric"}:
        for context in ("Reduce redundant writes", "GPU trace unavailable", "Lock was released too early", "Reviewed"):
            assert context not in protected["note"] and all(context in task for task in seen)
        optional, = [item for item in run["feedback_notes"] if "Reduce redundant writes" in item["note"]]
        assert not _projections.binding_note(optional) and blocker not in optional["note"]
        if case == "metric":
            assert "large " * 3000 in optional["note"]


@pytest.mark.parametrize("heading", ["P2 cleanup", "### P3 polish", "## Notes"])
def test_plain_text_blockers_retain_separate_fix_paragraphs(heading):
    required = "P0 lost writes\nTrigger on timeout\n\nRestore pending writes.\n\nP1 stale state\n\nRefresh the cache."
    optional = f"{heading}\nConsider a rename."
    assert _projections.split_reviewer_feedback(f"{required}\n\n{optional}") == (required, optional)


def test_trial_power_states_are_not_binding_findings():
    response = json.dumps({"candidate_disposition": "discard_to_incumbent",
                           "measured_delta_summary": "GPU was in P0 power state then P1 power state"})
    assert _projections.reviewer_blockers(response) == ""
    assert _projections.split_reviewer_feedback(response) == ("", response)
    optional = {"round": 1, "source": "independent-reviewer", "note": response}
    assert not _projections.binding_note(optional)
    assert not _projections.binding_note({**optional, "note": "GPU was in P0 power state"})
    assert _projections.reviewer_blockers("GPU was in P0 power state") == ""
    assert _projections.reviewer_blockers("- **[P1]** Fix parity") == "- **[P1]** Fix parity"
    assert _projections.binding_note({**optional, "binding": True})
    blocker, remainder = _projections.split_reviewer_feedback("Root cause\nP1 data loss\nRestore writes\nP2 cleanup")
    assert blocker == "P1 data loss\nRestore writes" and remainder == "Root cause\nP2 cleanup"
    blocker, remainder = _projections.split_reviewer_feedback('{"findings":[{"priority":"P0"}],"reproduced":false}')
    assert json.loads(blocker) == {"priority": "P0"} and json.loads(remainder)["reproduced"] is False


@pytest.mark.skipif(sys.platform != "linux", reason="Stage-2 workspace-task-mcp and frozen repo_view require Linux")
def test_dev_loop_workspace_cycle_auto_revises_and_freezes_untouched_repo_view(tmp_path):
    import ergora.agents.mcp.scope as mcp_scope
    import ergora.agents.mcp.view as mcp_view
    from ergora.autopilot.state import _store

    state, repo = _make_project(tmp_path)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "pricing.py").write_text("def normalize_currency(code: str) -> str:\n    return code.strip().upper()\n", encoding="utf-8")
    subprocess.run(["git", "add", "pricing.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "add canonical pricing helper"], cwd=repo, check=True)

    seen_tasks: dict[tuple[int, str], str] = {}

    def runner(attempt):
        key = (attempt["round"], attempt["leaf"]["path"])
        seen_tasks[key] = attempt["task_text"]
        if attempt["leaf"]["path"] == "root/develop":
            ws = attempt["workspace_dir"]
            if attempt["round"] == 1:
                (ws / "checkout.py").write_text("def _dup_currency(code: str) -> str:\n    return code.upper()\n", encoding="utf-8")
                subprocess.run(["git", "add", "checkout.py"], cwd=ws, check=True)
                subprocess.run(["git", "commit", "-qm", "r1 forked helper"], cwd=ws, check=True)
                return {"status": "succeeded", "result": {"summary": "r1 commit"}}
            (ws / "checkout.py").write_text("from pricing import normalize_currency\n\ndef format_code(c: str) -> str:\n    return normalize_currency(c)\n", encoding="utf-8")
            subprocess.run(["git", "add", "checkout.py"], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-qm", "r2 reuse canonical helper"], cwd=ws, check=True)
            return {"status": "succeeded", "result": {"summary": "r2 reused pricing.normalize_currency"}}
        if attempt["round"] == 1:
            return {
                "status": "succeeded",
                "result": {
                    "summary": "BLOCKER: forked normalize_currency",
                    "decision": "request-changes",
                    "artifacts": {"response": "BLOCKER: checkout.py:1 duplicates pricing.py:1 normalize_currency."},
                },
            }
        return {"status": "succeeded", "result": {"summary": "Verified single-source fix", "decision": "approve", "artifacts": {"response": "OK"}}}

    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Format checkout currency using canonical helper",
            "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "completed" and run["round"] == 2
    assert run["admission"]["revise_from"] == "root/develop"
    assert run["config"]["budget"]["wall_seconds"] == 7200
    assert run["config"]["budget"]["max_rounds"] == 6
    assert run["config"]["budget"]["leaf_timeout_seconds"] == 2400
    assert "checkout.py:1 duplicates pricing.py:1 normalize_currency." in seen_tasks[(2, "root/develop")]
    assert _projections.AUTHOR_REVISION_GUARD in seen_tasks[(2, "root/develop")]
    assert _projections.REVIEWER_REVISION_GUARD in seen_tasks[(2, "root/review")]

    # Downstream reviewer automatically gets both workspace/ws-*.md and frozen repo/ at round_end_head.
    run_dir = _store.run_dir(state, run["run_id"])
    artifact = run["node_states"]["root/develop"]["workspace_artifact"]
    review_leaf = next(item for item in run["leaves"] if item["path"] == "root/review")
    external, repo_view = _views.leaf_read_grants(run_dir, run, review_leaf, extra_grants=(None, [artifact]), verify=True)
    assert external is not None and artifact["uri"] in external
    assert repo_view is not None and repo_view["commit"] == ws_identity.git_head(repo)
    assert repo_view["mode"] == "git-objects"
    review_input_dir = tmp_path / "review.input"
    workflow_definitions.prepare_input_from_manifest(
        run_dir / "manifest", review_leaf["path"], b"Audit dev-loop commit", review_input_dir, 65_536,
    )
    review_input = workflow_definitions.inspect_input(review_input_dir, material=True)
    scope_path = tmp_path / "review.scope.json"
    frozen = mcp_scope.freeze(review_input, "4" * 32, scope_path, external_artifacts=external, repo_view=repo_view)
    view = mcp_view.ResourceView.load(scope_path, frozen["sha256"])
    assert {"repo/pricing.py", "repo/checkout.py"}.issubset(view.repo_files)
    assert any(hit["uri"] == "repo/pricing.py" for hit in view.grep("normalize_currency")["hits"])


def test_autopilot_runs_human_format_and_acceptance_arg_help(tmp_path, capsys):
    parser = cli.parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["workflow", "autopilot", "start", "--help"])
    assert exc_info.value.code == 0
    assert "--acceptance-arg=--flag" in capsys.readouterr().out

    state, _ = _make_project(tmp_path)
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "runs", "--format", "human"]) == 0
    assert "(no autopilot runs)" in capsys.readouterr().out

    run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "List human", "auto_accept": True},
        options=engine.StartOptions(auto_advance=False),
    )
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "runs", "--format", "human"]) == 0
    out = capsys.readouterr().out
    assert run["run_id"] in out and "workflow=evidence-report" in out and "project=demo-proj" in out


@pytest.mark.parametrize("path", ["shape.py", "../shape.py", "repo/shape.py", "/shape.py", "operator-evidence/0001"])
def test_review_finding_clusters_have_fixed_anchors_and_keep_originals(path):
    rows = [{**_FINDING, "file": path, "line": line, "severity": f"P{i}", "fix": f"fix-{i}"}
            for i, line in enumerate((104, 102, 100))]
    payload = json.dumps({"findings": rows})
    run = {"leaves": [{"path": CORRECTNESS, "role": "reviewer"}],
           "node_states": {CORRECTNESS: {"status": "completed", "last_run_id": "r1", "response_excerpt": payload}}}
    rendered = autopilot_cli.format_run_human(run)
    assert ("Lines 100-102" in rendered) == (path == "shape.py")
    assert rendered.count("Lines ") == int(path == "shape.py")
    for row in rows:
        assert f"{row['severity']} line {row['line']} (root/correctness | r1)" in rendered
        assert row["fix"] in rendered
    assert json.loads(run["node_states"][CORRECTNESS]["response_excerpt"])["findings"] == rows
    assert len(autopilot_cli.group_review_findings(rows)[0]["findings"]) == 3
    same_line = [{**row, "line": 256, "axis": axis} for row, axis in zip(rows[:2], ("correctness", "architecture"), strict=True)]
    run["node_states"][CORRECTNESS]["response_excerpt"] = json.dumps({"findings": same_line})
    rendered = autopilot_cli.format_run_human(run)
    assert ("    Line 256" in rendered.splitlines()) == (path == "shape.py")
    assert "Lines 256-256" not in rendered


def test_same_id_prose_review_has_no_structured_contract(tmp_path):
    from fixtures.review_support import install_review_fork

    state, _ = _make_project(tmp_path)
    name = install_review_fork(state, tmp_path / "fork", name="ergora-orthogonal-review", structured=False)
    with pytest.raises(ValueError, match="Multiple versions installed"):
        engine.start_run(state, raw_config={**REVIEW_CONFIG, "workflow": name}, options=engine.StartOptions(auto_advance=False))
    config = {**REVIEW_CONFIG, "workflow": name, "workflow_version": "2.0.0"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=lambda _: {
        "status": "succeeded", "result": {"decision": "approve", "summary": "OK", "artifacts": {"response": "Looks good"}}}))
    assert run["status"] == "completed" and "review_ledger" not in run["acceptance_report"]
    assert not findings.engineering(run["workflow"])


def test_frozen_engineering_review_contract_is_independent_of_catalog(tmp_path, monkeypatch):
    from ergora.definitions import workflows as wf_defs

    state, _ = _make_project(tmp_path)
    run = engine.start_run(state, raw_config=REVIEW_CONFIG, options=engine.StartOptions(auto_advance=False))
    run_dir = _store.run_dir(state, run["run_id"])
    monkeypatch.setattr(wf_defs, "presets", lambda: [])
    checked = wf_defs.inspect_manifest(run_dir / "manifest", material=True)
    assert findings.engineering(checked["composition"]) is True
    assert findings.engineering(run["workflow"]) is True
    assert _admission.bind_frozen_review_requirements(run_dir, run, complete=True)


@pytest.mark.parametrize("severity", ["P0", "P1", "P2"])
@pytest.mark.parametrize("trigger", [None, "  ", "Load an empty batch"])
def test_review_trigger_contract_preserves_siblings(severity, trigger):
    sibling = {**_FINDING, "axis": "correctness"}
    row = {**sibling, "severity": severity, "summary": "Another issue"}
    if trigger is None:
        del row["trigger"]
    else:
        row["trigger"] = trigger
    response = json.dumps({"findings": [row, sibling], "evidence": [], "limitations": []})
    rows, gap = findings.interpret(response, axis="correctness", verdict="request-changes")
    assert sibling in rows
    assert gap == (trigger == "  " or (trigger is None and severity != "P2"))
    assert findings.interpret(response, axis="correctness", verdict="approve")[1]


@pytest.mark.parametrize("contract", ["bundled", "declared", "missing-trigger"])
def test_contradictory_engineering_approval_fails_acceptance_and_replay(tmp_path, contract):
    from fixtures.review_support import install_review_fork

    state, _ = _make_project(tmp_path)
    config = dict(REVIEW_CONFIG)
    if contract != "bundled":
        config["workflow"] = install_review_fork(state, tmp_path / "fork")

    def review(request):
        row = {**_FINDING, "axis": "correctness"}
        if contract == "missing-trigger":
            del row["trigger"]
        response = json.dumps({"findings": [row], "evidence": [], "limitations": []})
        artifacts = {"response": response} if request["leaf"]["path"] == CORRECTNESS else CLEAN_REVIEW
        decision = "request-changes" if contract == "missing-trigger" and request["leaf"]["path"] == CORRECTNESS else "approve"
        return {"status": "succeeded", "result": {"decision": decision, "artifacts": artifacts}}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=review))
    report = run["acceptance_report"]
    assert run["status"] == "awaiting_acceptance" and not report["all_reviews_approved"]
    assert [r["node"] for r in report["review_verdicts"] if r.get("review_contract_gap")] == ["correctness"]
    specs = {leaf["path"]: leaf for leaf in run["leaves"]}
    receipts = [{**row, "result_sha256": row["output_sha256"]} for row in report["leaf_results"]]
    with pytest.raises(ValueError, match="contradicts verified leaf verdicts"):
        _completion.verify_report_reviewer_verdicts(run, {**report, "all_reviews_approved": True}, specs, receipts)


def test_start_stream_format_uses_last_option_on_argument_error(capsys):
    args = ["workflow", "autopilot", "start", "--stream-format", "ndjson", "--stream-format", "human"]
    with pytest.raises(SystemExit) as exc:
        cli.main([*args, "--max-concurrency", "invalid"])
    assert exc.value.code == 2
    assert "usage:" in capsys.readouterr().err


def test_report_custom_runner_enforces_size_and_rejects_unsafe_html(tmp_path):
    state, _ = _make_project(tmp_path)
    limit = _agent_receipts.MAX_RESULT_BYTES
    for doc, field in [(persistence.report_document(html="<script>"), "html"), ({"artifacts": {"response": "x" * (limit + 1)}}, "artifacts.response")]:
        run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Report"},
                               options=engine.StartOptions(leaf_runner=lambda _, result=doc: {"status": "succeeded", "result": result}))
        assert run["status"] == "failed", run["stop_reason"]
        node = run["node_states"]["root/author"]
        assert node["failure_kind"] == "invalid_evidence_report"
        assert node["failure_diagnostic"]["field"] == field
        if field == "artifacts.response":
            assert node["failure_diagnostic"] == {"field": field, "reason": "exceeds_max_bytes", "limit": limit, "actual": limit + 1}


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP requires Linux")
def test_report_grants_repo_spilled_context_and_packet_together(tmp_path):
    from fixtures.review_support import make_packet_source

    from ergora.review import packets

    repo, _, options = make_packet_source(tmp_path)
    directory = tmp_path / "packet"
    packets.prepare(repo, destination=directory, **options)
    (repo / "trace").write_bytes(b"x" * 65537)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    config = {"project": "demo", "workflow": "evidence-report", "goal": "Summarize", "mode": "task-mcp",
              "inputs": {"repo_view": {"commit": "packet-head"}, "context_files": ["trace"]}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(review_packet=directory, auto_advance=False))
    leaf, = run["leaves"]
    assert leaf["role"] == "inspector" and not findings.engineering(run["workflow"])
    grants, view = _views.leaf_read_grants(_store.run_dir(state, run["run_id"]), run, leaf, verify=True)
    assert grants and "context/0000" in grants and any(uri.startswith("packet/") for uri in grants)
    assert view and view["commit"] == options["head"]
    ticket, = prepare_review_inputs(state, run)
    assert ticket.evidence_report and ticket.mode == "task-mcp"
    with pytest.raises(ValueError, match="Missing original report audience"):
        _agent_receipts.host_verification_policy(run, leaf, {"round": 1})
    wrong = _agent_receipts.host_verification_policy(run, leaf, {"round": 1, "public_audience": True})
    supplied = workflow_definitions.inspect_input(ticket.input_dir, material=True)
    with pytest.raises(ValueError, match="audience differs from the frozen input"):
        _agent_receipts.verify_report_audience(supplied, wrong)


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP requires Linux")
@pytest.mark.parametrize("inputs,summary,response,diagnostic", [
    ({}, "Reported", "{}", b"field=artifacts.response, reason=expected_four_fields"),
    ({"task_text": "Audience: public Q3 summary", "context_files": ["notes.md"]}, "/home/alice/private.py", REPORT_RESPONSE,
     b"field=summary, reason=private_path_in_public_report"),
    ({"extra": {"audience": "external"}}, "/home/alice/private.py", REPORT_RESPONSE, b"field=summary, reason=private_path_in_public_report"),
    ({"task_text": '{"inputs": {"public": true}}'}, "Reported", REPORT_RESPONSE.replace("Results", "file:///Users/bob/data"),
     b"field=markdown, reason=private_path_in_public_report"),
    ({"extra": {"public": True}}, "Reported", persistence.report_document(html=(
        '<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        """<meta http-equiv="Content-Security-Policy" content="default-src 'none'"></head>"""
        '<body><code>&#47;home&#47;alice&#47;secret.py</code></body></html>'
    ))["artifacts"]["response"], b"field=html, reason=private_path_in_public_report"),
])
def test_native_report_rejection_replays_and_retries_with_diagnostic(tmp_path, monkeypatch, source_task_mcp, inputs, summary, response, diagnostic):
    from ergora.agents.backend_adapters.antigravity import AntigravityBackend

    state, _ = _make_project(tmp_path, notes="Audience: internal\nContext only")
    responses = iter([(summary, response), ("Reported", REPORT_RESPONSE)])

    def command(self, request):
        assert request.role == "inspector"
        message, text = next(responses)
        return persistence.workspace_reply(request, {"summary": message, "artifacts": {"response": text}})

    monkeypatch.setattr(AntigravityBackend, "command", command)
    config = {"project": "demo-proj", "workflow": "evidence-report", "mode": "task-mcp", "goal": "Report", "auto_accept": True, "inputs": inputs}
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "failed", run["stop_reason"]
    assert run["node_states"]["root/author"]["failure_kind"] == "invalid_evidence_report"
    assert engine.is_retry_target_eligible(state, run, "root/author")
    done = engine.retry_failed_run(state, run["run_id"])
    assert done["status"] == "completed", done["stop_reason"]
    receipt = _agent_receipts.verify_agent_leaf(state, done, done["leaves"][0])
    assert diagnostic in receipt.task
    if inputs.get("context_files"):
        assert b"Audience: internal" in receipt.task
        assert receipt.supplied_input["leaf_envelope"]["public_audience"] is True


@pytest.mark.parametrize("inputs,blocked", [
    ({"task_text": "Audience: public"}, True),
    ({"task_text": "Audience: internal"}, False),
    ({"task_text": '{"audience":"private","note":"public report"}'}, False),
    ({"task_text": "External report", "extra": {"public": False}}, False),
    ({"extra": {"public": True}}, True),
    ({}, False),
])
def test_custom_report_uses_frozen_audience_and_preserves_rejected_excerpt(tmp_path, inputs, blocked):
    state, _ = _make_project(tmp_path)
    doc = {"summary": "Report /home/alice/secret.py", **persistence.report_document()}
    config = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Report", "inputs": inputs}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    ticket, = prepare_review_inputs(state, run)
    ctx = _types.ExecContext(state, _store.run_dir(state, run["run_id"]), leaf_runner=lambda _: {"status": "succeeded", "result": doc})
    outcome = _invocation._invoke_custom_runner(ctx, ticket, lambda: False)
    assert outcome.response_excerpt == doc["artifacts"]["response"]
    if blocked:
        assert outcome.failure_kind == "invalid_evidence_report"
        assert outcome.failure_diagnostic == {"field": "summary", "reason": "private_path_in_public_report"}
    else:
        assert outcome.status == "succeeded", outcome.error


def test_autopilot_report_root_keeps_nested_engineering_review_contract(tmp_path):
    from fixtures.workflow_support import install_report_with_nested_review

    state, _ = _make_project(tmp_path)
    name = install_report_with_nested_review(state, tmp_path)
    config = {"project": "demo-proj", "workflow": name, "workflow_version": "1.0.0", "goal": "Review", "mode": "text-only"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    tickets = {ticket.leaf["path"]: ticket for ticket in prepare_review_inputs(state, run)}
    review, author = tickets["root/review/architecture"], tickets["root/author"]
    assert review.leaf["response_contract"] == "engineering-review-v1" and not review.evidence_report
    assert author.leaf["response_contract"] == "evidence-report-v1" and author.evidence_report
    reply = {"summary": "Reviewed", "decision": "approve", "artifacts": CLEAN_REVIEW}
    ctx = _types.ExecContext(state, _store.run_dir(state, run["run_id"]), leaf_runner=lambda _: {"status": "succeeded", "result": reply})
    outcome = _invocation._invoke_custom_runner(ctx, review, lambda: False)
    assert outcome.status == "succeeded" and outcome.verdict == "approve", outcome.error
    rejected = _invocation._invoke_custom_runner(ctx, author, lambda: False)
    assert rejected.failure_kind == "invalid_evidence_report"
    assert rejected.failure_diagnostic == {"field": "artifacts.response", "reason": "expected_four_fields"}
    supplied = workflow_definitions.inspect_input(review.input_dir, material=True)
    supplied["leaf_envelope"] = {"public_audience": False}
    with pytest.raises(_agent_receipts.ReceiptVerificationError, match="unexpected report audience"):
        _agent_receipts.read_bound_leaf_task(supplied, run, review.leaf, 1, ctx.run_dir)


@pytest.mark.parametrize("artifacts,gap", [
    pytest.param(CLEAN_REVIEW, False, id="clean"),
    pytest.param({"response": json.dumps({"findings": [{**_FINDING, "axis": "architecture"}],
                                         "evidence": [], "limitations": []})}, True, id="contradictory"),
    pytest.param({"response": "LGTM"}, True, id="malformed"),
])
def test_nested_review_approval_at_acceptance_and_replay(tmp_path, monkeypatch, artifacts, gap):
    from fixtures.workflow_support import install_report_with_nested_review

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend

    state, _ = _make_project(tmp_path)
    name = install_report_with_nested_review(state, tmp_path)

    def command(self, request):
        reply = ({"summary": "Reviewed", "decision": "approve", "artifacts": artifacts}
                 if request.role == "reviewer" else {"summary": "Reported", **persistence.report_document()})
        return persistence.workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    config = {"project": "demo-proj", "workflow": name, "workflow_version": "1.0.0", "goal": "Review",
              "mode": "text-only", "auto_accept": True}
    run = engine.start_run(state, raw_config=config)
    leaf = next(item for item in run["leaves"] if item["path"] == "root/review/architecture")
    receipt = _agent_receipts.verify_agent_leaf(state, run, leaf).receipt
    report = run["acceptance_report"]
    verdict, = report["review_verdicts"]
    assert receipt["verdict"] == verdict["verdict"] == "approve"
    assert receipt.get("review_contract_gap", False) is gap
    assert verdict.get("review_contract_gap", False) is gap
    assert findings.approved([findings.review_row(receipt, leaf)]) is (not gap)
    assert report["all_reviews_approved"] is (not gap)
    assert run["status"] == ("awaiting_acceptance" if gap else "completed")


def test_engineering_root_does_not_apply_to_plain_siblings_or_tools():
    workflow = {"response_contract": "engineering-review-v1"}
    plain = {"path": "root/plain"}
    tool = {"path": "root/check", "capability": "job.local"}
    run = {"workflow": workflow, "leaves": [plain, tool]}
    assert not findings.engineering_leaf(run, plain["path"])
    assert not findings.engineering_leaf(run, tool["path"])
    assert not findings.engineering_leaf(run, "root/absent")
    run["leaves"].append({"path": "root/review", **workflow})
    tool.update(workflow)
    assert not findings.engineering_leaf(run, tool["path"])
    assert not findings.engineering_leaf(run, plain["path"])
    assert not findings.engineering_leaf(run, "root/absent")
    assert findings.engineering_leaf(run, "root/review")
    assert findings.contract_fields(run, "root/absent", None, "approve") == {}


@pytest.mark.parametrize("task,goal", [("Audience: public", "Report"), ('{"topic":"q3"}', "Audience: public Q3 summary")])
def test_report_binds_operator_audience_despite_inline_material(tmp_path, task, goal):
    state, repo = _make_project(tmp_path, notes="Audience: internal\nContext only")
    evidence = repo / "analysis.txt"
    evidence.write_text("Audience: internal\nEvidence only", encoding="utf-8")
    config = {"project": "demo-proj", "workflow": "evidence-report", "mode": "text-only",
              "goal": goal, "inputs": {"task_text": task, "context_files": ["notes.md"]}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, evidence_files=(evidence,)))
    ticket, = prepare_review_inputs(state, run)
    supplied = workflow_definitions.inspect_input(ticket.input_dir, material=True)
    assert "Context only" in supplied["task"] and "Evidence only" in supplied["task"]
    assert ticket.public_audience is True and supplied["leaf_envelope"]["public_audience"] is True
    document = {"summary": "Ready", **persistence.report_document(markdown="/home/alice/secret.py")}
    directory = _store.run_dir(state, run["run_id"])
    ctx = _types.ExecContext(state, directory, leaf_runner=lambda _: {"status": "succeeded", "result": document})
    outcome = _invocation._invoke_custom_runner(ctx, ticket, lambda: False)
    assert outcome.failure_diagnostic == {"field": "markdown", "reason": "private_path_in_public_report"}

    leaf = ticket.leaf
    policy = _agent_receipts.host_verification_policy(run, leaf, {"round": 1, "public_audience": True})
    _agent_receipts.verify_report_audience(supplied, policy)
    _, raw = _agent_receipts.read_bound_leaf_task(supplied, run, leaf, 1, directory)
    with pytest.raises(_agent_receipts.ReceiptVerificationError, match="private_path_in_public_report"):
        _agent_receipts._verified_response(run, leaf, document, raw, supplied["leaf_envelope"])
    supplied["leaf_envelope"]["public_audience"] = False
    with pytest.raises(_agent_receipts.ReceiptVerificationError, match="audience"):
        _agent_receipts.read_bound_leaf_task(supplied, run, leaf, 1, directory)
    with pytest.raises(ValueError, match="audience differs"):
        _agent_receipts.verify_report_audience(supplied, policy)
    del supplied["leaf_envelope"]["public_audience"]
    with pytest.raises(_agent_receipts.ReceiptVerificationError, match="audience"):
        _agent_receipts.read_bound_leaf_task(supplied, run, leaf, 1, directory)


@pytest.mark.parametrize("field", ["top", "message", "conclusion", "report", "response"])
def test_custom_report_rejects_untruncated_summary_sources(tmp_path, field):
    state, _ = _make_project(tmp_path)
    config = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Public report"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    ticket, = prepare_review_inputs(state, run)
    ctx = _types.ExecContext(state, _store.run_dir(state, run["run_id"]), leaf_runner=lambda _: reply)
    for prefix in ("", "x" * engine.MAX_SUMMARY_CHARS + " "):
        for value, reason in (("ghp_" + "a" * 20, "leaked_secret"), ("/home/alice/secret.py", "private_path_in_public_report")):
            reply = {"status": "succeeded", "result": persistence.report_document()}
            if field == "top":
                reply["summary"] = prefix + value
            else:
                reply["result"][field] = prefix + value
            outcome = _invocation._invoke_custom_runner(ctx, ticket, lambda: False)
            assert outcome.failure_kind == "invalid_evidence_report"
            assert outcome.failure_diagnostic == {"field": "summary" if field == "top" else field, "reason": reason}
            assert value not in outcome.summary
