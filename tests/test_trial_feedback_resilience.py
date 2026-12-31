"""Tests for trial-feedback auto-retry resilience and missing_measurement_provider diagnostics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from fixtures.git_support import commit_files, init_git_repo

from ergora.autopilot.attempts import _agent_receipts
from ergora.autopilot.coordination import engine
from ergora.autopilot.inputs import _provenance
from ergora.autopilot.policy._types import MeasurementProvider, StartOptions
from ergora.configuration import projects
from ergora.storage.state import State


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("invalid_json", True),
        ("missing_or_empty", True),
        ("not_a_json_object", True),
        ("invalid_fields", True),
        ("invalid_type", True),
        ("invalid_item_type", True),
        ("invalid_value", True),
        ("exceeds_max_chars", True),
        ("diagnostic_only_requires_unchanged_commit", True),
        ("invalid_measurement_ref", True),
        ("invalid_verdict", False),
        ("missing_host_identities", False),
        ("exceeds_max_bytes", False),
        ("item_exceeds_max_bytes", False),
    ],
)
def test_retryable_response_trial_feedback_reasons(reason: str, expected: bool) -> None:
    writer_leaf = {
        "path": "root/execute",
        "role": "implementer",
        "readonly_safe": False,
        "ref": {"kind": "agent", "id": "ergora-optimization-executor", "version": "1.0.0"},
        "depends_on": [],
        "permissions": {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": []},
    }
    reviewer_leaf = {
        "path": "root/review",
        "role": "reviewer",
        "review_requirement": "required",
        "readonly_safe": True,
        "ref": {"kind": "agent", "id": "ergora-measurement-reviewer", "version": "2.0.25"},
        "depends_on": ["root/execute"],
        "permissions": {"read": ["workspace"], "write": [], "shell": False, "network": []},
    }
    run = {
        "admission": {"trial_roles": {"writer": "root/execute", "reviewer": "root/review"}},
        "leaves": [writer_leaf, reviewer_leaf],
    }
    failure = {
        "failure_kind": _agent_receipts.INVALID_TRIAL_FEEDBACK,
        "failure_diagnostic": {"field": "measurement_ref", "reason": reason},
    }
    assert _agent_receipts.retryable_response(run, reviewer_leaf, failure) is expected
    assert _agent_receipts.retryable_response(run, writer_leaf, failure) is False


@pytest.mark.parametrize("workflow_name", ["training-optimization-loop", "training-optimization-fork"])
def test_missing_measurement_provider_diagnostic_emitted_upfront(tmp_path: Path, workflow_name: str) -> None:
    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"train.py": "VALUE = 1\n"})
    projects.create(state, "opt-diag", repo)
    config: dict[str, Any] = {
        "project": "opt-diag",
        "workflow": workflow_name,
        "workspace_dir": str(repo),
        "goal": "Optimize throughput",
    }

    preview = engine.preview_start(state, raw_config=config)
    preview_diags = [d for d in preview["diagnostics"] if d["code"] == "missing_measurement_provider"]
    assert len(preview_diags) == 1
    assert preview_diags[0]["severity"] == "warning"
    assert "advance_incumbent" in preview_diags[0]["message"]

    admitted = engine.start_run(state, raw_config=config, options=StartOptions(auto_advance=False))
    admitted_diags = [d for d in admitted["admission"]["diagnostics"] if d["code"] == "missing_measurement_provider"]
    assert len(admitted_diags) == 1
    assert admitted_diags[0]["severity"] == "warning"
    assert "--measurement-provider" in admitted_diags[0]["message"]

    # Non-trial workflow does not emit missing_measurement_provider.
    dev_cfg = {
        "project": "opt-diag",
        "workflow": "dev-loop",
        "workspace_dir": str(repo),
        "goal": "Refactor helper",
    }
    dev_admitted = engine.start_run(state, raw_config=dev_cfg, options=StartOptions(auto_advance=False))
    assert not any(d["code"] == "missing_measurement_provider" for d in dev_admitted["admission"]["diagnostics"])


def test_missing_measurement_provider_not_emitted_when_provider_supplied(tmp_path: Path) -> None:
    class _DummyProvider:
        provider = "dummy"

        def submit(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

        def lookup(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

        def cancel(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

        def collect(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"train.py": "VALUE = 1\n"})
    projects.create(state, "opt-prov", repo)
    config = {
        "project": "opt-prov",
        "workflow": "training-optimization-loop",
        "workspace_dir": str(repo),
        "goal": "Optimize throughput",
    }
    admitted = engine.start_run(
        state,
        raw_config=config,
        options=StartOptions(auto_advance=False, measurement_provider=cast(MeasurementProvider, _DummyProvider())),
    )
    assert not any(d["code"] == "missing_measurement_provider" for d in admitted["admission"]["diagnostics"])


@pytest.mark.parametrize(
    ("first_disposition", "expected_reason"),
    [
        ("advance_incumbent", "invalid_measurement_ref"),
        ("diagnostic_only", "diagnostic_only_requires_unchanged_commit"),
    ],
)
def test_trial_review_invalid_disposition_auto_retries_and_recovers(
    tmp_path: Path, first_disposition: str, expected_reason: str,
) -> None:
    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    baseline = init_git_repo(repo, {"train.py": "VALUE = 1\n"})
    projects.create(state, "opt-retry", repo)
    review_calls: list[str] = []

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["path"] == "root/execute":
            commit_files(repo, "candidate edit", {"train.py": "VALUE = 2\n"})
            return {"status": "succeeded", "result": {"summary": "Edited train.py"}}
        review_calls.append(req["task_text"])
        if len(review_calls) == 1:
            payload = {
                "candidate_disposition": first_disposition,
                "measurement_ref": None,
                "measured_delta_summary": "No host measurement available.",
                "falsified_constraints": [],
            }
            return {
                "status": "succeeded",
                "result": {
                    "summary": "Initial trial review",
                    "decision": "approve",
                    "artifacts": {"response": json.dumps(payload)},
                },
            }
        # Second attempt receives the exact host diagnostic and falls back cleanly to discard_to_incumbent.
        assert expected_reason in req["task_text"]
        payload = {
            "candidate_disposition": "discard_to_incumbent",
            "measurement_ref": None,
            "measured_delta_summary": "No host measurement_ref; discarding to incumbent.",
            "falsified_constraints": ["missing host measurement_ref"],
        }
        return {
            "status": "succeeded",
            "result": {
                "summary": "Corrected trial review",
                "decision": "request-changes",
                "artifacts": {"response": json.dumps(payload)},
            },
        }

    run = engine.start_run(
        state,
        raw_config={
            "project": "opt-retry",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo),
            "goal": "Test auto-retry on invalid_trial_feedback",
            "budget": {"max_rounds": 1},
        },
        options=StartOptions(leaf_runner=runner),
    )
    assert len(review_calls) == 2
    assert run["node_states"]["root/review"]["status"] == "completed"
    assert run["node_states"]["root/review"].get("failure_kind") is None
    assert run["working_incumbent_head"] == baseline
    events = engine.read_run_events(state, run["run_id"])["events"]
    retry_events = [ev for ev in events if ev["event"] == _provenance.RESPONSE_RETRY_EVENT]
    assert len(retry_events) == 1
    assert retry_events[0]["details"]["node"] == "root/review"


def test_advance_incumbent_without_measurement_ref_still_fails_closed_after_retry_exhausted(tmp_path: Path) -> None:
    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    baseline = init_git_repo(repo, {"train.py": "VALUE = 1\n"})
    projects.create(state, "opt-closed", repo)
    review_calls = 0

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        nonlocal review_calls
        if req["leaf"]["path"] == "root/execute":
            commit_files(repo, "candidate edit", {"train.py": "VALUE = 2\n"})
            return {"status": "succeeded", "result": {"summary": "Edited train.py"}}
        review_calls += 1
        payload = {
            "candidate_disposition": "advance_incumbent",
            "measurement_ref": None,
            "measured_delta_summary": "Trying to advance without host measurement.",
            "falsified_constraints": [],
        }
        return {
            "status": "succeeded",
            "result": {
                "summary": "Unmeasured advance attempt",
                "decision": "approve",
                "artifacts": {"response": json.dumps(payload)},
            },
        }

    run = engine.start_run(
        state,
        raw_config={
            "project": "opt-closed",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo),
            "goal": "Ensure advance_incumbent stays fail-closed without measurement_ref",
            "budget": {"max_rounds": 1},
        },
        options=StartOptions(leaf_runner=runner),
    )
    assert review_calls == 2  # initial attempt + 1 bounded retry
    assert run["status"] == "failed"
    assert run["working_incumbent_head"] == baseline
    assert run["node_states"]["root/review"]["failure_kind"] == _agent_receipts.INVALID_TRIAL_FEEDBACK
    assert run["node_states"]["root/review"]["failure_diagnostic"]["reason"] == "invalid_measurement_ref"
