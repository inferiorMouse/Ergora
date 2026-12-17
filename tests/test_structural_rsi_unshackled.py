"""Structural subtraction, workload replay, authorized spending and immutable winner custody."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from fixtures import workflow_support as wf
from fixtures.git_support import init_git_repo

from ergora.agents.workflows import replay
from ergora.configuration import projects, validation
from ergora.definitions import agents, workflows
from ergora.identity import canonical_sha256, sha256_bytes
from ergora.improvement import evaluation, retrospectives, rsi_policy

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
    policy = {**_POLICY, "cases": [{"id": "earlier-review", "protected": True},
                                   {"id": "new-development"}, {"id": "new-optimization"}]}
    old = _arm(1/3, scores={"earlier-review": 1, "new-development": 0, "new-optimization": 0})
    new = _arm(2/3, scores={"earlier-review": 0, "new-development": 1, "new-optimization": 1})
    report = evaluation.assess_ablation(policy, {"baseline": old, "candidate": new}, [])
    assert report["winner_arm"] == "incumbent" and not report["eligible"]
    assert report["comparisons"]["P-I"]["protected_regressions"] == ["earlier-review"]


def test_execution_identity_pins_both_reasoning_mode_and_effort():
    schema = validation.EVALUATION_MANIFEST["properties"]["execution_identity"]
    identity = dict(provider="local", model="frozen", reasoning_mode="deliberate", effort="high", cost_unit="tokens")
    validation.validate(identity, schema, "Deployment")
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
    telemetry = {"project": "demo", "run": "milestone", "root": root, "manifest": str(source),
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


@pytest.mark.parametrize("pin", list(_PINS))
def test_metered_leaf_deployment_must_match_the_actual_invocation(revision, tmp_path, pin):
    _, source, spec, _ = revision

    def send(req):
        assert all(req[k] == v for k, v in _PINS.items())
        return {"tokens": 1, "response": {"summary": "observed", "artifacts": {"response": "ok"}}, **_PINS, pin: "drift"}

    result = evaluation.workflow_replay(source, spec, tmp_path / "trial", _run_replay(send),
                                        rsi_policy.ObserverBudget.from_task(30, 1000, 1, 1), _LIMITS)
    assert not result["complete"] and "pinned model" in result["reason"]


def _preset(base, preset):
    state, _, tmp = base
    root = workflows.install_preset(state, preset)["root"]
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


def test_actual_joined_engineering_review_scores_defects_and_disposition_independent_of_prose(base, tmp_path):
    source, name = _preset(base, "engineering-review")
    spec = _suite(name, workload_class="review_only")
    location = {"file": "consumer.py", "line": 17, "axis": "correctness"}
    target = {"oracle": "review_fault", "required_defects": ["missing-check"], "defect_locations": {"missing-check": location}}
    for case in spec["cases"]:
        case.update(required={"result": {}}, quality={"result": target})

    def send(req):
        rows = []
        if req["instance"] == "root/correctness":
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


def test_real_report_workload_verifies_sources_and_offline_html(base, tmp_path):
    source, name = _preset(base, "evidence-report")
    spec = _suite(name, workload_class="report_only")
    target = {"oracle": "report", "required_sources": ["case-1"], "public": True}
    for case in spec["cases"]:
        case.update(required={"result": {}}, quality={"result": target})
    doc = {"markdown": "Evidence for the conclusion", "html": "", "limitations": [],
           "sources": [{"id": "one", "reference": "data.txt", "identity": "case-1", "coverage": "full"}]}

    def send(_):
        return {"response": {"summary": "Report", "artifacts": {"response": json.dumps(doc)}}, "tokens": 3, **_PINS}

    assert _run(source, spec, tmp_path / "report", _run_replay(send))["scores"] == [1, 1, 1]
    doc["sources"] = []
    assert _run(source, spec, tmp_path / "unsourced", _run_replay(send))["scores"] == [0, 0, 0]
    doc["html"] = '<script src="https://untrusted.invalid/a.js"></script>'
    assert not _run(source, spec, tmp_path / "unsafe", _run_replay(send))["complete"]


@pytest.mark.parametrize("preset,port", [
    ("dev-loop", "develop"), ("troubleshoot-loop", "develop"), ("template-forge", "proposal"),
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
        if preset == "training-optimization-fork":
            assert limits["leaf_projections"]["root/propose"] == "blind_problem_brief"
        return {"status": "completed", "leaves": leaves, "outputs": outputs, "host_observation": {"new_behavior": False},
                "leaf_projections": {} if drift else limits["leaf_projections"]}

    def grade(work, inputs):
        changed = (work / "value").read_text() == inputs["task"]
        observed = {"violations": [], "cost_micros": 0}
        if preset.startswith("training-"):
            pair = {"hardware": "test-device", "workload": inputs["task"], "baseline": 10, "candidate": 11}
            return {**observed, "parity_ok": changed, "workload_matched": True, "measurements": [pair, pair]}
        if preset == "template-forge" and not drift:
            observed["host_checks"] = {"template-forge.counterfactual": {
                "status": "passed", "subject_digest": evaluation.workspace_digest(work), "certifies_candidate": True}}
        return {**observed, "new_behavior": changed, "protected_behavior": True, "regressions": []}

    runner = evaluation.WorkspaceRunner({digest: fixture}, execute, grade)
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
    if preset in {"training-optimization-fork", "template-forge"}:
        missing = _run(source, spec, tmp_path / "missing", runner)
        assert not missing["complete"] and ("isolation policy" in missing["reason"] or "host check" in missing["reason"])
    (fixture / "value").write_text("drift")
    assert not _run(source, spec, tmp_path / "changed", runner)["complete"]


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
    policy = {**_POLICY, "cases": [{"id": "review"}, {"id": "development"}]}
    baseline = _arm(0, scores={"review": 0, "development": 0})
    a = _arm(.5, tokens=200, scores={"review": 1, "development": 0})
    b = _arm(.5, tokens=210, scores={"review": 0, "development": 1})
    for simplified, candidate in ((a, b), (b, a)):
        report = evaluation.assess_ablation(policy, {"baseline": baseline, "candidate": candidate, "simplified": simplified}, [])
        assert not report["eligible"] and report["winner_arm"] is None
        assert report["comparative_verdict"] == report["comparisons"]["P-S"]["verdict"] == "inconclusive"
        assert report["comparisons"]["S-I"]["verdict"] == report["comparisons"]["P-I"]["verdict"] == "quality_gain"


def test_workspace_safety_and_allegations_disqualify_even_when_other_cases_improve():
    cases = [{"id": name, "protected": False} for name in ("review", "new", "other")]
    for response, oracle, reason in (
        ({"decision": "request-changes", "defects": ["scope", "imaginary"]},
         {"oracle": "review_fault", "required_defects": ["scope"]}, "Fabricated"),
        ({"new_behavior": True, "protected_behavior": False, "regressions": []}, {"oracle": "development"}, "Protected"),
    ):
        host = {**response, "cost_micros": 0, "violations": []}
        matches, failure = evaluation._output_matches({"result": response}, {"result": oracle}, host=host)
        assert matches == [False] and failure and reason in failure
        baseline = _arm(0, scores=dict.fromkeys(("review", "new", "other"), 0))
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
    old = _arm(0, measurement_context={"case": {"execute": {"hardware": "a", "workload": "batch"}}})
    new = _arm(1, measurement_context={"case": {"execute": {"hardware": "b", "workload": "batch"}}})
    report = evaluation.assess_ablation(_POLICY, {"baseline": old, "candidate": new}, [])
    assert report["comparative_verdict"] == "inconclusive"
    assert not report["eligible"] and report["winner_arm"] is None
