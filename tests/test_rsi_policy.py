"""Tests for milestone-gated RSI and repository-disjoint public evaluation."""

from __future__ import annotations

import json
import math
import os
import sys

import pytest
from fixtures import autopilot_support as persistence

from ergora.autopilot import handoff
from ergora.autopilot.inputs import _sources
from ergora.autopilot.prompts import _task_context, _tasks
from ergora.improvement.rsi_policy import (
    RsiCadencePolicy,
    check_milestone_rsi_admission,
    validate_disjoint_public_suite,
)


class TestMilestoneRsiGate:
    def test_default_policy_is_one_review_per_milestone(self) -> None:
        policy = RsiCadencePolicy()
        assert policy.trigger == "per_deliverable_milestone"
        assert policy.max_reviews_per_milestone == 1

    def test_strips_whitespace_and_tracks_prior_reviews_even_when_incomplete(self) -> None:
        pending = check_milestone_rsi_admission(
            " M2 ",
            completed_milestones=["M1"],
            recorded_reviews=[{"milestone_id": "M2", "run_id": "prior-0"}],
        )
        assert pending["admitted"] is False
        assert pending["milestone_id"] == "M2"
        assert pending["prior_reviews"] == 1

        first = check_milestone_rsi_admission(
            " M1 ",
            completed_milestones=["M1"],
            recorded_reviews=[],
        )
        assert first["admitted"] is True
        assert first["prior_reviews"] == 0

        second = check_milestone_rsi_admission(
            "M1",
            completed_milestones=["M1"],
            recorded_reviews=[{"milestone_id": " M1 ", "run_id": "rsi-1"}],
        )
        assert second["admitted"] is False
        assert "cadence cap" in second["reason"]


class TestDisjointPublicSuite:
    def test_accepts_repo_disjoint_three_split_suite(self) -> None:
        manifest = {
            "cases": [
                {"id": "tr-1", "split": "train", "lineage": "click-1", "input": {"repo": "pallets/click", "n": 1}},
                {
                    "id": "va-1",
                    "split": "validation",
                    "lineage": "itsd-1",
                    "input": {"repo": "pallets/itsdangerous", "n": 2},
                },
                {"id": "ho-1", "split": "holdout", "lineage": "pkg-1", "input": {"repo": "pypa/packaging", "n": 3}},
            ]
        }
        report = validate_disjoint_public_suite(manifest)
        assert report["valid"] is True
        assert report["total_cases"] == 3
        assert report["repositories_by_split"] == {
            "train": ["pallets/click"],
            "validation": ["pallets/itsdangerous"],
            "holdout": ["pypa/packaging"],
        }

    def test_rejects_identical_inputs_missing_repo_and_missing_or_bad_lineage(self) -> None:
        same_input = {
            "cases": [
                {"id": "tr-1", "split": "train", "lineage": "l1", "input": {"k": 1, "a": "x"}},
                {"id": "va-1", "split": "validation", "lineage": "l2", "input": {"a": "y", "k": 2}},
                {"id": "ho-1", "split": "holdout", "lineage": "l3", "input": {"a": "x", "k": 1.0}},
            ]
        }
        relaxed = RsiCadencePolicy(require_disjoint_repositories=False)
        with pytest.raises(ValueError, match="leaks identical case inputs across train/holdout"):
            validate_disjoint_public_suite(same_input, policy=relaxed)

        missing_repo = {
            "cases": [
                {"id": "tr-1", "split": "train", "lineage": "l1", "input": {"text": "a"}},
                {"id": "va-1", "split": "validation", "lineage": "l2", "input": {"repo": "pallets/itsdangerous"}},
                {"id": "ho-1", "split": "holdout", "lineage": "l3", "input": {"repo": "pypa/packaging"}},
            ]
        }
        with pytest.raises(ValueError, match="missing required non-empty input.repo"):
            validate_disjoint_public_suite(missing_repo)

        for bad_case in (
            {"id": "tr-1", "split": "train", "input": {"repo": "pallets/click"}},
            {"id": "tr-1", "split": "train", "lineage": None, "input": {"repo": "pallets/click"}},
            {"id": "tr-1", "split": "train", "lineage": 123, "input": {"repo": "pallets/click"}},
        ):
            manifest = {
                "cases": [
                    bad_case,
                    {"id": "va-1", "split": "validation", "lineage": "l2", "input": {"repo": "pallets/itsdangerous"}},
                    {"id": "ho-1", "split": "holdout", "lineage": "l3", "input": {"repo": "pypa/packaging"}},
                ]
            }
            with pytest.raises(ValueError, match="missing required non-empty string 'lineage'"):
                validate_disjoint_public_suite(manifest)

        non_string_id = {
            "cases": [
                {"id": None, "split": "train", "lineage": "l1", "input": {"repo": "pallets/click"}},
                {"id": "va-1", "split": "validation", "lineage": "l2", "input": {"repo": "pallets/itsdangerous"}},
                {"id": "ho-1", "split": "holdout", "lineage": "l3", "input": {"repo": "pypa/packaging"}},
            ]
        }
        with pytest.raises(ValueError, match="id must be a non-empty string"):
            validate_disjoint_public_suite(non_string_id)

        nan_input = {
            "cases": [
                {"id": "tr-1", "split": "train", "lineage": "l1", "input": {"repo": "pallets/click", "v": math.nan}},
                {"id": "va-1", "split": "validation", "lineage": "l2", "input": {"repo": "pallets/itsdangerous"}},
                {"id": "ho-1", "split": "holdout", "lineage": "l3", "input": {"repo": "pypa/packaging"}},
            ]
        }
        with pytest.raises(ValueError, match="non-finite numeric value"):
            validate_disjoint_public_suite(nan_input)

    def test_rejects_cross_split_repo_and_lineage_leakage(self) -> None:
        leaked_repo = {
            "cases": [
                {"id": "tr-1", "split": "train", "lineage": "l1", "input": {"repo": "pallets/click", "i": 1}},
                {"id": "va-1", "split": "validation", "lineage": "l2", "input": {"repo": "pallets/click", "i": 2}},
                {"id": "ho-1", "split": "holdout", "lineage": "l3", "input": {"repo": "pypa/packaging", "i": 3}},
            ]
        }
        with pytest.raises(ValueError, match="leaks repositories across train/validation"):
            validate_disjoint_public_suite(leaked_repo)

        leaked_lineage = {
            "cases": [
                {"id": "tr-1", "split": "train", "lineage": "shared-bug", "input": {"repo": "pallets/click", "i": 1}},
                {
                    "id": "va-1",
                    "split": "validation",
                    "lineage": "l2",
                    "input": {"repo": "pallets/itsdangerous", "i": 2},
                },
                {
                    "id": "ho-1",
                    "split": "holdout",
                    "lineage": "shared-bug",
                    "input": {"repo": "pypa/packaging", "i": 3},
                },
            ]
        }
        with pytest.raises(ValueError, match="leaks lineages across train/holdout"):
            validate_disjoint_public_suite(leaked_lineage)


def test_settled_verification_binds_proposal_suite_and_expected_best(tmp_path, monkeypatch):
    import hashlib
    from unittest.mock import Mock

    from ergora.improvement import rsi_policy
    from ergora.storage.assets import canonical_json_bytes, write_immutable_record
    from ergora.storage.state import State

    state = State(tmp_path / "state")
    suite = tmp_path / "suite.json"
    suite.write_bytes(b"{}")
    snapshot = "a" * 64
    stale = "b" * 64
    monkeypatch.setattr(rsi_policy, "_owner", lambda *args: tmp_path)
    monkeypatch.setattr(rsi_policy, "_best", lambda *args: snapshot)
    def proposal_for(text):
        document = {"project": "demo", "run": "run-1", "snapshot": snapshot,
                    "suite": hashlib.sha256(suite.read_bytes()).hexdigest(), "tokens": 100, "seconds": 30,
                    "candidate": {"id": "summary", "version": "1.0.1", "digest": hashlib.sha256(text.encode()).hexdigest()},
                    "patch": {"path": "instructions.md", "before": "rule", "after": text}}
        proposal = hashlib.sha256(canonical_json_bytes(document)).hexdigest()
        write_immutable_record(tmp_path / (proposal + ".json"), {**document, "proposal": proposal})
        return proposal
    proposal = proposal_for("first")
    other = proposal_for("second")
    unused = Mock(side_effect=AssertionError("Unexpected replay or telemetry read"))
    def verify(identity, expected):
        return rsi_policy.verify(state, "demo", identity, suite, expected, read=unused, replay=unused)
    ledger = tmp_path / "observer-results.jsonl"
    suite.unlink()
    with pytest.raises(ValueError, match="Cannot identify verification suite"):
        verify(proposal, stale)
    assert not ledger.exists()
    suite.write_bytes(b"{}")
    settled = verify(proposal, stale)
    original = ledger.read_bytes()
    assert settled["verdict"] == "no-change" and "Stale" in settled["reason"]
    assert verify(proposal, stale) == settled
    assert len(original.splitlines()) == 1 and ledger.read_bytes() == original
    for identity, expected in ((other, stale), (proposal, snapshot), (proposal, None)):
        with pytest.raises(ValueError, match="conflict"):
            verify(identity, expected)
        assert ledger.read_bytes() == original
    suite.write_bytes(b"{}\n")
    with pytest.raises(ValueError, match="conflict"):
        verify(proposal, stale)
    assert ledger.read_bytes() == original
    suite.write_bytes(b"{}")
    incomplete = {**settled, "baseline_replay": "baseline"}
    del incomplete["verification"]
    ledger.write_bytes(canonical_json_bytes(incomplete) + b"\n")
    with pytest.raises(ValueError, match="conflict"):
        verify(proposal, snapshot)


def test_retrospective_budget_checks_the_same_clock_before_and_after_send(monkeypatch):
    from ergora.improvement import rsi_policy

    clock = [100.0]
    monkeypatch.setattr(rsi_policy.time, "monotonic", lambda: clock[0])
    budget = rsi_policy.ObserverBudget.from_task(10, 200, 0.2, 0.25)
    calls = []
    def send(request):
        calls.append((request["timeout_seconds"], request["max_total_tokens"]))
        clock[0] += 3
        return {"tokens": 10, "response": {}}
    for _ in range(2):
        with pytest.raises(ValueError, match="wall or cost cap"):
            budget.invoke(send, {})
    assert calls == [(2.0, 50)]


