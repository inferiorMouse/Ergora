"""Host-frozen inputs.acceptance_checklist admission, projection, and hard-gate tests."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fixtures.autopilot_support import make_project, mutate_run, patch_supported_task_mcp_preflight
from fixtures.git_support import commit_files, init_git_repo

from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import profiles
from ergora.autopilot.prompts import _task_context, _tasks
from ergora.autopilot.state import _projections, _store
from ergora.definitions import workflows
from ergora.review import findings
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State


def _dev_loop_repo(tmp_path: Path) -> tuple[State, Path]:
    state, repo = make_project(tmp_path)
    init_git_repo(repo, {"README.md": "# Demo\n", "app.py": "def run():\n    return 1\n"})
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
    # Non-approve verdicts do not trigger the approval gate.
    assert findings.diagnose_acceptance_checklist(checklist, "plain rejection", "request-changes") is None
    assert findings.diagnose_acceptance_checklist(None, "plain approval", "approve") is None

    # Plain prose approve -> blocked.
    diag = findings.diagnose_acceptance_checklist(checklist, "Looks good to me!", "approve")
    assert diag is not None
    assert diag["kind"] == findings.CHECKLIST_GAP_KIND
    assert diag["reason"] == "missing_json_response"
    assert diag["missing_ids"] == ["req-1", "req-2"]

    # JSON object missing checklist_results -> blocked.
    diag = findings.diagnose_acceptance_checklist(checklist, json.dumps({"summary": "ok"}), "approve")
    assert diag is not None and diag["reason"] == "missing_checklist_results"

    # Missing an admitted item ID -> blocked.
    diag = findings.diagnose_acceptance_checklist(
        checklist,
        json.dumps({"checklist_results": [{"id": "req-1", "status": "passed", "evidence": "app.py:1"}]}),
        "approve",
    )
    assert diag is not None and diag["missing_ids"] == ["req-2"]

    # Unknown item ID -> blocked.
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

    # Duplicate item ID -> blocked.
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

    # Failed or unverified item -> blocked.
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

    # Empty/whitespace evidence -> blocked.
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

    # Malformed entry (extra field / invalid status) -> blocked.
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

    # All items passed with non-empty evidence -> accepted!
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
def test_admission_freezes_checklist_sha256_and_detects_cold_resume_tampering(tmp_path, monkeypatch):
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
    # Clean cold load succeeds.
    assert engine.inspect_run(state, run["run_id"])["admission"]["acceptance_checklist_sha256"] == canonical_sha256(expected)

    # Tampering initial_context.acceptance_checklist fails closed on cold resume.
    mutate_run(
        state,
        run["run_id"],
        lambda doc: doc["initial_context"]["acceptance_checklist"][0].update(requirement="Weakened requirement"),
    )
    with pytest.raises(ValueError, match="Acceptance checklist differs from admission"):
        _store.load_run_state(state, run["run_id"])

    # Restoring initial_context and tampering admission digest also fails closed.
    mutate_run(
        state,
        run["run_id"],
        lambda doc: (
            doc["initial_context"].update(acceptance_checklist=expected),
            doc["admission"].update(acceptance_checklist_sha256="0" * 64),
        ),
    )
    with pytest.raises(ValueError, match="Acceptance checklist differs from admission"):
        engine.inspect_run(state, run["run_id"])


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_checklist_projects_to_non_blind_leaves_and_never_leaks_to_blind_leaves(tmp_path, monkeypatch):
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

    # 3. Opt-in fact_rich_narrative_blind MUST NOT see checklist.
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    reviewer_agent = workflows.preset_reference(workflows._PRESETS, "agent", "ergora-architecture-reviewer")
    workflows.install_preset(state, "engineering-review")
    from fixtures import workflow_support

    blind_leaf_def = {
        "id": "blind-reader",
        "ref": reviewer_agent,
        "role": "reviewer",
        "depends_on": [],
        "inputs": {"task": {"input": "task"}},
        "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
    }
    wf_doc = workflow_support.definition("fact-rich-checklist-wf", [blind_leaf_def])
    wf_doc["permissions"]["read"] = ["workspace", "definitions"]
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "fact-rich-wf", wf_doc))
    fr_cfg = {
        "project": "demo-proj",
        "workflow": "fact-rich-checklist-wf",
        "goal": "Inspect blindly",
        "inputs": {
            "problem_brief": {"objective": "Analyze hotspot", "hard_constraints": ["stay read-only"]},
            "repo_view": {"commit": head},
            "acceptance_checklist": checklist,
            "extra": {"leaf_projections": {"root/blind-reader": "fact_rich_narrative_blind"}},
        },
    }
    fr_run = engine.start_run(state, raw_config=fr_cfg, options=engine.StartOptions(auto_advance=False))
    blind_leaf = next(leaf for leaf in fr_run["leaves"] if leaf["path"] == "root/blind-reader")
    blind_task = _task_context.shared_task_prefix(fr_run, blind_leaf["path"], live_dispatch=True).decode("utf-8")
    assert _projections.ACCEPTANCE_CHECKLIST_HEADING not in blind_task
    assert marker_req not in blind_task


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
    with pytest.raises(ValueError):
        engine.decide_run(state, run["run_id"], "approve")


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
def test_omitted_acceptance_checklist_has_zero_overhead_and_preserves_prose_approval(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch, abi=3)
    captured_tasks: dict[str, str] = {}

    def runner(call: dict[str, Any]) -> dict[str, Any]:
        captured_tasks[call["leaf"]["path"]] = call["task_text"]
        if call["leaf"]["path"] == "root/develop":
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
    assert _projections.ACCEPTANCE_CHECKLIST_HEADING not in captured_tasks["root/develop"]
    assert _projections.ACCEPTANCE_CHECKLIST_HEADING not in captured_tasks["root/review"]
    assert run["status"] == "completed"
    assert run["acceptance_report"]["all_reviews_approved"] is True


def test_engineering_review_schema_allows_optional_checklist_results():
    checklist = [{"id": "req-1", "requirement": "Verify boundary"}]
    run = {
        "leaves": [{"path": "root/correctness", "role": "reviewer", "response_contract": "engineering-review-v1"}],
        "initial_context": {},
    }
    # Without checklist: existing response without checklist_results still passes.
    base_resp = json.dumps({"findings": [], "evidence": ["checked file.py:1"], "limitations": []})
    assert findings.diagnose_leaf(run, "root/correctness", base_resp, "approve") is None
    # With checklist admitted: omitting checklist_results blocks approval.
    issue = findings.diagnose_leaf(run, "root/correctness", base_resp, "approve", acceptance_checklist=checklist)
    assert issue is not None and issue["kind"] == findings.CHECKLIST_GAP_KIND
    # With valid checklist_results: passes both engineering-review schema and checklist gate.
    with_checklist = json.dumps({
        "findings": [],
        "evidence": ["checked file.py:1"],
        "limitations": [],
        "checklist_results": [{"id": "req-1", "status": "passed", "evidence": "file.py:1"}],
    })
    assert findings.diagnose_leaf(run, "root/correctness", with_checklist, "approve", acceptance_checklist=checklist) is None


def test_dev_loop_skills_include_concise_long_horizon_and_checklist_guidance():
    presets_root = workflows._PRESETS
    impl_skill = (presets_root / "agents/ergora-dev-implementer/skills/ergora-dev-implementer/SKILL.md").read_text(encoding="utf-8")
    rev_skill = (presets_root / "agents/ergora-dev-reviewer/skills/ergora-dev-reviewer/SKILL.md").read_text(encoding="utf-8")
    assert "reusable check or smoke command on Round 1" in impl_skill
    assert "context compaction or a review-triggered revision reopen" in impl_skill
    assert "baseline health check before stacking new edits" in impl_skill
    assert "Acceptance Checklist" in rev_skill
    assert '"checklist_results"' in rev_skill
