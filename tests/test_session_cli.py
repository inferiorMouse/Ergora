"""Tests for run-bound `ergora session next`, Search-Path trajectory HTML export, HTTP/Console UI, and release_deploy.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
import yaml
from fixtures.autopilot_support import install_training_dag
from fixtures.console import CONSOLE_DIR, run_console

from ergora.autopilot.coordination import engine
from ergora.configuration import projects
from ergora.definitions import evidence_report
from ergora.interfaces import cli
from ergora.operations import rsi_observability
from ergora.storage.state import SCHEMA_VERSION, State

ROOT = Path(__file__).resolve().parents[1]
_RELEASE_DEPLOY_PATH = ROOT / "scripts" / "ci" / "release_deploy.py"


def _load_release_deploy():
    spec = importlib.util.spec_from_file_location("ergora_release_deploy", _RELEASE_DEPLOY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.name.endswith(("-wal", "-shm"))
    }


def _make_demo_state(tmp_path: Path, *, require_flow_map: bool = False) -> tuple[State, Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    state = State(tmp_path / "home")
    projects.create(state, "demo", repo)
    wf_id = install_training_dag(state, tmp_path / "workflows", require_flow_map=require_flow_map)
    return state, repo, wf_id


def _seed_trajectory_run(
    state: State,
    run_id: str,
    *,
    status: str = "completed",
    workflow_id: str = "test-loop",
    project: str = "demo",
    doc_extra: dict[str, Any] | None = None,
    events: list[tuple[str, dict[str, Any]]] = (),
    external_ops: list[dict[str, Any]] = (),
) -> str:
    ts = "2026-12-22T01:00:00+00:00"
    doc: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "project": project,
        "workflow": {"id": workflow_id, "version": "1.0.0", "preset": None},
        "manifest_digest": "a" * 64,
        "config": {
            "project": project,
            "workflow": workflow_id,
            "mode": "task-mcp",
            "budget": {"wall_seconds": 600, "max_rounds": 4},
        },
        "leaves": [
            {"path": "root/execute", "short_path": "execute", "role": "implementer", "permissions": {"shell": True}}
        ],
        "node_states": {"root/execute": {"status": "completed", "attempts": 1, "last_run_id": "att-final"}},
        "initial_context": {"goal": "Optimize step time", "context_files": ["a.py"]},
        "admission": {"mode": "task-mcp"},
        "decision_history": [],
        "round_history": [],
        "round": 2,
        "cursor": 1,
        "status": status,
        "pending_decision": None,
        "acceptance_report": None,
        "execution_elapsed_seconds": 42.5,
        "created_at": ts,
        "started_at": ts,
        "updated_at": ts,
        "finished_at": "2026-12-22T01:00:42+00:00" if status in engine.TERMINAL_STATUSES else None,
        **(doc_extra or {}),
    }
    with state.transaction() as db:
        db.execute(
            "INSERT INTO autopilot_runs(run_id, project, status, document, updated_at) VALUES(?, ?, ?, ?, ?)",
            (run_id, project, status, json.dumps(doc), ts),
        )
        for seq, (event_name, details) in enumerate(events, 1):
            payload = {"event": event_name, "details": details, "timestamp": ts, "seq": seq, "run_id": run_id}
            db.execute(
                "INSERT INTO autopilot_events(run_id, seq, event, timestamp, document) VALUES(?, ?, ?, ?, ?)",
                (run_id, seq, event_name, ts, json.dumps(payload)),
            )
        for op in external_ops:
            db.execute(
                "INSERT INTO external_operations(op_id, run_id, leaf_path, attempt_id, operation_key, request_digest, "
                "provider, state, external_handle, result_document, owner_epoch, fencing_epoch, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    op["op_id"],
                    run_id,
                    op.get("leaf_path", "root/execute"),
                    op.get("attempt_id", "att-1"),
                    op.get("operation_key", op["op_id"]),
                    op.get("request_digest", "b" * 64),
                    op.get("provider", "local"),
                    op["state"],
                    op.get("external_handle"),
                    json.dumps(op["result_document"]) if op.get("result_document") is not None else None,
                    json.dumps([1, 1, "boot-1"]),
                    op.get("fencing_epoch", 1),
                    ts,
                    ts,
                ),
            )
    return run_id


def _assert_parsable_ergora_cmd(cmd_str: str) -> None:
    tokens = shlex.split(cmd_str)
    assert tokens and tokens[0] == "ergora", cmd_str
    cli.parser().parse_args(tokens[1:])


# ---------------------------------------------------------------------------
# 1. Run-bound `ergora session next RUN_ID`
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("supported_headless_preflight")
def test_session_next_runnable_gated_and_completed_runs_without_schema_change(tmp_path: Path, capsys):
    assert SCHEMA_VERSION == 3
    state, _repo, wf_id = _make_demo_state(tmp_path)

    # A. Runnable run (--no-advance)
    config = {
        "project": "demo",
        "workflow": wf_id,
        "goal": "Profile step latency",
        "mode": "text-only",
        "human_gates": ["flow/map", "final_accept"],
        "budget": {"wall_seconds": 300, "max_rounds": 3},
    }
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    run_id = run["run_id"]
    before_files = _snapshot_tree(state.root)

    assert cli.main(["--home", str(state.root), "session", "next", run_id, "--json"]) == 0
    out = capsys.readouterr()
    assert not out.err
    payload = json.loads(out.out)
    assert payload["execution_authorized"] is False
    assert payload["run_id"] == run_id
    assert payload["status"] == "running"
    assert payload["phase"] == "runnable"
    assert payload["workflow"]["id"] == wf_id
    assert payload["fence"]["fencing_epoch"] >= 1
    assert payload["round"]["current"] == 1 and payload["round"]["max"] == 3
    assert "advance" in payload["permitted_actions"]
    assert payload["next_action"] == "advance"
    assert payload["pending_gate"] is None
    assert payload["original_operation"]["kind"] == "next_leaf"
    assert payload["remaining_grants"]["wall_seconds_total"] == 300.0
    assert payload["remaining_grants"]["rounds_remaining"] == 2
    _assert_parsable_ergora_cmd(payload["next_command"])
    _assert_parsable_ergora_cmd(payload["telemetry_hint"])
    _assert_parsable_ergora_cmd(payload["trajectory_command"])
    # Strictly read-only: zero mutation on state home
    assert _snapshot_tree(state.root) == before_files

    # Human text mode (clean plain text, zero ANSI)
    assert cli.main(["--home", str(state.root), "session", "next", run_id]) == 0
    human = capsys.readouterr()
    assert not human.err and "\x1b" not in human.out
    assert f"Session Next: {run_id}" in human.out
    assert "run advance" in human.out

    # B. Advance to human checkpoint (awaiting_decision)
    def ok_runner(request: dict[str, Any]) -> dict[str, Any]:
        leaf = request["leaf"]
        if leaf.get("role") == "reviewer":
            return {
                "status": "succeeded",
                "result": {
                    "summary": "approved",
                    "decision": "approve",
                    "artifacts": {
                        "response": json.dumps(
                            {
                                "findings": [],
                                "evidence": ["Verified baseline metrics"],
                                "limitations": [],
                            }
                        )
                    },
                },
            }
        return {"status": "succeeded", "result": {"summary": "done", "artifacts": {"response": "ok"}}}

    paused = engine.advance_run(state, run_id, leaf_runner=ok_runner)
    assert paused["status"] == "awaiting_decision", paused.get("stop_reason")
    assert cli.main(["--home", str(state.root), "session", "next", run_id, "--json"]) == 0
    gated = json.loads(capsys.readouterr().out)
    assert gated["status"] == "awaiting_decision"
    assert gated["phase"] == "awaiting_checkpoint_before"
    assert gated["next_action"] == "decide"
    assert gated["pending_gate"]["decision_id"] == paused["pending_decision"]["decision_id"]
    assert "approve" in gated["pending_gate"]["options"]
    assert gated["original_operation"]["kind"] == "checkpoint_gate"
    _assert_parsable_ergora_cmd(gated["next_command"])
    _assert_parsable_ergora_cmd(gated["action_commands"]["approve"])

    # Approve gate -> advances to awaiting_acceptance -> approve -> completed
    awaiting_accept = engine.decide_run(
        state,
        run_id,
        "approve",
        engine.DecisionOptions(
            expected_decision_id=paused["pending_decision"]["decision_id"],
            auto_advance=True,
            leaf_runner=ok_runner,
        ),
    )
    assert awaiting_accept["status"] == "awaiting_acceptance"
    completed = engine.decide_run(
        state,
        run_id,
        "approve",
        engine.DecisionOptions(
            expected_decision_id=awaiting_accept["pending_decision"]["decision_id"],
            leaf_runner=ok_runner,
        ),
    )
    assert completed["status"] == "completed"

    assert cli.main(["--home", str(state.root), "session", "next", run_id, "--json"]) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["status"] == "completed"
    assert done["phase"] == "terminal_completed"
    assert done["pending_gate"] is None
    assert "handoff_export" in done["permitted_actions"]
    assert "exp show" in done["next_command"]
    _assert_parsable_ergora_cmd(done["next_command"])


def test_session_next_missing_run_and_absent_home(tmp_path: Path, capsys):
    # Absent home must fail non-zero without creating directory
    absent = tmp_path / "does-not-exist"
    assert cli.main(["--home", str(absent), "session", "next", "0000000000000001", "--json"]) != 0
    err = capsys.readouterr().err
    assert "No existing Ergora state" in err
    assert not absent.exists()

    # Existing state with unknown RUN_ID must fail cleanly with actionable message
    state = State(tmp_path / "home")
    assert cli.main(["--home", str(state.root), "session", "next", "0000000000000099", "--json"]) == 2
    err = capsys.readouterr().err
    assert "Unknown Autopilot run" in err and "ergora run list" in err


@pytest.mark.usefixtures("supported_headless_preflight")
def test_session_next_external_wait_and_reconciliation_operations(tmp_path: Path, capsys):
    state, _repo, wf_id = _make_demo_state(tmp_path)
    run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": wf_id, "goal": "Wait test"},
        options=engine.StartOptions(auto_advance=False),
    )
    run_id = run["run_id"]
    with state.transaction() as db:
        row = db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
        doc = json.loads(row[0])
        doc["status"] = "waiting_external"
        db.execute(
            "UPDATE autopilot_runs SET status=?, document=? WHERE run_id=?",
            ("waiting_external", json.dumps(doc), run_id),
        )
        db.execute(
            "INSERT INTO external_operations(op_id, run_id, leaf_path, attempt_id, operation_key, request_digest, "
            "provider, state, external_handle, result_document, owner_epoch, fencing_epoch, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "op-agent-wait-1",
                run_id,
                doc["leaves"][0]["path"],
                "att-w1",
                "key-w1",
                "c" * 64,
                "slurm",
                "waiting_external",
                "job-42",
                json.dumps({"kind": "agent_external_wait", "summary": "Queued job"}),
                json.dumps([1, 1, "boot-1"]),
                2,
                "2026-12-22T01:00:00+00:00",
                "2026-12-22T01:00:00+00:00",
            ),
        )

    assert cli.main(["--home", str(state.root), "session", "next", run_id, "--json"]) == 0
    proj = json.loads(capsys.readouterr().out)
    assert proj["status"] == "waiting_external"
    assert proj["phase"] == "waiting_external_agent"
    assert proj["original_operation"]["kind"] == "agent_external_wait"
    assert proj["original_operation"]["op_id"] == "op-agent-wait-1"
    assert "resolve_complete" in proj["permitted_actions"]
    _assert_parsable_ergora_cmd(proj["action_commands"]["resolve_complete"])


# ---------------------------------------------------------------------------
# 2. Search-Path Trajectory Enrichment & Static Escaped HTML Export
# ---------------------------------------------------------------------------


def test_trajectory_view_search_path_and_html_export_xss_csp_atomic(tmp_path: Path, capsys):
    state = State(tmp_path / "state")
    xss_script = "<script>alert(1)</script>"
    xss_attr = '"><img src=x onerror=alert(2)>'
    run_id = _seed_trajectory_run(
        state,
        "0000000000000010",
        status="completed",
        doc_extra={
            "working_incumbent_head": "deadbeef" * 5,
            "shots_spent": 2,
            "admission": {
                "mode": "task-mcp",
                "measurement_contract": {"shot_limit": 5},
            },
            "initial_context": {
                "goal": f"Tune kernel {xss_script}",
                "workspace_baseline_head": "11112222" * 5,
                "context_files": ["a.py"],
                "extra": {
                    "alternatives": [
                        {"label": f"alt-A {xss_script}", "reason": f"Tried first {xss_attr}", "round": 1},
                    ],
                },
            },
            "round_history": [
                {
                    "round": 1,
                    "node_states": {
                        "root/execute": {
                            "status": "completed",
                            "last_run_id": "att-r1",
                            "verdict": "request-changes",
                        }
                    },
                    "settlement": {
                        "round": 1,
                        "candidate_disposition": "discard_to_incumbent",
                        "measured_candidate": f"cand-{xss_script}",
                        "comparator_commit": "11112222" * 5,
                        "outcome_reason": f"Regressed latency {xss_attr}",
                        "verdict": "request-changes",
                        "abandoned_ref": "refs/ergora/abandoned/0000000000000010/r1",
                        "falsified_constraints": ["p95_latency_ms"],
                    },
                }
            ],
            "node_states": {
                "root/execute": {
                    "status": "completed",
                    "attempts": 2,
                    "last_run_id": "att-r2",
                    "retry_context": {"previous_run_id": "att-r1"},
                }
            },
            "decision_history": [
                {
                    "round": 1,
                    "node": "root/execute",
                    "short_node": "execute",
                    "action": "revise",
                    "note": f"Switch tile size {xss_script}",
                    "options": ["approve", "revise", "abort"],
                }
            ],
            "host_check_receipts": [
                {"check_id": "bench.local", "status": "passed", "certifies_candidate": True},
            ],
        },
        events=[
            ("leaf_dispatched", {"node": "root/execute", "agent_run_id": "att-r1", "round": 1}),
            ("trial_writer_reopened", {"node": "root/execute", "round": 1}),
            ("leaf_dispatched", {"node": "root/execute", "agent_run_id": "att-r2", "round": 1}),
            ("leaf_completed", {"node": "root/execute", "agent_run_id": "att-r2", "round": 1}),
        ],
        external_ops=[
            {"op_id": "op-wait-1", "state": "waiting_external", "provider": "local"},
        ],
    )

    view = rsi_observability.trajectory_view(state, project="demo", window_runs=10)
    assert view["execution_authorized"] is False
    (row,) = view["trajectories"]
    assert row["run_id"] == run_id
    sp = row["search_path"]
    assert sp["lineage"]["parent_round"] == 1
    assert sp["lineage"]["parent_attempt"] == "att-r1"
    assert sp["lineage"]["working_incumbent_head"] == "deadbeef" * 5
    assert any(xss_script in item["label"] for item in sp["alternatives"])
    assert any(xss_script in item["candidate"] for item in sp["rejected_candidates"])
    assert sp["debits"]["shots_spent"] == 2 and sp["debits"]["shot_limit"] == 5 and sp["debits"]["shots_remaining"] == 3
    assert sp["retry_vs_exploration"]["exploration"] == 1
    assert sp["retry_vs_exploration"]["retries"] == 0
    assert len(sp["waits"]["open_external_operations"]) == 1
    assert sp["outcomes"]["verification_checks"][0]["check_id"] == "bench.local"
    assert "missingness" in sp["surface_coverage"]

    # CLI export with --html and --json
    html_out = tmp_path / "dash" / "trajectories.html"
    assert (
        cli.main(
            ["--home", str(state.root), "exp", "trajectories", "--project", "demo", "--json", "--html", str(html_out)]
        )
        == 0
    )
    cli_res = json.loads(capsys.readouterr().out)
    assert Path(cli_res["html_path"]) == html_out.resolve()
    assert html_out.is_file()
    rendered = html_out.read_text(encoding="utf-8")

    # Strict CSP verification
    expected_csp = (
        '<meta http-equiv="Content-Security-Policy" '
        'content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:; base-uri \'none\'; form-action \'none\'">'
    )
    assert expected_csp in rendered

    # Strict XSS escaping: parse HTML DOM and prove zero script/img/iframe/form elements or inline event attrs
    class _SafetyParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.tags: list[str] = []
            self.event_attrs: list[tuple[str, str]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.tags.append(tag.lower())
            for name, _value in attrs:
                if name.lower().startswith("on"):
                    self.event_attrs.append((tag.lower(), name.lower()))

    parser = _SafetyParser()
    parser.feed(rendered)
    assert not (set(parser.tags) & {"script", "img", "iframe", "form", "object", "embed"})
    assert not parser.event_attrs
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "&quot;&gt;&lt;img src=x onerror=alert(2)&gt;" in rendered

    # Standalone YAML + --html works too
    html_out_2 = tmp_path / "dash" / "trajectories-yaml.html"
    assert (
        cli.main(["--home", str(state.root), "exp", "trajectories", "--project", "demo", "--html", str(html_out_2)])
        == 0
    )
    yaml_res = yaml.safe_load(capsys.readouterr().out)
    assert Path(yaml_res["html_path"]) == html_out_2.resolve()
    assert html_out_2.is_file()

    # Overwriting existing regular file works atomically without leftover temp files
    rsi_observability.write_static_html(html_out, rendered)
    assert sorted(p.name for p in html_out.parent.iterdir()) == ["trajectories-yaml.html", "trajectories.html"]

    # Symlink target and symlinked parent directory are rejected fail-closed
    real_target = tmp_path / "real.txt"
    real_target.write_text("keep", encoding="utf-8")
    symlink_target = tmp_path / "escape.html"
    symlink_target.symlink_to(real_target)
    with pytest.raises(ValueError, match="symlink"):
        rsi_observability.write_static_html(symlink_target, rendered)
    assert real_target.read_text(encoding="utf-8") == "keep"

    real_dir = tmp_path / "real-dir"
    real_dir.mkdir()
    symlink_dir = tmp_path / "link-dir"
    symlink_dir.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        rsi_observability.write_static_html(symlink_dir / "out.html", rendered)

    # render_static_html_document blocks </style> injection and invalid CSP
    with pytest.raises(ValueError, match="</style>"):
        evidence_report.render_static_html_document(
            "Title", "<p>ok</p>", extra_css="body{}</style><script>alert(1)</script>"
        )
    with pytest.raises(ValueError, match="Content-Security-Policy"):
        evidence_report.render_static_html_document("Title", "<p>ok</p>", csp='default-src "none"')


# ---------------------------------------------------------------------------
# 3. HTTP API & Console JS Safety + Rendering
# ---------------------------------------------------------------------------


def test_http_trajectory_endpoints_and_console_js_safety(tmp_path: Path, supported_headless_preflight):
    fastapi = pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    _ = fastapi
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

    state, _repo, wf_id = _make_demo_state(tmp_path)
    run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": wf_id, "goal": "Check search path"},
        options=engine.StartOptions(auto_advance=False),
    )
    run_id = run["run_id"]
    headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
    with TestClient(create_app(state.root), base_url="http://127.0.0.1:8977", headers=headers) as client:
        single = client.get(f"/api/autopilot/runs/{run_id}/trajectory")
        assert single.status_code == 200
        single_body = single.json()
        assert single_body["execution_authorized"] is False
        assert single_body["trajectory"]["run_id"] == run_id
        assert "retry_vs_exploration" in single_body["trajectory"]["search_path"]
        assert "surface_coverage" in single_body["trajectory"]["search_path"]

        missing = client.get("/api/autopilot/runs/0000000000000099/trajectory")
        assert missing.status_code == 404

        listed = client.get("/api/autopilot/trajectories", params={"project": "demo", "window": 10})
        assert listed.status_code == 200
        listed_body = listed.json()
        assert listed_body["execution_authorized"] is False
        assert [t["run_id"] for t in listed_body["trajectories"]] == [run_id]

    # Static XSS sink scan on autopilot.js
    js_text = (CONSOLE_DIR / "autopilot.js").read_text(encoding="utf-8")
    for pattern in (
        r"\.\s*innerHTML\b",
        r"\.\s*outerHTML\b",
        r"\.\s*insertAdjacentHTML\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
    ):
        assert not re.search(pattern, js_text), f"Forbidden sink {pattern} found in autopilot.js"

    # Safe DOM rendering verification via Node console harness
    node_out = run_console("""
        const { renderSearchPathSection } = await import("./autopilot.js");
        const xss = '<script>alert(1)</script>';
        const el = renderSearchPathSection({
          run_id: "r-1",
          search_path: {
            lineage: { parent_round: 1, parent_attempt: "abcdef1234567890" },
            retry_vs_exploration: { exploration: 2, retries: 1 },
            debits: { shots_spent: 2, shot_limit: 4 },
            waits: { open_external_operations: [] },
            open_attempts: [],
            outcomes: { review_outcome: "approved" },
            rejected_candidates: [{ round: 1, candidate: xss, disposition: "discard", reason: xss }],
            alternatives: [{ source: "decision", round: 1, label: xss, reason: "tested" }],
            surface_coverage: {
              skills: { count: 1 }, nodes: { count: 2 }, knowledge: { count: 0 },
              tools: { count: 1 }, prompt_sections: { count: 3 },
              missingness: { has_missing_data: false, sidecar_missing_attempts: 0 },
            },
          },
        });
        const text = el ? el.textContent : "";
        console.log(JSON.stringify({
          hasHook: el?.getAttribute("data-autopilot-search-path") === "1",
          hasLiteralXss: text.includes(xss),
          hasExploration: text.includes("exploration: 2"),
          hasShots: text.includes("shots: 2/4"),
        }));
    """)
    assert json.loads(node_out.strip()) == {
        "hasHook": True,
        "hasLiteralXss": True,
        "hasExploration": True,
        "hasShots": True,
    }


# ---------------------------------------------------------------------------
# 4. Dual-Host Release Helper (`scripts/ci/release_deploy.py`)
# ---------------------------------------------------------------------------


def test_release_deploy_cli_build_local_ssh_and_privacy(tmp_path: Path):
    mod = _load_release_deploy()

    # Privacy hygiene check: zero hardcoded private home paths, IPs, or SSH targets in script defaults
    src_text = _RELEASE_DEPLOY_PATH.read_text(encoding="utf-8")
    assert not re.search(r"/(?:home|Users)/[A-Za-z0-9._-]+", src_text), "Hardcoded home path in release_deploy.py"
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", src_text), "Hardcoded IP address found in release_deploy.py"
    defaults = mod.build_parser().parse_args(["--build"])
    assert defaults.ssh is None and defaults.ssh_port is None and defaults.remote_home is None

    # CLI arg parsing
    parsed = mod.build_parser().parse_args(
        [
            "--build",
            "--install-local",
            "--ssh",
            "operator@example-host",
            "--ssh-port",
            "2222",
            "--remote-dir",
            "/tmp/rel",
            "--extras",
            "task-mcp",
            "--json",
        ]
    )
    assert parsed.build is True and parsed.install_local is True
    assert parsed.ssh == "operator@example-host" and parsed.ssh_port == 2222

    # Build flow: creates detached worktree, runs reproducible wheel build, cleans up in finally
    outdir = tmp_path / "dist"
    calls: list[list[str]] = []

    def fake_build_runner(argv, **kwargs):
        calls.append(list(argv))
        if len(argv) >= 2 and argv[1].endswith("build_wheel.py"):
            whl = outdir / "ergora-0.2.0-py3-none-any.whl"
            whl.write_bytes(b"fake-wheel-bytes")
            return subprocess.CompletedProcess(argv, 0, stdout=f"{whl}\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    built = mod.build_reproducible_wheel(outdir, repo_root=tmp_path, ref="HEAD", runner=fake_build_runner)
    assert built["wheel_filename"] == "ergora-0.2.0-py3-none-any.whl"
    assert built["wheel_sha256"] == hashlib.sha256(b"fake-wheel-bytes").hexdigest()
    assert calls[0][:3] == ["git", "worktree", "add"] and "--detach" in calls[0]
    assert "--verify-reproducible" in calls[1]
    assert calls[2][:3] == ["git", "worktree", "remove"]
    assert calls[3][:3] == ["git", "worktree", "prune"]

    # Build cleanup still runs on failure
    fail_calls: list[list[str]] = []

    def failing_build_runner(argv, **kwargs):
        fail_calls.append(list(argv))
        if len(argv) >= 2 and argv[1].endswith("build_wheel.py"):
            raise subprocess.CalledProcessError(1, argv, stderr="boom")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(subprocess.CalledProcessError):
        mod.build_reproducible_wheel(tmp_path / "dist-fail", repo_root=tmp_path, runner=failing_build_runner)
    assert any(c[:3] == ["git", "worktree", "remove"] for c in fail_calls)

    # Local install flow: UV_LINK_MODE=copy, MULTI_NLINK=0, import ergora, mcp, doctor, dynamic presets
    wheel_file = Path(built["wheel_path"])
    local_calls: list[tuple[list[str], dict[str, str] | None]] = []
    dynamic_presets = [{"id": "alpha-preset"}, {"id": "beta-preset"}]

    def fake_local_runner(argv, **kwargs):
        local_calls.append((list(argv), kwargs.get("env")))
        if argv[-2:] == ["workflow", "presets"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(dynamic_presets), stderr="")
        if len(argv) >= 3 and argv[1] == "-c" and "MULTI_NLINK" in argv[2]:
            return subprocess.CompletedProcess(argv, 0, stdout="MULTI_NLINK=0\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    loc = mod.install_local_wheel(wheel_file, python_bin=sys.executable, extras="task-mcp", runner=fake_local_runner)
    assert loc["uv_link_mode"] == "copy" and loc["multi_nlink"] == 0
    assert loc["installed_presets"] == ["alpha-preset", "beta-preset"]
    assert local_calls[0][1] is not None and local_calls[0][1]["UV_LINK_MODE"] == "copy"
    assert local_calls[0][0][-1] == f"{wheel_file.resolve()}[task-mcp]"
    assert any(c[0][-2:] == ["install-preset", "alpha-preset"] for c in local_calls)
    assert any(c[0][-2:] == ["install-preset", "beta-preset"] for c in local_calls)

    # Atomic SSH upload & remote install command construction
    mkdir_cmd, scp_cmd, mv_cmd, remote_final = mod.build_remote_upload_commands(
        wheel_file,
        target="operator@example-host",
        remote_dir="/srv/ergora",
        port=2222,
        pid=4321,
    )
    assert mkdir_cmd == ["ssh", "-p", "2222", "operator@example-host", "mkdir -p /srv/ergora"]
    assert scp_cmd == [
        "scp",
        "-P",
        "2222",
        str(wheel_file),
        "operator@example-host:/srv/ergora/ergora-0.2.0-py3-none-any.whl.tmp.4321",
    ]
    assert mv_cmd == [
        "ssh",
        "-p",
        "2222",
        "operator@example-host",
        "mv -f /srv/ergora/ergora-0.2.0-py3-none-any.whl.tmp.4321 /srv/ergora/ergora-0.2.0-py3-none-any.whl",
    ]
    assert remote_final == "/srv/ergora/ergora-0.2.0-py3-none-any.whl"

    remote_script = mod.build_remote_install_script(remote_final, extras="task-mcp")
    assert "UV_LINK_MODE=copy" in remote_script
    assert "MULTI_NLINK" in remote_script
    assert "import ergora, mcp" in remote_script
    assert "doctor --json" in remote_script
    assert "workflow presets" in remote_script
    assert "install-preset" in remote_script

    # SSH deploy end-to-end with mocked runner
    ssh_calls: list[list[str]] = []

    def fake_ssh_runner(argv, **kwargs):
        ssh_calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 0, stdout="MULTI_NLINK=0\nINSTALLED_PRESETS=alpha-preset,beta-preset\n", stderr=""
        )

    deployed = mod.deploy_ssh_wheel(
        wheel_file,
        target="operator@example-host",
        remote_dir="/srv/ergora",
        port=2222,
        runner=fake_ssh_runner,
    )
    assert len(ssh_calls) == 4
    assert deployed["installed_presets"] == ["alpha-preset", "beta-preset"]
    assert deployed["remote_wheel"] == remote_final

    # Invalid SSH target and port rejected
    with pytest.raises(ValueError, match="Invalid SSH target"):
        mod.build_remote_upload_commands(wheel_file, target="-oProxyCommand=evil", remote_dir="/tmp/rel")
    with pytest.raises(ValueError, match="SSH port"):
        mod.build_remote_upload_commands(wheel_file, target="operator@example-host", remote_dir="/tmp/rel", port=99999)
    assert os.fspath(wheel_file)
