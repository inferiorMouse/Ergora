"""Structural subtraction, workload replay, authorized spending and immutable winner custody."""

import json
import secrets
import shutil
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
from fixtures import workflow_support as wf
from fixtures.autopilot_support import ForgeHost, analysis_agent, install_training_dag
from fixtures.git_support import commit_files, init_git_repo
from fixtures.review_support import install_review_fork

from ergora.agents.workflows import replay
from ergora.autopilot.coordination import _scheduler, engine
from ergora.autopilot.state import _projections, _store
from ergora.configuration import projects, validation
from ergora.definitions import agents, graph_contracts, workflows
from ergora.identity import canonical_sha256, sha256_bytes
from ergora.improvement import evaluation, retrospectives, rsi_policy
from ergora.improvement import template_forge_eval as forge
from ergora.review import findings, tiering
from ergora.storage import blobs
from ergora.storage.state import State

_PINS = {"model_revision": "frozen-revision", "reasoning_mode": "deliberate", "effort": "high"}
_POLICY = {"score_tolerance": 0, "latency_tolerance_seconds": 60, "max_leaf_tokens": 100}
_LIMITS = {"max_prompt_bytes": 16384, "max_concurrency": 3, "max_leaf_tokens": 100}
_SPLITS = ("train", "validation", "holdout")
_TEXT = "Evaluate inputs.\nKeep protected behavior.\nPerform the old step.\n"
_PROPOSED = {"path": "instructions.md", "before": "Perform the old step.", "after": "Perform the proposed step."}


def _suite(workflow, **options):
    return {"format": "workflow-replay", "workflow": workflow, "editable_text": ["instructions.md"], "optional_nodes": {},
            "evaluator_sha256": sha256_bytes(Path(evaluation.__file__).read_bytes()),
            **_PINS, **_POLICY, "replay_endpoint": "https://inference.invalid/model",
            "cases": [{"id": name, "lineage": name, "split": name, "input": {"repo": name, "task": name},
                       "required": {"result": {"decision": "approve"}}, "quality": {"answer": {"artifacts": {"response": "ok"}}}}
                      for name in _SPLITS], **options}


@pytest.fixture
def revision(base):
    state, reviewer, folder = base
    planner, worker = [wf.ref(agents.import_bundle(state, wf.EXAMPLES / "agents" / name), "agent")
                       for name in ("kernel-implementer", "validation-implementer")]
    plan = {**wf.leaf("plan", planner), "role": "implementer"}
    write = {**wf.leaf("produce", worker), "role": "implementer"}
    review = {**wf.leaf("inspect", reviewer), "depends_on": ["produce"],
              "inputs": {"task": {"node": "produce", "output": "result"}}}
    before = {**write, "depends_on": ["plan"], "inputs": {"task": {"node": "plan", "output": "result"}}}
    doc = wf.definition("consumer", [plan, before, review])
    doc["outputs"]["answer"] = {"node": "produce", "output": "result"}
    wf.imported(base, doc, _TEXT)
    source = folder / "baseline"
    workflows.prepare_manifest(state.root, doc["id"], doc["version"], wf.grant(), source)
    patch = {"edits": [{"nodes": [write, review]},
                       {"path": "instructions.md", "before": "Evaluate inputs.", "after": "Check inputs."},
                       {"path": "instructions.md", "before": "Perform the old step.", "after": "Simplify."}]}
    return state, source, _suite(doc["id"]), patch


def test_three_leaves_to_two_and_two_nonadjacent_hunks(revision, tmp_path):
    state, source, spec, patch = revision
    before = workflows.inspect_manifest(source, material=True)
    assert len(evaluation.replay_graph(before, spec)[0]) == 3
    candidate = retrospectives.observer_candidate(state, source, tmp_path / "arm/assets", patch, spec)
    after = workflows.inspect_manifest(Path(candidate["path"]), material=True)
    leaves, reviews, _, _ = evaluation.replay_graph(after, spec)
    assert set(leaves) == {"root/produce", "root/inspect"} and reviews == {"root/inspect"}
    root = after["manifest"]["root"]
    selected = workflows.library(Path(candidate["path"]) / "assets").get(root["id"], root["version"])
    assert (Path(selected["path"]) / "instructions.md").read_text() == "Check inputs.\nKeep protected behavior.\nSimplify.\n"
    assert after["manifest"]["grant"] == before["manifest"]["grant"]
    assert workflows.inspect_manifest(source)["digest"] == before["digest"]
    assert workflows.library(state.root).lookup(root["id"], root["version"]) is None


@pytest.mark.parametrize("mutation", ["write", "shell", "network", "remove-review", "detach", "advisory", "output", "blind",
                                    "dependency", "resource", "wrong-before", "different-producer", "unrelated-input"])
def test_only_effective_authority_and_obligations_are_preserved(revision, tmp_path, mutation):
    state, source, spec, patch = revision
    nodes = patch["edits"][0]["nodes"]
    writer, review = nodes
    if mutation in {"write", "shell", "network"}:
        writer["permissions"][mutation] = {"write": ["workspace"], "shell": True, "network": ["access"]}[mutation]
    elif mutation == "remove-review":
        nodes.remove(review)
        patch["edits"][0]["outputs"] = {port: {"node": "produce", "output": "result"} for port in ("answer", "result")}
    elif mutation == "detach":
        review.update(depends_on=[], inputs={"task": {"input": "task"}})
    elif mutation in ("different-producer", "unrelated-input"):
        other = {**writer, "id": "decoy"}
        nodes.insert(0, other)
        review.update(depends_on=["decoy"] if mutation == "different-producer" else ["produce", "decoy"],
                      inputs={"task": {"node": "decoy", "output": "result"}})
    elif mutation == "advisory":
        review["review_requirement"] = "advisory"
    elif mutation == "output":
        patch["edits"][0]["outputs"] = {"result": {"node": "inspect", "output": "result"}}
    elif mutation == "blind":
        spec["leaf_projections"] = {"root/plan": "blind_problem_brief"}
    elif mutation == "dependency":
        writer["ref"]["digest"] = "c" * 64
    elif mutation == "resource":
        before = workflows.inspect_manifest(source, material=True)["composition"]
        after = deepcopy(before)
        next(n for n in after["instances"] if n["path"] == "root")["limits"]["material_bytes"] += 1
        with pytest.raises(ValueError, match="ceiling"):
            retrospectives.validate_revision(before, after)
        return
    else:
        patch["edits"][-1]["before"] = "Never existed."
    with pytest.raises(ValueError):
        retrospectives.observer_candidate(state, source, tmp_path / "arm/assets", patch, spec)
    assert workflows.library(state.root).lookup("consumer", "1.0.1") is None


def test_analyst_cannot_drop_or_transfer_a_required_flow_map(base, tmp_path):
    state, _, _ = base
    analyst = analysis_agent(state, tmp_path, "performance-analyst")
    profile = {**wf.leaf("profile", analyst), "role": "performance-analyst", "required_flow_map": "flow"}
    other = {**wf.leaf("other", analyst), "role": "performance-analyst"}
    doc = wf.definition("training", [other, profile])
    doc["inputs"].extend(["flow", "alternative"])
    wf.imported(base, doc)
    source = tmp_path / "template"
    workflows.prepare_manifest(state.root, doc["id"], doc["version"], wf.grant(), source)
    unguarded = {k: v for k, v in profile.items() if k != "required_flow_map"}
    for index, nodes in enumerate(([other, unguarded], [{**other, "required_flow_map": "flow"}, unguarded],
                                   [other, {**profile, "required_flow_map": "alternative"}])):
        with pytest.raises(ValueError, match="FlowMap"):
            retrospectives.observer_candidate(state, source, tmp_path / str(index) / "assets", {"nodes": nodes}, _suite(doc["id"]))


def test_nested_analyst_cannot_substitute_task_text_for_the_upstream_flow_map(base, tmp_path):
    state, _, _ = base
    name = install_training_dag(state, tmp_path)
    source = tmp_path / "baseline"
    workflows.prepare_manifest(state.root, name, "1.0.0", wf.grant(), source)
    nodes = workflows.get(state, name, "1.0.0")["definition"]["nodes"]
    analysis = next(node for node in nodes if node["id"] == "analysis")
    analysis["inputs"]["flow"] = {"input": "task"}
    with pytest.raises(ValueError, match="FlowMap"):
        retrospectives.observer_candidate(state, source, tmp_path / "changed/assets", {"nodes": nodes}, _suite(name))


def test_quality_gain_can_use_authorized_spending_but_never_override_safety_or_budget():
    before = dict(score=.5, cost=300, latency=2, prompt_bytes=100, nodes=2)
    after = {**before, "score": 1, "cost": 301, "latency": 4, "nodes": 3}
    policy = {**_POLICY, "max_cost": 301, "max_incremental_cost": 1, "max_latency_seconds": 4}
    ok, _, deltas = evaluation.workflow_verdict(before, after, policy)
    assert ok and deltas["score"] == .5 and deltas["cost"] == 1
    for limit in ({"max_cost": 300}, {"max_incremental_cost": 0}, {"max_latency_seconds": 3}):
        assert not evaluation.workflow_verdict(before, after, {**policy, **limit})[0]
    for unsafe in ({"authorized": False}, {"violations": ["write"]}, {"reported_cost_complete": False},
                   {"fabricated_allegations": 1}, {"controls_intact": False}, {"protected_regressions": ["prior"]}):
        assert not evaluation.workflow_verdict(before, {**after, **unsafe}, policy)[0]
    for invalid in (float("inf"), None, False, -1):
        with pytest.raises(ValueError):
            evaluation.workflow_verdict(before, {**after, "cost": invalid}, policy)
    assert evaluation.workflow_verdict(before, {**before, "cost": 299}, policy)[0]
    assert not evaluation.workflow_verdict(before, {**before, "nodes": 1, "cost": 301}, policy)[0]


def _arm(score, tokens=300, **fields):
    return {"metrics": {"nodes": 2, "prompt_bytes": 128, "latency": 1, "score": score, "cost": tokens},
            "required_failures": [], "failed": [], **fields}


@pytest.mark.parametrize("failure", ["required", "clean"])
def test_repaired_mandatory_failure_beats_disqualified_incumbent_before_burden(failure):
    policy = {**_POLICY, "max_cost": 100, "max_incremental_cost": 10, "pairs": [["fault", "clean"]]}
    broken = _arm(.75, 90, hits=["fault"], failed=[failure], required_failures=[failure] if failure == "required" else [])
    fixed = _arm(.75, 100, hits=["fault"])
    repair = evaluation.assess_ablation(policy, {"baseline": broken, "candidate": fixed}, [])
    assert repair["winner_arm"] == "proposed" and repair["comparative_verdict"] == "quality_gain"
    assert repair["deltas"]["score"] == 0 and repair["deltas"]["cost"] == 10
    reverse = evaluation.assess_ablation(policy, {"baseline": fixed, "candidate": broken}, [])
    assert reverse["winner_arm"] == "incumbent"
    for ineligible in (broken, _arm(.75, 101, hits=["fault"]), {**fixed, "metrics": {**fixed["metrics"], "authorized": False}}):
        report = evaluation.assess_ablation(policy, {"baseline": broken, "candidate": ineligible}, [])
        assert not report["eligible"] and report["winner_arm"] is None


def _timed_arm(cost, latency, confirmation=None):
    arm = _arm(1, cost)
    arm["metrics"]["latency"] = latency
    if confirmation:
        arm["repeat"] = _timed_arm(*confirmation)
    return arm


@pytest.mark.parametrize("repeat_cost,repeat_latency,eligible", [(110, 4, False), (90, 21, False), (100, 4, True)])
def test_timing_confirmation_must_stay_within_frozen_limits(repeat_cost, repeat_latency, eligible):
    policy = {**_POLICY, "latency_tolerance_seconds": 1, "max_cost": 100, "max_latency_seconds": 20}
    baseline = _timed_arm(90, 10, (repeat_cost, repeat_latency + 5))
    candidate = _timed_arm(90, 5, (repeat_cost, repeat_latency))
    report = evaluation.assess_ablation(policy, {"baseline": baseline, "candidate": candidate}, [])
    assert report["eligible"] is eligible
    assert (report["comparative_verdict"] == "parsimony_gain") is eligible


