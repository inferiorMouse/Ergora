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
from ergora.autopilot.attempts import _receipts
from ergora.autopilot.coordination import engine
from ergora.autopilot.inputs import _provenance
from ergora.autopilot.policy import profiles
from ergora.autopilot.prompts import _task_context, _tasks
from ergora.autopilot.state import _projections, _rounds, _store
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.definitions import agents, workflows
from ergora.interfaces.terminal import autopilot_cli
from ergora.review import findings, tiering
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
    policy = backend.composition_policy("task-mcp")
    assert set(codex_adapter._CODEX_CODE_MODE_COMPANION_TOOLS) <= set(policy["native_companion_tools"])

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
        pytest.param(json.dumps({"checklist_results": [None] * 50_001}), "too_many_checklist_results", id="50k-nulls"),
        pytest.param(
            json.dumps({
                "checklist_results": [
                    {"id": "U" * 750_000, "status": "passed", "evidence": "huge id"},
                ]
            }),
            "checklist_verification_failed",
            id="750k-unknown-id",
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

    # 4. Tampered acceptance_checklist_leaves in immutable bindings fails closed on cold load.
    with state.connect() as conn:
        raw_bindings = json.loads(
            conn.execute("SELECT admission_bindings FROM autopilot_runs WHERE run_id=?", (run["run_id"],)).fetchone()[0]
        )
        assert raw_bindings["acceptance_checklist_leaves"] == ["root/develop", "root/review"]
        tampered_bindings = {**raw_bindings, "acceptance_checklist_leaves": ["root/develop"]}
        conn.execute(
            "UPDATE autopilot_runs SET admission_bindings=? WHERE run_id=?",
            (json.dumps(tampered_bindings), run["run_id"]),
        )
        conn.commit()
    mutate_run(
        state,
        run["run_id"],
        lambda doc: (
            doc["config"]["inputs"].update(acceptance_checklist=expected),
            doc["initial_context"].update(acceptance_checklist=expected),
            doc["admission"].update(acceptance_checklist_sha256=canonical_sha256(expected)),
        ),
    )
    with pytest.raises(ValueError, match="recipient leaves differ from admission"):
        _store.load_run_state(state, run["run_id"])

    # 5. SQL NULL, empty string, and malformed admission_bindings all fail closed on cold load.
    for bad_sql_val, err_pat in (
        (None, "admission bindings missing"),
        ("", "admission bindings missing"),
        ("[]", "Corrupted Autopilot admission_bindings"),
    ):
        with state.connect() as conn:
            conn.execute(
                "UPDATE autopilot_runs SET admission_bindings=? WHERE run_id=?",
                (bad_sql_val, run["run_id"]),
            )
            conn.commit()
        with pytest.raises(ValueError, match=err_pat):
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
    with pytest.raises(ValueError, match="unsettled trial round"):
        engine.decide_run(state, paused["run_id"], "revise", options=engine.DecisionOptions(note="try again"))
    with pytest.raises(ValueError, match="retry"):
        engine.decide_run(state, paused["run_id"], "retry")
    with pytest.raises(ValueError, match="unsettled trial round"):
        engine.decide_run(state, paused["run_id"], "rollback", options=engine.DecisionOptions(to_round=1, note="rollback"))

    # At round == max_rounds on an unsettled trial, extend is also withheld and rejected.
    mutate_run(state, paused["run_id"], lambda doc: doc["config"]["budget"].update(max_rounds=1))
    with pytest.raises(ValueError, match="not offered|Cannot extend"):
        engine.decide_run(state, paused["run_id"], "extend", options=engine.DecisionOptions(max_rounds=2, note="more rounds"))


def test_is_unsettled_trial_rejects_empty_none_invalid_and_stale_settlement_records():
    base = {
        "round": 2,
        "leaves": [
            {
                "path": "root/execute",
                "role": "implementer",
                "ref": {"id": "exec"},
                "permissions": {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": []},
            },
            {
                "path": "root/review",
                "role": "reviewer",
                "ref": {"id": "rev"},
                "review_requirement": "required",
                "readonly_safe": True,
                "depends_on": ["root/execute"],
                "permissions": {"read": ["workspace"], "write": [], "shell": False, "network": []},
            },
        ],
        "admission": {"trial_roles": {"writer": "root/execute", "reviewer": "root/review"}},
    }
    assert _rounds.is_unsettled_trial(base) is True
    assert _rounds.is_unsettled_trial({**base, "settlement": None}) is True
    assert _rounds.is_unsettled_trial({**base, "settlement": {}}) is True
    assert _rounds.is_unsettled_trial({**base, "settlement": {"round": 1, "candidate_disposition": "advance_incumbent"}}) is True
    assert _rounds.is_unsettled_trial({**base, "settlement": {"round": 2, "candidate_disposition": "bogus"}}) is True
    assert _rounds.is_unsettled_trial({**base, "settlement": {"round": 2, "candidate_disposition": "advance_incumbent"}}) is False


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace admission requires Linux")
def test_advisory_upstream_gap_does_not_block_retrying_required_downstream_trial_reviewer(tmp_path, monkeypatch):
    state, repo = _dev_loop_repo(tmp_path)
    patch_supported_task_mcp_preflight(monkeypatch)
    loop_recipe = workflows.install_preset(state, "training-optimization-loop")
    workflows.install_preset(state, "engineering-review")
    exec_ref = next(ref for ref in loop_recipe["agents"] if ref["id"] == "ergora-optimization-executor")
    rev_ref = next(ref for ref in loop_recipe["agents"] if ref["id"] == "ergora-measurement-reviewer")
    advisory_ref = workflows.preset_reference(workflows._PRESETS, "agent", "ergora-architecture-reviewer")
    wf_doc = workflow_support.definition(
        "advisory-upstream-trial-wf",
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
                "id": "advisory-note",
                "ref": advisory_ref,
                "role": "reviewer",
                "review_requirement": "advisory",
                "depends_on": ["execute"],
                "inputs": {"task": {"fields": {"task": {"input": "task"}, "execute": {"node": "execute", "output": "result"}}}},
                "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
            },
            {
                "id": "review",
                "ref": rev_ref,
                "role": "reviewer",
                "review_requirement": "required",
                "depends_on": ["execute", "advisory-note"],
                "inputs": {"task": {"fields": {"task": {"input": "task"}, "execute": {"node": "execute", "output": "result"}}}},
                "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
            },
        ],
    )
    wf_doc["permissions"] = {"read": ["workspace", "definitions"], "write": ["workspace"], "shell": True, "network": []}
    wf_doc["trial_roles"] = {"writer": "root/execute", "reviewer": "root/review"}
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "advisory-upstream-wf", wf_doc))

    checklist = [{"id": "req-1", "requirement": "Verify required trial review"}]
    calls: list[str] = []
    req_attempts = 0

    def command(self, request):
        nonlocal req_attempts
        if request.role == "implementer":
            calls.append("root/execute")
            (repo / "model.py").write_text("VALUE = 5\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "Advisory upstream candidate"], cwd=repo, check=True)
            head = ws_identity.git_head(repo)
            reply = {"summary": "Committed", **measure_request(head)}
        elif "Target Leaf: root/advisory-note " in request.prompt:
            calls.append("root/advisory-note")
            # Advisory upstream reviewer approves in plain prose (creates advisory contract gap).
            reply = {"summary": "Advisory note", "decision": "approve", "artifacts": {"response": "Advisory prose"}}
        else:
            calls.append("root/review")
            req_attempts += 1
            if req_attempts == 1:
                reply = {
                    "summary": "Required review missing checklist",
                    "decision": "approve",
                    **trial_review(prompt=request.prompt, delta="14% faster"),
                }
            else:
                reply = {
                    "summary": "Required review passed checklist",
                    "decision": "approve",
                    **trial_review(
                        prompt=request.prompt,
                        delta="14% faster",
                        checklist_results=[{"id": "req-1", "status": "passed", "evidence": "model.py:1"}],
                    ),
                }
        return workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    paused = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "advisory-upstream-trial-wf",
            "goal": "Advisory upstream plus required trial reviewer",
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
                "backend_reason": "Local advisory upstream trial fixture",
            },
        },
    )
    assert paused["status"] == "awaiting_acceptance", paused.get("stop_reason")
    assert paused["pending_decision"]["options"] == ["retry", "abort"]

    completed = engine.decide_run(state, paused["run_id"], "retry")
    assert completed["status"] == "completed", completed.get("stop_reason")
    assert calls == ["root/execute", "root/advisory-note", "root/review", "root/review"]
    assert completed["acceptance_report"]["all_reviews_approved"] is True
    assert completed["settlement"]["candidate_disposition"] == "advance_incumbent"


