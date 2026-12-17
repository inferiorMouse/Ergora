"""Tests for config-driven Autopilot profiles, DAG checkpoint engine, Supervisor chat, and CLI/TUI wiring."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fixtures import autopilot_support as persistence
from fixtures.autopilot_support import (
    CLEAN_REVIEW,
    REPORT_RESPONSE,
    install_reader,
    install_training_dag,
    install_workspace_workflow,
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

import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.runs as agent_runs
import ergora.definitions.agents as agent_definitions
import ergora.definitions.skills as skills
import ergora.definitions.workflows as workflow_definitions
from ergora._paths import IMPORT_ROOT
from ergora.agents import run_inspection
from ergora.agents.attempts import run_admission
from ergora.agents.backend_adapters import headless
from ergora.agents.workflows.flow_map import FlowMapBlocked
from ergora.autopilot import handoff, supervisor
from ergora.autopilot.attempts import _agent_receipts, _completion, _outcomes, _routing
from ergora.autopilot.coordination import _scheduler, engine
from ergora.autopilot.dispatch import _dispatch, _invocation
from ergora.autopilot.inputs import _admission, _provenance, _snapshots, _views
from ergora.autopilot.policy import _types, profiles
from ergora.autopilot.prompts import _capacity, _feedback, _task_context, _tasks, _tickets, _upstream
from ergora.autopilot.settlement import _decisions, _progression, _settlement
from ergora.autopilot.state import _events, _projections, _store
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.configuration import projects
from ergora.evidence import mcp_cleanup
from ergora.interfaces import cli
from ergora.interfaces.terminal import autopilot_cli
from ergora.interfaces.tui import _tui_progress, tui
from ergora.review import findings
from ergora.runtime import landlock
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State

pytestmark = pytest.mark.usefixtures("supported_headless_preflight")


def _report_success(summary="Report ready"):
    return {"status": "succeeded", "result": {"summary": summary, "artifacts": {"response": REPORT_RESPONSE}}}


_RUN_FORMAT = {
    "schema_version": 1, "kind": "autopilot-run", "dependency_graph_version": 2,
    "render_policy": workflow_definitions.RENDER_POLICY, "projection_policy": _projections.PROJECTION_POLICY_V1,
}
_DEMO_BASELINE_SHA = "a" * 64
_DEMO_SOURCE_SHA = "b" * 64
_DEMO_FLOW_MAP_RESPONSE = json.dumps(
    {
        "schema_version": 1,
        "kind": "training-flow-map",
        "baseline_sha256": _DEMO_BASELINE_SHA,
        "source_sha256": _DEMO_SOURCE_SHA,
        "map": "Step 1: forward -> backward -> optimizer overlap boundary verified",
    },
    sort_keys=True,
)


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
    pending = paused["pending_decision"]
    pending["options"].append("approve")
    _store.save_run_state(directory, paused)
    with pytest.raises(ValueError, match="disagree on the measured-adoption review stage"):
        engine.decide_run(
            state, run_id, "approve", engine.DecisionOptions(expected_decision_id=pending["decision_id"]),
        )
    assert engine.inspect_run(state, run_id)["status"] == "awaiting_acceptance"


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


@pytest.mark.parametrize(("review", "expected"), [
    ({}, ("codex", "gpt-6.2-sol", "max")),
    ({"review_backend": "antigravity-cli"}, ("antigravity-cli", None, "xhigh")),
    ({"review_backend": "claude-code"}, ("claude-code", None, None)),
    ({"review_backend": "antigravity-cli", "review_model": "gemini-4-neon-high", "review_effort": "high"},
     ("antigravity-cli", "gemini-4-neon-high", "high")),
])
def test_review_routing_inherits_model_and_effort_only_for_same_backend(review, expected):
    config = profiles.normalize_config({
        "project": "demo-proj", "workflow": "test-training-dag", "goal": "Review the proposal",
        "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "max", **review},
    })
    route = _routing.routing_for_leaf(config["routing"], "reviewer")
    assert tuple(route[key] for key in ("backend", "model", "effort")) == expected


@pytest.mark.parametrize(("tool", "mode", "budget", "expected"), [
    ("antigravity-cli", "text-only", 189_999, 189_999),
    ("antigravity-cli", "text-only", 190_000, 190_000),
    ("antigravity-cli", "text-only", 190_001, 190_000),
    ("antigravity-cli", "task-mcp", 240_000, 190_000),
    ("codex", "task-mcp", 240_000, 240_000),
])
def test_effective_prompt_limit_uses_the_selected_route_and_configured_budget(tool, mode, budget, expected):
    config = {"mode": mode, "budget": {"max_prompt_bytes": budget}}
    run: dict[str, Any] = {"config": config}
    assert _routing._effective_compiled_limit(run, "root/review") == budget

    run["admission"] = {"routes": [{"path": "root/review", "tool": tool, "mode": mode}]}
    assert _routing._effective_compiled_limit(run, "root/review") == expected
    assert _routing._effective_compiled_limit(run, "root/other") == budget


@pytest.mark.parametrize(("workflow", "budget", "sizes", "message"), [
    ("evidence-report", 64_000, (40_000, 40_000), r"root/author: Complete composition prompt exceeds"),
    ("test-training-dag", 250_000, (62_000, 62_000, 62_000),
     r"root/analysis/design: Antigravity text-only compiled prompt.*190,000-byte limit"),
])
def test_initial_leaf_prompt_capacity_refuses_run_before_backend(tmp_path: Path, workflow, budget, sizes, message):
    state, repo = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    names = [f"context-{index}.txt" for index in range(len(sizes))]
    for name, size in zip(names, sizes, strict=True):
        (repo / name).write_text("a" * size, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj", "workflow": workflow, "mode": "text-only", "goal": "Map the supplied workload",
                "budget": {"max_prompt_bytes": budget},
                "inputs": {"context_files": names},
            },
            options=engine.StartOptions(auto_advance=False),
        )
    assert not any((state.root / "autopilot" / "runs").glob("*"))
    assert not (state.root / "runs").exists()


@pytest.mark.parametrize(("settings", "reason"), [
    ({"mode": "readonly-tools"}, r"mode must be one of \['task-mcp', 'text-only'\]"),
    ({"routing": {"review_effort": "max"}}, "root/measurement/review.*antigravity-cli.*conflicts with --effort=max"),
    ({"routing": {"review_backend": "claude-code", "review_model": "claude-opus-4-6", "review_effort": "ultracode",
                  "allow_provider_switch": True, "backend_reason": "Exercise the original reasoning floor"}},
     "root/measurement/review.*claude-code.*requires effort at least xhigh"),
])
def test_mixed_autopilot_rejects_incompatible_leaf_before_creating_run(tmp_path, monkeypatch, settings, reason):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    monkeypatch.setattr(agent_runs, "run_input", lambda *args, **kwargs: pytest.fail("Rejected start dispatched a leaf"))
    with pytest.raises(ValueError, match=reason):
        engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "test-training-dag",
                                            "goal": "Verify the mixed proposal admission", **settings})
    assert not (state.root / "autopilot" / "runs").exists()
    assert run_inspection.runs(state, "demo-proj") == []


def test_mixed_autopilot_rejects_native_windows_antigravity_before_creating_run(tmp_path, monkeypatch):
    windows_sys = sys if sys.platform == "win32" else SimpleNamespace(platform="win32")
    monkeypatch.setattr(headless, "sys", windows_sys)
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    monkeypatch.setattr(agent_runs, "run_input", lambda *args, **kwargs: pytest.fail("Rejected start dispatched a leaf"))
    with pytest.raises(ValueError, match=r"root/analysis/design.*antigravity-cli.*native invocation requires Linux or WSL2"):
        engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "test-training-dag",
                                            "goal": "Verify the native Windows route refusal"})
    assert not (state.root / "autopilot" / "runs").exists()
    assert run_inspection.runs(state, "demo-proj") == []


def test_mixed_autopilot_admits_text_only_with_frozen_route_order(tmp_path):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "test-training-dag",
                                              "mode": "text-only", "goal": "Verify the mixed proposal admission"},
                           options=engine.StartOptions(auto_advance=False))
    assert run["status"] == "running"
    assert [(row["path"], row["tool"]) for row in run["admission"]["routes"]] == [
        ("root/flow/map", "codex"), ("root/analysis/design", "antigravity-cli"),
        ("root/analysis/profile", "codex"), ("root/kernel/assess", "antigravity-cli"),
        ("root/measurement/review", "antigravity-cli"),
    ]
    assert all(row["source"] == "definition-selected" and row["mode"] == "text-only"
               for row in run["admission"]["routes"])
    assert engine.inspect_run(state, run["run_id"])["admission"] == run["admission"]
    assert run_inspection.runs(state, "demo-proj") == []


@pytest.mark.parametrize("source", ["operator-override", "project-binding:inspector"])
def test_autopilot_preflight_reports_effective_leaf_binding(tmp_path, source):
    state, _ = _make_project(tmp_path)
    binding = {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    routing = {"allow_provider_switch": True, "backend_reason": "Confirm the selected route"}
    if source == "operator-override":
        routing.update(backend=binding["tool"], model=binding["model"], effort=binding["effort"])
    else:
        projects.bind_roles(state, "demo-proj", {"inspector": binding}, expected_revision=1)
        routing["use_project_bindings"] = True

    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report",
                                              "mode": "text-only", "goal": "Check this authorized provider switch", "routing": routing},
                           options=engine.StartOptions(auto_advance=False))
    assert run["admission"]["routes"] == [{"path": "root/author", "tool": binding["tool"], "model": binding["model"],
                                          "source": source, "mode": "text-only"}]


def test_autopilot_start_rejects_project_change_during_manifest_freeze(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    prepare = engine.workflow_definitions.prepare_manifest
    events = []

    def freeze_then_change_project(*args, **kwargs):
        manifest = prepare(*args, **kwargs)
        projects.set_correction_suggestions(state, "demo-proj", enabled=True, expected_revision=1)
        return manifest

    monkeypatch.setattr(engine.workflow_definitions, "prepare_manifest", freeze_then_change_project)
    with pytest.raises(ValueError, match="Project revision changed"):
        engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report",
                                            "goal": "Verify the admitted project revision"},
                         options=engine.StartOptions(auto_advance=False, on_event=events.append))
    assert engine.list_runs(state, project_id="demo-proj") == []
    assert events == []


def _deny_session_write(*_args: Any, **_kwargs: Any) -> None:
    raise PermissionError("session write denied")


def test_declarative_config_formats_defaults_and_security_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, _ = _make_project(tmp_path)

    # Minimal 3-line YAML config defaults to auto leaves + human final_accept
    yaml_path = tmp_path / "minimal.yaml"
    yaml_path.write_text(
        "project: demo-proj\n"
        "workflow: test-training-dag\n"
        "goal: Profile step latency and propose bounded optimizations\n",
        encoding="utf-8",
    )
    cfg = profiles.load_config_file(yaml_path, require_goal=True)
    assert cfg["mode"] == "text-only"
    assert cfg["default_gate"] == "auto"
    assert cfg["auto_accept"] is False
    assert cfg["checkpoints"] == {"final_accept": {"mode": "human", "when": "after"}}
    assert cfg["budget"]["wall_seconds"] == 1800

    # TOML and JSON parity
    toml_path = tmp_path / "profile.toml"
    toml_path.write_text(
        'project = "demo-proj"\n'
        'workflow = "test-training-dag"\n'
        'human_gates = ["kernel/assess", "final_accept"]\n'
        "[budget]\nwall_seconds = 120\nmax_rounds = 2\ncheckpoint_ttl_seconds = 300\n"
        "[routing]\nbackend = \"codex\"\nreview_backend = \"claude\"\nreview_model = \"sonnet\"\n",
        encoding="utf-8",
    )
    toml_cfg = profiles.load_config_file(toml_path)
    assert toml_cfg["budget"]["leaf_timeout_seconds"] is None
    assert toml_cfg["budget"]["inactivity_timeout_seconds"] == 1200
    assert toml_cfg["budget"]["max_concurrency"] == 2
    assert toml_cfg["budget"]["checkpoint_ttl_seconds"] == 300
    assert toml_cfg["checkpoints"]["kernel/assess"] == {"mode": "human", "when": "before"}

    json_path = tmp_path / "profile.json"
    json_path.write_text(json.dumps({"project": "demo-proj", "workflow": "test-training-dag"}), encoding="utf-8")
    assert profiles.load_config_file(json_path)["project"] == "demo-proj"

    # Saved reusable profile round-trip, YAML export, overwrite guard, tamper rejection, and delete
    saved = profiles.save_profile(state, "train-opt", toml_cfg)
    assert saved["name"] == "train-opt"
    assert [item["name"] for item in profiles.list_profiles(state)] == ["train-opt"]
    yaml_rendered = profiles.export_profile_yaml(saved)
    reloaded = profiles.parse_config_bytes(yaml_rendered.encode("utf-8"), ".yaml")
    assert reloaded["checkpoints"] == toml_cfg["checkpoints"]

    with pytest.raises(ValueError, match="already exists"):
        profiles.save_profile(state, "train-opt", toml_cfg, overwrite=False)

    # Reject secret/credential keys anywhere in config
    secret_yaml = tmp_path / "secret.yaml"
    secret_yaml.write_text(
        "project: demo-proj\nworkflow: test-training-dag\ninputs:\n  extra:\n    api_key: nope\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="secret or credential"):
        profiles.load_config_file(secret_yaml)

    # Reject duplicate YAML keys
    dup_yaml = tmp_path / "dup.yaml"
    dup_yaml.write_text("project: demo-proj\nproject: other\nworkflow: test-training-dag\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate YAML key"):
        profiles.load_config_file(dup_yaml)

    # Reject symlinked config files
    link = tmp_path / "link.yaml"
    link.symlink_to(yaml_path)
    with pytest.raises(ValueError, match="symlink"):
        profiles.load_config_file(link)
    with monkeypatch.context() as without_nofollow:
        without_nofollow.delattr(os, "O_NOFOLLOW", raising=False)
        assert profiles.load_config_file(yaml_path, require_goal=True) == cfg
        with pytest.raises(ValueError, match="symlink"):
            profiles.load_config_file(link)

    # Reject conflicting auto_accept + final_accept human gate
    with pytest.raises(ValueError, match="Conflicting policy"):
        profiles.normalize_config({
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "auto_accept": True,
            "human_gates": ["final_accept"],
        })

    # Tamper detection on persisted profile JSON
    profile_file = Path(saved["path"])
    doc = json.loads(profile_file.read_text(encoding="utf-8"))
    doc["config"]["goal"] = "tampered"
    profile_file.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="digest mismatch"):
        profiles.load_profile(state, "train-opt")

    assert profiles.delete_profile(state, "train-opt")["deleted"] is True
    assert profiles.list_profiles(state) == []


def test_short_config_auto_propose_independent_review_loop_and_final_acceptance(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    cfg_path = tmp_path / "opt.yaml"
    cfg_path.write_text(
        "project: demo-proj\n"
        f"workflow: {wf}\n"
        "goal: Reduce forward pass latency without losing accuracy\n"
        "budget:\n"
        "  wall_seconds: 600\n"
        "  max_rounds: 3\n"
        "routing:\n"
        "  backend: codex\n"
        "  model: gpt-6.2-sol\n"
        "  effort: max\n"
        "  review_backend: claude-code\n"
        "  review_model: claude-opus-4-6\n"
        "  review_effort: xhigh\n"
        "  allow_provider_switch: true\n"
        "  backend_reason: Test the explicitly selected independent reviewer\n"
        "inputs:\n"
        "  context_files:\n"
        "    - notes.md\n",
        encoding="utf-8",
    )

    calls: list[dict[str, Any]] = []

    def fake_runner(req: dict[str, Any]) -> dict[str, Any]:
        calls.append(req)
        leaf = req["leaf"]
        if leaf["role"] == "reviewer":
            assert req["routing"]["backend"] == "claude-code"
            assert req["routing"]["model"] == "claude-opus-4-6"
            verdict = "request-changes" if req["round"] == 1 else "approve"
            summary = "Need baseline variance bars" if verdict == "request-changes" else "Verified A/B plan and metrics"
            return {"id": f"rev-r{req['round']}", "status": "succeeded", "result": {"verdict": verdict, "summary": summary}}
        assert req["routing"]["backend"] == "codex"
        assert req["routing"]["model"] == "gpt-6.2-sol"
        return {
            "id": f"leaf-{leaf['short_path']}-r{req['round']}",
            "status": "succeeded",
            "result": {"summary": f"Completed {leaf['short_path']} in round {req['round']}",
                       "artifacts": {"response": "Custom fixture response"}},
        }

    run = engine.start_run(state, config_path=cfg_path, options=engine.StartOptions(leaf_runner=fake_runner))
    assert run["status"] == "awaiting_acceptance"
    assert run["round"] == 2
    assert len(run["round_history"]) == 1
    assert any("Need baseline variance bars" in item["note"] for item in run["feedback_notes"])
    review_prompt = next(req["task_text"] for req in calls if req["leaf"]["role"] == "reviewer")
    assert "Unverified Custom Runner Response Excerpt:\nCustom fixture response" in review_prompt
    assert "Verified Response (artifacts.response)" not in review_prompt
    assert run["acceptance_report"]["all_reviews_approved"] is True
    assert all(row["input_digest"] for row in run["acceptance_report"]["leaf_results"])
    assert any("Step latency baseline: 420ms." in call["task_text"] for call in calls)

    # Final human acceptance finishes the run
    decision_id = run["pending_decision"]["decision_id"]
    done = engine.decide_run(
        state,
        run["run_id"],
        "approve",
        engine.DecisionOptions(note="LGTM, ready for execution handoff", expected_decision_id=decision_id, leaf_runner=fake_runner),
    )
    assert done["status"] == "completed"
    assert done["acceptance_note"] == "LGTM, ready for execution handoff"

    # The ID was committed with a different note.
    with pytest.raises(ValueError, match="Conflicting request for committed decision_id"):
        engine.decide_run(
            state,
            run["run_id"],
            "approve",
            engine.DecisionOptions(expected_decision_id=decision_id),
        )


def test_cli_freezes_operator_evidence_for_later_leaf_dispatch(tmp_path: Path, capsys, monkeypatch):
    state, _ = _make_project(tmp_path)
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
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


def test_operator_evidence_rejects_unadmitted_paths_and_shared_context_overflows(tmp_path: Path):
    state, repo = _make_project(tmp_path)
    config = {"project": "demo-proj", "workflow": install_reader(state, tmp_path, "author"), "goal": "Review baseline", "mode": "text-only"}
    external = tmp_path / "external"
    external.mkdir()
    report = external / "baseline.md"
    report.write_bytes(b"baseline\n")

    def start(files: tuple[Path, ...], inputs=None):
        return engine.start_run(
            state, raw_config={**config, "inputs": inputs},
            options=engine.StartOptions(auto_advance=False, evidence_files=files),
        )

    with pytest.raises(ValueError, match="ordinary relative paths"):
        start((), {"context_files": [str(report)]})
    with pytest.raises(ValueError, match="Unknown key.*evidence_files"):
        start((), {"evidence_files": [str(report)]})
    with pytest.raises(ValueError, match="traversal segments"):
        start((external / ".." / "external" / "baseline.md",))
    with pytest.raises(ValueError, match="regular file"):
        start((external,))
    with pytest.raises(ValueError, match="Combined context_files and --evidence-file"):
        start((report,), {"context_files": ["notes.md"] * profiles.MAX_CONTEXT_FILES})

    if os.name != "nt":
        symlink = external / "leaf-link.md"
        symlink.symlink_to(report)
        ancestor = tmp_path / "parent-link"
        ancestor.symlink_to(external, target_is_directory=True)
        for path in (symlink, ancestor / report.name):
            with pytest.raises(ValueError, match="symlink"):
                start((path,))
        fifo = external / "pipe"
        os.mkfifo(fifo)
        with pytest.raises(ValueError, match="regular file"):
            start((fifo,))

    for raw, error in ((b"\xff", "UTF-8"), (b"text\0", "NUL"), (b"x" * 65_537, "65536 byte limit")):
        report.write_bytes(raw)
        with pytest.raises(ValueError, match=error):
            start((report,))
    report.write_bytes(b"x" * 65_536)
    for number in range(3):
        (repo / f"repo-context-{number}.txt").write_bytes(b"x" * 65_536)
    with pytest.raises(ValueError, match="root/author: context file repo-context-2.txt requires"):
        start((report,), {
            "task_file": "notes.md",
            "context_files": [f"repo-context-{number}.txt" for number in range(3)],
        })
    assert engine.list_runs(state) == []


def test_operator_evidence_counts_against_complete_leaf_prompt_limit(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    report = tmp_path / "baseline.md"
    report.write_bytes(b"x" * 32_768)

    def unexpected_leaf(request):
        pytest.fail(f"Over-capacity prompt reached leaf {request['leaf']['path']}")

    with pytest.raises(ValueError, match="Complete composition prompt exceeds the input byte limit"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj", "workflow": "evidence-report", "goal": "Review baseline",
                "budget": {"max_prompt_bytes": 32_768},
            },
            options=engine.StartOptions(evidence_files=(report,), leaf_runner=unexpected_leaf),
        )


@pytest.mark.parametrize("extra,reason", [
    ("{entry: 1, entry: 2}", "Duplicate YAML key"),
    ("{1: value}", "keys must be strings"),
    (r'{"bad\0key": value}', "NUL"),
    (r'{entry: ["bad\0value"]}', "NUL"),
])
def test_yaml_profile_rejects_invalid_nested_extra(extra, reason):
    raw = f"project: demo-proj\nworkflow: test-training-dag\ninputs:\n  extra: {extra}\n"
    with pytest.raises(ValueError, match=reason):
        profiles.parse_config_bytes(raw.encode(), ".yaml")


@pytest.fixture
def frozen_leaf_selection(monkeypatch):
    instances = [
        {"kind": "agent", "path": "root/material", "role": "planner"},
        {"kind": "agent", "path": "root/optional", "role": "reviewer", "review_requirement": "advisory"},
        {"kind": "agent", "path": "root/review", "role": "reviewer"},
        {"kind": "agent", "path": "root/work", "role": "implementer"},
    ]
    manifest = {"digest": "a" * 64, "manifest": {"preview_sha256": "b" * 64}, "composition": {"instances": instances}}
    run = {
        "run_id": "demo", "manifest_digest": manifest["digest"], "preview_sha256": manifest["manifest"]["preview_sha256"],
        "leaves": [{key: instance[key] for key in ("path", "role")} for instance in reversed(instances)],
    }
    monkeypatch.setattr(workflow_definitions, "inspect_manifest", lambda *args, **kwargs: manifest)
    return instances, run


@pytest.mark.parametrize("index", [0, 1], ids=["implementer", "reviewer"])
def test_stored_leaf_paths_must_be_unique(tmp_path, frozen_leaf_selection, index):
    _, run = frozen_leaf_selection
    run["leaves"].append(dict(run["leaves"][index]))
    with pytest.raises(ValueError, match="Stored Autopilot run contains duplicate leaf paths"):
        _admission.bind_frozen_review_requirements(tmp_path, run)


@pytest.mark.parametrize("index", [0, 2], ids=["material", "reviewer"])
def test_manifest_agent_paths_must_be_unique_at_start_and_readback(tmp_path, frozen_leaf_selection, index):
    instances, run = frozen_leaf_selection
    instances.append(dict(instances[index]))
    with pytest.raises(ValueError, match="Autopilot composition contains duplicate leaf paths"):
        _scheduler.extract_leaves({"instances": instances})
    with pytest.raises(ValueError, match="Frozen Autopilot manifest contains duplicate leaf paths"):
        _admission.bind_frozen_review_requirements(tmp_path, run)


def test_readback_requires_frozen_reviewer_requirements(tmp_path, frozen_leaf_selection):
    _, run = frozen_leaf_selection
    with pytest.raises(ValueError, match="review_requirement"):
        _admission.bind_frozen_review_requirements(tmp_path, run)


class _ManualClock:
    def __init__(self):
        self.epoch = 1_700_000_000.0

    def __call__(self) -> float:
        return self.epoch


def test_mid_dag_checkpoint_pause_resume_runtime_edit_duplicate_stop_and_expiry(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    fake_clock = _ManualClock()

    executed: list[str] = []

    def fake_runner(req: dict[str, Any]) -> dict[str, Any]:
        executed.append(f"r{req['round']}:{req['leaf']['short_path']}")
        return {
            "id": f"run-{len(executed)}",
            "status": "succeeded",
            "result": {"summary": f"ok {req['leaf']['short_path']}", "verdict": "approve"},
        }

    # Start with a mid-DAG checkpoint AFTER analysis/profile (default leaves stay automatic)
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Validate mid-DAG checkpoints",
            "auto_accept": True,
            "budget": {"wall_seconds": 300, "checkpoint_ttl_seconds": 60},
            "checkpoints": {"analysis/profile": {"mode": "human", "when": "after"}},
        },
        options=engine.StartOptions(leaf_runner=fake_runner, clock=fake_clock),
    )
    assert run["status"] == "awaiting_decision"
    assert run["pending_decision"]["short_node"] == "analysis/profile"
    assert run["pending_decision"]["phase"] == "after"
    first_decision_id = run["pending_decision"]["decision_id"]

    # Dynamically add a checkpoint on upcoming node `kernel/assess` AND an already-completed node `flow/map`
    updated = engine.set_checkpoint(
        state,
        run["run_id"],
        "kernel/assess",
        mode="human",
        options=engine.CheckpointOptions(when="before", clock=fake_clock),
    )
    assert updated["checkpoint_changes"][-1]["run_id"] == run["run_id"]
    assert updated["checkpoint_changes"][-1]["manifest_digest"] == run["manifest_digest"]
    assert updated["checkpoint_changes"][-1]["applies_to"] == "current_round"

    updated2 = engine.set_checkpoint(
        state,
        run["run_id"],
        "flow/map",
        mode="human",
        options=engine.CheckpointOptions(when="before", clock=fake_clock),
    )
    assert updated2["checkpoint_changes"][-1]["applies_to"] == "next_round"

    # Wrong decision_id is rejected before mutating state
    with pytest.raises(ValueError, match="Stale or duplicate decision_id"):
        engine.decide_run(
            state,
            run["run_id"],
            "approve",
            engine.DecisionOptions(expected_decision_id="0000000000000000", leaf_runner=fake_runner, clock=fake_clock),
        )

    # Approve analysis/profile -> advances automatically through analysis/design and pauses BEFORE kernel/assess (same run_id!)
    resumed = engine.decide_run(
        state,
        run["run_id"],
        "approve",
        engine.DecisionOptions(note="Proceed to kernel assessment", expected_decision_id=first_decision_id, leaf_runner=fake_runner, clock=fake_clock),
    )
    assert resumed["run_id"] == run["run_id"]
    assert resumed["status"] == "awaiting_decision"
    assert resumed["pending_decision"]["short_node"] == "kernel/assess"
    assert resumed["pending_decision"]["phase"] == "before"

    # A retry must preserve the original note even at a later checkpoint.
    with pytest.raises(ValueError, match="Conflicting request for committed decision_id"):
        engine.decide_run(
            state,
            run["run_id"],
            "approve",
            engine.DecisionOptions(expected_decision_id=first_decision_id, leaf_runner=fake_runner, clock=fake_clock),
        )

    # Advance clock beyond checkpoint_ttl_seconds -> expires cleanly and refuses late approval
    fake_clock.epoch += 61.0
    replay = engine.DecisionOptions(note="  Proceed to kernel assessment  ", expected_decision_id=first_decision_id, clock=fake_clock)
    assert engine.decide_run(state, run["run_id"], "approve", replay) == resumed
    with pytest.raises(ValueError, match="expired"):
        engine.decide_run(
            state,
            run["run_id"],
            "approve",
            engine.DecisionOptions(expected_decision_id=resumed["pending_decision"]["decision_id"], leaf_runner=fake_runner, clock=fake_clock),
        )
    expired = engine.inspect_run(state, run["run_id"], clock=fake_clock)
    assert expired["status"] == "expired"
    assert expired["pending_decision"] is None

    # Launch another paused run and verify explicit human STOP
    paused = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "goal": "Check explicit STOP",
            "human_gates": ["flow/map"],
        },
        options=engine.StartOptions(leaf_runner=fake_runner, clock=fake_clock),
    )
    assert paused["status"] == "awaiting_decision"
    stopped = engine.stop_run(state, paused["run_id"], reason="operator halted experiment", clock=fake_clock)
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == "operator halted experiment"
    with pytest.raises(ValueError, match="already terminal"):
        engine.stop_run(state, paused["run_id"], clock=fake_clock)


@pytest.mark.parametrize(("expiry", "overdue"), [
    pytest.param({"expires_at_epoch": True}, None, id="true"),
    pytest.param({"expires_at_epoch": False}, None, id="false"),
    pytest.param({"expires_at_epoch": "99"}, None, id="numeric-string"),
    pytest.param({}, False, id="absent"),
    pytest.param({"expires_at_epoch": None}, False, id="null"),
    pytest.param({"expires_at_epoch": 100}, False, id="at-deadline"),
    pytest.param({"expires_at_epoch": 100.25}, False, id="future-float"),
    pytest.param({"expires_at_epoch": 99.75}, True, id="elapsed-float"),
])
def test_saved_checkpoint_requires_a_numeric_expiry_without_blocking_stop(tmp_path: Path, expiry, overdue):
    state = State(tmp_path / "control")
    run_id = "a" * 16
    run_dir = state.root / "autopilot" / "runs" / run_id
    run_dir.mkdir(parents=True)
    pending = {"decision_id": "fixture-decision", "node": "root/check", "short_node": "check",
               "phase": "before", "expires_at": "1970-01-01T00:01:39.750000Z", **expiry}
    saved = persistence.seed_run(run_dir, {**_RUN_FORMAT, "run_id": run_id,
                                            "status": "awaiting_decision", "round": 1, "decision_history": [],
                                            "pending_decision": pending})
    saved = _store.save_run_state(run_dir, saved)
    original = persistence.document(run_dir)

    def clock():
        return 100.0

    if overdue is None:
        with pytest.raises(ValueError, match="expires_at_epoch must be a finite number"):
            engine.inspect_run(state, run_id, clock=clock)
        with pytest.raises(ValueError, match="expires_at_epoch must be a finite number"):
            engine.decide_run(state, run_id, "abort", engine.DecisionOptions(clock=clock))
        assert persistence.document(run_dir) == original and not persistence.events(run_dir)
        stopped = engine.stop_run(state, run_id, reason="fixture STOP", clock=clock)
        assert stopped["run_id"] == stopped["stop_request"]["run_id"] == run_id
        assert stopped["status"] == "stopped" and stopped["stop_reason"] == "fixture STOP"
        assert [event["event"] for event in engine.read_run_events(state, run_id)["events"]] == ["stop_requested", "run_stopped"]
        return

    observed = engine.inspect_run(state, run_id, clock=clock)
    assert observed["resource_meter"] == {
        "attempt_total_leaf_wall_ms": 0, "total_leaf_wall_ms": 0, "total_prompt_bytes": 0, "completed_leaves": 0, "round_index": 1,
    }
    assert observed == ({**saved, "checkpoint_overdue": True} if overdue else saved)
    assert persistence.document(run_dir) == original
    assert not persistence.events(run_dir)


def test_non_readonly_leaf_never_silently_escalates_permissions(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    workflow = install_workspace_workflow(state, tmp_path / "workflows")
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": workflow,
            "goal": "Add regression coverage",
        },
        options=engine.StartOptions(auto_advance=False),
    )
    leaf, = run["leaves"]
    assert leaf["readonly_safe"] is False
    assert run["admission"]["configured_max_concurrency"] == run["admission"]["effective_max_concurrency"] == 2

    paused = engine.advance_run(state, run["run_id"])
    assert paused["status"] == "awaiting_decision"
    assert paused["pending_decision"]["kind"] == "workspace_handoff_required"
    assert paused["pending_decision"]["options"] == ["abort"]
    with pytest.raises(ValueError, match="formal workspace authorization"):
        engine.decide_run(state, run["run_id"], "approve")
    aborted = engine.decide_run(state, run["run_id"], "abort", engine.DecisionOptions(note="handoff to development"))
    assert aborted["status"] == "aborted"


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


def test_security_path_containment_yaml_aliases_types_credentials_and_efforts(tmp_path: Path):
    state, repo = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    outside = tmp_path / "outside"
    outside.mkdir()
    secret_file = outside / "secret.txt"
    secret_file.write_text("TOP_SECRET_DATA\n", encoding="utf-8")

    # Reject absolute path, traversal, and intermediate symlinked directory in task_file / context_files
    for bad_path in (str(secret_file), "../outside/secret.txt"):
        with pytest.raises(ValueError, match="relative paths"):
            profiles.normalize_config({
                "project": "demo-proj",
                "workflow": "test-training-dag",
                "goal": "check",
                "inputs": {"context_files": [bad_path]},
            })

    symlink_dir = repo / "linked"
    symlink_dir.symlink_to(outside)
    with pytest.raises(ValueError, match="symlinks"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "test-training-dag",
                "goal": "check symlink parent",
                "inputs": {"context_files": ["linked/secret.txt"]},
            },
            options=engine.StartOptions(auto_advance=False),
        )
    # Failed start_run leaves zero orphan run directories
    runs_dir = state.root / "autopilot" / "runs"
    assert not runs_dir.exists() or list(runs_dir.iterdir()) == []

    # Reject YAML aliases/anchors (DoS guard)
    alias_yaml = b"project: demo-proj\nworkflow: test-training-dag\ninputs:\n  extra:\n    a: &x [1, 2]\n    b: [*x, *x]\n"
    with pytest.raises(ValueError, match="aliases"):
        profiles.parse_config_bytes(alias_yaml, ".yaml")

    # Reject non-JSON native YAML/TOML types cleanly as ValueError (never TypeError)
    for raw, suffix in (
        (b"project: demo-proj\nworkflow: test-training-dag\ninputs:\n  extra:\n    d: 2026-12-02\n", ".yaml"),
        (b"project: demo-proj\nworkflow: test-training-dag\ninputs:\n  extra:\n    b: !!binary R0lGODlh\n", ".yaml"),
        (b"project: demo-proj\nworkflow: test-training-dag\ninputs:\n  extra:\n    s: !!set {a: null}\n", ".yaml"),
        (b'project = "demo-proj"\nworkflow = "test-training-dag"\n[inputs.extra]\nd = 2026-12-02\n', ".toml"),
    ):
        with pytest.raises(ValueError, match="non-JSON|finite"):
            profiles.parse_config_bytes(raw, suffix)

    # Credential key rules: catch camelCase, plurals, middle segments, dot notation; allow ML token counts
    for forbidden in ("clientSecret", "my_api_key_v1", "secrets", "api.key", "bearer_token", "token"):
        with pytest.raises(ValueError, match="secret or credential"):
            profiles.normalize_config({
                "project": "demo-proj",
                "workflow": "test-training-dag",
                "inputs": {"extra": {forbidden: "x"}},
            })
    ml_cfg = profiles.normalize_config({
        "project": "demo-proj",
        "workflow": "test-training-dag",
        "routing": {"effort": "max", "review_effort": "ultracode"},
        "inputs": {"extra": {"token_budget": 4096, "token_count": 512, "eos_token": "<eos>"}},
    })
    assert ml_cfg["routing"]["effort"] == "max"
    assert ml_cfg["routing"]["review_effort"] == "ultracode"
    assert ml_cfg["inputs"]["extra"]["token_budget"] == 4096

    # Bidirectional auto_accept conflict and conflicting canonical checkpoint targets
    with pytest.raises(ValueError, match="Conflicting policy"):
        profiles.normalize_config({
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "auto_accept": False,
            "checkpoints": {"final_accept": "auto"},
        })
    with pytest.raises(ValueError, match="Conflicting checkpoint policies"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "test-training-dag",
                "goal": "conflict test",
                "human_gates": ["kernel/assess"],
                "checkpoints": {"root/kernel/assess": "auto"},
            },
            options=engine.StartOptions(auto_advance=False),
        )


def test_fail_closed_verdict_revise_flows_paused_auto_release_budget_and_list_resilience(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    wf = install_training_dag(state, tmp_path, require_flow_map=False)

    # Reviewer omitting verdict must fail closed to unknown & force awaiting_acceptance even when auto_accept=True
    def omitted_verdict_runner(req: dict[str, Any]) -> dict[str, Any]:
        return {"id": f"x-{req['leaf']['short_path']}", "status": "succeeded", "result": {"summary": "done"}}

    run_unknown = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Verify fail-closed reviewer verdict",
            "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=omitted_verdict_runner),
    )
    assert run_unknown["status"] == "awaiting_acceptance"
    assert run_unknown["acceptance_report"]["all_reviews_approved"] is False

    # Revise flows: before-node revise, after-node revise (snapshots partial round & caps max_rounds), paused->auto release
    calls: list[tuple[int, str]] = []

    def ok_runner(req: dict[str, Any]) -> dict[str, Any]:
        calls.append((req["round"], req["leaf"]["short_path"]))
        return {"id": f"r{req['round']}-{len(calls)}", "status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}

    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Test revise & checkpoint unblock",
            "budget": {"wall_seconds": 300, "max_rounds": 2},
            "checkpoints": {
                "flow/map": {"mode": "human", "when": "before"},
                "analysis/profile": {"mode": "human", "when": "after"},
                "kernel/assess": {"mode": "human", "when": "before"},
            },
        },
        options=engine.StartOptions(leaf_runner=ok_runner),
    )
    assert run["pending_decision"]["short_node"] == "flow/map"

    # Revise at before checkpoint injects note and proceeds to pause after analysis/profile
    run = engine.decide_run(
        state,
        run["run_id"],
        "revise",
        engine.DecisionOptions(note="Include memory bandwidth breakdown", leaf_runner=ok_runner),
    )
    assert run["status"] == "awaiting_decision"
    assert run["pending_decision"]["short_node"] == "analysis/profile"
    assert run["pending_decision"]["phase"] == "after"
    assert "revise" in run["pending_decision"]["options"]

    # Revise at after checkpoint snapshots partial round 1, advances to round 2, re-runs analysis/profile, and omits revise at max_rounds=2
    run = engine.decide_run(
        state,
        run["run_id"],
        "revise",
        engine.DecisionOptions(note="Re-profile with batch=8", leaf_runner=ok_runner),
    )
    assert run["round"] == 2
    assert len(run["round_history"]) == 1 and run["round_history"][0]["partial"] is True
    assert run["pending_decision"]["short_node"] == "analysis/profile"
    assert "revise" not in run["pending_decision"]["options"]

    # Approve analysis/profile -> pauses before kernel/assess
    run = engine.decide_run(state, run["run_id"], "approve", engine.DecisionOptions(leaf_runner=ok_runner))
    assert run["pending_decision"]["short_node"] == "kernel/assess"

    # Switching paused node kernel/assess to auto releases the paused checkpoint cleanly
    released = engine.set_checkpoint(state, run["run_id"], "kernel/assess", mode="auto")
    assert released["status"] == "running"
    assert released["pending_decision"] is None
    assert released["checkpoint_changes"][-1]["released_paused_checkpoint"] is True

    final_paused = engine.advance_run(state, run["run_id"], leaf_runner=ok_runner)
    assert final_paused["status"] == "awaiting_acceptance"

    # Wall-seconds budget exhaustion (< 1.0s remaining)
    tick = [1000.0]

    def slow_runner(req: dict[str, Any]) -> dict[str, Any]:
        tick[0] += 9.5
        return {"id": "slow-1", "status": "succeeded", "result": {"summary": "slow", "verdict": "approve"}}

    budget_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Exhaust budget",
            "budget": {"wall_seconds": 10},
        },
        options=engine.StartOptions(leaf_runner=slow_runner, clock=lambda: tick[0]),
    )
    assert budget_run["status"] == "awaiting_decision"
    assert budget_run["pending_decision"]["options"] == ["extend", "abort"]
    assert "budget_exhausted" in (budget_run["stop_reason"] or "")

    # list_runs / list_profiles / list_sessions survive corrupted sibling entries
    bad_run = state.root / "autopilot" / "runs" / "deadbeef1234"
    bad_run.mkdir(parents=True)
    persistence.seed_run(bad_run)
    with state.transaction() as db:
        db.execute("UPDATE autopilot_runs SET document='{' WHERE run_id=?", (bad_run.name,))
    assert len(engine.list_runs(state)) >= 3

    bad_prof = state.root / "autopilot" / "profiles" / "corrupt.json"
    bad_prof.parent.mkdir(parents=True, exist_ok=True)
    bad_prof.write_text("{corrupt", encoding="utf-8")
    assert isinstance(profiles.list_profiles(state), list)

    bad_sess = state.root / "autopilot" / "sessions" / "corrupt.json"
    bad_sess.parent.mkdir(parents=True, exist_ok=True)
    bad_sess.write_text("{corrupt", encoding="utf-8")
    assert isinstance(supervisor.list_sessions(state), list)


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
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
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


def test_r3_allowlist_conflicts_recursion_credentials_caps_and_tui_supervisor_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    state, repo = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")

    # Allowlist rejects verify-evidence, choose-agent, and unknown instance kinds
    for bad_kind in ("verify-evidence", "choose-agent", "custom-future-op"):
        with pytest.raises(ValueError, match="does not support workflow graph constructs"):
            _scheduler.extract_leaves({
                "instances": [
                    {"path": "root", "kind": "workflow", "permissions": {"read": [], "write": [], "shell": False, "network": []}},
                    {"path": "root/gate", "kind": bad_kind, "permissions": {"read": [], "write": [], "shell": False, "network": []}},
                ]
            })

    # human_gates vs checkpoints downgrade conflict rejected; CLI --human-gate overrides aliased profile checkpoint
    with pytest.raises(ValueError, match="Conflicting policy"):
        profiles.normalize_config({
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "human_gates": ["kernel/assess", "final_accept"],
            "checkpoints": {"kernel/assess": "auto"},
        })

    profiles.save_profile(
        state,
        "aliased-auto",
        {
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "checkpoints": {"root/kernel/assess": {"mode": "auto", "when": "before"}},
        },
    )
    overridden = engine.start_run(
        state,
        profile_name="aliased-auto",
        options=engine.StartOptions(goal="Override alias", human_gates=("kernel/assess",), auto_advance=False),
    )
    assert overridden["checkpoints"]["root/kernel/assess"] == {"mode": "human", "when": "before"}

    # Deeply nested YAML/TOML/JSON raise ValueError (never raw RecursionError) + unused YAML anchor rejected
    deep_yaml = b"a: " + b"[" * 1000 + b"]" * 1000 + b"\n"
    deep_toml = b"a = " + b"[" * 1000 + b"]" * 1000 + b"\n"
    deep_json = b"[" * 20_000 + b"]" * 20_000
    for raw, suffix in ((deep_yaml, ".yaml"), (deep_toml, ".toml"), (deep_json, ".json")):
        with pytest.raises(ValueError):
            profiles.parse_config_bytes(raw, suffix)
    with pytest.raises(ValueError, match="aliases and anchors"):
        profiles.parse_config_bytes(b"project: &p demo-proj\nworkflow: test-training-dag\n", ".yaml")

    # Acronym camelCase & plural compound credential keys rejected
    for secret_key in ("APIToken", "HFToken", "IDToken", "HTTPAuthorization", "apiKeys", "api_keys", "access_tokens", "refresh_tokens"):
        with pytest.raises(ValueError, match="secret or credential"):
            profiles.normalize_config({
                "project": "demo-proj",
                "workflow": "test-training-dag",
                "inputs": {"extra": {secret_key: "x"}},
            })

    # Input limits: MAX_EXTRA_BYTES, MAX_TOTAL_CONTEXT_BYTES, task_file containment, missing saved_at skipped in list_profiles
    with pytest.raises(ValueError, match="MAX_EXTRA_BYTES|serialized limit"):
        profiles.normalize_config({
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "inputs": {"extra": {"blob": "x" * (profiles.MAX_EXTRA_BYTES + 10)}},
        })
    with pytest.raises(ValueError, match="relative paths"):
        profiles.normalize_config({
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "inputs": {"task_file": "/etc/passwd"},
        })
    for idx in range(5):
        (repo / f"big_{idx}.txt").write_text("a" * 60_000, encoding="utf-8")
    with pytest.raises(ValueError, match=r"root/.+: context file big_4.txt requires"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "test-training-dag",
                "goal": "too much context",
                "mode": "text-only",
                "inputs": {"context_files": [f"big_{idx}.txt" for idx in range(5)]},
            },
            options=engine.StartOptions(auto_advance=False),
        )

    prof_dir = state.root / "autopilot" / "profiles"
    missing_saved_cfg = profiles.normalize_config({"project": "demo-proj", "workflow": "test-training-dag", "name": "nosaved"})

    (prof_dir / "nosaved.json").write_text(
        json.dumps({
            "schema_version": 1,
            "kind": "autopilot-profile",
            "name": "nosaved",
            "config_sha256": canonical_sha256(missing_saved_cfg),
            "config": missing_saved_cfg,
        }),
        encoding="utf-8",
    )
    assert all(item["name"] != "nosaved" for item in profiles.list_profiles(state))

    # set_checkpoint & stop_run expiry, unapproved final_accept release refusal, final_acceptance revise
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    clock_val = [2_000_000_000.0]

    def clock() -> float:
        return clock_val[0]

    def no_verdict_runner(req: dict[str, Any]) -> dict[str, Any]:
        return {"id": f"nv-{req['leaf']['short_path']}", "status": "succeeded", "result": {"summary": "done"}}

    unapproved = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Test final_accept guards",
            "budget": {"wall_seconds": 300, "max_rounds": 2, "checkpoint_ttl_seconds": 30},
        },
        options=engine.StartOptions(leaf_runner=no_verdict_runner, clock=clock),
    )
    assert unapproved["status"] == "awaiting_acceptance"
    still_paused = engine.set_checkpoint(
        state,
        unapproved["run_id"],
        "final_accept",
        mode="auto",
        options=engine.CheckpointOptions(clock=clock),
    )
    assert still_paused["status"] == "awaiting_acceptance"
    assert still_paused["checkpoint_changes"][-1]["released_paused_checkpoint"] is False

    # Revise at final_acceptance starts round 2 and clears stale acceptance_report before advancing
    revised = engine.decide_run(
        state,
        unapproved["run_id"],
        "revise",
        engine.DecisionOptions(note="Emit explicit review verdict", auto_advance=False, clock=clock),
    )
    assert revised["round"] == 2
    assert revised["acceptance_report"] is None

    # Advance into round 2 acceptance, then expire and verify set_checkpoint & stop_run reject expired run
    r2_paused = engine.advance_run(state, unapproved["run_id"], leaf_runner=no_verdict_runner, clock=clock)
    assert r2_paused["status"] == "awaiting_acceptance"
    clock_val[0] += 35.0
    with pytest.raises(ValueError, match="expired"):
        engine.set_checkpoint(state, unapproved["run_id"], "flow/map", mode="human", options=engine.CheckpointOptions(clock=clock))
    with pytest.raises(ValueError, match="already terminal"):
        engine.stop_run(state, unapproved["run_id"], clock=clock)

    mismatch_dir = state.root / "autopilot" / "runs" / "aaaaaaaaaaaa"
    persistence.seed_run(mismatch_dir, {"run_id": "bbbbbbbbbbbb"})
    with pytest.raises(ValueError, match="Corrupted Autopilot run state"):
        engine.inspect_run(state, "aaaaaaaaaaaa")

    # TUI --yes rollback leaves zero dangling draft; /autopilot does not clobber profile project; corrupt hydration safe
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
    profiles.save_profile(state, "other-prof", {"project": "other-proj", "workflow": "test-training-dag", "goal": "g"})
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


@pytest.fixture
def codex_profile(tmp_path):
    state, _ = _make_project(tmp_path)
    profiles.save_profile(state, "trace", {
        "project": "demo-proj", "workflow": "evidence-report", "mode": "text-only", "goal": "Trace the supplied workload",
        "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                    "allow_provider_switch": True, "backend_reason": "test"},
    })
    return state


@pytest.fixture
def ambient_provider(tmp_path, monkeypatch):
    home = tmp_path / "private-location"
    config = home / ".codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('model_provider = "private-provider"\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    return config


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace task MCP requires Linux")
@pytest.mark.parametrize("api_key", [None, "private-key"])
def test_mixed_workflow_refuses_ignored_codex_provider_before_dispatch(tmp_path, monkeypatch, ambient_provider, api_key):
    from fixtures.review_support import packet_commit, packet_git

    state, repo = _make_project(tmp_path)
    packet_git(repo, "add", ".")
    packet_commit(repo, "Baseline")
    monkeypatch.setenv("CODEX_HOME", str(ambient_provider.parent))
    if api_key is None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENAI_API_KEY", api_key)
    launched = []

    def runner(request):
        launched.append(request["leaf"]["path"])
        return {"status": "failed", "error": "Unexpected dispatch"}

    with pytest.raises(ValueError, match="Restricted Codex") as caught:
        engine.start_run(
            state,
            raw_config={"project": "demo-proj", "workflow": "troubleshoot-loop", "goal": "Trace the failure",
                        "workspace_dir": str(repo)},
            options=engine.StartOptions(leaf_runner=runner),
        )
    assert launched == []
    assert not (state.root / "autopilot" / "runs").exists()
    assert "$CODEX_HOME/config.toml" in str(caught.value)
    assert "private-" not in str(caught.value)


def test_start_refuses_ignored_codex_provider_with_sanitized_guidance(codex_profile, ambient_provider, capsys):
    args = ["--home", str(codex_profile.root), "workflow", "autopilot", "start", "--profile", "trace", "--no-advance"]
    assert cli.main(args) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "~/.codex/config.toml" in output.err and "private-" not in output.err
    assert "--codex-config" in output.err and "routing.codex_config" in output.err
    assert "routing.backend_configs.codex" in output.err and "built-in" in output.err


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub for native dispatch")
@pytest.mark.parametrize("provider", ["custom", "openai"])
def test_start_codex_config_routes_restricted_calls(codex_profile, tmp_path, monkeypatch, ambient_provider, capsys, provider):
    path = tmp_path / "explicit config.toml"
    contents = f'model_provider = "{provider}"\n'
    if provider == "custom":
        contents += ('sandbox_mode = "workspace-write"\n[model_providers.custom]\nname = "Custom"\n'
                     'base_url = "https://example.invalid/v1"\nwire_api = "responses"\n')
    path.write_text(contents, encoding="utf-8")
    argv = tmp_path / "argv.json"
    write_stub_cli(
        tmp_path, "codex",
        "import json, pathlib, sys\nsys.stdin.read()\n"
        f"pathlib.Path({str(argv)!r}).write_text(json.dumps(sys.argv))\n"
        "result = pathlib.Path(sys.argv[sys.argv.index('--output-last-message') + 1])\n"
        f"result.write_text(json.dumps({{'summary': 'Done', 'artifacts': {{'response': {REPORT_RESPONSE!r}}}}}))\n"
        "print(json.dumps({'type': 'turn.completed'}))\n",
    )
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    args = ["--home", str(codex_profile.root), "workflow", "autopilot", "start", "--profile", "trace",
            "--codex-config", str(path), "--auto-accept"]
    assert cli.main(args) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == "completed"
    assert run["config"]["routing"]["codex_config"] == str(path)
    assert profiles.load_profile(codex_profile, "trace")["config"]["routing"]["codex_config"] is None
    command = json.loads(argv.read_text(encoding="utf-8"))
    assert "--ignore-user-config" in command and f'model_provider="{provider}"' in command
    assert "private-provider" not in str(command) and "sandbox_mode" not in str(command)


def test_missing_explicit_provider_rejected_before_dispatch(codex_profile, tmp_path):
    path = tmp_path / "provider.toml"
    path.write_text('model_provider = "custom"')
    with pytest.raises(ValueError, match="model_providers"):
        engine.start_run(codex_profile, raw_config=profiles.load_profile(codex_profile, "trace")["config"],
                         options=engine.StartOptions(codex_config=str(path), leaf_runner=lambda *_: pytest.fail("dispatched")))
    assert not (codex_profile.root / "autopilot" / "runs").exists()


def test_start_codex_config_validates_path_and_conflicting_aliases(codex_profile, tmp_path):
    config = profiles.load_profile(codex_profile, "trace")["config"]
    path = str(tmp_path / "private-missing.toml")
    options = engine.StartOptions(codex_config=path, auto_advance=False)
    with pytest.raises(ValueError, match="Codex configuration") as caught:
        engine.start_run(codex_profile, raw_config=config, options=options)
    assert "private-" not in str(caught.value)
    config["routing"]["backend_configs"] = {"codex": "other.toml"}
    with pytest.raises(ValueError, match="disagree"):
        engine.start_run(codex_profile, raw_config=config, options=options)
    config["routing"]["codex_config"] = "conflict.toml"
    with pytest.raises(ValueError, match="disagree"):
        engine.start_run(codex_profile, raw_config=config, options=engine.StartOptions(codex_config="other.toml"))
    assert not (codex_profile.root / "autopilot" / "runs").exists()


def test_non_codex_workflow_ignores_ambient_provider(tmp_path, ambient_provider):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Trace", "auto_accept": True},
        options=engine.StartOptions(leaf_runner=lambda _: _report_success("Done")),
    )
    assert run["status"] == "completed"
    assert {row["tool"] for row in run["admission"]["routes"]} == {"antigravity-cli"}


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real-subprocess verification")
@pytest.mark.parametrize("provider_changed", [False, True])
def test_native_codex_routing_diagnostic_uses_verified_failure(codex_profile, tmp_path, monkeypatch, provider_changed):
    state = codex_profile
    message = "private failure" if provider_changed else "workspace routing discovery failed"
    write_stub_cli(
        tmp_path, "codex",
        "import json, sys\nsys.stdin.read()\n"
        f"print(json.dumps({{'type': 'turn.failed', 'error': {{'message': {message!r}}}}}))\n"
        "print('private network debug example', file=sys.stderr)\n"
        "raise SystemExit(1)\n",
    )
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    started = engine.start_run(state, profile_name="trace", options=engine.StartOptions(auto_advance=False))
    if provider_changed:
        (tmp_path / "config.toml").write_text('model_provider = "private-provider"\n', encoding="utf-8")
    run = engine.advance_run(state, started["run_id"])
    assert run["status"] == "failed"
    if not provider_changed:
        assert message in run["stop_reason"]
    assert "routing.codex_config" in run["stop_reason"] and "--codex-config" in run["stop_reason"]
    assert "private" not in run["stop_reason"]

    node = run["node_states"]["root/author"]
    target = _outcomes.LeafVerificationTarget(
        "demo-proj", node["last_run_id"], node["last_input_digest"], "implementer",
    )
    assert _outcomes.inspect_verified_leaf_outcome(state, target).summary == node["summary"]
    routing = run_inspection.inspect_run(state, "demo-proj", node["last_run_id"])["run"]["inference_routing"]
    assert bool(routing.get("ambient_custom_provider_ignored")) == provider_changed
    assert "private" not in json.dumps(routing) and str(tmp_path) not in json.dumps(routing)
    if not provider_changed:
        timing = state.root / "runs" / node["last_run_id"] / "stage-timing.json"
        timing.write_bytes(timing.read_bytes() + b"\n")
        assert _outcomes.inspect_verified_leaf_outcome(state, target).summary == "failed"


def test_verified_leaf_failure_keeps_the_specific_agent_error(tmp_path, monkeypatch):
    specific = "Antigravity task-mcp call attempted disallowed step: subagent"
    observed = {
        "run": {"status": "failed", "input_digest": "expected-input", "error": specific},
        "stage_timing": {"state": "available", "available": True, "terminal_error": "startup_failed: event step_update"},
    }
    monkeypatch.setattr(run_inspection, "inspect_run", lambda *args: observed)
    target = _outcomes.LeafVerificationTarget("demo-proj", "original-run", "expected-input", "reviewer")
    outcome = _outcomes.inspect_verified_leaf_outcome(State(tmp_path), target)
    assert outcome.status == "failed"
    assert outcome.error == specific


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real-subprocess verification")
def test_r4_native_subprocess_structured_result_verdict_and_evidence_propagation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    prompt_log = tmp_path / "prompts.jsonl"
    review_counter = tmp_path / "review-count.txt"
    review_mode_file = tmp_path / "review-mode.txt"
    review_mode_file.write_text("approve", encoding="utf-8")
    design_response = "UPSTREAM_EVIDENCE_MARKER_42\n" + "测" * 9000 + "\nFULL_DESIGN_RESPONSE_END\n\n"

    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys
prompt = sys.stdin.read()
target = next(line.split()[2] for line in prompt.splitlines() if line.startswith("Target Leaf: "))
with pathlib.Path({str(prompt_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "codex", "prompt": prompt}}) + "\\n")
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
result = {{
    "summary": "Controlled structured proposal summary",
    "artifacts": {{"response": {{
        "root/flow/map": {_DEMO_FLOW_MAP_RESPONSE!r},
        "root/analysis/design": {design_response!r},
        "root/kernel/assess": "null",
    }}.get(target, "Controlled evidence for " + target)}},
}}
out_path.write_text(json.dumps(result), encoding="utf-8")
print(json.dumps({{"type": "turn.started"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    write_stub_cli(
        bin_dir,
        "claude",
        f"""import json, pathlib, sys
prompt = sys.stdin.read()
with pathlib.Path({str(prompt_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "claude", "prompt": prompt}}) + "\\n")
cnt_path = pathlib.Path({str(review_counter)!r})
count = int(cnt_path.read_text(encoding="utf-8")) + 1 if cnt_path.exists() else 1
cnt_path.write_text(str(count), encoding="utf-8")
mode = pathlib.Path({str(review_mode_file)!r}).read_text(encoding="utf-8").strip()
decision = "request-changes" if (mode == "revise_once" and count == 1) else "approve"
result = {{
    "summary": f"Controlled reviewer verdict={{decision}} (call {{count}})",
    "decision": decision,
    "artifacts": {{"response": f"Review body for decision={{decision}}"}},
}}
print(json.dumps({{"structured_output": result, "is_error": False}}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    cfg = {
        "project": "demo-proj",
        "workflow": "test-training-dag",
        "mode": "text-only", "goal": "Verify real subprocess structured result inspection and evidence handoff",
        "auto_accept": True,
        "budget": {"wall_seconds": 60, "leaf_timeout_seconds": 15, "max_rounds": 2},
        "inputs": {
            "extra": {
                "baseline": {"raw_sha256": _DEMO_BASELINE_SHA},
                "source": {"source_sha256": _DEMO_SOURCE_SHA},
            },
        },
        "routing": {
            "backend": "codex",
            "model": "gpt-6.2-sol",
            "effort": "max",
            "review_backend": "claude-code",
            "review_model": "controlled-reviewer",
            "review_effort": "xhigh",
            "allow_provider_switch": True,
            "backend_reason": "Controlled independent reviewer",
        },
    }
    run = engine.start_run(state, raw_config=cfg)
    assert run["status"] == "completed"
    assert run["acceptance_report"]["all_reviews_approved"] is True
    for leaf in run["leaves"]:
        nstate = run["node_states"][leaf["path"]]
        observed = run_inspection.inspect_run(state, "demo-proj", nstate["last_run_id"])
        assert observed["result"]["available"] is True
        assert nstate["output_sha256"] == observed["result"]["sha256"]
        assert nstate["last_input_digest"] == observed["run"]["input_digest"]
        assert nstate["summary"] == observed["result"]["document"]["summary"]
        assert "result.json" not in nstate["summary"]
    review_state = run["node_states"]["root/measurement/review"]
    assert review_state["verdict"] == "approve"

    logged_prompts = [json.loads(line) for line in prompt_log.read_text(encoding="utf-8").splitlines()]
    assert len(logged_prompts) == 5
    review_prompt = logged_prompts[-1]["prompt"]
    design = run["node_states"]["root/analysis/design"]
    assert design_response in review_prompt
    assert (f"root/analysis/design [run={design['last_run_id']} input_sha256={design['last_input_digest']} "
            f"result_sha256={design['output_sha256']}]" in review_prompt)
    assert "[Response excerpt. Original length " in design["response_excerpt"]
    assert "FULL_DESIGN_RESPONSE_END" not in design["response_excerpt"]
    assert "result.json" not in review_prompt
    assert "Structured Response Unavailable" in review_prompt
    assert "Verified Summary: Controlled structured proposal summary" in review_prompt
    assert "Verified Response (artifacts.response):\nnull" not in review_prompt
    profile_prompt = next(entry["prompt"] for entry in logged_prompts
                          if "Target Leaf: root/analysis/profile" in entry["prompt"])
    assert "FULL_DESIGN_RESPONSE_END" not in profile_prompt
    assert _DEMO_FLOW_MAP_RESPONSE in profile_prompt

    # Round-1 request-changes -> automatic round-2 retry -> approve over real subprocesses
    review_counter.unlink()
    review_mode_file.write_text("revise_once", encoding="utf-8")
    looped = engine.start_run(state, raw_config=cfg)
    assert looped["status"] == "completed"
    assert looped["round"] == 2
    assert looped["acceptance_report"]["all_reviews_approved"] is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backend for original result verification")
@pytest.mark.parametrize("fault", [
    "result-missing", "result-tampered", "result-digest", "input-digest", "record-kind", "response-capacity", "prompt-capacity",
    "backend-prompt-capacity",
])
def test_autopilot_blocks_unusable_upstream_before_reserving_next_attempt(tmp_path, monkeypatch, fault):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capacity = 240_000 if fault == "backend-prompt-capacity" else profiles.DEFAULT_MAX_PROMPT_BYTES
    response_bytes = {"response-capacity": capacity + 1, "prompt-capacity": capacity - 1024,
                      "backend-prompt-capacity": 195_000}.get(fault, 100)
    write_stub_cli(bin_dir, "codex", f"""import json, pathlib, sys
_ = sys.stdin.read()
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
body = "x" * {response_bytes}
out_path.write_text(json.dumps({{"summary": "Original FlowMap summary", "artifacts": {{"response": body}}}}), encoding="utf-8")
print(json.dumps({{"type": "turn.completed"}}))
""")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
    run = engine.start_run(state, raw_config={
        "project": "demo-proj", "workflow": "test-training-dag", "mode": "text-only", "goal": "Verify original upstream evidence",
        "human_gates": ["analysis/design"], "budget": {"max_prompt_bytes": capacity},
    })
    assert run["status"] == "awaiting_decision"
    producer = run["node_states"]["root/flow/map"]
    source_id = producer["last_run_id"]
    original = run_inspection.inspect_run(state, "demo-proj", source_id)
    assert original["result"]["sha256"] == producer["output_sha256"]
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    result = state.root / "runs" / source_id / "result.json"
    if fault == "result-missing":
        result.unlink()
    elif fault == "result-tampered":
        result.write_bytes(result.read_bytes() + b"\n")
    elif fault == "record-kind":
        with state.connect() as db:
            stored = json.loads(db.execute("SELECT document FROM agent_runs WHERE id=?", (source_id,)).fetchone()[0])
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps({**stored, "kind": "other"}), source_id))
    elif fault in ("result-digest", "input-digest"):
        field = "output_sha256" if fault == "result-digest" else "last_input_digest"
        producer[field] = "0" * 64
        _store.save_run_state(run_dir, run)
    before_inputs = set((run_dir / "inputs").iterdir())
    monkeypatch.setattr(agent_runs, "run_input", lambda *args, **kwargs: pytest.fail("Downstream backend dispatched"))
    reason = {
        "response-capacity": "exceeds its.*prompt limit",
        "prompt-capacity": "cannot fit its complete prompt",
        "backend-prompt-capacity": "cannot fit its complete prompt",
    }.get(fault, "cannot verify upstream evidence")
    pattern = f"root/analysis/design.*{reason}.*root/flow/map.*Run {source_id}"
    decision = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"])
    stopped = engine.decide_run(state, run["run_id"], "approve", decision)
    assert stopped["status"] == "failed" and stopped["finished_at"] is not None
    assert re.search(pattern, stopped["stop_reason"])
    if fault == "backend-prompt-capacity":
        assert "Antigravity text-only compiled prompt" in stopped["stop_reason"]
        assert "190,000-byte limit" in stopped["stop_reason"]
    after = engine.inspect_run(state, run["run_id"])
    assert after["node_states"]["root/analysis/design"]["status"] == "failed"
    assert after["node_states"]["root/analysis/design"]["attempts"] == 0
    assert after["in_flight_leaves"] == [] and set((run_dir / "inputs").iterdir()) == before_inputs


@pytest.fixture
def release_native_stop(monkeypatch):
    """Let the native backend observe STOP only after the operator receives its acknowledgement."""
    release = threading.Event()
    run_input = agent_runs.run_input

    def run_with_gated_stop(*args, stop_requested, **kwargs):
        def acknowledged_stop():
            return release.is_set() and stop_requested()

        return run_input(*args, stop_requested=acknowledged_stop, **kwargs)

    monkeypatch.setattr(agent_runs, "run_input", run_with_gated_stop)
    yield release
    release.set()


@pytest.mark.skipif(os.name == "nt", reason="POSIX live process cancellation")
@pytest.mark.parametrize("number", [True, 1.0])
def test_live_stop_with_corrupt_round(tmp_path, monkeypatch, release_native_stop, number):
    from concurrent.futures import ThreadPoolExecutor

    from ergora.autopilot.state import _rounds

    state, _ = _make_project(tmp_path, "ap-proj")
    started = tmp_path / "pid"
    write_stub_cli(tmp_path, "codex", f"""import os, pathlib, sys, time
sys.stdin.read()
pathlib.Path({str(started)!r}).write_text(str(os.getpid()))
time.sleep(60)
""")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
    config = {"project": "ap-proj", "workflow": "evidence-report", "goal": "Check live STOP", "mode": "text-only",
              "budget": {"wall_seconds": 60, "inactivity_timeout_seconds": 30},
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                          "allow_provider_switch": True, "backend_reason": "test"}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    run_id = run["run_id"]
    directory = _store.run_dir(state, run_id)
    with ThreadPoolExecutor(max_workers=1) as pool:
        driver = pool.submit(engine.advance_run, state, run_id)
        try:
            deadline = time.monotonic() + 15
            while not (started.exists() and started.read_text()):
                assert time.monotonic() < deadline and not driver.done()
                time.sleep(0.025)
            pid = int(started.read_text())
            doc = persistence.mutate_run(state, run_id, lambda row: row.update(round=number))
            assert doc["status"] == "running"
            for operation in (_store.load_run_state, engine.advance_run):
                with pytest.raises(ValueError, match="Invalid autopilot run round"):
                    operation(state, run_id)
            with pytest.raises(_rounds.RoundHistoryError, match="Invalid autopilot run round"):
                engine.stop_run(state, run_id, reason="Cancel live reviewer")
            assert persistence.events(directory)[-1]["event"] == "stop_requested"
            os.kill(pid, 0)
        finally:
            release_native_stop.set()
        with pytest.raises(ValueError, match="Invalid autopilot run round"):
            driver.result(timeout=15)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert run_inspection.inspect_run(state, "ap-proj", doc["in_flight"]["agent_run_id"])["run"]["status"] == "cancelled"


@pytest.mark.skipif(os.name == "nt", reason="POSIX subprocess control & lost-parent recovery verification")
def test_r4_live_stop_midflight_checkpoint_lost_parent_and_p2_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release_native_stop,
):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    bin_dir = tmp_path / "ctrl-bin"
    bin_dir.mkdir()
    starts_file = tmp_path / "starts.txt"
    finishes_file = tmp_path / "finishes.txt"
    release_file = tmp_path / "release-leaf"
    mode_file = tmp_path / "stub-mode.txt"

    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, os, pathlib, sys, time
with pathlib.Path({str(starts_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
_ = sys.stdin.read()
mode = pathlib.Path({str(mode_file)!r}).read_text(encoding="utf-8").strip()
if mode == "stop":
    time.sleep(120)
    with pathlib.Path({str(finishes_file)!r}).open("a", encoding="utf-8") as fh:
        fh.write(f"{{os.getpid()}}\\n")
    raise SystemExit(7)
def wait_for_release():
    # The recovery leaf can outlive its driver. Bound its lifetime if the test also exits.
    deadline = time.monotonic() + 60
    while not pathlib.Path({str(release_file)!r}).exists():
        if time.monotonic() >= deadline:
            raise SystemExit("Test did not release the native leaf")
        time.sleep(0.025)
if mode == "recover":
    wait_for_release()
    with pathlib.Path({str(finishes_file)!r}).open("a", encoding="utf-8") as fh:
        fh.write(f"{{os.getpid()}}\\n")
    raise SystemExit(7)
if mode == "checkpoint":
    count = len(pathlib.Path({str(starts_file)!r}).read_text(encoding="utf-8").splitlines())
    if count == 1:
        wait_for_release()
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
out_path.write_text(json.dumps({{"summary": "Controlled leaf ok", "artifacts": {{"response": "Body ok"}}}}), encoding="utf-8")
print(json.dumps({{"type": "turn.started"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    write_stub_cli(
        bin_dir,
        "claude",
        """import json, sys
_ = sys.stdin.read()
print(json.dumps({"structured_output": {"summary": "Approved", "decision": "approve", "artifacts": {"response": "ok"}}, "is_error": False}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    base_cfg = {
        "project": "demo-proj",
        "workflow": "test-training-dag",
        "mode": "text-only", "goal": "Control plane live test",
        "budget": {"wall_seconds": 120, "leaf_timeout_seconds": 60, "max_rounds": 1},
        "routing": {
            "backend": "codex",
            "model": "gpt-6.2-sol",
            "review_backend": "claude-code",
            "review_model": "controlled-reviewer",
            "effort": "max",
            "review_effort": "xhigh",
            "allow_provider_switch": True,
            "backend_reason": "Controlled reviewer",
        },
    }

    def wait_starts(expected: int, timeout_s: float = 30.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if starts_file.exists() and len(starts_file.read_text(encoding="utf-8").splitlines()) >= expected:
                return
            time.sleep(0.025)
        raise AssertionError(f"Expected {expected} backend starts within {timeout_s}s")

    # 1) Live STOP while subprocess is running returns immediately, kills child, and blocks re-advance
    mode_file.write_text("stop", encoding="utf-8")
    run_stop = engine.start_run(state, raw_config=base_cfg, options=engine.StartOptions(auto_advance=False))
    adv_result: dict[str, Any] = {}

    def run_adv(rid: str) -> None:
        adv_result["run"] = engine.advance_run(state, rid)

    t_stop = threading.Thread(target=run_adv, args=(run_stop["run_id"],), daemon=True)
    t_stop.start()
    wait_starts(1)
    stopped_ack = engine.stop_run(state, run_stop["run_id"], reason="Controlled live STOP")
    assert stopped_ack["status"] == "stopping"
    assert t_stop.is_alive()
    pid = int(starts_file.read_text(encoding="utf-8"))
    os.kill(pid, 0)
    release_native_stop.set()
    t_stop.join(timeout=30.0)
    assert not t_stop.is_alive()
    native_id = stopped_ack["in_flight"]["agent_run_id"]
    assert run_inspection.inspect_run(state, "demo-proj", native_id)["run"]["status"] == "cancelled"
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not finishes_file.exists()
    final_stop = engine.inspect_run(state, run_stop["run_id"])
    assert final_stop["status"] == "stopped"
    assert final_stop["stop_reason"] == "Controlled live STOP"
    assert engine.advance_run(state, run_stop["run_id"])["status"] == "stopped"
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 1

    # 2) Mid-flight checkpoint insertion while leaf 1 is live returns immediately and pauses before analysis/design
    starts_file.unlink()
    mode_file.write_text("checkpoint", encoding="utf-8")
    run_cp = engine.start_run(state, raw_config=base_cfg, options=engine.StartOptions(auto_advance=False))
    t_cp = threading.Thread(target=run_adv, args=(run_cp["run_id"],), daemon=True)
    t_cp.start()
    wait_starts(1)
    cp_ack = engine.set_checkpoint(
        state,
        run_cp["run_id"],
        "analysis/design",
        mode="human",
        options=engine.CheckpointOptions(when="before"),
    )
    release_file.touch()
    assert cp_ack["checkpoint_changes"][-1]["run_id"] == run_cp["run_id"]
    assert cp_ack["checkpoint_changes"][-1]["manifest_digest"] == run_cp["manifest_digest"]
    t_cp.join(timeout=30.0)
    assert not t_cp.is_alive()
    paused_cp = engine.inspect_run(state, run_cp["run_id"])
    assert paused_cp["status"] == "awaiting_decision"
    assert paused_cp["pending_decision"]["node"] == "root/analysis/design"
    design_index = [leaf["path"] for leaf in paused_cp["leaves"]].index("root/analysis/design")
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == design_index

    # 3) Lost-parent recovery: SIGKILL advancing CLI subprocess -> dispatched identity preserved, ZERO second spawn
    starts_file.unlink()
    if finishes_file.exists():
        finishes_file.unlink()
    release_file.unlink()
    mode_file.write_text("recover", encoding="utf-8")
    run_rec = engine.start_run(state, raw_config=base_cfg, options=engine.StartOptions(auto_advance=False))
    child_env = os.environ | {"PYTHONPATH": str(IMPORT_ROOT)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "ergora", "--home", str(state.root), "workflow", "autopilot", "advance", run_rec["run_id"]],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_starts(1)
    finally:
        proc.kill()
        proc.wait(timeout=30)
        if sys.platform != "linux":
            release_file.touch()
    if sys.platform == "linux":
        # Per-attempt Linux subreaper installs PR_SET_PDEATHSIG(SIGTERM) so
        # SIGKILLing the parent CLI cleans up the orphaned leaf instead of leaking it.
        orphan_pid = int(starts_file.read_text(encoding="utf-8").splitlines()[0])
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            try:
                os.kill(orphan_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.025)
        with pytest.raises(ProcessLookupError):
            os.kill(orphan_pid, 0)
        assert not finishes_file.exists()
    else:
        deadline = time.monotonic() + 30.0
        while not finishes_file.exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        assert finishes_file.exists()
    pre_rec = engine.inspect_run(state, run_rec["run_id"])
    assert pre_rec["node_states"]["root/flow/map"]["status"] == "dispatched"
    orig_agent_run_id = pre_rec["node_states"]["root/flow/map"]["last_run_id"]
    assert isinstance(orig_agent_run_id, str) and orig_agent_run_id
    assert isinstance(pre_rec["node_states"]["root/flow/map"]["last_input_digest"], str)
    assert pre_rec["in_flight"]["agent_run_id"] == orig_agent_run_id

    reconciled = engine.advance_run(state, run_rec["run_id"])
    assert reconciled["status"] == "needs_reconciliation"
    assert reconciled["reconciliation"]["agent_run_id"] == orig_agent_run_id
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 1
    # Re-advancing again still refuses to blindly spawn a second backend process
    reconciled_again = engine.advance_run(state, run_rec["run_id"])
    assert reconciled_again["status"] == "needs_reconciliation"
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 1



def test_workspace_leaf_and_inactive_tui_keep_their_gates(tmp_path):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    called_non_ro = [False]

    def should_not_run(_req: dict[str, Any]) -> dict[str, Any]:
        called_non_ro[0] = True
        return {"status": "succeeded", "result": {"summary": "nope"}}

    ro_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "non-ro check"},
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX file lock & real subprocess verification")
def test_r5_stop_exit_window_supervisor_live_start_tamper_promotion_and_after_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")

    # 1) stop_run on a parked status even while .advance.lock is still held must finalize "stopped" (never strand "stopping")
    parked = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "goal": "Stop exit window check",
            "human_gates": ["flow/map"],
        },
    )
    assert parked["status"] == "awaiting_decision"
    parked_dir = state.root / "autopilot" / "runs" / parked["run_id"]
    with _store.advance_lock(parked_dir):
        stopped = engine.stop_run(state, parked["run_id"], reason="Window stop")
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == "Window stop"

    # 2) Supervisor "start" persists active_run_id BEFORE advancing so concurrent "stop" hits the NEW run
    prev_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "Previous run"},
        options=engine.StartOptions(auto_advance=False),
    )
    profiles.save_profile(
        state,
        "live-sup-prof",
        {"project": "demo-proj", "workflow": "test-training-dag", "goal": "Live supervisor stop"},
    )
    sess = supervisor.open_session(
        state,
        supervisor.OpenSessionOptions(session_id="live-sup", profile_name="live-sup-prof", run_id=prev_run["run_id"]),
    )
    started_evt = threading.Event()

    def slow_custom_runner(req: dict[str, Any]) -> dict[str, Any]:
        started_evt.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if req["stop_requested"]():
                return {"status": "cancelled", "error": "cancelled by live supervisor stop"}
            time.sleep(0.02)
        return {"status": "succeeded", "result": {"summary": "too slow", "verdict": "approve"}}

    start_holder: dict[str, Any] = {}

    def run_sup_start() -> None:
        start_holder["turn"] = supervisor.handle_message(
            state,
            sess["session_id"],
            "start Live concurrent stop target",
            supervisor.TurnContext(leaf_runner=slow_custom_runner),
        )

    t_sup = threading.Thread(target=run_sup_start, daemon=True)
    t_sup.start()
    # Admission installs definitions before entering the runner. The stop
    # deadline below starts only once the runner has signalled readiness.
    assert started_evt.wait(timeout=30.0)
    stop_turn = supervisor.handle_message(state, sess["session_id"], "stop Halted from supervisor")
    assert stop_turn["run_id"] != prev_run["run_id"]
    assert stop_turn["run_status"] in ("stopping", "stopped")
    t_sup.join(timeout=5.0)
    assert not t_sup.is_alive()
    assert engine.inspect_run(state, prev_run["run_id"])["status"] == "running"
    assert engine.inspect_run(state, stop_turn["run_id"])["status"] == "stopped"

    # 3) Live set_checkpoint(when="after") on currently dispatched leaf pauses right after that leaf finishes
    after_evt = threading.Event()
    release_evt = threading.Event()
    called_nodes: list[str] = []

    def gating_runner(req: dict[str, Any]) -> dict[str, Any]:
        called_nodes.append(req["leaf"]["short_path"])
        if req["leaf"]["short_path"] == "flow/map":
            after_evt.set()
            release_evt.wait(timeout=5.0)
        return {"status": "succeeded", "result": {"summary": "x" * 12_000, "verdict": "approve"}}

    after_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "After gate live"},
        options=engine.StartOptions(auto_advance=False),
    )
    t_after = threading.Thread(
        target=engine.advance_run,
        args=(state, after_run["run_id"]),
        kwargs={"leaf_runner": gating_runner},
        daemon=True,
    )
    t_after.start()
    assert after_evt.wait(timeout=5.0)
    cp_after = engine.set_checkpoint(
        state,
        after_run["run_id"],
        "flow/map",
        mode="human",
        options=engine.CheckpointOptions(when="after"),
    )
    assert cp_after["checkpoint_changes"][-1]["applies_to"] == "current_round"
    release_evt.set()
    t_after.join(timeout=5.0)
    assert not t_after.is_alive()
    paused_after = engine.inspect_run(state, after_run["run_id"])
    assert paused_after["status"] == "awaiting_decision"
    assert paused_after["pending_decision"]["node"] == "root/flow/map"
    assert paused_after["pending_decision"]["phase"] == "after"
    assert called_nodes == ["flow/map"]
    # Oversized summary is cleanly capped at MAX_SUMMARY_CHARS
    assert len(paused_after["node_states"]["root/flow/map"]["summary"]) == engine.MAX_SUMMARY_CHARS

    promo_dir = _check_original_result_reconciliation(state, tmp_path, monkeypatch)
    _check_driver_stop_cleanup(state, monkeypatch)
    _check_superseded_supervisor_start(state, tmp_path)
    _check_stop_after_result_recovery(state, promo_dir, monkeypatch)


def _interrupt_after_booking(ctx, run_id, first_path):
    booked = []
    reserve = _scheduler._RoundWindow.reserve

    def cut(window, ready):
        batch = reserve(window, ready)
        if batch.tickets and batch.tickets[0].path == first_path:
            booked.extend(ticket.payload for ticket in batch.tickets)
            raise InterruptedError("driver lost after booking")
        return batch

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_scheduler._RoundWindow, "reserve", cut)
        with pytest.raises(InterruptedError, match="driver lost after booking"):
            _scheduler.drive_run(ctx, run_id)
    return booked


def _check_original_result_reconciliation(state, tmp_path, monkeypatch):
    bin_dir = tmp_path / "promo-bin"
    bin_dir.mkdir()
    starts_log = tmp_path / "promo-starts.txt"
    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys
with pathlib.Path({str(starts_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write("1\\n")
_ = sys.stdin.read()
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
out_path.write_text(json.dumps({{"summary": "Original promoted summary", "artifacts": {{"response": "Real body"}}}}), encoding="utf-8")
print(json.dumps({{"type": "turn.started"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    # Create a real completed agent run for leaf 0, then simulate lost parent BEFORE autopilot committed it
    promo_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "mode": "text-only", "goal": "Lost parent verified promotion",
            "human_gates": ["analysis/design"],
            "budget": {"wall_seconds": 60, "leaf_timeout_seconds": 15, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    promo_dir = state.root / "autopilot" / "runs" / promo_run["run_id"]
    ctx = _types.ExecContext(state, promo_dir)
    ticket, = _interrupt_after_booking(ctx, promo_run["run_id"], "root/flow/map")
    raw_res = agent_runs.run_input(
        state,
        "demo-proj",
        ticket.input_dir,
        timeout=15,
        backend="codex",
        model="gpt-6.2-sol",
        mode="text-only",
        input_digest=ticket.input_digest,
        run_id=ticket.agent_run_id,
    )
    assert raw_res["status"] == "succeeded"
    assert len(starts_log.read_text(encoding="utf-8").splitlines()) == 1
    # Tamper result.json -> inspect_run detects SHA mismatch -> advance holds needs_reconciliation with 0 new spawns
    res_file = Path(raw_res["result"])
    orig_bytes = res_file.read_bytes()
    res_file.write_text('{"summary":"tampered"}', encoding="utf-8")
    tampered = engine.advance_run(state, promo_run["run_id"])
    assert tampered["status"] == "needs_reconciliation"
    assert len(starts_log.read_text(encoding="utf-8").splitlines()) == 1
    # Restore exact verified result.json -> advance promotes original attempt WITHOUT re-spawning leaf 0, pauses at leaf 1 gate
    res_file.write_bytes(orig_bytes)
    promoted = engine.advance_run(state, promo_run["run_id"])
    assert promoted["status"] == "awaiting_decision"
    assert promoted["pending_decision"]["node"] == "root/analysis/design"
    assert promoted["node_states"]["root/flow/map"]["status"] == "completed"
    assert promoted["node_states"]["root/flow/map"]["summary"] == "Original promoted summary"
    assert len(starts_log.read_text(encoding="utf-8").splitlines()) == 1

    # Direct stop_run after lost parent preserves unreconciled_agent_run_id observability
    orphan_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "Orphan direct stop"},
        options=engine.StartOptions(auto_advance=False),
    )
    orphan_dir = state.root / "autopilot" / "runs" / orphan_run["run_id"]
    orphan_ticket, = _interrupt_after_booking(_types.ExecContext(state, orphan_dir), orphan_run["run_id"], "root/flow/map")
    stopped_orphan = engine.stop_run(state, orphan_run["run_id"], reason="Direct operator stop")
    assert stopped_orphan["status"] == "stopped"
    assert stopped_orphan["reconciliation"]["agent_run_id"] == orphan_ticket.agent_run_id
    orphan_events = persistence.events(orphan_dir)
    assert any(
        ev["event"] == "run_stopped" and ev["details"].get("unreconciled_agent_run_id") == orphan_ticket.agent_run_id
        for ev in orphan_events
    )

    return promo_dir


def _check_driver_stop_cleanup(state, monkeypatch):
    abort_evt = threading.Event()
    abort_go = threading.Event()

    def raising_runner(_req: dict[str, Any]) -> dict[str, Any]:
        abort_evt.set()
        abort_go.wait(timeout=5.0)
        raise KeyError("simulated uncaught BaseException mid-leaf")

    abort_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "Abort mid-leaf"},
        options=engine.StartOptions(auto_advance=False),
    )
    abort_err: list[BaseException] = []

    def run_abort() -> None:
        try:
            engine.advance_run(state, abort_run["run_id"], leaf_runner=raising_runner)
        except BaseException as exc:
            abort_err.append(exc)

    t_abort = threading.Thread(target=run_abort, daemon=True)
    t_abort.start()
    assert abort_evt.wait(timeout=5.0)
    assert engine.stop_run(state, abort_run["run_id"], reason="Stop before abort")["status"] == "stopping"
    abort_go.set()
    t_abort.join(timeout=5.0)
    assert not t_abort.is_alive() and len(abort_err) == 1 and isinstance(abort_err[0], KeyError)
    finalized_abort = engine.inspect_run(state, abort_run["run_id"])
    assert finalized_abort["status"] == "stopped"
    assert finalized_abort["reconciliation"] is not None

    # in_flight=None abort & normal-exit stopping cleanup (e.g. concurrent set_checkpoint(auto) + stop_run before .advance.lock release)
    abort_none = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "Abort no in-flight"},
        options=engine.StartOptions(auto_advance=False),
    )
    abort_none_dir = state.root / "autopilot" / "runs" / abort_none["run_id"]
    with _store.advance_lock(abort_none_dir):
        assert engine.stop_run(state, abort_none["run_id"], reason="Stop before prep abort")["status"] == "stopping"
    _scheduler.finalize_stopping_if_idle(_types.ExecContext(state, abort_none_dir), abort_none["run_id"])
    assert engine.inspect_run(state, abort_none["run_id"])["status"] == "stopped"

    # Normal-exit window: set_checkpoint(auto) + stop_run interleaving while .advance.lock is still held resolves cleanly in drive_run finally
    norm_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "goal": "Normal exit stop window",
            "human_gates": ["flow/map"],
        },
        options=engine.StartOptions(auto_advance=False),
    )
    finish = _scheduler._finish_round_execution

    def interleaving_finish(ctx, rid, window, result):
        keep_going, state_doc = finish(ctx, rid, window, result)
        if rid == norm_run["run_id"] and state_doc["status"] == "awaiting_decision":
            engine.set_checkpoint(state, rid, "flow/map", mode="auto")
            assert engine.stop_run(state, rid, reason="Normal-exit race stop")["status"] == "stopping"
        return keep_going, state_doc

    with monkeypatch.context() as patch:
        patch.setattr(_scheduler, "_finish_round_execution", interleaving_finish)
        engine.advance_run(state, norm_run["run_id"])
    assert engine.inspect_run(state, norm_run["run_id"])["status"] == "stopped"


def _check_superseded_supervisor_start(state, tmp_path):
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    profiles.save_profile(
        state,
        "prof-p2",
        {"project": "demo-proj", "workflow": wf, "goal": "Profile P2 goal"},
    )
    sess2 = supervisor.open_session(
        state,
        supervisor.OpenSessionOptions(session_id="no-clobber-sess", profile_name="live-sup-prof"),
    )
    r1_started = threading.Event()
    r1_release = threading.Event()

    def r1_runner(_req: dict[str, Any]) -> dict[str, Any]:
        r1_started.set()
        # Keep the first turn parked through admission and execution of the
        # replacement run, even on a slow filesystem.
        if not r1_release.wait(timeout=180.0):
            raise TimeoutError("Replacement supervisor turn did not release its predecessor")
        return {"status": "cancelled", "error": "r1 stopped"}

    t_r1 = threading.Thread(
        target=supervisor.handle_message,
        args=(state, sess2["session_id"], "start Task R1", supervisor.TurnContext(leaf_runner=r1_runner)),
        daemon=True,
    )
    t_r1.start()
    assert r1_started.wait(timeout=30.0)
    r1_id = supervisor.load_session(state, sess2["session_id"])["active_run_id"]
    assert r1_id is not None
    supervisor.handle_message(state, sess2["session_id"], "stop Halting R1")
    supervisor.handle_message(state, sess2["session_id"], "use profile prof-p2")
    r2_turn = supervisor.handle_message(
        state,
        sess2["session_id"],
        "start Task R2",
        supervisor.TurnContext(
            leaf_runner=lambda _req: {"status": "succeeded", "result": {"summary": "r2 ok", "verdict": "approve"}}
        ),
    )
    r2_id = r2_turn["run_id"]
    assert r2_id != r1_id
    assert t_r1.is_alive()
    r1_release.set()
    t_r1.join(timeout=5.0)
    assert not t_r1.is_alive()
    after_session = supervisor.load_session(state, sess2["session_id"])
    assert after_session["active_run_id"] == r2_id
    assert after_session["profile_name"] == "prof-p2"


def _check_stop_after_result_recovery(state, promo_dir, monkeypatch):
    res_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "mode": "text-only", "goal": "Resolved stop clears reconciliation",
            "budget": {"wall_seconds": 60, "leaf_timeout_seconds": 15, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    res_dir = state.root / "autopilot" / "runs" / res_run["run_id"]
    res_ticket, = _interrupt_after_booking(_types.ExecContext(state, res_dir), res_run["run_id"], "root/flow/map")
    raw_ok = agent_runs.run_input(
        state,
        "demo-proj",
        res_ticket.input_dir,
        timeout=15,
        backend="codex",
        model="gpt-6.2-sol",
        mode="text-only",
        input_digest=res_ticket.input_digest,
        run_id=res_ticket.agent_run_id,
    )
    ok_file = Path(raw_ok["result"])
    saved_ok = ok_file.read_bytes()
    ok_file.write_text('{"summary":"bad"}', encoding="utf-8")
    assert engine.advance_run(state, res_run["run_id"])["status"] == "needs_reconciliation"
    ok_file.write_bytes(saved_ok)
    clean_stop = engine.stop_run(state, res_run["run_id"], reason="Operator closed after verifying result")
    assert clean_stop["status"] == "stopped"
    assert clean_stop["reconciliation"] is None
    assert clean_stop["node_states"]["root/flow/map"]["status"] == "completed"

    json_fallback_summary, _, _ = _agent_receipts.extract_dict_fields({"payload": "z" * (engine.MAX_SUMMARY_CHARS + 500)})
    assert len(json_fallback_summary) == engine.MAX_SUMMARY_CHARS
    custom_out = _outcomes.outcome_from_custom_runner({"status": "succeeded", "summary": "q" * (engine.MAX_SUMMARY_CHARS + 200)}, "analyst")
    assert len(custom_out.summary) == engine.MAX_SUMMARY_CHARS

    monkeypatch.setattr(agent_runs, "run_input", lambda *_args, **_kwargs: {"status": "unknown", "error": "indeterminate"})
    non_term_out, _ = _invocation.execute_dispatch_unlocked(_types.ExecContext(state, promo_dir), res_ticket)
    assert non_term_out.needs_reconciliation is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX subprocess inactivity and cancellation verification")
def test_inactivity_vs_hard_timeout_and_live_stop_three_way_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release_native_stop,
):
    state, _ = _make_project(tmp_path, "ap-proj")
    bin_dir = tmp_path / "timeout-bin"
    bin_dir.mkdir()
    mode_file = tmp_path / "behavior.txt"
    started_file = tmp_path / "started.txt"
    after_sleep_file = tmp_path / "after-sleep.txt"

    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, os, pathlib, sys, time
_ = sys.stdin.read()
mode = pathlib.Path({str(mode_file)!r}).read_text(encoding="utf-8").strip()
with pathlib.Path({str(started_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
if mode == "continuous":
    # Emit continuous output for 1.8s (> 1s inactivity_timeout_seconds) without exceeding wall_seconds
    for idx in range(7):
        print(json.dumps({{"type": "item.progress", "tick": idx}}), flush=True)
        time.sleep(0.25)
elif mode == "silent":
    time.sleep(15)
    pathlib.Path({str(after_sleep_file)!r}).write_text("reached", encoding="utf-8")
    raise SystemExit(9)
elif mode == "stop":
    time.sleep(120)
    pathlib.Path({str(after_sleep_file)!r}).write_text("reached", encoding="utf-8")
    raise SystemExit(9)
elif mode == "hard_cap":
    for idx in range(15):
        print(json.dumps({{"type": "item.progress", "tick": idx}}), flush=True)
        time.sleep(0.2)
out_path.write_text(
    json.dumps({{"summary": "Continuous leaf finished", "artifacts": {{"response": {REPORT_RESPONSE!r}}}}}),
    encoding="utf-8",
)
print(json.dumps({{"type": "turn.completed"}}), flush=True)
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    # Pure unit check: wall_seconds > 3600 with unset leaf_timeout_seconds stays timeout=None (never trips 3600s limit)
    assert _tickets.compute_leaf_timeouts(
        {"wall_seconds": 7200, "inactivity_timeout_seconds": 600, "leaf_timeout_seconds": None},
        7200.0,
    ) == (None, 7200.0, 600)

    # 1) Continuous output past inactivity_timeout_seconds=1 completes successfully (not killed as hard timeout!)
    mode_file.write_text("continuous", encoding="utf-8")
    run_ok = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "evidence-report",
            "mode": "text-only", "goal": "Prove continuous output survives past inactivity_timeout_seconds",
            "auto_accept": True,
            "budget": {"wall_seconds": 30, "inactivity_timeout_seconds": 1, "max_rounds": 1},
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "test"},
        },
    )
    assert run_ok["status"] == "completed"
    assert run_ok["acceptance_report"]["all_reviews_approved"] is False
    assert run_ok["config"]["budget"]["leaf_timeout_seconds"] is None
    assert run_ok["config"]["budget"]["inactivity_timeout_seconds"] == 1
    leaf_state_ok = run_ok["node_states"]["root/author"]
    assert leaf_state_ok["status"] == "completed"
    assert leaf_state_ok["timeout_reason"] is None
    observed_ok = run_inspection.inspect_run(state, "ap-proj", leaf_state_ok["last_run_id"])
    assert observed_ok["run"]["status"] == "succeeded"
    assert observed_ok["run"]["inactivity_timeout"] == 1

    # 2) Silent/hung leaf exceeds inactivity_timeout_seconds=1 and fails cleanly with inactivity timeout receipt
    mode_file.write_text("silent", encoding="utf-8")
    run_silent = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "evidence-report",
            "mode": "text-only", "goal": "Prove silent leaf triggers inactivity timeout",
            "budget": {"wall_seconds": 30, "inactivity_timeout_seconds": 1, "max_rounds": 1},
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "test"},
        },
    )
    assert not after_sleep_file.exists()
    assert run_silent["status"] == "failed"
    assert "inactivity" in (run_silent["stop_reason"] or "")
    leaf_state_silent = run_silent["node_states"]["root/author"]
    assert leaf_state_silent["status"] == "failed"
    assert leaf_state_silent["timeout_reason"] == "inactivity"
    observed_silent = run_inspection.inspect_run(state, "ap-proj", leaf_state_silent["last_run_id"])
    assert observed_silent["run"]["status"] == "timed_out"
    assert observed_silent["run"]["timeout_reason"] == "inactivity"
    silent_events = engine.read_run_events(state, run_silent["run_id"])["events"]
    assert any(
        ev["event"] == "leaf_failed"
        and ev["details"].get("status") == "timed_out"
        and ev["details"].get("timeout_reason") == "inactivity"
        for ev in silent_events
    )

    # 3) Live stop_run cancels an in-flight leaf immediately without waiting for inactivity or wall timeout
    started_file.unlink()
    mode_file.write_text("stop", encoding="utf-8")
    run_stop = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "evidence-report",
            "mode": "text-only", "goal": "Prove live STOP cancels immediately",
            "budget": {"wall_seconds": 60, "inactivity_timeout_seconds": 30, "max_rounds": 1},
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "test"},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    t_adv = threading.Thread(target=engine.advance_run, args=(state, run_stop["run_id"]), daemon=True)
    t_adv.start()
    wait_deadline = time.monotonic() + 30.0
    while time.monotonic() < wait_deadline:
        if started_file.exists() and started_file.read_text(encoding="utf-8").strip():
            break
        time.sleep(0.025)
    else:
        pytest.fail("Native leaf did not publish its PID")
    ack = engine.stop_run(state, run_stop["run_id"], reason="Immediate operator halt")
    assert ack["status"] == "stopping"
    assert t_adv.is_alive()
    pid = int(started_file.read_text(encoding="utf-8"))
    os.kill(pid, 0)
    release_native_stop.set()
    t_adv.join(timeout=30.0)
    assert not t_adv.is_alive()
    assert not after_sleep_file.exists()
    native_id = ack["in_flight"]["agent_run_id"]
    assert run_inspection.inspect_run(state, "ap-proj", native_id)["run"]["status"] == "cancelled"
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    final_stop = engine.inspect_run(state, run_stop["run_id"])
    assert final_stop["status"] == "stopped"
    assert final_stop["stop_reason"] == "Immediate operator halt"

    # 4) Backward-compatible explicit leaf_timeout_seconds still enforces a per-leaf hard wall cap
    mode_file.write_text("hard_cap", encoding="utf-8")
    run_cap = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "evidence-report",
            "mode": "text-only", "goal": "Honor explicit leaf_timeout_seconds hard cap",
            "budget": {
                "wall_seconds": 30,
                "inactivity_timeout_seconds": 10,
                "leaf_timeout_seconds": 1,
                "max_rounds": 1,
            },
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "test"},
        },
    )
    assert run_cap["status"] == "failed"
    assert run_cap["node_states"]["root/author"]["timeout_reason"] == "leaf_timeout"


def test_bounded_parallel_dag_execution_and_concurrency_cap(tmp_path: Path):
    state, _ = _make_project(tmp_path, "ap-proj")
    wf = install_training_dag(state, tmp_path, require_flow_map=False)

    design_started = threading.Event()
    profile_started = threading.Event()
    phases: list[tuple[str, str]] = []
    phase_lock = threading.Lock()
    active_count = [0]
    max_active = [0]

    def parallel_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        with phase_lock:
            phases.append((short, "start"))
            active_count[0] += 1
            max_active[0] = max(max_active[0], active_count[0])
        try:
            if short == "analysis/design":
                design_started.set()
                assert profile_started.wait(timeout=30)
            elif short == "analysis/profile":
                profile_started.set()
                assert design_started.wait(timeout=30)
            return {
                "status": "succeeded",
                "result": {"summary": f"done {short}", "verdict": "approve"},
            }
        finally:
            with phase_lock:
                phases.append((short, "finish"))
                active_count[0] -= 1

    run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "goal": "Verify bounded parallel DAG execution",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=parallel_runner),
    )
    assert run["status"] == "completed"
    assert max_active[0] == 2
    for sibling in ("analysis/design", "analysis/profile"):
        assert phases.index(("flow/map", "finish")) < phases.index((sibling, "start"))
        assert phases.index((sibling, "finish")) < phases.index(("kernel/assess", "start"))
    assert phases.index(("kernel/assess", "finish")) < phases.index(("measurement/review", "start"))
    for leaf in run["leaves"]:
        nstate = run["node_states"][leaf["path"]]
        assert nstate["status"] == "completed"
        assert nstate["last_run_id"]
        assert nstate["last_input_digest"]
        assert nstate["output_sha256"]

    # Verify max_concurrency bounds four independent reviews to two active leaves.
    rev_barrier = threading.Barrier(2, timeout=30)

    def review_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        rev_barrier.wait()
        return {"status": "succeeded", "result": {"summary": f"reviewed {short}", "verdict": "approve", "artifacts": CLEAN_REVIEW}}

    rev_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "engineering-review",
            "goal": "Bound 4-way review to max_concurrency=2",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=review_runner),
    )
    assert rev_run["status"] == "completed"
    outstanding = set()
    completed = set()
    dispatched = []
    for event in engine.read_run_events(state, rev_run["run_id"])["events"]:
        if event["event"] == "leaf_dispatched":
            dispatched.append(event["details"]["short_node"])
            outstanding.add(event["details"]["node"])
            assert len(outstanding) <= 2
        elif event["event"] == "leaf_completed":
            node = event["details"]["node"]
            outstanding.remove(node)
            completed.add(node)
    assert not outstanding
    assert len(completed) == 4
    assert dispatched == ["architecture", "correctness", "code-quality", "test-quality"]

    for bad_conc in (0, -1, 9, True):
        with pytest.raises(ValueError, match="max_concurrency"):
            profiles.normalize_config({
                "project": "ap-proj",
                "workflow": "test-training-dag",
                "budget": {"max_concurrency": bad_conc},
            })


def test_parallel_checkpoint_settling_and_live_stop(tmp_path: Path):
    state, _ = _make_project(tmp_path, "ap-proj")
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    wait_seconds = 20.0

    # 1) After checkpoint on one parallel sibling settles the other sibling deterministically before pausing
    design_committed = threading.Event()
    called_after_cp: list[str] = []

    def settling_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        called_after_cp.append(short)
        if short == "analysis/design":
            return {"status": "succeeded", "result": {"summary": "design fast", "verdict": "approve"}}
        if short == "analysis/profile":
            assert design_committed.wait(timeout=wait_seconds), "Design leaf did not finish"
            return {"status": "succeeded", "result": {"summary": "profile settled", "verdict": "approve"}}
        return {"status": "succeeded", "result": {"summary": f"ok {short}", "verdict": "approve"}}

    cp_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "goal": "Settle sibling before pausing at after checkpoint",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
            "checkpoints": {"analysis/design": {"mode": "human", "when": "after"}},
        },
        options=engine.StartOptions(
            leaf_runner=settling_runner, on_event=_make_node_commit_tracker("analysis/design", design_committed),
        ),
    )
    assert cp_run["status"] == "awaiting_decision"
    assert cp_run["pending_decision"]["short_node"] == "analysis/design"
    assert cp_run["pending_decision"]["phase"] == "after"
    assert cp_run["in_flight_leaves"] == []
    assert cp_run["node_states"]["root/analysis/profile"]["status"] == "completed"
    assert "kernel/assess" not in called_after_cp

    resumed_cp = engine.decide_run(
        state,
        cp_run["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=cp_run["pending_decision"]["decision_id"],
            leaf_runner=settling_runner,
        ),
    )
    assert resumed_cp["status"] == "completed"
    assert called_after_cp.count("analysis/profile") == 1

    # 2) Live STOP during parallel batch stops BOTH active leaves cleanly without deadlock or lost state
    both_in_flight = threading.Barrier(2, timeout=wait_seconds)
    parallel_ready = threading.Event()
    cleanup = threading.Event()
    stopped_leaves: list[str] = []
    stop_lock = threading.Lock()

    def stoppable_parallel_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "flow/map":
            return {"status": "succeeded", "result": {"summary": "mapped"}}
        if short in ("analysis/design", "analysis/profile"):
            both_in_flight.wait()
            parallel_ready.set()
            while not cleanup.wait(timeout=0.015):
                if req["stop_requested"]():
                    with stop_lock:
                        stopped_leaves.append(short)
                    return {"status": "cancelled", "error": f"stopped {short}"}
            return {"status": "failed", "error": f"Test exited before {short} observed STOP"}
        raise AssertionError(f"Unexpected downstream leaf after stop: {short}")

    stop_run_init = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "goal": "Live STOP during parallel batch",
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    t_par = threading.Thread(
        target=engine.advance_run,
        args=(state, stop_run_init["run_id"]),
        kwargs={"leaf_runner": stoppable_parallel_runner},
        daemon=True,
    )
    t_par.start()
    try:
        assert parallel_ready.wait(timeout=wait_seconds), "Both leaves must run before STOP"
        live_state = engine.inspect_run(state, stop_run_init["run_id"])
        assert len(live_state["in_flight_leaves"]) == 2
        stop_ack = engine.stop_run(state, stop_run_init["run_id"], reason="Stop parallel batch")
        assert stop_ack["status"] == "stopping"
        t_par.join(timeout=wait_seconds)
        assert not t_par.is_alive(), "The driver did not finish after STOP"
    finally:
        cleanup.set()
        t_par.join(timeout=wait_seconds)
    assert sorted(stopped_leaves) == ["analysis/design", "analysis/profile"]
    final_par = engine.inspect_run(state, stop_run_init["run_id"])
    assert final_par["status"] == "stopped"
    assert final_par["stop_reason"] == "Stop parallel batch"
    assert final_par["in_flight_leaves"] == []
    assert final_par["in_flight"] is None
    assert final_par["node_states"]["root/flow/map"]["status"] == "completed"
    assert final_par["node_states"]["root/kernel/assess"]["status"] == "pending"


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity invocation requires Linux")
def test_implicit_mode_uses_resolved_backend_and_preserves_profile(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(
        False, 0, "linux", "fixture", 0, "fixture disallows Landlock",
    ))
    cfg = profiles.normalize_config({
        "project": "demo-proj", "workflow": "evidence-report", "goal": "Check the default route",
    })
    saved = profiles.save_profile(state, "implicit", cfg)
    assert saved["config"]["mode_defaulted"] is True
    opts = engine.StartOptions(auto_advance=False)
    run = engine.start_run(state, profile_name="implicit", options=opts)
    route, = run["admission"]["routes"]
    assert (route["tool"], route["mode"]) == ("antigravity-cli", "text-only")
    warning, = [item for item in run["admission"]["diagnostics"] if item["code"] == "task_mcp_fallback"]
    assert all(term in warning["message"] for term in ("root/author", "fixture disallows Landlock", "task-mcp", "text-only"))
    assert profiles.load_profile(state, "implicit")["config"] == saved["config"]
    assert "\nmode:" not in profiles.export_profile_yaml(saved)

    cfg["routing"]["node_overrides"] = {
        "root/author": {"backend": "codex", "model": "gpt-6.3-astra", "effort": "xhigh"},
    }
    run = engine.start_run(state, raw_config=cfg, options=opts)
    route, = run["admission"]["routes"]
    assert (route["tool"], route["mode"]) == ("codex", "task-mcp")
    assert run["admission"]["context"]["access"] == "frozen-resources"
    seen = []
    engine.advance_run(state, run["run_id"], leaf_runner=lambda req: seen.append(req["mode"]) or {"status": "failed"})
    assert seen == ["task-mcp"]
    for options in (engine.StartOptions(auto_advance=False, mode="text-only"),
                    engine.StartOptions(auto_advance=False, leaf_runner=lambda req: {})):
        explicit = engine.start_run(state, raw_config=cfg, options=options)
        assert explicit["admission"]["routes"][0]["mode"] == "text-only"
    with pytest.raises(ValueError, match="Landlock"):
        engine.start_run(state, profile_name="implicit", options=engine.StartOptions(mode="task-mcp"))


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity invocation requires Linux")
def test_mixed_implicit_modes_do_not_become_profile_overrides(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    overrides = {"root/analysis/profile": {"mode": "text-only"}}
    cfg = {"project": "demo-proj", "workflow": "test-training-dag", "goal": "Check mixed defaults",
           "routing": {"node_overrides": overrides}}
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(
        False, 0, "linux", "fixture", 0, "Landlock unavailable",
    ))
    run = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    modes = {row["path"]: row["mode"] for row in run["admission"]["routes"]}
    assert modes["root/flow/map"] == "task-mcp"
    assert modes["root/analysis/design"] == modes["root/analysis/profile"] == "text-only"
    saved = profiles.save_profile(state, "mixed", run["config"])["config"]
    assert saved["mode_defaulted"] and saved["routing"]["node_overrides"] == overrides


def test_unavailable_task_mcp_falls_back_only_for_optional_reads(tmp_path, monkeypatch):
    state, repo = _make_project(tmp_path)
    cfg = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Read the evidence",
           "routing": {"node_overrides": {"root/author": {
               "backend": "codex", "model": "gpt-6.3-astra", "effort": "xhigh"}}}}
    opts = engine.StartOptions(auto_advance=False)

    def missing_sdk():
        raise ValueError("Task MCP SDK unavailable")

    monkeypatch.setattr(mcp_scope, "check_available", missing_sdk)
    run = engine.start_run(state, raw_config=cfg, options=opts)
    assert run["admission"]["routes"][0]["mode"] == "text-only"
    assert any("Task MCP SDK unavailable" in item["message"] for item in run["admission"]["diagnostics"])
    cfg["workflow"] = install_reader(state, tmp_path, "author")
    (repo / "large.txt").write_bytes(b"x" * (engine.MAX_CONTEXT_FILE_BYTES + 1))
    with pytest.raises(ValueError, match="large.txt requires a native task-mcp"):
        engine.start_run(state, raw_config={**cfg, "inputs": {"context_files": ["large.txt"]}}, options=opts)
    with pytest.raises(ValueError, match="Task MCP SDK unavailable"):
        engine.start_run(state, raw_config={**cfg, "mode": "task-mcp"}, options=opts)
    assert len(engine.list_runs(state)) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_blind_and_workspace_modes_precede_capability_default(tmp_path, monkeypatch):
    state, repo = _make_project(tmp_path)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "--allow-empty", "-qm", "baseline"], cwd=repo, check=True)
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(True, 3, "linux", "fixture", 0, "ok"))
    cfg = {"project": "demo-proj", "workflow": "training-optimization-fork", "workspace_dir": str(repo),
           "goal": "Check the fork", "inputs": {"extra": {"problem_brief": {
               "hard_constraints": ["preserve results"], "measured_target": "reduce latency"}}}}
    opts = engine.StartOptions(auto_advance=False)
    run = engine.start_run(state, raw_config=cfg, options=opts)
    modes = {row["path"]: row["mode"] for row in run["admission"]["routes"]}
    assert modes == {"root/propose": "text-only", "root/calibrate": "workspace-task-mcp", "root/review": "task-mcp"}
    assert _agent_receipts.effective_leaf_mode(run["config"], "root/propose") == "text-only"
    manifest = _store.run_dir(state, run["run_id"]) / "manifest"
    source = tmp_path / "proposal"
    workflow_definitions.prepare_input_from_manifest(manifest, "root/propose", b"Improve latency", source, 32_768)
    for mode in (None, "task-mcp"):
        admission = run_admission.check_input(state, "demo-proj", source, mode=mode)
        assert admission["policy"]["mode"] == "text-only"
    with pytest.raises(ValueError, match="full workspace write"):
        run_admission.check_input(state, "demo-proj", source, mode="workspace-task-mcp")
    doc = _import_project_skill(state, tmp_path)
    source = tmp_path / "blind-only"
    source.mkdir()
    (source / "SKILL.md").write_text("---\nname: blind-only\ndescription: Demo\nactivation: eager\n"
                                     "applies_to: {leaves: [root/propose]}\n---\nPrivate proposer instruction")
    blind = skills.import_bundle(state, "demo-proj", source)
    admitted = engine.start_run(state, raw_config=cfg, options=opts)
    indexed = admitted["admission"]
    frozen = _store.run_dir(state, admitted["run_id"]) / "manifest"
    graph = workflow_definitions.inspect_manifest(frozen, material=True)["composition"]
    prompt = next(n["prompt"] for n in graph["instances"] if n["path"] == "root/propose")
    assert "Private proposer instruction" not in prompt and "blind-only" not in prompt
    assert "root/propose" not in graph.get("leaf_skills", {})
    assert set(indexed["project_skill_index"]) == {"root/calibrate", "root/review"}
    assert not indexed["leaf_skills"] and indexed["effective_max_concurrency"] <= profiles.DEFAULT_MAX_CONCURRENCY
    for selector in (_REVIEW_SKILL, f"project:local-guide@{doc['digest']}", f"project:blind-only@{blind['digest']}"):
        with pytest.raises(ValueError, match="blind proposer"):
            engine.start_run(state, raw_config={**cfg, "leaf_skills": {"root/propose": selector}}, options=opts)
    for path, reason in (("root/calibrate", "workspace-task-mcp"), ("root/review", "requires native task-mcp")):
        with pytest.raises(ValueError, match=reason):
            engine.start_run(state, raw_config={**cfg, "routing": {"node_overrides": {path: {"mode": "text-only"}}}},
                             options=opts)


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity task-mcp runs on Linux")
def test_task_mcp_mode_config_cli_dispatch_and_fail_closed_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    state, _ = _make_project(tmp_path, "ap-proj")
    assert set(profiles.VALID_MODES) == {"text-only", "task-mcp"}
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(True, 3, "linux", "fixture", 0, "fixture"))
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    scoped_routing = {
        "backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
        "allow_provider_switch": True, "backend_reason": "Select the supported task-mcp backend",
    }

    with pytest.raises(ValueError, match=r"mode must be one of \['task-mcp', 'text-only'\]"):
        profiles.normalize_config({"project": "ap-proj", "workflow": "evidence-report", "mode": "readonly-tools"})

    cfg_yaml = tmp_path / "task-mcp.yaml"
    cfg_yaml.write_text(
        "project: ap-proj\n"
        "workflow: evidence-report\n"
        "goal: Inspect frozen materials with task-mcp\n"
        "mode: task-mcp\n",
        encoding="utf-8",
    )
    loaded = profiles.load_config_file(cfg_yaml, require_goal=True)
    assert loaded["mode"] == "task-mcp"
    saved = profiles.save_profile(state, "task-mcp-prof", loaded)
    roundtripped = profiles.parse_config_bytes(profiles.export_profile_yaml(saved).encode("utf-8"), ".yaml")
    assert roundtripped["mode"] == "task-mcp"

    # CLI --mode task-mcp pins project_revision in the run document
    base_json = tmp_path / "base.json"
    base_json.write_text(
        json.dumps({"project": "ap-proj", "workflow": "evidence-report", "goal": "CLI mode override",
                    "routing": scoped_routing}),
        encoding="utf-8",
    )
    assert cli.main([
        "--home",
        str(state.root),
        "workflow",
        "autopilot",
        "start",
        str(base_json),
        "--mode",
        "task-mcp",
        "--max-concurrency",
        "3",
        "--inactivity-timeout",
        "120",
        "--no-advance",
    ]) == 0
    started_cli = json.loads(capsys.readouterr().out)
    assert started_cli["config"]["mode"] == "task-mcp"
    capabilities = started_cli["admission"]["execution_capabilities"]
    assert any(row["effective"] == "landlock-abi-v3" for row in capabilities.values())
    assert "Execution:" in "\n".join(autopilot_cli.format_admission_lines(started_cli["admission"]))
    assert started_cli["config"]["budget"]["max_concurrency"] == 3
    assert started_cli["config"]["budget"]["inactivity_timeout_seconds"] == 120
    assert started_cli["project_revision"] == state.project("ap-proj")["revision"]
    assert "workspace" not in started_cli

    # Custom leaf_runner receives exact mode and expected_revision
    seen_reqs: list[dict[str, Any]] = []

    def capture_mode_runner(req: dict[str, Any]) -> dict[str, Any]:
        seen_reqs.append(req)
        return _report_success("task-mcp ok")

    completed = engine.advance_run(state, started_cli["run_id"], leaf_runner=capture_mode_runner)
    assert completed["status"] == "awaiting_acceptance"
    assert seen_reqs[0]["mode"] == "task-mcp"
    assert seen_reqs[0]["inactivity_timeout"] == 120
    assert seen_reqs[0]["timeout"] is None
    assert seen_reqs[0]["expected_revision"] == started_cli["project_revision"]
    assert "expected_workspace" not in seen_reqs[0]

    # Backend run_input spy verifies exact mode, expected_revision, timeout=None, inactivity_timeout=1200
    captured_kwargs: dict[str, Any] = {}

    def spy_run_input(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured_kwargs["args"] = args
        captured_kwargs["kwargs"] = kwargs
        return {"status": "failed", "error": "spy stop"}

    monkeypatch.setattr(agent_runs, "run_input", spy_run_input)
    spy_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "evidence-report",
            "goal": "Verify run_input kwargs for task-mcp",
            "mode": "task-mcp",
            "routing": scoped_routing,
        },
    )
    assert spy_run["status"] == "failed"
    assert captured_kwargs["kwargs"]["mode"] == "task-mcp"
    assert captured_kwargs["kwargs"]["timeout"] is None
    assert captured_kwargs["kwargs"]["inactivity_timeout"] == 1200
    assert captured_kwargs["kwargs"]["expected_revision"] == spy_run["project_revision"]

    with pytest.raises(ValueError, match="Composition call mode"):
        run_admission.check_restricted_permissions(
            {"read": ["workspace"], "write": [], "shell": False, "network": []},
            "readonly-tools",
        )

    # Inspected result whose policy.mode mismatches admitted mode fails closed to needs_reconciliation
    mismatched_obs = {
        "run": {
            "status": "succeeded",
            "input_digest": "dig1",
            "result_sha256": "sha1",
            "policy": {"mode": "text-only"},
        },
        "input": {"available": True},
        "prompt": {"available": True},
        "result": {"available": True, "sha256": "sha1", "document": {"summary": "ok"}},
    }
    monkeypatch.setattr(run_inspection, "inspect_run", lambda *_a, **_k: mismatched_obs)
    mode_mismatch_out = _outcomes.inspect_verified_leaf_outcome(
        state,
        _outcomes.LeafVerificationTarget(
            project_id="ap-proj",
            agent_run_id="run123",
            expected_input_digest="dig1",
            role="analyst",
            policy=_types.RunVerificationPolicy(mode="task-mcp"),
        ),
    )
    assert mode_mismatch_out.needs_reconciliation is True

    # Read-only workflow invariants still fail closed on write/shell leaves under task-mcp
    workspace_workflow = install_workspace_workflow(state, tmp_path / "workflows")
    workspace_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": workspace_workflow,
            "goal": "Ensure task-mcp never executes write leaves",
            "mode": "task-mcp",
            "routing": scoped_routing,
        },
        options=engine.StartOptions(auto_advance=False),
    )
    leaf, = workspace_run["leaves"]
    assert leaf["readonly_safe"] is False
    gated = engine.advance_run(state, workspace_run["run_id"])
    assert gated["status"] == "awaiting_decision"
    assert gated["pending_decision"]["kind"] == "workspace_handoff_required"

    # Gemini (antigravity-cli) reviewer & supervisor default to xhigh even when primary effort is lower or omitted
    gemini_review_cfg = profiles.normalize_config({
        "project": "ap-proj",
        "workflow": "test-training-dag",
        "routing": {
            "backend": "codex",
            "effort": "high",
            "review_backend": "antigravity-cli",
        },
    })
    assert gemini_review_cfg["routing"]["review_effort"] == "xhigh"
    assert _routing.routing_for_leaf(gemini_review_cfg["routing"], "reviewer")["effort"] == "xhigh"
    assert _routing.routing_for_leaf(gemini_review_cfg["routing"], "implementer")["effort"] == "high"

    gemini_primary_cfg = profiles.normalize_config({
        "project": "ap-proj",
        "workflow": "test-training-dag",
        "routing": {"backend": "antigravity-cli"},
    })
    assert gemini_primary_cfg["routing"]["review_effort"] == "xhigh"
    assert _routing.routing_for_leaf(gemini_primary_cfg["routing"], "reviewer")["effort"] == "xhigh"
    assert _routing.routing_for_leaf(gemini_primary_cfg["routing"], "supervisor")["effort"] == "xhigh"


def test_progress_events_heartbeats_cli_stream_and_tui_progress_panel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    state, _ = _make_project(tmp_path, "ap-proj")
    wait_seconds = 20.0
    live_events: list[dict[str, Any]] = []
    map_heartbeat = threading.Event()

    def record_event(event: dict[str, Any]) -> None:
        live_events.append(event)
        if event["event"] == "leaf_heartbeat" and event["details"]["short_node"] == "author":
            map_heartbeat.set()

    def slow_heartbeat_runner(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["short_path"] == "author":
            assert map_heartbeat.wait(timeout=wait_seconds), "Map leaf did not emit a heartbeat"
        return _report_success("mapped with heartbeat")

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
        with pytest.raises(ValueError):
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


def test_parallel_sibling_failure_cancels_peer_and_preserves_root_cause(tmp_path: Path):
    state, _ = _make_project(tmp_path, "ap-proj")
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    barrier = threading.Barrier(2, timeout=4.0)
    peer_cancelled = [False]

    def failing_parallel_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "flow/map":
            return {"status": "succeeded", "result": {"summary": "flow ok"}}
        if short == "analysis/design":
            barrier.wait()
            return {"status": "timed_out", "timeout_reason": "inactivity", "error": "silent design leaf"}
        if short == "analysis/profile":
            barrier.wait()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if req["stop_requested"]():
                    peer_cancelled[0] = True
                    return {"status": "cancelled", "error": "cancelled due to sibling failure"}
                time.sleep(0.015)
            return {"status": "succeeded", "result": {"summary": "should have cancelled"}}
        raise AssertionError(f"Unexpected leaf after parallel failure: {short}")

    failed = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "goal": "Cancel healthy peer when sibling fails",
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=failing_parallel_runner),
    )
    assert peer_cancelled[0] is True
    assert failed["status"] == "failed"
    assert "analysis/design" in (failed["stop_reason"] or "")
    assert "silent design leaf" in (failed["stop_reason"] or "")
    assert failed["node_states"]["root/analysis/design"]["timeout_reason"] == "inactivity"
    assert failed["in_flight_leaves"] == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX subprocess stub for parallel lost-parent reconciliation")
def test_parallel_lost_parent_partial_promotion_and_tui_live_poller(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path, "ap-proj")
    install_training_dag(state, tmp_path / "workflows")
    bin_dir = tmp_path / "rec-bin"
    bin_dir.mkdir()
    starts_file = tmp_path / "rec-starts.txt"
    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys
with pathlib.Path({str(starts_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write("1\\n")
prompt = sys.stdin.read()
target = next((line.split()[2] for line in prompt.splitlines() if line.startswith("Target Leaf: ")), "")
response = {_DEMO_FLOW_MAP_RESPONSE!r} if target == "root/flow/map" else "ok"
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
out_path.write_text(json.dumps({{"summary": "Promoted parallel leaf", "artifacts": {{"response": response}}}}), encoding="utf-8")
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    # Complete flow/map, then pre-dispatch both analysis/design + analysis/profile under the coordinator lock
    run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "test-training-dag",
            "mode": "text-only", "goal": "Parallel lost-parent partial promotion",
            "human_gates": ["kernel/assess"],
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
            "inputs": {
                "extra": {
                    "baseline": {"raw_sha256": _DEMO_BASELINE_SHA},
                    "source": {"source_sha256": _DEMO_SOURCE_SHA},
                },
            },
            "routing": {
                "backend": "codex",
                "model": "gpt-6.2-sol",
                "effort": "max",
                "allow_provider_switch": True,
                "backend_reason": "Use the controlled Codex process for recovery verification",
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    ctx = _types.ExecContext(state, run_dir)
    parallel_batch = _interrupt_after_booking(ctx, run["run_id"], "root/analysis/design")
    assert [t.leaf["short_path"] for t in parallel_batch] == ["analysis/design", "analysis/profile"]
    design_ticket, profile_ticket = parallel_batch
    res_design = agent_runs.run_input(
        state,
        "ap-proj",
        design_ticket.input_dir,
        timeout=15,
        backend=design_ticket.routing["backend"],
        model=design_ticket.routing["model"],
        effort=design_ticket.routing["effort"],
        reason=design_ticket.routing["backend_reason"],
        allow_provider_switch=design_ticket.routing["allow_provider_switch"],
        mode=design_ticket.mode,
        input_digest=design_ticket.input_digest,
        run_id=design_ticket.agent_run_id,
    )
    assert res_design["status"] == "succeeded"
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 2

    # Next advance promotes analysis/design WITHOUT re-spawning, keeps analysis/profile in_flight, holds needs_reconciliation
    partial = engine.advance_run(state, run["run_id"])
    assert partial["status"] == "needs_reconciliation"
    assert partial["node_states"]["root/analysis/design"]["status"] == "completed"
    assert len(partial["in_flight_leaves"]) == 1
    assert partial["in_flight_leaves"][0]["short_node"] == "analysis/profile"
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 2

    # Complete the original analysis/profile attempt -> next advance promotes it and pauses before kernel/assess with 0 extra spawns
    res_profile = agent_runs.run_input(
        state,
        "ap-proj",
        profile_ticket.input_dir,
        timeout=15,
        backend="codex",
        model="gpt-6.2-sol",
        mode="text-only",
        input_digest=profile_ticket.input_digest,
        run_id=profile_ticket.agent_run_id,
    )
    assert res_profile["status"] == "succeeded"
    promoted = engine.advance_run(state, run["run_id"])
    assert promoted["status"] == "awaiting_decision"
    assert promoted["pending_decision"]["short_node"] == "kernel/assess"
    assert promoted["in_flight_leaves"] == []
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 3

    # Exercise TUI incremental live poller directly without requiring prompt_toolkit TTY
    supervisor.open_session(state, supervisor.OpenSessionOptions(session_id="tui-poll-1", run_id=run["run_id"]))
    tui_sess = tui.TuiSession(state, tui.TuiLaunchConfig(project="ap-proj", resume_session="tui-poll-1"), color=False)
    appended: list[str] = []
    invalidations = [0]

    class _FakeApp:
        def invalidate(self) -> None:
            invalidations[0] += 1

    cursor = _tui_progress.AutopilotPollCursor(run_id=run["run_id"])
    asyncio.run(tui._poll_autopilot_events_once(tui_sess, cursor, appended.append, _FakeApp()))
    assert len(appended) == 1
    assert "checkpoint_waiting" in appended[0]
    assert cursor.seq > 0
    assert invalidations[0] == 1
    # Second poll with no new events appends nothing
    asyncio.run(tui._poll_autopilot_events_once(tui_sess, cursor, appended.append, _FakeApp()))
    assert len(appended) == 1


def test_resume_reconciliation_and_crash_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path, "ap-proj")
    install_training_dag(state, tmp_path / "workflows")
    wf = install_training_dag(state, tmp_path, require_flow_map=False)

    # Sibling cancelled by batch_abort during needs_reconciliation resets to pending so DAG completes on recovery.
    rec_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "mode": "text-only", "goal": "Recover after parallel needs_reconciliation",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    def record_result(binding, role, prompt, _working, output, *args, **kwargs):
        output.mkdir()
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        result = {"summary": "Recovered original", "artifacts": {"response": "ok"}}
        if role == "reviewer":
            result["decision"] = "approve"
        raw = json.dumps(result).encode()
        (output / "result.json").write_bytes(raw)
        doc = {"status": "succeeded", "result_sha256": hashlib.sha256(raw).hexdigest()}
        return agent_runs.agents.record_telemetry(
            doc, output, agent_runs.agents.agent_backends.for_binding(binding),
        )

    monkeypatch.setattr(agent_runs.agents, "invoke", record_result)
    original_run_input = agent_runs.run_input

    def mixed_batch_run(_state: State, _proj: str, _src: Path, **kwargs: Any) -> dict[str, Any]:
        node = json.loads((_src / "request.json").read_bytes())["instance"]
        if node == "root/flow/map":
            return original_run_input(_state, _proj, _src, **kwargs)
        if node == "root/analysis/design":
            assert original_run_input(_state, _proj, _src, **kwargs)["status"] == "succeeded"
            return {"status": "unknown", "error": "indeterminate design attempt"}
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if kwargs["stop_requested"]():
                return {"status": "cancelled", "error": "cancelled by sibling abort"}
            time.sleep(0.01)
        return {"status": "succeeded"}

    with monkeypatch.context() as interrupted:
        interrupted.setattr(agent_runs, "run_input", mixed_batch_run)
        mid_doc = engine.advance_run(state, rec_run["run_id"])
    assert mid_doc["status"] == "needs_reconciliation"
    assert mid_doc["node_states"]["root/analysis/profile"]["status"] == "pending"

    # Once design resolves on disk, next advance promotes design, runs profile, and completes the workflow.
    recovered = engine.advance_run(state, rec_run["run_id"])
    assert recovered["status"] == "completed"
    assert recovered["node_states"]["root/analysis/profile"]["status"] == "completed"

    # Crash after one parallel leaf committed failed (inactivity) and before finalize_batch_locked must fail closed
    # without dispatching downstream leaves.
    crash_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "mode": "text-only", "goal": "Preserve root-cause failure across crash recovery",
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    crash_dir = state.root / "autopilot" / "runs" / crash_run["run_id"]
    crash_ctx = _types.ExecContext(state, crash_dir)
    c_design, c_profile = _interrupt_after_booking(crash_ctx, crash_run["run_id"], "root/analysis/design")
    with _store.state_lock(crash_dir):
        _, c_state = _store.load_run_state(state, crash_run["run_id"])
        _scheduler.commit_single_leaf_in_batch_locked(
            crash_ctx,
            c_state,
            c_design,
            _types.LeafOutcome(
                status="timed_out",
                summary="inactivity timeout after 2s without output",
                verdict=None,
                output_sha256=None,
                response_excerpt=None,
                error="inactivity timeout after 2s without output",
                timeout_reason="inactivity",
            ),
            2.0,
        )
    monkeypatch.setattr(
        run_inspection,
        "inspect_run",
        lambda *_a, **_k: {
            "run": {"status": "succeeded", "input_digest": c_profile.input_digest, "result_sha256": "sha-prof"},
            "input": {"available": True},
            "prompt": {"available": True},
            "result": {"available": True, "sha256": "sha-prof", "document": {"summary": "prof ok"}},
        },
    )
    unexpected_calls: list[str] = []
    crashed_final = engine.advance_run(
        state,
        crash_run["run_id"],
        leaf_runner=lambda r: unexpected_calls.append(r["leaf"]["short_path"]) or {"status": "succeeded"},
    )
    assert crashed_final["status"] == "failed"
    assert "analysis/design" in (crashed_final["stop_reason"] or "")
    assert "inactivity timeout" in (crashed_final["stop_reason"] or "")
    assert unexpected_calls == []

    # wall_timeout vs leaf_timeout binding check + checkpoint_scope for completed unsettled sibling
    assert _tickets.leaf_cap_is_binding({"leaf_timeout_seconds": 30}, remaining=5.0) is False
    assert _tickets.leaf_cap_is_binding({"leaf_timeout_seconds": 10}, remaining=30.0) is True
    out_wall = _outcomes.outcome_from_custom_runner(
        {"status": "timed_out"},
        "analyst",
        explicit_timeout=5,
        has_leaf_timeout_cap=False,
    )
    assert out_wall.timeout_reason == "wall_timeout"

    scope_run = engine.start_run(
        state,
        raw_config={"project": crash_run["config"]["project"], "workflow": "test-training-dag", "goal": "Scope check"},
        options=engine.StartOptions(auto_advance=False),
    )
    scope_dir = state.root / "autopilot" / "runs" / scope_run["run_id"]
    scope_doc = engine.inspect_run(state, scope_run["run_id"])
    scope_doc["cursor"] = 1
    scope_doc["node_states"]["root/analysis/profile"]["status"] = "completed"
    _store.save_run_state(scope_dir, scope_doc)
    scoped = engine.set_checkpoint(
        state,
        scope_run["run_id"],
        "analysis/profile",
        mode="human",
        options=engine.CheckpointOptions(when="after"),
    )
    assert scoped["checkpoint_changes"][-1]["applies_to"] == "current_round"


def test_archived_status_counts_retained_attempts_without_measured_prompt_sizes(tmp_path):
    state = State(tmp_path)
    run_id = "abc123456789"
    directory = _store.run_dir(state, run_id, create=True)
    retained = {"status": "completed", "last_run_id": "first", "elapsed_seconds": 0.25}
    second = {**retained, "last_run_id": "second", "elapsed_seconds": None}
    _store.save_run_state(directory, {
        **persistence.seed_run(directory), **_RUN_FORMAT, "run_id": run_id, "round": 2, "status": "completed",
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


def test_event_page_preserves_recorded_sequences_and_journal_order(tmp_path: Path, capsys):
    state = State(tmp_path)
    run_id = "0123456789abcdef"
    run_dir = state.root / "autopilot" / "runs" / run_id
    run_dir.mkdir(parents=True)
    persistence.seed_run(run_dir, _RUN_FORMAT)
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
    persistence.seed_run(run_dir, _RUN_FORMAT)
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


def test_admission_display_cli_and_tui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    state, _ = _make_project(tmp_path, "admission-project")
    install_training_dag(state, tmp_path / "workflows")
    base_run = engine.start_run(
        state,
        raw_config={
            "project": "admission-project",
            "workflow": "test-training-dag",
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

    # 2. CLI `start` and `status`: JSON contract preserved 100%, `--format human` renders Admission, `--stream` ndjson stays pure
    cfg_file = tmp_path / "admission.yaml"
    cfg_file.write_text(
        "project: admission-project\nworkflow: test-training-dag\ngoal: CLI admission test\n",
        encoding="utf-8",
    )
    current_run_ref: dict[str, Any] = {"run": run_with_admission}

    def fake_start_run(st: State, *, profile_name=None, config_path=None, raw_config=None, options=None):
        run = current_run_ref["run"]
        if options is not None and options.on_event is not None:
            options.on_event({"seq": 1, "timestamp": "2026-01-01T00:00:00Z", "event": "run_started",
                              "details": {"diagnostics": run.get("admission", {}).get("diagnostics", [])}})
        return dict(run)

    monkeypatch.setattr(engine, "start_run", fake_start_run)
    monkeypatch.setattr(engine, "inspect_run", lambda _st, _rid, **_kw: dict(current_run_ref["run"]))

    # Default JSON start & status pass `run.admission` through untouched
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file)]) == 0
    assert json.loads(capsys.readouterr().out)["admission"] == sample_admission

    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "status", base_run["run_id"]]) == 0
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
        "--home", str(state.root), "workflow", "autopilot", "status", base_run["run_id"], "--events", "--format", "human"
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
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "status", base_run["run_id"], "--format", "human"]) == 0
    assert "Admission:" not in capsys.readouterr().out
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(cfg_file), "--stream"]) == 0
    legacy_stream = capsys.readouterr()
    assert "admission" not in json.loads(legacy_stream.out)
    assert "Admission:" not in legacy_stream.err

    _check_admission_panel(state, run_with_admission, legacy_run, current_run_ref, monkeypatch)


def _check_admission_panel(state, run_with_admission, legacy_run, current_run_ref, monkeypatch):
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


def _install_asymmetric_dag_workflow(
    state: State,
    tmp_path: Path,
    workflow_id: str = "asymmetric-backfill-dag",
    *,
    slow_first: bool = False,
) -> str:
    agent = agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer")
    agent_ref = workflow_ref(agent, "agent")
    fast_a = workflow_leaf("fast-a", agent_ref)
    fast_b = {**workflow_leaf("fast-b", agent_ref), "depends_on": ["fast-a"]}
    slow_c = workflow_leaf("slow-c", agent_ref)
    final_join = {**workflow_leaf("final-join", agent_ref), "depends_on": ["fast-b", "slow-c"]}
    leaves = [slow_c, fast_a, fast_b, final_join] if slow_first else [fast_a, fast_b, slow_c, final_join]
    doc = workflow_definition(workflow_id, leaves)
    bundle_dir = write_bundle(tmp_path / f"{workflow_id}-bundle", doc, "Asymmetric DAG sliding-window test workflow.\n")
    workflow_definitions.import_bundle(state, bundle_dir)
    return workflow_id


def _live_scheduler_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.is_alive() and t.name.startswith(("ergora-leaf", "ergora-hb"))]


def test_asymmetric_dag_sliding_window_backfill_and_wall_clock(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)

    slow_c_started = threading.Event()
    fast_b_committed = threading.Event()
    slow_c_finished = threading.Event()
    tick = [1000.0]
    active_lock = threading.Lock()
    active_count = [0]
    max_active = [0]
    fast_b_saw_in_flight: list[str] = []

    def track_fast_b_commit(event: dict[str, Any]) -> None:
        if event.get("event") == "leaf_completed" and event.get("details", {}).get("short_node") == "fast-b":
            fast_b_committed.set()

    def asymmetric_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        with active_lock:
            active_count[0] += 1
            max_active[0] = max(max_active[0], active_count[0])
        try:
            if short == "fast-a":
                assert slow_c_started.wait(timeout=5.0), "fast-a and slow-c must launch concurrently"
                tick[0] = 1001.0
            elif short == "fast-b":
                assert slow_c_started.is_set(), "slow-c must already be running when fast-b is backfilled"
                assert not slow_c_finished.is_set(), "fast-b must launch before slow-c finishes"
                live_doc = engine.inspect_run(state, req["run_id"])
                fast_b_saw_in_flight.extend(item["short_node"] for item in live_doc["in_flight_leaves"])
                tick[0] = 1003.0
            elif short == "slow-c":
                slow_c_started.set()
                # Deterministic proof: slow-c refuses to finish until fast-b has ALREADY been backfilled, completed, and committed!
                assert fast_b_committed.wait(timeout=5.0), "fast-b was not backfilled and committed while slow-c was in flight"
                tick[0] = 1005.0
                slow_c_finished.set()
            elif short == "final-join":
                assert fast_b_committed.is_set() and slow_c_finished.is_set()
                tick[0] = 1006.0
            else:
                raise AssertionError(f"Unexpected leaf: {short}")
            return {"status": "succeeded", "result": {"summary": f"{short} ok", "verdict": "approve"}}
        finally:
            with active_lock:
                active_count[0] -= 1

    run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Prove sliding-window backfill for asymmetric DAG without wall-clock double-counting",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(
            leaf_runner=asymmetric_runner,
            clock=lambda: tick[0],
            on_event=track_fast_b_commit,
            heartbeat_interval_seconds=0,
        ),
    )

    assert run["status"] == "completed"
    assert run["round"] == 1
    assert run["in_flight_leaves"] == []
    assert run["in_flight"] is None
    assert max_active[0] == 2
    assert sorted(fast_b_saw_in_flight) == ["fast-b", "slow-c"]

    for leaf_path in ("root/fast-a", "root/fast-b", "root/slow-c", "root/final-join"):
        nstate = run["node_states"][leaf_path]
        assert nstate["status"] == "completed"
        assert nstate["attempts"] == 1
        assert nstate["last_run_id"]
        assert nstate["last_input_digest"]
        assert nstate["output_sha256"]

    assert run["execution_elapsed_seconds"] == 6.0
    assert sum(run["node_states"][leaf["path"]]["elapsed_seconds"] for leaf in run["leaves"]) == 9.0

    # Event journal proves fast-b was both dispatched alongside slow-c AND completed strictly before slow-c
    events = engine.read_run_events(state, run["run_id"], after_seq=0, limit=200)["events"]
    fast_b_dispatch = next(
        ev for ev in events if ev["event"] == "leaf_dispatched" and ev["details"].get("short_node") == "fast-b"
    )
    assert sorted(fast_b_dispatch["details"]["active_leaves"]) == ["fast-b", "slow-c"]
    done = {ev["details"]["short_node"]: ev["seq"] for ev in events if ev["event"] == "leaf_completed"}
    final_join_dispatch = next(
        ev["seq"] for ev in events if ev["event"] == "leaf_dispatched" and ev["details"].get("short_node") == "final-join"
    )
    assert done["fast-a"] < fast_b_dispatch["seq"] < done["fast-b"] < done["slow-c"] < final_join_dispatch
    assert _live_scheduler_threads() == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backend for process verification and cancellation")
@pytest.mark.parametrize("fault", ["prompt-capacity", "response-capacity", "upstream-tampered"])
def test_backfill_pre_dispatch_rejection_reconciles_in_flight_leaf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)
    bin_dir = tmp_path / "backend-bin"
    bin_dir.mkdir()
    capacity = 64_000
    response_bytes = {"prompt-capacity": capacity - 512, "response-capacity": capacity + 1}.get(fault, 200)
    slow_started_file = tmp_path / "slow-c.started"
    slow_after_sleep_file = tmp_path / "slow-c.after_sleep"
    phantom_spawn_file = tmp_path / "phantom.spawn"

    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys, time
prompt = sys.stdin.read()
target = next(line.split()[2] for line in prompt.splitlines() if line.startswith("Target Leaf: "))
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
if target == "root/slow-c":
    pathlib.Path({str(slow_started_file)!r}).write_text("started", encoding="utf-8")
    time.sleep(15)
    pathlib.Path({str(slow_after_sleep_file)!r}).write_text("leaked", encoding="utf-8")
    raise SystemExit(9)
if target == "root/fast-a":
    deadline = time.monotonic() + 10.0
    while not pathlib.Path({str(slow_started_file)!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    body = "x" * {response_bytes}
    out_path.write_text(
        json.dumps({{"summary": "fast-a verified summary", "decision": "approve", "artifacts": {{"response": body}}}}),
        encoding="utf-8",
    )
    print(json.dumps({{"type": "turn.completed"}}), flush=True)
    raise SystemExit(0)
pathlib.Path({str(phantom_spawn_file)!r}).write_text(target, encoding="utf-8")
raise SystemExit(99)
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    def tamper_fast_a_on_commit(event: dict[str, Any]) -> None:
        if fault != "upstream-tampered":
            return
        if event.get("event") == "leaf_completed" and event.get("details", {}).get("short_node") == "fast-a":
            fast_a_run_id = event["details"]["agent_run_id"]
            res_path = state.root / "runs" / fast_a_run_id / "result.json"
            res_path.write_bytes(res_path.read_bytes() + b"\n")

    t0 = time.monotonic()
    run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "mode": "text-only", "goal": "Reject backfilled leaf at admission without leaking in-flight sibling",
            "auto_accept": True,
            "budget": {
                "wall_seconds": 60,
                "leaf_timeout_seconds": 20,
                "max_prompt_bytes": capacity,
                "max_concurrency": 2,
                "max_rounds": 2,
            },
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "test"},
        },
        options=engine.StartOptions(on_event=tamper_fast_a_on_commit, heartbeat_interval_seconds=0),
    )
    wall_observed = time.monotonic() - t0

    assert slow_started_file.exists()
    assert not slow_after_sleep_file.exists(), "In-flight slow-c subprocess was not terminated cleanly"
    assert not phantom_spawn_file.exists(), "Rejected fast-b or downstream leaf must never spawn"

    assert run["status"] == "failed"
    assert run["round"] == 1
    assert run["in_flight_leaves"] == []
    assert run["in_flight"] is None

    fast_a_state = run["node_states"]["root/fast-a"]
    fast_b_state = run["node_states"]["root/fast-b"]
    slow_c_state = run["node_states"]["root/slow-c"]
    join_state = run["node_states"]["root/final-join"]

    assert fast_a_state["status"] == "completed"
    assert fast_a_state["attempts"] == 1
    assert fast_b_state["attempts"] == 0
    assert fast_b_state["last_run_id"] is None
    assert fast_b_state["last_input_digest"] is None
    assert fast_b_state["status"] == "failed"
    assert join_state["attempts"] == 0
    assert join_state["status"] == "pending"

    # Original slow-c attempt is cleanly cancelled, committed, and auditable under agent_runs
    assert slow_c_state["attempts"] == 1
    assert slow_c_state["status"] == "cancelled"
    assert slow_c_state["last_run_id"]
    assert slow_c_state["last_input_digest"]
    inspected_slow = run_inspection.inspect_run(state, "scheduler-project", slow_c_state["last_run_id"])
    assert inspected_slow["run"]["status"] == "cancelled"

    # Zero phantom input directories created for rejected fast-b or final-join
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    input_names = [child.name for child in (run_dir / "inputs").iterdir()]
    assert len(input_names) == 2
    assert all("fast-b" not in name and "final-join" not in name for name in input_names)

    expected_reason = {
        "prompt-capacity": "cannot fit its complete prompt",
        "response-capacity": "prompt limit",
        "upstream-tampered": "cannot verify upstream evidence",
    }[fault]
    assert "fast-b" in (run["stop_reason"] or "")
    assert expected_reason in (run["stop_reason"] or "")
    assert 0.0 < float(run["execution_elapsed_seconds"]) <= wall_observed + 0.5
    assert _live_scheduler_threads() == []


def _make_gate_runner(
    called: list[str],
    slow_started: threading.Event,
    fast_a_committed: threading.Event,
):
    def runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        called.append(short)
        if short == "fast-a":
            assert slow_started.wait(timeout=5.0)
            time.sleep(0.04)
        elif short == "slow-c":
            slow_started.set()
            assert fast_a_committed.wait(timeout=5.0)
            time.sleep(0.05)
        return {"status": "succeeded", "result": {"summary": f"{short} ok", "verdict": "approve"}}

    return runner


def _make_node_commit_tracker(target_short: str, event_flag: threading.Event):
    def on_event(event: dict[str, Any]) -> None:
        if event.get("event") == "leaf_completed" and event.get("details", {}).get("short_node") == target_short:
            event_flag.set()

    return on_event


def _wait_until_stopped(stop_fn, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stop_fn():
            return True
        time.sleep(0.015)
    return False


def test_sliding_window_before_checkpoint_on_backfill(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)
    slow_started = threading.Event()
    fast_a_committed = threading.Event()
    called: list[str] = []
    runner = _make_gate_runner(called, slow_started, fast_a_committed)

    paused = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Respect before checkpoint on backfilled successor",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
            "checkpoints": {"fast-b": {"mode": "human", "when": "before"}},
        },
        options=engine.StartOptions(
            leaf_runner=runner,
            on_event=_make_node_commit_tracker("fast-a", fast_a_committed),
            heartbeat_interval_seconds=0,
        ),
    )
    assert paused["status"] == "awaiting_decision"
    assert paused["round"] == 1
    assert paused["pending_decision"]["short_node"] == "fast-b"
    assert paused["pending_decision"]["phase"] == "before"
    assert paused["in_flight_leaves"] == []
    assert paused["node_states"]["root/fast-a"]["status"] == "completed"
    assert paused["node_states"]["root/slow-c"]["status"] == "completed"
    assert paused["node_states"]["root/fast-b"]["attempts"] == 0
    assert "fast-b" not in called
    resumed = engine.decide_run(
        state,
        paused["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=paused["pending_decision"]["decision_id"],
            leaf_runner=runner,
            heartbeat_interval_seconds=0,
        ),
    )
    assert resumed["status"] == "completed"
    assert all(resumed["node_states"][leaf["path"]]["attempts"] == 1 for leaf in resumed["leaves"])
    assert _live_scheduler_threads() == []


def test_sliding_window_after_checkpoint_blocks_backfill(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)
    slow_started = threading.Event()
    fast_a_committed = threading.Event()
    called: list[str] = []
    runner = _make_gate_runner(called, slow_started, fast_a_committed)

    paused = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Respect after checkpoint on fast branch before backfilling successor",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
            "checkpoints": {"fast-a": {"mode": "human", "when": "after"}},
        },
        options=engine.StartOptions(
            leaf_runner=runner,
            on_event=_make_node_commit_tracker("fast-a", fast_a_committed),
            heartbeat_interval_seconds=0,
        ),
    )
    assert paused["status"] == "awaiting_decision"
    assert paused["round"] == 1
    assert paused["pending_decision"]["short_node"] == "fast-a"
    assert paused["pending_decision"]["phase"] == "after"
    assert paused["in_flight_leaves"] == []
    assert paused["node_states"]["root/slow-c"]["status"] == "completed"
    assert paused["node_states"]["root/fast-b"]["attempts"] == 0
    assert "fast-b" not in called
    resumed = engine.decide_run(
        state,
        paused["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=paused["pending_decision"]["decision_id"],
            leaf_runner=runner,
            heartbeat_interval_seconds=0,
        ),
    )
    assert resumed["status"] == "completed"
    assert all(resumed["node_states"][leaf["path"]]["attempts"] == 1 for leaf in resumed["leaves"])
    assert _live_scheduler_threads() == []


def test_sliding_window_live_stop_mid_backfill(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)
    slow_started = threading.Event()
    backfill_active = threading.Event()
    cancelled: list[str] = []
    cancel_lock = threading.Lock()

    def stop_mid_backfill_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "fast-a":
            assert slow_started.wait(timeout=5.0)
            return {"status": "succeeded", "result": {"summary": "fast-a done", "verdict": "approve"}}
        if short not in ("slow-c", "fast-b"):
            raise AssertionError(f"Unexpected downstream leaf after STOP: {short}")
        (slow_started if short == "slow-c" else backfill_active).set()
        if _wait_until_stopped(req["stop_requested"]):
            with cancel_lock:
                cancelled.append(short)
            return {"status": "cancelled", "error": f"stopped {short}"}
        return {"status": "succeeded", "result": {"summary": "unexpected finish"}}

    stop_init = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Live STOP while backfilled leaf and slow sibling are both active",
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 2},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    t_stop = threading.Thread(
        target=engine.advance_run,
        args=(state, stop_init["run_id"]),
        kwargs={"leaf_runner": stop_mid_backfill_runner},
        daemon=True,
    )
    t_stop.start()
    assert backfill_active.wait(timeout=5.0)
    live_mid = engine.inspect_run(state, stop_init["run_id"])
    assert sorted(item["short_node"] for item in live_mid["in_flight_leaves"]) == ["fast-b", "slow-c"]
    stop_ack = engine.stop_run(state, stop_init["run_id"], reason="Operator halted mid-backfill")
    assert stop_ack["status"] == "stopping"
    t_stop.join(timeout=5.0)
    assert not t_stop.is_alive()
    assert sorted(cancelled) == ["fast-b", "slow-c"]
    stopped_final = engine.inspect_run(state, stop_init["run_id"])
    assert stopped_final["status"] == "stopped"
    assert stopped_final["stop_reason"] == "Operator halted mid-backfill"
    assert stopped_final["round"] == 1
    assert stopped_final["in_flight_leaves"] == []
    assert stopped_final["node_states"]["root/fast-a"]["status"] == "completed"
    assert stopped_final["node_states"]["root/final-join"]["attempts"] == 0
    assert _live_scheduler_threads() == []


def test_sliding_window_wall_budget_exhaustion_during_backfill(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)
    tick = [1000.0]
    slow_started = threading.Event()

    def budget_exhaust_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "fast-a":
            assert slow_started.wait(timeout=5.0)
            tick[0] = 1009.5
            return {"status": "succeeded", "result": {"summary": "fast-a done", "verdict": "approve"}}
        if short == "slow-c":
            slow_started.set()
            if _wait_until_stopped(req["stop_requested"]):
                return {"status": "cancelled", "error": "cancelled on budget exhaustion"}
            return {"status": "succeeded", "result": {"summary": "should have cancelled"}}
        raise AssertionError(f"Leaf {short} must not start after wall_seconds exhaustion")

    budget_run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Exhaust wall_seconds during backfill",
            "budget": {"wall_seconds": 10, "max_concurrency": 2, "max_rounds": 2},
        },
        options=engine.StartOptions(
            leaf_runner=budget_exhaust_runner,
            clock=lambda: tick[0],
            heartbeat_interval_seconds=0,
        ),
    )
    assert budget_run["status"] == "awaiting_decision"
    assert budget_run["pending_decision"]["options"] == ["extend", "abort"]
    assert budget_run["round"] == 1
    assert "budget_exhausted" in (budget_run["stop_reason"] or "")
    assert budget_run["in_flight_leaves"] == []
    assert budget_run["node_states"]["root/fast-b"]["attempts"] == 0
    assert budget_run["node_states"]["root/slow-c"]["status"] == "cancelled"
    assert budget_run["execution_elapsed_seconds"] == 9.5
    assert _live_scheduler_threads() == []


def test_sliding_window_round_transition_request_changes(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)
    round_events = {1: (threading.Event(), threading.Event()), 2: (threading.Event(), threading.Event())}

    sizes = {}

    def multi_round_runner(req: dict[str, Any]) -> dict[str, Any]:
        sizes[req["round"], req["leaf"]["path"]] = (req["input_dir"] / "prompt.txt").stat().st_size
        short = req["leaf"]["short_path"]
        rnd = int(req["round"])
        slow_ev, fast_b_ev = round_events[rnd]
        if short == "fast-a":
            assert slow_ev.wait(timeout=5.0)
        elif short == "fast-b":
            fast_b_ev.set()
        elif short == "slow-c":
            slow_ev.set()
            assert fast_b_ev.wait(timeout=5.0)
        elif short == "final-join":
            verdict = "request-changes" if rnd == 1 else "approve"
            return {"status": "succeeded", "result": {"summary": f"round {rnd} {verdict}", "verdict": verdict}}
        return {"status": "succeeded", "result": {"summary": f"r{rnd}:{short}", "verdict": "approve"}}

    loop_run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Clean round transition after sliding-window backfill",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 2},
        },
        options=engine.StartOptions(leaf_runner=multi_round_runner, heartbeat_interval_seconds=0),
    )
    assert loop_run["status"] == "completed"
    assert loop_run["round"] == 2
    assert len(loop_run["round_history"]) == 1
    assert loop_run["in_flight_leaves"] == []
    assert all(loop_run["node_states"][leaf["path"]]["attempts"] == 2 for leaf in loop_run["leaves"])
    completed = [event["details"] for event in engine.read_run_events(state, loop_run["run_id"])["events"]
                 if event["event"] == "leaf_completed"]
    assert len(completed) == len(sizes) == 2 * len(loop_run["leaves"])
    for entry in completed:
        size = sizes[entry["round"], entry["node"]]
        limit = loop_run["admission"]["prompt_budgets"][entry["node"]]["effective_limit_bytes"]
        assert entry["resource_meter"] == {"elapsed_wall_ms": round(entry["elapsed_seconds"] * 1000),
                                            "prompt_bytes": size, "prompt_headroom_bytes": limit - size,
                                            "round_index": entry["round"]}
    assert engine.inspect_run(state, loop_run["run_id"])["resource_meter"] == {
        "completed_leaves": len(sizes), "round_index": 2, "total_prompt_bytes": sum(sizes.values()),
        "attempt_total_leaf_wall_ms": sum(entry["resource_meter"]["elapsed_wall_ms"] for entry in completed),
        "total_leaf_wall_ms": sum(entry["resource_meter"]["elapsed_wall_ms"] for entry in completed),
    }
    assert _live_scheduler_threads() == []


def test_backfill_prepare_crossing_wall_budget_rejects_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)
    tick = [1000.0]
    slow_started = threading.Event()
    observed_fast_b: list[dict[str, Any]] = []
    original_prepare = _dispatch.workflow_definitions.stage_manifest_input

    def slow_prepare(manifest: dict[str, Any], path: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        result = original_prepare(manifest, path, *args, **kwargs)
        if path == "root/fast-b":
            tick[0] = 1011.0
        return result

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "fast-a":
            assert slow_started.wait(timeout=5.0)
            tick[0] = 1004.0
            return {"status": "succeeded", "result": {"summary": "fast-a done", "verdict": "approve"}}
        if short == "slow-c":
            slow_started.set()
            if _wait_until_stopped(req["stop_requested"]):
                return {"status": "cancelled", "error": "cancelled on post-prepare budget exhaustion"}
            return {"status": "succeeded", "result": {"summary": "slow-c settled", "verdict": "approve"}}
        if short == "fast-b":
            observed_fast_b.append({"hard_timeout_seconds": req["hard_timeout_seconds"]})
        raise AssertionError(f"Unexpected leaf launch after wall deadline crossed: {short}")

    monkeypatch.setattr(_dispatch.workflow_definitions, "stage_manifest_input", slow_prepare)
    result = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Reject backfill when input preparation crosses wall_seconds deadline",
            "budget": {"wall_seconds": 10, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(
            leaf_runner=runner,
            clock=lambda: tick[0],
            heartbeat_interval_seconds=0,
        ),
    )

    assert observed_fast_b == []
    assert result["status"] == "awaiting_decision"
    assert result["pending_decision"]["kind"] == "budget_exhausted"
    assert "budget_exhausted" in (result["stop_reason"] or "")
    assert result["in_flight_leaves"] == []
    assert result["execution_elapsed_seconds"] == 11.0
    fast_b_state = result["node_states"]["root/fast-b"]
    assert fast_b_state["attempts"] == 0
    assert fast_b_state["last_run_id"] is None
    assert fast_b_state["timeout_reason"] == "wall_timeout"
    assert result["node_states"]["root/slow-c"]["status"] == "cancelled"
    run_dir = state.root / "autopilot" / "runs" / result["run_id"]
    input_names = [child.name for child in (run_dir / "inputs").iterdir()]
    assert len(input_names) == 2
    assert all("fast-b" not in name for name in input_names)
    assert _live_scheduler_threads() == []
@pytest.mark.parametrize(("dispatch_at", "expected_timeout"), [(8, 2), (9, 1), (11, None)])
def test_backfill_prepare_clamps_hard_timeout_to_live_remaining(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dispatch_at: int,
    expected_timeout: int | None,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)
    tick = [1000.0]
    slow_started = threading.Event()
    fast_b_launched = threading.Event()
    observed_timeouts: list[tuple[float, int | None]] = []
    original_prepare = _dispatch.workflow_definitions.stage_manifest_input

    def prepare_consuming_4s(manifest: dict[str, Any], path: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        result = original_prepare(manifest, path, *args, **kwargs)
        if path == "root/fast-b":
            tick[0] = 1008.0
        return result

    def observe_reservation(entry: dict[str, Any]) -> None:
        if entry["event"] == "leaf_dispatched" and entry["details"].get("node") == "root/fast-b":
            tick[0] = 1000.0 + dispatch_at

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "fast-a":
            assert slow_started.wait(timeout=20)
            tick[0] = 1004.0
        elif short == "fast-b":
            observed_timeouts.append((req["hard_timeout_seconds"], req["timeout"]))
            fast_b_launched.set()
        elif short == "slow-c":
            slow_started.set()
            if _sibling_timed_out(fast_b_launched, req):
                return {"status": "cancelled", "error": "stopped after the original sibling timed out"}
        return {"status": "succeeded", "result": {"summary": f"{short} ok", "verdict": "approve"}}

    monkeypatch.setattr(_dispatch.workflow_definitions, "stage_manifest_input", prepare_consuming_4s)
    result = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Clamp backfilled leaf hard_timeout_seconds to post-prepare live remaining wall time",
            "auto_accept": True,
            "budget": {"wall_seconds": 10, "leaf_timeout_seconds": 10, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(
            leaf_runner=runner,
            clock=lambda: tick[0],
            heartbeat_interval_seconds=0,
            on_event=observe_reservation,
        ),
    )

    _check_backfill_launch_budget(result, expected_timeout, observed_timeouts)


def _check_backfill_launch_budget(result, expected_timeout, observed_timeouts):
    assert result["node_states"]["root/fast-b"]["attempts"] == 1
    if expected_timeout is None:
        assert result["status"] == "awaiting_decision"
        assert result["pending_decision"]["options"] == ["extend", "abort"]
        assert result["node_states"]["root/fast-b"]["timeout_reason"] == "wall_timeout"
        assert "exhausted before leaf launch" in result["stop_reason"]
        assert observed_timeouts == []
    else:
        assert result["status"] == "completed"
        assert observed_timeouts == [(float(expected_timeout), expected_timeout)]
    assert _live_scheduler_threads() == []


def _sibling_timed_out(launched, request):
    deadline = time.monotonic() + 20
    while not launched.wait(timeout=0.02):
        if request["stop_requested"]():
            return True
        assert time.monotonic() < deadline
    return False


def _make_dynamic_after_runner(
    events: dict[str, threading.Event],
    r2_fast_b_called: list[bool],
):
    def runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        rnd = int(req["round"])
        if rnd == 1:
            if short == "fast-a":
                assert events["r1_slow_started"].wait(timeout=5.0)
            elif short in ("fast-b", "slow-c"):
                events["r1_fast_b_started" if short == "fast-b" else "r1_slow_started"].set()
                assert events["checkpoint_applied"].wait(timeout=5.0)
            elif short == "final-join":
                return {"status": "succeeded", "result": {"summary": "r1 revise", "verdict": "request-changes"}}
            return {"status": "succeeded", "result": {"summary": f"r1:{short}", "verdict": "approve"}}
        if short == "fast-a":
            assert events["r2_slow_started"].wait(timeout=5.0)
        elif short == "slow-c":
            events["r2_slow_started"].set()
            assert events["r2_fast_a_committed"].wait(timeout=5.0)
        elif short == "fast-b":
            r2_fast_b_called[0] = True
        return {"status": "succeeded", "result": {"summary": f"r2:{short}", "verdict": "approve"}}

    return runner


@pytest.mark.parametrize("slow_first", [False, True])
def test_dynamic_after_checkpoint_on_consumed_producer_applies_next_round(
    tmp_path: Path,
    slow_first: bool,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(
        state,
        tmp_path,
        workflow_id=f"asymmetric-dyn-after-{'slow-first' if slow_first else 'fast-first'}",
        slow_first=slow_first,
    )
    events = {
        "r1_slow_started": threading.Event(),
        "r1_fast_b_started": threading.Event(),
        "checkpoint_applied": threading.Event(),
        "r2_slow_started": threading.Event(),
        "r2_fast_a_committed": threading.Event(),
    }
    r2_fast_b_called = [False]
    runner = _make_dynamic_after_runner(events, r2_fast_b_called)

    def on_event(event: dict[str, Any]) -> None:
        details = event.get("details", {})
        if (
            event.get("event") == "leaf_completed"
            and details.get("short_node") == "fast-a"
            and details.get("round") == 2
        ):
            events["r2_fast_a_committed"].set()

    init_run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Dynamic after checkpoint on consumed producer applies only to next round",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 2},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    box: dict[str, Any] = {}

    def drive() -> None:
        box["result"] = engine.advance_run(state, init_run["run_id"], leaf_runner=runner, on_event=on_event)

    driver = threading.Thread(target=drive, daemon=True)
    driver.start()
    assert events["r1_fast_b_started"].wait(timeout=5.0)
    updated = engine.set_checkpoint(
        state,
        init_run["run_id"],
        "fast-a",
        mode="human",
        options=engine.CheckpointOptions(when="after"),
    )
    assert updated["checkpoint_changes"][-1]["applies_to"] == "next_round"
    events["checkpoint_applied"].set()
    driver.join(timeout=10.0)
    assert not driver.is_alive()

    paused_r2 = box["result"]
    assert paused_r2["status"] == "awaiting_decision"
    assert paused_r2["round"] == 2
    assert len(paused_r2["round_history"]) == 1
    assert paused_r2["pending_decision"]["short_node"] == "fast-a"
    assert paused_r2["pending_decision"]["phase"] == "after"
    assert r2_fast_b_called[0] is False
    assert paused_r2["node_states"]["root/fast-b"]["attempts"] == 1
    assert paused_r2["node_states"]["root/slow-c"]["status"] == "completed"

    final_run = engine.decide_run(
        state,
        paused_r2["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=paused_r2["pending_decision"]["decision_id"],
            leaf_runner=runner,
            heartbeat_interval_seconds=0,
        ),
    )
    assert final_run["status"] == "completed"
    assert final_run["round"] == 2
    assert r2_fast_b_called[0] is True
    assert all(final_run["node_states"][leaf["path"]]["attempts"] == 2 for leaf in final_run["leaves"])
    assert _live_scheduler_threads() == []


def test_prepare_phase2_exception_cleans_up_staged_input_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)
    init_run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Clean up staged input directories if Phase-2 preparation fails midway",
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    run_dir, run = _store.load_run_state(state, init_run["run_id"])
    ctx = _types.ExecContext(state, run_dir)
    initial_leaves = [leaf for leaf in run["leaves"] if leaf["short_path"] in ("fast-a", "slow-c")]
    original_prepare = _dispatch.workflow_definitions.stage_manifest_input
    call_count = [0]

    def fail_on_second(manifest: dict[str, Any], path: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        call_count[0] += 1
        if call_count[0] == 1:
            return original_prepare(manifest, path, *args, **kwargs)
        raise OSError("Simulated Phase-2 disk error")

    monkeypatch.setattr(_dispatch.workflow_definitions, "stage_manifest_input", fail_on_second)
    with pytest.raises(OSError, match="Simulated Phase-2 disk error"):
        _dispatch.prepare_tickets_locked(ctx, run, initial_leaves, verify_leaves=_scheduler.verify_dispatch_leaves)

    inputs_dir = run_dir / "inputs"
    assert not inputs_dir.exists() or list(inputs_dir.iterdir()) == []
    assert run["input_seq"] == 0
    assert all(run["node_states"][leaf["path"]]["attempts"] == 0 for leaf in initial_leaves)
    assert all(run["node_states"][leaf["path"]]["status"] == "pending" for leaf in initial_leaves)


def test_backfill_rejection_preserves_in_flight_needs_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = _install_asymmetric_dag_workflow(state, tmp_path)
    slow_started = threading.Event()
    captured: dict[str, dict[str, Any]] = {}
    cap_lock = threading.Lock()
    result_sha = "b" * 64
    capacity = 64_000

    def fake_run_input(_state: State, _project: str, input_dir: Path, **kwargs: Any) -> dict[str, Any]:
        inspected_in = workflow_definitions.inspect_input(input_dir)
        instance = str(inspected_in["request"]["instance"])
        with cap_lock:
            captured[kwargs["run_id"]] = {"instance": instance, "input": inspected_in}
        if instance == "root/fast-a":
            assert slow_started.wait(timeout=5.0)
            return {"status": "succeeded"}
        if instance == "root/slow-c":
            slow_started.set()
            assert _wait_until_stopped(kwargs["stop_requested"])
            return {"status": "unknown", "error": "indeterminate slow-c attempt"}
        raise AssertionError(f"Rejected leaf must never invoke backend: {instance}")

    def fake_inspect_run(_state: State, _project: str, run_id: str) -> dict[str, Any]:
        rec = captured[run_id]
        run_meta = engine.inspect_run(state, init_run["run_id"])
        return {
            "run": {
                "id": run_id,
                "status": "succeeded",
                "input_digest": rec["input"]["digest"],
                "result_sha256": result_sha,
                "role": "reviewer",
                "policy": {"mode": "text-only"},
                "project_revision": run_meta["project_revision"],
            },
            "input": {"available": True, **rec["input"]},
            "prompt": {"available": True},
            "result": {
                "available": True,
                "sha256": result_sha,
                "document": {
                    "summary": "fast-a oversized response",
                    "decision": "approve",
                    "artifacts": {"response": "x" * (capacity + 1)},
                },
            },
        }

    init_run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "mode": "text-only", "goal": "Preserve needs_reconciliation precedence over backfill rejection",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_prompt_bytes": capacity, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    monkeypatch.setattr(agent_runs, "run_input", fake_run_input)
    monkeypatch.setattr(run_inspection, "inspect_run", fake_inspect_run)

    settled = engine.advance_run(state, init_run["run_id"])
    assert settled["status"] == "needs_reconciliation"
    assert settled["reconciliation"]["node"] == "root/slow-c"
    assert [entry["short_node"] for entry in settled["in_flight_leaves"]] == ["slow-c"]
    assert settled["node_states"]["root/fast-a"]["status"] == "completed"
    assert settled["node_states"]["root/fast-b"]["attempts"] == 0
    assert settled["node_states"]["root/fast-b"]["status"] == "pending"
    run_dir = state.root / "autopilot" / "runs" / settled["run_id"]
    input_names = [child.name for child in (run_dir / "inputs").iterdir()]
    assert len(input_names) == 2
    assert all("fast-b" not in name for name in input_names)
    assert _live_scheduler_threads() == []


def test_source_excerpts_commit_blob_dirty_checkout_and_limits(tmp_path: Path):
    state, repo = _make_project(tmp_path)
    subprocess.run(["git", "config", "--local", "core.autocrlf", "false"], cwd=repo, check=True)
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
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
    for bad_spec in (
        {"path": "probe.txt", "start_line": 1, "end_line": 2, "source_commit": "f" * 40},
        {"path": "probe.txt", "start_line": 1, "end_line": 99},
        {"path": "probe.txt", "start_line": True, "end_line": 2},
        {"path": "link.txt", "start_line": 1, "end_line": 1},
        {"path": "binary.dat", "start_line": 1, "end_line": 1},
        {"path": "sub", "start_line": 1, "end_line": 1},
        {"path": "../secret.txt", "start_line": 1, "end_line": 1},
    ):
        with pytest.raises(ValueError):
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
        _snapshots.snapshot_initial_context(
            {**run["config"], "inputs": {**run["config"]["inputs"],
             "source_excerpts": [{"path": "large.txt", "start_line": 1, "end_line": 1}]}}, state.project("demo-proj"),
        )


def test_context_file_preserves_bom_and_trailing_bytes_in_the_leaf_task(tmp_path: Path):
    state, repo = _make_project(tmp_path)
    workflow = install_training_dag(state, tmp_path, require_flow_map=False)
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


def test_saved_flow_map_binding_must_match_verified_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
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
                    "baseline": {"raw_sha256": _DEMO_BASELINE_SHA},
                    "source": {"source_sha256": _DEMO_SOURCE_SHA},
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
    # Older saved leaf metadata did not carry the FlowMap binding.
    with pytest.raises(FlowMapBlocked, match="FlowMap binding differs from the frozen manifest"):
        _feedback._verify_frozen_flow_map_bindings(composition, [{"path": target["path"]}])
    for unavailable_path in ("root/retired-leaf", "root"):
        with pytest.raises(FlowMapBlocked, match="is not an Agent leaf in the frozen manifest"):
            _feedback._verify_frozen_flow_map_bindings(composition, [{"path": unavailable_path}])

    # Run a normal saved continuation with a refusal from the manifest binding check.
    def refuse_binding(_composition, leaves):
        path = leaves[0]["path"]
        raise _feedback.FlowMapBlockError(
            f"Autopilot leaf {path} is not an Agent leaf in the frozen manifest", reason="unverified-producer",
        )

    monkeypatch.setattr(_feedback, "_verify_frozen_flow_map_bindings", refuse_binding)
    result = engine.advance_run(
        state, run["run_id"], leaf_runner=lambda _request: pytest.fail("Rejected binding started an Agent"),
    )
    saved = engine.inspect_run(state, run["run_id"])
    assert result["run_id"] == saved["run_id"] == run["run_id"]
    assert saved["status"] == "failed" and saved["finished_at"]
    failed = saved["node_states"][run["leaves"][0]["path"]]
    assert failed["attempts"] == 0
    assert failed["flow_map_block"]["reason"] == "unverified-producer"


def test_dynamic_compiled_prompt_budgets_and_exact_shortfall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    state, _ = _make_project(tmp_path)
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Inspect dynamic compiled prompt budgets",
            "budget": {"max_prompt_bytes": 240_000},
            "routing": {
                "backend": "codex",
                "model": "gpt-6.2-sol",
                "effort": "max",
                "review_backend": "antigravity-cli",
                "allow_provider_switch": True,
                "backend_reason": "Compare codex vs antigravity-cli transport limits",
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    budgets = run["admission"]["prompt_budgets"]
    assert budgets["root/flow/map"]["config_limit_bytes"] == 240_000
    assert budgets["root/flow/map"]["effective_limit_bytes"] == 240_000
    assert budgets["root/measurement/review"]["config_limit_bytes"] == 240_000
    assert budgets["root/measurement/review"]["effective_limit_bytes"] == 190_000
    assert budgets["root/measurement/review"]["remaining_upstream_bytes"] == (
        190_000 - budgets["root/measurement/review"]["base_compiled_bytes"]
    )
    assert budgets["root/measurement/review"]["remaining_upstream_bytes"] > 0

    # Verify overflow diagnostics preserve full raw upstream response (zero truncation) & report exact shortfall
    bin_dir = tmp_path / "quota-bin"
    bin_dir.mkdir()
    big_body = "OVERFLOW_TOKEN_" + ("z" * 185_000)
    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys
_ = sys.stdin.read()
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
out_path.write_text(json.dumps({{"summary": "Oversized upstream", "artifacts": {{"response": {big_body!r}}}}}), encoding="utf-8")
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    if os.name != "nt":
        ov_run = engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": wf,
                "mode": "text-only", "goal": "Check exact shortfall error",
                "human_gates": ["analysis/design"],
                "budget": {"max_prompt_bytes": 240_000},
                "routing": {
                    "backend": "antigravity-cli",
                    "effort": "xhigh",
                    "allow_provider_switch": True,
                    "backend_reason": "test",
                },
            },
            options=engine.StartOptions(auto_advance=False),
        )
        # Use codex for flow/map so it produces 185k bytes, then check upstream quota on antigravity-cli analysis/design
        ov_run2 = engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": wf,
                "mode": "text-only", "goal": "Check exact shortfall error",
                "human_gates": ["analysis/design"],
                "budget": {"max_prompt_bytes": 180_000},
                "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "max", "allow_provider_switch": True, "backend_reason": "test"},
            },
        )
        assert ov_run2["status"] == "awaiting_decision"
        src_id = ov_run2["node_states"]["root/flow/map"]["last_run_id"]
        observed = run_inspection.inspect_run(state, "demo-proj", src_id)
        # Original upstream response preserved 100% untruncated on disk
        assert observed["result"]["document"]["artifacts"]["response"] == big_body
        capsys.readouterr()
        assert cli.main([
            "--home", str(state.root), "workflow", "autopilot", "decide", ov_run2["run_id"], "approve",
            "--decision-id", ov_run2["pending_decision"]["decision_id"],
        ]) == 1
        failed = json.loads(capsys.readouterr().out)
        assert failed["status"] == "failed"
        assert re.search(rf"root/analysis/design.*root/flow/map.*Run {src_id}.*shortfall \d+ bytes", failed["stop_reason"])
        assert ov_run["admission"]["prompt_budgets"]["root/analysis/design"]["effective_limit_bytes"] == 190_000


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real FlowMap gate verification")
def test_required_flow_map_full_contract_and_negative_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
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
        "baseline": {"raw_sha256": _DEMO_BASELINE_SHA},
        "source": {"source_sha256": _DEMO_SOURCE_SHA},
    }

    # 1) Missing original baseline/source identities -> admission explicitly reports incompatible + fails closed cleanly
    response_file.write_text(_DEMO_FLOW_MAP_RESPONSE, encoding="utf-8")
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
                "result": {"summary": "custom", "artifacts": {"response": _DEMO_FLOW_MAP_RESPONSE}},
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
        "source_sha256": _DEMO_SOURCE_SHA,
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
        "baseline_sha256": _DEMO_BASELINE_SHA,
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

    # 5) Invalid JSON -> missing-flow-map; schema-invalid JSON -> invalid-flow-map
    for bad_body, expected_reason in (("not-valid-json", "missing-flow-map"), ('{"kind": "wrong"}', "invalid-flow-map")):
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

    # 6) Standalone workflow declaring required_flow_map with no upstream producer -> unverified-producer
    install_training_dag(state, tmp_path / "workflows")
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
            **_RUN_FORMAT,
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


def test_advisory_blocker_handoffs_and_cli_tui_rendering(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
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

    # CLI & TUI rendering of admission sections + advisory blockers (and legacy run safety)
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

    # TUI panel renders advisory blockers cleanly on active run
    supervisor.open_session(state, supervisor.OpenSessionOptions(session_id="tui-admission", run_id=run["run_id"]))
    tui_sess = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo-proj", resume_session="tui-admission"), color=False)
    panel = tui_sess.handle_line("/autopilot panel")
    assert panel.status == "ok"
    assert "Coverage" in panel.output


def _install_mixed_skill_attachment_workflow(state: State, stage: Path, wf_id: str) -> str:
    from ergora.storage.assets import digest_tree

    def _import_agent(name: str, with_attachment: bool) -> dict[str, Any]:
        agent_dir = stage / name
        skill_dir = agent_dir / "skills" / f"{name}-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (agent_dir / "instructions.md").write_text("Follow all rules.\n", encoding="utf-8")
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}-skill\ndescription: Skill for {name}.\n---\nInline guidance.\n",
            encoding="utf-8",
        )
        if with_attachment:
            (skill_dir / "references").mkdir(parents=True, exist_ok=True)
            (skill_dir / "references" / "checklist.md").write_text("Checklist.\n", encoding="utf-8")
        skill_digest, _ = digest_tree(skill_dir)
        doc = {
            "schema_version": 1,
            "id": name,
            "version": "1.0.0",
            "description": f"Synthetic agent {name}",
            "roles": ["reviewer"],
            "specialties": ["review"],
            "backend": {"tool": "codex"},
            "resources": [
                {
                    "id": "inst",
                    "kind": "instructions",
                    "path": "instructions.md",
                    "sha256": hashlib.sha256((agent_dir / "instructions.md").read_bytes()).hexdigest(),
                },
                {
                    "id": f"{name}-skill",
                    "kind": "skill",
                    "path": f"skills/{name}-skill",
                    "digest": skill_digest,
                },
            ],
        }
        (agent_dir / "agent.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        return agent_definitions.import_bundle(state, agent_dir)

    attach_agent = _import_agent(f"{wf_id}-attach", with_attachment=True)
    clean_agent = _import_agent(f"{wf_id}-clean", with_attachment=False)
    read_perms = {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}
    limits = {"depth": 8, "instances": 32, "concurrency": 2, "material_bytes": 262144}
    wf_dir = stage / wf_id
    wf_dir.mkdir(parents=True, exist_ok=True)
    wf_doc = {
        "schema_version": 1,
        "id": wf_id,
        "version": "1.0.0",
        "description": "Synthetic workflow with one attached and one clean skill leaf.",
        "resources": [],
        "permissions": read_perms,
        "limits": limits,
        "inputs": ["task"],
        "outputs": {"result": {"node": "clean", "output": "result"}},
        "nodes": [
            {
                "id": "attached",
                "ref": {
                    "kind": "agent",
                    "id": attach_agent["definition"]["id"],
                    "version": attach_agent["definition"]["version"],
                    "digest": attach_agent["digest"],
                },
                "role": "reviewer",
                "depends_on": [],
                "inputs": {"task": {"input": "task"}},
                "permissions": read_perms,
            },
            {
                "id": "clean",
                "ref": {
                    "kind": "agent",
                    "id": clean_agent["definition"]["id"],
                    "version": clean_agent["definition"]["version"],
                    "digest": clean_agent["digest"],
                },
                "role": "reviewer",
                "depends_on": ["attached"],
                "inputs": {"task": {"input": "task"}},
                "permissions": read_perms,
            },
        ],
    }
    (wf_dir / "workflow.json").write_text(json.dumps(wf_doc, indent=2) + "\n", encoding="utf-8")
    workflow_definitions.import_bundle(state, wf_dir)
    return wf_id


def test_autopilot_admission_text_only_skill_attachment_diagnostics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import ergora.agents.mcp.scope as mcp_scope

    state, _ = _make_project(tmp_path)
    wf_id = _install_mixed_skill_attachment_workflow(state, tmp_path / "bundles", "attachment-review")
    code = "text_only_unreadable_skill_attachments"

    def admit(platform, *, backend="codex", mode="text-only"):
        config = {
            "project": "demo-proj", "workflow": wf_id, "goal": "Review Skill attachments", "mode": mode,
            "routing": {"backend": backend, "allow_provider_switch": True, "backend_reason": "Check attachment delivery"},
        }
        with monkeypatch.context() as diagnostic:
            diagnostic.setattr(mcp_scope, "sys", SimpleNamespace(platform=platform))
            if mode == "task-mcp":
                diagnostic.setattr(mcp_scope, "check_available", lambda: None)
            else:
                diagnostic.setattr(mcp_scope, "check_available", lambda: pytest.fail("Unexpected Task MCP admission"))
            run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
        return run, [item for item in run["admission"]["diagnostics"] if item["code"] == code]

    linux_run, (diag,) = admit("linux")
    attachment = f"skills/{wf_id}-attach-skill/references/checklist.md"
    assert diag["severity"] == "warning" and diag["leaf"] == "root/attached"
    assert diag["attachments"] == [attachment]
    assert "root/attached" in diag["message"] and attachment in diag["message"]
    assert "task-mcp" in diag["remediation"] and "readonly-tools" not in diag["remediation"]
    assert code in "\n".join(autopilot_cli.format_admission_lines(linux_run["admission"]))
    events = engine.read_run_events(state, linux_run["run_id"])["events"]
    assert any(item.get("code") == code for item in events[0]["details"]["diagnostics"])

    _, (agy_diag,) = admit("linux", backend="antigravity-cli")
    assert "--mode task-mcp with antigravity-cli" in agy_diag["remediation"]
    assert "readonly-tools" not in agy_diag["remediation"]
    assert "SKILL.md" in agy_diag["remediation"]
    scoped_run, mcp_diags = admit("linux", mode="task-mcp")
    assert mcp_diags == []
    attached = next(item for item in scoped_run["leaves"] if item["path"] == "root/attached")
    assert _agent_receipts.requires_mcp_receipt(scoped_run, attached)

    _, (win_diag,) = admit("win32")
    assert win_diag["leaf"] == "root/attached"
    assert "task-mcp" not in win_diag["remediation"]
    assert "readonly-tools" not in win_diag["remediation"]
    assert "SKILL.md" in win_diag["remediation"]


def _advisory(blocker, ref, direction="kernel", **extra):
    return {"blocker": blocker, "suggested_direction": direction, "evidence_ref": ref, **extra}


def _reference(**overrides):
    return {"producer_leaf": "root/a", "run": "r1", "round": 1, "local_id": "E1", **overrides}


def _json_fence(payload, tag="json"):
    return f"```{tag}\n{json.dumps(payload)}\n```\n"


def _flow_advisories(tmp_path, response):
    state, _ = _make_project(tmp_path)
    workflow = install_training_dag(state, tmp_path, require_flow_map=False)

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


@pytest.mark.parametrize("field", ["blocker", "needed_result"])
def test_start_run_rejects_unencodable_operator_carryover_before_allocation(tmp_path: Path, field: str):
    state, _ = _make_project(tmp_path)
    events = []
    carryover = {
        "producer_leaf": "root/author",
        "attempt": 1,
        "round": 1,
        "blocker": "检查记录",
        "suggested_direction": "分析",
        "needed_result": "复盘",
        "evidence_ref": "notes.md#L1",
    }
    carryover[field] += chr(0xD800)

    with pytest.raises(ValueError) as rejected:
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "evidence-report",
                "goal": "Verify carryover before reserving a run",
                "inputs": {"carryover_blockers": [carryover]},
            },
            options=engine.StartOptions(auto_advance=False, on_event=events.append),
        )

    assert events == []
    assert not (state.root / "autopilot" / "runs").exists()
    assert str(rejected.value) == f"inputs.carryover_blockers[].{field} must contain valid UTF-8 text"


@pytest.mark.parametrize(("routing", "message"), [
    ({"node_overrides": None}, "node_overrides must be a mapping"),
    ({"node_overrides": {"root/author\n": {"effort": "max"}}}, "Malformed leaf path"),
    ({"node_overrides": {"root/../map": {"effort": "max"}}}, "Malformed leaf path"),
    ({"node_overrides": {1: {"effort": "max"}}}, "keys must be strings"),
    ({"node_overrides": {"root/author": "max"}}, "must be a mapping"),
    ({"node_overrides": {"root/author": {"effort": "max", "unknown_key": "other"}}}, "Unknown key.*unknown_key"),
    ({"node_overrides": {"root/author": {"backend": ""}}}, "backend must be a non-empty string"),
    ({"node_overrides": {"root/author": {"model": ""}}}, "model must be a non-empty string"),
    ({"node_overrides": {"root/author": {"effort": 1}}}, "effort must be one of"),
    ({"node_overrides": {"root/author": {"effort": "strong"}}}, "effort must be one of"),
    ({"backend_configs": {"claude-code": "config.toml"}}, "Unknown key.*claude-code"),
    ({"backend_configs": {"codex": None}}, "must be a non-empty path string"),
    ({"backend_configs": {"codex": 4}}, "must be a non-empty string"),
    ({"backend_configs": {"codex": "one.toml"}, "codex_config": "two.toml"}, "disagree"),
])
def test_routing_extension_objects_are_closed(routing, message):
    with pytest.raises(ValueError, match=message):
        profiles.normalize_config({"project": "demo-proj", "workflow": "evidence-report", "routing": routing})


@pytest.mark.parametrize(("suffix", "routing"), [
    (".json", '{"node_overrides":{"root/author":{"effort":"max"},"root/author":{"effort":"high"}}}'),
    (".yaml", '{node_overrides: {root/author: {effort: max, effort: high}}}'),
])
def test_parse_config_rejects_duplicate_override_keys(suffix, routing):
    raw = ('{"project":"demo-proj","workflow":"evidence-report","routing":' + routing + "}").encode()
    with pytest.raises(ValueError, match="[Dd]uplicate"):
        profiles.parse_config_bytes(raw, suffix)


def test_routing_extensions_round_trip_and_empty_fields_preserve_profile_digest(tmp_path):
    state, _ = _make_project(tmp_path)
    base = {"project": "demo-proj", "workflow": "evidence-report"}
    legacy_routing = {"codex_config": "codex.toml"}
    legacy = profiles.save_profile(state, "routing-profile", {**base, "routing": legacy_routing})
    empty_maps = {**legacy_routing, "node_overrides": {}, "backend_configs": {}}
    saved = profiles.save_profile(state, "routing-profile", {**base, "routing": empty_maps})
    assert saved["config_sha256"] == legacy["config_sha256"]
    routing = {
        **legacy_routing,
        "backend_configs": {"codex": "codex.toml"},
        "node_overrides": {"root/author": {"effort": "max"}},
    }
    saved = profiles.save_profile(state, "routing-profile", {**base, "routing": routing})
    loaded = profiles.load_profile(state, "routing-profile")
    assert loaded["config"] == saved["config"]
    assert all(loaded["config"]["routing"][key] == value for key, value in routing.items())
    assert profiles.parse_config_bytes(profiles.export_profile_yaml(loaded).encode(), ".yaml") == loaded["config"]


@pytest.mark.parametrize(("paths", "message"), [
    (["root/author", "root/group/typo"], "unknown leaf path.*root/group/typo"),
    (["root"], "unknown leaf path.*root"),
    (["root/group"], "unknown leaf path.*root/group"),
    (["root/gather"], "unknown leaf path.*root/gather"),
])
def test_node_overrides_validate_original_workflow_before_dispatch(tmp_path, paths, message):
    state, _ = _make_project(tmp_path)
    with pytest.raises(ValueError, match=message):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "evidence-report",
                "goal": "Inspect the compiled routes",
                "routing": {"node_overrides": {path: {"effort": "max"} for path in paths}},
            },
            options=engine.StartOptions(auto_advance=False),
        )
    assert not (state.root / "autopilot" / "runs").exists()


def test_node_overrides_drive_mixed_admission_and_dispatch_after_reload(tmp_path, ambient_provider):
    state, _ = _make_project(tmp_path)
    explicit = tmp_path / "explicit.toml"
    explicit.write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")
    expected_efforts = {
        "root/flow/map": "ultra",
        "root/analysis/design": "xhigh",
        "root/analysis/profile": "max",
        "root/kernel/assess": "xhigh",
        "root/measurement/review": "xhigh",
    }
    overrides = {path: {"effort": expected_efforts[path]} for path in (
        "root/flow/map", "root/analysis/design", "root/kernel/assess", "root/measurement/review",
    )}
    started = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": install_training_dag(state, tmp_path, require_flow_map=False),
            "goal": "Review measured results",
            "auto_accept": True,
            "budget": {"max_prompt_bytes": 240_000},
            "routing": {
                "effort": "max", "review_effort": "high", "node_overrides": overrides,
                "backend_configs": {"codex": str(explicit)},
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    rows = started["admission"]["routes"]
    requested = {row["path"]: row["requested_effort"] for row in rows}
    assert requested == {row["path"]: row["effective_effort"] for row in rows} == expected_efforts
    assert {row["tool"] for row in rows} == {"codex", "antigravity-cli"}
    assert started["admission"]["prompt_budgets"]["root/measurement/review"]["effective_limit_bytes"] == 190_000

    dispatched = {}

    def runner(request):
        route = request["routing"]
        assert route["codex_config"] == explicit
        dispatched[request["leaf"]["path"]] = route["effort"]
        return {"status": "succeeded", "result": {"summary": "Reviewed", "verdict": "approve"}}

    finished = engine.advance_run(state, started["run_id"], leaf_runner=runner)
    assert finished["status"] == "completed", finished["stop_reason"]
    assert finished["admission"]["routes"] == rows
    assert dispatched == expected_efforts


def test_node_effort_below_floor_identifies_leaf_and_role_before_dispatch(tmp_path):
    state, _ = _make_project(tmp_path)
    with pytest.raises(
        ValueError,
        match=r"root/author.*role=inspector.*requires reasoning_effort at least xhigh",
    ):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "evidence-report",
                "goal": "Check the report inspector floor",
                "routing": {"node_overrides": {"root/author": {"backend": "codex", "model": "gpt-6.3-astra", "effort": "high"}}},
            },
        )
    assert not (state.root / "autopilot" / "runs").exists()


def test_admitted_fan_in_budget_matches_compiler_and_exposes_signed_shortfall(tmp_path):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": _install_asymmetric_dag_workflow(state, tmp_path),
            "goal": "Inspect UTF-8 evidence 审查\nwith a second line",
            "budget": {"max_prompt_bytes": 40_000},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    path = "root/final-join"
    manifest = state.root / "autopilot" / "runs" / run["run_id"] / "manifest"
    composition = workflow_definitions.inspect_manifest(manifest, material=True)["composition"]
    leaf = next(leaf for leaf in run["leaves"] if leaf["path"] == path)
    task = _tasks.build_leaf_task(run, leaf)
    request, prompt = workflow_definitions.compile_input(
        composition, path, task.content, 40_000, shared_task_bytes=task.shared_size,
    )
    budget = run["admission"]["prompt_budgets"][path]
    assert budget["exact_base_bytes"] == budget["base_compiled_bytes"] == request["prompt_bytes"] == len(prompt)
    assert budget["upstream_count"] == 2
    assert budget["base_headroom_bytes"] == 40_000 - len(prompt)
    assert budget["estimated_per_upstream_headroom_bytes"] == (40_000 - len(prompt)) // 2
    warning, = [diag for diag in run["admission"]["diagnostics"] if diag["code"] == "low_fan_in_prompt_headroom"]
    assert warning["leaf_path"] == path and warning["severity"] == "warning"
    assert "Pre-run estimate" in warning["message"]
    assert run["status"] == "running"

    run["config"]["budget"]["max_prompt_bytes"] = len(prompt) - 1
    tight_budgets = _capacity.compute_initial_prompt_budgets(run, composition)
    assert tight_budgets[path]["base_headroom_bytes"] == -1
    assert tight_budgets[path]["remaining_upstream_bytes"] == 0
    assert tight_budgets[path]["estimated_per_upstream_headroom_bytes"] == -1
    with pytest.raises(ValueError, match=r"base_headroom_bytes=-\d+"):
        _capacity.check_initial_prompt_capacity(run, composition, tight_budgets)


@pytest.mark.skipif(sys.platform != "linux", reason="Native preset admission requires Linux")
@pytest.mark.parametrize("effort", ["medium", "high"])
@pytest.mark.parametrize(("workflow", "path"), [
    ("evidence-report", "root/author"),
    ("template-forge", "root/author-and-pack"),
])
def test_mechanical_preset_accepts_effort_only_override(tmp_path, workflow, path, effort):
    state, repo = _make_project(tmp_path)
    cfg = {"project": "demo-proj", "workflow": workflow, "goal": "Check effort",
           "routing": {"node_overrides": {path: {"effort": effort}}}}
    if workflow == "template-forge":
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit", "--allow-empty", "-qm", "baseline"], cwd=repo, check=True)
        cfg["workspace_dir"] = str(repo)
    opts = engine.StartOptions(auto_advance=False)
    if workflow == "evidence-report":
        with pytest.raises(ValueError, match=f"root/author.*conflicts with --effort={effort}.*--effort=xhigh"):
            engine.start_run(state, raw_config=cfg, options=opts)
        return
    if workflow == "template-forge" and effort == "medium":
        with pytest.raises(ValueError, match="requires reasoning_effort at least high"):
            engine.start_run(state, raw_config=cfg, options=opts)
        return
    run = engine.start_run(state, raw_config=cfg, options=opts)
    route = next(item for item in run["admission"]["routes"] if item["path"] == path)
    if workflow == "template-forge":
        assert route["tool"] == "codex"
    assert route["model"] == ("gpt-6.3-astra" if workflow == "template-forge" else f"gemini-4-neon-{effort}")
    assert route["requested_effort"] == route["effective_effort"] == effort


def test_node_effort_precedes_fixed_model_validation(tmp_path):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "evidence-report",
            "goal": "Validate the selected fixed-effort route",
            "routing": {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-xhigh",
                "effort": "high",
                "allow_provider_switch": True,
                "backend_reason": "Use the selected model for the flow analysis",
                "node_overrides": {"root/author": {"effort": "xhigh"}},
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    route, = run["admission"]["routes"]
    assert route["tool"] == "antigravity-cli"
    assert route["requested_effort"] == route["effective_effort"] == "xhigh"


@pytest.mark.parametrize(("workflow", "scoped"), [("evidence-report", False), ("test-training-dag", True)])
def test_opening_leaf_scope_and_exact_prompt_boundary(tmp_path, workflow, scoped):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    config = {"project": "demo-proj", "workflow": workflow, "goal": "测量 UTF-8 边界" * 64}
    options = engine.StartOptions(auto_advance=False)
    run = engine.start_run(state, raw_config=config, options=options)
    assert run["render_policy"] == workflow_definitions.RENDER_POLICY
    composition = workflow_definitions.inspect_manifest(
        _store.run_dir(state, run["run_id"]) / "manifest", material=True,
    )["composition"]
    assert (len(run["leaves"]) > 1) == scoped
    prompts = []
    sizes = []
    for leaf in run["leaves"]:
        path = leaf["path"]
        goal = config["goal"]
        task = _tasks.build_leaf_task(run, leaf)
        request, prompt = workflow_definitions.compile_input(
            composition, path, task.content, 262_144, shared_task_bytes=task.shared_size,
        )
        assert prompt.index(goal.encode()) < prompt.index(f"Target Leaf: {path}".encode())
        assert (workflow_definitions.LEAF_SCOPE_NOTE.encode() in prompt) == scoped
        assert request["prompt_bytes"] == run["admission"]["prompt_budgets"][path]["base_compiled_bytes"]
        prompts.append(prompt)
        sizes.append(request["prompt_bytes"])
    if scoped:
        shared_goal = config["goal"].encode()
        prefix = prompts[0][:prompts[0].index(shared_goal) + len(shared_goal)]
        assert len(prefix) > 1024 and all(prompt.startswith(prefix) for prompt in prompts)
    limit = max(sizes)
    exact = engine.start_run(state, raw_config={**config, "budget": {"max_prompt_bytes": limit}}, options=options)
    assert min(item["base_headroom_bytes"] for item in exact["admission"]["prompt_budgets"].values()) == 0
    with pytest.raises(ValueError, match=r"base_headroom_bytes=-1"):
        engine.start_run(state, raw_config={**config, "budget": {"max_prompt_bytes": limit - 1}}, options=options)


def test_redeclared_root_instructions_share_one_prefix_across_siblings(base):
    state, reviewer, directory = base
    agent = agent_definitions.import_bundle(state, EXAMPLES / "agents/validation-implementer")
    root = workflow_definition("shared-instructions", [
        workflow_leaf("review", reviewer),
        {**workflow_leaf("validate", workflow_ref(agent, "agent")), "role": "implementer"},
    ])
    resource = agent["definition"]["resources"][0]
    root["resources"] = [resource]
    source = write_bundle(directory / "shared-instructions", root)
    instructions = (EXAMPLES / "agents/validation-implementer" / resource["path"]).read_bytes()
    (source / resource["path"]).write_bytes(instructions)
    workflow_definitions.import_bundle(state, source)
    grant = {"schema_version": 1, "permissions": root["permissions"], "limits": root["limits"]}
    compiled = workflow_definitions.preview(state.root, root["id"], root["version"], grant)
    shared = b"Frozen task\n\n"
    prefixes = []
    for path in ("root/review", "root/validate"):
        tail = f"Target Leaf: {path}".encode()
        _, prompt = workflow_definitions.compile_input(compiled, path, shared + tail, 262_144, shared_task_bytes=len(shared))
        prefix, found, remainder = prompt.partition(shared)
        assert found and instructions.strip() in prefix and prompt.endswith(tail)
        assert (b"Additional sources for validation-instructions:" in remainder) == (path == "root/validate")
        prefixes.append(prefix)
    assert prefixes[0] == prefixes[1]


def _prepare_review_inputs(state, run):
    directory, frozen = _store.load_run_state(state, run["run_id"])
    with _store.state_lock(directory):
        tickets = _dispatch.prepare_tickets_locked(
            _types.ExecContext(state, directory), frozen, frozen["leaves"], verify_leaves=_scheduler.verify_dispatch_leaves,
        )
    assert tickets
    return tickets


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP scope admission requires Linux or WSL2")
def test_scoped_evidence_uses_frozen_files_and_reduces_compiled_bytes(tmp_path, record_property):
    pytest.importorskip("mcp")
    state, _ = _make_project(tmp_path)
    first, second = (tmp_path / name / "metrics.txt" for name in ("one", "two"))
    bodies = (("\ufeff测量  \r\n" * 1024).encode(), b"other evidence\r\n" * 512)
    for path, raw in zip((first, second), bodies, strict=True):
        path.parent.mkdir()
        path.write_bytes(raw)
    config = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Review baseline", "mode": "task-mcp",
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "max",
                          "allow_provider_switch": True, "backend_reason": "Read frozen evidence"}}
    options = engine.StartOptions(auto_advance=False, evidence_files=(first, second, first))
    run = engine.start_run(state, raw_config=config, options=options)
    first.write_text("changed on disk", encoding="utf-8")
    second.unlink()
    leaf, = run["leaves"]
    mode_task = _tasks.build_leaf_task({**run, "config": {**run["config"], "mode": "text-only"}}, leaf)
    assert all(raw in mode_task.content for raw in bodies)
    inline = mode_task.content

    def inspect_dispatch(attempt):
        prepared = workflow_definitions.inspect_input(attempt["input_dir"], material=True)
        request = prepared["request"]
        task = (attempt["input_dir"] / "task.txt").read_bytes()
        assert attempt["input_digest"] == prepared["digest"]
        index = request["operator_evidence"]
        expected = []
        for ordinal, raw in enumerate((*bodies, bodies[0]), 1):
            digest = hashlib.sha256(raw).hexdigest()
            uri = f"operator-evidence/{ordinal:04d}/{digest}.txt"
            expected.append({"ordinal": ordinal, "name": first.name, "size": len(raw), "sha256": digest, "uri": uri})
            handle = request["attachment_inventory"]["files"][uri]
            assert workflow_definitions.read_attachment(Path(prepared["inventory_root"]), handle) == raw
        assert index == expected == [json.loads(line) for line in task.splitlines() if line.startswith(b"{")]
        assert all(raw not in task for raw in bodies)
        assert str(first.parent).encode() not in task and b"changed on disk" not in task
        comparison, _ = workflow_definitions.compile_input(prepared["composition"], leaf["path"], inline, request["max_prompt_bytes"])
        assert request["prompt_bytes"] == run["admission"]["prompt_budgets"][leaf["path"]]["base_compiled_bytes"]
        assert comparison["prompt_bytes"] - request["prompt_bytes"] > sum(map(len, bodies))
        record_property("inline_prompt_bytes", comparison["prompt_bytes"])
        record_property("scoped_prompt_bytes", request["prompt_bytes"])
        return _report_success("Read frozen evidence")

    ticket, = _prepare_review_inputs(state, run)
    inspect_dispatch(vars(ticket))


@pytest.mark.parametrize(("override", "message"), [
    ({}, "at least one of backend, model, effort, or mode"),
    ({"mode": "native"}, "mode must be one of"),
    ({"mode": "readonly-tools"}, "mode must be one of"),
    ({"mode": None}, "mode must be one of"),
    ({"mode": ["text-only"]}, "mode must be one of"),
    ({"mode": "text-only", "tool": "codex"}, "Unknown key.*tool"),
    ({"mode": "text-only", "api_token": "value"}, "credential fields"),
])
def test_leaf_mode_override_schema_rejects_invalid_fields(override, message):
    with pytest.raises(ValueError, match=message):
        profiles.normalize_config({
            "project": "demo-proj", "workflow": "evidence-report",
            "routing": {"node_overrides": {"root/author": override}},
        })


def test_leaf_mode_profile_preserves_only_explicit_fields():
    base = {"project": "demo-proj", "workflow": "evidence-report"}
    legacy = profiles.normalize_config(base)
    empty = profiles.normalize_config({**base, "routing": {"node_overrides": {}}})
    assert "node_overrides" not in empty["routing"]
    assert canonical_sha256(empty) == canonical_sha256(legacy)
    assert legacy["mode_defaulted"] is True
    explicit = profiles.normalize_config({**base, "mode": "text-only"})
    disabled = profiles.normalize_config({**base, "project_skills": False})
    assert profiles.parse_config_bytes(profiles.export_profile_yaml(disabled).encode(), ".yaml")["project_skills"] is False
    assert explicit["project_skills"] is True and "max_concurrency" in explicit["budget"]["defaulted_fields"]
    assert "mode_defaulted" not in explicit and explicit["mode"] == "text-only"
    assert canonical_sha256(explicit) == "f507e2f23036d8fb41582b7f094312b18ff44a4a88f88e3902b381a169252b3e"
    assert profiles.export_profile_yaml(empty).encode() == profiles.export_profile_yaml(legacy).encode()

    overrides = {
        "root/api-token": {"mode": "task-mcp"},
        "root/design": {"effort": "max"},
        "root/review": {"effort": "xhigh", "mode": "text-only"},
    }
    config = profiles.normalize_config({**base, "routing": {"node_overrides": overrides}})
    assert config["routing"]["node_overrides"] == overrides
    assert profiles.parse_config_bytes(profiles.export_profile_yaml(config).encode(), ".yaml") == config


def test_mixed_leaf_modes_dispatch_with_admitted_prompt_limits_after_reload(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    overrides = {
        "root/analysis/design": {"mode": "text-only"},
        "root/kernel/assess": {"mode": "text-only"},
        "root/measurement/review": {"mode": "text-only", "effort": "xhigh"},
    }
    expected = {
        "root/flow/map": ("codex", "task-mcp", 240_000),
        "root/analysis/design": ("antigravity-cli", "text-only", 190_000),
        "root/analysis/profile": ("codex", "task-mcp", 240_000),
        "root/kernel/assess": ("antigravity-cli", "text-only", 190_000),
        "root/measurement/review": ("antigravity-cli", "text-only", 190_000),
    }
    started = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj", "workflow": install_training_dag(state, tmp_path, require_flow_map=False),
            "goal": "Review the proposal", "mode": "task-mcp", "auto_accept": True,
            "budget": {"max_prompt_bytes": 240_000}, "routing": {"node_overrides": overrides},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    admission = started["admission"]
    assert {
        row["path"]: (row["tool"], row["mode"], admission["prompt_budgets"][row["path"]]["effective_limit_bytes"])
        for row in admission["routes"]
    } == expected
    for row in admission["routes"]:
        assert row["mode_source"] == ("routing.node_overrides" if row["path"] in overrides else "mode")
        if row["path"] == "root/analysis/design":
            assert row["source"] == "definition-selected" and row["requested_effort"] is None
    assert "workspace" not in started
    dispatched = {}

    def runner(request):
        assert "expected_workspace" not in request
        dispatched[request["leaf"]["path"]] = request["mode"]
        return {"status": "succeeded", "result": {"summary": "Reviewed", "verdict": "approve"}}

    finished = engine.advance_run(state, started["run_id"], leaf_runner=runner)
    assert finished["status"] == "completed", finished["stop_reason"]
    assert finished["admission"] == admission
    assert dispatched == {path: mode for path, (_, mode, _) in expected.items()}


@pytest.mark.parametrize(("selection", "details"), [
    (("test-training-dag", "root/analysis/design", "task-mcp"), ("experiment-planner", "antigravity-cli", "requires Linux")),
    (("test-training-dag", "root/flow/map", "task-mcp"), ("performance-analyst", "codex", "requires Linux")),
    (("test-workspace-work", "root/implement", "task-mcp"), ("implementer", "codex", "cannot satisfy write")),
])
def test_leaf_mode_incompatibility_fails_before_run_allocation(tmp_path, monkeypatch, selection, details):
    state, _ = _make_project(tmp_path)
    workflow, path, mode = selection
    if workflow == "test-workspace-work":
        install_workspace_workflow(state, tmp_path / "workflows")
    else:
        install_training_dag(state, tmp_path / "workflows")
    monkeypatch.setattr(mcp_scope, "sys", SimpleNamespace(platform="win32"))
    with pytest.raises(ValueError) as rejected:
        engine.start_run(state, raw_config={
            "project": "demo-proj", "workflow": workflow, "goal": "Check route capabilities",
            "routing": {"node_overrides": {path: {"mode": mode}}},
        })
    assert all(field in str(rejected.value) for field in (path, mode, *details))
    assert not (state.root / "autopilot" / "runs").exists()
    assert run_inspection.runs(state, "demo-proj") == []


@pytest.mark.parametrize(("path", "mode", "owner", "reason"), [
    ("root/group/missing", "task-mcp", False, "unknown leaf path.*root/group/missing"),
    ("root/author", "readonly-tools", True, "mode must be one of"),
])
def test_invalid_leaf_mode_override_rejected_before_run_allocation(tmp_path, path, mode, owner, reason):
    state, _ = _make_project(tmp_path)
    config = {
        "project": "demo-proj", "workflow": "evidence-report", "goal": "Select a leaf",
        "routing": {"node_overrides": {path: {"mode": mode}}},
    }
    if owner:
        config["mode"] = "text-only"
    with pytest.raises(ValueError, match=reason):
        engine.start_run(state, raw_config=config, options=engine.StartOptions(owner_receipts=owner, auto_advance=not owner))
    assert not (state.root / "autopilot" / "runs").exists()


def test_leaf_mode_override_enforces_adapter_prompt_capacity(tmp_path):
    state, repo = _make_project(tmp_path)
    names = ["first.txt", "second.txt", "third.txt"]
    for name in names:
        (repo / name).write_bytes(b"x" * 64_000)
    with pytest.raises(ValueError, match=r"root/author: Antigravity text-only compiled prompt.*190,000-byte limit"):
        engine.start_run(state, raw_config={
            "project": "demo-proj", "workflow": "evidence-report", "goal": "Read the supplied context",
            "mode": "task-mcp", "budget": {"max_prompt_bytes": 240_000}, "inputs": {"context_files": names},
            "routing": {
                "backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
                "allow_provider_switch": True, "backend_reason": "Review the context",
                "node_overrides": {"root/author": {"mode": "text-only"}},
            },
        })
    assert engine.list_runs(state) == []
    assert run_inspection.runs(state, "demo-proj") == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backend")
def test_mixed_leaf_modes_verify_original_producer_evidence(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    workflow = _install_mixed_skill_attachment_workflow(state, tmp_path / "bundles", "mode-review")
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_stub_cli(bin_dir, "codex", """
import json, pathlib, sys
sys.stdin.read()
result = {"summary": "Checked", "decision": "approve", "artifacts": {"response": "Original producer evidence"}}
output = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
output.write_text(json.dumps(result), encoding="utf-8")
print(json.dumps({"type": "turn.completed"}))
""")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    run = engine.start_run(state, raw_config={
        "project": "demo-proj", "workflow": workflow, "goal": "Review the original evidence",
        "mode": "task-mcp", "human_gates": ["root/clean"], "auto_accept": True,
        "routing": {"node_overrides": {"root/attached": {"mode": "text-only"}}},
    })
    assert run["status"] == "awaiting_decision", run["stop_reason"]
    warnings = [d for d in run["admission"]["diagnostics"] if d["code"] == "text_only_unreadable_skill_attachments"]
    assert [d["leaf"] for d in warnings] == ["root/attached"]
    producer = run["node_states"]["root/attached"]
    observed = run_inspection.inspect_run(state, "demo-proj", producer["last_run_id"])
    assert observed["run"]["policy"]["mode"] == "text-only"

    def consume(request):
        assert request["mode"] == "task-mcp"
        assert producer["output_sha256"] in request["task_text"]
        assert "Original producer evidence" in request["task_text"]
        return {"status": "succeeded", "result": {"summary": "Reviewed", "verdict": "approve"}}

    finished = engine.decide_run(state, run["run_id"], "approve", engine.DecisionOptions(leaf_runner=consume))
    assert finished["status"] == "completed", finished["stop_reason"]


def test_review_leaves_budget_defaults_and_coverage_classification(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    cfg = profiles.normalize_config({
        "project": "demo-proj",
        "workflow": "engineering-review",
        "goal": "Review candidate diff",
    })
    assert cfg["budget"]["wall_seconds"] == profiles.REVIEW_DEFAULT_WALL_SECONDS
    assert cfg["budget"]["inactivity_timeout_seconds"] == profiles.DEFAULT_INACTIVITY_TIMEOUT_SECONDS
    assert cfg["budget"]["max_rounds"] == profiles.REVIEW_DEFAULT_MAX_ROUNDS
    assert profiles.normalize_config(cfg) == cfg

    explicit = profiles.normalize_config({
        "project": "demo-proj",
        "workflow": "engineering-review",
        "goal": "Explicit budget wins",
        "budget": {"wall_seconds": 900, "inactivity_timeout_seconds": 300, "max_rounds": 2},
    })
    assert explicit["budget"]["wall_seconds"] == 900
    assert explicit["budget"]["inactivity_timeout_seconds"] == 300
    assert explicit["budget"]["max_rounds"] == 2

    started = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    assert started["config"]["inputs"]["extra"]["review_scope"] == "static-only"
    assert started["admission"]["review_scope"] == "static-only"
    assert started["admission"]["effective_max_concurrency"] == started["config"]["budget"]["max_concurrency"] == 4
    for raw, option in (({**cfg, "budget": {"max_concurrency": 2}}, None), (cfg, 2)):
        pinned = engine.start_run(state, raw_config=raw, options=engine.StartOptions(auto_advance=False, max_concurrency=option))
        assert pinned["admission"]["effective_max_concurrency"] == 2
        assert "max_concurrency" not in pinned["config"]["budget"]["defaulted_fields"]
    coverage = started["admission"]["coverage"]
    assert coverage["coverage_status"] == "review-leaves"
    assert coverage["kind"] == "review-leaves"
    assert len(coverage["declared_leaves"]) == 4
    diag_codes = {item["code"] for item in started["admission"]["diagnostics"]}
    assert "workflow_coverage_unclassified" not in diag_codes
    rendered = autopilot_cli.format_run_human(started)
    assert "status=review-leaves | review_leaves=4" in rendered
    assert "static-only" in rendered


@pytest.mark.parametrize("invalid", ["invalid", "", None, True, 3, ["verified-ci"]])
def test_invalid_review_scope_rejected_before_dispatch(tmp_path, invalid):
    state, _ = _make_project(tmp_path)
    with pytest.raises(ValueError, match=r"inputs\.extra\.review_scope"):
        engine.start_run(state, raw_config={**_REVIEW_CONFIG, "inputs": {"extra": {"review_scope": invalid}}},
                         options=engine.StartOptions(auto_advance=False))


def test_node_overrides_heterogeneous_backend_model_routing_and_preflight(tmp_path: Path, monkeypatch):
    state, _ = _make_project(tmp_path)
    cfg = profiles.normalize_config({
        "project": "demo-proj",
        "workflow": "engineering-review",
        "goal": "Mix Gemini and Codex across review axes",
        "mode": "text-only",
        "routing": {
            "backend": "antigravity-cli",
            "model": "gemini-4-neon-high",
            "allow_provider_switch": True,
            "backend_reason": "Route correctness to Codex while keeping other axes on Gemini",
            "node_overrides": {
                "root/correctness": {"backend": "codex", "model": "gpt-6.2-astra", "effort": "xhigh", "mode": "text-only"},
                "root/architecture": {"backend": "codex"},
            },
        },
    })
    corr_route = _routing.routing_for_leaf(cfg["routing"], "reviewer", leaf_path="root/correctness")
    assert (corr_route["backend"], corr_route["model"], corr_route["effort"]) == ("codex", "gpt-6.2-astra", "xhigh")
    arch_route = _routing.routing_for_leaf(cfg["routing"], "reviewer", leaf_path="root/architecture")
    assert arch_route["backend"] == "codex" and arch_route["model"] is None and arch_route["effort"] is None
    cq_route = _routing.routing_for_leaf(cfg["routing"], "reviewer", leaf_path="root/code-quality")
    assert (cq_route["backend"], cq_route["model"], cq_route["effort"]) == (
        "antigravity-cli", "gemini-4-neon-high", "high",
    )

    seen_preflight: dict[str, tuple[str, str | None]] = {}

    def fake_preflight(leaf, codex_config, *, binding, allow_provider_switch, mode):
        seen_preflight[leaf["path"]] = (binding["tool"], binding.get("model"))
        if not allow_provider_switch and binding["tool"] != leaf["backend_request"]["tool"]:
            raise ValueError("provider switch not authorized")

    monkeypatch.setattr(run_admission, "preflight_graph_leaf", fake_preflight)
    started = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    assert seen_preflight["root/correctness"] == ("codex", "gpt-6.2-astra")
    assert seen_preflight["root/code-quality"] == ("antigravity-cli", "gemini-4-neon-high")
    assert seen_preflight["root/test-quality"] == ("antigravity-cli", "gemini-4-neon-high")
    assert seen_preflight["root/architecture"][0] == "codex"
    assert started["admission"]["routes"]


def _save_native_attempt(state, run, path, status, *, digest=None):
    node = run["node_states"][path]
    record = {"kind": "composition-agent-run", "project": run["project"], "id": node["last_run_id"],
              "input_digest": digest or node["last_input_digest"], "status": status}
    with state.connect() as db:
        db.execute("INSERT OR REPLACE INTO agent_runs VALUES (?, ?, ?)",
                   (record["id"], record["project"], json.dumps(record)))


def test_retry_requires_verified_native_failure_before_dispatch(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    failed = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Retry an interrupted analysis"},
        options=engine.StartOptions(leaf_runner=lambda req: {"status": "failed", "error": "process exited"}),
    )
    path = "root/author"
    assert failed["node_states"][path]["status"] == "failed"
    run_id = failed["run_id"]
    events = engine.read_run_events(state, run_id)["events"]
    monkeypatch.setattr(agent_runs, "run_input", lambda *a, **kw: pytest.fail("Unexpected dispatch"))
    for status, digest in ((None, None), ("unknown", None), ("running", None), ("timed_out", "0" * 64)):
        if status is not None:
            _save_native_attempt(state, failed, path, status, digest=digest)
        assert cli.main(["--home", str(state.root), "workflow", "autopilot", "advance", run_id, "--retry-failed"]) == 2
        assert "native attempt" in capsys.readouterr().err
        assert engine.inspect_run(state, run_id)["node_states"] == failed["node_states"]
        assert engine.read_run_events(state, run_id)["events"] == events


def test_advance_retry_failed_preserves_completed_leaves_and_blocks_unsafe_retries(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    calls: dict[str, int] = {}
    clock = _ManualClock()
    first_attempts = threading.Barrier(4, timeout=30)

    failure_recorded = threading.Event()

    def observe(event):
        if event["event"] == "leaf_failed":
            failure_recorded.set()

    def fail_correctness_once(req: dict[str, Any]) -> dict[str, Any]:
        path = req["leaf"]["path"]
        calls[path] = calls.get(path, 0) + 1
        if calls[path] == 1:
            first_attempts.wait()
        if path == "root/correctness" and calls[path] == 1:
            clock.epoch += 0.25
            return {
                "status": "timed_out",
                "error": "Leaf timed out after 1200s without output",
                "timeout_reason": "inactivity",
            }
        if path == "root/correctness":
            clock.epoch += 0.125
        assert failure_recorded.wait(timeout=30)
        if req["stop_requested"]():
            return {"status": "cancelled"}
        finding = {"severity": "P1", "file": "shape.py", "line": 12, "summary": "Width mismatch", "fix": "Use projected width"}
        response = json.dumps({"findings": [finding, {**finding, "summary": "\ud800"}]}) if path == "root/architecture" else "Reviewed."
        return {"status": "succeeded", "result": {"summary": f"ok {path}", "verdict": "approve",
                                                  "artifacts": {"response": response}}}

    failed_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "engineering-review",
            "goal": "Retry single timed-out review leaf without rerunning completed siblings",
            "auto_accept": True,
            "leaf_skills": {"root/correctness": "ergora-pretraining-reviewer"},
            "budget": {"max_concurrency": 4, "max_rounds": 1},
        },
        options=engine.StartOptions(clock=clock, leaf_runner=fail_correctness_once, on_event=observe),
    )
    assert failed_run["status"] == "failed"
    assert failed_run["node_states"]["root/correctness"]["status"] == "failed"
    assert failed_run["node_states"]["root/correctness"]["timeout_reason"] == "inactivity"
    completed_before = {
        path: failed_run["node_states"][path]["last_run_id"]
        for path in ("root/architecture", "root/code-quality", "root/test-quality")
    }
    assert all(failed_run["node_states"][path]["status"] == "completed" for path in completed_before)

    human = autopilot_cli.format_run_human(failed_run)
    assert "incomplete (3/4 leaves completed; never approved)" in human
    assert f"advance {failed_run['run_id']} --retry-failed" in human
    assert "timeout=inactivity" in human

    assert "shape.py" in human and "Width mismatch" in human and "Use projected width" in human
    assert human.count("Use projected width") == 1 and human.encode("utf-8")

    # Retrying with unreconciled state must fail closed.
    run_dir, raw_doc = _store.load_run_state(state, failed_run["run_id"])
    raw_doc["reconciliation"] = {"reason": "unreconciled unknown attempt"}
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, raw_doc)
    with pytest.raises(ValueError, match="unreconciled or in-flight"):
        engine.retry_failed_run(state, failed_run["run_id"], clock=clock, leaf_runner=fail_correctness_once)
    raw_doc["reconciliation"] = None
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, raw_doc)

    skill, = failed_run["admission"]["leaf_skills"]["root/correctness"]
    member = run_dir / skill["relative_path"] / "SKILL.md"
    original = member.read_bytes()
    member.chmod(0o600)
    member.write_bytes(original + b"changed")
    attempts = dict(calls)
    with pytest.raises(ValueError, match="shared Skill tree"):
        engine.retry_failed_run(State(state.root), failed_run["run_id"], clock=clock, leaf_runner=fail_correctness_once)
    assert calls == attempts
    member.write_bytes(original)
    member.chmod(0o400)

    _save_native_attempt(state, failed_run, "root/correctness", "timed_out")
    resumed = engine.retry_failed_run(state, failed_run["run_id"], clock=clock, leaf_runner=fail_correctness_once)
    assert resumed["status"] == "awaiting_acceptance", resumed["stop_reason"]
    assert not resumed["acceptance_report"]["all_reviews_approved"]
    assert calls["root/correctness"] == 2
    for path, orig_run_id in completed_before.items():
        assert calls[path] == 1
        assert resumed["node_states"][path]["last_run_id"] == orig_run_id
    events_doc = engine.read_run_events(state, failed_run["run_id"])
    retried_events = [ev for ev in events_doc["events"] if ev["event"] == "failed_leaves_retried"]
    settled = [ev["details"] for ev in events_doc["events"] if ev["event"] in {"leaf_completed", "leaf_failed"}]
    assert [item["elapsed_seconds"] for item in settled] == [0.25] * 4 + [0.125]
    assert resumed["resource_meter"]["attempt_total_leaf_wall_ms"] == sum(round(item["elapsed_seconds"] * 1000) for item in settled)
    assert len(retried_events) == 1
    assert retried_events[0]["details"]["retried_leaves"] == ["root/correctness"]

    with pytest.raises(ValueError, match="expected 'failed'"):
        engine.retry_failed_run(state, failed_run["run_id"], clock=clock, leaf_runner=fail_correctness_once)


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
        options=engine.StartOptions(auto_advance=False, review_packet=packet_dir),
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

    for ticket in _prepare_review_inputs(state, started):
        inspect_material(vars(ticket))
    assert len(inspected) == 4

    # Tampering with packet.json must fail closed before reserving any run.
    (packet_dir / "packet.json").write_text('{"tampered": true}\n', encoding="utf-8")
    with pytest.raises(ValueError):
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


_REVIEW_SKILL = "ergora-pretraining-reviewer"
_REVIEW_CONFIG = {"project": "demo-proj", "workflow": "engineering-review",
                  "goal": "Review candidate changes", "auto_accept": True}
_CORRECTNESS = "root/correctness"

_FINDING = {"trigger": "Load a narrow input into a wide layer", "file": "shape.py", "line": 12, "severity": "P1", "summary": "Width mismatch", "fix": "Project width"}


def test_review_findings_merge_only_exact_matches_and_preserve_sources():
    first = {**_FINDING, "axis": "architecture", "leaf": "root/architecture", "agent_run_id": "r1"}
    second = {**_FINDING, "axis": "correctness", "leaf": _CORRECTNESS, "agent_run_id": "r2"}
    variations = [{"trigger": "Load a wide input into a narrow layer"}, {"severity": "P0"}, {"summary": "Loses tokens"}, {"fix": "Reject input"}, {"line": 13},
                  {"summary": "Width  mismatch"}, {"fix": "project width"}, {"file": " shape.py"}]
    rows = [first, second, {**second, "agent_run_id": "r3"}, *({**second, **change} for change in variations)]
    grouped = autopilot_cli.group_review_findings(rows)
    entries = [item for group in grouped for item in group["findings"]]
    assert len(entries) == 1 + len(variations)
    merged, = [item for item in entries if all(item[k] == v for k, v in _FINDING.items())]
    assert merged["axes"] == ["architecture", "correctness"]
    assert merged["leaves"] == ["root/architecture", _CORRECTNESS]
    assert merged["agent_run_ids"] == ["r1", "r2", "r3"]
    assert (merged["leaf"], merged["agent_run_id"]) == ("root/architecture", "r1")
    assert "axes" not in first and "axes" not in second


def test_review_finding_ids_stay_bound_to_their_sources_after_grouping():
    rows = [{**_FINDING, "leaf": path, "agent_run_id": run_id, "finding_id": key * 64}
            for path, run_id, keys in [(_CORRECTNESS, "r1", "ab"), ("root/architecture", "r2", "c")] for key in keys]
    summary = "\n".join(autopilot_cli._finding_lines(rows, {}))
    assert summary.count(_FINDING["summary"]) == 1
    for key in "ab":
        assert f"(root/correctness | r1) finding_id={key * 64}" in summary
    assert f"(root/architecture | r2) finding_id={'c' * 64}" in summary


@pytest.mark.parametrize("response", ["{broken", "## Review", "[]", "{}", '{"findings": {}}',
                                      '{"findings": [false]}', {"omitted": True}, None])
def test_malformed_review_findings_visible_only_for_expected_json(response):
    run = {"workflow": {"response_contract": "engineering-review-v1"},
           "leaves": [{"path": _CORRECTNESS, "role": "reviewer"}],
           "node_states": {_CORRECTNESS: {"status": "completed", "last_run_id": "r1", "response_excerpt": response}}}
    assert "malformed JSON findings from root/correctness (r1)" in autopilot_cli.format_run_human(run)


def test_other_workflows_allow_reviewer_markdown_but_surface_broken_json():
    node = {"status": "completed", "last_run_id": "r1", "response_excerpt": "## Review"}
    run = {"workflow": {"preset": "dev-loop"}, "leaves": [{"path": "root/review", "role": "reviewer"}],
           "node_states": {"root/review": node}}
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
           "leaves": [{"path": _CORRECTNESS, "role": "reviewer"}],
           "node_states": {_CORRECTNESS: {"status": "completed", "last_run_id": "r1", "response_excerpt": payload}}}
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
           "leaves": [{"path": _CORRECTNESS, "role": "reviewer"}, {"path": "root/test-quality", "role": "reviewer"}],
           "node_states": {
               _CORRECTNESS: {"status": "completed", "last_run_id": "r1", "response_excerpt": correctness},
               "root/test-quality": {"status": "completed", "last_run_id": "r2", "response_excerpt": test_quality},
           }}
    rendered = autopilot_cli.format_run_human(run)
    assert "malformed JSON findings" not in rendered
    assert "  review-packet-decc0bc5802d-summary.md\n" in rendered
    assert "  (general)\n" in rendered
    packet_line = next(line for line in rendered.splitlines() if "line 186" in line)
    assert "root/correctness, root/test-quality" in packet_line and "r1, r2" in packet_line


def _import_project_skill(state, tmp_path, name="local-guide", note="Original reference"):
    source = tmp_path / name
    source.mkdir(exist_ok=True)
    (source / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Local guidance\n---\nRead notes.md.", encoding="utf-8")
    (source / "notes.md").write_text(note, encoding="utf-8")
    return skills.import_bundle(state, "demo-proj", source)


def test_project_leaf_skill_cli_freezes_selected_version_across_registry_changes(tmp_path, capsys):
    state, _ = _make_project(tmp_path)
    first = _import_project_skill(state, tmp_path)
    selector = f"project:local-guide@{first['digest']}"
    config_path = tmp_path / "review.json"
    config_path.write_text(json.dumps({**_REVIEW_CONFIG, "mode": "text-only",
                                       "leaf_skills": {_CORRECTNESS: _REVIEW_SKILL}}), encoding="utf-8")
    binding = f"{_CORRECTNESS}={selector}"
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(config_path),
                     "--leaf-skill", binding, "--leaf-skill", binding, "--no-advance"]) == 0
    started = json.loads(capsys.readouterr().out)
    assert started["config"]["leaf_skills"] == {_CORRECTNESS: [_REVIEW_SKILL, selector]}
    bundled, local = started["admission"]["leaf_skills"][_CORRECTNESS]
    assert bundled["source_kind"] == "bundled"
    assert local == {"skill_id": "local-guide", "selector": selector, "source_kind": "project",
                     "tree_digest": first["digest"], "relative_path": "manifest/assets/leaf-skills/local-guide"}
    tree = _store.run_dir(state, started["run_id"]) / local["relative_path"]
    assert skills.digest_tree(tree)[0] == first["digest"]
    second = _import_project_skill(state, tmp_path, note="Replacement reference")
    skills.move_head(
        state,
        "demo-proj",
        second["name"],
        second["digest"],
        skills.HeadChange(1, "adopt", "Update guidance"),
    )
    Path(first["path"]).rename(tmp_path / "removed")
    prompts = {}

    def inspect_prompt(request):
        prompts[request["leaf"]["path"]] = (request["input_dir"] / "prompt.txt").read_text(encoding="utf-8")
        return {"status": "succeeded", "result": {"summary": "Checked", "verdict": "approve", "artifacts": CLEAN_REVIEW}}

    resumed = engine.advance_run(State(state.root), started["run_id"], leaf_runner=inspect_prompt)
    assert resumed["status"] == "completed", resumed["stop_reason"]
    assert {path for path, prompt in prompts.items() if "Original reference" in prompt} == {_CORRECTNESS}
    assert all("Replacement reference" not in prompt for prompt in prompts.values())


def test_project_leaf_skill_profile_pins_non_head_in_admitted_project(tmp_path):
    state, repo = _make_project(tmp_path)
    _import_project_skill(state, tmp_path)
    candidate = _import_project_skill(state, tmp_path, note="Candidate reference")
    selector = f"project:local-guide@{candidate['digest']}"
    config = {**_REVIEW_CONFIG, "leaf_skills": {_CORRECTNESS: [selector]}}
    profiles.save_profile(state, "candidate", config)
    opts = engine.StartOptions(auto_advance=False)
    run = engine.start_run(state, profile_name="candidate", options=opts)
    record, = run["admission"]["leaf_skills"][_CORRECTNESS]
    assert record["tree_digest"] == candidate["digest"]
    projects.create(state, "another-project", repo)
    with pytest.raises(ValueError, match="Unknown skill version"):
        engine.start_run(state, raw_config={**config, "project": "another-project"}, options=opts)


@pytest.mark.parametrize("selector", [
    "project:local-guide", "project:local-guide@abc", "project:local-guide@" + "A" * 64,
    "project:ergora-custom@" + "a" * 64, "project:local--guide@" + "a" * 64,
    "project:" + "a" * 65 + "@" + "a" * 64, "project:Guide@" + "a" * 64,
])
def test_project_leaf_skill_rejects_malformed_selector(selector):
    with pytest.raises(ValueError, match="Skill selector|reserved"):
        profiles.normalize_config({**_REVIEW_CONFIG, "leaf_skills": {_CORRECTNESS: selector}})


def test_project_leaf_skill_rejects_reserved_import_and_invalid_pins(tmp_path):
    state, _ = _make_project(tmp_path)
    with pytest.raises(ValueError, match="reserved"):
        _import_project_skill(state, tmp_path, name="ergora-custom")
    assert not skills.versions(state, "demo-proj")["versions"]
    first = _import_project_skill(state, tmp_path)
    second = _import_project_skill(state, tmp_path, note="Another version")
    selector = f"project:local-guide@{first['digest']}"
    for selection, reason in (
        ({_CORRECTNESS: "project:local-guide@" + "0" * 64}, "Unknown skill version"),
        ({_CORRECTNESS: f"project:other@{first['digest']}"}, "name"),
        ({_CORRECTNESS: selector, "root/architecture": f"project:local-guide@{second['digest']}"}, "Conflicting"),
    ):
        with pytest.raises(ValueError, match=reason):
            engine.start_run(state, raw_config={**_REVIEW_CONFIG, "leaf_skills": selection},
                             options=engine.StartOptions(leaf_runner=lambda _: pytest.fail("Unexpected dispatch")))
    (Path(first["path"]) / "notes.md").write_text("Changed", encoding="utf-8")
    with pytest.raises(ValueError, match="Stored skill content changed"):
        engine.start_run(state, raw_config={**_REVIEW_CONFIG, "leaf_skills": {_CORRECTNESS: selector}},
                         options=engine.StartOptions(auto_advance=False))
    assert engine.list_runs(state) == []


@pytest.mark.parametrize("source", ["profile", "cli", "python"])
def test_leaf_skill_survives_reopen_only_in_selected_prompt(tmp_path, capsys, monkeypatch, source):
    from ergora.definitions.skills import digest_tree

    state, _ = _make_project(tmp_path)
    skill_source = workflow_definitions._PRESETS / "skills" / _REVIEW_SKILL
    text = (skill_source / "SKILL.md").read_text(encoding="utf-8")
    digest, _ = digest_tree(skill_source)
    cfg = dict(_REVIEW_CONFIG)
    expected_ids = [_REVIEW_SKILL]
    if source == "cli":
        cfg["leaf_skills"] = {_CORRECTNESS: "ergora-posttraining-reviewer"}
        expected_ids = sorted([_REVIEW_SKILL, "ergora-posttraining-reviewer"])
        config_path = tmp_path / "run.json"
        config_path.write_text(json.dumps(cfg), encoding="utf-8")
        binding = f"{_CORRECTNESS}={_REVIEW_SKILL}"
        assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(config_path),
                         "--leaf-skill", binding, "--leaf-skill", binding, "--no-advance"]) == 0
        started = json.loads(capsys.readouterr().out)
    elif source == "profile":
        config = {**cfg, "leaf_skills": {_CORRECTNESS: _REVIEW_SKILL}}
        saved = profiles.save_profile(state, "review", config)
        assert profiles.parse_config_bytes(profiles.export_profile_yaml(saved).encode(), ".yaml") == saved["config"]
        started = engine.start_run(state, profile_name="review", options=engine.StartOptions(auto_advance=False))
    else:
        started = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(
            leaf_skills={_CORRECTNESS: [_REVIEW_SKILL]}, auto_advance=False))
    assert started["config"]["leaf_skills"] == {_CORRECTNESS: expected_ids}
    records = started["admission"]["leaf_skills"][_CORRECTNESS]
    assert [item["skill_id"] for item in records] == expected_ids
    record = next(item for item in records if item["skill_id"] == _REVIEW_SKILL)
    directory = _store.run_dir(state, started["run_id"])
    assert record == {"skill_id": _REVIEW_SKILL, "tree_digest": digest, "source_kind": "bundled",
                      "selector": _REVIEW_SKILL, "relative_path": f"manifest/assets/leaf-skills/{_REVIEW_SKILL}"}
    tree = directory / record["relative_path"]
    assert digest_tree(tree)[0] == digest
    assert not (tree / "SKILL.md").stat().st_mode & 0o222
    monkeypatch.setattr(workflow_definitions.definition_bundles, "shared_skill_sources",
                        lambda *_: pytest.fail("Resumed run consulted the live Skill library"))
    prompts = {}
    def inspect_prompt(request):
        prompts[request["leaf"]["path"]] = (request["input_dir"] / "prompt.txt").read_text(encoding="utf-8")
        return {"status": "succeeded", "result": {"summary": "Checked", "verdict": "approve", "artifacts": CLEAN_REVIEW}}
    reopened = engine.advance_run(State(state.root), started["run_id"], leaf_runner=inspect_prompt)
    assert reopened["status"] == "completed", reopened["stop_reason"]
    assert set(prompts) == {_CORRECTNESS, "root/architecture", "root/code-quality", "root/test-quality"}
    for path, prompt in prompts.items():
        assert (text in prompt) == (path == _CORRECTNESS)
        assert (digest in prompt) == (path == _CORRECTNESS)


@pytest.mark.parametrize(("path", "skill", "error"), [
    (_CORRECTNESS, "missing-skill", "Unknown bundled shared Skill"),
    (_CORRECTNESS, "../outside", "Invalid Skill selector"),
    ("root/missing", _REVIEW_SKILL, "requires an existing Agent leaf"),
    ("root/gather", _REVIEW_SKILL, "requires an existing Agent leaf"),
])
def test_leaf_skill_invalid_binding_refuses_dispatch(tmp_path, path, skill, error):
    state, _ = _make_project(tmp_path)
    with pytest.raises(ValueError, match=error):
        engine.start_run(state, raw_config={**_REVIEW_CONFIG, "leaf_skills": {path: skill}},
                         options=engine.StartOptions(leaf_runner=lambda _: pytest.fail("Dispatched rejected binding")))
    assert engine.list_runs(state) == []


@pytest.mark.parametrize("value", ["root/correctness", "=skill", "root/correctness=", "root/correctness=a=b"])
def test_malformed_cli_leaf_skill_refuses_dispatch(tmp_path, capsys, value):
    state, _ = _make_project(tmp_path)
    config_path = tmp_path / "run.json"
    config_path.write_text(json.dumps(_REVIEW_CONFIG), encoding="utf-8")
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", str(config_path),
                     "--leaf-skill", value]) != 0
    assert "LEAF=SELECTOR" in capsys.readouterr().err
    assert engine.list_runs(state) == []


@pytest.mark.parametrize("damage", ["edit", "delete"])
def test_leaf_skill_damage_refuses_entire_dispatch_batch(tmp_path, damage):
    state, _ = _make_project(tmp_path)
    started = engine.start_run(state, raw_config={**_REVIEW_CONFIG, "leaf_skills": {_CORRECTNESS: _REVIEW_SKILL}},
                               options=engine.StartOptions(auto_advance=False))
    directory = _store.run_dir(state, started["run_id"])
    record, = started["admission"]["leaf_skills"][_CORRECTNESS]
    member = directory / record["relative_path"] / "SKILL.md"
    member.chmod(0o600)
    if damage == "delete":
        member.unlink()
    else:
        member.write_bytes(member.read_bytes() + b"modified")
    with pytest.raises(ValueError, match="shared Skill tree"):
        engine.advance_run(State(state.root), started["run_id"], leaf_runner=lambda _: pytest.fail("Dispatched with damage"))
    assert not (directory / "inputs").exists()


def test_leaf_skill_exceeding_compiled_prompt_budget_refuses_dispatch(tmp_path):
    state, _ = _make_project(tmp_path)
    cfg = {**_REVIEW_CONFIG, "leaf_skills": {_CORRECTNESS: _REVIEW_SKILL}}
    started = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    size = started["admission"]["prompt_budgets"][_CORRECTNESS]["base_compiled_bytes"]
    with pytest.raises(ValueError, match=r"root/correctness: .*exceeds the input byte limit"):
        engine.start_run(state, raw_config={**cfg, "budget": {"max_prompt_bytes": size - 1}},
                         options=engine.StartOptions(leaf_runner=lambda _: pytest.fail("Dispatched over budget")))

@pytest.mark.parametrize("indexed", [False, True])
def test_leaf_skill_change_after_reservation_blocks_backend_launch(tmp_path, indexed):
    state, _ = _make_project(tmp_path)
    if indexed:
        if sys.platform != "linux":
            pytest.skip("Task MCP scope admission requires Linux or WSL2")
        pytest.importorskip("mcp")
        _import_project_skill(state, tmp_path)
        config = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Check", "mode": "task-mcp"}
    else:
        config = {**_REVIEW_CONFIG, "leaf_skills": {_CORRECTNESS: _REVIEW_SKILL}}
    started = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    directory = _store.run_dir(state, started["run_id"])
    if indexed:
        assert not started["admission"]["leaf_skills"]
        assert started["admission"]["project_skill_index"]["root/author"][0]["name"] == "local-guide"
        member = directory / "manifest/assets/leaf-skills/local-guide/SKILL.md"
    else:
        record, = started["admission"]["leaf_skills"][_CORRECTNESS]
        member = directory / record["relative_path"] / "SKILL.md"

    def damage_after_reservation(event):
        if event["event"] == "leaf_dispatched" and member.exists():
            member.chmod(0o600)
            member.unlink()

    failed = engine.advance_run(state, started["run_id"], on_event=damage_after_reservation,
                                leaf_runner=lambda _: pytest.fail("Dispatched with damaged original Skills"))
    assert failed["status"] == "failed"
    assert "shared Skill" in str(failed["node_states"])


def test_stop_during_leaf_skill_launch_verification_blocks_backend(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    verify = workflow_definitions.inspect_manifest
    reserved = False

    def stop_during_verification(path, **kwargs):
        checked = verify(path, **kwargs)
        if reserved and not kwargs:
            _store.write_stop_flag(path.parent, path.parent.name, "stop during Skill verification")
        return checked

    def on_event(event):
        nonlocal reserved
        reserved |= event["event"] == "leaf_dispatched"

    monkeypatch.setattr(workflow_definitions, "inspect_manifest", stop_during_verification)
    run = engine.start_run(state, raw_config={**_REVIEW_CONFIG, "budget": {"max_concurrency": 1},
                                              "leaf_skills": {_CORRECTNESS: _REVIEW_SKILL}},
                           options=engine.StartOptions(on_event=on_event, leaf_runner=lambda _: pytest.fail("Sent after STOP")))
    assert run["status"] == "stopped"


def test_after_gate_settled_during_publication_drains_booked_independent_leaf(tmp_path, monkeypatch):
    from ergora.graph import kernel

    state, _ = _make_project(tmp_path)
    workflow = _install_asymmetric_dag_workflow(state, tmp_path)
    published = threading.Event()
    launched = []
    interpret = kernel.run_round

    def finish_sibling_during_publication(plan, frame, *, reserve, **hooks):
        def book(ready):
            batch = reserve(ready)
            if any(ticket.path == "root/fast-b" for ticket in batch.tickets):
                published.set()
                sibling, = (future for future, ticket in frame.active.items() if ticket.path == "root/slow-c")
                sibling.result(timeout=10)
            return batch
        return interpret(plan, frame, reserve=book, **hooks)

    monkeypatch.setattr(kernel, "run_round", finish_sibling_during_publication)

    def runner(request):
        path = request["leaf"]["path"]
        launched.append(path)
        if path == "root/slow-c":
            assert published.wait(10)
        return {"status": "succeeded", "result": {"summary": path, "verdict": "approve"}}

    paused = engine.start_run(state, raw_config={"project": "demo-proj", "goal": "Review both branches",
        "workflow": workflow, "auto_accept": True, "budget": {"max_concurrency": 2},
        "checkpoints": {"slow-c": {"mode": "human", "when": "after"}}}, options=engine.StartOptions(leaf_runner=runner))
    assert paused["pending_decision"]["node"] == "root/slow-c" and paused["in_flight_leaves"] == []
    assert paused["node_states"]["root/fast-b"]["status"] == "completed"
    booked = paused["node_states"]["root/fast-b"]["last_run_id"]
    assert launched.count("root/fast-b") == 1 and "root/final-join" not in launched
    resumed = engine.decide_run(state, paused["run_id"], "approve", engine.DecisionOptions(
        expected_decision_id=paused["pending_decision"]["decision_id"], leaf_runner=runner))
    assert resumed["status"] == "completed" and launched[-1] == "root/final-join"
    assert resumed["node_states"]["root/fast-b"]["last_run_id"] == booked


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


def test_external_tool_action_requires_its_displayed_decision(tmp_path):
    state, repo = _make_project(tmp_path)
    node = {"id": "publish", "operation": "tool", "capability": "job.local", "depends_on": [],
            "inputs": {"request": {"input": "request"}}}
    doc = workflow_definition("publish-report", [node])
    doc["inputs"] = ["request"]
    doc["permissions"].update(shell=True, write=["workspace"])
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow", doc))
    request = {"command": [sys.executable, "-c", "from pathlib import Path; Path('report').write_bytes(b'done')"],
               "timeout_seconds": 10}
    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": doc["id"], "goal": "Publish report",
                           "inputs": {"extra": {"request": request}}}, options=engine.StartOptions(allowed_tools=("job.local",)))
    card = run["pending_decision"]
    assert card["kind"] == "external_action" and card["action"] == request
    assert not (repo / "report").exists()
    with pytest.raises(ValueError, match="displayed decision ID"):
        engine.decide_run(state, run["run_id"], "approve")
    assert engine.set_checkpoint(state, run["run_id"], "publish", mode="auto")["pending_decision"] == card
    resumed = engine.decide_run(state, run["run_id"], "approve", engine.DecisionOptions(expected_decision_id=card["decision_id"]))
    assert resumed["node_states"]["root/publish"]["status"] == "completed"
    assert (repo / "report").read_bytes() == b"done"


def test_stall_consumes_one_granted_diagnostic_before_pausing():
    rule = {"benchmark": {"diagnostic": {"timeout_seconds": 180}}}
    run = {"config": {"loop": rule}, "admission": {"diagnostic_rounds": 1}}
    first = {"stall": True, "decision": "continue", "next_candidate": "selected"}
    _progression._schedule_diagnostic(run, first, 240, None)
    assert first["next_diagnostic"] is True
    diagnostic = {"stall": False, "decision": "continue", "next_candidate": "selected"}
    _progression._schedule_diagnostic(run, diagnostic, 240, first)
    repeated = {"stall": True, "decision": "continue", "next_candidate": "selected"}
    _progression._schedule_diagnostic(run, repeated, 240, diagnostic)
    assert repeated["decision"] == "recurring_stall" and repeated["next_candidate"] is None
    assert repeated["next_diagnostic"] is False


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP requires Linux")
def test_spilled_context_respects_sibling_read_grants(base):
    from fixtures.workflow_support import definition, imported, leaf

    state, agent, root = base
    repo = root / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    projects.create(state, "demo", repo)
    allowed, other = leaf("source", agent), leaf("notes", agent)
    other["permissions"]["read"] = ["definitions", "workspace/notes"]
    doc = definition("mixed-read", [allowed, other])
    imported(base, doc)
    (repo / "trace").write_bytes(b"x" * 65537)
    config = {"project": "demo", "workflow": doc["id"], "inputs": {"context_files": ["trace"]}, "goal": "Review trace",
              "routing": {"node_overrides": {"root/notes": {"mode": "text-only"}}}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    leaves = {item["short_path"]: item for item in run["leaves"]}
    source, notes = leaves["source"], leaves["notes"]
    directory = state.root / "autopilot/runs" / run["run_id"]
    grants = _views.leaf_read_grants(directory, run, source)[0]
    assert grants is not None and tuple(grants) == ("context/0000",)
    assert _views.leaf_read_grants(directory, run, notes) == (None, None)
    assert b"context/0000" in _task_context.shared_task_prefix(run, source["path"])
    assert b"context/0000" not in _task_context.shared_task_prefix(run, notes["path"])


def test_autopilot_rejects_continue_after_failure_before_publication(tmp_path):
    state, _ = _make_project(tmp_path)
    reviewer = workflow_ref(agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer"), "agent")
    doc = workflow_definition("partial-review", [workflow_leaf("first", reviewer), workflow_leaf("second", reviewer)])
    doc["limits"]["concurrency"] = 1
    doc["completion"] = {"continue_after_failure": ["first"], "optional_outputs": []}
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow", doc))
    with pytest.raises(ValueError, match="continue_after_failure"):
        engine.start_run(state, raw_config={"project": "demo-proj", "workflow": doc["id"], "goal": "Review"},
                         options=engine.StartOptions(auto_advance=False))
    assert not (state.root / "autopilot" / "runs").exists()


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


@pytest.mark.skipif(sys.platform != "linux", reason="Stage-2 workspace-task-mcp and frozen repo_view require Linux")
def test_dev_loop_with_rca_leaf_skills_budget_revision_and_diagnosis_only(tmp_path):
    import ergora.agents.mcp.scope as mcp_scope
    import ergora.agents.mcp.view as mcp_view
    from ergora.autopilot.state import _store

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


def test_human_final_accept_wait_reason(tmp_path):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report",
                           "goal": "Report the evidence", "auto_accept": False},
                           options=engine.StartOptions(leaf_runner=lambda _: _report_success("Report ready")))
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
    for path in ("root/architecture", _CORRECTNESS):
        assert path in merged and run["node_states"][path]["last_run_id"] in merged
    assert rendered.count("malformed JSON findings") == 2
    assert "malformed JSON findings from root/architecture" in rendered
    assert "malformed JSON findings from root/test-quality" in rendered
    assert "verdict=request-changes" in rendered and "verdict=approve" in rendered
    assert run["acceptance_report"]["all_reviews_approved"] is False


@pytest.mark.skipif(sys.platform != "linux", reason="Stage-2 workspace-task-mcp requires Linux")
def test_mixed_workspace_workflow_revise_from_reviewer_only_does_not_auto_loop(tmp_path):
    state, repo = _make_project(tmp_path)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "--allow-empty", "-qm", "baseline"], cwd=repo, check=True)
    mixed_calls: list[tuple[int, str]] = []

    def mixed_review(attempt):
        mixed_calls.append((attempt["round"], attempt["leaf"]["path"]))
        if attempt["leaf"]["role"] == "reviewer":
            return {"status": "succeeded", "result": {"summary": "blocked", "verdict": "request-changes"}}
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

    state, repo = _make_project(tmp_path)
    seen_tasks: dict[tuple[int, str], str] = {}

    def runner(attempt):
        key = (attempt["round"], attempt["leaf"]["path"])
        seen_tasks[key] = attempt["task_text"]
        if attempt["leaf"]["role"] == "reviewer":
            verdict = "request-changes" if attempt["round"] == 1 else "approve"
            return {"status": "succeeded", "result": {"summary": f"round {attempt['round']} verdict", "verdict": verdict}}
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
        return _report_success("mapped cleanly")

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

    state, repo = _make_project(tmp_path)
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
            {"node": f"root/r{i}", "short_node": f"r{i}", "status": "completed", "summary": f"summary-{i}",
             "agent_run_id": f"{i:032x}", "output_sha256": f"{i:064x}"}
            for i in (1, 2, 3)
        ],
    }
    three_run = {"node_states": {f"root/r{i}": {"status": "completed"} for i in (1, 2, 3)}}
    three_ctx = engine.ExecContext(state, tmp_path)
    orig_excerpt = _progression._verified_reviewer_excerpt
    try:
        _progression._verified_reviewer_excerpt = lambda _ctx, _run, leaf: f"detail-{leaf['short_path']}-" + ("z" * 5000)
        multi_note = _progression._reviewer_rejection_notes(three_ctx, three_run, three_leaves, three_report, {"r1", "r2", "r3"})
    finally:
        _progression._verified_reviewer_excerpt = orig_excerpt
    assert len(multi_note) <= _progression._MAX_TOTAL_REVIEWER_FEEDBACK_CHARS
    for idx in (1, 2, 3):
        assert f"r{idx} [" in multi_note and f": summary-{idx}" in multi_note and f"detail-r{idx}-" in multi_note


def test_explicit_node_overrides_and_review_backend_waive_switch_boilerplate_while_enforcing_floor(tmp_path):
    state, _ = _make_project(tmp_path)

    # 1. Explicit node_overrides with backend/model waives allow_provider_switch + backend_reason boilerplate.
    node_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "evidence-report",
            "goal": "Switch single leaf explicitly",
            "routing": {
                "node_overrides": {
                    "root/author": {"backend": "codex", "model": "gpt-6.2-astra", "effort": "xhigh"},
                },
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    route, = node_run["admission"]["routes"]
    assert route["tool"] == "codex" and route["model"] == "gpt-6.2-astra"
    leaf_route = _routing.routing_for_leaf(node_run["config"]["routing"], "inspector", leaf_path="root/author")
    assert leaf_route["allow_provider_switch"] is True
    assert leaf_route["backend_reason"] == "explicit routing.node_overrides['root/author']"

    # 2. invocation_minimum floor is STILL strictly enforced on explicit node_overrides.
    with pytest.raises(ValueError, match=r"root/author.*got 'low'.*requires reasoning_effort at least xhigh"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "evidence-report",
                "goal": "Below-floor override must still fail",
                "routing": {
                    "node_overrides": {
                        "root/author": {"backend": "codex", "model": "gpt-6.2-astra", "effort": "low"},
                    },
                },
            },
            options=engine.StartOptions(auto_advance=False),
        )

    # 3. Explicit review_backend / review_model waives boilerplate for reviewer leaves only.
    rev_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "engineering-review",
            "goal": "Switch reviewer leaves explicitly",
            "routing": {
                "review_backend": "codex",
                "review_model": "gpt-6.2-astra",
                "review_effort": "xhigh",
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    assert all(row["tool"] == "codex" and row["model"] == "gpt-6.2-astra" for row in rev_run["admission"]["routes"])
    rev_route = _routing.routing_for_leaf(rev_run["config"]["routing"], "reviewer", leaf_path="root/correctness")
    assert rev_route["allow_provider_switch"] is True
    assert rev_route["backend_reason"] == "explicit routing.review_backend/review_model"

    # 4. Top-level backend switch without node_overrides / review_backend STILL requires allow_provider_switch + backend_reason.
    with pytest.raises(ValueError, match=r"allow-provider-switch.*backend-reason"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "evidence-report",
                "goal": "Unqualified top-level switch must still require explicit reason",
                "routing": {"backend": "codex", "model": "gpt-6.2-astra", "effort": "xhigh"},
            },
            options=engine.StartOptions(auto_advance=False),
        )

    # 5. Redundant same-provider review_backend or node_overrides[leaf].backend MUST NOT bypass model pinning.
    with pytest.raises(ValueError, match=r"requires explicit antigravity-cli model"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "evidence-report",
                "goal": "No-op same-backend override must not bypass model pin",
                "routing": {
                    "backend": "antigravity-cli",
                    "model": "gemini-4-hydrogen-high",
                    "effort": "high",
                    "node_overrides": {"root/author": {"backend": "antigravity-cli"}},
                },
            },
            options=engine.StartOptions(auto_advance=False),
        )
    with pytest.raises(ValueError, match=r"requires explicit antigravity-cli model"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "engineering-review",
                "goal": "No-op same-backend review_backend must not bypass model pin",
                "routing": {
                    "backend": "antigravity-cli",
                    "model": "gemini-4-neon-high",
                    "effort": "high",
                    "review_backend": "antigravity-cli",
                    "review_effort": "high",
                },
            },
            options=engine.StartOptions(auto_advance=False),
        )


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
    run = {"leaves": [{"path": _CORRECTNESS, "role": "reviewer"}],
           "node_states": {_CORRECTNESS: {"status": "completed", "last_run_id": "r1", "response_excerpt": payload}}}
    rendered = autopilot_cli.format_run_human(run)
    assert ("Lines 100-102" in rendered) == (path == "shape.py")
    assert rendered.count("Lines ") == int(path == "shape.py")
    for row in rows:
        assert f"{row['severity']} line {row['line']} (root/correctness | r1)" in rendered
        assert row["fix"] in rendered
    assert json.loads(run["node_states"][_CORRECTNESS]["response_excerpt"])["findings"] == rows
    assert len(autopilot_cli.group_review_findings(rows)[0]["findings"]) == 3
    same_line = [{**row, "line": 256, "axis": axis} for row, axis in zip(rows[:2], ("correctness", "architecture"), strict=True)]
    run["node_states"][_CORRECTNESS]["response_excerpt"] = json.dumps({"findings": same_line})
    rendered = autopilot_cli.format_run_human(run)
    assert ("    Line 256" in rendered.splitlines()) == (path == "shape.py")
    assert "Lines 256-256" not in rendered


@pytest.mark.parametrize("abi", [0, 1, 3, 4])
def test_execution_capability_matrix_distinguishes_operations(abi, monkeypatch):
    from ergora.execution import capabilities as tools

    probe = landlock.LandlockProbe(bool(abi), abi, "linux", "fixture", landlock.FS_TRUNCATE if abi >= 3 else 0, "")
    monkeypatch.setattr(landlock, "probe_landlock", lambda: probe)
    monkeypatch.setattr(tools, "_cgroup_delegation", lambda: {"pids": False, "memory": False})
    matrix = tools.execution_capability_matrix()
    assert (matrix["task_mcp_filesystem"]["effective"] != "unavailable") == bool(abi)
    assert (matrix["blackbox_landlock"]["effective"] == "supported") == (abi >= 3)
    assert (matrix["strict_acceptance"]["effective"] == "unverified") == (abi >= 4)
    assert matrix["workspace_shell"]["effective"] == "advisory"
    assert not any(matrix["resource_limits"]["delegated"].values())


def test_denied_blackbox_profile_blocks_before_dispatch(tmp_path, monkeypatch):
    from ergora.agents.tools import job_tool
    from ergora.execution import capabilities as tools
    from ergora.runtime.jobs import isolation

    state, _ = _make_project(tmp_path)
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(True, 1, "linux", "", 0, ""))
    monkeypatch.setattr(isolation.shutil, "which", lambda _: "bwrap")
    monkeypatch.setattr(isolation, "_profile_runs", lambda *_: False)
    monkeypatch.setattr(job_tool, "_runner", lambda *_: pytest.fail("unsupported experiment dispatched"))
    matrix = tools.execution_capability_matrix(deadline=time.monotonic() + 3)
    assert matrix["local_blackbox"]["effective"] == "unavailable"
    intent = {"command": ["true"], "timeout_seconds": 5, "authority": "exploratory", "provider": "local",
              "working_directory": state.project("demo-proj")["repo"]}
    with pytest.raises(ValueError, match="confinement"):
        job_tool.run(state, {"operation_id": "a" * 32, "intent": intent, "project": "demo-proj",
                             "project_revision": state.project("demo-proj")["revision"]}, 5, lambda: False,
                     deadline=time.monotonic() + 5)
    controls = {"effective_isolation": "bwrap", "confinement_enforced": True, "network_isolated": True,
                "device_control": "host", "verifier_sha256": "a" * 64}
    assert job_tool._execution_controls(intent, None, json.dumps(controls).encode()) == controls
    for abi, mask in [(2, landlock.FS_TRUNCATE), (3, 0), (None, None)]:
        weak = {**controls, "effective_isolation": "landlock", "abi_version": abi,
                "handled_access_fs": mask, "network_isolated": False}
        with pytest.raises(ValueError, match="truncation"):
            job_tool._execution_controls(intent, None, json.dumps(weak).encode())
    with pytest.raises(ValueError, match="network"):
        job_tool._execution_controls(intent, None, json.dumps({**controls, "network_isolated": False}).encode())


def test_blackbox_requalification_stop_retains_unsent_terminal(tmp_path, monkeypatch):
    from ergora.agents.tools import job_tool

    state, _ = _make_project(tmp_path)
    stopped = False

    def interrupt(*args):
        nonlocal stopped
        stopped = True
        raise job_tool.JobPreparationStopped("stopped")

    monkeypatch.setattr(job_tool, "probe_blackbox_isolation", interrupt)
    project = state.project("demo-proj")
    identity = {"operation_id": "d" * 32, "project": "demo-proj", "project_revision": project["revision"],
                "intent": {"command": ["true"], "timeout_seconds": 5, "authority": "exploratory",
                           "provider": "local", "working_directory": project["repo"], "qualified_cpu_profile": "bwrap"}}
    terminal = job_tool.run(state, identity, 5, lambda: stopped, deadline=time.monotonic() + 5)
    assert terminal["status"] == "not_dispatched" and "timeout_source" not in terminal
    assert not (state.root / "graph-jobs" / identity["operation_id"] / "submit-attempt.json").exists()


def _packet_review(tmp_path, *, large=False):
    from fixtures.review_support import make_packet_source, packet_commit, packet_git

    from ergora.review import packets

    repo, _, options = make_packet_source(tmp_path)
    if large:
        (repo / "large.py").write_bytes(b"assert True\n" * 5400)
        packet_git(repo, "add", "large.py")
        options["head"] = packet_commit(repo, "Add large file")
    directory = tmp_path / "packet"
    packets.prepare(repo, destination=directory, **options)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    config = {
        "project": "demo", "workflow": "engineering-review", "goal": "Inspect changes", "mode": "task-mcp",
        "budget": {"max_concurrency": 1},
        "routing": {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
                    "allow_provider_switch": True, "backend_reason": "Exercise scoped native review"},
    }
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, review_packet=directory))
    return state, run


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux Task MCP")
def test_inline_patch_uses_wrapped_capacity_and_rejects_tampered_proofs(tmp_path):
    pytest.importorskip("mcp")
    from ergora.agents.backend_adapters.antigravity import _task_notice

    state, run = _packet_review(tmp_path, large=True)
    directory = _store.run_dir(state, run["run_id"])
    composition = workflow_definitions.inspect_manifest(directory / "manifest", material=True)["composition"]
    leaf = run["leaves"][0]
    path = leaf["path"]
    plan = run["admission"]["packet_diff_delivery"][path]
    assert plan["route"] == "inline" and len(plan["entries"]) > 1
    compiled = run["admission"]["prompt_budgets"][path]["base_compiled_bytes"]
    framing = len((_task_notice(["list", "read"]) + "\n\n").encode())
    for excess, expected in ((0, "inline"), (1, "paged")):
        run["config"]["budget"]["max_prompt_bytes"] = compiled + framing - excess
        _capacity.freeze_packet_diff_delivery_plan(run, composition)
        assert run["admission"]["packet_diff_delivery"][path]["route"] == expected
    run["config"]["budget"]["max_prompt_bytes"] = compiled + framing
    _capacity.freeze_packet_diff_delivery_plan(run, composition)
    exact = _tasks.build_leaf_task(run, leaf)
    assert _routing._effective_compiled_limit(run, path) == compiled
    with pytest.raises(workflow_definitions.PromptCapacityError):
        _routing._check_compiled_prompt_capacity(
            run, composition, path, (_routing.LeafTask(exact.content + b"x", exact.shared_size), compiled + framing),
        )
    run["config"]["budget"]["max_prompt_bytes"] = 131_072
    for excluded in (plan["name"], plan["entries"][0]):
        run["config"]["inputs"]["extra"]["attachment_scopes"] = {excluded: {"audience": "implementer"}}
        _capacity.freeze_packet_diff_delivery_plan(run, composition)
        assert path not in run["admission"].get("packet_diff_delivery", {})
        run["admission"].setdefault("packet_diff_delivery", {})[path] = plan
        with pytest.raises(ValueError, match="exclusions"):
            _agent_receipts.inlined_packet_diff(run, path)

    ticket = _prepare_review_inputs(state, run)[0]
    request = workflow_definitions.inspect_input(ticket.input_dir, material=True)["request"]
    prompt = (ticket.input_dir / "prompt.txt").read_bytes()
    proof, = request["inlined_evidence"]
    assert proof["sha256"] == plan["sha256"] and proof["name"] == plan["name"]
    assert any(item["name"].endswith("summary.md") for item in request["operator_evidence"])
    assert not set(plan["entries"]).intersection(item["name"] for item in request["operator_evidence"])
    for changes in ({"sha256": "0" * 64}, {"prompt_offset": proof["prompt_offset"] + 1}, {"size": 1}):
        with pytest.raises(ValueError):
            workflow_definitions.verify_inlined_evidence_proofs(prompt, [{**proof, **changes}])
    for position in (proof["prompt_offset"] - 1, proof["prompt_offset"], proof["prompt_end"]):
        with pytest.raises(ValueError):
            workflow_definitions.verify_inlined_evidence_proofs(prompt[:position] + b"!" + prompt[position + 1:], [proof])


@pytest.mark.skipif(sys.platform != "linux" or importlib.util.find_spec("mcp") is None, reason="Requires Linux Task MCP")
@pytest.mark.parametrize("fault", ["incomplete", "audit", "cleanup"])
def test_native_packet_review_recovers_only_confirmed_delivery_failure(tmp_path, monkeypatch, source_task_mcp, fault):
    from fixtures.autopilot_support import workspace_reply

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend

    state, run = _packet_review(tmp_path)
    calls = []
    directory = _store.run_dir(state, run["run_id"])

    def command(self, request):
        scope = json.loads(Path(request.task_mcp["args"][-3]).read_bytes())
        calls.append(scope["instance"])
        reply = {"summary": "Reviewed", "decision": "approve", "artifacts": CLEAN_REVIEW}
        return workspace_reply(request, reply, read=len(calls) != 4)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    validate = agent_runs._apply_native_coverage_validation
    commit = _scheduler.commit_single_leaf_in_batch_locked

    def coverage(document, output, scope, audit):
        if len(calls) == 4 and fault == "cleanup":
            with monkeypatch.context() as patch:
                def uncertain(*args):
                    raise ValueError("Unknown cleanup")

                patch.setattr(mcp_cleanup, "verify_cleanup", uncertain)
                return validate(document, output, scope, audit)
        return validate(document, output, scope, audit)

    def interrupt(ctx, latest, ticket, outcome, elapsed, **kwargs):
        if len(calls) == 4:
            if fault == "cleanup":
                assert outcome.needs_reconciliation
            else:
                assert outcome.failure_kind == "incomplete_evidence_delivery", outcome
                if fault == "audit":
                    audit = state.root / "runs" / (ticket.agent_run_id + ".mcp-native.jsonl")
                    audit.chmod(0o600)
                    audit.write_bytes(b"invalid\n")
            raise RuntimeError("Interrupted after native completion")
        return commit(ctx, latest, ticket, outcome, elapsed, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(agent_runs, "_apply_native_coverage_validation", coverage)
        patch.setattr(_scheduler, "commit_single_leaf_in_batch_locked", interrupt)
        with pytest.raises(RuntimeError, match="Interrupted after native completion"):
            engine.advance_run(state, run["run_id"])
    _, pending = _store.load_run_state(state, run["run_id"])
    assert len(calls) == len(set(calls)) == 4
    siblings = {path: pending["node_states"][path]["last_run_id"] for path in calls[:3]}
    failed = engine.advance_run(state, run["run_id"])
    if fault != "incomplete":
        assert failed["status"] == "needs_reconciliation"
        assert not _scheduler.is_run_retry_eligible_readonly(state, directory, failed)
        return
    assert failed["status"] == "failed", failed["stop_reason"]
    assert failed["node_states"][calls[3]]["failure_kind"] == "incomplete_evidence_delivery"
    assert _scheduler.is_run_retry_eligible_readonly(state, directory, failed)
    failed_node = failed["node_states"][calls[3]]
    failed_attempt = failed_node["last_run_id"]
    first_missing = failed_node["failure_diagnostic"]["missing_resources"][0]
    retried = engine.retry_failed_run(state, run["run_id"])
    assert retried["status"] in {"completed", "awaiting_acceptance"}, retried["stop_reason"]
    assert len(calls) == 5 and calls[4] == calls[3]
    assert all(retried["node_states"][path]["last_run_id"] == value for path, value in siblings.items())
    retried_task = (Path(retried["node_states"][calls[3]]["last_input_dir"]) / "task.txt").read_text(encoding="utf-8")
    assert "Retry Failure Diagnostic:" in retried_task
    assert failed_attempt in retried_task and "incomplete_evidence_delivery" in retried_task
    assert first_missing["uri"] in retried_task and f"missing {first_missing['missing_bytes']} bytes" in retried_task



@pytest.mark.skipif(sys.platform != "linux", reason="Native reviewer admission requires Linux")
def test_swap_review_models_freezes_opposite_family_with_reason(tmp_path, capsys):
    state, _ = _make_project(tmp_path)
    config = {"project": "demo-proj", "workflow": "engineering-review", "goal": "Review update", "mode": "text-only"}
    profiles.save_profile(state, "review", config)
    default = engine.start_run(state, profile_name="review", options=engine.StartOptions(auto_advance=False))
    routes = {r["path"]: (r["tool"], r["model"]) for r in default["admission"]["routes"]}
    assert len(routes) == 4 and len(set(routes.values())) == 2
    assert "swap_review_models" not in default["config"]["routing"]
    assert cli.main([
        "--home", str(state.root), "workflow", "autopilot", "start", "--profile", "review",
        "--swap-review-models", "--no-advance",
    ]) == 0
    swapped = json.loads(capsys.readouterr().out)
    rotation = swapped["config"]["routing"]
    assert rotation["swap_review_models"] and rotation["allow_provider_switch"]
    assert "swap_review_models" in rotation["backend_reason"]
    expected = {
        "root/architecture": routes["root/correctness"],
        "root/code-quality": routes["root/test-quality"],
        "root/correctness": routes["root/architecture"],
        "root/test-quality": routes["root/code-quality"],
    }
    assert all(expected[key] != routes[key] for key in routes)
    assert {r["path"]: (r["tool"], r["model"]) for r in swapped["admission"]["routes"]} == expected
    for ticket in _prepare_review_inputs(state, swapped):
        binding = ticket.routing["binding_override"]
        assert (binding["tool"], binding["model"]) == expected[ticket.leaf["path"]]
        assert ticket.routing["backend_reason"] == rotation["backend_reason"]
        assert ticket.routing["allow_provider_switch"] is True
    assert "swap_review_models" not in profiles.load_profile(state, "review")["config"]["routing"]


@pytest.fixture
def review_candidates(tmp_path, monkeypatch):
    from fixtures.autopilot_support import workspace_reply
    from fixtures.review_support import make_packet_source, packet_commit, packet_git

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.review import packets

    if sys.platform != "linux":
        pytest.skip("Native reviewer receipt replay requires Linux")
    repo, _, options = make_packet_source(tmp_path)
    state = State(tmp_path / "state")
    projects.create(state, "demo-proj", repo)
    reply = {"summary": "Reviewed", "decision": "approve", "artifacts": CLEAN_REVIEW}
    monkeypatch.setattr(AntigravityBackend, "command", lambda self, request: workspace_reply(request, reply))
    write_stub_cli(tmp_path, "codex", f"""import json, pathlib, sys
sys.stdin.read()
pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1]).write_text(json.dumps({reply!r}))
print(json.dumps({{"type": "turn.completed"}}))
""")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])

    def packet(index):
        directory = tmp_path / f"packet-{index}"
        (repo / "src/train.py").write_text(f"VALUE = {index + 2}\n")
        packet_git(repo, "add", ".")
        options["head"] = packet_commit(repo, f"Review candidate {index}")
        packets.prepare(repo, destination=directory, **options)
        return directory

    config = {**_REVIEW_CONFIG, "mode": "text-only"}
    first = engine.start_run(state, raw_config=config, options=engine.StartOptions(review_packet=packet(1)))
    assert first["status"] == "completed", first["stop_reason"]
    return state, config, first, packet


def test_prior_review_alternates_observed_families_on_all_four_paths(review_candidates):
    state, config, run, packet = review_candidates
    paths = ["root/architecture", "root/correctness", "root/code-quality", "root/test-quality"]
    for index in range(1, 5):
        if index > 1:
            opts = engine.StartOptions(review_packet=packet(index), prior_review=run["run_id"])
            run = engine.start_run(state, raw_config=config, options=opts)
            assert run["status"] == "completed", run["stop_reason"]
        history = run["acceptance_report"]["review_ledger"]["rounds"]
        assert len(history) == index
        observed = {row["reviewer_instance"]: row["provenance"] for row in history[-1]["reviews"]}
        expected = ["gemini", "gpt"] if index % 2 else ["gpt", "gemini"]
        assert [observed[path]["effective_model"].split("-")[0] for path in paths] == expected * 2
        assert all(observed[path]["rotation_achieved"] is (index > 1) for path in paths)
        routing = run["config"]["routing"]
        if index % 2:
            assert not routing["node_overrides"] and not routing["allow_provider_switch"]
        else:
            assert routing["allow_provider_switch"] and routing["backend_reason"] == "Automatic follow-up review model rotation"


def test_prior_review_opt_out_survives_cli_profile_and_yaml(review_candidates, tmp_path, capsys):
    state, config, first, packet = review_candidates
    profiles.save_profile(state, "fixed", {**config, "routing": {"swap_review_models": False}})
    saved = profiles.load_profile(state, "fixed")
    exported = tmp_path / "profile.yaml"
    exported.write_text(profiles.export_profile_yaml(saved))
    raw = tmp_path / "review.json"
    raw.write_text(json.dumps({**config, "routing": None}))
    command = ["--home", str(state.root), "workflow", "autopilot", "start", "--no-advance",
               "--prior-review", first["run_id"], "--review-packet", str(packet(2))]
    for args in (["--profile", "fixed"], [str(exported)], [str(raw), "--no-swap-review-models"]):
        assert cli.main([*command, *args]) == 0
        run = json.loads(capsys.readouterr().out)
        assert run["config"]["routing"]["swap_review_models"] is False
        assert run["admission"]["routes"] == first["admission"]["routes"]
    # Positive CLI control: omitting both swap flags activates automatic rotation on --prior-review.
    assert cli.main([*command, str(raw)]) == 0
    auto = json.loads(capsys.readouterr().out)
    assert "swap_review_models" not in auto["config"]["routing"]
    assert auto["config"]["routing"]["backend_reason"] == "Automatic follow-up review model rotation"
    assert len(auto["initial_context"]["prior_review"]) == 1
    first_routes = {r["path"]: (r["tool"], r["model"]) for r in first["admission"]["routes"]}
    auto_routes = {r["path"]: (r["tool"], r["model"]) for r in auto["admission"]["routes"]}
    assert all({first_routes[p], auto_routes[p]} == set(first_routes.values()) for p in first_routes)


def test_prior_review_respects_explicit_model_delegation_and_leaf_routes(review_candidates, tmp_path, capsys):
    state, config, first, packet = review_candidates
    codex = tmp_path / "custom.toml"
    codex.write_text('model = "gpt-custom-reviewer"\n')
    candidate = packet(2)
    command = ["--home", str(state.root), "workflow", "autopilot", "start", "--no-advance",
               "--review-packet", str(candidate), "--profile", "review", "--codex-config", str(codex)]
    for routing in (
        {"review_backend": "codex", "review_effort": "xhigh"},
        {"backend": "codex", "effort": "xhigh", "allow_provider_switch": True, "backend_reason": "Codex only"},
        {"node_overrides": {"root/architecture": {"backend": "codex", "model": "gpt-custom-reviewer", "effort": "xhigh"}}},
    ):
        profiles.save_profile(state, "review", {**config, "routing": routing})
        assert cli.main(command) == 0
        baseline = json.loads(capsys.readouterr().out)
        assert cli.main([*command, "--prior-review", first["run_id"]]) == 0
        followup = json.loads(capsys.readouterr().out)
        routes = followup["admission"]["routes"]
        if "node_overrides" in routing:
            active, = [d for d in followup["admission"]["diagnostics"] if d["code"] == "review_rotation_active"]
            assert set(active["axes"]) == {r["path"] for r in routes} - {"root/architecture"}
        else:
            assert followup["config"]["routing"] == baseline["config"]["routing"]
            assert routes == baseline["admission"]["routes"]
        assert next(row for row in routes if row["path"] == "root/architecture")["model"] == "gpt-custom-reviewer"
    # Unauthorized top-level provider switch and use_project_bindings must not be bypassed by automatic rotation.
    for blocked in ({"backend": "codex", "effort": "xhigh"}, {"use_project_bindings": True}):
        with pytest.raises(ValueError, match="Agent invocation minimum"):
            engine.start_run(
                state,
                raw_config={**config, "routing": blocked},
                options=engine.StartOptions(
                    auto_advance=False, prior_review=first["run_id"], review_packet=candidate, codex_config=str(codex),
                ),
            )
    # A mode and timeout override leaves that axis untouched.
    preserved = engine.start_run(
        state,
        raw_config={**config, "routing": {"node_overrides": {"root/architecture": {"mode": "text-only", "leaf_timeout_seconds": 600}}}},
        options=engine.StartOptions(auto_advance=False, prior_review=first["run_id"], review_packet=candidate),
    )
    arch = preserved["config"]["routing"]["node_overrides"]["root/architecture"]
    assert "backend" not in arch and arch["mode"] == "text-only" and arch["leaf_timeout_seconds"] == 600
    assert preserved["config"]["routing"]["backend_reason"] == "Automatic follow-up review model rotation"


@pytest.mark.parametrize(
    "case",
    ["same-family", "renamed", "unknown", "declared-unknown", "partial", "incompatible-minimum", "custom-executable", "fallback-shifted"],
)
def test_automatic_swap_uses_observed_history_and_compatible_targets_per_axis(case):
    codex = {"tool": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "high" if case == "incompatible-minimum" else "xhigh"}
    other = (dict(codex, reasoning_effort="high") if case == "same-family" else
             {"tool": "codex", "model": "custom-reviewer", "reasoning_effort": "xhigh"} if case == "declared-unknown" else
             {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
              **({"executable": "custom/agy"} if case == "custom-executable" else {})})
    minimum_a = {"tool": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "high"} if case == "incompatible-minimum" else None
    minimum_b = {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"} if case == "incompatible-minimum" else None
    graph = {"instances": [
        {"kind": "agent", "role": "reviewer", "path": "root/a", "backend_request": codex, "invocation_minimum": minimum_a},
        {"kind": "agent", "role": "reviewer", "path": "root/b", "backend_request": other, "invocation_minimum": minimum_b},
    ]}
    prior = {"unknown": "unrecognized", "partial": "claude-sonnet", "fallback-shifted": codex["model"]}.get(case, other["model"])
    reviews = [
        {"reviewer_instance": "root/a", "provenance": {"declared_model": codex["model"], "effective_model": codex["model"]}},
        {"reviewer_instance": "root/old" if case == "renamed" else "root/b",
         "provenance": {"declared_model": other["model"], "effective_model": prior}},
    ]
    config = {"routing": {}}
    diagnostics = _provenance.rotate_review_models(config, graph, [{"reviews": reviews}])
    if case in ("same-family", "declared-unknown", "custom-executable"):
        assert config == {"routing": {}}
        assert diagnostics[0]["code"] == "review_rotation_skipped"
    else:
        assert set(config["routing"]["node_overrides"]) == {"root/a"}
        assert diagnostics[-1]["code"] == "review_rotation_active"
        if case == "incompatible-minimum":
            assert "root/b" in diagnostics[0]["axes"] and "invocation_minimum" in diagnostics[0]["message"]
    # Paired positive control: swapped declared_model with matching effective_model DOES rotate.
    if case == "fallback-shifted":
        matched = [
            {"reviewer_instance": "root/a", "provenance": {"declared_model": other["model"], "effective_model": codex["model"]}},
            {"reviewer_instance": "root/b", "provenance": {"declared_model": codex["model"], "effective_model": other["model"]}},
        ]
        rotated = {"routing": {}}
        _provenance.rotate_review_models(rotated, graph, [{"reviews": matched}])
        assert rotated["routing"]["backend_reason"] == "Automatic follow-up review model rotation"
        assert rotated["routing"]["node_overrides"]["root/a"]["backend"] == "antigravity-cli"
        assert rotated["routing"]["node_overrides"]["root/b"]["backend"] == "codex"


@pytest.mark.parametrize("workflow", ["ergora-orthogonal-review", "fork-review"])
def test_swap_resolves_installed_reviewer_graph(tmp_path, workflow):
    from fixtures.review_support import install_review_fork

    state, _ = _make_project(tmp_path)
    install_review_fork(state, tmp_path / "fork", rename="spec")
    config = {**_REVIEW_CONFIG, "workflow": workflow, "mode": "text-only"}

    def routes(swap):
        run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, swap_review_models=swap))
        assert findings.engineering(run["workflow"])
        return {r["path"]: (r["tool"], r["model"]) for r in run["admission"]["routes"]}

    declared, rotated = routes(False), routes(True)
    assert len(set(declared.values())) == 2
    assert all({declared[path], rotated[path]} == set(declared.values()) for path in declared)


def test_same_id_prose_review_has_no_structured_contract(tmp_path):
    from fixtures.review_support import install_review_fork

    state, _ = _make_project(tmp_path)
    name = install_review_fork(state, tmp_path / "fork", name="ergora-orthogonal-review", structured=False)
    config = {**_REVIEW_CONFIG, "workflow": name, "workflow_version": "2.0.0"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=lambda _: {
        "status": "succeeded", "result": {"decision": "approve", "summary": "OK", "artifacts": {"response": "Looks good"}}}))
    assert run["status"] == "completed" and "review_ledger" not in run["acceptance_report"]
    assert not findings.engineering(run["workflow"])


def test_frozen_engineering_review_contract_is_independent_of_catalog(tmp_path, monkeypatch):
    from ergora.definitions import workflows as wf_defs

    state, _ = _make_project(tmp_path)
    run = engine.start_run(state, raw_config=_REVIEW_CONFIG, options=engine.StartOptions(auto_advance=False))
    run_dir = _store.run_dir(state, run["run_id"])
    monkeypatch.setattr(wf_defs, "presets", lambda: [])
    checked = wf_defs.inspect_manifest(run_dir / "manifest", material=True)
    assert findings.engineering(checked["composition"]) is True
    assert findings.engineering(run["workflow"]) is True
    assert _admission.bind_frozen_review_requirements(run_dir, run, complete=True)


def test_swap_review_models_rejects_wrong_workflow_and_nonboolean(tmp_path):
    from fixtures.review_support import install_review_fork

    base = {"project": "demo", "workflow": "engineering-review", "routing": {"swap_review_models": True}}
    assert profiles.normalize_config(base)["routing"]["swap_review_models"] is True
    disabled = profiles.normalize_config({**base, "routing": {"swap_review_models": False}})
    assert disabled["routing"]["swap_review_models"] is False
    state, _ = _make_project(tmp_path)
    single = install_review_fork(state, tmp_path / "fork", single=True)
    for workflow, message in [("dev-loop", "reviewer-only"), (single, "at least two eligible")]:
        with pytest.raises(ValueError, match=message):
            engine.start_run(state, raw_config={**_REVIEW_CONFIG, "workflow": workflow},
                             options=engine.StartOptions(auto_advance=False, swap_review_models=True))
    for value in ("true", None, 0):
        with pytest.raises(ValueError, match="swap_review_models"):
            profiles.normalize_config({**base, "routing": {"swap_review_models": value}})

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
    config = dict(_REVIEW_CONFIG)
    if contract != "bundled":
        config["workflow"] = install_review_fork(state, tmp_path / "fork")

    def review(request):
        row = {**_FINDING, "axis": "correctness"}
        if contract == "missing-trigger":
            del row["trigger"]
        response = json.dumps({"findings": [row], "evidence": [], "limitations": []})
        artifacts = {"response": response} if request["leaf"]["path"] == _CORRECTNESS else CLEAN_REVIEW
        decision = "request-changes" if contract == "missing-trigger" and request["leaf"]["path"] == _CORRECTNESS else "approve"
        return {"status": "succeeded", "result": {"decision": decision, "artifacts": artifacts}}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=review))
    report = run["acceptance_report"]
    assert run["status"] == "awaiting_acceptance" and not report["all_reviews_approved"]
    assert [r["node"] for r in report["review_verdicts"] if r.get("review_contract_gap")] == ["correctness"]
    specs = {leaf["path"]: leaf for leaf in run["leaves"]}
    with pytest.raises(ValueError, match="contradicts verified leaf verdicts"):
        _completion.verify_report_reviewer_verdicts(run["run_id"], {**report, "all_reviews_approved": True},
                                               specs, report["leaf_results"])


def test_preflight_reopens_frozen_attestation_with_explicit_skill_and_four_leaves(tmp_path, capsys):
    from fixtures.review_support import make_packet_source, packet_commit, packet_git

    from ergora.review import packets, preflight

    repo, _, options = make_packet_source(tmp_path)
    (repo / "src/auth_api.py").write_text("enabled = True\n")
    packet_git(repo, "add", ".")
    options["head"] = packet_commit(repo, "Add policy")
    packet, output = tmp_path / "packet", tmp_path / "checks.json"
    packets.prepare(repo, destination=packet, **options)
    checks = tmp_path / "input.json"
    checks.write_text(json.dumps({"check_id": "example", "status": "failed", "message": "advisory finding"}))
    bundle = preflight.import_preflight(packet, output, sarif=[], checks=[checks])
    state = State(tmp_path / "state")
    projects.create(state, "demo-proj", repo)
    profiles.save_profile(state, "review", {**_REVIEW_CONFIG, "mode": "text-only"})
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", "--profile", "review",
                     "--review-packet", str(packet), "--preflight", str(output), "--no-advance",
                     "--leaf-skill", "root/correctness=ergora-security-review"]) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["admission"]["security_surface_touched"] == [
        {"path": "src/auth_api.py", "reasons": ["authorization", "external input"]}]
    assert run["admission"]["preflight_sha256"] == bundle["bundle_sha256"]
    assert set(run["admission"]["leaf_skills"]) == {_CORRECTNESS}
    assert len(run["leaves"]) == 4 and all(leaf["review_requirement"] == "required" for leaf in run["leaves"])
    blind = {**_REVIEW_CONFIG, "inputs": {"extra": {"leaf_projections": {"correctness": "blind_problem_brief"}}}}
    for choice in ({"preflight": output}, {"prior_review": run["run_id"]}):
        with pytest.raises(ValueError, match="Blind leaf root/correctness"):
            engine.start_run(state, raw_config=blind,
                             options=engine.StartOptions(review_packet=packet, auto_advance=False, **choice))
    output.unlink()
    checks.unlink()
    for ticket in _prepare_review_inputs(state, run):
        prompt = (ticket.input_dir / "prompt.txt").read_text()
        assert "advisory finding" in prompt and "operator_attestation" in prompt
        assert ("Differential security review" in prompt) == (ticket.leaf["path"] == _CORRECTNESS)
    run["initial_context"]["preflight"]["summary"]["items"].clear()
    with pytest.raises(ValueError, match="digest"):
        _task_context._opening_task(run, run["leaves"][0], 1)


def test_fenced_run_writes_and_event_callbacks(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    state, _ = _make_project(tmp_path)
    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"},
                           options=engine.StartOptions(auto_advance=False))
    directory, stale = _store.load_run_state(state, run["run_id"])
    updated = engine.append_note(state, run["run_id"], "Keep this note")
    assert updated["fencing_epoch"] == stale["fencing_epoch"] + 1
    with pytest.raises(engine.AutopilotConflictError, match="Stale"):
        _store.save_run_state(directory, stale)
    assert engine.inspect_run(state, run["run_id"]) == updated

    observed = []
    def observe(entry):
        with state.transaction() as db:
            row = db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND seq=?",
                             (directory.name, entry["seq"])).fetchone()
            observed.append(json.loads(row[0]))

    def publish(index):
        return _events.append_retry_event(directory, {"index": index}, retry_id="one", on_event=observe)

    with ThreadPoolExecutor(max_workers=4) as workers:
        repeated = list(workers.map(publish, range(8)))
        distinct = list(workers.map(lambda n: _events.append_event(directory, "progress", {"n": n}), range(16)))
    assert observed == [repeated[0]] and repeated == observed * 8
    seq = repeated[0]["seq"]
    assert sorted(event["seq"] for event in distinct) == list(range(seq + 1, seq + 17))
    assert [ev["seq"] for ev in persistence.events(directory)] == list(range(1, seq + 17))
    stopped = engine.stop_run(state, directory.name)
    with pytest.raises(engine.AutopilotConflictError):
        _store.delete_run(state, directory.name, updated["fencing_epoch"])
    _store.delete_run(state, directory.name, stopped["fencing_epoch"])
    assert engine.list_runs(state) == [] and persistence.events(directory) == []
    with pytest.raises(engine.AutopilotConflictError):
        _store.save_run_state(directory, stopped)


def test_append_note_allows_retryable_failed_run_and_rejects_stopped(tmp_path):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"},
        options=engine.StartOptions(leaf_runner=lambda _: {"status": "failed", "error": "transient"}),
    )
    assert run["status"] == "failed"
    noted = engine.append_note(state, run["run_id"], "Read workspace Markdown contiguously to EOF")
    assert noted["feedback_notes"][-1]["note"] == "Read workspace Markdown contiguously to EOF"
    active = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"},
        options=engine.StartOptions(auto_advance=False),
    )
    stopped = engine.stop_run(state, active["run_id"])
    assert stopped["status"] == "stopped"
    with pytest.raises(engine.AutopilotConflictError, match="Cannot add note to terminal"):
        engine.append_note(state, active["run_id"], "Too late")


def test_opening_and_dispatch_events_roll_back_with_the_run(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    cfg = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"}
    observed = []
    with state.transaction() as db:
        db.execute("""CREATE TRIGGER interrupt_event BEFORE INSERT ON autopilot_events
                      WHEN NEW.event IN ('round_started', 'leaf_dispatched')
                      BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        engine.start_run(state, raw_config=cfg, options=engine.StartOptions(on_event=observed.append))
    assert engine.list_runs(state) == [] and not observed
    with state.transaction() as db:
        assert db.execute("SELECT count(*) FROM autopilot_events").fetchone()[0] == 0
        db.execute("DROP TRIGGER interrupt_event")
    run = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    directory = _store.run_dir(state, run["run_id"])
    before = persistence.document(directory)
    with state.transaction() as db:
        db.execute("""CREATE TRIGGER interrupt_dispatch BEFORE INSERT ON autopilot_events WHEN NEW.event='leaf_dispatched'
                      BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        engine.advance_run(state, run["run_id"], leaf_runner=lambda _: pytest.fail("uncommitted dispatch"))
    assert persistence.document(directory) == before
    assert [ev["event"] for ev in persistence.events(directory)] == ["run_started", "round_started"]


def test_run_and_event_survive_process_exit_at_commit(tmp_path):
    state, _ = _make_project(tmp_path)
    original = engine.start_run(
        state, raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"},
        options=engine.StartOptions(auto_advance=False),
    )
    directory = _store.run_dir(state, original["run_id"])
    code = """import os, sys
from pathlib import Path
from ergora.storage.state import State
from ergora.autopilot.state import _events, _store
state = State(Path(sys.argv[1]))
directory, run = _store.load_run_state(state, sys.argv[2])
if sys.argv[3] == "rollback":
    with state.transaction() as db:
        db.execute("UPDATE autopilot_runs SET fencing_epoch=99 WHERE run_id=?", (directory.name,))
        _events.insert(db, directory.name, "uncommitted", {})
        os._exit(17)
run["feedback_notes"].append({"note": "committed"})
_store.save_run_state(directory, run)
_events.append_event(directory, "committed", {})
os._exit(17)
"""
    for phase in ("rollback", "commit"):
        child = subprocess.run([sys.executable, "-c", code, str(state.root), directory.name, phase], timeout=20)
        assert child.returncode == 17
        reopened = State(state.root, read_only=True)
        snapshot = engine.inspect_run(reopened, directory.name)
        events = engine.read_run_events(reopened, directory.name)["events"]
        if phase == "rollback":
            assert snapshot == original and len(events) == 2
        else:
            assert snapshot["fencing_epoch"] == original["fencing_epoch"] + 1
            assert snapshot["feedback_notes"] == [{"note": "committed"}]
            assert events[-1]["event"] == "committed" and events[-1]["seq"] == 3
            with pytest.raises(engine.AutopilotConflictError):
                _store.save_run_state(directory, original)


def test_stop_committed_after_final_review_blocks_automatic_completion(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    save = _store.save_run_state

    def stop_at_commit(directory, run, **kwargs):
        if run["status"] == "completed":
            _store.write_stop_flag(directory, run["run_id"], "stop before completion")
        return save(directory, run, **kwargs)

    monkeypatch.setattr(_store, "save_run_state", stop_at_commit)
    with pytest.raises(engine.AutopilotConflictError, match="STOP"):
        engine.start_run(state, raw_config={
            "project": "demo-proj", "workflow": "evidence-report", "goal": "Summarize results", "auto_accept": True,
        }, options=engine.StartOptions(leaf_runner=lambda _: _report_success()))
    summary, = engine.list_runs(state)
    assert summary["status"] == "stopped"
    assert "run_completed" not in {e["event"] for e in engine.read_run_events(state, summary["run_id"])["events"]}


def test_interrupted_auto_acceptance_can_publish_the_terminal_event_on_resume(tmp_path):
    state, _ = _make_project(tmp_path)
    calls = []

    def review(request):
        calls.append(request["leaf"]["path"])
        return _report_success()

    with state.transaction() as db:
        db.execute("""CREATE TRIGGER interrupt_completion BEFORE INSERT ON autopilot_events
                      WHEN NEW.event='run_completed' BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        engine.start_run(state, raw_config={
            "project": "demo-proj", "workflow": "evidence-report", "goal": "Summarize results", "auto_accept": True,
        }, options=engine.StartOptions(leaf_runner=review))
    summary, = engine.list_runs(state)
    assert summary["status"] == "running"
    launches = list(calls)
    with state.transaction() as db:
        db.execute("DROP TRIGGER interrupt_completion")
    completed = engine.advance_run(state, summary["run_id"], leaf_runner=review)
    assert completed["status"] == "completed" and calls == launches
    assert [e["event"] for e in engine.read_run_events(state, summary["run_id"])["events"]].count("run_completed") == 1


def test_stop_between_decision_read_and_commit_blocks_resume(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    config = {"project": "demo-proj", "workflow": install_reader(state, tmp_path, "author"), "goal": "Review",
              "checkpoints": {"author": {"mode": "human", "when": "before"}}}
    paused = engine.start_run(state, raw_config=config)
    rid = paused["run_id"]
    save = _store.save_run_state

    def stop_before_save(directory, run, **kwargs):
        assert run["status"] == "running"
        _store.write_stop_flag(directory, rid, "stop before approval")
        return save(directory, run, **kwargs)

    monkeypatch.setattr(_store, "save_run_state", stop_before_save)
    with pytest.raises(engine.AutopilotConflictError, match="STOP"):
        engine.decide_run(state, rid, "approve", options=engine.DecisionOptions(auto_advance=False))
    assert engine.inspect_run(state, rid) == paused


def test_stop_reloads_after_note_without_repeating_request(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"},
                           options=engine.StartOptions(auto_advance=False))
    rid = run["run_id"]
    write = _store.write_stop_flag

    def write_then_note(*args):
        request = write(*args)
        engine.append_note(State(state.root), rid, "During STOP")
        return request

    monkeypatch.setattr(_store, "write_stop_flag", write_then_note)
    stopped = engine.stop_run(state, rid, reason="Operator cancelled")
    assert stopped["status"] == "stopped" and stopped["stop_request"]["reason"] == "Operator cancelled"
    assert [item["note"] for item in stopped["feedback_notes"]] == ["During STOP"]
    events = engine.read_run_events(state, rid)["events"]
    assert [e["event"] for e in events][-3:] == ["stop_requested", "operator_note_added", "run_stopped"]


@pytest.mark.parametrize(("outcome", "status"), [("succeeded", "completed"), ("failed", "failed")])
def test_notes_racing_leaf_and_window_commits(tmp_path, monkeypatch, outcome, status):
    state, _ = _make_project(tmp_path)
    config = {"project": "demo-proj", "workflow": install_reader(state, tmp_path, "author"), "goal": "Review",
              "checkpoints": {"author": {"mode": "human", "when": "after"}}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    rid = run["run_id"]
    directory = _store.run_dir(state, rid)
    event = "leaf_" + status
    save = _store.save_run_state
    races = []
    callbacks = []
    launches = []

    def race(folder, snapshot, **kwargs):
        node = snapshot["node_states"]["root/author"]
        if node["status"] == status and not races:
            races.append("settling")
            engine.append_note(State(state.root), rid, "settling")
        elif races == ["settling"] and snapshot["feedback_notes"]:
            races.append("competing")
            writer = """import sys
from pathlib import Path
from ergora.autopilot.coordination import engine
from ergora.storage.state import State
engine.append_note(State(Path(sys.argv[1])), sys.argv[2], "competing")
"""
            subprocess.run([sys.executable, "-c", writer, str(state.root), rid], check=True, timeout=20)
        elif races == ["settling", "competing"] and callbacks:
            races.append("finishing")
            engine.append_note(State(state.root), rid, "finishing")
        return save(folder, snapshot, **kwargs)

    def observe(entry):
        if entry["event"] == event:
            callbacks.append(persistence.document(directory)["node_states"]["root/author"]["status"])

    def execute(ticket):
        launches.append(ticket["leaf"]["path"])
        return {"status": outcome, "result": {"summary": "Reviewed", "verdict": "approve"}}

    monkeypatch.setattr(_store, "save_run_state", race)
    result = engine.advance_run(state, rid, leaf_runner=execute, on_event=observe)
    assert result["status"] == ("failed" if outcome == "failed" else "awaiting_decision")
    assert callbacks == [status] and launches == ["root/author"]
    assert [item["note"] for item in result["feedback_notes"]] == ["competing", "settling", "finishing"]
    events = [e["event"] for e in persistence.events(directory)]
    assert events.count(event) == 1 and events.count("operator_note_added") == 3
    assert events.count("checkpoint_waiting") == int(outcome == "succeeded")


def test_retry_failed_forwards_failure_diagnostic_to_factual_reviewer_and_verifies_prefix(tmp_path):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(
        state,
        raw_config={
            **_REVIEW_CONFIG,
            "budget": {"max_concurrency": 1},
            "inputs": {"extra": {"leaf_projections": {_CORRECTNESS: "reviewer_factual_manifest"}}},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    rid = run["run_id"]
    seen_tasks: list[str] = []

    def fail_once(ticket):
        path = ticket["leaf"]["path"]
        if path != _CORRECTNESS:
            return {"status": "succeeded", "summary": "Axis clean", "verdict": "approve"}
        seen_tasks.append(ticket["task_text"])
        if len(seen_tasks) == 1:
            return {"status": "failed", "error": "Transient timeout on review attempt 1"}
        return {"status": "succeeded", "summary": "Full read verified", "verdict": "approve"}

    failed = engine.advance_run(state, rid, leaf_runner=fail_once)
    assert failed["status"] == "failed"
    _save_native_attempt(state, failed, _CORRECTNESS, "failed")
    resumed = engine.retry_failed_run(state, rid, leaf_runner=fail_once)
    assert resumed["status"] in {"completed", "awaiting_acceptance"} and len(seen_tasks) == 2
    assert "Retry Failure Diagnostic:" not in seen_tasks[0]
    assert "Retry Failure Diagnostic:" in seen_tasks[1]
    assert "Transient timeout on review attempt 1" in seen_tasks[1]

    rev_leaf = next(leaf for leaf in resumed["leaves"] if leaf["path"] == _CORRECTNESS)
    retried_run_id = resumed["node_states"][_CORRECTNESS]["last_run_id"]
    assert retried_run_id in resumed["dispatched_retry_diagnostics_by_attempt"]
    retried_bytes = seen_tasks[1].encode("utf-8")
    attempt_ref = _tasks.OpeningAttempt(1, retried_run_id)
    _tasks.verify_leaf_task_prefix(retried_bytes, resumed, rev_leaf, attempt_ref, [])

    # Even with attempts==1 (pre-dispatch failure retry), per-attempt binding still verifies legitimately.
    pre_dispatch_retry = {
        **resumed,
        "node_states": {**resumed["node_states"], _CORRECTNESS: {**resumed["node_states"][_CORRECTNESS], "attempts": 1}},
    }
    _tasks.verify_leaf_task_prefix(retried_bytes, pre_dispatch_retry, rev_leaf, attempt_ref, [])

    # Altered diagnostic text or missing per-attempt binding fails closed even when attempts >= 2.
    with pytest.raises(ValueError, match="retry diagnostic differs"):
        _tasks.verify_leaf_task_prefix(retried_bytes.replace(b"attempt 1", b"attempt 9"), resumed, rev_leaf, attempt_ref, [])
    unbound_round2 = {**resumed, "dispatched_retry_diagnostics_by_attempt": {}}
    with pytest.raises(ValueError, match="frozen task differs"):
        _tasks.verify_leaf_task_prefix(retried_bytes, unbound_round2, rev_leaf, attempt_ref, [])

    # A read-only retry must fit at least the attempt identity.
    run_dir = _store.run_dir(state, rid)
    composition = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)["composition"]
    tight_retry_state = _admission.build_retry_state(
        resumed, rev_leaf, {"last_run_id": "a" * 32, "summary": "x" * 180}, ("a" * 32, None, None, None, False),
    )
    tight_run = {
        **resumed,
        "node_states": {**resumed["node_states"], _CORRECTNESS: {**resumed["node_states"][_CORRECTNESS], **tight_retry_state}},
    }
    plain_bytes = _routing._compiled_prompt_bytes(
        composition, _CORRECTNESS, _tasks.build_leaf_task(resumed, rev_leaf),
    )
    tight_run["config"] = {**tight_run["config"], "budget": {**tight_run["config"]["budget"], "max_prompt_bytes": plain_bytes + 8}}
    with pytest.raises(workflow_definitions.PromptCapacityError, match="cannot fit"):
        _tasks._fit_leaf_task(tight_run, composition, rev_leaf, ([], {}, None), run_dir=run_dir)

    # Blind proposer retries must never leak failure diagnostics into the frozen brief.
    blind_run = engine.start_run(
        state,
        raw_config={
            **_REVIEW_CONFIG,
            "budget": {"max_concurrency": 1},
            "inputs": {"extra": {"leaf_projections": {_CORRECTNESS: "blind_problem_brief"}}},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    blind_tasks: list[str] = []

    def fail_blind_once(ticket):
        if ticket["leaf"]["path"] != _CORRECTNESS:
            return {"status": "succeeded", "summary": "Axis clean", "verdict": "approve"}
        blind_tasks.append(ticket["task_text"])
        if len(blind_tasks) == 1:
            return {"status": "failed", "error": "SECRET_BLIND_DIAGNOSTIC_MARKER"}
        return {"status": "succeeded", "summary": "Blind ok", "verdict": "approve"}

    blind_failed = engine.advance_run(state, blind_run["run_id"], leaf_runner=fail_blind_once)
    _save_native_attempt(state, blind_failed, _CORRECTNESS, "failed")
    blind_done = engine.retry_failed_run(state, blind_run["run_id"], leaf_runner=fail_blind_once)
    assert blind_done["status"] in {"completed", "awaiting_acceptance"} and len(blind_tasks) == 2
    assert blind_tasks[0] == blind_tasks[1] and "SECRET_BLIND_DIAGNOSTIC_MARKER" not in blind_tasks[1]


@pytest.mark.parametrize("block", ["allowed_backends", "host"])
def test_review_rotation_distinguishes_auto_and_explicit_unavailability(review_candidates, monkeypatch, block):
    from ergora.agents.backend_adapters.antigravity import AntigravityBackend

    state, config, first, packet = review_candidates
    candidate = packet(2)

    def unavailable(self):
        raise OSError("host unavailable")

    if block == "host":
        monkeypatch.setattr(AntigravityBackend, "check_invocation", unavailable)
    routing = {"allowed_backends": [" codex ", "codex"]} if block == "allowed_backends" else {}
    raw = {**config, "routing": routing}
    start = {"auto_advance": False, "prior_review": first["run_id"], "review_packet": candidate}
    run = engine.start_run(state, raw_config=raw, options=engine.StartOptions(**start))
    skipped, = [d for d in run["admission"]["diagnostics"] if d["code"] == "review_rotation_skipped"]
    assert len(skipped["axes"]) == 4 and block in skipped["message"] and "antigravity-cli" in skipped["message"]
    assert {r["tool"] for r in run["admission"]["routes"]} == {"codex"}
    if block == "allowed_backends":
        assert run["config"]["routing"]["allowed_backends"] == ["codex"]
        with pytest.raises(ValueError, match="blocked by routing.allowed_backends"):
            engine.start_run(state, raw_config=raw, options=engine.StartOptions(auto_advance=False))
    with pytest.raises(ValueError, match=r"^Explicit review rotation cannot be satisfied: Review rotation skipped .*requires at least two eligible families") as exc:
        engine.start_run(state, raw_config=raw, options=engine.StartOptions(**start, swap_review_models=True))
    assert block in str(exc.value)
    blocked = {"allowed_backends": [] if block == "allowed_backends" else ["antigravity-cli"]}
    with pytest.raises(ValueError, match="No permitted compatible reviewer route"):
        engine.start_run(state, raw_config={**config, "routing": blocked}, options=engine.StartOptions(**start))


def test_project_skill_scopes_eager_budget_and_run_opt_out(tmp_path, capsys, monkeypatch):
    state, _ = _make_project(tmp_path)
    for name, scope, activation, size in [
        ("plain", "", "index", 1), ("matching", "{roles: [reviewer]}", "index", 1),
        ("role", "{workflows: [engineering-review], roles: [writer, reviewer], leaves: [root/correctness]}", "eager", 1),
        ("wrong-flow", "{workflows: [dev-loop], roles: [writer, reviewer], leaves: [root/correctness]}", "eager", 1),
        ("wrong", "{roles: [writer], leaves: [root/correctness]}", "eager", 1),
        ("huge", "{roles: [reviewer]}", "eager", 18000), ("manual", "{roles: [reviewer]}", "manual", 1),
    ]:
        source = tmp_path / name
        source.mkdir()
        (source / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Demo\nactivation: {activation}\n"
                                         f"applies_to: {scope or '{}'}\n---\n{name} rule " + "x" * size)
        skills.import_bundle(state, "demo-proj", source)
    original_get = skills.get
    resolved = []

    def count_resolution(*args):
        version = original_get(*args)
        resolved.append(version["name"])
        return version

    cfg = {**_REVIEW_CONFIG, "mode": "text-only"}
    with monkeypatch.context() as patch:
        patch.setattr(skills, "get", count_resolution)
        run = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    assert resolved.count("huge") == 1
    profiles.save_profile(state, "opted-out", {**cfg, "project_skills": False})
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", "--profile", "opted-out",
                     "--no-advance", "--project-skills", "--compact", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["config"]["project_skills"] is True
    assert set(run["admission"]["leaf_skills"]) == {_CORRECTNESS}
    record, = run["admission"]["leaf_skills"][_CORRECTNESS]
    assert record["skill_id"] == "role"
    for version in (None, run["workflow"]["version"]):
        installed = engine.start_run(state, raw_config={**cfg, "workflow": run["workflow"]["id"], "workflow_version": version},
                                     options=engine.StartOptions(auto_advance=False))
        assert installed["admission"]["leaf_skills"] == run["admission"]["leaf_skills"]
    skipped, = [d for d in run["admission"]["diagnostics"] if d["code"] == "project_skills_require_task_mcp"]
    assert skipped["names"] == ["matching"]
    capped, = [d for d in run["admission"]["diagnostics"] if d["code"] == "project_skill_budget_capped"]
    assert capped["names"] == ["huge"]
    graph = workflow_definitions.inspect_manifest(_store.run_dir(state, run["run_id"]) / "manifest", material=True)["composition"]
    node = next(n for n in graph["instances"] if n["path"] == _CORRECTNESS)
    assert "role rule" in node["prompt"] and "matching rule" not in node["prompt"]
    assert "wrong-flow rule" not in node["prompt"]
    profiles.save_profile(state, "review", cfg)
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", "--no-advance", "--profile", "review",
                     "--no-project-skills", "--leaf-skill", f"{_CORRECTNESS}={record['selector']}"]) == 0
    explicit = json.loads(capsys.readouterr().out)
    assert explicit["admission"]["leaf_skills"] == run["admission"]["leaf_skills"]
    assert [d["code"] for d in explicit["admission"]["diagnostics"] if d["code"].startswith("project_skill")] == ["project_skills_disabled"]


def test_isolation_diagnostics_only_for_observed_reductions(tmp_path, monkeypatch, capsys):
    from ergora.agents.backend_adapters.codex import CodexBackend
    from ergora.autopilot.attempts import tool_nodes
    from ergora.autopilot.policy import _isolation_hints

    state, _ = _make_project(tmp_path)
    admission = {"execution_capabilities": {
        "x": {"requested": "host", "effective": "host", "network_isolated": False},
        "y": {"requested": "none", "effective": "host"}, "z": {"requested": "bwrap", "effective": "bwrap", "network_isolated": True},
        "w": {"requested": "landlock", "effective": "landlock", "network_isolated": False},
    }}
    _isolation_hints.warn_degraded_isolation(admission)
    assert not admission.get("diagnostics")
    policy = CodexBackend.composition_policy

    def reduced(self, mode):
        value = policy(self, mode)
        value["capabilities"]["backend_sandbox"].update(requested="bwrap", effective="landlock", network_isolated=False)
        return value

    monkeypatch.setattr(CodexBackend, "composition_policy", reduced)
    run = engine.start_run(state, raw_config={**_REVIEW_CONFIG, "mode": "text-only"}, options=engine.StartOptions(auto_advance=False))
    diag = run["admission"]["diagnostics"][-1]
    assert diag["code"] == "isolation_degraded" and diag["severity"] == "warning"
    assert engine.read_run_events(state, run["run_id"])["events"][0]["details"]["diagnostics"][-1] == diag
    assert "isolation_degraded" in autopilot_cli.format_run_human(run)
    bounded = {"diagnostics": [{"code": "evidence_defect", "severity": "error"}, {"code": "later"}, diag]}
    summary = "\n".join(autopilot_cli.format_admission_lines(bounded, limits=autopilot_cli.AdmissionFormatLimits(max_diagnostics=1)))
    assert summary.index("evidence_defect") < summary.index("isolation_degraded") and "+1 more diagnostics" in summary
    stripped = {**run, "admission": {**run["admission"], "diagnostics": run["admission"]["diagnostics"][:-1]}}
    manifest = _store.run_dir(state, run["run_id"]) / "manifest"
    graph = workflow_definitions.inspect_manifest(manifest, material=True)["composition"]

    def prompt(snapshot, leaf):
        task = _tasks.build_leaf_task(snapshot, leaf)
        return workflow_definitions.compile_input(graph, leaf["path"], task.content, run["config"]["budget"]["max_prompt_bytes"])[1]

    for leaf in run["leaves"]:
        rendered = prompt(run, leaf)
        assert rendered == prompt(stripped, leaf)
        assert b"isolation_degraded" not in rendered and diag["message"].encode() not in rendered
    config = tmp_path / "isolation.json"
    config.write_text(json.dumps({**_REVIEW_CONFIG, "mode": "text-only"}))
    command = ["--home", str(state.root), "workflow", "autopilot", "start", str(config), "--no-advance"]
    capsys.readouterr()
    for flags in (["--json"], ["--json", "--stream"], ["--stream", "--stream-format", "ndjson"]):
        assert cli.main([*command, *flags]) == 0
        captured = capsys.readouterr()
        assert json.loads(captured.out)["admission"]["diagnostics"][-1]["code"] == "isolation_degraded"
        assert all(json.loads(line)["event"] for line in captured.err.splitlines())
    record = {"binding": {"capability": "job.local", "intent": {"isolation": "auto_bwrap_or_fallback", "qualified_cpu_profile": "bwrap"}}}
    outcome = tool_nodes._outcome(record, {"effective_isolation": "landlock", "network_isolated": False, "abi_version": 3})
    run["node_states"]["job"] = {}
    _scheduler._apply_observed_leaf_result(run, "job", outcome)
    _scheduler._apply_observed_leaf_result(run, "job", outcome)
    assert [d["code"] for d in run["admission"]["diagnostics"]].count("isolation_degraded") == 1
    assert diag["observations"][-1]["phase"] == "worker" and diag["observations"][-1]["network_isolation_lost"]


def test_review_rotation_uses_remaining_families_when_a_third_destination_is_blocked():
    from ergora.agents.workflows import graph_bindings

    bindings = [
        {"tool": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "high"},
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        {"tool": "claude-code", "model": "claude-opus-4-6", "effort": "high"},
    ]
    graph = {"instances": [{"kind": "agent", "role": "reviewer", "path": f"root/{i}", "backend_request": b}
                           for i, b in enumerate(bindings)]}
    config = {"routing": {"allowed_backends": ["codex", "claude-code"], "swap_review_models": True}}
    active, = _provenance.rotate_review_models(config, graph)
    assert {path: row["to_backend"] for path, row in active["axes"].items()} == {
        "root/0": "claude-code", "root/1": "claude-code", "root/2": "codex",
    }

    expected = {"backend": "claude-code", "model": "claude-opus-4-6", "effort": "high"}
    assert config["routing"]["node_overrides"] == {
        "root/0": expected, "root/1": expected,
        "root/2": {"backend": "codex", "model": "gpt-6.3-astra", "effort": "high"},
    }
    routes = graph_bindings.RoundOptions("autopilot", 65536, leaf_routes=config["routing"]["node_overrides"])
    selected = [graph_bindings.select_graph_leaf_binding({}, leaf, {}, routes)[0] for leaf in graph["instances"]]
    assert selected == [bindings[2], bindings[2], bindings[0]]

    # A pinned destination still supplies its declared family to untouched axes.
    pinned = {"routing": {"node_overrides": {"root/2": {"mode": "text-only"}}, "swap_review_models": True,
                          "allowed_backends": ["codex", "claude-code"]}}
    partial, = _provenance.rotate_review_models(pinned, graph)
    assert set(partial["axes"]) == {"root/0", "root/1"}
    assert pinned["routing"]["node_overrides"] == {"root/0": expected, "root/1": expected, "root/2": {"mode": "text-only"}}


@pytest.mark.parametrize("case", ["parallel", "serial", "write"])
def test_reviewer_default_concurrency_requires_parallel_readonly_graph(tmp_path, case):
    state, _ = _make_project(tmp_path)
    ref = workflow_ref(agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer"), "agent")
    a, b, c = (workflow_leaf(name, ref) for name in ("a", "b", "c"))
    b["depends_on"] = ["a"]
    c["depends_on"] = ["b" if case == "serial" else "a"]
    doc = workflow_definition("review-test", [a, b, c])
    if case == "write":
        doc["permissions"]["write"] = ["workspace"]
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow", doc))
    config = {**_REVIEW_CONFIG, "workflow": doc["id"], "mode": "text-only"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    admission = run["admission"]
    assert admission["configured_max_concurrency"] == admission["effective_max_concurrency"] == (4 if case == "parallel" else 2)


def test_backend_allowlist_applies_outside_reviews(tmp_path):
    state, _ = _make_project(tmp_path)
    cfg = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Analyze", "mode": "text-only"}
    for bad in ("codez", "sqlite", "  ", 3):
        with pytest.raises(ValueError, match="routing.allowed_backends"):
            profiles.normalize_config({**cfg, "routing": {"allowed_backends": [bad]}})
    with pytest.raises(ValueError, match="root/author: .*blocked by routing.allowed_backends"):
        engine.start_run(state, raw_config={**cfg, "routing": {"allowed_backends": []}},
                         options=engine.StartOptions(auto_advance=False))
    assert not engine.list_runs(state)


def test_explicit_rotation_respects_timeout_only_and_rejects_all_pinned_axes(tmp_path, capsys):
    state, _ = _make_project(tmp_path)
    cfg = {**_REVIEW_CONFIG, "mode": "text-only"}
    opts = engine.StartOptions(auto_advance=False, swap_review_models=True)
    override = {_CORRECTNESS: {"leaf_timeout_seconds": 600}}
    rotated = engine.start_run(state, raw_config={**cfg, "routing": {"node_overrides": override}}, options=opts)
    overrides = rotated["config"]["routing"]["node_overrides"]
    assert overrides[_CORRECTNESS]["leaf_timeout_seconds"] == 600 and "backend" in overrides[_CORRECTNESS]
    for routing in ({"backend": "codex"}, {"review_backend": "codex"}, {"node_overrides": overrides}):
        with pytest.raises(ValueError, match="Explicit review rotation cannot be satisfied: routing overrides cover all reviewer axes"):
            engine.start_run(state, raw_config={**cfg, "routing": routing}, options=opts)
    profiles.save_profile(state, "pinned", {**cfg, "routing": {"review_backend": "codex"}})
    command = ["--home", str(state.root), "workflow", "autopilot", "start", "--profile", "pinned",
               "--no-advance", "--swap-review-models"]
    for flags in (["--json", "--compact"], ["--stream", "--stream-format", "ndjson"], ["--json", "--format", "human"],
                  ["--jso", "--format", "human"]):
        assert cli.main([*command, *flags]) == 2
        result = capsys.readouterr()
        assert not result.out and "ERROR:" not in result.err
        error = json.loads(result.err)
        assert error["event"] == "error"
        assert ("--json conflicts" if "human" in flags else "Explicit review rotation cannot be satisfied") in error["error"]
    for flags in (["--json"], ["--jso"], ["--stream-format=ndjson"], ["--stream-for=ndjson"]):
        assert cli.main([*command, *flags, "--max-concurrency", "invalid"]) == 2
        assert "--max-concurrency" in json.loads(capsys.readouterr().err)["error"]


def test_start_stream_format_uses_last_option_on_argument_error(capsys):
    args = ["workflow", "autopilot", "start", "--stream-format", "ndjson", "--stream-format", "human"]
    with pytest.raises(SystemExit) as exc:
        cli.main([*args, "--max-concurrency", "invalid"])
    assert exc.value.code == 2
    assert "usage:" in capsys.readouterr().err


def test_http_followup_review_accepts_only_inline_packet(review_candidates):
    client = pytest.importorskip("fastapi.testclient")
    from ergora.interfaces.http.web import create_app

    state, config, first, packet = review_candidates
    candidate = packet(2)
    payload = {"config": config, "prior_review": first["run_id"]}
    with client.TestClient(create_app(state.root), base_url="http://127.0.0.1", headers={"X-Ergora-Request": "1"}) as http:
        url = "/api/autopilot/runs"
        assert http.post(url, json={**payload, "review_packet": str(candidate)}).status_code == 422
        response = http.post(url, json={**payload, "review_packet": json.loads((candidate / "packet.json").read_bytes())})
        assert response.status_code == 200, response.text
        followup = response.json()
        assert followup["initial_context"]["prior_review"] == first["acceptance_report"]["review_ledger"]["rounds"]
        assert followup["initial_context"]["review_packet"]["packet_sha256"] == hashlib.sha256((candidate / "packet.json").read_bytes()).hexdigest()
        assert any(d["code"] == "review_rotation_active" for d in followup["admission"]["diagnostics"])


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP scope admission requires Linux or WSL2")
@pytest.mark.parametrize("limit", ["bytes", "files"])
def test_project_skill_manifest_caps_distinct_indexed_trees(tmp_path, limit):
    pytest.importorskip("mcp")
    state, _ = _make_project(tmp_path)
    for name in ("first", "second"):
        source = tmp_path / name
        source.mkdir()
        (source / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Demo\napplies_to: {{roles: [reviewer]}}\n---\nRead")
        if limit == "bytes":
            (source / "notes.md").write_bytes(b"x" * 5_010_000)
        else:
            for number in range(249 if name == "first" else 259):
                (source / f"note-{number}.md").write_text("note")
        skills.import_bundle(state, "demo-proj", source)
    run = engine.start_run(state, raw_config={**_REVIEW_CONFIG, "mode": "task-mcp"}, options=engine.StartOptions(auto_advance=False))
    index = run["admission"]["project_skill_index"]
    assert len(index) == 4 and all([item["name"] for item in items] == ["first"] for items in index.values())
    capped, = [d for d in run["admission"]["diagnostics"] if d["code"] == "project_skill_budget_capped"]
    assert capped["names"] == ["second"]
    trees = _store.run_dir(state, run["run_id"]) / "manifest/assets/leaf-skills"
    assert {file.name for file in trees.iterdir()} == {"first", "bindings.json"}


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP scope admission requires Linux or WSL2")
def test_overdeep_project_skill_does_not_evict_valid_review_skill(tmp_path):
    pytest.importorskip("mcp")
    state, _ = _make_project(tmp_path)
    for name in ("alpha", "zulu"):
        source = tmp_path / name
        source.mkdir()
        (source / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Demo\napplies_to: {{roles: [reviewer]}}\n---\nRead")
        if name == "alpha":
            nested = source.joinpath(*(["sub"] * 33))
            nested.mkdir(parents=True)
            (nested / "note.md").write_text("Too deep")
        skills.import_bundle(state, "demo-proj", source)
    run = engine.start_run(state, raw_config={**_REVIEW_CONFIG, "mode": "task-mcp"}, options=engine.StartOptions(auto_advance=False))
    index = run["admission"]["project_skill_index"]
    assert len(index) == 4 and all([item["name"] for item in items] == ["zulu"] for items in index.values())
    capped, = [d for d in run["admission"]["diagnostics"] if d["code"] == "project_skill_budget_capped"]
    assert capped["names"] == ["alpha"]


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP scope admission requires Linux or WSL2")
def test_project_skill_byte_budget_prioritizes_later_leaf_over_role(tmp_path):
    pytest.importorskip("mcp")
    state, _ = _make_project(tmp_path)
    config = {**_REVIEW_CONFIG, "mode": "task-mcp"}
    opts = engine.StartOptions(auto_advance=False)
    baseline = engine.start_run(state, raw_config=config, options=opts)
    last = baseline["leaves"][-1]["path"]
    for name, scope in (("general", "{roles: [reviewer]}"), ("specific", f"{{leaves: [{last}]}}")):
        source = tmp_path / name
        source.mkdir()
        (source / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Demo\napplies_to: {scope}\n---\nRead")
        (source / "notes.md").write_bytes(b"x" * 5_100_000)
        skills.import_bundle(state, "demo-proj", source)
    run = engine.start_run(state, raw_config=config, options=opts)
    index = run["admission"]["project_skill_index"]
    assert list(index) == [last] and [item["name"] for item in index[last]] == ["specific"]
    capped, = [d for d in run["admission"]["diagnostics"] if d["code"] == "project_skill_budget_capped"]
    assert capped["names"] == ["general"]


@pytest.mark.parametrize("strict", [True, False])
def test_bundle_capacity_types(tmp_path, strict):
    from ergora.storage.assets import MAX_TREE_BYTES, BundleCapacityError, inventory_tree

    tree = tmp_path / "bundle"
    (tree / "one" / "two").mkdir(parents=True)
    for directories, depth in ((1, None), (None, 1)):
        with pytest.raises(BundleCapacityError, match="directory count or depth limit"):
            inventory_tree(tree, reject_symlink_ancestors=strict, max_directories=directories, max_depth=depth)
    with (tree / "large").open("wb") as stream:
        stream.truncate(MAX_TREE_BYTES + 1)
    with pytest.raises(BundleCapacityError, match="10 MB / 500 files"):
        inventory_tree(tree, reject_symlink_ancestors=strict)


def test_failed_worker_preserves_verified_isolation_loss_through_recovery(tmp_path):
    from ergora.agents.tools import job_tool
    from ergora.autopilot.attempts import tool_nodes
    from ergora.runtime.jobs import JobHandle, JobObservation
    from ergora.runtime.jobs.contract import resource_name
    from ergora.storage.assets import write_immutable_record

    state, _ = _make_project(tmp_path)
    operation = "a" * 32
    request = {"isolation": "auto_bwrap_or_fallback", "command": ["false"], "timeout_seconds": 5}
    intent = {**request, "qualified_cpu_profile": "bwrap", "provider": "local"}
    leaf = {"path": "root/job", "capability": "job.local", "depends_on": []}
    bindings = {"root/job": {"capability": "job.local", "intent": intent, "request": request}}
    run = {"run_id": "a" * 16, "project": "demo-proj", "project_revision": 1, "manifest_digest": "b" * 64,
           "round": 1, "config": {}, "admission": {"tool_bindings": bindings, "tool_clock": tool_nodes.grant_clock(60)},
           "node_states": {"root/job": {}}}
    run_dir = _store.run_dir(state, run["run_id"], create=True)
    write_immutable_record(run_dir / "tool-grant.json", {
        "run_id": run["run_id"], "manifest_digest": run["manifest_digest"], "project_revision": 1,
        "bindings": bindings, "clock": run["admission"]["tool_clock"],
    })
    source = run_dir / "inputs" / operation
    source.mkdir(parents=True)
    record = tool_nodes.request(state, run, leaf, operation)
    entry = {"input_dir": str(source), "input_digest": tool_nodes.prepare(source, record)["digest"],
             "round": 1, "agent_run_id": operation}
    identity = tool_nodes.dispatch_identity(record)
    directory = state.root / "graph-jobs" / operation
    worker = directory / resource_name(operation, "job")
    worker.mkdir(parents=True)
    write_immutable_record(directory / "intent.json", identity)
    controls = {"effective_isolation": "landlock", "network_isolated": False, "abi_version": 3,
                "handled_access_fs": landlock.FS_TRUNCATE, "confinement_enforced": True,
                "device_control": "host", "verifier_sha256": "a" * 64}
    raw = json.dumps(controls).encode()
    (worker / "isolation.json").write_bytes(raw)
    handle = JobHandle("local", operation, "job", "uid")
    terminal = job_tool._terminal(state, identity, None, directory, handle, JobObservation("failed", 1))
    assert terminal["status"] == "failed" and terminal["execution_controls"]["abi_version"] == 3
    outcome = tool_nodes.reconcile(state, run, leaf, entry)
    _scheduler._apply_observed_leaf_result(run, "root/job", outcome)
    assert run["node_states"]["root/job"]["status"] == "failed"
    diag, = run["admission"]["diagnostics"]
    assert diag["code"] == "isolation_degraded"
    assert diag["observations"] == [{"path": "root/job", "phase": "worker", "requested": "bwrap",
                                     "effective": "landlock", "network_isolation_lost": True, "abi_version": 3}]
    (worker / "isolation.json").write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="Failed Job execution controls"):
        job_tool.observe(state, identity, request)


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
    ticket, = _prepare_review_inputs(state, run)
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
    ticket, = _prepare_review_inputs(state, run)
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
    tickets = {ticket.leaf["path"]: ticket for ticket in _prepare_review_inputs(state, run)}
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
    assert findings.engineering_leaf(run, plain["path"])
    assert not findings.engineering_leaf(run, tool["path"])
    run["leaves"].append({"path": "root/review", **workflow})
    assert not findings.engineering_leaf(run, plain["path"])
    assert findings.engineering_leaf(run, "root/absent")


@pytest.mark.parametrize("task,goal", [("Audience: public", "Report"), ('{"topic":"q3"}', "Audience: public Q3 summary")])
def test_report_binds_operator_audience_despite_inline_material(tmp_path, task, goal):
    state, repo = _make_project(tmp_path, notes="Audience: internal\nContext only")
    evidence = repo / "analysis.txt"
    evidence.write_text("Audience: internal\nEvidence only", encoding="utf-8")
    config = {"project": "demo-proj", "workflow": "evidence-report", "mode": "text-only",
              "goal": goal, "inputs": {"task_text": task, "context_files": ["notes.md"]}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, evidence_files=(evidence,)))
    ticket, = _prepare_review_inputs(state, run)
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
    ticket, = _prepare_review_inputs(state, run)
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