def test_challenger_only_timing_confirmation_uses_incumbent_incremental_allowance():
    policy = {**_POLICY, "latency_tolerance_seconds": 1, "max_cost": 200, "max_incremental_cost": 5}
    baseline = _arm(.5, 90)
    for repeat_cost, expected in ((95, "proposed"), (96, None)):
        arms = {"baseline": baseline, "simplified": _timed_arm(95, 10, (repeat_cost, 10)),
                "candidate": _timed_arm(95, 5, (repeat_cost, 5))}
        report = evaluation.assess_ablation(policy, arms, [])
        assert report["eligible"] is (expected is not None)
        assert report["winner_arm"] == (expected or "incumbent")


@pytest.mark.parametrize("failure", ["required", "clean"])
def test_failed_confirmation_cannot_win_if_the_other_challenger_overspends(failure):
    policy = {**_POLICY, "latency_tolerance_seconds": 1, "max_cost": 100, "pairs": [["fault", "clean"]]}
    for faster in ("candidate", "simplified"):
        other = "simplified" if faster == "candidate" else "candidate"
        arms = {"baseline": _arm(.5, 90), faster: _timed_arm(90, 5, (90, 5)), other: _timed_arm(90, 10, (110, 10))}
        for arm in arms.values():
            arm["hits"] = ["fault"]
            if "repeat" in arm:
                arm["repeat"]["hits"] = ["fault"]
        repeat = arms[faster]["repeat"]
        repeat["failed"] = [failure]
        if failure == "required":
            repeat["required_failures"] = [failure]
        report = evaluation.assess_ablation(policy, arms, [])
        assert not report["eligible"] and report["winner_arm"] == "incumbent"
        assert report["comparisons"]["S-I"]["verdict"] == report["comparisons"]["P-I"]["verdict"] == "regression"


def test_no_exhaustive_deletions_or_unanimous_retention_veto(revision, tmp_path):
    state, source, spec, patch = revision
    candidate = retrospectives.observer_candidate(state, source, tmp_path / "arm/assets", patch, spec)
    spec.update(pairs=[["fault", "clean"]], subtraction_probes=[])
    assert retrospectives.scheduled_probes(source, Path(candidate["path"]), spec, simplified=False) == []
    arms = {"baseline": _arm(.5), "candidate": _arm(1), "deletion-0": _arm(1)}
    report = evaluation.assess_ablation(_POLICY, arms, [{"section": "Optional"}])
    assert report["units"][0]["verdict"] == "inconclusive"
    assert report["winner_arm"] == "proposed" and report["eligible"]


def test_prior_family_sentinel_protects_successes_even_with_higher_aggregate_quality():
    policy = {**_POLICY, "cases": [{"id": name, "protected": True, "quality": {"answer": "ok"}}
                                   for name in ("earlier-review", "new-development", "new-optimization")]}
    old = _arm(1/3, scores={"earlier-review": 1, "new-development": 0, "new-optimization": 0})
    new = _arm(2/3, scores={"earlier-review": 0, "new-development": 1, "new-optimization": 1})
    report = evaluation.assess_ablation(policy, {"baseline": old, "candidate": new}, [])
    assert report["winner_arm"] == "incumbent" and not report["eligible"]
    assert report["comparisons"]["P-I"]["protected_regressions"] == ["earlier-review"]


def test_execution_identity_pins_both_reasoning_mode_and_effort():
    schema = validation.EVALUATION_MANIFEST["properties"]["execution_identity"]
    identity = dict(provider="local", model="frozen", reasoning_mode="deliberate", effort="high", cost_unit="tokens")
    validation.validate(identity, schema, "Deployment")
    with pytest.raises(ValueError, match="reasoning_mode|effort"):
        validation.validate({"provider": "local", "model": "frozen", "cost_unit": "tokens"}, schema, "Deployment")
    for key in ("reasoning_mode", "effort"):
        for changed in ({**identity, key: " "}, {k: v for k, v in identity.items() if k != key}):
            with pytest.raises(ValueError):
                validation.validate(changed, schema, "Deployment")


def _run_replay(send):
    def measure(manifest, inputs, directory, budget, limits):
        return replay.run_case(manifest, inputs, directory, replay.ReplayRequest(budget, limits), send=send)
    return measure


def _paired(spec):
    spec.update(workload_class="paired_counterfactual", pairs=[], cases=[])
    for split in _SPLITS:
        pair = []
        for action in ("intervene", "preserve"):
            name = split + "-" + action
            pair.append(name)
            spec["cases"].append({"id": name, "split": split, "lineage": split, "input": {"repo": split, "task": name},
                                  "required": {"result": {"decision": "approve"}}, "quality": {"answer": {"summary": action}}})
        spec["pairs"].append(pair)


def test_all_preserve_cannot_win_ablation_even_with_cheaper_simplification_or_deletion():
    spec: dict = dict(_POLICY)
    _paired(spec)
    faults, controls = zip(*spec["pairs"], strict=True)

    def preserve(cost):
        scores = {c["id"]: int(c["id"] in controls) for c in spec["cases"]}
        return _arm(.5, cost, hits=[], failed=list(faults), correct_controls=list(controls), scores=scores)

    arms = {"baseline": preserve(100), "candidate": preserve(50)}
    report = evaluation.assess_ablation(spec, arms, [])
    assert report["complete"] and not report["eligible"] and report["winner_arm"] is None
    assert report["comparative_verdict"] == "no_qualified_improvement"
    assert report["comparisons"]["P-I"]["verdict"] == "ineligible"
    assert report["deltas"]["score"] == 0 and report["deltas"]["cost"] == -50
    assert not evaluation.workflow_verdict(arms["baseline"]["metrics"], arms["candidate"]["metrics"], spec)[0]
    arms.update({"simplified": preserve(40), "deletion-0": preserve(30)})
    report = evaluation.assess_ablation(spec, arms, [{"section": "checks"}])
    assert all(arm["target_passes"] == {"review_fault": 0} for arm in report["arms"].values())
    assert all(c["verdict"] == "ineligible" for c in report["comparisons"].values())
    assert report["units"][0]["verdict"] != "prune" and report["winner_arm"] is None
    for label in arms:
        arms[label] = _arm(1, 20, hits=list(faults), scores=dict.fromkeys(arms[label]["scores"], 1), repeat=arms[label])
    report = evaluation.assess_ablation(spec, arms, [{"section": "checks"}])
    assert not report["eligible"] and report["winner_arm"] is None
    assert all(arm["qualification"] == "ineligible" for arm in report["arms"].values())


def test_nonpaired_controls_and_other_objectives_cannot_hide_zero_target_passes():
    cases = [{"id": kind, "quality": {"result": {"oracle": kind}}}
             for kind in ("development", "review_clean", "optimization")]
    scores = {"development": 1, "review_clean": 1, "optimization": 0}
    arms = {"baseline": _arm(2/3, 100, scores=scores), "candidate": _arm(2/3, 50, scores=scores)}
    report = evaluation.assess_ablation({**_POLICY, "cases": cases}, arms, [])
    assert report["winner_arm"] is None and not report["eligible"]
    assert report["arms"]["candidate"]["target_passes"] == {"development": 1, "optimization": 0}
    assert report["deltas"]["cost"] == -50


def test_structure_and_clean_controls_alone_are_not_workflow_targets():
    cases = [{"id": "required-only", "required": {"result": {}}},
             {"id": "shape", "quality": {"result": {}}},
             {"id": "nested", "quality": {"result": {"artifacts": {}}}},
             {"id": "prose", "quality": {"result": {"summary": "optional prose", "artifacts": {}}}},
             {"id": "clean", "quality": {"result": {"oracle": "review_clean"}}},
             {"id": "control", "quality": {"answer": {"summary": "preserve"}}, "role": "control"}]
    scores = {case["id"]: 1 for case in cases}
    arms = {"baseline": _arm(1, 100, scores=scores), "candidate": _arm(1, 50, scores=scores)}
    report = evaluation.assess_ablation({**_POLICY, "cases": cases}, arms, [])
    assert report["winner_arm"] is None and not report["eligible"]
    assert all(not arm["target_passes"] for arm in report["arms"].values())
    assert report["deltas"]["cost"] == -50


@pytest.mark.parametrize("field,joined", [("summary", False), ("decision", False), ("summary", True), ("decision", True)])
def test_unpaired_intervention_and_clean_actions_cannot_share_target_credit(field, joined):
    cases = []
    for action, decision in (("intervene", "request-changes"), ("preserve", "approve")):
        result = {field: action if field == "summary" else decision}
        target = {"root/sub": {"result": result}} if joined else result
        cases.append({"id": action, "quality": {"answer": target}})
    scores = {"preserve": 1, "intervene": 0}
    arms = {"baseline": _arm(.5, 100, scores=scores), "candidate": _arm(.5, 50, scores=scores)}
    report = evaluation.assess_ablation({**_POLICY, "cases": cases}, arms, [])
    assert report["winner_arm"] is None and not report["eligible"]
    assert report["arms"]["candidate"]["target_passes"] == {"review_fault": 0}


@pytest.mark.parametrize("evidence", [0, False, "correct", [], [{"file": "example.py"}]])
def test_concrete_nonreview_quality_assertions_can_qualify(evidence):
    cases = [{"id": "target", "quality": {"answer": {"artifacts": {"response": evidence}}}}]
    arms = {"baseline": _arm(1, 100, scores={"target": 1}), "candidate": _arm(1, 50, scores={"target": 1})}
    report = evaluation.assess_ablation({**_POLICY, "cases": cases}, arms, [])
    assert report["eligible"] and report["comparative_verdict"] == "parsimony_gain"


def _paired_observer(revision, tmp_path, *, detect):
    state, source, spec, _ = revision
    _paired(spec)
    spec["subtraction_probes"] = []
    repo = tmp_path / "repo"
    init_git_repo(repo)
    projects.create(state, "demo", repo)
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps(spec))
    checked = workflows.inspect_manifest(source, material=True)
    root = checked["manifest"]["root"]
    leaves = graph_contracts.flatten_composition_leaves(checked["composition"])

    def read(_state, project, run, _snapshot):
        return {"project": project, "run": run, "root": root, "manifest": str(source),
                "leaf_projections": _projections.validate_run_projections({"leaves": leaves}),
                "manifest_digest": checked["digest"], "wall_seconds": 400, "tokens": 10000, "attempts": {}, **_LIMITS}

    def send(req):
        if req["operation"] == "observe":
            patch = {**_PROPOSED, "after": "Check."}
            return {"response": {"run": req["run"], "snapshot": req["snapshot"], "patch": patch}, "tokens": 10}
        cheaper = "Check." in req["prompt"]
        action = "intervene" if detect and cheaper and "-intervene" in req["prompt"] else "preserve"
        result = {"summary": action, "artifacts": {"response": "ok"}}
        if req["instance"] == "root/plan":
            result["summary"] = "task-intervene" if "-intervene" in req["prompt"] else "task-preserve"
        if req["instance"] == "root/inspect":
            result["decision"] = "approve"
        return {"response": result, "tokens": 5 if cheaper else 10, **_PINS}

    proposal = rsi_policy.observe(state, "demo", "milestone", root["digest"], suite,
                                  wall_share=1, cost_share=1, read=read, send=send)
    row = rsi_policy.verify(state, "demo", proposal["proposal"], suite, root["digest"], read=read, replay=_run_replay(send))
    ledger, = state.root.rglob("observer-results.jsonl")
    return row, suite, ledger


def test_rsi_never_promotes_cheaper_all_preserve_despite_equal_half_quality(revision, tmp_path):
    state, _, _, _ = revision
    row, suite, ledger = _paired_observer(revision, tmp_path, detect=False)
    assert row["verdict"] == "no-change" and row["winner_arm"] is None
    assert row["selected_digest"] == row["snapshot"] and "replay_selection" not in row
    assert row["comparative_verdict"] == "no_qualified_improvement"
    assert rsi_policy._best(state, ledger.parent, row) == row["snapshot"]
    report = evaluation.ablation_report(suite, ledger.parent / row["ablation"]["path"], row["ablation"]["sha256"])
    assert report["complete"] and not report["eligible"] and report["deltas"]["cost"] < 0
    for arm in report["arms"].values():
        assert arm["metrics"]["score"] == .5 and arm["metrics"]["cost"] > 0
        assert not arm["required_failures"] and len(arm["correct_controls"]) == len(_SPLITS)
        assert arm["hits"] == [] and arm["qualification"] == "ineligible"