def test_blind_exempt_approval_cannot_carry_into_non_blind_checklist_followup():
    checklist = [{"id": "req-1", "requirement": "Verify architecture"}]
    wf = {
        "id": "ergora-orthogonal-review",
        "version": "1.0.10",
        "preset": "engineering-review",
        "response_contract": "engineering-review-v1",
    }
    root_digest = "a" * 64
    leaves = [
        {
            "path": path,
            "role": "reviewer",
            "ref": {"id": path.rsplit("/", 1)[-1]},
            "response_contract": "engineering-review-v1",
            "permissions": {"read": ["workspace"], "write": [], "shell": False, "network": []},
        }
        for path in sorted(tiering.FULL_LEAVES)
    ]
    prior_run = {
        "workflow": wf,
        "projection_policy": _projections.PROJECTION_POLICY_V1,
        "admission": {"coverage": {"root_digest": root_digest}},
        "config": {
            "inputs": {
                "problem_brief": {"problem": "Evaluate architecture cleanly"},
                "acceptance_checklist": checklist,
                "extra": {"leaf_projections": {"root/architecture": _projections.PROJECTION_FACT_RICH_NARRATIVE_BLIND}},
            },
        },
    }
    current_run = {
        "workflow": wf,
        "projection_policy": _projections.PROJECTION_POLICY_V1,
        "admission": {"coverage": {"root_digest": root_digest}},
        "config": {"inputs": {"acceptance_checklist": checklist, "extra": {}}},
    }
    prior_contract = tiering.review_contract(
        prior_run,
        leaves,
        checklist_required=_projections.checklist_required_reviewer_paths(prior_run, leaves),
    )
    current_contract = tiering.review_contract(
        current_run,
        leaves,
        checklist_required=_projections.checklist_required_reviewer_paths(current_run, leaves),
    )
    assert prior_contract["reviewers"]["root/architecture"]["checklist_required"] is False
    assert current_contract["reviewers"]["root/architecture"]["checklist_required"] is True

    packet = {
        "packet_sha256": "b" * 64,
        "requirements_sha256": "c" * 64,
        "premise_sha256": "d" * 64,
        "repository": {"id": "demo", "base": "0" * 40, "diff_base": "0" * 40, "head": "1" * 40},
        "head_changes": {"tests/test_demo.py": "M"},
    }
    base_ctx = {"goal": "Check", "task_text": None, "task_file": None, "acceptance_checklist": checklist, "extra": {}, "review_packet": packet}
    from ergora.review import ledger

    premise = ledger.candidate(base_ctx)["premise_sha256"]
    prior_rounds = [{
        "premise_sha256": premise,
        "changes": {"tests/test_demo.py": "A"},
        "reviews": [
            {
                "reviewer_instance": path,
                "run_id": f"r-{idx}",
                "verdict": "approve",
                "findings": [],
                "dispositions": [],
                "evidence": ["ok"],
                "limitations": [],
            }
            for idx, path in enumerate(sorted(tiering.FULL_LEAVES))
        ],
    }]
    # Control: when both prior and current require the checklist on the same axes, unaffected axes carry cleanly.
    control_plan, _ = tiering.select_targeted_re_review(
        {**base_ctx, "prior_review": prior_rounds, "prior_review_contract": current_contract},
        current_contract,
        forced_active_paths=set(),
        re_review_mode="auto",
    )
    assert "root/architecture" in control_plan["carried_review_axes"]
    plan, _ = tiering.select_targeted_re_review(
        {**base_ctx, "prior_review": prior_rounds, "prior_review_contract": prior_contract},
        current_contract,
        forced_active_paths=set(),
        re_review_mode="auto",
    )
    # Blind-exempt approval from prior round MUST NOT carry into non-blind checklist-gated follow-up.
    assert plan["carried_review_axes"] == {}
    assert set(plan["active_paths"]) == tiering.FULL_LEAVES


