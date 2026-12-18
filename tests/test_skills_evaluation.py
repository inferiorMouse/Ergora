import itertools
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fixtures import autopilot_support as persistence
from fixtures.git_support import init_git_repo

import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.definitions.skills as skill_assets
import ergora.improvement.evaluation as evaluation
import ergora.improvement.memory as memory
import ergora.improvement.skill_adoption as skills
from ergora.agents import run_inspection
from ergora.agents.attempts import run_admission
from ergora.storage.state import State


@pytest.mark.parametrize("frontmatter,reason", [
    ("name: &name demo\ndescription: *name", "YAML aliases"),
    ("name: demo\nname: other\ndescription: Demo", "Duplicate YAML key"),
    ("name: demo\ndescription: Demo\nmetadata: {key: a, key: b}", "Duplicate YAML key"),
    ("name: demo\ndescription: Demo\nmetadata: {1: value}", "keys must be strings"),
    (r'name: "demo\0"', "NUL"),
    ('name: demo\n' + r'description: "Demo\0"', "NUL"),
    ('name: demo\ndescription: Demo\n' + r'metadata: {key: ["bad\0value"]}', "NUL"),
    ('name: demo\ndescription: Demo\n' + r'metadata: {"bad\0key": value}', "NUL"),
])
def test_skill_frontmatter_rejects_unsafe_yaml(frontmatter, reason):
    with pytest.raises(ValueError, match=reason):
        skill_assets.parse_metadata(f"---\n{frontmatter}\n---\nBody\n")


@pytest.fixture
def skill_project(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "data")
    projects.create(state, "demo", repo)
    projects.create(state, "other", repo)
    source = tmp_path / "source" / "test-skill"
    source.mkdir(parents=True)
    source.joinpath("SKILL.md").write_text("---\nname: test-skill\ndescription: A reproducible test skill\n---\nBASELINE\n")
    evaluator = repo / "evaluate.py"
    evaluator.write_text('''import json,sys,pathlib
request=json.load(sys.stdin)
text=(pathlib.Path(request["skill_dir"])/"SKILL.md").read_text()
score=.9 if "IMPROVED" in text else .5
if "REGRESS" in text and request["case"]["split"]=="holdout": score=.1
print(json.dumps({"score":score,"passed":"INCORRECT" not in text,"cost":0,"feedback":"Measured fixture result"}))
''')
    suite = evaluation.register(state, "demo", {"schema_version": 1, "evaluator_argv": [sys.executable, str(evaluator)],
        "evaluator_files": [str(evaluator)],
        "timeout_seconds": 5, "minimum_gain": .1, "max_reported_cost": 1,
        "cases": [{"id": split, "split": split, "input": {"split": split, "data": "SECRET_HELDOUT_VALUE" if split == "holdout" else "public"}}
                  for split in ("train", "validation", "holdout")]})
    baseline = skill_assets.import_bundle(state, "demo", source)
    return state, repo, source, baseline, suite


def test_candidate_evaluation_adoption_and_rollback(skill_project, tmp_path):
    state, repo, source, baseline, suite = skill_project
    text = (source / "SKILL.md").read_text().replace("BASELINE", "IMPROVED")
    (source / "SKILL.md").write_text(text)
    candidate = skill_assets.import_bundle(state, "demo", source, "Improve held-out fixture score")
    assert candidate["parent"] == baseline["digest"]
    assert "BASELINE" in (Path(baseline["path"]) / "SKILL.md").read_text()
    base_run = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    candidate_run = evaluation.evaluate(state, "demo", candidate["digest"], suite["digest"])
    comparison = evaluation.compare(state, "demo", base_run["id"], candidate_run["id"])
    assert comparison["eligible"] and comparison["averages"]["candidate"]["holdout"] == .9
    skills.adopt(state, "demo", base_run["id"], candidate_run["id"], skill_assets.HeadDecision(1, "Reviewed fixture evidence"))
    active = skill_assets.versions(State(state.root), "demo")["active"][0]
    assert active["digest"] == candidate["digest"] and active["revision"] == 2
    projects.bind(state, "demo", "implementer", {"tool": "command", "argv": [sys.executable, "-c", "import sys;print(sys.stdin.read())"]}, 1)
    note = memory.save(state, "demo", "Run the project verification command", {"uri": "manual:project", "revision": "v1"})
    invocation = agent_runs.run_agent(state, "demo", "implementer", "Use selected context", skill_names=["test-skill"], recall="verification")
    assert invocation["context"]["skills"][0]["digest"] == candidate["digest"]
    assert invocation["context"]["memories"][0]["id"] == note["id"]
    assert "IMPROVED" in Path(invocation["output"], "stdin.txt").read_text()
    with pytest.raises(ValueError, match="Active skill changed"):
        skills.adopt(state, "demo", base_run["id"], candidate_run["id"], skill_assets.HeadDecision(1, "stale"))
    skill_assets.rollback(state, "demo", "test-skill", baseline["digest"], skill_assets.HeadDecision(2, "Restore previous active skill"))
    assert skill_assets.versions(state, "demo")["active"][0]["digest"] == baseline["digest"]
    after_rollback = agent_runs.run_agent(state, "demo", "implementer", "Check restored context", skill_names=["test-skill"])
    assert "BASELINE" in Path(after_rollback["output"], "stdin.txt").read_text()
    target = tmp_path / "export" / "test-skill"
    skill_assets.export(state, "demo", candidate["digest"], target)
    assert skill_assets.digest_tree(target)[0] == candidate["digest"]
    with pytest.raises(ValueError, match="Unknown skill"):
        skill_assets.get(state, "other", candidate["digest"])


def test_holdout_regression_partial_evidence_and_mutation_are_rejected(skill_project):
    state, repo, source, baseline, suite = skill_project
    (source / "SKILL.md").write_text((source / "SKILL.md").read_text().replace("BASELINE", "IMPROVED REGRESS"))
    candidate = skill_assets.import_bundle(state, "demo", source)
    base = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    bad = evaluation.evaluate(state, "demo", candidate["digest"], suite["digest"])
    assert "holdout" in " ".join(evaluation.compare(state, "demo", base["id"], bad["id"])["reasons"])
    with pytest.raises(ValueError, match="not eligible"):
        skills.adopt(state, "demo", base["id"], bad["id"], skill_assets.HeadDecision(1, "must not pass"))
    partial = evaluation.evaluate(state, "demo", candidate["digest"], suite["digest"], ["validation"])
    assert not evaluation.compare(state, "demo", base["id"], partial["id"])["eligible"]
    (repo / "evaluate.py").write_text("print('changed scorer')")
    with pytest.raises(ValueError, match="Trusted evaluator changed"):
        evaluation.compare(state, "demo", base["id"], bad["id"])
    (Path(candidate["path"]) / "SKILL.md").write_text("tampered")
    with pytest.raises(ValueError, match="content changed"):
        skill_assets.get(state, "demo", candidate["digest"])


@pytest.mark.parametrize("overlap", ["input", "numeric-input", "lineage"])
def test_register_rejects_evaluation_split_overlap(skill_project, overlap):
    state, _, _, _, suite = skill_project
    manifest = {key: value for key, value in suite["manifest"].items() if key not in ("file_sha256", "path_bindings")}
    train, _, holdout = manifest["cases"]
    if overlap == "input":
        holdout["input"] = dict(reversed(list(train["input"].items())))
    elif overlap == "numeric-input":
        train["input"] = {"task": [{"positive": 1, "large": 10**30}, 0.0]}
        holdout["input"] = {"task": [{"positive": 1.0, "large": 1e30}, -0.0]}
    else:
        train["lineage"] = holdout["lineage"] = "same-original-run"
    before = evaluation.listing(state, "demo")
    kind = "lineage" if overlap == "lineage" else "input"
    with pytest.raises(ValueError, match=f"split overlap.*{kind}.*train.*holdout"):
        evaluation.register(state, "demo", manifest)
    assert evaluation.listing(state, "demo") == before
    if overlap == "lineage":
        holdout["lineage"] = "different-original-run"
        saved = evaluation.register(state, "demo", manifest)
        assert saved["manifest"]["cases"] == manifest["cases"]
    if overlap == "numeric-input":
        holdout["input"]["task"][0]["positive"] = True
        saved = evaluation.register(state, "demo", manifest)
        assert saved["manifest"]["cases"] == manifest["cases"]
        holdout["input"]["task"][0] = {"positive": 1.0, "large": 10**30 + 1}
        saved = evaluation.register(state, "demo", manifest)
        assert saved["manifest"]["cases"] == manifest["cases"]


def test_historical_split_overlap_remains_readable_but_cannot_support_adoption(skill_project):
    state, _, source, baseline, suite = skill_project
    manifest = suite["manifest"]
    manifest["cases"][-1]["input"] = dict(manifest["cases"][0]["input"])
    digest = evaluation.manifest_sha256(manifest)
    retained = {**suite, "digest": digest}
    with state.connect() as db:
        db.execute("INSERT INTO evaluation_suites VALUES (?, ?, ?)", ("demo", digest, json.dumps(retained)))
    assert evaluation.suite(state, "demo", digest) == retained
    skill = source / "SKILL.md"
    skill.write_text(skill.read_text().replace("BASELINE", "IMPROVED"))
    candidate = skill_assets.import_bundle(state, "demo", source)
    runs = [evaluation.evaluate(state, "demo", item["digest"], digest) for item in (baseline, candidate)]
    assert all(run["status"] == "succeeded" and len(run["cases"]) == 3 for run in runs)
    base_id, candidate_id = [run["id"] for run in runs]
    comparison = evaluation.compare(state, "demo", base_id, candidate_id)
    assert not comparison["eligible"] and "split overlap" in " ".join(comparison["reasons"])
    with pytest.raises(ValueError, match="not eligible.*split overlap"):
        skills.adopt(state, "demo", base_id, candidate_id, skill_assets.HeadDecision(1, "Duplicate train and holdout evidence"))
    assert skill_assets.versions(state, "demo")["active"][0]["digest"] == baseline["digest"]
    assert evaluation.get(state, "demo", candidate_id) == runs[-1]


def test_evaluation_suite_read_requires_frozen_manifest_identity(skill_project):
    state, _, _, baseline, suite = skill_project
    suite["manifest"]["minimum_gain"] = 0
    digest = suite["digest"]
    with state.connect() as db:
        db.execute("UPDATE evaluation_suites SET document=? WHERE project=? AND digest=?",
                   (json.dumps(suite), "demo", digest))
    with pytest.raises(ValueError, match="differs from its registered digest"):
        evaluation.evaluate(state, "demo", baseline["digest"], digest)
    assert evaluation.listing(state, "demo")["runs"] == []