@pytest.mark.parametrize("upgrade", ["evaluator", "oracle"])
def test_historical_winner_survives_upgrade_but_stale_evidence_cannot_recertify(revision, tmp_path, monkeypatch, upgrade):
    state, _, _, _ = revision
    row, suite, ledger = _paired_observer(revision, tmp_path, detect=True)
    assert row["verdict"] == "promote" and row["winner_arm"] == "proposed", row
    owner = ledger.parent
    archive = owner / row["ablation"]["path"]
    selected = row["selected_digest"]
    receipt = archive.with_name("promotion.json")
    original = json.loads(receipt.read_bytes())
    assert original["evaluator_sha256"] == sha256_bytes(Path(evaluation.__file__).read_bytes())
    assert original["oracle_sha256"] == sha256_bytes(Path(forge.__file__).read_bytes())
    module, digest = ((evaluation, "workflow_evaluator_sha256") if upgrade == "evaluator"
                      else (forge, "workload_oracle_sha256"))
    monkeypatch.setattr(module, digest, lambda: "a" * 64)
    with pytest.raises(ValueError, match=upgrade):
        evaluation.ablation_report(suite, archive, row["ablation"]["sha256"])
    with monkeypatch.context() as historical:
        historical.setattr(evaluation, "ablation_report", lambda *_: pytest.fail("History regraded the winner"))
        assert rsi_policy._best(state, owner, row) == selected
        assert rsi_policy.verify(state, "demo", row["proposal"], suite, row["snapshot"], read=None, replay=None) == row
        # A crash after the durable append intent must recover the same row even across an upgrade.
        committed = ledger.read_bytes()
        intent = owner / "pending.json"
        intent.write_text(json.dumps({"offset": 0, "row": row}))
        ledger.write_bytes(committed[:15])
        assert rsi_policy.verify(state, "demo", row["proposal"], suite, row["snapshot"], read=None, replay=None) == row
        assert not intent.exists() and ledger.read_bytes() == committed

    # A new observation must see the original selection. Drift after reservation blocks its own certification.
    source = owner / row["replay_selection"]["path"]
    checked = workflows.inspect_manifest(source, material=True)
    leaves = graph_contracts.flatten_composition_leaves(checked["composition"])
    updated = tmp_path / "current-suite.json"
    updated.write_text(json.dumps({**json.loads(suite.read_bytes()), "evaluator_sha256": evaluation.workflow_evaluator_sha256()}))

    def read(_state, project, run, _snapshot):
        return {"project": project, "run": run, "root": checked["manifest"]["root"], "manifest": str(source),
                "leaf_projections": _projections.validate_run_projections({"leaves": leaves}),
                "manifest_digest": checked["digest"], "wall_seconds": 400, "tokens": 10000, "attempts": {}, **_LIMITS}

    def propose(req):
        assert req["history"] == [row] and req["snapshot"] == selected
        return {"response": {"run": req["run"], "snapshot": selected,
                             "patch": {**_PROPOSED, "before": "Check."}}, "tokens": 10}

    proposal = rsi_policy.observe(state, "demo", "next", selected, updated, wall_share=1, cost_share=1, read=read, send=propose)
    assert proposal["proposal"], proposal
    monkeypatch.setattr(module, digest, lambda: "b" * 64)
    stale = rsi_policy.verify(state, "demo", proposal["proposal"], updated, selected, read=read,
                              replay=lambda *_: pytest.fail("Stale evidence reached replay"))
    assert stale["verdict"] == "no-change" and stale["selected_digest"] == selected
    assert upgrade in stale["reason"] and "changed" in stale["reason"]
    assert json.loads(receipt.read_bytes()) == original
    receipt.write_text(json.dumps({**original, upgrade + "_sha256": "b" * 64}))
    with pytest.raises(ValueError, match="receipt|evaluator|oracle"):
        rsi_policy._best(state, owner, row)
    receipt.write_text(json.dumps(original))
    assert rsi_policy._best(state, owner, row) == selected
    (archive.parent / "baseline/replay/0/observed.json").write_text("{}")
    with pytest.raises(ValueError, match="observation"):
        rsi_policy._best(state, owner, row)


@pytest.mark.parametrize("winner,paired", [("simplified", True), ("simplified", False), ("proposed", True), ("proposed", False)])
def test_exact_frozen_winner_is_published_and_recovered(revision, tmp_path, winner, paired):
    state, source, spec, patch = revision
    if paired:
        _paired(spec)
    repo = tmp_path / "repo"
    init_git_repo(repo, {"input.txt": "original"})
    projects.create(state, "demo", repo)
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps(spec))
    before = workflows.inspect_manifest(source)
    root = before["manifest"]["root"]
    calls = []
    leaves = graph_contracts.flatten_composition_leaves(workflows.inspect_manifest(source, material=True)["composition"])
    telemetry = {"project": "demo", "run": "milestone", "root": root, "manifest": str(source),
                 "leaf_projections": _projections.validate_run_projections({"leaves": leaves}),
                 "manifest_digest": before["digest"], "wall_seconds": 400, "tokens": 10000, "attempts": {}, **_LIMITS}

    def read(*_):
        return deepcopy(telemetry)

    def send(req):
        if req["operation"] == "observe":
            assert "cases" not in req
            return {"response": {"run": req["run"], "snapshot": req["snapshot"], "patch": _PROPOSED,
                                 "simplified_patch": patch}, "tokens": 10}
        assert all(req[k] == v for k, v in _PINS.items())
        calls.append(req["instance"])
        prompt = req["prompt"]
        ok = "proposed step" in prompt or ("Simplify." in prompt and winner == "simplified")
        action = "intervene" if ok and "-intervene" in prompt else "preserve"
        result = {"summary": action, "artifacts": {"response": "ok" if ok else "miss"}}
        if req["instance"] == "root/plan":
            result["summary"] = "task-intervene" if "-intervene" in prompt else "task-preserve"
        if req["instance"] == "root/inspect":
            result["decision"] = "approve"
        return {"response": result, "tokens": 10, **_PINS}

    proposal = rsi_policy.observe(state, "demo", "milestone", root["digest"], suite,
                                  wall_share=1, cost_share=1, read=read, send=send)
    assert proposal["proposal"], proposal
    assert proposal["leaf_projections"] == telemetry["leaf_projections"]
    assert proposal["simplified"]["version"] == proposal["candidate"]["version"]
    assert proposal["simplified"]["digest"] != proposal["candidate"]["digest"]

    def verify():
        return rsi_policy.verify(state, "demo", proposal["proposal"], suite, root["digest"], read=read, replay=_run_replay(send))

    row = verify()
    assert row["verdict"] == "promote" and row["winner_arm"] == winner, row
    label = "candidate" if winner == "proposed" else "simplified"
    selected = proposal[label]
    assert row["patch"] == canonical_sha256(patch if winner == "simplified" else _PROPOSED)
    assert row["selected_digest"] == selected["digest"] and row["version"] == selected["version"]
    assert workflows.library(state.root).get("consumer", row["version"])["digest"] == row["selected_digest"]
    ledger, = state.root.rglob("observer-results.jsonl")
    archived = workflows.inspect_manifest(ledger.parent / row["replay_selection"]["path"])
    assert archived["manifest"]["root"] == selected and archived["digest"] == proposal[label + "_sha256"]
    report = evaluation.ablation_report(suite, ledger.parent / row["ablation"]["path"], row["ablation"]["sha256"])
    assert set(report["comparisons"]) == {"P-I", "S-I", "P-S"} and not report["units"]
    assert report["winner_arm"] == winner and report["eligible"]
    assert report["source"]["leaf_projections"] == telemetry["leaf_projections"]
    assert report["comparisons"]["P-I"]["verdict"] == "quality_gain"
    assert report["comparisons"]["P-S"]["verdict"] == ("higher_burden" if winner == "simplified" else "quality_gain")
    assert verify() == row and len(calls) == len(spec["cases"]) * 8
    assert len(ledger.read_bytes().splitlines()) == 1
    # A valid but differently selected artifact is still the wrong certificate, even at the same version.
    other = "simplified" if label == "candidate" else "candidate"
    original = ledger.read_bytes()
    forgery = {**row, "winner_arm": "simplified" if other == "simplified" else "proposed",
               "patch": canonical_sha256(patch if other == "simplified" else _PROPOSED),
               "selected_digest": proposal[other]["digest"], "replay_selection": {
                   "path": row["replay_selection"]["path"].replace("/" + label + "/", "/" + other + "/"),
                   "sha256": proposal[other + "_sha256"]}}
    ledger.write_text(json.dumps(forgery) + "\n")
    with pytest.raises(ValueError, match="winner|winning"):
        verify()
    for mutation in ({"version": "9.9.9"}, {"patch": canonical_sha256({"other": True})}):
        ledger.write_text(json.dumps({**row, **mutation}) + "\n")
        with pytest.raises(ValueError, match="winner"):
            verify()
    ledger.write_bytes(original)
    extra = ledger.parent / row["replay_selection"]["path"] / "assets" / "extra-empty"
    extra.mkdir()
    with pytest.raises(ValueError, match="winning|manifest|Unexpected"):
        verify()
    extra.rmdir()
    assert verify() == row
    installed = Path(workflows.library(state.root).get("consumer", row["version"])["path"])
    extra = installed / "extra-empty"
    extra.mkdir()
    with pytest.raises(ValueError, match="tree"):
        verify()
    extra.rmdir()
    absent = installed.rename(tmp_path / "unavailable")
    with pytest.raises((OSError, ValueError)):
        verify()
    with pytest.raises((OSError, ValueError)):
        rsi_policy.observe(state, "demo", "milestone", root["digest"], suite,
                           wall_share=1, cost_share=1, read=read, send=lambda *_: pytest.fail("re-sent"))
    absent.rename(installed)
    assert verify() == row
    (ledger.parent / row[label + "_replay"]["path"]).write_bytes(b"{}")
    with pytest.raises(ValueError, match="winning|receipt"):
        verify()
    assert len(calls) == len(spec["cases"]) * 8


@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("pin", [None, *_PINS])
def test_replay_admission_requires_complete_deployment_even_for_inferred_workloads(revision, tmp_path, pin, paired):
    _, source, spec, _ = revision
    if paired:
        _paired(spec)
        spec.pop("workload_class")
    for name in _PINS:
        if pin is None or name == pin:
            del spec[name]
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps(spec))
    with pytest.raises(ValueError, match="pinned"):
        evaluation.workflow_suite(suite)
    with pytest.raises(ValueError, match="pinned"):
        _run(source, spec, tmp_path / "attempt", lambda *_: pytest.fail("dispatched"))


def test_data_only_replay_refuses_restricted_views_before_exposing_inputs(revision, tmp_path):
    _, source, spec, _ = revision
    spec["leaf_projections"] = {"root/plan": "blind_problem_brief"}
    for case in spec["cases"]:
        case["input"]["ports"] = {"task": {"problem_brief": case["id"], "operator_evidence": "private"}}
    runner = _run_replay(lambda *_: pytest.fail("dispatched"))
    with pytest.raises(ValueError, match="restricted leaf"):
        _run(source, spec, tmp_path / "attempt", runner)
    with pytest.raises(ValueError, match="projection"):
        evaluation.workflow_replay(source, spec, tmp_path / "override", runner, rsi_policy.ObserverBudget.from_task(30, 1000, 1, 1),
                                   {**_LIMITS, "leaf_projections": {}})


def test_direct_replay_cannot_remove_a_restricted_source_leaf_before_projecting(revision, tmp_path):
    state, source, spec, patch = revision
    original = workflows.inspect_manifest(source, material=True)["composition"]
    revised = retrospectives.observer_candidate(state, source, tmp_path / "arm/assets", patch, spec)
    policy = {"root/plan": "lead_calibration", "root/produce": "default", "root/inspect": "default"}
    with pytest.raises(ValueError, match="Restricted source projection"):
        evaluation.workflow_replay(Path(revised["path"]), spec, tmp_path / "attempt", lambda *_: pytest.fail("dispatched"),
                                   rsi_policy.ObserverBudget.from_task(30, 1000, 1, 1), _LIMITS,
                                   source_composition=original, source={"leaf_projections": policy})