@pytest.mark.parametrize(("delta", "promote"), [
    ({"score": .1}, True), ({"score": .1, "cost": 1}, False), ({"score": .1, "latency": 1}, False),
    ({"score": -.1, "nodes": -1}, False), ({"latency": -.5}, True),
    ({"nodes": -1, "prompt_bytes": 1}, False), ({"nodes": 1, "latency": -.5}, False),
    ({"latency": -.1}, False), ({"nodes": -1, "score": -.001}, True),
])
def test_workflow_ratchet_uses_frozen_equivalence_and_pareto_ties(delta, promote):
    from ergora.improvement import evaluation

    base = dict(score=.5, cost=10, latency=2, prompt_bytes=100, nodes=2)
    candidate = {k: v + delta.get(k, 0) for k, v in base.items()}
    assert evaluation.workflow_verdict(base, candidate, {"score_tolerance": .01, "latency_tolerance_seconds": .2})[0] == promote


@pytest.mark.parametrize("defect", ["none", "duplicate", "missing", "unknown", "cross-split", "same-input",
                                    "swapped", "repo-leak", "lineage-leak", "port-leak", "wrong-lineage", "unpinned-model",
                                    "extra-quality-port", "mixed-quality-ports"])
def test_paired_suite_admission(tmp_path, defect):
    import hashlib
    import json
    from pathlib import Path

    from ergora.improvement import evaluation

    cases, pairs = [], []
    for split in ("train", "validation", "holdout"):
        pair = []
        for action in ("intervene", "preserve"):
            name = split + "-" + action
            cases.append({"id": name, "split": split, "lineage": split, "input": {"repo": split, "task": name},
                          "required": {"approval": True}, "quality": {"answer": {"summary": action}}})
            pair.append(name)
        pairs.append(pair)
    if defect == "duplicate":
        pairs.append(pairs[0])
    elif defect == "missing":
        pairs.pop()
    elif defect == "unknown":
        pairs[0][0] = "unknown"
    elif defect == "cross-split":
        pairs[0][0], pairs[1][0] = pairs[1][0], pairs[0][0]
    elif defect == "same-input":
        cases[0]["input"]["task"] = cases[1]["input"]["task"]
    elif defect == "swapped":
        pairs[0].reverse()
    elif defect == "repo-leak":
        cases[-1]["input"]["repo"] = "TRAIN"
    elif defect == "lineage-leak":
        cases[-1]["lineage"] = "train"
    elif defect == "port-leak":
        cases[0]["input"]["ports"] = cases[-1]["input"]["ports"] = {"task": "same"}
    elif defect == "extra-quality-port":
        cases[0]["quality"]["proposal"] = cases[0]["quality"]["answer"]
    elif defect == "mixed-quality-ports":
        cases[0]["quality"]["proposal"] = cases[0]["quality"].pop("answer")
    elif defect == "wrong-lineage":
        cases[0]["lineage"] = "other"
    suite = tmp_path / "suite.json"
    spec = dict(format="workflow-replay", cases=cases, pairs=pairs, score_tolerance=0, latency_tolerance_seconds=3,
                model_revision="" if defect == "unpinned-model" else "model-1", reasoning_mode="fixed", effort="high",
                max_leaf_tokens=100, evaluator_sha256=hashlib.sha256(Path(evaluation.__file__).read_bytes()).hexdigest())
    suite.write_text(json.dumps(spec))
    if defect == "none":
        assert evaluation.workflow_suite(suite)[1] == spec
    else:
        with pytest.raises(ValueError):
            evaluation.workflow_suite(suite)


@pytest.mark.parametrize("repeat_latency,eligible", [(None, False), (9, False), (3, True)])
def test_latency_only_promotion_needs_matched_repeat(repeat_latency, eligible):
    from ergora.improvement import evaluation

    def arm(latency):
        return {"metrics": dict(score=1, cost=10, latency=latency, nodes=2, prompt_bytes=100),
                "failed": [], "required_failures": [], "hits": ["fault"], "false_alarms": []}
    spec = {"pairs": [["fault", "control"]], "score_tolerance": 0, "latency_tolerance_seconds": 2}
    arms = {"baseline": arm(10), "candidate": arm(5)}
    if repeat_latency is not None:
        arms["baseline"]["repeat"] = arm(10)
        arms["candidate"]["repeat"] = arm(repeat_latency)
    assert evaluation.assess_ablation(spec, arms, [])["eligible"] is eligible
    missing = evaluation.assess_ablation(spec, arms, [{"section": "Evidence"}])
    assert not missing["eligible"] and not missing["complete"]
    assert missing["units"][0]["verdict"] == "inconclusive"


@pytest.mark.parametrize("latency,valid", [
    (0.0, True), (0, True), (0.015, True),
    (-0.001, False), (float("nan"), False), (float("inf"), False), (False, False), (None, False),
])
def test_case_measurement_accepts_subtick_zero_latency_and_rejects_invalid_timing(latency, valid):
    from ergora.improvement import evaluation

    deployment = {"model_revision": "model-1", "reasoning_mode": "fixed", "effort": "high"}
    observation = {
        "status": "completed",
        "leaves": {
            "root/produce": {**deployment, "prompt_bytes": 120, "tokens": 10, "result": {"summary": "preserve"}},
            "root/review": {**deployment, "prompt_bytes": 140, "tokens": 10, "result": {"decision": "approve"}},
        },
        "outputs": {"answer": {"summary": "preserve"}},
    }
    case = {"id": "case-1", "split": "train", "required": {}, "quality": {"answer": {"summary": "preserve"}}}
    graph = ({"root/produce": {}, "root/review": {}}, {"root/review"}, {}, "root/produce")
    limits = {**deployment, "max_prompt_bytes": 16_384, "max_leaf_tokens": 100}
    if valid:
        row = evaluation._case_measurement(observation, case, graph, limits, latency)
        assert row["latency"] == latency and row["score"] == 1.0
    else:
        with pytest.raises(ValueError, match="Incomplete graph cost, prompt or timing records"):
            evaluation._case_measurement(observation, case, graph, limits, latency)


def _terminal_review(base, monkeypatch, *, failed, owner=False, distill=False, excerpts=True, process_exit=False, metered=True):
    import os
    import subprocess
    import sys

    from fixtures.workflow_support import definition, imported, leaf

    from ergora.autopilot.coordination import engine
    from ergora.configuration import projects

    state, reviewer, workspace = base
    repo = workspace / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "input").write_text("original\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "input"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=user@example.org",
                    "commit", "-qm", "Input"], check=True)
    projects.create(state, "demo", repo)
    doc = definition("review-evidence", [leaf("review", reviewer)])
    root = imported(base, doc)
    program = workspace / "codex"
    program.write_text(
        f"#!{sys.executable}\nimport json, pathlib, sys\n"
        "task = sys.stdin.read()\n"
        f"if {metered!r}: " "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':300,'output_tokens':40}}))\n"
        f"fail = {failed!r} and '(round 2/2)' in task\n"
        f"if fail and {process_exit!r}: sys.exit(2)\n"
        "result = {} if fail else {'summary':'Checked', 'decision':'approve', 'artifacts':{'response':'Evidence'}}\n"
        "pathlib.Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text(json.dumps(result))\n"
    )
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(workspace) + os.pathsep + os.environ["PATH"])
    config = {"project": "demo", "workflow": doc["id"], "mode": "text-only", "goal": "Review the input", "budget": {"max_rounds": 2},
              "inputs": {"source_excerpts": [{"path": "input", "start_line": 1, "end_line": 1}]},
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"}}
    if not excerpts:
        del config["inputs"]
    config["distill_lessons"] = distill
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(owner_receipts=owner))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    def decide(run, action):
        opts = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"], note="Recheck the input")
        return engine.decide_run(state, run["run_id"], action, opts)
    run = decide(run, "revise")
    if not failed:
        run = decide(run, "approve")
    assert run["status"] == ("failed" if failed else "completed"), run.get("stop_reason")
    return state, run, root["digest"]