def _run_fixture_evaluator_in_process(monkeypatch, scorer):
    """Run the same test-owned scorer and retain the exact streams consulted by archive verification."""
    import io
    import runpy

    def process(argv, cwd, output, timeout, stdin, **options):
        assert list(argv) == [str(Path(sys.executable).resolve()), str(scorer)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with monkeypatch.context() as streams:
            streams.setattr(sys, "stdin", io.StringIO(stdin))
            streams.setattr(sys, "stdout", stdout)
            streams.setattr(sys, "stderr", stderr)
            try:
                runpy.run_path(str(scorer), run_name="__main__")
            except SystemExit as exit_status:
                assert exit_status.code == 0
        result = _reported_outcome(output, stdout.getvalue())
        (output / "stdin.txt").write_text(stdin, encoding="utf-8", newline="\n")
        (output / "stderr.txt").write_text(stderr.getvalue(), encoding="utf-8", newline="\n")
        return result

    monkeypatch.setattr(evaluation.processes, "run", process)


@pytest.mark.parametrize("changed", ["snapshot", "split", "missing-result", "result-bytes", "summary",
                                     "skill", "case-input", "input-bytes"])
def test_adoption_requires_matching_original_evaluation_archive(skill_project, monkeypatch, changed):
    state, repo, source, baseline, suite = skill_project
    _run_fixture_evaluator_in_process(monkeypatch, repo / "evaluate.py")
    skill = source / "SKILL.md"
    skill.write_text(skill.read_text().replace("BASELINE", "IMPROVED"))
    candidate = skill_assets.import_bundle(state, "demo", source)
    original, proposed = [evaluation.evaluate(state, "demo", value["digest"], suite["digest"])
                          for value in (baseline, candidate)]
    assert evaluation.compare(state, "demo", original["id"], proposed["id"])["eligible"]

    if changed == "snapshot":
        snapshot = Path(proposed["output"], "suite.json")
        value = json.loads(snapshot.read_bytes())
        value["minimum_gain"] = .2
        snapshot.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    elif changed in ("missing-result", "result-bytes"):
        output = Path(proposed["cases"][-1]["output"], "stdout.txt")
        if changed == "missing-result":
            output.unlink()
        else:
            output.write_bytes(output.read_bytes() + b" ")
    elif changed == "input-bytes":
        input_file = Path(proposed["cases"][-1]["output"], "stdin.txt")
        input_file.write_bytes(input_file.read_bytes() + b" ")
    else:
        if changed == "split":
            first, last = proposed["cases"][0], proposed["cases"][-1]
            first["split"], last["split"] = last["split"], first["split"]
        elif changed == "skill":
            skill.write_text(skill.read_text().replace("IMPROVED", "UNEVALUATED"))
            proposed["skill"] = skill_assets.import_bundle(state, "demo", source)["digest"]
        elif changed == "case-input":
            row = proposed["cases"][-1]
            row.pop("stdin_sha256", None)
            input_file = Path(row["output"], "stdin.txt")
            value = json.loads(input_file.read_bytes())
            value["case"]["data"] = "A different case input"
            input_file.write_text(json.dumps(value), encoding="utf-8")
        else:
            proposed["cases"][-1]["score"] = .95
        with state.connect() as db:
            db.execute("UPDATE evaluations SET document=? WHERE id=?", (json.dumps(proposed), proposed["id"]))

    def no_replay(*args, **kwargs):
        pytest.fail("Checking archived evaluation evidence must not run the evaluator")

    monkeypatch.setattr(evaluation.processes, "run", no_replay)
    result = evaluation.compare(state, "demo", original["id"], proposed["id"])
    assert not result["eligible"] and any("candidate" in reason for reason in result["reasons"])
    assert evaluation.get(state, "demo", proposed["id"]) == proposed
    with pytest.raises(ValueError, match="not eligible"):
        skills.adopt(state, "demo", original["id"], proposed["id"], skill_assets.HeadDecision(1, "Incomplete archived proof"))
    assert skill_assets.versions(state, "demo")["active"][0]["digest"] == baseline["digest"]


@pytest.mark.parametrize("drift", [None, "provider", "model", "cost_unit", "missing"])
def test_pinned_rsi_execution_identity_gates_adoption_and_cost_units(skill_project, monkeypatch, drift):
    state, repo, source, baseline, _ = skill_project
    identity = {"provider": "controlled-provider", "model": "controlled-model", "cost_unit": "USD",
                "reasoning_mode": "fixed", "effort": "high"}
    scorer = repo / "identity-scorer.py"
    scorer.write_text(f'''
import json, pathlib, sys
request = json.load(sys.stdin)
improved = "IMPROVED" in (pathlib.Path(request["skill_dir"]) / "SKILL.md").read_text()
result = {{"score": .9 if improved else .5, "passed": True, "cost": .125,
           "feedback": "fixture", "execution_identity": {identity!r}}}
drift = {drift!r}
if improved and request["case"] == "validation" and drift:
    if drift == "missing":
        del result["execution_identity"]
    else:
        result["execution_identity"][drift] = "changed"
print(json.dumps(result))
''', encoding="utf-8")
    _run_fixture_evaluator_in_process(monkeypatch, scorer)
    suite = evaluation.register(state, "demo", {"schema_version": 1, "evaluator_argv": [sys.executable, str(scorer)],
        "evaluator_files": [str(scorer)], "timeout_seconds": 5, "minimum_gain": .1, "max_reported_cost": 1,
        "execution_identity": identity,
        "cases": [{"id": split, "split": split, "input": split} for split in ("train", "validation", "holdout")]})
    skill = source / "SKILL.md"
    skill.write_text(skill.read_text().replace("BASELINE", "IMPROVED"))
    candidate = skill_assets.import_bundle(state, "demo", source)
    base_run = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    run = evaluation.evaluate(state, "demo", candidate["digest"], suite["digest"])
    comparison = evaluation.compare(state, "demo", base_run["id"], run["id"])
    assert comparison["execution_identity"] == identity
    assert comparison["eligible"] is (drift is None)
    if drift is None:
        assert run["status"] == "succeeded" and run["reported_cost"] == .375
        assert run["reported_cost_complete"] and all(row["execution_identity"] == identity for row in run["cases"])
        skills.adopt(state, "demo", base_run["id"], run["id"], skill_assets.HeadDecision(1, "Controlled identity and correctness evidence"))
    else:
        assert run["status"] == "failed" and [row["id"] for row in run["cases"]] == ["train", "validation"]
        row = run["cases"][-1]
        assert "score" not in row and "passed" not in row and row["outcome"] == "unevaluable"
        assert row["cost"] == .125 and row["reported_cost_complete"] is (drift in ("provider", "model"))
        assert run["reported_cost"] == (.25 if drift in ("provider", "model") else .125)
        assert comparison["reported_cost_complete"] is (drift in ("provider", "model"))
        with pytest.raises(ValueError, match="not eligible"):
            skills.adopt(state, "demo", base_run["id"], run["id"], skill_assets.HeadDecision(1, "Cannot adopt on mismatched evidence"))


def test_selected_evaluation_archive_omits_unselected_case_material(skill_project):
    state, _, _, baseline, suite = skill_project
    manifest = suite["manifest"]
    digest = suite["digest"]
    full_run = evaluation.evaluate(state, "demo", baseline["digest"], digest)
    full_path = Path(full_run["output"], "suite.json")
    complete_snapshot = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    assert full_run["status"] == "succeeded" and full_path.read_bytes() == complete_snapshot
    holdout = manifest["cases"][-1]
    assert json.loads(Path(full_run["cases"][-1]["output"], "stdin.txt").read_bytes())["case"] == holdout["input"]

    partial = evaluation.evaluate(state, "demo", baseline["digest"], digest, ["validation", "train", "validation"])
    assert partial["status"] == "succeeded" and partial["suite"] == digest
    output = Path(partial["output"])
    raw = (output / "suite.json").read_bytes()
    holdout_id = json.dumps(holdout["id"]).encode("utf-8")
    holdout_value = holdout["input"]["data"].encode("utf-8")
    assert holdout_id not in raw and holdout_value not in raw
    selected = manifest["cases"][:2]
    assert json.loads(raw) == {**manifest, "cases": selected, "partial": True, "suite_digest": digest}
    assert [case["id"] for case in partial["cases"]] == [case["id"] for case in selected]
    for row, case, full_row in zip(partial["cases"], selected, full_run["cases"][:2], strict=True):
        request = json.loads(Path(row["output"], "stdin.txt").read_bytes())
        assert set(request) == {"skill_dir", "case", "budget"}
        assert request["skill_dir"] == baseline["path"] and request["case"] == case["input"]
        assert (row["score"], row["passed"], row["cost"]) == (full_row["score"], full_row["passed"], full_row["cost"])
    for file in output.rglob("*"):
        if file.is_file():
            raw = file.read_bytes()
            assert holdout_id not in raw and holdout_value not in raw, file

    reopened = State(state.root)
    assert evaluation.get(reopened, "demo", partial["id"]) == partial
    assert evaluation.suite(reopened, "demo", digest) == suite and evaluation.manifest_sha256(manifest) == digest
    assert full_path.read_bytes() == complete_snapshot


def test_missing_selected_asset_is_rejected_before_agent_or_evaluator_runs(skill_project):
    state, _, _, baseline, suite = skill_project
    Path(baseline["path"], "SKILL.md").unlink()
    with pytest.raises(ValueError, match="content changed"):
        agent_runs.run_agent(state, "demo", "implementer", "Use selected context", skill_names=["test-skill"])
    with pytest.raises(ValueError, match="content changed"):
        evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    assert run_inspection.runs(state, "demo") == []
    assert evaluation.listing(state, "demo")["runs"] == []


def test_skill_import_recovers_unregistered_partial_tree_and_preserves_valid_publication(skill_project):
    state, _, source, _, _ = skill_project
    (source / "reference.txt").write_text("Complete resource\n")
    digest, _ = skill_assets.digest_tree(source)
    destination = state.root / "skills" / "other" / digest / source.name
    destination.mkdir(parents=True)
    shutil.copy2(source / "SKILL.md", destination / "SKILL.md")

    imported = skill_assets.import_bundle(state, "other", source)
    assert skill_assets.get(state, "other", digest) == imported
    assert (destination / "reference.txt").read_bytes() == (source / "reference.txt").read_bytes()
    timestamps = {p.name: p.stat().st_mtime_ns for p in destination.iterdir()}
    assert skill_assets.import_bundle(state, "other", source, "Repeated import") == imported
    assert {p.name: p.stat().st_mtime_ns for p in destination.iterdir()} == timestamps
    stored = skill_assets.versions(state, "other")
    assert len(stored["versions"]) == len(stored["active"]) == len(stored["history"]) == 1


@pytest.mark.parametrize("boundary", ["copy", "publication"])
def test_interrupted_skill_import_retries_without_partial_registration(skill_project, monkeypatch, boundary):
    state, _, source, _, _ = skill_project
    (source / "reference.txt").write_text("Complete resource\n")
    digest, _ = skill_assets.digest_tree(source)
    destination = state.root / "skills" / "other" / digest / source.name
    with monkeypatch.context() as patch:
        if boundary == "copy":
            def interrupted_copy(src, dst, **kwargs):
                Path(dst).mkdir(parents=True)
                shutil.copy2(Path(src) / "SKILL.md", Path(dst) / "SKILL.md")
                raise OSError("Injected copy interruption")
            patch.setattr(shutil, "copytree", interrupted_copy)
        else:
            rename = Path.rename
            def interrupted_publication(path, target):
                result = rename(path, target)
                if Path(target) == destination:
                    raise OSError("Injected publication interruption")
                return result
            patch.setattr(Path, "rename", interrupted_publication)
        with pytest.raises(OSError, match="Injected"):
            skill_assets.import_bundle(state, "other", source)
    assert skill_assets.versions(state, "other") == {"versions": [], "active": [], "history": []}
    assert destination.exists() == (boundary == "publication")
    imported = skill_assets.import_bundle(state, "other", source)
    assert skill_assets.get(state, "other", digest) == imported
    stored = skill_assets.versions(state, "other")
    assert len(stored["versions"]) == len(stored["active"]) == len(stored["history"]) == 1


@pytest.mark.parametrize("damage", ["modified", "missing"])
def test_skill_import_refuses_to_replace_registered_evidence(skill_project, damage):
    state, _, source, baseline, _ = skill_project
    destination = Path(baseline["path"])
    if damage == "modified":
        (destination / "SKILL.md").write_text("Changed evidence\n")
    else:
        shutil.rmtree(destination)
    before = skill_assets.versions(state, "demo")
    with pytest.raises(ValueError, match="content changed"):
        skill_assets.import_bundle(state, "demo", source)
    assert skill_assets.versions(state, "demo") == before
    if damage == "modified":
        assert (destination / "SKILL.md").read_text() == "Changed evidence\n"
    else:
        assert not destination.exists()


def test_concurrent_skill_imports_publish_one_complete_version(skill_project, tmp_path):
    state, _, source, _, _ = skill_project
    (source / "reference.txt").write_text("Complete resource\n" * 10000)
    digest, _ = skill_assets.digest_tree(source)
    start = tmp_path / "start"
    script = """import json,sys,time
from pathlib import Path
import ergora.improvement.skill_adoption as skills
import ergora.definitions.skills as skill_assets
from ergora.storage.state import State
state = State(Path(sys.argv[1]))
Path(sys.argv[3]).touch()
while not Path(sys.argv[4]).exists():
    time.sleep(.01)
print(json.dumps(skill_assets.import_bundle(state, 'other', Path(sys.argv[2]))))
"""
    ready = [tmp_path / f"ready-{i}" for i in range(4)]
    children = []
    try:
        for path in ready:
            children.append(subprocess.Popen([sys.executable, "-c", script, str(state.root), str(source), str(path), str(start)],
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        deadline = time.monotonic() + 15
        while not all(path.exists() for path in ready) and time.monotonic() < deadline:
            time.sleep(.01)
        assert all(path.exists() for path in ready), "Import processes did not become ready"
        start.touch()
        results = []
        for child in children:
            stdout, stderr = child.communicate(timeout=20)
            assert child.returncode == 0, stdout + stderr
            results.append(json.loads(stdout))
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
    assert all(result == results[0] for result in results)
    assert skill_assets.get(state, "other", digest) == results[0]
    stored = skill_assets.versions(state, "other")
    assert len(stored["versions"]) == len(stored["active"]) == len(stored["history"]) == 1


def test_adoption_rejects_evidence_from_a_different_suite(skill_project):
    state, _, source, baseline, suite = skill_project
    (source / "SKILL.md").write_text((source / "SKILL.md").read_text().replace("BASELINE", "IMPROVED"))
    candidate = skill_assets.import_bundle(state, "demo", source)
    manifest = {key: value for key, value in suite["manifest"].items() if key not in ("file_sha256", "path_bindings")}
    manifest["minimum_gain"] = .2
    other_suite = evaluation.register(state, "demo", manifest)
    base_run = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    candidate_run = evaluation.evaluate(state, "demo", candidate["digest"], other_suite["digest"])
    with pytest.raises(ValueError, match="same frozen evaluation suite"):
        skills.adopt(state, "demo", base_run["id"], candidate_run["id"], skill_assets.HeadDecision(1, "Different evidence"))
    assert skill_assets.versions(state, "demo")["active"][0]["digest"] == baseline["digest"]


def test_skill_symlinks_and_malformed_evaluator_output_fail_visibly(skill_project):
    state, repo, source, baseline, suite = skill_project
    source.joinpath("secret-link").symlink_to(repo / "evaluate.py")
    with pytest.raises(ValueError, match="symlinks"):
        skill_assets.import_bundle(state, "demo", source)
    source.joinpath("secret-link").unlink()
    reserved = {k: v for k, v in suite["manifest"].items() if k not in ("file_sha256", "path_bindings")}
    reserved["cases"] = [{**case, "id": "work"} if case["split"] == "train" else case for case in reserved["cases"]]
    reserved_suite = evaluation.register(state, "demo", reserved)
    assert evaluation.evaluate(state, "demo", baseline["digest"], reserved_suite["digest"])["status"] == "succeeded"
    scorer = repo / "malformed.py"
    scorer.write_text("print('[]')")
    manifest = {k: v for k, v in suite["manifest"].items() if k not in ("file_sha256", "path_bindings")}
    manifest["evaluator_argv"] = [sys.executable, str(scorer)]
    manifest["evaluator_files"] = [str(scorer)]
    malformed_suite = evaluation.register(state, "demo", manifest)
    result = evaluation.evaluate(state, "demo", baseline["digest"], malformed_suite["digest"])
    assert result["status"] == "failed"
    assert "Evaluator result at /:" in result["error"] and "type 'object'" in result["error"]
    assert evaluation.get(State(state.root), "demo", result["id"])["status"] == "failed"


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable mode evidence; Windows content evidence is covered separately")
def test_executable_bits_and_undeclared_scorer_arguments_are_bound(skill_project):
    state, repo, source, baseline, suite = skill_project
    script = source / "run.sh"
    script.write_text("#!/bin/sh\ntrue\n")
    script.chmod(0o600)
    nonexecutable = skill_assets.import_bundle(state, "demo", source)
    script.chmod(0o700)
    executable = skill_assets.import_bundle(state, "demo", source)
    assert executable["digest"] != nonexecutable["digest"]
    Path(executable["path"], "run.sh").chmod(0o600)
    with pytest.raises(ValueError, match="content changed"):
        skill_assets.get(state, "demo", executable["digest"])
    manifest = {k: v for k, v in suite["manifest"].items() if k not in ("file_sha256", "path_bindings")}
    manifest["evaluator_files"] = []
    implicit = evaluation.register(state, "demo", manifest)
    assert str(repo / "evaluate.py") in implicit["manifest"]["file_sha256"]
    (repo / "evaluate.py").write_text("print('mutated')")
    with pytest.raises(ValueError, match="Trusted evaluator changed"):
        evaluation.evaluate(state, "demo", baseline["digest"], implicit["digest"])


def test_undeclared_scorer_symlink_retarget_invalidates_suite(skill_project):
    state, repo, source, baseline, suite = skill_project
    link = repo / "score-link.py"
    link.symlink_to(repo / "evaluate.py")
    manifest = {k: v for k, v in suite["manifest"].items() if k not in ("file_sha256", "path_bindings")}
    manifest.update(evaluator_argv=[sys.executable, str(link)], evaluator_files=[])
    frozen = evaluation.register(state, "demo", manifest)
    assert evaluation.evaluate(state, "demo", baseline["digest"], frozen["digest"])["status"] == "succeeded"
    replacement = repo / "replacement.py"
    replacement.write_text('print(\'{"score":1,"passed":true,"cost":0,"feedback":"changed"}\')')
    link.unlink()
    link.symlink_to(replacement)
    with pytest.raises(ValueError, match="path changed"):
        evaluation.evaluate(state, "demo", baseline["digest"], frozen["digest"])


def _reported_outcome(output, raw, *, status="succeeded"):
    output.mkdir(parents=True)
    (output / "stdout.txt").write_text(raw, encoding="utf-8")
    return {"status": status, "returncode": 0 if status == "succeeded" else 2, "output": str(output)}


@pytest.mark.parametrize("cost,returncode,expected_status", [
    (0, 0, "failed"), (.25, 0, "failed"), (None, 0, "failed"), (2, 0, "budget_exhausted"), (.25, 2, "failed"),
])
def test_unevaluable_local_process_keeps_report_and_blocks_adoption(skill_project, monkeypatch, cost, returncode, expected_status):
    state, repo, source, baseline, original = skill_project
    skill_file = source / "SKILL.md"
    skill_file.write_text(skill_file.read_text().replace("BASELINE", "IMPROVED"))
    candidate = skill_assets.import_bundle(state, "demo", source)
    response = {"outcome": "unevaluable", "cost": cost, "feedback": "Missing usable answer"}
    scored_response = ('{"score":0,"passed":false,"cost":0.125,"feedback":"Scored wrong answer",'
                       '"upstream_metadata":{"raw_number":1e400}}')
    scorer = repo / "unevaluable.py"
    scorer.write_text(f'''import json, sys
from pathlib import Path
request = json.load(sys.stdin)
if request["case"]["split"] == "validation" and "IMPROVED" in Path(request["skill_dir"], "SKILL.md").read_text():
    print({json.dumps(response)!r})
    print("Original evaluator diagnostic", file=sys.stderr)
    sys.exit({returncode})
print({scored_response!r})
''', encoding="utf-8")
    # Keep the nonzero exit on the real process boundary, including its original stderr.
    if returncode == 0:
        _run_fixture_evaluator_in_process(monkeypatch, scorer)
    manifest = {key: value for key, value in original["manifest"].items() if key not in ("file_sha256", "path_bindings")}
    manifest.update(evaluator_argv=[sys.executable, str(scorer)], evaluator_files=[str(scorer)])
    suite = evaluation.register(state, "demo", manifest)
    base_run = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    result = evaluation.evaluate(state, "demo", candidate["digest"], suite["digest"])
    assert base_run["status"] == "succeeded"
    assert result["status"] == expected_status and evaluation.get(State(state.root), "demo", result["id"]) == result
    assert [row["id"] for row in result["cases"]] == ["train", "validation"]
    assert not Path(result["output"], "cases", "holdout").exists()
    first, row = result["cases"]
    assert first["score"] == 0 and first["passed"] is False and first["reported_cost_complete"] is True
    assert "upstream_metadata" not in first and Path(first["output"], "stdout.txt").read_text() == scored_response + "\n"
    assert row["status"] == ("failed" if returncode else "succeeded") and row["returncode"] == returncode
    assert json.loads(Path(row["output"], "stdout.txt").read_text()) == response
    assert Path(row["output"], "stderr.txt").read_text() == "Original evaluator diagnostic\n"
    assert {"score", "passed"}.isdisjoint(row)
    if returncode:
        assert {"outcome", "cost", "feedback"}.isdisjoint(row)
    else:
        assert {key: row[key] for key in response} == response
    complete = returncode == 0 and cost is not None
    assert row["reported_cost_complete"] is result["reported_cost_complete"] is complete
    subtotal = .125 + (cost if returncode == 0 and cost is not None else 0)
    assert result["reported_cost"] == subtotal
    comparison = evaluation.compare(state, "demo", base_run["id"], result["id"])
    assert comparison["reasons"] == ["candidate did not complete the whole evaluation suite"]
    assert not comparison["eligible"] and "candidate" not in comparison["averages"]
    assert comparison["reported_cost"] == .375 + subtotal and comparison["reported_cost_complete"] is complete
    with pytest.raises(ValueError, match="not eligible"):
        skills.adopt(state, "demo", base_run["id"], result["id"], skill_assets.HeadDecision(1, "Cannot adopt unevaluable candidate"))
    assert skill_assets.versions(state, "demo")["active"][0]["digest"] == baseline["digest"]


@pytest.mark.parametrize("failure", ["nonzero", "timed-out", "killed", "malformed", "missing-cost", "invalid-cost",
                                     "overflowing-cost", "duplicate-outcome", "unpinned-execution-identity",
                                     "oversized", "exception", "interrupt"])
def test_reported_cost_evaluator_failure_retains_unknown_subtotal_and_case(skill_project, monkeypatch, failure):
    state, _, _, baseline, suite = skill_project
    calls = []
    rejected = {
        "nonzero": '{"score":1,"passed":true,"cost":99,"feedback":"not an accepted report"}',
        "timed-out": '{"outcome":"unevaluable","cost":99,"feedback":"untrusted timed-out output"}',
        "killed": '{"outcome":"unevaluable","cost":99,"feedback":"untrusted killed output"}',
        "malformed": '{"cost":99',
        "missing-cost": '{"score":1,"passed":true,"feedback":"no cost"}',
        "invalid-cost": '{"score":1,"passed":true,"cost":NaN,"feedback":"invalid cost"}',
        "overflowing-cost": '{"outcome":"unevaluable","cost":1e400,"feedback":"unrepresentable cost"}',
        "duplicate-outcome": '{"outcome":"unknown","outcome":"unevaluable","cost":99,"feedback":"ambiguous"}',
        "unpinned-execution-identity": (
            '{"outcome":"unevaluable","cost":99,"feedback":"extra field","execution_identity":42}'),
        "oversized": "x" * 1_000_001,
    }
    process_status, returncode = {"nonzero": ("failed", 2), "timed-out": ("timed_out", 0), "killed": ("failed", -9)}.get(
        failure, ("succeeded", 0))

    def process(argv, cwd, output, timeout, stdin, **options):
        pending = evaluation.listing(State(state.root), "demo")["runs"][0]
        assert pending["status"] == "running" and pending["reported_cost_complete"] is False
        assert pending["reported_cost"] == (0 if not calls else .125)
        row = pending["cases"][-1]
        assert row["id"] == json.loads(stdin)["case"]["split"] and row["output"] == str(output)
        assert row["reported_cost_complete"] is False and "score" not in row and "cost" not in row
        if calls:
            assert pending["cases"][0]["cost"] == .125 and pending["cases"][0]["reported_cost_complete"] is True
        calls.append(output)
        assert len(calls) <= 2, "Incomplete reports must halt subsequent cases"
        if len(calls) == 1:
            return _reported_outcome(output, '{"score":0,"passed":false,"cost":0.125,"feedback":"wrong answer, valid cost"}')
        if failure == "interrupt":
            raise KeyboardInterrupt()
        if failure == "exception":
            raise OSError("Lost evaluator return")
        return {**_reported_outcome(output, rejected[failure], status=process_status), "returncode": returncode}

    monkeypatch.setattr(evaluation.processes, "run", process)
    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
        result = evaluation.listing(State(state.root), "demo")["runs"][0]
        assert result["status"] == "running" and "finished" not in result
    else:
        result = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
        assert result["status"] == ("timed_out" if failure == "timed-out" else "failed")
        assert evaluation.get(State(state.root), "demo", result["id"]) == result
    assert len(calls) == 2 and result["reported_cost"] == .125 and result["reported_cost_complete"] is False
    assert len(result["cases"]) == 2 and result["cases"][-1]["reported_cost_complete"] is False
    assert {"score", "passed", "cost", "outcome"}.isdisjoint(result["cases"][-1])
    expected_outcome = "running" if failure in ("exception", "interrupt") else process_status
    assert result["cases"][-1]["status"] == expected_outcome
    if failure in rejected:
        assert (calls[-1] / "stdout.txt").read_text() == rejected[failure]
        assert result["cases"][-1]["returncode"] == returncode


@pytest.mark.parametrize("cost,expected_calls,expected_status", [(0, 3, "succeeded"), (2, 1, "budget_exhausted")])
def test_reported_cost_complete_coverage_keeps_wrong_scores_and_full_overshoot(skill_project, monkeypatch,
                                                                           cost, expected_calls, expected_status):
    state, _, _, baseline, suite = skill_project
    calls = []

    def process(argv, cwd, output, timeout, stdin, **options):
        calls.append(output)
        return _reported_outcome(output, json.dumps({"score": 0, "passed": False, "cost": cost, "feedback": "wrong answer"}))

    monkeypatch.setattr(evaluation.processes, "run", process)
    result = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    assert len(calls) == expected_calls and result["status"] == expected_status
    assert result["reported_cost"] == cost * expected_calls and result["reported_cost_complete"] is True
    assert all(row["reported_cost_complete"] and row["score"] == 0 and not row["passed"] for row in result["cases"])


def test_reported_cost_before_entry_and_after_material_failure_have_distinct_coverage(skill_project, monkeypatch):
    state, _, _, baseline, suite = skill_project
    monkeypatch.setattr(evaluation.processes, "run", lambda *a, **k: pytest.fail("Expired case cannot enter evaluator"))
    expired = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"], deadline=0)
    assert expired["status"] == "timed_out" and expired["cases"] == []
    assert expired["reported_cost"] == 0 and expired["reported_cost_complete"] is True
    calls = []

    def process(argv, cwd, output, timeout, stdin, **options):
        calls.append(output)
        if len(calls) == 3:
            (Path(baseline["path"]) / "SKILL.md").write_text("Changed after reports")
        return _reported_outcome(output, '{"score":1,"passed":true,"cost":0.125,"feedback":"valid report"}')

    monkeypatch.setattr(evaluation.processes, "run", process)
    failed = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    assert failed["status"] == "failed" and "Stored skill content changed" in failed["error"]
    assert failed["reported_cost"] == .375 and failed["reported_cost_complete"] is True


@pytest.mark.parametrize("unevaluable", [False, True])
def test_reported_cost_overflow_never_persists_complete_infinity(skill_project, monkeypatch, unevaluable):
    state, _, _, baseline, original = skill_project
    manifest = {key: value for key, value in original["manifest"].items() if key not in ("file_sha256", "path_bindings")}
    manifest["max_reported_cost"] = 1e308
    suite = evaluation.register(state, "demo", manifest)
    def process(argv, cwd, output, *args, **kwargs):
        response = {"cost": 1e308, "feedback": "Finite individual report"}
        if unevaluable and output.name == "validation":
            response["outcome"] = "unevaluable"
        else:
            response.update(score=1, passed=True)
        return _reported_outcome(output, json.dumps(response))

    monkeypatch.setattr(evaluation.processes, "run", process)
    result = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    assert result["status"] == "failed" and "total is not finite" in result["error"]
    assert result["reported_cost"] == 1e308 and result["reported_cost_complete"] is False
    assert len(result["cases"]) == 2 and result["cases"][-1]["cost"] == 1e308
    assert result["cases"][-1]["status"] == "succeeded"
    if unevaluable:
        assert result["cases"][-1]["outcome"] == "unevaluable" and "score" not in result["cases"][-1]
    assert "Infinity" not in json.dumps(evaluation.get(State(state.root), "demo", result["id"]), allow_nan=False)
    with pytest.raises(ValueError, match="Combined reported cost total is not finite"):
        evaluation.compare(state, "demo", result["id"], result["id"])


def _use_legacy_case_request(row):
    row.pop("stdin_sha256")
    row.pop("reported_cost_complete")
    path = Path(row["output"]) / "stdin.txt"
    request = json.loads(path.read_bytes())
    request.pop("budget")
    path.write_text(json.dumps(request), encoding="utf-8")


def test_reported_cost_comparison_preserves_unrecorded_history_and_quality_gate(skill_project, monkeypatch):
    state, _, source, baseline, suite = skill_project
    (source / "SKILL.md").write_text((source / "SKILL.md").read_text().replace("BASELINE", "IMPROVED"))
    candidate = skill_assets.import_bundle(state, "demo", source)

    def process(argv, cwd, output, timeout, stdin, **options):
        request = json.loads(stdin)
        score = .9 if request["skill_dir"] == candidate["path"] else .5
        result = _reported_outcome(output, json.dumps({"score": score, "passed": True, "cost": .125, "feedback": "report"}))
        (output / "stdin.txt").write_text(stdin, encoding="utf-8", newline="\n")
        return result

    monkeypatch.setattr(evaluation.processes, "run", process)
    base_run, candidate_run = [evaluation.evaluate(state, "demo", item["digest"], suite["digest"])
                               for item in (baseline, candidate)]
    complete = evaluation.compare(state, "demo", base_run["id"], candidate_run["id"])
    assert complete["eligible"] and complete["reported_cost_complete"] is True and complete["reported_cost"] == .75
    candidate_run.pop("reported_cost_complete")
    for row in candidate_run["cases"]:
        _use_legacy_case_request(row)
        row.pop("stdout_sha256")
    with state.connect() as db:
        db.execute("UPDATE evaluations SET document=? WHERE id=?", (json.dumps(candidate_run), candidate_run["id"]))
    assert evaluation.get(State(state.root), "demo", candidate_run["id"]) == candidate_run
    unrecorded = evaluation.compare(state, "demo", base_run["id"], candidate_run["id"])
    assert unrecorded["eligible"] and unrecorded["reported_cost_complete"] is False
    assert unrecorded["reported_cost"] == complete["reported_cost"]
    assert evaluation.get(State(state.root), "demo", candidate_run["id"]) == candidate_run


@pytest.mark.parametrize("fault,detail", [
    ("changed-subtotal", "total differs from the original case costs"),
    ("missing-subtotal", "total differs from the original case costs"),
    ("negative-subtotal", "total differs from the original case costs"),
    ("suite-overshoot", "exceeds its original reported-cost limit"),
    ("changed-batch-limit", "remaining cost differs from the original evaluation budget"),
    ("missing-legacy-batch-limit", "evaluation cost limit is missing"),
    ("missing-request-remainder", "remaining cost differs from the original evaluation budget"),
    ("missing-current-envelope", "budget envelope differs from the archived batch format"),
    ("mixed-historical-envelopes", "budget envelope differs from the archived batch format"),
    ("missing-envelopes-with-result-digests", "budget envelope differs from the archived batch format"),
])
def test_comparison_rejects_inconsistent_completed_cost_evidence(skill_project, monkeypatch, fault, detail):
    from hashlib import sha256

    state, _, source, baseline, suite = skill_project
    (source / "SKILL.md").write_text((source / "SKILL.md").read_text().replace("BASELINE", "IMPROVED"))
    candidate = skill_assets.import_bundle(state, "demo", source)
    if fault == "suite-overshoot":
        manifest = {key: value for key, value in suite["manifest"].items()
                    if key not in ("file_sha256", "path_bindings")}
        suite = evaluation.register(state, "demo", {**manifest, "max_reported_cost": .25})

    def process(argv, cwd, output, timeout, stdin, **options):
        request = json.loads(stdin)
        improved = request["skill_dir"] == candidate["path"]
        result = {"score": .9 if improved else .5, "passed": True,
                  "cost": .125 if improved else .0625, "feedback": "recorded cost"}
        outcome = _reported_outcome(output, json.dumps(result))
        (output / "stdin.txt").write_text(stdin, encoding="utf-8", newline="\n")
        return outcome

    monkeypatch.setattr(evaluation.processes, "run", process)
    base_run = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    narrow_batch = fault in ("changed-batch-limit", "missing-legacy-batch-limit")
    candidate_run = evaluation.evaluate(state, "demo", candidate["digest"], suite["digest"],
                                        remaining_cost=.25 if narrow_batch else None)
    assert base_run["status"] == "succeeded" and len(candidate_run["cases"]) == 3
    assert candidate_run["reported_cost"] == .375
    if fault in ("changed-subtotal", "missing-subtotal", "negative-subtotal"):
        assert candidate_run["status"] == "succeeded"
        if fault == "missing-subtotal":
            candidate_run.pop("reported_cost")
        else:
            candidate_run["reported_cost"] = -.125 if fault == "negative-subtotal" else .125
    elif fault in ("missing-current-envelope", "mixed-historical-envelopes"):
        assert candidate_run["status"] == "succeeded"
        first, second, third = candidate_run["cases"]
        _use_legacy_case_request(second)
        if fault == "missing-current-envelope":
            second["stdin_sha256"] = sha256((Path(second["output"]) / "stdin.txt").read_bytes()).hexdigest()
        else:
            candidate_run.pop("reported_cost_complete")
            second.pop("stdout_sha256")
            for row in (first, third):
                row.pop("stdin_sha256")
                row.pop("stdout_sha256")
                row.pop("reported_cost_complete")
    elif fault == "missing-envelopes-with-result-digests":
        candidate_run.pop("reported_cost_complete")
        for row in candidate_run["cases"]:
            _use_legacy_case_request(row)
    elif fault == "missing-request-remainder":
        assert candidate_run["status"] == "succeeded"
        row = candidate_run["cases"][0]
        path = Path(row["output"]) / "stdin.txt"
        request = json.loads(path.read_bytes())
        request["budget"].pop("remaining_reported_cost")
        raw = json.dumps(request).encode("utf-8")
        path.write_bytes(raw)
        row["stdin_sha256"] = sha256(raw).hexdigest()
    else:
        assert candidate_run["status"] == "budget_exhausted"
        candidate_run["status"] = "succeeded"
        if fault == "changed-batch-limit":
            candidate_run["cost_limit"] = suite["manifest"]["max_reported_cost"]
        if fault == "missing-legacy-batch-limit":
            candidate_run.pop("cost_limit")
            for row in candidate_run["cases"]:
                _use_legacy_case_request(row)
    with state.connect() as db:
        db.execute("UPDATE evaluations SET document=? WHERE id=?", (json.dumps(candidate_run), candidate_run["id"]))

    comparison = evaluation.compare(state, "demo", base_run["id"], candidate_run["id"])
    assert not comparison["eligible"] and comparison["reported_cost_complete"] is False
    assert comparison["reported_cost"] == base_run["reported_cost"]
    assert any(detail in reason for reason in comparison["reasons"])
    with pytest.raises(ValueError, match="not eligible"):
        skills.adopt(state, "demo", base_run["id"], candidate_run["id"], skill_assets.HeadDecision(1, "Unverified original cost"))
    assert skill_assets.versions(state, "demo")["active"][0]["digest"] == baseline["digest"]
    assert evaluation.get(state, "demo", candidate_run["id"]) == candidate_run


@pytest.mark.parametrize("ambiguous", (False, True))
def test_completed_evaluation_checks_cap_at_archived_precision(skill_project, monkeypatch, ambiguous):
    state, _, source, baseline, suite = skill_project
    (source / "SKILL.md").write_text((source / "SKILL.md").read_text().replace("BASELINE", "IMPROVED"))
    candidate = skill_assets.import_bundle(state, "demo", source)
    cost = 2 ** sys.float_info.mant_dig + (4 if ambiguous else 2)
    manifest = {key: value for key, value in suite["manifest"].items()
                if key not in ("file_sha256", "path_bindings")}
    suite = evaluation.register(state, "demo", {**manifest, "max_reported_cost": cost})

    def process(argv, cwd, output, timeout, stdin, **options):
        request = json.loads(stdin)
        improved = request["skill_dir"] == candidate["path"]
        holdout = request["case"]["split"] == "holdout"
        result = {"score": .9 if improved else .5, "passed": True,
                  "cost": cost if improved and holdout else 0, "feedback": "recorded cost"}
        outcome = _reported_outcome(output, json.dumps(result))
        (output / "stdin.txt").write_text(stdin, encoding="utf-8", newline="\n")
        return outcome

    monkeypatch.setattr(evaluation.processes, "run", process)
    base_run = evaluation.evaluate(state, "demo", baseline["digest"], suite["digest"])
    candidate_run = evaluation.evaluate(state, "demo", candidate["digest"], suite["digest"],
                                        remaining_cost=cost - 1 if ambiguous else cost)
    assert candidate_run["reported_cost"] == cost
    assert candidate_run["status"] == ("budget_exhausted" if ambiguous else "succeeded")
    if ambiguous:
        candidate_run.update(status="succeeded", cost_limit=cost)
        with state.connect() as db:
            db.execute("UPDATE evaluations SET document=? WHERE id=?", (json.dumps(candidate_run), candidate_run["id"]))
    comparison = evaluation.compare(state, "demo", base_run["id"], candidate_run["id"])
    assert comparison["eligible"] is comparison["reported_cost_complete"] is (not ambiguous)
    assert comparison["reported_cost"] == (0 if ambiguous else cost)
    if ambiguous:
        assert any("cost limit is ambiguous" in reason for reason in comparison["reasons"])
        with pytest.raises(ValueError, match="not eligible"):
            skills.adopt(state, "demo", base_run["id"], candidate_run["id"], skill_assets.HeadDecision(1, "Ambiguous recorded cap"))


@pytest.fixture
def retrospective_case(tmp_path):
    from fixtures.workflow_support import make_evidence, readonly_proposal_manifest, text_evidence

    import ergora.definitions.skills as skill_assets
    import ergora.evidence.handoff as handoff

    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
    state = State(tmp_path / 'control')
    projects.create(state, 'demo', repo)
    source = tmp_path / 'source/retrospective-skill'
    source.mkdir(parents=True)
    (source / 'SKILL.md').write_bytes(b'---\nname: retrospective-skill\ndescription: Verify complete evidence\n---\nRetain uncertainty.\n')
    (source / 'references').mkdir()
    (source / 'references/evidence.md').write_bytes(('完整保留观察与未知成本。\n' * 400).encode('utf-8'))
    baseline = skill_assets.import_bundle(state, 'demo', source)
    index, blobs = text_evidence(make_evidence(), ['Original failed observation; cost unknown.\n'])
    packet = tmp_path / 'source.zip'
    collected = handoff.create(index, lambda artifact: blobs[artifact['sha256']], packet)
    manifest = readonly_proposal_manifest(state, tmp_path / 'manifest')
    return state, packet, source, baseline, {
        'packet_sha256': collected['sha256'], 'name': baseline['name'], 'digest': baseline['digest'],
        'head_revision': 1, 'objective': 'Improve evidence applicability without inventing measurements.',
        'manifest': manifest, 'instance': 'root/propose', 'destination': tmp_path / 'input',
        'max_prompt_bytes': 200000}


def retrospective_result(input_path, result_path):
    from copy import deepcopy

    task = json.loads((input_path / 'task.txt').read_bytes())
    artifact = task['evidence']['artifacts'][0]
    files = deepcopy(task['baseline']['files'])
    files['SKILL.md']['text'] += 'State whether each source observation generalizes to the requested task.\n'
    proposal = {'schema_version': 1, 'evidence_sha256': task['evidence']['sha256'],
        'baseline_digest': task['baseline']['digest'], 'head_revision': task['baseline']['head_revision'],
        'observations': [{'claim': 'The source records an unsuccessful observation.', 'uncertainty': 'General applicability needs evaluation.',
            'citations': [{'job_id': artifact['job_id'], 'name': artifact['artifact']['name'], 'sha256': artifact['artifact']['sha256']}]}],
        'negative_results': ['Original failed outcome retained.'], 'cost_and_uncertainty': 'Original cost is not recorded; benefit unknown.',
        'candidate': {'name': task['baseline']['name'], 'hypothesis': 'Explicit applicability reduces overgeneralization.',
            'applicability': 'Source-bound retrospectives.', 'evaluation_plan': 'Compare the same trusted suite and holdout.', 'files': files}}
    result_path.write_text(json.dumps({'summary': 'Bounded proposed improvement.', 'artifacts': {'response': json.dumps(proposal)}}))
    return proposal


def test_retrospective_freezes_full_baseline_and_rechecks_without_live_sources(retrospective_case, tmp_path):
    import ergora.definitions.skills as skill_assets
    import ergora.definitions.workflows as workflows
    import ergora.improvement.retrospectives as retrospectives

    state, packet, source, baseline, options = retrospective_case
    before = skill_assets.versions(state, 'demo')
    prepared = retrospectives.prepare(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    task = json.loads((options['destination'] / 'task.txt').read_bytes())
    frozen = workflows.inspect_input(options['destination'], material=True)
    assert prepared['digest'] == frozen['digest']
    assert task['baseline']['files']['references/evidence.md']['text'].encode('utf-8') == (source / 'references/evidence.md').read_bytes()
    assert task['evidence']['index']['temporal_status'] == 'FAILED'
    assert task['evidence']['index']['usage']['cost'] == {'state': 'not_recorded', 'value': None}
    for leaf in (item for item in frozen['composition']['instances'] if item['kind'] == 'agent'):
        assert all(resource['text'] in leaf['prompt'] for resource in leaf['resources'])
        assert not leaf['permissions']['write'] and not leaf['permissions']['shell'] and not leaf['permissions']['network']
    result_path = tmp_path / 'result.json'
    proposal = retrospective_result(options['destination'], result_path)
    packet.unlink()
    shutil.rmtree(baseline['path'])
    readback = retrospectives.inspect_input(options['destination'], project_id='demo')
    assert readback['digest'] == prepared['digest'] and readback['retrospective_request'] == task
    with pytest.raises(ValueError, match='different project'):
        retrospectives.inspect_input(options['destination'], project_id='another-project')
    checked = retrospectives.check(options['destination'], result_path)
    assert checked['request'] == task and checked['input_digest'] == prepared['digest']
    assert retrospectives.check(options['destination'], result_path, project_id='demo', input_digest=prepared['digest']) == checked
    assert checked['quality_evaluated'] is checked['adoption_authorized'] is False
    assert skill_assets.versions(state, 'demo') == before
    changed = workflows.prepare_input_from_manifest(options['manifest'], options['instance'],
        json.dumps({**task, 'objective': 'Review the same evidence for a different objective.'}).encode(),
        tmp_path / 'other-input', options['max_prompt_bytes'])
    changed_source = Path(changed['path'])
    assert retrospectives.check(changed_source, result_path)['candidate_digest'] == checked['candidate_digest']
    blocked = tmp_path / 'blocked' / baseline['name']
    for project_id, input_digest, reason in [('another-project', changed['digest'], 'different project'),
                                            ('demo', prepared['digest'], 'input differs')]:
        with pytest.raises(ValueError, match=reason):
            retrospectives.check(changed_source, result_path, project_id=project_id, input_digest=input_digest)
        with pytest.raises(ValueError, match=reason):
            retrospectives.export(changed_source, result_path, blocked, result_sha256=checked['result_sha256'],
                candidate_digest=checked['candidate_digest'], project_id=project_id, input_digest=input_digest)
        assert not blocked.exists()
    candidate_dir = tmp_path / 'candidate' / baseline['name']
    for name, file in proposal['candidate']['files'].items():
        path = candidate_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(file['text'].encode('utf-8'))
        path.chmod(0o600 | file['executable_bits'])
    assert skill_assets.digest_tree(candidate_dir)[0] == checked['candidate_digest']


@pytest.mark.parametrize(('change', 'reason'), [
    ('source', 'frozen source or baseline'),
    ('baseline', 'frozen source or baseline'),
    ('citation', 'citation is absent'),
    ('path', 'portable relative path'),
    ('file-parent', 'file/directory conflict'),
    ('case-parent', 'file/directory conflict'),
    ('directory-case', 'prefixes require consistent'),
])
def test_retrospective_rejects_misbound_or_unsafe_candidate_without_partial_cli_output(retrospective_case, tmp_path, capsys, change, reason):
    import ergora.improvement.retrospectives as retrospectives
    import ergora.interfaces.cli as cli

    state, packet, source, baseline, options = retrospective_case
    retrospectives.prepare(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result_path = tmp_path / 'result.json'
    proposal = retrospective_result(options['destination'], result_path)
    if change == 'source':
        proposal['evidence_sha256'] = '0' * 64
    elif change == 'baseline':
        proposal['baseline_digest'] = '0' * 64
    elif change == 'citation':
        proposal['observations'][0]['citations'][0]['job_id'] = 'another-job'
    elif change == 'path':
        proposal['candidate']['files']['../escape'] = {'text': 'untrusted', 'executable_bits': 0}
    elif change == 'directory-case':
        proposal['candidate']['files']['References/new.txt'] = {'text': 'Conflicts with the original directory spelling.', 'executable_bits': 0}
    else:
        path = ('SKILL.md' if change == 'file-parent' else 'skill.MD') + '/child.txt'
        proposal['candidate']['files'][path] = {'text': 'Conflicts with the existing Skill file.', 'executable_bits': 0}
    result_path.write_text(json.dumps({'summary': 'Proposed.', 'artifacts': {'response': json.dumps(proposal)}}))
    unused = tmp_path / 'unused-state'
    assert cli.main(['--home', str(unused), 'run', 'retrospective', 'check', str(options['destination']), str(result_path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == '' and reason in captured.err and not unused.exists()


def test_retrospective_current_head_conflict_and_no_change_proposal(retrospective_case, tmp_path):
    import ergora.definitions.skills as skill_assets
    import ergora.improvement.retrospectives as retrospectives

    state, packet, source, baseline, options = retrospective_case
    skill_assets.rollback(state, 'demo', baseline['name'], baseline['digest'], skill_assets.HeadDecision(1, 'Explicit retained baseline revision'))
    with pytest.raises(ValueError, match='Active Skill changed'):
        retrospectives.prepare(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    assert not options['destination'].exists()
    options['head_revision'] = 2
    retrospectives.prepare(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result_path = tmp_path / 'result.json'
    proposal = retrospective_result(options['destination'], result_path)
    proposal['candidate'] = None
    result_path.write_text(json.dumps({'summary': 'No justified change.', 'artifacts': {'response': json.dumps(proposal)}}))
    checked = retrospectives.check(options['destination'], result_path)
    assert checked['candidate_digest'] is None and not checked['content_changed']


def test_retrospective_accepts_crlf_metadata_without_changing_frozen_file_bytes(retrospective_case, tmp_path):
    import ergora.definitions.skills as skill_assets
    import ergora.improvement.retrospectives as retrospectives

    old_state, packet, source, old_baseline, options = retrospective_case
    for path in source.rglob('*'):
        if path.is_file():
            path.write_bytes(path.read_bytes().replace(b'\n', b'\r\n'))
    state = State(tmp_path / 'crlf-control')
    projects.create(state, 'demo', Path(old_state.project('demo')['repo']))
    baseline = skill_assets.import_bundle(state, 'demo', source)
    options['digest'] = baseline['digest']
    retrospectives.prepare(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    task = json.loads((options['destination'] / 'task.txt').read_bytes())
    for name, file in task['baseline']['files'].items():
        assert file['text'].encode('utf-8') == (source / name).read_bytes()
    result = tmp_path / 'result.json'
    retrospective_result(options['destination'], result)
    assert retrospectives.check(options['destination'], result)['content_changed']


def test_retrospective_checks_complete_candidate_with_nested_json_larger_than_input(retrospective_case, tmp_path):
    import ergora.definitions.skills as skill_assets
    import ergora.improvement.retrospectives as retrospectives

    old_state, packet, source, old_baseline, options = retrospective_case
    reference = '{"key":"value"}\n' * 35000
    (source / 'references/evidence.md').write_bytes(reference.encode('utf-8'))
    state = State(tmp_path / 'large-control')
    projects.create(state, 'demo', Path(old_state.project('demo')['repo']))
    baseline = skill_assets.import_bundle(state, 'demo', source)
    options.update(digest=baseline['digest'], max_prompt_bytes=1000000)
    retrospectives.prepare(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result = tmp_path / 'result.json'
    proposal = retrospective_result(options['destination'], result)
    assert result.stat().st_size > 1_048_576
    checked = retrospectives.check(options['destination'], result)
    assert checked['request']['baseline']['files']['references/evidence.md']['text'] == reference
    assert checked['agent_result']['artifacts']['response'] == json.dumps(proposal)
    assert checked['content_changed'] and not checked['quality_evaluated']


@pytest.mark.parametrize('crlf', [False, True])
def test_retrospective_exports_complete_skill_for_original_import_without_adoption(retrospective_case, tmp_path, crlf):
    import hashlib

    import ergora.definitions.skills as skill_assets
    import ergora.definitions.workflows as workflows
    import ergora.improvement.retrospectives as retrospectives

    state, packet, source, baseline, options = retrospective_case
    prepared = retrospectives.prepare(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result = tmp_path / 'result.json'
    proposal = retrospective_result(options['destination'], result)
    proposal['candidate']['files']['scripts/check.py'] = {'text': 'print("Keep this complete resource.")\n',
                                                        'executable_bits': 0 if os.name == 'nt' else 0o100}
    if crlf:
        for file in proposal['candidate']['files'].values():
            file['text'] = file['text'].replace('\n', '\r\n')
    result.write_bytes(json.dumps({'summary': 'Proposed.', 'artifacts': {'response': json.dumps(proposal)}}).encode('utf-8'))
    sha = hashlib.sha256(result.read_bytes()).hexdigest()
    checked = retrospectives.check(options['destination'], result, result_sha256=sha)
    before = skill_assets.versions(state, 'demo')
    target = tmp_path / 'export' / baseline['name']
    exported = retrospectives.export(options['destination'], result, target, result_sha256=sha,
                                     candidate_digest=checked['candidate_digest'], project_id='demo', input_digest=prepared['digest'])
    assert skill_assets.digest_tree(target)[0] == checked['candidate_digest']
    for name, file in proposal['candidate']['files'].items():
        assert (target / name).read_bytes() == file['text'].encode('utf-8')
    assert exported['result_sha256'] == sha and exported['input_digest'] == prepared['digest']
    assert exported['quality_evaluated'] is exported['adoption_authorized'] is exported['origin_authenticated'] is False
    assert skill_assets.versions(state, 'demo') == before
    imported = skill_assets.import_bundle(state, 'demo', target, 'Explicitly imported retrospective proposal')
    assert imported['digest'] == checked['candidate_digest'] and imported['parent'] == baseline['digest']
    assert skill_assets.versions(state, 'demo')['active'] == before['active']
    assert workflows.inspect_input(options['destination'])['digest'] == prepared['digest']
    assert not list(target.parent.glob('.retrospective-skill-*'))


@pytest.mark.parametrize(('case', 'reason'), [
    ('selection', 'explicitly selected digest'), ('null', 'no Skill candidate'),
    ('existing', 'new retrospective export directory'), ('input', 'frozen input directory'),
])
def test_retrospective_export_rejects_before_partial_output_or_changing_existing_files(retrospective_case, tmp_path, capsys, case, reason):
    import hashlib

    import ergora.definitions.workflows as workflows
    import ergora.improvement.retrospectives as retrospectives
    import ergora.interfaces.cli as cli

    state, packet, source, baseline, options = retrospective_case
    prepared = retrospectives.prepare(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result = tmp_path / 'result.json'
    proposal = retrospective_result(options['destination'], result)
    if case == 'null':
        proposal['candidate'] = None
        result.write_bytes(json.dumps({'summary': 'No change.', 'artifacts': {'response': json.dumps(proposal)}}).encode('utf-8'))
    checked = retrospectives.check(options['destination'], result)
    target = (options['destination'] if case == 'input' else tmp_path / 'export') / baseline['name']
    if case == 'existing':
        target.mkdir(parents=True)
        (target / 'sentinel').write_bytes(b'Keep existing bytes.')
    digest = checked['candidate_digest'] if case not in ('selection', 'null') else '0' * 64
    unused = tmp_path / 'unused-state'
    assert cli.main(['--home', str(unused), 'run', 'retrospective', 'export', str(options['destination']), str(result), str(target),
        '--result-sha256', hashlib.sha256(result.read_bytes()).hexdigest(), '--candidate-digest', digest]) == 2
    captured = capsys.readouterr()
    assert captured.out == '' and reason in captured.err and not unused.exists()
    if case == 'existing':
        assert list(target.iterdir()) == [target / 'sentinel'] and (target / 'sentinel').read_bytes() == b'Keep existing bytes.'
    else:
        assert not target.exists()
    assert workflows.inspect_input(options['destination'])['digest'] == prepared['digest']
    assert not list(target.parent.glob('.retrospective-skill-*'))


def _install_observer_workflow(state, tmp_path, variant):
    import hashlib

    from fixtures import workflow_support as ws

    from ergora.definitions import agents, workflows

    if variant == "benchmark":
        from fixtures.autopilot_support import install_benchmark

        return install_benchmark(state, tmp_path, expose_plan=True), {}
    if variant == "template-forge":
        return workflows.install_preset(state, "template-forge")["root"], {}

    def agent(name, role):
        source = tmp_path / name
        source.mkdir()
        (source / "role.md").write_bytes(name.encode())
        (source / "agent.json").write_text(json.dumps({"schema_version": 1, "id": name, "version": "1.0.0",
            "description": "Replay fixture", "roles": [role], "specialties": ["review"],
            "backend": {"tool": "codex"}, "resources": [{"id": name, "kind": "instructions", "path": "role.md",
                "sha256": hashlib.sha256(name.encode()).hexdigest()}]}))
        return ws.ref(agents.import_bundle(state, source), "agent")

    producer = {**ws.leaf("produce", agent("producer", "implementer")), "role": "implementer"}
    optional = {**producer, "id": "explain"}
    with_optional = variant == "remove"
    review = ws.leaf("review", agent("assessor", "reviewer"))
    review.update(depends_on=["produce", *(["explain"] if with_optional else [])],
                  inputs={"task": {"node": "produce", "output": "result"}})
    if variant == "advisory":
        review["review_requirement"] = "advisory"
    connected = variant in {"add", "remove"}
    consumers = ["review"]
    ports = {}
    nodes = [producer, review]
    if connected:
        optional.update(ref=agent("explainer", "implementer"), depends_on=["produce"],
                        inputs={"task": {"node": "produce", "output": "result"}})
        consume = {**producer, "id": "consume", "depends_on": ["produce", *(["explain"] if with_optional else [])],
                   "inputs": {"task": {"node": "explain" if with_optional else "produce", "output": "result"}}}
        review.update(depends_on=["consume"], inputs={"task": {"node": "consume", "output": "result"}})
        nodes = [producer, *([optional] if with_optional else []), consume, review]
        consumers, ports = ["consume"], {"consume": "task"}
    if variant == "single-leaf":
        nodes = [producer]
    doc = ws.definition("summarize", nodes)
    if variant == "job":
        doc["inputs"].append("request")
        doc["permissions"]["shell"] = True
        tool = {"id": "benchmark", "operation": "tool", "capability": "job.local",
                "depends_on": [], "inputs": {"request": {"input": "request"}}}
        join = {"id": "measured", "join": "all", "depends_on": ["benchmark"]}
        probe = {**producer, "id": "probe", "depends_on": ["measured"]}
        producer.update(depends_on=["probe"], inputs={"task": {"node": "probe", "output": "result"}})
        doc["nodes"] = [tool, join, probe, producer, review]
    doc["outputs"]["answer"] = {"node": "produce", "output": "result"}
    instructions = "Keep answer.\nRedundant rule.\n"
    if variant == "paired":
        instructions = "## Evidence\r\nUse the old rule.\r\n## Scope\r\nPreserve valid inputs.\r\n"
    source = ws.write_bundle(tmp_path / "bundle", doc, instructions)
    if variant in ("skill-sections", "ambiguous"):
        from ergora.storage.assets import digest_tree

        folder = source / "guide"
        folder.mkdir()
        text = ("\ufeff---\r\nname: guide\r\ndescription: Read evidence.\r\n---\r\n"
                "Read the packet.\r\n## Étape\r\n```md\r\n## Example\r\n```\r\n## Control\r\nKeep it.")
        if variant == "ambiguous":
            text += "\r\n## Étape\r\nAgain."
        (folder / "SKILL.md").write_bytes(text.encode())
        doc["resources"].append({"id": "guide", "kind": "skill", "path": "guide", "digest": digest_tree(folder)[0]})
        (source / "workflow.json").write_text(json.dumps(doc))
    return ws.ref(workflows.import_bundle(state, source), "workflow"), {
        "explain": {"node": optional, "consumers": consumers, "ports": ports}}


_REPLAY_IDENTITY = {"model_revision": "fixed-test-revision", "reasoning_mode": "fixed", "effort": "high"}


@pytest.fixture
def observer_run(tmp_path, monkeypatch, request, supported_headless_preflight):
    import hashlib

    from ergora.agents.attempts import invocation
    from ergora.agents.backend_adapters import registry as agent_backends
    from ergora.autopilot.coordination import engine
    from ergora.definitions import workflows
    from ergora.interfaces import cli

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    variant = getattr(request, "param", None)
    if variant == "template-forge":
        request.getfixturevalue("source_task_mcp")
    init_git_repo(repo, {"model.py": "value = 1\n"}, message="init")
    projects.create(state, "demo", repo)
    installed, optional_nodes = _install_observer_workflow(state, tmp_path, variant)
    selected_benchmark = variant == "benchmark"
    has_job = variant == "job"
    result = {"summary": "verified", "artifacts": {"response": "valid"}, "decision": "approve"}

    def native(binding, role, prompt, cwd, output, *args, **kwargs):
        output.mkdir()
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        body = result.copy()
        if role != "reviewer":
            body.pop("decision")
        if selected_benchmark:
            response: dict = {"candidate": "c" * 64}
            if role == "reviewer":
                response["metrics"] = {"rate": 42}
            body["artifacts"] = {"response": json.dumps(response)}
        raw = json.dumps(body).encode()
        (output / "result.json").write_bytes(raw)
        tool_steps = []
        if isinstance(kwargs.get("task_mcp"), dict):
            from fixtures.autopilot_support import workspace_reply

            request = SimpleNamespace(cwd=cwd, role=role, mode=kwargs["mode"], task_mcp=kwargs["task_mcp"])
            command, data = workspace_reply(request, body, read=role == "reviewer")
            stream = subprocess.check_output(command, input=data, text=True)
            tool_steps = [row for row in map(json.loads, stream.splitlines()) if row["event"] == "step_update"]
        if binding.get("tool") == "antigravity-cli":
            cid = f"conv-{role}"
            events = [
                {"event": "init", "conversation_id": cid, "init": {"model": binding.get("model", "gemini-4-neon-xhigh")}},
                *tool_steps,
                {"event": "result", "conversation_id": cid, "result": {
                    "conversation_id": cid, "status": "SUCCESS", "num_turns": 1,
                    "model": binding.get("model", "gemini-4-neon-xhigh"),
                    "usage": {"input_tokens": 9000, "cache_read_tokens": 0, "output_tokens": 1000, "total_tokens": 10000},
                }},
            ]
            (output / "stdout.txt").write_bytes(b"".join(json.dumps(e).encode() + b"\n" for e in events))
        else:
            event = {"type": "turn.completed", "usage": {"input_tokens": 9000, "output_tokens": 1000}}
            (output / "stdout.txt").write_bytes(json.dumps(event).encode() + b"\n")
        return invocation.record_telemetry(
            {"status": "succeeded", "result_sha256": hashlib.sha256(raw).hexdigest()},
            output,
            agent_backends.for_binding(binding),
        )

    monkeypatch.setattr(invocation, "invoke", native)
    # Simulate a long completed production task with a deterministic advancing clock,
    # independent of host OS timer resolution or replay speed.
    monkeypatch.setattr(run_admission, "preflight_graph_leaf", lambda *a, **k: None)
    config = {"project": "demo", "workflow": installed["id"], "goal": "Return JSON", "auto_accept": True}
    options = engine.StartOptions(clock=itertools.count(1_000_000.0, 20.0).__next__)
    if has_job:
        config["inputs"] = {"extra": {"request": {"command": [sys.executable, "-c", "print(42)"], "timeout_seconds": 10}}}
        options = engine.StartOptions(allowed_tools=("job.local",), clock=itertools.count(1_000_000.0, 20.0).__next__)
    if selected_benchmark:
        driver = repo / "measure.py"
        driver.write_text('import json, sys\nprint(json.dumps({"parameters": json.loads(sys.argv[-1]), '
                          '"disposition": "measured", "quality_passed": True, "paired_samples": [[41,42]], '
                          '"window_sha256": "a"*64}))\n')
        job_request = {"command": [sys.executable, str(driver)], "timeout_seconds": 10}
        grant = {"capability": "job.local", "request": job_request, "driver_arg": 1,
                 "driver_sha256": hashlib.sha256(driver.read_bytes()).hexdigest(), "seed": "c" * 64,
                 "candidates": ["c" * 64], "baseline": "b" * 64, "workload": "a" * 64, "oracle": "d" * 64,
                 "unit": "samples", "constraints": {"devices": "one"}}
        config.update(routing={"backend": "codex", "model": "gpt-6.2-sol", "effort": "max",
                               "allow_provider_switch": True, "backend_reason": "Offline replay fixture"},
                      loop={"benchmark": grant, "metric": "rate", "comparison": "at_least", "target": 42,
                            "feedback_node": "root/review"})
        options = engine.StartOptions(allowed_tools=("job.local",), clock=itertools.count(1_000_000.0, 20.0).__next__)
    if variant == "template-forge":
        config["workspace_dir"] = str(repo)
        host = request.getfixturevalue("forge_host")
        options = engine.StartOptions(clock=options.clock, acceptance_command=host.command, counterfactual_provider=host)
        run = engine.start_run(state, raw_config=config, options=options)
    else:
        config["mode"] = "text-only"
        run = engine.start_run(state, raw_config=config, options=options)
    if run["status"] == "awaiting_acceptance":
        run = engine.decide_run(state, run["run_id"], "approve",
                                options=engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]))
    assert run["status"] == "completed", run.get("stop_reason")
    suite = tmp_path / "suite.json"
    # Independent approval is a required control. Prove the objective on the actual producer port.
    answer = {"artifacts": {"response": "design retained 42" if has_job else "valid"}}
    spec = {"format": "workflow-replay", "workflow": installed["id"], "editable_text": ["instructions.md"],
            "optional_nodes": optional_nodes, **_REPLAY_IDENTITY,
            "evaluator_sha256": hashlib.sha256(Path(evaluation.__file__).read_bytes()).hexdigest(),
            "replay_endpoint": "https://replay.invalid/model", "max_leaf_tokens": 100, "score_tolerance": 0, "latency_tolerance_seconds": 30,
            "cases": [{"id": s, "lineage": s, "split": s, "input": {"repo": s, "task": s},
                       "required": {"result": result}, "quality": {"answer": answer}}
                      for s in ("train", "validation", "holdout")]}
    digest = installed["digest"]
    if selected_benchmark:
        manifest = state.root / "autopilot" / "runs" / run["run_id"] / "manifest"
        root = workflows.inspect_manifest(manifest)["manifest"]["root"]
        assert root == installed
        digest, spec["workflow"] = root["digest"], root["id"]
    if has_job or selected_benchmark:
        port = {"benchmark-request": config["loop"]["benchmark"]["request"]} if selected_benchmark else config["inputs"]["extra"]
        for case in spec["cases"]:
            case["input"]["ports"] = {"task": case["id"], **port}
            case["tool_receipts"] = {"root/benchmark": run["node_states"]["root/benchmark"]["last_run_id"]}
    suite.write_bytes(json.dumps(spec).encode())
    return state, run, digest, suite, cli


def _patch_inference_connection(monkeypatch, cli, send):
    """Keep the CLI's HTTPS framing and JSON parsing, with no network traffic."""
    from io import BytesIO

    class Connection:
        def __init__(self, url, *, timeout):
            assert timeout > 0 and url.scheme == "https"
            self.url = url
            self.sock = None

        def connect(self):
            self.sock = SimpleNamespace(shutdown=lambda how: None)

        def request(self, method, path, payload, headers):
            assert self.sock is not None and method == "POST" and path == self.url.path
            assert headers == {"Content-Type": "application/json"}
            data = json.loads(payload)
            host = "observer.invalid" if data["operation"] == "observe" else "replay.invalid"
            assert self.url.hostname == host
            reply = send(f"https://{host}{path}", data)
            if data["operation"] == "replay-leaf":
                reply = {**_REPLAY_IDENTITY, **reply}
            self.body = BytesIO(json.dumps(reply, allow_nan=False).encode())

        def getresponse(self):
            return SimpleNamespace(status=200, read=self.body.read)

        def close(self):
            self.sock = None

    monkeypatch.setattr(cli, "direct_https", Connection)


def _ratchet_inference(run, digest, change, seen):
    def send(data):
        if data["operation"] == "observe":
            assert data["snapshot"] == digest
            assert not {"suite", "cases"} & data.keys()
            assert data["files"] and any(e["event"] == "run_completed" for e in data["telemetry"]["events"])
            patch = {"path": "instructions.md", "before": "Redundant rule.", "after": ""}
            if change in {"add", "remove"}:
                patch = {"operation": change, "optional_node": "explain"}
            elif change == "format":
                patch["after"] = "Redundant rule!"
            elif change == "quality":
                patch["after"] = "Use the correct answer."
            elif change == "break":
                patch["after"] = "Drop holdout."
            elif change == "verifier":
                patch["path"] = "suite.json"
            response = {"run": run["run_id"], "snapshot": digest, "patch": patch}
            if change == "self":
                response["approve"] = True
        else:
            path, prompt = data["instance"], data["prompt"]
            seen.append(path)
            if path == "root/review":
                assert "produced-value" in prompt
                response = {"summary": "verified", "artifacts": {"response": "valid"}, "decision": "approve"}
                if "malformed-value" in prompt:
                    response["decision"] = "request-changes"
            else:
                malformed = "Drop holdout." in prompt and '"holdout"' in prompt
                response = {"summary": "produced-value", "artifacts": {"response": "malformed-value" if malformed else "valid"}}
                if "Use the correct answer." in prompt:
                    response["artifacts"]["response"] = "correct answer"
        meter = _REPLAY_IDENTITY if data["operation"] == "replay-leaf" else {}
        return {**meter, "response": response, "tokens": data["max_total_tokens"] if change == "over-budget" and seen else 10}

    return send


def _interrupt_ledger_append(monkeypatch):
    # Interrupt the real append after publication and a prefix of the terminal record.
    original_open = Path.open
    def interrupt_append(path, mode="r", *args, **kwargs):
        stream = original_open(path, mode, *args, **kwargs)
        if path.name == "observer-results.jsonl" and mode == "a+b":
            write = stream.write
            def partial(data):
                write(data[:15])
                raise OSError("Lost acknowledgement during ledger append")
            stream.write = partial
        return stream
    monkeypatch.setattr(Path, "open", interrupt_append)


def _check_interrupted_append(monkeypatch, state, verify, seen):
    with monkeypatch.context() as fault:
        _interrupt_ledger_append(fault)
        with pytest.raises(OSError, match="Lost acknowledgement"):
            verify()
    assert seen.count("root/review") == 6
    ledger, = state.root.rglob("observer-results.jsonl")
    partial_row = ledger.read_bytes()
    with pytest.raises(ValueError, match="conflict"):
        verify(expected="f" * 64)
    assert ledger.read_bytes() == partial_row


def _check_selected_workflow_history(state, suite, ledger, decided):
    from ergora.autopilot.coordination import engine, observer_input
    from ergora.definitions import workflows
    from ergora.improvement import rsi_policy

    next_run = engine.start_run(state, raw_config={"project": "demo", "workflow": decided["workflow"],
        "workflow_version": decided["version"], "goal": "Use selected revision", "auto_accept": True, "mode": "text-only"},
        options=engine.StartOptions(clock=itertools.count(1_000_000.0, 20.0).__next__))
    assert next_run["status"] == "completed"

    def keep(request):
        assert request["snapshot"] == decided["selected_digest"] and request["history"] == [decided]
        request["history"].clear()
        return {"tokens": 1, "response": {"run": request["run"], "snapshot": request["snapshot"], "patch": None}}
    second = rsi_policy.observe(state, "demo", next_run["run_id"], decided["selected_digest"], suite,
                                wall_share=1, cost_share=.5, read=observer_input.read, send=keep)
    assert [json.loads(line) for line in ledger.read_bytes().splitlines()] == [decided, second]
    assert second["reason"] == "Observer proposed no change"
    installed = workflows.library(state.root)
    selected = installed.get(decided["workflow"], decided["version"])
    newer = {**selected["definition"], "version": "2.0.0"}
    current = installed.revise(decided["workflow"], decided["version"], decided["selected_digest"], newer, publish=True)
    old_run = engine.start_run(state, raw_config={"project": "demo", "workflow": decided["workflow"],
        "workflow_version": decided["version"], "goal": "Check the previously selected revision", "auto_accept": True, "mode": "text-only"},
        options=engine.StartOptions(clock=itertools.count(1_000_000.0, 20.0).__next__))
    stale = rsi_policy.observe(state, "demo", old_run["run_id"], decided["selected_digest"], suite,
                               wall_share=1, cost_share=.5, read=observer_input.read, send=keep)
    assert stale["selected_digest"] == current["digest"] and stale["reason"] == "Stale selected workflow head"


@pytest.mark.parametrize(("observer_run", "change", "verdict"), [
    ("remove", "remove", "promote"), (None, "delete", "promote"), ("add", "add", "no-change"),
    (None, "format", "no-change"), (None, "break", "no-change"), ("advisory", "delete", "no-change"),
    (None, "stale", "no-change"), (None, "verifier", "no-change"), (None, "self", "no-change"),
    (None, "empty", "no-change"), (None, "changed-suite", "no-change"), (None, "over-budget", "no-change"),
    (None, "changed-telemetry", "no-change"), (None, "interrupted-append", "promote"),
    (None, "quality", "promote"), (None, "new-version", "no-change"),
], indirect=["observer_run"])
def test_observer_workflow_ratchet(observer_run, change, verdict, monkeypatch):
    from ergora.agents.workflows import replay
    from ergora.autopilot.coordination import observer_input
    from ergora.improvement import rsi_policy

    state, run, digest, suite, _ = observer_run
    spec = json.loads(suite.read_bytes())
    incumbent = digest
    if change == "quality":
        for case in spec["cases"]:
            case["quality"] = {"answer": {"summary": "produced-value", "artifacts": {"response": "correct answer"}}}
        suite.write_bytes(json.dumps(spec).encode())
    if change == "over-budget":
        spec["max_leaf_tokens"] = 10
        suite.write_bytes(json.dumps(spec).encode())
    if change == "empty":
        spec["cases"] = []
        suite.write_bytes(json.dumps(spec).encode())
    original_suite = suite.read_bytes()
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]

    def originals():
        return {p.relative_to(run_dir): p.read_bytes() for p in run_dir.rglob("*") if p.is_file()}

    unchanged = originals()
    seen = []
    send = _ratchet_inference(run, digest, change, seen)

    def replay_case(manifest, case, directory, budget, limits):
        assert limits["endpoint"] == spec["replay_endpoint"]
        return replay.run_case(manifest, case, directory, replay.ReplayRequest(budget, limits), send=send)

    observed = rsi_policy.observe(
        state, "demo", run["run_id"], digest, suite, wall_share=1,
        cost_share=.001 if change == "over-budget" else .5, read=observer_input.read, send=send,
    )
    if "verdict" in observed:
        if change == "delete":
            assert "independent required reviewer" in observed["reason"]
        else:
            assert change in {"empty", "self", "verifier"}, observed
        decided = observed
    else:
        if change == "new-version":
            from ergora.definitions import workflows
            library = workflows.library(state.root)
            updated = {**library.get("summarize", "1.0.0")["definition"], "version": "1.1.0"}
            incumbent = library.revise("summarize", "1.0.0", digest, updated, publish=True)["digest"]
        if change == "changed-suite":
            suite.write_bytes(original_suite + b"\n")
            original_suite = suite.read_bytes()
        def verify(source=suite, expected="f" * 64 if change == "stale" else digest):
            return rsi_policy.verify(state, "demo", observed["proposal"], source, expected,
                                     read=observer_input.read, replay=replay_case)

        if change == "changed-telemetry":
            events = persistence.events(run_dir)
            events[0]["details"]["diagnostics"].append({"message": "Different observation"})
            persistence.replace_events(run_dir, events)
            unchanged = originals()
        if change == "interrupted-append":
            _check_interrupted_append(monkeypatch, state, verify, seen)
        decided = verify()
        ledger, = state.root.rglob("observer-results.jsonl")
        settled = ledger.read_bytes()
        assert verify() == decided
        assert ledger.read_bytes() == settled
        if change in {"delete", "stale", "changed-suite"}:
            other_suite = suite.with_name("other-suite.json")
            other_suite.write_bytes(original_suite.removesuffix(b"\n") if change == "changed-suite" else original_suite + b"\n")
            other_best = decided["selected_digest"] if change != "changed-suite" else "f" * 64
            for conflict in ({"source": other_suite}, {"expected": other_best}):
                with pytest.raises(ValueError, match="conflict"):
                    verify(**conflict)
                assert ledger.read_bytes() == settled
    assert decided["verdict"] == verdict, decided
    assert suite.read_bytes() == original_suite and originals() == unchanged
    if verdict == "promote":
        assert decided["selected_digest"] != digest
        assert decided["baseline_replay"] and decided["candidate_replay"]
        if change == "quality":
            assert decided["deltas"]["score"] == 1
        else:
            assert decided["deltas"]["prompt_bytes"] < 0
        assert seen.count("root/review") == 6
    else:
        assert decided["selected_digest"] == incumbent
        if change == "break":
            failed = json.loads((ledger.parent / decided["candidate_replay"]["path"]).read_bytes())
            assert any(case["id"] == "holdout" and case["reason"] for case in failed["cases"])
        if change == "changed-telemetry":
            assert not seen and "telemetry changed" in decided["reason"]
        if change == "over-budget":
            assert len(seen) == 1 and "cap" in decided["reason"]
    ledger, = state.root.rglob("observer-results.jsonl")
    assert [json.loads(line) for line in ledger.read_bytes().splitlines()] == [decided]
    if change == "delete" and verdict == "promote":
        _check_selected_workflow_history(state, suite, ledger, decided)


@pytest.mark.parametrize("interrupted", [False, True], ids=["stale", "interrupted-append"])
def test_observer_cli_verify_retries_and_conflicts(observer_run, interrupted, monkeypatch, capsys):
    state, run, digest, suite, cli = observer_run
    seen = []
    send = _ratchet_inference(run, digest, "delete", seen)
    _patch_inference_connection(monkeypatch, cli, lambda url, data: send(data))
    args = ["--home", str(state.root), "run", "retrospective"]
    assert cli.main([*args, "observe", "demo", "--run", run["run_id"], "--snapshot", digest, "--suite", str(suite),
                     "--endpoint", "https://observer.invalid/model", "--wall-share", "1", "--cost-share", "0.5"]) == 0
    proposal = json.loads(capsys.readouterr().out)["proposal"]
    stale = "f" * 64
    expected, conflict = (digest, stale) if interrupted else (stale, digest)

    def verify(best):
        return cli.main([*args, "verify", "demo", "--proposal", proposal, "--suite", str(suite), "--expected-best", best])

    def reject_conflict(ledger, before):
        assert verify(conflict) != 0
        assert "conflict" in capsys.readouterr().err.lower()
        assert ledger.read_bytes() == before

    if interrupted:
        with monkeypatch.context() as fault:
            _interrupt_ledger_append(fault)
            assert verify(expected) != 0
            assert "Lost acknowledgement" in capsys.readouterr().err
        assert seen.count("root/review") == 6
        ledger, = state.root.rglob("observer-results.jsonl")
        partial = ledger.read_bytes()
        assert len(partial) == 15
        reject_conflict(ledger, partial)

    assert verify(expected) == 0
    decided = json.loads(capsys.readouterr().out)
    assert decided["verdict"] == ("promote" if interrupted else "no-change")
    if not interrupted:
        assert "Stale expected incumbent" in decided["reason"]
        assert decided["selected_digest"] == digest
    ledger, = state.root.rglob("observer-results.jsonl")
    settled = ledger.read_bytes()
    assert [json.loads(line) for line in settled.splitlines()] == [decided]
    assert verify(expected) == 0
    assert json.loads(capsys.readouterr().out) == decided
    assert ledger.read_bytes() == settled
    reject_conflict(ledger, settled)
    assert seen.count("root/review") == (6 if interrupted else 0)


@pytest.mark.parametrize("observer_run", ["single-leaf"], indirect=True)
def test_observe_single_leaf_spends_no_requests(observer_run):
    from unittest.mock import Mock

    from ergora.autopilot.coordination import observer_input
    from ergora.improvement import rsi_policy

    state, run, digest, suite, _ = observer_run
    send = Mock(side_effect=AssertionError("Ineligible workflow contacted the observer"))
    result = rsi_policy.observe(state, "demo", run["run_id"], digest, suite, wall_share=1, cost_share=1,
                                read=observer_input.read, send=send)
    assert result["verdict"] == "no-change"
    assert "independent required reviewer" in result["reason"]
    send.assert_not_called()


@pytest.mark.parametrize("damage", ["terminal", "truncated", "excerpt", "receipt", "cost", "timing"])
def test_incomplete_original_telemetry_never_dispatches(observer_run, damage, monkeypatch):
    from ergora.autopilot.coordination import observer_input
    from ergora.autopilot.state import _store
    from ergora.improvement import rsi_policy

    state, run, digest, suite, _ = observer_run
    source = state.root / "autopilot" / "runs" / run["run_id"]
    events = persistence.events(source)
    if damage == "terminal":
        persistence.replace_events(source, events[:-1])
    elif damage == "truncated":
        events[1]["details"]["_truncated"] = True
        persistence.replace_events(source, events)
    elif damage == "excerpt":
        persistence.replace_events(source, events[-2:])
    elif damage == "timing":
        event = next(row for row in events if row["event"] == "leaf_completed")
        event["details"].pop("elapsed_seconds")
        persistence.replace_events(source, events)
    else:
        leaf = state.root / "runs" / next(iter(run["node_states"].values()))["last_run_id"]
        if damage == "receipt":
            (leaf / "result.json").unlink()
        else:
            (leaf / "stdout.txt").write_bytes(b'{"type":"turn.completed"}\n')

    def original_bytes():
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for folder in (source, state.root / "runs")
                for p in folder.rglob("*") if p.is_file()}

    before, benchmark = original_bytes(), suite.read_bytes()
    monkeypatch.setattr(_store, "state_lock", lambda *_: pytest.fail("Observation acquired the run lock"))
    result = rsi_policy.observe(state, "demo", run["run_id"], digest, suite, wall_share=1, cost_share=1,
                                    read=observer_input.read, send=lambda *_: pytest.fail("Observer dispatched"))
    assert result["verdict"] == "no-change" and result["reason"]
    assert original_bytes() == before and suite.read_bytes() == benchmark


def test_lost_observer_reply_cannot_be_dispatched_again(observer_run):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from ergora.autopilot.coordination import observer_input
    from ergora.improvement import rsi_policy

    state, run, digest, suite, _ = observer_run
    calls = []
    entered, retrying = Event(), Event()
    def lose_reply(data):
        calls.append(data["run"])
        entered.set()
        assert retrying.wait(10)
        raise ConnectionError("Observer reply lost")

    def observe():
        return rsi_policy.observe(state, "demo", run["run_id"], digest, suite, wall_share=1, cost_share=1,
                                      read=observer_input.read, send=lose_reply)

    def retry():
        assert entered.wait(10)
        retrying.set()
        return observe()

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.submit(observe), workers.submit(retry)
        receipt = first.result()
        assert second.result() == observe() == receipt
    assert calls == [run["run_id"]] and receipt["verdict"] == "no-change" and "lost" in receipt["reason"]
    ledger, = state.root.rglob("observer-results.jsonl")
    assert len(ledger.read_bytes().splitlines()) == 1


@pytest.mark.parametrize("observer_run", ["job"], indirect=True)
def test_observer_reopens_original_job_without_provider_access(observer_run):
    from ergora.autopilot.coordination import observer_input

    state, run, digest, _, _ = observer_run
    telemetry = observer_input.read(state, "demo", run["run_id"], digest)
    job_id = run["node_states"]["root/benchmark"]["last_run_id"]
    assert telemetry["attempts"][job_id]["resources"]["terminal"]["status"] == "succeeded"
    assert telemetry["tokens"] is None  # The job has no independently metered cost receipt.
    (state.root / "graph-jobs" / job_id / "handle.json").unlink()
    with pytest.raises((ValueError, OSError), match="handle"):
        observer_input.read(state, "demo", run["run_id"], digest)


@pytest.mark.parametrize(("observer_run", "change"), [
    ("job", "simplify"), ("benchmark", "selected"), ("job", "tool"), ("job", "grant"),
    ("job", "missing"), ("job", "foreign"), ("job", "command"),
], indirect=["observer_run"])
def test_benchmark_observer_replays_only_pinned_tool_output(observer_run, change, monkeypatch, capsys):
    from ergora.agents.tools import job_tool
    from ergora.agents.workflows import graph_execution

    state, run, digest, suite, cli = observer_run
    spec = json.loads(suite.read_bytes())
    if change == "missing":
        del spec["cases"][-1]["tool_receipts"]
    elif change == "foreign":
        spec["cases"][0]["tool_receipts"]["root/benchmark"] = run["node_states"]["root/review"]["last_run_id"]
    elif change == "command":
        spec["cases"][0]["input"]["ports"]["request"]["command"] = ["different"]
    elif change == "tool":
        # Even an explicitly listed tool cannot become an editable optional node.
        spec["optional_nodes"]["benchmark"] = {"node": {"id": "benchmark", "operation": "tool",
                                                       "capability": "job.local"}, "consumers": ["probe"]}
    suite.write_text(json.dumps(spec))
    attempt = run["node_states"]["root/benchmark"]["last_run_id"]
    output = json.loads((state.root / "graph-jobs" / attempt / "output.json").read_bytes())
    if change != "selected":
        assert output["artifacts"]["stdout.txt"]["text"].replace("\r\n", "\n") == "42\n"
    calls = []
    def send(endpoint, data):
        if data["operation"] == "observe":
            assert "tool_receipts" not in data and "cases" not in data
            patch = {"path": "instructions.md", "before": "Redundant rule.", "after": ""}
            if change == "tool":
                patch = {"operation": "remove", "optional_node": "benchmark"}
            elif change == "grant":
                patch = {"path": "workflow.json", "before": '"shell": true', "after": '"shell": false'}
            response = {"run": run["run_id"], "snapshot": digest, "patch": patch}
        else:
            path, prompt = data["instance"], data["prompt"]
            calls.append(path)
            if change == "selected":
                assert output["handle"]["uid"] in prompt and "paired_samples" in prompt
                response = {"summary": "verified", "artifacts": {"response": "valid"}}
                if path == "root/review":
                    response["decision"] = "approve"
            elif path == "root/probe":
                assert output["handle"]["uid"] in prompt and "42" in prompt
                response = {"summary": "Measured", "artifacts": {"response": "probe read 42"}}
            elif path == "root/produce":
                assert "probe read 42" in prompt
                response = {"summary": "Designed", "artifacts": {"response": "design retained 42"}}
            else:
                assert path == "root/review" and "design retained 42" in prompt
                response = {"summary": "verified", "artifacts": {"response": "valid"}, "decision": "approve"}
        return {"response": response, "tokens": 10}

    def no_job(*args, **kwargs):
        pytest.fail("Observer or replay attempted live job dispatch")
    monkeypatch.setattr(graph_execution._GraphRun, "reserve_tool", no_job)
    monkeypatch.setattr(job_tool, "get_job_runner", no_job)
    _patch_inference_connection(monkeypatch, cli, send)
    args = ["--home", str(state.root), "run", "retrospective"]
    assert cli.main([*args, "observe", "demo", "--run", run["run_id"], "--snapshot", digest, "--suite", str(suite),
                     "--endpoint", "https://observer.invalid/model", "--wall-share", "1", "--cost-share", "0.5"]) == 0
    observed = json.loads(capsys.readouterr().out)
    if change in {"tool", "grant"}:
        assert observed["verdict"] == "no-change" and observed["selected_digest"] == digest
        assert observed["proposal"] is None and not calls
        return
    assert observed.get("proposal"), observed
    assert cli.main([*args, "verify", "demo", "--proposal", observed["proposal"], "--suite", str(suite),
                     "--expected-best", digest]) == 0
    decided = json.loads(capsys.readouterr().out)
    if change in {"simplify", "selected"}:
        assert decided["verdict"] == "promote", decided
        assert decided["deltas"]["prompt_bytes"] < 0 and decided["deltas"]["cost"] == decided["deltas"]["score"] == 0
        agents = [leaf["path"] for leaf in run["leaves"] if "capability" not in leaf]
        assert sorted(calls) == sorted(agents * 6)
        ledger, = state.root.rglob("observer-results.jsonl")
        if change == "selected":
            from ergora.autopilot.coordination import observer_input
            from ergora.definitions import workflows

            selected = workflows.inspect_manifest(ledger.parent / decided["replay_selection"]["path"])
            assert selected["digest"] == decided["replay_selection"]["sha256"]
            assert selected["manifest"]["root"]["digest"] == decided["selected_digest"]
            assert workflows.library(state.root).lookup(decided["workflow"], decided["version"]) is None
            (state.root / "autopilot" / "runs" / run["run_id"] / "benchmark" / "round-1.json").unlink()
            with pytest.raises((ValueError, OSError), match="round"):
                observer_input.read(state, "demo", run["run_id"], digest)
            Path(selected["path"]).rename(ledger.parent / "removed-selection")
            assert cli.main([*args, "verify", "demo", "--proposal", observed["proposal"], "--suite", str(suite),
                             "--expected-best", digest]) != 0
        for key in ("baseline_replay", "candidate_replay"):
            result = json.loads((ledger.parent / decided[key]["path"]).read_bytes())
            assert all(row["nodes"] == len(agents) + 1 and row["score"] == 1 and row["cost"] == 10 * len(agents) for row in result["cases"])
    else:
        assert decided["verdict"] == "no-change" and decided["selected_digest"] == digest
        assert "tool" in decided["reason"] and not calls


@pytest.mark.parametrize("name,terms", [
    ("ergora-root-cause-diagnosis", ("caller", "probe", "matched control", "receipt", "unresolved", "untested remedy")),
    ("ergora-design-rfc-review", ("real caller", "failure path", "rollback", "accept, revise or defer")),
    ("ergora-mr-compaction", ("GREEN(H0)", "GREEN(candidate)", "independent oracle", "negative tests")),
])
def test_lightweight_shared_skill(name, terms):
    from importlib.resources import files

    directory = Path(str(files("ergora") / "data" / "presets" / "skills" / name))
    skill, = directory.iterdir()
    assert skill.name == "SKILL.md" and not skill.is_symlink() and not skill.stat().st_mode & 0o111
    raw = skill.read_bytes()
    assert len(raw) <= 2048
    text = raw.decode()
    assert skill_assets.parse_metadata(text)["name"] == name
    assert all(term in text for term in terms)


def _pair_replay_cases(spec, port, response):
    cases, pairs = [], []
    for original in spec["cases"]:
        pair = []
        for action in ("intervene", "preserve"):
            case_id = original["id"] + "-" + action
            pair.append(case_id)
            answer = {"summary": action, "artifacts": {"response": response}}
            cases.append({**original, "id": case_id, "input": {**original["input"], "task": case_id},
                          "quality": {port: answer}})
        pairs.append(pair)
    spec.update(cases=cases, pairs=pairs, model_revision="fixed-test-revision")
    return cases, pairs


@pytest.mark.skipif(sys.platform != "linux", reason="Stage-2 workspace-task-mcp requires Linux")
@pytest.mark.parametrize("observer_run", ["template-forge"], indirect=True)
def test_completed_forge_rechecks_live_host_receipts(observer_run):
    from ergora.autopilot.coordination import observer_input

    state, run, digest, _, _ = observer_run
    observer_input.read(state, "demo", run["run_id"], digest)
    failed = {**run["host_check_receipts"][-1], "status": "failed", "exit_code": 1}
    persistence.mutate_run(state, run["run_id"], lambda doc: doc["host_check_receipts"].append(failed))
    with pytest.raises(ValueError, match="Required host check template-forge.counterfactual"):
        observer_input.read(state, "demo", run["run_id"], digest)


@pytest.mark.skipif(sys.platform != "linux", reason="Stage-2 workspace-task-mcp requires Linux")
@pytest.mark.parametrize("observer_run", ["template-forge"], indirect=True)
def test_workspace_template_forge_rejects_data_only_replay(observer_run, monkeypatch, capsys):
    """Stage-2 workspace template-forge must refuse fake data-only replay outside a real workspace."""
    state, run, digest, suite, cli = observer_run
    spec = json.loads(suite.read_bytes())
    response = json.dumps({"git_head": "a" * 40, "summary": "Materialized preset"})
    cases, _ = _pair_replay_cases(spec, "proposal", response)
    suite.write_text(json.dumps(spec))

    def send(_endpoint, data):
        if data["operation"] == "observe":
            before = next(item["text"] for path, item in data["files"].items()
                          if path.endswith("/instructions.md") and digest in path)
            patch = {"path": "instructions.md", "before": before, "after": before + "\nRecord the evidence."}
            return {"response": {"run": run["run_id"], "snapshot": digest, "patch": patch}, "tokens": 10}
        return {"response": cases[0]["required"]["result"], "tokens": 10, "model_revision": data["model_revision"]}

    _patch_inference_connection(monkeypatch, cli, send)
    assert cli.main(["--home", str(state.root), "run", "retrospective", "observe", "demo",
                     "--run", run["run_id"], "--snapshot", digest, "--suite", str(suite),
                     "--endpoint", "https://observer.invalid/test", "--wall-share", "1", "--cost-share", "1"]) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["proposal"], observed
    assert cli.main(["--home", str(state.root), "run", "retrospective", "verify", "demo",
                     "--proposal", observed["proposal"], "--suite", str(suite)]) != 0
    assert not list(state.root.rglob(observed["proposal"] + "-replay"))
    assert not list(state.root.rglob("observer-results.jsonl"))


def _prepare_readonly_pair(observer_run, monkeypatch, port):
    state, run, digest, suite, cli = observer_run
    spec = json.loads(suite.read_bytes())
    response = json.dumps({"action": "reuse", "base": digest, "change": "Use the installed template.",
                           "alternative": "Keep the current wiring.", "pairs": ["fault and clean control"]})
    cases, pairs = _pair_replay_cases(spec, port, response)
    suite.write_text(json.dumps(spec))

    def send(_endpoint, data):
        assert port == "answer", "Reviewer-sourced quality reached inference"
        if data["operation"] == "observe":
            patch = {"path": "instructions.md", "before": "Redundant rule.", "after": "Clear rule."}
            return {"response": {"run": run["run_id"], "snapshot": digest, "patch": patch}, "tokens": 10}
        if data["instance"] == "root/produce":
            result = {"summary": "intervene" if "-intervene" in data["prompt"] else "preserve",
                      "artifacts": {"response": response}}
        else:
            assert data["instance"] == "root/review"
            result = cases[0]["required"]["result"]
        return {"response": result, "tokens": 10, "model_revision": data["model_revision"]}

    _patch_inference_connection(monkeypatch, cli, send)
    return pairs


def test_readonly_paired_replay_requires_producer_port(observer_run, monkeypatch, capsys):
    state, run, digest, suite, cli = observer_run
    _prepare_readonly_pair(observer_run, monkeypatch, "result")
    assert cli.main(["--home", str(state.root), "run", "retrospective", "observe", "demo",
                     "--run", run["run_id"], "--snapshot", digest, "--suite", str(suite),
                     "--endpoint", "https://observer.invalid/test", "--wall-share", "1", "--cost-share", "1"]) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["verdict"] == "no-change" and "must come from a producer" in observed["reason"]


def test_observer_cli_observe_verify_ablate(observer_run, monkeypatch, capsys):
    state, run, digest, suite, cli = observer_run
    pairs = _prepare_readonly_pair(observer_run, monkeypatch, "answer")

    def command(*argv):
        assert cli.main(["--home", str(state.root), "run", "retrospective", *argv]) == 0
        return json.loads(capsys.readouterr().out)

    observed = command("observe", "demo", "--run", run["run_id"], "--snapshot", digest, "--suite", str(suite),
                       "--endpoint", "https://observer.invalid/test", "--wall-share", "1", "--cost-share", "1")
    assert observed["proposal"], observed
    verified = command("verify", "demo", "--proposal", observed["proposal"], "--suite", str(suite),
                       "--expected-best", digest)
    ledger, = state.root.rglob("observer-results.jsonl")
    archive = verified["ablation"]
    monkeypatch.setattr(cli, "direct_https", lambda *a, **kw: pytest.fail("Offline ablation invoked inference"))
    report = command("ablate", "--suite", str(suite), "--archive", str(ledger.parent / archive["path"]),
                     "--archive-sha256", archive["sha256"])
    assert report["complete"] and report["units"]
    for label in ("baseline", "candidate"):
        arm = report["arms"][label]
        assert arm["failed"] == [] and arm["hits"] == [fault for fault, _ in pairs]
        assert arm["correct_controls"] == [control for _, control in pairs]
        assert arm["undecidable"] == [] and verified["paired"][label] == {"recall": 1, "false_alarm_rate": 0}


@pytest.mark.parametrize("observer_run,mode", [
    ("paired", "quality"), ("paired", "redundant"), ("paired", "false-alarm"),
    ("paired", "missing-meter"), ("paired", "byte-cap"), ("remove", "optional"),
    ("paired", "timing"), ("paired", "wrong-evidence"), ("paired", "last-budget"), ("remove", "broken-bypass"),
], indirect=["observer_run"])
def test_paired_trial_and_offline_readback(observer_run, mode, monkeypatch, capsys, tmp_path):
    from hashlib import sha256

    state, run, digest, suite, cli = observer_run
    spec = json.loads(suite.read_bytes())
    cases, pairs = _pair_replay_cases(spec, "answer", "keyed evidence")
    if mode == "broken-bypass":
        spec["optional_nodes"]["explain"].update(consumers=[], ports={})
    if mode == "byte-cap":
        spec["max_prompt_bytes"] = 128
    suite.write_text(json.dumps(spec))
    seen = []
    elapsed = [0.]
    if mode == "timing":
        monkeypatch.setattr(evaluation, "time", SimpleNamespace(monotonic=lambda: elapsed[0], perf_counter=lambda: elapsed[0]))
    def send(_endpoint, data):
        if data["operation"] == "observe":
            patch = {"path": "instructions.md", "before": "Use the old rule.", "after": "Check the keyed evidence."}
            if mode == "timing":
                patch["after"] = "Use the new rule."
            if mode in ("optional", "broken-bypass"):
                patch["before"] = "Redundant rule."
            return {"tokens": 10, "response": {"run": run["run_id"], "snapshot": digest, "patch": patch}}
        assert data["model_revision"] == spec["model_revision"]
        path, prompt = data["instance"], data["prompt"]
        seen.append(path)
        # Simulate a latency-only gain above the suite tolerance on both matched replays.
        elapsed[0] += 10 if "Use the old rule." in prompt else 1
        if len(seen) == 26 and mode == "missing-meter":
            return {"response": {}, "model_revision": spec["model_revision"]}
        if path == "root/review":
            result = cases[0]["required"]["result"]
        else:
            faulty = "-intervene" in prompt
            action = "intervene" if faulty and "Check the keyed evidence." in prompt else "preserve"
            if mode == "timing" and faulty and ("Use the old rule." in prompt or "Use the new rule." in prompt):
                action = "intervene"
            if mode == "false-alarm" or (mode in ("quality", "timing") and "Preserve valid inputs." not in prompt):
                action = "intervene"
            evidence = "wrong citation" if mode == "wrong-evidence" and not faulty else "keyed evidence"
            result = {"summary": action, "artifacts": {"response": evidence}}
        return {"response": result, "tokens": 10, "model_revision": data["model_revision"]}

    _patch_inference_connection(monkeypatch, cli, send)
    args = ["--home", str(state.root), "run", "retrospective"]
    def command(argv, code=0):
        status = cli.main(args + argv)
        output = capsys.readouterr()
        assert status == code, output
        return json.loads(output.out)
    observed = command(["observe", "demo", "--run", run["run_id"], "--snapshot", digest, "--suite", str(suite),
                        "--endpoint", "https://observer.invalid/test", "--wall-share", "1", "--cost-share", ".0255" if mode == "last-budget" else "1"])
    verify = ["verify", "demo", "--proposal", observed["proposal"], "--suite", str(suite)]
    row = command(verify)
    assert row["verdict"] == ("promote" if mode in ("quality", "timing") else "no-change"), row
    ledger, = state.root.rglob("observer-results.jsonl")
    assert [json.loads(line) for line in ledger.read_bytes().splitlines()] == [row]
    archive = ledger.parent / row["ablation"]["path"]
    pin = row["ablation"]["sha256"]
    def offline(*args, **kwargs):
        pytest.fail("Readback invoked an inference service or replay")
    from ergora.agents.workflows import replay

    monkeypatch.setattr(cli, "direct_https", offline)
    monkeypatch.setattr(replay, "run_case", offline)
    assert command(verify) == row
    args[1] = str(tmp_path / "unused-home")
    ablate = ["ablate", "--suite", str(suite), "--archive", str(archive), "--archive-sha256", pin]
    report = command(ablate, 1 if mode in {"missing-meter", "byte-cap", "last-budget", "broken-bypass"} else 0)
    assert evaluation.ablation_report(suite, archive, pin) == report
    assert report["eligible"] == (mode in ("quality", "timing")), report
    assert not (tmp_path / "unused-home").exists()
    if not report["complete"]:
        if mode == "last-budget":
            assert 36 < len(seen) < 48
        elif mode in ("byte-cap", "broken-bypass"):
            assert not seen
        else:
            assert len(seen) == 26
        assert "inconclusive" in {item["verdict"] for item in report["units"]}
        return
    candidate = report["arms"]["candidate"]
    assert candidate["recall"] == 1
    assert candidate["false_alarm_rate"] == (1 if mode == "false-alarm" else 0)
    repeats = 2 if mode == "timing" else 0
    assert seen.count("root/review") == (2 + len(report["units"]) + repeats) * len(cases)
    if mode == "timing":
        assert candidate["repeat"]["metrics"]["latency"] < report["arms"]["baseline"]["repeat"]["metrics"]["latency"]
    if mode == "wrong-evidence":
        assert candidate["failed"] == [pair[1] for pair in pairs] and candidate["false_alarms"] == []
    if mode == "quality":
        assert row["paired"]["candidate"] == {"recall": 1, "false_alarm_rate": 0}
        assert report["arms"]["baseline"]["recall"] == 0
        assert report["deltas"]["prompt_bytes"] > 0
        assert all(unit["verdict"] == "keep" and unit["witnesses"] for unit in report["units"])
        assert command([*ablate[:-1], "0" * 64], 1)["eligible"] is False
        index = json.loads(archive.read_bytes())
        index["source"]["manifest_sha256"] = "0" * 64
        foreign = archive.with_name("foreign.json")
        foreign.write_text(json.dumps(index))
        assert command([*ablate[:4], str(foreign), "--archive-sha256", sha256(foreign.read_bytes()).hexdigest()], 1)["eligible"] is False
        index = json.loads(archive.read_bytes())
        index["units"].pop()
        truncated = archive.with_name("truncated.json")
        truncated.write_text(json.dumps(index))
        incomplete = [*ablate[:4], str(truncated), "--archive-sha256", sha256(truncated.read_bytes()).hexdigest()]
        assert command(incomplete, 1)["eligible"] is False
        obs = archive.parent / "deletion-0" / "replay" / "0" / "observed.json"
        obs.write_text("{}")
        damaged = command(ablate, 1)
        assert damaged["units"][0]["verdict"] == "inconclusive"
    if mode in ("redundant", "optional"):
        pruned = [unit["selector"] for unit in report["units"] if unit["verdict"] == "prune"]
        assert any(s.get("section") == "Scope" or s.get("optional_node") == "explain" for s in pruned)


@pytest.mark.parametrize("observer_run", ["skill-sections", "ambiguous"], indirect=True)
def test_ablate_root_skill_sections_preserves_exact_bytes(observer_run, tmp_path, request):
    from ergora.definitions import workflows
    from ergora.improvement import retrospectives

    state, run, _, suite, _ = observer_run
    manifest = state.root / "autopilot" / "runs" / run["run_id"] / "manifest"
    spec = {**json.loads(suite.read_bytes()), "editable_text": ["guide/SKILL.md"]}
    if request.node.callspec.params["observer_run"] == "ambiguous":
        with pytest.raises(ValueError, match="unique"):
            retrospectives.ablation_units(manifest, spec)
        return
    before = workflows.inspect_manifest(manifest)
    with pytest.raises(ValueError, match="selector"):
        retrospectives.ablation_units(manifest, {**spec, "optional_nodes": {"other": spec["optional_nodes"]["explain"]}})
    units = retrospectives.ablation_units(manifest, spec)
    assert [unit["selector"]["section"] for unit in units] == [None, "Étape", "Control"]
    patch = units[1]["patch"]
    assert patch["before"] == "## Étape\r\n```md\r\n## Example\r\n```\r\n"
    deletion = retrospectives.observer_candidate(None, manifest, tmp_path / "scratch" / "assets", patch, spec)
    assert deletion["manifest"]["grant"] == before["manifest"]["grant"]
    root = deletion["manifest"]["root"]
    bundle = workflows.library(Path(deletion["path"]) / "assets").get(root["id"], root["version"])
    revised = (Path(bundle["path"]) / "guide" / "SKILL.md").read_bytes().decode()
    assert revised == ("\ufeff---\r\nname: guide\r\ndescription: Read evidence.\r\n---\r\n"
                       "Read the packet.\r\n## Control\r\nKeep it.")
    assert workflows.inspect_manifest(manifest)["digest"] == before["digest"]


def test_replay_and_preview_use_public_agent_interfaces():
    import ast
    import inspect

    from ergora.interfaces import cli
    from ergora.interfaces.presentation import composition_preview

    for module in (cli, composition_preview):
        tree = ast.parse(inspect.getsource(module))
        assert not any(isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                       and node.value.id == "graphs" and node.attr.startswith("_") for node in ast.walk(tree))
        assert not any(isinstance(node, ast.ImportFrom) and node.module == "ergora.agents.workflows.graphs"
                       and any(name.name.startswith("_") for name in node.names) for node in ast.walk(tree))


def test_replay_waits_for_inflight_token_refund(base, monkeypatch):
    from threading import Event

    from fixtures.workflow_support import definition, grant, imported, leaf

    from ergora.agents.workflows import replay
    from ergora.definitions import workflows
    from ergora.graph import kernel
    from ergora.improvement.rsi_policy import ObserverBudget

    state, reviewer, directory = base
    doc = definition("parallel-review", [leaf("left", reviewer), leaf("right", reviewer)])
    imported(base, doc)
    frozen = workflows.prepare_manifest(state.root, doc["id"], doc["version"], grant(), directory / "manifest")
    manifest = workflows.inspect_manifest(Path(frozen["path"]), material=True)
    budget = ObserverBudget.from_task(20, 40, 1, 1)
    pending = Event()
    ready = kernel.RoundFrame.ready

    def observe_ready(frame, plan, **kwargs):
        batch = ready(frame, plan, **kwargs)
        if frame.active and batch:
            pending.set()
        return batch

    def send(payload):
        assert pending.wait(5) and payload["max_total_tokens"] == 32
        return {"tokens": 3, "response": {"summary": "Reviewed", "decision": "approve", "artifacts": {"response": "ok"}}}

    monkeypatch.setattr(kernel.RoundFrame, "ready", observe_ready)
    limits = {"max_prompt_bytes": 65536, "max_concurrency": 2, "max_leaf_tokens": 32, "tool_results": {}}
    result = replay.run_case(manifest, {"task": "Review"}, directory / "case",
                             replay.ReplayRequest(budget, limits), send=send)
    assert {path: row["tokens"] for path, row in result["leaves"].items()} == {"root/left": 3, "root/right": 3}
    assert budget.tokens == 34


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace dispatch requires Linux")
@pytest.mark.parametrize(("compact", "complete"), [(False, False), (False, True), (True, False), (True, True)])
def test_compaction_rejection_preserves_observed_workspace_reads(tmp_path, monkeypatch, source_task_mcp, compact, complete):
    from fixtures.autopilot_support import native_development_config, workspace_reply
    from fixtures.review_support import make_packet_source

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.autopilot.coordination import engine

    repo, _, _ = make_packet_source(tmp_path)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    config = native_development_config(repo)
    if compact:
        config["leaf_skills"] = {"root/review": "ergora-mr-compaction"}

    def command(self, request):
        reply = {"summary": "Reviewed", "artifacts": {"response": "Check input size"}}
        if request.role == "reviewer":
            reply["decision"] = "request-changes"
        return workspace_reply(request, reply, read=complete)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config=config)
    node = run["node_states"]["root/review"]
    assert node["status"] == "completed" and node["verdict"] == "request-changes", run.get("stop_reason")
    record = run_inspection.inspect_run(state, "demo", node["last_run_id"])
    receipt = record["run"]["task_mcp"]["native"]
    assert receipt["ready"]
    events = [json.loads(line) for line in Path(receipt["receipt"]).read_bytes().splitlines()]
    assert any(event.get("read", {}).get("uri", "").startswith("workspace/ws-") for event in events) == complete


@pytest.mark.parametrize("fields", [
    "activation: invalid", "activation: eager", "activation: eager\napplies_to: {}", "applies_to: []",
    "applies_to: {unknown: [role]}", "applies_to: {roles: []}", "applies_to: {leaves: [1]}",
    "applies_to: {workflows: ['   ']}", "applies_to: {roles: reviewer}",
])
def test_project_skill_rejects_invalid_activation(skill_project, fields):
    state, _, source, _, _ = skill_project
    (source / "SKILL.md").write_text(f"---\nname: test-skill\ndescription: Test\n{fields}\n---\nRule")
    with pytest.raises(ValueError, match="activation|applies_to"):
        skill_assets.import_bundle(state, "demo", source)
    assert len(skill_assets.versions(state, "demo")["versions"]) == 1


def test_project_skill_activation_events_and_cli(skill_project, capsys):
    from ergora.interfaces import cli

    state, _, source, baseline, _ = skill_project
    command = ["--home", str(state.root), "project", "skill"]
    assert cli.main([*command, "import", "demo", str(source)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["active_head"] and result["activation"] == "index" and result["digest"] == baseline["digest"]
    assert result["applies_to"] == {} and "non-review" in result["hint"]
    assert "ergora project skill deactivate demo test-skill" in result["hint"] and "--no-project-skills" in result["hint"]
    assert cli.main([*command, "deactivate", "demo", "test-skill", "--reason", "Pause"]) == 0
    assert json.loads(capsys.readouterr().out)["revision"] == 2
    head, = skill_assets.versions(state, "demo", heads_only=True)["active"]
    assert not head["active"] and head["digest"] == baseline["digest"]
    with pytest.raises(ValueError, match="Active skill changed"):
        skill_assets.activate(state, "demo", "test-skill", expected_revision=1)
    before = skill_assets.versions(state, "demo")
    assert cli.main([*command, "deactivate", "demo", "test-skill", "--expected-revision", "1"]) == 2
    assert "Active skill changed" in capsys.readouterr().err
    assert skill_assets.versions(state, "demo") == before
    assert cli.main([*command, "activate", "demo", "test-skill", "--expected-revision", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["action"] == "activate"
    skill_assets.deactivate(state, "demo", "test-skill", expected_revision=3)
    skill_assets.rollback(state, "demo", "test-skill", baseline["digest"], skill_assets.HeadDecision(4, "Restore"))
    versions = skill_assets.versions(state, "demo")
    assert versions["active"][0]["active"] and versions["active"][0]["revision"] == 5
    assert [e["action"] for e in versions["history"]] == ["rollback", "deactivate", "activate", "deactivate", "baseline"]

@pytest.mark.parametrize("field", ["activaton: manual", "applies_too: {roles: [reviewer]}"])
def test_unknown_skill_scope_keys_fail_before_publication(skill_project, field):
    state, _, source, _, _ = skill_project
    text = f"---\nname: test-skill\ndescription: Demo\n{field}\n---\nBody"
    (source / "SKILL.md").write_text(text)
    before = skill_assets.versions(state, "demo")
    with pytest.raises(ValueError, match="Unknown Skill frontmatter keys"):
        skill_assets.parse_metadata(text)
    with pytest.raises(ValueError, match="Unknown Skill frontmatter keys"):
        skill_assets.import_bundle(state, "demo", source)
    assert skill_assets.versions(state, "demo") == before


@pytest.mark.parametrize("activation", ["manual", "eager"])
def test_import_hint_matches_activation(skill_project, activation, capsys):
    from ergora.interfaces import cli

    state, _, source, _, _ = skill_project
    scope = {"roles": ["reviewer"]} if activation == "eager" else {}
    (source / "SKILL.md").write_text(f"---\nname: test-skill\ndescription: Demo\nactivation: {activation}\n"
                                     f"applies_to: {json.dumps(scope)}\n---\nRule")
    assert cli.main(["--home", str(state.root), "project", "skill", "import", "other", str(source)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["applies_to"] == scope and result["activation"] == activation
    hint = result["hint"]
    if activation == "manual":
        assert "Manual only" in hint and f"project:test-skill@{result['digest']}" in hint
        assert "deactivate" not in hint and "non-review" not in hint and "--no-project-skills" not in hint
    else:
        assert "Matching leaves" in hint and "--no-project-skills" in hint and "deactivate" in hint


def test_unmigrated_skill_head_defaults_to_index_on_admission(skill_project):
    from ergora.autopilot.coordination import engine

    state, _, _, baseline, _ = skill_project
    legacy = dict(baseline)
    del legacy["activation"]
    with state.transaction() as db:
        db.execute("INSERT OR REPLACE INTO skill_versions VALUES (?, ?, ?)", ("demo", legacy["digest"], json.dumps(legacy)))
    head, = skill_assets.versions(state, "demo")["active"]
    assert head["activation"] == "index" and head["active"]
    config = {"project": "demo", "workflow": "evidence-report", "mode": "text-only", "goal": "Analyze"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    skipped, = [d for d in run["admission"]["diagnostics"] if d["code"] == "project_skills_require_task_mcp"]
    assert skipped["names"] == ["test-skill"]
    with pytest.raises(ValueError, match="Unknown project:"):
        skill_assets.deactivate(state, "missing", "test-skill")
