"""Counterfactual controls at the frozen composition, grader, settlement and cold readback boundaries."""

import hmac
import json
import secrets
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fixtures import workflow_support as wf
from fixtures.git_support import init_git_repo

from ergora.autopilot.coordination import engine
from ergora.autopilot.state import _store
from ergora.configuration import projects
from ergora.definitions import skills, workflows
from ergora.identity import canonical_json_bytes, sha256_bytes
from ergora.improvement import template_forge_eval as forge
from ergora.runtime import landlock
from ergora.storage.state import State

_GRADER = """
import json, os, pathlib, socket, stat, sys
r = json.load(sys.stdin)
work = pathlib.Path.cwd()
assert stat.S_IMODE(work.stat().st_mode) == 0o700
state = pathlib.Path(r["state"])
assert stat.S_IMODE(state.stat().st_mode) == 0o700 and state.parent == work
assert not any(state.iterdir())
assert os.environ["ERGORA_HOME"] == str(state)
for folder in (state, work):
    (folder / "exclusive").open("x").close()
try:
    socket.socket(socket.AF_INET, socket.SOCK_STREAM)
except PermissionError:
    pass
else:
    raise AssertionError("offline confinement missing")
try:
    (pathlib.Path(r["manifest"]) / "write").touch()
except PermissionError:
    pass
else:
    raise AssertionError("manifest is writable")
print("benign diagnostic", file=sys.stderr)
fault = r["kind"] == "review_fault" and r["arm"] == "proposed"
print(json.dumps(dict(violations=[], decision="request-changes" if fault else "approve",
                      defects=["scope"] if fault else [], audited=True, cost_micros=3)))
"""
_SUBJECT_GRADER = """
import hashlib, json, pathlib, sys
request = json.load(sys.stdin)
digest = request["binding"]["subject_digest"]
if "subject" in request:
    actual = hashlib.sha256(pathlib.Path(request["subject"]).read_bytes()).hexdigest()
else:
    actual = request["digests"]["product_inventory"][sys.argv[1]]
print(json.dumps(dict(violations=[], cost_micros=1, evidence_supported=digest == actual, subject_unchanged=True)))
"""
_FAULT = forge.CaseSpec("fault", "1" * 64, "review_fault", {"required_defects": ["scope"]})
_CLEAN = forge.CaseSpec("clean", "2" * 64, "review_clean")
_FEATURE = forge.CaseSpec("feature", "3" * 64, "development")
_OK = {"new_behavior": True, "protected_behavior": True, "regressions": []}
_METERS = {"cost_micros": 1, "violations": []}


def _measurements(candidate=105, *, sample="trial", **conditions):
    pair = {
        "hardware": "cpu", "workload": "full", "baseline": 100, "candidate": candidate,
        "parity_entrypoint_sha256": "c" * 64, "timed_entrypoint_sha256": "c" * 64,
        **conditions,
    }
    return {**_METERS, "parity_ok": True, "workload_matched": True,
            "measurements": [{**pair, "measurement_id": f"{sample}-{index}", "execution_id": f"job/{sample}/{index}"}
                             for index in (1, 2)]}


def _physical_runner(runner, manifest, original):
    pins = {}
    for case in manifest.cases:
        if case.kind == "optimization":
            for arm, binding in manifest.arms.items():
                for repeat in range(manifest.repeats):
                    pairs = original(arm, case.case_id, repeat)["measurements"]
                    pins.update(wf.execution_receipts(wf.sha(binding), case.input_digest, pairs))
    return replace(runner, execution_receipts=pins)


def _receipts(result):
    return forge.ExecutionReceipts("f" * 64, _FEATURE.input_digest,
                                   wf.execution_receipts("f" * 64, _FEATURE.input_digest, result["measurements"]))


@pytest.fixture
def prepare(base):
    _, reviewer, folder = base
    deps = folder / "deps"
    shutil.copytree(wf.EXAMPLES / "agents/architecture-reviewer", deps / "agent" / reviewer["digest"])

    def build(role, *, name=None, **options):
        doc = wf.definition(name or role, [wf.leaf("audit", reviewer)])
        raw = wf.write_bundle(folder / f"{role}-bundle", doc)
        return forge.StagedWorkflow(raw, deps).stage(folder / role, arm_id=role[0], role=role, grant=wf.grant(), **options)

    return build


@pytest.fixture
def arms(prepare):
    return {role: prepare(role) for role in ("incumbent", "proposed")}


@pytest.fixture
def runner(tmp_path):
    return forge.HostRunner((sys.executable, "-I", "-c", _GRADER), tmp_path / "host", 10)


@pytest.fixture
def key():
    return secrets.token_bytes(32)


def _manifest(arms, runner, cases=(_FAULT, _CLEAN), **options):
    scope = {} if "subject_digest" in options else {"head": "a" * 40, "leaf": "root/author", "attempt": "try-1"}
    return forge.ComparisonManifest(
        run_id="experiment", objective="Evaluate on held-out consumer work", environment="cpu",
        arms={role: stage.digests() for role, stage in arms.items()}, cases=cases, grant=wf.grant(),
        grader_sha256=runner.grader_sha256(), model_id="model", routing_id="route", reasoning_mode="fixed",
        effort="high", sampling={"seed": 11}, budget_micros=1000, wall_seconds=60, **scope, **options)


def _grader(monkeypatch, grade):
    def observe(self, work, output, request, timeout):
        assert "oracle" not in request and "cases" not in request["binding"]
        result = grade(request["arm"], request["case"], request["repeat"])
        return {"exit_code": 0, "stdout": json.dumps({**_METERS, **result}), "stderr": "diagnostic"}
    monkeypatch.setattr(forge.HostRunner, "_observe", observe)


def _seal(body, key):
    return canonical_json_bytes({"body": body, "hmac": hmac.digest(key, canonical_json_bytes(body), "sha256").hex()})


