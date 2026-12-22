"""Autopilot admission, profiles, provider routing and project Skills."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fixtures.autopilot_support import (
    CLEAN_REVIEW,
    CORRECTNESS,
    REPORT_RESPONSE,
    REVIEW_CONFIG,
    install_asymmetric_dag_workflow,
    install_flow_workflow,
    install_reader,
    install_training_dag,
    install_workspace_workflow,
    patch_supported_task_mcp_preflight,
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

import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.runs as agent_runs
import ergora.definitions.agents as agent_definitions
import ergora.definitions.skills as skills
import ergora.definitions.workflows as workflow_definitions
from ergora.agents import run_inspection
from ergora.agents.attempts import run_admission
from ergora.agents.backend_adapters import headless
from ergora.autopilot.attempts import _agent_receipts, _outcomes, _routing
from ergora.autopilot.coordination import _scheduler, engine
from ergora.autopilot.inputs import _admission, _provenance, _views
from ergora.autopilot.policy import _types, profiles
from ergora.autopilot.prompts import _capacity, _task_context, _tasks
from ergora.autopilot.state import _store
from ergora.configuration import projects
from ergora.interfaces import cli
from ergora.interfaces.terminal import autopilot_cli
from ergora.review import findings
from ergora.runtime import landlock
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State

pytestmark = pytest.mark.usefixtures("supported_headless_preflight")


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
    ("test-training-dag", 250_000, (64_000, 64_000, 64_000),
     r"root/analysis/design: Antigravity text-only compiled prompt.*190,000-byte limit"),
])
def test_initial_leaf_prompt_capacity_refuses_run_before_backend(tmp_path: Path, workflow, budget, sizes, message):
    state, repo = _make_project(tmp_path)
    if workflow == "test-training-dag":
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
                                          "source": source, "mode": "text-only",
                                          "requested_effort": "xhigh" if source == "operator-override" else None,
                                          "effective_effort": "xhigh"}]


def test_autopilot_start_rejects_project_change_during_manifest_freeze(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    prepare = engine.workflow_definitions.prepare_manifest
    events = []

    def freeze_then_change_project(*args, **kwargs):
        manifest = prepare(*args, **kwargs)
        projects.bind(state, "demo-proj", "memory", {"tool": "sqlite"}, expected_revision=1)
        return manifest

    monkeypatch.setattr(engine.workflow_definitions, "prepare_manifest", freeze_then_change_project)
    with pytest.raises(ValueError, match="Project revision changed"):
        engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report",
                                            "goal": "Verify the admitted project revision"},
                         options=engine.StartOptions(auto_advance=False, on_event=events.append))
    assert engine.list_runs(state, project_id="demo-proj") == []
    assert events == []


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
    wf = install_flow_workflow(state, tmp_path, reviewed=True)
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
    assert all(0 < req["effective_leaf_seconds"] <= req["hard_timeout_seconds"] and req["deadline_utc"].endswith("Z")
               for req in calls)
    review_prompt = next(req["task_text"] for req in calls if req["leaf"]["role"] == "reviewer")
    assert "Custom fixture response" in review_prompt
    assert "result_sha256=" not in review_prompt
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


def test_r3_allowlist_checkpoint_conflicts_and_input_limits(tmp_path):
    state, repo = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")

    # The standalone route selector and unknown operations cannot run as Autopilot leaves.
    for bad_kind in ("choose-agent", "custom-future-op"):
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
    for raw, suffix, reason in (
        (deep_yaml, ".yaml", "Autopilot config YAML exceeds 64 levels"),
        (deep_toml, ".toml", "Invalid TOML in Autopilot config: maximum recursion depth"),
        (deep_json, ".json", "Invalid JSON in Autopilot config: maximum recursion depth"),
    ):
        with pytest.raises(ValueError, match=reason):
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


@pytest.mark.parametrize("profile", [False, True])
def test_start_refuses_ignored_codex_provider_with_sanitized_guidance(codex_profile, ambient_provider, capsys, profile):
    if profile:
        ambient_provider.write_text('model_provider = "openai"\nprofile = "custom"\n[profiles.custom]\n'
                                    'model_provider = "private-provider"\n')
    args = ["--home", str(codex_profile.root), "run", "start", "--profile", "trace", "--no-advance"]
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
    args = ["--home", str(codex_profile.root), "run", "start", "--profile", "trace",
            "--codex-config", str(path), "--auto-accept"]
    assert cli.main(args) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == "completed"
    assert run["config"]["routing"]["codex_config"] == str(path)
    assert profiles.load_profile(codex_profile, "trace")["config"]["routing"]["codex_config"] is None
    command = json.loads(argv.read_text(encoding="utf-8"))
    assert "--ignore-user-config" in command and f'model_provider="{provider}"' in command
    assert "private-provider" not in str(command) and "sandbox_mode" not in str(command)


@pytest.mark.parametrize("prefix", ["", 'model_provider = "openai"\nprofile = "custom"\n[profiles.custom]\n'])
def test_missing_explicit_provider_rejected_before_dispatch(codex_profile, tmp_path, prefix):
    path = tmp_path / "provider.toml"
    path.write_text(prefix + 'model_provider = "custom"')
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
        options=engine.StartOptions(leaf_runner=lambda _: report_success("Done")),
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
    subprocess.run(["git", "add", "README.md", "notes.md"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "-qm", "baseline"], cwd=repo, check=True)
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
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
    with pytest.raises(ValueError, match="Blind problem brief requires offline text-only permissions without workspace access"):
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


@pytest.fixture
def task_mcp_project(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path, "ap-proj")
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
    return state, {
        "backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
        "allow_provider_switch": True, "backend_reason": "Select the supported task-mcp backend",
    }


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity task-mcp runs on Linux")
def test_task_mcp_mode_config_cli_dispatch(tmp_path, task_mcp_project, monkeypatch, capsys):
    state, scoped_routing = task_mcp_project
    assert set(profiles.VALID_MODES) == {"text-only", "task-mcp"}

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
        "run",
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
        return report_success("task-mcp ok")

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


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity task-mcp runs on Linux")
def test_task_mcp_mode_fails_closed_on_permission_or_receipt_mismatch(tmp_path, task_mcp_project, monkeypatch):
    state, scoped_routing = task_mcp_project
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
            "--home", str(state.root), "run", "decide", ov_run2["run_id"], "approve",
            "--decision-id", ov_run2["pending_decision"]["decision_id"],
        ]) == 1
        failed = json.loads(capsys.readouterr().out)
        assert failed["status"] == "failed"
        assert re.search(rf"root/analysis/design.*root/flow/map.*Run {src_id}.*shortfall \d+ bytes", failed["stop_reason"])
        assert ov_run["admission"]["prompt_budgets"]["root/analysis/design"]["effective_limit_bytes"] == 190_000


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
            "workflow": install_asymmetric_dag_workflow(state, tmp_path),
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
        return report_success("Read frozen evidence")

    ticket, = prepare_review_inputs(state, run)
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
        engine.start_run(state, raw_config={**REVIEW_CONFIG, "inputs": {"extra": {"review_scope": invalid}}},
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


_REVIEW_SKILL = "ergora-pretraining-reviewer"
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
    config_path.write_text(json.dumps({**REVIEW_CONFIG, "mode": "text-only",
                                       "leaf_skills": {CORRECTNESS: _REVIEW_SKILL}}), encoding="utf-8")
    binding = f"{CORRECTNESS}={selector}"
    assert cli.main(["--home", str(state.root), "run", "start", str(config_path),
                     "--leaf-skill", binding, "--leaf-skill", binding, "--no-advance"]) == 0
    started = json.loads(capsys.readouterr().out)
    assert started["config"]["leaf_skills"] == {CORRECTNESS: [_REVIEW_SKILL, selector]}
    bundled, local = started["admission"]["leaf_skills"][CORRECTNESS]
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
    assert {path for path, prompt in prompts.items() if "Original reference" in prompt} == {CORRECTNESS}
    assert all("Replacement reference" not in prompt for prompt in prompts.values())


def test_project_leaf_skill_profile_pins_non_head_in_admitted_project(tmp_path):
    state, repo = _make_project(tmp_path)
    _import_project_skill(state, tmp_path)
    candidate = _import_project_skill(state, tmp_path, note="Candidate reference")
    selector = f"project:local-guide@{candidate['digest']}"
    config = {**REVIEW_CONFIG, "leaf_skills": {CORRECTNESS: [selector]}}
    profiles.save_profile(state, "candidate", config)
    opts = engine.StartOptions(auto_advance=False)
    run = engine.start_run(state, profile_name="candidate", options=opts)
    record, = run["admission"]["leaf_skills"][CORRECTNESS]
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
        profiles.normalize_config({**REVIEW_CONFIG, "leaf_skills": {CORRECTNESS: selector}})


def test_project_leaf_skill_rejects_reserved_import_and_invalid_pins(tmp_path):
    state, _ = _make_project(tmp_path)
    with pytest.raises(ValueError, match="reserved"):
        _import_project_skill(state, tmp_path, name="ergora-custom")
    assert not skills.versions(state, "demo-proj")["versions"]
    first = _import_project_skill(state, tmp_path)
    second = _import_project_skill(state, tmp_path, note="Another version")
    selector = f"project:local-guide@{first['digest']}"
    for selection, reason in (
        ({CORRECTNESS: "project:local-guide@" + "0" * 64}, "Unknown skill version"),
        ({CORRECTNESS: f"project:other@{first['digest']}"}, "name"),
        ({CORRECTNESS: selector, "root/architecture": f"project:local-guide@{second['digest']}"}, "Conflicting"),
    ):
        with pytest.raises(ValueError, match=reason):
            engine.start_run(state, raw_config={**REVIEW_CONFIG, "leaf_skills": selection},
                             options=engine.StartOptions(leaf_runner=lambda _: pytest.fail("Unexpected dispatch")))
    (Path(first["path"]) / "notes.md").write_text("Changed", encoding="utf-8")
    with pytest.raises(ValueError, match="Stored skill content changed"):
        engine.start_run(state, raw_config={**REVIEW_CONFIG, "leaf_skills": {CORRECTNESS: selector}},
                         options=engine.StartOptions(auto_advance=False))
    assert engine.list_runs(state) == []


@pytest.mark.parametrize("source", ["profile", "cli", "python"])
def test_leaf_skill_survives_reopen_only_in_selected_prompt(tmp_path, capsys, monkeypatch, source):
    from ergora.definitions.skills import digest_tree

    state, _ = _make_project(tmp_path)
    skill_source = workflow_definitions._PRESETS / "skills" / _REVIEW_SKILL
    text = (skill_source / "SKILL.md").read_text(encoding="utf-8")
    digest, _ = digest_tree(skill_source)
    cfg = dict(REVIEW_CONFIG)
    expected_ids = [_REVIEW_SKILL]
    if source == "cli":
        cfg["leaf_skills"] = {CORRECTNESS: "ergora-posttraining-reviewer"}
        expected_ids = sorted([_REVIEW_SKILL, "ergora-posttraining-reviewer"])
        config_path = tmp_path / "run.json"
        config_path.write_text(json.dumps(cfg), encoding="utf-8")
        binding = f"{CORRECTNESS}={_REVIEW_SKILL}"
        assert cli.main(["--home", str(state.root), "run", "start", str(config_path),
                         "--leaf-skill", binding, "--leaf-skill", binding, "--no-advance"]) == 0
        started = json.loads(capsys.readouterr().out)
    elif source == "profile":
        config = {**cfg, "leaf_skills": {CORRECTNESS: _REVIEW_SKILL}}
        saved = profiles.save_profile(state, "review", config)
        assert profiles.parse_config_bytes(profiles.export_profile_yaml(saved).encode(), ".yaml") == saved["config"]
        started = engine.start_run(state, profile_name="review", options=engine.StartOptions(auto_advance=False))
    else:
        started = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(
            leaf_skills={CORRECTNESS: [_REVIEW_SKILL]}, auto_advance=False))
    assert started["config"]["leaf_skills"] == {CORRECTNESS: expected_ids}
    records = started["admission"]["leaf_skills"][CORRECTNESS]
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
    assert set(prompts) == {CORRECTNESS, "root/architecture", "root/code-quality", "root/test-quality"}
    for path, prompt in prompts.items():
        assert (text in prompt) == (path == CORRECTNESS)
        assert (digest in prompt) == (path == CORRECTNESS)


@pytest.mark.parametrize(("path", "skill", "error"), [
    (CORRECTNESS, "missing-skill", "Unknown bundled shared Skill"),
    (CORRECTNESS, "../outside", "Invalid Skill selector"),
    ("root/missing", _REVIEW_SKILL, "requires an existing Agent leaf"),
    ("root/gather", _REVIEW_SKILL, "requires an existing Agent leaf"),
])
def test_leaf_skill_invalid_binding_refuses_dispatch(tmp_path, path, skill, error):
    state, _ = _make_project(tmp_path)
    with pytest.raises(ValueError, match=error):
        engine.start_run(state, raw_config={**REVIEW_CONFIG, "leaf_skills": {path: skill}},
                         options=engine.StartOptions(leaf_runner=lambda _: pytest.fail("Dispatched rejected binding")))
    assert engine.list_runs(state) == []


@pytest.mark.parametrize("value", ["root/correctness", "=skill", "root/correctness=", "root/correctness=a=b"])
def test_malformed_cli_leaf_skill_refuses_dispatch(tmp_path, capsys, value):
    state, _ = _make_project(tmp_path)
    config_path = tmp_path / "run.json"
    config_path.write_text(json.dumps(REVIEW_CONFIG), encoding="utf-8")
    assert cli.main(["--home", str(state.root), "run", "start", str(config_path),
                     "--leaf-skill", value]) != 0
    assert "LEAF=SELECTOR" in capsys.readouterr().err
    assert engine.list_runs(state) == []


@pytest.mark.parametrize("damage", ["edit", "delete"])
def test_leaf_skill_damage_refuses_entire_dispatch_batch(tmp_path, damage):
    state, _ = _make_project(tmp_path)
    started = engine.start_run(state, raw_config={**REVIEW_CONFIG, "leaf_skills": {CORRECTNESS: _REVIEW_SKILL}},
                               options=engine.StartOptions(auto_advance=False))
    directory = _store.run_dir(state, started["run_id"])
    record, = started["admission"]["leaf_skills"][CORRECTNESS]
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
    cfg = {**REVIEW_CONFIG, "leaf_skills": {CORRECTNESS: _REVIEW_SKILL}}
    started = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    size = started["admission"]["prompt_budgets"][CORRECTNESS]["base_compiled_bytes"]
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
        config = {**REVIEW_CONFIG, "leaf_skills": {CORRECTNESS: _REVIEW_SKILL}}
    started = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    directory = _store.run_dir(state, started["run_id"])
    if indexed:
        assert not started["admission"]["leaf_skills"]
        assert started["admission"]["project_skill_index"]["root/author"][0]["name"] == "local-guide"
        member = directory / "manifest/assets/leaf-skills/local-guide/SKILL.md"
    else:
        record, = started["admission"]["leaf_skills"][CORRECTNESS]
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
    run = engine.start_run(state, raw_config={**REVIEW_CONFIG, "budget": {"max_concurrency": 1},
                                              "leaf_skills": {CORRECTNESS: _REVIEW_SKILL}},
                           options=engine.StartOptions(on_event=on_event, leaf_runner=lambda _: pytest.fail("Sent after STOP")))
    assert run["status"] == "stopped"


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
        "--home", str(state.root), "run", "start", "--profile", "review",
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
    for ticket in prepare_review_inputs(state, swapped):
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

    config = {**REVIEW_CONFIG, "mode": "text-only"}
    first = engine.start_run(state, raw_config=config, options=engine.StartOptions(review_packet=packet(1), review_tier="full"))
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
    command = ["--home", str(state.root), "run", "start", "--no-advance",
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
    command = ["--home", str(state.root), "run", "start", "--no-advance",
               "--review-packet", str(candidate), "--profile", "review", "--codex-config", str(codex), "--review-tier", "full"]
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
    config = {**REVIEW_CONFIG, "workflow": workflow, "mode": "text-only"}

    def routes(swap):
        run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, swap_review_models=swap))
        assert findings.engineering(run["workflow"])
        return {r["path"]: (r["tool"], r["model"]) for r in run["admission"]["routes"]}

    declared, rotated = routes(False), routes(True)
    assert len(set(declared.values())) == 2
    assert all({declared[path], rotated[path]} == set(declared.values()) for path in declared)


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
            engine.start_run(state, raw_config={**REVIEW_CONFIG, "workflow": workflow},
                             options=engine.StartOptions(auto_advance=False, swap_review_models=True))
    for value in ("true", None, 0):
        with pytest.raises(ValueError, match="swap_review_models"):
            profiles.normalize_config({**base, "routing": {"swap_review_models": value}})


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
    profiles.save_profile(state, "review", {**REVIEW_CONFIG, "mode": "text-only"})
    assert cli.main(["--home", str(state.root), "run", "start", "--profile", "review",
                     "--review-packet", str(packet), "--preflight", str(output), "--no-advance",
                     "--leaf-skill", "root/correctness=ergora-security-review"]) == 0
    run = json.loads(capsys.readouterr().out)
    assert all(d["code"] != "security_review_recommended" for d in run["admission"]["diagnostics"])
    assert run["admission"]["security_surface_touched"] == [
        {"path": "src/auth_api.py", "reasons": ["authorization", "external input"]}]
    assert run["admission"]["preflight_sha256"] == bundle["bundle_sha256"]
    assert set(run["admission"]["leaf_skills"]) == {CORRECTNESS}
    assert len(run["leaves"]) == 4 and all(leaf["review_requirement"] == "required" for leaf in run["leaves"])
    blind = {**REVIEW_CONFIG, "inputs": {"extra": {"leaf_projections": {"correctness": "blind_problem_brief"}}}}
    with pytest.raises(ValueError, match="Blind leaf root/correctness"):
        engine.start_run(state, raw_config=blind,
                         options=engine.StartOptions(review_packet=packet, auto_advance=False, preflight=output))
    output.unlink()
    checks.unlink()
    for ticket in prepare_review_inputs(state, run):
        prompt = (ticket.input_dir / "prompt.txt").read_text()
        assert "advisory finding" in prompt and "operator_attestation" in prompt
        assert ("Differential security review" in prompt) == (ticket.leaf["path"] == CORRECTNESS)
    run["initial_context"]["preflight"]["summary"]["items"].clear()
    with pytest.raises(ValueError, match="digest"):
        _task_context._opening_task(run, run["leaves"][0], 1)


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

    cfg = {**REVIEW_CONFIG, "mode": "text-only"}
    with monkeypatch.context() as patch:
        patch.setattr(skills, "get", count_resolution)
        run = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    assert resolved.count("huge") == 1
    profiles.save_profile(state, "opted-out", {**cfg, "project_skills": False})
    assert cli.main(["--home", str(state.root), "run", "start", "--profile", "opted-out",
                     "--no-advance", "--project-skills", "--compact", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["config"]["project_skills"] is True
    assert set(run["admission"]["leaf_skills"]) == {CORRECTNESS}
    record, = run["admission"]["leaf_skills"][CORRECTNESS]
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
    node = next(n for n in graph["instances"] if n["path"] == CORRECTNESS)
    assert "role rule" in node["prompt"] and "matching rule" not in node["prompt"]
    assert "wrong-flow rule" not in node["prompt"]
    profiles.save_profile(state, "review", cfg)
    assert cli.main(["--home", str(state.root), "run", "start", "--no-advance", "--profile", "review",
                     "--no-project-skills", "--leaf-skill", f"{CORRECTNESS}={record['selector']}"]) == 0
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
    run = engine.start_run(state, raw_config={**REVIEW_CONFIG, "mode": "text-only"}, options=engine.StartOptions(auto_advance=False))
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
    config.write_text(json.dumps({**REVIEW_CONFIG, "mode": "text-only"}))
    command = ["--home", str(state.root), "run", "start", str(config), "--no-advance"]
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
    config = {**REVIEW_CONFIG, "workflow": doc["id"], "mode": "text-only"}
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
    cfg = {**REVIEW_CONFIG, "mode": "text-only"}
    opts = engine.StartOptions(auto_advance=False, swap_review_models=True)
    override = {CORRECTNESS: {"leaf_timeout_seconds": 600}}
    rotated = engine.start_run(state, raw_config={**cfg, "routing": {"node_overrides": override}}, options=opts)
    overrides = rotated["config"]["routing"]["node_overrides"]
    assert overrides[CORRECTNESS]["leaf_timeout_seconds"] == 600 and "backend" in overrides[CORRECTNESS]
    for routing in ({"backend": "codex"}, {"review_backend": "codex"}, {"node_overrides": overrides}):
        with pytest.raises(ValueError, match="Explicit review rotation cannot be satisfied: routing overrides cover all reviewer axes"):
            engine.start_run(state, raw_config={**cfg, "routing": routing}, options=opts)
    profiles.save_profile(state, "pinned", {**cfg, "routing": {"review_backend": "codex"}})
    command = ["--home", str(state.root), "run", "start", "--profile", "pinned",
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
    run = engine.start_run(state, raw_config={**REVIEW_CONFIG, "mode": "task-mcp"}, options=engine.StartOptions(auto_advance=False))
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
    run = engine.start_run(state, raw_config={**REVIEW_CONFIG, "mode": "task-mcp"}, options=engine.StartOptions(auto_advance=False))
    index = run["admission"]["project_skill_index"]
    assert len(index) == 4 and all([item["name"] for item in items] == ["zulu"] for items in index.values())
    capped, = [d for d in run["admission"]["diagnostics"] if d["code"] == "project_skill_budget_capped"]
    assert capped["names"] == ["alpha"]


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP scope admission requires Linux or WSL2")
def test_project_skill_byte_budget_prioritizes_later_leaf_over_role(tmp_path):
    pytest.importorskip("mcp")
    state, _ = _make_project(tmp_path)
    config = {**REVIEW_CONFIG, "mode": "task-mcp"}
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


@pytest.mark.parametrize("workflow,goal,expected", [
    ("engineering-review", "Review the pretraining RFC", ["ergora-design-rfc-review", "ergora-pretraining-reviewer"]),
    ("evidence-report", "Report optimization results", ["ergora-optimization-report"]),
])
def test_contextual_skill_hints_reach_admission_without_attachment(tmp_path, workflow, goal, expected):
    state, _ = _make_project(tmp_path)
    config = {**REVIEW_CONFIG, "workflow": workflow, "goal": goal, "mode": "text-only"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    hints = [d["message"] for d in run["admission"]["diagnostics"] if d["code"] == "leaf_skill_recommended"]
    assert sorted(item.split("=")[-1].removesuffix(".") for item in hints) == expected
    assert not run["config"].get("leaf_skills")


def test_typed_leaf_attribution_rejects_text_guessing_and_unbound_batch_errors(tmp_path, monkeypatch):
    from ergora.autopilot.attempts import _routing
    from ergora.autopilot.coordination import _scheduler
    from ergora.autopilot.dispatch import _dispatch
    from ergora.autopilot.policy import _control_flow, _types
    from ergora.autopilot.prompts import _feedback, _staging

    assert not hasattr(_scheduler, "_match_rejected_leaf")
    candidates = [
        {"path": "root/review", "short_path": "review", "role": "reviewer"},
        {"path": "root/review-extra", "short_path": "review-extra", "role": "reviewer"},
    ]
    ctx = _types.ExecContext(State(tmp_path / "home"), tmp_path / "run")

    # 1. Second leaf whose path has the first leaf's path as a prefix.
    cap_err = _routing.LeafPromptCapacityError(
        "root/review-extra",
        "Autopilot leaf root/review-extra cannot fit",
        measured_bytes=2048,
        limit_bytes=1024,
    )
    assert isinstance(cap_err, workflow_definitions.PromptCapacityError)
    assert cap_err.measured_bytes == 2048 and cap_err.limit_bytes == 1024
    monkeypatch.setattr(_dispatch, "prepare_tickets_locked", lambda *a, **kw: (_ for _ in ()).throw(cap_err))
    tickets, rejection = _scheduler._prepare_batch_locked(ctx, {"run_id": "r1"}, candidates, None)
    assert tickets == [] and rejection is not None and rejection.leaf["path"] == "root/review-extra"

    # 2. Error text mentions ONLY the upstream producer (which happens to be first candidate), not consumer.
    producer_meta = {"instance": "root/review", "run_id": "up-1", "input_digest": "a" * 64, "result_sha256": "b" * 64}
    fm_err = _feedback.FlowMapBlockError(
        "upstream root/review produced invalid flow map",
        reason="missing-flow-map",
        producer=producer_meta,
        leaf_path="root/review-extra",
    )
    monkeypatch.setattr(_dispatch, "prepare_tickets_locked", lambda *a, **kw: (_ for _ in ()).throw(fm_err))
    tickets, rejection = _scheduler._prepare_batch_locked(ctx, {"run_id": "r1"}, candidates, None)
    assert tickets == [] and rejection is not None
    assert rejection.leaf["path"] == "root/review-extra"
    assert rejection.flow_map_block == {"reason": "missing-flow-map", "producer": producer_meta}

    # 3. Translated / non-English error text with zero path substring still binds exact consumer leaf.
    zh_err = _routing.LeafPromptCapacityError("root/review-extra", "提示词超出上限", measured_bytes=4096, limit_bytes=1024)
    monkeypatch.setattr(_dispatch, "prepare_tickets_locked", lambda *a, **kw: (_ for _ in ()).throw(zh_err))
    tickets, rejection = _scheduler._prepare_batch_locked(ctx, {"run_id": "r1"}, candidates, None)
    assert tickets == [] and rejection is not None and rejection.leaf["path"] == "root/review-extra"

    # 4. Unbound batch errors and non-member leaf paths fail admission cleanly without inventing a leaf.
    for unbound in (
        workflow_definitions.PromptCapacityError("Autopilot leaf root/review exceeded limit"),
        _feedback.FlowMapBlockError("Autopilot leaf root/review blocked", reason="unverified-producer", leaf_path=None),
        _routing.LeafAdmissionRejectionError("root/outside-batch", "cannot verify upstream"),
        _control_flow.InsufficientHeadroom({"path": "root/outside-batch"}, 60, 10),
    ):
        monkeypatch.setattr(_dispatch, "prepare_tickets_locked", lambda *a, exc=unbound, **kw: (_ for _ in ()).throw(exc))
        with pytest.raises(type(unbound)) as raised:
            _scheduler._prepare_batch_locked(ctx, {"run_id": "r1"}, candidates, None)
        assert raised.value is unbound

    # 5. Frozen FlowMap binding check attaches consumer leaf_path.
    with pytest.raises(_feedback.FlowMapBlockError) as frozen_exc:
        _feedback._verify_frozen_flow_map_bindings(
            {"instances": [{"path": "root/review", "kind": "agent"}]},
            [{"path": "root/review", "required_flow_map": "plan", "flow_map_producer": "root/upstream"}],
        )
    assert frozen_exc.value.leaf_path == "root/review"

    # 6. Staging boundary binds consumer leaf_path on unbound PromptCapacityError and cleans up staged dirs.
    run_dir = tmp_path / "stage-run"
    run_dir.mkdir()
    stage_ctx = _types.ExecContext(State(tmp_path / "stage-home"), run_dir)
    stage_run = {
        "run_id": "stage-1",
        "round": 1,
        "input_seq": 3,
        "manifest_digest": "0" * 64,
        "execution_elapsed_seconds": 0.0,
        "config": {"budget": {"max_prompt_bytes": 1024, "wall_seconds": 600}, "mode": "text-only"},
        "admission": {"routes": []},
        "initial_context": {},
        "node_states": {"root/review": {}, "root/review-extra": {}},
    }
    monkeypatch.setattr(
        workflow_definitions,
        "stage_manifest_input",
        lambda *a, **kw: (_ for _ in ()).throw(
            workflow_definitions.PromptCapacityError("raw overflow", measured_bytes=2048, limit_bytes=1024)
        ),
    )
    with pytest.raises(_routing.LeafPromptCapacityError) as stage_exc:
        _staging._stage_prepared_inputs(
            stage_ctx,
            stage_run,
            [(candidates[1], _routing.LeafTask(b"task", None), None, "a" * 32, None)],
            {"composition": {"instances": []}},
            None,
        )
    assert stage_exc.value.leaf_path == "root/review-extra"
    assert stage_exc.value.measured_bytes == 2048 and stage_exc.value.limit_bytes == 1024
    assert stage_run["input_seq"] == 3
    inputs_dir = run_dir / "inputs"
    assert not inputs_dir.exists() or list(inputs_dir.iterdir()) == []


def test_concurrent_backfill_attributes_bound_rejection_to_exact_consumer_leaf(tmp_path, monkeypatch):
    import threading

    from ergora.autopilot.attempts import _routing
    from ergora.autopilot.prompts import _tasks

    state, _ = _make_project(tmp_path)
    reviewer = workflow_ref(agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer"), "agent")
    doc = workflow_definition(
        "prefix-backfill",
        [
            workflow_leaf("seed", reviewer),
            {**workflow_leaf("review", reviewer), "depends_on": ["seed"]},
            {**workflow_leaf("review-extra", reviewer), "depends_on": ["seed"]},
            workflow_leaf("hold", reviewer),
        ],
    )
    doc["limits"]["concurrency"] = 3
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow", doc))

    hold_entered = threading.Event()
    release_hold = threading.Event()
    real_fit = _tasks._fit_leaf_task

    def fail_second_prefix_leaf(run, composition, leaf, context, *, run_dir=None):
        if leaf["path"] == "root/review-extra":
            release_hold.set()
            raise _routing.LeafPromptCapacityError(
                "root/review-extra",
                "超限：来自上游 root/seed 的输入过大",
                measured_bytes=9999,
                limit_bytes=1024,
            )
        return real_fit(run, composition, leaf, context, run_dir=run_dir)

    def runner(request):
        if request["leaf"]["path"] == "root/hold":
            hold_entered.set()
            release_hold.wait(timeout=5.0)
        elif request["leaf"]["path"] == "root/seed":
            hold_entered.wait(timeout=5.0)
        return {"status": "succeeded", "summary": "ok", "artifacts": {"response": "ok", "decision": "approve"}}

    monkeypatch.setattr(_tasks, "_fit_leaf_task", fail_second_prefix_leaf)
    result = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": doc["id"],
            "goal": "Backfill attribution test",
            "mode": "text-only",
            "budget": {"max_concurrency": 3, "max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert result["status"] == "failed"
    assert result["node_states"]["root/seed"]["status"] == "completed"
    assert result["node_states"]["root/hold"]["status"] == "completed"
    assert result["node_states"]["root/review"]["status"] == "pending"
    assert result["node_states"]["root/review-extra"]["status"] == "failed"
    assert "超限" in (result["node_states"]["root/review-extra"]["summary"] or "")


def test_recovery_hints_cover_all_high_signal_boundaries_and_parse_read_only_cli(tmp_path, monkeypatch, capsys):
    import re
    import shlex
    from types import SimpleNamespace

    from ergora.agents.sessions import continuations, session_dispatch
    from ergora.autopilot.coordination import _scheduler
    from ergora.autopilot.policy import _types
    from ergora.autopilot.state import _measurements, external_ops
    from ergora.autopilot.workspace.execution import rollback as ws_rollback
    from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
    from ergora.improvement import rsi_custody
    from ergora.interfaces import cli
    from ergora.runtime import landlock

    collected_messages: list[str] = []

    # 1. Landlock ABI mismatch (both enforcement AND preflight probe paths).
    probe = SimpleNamespace(supported=True, abi_version=2, handled_access_fs=0)
    policy = SimpleNamespace(min_abi=4)
    with pytest.raises(RuntimeError, match="ergora doctor") as abi_exc:
        landlock._enforce_ruleset(policy, probe)  # type: ignore[arg-type]
    collected_messages.append(str(abi_exc.value))

    monkeypatch.setattr(landlock, "probe_landlock", lambda: probe)
    monkeypatch.setattr(landlock, "validate_acceptance_launcher_runtime", lambda roots: (True, None))
    ok, preflight_msg = ws_sandbox.probe_acceptance_host_sandbox(tmp_path, profile="strict_acceptance")
    assert not ok and preflight_msg is not None
    assert "requires Linux Landlock ABI >= 4" in preflight_msg and "ergora doctor" in preflight_msg
    collected_messages.append(preflight_msg)

    # 2. Scheduler unreconciled retry & changed HEAD (including real commit on probe path).
    state = State(tmp_path / "home")
    ctx = _types.ExecContext(state, tmp_path / "run")
    bad_retry_run = {
        "run_id": "run-abc123",
        "status": "failed",
        "reconciliation": {"node": "root/write"},
        "in_flight_leaves": [],
    }
    with pytest.raises(ValueError, match="ergora session next") as retry_exc:
        _scheduler._validate_retryable_run_fast_locked(ctx, bad_retry_run)
    assert "Do not reset HEAD or relaunch" in str(retry_exc.value)
    collected_messages.append(str(retry_exc.value))

    writer_leaf = {"path": "root/write", "short_path": "write"}
    head_run = {
        "run_id": "run-abc123",
        "round": 1,
        "working_incumbent_head": "1" * 40,
        "node_states": {"root/write": {}},
        "leaves": [writer_leaf],
    }
    monkeypatch.setattr(_scheduler, "trial_slots", lambda r: SimpleNamespace(writer="root/write"))
    _, head_rej = _scheduler._prepare_batch_locked(
        ctx, head_run, [writer_leaf], None, workspace_snapshot=({}, "2" * 40),
    )
    assert head_rej is not None
    assert "1" * 40 in head_rej.error and "ergora session next" in head_rej.error and "Do not reset HEAD or relaunch" in head_rej.error
    collected_messages.append(head_rej.error)

    monkeypatch.setattr(_scheduler, "trial_slots", lambda r: None)
    monkeypatch.setattr(_scheduler._external_wait, "expected_paused_head", lambda r, p: "1" * 40)
    _, paused_rej = _scheduler._prepare_batch_locked(
        ctx, head_run, [writer_leaf], None, workspace_snapshot=({}, "2" * 40),
    )
    assert paused_rej is not None
    assert "1" * 40 in paused_rej.error and "ergora session next" in paused_rej.error and "Do not reset HEAD or relaunch" in paused_rej.error
    collected_messages.append(paused_rej.error)

    # Real workspace commit mismatch on early rollback.verify_trial_workspace & _external_wait.verify_paused_workspace_head.
    repo = tmp_path / "ws-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    head1 = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    ws_ident = _scheduler.ws_identity.workspace_identity(repo)
    ws_branch = ws_rollback.workspace_branch(repo)
    (repo / "a.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "advance"], check=True)
    with pytest.raises(ValueError, match=head1) as trial_ws_exc:
        ws_rollback.verify_trial_workspace(repo, {"workspace_identity": ws_ident, "workspace_branch": ws_branch}, head1)
    assert "Workspace HEAD differs from the expected trial commit" in str(trial_ws_exc.value)
    with pytest.raises(_scheduler._external_wait.PausedHeadMismatchError, match=head1):
        _scheduler._external_wait.verify_paused_workspace_head(repo, ws_ident, head1, skip=False)

    # 3. Missing collector (exact PATH.py:SYMBOL format) & local vs remote measurement hints.
    with pytest.raises(ValueError, match=r"/ABS/PATH\.py:SYMBOL") as provider_exc:
        _measurements._provider(ctx, "xiyun", run_id="run-abc123")
    assert "inspection only" in str(provider_exc.value)
    collected_messages.append(str(provider_exc.value))

    ticket = SimpleNamespace(agent_run_id="b" * 32)
    with pytest.raises(ValueError, match="external job queue") as recover_remote_exc:
        _measurements.recover_inputs(
            ctx,
            {"run_id": "run-abc123", "pending_measurement": {"attempt_id": "a" * 32, "op_id": "op-key-1", "provider": "xiyun"}},
            ticket,  # type: ignore[arg-type]
            {},
            lambda: False,
        )
    assert "run stop" not in str(recover_remote_exc.value) and "inspection only" in str(recover_remote_exc.value)
    collected_messages.append(str(recover_remote_exc.value))

    with pytest.raises(ValueError, match="original local attempt") as recover_local_exc:
        _measurements.recover_inputs(
            ctx,
            {"run_id": "run-abc123", "pending_measurement": {"attempt_id": "a" * 32, "op_id": "op-local-1", "provider": "pinned_local_verifier"}},
            ticket,  # type: ignore[arg-type]
            {},
            lambda: False,
        )
    assert "external job queue" not in str(recover_local_exc.value) and "verifier cleanup records" in str(recover_local_exc.value)
    assert "Inspect run state with `ergora session next" in str(recover_local_exc.value)
    collected_messages.append(str(recover_local_exc.value))

    fake_remote_op = {
        "op_id": "op-key-1", "operation_key": "op-key-1", "run_id": "run-abc123",
        "attempt_id": "a" * 32, "provider": "xiyun", "state": external_ops.WAITING,
    }
    monkeypatch.setattr(external_ops, "_read", lambda db, oid: fake_remote_op)
    with pytest.raises(ValueError, match="inspection only") as ext_reconcile_exc:
        external_ops.reconcile_external_operation(state, "op-key-1", object())
    assert "run stop" not in str(ext_reconcile_exc.value)
    collected_messages.append(str(ext_reconcile_exc.value))

    fake_local_op = {**fake_remote_op, "provider": "pinned_local_verifier"}
    monkeypatch.setattr(external_ops, "_read", lambda db, oid: fake_local_op)
    with pytest.raises(ValueError, match="original local attempt") as ext_resolve_exc:
        external_ops.resolve_external_operation(state, "op-key-1", action="abandon")
    assert "external job queue" not in str(ext_resolve_exc.value)
    assert "Inspect run state with `ergora session next" in str(ext_resolve_exc.value)
    collected_messages.append(str(ext_resolve_exc.value))

    # 4. RSI custody: strictly parseable read-only commands; no bare `exp reconcile`, no `exp receipt` when unsealed.
    oid = "rsi:v1:" + "0" * 64
    ro_state = State(state.root, read_only=True)
    with pytest.raises(ValueError, match="ergora exp decisions") as ro_exc:
        rsi_custody.reconcile_optimization(ro_state, optimization_id=oid, expected_revision=1, resolution="abort")
    assert "`ergora exp reconcile" not in str(ro_exc.value)
    collected_messages.append(str(ro_exc.value))

    with pytest.raises(ValueError, match="ergora exp decisions") as unk_exc:
        rsi_custody.verification_receipt(state, optimization_id=oid, expected_revision=1)
    collected_messages.append(str(unk_exc.value))

    # Seed an unsealed optimization and a sealed optimization to verify stale-revision & missing-receipt hints.
    unsealed_oid = "rsi:v1:" + "1" * 64
    sealed_oid = "rsi:v1:" + "2" * 64
    with state.transaction() as db:
        db.execute("INSERT INTO optimizations VALUES (?,?,?)", (unsealed_oid, "demo", json.dumps({"id": unsealed_oid, "revision": 3})))
        db.execute(
            "INSERT INTO optimizations VALUES (?,?,?)",
            (sealed_oid, "demo", json.dumps({"id": sealed_oid, "revision": 5, "verification_blob": "a" * 64})),
        )
    with pytest.raises(ValueError, match="No sealed verification receipt") as no_seal_exc:
        rsi_custody.verification_receipt(state, optimization_id=unsealed_oid, expected_revision=3)
    assert "exp receipt" not in str(no_seal_exc.value) and "exp reconcile" not in str(no_seal_exc.value)
    collected_messages.append(str(no_seal_exc.value))

    with pytest.raises(ValueError, match="Stale optimization revision") as stale_unsealed_exc:
        rsi_custody.verification_receipt(state, optimization_id=unsealed_oid, expected_revision=1)
    assert "exp receipt" not in str(stale_unsealed_exc.value) and "exp reconcile" not in str(stale_unsealed_exc.value)
    collected_messages.append(str(stale_unsealed_exc.value))

    with pytest.raises(ValueError, match="Stale optimization revision") as stale_sealed_exc:
        rsi_custody.verification_receipt(state, optimization_id=sealed_oid, expected_revision=1)
    assert f"ergora exp receipt --id {sealed_oid} --expected-revision 5" in str(stale_sealed_exc.value)
    assert "exp reconcile" not in str(stale_sealed_exc.value)
    collected_messages.append(str(stale_sealed_exc.value))

    # 5. Session dispatch & continuation hints: saved/cross-checked original parent & shell-safe placeholders.
    def fake_find_run(st, proj, ident):
        if ident == "orig-parent":
            return {"id": "orig-parent", "session": {"id": "sess-1"}}
        return {
            "submitted": {"parent_run": "orig-parent", "intent_id": "turn-1", "different": True},
            "session": {"id": "sess-1", "parent_run": "orig-parent"},
        }

    monkeypatch.setattr(session_dispatch.agent_sources, "find_run", fake_find_run)
    with pytest.raises(ValueError, match="ergora workflow plumbing agent sessions") as birth_exc:
        session_dispatch._start_session(
            state, "demo", "implementer", "hello", 60, None, False, None, "intent-1", 1, None,
        )
    collected_messages.append(str(birth_exc.value))

    with pytest.raises(ValueError, match="--parent orig-parent") as cont_exc:
        session_dispatch.continue_session(
            state, "demo", "sess-1", "wrong-new-parent", "next", expected_revision=1, intent_id="turn-1",
        )
    assert "wrong-new-parent" not in str(cont_exc.value)
    collected_messages.append(str(cont_exc.value))

    # Mismatched session.parent_run vs submitted.parent_run falls back to `agent session PROJECT SESSION`.
    def mismatched_find_run(st, proj, ident):
        if ident == "orig-parent":
            return {"id": "orig-parent", "session": {"id": "sess-1"}}
        return {
            "submitted": {"parent_run": "orig-parent", "intent_id": "turn-1", "different": True},
            "session": {"id": "sess-1", "parent_run": "other-parent"},
        }

    monkeypatch.setattr(session_dispatch.agent_sources, "find_run", mismatched_find_run)
    with pytest.raises(ValueError, match="ergora workflow plumbing agent session demo sess-1") as mismatch_exc:
        session_dispatch.continue_session(
            state, "demo", "sess-1", "wrong-new-parent", "next", expected_revision=1, intent_id="turn-1",
        )
    assert "continuation-receipt" not in str(mismatch_exc.value)
    collected_messages.append(str(mismatch_exc.value))

    monkeypatch.setattr(continuations.session_records, "_session_turns", lambda *a, **kw: [{"id": "latest-turn", "context_digest": "0" * 64}])
    monkeypatch.setattr(continuations.session_records, "_read_session_context", lambda *a, **kw: {})
    monkeypatch.setattr(continuations.session_records, "_validate_session_authority", lambda *a, **kw: None)
    with pytest.raises(ValueError, match="ergora workflow plumbing agent session") as parent_exc:
        continuations._continuation_parent(state, "demo", "sess-1", "parent-1", "0" * 32, intent_id="turn-1")
    assert "<intent>" not in str(parent_exc.value)
    collected_messages.append(str(parent_exc.value))

    # Parse every backticked `ergora ...` command emitted in the hints through the real CLI parser (no placeholder rewrites needed!).
    parser = cli.parser()
    parsed_commands: list[list[str]] = []
    for msg in collected_messages:
        assert "<intent>" not in msg and "<id>" not in msg and "<rev>" not in msg and "<run_id>" not in msg
        for cmd in re.findall(r"`(ergora [^`]+)`", msg):
            tokens = shlex.split(cmd)[1:]
            args = parser.parse_args(tokens)
            assert args.command in {"doctor", "session", "exp", "agent", "issue", "workflow", "project"}
            parsed_commands.append(tokens)
    assert len(parsed_commands) >= 12

    # Concrete read-only verification against a MISSING disposable home: zero files (.schema.lock / ergora.sqlite3) created!
    from ergora.storage import urls as storage_urls

    monkeypatch.setattr(storage_urls, "open_http", lambda *a, **kw: pytest.fail("read-only hint command attempted HTTP"))
    monkeypatch.setattr(storage_urls, "direct_https", lambda *a, **kw: pytest.fail("read-only hint command attempted HTTPS"))
    missing_home = tmp_path / "missing-home"
    assert cli.main(["--home", str(missing_home), "doctor", "--json"]) == 0
    doctor_doc = json.loads(capsys.readouterr().out)
    assert "execution_capabilities" in doctor_doc and "blackbox_landlock" in doctor_doc["execution_capabilities"]
    assert doctor_doc["projects_count"] == 0 and not missing_home.exists()
    for argv in (
        ["--home", str(missing_home), "project", "issue", "writeback-status", "demo", "0" * 64],
        ["--home", str(missing_home), "workflow", "plumbing", "agent", "sessions", "demo", "--intent", "intent-1"],
        ["--home", str(missing_home), "workflow", "plumbing", "agent", "session", "demo", "sess-1"],
        ["--home", str(missing_home), "workflow", "plumbing", "agent", "continuation-receipt", "demo", "sess-1", "--parent", "orig-parent", "--intent", "turn-1"],
    ):
        assert cli.main(argv) != 0
        capsys.readouterr()
        assert not missing_home.exists(), f"Read-only lookup {argv} created {missing_home}"

    # Read-only suggested CLI commands on an existing home leave the database file byte-identical.
    db_file = state.root / "ergora.sqlite3"
    before_bytes = db_file.read_bytes()
    assert cli.main(["--home", str(state.root), "exp", "decisions", "--json"]) == 0
    decisions = json.loads(capsys.readouterr().out)["decisions"]
    assert len(decisions) == 2
    assert db_file.read_bytes() == before_bytes


def test_b6_decouplings_boundaries_and_pause_order(tmp_path, monkeypatch):
    from ergora.autopilot.coordination import _scheduler, distillation
    from ergora.autopilot.policy import _types
    from ergora.autopilot.settlement import _settlement
    from ergora.definitions import skills
    from ergora.review import ledger, tiering

    assert not hasattr(skills, "skill_hints")
    assert not hasattr(ledger, "parse_adjudication_cli_args")
    assert not hasattr(engine, "distill_terminal_lessons")
    assert hasattr(distillation, "distill_terminal_lessons")

    # continue_after_failure is refused immediately after preview, before staging/council.
    state, _ = _make_project(tmp_path)
    reviewer = workflow_ref(agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer"), "agent")
    doc = workflow_definition("early-refusal", [workflow_leaf("first", reviewer)])
    doc["completion"] = {"continue_after_failure": ["first"], "optional_outputs": []}
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow", doc))
    monkeypatch.setattr(engine, "_freeze_start_context", lambda *a, **kw: pytest.fail("must refuse before staging"))
    with pytest.raises(ValueError, match="continue_after_failure"):
        engine.start_run(state, raw_config={"project": "demo-proj", "workflow": doc["id"], "goal": "Review"},
                         options=engine.StartOptions(auto_advance=False))

    # _settlement.should_pause_after_leaf preserves writer -> verified triage -> diagnostic short-circuit order.
    ctx = _types.ExecContext(state, tmp_path / "run")
    diag_calls: list[str] = []
    monkeypatch.setattr(_settlement, "diagnostic_pending", lambda c, r, p: (diag_calls.append(p), True)[1])
    monkeypatch.setattr(_settlement._completion, "triage_ready", lambda r: True)

    writer_run = {"admission": {"trial_roles": {"writer": "root/write"}}}
    assert _settlement.should_pause_after_leaf(ctx, writer_run, "root/write") is True
    assert diag_calls == []

    triage_run = {"admission": {}}
    assert _settlement.should_pause_after_leaf(ctx, triage_run, tiering.TRIAGE_LEAF) is True
    assert diag_calls == []

    assert _settlement.should_pause_after_leaf(ctx, triage_run, "root/diag") is True
    assert diag_calls == ["root/diag"]

    # _scheduler._commit_effects delegates pause policy without importing tiering.
    assert not hasattr(_scheduler, "tiering")


def test_tool_consumer_translates_upstream_receipt_failure_instead_of_stalling_run(tmp_path, monkeypatch):
    from fixtures import autopilot_support

    from ergora.autopilot.attempts import _agent_receipts, _routing, tool_nodes
    from ergora.runtime.process import processes

    state = State(tmp_path / "home")
    reviewer = workflow_ref(agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer"), "agent")
    stage = tmp_path / "stage"
    stage.mkdir()
    doc = autopilot_support.install_job_workflow((state, reviewer, stage), "local", agents=True)
    # Pause after root/plan so we can tamper its saved native result before root/measure stages.

    def fake_codex(argv, _cwd, output, _timeout, stdin, *_args, **_kwargs):
        result = {"summary": "plan ok", "decision": "approve", "artifacts": {"response": "plan ok"}}
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir(parents=True, exist_ok=True)
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", fake_codex)
    launched_jobs: list[dict] = []
    monkeypatch.setattr(tool_nodes, "execute", lambda *a, **kw: (launched_jobs.append({"args": a}), None)[1])

    paused = engine.start_run(
        state,
        raw_config={
            "project": "demo",
            "workflow": doc["id"],
            "goal": "Mixed agent -> tool -> agent receipt verification",
            "mode": "text-only",
            "checkpoints": {"root/plan": {"mode": "human", "when": "after"}},
            "inputs": {"extra": {"request": {"command": [sys.executable, "-c", "print('ok')"], "timeout_seconds": 10}}},
        },
        options=engine.StartOptions(allowed_tools=("job.local",)),
    )
    assert paused["status"] == "awaiting_decision"
    plan_rid = paused["node_states"]["root/plan"]["last_run_id"]
    assert plan_rid

    # Approve the checkpoint without advancing, then tamper root/plan's saved result file on disk.
    approved = engine.decide_run(
        state,
        paused["run_id"],
        "approve",
        engine.DecisionOptions(expected_decision_id=paused["pending_decision"]["decision_id"], auto_advance=False),
    )
    assert approved["status"] == "running"
    result_file = state.root / "runs" / plan_rid / "result.json"
    result_file.chmod(0o600)
    with result_file.open("a", encoding="utf-8") as fh:
        fh.write("\n")

    advanced = engine.advance_run(state, paused["run_id"])
    assert advanced["status"] == "failed"
    assert advanced["node_states"]["root/plan"]["status"] == "completed"
    assert advanced["node_states"]["root/measure"]["status"] == "failed"
    assert "root/plan" in (advanced["node_states"]["root/measure"]["summary"] or "")
    assert launched_jobs == []

    # Previous-round benchmark successor verification failure also translates to a consumer-bound rejection.
    monkeypatch.setattr(tool_nodes, "selection", lambda r, leaf: {"capability": "job.local"})
    monkeypatch.setattr(tool_nodes.benchmark, "run_slots", lambda r: ({"path": "root/measure"}, {}, {}))
    monkeypatch.setattr(tool_nodes.benchmark, "read_round", lambda d, r, n: {"round": 1, "sources": {}, "next_candidate": "c"})
    monkeypatch.setattr(
        _agent_receipts,
        "verify_benchmark_successor",
        lambda *a, **kw: (_ for _ in ()).throw(_agent_receipts.ReceiptVerificationError("root/review", "tampered")),
    )
    with pytest.raises(_routing.LeafAdmissionRejectionError) as bench_exc:
        tool_nodes.request(
            state,
            {"run_id": "r1", "round": 2, "config": {"loop": {"benchmark": {}}}, "admission": {}},
            {"path": "root/measure", "capability": "job.local", "depends_on": []},
            "op-1",
        )
    assert bench_exc.value.leaf_path == "root/measure" and "root/review" in str(bench_exc.value)


def test_prebooking_cleanup_removes_unbooked_drop_and_staged_dirs_and_preserves_durable_reservations(tmp_path, monkeypatch):
    from ergora.autopilot.attempts import _routing
    from ergora.autopilot.policy import _types
    from ergora.autopilot.prompts import _staging, _tasks, _tickets
    from ergora.autopilot.workspace.execution import drops as ws_drops

    state, repo = _make_project(tmp_path)
    run_dir = tmp_path / "run-cleanup"
    run_dir.mkdir()
    ctx = _types.ExecContext(state, run_dir)
    writer_leaf = {
        "path": "root/write",
        "short_path": "write",
        "role": "implementer",
        "readonly_safe": False,
        "depends_on": [],
        "permissions": {"read": ["workspace"], "write": ["workspace"], "shell": False, "network": []},
    }
    from ergora.autopilot.workspace.git import identity as ws_identity
    run = {
        "run_id": "cleanup-run",
        "project": "demo-proj",
        "round": 1,
        "input_seq": 0,
        "manifest_digest": "0" * 64,
        "execution_elapsed_seconds": 0.0,
        "config": {
            "workspace_dir": str(repo),
            "mode": "text-only",
            "budget": {"max_prompt_bytes": 1024, "wall_seconds": 600},
        },
        "admission": {"routes": []},
        "initial_context": {"workspace_identity": ws_identity.workspace_identity(repo)},
        "leaves": [writer_leaf],
        "node_states": {"root/write": {}},
    }

    # 1. Prompt overflow after create_round_evidence_dir cleans up the workspace-evidence drop dir.
    monkeypatch.setattr(_staging._continuations, "prepare", lambda *a, **kw: None)
    monkeypatch.setattr(_staging._upstream, "format_upstream_evidence", lambda *a, **kw: ([], [], {}, [], []))
    monkeypatch.setattr(_staging._task_context, "freeze_actor_context", lambda *a, **kw: None)
    monkeypatch.setattr(
        _tasks,
        "_fit_leaf_task",
        lambda *a, **kw: (_ for _ in ()).throw(_routing.LeafPromptCapacityError("root/write", "too big")),
    )
    binding = _tickets.TicketBinding({}, {})
    with pytest.raises(_routing.LeafPromptCapacityError):
        _staging._compile_leaf_tasks(ctx, run, [writer_leaf], ({"instances": []}, {"root/write": binding}), None)
    ev_root = run_dir / "workspace-evidence"
    assert not ev_root.exists() or list(ev_root.iterdir()) == []

    # 2. Pre-booking cleanup removes unreserved staged + drop dirs, preserves durably reserved attempts,
    #    and leaves any renamed/replaced directory with a mismatched (st_dev, st_ino) completely untouched.
    staged_dir = run_dir / "inputs" / "s0001-r0001-write"
    staged_dir.mkdir(parents=True)
    staged_binding = _staging._pin_dir_identity(staged_dir)
    assert staged_binding is not None
    drop_dir, drop_meta = ws_drops.create_round_evidence_dir(run_dir, 1, "a" * 32, exclusive=True)
    staged_keep = run_dir / "inputs" / "s0002-r0001-keep"
    staged_keep.mkdir(parents=True)
    staged_keep_binding = _staging._pin_dir_identity(staged_keep)
    assert staged_keep_binding is not None
    drop_keep, drop_keep_meta = ws_drops.create_round_evidence_dir(run_dir, 1, "b" * 32, exclusive=True)
    run["input_seq"] = 2
    items = [
        (writer_leaf, staged_dir, _routing.LeafTask(b"", None), {}, "a" * 32, [], [], (drop_dir, drop_meta)),
        (writer_leaf, staged_keep, _routing.LeafTask(b"", None), {}, "b" * 32, [], [], (drop_keep, drop_keep_meta)),
    ]
    bindings_map = {"a" * 32: staged_binding, "b" * 32: staged_keep_binding}
    _staging._cleanup_unbooked_resources(
        run_dir, items, run, 0, staged_input_bindings=bindings_map, preserve_attempts={"b" * 32},
    )
    assert not staged_dir.exists() and not drop_dir.exists()
    assert staged_keep.exists() and drop_keep.exists()
    assert run["input_seq"] == 2
    _staging._cleanup_unbooked_resources(run_dir, [items[1]], run, 0, staged_input_bindings=bindings_map)
    assert not staged_keep.exists() and not drop_keep.exists() and run["input_seq"] == 0

    # 3. Replacing both staged input dir and drop dir with unrelated directories before booking rejection
    #    preserves BOTH replacement directories and their sentinel files via verified (st_dev, st_ino) cleanup.
    staged_orig = run_dir / "inputs" / "s0003-r0001-replaced"
    staged_orig.mkdir(parents=True)
    orig_staged_binding = _staging._pin_dir_identity(staged_orig)
    assert orig_staged_binding is not None
    drop_orig, drop_orig_meta = ws_drops.create_round_evidence_dir(run_dir, 1, "c" * 32, exclusive=True)
    moved_staged = run_dir / "moved-staged"
    moved_drop = run_dir / "moved-drop"
    staged_orig.rename(moved_staged)
    drop_orig.rename(moved_drop)
    staged_orig.mkdir()
    (staged_orig / "sentinel.txt").write_text("keep-staged", encoding="utf-8")
    drop_orig.mkdir()
    (drop_orig / "sentinel.txt").write_text("keep-drop", encoding="utf-8")
    replaced_items = [
        (writer_leaf, staged_orig, _routing.LeafTask(b"", None), {}, "c" * 32, [], [], (drop_orig, drop_orig_meta)),
    ]
    _staging._cleanup_unbooked_resources(
        run_dir, replaced_items, run, 0, staged_input_bindings={"c" * 32: orig_staged_binding},
    )
    assert (staged_orig / "sentinel.txt").read_text(encoding="utf-8") == "keep-staged"
    assert (drop_orig / "sentinel.txt").read_text(encoding="utf-8") == "keep-drop"

    # 4. Inode is captured BEFORE rename/publication in stage_manifest_input:
    #    (a) swapping immediately after rename_exclusive before stage_manifest_input returns preserves replacement;
    #    (b) parent fsync failure after rename_exclusive still cleans up the published unbooked input dir.
    monkeypatch.undo()
    reviewer = workflow_ref(agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer"), "agent")
    doc = workflow_definition("stage-race", [workflow_leaf("check", reviewer)])
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "wf-stage-race", doc))
    started = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": doc["id"], "goal": "Stage race", "mode": "text-only"},
        options=engine.StartOptions(auto_advance=False),
    )
    race_run_dir = state.root / "autopilot" / "runs" / started["run_id"]
    race_ctx = _types.ExecContext(state, race_run_dir)
    manifest = workflow_definitions.inspect_manifest(race_run_dir / "manifest", material=True, include_inventory=True)
    race_leaf = started["leaves"][0]
    race_bindings = _tickets.bind_tickets(started, race_run_dir, [race_leaf], manifest)
    race_tasks = _staging._compile_leaf_tasks(race_ctx, started, [race_leaf], (manifest["composition"], race_bindings), None)

    real_publish = workflow_definitions.publish_directory
    swapped_path: list[Path] = []

    def publish_then_swap(staged_src: Path, dest: Path) -> None:
        real_publish(staged_src, dest)
        if dest.parent.name == "inputs":
            moved = dest.with_name(dest.name + ".moved")
            dest.rename(moved)
            dest.mkdir()
            (dest / "sentinel.txt").write_text("replaced-before-return", encoding="utf-8")
            swapped_path.append(dest)

    monkeypatch.setattr(workflow_definitions, "publish_directory", publish_then_swap)
    staged_res = _staging._stage_prepared_inputs(race_ctx, started, race_tasks, manifest, None)
    assert staged_res is not None and len(swapped_path) == 1
    prep_items, _, _, prep_bindings = staged_res
    _staging._cleanup_unbooked_resources(race_run_dir, prep_items, started, 0, staged_input_bindings=prep_bindings)
    assert (swapped_path[0] / "sentinel.txt").read_text(encoding="utf-8") == "replaced-before-return"

    fsync_dest: list[Path] = []

    def publish_then_fail_fsync(staged_src: Path, dest: Path) -> None:
        real_publish(staged_src, dest)
        if dest.parent.name == "inputs":
            fsync_dest.append(dest)
            raise OSError("simulated parent fsync failure")

    monkeypatch.setattr(workflow_definitions, "publish_directory", publish_then_fail_fsync)
    with pytest.raises(OSError, match="simulated parent fsync failure"):
        _staging._stage_prepared_inputs(race_ctx, started, race_tasks, manifest, None)
    assert len(fsync_dest) == 1 and not fsync_dest[0].exists()


def test_wall_exhaustion_preserves_blocked_consumer_and_keeps_batch_timeout_unbound(tmp_path, monkeypatch):
    from ergora.autopilot.dispatch import _dispatch

    state, _ = _make_project(tmp_path)
    reviewer = workflow_ref(agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer"), "agent")
    doc = workflow_definition(
        "wall-batch",
        [workflow_leaf("a", reviewer), workflow_leaf("a-extra", reviewer), workflow_leaf("b", reviewer)],
    )
    doc["limits"]["concurrency"] = 3
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow", doc))

    # Case 1: Clock crosses wall limit right after staging root/a and root/a-extra, just before root/b.
    tick = [1000.0]
    real_stage = _dispatch.workflow_definitions.stage_manifest_input

    def stage_crossing_before_b(manifest, path, *args, **kwargs):
        out = real_stage(manifest, path, *args, **kwargs)
        if path == "root/a-extra":
            tick[0] = 1011.0
        return out

    monkeypatch.setattr(_dispatch.workflow_definitions, "stage_manifest_input", stage_crossing_before_b)
    res_b = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": doc["id"],
            "goal": "Wall timeout before root/b",
            "mode": "text-only",
            "budget": {"wall_seconds": 10, "max_concurrency": 3, "max_rounds": 1},
        },
        options=engine.StartOptions(
            leaf_runner=lambda req: {"status": "succeeded", "summary": "ok", "artifacts": {"response": "ok", "decision": "approve"}},
            clock=lambda: tick[0],
        ),
    )
    assert res_b["status"] == "awaiting_decision"
    assert res_b["pending_decision"]["kind"] == "budget_exhausted"
    assert res_b["pending_decision"]["node"] == "root/b"
    assert res_b["node_states"]["root/a"]["status"] == "pending"
    assert res_b["node_states"]["root/a-extra"]["status"] == "pending"
    assert res_b["node_states"]["root/b"]["timeout_reason"] == "wall_timeout"
    assert res_b["execution_elapsed_seconds"] == 11.0
    assert res_b["input_seq"] == 0

    # Case 2: Clock crosses wall limit AFTER staging all 3 leaves (unbound batch-wide timeout).
    tick2 = [2000.0]

    def stage_crossing_after_all(manifest, path, *args, **kwargs):
        out = real_stage(manifest, path, *args, **kwargs)
        if path == "root/b":
            tick2[0] = 2011.0
        return out

    monkeypatch.setattr(_dispatch.workflow_definitions, "stage_manifest_input", stage_crossing_after_all)
    res_batch = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": doc["id"],
            "goal": "Batch-wide wall timeout",
            "mode": "text-only",
            "auto_accept": True,
            "budget": {"wall_seconds": 10, "max_concurrency": 3, "max_rounds": 1},
        },
        options=engine.StartOptions(
            leaf_runner=lambda req: {"status": "succeeded", "summary": "ok", "artifacts": {"response": "ok", "decision": "approve"}},
            clock=lambda: tick2[0],
        ),
    )
    assert res_batch["status"] == "awaiting_decision"
    assert res_batch["pending_decision"]["kind"] == "budget_exhausted"
    assert res_batch["pending_decision"]["node"] is None
    assert res_batch["pending_decision"]["reason"] == "batch_wall_timeout"
    assert all(res_batch["node_states"][p]["status"] == "pending" for p in ("root/a", "root/a-extra", "root/b"))
    assert res_batch["execution_elapsed_seconds"] == 11.0
    assert res_batch["input_seq"] == 0

    # Zero-launch first-batch wall-timeout pause projects completeness='verified' with a verified incident.
    from ergora.autopilot.coordination import observer_input
    from ergora.operations import experience

    batch_proj = observer_input.read_incident_projection(state, res_batch["run_id"])
    assert batch_proj["completeness"] == "verified"
    assert len(batch_proj["outcome"]["batch_wall_timeouts"]) == 1
    shown_batch = experience.show_run(state, res_batch["run_id"])
    assert shown_batch["completeness"] == "verified"
    batch_inc, = [item for item in shown_batch["incidents"] if item["taxonomy"] == "budget_exhausted"]
    assert batch_inc["verified"] is True and batch_inc["node"] is None

    # Extending the batch-wide wall timeout cleanly resumes and completes all 3 leaves.
    monkeypatch.setattr(_dispatch.workflow_definitions, "stage_manifest_input", real_stage)
    resumed = engine.decide_run(
        state,
        res_batch["run_id"],
        "extend",
        engine.DecisionOptions(
            expected_decision_id=res_batch["pending_decision"]["decision_id"],
            wall_seconds=60,
            leaf_runner=lambda req: {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}},
            clock=lambda: tick2[0],
        ),
    )
    assert resumed["status"] == "completed"
    assert all(resumed["node_states"][p]["status"] == "completed" for p in ("root/a", "root/a-extra", "root/b"))

    # Case 3: Tampered batch_wall_timeout event fails corroboration even when an earlier leaf completed!
    from ergora.runtime.process import processes

    def fake_native_codex(argv, _cwd, output, _timeout, stdin, *_args, **_kwargs):
        result = {"summary": "seed ok", "decision": "approve", "artifacts": {"response": "seed ok"}}
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir(parents=True, exist_ok=True)
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", fake_native_codex)
    doc_pred = workflow_definition(
        "wall-pred",
        [
            workflow_leaf("seed", reviewer),
            {**workflow_leaf("left", reviewer), "depends_on": ["seed"]},
            {**workflow_leaf("right", reviewer), "depends_on": ["seed"]},
        ],
    )
    doc_pred["limits"]["concurrency"] = 2
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow-pred", doc_pred))
    tick3 = [3000.0]

    def stage_crossing_after_pred(manifest, path, *args, **kwargs):
        out = real_stage(manifest, path, *args, **kwargs)
        if path == "root/right":
            tick3[0] = 3011.0
        return out

    monkeypatch.setattr(_dispatch.workflow_definitions, "stage_manifest_input", stage_crossing_after_pred)
    res_pred = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": doc_pred["id"],
            "goal": "Completed predecessor then batch wall timeout",
            "mode": "text-only",
            "budget": {"wall_seconds": 10, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(clock=lambda: tick3[0]),
    )
    assert res_pred["status"] == "awaiting_decision"
    assert res_pred["node_states"]["root/seed"]["status"] == "completed"
    assert res_pred["pending_decision"]["reason"] == "batch_wall_timeout"
    pred_shown = experience.show_run(state, res_pred["run_id"])
    assert pred_shown["completeness"] == "verified"
    assert any(i["taxonomy"] == "budget_exhausted" and i["verified"] is True for i in pred_shown["incidents"])

    # Tamper decision_id="wrong" in autopilot_events -> batch pause must NOT stay verified!
    with state.transaction() as db:
        db.execute(
            """UPDATE autopilot_events
               SET document=json_set(document, '$.details.decision_id', 'wrong')
               WHERE run_id=? AND event='checkpoint_waiting'""",
            (res_pred["run_id"],),
        )
    tampered_id = experience.show_run(state, res_pred["run_id"])
    assert tampered_id["completeness"] == "verified"
    assert all(
        i["verified"] is False for i in tampered_id["incidents"] if i["taxonomy"] == "budget_exhausted"
    )

    # Restore decision_id and tamper remaining_wall_seconds=500 -> must NOT verify either!
    real_dec_id = res_pred["pending_decision"]["decision_id"]
    with state.transaction() as db:
        db.execute(
            """UPDATE autopilot_events
               SET document=json_set(document, '$.details.decision_id', ?, '$.details.remaining_wall_seconds', 500)
               WHERE run_id=? AND event='checkpoint_waiting'""",
            (real_dec_id, res_pred["run_id"]),
        )
    tampered_rem = experience.show_run(state, res_pred["run_id"])
    assert all(
        i["verified"] is False for i in tampered_rem["incidents"] if i["taxonomy"] == "budget_exhausted"
    )


def test_interrupted_unreserved_continuation_hint_uses_verified_original_parent_not_latest_turn(tmp_path, monkeypatch, capsys):
    import re
    import shlex

    from ergora.agents.sessions import continuations
    from ergora.evidence import agent_sources
    from ergora.interfaces import cli
    from ergora.storage import assets

    state, _ = _make_project(tmp_path)
    root_id = "1" * 32
    turn2_id = "2" * 32
    interrupted_intent = "interrupted-turn"
    interrupted_id = continuations.continuation_run_id(root_id, interrupted_intent)

    # Seed root turn + a subsequent completed turn2 (latest) in the same session.
    root_doc = {
        "id": root_id,
        "kind": "native-agent-run",
        "project": "demo-proj",
        "status": "succeeded",
        "execution_stopped": True,
        "context_digest": "0" * 64,
        "native_session": {"id": "native-uuid-1"},
        "session": {"id": root_id, "parent_run": None, "ordinal": 0},
    }
    turn2_doc = {
        "id": turn2_id,
        "kind": "native-agent-run",
        "project": "demo-proj",
        "status": "succeeded",
        "execution_stopped": True,
        "context_digest": "0" * 64,
        "native_session": {"id": "native-uuid-1"},
        "session": {"id": root_id, "parent_run": root_id, "ordinal": 1},
        "submitted": {"parent_run": root_id, "intent_id": "completed-turn"},
    }
    with state.transaction() as db:
        db.execute("INSERT INTO agent_runs VALUES (?,?,?)", (root_id, "demo-proj", json.dumps(root_doc)))
        db.execute("INSERT INTO agent_runs VALUES (?,?,?)", (turn2_id, "demo-proj", json.dumps(turn2_doc)))

    # Publish request.json for the interrupted continuation under parent=root_id WITHOUT saving a reservation.
    folder = agent_sources.turn_folder(state, interrupted_id)
    folder.mkdir(parents=True)
    request_doc = {
        "project": "demo-proj",
        "run_id": interrupted_id,
        "session": {"id": root_id, "parent_run": root_id, "ordinal": 1},
        "submitted": {"parent_run": root_id, "intent_id": interrupted_intent},
    }
    assets.write_atomic_bytes(folder / "request.json", json.dumps(request_doc).encode("utf-8"), mode=0o600)

    monkeypatch.setattr(continuations.session_records, "_session_turns", lambda *a, **kw: [root_doc, turn2_doc])
    monkeypatch.setattr(continuations.session_records, "_read_session_context", lambda *a, **kw: {})
    monkeypatch.setattr(continuations.session_records, "_validate_session_authority", lambda *a, **kw: None)

    with pytest.raises(ValueError) as exc_info:
        continuations._continuation_parent(
            state, "demo-proj", root_id, turn2_id, interrupted_id, intent_id=interrupted_intent,
        )
    msg = str(exc_info.value)
    assert f"--parent {root_id}" in msg and turn2_id not in msg
    cmds = [shlex.split(cmd)[1:] for cmd in re.findall(r"`(ergora [^`]+)`", msg)]
    receipt_cmd = next(tokens for tokens in cmds if "continuation-receipt" in tokens)
    assert cli.main(["--home", str(state.root), *receipt_cmd]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["dispatch"] == "incomplete" and receipt["parent_run_id"] == root_id

    # If both saved parents match an invalid parent not in the session chain, do NOT emit continuation-receipt.
    bad_parent_doc = {
        "project": "demo-proj",
        "run_id": interrupted_id,
        "session": {"id": root_id, "parent_run": "invalid parent", "ordinal": 1},
        "submitted": {"parent_run": "invalid parent", "intent_id": interrupted_intent},
    }
    assets.write_atomic_bytes(folder / "request.json", json.dumps(bad_parent_doc).encode("utf-8"), mode=0o600)
    with pytest.raises(ValueError) as bad_parent_exc:
        continuations._continuation_parent(
            state, "demo-proj", root_id, turn2_id, interrupted_id, intent_id=interrupted_intent,
        )
    bad_parent_msg = str(bad_parent_exc.value)
    assert "continuation-receipt" not in bad_parent_msg and "invalid parent" not in bad_parent_msg
    assert f"ergora workflow plumbing agent session demo-proj {root_id}" in bad_parent_msg

    # If request.json is corrupt or missing, do NOT guess turn2_id; offer only `agent session PROJECT SESSION`.
    (folder / "request.json").unlink()
    with pytest.raises(ValueError) as no_req_exc:
        continuations._continuation_parent(
            state, "demo-proj", root_id, turn2_id, interrupted_id, intent_id=interrupted_intent,
        )
    no_req_msg = str(no_req_exc.value)
    assert "continuation-receipt" not in no_req_msg and turn2_id not in no_req_msg
    assert f"ergora workflow plumbing agent session demo-proj {root_id}" in no_req_msg