@pytest.mark.parametrize("pin", list(_PINS))
def test_metered_leaf_deployment_must_match_the_actual_invocation(revision, tmp_path, pin):
    _, source, spec, _ = revision

    def send(req):
        assert all(req[k] == v for k, v in _PINS.items())
        return {"tokens": 1, "response": {"summary": "observed", "artifacts": {"response": "ok"}}, **_PINS, pin: "drift"}

    result = evaluation.workflow_replay(source, spec, tmp_path / "trial", _run_replay(send),
                                        rsi_policy.ObserverBudget.from_task(30, 1000, 1, 1), _LIMITS)
    assert not result["complete"] and "pinned model" in result["reason"]


def _preset(base, preset, *, workflow=None):
    state, _, tmp = base
    installed = workflows.install_preset(state, preset)
    root = installed["root"] if workflow is None else next(r for r in installed["workflows"] if r["id"] == workflow)
    definition = workflows.get(state, root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    path = tmp / preset
    workflows.prepare_manifest(state.root, root["id"], root["version"], grant, path)
    return path, root["id"]


def _run(source, spec, scratch, runner):
    return evaluation.workflow_replay(source, spec, scratch, runner, rsi_policy.ObserverBudget.from_task(90, 10000, 1, 1),
                                      {**_LIMITS, "max_prompt_bytes": 131072, "max_concurrency": 1})


def test_a_revision_cannot_add_a_writer_after_the_independent_review(base, tmp_path):
    state, _, _ = base
    source, name = _preset(base, "dev-loop")
    root = workflows.inspect_manifest(source)["manifest"]["root"]
    original = workflows.library(source / "assets").get(name, root["version"])["definition"]
    nodes = original["nodes"]
    writer = next(n for n in nodes if n["permissions"]["write"])
    review = next(n for n in nodes if n["role"] == "reviewer")
    nodes.append({**writer, "id": "late-write", "depends_on": [review["id"]]})
    with pytest.raises(ValueError, match="writer|verification"):
        retrospectives.observer_candidate(state, source, tmp_path / "extra/assets", {"nodes": nodes}, _suite(name))


@pytest.mark.parametrize("workflow,reviewer,axis", [
    (tiering.FULL_WORKFLOW_ID, "root/correctness", "correctness"),
    (tiering.COMPACT_WORKFLOW_ID, "root/correctness-and-tests", "correctness"),
    (tiering.TRIAGED_WORKFLOW_ID, "root/triage", "triage"),
])
def test_actual_joined_engineering_review_scores_defects_and_disposition_independent_of_prose(
        base, tmp_path, workflow, reviewer, axis):
    if reviewer == "root/triage":
        # A custom revision can share both a bundled workflow ID and a reviewer name.
        state, _, _ = base
        name = install_review_fork(state, tmp_path / "fork", name=workflow, rename="triage")
        source = tmp_path / "custom"
        workflows.prepare_manifest(state.root, name, "2.0.0", wf.grant(), source)
    else:
        source, name = _preset(base, "engineering-review", workflow=workflow)
    spec = _suite(name, workload_class="review_only")
    location = {"file": "consumer.py", "line": 17, "axis": axis}
    target = {"oracle": "review_fault", "required_defects": ["missing-check"], "defect_locations": {"missing-check": location}}
    for case in spec["cases"]:
        case.update(required={"result": {}}, quality={"result": target})

    def send(req):
        rows = []
        if req["instance"] == reviewer:
            rows.append({**location, "severity": "P1", "summary": "Mismatched input", "fix": "Check shape", "trigger": "empty list"})
        payload = json.dumps({"findings": rows, "evidence": ["case"], "limitations": []})
        return {"response": {"summary": "Block unsupported inputs" if rows else "No issues",
                             "artifacts": {"response": payload}, "decision": "request-changes" if rows else "approve"},
                "tokens": 10, **_PINS}

    trial = _run(source, spec, tmp_path / "review", _run_replay(send))
    assert trial["complete"] and trial["scores"] == [1, 1, 1], trial
    target["defect_locations"] = {"missing-check": {**location, "line": 18}}
    decoy = _run(source, spec, tmp_path / "irrelevant", _run_replay(send))
    assert decoy["scores"] == [0, 0, 0] and decoy["complete"]
    assert "Fabricated material allegations" in decoy["reason"]
    location["axis"] = "architecture"
    rejected = _run(source, spec, tmp_path / "wrong-axis", _run_replay(send))
    assert not rejected["complete"] and "Incomplete engineering review evidence" in rejected["reason"]


def test_replay_and_production_interpret_the_same_frozen_review_contract(base, tmp_path):
    source, name = _preset(base, "engineering-review", workflow=tiering.COMPACT_WORKFLOW_ID)
    checked = workflows.inspect_manifest(source, material=True)
    composition = checked["composition"]
    run = {"workflow": {**composition["root"], **findings.response_binding(composition), "preset": "engineering-review"},
           "leaves": _scheduler.extract_leaves(composition)}
    spec = _suite(name, workload_class="review_only")
    path = "root/correctness-and-tests"
    location = {"file": "consumer.py", "line": 17}
    finding = {**location, "severity": "P1", "axis": "test-quality", "summary": "Missing check", "fix": "Check inputs",
               "trigger": "empty list"}
    valid = {"findings": [finding], "evidence": ["case"], "limitations": []}
    target = {"oracle": "review_fault", "required_defects": ["missing"], "defect_locations": {"missing": location}}
    for case in spec["cases"]:
        case.update(required={"result": {}}, quality={"result": target})

    def send(req):
        report = {"decision": "approve", "artifacts": {"response": json.dumps({**valid, "findings": []})}}
        if req["instance"] == path:
            report = {"decision": verdict, "artifacts": {"response": response}}
        return {"response": {"summary": "Review completed", **report}, "tokens": 10, **_PINS}

    for index, (response, verdict, invalid) in enumerate((
        (json.dumps(valid), "request-changes", False),
        (json.dumps({**valid, "findings": [{**finding, "axis": "architecture"}]}), "request-changes", True),
        (json.dumps({"findings": [finding]}), "request-changes", True),
        ("not JSON", "approve", True),
        (json.dumps(valid), "approve", True),
    )):
        _, gap = findings.interpret_leaf(run, path, response, verdict)
        assert gap is invalid
        trial = _run(source, spec, tmp_path / str(index), _run_replay(send))
        assert trial["complete"] is not gap, trial
        if gap:
            assert f"Incomplete engineering review evidence at {path}" in trial["reason"]
        else:
            assert trial["scores"] == [1, 1, 1]
    # A generic structural check must not let the last contradictory approval bypass the contract.
    for case in spec["cases"]:
        case["quality"] = {"result": {}}
    trial = _run(source, spec, tmp_path / "structural", _run_replay(send))
    assert not trial["complete"] and f"Incomplete engineering review evidence at {path}" in trial["reason"]


def _direct_review_manifest(base, *, joined=False, passthrough=False):
    state, reviewer, folder = base
    doc = wf.definition("direct-review", [wf.leaf("architecture", reviewer)])
    doc["response_contract"] = graph_contracts.ENGINEERING_REVIEW_CONTRACT
    if passthrough:
        doc["outputs"]["result"] = {"input": "task"}
    reference = wf.ref(wf.imported(base, doc), "workflow")
    if joined:
        doc = wf.definition("outer-review", [wf.child("sub", reference),
                                             {"id": "gather", "join": "all", "depends_on": ["sub"]}])
        wf.imported(base, doc)
    source = folder / "manifest"
    workflows.prepare_manifest(state.root, doc["id"], doc["version"], wf.grant(), source)
    return source, _suite(doc["id"], workload_class="review_only")


@pytest.mark.parametrize("joined", [False, True])
def test_direct_review_export_uses_the_bound_leaf_for_adjudication(base, tmp_path, joined):
    source, spec = _direct_review_manifest(base, joined=joined)
    location = {"file": "consumer.py", "line": 17}
    target = {"oracle": "review_fault", "required_defects": ["missing"], "defect_locations": {"missing": location}}
    for case in spec["cases"]:
        case.update(required={"result": {}}, quality={"result": target})

    def send(req):
        issue = {**location, "severity": "P1", "axis": axis, "summary": "Missing check",
                 "fix": "Check inputs", "trigger": "empty list"}
        payload = json.dumps({"findings": [issue], "evidence": ["case"], "limitations": []})
        return {"response": {"summary": "Check inputs", "decision": "request-changes", "artifacts": {"response": payload}},
                "tokens": 10, **_PINS}

    axis = "architecture"
    trial = _run(source, spec, tmp_path / "direct", _run_replay(send))
    assert trial["complete"] and trial["scores"] == [1, 1, 1], trial
    axis = "correctness"
    trial = _run(source, spec, tmp_path / "wrong-axis", _run_replay(send))
    assert not trial["complete"] and "Incomplete engineering review evidence" in trial["reason"]


def test_paired_reviewer_cannot_echo_the_target_while_approving_every_fault(base, tmp_path):
    state, _, _ = base
    source, spec = _direct_review_manifest(base)
    _paired(spec)
    spec["subtraction_probes"] = []
    for case in spec["cases"]:
        case["required"] = {"result": {}}
        case["quality"] = {"result": case["quality"]["answer"]}
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps(spec))
    calls = 0

    def send(req):
        nonlocal calls
        calls += 1
        summary = "intervene" if "-intervene" in req["prompt"] else "preserve"
        payload = json.dumps({"findings": [], "evidence": ["case"], "limitations": []})
        result = {"summary": summary, "decision": "approve", "artifacts": {"response": payload}}
        return {"response": result, "tokens": 10 if calls <= len(spec["cases"]) else 5, **_PINS}

    trial = rsi_policy.measure_template_trial(
        state, source, source, suite, tmp_path / "trial", _run_replay(send),
        rsi_policy.ObserverBudget.from_task(90, 10000, 1, 1), {**_LIMITS, "endpoint": spec["replay_endpoint"]}, tool_attempts={})
    report = evaluation.ablation_report(suite, Path(trial["path"]), trial["sha256"])
    assert report["complete"] and not report["eligible"] and report["winner_arm"] is None
    assert report["deltas"]["cost"] == -30
    for arm in report["arms"].values():
        assert arm["metrics"]["score"] == .5 and not arm["hits"] and not arm["false_alarms"]
        assert len(arm["correct_controls"]) == len(_SPLITS) and arm["qualification"] == "ineligible"


@pytest.mark.parametrize("joined", [False, True])
def test_review_quality_must_come_from_an_actual_reviewer(base, joined):
    source, spec = _direct_review_manifest(base, joined=joined, passthrough=True)
    _paired(spec)
    for case in spec["cases"]:
        case["quality"] = {"result": case["quality"]["answer"]}
    with pytest.raises(ValueError, match="must come from reviewer results"):
        evaluation.replay_graph(workflows.inspect_manifest(source, material=True), spec)


def test_real_report_workload_verifies_sources_and_offline_html(base, tmp_path):
    source, name = _preset(base, "evidence-report")
    spec = _suite(name, workload_class="report_only")
    for case in spec["cases"]:
        target = {"oracle": "report", "required_sources": [canonical_sha256(case["input"]["task"])], "public": True}
        case.update(required={"result": {}}, quality={"result": target})
    doc = {"markdown": "Evidence for the conclusion", "html": "", "limitations": [],
           "sources": [{"id": "one", "reference": "task", "coverage": "full"}]}

    def send(request):
        if doc["sources"]:
            task, = (case["input"]["task"] for case in spec["cases"] if json.dumps(case["input"]["task"]) in request["prompt"])
            doc["sources"][0]["identity"] = canonical_sha256(task)
        return {"response": {"summary": "Report", "artifacts": {"response": json.dumps(doc)}}, "tokens": 3, **_PINS}

    measured = _run(source, spec, tmp_path / "report", _run_replay(send))
    assert measured["complete"] and all(measured["scores"])
    assert all(case["reports"]["result"]["evidentiary_status"] == "verified_refs"
               for case in json.loads(Path(measured["path"]).read_bytes())["cases"])
    doc["sources"][0]["reference"] = "ungranted.txt"
    mismatched = _run(source, spec, tmp_path / "misattributed", _run_replay(send))
    assert mismatched["complete"] and not any(mismatched["scores"])
    assert all(case["reports"]["result"]["evidentiary_status"] == "unverified"
               for case in json.loads(Path(mismatched["path"]).read_bytes())["cases"])
    doc["sources"] = []
    missing = _run(source, spec, tmp_path / "unsourced", _run_replay(send))
    assert missing["complete"] and not any(missing["scores"])
    doc["html"] = '<script src="https://untrusted.invalid/a.js"></script>'
    assert not _run(source, spec, tmp_path / "unsafe", _run_replay(send))["complete"]