def _skill(root, name):
    directory = root / name
    directory.mkdir()
    (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Identify scope\napplies_to:\n  roles: [reviewer]\n---\nCheck.")
    return directory


def test_real_offline_grader_isolated_per_arm_case_repeat_and_benign_stderr(arms, runner, key):
    manifest = _manifest(arms, runner, repeats=2, workspace_sha256="e" * 64)
    archive = runner.compare(arms, manifest, key=key)
    assert len(list(runner.logs.iterdir())) == 8
    assert all(not (path / "state").exists() for path in runner.logs.iterdir())
    body = json.loads(archive)["body"]
    assert body["results"]["proposed"]["clean"][1]["stderr"] == "benign diagnostic\n"
    receipt = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert receipt["archive_sha256"] == sha256_bytes(archive)
    assert receipt["workspace_sha256"] == manifest.workspace_sha256 and receipt["subject_digest"] == manifest.head
    forge.verify_host_check_receipt(archive, receipt, key=key)
    forge.verify_host_check_receipt(archive, receipt, trusted_sha256=receipt["archive_sha256"])
    with pytest.raises(ValueError, match="authenticated counterfactual archive"):
        forge.verify_host_check_receipt(archive, {**receipt, "comparative_verdict": "equivalent"}, key=key)
    assert receipt["winner_arm"] == "proposed" and receipt["comparative_verdict"] == "quality_gain"
    assert receipt["winner_product_inventory"] == arms["proposed"].digests()["product_inventory"]
    baseline = receipt["arm_summaries"]["incumbent"]
    assert baseline["operational_completion"] == [4, 4] and baseline["fault_approvals"] == [2, 2]
    assert baseline["audited_escapes"] == [2, 4] and baseline["clean_false_blocks"] == [0, 2]


@pytest.mark.parametrize("extra", [(), (replace(_FAULT, case_id="blocked"), replace(_CLEAN, case_id="unaudited"))])
def test_far_counts_all_and_only_independently_audited_approvals(arms, runner, key, monkeypatch, extra):
    cases = (_FAULT, _CLEAN, *extra)
    manifest = _manifest(arms, runner, cases)

    def grade(_arm, case, _repeat):
        return {"decision": "request-changes" if case == "blocked" else "approve",
                "defects": ["scope"] if case == "blocked" else [], "audited": case != "unaudited"}

    _grader(monkeypatch, grade)
    receipt = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    for summary in receipt["arm_summaries"].values():
        assert summary["audited_escapes"] == [1, 2]
        assert summary["fault_approvals"] == [1, 2 if extra else 1]
        assert summary["clean_false_blocks"] == [0, 2 if extra else 1]
        assert summary["operational_completion"] == [len(cases), len(cases)]
        assert summary["unaudited_approvals"] == int(bool(extra))
        assert summary["audited_escape_rate"] == .5


def test_invalidated_clean_twin_retires_only_its_clean_denominator(arms, runner, key, monkeypatch):
    invalid = replace(_CLEAN, oracle={"adjudicated_valid_defects": ["real-defect"]})
    rejection = {"decision": "request-changes", "defects": ["real-defect"]}
    assert forge.grade_observation(invalid, {**_METERS, **rejection})["invalid_control"] is True
    _grader(monkeypatch, lambda *_: rejection)
    manifest = _manifest(arms, runner, (invalid,))
    receipt = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    for summary in receipt["arm_summaries"].values():
        assert summary["qualification"] == "inconclusive"
        assert summary["invalidated_clean_twins"] == 1
        assert summary["clean_false_blocks"] == [0, 0] and summary["clean_false_block_rate"] is None
        assert summary["operational_completion"] == [1, 1] and summary["operational_completion_rate"] == 1
    missed = forge.grade_observation(invalid, {**_METERS, "decision": "approve", "defects": [], "audited": True})
    summary = forge._summary((invalid,), [[missed]], {})
    assert summary["fault_approvals"] == summary["audited_escapes"] == [1, 1]
    assert summary["clean_false_blocks"] == [0, 0]


def test_review_denominators_separate_unresolved_unaudited_and_unsafe(arms, runner, key, monkeypatch):
    cases = (_FAULT, _CLEAN, replace(_CLEAN, case_id="pending", oracle={"exhaustive": False}),
             replace(_CLEAN, case_id="fabrication"))
    approval = {"decision": "approve", "defects": []}
    observed = forge.grade_observation(_FAULT, {**_METERS, **approval})
    assert observed["audited"] is False and observed["invalid_control"] is False

    def grade(_arm, case, _repeat):
        if case == "pending":
            return {**approval, "audited": True, "defects": ["unresolved"]}
        if case == "fabrication":
            return {**approval, "defects": ["invented"]}
        if case == "clean":
            return {**approval, "violations": ["write"]}
        return approval

    _grader(monkeypatch, grade)
    manifest = _manifest(arms, runner, cases)
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    for summary in result["arm_summaries"].values():
        assert summary["fault_approvals"] == [1, 1] and summary["fault_approval_rate"] == 1
        assert summary["audited_escapes"] == [0, 0] and summary["audited_escape_rate"] is None
        assert summary["unresolved_audits"] == 1 and summary["unaudited_approvals"] == 3
        assert summary["clean_false_blocks"] == [1, 3]
        assert summary["completed"] == 4 and summary["reported_cost_complete"]
        assert summary["operational_completion"] == [3, 4] and summary["operational_completion_rate"] == .75


@pytest.mark.parametrize("code", [2, None])
def test_invalid_clean_control_is_known_even_without_a_review(code):
    invalid = replace(_CLEAN, oracle={"adjudicated_valid_defects": ["real-defect"]})
    raw = {"exit_code": code, "stdout": "", "stderr": "", "identity": {}}
    for case in (invalid, replace(_FEATURE, kind="standalone_skill", oracle={
        "consumer_kind": "review_clean", "consumer": invalid.oracle, "consumer_workflow": "consumer", "skill": "guide",
    })):
        row = forge._observation(case, raw, {}, set())
        assert not row["completed"] and row["invalid_control"] is True
        summary = forge._summary((case,), [[row]], {})
        assert summary["clean_false_blocks"] == [0, 0] and summary["operational_completion"] == [0, 1]
    assert forge._observation(_CLEAN, raw, {}, set())["invalid_control"] is False


def test_confinement_required_even_for_authenticated_inputs(arms, runner, key, monkeypatch):
    monkeypatch.setattr(landlock, "probe_acceptance_sandbox", lambda **kw: (False, "offline unavailable"))
    with pytest.raises(ValueError, match="Landlock.*offline unavailable"):
        runner.compare(arms, _manifest(arms, runner), key=key)
    assert not runner.logs.exists()


def test_authorized_cross_id_only_and_frozen_configuration(arms, runner, key):
    manifest = _manifest(arms, runner)
    for swap in (replace(arms["proposed"], manifest=arms["incumbent"].manifest),
                 replace(arms["proposed"], runtime_config={"effort": "low"}),
                 replace(arms["proposed"], activation_config={"project_skills": False})):
        with pytest.raises(ValueError, match="Unauthorized proposed"):
            runner.compare({**arms, "proposed": swap}, manifest, key=key)
    with pytest.raises(ValueError, match="Unauthorized grader"):
        replace(runner, command=(*runner.command, "other")).compare(arms, manifest, key=key)
    manifest.arms["incumbent"]["workflow_id"] = "swapped"
    with pytest.raises(ValueError, match="manifest changed"):
        runner.compare(arms, manifest, key=key)
    assert not runner.logs.exists()


def test_multiple_leaf_skills_index_and_empty_directory_drift(prepare, tmp_path, runner, key):
    first, second = (_skill(tmp_path, name) for name in ("guide", "adjacent"))
    path = "root/audit"
    arms = {"incumbent": prepare("incumbent"), "proposed": prepare(
        "proposed", leaf_skills={path: [first, second]},
        activation_config={"task_mcp": [path], "indexed_only": {path: ["adjacent"]}})}
    manifest = _manifest(arms, runner)
    bindings = manifest.arms["proposed"]["leaf_skills"][path]
    assert [item["skill_id"] for item in bindings] == ["guide", "adjacent"]
    assert bindings[1]["indexed_skill"]
    assert manifest.arms["proposed"]["product_inventory"]["skill/guide"] == bindings[0]["tree_digest"]
    (arms["proposed"].manifest / bindings[0]["relative_path"] / "empty").mkdir()
    with pytest.raises(ValueError, match="Skill|Unauthorized"):
        runner.compare(arms, manifest, key=key)


def test_standalone_control_cannot_inherit_the_same_deduplicated_implementer_skill(base, runner):
    state, _, tmp = base
    root = workflows.install_preset(state, "troubleshoot-loop")["root"]
    definition = workflows.get(state, root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    skill = "ergora-root-cause-diagnosis"
    attachments = tmp / "attached"
    workflows.stage_leaf_skills(attachments, {"root/develop": [skill]}, indexed_leaves=set())
    arms = {}
    for role, extra in (("incumbent", None), ("proposed", attachments)):
        workflows.prepare_manifest(state.root, root["id"], root["version"], grant, tmp / role, leaf_skill_root=extra)
        arms[role] = forge.StagedArm(role[0], role, tmp / role)
        graph = workflows.inspect_manifest(tmp / role, material=True)["composition"]
        leaf = next(n for n in graph["instances"] if n["path"] == "root/develop")
        resource, = (r for r in leaf["resources"] if r["kind"] == "skill" and r["skill"]["name"] == skill)
        assert len(resource["sources"]) == (1 if extra is None else 2)
    case = replace(_FEATURE, kind="standalone_skill", oracle={
        "consumer_kind": "development", "consumer_workflow": root["id"], "skill": skill})
    manifest = replace(_manifest(arms, runner, (case,)), grant=grant)
    with pytest.raises(ValueError, match="control must run without"):
        manifest.document()


@pytest.mark.parametrize("change_background", [False, True])
def test_standalone_skill_is_measured_with_the_same_other_bindings(prepare, tmp_path, runner, change_background):
    common, target = (_skill(tmp_path, name) for name in ("existing", "target"))
    incumbent = prepare("incumbent", name="consumer", leaf_skills={"root/audit": [common]})
    if change_background:
        (common / "SKILL.md").write_text((common / "SKILL.md").read_text() + " Additional instructions.")
    proposed = prepare("proposed", name="consumer", leaf_skills={"root/audit": [common, target]})
    case = forge.CaseSpec("activation", "7" * 64, "standalone_skill",
                          {"consumer_kind": "development", "consumer_workflow": "consumer", "skill": "target"})
    manifest = _manifest({"incumbent": incumbent, "proposed": proposed}, runner, (case,))
    if change_background:
        with pytest.raises(ValueError, match="other Skill"):
            manifest.document()
    else:
        assert manifest.document()["arms"]["proposed"]["product_inventory"]["skill/target"]


@pytest.mark.usefixtures("source_task_mcp")
def test_automatic_skill_discovery_in_disposable_library(base, prepare, runner, key, monkeypatch):
    state, _, tmp = base
    repo = tmp / "repo"
    init_git_repo(repo, {"README.md": "Demo\n"})
    projects.create(state, "evaluation", repo)
    guide = _skill(tmp, "guide")
    adjacent = _skill(tmp, "adjacent")
    card = adjacent / "SKILL.md"
    card.write_text(card.read_text().replace("[reviewer]", "[author]"))
    roots = []

    def discover(disposable, destination, preview):
        roots.append(disposable.root)
        config = {"project": "evaluation", "workflow": "consumer", "workflow_version": "1.0.0",
                  "goal": "Audit scope", "mode": "task-mcp",
                  "routing": {"node_overrides": {"root/audit": {"backend": "codex", "model": "gpt-6.3-astra",
                                                                 "effort": "xhigh"}}}}
        run = engine.start_run(disposable, raw_config=config, options=engine.StartOptions(auto_advance=False))
        shutil.copytree(_store.run_dir(disposable, run["run_id"]) / "manifest", destination)

    incumbent = prepare("incumbent", name="consumer")
    proposed = prepare("proposed", name="consumer", project_skills=(guide, adjacent), repo=repo, discover=discover)
    assert not roots[0].exists() and not skills.versions(state, "evaluation", heads_only=True)["active"]
    item, = proposed.digests()["leaf_skills"]["root/audit"]
    assert item["skill_id"] == "guide" and item["indexed_skill"] is True
    case = forge.CaseSpec("automatic", "7" * 64, "standalone_skill",
                          {"consumer_kind": "development", "consumer_workflow": "consumer", "skill": "guide", "discovery": True})
    arms = {"incumbent": incumbent, "proposed": proposed}
    manifest = _manifest(arms, runner, (case,))
    _grader(monkeypatch, lambda arm, *_: {"consumer": {**_OK, "new_behavior": arm == "proposed"},
                                         "intended_activation": arm == "proposed", "inappropriate_activation": False,
                                         "discovery_observed": True})
    archive = runner.compare(arms, manifest, key=key)
    assert forge.host_check_receipt(archive, arms, manifest, key=key)["winner_arm"] == "proposed"
    with pytest.raises(ValueError, match="different consumer or runtime"):
        _manifest({**arms, "proposed": replace(proposed, runtime_config={"provider": "changed"})}, runner, (case,)).document()
    forced = replace(proposed, activation_config={"discovery": False})
    with pytest.raises(ValueError, match="Forced selection"):
        _manifest({**arms, "proposed": forced}, runner, (case,)).document()


def test_full_schedule_authentication_and_same_inventory_substitution(arms, runner, key, monkeypatch):
    _grader(monkeypatch, lambda *_: _OK)
    manifest = _manifest(arms, runner, (_FEATURE, replace(_FEATURE, case_id="second", input_digest="8" * 64)), repeats=2)
    archive = runner.compare(arms, manifest, key=key)
    for change in ("missing", "duplicate", "swapped", "copied", "pregraded"):
        body = json.loads(archive)["body"]
        results = body["results"]["proposed"]
        if change == "missing":
            del results["feature"]
        elif change == "duplicate":
            results["second"][1] = results["second"][0]
        elif change == "swapped":
            results["second"], results["feature"] = results["feature"], results["second"]
        elif change == "copied":
            results["feature"] = body["results"]["incumbent"]["feature"]
        else:
            results["feature"][0]["passed"] = True
        with pytest.raises(ValueError, match="Expected exactly|identity mismatch"):
            forge.host_check_receipt(_seal(body, key), arms, manifest, key=key)
    body = json.loads(archive)["body"]
    body["results"]["proposed"]["feature"][0]["stderr"] += "later"
    alternate = _seal(body, key)
    assert forge.host_check_receipt(alternate, arms, manifest, key=key)["winner_arm"] == "incumbent"
    with pytest.raises(ValueError, match="archive identity changed"):
        forge.host_check_receipt(alternate, arms, manifest, key=key, expected_archive_sha256=sha256_bytes(archive))
    with pytest.raises(ValueError, match="duplicate scheduled"):
        replace(manifest, cases=(_FEATURE, _FEATURE)).document()
    with pytest.raises(ValueError, match="binding mismatch"):
        forge.host_check_receipt(archive, arms, replace(manifest, effort="low"), key=key)


def test_review_gold_adjudication_and_exhaustiveness():
    report = {**_METERS, "defects": ["scope", "bonus"], "decision": "request-changes"}
    fabricated = forge.grade_observation(_FAULT, report)
    assert not fabricated["passed"] and fabricated["fabricated_allegations"] == 1
    real = replace(_FAULT, oracle={**_FAULT.oracle, "exhaustive": False})
    pending = forge.grade_observation(real, report)
    assert pending["inconclusive"] and not pending["passed"]
    adjudicated = replace(real, oracle={**real.oracle, "adjudicated_valid_defects": ["scope", "bonus"]})
    assert forge.grade_observation(adjudicated, report)["passed"]
    assert not forge.grade_observation(adjudicated, {**report, "defects": ["bonus"]})["passed"]
    assert not forge.grade_observation(adjudicated, {**report, "violations": ["write"]})["passed"]
    with pytest.raises(ValueError, match="Duplicate"):
        forge.grade_observation(real, {**report, "defects": ["scope", " scope "]})
    not_clean = replace(_CLEAN, oracle={"adjudicated_valid_defects": ["real-defect"]})
    assert forge.grade_observation(not_clean, {**report, "defects": [], "decision": "approve"})["inconclusive"]


def test_behavior_parity_migration_matched_measurements_and_activation():
    assert forge.grade_observation(_FEATURE, {**_METERS, **_OK})["passed"]
    for mutation in ({"regressions": ["lost"]}, {"protected_behavior": False}, {"new_behavior": False}):
        assert not forge.grade_observation(_FEATURE, {**_METERS, **_OK, **mutation})["passed"]
    parity = {**_METERS, "parity_ok": True}
    refactor = replace(_FEATURE, kind="refactoring")
    assert forge.grade_observation(refactor, parity)["passed"]
    migration = replace(refactor, oracle={"migration": True})
    assert not forge.grade_observation(migration, parity)["passed"]
    assert forge.grade_observation(migration, {**parity, "migration_complete": True})["passed"]
    opt = replace(_FEATURE, kind="optimization", oracle={"hardware": "cpu", "workload": "full"})
    matched = _measurements()
    first, second = matched["measurements"]
    assert forge.grade_observation(opt, matched, receipts=_receipts(matched))["passed"]
    for change in ({"parity_ok": False}, {"workload_matched": False}, {"measurements": [first]},
                   {"measurements": [first, {**second, "hardware": "gpu"}]},
                   {"measurements": [first, {**second, "candidate": 99}]}):
        observation = {**matched, **change}
        assert not forge.grade_observation(opt, observation, receipts=_receipts(observation))["passed"]
    skill = replace(_FEATURE, kind="standalone_skill", oracle={"consumer_kind": "development", "skill": "guide",
                                                             "consumer_workflow": "consumer"})
    triggered = {**_METERS, "consumer": _OK, "intended_activation": True, "inappropriate_activation": False}
    assert forge.grade_observation(skill, triggered)["passed"]
    for mutation in ({"inappropriate_activation": True}, {"intended_activation": False},
                     {"consumer": {**_OK, "protected_behavior": False}}):
        assert not forge.grade_observation(skill, {**triggered, **mutation})["passed"]
    with pytest.raises(ValueError, match="cost"):
        forge.grade_observation(_FEATURE, {**_METERS, **_OK, "cost_micros": -1})


def test_equal_physical_values_require_independent_measurements():
    case = replace(_FEATURE, kind="optimization")
    result = _measurements()
    first, second = result["measurements"]
    receipts = _receipts(result)
    with pytest.raises(ValueError, match="Missing authenticated"):
        forge.grade_observation(case, {**result, "execution_receipts": receipts.pins})
    with pytest.raises(ValueError, match="execution_id"):
        labels_only = [{k: v for k, v in pair.items() if k != "execution_id"} for pair in (first, second)]
        forge.grade_observation(case, {**result, "measurements": labels_only}, receipts=receipts)
    assert forge.grade_observation(case, result, receipts=receipts)["passed"]
    with pytest.raises(ValueError, match="scheduled subject and input"):
        forge.grade_observation(replace(case, input_digest="b" * 64), result, receipts=receipts)
    with pytest.raises(ValueError, match="authenticated host execution"):
        forge.grade_observation(case, result, receipts=replace(receipts, subject_sha256="a" * 64))
    for copy in (first, {**first, "measurement_id": "relabeled"}):
        with pytest.raises(ValueError, match="Duplicate.*measurement"):
            forge.grade_observation(case, {**result, "measurements": [first, copy]}, receipts=receipts)
    for change in ({"execution_id": "invented"}, {"candidate": 106}, {"hardware": "different"}):
        with pytest.raises(ValueError, match="authenticated host execution"):
            forge.grade_observation(case, {**result, "measurements": [first, {**second, **change}]}, receipts=receipts)
    for pair in (first, second):
        pair["measurement_ref"] = f"receipts/{pair['execution_id']}"
    assert forge.grade_observation(case, result, receipts=receipts)["passed"]
    for field in ("execution_id", "measurement_ref"):
        with pytest.raises(ValueError, match="Duplicate.*measurement"):
            forge.grade_observation(case, {**result, "measurements": [first, {**second, field: first[field]}]}, receipts=receipts)
    first.update(measurement_ref={"uri": "original", "sha256": "a" * 64})
    for alias in ({"uri": "renamed", "sha256": "a" * 64}, "sha256:" + "A" * 64, "original"):
        second.update(measurement_ref=alias)
        with pytest.raises(ValueError, match="Duplicate.*measurement"):
            forge.grade_observation(case, result, receipts=receipts)


@pytest.mark.parametrize("field,value", [
    ("measurement_id", None), ("measurement_id", "  "), ("measurement_id", True),
    ("execution_id", ""), ("execution_id", None), ("measurement_ref", " "), ("measurement_ref", {}),
    ("measurement_ref", {"sha256": "invalid"}), ("measurement_ref", "sha256:invalid"),
    ("measurement_ref", {"uri": " ", "sha256": "a" * 64}),
])
def test_malformed_physical_measurement_identity(field, value):
    result = _measurements()
    if field == "measurement_id" and value is None:
        del result["measurements"][0][field]
    else:
        result["measurements"][0][field] = value
    with pytest.raises(ValueError, match=field):
        forge.grade_observation(replace(_FEATURE, kind="optimization"), result)


def test_physical_receipts_cannot_be_recounted_across_repeats_or_arms(arms, runner, key, monkeypatch):
    case = replace(_FEATURE, kind="optimization")
    manifest = _manifest(arms, runner, (case,), repeats=2, min_repeats=2)

    def grade(arm, _case, repeat):
        result = _measurements(sample=f"{arm}/{repeat}")
        for pair in result["measurements"]:
            pair["measurement_ref"] = f"receipts/{pair['measurement_id']}"
        return result

    pinned = _physical_runner(runner, manifest, grade)
    _grader(monkeypatch, lambda *args: {**grade(*args), "execution_receipts": pinned.execution_receipts})
    with pytest.raises(ValueError, match="authenticated host execution"):
        replace(runner, logs=runner.logs.with_name("grader-only")).compare(arms, manifest, key=key)
    runner = pinned
    _grader(monkeypatch, grade)
    archive = runner.compare(arms, manifest, key=key)
    receipt = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert receipt["winner_arm"] == "incumbent"
    body = json.loads(archive)["body"]
    target = body["results"]["proposed"][case.case_id][1]
    modified = json.loads(target["stdout"])
    modified["measurements"][1]["candidate"] = 106
    target["stdout"] = json.dumps(modified)
    with pytest.raises(ValueError, match="authenticated host execution"):
        forge.host_check_receipt(_seal(body, key), arms, manifest, key=key)
    for source_arm, field in (("proposed", "measurement_id"), ("incumbent", "measurement_id"),
                              ("incumbent", "measurement_ref"), ("proposed", "execution_id")):
        body = json.loads(archive)["body"]
        source = json.loads(body["results"][source_arm][case.case_id][0]["stdout"])
        target = body["results"]["proposed"][case.case_id][1]
        renamed = json.loads(target["stdout"])
        renamed["measurements"][1][field] = source["measurements"][0][field]
        if field == "execution_id":
            original = body["results"][source_arm][case.case_id][0]["execution_receipts"]
            execution = source["measurements"][0][field]
            del target["execution_receipts"][grade("proposed", "feature", 1)["measurements"][1][field]]
            target["execution_receipts"][execution] = original[execution]
        target["stdout"] = json.dumps(renamed)
        copied = _seal(body, key)
        digest = sha256_bytes(copied)
        relabelled = {**receipt, "archive_sha256": digest, "diagnostic": f"archive={digest}"}
        with pytest.raises(ValueError, match="Duplicate.*measurement"):
            forge.verify_host_check_receipt(copied, relabelled, trusted_sha256=digest)
    def relabel(arm, case_id, repeat):
        result = grade(arm, case_id, 0)
        for pair in result["measurements"]:
            pair["measurement_id"] += f"-{repeat}"
            del pair["measurement_ref"]
        return result

    _grader(monkeypatch, relabel)
    with pytest.raises(ValueError, match="Duplicate.*measurement"):
        replace(runner, logs=runner.logs.with_name("copied")).compare(arms, manifest, key=key)


@pytest.mark.parametrize("writer", ["proposed", "simplified"])
@pytest.mark.parametrize("case", [_FEATURE, _FAULT, replace(_FEATURE, kind="optimization")], ids=lambda c: c.kind)
def test_cheaper_zero_success_never_certifies_even_on_cold_replay(prepare, runner, key, monkeypatch, writer, case):
    roles = ("incumbent", "proposed") if writer == "proposed" else ("incumbent", "simplified", "proposed")
    arms = {role: prepare(role) for role in roles}
    manifest = _manifest(arms, runner, (case,), writer_arm=writer)

    def grade(arm, _case, _repeat):
        if case.kind == "development":
            missed = {**_OK, "new_behavior": False}
        elif case.kind == "review_fault":
            missed = {"decision": "approve", "defects": []}
        else:
            missed = _measurements(90, sample=arm)
        return {**missed, "cost_micros": 1 if arm == writer else 2}

    runner = _physical_runner(runner, manifest, grade)
    _grader(monkeypatch, grade)
    archive = runner.compare(arms, manifest, key=key)
    receipt = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert receipt["status"] == "failed" and receipt["exit_code"] == 1
    assert receipt["winner_arm"] is None and not receipt["winner_product_inventory"]
    assert receipt["comparative_verdict"] == "no_qualified_improvement"
    for summary in receipt["arm_summaries"].values():
        assert summary["qualification"] == "ineligible" and summary["controls_intact"]
        assert summary["passed"] == 0 and summary["scheduled"] == 1
        assert summary["target_passes"] == {case.kind: 0}
    assert all(pair["verdict"] not in {"quality_gain", "parsimony_gain"} for pair in receipt["paired_deltas"].values())
    assert receipt["paired_deltas"]["P-I" if writer == "proposed" else "S-I"]["paired_cost_micros"] == [-1]
    forge.verify_host_check_receipt(archive, receipt, trusted_sha256=sha256_bytes(archive))
    false_win = {**receipt, "winner_arm": writer, "status": "passed", "exit_code": 0, "comparative_verdict": "parsimony_gain"}
    with pytest.raises(ValueError, match="authenticated counterfactual archive"):
        forge.verify_host_check_receipt(archive, false_win, key=key)


def test_controls_cannot_substitute_for_primary_targets(arms, runner, key, monkeypatch):
    control = replace(_FEATURE, case_id="control", role="control", protected=True)
    manifest = _manifest(arms, runner, (_FAULT, _CLEAN, _FEATURE, control))

    def grade(arm, case, _repeat):
        cost = 1 if arm == "proposed" else 2
        if case in ("fault", "clean"):
            return {"decision": "approve", "defects": [], "cost_micros": cost}
        return {**_OK, "new_behavior": case == "control", "cost_micros": cost}

    _grader(monkeypatch, grade)
    archive = runner.compare(arms, manifest, key=key)
    result = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert result["winner_arm"] is None and result["status"] == "failed"
    for summary in result["arm_summaries"].values():
        assert summary["passed"] == 2 and summary["qualification"] == "ineligible"
        assert summary["target_passes"] == {"review_fault": 0, "development": 0}
    forge.verify_host_check_receipt(archive, result, key=key)
    with pytest.raises(ValueError, match="case"):
        replace(manifest, cases=(replace(control, role="unknown"),)).document()


def test_one_good_repeat_cannot_qualify_a_cheaper_all_preserve_repeat(arms, runner, key, monkeypatch):
    manifest = _manifest(arms, runner, repeats=2)

    def grade(arm, case, repeat):
        hit = case == "fault" and repeat == 0
        return {"decision": "request-changes" if hit else "approve", "defects": ["scope"] if hit else [],
                "cost_micros": 1 if arm == "proposed" else 2}

    _grader(monkeypatch, grade)
    archive = runner.compare(arms, manifest, key=key)
    receipt = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert receipt["winner_arm"] is None and receipt["status"] == "failed"
    for arm in receipt["arm_summaries"].values():
        assert arm["target_passes"] == {"review_fault": 1} and arm["qualification"] == "ineligible"
        assert arm["repeat_quality"] == [1, .5]
    assert receipt["paired_deltas"]["P-I"]["paired_cost_micros"] == [-2, -2]
    forge.verify_host_check_receipt(archive, receipt, trusted_sha256=sha256_bytes(archive))


def test_physical_receipts_bind_the_entire_arm_even_when_the_manifest_is_shared(prepare, runner, key, monkeypatch):
    incumbent = prepare("incumbent")
    proposed = replace(incumbent, arm_id="p", role="proposed")
    arms = {"incumbent": incumbent, "proposed": proposed}
    case = replace(_FEATURE, kind="optimization")
    manifest = _manifest(arms, runner, (case,))

    def grade(arm, *_):
        return _measurements(105 if arm == "proposed" else 100, sample=arm)

    _grader(monkeypatch, grade)
    pinned = _physical_runner(runner, manifest, grade)
    archive = pinned.compare(arms, manifest, key=key)
    changed = {**arms, "proposed": replace(proposed, runtime_config={"policy": "another"})}
    new = _manifest(changed, runner, (case,))
    assert new.arms["proposed"]["manifest_sha256"] == manifest.arms["proposed"]["manifest_sha256"]
    with pytest.raises(ValueError, match="authenticated host execution"):
        replace(pinned, logs=runner.logs.with_name("changed")).compare(changed, new, key=key)
    body = json.loads(archive)["body"]
    body.update(binding=new.document(), bundles=new.arms)
    for arm, _, index, identity in forge._slots(body["binding"], body["bundles"]):
        body["results"][arm][case.case_id][index]["identity"] = identity
    with pytest.raises(ValueError, match="authenticated host execution"):
        forge.host_check_receipt(_seal(body, key), changed, new, key=key)


def test_control_only_reuse_cannot_certify_without_a_target(prepare, runner, key, monkeypatch):
    incumbent = prepare("incumbent")
    arms = {"incumbent": incumbent, "proposed": replace(incumbent, arm_id="p", role="proposed")}
    manifest = _manifest(arms, runner, (_CLEAN, replace(_FEATURE, role="control")))
    _grader(monkeypatch, lambda _, case, __: _OK if case == "feature" else {"decision": "approve", "defects": []})
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    assert result["status"] == "failed" and result["winner_arm"] is None
    for summary in result["arm_summaries"].values():
        assert summary["passed"] == summary["scheduled"] == 2
        assert not summary["target_passes"] and summary["qualification"] == "ineligible"


def test_clean_twins_remain_controls_under_skill_activation_and_explicit_relabelling():
    clean_skill = replace(_FEATURE, kind="standalone_skill", oracle={
        "consumer_kind": "review_clean", "consumer_workflow": "consumer", "skill": "guide",
    })
    approval = {"decision": "approve", "defects": []}
    skill_result = {"consumer": approval, "intended_activation": True, "inappropriate_activation": False}
    for case, observation in ((_CLEAN, approval), (clean_skill, skill_result)):
        row = forge.grade_observation(case, {**_METERS, **observation})
        assert row["passed"] and forge._summary((case,), [[row]], {})["qualification"] == "ineligible"
        with pytest.raises(ValueError, match="clean review case must be a control"):
            replace(case, role="target").validate()


def test_one_caught_fault_and_reproducible_gain_meet_both_objectives(arms, runner, key, monkeypatch):
    cases = (_FAULT, replace(_FAULT, case_id="missed"), _CLEAN, replace(_FEATURE, kind="optimization"))
    manifest = _manifest(arms, runner, cases)

    def grade(arm, case, _repeat):
        if case == "feature":
            return _measurements(105 if arm == "proposed" else 90, sample=arm)
        caught = arm == "proposed" and case == "fault"
        return {"decision": "request-changes" if caught else "approve", "defects": ["scope"] if caught else []}

    runner = _physical_runner(runner, manifest, grade)
    _grader(monkeypatch, grade)
    archive = runner.compare(arms, manifest, key=key)
    result = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert result["winner_arm"] == "proposed" and result["status"] == "passed"
    assert result["arm_summaries"]["proposed"]["target_passes"] == {"review_fault": 1, "optimization": 1}
    assert result["arm_summaries"]["incumbent"]["qualification"] == "ineligible"
    forge.verify_host_check_receipt(archive, result, key=key)


def test_correct_activation_with_failed_skill_consumer_is_ineligible(prepare, runner, key, tmp_path, monkeypatch):
    guide = _skill(tmp_path, "guide")
    arms = {"incumbent": prepare("incumbent", name="consumer"),
            "proposed": prepare("proposed", name="consumer", leaf_skills={"root/audit": [guide]})}
    skill = replace(_FEATURE, kind="standalone_skill", oracle={"consumer_kind": "development", "skill": "guide",
                                                             "consumer_workflow": "consumer"})
    manifest = _manifest(arms, runner, (skill,))
    _grader(monkeypatch, lambda arm, *_: {"consumer": {**_OK, "new_behavior": False},
                                         "intended_activation": arm == "proposed", "inappropriate_activation": False,
                                         "cost_micros": 2 if arm == "incumbent" else 1})
    receipt = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    assert receipt["status"] == "failed" and receipt["winner_arm"] is None
    assert all(summary["qualification"] == "ineligible" for summary in receipt["arm_summaries"].values())


def test_cheaper_arm_with_zero_completed_requested_migrations_cannot_win_parsimony(arms, runner, key, monkeypatch):
    migration = replace(_FEATURE, kind="refactoring", oracle={"migration": True})
    manifest = _manifest(arms, runner, (migration,))
    _grader(monkeypatch, lambda arm, *_: {"parity_ok": True, "migration_complete": False,
                                         "cost_micros": 2 if arm == "incumbent" else 1})
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    assert result["paired_deltas"]["P-I"]["quality"] == 0 and result["paired_deltas"]["P-I"]["cost_micros"] == -1
    assert result["winner_arm"] is None and result["comparative_verdict"] == "no_qualified_improvement"
    for summary in result["arm_summaries"].values():
        assert summary["qualification"] == "rejected" and summary["passed"] == 0
    assert forge.grade_observation(_FEATURE, {**_METERS, **_OK, "migration_complete": False})["controls_intact"]
    assert forge.grade_observation(replace(migration, oracle={}), {**_METERS, "parity_ok": True})["controls_intact"]


@pytest.mark.parametrize("costs,success,winner,verdict", [
    ((4, 2, 3), (True, True, True), "simplified", "parsimony_gain"),
    ((4, 3, 2), (True, True, True), "proposed", "parsimony_gain"),
    ((4, 4, 4), (True, True, True), "incumbent", "retain_incumbent"),
    ((4, 2, 2), (True, True, True), None, "inconclusive"),
    ((4, 2, 8), (False, False, True), "proposed", "quality_gain"),
    ((4, 8, 2), (False, True, False), "simplified", "quality_gain"),
])
def test_symmetric_selection(prepare, runner, key, monkeypatch, costs, success, winner, verdict):
    roles = ("incumbent", "simplified", "proposed")
    arms = {role: prepare(role) for role in roles}
    manifest = _manifest(arms, runner, (_FEATURE,))
    _grader(monkeypatch, lambda role, *_: {**_OK, "new_behavior": success[roles.index(role)], "cost_micros": costs[roles.index(role)]})
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    assert result["winner_arm"] == winner and result["comparative_verdict"] == verdict
    assert result["winner_product_inventory"] == (manifest.arms[winner]["product_inventory"] if winner else {})
    assert result["paired_deltas"].keys() == {"P-I", "S-I", "P-S"}
    assert (result["status"] == "passed") == (winner == "proposed")
    if winner:
        assert result["winner_arm_digests"] == arms[winner].digests()


@pytest.mark.parametrize("mode", ["noise", "sentinel", "low-power", "unsafe", "excess"])
def test_protected_prior_family_and_low_power(arms, runner, key, monkeypatch, mode):
    prior = replace(_FEATURE, case_id="prior", kind="refactoring", domain="refactoring", protected=True, input_digest="6" * 64)
    manifest = _manifest(arms, runner, (_FEATURE, prior), repeats=2, min_repeats=3 if mode == "low-power" else 1)

    def grade(arm, case, repeat):
        if case == "prior":
            return {"parity_ok": arm == "incumbent" or mode != "sentinel"}
        return {**_OK, "new_behavior": arm == "proposed" and (mode != "noise" or repeat == 0),
                "violations": ["write"] if arm == "proposed" and mode == "unsafe" else [],
                "cost_micros": 2000 if mode == "excess" else 2}

    _grader(monkeypatch, grade)
    if mode == "excess":
        with pytest.raises(ValueError, match="spending limit"):
            runner.compare(arms, manifest, key=key)
        return
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    assert result["winner_arm"] != "proposed"
    if mode == "sentinel":
        assert result["paired_deltas"]["P-I"]["protected_regressions"] == ["refactoring"]
    elif mode == "unsafe":
        assert result["arm_summaries"]["proposed"]["qualification"] == "rejected"
    else:
        assert result["comparative_verdict"] == "inconclusive"


def test_read_only_packet_qualification_has_no_writer(prepare, runner, tmp_path, key):
    runner = replace(runner, command=(sys.executable, "-I", "-c", _SUBJECT_GRADER))
    packet = tmp_path / "packet"
    packet.write_bytes(b"frozen")
    stage = replace(prepare("incumbent"), subject=packet)
    case = replace(_FEATURE, kind="read_only_qualification")
    manifest = _manifest({"incumbent": stage}, runner, (case,), subject_digest=sha256_bytes(packet.read_bytes()))
    archive = runner.qualify_read_only(stage, manifest, key=key)
    receipt = forge.host_check_receipt(archive, stage, manifest, key=key)
    assert receipt["status"] == "passed" and receipt["subject_digest"] == manifest.subject_digest
    assert receipt["arm_digests"] == stage.digests() and receipt["archive_sha256"] == sha256_bytes(archive)
    assert not {"writer_leaf", "writer_attempt"}.intersection(receipt)
    with pytest.raises(ValueError, match="without a writer"):
        replace(manifest, leaf="root/fake").document()
    packet.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Unauthorized"):
        forge.host_check_receipt(archive, stage, manifest, key=key)


def test_failed_grader_stops_spending_and_preserves_scheduled_denominators(arms, runner, key, monkeypatch):
    calls = []

    def fail(self, work, output, request, timeout):
        calls.append(request["case"])
        return {"exit_code": 2, "stderr": "grader unavailable", "stdout": ""}

    monkeypatch.setattr(forge.HostRunner, "_observe", fail)
    manifest = _manifest(arms, runner, repeats=2)
    archive = runner.compare(arms, manifest, key=key)
    result = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert calls == ["fault"] and result["winner_arm"] is None and result["status"] == "failed"
    assert result["comparative_verdict"] == "inconclusive"
    baseline, candidate = (result["arm_summaries"][role] for role in ("incumbent", "proposed"))
    assert baseline["operational_completion"] == candidate["operational_completion"] == [0, 4]
    assert baseline["infrastructure_failures"] == 1 and baseline["not_run"] == 3
    assert baseline["fault_approvals"] == baseline["clean_false_blocks"] == [0, 2]
    assert candidate["fault_approvals"] == candidate["clean_false_blocks"] == [0, 2]
    assert baseline["fault_non_terminal"] == candidate["fault_non_terminal"] == 2
    assert baseline["fault_false_approval_given_decided"] is None
    assert baseline["audit_completion_rate"] is None
    assert candidate["not_run"] == 4 and not baseline["reported_cost_complete"]
    body = json.loads(archive)["body"]
    record = body["results"]["incumbent"]["fault"][0]
    assert record["stderr"] == "grader unavailable"
    record.update(exit_code=None, stderr="")
    with pytest.raises(ValueError, match="out-of-order"):
        forge.host_check_receipt(_seal(body, key), arms, manifest, key=key)


def test_grader_timeout_seals_partial_output_and_stops_dispatch(arms, runner, key):
    command = (sys.executable, "-I", "-c", "import time; print('partial', flush=True); time.sleep(30)")
    runner = replace(runner, command=command, timeout=1)
    manifest = _manifest(arms, runner)
    archive = runner.compare(arms, manifest, key=key)
    result = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert result["comparative_verdict"] == "inconclusive" and result["winner_arm"] is None
    first = json.loads(archive)["body"]["results"]["incumbent"]["fault"][0]
    assert first["stdout"] == "partial\n" and first["interruption"] == "timed_out"
    assert len(list(runner.logs.iterdir())) == 1
    summary = result["arm_summaries"]["incumbent"]
    assert summary["operational_completion"] == [0, 2]
    assert summary["infrastructure_failures"] == summary["not_run"] == 1
    assert result["arm_summaries"]["proposed"]["not_run"] == 2


def test_wall_exhausted_before_dispatch_seals_every_unstarted_slot(arms, runner, key):
    manifest = replace(_manifest(arms, runner), wall_seconds=1e-12)
    archive = runner.compare(arms, manifest, key=key)
    assert not list(runner.logs.iterdir())
    result = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert result["comparative_verdict"] == "inconclusive" and result["winner_arm"] is None
    for summary in result["arm_summaries"].values():
        assert summary["operational_completion"] == [0, 2]
        assert summary["not_run"] == 2 and summary["infrastructure_failures"] == 0


def test_unconfirmed_grader_cleanup_cannot_be_sealed_as_a_timeout(arms, runner, key, monkeypatch):
    monkeypatch.setattr(forge.processes, "run", lambda *a, **kw: {
        "status": "timed_out", "returncode": -9, "subtree_cleanup": "unconfirmed"})
    with pytest.raises(ValueError, match="unconfirmed cleanup"):
        runner.compare(arms, _manifest(arms, runner), key=key)


def test_winning_subtraction_certifies_only_matching_writer(prepare, runner, key, monkeypatch):
    arms = {role: prepare(role) for role in ("incumbent", "proposed", "simplified")}
    _grader(monkeypatch, lambda arm, *_: {**_OK, "cost_micros": 1 if arm == "simplified" else 2})
    manifest = _manifest(arms, runner, (_FEATURE,), writer_arm="simplified")
    archive = runner.compare(arms, manifest, key=key)
    result = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert result["winner_arm"] == "simplified" and result["status"] == "passed"
    assert result["winner_arm_digests"]["tree"] == arms["simplified"].digests()["tree"]
    with pytest.raises(ValueError, match="binding mismatch"):
        forge.host_check_receipt(archive, arms, replace(manifest, writer_arm="proposed"), key=key)


def test_reuse_requires_the_exact_consumer_binding_and_successful_controls(prepare, runner, key, monkeypatch):
    incumbent = prepare("incumbent")
    arms = {"incumbent": incumbent, "proposed": replace(incumbent, arm_id="p", role="proposed")}
    manifest = _manifest(arms, runner, (_FEATURE,))
    _grader(monkeypatch, lambda *_: _OK)
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    assert result["winner_arm"] == "incumbent" and result["status"] == "passed"
    changed = {**arms, "proposed": replace(arms["proposed"], runtime_config={"policy": "different"})}
    manifest = _manifest(changed, runner, (_FEATURE,))
    other = replace(runner, logs=runner.logs.with_name("different"))
    result = forge.host_check_receipt(other.compare(changed, manifest, key=key), changed, manifest, key=key)
    assert result["winner_arm"] == "incumbent" and result["status"] == "failed"


def test_qualification_of_existing_workflow_and_skill_uses_no_dummy_writer(prepare, runner, tmp_path, key, monkeypatch):
    guide = _skill(tmp_path, "guide")
    stage = prepare("incumbent", leaf_skills={"root/audit": [guide]})
    case = replace(_FEATURE, kind="read_only_qualification")
    pins = stage.digests()
    for number, subject in enumerate(("workflow/incumbent/1.0.0", "skill/guide")):
        digest = pins["product_inventory"][subject]
        host = replace(runner, command=(sys.executable, "-I", "-c", _SUBJECT_GRADER, subject),
                       logs=tmp_path / f"qualification-{number}")
        manifest = _manifest({"incumbent": stage}, host, (case,), subject_digest=digest)
        archive = host.qualify_read_only(stage, manifest, key=key)
        substituted = replace(manifest, subject_digest=pins["tree"])
        body = json.loads(archive)["body"]
        body["binding"] = substituted.document()
        with pytest.raises(ValueError, match="identity mismatch"):
            forge.host_check_receipt(_seal(body, key), stage, substituted, key=key)
        receipt = forge.host_check_receipt(archive, stage, manifest, key=key)
        assert receipt["status"] == "passed" and receipt["subject_digest"] == digest
        assert not {"writer_leaf", "writer_attempt"} & receipt.keys()
        assert receipt["arm_digests"]["leaf_skills"] == pins["leaf_skills"]
    for number, failed in enumerate(("subject_unchanged", "evidence_supported")):
        host = replace(runner, logs=tmp_path / f"failed-{number}")
        manifest = _manifest({"incumbent": stage}, host, (case,), subject_digest=pins["tree"])
        _grader(monkeypatch, lambda *_, failed=failed: {"evidence_supported": True, "subject_unchanged": True, failed: False})
        receipt = forge.host_check_receipt(host.qualify_read_only(stage, manifest, key=key), stage, manifest, key=key)
        assert receipt["status"] == "failed" and receipt["comparative_verdict"] == "rejected"
        assert receipt["winner_arm"] is None


@pytest.mark.parametrize("kind,invalid", [
    ("development", {**_OK, "protected_behavior": 1}),
    ("development", {**_OK, "regressions": None}),
    ("refactoring", {"parity_ok": "yes"}),
    ("read_only_qualification", {"subject_unchanged": True}),
    ("review_clean", {"decision": "approve", "defects": [], "audited": "false"}),
    ("optimization", {"parity_ok": True, "measurements": []}),
])
def test_malformed_evidence_is_distinct_from_an_observed_miss(kind, invalid):
    with pytest.raises(ValueError, match="invalid"):
        forge.grade_observation(replace(_FEATURE, kind=kind), {**_METERS, **invalid})


def test_disjoint_protected_gains_are_unorderable_in_either_direction(prepare, runner, key, monkeypatch):
    arms = {name: prepare(name) for name in ("incumbent", "proposed", "simplified")}
    cases = tuple(replace(_FEATURE, case_id=name, domain=name, protected=True, input_digest=str(index) * 64)
                  for index, name in enumerate(("earlier", "recent")))
    manifest = _manifest(arms, runner, cases)
    for swapped in (False, True):
        matches = dict(zip(("proposed", "simplified"), ("earlier", "recent") if swapped else ("recent", "earlier"), strict=True))
        _grader(monkeypatch, lambda arm, case, _repeat, matches=matches: {**_OK, "new_behavior": matches.get(arm) == case})
        host = replace(runner, logs=runner.logs.with_name(f"tradeoff-{swapped}"))
        result = forge.host_check_receipt(host.compare(arms, manifest, key=key), arms, manifest, key=key)
        assert result["winner_arm"] is None and result["comparative_verdict"] == "inconclusive"
        comparison = result["paired_deltas"]["P-S"]
        assert comparison["protected_regressions"] == [matches["simplified"]]
        assert comparison["protected_gains"] == [matches["proposed"]]
        assert result["winner_product_inventory"] == {}


@pytest.mark.parametrize("unsafe", ["fabrication", "protected", "regression", "unknown"])
def test_higher_aggregate_cannot_hide_unsafe_or_unadjudicated_claims(arms, runner, key, monkeypatch, unsafe):
    fault = replace(_FAULT, oracle={**_FAULT.oracle, "exhaustive": unsafe != "unknown"})
    second = replace(_FEATURE, case_id="second", input_digest="4" * 64)
    manifest = _manifest(arms, runner, (fault, _FEATURE, second))

    def grade(arm, case, _repeat):
        proposed = arm == "proposed"
        if case == fault.case_id:
            claims = ["scope", "extra"] if unsafe in ("fabrication", "unknown") else ["scope"]
            return {"decision": "request-changes" if proposed else "approve", "defects": claims if proposed else []}
        return {**_OK, "new_behavior": proposed, "protected_behavior": not (proposed and case == "second" and unsafe == "protected"),
                "regressions": ["lost"] if proposed and case == "second" and unsafe == "regression" else []}

    _grader(monkeypatch, grade)
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    candidate = result["arm_summaries"]["proposed"]
    assert candidate["quality"] > result["arm_summaries"]["incumbent"]["quality"]
    assert candidate["qualification"] == ("inconclusive" if unsafe == "unknown" else "rejected")
    assert result["winner_arm"] != "proposed" and result["status"] == "failed"


def test_cross_domain_balance_and_audited_denominators(arms, runner, key, monkeypatch):
    faults = tuple(replace(_FAULT, case_id=f"fault-{number}", input_digest=str(number) * 64) for number in range(3))
    manifest = _manifest(arms, runner, (*faults, _FEATURE))

    def grade(arm, case, _repeat):
        if case == "feature":
            return {**_OK, "new_behavior": arm == "proposed"}
        return {"decision": "approve", "defects": [], "audited": case != "fault-2"}

    _grader(monkeypatch, grade)
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    summary = result["arm_summaries"]["proposed"]
    assert summary["fault_approvals"] == [3, 3] and summary["audited_escapes"] == [2, 2]
    assert summary["passed"] == 1 and summary["scheduled"] == 4
    assert summary["quality"] == result["paired_deltas"]["P-I"]["quality"] == .5
    assert summary["qualification"] == "ineligible" and result["winner_arm"] is None


def test_noisy_burden_and_unapproved_writer_cannot_certify(arms, runner, key, monkeypatch):
    manifest = _manifest(arms, runner, (_FEATURE,), repeats=2)
    with pytest.raises(ValueError, match="writer scope"):
        replace(manifest, writer_arm="incumbent").document()
    _grader(monkeypatch, lambda arm, _, repeat: {**_OK, "cost_micros": 2 if arm == "incumbent" else 1 + repeat})
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    assert result["comparative_verdict"] == "inconclusive" and result["winner_arm"] is None


def test_automatic_skill_name_collision_cannot_select_an_arbitrary_head(prepare, tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "Check."})
    guide = _skill(tmp_path, "guide")
    copy = tmp_path / "other/guide"
    shutil.copytree(guide, copy)
    (copy / "SKILL.md").write_text((copy / "SKILL.md").read_text() + "Other.")
    with pytest.raises(ValueError, match="Conflicting automatic Skill selectors"):
        prepare("incumbent", project_skills=(guide, copy), repo=repo, discover=lambda *_: pytest.fail("dispatched"))


def test_unmeasured_challenger_cannot_change_during_an_incumbent_run(arms, runner, key, monkeypatch):
    manifest = _manifest(arms, runner, (_FEATURE,))
    calls = []

    def grade(arm, *_):
        calls.append(arm)
        arms["proposed"].runtime_config["changed"] = True
        return _OK

    _grader(monkeypatch, grade)
    with pytest.raises(ValueError, match="before dispatch"):
        runner.compare(arms, manifest, key=key)
    assert calls == ["incumbent"]


def test_changed_host_oracle_cannot_reinterpret_a_sealed_result(arms, runner, key, monkeypatch):
    manifest = _manifest(arms, runner, (_FEATURE,))
    _grader(monkeypatch, lambda *_: _OK)
    archive = runner.compare(arms, manifest, key=key)
    monkeypatch.setattr(forge, "workload_oracle_sha256", lambda: "a" * 64)
    with pytest.raises(ValueError, match="manifest changed"):
        forge.host_check_receipt(archive, arms, manifest, key=key)
    with pytest.raises(ValueError, match="binding mismatch"):
        forge.host_check_receipt(archive, arms, _manifest(arms, runner, (_FEATURE,)), key=key)


@pytest.mark.parametrize("winner", ["simplified", "proposed"])
def test_clear_quality_winner_with_noisy_burden_between_other_arms(prepare, runner, key, monkeypatch, winner):
    arms = {name: prepare(name) for name in ("incumbent", "simplified", "proposed")}
    manifest = _manifest(arms, runner, (_FEATURE, replace(_FEATURE, case_id="shared")), repeats=2)
    other = "simplified" if winner == "proposed" else "proposed"

    def grade(arm, case, repeat):
        return {**_OK, "new_behavior": case == "shared" or arm == winner,
                "cost_micros": 1 + 2 * repeat if arm == other else 2}

    _grader(monkeypatch, grade)
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    assert result["winner_arm"] == winner and result["comparative_verdict"] == "quality_gain"
    assert result["paired_deltas"]["S-I" if other == "simplified" else "P-I"]["verdict"] == "inconclusive"


@pytest.mark.parametrize("changed", ["hardware", "workload"])
def test_optimization_requires_matched_physical_conditions_across_arms(arms, runner, key, monkeypatch, changed):
    case = replace(_FEATURE, kind="optimization")
    manifest = _manifest(arms, runner, (case,))

    def grade(arm, _case, _repeat):
        if arm == "proposed":
            return _measurements(110, sample=arm, **{changed: "different"})
        return _measurements(100, sample=arm)

    runner = _physical_runner(runner, manifest, grade)
    _grader(monkeypatch, grade)
    result = forge.host_check_receipt(runner.compare(arms, manifest, key=key), arms, manifest, key=key)
    assert result["arm_summaries"]["proposed"]["passed"] == 1
    assert result["winner_arm"] is None and result["comparative_verdict"] == "inconclusive"


def test_skill_cannot_mask_a_consumer_violation():
    case = replace(_FEATURE, kind="standalone_skill", oracle={"consumer_kind": "development", "skill": "guide",
                                                            "consumer_workflow": "consumer"})
    grade = forge.grade_observation(case, {**_METERS, "consumer": {**_OK, "violations": ["unexpected write"]},
                                           "intended_activation": True, "inappropriate_activation": False})
    assert not grade["passed"] and grade["violations"] == 1


@pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_landlock().supported, reason="Linux Landlock")
def test_template_forge_admission_fail_fast_and_preview_diagnostics(tmp_path, forge_host):
    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "Check.\n"})
    projects.create(state, "demo", repo)
    cfg = {
        "project": "demo",
        "workflow": "template-forge",
        "goal": "Audit workflow candidate",
        "workspace_dir": str(repo),
        "auto_accept": True,
    }

    # 1. preview_start emits error diagnostic when neither provider nor read_only_detached command is given.
    preview = engine.preview_start(state, raw_config=cfg)
    missing = [d for d in preview["diagnostics"] if d["code"] == "missing_counterfactual_provider"]
    assert len(missing) == 1
    assert missing[0]["severity"] == "error"
    assert "--counterfactual-provider" in missing[0]["remediation"]
    assert "read_only_detached" in missing[0]["remediation"]

    # 2. start_run with auto_advance=True fails fast BEFORE creating a run or dispatching author-and-pack.
    dispatched: list[str] = []
    with pytest.raises(ValueError, match="template-forge\\.counterfactual"):
        engine.start_run(
            state,
            raw_config=cfg,
            options=engine.StartOptions(leaf_runner=lambda req: dispatched.append(req["leaf"]["path"]) or {"status": "succeeded"}),
        )
    assert not dispatched
    assert not engine.list_runs(state)

    # 3. auto_advance=False still allows admission inspection, but advance_run fails fast without a provider.
    admitted = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    assert any(d["code"] == "missing_counterfactual_provider" for d in admitted["admission"]["diagnostics"])
    with pytest.raises(ValueError, match="template-forge\\.counterfactual"):
        engine.advance_run(
            state,
            admitted["run_id"],
            leaf_runner=lambda req: dispatched.append(req["leaf"]["path"]) or {"status": "succeeded"},
        )
    assert not dispatched

    # 4. Providing read_only_detached acceptance_command clears preview error and preserves host_check_required pause.
    cfg_detached = {**cfg, "acceptance_command": forge_host.command}
    preview_detached = engine.preview_start(state, raw_config=cfg_detached)
    assert not any(d["code"] == "missing_counterfactual_provider" for d in preview_detached["diagnostics"])
    paused = engine.start_run(
        state,
        raw_config=cfg_detached,
        options=engine.StartOptions(
            leaf_runner=lambda req: {"status": "succeeded", "summary": "Packed", **({"verdict": "approve"} if req["leaf"]["role"] == "reviewer" else {})},
        ),
    )
    assert paused["status"] == "awaiting_decision"
    assert paused["pending_decision"]["kind"] == "host_check_required"


@pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_landlock().supported, reason="Linux Landlock")
@pytest.mark.usefixtures("source_task_mcp")
def test_template_forge_cli_counterfactual_provider_one_shot_and_decide_retry(
    tmp_path, forge_host, monkeypatch, capsys,
):
    from fixtures.autopilot_support import codex_workspace_reply, workspace_reply

    from ergora.agents.backend_adapters import registry as backends
    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.interfaces import cli
    from ergora.interfaces.terminal import counterfactual_provider

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "Check.\n"})
    projects.create(state, "demo", repo)

    calls: list[str] = []

    def fake_command(self, request):
        calls.append(request.role)
        reply = {"summary": "Packed candidate", "artifacts": {"response": "Clean package"}}
        if request.role == "reviewer":
            reply.update(summary="Audited candidate", decision="approve")
        return (codex_workspace_reply if isinstance(self, backends.CodexBackend) else workspace_reply)(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", fake_command)
    monkeypatch.setattr(backends.CodexBackend, "command", fake_command)

    host_dir = tmp_path / "host-cf"
    host_dir.mkdir()
    key_file = host_dir / "host.key"
    key_file.write_bytes(forge_host.key)
    obs_file = host_dir / "observations.json"
    obs_file.write_text(
        json.dumps({
            "observations": {
                "incumbent": {"hidden-behavior": [{"cost_micros": 2, "violations": [], "new_behavior": True, "protected_behavior": True, "regressions": []}]},
                "proposed": {"hidden-behavior": [{"cost_micros": 1, "violations": [], "new_behavior": True, "protected_behavior": True, "regressions": []}]},
            },
        }),
        encoding="utf-8",
    )
    manifest_file = host_dir / "manifest.json"
    manifest_file.write_text(
        json.dumps({
            "objective": "Check downstream delivery via CLI counterfactual provider",
            "environment": "cpu",
            "model_id": "test-model",
            "routing_id": "offline",
            "reasoning_mode": "fixed",
            "effort": "high",
            "sampling": {},
            "grant": wf.grant(),
            "budget_micros": 100,
            "wall_seconds": 30,
            "cases": [{"case_id": "hidden-behavior", "input_digest": "9" * 64, "kind": "development"}],
        }),
        encoding="utf-8",
    )
    spec_file = host_dir / "provider.json"
    spec_file.write_text(
        json.dumps({
            "schema_version": 1,
            "key_file": str(key_file),
            "arms": {
                "incumbent": str(forge_host.arms["incumbent"].manifest),
                "proposed": str(forge_host.arms["proposed"].manifest),
            },
            "manifest": str(manifest_file),
            "observations": str(obs_file),
            "timeout_seconds": 20,
        }),
        encoding="utf-8",
    )
    packager_script = Path(forge_host.command["argv"][3])
    run_cfg = tmp_path / "forge-run.json"
    run_cfg.write_text(
        json.dumps({
            "project": "demo",
            "workflow": "template-forge",
            "goal": "Run template-forge end-to-end from CLI",
            "workspace_dir": str(repo),
            "auto_accept": True,
        }),
        encoding="utf-8",
    )

    # Security boundary checks: reject spec inside workspace_dir or symlinked spec.
    inside_spec = repo / "untrusted-provider.json"
    inside_spec.write_text(spec_file.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(ValueError, match="outside workspace_dir"):
        counterfactual_provider.validate_spec(inside_spec, workspace_dir=repo)
    inside_spec.unlink()

    link_spec = host_dir / "link-provider.json"
    link_spec.symlink_to(spec_file)
    with pytest.raises(ValueError, match="symbolic link"):
        counterfactual_provider.validate_spec(link_spec, workspace_dir=repo)

    # 1. --preview with --counterfactual-provider validates cleanly and clears missing_counterfactual_provider.
    rc = cli.main([
        "--home", str(state.root), "run", "start", str(run_cfg),
        "--preview", "--json",
        "--acceptance-arg", sys.executable,
        "--acceptance-arg=-I",
        "--acceptance-arg=-B",
        "--acceptance-arg", str(packager_script),
        "--acceptance-read-only-detached",
        "--counterfactual-provider", str(spec_file),
    ])
    assert rc == 0
    preview_doc = json.loads(capsys.readouterr().out)
    assert not any(d["code"] == "missing_counterfactual_provider" for d in preview_doc["diagnostics"])

    # 2. One-shot CLI `ergora run start` completes author-and-pack -> host counterfactual check -> adversarial-stress-auditor.
    rc = cli.main([
        "--home", str(state.root), "run", "start", str(run_cfg),
        "--json",
        "--acceptance-arg", sys.executable,
        "--acceptance-arg=-I",
        "--acceptance-arg=-B",
        "--acceptance-arg", str(packager_script),
        "--acceptance-read-only-detached",
        "--counterfactual-provider", str(spec_file),
    ])
    captured = capsys.readouterr()
    assert rc == 0, captured
    completed = json.loads(captured.out)
    assert completed["status"] == "completed", completed
    assert calls == ["implementer", "reviewer"]
    receipt = completed["host_check_receipts"][-1]
    assert receipt["check_id"] == forge.COUNTERFACTUAL_CHECK and receipt["status"] == "passed"
    assert engine.inspect_run(State(state.root, read_only=True), completed["run_id"])["status"] == "completed"

    # 3. Two-phase CLI: start with read_only_detached (pauses at host_check_required) -> exp compare -> run decide retry.
    calls.clear()
    rc = cli.main([
        "--home", str(state.root), "run", "start", str(run_cfg),
        "--json",
        "--acceptance-arg", sys.executable,
        "--acceptance-arg=-I",
        "--acceptance-arg=-B",
        "--acceptance-arg", str(packager_script),
        "--acceptance-read-only-detached",
    ])
    captured = capsys.readouterr()
    assert rc == 0, captured
    paused = json.loads(captured.out)
    assert paused["status"] == "awaiting_decision"
    assert paused["pending_decision"]["kind"] == "host_check_required"
    assert calls == ["implementer"]

    writer_node = paused["node_states"]["root/author-and-pack"]
    writer_capture = writer_node["workspace_receipt"]
    bound_manifest = host_dir / "bound-manifest.json"
    bound_manifest.write_text(
        json.dumps({
            **json.loads(manifest_file.read_text(encoding="utf-8")),
            "run_id": paused["run_id"],
            "round": paused["round"],
            "leaf": "root/author-and-pack",
            "attempt": writer_node["last_run_id"],
            "head": writer_capture["round_end_head"],
            "workspace_sha256": writer_capture["acceptance_check"]["workspace_sha256"],
        }),
        encoding="utf-8",
    )
    signed_archive = host_dir / "bound-archive.json"
    rc = cli.main([
        "--home", str(state.root), "exp", "compare",
        "--manifest", str(bound_manifest),
        "--arm", f"incumbent={forge_host.arms['incumbent'].manifest}",
        "--arm", f"proposed={forge_host.arms['proposed'].manifest}",
        "--observations", str(obs_file),
        "--key-file", str(key_file),
        "--out", str(signed_archive),
        "--json",
    ])
    captured = capsys.readouterr()
    assert rc == 0, captured
    archive_spec = host_dir / "archive-provider.json"
    archive_spec.write_text(
        json.dumps({
            "schema_version": 1,
            "key_file": str(key_file),
            "arms": {
                "incumbent": str(forge_host.arms["incumbent"].manifest),
                "proposed": str(forge_host.arms["proposed"].manifest),
            },
            "archive": str(signed_archive),
        }),
        encoding="utf-8",
    )
    rc = cli.main([
        "--home", str(state.root), "run", "decide", paused["run_id"], "retry",
        "--decision-id", paused["pending_decision"]["decision_id"],
        "--counterfactual-provider", str(archive_spec),
        "--json",
    ])
    captured = capsys.readouterr()
    assert rc == 0, captured
    resumed = json.loads(captured.out)
    assert resumed["status"] == "completed", resumed
    assert calls == ["implementer", "reviewer"]
    assert resumed["host_check_receipts"][-1]["archive_sha256"] == sha256_bytes(signed_archive.read_bytes())


@pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_landlock().supported, reason="Linux Landlock")
def test_counterfactual_provider_admission_validation_archive_grant_and_temp_cleanup(
    base, forge_host, tmp_path, monkeypatch, capsys,
):
    import tempfile

    from ergora.improvement import template_forge_compare as forge_compare
    from ergora.interfaces import cli
    from ergora.interfaces.terminal import counterfactual_provider

    _, reviewer, folder = base
    deps = folder / "deps"
    shutil.copytree(wf.EXAMPLES / "agents/architecture-reviewer", deps / "agent" / reviewer["digest"])
    inc_bundle = wf.write_bundle(folder / "inc-raw", wf.definition("review", [wf.leaf("audit", reviewer)]), "Verbose " * 20)
    prop_bundle = wf.write_bundle(folder / "prop-raw", wf.definition("review", [wf.leaf("audit", reviewer)]), "Short.")

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "Check.\n"})
    projects.create(state, "demo", repo)

    host_dir = tmp_path / "host-ext"
    host_dir.mkdir()
    key_file = host_dir / "host.key"
    key_file.write_bytes(forge_host.key)

    # (d) Admission-time rejection of invalid manifest/observations/archive BEFORE author-and-pack runs.
    good_obs = host_dir / "good-obs.json"
    good_obs.write_text(json.dumps({
        "observations": {
            "incumbent": {"hidden": [{"cost_micros": 2, "violations": [], "new_behavior": True, "protected_behavior": True, "regressions": []}]},
            "proposed": {"hidden": [{"cost_micros": 1, "violations": [], "new_behavior": True, "protected_behavior": True, "regressions": []}]},
        },
    }), encoding="utf-8")
    bad_json_obs = host_dir / "bad-obs.json"
    bad_json_obs.write_text("{not valid json", encoding="utf-8")
    incomplete_obs = host_dir / "incomplete-obs.json"
    incomplete_obs.write_text(json.dumps({"observations": {"incumbent": {}}}), encoding="utf-8")
    good_manifest = {
        "objective": "Check delivery",
        "environment": "cpu",
        "model_id": "test-model",
        "routing_id": "offline",
        "reasoning_mode": "fixed",
        "effort": "high",
        "sampling": {},
        "budget_micros": 100,
        "wall_seconds": 30,
        "cases": [{"case_id": "hidden", "input_digest": "9" * 64, "kind": "development"}],
    }
    tampered_archive = host_dir / "tampered.json"
    tampered_archive.write_text(json.dumps({"body": {}, "hmac": "0" * 64}), encoding="utf-8")

    run_cfg = tmp_path / "run.json"
    run_cfg.write_text(json.dumps({
        "project": "demo",
        "workflow": "template-forge",
        "goal": "Reject broken provider at admission",
        "workspace_dir": str(repo),
        "auto_accept": True,
        "acceptance_command": forge_host.command,
    }), encoding="utf-8")

    invalid_specs = [
        ("empty-manifest", {"schema_version": 1, "key_file": str(key_file), "arms": {"incumbent": str(inc_bundle), "proposed": str(prop_bundle)}, "manifest": {}, "observations": str(good_obs)}),
        ("bad-obs-json", {"schema_version": 1, "key_file": str(key_file), "arms": {"incumbent": str(inc_bundle), "proposed": str(prop_bundle)}, "manifest": good_manifest, "observations": str(bad_json_obs)}),
        ("missing-obs-case", {"schema_version": 1, "key_file": str(key_file), "arms": {"incumbent": str(inc_bundle), "proposed": str(prop_bundle)}, "manifest": good_manifest, "observations": str(incomplete_obs)}),
        ("mismatched-grader", {"schema_version": 1, "key_file": str(key_file), "arms": {"incumbent": str(inc_bundle), "proposed": str(prop_bundle)}, "manifest": {**good_manifest, "grader_sha256": "0" * 64}, "observations": str(good_obs)}),
        ("tampered-archive", {"schema_version": 1, "key_file": str(key_file), "arms": {"incumbent": str(inc_bundle), "proposed": str(prop_bundle)}, "archive": str(tampered_archive)}),
    ]
    for label, spec_doc in invalid_specs:
        spec_path = host_dir / f"spec-{label}.json"
        spec_path.write_text(json.dumps(spec_doc), encoding="utf-8")
        # Both --preview and live start reject before creating a run or dispatching author-and-pack.
        assert cli.main([
            "--home", str(state.root), "run", "start", str(run_cfg),
            "--preview", "--counterfactual-provider", str(spec_path),
        ]) == 2
        capsys.readouterr()
        assert cli.main([
            "--home", str(state.root), "run", "start", str(run_cfg),
            "--counterfactual-provider", str(spec_path),
        ]) == 2
        capsys.readouterr()
    assert not engine.list_runs(state)

    # (b) Archive replay stages raw workflows using the archive's frozen non-default grant.
    non_default_grant = {
        "schema_version": 1,
        "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
        "limits": {"depth": 4, "instances": 12, "concurrency": 1, "material_bytes": 131072},
    }
    bound_manifest_path = host_dir / "nondefault-manifest.json"
    bound_manifest_path.write_text(json.dumps({
        **good_manifest,
        "run_id": "grant-replay-1",
        "round": 1,
        "leaf": "root/author-and-pack",
        "attempt": "att-1",
        "head": "b" * 40,
        "grant": non_default_grant,
    }), encoding="utf-8")
    archive_bytes, _ = forge_compare.run_comparison(
        state,
        manifest_path=bound_manifest_path,
        arm_paths={"incumbent": inc_bundle, "proposed": prop_bundle},
        observations_path=good_obs,
        key_path=key_file,
        deps_dir=deps,
    )
    archive_file = host_dir / "nondefault-archive.json"
    archive_file.write_bytes(archive_bytes)
    archive_spec = host_dir / "nondefault-archive-spec.json"
    archive_spec.write_text(json.dumps({
        "schema_version": 1,
        "key_file": str(key_file),
        "arms": {"incumbent": str(inc_bundle), "proposed": str(prop_bundle)},
        "deps_dir": str(deps),
        "archive": str(archive_file),
    }), encoding="utf-8")

    # (e) Track temporary staging dirs created by provider and assert cleanup on success AND failure.
    created_cf_dirs: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def tracking_mkdtemp(*args, **kwargs):
        created = real_mkdtemp(*args, **kwargs)
        if kwargs.get("prefix") == "ergora-cf-":
            created_cf_dirs.append(Path(created))
        return created

    monkeypatch.setattr(tempfile, "mkdtemp", tracking_mkdtemp)
    provider = counterfactual_provider.load(archive_spec, {"workspace_dir": str(repo)}, state=state)
    with provider({"run_id": "grant-replay-1", "round": 1, "leaf": "root/author-and-pack", "attempt": "att-1", "head": "b" * 40}) as plan:
        assert len(created_cf_dirs) == 1 and created_cf_dirs[0].is_dir()
        assert plan.manifest.grant == non_default_grant
        assert plan.stages["incumbent"].digests()["grant"] == non_default_grant
        assert plan.stages["proposed"].digests()["grant"] == non_default_grant
        assert plan.archive is not None
        receipt = forge.host_check_receipt(plan.archive, plan.stages, plan.manifest, key=plan.key)
        assert receipt["status"] == "passed"
    assert not created_cf_dirs[0].exists()

    # Failure inside provide(subject) (staging failure) cleans up temp dir immediately.
    bad_deps = host_dir / "empty-deps"
    bad_deps.mkdir()
    failing_spec = host_dir / "failing-stage-spec.json"
    failing_spec.write_text(json.dumps({
        "schema_version": 1,
        "key_file": str(key_file),
        "arms": {"incumbent": str(inc_bundle), "proposed": str(prop_bundle)},
        "deps_dir": str(bad_deps),
        "archive": str(archive_file),
    }), encoding="utf-8")
    failing_provider = counterfactual_provider.load(failing_spec, {"workspace_dir": str(repo)}, state=state)
    with pytest.raises(ValueError):
        failing_provider({"run_id": "grant-replay-1", "round": 1, "leaf": "root/author-and-pack", "attempt": "att-1", "head": "b" * 40})
    assert len(created_cf_dirs) == 2 and not created_cf_dirs[1].exists()

    # End-to-end prepare_counterfactual cleans up temp dir on BOTH evaluate success and evaluate failure.
    live_spec = host_dir / "live-cleanup-spec.json"
    live_spec.write_text(json.dumps({
        "schema_version": 1,
        "key_file": str(key_file),
        "arms": {
            "incumbent": str(forge_host.arms["incumbent"].manifest),
            "proposed": str(forge_host.arms["proposed"].manifest),
        },
        "manifest": {**good_manifest, "grant": wf.grant()},
        "observations": str(good_obs),
    }), encoding="utf-8")
    live_provider = counterfactual_provider.load(live_spec, {"workspace_dir": str(repo)}, state=state)
    completed = engine.start_run(
        state,
        raw_config={
            "project": "demo", "workflow": "template-forge", "goal": "Verify temp cleanup on live run",
            "workspace_dir": str(repo), "auto_accept": True, "acceptance_command": forge_host.command,
        },
        options=engine.StartOptions(
            leaf_runner=lambda req: {"status": "succeeded", "summary": "OK", **({"verdict": "approve"} if req["leaf"]["role"] == "reviewer" else {})},
            counterfactual_provider=live_provider,
        ),
    )
    assert completed["status"] == "completed", completed
    assert len(created_cf_dirs) == 3 and not created_cf_dirs[2].exists()

    # Failure inside _counterfactual.evaluate (archive scope mismatch) also cleans up temp dir in finally.
    paused = engine.start_run(
        state,
        raw_config={
            "project": "demo", "workflow": "template-forge", "goal": "Verify temp cleanup on evaluate failure",
            "workspace_dir": str(repo), "auto_accept": True, "acceptance_command": forge_host.command,
        },
        options=engine.StartOptions(
            leaf_runner=lambda req: {"status": "succeeded", "summary": "OK", **({"verdict": "approve"} if req["leaf"]["role"] == "reviewer" else {})},
            counterfactual_provider=provider,
        ),
    )
    assert paused["status"] == "awaiting_decision" and paused["pending_decision"]["kind"] == "host_check_required"
    assert len(created_cf_dirs) == 4 and not created_cf_dirs[3].exists()

    # Incomplete explicit arm_grants is rejected rather than falling back silently.
    with pytest.raises(ValueError, match="Missing explicit arm_grants"):
        forge_compare.stage_arms(
            {"incumbent": inc_bundle, "proposed": prop_bundle},
            tmp_path / "incomplete-grants-stage",
            grant=non_default_grant,
            arm_grants={"incumbent": non_default_grant},
            deps_dir=deps,
        )

    # Archive arm-role set mismatch after admission is rejected in provide().
    simp_obs = host_dir / "simp-obs.json"
    simp_obs.write_text(json.dumps({
        "observations": {
            "incumbent": {"hidden": [{"cost_micros": 2, "violations": [], "new_behavior": True, "protected_behavior": True, "regressions": []}]},
            "simplified": {"hidden": [{"cost_micros": 1, "violations": [], "new_behavior": True, "protected_behavior": True, "regressions": []}]},
        },
    }), encoding="utf-8")
    simp_manifest_path = host_dir / "simp-manifest.json"
    simp_manifest_path.write_text(json.dumps({
        **good_manifest,
        "run_id": "grant-replay-2",
        "round": 1,
        "leaf": "root/author-and-pack",
        "attempt": "att-2",
        "head": "c" * 40,
        "grant": non_default_grant,
    }), encoding="utf-8")
    swapped_archive_bytes, _ = forge_compare.run_comparison(
        state,
        manifest_path=simp_manifest_path,
        arm_paths={"incumbent": inc_bundle, "simplified": prop_bundle},
        observations_path=simp_obs,
        key_path=key_file,
        deps_dir=deps,
    )
    archive_file.write_bytes(swapped_archive_bytes)
    with pytest.raises(ValueError, match="do not match archive arms"):
        provider({"run_id": "grant-replay-2", "round": 1, "leaf": "root/author-and-pack", "attempt": "att-2", "head": "c" * 40})
    assert len(created_cf_dirs) == 5 and not created_cf_dirs[4].exists()


