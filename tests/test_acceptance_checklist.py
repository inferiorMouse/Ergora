"""Host-frozen inputs.acceptance_checklist admission, projection, hard-gate, and Codex compatibility tests."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fixtures import workflow_support
from fixtures.autopilot_support import (
    install_benchmark,
    make_project,
    measure_request,
    measurement_check,
    measurement_contract,
    mutate_run,
    patch_supported_task_mcp_preflight,
    trial_review,
    workspace_reply,
)
from fixtures.git_support import commit_files, init_git_repo

from ergora.agents.backend_adapters import codex as codex_adapter
from ergora.agents.backend_adapters import registry as backend_registry
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.base import Invocation
from ergora.autopilot import handoff
from ergora.autopilot.coordination import engine
from ergora.autopilot.inputs import _provenance
from ergora.autopilot.policy import profiles
from ergora.autopilot.prompts import _task_context, _tasks
from ergora.autopilot.state import _projections, _store
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.definitions import agents, workflows
from ergora.review import findings
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State


def _dev_loop_repo(tmp_path: Path) -> tuple[State, Path]:
    state, repo = make_project(tmp_path)
    init_git_repo(repo, {"README.md": "# Demo\n", "app.py": "def run():\n    return 1\n", "model.py": "VALUE = 1\n"})
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "commit notes"],
        cwd=repo,
        check=True,
    )
    return state, repo


def _dev_loop_config(
    repo: Path,
    *,
    checklist: Any = None,
    auto_accept: bool = True,
    max_rounds: int = 2,
) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "project": "demo-proj",
        "workflow": "dev-loop",
        "workspace_dir": str(repo),
        "goal": "Deliver both required features cleanly",
        "auto_accept": auto_accept,
        "budget": {"max_rounds": max_rounds},
        "routing": {
            "backend": "antigravity-cli",
            "model": "gemini-4-neon-xhigh",
            "effort": "xhigh",
            "allow_provider_switch": True,
            "backend_reason": "Local checklist test fixture",
        },
    }
    if checklist is not None:
        cfg["inputs"] = {"acceptance_checklist": checklist}
    return cfg


def test_codex_task_mcp_allows_code_mode_exec_wait_and_rejects_other_tools(tmp_path):
    assert "features.code_mode" not in codex_adapter._CODEX_RESTRICTED_DEFAULTS
    assert "features.code_mode_host" not in codex_adapter._CODEX_RESTRICTED_DEFAULTS
    backend = backend_registry.for_binding({"tool": "codex", "model": "gpt-6.3-astra"})
    assert isinstance(backend, codex_adapter.CodexBackend)
    opts = backend._options("task-mcp")
    assert "features.shell_tool=false" in opts
    assert "features.code_mode_host=false" not in opts

    cwd = tmp_path / "cwd"
    protocol = tmp_path / "protocol"
    output = tmp_path / "output"
    cwd.mkdir()
    protocol.mkdir()
    output.mkdir()
    (protocol / "result.json").write_text(
        json.dumps({"decision": "approve", "summary": "ok", "artifacts": {"response": "ok"}}),
        encoding="utf-8",
    )
    # Build a real frozen Task MCP scope launcher so request.task_tools uses the real contract.
    scope_file = tmp_path / "scope.json"
    scope_doc = {
        "schema_version": 2,
        "kind": "task-mcp-scope",
        "run_id": "a" * 32,
        "input_digest": "b" * 64,
        "instance": "root/review",
        "inventory_root": str(tmp_path),
        "tools": ["list", "read"],
        "files": {},
    }
    scope_bytes = json.dumps(scope_doc, sort_keys=True).encode("utf-8")
    scope_file.write_bytes(scope_bytes)
    scope_sha = hashlib.sha256(scope_bytes).hexdigest()
    request = Invocation(
        role="reviewer",
        prompt="inspect",
        cwd=cwd,
        protocol=protocol,
        timeout=10,
        schema=None,
        mode="task-mcp",
        task_mcp={
            "command": sys.executable,
            "args": ["-I", "-B", "-m", "ergora.agents.mcp.server", str(scope_file), scope_sha, str(protocol / "native.jsonl")],
        },
    )

    # Code Mode wrapper tool_call ("exec" / "wait") around valid ergora_task mcp_tool_call is accepted.
    valid_events = [
        {"type": "item.started", "item": {"id": "item_0", "type": "tool_call", "tool": "exec"}},
        {"type": "item.completed", "item": {"id": "item_1", "type": "mcp_tool_call", "server": "ergora_task", "tool": "read", "error": None}},
        {"type": "item.completed", "item": {"id": "item_2", "type": "tool_call", "tool": "wait"}},
        {"type": "item.completed", "item": {"id": "item_0", "type": "tool_call", "tool": "exec"}},
    ]
    (output / "stdout.txt").write_text("\n".join(json.dumps(ev) for ev in valid_events) + "\n", encoding="utf-8")
    parsed = backend.read_result(output, request)
    assert parsed["decision"] == "approve"

    # Any other tool_call name fails closed.
    for bad_tool in ("shell", "sleep", "browser_use", None):
        bad_events = [{"type": "item.completed", "item": {"id": "item_0", "type": "tool_call", "tool": bad_tool}}]
        (output / "stdout.txt").write_text("\n".join(json.dumps(ev) for ev in bad_events) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="outside the Task MCP grant"):
            backend.read_result(output, request)

    # Shell/file_change items remain rejected in read-only task-mcp mode.
    for bad_kind in ("command_execution", "file_change"):
        bad_events = [{"type": "item.completed", "item": {"id": "item_0", "type": bad_kind}}]
        (output / "stdout.txt").write_text("\n".join(json.dumps(ev) for ev in bad_events) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="outside the Task MCP grant"):
            backend.read_result(output, request)


def test_normalize_acceptance_checklist_accepts_strings_dicts_and_mixed():
    normalized = profiles.normalize_acceptance_checklist([
        "Add input validation",
        {"id": "req-2", "requirement": "Verify error path", "verification": "pytest tests/test_errors.py"},
        {"id": "req_3:api.v1", "requirement": "Document new contract"},
    ])
    assert normalized == [
        {"id": "item-1", "requirement": "Add input validation"},
        {"id": "req-2", "requirement": "Verify error path", "verification": "pytest tests/test_errors.py"},
        {"id": "req_3:api.v1", "requirement": "Document new contract"},
    ]


@pytest.mark.parametrize(
    ("raw", "pattern"),
    [
        ([], "non-empty list"),
        (None, "non-empty list"),
        ("single string", "non-empty list"),
        ({"id": "req-1", "requirement": "x"}, "non-empty list"),
        ([""], "non-empty string"),
        (["   "], "non-empty string"),
        ([123], "non-empty string or mapping"),
        ([{"id": "req-1", "requirement": ""}], "non-empty string"),
        ([{"id": "req-1", "requirement": "ok", "verification": "  "}], "non-empty string"),
        ([{"id": "req-1", "requirement": "ok", "extra": "nope"}], "Unknown key"),
        ([{"id": "bad id", "requirement": "ok"}], "must match"),
        ([{"id": "req-1", "requirement": "first"}, {"id": "req-1", "requirement": "second"}], "Duplicate"),
        (["first", {"id": "item-1", "requirement": "collides with auto id"}], "Duplicate"),
        (["req\x00nul"], "without NUL bytes"),
        ([f"req-{i}" for i in range(profiles.MAX_ACCEPTANCE_CHECKLIST_ITEMS + 1)], "at most"),
        (
            [{"id": f"r-{i}", "requirement": "x" * 1800} for i in range(40)],
            "exceeds the context budget",
        ),
    ],
)
def test_normalize_acceptance_checklist_rejects_invalid_payloads(raw, pattern):
    with pytest.raises(ValueError, match=pattern):
        profiles.normalize_acceptance_checklist(raw)


def test_diagnose_acceptance_checklist_enforces_all_failure_modes():
    checklist = [
        {"id": "req-1", "requirement": "Feature A"},
        {"id": "req-2", "requirement": "Feature B"},
    ]
    assert findings.diagnose_acceptance_checklist(checklist, "plain rejection", "request-changes") is None
    assert findings.diagnose_acceptance_checklist(None, "plain approval", "approve") is None

    diag = findings.diagnose_acceptance_checklist(checklist, "Looks good to me!", "approve")
    assert diag is not None
    assert diag["kind"] == findings.CHECKLIST_GAP_KIND
    assert diag["reason"] == "missing_json_response"
    assert diag["missing_ids"] == ["req-1", "req-2"]

    diag = findings.diagnose_acceptance_checklist(checklist, json.dumps({"summary": "ok"}), "approve")
    assert diag is not None and diag["reason"] == "missing_checklist_results"

    diag = findings.diagnose_acceptance_checklist(
        checklist,
        json.dumps({"checklist_results": [{"id": "req-1", "status": "passed", "evidence": "app.py:1"}]}),
        "approve",
    )
    assert diag is not None and diag["missing_ids"] == ["req-2"]

    diag = findings.diagnose_acceptance_checklist(
        checklist,
        json.dumps({
            "checklist_results": [
                {"id": "req-1", "status": "passed", "evidence": "app.py:1"},
                {"id": "req-2", "status": "passed", "evidence": "app.py:2"},
                {"id": "req-extra", "status": "passed", "evidence": "app.py:3"},
            ]
        }),
        "approve",
    )
    assert diag is not None and diag["unknown_ids"] == ["req-extra"]

    diag = findings.diagnose_acceptance_checklist(
        checklist,
        json.dumps({
            "checklist_results": [
                {"id": "req-1", "status": "passed", "evidence": "app.py:1"},
                {"id": "req-1", "status": "passed", "evidence": "app.py:1"},
                {"id": "req-2", "status": "passed", "evidence": "app.py:2"},
            ]
        }),
        "approve",
    )
    assert diag is not None and diag["duplicate_ids"] == ["req-1"]

    for bad_status in ("failed", "unverified"):
        diag = findings.diagnose_acceptance_checklist(
            checklist,
            json.dumps({
                "checklist_results": [
                    {"id": "req-1", "status": "passed", "evidence": "app.py:1"},
                    {"id": "req-2", "status": bad_status, "evidence": "not tested"},
                ]
            }),
            "approve",
        )
        assert diag is not None and diag["unpassed_ids"] == ["req-2"]

    diag = findings.diagnose_acceptance_checklist(
        checklist,
        json.dumps({
            "checklist_results": [
                {"id": "req-1", "status": "passed", "evidence": "app.py:1"},
                {"id": "req-2", "status": "passed", "evidence": "   "},
            ]
        }),
        "approve",
    )
    assert diag is not None and diag["missing_evidence_ids"] == ["req-2"]

    diag = findings.diagnose_acceptance_checklist(
        checklist,
        json.dumps({
            "checklist_results": [
                {"id": "req-1", "status": "ok", "evidence": "app.py:1"},
                {"id": "req-2", "status": "passed", "evidence": "app.py:2", "extra": True},
            ]
        }),
        "approve",
    )
    assert diag is not None and diag["malformed_indices"] == [0, 1]

    ok = findings.diagnose_acceptance_checklist(
        checklist,
        json.dumps({
            "summary": "All items verified",
            "checklist_results": [
                {"id": "req-1", "status": "passed", "evidence": "app.py:1; pytest passed"},
                {"id": "req-2", "status": "passed", "evidence": "app.py:2; pytest passed"},
            ],
        }),
        "approve",
    )
    assert ok is None


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
@pytest.mark.parametrize(
    ("pathological_payload", "expected_reason"),
    [
        (json.dumps({"checklist_results": [None] * 50_001}), "too_many_checklist_results"),
        (
            json.dumps({
                "checklist_results": [
                    {"id": "U" * 750_000, "status": "passed", "evidence": "huge id"},
                ]
            }),
            "checklist_verification_failed",
        ),
    ],
)
def test_pathological_checklist_results_stay_bounded_and_survive_cold_reload(
    tmp_path, monkeypatch, pathological_payload, expected_reason,
):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
    checklist = [{"id": "req-1", "requirement": "Keep diagnostics bounded"}]

    def runner(call: dict[str, Any]) -> dict[str, Any]:
        if call["leaf"]["path"] == "root/develop":
            commit_files(repo, "feat: update app", {"app.py": "def run():\n    return 2\n"})
            return {"status": "succeeded", "summary": "Committed", "result": {"summary": "done"}}
        return {
            "status": "succeeded",
            "summary": "Pathological checklist",
            "result": {
                "decision": "approve",
                "summary": "Pathological checklist",
                "artifacts": {"response": pathological_payload},
            },
        }

    run = engine.start_run(
        state,
        raw_config=_dev_loop_config(repo, checklist=checklist, auto_accept=True, max_rounds=1),
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "awaiting_acceptance"
    diag = run["acceptance_report"]["review_verdicts"][0]["review_contract_diagnostic"]
    assert diag["kind"] == findings.CHECKLIST_GAP_KIND
    assert diag["reason"] == expected_reason
    assert len(json.dumps(diag)) < 1024
    if "unknown_ids" in diag:
        assert len(diag["unknown_ids"][0]) == 64 and diag["unknown_ids"][0].endswith("...")
    # Must persist cleanly within durable-state limits and reload without error.
    _, reloaded = _store.load_run_state(state, run["run_id"])
    assert reloaded["status"] == "awaiting_acceptance"
    assert reloaded["acceptance_report"]["review_verdicts"][0]["review_contract_diagnostic"] == diag


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_admission_freezes_checklist_in_immutable_bindings_and_detects_coordinated_tampering(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
    checklist = [
        {"id": "req-1", "requirement": "Add feature one", "verification": "pytest -k one"},
        "Add feature two",
    ]
    run = engine.start_run(
        state,
        raw_config=_dev_loop_config(repo, checklist=checklist),
        options=engine.StartOptions(auto_advance=False),
    )
    expected = [
        {"id": "req-1", "requirement": "Add feature one", "verification": "pytest -k one"},
        {"id": "item-2", "requirement": "Add feature two"},
    ]
    assert run["initial_context"]["acceptance_checklist"] == expected
    assert run["admission"]["acceptance_checklist_sha256"] == canonical_sha256(expected)
    assert engine.inspect_run(state, run["run_id"])["admission"]["acceptance_checklist_sha256"] == canonical_sha256(expected)

    # 1. Tampering initial_context.acceptance_checklist fails closed on cold resume.
    mutate_run(
        state,
        run["run_id"],
        lambda doc: doc["initial_context"]["acceptance_checklist"][0].update(requirement="Weakened requirement"),
    )
    with pytest.raises(ValueError, match="Acceptance checklist differs from admission"):
        _store.load_run_state(state, run["run_id"])

    # 2. Coordinated replacement of ALL THREE mutable run fields still fails closed against immutable admission bindings.
    weakened = [{"id": "req-1", "requirement": "Trivial requirement"}]
    weakened_sha = canonical_sha256(weakened)
    mutate_run(
        state,
        run["run_id"],
        lambda doc: (
            doc["config"]["inputs"].update(acceptance_checklist=weakened),
            doc["initial_context"].update(acceptance_checklist=weakened),
            doc["admission"].update(acceptance_checklist_sha256=weakened_sha),
        ),
    )
    with pytest.raises(ValueError, match="Acceptance checklist differs from admission"):
        _store.load_run_state(state, run["run_id"])
    with pytest.raises(ValueError, match="Acceptance checklist differs from"):
        _provenance.read_admitted_leaf_bindings(
            _store.run_dir(state, run["run_id"]),
            mutate_run(state, run["run_id"], lambda _: None),
        )

    # 3. Coordinated deletion of ALL THREE mutable run fields also fails closed against immutable admission bindings.
    mutate_run(
        state,
        run["run_id"],
        lambda doc: (
            doc["config"]["inputs"].pop("acceptance_checklist", None),
            doc["initial_context"].pop("acceptance_checklist", None),
            doc["admission"].pop("acceptance_checklist_sha256", None),
        ),
    )
    with pytest.raises(ValueError, match="Acceptance checklist differs from admission"):
        engine.inspect_run(state, run["run_id"])

    # 4. Malformed admission_bindings in SQLite fails closed on cold load instead of silently skipping.
    with state.connect() as conn:
        conn.execute(
            "UPDATE autopilot_runs SET admission_bindings=? WHERE run_id=?",
            ("[]", run["run_id"]),
        )
        conn.commit()
    with pytest.raises(ValueError, match="Corrupted Autopilot admission_bindings"):
        _store.load_run_state(state, run["run_id"])


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_checklist_projects_to_non_blind_leaves_and_exempts_blind_reviewers_without_deadlock(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
    marker_req = "CHECKLIST_ITEM_MARKER_999"
    checklist = [{"id": "req-1", "requirement": marker_req, "verification": "pytest -k req1"}]

    # 1. dev-loop: both Writer (root/develop) and Reviewer (root/review) receive read-only checklist.
    dev_run = engine.start_run(
        state,
        raw_config=_dev_loop_config(repo, checklist=checklist),
        options=engine.StartOptions(auto_advance=False),
    )
    develop_leaf = next(leaf for leaf in dev_run["leaves"] if leaf["path"] == "root/develop")
    review_leaf = next(leaf for leaf in dev_run["leaves"] if leaf["path"] == "root/review")
    dev_task = _tasks.build_leaf_task(dev_run, develop_leaf).content.decode("utf-8")
    rev_task = _tasks.build_leaf_task(dev_run, review_leaf).content.decode("utf-8")
    assert _projections.ACCEPTANCE_CHECKLIST_HEADING in dev_task
    assert marker_req in dev_task
    assert "cannot be edited by the writer" in dev_task
    assert _projections.ACCEPTANCE_CHECKLIST_HEADING in rev_task
    assert marker_req in rev_task
    assert '"checklist_results"' in rev_task

    # 2. Strict blind_problem_brief (training-optimization-fork root/propose) MUST NOT see checklist.
    fork_cfg = {
        "project": "demo-proj",
        "workflow": "training-optimization-fork",
        "workspace_dir": str(repo),
        "goal": "Optimize step latency",
        "inputs": {
            "problem_brief": {"hard_constraints": ["preserve parity"], "measured_target": "step time"},
            "acceptance_checklist": checklist,
        },
    }
    fork_run = engine.start_run(state, raw_config=fork_cfg, options=engine.StartOptions(auto_advance=False))
    propose_leaf = next(leaf for leaf in fork_run["leaves"] if leaf["path"] == "root/propose")
    calibrate_leaf = next(leaf for leaf in fork_run["leaves"] if leaf["path"] == "root/calibrate")
    propose_task = _tasks.build_leaf_task(fork_run, propose_leaf).content.decode("utf-8")
    calibrate_task = _tasks.build_leaf_task(fork_run, calibrate_leaf).content.decode("utf-8")
    assert _projections.ACCEPTANCE_CHECKLIST_HEADING not in propose_task
    assert marker_req not in propose_task
    assert _projections.ACCEPTANCE_CHECKLIST_HEADING in calibrate_task

    # 3. Workflow where ALL required reviewers are blind MUST fail closed at admission.
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    reviewer_agent = workflows.preset_reference(workflows._PRESETS, "agent", "ergora-architecture-reviewer")
    workflows.install_preset(state, "engineering-review")
    blind_only_leaf = {
        "id": "blind-reader",
        "ref": reviewer_agent,
        "role": "reviewer",
        "depends_on": [],
        "inputs": {"task": {"input": "task"}},
        "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
    }
    wf_blind_only = workflow_support.definition("blind-only-checklist-wf", [blind_only_leaf])
    wf_blind_only["permissions"]["read"] = ["workspace", "definitions"]
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "blind-only-wf", wf_blind_only))
    with pytest.raises(ValueError, match="requires at least one non-blind required reviewer"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "blind-only-checklist-wf",
                "goal": "Inspect blindly",
                "inputs": {
                    "problem_brief": {"objective": "Analyze hotspot", "hard_constraints": ["stay read-only"]},
                    "repo_view": {"commit": head},
                    "acceptance_checklist": checklist,
                    "extra": {"leaf_projections": {"root/blind-reader": "fact_rich_narrative_blind"}},
                },
            },
            options=engine.StartOptions(auto_advance=False),
        )

    # 4. Mixed graph (blind fact_rich_narrative_blind reviewer + non-blind required reviewer):
    #    blind leaf never sees checklist and approves in plain prose without deadlock;
    #    non-blind required reviewer enforces checklist_results.
    non_blind_leaf = {
        "id": "checker",
        "ref": reviewer_agent,
        "role": "reviewer",
        "depends_on": [],
        "inputs": {"task": {"input": "task"}},
        "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
    }
    wf_mixed = workflow_support.definition("mixed-blind-checklist-wf", [blind_only_leaf, non_blind_leaf])
    wf_mixed["permissions"]["read"] = ["workspace", "definitions"]
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "mixed-blind-wf", wf_mixed))
    mixed_cfg = {
        "project": "demo-proj",
        "workflow": "mixed-blind-checklist-wf",
        "goal": "Mixed blind and non-blind review",
        "auto_accept": True,
        "routing": {
            "backend": "antigravity-cli",
            "model": "gemini-4-neon-xhigh",
            "effort": "xhigh",
            "allow_provider_switch": True,
            "backend_reason": "Local mixed blind test fixture",
        },
        "inputs": {
            "problem_brief": {"objective": "Analyze hotspot", "hard_constraints": ["stay read-only"]},
            "repo_view": {"commit": head},
            "acceptance_checklist": checklist,
            "extra": {"leaf_projections": {"root/blind-reader": "fact_rich_narrative_blind"}},
        },
    }
    mixed_preview = engine.start_run(state, raw_config=mixed_cfg, options=engine.StartOptions(auto_advance=False))
    blind_leaf = next(leaf for leaf in mixed_preview["leaves"] if leaf["path"] == "root/blind-reader")
    checker_leaf = next(leaf for leaf in mixed_preview["leaves"] if leaf["path"] == "root/checker")
    blind_task = _task_context.shared_task_prefix(mixed_preview, blind_leaf["path"], live_dispatch=True).decode("utf-8")
    checker_task = _task_context.shared_task_prefix(mixed_preview, checker_leaf["path"], live_dispatch=True).decode("utf-8")
    assert _projections.ACCEPTANCE_CHECKLIST_HEADING not in blind_task
    assert marker_req not in blind_task
    assert _projections.ACCEPTANCE_CHECKLIST_HEADING in checker_task
    assert _projections.leaf_acceptance_checklist(mixed_preview, blind_leaf) is None
    assert _projections.leaf_acceptance_checklist(mixed_preview, checker_leaf) == checklist

    def mixed_runner(call: dict[str, Any]) -> dict[str, Any]:
        if call["leaf"]["path"] == "root/blind-reader":
            return {
                "status": "succeeded",
                "summary": "Blind prose approval",
                "result": {"decision": "approve", "summary": "Blind ok", "artifacts": {"response": "Blind prose ok"}},
            }
        return {
            "status": "succeeded",
            "summary": "Non-blind checklist approval",
            "result": {
                "decision": "approve",
                "summary": "All checked",
                "artifacts": {
                    "response": json.dumps({
                        "checklist_results": [{"id": "req-1", "status": "passed", "evidence": "app.py:1"}],
                    })
                },
            },
        }

    mixed_done = engine.start_run(
        state,
        raw_config={**mixed_cfg, "inputs": {k: v for k, v in mixed_cfg["inputs"].items() if k != "repo_view"}
                    | {"extra": {"leaf_projections": {"root/blind-reader": "blind_problem_brief"}}}},
        options=engine.StartOptions(leaf_runner=mixed_runner),
    )
    assert mixed_done["status"] == "completed"
    assert mixed_done["acceptance_report"]["all_reviews_approved"] is True
    assert not any(row.get("review_contract_gap") for row in mixed_done["acceptance_report"]["review_verdicts"])


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_incompatible_closed_key_reviewer_contracts_rejected_at_admission(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
    checklist = [{"id": "req-1", "requirement": "Verify deliverable"}]

    # 1. Benchmark loop with inputs.acceptance_checklist -> fail-closed.
    bench_wf = install_benchmark(state, tmp_path / "bench")["id"]
    driver = tmp_path / "driver.py"
    driver.write_text("print('{}')\n", encoding="utf-8")
    digest_a, digest_b = "a" * 64, "b" * 64
    bench_cfg = {
        "project": "demo-proj",
        "workflow": bench_wf,
        "goal": "Benchmark",
        "inputs": {"acceptance_checklist": checklist},
        "loop": {
            "feedback_node": "root/review",
            "metric": "step_ms",
            "comparison": "at_most",
            "target": 100.0,
            "benchmark": {
                "capability": "job.local",
                "request": {"command": [sys.executable, str(driver)], "timeout_seconds": 30},
                "driver_sha256": hashlib.sha256(driver.read_bytes()).hexdigest(),
                "seed": digest_a,
                "candidates": [digest_a, digest_b],
                "baseline": "c" * 64,
                "workload": "d" * 64,
                "oracle": "e" * 64,
                "constraints": {"parity": "preserve numerical results"},
                "unit": "ms",
            },
        },
    }
    with pytest.raises(ValueError, match="incompatible with benchmark loop reviews"):
        engine.start_run(
            state,
            raw_config=bench_cfg,
            options=engine.StartOptions(auto_advance=False, allowed_tools=("job.local",)),
        )

    # 2. loop.feedback_node targeting a role == 'reviewer' leaf -> fail-closed.
    reviewer_agent = workflows.preset_reference(workflows._PRESETS, "agent", "ergora-architecture-reviewer")
    workflows.install_preset(state, "engineering-review")
    fb_leaf = {
        "id": "assess",
        "ref": reviewer_agent,
        "role": "reviewer",
        "depends_on": [],
        "inputs": {"task": {"input": "task"}},
        "permissions": {"read": ["definitions"], "write": [], "shell": False, "network": []},
    }
    fb_wf = workflow_support.definition("fb-reviewer-checklist-wf", [fb_leaf])
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "fb-wf", fb_wf))
    with pytest.raises(ValueError, match="incompatible with loop.feedback_node reviewer responses"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "fb-reviewer-checklist-wf",
                "goal": "Feedback loop",
                "inputs": {"acceptance_checklist": checklist},
                "loop": {"feedback_node": "root/assess", "metric": "score", "comparison": "at_least", "target": 1.0},
            },
            options=engine.StartOptions(auto_advance=False),
        )

    # 3. Non-blind role == 'reviewer' leaf with response_contract == 'evidence-report-v1' -> fail-closed.
    rep_dir = tmp_path / "report-reviewer-agent"
    rep_dir.mkdir()
    instr = rep_dir / "instructions.md"
    instr.write_text("Return an evidence report.\n", encoding="utf-8")
    (rep_dir / "agent.json").write_text(
        json.dumps({
            "schema_version": 1,
            "id": "evidence-report-reviewer",
            "version": "1.0.0",
            "description": "Evidence report reviewer",
            "roles": ["reviewer"],
            "specialties": ["reporting"],
            "backend": {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
            "resources": [{"id": "inst", "kind": "instructions", "path": "instructions.md", "sha256": hashlib.sha256(instr.read_bytes()).hexdigest()}],
        }),
        encoding="utf-8",
    )
    imported_rep = workflow_support.ref(agents.import_bundle(state, rep_dir), "agent")
    rep_leaf = {
        "id": "report-rev",
        "ref": imported_rep,
        "role": "reviewer",
        "depends_on": [],
        "inputs": {"task": {"input": "task"}},
        "permissions": {"read": ["definitions"], "write": [], "shell": False, "network": []},
    }
    rep_wf = workflow_support.definition("evidence-report-rev-wf", [rep_leaf])
    rep_wf["response_contract"] = "evidence-report-v1"
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "rep-wf", rep_wf))
    with pytest.raises(ValueError, match="incompatible with evidence-report-v1 reviewer leaf"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "evidence-report-rev-wf",
                "goal": "Evidence report review",
                "inputs": {"acceptance_checklist": checklist},
            },
            options=engine.StartOptions(auto_advance=False),
        )

    # 4. Zero required reviewers (advisory-only reviewer workflow) -> fail-closed.
    advisory_leaf = {
        "id": "advisory-rev",
        "ref": reviewer_agent,
        "role": "reviewer",
        "review_requirement": "advisory",
        "depends_on": [],
        "inputs": {"task": {"input": "task"}},
        "permissions": {"read": ["definitions"], "write": [], "shell": False, "network": []},
    }
    adv_wf = workflow_support.definition("advisory-only-checklist-wf", [advisory_leaf])
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "adv-wf", adv_wf))
    with pytest.raises(ValueError, match="requires at least one non-blind required reviewer"):
        engine.start_run(
            state,
            raw_config={
                "project": "demo-proj",
                "workflow": "advisory-only-checklist-wf",
                "goal": "Advisory only review",
                "inputs": {"acceptance_checklist": checklist},
            },
            options=engine.StartOptions(auto_advance=False),
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
@pytest.mark.parametrize(
    ("bad_response", "expected_key"),
    [
        ("All good, approved!", "missing_ids"),
        (json.dumps({"checklist_results": [{"id": "req-1", "status": "passed", "evidence": "app.py:1"}]}), "missing_ids"),
        (
            json.dumps({
                "checklist_results": [
                    {"id": "req-1", "status": "passed", "evidence": "app.py:1"},
                    {"id": "req-2", "status": "unverified", "evidence": "skipped"},
                ]
            }),
            "unpassed_ids",
        ),
        (
            json.dumps({
                "checklist_results": [
                    {"id": "req-1", "status": "passed", "evidence": "app.py:1"},
                    {"id": "req-2", "status": "failed", "evidence": "missing impl"},
                ]
            }),
            "unpassed_ids",
        ),
        (
            json.dumps({
                "checklist_results": [
                    {"id": "req-1", "status": "passed", "evidence": "app.py:1"},
                    {"id": "req-2", "status": "passed", "evidence": ""},
                ]
            }),
            "missing_evidence_ids",
        ),
    ],
)
def test_dev_loop_hard_gate_blocks_invalid_approval_fail_closed(tmp_path, monkeypatch, bad_response, expected_key):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
    checklist = [
        {"id": "req-1", "requirement": "Return 2 from run()"},
        {"id": "req-2", "requirement": "Add helper()"},
    ]

    def runner(call: dict[str, Any]) -> dict[str, Any]:
        if call["leaf"]["path"] == "root/develop":
            commit_files(repo, "feat: implement req-1", {"app.py": "def run():\n    return 2\n"})
            return {"status": "succeeded", "summary": "Committed partial change", "result": {"summary": "done"}}
        return {
            "status": "succeeded",
            "summary": "Premature approve",
            "result": {
                "decision": "approve",
                "summary": "Premature approve",
                "artifacts": {"response": bad_response},
            },
        }

    run = engine.start_run(
        state,
        raw_config=_dev_loop_config(repo, checklist=checklist, auto_accept=True, max_rounds=2),
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "awaiting_acceptance"
    report = run["acceptance_report"]
    assert report["all_reviews_approved"] is False
    verdict = report["review_verdicts"][0]
    assert verdict["verdict"] == "approve"
    assert verdict["review_contract_gap"] is True
    diag = verdict["review_contract_diagnostic"]
    assert diag["kind"] == findings.CHECKLIST_GAP_KIND
    assert expected_key in diag
    assert "approve" not in run["pending_decision"]["options"]
    assert "revise" in run["pending_decision"]["options"]
    assert "Reviewer approval blocked by acceptance checklist" in run["pending_decision"]["summary"]
    with pytest.raises(ValueError, match="Reviewer approval blocked by acceptance checklist"):
        engine.decide_run(
            state,
            run["run_id"],
            "approve",
            options=engine.DecisionOptions(leaf_runner=runner),
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_dev_loop_manual_approve_control_succeeds_when_all_checklist_items_pass(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
    checklist = [{"id": "req-1", "requirement": "Return 2 from run()"}]

    def runner(call: dict[str, Any]) -> dict[str, Any]:
        if call["leaf"]["path"] == "root/develop":
            commit_files(repo, "feat: req-1", {"app.py": "def run():\n    return 2\n"})
            return {"status": "succeeded", "summary": "Done", "result": {"summary": "done"}}
        return {
            "status": "succeeded",
            "summary": "Verified",
            "result": {
                "decision": "approve",
                "summary": "Verified",
                "artifacts": {
                    "response": json.dumps({
                        "checklist_results": [{"id": "req-1", "status": "passed", "evidence": "app.py:2 returns 2"}]
                    })
                },
            },
        }

    paused = engine.start_run(
        state,
        raw_config=_dev_loop_config(repo, checklist=checklist, auto_accept=False, max_rounds=1),
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert paused["status"] == "awaiting_acceptance"
    assert "approve" in paused["pending_decision"]["options"]
    completed = engine.decide_run(
        state,
        paused["run_id"],
        "approve",
        options=engine.DecisionOptions(leaf_runner=runner, note="Verified manually"),
    )
    assert completed["status"] == "completed"
    assert completed["acceptance_report"]["all_reviews_approved"] is True


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_dev_loop_checklist_revises_on_request_changes_and_accepts_when_all_passed(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
    checklist = [
        {"id": "req-1", "requirement": "Return 2 from run()"},
        {"id": "req-2", "requirement": "Add helper()"},
    ]
    seen_rounds: list[tuple[int, str]] = []

    def runner(call: dict[str, Any]) -> dict[str, Any]:
        rnd = call["round"]
        path = call["leaf"]["path"]
        seen_rounds.append((rnd, path))
        if path == "root/develop":
            if rnd == 1:
                commit_files(repo, "feat: req-1 only", {"app.py": "def run():\n    return 2\n"})
                return {"status": "succeeded", "summary": "Implemented req-1", "result": {"summary": "r1"}}
            commit_files(repo, "feat: add helper for req-2", {"app.py": "def run():\n    return 2\n\ndef helper():\n    return 3\n"})
            return {"status": "succeeded", "summary": "Implemented req-2", "result": {"summary": "r2"}}
        if rnd == 1:
            return {
                "status": "succeeded",
                "summary": "req-2 still missing",
                "result": {
                    "decision": "request-changes",
                    "summary": "req-2 still missing",
                    "artifacts": {
                        "response": json.dumps({
                            "checklist_results": [
                                {"id": "req-1", "status": "passed", "evidence": "app.py:2 returns 2"},
                                {"id": "req-2", "status": "failed", "evidence": "helper() absent in app.py"},
                            ]
                        })
                    },
                },
            }
        return {
            "status": "succeeded",
            "summary": "All checklist items verified",
            "result": {
                "decision": "approve",
                "summary": "All checklist items verified",
                "artifacts": {
                    "response": json.dumps({
                        "checklist_results": [
                            {"id": "req-1", "status": "passed", "evidence": "app.py:2 returns 2"},
                            {"id": "req-2", "status": "passed", "evidence": "app.py:4 defines helper()"},
                        ]
                    })
                },
            },
        }

    run = engine.start_run(
        state,
        raw_config=_dev_loop_config(repo, checklist=checklist, auto_accept=True, max_rounds=2),
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert seen_rounds == [(1, "root/develop"), (1, "root/review"), (2, "root/develop"), (2, "root/review")]
    assert run["status"] == "completed"
    assert run["round"] == 2
    assert run["acceptance_report"]["all_reviews_approved"] is True
    assert not run["acceptance_report"]["review_verdicts"][0].get("review_contract_gap")


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_native_trial_loop_accepts_checklist_and_retries_only_reviewer_on_gap(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch)
    checklist = [{"id": "req-1", "requirement": "Verify paired speedup and parity"}]
    calls: list[str] = []
    review_attempts = 0

    def command(self, request):
        nonlocal review_attempts
        if request.role == "implementer":
            calls.append("root/execute")
            (repo / "model.py").write_text("VALUE = 2\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "Experiment candidate"], cwd=repo, check=True)
            head = ws_identity.git_head(repo)
            reply = {"summary": "Candidate committed", **measure_request(head)}
        else:
            calls.append("root/review")
            review_attempts += 1
            if review_attempts == 1:
                # First review attempt returns valid trial JSON on approve, but omits checklist_results!
                reply = {
                    "summary": "Approved without checklist",
                    "decision": "approve",
                    **trial_review(prompt=request.prompt, delta="15% faster"),
                }
            else:
                # Retried reviewer includes valid checklist_results alongside trial fields!
                reply = {
                    "summary": "Approved with checklist",
                    "decision": "approve",
                    **trial_review(
                        prompt=request.prompt,
                        delta="15% faster",
                        checklist_results=[
                            {"id": "req-1", "status": "passed", "evidence": "model.py:1; paired measurement verified"},
                        ],
                    ),
                }
        return workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    paused = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "training-optimization-loop",
            "goal": "Reduce step time",
            "workspace_dir": str(repo),
            "auto_accept": True,
            "budget": {"max_rounds": 2},
            "acceptance_command": measurement_check(monkeypatch),
            "measurement_contract": measurement_contract(),
            "inputs": {"acceptance_checklist": checklist},
            "routing": {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "allow_provider_switch": True,
                "backend_reason": "Local native trial checklist fixture",
            },
        },
    )
    # Must pause cleanly at awaiting_acceptance (NOT brick into needs_reconciliation!).
    assert paused["status"] == "awaiting_acceptance", paused.get("stop_reason")
    assert "settlement" not in paused
    assert paused["pending_decision"]["options"] == ["retry", "abort"]
    assert "revise" not in paused["pending_decision"]["options"]
    assert "extend" not in paused["pending_decision"]["options"]
    with pytest.raises(ValueError, match="unsettled trial round"):
        engine.decide_run(state, paused["run_id"], "revise", options=engine.DecisionOptions(note="try again"))

    # Retrying ONLY the read-only reviewer completes settlement & handoff cleanly!
    completed = engine.decide_run(state, paused["run_id"], "retry")
    assert completed["status"] == "completed", completed.get("stop_reason")
    assert calls == ["root/execute", "root/review", "root/review"]
    assert completed["acceptance_report"]["all_reviews_approved"] is True
    assert completed["settlement"]["candidate_disposition"] == "advance_incumbent"
    exported = handoff.export_execution_handoff(
        State(state.root), completed["run_id"], kind="development-work", output_dir=tmp_path / "handoff",
    )
    assert exported["handoff_sha256"]


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_multi_reviewer_trial_sibling_checklist_gap_pauses_and_retries_only_sibling(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch)
    loop_recipe = workflows.install_preset(state, "training-optimization-loop")
    workflows.install_preset(state, "engineering-review")
    exec_ref = next(ref for ref in loop_recipe["agents"] if ref["id"] == "ergora-optimization-executor")
    rev_ref = next(ref for ref in loop_recipe["agents"] if ref["id"] == "ergora-measurement-reviewer")
    sibling_ref = workflows.preset_reference(workflows._PRESETS, "agent", "ergora-architecture-reviewer")
    wf_doc = workflow_support.definition(
        "multi-rev-trial-wf",
        [
            {
                "id": "execute",
                "ref": exec_ref,
                "role": "implementer",
                "depends_on": [],
                "inputs": {"task": {"input": "task"}},
                "permissions": {"read": ["workspace", "definitions"], "write": ["workspace"], "shell": True, "network": []},
            },
            {
                "id": "review",
                "ref": rev_ref,
                "role": "reviewer",
                "review_requirement": "required",
                "depends_on": ["execute"],
                "inputs": {"task": {"fields": {"task": {"input": "task"}, "execute": {"node": "execute", "output": "result"}}}},
                "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
            },
            {
                "id": "sibling-review",
                "ref": sibling_ref,
                "role": "reviewer",
                "review_requirement": "required",
                "depends_on": ["execute"],
                "inputs": {"task": {"fields": {"task": {"input": "task"}, "execute": {"node": "execute", "output": "result"}}}},
                "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
            },
        ],
    )
    wf_doc["permissions"] = {"read": ["workspace", "definitions"], "write": ["workspace"], "shell": True, "network": []}
    wf_doc["trial_roles"] = {"writer": "root/execute", "reviewer": "root/review"}
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "multi-rev-wf", wf_doc))

    checklist = [{"id": "req-1", "requirement": "Verify sibling and trial reviewers"}]
    calls: list[str] = []
    sibling_attempts = 0

    def command(self, request):
        nonlocal sibling_attempts
        if request.role == "implementer":
            calls.append("root/execute")
            (repo / "model.py").write_text("VALUE = 3\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "Multi-rev candidate"], cwd=repo, check=True)
            head = ws_identity.git_head(repo)
            reply = {"summary": "Committed", **measure_request(head)}
        elif "Target Leaf: root/review " in request.prompt:
            calls.append("root/review")
            reply = {
                "summary": "Trial reviewer verified all items",
                "decision": "approve",
                **trial_review(
                    prompt=request.prompt,
                    delta="12% faster",
                    checklist_results=[{"id": "req-1", "status": "passed", "evidence": "model.py:1"}],
                ),
            }
        else:
            calls.append("root/sibling-review")
            sibling_attempts += 1
            if sibling_attempts == 1:
                reply = {
                    "summary": "Sibling prose approval without checklist",
                    "decision": "approve",
                    "artifacts": {"response": "Looks clean"},
                }
            else:
                reply = {
                    "summary": "Sibling checklist verified",
                    "decision": "approve",
                    "artifacts": {
                        "response": json.dumps({
                            "checklist_results": [{"id": "req-1", "status": "passed", "evidence": "model.py:1"}],
                        })
                    },
                }
        return workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    paused = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "multi-rev-trial-wf",
            "goal": "Optimize with sibling check",
            "workspace_dir": str(repo),
            "auto_accept": True,
            "budget": {"max_rounds": 2},
            "acceptance_command": measurement_check(monkeypatch),
            "measurement_contract": measurement_contract(),
            "inputs": {
                "acceptance_checklist": checklist,
                "extra": {"leaf_projections": {"root/review": "reviewer_factual_manifest"}},
            },
            "routing": {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "allow_provider_switch": True,
                "backend_reason": "Local multi-reviewer trial fixture",
            },
        },
    )
    assert paused["status"] == "awaiting_acceptance", paused.get("stop_reason")
    assert "settlement" not in paused
    assert paused["pending_decision"]["options"] == ["retry", "abort"]

    completed = engine.decide_run(state, paused["run_id"], "retry")
    assert completed["status"] == "completed", completed.get("stop_reason")
    assert calls.count("root/execute") == 1
    assert calls.count("root/review") == 1
    assert calls.count("root/sibling-review") == 2
    assert completed["acceptance_report"]["all_reviews_approved"] is True


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_unsettled_trial_pause_under_measured_adoption_tier2_offers_only_abort(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch)
    checklist = [{"id": "req-1", "requirement": "Verify adoption evidence"}]

    def command(self, request):
        if request.role == "implementer":
            (repo / "model.py").write_text("VALUE = 4\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "Tier-2 candidate"], cwd=repo, check=True)
            head = ws_identity.git_head(repo)
            reply = {"summary": "Committed", **measure_request(head)}
        else:
            reply = {
                "summary": "Approved without checklist",
                "decision": "approve",
                **trial_review(prompt=request.prompt, delta="10% faster"),
            }
        return workspace_reply(request, reply)

    ev_file = tmp_path / "benchmark-log.txt"
    ev_file.write_text("Synthetic timing summary without training readback\n", encoding="utf-8")
    monkeypatch.setattr(AntigravityBackend, "command", command)
    paused = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "training-optimization-loop",
            "goal": "Adopt verified optimization",
            "workspace_dir": str(repo),
            "auto_accept": True,
            "budget": {"max_rounds": 2},
            "acceptance_command": measurement_check(monkeypatch),
            "measurement_contract": measurement_contract(),
            "inputs": {
                "acceptance_checklist": checklist,
                "extra": {
                    "review_stage": "measured-adoption",
                },
            },
            "routing": {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "allow_provider_switch": True,
                "backend_reason": "Local measured-adoption unsettled trial fixture",
            },
        },
        options=engine.StartOptions(evidence_files=(ev_file,)),
    )
    assert paused["status"] == "awaiting_acceptance", paused.get("stop_reason")
    assert "settlement" not in paused
    assert paused["pending_decision"]["measured_adoption_eligible"] is False
    # Offered options MUST match accepted decisions: no revise, retry, extend, or rollback.
    assert paused["pending_decision"]["options"] == ["abort"]
    for action, opts in (
        ("revise", engine.DecisionOptions(note="try again")),
        ("retry", engine.DecisionOptions()),
        ("extend", engine.DecisionOptions(max_rounds=2, note="more rounds")),
        ("rollback", engine.DecisionOptions(note="rollback")),
    ):
        with pytest.raises(ValueError):
            engine.decide_run(state, paused["run_id"], action, options=opts)


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_omitted_acceptance_checklist_has_zero_overhead_in_compiled_prompts(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
    captured_tasks: dict[str, str] = {}
    captured_prompts: dict[str, str] = {}

    def runner(call: dict[str, Any]) -> dict[str, Any]:
        path = call["leaf"]["path"]
        captured_tasks[path] = call["task_text"]
        captured_prompts[path] = (Path(call["input_dir"]) / "prompt.txt").read_text(encoding="utf-8")
        if path == "root/develop":
            commit_files(repo, "feat: update app", {"app.py": "def run():\n    return 2\n"})
            return {"status": "succeeded", "summary": "Updated app.py", "result": {"summary": "done"}}
        return {
            "status": "succeeded",
            "summary": "Approved in plain prose",
            "result": {
                "decision": "approve",
                "summary": "Approved in plain prose",
                "artifacts": {"response": "Verified app.py diff cleanly; approved."},
            },
        }

    run = engine.start_run(
        state,
        raw_config=_dev_loop_config(repo, checklist=None, auto_accept=True, max_rounds=1),
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert "acceptance_checklist" not in run["initial_context"]
    assert "acceptance_checklist_sha256" not in run["admission"]
    for leaf_path in ("root/develop", "root/review"):
        assert _projections.ACCEPTANCE_CHECKLIST_HEADING not in captured_tasks[leaf_path]
        assert "checklist_results" not in captured_tasks[leaf_path]
        assert _projections.ACCEPTANCE_CHECKLIST_HEADING not in captured_prompts[leaf_path]
        assert "checklist_results" not in captured_prompts[leaf_path]
    assert run["status"] == "completed"
    assert run["acceptance_report"]["all_reviews_approved"] is True


def test_engineering_review_schema_allows_optional_checklist_results():
    checklist = [{"id": "req-1", "requirement": "Verify boundary"}]
    run = {
        "leaves": [{"path": "root/correctness", "role": "reviewer", "response_contract": "engineering-review-v1"}],
        "initial_context": {},
    }
    base_resp = json.dumps({"findings": [], "evidence": ["checked file.py:1"], "limitations": []})
    assert findings.diagnose_leaf(run, "root/correctness", base_resp, "approve") is None
    issue = findings.diagnose_leaf(run, "root/correctness", base_resp, "approve", acceptance_checklist=checklist)
    assert issue is not None and issue["kind"] == findings.CHECKLIST_GAP_KIND
    with_checklist = json.dumps({
        "findings": [],
        "evidence": ["checked file.py:1"],
        "limitations": [],
        "checklist_results": [{"id": "req-1", "status": "passed", "evidence": "file.py:1"}],
    })
    assert findings.diagnose_leaf(run, "root/correctness", with_checklist, "approve", acceptance_checklist=checklist) is None


def test_dev_loop_skills_keep_concise_long_horizon_hygiene_and_zero_unconditional_checklist_bloat():
    presets_root = workflows._PRESETS
    impl_skill = (presets_root / "agents/ergora-dev-implementer/skills/ergora-dev-implementer/SKILL.md").read_text(encoding="utf-8")
    rev_skill = (presets_root / "agents/ergora-dev-reviewer/skills/ergora-dev-reviewer/SKILL.md").read_text(encoding="utf-8")
    assert "reusable check or smoke command on Round 1" in impl_skill
    assert "context compaction or a review-triggered revision reopen" in impl_skill
    assert "baseline health check before stacking new edits" in impl_skill
    assert "checklist_results" not in rev_skill
    assert "Acceptance Checklist" not in rev_skill