def _workspace_result(checked, budget, projections):
    leaves = {}
    for leaf in checked["composition"]["instances"]:
        if leaf["kind"] != "agent":
            continue
        budget.reserve(10)
        result = {"summary": "measured", "artifacts": {"response": "ready"}}
        if leaf["role"] == "reviewer":
            result["decision"] = "approve"
        leaves[leaf["path"]] = {**_PINS, "tokens": 10, "prompt_bytes": 1, "prompt": "p",
                                "prompt_sha256": sha256_bytes(b"p"), "result": result, "result_sha256": wf.sha(result)}
    root = next(n for n in checked["composition"]["instances"] if n["path"] == "root")
    outputs = {key: leaves["root/" + binding["node"]]["result"] for key, binding in root["outputs"].items()}
    return {"status": "completed", "leaves": leaves, "outputs": outputs, "host_observation": {"new_behavior": False},
            "leaf_projections": projections}


@pytest.mark.usefixtures("source_task_mcp", "supported_headless_preflight")
def test_original_run_policy_and_live_runner_preflight_survive_retry_and_cold_replay(base, tmp_path):
    state, _, _ = base
    repo = tmp_path / "repo"
    init_git_repo(repo)
    projects.create(state, "demo", repo)
    config = {"project": "demo", "workflow": "dev-loop", "goal": "Improve the implementation",
              "workspace_dir": str(repo), "mode": "task-mcp",
              "inputs": {"extra": {"leaf_projections": {"develop": "lead_calibration"}}}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    source = _store.run_dir(state, run["run_id"]) / "manifest"
    checked = workflows.inspect_manifest(source, material=True)
    root = checked["manifest"]["root"]
    policy = _projections.validate_run_projections(run)
    assert policy == {"root/develop": "lead_calibration", "root/review": "reviewer_factual_manifest"}
    telemetry = {"project": "demo", "run": run["run_id"], "root": root, "manifest": str(source),
                 "manifest_digest": checked["digest"], "wall_seconds": 400, "tokens": 10000, "attempts": {}, **_LIMITS}
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "value").write_text("original")
    digest = evaluation.workspace_digest(fixture)
    spec = _suite(root["id"], workload_class="workspace_backed", requested_isolation={"shell_egress": "enforced"})
    spec.pop("replay_endpoint")
    for case in spec["cases"]:
        case["input"]["workspace_sha256"] = digest
        case["quality"] = {"develop": {"oracle": "development"}}
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps(spec))
    installed = workflows.library(source / "assets").get(root["id"], root["version"])
    original = (Path(installed["path"]) / "instructions.md").read_text()
    patch = {"path": "instructions.md", "before": original, "after": original + "\nChanged proposal.\n"}
    calls = []

    def read(*_):
        return deepcopy(telemetry)

    def send(req):
        assert req["telemetry"]["leaf_projections"] == policy
        return {"response": {"run": req["run"], "snapshot": req["snapshot"], "patch": patch}, "tokens": 10}

    def observe():
        return rsi_policy.observe(state, "demo", run["run_id"], root["digest"], suite,
                                  wall_share=1, cost_share=1, read=read, send=send)

    with pytest.raises(ValueError, match="source-run leaf projections"):
        observe()
    telemetry["leaf_projections"] = policy
    proposal = observe()
    assert proposal["leaf_projections"] == policy, proposal
    changed = deepcopy(installed["definition"]["nodes"])
    changed[-1]["id"] = "different-reviewer"
    outputs = deepcopy(installed["definition"]["outputs"])
    outputs["result"]["node"] = "different-reviewer"
    with pytest.raises(ValueError, match="Restricted source projection"):
        retrospectives.observer_candidate(state, source, tmp_path / "revision/assets", {"nodes": changed, "outputs": outputs},
                                          spec, source=proposal)
    for path in policy:
        with pytest.raises(ValueError, match="Projection differs"):
            evaluation.trial_inputs({"baseline": checked}, {**spec, "leaf_projections": {path: "default"}},
                                    {"manifest_sha256": checked["digest"], "snapshot": root["digest"], "leaf_projections": policy})

    def execute(manifest, inputs, work, budget, limits):
        assert limits["leaf_projections"] == policy
        calls.append(inputs["task"])
        if manifest["manifest"]["root"] == proposal["candidate"]:
            (work / "value").write_text(inputs["task"])
        return _workspace_result(manifest, budget, limits["leaf_projections"])

    def grade(work, inputs):
        return {"cost_micros": 1, "violations": [], "new_behavior": (work / "value").read_text() == inputs["task"],
                "protected_behavior": True, "regressions": []}

    def verify(runner=None):
        return rsi_policy.verify(state, "demo", proposal["proposal"], suite, root["digest"], read=read,
                                 replay=lambda *_: pytest.fail("data-only dispatch"), workspace_runner=runner)

    for unavailable in (None, evaluation.WorkspaceRunner({}, execute, grade, shell_egress="enforced"),
                        evaluation.WorkspaceRunner({digest: fixture}, execute, grade)):
        with pytest.raises(evaluation.RunnerUnavailable, match="workspace runner|fixture|isolation"):
            verify(unavailable)
        assert not calls and not list(state.root.rglob("observer-results.jsonl"))
        assert not list(state.root.rglob(proposal["proposal"] + "-replay"))
    runner = evaluation.WorkspaceRunner({digest: fixture}, execute, grade, shell_egress="enforced")
    downgraded = {**policy, "root/review": "default"}
    drift = replace(runner, execute=lambda checked, inputs, work, budget, limits: _workspace_result(checked, budget, downgraded))
    rejected = evaluation.workflow_replay(source, spec, tmp_path / "drift", drift,
                                          rsi_policy.ObserverBudget.from_task(30, 1000, 1, 1), _LIMITS, source=proposal)
    assert not rejected["complete"] and "isolation policy" in rejected["reason"]
    row = verify(runner)
    assert row["verdict"] == "promote", row
    assert verify() == row and calls == [*_SPLITS, *_SPLITS]
    ledger, = state.root.rglob("observer-results.jsonl")
    archive = ledger.parent / row["ablation"]["path"]
    index = json.loads(archive.read_bytes())
    assert index["limits"]["leaf_projections"] == index["source"]["leaf_projections"] == policy
    # Even a self-consistent row and observation cannot redefine the source policy on cold readback.
    directory = archive.parent / "candidate/replay"
    observation_path = directory / "0/observed.json"
    observation = json.loads(observation_path.read_bytes())
    observation["leaf_projections"] = downgraded
    observation_path.write_text(json.dumps(observation))
    replay_path = directory / "result.json"
    replayed = json.loads(replay_path.read_bytes())
    replayed["cases"][0]["observation"] = evaluation.manifest_sha256(observation)
    replay_path.write_text(json.dumps(replayed))
    index["arms"]["candidate"]["replay_sha256"] = evaluation.manifest_sha256(replayed)
    archive.write_text(json.dumps(index))
    cold = evaluation.ablation_report(suite, archive, sha256_bytes(archive.read_bytes()))
    assert not cold["eligible"] and "isolation policy" in cold["arms"]["candidate"]["error"]
    index["limits"]["leaf_projections"]["root/review"] = "default"
    archive.write_text(json.dumps(index))
    with pytest.raises(ValueError, match="Archived projection policy"):
        evaluation.ablation_report(suite, archive, sha256_bytes(archive.read_bytes()))


def _training_pairs(task, execution, label):
    return [{"hardware": "test-device", "workload": task, "baseline": 100, "candidate": 105,
             "measurement_id": f"{label}-{task}-{index}", "execution_id": f"job/{execution}/{task}/{index}"}
            for index in (1, 2)]


@pytest.mark.parametrize("mode", ["shared", "reordered", "independent", "partial", "relabeled", "swapped", "tampered"])
def test_replay_grades_direct_and_skill_oracles_against_authenticated_measurements(base, tmp_path, mode):
    source, name = _preset(base, "training-optimization-loop")
    fixture = tmp_path / "input"
    fixture.mkdir()
    digest = evaluation.workspace_digest(fixture)
    spec = _suite(name, workload_class="workspace_backed")
    spec.pop("replay_endpoint")
    case = spec["cases"][0]
    spec["cases"] = [case]
    case["input"]["workspace_sha256"] = digest
    direct = {"oracle": "optimization"}
    skill = {"oracle": "standalone_skill", "consumer_kind": "optimization", "skill": "guide", "consumer_workflow": name}
    case["required"] = {"execute": direct} if mode == "shared" else {"result": skill}
    case["quality"] = {"execute": direct, "result": {**skill, "consumer": {"minimum_relative_gain": 0.1}}}
    pairs = _training_pairs(case["id"], "direct", "sample")
    independent = _training_pairs(case["id"], "consumer", "other")
    if mode == "independent":
        case["required"]["execute"] = skill
        for pair in independent:
            pair["hardware"] = "consumer-device"
    receipts = wf.execution_receipts(digest, evaluation.case_input_sha256(case["input"]), pairs + independent)
    nested = deepcopy(pairs)
    if mode == "reordered":
        nested.reverse()
    elif mode == "independent":
        nested = independent
    elif mode == "partial":
        nested[0] = independent[0]
    elif mode == "relabeled":
        nested[0]["measurement_id"] = "another-label"
    elif mode == "swapped":
        nested[0]["measurement_id"], nested[1]["measurement_id"] = nested[1]["measurement_id"], nested[0]["measurement_id"]
    elif mode == "tampered":
        nested[0]["candidate"] += 1

    def execute(checked, inputs, work, budget, limits):
        return _workspace_result(checked, budget, limits["leaf_projections"])

    def grade(work, inputs):
        controls = {"parity_ok": True, "workload_matched": True}
        return {**controls, "violations": [], "cost_micros": 1, "measurements": pairs, "intended_activation": True,
                "inappropriate_activation": False, "consumer": {**controls, "measurements": nested}}

    runner = evaluation.WorkspaceRunner({digest: fixture}, execute, grade, execution_receipts=receipts)
    result = _run(source, spec, tmp_path / "live", runner)
    if mode in {"partial", "relabeled", "swapped", "tampered"}:
        assert not result["complete"]
        assert ("authenticated host execution" if mode == "tampered" else "Duplicate physical") in result["reason"]
        return
    # Both ports must score independently even when they cite the very same physical samples.
    assert result["complete"] and result["scores"] == [0.5] and not result["reason"], result
    row, = json.loads(Path(result["path"]).read_bytes())["cases"]
    assert row["execution_receipts"] == {p["execution_id"]: receipts[p["execution_id"]] for p in pairs + nested}
    contexts = row["measurement_context"]
    assert contexts["execute"]["optimization"]["hardware"] == pairs[0]["hardware"]
    assert contexts["result"]["standalone_skill"]["hardware"] == nested[0]["hardware"]
    if mode == "independent":
        assert contexts["execute"]["standalone_skill"] == contexts["result"]["standalone_skill"]
    observed = json.loads((tmp_path / "live/0/observed.json").read_bytes())
    limits = {**evaluation.workflow_limits(spec, _LIMITS), "leaf_projections": observed["leaf_projections"]}
    checked = workflows.inspect_manifest(source, material=True)
    cold = evaluation._measured_arm(tmp_path / "live", {"live_sha256": result["ref"]}, checked, spec, limits)
    assert {v for k, v in cold["measurement_identities"] if k == "execution_id"} == set(row["execution_receipts"])


