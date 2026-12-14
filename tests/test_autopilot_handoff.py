"""Tests for Autopilot proposal-to-execution handoff bundles and evidence return verification."""

from __future__ import annotations

import base64
import copy
import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fixtures.autopilot_support import install_training_dag

import ergora.definitions.workflows as workflow_definitions
from ergora.agents import invocation
from ergora.autopilot import (
    _checkpoints,
    _dispatch,
    _events,
    _evidence,
    _owner_receipts,
    _scheduler,
    _store,
    _types,
    engine,
    handoff,
    profiles,
    specialist_selection,
)
from ergora.configuration import projects
from ergora.definitions import agents as agent_definitions
from ergora.definitions import packages
from ergora.evidence import agent_sources
from ergora.interfaces import cli
from ergora.storage import assets
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import State, file_lock


def _make_project(tmp_path: Path, project_id: str = "demo-proj") -> tuple[State, Path]:
    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Demo project\n", encoding="utf-8")
    (repo / "notes.md").write_text("Baseline step time: 420ms.\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "trainer.py").write_text("def step():\n    return 1\n", encoding="utf-8")
    projects.create(state, project_id, repo)
    install_training_dag(state, tmp_path / "workflows")
    return state, repo


def _write_stub_cli(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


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

    _write_stub_cli(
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
    _write_stub_cli(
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
        "budget": {"wall_seconds": 60, "leaf_timeout_seconds": 15, "max_rounds": 2},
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


def _resign_run_state(state: State, run_id: str, mutator: Any) -> dict[str, Any]:
    state_path = state.root / "autopilot" / "runs" / run_id / "state.json"
    doc = json.loads(state_path.read_text(encoding="utf-8"))
    mutator(doc)
    body = {k: v for k, v in doc.items() if k != "state_sha256"}
    persisted = {**body, "state_sha256": canonical_sha256(body)}
    state_path.write_text(json.dumps(persisted, sort_keys=True) + "\n", encoding="utf-8")
    return persisted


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


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real on-disk leaf receipts")
@pytest.mark.parametrize(("requirement", "approved"), [("advisory", False), ("required", True)])
def test_resume_historical_final_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requirement: str, approved: bool,
) -> None:
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, requirement)
    run = engine.start_run(state, raw_config=_training_run_config(workflow=workflow))
    assert run["status"] == "awaiting_acceptance"
    run_id = run["run_id"]
    historical = _resign_run_state(state, run_id, _omit_review_requirements)
    assert "review_requirement" not in historical["leaves"][0]

    updated = engine.set_checkpoint(state, run_id, "final_accept", mode="auto")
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real on-disk leaf receipts")
@pytest.mark.parametrize("transition", ["checkpoint", "decision", "advance"])
def test_final_acceptance_rejects_conflicting_review_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transition: str,
) -> None:
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "advisory")
    run_id = engine.start_run(state, raw_config=_training_run_config(workflow=workflow))["run_id"]

    def contradict_manifest(doc: dict[str, Any]) -> None:
        doc["leaves"][0]["review_requirement"] = "required"
        if transition == "advance":
            doc.update(status="running", pending_decision=None, acceptance_report=None)
            doc["checkpoints"]["final_accept"]["mode"] = "auto"

    historical = _resign_run_state(state, run_id, contradict_manifest)
    with pytest.raises(ValueError, match="review_requirement.*frozen manifest"):
        if transition == "checkpoint":
            engine.set_checkpoint(state, run_id, "final_accept", mode="auto")
        elif transition == "decision":
            engine.decide_run(state, run_id, "approve")
        else:
            engine.advance_run(state, run_id)
    assert engine.inspect_run(state, run_id)["state_sha256"] == historical["state_sha256"]


@pytest.mark.usefixtures("supported_headless_preflight")
def test_advance_rejects_missing_frozen_reviewer(tmp_path: Path) -> None:
    state, _ = _make_project(tmp_path)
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

    saved = _resign_run_state(state, run["run_id"], omit_reviewer)
    assert saved["leaves"] and all(
        leaf["review_requirement"] == "required" and saved["node_states"][leaf["path"]]["verdict"] == "approve"
        for leaf in saved["leaves"]
    )
    with pytest.raises(ValueError, match="reviewer leaves differ from frozen manifest reviewers"):
        engine.advance_run(state, run["run_id"], leaf_runner=review)
    assert engine.inspect_run(state, run["run_id"])["state_sha256"] == saved["state_sha256"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real on-disk leaf receipts")
def test_final_checkpoint_verifies_frozen_manifest_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "advisory")
    run_id = engine.start_run(state, raw_config=_training_run_config(workflow=workflow))["run_id"]
    run_dir = state.root / "autopilot" / "runs" / run_id
    manifest = run_dir / "manifest" / "manifest.json"
    manifest.write_bytes(manifest.read_bytes() + b"\n")

    with pytest.raises(ValueError, match="frozen manifest digest mismatch"):
        engine.set_checkpoint(state, run_id, "final_accept", mode="auto")


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real on-disk leaf receipts")
def test_handoff_binds_advisory_review_to_frozen_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "advisory")
    run = _run_accepted_proposal(state, workflow=workflow)
    run_id = run["run_id"]
    state_path = state.root / "autopilot" / "runs" / run_id / "state.json"
    original_state = state_path.read_bytes()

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
        state_path.write_bytes(original_state)
        _resign_run_state(state, run_id, mutate)
        with pytest.raises(ValueError, match=message):
            handoff.export_execution_handoff(state, run_id, kind="development-work")


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real on-disk leaf receipts")
@pytest.mark.parametrize(("requirement", "auto_accept"), [("advisory", False), ("required", True)])
def test_handoff_accepts_historical_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requirement: str, auto_accept: bool,
) -> None:
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, requirement)
    run_id = _run_accepted_proposal(state, auto_accept=auto_accept, workflow=workflow)["run_id"]
    historical = _resign_run_state(state, run_id, _omit_review_requirements)
    state_path = state.root / "autopilot" / "runs" / run_id / "state.json"
    historical_bytes = state_path.read_bytes()
    report = historical["acceptance_report"]
    exported = handoff.export_execution_handoff(state, run_id, kind="development-work")
    assert exported["acceptance"]["source"] == ("auto_accept" if auto_accept else "human_final_accept")
    assert exported["acceptance"]["all_reviews_approved"] is auto_accept
    assert exported["acceptance"]["report_sha256"] == canonical_sha256(report)
    assert exported["acceptance"]["review_verdicts"] == [{"node": "review", "verdict": "approve"}]
    assert handoff.inspect_handoff(state, run_id, exported["handoff_id"]) == exported
    assert state_path.read_bytes() == historical_bytes
    if requirement == "advisory":
        def use_historical_auto_accept(doc: dict[str, Any]) -> None:
            doc["decision_history"].clear()
            doc["checkpoints"]["final_accept"]["mode"] = "auto"

        _resign_run_state(state, run_id, use_historical_auto_accept)
        with pytest.raises(ValueError, match="requires independent reviewer approval"):
            handoff.export_execution_handoff(state, run_id, kind="development-work")