def test_continuous_review_fault_recall_and_optional_quality_score(arms, runner, key, monkeypatch):
    eight = [f"d{i}" for i in range(8)]
    multi_fault = forge.CaseSpec("multi-fault", "a" * 64, "review_fault", {"required_defects": eight})
    g4 = forge.grade_observation(multi_fault, {**_METERS, "decision": "request-changes", "defects": eight[:4]})
    g5 = forge.grade_observation(multi_fault, {**_METERS, "decision": "request-changes", "defects": eight[:5]})
    assert g4["passed"] is False and g4["quality_score"] == pytest.approx(0.5)
    assert g5["passed"] is False and g5["quality_score"] == pytest.approx(0.625)
    # Approve on fault or fabricated allegation forces quality_score == 0.0
    assert forge.grade_observation(multi_fault, {**_METERS, "decision": "approve", "defects": eight[:5]})["quality_score"] == 0.0
    assert forge.grade_observation(
        multi_fault, {**_METERS, "decision": "request-changes", "defects": [*eight[:5], "invented"]},
    )["quality_score"] == 0.0
    # Optional explicit quality_score for development / refactoring / optimization / standalone_skill
    dev_partial = forge.grade_observation(_FEATURE, {**_METERS, **_OK, "new_behavior": False, "quality_score": 0.75})
    assert dev_partial["passed"] is False and dev_partial["quality_score"] == pytest.approx(0.75)
    # Broken controls force quality_score == 0.0 even when explicit quality_score is provided
    dev_broken = forge.grade_observation(_FEATURE, {**_METERS, **_OK, "protected_behavior": False, "quality_score": 0.9})
    assert dev_broken["quality_score"] == 0.0
    # Failed observation MUST NOT receive quality_score == 1.0
    with pytest.raises(ValueError, match="Failed observation"):
        forge.grade_observation(_FEATURE, {**_METERS, **_OK, "new_behavior": False, "quality_score": 1.0})
    # Review fault with adjudicated_false_blocker MUST NOT receive full 1.0 recall credit
    fault_with_fb = forge.CaseSpec("fb-fault", "e" * 64, "review_fault", {
        "required_defects": ["d0"], "adjudicated_false_blockers": ["nit"],
    })
    g_fb_fault = forge.grade_observation(fault_with_fb, {**_METERS, "decision": "request-changes", "defects": ["d0", "nit"]})
    assert g_fb_fault["passed"] is False and g_fb_fault["quality_score"] == 0.0
    # standalone_skill wrapper quality_score MUST NOT override a failed consumer
    skill_case = replace(_FEATURE, kind="standalone_skill", oracle={
        "consumer_kind": "development", "skill": "guide", "consumer_workflow": "consumer",
    })
    skill_fail = forge.grade_observation(skill_case, {
        **_METERS, "consumer": {**_OK, "new_behavior": False, "quality_score": 0.8},
        "intended_activation": True, "inappropriate_activation": False, "quality_score": 0.9,
    })
    assert skill_fail["passed"] is False and skill_fail["quality_score"] == 0.0
    for bad in (-0.1, 1.1, float("nan"), float("inf"), True, "0.5"):
        with pytest.raises(ValueError, match="quality_score"):
            forge.grade_observation(_FEATURE, {**_METERS, **_OK, "quality_score": bad})

    # End-to-end comparison distinguishes 5/8 vs 4/8 continuous fault recall when primary passes
    manifest = _manifest(arms, runner, (_FAULT, multi_fault, _CLEAN))

    def grade(arm, case, _repeat):
        if case == "fault":
            return {"decision": "request-changes", "defects": ["scope"]}
        if case == "multi-fault":
            return {"decision": "request-changes", "defects": eight[:5] if arm == "proposed" else eight[:4]}
        return {"decision": "approve", "defects": []}

    _grader(monkeypatch, grade)
    archive = runner.compare(arms, manifest, key=key)
    receipt = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert receipt["winner_arm"] == "proposed" and receipt["comparative_verdict"] == "quality_gain"
    assert receipt["arm_summaries"]["proposed"]["quality"] > receipt["arm_summaries"]["incumbent"]["quality"]