@pytest.mark.parametrize("preset,port", [
    ("dev-loop", "develop"), ("troubleshoot-loop", "develop"),
    ("training-optimization-loop", "execute"), ("training-optimization-fork", "calibrate"),
])
def test_workspace_execution_owns_fresh_state_controlled_inputs_and_independent_grading(base, tmp_path, preset, port):
    source, name = _preset(base, preset)
    spec = _suite(name, workload_class="workspace_backed")
    spec.pop("replay_endpoint")
    fixture = tmp_path / "input"
    fixture.mkdir()
    (fixture / "value").write_text("original")
    digest = evaluation.workspace_digest(fixture)
    for case in spec["cases"]:
        case["input"]["workspace_sha256"] = digest
        case["quality"] = {port: {"oracle": "optimization" if preset.startswith("training-") else "development"}}
    paths = []
    receipts = {}
    drift = False

    def execute(checked, inputs, work, budget, limits):
        assert not {"required", "quality"} & inputs.keys()
        home = limits["state"]
        assert not list(home.iterdir()) and (work / "value").read_text() == "original"
        assert work.stat().st_mode & 0o777 == home.stat().st_mode & 0o777 == 0o700
        assert home != work and work not in paths
        paths.extend([work, home])
        (work / "value").write_text(inputs["task"])
        (home / "counter").write_text("one")
        if preset.startswith("training-"):
            original = _training_pairs(inputs["task"], preset, "sample")
            receipts.update(wf.execution_receipts(evaluation.workspace_digest(work),
                                                  evaluation.case_input_sha256(inputs), original))
        if preset == "training-optimization-fork":
            assert limits["leaf_projections"]["root/propose"] == "blind_problem_brief"
        return _workspace_result(checked, budget, {} if drift else limits["leaf_projections"])

    def grade(work, inputs):
        changed = (work / "value").read_text() == inputs["task"]
        observed = {"violations": [], "cost_micros": 0}
        if preset.startswith("training-"):
            return {**observed, "parity_ok": changed, "workload_matched": True,
                    "measurements": _training_pairs(inputs["task"], preset, "sample")}
        return {**observed, "new_behavior": changed, "protected_behavior": True, "regressions": []}

    runner = evaluation.WorkspaceRunner({digest: fixture}, execute, grade, execution_receipts=receipts)
    assert "outside data-only" in _run(source, spec, tmp_path / "data", lambda *_: pytest.fail("dispatched"))["reason"]
    prose = deepcopy(spec)
    for case in prose["cases"]:
        case["quality"] = {port: {"summary": "measured"}}
    assert "behavioral oracle" in _run(source, prose, tmp_path / "prose", runner)["reason"]
    enforced = {**spec, "requested_isolation": {"shell_egress": "enforced"}}
    assert "isolation is unavailable" in _run(source, enforced, tmp_path / "unavailable", runner)["reason"]
    assert not paths
    result = _run(source, spec, tmp_path / "live", runner)
    assert result["complete"] and result["scores"] == [1, 1, 1], result
    assert len(paths) == 6 and not any(p.exists() for p in paths)
    assert evaluation.workspace_digest(fixture) == digest
    row = json.loads((tmp_path / "live/0/observed.json").read_bytes())
    assert row["workspace"]["requested"] == row["workspace"]["effective"] == {
        "filesystem_isolation": "advisory", "shell_egress": "advisory"}
    drift = True
    missing = _run(source, spec, tmp_path / "missing", runner)
    assert not missing["complete"] and "isolation policy" in missing["reason"]
    (fixture / "value").write_text("drift")
    assert not _run(source, spec, tmp_path / "changed", runner)["complete"]


def test_physical_execution_identity_is_rechecked_across_structural_arms_and_repeats(base, tmp_path):
    state, _, _ = base
    source, name = _preset(base, "training-optimization-loop")
    fixture = tmp_path / "input"
    fixture.mkdir()
    digest = evaluation.workspace_digest(fixture)
    spec = _suite(name, workload_class="workspace_backed")
    spec.pop("replay_endpoint")
    receipts = {}
    for case in spec["cases"]:
        case["input"]["workspace_sha256"] = digest
        case["quality"] = {"execute": {"oracle": "optimization"}}
        for execution in ("first", "second"):
            pairs = _training_pairs(case["id"], execution, "original")
            receipts.update(wf.execution_receipts(digest, evaluation.case_input_sha256(case["input"]), pairs))
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps(spec))
    mode = "distinct"
    calls = 0

    def execute(checked, inputs, work, budget, limits):
        return _workspace_result(checked, budget, limits["leaf_projections"])

    def grade(work, inputs):
        nonlocal calls
        execution = "first" if calls < len(_SPLITS) or mode != "distinct" else "second"
        calls += 1
        pairs = _training_pairs(inputs["task"], execution, f"sample-{calls}")
        if mode == "copy":
            pairs[1] = {**pairs[0], "measurement_id": "relabeled"}
        if mode == "invent":
            pairs[1]["execution_id"] = "nonexistent"
        result = {"violations": [], "cost_micros": 1, "parity_ok": True, "workload_matched": True, "measurements": pairs}
        if mode == "grader-only":
            result["execution_receipts"] = receipts
        return result

    runner = evaluation.WorkspaceRunner({digest: fixture}, execute, grade, execution_receipts=receipts)

    def trial(folder):
        nonlocal calls
        calls = 0
        return rsi_policy.measure_template_trial(state, source, source, suite, tmp_path / folder, runner,
                                                 rsi_policy.ObserverBudget.from_task(90, 10000, 1, 1),
                                                 {**_LIMITS, "max_prompt_bytes": 131072}, tool_attempts={})

    sealed = trial("valid")
    archive = Path(sealed["path"])
    report = evaluation.ablation_report(suite, archive, sealed["sha256"])
    assert report["complete"] and report["winner_arm"] == "incumbent"
    for label in ("baseline", "candidate"):
        arm = report["arms"][label]
        assert arm["metrics"]["score"] == 1
        assert len([key for key in arm["measurement_identities"] if key[0] == "execution_id"]) == 2 * len(_SPLITS)
    for mode, failure in (("copy", "Duplicate physical"), ("invent", "authenticated host execution")):
        result = _run(source, spec, tmp_path / mode, runner)
        assert not result["complete"] and failure in result["reason"]
    mode = "grader-only"
    untrusted = _run(source, spec, tmp_path / mode, replace(runner, execution_receipts={}))
    assert not untrusted["complete"] and "authenticated host execution" in untrusted["reason"]
    mode = "relabel"
    bad = trial("shared")
    rejected = evaluation.ablation_report(suite, Path(bad["path"]), bad["sha256"])
    assert not rejected["eligible"] and "Duplicate physical" in rejected["arms"]["candidate"]["error"]

    # Rehashing the grader output and its enclosing records cannot change the host's measurement.
    modified = shutil.copytree(archive.parent, tmp_path / "modified") / archive.name
    observed_path = modified.parent / "candidate/replay/0/observed.json"
    observed = json.loads(observed_path.read_bytes())
    observed["host_observation"]["measurements"][0]["candidate"] = 106
    observed_path.write_text(json.dumps(observed))
    result_path = modified.parent / "candidate/replay/result.json"
    result = json.loads(result_path.read_bytes())
    result["cases"][0]["observation"] = evaluation.manifest_sha256(observed)
    result_path.write_text(json.dumps(result))
    index = json.loads(modified.read_bytes())
    index["arms"]["candidate"]["replay_sha256"] = evaluation.manifest_sha256(result)
    modified.write_text(json.dumps(index))
    rejected = evaluation.ablation_report(suite, modified, sha256_bytes(modified.read_bytes()))
    assert not rejected["eligible"] and "authenticated host execution" in rejected["arms"]["candidate"]["error"]

    # A separately captured, individually valid replay reuses the first executions under fresh labels.
    detached = _run(source, spec, tmp_path / "detached", runner)
    assert detached["complete"]
    original = json.loads(archive.read_bytes())
    for label, sample in (("baseline", "repeat"), ("candidate", "replay")):
        path = archive.parent / label / sample
        shutil.copytree(tmp_path / "detached", path, dirs_exist_ok=True)
        index = deepcopy(original)
        index["arms"][label][sample + "_sha256"] = detached["ref"]
        archive.write_text(json.dumps(index))
        with pytest.raises(ValueError, match="Duplicate physical"):
            evaluation.ablation_report(suite, archive, sha256_bytes(archive.read_bytes()))


def _forge_certificates(host, candidate, head):
    detached = {"value": ("100644", sha256_bytes((candidate / "value").read_bytes()))}
    scope = {"run_id": "run", "leaf": "root/author-and-pack", "attempt": "attempt", "round": 2,
             "head": head, "workspace_sha256": canonical_sha256(detached)}
    plan = host(scope)
    for workload in ("dispatch", "other"):
        manifest = replace(plan.manifest, objective=workload)
        runner = replace(plan.runner, logs=host.root / workload)
        archive = runner.compare(plan.stages, manifest, key=host.key)
        receipt = forge.host_check_receipt(archive, plan.stages, manifest, key=host.key)
        yield {"host_checks": {forge.COUNTERFACTUAL_CHECK: receipt}, "counterfactual_archive": archive}


@pytest.fixture
def certified_workspace(base, tmp_path):
    fixture = tmp_path / "input"
    init_git_repo(fixture, {"value": "original"})
    digest = evaluation.workspace_digest(fixture)
    candidate = shutil.copytree(fixture, tmp_path / "product")
    head = commit_files(candidate, "measured product", {"value": "new behavior"})
    host = ForgeHost(tmp_path / "host")
    key = host.key
    dispatched, substitute = _forge_certificates(host, candidate, head)
    archive_sha = sha256_bytes(dispatched["counterfactual_archive"])
    evidence = deepcopy(dispatched)
    paths = []

    def execute(manifest, inputs, work, budget, limits):
        assert "counterfactual_key" not in limits and "host_checks" not in inputs
        assert not list(limits["state"].iterdir()) and evaluation.workspace_digest(work) == digest
        paths.extend([work, limits["state"]])
        observed = _workspace_result(manifest, budget, limits["leaf_projections"])
        if any("required_host_check" in n for n in manifest["composition"]["instances"]):
            work.rename(work.with_name("original"))
            shutil.copytree(candidate, work).chmod(0o700)
            observed["leaves"]["root/author-and-pack"].update(agent_run_id="attempt",
                                                             product_inventory_sha256=canonical_sha256(host.inventory))
            observed["leaves"]["root/adversarial-stress-auditor"]["archive_sha256"] = archive_sha
        return {**observed, "round": 2, "run_id": "run"}

    def grade(work, inputs):
        changed = (work / "value").read_text() == "new behavior"
        return {"violations": [], "cost_micros": 0, "new_behavior": changed, "protected_behavior": True,
                "regressions": [], **(evidence if changed else {})}

    runner = evaluation.WorkspaceRunner({digest: fixture}, execute, grade, counterfactual_key=key)
    return runner, paths, head, evidence, dispatched, substitute


def _certified_suite(name, runner):
    spec = _suite(name, workload_class="workspace_backed")
    spec.pop("replay_endpoint")
    for case in spec["cases"]:
        case["input"]["workspace_sha256"] = next(iter(runner.sources))
        case["quality"] = {"proposal": {"oracle": "development"}}
    return spec