def _build_nested_dict(levels: int) -> dict[str, Any]:
    node: Any = 1
    for idx in range(levels - 1):
        node = {f"k{idx}": node}
    assert isinstance(node, dict)
    return node


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real on-disk leaf receipts")
def test_zero_review_specialist_requires_human_acceptance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    workflow_definitions.install_preset(state, "training-optimization")
    # Pure read-only 0-reviewer workflow auto-completes when auto_accept=True, but execution handoff still fails closed.
    auto_run = engine.start_run(
        state, raw_config=_training_run_config(auto_accept=True, workflow="ergora-specialist-design"),
    )
    assert auto_run["status"] == "completed"
    assert auto_run["acceptance_report"]["review_verdicts"] == []
    assert auto_run["acceptance_report"]["all_reviews_approved"] is False
    with pytest.raises(ValueError, match="final acceptance|independent reviewer approval"):
        handoff.export_execution_handoff(state, auto_run["run_id"], kind="development-work")

    # Default auto_accept=False pauses for human acceptance and unlocks execution handoff after explicit approval.
    run = engine.start_run(
        state, raw_config=_training_run_config(auto_accept=False, workflow="ergora-specialist-design"),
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real on-disk leaf receipts")
def test_historical_zero_review_acceptance_keeps_original_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    workflow_definitions.install_preset(state, "training-optimization")
    run = _run_accepted_proposal(state, workflow="ergora-specialist-design")
    run_id = run["run_id"]
    state_path = state.root / "autopilot" / "runs" / run_id / "state.json"
    old_human = _resign_run_state(
        state, run_id, lambda doc: doc["acceptance_report"].update(all_reviews_approved=True),
    )
    old_human_bytes = state_path.read_bytes()
    exported = handoff.export_execution_handoff(state, run_id, kind="training-experiment")
    assert exported["run_state_sha256"] == old_human["state_sha256"]
    assert exported["acceptance"]["report_sha256"] == canonical_sha256(old_human["acceptance_report"])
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

    handoff_path = Path(exported["path"])
    original_handoff = json.loads(handoff_path.read_bytes())
    for historical_projection in (old_handoff_review, incorrect_verdicts):
        _resign_handoff(handoff_path, original_handoff, historical_projection)
        old_handoff_bytes = handoff_path.read_bytes()
        assert [item["handoff_id"] for item in handoff.list_handoffs(state, run_id)] == [exported["handoff_id"]]
        with pytest.raises(ValueError, match="verified acceptance"):
            handoff.inspect_handoff(state, run_id, exported["handoff_id"])
        assert handoff_path.read_bytes() == old_handoff_bytes
    assert state_path.read_bytes() == old_human_bytes

    def old_auto_review(doc: dict[str, Any]) -> None:
        doc["decision_history"] = []
        doc["checkpoints"]["final_accept"] = {"mode": "auto", "when": "after"}

    _resign_run_state(state, run_id, old_auto_review)
    old_auto_bytes = state_path.read_bytes()
    with pytest.raises(ValueError, match="independent reviewer approval"):
        handoff.export_execution_handoff(state, run_id, kind="training-experiment")
    assert state_path.read_bytes() == old_auto_bytes


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real on-disk leaf receipts")
def test_measured_zero_review_cannot_use_cached_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, repo = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    workflow_definitions.install_preset(state, "training-optimization")
    evidence = repo / "measured.txt"
    evidence.write_text("Original operator-attested timing.\n", encoding="utf-8")
    run = engine.start_run(
        state,
        raw_config=_training_run_config(
            workflow="ergora-specialist-design", extra={"review_stage": "measured-adoption"},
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
    monkeypatch.setattr(_store, "evaluate_evidence_trust", lambda _: trusted)
    _resign_run_state(state, run_id, lambda doc: doc["acceptance_report"].update(all_reviews_approved=True))
    with pytest.raises(ValueError, match="without independent reviewer approval"):
        engine.decide_run(state, run_id, "approve", decision)
    assert engine.inspect_run(state, run_id)["status"] == "awaiting_acceptance"


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real on-disk leaf receipts")
def test_export_training_and_development_handoffs_from_accepted_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)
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
    for bad_out in (
        sym_gp,
        sym_gp / "sub" / "nested-out",
        tmp_path / "exports" / ".." / "escaped",
        stored_path.parent,
        stored_path.parent / "sub-dir",
    ):
        with pytest.raises(ValueError):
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
    _resign_run_state(
        state,
        dev_run["run_id"],
        lambda doc: doc["initial_context"]["extra"].update(allowed_paths="src/trainer.py"),
    )
    with pytest.raises(ValueError, match="allowed_paths must be a list"):
        handoff.export_execution_handoff(state, dev_run["run_id"], kind="development-work")


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for acceptance provenance checks")
def test_export_rejects_ineligible_statuses_and_forged_acceptance_provenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)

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
    state_path = state.root / "autopilot" / "runs" / rid / "state.json"
    orig_bytes = state_path.read_bytes()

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
            "lacks verified final acceptance",
            lambda d: d["decision_history"][-1].update(round=True),
        ),
        ("invalid round", lambda d: (d.update(round=True), d["acceptance_report"].update(round=True))),
        ("invalid acceptance_report", lambda d: d["acceptance_report"].update(schema_version=True)),
    ]
    for expected_err, mutator in mutations:
        state_path.write_bytes(orig_bytes)
        _resign_run_state(state, rid, mutator)
        with pytest.raises(ValueError, match=expected_err):
            handoff.export_execution_handoff(state, rid, kind="training-experiment")


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends & symlinks")
def test_export_rejects_manifest_tamper_leaf_substitution_and_verdict_forgery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)

    # Custom in-memory leaf_runner has no on-disk receipt -> fails closed
    custom_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "ergora-specialist-measurement-review",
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
    state_path = state.root / "autopilot" / "runs" / rid / "state.json"
    orig_state = state_path.read_bytes()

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
    with pytest.raises(ValueError):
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

    _resign_run_state(state, rid, _substitute_leaf)
    with pytest.raises(ValueError, match="inspect_run verification"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    # Duplicate or dropped leaves vs compiled manifest fail closed
    state_path.write_bytes(orig_state)
    _resign_run_state(state, rid, lambda d: d["leaves"].append(copy.deepcopy(d["leaves"][0])))
    with pytest.raises(ValueError, match="duplicate leaf paths"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    state_path.write_bytes(orig_state)
    _resign_run_state(state, rid, lambda d: d["leaves"].pop())
    with pytest.raises(ValueError, match="do not match frozen manifest"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    state_path.write_bytes(orig_state)
    _resign_run_state(state, rid, lambda d: d["leaves"].reverse())
    with pytest.raises(ValueError, match="do not match frozen manifest"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")

    # Forged verdict in state.json contradicting on-disk reviewer result.json fails closed
    state_path.write_bytes(orig_state)
    rev_path = "root/measurement/review"
    _resign_run_state(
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
    state_path.write_bytes(orig_state)
    _resign_run_state(state, rid, lambda d: d["initial_context"]["extra"].update(allowed_paths=["../outside"]))
    with pytest.raises(ValueError, match="relative paths"):
        handoff.export_execution_handoff(state, rid, kind="development-work")

    state_path.write_bytes(orig_state)
    _resign_run_state(
        state,
        rid,
        lambda d: d["initial_context"]["context_files"][0].update(source="../outside.md"),
    )
    with pytest.raises(ValueError, match="relative paths"):
        handoff.export_execution_handoff(state, rid, kind="training-experiment")


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends & symlinks")
def test_list_and_inspect_handoff_path_traversal_nested_gates_and_run_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)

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
    _resign_run_state(state, run_id, lambda d: d.update(acceptance_note="mutated after export"))
    with pytest.raises(ValueError, match="does not match live completed run"):
        handoff.inspect_handoff(state, run_id, ho1["handoff_id"])
    with pytest.raises(ValueError, match="does not match live completed run"):
        handoff.list_handoffs(state, run_id)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends")
def test_handoff_cli_uses_recorded_receipts_and_reports_verification_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    state, repo = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    run = _run_accepted_proposal(state)
    run_id = run["run_id"]
    dispatched = prompt_log.read_bytes()
    prefix = ["--home", str(state.root), "workflow", "autopilot", "handoff"]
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends")
def test_attach_execution_evidence_attestation_and_next_round_normalize_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, repo = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)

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


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends & symlinks")
def test_evidence_packet_verification_and_fail_closed_security_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, repo = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)

    run = _run_accepted_proposal(state, auto_accept=True)
    ho = handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")

    ev_dir = tmp_path / "ev-root" / "sub"
    ev_dir.mkdir(parents=True)
    ev_file = ev_dir / "metrics.txt"
    orig_ev = b"step_ms=368.5\n"
    ev_file.write_bytes(orig_ev)

    packet = handoff.attach_execution_evidence(
        state,
        run["run_id"],
        ho["handoff_id"],
        handoff.EvidenceSubmission(evidence_files=[ev_file], metrics={"step_ms": 368.5}, correctness_passed=True),
    )
    packet_path = Path(packet["path"])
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
    for bad_pkt in (
        sym_pkt,
        packet_path.parent / ".." / packet_path.parent.name / packet_path.name,
        packet_path.parent,
    ):
        with pytest.raises(ValueError):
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

    # Fail-closed attach_execution_evidence guards: NaN/Inf, depth>56, secrets, symlinks (incl. grandparent), .., dir, >4MiB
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
    oversized.write_bytes(b"x" * (handoff.MAX_EVIDENCE_FILE_BYTES + 1))

    for bad_files in (
        [],
        [repo_ev, repo_ev],
        [sym_direct],
        [sym_gp / "sub" / "metrics.txt"],
        [ev_dir / ".." / "sub" / "metrics.txt"],
        [ev_dir],
        [oversized],
    ):
        with pytest.raises(ValueError):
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

    monkeypatch.setattr(handoff, "read_regular_with_stat", read_then_replace)
    if reader == "verified-evidence":
        verified = handoff._verify_referenced_evidence_file({
            "path": str(path), "bytes": 2, "sha256": hashlib.sha256(b"{}").hexdigest(),
        })
        assert not verified["verified"] and "identity changed after read" in verified["error"]
        return
    with pytest.raises(ValueError, match="identity changed after read"):
        if reader == "evidence-file":
            handoff._hash_evidence_files([path], tmp_path)
        elif reader == "handoff":
            handoff._read_handoff_record(path, "run", "handoff")
        else:
            handoff._load_evidence_packet_json(path)


def test_historical_specialist_handoff_uses_exact_coverage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    preset = "training-optimization"
    catalog = workflow_definitions.presets_by_id()
    current = catalog[preset]["root"]
    original = {
        "kind": "workflow",
        "id": "ergora-training-specialist-proposal",
        "version": "1.0.0",
        "digest": "6abb6be7771e81554cf41953d1bec561896c99f1e57957fbe850dbf35c1903c8",
    }
    state = State(tmp_path / "home")
    assert workflow_definitions.install_preset(state, preset)["root"] == current
    with pytest.raises(ValueError, match="pins workflow"):
        engine._resolve_workflow(state, preset, original["version"], catalog)
    definition = workflow_definitions.get(state, current["id"], current["version"])["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    preview = workflow_definitions.preview(state.root, current["id"], current["version"], grant)
    agents = {item["path"]: item for item in preview["instances"] if item["kind"] == "agent"}
    skipped = {"root/specialists/moe-comm", "root/specialists/pipeline-schedule"}

    def run_for(root: dict, alias: str | None = preset) -> dict[str, Any]:
        return {
            "run_id": "history-test",
            "workflow": {"id": root["id"], "version": root["version"], "preset": alias},
            "config": {"specialist_groups": ["kernels-compile", "parallel-memory"]},
            "admission": {"coverage": {
                "kind": "specialist-fanout",
                "root_digest": root["digest"],
                "skipped_leaf_paths": sorted(skipped),
            }},
        }

    assert handoff._declared_skipped_leaf_paths(run_for(current), agents, current) == skipped
    assert handoff._declared_skipped_leaf_paths(run_for(original), agents, original) == skipped
    assert handoff._declared_skipped_leaf_paths(run_for(original, None), agents, original) == skipped

    wrong_digest = {**original, "digest": "a" * 64}
    with pytest.raises(ValueError, match="differs from the frozen workflow root"):
        handoff._declared_skipped_leaf_paths(run_for(wrong_digest), agents, wrong_digest)
    with pytest.raises(ValueError, match="differs from the frozen workflow root"):
        handoff._declared_skipped_leaf_paths(run_for(original, "training-flow-map"), agents, original)
    wrong_skip = run_for(original)
    wrong_skip["admission"]["coverage"]["skipped_leaf_paths"] = ["root/measurement/review"]
    with pytest.raises(ValueError, match="invalid skipped specialist leaf"):
        handoff._declared_skipped_leaf_paths(wrong_skip, agents, original)

    archived = run_for(original)
    projection = archived["admission"]["coverage"]
    del projection["skipped_leaf_paths"]
    assert handoff._declared_skipped_leaf_paths(archived, agents, original) == skipped
    optional = sorted(path for path in agents if path.startswith("root/specialists/"))
    for declared, error in (
        ("invalid", "malformed skipped_leaf_paths"),
        ([{}], "invalid skipped specialist leaf"),
        ([optional[0]] * 2, "duplicate skipped specialist leaf"),
        (optional, "fewer active specialists than authoritative minimum"),
        ([], "contradicts config.specialist_groups"),
    ):
        projection["skipped_leaf_paths"] = declared
        with pytest.raises(ValueError, match=error):
            handoff._declared_skipped_leaf_paths(archived, agents, original)

    changed_catalog = workflow_definitions._preset_catalog()
    changed_catalog[preset]["coverage"]["min_specialists"] = 2
    monkeypatch.setattr(workflow_definitions, "_preset_catalog", lambda: changed_catalog)
    assert handoff._declared_skipped_leaf_paths(run_for(current), agents, current) == skipped
    assert handoff._declared_skipped_leaf_paths(run_for(original), agents, original) == skipped
    assert handoff._declared_skipped_leaf_paths(run_for(original, None), agents, original) == skipped

    single_group_skipped = {*skipped, "root/specialists/parallel-memory"}

    def one_group_run(root: dict) -> dict[str, Any]:
        run = run_for(root)
        run["config"]["specialist_groups"] = ["kernels-compile"]
        run["admission"]["coverage"]["skipped_leaf_paths"] = sorted(single_group_skipped)
        return run

    assert handoff._declared_skipped_leaf_paths(one_group_run(original), agents, original) == single_group_skipped
    with pytest.raises(ValueError, match="below authoritative minimum 2"):
        handoff._declared_skipped_leaf_paths(one_group_run(current), agents, current)


@pytest.mark.skipif(os.name == "nt", reason="Trust and subset handoffs use POSIX executable stub backends")
def test_evidence_trust_tiers_legacy_packet_and_specialist_subset_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, repo = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)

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
    # Tampering review_stage on a recorded packet fails closed
    tampered_path = tmp_path / "tampered-stage.json"
    tampered_doc = copy.deepcopy(orig_doc)
    tampered_doc["next_round_inputs"]["extra"]["review_stage"] = "exploratory"
    tampered_body = {k: v for k, v in tampered_doc.items() if k != "packet_sha256"}
    tampered_doc["packet_sha256"] = canonical_sha256(tampered_body)
    tampered_path.write_text(json.dumps(tampered_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="review_stage|mismatch"):
        handoff.verify_evidence_packet(tampered_path)

    # Re-sign a genuine legacy-format packet omitting review_stage to verify backward compatibility
    legacy_pkt_path = tmp_path / "legacy-evidence.json"
    legacy_doc = copy.deepcopy(orig_doc)
    legacy_doc["next_round_inputs"]["extra"].pop("review_stage", None)
    legacy_body = {k: v for k, v in legacy_doc.items() if k != "packet_sha256"}
    legacy_doc["packet_sha256"] = canonical_sha256(legacy_body)
    legacy_pkt_path.write_text(json.dumps(legacy_doc), encoding="utf-8")
    assert handoff.verify_evidence_packet(legacy_pkt_path)["verified"] is True

    # 2) Tier 1: review_stage == "measured-adoption" with zero frozen evidence fails closed BEFORE creating any run dir
    runs_before = set((state.root / "autopilot" / "runs").iterdir())
    with pytest.raises(ValueError, match="measured-adoption requires frozen execution evidence"):
        engine.start_run(
            state,
            raw_config={
                **_training_run_config(auto_accept=True),
                "inputs": {"context_files": [], "extra": {"review_stage": "measured-adoption"}},
            },
        )
    assert set((state.root / "autopilot" / "runs").iterdir()) == runs_before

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
            "workflow": "ergora-specialist-measurement-review",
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

    _resign_run_state(state, tier2["run_id"], _forge_completed)
    with pytest.raises(ValueError, match="measured-adoption|trusted"):
        handoff.export_execution_handoff(state, tier2["run_id"], kind="training-experiment")

    # A configured subset freezes exactly the selected leaves and receives matching receipts.
    subset_run = engine.start_run(
        state,
        raw_config={**_training_run_config(auto_accept=True, workflow="training-optimization"),
                    "specialist_groups": ["kernels-compile"]},
    )
    assert subset_run["status"] == "completed"
    assert subset_run["admission"]["coverage"]["active_specialist_leaves"] == 1
    subset_rid = subset_run["run_id"]
    state_path = state.root / "autopilot" / "runs" / subset_rid / "state.json"
    orig_bytes = state_path.read_bytes()
    _resign_run_state(
        state,
        subset_rid,
        lambda d: d["admission"].setdefault("coverage", {}).update(
            skipped_leaf_paths=["root/nonexistent/leaf"],
        ),
    )
    with pytest.raises(ValueError, match="invalid skipped specialist leaf"):
        handoff.export_execution_handoff(state, subset_rid, kind="training-experiment")
    state_path.write_bytes(orig_bytes)
    valid_ho = handoff.export_execution_handoff(state, subset_rid, kind="training-experiment")
    active_stages = [leaf["short_path"] for leaf in subset_run["leaves"]]
    assert set(active_stages) == {
        "probe/inventory", "specialists/kernels-compile", "design/synthesize", "measurement/review",
    }
    assert valid_ho["payload"]["predecessor_stages"] == {
        "expected": active_stages, "present": active_stages, "missing": [],
    }
    receipt_refs = valid_ho["payload"]["predecessor_receipts"]
    assert set(receipt_refs) == set(active_stages)
    assert {name: receipt["result_sha256"] for name, receipt in receipt_refs.items()} == {
        receipt["short_node"]: receipt["result_sha256"] for receipt in valid_ho["leaf_receipts"]
    }
    inspected = handoff.inspect_handoff(state, subset_rid, valid_ho["handoff_id"])
    assert inspected["handoff_sha256"] == valid_ho["handoff_sha256"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for handoff security probes")
def test_handoff_rejects_unverified_receipts_and_requires_a_reviewer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)

    # Probe 4A: Tier-2 --evidence-file + review_stage="measured-adoption" with forged acceptance_report
    raw_ev = tmp_path / "probe4a-ev.txt"
    raw_ev.write_text("median_step_ms=338.5\n", encoding="utf-8")
    tier2 = engine.start_run(
        state,
        raw_config={
            **_training_run_config(auto_accept=True, extra={"review_stage": "measured-adoption"}),
            "workflow": "ergora-specialist-measurement-review",
        },
        options=engine.StartOptions(evidence_files=(raw_ev,)),
    )
    assert tier2["status"] == "awaiting_acceptance"
    tier2_rid = tier2["run_id"]
    tier2_state_path = state.root / "autopilot" / "runs" / tier2_rid / "state.json"
    tier2_orig = tier2_state_path.read_bytes()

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

    _resign_run_state(state, tier2_rid, _forge_trusted_acceptance)
    with pytest.raises(ValueError, match="not eligible for measured-adoption"):
        handoff.export_execution_handoff(state, tier2_rid, kind="training-experiment")

    # Also reject tampering initial_context.extra.review_stage while frozen config retains measured-adoption
    tier2_state_path.write_bytes(tier2_orig)

    def _strip_ctx_stage(doc: dict[str, Any]) -> None:
        _forge_trusted_acceptance(doc)
        doc["initial_context"]["extra"].pop("review_stage", None)

    _resign_run_state(state, tier2_rid, _strip_ctx_stage)
    with pytest.raises(ValueError, match="disagree on the measured-adoption review stage|contradicts frozen config"):
        handoff.export_execution_handoff(state, tier2_rid, kind="training-experiment")

    # Even if a future trusted readback returned eligible=True, conflicting acceptance_report trust fields fail closed
    tier2_state_path.write_bytes(tier2_orig)
    _resign_run_state(state, tier2_rid, _forge_trusted_acceptance)
    monkeypatch.setattr(
        _store,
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stubs produce original Agent receipts")
def test_handoff_rejects_ineligible_specialist_selections(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)

    # Probe 4B: Real 7-leaf training-optimization run cannot skip reviewer or drop below min_specialists
    full_spec = _run_accepted_proposal(state, auto_accept=True, workflow="training-optimization")
    full_rid = full_spec["run_id"]
    full_state_path = state.root / "autopilot" / "runs" / full_rid / "state.json"
    full_orig = full_state_path.read_bytes()

    def _strip_leaf(doc: dict[str, Any], target_path: str) -> None:
        doc["leaves"] = [leaf for leaf in doc["leaves"] if leaf["path"] != target_path]
        report = doc["acceptance_report"]
        report["leaf_results"] = [row for row in report["leaf_results"] if row["node"] != target_path]
        report["review_verdicts"] = [
            row for row in report["review_verdicts"] if f"root/{row['node']}" != target_path
        ]
        report["all_reviews_approved"] = True

    def _skip_reviewer_on_full(doc: dict[str, Any]) -> None:
        _strip_leaf(doc, "root/measurement/review")
        doc["admission"]["coverage"]["skipped_leaf_paths"] = ["root/measurement/review"]

    _resign_run_state(state, full_rid, _skip_reviewer_on_full)
    with pytest.raises(ValueError, match="skipped specialist leaf"):
        handoff.export_execution_handoff(state, full_rid, kind="training-experiment")

    # Skip all 4 optional specialist groups (leaving 0 < min_specialists=1) on both full and subset configs
    all_specialists = [
        "root/specialists/kernels-compile",
        "root/specialists/moe-comm",
        "root/specialists/parallel-memory",
        "root/specialists/pipeline-schedule",
    ]
    full_state_path.write_bytes(full_orig)

    def _skip_all_specialists_empty_cfg(doc: dict[str, Any]) -> None:
        for path in all_specialists:
            _strip_leaf(doc, path)
        doc["config"]["specialist_groups"] = []
        doc["admission"]["coverage"]["selected_groups"] = []
        doc["admission"]["coverage"]["skipped_groups"] = [
            "kernels-compile",
            "moe-comm",
            "parallel-memory",
            "pipeline-schedule",
        ]
        doc["admission"]["coverage"]["skipped_leaf_paths"] = list(all_specialists)

    _resign_run_state(state, full_rid, _skip_all_specialists_empty_cfg)
    with pytest.raises(ValueError, match="specialist_groups|minimum"):
        handoff.export_execution_handoff(state, full_rid, kind="training-experiment")

    # Derived subset attempting to reintroduce skips into its frozen leaf set.
    subset_spec = engine.start_run(
        state,
        raw_config={
            **_training_run_config(auto_accept=True, workflow="training-optimization"),
            "specialist_groups": ["kernels-compile"],
        },
    )
    assert subset_spec["status"] == "completed"
    sub_rid = subset_spec["run_id"]
    sub_state_path = state.root / "autopilot" / "runs" / sub_rid / "state.json"
    sub_orig = sub_state_path.read_bytes()

    def _skip_reviewer_on_subset(doc: dict[str, Any]) -> None:
        _strip_leaf(doc, "root/measurement/review")
        doc["admission"]["coverage"]["skipped_leaf_paths"] = [
            *doc["admission"]["coverage"]["skipped_leaf_paths"],
            "root/measurement/review",
        ]

    _resign_run_state(state, sub_rid, _skip_reviewer_on_subset)
    with pytest.raises(ValueError, match="invalid skipped specialist leaf"):
        handoff.export_execution_handoff(state, sub_rid, kind="training-experiment")

    sub_state_path.write_bytes(sub_orig)

    def _skip_all_specialists_on_subset(doc: dict[str, Any]) -> None:
        _strip_leaf(doc, "root/specialists/kernels-compile")
        doc["admission"]["coverage"]["skipped_leaf_paths"] = list(all_specialists)

    _resign_run_state(state, sub_rid, _skip_all_specialists_on_subset)
    with pytest.raises(ValueError, match="invalid skipped specialist leaf"):
        handoff.export_execution_handoff(state, sub_rid, kind="training-experiment")

    # Probe 4C: 5-leaf custom run forging specialist-fanout + skipping root/measurement/review
    general = _run_accepted_proposal(state, auto_accept=True, workflow="test-training-dag")
    gen_rid = general["run_id"]
    gen_state_path = state.root / "autopilot" / "runs" / gen_rid / "state.json"
    gen_orig = gen_state_path.read_bytes()

    def _forge_fanout_skip_reviewer(doc: dict[str, Any]) -> None:
        _strip_leaf(doc, "root/measurement/review")
        doc["admission"]["coverage"]["kind"] = "specialist-fanout"
        doc["admission"]["coverage"]["skipped_leaf_paths"] = ["root/measurement/review"]

    _resign_run_state(state, gen_rid, _forge_fanout_skip_reviewer)
    with pytest.raises(ValueError, match="skipped specialist leaf"):
        handoff.export_execution_handoff(state, gen_rid, kind="training-experiment")

    # Probe 4C hardened: also forge config.specialist_groups and workflow.preset on the 5-leaf custom run
    gen_state_path.write_bytes(gen_orig)

    def _forge_fanout_with_config(doc: dict[str, Any]) -> None:
        _forge_fanout_skip_reviewer(doc)
        doc["config"]["specialist_groups"] = ["kernels-compile"]

    _resign_run_state(state, gen_rid, _forge_fanout_with_config)
    with pytest.raises(ValueError, match="outside an authoritative specialist-fanout preset"):
        handoff.export_execution_handoff(state, gen_rid, kind="training-experiment")

    gen_state_path.write_bytes(gen_orig)

    def _forge_fanout_and_preset_id(doc: dict[str, Any]) -> None:
        _forge_fanout_with_config(doc)
        doc["workflow"]["preset"] = "training-optimization"

    _resign_run_state(state, gen_rid, _forge_fanout_and_preset_id)
    with pytest.raises(ValueError, match="differs from the frozen workflow root"):
        handoff.export_execution_handoff(state, gen_rid, kind="training-experiment")

    # Non-vacuous reviewer gate: manifest with reviewer + zero reviewer receipts MUST fail closed (never all([]) == True)
    with pytest.raises(ValueError, match="zero verified reviewer receipts"):
        handoff._verify_reviewer_verdicts(
            gen_rid,
            {"all_reviews_approved": True, "review_verdicts": []},
            {"root/flow/map": {"role": "mapper"}, "root/measurement/review": {"role": "reviewer"}},
            [{"node": "root/flow/map", "short_node": "flow/map", "role": "mapper", "verdict": None}],
        )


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
        "run_state_sha256": run_doc["state_sha256"],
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for frozen task cross-checks")
def test_handoff_cross_checks_frozen_task_trust_and_skipped_upstream_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)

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
            "workflow": "ergora-specialist-measurement-review",
        },
        options=engine.StartOptions(evidence_files=(ev_file,)),
    )
    assert tier2["status"] == "awaiting_acceptance"
    tier2_rid = tier2["run_id"]
    tier2_state_path = state.root / "autopilot" / "runs" / tier2_rid / "state.json"
    tier2_orig = tier2_state_path.read_bytes()

    def _strip_stage_keep_admission_trust(doc: dict[str, Any]) -> None:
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

    forged_4a5_id = "ho-forged4a5001"
    tampered_keep_adm = _resign_run_state(state, tier2_rid, _strip_stage_keep_admission_trust)
    _write_forged_handoff_for_run(state, tampered_keep_adm, forged_4a5_id)
    with pytest.raises(ValueError, match="disagree on the measured-adoption review stage|admission\\.evidence_trust"):
        handoff.export_execution_handoff(state, tier2_rid, kind="training-experiment")
    with pytest.raises(ValueError, match="disagree on the measured-adoption review stage|admission\\.evidence_trust"):
        handoff.inspect_handoff(state, tier2_rid, forged_4a5_id)
    with pytest.raises(ValueError, match="disagree on the measured-adoption review stage|admission\\.evidence_trust"):
        handoff.list_handoffs(state, tier2_rid)

    # Mutating admission.evidence_trust to a non-measured dict still fails closed on admission.evidence_trust check
    tier2_state_path.write_bytes(tier2_orig)

    def _strip_stage_and_alter_admission_trust(doc: dict[str, Any]) -> None:
        _strip_stage_keep_admission_trust(doc)
        doc["admission"]["evidence_trust"] = {"review_stage": "exploratory"}

    _resign_run_state(state, tier2_rid, _strip_stage_and_alter_admission_trust)
    with pytest.raises(ValueError, match="admission\\.evidence_trust"):
        handoff.export_execution_handoff(state, tier2_rid, kind="training-experiment")

    # Stripping admission.evidence_trust too leaves ONLY on-disk verified runs/<id>.input/task.txt Structured Parameters
    tier2_state_path.write_bytes(tier2_orig)

    def _strip_stage_and_admission_trust(doc: dict[str, Any]) -> None:
        _strip_stage_keep_admission_trust(doc)
        doc["admission"].pop("evidence_trust", None)

    tampered_strip_adm = _resign_run_state(state, tier2_rid, _strip_stage_and_admission_trust)
    _write_forged_handoff_for_run(state, tampered_strip_adm, forged_4a5_id)
    with pytest.raises(ValueError, match="frozen leaf .* declares review_stage='measured-adoption'"):
        handoff.export_execution_handoff(state, tier2_rid, kind="training-experiment")
    with pytest.raises(ValueError, match="frozen leaf .* declares review_stage='measured-adoption'"):
        handoff.inspect_handoff(state, tier2_rid, forged_4a5_id)
    with pytest.raises(ValueError, match="frozen leaf .* declares review_stage='measured-adoption'"):
        handoff.list_handoffs(state, tier2_rid)

    # Probe 4B-4: Completed 7-leaf specialist run retroactively mutated to pretend 3 executed specialists were skipped
    full_spec = _run_accepted_proposal(state, auto_accept=True, workflow="training-optimization")
    assert len(full_spec["leaves"]) == 7
    full_rid = full_spec["run_id"]
    full_state_path = state.root / "autopilot" / "runs" / full_rid / "state.json"
    full_orig = full_state_path.read_bytes()
    dropped = [
        "root/specialists/moe-comm",
        "root/specialists/parallel-memory",
        "root/specialists/pipeline-schedule",
    ]

    def _retroactive_drop_specialists(doc: dict[str, Any], *, scrub_node_states: bool) -> None:
        dropped_set = set(dropped)
        doc["leaves"] = [leaf for leaf in doc["leaves"] if leaf["path"] not in dropped_set]
        rep = doc["acceptance_report"]
        rep["leaf_results"] = [row for row in rep["leaf_results"] if row["node"] not in dropped_set]
        rep["all_reviews_approved"] = True
        doc["config"]["specialist_groups"] = ["kernels-compile"]
        cov = doc["admission"]["coverage"]
        cov["selected_groups"] = ["kernels-compile"]
        cov["skipped_groups"] = ["moe-comm", "parallel-memory", "pipeline-schedule"]
        cov["skipped_leaf_paths"] = list(dropped)
        if scrub_node_states:
            cov["active_specialist_leaves"] = 1
            cov["declared_leaves"] = [leaf["path"] for leaf in doc["leaves"]]
            doc["admission"]["routes"] = [
                route for route in doc["admission"].get("routes", []) if route.get("path") not in dropped_set
            ]
            if isinstance(doc["admission"].get("prompt_budgets"), dict):
                for path in dropped:
                    doc["admission"]["prompt_budgets"].pop(path, None)
            for path in dropped:
                doc["node_states"].pop(path, None)

    _resign_run_state(state, full_rid, lambda d: _retroactive_drop_specialists(d, scrub_node_states=False))
    with pytest.raises(ValueError, match="references upstream evidence from leaf declared skipped"):
        handoff.export_execution_handoff(state, full_rid, kind="training-experiment")

    # Even when state.json is completely scrubbed of the 3 dropped leaves, on-disk task.txt still blocks export/inspect
    full_state_path.write_bytes(full_orig)
    scrubbed = _resign_run_state(state, full_rid, lambda d: _retroactive_drop_specialists(d, scrub_node_states=True))
    forged_4b4_id = "ho-forged4b4001"
    _write_forged_handoff_for_run(state, scrubbed, forged_4b4_id)
    with pytest.raises(ValueError, match="references upstream evidence from leaf declared skipped"):
        handoff.export_execution_handoff(state, full_rid, kind="training-experiment")
    with pytest.raises(ValueError, match="references upstream evidence from leaf declared skipped"):
        handoff.inspect_handoff(state, full_rid, forged_4b4_id)
    with pytest.raises(ValueError, match="references upstream evidence from leaf declared skipped"):
        handoff.list_handoffs(state, full_rid)

    # Legitimate 2-group 5-leaf specialist subset run (skipped leaves never executed and never cited as upstream producers)
    subset_two = engine.start_run(
        state,
        raw_config={
            **_training_run_config(auto_accept=True, workflow="training-optimization"),
            "specialist_groups": ["kernels-compile", "parallel-memory"],
        },
    )
    assert subset_two["status"] == "completed"
    assert len(subset_two["leaves"]) == 5
    subset_ho = handoff.export_execution_handoff(state, subset_two["run_id"], kind="training-experiment")
    assert len(subset_ho["leaf_receipts"]) == 5
    assert handoff.inspect_handoff(state, subset_two["run_id"], subset_ho["handoff_id"])["handoff_sha256"] == (
        subset_ho["handoff_sha256"]
    )
    assert [item["handoff_id"] for item in handoff.list_handoffs(state, subset_two["run_id"])] == [
        subset_ho["handoff_id"]
    ]

    # Prose mentioning a skipped leaf path inside Verified Response must NOT trigger false-positive upstream detection
    prose_task = (
        "Autopilot Run: abcdef123456 (round 1/2)\n"
        "Project: demo-proj\n"
        "Target Leaf: root/measurement/review (role=reviewer)\n\n"
        "Completed Upstream Evidence:\n"
        f"- root/design/synthesize [run=r1 input_sha256={'a' * 64} result_sha256={'b' * 64}]\n"
        "  Verified Summary: Design complete\n"
        "  Verified Response (artifacts.response):\n"
        "Skipped root/specialists/moe-comm and root/specialists/pipeline-schedule per operator scope.\n"
        "  End Verified Response\n"
    )
    assert handoff._extract_upstream_evidence_producers(prose_task) == {"root/design/synthesize"}


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends")
def test_selected_specialists_freeze_and_handoff_without_operator_definitions(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    preset = "training-optimization"
    groups = ["kernels-compile", "parallel-memory"]
    config = {**_training_run_config(workflow=preset), "specialist_groups": groups}
    source_root = workflow_definitions.presets_by_id()[preset]["root"]
    config_file = tmp_path / "specialists.json"

    def start(groups):
        config_file.write_text(json.dumps({**config, "specialist_groups": groups}), encoding="utf-8")
        assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start",
                         str(config_file), "--no-advance"]) == 0
        return json.loads(capsys.readouterr().out)

    run = start(groups)
    permuted = start(list(reversed(groups)))
    assert run["manifest_digest"] == permuted["manifest_digest"]
    assert run["config"]["specialist_groups"] == groups
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    manifest = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)
    root = manifest["manifest"]["root"]
    assert root != source_root and manifest["digest"] == run["manifest_digest"]
    assert workflow_definitions.library(state.root).lookup(root["id"], root["version"]) is None
    agents = [item for item in manifest["composition"]["instances"] if item["kind"] == "agent"]
    assert [item["path"] for item in agents] == [
        "root/probe/inventory", "root/specialists/kernels-compile", "root/specialists/parallel-memory",
        "root/design/synthesize", "root/measurement/review",
    ]
    assert agents[-1]["review_requirement"] == "required"

    def replace_groups(doc):
        doc["config"]["specialist_groups"] = ["kernels-compile", "moe-comm"]

    permuted_dir = state.root / "autopilot" / "runs" / permuted["run_id"]
    permuted_state = (permuted_dir / "state.json").read_bytes()

    def omit_selection_summary(doc):
        doc["config"].pop("specialist_groups")
        doc["admission"]["coverage"].pop("selection_sha256")

    _resign_run_state(state, permuted["run_id"], omit_selection_summary)
    with pytest.raises(ValueError, match="Invalid frozen specialist selection admission"):
        engine.advance_run(state, permuted["run_id"])
    assert not prompt_log.exists()

    (permuted_dir / "state.json").write_bytes(permuted_state)
    _resign_run_state(state, permuted["run_id"], lambda doc: doc["leaves"].pop(1))
    with pytest.raises(ValueError, match="admitted leaves differ from their frozen selection"):
        engine.advance_run(state, permuted["run_id"])

    (permuted_dir / "state.json").write_bytes(permuted_state)
    _resign_run_state(state, permuted["run_id"], lambda doc: doc["leaves"][1].update(depends_on=[]))
    with pytest.raises(ValueError, match="admitted leaf dependencies differ from their frozen selection"):
        engine.advance_run(state, permuted["run_id"])
    assert not prompt_log.exists()

    (permuted_dir / "state.json").write_bytes(permuted_state)
    _resign_run_state(state, permuted["run_id"], replace_groups)
    with pytest.raises(ValueError, match="does not match the original preset coverage or specialist_groups"):
        engine.advance_run(state, permuted["run_id"])
    (permuted_dir / "state.json").write_bytes(permuted_state)
    _resign_run_state(state, permuted["run_id"], lambda doc: doc["admission"]["coverage"].update(
        selection_sha256="1" * 64,
    ))
    with pytest.raises(ValueError, match="provenance differs from the admitted digest"):
        engine.advance_run(state, permuted["run_id"])

    # A self-consistent v1 bundle and matching Run projection cannot replace the authenticated source bytes.
    (permuted_dir / "state.json").write_bytes(permuted_state)
    assets = run_dir / "manifest" / "assets"
    grant = manifest["manifest"]["grant"]
    lock = tmp_path / "forgery.lock.json"
    packages.write_lock(assets, root["id"], root["version"], grant, lock)
    author = State(tmp_path / "forgery-author")
    packages.sync(author.root, lock, source=run_dir / "manifest")
    member = specialist_selection._SELECTION_FILE
    stored = workflow_definitions.library(author.root).read_file(root["id"], root["version"], root["digest"], member)
    proof = json.loads(base64.b64decode(stored["content_base64"]))
    proof["source_root_definition"] = base64.b64encode(b"{}").decode("ascii")
    changed_proof = canonical_json_bytes(proof)
    changes = {"schema_version": 1, "operations": [{
        "op": "write", "path": member, "content_base64": base64.b64encode(changed_proof).decode("ascii"),
    }]}
    definition = workflow_definitions.get(author, root["id"], root["version"])["definition"]
    definition["id"] = "forged-specialist-selection"
    args = author, root["id"], root["version"], root["digest"], definition
    draft = workflow_definitions.revise(*args, resource_changes=changes, preview_resources=True)
    forged = workflow_definitions.revise(
        *args, resource_changes=changes, accepted_candidate=draft["candidate"], publish=True,
    )
    shutil.rmtree(permuted_dir / "manifest")
    forged_manifest = workflow_definitions.prepare_manifest(
        author.root, definition["id"], definition["version"], grant, permuted_dir / "manifest",
    )

    def replace_selection(doc):
        doc["workflow"]["id"] = definition["id"]
        doc["manifest_digest"] = forged_manifest["digest"]
        doc["preview_sha256"] = forged_manifest["manifest"]["preview_sha256"]
        doc["admission"]["coverage"].update(root_digest=forged["digest"],
                                            selection_sha256=hashlib.sha256(changed_proof).hexdigest())

    _resign_run_state(state, permuted["run_id"], replace_selection)
    with pytest.raises(ValueError, match="source definition differs from its exact original bundle"):
        engine.advance_run(state, permuted["run_id"])
    assert not prompt_log.exists()

    awaiting = engine.advance_run(state, run["run_id"])
    assert awaiting["status"] == "awaiting_acceptance"
    with pytest.raises(ValueError, match="requires completed and accepted run"):
        handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")
    approved = engine.decide_run(state, run["run_id"], "approve",
                                 engine.DecisionOptions(expected_decision_id=awaiting["pending_decision"]["decision_id"]))
    assert approved["status"] == "completed"
    _check_selected_handoff_readback(state, approved, agents, prompt_log, monkeypatch)