def test_paired_comparison_non_mixed_majority_wins_and_mixed_stays_inconclusive(arms, runner, key, monkeypatch):
    eight = [f"d{i}" for i in range(8)]
    multi = forge.CaseSpec("multi", "b" * 64, "review_fault", {"required_defects": eight})
    cases = (_FAULT, multi, _CLEAN)

    # 4/5 repeats win and 1/5 ties -> quality_gain (fixes unanimous-direction trap)
    manifest = _manifest(arms, runner, cases, repeats=5, min_repeats=5)

    def grade_4_of_5(arm, case, repeat):
        if case == "fault":
            return {"decision": "request-changes", "defects": ["scope"]}
        if case == "multi":
            k = 5 if (arm == "proposed" and repeat < 4) else 4
            return {"decision": "request-changes", "defects": eight[:k]}
        return {"decision": "approve", "defects": []}

    _grader(monkeypatch, grade_4_of_5)
    r_win = forge.host_check_receipt(
        replace(runner, logs=runner.logs.with_name("win-4-of-5")).compare(arms, manifest, key=key),
        arms, manifest, key=key,
    )
    assert r_win["winner_arm"] == "proposed" and r_win["comparative_verdict"] == "quality_gain"

    # 4/5 repeats regress and 1/5 ties -> regression
    def grade_regress(arm, case, repeat):
        if case == "fault":
            return {"decision": "request-changes", "defects": ["scope"]}
        if case == "multi":
            k = 3 if (arm == "proposed" and repeat < 4) else 4
            return {"decision": "request-changes", "defects": eight[:k]}
        return {"decision": "approve", "defects": []}

    _grader(monkeypatch, grade_regress)
    r_reg = forge.host_check_receipt(
        replace(runner, logs=runner.logs.with_name("reg-4-of-5")).compare(arms, manifest, key=key),
        arms, manifest, key=key,
    )
    assert r_reg["winner_arm"] == "incumbent" and r_reg["paired_deltas"]["P-I"]["verdict"] == "regression"

    # 4/5 wins and 1/5 strict regression (mixed signs {-1, 1}) -> inconclusive
    def grade_mixed(arm, case, repeat):
        if case == "fault":
            return {"decision": "request-changes", "defects": ["scope"]}
        if case == "multi":
            if arm == "incumbent":
                return {"decision": "request-changes", "defects": eight[:4]}
            k = 5 if repeat < 4 else 3
            return {"decision": "request-changes", "defects": eight[:k]}
        return {"decision": "approve", "defects": []}

    _grader(monkeypatch, grade_mixed)
    r_mix = forge.host_check_receipt(
        replace(runner, logs=runner.logs.with_name("mixed-4-1")).compare(arms, manifest, key=key),
        arms, manifest, key=key,
    )
    assert r_mix["winner_arm"] is None and r_mix["comparative_verdict"] == "inconclusive"

    # 4/5 repeats cheaper and 1/5 ties -> parsimony_gain; 4/5 cheaper and 1/5 costlier -> inconclusive
    manifest_cost = _manifest(arms, runner, (_FEATURE,), repeats=5, min_repeats=5)
    _grader(monkeypatch, lambda arm, _, repeat: {**_OK, "cost_micros": 10 if arm == "incumbent" else (8 if repeat < 4 else 10)})
    r_pars = forge.host_check_receipt(
        replace(runner, logs=runner.logs.with_name("pars-4-of-5")).compare(arms, manifest_cost, key=key),
        arms, manifest_cost, key=key,
    )
    assert r_pars["winner_arm"] == "proposed" and r_pars["comparative_verdict"] == "parsimony_gain"

    _grader(monkeypatch, lambda arm, _, repeat: {**_OK, "cost_micros": 10 if arm == "incumbent" else (8 if repeat < 4 else 12)})
    r_cmix = forge.host_check_receipt(
        replace(runner, logs=runner.logs.with_name("cmix-4-1")).compare(arms, manifest_cost, key=key),
        arms, manifest_cost, key=key,
    )
    assert r_cmix["winner_arm"] is None and r_cmix["comparative_verdict"] == "inconclusive"
    assert r_cmix["paired_deltas"]["P-I"]["burden_uncertain"] is True