def test_review_retry_replay_allows_subsequent_amend_contract_and_trial_writer_reopen(monkeypatch):
    leaves = {
        "root/execute": {
            "path": "root/execute",
            "role": "implementer",
            "ref": {"id": "exec"},
            "readonly_safe": False,
            "permissions": {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": []},
        },
        "root/review": {
            "path": "root/review",
            "role": "reviewer",
            "ref": {"id": "rev"},
            "review_requirement": "required",
            "depends_on": ["root/execute"],
            "readonly_safe": True,
            "permissions": {"read": ["workspace"], "write": [], "shell": False, "network": []},
        },
        "root/sibling": {
            "path": "root/sibling",
            "role": "reviewer",
            "ref": {"id": "sib"},
            "review_requirement": "required",
            "depends_on": ["root/execute"],
            "readonly_safe": True,
            "permissions": {"read": ["workspace"], "write": [], "shell": False, "network": []},
        },
    }
    revision_sha = "r" * 64
    challenge_sha = "c" * 64
    run = {
        "run_id": "run-replay-1",
        "round": 1,
        "workflow": {"id": "multi-rev-trial-wf"},
        "leaves": list(leaves.values()),
        "admission": {"trial_roles": {"writer": "root/execute", "reviewer": "root/review"}},
        "contract_revisions": [{
            "revision_sha256": revision_sha,
            "decision_id": "dec-1",
            "challenge_sha256": challenge_sha,
            "grade": {"needs_remeasurement": True},
        }],
        "node_states": {
            "root/execute": {"status": "completed", "completed_round": 1, "last_run_id": "e3", "last_input_digest": "d", "output_sha256": "o", "verdict": None},
            "root/review": {"status": "completed", "completed_round": 1, "last_run_id": "r2", "last_input_digest": "d", "output_sha256": "o", "verdict": "approve"},
            "root/sibling": {"status": "completed", "completed_round": 1, "last_run_id": "s2", "last_input_digest": "d", "output_sha256": "o", "verdict": "approve"},
        },
        "pending_decision": None,
    }
    monkeypatch.setattr(_receipts, "_retry_contexts", lambda *a, **kw: {"root/sibling": {"round": 1, "previous_run_id": "s1"}})
    def disp(node: str, aid: str) -> dict[str, Any]:
        return {
            "event": "leaf_dispatched",
            "details": {
                "node": node, "round": 1, "agent_run_id": aid, "input_digest": "d",
                "dispatch_budget": {"wall_seconds": 60, "max_rounds": 1},
            },
        }

    def done(node: str, aid: str, v: str | None = None) -> dict[str, Any]:
        return {
            "event": "leaf_completed",
            "details": {
                "node": node, "round": 1, "agent_run_id": aid, "input_digest": "d",
                "output_sha256": "o", "verdict": v, "elapsed_seconds": 1.0,
                "resource_meter": {"prompt_bytes": 10},
            },
        }
    journal = [
        disp("root/execute", "e1"), done("root/execute", "e1"),
        disp("root/review", "r1"), done("root/review", "r1", "approve"),
        disp("root/sibling", "s1"), done("root/sibling", "s1", "approve"),
        {
            "event": _provenance.REVIEW_RETRY_EVENT,
            "details": {
                "round": 1,
                "reopened_leaves": ["root/sibling"],
                "previous_attempts": {"root/sibling": "s1"},
                "preserved_attempts": {"root/execute": "e1", "root/review": "r1"},
            },
        },
        disp("root/sibling", "s2"), done("root/sibling", "s2", "approve"),
        {
            "event": "challenge_resolved",
            "details": {"action": "amend_contract", "decision_id": "dec-1", "challenge_sha256": challenge_sha, "revision_sha256": revision_sha},
        },
        disp("root/execute", "e2"), done("root/execute", "e2"),
        {"event": "trial_writer_reopened", "details": {"round": 1, "node": "root/execute", "measurement_ref": "m" * 64}},
        disp("root/execute", "e3"), done("root/execute", "e3"),
        disp("root/review", "r2"), done("root/review", "r2", "approve"),
    ]
    attempts = _receipts._replay_review_decisions(None, run, leaves, journal)
    assert attempts["root/execute"][1]["agent_run_id"] == "e3"
    assert attempts["root/review"][1]["agent_run_id"] == "r2"
    assert attempts["root/sibling"][1]["agent_run_id"] == "s2"

    # Immediately after amend_contract (before re-dispatch), reopened leaves are pending and must replay cleanly,
    # while stale pre-amend completions must be rejected.
    after_amend_journal = journal[:10]  # through challenge_resolved(amend_contract)
    after_amend_pending = {
        **run,
        "node_states": {
            "root/execute": {"status": "pending", "completed_round": 0, "last_run_id": None, "last_input_digest": None, "output_sha256": None, "verdict": None},
            "root/review": {"status": "pending", "completed_round": 0, "last_run_id": None, "last_input_digest": None, "output_sha256": None, "verdict": None},
            "root/sibling": {"status": "completed", "completed_round": 1, "last_run_id": "s2", "last_input_digest": "d", "output_sha256": "o", "verdict": "approve"},
        },
    }
    amend_attempts = _receipts._replay_review_decisions(None, after_amend_pending, leaves, after_amend_journal)
    assert "root/execute" not in amend_attempts
    assert "root/review" not in amend_attempts
    assert amend_attempts["root/sibling"][1]["agent_run_id"] == "s2"

    after_amend_stale = {
        **run,
        "node_states": {
            "root/execute": {"status": "completed", "completed_round": 1, "last_run_id": "e1", "last_input_digest": "d", "output_sha256": "o", "verdict": None},
            "root/review": {"status": "pending", "completed_round": 0, "last_run_id": None, "last_input_digest": None, "output_sha256": None, "verdict": None},
            "root/sibling": {"status": "completed", "completed_round": 1, "last_run_id": "s2", "last_input_digest": "d", "output_sha256": "o", "verdict": "approve"},
        },
    }
    with pytest.raises(ValueError):
        _receipts._replay_review_decisions(None, after_amend_stale, leaves, after_amend_journal)

    # Immediately after trial_writer_reopened (before re-dispatch), writer is pending and must replay cleanly,
    # while stale pre-reopen writer completion must be rejected.
    after_reopen_journal = journal[:13]  # through trial_writer_reopened
    after_reopen_pending = {
        **run,
        "node_states": {
            "root/execute": {"status": "pending", "completed_round": 0, "last_run_id": None, "last_input_digest": None, "output_sha256": None, "verdict": None},
            "root/review": {"status": "pending", "completed_round": 0, "last_run_id": None, "last_input_digest": None, "output_sha256": None, "verdict": None},
            "root/sibling": {"status": "completed", "completed_round": 1, "last_run_id": "s2", "last_input_digest": "d", "output_sha256": "o", "verdict": "approve"},
        },
    }
    reopen_attempts = _receipts._replay_review_decisions(None, after_reopen_pending, leaves, after_reopen_journal)
    assert "root/execute" not in reopen_attempts
    assert "root/review" not in reopen_attempts
    assert reopen_attempts["root/sibling"][1]["agent_run_id"] == "s2"

    after_reopen_stale = {
        **run,
        "node_states": {
            "root/execute": {"status": "completed", "completed_round": 1, "last_run_id": "e2", "last_input_digest": "d", "output_sha256": "o", "verdict": None},
            "root/review": {"status": "pending", "completed_round": 0, "last_run_id": None, "last_input_digest": None, "output_sha256": None, "verdict": None},
            "root/sibling": {"status": "completed", "completed_round": 1, "last_run_id": "s2", "last_input_digest": "d", "output_sha256": "o", "verdict": "approve"},
        },
    }
    with pytest.raises(ValueError):
        _receipts._replay_review_decisions(None, after_reopen_stale, leaves, after_reopen_journal)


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
        leaf = next(item for item in run["leaves"] if item["path"] == leaf_path)
        assert _projections.render_acceptance_checklist_lines(run, leaf) == []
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
    # Unsolicited checklist_results when no checklist is active for the leaf fails closed across both diagnose_leaf and inspect_leaf.
    unsolicited = findings.diagnose_leaf(run, "root/correctness", with_checklist, "approve", acceptance_checklist=None)
    assert unsolicited == {"kind": "schema_violation", "schema_path": "/checklist_results"}
    _, inspect_unsolicited = findings.inspect_leaf(run, "root/correctness", with_checklist, "approve")
    assert inspect_unsolicited == {"kind": "schema_violation", "schema_path": "/checklist_results"}
    run_with_checklist = {**run, "initial_context": {"acceptance_checklist": checklist}}
    assert findings.inspect_leaf(run_with_checklist, "root/correctness", with_checklist, "approve")[1] is None
    assert findings.inspect_leaf(run_with_checklist, "root/correctness", with_checklist, "approve", allow_checklist=False)[1] == {
        "kind": "schema_violation",
        "schema_path": "/checklist_results",
    }

    # Non-leaf entries (e.g., join/workflow nodes) passed to checklist_required_reviewer_paths are ignored safely.
    projected = _projections.checklist_required_reviewer_paths(
        {
            "projection_policy": _projections.PROJECTION_POLICY_V1,
            "config": {"inputs": {"acceptance_checklist": checklist}},
        },
        [
            {"path": "root", "kind": "workflow"},
            {"path": "root/join", "kind": "join"},
            {"path": "root/review", "kind": "agent", "role": "reviewer"},
        ],
    )
    assert projected == frozenset({"root/review"})


def test_cli_surfaces_acceptance_checklist_warning_for_non_engineering_reviewers():
    diag = {"kind": findings.CHECKLIST_GAP_KIND, "reason": "missing_checklist_results", "missing_ids": ["req-1"]}
    run = {
        "round": 1,
        "leaves": [{"path": "root/review", "role": "reviewer"}],
        "initial_context": {},
        "acceptance_report": {
            "round": 1,
            "leaf_results": [{
                "node": "root/review",
                "agent_run_id": "rev-1",
                "review_contract_gap": True,
                "review_contract_diagnostic": diag,
            }],
        },
    }
    node = {"last_run_id": "rev-1", "verdict": "approve", "response_excerpt": "Looks good"}
    _, warning_lines = autopilot_cli._inspect_review_reply(run, "root/review", node, None)
    assert len(warning_lines) == 1
    assert "acceptance checklist gate blocked root/review (rev-1)" in warning_lines[0]
    assert findings.CHECKLIST_GAP_KIND in warning_lines[0]


def test_dev_loop_skills_keep_concise_long_horizon_hygiene_and_zero_unconditional_checklist_bloat():
    presets_root = workflows._PRESETS
    impl_skill = (presets_root / "agents/ergora-dev-implementer/skills/ergora-dev-implementer/SKILL.md").read_text(encoding="utf-8")
    rev_skill = (presets_root / "agents/ergora-dev-reviewer/skills/ergora-dev-reviewer/SKILL.md").read_text(encoding="utf-8")
    assert "reusable check or smoke command on Round 1" in impl_skill
    assert "context compaction or a review-triggered revision reopen" in impl_skill
    assert "baseline health check before stacking new edits" in impl_skill
    assert "checklist_results" not in rev_skill
    assert "Acceptance Checklist" not in rev_skill