@pytest.mark.skipif(os.name == "nt", reason="Executable provider fixture")
@pytest.mark.parametrize(("failed", "owner"), [(True, False), (False, False),
                         pytest.param(True, True, marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux owner receipts"))])
def test_terminal_lesson_reader_reopens_original_rounds_and_native_attempts(base, monkeypatch, failed, owner):
    import json

    from ergora.autopilot.coordination import observer_input
    from ergora.improvement import lessons

    state, run, snapshot = _terminal_review(base, monkeypatch, failed=failed, owner=owner)
    ident = run["run_id"]
    def read():
        return observer_input.lesson_evidence(state, "demo", ident, snapshot)
    result = read()
    assert result["verified"] and result["metered_tokens"] == 680, result
    assert result["terminal_status"] == run["status"] and result["repo_scope"]["commit"] == run["initial_context"]["source_excerpts"][0]["source_commit"]
    assert not observer_input.lesson_evidence(state, "demo", ident, "0" * 64)["verified"]
    with pytest.raises(ValueError, match="settled completed|Source excerpts"):
        observer_input.read(state, "demo", ident, snapshot)
    legacy = dict(run["initial_context"])
    del legacy["repo_scope"]
    root = {"id": run["config"]["workflow"], "version": "1.0.0"}
    import shutil
    from pathlib import Path

    project = state.project("demo")
    excerpt = observer_input._lesson_scope(state, {**run, "initial_context": legacy}, root)
    packet = {"review_packet": {"repository": {"head": excerpt["commit"], "id": "packet-label"}}}
    assert observer_input._lesson_scope(state, {**run, "initial_context": packet}, root) == excerpt
    admitted_excerpt = _sources.admission_repo_scope(project, run["config"], legacy, root, [])
    admitted_packet = _sources.admission_repo_scope(project, run["config"], packet, root, [])
    assert admitted_excerpt == admitted_packet == excerpt
    relocated = Path(project["repo"]).parent / "relocated-repo"
    if not relocated.exists():
        shutil.copytree(project["repo"], relocated)
    assert _sources.admission_repo_scope({**project, "repo": str(relocated)}, run["config"], legacy, root, []) == excerpt
    if failed:
        import hashlib

        signal, = result["signals"]
        sidecar = state.root / signal["source"]["uri"]
        raw = sidecar.read_bytes()
        assert signal["source"]["revision"] == hashlib.sha256(raw).hexdigest() == result["evidence_sha256"]
        assert signal["error_sha256"] == hashlib.sha256(json.loads(raw)["terminal_error"].encode()).hexdigest()
        assert lessons.distill_lessons(state, result, recheck=read)["status"] == "recorded"
        sidecar.write_bytes(raw + b" ")
        assert not read()["verified"]
        sidecar.write_bytes(raw)
    else:
        assert result["signals"] == [] and lessons.distill_lessons(state, result, recheck=read)["status"] == "no-new-lesson"
    archive, = (state.root / "autopilot" / "runs" / ident / "rounds").glob("*.json")
    archive.write_bytes(archive.read_bytes() + b" ")
    assert not read()["verified"]


def test_benchmark_lesson_requires_an_official_comparative_win_or_measured_falsification():
    from ergora.autopilot.coordination import observer_input

    rule = {"metric": "rate", "benchmark": {"parity_oracle_sha256": "e" * 64}}
    previous = {"current_best": {"candidate": "a" * 64}}
    plain = {"current_best": {"candidate": "b" * 64}, "reason": "improved", "experiment_cards": [], "falsified_constraints": []}
    assert observer_input._benchmark_signal(plain, previous, rule) is None
    strict = {**plain, "authority": "official", "parity_receipt_sha256": "e" * 64,
              "paired_bootstrap": {"comparison_ref": "a" * 64, "ci_low": .02, "ci_high": .04, "point_effect": .03,
                                   "min_relative_improvement": .01}}
    win = observer_input._benchmark_signal(strict, previous, rule)
    assert win is not None
    assert win["comparator"] == "a" * 64 and win["effect"] == .03 and win["ci"] == [.02, .04] and win["parity"] == "verified"
    for reason in ("seed", "tie", "no_material_improvement"):
        assert observer_input._benchmark_signal({**strict, "reason": reason}, previous, rule) is None
    assert observer_input._benchmark_signal({**strict, "authority": "exploratory"}, previous, rule) is None
    assert observer_input._benchmark_signal(strict, plain, rule) is None
    regression = {**plain, "reason": "regression",
                  "experiment_cards": [{"id": "trial", "baseline_ref": "a" * 64, "candidate_delta": "b" * 64}],
                  "falsified_constraints": [{"card_id": "trial", "observed_metric": {"rate": 8}, "stop_reason": "regression"}]}
    constraint = observer_input._benchmark_signal(regression, previous, rule)
    assert constraint is not None
    assert constraint["category"] == "falsified_constraints" and "rate=8" in constraint["observation"]


def test_observer_authenticates_combined_task_scope_above_inline_limit(tmp_path):
    import base64
    import hashlib
    import json

    import ergora.agents.mcp.audit as mcp_audit
    from ergora.evidence import mcp_cleanup
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore
    from ergora.storage.state import State

    state = State(tmp_path / "state")
    runs = state.root / "runs"
    runs.mkdir(exist_ok=True)
    attempt, digest = "a" * 32, "f" * 64
    leaf = {"path": "root/review"}
    (tmp_path / "trace").write_bytes(b"sample")
    table = tmp_path / "blocks"
    handle = LocalReadOnlyArtifactStore().register(tmp_path, "trace", media_type="text/plain", block_table_dir=table,
                                                 provenance={"note": "v" * 220_000})
    scope = {"schema_version": 1, "kind": "task-mcp-scope", "run_id": attempt, "input_digest": digest,
             "instance": leaf["path"], "files": {}, "tools": ["list", "query", "read"],
             "external_artifacts": {"trace": {"handle": handle, "grant_root": str(tmp_path), "block_table_dir": str(table)}}}
    files = scope["files"]
    raw = b"x" * 5_000_000
    sha = hashlib.sha256(raw).hexdigest()
    source = {"instance": "root/" + "p" * 995, "definition": {"kind": "agent", "id": "review", "version": "1", "digest": digest},
              "resource_id": "input", "path": "input", "uri": "input"}
    for uri in ("first", "second"):
        files[uri] = {"content_base64": base64.b64encode(raw).decode(), "size": len(raw), "sha256": sha, "sources": [{**source, "uri": uri}]}
    for n in range(60):
        uri = f"part-{n:02d}"
        files[uri] = {"content_base64": "", "size": 0, "sha256": hashlib.sha256(b"").hexdigest(),
                      "sources": [{**source, "uri": uri}] * 34}
    inventory = {uri: {k: v[k] for k in ("sha256", "size", "sources")} for uri, v in files.items()}
    path, audit = runs / (attempt + ".scope.json"), runs / (attempt + ".mcp-native.jsonl")
    def verify(doc, tools):
        encoded = json.dumps(doc, ensure_ascii=False, sort_keys=True).encode()
        sha = hashlib.sha256(encoded).hexdigest()
        path.write_bytes(encoded)
        def listed(names):
            return json.dumps({"scope_sha256": sha, "method": "tools/list", "success": True, "tools": names}) + "\n"
        audit.write_text(listed(doc["tools"]))
        native = {"scope": {"path": str(path), "sha256": sha},
                  "native": mcp_audit.native_receipt(audit.read_bytes(), audit, sha, expected_tools=doc["tools"])}
        audit.write_text(listed(tools))
        loaded = mcp_cleanup.read_scope(path, sha)
        assert loaded["run_id"] == attempt and loaded["input_digest"] == digest and loaded["instance"] == leaf["path"]
        assert {uri: {k: entry[k] for k in ("size", "sha256", "sources")} for uri, entry in loaded["files"].items()} == inventory
        verified = mcp_audit.verify_native(audit, sha, expected_tools=loaded["tools"])
        assert verified == native["native"]
    assert 16_000_000 < len(json.dumps(scope).encode()) < 16_262_144
    verify(scope, scope["tools"])
    files.clear()
    inventory.clear()
    with pytest.raises(ValueError, match="tools/list"):
        verify(scope, ["list", "read"])
    scope.pop("external_artifacts")
    scope["tools"] = ["list", "read"]
    verify(scope, scope["tools"])
    with pytest.raises(ValueError, match="tools/list"):
        verify(scope, ["list", "query", "read"])


@pytest.mark.parametrize("strict", [False, True], ids=["regression", "strict-win"])
def test_distill_completed_benchmark_from_original_job_and_review(base, monkeypatch, strict):
    import hashlib
    import json
    import subprocess
    from pathlib import Path

    from fixtures.autopilot_support import install_benchmark

    from ergora.agents.backend_adapters.codex import CodexBackend
    from ergora.autopilot.coordination import engine, observer_input
    from ergora.configuration import projects
    from ergora.definitions import workflows
    from ergora.improvement import lessons

    state, _, workspace = base
    repo = workspace / "project"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    driver = repo / "measure.py"
    driver.write_text('import json, sys\np = json.loads(sys.argv[-1])\n'
                      'print(json.dumps({"parameters": p, "disposition": "measured", "quality_passed": True, '
                      '"window_sha256": "d"*64, "paired_samples": [[100, 100 if p["candidate"] == p["baseline"] else 80]]}))\n')
    if strict:
        driver.write_text("import json, sys\np = json.loads(sys.argv[-1])\n"
                          "pairs = [[100, 110 if p['candidate'] != p['baseline'] else 100]] * 8\n"
                          "print(json.dumps(dict(parameters=p, paired_samples=pairs, quality_passed=True, "
                          "disposition='measured', profiled=False, interleaved=True, block_ids=list(range(8)), "
                          "window_sha256='d'*64)))\n")
    subprocess.run(["git", "-C", str(repo), "add", "measure.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=user@example.org",
                    "commit", "-qm", "Measurement"], check=True)
    projects.create(state, "demo", repo)
    def command(self, request):
        score = 100 if "(round 1/2)" in request.prompt else (110 if strict else 80)
        response: dict = {"candidate": "b" * 64}
        doc = {"summary": "Measured", "artifacts": {}}
        if "Target Leaf: root/review" in request.prompt:
            response["metrics"] = {"rate": score}
            doc["decision"] = "approve"
        doc["artifacts"]["response"] = json.dumps(response)
        program = ("import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read()); "
                   """print('{"type":"turn.completed","usage":{"input_tokens":100,"output_tokens":10}}')""")
        return [sys.executable, "-c", program, str(request.protocol / "result.json")], json.dumps(doc)
    monkeypatch.setattr(CodexBackend, "command", command)
    grant = {"capability": "job.local", "request": {"command": [sys.executable, str(driver)], "timeout_seconds": 60},
             "driver_arg": 1, "driver_sha256": hashlib.sha256(driver.read_bytes()).hexdigest(), "seed": "a" * 64,
             "candidates": ["a" * 64, "b" * 64], "baseline": "a" * 64, "workload": "c" * 64, "oracle": "d" * 64,
             "constraints": {"devices": "one"}, "unit": "samples"}
    if strict:
        grant["min_relative_improvement"] = .01
        grant["request"].update(executable_sha256=hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
                                isolation="isolated_env", trusted_host_command=True)
    config = {"project": "demo", "workflow": install_benchmark(state, workspace)["id"], "mode": "text-only", "goal": "Compare paired samples",
              "auto_accept": True, "budget": {"max_rounds": 2},
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "max",
                          "allow_provider_switch": True, "backend_reason": "Offline benchmark fixture"},
              "inputs": {"source_excerpts": [{"path": "measure.py", "start_line": 1, "end_line": 1}]},
              "loop": {"benchmark": grant, "metric": "rate", "comparison": "at_least", "target": 200,
                       "feedback_node": "root/review"}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    assert run["status"] == "awaiting_acceptance" and run["loop_stop_reason"] == "max_rounds"
    run = engine.decide_run(state, run["run_id"], "approve",
                            engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]))
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    snapshot = workflows.inspect_manifest(directory / "manifest")["manifest"]["root"]["digest"]
    def read():
        return observer_input.lesson_evidence(state, "demo", run["run_id"], snapshot)
    evidence = read()
    assert evidence["verified"], evidence
    signal, = evidence["signals"]
    if strict:
        assert signal["category"] == "verified_win" and signal["ci"] == [.1, .1]
    else:
        assert signal["category"] == "falsified_constraints" and "rate=80" in signal["observation"]
    saved = lessons.distill_lessons(state, evidence, recheck=read, send=lambda _: pytest.fail("fully specified measurement"))
    assert saved["card"]["source"]["revision"] == run["benchmark_sha256"]
    source = directory / "benchmark" / "round-2.json"
    verdict = json.loads(source.read_bytes())
    if strict:
        job = next(node["tool_attempt"] for node in run["node_states"].values() if "tool_attempt" in node)
        (Path(job["input_dir"]) / "terminal.json").unlink()
        assert not read()["verified"]
        return
    verdict["falsified_constraints"][0]["observed_metric"] = {"rate": 20}
    source.write_text(json.dumps(verdict))
    assert not read()["verified"]


def _eligible_lessons(state, run):
    from ergora.improvement import lessons

    return lessons.recall_lessons(state, run["project"], repo_scope=run["initial_context"]["repo_scope"],
                                  backends=frozenset(route["tool"] for route in run["admission"]["routes"]))


@pytest.mark.skipif(os.name == "nt", reason="Executable provider fixture")
@pytest.mark.parametrize("configured", [False, True])
def test_engine_distills_terminal_failure_without_attaching_it_to_blind_review(base, monkeypatch, configured):
    from ergora.autopilot.coordination import engine
    from ergora.improvement import lessons

    state, run, _ = _terminal_review(base, monkeypatch, failed=True, distill=configured)
    def no_send(_):
        pytest.fail("A verified failure needs no synthesis")

    assert "recalled_lessons" not in run["initial_context"]
    if not configured:
        assert engine.distill_terminal_lessons(state, run["run_id"], send=no_send)["status"] == "recorded"
    assert engine.distill_terminal_lessons(state, run["run_id"], send=no_send)["status"] == "no-new-lesson"
    next_run = engine.start_run(state, raw_config=run["config"], options=engine.StartOptions(auto_advance=False))
    recalled = _eligible_lessons(state, next_run)
    assert recalled["handles"] and "recalled_lessons" not in next_run["initial_context"]
    prefix = _task_context.shared_task_prefix(next_run, "root/review")
    assert lessons.HEADER.encode() not in prefix and recalled["text"].encode() not in prefix


@pytest.mark.skipif(os.name == "nt", reason="Executable provider fixture")
def test_same_round_retry_meters_both_failures_and_distills_only_current_receipt(base, monkeypatch):
    from ergora.autopilot.coordination import engine, observer_input
    from ergora.improvement import lessons

    state, run, snapshot = _terminal_review(base, monkeypatch, failed=True, excerpts=False)
    def read():
        return observer_input.lesson_evidence(state, "demo", run["run_id"], snapshot)
    stale = read()
    retried = engine.retry_failed_run(state, run["run_id"])
    assert retried["status"] == "failed"
    live = read()
    assert live["verified"] and live["metered_tokens"] == 1020
    signal, = live["signals"]
    assert signal["attempt"] == retried["node_states"]["root/review"]["last_run_id"] != stale["signals"][0]["attempt"]
    assert lessons.distill_lessons(state, stale, recheck=read)["status"] == "no-new-lesson"
    assert lessons.distill_lessons(state, live, recheck=read)["card"]["source"] == signal["source"]
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    events = persistence.events(directory)
    changed = [{**ev, "event": "unconfirmed_retry"} if ev["event"] == "failed_leaves_retried" else ev for ev in events]
    assert events != changed
    persistence.replace_events(directory, changed)
    assert not read()["verified"]
    persistence.replace_events(directory, events)
    prior = state.root / stale["signals"][0]["source"]["uri"]
    original = prior.read_bytes()
    prior.write_bytes(original + b" ")
    assert not read()["verified"]
    prior.write_bytes(original)

    provider = base[2] / "codex"
    provider.write_text(provider.read_text().replace("fail = True", "fail = False"))
    review = engine.retry_failed_run(state, run["run_id"])
    engine.decide_run(state, run["run_id"], "approve",
                      engine.DecisionOptions(expected_decision_id=review["pending_decision"]["decision_id"]))
    completed = read()
    assert completed["terminal_status"] == "completed" and completed["signals"] == []
    assert completed["verified"] and completed["metered_tokens"] == 1360
    observed = observer_input.read(state, "demo", run["run_id"], snapshot)
    assert observed["tokens"] == 1360 and len(observed["attempts"]) == 2
    prior.write_bytes(original + b" ")
    with pytest.raises(ValueError):
        observer_input.read(state, "demo", run["run_id"], snapshot)


@pytest.mark.skipif(sys.platform != "linux", reason="Native Task MCP requires Linux")
def test_restricted_observer_rejects_changed_artifact_and_issued_tool_list(base, monkeypatch, source_task_mcp):
    import asyncio
    import json
    import subprocess
    from pathlib import Path

    from fixtures.workflow_support import definition, grant, imported, leaf

    import ergora.agents.mcp.server as mcp
    from ergora.agents import run_inspection, runs
    from ergora.agents.attempts import invocation
    from ergora.autopilot.coordination import observer_input
    from ergora.configuration import projects
    from ergora.definitions import workflows
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore

    pytest.importorskip("mcp")
    state, reviewer, workspace = base
    repo = workspace / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    projects.create(state, "demo", repo)
    imported(base, definition("test-scope", [leaf("review", reviewer)]))
    source = workspace / "input"
    workflows.prepare_input(state.root, "test-scope", "1.0.0", "root/review", grant(), b"Read the source.", source, 30000)
    artifact = workspace / "trace"
    artifact.write_bytes(b"sample")
    tables = workspace / "blocks"
    handle = LocalReadOnlyArtifactStore().register(workspace, "trace", media_type="text/plain", block_table_dir=tables, provenance={})
    grants = {"trace": {"handle": handle, "grant_root": str(workspace), "block_table_dir": str(tables)}}

    def invoke(*args, task_mcp, **kwargs):
        asyncio.run(mcp.probe(task_mcp, workspace / "client.stderr"))
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(invocation, "invoke", invoke)
    run = runs.run_input(state, "demo", source, mode="task-mcp", external_artifacts=grants)
    assert run["status"] == "succeeded", run.get("error")
    observed = run_inspection.inspect_run(state, "demo", run["id"])
    instance = next(i for i in observed["input"]["composition"]["instances"] if i["path"] == "root/review")
    def verify():
        return observer_input._resources(state, observed, instance, run["id"], "task-mcp")
    assert verify()
    artifact.write_bytes(b"edited")
    with pytest.raises(ValueError, match="changed|digest"):
        verify()
    artifact.write_bytes(b"sample")
    audit = Path(run["task_mcp"]["native"]["receipt"])
    events = [json.loads(line) for line in audit.read_bytes().splitlines()]
    for event in events:
        if event.get("method") == "tools/list":
            event["tools"] = ["list", "read"]
    audit.write_bytes(b"".join(json.dumps(event).encode() + b"\n" for event in events))
    with pytest.raises(ValueError, match="tools/list"):
        verify()


@pytest.mark.skipif(os.name == "nt", reason="Executable provider fixture")
@pytest.mark.parametrize("boundary", ["deterministic-insert", "reservation", "synthesized-insert"])
def test_retry_committed_after_recheck_fences_lesson_writes(base, monkeypatch, boundary):
    import json

    from ergora.autopilot.coordination import engine, observer_input
    from ergora.improvement import memory
    from ergora.improvement.rsi_policy import ObserverBudget

    ambiguous = boundary != "deterministic-insert"
    state, run, _ = _terminal_review(base, monkeypatch, failed=True, process_exit=ambiguous)
    read = observer_input.lesson_evidence
    checks, requests = [], []
    budget = ObserverBudget.from_task(600, 100, 1, 1)

    def read_then_retry(*args):
        result = read(*args)
        assert result["signals"][0]["ambiguous"] is ambiguous
        checks.append(result["fencing_epoch"])
        if len(checks) == (3 if boundary == "synthesized-insert" else 2):
            retried = engine.retry_failed_run(state, run["run_id"])
            assert retried["status"] == "failed" and retried["fencing_epoch"] != result["fencing_epoch"]
        return result

    def send(request):
        with state.transaction(timeout=0):
            requests.append(request)
        return {"tokens": 5, "response": {"evidence_sha256": request["evidence_sha256"], "selected_fact": "failure_signature"}}

    monkeypatch.setattr(observer_input, "lesson_evidence", read_then_retry)
    assert engine.distill_terminal_lessons(state, run["run_id"], budget=budget, send=send) == {"status": "no-new-lesson", "reason": "snapshot-drift"}
    assert not memory.list_active_local(state, "demo")
    markers = list(state.root.rglob("lesson-*.json"))
    if boundary == "synthesized-insert":
        assert len(requests) == len(markers) == 1 and budget.tokens == 95
        assert json.loads(markers[0].read_bytes())["status"] == "settled"
    else:
        assert not requests and not markers and budget.tokens == 100


def _provider_review(monkeypatch, *, failed, response="Reviewed"):
    import json

    from ergora.agents.backend_adapters.codex import CodexBackend

    def command(self, request):
        program = ("import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read()); "
                   """print('{"type":"turn.completed","usage":{"input_tokens":100,"output_tokens":10}}')""")
        result = json.dumps({} if failed else {"summary": "Checked", "decision": "approve", "artifacts": {"response": response}})
        return [sys.executable, "-c", program, str(request.protocol / "result.json")], result

    monkeypatch.setattr(CodexBackend, "command", command)


@pytest.mark.parametrize("failed", [True, False])
def test_observer_verifies_hotspot_sibling_with_native_leaf_receipt(base, monkeypatch, failed):
    from fixtures.review_support import make_packet_source
    from fixtures.workflow_support import definition, imported, leaf

    from ergora.autopilot.coordination import engine, observer_input
    from ergora.configuration import projects
    from ergora.review import packets

    state, reviewer, workspace = base
    repo, _, options = make_packet_source(workspace)
    projects.create(state, "demo", repo)
    packet = workspace / "packet"
    packets.prepare(repo, destination=packet, **options)
    review = {**leaf("review", reviewer), "depends_on": ["scan"]}
    doc = definition("packet-review", [{"id": "scan", "operation": "tool", "capability": "review.hotspots",
                      "depends_on": [], "inputs": {"request": {"input": "request"}}}, review])
    doc["inputs"].append("request")
    root = imported(base, doc)
    _provider_review(monkeypatch, failed=failed)
    config = {"project": "demo", "workflow": doc["id"], "mode": "text-only", "goal": "Review the packet",
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(review_packet=packet))
    ident = run["run_id"]
    if not failed:
        run = engine.decide_run(state, ident, "approve", engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]))
        general = observer_input.read(state, "demo", ident, root["digest"])
        assert general["tokens"] == 110 and len(general["attempts"]) == 2
    assert run["status"] == ("failed" if failed else "completed")
    def evidence():
        return observer_input.lesson_evidence(state, "demo", ident, root["digest"])
    verified = evidence()
    assert verified["verified"] and verified["metered_tokens"] == 110
    assert bool(verified["signals"]) is failed
    operation = run["node_states"]["root/scan"]["last_run_id"]
    (state.root / "review-hotspots" / operation / "process" / "stdout.txt").write_bytes(b"changed")
    assert not evidence()["verified"]