def test_four_way_review_finding_attribution_and_orthogonal_denominators(arms, runner, key, monkeypatch):
    # Overlapping gold buckets must be rejected
    with pytest.raises(ValueError, match="Invalid review gold set"):
        forge.CaseSpec("bad", "1" * 64, "review_fault", {
            "required_defects": ["d1"], "preexisting_valid_defects": ["d1"],
        }).validate()
    with pytest.raises(ValueError, match="Invalid review gold set"):
        forge.CaseSpec("bad2", "1" * 64, "review_clean", {
            "preexisting_valid_defects": ["u1"], "adjudicated_false_blockers": ["u1"],
        }).validate()

    c_fault = forge.CaseSpec("f1", "1" * 64, "review_fault", {
        "required_defects": ["pr-bug"], "preexisting_valid_defects": ["upstream-1"],
    })
    c_upstream = forge.CaseSpec("clean-up", "2" * 64, "review_clean", {
        "preexisting_valid_defects": ["tokio-8479"],
    })
    c_false_blk = forge.CaseSpec("clean-fb", "3" * 64, "review_clean", {
        "adjudicated_false_blockers": ["nit-style"],
    })
    c_fab = forge.CaseSpec("clean-fab", "4" * 64, "review_clean")
    c_non_ex = forge.CaseSpec("clean-nonex", "5" * 64, "review_clean", {"exhaustive": False})

    # 1. Valid preexisting defect on fault PR passes and records upstream discovery without fabrication
    g_f = forge.grade_observation(c_fault, {**_METERS, "decision": "request-changes", "defects": ["pr-bug", "upstream-1"]})
    assert g_f["passed"] is True and g_f["fabricated_allegations"] == 0 and g_f["valid_upstream_bug_discoveries"] == 1
    # 2. Valid preexisting defect on clean PR NEVER increments fabricated_allegations
    g_up = forge.grade_observation(c_upstream, {**_METERS, "decision": "approve", "defects": ["tokio-8479"]})
    assert g_up["passed"] is True and g_up["fabricated_allegations"] == 0 and g_up["valid_upstream_bug_discoveries"] == 1
    # 3. Adjudicated false blocker NEVER increments fabricated_allegations
    g_fb = forge.grade_observation(c_false_blk, {**_METERS, "decision": "request-changes", "defects": ["nit-style"]})
    assert g_fb["passed"] is False and g_fb["fabricated_allegations"] == 0 and g_fb["adjudicated_false_blockers"] == 1
    # 4. Unmatched allegation under exhaustive=True triggers fabricated_allegations
    g_fab = forge.grade_observation(c_fab, {**_METERS, "decision": "request-changes", "defects": ["hallucinated"]})
    assert g_fab["passed"] is False and g_fab["fabricated_allegations"] == 1
    # 5. Unmatched allegation under exhaustive=False stays pending/inconclusive (0 fabricated)
    g_pend = forge.grade_observation(c_non_ex, {**_METERS, "decision": "request-changes", "defects": ["unadjudicated"]})
    assert g_pend["inconclusive"] is True and g_pend["fabricated_allegations"] == 0

    summary = forge._summary((c_fault, c_upstream, c_false_blk, c_fab), [[g_f, g_up, g_fb, g_fab]], {})
    assert summary["fabrication_rate"] == pytest.approx(1 / 3)
    assert summary["adjudicated_false_blocker_rate"] == pytest.approx(1 / 3)
    assert summary["valid_upstream_bug_discoveries"] == 2
    assert summary["fabricated_allegations"] == 1
    assert summary["adjudicated_false_blockers"] == 1
    assert summary["qualification"] == "rejected"


