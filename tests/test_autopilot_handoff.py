"""Tests for Autopilot proposal-to-execution handoff bundles and evidence return verification."""

from __future__ import annotations

import copy
import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fixtures import autopilot_support as persistence
from fixtures.autopilot_support import install_reader, install_training_dag, make_project, mutate_run, write_stub_cli
from fixtures.workflow_support import canonical as canonical_json_bytes
from fixtures.workflow_support import sha as canonical_sha256

import ergora.agents.runs as agent_runs
import ergora.definitions.workflows as workflow_definitions
from ergora.agents.attempts import invocation
from ergora.autopilot import handoff
from ergora.autopilot.attempts import _completion
from ergora.autopilot.coordination import _scheduler, engine, observer_input
from ergora.autopilot.dispatch import _dispatch, _invocation
from ergora.autopilot.exports import _handoff_evidence, _handoff_files
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import _types, profiles
from ergora.autopilot.prompts import _task_context, _tickets
from ergora.autopilot.settlement import _settlement
from ergora.autopilot.state import _events, _evidence, _owner_receipts, _store
from ergora.configuration import projects
from ergora.definitions import agents as agent_definitions
from ergora.evidence import agent_sources
from ergora.interfaces import cli
from ergora.interfaces.terminal import autopilot_cli
from ergora.storage import assets
from ergora.storage.state import State


def _handoff_project(tmp_path: Path) -> tuple[State, Path]:
    state, repo = make_project(tmp_path, notes="Baseline step time: 420ms.\n")
    (repo / "src").mkdir()
    (repo / "src" / "trainer.py").write_text("def step():\n    return 1\n", encoding="utf-8")
    return state, repo


def _training_project(tmp_path: Path) -> tuple[State, Path]:
    state, repo = _handoff_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    return state, repo


_DEMO_BASELINE_SHA = "a" * 64
_DEMO_SOURCE_SHA = "b" * 64
_DEMO_FLOW_MAP_RESPONSE = json.dumps(
    {
        "schema_version": 1,
        "kind": "training-flow-map",
        "baseline_sha256": _DEMO_BASELINE_SHA,
        "source_sha256": _DEMO_SOURCE_SHA,
        "map": "Step 1: forward -> backward -> allreduce overlap boundary verified",
    },
    sort_keys=True,
)


def _install_stub_backends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reviewer_verdict: str = "approve",
                           request_first_revision: bool = False, reviewer_response: str = "Verified paired A/B plan and invariant coverage") -> Path:
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(exist_ok=True)
    prompt_log = tmp_path / "stub-prompts.jsonl"

    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys
prompt = sys.stdin.read()
target = next((line.split()[2] for line in prompt.splitlines() if line.startswith("Target Leaf: ")), "")
with pathlib.Path({str(prompt_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "codex", "prompt": prompt}}) + "\\n")
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
response = {_DEMO_FLOW_MAP_RESPONSE!r} if target == "root/flow/map" else "Proposed bounded overlap candidate with zero semantic drift"
result = {{
    "summary": "Structured proposal candidate ready for paired measurement",
    "artifacts": {{"response": response}},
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
result = {{
    "summary": "Supply the missing measurement" if {request_first_revision!r} and "(round 1/" in prompt else "Independent review approved candidate and measurement plan",
    "decision": "request-changes" if {request_first_revision!r} and "(round 1/" in prompt else {reviewer_verdict!r},
    "artifacts": {{"response": {reviewer_response!r}}},
}}
print(json.dumps({{"type": "result", "structured_output": result, "is_error": False}}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
    return prompt_log


def _install_inprocess_backends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reviewer_verdict: str = "approve",
    request_first_revision: bool = False, reviewer_response: str = "Verified paired A/B plan and invariant coverage",
    review=None,
) -> Path:
    """Substitute only the model call. Native receipt publication and replay still read disk."""
    from ergora.agents.backend_adapters import registry as agent_backends

    prompt_log = tmp_path / "stub-prompts.jsonl"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    def invoke(binding, role, prompt, cwd, output, *args, **kwargs):
        tool = binding["tool"]
        assert tool in ("codex", "claude-code")
        with prompt_log.open("a", encoding="utf-8") as log:
            log.write(json.dumps({"tool": "claude" if tool == "claude-code" else tool, "prompt": prompt}) + "\n")
        if tool == "codex":
            flow = "Target Leaf: root/flow/map " in prompt
            response = _DEMO_FLOW_MAP_RESPONSE if flow else "Proposed bounded overlap candidate with zero semantic drift"
            result = {"summary": "Structured proposal candidate ready for paired measurement", "artifacts": {"response": response}}
            events = [{"type": "turn.started"}, {"type": "turn.completed"}]
        else:
            revise = request_first_revision and "(round 1/" in prompt
            result = review(prompt) if review else {
                "summary": "Supply the missing measurement" if revise else "Independent review approved candidate and measurement plan",
                "decision": "request-changes" if revise else reviewer_verdict,
                "artifacts": {"response": reviewer_response},
            }
            events = [{"type": "result", "structured_output": result, "is_error": False}]
        output.mkdir()
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        raw = json.dumps(result).encode()
        (output / "result.json").write_bytes(raw)
        (output / "stdout.txt").write_bytes(b"".join(json.dumps(event).encode() + b"\n" for event in events))
        return invocation.record_telemetry(
            {"status": "succeeded", "result_sha256": hashlib.sha256(raw).hexdigest()},
            output, agent_backends.for_binding(binding),
        )

    monkeypatch.setattr(invocation, "invoke", invoke)
    return prompt_log


def _training_run_config(
    *,
    auto_accept: bool = False,
    extra: dict[str, Any] | None = None,
    workflow: str = "test-training-dag",
) -> dict[str, Any]:
    merged_extra: dict[str, Any] = {
        "baseline": {"raw_sha256": _DEMO_BASELINE_SHA},
        "source": {"source_sha256": _DEMO_SOURCE_SHA},
        **(extra if extra is not None else {"global_batch_size": 128, "precision": "bf16"}),
    }
    return {
        "project": "demo-proj",
        "workflow": workflow,
        "mode": "text-only",
        "goal": "Reduce forward-pass latency with bounded paired A/B verification",
        "auto_accept": auto_accept,
        "budget": {"max_rounds": 2},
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
        "inputs": {
            "context_files": ["notes.md"],
            "extra": merged_extra,
        },
    }


def _run_accepted_proposal(
    state: State,
    *,
    auto_accept: bool = False,
    extra: dict[str, Any] | None = None,
    workflow: str = "test-training-dag",
) -> dict[str, Any]:
    run = engine.start_run(
        state,
        raw_config=_training_run_config(auto_accept=auto_accept, extra=extra, workflow=workflow),
    )
    if auto_accept:
        assert run["status"] == "completed"
        return run
    assert run["status"] == "awaiting_acceptance"
    decision_id = run["pending_decision"]["decision_id"]
    done = engine.decide_run(
        state,
        run["run_id"],
        "approve",
        engine.DecisionOptions(note="Accepted for explicit handoff", expected_decision_id=decision_id),
    )
    assert done["status"] == "completed"
    return done


def _resign_handoff(path: Path, base_doc: dict[str, Any], mutator: Any) -> None:
    doc = copy.deepcopy(base_doc)
    mutator(doc)
    body = {k: v for k, v in doc.items() if k != "handoff_sha256"}
    persisted = {**body, "handoff_sha256": canonical_sha256(body)}
    path.write_text(json.dumps(persisted, sort_keys=True) + "\n", encoding="utf-8")


def _resign_evidence_packet(path: Path, base_doc: dict[str, Any], mutator: Any) -> None:
    doc = copy.deepcopy(base_doc)
    mutator(doc)
    core = {k: v for k, v in doc.items() if k not in ("evidence_sha256", "next_round_inputs", "packet_sha256")}
    evidence_sha = canonical_sha256(core)
    doc["evidence_sha256"] = evidence_sha
    packet_body = {k: v for k, v in doc.items() if k != "packet_sha256"}
    persisted = {**packet_body, "packet_sha256": canonical_sha256(packet_body)}
    path.write_text(json.dumps(persisted, sort_keys=True) + "\n", encoding="utf-8")


def _install_single_reviewer_workflow(state: State, tmp_path: Path, requirement: str) -> str:
    from fixtures import workflow_support

    from ergora.definitions import agents

    agent = agents.import_bundle(state, workflow_support.EXAMPLES / "agents/architecture-reviewer")
    workflow = f"{requirement}-review-only"
    doc = workflow_support.definition(
        workflow,
        [{**workflow_support.leaf("review", workflow_support.ref(agent, "agent")), "review_requirement": requirement}],
    )
    workflow_definitions.import_bundle(state, workflow_support.write_bundle(tmp_path / "workflow", doc))
    return workflow


def _omit_review_requirements(doc: dict[str, Any]) -> None:
    for leaf in doc["leaves"]:
        leaf.pop("review_requirement", None)
    report = doc["acceptance_report"]
    for row in report["review_verdicts"]:
        row.pop("review_requirement")
    report["all_reviews_approved"] = True
    if doc["pending_decision"] is not None:
        doc["pending_decision"]["all_reviews_approved"] = True


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize(("requirement", "approved"), [("advisory", False), ("required", True)])
def test_resume_final_checkpoint_respects_review_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requirement: str, approved: bool,
) -> None:
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, requirement)
    run = engine.start_run(state, raw_config=_training_run_config(workflow=workflow))
    assert run["status"] == "awaiting_acceptance"
    run_id = run["run_id"]
    updated = engine.set_checkpoint(
        state,
        run_id,
        "final_accept",
        mode="auto",
        options=engine.CheckpointOptions(expected_decision_id=run["pending_decision"]["decision_id"]),
    )
    resumed = engine.advance_run(state, run_id)
    assert updated["checkpoint_changes"][-1]["released_paused_checkpoint"] is approved
    assert resumed["status"] == ("completed" if approved else "awaiting_acceptance")
    assert resumed["acceptance_report"]["all_reviews_approved"] is approved
    assert resumed["acceptance_report"]["review_verdicts"] == [
        {"node": "review", "verdict": "approve", "review_requirement": requirement},
    ]
    if not approved:
        assert resumed["pending_decision"]["all_reviews_approved"] is False
        assert resumed["pending_decision"]["decision_id"] == run["pending_decision"]["decision_id"]
        accepted = engine.decide_run(state, run_id, "approve")
        assert accepted["status"] == "completed"
        assert accepted["acceptance_report"]["all_reviews_approved"] is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_same_round_rearmed_final_accept_generates_distinct_decision_id_and_rejects_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1: Re-arming final_accept in the same round after a checkpoint release must issue a new decision_id."""
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    first_paused = engine.start_run(state, raw_config=_training_run_config(workflow=workflow))
    assert first_paused["status"] == "awaiting_acceptance"
    run_id = first_paused["run_id"]
    first_id = first_paused["pending_decision"]["decision_id"]

    released = engine.set_checkpoint(
        state,
        run_id,
        "final_accept",
        mode="auto",
        options=engine.CheckpointOptions(expected_decision_id=first_id),
    )
    assert released["status"] == "running" and released["pending_decision"] is None
    assert released["checkpoint_changes"][-1]["released_paused_checkpoint"] is True

    rearmed = engine.set_checkpoint(state, run_id, "final_accept", mode="human")
    assert rearmed["round"] == first_paused["round"]
    second_paused = engine.advance_run(state, run_id)
    assert second_paused["status"] == "awaiting_acceptance"
    second_id = second_paused["pending_decision"]["decision_id"]
    assert second_id != first_id

    # Replaying first_id must fail closed; second_id releases cleanly
    with pytest.raises(engine.AutopilotConflictError):
        engine.set_checkpoint(
            state,
            run_id,
            "final_accept",
            mode="auto",
            options=engine.CheckpointOptions(expected_decision_id=first_id),
        )
    final_released = engine.set_checkpoint(
        state,
        run_id,
        "final_accept",
        mode="auto",
        options=engine.CheckpointOptions(expected_decision_id=second_id),
    )
    assert final_released["status"] == "running" and final_released["pending_decision"] is None
    assert final_released["checkpoint_changes"][-1]["released_paused_checkpoint"] is True
    completed = engine.advance_run(state, run_id)
    assert completed["status"] == "completed"


@pytest.mark.parametrize(("action", "requirement"), [
    ("revise", "required"), ("extend", "required"), ("revise", "advisory"),
])
def test_operator_revision_preserves_required_blockers_alongside_user_note(tmp_path, monkeypatch, action, requirement):
    state, _ = _handoff_project(tmp_path)
    workflow = _install_single_reviewer_workflow(state, tmp_path, requirement)
    config = _training_run_config(workflow=workflow)
    if action == "extend":
        config["budget"]["max_rounds"] = 1
    problem = "P1 Preserve the authenticated receipt across retries"
    guidance = "Keep the retry budget unchanged"
    log = _install_inprocess_backends(tmp_path, monkeypatch, request_first_revision=True,
                                       reviewer_response="details\n" * 2000 + problem)
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "awaiting_acceptance" and run["round"] == 1
    revised = engine.decide_run(
        State(state.root), run["run_id"], action, engine.DecisionOptions(
            note=guidance, max_rounds=2 if action == "extend" else None,
            expected_decision_id=run["pending_decision"]["decision_id"],
        ),
    )
    assert revised["status"] == "awaiting_acceptance" and revised["round"] == 2
    first, second = [json.loads(line)["prompt"] for line in log.read_text().splitlines()]
    assert guidance in second and guidance not in first and problem not in first
    assert (problem in second) is (requirement == "required")


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize("transition", ["checkpoint", "decision", "advance"])
def test_final_acceptance_rejects_conflicting_review_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transition: str,
) -> None:
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "advisory")
    run_id = engine.start_run(state, raw_config=_training_run_config(workflow=workflow))["run_id"]

    def contradict_manifest(doc: dict[str, Any]) -> None:
        doc["leaves"][0]["review_requirement"] = "required"
        if transition == "advance":
            doc.update(status="running", pending_decision=None, acceptance_report=None)
            doc["checkpoints"]["final_accept"]["mode"] = "auto"

    historical = mutate_run(state, run_id, contradict_manifest)
    with pytest.raises(ValueError, match="review_requirement.*frozen manifest"):
        if transition == "checkpoint":
            engine.set_checkpoint(state, run_id, "final_accept", mode="auto")
        elif transition == "decision":
            engine.decide_run(state, run_id, "approve")
        else:
            engine.advance_run(state, run_id)
    assert engine.inspect_run(state, run_id)["fencing_epoch"] == historical["fencing_epoch"]


@pytest.mark.usefixtures("supported_headless_preflight")
def test_advance_rejects_missing_frozen_reviewer(tmp_path: Path) -> None:
    state, _ = _handoff_project(tmp_path)
    omitted = "root/architecture"

    def review(request: dict[str, Any]) -> dict[str, Any]:
        verdict = "request-changes" if request["leaf"]["path"] == omitted else "approve"
        return {"status": "succeeded", "result": {"verdict": verdict}}

    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "engineering-review",
            "goal": "Review the candidate",
            "auto_accept": True,
            "budget": {"max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=review),
    )
    assert run["status"] == "awaiting_acceptance"
    assert run["node_states"][omitted]["verdict"] == "request-changes"

    def omit_reviewer(doc: dict[str, Any]) -> None:
        doc["leaves"] = [leaf for leaf in doc["leaves"] if leaf["path"] != omitted]
        doc.update(status="running", pending_decision=None, acceptance_report=None)

    saved = mutate_run(state, run["run_id"], omit_reviewer)
    assert saved["leaves"] and all(
        leaf["review_requirement"] == "required" and saved["node_states"][leaf["path"]]["verdict"] == "approve"
        for leaf in saved["leaves"]
    )
    with pytest.raises(ValueError, match="reviewer leaves differ from frozen manifest reviewers"):
        engine.advance_run(state, run["run_id"], leaf_runner=review)
    assert engine.inspect_run(state, run["run_id"])["fencing_epoch"] == saved["fencing_epoch"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_final_checkpoint_verifies_frozen_manifest_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "advisory")
    run_id = engine.start_run(state, raw_config=_training_run_config(workflow=workflow))["run_id"]
    run_dir = state.root / "autopilot" / "runs" / run_id
    manifest = run_dir / "manifest" / "manifest.json"
    manifest.write_bytes(manifest.read_bytes() + b"\n")

    with pytest.raises(ValueError, match="frozen manifest digest mismatch"):
        engine.set_checkpoint(state, run_id, "final_accept", mode="auto")


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize("auto,malformed", [(True, "architecture"), (False, "architecture"), (True, "correctness")])
def test_mixed_review_quarantines_only_advisory_gaps(tmp_path, monkeypatch, auto, malformed):
    from fixtures import workflow_support

    from ergora.definitions import agents

    state, _ = _handoff_project(tmp_path)
    agent = agents.import_bundle(state, workflow_support.EXAMPLES / "agents/architecture-reviewer")
    ref = workflow_support.ref(agent, "agent")
    doc = workflow_support.definition("mixed-review", [
        workflow_support.leaf("correctness", ref),
        {**workflow_support.leaf("architecture", ref), "review_requirement": "advisory"},
    ])
    doc["response_contract"] = "engineering-review-v1"
    workflow_definitions.import_bundle(state, workflow_support.write_bundle(tmp_path / "workflow", doc))

    def review(prompt):
        clean = json.dumps({"findings": [], "evidence": [], "limitations": []})
        response = "invalid" if f"Target Leaf: root/{malformed} " in prompt else clean
        return {"summary": "Reviewed", "decision": "approve", "artifacts": {"response": response}}

    _install_inprocess_backends(tmp_path, monkeypatch, review=review)
    run = engine.start_run(state, raw_config=_training_run_config(auto_accept=auto, workflow=doc["id"]))
    run_id = run["run_id"]
    report = run["acceptance_report"]
    assert [r["node"] for r in report["review_verdicts"] if r.get("review_contract_gap")] == [malformed]
    if malformed == "correctness":
        assert not report["all_reviews_approved"] and run["status"] == "awaiting_acceptance"
        assert "approve" not in run["pending_decision"]["options"]
        with pytest.raises(ValueError):
            engine.decide_run(state, run_id, "approve")
        return
    assert report["all_reviews_approved"]
    advisory = next(item for item in report["review_verdicts"] if item["node"] == "architecture")
    assert advisory["verdict"] == "unknown"
    assert next(item for item in report["leaf_results"] if item["node"] == "root/architecture")["verdict"] == "approve"
    if not auto:
        assert run["status"] == "awaiting_acceptance"
        run = engine.decide_run(state, run_id, "approve")
    assert run["status"] == "completed"
    projection = observer_input.read_incident_projection(state, run_id)
    assert projection["completeness"] == "verified"
    assert projection["outcome"]["all_reviews_approved"] is True
    assert projection["outcome"]["verdicts"]["root/architecture"] == "unknown"
    accepted = handoff.export_execution_handoff(state, run_id, kind="development-work")["acceptance"]
    assert accepted["all_reviews_approved"] and accepted["review_verdicts"] == report["review_verdicts"]
    index = report["review_verdicts"].index(advisory)
    mutate_run(state, run_id, lambda d: d["acceptance_report"]["review_verdicts"][index].update(verdict="approve"))
    with pytest.raises(ValueError, match="review_verdicts"):
        handoff.export_execution_handoff(state, run_id, kind="development-work")


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_handoff_binds_advisory_review_to_frozen_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "advisory")
    run = _run_accepted_proposal(state, workflow=workflow)
    run_id = run["run_id"]
    state_path = state.root / "autopilot" / "runs" / run_id
    original_state = persistence.document(state_path)

    exported = handoff.export_execution_handoff(state, run_id, kind="development-work")
    assert exported["acceptance"]["source"] == "human_final_accept"
    assert exported["acceptance"]["all_reviews_approved"] is False
    assert handoff.inspect_handoff(state, run_id, exported["handoff_id"]) == exported

    for mutate, message in (
        (lambda doc: doc["leaves"][0].update(review_requirement="required"), "differs from frozen manifest instance"),
        (
            lambda doc: doc["acceptance_report"]["review_verdicts"][0].update(review_requirement="required"),
            "acceptance_report.review_verdicts",
        ),
        (
            lambda doc: doc["acceptance_report"]["review_verdicts"][0].pop("review_requirement"),
            "acceptance_report.review_verdicts",
        ),
        (lambda doc: doc["acceptance_report"].update(all_reviews_approved=True), "acceptance_report.all_reviews_approved"),
    ):
        persistence.replace_document(state_path, original_state)
        mutate_run(state, run_id, mutate)
        with pytest.raises(ValueError, match=message):
            handoff.export_execution_handoff(state, run_id, kind="development-work")


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize(("requirement", "auto_accept"), [("advisory", False), ("required", True)])
def test_handoff_rejects_missing_review_requirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requirement: str, auto_accept: bool,
) -> None:
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, requirement)
    run_id = _run_accepted_proposal(state, auto_accept=auto_accept, workflow=workflow)["run_id"]
    mutate_run(state, run_id, _omit_review_requirements)
    with pytest.raises(ValueError, match="review_requirement|review_verdicts|all_reviews_approved"):
        handoff.export_execution_handoff(state, run_id, kind="development-work")


def _build_nested_dict(levels: int) -> dict[str, Any]:
    node: Any = 1
    for idx in range(levels - 1):
        node = {f"k{idx}": node}
    assert isinstance(node, dict)
    return node


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_zero_review_specialist_requires_human_acceptance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    # Pure read-only 0-reviewer workflow auto-completes when auto_accept=True, but execution handoff still fails closed.
    auto_run = engine.start_run(
        state, raw_config=_training_run_config(auto_accept=True, workflow=install_reader(state, tmp_path, "plan")),
    )
    assert auto_run["status"] == "completed"
    assert auto_run["acceptance_report"]["review_verdicts"] == []
    assert auto_run["acceptance_report"]["all_reviews_approved"] is False
    with pytest.raises(ValueError, match="final acceptance|independent reviewer approval"):
        handoff.export_execution_handoff(state, auto_run["run_id"], kind="development-work")

    # Default auto_accept=False pauses for human acceptance and unlocks execution handoff after explicit approval.
    run = engine.start_run(
        state, raw_config=_training_run_config(auto_accept=False, workflow=install_reader(state, tmp_path, "plan")),
    )
    assert run["status"] == "awaiting_acceptance"
    assert run["acceptance_report"]["review_verdicts"] == []
    assert run["acceptance_report"]["all_reviews_approved"] is False
    assert "approve" in run["pending_decision"]["options"]
    run_id = run["run_id"]
    decision_id = run["pending_decision"]["decision_id"]
    accepted = engine.decide_run(
        state, run_id, "approve", engine.DecisionOptions(expected_decision_id=decision_id),
    )
    assert accepted["acceptance_report"]["all_reviews_approved"] is False
    assert accepted["manifest_digest"] == run["manifest_digest"]
    assert accepted["preview_sha256"] == run["preview_sha256"]
    assert accepted["decision_history"][-1]["decision_id"] == decision_id
    exported = handoff.export_execution_handoff(state, run_id, kind="development-work")
    assert exported["acceptance"]["source"] == "human_final_accept"
    assert exported["acceptance"]["all_reviews_approved"] is False
    assert exported["payload"]["scope"]["all_reviews_approved"] is False
    assert exported["execution_authorized"] is False
    assert handoff.inspect_handoff(state, run_id, exported["handoff_id"]) == exported


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_zero_review_handoff_cannot_claim_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    run = _run_accepted_proposal(state, workflow=install_reader(state, tmp_path, "plan"))
    run_id = run["run_id"]
    state_path = state.root / "autopilot" / "runs" / run_id
    original_bytes = persistence.document(state_path)
    exported = handoff.export_execution_handoff(state, run_id, kind="training-experiment")
    assert exported["fencing_epoch"] == run["fencing_epoch"]
    assert exported["acceptance"]["report_sha256"] == canonical_sha256(run["acceptance_report"])
    assert exported["acceptance"]["source"] == "human_final_accept"
    assert exported["acceptance"]["all_reviews_approved"] is False
    assert exported["payload"]["proposed_candidate_summary"]["all_reviews_approved"] is False
    assert exported["execution_authorized"] is False
    assert handoff.inspect_handoff(state, run_id, exported["handoff_id"]) == exported

    def old_handoff_review(doc: dict[str, Any]) -> None:
        doc["acceptance"]["all_reviews_approved"] = True
        doc["payload"]["proposed_candidate_summary"]["all_reviews_approved"] = True

    def incorrect_verdicts(doc: dict[str, Any]) -> None:
        doc["acceptance"]["review_verdicts"] = [{"node": "synthesize", "verdict": "approve"}]

    def forged_summary(doc: dict[str, Any]) -> None:
        doc["payload"]["proposed_candidate_summary"]["review_verdicts"] = [{"node": "absent", "verdict": "approve"}]

    handoff_path = Path(exported["path"])
    original_handoff = json.loads(handoff_path.read_bytes())
    for historical_projection in (old_handoff_review, incorrect_verdicts, forged_summary):
        _resign_handoff(handoff_path, original_handoff, historical_projection)
        old_handoff_bytes = handoff_path.read_bytes()
        listed, = handoff.list_handoffs(state, run_id)
        assert listed["handoff_id"] == exported["handoff_id"]
        assert listed["acceptance_verified"] is False and listed["all_reviews_approved"] is listed["review_outcome"] is None
        with pytest.raises(ValueError, match="verified acceptance"):
            handoff.inspect_handoff(state, run_id, exported["handoff_id"])
        assert handoff_path.read_bytes() == old_handoff_bytes
    assert persistence.document(state_path) == original_bytes

    def old_auto_review(doc: dict[str, Any]) -> None:
        doc["decision_history"] = []
        doc["acceptance_report"]["all_reviews_approved"] = True
        doc["checkpoints"]["final_accept"] = {"mode": "auto", "when": "after"}

    mutate_run(state, run_id, old_auto_review)
    old_auto_bytes = persistence.document(state_path)
    with pytest.raises(ValueError, match="all_reviews_approved"):
        handoff.export_execution_handoff(state, run_id, kind="training-experiment")
    assert persistence.document(state_path) == old_auto_bytes


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_measured_zero_review_cannot_use_cached_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, repo = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    evidence = repo / "measured.txt"
    evidence.write_text("Original operator-attested timing.\n", encoding="utf-8")
    run = engine.start_run(
        state,
        raw_config=_training_run_config(
            workflow=install_reader(state, tmp_path, "plan"), extra={"review_stage": "measured-adoption"},
        ),
        options=engine.StartOptions(evidence_files=(evidence,)),
    )
    assert run["acceptance_report"]["measured_adoption_eligible"] is False
    assert "approve" not in run["pending_decision"]["options"]
    run_id = run["run_id"]
    decision = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"])
    with pytest.raises(ValueError, match="measured-adoption"):
        engine.decide_run(state, run_id, "approve", decision)

    # Substitute only the independent measured-evidence gate to exercise the review gate as well.
    trusted = {
        **run["acceptance_report"]["evidence_trust"],
        "measured_adoption_eligible": True,
        "verified_by_training_readback": True,
        "evidence_trust_level": "verified_training_readback",
        "measured_adoption_status": "verified",
    }
    monkeypatch.setattr(_admission, "evaluate_evidence_trust", lambda _: trusted)
    mutate_run(state, run_id, lambda doc: doc["acceptance_report"].update(all_reviews_approved=True))
    with pytest.raises(ValueError, match="without independent reviewer approval"):
        engine.decide_run(state, run_id, "approve", decision)
    assert engine.inspect_run(state, run_id)["status"] == "awaiting_acceptance"


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real on-disk leaf receipts")
def test_export_training_and_development_handoffs_from_accepted_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _training_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)

    train_run = _run_accepted_proposal(state, auto_accept=False)
    export_dir = tmp_path / "exports" / "train-round-1"
    ho_train = handoff.export_execution_handoff(
        state,
        train_run["run_id"],
        kind="training-experiment",
        output_dir=export_dir,
        notes="Prepare paired bf16 run under registered runner",
    )

    assert ho_train["schema_version"] == 1
    assert ho_train["kind"] == "autopilot-execution-handoff"
    assert ho_train["handoff_kind"] == "training-experiment"
    assert ho_train["execution_authorized"] is False
    assert ho_train["acceptance"]["source"] == "human_final_accept"
    assert len(ho_train["leaf_receipts"]) == 5
    active_stages = [leaf["short_path"] for leaf in train_run["leaves"]]
    assert [item["short_node"] for item in ho_train["leaf_receipts"]] == active_stages
    for receipt in ho_train["leaf_receipts"]:
        disk_file = state.root / receipt["result_relpath"]
        assert receipt["result_sha256"] == hashlib.sha256(disk_file.read_bytes()).hexdigest()

    payload = ho_train["payload"]
    assert payload["predecessor_stages"] == {"expected": active_stages, "present": active_stages, "missing": []}
    assert payload["execution_authorized"] is False
    assert payload["experiment_draft_scaffold"]["contract_approved"] is False
    assert payload["experiment_draft_scaffold"]["execution"] == {"operation": "full-verify"}
    assert any("original Job receipts" in gate for gate in payload["required_operator_gates"])

    stored_path = Path(ho_train["path"])
    exported_path = Path(ho_train["exported_path"])
    assert stored_path.read_bytes() == exported_path.read_bytes()
    assert "path" not in json.loads(exported_path.read_text(encoding="utf-8"))

    # Overwrite, symlink, grandparent symlink, .. traversal, and internal handoffs dir all refused
    with pytest.raises(ValueError, match="Refusing to overwrite existing handoff"):
        handoff.export_execution_handoff(state, train_run["run_id"], kind="training-experiment", output_dir=export_dir)

    real_gp = tmp_path / "real-gp"
    (real_gp / "sub").mkdir(parents=True)
    sym_gp = tmp_path / "sym-gp"
    sym_gp.symlink_to(real_gp)
    for bad_out, reason in (
        (sym_gp, "Refusing symlink"),
        (sym_gp / "sub" / "nested-out", "Refusing symlink"),
        (tmp_path / "exports" / ".." / "escaped", "traversal segments"),
        (stored_path.parent, "inside the run's internal handoffs directory"),
        (stored_path.parent / "sub-dir", "inside the run's internal handoffs directory"),
    ):
        with pytest.raises(ValueError, match=reason):
            handoff.export_execution_handoff(state, train_run["run_id"], kind="training-experiment", output_dir=bad_out)

    # Auto-accepted development-work handoff with explicit scope and strict allowed_paths validation
    dev_run = _run_accepted_proposal(
        state,
        auto_accept=True,
        extra={
            "allowed_paths": ["src/trainer.py", "notes.md"],
            "acceptance": ["All unit tests pass"],
            "constraints": ["Keep public API unchanged"],
        },
    )
    ho_dev = handoff.export_execution_handoff(state, dev_run["run_id"], kind="development-work")
    assert ho_dev["execution_authorized"] is False
    assert ho_dev["acceptance"]["source"] == "auto_accept"
    assert ho_dev["payload"]["scope"]["allowed_paths"] == ["notes.md", "src/trainer.py"]
    assert ho_dev["payload"]["stage_receipts"]["planning"]
    assert ho_dev["payload"]["stage_receipts"]["contract"]
    assert ho_dev["payload"]["stage_receipts"]["review"]
    gates = ho_dev["payload"]["required_operator_gates"]
    assert any("prepare_sha256" in gate and "preview_sha256" in gate for gate in gates)
    assert all("ergora run development" not in gate for gate in gates)

    with pytest.raises(ValueError, match="Unsupported handoff kind"):
        handoff.export_execution_handoff(state, dev_run["run_id"], kind="arbitrary-shell")

    # Non-list allowed_paths fails closed instead of silently falling back
    mutate_run(
        state,
        dev_run["run_id"],
        lambda doc: doc["initial_context"]["extra"].update(allowed_paths="src/trainer.py"),
    )
    with pytest.raises(ValueError, match="allowed_paths must be a list"):
        handoff.export_execution_handoff(state, dev_run["run_id"], kind="development-work")


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_export_rejects_ineligible_statuses_and_forged_acceptance_provenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)

    awaiting = engine.start_run(state, raw_config=_training_run_config(auto_accept=False))
    with pytest.raises(ValueError, match="not eligible for execution handoff"):
        handoff.export_execution_handoff(state, awaiting["run_id"], kind="training-experiment")

    aborted = engine.decide_run(
        state,
        awaiting["run_id"],
        "abort",
        engine.DecisionOptions(note="Abort", expected_decision_id=awaiting["pending_decision"]["decision_id"]),
    )
    with pytest.raises(ValueError, match="not eligible for execution handoff"):
        handoff.export_execution_handoff(state, aborted["run_id"], kind="training-experiment")

    running_run = engine.start_run(
        state,
        raw_config=_training_run_config(auto_accept=False),
        options=engine.StartOptions(auto_advance=False),
    )
    with pytest.raises(ValueError, match="not eligible for execution handoff"):
        handoff.export_execution_handoff(state, running_run["run_id"], kind="training-experiment")
    engine.stop_run(state, running_run["run_id"], reason="Operator halted")
    with pytest.raises(ValueError, match="not eligible for execution handoff"):
        handoff.export_execution_handoff(state, running_run["run_id"], kind="training-experiment")

    # Test forged/invalid provenance mutations against a baseline completed run snapshot
    base_run = _run_accepted_proposal(state, auto_accept=False)
    rid = base_run["run_id"]
    state_path = state.root / "autopilot" / "runs" / rid
    orig_bytes = persistence.document(state_path)

    mutations: list[tuple[str, Any]] = [
        ("not eligible", lambda d: d.update(status="needs_reconciliation", reconciliation={"node": "root/flow/map"})),
        ("unresolved", lambda d: d.update(in_flight_leaves=[{"node": "root/flow/map"}])),
        ("verdict is 'rejected'", lambda d: d["acceptance_report"].update(verdict="rejected")),
        # Forged verdict="accepted" MUST NOT bypass missing human/auto provenance
        (
            "lacks verified final acceptance",
            lambda d: (
                d["acceptance_report"].update(verdict="accepted"),
                d["config"].update(auto_accept=False),
                d["checkpoints"].update(final_accept={"mode": "human", "when": "after"}),
                d.update(decision_history=[]),
            ),
        ),
        # Stale config.auto_accept=True MUST NOT override runtime checkpoints.final_accept.mode="human" or absent final_accept
        (
            "lacks verified final acceptance",
            lambda d: (
                d["config"].update(auto_accept=True),
                d["checkpoints"].update(final_accept={"mode": "human", "when": "after"}),
                d.update(decision_history=[]),
            ),
        ),
        (
            "lacks verified final acceptance",
            lambda d: (
                d["config"].update(auto_accept=True),
                d["checkpoints"].pop("final_accept", None),
                d.update(decision_history=[]),
            ),
        ),
        # Wrong decision phase ("before") rejected
        (
            "lacks verified final acceptance",
            lambda d: d["decision_history"][-1].update(phase="before"),
        ),
        # bool-as-int in decision_history round, run round, or schema_version rejected
        (
            "Invalid final approval round",
            lambda d: d["decision_history"][-1].update(round=True),
        ),
        ("Invalid autopilot run round", lambda d: (d.update(round=True), d["acceptance_report"].update(round=True))),
        ("invalid acceptance_report", lambda d: d["acceptance_report"].update(schema_version=True)),
    ]
    for expected_err, mutator in mutations:
        persistence.replace_document(state_path, orig_bytes)
        mutate_run(state, rid, mutator)
        with pytest.raises(ValueError, match=expected_err):
            handoff.export_execution_handoff(state, rid, kind="training-experiment")


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_export_rejects_manifest_tamper_leaf_substitution_and_verdict_forgery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)

    # Custom in-memory leaf_runner has no on-disk receipt -> fails closed
    custom_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": install_reader(state, tmp_path, "review"),
            "goal": "In-memory runner only",
            "auto_accept": True,
        },
        options=engine.StartOptions(
            leaf_runner=lambda _req: {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}
        ),
    )
    with pytest.raises(ValueError, match="missing"):
        handoff.export_execution_handoff(state, custom_run["run_id"], kind="training-experiment")

    run = _run_accepted_proposal(state, auto_accept=True)
    rid = run["run_id"]
    state_path = state.root / "autopilot" / "runs" / rid
    orig_state = persistence.document(state_path)

    # On-disk result.json tamper, symlink replacement, deletion, and manifest tamper
    first_agent_run = run["node_states"][run["leaves"][0]["path"]]["last_run_id"]
    result_file = state.root / "runs" / first_agent_run / "result.json"
    orig_result = result_file.read_bytes()

    result_file.write_text('{"summary": "tampered"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    copy_file = tmp_path / "identical-result.json"
    copy_file.write_bytes(orig_result)
    result_file.unlink()
    result_file.symlink_to(copy_file)
    with pytest.raises(ValueError, match="symlink"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    result_file.unlink()
    with pytest.raises(ValueError, match="does not exist"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")
    result_file.write_bytes(orig_result)

    manifest_json = state.root / "autopilot" / "runs" / rid / "manifest" / "manifest.json"
    orig_manifest = manifest_json.read_bytes()
    manifest_json.write_text('{"tampered": true}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Composition bundle at /: Additional properties are not allowed.*tampered"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")
    manifest_json.write_bytes(orig_manifest)

    # Leaf receipt substitution (copy leaf 0's real receipt into leaf 1) fails closed on instance mismatch!
    leaf0 = run["leaves"][0]["path"]
    leaf1 = run["leaves"][1]["path"]

    def _substitute_leaf(doc: dict[str, Any]) -> None:
        src = copy.deepcopy(doc["node_states"][leaf0])
        doc["node_states"][leaf1] = src
        for row in doc["acceptance_report"]["leaf_results"]:
            if row["node"] == leaf1:
                row["agent_run_id"] = src["last_run_id"]
                row["input_digest"] = src["last_input_digest"]
                row["output_sha256"] = src["output_sha256"]
                row["verdict"] = src["verdict"]

    mutate_run(state, rid, _substitute_leaf)
    with pytest.raises(ValueError, match="inspect_run verification"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    # Duplicate or dropped leaves vs compiled manifest fail closed
    persistence.replace_document(state_path, orig_state)
    mutate_run(state, rid, lambda d: d["leaves"].append(copy.deepcopy(d["leaves"][0])))
    with pytest.raises(ValueError, match="duplicate leaf paths"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    persistence.replace_document(state_path, orig_state)
    mutate_run(state, rid, lambda d: d["leaves"].pop())
    with pytest.raises(ValueError, match="do not match frozen manifest"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    persistence.replace_document(state_path, orig_state)
    mutate_run(state, rid, lambda d: d["leaves"].reverse())
    with pytest.raises(ValueError, match="do not match frozen manifest"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    # Forged verdict in the run document contradicting on-disk reviewer result.json fails closed
    persistence.replace_document(state_path, orig_state)
    rev_path = "root/measurement/review"
    mutate_run(
        state,
        rid,
        lambda d: (
            d["node_states"][rev_path].update(verdict="request-changes"),
            [
                row.update(verdict="request-changes")
                for row in d["acceptance_report"]["leaf_results"]
                if row["node"] == rev_path
            ],
        ),
    )
    with pytest.raises(ValueError, match="differs from on-disk result verdict"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    # Path traversal in allowed_paths (development) and context_files.source (training) fail closed
    persistence.replace_document(state_path, orig_state)
    mutate_run(state, rid, lambda d: d["initial_context"]["extra"].update(allowed_paths=["../outside"]))
    with pytest.raises(ValueError, match="relative paths"):
        handoff.export_execution_handoff(state, rid, kind="development-work")

    persistence.replace_document(state_path, orig_state)
    mutate_run(
        state,
        rid,
        lambda d: d["initial_context"]["context_files"][0].update(source="../outside.md"),
    )
    with pytest.raises(ValueError, match="relative paths"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_list_and_inspect_handoff_path_traversal_nested_gates_and_run_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)

    run = _run_accepted_proposal(state, auto_accept=True)
    run_id = run["run_id"]
    assert handoff.list_handoffs(state, run_id) == []

    ho1 = handoff.export_execution_handoff(state, run_id, kind="training-experiment", notes="First")
    ho2 = handoff.export_execution_handoff(state, run_id, kind="development-work", notes="Second")

    listed = handoff.list_handoffs(state, run_id)
    assert {item["handoff_id"] for item in listed} == {ho1["handoff_id"], ho2["handoff_id"]}
    assert handoff.inspect_handoff(state, run_id, ho1["handoff_id"])["handoff_sha256"] == ho1["handoff_sha256"]

    for bad_run_id in ("../profiles", "abc/def", "not-hex-id!!", "../../etc/passwd"):
        with pytest.raises(ValueError, match="Invalid Autopilot run ID"):
            handoff.list_handoffs(state, bad_run_id)
        with pytest.raises(ValueError, match="Invalid Autopilot run ID"):
            handoff.inspect_handoff(state, bad_run_id, ho1["handoff_id"])

    for bad_hid in ("../state", "ho-123/../../etc", "ho.with.dots", "evidence-abcdef123456", ""):
        with pytest.raises(ValueError, match="Invalid Autopilot handoff ID"):
            handoff.inspect_handoff(state, run_id, bad_hid)

    ho1_path = Path(ho1["path"])
    ho1_orig = ho1_path.read_bytes()
    ho1_doc = json.loads(ho1_orig.decode("utf-8"))

    # Unsigned tamper fails digest check
    tampered = copy.deepcopy(ho1_doc)
    tampered["notes"] = "tampered note"
    ho1_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="digest mismatch"):
        handoff.inspect_handoff(state, run_id, ho1["handoff_id"])
    with pytest.raises(ValueError, match="digest mismatch"):
        handoff.list_handoffs(state, run_id)

    # Re-signed forged top-level/nested auth gates and bool-as-int fail closed!
    resigned_cases: list[tuple[str, Any]] = [
        ("execution_authorized=false", lambda d: d.update(execution_authorized=True)),
        ("payload violates execution_authorized=false", lambda d: d["payload"].update(execution_authorized=True)),
        (
            "contract_approved=false",
            lambda d: d["payload"]["experiment_draft_scaffold"].update(contract_approved=True),
        ),
        ("Corrupted Autopilot handoff", lambda d: d.update(schema_version=True)),
        ("Corrupted Autopilot handoff", lambda d: d.update(round=True)),
        ("Corrupted Autopilot handoff", lambda d: d.update(fencing_epoch=True)),
        ("Corrupted Autopilot handoff", lambda d: d.pop("created_at", None)),
        ("Corrupted Autopilot handoff", lambda d: d.update(created_at=12345)),
    ]
    for err_pat, mutator in resigned_cases:
        _resign_handoff(ho1_path, ho1_doc, mutator)
        with pytest.raises(ValueError, match=err_pat):
            handoff.inspect_handoff(state, run_id, ho1["handoff_id"])
        with pytest.raises(ValueError, match=err_pat):
            handoff.list_handoffs(state, run_id)

    # Symlinked stored handoff fails closed
    copy_file = tmp_path / "ho1-copy.json"
    copy_file.write_bytes(ho1_orig)
    ho1_path.unlink()
    ho1_path.symlink_to(copy_file)
    with pytest.raises(ValueError, match="symlink"):
        handoff.inspect_handoff(state, run_id, ho1["handoff_id"])
    ho1_path.unlink()
    ho1_path.write_bytes(ho1_orig)

    # Run-state binding mismatch detected on inspect_handoff and list_handoffs
    _store.save_run_state(_store.run_dir(state, run_id), {**run, "acceptance_note": "updated after export"})
    with pytest.raises(ValueError, match="does not match live completed run"):
        handoff.inspect_handoff(state, run_id, ho1["handoff_id"])
    with pytest.raises(ValueError, match="does not match live completed run"):
        handoff.list_handoffs(state, run_id)


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_handoff_cli_uses_recorded_receipts_and_reports_verification_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    state, repo = _training_project(tmp_path)
    prompt_log = _install_inprocess_backends(tmp_path, monkeypatch)
    run = _run_accepted_proposal(state)
    run_id = run["run_id"]
    dispatched = prompt_log.read_bytes()
    prefix = ["--home", str(state.root), "run", "handoff"]
    capsys.readouterr()

    def invoke(*args: str, code: int = 0) -> dict[str, Any]:
        assert cli.main([*prefix, *args]) == code
        output = capsys.readouterr()
        assert not output.err
        return json.loads(output.out)

    exported = invoke("export", run_id, "--kind", "training-experiment")
    handoff_id = exported["handoff_id"]
    assert exported["manifest_digest"] == run["manifest_digest"]
    assert exported["execution_authorized"] is False
    assert invoke("li", run_id)["handoffs"][0]["handoff_id"] == handoff_id
    assert invoke("inspect", run_id, handoff_id)["handoff_sha256"] == exported["handoff_sha256"]

    receipt = repo / "measurement.json"
    receipt.write_text('{"step_ms": 368.5}', encoding="utf-8")
    packet = invoke(
        "attach-evidence", run_id, handoff_id, "--evidence-file", str(receipt),
        "--metrics", str(receipt), "--correctness", "failed",
    )
    assert packet["handoff_sha256"] == exported["handoff_sha256"]
    assert packet["correctness_passed"] is False
    assert packet["metrics"] == {"step_ms": 368.5}

    offline_home = tmp_path / "unused-home"
    prefix[1] = str(offline_home)
    verified = invoke("verify", packet["path"])
    assert verified["verified"] is True
    assert verified["evidence_trust_level"] == "operator_attestation"
    assert verified["operator_attestation"]["verified_by_training_readback"] is False
    receipt.write_text("{}", encoding="utf-8")
    assert invoke("verify", packet["path"], code=1)["verified"] is False
    assert not offline_home.exists()
    assert prompt_log.read_bytes() == dispatched


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_attach_execution_evidence_attestation_and_next_round_normalize_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, repo = _training_project(tmp_path)
    prompt_log = _install_inprocess_backends(tmp_path, monkeypatch)

    run = _run_accepted_proposal(state, auto_accept=True)
    ho = handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")

    repo_evidence = repo / "artifacts" / "paired-ab-report.json"
    repo_evidence.parent.mkdir(parents=True)
    repo_evidence.write_text(
        json.dumps({"baseline_ms": 420.0, "candidate_ms": 368.5, "marker": "ROUND1_MEASURED_RESULT"}) + "\n",
        encoding="utf-8",
    )
    external_evidence = tmp_path / "external-trace-summary.txt"
    external_evidence.write_text("kernel_time_pct=61.2\ncomm_time_pct=18.4\n", encoding="utf-8")

    packet = handoff.attach_execution_evidence(
        state,
        run["run_id"],
        ho["handoff_id"],
        handoff.EvidenceSubmission(
            evidence_files=[repo_evidence, external_evidence],
            metrics={"step_latency_ms": 368.5, "tokens_per_sec": 14820.2, "speedup_pct": 12.26},
            correctness_passed=True,
            summary="Paired A/B passed all 8 correctness checks with 12.26% speedup",
        ),
    )
    packet_path = Path(packet["path"])
    assert packet_path.name == f"evidence-{packet['evidence_id']}.json"
    assert packet["execution_authorized"] is False
    assert packet["evidence_trust_level"] == "operator_attestation"
    assert packet["operator_attestation"]["correctness_passed"] is True
    assert packet["operator_attestation"]["verified_by_training_readback"] is False
    assert [item["handoff_id"] for item in handoff.list_handoffs(state, run["run_id"])] == [ho["handoff_id"]]

    verified = handoff.verify_evidence_packet(packet_path)
    assert verified["verified"] is True
    assert verified["status"] == "verified"
    assert verified["evidence_trust_level"] == "operator_attestation"
    assert verified["operator_attestation"]["verified_by_training_readback"] is False

    # next_round_inputs is directly consumable by profiles.normalize_config AND runnable by engine.start_run
    next_inputs = packet["next_round_inputs"]
    assert next_inputs["context_files"] == ["artifacts/paired-ab-report.json"]
    extra = next_inputs["extra"]
    assert extra["handoff_sha256"] == ho["handoff_sha256"]
    assert extra["evidence_sha256"] == packet["evidence_sha256"]
    assert extra["evidence_trust_level"] == "operator_attestation"
    assert extra["review_stage"] == "measured-adoption"
    assert extra["operator_attestation"]["verified_by_training_readback"] is False

    round2_inputs = {
        **next_inputs,
        "extra": {
            **extra,
            "baseline": {"raw_sha256": _DEMO_BASELINE_SHA},
            "source": {"source_sha256": _DEMO_SOURCE_SHA},
        },
    }
    round2_cfg = profiles.normalize_config(
        {
            **_training_run_config(auto_accept=True),
            "goal": "Round 2 optimization using verified Round 1 execution evidence",
            "inputs": round2_inputs,
        },
        require_goal=True,
    )
    prompt_log.unlink(missing_ok=True)
    round2_run = engine.start_run(state, raw_config=round2_cfg)
    # Tier-2 fail-closed boundary: operator_attestation runs review, blocks auto_accept & measured-adoption approval
    assert round2_run["status"] == "awaiting_acceptance"
    trust = round2_run["admission"]["evidence_trust"]
    assert trust["evidence_trust_level"] == "operator_attestation"
    assert trust["verified_by_training_readback"] is False
    assert trust["measured_adoption_eligible"] is False
    assert trust["measured_adoption_status"] == "unavailable_requires_trusted_readback"
    assert "approve" not in round2_run["pending_decision"]["options"]
    with pytest.raises(ValueError, match="unavailable_requires_trusted_readback|measured-adoption"):
        engine.decide_run(state, round2_run["run_id"], "approve")
    prompts = [json.loads(line)["prompt"] for line in prompt_log.read_text(encoding="utf-8").splitlines()]
    assert any("ROUND1_MEASURED_RESULT" in text and packet["evidence_sha256"] in text for text in prompts)

    # Repo-relative binary / >64KiB artifact is hashed and verified, excluded from context_files; 55-level metrics work
    large_trace = repo / "artifacts" / "trace-70k.bin"
    large_trace.write_bytes(b"\x00\x01\x02" * 24_000)
    deep_ok_pkt = handoff.attach_execution_evidence(
        state,
        run["run_id"],
        ho["handoff_id"],
        handoff.EvidenceSubmission(
            evidence_files=[large_trace],
            metrics=_build_nested_dict(55),
            correctness_passed=False,
            summary="Binary trace attached; correctness failed on rank 3",
        ),
    )
    assert deep_ok_pkt["next_round_inputs"]["context_files"] == []
    assert handoff.verify_evidence_packet(Path(deep_ok_pkt["path"]))["verified"] is True
    norm_deep = profiles.normalize_config(
        {**_training_run_config(auto_accept=True), "inputs": deep_ok_pkt["next_round_inputs"]},
        require_goal=True,
    )
    assert norm_deep["inputs"]["extra"]["correctness_passed"] is False


@pytest.fixture
def evidence_target(tmp_path, monkeypatch):
    state, repo = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)

    run = _run_accepted_proposal(state, auto_accept=True)
    ho = handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")

    ev_dir = tmp_path / "ev-root" / "sub"
    ev_dir.mkdir(parents=True)
    ev_file = ev_dir / "metrics.txt"
    ev_file.write_bytes(b"step_ms=368.5\n")

    packet = handoff.attach_execution_evidence(
        state,
        run["run_id"],
        ho["handoff_id"],
        handoff.EvidenceSubmission(evidence_files=[ev_file], metrics={"step_ms": 368.5}, correctness_passed=True),
    )
    return state, repo, run, ho, ev_file, Path(packet["path"])


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_evidence_packet_verification_and_mismatch(tmp_path, evidence_target):
    _, _, _, _, ev_file, packet_path = evidence_target
    orig_ev = ev_file.read_bytes()
    pkt_orig = packet_path.read_bytes()
    pkt_doc = json.loads(pkt_orig.decode("utf-8"))

    # Tampered, symlinked, and deleted referenced evidence files fail verify_evidence_packet
    ev_file.write_bytes(b"step_ms=999.9\n")
    assert handoff.verify_evidence_packet(packet_path)["verified"] is False

    ev_copy = tmp_path / "ev-copy.txt"
    ev_copy.write_bytes(orig_ev)
    ev_file.unlink()
    ev_file.symlink_to(ev_copy)
    assert handoff.verify_evidence_packet(packet_path)["verified"] is False

    ev_file.unlink()
    assert handoff.verify_evidence_packet(packet_path)["verified"] is False
    ev_file.write_bytes(orig_ev)
    assert handoff.verify_evidence_packet(packet_path)["verified"] is True

    # Symlinked packet_path, .. traversal in packet_path, and directory packet_path fail closed
    sym_pkt = tmp_path / "sym-pkt.json"
    sym_pkt.symlink_to(packet_path)
    for bad_pkt, reason in (
        (sym_pkt, "Refusing symlink"),
        (packet_path.parent / ".." / packet_path.parent.name / packet_path.name, "traversal segments"),
        (packet_path.parent, "Expected a regular file"),
    ):
        with pytest.raises(ValueError, match=reason):
            handoff.verify_evidence_packet(bad_pkt)

    # Re-signed packet tampering (context_files injection, /./ & // dupes, schema) fails closed
    ev_path_str = str(ev_file.resolve())
    dot_alias = f"{ev_file.parent}/./{ev_file.name}"
    slash_alias = f"{ev_file.parent}//{ev_file.name}"
    leading_double_slash = "/" + ev_path_str

    def _append_alias(doc: dict[str, Any], alias_path: str) -> None:
        dup = copy.deepcopy(doc["evidence_files"][0])
        dup["path"] = alias_path
        doc["evidence_files"].append(dup)
        doc["next_round_inputs"]["extra"]["evidence_digests"].append(
            {
                "name": dup["name"],
                "sha256": dup["sha256"],
                "bytes": dup["bytes"],
            }
        )

    resigned_pkt_cases: list[tuple[str, Any]] = [
        ("binding mismatch", lambda d: d["next_round_inputs"]["extra"].update(summary="altered")),
        ("binding mismatch", lambda d: d["next_round_inputs"]["extra"].update(correctness_passed=1)),
        # Unhashed repo file injected into next_round_inputs.context_files fails even when packet_sha256 re-signed
        ("context_files mismatch", lambda d: d["next_round_inputs"].update(context_files=["secret_config.txt"])),
        ("ordinary relative paths", lambda d: d["next_round_inputs"].update(context_files=["../escape.txt"])),
        ("invalid context_files", lambda d: d["next_round_inputs"].update(context_files=[" notes.md"])),
        ("invalid context_files", lambda d: d["next_round_inputs"].update(context_files=["a\nb.md"])),
        ("duplicate evidence_files", lambda d: d["evidence_files"].append(copy.deepcopy(d["evidence_files"][0]))),
        # Unnormalized raw path_str aliases (/./, //, leading //) rejected BEFORE Path() normalization
        ("absolute normalized path", lambda d: _append_alias(d, dot_alias)),
        ("absolute normalized path", lambda d: _append_alias(d, slash_alias)),
        ("absolute normalized path", lambda d: d["evidence_files"][0].update(path=leading_double_slash)),
        ("absolute normalized path", lambda d: d["evidence_files"][0].update(path="relative/path.txt")),
        # Strict top-level key allowlist, missing summary, non-dict metrics, non-str run_id, bool schema_version
        ("Corrupted evidence packet", lambda d: d.update(api_key="smuggled")),
        ("Corrupted evidence packet", lambda d: d.pop("summary", None)),
        ("metrics must be a mapping", lambda d: d.update(metrics=None)),
        ("run_id and handoff_id must be strings", lambda d: d.update(run_id=123456789012)),
        ("Corrupted evidence packet", lambda d: d.update(schema_version=True)),
        ("operator_attestation", lambda d: d["operator_attestation"].update(verified_by_training_readback=True)),
    ]
    for err_pat, mutator in resigned_pkt_cases:
        _resign_evidence_packet(packet_path, pkt_doc, mutator)
        with pytest.raises(ValueError, match=err_pat):
            handoff.verify_evidence_packet(packet_path)
    packet_path.write_bytes(pkt_orig)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_attach_execution_evidence_fails_closed(tmp_path, evidence_target):
    state, repo, run, ho, ev_file, packet_path = evidence_target
    original_packet = packet_path.read_bytes()
    ev_dir = ev_file.parent
    repo_ev = repo / "notes.md"
    for bad_metrics in ({"x": float("nan")}, {"x": float("inf")}, {"nested": [float("-inf")]}):
        with pytest.raises(ValueError, match="Non-finite"):
            handoff.attach_execution_evidence(
                state,
                run["run_id"],
                ho["handoff_id"],
                handoff.EvidenceSubmission(evidence_files=[repo_ev], metrics=bad_metrics, correctness_passed=True),
            )
    with pytest.raises(ValueError, match="nesting depth"):
        handoff.attach_execution_evidence(
            state,
            run["run_id"],
            ho["handoff_id"],
            handoff.EvidenceSubmission(
                evidence_files=[repo_ev], metrics=_build_nested_dict(58), correctness_passed=True
            ),
        )
    with pytest.raises(ValueError, match="secret or credential"):
        handoff.attach_execution_evidence(
            state,
            run["run_id"],
            ho["handoff_id"],
            handoff.EvidenceSubmission(evidence_files=[repo_ev], metrics={"api_key": "nope"}, correctness_passed=True),
        )

    sym_gp = tmp_path / "sym-ev-gp"
    sym_gp.symlink_to(tmp_path / "ev-root")
    sym_direct = tmp_path / "sym-ev-direct.txt"
    sym_direct.symlink_to(ev_file)
    oversized = tmp_path / "oversized.bin"
    oversized.write_bytes(b"x" * (_types.MAX_EVIDENCE_FILE_BYTES + 1))

    for bad_files, reason in (
        ([], "evidence_files must be a list of 1 to"),
        ([repo_ev, repo_ev], "Duplicate evidence file path"),
        ([sym_direct], "Refusing symlink"),
        ([sym_gp / "sub" / "metrics.txt"], "Refusing symlink"),
        ([ev_dir / ".." / "sub" / "metrics.txt"], "traversal segments"),
        ([ev_dir], "Expected a regular file"),
        ([oversized], "File exceeds 4194304 byte limit"),
    ):
        with pytest.raises(ValueError, match=reason):
            handoff.attach_execution_evidence(
                state,
                run["run_id"],
                ho["handoff_id"],
                handoff.EvidenceSubmission(evidence_files=bad_files, correctness_passed=True),
            )

    with pytest.raises(ValueError, match="must be a boolean"):
        handoff.attach_execution_evidence(
            state,
            run["run_id"],
            ho["handoff_id"],
            handoff.EvidenceSubmission(evidence_files=[repo_ev], correctness_passed=1),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="EvidenceSubmission"):
        handoff.attach_execution_evidence(state, run["run_id"], ho["handoff_id"], {"bad": True})  # type: ignore[arg-type]
    assert packet_path.read_bytes() == original_packet


@pytest.mark.parametrize("reader", ["evidence-file", "packet", "handoff", "verified-evidence"])
def test_retained_handoff_path_must_still_identify_the_opened_file(tmp_path, monkeypatch, reader):
    path = tmp_path / "source.json"
    replacement = tmp_path / "replacement.json"
    path.write_bytes(b"{}")
    replacement.write_bytes(path.read_bytes())

    def read_then_replace(path, **options):
        result = assets.read_regular_with_stat(path, **options)
        replacement.replace(path)
        return result

    monkeypatch.setattr(_handoff_files, "read_regular_with_stat", read_then_replace)
    if reader == "verified-evidence":
        verified = _handoff_evidence._verify_referenced_evidence_file({
            "path": str(path), "bytes": 2, "sha256": hashlib.sha256(b"{}").hexdigest(),
        })
        assert not verified["verified"] and "identity changed after read" in verified["error"]
        return
    with pytest.raises(ValueError, match="identity changed after read"):
        if reader == "evidence-file":
            _handoff_evidence._hash_evidence_files([path], tmp_path)
        elif reader == "handoff":
            handoff._read_handoff_record(path, "run", "handoff")
        else:
            _handoff_evidence._load_evidence_packet_json(path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize("stage", ["exploratory", None])
def test_evidence_packet_stage_binding(tmp_path, monkeypatch, stage):
    state, repo = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)

    # 0) Confirm NO parallel self-attesting Tier-3 receipt writer exists on handoff
    assert not hasattr(handoff, "record_trusted_readback_receipt")

    # 1) Legacy evidence packet omitting review_stage in next_round_inputs["extra"] still verifies 100%
    run = _run_accepted_proposal(state, auto_accept=True)
    ho = handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")
    ev_file = repo / "measured.txt"
    ev_file.write_text("median_ms=340.0\n", encoding="utf-8")
    pkt = handoff.attach_execution_evidence(
        state,
        run["run_id"],
        ho["handoff_id"],
        handoff.EvidenceSubmission(evidence_files=[ev_file], correctness_passed=True, summary="Measured run"),
    )
    assert pkt["next_round_inputs"]["extra"]["review_stage"] == "measured-adoption"

    orig_doc = json.loads(Path(pkt["path"]).read_text(encoding="utf-8"))
    packet = tmp_path / "stage.json"
    extra = orig_doc["next_round_inputs"]["extra"]
    if stage is None:
        extra.pop("review_stage")
    else:
        extra["review_stage"] = stage
    _resign_evidence_packet(packet, orig_doc, lambda _: None)
    if stage is None:
        assert handoff.verify_evidence_packet(packet)["verified"] is True
    else:
        with pytest.raises(ValueError, match="review_stage|mismatch"):
            handoff.verify_evidence_packet(packet)


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize("with_evidence", [False, True])
def test_measured_adoption_requires_trusted_readback(tmp_path, monkeypatch, with_evidence):
    state, _ = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    if not with_evidence:
        runs = state.root / "autopilot" / "runs"
        with pytest.raises(ValueError, match="measured-adoption requires frozen execution evidence"):
            engine.start_run(state, raw_config={
                **_training_run_config(auto_accept=True),
                "inputs": {"context_files": [], "extra": {"review_stage": "measured-adoption"}},
            })
        assert not list(runs.glob("*"))
        return

    # 3) Tier 2: --evidence-file + spoofed caller trust booleans STILL strictly preserve operator_attestation & block adoption!
    raw_ev = tmp_path / "cli-ev.txt"
    raw_ev.write_text("measured_step_ms=342.1\n", encoding="utf-8")
    tier2 = engine.start_run(
        state,
        raw_config={
            **_training_run_config(
                auto_accept=True,
                extra={
                    "review_stage": "measured-adoption",
                    "evidence_trust_level": "verified_training_readback",
                    "verified_by_training_readback": True,
                    "measured_adoption_eligible": True,
                },
            ),
            "workflow": install_reader(state, tmp_path, "review"),
        },
        options=engine.StartOptions(evidence_files=(raw_ev,)),
    )
    assert tier2["status"] == "awaiting_acceptance"
    trust = tier2["admission"]["evidence_trust"]
    assert trust["tier"] == 2
    assert trust["evidence_trust_level"] == "operator_attestation"
    assert trust["verified_by_training_readback"] is False
    assert trust["measured_adoption_eligible"] is False
    assert trust["measured_adoption_status"] == "unavailable_requires_trusted_readback"
    assert tier2["acceptance_report"]["measured_adoption_eligible"] is False
    assert "approve" not in tier2["pending_decision"]["options"]
    # Switching final_accept checkpoint to auto must NOT release paused acceptance
    still_paused = engine.set_checkpoint(state, tier2["run_id"], "final_accept", mode="auto")
    assert still_paused["status"] == "awaiting_acceptance"
    assert still_paused["checkpoint_changes"][-1]["released_paused_checkpoint"] is False
    # Explicitly calling decide_run(..., "approve") fails closed
    with pytest.raises(ValueError, match="unavailable_requires_trusted_readback|measured-adoption"):
        engine.decide_run(
            state,
            tier2["run_id"],
            "approve",
            engine.DecisionOptions(expected_decision_id=tier2["pending_decision"]["decision_id"]),
        )
    # Even forging status="completed" on disk cannot bypass export_execution_handoff trust check
    def _forge_completed(doc: dict[str, Any]) -> None:
        doc["status"] = "completed"
        doc["pending_decision"] = None
        doc["acceptance_report"]["all_reviews_approved"] = True

    mutate_run(state, tier2["run_id"], _forge_completed)
    with pytest.raises(ValueError, match="measured-adoption|trusted"):
        handoff.export_execution_handoff(state, tier2["run_id"], kind="training-experiment")



@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_handoff_rejects_unverified_receipts_and_requires_a_reviewer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)

    # Probe 4A: Tier-2 --evidence-file + review_stage="measured-adoption" with forged acceptance_report
    raw_ev = tmp_path / "probe4a-ev.txt"
    raw_ev.write_text("median_step_ms=338.5\n", encoding="utf-8")
    tier2 = engine.start_run(
        state,
        raw_config={
            **_training_run_config(auto_accept=True, extra={"review_stage": "measured-adoption"}),
            "workflow": install_reader(state, tmp_path, "review"),
        },
        options=engine.StartOptions(evidence_files=(raw_ev,)),
    )
    assert tier2["status"] == "awaiting_acceptance"
    tier2_rid = tier2["run_id"]
    tier2_state_path = state.root / "autopilot" / "runs" / tier2_rid
    tier2_orig = persistence.document(tier2_state_path)

    def _forge_trusted_acceptance(doc: dict[str, Any]) -> None:
        doc["status"] = "completed"
        doc["pending_decision"] = None
        report = doc["acceptance_report"]
        report["all_reviews_approved"] = True
        report["measured_adoption_eligible"] = True
        report["verified_by_training_readback"] = True
        report["evidence_trust_level"] = "trusted_runner"
        report["measured_adoption_status"] = "verified"
        report["evidence_trust"] = {
            "review_stage": "measured-adoption",
            "evidence_trust_level": "trusted_runner",
            "verified_by_training_readback": True,
            "measured_adoption_eligible": True,
            "measured_adoption_status": "verified",
        }

    mutate_run(state, tier2_rid, _forge_trusted_acceptance)
    with pytest.raises(ValueError, match="not eligible for measured-adoption"):
        handoff.export_execution_handoff(state, tier2_rid, kind="training-experiment")

    # Also reject tampering initial_context.extra.review_stage while frozen config retains measured-adoption
    persistence.replace_document(tier2_state_path, tier2_orig)

    def _strip_ctx_stage(doc: dict[str, Any]) -> None:
        _forge_trusted_acceptance(doc)
        doc["initial_context"]["extra"].pop("review_stage", None)

    mutate_run(state, tier2_rid, _strip_ctx_stage)
    with pytest.raises(ValueError, match="disagree on the measured-adoption review stage|contradicts frozen config"):
        handoff.export_execution_handoff(state, tier2_rid, kind="training-experiment")

    # Even if a future trusted readback returned eligible=True, conflicting acceptance_report trust fields fail closed
    persistence.replace_document(tier2_state_path, tier2_orig)
    mutate_run(state, tier2_rid, _forge_trusted_acceptance)
    monkeypatch.setattr(
        _admission,
        "evaluate_evidence_trust",
        lambda _ctx: {
            "review_stage": "measured-adoption",
            "tier": 3,
            "evidence_trust_level": "verified_training_readback",
            "verified_by_training_readback": True,
            "measured_adoption_eligible": True,
            "measured_adoption_status": "verified",
        },
    )
    with pytest.raises(ValueError, match="contradicts recomputed evidence trust"):
        handoff.export_execution_handoff(state, tier2_rid, kind="training-experiment")


def _write_forged_handoff_for_run(state: State, run_doc: dict[str, Any], handoff_id: str) -> Path:
    """Write a syntactically valid, self-signed stored handoff bound to a tampered run state."""
    handoffs_dir = state.root / "autopilot" / "runs" / str(run_doc["run_id"]) / "handoffs"
    handoffs_dir.mkdir(parents=True, exist_ok=True)
    receipts: list[dict[str, Any]] = []
    body: dict[str, Any] = {
        "schema_version": 1,
        "kind": "autopilot-execution-handoff",
        "handoff_id": handoff_id,
        "handoff_kind": "training-experiment",
        "execution_authorized": False,
        "created_at": "2026-12-03T00:00:00Z",
        "project": run_doc["project"],
        "run_id": run_doc["run_id"],
        "round": run_doc["round"],
        "profile_name": run_doc.get("profile_name"),
        "workflow": dict(run_doc["workflow"]),
        "manifest_digest": run_doc["manifest_digest"],
        "preview_sha256": run_doc["preview_sha256"],
        "fencing_epoch": run_doc["fencing_epoch"],
        "acceptance": {"verdict": "accepted", "source": "auto_accept", "all_reviews_approved": True},
        "notes": "",
        "receipts_sha256": canonical_sha256(receipts),
        "leaf_receipts": receipts,
        "payload": {
            "execution_authorized": False,
            "experiment_draft_scaffold": {"contract_approved": False},
        },
    }
    record = {**body, "handoff_sha256": canonical_sha256(body)}
    path = handoffs_dir / f"{handoff_id}.json"
    path.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    return path


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize("trust,reason", [
    ("preserve", "disagree on the measured-adoption review stage|admission.evidence_trust"),
    ("alter", "admission.evidence_trust"),
    ("remove", "frozen leaf .* declares review_stage='measured-adoption'"),
])
def test_handoff_cross_checks_frozen_task_trust(tmp_path, monkeypatch, trust, reason):
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)

    # Probe 4A-5: Tier-2 measured-adoption run tampered to strip review_stage from config, initial_context,
    # and acceptance_report — with admission.evidence_trust intact, altered, AND stripped completely.
    ev_file = tmp_path / "probe4a5-ev.txt"
    ev_file.write_text("median_step_ms=320.5\n", encoding="utf-8")
    tier2 = engine.start_run(
        state,
        raw_config={
            **_training_run_config(
                auto_accept=True,
                extra={"review_stage": "measured-adoption", "note": "line1\u2028line2"},
            ),
            "workflow": install_reader(state, tmp_path, "review"),
        },
        options=engine.StartOptions(evidence_files=(ev_file,)),
    )
    assert tier2["status"] == "awaiting_acceptance"
    tier2_rid = tier2["run_id"]
    def strip_stage(doc):
        doc["status"] = "completed"
        doc["pending_decision"] = None
        doc["config"]["inputs"]["extra"].pop("review_stage", None)
        doc["initial_context"]["extra"].pop("review_stage", None)
        rep = doc["acceptance_report"]
        rep["all_reviews_approved"] = True
        for key in (
            "review_stage",
            "evidence_trust_level",
            "verified_by_training_readback",
            "measured_adoption_eligible",
            "measured_adoption_status",
            "evidence_trust",
        ):
            rep.pop(key, None)

        if trust == "alter":
            doc["admission"]["evidence_trust"] = {"review_stage": "exploratory"}
        elif trust == "remove":
            doc["admission"].pop("evidence_trust")

    forged_id = "ho-forged4a5001"
    tampered = mutate_run(state, tier2_rid, strip_stage)
    _write_forged_handoff_for_run(state, tampered, forged_id)
    with pytest.raises(ValueError, match=reason):
        handoff.export_execution_handoff(state, tier2_rid, kind="training-experiment")
    with pytest.raises(ValueError, match=reason):
        handoff.inspect_handoff(state, tier2_rid, forged_id)
    with pytest.raises(ValueError, match=reason):
        handoff.list_handoffs(state, tier2_rid)


def _start_owner_run(
    state: State, tmp_path: Path, capsys: pytest.CaptureFixture[str], *, auto_advance: bool,
) -> dict[str, Any]:
    config = _training_run_config(auto_accept=True)
    config["auto_accept"] = False
    config["budget"]["max_concurrency"] = 2
    config["checkpoints"] = {"analysis/design": {"mode": "human", "when": "after"}}
    source = tmp_path / "proposal.json"
    source.write_text(json.dumps(config), encoding="utf-8")
    arguments = ["--home", str(state.root), "run", "start", str(source), "--owner-receipts"]
    if not auto_advance:
        arguments.append("--no-advance")
    assert cli.main(arguments) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize("workflow", ["test-training-dag", "evidence-report"])
def test_proposal_cli_keeps_ordinary_run_when_owner_receipts_are_not_requested(tmp_path, monkeypatch, capsys, workflow):
    state, _ = _training_project(tmp_path) if workflow == "test-training-dag" else _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    monkeypatch.setattr(_owner_receipts, "clock_domain", lambda: pytest.fail("Ordinary start probed owner clock"))
    source = tmp_path / "proposal.json"
    source.write_text(json.dumps(_training_run_config(auto_accept=True, workflow=workflow)), encoding="utf-8")
    assert cli.main([
        "--home", str(state.root), "run", "start", str(source), "--no-advance",
    ]) == 0
    run = json.loads(capsys.readouterr().out)
    run_dir, persisted = _store.load_run_state(state, run["run_id"])
    assert persisted["kind"] == "autopilot-run"
    assert "owner_clock" not in persisted
    assert "owner_history" not in persistence.document(run_dir)


@pytest.mark.skipif(sys.platform != "linux", reason="Owner storage diagnostics use Linux metadata")
@pytest.mark.parametrize("fault,reason,location", [
    ("link", "OWNER_STORAGE_LINK", "autopilot/runs"),
    ("ancestor-link", "OWNER_STORAGE_LINK", "ancestor"),
    ("file", "OWNER_STORAGE_NOT_DIRECTORY", "autopilot"),
    ("owner", "OWNER_STORAGE_WRONG_OWNER", "home"),
    ("sticky-selected", "OWNER_STORAGE_WRITABLE", "autopilot/runs"),
    ("unreadable", "OWNER_STORAGE_UNREADABLE", "autopilot/runs"),
])
def test_owner_storage_admission_diagnostics_are_private(tmp_path, monkeypatch, fault, reason, location):
    home = tmp_path / "private-home"
    control = home / "autopilot"
    runs = control / "runs"
    for directory in (home, control, runs):
        directory.mkdir(mode=0o700)
    hidden_uid = 873612
    hidden_detail = f"{runs} uid={hidden_uid} boot=private-boot namespace=private-namespace"
    monkeypatch.setattr(_owner_receipts, "clock_domain", lambda: {})

    if fault == "link":
        runs.rmdir()
        runs.symlink_to(tmp_path)
    elif fault == "ancestor-link":
        alias = tmp_path / "alias"
        alias.symlink_to(tmp_path, target_is_directory=True)
        home = alias / home.name
    elif fault == "file":
        runs.rmdir()
        control.rmdir()
        control.touch()
    elif fault == "sticky-selected":
        runs.chmod(0o1777)
    else:
        original_lstat = Path.lstat

        def inspect(path):
            if fault == "owner" and path == home:
                return SimpleNamespace(st_uid=hidden_uid, st_mode=stat.S_IFDIR | 0o700)
            if fault == "unreadable" and path == runs:
                raise PermissionError(errno.EACCES, hidden_detail, path)
            return original_lstat(path)

        monkeypatch.setattr(Path, "lstat", inspect)

    _assert_private_owner_error(home, reason, location, (str(tmp_path), str(hidden_uid)))


def _assert_private_owner_error(home, reason, location, private_values):
    with pytest.raises(ValueError) as refusal:
        _owner_receipts.admission_clock(home)
    message = str(refusal.value)
    prefix = f"{reason} [{location}] "
    assert message.startswith(prefix) and message[len(prefix):].endswith(".")
    for private in private_values:
        assert private not in message
    assert refusal.value.__cause__ is None


@pytest.mark.parametrize("error_type", [OSError, ValueError])
def test_owner_storage_clock_diagnostic_is_private(tmp_path, monkeypatch, error_type):
    boot_id, namespace = "private-boot", "private-namespace"
    monkeypatch.setattr(_owner_receipts, "sys", SimpleNamespace(platform="linux"))

    def unavailable():
        raise error_type(f"{tmp_path} boot={boot_id} namespace={namespace}")

    monkeypatch.setattr(_owner_receipts, "clock_domain", unavailable)
    _assert_private_owner_error(tmp_path, "OWNER_CLOCK_UNAVAILABLE", "clock", (str(tmp_path), boot_id, namespace))


def test_owner_storage_platform_diagnostic_is_private(tmp_path, monkeypatch):
    monkeypatch.setattr(_owner_receipts, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(_owner_receipts, "clock_domain", lambda: pytest.fail("Unsupported platform checked clock"))
    _assert_private_owner_error(tmp_path, "OWNER_PLATFORM_UNSUPPORTED", "clock", (str(tmp_path),))


@pytest.mark.skipif(sys.platform != "linux", reason="Owner storage admission uses Linux metadata")
def test_owner_storage_accepts_private_home_beneath_sticky_ancestor(tmp_path, monkeypatch):
    ancestor = tmp_path / "shared"
    home = ancestor / "private-home"
    for directory in (ancestor, home, home / "autopilot", home / "autopilot" / "runs"):
        directory.mkdir(mode=0o700)
    ancestor.chmod(0o1777)
    clock = {"fixture-clock": True}
    monkeypatch.setattr(_owner_receipts, "clock_domain", lambda: clock)
    assert _owner_receipts.admission_clock(home) == clock


@pytest.mark.parametrize("invalid", ["mode", "auto", "version", "clock"])
def test_owner_start_rejects_unsupported_selection_before_run_allocation(tmp_path, monkeypatch, capsys, invalid):
    state, _ = _training_project(tmp_path)
    config = _training_run_config(auto_accept=True)
    config["auto_accept"] = False
    if invalid == "mode":
        config["mode"] = "readonly-tools"
    elif invalid == "auto":
        config["auto_accept"] = True
    elif invalid == "version":
        config["workflow_version"] = "0.0.1"
    else:
        def unavailable():
            raise ValueError("Autopilot owner receipts require a verifiable Linux boot and monotonic clock domain")

        monkeypatch.setattr(_owner_receipts, "clock_domain", unavailable)
    source = tmp_path / "proposal.json"
    source.write_text(json.dumps(config), encoding="utf-8")
    assert cli.main([
        "--home", str(state.root), "run", "start", str(source), "--owner-receipts",
    ]) == 2
    message = {"version": "workflow not found", "mode": "mode"}.get(invalid, "owner receipts")
    assert message in capsys.readouterr().err.lower()
    assert not (state.root / "autopilot" / "runs").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_owner_run_reconciles_original_result_and_stops_after_clock_domain_changes(tmp_path, monkeypatch, capsys):
    state, _ = _training_project(tmp_path)
    prompt_log = _install_inprocess_backends(tmp_path, monkeypatch)
    admitted = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = admitted["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    ctx = _types.ExecContext(state, run_dir)
    ticket, = _book_owner_tickets(ctx, run_id)
    outcome, _ = _invocation.execute_dispatch_unlocked(ctx, ticket)
    assert outcome.status == "succeeded"
    before = prompt_log.read_bytes()
    clock = admitted["owner_clock"]
    changed = {**clock, "monotonic_offset": [clock["monotonic_offset"][0] + 1, clock["monotonic_offset"][1]]}
    monkeypatch.setattr(_owner_receipts, "clock_domain", lambda: changed)
    with pytest.raises(ValueError, match="Original Autopilot clock domain changed"):
        engine.advance_run(state, run_id)
    inspect = engine.inspect_run(state, run_id)
    assert inspect["node_states"][ticket.leaf["path"]]["status"] == "completed"
    assert inspect["node_states"][ticket.leaf["path"]]["last_run_id"] == ticket.agent_run_id
    assert prompt_log.read_bytes() == before
    assert engine.stop_run(state, run_id)["status"] == "stopped"


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
@pytest.mark.parametrize("keep_marker", [True, False])
def test_owner_run_ticket_refuses_native_launch_when_owner_receipts_disappear(tmp_path, monkeypatch, capsys, keep_marker):
    state, _ = _training_project(tmp_path)
    prompt_log = _install_inprocess_backends(tmp_path, monkeypatch)
    admitted = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = admitted["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    marker = run_dir / "manifest" / "autopilot-owner.json"
    # require_ticket runs before invocation.invoke. Remove receipts at dispatch
    # and use the in-process invocation log as an independent no-launch check.
    dispatch = _invocation.execute_dispatch_unlocked
    attempted = []

    def invoke_after_receipt_loss(ctx, ticket, *, stop_requested):
        saved = persistence.document(run_dir)
        step = saved["owner_history"][-1]
        assert step["change"] == "reservation"
        assert ticket.owner_manifest_digest == admitted["manifest_digest"]
        attempted.append(ticket.agent_run_id)
        # Expose the loss to the launch guard while the scheduler waits to read its checkpoint.
        with _store.state_lock(run_dir):
            persistence.replace_document(run_dir, {**saved, "owner_history": []})
            if not keep_marker:
                marker.rename(tmp_path / "unavailable-marker.json")
            try:
                result, elapsed = dispatch(ctx, ticket, stop_requested=stop_requested)
                assert result.status == "failed"
                assert result.error is not None and "requires its original owner receipts" in result.error
                assert not prompt_log.exists()
                return result, elapsed
            finally:
                persistence.replace_document(run_dir, saved)
                if not keep_marker:
                    (tmp_path / "unavailable-marker.json").rename(marker)

    monkeypatch.setattr(_invocation, "execute_dispatch_unlocked", invoke_after_receipt_loss)
    failed = engine.advance_run(state, run_id)
    assert failed["status"] == "failed"
    assert attempted == [failed["node_states"]["root/flow/map"]["last_run_id"]]
    assert not prompt_log.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
@pytest.mark.parametrize(("keep_owner_clock", "keep_marker"), [(True, True), (False, True), (False, False)])
def test_owner_run_loss_cannot_downgrade_to_legacy_handoff(tmp_path, monkeypatch, capsys, keep_owner_clock, keep_marker):
    state, _ = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    run = _start_owner_run(state, tmp_path, capsys, auto_advance=True)
    run_id = run["run_id"]
    while run["status"] in ("awaiting_decision", "awaiting_acceptance"):
        run = engine.decide_run(
            state, run_id, "approve", engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]),
        )
    assert run["status"] == "completed"
    run_dir, committed = _store.load_run_state(state, run_id)
    manifest = run_dir / "manifest"
    assert workflow_definitions.inspect_manifest(manifest)["owner_run_id"] == run_id
    mutate_run(state, run_id, lambda doc: doc.pop("owner_history"))
    with pytest.raises(ValueError, match="requires its original owner receipts"):
        _owner_receipts.confirm_acceptance(run_dir, committed)
    replacement = persistence.document(run_dir)
    if not keep_owner_clock:
        replacement.pop("owner_clock")
    if not keep_marker:
        # The original leaf input still proves that this run cannot use the legacy verifier.
        (manifest / "autopilot-owner.json").rename(tmp_path / "unavailable-marker.json")
        ordinary_digest = workflow_definitions.inspect_manifest(manifest)["digest"]
        replacement["manifest_digest"] = ordinary_digest
        replacement["acceptance_report"]["manifest_digest"] = ordinary_digest
    persistence.replace_document(run_dir, replacement)
    error = "requires its original owner receipts" if keep_marker else "Frozen attachment manifest differs from its selected digest"
    with pytest.raises(ValueError, match=error):
        handoff.export_execution_handoff(state, run_id, kind="training-experiment")
    assert not (run_dir / "handoffs").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_owner_run_binds_retained_revision_and_acceptance_after_interruption(tmp_path, monkeypatch, capsys):
    state, _ = _training_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    run_input = agent_runs.run_input
    launches = []

    def inspect_first_launch(state, project, input_dir, **kwargs):
        if not launches:
            run_dir = input_dir.parent.parent
            # The coordinator may briefly inspect state while the first leaf is outside its lock.
            with _store.state_lock(run_dir):
                receipts = persistence.document(run_dir)["owner_history"]
                original = next(item for item in receipts if item["change"] == "reservation")["original"]["attempts"]
                assert [(item["agent_run_id"], item["input_digest"]) for item in original] == [
                    (kwargs["run_id"], kwargs["input_digest"]),
                ]
        launches.append(kwargs["run_id"])
        return run_input(state, project, input_dir, **kwargs)

    monkeypatch.setattr(agent_runs, "run_input", inspect_first_launch)
    paused = _start_owner_run(state, tmp_path, capsys, auto_advance=True)
    run_id = paused["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    previous_prompts = prompt_log.read_bytes()
    prior_memory = paused["node_states"]["root/analysis/profile"]

    def interrupt_advance(*args):
        raise OSError("owner revision committed")

    with monkeypatch.context() as crash:
        crash.setattr(_scheduler, "drive_run", interrupt_advance)
        with pytest.raises(OSError, match="owner revision committed"):
            engine.decide_run(
                state, run_id, "revise", engine.DecisionOptions(
                    note="Recheck compiler evidence", expected_decision_id=paused["pending_decision"]["decision_id"],
                ),
            )

    assert prompt_log.read_bytes() == previous_prompts
    recovered = engine.inspect_run(state, run_id)
    assert recovered["round"] == 2
    revision = persistence.document(run_dir)["owner_history"][-1]["original"]
    assert revision["checkpoint"]["decision_id"] == paused["pending_decision"]["decision_id"]
    retained = next(item for item in revision["retained"] if item["node"] == "root/analysis/profile")
    assert retained == {
        "node": "root/analysis/profile", "round": 1, "agent_run_id": prior_memory["last_run_id"],
        "input_digest": prior_memory["last_input_digest"], "result_sha256": prior_memory["output_sha256"],
    }
    compiler_review = engine.advance_run(state, run_id)
    assert compiler_review["pending_decision"]["short_node"] == "analysis/design"
    final_review = engine.decide_run(
        state, run_id, "approve",
        engine.DecisionOptions(expected_decision_id=compiler_review["pending_decision"]["decision_id"]),
    )
    assert final_review["status"] == "awaiting_acceptance"
    accepted = engine.decide_run(
        state, run_id, "approve",
        engine.DecisionOptions(expected_decision_id=final_review["pending_decision"]["decision_id"]),
    )
    assert accepted["status"] == "completed"
    assert launches.count(prior_memory["last_run_id"]) == 1
    receipts = persistence.document(run_dir)["owner_history"]
    assert receipts[-1]["change"] == "acceptance"
    assert receipts[-1]["original"]["checkpoint"]["decision_id"] == final_review["pending_decision"]["decision_id"]
    assert retained in receipts[-1]["original"]["selected"]
    assert all("snapshot" not in step for step in receipts)
    assert [item["run_id"] for item in engine.list_runs(state)] == [run_id]
    assert engine.read_run_events(state, run_id)["events"]

    assert cli.main([
        "--home", str(state.root), "run", "handoff", "export", run_id, "--kind", "training-experiment",
    ]) == 0
    exported = json.loads(capsys.readouterr().out)
    assert exported["owner_head_sha256"] == canonical_sha256(receipts)
    assert exported["execution_authorized"] is False
    assert handoff.inspect_handoff(state, run_id, exported["handoff_id"]) == exported
    assert handoff.list_handoffs(state, run_id)[0]["handoff_sha256"] == exported["handoff_sha256"]

    terminal = receipts[-1]
    incomplete = {**terminal, "original": {**terminal["original"], "selected": []}}
    mutate_run(state, run_id, lambda doc: doc["owner_history"].__setitem__(-1, incomplete))
    with pytest.raises(ValueError, match="original manual decision or completed leaves"):
        _owner_receipts.confirm_acceptance(run_dir, accepted)


@pytest.mark.skipif(sys.platform != "linux", reason="Original reservation recovery uses the Linux boot clock")
@pytest.mark.parametrize("outcome", ["retry", "input-conflict", "native-conflict", "locator-conflict", "wrong-node", "expired"])
def test_owner_run_retries_only_the_unchanged_unsent_reservation(tmp_path, monkeypatch, capsys, outcome):
    state, _ = _training_project(tmp_path)
    prompt_log = _install_inprocess_backends(tmp_path, monkeypatch)
    admitted = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = admitted["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    def fail_send(*args):
        raise OSError("reservation recorded before send")

    with monkeypatch.context() as crash:
        crash.setattr(_tickets, "_authorize_dispatch", fail_send)
        with pytest.raises(OSError, match="reservation recorded before send"):
            engine.advance_run(state, run_id)
    prepared = persistence.document(run_dir)
    attempt, = prepared["prepared_reservation"]["attempts"]
    assert not any(e["event"] == "leaf_dispatched" for e in persistence.events(run_dir))
    assert not prompt_log.exists()
    run_input = agent_runs.run_input
    launches = []

    def inspect_launch(state, project, directory, **kwargs):
        if not launches:
            with _store.state_lock(run_dir):
                assert persistence.document(run_dir)["owner_history"][-1]["original"]["attempts"] == [attempt]
            assert directory == Path(attempt["input_dir"])
            assert (kwargs["run_id"], kwargs["input_digest"], kwargs["deadline"]) == (
                attempt["agent_run_id"], attempt["input_digest"], attempt["window_deadline"],
            )
        launches.append(kwargs["run_id"])
        return run_input(state, project, directory, **kwargs)

    monkeypatch.setattr(agent_runs, "run_input", inspect_launch)
    if outcome == "retry":
        paused = engine.advance_run(state, run_id)
        assert paused["pending_decision"]["short_node"] == "analysis/design"
        assert launches.count(attempt["agent_run_id"]) == 1
        committed = persistence.document(run_dir)["owner_history"]
        assert sum(step["original"].get("attempts") == [attempt] for step in committed) == 1
        assert paused["node_states"][attempt["node"]]["last_run_id"] == attempt["agent_run_id"]
    else:
        if outcome == "input-conflict":
            task = Path(attempt["input_dir"]) / "task.txt"
            task.write_bytes(task.read_bytes() + b"Different local task\n")
            error = "input differs from the explicitly selected digest"
        elif outcome in ("native-conflict", "locator-conflict"):
            storage = state.root / "runs"
            storage.mkdir(exist_ok=True)
            if outcome == "locator-conflict":
                (storage / f"{attempt['agent_run_id']}.inventory.json").touch()
            else:
                (storage / f"{attempt['agent_run_id']}.protocol").mkdir()
            error = "already has native Agent evidence"
        elif outcome == "wrong-node":
            attempt["node"] = "root/unadmitted"
            persistence.replace_document(run_dir, prepared)
            error = "differ from the original ready"
        else:
            monkeypatch.setattr(_dispatch, "measure_tick", lambda _clock: attempt["window_deadline"] + 1)
            error = "original Autopilot reservation deadline expired"
        with pytest.raises(ValueError, match=error):
            engine.advance_run(state, run_id)
        assert persistence.document(run_dir) == prepared
        assert not launches
        assert not prompt_log.exists()


def _book_owner_tickets(ctx, run_id):
    from concurrent.futures import Future

    from ergora.graph.kernel import Ticket

    _, run = _store.load_run_state(ctx.state, run_id)
    window = _scheduler._RoundWindow(ctx, run)
    for entry in _store.active_in_flight_list(run):
        window.frame.active[Future()] = Ticket(entry["node"], None)
        window.started = _types.measure_tick(None)
    batch = window.reserve(window.frame.ready(window.plan))
    return [ticket.payload for ticket in batch.tickets]


def _owner_window_with_completed_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[_types.ExecContext, dict[str, Any]]:
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    config = _training_run_config(workflow="engineering-review")
    config["budget"]["max_concurrency"] = 2
    admitted = engine.start_run(state, raw_config=config, options=engine.StartOptions(owner_receipts=True, auto_advance=False))
    run_id = admitted["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    ctx = _types.ExecContext(state, run_dir)
    first, sibling = _book_owner_tickets(ctx, run_id)
    sibling_outcome, _ = _invocation.execute_dispatch_unlocked(ctx, sibling)
    assert sibling_outcome.status == "succeeded"
    outcome, elapsed = _invocation.execute_dispatch_unlocked(ctx, first)
    assert outcome.status == "succeeded"
    with _store.state_lock(run_dir):
        _, run = _store.load_run_state(state, run_id)
        _scheduler.commit_single_leaf_in_batch_locked(ctx, run, first, outcome, elapsed)
    return ctx, engine.inspect_run(state, run_id)


@pytest.mark.skipif(sys.platform != "linux", reason="Owner reservations require the Linux clock")
@pytest.mark.parametrize("conflict", [False, True])
def test_owner_run_reconciles_an_interrupted_backfill(tmp_path, monkeypatch, conflict):
    ctx, before = _owner_window_with_completed_sibling(tmp_path, monkeypatch)
    run_id = before["run_id"]

    def interrupt(*args):
        raise OSError("backfill prepared")

    with monkeypatch.context() as cut:
        cut.setattr(_tickets, "_authorize_dispatch", interrupt)
        with pytest.raises(OSError, match="backfill prepared"):
            _book_owner_tickets(ctx, run_id)
    pending = persistence.document(ctx.run_dir)
    reserved, = pending["prepared_reservation"]["attempts"]
    sibling, = before["in_flight_leaves"]
    if conflict:
        (ctx.state.root / "runs" / f"{reserved['agent_run_id']}.protocol").mkdir()
        with pytest.raises(ValueError, match="already has native Agent evidence"):
            engine.advance_run(ctx.state, run_id)
        assert persistence.document(ctx.run_dir) == pending
        return
    recovered = engine.advance_run(ctx.state, run_id)
    assert recovered["status"] == "awaiting_acceptance"
    assert recovered["node_states"][sibling["node"]]["last_run_id"] == sibling["agent_run_id"]
    assert recovered["node_states"][reserved["node"]]["last_run_id"] == reserved["agent_run_id"]


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_owner_backfill_clock_failure_preserves_committed_sibling(tmp_path, monkeypatch):
    ctx, before = _owner_window_with_completed_sibling(tmp_path, monkeypatch)
    with monkeypatch.context() as changed:
        changed.setattr(_owner_receipts, "clock_domain", lambda: {**before["owner_clock"], "boot_id": "another-boot"})
        with pytest.raises(ValueError, match="clock domain changed"):
            _book_owner_tickets(ctx, before["run_id"])
    assert engine.inspect_run(ctx.state, before["run_id"]) == before
    recovered = engine.advance_run(ctx.state, before["run_id"])
    sibling, = before["in_flight_leaves"]
    assert recovered["node_states"][sibling["node"]]["last_run_id"] == sibling["agent_run_id"]


@pytest.fixture
def owner_at_final_gate(tmp_path, monkeypatch, capsys) -> tuple[State, dict[str, Any]]:
    if sys.platform != "linux":
        pytest.skip("Owner receipts require a verifiable Linux clock domain")
    state, _ = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    paused = _start_owner_run(state, tmp_path, capsys, auto_advance=True)
    pending = engine.decide_run(
        state, paused["run_id"], "approve", engine.DecisionOptions(expected_decision_id=paused["pending_decision"]["decision_id"]),
    )
    assert pending["status"] == "awaiting_acceptance"
    return state, pending


def _approve_owner(state: State, pending: dict[str, Any]) -> dict[str, Any]:
    return engine.decide_run(
        state, pending["run_id"], "approve",
        engine.DecisionOptions(expected_decision_id=pending["pending_decision"]["decision_id"]),
    )


@pytest.mark.parametrize("invalid", ["node", "phase", "decision_id", "gate"])
def test_owner_writer_requires_canonical_final_acceptance(owner_at_final_gate, invalid):
    state, run = owner_at_final_gate
    run_dir, _ = _store.load_run_state(state, run["run_id"])
    if invalid == "gate":
        run["checkpoints"][profiles.FINAL_ACCEPT_GATE] = {"mode": "human", "when": "before"}
    else:
        run["pending_decision"][invalid] = {"node": run["leaves"][0]["path"], "phase": "before", "decision_id": ""}[invalid]
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, run)
    with pytest.raises(ValueError, match="original manual acceptance checkpoint"):
        _approve_owner(state, run)
    assert engine.inspect_run(state, run["run_id"])["status"] == "awaiting_acceptance"


@pytest.mark.parametrize("invalid", ["custom runner", "dependency order"])
def test_owner_acceptance_verifies_reservation_provenance(owner_at_final_gate, monkeypatch, invalid):
    state, pending = owner_at_final_gate
    accepted = _approve_owner(state, pending)
    run_dir, _ = _store.load_run_state(state, accepted["run_id"])
    receipts = persistence.document(run_dir)["owner_history"]
    first, second, *_ = [i for i, step in enumerate(receipts) if step["change"] == "reservation"]
    if invalid == "custom runner":
        receipts[first]["original"]["attempts"][0]["used_custom_runner"] = True
        error = "original native leaf reservations"
    else:
        receipts[first], receipts[second] = receipts[second], receipts[first]
        error = "original dependency reservation"
    mutate_run(state, accepted["run_id"], lambda doc: doc.update(owner_history=receipts))
    with pytest.raises(ValueError, match=error):
        _owner_receipts.confirm_acceptance(run_dir, accepted)


def test_owner_partial_revision_requires_an_original_target_reservation():
    leaves = {"root/target": {"depends_on": []}}
    checkpoint = {"kind": "node_checkpoint", "node": "root/target", "phase": "after", "round": 1}
    revision = {"change": "revision", "original": {"checkpoint": checkpoint, "from_round": 1, "retained": []}}
    with pytest.raises(ValueError, match="partial revision lacks its original checkpoint"):
        _owner_receipts._original_reservations([revision], leaves)


def test_owner_handoff_rejects_an_automatic_acceptance_source(owner_at_final_gate, monkeypatch):
    state, pending = owner_at_final_gate
    accepted = _approve_owner(state, pending)

    def forge_auto(run):
        run["decision_history"].pop()
        run["checkpoints"]["final_accept"]["mode"] = "auto"

    mutate_run(state, accepted["run_id"], forge_auto)
    # Even an independently confirmed reservation set cannot replace a manual final decision.
    monkeypatch.setattr(_owner_receipts, "accepted_selection", lambda *_args: "a" * 64)
    with pytest.raises(ValueError, match="owner-backed handoff requires human final acceptance"):
        handoff.export_execution_handoff(state, accepted["run_id"], kind="training-experiment")


def test_owner_handoff_uses_frozen_input_and_rejects_replaced_context(owner_at_final_gate, monkeypatch):
    state, pending = owner_at_final_gate
    run_id = _approve_owner(state, pending)["run_id"]
    monkeypatch.setattr(_task_context, "shared_task_prefix", lambda *_a, **_kw: pytest.fail("Rebuilt a bound text-only task"))
    exported = handoff.export_execution_handoff(state, run_id, kind="training-experiment")
    assert handoff.inspect_handoff(state, run_id, exported["handoff_id"]) == exported
    mutate_run(state, run_id, lambda run: run["initial_context"].update(goal="replacement"))
    with pytest.raises(ValueError, match="context differs from the original admission"):
        handoff.inspect_handoff(state, run_id, exported["handoff_id"])


def test_owner_handoff_rejects_staged_work_past_acceptance(owner_at_final_gate):
    state, pending = owner_at_final_gate
    accepted = _approve_owner(state, pending)
    mutate_run(state, accepted["run_id"], lambda doc: doc.update(prepared_reservation={"attempts": [{}]}))
    with pytest.raises(ValueError, match="matching committed owner acceptance"):
        handoff.export_execution_handoff(state, accepted["run_id"], kind="training-experiment")


def test_owner_writer_cannot_advance_a_committed_acceptance(owner_at_final_gate):
    state, pending = owner_at_final_gate
    accepted = _approve_owner(state, pending)
    run_dir, _ = _store.load_run_state(state, accepted["run_id"])
    before = persistence.document(run_dir)
    with _store.state_lock(run_dir), pytest.raises(ValueError, match="cannot follow committed final acceptance"):
        _store.save_run_state(run_dir, accepted)
    assert persistence.document(run_dir) == before


def test_owner_decision_rejects_a_replacement_clock(owner_at_final_gate):
    state, run = owner_at_final_gate
    run_id = run["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    pending = run["pending_decision"]
    pending.update(expires_at_epoch=1, expires_at="1970-01-01T00:00:01Z")
    with _store.state_lock(run_dir):
        before = _store.save_run_state(run_dir, run)
    options = engine.DecisionOptions(expected_decision_id=pending["decision_id"], clock=lambda: 0.0)
    with pytest.raises(ValueError, match="decisions require the authoritative clock"):
        engine.decide_run(state, run_id, "approve", options)
    assert _store.load_run_state(state, run_id)[1] == before
    with pytest.raises(ValueError, match="checkpoint expired"):
        _approve_owner(state, run)
    assert engine.inspect_run(state, run_id)["status"] == "expired"


@pytest.mark.parametrize("value", [True, "100", float("nan"), float("inf"), float("-inf"), 10**1000], ids=[
    "boolean", "string", "nan", "positive-infinity", "negative-infinity", "overflow",
])
def test_autopilot_clock_callbacks_require_finite_numbers(value: Any):
    for sample in (_types.current_epoch, _types.measure_tick):
        with pytest.raises(ValueError, match="clock callback must return a finite number"):
            sample(lambda: value)
        assert sample(lambda: 100) == 100.0


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_owner_history_reserves_bytes_for_stopping_and_stopped(tmp_path, monkeypatch, capsys):
    state, _ = _training_project(tmp_path)
    run = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_dir, _ = _store.load_run_state(state, run["run_id"])
    opening, = persistence.document(run_dir)["owner_history"]
    step_bytes = len(canonical_json_bytes(opening))
    monkeypatch.setattr(_owner_receipts, "_MAX_STEP_BYTES", step_bytes)
    monkeypatch.setattr(_owner_receipts, "_MAX_HISTORY_BYTES", step_bytes * 3)
    before = persistence.document(run_dir)
    with pytest.raises(ValueError, match="history exceeds its byte limit"):
        engine.set_checkpoint(state, run["run_id"], "flow/map", mode="human")
    assert persistence.document(run_dir) == before
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, {**run, "status": "stopping"})
    assert engine.stop_run(state, run["run_id"])["status"] == "stopped"
    receipts = persistence.document(run_dir)["owner_history"]
    assert len(receipts) == 3


@pytest.mark.parametrize(("action", "event"), [("approve", "run_completed"), ("revise", "round_started")])
def test_owner_decision_journal_is_written_once_after_head(owner_at_final_gate, monkeypatch, action, event):
    state, run = owner_at_final_gate
    run_id = run["run_id"]
    options = engine.DecisionOptions(
        expected_decision_id=run["pending_decision"]["decision_id"], note="Repeat the experiment design", auto_advance=False,
    )
    before = engine.read_recent_run_events(state, run_id)

    def fail_head(*_args):
        raise OSError("decision receipt written before head")

    with monkeypatch.context() as cut:
        cut.setattr(_owner_receipts, "extend", fail_head)
        with pytest.raises(OSError, match="decision receipt written before head"):
            engine.decide_run(state, run_id, action, options)
    assert engine.read_recent_run_events(state, run_id) == before
    engine.decide_run(state, run_id, action, options)
    assert [item["event"] for item in engine.read_recent_run_events(state, run_id)[len(before):]] == [event, "decision_recorded"]


def test_native_source_durability_requires_directory_descriptors(tmp_path, monkeypatch):
    monkeypatch.delattr(os, "O_DIRECTORY", raising=False)
    with pytest.raises(ValueError, match="platform directory descriptors"):
        agent_sources.sync_directory_chain(tmp_path)


def test_native_source_rejects_dangling_artifact_link(tmp_path):
    link = tmp_path / "result.txt"
    try:
        link.symlink_to(tmp_path / "missing-result")
    except OSError:
        pytest.skip("Artifact symlinks are unavailable")
    with pytest.raises(ValueError, match="requires an ordinary file"):
        agent_sources.artifact(tmp_path, link.name, 1024)


@pytest.mark.skipif(sys.platform != "linux", reason="Owner openings require the Linux monotonic clock domain")
def test_owner_opening_binds_render_policy_before_dispatch(tmp_path, monkeypatch, capsys):
    state, _ = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    run = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_dir = _store.run_dir(state, run["run_id"])
    steps = persistence.document(run_dir)["owner_history"]
    opening, = steps
    assert opening["original"]["render_policy"] == run["render_policy"] == workflow_definitions.RENDER_POLICY
    del run["render_policy"]
    with pytest.raises(ValueError, match="original admitted scope"):
        _store.save_run_state(run_dir, run)


def _advance_reading_task_mcp(state, run_id, tmp_path, monkeypatch, *, readback=None):
    import asyncio
    from functools import partial

    from fixtures.full_stage_resources import read_all
    from mcp.client import stdio

    backend = invocation.invoke

    def model(*args, task_mcp, **kwargs):
        external = asyncio.run(read_all(task_mcp))
        if readback is not None:
            readback.update(external)
        return backend(*args, task_mcp=task_mcp, **kwargs)

    monkeypatch.setattr(invocation, "invoke", model)
    # The SDK's default stderr may have been captured during import by another test.
    with (tmp_path / "resource-reader.stderr").open("w") as errors, monkeypatch.context() as reader:
        reader.setattr(stdio, "stdio_client", partial(stdio.stdio_client, errlog=errors))
        return engine.advance_run(state, run_id)


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP requires Linux or WSL2")
def test_autopilot_leaves_share_frozen_attachments_after_reopen(tmp_path, monkeypatch, source_task_mcp):
    pytest.importorskip("mcp")
    from fixtures import workflow_support as ws

    import ergora.agents.mcp.audit as mcp_audit
    import ergora.agents.mcp.view as mcp_view
    from ergora.autopilot.attempts import _receipts
    from ergora.autopilot.coordination import observer_input
    from ergora.definitions import agents

    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    nodes = []
    for name, role in (("validation-implementer", "implementer"), ("architecture-reviewer", "reviewer")):
        agent = agents.import_bundle(state, ws.EXAMPLES / "agents" / name)
        nodes.append({**ws.leaf(role, ws.ref(agent, "agent")), "role": role})
    workflow = ws.definition("shared-review", nodes)
    bundle = tmp_path / "shared-review"
    skill = bundle / "skills" / "shared"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: shared\ndescription: Shared reference\n---\nConsult the reference.\n")
    reference = b"shared frozen reference\x00\xff"
    (skill / "reference.bin").write_bytes(reference)
    workflow["resources"] = [{"id": "shared", "kind": "skill", "path": "skills/shared", "digest": assets.digest_tree(skill)[0]}]
    installed = workflow_definitions.import_bundle(state, ws.write_bundle(bundle, workflow))
    config = _training_run_config(workflow=workflow["id"], auto_accept=True)
    profiles.save_profile(state, "panel", {**config, "mode": "task-mcp"})
    evidence = tmp_path / "metrics.txt"
    metrics = b"frozen metric\r\n" * 2048  # Spans multiple read pages.
    evidence.write_bytes(metrics)
    assert cli.main(["--home", str(state.root), "run", "start", "--profile", "panel",
                     "--no-advance", "--evidence-file", str(evidence)]) == 0
    opening, = engine.list_runs(state)
    run_id = opening["run_id"]
    evidence.unlink()
    run = _advance_reading_task_mcp(State(state.root), run_id, tmp_path, monkeypatch)
    assert run["status"] == "completed", run["stop_reason"]
    exported_handoff = handoff.export_execution_handoff(state, run_id, kind="development-work")
    relocated = tmp_path / "relocated"
    shutil.copytree(state.root, relocated)
    shutil.rmtree(state.root)
    state = State(relocated, read_only=True)
    owner, run = _store.load_run_state(state, run_id)
    for leaf in run["leaves"]:
        verified = _receipts.verify_leaf(state, run, leaf)
        assert Path(verified.supplied_input["inventory_root"]) == owner
    reopened = handoff.inspect_handoff(state, run_id, exported_handoff["handoff_id"])
    assert reopened["handoff_sha256"] == exported_handoff["handoff_sha256"]
    observed = observer_input.read(state, "demo-proj", run_id, installed["digest"])
    assert {row["node"] for row in observed["attempts"].values()} == {"root/implementer", "root/reviewer"}
    bodies = {hashlib.sha256(body).hexdigest(): body for body in (reference, metrics)}
    for attempt, row in observed["attempts"].items():
        native = state.root / "runs" / attempt
        scope_path = native.with_suffix(".scope.json")
        scope = json.loads(scope_path.read_bytes())
        view = mcp_view.ResourceView(scope, scope=scope_path)
        sibling = "architecture-reviewer" if row["node"] == "root/implementer" else "validation-implementer"
        with pytest.raises(ValueError, match="Unknown task resource"):
            view.read(f"definitions/agent/{sibling}/1.0.0/instructions.md")
        coverage = mcp_audit.verify_reads(scope, native.with_suffix(".mcp-native.jsonl").read_bytes())["attachments"]
        assert {item["sha256"] for item in coverage.values()} == bodies.keys()
        for uri, item in coverage.items():
            body = bodies[item["sha256"]]
            assert item["covered_bytes"] == row["resources"][uri]["size"] == len(body)
            if body == metrics:
                assert view.read(uri, max_bytes=128)["content"].encode() == metrics[:128]
        assert not (native.with_suffix(".input") / "assets").exists()
    assert len(list((owner / "inputs").iterdir())) == 2
    assert not list((owner / "inputs").glob("*/assets"))
    for body in bodies.values():
        copies = [p for root in (owner, state.root / "runs") for p in root.rglob("*")
                  if p.is_file() and p.stat().st_size == len(body) and p.read_bytes() == body]
        assert len(copies) == 1 and copies[0].is_relative_to(owner)

    exported = tmp_path / "standalone"
    workflow_definitions.export_input(next((owner / "inputs").iterdir()), exported)
    owner.rename(tmp_path / "archived")
    standalone = workflow_definitions.inspect_input(exported)
    evidence_entry, = standalone["request"]["operator_evidence"]
    assert (exported / "assets" / evidence_entry["uri"]).read_bytes() == metrics


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP requires Linux or WSL2")
@pytest.mark.parametrize("omit_index", [False, True])
def test_handoff_binds_scoped_evidence_to_original_attempt(tmp_path, monkeypatch, omit_index, source_task_mcp):
    import asyncio

    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from ergora.agents.attempts import invocation

    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    config = _training_run_config(workflow=workflow, auto_accept=True)
    config["mode"] = "task-mcp"
    left, right = tmp_path / "before" / "metrics.txt", tmp_path / "after" / "metrics.txt"
    for path in (left, right):
        path.parent.mkdir()
        path.write_bytes(path.parent.name.encode())
    run = engine.start_run(state, raw_config=config,
                           options=engine.StartOptions(auto_advance=False, evidence_files=(left, right, left)))
    left.unlink()
    right.write_bytes(b"changed")
    backend = invocation.invoke

    async def read_files(configuration):
        async with (
            stdio_client(StdioServerParameters(**configuration), errlog=sys.stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            await session.list_tools()
            listing = await session.call_tool("list", {"path": "operator-evidence"})
            listing_text = listing.content[0]
            assert listing_text.type == "text"
            rows = json.loads(listing_text.text)["files"]
            delivered = []
            for row in rows:
                assert not row["inlined_in_prompt"]
                page = await session.call_tool("read", {"path": row["uri"]})
                page_text = page.content[0]
                assert page_text.type == "text"
                delivered.append(json.loads(page_text.text)["content"])
            assert delivered == ["before", "after", "before"]

    def model(*args, task_mcp, **kwargs):
        asyncio.run(read_files(task_mcp))
        return backend(*args, task_mcp=task_mcp, **kwargs)

    monkeypatch.setattr(invocation, "invoke", model)
    prefix = _task_context.shared_task_prefix

    def without_index(*args, **kwargs):
        opening = prefix(*args, **kwargs)
        header, marker, _ = opening.partition(b"\nOperator Evidence (read by URI through task-mcp):")
        assert marker
        return header + b"\n"

    with monkeypatch.context() as dispatch:
        if omit_index:
            dispatch.setattr(_task_context, "shared_task_prefix", without_index)
        accepted = engine.advance_run(state, run["run_id"])
    assert accepted["status"] == "completed", accepted["stop_reason"]
    if omit_index:
        with pytest.raises(ValueError, match="frozen task differs from its opening header or operator evidence"):
            handoff.export_execution_handoff(state, run["run_id"], kind="development-work")
        return
    exported = handoff.export_execution_handoff(state, run["run_id"], kind="development-work")
    assert handoff.inspect_handoff(state, run["run_id"], exported["handoff_id"]) == exported
    mutate_run(state, run["run_id"], lambda doc: doc["initial_context"]["evidence_files"].pop())
    with pytest.raises(ValueError, match="operator evidence differs"):
        handoff.export_execution_handoff(state, run["run_id"], kind="development-work")


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize(("damage", "reason"), [
    ("deleted", "missing"), ("corrupted", "SHA-256 mismatch"), ("digest", "SHA-256 mismatch"),
    ("input", "inspect_run verification"), ("verdict", "differs from on-disk result verdict"),
    ("forged_runner", "differs from on-disk result verdict"),
])
def test_final_gate_rechecks_original_receipt_after_reload(tmp_path, monkeypatch, damage, reason):
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch, reviewer_verdict="request-changes")
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    config = _training_run_config(workflow=workflow)
    config["budget"]["max_rounds"] = 1
    paused = engine.start_run(state, raw_config=config)
    run_id = paused["run_id"]
    directory = state.root / "autopilot" / "runs" / run_id
    node = paused["node_states"]["root/review"]
    assert node["verdict"] == "request-changes"
    node.pop("used_custom_runner")
    original = state.root / "runs" / node["last_run_id"] / "result.json"
    if damage == "deleted":
        original.unlink()
    elif damage == "corrupted":
        original.write_bytes(original.read_bytes() + b"\n")
    elif damage in ("digest", "input"):
        node["output_sha256" if damage == "digest" else "last_input_digest"] = "f" * 64
    else:
        node["verdict"] = "approve"
        if damage == "forged_runner":
            node["used_custom_runner"] = True
    _store.save_run_state(directory, paused)

    reopened = State(state.root)
    held = engine.set_checkpoint(reopened, run_id, "final_accept", mode="auto")
    assert held["status"] == "awaiting_acceptance"
    assert held["checkpoint_changes"][-1]["released_paused_checkpoint"] is False
    assert reason in held["pending_decision"]["summary"]
    assert "approve" not in held["pending_decision"]["options"]
    assert held["acceptance_report"]["all_reviews_approved"] is False
    assert held["acceptance_report"]["review_verdicts"][0]["verdict"] is None
    with pytest.raises(ValueError, match=reason):
        engine.decide_run(reopened, run_id, "approve")
    held.update(status="running", pending_decision=None)
    _store.save_run_state(directory, held)
    rechecked = engine.advance_run(reopened, run_id)
    assert rechecked["status"] == "awaiting_acceptance"
    assert reason in rechecked["pending_decision"]["summary"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize(("decision", "requirement", "released"), [
    ("approve", "required", True), ("undecided", "required", False),
    ("request-changes", "required", False), ("approve", "advisory", False),
])
def test_checkpoint_release_uses_original_review_policy(tmp_path, monkeypatch, decision, requirement, released):
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch, reviewer_verdict=decision)
    workflow = _install_single_reviewer_workflow(state, tmp_path, requirement)
    config = _training_run_config(workflow=workflow)
    config["budget"]["max_rounds"] = 1
    schema = agent_definitions.result_schema

    def historical_schema(names, review):
        result = schema(names, review)
        if review:
            result["properties"]["decision"] = {"type": "string"}
        return result

    with monkeypatch.context() as writer:
        if decision == "undecided":
            writer.setattr(agent_definitions, "result_schema", historical_schema)
        run = engine.start_run(state, raw_config=config)
    updated = engine.set_checkpoint(
        State(state.root),
        run["run_id"],
        "final_accept",
        mode="auto",
        options=engine.CheckpointOptions(expected_decision_id=run["pending_decision"]["decision_id"]),
    )
    assert updated["checkpoint_changes"][-1]["released_paused_checkpoint"] is released
    final = engine.advance_run(state, run["run_id"])
    assert final["status"] == ("completed" if released else "awaiting_acceptance")
    assert final["acceptance_report"]["review_verdicts"] == [
        {"node": "review", "verdict": "unknown" if decision == "undecided" else decision, "review_requirement": requirement}
    ]


@pytest.mark.parametrize("cut", [0, 1])
def test_decision_replay_after_atomic_event_rollback(owner_at_final_gate, monkeypatch, cut):
    state, pending = owner_at_final_gate
    run_id = pending["run_id"]
    directory, _ = _store.load_run_state(state, run_id)
    notified = []
    options = engine.DecisionOptions(expected_decision_id=pending["pending_decision"]["decision_id"],
                                     note="  Accepted  ", on_event=notified.append)
    before = persistence.events(directory)
    insert = _events.insert

    def fail_event(*args, **kwargs):
        entry = insert(*args, **kwargs)
        if entry.get("event_slot") == cut:
            raise OSError("interrupted event")
        return entry

    with monkeypatch.context() as crash:
        crash.setattr(_events, "insert", fail_event)
        with pytest.raises(OSError, match="interrupted"):
            engine.decide_run(state, run_id, "approve", options)
    assert engine.inspect_run(state, run_id) == pending
    assert persistence.events(directory) == before and not notified
    reopened = State(state.root)
    committed = engine.decide_run(reopened, run_id, "approve", options)
    assert committed["fencing_epoch"] == pending["fencing_epoch"] + 1 and committed["status"] == "completed"
    rows = [item for item in engine.read_recent_run_events(state, run_id) if item.get("decision_id") == options.expected_decision_id]
    assert [(row["event_slot"], row["event"]) for row in rows] == [(0, "run_completed"), (1, "decision_recorded")]
    assert rows[0]["seq"] + 1 == rows[1]["seq"] and rows[1]["details"]["note"] == "Accepted"
    repaired = persistence.events(directory)
    assert repaired[:len(before)] == before
    assert engine.decide_run(reopened, run_id, "approve", options) == engine.inspect_run(state, run_id)
    assert persistence.events(directory) == repaired and engine.inspect_run(state, run_id) == committed
    assert notified == rows


def test_committed_revision_repairs_before_auto_advance(owner_at_final_gate, monkeypatch):
    state, pending = owner_at_final_gate
    run_id = pending["run_id"]
    decision_id = pending["pending_decision"]["decision_id"]
    options = engine.DecisionOptions(expected_decision_id=decision_id, note="Check again")

    def interrupted(*_args):
        raise OSError("interrupted before advance")

    with monkeypatch.context() as crash:
        crash.setattr(_scheduler, "drive_run", interrupted)
        with pytest.raises(OSError, match="interrupted before advance"):
            engine.decide_run(state, run_id, "revise", options)
    committed = engine.inspect_run(state, run_id)
    assert committed["status"] == "running" and committed["round"] == 2
    for action, note, blockers in (("approve", "Check again", ()), ("revise", "Changed", ()), ("revise", "Check again", ("another",))):
        with pytest.raises(ValueError, match="Conflicting request for committed decision_id"):
            engine.decide_run(state, run_id, action, engine.DecisionOptions(expected_decision_id=decision_id, note=note),
                              carryover_blockers=blockers)
    assert engine.inspect_run(state, run_id) == committed
    directory, _ = _store.load_run_state(state, run_id)
    with _store.advance_lock(directory):
        assert engine.decide_run(state, run_id, "revise", options) == committed
    advanced = engine.decide_run(State(state.root), run_id, "revise", options)
    assert advanced["status"] == "awaiting_decision" and advanced["round"] == 2
    assert len(advanced["round_history"]) == 1
    assert len([row for row in engine.read_recent_run_events(state, run_id) if row.get("decision_id") == decision_id]) == 2
    assert engine.decide_run(state, run_id, "revise", options) == advanced


def test_revision_cannot_replay_an_unknown_carryover_selection(tmp_path):
    state, _ = _handoff_project(tmp_path)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    config = _training_run_config(workflow=workflow)
    config["inputs"]["carryover_blockers"] = [{
        "producer_leaf": "root/review", "attempt": 1, "round": 1, "blocker": "Missing measurement",
        "suggested_direction": "Repeat measurement", "needed_result": "Latency", "evidence_ref": "notes.md",
    }]
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(
        leaf_runner=lambda _: {"status": "succeeded", "result": {"decision": "approve"}},
    ))
    run_id = run["run_id"]
    selected = [run["advisory_blocker_handoffs"][0]["id"]]
    options = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"],
                                     note="Measure again", auto_advance=False)
    revised = engine.decide_run(state, run_id, "revise", options, carryover_blockers=selected)
    assert [item["id"] for item in revised["advisory_blocker_handoffs"]] == selected
    assert engine.decide_run(state, run_id, "revise", options, carryover_blockers=selected) == revised

    def omit_request(doc):
        entry = doc["decision_history"][-1]
        del entry["carryover_blockers"]

    mutate_run(state, run_id, omit_request)
    historical = engine.inspect_run(state, run_id)
    reopened = State(state.root)
    for retry in (None, selected):
        with pytest.raises(ValueError, match="carryover"):
            engine.decide_run(reopened, run_id, "revise", options, carryover_blockers=retry)
        assert engine.inspect_run(reopened, run_id) == historical


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts bind the original Linux clock")
@pytest.mark.parametrize(("workflow", "kind"), [
    ("engineering-review", "development-work"),
    ("test-training-dag", "training-experiment"),
])
def test_owner_receipts_follow_the_resolved_workflow(tmp_path, monkeypatch, capsys, workflow, kind):
    state, _ = _training_project(tmp_path) if workflow == "test-training-dag" else _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch, reviewer_response=json.dumps({
        "findings": [], "evidence": ["Candidate plan"], "limitations": [],
    }))
    config = _training_run_config(workflow=workflow, auto_accept=True)
    config["inputs"]["extra"]["problem_brief"] = {"hard_constraints": ["retain parity"]}
    config["budget"]["max_concurrency"] = 2
    source = tmp_path / "workflow.json"
    source.write_text(json.dumps(config), encoding="utf-8")
    arguments = ["--home", str(state.root), "run"]

    def run_cli(*command):
        assert cli.main([*arguments, *command]) == 0
        return json.loads(capsys.readouterr().out)

    opening = run_cli("start", str(source), "--no-advance", "--human-gate", "final_accept", "--owner-receipts")
    assert opening["initial_context"]["problem_brief"] == {"hard_constraints": ["retain parity"]}
    assert "problem_brief" not in opening["config"]["inputs"]["extra"]
    run_id = opening["run_id"]
    if kind == "training-experiment":
        assert len(opening["leaves"]) == 5
        assert all(row["mode"] == "text-only" for row in opening["admission"]["routes"])
        assert all(item["code"] != "text_only_unreadable_skill_attachments" for item in opening["admission"]["diagnostics"])
    directory, _ = _store.load_run_state(state, run_id)
    assert persistence.document(directory)["owner_history"][0]["change"] == "opening"
    pending = run_cli("advance", run_id)
    assert pending["status"] == "awaiting_acceptance"
    with pytest.raises(ValueError, match="manual final acceptance"):
        engine.set_checkpoint(state, run_id, "final_accept", mode="auto")
    decision_id = pending["pending_decision"]["decision_id"]
    assert run_cli("decide", run_id, "approve", "--decision-id", decision_id)["status"] == "completed"
    reopened = State(state.root, read_only=True)
    receipts = persistence.document(directory)["owner_history"]
    assert receipts[-1]["change"] == "acceptance"
    if kind == "development-work":
        with pytest.raises(ValueError, match="training-experiment.*experiment-planner"):
            handoff.export_execution_handoff(reopened, run_id, kind="training-experiment")
    exported = run_cli("handoff", "export", run_id, "--kind", kind)
    assert handoff.inspect_handoff(reopened, run_id, exported["handoff_id"]) == exported
    assert exported["owner_head_sha256"] == canonical_sha256(receipts) and exported["execution_authorized"] is False
    assert [row["node"] for row in exported["leaf_receipts"]] == [leaf["path"] for leaf in opening["leaves"]]
    if kind == "development-work":
        assert len(exported["payload"]["stage_receipts"]["review"]) == 4
    else:
        assert exported["payload"]["experiment_draft_scaffold"]["contract_approved"] is False


def test_writable_workflow_rejected_before_owner_allocation(tmp_path):
    from fixtures import workflow_support

    from ergora.definitions import agents

    state, _ = _handoff_project(tmp_path)
    agent = agents.import_bundle(state, workflow_support.EXAMPLES / "agents/architecture-reviewer")
    leaf = workflow_support.leaf("edit", workflow_support.ref(agent, "agent"))
    leaf["permissions"]["write"] = ["workspace"]
    workflow = workflow_support.definition("workspace-edit", [leaf])
    workflow["permissions"] = leaf["permissions"]
    workflow_definitions.import_bundle(state, workflow_support.write_bundle(tmp_path / "workflow", workflow))
    with pytest.raises(ValueError, match="readonly-safe.*root/edit"):
        engine.start_run(state, raw_config=_training_run_config(workflow=workflow["id"]), options=engine.StartOptions(owner_receipts=True))
    assert not (state.root / "autopilot" / "runs").exists()


@pytest.mark.parametrize("error", [ValueError("reservation conflict"), OSError("storage unavailable")])
@pytest.mark.parametrize("window_started", [None, 0.0])
def test_scheduler_propagates_infrastructure_failure(tmp_path, monkeypatch, error, window_started):
    def fail_prepare(*args, **kwargs):
        raise error

    monkeypatch.setattr(_dispatch, "prepare_tickets_locked", fail_prepare)
    context = _types.ExecContext(State(tmp_path / "home"), tmp_path / "run")
    candidates = [{"path": "root/probe"}]
    with pytest.raises(type(error)) as raised:
        _scheduler._prepare_batch_locked(context, {}, candidates, window_started)
    assert raised.value is error


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_measured_approval_rejects_forged_native_verdict(tmp_path, monkeypatch):
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch, reviewer_verdict="request-changes")
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    config = _training_run_config(workflow=workflow, extra={"review_stage": "measured-adoption"})
    config["budget"]["max_rounds"] = 1
    evidence = tmp_path / "measurement.txt"
    evidence.write_text("Paired timing from the operator", encoding="utf-8")
    paused = engine.start_run(state, raw_config=config, options=engine.StartOptions(evidence_files=(evidence,)))
    report = paused["acceptance_report"]
    trust = {**report["evidence_trust"], "measured_adoption_eligible": True, "verified_by_training_readback": True}
    monkeypatch.setattr(_admission, "evaluate_evidence_trust", lambda _: trust)
    paused["node_states"]["root/review"].update(verdict="approve", used_custom_runner=True)
    report["all_reviews_approved"] = True
    run_id = paused["run_id"]
    _store.save_run_state(state.root / "autopilot" / "runs" / run_id, paused)
    with pytest.raises(ValueError, match="differs from on-disk result verdict"):
        engine.decide_run(State(state.root), run_id, "approve")
    assert engine.inspect_run(state, run_id)["status"] == "awaiting_acceptance"


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_final_gate_rejects_same_leaf_receipt_from_another_run(tmp_path, monkeypatch):
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    config = _training_run_config(workflow=workflow)
    first = engine.start_run(state, raw_config=config)
    second = engine.start_run(state, raw_config=config)
    assert first["manifest_digest"] == second["manifest_digest"]
    second["node_states"] = first["node_states"]
    run_id = second["run_id"]
    _store.save_run_state(state.root / "autopilot" / "runs" / run_id, second)
    held = engine.set_checkpoint(state, run_id, "final_accept", mode="auto")
    assert held["status"] == "awaiting_acceptance"
    assert "Autopilot parent" in held["pending_decision"]["summary"]


def test_live_runner_cannot_authorize_reopened_synthetic_receipts(tmp_path):
    state, _ = _handoff_project(tmp_path)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")

    class Reviewer:
        __slots__ = ()

        def review(self, _request):
            return {"status": "succeeded", "result": {"summary": "Synthetic review", "decision": "approve"}}

    reviewer = Reviewer()
    run = engine.start_run(state, raw_config=_training_run_config(workflow=workflow), options=engine.StartOptions(leaf_runner=reviewer.review))
    run_id = run["run_id"]
    assert run["acceptance_report"]["all_reviews_approved"]
    with pytest.raises(ValueError, match="original result receipt is missing"):
        engine.decide_run(state, run_id, "approve", engine.DecisionOptions(leaf_runner=lambda _: pytest.fail("unexpected dispatch")))
    with pytest.raises(ValueError, match="original result receipt is missing"):
        engine.decide_run(State(state.root), run_id, "approve", engine.DecisionOptions(leaf_runner=reviewer.review))
    assert engine.decide_run(state, run_id, "approve", engine.DecisionOptions(leaf_runner=reviewer.review))["status"] == "completed"
    with pytest.raises(ValueError, match="original result receipt is missing"):
        handoff.export_execution_handoff(state, run_id, kind="development-work")


def test_owner_checkpoint_deadlines_cannot_use_injected_clock(owner_at_final_gate):
    state, run = owner_at_final_gate
    run_id = run["run_id"]
    directory, _ = _store.load_run_state(state, run_id)
    run["pending_decision"].update(expires_at_epoch=2e10, expires_at="future")
    with _store.state_lock(directory):
        saved = _store.save_run_state(directory, run)

    def later():
        return 3e10

    operations = [
        lambda: engine.set_checkpoint(state, run_id, "final_accept", mode="auto", options=engine.CheckpointOptions(clock=later)),
        lambda: engine.inspect_run(state, run_id, clock=later),
        lambda: engine.advance_run(state, run_id, clock=later),
        lambda: engine.stop_run(state, run_id, clock=later),
    ]
    for operation in operations:
        with pytest.raises(ValueError, match="authoritative clock"):
            operation()
        assert engine.inspect_run(state, run_id) == saved


@pytest.mark.parametrize(("field", "reason"), [("project_revision", "project revision"), ("policy", "Agent policy")])
def test_owner_acceptance_and_export_verify_native_provenance(owner_at_final_gate, field, reason):
    state, pending = owner_at_final_gate
    leaf = pending["leaves"][-1]
    run_id = pending["node_states"][leaf["path"]]["last_run_id"]
    original = agent_sources.record(state, pending["project"], run_id)
    changed = {**original, field: {"mode": "task-mcp"} if field == "policy" else original["project_revision"] + 1}

    def write(record):
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE project=? AND id=?", (json.dumps(record), pending["project"], run_id))

    write(changed)
    with pytest.raises(ValueError, match=reason):
        _approve_owner(state, pending)
    write(original)
    accepted = _approve_owner(state, pending)
    write(changed)
    with pytest.raises(ValueError, match=reason):
        handoff.export_execution_handoff(state, accepted["run_id"], kind="training-experiment")


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
@pytest.mark.parametrize(("field", "reason"), [("policy", "Agent policy"), ("project_revision", "project revision")])
def test_native_provenance_at_acceptance_and_handoff(tmp_path, monkeypatch, field, reason):
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    paused = engine.start_run(state, raw_config=_training_run_config(workflow=workflow))
    assert paused.get("render_policy") == workflow_definitions.RENDER_POLICY and "owner_clock" not in paused
    run_id = paused["run_id"]
    agent_id = paused["node_states"]["root/review"]["last_run_id"]
    original = agent_sources.record(state, paused["project"], agent_id)
    stripped = dict(original)
    del stripped[field]

    def write(record):
        with state.connect() as db:
            db.execute("UPDATE agent_runs SET document=? WHERE project=? AND id=?",
                       (json.dumps(record), paused["project"], agent_id))

    write(stripped)
    with pytest.raises(ValueError, match=reason):
        engine.decide_run(state, run_id, "approve")
    assert engine.inspect_run(state, run_id) == paused
    write(original)
    assert engine.decide_run(state, run_id, "approve")["status"] == "completed"
    write(stripped)
    with pytest.raises(ValueError, match=reason):
        handoff.export_execution_handoff(state, run_id, kind="development-work")


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_after_leaf_checkpoint_requires_the_original_result(tmp_path, monkeypatch):
    state, _ = _handoff_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    config = _training_run_config(workflow=workflow)
    config["checkpoints"] = {"review": {"mode": "human", "when": "after"}}
    paused = engine.start_run(state, raw_config=config)
    run_id = paused["run_id"]
    assert paused["pending_decision"]["phase"] == "after" and paused["status"] == "awaiting_decision"
    agent_id = paused["node_states"]["root/review"]["last_run_id"]
    result = state.root / "runs" / agent_id / "result.json"
    original = result.read_bytes()
    result.unlink()
    reopened = State(state.root)
    paused_dec_id = paused["pending_decision"]["decision_id"]
    with pytest.raises(ValueError, match="original result receipt is missing"):
        engine.set_checkpoint(
            reopened,
            run_id,
            "review",
            mode="auto",
            options=engine.CheckpointOptions(expected_decision_id=paused_dec_id),
        )
    assert engine.inspect_run(reopened, run_id) == paused
    with pytest.raises(ValueError, match="original result receipt is missing"):
        engine.decide_run(reopened, run_id, "approve", engine.DecisionOptions(auto_advance=False))
    assert engine.inspect_run(reopened, run_id) == paused
    result.write_bytes(original)
    released = engine.set_checkpoint(
        reopened,
        run_id,
        "review",
        mode="auto",
        options=engine.CheckpointOptions(expected_decision_id=paused_dec_id),
    )
    assert released["status"] == "running" and released["node_states"]["root/review"]["after_approved_round"] == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and filesystem checks")
def test_handoff_requires_original_ceiling_decision(tmp_path, monkeypatch):
    state, _ = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    run = _run_accepted_proposal(state)
    mutate_run(state, run["run_id"], lambda doc: doc.update(
        loop_stop_reason="ceiling_reached", decision_card={"relaxations": []},
    ))
    with pytest.raises(ValueError, match="original benchmark grant"):
        handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")


@pytest.mark.parametrize("source", ["project_binding", "explicit_config", "implicit_model", "changed_after_booking"])
def test_native_reviewer_uses_binding_admitted_before_upgrade(tmp_path, monkeypatch, source):
    from ergora.agents import run_inspection
    from ergora.agents.backend_adapters.codex import CodexBackend
    from ergora.configuration import projects

    state, _ = _handoff_project(tmp_path)

    native_command = CodexBackend.command

    def command(self, request):
        argv, _ = native_command(self, request)
        assert argv[argv.index("--model") + 1] == "gpt-5.4"
        program = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())"
        reply = {"summary": "Reviewed", "decision": "approve", "artifacts": {"response": "ok"}}
        return [sys.executable, "-c", program, str(request.protocol / "result.json")], json.dumps(reply)

    monkeypatch.setattr(CodexBackend, "command", command)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    config = _training_run_config(workflow=workflow, auto_accept=True)
    explicit = tmp_path / "inference.toml"
    if source == "project_binding":
        projects.bind_roles(state, "demo-proj", {"reviewer": {"tool": "codex", "model": "gpt-5.4"}}, expected_revision=1)
        config["routing"] = {"use_project_bindings": True}
    else:
        explicit.write_text('model="gpt-5.4"\n' if source == "explicit_config" else "", encoding="utf-8")
        config["routing"] = {"codex_config": str(explicit)}
    admitted = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    route, = admitted["admission"]["routes"]
    assert route.get("model") == ("gpt-5.4" if source in ("project_binding", "explicit_config") else None)
    if source == "project_binding":
        projects.bind_roles(state, "demo-proj", {"reviewer": {"tool": "codex", "model": "gpt-6.2-sol"}}, expected_revision=2)
    elif source != "changed_after_booking":
        explicit.write_text('model="gpt-6.2-sol"\n', encoding="utf-8")
    cold = State(state.root)
    if source == "implicit_model":
        with pytest.raises(ValueError, match="admitted leaf binding"):
            engine.advance_run(cold, admitted["run_id"])
        assert not (state.root / "autopilot" / "runs" / admitted["run_id"] / "inputs").exists()
        assert run_inspection.runs(cold, admitted["project"]) == []
        return
    if source == "changed_after_booking":
        def change_config(event):
            if event["event"] == "leaf_dispatched":
                explicit.write_text('model="gpt-6.2-sol"\n', encoding="utf-8")

        failed = engine.advance_run(cold, admitted["run_id"], on_event=change_config)
        assert failed["status"] == "failed" and "originally admitted model" in failed["stop_reason"]
        assert run_inspection.runs(cold, admitted["project"]) == []
        return
    if source == "project_binding":
        # Project revision changed after admission, so advance_run fails closed on revision drift rather than switching models.
        with pytest.raises(ValueError, match="project revision|revision"):
            engine.advance_run(cold, admitted["run_id"])
        return
    final = engine.advance_run(cold, admitted["run_id"])
    assert final["status"] == "completed", final.get("stop_reason")
    native = run_inspection.inspect_run(cold, final["project"], final["node_states"][route["path"]]["last_run_id"])["run"]
    assert (native["binding"]["tool"], native["binding"]["model"], native["policy"]["mode"]) == (
        route["tool"], "gpt-5.4", route["mode"])
    directory = _store.run_dir(cold, final["run_id"])
    original_state = persistence.document(directory)
    mutate_run(state, final["run_id"], lambda doc: doc["node_states"][route["path"]].pop("dispatch_budget"))
    with pytest.raises(ValueError, match="dispatch budget"):
        handoff.export_execution_handoff(cold, final["run_id"], kind="development-work")
    persistence.replace_document(directory, original_state)
    with state.transaction() as db:
        db.execute("UPDATE autopilot_runs SET admission_bindings=NULL WHERE run_id=?", (directory.name,))
    mutate_run(state, final["run_id"], lambda doc: doc["admission"].pop("leaf_bindings_sha256"))
    with pytest.raises(ValueError, match="leaf bindings"):
        handoff.export_execution_handoff(cold, final["run_id"], kind="development-work")


def test_ordinary_extended_wall_producer_receipt_verifies_for_dependent(tmp_path, monkeypatch):
    from fixtures import workflow_support as ws

    from ergora.agents.backend_adapters.codex import CodexBackend
    from ergora.autopilot.attempts import _receipts
    from ergora.definitions import agents

    state, _ = _handoff_project(tmp_path)

    def command(self, request):
        program = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())"
        reply = (
            {"summary": "Reviewed", "decision": "approve", "artifacts": {"response": "ok"}}
            if request.role == "reviewer"
            else {"summary": "Implemented", "artifacts": {"response": "ok"}}
        )
        return [sys.executable, "-c", program, str(request.protocol / "result.json")], json.dumps(reply)

    monkeypatch.setattr(CodexBackend, "command", command)
    impl = agents.import_bundle(state, ws.EXAMPLES / "agents/validation-implementer")
    rev = agents.import_bundle(state, ws.EXAMPLES / "agents/architecture-reviewer")
    nodes = [
        {**ws.leaf("producer", ws.ref(impl, "agent")), "role": "implementer"},
        {**ws.leaf("dependent", ws.ref(rev, "agent")), "role": "reviewer", "depends_on": ["producer"]},
    ]
    workflow = ws.definition("extended-wall-chain", nodes)
    workflow_definitions.import_bundle(state, ws.write_bundle(tmp_path / "extended-wall-chain", workflow))
    config = _training_run_config(workflow=workflow["id"], auto_accept=True)
    config["routing"] = {"backend": "codex", "effort": "max", "review_effort": "xhigh"}
    config["budget"].update({"wall_seconds": 5400, "leaf_timeout_seconds": 120})
    admitted = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    final = engine.advance_run(State(state.root), admitted["run_id"])
    assert final["status"] == "completed", final.get("stop_reason")
    assert any(leaf.get("depends_on") for leaf in final["leaves"])
    for leaf in final["leaves"]:
        assert final["node_states"][leaf["path"]]["status"] == "completed"
        verified = _receipts.verify_leaf(State(state.root), final, leaf)
        assert verified.receipt["verified"] is True


@pytest.mark.skipif(sys.platform != "linux", reason="Native owner receipts require Linux")
@pytest.mark.parametrize("operator", [False, True])
def test_selective_revision_retains_original_receipts_through_handoff_and_observation(tmp_path, monkeypatch, operator):
    from ergora.autopilot.coordination import observer_input

    state, _ = _training_project(tmp_path)
    prompts = _install_inprocess_backends(tmp_path, monkeypatch, request_first_revision=not operator)
    config = _training_run_config()
    config["loop"] = {"revise_from": "root/kernel/assess"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(owner_receipts=True))
    if operator:
        run = engine.decide_run(State(state.root), run["run_id"], "revise", engine.DecisionOptions(
            expected_decision_id=run["pending_decision"]["decision_id"], note="Supply the missing measurement",
        ))
    assert run["status"] == "awaiting_acceptance", run["stop_reason"]
    assert run["round"] == 2 and run["acceptance_report"]["all_reviews_approved"]
    run = _approve_owner(state, run)
    synthesized, review = "root/kernel/assess", "root/measurement/review"
    reset = [synthesized, review]
    before, = run["round_history"]
    retained = [leaf["path"] for leaf in run["leaves"] if leaf["path"] not in reset]
    assert len(retained) == 3
    for path, node in run["node_states"].items():
        if path in retained:
            assert node["attempts"] == 1 and node["completed_round"] == 1
            assert node["last_run_id"] == before["node_states"][path]["last_run_id"]
        else:
            assert node["attempts"] == 2 and node["completed_round"] == 2
            assert node["last_run_id"] != before["node_states"][path]["last_run_id"]
    events = engine.read_run_events(state, run["run_id"])["events"]
    revision, = [e["details"] for e in events if e["event"] == "round_started" and e["details"]["round"] == 2]
    assert revision["reset_leaves"] == reset and revision["preserved_leaves"] == retained
    assert 'Supply the missing measurement' in revision["note"]
    prompt, = [json.loads(line)["prompt"] for line in prompts.read_text().splitlines()
               if f"Target Leaf: {synthesized}" in line and "(round 2/" in line]
    assert "Supply the missing measurement" in prompt
    exported = handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")
    assert handoff.inspect_handoff(state, run["run_id"], exported["handoff_id"]) == exported
    observed = observer_input.read(state, run["project"], run["run_id"], run["admission"]["coverage"]["root_digest"])
    assert len(observed["attempts"]) == 7
    assert sorted(row["node"] for row in observed["attempts"].values() if row["round"] == 2) == reset

    history = persistence.document(_store.run_dir(state, run["run_id"]))["owner_history"]
    revision_step, = [step for step in history if step["change"] == "revision"]
    revision_step["original"]["retained"].pop()
    mutate_run(state, run["run_id"], lambda doc: doc.update(owner_history=history))
    with pytest.raises(ValueError, match="admitted retained leaf selection"):
        handoff.inspect_handoff(state, run["run_id"], exported["handoff_id"])


@pytest.mark.parametrize("digest", [None, "A" * 64, "g" * 64, "0" * 63, "0" * 65])
def test_frozen_operator_evidence_rejects_invalid_digest(tmp_path, digest):
    (tmp_path / "operator-evidence.json").write_bytes(b"[]")
    with pytest.raises(ValueError, match="^Frozen operator evidence is missing or invalid$"):
        _evidence.expand(tmp_path, {"initial_context": {"evidence_blob_sha256": digest}})


@pytest.mark.parametrize("blob", [None, b"\xff", b"[", b"{}"], ids=["missing", "invalid-utf8", "invalid-json", "non-list"])
def test_frozen_operator_evidence_rejects_missing_or_invalid_blob(tmp_path, blob):
    digest = hashlib.sha256(blob or b"").hexdigest()
    if blob is not None:
        (tmp_path / "operator-evidence.json").write_bytes(blob)
    with pytest.raises(ValueError, match="^Frozen operator evidence is missing or invalid$"):
        _evidence.expand(tmp_path, {"initial_context": {"evidence_blob_sha256": digest}})


def test_frozen_operator_evidence_rejects_nonfinite_numbers(tmp_path):
    blob = b"[NaN]"
    (tmp_path / "operator-evidence.json").write_bytes(blob)
    with pytest.raises(ValueError, match="Non-finite JSON number in Frozen operator evidence: NaN"):
        _evidence.expand(tmp_path, {"initial_context": {"evidence_blob_sha256": hashlib.sha256(blob).hexdigest()}})


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP admission requires Linux")
@pytest.mark.parametrize("source", ["review-packet", "evidence-file"])
def test_large_operator_evidence_admission_and_sealed_parts(tmp_path, monkeypatch, source, source_task_mcp):
    pytest.importorskip("mcp")
    from fixtures.review_support import make_packet_source, packet_commit, packet_git

    from ergora.autopilot.attempts import _receipts
    from ergora.review import packets

    repo, _, options = make_packet_source(tmp_path)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    _install_inprocess_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    config = {"project": "demo", "workflow": workflow, "goal": "Inspect frozen material",
              "auto_accept": True, "routing": _training_run_config()["routing"]}
    payload = ("測定値" * 36_500 + "\r\n").encode()
    if source == "review-packet":
        (repo / "observations.txt").write_bytes(payload)
        packet_git(repo, "add", "observations.txt")
        options["head"] = packet_commit(repo, "Record observations")
        directory = tmp_path / "packet"
        packets.prepare(repo, destination=directory, **options)
        expected = packets.read(directory)["packet"]["source"]["diff"].encode()
        opts = engine.StartOptions(auto_advance=False, review_packet=directory)
    else:
        file = tmp_path / "observations.txt"
        file.write_bytes(payload)
        expected = payload
        opts = engine.StartOptions(auto_advance=False, evidence_files=(file,))
    assert len(expected) > engine.MAX_TOTAL_CONTEXT_BYTES
    with pytest.raises(ValueError, match="byte limit"):
        engine.start_run(state, raw_config={**config, "mode": "text-only"}, options=opts)
    mixed = {**config, "workflow": "engineering-review", "mode": "task-mcp",
             "routing": {"review_tier": "full", "node_overrides": {"root/architecture": {"mode": "text-only"}}}}
    with pytest.raises(ValueError, match="byte limit"):
        engine.start_run(state, raw_config=mixed, options=opts)
    run = engine.start_run(state, raw_config={**config, "mode": "task-mcp"}, options=opts)
    directory, reopened = _store.load_run_state(State(state.root), run["run_id"])
    assert reopened["initial_context"] == run["initial_context"]
    assert len(canonical_json_bytes(persistence.document(directory))) < len(expected)
    if source == "evidence-file":
        opts.evidence_files[0].unlink()

    done = _advance_reading_task_mcp(state, run["run_id"], tmp_path, monkeypatch)
    assert done["status"] == "completed", done["stop_reason"]
    leaf, = done["leaves"]
    verified = _receipts.verify_leaf(state, done, leaf)
    prepared = verified.supplied_input
    request = prepared["request"]
    index = [item for item in request["operator_evidence"] if source == "evidence-file" or "-diff" in item["name"]]
    assert all(0 < item["size"] <= engine.MAX_CONTEXT_FILE_BYTES for item in index)
    material = [workflow_definitions.read_attachment(Path(prepared["inventory_root"]), request["attachment_inventory"]["files"][item["uri"]])
                for item in index]
    assert b"".join(material) == expected and payload[:512] not in verified.task
    exported = handoff.export_execution_handoff(state, done["run_id"], kind="development-work")
    assert handoff.inspect_handoff(state, done["run_id"], exported["handoff_id"]) == exported
    blob = directory / "operator-evidence.json"
    blob.chmod(0o600)
    blob.write_bytes(b"[]")
    with pytest.raises(ValueError, match="differs from the admitted snapshot"):
        engine.inspect_run(state, run["run_id"])


@pytest.fixture(scope="module")
def ledger_source(tmp_path_factory):
    from fixtures.review_support import make_packet_source

    # Only source Git objects, requirements and input evidence are staged. Each
    # case edits a private copy and admits both candidates through packets.prepare.
    return make_packet_source(tmp_path_factory.mktemp("ledger-source"))


@pytest.fixture
def review_ledger_candidates(tmp_path, monkeypatch, ledger_source):
    from fixtures.review_support import packet_commit, packet_git

    from ergora.review import packets

    source, _, template = ledger_source
    repo = shutil.copytree(source, tmp_path / "source")
    options = copy.deepcopy(template)

    def local(path):
        return shutil.copyfile(path, tmp_path / path.name)

    options["requirements"] = local(template["requirements"])
    options["evidence"] = [local(path) for path in template["evidence"]]
    state = State(tmp_path / "state")
    projects.create(state, "demo-proj", repo)
    config = _training_run_config(workflow="engineering-review", auto_accept=True)
    config["budget"].update(wall_seconds=360, leaf_timeout_seconds=60)
    config["inputs"] = {}
    row = {"file": "src/train.py", "axis": "correctness", "line": 1, "severity": "P1",
           "trigger": "Empty batch underflows", "summary": "Reject empty batch", "fix": "Check length"}

    disputed = {**row, "trigger": "Entry receives negative size", "summary": "Reject negative size", "fix": "Check sign"}

    default_reviewer = object()

    def start(index, prior, state_name, *, dispute=False, advance=True, followup_findings=(), reviewer=default_reviewer, owner=False):
        directory = tmp_path / f"packet-{index}"
        if index > 1:
            (repo / "src/train.py").write_text(f"VALUE = {index + 1}\n")
            packet_git(repo, "add", ".")
            options["head"] = packet_commit(repo, f"Change candidate {index}")
        packets.prepare(repo, destination=directory, **options)

        def default_review(prompt):
            is_owner = 'Target Leaf: root/correctness ' in prompt
            response = dict(findings=[], evidence=[], limitations=[])
            if prior is not None:
                brief, _ = json.JSONDecoder().raw_decode(prompt.split('"re_review":', 1)[1].lstrip())
                assert 'src/train.py' in brief['remediation_paths']
                if is_owner:
                    finding, *others = brief['prior_findings']
                    if dispute:
                        cleared, = others
                        assert cleared['state'] == 'dismissed' and 'trigger' not in cleared and 'fix' not in cleared
                        assert cleared['adjudication']['evidence_ref'] == 'caller.py:1'
                        assert brief['original_evidence'][finding['run_id']] == ['src/train.py:1']
                    else:
                        assert not others
                    assert finding['trigger'] == 'Empty batch underflows'
                    response['findings'] = list(followup_findings)
                    response['dispositions'] = [dict(finding_id=finding['finding_id'], state=state_name, evidence_refs=['src/train.py:1'])]
                else:
                    assert brief['prior_findings'] == [] and not brief['original_evidence']
                    assert 'Empty batch underflows' not in prompt
            elif is_owner:
                response['findings'] = [row, disputed] if dispute else [row]
                response['evidence'] = ['src/train.py:1']
            decision = 'request-changes' if is_owner and state_name != 'verified' else 'approve'
            return dict(decision=decision, summary="Reviewed candidate", artifacts=dict(response=json.dumps(response)))

        if reviewer is not None:
            review = default_review if reviewer is default_reviewer else reviewer
            _install_inprocess_backends(tmp_path, monkeypatch, review=review)
        return engine.start_run(state, raw_config=config,
            options=engine.StartOptions(review_packet=directory, review_tier="full" if not prior else None, prior_review=prior, auto_advance=advance, owner_receipts=owner))

    return state, config, options, start


def _json_values(item):
    if isinstance(item, dict):
        return 1 + len(item) + sum(map(_json_values, item.values()))
    if isinstance(item, list):
        return 1 + sum(map(_json_values, item))
    return 1


def _check_review_storage(state, run, case):
    run_id = run["run_id"]
    directory, loaded = _store.load_run_state(state, run_id)
    with State(state.root, read_only=True).connect() as db:
        raw, = db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
    doc = json.loads(raw)
    values = _json_values(doc)
    logging.getLogger(__name__).info("%s %s values=%d bytes=%d", case, doc["status"], values, len(raw.encode()))
    assert values < 10_000 and len(raw.encode()) < 256 * 1024
    stored = doc["acceptance_report"]["review_ledger"]
    history = run["acceptance_report"]["review_ledger"]
    rounds = history["rounds"]
    assert doc["initial_context"]["prior_review"] == stored["rounds"][:-1]
    assert loaded["status"] == run["status"] and loaded["initial_context"]["prior_review"] == rounds[:-1]
    assert loaded["acceptance_report"] == run["acceptance_report"]
    files = set()

    def check_entries(refs, entries, prefix, tag):
        for ref, snapshot in zip(refs, entries, strict=True):
            digest = canonical_sha256(snapshot)
            assert ref == {"schema_version": 1, "storage": tag, "blob_sha256": digest,
                           "blob_relpath": f"review-rounds/{prefix}-{digest}.json"}
            path = directory / ref["blob_relpath"]
            assert path.read_bytes() == canonical_json_bytes(snapshot)
            files.add(path)

    for ref, snapshot in zip(stored["rounds"], rounds, strict=True):
        header = json.loads((directory / ref["blob_relpath"]).read_bytes())
        check_entries([ref], [header], "round", "review_round_blob")
        assert {**header, "reviews": snapshot["reviews"]} == snapshot
        check_entries(header["reviews"], snapshot["reviews"], "review", "review_entry_blob")
    carried = history.get("adjudications", [])
    assert stored.get("adjudications", []) == doc["initial_context"].get("prior_adjudications", [])
    check_entries(stored.get("adjudications", []), carried, "adj", "review_adjudication_blob")
    assert set((directory / "review-rounds").iterdir()) == files
    assert engine.verified_review_history(state, loaded) == (rounds, carried)
    if "owner_clock" in run and run["status"] == "completed":
        assert _owner_receipts.confirm_acceptance(directory, loaded) == canonical_sha256(doc["owner_history"])


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
@pytest.mark.parametrize("case", ["mixed", "bytes", "tree"])
def test_engineering_review_ledger_persists_contract_gap(review_ledger_candidates, case):
    state, config, _, start = review_ledger_candidates
    config["budget"].update(max_prompt_bytes=262_144, max_rounds=1)

    def reviewer(prompt):
        axis = prompt.split('Target Leaf: root/')[1].split()[0]
        owner = axis == 'correctness'
        row = dict(axis=axis, file='src/train.py', line=1, summary='Size', fix='Guard')
        response = dict(findings=[], evidence=[], limitations=[])
        decision = 'approve'
        if case == 'tree' and owner:
            brief = json.JSONDecoder().raw_decode(prompt.split('"re_review":', 1)[1].lstrip())[0] if '"re_review":' in prompt else None
            prior = brief['prior_findings'] if brief else []
            full = len(prior) == 440
            response['findings'] = [dict(row, line=i+1, severity='P2', evidence_refs=['x'] * (128 if full else 1))
                                    for i in range(256 if full else 220)]
            if full:
                response['dispositions'] = [dict(finding_id=item['finding_id'], state='verified', evidence_refs=['x'] * 128)
                                            for item in prior]
        elif case == 'mixed' or (owner and case == 'bytes'):
            decision = 'request-changes'
            response.update(findings=[dict(row, severity='P1', trigger='Empty')], evidence=['x' * (2097152 if owner else 750000)])
        text = 'LGTM' if owner and case == 'mixed' else json.dumps(response)
        return dict(decision=decision, summary='Reviewed', artifacts=dict(response=text))

    prior = None
    if case == "tree":
        for index in (1, 2):
            first = start(index, prior, "open", reviewer=reviewer)
            assert first["status"] == "completed", first.get("stop_reason")
            prior = first["run_id"]
    run = start(3 if prior else 1, prior, "open", reviewer=reviewer)
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    report = engine.inspect_run(State(state.root), run["run_id"])["acceptance_report"]
    assert report == run["acceptance_report"] and "review_ledger" not in report
    rows = report["leaf_results"]
    assert len(rows) == 4 and all("review_observation" not in row and row["status"] == "completed" for row in rows)
    assert [row["node"] for row in rows if row.get("review_contract_gap")] == ["root/correctness"]
    issue, = [row["review_contract_diagnostic"] for row in rows if row.get("review_contract_gap")]
    assert issue["kind"] == ("json_decode_error" if case == "mixed" else "ledger_entry_invalid")
    assert [row.get("review_contract_diagnostic") for row in report["review_verdicts"] if row.get("review_contract_gap")] == [issue]
    assert issue["kind"] in run["pending_decision"]["summary"] and "retry" in run["pending_decision"]["options"]
    if case == "tree":
        result = state.root / "runs" / run["node_states"]["root/correctness"]["last_run_id"] / "result.json"
        raw = json.loads(json.loads(result.read_bytes())["artifacts"]["response"])
        assert _json_values(raw) == 96_017
    assert not report["all_reviews_approved"] and "approve" not in run["pending_decision"]["options"]
    assert engine.decide_run(state, run["run_id"], "abort")["status"] == "aborted"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_engineering_review_ledger_compacts_adjudications_for_remaining_owner(review_ledger_candidates):
    state, config, _, start = review_ledger_candidates
    config["budget"].update(max_prompt_bytes=196_608, max_rounds=1)
    reason = "🧪" * 2048

    def reviewer(prompt):
        response = dict(findings=[], evidence=[], limitations=[])
        decision = 'approve'
        if 'Target Leaf: root/correctness ' in prompt:
            if '"re_review":' in prompt:
                brief, _ = json.JSONDecoder().raw_decode(prompt.split('"re_review":', 1)[1].lstrip())
                assert len(json.dumps(brief, ensure_ascii=False).encode()) < 98304
                cleared = [r['adjudication'] for r in brief['prior_findings'] if r['state'] == 'dismissed']
                assert len(cleared) == 64
                assert all(d['reason_sha256'] == hashlib.sha256(reason.encode()).hexdigest() and
                           len(d['reason'].encode()) <= 240 and d['decision_id'] for d in cleared)
                fid, = brief['required_dispositions']
                response['dispositions'] = [dict(finding_id=fid, state='verified', evidence_refs=['src/train.py:1'])]
            else:
                decision = 'request-changes'
                response['findings'] = [dict(axis='correctness', file='src/train.py', line=i, summary='Size',
                                             fix='Guard', trigger='Empty', severity='P1') for i in range(1, 66)]
        return dict(decision=decision, summary='Reviewed', artifacts=dict(response=json.dumps(response)))

    first = start(1, None, "open", reviewer=reviewer)
    ids = list(first["acceptance_report"]["review_ledger"]["states"])
    items = [dict(finding_id=fid, disposition="dismissed", reason=reason, evidence_ref="x") for fid in ids[:-1]]
    engine.decide_run(state, first["run_id"], "approve", engine.DecisionOptions(finding_adjudications=items))
    second = start(2, first["run_id"], "verified", reviewer=reviewer)
    assert second["status"] == "completed", second.get("stop_reason")
    history = second["acceptance_report"]["review_ledger"]
    assert history["states"][ids[-1]] == "verified"
    assert [item["reason"] for item in history["adjudications"]] == [reason] * 64


def test_publication_tree_limits_leave_no_handoff_or_evidence_files(tmp_path, monkeypatch):
    state, repo = _training_project(tmp_path)
    _install_inprocess_backends(tmp_path, monkeypatch)
    rid = _run_accepted_proposal(state, auto_accept=True)["run_id"]
    directory = _store.run_dir(state, rid) / "handoffs"
    output = tmp_path / "exports"
    with monkeypatch.context() as patch:
        patch.setattr(handoff._acceptance, "incumbent_fields", lambda run: {"trajectory": [0] * 100_000})
        with pytest.raises(ValueError, match="Autopilot handoff exceeds 64 levels / 100000 values"):
            handoff.export_execution_handoff(state, rid, kind="training-experiment", output_dir=output)
    assert not list(directory.glob("*")) and not list(output.glob("*"))
    packet = handoff.export_execution_handoff(state, rid, kind="training-experiment")
    before = {file: file.read_bytes() for file in directory.iterdir()}
    # Isolate the final tree guard from the smaller per-field byte budgets.
    monkeypatch.setattr(_handoff_files, "MAX_METRICS_BYTES", 131_072)
    monkeypatch.setattr(profiles, "MAX_EXTRA_BYTES", 131_072)
    submission = handoff.EvidenceSubmission([repo / "notes.md"], True, metrics={"samples": [0] * 50_000})
    with pytest.raises(ValueError, match="Autopilot evidence packet exceeds 64 levels / 100000 values"):
        handoff.attach_execution_evidence(state, rid, packet["handoff_id"], submission)
    assert {file: file.read_bytes() for file in directory.iterdir()} == before and not list(output.glob("*"))


def _large_followup_reply(prompt, case, calls):
    axis = prompt.split('Target Leaf: root/')[1].split()[0]
    with open(calls, 'a') as stream:
        print(axis, file=stream)
    response = dict(findings=[], evidence=[], limitations=[])
    decision = 'approve'
    if '"re_review":' in prompt:
        brief, _ = json.JSONDecoder().raw_decode(prompt.split('"re_review":', 1)[1].lstrip())
        assert len(brief['required_dispositions']) == 200

        citations = 128 if case == 'max-refs' else 1
        response['dispositions'] = [dict(finding_id=fid, state='verified', evidence_refs=['x'] * citations)
                                    for fid in brief['required_dispositions']]
        if case == 'dissent' and axis == 'correctness':
            decision = 'request-changes'
            response['dispositions'][0]['state'] = 'open'
    else:
        decision = 'request-changes'
        response['findings'] = [dict(axis=axis, file='src/train.py', line=i, summary='Check size', fix='Check sign',
                                     severity='P1', trigger='Negative size', evidence_refs=['a'] * 25)
                                for i in range(1, 201)]
    return dict(decision=decision, summary='Reviewed', artifacts=dict(response=json.dumps(response)))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
@pytest.mark.parametrize("case", ["approve", "abort", "human", "measured-adoption", "dissent", "owner-1", "owner-4", "max-refs", "owner-boundary-1"])
def test_engineering_review_ledger_large_followup(review_ledger_candidates, case, tmp_path, capsys, monkeypatch):
    state, config, _, start = review_ledger_candidates
    config["budget"].update(max_prompt_bytes=196_608, max_rounds=1)
    calls = tmp_path / "reviewers"

    if case == "owner-boundary-1":
        reply = None
        _install_stub_backends(tmp_path, monkeypatch)
        write_stub_cli(tmp_path / "stub-bin", "claude", f"""import json, sys
prompt = sys.stdin.read()
axis = prompt.split("Target Leaf: root/")[1].split()[0]
with open({str(calls)!r}, "a") as stream:
    print(axis, file=stream)
response = dict(findings=[], evidence=[], limitations=[])
if '"re_review":' in prompt:
    decision = "approve"
    brief, _ = json.JSONDecoder().raw_decode(prompt.split('"re_review":', 1)[1].lstrip())
    required = brief["required_dispositions"]
    assert len(required) == 200
    response["dispositions"] = [
        dict(finding_id=fid, state="verified", evidence_refs=["x"] * (118 if i < 125 else 117))
        for i, fid in enumerate(required)
    ]
else:
    decision = "request-changes"
    response["findings"] = [
        dict(axis=axis, file="src/train.py", line=i, summary="Check size", fix="Check sign",
             severity="P1", trigger="Negative size", evidence_refs=["a"] * 25)
        for i in range(1, 201)
    ]
result = dict(decision=decision, summary="Reviewed", artifacts=dict(response=json.dumps(response)))
print(json.dumps(dict(type="result", structured_output=result, is_error=False)))
""")
    else:
        reply = partial(_large_followup_reply, case=case, calls=calls)

    first = start(1, None, "open", reviewer=reply)
    history = first["acceptance_report"]["review_ledger"]
    assert len(history["states"]) == 800 and set(history["states"].values()) == {"open"}
    config["auto_accept"] = case in ("dissent", "measured-adoption")
    if case == "human":
        config["default_gate"] = "human"
    if case == "measured-adoption":
        config["inputs"]["extra"] = {"review_stage": case}
    owner = case.startswith("owner-")
    if owner:
        config["budget"].update(max_concurrency=int(case[-1]), leaf_timeout_seconds=360)
    run = start(2, first["run_id"], "verified", reviewer=reply, owner=owner)
    run_id = run["run_id"]
    assert ("owner_clock" in run) == owner
    if case == "human":
        for _ in range(4):
            assert run["status"] == "awaiting_decision" and run["pending_decision"]["phase"] == "before"
            run = engine.decide_run(state, run_id, "approve")
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert len(run["decision_history"]) == (4 if case == "human" else 0)
    assert run["resource_meter"]["completed_leaves"] == 4
    axes = calls.read_text().splitlines()
    assert len(set(axes[:4])) == 4 and sorted(axes[4:]) == sorted(axes[:4])
    settled = run["acceptance_report"]["review_ledger"]
    assert settled["rounds"][:-1] == history["rounds"]
    assert settled["states"].keys() == history["states"].keys()
    assert list(settled["states"].values()).count("verified") == (799 if case == "dissent" else 800)
    if case == "dissent":
        assert run["loop_stop_reason"] == "max_rounds" and "open" in settled["states"].values()
    if case == "measured-adoption":
        assert run["acceptance_report"]["measured_adoption_eligible"] is False
        assert "approve" not in run["pending_decision"]["options"]
    if case in ("max-refs", "owner-boundary-1"):
        current = settled["rounds"][-1]
        logging.getLogger(__name__).info("%s round values=%d", case, _json_values(current))
        # A whole round may cross the JSON tree limit. Each archived review must reopen independently.
        if case == "max-refs":
            with pytest.raises(ValueError, match="review round"):
                assets.check_document_tree(current, "review round")
        else:
            assets.check_document_tree(current, "review round")
        for review in current["reviews"]:
            assets.check_document_tree(review, "review entry")
    _check_review_storage(state, run, case)
    action = "abort" if case in ("abort", "measured-adoption") else "approve"
    options = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]) if owner else None
    terminal = engine.decide_run(state, run_id, action, options)
    assert terminal["status"] == ("aborted" if action == "abort" else "completed")
    _check_review_storage(state, terminal, case)
    if case == "owner-boundary-1":
        packet = handoff.export_execution_handoff(state, run_id, kind="development-work")
        hid = packet["handoff_id"]
        assert all("review_observation" not in row for row in packet["leaf_receipts"])
        assert handoff.inspect_handoff(state, run_id, hid) == packet
        assert [item["handoff_id"] for item in handoff.list_handoffs(state, run_id)] == [hid]
        evidence = handoff.attach_execution_evidence(state, run_id, hid, handoff.EvidenceSubmission([calls], True))
        assert handoff.verify_evidence_packet(Path(evidence["path"]))["verified"]
        raw = Path(packet["path"]).read_bytes()
        assert len(raw) < 128 * 1024
        logging.getLogger(__name__).info("handoff values=%d bytes=%d", _json_values(json.loads(raw)), len(raw))
    capsys.readouterr()
    assert cli.main(["--home", str(state.root), "run", "status", run_id]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == terminal["status"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_engineering_review_ledger_large_followup_adjudications(review_ledger_candidates, tmp_path):
    from fixtures.review_support import install_review_fork

    state, config, _, start = review_ledger_candidates
    config["auto_accept"] = False
    reason = "🧪" * 2048
    prior = None
    for index, axis in enumerate(("correctness", "spec", "logic"), 1):
        if index > 1:
            config["workflow"] = install_review_fork(state, tmp_path / axis, name=f"review-{axis}", rename=axis)

        def reviewer(prompt, index=index, axis=axis):
            response = dict(findings=[], evidence=[], limitations=[])
            decision = 'approve'
            if index < 3 and f'Target Leaf: root/{axis} ' in prompt:
                decision = 'request-changes'
                row: dict[str, str | list[str]] = dict(
                    axis=axis, file='src/train.py', summary='Check size', fix='Check sign',
                    severity='P1', trigger='Negative size',
                )
                if index == 2:
                    row.update(basis='regression', justification='Changed expression', evidence_refs=['src/train.py:1'],
                               contract_violation='Size must be positive', material_consequence='Invalid allocation')
                response['findings'] = [dict(row, line=i) for i in range(1, 65)]
            return dict(decision=decision, summary='Reviewed', artifacts=dict(response=json.dumps(response)))

        run = start(index, prior, "open", reviewer=reviewer)
        assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
        prior = run["run_id"]
        history = run["acceptance_report"]["review_ledger"]
        if index < 3:
            items = [{"finding_id": fid, "disposition": "dismissed", "reason": reason, "evidence_ref": "x"}
                     for fid, status in history["states"].items() if status == "open"]
            assert len(items) == 64
            if index == 2:
                ids = [item["finding_id"] for item in items]
                selected = [{"finding_ids": ids, "disposition": "dismissed", "reason": reason, "evidence_ref": "x"}]
                options = engine.DecisionOptions(finding_adjudications=selected, expected_decision_id=run["pending_decision"]["decision_id"])
            else:
                options = engine.DecisionOptions(finding_adjudications=items)
            accepted = engine.decide_run(state, prior, "approve", options)
            assert accepted["status"] == "completed"
            assert len(accepted["decision_history"][-1]["finding_adjudications"]) == 64
    assert prior is not None
    assert len(history["adjudications"]) == 128
    assert sum(len(item["reason"].encode()) for item in history["adjudications"]) == 1_048_576
    assert len(history["states"]) == 128 and set(history["states"].values()) == {"dismissed"}
    assert len(list((_store.run_dir(state, prior) / "review-rounds").glob("adj-*.json"))) == 128
    _check_review_storage(state, run, "adjudications")
    accepted = engine.decide_run(state, prior, "approve")
    assert accepted["status"] == "completed"
    _check_review_storage(state, accepted, "adjudications")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
@pytest.mark.parametrize("evidence_bytes", [270_000, 240_000, 0], ids=["large", "control", "many-citations"])
def test_engineering_review_ledger_large_cleared_history(review_ledger_candidates, evidence_bytes):
    state, config, _, start = review_ledger_candidates
    config["budget"]["max_prompt_bytes"] = 196_608

    def reviewer(prompt):
        axis = prompt.split('Target Leaf: root/')[1].split()[0]
        response = dict(findings=[], evidence=[], limitations=[])
        decision = 'approve'
        if '"re_review":' in prompt:
            brief, _ = json.JSONDecoder().raw_decode(prompt.split('"re_review":', 1)[1].lstrip())
            assert not brief['required_dispositions']
        else:
            row = dict(axis=axis, file='src/train.py', line=1, summary='Check size', fix='Check sign')
            if evidence_bytes:
                decision = 'request-changes'
                response.update(findings=[dict(row, severity='P1', trigger='Negative size')], evidence=['x' * evidence_bytes])
            else:
                response['findings'] = [dict(row, severity='P2', line=i, evidence_refs=['a'] * 128) for i in range(1, 85)]
        return dict(decision=decision, summary='Reviewed', artifacts=dict(response=json.dumps(response)))

    first = start(1, None, "open", reviewer=reviewer)
    history = first["acceptance_report"]["review_ledger"]
    assert len(history["states"]) == (4 if evidence_bytes else 336)
    if evidence_bytes:
        items = [{"finding_id": key, "disposition": "dismissed", "reason": "Guarded", "evidence_ref": "caller.py:1"}
                 for key in history["states"]]
        engine.decide_run(state, first["run_id"], "approve", engine.DecisionOptions(finding_adjudications=items))
    second = start(2, first["run_id"], "verified", reviewer=reviewer)
    assert second["status"] == "completed", second.get("stop_reason")
    settled = second["acceptance_report"]["review_ledger"]
    assert settled["rounds"][:-1] == history["rounds"]
    assert settled["states"] == dict.fromkeys(history["states"], "dismissed" if evidence_bytes else "open")
    _check_review_storage(state, second, str(evidence_bytes))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_non_owner_review_rejects_shadow_dependencies(review_ledger_candidates):
    state, _, _, start = review_ledger_candidates
    run_id = start(1, None, "open")["run_id"]
    accepted = engine.decide_run(state, run_id, "approve")
    assert "owner_clock" not in accepted and accepted["leaves"][0]["depends_on"] == []
    assert engine.verified_review_history(state, accepted)[0]
    mutate_run(state, run_id, lambda doc: doc["leaves"][0].update(leaf_depends_on=[]))
    _, changed = _store.load_run_state(state, run_id)
    with pytest.raises(ValueError, match="dependencies differ from its frozen graph"):
        engine.verified_review_history(state, changed)
    with pytest.raises(ValueError, match="dependencies differ from its frozen graph"):
        observer_input.read(state, accepted["project"], run_id, accepted["admission"]["coverage"]["root_digest"])


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_engineering_review_ledger_reopens_native_dissent_across_candidates(tmp_path, review_ledger_candidates):
    from fixtures.review_support import install_review_fork

    state, config, options, start = review_ledger_candidates
    first = start(1, None, "open")
    assert first["status"] == "awaiting_acceptance", first.get("stop_reason")
    original = first["acceptance_report"]["review_ledger"]
    key, = original["states"]
    assert original["states"][key] == "open"
    # Even a unanimous report must settle every unverified historical blocker.
    unanimous = {"all_reviews_approved": True, "review_ledger": original}
    assert not _settlement._can_auto_accept(first, first["leaves"], unanimous, None)
    config["workflow"] = install_review_fork(state, tmp_path / "renamed", name="renamed-review", rename="spec")
    with pytest.raises(ValueError, match="orphan.*root/correctness"):
        start(2, first["run_id"], "verified")
    config["workflow"] = install_review_fork(state, tmp_path / "fork")
    requirements = options["requirements"].read_bytes()
    options["requirements"].write_text("Change the acceptance criteria")
    with pytest.raises(ValueError, match="unchanged baseline and requirements"):
        start(3, first["run_id"], "verified")
    options["requirements"].write_bytes(requirements)
    second = start(4, first["run_id"], "disputed")
    assert second["status"] == "awaiting_acceptance"
    assert second["acceptance_report"]["review_ledger"]["states"] == {key: "disputed"}
    summary = autopilot_cli.format_run_human(second, state=state)
    source = first["node_states"]["root/correctness"]["last_run_id"]
    assert f"finding_id={key} disputed" in summary and f"src/train.py:1 Reject empty batch ({source})" in summary
    third = start(5, second["run_id"], "verified")
    assert third["status"] == "completed", third.get("stop_reason")
    history = third["acceptance_report"]["review_ledger"]
    assert history["states"] == {key: "verified"} and len(history["rounds"]) == 3
    assert history["rounds"][0] == original["rounds"][0]
    assert engine.inspect_run(state, first["run_id"])["acceptance_report"]["review_ledger"] == original


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_engineering_review_ledger_adjudication_across_candidates(review_ledger_candidates, tmp_path, capsys):
    state, _, _, start = review_ledger_candidates
    first = start(1, None, "open", dispute=True)
    assert first["status"] == "awaiting_acceptance", first.get("stop_reason")
    run_id = first["run_id"]
    decision = first["pending_decision"]["decision_id"]
    original = copy.deepcopy(first["acceptance_report"]["review_ledger"])
    rows = [row for review in original["rounds"][0]["reviews"] for row in review["findings"]]
    real, disputed = [row["finding_id"] for row in rows]
    assert set(original["states"]) == {real, disputed}
    summary = autopilot_cli.format_run_human(first, state=state)
    assert real in summary and disputed in summary
    item = {"finding_id": disputed, "disposition": "dismissed", "reason": "Caller checks sign", "evidence_ref": "caller.py:1"}
    command = ["--home", str(state.root), "run", "decide", run_id, "approve", "--decision-id", decision]
    capsys.readouterr()
    assert cli.main([*command, "--adjudicate", json.dumps(item)]) == 0
    accepted = json.loads(capsys.readouterr().out)
    assert accepted["status"] == "completed"
    assert accepted["acceptance_report"]["review_ledger"] == original
    assert accepted["acceptance_report"]["all_reviews_approved"] is False
    assert f"finding_id={disputed} dismissed" in autopilot_cli.format_run_human(accepted, state=state)
    snapshot = accepted["admission"]["coverage"]["root_digest"]
    observation = observer_input.read(state, accepted["project"], run_id, snapshot)
    assert observation["run"] == run_id
    assert observer_input.read_incident_projection(state, run_id)["completeness"] == "verified"
    entry = accepted["decision_history"][-1]
    adjudications = [{**item, "actor": "operator"}]
    assert entry["finding_adjudications"] == adjudications
    recorded, = (event for event in persistence.events(_store.run_dir(state, run_id))
                 if event["event"] == "decision_recorded" and event["decision_id"] == decision)
    raw = json.dumps(adjudications, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert recorded["details"]["finding_adjudications_sha256"] == hashlib.sha256(raw).hexdigest()
    path = tmp_path / "decisions.json"
    path.write_text(json.dumps([{**item, "reason": " Caller checks sign "}]))
    assert cli.main([*command, "--adjudicate-file", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["decision_history"] == [entry]
    with pytest.raises(engine.AutopilotConflictError, match="Conflicting request"):
        engine.decide_run(state, run_id, "approve", engine.DecisionOptions(expected_decision_id=decision))
    second = start(2, run_id, "verified", dispute=True)
    assert second["status"] == "completed", second.get("stop_reason")
    carried = [{**item, "actor": "operator", "source_run_id": run_id, "decision_id": decision, "recorded_at": entry["recorded_at"]}]
    history = second["acceptance_report"]["review_ledger"]
    assert history["adjudications"] == second["initial_context"]["prior_adjudications"] == carried
    assert history["states"] == {real: "verified", disputed: "dismissed"}
    assert [d["finding_id"] for r in history["rounds"][-1]["reviews"] for d in r["dispositions"]] == [real]
    assert not second["decision_history"] and second["acceptance_report"]["all_reviews_approved"]
    third = start(3, second["run_id"], "verified", advance=False)
    assert third["initial_context"]["prior_adjudications"] == carried
    assert engine.inspect_run(state, run_id)["acceptance_report"]["review_ledger"] == original
    mutations = [{"reason": "Changed"}, {"finding_id": real}, {"disposition": "accepted-risk"}]
    changes = [[{**entry, "finding_adjudications": [{**adjudications[0], **change}]}] for change in mutations]
    stripped = {key: value for key, value in entry.items() if key != "finding_adjudications"}
    for index, history in enumerate((*changes, [stripped], [{**entry, "finding_adjudications": []}], []), 4):
        mutate_run(state, run_id, lambda doc, rows=history: doc.update(decision_history=rows))
        with pytest.raises(ValueError, match="contradicts the event log"):
            start(index, run_id, "verified", advance=False)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
@pytest.mark.parametrize("number", [True, 1.0, 2])
def test_engineering_review_ledger_rejects_changed_run_round(review_ledger_candidates, number):
    state, _, _, start = review_ledger_candidates
    first = start(1, None, "open", dispute=True)
    run_id = first["run_id"]
    fid = next(iter(first["acceptance_report"]["review_ledger"]["states"]))
    item = {"finding_id": fid, "disposition": "dismissed", "reason": "Checked sign", "evidence_ref": "caller.py:1"}
    accepted = engine.decide_run(state, run_id, "approve", engine.DecisionOptions(finding_adjudications=[item]))
    rounds, carried = engine.verified_review_history(state, accepted)
    assert carried[0]["finding_id"] == fid
    changed = mutate_run(state, run_id, lambda doc: doc.update(round=number))
    error = "Invalid autopilot run round" if type(number) is not int else "final approval round"
    with pytest.raises(ValueError, match=error):
        _completion.carried_adjudications(_store.run_dir(state, run_id), changed, rounds)
    with pytest.raises(ValueError, match=error):
        start(2, run_id, "verified", advance=False)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_engineering_review_ledger_rejects_malformed_plans(review_ledger_candidates, capsys):
    state, _, _, start = review_ledger_candidates
    run_id = start(1, None, "open")["run_id"]
    accepted = engine.decide_run(state, run_id, "approve")
    decision = accepted["decision_history"][-1]["decision_id"]
    for plan in ([None], {"event": "decision_recorded"}, [{}], [{"event": 1}]):
        mutate_run(state, run_id, lambda doc, value=plan: doc["decision_history"][-1].update(planned_events=value))
        capsys.readouterr()
        assert cli.main(["--home", str(state.root), "run", "status", run_id, "--format", "human"]) == 0
        summary = capsys.readouterr().out
        assert "Warning: unverified review ledger" in summary and "finding_id=" not in summary
        assert "Reject empty batch" in summary
        with pytest.raises(ValueError, match="Invalid decision planned_events"):
            engine.decide_run(state, run_id, "approve", engine.DecisionOptions(expected_decision_id=decision))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
@pytest.mark.parametrize("field", ["last_run_id", "output_sha256", "last_input_digest"])
def test_engineering_review_ledger_status_missing_binding(review_ledger_candidates, capsys, field):
    state, _, _, start = review_ledger_candidates
    run_id = start(1, None, "open")["run_id"]
    mutate_run(state, run_id, lambda doc: doc["node_states"]["root/correctness"].pop(field))
    capsys.readouterr()
    assert cli.main(["--home", str(state.root), "run", "status", run_id, "--format", "human"]) == 0
    summary = capsys.readouterr().out
    assert "Warning: unverified review ledger" in summary and "finding_id=" not in summary
    assert "Reject empty batch" in summary


def test_default_task_mcp_keeps_context_inline_on_followup(review_ledger_candidates, source_task_mcp, tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    state, config, options, start = review_ledger_candidates
    del config["mode"]
    config["inputs"]["context_files"] = ["design.md"]
    design = "D" * (60 * 1024)
    (tmp_path / "source/.git/info/exclude").write_text("/design.md\n")
    (tmp_path / "source/design.md").write_text(design)
    options["evidence"][0].write_bytes(b"E" * (220 * 1024))

    def approve(prompt):
        return {"summary": "Reviewed", "decision": "approve", "artifacts": persistence.CLEAN_REVIEW}

    prior = None
    for index in (1, 2):
        run = start(index, prior, "verified", advance=False, reviewer=approve)
        assert run["config"]["mode"] == "task-mcp"
        assert run["initial_context"]["context_files"] == [{"source": "design.md", "text": design}]
        prior = run["run_id"]
        with monkeypatch.context() as patch:
            done = _advance_reading_task_mcp(state, prior, tmp_path, patch)
        assert done["status"] == "completed", done.get("stop_reason")


def test_paged_review_history_retains_every_obligation_and_authenticates_replay(
    review_ledger_candidates, source_task_mcp, tmp_path, monkeypatch,
):
    pytest.importorskip("mcp")
    from ergora.review import ledger

    state, config, _, start = review_ledger_candidates
    config["mode"] = "task-mcp"
    briefs, readback = {}, {}
    prior = None

    def reviewer(prompt):
        axis = prompt.split("Target Leaf: root/")[1].split()[0]
        response = {"findings": [], "evidence": [], "limitations": []}
        if '"re_review":' in prompt:
            brief, _ = json.JSONDecoder().raw_decode(prompt.split('"re_review":', 1)[1].lstrip())
            briefs[axis] = brief
            response["dispositions"] = [
                {"finding_id": key, "state": "verified" if index == 7 else "open", "evidence_refs": ["src/train.py:1"]}
                for key in brief["required_dispositions"]
            ]
        if index < 7 and axis in ("architecture", "correctness"):
            blocking = axis == "correctness"
            response["evidence"] = ["E" * 32768 if blocking else "src/train.py:1"]
            for i in range(16 if blocking else 40):
                item = {"axis": axis, "file": "src/train.py", "line": (index - 1) * 40 + i + 1,
                        "severity": "P2", "summary": "X" * 320}
                if blocking:
                    item.update(severity="P0" if i % 2 else "P1", summary="Division by zero",
                                trigger="Empty batch", fix="Check size")
                    if index > 1:
                        item.update(basis="regression", justification="New caller", evidence_refs=["src/train.py:1"],
                                    contract_violation="Must handle empty input", material_consequence="Crash")
                response["findings"].append(item)
        decision = "request-changes" if axis == "correctness" and index < 7 else "approve"
        return {"summary": "Reviewed", "decision": decision, "artifacts": {"response": json.dumps(response)}}

    for index in range(1, 8):
        readback.clear()
        run = start(index, prior, "open", advance=False, reviewer=reviewer)
        prior = run["run_id"]
        with monkeypatch.context() as patch:
            run = _advance_reading_task_mcp(state, prior, tmp_path, patch, readback=readback)
        assert run["status"] == ("completed" if index == 7 else "awaiting_acceptance"), run.get("stop_reason")
        assert all(node["prompt_bytes"] < profiles.DEFAULT_MAX_PROMPT_BYTES for node in run["node_states"].values())

    cold = State(state.root, existing_only=True)
    history, _ = engine.verified_review_history(cold, run)
    rounds = history[:-1]
    assert len(rounds) == 6 and len(readback) == 2
    for path, node in run["node_states"].items():
        brief = briefs[path.removeprefix("root/")]
        scope = json.loads((state.root / "runs" / f"{node['last_run_id']}.scope.json").read_bytes())
        assigned = ledger.assigned(rounds, path)
        assert brief["history_sha256"] == canonical_sha256(rounds)
        if not assigned:
            assert "history_artifact" not in brief and not scope.get("external_artifacts")
            continue
        ref = brief["history_artifact"]
        assert set(scope["external_artifacts"]) == {ref["uri"]}
        raw = readback[ref["uri"]]
        assert len(raw) == ref["size"] and hashlib.sha256(raw).hexdigest() == ref["sha256"]
        archive = json.loads(raw)
        assert archive["history_sha256"] == brief["history_sha256"] and archive["reviewer_instance"] == path
        assert archive["prior_findings"] == list(assigned.values())
        assert archive["original_evidence"] == {r["run_id"]: r["evidence"] for record in rounds
                                                for r in record["reviews"] if r["reviewer_instance"] == path}
        assert not brief["original_evidence"]
    assert not briefs["architecture"]["prior_findings"] and len(ledger.assigned(rounds, "root/architecture")) == 240
    blockers = ledger.assigned(rounds, "root/correctness")
    current = briefs["correctness"]
    assert len(blockers) == 96 and current["required_dispositions"] == sorted(blockers)
    assert [row["finding_id"] for row in current["prior_findings"]] == list(blockers)
    for row in current["prior_findings"]:
        original = blockers[row["finding_id"]]
        for field in ("severity", "file", "line", "summary", "trigger", "fix", "evidence_refs", "resolution", "state"):
            assert row.get(field) == original.get(field)
    assert not ledger.blocker_owners(history)
    exported = handoff.export_execution_handoff(cold, run["run_id"], kind="development-work")
    uri = current["history_artifact"]["uri"]
    artifact = _store.run_dir(cold, run["run_id"]) / "artifacts" / uri
    assert not artifact.stat().st_mode & 0o222
    artifact.chmod(0o600)
    artifact.write_bytes(readback[uri][:-1] + b" ")
    artifact.chmod(0o400)
    with pytest.raises(ValueError, match="artifact|receipt|block|digest"):
        engine.verified_review_history(cold, run)
    artifact.unlink()
    with pytest.raises((ValueError, OSError)):
        handoff.inspect_handoff(cold, run["run_id"], exported["handoff_id"])


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP requires Linux or WSL2")
def test_review_retry_replays_original_task_mcp_grant_and_reads(
    review_ledger_candidates, source_task_mcp, tmp_path, monkeypatch,
):
    pytest.importorskip("mcp")
    state, config, _, start = review_ledger_candidates
    config["mode"] = "task-mcp"
    path = "root/correctness"

    def review(prompt):
        raw = json.dumps({"findings": [], "evidence": [], "limitations": []})
        if f"Target Leaf: {path} " in prompt and "review_contract_gap" not in prompt:
            raw = "bad JSON"
        return {"decision": "approve", "summary": "Reviewed", "artifacts": {"response": raw}}

    run_id = start(1, None, "open", advance=False, reviewer=review)["run_id"]
    with monkeypatch.context() as initial:
        broken = _advance_reading_task_mcp(state, run_id, tmp_path, initial)
    assert "retry" in broken["pending_decision"]["options"]
    node = broken["node_states"][path]
    assert node["grant_sha256"]
    decision = engine.DecisionOptions(expected_decision_id=broken["pending_decision"]["decision_id"], auto_advance=False)
    engine.decide_run(state, run_id, "retry", decision)
    done = _advance_reading_task_mcp(state, run_id, tmp_path, monkeypatch)
    assert done["status"] == "completed", done.get("stop_reason")
    assert done["node_states"][path]["grant_sha256"] == node["grant_sha256"]
    assert done["node_states"][path]["last_run_id"] != node["last_run_id"]
    observed = observer_input.read_incident_projection(state, run_id)
    assert observed["completeness"] == "verified" and len(observed["attempts"]) == 5
    original = state.root / "runs" / f"{node['last_run_id']}.scope.json"
    original.write_bytes(original.read_bytes() + b" ")
    with pytest.raises(ValueError, match="scope|receipt|digest"):
        observer_input.read_incident_projection(state, run_id)


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP requires Linux or WSL2")
def test_engineering_review_ledger_status_preserves_linked_scope(
    review_ledger_candidates, source_task_mcp, capsys, tmp_path, monkeypatch,
):
    pytest.importorskip("mcp")
    state, config, _, start = review_ledger_candidates
    config["mode"] = "task-mcp"
    opening = start(1, None, "open", advance=False)
    run = _advance_reading_task_mcp(state, opening["run_id"], tmp_path, monkeypatch)
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    run_id = run["run_id"]
    accepted = engine.decide_run(state, run_id, "approve")
    assert engine.verified_review_history(state, accepted)[0]
    attempt = accepted["node_states"]["root/correctness"]["last_run_id"]
    scope = state.root / "runs" / f"{attempt}.scope.json"
    lock = scope.parent / ".publish.lock"
    assert not lock.exists()
    other = scope.with_suffix(".second")
    other.hardlink_to(scope)
    before = set(scope.parent.iterdir())
    capsys.readouterr()
    assert cli.main(["--home", str(state.root), "run", "status", run_id, "--format", "human"]) == 0
    summary = capsys.readouterr().out
    assert "Warning: unverified review ledger" in summary and "finding_id=" not in summary
    assert "Reject empty batch" in summary
    assert not lock.exists() and set(scope.parent.iterdir()) == before
    assert scope.samefile(other) and scope.stat().st_nlink == 2
    with pytest.raises(ValueError, match="hard links|receipt|scope"):
        engine.verified_review_history(state, accepted)
    assert not lock.exists() and scope.samefile(other) and scope.stat().st_nlink == 2


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_engineering_review_ledger_rejects_unreadable_projection_before_commit(review_ledger_candidates):
    state, _, _, start = review_ledger_candidates
    first = start(1, None, "open")
    second = start(2, first["run_id"], "disputed")
    directory, run = _store.load_run_state(state, second["run_id"])
    original = persistence.document(directory)
    events = persistence.events(directory)
    review, = (row for row in run["initial_context"]["prior_review"][0]["reviews"] if row["findings"])
    review["evidence"] = ["a:1"] * 100_001
    assert len(canonical_json_bytes(run)) < engine.MAX_RUN_STATE_BYTES
    with _store.state_lock(directory), pytest.raises(ValueError, match="Autopilot review entry blob exceeds 64 levels / 100000 values"):
        _store.save_run_state(directory, run, changes=[("run_completed", {})])
    assert persistence.document(directory) == original and persistence.events(directory) == events
    assert engine.inspect_run(State(state.root), directory.name)["acceptance_report"] == second["acceptance_report"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_engineering_review_ledger_rejects_first_round_prior_adjudications(review_ledger_candidates):
    from ergora.review import ledger

    state, _, _, start = review_ledger_candidates
    first = start(1, None, "open")
    assert first["status"] == "awaiting_acceptance" and not first["decision_history"]
    fid, = first["acceptance_report"]["review_ledger"]["states"]
    forged = [{"finding_id": fid, "disposition": "dismissed", "actor": "operator",
               "reason": "Already checked", "evidence_ref": "caller.py:1"}]

    def mirror(doc):
        doc["initial_context"]["prior_adjudications"] = forged
        doc["acceptance_report"]["review_ledger"].update(adjudications=forged, states={fid: "dismissed"})

    current, = first["acceptance_report"]["review_ledger"]["rounds"]
    earlier = {**current, "candidate_head": "0" * 40, "source_digest": "0" * 64, "reviews": [
        {**review, "source_digest": "0" * 64} for review in current["reviews"] if not review["findings"]
    ]}
    candidate = {key: value for key, value in current.items() if key != "reviews"}
    with pytest.raises(ValueError, match="Unknown review finding_id"):
        ledger.append([earlier], candidate, current["reviews"], adjudications=forged)

    mirror(first)
    _store.save_run_state(_store.run_dir(state, first["run_id"]), first)
    _, edited = _store.load_run_state(state, first["run_id"])
    assert not ledger.settled(edited["initial_context"], edited["acceptance_report"])
    with pytest.raises(ValueError, match="review history differs from the original admission"):
        start(2, first["run_id"], "verified", advance=False)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
@pytest.mark.parametrize("change", ["swap", True, 1.0])
def test_engineering_review_ledger_rejects_changed_findings(review_ledger_candidates, capsys, change):
    state, _, _, start = review_ledger_candidates
    run = start(1, None, "open", dispute=True)

    def change_finding(doc):
        reviews = doc["acceptance_report"]["review_ledger"]["rounds"][0]["reviews"]
        left, right = [row for review in reviews for row in review["findings"]]
        if change == "swap":
            left["finding_id"], right["finding_id"] = right["finding_id"], left["finding_id"]
        else:
            assert type(left["line"]) is int and left["line"] == 1
            left["line"] = change

    change_finding(run)
    directory = _store.run_dir(state, run["run_id"])
    _store.save_run_state(directory, run)
    capsys.readouterr()
    assert cli.main(["--home", str(state.root), "run", "status", run["run_id"], "--format", "human"]) == 0
    summary = capsys.readouterr().out
    assert "Warning: unverified review ledger" in summary and "finding_id=" not in summary
    assert "Reject empty batch" in summary and "Reject negative size" in summary
    fid = next(iter(run["acceptance_report"]["review_ledger"]["states"]))
    item = {"finding_id": fid, "disposition": "dismissed", "reason": "Checked sign", "evidence_ref": "caller.py:1"}
    with pytest.raises(ValueError, match="Review ledger differs from verified original receipts"):
        engine.decide_run(state, run["run_id"], "approve", engine.DecisionOptions(finding_adjudications=[item]))
    pending = engine.inspect_run(state, run["run_id"])
    assert pending["status"] == "awaiting_acceptance" and not pending["decision_history"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_engineering_review_ledger_plain_approval_retains_blocker(review_ledger_candidates):
    state, _, _, start = review_ledger_candidates
    first = start(1, None, "open")
    accepted = engine.decide_run(state, first["run_id"], "approve")
    assert accepted["status"] == "completed"
    second = start(2, first["run_id"], "disputed")
    assert second["status"] == "awaiting_acceptance"
    assert list(second["acceptance_report"]["review_ledger"]["states"].values()) == ["disputed"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_joint_approval_rejects_superseded_and_cleared_peers_atomically(review_ledger_candidates):
    state, _, _, start = review_ledger_candidates
    first = start(1, None, "open", dispute=True)
    rows = [row for review in first["acceptance_report"]["review_ledger"]["rounds"][0]["reviews"] for row in review["findings"]]
    original, dismissed = [row["finding_id"] for row in rows]
    terms = {"disposition": "dismissed", "reason": "Caller checks sign", "evidence_ref": "caller.py:1"}
    decision = engine.DecisionOptions(finding_adjudications=[{"finding_id": dismissed, **terms}])
    engine.decide_run(state, first["run_id"], "approve", decision)
    successor = {"file": "src/train.py", "line": 2, "severity": "P1", "trigger": "Empty batch underflows",
                 "summary": "Still unchecked", "fix": "Validate size", "basis": "unresolved", "origin_id": original}
    second = start(2, first["run_id"], "open", dispute=True, followup_findings=[successor])
    history = second["acceptance_report"]["review_ledger"]
    active, = [key for key, value in history["states"].items() if value == "open"]
    run_id = second["run_id"]
    for stale, error in ((original, "superseded"), (dismissed, "already cleared")):
        group = {"finding_ids": [active, stale], **terms}
        opts = engine.DecisionOptions(expected_decision_id=second["pending_decision"]["decision_id"], finding_adjudications=[group])
        with pytest.raises(ValueError, match=error):
            engine.decide_run(state, run_id, "approve", opts)
        after = engine.inspect_run(state, run_id)
        assert not after["decision_history"] and after["pending_decision"] == second["pending_decision"]
        assert after["acceptance_report"] == second["acceptance_report"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_finding_adjudication_requires_final_approval(review_ledger_candidates):
    state, config, _, start = review_ledger_candidates
    config["checkpoints"] = {"correctness": {"mode": "human", "when": "before"}}
    run = start(1, None, "open")
    assert run["pending_decision"]["kind"] == "node_checkpoint"
    item = {"finding_id": "a" * 64, "disposition": "accepted-risk", "reason": "Bounded", "evidence_ref": "scope"}
    options = engine.DecisionOptions(finding_adjudications=[item])
    with pytest.raises(ValueError, match="require action='approve'"):
        engine.decide_run(state, run["run_id"], "abort", options)
    with pytest.raises(ValueError, match="Only final approval"):
        engine.decide_run(state, run["run_id"], "approve", options)
    assert not engine.inspect_run(state, run["run_id"])["decision_history"]


def test_interrupted_stop_fences_final_approval(owner_at_final_gate, monkeypatch):
    state, pending = owner_at_final_gate
    directory = _store.run_dir(state, pending["run_id"])

    def interrupt(*args):
        raise OSError("lost stop caller")

    with monkeypatch.context() as crash:
        crash.setattr(engine, "_record_stop_locked", interrupt)
        with pytest.raises(OSError, match="lost stop caller"):
            engine.stop_run(state, directory.name, reason="cancel review")
    reopened = State(state.root)
    with pytest.raises(engine.AutopilotConflictError, match="STOP"):
        _approve_owner(reopened, pending)
    assert engine.advance_run(reopened, directory.name)["status"] == "stopped"
    assert not any(e["event"] == "run_completed" for e in persistence.events(directory))


def test_declared_handoff_stage_precedes_role_and_name_without_changing_receipts():
    from ergora.autopilot.exports import _handoff_payloads

    leaves = [{"path": "root/review-spec", "stage": "execution"}, {"path": "root/plan", "stage": "contract"},
              {"path": "root/review-design", "stage": "planning"}, {"path": "root/assess"}]
    run = {"leaves": leaves, "run_id": "handoff", "project": "demo", "round": 1, "manifest_digest": "m"}
    receipts = [{"node": item["path"], "short_node": item["path"][5:], "role": "reviewer", "agent_run_id": "a",
                 "input_digest": "b", "result_sha256": "c", "verdict": "approve", "summary": "ok"} for item in leaves]
    digest = canonical_sha256(receipts)
    payload = _handoff_payloads._build_development_work_payload(run, {}, receipts, "", digest)
    assert canonical_sha256(receipts) == digest == payload["task_draft_scaffold"]["source_proposal"]["receipts_sha256"]
    assert {key: [row["node"] for row in rows] for key, rows in payload["stage_receipts"].items()} == {
        "other": ["root/review-spec"], "contract": ["root/plan"], "planning": ["root/review-design"], "review": ["root/assess"],
    }


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_non_owner_followup_rejects_forged_adjudication(review_ledger_candidates):
    state, _, _, start = review_ledger_candidates
    first = start(1, None, "open")
    fid, = first["acceptance_report"]["review_ledger"]["states"]
    second = start(2, first["run_id"], "disputed", advance=False)
    assert "owner_clock" not in second and "prior_adjudications" not in second["initial_context"]
    assert "unverified review ledger" not in autopilot_cli.format_run_human(second, state=state)
    run_id = second["run_id"]
    forged = {"finding_id": fid, "disposition": "dismissed", "actor": "operator",
              "reason": "Already checked", "evidence_ref": "caller.py:1",
              "source_run_id": first["run_id"], "decision_id": "a" * 16, "recorded_at": first["updated_at"]}

    def inject(doc):
        doc["initial_context"]["prior_adjudications"] = [forged]

    mismatch = "review history differs from the original admission"
    directory = _store.run_dir(state, run_id)
    before = persistence.events(directory)
    inject(second)
    _store.save_run_state(directory, second)
    with pytest.raises(ValueError, match=mismatch):
        engine.advance_run(state, run_id)
    assert persistence.events(directory) == before

    references = persistence.document(directory)["initial_context"]["prior_review"]

    def strip_history(doc):
        doc["initial_context"].pop("prior_adjudications")
        doc["initial_context"].pop("prior_review")

    mutate_run(state, run_id, strip_history)
    with pytest.raises(ValueError, match=mismatch):
        engine.advance_run(state, run_id)
    mutate_run(state, run_id, lambda doc: doc["initial_context"].update(prior_review=references))
    pending = engine.advance_run(state, run_id)
    assert pending["status"] == "awaiting_acceptance"
    inject(pending)
    _store.save_run_state(directory, pending)
    with pytest.raises(ValueError, match=mismatch):
        engine.decide_run(state, run_id, "approve")
    with pytest.raises(ValueError, match=mismatch):
        start(3, run_id, "verified", advance=False)
    assert not engine.inspect_run(state, run_id)["decision_history"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
def test_non_owner_status_omits_ids_for_unknown_adjudication(review_ledger_candidates):
    state, _, _, start = review_ledger_candidates
    first = start(1, None, "open")
    row = {"file": "src/train.py", "axis": "correctness", "line": 1, "severity": "P2",
           "summary": "Simplify the guard", "fix": "Use an early return"}
    second = start(2, first["run_id"], "disputed", followup_findings=[row])
    assert second["status"] == "awaiting_acceptance" and second["acceptance_report"]["review_ledger"]
    unknown = {"finding_id": "f" * 64, "disposition": "dismissed", "actor": "operator",
               "reason": "Already checked", "evidence_ref": "caller.py:1"}
    second["initial_context"]["prior_adjudications"] = [unknown]
    before_settlement = {**second, "status": "running", "pending_decision": None, "acceptance_report": None}
    for snapshot in (second, before_settlement):
        summary = autopilot_cli.format_run_human(snapshot, state=state)
        assert "Warning: unverified review ledger" in summary and "finding_id=" not in summary
        assert unknown["finding_id"] not in summary and "Simplify the guard" in summary


@pytest.mark.skipif(sys.platform != "linux", reason="Linux review receipt replay")
@pytest.mark.parametrize(("mutation", "error"), [
    ("malformed-plan", "Invalid decision planned_events"),
    ("reversed-order", "Committed decision history contradicts the event log"),
])
def test_decision_replay_preserves_review_journal_after_interruption(review_ledger_candidates, monkeypatch, mutation, error):
    state, config, _, start = review_ledger_candidates
    config["checkpoints"] = {"correctness": {"mode": "human", "when": "before"}}
    pending = start(1, None, "open")
    run_id = pending["run_id"]
    first = pending["pending_decision"]["decision_id"]
    assert pending["pending_decision"]["phase"] == "before"
    options = engine.DecisionOptions(expected_decision_id=first, auto_advance=False)
    directory = _store.run_dir(state, run_id)

    def interrupt_notification(*_args):
        raise OSError("interrupted before notification")

    with monkeypatch.context() as crash:
        crash.setattr(_events, "notify", interrupt_notification)
        with pytest.raises(OSError, match="interrupted before notification"):
            engine.decide_run(state, run_id, "approve", options)
    reopened = State(state.root)
    final = engine.advance_run(reopened, run_id)
    assert final["status"] == "awaiting_acceptance"
    second = final["pending_decision"]["decision_id"]
    accepted = engine.decide_run(reopened, run_id, "approve", engine.DecisionOptions(expected_decision_id=second))
    before = persistence.events(directory)
    replayed = engine.decide_run(reopened, run_id, "approve", options)
    assert replayed == accepted and replayed["status"] == "completed"
    assert persistence.events(directory) == before
    assert [entry["decision_id"] for entry in replayed["decision_history"]] == [first, second]
    assert [e["decision_id"] for e in before if e["event"] == "decision_recorded"] == [first, second]
    rounds, carried = engine.verified_review_history(reopened, replayed)
    assert rounds == replayed["acceptance_report"]["review_ledger"]["rounds"] and not carried
    snapshot = replayed["admission"]["coverage"]["root_digest"]
    assert observer_input.read(reopened, replayed["project"], run_id, snapshot)["run"] == run_id
    if mutation == "reversed-order":
        mutate_run(reopened, run_id, lambda doc: doc["decision_history"].reverse())
    else:
        mutate_run(reopened, run_id, lambda doc: doc["decision_history"][0].update(planned_events=[None]))
    _, changed = _store.load_run_state(reopened, run_id)
    assert persistence.events(directory) == before
    with pytest.raises(ValueError, match=error):
        engine.verified_review_history(reopened, changed)
    with pytest.raises(ValueError, match=error):
        observer_input.read(reopened, replayed["project"], run_id, snapshot)