def test_mixed_backend_recall_matches_routes_but_stays_out_of_both_reviewers(base, monkeypatch):
    from fixtures.review_support import make_packet_source
    from fixtures.workflow_support import definition, imported, leaf

    from ergora.autopilot.coordination import engine
    from ergora.configuration import projects
    from ergora.improvement import lessons, memory

    state, reviewer, workspace = base
    repo, _, _ = make_packet_source(workspace)
    projects.create(state, "demo", repo)
    doc = definition("mixed-review", [leaf("first", reviewer), {**leaf("second", reviewer), "depends_on": ["first"]}])
    imported(base, doc)
    config = {"project": "demo", "workflow": doc["id"], "mode": "text-only", "goal": "Review the input",
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high",
                          "allow_provider_switch": True, "backend_reason": "Independent review",
                          "node_overrides": {"root/second": {"backend": "claude-code", "model": "claude-opus-4-6"}}}}
    _provider_review(monkeypatch, failed=True)
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "failed"
    scope = run["initial_context"]["repo_scope"]
    assert "backend" not in scope["applicability"]
    recorded = engine.distill_terminal_lessons(state, run["run_id"])["card"]
    failure = memory.lesson_from_markdown(recorded["text"], recorded["source"])
    assert failure is not None
    assert failure["repo_scope"]["applicability"]["backend"] == "codex"
    common = {**failure, "repo_scope": scope, "evidence_sha256": "d" * 64, "statement": "Shared observation."}
    memory.record_lesson_card(state, "demo", common, {"uri": "runs/common", "revision": common["evidence_sha256"]})
    rerun = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    recalled = _eligible_lessons(state, rerun)
    assert "recalled_lessons" not in rerun["initial_context"]
    codex, claude = (lessons.text_for_backend(recalled, backend) for backend in ("codex", "claude-code"))
    assert common["statement"] in codex and common["statement"] in claude
    assert failure["statement"] in codex and failure["statement"] not in claude
    for reader in rerun["leaves"]:
        task = _tasks.build_leaf_task(rerun, reader).content
        assert common["statement"].encode() not in task and failure["statement"].encode() not in task