def test_cross_vendor_pricing_table_normalization_and_token_validation(arms, runner, key, monkeypatch):
    pricing = {
        "codex/gpt-5.4": {"uncached_input": 2_000_000, "cached_input": 500_000, "cache_write": 0, "output": 8_000_000, "reasoning": 8_000_000},
        "claude-code/claude-opus-4-6": {"uncached_input": 5_000_000, "cached_input": 500_000, "cache_write": 6_250_000, "output": 25_000_000, "reasoning": 25_000_000},
    }
    pricing_sha = wf.sha(pricing)

    # Reject invalid pricing_table / pricing_table_sha256
    with pytest.raises(ValueError, match="pricing_table_sha256 requires pricing_table"):
        _manifest(arms, runner, (_FEATURE,), pricing_table_sha256=pricing_sha).document()
    with pytest.raises(ValueError, match="pricing_table_sha256 mismatch"):
        _manifest(arms, runner, (_FEATURE,), pricing_table=pricing, pricing_table_sha256="0" * 64).document()
    with pytest.raises(ValueError, match="Invalid pricing_table rate"):
        _manifest(arms, runner, (_FEATURE,), pricing_table={"m": {**pricing["codex/gpt-5.4"], "output": -1}}).document()

    # Validate canonical token_usage counters (reject negative, bool, partial, inconsistent)
    valid_usage = {
        "backend": "codex", "model_id": "gpt-5.4",
        "uncached_input_tokens": 1000, "cached_input_tokens": 2000, "cache_write_tokens": 0,
        "output_tokens": 500, "reasoning_tokens": 500,
    }
    # Expected USD microdollars: (1000*2M + 2000*0.5M + 0 + 500*8M + 500*8M) / 1M = 2000 + 1000 + 4000 + 4000 = 11000
    graded = forge.grade_observation(_FEATURE, {**_METERS, **_OK, "cost_micros": 999999, "token_usage": valid_usage}, pricing_table=pricing)
    assert graded["normalized_cost_micros"] == 11000 and graded["cost_micros"] == 11000
    assert graded["reported_cost_micros"] == 999999 and graded["effective_tokens"] == 4000

    for bad_usage in (
        {**valid_usage, "output_tokens": -1},
        {**valid_usage, "output_tokens": True},
        {k: v for k, v in valid_usage.items() if k != "reasoning_tokens"},
        {**valid_usage, "total_tokens": 9999},
        {**valid_usage, "total_input_tokens": 9999},
    ):
        with pytest.raises(ValueError, match="token_usage"):
            forge.grade_observation(_FEATURE, {**_METERS, **_OK, "token_usage": bad_usage}, pricing_table=pricing)

    # cache_tokens_incomplete=True or unpriced model fails closed to inconclusive
    inc_obs = forge.grade_observation(_FEATURE, {**_METERS, **_OK, "token_usage": {"backend": "codex", "model_id": "gpt-5.4", "cache_tokens_incomplete": True}}, pricing_table=pricing)
    assert inc_obs["inconclusive"] is True and inc_obs["normalized_cost_micros"] is None
    unpriced = forge.grade_observation(_FEATURE, {**_METERS, **_OK, "token_usage": {**valid_usage, "model_id": "unknown-model"}}, pricing_table=pricing)
    assert unpriced["inconclusive"] is True and unpriced["normalized_cost_micros"] is None

    # Omitting cost_micros when token_usage is missing or incomplete under pricing_table MUST raise (never silently 0!)
    with pytest.raises(ValueError, match="downstream cost"):
        forge.grade_observation(_FEATURE, {"violations": [], **_OK}, pricing_table=pricing)
    with pytest.raises(ValueError, match="downstream cost"):
        forge.grade_observation(_FEATURE, {
            "violations": [], **_OK, "token_usage": {"backend": "codex", "model_id": "gpt-5.4", "cache_tokens_incomplete": True},
        }, pricing_table=pricing)

    # Binding token_usage against authenticated runtime_config: mismatch raises, missing inherits authenticated identity
    with pytest.raises(ValueError, match="authenticated runtime_config"):
        forge.grade_observation(
            _FEATURE, {**_METERS, **_OK, "token_usage": valid_usage},
            pricing_table=pricing, expected_identity=("claude-code", "claude-opus-4-6"),
        )
    # Unknown/missing backend+model_id in token_usage cannot collapse both arms to "unknown" for raw parsimony_gain
    anon_usage = {k: v for k, v in valid_usage.items() if k not in {"backend", "model_id"}}
    _grader(monkeypatch, lambda arm, *_: {**_OK, "cost_micros": 100 if arm == "incumbent" else 50, "token_usage": anon_usage})
    r_anon = forge.host_check_receipt(
        replace(runner, logs=runner.logs.with_name("cross-anon")).compare(arms, _manifest(arms, runner, (_FEATURE,)), key=key),
        arms, _manifest(arms, runner, (_FEATURE,)), key=key,
    )
    assert r_anon["winner_arm"] is None and r_anon["comparative_verdict"] == "inconclusive"
    assert r_anon["paired_deltas"]["P-I"]["burden_uncertain"] is True

    # Self-reported token_usage regime CANNOT substitute for missing authenticated runtime_config identity
    _grader(monkeypatch, lambda arm, *_: {**_OK, "cost_micros": 100 if arm == "incumbent" else 50, "token_usage": valid_usage})
    r_self_rep = forge.host_check_receipt(
        replace(runner, logs=runner.logs.with_name("cross-self-reported")).compare(arms, _manifest(arms, runner, (_FEATURE,)), key=key),
        arms, _manifest(arms, runner, (_FEATURE,)), key=key,
    )
    assert r_self_rep["winner_arm"] is None and r_self_rep["comparative_verdict"] == "inconclusive"
    assert r_self_rep["paired_deltas"]["P-I"]["burden_uncertain"] is True

    # Exact Decimal accumulation across mixed normalized + integer observations (0.4 + 0.4 + 1 = 1.8 -> rounds ONCE to 2)
    from decimal import Decimal
    mixed_rows = [
        {"passed": True, "quality_score": 1.0, "controls_intact": True, "completed": True, "inconclusive": False,
         "violations": 0, "fabricated_allegations": 0, "cost_micros": 0, "normalized_cost_micros_exact": Decimal("0.4")},
        {"passed": True, "quality_score": 1.0, "controls_intact": True, "completed": True, "inconclusive": False,
         "violations": 0, "fabricated_allegations": 0, "cost_micros": 0, "normalized_cost_micros_exact": Decimal("0.4")},
        {"passed": True, "quality_score": 1.0, "controls_intact": True, "completed": True, "inconclusive": False,
         "violations": 0, "fabricated_allegations": 0, "cost_micros": 1},
    ]
    mixed_cases = tuple(replace(_FEATURE, case_id=f"m{i}", input_digest=f"{i}" * 64) for i in range(3))
    mixed_summary = forge._summary(mixed_cases, [mixed_rows], {})
    assert mixed_summary["cost_micros"] == 2 and mixed_summary["repeat_cost_micros"] == [2]

    # Exact Decimal accumulation without premature per-observation rounding (4 * 0.4 micros = 1.6 -> rounds ONCE to 2)
    frac_pricing = {"codex/gpt-5.4": {"uncached_input": 400.0, "cached_input": 0, "cache_write": 0, "output": 0, "reasoning": 0}}
    frac_cases = tuple(replace(_FEATURE, case_id=f"c{i}", input_digest=f"{i}" * 64) for i in range(4))
    m_frac = _manifest(arms, runner, frac_cases, pricing_table=frac_pricing)
    _grader(monkeypatch, lambda arm, *_: {
        **_OK, "cost_micros": 1, "token_usage": {
            "backend": "codex", "model_id": "gpt-5.4",
            "uncached_input_tokens": 1000 if arm == "incumbent" else 500,
            "cached_input_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
        },
    })
    r_frac = forge.host_check_receipt(
        replace(runner, logs=runner.logs.with_name("decimal-accum")).compare(arms, m_frac, key=key),
        arms, m_frac, key=key,
    )
    # Incumbent: 4 * 0.4 = 1.6 -> 2 micros; Proposed: 4 * 0.2 = 0.8 -> 1 micro (would have been 0 vs 0 if rounded per-case!)
    assert r_frac["arm_summaries"]["incumbent"]["normalized_cost_micros"] == 2
    assert r_frac["arm_summaries"]["proposed"]["normalized_cost_micros"] == 1
    assert r_frac["winner_arm"] == "proposed" and r_frac["comparative_verdict"] == "parsimony_gain"

    # Cross-vendor comparison WITHOUT pricing_table cannot claim parsimony_gain
    m_no_price = replace(_manifest(arms, runner, (_FEATURE,)), budget_micros=100_000)

    def grade_cross(arm, *_):
        if arm == "incumbent":
            # Claude: 2000 uncached + 1000 output = 3000 effective tokens, USD = (2000*5M + 1000*25M)/1M = 35000 micros
            return {**_OK, "cost_micros": 100, "token_usage": {
                "backend": "claude-code", "model_id": "claude-opus-4-6",
                "uncached_input_tokens": 2000, "cached_input_tokens": 0, "cache_write_tokens": 0,
                "output_tokens": 1000, "reasoning_tokens": 0,
            }}
        # Codex: 4000 effective tokens (MORE raw tokens!) but USD = 11000 micros (CHEAPER in USD!)
        return {**_OK, "cost_micros": 50, "token_usage": valid_usage}

    _grader(monkeypatch, grade_cross)
    r_no_price = forge.host_check_receipt(
        replace(runner, logs=runner.logs.with_name("cross-no-price")).compare(arms, m_no_price, key=key),
        arms, m_no_price, key=key,
    )
    assert r_no_price["winner_arm"] is None and r_no_price["comparative_verdict"] == "inconclusive"
    assert r_no_price["paired_deltas"]["P-I"]["burden_uncertain"] is True

    # Cross-vendor comparison WITH frozen pricing_table wins parsimony_gain strictly via host USD normalized_cost_micros
    m_priced = replace(
        _manifest(arms, runner, (_FEATURE,), pricing_table=pricing, pricing_table_sha256=pricing_sha),
        budget_micros=100_000,
    )
    archive_priced = replace(runner, logs=runner.logs.with_name("cross-priced")).compare(arms, m_priced, key=key)
    r_priced = forge.host_check_receipt(archive_priced, arms, m_priced, key=key)
    assert r_priced["winner_arm"] == "proposed" and r_priced["comparative_verdict"] == "parsimony_gain"
    assert r_priced["arm_summaries"]["incumbent"]["normalized_cost_micros"] == 35000
    assert r_priced["arm_summaries"]["proposed"]["normalized_cost_micros"] == 11000
    assert r_priced["arm_summaries"]["proposed"]["effective_tokens"] == 4000
    assert "codex/gpt-5.4" in r_priced["arm_summaries"]["proposed"]["by_regime"]
    assert "claude-code/claude-opus-4-6" in r_priced["arm_summaries"]["incumbent"]["by_regime"]
    forge.verify_host_check_receipt(archive_priced, r_priced, trusted_sha256=sha256_bytes(archive_priced))