def _check_selected_handoff_readback(state, run, agents, prompt_log, monkeypatch):
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    approved_state = (run_dir / "state.json").read_bytes()
    invalid_projections = [
        {"kind": "generic-base"},
        {"selected_groups": ["kernels-compile", "kernels-compile"]},
        {"skipped_groups": []},
        {"active_specialist_leaves": 4},
        {"declared_leaves": ["root/fake/leaf"]},
    ]
    for invalid in invalid_projections:
        (run_dir / "state.json").write_bytes(approved_state)
        _resign_run_state(state, run["run_id"], lambda doc, fields=invalid: doc["admission"]["coverage"].update(fields))
        with pytest.raises(ValueError, match="coverage differs from its frozen selection"):
            handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")
    (run_dir / "state.json").write_bytes(approved_state)
    _resign_run_state(state, run["run_id"], lambda doc: doc["admission"].update(coverage=["invalid"]))
    with pytest.raises(ValueError, match="Autopilot admission coverage.*object"):
        handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")
    (run_dir / "state.json").write_bytes(approved_state)

    exported = handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")
    assert exported["execution_authorized"] is False
    assert [item["node"] for item in exported["leaf_receipts"]] == [item["path"] for item in agents]
    assert exported["manifest_digest"] == run["manifest_digest"]
    logged = prompt_log.read_bytes()
    assert len(logged.splitlines()) == len(agents)

    cold_home = prompt_log.parent / "cold-home"
    cold_home.mkdir()
    shutil.copy2(state.root / "ergora.sqlite3", cold_home)
    shutil.copytree(state.root / "runs", cold_home / "runs")
    cold_run = cold_home / "autopilot" / "runs" / run["run_id"]
    shutil.copytree(run_dir, cold_run)
    cold = State(cold_home, read_only=True)
    catalog = workflow_definitions._preset_catalog()
    rules = catalog[run["workflow"]["preset"]]["coverage"]
    rules["optional_domain_groups"] = dict(reversed(rules["optional_domain_groups"].items()))
    with monkeypatch.context() as reordered:
        reordered.setattr(workflow_definitions, "_preset_catalog", lambda: catalog)
        observed = handoff.inspect_handoff(cold, run["run_id"], exported["handoff_id"])
    cold_record = cold_home / Path(exported["path"]).relative_to(state.root)
    assert observed == {**exported, "path": str(cold_record)}
    assert engine.advance_run(state, run["run_id"])["status"] == "completed"
    assert prompt_log.read_bytes() == logged


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends")
def test_ordinary_frozen_workflow_cannot_claim_another_preset(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    preset = "training-optimization"
    workflow_definitions.install_preset(state, preset)
    run = engine.start_run(
        state, raw_config=_training_run_config(workflow="ergora-specialist-design"),
        options=engine.StartOptions(auto_advance=False),
    )

    def claim_preset(doc):
        doc["config"]["workflow"] = preset
        doc["workflow"]["preset"] = preset

    _resign_run_state(state, run["run_id"], claim_preset)
    with pytest.raises(ValueError, match="differs from the frozen workflow root"):
        engine.advance_run(state, run["run_id"])
    assert not prompt_log.exists()


def _specialist_handoff_config() -> dict[str, Any]:
    return {
        **_training_run_config(auto_accept=True, workflow="training-optimization"),
        "specialist_groups": ["kernels-compile", "parallel-memory"],
    }


def _start_owner_run(
    state: State, tmp_path: Path, capsys: pytest.CaptureFixture[str], *, auto_advance: bool,
) -> dict[str, Any]:
    config = _specialist_handoff_config()
    config["auto_accept"] = False
    config["budget"]["max_concurrency"] = 2
    config["checkpoints"] = {"specialists/kernels-compile": {"mode": "human", "when": "after"}}
    source = tmp_path / "specialist.json"
    source.write_text(json.dumps(config), encoding="utf-8")
    arguments = ["--home", str(state.root), "workflow", "autopilot", "start", str(source), "--owner-receipts"]
    if not auto_advance:
        arguments.append("--no-advance")
    assert cli.main(arguments) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for Autopilot start")
def test_specialist_cli_keeps_ordinary_run_when_owner_receipts_are_not_requested(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    monkeypatch.setattr(_owner_receipts, "clock_domain", lambda: pytest.fail("Ordinary start probed owner clock"))
    source = tmp_path / "specialist.json"
    source.write_text(json.dumps(_specialist_handoff_config()), encoding="utf-8")
    assert cli.main([
        "--home", str(state.root), "workflow", "autopilot", "start", str(source), "--no-advance",
    ]) == 0
    run = json.loads(capsys.readouterr().out)
    run_dir, persisted = _store.load_run_state(state, run["run_id"])
    assert persisted["kind"] == "autopilot-run"
    assert "owner_clock" not in persisted
    assert not (run_dir / "owner-receipts").exists()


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


@pytest.mark.parametrize("invalid", ["groups", "mode", "auto", "version", "clock"])
def test_owner_start_rejects_unsupported_selection_before_run_allocation(tmp_path, monkeypatch, capsys, invalid):
    state, _ = _make_project(tmp_path)
    config = _specialist_handoff_config()
    config["auto_accept"] = False
    if invalid == "groups":
        config["workflow"] = "test-training-dag"
    elif invalid == "mode":
        config["mode"] = "readonly-tools"
    elif invalid == "auto":
        config["auto_accept"] = True
    elif invalid == "version":
        config["workflow_version"] = "0.0.1"
    else:
        def unavailable():
            raise ValueError("Autopilot owner receipts require a verifiable Linux boot and monotonic clock domain")

        monkeypatch.setattr(_owner_receipts, "clock_domain", unavailable)
    source = tmp_path / "specialist.json"
    source.write_text(json.dumps(config), encoding="utf-8")
    assert cli.main([
        "--home", str(state.root), "workflow", "autopilot", "start", str(source), "--owner-receipts",
    ]) == 2
    message = {"groups": "specialist_groups", "version": "pins workflow", "mode": "mode"}.get(invalid, "owner receipts")
    assert message in capsys.readouterr().err.lower()
    assert not (state.root / "autopilot" / "runs").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_owner_run_reconciles_original_result_and_stops_after_clock_domain_changes(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    admitted = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = admitted["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    ctx = _types.ExecContext(state, run_dir)
    ticket, = _book_owner_tickets(ctx, run_id)
    outcome, _ = _dispatch.execute_dispatch_unlocked(ctx, ticket)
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
    (run_dir / "owner-receipts" / ".pending-directory").mkdir()
    assert engine.stop_run(state, run_id)["status"] == "stopped"


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
@pytest.mark.parametrize("keep_marker", [True, False])
def test_owner_run_ticket_refuses_native_launch_when_owner_receipts_disappear(tmp_path, monkeypatch, capsys, keep_marker):
    state, _ = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    admitted = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = admitted["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    control = run_dir / "owner-receipts"
    marker = run_dir / "manifest" / "autopilot-owner.json"
    original_invoke = _dispatch._invoke_agent_backend
    attempted = []

    def invoke_after_receipt_loss(ctx, ticket, stop_fn):
        _, _, step = _owner_receipts.current(control)
        assert step["change"] == "reservation"
        assert ticket.owner_manifest_digest == admitted["manifest_digest"]
        attempted.append(ticket.agent_run_id)
        # Expose the loss to the launch guard while the scheduler waits to read its checkpoint.
        with _store.state_lock(run_dir):
            control.rename(tmp_path / "unavailable-owner")
            if not keep_marker:
                marker.rename(tmp_path / "unavailable-marker.json")
            try:
                result = original_invoke(ctx, ticket, stop_fn)
                assert result.status == "failed"
                assert result.error is not None and "requires its original owner receipts" in result.error
                assert not prompt_log.exists()
                return result
            finally:
                (tmp_path / "unavailable-owner").rename(control)
                if not keep_marker:
                    (tmp_path / "unavailable-marker.json").rename(marker)

    monkeypatch.setattr(_dispatch, "_invoke_agent_backend", invoke_after_receipt_loss)
    failed = engine.advance_run(state, run_id)
    assert failed["status"] == "failed"
    assert attempted == [failed["node_states"]["root/probe/inventory"]["last_run_id"]]
    assert not prompt_log.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
@pytest.mark.parametrize(("keep_owner_clock", "keep_marker"), [(True, True), (False, True), (False, False)])
def test_owner_run_loss_cannot_downgrade_to_legacy_handoff(tmp_path, monkeypatch, capsys, keep_owner_clock, keep_marker):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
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
    (run_dir / "owner-receipts").rename(tmp_path / "unavailable-owner")
    with pytest.raises(ValueError, match="requires its original owner receipts"):
        _owner_receipts.confirm_acceptance(run_dir, committed)
    replacement = {key: value for key, value in committed.items() if key != "state_sha256"}
    if not keep_owner_clock:
        replacement.pop("owner_clock")
    if not keep_marker:
        # The original leaf input still proves that this run cannot use the legacy verifier.
        (manifest / "autopilot-owner.json").rename(tmp_path / "unavailable-marker.json")
        ordinary_digest = workflow_definitions.inspect_manifest(manifest)["digest"]
        replacement["manifest_digest"] = ordinary_digest
        replacement["acceptance_report"]["manifest_digest"] = ordinary_digest
    replacement["state_sha256"] = canonical_sha256(replacement)
    (run_dir / "state.json").write_text(json.dumps(replacement), encoding="utf-8")
    error = "requires its original owner receipts" if keep_marker else "Frozen attachment manifest differs from its selected digest"
    with pytest.raises(ValueError, match=error):
        handoff.export_execution_handoff(state, run_id, kind="training-experiment")
    assert not (run_dir / "handoffs").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_owner_run_binds_retained_revision_and_acceptance_after_projection_failure(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    run_input = _dispatch.agent_runs.run_input
    launches = []

    def inspect_first_launch(state, project, input_dir, **kwargs):
        if not launches:
            run_dir = input_dir.parent.parent
            # The coordinator may briefly inspect state while the first leaf is outside its lock.
            with file_lock(run_dir / ".state.lock", timeout=2):
                _, receipts = _owner_receipts.history(run_dir / "owner-receipts")
                original = next(item for item in receipts if item["change"] == "reservation")["original"]["attempts"]
                assert [(item["agent_run_id"], item["input_digest"]) for item in original] == [
                    (kwargs["run_id"], kwargs["input_digest"]),
                ]
        launches.append(kwargs["run_id"])
        return run_input(state, project, input_dir, **kwargs)

    monkeypatch.setattr(_dispatch.agent_runs, "run_input", inspect_first_launch)
    paused = _start_owner_run(state, tmp_path, capsys, auto_advance=True)
    run_id = paused["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    control = run_dir / "owner-receipts"
    stop_before_view = run_dir / "state.json"
    previous_view = stop_before_view.read_bytes()
    assert json.loads(previous_view)["kind"] == "autopilot-owner-run-view"
    previous_prompts = prompt_log.read_bytes()
    prior_memory = paused["node_states"]["root/specialists/parallel-memory"]
    save_view = _store.write_atomic_bytes

    def fail_projection(path, data, **kwargs):
        if path == stop_before_view:
            assert _owner_receipts.current(control)[2]["change"] == "revision"
            raise OSError("owner revision committed before projection")
        return save_view(path, data, **kwargs)

    with monkeypatch.context() as crash:
        crash.setattr(_store, "write_atomic_bytes", fail_projection)
        with pytest.raises(OSError, match="owner revision committed"):
            engine.decide_run(
                state, run_id, "revise", engine.DecisionOptions(
                    note="Recheck compiler evidence", expected_decision_id=paused["pending_decision"]["decision_id"],
                ),
            )

    assert stop_before_view.read_bytes() == previous_view
    assert prompt_log.read_bytes() == previous_prompts
    recovered = engine.inspect_run(state, run_id)
    assert recovered["round"] == 2
    revision = _owner_receipts.current(control)[2]["original"]
    assert revision["checkpoint"]["decision_id"] == paused["pending_decision"]["decision_id"]
    retained = next(item for item in revision["retained"] if item["node"] == "root/specialists/parallel-memory")
    assert retained == {
        "node": "root/specialists/parallel-memory", "round": 1, "agent_run_id": prior_memory["last_run_id"],
        "input_digest": prior_memory["last_input_digest"], "result_sha256": prior_memory["output_sha256"],
    }
    compiler_review = engine.advance_run(state, run_id)
    assert compiler_review["pending_decision"]["short_node"] == "specialists/kernels-compile"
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
    head, receipts = _owner_receipts.history(control)
    assert receipts[-1]["change"] == "acceptance"
    assert receipts[-1]["original"]["checkpoint"]["decision_id"] == final_review["pending_decision"]["decision_id"]
    assert retained in receipts[-1]["original"]["selected"]
    assert all("snapshot" not in step for step in receipts)
    assert len(list(control.glob("projection-*.json"))) == 1

    stop_before_view.unlink()
    assert [item["run_id"] for item in engine.list_runs(state)] == [run_id]
    assert engine.read_run_events(state, run_id)["events"]

    # A stale view and an unavailable progress journal do not change the committed selection.
    stop_before_view.write_bytes(previous_view)
    (run_dir / "events.jsonl").rename(tmp_path / "old-events.jsonl")
    assert cli.main([
        "--home", str(state.root), "workflow", "autopilot", "handoff", "export", run_id, "--kind", "training-experiment",
    ]) == 0
    exported = json.loads(capsys.readouterr().out)
    assert exported["owner_head_sha256"] == head
    assert exported["execution_authorized"] is False
    assert handoff.inspect_handoff(state, run_id, exported["handoff_id"]) == exported
    assert handoff.list_handoffs(state, run_id)[0]["handoff_sha256"] == exported["handoff_sha256"]

    terminal = receipts[-1]
    incomplete = {**terminal, "original": {**terminal["original"], "selected": []}}
    with monkeypatch.context() as reader:
        reader.setattr(_owner_receipts, "history", lambda _control: (head, [*receipts[:-1], incomplete]))
        with pytest.raises(ValueError, match="original manual decision or completed leaves"):
            _owner_receipts.confirm_acceptance(run_dir, accepted)


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
@pytest.mark.parametrize("cut", ["head", "projection", "retirement"])
def test_owner_run_reservation_publication_cut_retains_original_and_stop(tmp_path, monkeypatch, capsys, cut):
    state, _ = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    admitted = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = admitted["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    projection = run_dir / "state.json"
    control = run_dir / "owner-receipts"
    original_view = projection.read_bytes()
    opening_seq, opening_head, _ = _owner_receipts.current(control)
    save_view = _store.write_atomic_bytes
    retire = _owner_receipts._retire_projections
    monkeypatch.setattr(
        _dispatch.agent_runs, "run_input", lambda *args, **kwargs: pytest.fail("Publication cut launched an Agent"),
    )

    def fail_head(selected, sequence, _digest):
        assert selected == control and sequence == opening_seq + 1
        raise OSError("original reservation written before head")

    def fail_projection(path, data, **kwargs):
        if path == projection:
            assert _owner_receipts.current(control)[2]["change"] == "reservation"
            raise OSError("original reservation committed before projection")
        return save_view(path, data, **kwargs)

    def fail_retirement(selected, keep):
        if _owner_receipts._read_head(selected)[0] > opening_seq:
            raise OSError("original reservation committed before projection retirement")
        return retire(selected, keep)

    with monkeypatch.context() as crash:
        if cut == "head":
            crash.setattr(_owner_receipts, "_publish_head", fail_head)
        elif cut == "retirement":
            crash.setattr(_owner_receipts, "_retire_projections", fail_retirement)
        else:
            crash.setattr(_store, "write_atomic_bytes", fail_projection)
        with pytest.raises(OSError, match="original reservation"):
            engine.advance_run(state, run_id)

    assert not prompt_log.exists()
    assert projection.read_bytes() == original_view
    witness, = control.glob(f"step-{opening_seq + 1:08d}-*.json")
    original_bytes = witness.read_bytes()
    assert witness.stem.rsplit("-", 1)[-1] == hashlib.sha256(original_bytes).hexdigest()
    step = json.loads(original_bytes)
    attempt, = step["original"]["attempts"]
    assert "snapshot" not in step
    stored_projections = list(control.glob("projection-*.json"))
    assert len(stored_projections) == (1 if cut == "projection" else 2)
    assert any(path.stem.endswith(step["projection_sha256"]) for path in stored_projections)
    original_id = attempt["agent_run_id"]
    original_input = attempt["input_digest"]
    original_deadline = attempt["window_deadline"]
    assert original_deadline is not None
    assert workflow_definitions.inspect_input(Path(attempt["input_dir"]))["digest"] == original_input
    if cut == "head":
        assert _owner_receipts.current(control)[1] == opening_head
    else:
        recovered = engine.inspect_run(state, run_id)
        pending, = recovered["in_flight_leaves"]
        assert (pending["agent_run_id"], pending["input_digest"], pending["window_deadline"]) == (
            original_id, original_input, original_deadline,
        )
        after_lookup = engine.advance_run(state, run_id)
        assert after_lookup["status"] == "needs_reconciliation"
        assert after_lookup["in_flight_leaves"] == recovered["in_flight_leaves"]
    stopped = engine.stop_run(state, run_id, reason="Stop the original pending reservation")
    assert stopped["status"] == "stopped"
    assert engine.advance_run(state, run_id)["status"] == "stopped"
    assert witness.read_bytes() == original_bytes
    assert len(list(control.glob("projection-*.json"))) == 1
    assert not prompt_log.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Original reservation recovery uses the Linux boot clock")
def test_recommit_reservation_reads_committed_history_once(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    run_id = _start_owner_run(state, tmp_path, capsys, auto_advance=False)["run_id"]

    def fail_head(*_args):
        raise OSError("reservation recorded before head")

    with monkeypatch.context() as crash:
        crash.setattr(_owner_receipts, "_publish_head", fail_head)
        with pytest.raises(OSError, match="reservation recorded before head"):
            engine.advance_run(state, run_id)

    run_dir, run = _store.load_run_state(state, run_id)
    read_history = _owner_receipts._read_history
    history_reads = []

    def count_history_reads(control):
        history_reads.append(control)
        return read_history(control)

    monkeypatch.setattr(_owner_receipts, "_read_history", count_history_reads)
    with file_lock(run_dir / ".state.lock"):
        pending = _owner_receipts.pending_reservation(run_dir, run)
        assert pending is not None
        assert history_reads == [pending.control]
        _owner_receipts.recommit_reservation(pending)
        assert _owner_receipts.current(pending.control)[1] == pending.sha256
    assert history_reads == [pending.control]


@pytest.mark.skipif(sys.platform != "linux", reason="Original reservation recovery uses the Linux boot clock")
@pytest.mark.parametrize("outcome", ["retry", "input-conflict", "native-conflict", "locator-conflict", "projection-drift", "expired"])
def test_owner_run_retries_only_the_unchanged_unsent_reservation(tmp_path, monkeypatch, capsys, outcome):
    state, _ = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    admitted = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = admitted["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    control = run_dir / "owner-receipts"
    opening_seq, opening_sha, _ = _owner_receipts.current(control)

    def fail_head(directory, sequence, _digest):
        assert (directory, sequence) == (control, opening_seq + 1)
        raise OSError("reservation recorded before head")

    with monkeypatch.context() as crash:
        crash.setattr(_owner_receipts, "_publish_head", fail_head)
        with pytest.raises(OSError, match="reservation recorded before head"):
            engine.advance_run(state, run_id)

    witness, = control.glob(f"step-{opening_seq + 1:08d}-*.json")
    step = json.loads(witness.read_bytes())
    attempt, = step["original"]["attempts"]
    step_sha = witness.stem.rsplit("-", 1)[-1]
    assert step["previous_sha256"] == opening_sha
    assert not prompt_log.exists()
    run_input = _dispatch.agent_runs.run_input
    launches = []

    def inspect_launch(state, project, directory, **kwargs):
        if not launches:
            with file_lock(run_dir / ".state.lock", timeout=2):
                assert _owner_receipts.current(control)[:2] == (opening_seq + 1, step_sha)
            assert directory == Path(attempt["input_dir"])
            assert (kwargs["run_id"], kwargs["input_digest"], kwargs["deadline"]) == (
                attempt["agent_run_id"], attempt["input_digest"], attempt["window_deadline"],
            )
        launches.append(kwargs["run_id"])
        return run_input(state, project, directory, **kwargs)

    monkeypatch.setattr(_dispatch.agent_runs, "run_input", inspect_launch)
    if outcome == "retry":
        paused = engine.advance_run(state, run_id)
        assert paused["pending_decision"]["short_node"] == "specialists/kernels-compile"
        assert launches.count(attempt["agent_run_id"]) == 1
        _, committed = _owner_receipts.history(control)
        assert committed[opening_seq] == step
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
        elif outcome == "projection-drift":
            read_pending = _owner_receipts.pending_reservation

            def changed_cursor(selected_dir, selected_run):
                pending = read_pending(selected_dir, selected_run)
                assert pending is not None
                pending.snapshot["cursor"] += 1
                return pending

            monkeypatch.setattr(_owner_receipts, "pending_reservation", changed_cursor)
            error = "changes state outside its original leaf batch"
        else:
            monkeypatch.setattr(_dispatch, "measure_tick", lambda _clock: attempt["window_deadline"] + 1)
            error = "original Autopilot reservation deadline expired"
        with pytest.raises(ValueError, match=error):
            engine.advance_run(state, run_id)
        assert _owner_receipts.current(control)[:2] == (opening_seq, opening_sha)
        assert list(control.glob(f"step-{opening_seq + 1:08d}-*.json")) == [witness]
        assert not launches
        assert not prompt_log.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_owner_run_reader_retries_a_projection_retired_after_its_head_read(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    run = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = run["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    control = run_dir / "owner-receipts"
    previous_sequence, _, _ = _owner_receipts.current(control)
    old_projection, = control.glob("projection-*.json")
    read_projection = _owner_receipts._read_projection
    retired_during_read = False

    def retire_before_read(directory, sequence, step):
        nonlocal retired_during_read
        if not retired_during_read:
            retired_during_read = True
            assert sequence == previous_sequence
            engine.set_checkpoint(
                state, run_id, "probe/inventory", mode="human", options=engine.CheckpointOptions(when="before"),
            )
            assert not old_projection.exists()
        return read_projection(directory, sequence, step)

    monkeypatch.setattr(_owner_receipts, "_read_projection", retire_before_read)
    recovered = engine.inspect_run(state, run_id)
    assert retired_during_read
    assert recovered["checkpoints"]["root/probe/inventory"] == {"mode": "human", "when": "before"}
    assert _owner_receipts.current(control)[0] == previous_sequence + 1
    assert len(list(control.glob("projection-*.json"))) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Original owner publication uses a Linux clock")
@pytest.mark.parametrize("cut", ["projection-only", "checkpoint"])
def test_owner_run_resumes_from_committed_head_after_an_incomplete_transition(tmp_path, monkeypatch, capsys, cut):
    state, _ = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    admitted = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = admitted["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    control = run_dir / "owner-receipts"
    start_sequence, start_sha, _ = _owner_receipts.current(control)
    publish_original = _owner_receipts._publish_original

    def checkpoint():
        return engine.set_checkpoint(
            state, run_id, "probe/inventory", mode="human", options=engine.CheckpointOptions(when="before"),
        )

    def fail_step(directory, name, body, limit):
        if name.startswith("step-"):
            raise OSError("interrupted owner transition")
        publish_original(directory, name, body, limit)

    def fail_head(*_args):
        raise OSError("interrupted owner transition")

    def advance():
        return engine.advance_run(state, run_id)

    with monkeypatch.context() as crash:
        if cut == "projection-only":
            crash.setattr(_owner_receipts, "_publish_original", fail_step)
            action = advance
        else:
            crash.setattr(_owner_receipts, "_publish_head", fail_head)
            action = checkpoint
        with pytest.raises(OSError, match="interrupted owner transition"):
            action()

    assert _owner_receipts.current(control)[:2] == (start_sequence, start_sha)
    assert not prompt_log.exists()
    assert [event["event"] for event in engine.read_recent_run_events(state, run_id)].count("checkpoint_updated") == 0
    checkpoint()
    assert _owner_receipts.current(control)[0] == start_sequence + 1
    assert [event["event"] for event in engine.read_recent_run_events(state, run_id)].count("checkpoint_updated") == 1
    assert engine.advance_run(state, run_id)["pending_decision"]["short_node"] == "probe/inventory"
    assert not prompt_log.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_owner_run_preserves_committed_backfill_when_presentation_write_fails(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    prompt_log = _install_stub_backends(tmp_path, monkeypatch)
    admitted = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = admitted["run_id"]
    run_dir, run = _store.load_run_state(state, run_id)
    ctx = _types.ExecContext(state, run_dir)

    def interrupt_view(*_args):
        raise OSError("owner presentation write interrupted")

    with monkeypatch.context() as crash:
        crash.setattr(_store, "_write_owner_view", interrupt_view)
        with _store.state_lock(run_dir), pytest.raises(OSError, match="owner presentation write interrupted"):
            _scheduler._prepare_batch_locked(ctx, run, run["leaves"][:1], _dispatch.measure_tick(None))

    original, = engine.inspect_run(state, run_id)["in_flight_leaves"]
    recovered = engine.advance_run(state, run_id)
    assert recovered["status"] == "needs_reconciliation"
    assert recovered["in_flight_leaves"] == [original]
    assert not prompt_log.exists()


def _book_owner_tickets(ctx, run_id):
    from concurrent.futures import Future

    from ergora.graph.kernel import Ticket

    _, run = _store.load_run_state(ctx.state, run_id)
    window = _scheduler._RoundWindow(ctx, run)
    for entry in _store.active_in_flight_list(run):
        window.frame.active[Future()] = Ticket(entry["node"], None)
        window.started = _dispatch.measure_tick(None)
    batch = window.reserve(window.frame.ready(window.plan))
    return [ticket.payload for ticket in batch.tickets]


def _owner_window_with_completed_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[_types.ExecContext, dict[str, Any]]:
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    config = _specialist_handoff_config()
    del config["specialist_groups"]
    config["auto_accept"] = False
    admitted = engine.start_run(state, raw_config=config, options=engine.StartOptions(owner_receipts=True, auto_advance=False))
    run_id = admitted["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    ctx = _types.ExecContext(state, run_dir)
    probe, = _book_owner_tickets(ctx, run_id)
    outcome, elapsed = _dispatch.execute_dispatch_unlocked(ctx, probe)
    assert outcome.status == "succeeded"
    with _store.state_lock(run_dir):
        _, run = _store.load_run_state(state, run_id)
        _scheduler.commit_single_leaf_in_batch_locked(ctx, run, probe, outcome, elapsed)
    first, sibling = _book_owner_tickets(ctx, run_id)
    sibling_outcome, _ = _dispatch.execute_dispatch_unlocked(ctx, sibling)
    assert sibling_outcome.status == "succeeded"
    outcome, elapsed = _dispatch.execute_dispatch_unlocked(ctx, first)
    assert outcome.status == "succeeded"
    with _store.state_lock(run_dir):
        _, run = _store.load_run_state(state, run_id)
        _scheduler.commit_single_leaf_in_batch_locked(ctx, run, first, outcome, elapsed)
    return ctx, engine.inspect_run(state, run_id)


def _interrupt_backfill(ctx: _types.ExecContext, run: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_head(*_args):
        raise OSError("backfill receipt written before head")

    with monkeypatch.context() as cut:
        cut.setattr(_owner_receipts, "_publish_head", fail_head)
        with pytest.raises(OSError, match="backfill receipt written before head"):
            _book_owner_tickets(ctx, run["run_id"])


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
@pytest.mark.parametrize("conflict", [None, "native evidence", "previous head"])
def test_owner_run_reconciles_a_pre_head_backfill(tmp_path, monkeypatch, conflict):
    ctx, before = _owner_window_with_completed_sibling(tmp_path, monkeypatch)
    run_id = before["run_id"]
    control = ctx.run_dir / "owner-receipts"
    sequence, head, _ = _owner_receipts.current(control)
    _interrupt_backfill(ctx, copy.deepcopy(before), monkeypatch)
    witness, = control.glob(f"step-{sequence + 1:08d}-*.json")
    step = json.loads(witness.read_bytes())
    staged = control / _owner_receipts._projection_name(sequence + 1, step["projection_sha256"])
    abandoned, = step["original"]["attempts"]
    sibling, = before["in_flight_leaves"]
    assert _owner_receipts.current(control)[:2] == (sequence, head)
    if conflict == "native evidence":
        (ctx.state.root / "runs" / f"{abandoned['agent_run_id']}.protocol").mkdir()
    if conflict == "previous head":
        step["previous_sha256"] = "0" * 64
        witness.unlink()
        witness = _write_owner_step(control, step)
    if conflict is not None:
        error = "already has native Agent evidence" if conflict == "native evidence" else "does not follow its original head"
        with pytest.raises(ValueError, match=error):
            engine.advance_run(ctx.state, run_id)
        assert witness.exists() and staged.exists()
        assert engine.inspect_run(ctx.state, run_id) == before
        return

    run_input = _dispatch.agent_runs.run_input

    def verify_send(*args, **kwargs):
        assert kwargs["run_id"] not in {abandoned["agent_run_id"], sibling["agent_run_id"]}
        return run_input(*args, **kwargs)

    monkeypatch.setattr(_dispatch.agent_runs, "run_input", verify_send)
    recovered = engine.advance_run(ctx.state, run_id)
    assert recovered["status"] == "awaiting_acceptance"
    assert recovered["node_states"][sibling["node"]]["last_run_id"] == sibling["agent_run_id"]
    assert recovered["node_states"][abandoned["node"]]["last_run_id"] != abandoned["agent_run_id"]
    assert not witness.exists() and not staged.exists()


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
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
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


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_historical_owner_run_preserves_admitted_reviewer_leaves(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    extract_leaves = _scheduler.extract_leaves
    initial_run = engine._build_initial_run_doc

    def historical_opening(*args):
        run = initial_run(*args)
        del run["render_policy"], run["resource_meter"]
        return run

    def historical_leaves(composition):
        leaves = extract_leaves(composition)
        for leaf in leaves:
            leaf.pop("review_requirement", None)
        return leaves

    with monkeypatch.context() as historical:
        historical.setattr(_scheduler, "extract_leaves", historical_leaves)
        historical.setattr(engine, "_build_initial_run_doc", historical_opening)
        run = _start_owner_run(state, tmp_path, capsys, auto_advance=False)

    assert "render_policy" not in run
    assert any(leaf["role"] == "reviewer" for leaf in run["leaves"])
    assert all("review_requirement" not in leaf for leaf in run["leaves"])
    updated = engine.set_checkpoint(
        state, run["run_id"], "specialists/kernels-compile", mode="human",
        options=engine.CheckpointOptions(when="after"),
    )
    assert updated["leaves"] == run["leaves"]
    paused = engine.advance_run(state, run["run_id"])
    pending = _approve_owner(state, paused)
    assert pending["status"] == "awaiting_acceptance"
    accepted = _approve_owner(state, pending)
    assert accepted["status"] == "completed"
    assert accepted["leaves"] == run["leaves"]
    assert accepted["acceptance_report"]["all_reviews_approved"]
    artifact = handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")
    assert artifact["acceptance"]["all_reviews_approved"]
    assert artifact["owner_head_sha256"]
    assert "resource_meter" not in accepted
    assert engine.inspect_run(state, run["run_id"])["resource_meter"]["completed_leaves"] == len(run["leaves"])
    assert handoff.inspect_handoff(state, run["run_id"], artifact["handoff_id"]) == artifact
    assert [entry["handoff_id"] for entry in handoff.list_handoffs(state, run["run_id"])] == [artifact["handoff_id"]]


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
    head, receipts = _owner_receipts.history(run_dir / "owner-receipts")
    first, second, *_ = [i for i, step in enumerate(receipts) if step["change"] == "reservation"]
    if invalid == "custom runner":
        receipts[first]["original"]["attempts"][0]["used_custom_runner"] = True
        error = "original native leaf reservations"
    else:
        receipts[first], receipts[second] = receipts[second], receipts[first]
        error = "original dependency reservation"
    monkeypatch.setattr(_owner_receipts, "history", lambda _control: (head, receipts))
    with pytest.raises(ValueError, match=error):
        _owner_receipts.confirm_acceptance(run_dir, accepted)


def test_owner_partial_revision_requires_an_original_target_reservation():
    leaves = {"root/target": {"depends_on": []}}
    checkpoint = {"kind": "node_checkpoint", "node": "root/target", "phase": "after", "round": 1}
    revision = {"change": "revision", "original": {"checkpoint": checkpoint, "from_round": 1, "retained": []}}
    with pytest.raises(ValueError, match="partial revision lacks its original checkpoint"):
        _owner_receipts._original_reservations([revision], leaves)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends")
def test_owner_handoff_rejects_an_automatic_acceptance_source(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    accepted = _run_accepted_proposal(state, auto_accept=True)
    monkeypatch.setattr(_owner_receipts, "confirm_acceptance", lambda *_args: "a" * 64)
    with pytest.raises(ValueError, match="owner-backed handoff requires human final acceptance"):
        handoff.export_execution_handoff(state, accepted["run_id"], kind="training-experiment")


@pytest.mark.parametrize("file_kind", ["step", "projection"])
def test_owner_handoff_rejects_staged_work_past_acceptance(owner_at_final_gate, file_kind):
    state, pending = owner_at_final_gate
    accepted = _approve_owner(state, pending)
    run_dir, _ = _store.load_run_state(state, accepted["run_id"])
    control = run_dir / "owner-receipts"
    sequence, _, _ = _owner_receipts.current(control)
    (control / f"{file_kind}-{sequence + 1:08d}-{'a' * 64}.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Uncommitted .* follows final acceptance"):
        _owner_receipts.confirm_acceptance(run_dir, accepted)


def test_owner_writer_cannot_advance_a_committed_acceptance(owner_at_final_gate):
    state, pending = owner_at_final_gate
    accepted = _approve_owner(state, pending)
    run_dir, _ = _store.load_run_state(state, accepted["run_id"])
    control = run_dir / "owner-receipts"
    before = _owner_receipts.current(control)[:2]
    with _store.state_lock(run_dir), pytest.raises(ValueError, match="cannot follow committed final acceptance"):
        _store.save_run_state(run_dir, accepted)
    assert _owner_receipts.current(control)[:2] == before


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
@pytest.mark.parametrize("damage", ["control", "head", "step", "corrupt head"])
def test_owner_journal_requires_authoritative_state(tmp_path, capsys, damage):
    state, _ = _make_project(tmp_path)
    run = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_id = run["run_id"]
    run_dir, _ = _store.load_run_state(state, run_id)
    control = run_dir / "owner-receipts"
    sequence, digest, _ = _owner_receipts.current(control)
    if damage == "corrupt head":
        (control / "head.json").write_text("{}", encoding="utf-8")
    else:
        paths = {"control": control, "head": control / "head.json", "step": control / _owner_receipts._step_name(sequence, digest)}
        paths[damage].rename(tmp_path / "missing")
    assert (run_dir / "state.json").is_file()
    assert engine.list_runs(state) == []
    for read in (engine.inspect_run, engine.read_run_events, engine.read_recent_run_events):
        with pytest.raises(ValueError, match="original owner receipts|Missing Autopilot owner receipt|owner receipt address"):
            read(state, run_id)


def _write_owner_step(control: Path, step: dict[str, Any]) -> Path:
    raw = canonical_json_bytes(step) + b"\n"
    name = _owner_receipts._step_name(step["sequence"], hashlib.sha256(raw).hexdigest())
    path = control / name
    path.write_bytes(raw)
    return path


def test_owner_receipt_parser_rejects_float_schema(tmp_path):
    control = tmp_path / "owner-receipts"
    control.mkdir()
    step = {
        "schema_version": 2.0, "sequence": 1, "previous_sha256": None, "change": "opening",
        "run_id": tmp_path.name, "round": 1, "projection_sha256": "a" * 64, "original": {},
    }
    path = _write_owner_step(control, step)
    with pytest.raises(ValueError, match="differs from its committed identity"):
        _owner_receipts._read_step(control, 1, path.stem.rsplit("-", 1)[-1])


def test_owner_receipt_parser_normalizes_deep_json(tmp_path):
    nested = b"[" * 20_000 + b"null" + b"]" * 20_000
    path = tmp_path / "step.json"
    path.write_bytes(nested)
    with pytest.raises(ValueError, match="receipt nesting exceeds its limit"):
        _owner_receipts._read(tmp_path, path.name, len(nested))


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_owner_history_reserves_bytes_for_stopping_and_stopped(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    run = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_dir, _ = _store.load_run_state(state, run["run_id"])
    control = run_dir / "owner-receipts"
    opening, = control.glob("step-*.json")
    step_bytes = opening.stat().st_size
    monkeypatch.setattr(_owner_receipts, "_MAX_STEP_BYTES", step_bytes)
    monkeypatch.setattr(_owner_receipts, "_MAX_HISTORY_BYTES", step_bytes * 3)
    before = _owner_receipts.current(control)[:2]
    with pytest.raises(ValueError, match="history exceeds its byte limit"):
        engine.set_checkpoint(state, run["run_id"], "probe/inventory", mode="human")
    assert _owner_receipts.current(control)[:2] == before
    assert list(control.glob("step-*.json")) == [opening]
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, {**run, "status": "stopping"})
    assert engine.stop_run(state, run["run_id"])["status"] == "stopped"
    _, receipts = _owner_receipts.history(control)
    assert len(receipts) == 3


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts require a verifiable Linux clock domain")
def test_owner_projection_staging_directory_and_retirement_eio(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    run = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_dir, _ = _store.load_run_state(state, run["run_id"])
    control = run_dir / "owner-receipts"
    sequence, head, _ = _owner_receipts.current(control)
    old_projection, = control.glob("projection-*.json")
    staged = control / _owner_receipts._projection_name(sequence + 1, "a" * 64)
    staged.mkdir()
    with pytest.raises(ValueError, match="Staged Autopilot owner projection is a directory"):
        engine.set_checkpoint(state, run["run_id"], "probe/inventory", mode="human")
    assert _owner_receipts.current(control)[:2] == (sequence, head)
    staged.rmdir()
    unlink = Path.unlink

    def fail_retirement(path, *args, **kwargs):
        if path == old_projection:
            raise OSError(errno.EIO, "projection retirement failed")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_retirement)
    updated = engine.set_checkpoint(state, run["run_id"], "probe/inventory", mode="human")
    assert old_projection.is_file()
    assert _owner_receipts.current(control)[0] == sequence + 1
    assert engine.inspect_run(state, run["run_id"]) == updated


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
        cut.setattr(_owner_receipts, "_publish_head", fail_head)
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
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    run = _start_owner_run(state, tmp_path, capsys, auto_advance=False)
    run_dir = _store.run_dir(state, run["run_id"])
    _, steps = _owner_receipts.history(run_dir / "owner-receipts")
    opening, = steps
    assert opening["original"]["render_policy"] == run["render_policy"] == workflow_definitions.RENDER_POLICY_V3
    del run["render_policy"]
    with pytest.raises(ValueError, match="original admitted scope"):
        _store.save_run_state(run_dir, run)


def _advance_reading_task_mcp(state, run_id, tmp_path, monkeypatch):
    import asyncio
    from functools import partial

    from fixtures.full_stage_resources import read_all
    from mcp.client import stdio

    backend = invocation.invoke

    def model(*args, task_mcp, **kwargs):
        asyncio.run(read_all(task_mcp))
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

    from ergora.agents import mcp
    from ergora.autopilot import _receipts, observer_input
    from ergora.definitions import agents

    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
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
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "start", "--profile", "panel",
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
        view = mcp.ResourceView(scope, scope=scope_path)
        sibling = "architecture-reviewer" if row["node"] == "root/implementer" else "validation-implementer"
        with pytest.raises(ValueError, match="Unknown task resource"):
            view.read(f"definitions/agent/{sibling}/1.0.0/instructions.md")
        coverage = mcp.verify_reads(scope, native.with_suffix(".mcp-native.jsonl").read_bytes())["attachments"]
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

    from ergora.agents import invocation

    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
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
    with monkeypatch.context() as dispatch:
        if omit_index:
            dispatch.setattr(_dispatch, "_operator_evidence_lines", lambda run, leaf_path: [])
        accepted = engine.advance_run(state, run["run_id"])
    assert accepted["status"] == "completed", accepted["stop_reason"]
    if omit_index:
        with pytest.raises(ValueError, match="frozen task differs from its opening header or operator evidence"):
            handoff.export_execution_handoff(state, run["run_id"], kind="development-work")
        return
    exported = handoff.export_execution_handoff(state, run["run_id"], kind="development-work")
    assert handoff.inspect_handoff(state, run["run_id"], exported["handoff_id"]) == exported
    _resign_run_state(state, run["run_id"], lambda doc: doc["initial_context"]["evidence_files"].pop())
    with pytest.raises(ValueError, match="operator evidence differs"):
        handoff.export_execution_handoff(state, run["run_id"], kind="development-work")


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stubs produce original Agent receipts")
@pytest.mark.parametrize(("damage", "reason"), [
    ("deleted", "missing"), ("corrupted", "SHA-256 mismatch"), ("digest", "SHA-256 mismatch"),
    ("input", "inspect_run verification"), ("verdict", "differs from on-disk result verdict"),
    ("forged_runner", "differs from on-disk result verdict"),
])
def test_final_gate_rechecks_original_receipt_after_reload(tmp_path, monkeypatch, damage, reason):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch, reviewer_verdict="request-changes")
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stubs produce original Agent receipts")
@pytest.mark.parametrize(("decision", "requirement", "released"), [
    ("approve", "required", True), ("undecided", "required", False),
    ("request-changes", "required", False), ("approve", "advisory", False),
])
def test_checkpoint_release_uses_original_review_policy(tmp_path, monkeypatch, decision, requirement, released):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch, reviewer_verdict=decision)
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
    updated = engine.set_checkpoint(State(state.root), run["run_id"], "final_accept", mode="auto")
    assert updated["checkpoint_changes"][-1]["released_paused_checkpoint"] is released
    final = engine.advance_run(state, run["run_id"])
    assert final["status"] == ("completed" if released else "awaiting_acceptance")
    assert final["acceptance_report"]["review_verdicts"] == [
        {"node": "review", "verdict": "unknown" if decision == "undecided" else decision, "review_requirement": requirement}
    ]


@pytest.mark.parametrize("cut", ["stale_view", "missing_view", "first_event", "second_event"])
def test_decision_replay_repairs_committed_view_and_events(owner_at_final_gate, monkeypatch, cut):
    state, pending = owner_at_final_gate
    run_id = pending["run_id"]
    directory, _ = _store.load_run_state(state, run_id)
    control = directory / "owner-receipts"
    options = engine.DecisionOptions(expected_decision_id=pending["pending_decision"]["decision_id"], note="  Accepted  ")
    journal = directory / "events.jsonl"
    before = journal.read_bytes()
    sequence = _owner_receipts.current(control)[0]
    write_line = _events._write_event_line

    def fail_view(*_args):
        raise OSError("interrupted owner view")

    def fail_event(path, line):
        slot = json.loads(line)["event_slot"]
        if slot == int(cut == "second_event"):
            with path.open("ab") as stream:
                stream.write(line[:20])
            raise OSError("interrupted event")
        write_line(path, line)

    with monkeypatch.context() as crash:
        if cut.endswith("_view"):
            crash.setattr(_store, "_write_owner_view", fail_view)
        else:
            crash.setattr(_events, "_write_event_line", fail_event)
        with pytest.raises(OSError, match="interrupted"):
            engine.decide_run(state, run_id, "approve", options)
    committed = engine.inspect_run(state, run_id)
    head = _owner_receipts.current(control)[:2]
    assert head[0] == sequence + 1 and committed["status"] == "completed"
    if cut == "missing_view":
        (directory / "state.json").unlink()
    reopened = State(state.root)
    assert engine.decide_run(reopened, run_id, "approve", options) == committed
    assert json.loads((directory / "state.json").read_bytes())["status"] == "completed"
    rows = [item for item in engine.read_recent_run_events(state, run_id) if item.get("decision_id") == options.expected_decision_id]
    assert [(row["event_slot"], row["event"]) for row in rows] == [(0, "run_completed"), (1, "decision_recorded")]
    assert rows[0]["seq"] + 1 == rows[1]["seq"] and rows[1]["details"]["note"] == "Accepted"
    assert journal.read_bytes().startswith(before)
    repaired = journal.read_bytes()
    assert engine.decide_run(reopened, run_id, "approve", options) == engine.inspect_run(state, run_id)
    assert journal.read_bytes() == repaired and _owner_receipts.current(control)[:2] == head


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


def test_historical_decision_without_event_plan_reopens(owner_at_final_gate, monkeypatch):
    state, pending = owner_at_final_gate
    apply = _checkpoints.apply_decision

    def historical(*args):
        entry = apply(*args)
        entry.pop("planned_events")
        entry.pop("carryover_blockers")
        return entry

    with monkeypatch.context() as original:
        original.setattr(_checkpoints, "apply_decision", historical)
        accepted = _approve_owner(state, pending)
    directory, _ = _store.load_run_state(state, accepted["run_id"])
    entry = accepted["decision_history"][-1]
    _events.append_event(directory, "decision_recorded", entry)
    before = (directory / "events.jsonl").read_bytes()
    reopened = State(state.root)
    assert _approve_owner(reopened, pending) == accepted
    assert handoff.export_execution_handoff(reopened, accepted["run_id"], kind="training-experiment")["owner_head_sha256"]
    assert (directory / "events.jsonl").read_bytes() == before


def test_historical_revision_cannot_replay_an_unknown_carryover_selection(tmp_path):
    state, _ = _make_project(tmp_path)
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
        doc["round_history"] = revised["round_history"]  # This historical writer stored inline snapshots.
        entry = doc["decision_history"][-1]
        del entry["carryover_blockers"], entry["planned_events"]

    historical = _resign_run_state(state, run_id, omit_request)
    reopened = State(state.root)
    for retry in (None, selected):
        with pytest.raises(ValueError, match="carryover"):
            engine.decide_run(reopened, run_id, "revise", options, carryover_blockers=retry)
        assert engine.inspect_run(reopened, run_id) == historical


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts bind the original Linux clock")
@pytest.mark.parametrize(("workflow", "kind", "groups"), [
    ("engineering-review", "development-work", None),
    ("training-optimization", "training-experiment", None),
    ("training-optimization", "training-experiment", ["moe-comm"]),
])
def test_owner_receipts_follow_the_resolved_workflow(tmp_path, monkeypatch, capsys, workflow, kind, groups):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch, reviewer_response=json.dumps({
        "findings": [], "evidence": ["Candidate plan"], "limitations": [],
    }))
    config = _training_run_config(workflow=workflow, auto_accept=True)
    config["budget"]["max_concurrency"] = 2
    if groups:
        config["specialist_groups"] = groups
    source = tmp_path / "workflow.json"
    source.write_text(json.dumps(config), encoding="utf-8")
    arguments = ["--home", str(state.root), "workflow", "autopilot"]

    def run_cli(*command):
        assert cli.main([*arguments, *command]) == 0
        return json.loads(capsys.readouterr().out)

    opening = run_cli("start", str(source), "--no-advance", "--human-gate", "final_accept", "--owner-receipts")
    run_id = opening["run_id"]
    assert opening["config"].get("specialist_groups") == groups
    if kind == "training-experiment":
        assert len(opening["leaves"]) == (4 if groups else 7)
        if groups:
            assert {leaf["path"] for leaf in opening["leaves"] if leaf["path"].startswith("root/specialists/")} == {
                "root/specialists/moe-comm",
            }
        assert all(row["mode"] == "text-only" for row in opening["admission"]["routes"])
        assert all(item["code"] != "text_only_unreadable_skill_attachments" for item in opening["admission"]["diagnostics"])
    directory, _ = _store.load_run_state(state, run_id)
    assert _owner_receipts.history(directory / "owner-receipts")[1][0]["change"] == "opening"
    pending = run_cli("advance", run_id)
    assert pending["status"] == "awaiting_acceptance"
    with pytest.raises(ValueError, match="manual final acceptance"):
        engine.set_checkpoint(state, run_id, "final_accept", mode="auto")
    decision_id = pending["pending_decision"]["decision_id"]
    assert run_cli("decide", run_id, "approve", "--decision-id", decision_id)["status"] == "completed"
    reopened = State(state.root, read_only=True)
    head, steps = _owner_receipts.history(directory / "owner-receipts")
    assert steps[-1]["change"] == "acceptance"
    if kind == "development-work":
        with pytest.raises(ValueError, match="training-experiment.*experiment-planner"):
            handoff.export_execution_handoff(reopened, run_id, kind="training-experiment")
    exported = run_cli("handoff", "export", run_id, "--kind", kind)
    assert handoff.inspect_handoff(reopened, run_id, exported["handoff_id"]) == exported
    assert exported["owner_head_sha256"] == head and exported["execution_authorized"] is False
    assert [row["node"] for row in exported["leaf_receipts"]] == [leaf["path"] for leaf in opening["leaves"]]
    if kind == "development-work":
        assert len(exported["payload"]["stage_receipts"]["review"]) == 4
    else:
        assert exported["payload"]["experiment_draft_scaffold"]["contract_approved"] is False


def test_writable_workflow_rejected_before_owner_allocation(tmp_path):
    from fixtures import workflow_support

    from ergora.definitions import agents

    state, _ = _make_project(tmp_path)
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stubs produce original Agent receipts")
def test_measured_approval_rejects_forged_native_verdict(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch, reviewer_verdict="request-changes")
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    config = _training_run_config(workflow=workflow, extra={"review_stage": "measured-adoption"})
    config["budget"]["max_rounds"] = 1
    evidence = tmp_path / "measurement.txt"
    evidence.write_text("Paired timing from the operator", encoding="utf-8")
    paused = engine.start_run(state, raw_config=config, options=engine.StartOptions(evidence_files=(evidence,)))
    report = paused["acceptance_report"]
    trust = {**report["evidence_trust"], "measured_adoption_eligible": True, "verified_by_training_readback": True}
    monkeypatch.setattr(_store, "evaluate_evidence_trust", lambda _: trust)
    paused["node_states"]["root/review"].update(verdict="approve", used_custom_runner=True)
    report["all_reviews_approved"] = True
    run_id = paused["run_id"]
    _store.save_run_state(state.root / "autopilot" / "runs" / run_id, paused)
    with pytest.raises(ValueError, match="differs from on-disk result verdict"):
        engine.decide_run(State(state.root), run_id, "approve")
    assert engine.inspect_run(state, run_id)["status"] == "awaiting_acceptance"


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stubs produce original Agent receipts")
def test_final_gate_rejects_same_leaf_receipt_from_another_run(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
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
    state, _ = _make_project(tmp_path)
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


@pytest.mark.parametrize("fault", ["owner_head", "owner_view", "journal_sync"])
def test_decision_retry_confirms_previously_unsynced_bytes(owner_at_final_gate, monkeypatch, fault):
    state, pending = owner_at_final_gate
    directory, _ = _store.load_run_state(state, pending["run_id"])
    control = directory / "owner-receipts"
    events = directory / "events.jsonl"
    sequence = _owner_receipts.current(control)[0]
    fsync = os.fsync
    sync_dir = assets.fsync_directory
    confirmed = []

    def cut_directory(path):
        if fault == "owner_head" and path == control and _owner_receipts.current(control)[0] == sequence + 1:
            raise OSError("interrupted sync")
        if fault == "owner_view" and path == directory and json.loads((directory / "state.json").read_bytes())["status"] == "completed":
            raise OSError("interrupted sync")
        sync_dir(path)

    def cut_journal(fd):
        if os.path.samestat(os.fstat(fd), events.stat()):
            raise OSError("interrupted sync")
        fsync(fd)

    with monkeypatch.context() as cut:
        if fault == "journal_sync":
            cut.setattr(os, "fsync", cut_journal)
        else:
            cut.setattr(assets, "fsync_directory", cut_directory)
        with pytest.raises(OSError, match="interrupted sync"):
            _approve_owner(state, pending)
    head = _owner_receipts.current(control)[:2]
    assert head[0] == sequence + 1

    def confirm(fd):
        synced = os.fstat(fd)
        confirmed.extend(path for path in (control, directory, events) if os.path.samestat(synced, path.stat()))
        fsync(fd)

    monkeypatch.setattr(os, "fsync", confirm)
    assert _approve_owner(State(state.root), pending)["status"] == "completed"
    assert control in confirmed and directory in confirmed
    if fault == "journal_sync":
        assert confirmed.count(events) == 2
    assert _owner_receipts.current(control)[:2] == head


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


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stubs produce original Agent receipts")
@pytest.mark.parametrize(("field", "reason"), [("policy", "Agent policy"), ("project_revision", "project revision")])
@pytest.mark.parametrize("scoped", [True, False], ids=["scoped", "archived"])
def test_native_provenance_at_acceptance_and_handoff(tmp_path, monkeypatch, field, reason, scoped):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    build = engine._build_initial_run_doc

    def archived_opening(*args):
        run = build(*args)
        del run["render_policy"]
        return run

    if not scoped:
        monkeypatch.setattr(engine, "_build_initial_run_doc", archived_opening)
    paused = engine.start_run(state, raw_config=_training_run_config(workflow=workflow))
    assert paused.get("render_policy") == (workflow_definitions.RENDER_POLICY_V3 if scoped else None) and "owner_clock" not in paused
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
    if not scoped:
        assert engine.decide_run(state, run_id, "approve")["status"] == "completed"
        assert handoff.export_execution_handoff(state, run_id, kind="development-work")["run_id"] == run_id
        return
    with pytest.raises(ValueError, match=reason):
        engine.decide_run(state, run_id, "approve")
    assert engine.inspect_run(state, run_id) == paused
    write(original)
    assert engine.decide_run(state, run_id, "approve")["status"] == "completed"
    write(stripped)
    with pytest.raises(ValueError, match=reason):
        handoff.export_execution_handoff(state, run_id, kind="development-work")


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stubs produce original Agent receipts")
def test_after_leaf_checkpoint_requires_the_original_result(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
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
    with pytest.raises(ValueError, match="original result receipt is missing"):
        engine.set_checkpoint(reopened, run_id, "review", mode="auto")
    assert engine.inspect_run(reopened, run_id) == paused
    with pytest.raises(ValueError, match="original result receipt is missing"):
        engine.decide_run(reopened, run_id, "approve", engine.DecisionOptions(auto_advance=False))
    assert engine.inspect_run(reopened, run_id) == paused
    result.write_bytes(original)
    released = engine.set_checkpoint(reopened, run_id, "review", mode="auto")
    assert released["status"] == "running" and released["node_states"]["root/review"]["after_approved_round"] == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends")
def test_handoff_requires_original_ceiling_decision(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    _install_stub_backends(tmp_path, monkeypatch)
    run = _run_accepted_proposal(state)
    _resign_run_state(state, run["run_id"], lambda doc: doc.update(
        loop_stop_reason="ceiling_reached", decision_card={"relaxations": []},
    ))
    with pytest.raises(ValueError, match="original benchmark grant"):
        handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")


@pytest.mark.parametrize("source", ["project_binding", "explicit_config", "implicit_model", "changed_after_booking"])
def test_native_reviewer_uses_binding_admitted_before_upgrade(tmp_path, monkeypatch, source):
    from ergora.agents import runs
    from ergora.agents.backend_adapters.codex import CodexBackend
    from ergora.configuration import projects

    state, _ = _make_project(tmp_path)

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
        assert runs.runs(cold, admitted["project"]) == []
        return
    if source == "changed_after_booking":
        def change_config(event):
            if event["event"] == "leaf_dispatched":
                explicit.write_text('model="gpt-6.2-sol"\n', encoding="utf-8")

        failed = engine.advance_run(cold, admitted["run_id"], on_event=change_config)
        assert failed["status"] == "failed" and "originally admitted model" in failed["stop_reason"]
        assert runs.runs(cold, admitted["project"]) == []
        return
    if source == "project_binding":
        # Project revision changed after admission, so advance_run fails closed on revision drift rather than switching models.
        with pytest.raises(ValueError, match="project revision|revision"):
            engine.advance_run(cold, admitted["run_id"])
        return
    final = engine.advance_run(cold, admitted["run_id"])
    assert final["status"] == "completed", final.get("stop_reason")
    native = runs.inspect_run(cold, final["project"], final["node_states"][route["path"]]["last_run_id"])["run"]
    assert (native["binding"]["tool"], native["binding"]["model"], native["policy"]["mode"]) == (
        route["tool"], "gpt-5.4", route["mode"])
    # Historical completed runs have only their reporting rows and original native receipts.
    (state.root / "autopilot" / "runs" / final["run_id"] / "leaf-bindings.json").unlink()
    _resign_run_state(state, final["run_id"], lambda doc: doc["admission"].pop("leaf_bindings_sha256"))
    assert engine.inspect_run(cold, final["run_id"])["admission"]["routes"] == [route]


def test_pre_pin_historical_run_keeps_admitted_model_after_config_upgrade(tmp_path, monkeypatch):
    from ergora.agents import runs
    from ergora.agents.backend_adapters.codex import CodexBackend

    state, _ = _make_project(tmp_path)
    native_command = CodexBackend.command

    def command(self, request):
        argv, _ = native_command(self, request)
        assert argv[argv.index("--model") + 1] == "gpt-5.4"
        program = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())"
        reply = {"summary": "Reviewed", "decision": "approve", "artifacts": {"response": "ok"}}
        return [sys.executable, "-c", program, str(request.protocol / "result.json")], json.dumps(reply)

    monkeypatch.setattr(CodexBackend, "command", command)
    workflow = _install_single_reviewer_workflow(state, tmp_path, "required")
    explicit = tmp_path / "inference.toml"
    explicit.write_text('model="gpt-5.4"\n', encoding="utf-8")
    config = _training_run_config(workflow=workflow, auto_accept=True)
    config["routing"] = {"codex_config": str(explicit)}
    admitted = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    route, = admitted["admission"]["routes"]
    # Simulate an unpinned run admitted before leaf-bindings.json existed, then mutate the codex config.
    (state.root / "autopilot" / "runs" / admitted["run_id"] / "leaf-bindings.json").unlink()
    _resign_run_state(state, admitted["run_id"], lambda doc: doc["admission"].pop("leaf_bindings_sha256"))
    explicit.write_text('model="gpt-6.2-sol"\n', encoding="utf-8")
    cold = State(state.root)
    final = engine.advance_run(cold, admitted["run_id"])
    assert final["status"] == "completed", final.get("stop_reason")
    native = runs.inspect_run(cold, final["project"], final["node_states"][route["path"]]["last_run_id"])["run"]
    assert (native["binding"]["tool"], native["binding"]["model"]) == (route["tool"], "gpt-5.4")


def test_ordinary_extended_wall_producer_receipt_verifies_for_dependent(tmp_path, monkeypatch):
    from fixtures import workflow_support as ws

    from ergora.agents.backend_adapters.codex import CodexBackend
    from ergora.autopilot import _receipts
    from ergora.definitions import agents

    state, _ = _make_project(tmp_path)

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
def test_selective_revision_retains_original_receipts_through_handoff_and_observation(tmp_path, monkeypatch):
    from ergora.autopilot import observer_input

    state, _ = _make_project(tmp_path)
    prompts = _install_stub_backends(tmp_path, monkeypatch, request_first_revision=True)
    config = _training_run_config(workflow="training-optimization")
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(owner_receipts=True))
    assert run["status"] == "awaiting_acceptance", run["stop_reason"]
    assert run["round"] == 2 and run["acceptance_report"]["all_reviews_approved"]
    run = _approve_owner(state, run)
    synthesized, review = "root/design/synthesize", "root/measurement/review"
    reset = [synthesized, review]
    before, = run["round_history"]
    retained = [leaf["path"] for leaf in run["leaves"] if leaf["path"] not in reset]
    assert len(retained) == 5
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
    assert len(observed["attempts"]) == 9
    assert sorted(row["node"] for row in observed["attempts"].values() if row["round"] == 2) == reset

    control = _store.run_dir(state, run["run_id"]) / "owner-receipts"
    head, history = _owner_receipts.history(control)
    revision_step, = [step for step in history if step["change"] == "revision"]
    revision_step["original"]["retained"].pop()
    monkeypatch.setattr(_owner_receipts, "history", lambda _: (head, history))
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
    with pytest.raises(ValueError):
        _evidence.expand(tmp_path, {"initial_context": {"evidence_blob_sha256": hashlib.sha256(blob).hexdigest()}})


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP admission requires Linux")
@pytest.mark.parametrize("source", ["review-packet", "evidence-file"])
def test_large_operator_evidence_admission_and_sealed_parts(tmp_path, monkeypatch, source, source_task_mcp):
    pytest.importorskip("mcp")
    from fixtures.review_support import make_packet_source, packet_commit, packet_git

    from ergora.autopilot import _receipts
    from ergora.development.review import packets

    repo, _, options = make_packet_source(tmp_path)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    _install_stub_backends(tmp_path, monkeypatch)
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
             "routing": {"node_overrides": {"root/architecture": {"mode": "text-only"}}}}
    with pytest.raises(ValueError, match="byte limit"):
        engine.start_run(state, raw_config=mixed, options=opts)
    run = engine.start_run(state, raw_config={**config, "mode": "task-mcp"}, options=opts)
    directory, reopened = _store.load_run_state(State(state.root), run["run_id"])
    assert reopened["initial_context"] == run["initial_context"]
    assert (directory / "state.json").stat().st_size < len(expected)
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


@pytest.mark.skipif(sys.platform != "linux", reason="Local CLI receipt replay")
def test_engineering_review_ledger_reopens_native_dissent_across_candidates(tmp_path, monkeypatch):
    from fixtures.review_support import make_packet_source, packet_commit, packet_git

    from ergora.development.review import packets

    repo, _, options = make_packet_source(tmp_path)
    state = State(tmp_path / "state")
    projects.create(state, "demo-proj", repo)
    _install_stub_backends(tmp_path, monkeypatch)
    config = _training_run_config(workflow="engineering-review", auto_accept=True)
    config["budget"]["wall_seconds"] = 240
    config["inputs"] = {}
    row = {"file": "src/train.py", "axis": "correctness", "line": 1, "severity": "P1",
           "trigger": "Empty batch underflows", "summary": "Reject empty batch", "fix": "Check length"}

    def start(index, prior, state_name):
        directory = tmp_path / f"packet-{index}"
        if index > 1:
            (repo / "src/train.py").write_text(f"VALUE = {index + 1}\n")
            packet_git(repo, "add", ".")
            options["head"] = packet_commit(repo, f"Change candidate {index}")
        packets.prepare(repo, destination=directory, **options)
        clean = {"findings": [], "evidence": [], "limitations": []}
        response = {**clean, "findings": [row]} if prior is None else {
            **clean, "dispositions": [{"finding_id": key, "state": state_name, "evidence_refs": ["src/train.py:1"]}]}
        result = {"decision": "approve" if state_name == "verified" else "request-changes",
                  "summary": "Reviewed candidate", "artifacts": {"response": json.dumps(response)}}
        ok = {"decision": "approve", "summary": "Checked", "artifacts": {"response": json.dumps(clean)}}
        _write_stub_cli(tmp_path / "stub-bin", "claude", f"""import sys, json
prompt = sys.stdin.read()
result = {result!r} if 'Target Leaf: root/correctness ' in prompt else {ok!r}
print(json.dumps({{"type": "result", "structured_output": result, "is_error": False}}))
""")
        return engine.start_run(state, raw_config=config,
            options=engine.StartOptions(review_packet=directory, prior_review=prior))

    first = start(1, None, "open")
    assert first["status"] == "awaiting_acceptance", first.get("stop_reason")
    original = first["acceptance_report"]["review_ledger"]
    key, = original["states"]
    assert original["states"][key] == "open"
    second = start(2, first["run_id"], "disputed")
    assert second["status"] == "awaiting_acceptance"
    assert second["acceptance_report"]["review_ledger"]["states"] == {key: "disputed"}
    third = start(3, second["run_id"], "verified")
    assert third["status"] == "completed", third.get("stop_reason")
    history = third["acceptance_report"]["review_ledger"]
    assert history["states"] == {key: "verified"} and len(history["rounds"]) == 3
    assert history["rounds"][0] == original["rounds"][0]
    assert engine.inspect_run(state, first["run_id"])["acceptance_report"]["review_ledger"] == original