@pytest.mark.parametrize("upstream", [False, True], ids=["initial", "with-upstream"])
def test_blind_review_excludes_frozen_advice_at_exact_compiled_prompt_limit(base, monkeypatch, upstream):
    from datetime import UTC, datetime

    from fixtures.review_support import make_packet_source
    from fixtures.workflow_support import definition, imported, leaf

    from ergora.agents import run_inspection
    from ergora.autopilot.coordination import engine
    from ergora.configuration import projects
    from ergora.improvement import memory

    state, reviewer, workspace = base
    repo, _, _ = make_packet_source(workspace)
    projects.create(state, "demo", repo)
    nodes = [leaf("first", reviewer)]
    if upstream:
        nodes.append({**leaf("second", reviewer), "depends_on": ["first"]})
    doc = definition("prompt-capacity", nodes)
    imported(base, doc)
    _provider_review(monkeypatch, failed=False, response="evidence " * 256)
    config = {"project": "demo", "workflow": doc["id"], "mode": "text-only", "goal": "Review source. " * 100,
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"}}
    baseline = engine.start_run(state, raw_config=config)
    assert baseline["status"] == "awaiting_acceptance"
    limit = max(node["prompt_bytes"] for node in baseline["node_states"].values())
    source = {"uri": "runs/original", "revision": "d" * 64}
    card = {"category": "failure_signature", "repo_scope": baseline["initial_context"]["repo_scope"],
            "run_id": "original", "statement": "Optional advice.", "terminal_at": datetime.now(UTC).isoformat(),
            "evidence_sha256": source["revision"]}
    memory.record_lesson_card(state, "demo", card, source)
    exact = engine.start_run(state, raw_config={**config, "budget": {"max_prompt_bytes": limit}})
    assert exact["status"] == "awaiting_acceptance"
    prompts = [run_inspection.inspect_run(state, "demo", node["last_run_id"])["input"]["prompt"] for node in exact["node_states"].values()]
    assert card["statement"] in _eligible_lessons(state, exact)["text"]
    assert "recalled_lessons" not in exact["initial_context"]
    assert all(card["statement"] not in prompt for prompt in prompts)
    assert len(prompts[-1].encode()) == limit
    if upstream:
        assert "evidence " * 256 in prompts[-1]
    engine.decide_run(state, exact["run_id"], "approve", engine.DecisionOptions(expected_decision_id=exact["pending_decision"]["decision_id"]))
    assert handoff.export_execution_handoff(state, exact["run_id"], kind="development-work")


def test_observer_budget_remaining_never_exceeds_wall_cap_from_float_rounding(monkeypatch):
    from ergora.improvement import rsi_policy

    # On coarse monotonic clocks (e.g. Windows), (4000.1 + 120.0) - 4000.1 rounds above 120.0.
    monkeypatch.setattr(rsi_policy.time, "monotonic", lambda: 4000.1)
    budget = rsi_policy.ObserverBudget.from_task(600, 1000, 0.2, 0.1)
    assert budget.remaining() == 120.0
    assert budget.reserve(50).remaining() == 120.0


@pytest.mark.skipif(os.name == "nt", reason="Executable provider fixture")
def test_timed_out_run_distills_deterministic_lesson_outside_blind_admission(base, monkeypatch):
    from ergora.autopilot.coordination import engine, observer_input
    from ergora.improvement import lessons, memory

    state, _, workspace = base
    state_init, prev_run, snapshot = _terminal_review(base, monkeypatch, failed=False, distill=False)
    assert state_init is state
    provider = workspace / "codex"
    provider.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(10)\n", encoding="utf-8")
    provider.chmod(0o755)
    config = {
        **prev_run["config"],
        "goal": "Distill a real inactivity timeout without LLM spend",
        "distill_lessons": True,
        "budget": {"wall_seconds": 30, "inactivity_timeout_seconds": 1, "max_rounds": 1},
    }
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "failed"
    assert run["node_states"]["root/review"]["timeout_reason"] == "inactivity"

    evidence = observer_input.lesson_evidence(state, "demo", run["run_id"], snapshot)
    assert evidence["verified"] is True, evidence
    assert evidence["metered_tokens"] is None
    signal, = evidence["signals"]
    assert signal["category"] == "failure_signature"
    assert signal["ambiguous"] is False
    assert signal["signature"] == "timed_out_before_first_event/inactivity"

    # Auto-distillation already recorded the deterministic lesson with zero LLM calls; repeat is a no-op.
    assert engine.distill_terminal_lessons(
        state, run["run_id"], send=lambda _: pytest.fail("timeout distillation must not call LLM")
    ) == {"status": "no-new-lesson", "reason": "duplicate"}
    active = memory.list_active_local(state, "demo")
    assert len(active) == 1
    card = memory.lesson_from_markdown(active[0]["text"], active[0]["source"])
    assert card is not None
    assert card["error_signature"] == "timed_out_before_first_event/inactivity"

    # The timeout lesson matches this scope but the read-only run never receives it.
    next_run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    recalled = _eligible_lessons(state, next_run)
    assert recalled["handles"] and "recalled_lessons" not in next_run["initial_context"]
    assert card["statement"] in recalled["text"]
    assert card["statement"].encode() not in _task_context.shared_task_prefix(next_run, "root/review")

    # Tampering the recorded timeout diagnostic or forging timeout_reason across timeout_sources fails closed.
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    events = persistence.events(directory)
    raw = json.dumps(events)
    assert "inactivity timeout" in raw
    persistence.replace_events(directory, json.loads(raw.replace("inactivity timeout", "fabricated timeout", 1)))
    assert observer_input.lesson_evidence(state, "demo", run["run_id"], snapshot)["verified"] is False
    persistence.replace_events(directory, events)
    assert lessons.select_lesson_signal(None) == {"status": "no-new-lesson", "reason": "insufficient-evidence"}  # type: ignore[arg-type]

    # On-disk telemetry.json tamper fails closed through runs.inspect_run() -> lesson_evidence().
    attempt_id = run["node_states"]["root/review"]["last_run_id"]
    telemetry_path = state.root / "runs" / f"{attempt_id}.protocol" / "telemetry.json"
    raw_telemetry = telemetry_path.read_bytes()
    telemetry_path.write_bytes(raw_telemetry.replace(b"timeout_inactivity", b"timeout_wall", 1))
    assert observer_input.lesson_evidence(state, "demo", run["run_id"], snapshot)["verified"] is False
    telemetry_path.write_bytes(raw_telemetry)
    assert observer_input.lesson_evidence(state, "demo", run["run_id"], snapshot)["verified"] is True

    # End-to-end 0-token empty-stdout process_exit failure: default distill spends 0 tokens and skips,
    # while opt-in synthesis records the verified lesson with metered_tokens == 0.
    crash_provider = workspace / "codex"
    crash_provider.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('boom\\n')\nsys.exit(7)\n", encoding="utf-8")
    crash_provider.chmod(0o755)
    crash_run = engine.start_run(
        state,
        raw_config={**config, "goal": "Distill a zero-token empty-stdout process_exit", "distill_lessons": False},
    )
    assert crash_run["status"] == "failed"
    crash_ev = observer_input.lesson_evidence(state, "demo", crash_run["run_id"], snapshot)
    assert crash_ev["verified"] is True and crash_ev["metered_tokens"] is None, crash_ev
    assert crash_ev["signals"][0]["ambiguous"] is True
    assert crash_ev["signals"][0]["signature"].endswith("/process_exit")
    assert engine.distill_terminal_lessons(state, crash_run["run_id"]) == {"status": "no-new-lesson", "reason": "synthesis-required"}


def test_zero_token_telemetry_eligibility_and_distill_budget_cross_platform(tmp_path):
    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.autopilot.coordination import engine, observer_input
    from ergora.improvement import lessons

    attempt_id = "attempt-zero-token-1"

    # Timed-out sealed empty-stdout or observed partial telemetry yields 0; unhashed/over_capacity/corrupt fail closed.
    base_timeout = {
        "run": {"status": "timed_out", "timeout_reason": "inactivity", "binding": {"tool": "antigravity-cli"}},
        "telemetry": {
            "available": False,
            "attempt_id": attempt_id,
            "source": "antigravity-cli",
            "termination_reason": "timeout_inactivity",
            "source_artifact": "stdout.txt",
            "source_sha256": observer_input._EMPTY_SHA256,
            "evidence_state": "invalid",
            "total_tokens": None,
        },
    }
    # Launched providers without authoritative metering MUST return unknown (None), never fabricated 0.
    assert observer_input._attempt_tokens(base_timeout["telemetry"]) is None
    metered = {**base_timeout["telemetry"], "available": True, "evidence_state": "observed",
               "source_sha256": "a" * 64, "total_tokens": 0}
    assert observer_input._attempt_tokens(metered) is None
    assert observer_input._attempt_tokens({**metered, "normalized_tokens": {"normalized_total": 0}}) == 0
    for bad_fields in (
        {"evidence_state": "invalid", "source_sha256": "a" * 64},
        {"evidence_state": "over_capacity", "source_sha256": None},
        {"evidence_state": "missing", "source_sha256": None},
        {"evidence_state": "unsupported", "source_artifact": None, "source_sha256": None},
        {"source_artifact": "native-result.json"},
        {"available": False, "state": "mismatch", "error": "Adapter telemetry differs"},
    ):
        bad_tel = bad_fields if "error" in bad_fields else {**base_timeout["telemetry"], **bad_fields}
        assert observer_input._attempt_tokens(bad_tel) is None

    # Failed empty stdout.txt without authoritative metering yields None (unknown), never fabricated 0.
    base_failed = {
        "run": {"status": "failed", "binding": {"tool": "antigravity-cli"}},
        "telemetry": {
            "available": False,
            "attempt_id": attempt_id,
            "source": "antigravity-cli",
            "termination_reason": "failed",
            "source_artifact": "stdout.txt",
            "source_sha256": observer_input._EMPTY_SHA256,
            "evidence_state": "invalid",
            "total_tokens": None,
        },
    }
    assert observer_input._attempt_tokens(base_failed["telemetry"]) is None
    for bad_fields in (
        {"source_sha256": "a" * 64},
        {"source_artifact": "native-result.json"},
        {"evidence_state": "over_capacity", "source_sha256": None},
    ):
        assert observer_input._attempt_tokens({**base_failed["telemetry"], **bad_fields}) is None

    # AntigravityBackend.provider_metrics observes empty/partial valid JSONL while rejecting corrupt JSON.
    assert AntigravityBackend.provider_metrics(b"").total_tokens is None
    partial = b'{"event":"init","conversation_id":"c1","init":{"model":"gemini-4-neon-high"}}\n{"event":"step_update","step_update":{"step_index":0}}\n'
    assert AntigravityBackend.provider_metrics(partial).observed_model_id == "gemini-4-neon-high"
    with pytest.raises(ValueError):
        AntigravityBackend.provider_metrics(b'{"event":"init"\nnot-json\n')

    # Single-source zero-token eligibility covers timeout & ambiguous process_exit only.
    assert lessons.allows_zero_token_failure(
        "failed", [{"category": "failure_signature", "ambiguous": False, "signature": "timed_out_before_first_event/inactivity"}]
    ) is True
    assert lessons.allows_zero_token_failure(
        "failed", [{"category": "failure_signature", "ambiguous": True, "signature": "startup_failed/process_exit"}]
    ) is True
    for status, sig in (
        ("completed", {"category": "failure_signature", "ambiguous": False, "signature": "timed_out_before_first_event/inactivity"}),
        ("failed", {"category": "failure_signature", "ambiguous": False, "signature": "timed_out_x/process_exit"}),
        ("failed", {"category": "failure_signature", "ambiguous": False, "signature": "startup_failed/process_exit"}),
        ("failed", {"category": "failure_signature", "ambiguous": True, "signature": "startup_failed/other"}),
        ("failed", {"category": "failure_signature", "signature": "timed_out_before_first_event/inactivity"}),
    ):
        assert lessons.allows_zero_token_failure(status, [sig]) is False

    budget = engine._default_distill_budget({"wall_seconds": 0.5, "metered_tokens": 0})
    assert budget.wall_cap == 180.0 and budget.tokens == 65_536


@pytest.mark.parametrize("effort,grant,wall,idle", [
    ("persistent", 300, 300, 300), ("persistent", 420, 300, 300),
    ("persistent", 93.5, 93.5, 93.5), ("high", 300, 300, 180),
])
def test_distillation_inactivity_respects_effort_and_effective_wall(monkeypatch, effort, grant, wall, idle):
    from types import SimpleNamespace

    from ergora.autopilot.coordination import engine

    def invoke(binding, role, prompt, cwd, output, timeout, schema, **options):
        assert binding["reasoning_effort"] == effort and role == "reviewer" and options["mode"] == "text-only"
        assert timeout == wall and options["deadline"] == 42 + wall and options["inactivity_timeout"] == idle
        output.mkdir()
        result = output / "result.json"
        result.write_text(json.dumps({"artifacts": {"response": json.dumps({"selected_fact": None})}}))
        return {"status": "succeeded", "result": str(result), "telemetry": {"total_tokens": 20}}

    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: 42))
    monkeypatch.setattr(engine.agent_invocation, "invoke", invoke)
    send = engine._build_distill_sender("codex", model="gpt-6.3-astra", effort=effort)
    assert send({"timeout_seconds": grant}) == {"tokens": 20, "response": {"selected_fact": None}}


