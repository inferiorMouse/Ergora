"""Tests for Autopilot Web Console HTTP routes, security boundaries, and frontend module."""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fixtures import autopilot_support as persistence
from fixtures.autopilot_support import install_training_dag
from fixtures.console import CONSOLE_DIR, run_console

from ergora.autopilot import handoff, supervisor
from ergora.autopilot.exports import _handoff_receipts
from ergora.autopilot.state import _store

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient

from ergora.agents.attempts import invocation
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import profiles
from ergora.autopilot.state import _events
from ergora.configuration import projects
from ergora.interfaces import cli
from ergora.interfaces.http.web import create_app
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import State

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
    import ergora.agents.mcp.scope as mcp_scope

    client, _, _ = autopilot_console
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    cfg = {"project": "demo", "workflow": "evidence-report", "goal": "Inspect",
           "routing": {"node_overrides": {"root/author": {
               "backend": "codex", "model": "gpt-6.3-astra", "effort": "xhigh"}}}}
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
    command = ["--home", str(state.root), "run", "status", run_id]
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
        projection = observed.pop("projection")
        assert projection["pending_gate"]["overdue"] is True
        assert projection["fence"]["checkpoint_overdue"] is True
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


def test_autopilot_sessions_inspection_checkpoint_release_id_and_retired_chat(autopilot_console):
    client, state, _repo = autopilot_console

    client.post(
        "/api/autopilot/profiles",
        json={
            "name": "sup-prof",
            "config": {"project": "demo", "workflow": "test-training-dag", "human_gates": ["flow/map"]},
        },
    )
    started = client.post(
        "/api/autopilot/runs",
        json={"profile": "sup-prof", "goal": "Session bound run", "advance": True},
    )
    assert started.status_code == 200, started.text
    paused_run = started.json()
    run_id = paused_run["run_id"]
    decision_id = paused_run["pending_decision"]["decision_id"]
    assert paused_run["status"] == "awaiting_decision"
    assert isinstance(paused_run.get("projection"), dict)
    assert "approve" in paused_run["projection"]["permitted_actions"]

    # Retired /api/autopilot/chat endpoint returns 404
    assert client.post("/api/autopilot/chat", json={"message": "status", "project": "demo"}).status_code == 404

    # HTTP checkpoint edit releasing a paused node requires matching decision_id; future-only edit does not
    future_cp = client.post(
        f"/api/autopilot/runs/{run_id}/checkpoint",
        json={"node": "kernel/assess", "mode": "human", "when": "before"},
    )
    assert future_cp.status_code == 200, future_cp.text

    missing_id_cp = client.post(
        f"/api/autopilot/runs/{run_id}/checkpoint",
        json={"node": "flow/map", "mode": "auto"},
    )
    assert missing_id_cp.status_code == 409 and decision_id in missing_id_cp.json()["error"]

    stale_id_cp = client.post(
        f"/api/autopilot/runs/{run_id}/checkpoint",
        json={"node": "flow/map", "mode": "auto", "decision_id": "stale00000000000"},
    )
    assert stale_id_cp.status_code == 409 and decision_id in stale_id_cp.json()["error"]

    released_cp = client.post(
        f"/api/autopilot/runs/{run_id}/checkpoint",
        json={"node": "flow/map", "mode": "auto", "decision_id": decision_id},
    )
    assert released_cp.status_code == 200, released_cp.text
    assert released_cp.json()["status"] == "running"

    # Persistent sessions remain inspectable read-only over HTTP
    sess = supervisor.open_session(
        state,
        supervisor.OpenSessionOptions(session_id="sup-http-1", profile_name="sup-prof", run_id=run_id),
    )
    session_id = sess["session_id"]
    sessions_list = client.get("/api/autopilot/sessions", params={"project": "demo"}).json()["sessions"]
    assert [item["session_id"] for item in sessions_list] == [session_id]

    detail = client.get(f"/api/autopilot/sessions/{session_id}")
    assert detail.status_code == 200
    sess_doc = detail.json()
    assert sess_doc["active_run_id"] == run_id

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
    prefix = ["--home", str(state.root), "run"]
    assert cli.main([*prefix, "status", run_id, "--compact", "--events"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["events"]
    assert status["handoff_summary"]["handoffs"][0]["handoff_id"] == record["handoff_id"]
    assert cli.main([*prefix, "status", run_id, "--format", "human"]) == 0
    assert "1 exported, 0 evidence packets" in capsys.readouterr().out

    sess = supervisor.open_session(state, supervisor.OpenSessionOptions(session_id="sup-ho", run_id=run_id))
    projected = supervisor.project_bound_run(state, sess["session_id"])
    assert projected is not None and projected["handoff_summary"] == status["handoff_summary"]


def test_autopilot_events_hardening_and_expired_decision_conflicts(autopilot_console, tmp_path: Path):
    client, state, _repo = autopilot_console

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


_AUTOPILOT = """
const { app } = await import('./state.js');
const ap = await import('./autopilot.js');
"""


@pytest.mark.parametrize(("status", "tone"), [("completed", "green"), ("awaiting_decision", "amber")])
def test_autopilot_status_tone(status, tone):
    run_console(_AUTOPILOT, f"assert.equal(ap.autopilotStatusTone({json.dumps(status)}), {json.dumps(tone)});")


def test_autopilot_checkpoint_deduplication_preserves_order():
    run_console(_AUTOPILOT, """
    assert.deepEqual(ap.parseGateList('kernel/assess, final_accept, kernel/assess'), ['kernel/assess', 'final_accept']);
    """)


_DASHBOARD = """
function makeRun(run_id, goal, secondLeaf) {
  const leaves = [
    { path: 'root/flow/map', short_path: 'flow/map', role: 'inspector', readonly_safe: true },
    secondLeaf,
  ];
  const node_states = Object.fromEntries(leaves.map(leaf => [
    leaf.path, { status: 'pending', attempts: 0, summary: null, verdict: null },
  ]));
  return {
    run_id, project: 'demo', status: 'running', round: 1,
    workflow: { id: 'training-opt', version: '1.0.0', preset: 'test-training-dag' },
    config: {
      default_gate: 'auto', auto_accept: false,
      budget: { wall_seconds: 600, leaf_timeout_seconds: 120, max_rounds: 3 },
    },
    initial_context: { goal }, checkpoints: {}, leaves, node_states,
    pending_decision: null, acceptance_report: null, execution_elapsed_seconds: 0, events: [],
  };
}

const main = new FakeNode('main');
body.append(main);
const get = name => main.querySelector('[data-autopilot-' + name + ']');
const click = name => get(name).dispatch('click');
const apiRoot = '/api/autopilot/';
const requestLog = path => requests.filter(req => req.url === apiRoot + path);
const pending = new Map();
const failures = new Map();

function delay(path) {
  pending.set(path, null);
  return () => {
    const resolve = pending.get(path);
    assert.equal(typeof resolve, 'function', 'No in-flight request for ' + path);
    pending.delete(path);
    resolve();
  };
}

async function mount({ runs, sessions = [], profiles = [], mutate }) {
  serve(async request => {
    const { method, url } = request;
    if (!url.startsWith(apiRoot)) throw new Error('Unexpected endpoint ' + url);
    const path = url.slice(apiRoot.length);
    if (pending.has(path)) await new Promise(resolve => pending.set(path, resolve));
    if (failures.has(path)) return failure(500, failures.get(path));
    if (method !== 'GET') return mutate?.(method, path, request.body);
    if (path === 'profiles') return ok({ schema_version: 1, profiles });
    if (path === 'runs' || path.startsWith('runs?')) {
      return ok({
        schema_version: 1,
        runs: runs.map(run => ({
          run_id: run.run_id, project: run.project, workflow: run.workflow.preset,
          status: run.status, round: run.round, pending_node: run.pending_decision?.short_node ?? null,
          review_outcome: run.review_outcome, all_reviews_approved: run.all_reviews_approved,
        })),
      });
    }
    if (path === 'sessions') {
      return ok({ schema_version: 1, sessions: sessions.map(({ transcript, ...summary }) => summary) });
    }
    const detail = runs.find(run => path === 'runs/' + run.run_id)
      ?? sessions.find(session => path === 'sessions/' + session.session_id);
    if (detail) return ok(detail);
  });
  app.project = 'demo';
  app.bootstrap = { state_directory: 'home', projects: [{ id: 'demo' }] };
  function refresh() {
    const view = mutate ? ap.autopilotView({ refresh }) : ap.autopilotView();
    main.replaceChildren(...view);
  }
  refresh();
  await settle();
}
"""


_CHECKPOINT_RUN = """
const current = makeRun('abcdef0123456789', 'Inspect <script>alert(1)</script>', {
  path: 'root/kernel/assess', short_path: 'kernel/assess', role: 'reviewer', readonly_safe: true,
});
current.profile_name = 'opt';
current.status = 'awaiting_decision';
current.config.budget.checkpoint_ttl_seconds = 60;
current.checkpoints = {
  'root/flow/map': { mode: 'human', when: 'before' },
  final_accept: { mode: 'human', when: 'after' },
};
current.node_states['root/flow/map'].summary = '<img src=x onerror=alert(1)>';
current.pending_decision = {
  decision_id: 'dec123456789abcd', kind: 'node_checkpoint', node: 'root/flow/map', short_node: 'flow/map',
  phase: 'before', round: 1, role: 'inspector', summary: 'Gate summary <img src=x onerror=alert(2)>',
  options: ['approve', 'revise', 'abort'],
};
current.execution_elapsed_seconds = 4.5;
current.events = [{ timestamp: '2026-01-01T00:00:00Z', event: 'checkpoint_paused', details: { node: 'root/flow/map' } }];
current.projection = {
  run_id: 'abcdef0123456789',
  phase: 'awaiting_checkpoint_before',
  permitted_actions: ['approve', 'revise', 'abort', 'inspect', 'stop'],
  input_required_actions: {},
  fence: { stop_requested: false },
};
const second = {
  ...structuredClone(current), run_id: 'fedcba9876543210', status: 'running', pending_decision: null,
  initial_context: { goal: 'Second concurrent run' },
  projection: {
    run_id: 'fedcba9876543210',
    phase: 'running',
    permitted_actions: ['advance', 'inspect', 'stop'],
    input_required_actions: {},
    fence: { stop_requested: false },
  },
};
const session = {
  session_id: 'sup-demo1', project: 'demo', profile_name: 'opt', active_run_id: 'abcdef0123456789',
  transcript: [
    { timestamp: '2026-01-01T00:00:01Z', role: 'supervisor', intent: 'status', text: 'Reply <script>bad()</script>' },
  ],
};
const otherSession = {
  session_id: 'sup-demo2', project: 'demo', profile_name: null, active_run_id: null,
  transcript: [
    { timestamp: '2026-01-01T00:00:02Z', role: 'supervisor', intent: 'help', text: 'Second session transcript' },
  ],
};
const profiles = [{
  name: 'opt', project: 'demo', workflow: 'test-training-dag', mode: 'text-only',
  default_gate: 'auto', human_checkpoints: ['flow/map'],
}];

const decide = 'runs/abcdef0123456789/decide';
const checkpoint = 'runs/abcdef0123456789/checkpoint';
let conflict = true;
function mutate(method, path, payload) {
  if (method === 'DELETE' && path === 'profiles/opt') {
    profiles.length = 0;
    return ok({ deleted: true, name: 'opt' });
  }
  if (method !== 'POST') return;
  if (path === decide) {
    if (conflict) {
      conflict = false;
      return failure(409, 'Transient 409 conflict');
    }
    current.status = 'running';
    current.pending_decision = null;
    return ok(current);
  }
  if (path === checkpoint) {
    current.checkpoints['root/kernel/assess'] = { mode: payload.mode, when: payload.when || 'before' };
    return ok(current);
  }
  if (path === 'chat') {
    const reply = 'OK <img src=x onerror=alert(3)>';
    session.transcript.push({ role: 'user', text: payload.message }, { role: 'supervisor', intent: 'status', text: reply });
    return ok({
      session_id: payload.session_id || 'sup-demo1', intent: 'status', reply, run_id: 'abcdef0123456789',
      profile_name: 'opt', suggested_actions: ['status'], transcript: session.transcript,
    });
  }
}
await mount({ runs: [current, second], sessions: [session, otherSession], profiles, mutate });
await get('root').querySelector('[data-launch-mode="inline"]').dispatch('click');
"""


def _run_checkpoint_console(*scripts: str):
    return run_console(_AUTOPILOT, _DASHBOARD, _CHECKPOINT_RUN, *scripts)


def test_autopilot_inline_starter_selects_optimization_loop():
    starter = _run_checkpoint_console("console.log(JSON.stringify(get('config-text').value));")
    assert profiles.parse_config_bytes(json.loads(starter).encode(), ".yaml")["workflow"] == "training-optimization-loop"


def test_autopilot_decision_card_and_transcript_render_untrusted_text():
    _run_checkpoint_console("""
    const root = get('root');
    assert.ok(get('decision-card'));
    assert.equal(root.querySelectorAll('img,script').length, 0);
    assert.ok(root.textContent.includes('<img src=x onerror=alert(2)>'));
    assert.ok(root.textContent.includes('<script>bad()</script>'));
    """)


_DECISION_ACTIONS = """
async function submitNote() {
  await edit(get('decision-note'), 'Looks good', 'input');
  await click('decide="approve"');
  // Watch for an automatic second submission after the conflict.
  await new Promise(resolve => setTimeout(resolve, 20));
}
async function retryApproval() {
  await submitNote();
  await click('decide="approve"');
}
async function toggleCheckpoint() {
  await retryApproval();
  await click('leaf-toggle="kernel/assess"');
}
async function deleteLastProfile() {
  await toggleCheckpoint();
  await click('delete-profile="opt"');
  await get('root').querySelector('[data-launch-mode="profile"]').dispatch('click');
}
"""


def test_autopilot_decision_conflict_preserves_note_for_explicit_retry():
    _run_checkpoint_console(_DECISION_ACTIONS, """
    await submitNote();
    assert.equal(requestLog(decide).length, 1);
    assert.equal(get('decision-note').value, 'Looks good');
    assert.ok(get('error').textContent.includes('Transient 409 conflict'));
    await click('decide="approve"');
    assert.equal(requestLog(decide).length, 2);
    const retry = requestLog(decide).at(-1);
    assert.equal(retry.headers['X-Ergora-Request'], '1');
    assert.deepEqual(retry.body, {
      action: 'approve', decision_id: 'dec123456789abcd', note: 'Looks good', advance: false,
    });
    assert.equal(get('decision-card'), null);
    """)


def test_autopilot_toggles_checkpoint_on_running_leaf_after_approval():
    _run_checkpoint_console(_DECISION_ACTIONS, """
    await toggleCheckpoint();
    const request = requestLog(checkpoint)[0];
    assert.equal(request.headers['X-Ergora-Request'], '1');
    assert.equal(request.body.node, 'kernel/assess');
    assert.equal(request.body.mode, 'human');
    """)


def test_autopilot_bodyless_delete_clears_last_launch_profile():
    _run_checkpoint_console(_DECISION_ACTIONS, """
    await deleteLastProfile();
    const request = requestLog('profiles/opt')[0];
    assert.equal(request.method, 'DELETE');
    assert.equal(request.headers['X-Ergora-Request'], '1');
    assert.equal(request.body, null);
    assert.equal(get('launch-profile').value, '');
    """)


_SESSION_ACTIONS = """
const selectSecondRun = () => click('run-id="fedcba9876543210"');
const selectSecondSession = () => edit(get('session-select'), 'sup-demo2');
async function raceSelections() {
  const releaseRun = delay('runs/fedcba9876543210');
  const releaseSession = delay('sessions/sup-demo2');
  const selections = [selectSecondRun(), selectSecondSession()];
  await settle();
  releaseSession();
  releaseRun();
  await Promise.all(selections);
  await settle();
}
"""


def _run_session_console(script: str):
    _run_checkpoint_console(_DECISION_ACTIONS, _SESSION_ACTIONS, script)


def test_autopilot_web_retires_chat_and_threads_checkpoint_decision_id():
    _run_session_console("""
    // Chat form is retired; read-only session inspection remains
    assert.equal(get('chat-form'), null);
    assert.equal(get('chat-input'), null);
    assert.ok(get('session-select'));

    // Toggling the paused node threads displayed decision_id without refetching
    await click('leaf-toggle="flow/map"');
    const cpReq = requestLog(checkpoint)[0];
    assert.equal(cpReq.body.node, 'flow/map');
    assert.equal(cpReq.body.mode, 'auto');
    assert.equal(cpReq.body.decision_id, 'dec123456789abcd');
    """)


def test_autopilot_web_disables_decision_buttons_when_options_missing_and_respects_advance_projection():
    run_console(_AUTOPILOT, _DASHBOARD, """
    const secondLeaf = {
      path: 'root/kernel/assess', short_path: 'kernel/assess', role: 'reviewer', readonly_safe: true,
    };
    const noOpts = makeRun('aaaa1111bbbb2222', 'Missing options', secondLeaf);
    noOpts.status = 'awaiting_decision';
    noOpts.pending_decision = {
      decision_id: 'dec0000111122223', kind: 'node_checkpoint',
      node: 'root/flow/map', short_node: 'flow/map', phase: 'before', round: 1,
      summary: 'No options provided',
    };
    noOpts.projection = {
      run_id: 'aaaa1111bbbb2222',
      phase: 'awaiting_checkpoint_before',
      permitted_actions: ['approve', 'revise', 'abort', 'inspect', 'stop'],
      input_required_actions: {},
      fence: { stop_requested: false },
    };
    const waitingExternal = makeRun('cccc3333dddd4444', 'Agent wait', secondLeaf);
    waitingExternal.status = 'waiting_external';
    waitingExternal.projection = {
      run_id: 'cccc3333dddd4444',
      phase: 'waiting_external',
      permitted_actions: ['inspect', 'stop'],
      input_required_actions: {},
      fence: { stop_requested: false },
    };
    const missingProj = makeRun('eeee5555ffff6666', 'Null projection', secondLeaf);
    missingProj.status = 'awaiting_decision';
    missingProj.pending_decision = {
      decision_id: 'dec9999888877776', kind: 'node_checkpoint',
      node: 'root/flow/map', short_node: 'flow/map', phase: 'before', round: 1,
      options: ['approve', 'revise', 'abort'],
      summary: 'Projection missing',
    };
    missingProj.projection = null;
    const missingProjId = makeRun('6666555544443333', 'Missing projection run_id', secondLeaf);
    missingProjId.status = 'running';
    missingProjId.projection = {
      phase: 'running',
      permitted_actions: ['advance', 'inspect', 'stop'],
      input_required_actions: {},
      fence: { stop_requested: false },
    };
    const stopActive = makeRun('7777888899990000', 'Stop active', secondLeaf);
    stopActive.status = 'awaiting_decision';
    stopActive.stop_request = { reason: 'operator stop' };
    stopActive.projection = {
      run_id: '7777888899990000',
      phase: 'stopping',
      permitted_actions: ['inspect', 'stop'],
      input_required_actions: {},
      fence: { stop_requested: true },
    };
    const sessionForA = {
      session_id: 'sup-a', project: 'demo', profile_name: 'opt',
      active_run_id: 'aaaa1111bbbb2222', transcript: [],
    };
    const sessionForMissingId = {
      session_id: 'sup-missing-id', project: 'demo', profile_name: 'opt',
      active_run_id: '6666555544443333', transcript: [],
    };
    await mount({
      runs: [noOpts, waitingExternal, missingProj, missingProjId, stopActive],
      sessions: [sessionForA, sessionForMissingId],
      profiles: [],
    });
    // Missing options disables all decision buttons even with valid projection
    assert.equal(get('decide="approve"').disabled, true);
    assert.equal(get('decide="revise"').disabled, true);
    assert.equal(get('decide="abort"').disabled, true);
    // Switch to waitingExternal: advance disabled, AND session panel for sup-a must NOT show waitingExternal's phase/permissions
    await click('run-id="cccc3333dddd4444"');
    assert.equal(get('advance-run').disabled, true);
    const sessionPanelText = main.textContent;
    assert.ok(!sessionPanelText.includes('Phase: waiting_external'));
    // Null projection fails closed on decisions and advance while preserving independent STOP
    await click('run-id="eeee5555ffff6666"');
    assert.equal(get('decide="approve"').disabled, true);
    assert.equal(get('decide="revise"').disabled, true);
    assert.equal(get('decide="abort"').disabled, true);
    assert.equal(get('advance-run').disabled, true);
    assert.equal(get('stop-run').disabled, false);
    assert.ok(get('projection-warning'));
    // Unidentified projection (missing projection.run_id) must fail closed on Advance and hide session badges
    await click('run-id="6666555544443333"');
    await edit(get('session-select'), 'sup-missing-id');
    assert.equal(get('advance-run').disabled, true);
    assert.equal(get('stop-run').disabled, false);
    assert.ok(get('projection-warning'));
    assert.ok(!main.textContent.includes('Phase: running'));
    // STOP requested hides checkpoint edit controls
    await click('run-id="7777888899990000"');
    assert.equal(get('cp-apply'), null);
    """)


def test_autopilot_sync_remount_completes_loading():
    _run_session_console("""
    const original = get('root');
    await click('sync');
    assert.equal(original.isConnected, false);
    assert.equal(get('loading'), null);
    assert.ok(get('run-detail'));
    """)


def test_concurrent_run_and_session_selection_keeps_both_responses():
    _run_session_console("""
    await raceSelections();
    assert.equal(get('run-detail').getAttribute('data-autopilot-run-detail'), 'fedcba9876543210');
    assert.ok(get('transcript').textContent.includes('Second session transcript'));
    """)


def test_failed_selections_clear_previously_loaded_run_and_session():
    _run_session_console("""
    await raceSelections();
    assert.equal(get('run-detail').getAttribute('data-autopilot-run-detail'), 'fedcba9876543210');
    assert.ok(get('transcript').textContent.includes('Second session transcript'));

    failures.set('runs/fedcba9876543210', 'Simulated run fetch failure');
    failures.set('sessions/sup-demo2', 'Simulated session fetch failure');
    await selectSecondRun();
    assert.ok(get('error').textContent.includes('Simulated run fetch failure'));
    assert.equal(get('run-detail'), null);
    await selectSecondSession();
    assert.ok(get('error').textContent.includes('Simulated session fetch failure'));
    assert.ok(!get('transcript').textContent.includes('Second session transcript'));
    """)


@pytest.mark.parametrize("run", [
    pytest.param(None, id="null"),
    pytest.param(..., id="undefined"),
    pytest.param({}, id="absent"),
    pytest.param({"admission": None}, id="null-admission"),
    pytest.param({"admission": "bad"}, id="string"),
    pytest.param({"admission": []}, id="array"),
    pytest.param({"admission": {}}, id="empty"),
    pytest.param({"admission": {"context": {}}}, id="empty-context"),
    pytest.param({"admission": {"mode": "   ", "context": {"access": "  ", "evidence_files": []}}}, id="blank"),
])
def test_autopilot_omits_missing_or_malformed_admission(run):
    payload = "undefined" if run is ... else json.dumps(run)
    run_console(_AUTOPILOT, f"assert.equal(ap.renderAdmissionSection({payload}), null);")


def test_autopilot_minimal_admission_shows_task_file_and_custom_access_without_evidence():
    run_console(_AUTOPILOT, """
    const card = ap.renderAdmissionSection({
      admission: {
        mode: 'task-mcp',
        context: { access: 'custom-access-mode', task_text_provided: false, task_file: 'docs/task.md', context_files: [] },
        routes: [], diagnostics: [],
      },
    });
    for (const text of [
      'mode: task-mcp', 'access: custom-access-mode', 'task_text: no', 'docs/task.md',
      'context_files: none', 'No runnable leaf routes',
    ]) assert.ok(card.textContent.includes(text), text);
    assert.equal(card.querySelector('[data-autopilot-admission-evidence]'), null);
    """)


_ADMISSION_RUN = r"""
const run = makeRun('1111222233334444', 'Admission test', {
  path: 'root/apply/patch', short_path: 'apply/patch', role: 'editor', readonly_safe: false,
});
run.admission = {
  mode: 'text-only',
  context: {
    access: 'frozen-prompt', task_text_provided: true, task_file: null,
    context_files: ['  path/a.py  ', 'path/<img src=x onerror=alert(1)>.md'],
    evidence_files: [
      {
        name: '  joint-score.json  ', size: 571,
        sha256: '4972feddba6743f6aa02021e859e051b280a1b580c9681c58ad1946fb6951f4a',
      },
      {
        name: '<img src=x onerror=alert(9)>.txt', size: 42,
        sha256: 'abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789',
      },
    ],
  },
  routes: [
    { path: 'flow/map', tool: 'codex', source: 'workflow-default', mode: 'text-only', model: 'gpt-6.2-sol', unknown_extra: 1 },
    { path: 'analysis/design', tool: 'antigravity-cli', source: 'project-binding', mode: 'text-only' },
  ],
  diagnostics: [
    {
      code: 'workspace_context_unavailable', severity: 'info',
      message: '  Workspace files are unavailable <script>alert(1)</script>  ',
    },
    { code: 'whitespace_only_msg', severity: 'info', message: '   \t\n  ' },
    {
      code: 'codex_ambient_provider_ignored', severity: 'warning', message: 'Ambient provider detected',
      remediation: 'Pass routing.codex_config <img src=x onerror=alert(2)>',
    },
    { code: 'route_blocked', severity: 'error', message: 'Hard error diagnostic' },
  ],
};
const withoutAdmission = { ...structuredClone(run), run_id: '5555666677778888' };
delete withoutAdmission.admission;
await mount({ runs: [run, withoutAdmission] });
const card = get('admission');
"""


def test_autopilot_admission_keeps_evidence_size_and_digest_separate_from_context_paths():
    run_console(_AUTOPILOT, _DASHBOARD, _ADMISSION_RUN, """
    for (const text of ['mode: text-only', 'access: frozen-prompt', 'task_text: yes', 'task_file: none']) {
      assert.ok(card.textContent.includes(text), text);
    }
    const materials = card.querySelector('[data-autopilot-admission-materials]').textContent;
    assert.ok(materials.includes('context_files: 2'));
    assert.ok(materials.includes('context_files: path/a.py, path/<img src=x onerror=alert(1)>.md'));
    assert.ok(!materials.includes('joint-score.json'));
    const evidence = card.querySelector('[data-autopilot-admission-evidence]').textContent;
    assert.ok(evidence.includes('evidence_files: 2'));
    assert.ok(evidence.includes('joint-score.json (571 B, sha256=4972feddba67)'));
    assert.ok(evidence.includes('<img src=x onerror=alert(9)>.txt (42 B, sha256=abcdef012345)'));
    """)


def test_autopilot_admission_routes_exclude_unadmitted_writable_leaf():
    run_console(_AUTOPILOT, _DASHBOARD, _ADMISSION_RUN, """
    const routes = card.querySelector('[data-autopilot-admission-routes]');
    assert.equal(routes.querySelector('tbody').querySelectorAll('tr').length, 2);
    assert.ok(routes.textContent.includes('flow/map'));
    assert.ok(routes.textContent.includes('codex / gpt-6.2-sol'));
    assert.ok(routes.textContent.includes('antigravity-cli'));
    assert.ok(!routes.textContent.includes('apply/patch'));
    """)


@pytest.mark.parametrize(("severity", "tone"), [
    ("info", "gray"), ("warning", "amber"), ("error", "red"), ("other", "gray"),
])
def test_autopilot_admission_diagnostic_tone(severity, tone):
    run_console(_AUTOPILOT, f"assert.equal(ap.admissionDiagnosticTone({json.dumps(severity)}), {json.dumps(tone)});")


def test_autopilot_admission_diagnostics_render_severity_and_literal_nonblank_text():
    run_console(_AUTOPILOT, _DASHBOARD, _ADMISSION_RUN, """
    const diagnostic = code => card.querySelector('[data-autopilot-diagnostic="' + code + '"]');
    assert.ok(diagnostic('codex_ambient_provider_ignored').classList.contains('tone-amber'));
    assert.ok(diagnostic('route_blocked').classList.contains('tone-red'));
    assert.ok(diagnostic('workspace_context_unavailable').classList.contains('tone-gray'));
    assert.equal(diagnostic('whitespace_only_msg').querySelector('.autopilot-diagnostic-message'), null);
    assert.ok(card.textContent.includes('<script>alert(1)</script>'));
    assert.ok(card.textContent.includes('Pass routing.codex_config <img src=x onerror=alert(2)>'));
    """)


def test_autopilot_admission_stays_read_only_then_disappears_on_run_switch():
    run_console(_AUTOPILOT, _DASHBOARD, _ADMISSION_RUN, """
    assert.ok(card);
    assert.equal(card.querySelectorAll('button,form,input,select,img,script').length, 0);
    await click('run-id="5555666677778888"');
    assert.equal(get('run-detail').getAttribute('data-autopilot-run-detail'), '5555666677778888');
    assert.equal(get('admission'), null);
    assert.ok(requests.every(request => request.method === 'GET'));
    """)


_REVIEW_RUN = """
const run = {
  run_id: '9999000011112222',
  status: 'awaiting_acceptance',
  round: 1,
  admission: {
    mode: 'text-only',
    context: {
      access: 'frozen-prompt',
      task_text_provided: true,
      context_files: [],
      source_excerpts: [
        {
          path: 'src/<img src=x onerror=alert(1)>.py',
          start_line: 10,
          end_line: 25,
          source_commit: 'abcdef0123456789abcdef0123456789abcdef01',
          file_sha256: '1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef',
        },
      ],
    },
    coverage: {
      coverage_status: "review-leaves",
      recommended_preset: null,
    },
    flow_map_requirements: [
      {
        leaf: 'root/analysis/profile',
        short_leaf: 'analysis/profile',
        port: 'flow',
        producer: 'root/flow/map',
        compatible: false,
        reason: 'missing-original-identities',
      },
    ],
    evidence_trust: {
      review_stage: 'measured-adoption',
      evidence_trust_level: 'operator_attestation',
      measured_adoption_eligible: false,
      measured_adoption_status: 'unavailable_requires_trusted_readback',
    },
    routes: [],
    diagnostics: [],
  },
  advisory_blocker_handoffs: [
    {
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
    },
  ],
  pending_decision: {
    decision_id: '12345678abcdef00',
    kind: 'final_acceptance',
    short_node: 'final_accept',
    phase: 'after',
    options: ['revise', 'stop'],
  },
  acceptance_report: {
    all_reviews_approved: true,
    measured_adoption_eligible: false,
    measured_adoption_status: 'unavailable_requires_trusted_readback',
    evidence_trust_level: 'operator_attestation',
    leaf_results: [],
  },
};
"""


def test_console_admission_displays_coverage_excerpts_flow_map_and_evidence_trust():
    run_console(_AUTOPILOT, _REVIEW_RUN, """
    const card = ap.renderAdmissionSection(run);
    const section = name => card.querySelector('[data-autopilot-admission-' + name + ']').textContent;
    assert.ok(section('coverage').includes('review-leaves'));
    assert.ok(section('source-excerpts').includes('L10-L25'));
    assert.ok(section('flow-map').includes('missing-original-identities'));
    assert.ok(section('evidence-trust').includes('operator_attestation'));
    assert.ok(section('evidence-trust').includes('unavailable_requires_trusted_readback'));
    assert.equal(card.querySelectorAll('button,input,img,script').length, 0);
    """)


def test_console_displays_advisory_blocker_as_read_only_literal_text_without_authority():
    run_console(_AUTOPILOT, _REVIEW_RUN, """
    const card = ap.renderAdvisoryBlockersSection(run);
    assert.ok(card.textContent.includes('AllReduce stalls <script>alert(9)</script>'));
    assert.ok(card.textContent.includes('authority_effect: none'));
    assert.equal(card.querySelectorAll('button,input,img,script').length, 0);
    assert.equal(ap.renderAdvisoryBlockersSection({ run_id: 'legacy' }), null);
    assert.equal(ap.renderAdvisoryBlockersSection({ advisory_blocker_handoffs: [] }), null);
    """)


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
    command = ["--home", str(state.root), "run", "start", "--profile", "demo"]
    assert cli.main([*command, "--mode", "text-only", "--max-concurrency", "3", "--inactivity-timeout", "17",
                     "--leaf-skill", "root/review=evidence", "--human-gate", "final_accept"]) == 0
    values = {"profile": "demo", "mode": "text-only", "max_concurrency": 3, "inactivity_timeout_seconds": 17,
              "leaf_skills": {"root/review": ["evidence"]}, "human_gates": ["final_accept"]}
    assert client.post("/api/autopilot/runs", json={**values, "advance": True}).status_code == 200
    # Only the terminal streams pre-dispatch advice to stderr.
    assert callable(bound[0].on_event) and bound[1].on_event is None
    assert replace(bound[0], on_event=None) == bound[1] and bound[0].auto_advance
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


def test_http_run_rotation_and_project_skill_overrides(autopilot_console):
    client, _, _ = autopilot_console
    config = {"project": "demo", "workflow": "engineering-review", "goal": "Review", "mode": "text-only"}
    response = client.post("/api/autopilot/runs", json={
        "config": config, "project_skills": False, "swap_review_models": True, "advance": False,
    })
    assert response.status_code == 200, response.text
    run = response.json()
    assert run["config"]["project_skills"] is False and run["config"]["routing"]["swap_review_models"] is True
    assert {"review_rotation_active", "project_skills_disabled"} <= {d["code"] for d in run["admission"]["diagnostics"]}


def test_console_completed_manual_acceptance_has_two_independent_amber_indicators():
    run_console(_AUTOPILOT, _DASHBOARD, """
    const run = makeRun('aaaabbbbccccdddd', 'Review', {
      path: 'root/correctness', short_path: 'correctness', role: 'reviewer', readonly_safe: true,
    });
    run.status = 'completed';
    run.review_outcome = 'completed_unapproved';
    run.all_reviews_approved = false;
    run.acceptance_source = 'human_final_accept';
    run.acceptance_report = {
      round: 1, all_reviews_approved: false,
      review_verdicts: [{node: 'correctness', verdict: 'request-changes'}],
    };
    const clean = {...run, run_id: '0000111122223333', review_outcome: 'all_approved', all_reviews_approved: true};
    await mount({ runs: [run, clean] });
    const detail = get('run-detail');
    const header = detail.querySelector('.autopilot-card-head');
    assert.ok(header.textContent.includes('completed'));
    assert.ok(header.querySelector('.badge.amber').textContent.includes('reviews NOT approved (manual acceptance)'));
    assert.ok(detail.textContent.includes('correctness=request-changes'));
    assert.deepEqual(get('run-list').querySelectorAll('.badge.amber').map(item => item.textContent), ['UNAPPROVED']);
    assert.ok(get('run-list').querySelectorAll('.badge.green').some(item => item.textContent === 'APPROVED'));
    assert.equal(get('decision-card'), null);
    """)


def test_console_marks_missing_required_approval_on_the_decision_card():
    run_console(_AUTOPILOT, _DASHBOARD, """
    const run = makeRun('aaaabbbbccccdddd', 'Review', {
      path: 'root/reviewer', short_path: 'reviewer', role: 'reviewer', readonly_safe: true,
    });
    run.status = 'awaiting_acceptance';
    run.review_outcome = null;
    run.all_reviews_approved = false;
    run.pending_decision = {
      kind: 'final_acceptance', short_node: 'final_accept', phase: 'after', all_reviews_approved: false,
      decision_id: '12345678abcdef00', options: ['approve', 'abort'],
    };
    run.acceptance_report = {
      round: 1, all_reviews_approved: false,
      review_verdicts: [{node: 'reviewer', review_requirement: 'required', verdict: 'unknown'}],
    };
    await mount({ runs: [run] });
    const summary = get('decision-card').querySelector('.autopilot-acceptance-summary');
    assert.ok(summary.querySelector('.badge.amber'));
    assert.equal(summary.querySelector('.badge.green'), null);
    """)


def test_console_offers_review_retry_only_for_the_displayed_decision():
    run_console(_AUTOPILOT, _DASHBOARD, """
    const run = makeRun('aaaabbbbccccdddd', 'Review', {
      path: 'root/correctness', short_path: 'correctness', role: 'reviewer', readonly_safe: true,
    });
    run.status = 'awaiting_acceptance';
    run.review_outcome = 'contract_gap';
    run.pending_decision = {
      kind: 'final_acceptance', short_node: 'final_accept', phase: 'after',
      decision_id: '12345678abcdef00', options: ['retry', 'abort'],
    };
    run.projection = {
      run_id: 'aaaabbbbccccdddd',
      phase: 'awaiting_acceptance',
      permitted_actions: ['retry', 'abort', 'inspect', 'stop'],
      input_required_actions: {},
      fence: { stop_requested: false },
    };
    run.acceptance_report = {round: 1, all_reviews_approved: false, review_verdicts: []};
    let posted;
    await mount({ runs: [run], mutate(method, path, body) {
      posted = {method, path, body};
      return ok({...run, status: 'running', pending_decision: null});
    } });
    assert.ok(get('decision-card').textContent.includes('Review contract gap'));
    assert.ok(main.querySelector('[data-autopilot-decide="approve"]').disabled);
    await main.querySelector('[data-autopilot-decide="retry"]').dispatch('click');
    assert.deepEqual(posted, {method: 'POST', path: 'runs/' + run.run_id + '/decide', body: {
      action: 'retry', decision_id: run.pending_decision.decision_id, advance: false, note: null,
    }});
    """)


def test_console_review_variant_and_verdict_sources():
    run_console(_AUTOPILOT, _DASHBOARD, """
    const run = makeRun('aaaabbbbccccdddd', 'Review', {
      path: 'root/triage', short_path: 'triage', role: 'reviewer', readonly_safe: true,
    });
    run.workflow = { preset: 'engineering-review', id: 'ergora-orthogonal-review-triaged', version: '1.0.1' };
    run.status = 'awaiting_acceptance';
    run.pending_decision = {
      kind: 'final_acceptance', short_node: 'final_accept', phase: 'after',
      decision_id: '12345678abcdef00', options: ['approve', 'abort'],
    };
    run.acceptance_report = {
      review_verdicts: [{node: 'triage', verdict: 'request-changes'}],
      skipped_by_triage: ['root/architecture', 'root/correctness'],
    };
    await mount({ runs: [run] });
    assert.ok(get('run-detail').textContent.includes('engineering-review (ergora-orthogonal-review-triaged)'));
    assert.ok(get('decision-card').textContent.includes('Skipped by triage: root/architecture, root/correctness'));
    """)
    run_console(_AUTOPILOT, _DASHBOARD, """
    const run = makeRun('aaaabbbbccccdddd', 'Follow-up', {
      path: 'root/test-quality', short_path: 'test-quality', role: 'reviewer', readonly_safe: true,
    });
    run.status = 'completed';
    run.acceptance_report = {review_verdicts: [
      {node: 'architecture', verdict: 'approve', carried_from_round: 2, carried_from_run_id: 'abc123'},
    ]};
    await mount({ runs: [run] });
    assert.ok(get('run-detail').textContent.includes('carried from round 2, run abc123'));
    """)
