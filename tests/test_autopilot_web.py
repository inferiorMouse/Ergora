"""Tests for Autopilot Web Console HTTP routes, security boundaries, and frontend module."""

from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fixtures import autopilot_support as persistence
from fixtures.autopilot_support import install_training_dag

from ergora.autopilot import _handoff_receipts, _store, handoff

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient

from ergora.agents import invocation
from ergora.autopilot import _events, engine, profiles
from ergora.configuration import projects
from ergora.interfaces import cli
from ergora.interfaces.web import create_app
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import State

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSOLE_DIR = REPO_ROOT / "src" / "ergora" / "data" / "console"
NODE_BIN = shutil.which("node")

_FORBIDDEN_DOM_SINK_PATTERNS = (
    r"\.\s*innerHTML\b",
    r"\.\s*outerHTML\b",
    r"\.\s*insertAdjacentHTML\b",
    r"\bdocument\.write\s*\(",
    r"\beval\s*\(",
    r"\bnew\s+Function\b",
)


@pytest.fixture
def autopilot_console(tmp_path: Path, supported_headless_preflight):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    state = State(tmp_path / "home")
    projects.create(state, "demo", repo)
    projects.create(state, "other", repo)
    install_training_dag(state, tmp_path / "workflows")
    headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
    with TestClient(create_app(state.root), base_url="http://127.0.0.1:8977", headers=headers) as client:
        yield client, state, repo


def test_autopilot_profile_crud_validation_and_path_traversal(autopilot_console):
    client, _state, _repo = autopilot_console

    assert client.get("/api/autopilot/profiles").json() == {"schema_version": 1, "profiles": []}

    yaml_text = (
        "project: demo\n"
        "workflow: test-training-dag\n"
        "goal: Profile step latency\n"
        "human_gates:\n"
        "  - kernel/assess\n"
        "  - final_accept\n"
    )
    created = client.post(
        "/api/autopilot/profiles",
        json={"name": "train-opt", "content": yaml_text, "format": "yaml"},
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["name"] == "train-opt"
    assert body["config"]["project"] == "demo"
    assert body["config"]["checkpoints"]["kernel/assess"] == {"mode": "human", "when": "before"}
    assert "workflow: test-training-dag" in body["yaml"]

    # Overwrite guard -> 409
    conflict = client.post(
        "/api/autopilot/profiles",
        json={"name": "train-opt", "content": yaml_text, "format": "yaml", "overwrite": False},
    )
    assert conflict.status_code == 409

    # Save via structured config dict and JSON text
    created_dict = client.post(
        "/api/autopilot/profiles",
        json={"name": "dict-prof", "config": {"project": "demo", "workflow": "test-training-dag"}},
    )
    assert created_dict.status_code == 200, created_dict.text

    created_json = client.post(
        "/api/autopilot/profiles",
        json={
            "name": "json-prof",
            "content": json.dumps({"project": "other", "workflow": "test-training-dag"}),
            "format": "json",
        },
    )
    assert created_json.status_code == 200, created_json.text

    listed = client.get("/api/autopilot/profiles").json()
    assert [item["name"] for item in listed["profiles"]] == ["dict-prof", "json-prof", "train-opt"]

    detail = client.get("/api/autopilot/profiles/train-opt")
    assert detail.status_code == 200
    assert detail.json()["config_sha256"] == body["config_sha256"]

    # Unknown profile -> 404
    assert client.get("/api/autopilot/profiles/does-not-exist").status_code == 404
    assert client.delete("/api/autopilot/profiles/does-not-exist").status_code == 404

    # Delete profile
    deleted = client.delete("/api/autopilot/profiles/dict-prof")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "name": "dict-prof"}
    assert client.get("/api/autopilot/profiles/dict-prof").status_code == 404

    # Malformed YAML / JSON / credential field / ambiguous source -> 400
    bad_yaml = client.post(
        "/api/autopilot/profiles",
        json={"name": "bad-yaml", "content": "project: [unclosed", "format": "yaml"},
    )
    assert bad_yaml.status_code == 400

    bad_json = client.post(
        "/api/autopilot/profiles",
        json={"name": "bad-json", "content": "{not-valid-json", "format": "json"},
    )
    assert bad_json.status_code == 400

    secret_cfg = client.post(
        "/api/autopilot/profiles",
        json={
            "name": "secret-prof",
            "config": {
                "project": "demo",
                "workflow": "test-training-dag",
                "inputs": {"extra": {"api_key": "nope"}},
            },
        },
    )
    assert secret_cfg.status_code == 400
    assert "secret or credential" in secret_cfg.json()["error"]

    both_sources = client.post(
        "/api/autopilot/profiles",
        json={
            "name": "both",
            "content": yaml_text,
            "config": {"project": "demo", "workflow": "test-training-dag"},
        },
    )
    assert both_sources.status_code == 400

    # Strict Pydantic schema rejects extra fields and non-strict types -> 422
    assert (
        client.post(
            "/api/autopilot/profiles",
            json={"name": "extra-bad", "config": {"project": "demo", "workflow": "test-training-dag"}, "rogue": 1},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/autopilot/profiles",
            json={"name": "non-strict", "config": {"project": "demo", "workflow": "test-training-dag"}, "overwrite": "yes"},
        ).status_code
        == 422
    )

    # Path traversal names rejected with 400 on POST / GET / DELETE
    for bad_name in ("../evil", "..", ".hidden", "sub/name"):
        res_post = client.post(
            "/api/autopilot/profiles",
            json={"name": bad_name, "config": {"project": "demo", "workflow": "test-training-dag"}},
        )
        assert res_post.status_code == 400, (bad_name, res_post.text)

    assert client.get("/api/autopilot/profiles/..%5Cevil").status_code == 400
    assert client.get("/api/autopilot/profiles/.hidden").status_code == 400
    assert client.delete("/api/autopilot/profiles/..%5Cevil").status_code == 400
    assert client.get("/api/autopilot/profiles/..%2Fevil").status_code in (400, 404)


def test_invalid_yaml_boolean_is_a_profile_validation_error(autopilot_console):
    client, _, _ = autopilot_console
    content = "project: demo\nworkflow: test-training-dag\nauto_accept: !!bool typo\n"
    with pytest.raises(ValueError, match="Invalid Autopilot config YAML"):
        profiles.parse_config_bytes(content.encode(), ".yaml")
    response = client.post("/api/autopilot/profiles", json={"name": "invalid", "format": "yaml", "content": content})
    assert response.status_code == 400 and response.json() == {"error": "Invalid Autopilot config YAML"}


def test_http_omitted_mode_uses_capability_default(autopilot_console, monkeypatch):
    from ergora.agents import mcp_scope

    client, _, _ = autopilot_console
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    cfg = {"project": "demo", "workflow": "evidence-report", "goal": "Inspect",
           "routing": {"node_overrides": {"root/author": {
               "backend": "codex", "model": "gpt-6.3-astra", "effort": "high"}}}}
    for options, expected in (({}, "task-mcp"), ({"mode": "text-only"}, "text-only")):
        response = client.post("/api/autopilot/runs", json={"config": cfg, **options})
        assert response.status_code == 200, response.text
        assert response.json()["admission"]["routes"][0]["mode"] == expected


def test_autopilot_run_lifecycle_events_checkpoint_and_stop(autopilot_console):
    client, state, _repo = autopilot_console

    # Save a profile and start a run with default advance=False (non-blocking HTTP)
    save = client.post(
        "/api/autopilot/profiles",
        json={
            "name": "opt-run",
            "config": {"project": "demo", "workflow": "test-training-dag", "goal": "Baseline profile"},
        },
    )
    assert save.status_code == 200

    started = client.post("/api/autopilot/runs", json={"profile": "opt-run", "goal": "Check training step latency"})
    assert started.status_code == 200, started.text
    run = started.json()
    run_id = run["run_id"]
    assert run["status"] == "running"
    assert run["project"] == "demo"
    assert run["initial_context"]["goal"] == "Check training step latency"
    assert isinstance(run["events"], list) and any(ev.get("event") == "run_started" for ev in run["events"])

    retry = client.post(f"/api/autopilot/runs/{run_id}/advance", json={"retry_failed": True})
    assert retry.status_code == 400 and "expected 'failed'" in retry.json()["error"]
    assert client.get(f"/api/autopilot/runs/{run_id}").json()["events"] == run["events"]
    assert client.post(f"/api/autopilot/runs/{run_id}/advance", json={"retry_failed": "yes"}).status_code == 422

    # Also test starting from inline YAML content
    inline_started = client.post(
        "/api/autopilot/runs",
        json={
            "content": "project: other\nworkflow: test-training-dag\ngoal: Inline run\n",
            "format": "yaml",
        },
    )
    assert inline_started.status_code == 200, inline_started.text
    other_run_id = inline_started.json()["run_id"]

    # List runs with project and status filters
    all_runs = client.get("/api/autopilot/runs").json()["runs"]
    assert {item["run_id"] for item in all_runs} == {run_id, other_run_id}
    demo_runs = client.get("/api/autopilot/runs", params={"project": "demo", "status": "running"}).json()["runs"]
    assert [item["run_id"] for item in demo_runs] == [run_id]
    assert client.get("/api/autopilot/runs", params={"status": "completed"}).json()["runs"] == []

    # Mid-flight checkpoint toggle on a DAG leaf and on final_accept
    toggled = client.post(
        f"/api/autopilot/runs/{run_id}/checkpoint",
        json={"node": "kernel/assess", "mode": "human", "when": "both"},
    )
    assert toggled.status_code == 200, toggled.text
    toggled_body = toggled.json()
    assert toggled_body["checkpoint_changes"][-1]["updated"] == {"mode": "human", "when": "both"}

    toggled_final = client.post(
        f"/api/autopilot/runs/{run_id}/checkpoint",
        json={"node": "final_accept", "mode": "auto", "when": "after"},
    )
    assert toggled_final.status_code == 200

    directory = state.root / "autopilot" / "runs" / run_id
    persistence.replace_events(directory, [])
    without_events = client.get(f"/api/autopilot/runs/{run_id}")
    assert without_events.status_code == 200
    assert without_events.json()["events"] == []

    created_event = _events.append_event(directory, "custom_ok", {"n": 1})
    with_events = client.get(f"/api/autopilot/runs/{run_id}")
    assert with_events.status_code == 200
    assert with_events.json()["events"] == [created_event]

    # Non-blocking live STOP
    stopped = client.post(f"/api/autopilot/runs/{run_id}/stop", json={"reason": "operator stopped via web"})
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["status"] == "stopped"
    assert stopped.json()["stop_reason"] == "operator stopped via web"

    # Stopping an already-terminal run -> 409 Conflict
    assert client.post(f"/api/autopilot/runs/{run_id}/stop").status_code == 409

    # Unknown run -> 404; invalid/traversal/substring-collision run ID -> 400 (never 409)
    assert client.get("/api/autopilot/runs/0123456789abcdef").status_code == 404
    assert client.get("/api/autopilot/runs/..%5Cbad").status_code == 400
    assert client.get("/api/autopilot/runs/not-hex-id").status_code == 400
    assert client.get("/api/autopilot/runs/currently%20advancing%20in%20another%20process").status_code == 400
    assert client.get("/api/autopilot/runs/..%2Fbad").status_code in (400, 404)