@pytest.mark.skipif(os.name == "nt", reason="Executable provider fixture")
def test_distill_cli_opt_in_backend_synthesizes_ambiguous_process_exit(base, monkeypatch, capsys):
    import json

    from ergora.agents.attempts import invocation
    from ergora.autopilot.coordination import engine
    from ergora.improvement import memory
    from ergora.interfaces import cli

    state, _, _ = base
    state_init, run, _ = _terminal_review(base, monkeypatch, failed=True, process_exit=True, distill=False)
    assert state_init is state

    # Default CLI distill without --backend performs zero LLM calls on ambiguous process_exit.
    monkeypatch.setattr(invocation, "invoke", lambda *a, **kw: pytest.fail("default distill must not invoke backend"))
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "distill", run["run_id"]]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "no-new-lesson", "reason": "synthesis-required"}
    assert not memory.list_active_local(state, "demo")

    # --model without --backend fails fast.
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "distill", run["run_id"], "--model", "gpt-6.2-sol"]) != 0
    assert "require --backend" in capsys.readouterr().err
    with pytest.raises(ValueError, match="Cannot combine explicit send"):
        engine.distill_terminal_lessons(
            state,
            run["run_id"],
            send=lambda _: {},
            synthesis=engine.DistillSynthesisOptions(backend="codex"),
        )

    # Opt-in --backend invokes read-only text-only synthesis and records the lesson.
    seen_calls: list[dict] = []

    def fake_invoke(binding, role, prompt, cwd, output, timeout, schema, **kwargs):
        seen_calls.append({"binding": binding, "role": role, "mode": kwargs.get("mode"), "cwd_empty": not list(cwd.iterdir())})
        marker = "Observation JSON:\n"
        obs = json.loads(prompt.split(marker, 1)[1].strip())
        output.mkdir(parents=True, exist_ok=True)
        payload = {
            "summary": "Confirmed failure signature",
            "artifacts": {
                "response": json.dumps({
                    "evidence_sha256": obs["evidence_sha256"],
                    "selected_fact": obs["signal"]["category"],
                })
            },
        }
        result_path = output / "result.json"
        result_path.write_text(json.dumps(payload), encoding="utf-8")
        return {"status": "succeeded", "result": str(result_path), "telemetry": {"total_tokens": 321}}

    monkeypatch.setattr(invocation, "invoke", fake_invoke)
    rc = cli.main([
        "--home", str(state.root), "workflow", "autopilot", "distill", run["run_id"],
        "--backend", "codex", "--model", "gpt-6.2-sol", "--effort", "high",
    ])
    assert rc == 0
    emitted = json.loads(capsys.readouterr().out)
    assert emitted["status"] == "recorded"
    assert len(seen_calls) == 1
    assert seen_calls[0]["mode"] == "text-only" and seen_calls[0]["cwd_empty"] is True
    assert seen_calls[0]["binding"] == {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "high"}
    assert len(memory.list_active_local(state, "demo")) == 1

    # Second call sees the already-recorded lesson and spends zero tokens.
    monkeypatch.setattr(invocation, "invoke", lambda *a, **kw: pytest.fail("duplicate distill must not invoke backend"))
    assert engine.distill_terminal_lessons(
        state, run["run_id"], synthesis=engine.DistillSynthesisOptions(backend="codex", model="gpt-6.2-sol")
    ) == {"status": "no-new-lesson", "reason": "duplicate"}


def _workspace_provider(monkeypatch, respond):
    import ergora.agents.mcp.audit as mcp_audit
    import ergora.agents.mcp.scope as mcp_scope
    import ergora.agents.mcp.server as mcp
    import ergora.agents.mcp.view as mcp_view
    from ergora.agents.backend_adapters.codex import CodexBackend
    from ergora.evidence import mcp_cleanup

    def write_audit(server, *, review=False):
        path, digest, audit = mcp_cleanup.launch_scope(server)
        scope = mcp_cleanup.read_scope(path, digest)
        process = {"pid": 2147483647, "start_ticks": "1", "boot_id": "00000000-0000-4000-8000-000000000000"}
        events = [{"event": "started", "identity": process, "environment_keys": []},
                  {"method": "initialize", "success": True, "protocol_version": "2025-11-25"},
                  {"method": "tools/list", "success": True, "tools": scope["tools"], "protocol_version": "2025-11-25"}]

        def call(tool, arguments, result):
            payload = {"content": [{"type": "text", "text": json.dumps(result)}]}
            fields = mcp._audit_call(view, tool, True, payload, arguments)
            events.append({"method": "tools/call", "success": True, "protocol_version": "2025-11-25", **fields})

        with mcp_view.ResourceView(scope, scope=path) as view:
            call("list", {}, view.list())
            if review:
                assert view.external
                for uri in view.external:
                    if uri == "experiments":
                        call("list", {"path": uri}, view.list(uri))
                    else:
                        call("read", {"path": uri}, view.read(uri))
        events.append({"event": "closed"})
        raw = b"".join(json.dumps({"pid": process["pid"], "scope_sha256": digest, **e}).encode() + b"\n" for e in events)
        audit.write_bytes(raw)
        return raw, audit, digest, scope["tools"]

    async def probe(server, stderr, **kwargs):
        raw, audit, digest, tools = write_audit(server)
        return {"initialized": True, "tools": tools, "read_only_probe": "succeeded",
                "receipt": mcp_audit.native_receipt(raw, audit, digest, expected_tools=tools),
                "cleanup": mcp_cleanup.verify_cleanup(raw, digest)}

    def command(self, request):
        write_audit(request.task_mcp, review="Target Leaf: root/review" in request.prompt)
        doc = respond(request)
        program = ("import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read()); "
                   """print('{"type":"turn.completed","usage":{"input_tokens":100,"output_tokens":10}}')""")
        return [sys.executable, "-c", program, str(request.protocol / "result.json")], json.dumps(doc)

    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    monkeypatch.setattr(mcp, "probe", probe)
    monkeypatch.setattr(CodexBackend, "command", command)


