"""Tests for narrow provider quota classification, quota pause/fallback decisions, and review provenance."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fixtures import autopilot_support as persistence
from fixtures import workflow_support
from fixtures.git_support import init_git_repo

from ergora.agents.attempts import invocation as agent_invocation
from ergora.agents.backend_adapters import quota as quota_module
from ergora.agents.backend_adapters import registry as agent_backends
from ergora.agents.backend_adapters.base import Invocation
from ergora.agents.backend_adapters.quota import (
    PROVIDER_QUOTA_EXHAUSTED,
    classify_provider_quota_failure,
)
from ergora.autopilot import handoff
from ergora.autopilot.attempts import _agent_receipts, _routing
from ergora.autopilot.coordination import engine, observer_input
from ergora.autopilot.inputs import _provenance
from ergora.autopilot.policy._types import AutopilotConflictError, DecisionOptions, ExecContext, StartOptions
from ergora.autopilot.prompts import _tasks
from ergora.autopilot.settlement import _acceptance, _decisions, _pauses, _preverify
from ergora.autopilot.state import _checkpoints, _store
from ergora.configuration import projects
from ergora.definitions import agents as agent_definitions
from ergora.definitions import workflows as workflow_definitions
from ergora.interfaces import cli as ergora_cli
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import State


def _make_invocation_dirs(tmp_path: Path, name: str = "attempt-1") -> tuple[Path, Path, Path]:
    cwd = tmp_path / "workspace"
    cwd.mkdir(parents=True, exist_ok=True)
    output = tmp_path / name
    output.mkdir(parents=True, exist_ok=True)
    protocol = output.with_name(output.name + ".protocol")
    protocol.mkdir(parents=True, exist_ok=True)
    return cwd, output, protocol


def _classify_for(
    tmp_path: Path,
    *,
    binding: dict[str, Any],
    document: dict[str, Any],
    stdout_text: str = "",
    stderr_text: str = "",
    mode: str = "task-mcp",
    policy_stop: bool = False,
    schema_validation_failed: bool = False,
) -> dict[str, Any] | None:
    cwd, output, protocol = _make_invocation_dirs(tmp_path)
    if stdout_text:
        (output / "stdout.txt").write_text(stdout_text, encoding="utf-8")
    if stderr_text:
        (output / "stderr.txt").write_text(stderr_text, encoding="utf-8")
    backend = agent_backends.for_binding(binding)
    request = Invocation("reviewer", "Check the diff", cwd, protocol, 60.0, {"type": "object"}, mode=mode)
    return classify_provider_quota_failure(
        backend,
        document,
        output,
        request,
        eligible=not policy_stop and not schema_validation_failed,
    )


class TestNarrowProviderQuotaClassification:
    def test_codex_turn_failed_usage_limit_classified(self, tmp_path: Path) -> None:
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-1"}),
            json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again later."}}),
        ]) + "\n"
        diag = _classify_for(
            tmp_path,
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stdout_text=stdout,
        )
        assert diag is not None
        assert diag["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert diag["backend"] == "codex"
        assert diag["model"] == "gpt-5.4"
        assert diag["source"] == "protocol"
        assert diag["signal"] == "usage_limit"
        assert "usage limit" in diag["excerpt"].lower()

    def test_codex_stderr_http_429_and_insufficient_quota_classified(self, tmp_path: Path) -> None:
        diag = _classify_for(
            tmp_path,
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text="Error: HTTP 429 Too Many Requests (insufficient_quota): You exceeded your current quota.",
        )
        assert diag is not None
        assert diag["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert diag["source"] == "stderr"

    def test_claude_error_result_rate_limit_classified(self, tmp_path: Path) -> None:
        stdout = json.dumps({
            "type": "result",
            "is_error": True,
            "result": 'API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"Rate limit exceeded"}}',
        })
        diag = _classify_for(
            tmp_path,
            binding={"tool": "claude-code", "model": "claude-sonnet-4-6"},
            document={"status": "failed", "returncode": 1},
            stdout_text=stdout,
            mode="text-only",
        )
        assert diag is not None
        assert diag["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert diag["backend"] == "claude-code"
        assert diag["source"] == "protocol"

    def test_antigravity_resource_exhausted_result_classified(self, tmp_path: Path) -> None:
        stdout = "\n".join([
            json.dumps({"event": "init", "conversation_id": "c-1", "init": {"cwd": str(tmp_path / "workspace")}}),
            json.dumps({
                "event": "result",
                "conversation_id": "c-1",
                "result": {
                    "conversation_id": "c-1",
                    "status": "ERROR",
                    "error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded for model"},
                },
            }),
        ]) + "\n"
        diag = _classify_for(
            tmp_path,
            binding={"tool": "antigravity-cli", "model": "gemini-4-neon-high"},
            document={"status": "failed", "returncode": 1},
            stdout_text=stdout,
        )
        assert diag is not None
        assert diag["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert diag["backend"] == "antigravity-cli"
        assert diag["source"] == "protocol"

    def test_generic_nonzero_exit_not_misclassified(self, tmp_path: Path) -> None:
        diag = _classify_for(
            tmp_path,
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text="fatal: not a git repository; wrote 429 bytes before exit",
        )
        assert diag is None

    def test_timeout_missing_binary_policy_stop_and_succeeded_not_misclassified(self, tmp_path: Path) -> None:
        stderr = "You've hit your usage limit. HTTP 429 RESOURCE_EXHAUSTED"
        assert _classify_for(
            tmp_path / "t1",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "timed_out", "returncode": None, "timeout_reason": "wall_timeout"},
            stderr_text=stderr,
        ) is None
        assert _classify_for(
            tmp_path / "t2",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": None, "error": "FileNotFoundError"},
            stderr_text=stderr,
        ) is None
        assert _classify_for(
            tmp_path / "t3",
            binding={"tool": "antigravity-cli", "model": "gemini-4-neon-high"},
            document={"status": "failed", "returncode": 1},
            stderr_text=stderr,
            policy_stop=True,
        ) is None
        assert _classify_for(
            tmp_path / "t4",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "succeeded", "returncode": 0},
            stderr_text=stderr,
        ) is None

    def test_schema_validation_failure_and_agent_message_mentioning_quota_not_misclassified(self, tmp_path: Path) -> None:
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-2"}),
            json.dumps({
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": "The code handles You've hit your usage limit and HTTP 429 RESOURCE_EXHAUSTED.",
                },
            }),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
        ]) + "\n"
        assert _classify_for(
            tmp_path / "s1",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 0, "error": "Invalid structured agent result"},
            stdout_text=stdout,
            schema_validation_failed=True,
        ) is None
        assert _classify_for(
            tmp_path / "s2",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 0, "error": "Invalid structured agent result"},
            stdout_text=stdout,
            stderr_text="previous warning: You've hit your usage limit",
        ) is None

    def test_invoke_records_failure_kind_only_for_explicit_quota(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cwd = tmp_path / "repo"
        cwd.mkdir()
        schema = {
            "type": "object",
            "required": ["verdict"],
            "properties": {"verdict": {"type": "string"}},
            "additionalProperties": False,
        }

        def fake_run_quota(argv, run_cwd, output, timeout, stdin, env, **kwargs):
            output.mkdir(parents=True, exist_ok=True)
            (output / "stdout.txt").write_text(
                json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit"}}) + "\n",
                encoding="utf-8",
            )
            (output / "stderr.txt").write_text("", encoding="utf-8")
            return {"status": "failed", "returncode": 1, "stdout": str(output / "stdout.txt"), "stderr": str(output / "stderr.txt")}

        monkeypatch.setattr(agent_invocation.processes, "run", fake_run_quota)
        doc = agent_invocation.invoke(
            {"tool": "codex", "model": "gpt-5.4"},
            "reviewer",
            "Review",
            cwd,
            tmp_path / "run-quota",
            60.0,
            schema,
            mode="text-only",
        )
        assert doc["status"] == "failed"
        assert doc["failure_kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert doc["failure_diagnostic"]["backend"] == "codex"
        assert doc["failure_diagnostic"]["signal"] == "usage_limit"

        def fake_run_schema_fail(argv, run_cwd, output, timeout, stdin, env, **kwargs):
            output.mkdir(parents=True, exist_ok=True)
            protocol = output.with_name(output.name + ".protocol")
            (protocol / "result.json").write_text(
                json.dumps({"wrong_field": "You've hit your usage limit / 429 RESOURCE_EXHAUSTED"}),
                encoding="utf-8",
            )
            (output / "stdout.txt").write_text(
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 5}}) + "\n",
                encoding="utf-8",
            )
            (output / "stderr.txt").write_text("", encoding="utf-8")
            return {"status": "succeeded", "returncode": 0, "stdout": str(output / "stdout.txt"), "stderr": str(output / "stderr.txt")}

        monkeypatch.setattr(agent_invocation.processes, "run", fake_run_schema_fail)
        schema_doc = agent_invocation.invoke(
            {"tool": "codex", "model": "gpt-5.4"},
            "reviewer",
            "Review",
            cwd,
            tmp_path / "run-schema",
            60.0,
            schema,
            mode="text-only",
        )
        assert schema_doc["status"] == "failed"
        assert "failure_kind" not in schema_doc
        assert "failure_diagnostic" not in schema_doc


def _make_git_project(tmp_path: Path, name: str = "demo") -> tuple[State, Path]:
    repo = tmp_path / f"repo-{name}"
    init_git_repo(repo, {"app.py": "VALUE = 1\n"}, message="initial")
    state = State(tmp_path / f"state-{name}")
    projects.create(state, name, repo)
    return state, repo


def _import_agent_bundle(
    state: State,
    directory: Path,
    *,
    agent_id: str,
    role: str,
    backend: dict[str, Any],
    invocation_minimum: dict[str, Any] | None = None,
) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    instructions = f"Execute the {role} role concisely.\n"
    (directory / "instructions.md").write_text(instructions, encoding="utf-8")
    doc: dict[str, Any] = {
        "schema_version": 1,
        "id": agent_id,
        "version": "1.0.0",
        "description": f"Test {role} agent",
        "roles": [role],
        "specialties": [role],
        "backend": dict(backend),
        "resources": [
            {
                "id": "instructions",
                "kind": "instructions",
                "path": "instructions.md",
                "sha256": hashlib.sha256(instructions.encode("utf-8")).hexdigest(),
            }
        ],
    }
    if invocation_minimum is not None:
        doc["invocation_minimum"] = dict(invocation_minimum)
    (directory / "agent.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return agent_definitions.import_bundle(state, directory)


def _install_plan_review_workflow(
    state: State,
    tmp_path: Path,
    *,
    workflow_id: str = "quota-plan-review",
    include_reviewer: bool = True,
    invocation_minimum: dict[str, Any] | None = None,
) -> str:
    planner = _import_agent_bundle(
        state,
        tmp_path / f"agents-{workflow_id}" / "planner",
        agent_id=f"{workflow_id}-planner",
        role="planner",
        backend={"tool": "codex", "model": "gpt-5.4", "reasoning_effort": "high"},
    )
    nodes: list[dict[str, Any]] = [
        {**workflow_support.leaf("plan", workflow_support.ref(planner, "agent")), "role": "planner"},
    ]
    if include_reviewer:
        reviewer = _import_agent_bundle(
            state,
            tmp_path / f"agents-{workflow_id}" / "reviewer",
            agent_id=f"{workflow_id}-reviewer",
            role="reviewer",
            backend={"tool": "codex", "model": "gpt-5.4", "reasoning_effort": "xhigh"},
            invocation_minimum=invocation_minimum,
        )
        nodes.append(
            {
                **workflow_support.leaf("review", workflow_support.ref(reviewer, "agent")),
                "role": "reviewer",
                "depends_on": ["plan"],
                "review_requirement": "required",
            }
        )
    wf_doc = workflow_support.definition(workflow_id, nodes)
    workflow_definitions.import_bundle(state, workflow_support.write_bundle(tmp_path / f"wf-{workflow_id}", wf_doc))
    return workflow_id


def _base_config(project: str, workflow: str, *, auto_accept: bool = True) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "project": project,
        "workflow": workflow,
        "mode": "text-only",
        "goal": "Verify quota pause and review provenance",
        "checkpoints": {"final_accept": {"mode": "auto" if auto_accept else "human", "when": "after"}},
        "budget": {"wall_seconds": 300, "max_rounds": 2, "max_concurrency": 1},
    }


def _quota_failure_doc(backend: str = "codex", model: str | None = "gpt-5.4") -> dict[str, Any]:
    return {
        "status": "failed",
        "error": f"Provider quota exhausted ({backend}, usage_limit): You've hit your usage limit",
        "failure_kind": PROVIDER_QUOTA_EXHAUSTED,
        "failure_diagnostic": {
            "kind": PROVIDER_QUOTA_EXHAUSTED,
            "backend": backend,
            "model": model,
            "signal": "usage_limit",
            "source": "protocol",
            "excerpt": "You've hit your usage limit. Try again later.",
        },
    }


class TestQuotaPauseAndFallbackDecisions:
    def test_quota_pause_same_backend_retry_and_provenance(self, tmp_path: Path) -> None:
        state, _ = _make_git_project(tmp_path, "retry-same")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="quota-same")
        seen_routes: list[tuple[str, str | None, str | None]] = []
        review_calls = {"count": 0}

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            path = req["leaf"]["path"]
            routing = req["routing"]
            seen_routes.append((path, routing.get("backend"), routing.get("model")))
            if path == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan ready"}}
            review_calls["count"] += 1
            if review_calls["count"] == 1:
                return _quota_failure_doc("codex", "gpt-5.4")
            return {"status": "succeeded", "result": {"summary": "Looks good", "verdict": "approve"}}

        paused = engine.start_run(
            state,
            raw_config=_base_config("retry-same", workflow),
            options=StartOptions(leaf_runner=runner),
        )
        assert paused["status"] == "awaiting_decision"
        pending = paused["pending_decision"]
        assert pending is not None
        assert pending["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert pending["node"] == "root/review"
        assert pending["exhausted_backend"] == "codex"
        assert pending["exhausted_model"] == "gpt-5.4"
        assert pending["options"] == ["retry", "abort"]
        events = engine.read_run_events(state, paused["run_id"])["events"]
        assert any(ev["event"] == "run_quota_paused" for ev in events)
        assert review_calls["count"] == 1

        completed = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                note="Quota reset",
                leaf_runner=runner,
            ),
        )
        assert completed["status"] == "completed"
        assert seen_routes[-1] == ("root/review", "codex", "gpt-5.4")
        prov = completed["acceptance_report"]["review_provenance"]
        assert prov == [{
            "node": "root/review",
            "declared_backend": "codex",
            "declared_model": "gpt-5.4",
            "requested_effort": None,
            "declared_effort": "xhigh",
            "effective_effort": 'xhigh',
            "effective_backend": "codex",
            "effective_model": "gpt-5.4",
            "substituted": False,
            "fallback_decision_id": None,
            "fallback_reason": None,
        }]

    @pytest.mark.parametrize("change", ["drop", "extend"])
    def test_quota_fallback_requires_admitted_allowlist(self, tmp_path, change):
        state, _ = _make_git_project(tmp_path)
        workflow = _install_plan_review_workflow(state, tmp_path)
        config = {**_base_config("demo", workflow), "routing": {"allowed_backends": [" codex ", "codex"]}}
        calls = []

        def runner(req):
            calls.append(req["leaf"]["path"])
            if calls[-1] == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan ready"}}
            return _quota_failure_doc()

        paused = engine.start_run(state, raw_config=config, options=StartOptions(leaf_runner=runner))
        assert paused["status"] == "awaiting_decision"
        assert paused["config"]["routing"]["allowed_backends"] == ["codex"]
        options = DecisionOptions(expected_decision_id=paused["pending_decision"]["decision_id"],
                                  fallback_backend="claude-code", leaf_runner=runner)
        with pytest.raises(ValueError, match=r"claude-code blocked by routing\.allowed_backends"):
            engine.decide_run(state, paused["run_id"], "retry", options)

        def tamper(document):
            routing = document["config"]["routing"]
            if change == "drop":
                del routing["allowed_backends"]
            else:
                routing["allowed_backends"].append("claude-code")

        persistence.mutate_run(state, paused["run_id"], tamper)
        with pytest.raises(ValueError, match="leaf bindings differ from the original admission"):
            engine.decide_run(state, paused["run_id"], "retry", options)
        assert calls == ["root/plan", "root/review"]

    def test_quota_pause_approved_fallback_backend_and_immutability(self, tmp_path: Path) -> None:
        state, _ = _make_git_project(tmp_path, "fallback-ok")
        workflow = _install_plan_review_workflow(
            state,
            tmp_path,
            workflow_id="quota-fallback",
            invocation_minimum={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
        )
        dispatched: list[dict[str, Any]] = []

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            path = req["leaf"]["path"]
            dispatched.append({"path": path, "routing": dict(req["routing"])})
            if path == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan ready"}}
            if req["routing"].get("backend") == "codex":
                return _quota_failure_doc("codex", "gpt-5.4")
            return {"status": "succeeded", "result": {"summary": "Approved on fallback", "verdict": "approve"}}

        paused = engine.start_run(
            state,
            raw_config=_base_config("fallback-ok", workflow),
            options=StartOptions(leaf_runner=runner),
        )
        assert paused["status"] == "awaiting_decision"
        pending = paused["pending_decision"]
        assert pending["kind"] == PROVIDER_QUOTA_EXHAUSTED

        run_dir = state.root / "autopilot" / "runs" / paused["run_id"]
        pins_before = _provenance.read_admitted_leaf_bindings(run_dir, paused)

        completed = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                note="Use Claude Sonnet during Codex quota reset",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
                leaf_runner=runner,
            ),
        )
        assert completed["status"] == "completed"
        assert _provenance.read_admitted_leaf_bindings(run_dir, paused) == pins_before
        fallback_dispatch = dispatched[-1]
        assert fallback_dispatch["path"] == "root/review"
        assert fallback_dispatch["routing"]["backend"] == "claude-code"
        assert fallback_dispatch["routing"]["model"] == "claude-sonnet-4-6"
        assert fallback_dispatch["routing"]["allow_provider_switch"] is True
        prov = completed["acceptance_report"]["review_provenance"]
        assert prov == [{
            "node": "root/review",
            "declared_backend": "codex",
            "declared_model": "gpt-5.4",
            "requested_effort": None,
            "declared_effort": "xhigh",
            "effective_effort": 'xhigh',
            "effective_backend": "claude-code",
            "effective_model": "claude-sonnet-4-6",
            "substituted": True,
            "fallback_decision_id": pending["decision_id"],
            "fallback_reason": "provider_quota_exhausted: Use Claude Sonnet during Codex quota reset",
        }]
        events = engine.read_run_events(state, paused["run_id"])["events"]
        assert any(ev["event"] == "provider_fallback_approved" for ev in events)

        # Idempotent replay with identical parameters succeeds; mismatched fallback raises conflict.
        replayed = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                note="Use Claude Sonnet during Codex quota reset",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
                auto_advance=False,
            ),
        )
        assert replayed["status"] == "completed"
        with pytest.raises(AutopilotConflictError, match="Conflicting request"):
            engine.decide_run(
                state,
                paused["run_id"],
                "retry",
                DecisionOptions(
                    expected_decision_id=pending["decision_id"],
                    note="Use Claude Sonnet during Codex quota reset",
                    fallback_backend="codex",
                    fallback_model="gpt-5.4",
                    auto_advance=False,
                ),
            )

    def test_quota_pause_abort(self, tmp_path: Path) -> None:
        state, _ = _make_git_project(tmp_path, "quota-abort")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="quota-abort")

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            if req["leaf"]["path"] == "root/plan":
                return _quota_failure_doc("codex", "gpt-5.4")
            return {"status": "succeeded", "result": {"summary": "unused", "verdict": "approve"}}

        paused = engine.start_run(
            state,
            raw_config=_base_config("quota-abort", workflow),
            options=StartOptions(leaf_runner=runner),
        )
        assert paused["status"] == "awaiting_decision"
        aborted = engine.decide_run(
            state,
            paused["run_id"],
            "abort",
            DecisionOptions(expected_decision_id=paused["pending_decision"]["decision_id"], note="Wait for tomorrow"),
        )
        assert aborted["status"] == "aborted"
        assert aborted["stop_reason"] == "Wait for tomorrow"

    def test_fail_closed_fallback_validation_and_action_guards(self, tmp_path: Path) -> None:
        state, _ = _make_git_project(tmp_path, "fail-closed")
        workflow = _install_plan_review_workflow(
            state,
            tmp_path,
            workflow_id="quota-guards",
            invocation_minimum={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
        )

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            if req["leaf"]["path"] == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan ready"}}
            return _quota_failure_doc("codex", "gpt-5.4")

        paused = engine.start_run(
            state,
            raw_config=_base_config("fail-closed", workflow),
            options=StartOptions(leaf_runner=runner),
        )
        decision_id = paused["pending_decision"]["decision_id"]

        # Non-retry actions cannot take fallback_backend; fallback_model requires fallback_backend.
        with pytest.raises(ValueError, match="only supported with action='retry'"):
            engine.decide_run(
                state,
                paused["run_id"],
                "abort",
                DecisionOptions(expected_decision_id=decision_id, fallback_backend="claude-code"),
            )
        with pytest.raises(ValueError, match="requires --fallback-backend"):
            engine.decide_run(
                state,
                paused["run_id"],
                "retry",
                DecisionOptions(expected_decision_id=decision_id, fallback_model="claude-sonnet-4-6"),
            )
        # Non-retry/abort actions rejected on provider_quota_exhausted checkpoint.
        with pytest.raises(ValueError, match="provider_quota_exhausted"):
            engine.decide_run(
                state,
                paused["run_id"],
                "approve",
                DecisionOptions(expected_decision_id=decision_id),
            )
        # Unknown backend rejected.
        with pytest.raises(ValueError, match="Unknown or unsupported fallback backend"):
            engine.decide_run(
                state,
                paused["run_id"],
                "retry",
                DecisionOptions(expected_decision_id=decision_id, fallback_backend="nonexistent-cli"),
            )
        # Mode-incompatible backend (command does not support text-only) rejected.
        with pytest.raises(ValueError, match="does not support text-only"):
            engine.decide_run(
                state,
                paused["run_id"],
                "retry",
                DecisionOptions(expected_decision_id=decision_id, fallback_backend="command"),
            )
        # Below-floor fixed Antigravity model slug rejected on xhigh minimum (strict match on both platforms).
        with pytest.raises(ValueError, match="requires effort at least xhigh"):
            engine.decide_run(
                state,
                paused["run_id"],
                "retry",
                DecisionOptions(
                    expected_decision_id=decision_id,
                    fallback_backend="antigravity-cli",
                    fallback_model="gemini-4-neon-low",
                ),
            )

        # Retry action rejected on non-quota checkpoints (e.g. human final_acceptance).
        def ok_runner(req: dict[str, Any]) -> dict[str, Any]:
            if req["leaf"]["path"] == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan"}}
            return {"status": "succeeded", "result": {"summary": "OK", "verdict": "approve"}}

        final_paused = engine.start_run(
            state,
            raw_config=_base_config("fail-closed", workflow, auto_accept=False),
            options=StartOptions(leaf_runner=ok_runner),
        )
        assert final_paused["status"] == "awaiting_acceptance"
        with pytest.raises(ValueError, match="only supported on provider_quota_exhausted"):
            engine.decide_run(
                state,
                final_paused["run_id"],
                "retry",
                DecisionOptions(expected_decision_id=final_paused["pending_decision"]["decision_id"]),
            )
        with pytest.raises(ValueError, match="only supported with action='retry'"):
            engine.decide_run(
                state,
                final_paused["run_id"],
                "approve",
                DecisionOptions(
                    expected_decision_id=final_paused["pending_decision"]["decision_id"],
                    fallback_backend="claude-code",
                ),
            )

    def test_zero_reviewer_workflow_emits_empty_review_provenance(self, tmp_path: Path) -> None:
        state, _ = _make_git_project(tmp_path, "no-review")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="plan-only", include_reviewer=False)

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            return {"status": "succeeded", "result": {"summary": "Plan done"}}

        done = engine.start_run(
            state,
            raw_config=_base_config("no-review", workflow, auto_accept=True),
            options=StartOptions(leaf_runner=runner),
        )
        assert done["status"] == "completed"
        assert done["acceptance_report"]["review_provenance"] == []


def _install_native_mock_processes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_codex_reviewer_with_quota: bool = True,
    transport: bool = False,
    unmetered: str = "",
) -> list[dict[str, Any]]:
    """Mock processes.run so full native invocation -> SQLite -> receipts -> handoff runs portably on Linux & Win32."""
    calls: list[dict[str, Any]] = []

    def fake_run(argv, cwd, output, timeout, stdin, env, **kwargs):
        output.mkdir(parents=True, exist_ok=True)
        executable = Path(argv[0]).name
        target_leaf = next(
            (line.split()[2] for line in stdin.splitlines() if line.startswith("Target Leaf: ")),
            "",
        )
        calls.append({"executable": executable, "argv": list(argv), "target_leaf": target_leaf})
        if executable == "codex" and target_leaf == "root/review" and (fail_codex_reviewer_with_quota or (transport and len(calls) == 2)):
            (output / "stdout.txt").write_text(
                json.dumps({"type": "thread.started", "thread_id": "thr-quota"}) + "\n"
                + json.dumps({
                    "type": "turn.failed",
                    "usage": {} if unmetered == "failed" else {"input_tokens": 31, "cached_input_tokens": 7, "output_tokens": 9},
                    "error": {"message": "SSE EOF" if transport else "You've hit your usage limit. Try again in 3 hours."},
                }) + "\n",
                encoding="utf-8",
            )
            (output / "stderr.txt").write_text("", encoding="utf-8")
            return {
                "status": "failed",
                "returncode": 1,
                "stdout": str(output / "stdout.txt"),
                "stderr": str(output / "stderr.txt"),
            }
        if executable == "codex":
            result_payload = {
                "summary": "Plan ready" if target_leaf == "root/plan" else "Codex review approved",
                **({"decision": "approve"} if target_leaf == "root/review" else {}),
                "artifacts": {"response": "Verified structured response"},
            }
            out_file = Path(argv[argv.index("--output-last-message") + 1])
            out_file.write_text(json.dumps(result_payload), encoding="utf-8")
            (output / "stdout.txt").write_text(
                json.dumps({"type": "thread.started", "thread_id": "thr-ok"}) + "\n"
                + json.dumps({"type": "turn.started"}) + "\n"
                + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 120, "output_tokens": 45}}) + "\n",
                encoding="utf-8",
            )
            (output / "stderr.txt").write_text("", encoding="utf-8")
            return {
                "status": "succeeded",
                "returncode": 0,
                "stdout": str(output / "stdout.txt"),
                "stderr": str(output / "stderr.txt"),
            }
        if executable == "claude":
            result_payload = {
                "summary": "Independent fallback review approved",
                "decision": "approve",
                "artifacts": {"response": "Verified fallback review response"},
            }
            (output / "stdout.txt").write_text(
                json.dumps({
                    "type": "result",
                    "is_error": False,
                    "structured_output": result_payload,
                    "usage": {} if unmetered == "success" else {"input_tokens": 90, "output_tokens": 40, "total_tokens": 130},
                }) + "\n",
                encoding="utf-8",
            )
            (output / "stderr.txt").write_text("", encoding="utf-8")
            return {
                "status": "succeeded",
                "returncode": 0,
                "stdout": str(output / "stdout.txt"),
                "stderr": str(output / "stderr.txt"),
            }
        raise AssertionError(f"Unexpected executable invoked in test: {executable!r}")

    monkeypatch.setattr(agent_invocation.processes, "run", fake_run)
    return calls


def test_transport_retry_keeps_deadline_and_metering_before_after_gate(tmp_path, monkeypatch):
    state, _ = _make_git_project(tmp_path, "retry-demo")
    workflow = _install_plan_review_workflow(state, tmp_path)
    config = _base_config("retry-demo", workflow)
    config["checkpoints"]["review"] = {"mode": "human", "when": "after"}
    calls = _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=False, transport=True)
    paused = engine.start_run(state, raw_config=config)
    assert [c["target_leaf"] for c in calls] == ["root/plan", "root/review", "root/review"], paused.get("stop_reason")
    node = paused["node_states"]["root/review"]
    assert node["status"] == "completed" and node["last_run_id"] and node["attempts"] == 2
    assert paused["pending_decision"]["phase"] == "after"
    done = engine.decide_run(state, paused["run_id"], "approve")
    assert done["status"] == "completed"
    directory = _store.run_dir(state, done["run_id"])
    events = persistence.events(directory)
    first, second = [e["details"] for e in events if e["event"] == "leaf_dispatched" and e["details"]["node"] == "root/review"]
    assert first["timeout_grant"] == second["timeout_grant"] == node["timeout_grant"]
    digest = workflow_definitions.inspect_manifest(directory / "manifest")["manifest"]["root"]["digest"]
    observed = observer_input.read(state, "retry-demo", done["run_id"], digest)
    assert observed["tokens"] == 370
    assert observed["failed_attempts"][first["agent_run_id"]]["tokens"] == 40
    assert observed["attempts"][second["agent_run_id"]]["usage"]["normalized_tokens"]["normalized_total"] == 165
    second["timeout_grant"]["deadline_epoch"] += 1
    with pytest.raises(ValueError, match="extended original deadline"):
        observer_input._retry_costs(state, directory, done, done["leaves"], events)


class TestNativeQuotaProvenanceAndTamperResistance:
    @pytest.mark.parametrize("unmetered", ["", "failed", "success"])
    def test_native_end_to_end_quota_pause_fallback_handoff_and_tamper_checks(
        self, unmetered,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "native-e2e")
        workflow = _install_plan_review_workflow(
            state,
            tmp_path,
            workflow_id="native-quota",
            invocation_minimum={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
        )
        calls = _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=True, unmetered=unmetered)

        paused = engine.start_run(
            state,
            raw_config=_base_config("native-e2e", workflow, auto_accept=False),
        )
        assert paused["status"] == "awaiting_decision"
        pending = paused["pending_decision"]
        assert pending is not None
        assert pending["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert pending["exhausted_backend"] == "codex"
        assert pending["exhausted_model"] == "gpt-5.4"
        assert [c["executable"] for c in calls] == ["codex", "codex"]

        awaiting_acc = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                note="Codex quota hit; approve Claude fallback",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
            ),
        )
        assert awaiting_acc["status"] == "awaiting_acceptance"
        assert [c["executable"] for c in calls] == ["codex", "codex", "claude"]
        expected_prov = [{
            "node": "root/review",
            "declared_backend": "codex",
            "declared_model": "gpt-5.4",
            "requested_effort": None,
            "declared_effort": "xhigh",
            "effective_effort": 'xhigh',
            "effective_backend": "claude-code",
            "effective_model": "claude-sonnet-4-6",
            "substituted": True,
            "fallback_decision_id": pending["decision_id"],
            "fallback_reason": "provider_quota_exhausted: Codex quota hit; approve Claude fallback",
        }]
        assert awaiting_acc["acceptance_report"]["review_provenance"] == expected_prov

        completed = engine.decide_run(
            state,
            paused["run_id"],
            "approve",
            DecisionOptions(expected_decision_id=awaiting_acc["pending_decision"]["decision_id"], note="Accept"),
        )
        assert completed["status"] == "completed"
        assert completed["acceptance_report"]["review_provenance"] == expected_prov

        # Handoff export & inspect preserve and verify review_provenance.
        exported = handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")
        assert exported["acceptance"]["review_provenance"] == expected_prov
        actual, = exported["acceptance"]["review_provenance"]
        assert _provenance.achieved_rotation({"effective_model": "gpt-5.4"}, actual)
        assert not _provenance.achieved_rotation({"effective_model": "claude-opus-4-6"}, actual)
        assert handoff.inspect_handoff(state, completed["run_id"], exported["handoff_id"]) == exported

        # Observer readback verifies quota retry + fallback events cleanly.
        run_dir = state.root / "autopilot" / "runs" / completed["run_id"]
        checked_manifest = workflow_definitions.inspect_manifest(run_dir / "manifest")
        observed = observer_input.read(
            state,
            "native-e2e",
            completed["run_id"],
            checked_manifest["manifest"]["root"]["digest"],
        )
        assert observed["run"] == completed["run_id"]

        assert observed["tokens"] == (None if unmetered else 335)
        failed_id, = observed["failed_attempts"]
        failed = observed["failed_attempts"][failed_id]
        assert failed["tokens"] == (None if unmetered == "failed" else 40)
        if unmetered != "failed":
            assert failed["usage"]["normalized_tokens"]["uncached_input_tokens"] == 24
        for attempt, record in {**observed["attempts"], **observed["failed_attempts"]}.items():
            assert record["usage"]["attempt_id"] == attempt
            raw = (state.root / "runs" / attempt / "stdout.txt").read_bytes()
            assert record["usage"]["source_sha256"] == hashlib.sha256(raw).hexdigest()
        if unmetered:
            return

        # Tamper 1: stripping review_provenance from acceptance_report fails closed in handoff.
        original_state_bytes = persistence.document(run_dir)
        persistence.mutate_run(state, completed["run_id"], lambda doc: doc["acceptance_report"].pop("review_provenance"))
        with pytest.raises(ValueError, match="missing mandatory review_provenance"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")

        # Tamper 2: lying about substituted=False in acceptance_report fails closed in handoff.
        persistence.replace_document(run_dir, original_state_bytes)
        persistence.mutate_run(
            state,
            completed["run_id"],
            lambda doc: doc["acceptance_report"]["review_provenance"][0].update(substituted=False),
        )
        with pytest.raises(ValueError, match="acceptance_report.review_provenance contradicts"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")

        # Tamper 3: removing committed fallback decision from decision_history fails closed on receipt verification.
        persistence.replace_document(run_dir, original_state_bytes)
        persistence.mutate_run(
            state,
            completed["run_id"],
            lambda doc: (
                doc.pop("leaf_backend_overrides", None),
                doc["decision_history"].__setitem__(
                    slice(None),
                    [d for d in doc["decision_history"] if d.get("action") != "retry"],
                ),
            ),
        )
        with pytest.raises(ValueError, match="absent from Autopilot run state"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")

        # Tamper 4: even if the event log is also stripped of the fallback event, unauthorized substitution fails closed.
        orig_events = persistence.events(run_dir)
        persistence.replace_events(run_dir, [ev for ev in persistence.events(run_dir) if ev.get("decision_id") != pending["decision_id"]])

        with pytest.raises(ValueError, match="without an authorized operator fallback decision"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")
        _, tampered_run = _store.load_run_state(state, completed["run_id"])
        report = _acceptance.build_acceptance_report(ExecContext(state, run_dir), tampered_run, tampered_run["leaves"])
        review_row = next(r for r in report["leaf_results"] if r["node"] == "root/review")
        assert review_row["status"] == "unverified"
        assert "without an authorized operator fallback decision" in review_row["summary"]
        assert report["all_reviews_approved"] is False
        persistence.replace_events(run_dir, orig_events)

    def test_tampered_override_without_committed_decision_fails_closed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "tamper-override")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="tamper-ov")
        _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=False)

        completed = engine.start_run(
            state,
            raw_config=_base_config("tamper-override", workflow, auto_accept=True),
        )
        assert completed["status"] == "completed"
        run_dir = state.root / "autopilot" / "runs" / completed["run_id"]
        persistence.mutate_run(
            state,
            completed["run_id"],
            lambda doc: doc.__setitem__(
                "leaf_backend_overrides",
                {
                    "root/review": {
                        "decision_id": "forged1234567890",
                        "round": 1,
                        "binding": {"tool": "claude-code", "model": "claude-sonnet-4-6"},
                        "backend": "claude-code",
                        "model": "claude-sonnet-4-6",
                        "mode": "text-only",
                        "reason": "forged",
                    }
                },
            ),
        )
        _, tampered = _store.load_run_state(state, completed["run_id"])
        with pytest.raises(ValueError, match="lacks a matching committed operator fallback decision"):
            _provenance.verified_leaf_fallback_decision(tampered, "root/review", target_round=1)
        with pytest.raises(_agent_receipts.ReceiptVerificationError, match="lacks a matching committed operator fallback decision"):
            _agent_receipts.verify_agent_leaf(
                state,
                tampered,
                next(leaf for leaf in tampered["leaves"] if leaf["path"] == "root/review"),
            )
        report = _acceptance.build_acceptance_report(ExecContext(state, run_dir), tampered, tampered["leaves"])
        review_row = next(r for r in report["leaf_results"] if r["node"] == "root/review")
        assert review_row["status"] == "unverified"


class TestQuotaDecisionCliAndHttp:
    def test_cli_decide_retry_with_fallback_backend(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        state, _ = _make_git_project(tmp_path, "cli-quota")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="cli-quota")

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            if req["leaf"]["path"] == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan done"}}
            return _quota_failure_doc("codex", "gpt-5.4")

        paused = engine.start_run(
            state,
            raw_config=_base_config("cli-quota", workflow),
            options=StartOptions(leaf_runner=runner),
        )
        decision_id = paused["pending_decision"]["decision_id"]

        rc = ergora_cli.main([
            "--home",
            str(state.root),
            "run",
            "decide",
            paused["run_id"],
            "retry",
            "--decision-id",
            decision_id,
            "--fallback-backend",
            "claude-code",
            "--fallback-model",
            "claude-sonnet-4-6",
            "--note",
            "Approved via CLI",
            "--no-advance",
        ])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "running"
        override = payload["leaf_backend_overrides"]["root/review"]
        assert override["backend"] == "claude-code"
        assert override["model"] == "claude-sonnet-4-6"
        assert override["decision_id"] == decision_id

    def test_http_decide_retry_with_fallback_backend_and_conflict(self, tmp_path: Path) -> None:
        fastapi = pytest.importorskip("fastapi")
        del fastapi
        from fastapi.testclient import TestClient

        from ergora.interfaces.http.web import create_app

        state, _ = _make_git_project(tmp_path, "http-quota")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="http-quota")

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            if req["leaf"]["path"] == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan done"}}
            return _quota_failure_doc("codex", "gpt-5.4")

        paused = engine.start_run(
            state,
            raw_config=_base_config("http-quota", workflow),
            options=StartOptions(leaf_runner=runner),
        )
        decision_id = paused["pending_decision"]["decision_id"]

        headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
        client = TestClient(create_app(state.root), base_url="http://127.0.0.1:8977", headers=headers)
        bad = client.post(
            f"/api/autopilot/runs/{paused['run_id']}/decide",
            json={
                "action": "retry",
                "decision_id": decision_id,
                "fallback_backend": "command",
                "advance": False,
            },
        )
        assert bad.status_code == 400
        assert "does not support text-only" in bad.json()["error"]

        ok = client.post(
            f"/api/autopilot/runs/{paused['run_id']}/decide",
            json={
                "action": "retry",
                "decision_id": decision_id,
                "fallback_backend": "claude-code",
                "fallback_model": "claude-sonnet-4-6",
                "note": "Approved via HTTP",
                "advance": False,
            },
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["status"] == "running"
        assert body["leaf_backend_overrides"]["root/review"]["backend"] == "claude-code"
        assert body["leaf_backend_overrides"]["root/review"]["model"] == "claude-sonnet-4-6"

        conflict = client.post(
            f"/api/autopilot/runs/{paused['run_id']}/decide",
            json={
                "action": "retry",
                "decision_id": decision_id,
                "fallback_backend": "codex",
                "fallback_model": "gpt-5.4",
                "note": "Approved via HTTP",
                "advance": False,
            },
        )
        assert conflict.status_code == 409

    def test_parallel_reviewers_fallback_scoped_to_paused_leaf_only(self, tmp_path: Path) -> None:
        state, _ = _make_git_project(tmp_path, "parallel-quota")
        rev_a = _import_agent_bundle(
            state,
            tmp_path / "agents-par" / "rev-a",
            agent_id="par-rev-a",
            role="reviewer",
            backend={"tool": "codex", "model": "gpt-5.4", "reasoning_effort": "high"},
        )
        rev_b = _import_agent_bundle(
            state,
            tmp_path / "agents-par" / "rev-b",
            agent_id="par-rev-b",
            role="reviewer",
            backend={"tool": "codex", "model": "gpt-5.4", "reasoning_effort": "high"},
        )
        wf_doc = workflow_support.definition(
            "par-reviewers",
            [
                {**workflow_support.leaf("rev-a", workflow_support.ref(rev_a, "agent")), "review_requirement": "required"},
                {**workflow_support.leaf("rev-b", workflow_support.ref(rev_b, "agent")), "review_requirement": "required"},
            ],
        )
        workflow_definitions.import_bundle(state, workflow_support.write_bundle(tmp_path / "wf-par", wf_doc))
        seen: list[tuple[str, str | None, str | None]] = []

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            path = req["leaf"]["path"]
            routing = req["routing"]
            seen.append((path, routing.get("backend"), routing.get("model")))
            if path == "root/rev-a" and routing.get("backend") == "codex":
                return _quota_failure_doc("codex", "gpt-5.4")
            return {"status": "succeeded", "result": {"summary": f"{path} approved", "verdict": "approve"}}

        cfg = _base_config("parallel-quota", "par-reviewers", auto_accept=True)
        cfg["budget"]["max_concurrency"] = 2
        paused = engine.start_run(state, raw_config=cfg, options=StartOptions(leaf_runner=runner))
        assert paused["status"] == "awaiting_decision"
        pending = paused["pending_decision"]
        assert pending["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert pending["node"] == "root/rev-a"

        completed = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                note="Fallback rev-a only",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
                leaf_runner=runner,
            ),
        )
        assert completed["status"] == "completed"
        assert ("root/rev-a", "codex", "gpt-5.4") in seen
        assert ("root/rev-a", "claude-code", "claude-sonnet-4-6") in seen
        assert [row for row in seen if row[0] == "root/rev-b"] == [("root/rev-b", "codex", "gpt-5.4")]
        prov_by_node = {row["node"]: row for row in completed["acceptance_report"]["review_provenance"]}
        assert prov_by_node["root/rev-a"] == {
            "node": "root/rev-a",
            "declared_backend": "codex",
            "declared_model": "gpt-5.4",
            "requested_effort": None,
            "declared_effort": "high",
            "effective_effort": None,
            "effective_backend": "claude-code",
            "effective_model": "claude-sonnet-4-6",
            "substituted": True,
            "fallback_decision_id": pending["decision_id"],
            "fallback_reason": "provider_quota_exhausted: Fallback rev-a only",
        }
        assert prov_by_node["root/rev-b"] == {
            "node": "root/rev-b",
            "declared_backend": "codex",
            "declared_model": "gpt-5.4",
            "requested_effort": None,
            "declared_effort": "high",
            "effective_effort": 'high',
            "effective_backend": "codex",
            "effective_model": "gpt-5.4",
            "substituted": False,
            "fallback_decision_id": None,
            "fallback_reason": None,
        }

    def test_tampered_handoff_review_provenance_rejected_by_inspect_handoff(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "ho-tamper")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="ho-tamper")
        _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=False)
        done = engine.start_run(state, raw_config=_base_config("ho-tamper", workflow, auto_accept=True))
        assert done["status"] == "completed"
        exported = handoff.export_execution_handoff(state, done["run_id"], kind="development-work")
        ho_path = Path(exported["path"])
        for damage in ("missing", "empty", "substituted"):
            doc = json.loads(json.dumps(exported))
            doc.pop("path")
            acceptance = doc["acceptance"]
            if damage == "missing":
                del acceptance["review_provenance"]
            elif damage == "empty":
                acceptance["review_provenance"] = []
            else:
                acceptance["review_provenance"][0]["substituted"] = True
            body = {k: v for k, v in doc.items() if k != "handoff_sha256"}
            doc["handoff_sha256"] = canonical_sha256(body)
            ho_path.write_bytes(canonical_json_bytes(doc) + b"\n")
            with pytest.raises(ValueError, match="contradicts verified acceptance"):
                handoff.inspect_handoff(state, done["run_id"], exported["handoff_id"])

    def test_sqlite_tampered_missing_or_swapped_binding_fails_closed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "sqlite-tamper")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="sqlite-tamper")
        _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=False)
        done = engine.start_run(state, raw_config=_base_config("sqlite-tamper", workflow, auto_accept=True))
        assert done["status"] == "completed"
        review_run_id = done["node_states"]["root/review"]["last_run_id"]
        with state.connect() as db:
            row = db.execute("SELECT document FROM agent_runs WHERE id=?", (review_run_id,)).fetchone()
            assert row is not None
            orig_doc = json.loads(row[0])
            swapped = {**orig_doc, "binding": {"tool": "claude-code", "model": "claude-sonnet-4-6"}}
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(swapped), review_run_id))
            db.commit()
        with pytest.raises(ValueError, match="sealed adapter telemetry is corrupt or contradicts recorded backend"):
            handoff.export_execution_handoff(state, done["run_id"], kind="development-work")

        # Layer 2: stripping SQLite telemetry & stage_timing while stage-timing.json stays on disk fails closed.
        proto_dir = state.root / "runs" / f"{review_run_id}.protocol"
        (proto_dir / "telemetry.json").unlink(missing_ok=True)
        with state.connect() as db:
            stripped_swapped = {
                key: value
                for key, value in swapped.items()
                if key not in {"telemetry", "telemetry_sha256", "stage_timing", "stage_timing_sha256"}
            }
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(stripped_swapped), review_run_id))
            db.commit()
        with pytest.raises(ValueError, match="stage-timing.json exists on disk"):
            handoff.export_execution_handoff(state, done["run_id"], kind="development-work")

        # Layer 3: even if stage-timing.json is also unlinked, a pinned run requires intact backend evidence.
        (state.root / "runs" / review_run_id / "stage-timing.json").unlink(missing_ok=True)
        with pytest.raises(ValueError, match="pinned run receipt lacks verified backend telemetry or stage_timing"):
            handoff.export_execution_handoff(state, done["run_id"], kind="development-work")

        # Layer 4: direct provenance verification still fails closed on unauthorized swap or missing backend.
        run_dir = state.root / "autopilot" / "runs" / done["run_id"]
        with pytest.raises(ValueError, match="without an authorized operator fallback decision"):
            _provenance.build_leaf_provenance_entry(
                run_dir, done, "root/review", ("claude-code", "claude-sonnet-4-6", None), target_round=1,
            )
        with pytest.raises(ValueError, match="missing effective backend identity"):
            _provenance.build_leaf_provenance_entry(
                run_dir, done, "root/review", (None, None, None), target_round=1,
            )

    def test_claude_exit_zero_is_error_rate_limit_classified_in_invoke(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cwd = tmp_path / "repo"
        cwd.mkdir()
        schema = {
            "type": "object",
            "required": ["verdict"],
            "properties": {"verdict": {"type": "string"}},
            "additionalProperties": False,
        }

        def fake_claude_zero_error(argv, run_cwd, output, timeout, stdin, env, **kwargs):
            output.mkdir(parents=True, exist_ok=True)
            (output / "stdout.txt").write_text(
                json.dumps({
                    "type": "result",
                    "is_error": True,
                    "result": "API Error: 429 rate_limit_exceeded",
                }) + "\n",
                encoding="utf-8",
            )
            (output / "stderr.txt").write_text("", encoding="utf-8")
            return {
                "status": "succeeded",
                "returncode": 0,
                "stdout": str(output / "stdout.txt"),
                "stderr": str(output / "stderr.txt"),
            }

        monkeypatch.setattr(agent_invocation.processes, "run", fake_claude_zero_error)
        doc = agent_invocation.invoke(
            {"tool": "claude-code", "model": "claude-sonnet-4-6"},
            "reviewer",
            "Review",
            cwd,
            tmp_path / "claude-quota",
            60.0,
            schema,
            mode="text-only",
        )
        assert doc["status"] == "failed"
        assert doc["failure_kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert doc["failure_diagnostic"]["backend"] == "claude-code"
        assert doc["failure_diagnostic"]["source"] == "protocol"


class TestAdversarialReviewRegressions:
    def test_p0_sqlite_binding_rollback_after_fallback_fails_closed_at_every_layer(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "p0-rollback")
        workflow = _install_plan_review_workflow(
            state,
            tmp_path,
            workflow_id="p0-rollback",
            invocation_minimum={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
        )
        _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=True)

        paused = engine.start_run(
            state,
            raw_config=_base_config("p0-rollback", workflow, auto_accept=False),
        )
        assert paused["status"] == "awaiting_decision"
        pending = paused["pending_decision"]
        assert pending["kind"] == PROVIDER_QUOTA_EXHAUSTED

        awaiting = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                note="Approve fallback",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
            ),
        )
        assert awaiting["status"] == "awaiting_acceptance"
        assert awaiting["acceptance_report"]["review_provenance"][0]["substituted"] is True
        approve_id = awaiting["pending_decision"]["decision_id"]
        review_run_id = awaiting["node_states"]["root/review"]["last_run_id"]
        review_leaf = next(leaf for leaf in awaiting["leaves"] if leaf["path"] == "root/review")

        with state.connect() as db:
            row = db.execute("SELECT document FROM agent_runs WHERE id=?", (review_run_id,)).fetchone()
            assert row is not None
            orig_doc = json.loads(row[0])

        # Roll SQLite binding back to declared (codex:gpt-5.4) while fallback decision is active.
        rolled_back = {
            **orig_doc,
            "binding": {"tool": "codex", "model": "gpt-5.4", "reasoning_effort": "xhigh"},
        }
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(rolled_back), review_run_id))
            db.commit()

        # Layer 1: telemetry cross-check rejects the binding rollback immediately.
        with pytest.raises(
            _agent_receipts.ReceiptVerificationError,
            match="sealed adapter telemetry is corrupt or contradicts recorded backend",
        ):
            _agent_receipts.verify_agent_leaf(state, awaiting, review_leaf)
        with pytest.raises(ValueError, match="sealed adapter telemetry is corrupt or contradicts recorded backend"):
            engine.decide_run(
                state,
                paused["run_id"],
                "approve",
                DecisionOptions(expected_decision_id=approve_id, note="Try accept tampered"),
            )

        # Layer 2: even if telemetry artifacts are removed, stage_timing.backend rejects the rollback.
        proto_dir = state.root / "runs" / f"{review_run_id}.protocol"
        orig_telemetry = (proto_dir / "telemetry.json").read_bytes()
        (proto_dir / "telemetry.json").unlink()
        no_telemetry = {
            key: value
            for key, value in rolled_back.items()
            if key not in {"telemetry", "telemetry_sha256"}
        }
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(no_telemetry), review_run_id))
            db.commit()
        with pytest.raises(
            _agent_receipts.ReceiptVerificationError,
            match="recorded stage timing backend contradicts recorded backend",
        ):
            _agent_receipts.verify_agent_leaf(state, awaiting, review_leaf)

        # Corrupt stage-timing.json is also rejected fail-closed.
        stage_path = state.root / "runs" / review_run_id / "stage-timing.json"
        orig_stage = stage_path.read_bytes()
        stage_path.write_text("{corrupt", encoding="utf-8")
        with pytest.raises(
            _agent_receipts.ReceiptVerificationError,
            match="stage timing receipt is corrupt or mismatched",
        ):
            _agent_receipts.verify_agent_leaf(state, awaiting, review_leaf)
        stage_path.write_bytes(orig_stage)

        # Layer 3: stripping SQLite stage_timing while stage-timing.json exists on disk fails closed;
        # unlinking stage-timing.json too fails the pinned-run witness check; and build_leaf_provenance_entry
        # unconditionally rejects rollback back to declared!
        bare_rolled_back = {
            key: value
            for key, value in no_telemetry.items()
            if key not in {"stage_timing", "stage_timing_sha256"}
        }
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(bare_rolled_back), review_run_id))
            db.commit()
        with pytest.raises(
            _agent_receipts.ReceiptVerificationError,
            match="stage-timing.json exists on disk",
        ):
            _agent_receipts.verify_agent_leaf(state, awaiting, review_leaf)

        # Inline write_failed forgery while stage-timing.json exists on disk also fails closed.
        forged_write_failed = {
            **bare_rolled_back,
            "stage_timing": {"available": False, "state": "write_failed", "error": "forged"},
        }
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(forged_write_failed), review_run_id))
            db.commit()
        with pytest.raises(
            _agent_receipts.ReceiptVerificationError,
            match="stage-timing.json exists on disk",
        ):
            _agent_receipts.verify_agent_leaf(state, awaiting, review_leaf)

        # Even if stage-timing.json is unlinked too, pinned run rejects stripped backend witnesses.
        stage_path.unlink()
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(bare_rolled_back), review_run_id))
            db.commit()
        with pytest.raises(
            _agent_receipts.ReceiptVerificationError,
            match="pinned run receipt lacks verified backend telemetry or stage_timing",
        ):
            _agent_receipts.verify_agent_leaf(state, awaiting, review_leaf)

        run_dir = state.root / "autopilot" / "runs" / paused["run_id"]
        with pytest.raises(ValueError, match="differs from authorized operator fallback"):
            _provenance.build_leaf_provenance_entry(
                run_dir, awaiting, "root/review", ("codex", "gpt-5.4", None), target_round=1,
            )
        report = _acceptance.build_acceptance_report(ExecContext(state, run_dir), awaiting, awaiting["leaves"])
        review_row = next(item for item in report["leaf_results"] if item["node"] == "root/review")
        assert review_row["status"] == "unverified"
        assert report["all_reviews_approved"] is False

        # Restore original artifacts, approve cleanly, then verify handoff rejects post-accept rollback too.
        stage_path.write_bytes(orig_stage)
        (proto_dir / "telemetry.json").write_bytes(orig_telemetry)
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(orig_doc), review_run_id))
            db.commit()
        completed = engine.decide_run(
            state,
            paused["run_id"],
            "approve",
            DecisionOptions(expected_decision_id=approve_id, note="Accept clean"),
        )
        assert completed["status"] == "completed"
        (proto_dir / "telemetry.json").unlink()
        stage_path.unlink()
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(bare_rolled_back), review_run_id))
            db.commit()
        with pytest.raises(ValueError, match="pinned run receipt lacks verified backend telemetry or stage_timing"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")

    @pytest.mark.parametrize(
        "stderr_text",
        [
            (
                'Traceback (most recent call last):\n'
                '  File "tests/test_quota.py", line 14, in test_case\n'
                '    raise ValueError("You\'ve hit your usage limit")\n'
                'ValueError: You\'ve hit your usage limit\n'
                'cleanup finished\n'
            ),
            (
                'Traceback (most recent call last):\n'
                '  File "worker.py", line 22, in main\n'
                '    raise RuntimeError("quota exceeded in test fixture")\n'
                'RuntimeError: quota exceeded in test fixture\n'
                'exiting worker\n'
            ),
            (
                'FAILED tests/test_billing.py::test_limit\n'
                'E       AssertionError: expected "You\'ve hit your usage limit"\n'
            ),
            'OSError: [Errno 122] Disk quota exceeded\n',
            'write failed: EDQUOT: filesystem quota exceeded\n',
            'Subprocess exited with code 429\n',
            'Command failed with exit code 429\n',
            'Child process terminated with return code 429\n',
            'HTTP 401 Unauthorized: invalid_api_key (check your usage limit)\n',
            'Error: 403 Forbidden - authentication failed; quota exceeded\n',
        ],
    )
    def test_p1_stderr_false_positive_classes_never_classified(
        self,
        tmp_path: Path,
        stderr_text: str,
    ) -> None:
        diag = _classify_for(
            tmp_path,
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text=stderr_text,
        )
        assert diag is None

    def test_p1_auth_error_protocol_envelope_not_classified(self, tmp_path: Path) -> None:
        stdout = json.dumps({
            "type": "turn.failed",
            "error": {
                "status": 401,
                "type": "authentication_error",
                "message": "401 Unauthorized: invalid_api_key; check quota exceeded docs",
            },
        }) + "\n"
        diag = _classify_for(
            tmp_path,
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stdout_text=stdout,
        )
        assert diag is None

    def test_p1_non_terminal_retry_warning_before_non_quota_terminal_error_not_classified(
        self,
        tmp_path: Path,
    ) -> None:
        # Codex: transient retry 429 error + stderr 429, followed by terminal Context length exceeded.
        codex_stdout = "\n".join([
            json.dumps({"type": "error", "message": "HTTP 429 Too Many Requests; retrying"}),
            json.dumps({"type": "turn.failed", "error": {"message": "Context length exceeded"}}),
        ]) + "\n"
        assert _classify_for(
            tmp_path / "codex",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stdout_text=codex_stdout,
            stderr_text="Warning: HTTP 429 rate limit exceeded, retrying...",
        ) is None

        # Claude Code: transient stream error followed by terminal non-quota is_error result.
        claude_stdout = "\n".join([
            json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "Rate limit exceeded"}}),
            json.dumps({"type": "result", "is_error": True, "result": "Invalid JSON schema"}),
        ]) + "\n"
        assert _classify_for(
            tmp_path / "claude",
            binding={"tool": "claude-code", "model": "claude-sonnet-4-6"},
            document={"status": "failed", "returncode": 1},
            stdout_text=claude_stdout,
            stderr_text="429 Too Many Requests (transient retry)",
            mode="text-only",
        ) is None

        # Antigravity: transient error event followed by terminal non-quota ERROR result.
        agy_stdout = "\n".join([
            json.dumps({"event": "error", "message": "RESOURCE_EXHAUSTED retrying"}),
            json.dumps({"event": "result", "result": {"status": "ERROR", "message": "Context length exceeded"}}),
        ]) + "\n"
        assert _classify_for(
            tmp_path / "agy",
            binding={"tool": "antigravity-cli", "model": "gemini-4-neon-high"},
            document={"status": "failed", "returncode": 1},
            stdout_text=agy_stdout,
            stderr_text="429 Too Many Requests",
        ) is None

    def test_p1_large_single_json_completed_turn_over_256kib_not_classified(self, tmp_path: Path) -> None:
        padding = "a" * 300_000
        claude_stdout = json.dumps({
            "type": "result",
            "is_error": False,
            "structured_output": {"summary": "Completed large output", "padding": padding},
        })
        assert _classify_for(
            tmp_path / "claude-large",
            binding={"tool": "claude-code", "model": "claude-sonnet-4-6"},
            document={"status": "failed", "returncode": 1},
            stdout_text=claude_stdout,
            stderr_text="You've hit your usage limit",
            mode="text-only",
        ) is None

    def test_p2_reached_your_usage_limit_phrasing_classified(self, tmp_path: Path) -> None:
        diag = _classify_for(
            tmp_path,
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text="You have reached your usage limit. Please try again later.",
        )
        assert diag is not None
        assert diag["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert diag["signal"] == "usage_limit"

    def test_p1_forged_decision_history_empty_planned_events_rejected(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "p1-forged-plan")
        workflow = _install_plan_review_workflow(
            state,
            tmp_path,
            workflow_id="p1-forged-plan",
            invocation_minimum={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
        )
        _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=True)

        paused = engine.start_run(
            state,
            raw_config=_base_config("p1-forged-plan", workflow, auto_accept=True),
        )
        pending = paused["pending_decision"]
        completed = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                note="Real fallback",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
            ),
        )
        assert completed["status"] == "completed"
        run_dir = state.root / "autopilot" / "runs" / completed["run_id"]
        checked_manifest = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)
        digest = checked_manifest["manifest"]["root"]["digest"]
        original_state_bytes = persistence.document(run_dir)

        # Forging planned_events=[] on the retry decision fails closed in provenance, observer_input, and handoff.
        def empty_planned(doc: dict[str, Any]) -> None:
            for item in doc["decision_history"]:
                if item.get("action") == "retry":
                    item["planned_events"] = []

        persistence.mutate_run(state, completed["run_id"], empty_planned)
        _, tampered = _store.load_run_state(state, completed["run_id"])
        with pytest.raises(ValueError, match="lacks a matching committed operator fallback decision"):
            _provenance.verified_leaf_fallback_decision(tampered, "root/review", target_round=1)
        with pytest.raises(ValueError, match="Invalid decision planned_events"):
            observer_input.read(state, "p1-forged-plan", completed["run_id"], digest)
        with pytest.raises(ValueError, match="lacks a matching committed operator fallback decision"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")

        # Forging planned_events with only decision_recorded (omitting provider_fallback_approved) also fails closed.
        persistence.replace_document(run_dir, original_state_bytes)

        def drop_fallback_event(doc: dict[str, Any]) -> None:
            for item in doc["decision_history"]:
                if item.get("action") == "retry":
                    item["planned_events"] = [{"event": "decision_recorded"}]

        persistence.mutate_run(state, completed["run_id"], drop_fallback_event)
        _, tampered_event = _store.load_run_state(state, completed["run_id"])
        with pytest.raises(ValueError, match="lacks a matching committed operator fallback decision"):
            _provenance.verified_leaf_fallback_decision(tampered_event, "root/review", target_round=1)
        with pytest.raises(ValueError, match="lacks provider_fallback_approved"):
            observer_input.read(state, "p1-forged-plan", completed["run_id"], digest)

        # Forging an empty decision_id or missing effective_mode on a fallback decision fails closed.
        persistence.replace_document(run_dir, original_state_bytes)
        _, clean_run = _store.load_run_state(state, completed["run_id"])
        bad_id_entry = {**clean_run["decision_history"][0], "decision_id": "   "}
        assert not _provenance._is_matching_fallback_decision(
            bad_id_entry, "root/review", target_round=1, decision_id=None,
        )
        bad_mode_entry = {**clean_run["decision_history"][0], "effective_mode": ""}
        assert not _provenance._is_matching_fallback_decision(
            bad_mode_entry, "root/review", target_round=1, decision_id=None,
        )

    def test_p2_quota_readers_use_is_link_and_binary_flag(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sample = tmp_path / "sample.txt"
        sample.write_bytes(b'{"type": "result"}\n')
        assert quota_module.read_bounded_file(sample) == b'{"type": "result"}\n'
        assert quota_module.read_bounded_tail(sample) == b'{"type": "result"}\n'

        # Reparse-point / symlink rejection goes through storage.assets.is_link.
        with monkeypatch.context() as mp:
            mp.setattr(quota_module, "is_link", lambda _p: True)
            assert quota_module.read_bounded_file(sample) is None
            assert quota_module.read_bounded_tail(sample) is None

        # Verify os.O_BINARY is OR'd into os.open flags when present on os (preserving real O_BINARY on Win32).
        captured_flags: list[int] = []
        real_open = os.open
        native_binary = getattr(os, "O_BINARY", 0)
        flag_bit = native_binary if native_binary else 0x8000000

        def spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            captured_flags.append(flags)
            actual = flags if native_binary else (flags & ~flag_bit)
            return real_open(path, actual, *args, **kwargs)

        with monkeypatch.context() as mp:
            if not native_binary:
                mp.setattr(quota_module.os, "O_BINARY", flag_bit, raising=False)
            mp.setattr(quota_module.os, "open", spy_open)
            assert quota_module.read_bounded_file(sample) == b'{"type": "result"}\n'
            assert quota_module.read_bounded_tail(sample) == b'{"type": "result"}\n'
        assert captured_flags and all(flag & flag_bit for flag in captured_flags)

        # Boundary tests: read_bounded_tail drops partial leading line when > max_bytes; read_bounded_file returns None.
        large = tmp_path / "large.jsonl"
        lines = [f'{{"seq": {idx}, "pad": "{"x" * 200}"}}\n'.encode() for idx in range(2000)]
        large.write_bytes(b"".join(lines))
        assert large.stat().st_size > 262_144
        tail = quota_module.read_bounded_tail(large, max_bytes=4096)
        assert tail is not None and len(tail) <= 4096
        assert tail.startswith(b'{"seq": ') and tail.endswith(lines[-1])
        assert quota_module.read_bounded_file(large, max_bytes=4096) is None

    def test_p2_native_agent_row_generation_tracks_binding_and_telemetry_sha256(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "p2-gen")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="p2-gen")
        _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=False)
        done = engine.start_run(state, raw_config=_base_config("p2-gen", workflow, auto_accept=True))
        run_dir = state.root / "autopilot" / "runs" / done["run_id"]
        review_run_id = done["node_states"]["root/review"]["last_run_id"]
        ctx = ExecContext(state, run_dir)

        gen_before = _preverify._native_agent_row_generation(ctx, "p2-gen", review_run_id)

        with state.connect() as db:
            row = db.execute("SELECT document FROM agent_runs WHERE id=?", (review_run_id,)).fetchone()
            assert row is not None
            orig = json.loads(row[0])
            assert gen_before == canonical_sha256(orig)
            assert orig["binding"]["tool"] == "codex"
            assert isinstance(orig["telemetry_sha256"], str) and len(orig["telemetry_sha256"]) == 64
            mutated = {**orig, "telemetry_sha256": "0" * 64}
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(mutated), review_run_id))
            db.commit()
        gen_after_tel = _preverify._native_agent_row_generation(ctx, "p2-gen", review_run_id)
        assert gen_after_tel != gen_before

        with state.connect() as db:
            mutated_binding = {**orig, "binding": {"tool": "claude-code", "model": "claude-sonnet-4-6"}}
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(mutated_binding), review_run_id))
            db.commit()
        gen_after_bind = _preverify._native_agent_row_generation(ctx, "p2-gen", review_run_id)
        assert gen_after_bind != gen_before

    def test_r2_p1_1_forged_fallback_in_state_without_events_jsonl_fails_closed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "r2-p1-1")
        workflow = _install_plan_review_workflow(
            state,
            tmp_path,
            workflow_id="r2-p1-1",
            invocation_minimum={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
        )
        _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=True)

        paused = engine.start_run(
            state,
            raw_config=_base_config("r2-p1-1", workflow, auto_accept=False),
        )
        pending = paused["pending_decision"]
        awaiting = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                note="Legit fallback",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
            ),
        )
        assert awaiting["status"] == "awaiting_acceptance"
        run_dir = state.root / "autopilot" / "runs" / paused["run_id"]
        approve_id = awaiting["pending_decision"]["decision_id"]
        review_leaf = next(leaf for leaf in awaiting["leaves"] if leaf["path"] == "root/review")

        # Strip fallback decision events from the event log while the run document retains decision_history + planned_events.
        orig_events = persistence.events(run_dir)
        persistence.replace_events(run_dir, [ev for ev in persistence.events(run_dir) if ev.get("decision_id") != pending["decision_id"]])

        with pytest.raises(
            _agent_receipts.ReceiptVerificationError,
            match="absent from or contradicts the event log",
        ):
            _agent_receipts.verify_agent_leaf(state, awaiting, review_leaf)
        report = _acceptance.build_acceptance_report(ExecContext(state, run_dir), awaiting, awaiting["leaves"])
        review_row = next(item for item in report["leaf_results"] if item["node"] == "root/review")
        assert review_row["status"] == "unverified"
        assert "the event log" in review_row["summary"]
        assert report["all_reviews_approved"] is False
        with pytest.raises(ValueError, match="absent from or contradicts the event log"):
            engine.decide_run(
                state,
                paused["run_id"],
                "approve",
                DecisionOptions(expected_decision_id=approve_id, note="Try accept without events"),
            )

        # Restore the event log, approve cleanly, export handoff, then strip the event log again -> export/inspect fail!
        persistence.replace_events(run_dir, orig_events)
        completed = engine.decide_run(
            state,
            paused["run_id"],
            "approve",
            DecisionOptions(expected_decision_id=approve_id, note="Accept"),
        )
        exported = handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")
        assert handoff.inspect_handoff(state, completed["run_id"], exported["handoff_id"]) == exported

        persistence.replace_events(run_dir, [ev for ev in persistence.events(run_dir) if ev.get("decision_id") != pending["decision_id"]])
        with pytest.raises(ValueError, match="absent from or contradicts the event log"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")
        with pytest.raises(ValueError, match="absent from or contradicts the event log"):
            handoff.inspect_handoff(state, completed["run_id"], exported["handoff_id"])

        # Also verify completely fabricated fallback decision in the run document (with valid planned_events) without
        # the event log entries fails closed in build_leaf_provenance_entry and export_execution_handoff.
        persistence.replace_events(run_dir, orig_events)
        forged_id = "forged-dec-9999"

        def inject_forged_decision(doc: dict[str, Any]) -> None:
            forged_binding = {"tool": "claude-code", "model": "claude-sonnet-4-6"}
            forged_entry = {
                "decision_id": forged_id,
                "recorded_at": "2026-01-01T00:00:00Z",
                "action": "retry",
                "kind": PROVIDER_QUOTA_EXHAUSTED,
                "node": "root/review",
                "short_node": "review",
                "phase": "after",
                "round": 1,
                "note": "Forged",
                "carryover_blockers": [],
                "effective_binding": forged_binding,
                "effective_mode": "text-only",
                "fallback_reason": "provider_quota_exhausted: Forged",
                "planned_events": [
                    {
                        "event": _provenance.FALLBACK_APPROVED_EVENT,
                        "details": {
                            "node": "root/review",
                            "round": 1,
                            "effective_backend": "claude-code",
                            "effective_model": "claude-sonnet-4-6",
                            "reopened_leaves": ["root/review"],
                        },
                    },
                    {"event": "decision_recorded"},
                ],
            }
            doc["decision_history"].append(forged_entry)
            doc["leaf_backend_overrides"]["root/review"] = {
                "decision_id": forged_id,
                "round": 1,
                "binding": forged_binding,
                "backend": "claude-code",
                "model": "claude-sonnet-4-6",
                "mode": "text-only",
                "reason": "provider_quota_exhausted: Forged",
            }
            doc["acceptance_report"]["review_provenance"][0]["fallback_decision_id"] = forged_id
            doc["acceptance_report"]["review_provenance"][0]["fallback_reason"] = "provider_quota_exhausted: Forged"

        persistence.mutate_run(state, completed["run_id"], inject_forged_decision)
        with pytest.raises(ValueError, match="absent from or contradicts the event log"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")

    def test_r2_p1_4_auth_error_envelope_with_nested_quota_text_not_classified(self, tmp_path: Path) -> None:
        for payload in (
            {
                "type": "turn.failed",
                "error": {
                    "status": 401,
                    "type": "authentication_error",
                    "error": {"message": "Invalid credentials; check your quota exceeded docs"},
                },
            },
            {
                "type": "turn.failed",
                "error": {
                    "status": 403,
                    "details": [{"message": "Account forbidden; you exceeded your current quota"}],
                },
            },
        ):
            diag = _classify_for(
                tmp_path,
                binding={"tool": "codex", "model": "gpt-5.4"},
                document={"status": "failed", "returncode": 1},
                stdout_text=json.dumps(payload) + "\n",
            )
            assert diag is None

    def test_r2_p1_5_traceback_classification_non_builtin_vs_provider_sdk(self, tmp_path: Path) -> None:
        # Local non-builtin exception tracebacks mentioning quota/limit must NOT be classified.
        for stderr_text in (
            (
                'Traceback (most recent call last):\n'
                '  File "parser.py", line 18, in decode\n'
                '    return json.loads(body)\n'
                'json.decoder.JSONDecodeError: You\'ve hit your usage limit: line 1 column 1 (char 0)\n'
            ),
            (
                'Traceback (most recent call last):\n'
                '  File "schema.py", line 41, in validate\n'
                '    Model.model_validate(data)\n'
                'pydantic.ValidationError: insufficient_quota field missing\n'
            ),
            (
                'Traceback (most recent call last):\n'
                '  File "runner.py", line 9, in invoke\n'
                '    raise ValueError("Error code: 429")\n'
                'ValueError: Error code: 429\n'
            ),
            (
                'Traceback (most recent call last):\n'
                '  File "client.py", line 14, in call\n'
                '    msg = "You\'ve hit your usage limit"\n'
                'openai.APIStatusError: Bad request: invalid parameter\n'
            ),
            (
                'Traceback (most recent call last):\n'
                '  File "client.py", line 14, in call\n'
                '    send()\n'
                'openai.APIStatusError: Error code: 401 - invalid_api_key (quota exceeded)\n'
            ),
        ):
            assert _classify_for(
                tmp_path,
                binding={"tool": "codex", "model": "gpt-5.4"},
                document={"status": "failed", "returncode": 1},
                stderr_text=stderr_text,
            ) is None

        # Real provider SDK RateLimitError traceback with indented ValueError/OSError frame lines IS classified.
        sdk_traceback = (
            'Traceback (most recent call last):\n'
            '  File "client.py", line 31, in send\n'
            '    except OSError:\n'
            '      raise ValueError("fallback")\n'
            'openai.RateLimitError: Error code: 429 - You exceeded your current quota\n'
        )
        diag = _classify_for(
            tmp_path / "sdk-ok",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text=sdk_traceback,
        )
        assert diag is not None
        assert diag["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert diag["source"] == "stderr"

    def test_r2_p1_6_superseded_fallback_resurrection_blocked(self, tmp_path: Path) -> None:
        state, _ = _make_git_project(tmp_path, "r2-p1-6")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="r2-p1-6")
        attempts = {"count": 0}

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            if req["leaf"]["path"] == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan done"}}
            attempts["count"] += 1
            backend = req["routing"]["backend"]
            if attempts["count"] <= 2:
                return _quota_failure_doc(backend, req["routing"].get("model"))
            return {"status": "succeeded", "result": {"summary": "Approved", "verdict": "approve"}}

        p1 = engine.start_run(
            state,
            raw_config=_base_config("r2-p1-6", workflow, auto_accept=True),
            options=StartOptions(leaf_runner=runner),
        )
        d1_id = p1["pending_decision"]["decision_id"]
        p2 = engine.decide_run(
            state,
            p1["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=d1_id,
                note="First fallback to claude-code",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
                leaf_runner=runner,
            ),
        )
        assert p2["status"] == "awaiting_decision"
        d1_override = dict(p2["leaf_backend_overrides"]["root/review"])
        d2_id = p2["pending_decision"]["decision_id"]
        done = engine.decide_run(
            state,
            p1["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=d2_id,
                note="Second fallback to claude-opus-4-6",
                fallback_backend="claude-code",
                fallback_model="claude-opus-4-6",
                leaf_runner=runner,
            ),
        )
        assert done["status"] == "completed"
        assert done["leaf_backend_overrides"]["root/review"]["decision_id"] == d2_id

        # Resurrecting superseded D1 in leaf_backend_overrides fails closed!
        persistence.mutate_run(
            state,
            done["run_id"],
            lambda doc: doc["leaf_backend_overrides"].__setitem__("root/review", d1_override),
        )
        run_dir, tampered = _store.load_run_state(state, done["run_id"])
        with pytest.raises(ValueError, match="lacks a matching committed operator fallback decision"):
            _provenance.verified_leaf_fallback_decision(tampered, "root/review", target_round=1, run_dir=run_dir)
        with pytest.raises(ValueError, match="lacks a matching committed operator fallback decision"):
            _provenance.build_leaf_provenance_entry(
                run_dir, tampered, "root/review", ("claude-code", "claude-sonnet-4-6", None), target_round=1,
            )

    def test_r2_p2_2_leaf_receipt_state_key_tracks_stage_timing_stdout_events_and_decisions(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "r2-p2-2")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="r2-p2-2")
        _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=False)
        done = engine.start_run(state, raw_config=_base_config("r2-p2-2", workflow, auto_accept=True))
        run_dir = state.root / "autopilot" / "runs" / done["run_id"]
        review_run_id = done["node_states"]["root/review"]["last_run_id"]
        review_leaf = next(leaf for leaf in done["leaves"] if leaf["path"] == "root/review")
        ctx = ExecContext(state, run_dir)

        base_key = _preverify._leaf_receipt_state_key(ctx, done, review_leaf)
        assert base_key is not None

        # Mutating stage-timing.json changes key.
        stage_path = state.root / "runs" / review_run_id / "stage-timing.json"
        orig_stage = stage_path.read_bytes()
        stage_path.write_bytes(orig_stage + b" ")
        assert _preverify._leaf_receipt_state_key(ctx, done, review_leaf) != base_key
        stage_path.write_bytes(orig_stage)

        # Mutating stdout.txt changes key.
        stdout_path = state.root / "runs" / review_run_id / "stdout.txt"
        orig_stdout = stdout_path.read_bytes()
        stdout_path.write_bytes(orig_stdout + b"\n")
        assert _preverify._leaf_receipt_state_key(ctx, done, review_leaf) != base_key
        stdout_path.write_bytes(orig_stdout)

        # Mutating the event log changes key.
        orig_events = persistence.events(run_dir)
        _store._events.append_event(run_dir, "note", {})
        assert _preverify._leaf_receipt_state_key(ctx, done, review_leaf) != base_key
        persistence.replace_events(run_dir, orig_events)

        # Mutating decision_history content with same length changes key.
        run_copy_a = {**done, "decision_history": [{"decision_id": "a"}]}
        run_copy_b = {**done, "decision_history": [{"decision_id": "b"}]}
        assert _preverify._leaf_receipt_state_key(ctx, run_copy_a, review_leaf) != (
            _preverify._leaf_receipt_state_key(ctx, run_copy_b, review_leaf)
        )

    def test_r2_p2_3_bool_round_rejected_in_fallback_matching(self, tmp_path: Path) -> None:
        directory = tmp_path / "autopilot" / "runs" / ("a" * 16)
        persistence.seed_run(directory)
        binding = {"tool": "claude-code", "model": "claude-sonnet-4-6"}
        valid_plan = [
            {
                "event": _provenance.FALLBACK_APPROVED_EVENT,
                "details": {
                    "node": "root/review",
                    "round": 1,
                    "effective_backend": "claude-code",
                    "effective_model": "claude-sonnet-4-6",
                    "reopened_leaves": ["root/review"],
                },
            },
            {"event": "decision_recorded"},
        ]
        bool_entry = {
            "decision_id": "dec-bool-1",
            "action": "retry",
            "kind": PROVIDER_QUOTA_EXHAUSTED,
            "node": "root/review",
            "round": True,
            "effective_binding": binding,
            "effective_mode": "text-only",
            "planned_events": valid_plan,
        }
        base_run = {"run_id": directory.name, "round": 1, "decision_history": [bool_entry]}
        assert _provenance.verified_leaf_fallback_decision(
            base_run, "root/review", target_round=1, run_dir=directory,
        ) is None
        bool_plan_entry = {
            **bool_entry,
            "round": 1,
            "planned_events": [
                {
                    "event": _provenance.FALLBACK_APPROVED_EVENT,
                    "details": {**valid_plan[0]["details"], "round": True},
                },
                {"event": "decision_recorded"},
            ],
        }
        assert _provenance.verified_leaf_fallback_decision(
            {"run_id": directory.name, "round": 1, "decision_history": [bool_plan_entry]},
            "root/review",
            target_round=1,
            run_dir=directory,
        ) is None
        with pytest.raises(ValueError, match="fallback override is malformed"):
            _provenance.verified_leaf_fallback_decision(
                {
                    "run_id": directory.name,
                    "round": 1,
                    "decision_history": [],
                    "leaf_backend_overrides": {
                        "root/review": {
                            "decision_id": "dec-bool-1",
                            "round": True,
                            "binding": binding,
                            "backend": "claude-code",
                            "model": "claude-sonnet-4-6",
                            "mode": "text-only",
                            "reason": PROVIDER_QUOTA_EXHAUSTED,
                        }
                    },
                },
                "root/review",
                target_round=1,
                run_dir=directory,
            )

    def test_r3_p1_1_state_only_forged_fallback_blocked_in_dispatch_decide_and_metadata(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "r3-p1-1")
        workflow = _install_plan_review_workflow(
            state,
            tmp_path,
            workflow_id="r3-p1-1",
            invocation_minimum={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
        )
        calls = _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=True)

        paused = engine.start_run(
            state,
            raw_config=_base_config("r3-p1-1", workflow, auto_accept=True),
        )
        assert paused["status"] == "awaiting_decision"
        pending = paused["pending_decision"]
        assert len(calls) == 2

        # Approve fallback with auto_advance=False so leaf is ready for dispatch, then strip the event log.
        queued = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                note="Fallback queued",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
                auto_advance=False,
            ),
        )
        assert queued["status"] == "running"
        run_dir = state.root / "autopilot" / "runs" / paused["run_id"]
        orig_events = persistence.events(run_dir)

        # Calling verified_leaf_fallback_decision with run_dir=None when a fallback exists must fail closed!
        with pytest.raises(ValueError, match="requires run_dir"):
            _provenance.verified_leaf_fallback_decision(queued, "root/review", target_round=1)

        # Stripping the event log prevents advance_run from dispatching ANY backend!
        persistence.replace_events(run_dir, [ev for ev in persistence.events(run_dir) if ev.get("decision_id") != pending["decision_id"]])
        with pytest.raises(ValueError, match="absent from or contradicts the event log"):
            engine.advance_run(state, paused["run_id"])
        assert len(calls) == 2  # Zero unauthorized fallback launch!

        # Restore the event log and let the run complete cleanly.
        persistence.replace_events(run_dir, orig_events)
        completed = engine.advance_run(state, paused["run_id"])
        assert completed["status"] == "completed"
        assert [c["executable"] for c in calls] == ["codex", "codex", "claude"]

        # Mutating event_slot from 0 to bool False in the event log fails closed!
        post_events = persistence.events(run_dir)
        modified = persistence.events(run_dir)
        for ev in modified:
            if ev.get("decision_id") == pending["decision_id"] and ev.get("event_slot") == 0:
                ev["event_slot"] = False
        persistence.replace_events(run_dir, modified)
        with pytest.raises(ValueError, match="malformed event metadata in the event log"):
            _provenance.verified_leaf_fallback_decision(
                completed, "root/review", target_round=1, run_dir=run_dir,
            )
        checked_m = workflow_definitions.inspect_manifest(run_dir / "manifest")
        with pytest.raises(ValueError, match="invalid non-integer event_slot"):
            observer_input.read(state, "r3-p1-1", completed["run_id"], checked_m["manifest"]["root"]["digest"])
        with pytest.raises(ValueError, match="Malformed provider_fallback_approved event in the event log"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")
        persistence.replace_events(run_dir, post_events)

        # Extra {} dict in planned_events fails closed via ValueError (NEVER uncaught KeyError).
        orig_state = persistence.document(run_dir)
        persistence.mutate_run(
            state,
            completed["run_id"],
            lambda doc: doc["decision_history"][0]["planned_events"].append({}),
        )
        _, bad_plan_run = _store.load_run_state(state, completed["run_id"])
        with pytest.raises(ValueError, match="lacks a matching committed operator fallback decision"):
            _provenance.verified_leaf_fallback_decision(
                bad_plan_run, "root/review", target_round=1, run_dir=run_dir,
            )
        review_leaf = next(leaf for leaf in bad_plan_run["leaves"] if leaf["path"] == "root/review")
        with pytest.raises(
            _agent_receipts.ReceiptVerificationError,
            match="lacks a matching committed operator fallback decision",
        ):
            _agent_receipts.verify_agent_leaf(state, bad_plan_run, review_leaf)
        report = _acceptance.build_acceptance_report(
            ExecContext(state, run_dir), bad_plan_run, bad_plan_run["leaves"],
        )
        review_row = next(item for item in report["leaf_results"] if item["node"] == "root/review")
        assert review_row["status"] == "unverified"
        persistence.replace_document(run_dir, orig_state)

        # Also verify decide_run("retry") (same-backend) rejects the run document-only forged fallback without the event log!
        state2, _ = _make_git_project(tmp_path, "r3-p1-1-decide")
        wf2 = _install_plan_review_workflow(state2, tmp_path, workflow_id="r3-p1-1-decide")
        paused2 = engine.start_run(
            state2,
            raw_config=_base_config("r3-p1-1-decide", wf2, auto_accept=True),
            options=StartOptions(
                leaf_runner=lambda req: (
                    {"status": "succeeded", "result": {"summary": "Plan"}}
                    if req["leaf"]["path"] == "root/plan"
                    else _quota_failure_doc("codex", "gpt-5.4")
                ),
            ),
        )
        dec2 = paused2["pending_decision"]["decision_id"]

        def inject_state_only_fallback(doc: dict[str, Any]) -> None:
            forged_binding = {"tool": "claude-code", "model": "claude-sonnet-4-6"}
            doc["decision_history"].append({
                "decision_id": "forged-d-0001",
                "recorded_at": "2026-01-01T00:00:00Z",
                "action": "retry",
                "kind": PROVIDER_QUOTA_EXHAUSTED,
                "node": "root/review",
                "short_node": "review",
                "phase": "after",
                "round": 1,
                "note": "Forged",
                "carryover_blockers": [],
                "effective_binding": forged_binding,
                "effective_mode": "text-only",
                "fallback_reason": "provider_quota_exhausted: Forged",
                "planned_events": [
                    {
                        "event": _provenance.FALLBACK_APPROVED_EVENT,
                        "details": {
                            "node": "root/review",
                            "round": 1,
                            "effective_backend": "claude-code",
                            "effective_model": "claude-sonnet-4-6",
                            "reopened_leaves": ["root/review"],
                        },
                    },
                    {"event": "decision_recorded"},
                ],
            })
            doc["leaf_backend_overrides"] = {
                "root/review": {
                    "decision_id": "forged-d-0001",
                    "round": 1,
                    "binding": forged_binding,
                    "backend": "claude-code",
                    "model": "claude-sonnet-4-6",
                    "mode": "text-only",
                    "reason": "provider_quota_exhausted: Forged",
                }
            }

        persistence.mutate_run(state2, paused2["run_id"], inject_state_only_fallback)
        with pytest.raises(ValueError, match="absent from or contradicts the event log"):
            engine.decide_run(
                state2,
                paused2["run_id"],
                "retry",
                DecisionOptions(expected_decision_id=dec2, note="Same-backend retry", auto_advance=False),
            )

    def test_r3_p2_2_multiline_provider_sdk_tracebacks_and_corrupt_overrides_key(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        multiline_openai = (
            'Traceback (most recent call last):\n'
            '  File "sdk.py", line 12, in send\n'
            '    return call()\n'
            'openai.RateLimitError:\n'
            'You exceeded your current quota, please check your plan.\n'
        )
        diag_oai = _classify_for(
            tmp_path / "oai-multiline",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text=multiline_openai,
        )
        assert diag_oai is not None
        assert diag_oai["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert diag_oai["source"] == "stderr"

        multiline_google = (
            'Traceback (most recent call last):\n'
            '  File "grpc_client.py", line 88, in invoke\n'
            '    return rpc()\n'
            'google.api_core.exceptions.ResourceExhausted: 429\n'
            'Quota exceeded for quota metric generativelanguage.googleapis.com.\n'
        )
        diag_goog = _classify_for(
            tmp_path / "goog-multiline",
            binding={"tool": "antigravity-cli", "model": "gemini-4-neon-high"},
            document={"status": "failed", "returncode": 1},
            stderr_text=multiline_google,
        )
        assert diag_goog is not None
        assert diag_goog["kind"] == PROVIDER_QUOTA_EXHAUSTED
        assert diag_goog["source"] == "stderr"

        multiline_auth = (
            'Traceback (most recent call last):\n'
            '  File "sdk.py", line 12, in send\n'
            '    return call()\n'
            'openai.APIStatusError: Error code: 401\n'
            'Invalid credentials; quota exceeded docs.\n'
        )
        assert _classify_for(
            tmp_path / "auth-multiline",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text=multiline_auth,
        ) is None


class TestEventLogAuthorityAndAuthSuppression:
    def test_state_rollback_and_erasure_against_intact_events_jsonl(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "log-auth")
        workflow = _install_plan_review_workflow(
            state,
            tmp_path,
            workflow_id="log-auth",
            invocation_minimum={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
        )
        attempt_counter = {"claude": 0}

        def fake_run(argv, run_cwd, output, timeout, stdin, env, **kwargs):
            output.mkdir(parents=True, exist_ok=True)
            executable = Path(argv[0]).name.lower()
            target_leaf = next(
                (line.split()[2] for line in stdin.splitlines() if line.startswith("Target Leaf: ")),
                "",
            )
            if executable == "codex" and target_leaf == "root/plan":
                out_file = Path(argv[argv.index("--output-last-message") + 1])
                out_file.write_text(
                    json.dumps({"summary": "Plan ready", "artifacts": {"response": "ok"}}),
                    encoding="utf-8",
                )
                (output / "stdout.txt").write_text(
                    json.dumps({"type": "thread.started", "thread_id": "t-p"}) + "\n"
                    + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 20}}) + "\n",
                    encoding="utf-8",
                )
                (output / "stderr.txt").write_text("", encoding="utf-8")
                return {"status": "succeeded", "returncode": 0, "stdout": str(output / "stdout.txt"), "stderr": str(output / "stderr.txt")}
            if executable == "codex":
                (output / "stdout.txt").write_text(
                    json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit"}}) + "\n",
                    encoding="utf-8",
                )
                (output / "stderr.txt").write_text("", encoding="utf-8")
                return {"status": "failed", "returncode": 1, "stdout": str(output / "stdout.txt"), "stderr": str(output / "stderr.txt")}
            attempt_counter["claude"] += 1
            if attempt_counter["claude"] == 1:
                (output / "stdout.txt").write_text(
                    json.dumps({"type": "result", "is_error": True, "result": "429 rate_limit_exceeded"}) + "\n",
                    encoding="utf-8",
                )
                (output / "stderr.txt").write_text("", encoding="utf-8")
                return {"status": "failed", "returncode": 1, "stdout": str(output / "stdout.txt"), "stderr": str(output / "stderr.txt")}
            payload = {"summary": "Opus approved", "decision": "approve", "artifacts": {"response": "Verified"}}
            (output / "stdout.txt").write_text(
                json.dumps({
                    "type": "result",
                    "is_error": False,
                    "structured_output": payload,
                    "usage": {"input_tokens": 70, "output_tokens": 30, "total_tokens": 100},
                }) + "\n",
                encoding="utf-8",
            )
            (output / "stderr.txt").write_text("", encoding="utf-8")
            return {"status": "succeeded", "returncode": 0, "stdout": str(output / "stdout.txt"), "stderr": str(output / "stderr.txt")}

        monkeypatch.setattr(agent_invocation.processes, "run", fake_run)
        p1 = engine.start_run(state, raw_config=_base_config("log-auth", workflow, auto_accept=False))
        d1_id = p1["pending_decision"]["decision_id"]
        p2 = engine.decide_run(
            state,
            p1["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=d1_id,
                note="First fallback sonnet",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
            ),
        )
        assert p2["status"] == "awaiting_decision"
        # Happy path for _quota_pause_fields: exhausted_backend reflects active fallback claude-code:claude-sonnet-4-6!
        assert p2["pending_decision"]["exhausted_backend"] == "claude-code"
        assert p2["pending_decision"]["exhausted_model"] == "claude-sonnet-4-6"
        d1_entry = dict(p2["decision_history"][-1])
        d1_override = dict(p2["leaf_backend_overrides"]["root/review"])
        d2_id = p2["pending_decision"]["decision_id"]
        awaiting = engine.decide_run(
            state,
            p1["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=d2_id,
                note="Second fallback opus",
                fallback_backend="claude-code",
                fallback_model="claude-opus-4-6",
            ),
        )
        assert awaiting["status"] == "awaiting_acceptance"
        completed = engine.decide_run(
            state,
            p1["run_id"],
            "approve",
            DecisionOptions(expected_decision_id=awaiting["pending_decision"]["decision_id"], note="Accept"),
        )
        assert completed["status"] == "completed"
        run_dir = state.root / "autopilot" / "runs" / completed["run_id"]
        orig_state = persistence.document(run_dir)
        review_leaf = next(leaf for leaf in completed["leaves"] if leaf["path"] == "root/review")

        # Attack A (superseded fallback resurrection): roll the run document back to d1 while the event log still has d2!
        def rollback_to_d1(doc: dict[str, Any]) -> None:
            doc["decision_history"] = [d1_entry] + [
                item for item in doc["decision_history"] if item.get("action") != "retry"
            ]
            doc["leaf_backend_overrides"] = {"root/review": d1_override}

        persistence.mutate_run(state, completed["run_id"], rollback_to_d1)
        _, rolled = _store.load_run_state(state, completed["run_id"])
        with pytest.raises(ValueError, match="superseded"):
            _provenance.verified_leaf_fallback_decision(rolled, "root/review", target_round=1, run_dir=run_dir)
        with pytest.raises(_agent_receipts.ReceiptVerificationError, match="superseded"):
            _agent_receipts.verify_agent_leaf(state, rolled, review_leaf)
        report_rolled = _acceptance.build_acceptance_report(ExecContext(state, run_dir), rolled, rolled["leaves"])
        assert next(r for r in report_rolled["leaf_results"] if r["node"] == "root/review")["status"] == "unverified"
        with pytest.raises(ValueError, match="superseded"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")

        # Attack B (committed fallback erasure): strip ALL fallback decisions & overrides from the run document while
        # the event log still records them!
        persistence.replace_document(run_dir, orig_state)

        def erase_fallbacks(doc: dict[str, Any]) -> None:
            doc["decision_history"] = [item for item in doc["decision_history"] if item.get("action") != "retry"]
            doc.pop("leaf_backend_overrides", None)

        persistence.mutate_run(state, completed["run_id"], erase_fallbacks)
        _, erased = _store.load_run_state(state, completed["run_id"])
        with pytest.raises(ValueError, match="absent from Autopilot run state"):
            _provenance.verified_leaf_fallback_decision(erased, "root/review", target_round=1, run_dir=run_dir)
        with pytest.raises(_agent_receipts.ReceiptVerificationError, match="absent from Autopilot run state"):
            _agent_receipts.verify_agent_leaf(state, erased, review_leaf)
        report_erased = _acceptance.build_acceptance_report(ExecContext(state, run_dir), erased, erased["leaves"])
        assert next(r for r in report_erased["leaf_results"] if r["node"] == "root/review")["status"] == "unverified"
        with pytest.raises(ValueError, match="absent from Autopilot run state"):
            handoff.export_execution_handoff(state, completed["run_id"], kind="development-work")

        # Attack C (dispatch-time erasure): erase fallback while leaf is pending -> advance_run fails closed!
        persistence.replace_document(run_dir, orig_state)

        def erase_and_reopen(doc: dict[str, Any]) -> None:
            erase_fallbacks(doc)
            doc["status"] = "running"
            doc["cursor"] = 1
            doc["finished_at"] = None
            doc["pending_decision"] = None
            doc["node_states"]["root/review"]["status"] = "pending"

        # A retained approval triggers whole-journal verification before dispatch.
        persistence.mutate_run(state, completed["run_id"], erase_and_reopen)
        reopened = persistence.document(run_dir)
        with pytest.raises(ValueError, match="Committed decision history contradicts the event log"):
            engine.advance_run(state, completed["run_id"])
        assert persistence.document(run_dir) == reopened

        # Erasing the approval as well still leaves the fallback event binding the pending leaf.
        persistence.mutate_run(state, completed["run_id"], lambda doc: doc["decision_history"].clear())
        reopened_cleared = persistence.document(run_dir)
        with pytest.raises(ValueError, match="absent from Autopilot run state"):
            engine.advance_run(state, completed["run_id"])
        assert persistence.document(run_dir) == reopened_cleared

    def test_canonical_bool_trap_missing_plan_details_and_all_run_dir_callers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "canon-check")
        workflow = _install_plan_review_workflow(
            state,
            tmp_path,
            workflow_id="canon-check",
            invocation_minimum={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
        )
        _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=True)

        paused = engine.start_run(state, raw_config=_base_config("canon-check", workflow, auto_accept=True))
        dec_id = paused["pending_decision"]["decision_id"]
        done = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=dec_id,
                note="Canonical check",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
            ),
        )
        assert done["status"] == "completed"
        run_dir = state.root / "autopilot" / "runs" / done["run_id"]
        orig_events = persistence.events(run_dir)
        orig_state = persistence.document(run_dir)
        checked_manifest = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)
        digest = checked_manifest["manifest"]["root"]["digest"]

        # 1a. Stored handoff with int 1 in place of bool True for substituted fails canonical check in inspect_handoff.
        exported = handoff.export_execution_handoff(state, done["run_id"], kind="development-work")
        ho_path = Path(exported["path"])
        ho_doc = json.loads(ho_path.read_text(encoding="utf-8"))
        ho_doc["acceptance"]["review_provenance"][0]["substituted"] = 1
        ho_doc["handoff_sha256"] = canonical_sha256({k: v for k, v in ho_doc.items() if k != "handoff_sha256"})
        ho_path.write_bytes(canonical_json_bytes(ho_doc) + b"\n")
        with pytest.raises(ValueError, match="contradicts verified acceptance"):
            handoff.inspect_handoff(state, done["run_id"], exported["handoff_id"])

        # 1b. Nested bool-as-int (ev["details"]["round"] = True) caught by canonical_json_bytes everywhere!
        modified = persistence.events(run_dir)
        for ev in modified:
            if ev.get("decision_id") == dec_id and ev.get("event") == "decision_recorded":
                ev["details"]["round"] = True
        persistence.replace_events(run_dir, modified)
        with pytest.raises(ValueError, match="contradicts the event log"):
            _provenance.verified_leaf_fallback_decision(done, "root/review", target_round=1, run_dir=run_dir)
        with pytest.raises(ValueError, match="contradicts the event log"):
            observer_input.read(state, "canon-check", done["run_id"], digest)
        with pytest.raises(ValueError, match="contradicts the event log"):
            handoff.export_execution_handoff(state, done["run_id"], kind="development-work")
        persistence.replace_events(run_dir, orig_events)

        # 2. Extra planned_events entry missing "details" raises ValueError (NEVER uncaught KeyError).
        persistence.mutate_run(
            state,
            done["run_id"],
            lambda doc: doc["decision_history"][0]["planned_events"].append({"event": "extra_event"}),
        )
        _, missing_details_run = _store.load_run_state(state, done["run_id"])
        with pytest.raises(ValueError, match="malformed planned_events details"):
            _provenance.verified_leaf_fallback_decision(
                missing_details_run, "root/review", target_round=1, run_dir=run_dir,
            )
        with pytest.raises(ValueError, match="malformed planned_events details"):
            observer_input.read(state, "canon-check", done["run_id"], digest)
        persistence.replace_document(run_dir, orig_state)

        # 3. All newly-wired run_dir callers fail closed when the event log is stripped:
        #    _quota_pause_fields, _dispatch._effective_leaf_tool, and _dispatch._fit_leaf_task!
        persistence.replace_events(run_dir, [ev for ev in persistence.events(run_dir) if ev.get("decision_id") != dec_id])
        review_leaf = next(leaf for leaf in done["leaves"] if leaf["path"] == "root/review")
        with pytest.raises(ValueError, match="absent from or contradicts the event log"):
            _pauses._quota_pause_fields(
                ExecContext(state, run_dir), done, review_leaf, done["node_states"]["root/review"],
            )
        with pytest.raises(ValueError, match="absent from or contradicts the event log"):
            _routing._effective_leaf_tool(done, "root/review", run_dir=run_dir)
        with pytest.raises(ValueError, match="absent from or contradicts the event log"):
            _tasks._fit_leaf_task(
                done, checked_manifest["composition"], review_leaf, ([], {}, None), run_dir=run_dir,
            )

        # 4. Real synthetic leaf_runner fallback run hits `if is_synthetic:` in _leaf_provenance_entry and fails closed
        #    when the event log is stripped!
        syn_state, _ = _make_git_project(tmp_path, "syn-prov")
        syn_wf = _install_plan_review_workflow(syn_state, tmp_path, workflow_id="syn-prov")

        def syn_runner(req: dict[str, Any]) -> dict[str, Any]:
            if req["leaf"]["path"] == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan done"}}
            if req["routing"]["backend"] == "codex":
                return _quota_failure_doc("codex", "gpt-5.4")
            return {"status": "succeeded", "result": {"summary": "Synthetic approved", "verdict": "approve"}}

        syn_paused = engine.start_run(
            syn_state,
            raw_config=_base_config("syn-prov", syn_wf, auto_accept=False),
            options=StartOptions(leaf_runner=syn_runner),
        )
        syn_dec_id = syn_paused["pending_decision"]["decision_id"]
        syn_awaiting = engine.decide_run(
            syn_state,
            syn_paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=syn_dec_id,
                note="Synthetic fallback",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
                leaf_runner=syn_runner,
            ),
        )
        assert syn_awaiting["status"] == "awaiting_acceptance"
        syn_run_dir = syn_state.root / "autopilot" / "runs" / syn_awaiting["run_id"]
        persistence.replace_events(syn_run_dir, [ev for ev in persistence.events(syn_run_dir) if ev.get("decision_id") != syn_dec_id])

        syn_ctx = ExecContext(syn_state, syn_run_dir, leaf_runner=syn_runner)
        syn_report = _acceptance.build_acceptance_report(syn_ctx, syn_awaiting, syn_awaiting["leaves"])
        syn_row = next(r for r in syn_report["leaf_results"] if r["node"] == "root/review")
        assert syn_row["status"] == "unverified"
        assert "Reviewer provenance verification failed" in syn_row["summary"]
        assert "the event log" in syn_row["summary"]

        # 5. Pre-overwrite validation in _apply_quota_retry_decision rejects fallback_backend != None when existing
        #    override lacks the event log backing (BEFORE overwriting leaf_backend_overrides)!
        ov_state, _ = _make_git_project(tmp_path, "pre-overwrite")
        ov_wf = _install_plan_review_workflow(ov_state, tmp_path, workflow_id="pre-overwrite")
        ov_attempts = {"count": 0}

        def ov_runner(req: dict[str, Any]) -> dict[str, Any]:
            if req["leaf"]["path"] == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan done"}}
            ov_attempts["count"] += 1
            return _quota_failure_doc(req["routing"]["backend"], req["routing"].get("model"))

        ov_p1 = engine.start_run(
            ov_state,
            raw_config=_base_config("pre-overwrite", ov_wf, auto_accept=False),
            options=StartOptions(leaf_runner=ov_runner),
        )
        ov_d1 = ov_p1["pending_decision"]["decision_id"]
        ov_p2 = engine.decide_run(
            ov_state,
            ov_p1["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=ov_d1,
                note="First fallback",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
                leaf_runner=ov_runner,
            ),
        )
        assert ov_p2["status"] == "awaiting_decision"
        ov_d2 = ov_p2["pending_decision"]["decision_id"]
        ov_dir = ov_state.root / "autopilot" / "runs" / ov_p2["run_id"]
        persistence.replace_events(ov_dir, [ev for ev in persistence.events(ov_dir) if ev.get("decision_id") != ov_d1])

        with pytest.raises(ValueError, match="absent from or contradicts the event log"):
            engine.decide_run(
                ov_state,
                ov_p2["run_id"],
                "retry",
                DecisionOptions(
                    expected_decision_id=ov_d2,
                    note="Overwrite tampered override",
                    fallback_backend="claude-code",
                    fallback_model="claude-opus-4-6",
                    auto_advance=False,
                ),
            )
        reloaded_ov = engine.inspect_run(ov_state, ov_p2["run_id"])
        assert reloaded_ov["leaf_backend_overrides"]["root/review"]["model"] == "claude-sonnet-4-6"

    def test_real_preverify_cache_invalidation_on_tamper(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "preverify-inv")
        workflow = _install_plan_review_workflow(
            state,
            tmp_path,
            workflow_id="preverify-inv",
            invocation_minimum={"model": "gpt-5.4", "reasoning_effort": "xhigh"},
        )
        _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=True)

        paused = engine.start_run(state, raw_config=_base_config("preverify-inv", workflow, auto_accept=False))
        dec_id = paused["pending_decision"]["decision_id"]
        awaiting = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=dec_id,
                note="Preverify fallback",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
            ),
        )
        assert awaiting["status"] == "awaiting_acceptance"
        run_dir = state.root / "autopilot" / "runs" / awaiting["run_id"]
        review_run_id = awaiting["node_states"]["root/review"]["last_run_id"]
        ctx = ExecContext(state, run_dir)
        preverified = _preverify.preverify_round_workspace_evidence(ctx, awaiting, awaiting["leaves"])

        # 1. Corrupting leaf_backend_overrides to non-dict invalidates cache and fails closed in build_acceptance_report!
        corrupt_run = {**awaiting, "leaf_backend_overrides": ["not-a-dict"]}
        report_corrupt = _acceptance.build_acceptance_report(
            ctx, corrupt_run, corrupt_run["leaves"], preverified_captures=preverified,
        )
        plan_row = next(r for r in report_corrupt["leaf_results"] if r["node"] == "root/plan")
        review_row = next(r for r in report_corrupt["leaf_results"] if r["node"] == "root/review")
        assert plan_row["status"] == "unverified"
        assert "Original receipt verification failed" in plan_row["summary"]
        assert review_row["status"] == "unverified"
        assert "Original receipt verification failed" in review_row["summary"]
        assert report_corrupt["all_reviews_approved"] is False

        # 2. Corrupting stage-timing.json after preverify triggers PreverifyStaleError (cache invalidated)!
        stage_path = state.root / "runs" / review_run_id / "stage-timing.json"
        orig_stage = stage_path.read_bytes()
        stage_path.write_text("{corrupt", encoding="utf-8")
        with pytest.raises(_preverify.PreverifyStaleError, match="generation changed"):
            _acceptance.build_acceptance_report(
                ctx, awaiting, awaiting["leaves"], preverified_captures=preverified,
            )
        stage_path.write_bytes(orig_stage)

        # 3. Stripping the event log after preverify triggers PreverifyStaleError (cache invalidated)!
        orig_events = persistence.events(run_dir)
        persistence.replace_events(run_dir, [ev for ev in persistence.events(run_dir) if ev.get("decision_id") != dec_id])

        with pytest.raises(_preverify.PreverifyStaleError, match="generation changed"):
            _acceptance.build_acceptance_report(
                ctx, awaiting, awaiting["leaves"], preverified_captures=preverified,
            )
        persistence.replace_events(run_dir, orig_events)

        # 4. Mutating decision_history in-place with same length triggers PreverifyStaleError (cache invalidated)!
        mutated_dec = [{**awaiting["decision_history"][0], "decision_id": "tampered-same-len"}]
        tampered_run = {**awaiting, "decision_history": mutated_dec}
        with pytest.raises(_preverify.PreverifyStaleError, match="generation changed"):
            _acceptance.build_acceptance_report(
                ctx, tampered_run, tampered_run["leaves"], preverified_captures=preverified,
            )

    def test_inverse_nested_auth_and_bare_terminal_envelopes(self, tmp_path: Path) -> None:
        # 3. Inverse-nested auth (top-level message mentions quota, nested data carries status=401) is suppressed.
        inverse_auth = json.dumps({
            "type": "turn.failed",
            "error": {
                "message": "Request failed: You exceeded your current quota",
                "data": {"status": 401},
            },
        }) + "\n"
        assert _classify_for(
            tmp_path / "inverse-auth",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stdout_text=inverse_auth,
        ) is None

        # 5. Independent HTTP 403, permission denied, and underscored status_code/error_code auth suppress quota.
        for slug, text in (
            ("stderr-403", "HTTP 403: access rejected while checking quota exceeded state"),
            ("stderr-perm", "Error: permission denied while checking quota exceeded state"),
            ("stderr-status-code", "API error status_code=401 (You exceeded your current quota)"),
            ("stderr-error-code", "API error error_code=403 (insufficient_quota)"),
            ("stderr-http-status", "API error http_status=401 (rate limit exceeded)"),
        ):
            assert _classify_for(
                tmp_path / slug,
                binding={"tool": "codex", "model": "gpt-5.4"},
                document={"status": "failed", "returncode": 1},
                stderr_text=text,
            ) is None

        # 6. Bare non-SUCCESS terminal envelopes (and whitespace-only message / bare status="error") fall through,
        #    while concrete Antigravity status/details envelopes classify directly from protocol!
        agy_bare = "\n".join([
            json.dumps({"event": "error", "message": "RESOURCE_EXHAUSTED: quota exceeded"}),
            json.dumps({"event": "result", "result": {"status": "ERROR"}}),
        ]) + "\n"
        diag_agy = _classify_for(
            tmp_path / "agy-bare",
            binding={"tool": "antigravity-cli", "model": "gemini-4-neon-high"},
            document={"status": "failed", "returncode": 1},
            stdout_text=agy_bare,
        )
        assert diag_agy is not None and diag_agy["kind"] == PROVIDER_QUOTA_EXHAUSTED

        agy_whitespace_msg = json.dumps({"event": "result", "result": {"status": "ERROR", "message": "   "}}) + "\n"
        diag_agy_ws = _classify_for(
            tmp_path / "agy-ws-msg",
            binding={"tool": "antigravity-cli", "model": "gemini-4-neon-high"},
            document={"status": "failed", "returncode": 1},
            stdout_text=agy_whitespace_msg,
            stderr_text="HTTP 429 Too Many Requests",
        )
        assert diag_agy_ws is not None and diag_agy_ws["source"] == "stderr"

        for slug, result_payload in (
            ("agy-status-re", {"status": "RESOURCE_EXHAUSTED"}),
            ("agy-status-429", {"status": 429}),
            ("agy-details-re", {"status": "ERROR", "details": {"code": "RESOURCE_EXHAUSTED"}}),
        ):
            diag_proto = _classify_for(
                tmp_path / slug,
                binding={"tool": "antigravity-cli", "model": "gemini-4-neon-high"},
                document={"status": "failed", "returncode": 1},
                stdout_text=json.dumps({"event": "result", "result": result_payload}) + "\n",
            )
            assert diag_proto is not None and diag_proto["source"] == "protocol"

    def test_parallel_cancelled_sibling_reopened_and_observer_verified(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "par-cancel")
        rev_a = _import_agent_bundle(
            state,
            tmp_path / "agents-par-cancel" / "rev-a",
            agent_id="pc-rev-a",
            role="reviewer",
            backend={"tool": "codex", "model": "gpt-5.4", "reasoning_effort": "high"},
        )
        rev_b = _import_agent_bundle(
            state,
            tmp_path / "agents-par-cancel" / "rev-b",
            agent_id="pc-rev-b",
            role="reviewer",
            backend={"tool": "codex", "model": "gpt-5.4", "reasoning_effort": "high"},
        )
        wf_doc = workflow_support.definition(
            "par-cancel-wf",
            [
                {**workflow_support.leaf("rev-a", workflow_support.ref(rev_a, "agent")), "review_requirement": "required"},
                {**workflow_support.leaf("rev-b", workflow_support.ref(rev_b, "agent")), "review_requirement": "required"},
            ],
        )
        workflow_definitions.import_bundle(state, workflow_support.write_bundle(tmp_path / "wf-par-cancel", wf_doc))
        rev_b_started = threading.Event()
        rev_b_attempts = {"count": 0}
        invocations: list[tuple[str, str]] = []

        def fake_run(argv, run_cwd, output, timeout, stdin, env, **kwargs):
            output.mkdir(parents=True, exist_ok=True)
            executable = Path(argv[0]).name.lower()
            target_leaf = next(
                (line.split()[2] for line in stdin.splitlines() if line.startswith("Target Leaf: ")),
                "",
            )
            invocations.append((target_leaf, executable))
            stop_requested = kwargs.get("stop_requested")
            if target_leaf == "root/rev-b":
                rev_b_attempts["count"] += 1
                if rev_b_attempts["count"] == 1:
                    rev_b_started.set()
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        if stop_requested is not None and stop_requested():
                            (output / "stdout.txt").write_text("", encoding="utf-8")
                            (output / "stderr.txt").write_text("", encoding="utf-8")
                            return {"status": "cancelled", "returncode": None, "stdout": str(output / "stdout.txt"), "stderr": str(output / "stderr.txt")}
                        time.sleep(0.01)
                out_file = Path(argv[argv.index("--output-last-message") + 1])
                out_file.write_text(
                    json.dumps({"summary": "rev-b approved", "decision": "approve", "artifacts": {"response": "ok"}}),
                    encoding="utf-8",
                )
                (output / "stdout.txt").write_text(
                    json.dumps({"type": "thread.started", "thread_id": "t-b"}) + "\n"
                    + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 60, "output_tokens": 20}}) + "\n",
                    encoding="utf-8",
                )
                (output / "stderr.txt").write_text("", encoding="utf-8")
                return {"status": "succeeded", "returncode": 0, "stdout": str(output / "stdout.txt"), "stderr": str(output / "stderr.txt")}
            if target_leaf == "root/rev-a" and executable == "codex":
                assert rev_b_started.wait(timeout=5.0)
                (output / "stdout.txt").write_text(
                    json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit"}}) + "\n",
                    encoding="utf-8",
                )
                (output / "stderr.txt").write_text("", encoding="utf-8")
                return {"status": "failed", "returncode": 1, "stdout": str(output / "stdout.txt"), "stderr": str(output / "stderr.txt")}
            payload = {"summary": "rev-a fallback approved", "decision": "approve", "artifacts": {"response": "ok"}}
            (output / "stdout.txt").write_text(
                json.dumps({
                    "type": "result",
                    "is_error": False,
                    "structured_output": payload,
                    "usage": {"input_tokens": 80, "output_tokens": 25, "total_tokens": 105},
                }) + "\n",
                encoding="utf-8",
            )
            (output / "stderr.txt").write_text("", encoding="utf-8")
            return {"status": "succeeded", "returncode": 0, "stdout": str(output / "stdout.txt"), "stderr": str(output / "stderr.txt")}

        monkeypatch.setattr(agent_invocation.processes, "run", fake_run)
        cfg = _base_config("par-cancel", "par-cancel-wf", auto_accept=True)
        cfg["budget"]["max_concurrency"] = 2
        paused = engine.start_run(state, raw_config=cfg)
        assert paused["status"] == "awaiting_decision"
        assert paused["pending_decision"]["node"] == "root/rev-a"
        assert paused["node_states"]["root/rev-b"]["status"] == "cancelled"

        completed = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=paused["pending_decision"]["decision_id"],
                note="Fallback rev-a and reopen cancelled rev-b",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
            ),
        )
        assert completed["status"] == "completed"
        assert ("root/rev-b", "codex") in invocations
        assert ("root/rev-a", "claude") in invocations
        assert all(exe == "codex" for node, exe in invocations if node == "root/rev-b")

        run_dir = state.root / "autopilot" / "runs" / completed["run_id"]
        checked_manifest = workflow_definitions.inspect_manifest(run_dir / "manifest")
        observed = observer_input.read(
            state, "par-cancel", completed["run_id"], checked_manifest["manifest"]["root"]["digest"],
        )
        assert observed["run"] == completed["run_id"]

    def test_multi_round_revise_clears_overrides_and_owner_clock_restricts_to_abort(
        self,
        tmp_path: Path,
    ) -> None:
        state, _ = _make_git_project(tmp_path, "revise-check")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="revise-check")
        seen: list[tuple[int, str, str | None]] = []

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            rnum = req["round"]
            path = req["leaf"]["path"]
            backend = req["routing"]["backend"]
            seen.append((rnum, path, backend))
            if path == "root/plan":
                return {"status": "succeeded", "result": {"summary": f"Plan r{rnum}"}}
            if rnum == 1 and backend == "codex":
                return _quota_failure_doc("codex", "gpt-5.4")
            return {"status": "succeeded", "result": {"summary": f"Review r{rnum}", "verdict": "approve"}}

        cfg = _base_config("revise-check", workflow, auto_accept=False)
        cfg["budget"]["max_rounds"] = 2
        paused_r1 = engine.start_run(state, raw_config=cfg, options=StartOptions(leaf_runner=runner))
        assert paused_r1["status"] == "awaiting_decision"
        awaiting_r1 = engine.decide_run(
            state,
            paused_r1["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=paused_r1["pending_decision"]["decision_id"],
                note="Round 1 fallback",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
                leaf_runner=runner,
            ),
        )
        assert awaiting_r1["status"] == "awaiting_acceptance"
        assert awaiting_r1["acceptance_report"]["review_provenance"][0]["substituted"] is True

        # Revise into Round 2: Round 1 overrides are archived and cleared; Round 2 runs cleanly on declared codex!
        awaiting_r2 = engine.decide_run(
            state,
            paused_r1["run_id"],
            "revise",
            DecisionOptions(
                expected_decision_id=awaiting_r1["pending_decision"]["decision_id"],
                note="Re-run on declared codex in round 2",
                leaf_runner=runner,
            ),
        )
        assert awaiting_r2["status"] == "awaiting_acceptance"
        assert awaiting_r2["round"] == 2
        assert awaiting_r2.get("leaf_backend_overrides") == {}
        assert (2, "root/review", "codex") in seen
        assert awaiting_r2["acceptance_report"]["review_provenance"][0]["substituted"] is False
        assert awaiting_r2["acceptance_report"]["review_provenance"][0]["effective_backend"] == "codex"
        run_dir_r2 = state.root / "autopilot" / "runs" / paused_r1["run_id"]
        # target_round=None resolves consistently to run["round"] == 2 (returns None, ignoring Round 1 fallback).
        assert _provenance.verified_leaf_fallback_decision(awaiting_r2, "root/review", run_dir=run_dir_r2) is None
        # Bool target_round is rejected fail-closed.
        with pytest.raises(ValueError, match="Invalid target_round"):
            _provenance.verified_leaf_fallback_decision(
                awaiting_r2, "root/review", target_round=True, run_dir=run_dir_r2,
            )
        done_r2 = engine.decide_run(
            state,
            paused_r1["run_id"],
            "approve",
            DecisionOptions(
                expected_decision_id=awaiting_r2["pending_decision"]["decision_id"],
                note="Accept round 2",
                leaf_runner=runner,
            ),
        )
        assert done_r2["status"] == "completed"

        # Owner-backed quota pause limits pending_decision["options"] to ["abort"] and rejects "retry".
        owner_state, _ = _make_git_project(tmp_path, "owner-quota")
        owner_wf = _install_plan_review_workflow(owner_state, tmp_path, workflow_id="owner-quota")
        owner_paused = engine.start_run(
            owner_state,
            raw_config=_base_config("owner-quota", owner_wf, auto_accept=False),
            options=StartOptions(
                leaf_runner=lambda req: (
                    {"status": "succeeded", "result": {"summary": "Plan"}}
                    if req["leaf"]["path"] == "root/plan"
                    else _quota_failure_doc("codex", "gpt-5.4")
                ),
            ),
        )
        owner_run_dir = owner_state.root / "autopilot" / "runs" / owner_paused["run_id"]
        owner_ctx = ExecContext(owner_state, owner_run_dir)
        owner_view = {
            **owner_paused,
            "owner_clock": {"boot_id": "test-boot", "monotonic": 1.0},
            "pending_decision": {**owner_paused["pending_decision"], "options": ["abort"]},
        }
        review_leaf = next(leaf for leaf in owner_paused["leaves"] if leaf["path"] == "root/review")
        _, owner_opts, _ = _pauses._quota_pause_fields(
            owner_ctx, owner_view, review_leaf, owner_paused["node_states"]["root/review"],
        )
        assert owner_opts == ["abort"]
        retry_req = _checkpoints.DecisionRequest.from_options(
            "retry", DecisionOptions(note="Try retry on owner run"),
        )
        with pytest.raises(ValueError, match="not offered for this checkpoint"):
            _decisions.apply_decision(owner_ctx, owner_view, retry_req)
        forged_opts_view = {
            **owner_view,
            "pending_decision": {**owner_paused["pending_decision"], "options": ["retry", "abort"]},
        }
        with pytest.raises(ValueError, match="not offered for this checkpoint"):
            _decisions.apply_decision(owner_ctx, forged_opts_view, retry_req)

    def test_multiline_traceback_boundary_stops_and_malformed_fallback_log_events(self, tmp_path: Path) -> None:
        # 1. Blank line terminates exception block (quota text after blank line must NOT match).
        blank_line_tb = (
            'Traceback (most recent call last):\n'
            '  File "sdk.py", line 10, in send\n'
            '    return call()\n'
            'openai.APIStatusError: Bad request\n'
            '\n'
            'Hint: if you see You exceeded your current quota, retry later.\n'
        )
        assert _classify_for(
            tmp_path / "tb-blank",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text=blank_line_tb,
        ) is None

        # 2. 8-line continuation cap stops block before line 10.
        capped_tb = (
            'Traceback (most recent call last):\n'
            '  File "sdk.py", line 10, in send\n'
            '    return call()\n'
            'openai.APIStatusError: Bad request\n'
            + "".join(f"detail line {i}\n" for i in range(1, 10))
            + "You exceeded your current quota\n"
        )
        assert _classify_for(
            tmp_path / "tb-cap",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text=capped_tb,
        ) is None

        # 3. Chained traceback where final exception is non-provider does NOT match earlier provider exception.
        chained_tb = (
            'Traceback (most recent call last):\n'
            '  File "sdk.py", line 10, in send\n'
            '    return call()\n'
            'openai.RateLimitError: You exceeded your current quota\n'
            'During handling of the above exception, another exception occurred:\n'
            'Traceback (most recent call last):\n'
            '  File "handler.py", line 22, in cleanup\n'
            '    raise KeyError("missing")\n'
            'KeyError: \'missing\'\n'
        )
        assert _classify_for(
            tmp_path / "tb-chained",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text=chained_tb,
        ) is None

        # 4. Malformed provider_fallback_approved log records (empty/null details or negative event_slot) fail closed!
        for slug, bad_event in (
            (
                "bad-log-empty-details",
                {
                    "seq": 1,
                    "run_id": "run-malformed",
                    "timestamp": "2026-01-01T00:00:00Z",
                    "event": _provenance.FALLBACK_APPROVED_EVENT,
                    "decision_id": "dec-1",
                    "event_slot": 0,
                    "details": {},
                },
            ),
            (
                "bad-log-null-details",
                {
                    "seq": 1,
                    "run_id": "run-malformed",
                    "timestamp": "2026-01-01T00:00:00Z",
                    "event": _provenance.FALLBACK_APPROVED_EVENT,
                    "decision_id": "dec-1",
                    "event_slot": 0,
                    "details": None,
                },
            ),
            (
                "bad-log-neg-slot",
                {
                    "seq": 1,
                    "run_id": "run-malformed",
                    "timestamp": "2026-01-01T00:00:00Z",
                    "event": _provenance.FALLBACK_APPROVED_EVENT,
                    "decision_id": "dec-1",
                    "event_slot": -1,
                    "details": {"node": "root/review", "round": 1},
                },
            ),
        ):
            rdir = tmp_path / slug / "autopilot" / "runs" / ("a" * 16)
            persistence.seed_run(rdir)
            persistence.replace_events(rdir, [{**bad_event, "run_id": rdir.name}])
            with pytest.raises(ValueError, match="Malformed provider_fallback_approved"):
                _provenance.verified_leaf_fallback_decision(
                    {"run_id": rdir.name, "round": 1, "decision_history": []},
                    "root/review",
                    run_dir=rdir,
                )

        # 5. Round 2 erased fallback with target_round=None fails closed consistently against the event log!
        r2_dir = tmp_path / "autopilot" / "runs" / ("b" * 16)
        persistence.seed_run(r2_dir)
        persistence.replace_events(r2_dir, [{
            "seq": 1, "timestamp": "2026-01-01T00:00:00Z", "run_id": r2_dir.name,
            "event": _provenance.FALLBACK_APPROVED_EVENT, "decision_id": "dec-r2", "event_slot": 0,
            "details": {"node": "root/review", "round": 2},
        }])
        with pytest.raises(ValueError, match="absent from Autopilot run state"):
            _provenance.verified_leaf_fallback_decision(
                {"run_id": r2_dir.name, "round": 2, "decision_history": []},
                "root/review",
                run_dir=r2_dir,
            )


@pytest.mark.parametrize("explicit_idle", [None, 35])
def test_persistent_writer_isolated_from_codex_reviewer_and_fallback(tmp_path, explicit_idle):
    state, _ = _make_git_project(tmp_path)
    workflow = _install_plan_review_workflow(state, tmp_path)
    config = _base_config("demo", workflow)
    config["routing"] = {"backend": "codex", "model": "gpt-6.3-astra", "effort": "persistent"}
    config["budget"].update(wall_seconds=8100, leaf_timeout_seconds=7200)
    if explicit_idle is not None:
        config["budget"]["inactivity_timeout_seconds"] = explicit_idle
    dispatched = {}

    def runner(req):
        path = req["leaf"]["path"]
        dispatched[path] = req
        result = {"summary": "Complete"}
        if path == "root/review":
            result["verdict"] = "approve"
        return {"status": "succeeded", "result": result}

    run = engine.start_run(state, raw_config=config, options=StartOptions(leaf_runner=runner))
    assert run["status"] == "completed", run.get("stop_reason")
    routes = {row["path"]: row for row in run["admission"]["routes"]}
    assert routes["root/plan"]["requested_effort"] == routes["root/plan"]["effective_effort"] == "persistent"
    assert routes["root/review"]["requested_effort"] is None and routes["root/review"]["effective_effort"] == "xhigh"
    rows = {row["node"]: row for row in run["acceptance_report"]["leaf_results"]}
    assert rows["root/plan"]["requested_effort"] == "persistent" and rows["root/review"]["requested_effort"] is None
    assert all(row["effective_effort"] is None for row in rows.values())  # Custom runner supplies no native receipt.
    assert dispatched["root/plan"]["routing"]["requested_effort"] == "persistent"
    assert dispatched["root/review"]["routing"]["requested_effort"] is None
    assert dispatched["root/plan"]["routing"]["effort"] == "persistent"
    assert dispatched["root/review"]["routing"]["effort"] == "xhigh"
    assert dispatched["root/plan"]["inactivity_timeout"] == (explicit_idle or 7200)
    assert dispatched["root/review"]["inactivity_timeout"] == (explicit_idle or 1200)
    directory = state.root / "autopilot/runs" / run["run_id"]
    for fallback in (("claude-code", "claude-opus-4-6"), ("codex", "gpt-5.4")):
        with pytest.raises(ValueError, match="persistent"):
            _provenance.validate_fallback_binding(directory, run, "root/plan", fallback, leaf_mode="text-only")
    same = _provenance.validate_fallback_binding(directory, run, "root/plan", ("codex", None), leaf_mode="text-only")
    assert same["reasoning_effort"] == "persistent"


def test_native_effort_matches_admitted_leaf_and_replay(tmp_path, monkeypatch):
    state, _ = _make_git_project(tmp_path)
    config = _base_config("demo", _install_plan_review_workflow(state, tmp_path))
    config["routing"] = {"node_overrides": {"root/plan": {"model": "gpt-6.3-astra", "effort": "persistent"}}}
    calls = _install_native_mock_processes(monkeypatch, fail_codex_reviewer_with_quota=False)
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "completed", run.get("stop_reason")
    args = {item["target_leaf"]: item["argv"] for item in calls}
    assert 'model_reasoning_effort="persistent"' in args["root/plan"]
    assert 'model_reasoning_effort="xhigh"' in args["root/review"]
    assert 'model_reasoning_effort="persistent"' not in args["root/review"]
    expected = {"root/plan": ("persistent", "persistent"), "root/review": (None, "xhigh")}
    for row in run["acceptance_report"]["leaf_results"]:
        with state.connect() as db:
            raw, = db.execute("SELECT document FROM agent_runs WHERE id=?", (row["agent_run_id"],)).fetchone()
        original = json.loads(raw)
        for item in (original, row):
            assert (item["requested_effort"], item["effective_effort"]) == expected[row["node"]]
    reviewer = next(leaf for leaf in run["leaves"] if leaf["path"] == "root/review")
    receipt = _agent_receipts.verify_agent_leaf(state, run, reviewer).receipt
    assert receipt["requested_effort"] is None and receipt["effective_effort"] == "xhigh"
    attempt = receipt["agent_run_id"]
    ctx = ExecContext(state, _store.run_dir(state, run["run_id"]))
    before = _preverify._native_agent_row_generation(ctx, "demo", attempt)
    with state.connect() as db:
        db.execute("""UPDATE agent_runs SET document=json_set(document, '$.requested_effort', 'persistent')
                      WHERE id=?""", (attempt,))
        db.commit()
    assert _preverify._native_agent_row_generation(ctx, "demo", attempt) != before
    with pytest.raises(ValueError, match="effort"):
        _agent_receipts.verify_agent_leaf(state, run, reviewer)


def test_multi_leaf_quota_failed_siblings_override_and_provenance_tamper(tmp_path: Path) -> None:
    """One fallback decision overrides all quota-failed siblings sharing the exhausted backend/model only."""
    from ergora.autopilot.settlement import _decisions
    from ergora.autopilot.state import _events

    state, _ = _make_git_project(tmp_path, "multi-quota")
    agent_ids = {}
    for name in ("rev-a", "rev-b", "rev-c", "rev-d"):
        agent_ids[name] = _import_agent_bundle(
            state,
            tmp_path / "agents-mq" / name,
            agent_id=f"mq-{name}",
            role="reviewer",
            backend={"tool": "codex", "model": "gpt-5.4", "reasoning_effort": "high"},
        )
    wf_doc = workflow_support.definition(
        "multi-quota-wf",
        [
            {**workflow_support.leaf(name, workflow_support.ref(aid, "agent")), "review_requirement": "required"}
            for name, aid in agent_ids.items()
        ],
    )
    workflow_definitions.import_bundle(state, workflow_support.write_bundle(tmp_path / "wf-mq", wf_doc))
    cfg = _base_config("multi-quota", "multi-quota-wf", auto_accept=True)
    cfg["budget"]["max_concurrency"] = 4

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        path = req["leaf"]["path"]
        routing = req["routing"]
        if path == "root/rev-a" and routing.get("backend") == "codex":
            return _quota_failure_doc("codex", "gpt-5.4")
        return {"status": "succeeded", "result": {"summary": f"{path} ok", "verdict": "approve"}}

    paused = engine.start_run(state, raw_config=cfg, options=StartOptions(leaf_runner=runner))
    assert paused["status"] == "awaiting_decision"
    run_dir = _store.run_dir(state, paused["run_id"])
    # Mark rev-b as quota-failed (same exhausted backend/model), rev-c completed, rev-d non-quota failed.
    paused["node_states"]["root/rev-b"].update(status="failed", failure_kind=PROVIDER_QUOTA_EXHAUSTED)
    paused["node_states"]["root/rev-c"].update(status="completed", failure_kind=None)
    paused["node_states"]["root/rev-d"].update(status="failed", failure_kind="invalid_response_json")
    leaves = list(paused["leaves"])
    reopen = _decisions._quota_reopen_candidates(paused, leaves, "root/rev-a")
    assert reopen == ["root/rev-a", "root/rev-b"]
    ctx = ExecContext(state, run_dir)
    request = _checkpoints.DecisionRequest(
        action="retry",
        note="Swap exhausted codex siblings",
        carryover_blockers=(),
        fallback_backend="claude-code",
        fallback_model="claude-sonnet-4-6",
    )
    entry = _decisions.apply_decision(ctx, paused, request)
    assert set(entry["leaf_bindings"]) == {"root/rev-a", "root/rev-b"}
    assert set(paused["leaf_backend_overrides"]) == {"root/rev-a", "root/rev-b"}
    assert paused["node_states"]["root/rev-c"]["status"] == "completed"
    assert paused["node_states"]["root/rev-d"]["status"] == "failed"
    assert paused["node_states"]["root/rev-d"]["failure_kind"] == "invalid_response_json"
    # Persist decision events into the journal so provenance cross-checks pass cleanly.
    for slot, (dec_id, ev_slot, name, details) in enumerate(_provenance.decision_events(entry)):
        assert slot == ev_slot
        _events._append(run_dir, name, details, None, decision_id=dec_id, event_slot=ev_slot)
    for target in ("root/rev-a", "root/rev-b"):
        resolved = _provenance.verified_leaf_fallback_decision(
            paused, target, target_round=paused["round"], run_dir=run_dir,
        )
        assert resolved is not None and resolved["backend"] == "claude-code" and resolved["model"] == "claude-sonnet-4-6"
    assert _provenance.verified_leaf_fallback_decision(
        paused, "root/rev-c", target_round=paused["round"], run_dir=run_dir,
    ) is None
    # Tampering with leaf_bindings in decision_history fails closed.
    tampered = json.loads(json.dumps(paused))
    tampered["decision_history"][-1]["leaf_bindings"]["root/rev-b"]["binding"]["tool"] = "codex"
    with pytest.raises(ValueError, match="fallback override"):
        _provenance.verified_leaf_fallback_decision(
            tampered, "root/rev-b", target_round=tampered["round"], run_dir=run_dir,
        )


def _classify_content_policy_for(
    tmp_path: Path,
    *,
    binding: dict[str, Any],
    document: dict[str, Any],
    stdout_text: str = "",
    stderr_text: str = "",
    mode: str = "task-mcp",
    eligible: bool = True,
) -> dict[str, Any] | None:
    cwd, output, protocol = _make_invocation_dirs(tmp_path)
    if stdout_text:
        (output / "stdout.txt").write_text(stdout_text, encoding="utf-8")
    if stderr_text:
        (output / "stderr.txt").write_text(stderr_text, encoding="utf-8")
    backend = agent_backends.for_binding(binding)
    request = Invocation("reviewer", "Check the diff", cwd, protocol, 60.0, {"type": "object"}, mode=mode)
    return quota_module.classify_provider_content_policy_failure(
        backend,
        document,
        output,
        request,
        eligible=eligible,
    )


def _content_policy_failure_doc(backend: str = "codex", model: str | None = "gpt-5.4") -> dict[str, Any]:
    return {
        "status": "failed",
        "error": f"Provider content policy rejected ({backend}, cybersecurity): Request flagged for cybersecurity safeguards",
        "failure_kind": quota_module.PROVIDER_CONTENT_POLICY_REJECTED,
        "failure_diagnostic": {
            "kind": quota_module.PROVIDER_CONTENT_POLICY_REJECTED,
            "backend": backend,
            "model": model,
            "signal": "cybersecurity",
            "source": "protocol",
            "excerpt": "Request flagged for cybersecurity safeguards",
        },
    }


class TestContentPolicyFallbackPause:
    @pytest.mark.parametrize(
        ("error_payload", "expected_signal"),
        [
            ({"code": "content_policy_violation", "message": "Request blocked by content policy"}, "content_policy_violation"),
            ({"code": "content_filter", "message": "Content filtered"}, "content_filter"),
            ({"message": "Invalid prompt: we've limited access to this content for safety reasons (cybersecurity)"}, "cybersecurity"),
            ({"message": "This content was flagged as unsafe"}, "content_filter"),
            ({"code": "safety_policy", "message": "Blocked by safety policy"}, "safety_policy"),
        ],
    )
    def test_codex_terminal_content_policy_signals_classified(
        self, tmp_path: Path, error_payload: dict[str, Any], expected_signal: str,
    ) -> None:
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-cp"}),
            json.dumps({"type": "turn.failed", "error": error_payload}),
        ]) + "\n"
        diag = _classify_content_policy_for(
            tmp_path,
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stdout_text=stdout,
        )
        assert diag is not None
        assert diag["kind"] == quota_module.PROVIDER_CONTENT_POLICY_REJECTED
        assert diag["signal"] == expected_signal
        assert diag["source"] == "protocol"

    def test_content_policy_classifier_rejects_prose_pytest_auth_and_generic_tracebacks(self, tmp_path: Path) -> None:
        # Completed turn with model prose discussing content_policy_violation / cybersecurity -> None.
        completed_stdout = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "content_policy_violation cybersecurity"}}),
            json.dumps({"type": "turn.completed"}),
        ]) + "\n"
        assert _classify_content_policy_for(
            tmp_path / "completed",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stdout_text=completed_stdout,
        ) is None

        # Pytest failure in stderr mentioning content_policy_violation -> None.
        assert _classify_content_policy_for(
            tmp_path / "pytest",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text="FAILED tests/test_safety.py::test_x - AssertionError: content_policy_violation\n",
        ) is None

        # Auth 401/403 must never be misclassified as content policy.
        auth_stdout = json.dumps({
            "type": "turn.failed",
            "error": {"status": 403, "message": "403 Forbidden: content_policy_violation"},
        }) + "\n"
        assert _classify_content_policy_for(
            tmp_path / "auth",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stdout_text=auth_stdout,
        ) is None

        # Bare cybersecurity mention without refusal context -> None.
        assert _classify_content_policy_for(
            tmp_path / "bare",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text="warning: scanning src/cybersecurity/unsafe_mem.rs\n",
        ) is None

        # Ordinary Python ValueError traceback -> None.
        assert _classify_content_policy_for(
            tmp_path / "tb",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text='Traceback (most recent call last):\n  File "app.py", line 10, in f\nValueError: content_policy_violation\n',
        ) is None

        # P1-1: Repository filenames/paths mentioning policy or filter identifiers must NEVER trigger classification.
        assert _classify_content_policy_for(
            tmp_path / "filename-cyber",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text="File not found: docs/cybersecurity_policy.md\n",
        ) is None
        assert _classify_content_policy_for(
            tmp_path / "filename-filter",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text="ImportError: cannot import name 'x' from 'content_filter.py'\n",
        ) is None
        assert _classify_content_policy_for(
            tmp_path / "filename-safety",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text="error: content_filter.py and safety_policy.json missing\n",
        ) is None

        # Ordinary proxy/CDN/firewall transport blocks without policy/safety context must NEVER trigger classification.
        assert _classify_content_policy_for(
            tmp_path / "proxy-block",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text="Request blocked by upstream proxy\n",
        ) is None
        assert _classify_content_policy_for(
            tmp_path / "cdn-filter",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stderr_text="Response filtered by corporate CDN\n",
        ) is None

    def test_mixed_channel_auth_error_in_protocol_blocks_stderr_fallback_for_both_classifiers(
        self, tmp_path: Path,
    ) -> None:
        # P1-2: Non-terminal protocol error carries 401/403 auth failure while stderr has policy/quota text -> None.
        protocol_auth = json.dumps({
            "type": "error",
            "status": 401,
            "message": "401 Unauthorized: invalid_api_key",
        }) + "\n"
        assert _classify_content_policy_for(
            tmp_path / "mixed-cp",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stdout_text=protocol_auth,
            stderr_text="Your request was rejected as a result of our safety system.\n",
        ) is None
        assert _classify_for(
            tmp_path / "mixed-quota",
            binding={"tool": "codex", "model": "gpt-5.4"},
            document={"status": "failed", "returncode": 1},
            stdout_text=protocol_auth,
            stderr_text="You've hit your usage limit. Try again later.\n",
        ) is None

    def test_mixed_quota_and_content_policy_failures_preserve_per_leaf_cause_isolation(
        self, tmp_path: Path,
    ) -> None:
        # P1-3: Resolving a quota pause MUST NOT reopen or overwrite a sibling failed with content_policy (and vice versa).
        state, _ = _make_git_project(tmp_path, "mixed-cause")
        agent_ids = {}
        for name in ("rev-a", "rev-b", "rev-c"):
            agent_ids[name] = _import_agent_bundle(
                state,
                tmp_path / "agents-mc" / name,
                agent_id=f"mixed-{name}",
                role="reviewer",
                backend={"tool": "codex", "model": "gpt-5.4", "reasoning_effort": "high"},
            )
        wf_doc = workflow_support.definition(
            "mixed-cause-wf",
            [
                {**workflow_support.leaf(name, workflow_support.ref(aid, "agent")), "review_requirement": "required"}
                for name, aid in agent_ids.items()
            ],
        )
        workflow_definitions.import_bundle(state, workflow_support.write_bundle(tmp_path / "wf-mc", wf_doc))
        cfg = _base_config("mixed-cause", "mixed-cause-wf", auto_accept=True)
        cfg["budget"]["max_concurrency"] = 3

        def runner_quota(req: dict[str, Any]) -> dict[str, Any]:
            if req["leaf"]["path"] == "root/rev-a" and req["routing"].get("backend") == "codex":
                return _quota_failure_doc("codex", "gpt-5.4")
            return {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}

        paused = engine.start_run(state, raw_config=cfg, options=StartOptions(leaf_runner=runner_quota))
        assert paused["status"] == "awaiting_decision"
        assert paused["pending_decision"]["kind"] == PROVIDER_QUOTA_EXHAUSTED
        run_dir = _store.run_dir(state, paused["run_id"])
        # Sibling rev-b failed with content_policy, rev-c was cancelled.
        paused["node_states"]["root/rev-b"].update(
            status="failed", failure_kind=quota_module.PROVIDER_CONTENT_POLICY_REJECTED,
        )
        paused["node_states"]["root/rev-c"].update(status="cancelled", failure_kind=None)
        leaves = list(paused["leaves"])
        assert _decisions._quota_reopen_candidates(paused, leaves, "root/rev-a") == ["root/rev-a", "root/rev-c"]
        ctx = ExecContext(state, run_dir)
        entry = _decisions.apply_decision(
            ctx,
            paused,
            _checkpoints.DecisionRequest(
                action="retry",
                note="Swap quota-exhausted leaf only",
                carryover_blockers=(),
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
            ),
        )
        assert set(entry["leaf_bindings"]) == {"root/rev-a"}
        assert set(paused["leaf_backend_overrides"]) == {"root/rev-a"}
        assert paused["node_states"]["root/rev-b"]["status"] == "failed"
        assert paused["node_states"]["root/rev-b"]["failure_kind"] == quota_module.PROVIDER_CONTENT_POLICY_REJECTED
        assert paused["node_states"]["root/rev-c"]["status"] == "pending"
        # Vice versa: a content_policy pause MUST NOT reopen a quota-exhausted sibling.
        paused_cp = engine.start_run(
            state,
            raw_config=cfg,
            options=StartOptions(
                leaf_runner=lambda req: (
                    _content_policy_failure_doc("codex", "gpt-5.4")
                    if req["leaf"]["path"] == "root/rev-a"
                    else {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}
                ),
            ),
        )
        assert paused_cp["pending_decision"]["kind"] == quota_module.PROVIDER_CONTENT_POLICY_REJECTED
        paused_cp["node_states"]["root/rev-b"].update(status="failed", failure_kind=PROVIDER_QUOTA_EXHAUSTED)
        paused_cp["node_states"]["root/rev-c"].update(status="completed", failure_kind=None)
        assert _decisions._quota_reopen_candidates(paused_cp, list(paused_cp["leaves"]), "root/rev-a") == ["root/rev-a"]

    def test_content_policy_pause_fallback_decision_and_provenance(self, tmp_path: Path) -> None:
        state, _repo = _make_git_project(tmp_path, "cp-demo")
        workflow = _install_plan_review_workflow(state, tmp_path, workflow_id="cp-review-wf")
        calls: list[dict[str, Any]] = []

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            if req["leaf"]["path"] == "root/plan":
                return {"status": "succeeded", "result": {"summary": "Plan ready"}}
            calls.append({"backend": req["routing"].get("backend"), "model": req["routing"].get("model")})
            if req["routing"].get("backend") == "codex":
                return _content_policy_failure_doc("codex", "gpt-5.4")
            return {"status": "succeeded", "result": {"summary": "Approved on fallback", "verdict": "approve"}}

        paused = engine.start_run(
            state,
            raw_config=_base_config("cp-demo", workflow, auto_accept=True),
            options=StartOptions(leaf_runner=runner),
        )
        assert paused["status"] == "awaiting_decision"
        pending = paused["pending_decision"]
        assert pending["kind"] == quota_module.PROVIDER_CONTENT_POLICY_REJECTED
        assert pending["options"] == ["retry", "abort"]
        assert pending["exhausted_backend"] == "codex"
        events = engine.read_run_events(state, paused["run_id"])["events"]
        assert any(ev["event"] == _provenance.CONTENT_POLICY_PAUSE_EVENT for ev in events)

        resumed = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                note="Codex flagged Rust unsafe block; switch to Claude",
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
                leaf_runner=runner,
            ),
        )
        assert resumed["status"] == "completed", resumed.get("stop_reason")
        assert calls == [
            {"backend": "codex", "model": "gpt-5.4"},
            {"backend": "claude-code", "model": "claude-sonnet-4-6"},
        ]
        events_after = engine.read_run_events(state, paused["run_id"])["events"]
        assert any(ev["event"] == _provenance.FALLBACK_APPROVED_EVENT for ev in events_after)
        run_dir = _store.run_dir(state, paused["run_id"])
        fb = _provenance.verified_leaf_fallback_decision(
            resumed, "root/review", target_round=1, run_dir=run_dir,
        )
        assert fb is not None
        assert fb["backend"] == "claude-code"
        assert fb["model"] == "claude-sonnet-4-6"
        assert fb["reason"].startswith(quota_module.PROVIDER_CONTENT_POLICY_REJECTED)
        prov = resumed["acceptance_report"]["review_provenance"][0]
        assert prov["substituted"] is True
        assert prov["declared_backend"] == "codex"
        assert prov["effective_backend"] == "claude-code"
        assert prov["fallback_decision_id"] == pending["decision_id"]

    @pytest.mark.usefixtures("supported_headless_preflight")
    def test_content_policy_fallback_enforces_independent_families(self, tmp_path: Path) -> None:
        state = State(tmp_path / "council-home")
        repo = tmp_path / "council-repo"
        init_git_repo(repo)
        projects.create(state, "council-demo", repo)

        def runner(req: dict[str, Any]) -> dict[str, Any]:
            if req["routing"].get("backend") == "codex":
                return _content_policy_failure_doc("codex", "gpt-5.4")
            return {
                "status": "succeeded",
                "result": {
                    "summary": f"Reviewed {req['leaf']['path']}",
                    "artifacts": {"response": f"Design proposal from {req['leaf']['path']}"},
                },
            }

        paused = engine.start_run(
            state,
            raw_config={
                "project": "council-demo",
                "workflow": "ergora-design-council",
                "goal": "Evaluate unsafe Rust FFI design",
                "auto_accept": True,
                "budget": {"max_concurrency": 1},
            },
            options=StartOptions(leaf_runner=runner),
        )
        assert paused["status"] == "awaiting_decision"
        pending = paused["pending_decision"]
        assert pending["kind"] == quota_module.PROVIDER_CONTENT_POLICY_REJECTED
        # Peer leaf uses antigravity-cli (gemini); switching the codex leaf to gemini MUST fail closed.
        with pytest.raises(ValueError, match="Missing independent model family"):
            engine.decide_run(
                state,
                paused["run_id"],
                "retry",
                DecisionOptions(
                    expected_decision_id=pending["decision_id"],
                    fallback_backend="antigravity-cli",
                    fallback_model="gemini-4-neon-xhigh",
                    auto_advance=False,
                ),
            )
        # Switching to an independent family (claude) succeeds and completes.
        resumed = engine.decide_run(
            state,
            paused["run_id"],
            "retry",
            DecisionOptions(
                expected_decision_id=pending["decision_id"],
                fallback_backend="claude-code",
                fallback_model="claude-sonnet-4-6",
                leaf_runner=runner,
            ),
        )
        assert resumed["status"] == "completed", resumed.get("stop_reason")

    def test_content_policy_consistent_in_opportunity_index_and_incident_clusters(self) -> None:
        from ergora.improvement import incident_clusters
        from ergora.operations import _opportunity_index

        cp_kind = quota_module.PROVIDER_CONTENT_POLICY_REJECTED
        assert _opportunity_index._is_settled_run({
            "status": "awaiting_decision",
            "pending_decision_kind": cp_kind,
        }) is True
        event = {
            "run_id": "r1",
            "seq": 3,
            "event": "checkpoint_waiting",
            "details": {
                "kind": cp_kind,
                "node": "root/review",
                "round": 1,
                "summary": "paused due to provider content-policy rejection",
            },
        }
        items = list(incident_clusters.failures([event]))
        assert len(items) == 1
        assert items[0]["taxonomy"] == "infra_external"
        assert incident_clusters._eligibility(
            "awaiting_decision", {"pending_decision": {"kind": cp_kind}}, {}, [],
        ) is False