def test_autopilot_checkpoint_decision_card_cas_and_acceptance(autopilot_console, monkeypatch):
    client, state, _repo = autopilot_console

    # Starting with human_gates=["flow/map"] and advance=True pauses before the first leaf without invoking any backend
    paused = client.post(
        "/api/autopilot/runs",
        json={
            "config": {"project": "demo", "workflow": "test-training-dag", "goal": "Verify checkpoint CAS"},
            "human_gates": ["flow/map"],
            "advance": True,
        },
    )
    assert paused.status_code == 200, paused.text
    run = paused.json()
    run_id = run["run_id"]
    assert run["status"] == "awaiting_decision"
    pending = run["pending_decision"]
    assert pending["short_node"] == "flow/map"
    decision_id = pending["decision_id"]

    # Stale / mismatched decision_id rejected with 409 Conflict
    stale = client.post(
        f"/api/autopilot/runs/{run_id}/decide",
        json={"action": "approve", "decision_id": "0000000000000000", "note": "stale"},
    )
    assert stale.status_code == 409
    assert "Stale or duplicate decision_id" in stale.json()["error"]

    # Revise without note rejected with 400
    no_note = client.post(
        f"/api/autopilot/runs/{run_id}/decide",
        json={"action": "revise", "decision_id": decision_id},
    )
    assert no_note.status_code == 400

    # Happy path approve with exact decision_id (advance=False keeps HTTP non-blocking)
    approved = client.post(
        f"/api/autopilot/runs/{run_id}/decide",
        json={"action": "approve", "decision_id": decision_id, "note": "Proceed to flow/map", "advance": False},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "running"
    assert approved.json()["pending_decision"] is None

    # Reusing the decision ID with a different note conflicts with the committed request.
    replay = client.post(
        f"/api/autopilot/runs/{run_id}/decide",
        json={"action": "approve", "decision_id": decision_id},
    )
    assert replay.status_code == 409

    # Test advance endpoint directly on a fresh run paused before flow/map
    deferred = client.post(
        "/api/autopilot/runs",
        json={
            "config": {"project": "demo", "workflow": "test-training-dag", "goal": "Deferred advance"},
            "human_gates": ["flow/map"],
            "advance": False,
        },
    ).json()
    assert deferred["status"] == "running"
    advanced = client.post(f"/api/autopilot/runs/{deferred['run_id']}/advance", json={})
    assert advanced.status_code == 200, advanced.text
    assert advanced.json()["status"] == "awaiting_decision"
    assert advanced.json()["pending_decision"]["short_node"] == "flow/map"

    # Abort decision path
    aborted = client.post(
        f"/api/autopilot/runs/{deferred['run_id']}/decide",
        json={
            "action": "abort",
            "decision_id": advanced.json()["pending_decision"]["decision_id"],
            "note": "abort from card",
        },
    )
    assert aborted.status_code == 200
    assert aborted.json()["status"] == "aborted"

    # The HTTP reader verifies the original prompt and result from each leaf.
    def record_result(binding, role, prompt, _cwd, output, *_args, **_kwargs):
        output.mkdir()
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        response = json.dumps({"findings": [], "evidence": ["Reviewed precision"], "limitations": []})
        result = {"summary": "Completed leaf", "artifacts": {"response": response}}
        if role == "reviewer":
            result["decision"] = "approve"
        (output / "result.json").write_bytes(canonical_json_bytes(result))
        doc = {"status": "succeeded", "result_sha256": canonical_sha256(result)}
        return invocation.record_telemetry(doc, output, invocation.agent_backends.for_binding(binding))

    monkeypatch.setattr(invocation, "invoke", record_result)
    accept_run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": "engineering-review", "mode": "text-only", "goal": "Final acceptance test"},
    )
    assert accept_run["status"] == "awaiting_acceptance"

    fetched = client.get(f"/api/autopilot/runs/{accept_run['run_id']}").json()
    assert fetched["acceptance_report"]["all_reviews_approved"] is True
    final_decision_id = fetched["pending_decision"]["decision_id"]

    completed = client.post(
        f"/api/autopilot/runs/{accept_run['run_id']}/decide",
        json={"action": "approve", "decision_id": final_decision_id, "note": "Ship it"},
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "completed"
    assert completed.json()["acceptance_note"] == "Ship it"


@pytest.mark.parametrize(("owner_receipts", "settle"), [
    (False, "advance"),
    pytest.param(True, "decide", marks=pytest.mark.skipif(sys.platform != "linux", reason="Owner clock requires Linux")),
])
def test_status_reads_overdue_checkpoint_without_settling(autopilot_console, monkeypatch, capsys, owner_receipts, settle):
    client, state, _ = autopilot_console
    created = client.post("/api/autopilot/runs", json={
        "config": {"project": "demo", "workflow": "test-training-dag", "goal": "Review the flow map"},
        "human_gates": ["flow/map"], "checkpoint_ttl_seconds": 60, "advance": True,
        "owner_receipts": owner_receipts,
    })
    assert created.status_code == 200, created.text
    run_id = created.json()["run_id"]
    directory, run = _store.load_run_state(state, run_id)
    pending = run["pending_decision"]
    pending.update(expires_at_epoch=1, expires_at="1970-01-01T00:00:01Z")
    with _store.state_lock(directory):
        saved = _store.save_run_state(directory, run)

    def snapshot():
        return persistence.document(directory), persistence.events(directory)

    before = snapshot()
    url = f"/api/autopilot/runs/{run_id}"
    command = ["--home", str(state.root), "workflow", "autopilot", "status", run_id]
    with monkeypatch.context() as reader:
        reader.setattr(_store, "state_lock", lambda _: pytest.fail("Status acquired the run write lock"))
        assert cli.main(command) == 0
        assert json.loads(capsys.readouterr().out) == {**saved, "checkpoint_overdue": True}
        assert cli.main([*command, "--format", "human"]) == 0
        assert "overdue" in capsys.readouterr().out
        detail = client.get(url)
        assert detail.status_code == 200, detail.text
        observed = detail.json()
        assert observed.pop("events")
        assert observed == {**saved, "checkpoint_overdue": True}
    assert snapshot() == before

    if settle == "decide":
        response = client.post(url + "/decide", json={"action": "approve", "decision_id": pending["decision_id"]})
        assert response.status_code == 409, response.text
    else:
        response = client.post(url + "/advance")
        assert response.status_code == 200 and response.json()["status"] == "expired"
    final = client.get(url).json()
    assert final["status"] == "expired" and final["pending_decision"] is None
    assert "checkpoint_overdue" not in final
    assert [e["details"]["decision_id"] for e in final["events"] if e["event"] == "run_expired"] == [pending["decision_id"]]


def test_autopilot_decision_records_selected_carryover_blockers(autopilot_console):
    client, _, _ = autopilot_console
    blocker = {"producer_leaf": "flow/map", "attempt": 1, "round": 1, "blocker": "Missing baseline",
               "suggested_direction": "Measure the baseline", "evidence_ref": "baseline.log"}
    started = client.post("/api/autopilot/runs", json={
        "config": {"project": "demo", "workflow": "test-training-dag", "goal": "Review the baseline",
                   "inputs": {"carryover_blockers": [blocker]}},
        "human_gates": ["flow/map"], "advance": True,
    })
    assert started.status_code == 200, started.text
    run = started.json()
    blocker_id = run["advisory_blocker_handoffs"][0]["id"]
    url = f"/api/autopilot/runs/{run['run_id']}/decide"
    decision = {"action": "revise", "decision_id": run["pending_decision"]["decision_id"],
                "note": "Record the baseline", "carryover_blockers": [blocker_id]}
    assert client.post(url, json={**decision, "unknown": True}).status_code == 422
    response = client.post(url, json=decision)
    assert response.status_code == 200, response.text
    assert response.json()["decision_history"][-1]["carryover_blockers"] == [blocker_id]


def test_autopilot_supervisor_chat_and_sessions_round_trip(autopilot_console):
    client, _state, _repo = autopilot_console

    client.post(
        "/api/autopilot/profiles",
        json={
            "name": "sup-prof",
            "config": {"project": "demo", "workflow": "test-training-dag", "human_gates": ["flow/map"]},
        },
    )
    started = client.post(
        "/api/autopilot/runs",
        json={"profile": "sup-prof", "goal": "Chat bound run", "advance": True},
    )
    assert started.status_code == 200, started.text
    paused_run = started.json()
    run_id = paused_run["run_id"]
    assert paused_run["status"] == "awaiting_decision"

    # First bilingual chat turn creates a persistent session
    t1 = client.post("/api/autopilot/chat", json={"message": "配置列表", "project": "demo"})
    assert t1.status_code == 200, t1.text
    d1 = t1.json()
    session_id = d1["session_id"]
    assert d1["intent"] == "list_profiles"
    assert "sup-prof" in d1["reply"]
    assert isinstance(d1["suggested_actions"], list) and d1["suggested_actions"]

    # Bind profile + inspect pending decision in Chinese
    t2 = client.post("/api/autopilot/chat", json={"session_id": session_id, "message": "使用配置 sup-prof"})
    assert t2.status_code == 200
    assert t2.json()["profile_name"] == "sup-prof"

    t3 = client.post(
        "/api/autopilot/chat",
        json={"session_id": session_id, "run_id": run_id, "message": "需要我决策"},
    )
    assert t3.status_code == 200, t3.text
    d3 = t3.json()
    assert d3["run_id"] == run_id
    assert d3["needs_human_decision"] is True
    assert d3["pending_decision"]["short_node"] == "flow/map"
    assert "flow/map" in d3["reply"]

    late = client.post("/api/autopilot/chat", json={"session_id": session_id, "message": "yes"})
    assert late.status_code == 409 and d3["pending_decision"]["decision_id"] in late.json()["error"]

    # Mid-flight checkpoint command via Chinese Supervisor chat
    t4 = client.post("/api/autopilot/chat", json={"session_id": session_id, "message": "暂停 kernel/assess"})
    assert t4.status_code == 200, t4.text
    assert t4.json()["intent"] == "checkpoint"

    # List and inspect sessions
    sessions_list = client.get("/api/autopilot/sessions", params={"project": "demo"}).json()["sessions"]
    assert [item["session_id"] for item in sessions_list] == [session_id]

    detail = client.get(f"/api/autopilot/sessions/{session_id}")
    assert detail.status_code == 200
    sess_doc = detail.json()
    assert sess_doc["active_run_id"] == run_id
    assert len(sess_doc["transcript"]) == 8  # 4 user + 4 supervisor turns

    # Unknown session -> 404; invalid/traversal session -> 400
    assert client.get("/api/autopilot/sessions/no-such-session").status_code == 404
    assert client.get("/api/autopilot/sessions/..%5Cbad").status_code == 400
    assert client.get("/api/autopilot/sessions/.hidden").status_code == 400
    assert client.get("/api/autopilot/sessions/..%2Fbad").status_code in (400, 404)


def test_autopilot_cli_and_supervisor_status_summarize_recorded_handoffs(autopilot_console, monkeypatch, capsys):
    client, state, _repo = autopilot_console
    started = client.post("/api/autopilot/runs", json={
        "config": {"project": "demo", "workflow": "test-training-dag", "goal": "Check status"},
        "advance": False,
    })
    assert started.status_code == 200, started.text
    run_id = started.json()["run_id"]
    directory = _store.run_dir(state, run_id) / "handoffs"
    directory.mkdir()
    record = {
        "kind": "autopilot-execution-handoff", "handoff_kind": "training-experiment",
        "handoff_id": "ho-0123456789ab", "created_at": "2026-01-01T10:00:00Z",
    }
    (directory / f"{record['handoff_id']}.json").write_text(json.dumps(record), encoding="utf-8")

    def unexpected_verification(*args, **kwargs):
        pytest.fail("Status tried to replay handoff receipts")

    monkeypatch.setattr(handoff, "list_handoffs", unexpected_verification)
    monkeypatch.setattr(_handoff_receipts, "_verify_live_run_for_handoff", unexpected_verification)
    prefix = ["--home", str(state.root), "workflow", "autopilot"]
    assert cli.main([*prefix, "status", run_id, "--compact", "--events"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["events"]
    assert status["handoff_summary"]["handoffs"][0]["handoff_id"] == record["handoff_id"]
    assert cli.main([*prefix, "status", run_id, "--format", "human"]) == 0
    assert "1 exported, 0 evidence packets" in capsys.readouterr().out

    for output_args in (["--json"], ["--format", "json"]):
        assert cli.main([*prefix, "chat", "--run", run_id, "--message", "status", *output_args]) == 0
        turn = json.loads(capsys.readouterr().out)
        assert turn["handoff_summary"] == status["handoff_summary"]
        assert "1 exported, 0 evidence packets" in turn["reply"]
    assert cli.main([*prefix, "chat", "--run", run_id, "--message", "aproove", "--json"]) == 0
    guidance = json.loads(capsys.readouterr().out)
    assert guidance["intent"] == "guidance"
    commands = ["help", "status", "profiles", "start", "advance", "revise", "abort", "stop", "checkpoint"]
    assert guidance["suggested_actions"] == commands
    assert ", ".join(commands) in guidance["reply"]


def test_autopilot_events_hardening_conflicts_and_whitespace_chat_no_orphan(autopilot_console, tmp_path: Path):
    client, state, _repo = autopilot_console

    # 1. Whitespace-only /api/autopilot/chat must fail 400 BEFORE creating any session or lock file
    sessions_dir = state.root / "autopilot" / "sessions"
    blank_resp = client.post("/api/autopilot/chat", json={"message": "   \t\n  ", "project": "demo"})
    assert blank_resp.status_code == 400
    assert not sessions_dir.exists() or list(sessions_dir.iterdir()) == []

    # Keep the detail response bounded even for a large event history.
    created = client.post(
        "/api/autopilot/runs",
        json={
            "config": {"project": "demo", "workflow": "test-training-dag", "goal": "Events hardening"},
            "human_gates": ["flow/map"],
            "checkpoint_ttl_seconds": 30,
            "advance": True,
        },
    )
    assert created.status_code == 200, created.text
    run_id = created.json()["run_id"]
    decision_id = created.json()["pending_decision"]["decision_id"]
    run_dir = state.root / "autopilot" / "runs" / run_id
    with state.transaction() as db:
        for _ in range(600):
            _events.insert(db, run_id, "progress", {"blob": "x" * 1000})
    tail = _events.append_event(run_dir, "tail_marker", {"note": "line\u2028kept"})
    tail_resp = client.get(f"/api/autopilot/runs/{run_id}", params={"event_limit": 5})
    assert tail_resp.status_code == 200
    assert tail_resp.json()["events"][-1] == tail
    assert len(tail_resp.json()["events"]) == 5

    with _store.advance_lock(run_dir):
        busy = client.post(f"/api/autopilot/runs/{run_id}/advance", json={})
        assert busy.status_code == 409, busy.text
        assert "currently advancing in another process" in busy.json()["error"]

    # 4. Expired checkpoint decision -> 409 Conflict (persisted past deadline, no engine.time coupling)
    _, state_doc = _store.load_run_state(state, run_id)
    state_doc["pending_decision"].update(expires_at_epoch=1_577_836_800.0, expires_at="2020-01-01T00:00:00Z")
    _store.save_run_state(run_dir, state_doc)
    expired_decide = client.post(
        f"/api/autopilot/runs/{run_id}/decide",
        json={"action": "approve", "decision_id": decision_id},
    )
    assert expired_decide.status_code == 409, expired_decide.text
    assert "expired" in expired_decide.json()["error"]


def test_autopilot_http_security_csrf_origin_and_auth_token(autopilot_console, tmp_path: Path):
    client, _state, _repo = autopilot_console

    # Prepare one profile and one paused run for mutating endpoint security probes
    client.post(
        "/api/autopilot/profiles",
        json={"name": "sec-prof", "config": {"project": "demo", "workflow": "test-training-dag"}},
    )
    started = client.post(
        "/api/autopilot/runs",
        json={"profile": "sec-prof", "goal": "Security check", "human_gates": ["flow/map"], "advance": True},
    )
    assert started.status_code == 200, started.text
    run_id = started.json()["run_id"]

    mutating_requests = [
        ("POST", "/api/autopilot/profiles", {"name": "x", "config": {"project": "demo", "workflow": "test-training-dag"}}),
        ("DELETE", "/api/autopilot/profiles/sec-prof", None),
        ("POST", "/api/autopilot/runs", {"profile": "sec-prof", "goal": "x"}),
        ("POST", f"/api/autopilot/runs/{run_id}/advance", {}),
        ("POST", f"/api/autopilot/runs/{run_id}/decide", {"action": "abort", "decision_id": "abc"}),
        ("POST", f"/api/autopilot/runs/{run_id}/checkpoint", {"node": "flow/map", "mode": "auto"}),
        ("POST", f"/api/autopilot/runs/{run_id}/stop", {"reason": "x"}),
        ("POST", "/api/autopilot/chat", {"message": "help"}),
    ]

    for method, url, payload in mutating_requests:
        # Missing/empty X-Ergora-Request header -> 403
        res_no_hdr = client.request(method, url, json=payload, headers={"X-Ergora-Request": ""})
        assert res_no_hdr.status_code == 403, (method, url, res_no_hdr.status_code)

        # Disallowed Origin -> 403
        res_bad_origin = client.request(
            method,
            url,
            json=payload,
            headers={"Origin": "https://attacker.example", "X-Ergora-Request": "1"},
        )
        assert res_bad_origin.status_code == 403, (method, url, res_bad_origin.status_code)

        # Cross-site Sec-Fetch-Site -> 403
        res_cross_site = client.request(
            method,
            url,
            json=payload,
            headers={"Sec-Fetch-Site": "cross-site", "X-Ergora-Request": "1"},
        )
        assert res_cross_site.status_code == 403, (method, url, res_cross_site.status_code)

    # Read endpoints enforce Sec-Fetch-Site and Cache-Control: no-store
    for read_url in ("/api/autopilot/profiles", "/api/autopilot/runs", "/api/autopilot/sessions"):
        assert client.get(read_url, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        ok = client.get(read_url)
        assert ok.status_code == 200
        assert ok.headers["cache-control"] == "no-store"

    # Auth token enforcement when enabled on create_app
    auth_state = State(tmp_path / "auth-home")
    ephemeral_token = secrets.token_urlsafe(16)
    with TestClient(create_app(auth_state.root, auth_token=ephemeral_token), base_url="http://127.0.0.1:8977") as authed:
        assert authed.get("/api/autopilot/profiles").status_code == 401
        ok_auth = authed.get("/api/autopilot/profiles", headers={"Authorization": f"Bearer {ephemeral_token}"})
        assert ok_auth.status_code == 200


def test_autopilot_console_static_assets_and_security_hygiene(autopilot_console):
    client, _state, _repo = autopilot_console

    index = client.get("/")
    assert index.status_code == 200
    assert 'data-tab="autopilot"' in index.text
    assert "/assets/app.js" in index.text
    assert "script-src 'self'" in index.headers["content-security-policy"]

    asset = client.get("/assets/autopilot.js")
    assert asset.status_code == 200
    assert "export function autopilotView" in asset.text

    # Verify zero forbidden DOM sinks or external URLs across touched console assets
    for name in ("autopilot.js", "api.js", "app.js", "studio.js"):
        raw = (CONSOLE_DIR / name).read_text(encoding="utf-8")
        for pattern in _FORBIDDEN_DOM_SINK_PATTERNS:
            assert not re.search(pattern, raw), f"Forbidden DOM sink {pattern!r} in {name}"
        assert not re.search(r"https?://(?:unpkg|cdn\.jsdelivr|cdnjs)\.", raw), f"External CDN in {name}"

    css_text = (CONSOLE_DIR / "style.css").read_text(encoding="utf-8")
    assert "http://" not in css_text and "https://" not in css_text
    for cls in (
        ".autopilot-workspace",
        ".autopilot-decision-card",
        ".autopilot-chat-transcript",
        ".autopilot-checkpoint-bar",
        ".autopilot-admission-card",
    ):
        assert cls in css_text


@pytest.mark.skipif(NODE_BIN is None, reason="node binary not available")
def test_autopilot_frontend_module_xss_decision_card_checkpoint_and_chat():
    assert NODE_BIN is not None
    console_uri = CONSOLE_DIR.resolve().as_uri()
    script = f"""
class ClassList {{
  constructor(el) {{ this.el = el; }}
  _parts() {{ return String(this.el.className || '').split(/\\s+/).filter(Boolean); }}
  add(c) {{ const p = new Set(this._parts()); p.add(c); this.el.className = [...p].join(' '); }}
  remove(c) {{ this.el.className = this._parts().filter((x) => x !== c).join(' '); }}
  contains(c) {{ return this._parts().includes(c); }}
  toggle(c, force) {{
    const has = this.contains(c);
    const next = force === undefined ? !has : Boolean(force);
    if (next) this.add(c); else this.remove(c);
    return next;
  }}
}}

class FakeNode {{
  constructor(tag, text = null) {{
    this.tagName = tag ? tag.toUpperCase() : '#text';
    this.nodeType = tag ? 1 : 3;
    this._text = text === null ? '' : String(text);
    this.children = [];
    this.parentElement = null;
    this.attributes = {{}};
    this.listeners = new Map();
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.selected = false;
    this.className = '';
    this.classList = new ClassList(this);
    this._connected = false;
  }}
  get isConnected() {{
    let cur = this;
    while (cur) {{
      if (cur._connected) return true;
      cur = cur.parentElement;
    }}
    return false;
  }}
  get textContent() {{
    if (this.nodeType === 3) return this._text;
    return this.children.map((c) => c.textContent).join('');
  }}
  set textContent(v) {{
    if (this.nodeType === 3) {{ this._text = String(v); return; }}
    this.children = [new FakeNode(null, String(v))];
  }}
  setAttribute(k, v) {{
    this.attributes[k] = String(v);
    if (k === 'class') this.className = String(v);
  }}
  getAttribute(k) {{
    if (k === 'class') return this.className;
    return this.attributes[k] ?? null;
  }}
  append(...items) {{
    for (const item of items) {{
      if (item === null || item === undefined) {{
        throw new Error('DOM append/replaceChildren received null or undefined child');
      }}
      const child = item instanceof FakeNode ? item : new FakeNode(null, item);
      child.parentElement = this;
      this.children.push(child);
    }}
  }}
  replaceChildren(...items) {{
    for (const c of this.children) c.parentElement = null;
    this.children = [];
    this.append(...items);
  }}
  addEventListener(type, fn) {{
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }}
  async dispatch(type, event = {{}}) {{
    const fns = this.listeners.get(type) || [];
    for (const fn of fns) {{
      await fn({{ target: this, currentTarget: this, preventDefault: () => {{}}, ...event }});
    }}
  }}
  _matches(sel) {{
    if (this.nodeType !== 1) return false;
    const attrEq = sel.match(/^\\[([^=\\]]+)="([^"]*)"\\]$/);
    if (attrEq) return this.getAttribute(attrEq[1]) === attrEq[2];
    const attrOnly = sel.match(/^\\[([^=\\]]+)\\]$/);
    if (attrOnly) return this.getAttribute(attrOnly[1]) !== null;
    if (sel.startsWith('#')) return this.getAttribute('id') === sel.slice(1);
    return this.tagName === sel.toUpperCase();
  }}
  querySelectorAll(sel) {{
    const out = [];
    const walk = (n) => {{
      for (const c of n.children) {{
        if (c._matches(sel)) out.push(c);
        if (c.nodeType === 1) walk(c);
      }}
    }};
    walk(this);
    return out;
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
}}

const body = new FakeNode('body');
body._connected = true;
const noticeEl = new FakeNode('div');
noticeEl.setAttribute('id', 'notice');
body.append(noticeEl);

globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.sessionStorage = {{ getItem: () => null, setItem: () => {{}} }};
const _rawSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms, ...args) => {{
  const handle = _rawSetTimeout(fn, ms, ...args);
  if (Number(ms) >= 1000 && typeof handle?.unref === 'function') handle.unref();
  return handle;
}};
globalThis.document = {{
  body,
  documentElement: {{ dataset: {{ theme: 'obsidian' }} }},
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => new FakeNode(null, text),
  querySelector: (sel) => body.querySelector(sel),
  querySelectorAll: (sel) => body.querySelectorAll(sel),
}};

const requests = [];
const sampleRun = {{
  run_id: 'abcdef0123456789',
  project: 'demo',
  profile_name: 'opt',
  workflow: {{ id: 'training-opt', version: '1.0.0', preset: 'test-training-dag' }},
  status: 'awaiting_decision',
  round: 1,
  config: {{
    default_gate: 'auto',
    auto_accept: false,
    budget: {{ wall_seconds: 600, leaf_timeout_seconds: 120, max_rounds: 3, checkpoint_ttl_seconds: 60 }},
  }},
  initial_context: {{ goal: 'Inspect <script>alert(1)</script>' }},
  checkpoints: {{
    'root/flow/map': {{ mode: 'human', when: 'before' }},
    final_accept: {{ mode: 'human', when: 'after' }},
  }},
  leaves: [
    {{ path: 'root/flow/map', short_path: 'flow/map', role: 'inspector', readonly_safe: true }},
    {{ path: 'root/kernel/assess', short_path: 'kernel/assess', role: 'reviewer', readonly_safe: true }},
  ],
  node_states: {{
    'root/flow/map': {{ status: 'pending', attempts: 0, summary: '<img src=x onerror=alert(1)>', verdict: null }},
    'root/kernel/assess': {{ status: 'pending', attempts: 0, summary: null, verdict: null }},
  }},
  pending_decision: {{
    decision_id: 'dec123456789abcd',
    kind: 'node_checkpoint',
    node: 'root/flow/map',
    short_node: 'flow/map',
    phase: 'before',
    round: 1,
    role: 'inspector',
    summary: 'Gate summary <img src=x onerror=alert(2)>',
    options: ['approve', 'revise', 'abort'],
  }},
  acceptance_report: null,
  execution_elapsed_seconds: 4.5,
  events: [{{ timestamp: '2026-01-01T00:00:00Z', event: 'checkpoint_paused', details: {{ node: 'root/flow/map' }} }}],
}};

let currentRun = structuredClone(sampleRun);
const secondRun = {{
  ...structuredClone(sampleRun),
  run_id: 'fedcba9876543210',
  status: 'running',
  pending_decision: null,
  initial_context: {{ goal: 'Second concurrent run' }},
}};
let currentSession = {{
  session_id: 'sup-demo1',
  project: 'demo',
  profile_name: 'opt',
  active_run_id: 'abcdef0123456789',
  transcript: [
    {{ timestamp: '2026-01-01T00:00:01Z', role: 'supervisor', intent: 'status', text: 'Reply <script>bad()</script>' }},
  ],
}};
const secondSession = {{
  session_id: 'sup-demo2',
  project: 'demo',
  profile_name: null,
  active_run_id: null,
  transcript: [
    {{ timestamp: '2026-01-01T00:00:02Z', role: 'supervisor', intent: 'help', text: 'Second session transcript' }},
  ],
}};
let profilesList = [{{ name: 'opt', project: 'demo', workflow: 'test-training-dag', mode: 'text-only', default_gate: 'auto', human_checkpoints: ['flow/map'] }}];
let delaySecondRunResolve = null;
let delaySecondSessionResolve = null;
let delayChatResolve = null;
let decideConflictOnce = true;
let failSecondRunFetch = false;
let failSecondSessionFetch = false;

globalThis.fetch = async (url, options = {{}}) => {{
  const method = options.method || 'GET';
  const bodyObj = options.body ? JSON.parse(options.body) : null;
  requests.push({{ url, method, headers: options.headers || {{}}, body: bodyObj }});
  if (url === '/api/autopilot/profiles' && method === 'GET') {{
    return {{ ok: true, status: 200, json: async () => ({{ schema_version: 1, profiles: structuredClone(profilesList) }}) }};
  }}
  if (url === '/api/autopilot/profiles/opt' && method === 'DELETE') {{
    profilesList = [];
    return {{ ok: true, status: 200, json: async () => ({{ deleted: true, name: 'opt' }}) }};
  }}
  if (url.startsWith('/api/autopilot/runs?') || url === '/api/autopilot/runs') {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        schema_version: 1,
        runs: [
          {{ run_id: currentRun.run_id, project: 'demo', workflow: 'test-training-dag', status: currentRun.status, round: 1, pending_node: currentRun.pending_decision?.short_node || null }},
          {{ run_id: secondRun.run_id, project: 'demo', workflow: 'test-training-dag', status: secondRun.status, round: 1, pending_node: null }},
        ],
      }}),
    }};
  }}
  if (url === '/api/autopilot/runs/abcdef0123456789' && method === 'GET') {{
    return {{ ok: true, status: 200, json: async () => structuredClone(currentRun) }};
  }}
  if (url === '/api/autopilot/runs/fedcba9876543210' && method === 'GET') {{
    if (delaySecondRunResolve === 'armed') {{
      await new Promise((r) => {{ delaySecondRunResolve = r; }});
    }}
    if (failSecondRunFetch) {{
      return {{ ok: false, status: 500, text: async () => JSON.stringify({{ error: 'Simulated run fetch failure' }}) }};
    }}
    return {{ ok: true, status: 200, json: async () => structuredClone(secondRun) }};
  }}
  if (url === '/api/autopilot/runs/abcdef0123456789/decide' && method === 'POST') {{
    if (decideConflictOnce) {{
      decideConflictOnce = false;
      return {{ ok: false, status: 409, text: async () => JSON.stringify({{ error: 'Transient 409 conflict' }}) }};
    }}
    currentRun.status = 'running';
    currentRun.pending_decision = null;
    return {{ ok: true, status: 200, json: async () => structuredClone(currentRun) }};
  }}
  if (url === '/api/autopilot/runs/abcdef0123456789/checkpoint' && method === 'POST') {{
    currentRun.checkpoints['root/kernel/assess'] = {{ mode: bodyObj.mode, when: bodyObj.when || 'before' }};
    return {{ ok: true, status: 200, json: async () => structuredClone(currentRun) }};
  }}
  if (url === '/api/autopilot/sessions' && method === 'GET') {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        schema_version: 1,
        sessions: [
          {{ session_id: 'sup-demo1', project: 'demo', profile_name: 'opt', active_run_id: 'abcdef0123456789' }},
          {{ session_id: 'sup-demo2', project: 'demo', profile_name: null, active_run_id: null }},
        ],
      }}),
    }};
  }}
  if (url === '/api/autopilot/sessions/sup-demo1' && method === 'GET') {{
    return {{ ok: true, status: 200, json: async () => structuredClone(currentSession) }};
  }}
  if (url === '/api/autopilot/sessions/sup-demo2' && method === 'GET') {{
    if (delaySecondSessionResolve === 'armed') {{
      await new Promise((r) => {{ delaySecondSessionResolve = r; }});
    }}
    if (failSecondSessionFetch) {{
      return {{ ok: false, status: 500, text: async () => JSON.stringify({{ error: 'Simulated session fetch failure' }}) }};
    }}
    return {{ ok: true, status: 200, json: async () => structuredClone(secondSession) }};
  }}
  if (url === '/api/autopilot/chat' && method === 'POST') {{
    if (delayChatResolve === 'armed') {{
      await new Promise((r) => {{ delayChatResolve = r; }});
    }}
    currentSession.transcript.push({{ role: 'user', text: bodyObj.message }});
    currentSession.transcript.push({{ role: 'supervisor', intent: 'status', text: 'OK <img src=x onerror=alert(3)>' }});
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        session_id: bodyObj.session_id || 'sup-demo1',
        intent: 'status',
        reply: 'OK <img src=x onerror=alert(3)>',
        run_id: 'abcdef0123456789',
        profile_name: 'opt',
        suggested_actions: ['status'],
        transcript: structuredClone(currentSession.transcript),
      }}),
    }};
  }}
  throw new Error('Unexpected fetch: ' + method + ' ' + url);
}};

const {{ app }} = await import("{console_uri}/state.js");
const ap = await import("{console_uri}/autopilot.js");

app.project = 'demo';
app.bootstrap = {{ state_directory: '/tmp/home', projects: [{{ id: 'demo' }}] }};

const mainEl = new FakeNode('main');
body.append(mainEl);

const mountView = () => {{
  const refresh = async () => {{
    mountView();
  }};
  mainEl.replaceChildren(...ap.autopilotView({{ refresh }}));
}};
mountView();
await new Promise((r) => setTimeout(r, 20));

const root = mainEl.querySelector('[data-autopilot-root]');
await root.querySelector('[data-launch-mode="inline"]').dispatch('click');
const starterYaml = root.querySelector('[data-autopilot-config-text]').value;
const xssImgCount = root.querySelectorAll('img').length;
const xssScriptCount = root.querySelectorAll('script').length;
const hasLiteralXssText = root.textContent.includes('<img src=x onerror=alert(2)>') && root.textContent.includes('<script>bad()</script>');
const decisionCardFound = root.querySelector('[data-autopilot-decision-card]') !== null;

// Submit Approve on Decision Card: first hits 409 conflict -> MUST preserve decisionNote!
const noteInput = root.querySelector('[data-autopilot-decision-note]');
noteInput.value = 'Looks good';
await noteInput.dispatch('input');
await root.querySelector('[data-autopilot-decide="approve"]').dispatch('click');
await new Promise((r) => setTimeout(r, 20));
const notePreservedAfter409 = root.querySelector('[data-autopilot-decision-note]')?.value === 'Looks good';
const errorShownAfter409 = root.querySelector('[data-autopilot-error]')?.textContent.includes('Transient 409 conflict') === true;

// Retry Approve -> succeeds
await root.querySelector('[data-autopilot-decide="approve"]').dispatch('click');
await new Promise((r) => setTimeout(r, 20));
const decideReq = requests.filter((r) => r.url.endsWith('/decide')).at(-1);

// Toggle mid-flight checkpoint on kernel/assess
await root.querySelector('[data-autopilot-leaf-toggle="kernel/assess"]').dispatch('click');
await new Promise((r) => setTimeout(r, 20));
const cpReq = requests.find((r) => r.url.endsWith('/checkpoint'));

// Delete last profile: verifies bodyless DELETE sends X-Ergora-Request: 1 AND clears launchProfile
await root.querySelector('[data-autopilot-delete-profile="opt"]').dispatch('click');
await new Promise((r) => setTimeout(r, 20));
const delReq = requests.find((r) => r.method === 'DELETE');
await root.querySelector('[data-launch-mode="profile"]').dispatch('click');
const launchProfileAfterDelete = root.querySelector('[data-autopilot-launch-profile]').value;

// Send Supervisor chat message while typing a follow-up draft mid-flight
// Also verifies existing session does NOT send payload.project
delayChatResolve = 'armed';
const chatInput = root.querySelector('[data-autopilot-chat-input]');
chatInput.value = '需要我决策';
await chatInput.dispatch('input');
const chatPromise = root.querySelector('[data-autopilot-chat-form]').dispatch('submit');
await new Promise((r) => setTimeout(r, 5));
const chatInputWhilePending = root.querySelector('[data-autopilot-chat-input]');
chatInputWhilePending.value = 'follow-up draft';
await chatInputWhilePending.dispatch('input');
delayChatResolve();
await chatPromise;
await new Promise((r) => setTimeout(r, 20));
const chatReq = requests.find((r) => r.url === '/api/autopilot/chat');
const draftPreserved = root.querySelector('[data-autopilot-chat-input]').value === 'follow-up draft';

// Sync button non-deadlock: clicking Sync triggers refresh() remount without stranding loading=true
await mainEl.querySelector('[data-autopilot-sync]').dispatch('click');
await new Promise((r) => setTimeout(r, 25));
const syncedRoot = mainEl.querySelector('[data-autopilot-root]');
const syncLoadingStuck = syncedRoot.querySelector('[data-autopilot-loading]') !== null;
const syncHasRunDetail = syncedRoot.querySelector('[data-autopilot-run-detail]') !== null;

// Cross-run & cross-session concurrent click race: both responses must land cleanly
delaySecondRunResolve = 'armed';
delaySecondSessionResolve = 'armed';
const runClick = syncedRoot.querySelector('[data-autopilot-run-id="fedcba9876543210"]').dispatch('click');
const sessionSelect = syncedRoot.querySelector('[data-autopilot-session-select]');
sessionSelect.value = 'sup-demo2';
const sessChange = sessionSelect.dispatch('change');
await new Promise((r) => setTimeout(r, 5));
delaySecondSessionResolve();
delaySecondRunResolve();
await Promise.all([runClick, sessChange]);
await new Promise((r) => setTimeout(r, 20));
const raceRunDetailId = syncedRoot.querySelector('[data-autopilot-run-detail]')?.getAttribute('data-autopilot-run-detail');
const raceTranscriptHasSecond = syncedRoot.querySelector('[data-autopilot-transcript]').textContent.includes('Second session transcript');

// Remount during in-flight busy mutation: buttons on newly mounted container must re-enable when mutation settles
delayChatResolve = 'armed';
const preRemountInput = syncedRoot.querySelector('[data-autopilot-chat-input]');
preRemountInput.value = 'status';
await preRemountInput.dispatch('input');
const remountChatPromise = syncedRoot.querySelector('[data-autopilot-chat-form]').dispatch('submit');
await new Promise((r) => setTimeout(r, 5));
await mainEl.querySelector('[data-autopilot-sync]').dispatch('click');
await new Promise((r) => setTimeout(r, 15));
const postRemountRoot = mainEl.querySelector('[data-autopilot-root]');
const disabledDuringBusy = postRemountRoot.querySelector('[data-autopilot-chat-send]').disabled === true;
delayChatResolve();
await remountChatPromise;
await new Promise((r) => setTimeout(r, 20));
const enabledAfterBusyOnNewContainer = postRemountRoot.querySelector('[data-autopilot-chat-send]').disabled === false;

// Failed selectRun / selectSession clears stale detail pane so selection & detail stay consistent
failSecondRunFetch = true;
failSecondSessionFetch = true;
await postRemountRoot.querySelector('[data-autopilot-run-id="fedcba9876543210"]').dispatch('click');
await new Promise((r) => setTimeout(r, 15));
const staleRunClearedOnError = postRemountRoot.querySelector('[data-autopilot-run-detail]') === null;
const sessSelErr = postRemountRoot.querySelector('[data-autopilot-session-select]');
sessSelErr.value = 'sup-demo2';
await sessSelErr.dispatch('change');
await new Promise((r) => setTimeout(r, 15));
const staleSessionClearedOnError = !postRemountRoot.querySelector('[data-autopilot-transcript]').textContent.includes('Second session transcript');

console.log(JSON.stringify({{
  starterYaml,
  xssImgCount,
  xssScriptCount,
  hasLiteralXssText,
  decisionCardFound,
  notePreservedAfter409,
  errorShownAfter409,
  decideReq,
  cpReq,
  delReq,
  launchProfileAfterDelete,
  chatReq,
  draftPreserved,
  syncLoadingStuck,
  syncHasRunDetail,
  raceRunDetailId,
  raceTranscriptHasSecond,
  disabledDuringBusy,
  enabledAfterBusyOnNewContainer,
  staleRunClearedOnError,
  staleSessionClearedOnError,
  toneCompleted: ap.autopilotStatusTone('completed'),
  toneAwaiting: ap.autopilotStatusTone('awaiting_decision'),
  parsedGates: ap.parseGateList('kernel/assess, final_accept, kernel/assess'),
}}));
"""
    proc = subprocess.run(
        [NODE_BIN, "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    res = json.loads([line for line in proc.stdout.splitlines() if line.strip()][-1])
    assert profiles.parse_config_bytes(res["starterYaml"].encode(), ".yaml")["workflow"] == (
        "training-optimization-loop"
    )
    assert res["xssImgCount"] == 0
    assert res["xssScriptCount"] == 0
    assert res["hasLiteralXssText"] is True
    assert res["decisionCardFound"] is True
    assert res["notePreservedAfter409"] is True
    assert res["errorShownAfter409"] is True
    assert res["decideReq"]["headers"]["X-Ergora-Request"] == "1"
    assert res["decideReq"]["body"] == {
        "action": "approve",
        "decision_id": "dec123456789abcd",
        "note": "Looks good",
        "advance": False,
    }
    assert res["cpReq"]["headers"]["X-Ergora-Request"] == "1"
    assert res["cpReq"]["body"]["node"] == "kernel/assess"
    assert res["cpReq"]["body"]["mode"] == "human"
    assert res["delReq"]["method"] == "DELETE"
    assert res["delReq"]["headers"]["X-Ergora-Request"] == "1"
    assert res["delReq"]["body"] is None
    assert res["launchProfileAfterDelete"] == ""
    assert res["chatReq"]["headers"]["X-Ergora-Request"] == "1"
    assert res["chatReq"]["body"]["message"] == "需要我决策"
    assert res["chatReq"]["body"]["session_id"] == "sup-demo1"
    assert "project" not in res["chatReq"]["body"]
    assert res["draftPreserved"] is True
    assert res["syncLoadingStuck"] is False
    assert res["syncHasRunDetail"] is True
    assert res["raceRunDetailId"] == "fedcba9876543210"
    assert res["raceTranscriptHasSecond"] is True
    assert res["disabledDuringBusy"] is True
    assert res["enabledAfterBusyOnNewContainer"] is True
    assert res["staleRunClearedOnError"] is True
    assert res["staleSessionClearedOnError"] is True
    assert res["toneCompleted"] == "green"
    assert res["toneAwaiting"] == "amber"
    assert res["parsedGates"] == ["kernel/assess", "final_accept"]


@pytest.mark.skipif(NODE_BIN is None, reason="node binary not available")
def test_autopilot_frontend_admission_display_xss_and_legacy_fallback():
    assert NODE_BIN is not None
    console_uri = CONSOLE_DIR.resolve().as_uri()
    script = f"""
class ClassList {{
  constructor(el) {{ this.el = el; }}
  _parts() {{ return String(this.el.className || '').split(/\\s+/).filter(Boolean); }}
  add(c) {{ const p = new Set(this._parts()); p.add(c); this.el.className = [...p].join(' '); }}
  remove(c) {{ this.el.className = this._parts().filter((x) => x !== c).join(' '); }}
  contains(c) {{ return this._parts().includes(c); }}
}}

class FakeNode {{
  constructor(tag, text = null) {{
    this.tagName = tag ? tag.toUpperCase() : '#text';
    this.nodeType = tag ? 1 : 3;
    this._text = text === null ? '' : String(text);
    this.children = [];
    this.parentElement = null;
    this.attributes = {{}};
    this.listeners = new Map();
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.selected = false;
    this.className = '';
    this.classList = new ClassList(this);
    this._connected = false;
  }}
  get isConnected() {{
    let cur = this;
    while (cur) {{
      if (cur._connected) return true;
      cur = cur.parentElement;
    }}
    return false;
  }}
  get textContent() {{
    if (this.nodeType === 3) return this._text;
    return this.children.map((c) => c.textContent).join('');
  }}
  set textContent(v) {{
    if (this.nodeType === 3) {{ this._text = String(v); return; }}
    this.children = [new FakeNode(null, String(v))];
  }}
  setAttribute(k, v) {{
    this.attributes[k] = String(v);
    if (k === 'class') this.className = String(v);
  }}
  getAttribute(k) {{
    if (k === 'class') return this.className;
    return this.attributes[k] ?? null;
  }}
  append(...items) {{
    for (const item of items) {{
      if (item === null || item === undefined) {{
        throw new Error('DOM append received null or undefined');
      }}
      const child = item instanceof FakeNode ? item : new FakeNode(null, item);
      child.parentElement = this;
      this.children.push(child);
    }}
  }}
  replaceChildren(...items) {{
    for (const c of this.children) c.parentElement = null;
    this.children = [];
    this.append(...items);
  }}
  addEventListener(type, fn) {{
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }}
  async dispatch(type, event = {{}}) {{
    const fns = this.listeners.get(type) || [];
    for (const fn of fns) {{
      await fn({{ target: this, currentTarget: this, preventDefault: () => {{}}, ...event }});
    }}
  }}
  _matches(sel) {{
    if (this.nodeType !== 1) return false;
    const attrEq = sel.match(/^\\[([^=\\]]+)="([^"]*)"\\]$/);
    if (attrEq) return this.getAttribute(attrEq[1]) === attrEq[2];
    const attrOnly = sel.match(/^\\[([^=\\]]+)\\]$/);
    if (attrOnly) return this.getAttribute(attrOnly[1]) !== null;
    if (sel.startsWith('#')) return this.getAttribute('id') === sel.slice(1);
    return this.tagName === sel.toUpperCase();
  }}
  querySelectorAll(sel) {{
    const out = [];
    const walk = (n) => {{
      for (const c of n.children) {{
        if (c._matches(sel)) out.push(c);
        if (c.nodeType === 1) walk(c);
      }}
    }};
    walk(this);
    return out;
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
}}

const body = new FakeNode('body');
body._connected = true;
const noticeEl = new FakeNode('div');
noticeEl.setAttribute('id', 'notice');
body.append(noticeEl);

globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.sessionStorage = {{ getItem: () => null, setItem: () => {{}} }};
const _rawSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms, ...args) => {{
  const handle = _rawSetTimeout(fn, ms, ...args);
  if (Number(ms) >= 1000 && typeof handle?.unref === 'function') handle.unref();
  return handle;
}};
globalThis.document = {{
  body,
  documentElement: {{ dataset: {{ theme: 'obsidian' }} }},
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => new FakeNode(null, text),
  querySelector: (sel) => body.querySelector(sel),
  querySelectorAll: (sel) => body.querySelectorAll(sel),
}};

const runWithAdmission = {{
  run_id: '1111222233334444',
  project: 'demo',
  workflow: {{ id: 'training-opt', version: '1.0.0', preset: 'test-training-dag' }},
  status: 'running',
  round: 1,
  config: {{
    default_gate: 'auto',
    auto_accept: false,
    budget: {{ wall_seconds: 600, leaf_timeout_seconds: 120, max_rounds: 3 }},
  }},
  initial_context: {{ goal: 'Admission test' }},
  checkpoints: {{}},
  leaves: [
    {{ path: 'root/flow/map', short_path: 'flow/map', role: 'inspector', readonly_safe: true }},
    {{ path: 'root/apply/patch', short_path: 'apply/patch', role: 'editor', readonly_safe: false }},
  ],
  node_states: {{
    'root/flow/map': {{ status: 'pending', attempts: 0, summary: null, verdict: null }},
    'root/apply/patch': {{ status: 'pending', attempts: 0, summary: null, verdict: null }},
  }},
  pending_decision: null,
  acceptance_report: null,
  execution_elapsed_seconds: 0.0,
  events: [],
  admission: {{
    mode: 'text-only',
    context: {{
      access: 'frozen-prompt',
      task_text_provided: true,
      task_file: null,
      context_files: ['  path/a.py  ', 'path/<img src=x onerror=alert(1)>.md'],
      evidence_files: [
        {{
          name: '  joint-score.json  ',
          size: 571,
          sha256: '4972feddba6743f6aa02021e859e051b280a1b580c9681c58ad1946fb6951f4a',
        }},
        {{
          name: '<img src=x onerror=alert(9)>.txt',
          size: 42,
          sha256: 'abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789',
        }},
      ],
    }},
    routes: [
      {{ path: 'flow/map', tool: 'codex', source: 'workflow-default', mode: 'text-only', model: 'gpt-6.2-sol', unknown_extra: 1 }},
      {{ path: 'analysis/design', tool: 'antigravity-cli', source: 'project-binding', mode: 'text-only' }},
    ],
    diagnostics: [
      {{
        code: 'workspace_context_unavailable',
        severity: 'info',
        message: '  Workspace files are unavailable <script>alert(1)</script>  ',
      }},
      {{
        code: 'whitespace_only_msg',
        severity: 'info',
        message: '   \\t\\n  ',
      }},
      {{
        code: 'codex_ambient_provider_ignored',
        severity: 'warning',
        message: 'Ambient provider detected',
        remediation: 'Pass routing.codex_config <img src=x onerror=alert(2)>',
      }},
      {{
        code: 'route_blocked',
        severity: 'error',
        message: 'Hard error diagnostic',
      }},
    ],
  }},
}};

const legacyRun = {{
  ...structuredClone(runWithAdmission),
  run_id: '5555666677778888',
}};
delete legacyRun.admission;

const fetchedUrls = [];
globalThis.fetch = async (url, options = {{}}) => {{
  fetchedUrls.push((options.method || 'GET') + ' ' + url);
  if (url === '/api/autopilot/profiles') {{
    return {{ ok: true, status: 200, json: async () => ({{ schema_version: 1, profiles: [] }}) }};
  }}
  if (url === '/api/autopilot/runs' || url.startsWith('/api/autopilot/runs?')) {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        schema_version: 1,
        runs: [
          {{ run_id: runWithAdmission.run_id, project: 'demo', workflow: 'test-training-dag', status: 'running', round: 1, pending_node: null }},
          {{ run_id: legacyRun.run_id, project: 'demo', workflow: 'test-training-dag', status: 'running', round: 1, pending_node: null }},
        ],
      }}),
    }};
  }}
  if (url === '/api/autopilot/runs/1111222233334444') {{
    return {{ ok: true, status: 200, json: async () => structuredClone(runWithAdmission) }};
  }}
  if (url === '/api/autopilot/runs/5555666677778888') {{
    return {{ ok: true, status: 200, json: async () => structuredClone(legacyRun) }};
  }}
  if (url === '/api/autopilot/sessions') {{
    return {{ ok: true, status: 200, json: async () => ({{ schema_version: 1, sessions: [] }}) }};
  }}
  throw new Error('Unexpected fetch: ' + url);
}};

const {{ app }} = await import("{console_uri}/state.js");
const ap = await import("{console_uri}/autopilot.js");

// 1. Direct helper checks: null/malformed/degenerate/legacy inputs return null
const nullCasesAllNull = [
  ap.renderAdmissionSection(null),
  ap.renderAdmissionSection(undefined),
  ap.renderAdmissionSection({{}}),
  ap.renderAdmissionSection({{ admission: null }}),
  ap.renderAdmissionSection({{ admission: 'bad' }}),
  ap.renderAdmissionSection({{ admission: [] }}),
  ap.renderAdmissionSection({{ admission: {{}} }}),
  ap.renderAdmissionSection({{ admission: {{ context: {{}} }} }}),
  ap.renderAdmissionSection({{ admission: {{ mode: '   ', context: {{ access: '  ', evidence_files: [] }} }} }}),
].every((item) => item === null);

// Empty context_files, attached task_file, unknown access string, empty routes array, absent evidence_files
const minimalCard = ap.renderAdmissionSection({{
  admission: {{
    mode: 'task-mcp',
    context: {{ access: 'custom-access-mode', task_text_provided: false, task_file: 'docs/task.md', context_files: [] }},
    routes: [],
    diagnostics: [],
  }},
}});
const minimalText = minimalCard ? minimalCard.textContent : '';
const minimalHasEvidence = minimalCard?.querySelector('[data-autopilot-admission-evidence]') !== null;

// 2. Full mounted view: renders admission for runWithAdmission, omits for legacyRun
app.project = 'demo';
app.bootstrap = {{ state_directory: '/tmp/admission-home', projects: [{{ id: 'demo' }}] }};
const mainEl = new FakeNode('main');
body.append(mainEl);
mainEl.replaceChildren(...ap.autopilotView());
await new Promise((r) => setTimeout(r, 25));

const root = mainEl.querySelector('[data-autopilot-root]');
const card = root.querySelector('[data-autopilot-admission]');
const cardText = card ? card.textContent : '';
const materialsText = card?.querySelector('[data-autopilot-admission-materials]')?.textContent || '';
const evidenceText = card?.querySelector('[data-autopilot-admission-evidence]')?.textContent || '';
const routeRows = card?.querySelector('tbody')?.querySelectorAll('tr').length ?? 0;
const routesText = card?.querySelector('[data-autopilot-admission-routes]')?.textContent || '';
const interactiveCount = card
  ? card.querySelectorAll('button').length +
    card.querySelectorAll('form').length +
    card.querySelectorAll('input').length +
    card.querySelectorAll('select').length
  : -1;
const warnItem = card?.querySelector('[data-autopilot-diagnostic="codex_ambient_provider_ignored"]');
const errItem = card?.querySelector('[data-autopilot-diagnostic="route_blocked"]');
const infoItem = card?.querySelector('[data-autopilot-diagnostic="workspace_context_unavailable"]');
const wsDiagItem = card?.querySelector('[data-autopilot-diagnostic="whitespace_only_msg"]');
const wsDiagHasMsgDiv = wsDiagItem?.children?.some((c) => c.className === 'autopilot-diagnostic-message') ?? false;
const xssTagCount = card ? card.querySelectorAll('img').length + card.querySelectorAll('script').length : -1;

// Switch to legacy run without admission -> admission card must disappear cleanly
await root.querySelector('[data-autopilot-run-id="5555666677778888"]').dispatch('click');
await new Promise((r) => setTimeout(r, 25));
const legacyHasAdmission = root.querySelector('[data-autopilot-admission]') !== null;

console.log(JSON.stringify({{
  nullCasesAllNull,
  minimalText,
  minimalHasEvidence,
  cardFound: card !== null,
  cardText,
  materialsText,
  evidenceText,
  routeRows,
  routesText,
  interactiveCount,
  warnClass: warnItem?.className || '',
  errClass: errItem?.className || '',
  infoClass: infoItem?.className || '',
  wsDiagHasMsgDiv,
  xssTagCount,
  legacyHasAdmission,
  tones: {{
    info: ap.admissionDiagnosticTone('info'),
    warning: ap.admissionDiagnosticTone('warning'),
    error: ap.admissionDiagnosticTone('error'),
    unknown: ap.admissionDiagnosticTone('other'),
  }},
  fetchedUrls,
}}));
"""
    proc = subprocess.run(
        [NODE_BIN, "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Node admission test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    res = json.loads([line for line in proc.stdout.splitlines() if line.strip()][-1])
    assert res["nullCasesAllNull"] is True
    assert "mode: task-mcp" in res["minimalText"]
    assert "access: custom-access-mode" in res["minimalText"]
    assert "task_text: no" in res["minimalText"]
    assert "docs/task.md" in res["minimalText"]
    assert "context_files: none" in res["minimalText"]
    assert "No runnable leaf routes" in res["minimalText"]
    assert res["minimalHasEvidence"] is False

    assert res["cardFound"] is True
    assert "mode: text-only" in res["cardText"]
    assert "access: frozen-prompt" in res["cardText"]
    assert "task_text: yes" in res["cardText"]
    assert "task_file: none" in res["cardText"]
    assert "context_files: 2" in res["materialsText"]
    assert "context_files: path/a.py, path/<img src=x onerror=alert(1)>.md" in res["materialsText"]
    # Evidence files render SEPARATELY from repo-relative context_files with byte size & short sha256
    assert "joint-score.json" not in res["materialsText"]
    assert "evidence_files: 2" in res["evidenceText"]
    assert "joint-score.json (571 B, sha256=4972feddba67)" in res["evidenceText"]
    assert "<img src=x onerror=alert(9)>.txt (42 B, sha256=abcdef012345)" in res["evidenceText"]
    assert "<script>alert(1)</script>" in res["cardText"]
    assert "Pass routing.codex_config <img src=x onerror=alert(2)>" in res["cardText"]
    assert res["wsDiagHasMsgDiv"] is False

    # Routes table reflects strictly run.admission.routes (does NOT invent writable apply/patch leaf!)
    assert res["routeRows"] == 2
    assert "flow/map" in res["routesText"]
    assert "codex / gpt-6.2-sol" in res["routesText"]
    assert "antigravity-cli" in res["routesText"]
    assert "apply/patch" not in res["routesText"]

    # Strictly read-only, zero XSS elements, proper severity tones
    assert res["interactiveCount"] == 0
    assert res["xssTagCount"] == 0
    assert "tone-amber" in res["warnClass"]
    assert "tone-red" in res["errClass"]
    assert "tone-gray" in res["infoClass"]
    assert res["legacyHasAdmission"] is False
    assert res["tones"] == {"info": "gray", "warning": "amber", "error": "red", "unknown": "gray"}
    assert all(req.startswith("GET ") for req in res["fetchedUrls"])


@pytest.mark.skipif(NODE_BIN is None, reason="Node.js is required to exercise console admission and blocker rendering")
def test_console_renders_coverage_excerpts_flowmap_trust_and_advisory_blockers():
    """Verify read-only rendering of coverage, source_excerpts, flow_map_requirements, evidence_trust, and advisory blockers."""
    assert NODE_BIN is not None
    console_uri = CONSOLE_DIR.resolve().as_uri()
    script = f"""
class FakeNode {{
  constructor(tag, text = '') {{
    this.tagName = tag.toUpperCase();
    this.className = '';
    this.attrs = new Map();
    this.children = [];
    this._text = text;
    this.style = {{}};
  }}
  setAttribute(k, v) {{ this.attrs.set(k, String(v)); }}
  getAttribute(k) {{ return this.attrs.get(k) ?? null; }}
  addEventListener() {{}}
  append(...items) {{
    for (const item of items) {{
      if (item == null) continue;
      if (typeof item === 'string') this.children.push(new FakeNode('#text', item));
      else this.children.push(item);
    }}
  }}
  replaceChildren(...items) {{ this.children = []; this.append(...items); }}
  get textContent() {{
    return this.tagName === '#TEXT' ? this._text : this.children.map((c) => c.textContent).join('');
  }}
  set textContent(v) {{ this._text = String(v ?? ''); this.children = []; }}
  querySelectorAll(sel) {{
    const out = [];
    const visit = (node) => {{
      if (node.tagName === '#TEXT') return;
      if (sel.startsWith('[') && sel.endsWith(']')) {{
        const inner = sel.slice(1, -1);
        const eq = inner.indexOf('=');
        const attr = eq >= 0 ? inner.slice(0, eq) : inner;
        const val = eq >= 0 ? inner.slice(eq + 1).replace(/^"|"$/g, '') : null;
        if (node.attrs.has(attr) && (val === null || node.attrs.get(attr) === val)) out.push(node);
      }} else if (node.tagName.toLowerCase() === sel.toLowerCase()) {{
        out.push(node);
      }}
      for (const child of node.children) visit(child);
    }};
    for (const child of this.children) visit(child);
    return out;
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] ?? null; }}
}}
globalThis.Node = FakeNode;
globalThis.document = {{
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => new FakeNode('#text', text),
}};
globalThis.sessionStorage = {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }};
globalThis.localStorage = {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }};
const ap = await import("{console_uri}/autopilot.js");

const w7Run = {{
  run_id: 'w7w7w7w7w7w7',
  status: 'awaiting_acceptance',
  round: 1,
  admission: {{
    mode: 'text-only',
    context: {{
      access: 'frozen-prompt',
      task_text_provided: true,
      context_files: [],
      source_excerpts: [
        {{
          path: 'src/<img src=x onerror=alert(1)>.py',
          start_line: 10,
          end_line: 25,
          source_commit: 'abcdef0123456789abcdef0123456789abcdef01',
          file_sha256: '1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef',
        }},
      ],
    }},
    coverage: {{
      coverage_status: "review-leaves",
      recommended_preset: null,
    }},
    flow_map_requirements: [
      {{
        leaf: 'root/analysis/profile',
        short_leaf: 'analysis/profile',
        port: 'flow',
        producer: 'root/flow/map',
        compatible: false,
        reason: 'missing-original-identities',
      }},
    ],
    evidence_trust: {{
      review_stage: 'measured-adoption',
      evidence_trust_level: 'operator_attestation',
      measured_adoption_eligible: false,
      measured_adoption_status: 'unavailable_requires_trusted_readback',
    }},
    routes: [],
    diagnostics: [],
  }},
  advisory_blocker_handoffs: [
    {{
      id: 'blk001',
      producer_leaf: 'root/probe/inventory',
      attempt: 1,
      round: 1,
      blocker: 'AllReduce stalls <script>alert(9)</script>',
      suggested_direction: 'moe-overlap',
      needed_result: 'Overlap timeline trace',
      evidence_ref: 'trace.json#L8',
      authority_effect: 'none',
      source: 'current_round',
    }},
  ],
  pending_decision: {{
    decision_id: '12345678abcdef00',
    kind: 'final_acceptance',
    short_node: 'final_accept',
    phase: 'after',
    options: ['revise', 'stop'],
  }},
  acceptance_report: {{
    all_reviews_approved: true,
    measured_adoption_eligible: false,
    measured_adoption_status: 'unavailable_requires_trusted_readback',
    evidence_trust_level: 'operator_attestation',
    leaf_results: [],
  }},
}};

const admCard = ap.renderAdmissionSection(w7Run);
const blkCard = ap.renderAdvisoryBlockersSection(w7Run);
const legacyBlkNull = ap.renderAdvisoryBlockersSection({{ run_id: 'legacy' }}) === null;
const emptyBlkNull = ap.renderAdvisoryBlockersSection({{ advisory_blocker_handoffs: [] }}) === null;

console.log(JSON.stringify({{
  admText: admCard ? admCard.textContent : '',
  hasCoverage: admCard?.querySelector('[data-autopilot-admission-coverage]') !== null,
  hasExcerpts: admCard?.querySelector('[data-autopilot-admission-source-excerpts]') !== null,
  hasFlowMap: admCard?.querySelector('[data-autopilot-admission-flow-map]') !== null,
  hasTrust: admCard?.querySelector('[data-autopilot-admission-evidence-trust]') !== null,
  admInteractive: admCard ? admCard.querySelectorAll('button').length + admCard.querySelectorAll('input').length : -1,
  admXss: admCard ? admCard.querySelectorAll('img').length + admCard.querySelectorAll('script').length : -1,
  blkText: blkCard ? blkCard.textContent : '',
  blkInteractive: blkCard ? blkCard.querySelectorAll('button').length + blkCard.querySelectorAll('input').length : -1,
  blkXss: blkCard ? blkCard.querySelectorAll('img').length + blkCard.querySelectorAll('script').length : -1,
  legacyBlkNull,
  emptyBlkNull,
}}));
"""
    proc = subprocess.run(
        [NODE_BIN, "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Console rendering test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    res = json.loads([line for line in proc.stdout.splitlines() if line.strip()][-1])
    assert res["hasCoverage"] is True
    assert res["hasExcerpts"] is True
    assert res["hasFlowMap"] is True
    assert res["hasTrust"] is True
    assert "L10-L25" in res["admText"]
    assert "review-leaves" in res["admText"]
    assert "missing-original-identities" in res["admText"]
    assert "operator_attestation" in res["admText"]
    assert "unavailable_requires_trusted_readback" in res["admText"]
    assert res["admInteractive"] == 0
    assert res["admXss"] == 0
    assert "AllReduce stalls <script>alert(9)</script>" in res["blkText"]
    assert "authority_effect: none" in res["blkText"]
    assert res["blkInteractive"] == 0
    assert res["blkXss"] == 0
    assert res["legacyBlkNull"] is True
    assert res["emptyBlkNull"] is True


def test_cli_and_http_bind_the_same_present_start_overrides(autopilot_console, monkeypatch):
    client, state, _ = autopilot_console
    bound = []
    bind = engine.bind_start_options

    def capture(overrides, **defaults):
        options = bind(overrides, **defaults)
        bound.append(options)
        return options

    monkeypatch.setattr(engine, "bind_start_options", capture)
    # Capture at the domain entry after both transports have parsed their real command/payload.
    monkeypatch.setattr(engine, "start_run", lambda *args, **kwargs: {"status": "running", "run_id": "fixture"})
    monkeypatch.setattr(engine, "read_recent_run_events", lambda *args, **kwargs: [])
    command = ["--home", str(state.root), "workflow", "autopilot", "start", "--profile", "demo"]
    assert cli.main([*command, "--mode", "text-only", "--max-concurrency", "3", "--inactivity-timeout", "17",
                     "--leaf-skill", "root/review=evidence", "--human-gate", "final_accept"]) == 0
    values = {"profile": "demo", "mode": "text-only", "max_concurrency": 3, "inactivity_timeout_seconds": 17,
              "leaf_skills": {"root/review": ["evidence"]}, "human_gates": ["final_accept"]}
    assert client.post("/api/autopilot/runs", json={**values, "advance": True}).status_code == 200
    assert bound[0] == bound[1] and bound[0].auto_advance
    assert client.post("/api/autopilot/runs", json={**values, "auto_accept": False}).status_code == 200
    assert bound[-1].auto_accept is False and bound[-1].auto_advance is False
    assert bound[0].auto_accept is None
    assert cli.main([*command, "--no-advance"]) == 0 and not bound[-1].auto_advance
    assert client.post("/api/autopilot/runs", json={**values, "evidence_files": ["local"]}).status_code == 422


@pytest.mark.parametrize("extra, expected", [(0, [3, 4, 5]), (1, [4, 5])])
def test_detail_tail_keeps_only_whole_events_within_byte_budget(autopilot_console, extra, expected):
    client, state, _repo = autopilot_console
    run = engine.start_run(state, raw_config={"project": "demo", "workflow": "evidence-report", "goal": "Read progress"},
                           options=engine.StartOptions(auto_advance=False))
    run_id = run["run_id"]
    with state.transaction() as db:
        for seq, size in ((3, 200_000 + extra), (4, 200_000), (5, 124_288)):
            event = {"run_id": run_id, "seq": seq, "timestamp": "now", "event": "progress", "details": {"text": ""}}
            event["details"]["text"] = "x" * (size - len(canonical_json_bytes(event)))
            db.execute("INSERT INTO autopilot_events VALUES (?,?,?,?,?)",
                       (run_id, seq, "progress", "now", canonical_json_bytes(event).decode()))
    detail = client.get(f"/api/autopilot/runs/{run_id}", params={"event_limit": 5})
    assert detail.status_code == 200
    assert [ev["seq"] for ev in detail.json()["events"]] == expected
    assert [ev["seq"] for ev in engine.read_run_events(state, run_id, after_seq=2)["events"]] == [3, 4, 5]