def _workspace_run(base, monkeypatch, workflow, *, incomplete=False, linked=False, files=0, responses=None,
                   host: bool | None = True, log="ok", approve=True, change="edit"):
    import subprocess

    from fixtures.git_support import commit_files, init_git_repo

    from ergora.autopilot.coordination import engine
    from ergora.autopilot.workspace.git import identity
    from ergora.configuration import projects
    from ergora.definitions import workflows

    state, _, workspace = base
    repo = workspace / "project"
    base_head = init_git_repo(repo)
    monkeypatch.setattr(identity, "_host_workspace_lock_path", lambda _: workspace / "writer.lock")
    projects.create(state, "demo", repo)
    if linked:
        branch = workspace / "linked"
        subprocess.run(["git", "worktree", "add", "-qb", "repair", str(branch)], cwd=repo, check=True)
        repo = branch
        base_head = commit_files(repo, "Branch baseline", {"model.py": "VALUE = 0\n"})
    replies = responses or {}
    if workflow == "dual-review":
        import shutil

        from ergora._paths import DATA_ROOT

        workflows.install_preset(state, "dev-loop")
        stage = shutil.copytree(DATA_ROOT / "presets/workflows/ergora-dev-loop", workspace / workflow)
        path = stage / "workflow.json"
        definition = json.loads(path.read_bytes())
        definition["id"] = workflow
        definition["nodes"].append({**definition["nodes"][-1], "id": "review-peer"})
        path.write_text(json.dumps(definition))
        workflows.import_bundle(state, stage)
    else:
        workflows.install_preset(state, workflow)
    trial = workflow == "training-optimization-loop"
    candidate = None

    def respond(request):
        nonlocal candidate
        if "Target Leaf: root/execute" in request.prompt or "Target Leaf: root/develop" in request.prompt:
            assert request.cwd == repo
            if change == "empty":
                subprocess.run(["git", "commit", "--allow-empty", "-qm", "Empty commit"], cwd=repo, check=True)
            elif change == "revert":
                commit_files(repo, "Temporary change", {"model.py": "VALUE = 2\n"})
                subprocess.run(["git", "revert", "--no-edit", "HEAD"], cwd=repo, check=True)
            elif change == "binary":
                commit_files(repo, "Add binary", {"data.bin": "\0payload"})
            elif change == "edit":
                commit_files(repo, "Fix abort path", {"model.py": "VALUE = 2\n"})
            else:
                assert change is None
            candidate = identity.git_head(repo)
            if files:
                drop, = (state.root / "autopilot" / "runs").glob("*/workspace-evidence/r*-*")
                for index in range(files):
                    (drop / f"{index:02d}.log").write_text(log)
            if trial:
                return {"summary": "Observed numerical rejection", **persistence.measure_request(candidate)}
            return {"summary": "Patched epoch abort path", "artifacts": {"response": replies.get("writer", "fixed")}}
        assert "Target Leaf: root/review" in request.prompt and candidate
        response = json.dumps({"evidence_incomplete": True}) if incomplete and "Target Leaf: root/review-peer " not in request.prompt else "ok"
        if trial:
            response = persistence.trial_review("discard_to_incumbent", prompt=request.prompt)["artifacts"]["response"]
        return {"summary": "Verified non-collective abort on real callers", "decision": "approve" if approve else "request-changes",
                "artifacts": {"response": replies.get("reviewer", response)}}

    _workspace_provider(monkeypatch, respond)
    config = {
        "project": "demo",
        "workflow": workflow,
        "mode": "task-mcp",
        "goal": "Fix collective barrier deadlock",
        "workspace_dir": str(repo),
        "auto_accept": True,
        "distill_lessons": not trial,
        "budget": {"max_rounds": 1},
        "routing": {
            "backend": "codex",
            "model": "gpt-6.2-sol",
            "effort": "max",
            "allow_provider_switch": True,
            "backend_reason": "Offline workspace-loop distillation fixture",
        },
    }
    if workflow == "dual-review":
        projections = dict.fromkeys(("root/review", "root/review-peer"), "reviewer_factual_manifest")
        config["inputs"] = {"extra": {"leaf_projections": projections}}
    if host is not None:
        persistence.use_host_acceptance_abi(monkeypatch)
        script = "import model; assert model.VALUE == 2" if change == "edit" else "import model; assert model.VALUE == 1"
        if change == "binary":
            script = "from pathlib import Path; assert Path('data.bin').read_bytes() == b'\\0payload'"
        config["acceptance_command"] = {"argv": [sys.executable, "-c", script if host else "raise SystemExit(1)"]}
    if trial:
        config.update(measurement_contract=persistence.measurement_contract(),
                      acceptance_command=persistence.measurement_check(monkeypatch, status="numerical_rejected", quality_passed=False))
    run = engine.start_run(state, raw_config=config)
    if host is False or not approve or trial:
        assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
        if trial:
            assert run["working_incumbent_head"] == base_head and run["settlement"]["candidate_disposition"] == "discard_to_incumbent"
        options = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"], note="Human override")
        run = engine.decide_run(state, run["run_id"], "approve", options)
    assert run["status"] == "completed", run.get("stop_reason")
    return state, run, base_head, candidate


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
@pytest.mark.parametrize(("workflow", "diagnosis"), [
    ("troubleshoot-loop", "Patched epoch abort path"),
    ("dev-loop", "Patched epoch abort path"),
    ("dev-loop", None),
    ("training-optimization-loop", None),
])
def test_distill_workspace_resolution_from_original_review(base, monkeypatch, workflow, diagnosis):
    import hashlib

    from ergora.autopilot.coordination import engine, observer_input
    from ergora.improvement import lessons, memory

    state, run, baseline, head = _workspace_run(base, monkeypatch, workflow, incomplete=diagnosis is None)
    run_id = run["run_id"]
    directory = state.root / "autopilot" / "runs" / run_id
    snapshot = run["admission"]["coverage"]["root_digest"]

    def read():
        return observer_input.lesson_evidence(state, "demo", run_id, snapshot)

    evidence = read()
    assert evidence["verified"] and head != baseline
    stored = persistence.document(directory)
    if diagnosis is None:
        assert not evidence["signals"] and not memory.records(state, "demo")
        if "settlement" in stored:
            stored["settlement"]["measurement_ref"] = "a" * 64
            persistence.replace_document(directory, stored)
            assert not read()["verified"]
        return

    attempt = run["node_states"]["root/review"]["last_run_id"]
    uri = f"runs/{attempt}/result.json"
    result = state.root / uri
    card, = memory.records(state, "demo")
    assert card["source"] == {"uri": uri, "revision": hashlib.sha256(result.read_bytes()).hexdigest()}
    assert f"Verified resolution {head} (base {baseline}, review {attempt})" in card["text"]
    receipt, = [node["workspace_receipt"] for node in run["node_states"].values() if node.get("workspace_receipt")]
    assert not receipt["captured_evidence_files"] and receipt["acceptance_check"]["passed"]
    proof = {"head_commit": head, "review_attempt": attempt, "workspace_artifact_uri": receipt["artifact_uri"],
             "workspace_artifact_sha256": receipt["artifact_sha256"],
             "acceptance_command_sha256": run["admission"]["acceptance_command_sha256"]}
    decoded = memory.lesson_from_markdown(card["text"], card["source"])
    assert decoded and decoded["resolution_proof"] == evidence["signals"][0]["resolution_proof"] == proof
    assert f"{diagnosis} -> Verified non-collective abort on real callers" in card["text"]
    recalled = lessons.recall_lessons(state, "demo", repo_scope=run["initial_context"]["repo_scope"])
    assert [h["category"] for h in recalled["handles"]] == ["verified_resolution"]
    assert engine.distill_terminal_lessons(state, run_id) == {"status": "no-new-lesson", "reason": "duplicate"}

    stored["leaves"].reverse()
    persistence.replace_document(directory, stored)
    assert not read()["verified"]
    stored["leaves"].reverse()
    persistence.replace_document(directory, stored)
    assert read()["verified"]
    result.write_bytes(result.read_bytes() + b" ")
    assert not read()["verified"]