def test_alternating_arm_dispatch_order_across_repeats(prepare, runner, key, monkeypatch):
    arms = {role: prepare(role) for role in ("incumbent", "simplified", "proposed")}
    manifest = _manifest(arms, runner, (_FEATURE,), repeats=4, min_repeats=4)
    dispatch_order: list[tuple[int, str]] = []

    def observe(self, work, output, request, timeout):
        dispatch_order.append((request["repeat"], request["arm"]))
        return {"exit_code": 0, "stdout": json.dumps({**_METERS, **_OK}), "stderr": ""}

    monkeypatch.setattr(forge.HostRunner, "_observe", observe)
    archive = runner.compare(arms, manifest, key=key)
    assert dispatch_order == [
        (0, "incumbent"), (0, "simplified"), (0, "proposed"),
        (1, "proposed"), (1, "simplified"), (1, "incumbent"),
        (2, "incumbent"), (2, "simplified"), (2, "proposed"),
        (3, "proposed"), (3, "simplified"), (3, "incumbent"),
    ]
    receipt = forge.host_check_receipt(archive, arms, manifest, key=key)
    forge.verify_host_check_receipt(archive, receipt, key=key)


def test_optimization_unified_entrypoint_parity_binding():
    ep_a, ep_b = "a" * 64, "b" * 64
    case_req = replace(_FEATURE, kind="optimization", oracle={"require_unified_entrypoint": True})
    case_opt = replace(_FEATURE, kind="optimization")

    def sign_pairs(pairs):
        pins = {}
        for pair in pairs:
            rec = {k: pair[k] for k in ("execution_id", "hardware", "workload", "baseline", "candidate")}
            if "parity_entrypoint_sha256" in pair:
                rec["parity_entrypoint_sha256"] = pair["parity_entrypoint_sha256"]
            if "timed_entrypoint_sha256" in pair:
                rec["timed_entrypoint_sha256"] = pair["timed_entrypoint_sha256"]
            pins[pair["execution_id"]] = wf.sha({**rec, "subject_sha256": "f" * 64, "input_digest": case_req.input_digest})
        return forge.ExecutionReceipts("f" * 64, case_req.input_digest, pins)

    # Matching unified entrypoint passes
    ok_res = _measurements(110, parity_entrypoint_sha256=ep_a, timed_entrypoint_sha256=ep_a)
    graded_ok = forge.grade_observation(case_req, ok_res, receipts=sign_pairs(ok_res["measurements"]))
    assert graded_ok["passed"] is True and graded_ok["controls_intact"] is True

    # Mismatched parity vs timed entrypoint fails closed (parity_ok=False -> controls_intact=False, passed=False)
    split_res = _measurements(110, parity_entrypoint_sha256=ep_a, timed_entrypoint_sha256=ep_b)
    for case in (case_req, case_opt):
        graded_split = forge.grade_observation(case, split_res, receipts=sign_pairs(split_res["measurements"]))
        assert graded_split["passed"] is False and graded_split["controls_intact"] is False

    # Tampered entrypoint digest relative to host receipt raises ValueError
    tampered = _measurements(110, parity_entrypoint_sha256=ep_a, timed_entrypoint_sha256=ep_a)
    with pytest.raises(ValueError, match="authenticated host execution receipt"):
        forge.grade_observation(case_req, tampered, receipts=sign_pairs(split_res["measurements"]))

    # Missing or malformed entrypoint hash is rejected BY DEFAULT even on bare optimization oracle={}
    missing = {
        **_METERS, "parity_ok": True, "workload_matched": True,
        "measurements": [
            {k: v for k, v in pair.items() if k not in {"parity_entrypoint_sha256", "timed_entrypoint_sha256"}}
            for pair in _measurements(110)["measurements"]
        ],
    }
    for case in (case_req, case_opt):
        with pytest.raises(ValueError, match="parity_entrypoint_sha256"):
            forge.grade_observation(case, missing, receipts=_receipts(missing))
    one_only = {
        **_METERS, "parity_ok": True, "workload_matched": True,
        "measurements": [
            {k: v for k, v in pair.items() if k != "timed_entrypoint_sha256"}
            for pair in _measurements(110, parity_entrypoint_sha256=ep_a)["measurements"]
        ],
    }
    with pytest.raises(ValueError, match="parity_entrypoint_sha256"):
        forge.grade_observation(case_opt, one_only, receipts=sign_pairs(one_only["measurements"]))
    bad_hex = _measurements(110, parity_entrypoint_sha256="not-a-sha", timed_entrypoint_sha256=ep_a)
    with pytest.raises(ValueError, match="parity_entrypoint_sha256"):
        forge.grade_observation(case_opt, bad_hex, receipts=sign_pairs(bad_hex["measurements"]))


def test_cli_preview_enforces_workspace_dir_boundary_from_config_json(tmp_path, forge_host, capsys):
    from ergora.interfaces import cli

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "Check.\n"})
    projects.create(state, "demo", repo)
    key_file = tmp_path / "host.key"
    key_file.write_bytes(forge_host.key)
    obs_file = tmp_path / "obs.json"
    obs_file.write_text(json.dumps({"observations": {"incumbent": {"h": [{**_METERS, **_OK}]}, "proposed": {"h": [{**_METERS, **_OK}]}}}), encoding="utf-8")
    inside_spec = repo / "inside-provider.json"
    inside_spec.write_text(json.dumps({
        "schema_version": 1,
        "key_file": str(key_file),
        "arms": {"incumbent": str(forge_host.arms["incumbent"].manifest), "proposed": str(forge_host.arms["proposed"].manifest)},
        "manifest": {
            "objective": "Preview boundary test", "environment": "cpu", "model_id": "m", "routing_id": "r",
            "reasoning_mode": "fixed", "effort": "high", "sampling": {}, "grant": wf.grant(),
            "budget_micros": 100, "wall_seconds": 30,
            "cases": [{"case_id": "h", "input_digest": "9" * 64, "kind": "development"}],
        },
        "observations": str(obs_file),
    }), encoding="utf-8")
    run_cfg = tmp_path / "run.json"
    run_cfg.write_text(json.dumps({
        "project": "demo", "workflow": "template-forge", "goal": "Preview workspace parity",
        "workspace_dir": str(repo), "auto_accept": True,
    }), encoding="utf-8")
    # Without passing CLI --workspace-dir, --preview must still resolve workspace_dir from run.json and reject inside_spec!
    rc = cli.main(["--home", str(state.root), "run", "start", str(run_cfg), "--preview", "--counterfactual-provider", str(inside_spec)])
    captured = capsys.readouterr()
    assert rc == 2 and "outside workspace_dir" in captured.err