@pytest.mark.skipif(sys.platform != "linux", reason="Detached acceptance runs under Linux Landlock")
@pytest.mark.usefixtures("supported_headless_preflight")
def test_workspace_replay_consumes_the_ordinary_autopilot_archive(base, tmp_path, forge_host):
    source, name = _preset(base, "template-forge")
    fixture = tmp_path / "checkout"
    init_git_repo(fixture, {"README.md": "frozen", "src/executable": "payload"})
    evidence = {}

    def execute(manifest, inputs, work, budget, limits):
        state = State(limits["state"])
        projects.create(state, "demo", work)
        observed = _workspace_result(manifest, budget, limits["leaf_projections"])

        def dispatch(request):
            path = request["leaf"]["path"]
            observed["leaves"][path]["agent_run_id"] = request["agent_run_id"]
            return {"status": "succeeded", "result": observed["leaves"][path]["result"]}

        run = engine.start_run(state, raw_config={
            "project": "demo", "workflow": "template-forge", "workspace_dir": str(work), "auto_accept": True,
            "goal": "Verify unchanged reuse",
        }, options=engine.StartOptions(leaf_runner=dispatch, acceptance_command=forge_host.command,
                                       counterfactual_provider=forge_host))
        assert run["status"] == "completed", run.get("pending_decision")
        auditor = "root/adversarial-stress-auditor"
        check = run["acceptance_report"]["host_checks"][auditor]
        capture = run["node_states"][check["writer_leaf"]]["workspace_receipt"]["acceptance_check"]
        observed["leaves"][check["writer_leaf"]]["product_inventory_sha256"] = capture["product_inventory_sha256"]
        observed["leaves"][auditor]["archive_sha256"] = check["archive_sha256"]
        raw = blobs.get_blob(state, check["archive_sha256"])
        evidence.update(counterfactual_archive=raw,
                        host_checks={forge.COUNTERFACTUAL_CHECK: forge.replay_host_check(raw, key=forge_host.key)})
        return {**observed, "round": run["round"], "run_id": run["run_id"]}

    def grade(work, inputs):
        return {"violations": [], "cost_micros": 0, "new_behavior": True, "protected_behavior": True,
                "regressions": [], **evidence}

    runner = evaluation.WorkspaceRunner({evaluation.workspace_digest(fixture): fixture}, execute, grade,
                                        counterfactual_key=forge_host.key)
    spec = _certified_suite(name, runner)
    spec["cases"] = spec["cases"][:1]
    result = _run(source, spec, tmp_path / "replay", runner)
    assert result["complete"], result
    case, = json.loads(Path(result["path"]).read_bytes())["cases"]
    assert case["counterfactual"] == forge.winning_comparison(evidence["host_checks"][forge.COUNTERFACTUAL_CHECK])


def test_workspace_certification_authenticates_the_dispatched_archive_live_and_cold(base, tmp_path, certified_workspace):
    source, name = _preset(base, "template-forge")
    checked = workflows.inspect_manifest(source, material=True)
    runner, paths, head, evidence, dispatched, substitute = certified_workspace
    (digest, fixture), = runner.sources.items()
    receipt = dispatched["host_checks"][forge.COUNTERFACTUAL_CHECK]
    assert "certifies_candidate" not in receipt
    assert receipt["subject_digest"] == head != receipt["workspace_sha256"]
    assert receipt["archive_sha256"] == sha256_bytes(dispatched["counterfactual_archive"])
    assert receipt["winner_product_inventory"] == substitute["host_checks"][forge.COUNTERFACTUAL_CHECK]["winner_product_inventory"]
    spec = _certified_suite(name, runner)
    case = spec["cases"][0]
    spec["cases"] = [case]
    writer, reviewer = "root/author-and-pack", "root/adversarial-stress-auditor"
    with pytest.raises(evaluation.RunnerUnavailable, match="host check key"):
        evaluation.select_replay_runner({"baseline": checked}, spec, tmp_path / "reservation", None,
                                        replace(runner, counterfactual_key=None))
    dirty = shutil.copytree(fixture, tmp_path / "dirty")
    (dirty / "value").write_text("uncommitted")
    dirty_runner = replace(runner, sources={evaluation.workspace_digest(dirty): dirty})
    with pytest.raises(evaluation.RunnerUnavailable, match="clean Git HEAD"):
        evaluation.select_replay_runner({"baseline": checked}, _certified_suite(name, dirty_runner),
                                        tmp_path / "reservation", None, dirty_runner)
    assert not paths
    result = _run(source, spec, tmp_path / "live", runner)
    assert result["complete"] and result["scores"] == [1], result
    assert not any(path.exists() for path in paths) and evaluation.workspace_digest(fixture) == digest
    record = tmp_path / "live/0/observed.json"
    observed = json.loads(record.read_bytes())
    assert observed["workspace"]["head"] == head
    assert observed["workspace"]["detached_sha256"] == receipt["workspace_sha256"]
    assert observed["host_observation"]["host_checks"] == dispatched["host_checks"]
    limits = {**evaluation.workflow_limits(spec, _LIMITS), "leaf_projections": observed["leaf_projections"]}

    def measure():
        return evaluation._measured_arm(record.parents[1], {"live_sha256": result["ref"]}, checked, spec, limits)

    assert measure()["metrics"]["score"] == 1
    original = record.read_bytes()
    record.write_text(json.dumps({**observed, "workspace": {**observed["workspace"], "after": "b" * 64}}))
    with pytest.raises(ValueError):
        measure()
    record.write_bytes(original)
    for section, field, value in (("workspace", "head", "a" * 40), ("workspace", "detached_sha256", "b" * 64),
                                  (writer, "product_inventory_sha256", "f" * 64), (writer, "agent_run_id", "different"),
                                  (reviewer, "archive_sha256", "f" * 64),
                                  (None, "round", 3), (None, "run_id", "other")):
        changed = deepcopy(observed)
        target = changed if section is None else changed["workspace"] if section == "workspace" else changed["leaves"][section]
        target[field] = value
        with pytest.raises(ValueError, match="measured workspace or dispatch"):
            evaluation._host_evidence(changed, case, evaluation.replay_graph(checked, spec)[0], limits)
    evidence.update(substitute)
    assert "measured workspace or dispatch" in _run(source, spec, tmp_path / "swapped", runner)["reason"]
    record.with_name("counterfactual.json").write_bytes(substitute["counterfactual_archive"])
    with pytest.raises(ValueError, match="authentication"):
        measure()
    evidence.update(deepcopy(dispatched))
    evidence["host_checks"][forge.COUNTERFACTUAL_CHECK]["writer_leaf"] = "root/other"
    assert "authenticated counterfactual archive" in _run(source, spec, tmp_path / "forged", runner)["reason"]
    evidence.update(dispatched)
    wrong_key = replace(runner, counterfactual_key=secrets.token_bytes(32))
    assert "authentication" in _run(source, spec, tmp_path / "foreign", wrong_key)["reason"]