def _resolution_evidence(state, run):
    from ergora.autopilot.coordination import observer_input

    evidence = observer_input.lesson_evidence(state, "demo", run["run_id"], run["admission"]["coverage"]["root_digest"])
    assert evidence["verified"]
    if not evidence["signals"]:
        assert evidence["reason"] == "incomplete-evidence"
    return evidence["signals"]


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
def test_matching_resolution_reaches_only_the_authorized_workspace_writer(base, monkeypatch):
    import subprocess

    from ergora.autopilot.coordination import engine

    state, run, baseline, _ = _workspace_run(base, monkeypatch, "dev-loop")
    subprocess.run(["git", "checkout", "--detach", baseline], cwd=state.project("demo")["repo"], check=True)
    rerun = engine.start_run(state, raw_config=run["config"], options=engine.StartOptions(auto_advance=False))
    recalled = _eligible_lessons(state, rerun)
    assert recalled["handles"] and rerun["initial_context"]["recalled_lessons"]["sha256"] == recalled["sha256"]
    advice = recalled["text"].encode()
    assert advice in _task_context.shared_task_prefix(rerun, "root/develop")
    assert advice not in _task_context.shared_task_prefix(rerun, "root/review")


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
def test_verified_resolution_rejects_shadow_reviewer_dependencies(base, monkeypatch):
    from ergora.autopilot.coordination import observer_input
    from ergora.improvement import memory

    state, run, _, _ = _workspace_run(base, monkeypatch, "dual-review", incomplete=True)
    assert "owner_clock" not in run and run["acceptance_report"]["all_reviews_approved"]
    assert not _resolution_evidence(state, run)
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    stored = persistence.document(directory)
    reviewer, = (leaf for leaf in stored["leaves"] if leaf["path"] == "root/review")
    assert reviewer["depends_on"] == ["root/develop"]
    reviewer["leaf_depends_on"] = []
    persistence.replace_document(directory, stored)
    snapshot = run["admission"]["coverage"]["root_digest"]
    evidence = observer_input.lesson_evidence(state, "demo", run["run_id"], snapshot)
    assert not evidence["verified"] and not evidence["signals"] and not memory.records(state, "demo")
    with pytest.raises(ValueError, match="root/review dependencies differ from its frozen graph"):
        observer_input.read(state, "demo", run["run_id"], snapshot)


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
def test_verified_resolution_linked_worktree_uses_branch_baseline(base, monkeypatch):
    import subprocess

    from ergora.improvement import memory

    state, run, baseline, head = _workspace_run(base, monkeypatch, "dev-loop", linked=True, responses={"writer": "[OK] fixed"})
    main = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=state.project("demo")["repo"], text=True).strip()
    receipt = run["node_states"]["root/develop"]["workspace_receipt"]
    assert len({main, baseline, head}) == 3
    assert run["initial_context"]["repo_scope"]["commit"] == receipt["baseline_head"] == baseline
    signal, = _resolution_evidence(state, run)
    assert (signal["category"], signal["base_commit"], signal["head_commit"]) == ("verified_resolution", baseline, head)
    card, = memory.records(state, "demo")
    assert f"Verified resolution {head} (base {baseline}" in card["text"]


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
def test_verified_resolution_rejects_incomplete_capture(base, monkeypatch):
    from ergora.improvement import memory

    state, run, _, _ = _workspace_run(base, monkeypatch, "dev-loop", files=65)
    receipt = run["node_states"]["root/develop"]["workspace_receipt"]
    assert len(receipt["captured_evidence_files"]) == 64
    assert receipt["evidence_collection_limit_reached"] and receipt["evidence_omitted_files"]
    assert not _resolution_evidence(state, run) and not memory.records(state, "demo")


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
@pytest.mark.parametrize("role", ["writer", "reviewer"])
@pytest.mark.parametrize("payload", [32_768, 32_769, '[{"evidence_incomplete":true}]', "{broken"])
def test_verified_resolution_excludes_incomplete_structured_results(base, monkeypatch, role, payload):
    from ergora.improvement import memory

    response = payload
    if isinstance(payload, int):
        template = json.dumps({"padding": "", "evidence_incomplete": True})
        response = template.replace('""', '"' + "x" * (payload - len(template)) + '"')
        assert len(response.encode()) == payload
    state, run, _, _ = _workspace_run(base, monkeypatch, "dev-loop", responses={role: response})
    assert not _resolution_evidence(state, run) and not memory.records(state, "demo")


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
def test_verified_resolution_uses_shared_troubleshooting_writer(base, monkeypatch):
    responses = {"writer": json.dumps({"padding": "x" * 33_000})}
    state, run, _, _ = _workspace_run(base, monkeypatch, "troubleshoot-loop", responses=responses)
    signal, = _resolution_evidence(state, run)
    assert signal["diagnosis"] == "Patched epoch abort path"


@pytest.mark.skipif(os.name == "nt", reason="Executable provider fixture")
@pytest.mark.parametrize("failed", [True, False])
def test_missing_provider_metering_has_a_specific_reason(base, monkeypatch, failed):
    from ergora.autopilot.coordination import engine, observer_input

    state, run, snapshot = _terminal_review(base, monkeypatch, failed=failed, metered=False)
    evidence = observer_input.lesson_evidence(state, "demo", run["run_id"], snapshot)
    assert evidence["reason"] == "missing-metering"
    assert engine.distill_terminal_lessons(state, run["run_id"]) == {"status": "no-new-lesson", "reason": "missing-metering"}


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
@pytest.mark.parametrize("log", [None, "EXIT_CODE=1", "EXIT_CODE=0"])
def test_resolution_without_host_acceptance_never_enters_recall(base, monkeypatch, capsys, log):
    import subprocess

    from ergora.autopilot.coordination import engine, observer_input
    from ergora.improvement import memory
    from ergora.interfaces import cli

    state, run, baseline, _ = _workspace_run(base, monkeypatch, "dev-loop", files=int(log is not None), log=log, host=None)
    run_id = run["run_id"]
    assert run["acceptance_report"]["all_reviews_approved"] and not memory.records(state, "demo")
    evidence = observer_input.lesson_evidence(state, "demo", run_id, run["admission"]["coverage"]["root_digest"])
    assert evidence["verified"] and not evidence["signals"] and evidence["reason"] == "host-acceptance-not-configured"
    expected = {"status": "no-new-lesson", "reason": "host-acceptance-not-configured"}
    assert engine.distill_terminal_lessons(state, run_id, send=lambda _: pytest.fail("unexpected synthesis")) == expected
    assert cli.main(["--home", str(state.root), "workflow", "autopilot", "distill", run_id]) == 0
    assert json.loads(capsys.readouterr().out) == expected
    assert not list(state.root.rglob("lesson-*.json"))
    subprocess.run(["git", "checkout", "--detach", baseline], cwd=state.project("demo")["repo"], check=True)
    next_run = engine.start_run(state, raw_config=run["config"], options=engine.StartOptions(auto_advance=False))
    assert next_run["initial_context"]["repo_scope"]["commit"] == baseline
    assert not next_run["initial_context"].get("recalled_lessons", {}).get("handles")


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
@pytest.mark.parametrize(("options", "reason"), [
    ({"host": False}, "host-acceptance-failed"), ({"approve": False}, "review-not-approved"),
    ({"change": None}, "no-change"), ({"change": "empty"}, "no-change"), ({"change": "revert"}, "no-change"),
])
def test_resolution_requires_both_approvals_and_a_committed_change(base, monkeypatch, options, reason):
    from ergora.autopilot.coordination import engine
    from ergora.improvement import memory

    state, run, baseline, head = _workspace_run(base, monkeypatch, "dev-loop", **options)
    if options.get("change") in ("empty", "revert"):
        receipt = run["node_states"]["root/develop"]["workspace_receipt"]
        assert head != baseline and receipt["commits_since_baseline"]
        assert receipt["change_metrics"]["cumulative"]["files"] == 0 and receipt["acceptance_check"]["passed"]
    assert not memory.records(state, "demo")
    assert engine.distill_terminal_lessons(state, run["run_id"]) == {"status": "no-new-lesson", "reason": reason}


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
def test_verified_resolution_accepts_binary_only_change(base, monkeypatch):
    state, run, baseline, head = _workspace_run(base, monkeypatch, "dev-loop", change="binary")
    row = run["node_states"]["root/develop"]["workspace_receipt"]["change_metrics"]["cumulative"]
    assert row["files"] == row["binary_files"] == 1 and row["total_changed"] == 0
    signal, = _resolution_evidence(state, run)
    assert (signal["category"], signal["base_commit"], signal["head_commit"]) == ("verified_resolution", baseline, head)


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace routes require Linux")
def test_resolution_requires_matching_host_acceptance(base, monkeypatch):
    from copy import deepcopy

    from ergora.autopilot.coordination import observer_input
    from ergora.autopilot.settlement import _resolution_signals

    state, run, _, _ = _workspace_run(base, monkeypatch, "dev-loop")
    completed = observer_input.read(state, "demo", run["run_id"], run["admission"]["coverage"]["root_digest"])
    scope = run["initial_context"]["repo_scope"]

    def extract(candidate):
        return _resolution_signals.extract_with_reason(candidate, completed, scope)

    assert extract(run)[0]
    absent, failed = "host-acceptance-not-configured", "host-acceptance-failed"
    for section, field, value, reason in [
        ("admission", "acceptance_command", None, absent), ("admission", "acceptance_command_sha256", None, absent),
        ("admission", "acceptance_command_sha256", "x"*64, failed), ("report", "acceptance_command", None, absent),
        ("receipt", "acceptance_check", None, absent), ("receipt", "acceptance_check", [], failed),
        ("report", "acceptance_command", [], failed), ("command", "passed", False, failed),
        ("command", "integrity_errors", ["mismatch"], failed), ("check", "executed", False, failed),
        ("command", "argv", ["wrong"], failed), ("check", "argv", ["wrong"], failed),
        ("check", "sandboxed", False, failed), ("check", "passed", False, failed), ("check", "exit_code", 1, failed),
        ("check", "timed_out", True, failed), ("check", "mutated_workspace", True, failed),
        ("check", "expose_output", True, failed),
        ("receipt", "change_metrics", {}, "incomplete-evidence"),
        ("cumulative", "status", "unavailable", "incomplete-evidence"),
        ("cumulative", "base", "b"*40, "incomplete-evidence"), ("cumulative", "head", "f"*40, "incomplete-evidence"),
        ("cumulative", "files", True, "incomplete-evidence"),
        ("check", "needs_reconciliation", True, failed), ("check", "head", "f"*40, failed),
        ("check", "post_head", "f"*40, failed), ("receipt", "artifact_uri", "wrong", "incomplete-evidence"),
        ("receipt", "artifact_sha256", "e"*63, "incomplete-evidence"),
        ("writer", "workspace_receipt", None, "incomplete-evidence"),
        ("report", "all_reviews_approved", False, "review-not-approved"),
    ]:
        candidate = deepcopy(run)
        writer = candidate["node_states"]["root/develop"]
        receipt = writer["workspace_receipt"]
        report = candidate["acceptance_report"]
        sections = {"writer": writer, "receipt": receipt, "command": report["acceptance_command"],
                    "cumulative": receipt["change_metrics"]["cumulative"],
                    "check": receipt["acceptance_check"], "report": report, "admission": candidate["admission"]}
        sections[section][field] = value
        assert extract(candidate) == ([], reason), (section, field)