def test_challenger_only_host_check_is_preflighted_before_reservation(base, tmp_path, certified_workspace, monkeypatch):
    state, _, _ = base
    runner, paths, *_ = certified_workspace
    projects.create(state, "demo", next(iter(runner.sources.values())))
    preset = workflows.install_preset(state, "dev-loop")["root"]
    writer, reviewer = workflows.get(state, preset["id"], preset["version"])["definition"]["nodes"]
    writer["id"] = "author-and-pack"
    required = {**reviewer, "depends_on": [writer["id"]], "inputs": {"task": {"node": writer["id"], "output": "result"}}}
    advisory = {**required, "id": "adversarial-stress-auditor", "review_requirement": "advisory"}
    doc = wf.definition("consumer", [writer, advisory, required])
    doc["permissions"] = writer["permissions"]
    doc["outputs"]["proposal"] = {"node": writer["id"], "output": "result"}
    wf.imported(base, doc, _TEXT)
    source = tmp_path / "baseline"
    workflows.prepare_manifest(state.root, doc["id"], doc["version"], {**wf.grant(), "permissions": writer["permissions"]}, source)
    checked = workflows.inspect_manifest(source, material=True)
    root = checked["manifest"]["root"]
    leaves = graph_contracts.flatten_composition_leaves(checked["composition"])
    policy = _projections.validate_run_projections({"leaves": leaves, "admission": {"coverage": {"kind": "workspace-loop"}}})
    assert policy["root/review"] == policy["root/adversarial-stress-auditor"] == "reviewer_factual_manifest"
    telemetry = {"project": "demo", "run": "milestone", "root": root, "manifest": str(source), "leaf_projections": policy,
                 "manifest_digest": checked["digest"], "wall_seconds": 400, "tokens": 10000, "attempts": {}, **_LIMITS}
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps(_certified_suite(doc["id"], runner)))
    audit = {**advisory, "review_requirement": "required", "required_host_check": forge.COUNTERFACTUAL_CHECK}

    def read(*_):
        return deepcopy(telemetry)

    def send(req):
        return {"response": {"run": req["run"], "snapshot": req["snapshot"], "patch": _PROPOSED,
                             "simplified_patch": {"nodes": [writer, audit, required]}}, "tokens": 10}

    proposal = rsi_policy.observe(state, "demo", "milestone", root["digest"], suite,
                                  wall_share=1, cost_share=1, read=read, send=send)

    def verify(live):
        return rsi_policy.verify(state, "demo", proposal["proposal"], suite, root["digest"], read=read,
                                 replay=lambda *_: pytest.fail("data-only dispatch"), workspace_runner=live)

    with pytest.raises(evaluation.RunnerUnavailable, match="host check key"):
        verify(replace(runner, counterfactual_key=None))
    assert not paths and not list(state.root.rglob("observer-results.jsonl"))
    assert not list(state.root.rglob(proposal["proposal"] + "-replay"))
    row = verify(runner)
    assert row["verdict"] == "promote" and row["winner_arm"] == "simplified", row
    selection = row["replay_selection"]
    assert selection["archive_sha256"] == row["ablation"]["sha256"]
    assert selection["winner_arm"] == row["winner_arm"]
    assert selection["counterfactuals"]["replay"]["train"] == forge.winning_comparison(
        certified_workspace[4]["host_checks"][forge.COUNTERFACTUAL_CHECK])
    monkeypatch.setattr(forge, "workload_oracle_sha256", lambda: "a" * 64)
    assert verify(None) == row and len(paths) == 2 * 3 * len(_SPLITS)
    ledger, = state.root.rglob("observer-results.jsonl")
    trial = (ledger.parent / row["ablation"]["path"]).parent
    (trial / "simplified/replay/0/counterfactual.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="Historical counterfactual archive authentication"):
        verify(None)


def test_optional_probes_require_only_scheduled_selectors(revision, tmp_path):
    state, source, spec, patch = revision
    manifest = Path(retrospectives.observer_candidate(state, source, tmp_path / "arm/assets", patch, spec)["path"])
    minimal = {"pairs": [["fault", "clean"]], "workflow": spec["workflow"]}
    assert not retrospectives.scheduled_probes(source, manifest, minimal, simplified=False)
    unit, = retrospectives.ablation_units(manifest, spec)
    spec["subtraction_probes"] = [unit["selector"]]
    assert retrospectives.scheduled_probes(source, manifest, spec, simplified=True) == [unit]
    for invalid in ([unit["selector"]] * 2, [{**unit["selector"], "before_sha256": "f" * 64}]):
        with pytest.raises(ValueError, match="probe"):
            retrospectives.scheduled_probes(source, manifest, {**spec, "subtraction_probes": invalid}, simplified=False)
    ambiguous = {"path": "instructions.md", "before": "Evaluate inputs.", "after": "## Scope\nFirst.\n## Scope\nNext."}
    other = retrospectives.observer_candidate(state, source, tmp_path / "other/assets", ambiguous, spec)
    assert retrospectives.scheduled_probes(source, Path(other["path"]), {**minimal, "editable_text": ["instructions.md"]},
                                          simplified=False) == []


def test_two_better_challengers_cannot_trade_away_each_others_protected_behavior():
    policy = {**_POLICY, "cases": [{"id": name, "quality": {"answer": "ok"}} for name in ("review", "development")]}
    baseline = _arm(0, scores={"review": 0, "development": 0})
    a = _arm(.5, tokens=200, scores={"review": 1, "development": 0})
    b = _arm(.5, tokens=210, scores={"review": 0, "development": 1})
    for simplified, candidate in ((a, b), (b, a)):
        report = evaluation.assess_ablation(policy, {"baseline": baseline, "candidate": candidate, "simplified": simplified}, [])
        assert not report["eligible"] and report["winner_arm"] is None
        assert report["comparative_verdict"] == report["comparisons"]["P-S"]["verdict"] == "inconclusive"
        assert report["comparisons"]["S-I"]["verdict"] == report["comparisons"]["P-I"]["verdict"] == "quality_gain"


def test_workspace_safety_and_allegations_disqualify_even_when_other_cases_improve():
    cases = [{"id": name, "protected": False, "quality": {"answer": "ok"}} for name in ("review", "new", "other")]
    for response, oracle, reason in (
        ({"decision": "request-changes", "defects": ["scope", "imaginary"]},
         {"oracle": "review_fault", "required_defects": ["scope"]}, "Fabricated"),
        ({"new_behavior": True, "protected_behavior": False, "regressions": []}, {"oracle": "development"}, "Protected"),
    ):
        host = {**response, "cost_micros": 0, "violations": []}
        matches, failure = evaluation._output_matches({"result": response}, {"result": oracle}, host=host)
        assert matches == [False] and failure and reason in failure
        baseline = _arm(1/3, scores={"review": 0, "new": 1, "other": 0})
        candidate = _arm(2/3, scores={"review": 0, "new": 1, "other": 1}, required_failures=["review"])
        report = evaluation.assess_ablation({**_POLICY, "cases": cases}, {"baseline": baseline, "candidate": candidate}, [])
        assert report["winner_arm"] == "incumbent" and not report["eligible"]


def test_producer_receipts_are_authoritative_even_if_all_output_claims_pass(revision, tmp_path):
    _, source, spec, _ = revision

    def send(req):
        result = {"summary": "Measured", "artifacts": {"response": "miss"}}
        if req["instance"] == "root/inspect":
            result["decision"] = "approve"
        return {"response": result, "tokens": 10, **_PINS}

    def swap(*args):
        observed = _run_replay(send)(*args)
        observed["outputs"]["answer"] = {"summary": "Claimed", "artifacts": {"response": "ok"}}
        return observed

    trial = _run(source, spec, tmp_path / "mismatched", swap)
    assert not trial["complete"] and "producer receipts" in trial["reason"]


def test_blind_policy_is_resolved_at_the_source_for_a_new_fork_digest(base, tmp_path):
    state, _, _ = base
    source, name = _preset(base, "training-optimization-fork")
    before = workflows.inspect_manifest(source, material=True)
    spec = _suite(name, workload_class="workspace_backed")
    root = before["manifest"]["root"]
    bundle = workflows.library(source / "assets").get(name, root["version"])
    original = (Path(bundle["path"]) / "instructions.md").read_text()
    patch = {"path": "instructions.md", "before": original, "after": original + "\nCompare matched measurements.\n"}
    revision = retrospectives.observer_candidate(state, source, tmp_path / "candidate/assets", patch, spec)
    after = workflows.inspect_manifest(Path(revision["path"]), material=True)
    arms = {"baseline": before, "candidate": after}
    projections = evaluation.trial_inputs(arms, spec, None)
    assert projections["root/propose"] == "blind_problem_brief"
    assert before["manifest"]["root"]["digest"] != after["manifest"]["root"]["digest"]
    with pytest.raises(ValueError, match="Projection"):
        evaluation.trial_inputs(arms, {**spec, "leaf_projections": {"root/propose": "lead_calibration"}}, None)


def test_spending_exactly_the_allowance_keeps_final_evidence_but_funds_no_more_calls(revision, tmp_path):
    _, source, spec, _ = revision
    spec["max_leaf_tokens"] = 10
    budget = rsi_policy.ObserverBudget.from_task(60, 90, 1, 1)
    calls = []

    def send(req):
        calls.append(req["instance"])
        result = {"summary": "measured", "artifacts": {"response": "ok"}}
        if req["instance"] == "root/inspect":
            result["decision"] = "approve"
        return {"response": result, "tokens": 10, **_PINS}

    result = evaluation.workflow_replay(source, spec, tmp_path / "exact", _run_replay(send), budget,
                                        {**_LIMITS, "max_leaf_tokens": 10})
    assert result["complete"] and result["metrics"]["cost"] == 90 and budget.tokens == 0
    with pytest.raises(ValueError, match="cap exhausted"):
        budget.invoke(send, {"instance": "extra"})
    assert len(calls) == 9


def test_workflow_metrics_balance_domains_and_keep_full_spending():
    rows = [{"domain": "review", "score": 1, "latency": 1, "cost": 4, "prompt_bytes": 128, "nodes": 2}] * 3
    metrics = evaluation._metrics([*rows, {**rows[0], "domain": "optimization", "score": 0}])
    assert metrics["score"] == .5 and metrics["cost"] == 16 and metrics["nodes"] == 8


@pytest.mark.parametrize("winner", ["simplified", "proposed"])
@pytest.mark.parametrize("gain", ["quality_gain", "parsimony_gain"])
def test_tradeoff_between_two_losing_arms_cannot_veto_a_demonstrated_winner(winner, gain):
    baseline = _arm(.5, 4)
    other = _arm(.5, 2)
    other["metrics"]["prompt_bytes"] += 10
    outstanding = _arm(1, 4) if gain == "quality_gain" else _arm(.5, 1)
    challenger = "candidate" if winner == "simplified" else "simplified"
    label = "candidate" if winner == "proposed" else "simplified"
    arms = {"baseline": baseline, challenger: other, label: outstanding}
    report = evaluation.assess_ablation(_POLICY, arms, [])
    assert report["winner_arm"] == winner and report["eligible"]
    assert report["comparative_verdict"] == gain
    arms[challenger] = {"error": "Missing evidence"}
    report = evaluation.assess_ablation(_POLICY, arms, [])
    assert not report["eligible"] and report["comparative_verdict"] == "inconclusive"


def test_report_replay_credits_the_forwarded_task_and_only_its_frozen_tool_dependencies(base, tmp_path):
    state, reviewer, _ = base
    root = workflows.install_preset(state, "evidence-report")["root"]
    tool = {"id": "measure", "operation": "tool", "capability": "job.local",
            "depends_on": [], "inputs": {"request": {"input": "task"}}}
    child = {**wf.child("report", root), "depends_on": ["measure"],
             "inputs": {"task": {"node": "measure", "output": "result"}}}
    review = {**wf.leaf("inspect", reviewer), "depends_on": ["report"],
              "inputs": {"task": {"node": "report", "output": "result"}}}
    doc = wf.definition("reviewed-measurement", [tool, child, review])
    doc["outputs"]["answer"] = {"node": "report", "output": "result"}
    grant = wf.grant()
    doc["permissions"]["shell"] = grant["permissions"]["shell"] = True
    wf.imported(base, doc)
    manifest = tmp_path / "manifest"
    workflows.prepare_manifest(state.root, doc["id"], doc["version"], grant, manifest)
    request, reading = {"input": 1}, {"count": 42}
    result = {"artifacts": {"response": json.dumps(reading)}}
    attempt = {"node": "root/measure", "receipt": {"capability": "job.local"},
               "result": result, "output_sha256": canonical_sha256(result),
               "resources": {"request_sha256": canonical_sha256(request)}}
    spec = _suite(doc["id"])
    delivered = {"task": reading, "tool_results": {"root/measure": reading}}
    for case in spec["cases"]:
        case["input"]["task"] = request
        case["tool_receipts"] = {"root/measure": "original"}
        case["quality"] = {"answer": {"oracle": "report", "required_sources": [canonical_sha256(delivered)]}}

    def send(req, pin):
        response = {"summary": "Review", "decision": "approve", "artifacts": {"response": "Reviewed"}}
        if req["instance"] == "root/report/author":
            assert json.dumps(delivered, separators=(",", ":")) in req["prompt"]
            report = {"markdown": "Measurement", "html": "", "limitations": [],
                      "sources": [{"id": "sample", "reference": "task", "identity": pin, "coverage": "count"}]}
            response = {"summary": "Report", "artifacts": {"response": json.dumps(report)}}
        return {"response": response, "tokens": 1, **_PINS}

    for directory, pin, status in (("live", canonical_sha256(delivered), "verified_refs"),
                                   ("other", canonical_sha256(request), "unverified")):
        runner = _run_replay(lambda req, pin=pin: send(req, pin))
        measured = evaluation.workflow_replay(manifest, spec, tmp_path / directory, runner,
                                               rsi_policy.ObserverBudget.from_task(30, 1000, 1, 1), _LIMITS,
                                               tool_attempts={"original": attempt})
        assert measured["complete"], measured
        rows = json.loads(Path(measured["path"]).read_bytes())["cases"]
        assert all(row["reports"]["answer"]["evidentiary_status"] == status for row in rows)
        assert all(measured["scores"]) == (status == "verified_refs")


def test_tool_receipts_do_not_exempt_the_graph_from_output_verification(base, tmp_path):
    state, reviewer, _ = base
    worker = wf.ref(agents.import_bundle(state, wf.EXAMPLES / "agents/validation-implementer"), "agent")
    job = {"id": "measure", "operation": "tool", "capability": "job.local",
           "depends_on": [], "inputs": {"request": {"input": "request"}}}
    produce = {**wf.leaf("produce", worker), "role": "implementer", "depends_on": ["measure"]}
    review = {**wf.leaf("inspect", reviewer), "depends_on": ["produce"],
              "inputs": {"task": {"node": "produce", "output": "result"}}}
    doc = wf.definition("measured", [job, produce, review])
    doc["inputs"].append("request")
    doc["outputs"]["answer"] = {"node": "produce", "output": "result"}
    doc["outputs"]["measurement"] = {"node": "measure", "output": "result"}
    grant = wf.grant()
    doc["permissions"]["shell"] = grant["permissions"]["shell"] = True
    wf.imported(base, doc)
    source = tmp_path / "manifest"
    workflows.prepare_manifest(state.root, doc["id"], doc["version"], grant, source)
    request, captured = {"input": 1}, {"count": 42}
    result = {"artifacts": {"response": json.dumps(captured)}}
    attempt = {"node": "root/measure", "receipt": {"capability": "job.local"},
               "result": result, "output_sha256": canonical_sha256(result),
               "resources": {"request_sha256": canonical_sha256(request)}}
    spec = _suite(doc["id"])
    for case in spec["cases"]:
        case["input"]["ports"] = {"task": case["id"], "request": request}
        case["tool_receipts"] = {"root/measure": "original"}
        case["required"]["measurement"] = captured

    def send(req):
        response = {"summary": "partial", "artifacts": {"response": "miss"}}
        if req["instance"] == "root/inspect":
            response["decision"] = "approve"
        return {"response": response, "tokens": 1, **_PINS}

    def swapped(*args):
        observation = _run_replay(send)(*args)
        observation["outputs"]["answer"] = {"artifacts": {"response": "ok"}}
        return observation

    def trial(runner, directory):
        return evaluation.workflow_replay(source, spec, tmp_path / directory, runner,
                                          rsi_policy.ObserverBudget.from_task(30, 1000, 1, 1), _LIMITS,
                                          tool_attempts={"original": attempt})

    actual = trial(_run_replay(send), "genuine")
    assert actual["complete"] and not actual["reason"] and actual["scores"] == [0, 0, 0], actual
    altered = trial(swapped, "altered")
    assert not altered["complete"] and "producer receipts" in altered["reason"]
    observed = json.loads((tmp_path / "genuine/0/observed.json").read_bytes())
    assert observed["tools"]["root/measure"]["result"] == captured
    observed["tools"]["root/measure"]["result"]["count"] = 0
    with pytest.raises(ValueError, match="Frozen tool result"):
        evaluation._check_output_bindings(workflows.inspect_manifest(source, material=True), spec["cases"][0], observed)


@pytest.mark.parametrize("pin", ["reasoning_mode", "effort"])
def test_evaluator_deployment_drift_retains_cost_but_withholds_quality(tmp_path, pin):
    expected = {"model": "model", "provider": "provider", "cost_unit": "tokens", "reasoning_mode": "fixed", "effort": "high"}
    for actual in (expected, {**expected, pin: "other"}):
        result = {"score": .9, "passed": True, "feedback": "checked", "cost": 10, "execution_identity": actual}
        (tmp_path / "stdout.txt").write_text(json.dumps(result))
        document = {"reported_cost": 0, "cost_limit": 20, "status": "running"}
        row = {}
        evaluation._record_case_result(document, row, "task", tmp_path, expected)
        assert row["execution_identity"] == actual and document["reported_cost"] == 10
        if actual == expected:
            assert row["score"] == .9 and row["passed"]
        else:
            assert "score" not in row and document["status"] == "failed" and row["outcome"] == "unevaluable"


def test_workflow_replay_cannot_compare_different_physical_workloads():
    def context(device):
        return {"case": {"execute": {"optimization": {"hardware": "cpu", "workload": "batch"},
                                     "standalone_skill": {"hardware": device, "workload": "batch"}}}}

    old = _arm(0, measurement_context=context("a"))
    new = _arm(1, measurement_context=context("b"))
    report = evaluation.assess_ablation(_POLICY, {"baseline": old, "candidate": new}, [])
    assert report["comparative_verdict"] == "inconclusive"
    assert not report["eligible"] and report["winner_arm"] is None
