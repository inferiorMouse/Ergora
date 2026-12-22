"""Replay multi-bundle interventions and independent quality evidence with local providers."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fixtures import git_support
from fixtures import workflow_support as wf
from fixtures.autopilot_support import require_operator_ingestion, use_host_acceptance_abi, workspace_reply

from ergora.agents.attempts import run_delivery
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.autopilot.coordination import _incident_projection, engine, observer_input
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.configuration.catalog import DEFAULT_BINDINGS
from ergora.definitions import agents, skills, workflows
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.improvement import eval_ledger, incident_clusters, rsi_artifacts
from ergora.interfaces import cli
from ergora.operations import experience
from ergora.runtime import landlock
from ergora.storage import assets, blobs
from ergora.storage.state import now

requires_landlock = pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_landlock().supported,
                                       reason="Linux Landlock verification")

_LEAF = "root/audit"


def _exp(state, capsys, *args, code=0):
    actual = cli.main(["--home", str(state.root), "exp", *map(str, args), "--json"])
    captured = capsys.readouterr()
    assert actual == code, captured
    return json.loads(captured.out) if not code else captured.err


@pytest.fixture
def lab(base, monkeypatch):
    if os.name == "nt":
        pytest.skip("Executable POSIX provider fixture")
    state, reviewer, folder = base
    repo = folder / "repo"
    git_support.init_git_repo(repo)
    project = {"id": "demo", "schema_version": 1, "revision": 1, "repo": str(repo), "created": now(),
               "bindings": DEFAULT_BINDINGS}
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?,?)", ("demo", json.dumps(project)))
    program = folder / "codex"
    program.write_text(f"""#!{sys.executable}
import json, pathlib, sys
task = sys.stdin.read()
if "Target Leaf: root/second" in task and ("Drop stream" in task or "Hit quota" in task):
    quota = "Hit quota" in task
    message = "You've hit your usage limit. Try again later." if quota else "SSE EOF"
    print(json.dumps({{'type':'thread.started','thread_id':'retry'}}))
    print(json.dumps({{'type':'turn.failed','error':{{'message':message}},
                      'usage':{{}} if quota else {{'input_tokens':300,'output_tokens':40}}}}))
    sys.exit(1)
print(json.dumps({{'type':'turn.completed','usage':{{'input_tokens':300,'output_tokens':40}}}}))
data = {{'summary':'Checked','artifacts':{{'response':'Evidence'}}}}
if 'decision' in json.loads(pathlib.Path(sys.argv[sys.argv.index('--output-schema')+1]).read_text())['properties']:
    reject = 'Reject patch' in task or 'Target Leaf: root/panel/advice' in task or 'Target Leaf: root/blocker' in task
    data['decision'] = 'request-changes' if reject else 'approve'
if 'Invalid reply' in task or ('Fail second' in task and 'Target Leaf: root/second' in task):
    data = {{}}
pathlib.Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text(json.dumps(data))
""")
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    wf.imported(base, wf.definition("review", [wf.leaf("audit", reviewer)]))
    return state, reviewer, folder


def _run(state, goal="Review", *, accept=True, **overrides):
    config = {"project": "demo", "workflow": "review", "workflow_version": "1.0.0", "goal": goal, "mode": "text-only",
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"}, **overrides}
    run = engine.start_run(state, raw_config=config)
    if accept and run["status"] == "awaiting_acceptance":
        options = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"])
        run = engine.decide_run(state, run["run_id"], "approve", options)
    return run


def test_workflow_stratum_requires_manifest_identity(lab):
    state, _, _ = lab
    run = _run(state)
    rid = run["run_id"]
    original = experience.show_run(state, rid)
    assert original["workflow_root_digest"] == original["workflow_digest"] == run["admission"]["coverage"]["root_digest"]
    assert original["workflow_version"] == "1.0.0" and original["workflow_id"] == "review"
    with state.connect() as db:
        raw = db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (rid,)).fetchone()[0]
    for field, forged in (("$.workflow.version", "2.0.0"), ("$.workflow.id", "other"),
                          ("$.admission.coverage.root_digest", "0" * 64)):
        with state.transaction() as db:
            db.execute("UPDATE autopilot_runs SET document=json_set(?,?,?) WHERE run_id=?", (raw, field, forged, rid))
        assert experience.show_run(state, rid)["completeness"] == "incomplete"


@pytest.mark.parametrize("status", ["failed", "awaiting_acceptance", "stopped"])
def test_diff_cannot_upgrade_a_forged_sibling_verdict_into_a_verified_output(lab, status):
    state, reviewer, _ = lab
    workflow = wf.definition("review", [wf.leaf("audit", reviewer),
                                        {**wf.leaf("second", reviewer), "depends_on": ["audit"]}])
    wf.imported(lab, {**workflow, "version": "2.0.0"})
    run = _run(state, "Fail second" if status == "failed" else "Review", workflow_version="2.0.0", accept=False)
    rid = run["run_id"]
    if status == "stopped":
        run = engine.stop_run(state, rid)
    assert run["status"] == status
    original = experience.diff_runs(state, rid, rid, leaf=_LEAF)["a"]
    assert original["completeness"] == "verified" and original["attempt_outputs"][0]["verdict"] == "approve"
    with state.transaction() as db:
        db.execute("""UPDATE autopilot_events SET document=json_set(document,'$.details.verdict','request-changes')
                      WHERE run_id=? AND event='leaf_completed' AND json_extract(document,'$.details.node')=?""", (rid, _LEAF))
    damaged = experience.diff_runs(state, rid, rid, leaf=_LEAF)["a"]
    assert damaged["completeness"] == "incomplete"
    assert not damaged["attempt_outputs"][0]["verified"] and damaged["attempt_outputs"][0]["verdict"] is None


def test_diff_reopens_frozen_bytes_across_calls_and_keeps_a_quiet_home(lab, capsys):
    state, _, _ = lab
    left, right = _run(state), _run(state)
    ids = left["run_id"], right["run_id"]
    attempt = right["node_states"][_LEAF]["last_run_id"]
    database = state.root / "ergora.sqlite3"
    before = database.stat().st_mtime_ns, database.read_bytes()
    assert list(state.root.glob("ergora.sqlite3*")) == [database]
    same = _exp(state, capsys, "diff", *ids)
    assert not same["changed"] and same["a"]["completeness"] == same["b"]["completeness"] == "verified"
    assert same["a"]["attempt_outputs"][0]["attempt"] != same["b"]["attempt_outputs"][0]["attempt"]
    assert (database.stat().st_mtime_ns, database.read_bytes()) == before
    assert list(state.root.glob("ergora.sqlite3*")) == [database]
    for target in (state.root / "runs" / attempt / "result.json", state.root / "runs" / (attempt + ".protocol") / "prompt.txt"):
        raw, stamp = target.read_bytes(), target.stat()
        target.chmod(0o600)
        target.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        damaged = _exp(state, capsys, "diff", *ids)
        assert damaged["a"]["completeness"] == "verified"
        assert damaged["b"]["completeness"] == "incomplete" and damaged["b"]["integrity_errors"]
        target.write_bytes(raw)
        target.chmod(stamp.st_mode & 0o777)
        assert _exp(state, capsys, "diff", *ids) == same


def _bundles(lab):
    _, _, folder = lab
    old = wf.EXAMPLES / "agents/architecture-reviewer"
    new = folder / "agent"
    shutil.copytree(old, new)
    skill = Path("skills/architecture-evidence")
    with (new / skill / "SKILL.md").open("a") as stream:
        stream.write("\nCheck all callers.\n")
    definition = agents.inspect_bundle(old)["definition"]
    definition["version"] = "2.0.0"
    definition["resources"][-1]["digest"] = assets.digest_tree(new / skill)[0]
    (new / "agent.json").write_bytes(canonical_json_bytes(definition))
    (new / "empty").mkdir()
    (new / "helper").write_bytes(b"fixture")
    (new / "helper").chmod(0o755)
    ref = wf.ref(agents.inspect_bundle(new), "agent")
    workflow = wf.definition("review", [wf.leaf("audit", ref)])
    workflow["version"] = "2.0.0"
    inherited = folder / "workflow/skills/guide"
    inherited.mkdir(parents=True)
    (inherited / "SKILL.md").write_text("---\nname: guide\ndescription: Required checks\n---\nCheck every source.\n")
    wf.write_bundle(folder / "workflow", workflow, "Validate every dependency.")
    workflow["resources"].append({"kind": "skill", "id": "review-guide", "path": "skills/guide",
                                  "digest": assets.digest_tree(inherited)[0]})
    updated = wf.write_bundle(folder / "workflow", workflow)
    return {"workflow": (folder / "review-1.0.0", updated), "agent": (old, new), "skill": (old / skill, new / skill)}


def test_approval_sampling_skips_unrelated_excerpts_but_verifies_every_matching_subject(lab):
    state, reviewer, _ = lab
    other = wf.ref(agents.import_bundle(state, _bundles(lab)["agent"][1]), "agent")
    wf.imported(lab, wf.definition("other", [wf.leaf("audit", other)]))
    approved = _run(state)
    projection = observer_input.read_incident_projection(state, approved["run_id"])
    excerpts = {"source_excerpts": [{"path": "model.py", "start_line": 1, "end_line": 1}]}
    unrelated = _run(state, workflow="other", inputs=excerpts)
    assert unrelated["status"] == "completed"
    production = {"window": {"start": approved["created_at"], "end": now()},
                  "sampling_policy": {"sample_size": 1}, "seed": "audit"}
    for kind, digest in (("agent", reviewer["digest"]), ("workflow", projection["workflow_digest"]),
                         ("skill", projection["skill_digests"][_LEAF]["architecture-evidence"])):
        plan = {"subject_kind": kind, "subject_digest": digest, "production": production}
        schedule = experience.schedule_evaluation(state, project="demo", plan=plan)
        assert schedule["slot_ids"] == ["audit-" + approved["run_id"]]
    with pytest.raises(ValueError, match="Source excerpts"):
        experience.schedule_evaluation(state, project="demo", plan={
            "subject_kind": "agent", "subject_digest": other["digest"], "production": production})


def test_nested_evaluation_uses_only_dispatched_required_reviews_within_the_subject(lab, capsys):
    state, reviewer, folder = lab
    advice = {**wf.leaf("advice", reviewer), "review_requirement": "advisory"}
    panel = wf.imported(lab, wf.definition("panel", [wf.leaf("check", reviewer), advice]))
    optional = wf.imported(lab, wf.definition("optional", [advice]))
    wf.imported(lab, wf.definition("outer", [wf.child("panel", wf.ref(panel, "workflow")),
                                            wf.child("optional", wf.ref(optional, "workflow")),
                                            wf.leaf("blocker", reviewer)]))
    first = _run(state, workflow="outer", accept=False)
    assert first["acceptance_report"]["all_reviews_approved"] is False
    assert {r["node"]: r["verdict"] for r in first["acceptance_report"]["review_verdicts"]} == {
        "panel/check": "approve", "panel/advice": "request-changes", "optional/advice": "approve",
        "blocker": "request-changes"}
    path = folder / "plan.json"
    plan = {"subject_kind": "workflow", "subject_digest": optional["digest"],
            "production": {"window": {"start": "2000-01-01T00:00:00+00:00", "end": now()},
                           "sampling_policy": {"sample_size": 1}, "seed": "nested"}}
    path.write_bytes(canonical_json_bytes(plan))
    schedule = ("eval", "schedule", "--project", "demo", "--plan", path)
    assert _exp(state, capsys, *schedule)["scheduled"] == 0
    slot = {"slot_id": "probe", "kind": "fault", "workload_sha256": eval_ledger.workload_sha256(first)}
    path.write_bytes(canonical_json_bytes({**plan, "subject_digest": panel["digest"], "slots": [slot]}))
    header = _exp(state, capsys, *schedule)
    assert set(header["slot_ids"]) == {"audit-" + first["run_id"], "probe"}
    second = _run(state, workflow="outer", accept=False)
    path.write_bytes(canonical_json_bytes({"status": "completed", "run_id": second["run_id"], "violations": []}))
    scope = ("--project", "demo", "--cohort", header["cohort_digest"])
    observed = _exp(state, capsys, "eval", "observe", *scope, "--slot", "probe", "--observation", path)
    assert observed["decision"] == "approve"
    assert _exp(state, capsys, "eval", "summary", *scope)["d4"]["k"] == 2


def test_prospective_audit_and_original_oracle_cli(lab, capsys):
    state, reviewer, folder = lab
    production = _run(state)
    task = folder / "repo" / "task.txt"
    task.write_bytes(b"Inspect the registered defect")
    config = {"project": "demo", "workflow": "review", "workflow_version": "1.0.0", "goal": "Reject patch",
              "mode": "text-only", "inputs": {"task_file": "task.txt"},
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"}}
    preview = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    plan = {"subject_kind": "agent", "subject_digest": reviewer["digest"], "leaf": _LEAF,
            "slots": [{"slot_id": "probe", "kind": "fault",
                       "workload_sha256": eval_ledger.workload_sha256(preview)}],
            "production": {"window": {"start": "2000-01-01T00:00:00+00:00", "end": now()},
                           "sampling_policy": {"sample_size": 1}, "seed": "audit"}}
    path = folder / "plan.json"
    path.write_bytes(canonical_json_bytes({**plan, "subject_kind": "file"}))
    assert "file execution witnesses" in _exp(state, capsys, "eval", "schedule", "--project", "demo", "--plan", path, code=2)
    path.write_bytes(canonical_json_bytes(plan))
    cohort = _exp(state, capsys, "eval", "schedule", "--project", "demo", "--plan", path)
    scope = ["--project", "demo", "--cohort", cohort["cohort_digest"]]
    assert set(cohort["slot_ids"]) == {"probe", "audit-" + production["run_id"]}
    task.write_bytes(b"Different material at the same path")
    different = engine.start_run(state, raw_config=config)
    path.write_bytes(canonical_json_bytes({"status": "completed", "run_id": different["run_id"], "violations": []}))
    assert "registered workload" in _exp(state, capsys, "eval", "observe", *scope, "--slot", "probe", "--observation", path, code=2)
    task.write_bytes(b"Inspect the registered defect")
    probe = engine.start_run(state, raw_config=config)
    path.write_bytes(canonical_json_bytes({"status": "completed", "run_id": probe["run_id"], "violations": []}))
    observed = _exp(state, capsys, "eval", "observe", *scope, "--slot", "probe", "--observation", path)
    assert observed["decision"] == "request-changes"
    oracle = wf.ref(agents.import_bundle(state, _bundles(lab)["agent"][1]), "agent")
    wf.imported(lab, wf.definition("oracle", [wf.leaf("audit", oracle)]))
    binding = {"project": "demo", "cohort_digest": cohort["cohort_digest"], "slot_id": "probe",
               "case_sha256": canonical_sha256(observed)}
    claim = {"case": binding, "ground_truth": "faulty", "defect_caught": True, "fabricated_allegations": False}
    program = folder / "codex"
    program.write_text(program.read_text().replace("'response':'Evidence'", f"'response':{json.dumps(claim)!r}"))
    checked = _run(state, workflow="oracle")
    path.write_bytes(canonical_json_bytes({"source": "oracle_run", "oracle_run_id": checked["run_id"],
                                          "attempt": checked["node_states"][_LEAF]["last_run_id"]}))
    entry = _exp(state, capsys, "eval", "adjudicate", *scope, "--slot", "probe", "--adjudication", path)
    assert entry["seq"] == 1 and entry["ground_truth"] == "faulty"
    summary = _exp(state, capsys, "eval", "summary", *scope)
    assert summary["d1"]["fault_catch_rate"] == 1 and summary["d2"]["unresolved_audits"] == 1
    assert summary["d4"]["k"] == summary["d4"]["n"] == 2


def _propose(state, packet, kind, digest, ratio, *, node=_LEAF, sweep="Checked inherited and embedded instructions"):
    proposal = {"cluster_key": packet["incidents"][0]["cluster_key"], "layer": "L2" if kind == "skill" else "L1",
                "causal_signature": "review delivery", "target": {"kind": kind, "id": packet["runs"][0]["artifact_ids"][digest]},
                "intervention_class": "skill" if kind == "skill" else "constraint", "canonical_intervention": "require checks",
                "applicability_scope": {"workflow": packet["runs"][0]["artifact_ids"][packet["runs"][0]["workflow_digest"]], "node": node}, "incumbent_digest": digest,
                "sibling_sweep": sweep}
    decision = {"decision_kind": "RsiProposal", "proposal": proposal}
    return experience.triage_packet(state, packet=packet, policy={"budget_ratio": ratio, "decision": decision})


def _verify_bundle(state, capsys, packet, pair, options, *, node=_LEAF, proposal=None):
    kind, deps, ratio = options
    before, after = pair
    old = assets.digest_tree(before)[0]
    if proposal is None:
        proposal = _propose(state, packet, kind, old, ratio, node=node)
    verifier = state.root.parent / "oracle.py"
    verifier.write_text("""import os, sys, pathlib
path = pathlib.Path(sys.argv[1])
assert sys.flags.isolated and sys.dont_write_bytecode and not path.stat().st_mode & 0o222
if (path / 'workflow.json').exists():
    import json
    ref = json.loads((path / 'workflow.json').read_bytes())['nodes'][0]['ref']
    assert (pathlib.Path(os.environ['ERGORA_VERIFY_DEPS_DIR']) / 'agent' / ref['digest'] / 'agent.json').exists()
pathlib.Path('report').write_text('checked')
sys.exit(int((path / 'SKILL.md').exists() and 'Check all callers.' not in (path / 'SKILL.md').read_text()
             or (path / 'workflow.json').exists() and not (path / 'instructions.md').exists()
             or (path / 'agent.json').exists() and not (path / 'empty').exists()))
""")
    signed = state.root.parent / (kind + ".json")
    binding = ["--id", proposal["id"], "--expected-revision"]
    receipt = _exp(state, capsys, "verify", *binding, proposal["revision"], "--before", before, "--after", after,
                   "--verifier", verifier, "--delta-cost", 0, "--reported-cost-complete", "--out", signed, *deps)
    assert receipt["selected_digest"] == assets.digest_tree(after)[0] and receipt["verdict"] == "eligible"
    snapshot = json.loads(blobs.get_blob(state, receipt["snapshot_blob"]))
    assert snapshot["artifact_kind"] == kind and snapshot["digest"] == receipt["selected_digest"]
    if kind == "workflow":
        agent, = snapshot["dependencies"]
        assert "empty" in agent["directories"] and agent["files"]["helper"]["executable_bits"] == 0o111
    adopt = ["adopt", *binding, receipt["revision"], "--verification", signed,
             "--selected-digest", receipt["selected_digest"], "--approve"]
    return receipt, snapshot, adopt


def _adopt(state, capsys, packet, pair, options, *, node=_LEAF):
    _, _, adopt = _verify_bundle(state, capsys, packet, pair, options, node=node)
    doc = _exp(state, capsys, *adopt)
    assert doc["status"] == "adopted" and not doc["activation_performed"] and not doc["activation"]["installed"]
    return doc


@requires_landlock
def test_receipt_and_adoption_recheck_stored_workflow_dependency(lab, capsys):
    state, _, _ = lab
    pairs = _bundles(lab)
    seeds = [_run(state, "Invalid reply")["run_id"] for _ in range(2)]
    packet = experience.inspect_incidents(state, project="demo", run_ids=seeds, milestone="repair")
    options = ("workflow", ["--dep", pairs["agent"][1]], 0.01)
    receipt, snapshot, adopt = _verify_bundle(state, capsys, packet, pairs["workflow"], options)
    recover = ["receipt", "--id", receipt["optimization_id"], "--expected-revision", receipt["revision"]]
    original = _exp(state, capsys, "decisions")
    agent, = snapshot["dependencies"]
    digest = agent["files"]["helper"]["sha256"]
    raw = blobs.get_blob(state, digest)
    with state.transaction() as db:
        db.execute("UPDATE artifact_blobs SET inline_blob=zeroblob(size) WHERE sha256=?", (digest,))
    for command in (recover, adopt):
        assert "Artifact digest mismatch" in _exp(state, capsys, *command, code=2)
        assert _exp(state, capsys, "decisions") == original
    with state.transaction() as db:
        db.execute("UPDATE artifact_blobs SET inline_blob=? WHERE sha256=?", (raw, digest))
    assert _exp(state, capsys, *recover) == receipt
    occupied = wf.definition("review", [wf.leaf("audit", lab[1])])
    wf.imported(lab, {**occupied, "version": "2.0.0"})
    adopted = _exp(state, capsys, *adopt)
    guidance = adopted["activation"]
    assert "config" not in guidance and not guidance["commands"]
    assert "Version occupied" in guidance["next"] == guidance["unavailable"][0]["reason"]
    assert adopted["status"] == "adopted" and adopted["selected_digest"] == receipt["selected_digest"]


@requires_landlock
def test_full_bundle_proposal_can_be_assessed_reverted_and_listed(lab, capsys):
    state, _, folder = lab
    before, after = _bundles(lab)["agent"]
    # Exercise long source paths without changing either agent tree.
    parent = folder / ("a" * 120) / ("b" * 120)
    parent.mkdir(parents=True)
    pair = (shutil.copytree(before, parent / "old"), shutil.copytree(after, parent / "new"))
    seeds = [_run(state, "Invalid reply")["run_id"] for _ in range(2)]
    packet = experience.inspect_incidents(state, project="demo", run_ids=seeds, milestone="repair")
    digest = assets.digest_tree(before)[0]
    # Measure with a distinct policy of equal encoded length.
    sample = _propose(state, packet, "agent", digest, 0.02)
    sweep = sample["sibling_sweep"] + "x" * (61_440 - len(canonical_json_bytes(sample)))
    proposal = _propose(state, packet, "agent", digest, 0.01, sweep=sweep)
    assert len(canonical_json_bytes(proposal)) == 61_440
    receipt, _, adopt = _verify_bundle(state, capsys, packet, pair, ("agent", [], 0.01), proposal=proposal)
    adopted = _exp(state, capsys, *adopt)
    assert adopted["status"] == "adopted"
    key = ["--id", adopted["id"]]
    for i in range(4):
        plan = {"subject_kind": "agent", "subject_digest": adopted["selected_digest"], "optimization_id": adopted["id"],
                "slots": [{"kind": "clean_twin", "slot_id": f"control-{i}", "workload_sha256": canonical_sha256(f"control-{i}")}]}
        experience.schedule_evaluation(state, project="demo", plan=plan)
    assessed = _exp(state, capsys, "assess", *key)
    assert assessed["prospective_ledger"]["truncated"] and len(canonical_json_bytes(assessed)) < 65536
    reverted = _exp(state, capsys, "revert", *key, "--expected-revision", assessed["revision"], "--reason", "x" * 2048)
    assert reverted["status"] == "reverted" and reverted["selected_digest"] == digest
    assert json.loads(blobs.get_blob(state, reverted["verification_blob"])) == receipt
    assert _exp(state, capsys, "decisions")["decisions"] == [reverted]


@requires_landlock
def test_witnessed_bundle_upgrade_and_unrelated_declaration(lab, capsys):
    state, _, _ = lab
    pairs = _bundles(lab)
    skill = skills.import_bundle(state, "demo", pairs["skill"][0])
    selection = {_LEAF: ["project:architecture-evidence@" + skill["digest"]]}
    failed = [_run(state, "Invalid reply", leaf_skills=selection) for _ in range(2)]
    assert all(run["status"] == "failed" for run in failed)
    packet = experience.inspect_incidents(state, project="demo", run_ids=[run["run_id"] for run in failed], milestone="repair")
    timing = next(ref for ref in packet["evidence_refs"] if ref["kind"] == "timing")
    assert experience.read_ref(state, timing["run_id"], timing["ref_id"])["size"]
    docs = []
    for index, (kind, pair) in enumerate(pairs.items(), 1):
        deps = ["--dep", pairs["agent"][1]] if kind == "workflow" else []
        docs.append(_adopt(state, capsys, packet, pair, (kind, deps, index / 100)))
    guidance = docs[-1]["activation"]
    assert not guidance["commands"] and "leaf_skill" not in guidance
    assert "parent definition" in guidance["next"] and guidance["unavailable"][0]["ref"]["id"] == "architecture-evidence"
    spoof = _run(state, inputs={"extra": {"selected_digest": docs[0]["selected_digest"]}})
    assert spoof["status"] == "completed"
    plan = {"subject_kind": "workflow", "subject_digest": docs[0]["selected_digest"], "optimization_id": docs[0]["id"],
            "slots": [{"kind": "clean_twin", "slot_id": "control", "workload_sha256": canonical_sha256("control")}]}
    with pytest.raises(ValueError, match="optimization candidate"):
        experience.schedule_evaluation(state, project="demo", plan={**plan, "subject_digest": "0" * 64})
    schedule = experience.schedule_evaluation(state, project="demo", plan=plan)
    empty = _exp(state, capsys, "assess", "--id", docs[0]["id"])
    assert not empty["eligible_exposures"]
    cohort, = empty["prospective_ledger"]["cohorts"]
    assert cohort["cohort_digest"] == schedule["cohort_digest"] and cohort["d3"]["clean_non_pass"] == 1
    assert all("prospective_ledger" not in decision for decision in _exp(state, capsys, "decisions")["decisions"])
    agents.import_bundle(state, pairs["agent"][1])
    workflows.import_bundle(state, pairs["workflow"][1])
    completed = _run(state, workflow_version="2.0.0")
    assert completed["status"] == "completed"
    for doc in docs:
        metrics = _exp(state, capsys, "assess", "--id", doc["id"])
        assert metrics["eligible_exposures"] == metrics["verified_completion_rate"] == 1
    view = experience.show_run(state, completed["run_id"])
    assert view["skill_digests"][_LEAF]["guide"] == assets.digest_tree(pairs["workflow"][1] / "skills/guide")[0]
    assert view["skill_digests"][_LEAF]["architecture-evidence"] == docs[-1]["selected_digest"]
    assert not incident_clusters.witnessed(view, "agent", docs[1]["selected_digest"], "root/other")
    evidence = state.root.parent / "evidence"
    evidence.write_text("Independent replay failed")
    _exp(state, capsys, "feedback", completed["run_id"], "--project", "demo", "--kind", "false_approval",
         "--leaf", _LEAF, "--defect-class", "missing_validation", "--summary", "Incorrectly approved", "--evidence-file", evidence)
    assessed = _exp(state, capsys, "assess", "--id", docs[0]["id"])
    assert assessed["status"] == "demotion_recommended" and assessed["new_failure_classes"] == ["quality_escape"]
    failed_upgrade = _run(state, "Invalid reply", workflow_version="2.0.0")
    result = _exp(state, capsys, "failures", "--project", "demo", "--workflow", "review")
    target = packet["incidents"][0]
    strata = [g for g in result["clusters"] if g["family_key"] == target["family_key"]]
    assert {g["workflow_version"] for g in strata} == {"1.0.0", "2.0.0"}
    assert {g["cluster_key"] for g in strata} == {
        target["cluster_key"], next(g["cluster_key"] for g in strata if failed_upgrade["run_id"] in g["run_ids"])}
    assert result["version_rollups"][0]["distinct_runs"] == 3
    for doc in docs:
        assert doc["target_family_key"] == target["family_key"] and doc["cluster_key"] == target["cluster_key"]
        recurrence = _exp(state, capsys, "assess", "--id", doc["id"])
        assert recurrence["target_recurrences"] == 1 and recurrence["status"] == "demotion_recommended"


def test_indexed_body_requires_verified_positive_coverage(monkeypatch):
    prefix = "definitions/shared-skills/guide/" + "1" * 64
    index = {_LEAF: [{"name": "guide", "uri_prefix": prefix, "digest": "1" * 64}]}
    resource = {"kind": "skill", "indexed_skill": True, "skill": {"name": "guide"}, "content_digest": "1" * 64,
                "shared_uri": prefix, "sources": [{"uri": prefix}]}
    leaf = {"kind": "agent", "path": _LEAF, "ref": {"id": "review", "digest": "2" * 64}, "resources": [resource]}
    checked = {"manifest": {"root": {"id": "loop", "digest": "3" * 64}}, "composition": {"instances": [leaf]}}
    declared = {"outcome": {}, "artifact_ids": {}, "agent_digests": {}, "skill_digests": {}, "skill_sources": {}}
    _incident_projection._artifacts(declared, checked)
    assert not declared["skill_digests"] and not declared["skill_sources"]
    run = {"run_id": "review", "project": "demo", "round": 1, "admission": {"project_skill_index": index},
           "node_states": {_LEAF: {"last_run_id": "audit"}}}
    receipt = {"node": _LEAF, "scope_sha256": "scope", "agent_run_id": "audit", "input_digest": "input", "grant_sha256": "grant"}
    delivery: dict = {"scope_sha256": "scope"}

    def verify(state, project, attempt, **bindings):
        assert (project, attempt, bindings["instance"], bindings["parent_run_id"]) == ("demo", "audit", _LEAF, "review")
        return delivery

    monkeypatch.setattr(run_delivery, "verify_task_mcp_receipt", verify)
    body = prefix + "/SKILL.md"
    for reads, exposed in (({}, False), ({prefix + "-other/SKILL.md": 1}, False),
                           ({prefix + "/references/hint.md": 1}, True), ({body: 0}, False), ({body: 1}, True)):
        delivery["coverage"] = {"optional_references_read": {key: {"read_bytes": size} for key, size in reads.items()}}
        result = {"skill_digests": {_LEAF: {"guide": "1" * 64}}, "skill_sources": {}, "indexed_skills_unread": {}, "dispatched_leaves": [_LEAF]}
        _incident_projection.project_indexed_skills(result, None, run, {"audit": receipt}, {})
        assert incident_clusters.witnessed(result, "skill", "1" * 64, _LEAF) is exposed
        assert bool(result["indexed_skills_unread"]) is not exposed
        assert result["skill_sources"] == ({_LEAF: {"guide": "project"}} if exposed else {})
    delivery["scope_sha256"] = "other"
    with pytest.raises(ValueError, match="scope changed"):
        _incident_projection.project_indexed_skills(result, None, run, {"audit": receipt}, {})


def test_snapshot_inventory_pins_modes_directories_and_dependencies(lab):
    state, _, folder = lab
    pairs = _bundles(lab)
    before, after = pairs["workflow"]
    dep = pairs["agent"][1]
    verifier = folder / "verify.py"
    verifier.write_text("pass")
    from ergora.improvement.rsi_custody import CandidateReplay

    doc = {"artifact_kind": "workflow", "target": {"id": "review"}, "incumbent_digest": assets.digest_tree(before)[0]}
    replay = CandidateReplay(verifier, before, after, True, 0, deps=(dep,))

    def capture():
        with rsi_artifacts.freeze(state, doc, replay) as (result, pending), state.transaction() as db:
            pending.publish(state, db)
            return result

    frozen = capture()
    helper = dep / "helper"
    helper.chmod(0o644)
    with pytest.raises(ValueError, match="Unknown|dependency|reference"):
        capture()
    helper.chmod(0o755)
    (dep / "empty").rmdir()
    other = capture()
    assert frozen.after["digest"] == other.after["digest"] and frozen.bindings["snapshot_blob"] != other.bindings["snapshot_blob"]
    helper.write_text("changed")
    with pytest.raises(ValueError, match="Unknown|dependency|reference"):
        capture()
    raw = json.loads((after / "workflow.json").read_bytes())
    raw["nodes"][0]["ref"]["digest"] = "0" * 64
    (after / "workflow.json").write_bytes(canonical_json_bytes(raw))
    with pytest.raises(ValueError, match="Unknown|dependency|reference"):
        capture()
    with state.transaction() as db:
        db.execute("UPDATE artifact_blobs SET inline_blob=zeroblob(size) WHERE sha256=?", (sha256_bytes(b"fixture"),))
    with pytest.raises(ValueError, match="digest"):
        rsi_artifacts.authenticate(state, {**doc, **frozen.bindings})


def _metrics(state, run, digest, group):
    doc = {"project": "demo", "adopted_at": "2000-01-01T00:00:00+00:00", "artifact_kind": "agent",
           "selected_digest": digest, "applicability_scope": {}, "cluster_key": group["cluster_key"],
           "target_taxonomy": group["taxonomy"], "target_family_key": group["family_key"], "failure_classes": []}
    return incident_clusters.adoption_metrics(state, doc, run, observer_input.read_incident_projection)


def _assert_passive_recurrences(metrics, hits):
    assert metrics["measurement_scope"] == "passive_recurrence_only"
    assert metrics["target_recurrences"] == hits and metrics["recurrence_alarm"] is (hits > 0)
    assert metrics["target_evaluable"] == 0 and metrics["target_failure_rate"] is None


def _loop(lab):
    state, reviewer, _ = lab
    writer = wf.ref(agents.import_bundle(state, wf.EXAMPLES / "agents/validation-implementer"), "agent")
    producer = {**wf.leaf("write", writer), "role": "implementer"}
    audit = {**wf.leaf("audit", reviewer), "depends_on": ["write"]}
    wf.imported(lab, wf.definition("loop", [producer, audit]))


def test_producer_exhaustion_and_review_only_denominators(lab, capsys):
    state, reviewer, _ = lab
    _loop(lab)
    runs = []
    for _ in range(2):
        first = _run(state, "Reject patch", workflow="loop", budget={"max_rounds": 1}, accept=False)
        assert experience.show_run(state, first["run_id"])["incidents"][0]["operator_tightened"]
        options = engine.DecisionOptions(expected_decision_id=first["pending_decision"]["decision_id"], max_rounds=2)
        runs.append(engine.decide_run(state, first["run_id"], "extend", options))
    assert all(run["status"] == "awaiting_acceptance" and run["round"] == 2 for run in runs), runs[0].get("stop_reason")
    ids = [run["run_id"] for run in runs]
    groups = _exp(state, capsys, "failures", "--project", "demo")["clusters"]
    group, = [g for g in groups if g["taxonomy"] == "quality_non_convergence"]
    assert group["distinct_runs"] == 2 and group["actionable"]
    assert group["signature"] == "non_convergence:loop:max_rounds:root/audit"
    packet = experience.inspect_incidents(state, project="demo", run_ids=ids, milestone="loop")
    assert packet["incidents"][0]["decision"] == "admitted"
    assert _propose(state, packet, "agent", reviewer["digest"], 0.01)["status"] == "proposed"
    metrics = _metrics(state, ids, reviewer["digest"], group)
    assert metrics["measurement_scope"] == "observed_runs"
    assert metrics["target_recurrences"] == metrics["target_evaluable"] == 2 and metrics["target_failure_rate"] == 1
    assert metrics["eligible_exposures"] == 2 and metrics["verified_completion_rate"] == 0
    assert metrics["new_failure_classes"] == ["quality_non_convergence"]
    wf.imported(lab, wf.definition("axes", [wf.leaf(name, reviewer) for name in ("logic", "design", "tests", "style")]))
    review = _run(state, "Reject patch", workflow="axes", accept=False)
    diff = _exp(state, capsys, "diff", ids[0], review["run_id"])
    assert diff["a"]["rounds_used"] == diff["a"]["max_rounds"] == 2
    assert diff["b"]["status"] == "awaiting_acceptance" and not diff["b"]["all_reviews_approved"]
    assert list(diff["b"]["verdicts"].values()) == ["request-changes"] * 4
    assert diff["b"]["finding_counts"] is None and not diff["b"]["failures"]
    metrics = _metrics(state, [review["run_id"]], reviewer["digest"], group)
    assert metrics["eligible_exposures"] == metrics["verified_completion_rate"] == 1
    assert metrics["target_evaluable"] == 1 and metrics["target_failure_rate"] == 0


@requires_landlock
@pytest.mark.parametrize("node", [_LEAF, "root/write"])
def test_pending_and_completed_target_feedback_with_project_leaf_skill(lab, capsys, node):
    state, _, folder = lab
    _loop(lab)
    before, after = folder / "old/local-guide", folder / "new/local-guide"
    for path, text in ((before, "Check."), (after, "Check all callers.")):
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(f"---\nname: local-guide\ndescription: Required checks\n---\n{text}\n")
    config = folder / "config.json"
    config.write_text(json.dumps({"project": "demo", "workflow": "loop", "workflow_version": "1.0.0", "goal": "Review",
                                  "mode": "text-only", "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"}}))

    def start(selector):
        assert cli.main(["--home", str(state.root), "run", "start", str(config),
                         "--leaf-skill", f"{node}={selector}"]) == 0
        run = json.loads(capsys.readouterr().out)
        assert run["status"] == "awaiting_acceptance"
        return run

    def feedback(rid, defect="missed_check"):
        return _exp(state, capsys, "feedback", rid, "--project", "demo", "--kind", "false_approval", "--leaf", _LEAF,
                    "--defect-class", defect, "--summary", "Independent check failed", "--evidence-file", config)

    old = skills.import_bundle(state, "demo", before)
    ids = [start("project:local-guide@" + old["digest"])["run_id"] for _ in range(2)]
    for rid in ids:
        feedback(rid)
    packet = experience.inspect_incidents(state, project="demo", run_ids=ids, milestone="repair")
    group, = packet["incidents"]
    assert group["decision"] == "admitted" and group["taxonomy"] == "quality_escape"
    doc = _adopt(state, capsys, packet, (before, after), ("skill", [], 0.01), node=node)
    assert doc["target_taxonomy"] == "quality_escape"
    assert doc["activation"]["commands"] and doc["skill_source"] == "project"
    misnamed = shutil.copytree(after, folder / "candidate-v2")
    guidance = rsi_artifacts.activation(state, {**doc, "source_paths": {doc["selected_digest"]: str(misnamed)}})["activation"]
    assert not guidance["imports"] and "Rename" in guidance["next"] and "local-guide" in guidance["next"]
    new = skills.import_bundle(state, "demo", after)
    assert doc["activation"]["leaf_skill"] == "project:local-guide@" + new["digest"]
    pending = start(doc["activation"]["leaf_skill"])
    rid = pending["run_id"]
    assess = ("assess", "--id", doc["id"])
    clean = _exp(state, capsys, *assess)
    assert clean["pending_exposures"] == 1 and clean["eligible_exposures"] == clean["target_evaluable"] == 0
    pending_feedback = feedback(rid)
    engine.append_note(state, rid, "Keep checking")
    assert feedback(rid) == pending_feedback
    change = engine.set_checkpoint(state, rid, _LEAF, mode="human")
    assert not change["checkpoint_changes"][-1]["released_paused_checkpoint"]
    assert experience.show_run(state, rid)["quality_feedback"] == [pending_feedback]
    engine.record_host_check_receipt(state, rid, _host_check(), expected_round=1)
    recurrence = _exp(state, capsys, *assess)
    _assert_passive_recurrences(recurrence, 1)
    assert recurrence["pending_exposures"] == 1
    assert recurrence["status"] == "demotion_recommended" and recurrence["assessment"] == "recurrence"
    assert recurrence["eligible_exposures"] == recurrence["new_quality_escapes"] == 0
    feedback(rid, "unrelated")
    other = _exp(state, capsys, *assess)
    _assert_passive_recurrences(other, 1)
    assert other["assessment"] == "recurrence" and other["status"] == "demotion_recommended"
    assert other["new_quality_escapes"] == int(node == _LEAF)
    assert other["new_failure_classes"] == (["quality_escape"] if node == _LEAF else [])
    options = engine.DecisionOptions(expected_decision_id=pending["pending_decision"]["decision_id"])
    engine.decide_run(state, rid, "approve", options)
    assert not experience.show_run(state, rid)["quality_feedback"]
    unconfirmed = _exp(state, capsys, *assess)
    _assert_passive_recurrences(unconfirmed, 0)
    assert unconfirmed["eligible_exposures"] == 1
    assert unconfirmed["assessment"] == "insufficient_exposure"
    if node == _LEAF:
        feedback(rid, "unrelated")
        unrelated = _exp(state, capsys, *assess)
        _assert_passive_recurrences(unrelated, 0)
        assert unrelated["assessment"] == "insufficient_exposure" and unrelated["new_quality_escapes"] == 1
        assert unrelated["status"] == "demotion_recommended"
    feedback(rid)
    settled = _exp(state, capsys, *assess)
    _assert_passive_recurrences(settled, 1)
    assert settled["eligible_exposures"] == 1
    assert settled["assessment"] == "recurrence" and settled["pending_exposures"] == 0
    assert settled["new_quality_escapes"] == int(node == _LEAF)


def test_feedback_cli_seals_three_evidence_sources_and_rechecks(lab, capsys):
    state, reviewer, folder = lab
    targets = [_run(state)["run_id"] for _ in range(3)]
    pending = _run(state, "Reject patch", accept=False)
    oracle = pending["run_id"]
    regression = folder / "regression.txt"
    regression.write_text("failure 证据")
    commit = git_support.commit_files(folder / "repo", "reproduce", {"case.py": "assert False\n"})

    def record(rid, source, value, *, summary="Witnessed regression", code=0, kind="false_approval"):
        return _exp(state, capsys, "feedback", rid, "--project", "demo", "--leaf", _LEAF, "--kind", kind,
                    "--defect-class", "duplicate_entry", "--summary", summary, "--evidence-" + source, value, code=code)

    assert "distinct" in record(targets[0], "run", targets[0], code=2)
    assert "verdict" in record(oracle, "file", regression, code=2)
    assert "verdict" in record(targets[1], "file", regression, code=2, kind="false_positive")
    assert "Git" in record(targets[0], "commit", "f" * 40, code=2)
    first = record(targets[0], "run", oracle)
    assert first == record(targets[0], "run", oracle)
    assert "Conflicting" in record(targets[0], "run", oracle, summary="changed", code=2)
    single, = experience.cluster_failures(state)["clusters"]
    assert single["distinct_runs"] == 1 and not single["actionable"]
    older = experience.find_observed_cluster(state, project="demo", cluster_key=single["cluster_key"], max_runs=1)
    assert older and older["seq"] == first["id"]
    file = record(targets[1], "file", regression, summary="Different prose")
    record(targets[2], "commit", commit)
    packet = experience.inspect_incidents(state, project="demo", run_ids=targets, milestone="post")
    group, = packet["incidents"]
    assert group["signature"] == "false_approval:duplicate_entry:review"
    assert group["decision"] == "admitted" and group["distinct_runs"] == 3
    assert not _exp(state, capsys, "decisions")["decisions"]
    assert not _exp(state, capsys, "show", targets[1])["decisions"]
    assert _exp(state, capsys, "diff", targets[0], oracle)["a"]["quality_feedback"] == [first]
    refs = [ref for ref in packet["evidence_refs"] if ref["kind"].startswith("feedback")]
    assert len(refs) == 6
    regression.unlink()
    for ref in refs:
        data = _exp(state, capsys, "read", ref["run_id"], "--ref", ref["ref_id"])
        assert data["source_trust"] == "operator_feedback_evidence" and data["slice_sha256"] == ref["sha256"]
    metrics = _metrics(state, targets, reviewer["digest"], group)
    _assert_passive_recurrences(metrics, 3)
    assert metrics["eligible_exposures"] == 3 and metrics["new_failure_classes"] == ["quality_escape"]
    verify = incident_clusters.verify_triage_evidence
    reader = observer_input.read_incident_projection
    assert set(verify(state, packet, group["cluster_key"], read_projection=reader)) == {r["ref_id"] for r in refs}
    engine.append_note(state, oracle, "Investigate")
    assert record(targets[0], "run", oracle) == first
    options = engine.DecisionOptions(expected_decision_id=pending["pending_decision"]["decision_id"])
    engine.decide_run(state, oracle, "abort", options)
    assert not experience.show_run(state, targets[0])["quality_feedback"]
    assert experience.find_observed_cluster(state, project="demo", cluster_key=group["cluster_key"],
                                            run_id=targets[0]) is None
    dismissed = _exp(state, capsys, "dismiss", "--project", "demo", "--cluster", group["cluster_key"], "--run", targets[1])
    assert dismissed["observed_in"]["seq"] == file["id"]
    replacement = record(targets[0], "commit", commit)
    assert experience.show_run(state, targets[0])["quality_feedback"] == [replacement]
    record(targets[2], "run", oracle, kind="escaped_defect")
    with pytest.raises(ValueError, match="inventory"):
        verify(state, packet, group["cluster_key"], read_projection=reader)
    with state.transaction() as db:
        db.execute("UPDATE artifact_blobs SET inline_blob=zeroblob(size) WHERE sha256=?", (file["evidence"]["blob"],))
    regression.write_text("failure 证据")
    assert "Artifact digest mismatch" in record(targets[1], "file", regression, summary="Different prose", code=2)
    with pytest.raises(ValueError, match="digest"):
        experience.cluster_failures(state)


def test_feedback_requires_full_sha256_commit(request, monkeypatch, capsys):
    monkeypatch.setenv("GIT_DEFAULT_HASH", "sha256")
    state, _, folder = request.getfixturevalue("lab")
    commit = git_support.commit_files(folder / "repo", "reproduce", {"case.py": "assert False\n"})
    assert len(commit) == 64
    args = ["feedback", _run(state)["run_id"], "--project", "demo", "--leaf", _LEAF, "--kind", "false_approval",
            "--defect-class", "missing_check", "--summary", "Incorrectly approved", "--evidence-commit"]
    assert "full Git commit ID" in _exp(state, capsys, *args, commit[:40], code=2)
    assert _exp(state, capsys, *args, commit)["evidence"]["commit"] == commit


def _host_check():
    return {"check_id": "pytest-unit", "status": "passed", "subject_digest": "a" * 40}


def _failed_refs(state, capsys, rid, aid):
    view = _exp(state, capsys, "show", rid)
    attempt = next(a for a in view["attempts"] if a["attempt"] == aid)
    assert attempt["verified"] and attempt["status"] == "failed" and attempt["provider_status"] == "succeeded"
    assert attempt["failure_kind"] == "incomplete_evidence_delivery" and attempt["result_name"] == "result.json"
    assert 0 < len(attempt["failure_diagnostic"].encode()) <= 2048
    packet = _exp(state, capsys, "inspect", "--project", "demo", "--run", rid, "--milestone", "delivery")
    refs = {ref["kind"]: ref for ref in view["evidence_refs"] if ref["key"] == aid}
    folder = state.root / "runs"
    paths = {"result": folder / aid / "result.json", "timing": folder / aid / "stage-timing.json",
             "prompt": folder / (aid + ".protocol") / "prompt.txt"}
    for kind, path in paths.items():
        ref = refs[kind]
        assert {"run_id": rid, **ref} in packet["evidence_refs"]
        raw = path.read_bytes()
        assert ref["sha256"] == sha256_bytes(raw)
        data = _exp(state, capsys, "read", rid, "--ref", ref["ref_id"], "--length", 65536)
        assert data["slice_sha256"] == ref["sha256"]
    return refs


def _check_coverage_ref(state, capsys, rid, aid, feedback, expected_read):
    view = _exp(state, capsys, "show", rid)
    assert view["quality_feedback"] == [feedback]
    raw = observer_input.read_incident_projection(state, rid)
    assert feedback["snapshot"]["projection_sha256"] == canonical_sha256({k: v for k, v in raw.items() if k != "fencing_epoch"})
    assert all("mcp_coverage" not in a for a in raw["attempts"])
    summaries = {a["attempt"]: a["mcp_coverage"] for a in view["attempts"]}
    total = len(b"Required review material")
    assert summaries[aid]["available"] and summaries[aid]["missing_bytes"] == total - expected_read
    assert summaries[aid]["native_matched_covered_bytes"] == expected_read
    assert sum(row["native_matched_covered_bytes"] for row in summaries.values()) == total + expected_read
    ref, = [r for r in view["evidence_refs"] if r["kind"] == "mcp_coverage"]
    narrow = _exp(state, capsys, "show", rid, "--attempt", aid)
    assert ref in narrow["evidence_refs"]
    read = ["read", rid, "--ref", ref["ref_id"]]
    first = _exp(state, capsys, *read, "--length", "57")
    assert first["next_offset"] == 57
    second = _exp(state, capsys, *read, "--offset", first["next_offset"], "--length", 65536)
    document = (first["content"] + second["content"]).encode()
    assert sha256_bytes(document) == ref["sha256"] and second["next_offset"] is None
    reports = json.loads(document)["attempts"]
    assert {r["attempt"] for r in reports} == summaries.keys()
    assert all(r["scope_sha256"] and r["receipt_sha256"] and r["resources"] for r in reports)
    grep = _exp(state, capsys, *read, "--grep", "scope_sha256")
    assert grep["content"].count("scope_sha256") == len(reports)
    assert "Unknown evidence reference" in _exp(state, capsys, "read", rid, "--ref", "1" * 64, code=2)


@requires_landlock
@pytest.mark.parametrize("spans", [(), ((6, 10), (0, 4))])
def test_native_failed_reviewer_retry_preserves_receipts(lab, monkeypatch, capsys, source_task_mcp, spans):
    state, _, folder = lab
    pair = _bundles(lab)["agent"]
    seeds = [_run(state, "Invalid reply")["run_id"] for _ in range(2)]
    packet = experience.inspect_incidents(state, project="demo", run_ids=seeds, milestone="retry")
    adopted = _adopt(state, capsys, packet, pair, ("agent", [], 0.01))
    reviewer = wf.ref(agents.import_bundle(state, pair[1]), "agent")
    require_operator_ingestion(monkeypatch)
    evidence = folder / "required.txt"
    evidence.write_text("Required review material")
    calls = []

    def command(self, request):
        calls.append(request.role)
        reply = {"summary": "Checked 验证", "decision": "approve", "artifacts": {"response": "Evidence"}}
        return workspace_reply(request, reply, operator_spans=spans if len(calls) == 2 else None,
                               usage={"input_tokens": 300, "output_tokens": 40, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 340})

    monkeypatch.setattr(AntigravityBackend, "command", command)
    workflow = wf.definition("review", [wf.leaf("audit", reviewer),
                                        {**wf.leaf("second", reviewer), "depends_on": ["audit"]}])
    wf.imported(lab, {**workflow, "version": "2.0.0"})
    config = {"project": "demo", "workflow": "review", "workflow_version": "2.0.0", "goal": "Review", "mode": "task-mcp",
              "routing": {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
                          "allow_provider_switch": True, "backend_reason": "Exercise scoped native review"}}
    failed = engine.start_run(state, raw_config=config, options=engine.StartOptions(evidence_files=(evidence,)))
    rid = failed["run_id"]
    assert failed["status"] == "failed", failed.get("stop_reason")
    aid = failed["node_states"]["root/second"]["last_run_id"]
    refs = _failed_refs(state, capsys, rid, aid)
    oracle = _run(state)["run_id"]
    args = ["--project", "demo", "--kind", "false_approval", "--leaf", _LEAF, "--defect-class", "missing_check",
            "--summary", "Independent check failed"]
    target_feedback = _exp(state, capsys, "feedback", rid, *args, "--evidence-file", evidence)
    _check_coverage_ref(state, capsys, rid, aid, target_feedback, sum(end - start for start, end in spans))
    original = _exp(state, capsys, "feedback", oracle, *args, "--evidence-run", rid)
    engine.append_note(state, rid, "Retry after review")
    with pytest.raises(engine.AutopilotConflictError, match="Cannot modify checkpoints"):
        engine.set_checkpoint(state, rid, _LEAF, mode="human")
    with pytest.raises(engine.AutopilotConflictError, match="Cannot record host check"):
        engine.record_host_check_receipt(state, rid, _host_check(), expected_round=1)
    observed = _exp(state, capsys, "diff", rid, oracle)
    assert observed["a"]["quality_feedback"] == [target_feedback] and observed["b"]["quality_feedback"] == [original]
    assert cli.main(["--home", str(state.root), "run", "advance", rid, "--retry-failed"]) == 0
    recovered = json.loads(capsys.readouterr().out)
    assert len(calls) == 3 and recovered["status"] == "awaiting_acceptance"
    assert _failed_refs(state, capsys, rid, aid) == refs
    options = engine.DecisionOptions(expected_decision_id=recovered["pending_decision"]["decision_id"])
    assert engine.decide_run(state, rid, "approve", options)["status"] == "completed"
    assert _failed_refs(state, capsys, rid, aid) == refs
    diff = _exp(state, capsys, "diff", rid, oracle)
    assert not diff["a"]["quality_feedback"] and not diff["b"]["quality_feedback"]
    assert all(g["taxonomy"] != "quality_escape" for g in _exp(state, capsys, "failures")["clusters"])
    metrics = _exp(state, capsys, "assess", "--id", adopted["id"])
    assert metrics["eligible_exposures"] == 1 and not metrics["new_quality_escapes"]
    fresh = _exp(state, capsys, "feedback", oracle, *args, "--evidence-run", rid)
    assert fresh != original and experience.show_run(state, oracle)["quality_feedback"] == [fresh]
    output = state.root / "runs" / aid / "result.json"
    raw = output.read_bytes()
    pos = raw.index("验".encode())
    data = _exp(state, capsys, "read", rid, "--ref", refs["result"]["ref_id"], "--length", pos + 1)
    assert data["next_offset"] == pos and data["content"].encode() == raw[:pos]
    output.chmod(0o600)
    output.write_bytes(b"tampered")
    assert "reference" in _exp(state, capsys, "read", rid, "--ref", refs["result"]["ref_id"], code=2)


def test_quality_reducer_does_not_promote_tightened_or_review_only():
    details = {"kind": "final_acceptance", "round": 1, "max_rounds": 1, "has_revision_producer": True,
               "workflow_id": "loop", "loop_stop_reason": "max_rounds", "all_reviews_approved": False,
               "operator_tightened": True, "rejected_reviewers": ["root/audit"], "acceptance_command_passed": None}

    def stream(**changes):
        return incident_clusters.failures([{"run_id": "a", "event": "checkpoint_waiting", "seq": 4,
                                             "details": {**details, **changes}}])

    group, = incident_clusters.clusters([("a", stream()), ("b", stream())], "signature")
    assert group["operator_tightened"] and not group["actionable"]
    assert not list(stream(has_revision_producer=False))
    assert not list(stream(rejected_reviewers=[]))
    row, = stream(rejected_reviewers=[], loop_stop_reason=None, acceptance_command_passed=False)
    assert row["signature"] == "non_convergence:loop:acceptance_failed:acceptance_command"


def test_decision_pauses_and_aborts_require_a_dispatched_artifact(base):
    state, reviewer, _ = base
    digest = reviewer["digest"]
    doc = {"project": "demo", "adopted_at": "2000-01-01T00:00:00+00:00", "artifact_kind": "agent",
           "selected_digest": digest, "applicability_scope": {}, "target_family_key": incident_clusters.incident_family_key(
               {"taxonomy": "budget_exhausted", "node": _LEAF, "signature": "wall timeout"}), "failure_classes": []}
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES(?,?)", ("demo", '{"id":"demo"}'))
        for index, kind in enumerate(("budget_exhausted", "provider_quota_exhausted", "manual", "abort")):
            stamp = now()
            status = "aborted" if kind == "abort" else "awaiting_decision"
            rid = str(index) * 16
            run = {"pending_decision": {"kind": kind}, "created_at": stamp, "project": "demo", "run_id": rid}
            db.execute("INSERT INTO autopilot_runs(run_id,project,status,document,updated_at) VALUES(?,?,?,?,?)",
                       (rid, "demo", status, json.dumps(run), stamp))

    def reader(*args, **kwargs):
        return {"dispatched_leaves": [_LEAF], "agent_digests": {_LEAF: digest}, "completeness": "verified", "attempts": []}

    metrics = incident_clusters.adoption_metrics(state, doc, None, reader)
    assert metrics["eligible_exposures"] == 3 and metrics["pending_exposures"] == 1
    assert metrics["verified_completion_rate"] == 0
    absent = incident_clusters.adoption_metrics(state, {**doc, "artifact_kind": "file"}, None, reader)
    assert absent["exposure_unverifiable"] and not absent["eligible_exposures"]


def test_misbound_bundle_is_rejected_before_reserving(lab):
    state, _, _ = lab
    failed = [_run(state, "Invalid reply") for _ in range(2)]
    packet = experience.inspect_incidents(state, project="demo", run_ids=[r["run_id"] for r in failed], milestone="misbound")
    digest = packet["runs"][0]["agent_digests"][_LEAF]
    with pytest.raises(ValueError, match="unwitnessed incumbent"):
        _propose(state, packet, "workflow", digest, 0.05)
    with state.connect() as db:
        assert not db.execute("SELECT 1 FROM optimizations").fetchone()


@pytest.mark.parametrize("reopen", [False, True])
def test_native_cancelled_sibling_on_quota_pause_and_abort(lab, reopen):
    state, reviewer, folder = lab
    wf.imported(lab, wf.definition("parallel", [wf.leaf("audit", reviewer), wf.leaf("sibling", reviewer)]))
    (folder / "codex").write_text(f"""#!{sys.executable}
import json, pathlib, sys, time
task = sys.stdin.read()
marker = pathlib.Path(__file__).with_suffix(".ready")
print(json.dumps({{'type':'thread.started','thread_id':'quota'}}), flush=True)
if "Target Leaf: root/audit" in task:
    deadline = time.monotonic() + 30
    while not marker.exists():
        if time.monotonic() >= deadline:
            sys.exit("Timed out waiting for sibling readiness at " + str(marker))
        time.sleep(.05)
    print(json.dumps({{'type':'turn.failed','usage':{{'input_tokens':300,'output_tokens':40}},
                      'error':{{'message':"You've hit your usage limit. Try again later."}}}}))
    sys.exit(1)
protocol = pathlib.Path(sys.argv[sys.argv.index('--output-last-message')+1]).parent
ready = marker.with_suffix(".tmp")
ready.write_text(protocol.stem)
ready.rename(marker)
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    time.sleep(.1)
sys.exit("Sibling cancellation watchdog expired")
""")
    tick = 1000.0

    def exhaust(event):
        nonlocal tick
        if reopen and event["event"] == "leaf_failed":
            tick = 1059.5

    config = {"project": "demo", "workflow": "parallel", "workflow_version": "1.0.0", "goal": "Review", "mode": "text-only",
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"},
              "budget": {"wall_seconds": 60, "max_concurrency": 2}}
    start = engine.StartOptions(clock=lambda: tick, on_event=exhaust)
    run = engine.start_run(state, raw_config=config, options=start)
    marker = folder / "codex.ready"
    assert marker.is_file(), run["stop_reason"]
    sibling = run["node_states"]["root/sibling"]
    assert sibling["last_run_id"] and marker.read_text() == sibling["last_run_id"]
    assert run["status"] == "awaiting_decision", run["stop_reason"]
    assert run["pending_decision"]["kind"] == "provider_quota_exhausted"
    assert sibling["status"] == "cancelled"
    rid = run["run_id"]
    if reopen:
        decision = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"], clock=start.clock)
        run = engine.decide_run(state, rid, "retry", decision)
        assert run["pending_decision"]["kind"] == "budget_exhausted"
        assert run["pending_decision"]["node"] is None
        assert run["pending_decision"]["reason"] == "batch_wall_timeout"
        for node_path in (_LEAF, "root/sibling"):
            pending = run["node_states"][node_path]
            assert pending["status"] == "pending" and pending["last_run_id"] is None
    for status in ("awaiting_decision", "aborted"):
        projection = observer_input.read_incident_projection(state, rid)
        assert projection["status"] == status and projection["completeness"] == "verified"
        attempt, = [a for a in projection["attempts"] if a["node"] == "root/sibling"]
        assert attempt["attempt"] == sibling["last_run_id"] and attempt["status"] == "cancelled"
        assert projection["dispatched_leaves"] == [_LEAF, "root/sibling"]
        group = experience.cluster_failures(state)["clusters"][0]
        assert _metrics(state, [rid], reviewer["digest"], group)["eligible_exposures"] == 1
        if status == "awaiting_decision":
            options = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"])
            engine.decide_run(state, rid, "abort", options)


def _incident_workflow(lab, capsys, *, writer=False):
    state, _, folder = lab
    pair = _bundles(lab)["agent"]
    seeds = [_run(state, "Invalid reply")["run_id"] for _ in range(2)]
    packet = experience.inspect_incidents(state, project="demo", run_ids=seeds, milestone="timeout")
    adopted = _adopt(state, capsys, packet, pair, ("agent", [], 0.01))
    reviewer = wf.ref(agents.import_bundle(state, pair[1]), "agent")
    first = wf.leaf("audit", reviewer)
    second = {**wf.leaf("second", reviewer), "depends_on": ["audit"]}
    config = {"project": "demo", "workflow": "review", "workflow_version": "2.0.0", "goal": "Review", "mode": "text-only",
              "budget": {"wall_seconds": 60, "max_rounds": 2},
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"}}
    if writer:
        first["permissions"]["read"].remove("workspace")
        ref = wf.ref(agents.import_bundle(state, wf.EXAMPLES / "agents/validation-implementer"), "agent")
        second.update(ref=ref, role="implementer", permissions={**wf.READ, "write": ["workspace"], "shell": True})
        config["workspace_dir"] = str(folder / "repo")
        config["routing"]["node_overrides"] = {
            "root/second": {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
        }
    workflow = wf.definition("review", [first, second])
    if writer:
        workflow["permissions"] = second["permissions"]
    wf.imported(lab, {**workflow, "version": "2.0.0"})
    return adopted["id"], config


def _assess_pause_and_abort(state, capsys, run, adoption):
    rid = run["run_id"]
    for status in ("awaiting_decision", "aborted"):
        projection = observer_input.read_incident_projection(state, rid)
        assert projection["status"] == status and projection["completeness"] == "verified"
        audit = run["node_states"][_LEAF]
        assert any(a["attempt"] == audit["last_run_id"] and a["verified"] and a["status"] == "completed"
                   for a in projection["attempts"])
        metrics = _exp(state, capsys, "assess", "--id", adoption)
        assert metrics["eligible_exposures"] == 1 and not metrics["verified_completions"]
        yield projection
        if status == "awaiting_decision":
            options = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"])
            engine.decide_run(state, rid, "abort", options)


@requires_landlock
@pytest.mark.parametrize("scenario", ["first", "reserved", "round_two", "reopen", "transport", "writer"])
def test_prelaunch_timeout_preserves_completed_exposure_on_pause_and_abort(lab, capsys, scenario, request):
    state, _, folder = lab
    if scenario == "writer":
        staged = request.getfixturevalue("source_task_mcp")
        # Isolated probes must use the staged checkout even when another installation is visible.
        (folder / "ergora.py").write_text("raise RuntimeError('unexpected import from cwd')\n")
        origin = subprocess.check_output(
            [sys.executable, "-I", "-c", "import ergora; print(ergora.__file__)"],
            cwd=folder, env={**os.environ, "PYTHONPATH": str(folder)}, text=True,
        )
        assert Path(origin.strip()).is_relative_to(staged)
    adoption, config = _incident_workflow(lab, capsys, writer=scenario == "writer")
    tick = 1000.0
    target_round = 2 if scenario == "round_two" else 1
    reserved = scenario in ("reserved", "writer")
    trigger = "leaf_dispatched" if reserved else "leaf_completed"
    if scenario in ("reopen", "transport"):
        config["goal"] = "Drop stream" if scenario == "transport" else "Fail second"
        trigger = "leaf_failed"

    events = []

    def exhaust(event):
        nonlocal tick
        events.append(event["event"])
        details = event["details"]
        target = _LEAF if trigger == "leaf_completed" else "root/second"
        if (event["event"] == trigger and details["node"] == target
                and details.get("agent_run_id") and details["round"] == target_round):
            tick += 61 if trigger == "leaf_dispatched" else 59.5

    options = engine.StartOptions(clock=lambda: tick, on_event=exhaust)
    run = engine.start_run(state, raw_config=config, options=options)
    rid = run["run_id"]
    if scenario == "round_two":
        assert run["status"] == "awaiting_acceptance"
        decision = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"],
                                          clock=options.clock, on_event=exhaust, note="Repeat the review")
        run = engine.decide_run(state, rid, "revise", decision)
    if scenario == "reopen":
        assert run["status"] == "failed"
        run = engine.retry_failed_run(state, rid, clock=options.clock)
    if scenario == "transport":
        assert events[events.index("transport_retry") + 1] == "leaf_failed"
    assert run["round"] == target_round and run["status"] == "awaiting_decision", run.get("stop_reason")
    assert run["pending_decision"]["kind"] == "budget_exhausted"
    failed = run["node_states"]["root/second"]
    assert failed["status"] == "failed" and failed["timeout_reason"] == "wall_timeout"
    assert failed["attempts"] == int(scenario != "first") and (failed["last_run_id"] is not None) == reserved
    if reserved:
        assert "exhausted before leaf launch" in run["stop_reason"]
    for projection in _assess_pause_and_abort(state, capsys, run, adoption):
        second = [a for a in projection["attempts"] if a["node"] == "root/second"]
        assert len(second) == failed["attempts"] and not projection["captures"]
        if scenario in ("transport", "reopen", "round_two"):
            assert projection["dispatched_leaves"] == [_LEAF, "root/second"]
            assert second[0]["status"] == ("completed" if scenario == "round_two" else "failed")
        else:
            assert projection["dispatched_leaves"] == [_LEAF]
            assert all(a["launched"] is False for a in second)
    if not reserved:
        with state.transaction() as db:
            db.execute("""UPDATE autopilot_events SET document=json_set(document,'$.details.timeout_reason','leaf_timeout')
                          WHERE run_id=? AND event='leaf_failed' AND json_extract(document,'$.details.agent_run_id') IS NULL""", (rid,))
        assert observer_input.read_incident_projection(state, rid)["completeness"] == "incomplete"
    if scenario == "writer":
        assert not failed.get("workspace_artifact") and not failed.get("workspace_receipt")
        report = state.root / "autopilot/runs" / rid / "artifacts/workspace" / f"ws-{failed['last_run_id']}.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("Unexpected workspace report")
        assert observer_input.read_incident_projection(state, rid)["completeness"] == "incomplete"


@requires_landlock
def test_repeated_quota_pause_preserves_unmetered_retry(lab, capsys):
    state, _, _ = lab
    adoption, config = _incident_workflow(lab, capsys)
    first = engine.start_run(state, raw_config={**config, "goal": "Hit quota"})
    assert first["pending_decision"]["kind"] == "provider_quota_exhausted"
    prior = first["node_states"]["root/second"]["last_run_id"]
    options = engine.DecisionOptions(expected_decision_id=first["pending_decision"]["decision_id"])
    again = engine.decide_run(state, first["run_id"], "retry", options)
    assert again["pending_decision"]["kind"] == "provider_quota_exhausted"
    assert again["node_states"]["root/second"]["last_run_id"] != prior
    for projection in _assess_pause_and_abort(state, capsys, again, adoption):
        retry, = [a for a in projection["attempts"] if a["attempt"] == prior]
        assert retry["verified"] and retry["status"] == "failed" and retry["tokens"] is None
        latest = again["node_states"]["root/second"]["last_run_id"]
        assert any(a["attempt"] == latest and a["verified"] and a["tokens"] is None for a in projection["attempts"])


@pytest.fixture
def writer_workflow(lab, capsys, monkeypatch, source_task_mcp):
    adoption, config = _incident_workflow(lab, capsys, writer=True)

    def command(self, request):
        return workspace_reply(request, {"summary": "Done", "artifacts": {"response": "Checked"}},
                               usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120})

    monkeypatch.setattr(AntigravityBackend, "command", command)
    return lab[0], adoption, config


@requires_landlock
def test_launched_writer_requires_workspace_capture(writer_workflow, capsys):
    state, adoption, config = writer_workflow
    run = engine.start_run(state, raw_config=config)
    rid = run["run_id"]
    before = observer_input.read_incident_projection(state, rid)
    capture, = before["captures"]
    assert before["completeness"] == "verified" and capture["status"] == "verified"
    receipt = state.root / "autopilot/runs" / rid / "artifacts/workspace" / f"ws-{capture['attempt']}.receipt.json"
    receipt.unlink()
    assert observer_input.read_incident_projection(state, rid)["completeness"] == "incomplete"
    assert not _exp(state, capsys, "assess", "--id", adoption)["eligible_exposures"]


@requires_landlock
def test_transport_retry_paused_for_headroom(lab, capsys):
    state, _, _ = lab
    adoption, config = _incident_workflow(lab, capsys)
    config["budget"]["min_leaf_start_seconds"] = 10
    tick = 1000.0

    def exhaust(event):
        nonlocal tick
        if event["event"] == "leaf_failed":
            tick += 55

    start = engine.StartOptions(clock=lambda: tick, on_event=exhaust)
    run = engine.start_run(state, raw_config={**config, "goal": "Drop stream"}, options=start)
    assert run["pending_decision"]["reason"] == "insufficient_leaf_headroom"
    node = run["node_states"]["root/second"]
    assert node["status"] == "pending" and node["last_run_id"] is None and node["transport_retry_round"] == 1
    for projection in _assess_pause_and_abort(state, capsys, run, adoption):
        prior, = [a for a in projection["attempts"] if a["node"] == "root/second"]
        assert prior["verified"] and prior["status"] == "failed" and prior["tokens"] == 340
    rid = run["run_id"]
    with state.transaction() as db:
        db.execute("""UPDATE autopilot_events SET document=json_set(document,'$.details.round',2)
                      WHERE run_id=? AND event='checkpoint_waiting'""", (rid,))
    assert observer_input.read_incident_projection(state, rid)["completeness"] == "incomplete"


@requires_landlock
def test_overwritten_writer_reservation_requires_absent_capture(writer_workflow, capsys):
    state, adoption, config = writer_workflow
    tick = 1000.0

    def exhaust(event):
        nonlocal tick
        if event["event"] == "leaf_dispatched" and event["details"]["node"] == "root/second":
            tick += 61

    start = engine.StartOptions(clock=lambda: tick, on_event=exhaust)
    run = engine.start_run(state, raw_config=config, options=start)
    rid = run["run_id"]
    prior = run["node_states"]["root/second"]["last_run_id"]
    assert prior and "exhausted before leaf launch" in run["stop_reason"]
    decision = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"], clock=start.clock, wall_seconds=180)
    resumed = engine.decide_run(state, rid, "extend", decision)
    assert resumed["status"] == "awaiting_acceptance" and resumed["round"] == 1
    view = observer_input.read_incident_projection(state, rid)
    assert view["completeness"] == "verified"
    assert [c["attempt"] for c in view["captures"]] == [resumed["node_states"]["root/second"]["last_run_id"]]
    assert any(a["attempt"] == prior and a["launched"] is False for a in view["attempts"])
    assert _exp(state, capsys, "assess", "--id", adoption)["pending_exposures"] == 1
    for name in (f"ws-{prior}.md", f"ws-{prior}.receipt.json", f"accept-{prior}.outcome.json"):
        path = state.root / "autopilot/runs" / rid / "artifacts/workspace" / name
        path.write_text("Unexpected capture")
        assert observer_input.read_incident_projection(state, rid)["completeness"] == "incomplete"
        assert not _exp(state, capsys, "assess", "--id", adoption)["pending_exposures"]
        path.unlink()


@requires_landlock
def test_contended_writer_preserves_review_exposure(writer_workflow, capsys):
    state, adoption, config = writer_workflow
    with ws_identity.workspace_lock(Path(config["workspace_dir"])):
        run = engine.start_run(state, raw_config=config)
    rid = run["run_id"]
    assert run["status"] == "failed" and "active writer" in run["stop_reason"]
    writer = run["node_states"]["root/second"]
    assert writer["last_run_id"] is writer["timeout_reason"] is None and writer["attempts"] == 0
    view = observer_input.read_incident_projection(state, rid)
    assert view["completeness"] == "verified" and view["dispatched_leaves"] == [_LEAF]
    assert view["workflow_digest"] is not None
    assert not observer_input.lesson_evidence(state, "demo", rid, view["workflow_digest"])["verified"]
    assert _exp(state, capsys, "assess", "--id", adoption)["eligible_exposures"] == 1
    with state.transaction() as db:
        db.execute("""UPDATE autopilot_events SET document=json_set(document,'$.details.error','different refusal')
                      WHERE run_id=? AND event='leaf_failed'""", (rid,))
    assert observer_input.read_incident_projection(state, rid)["completeness"] == "incomplete"


@requires_landlock
def test_acceptance_command_alone_detects_non_convergence(writer_workflow, monkeypatch, capsys):
    state, adoption, config = writer_workflow
    use_host_acceptance_abi(monkeypatch)
    ids = []
    for code in (1, 0):
        command = {"argv": [str(Path(sys.executable).resolve()), "-I", "-S", "-c", f"raise SystemExit({code})"]}
        run = engine.start_run(state, raw_config={**config, "acceptance_command": command})
        assert run["status"] == "awaiting_acceptance", run["stop_reason"]
        check = run["node_states"]["root/second"]["workspace_receipt"]["acceptance_check"]
        assert check["exit_code"] == code and check["passed"] is (code == 0)
        ids.append(run["run_id"])
    diff = _exp(state, capsys, "diff", *ids)
    failed, passed = diff["a"], diff["b"]
    assert all(side["all_reviews_approved"] and side["verdicts"] == {_LEAF: "approve"} for side in (failed, passed))
    assert failed["acceptance_command_passed"] is False and passed["acceptance_command_passed"] is True
    incident, = failed["failures"]
    assert incident["taxonomy"] == "quality_non_convergence" and not passed["failures"]
    assert incident["signature"] == "non_convergence:review:acceptance_failed:acceptance_command"
    metrics = _exp(state, capsys, "assess", "--id", adoption)
    assert metrics["eligible_exposures"] == metrics["pending_exposures"] == 1
    assert metrics["verified_completions"] == 0 and metrics["new_failure_classes"] == ["quality_non_convergence"]


def test_operator_tightened_stays_frozen_when_preset_defaults_change_on_readback(lab, capsys, monkeypatch):
    from ergora.autopilot.policy import profiles
    from ergora.autopilot.settlement import _pauses

    state, reviewer, _ = lab
    _loop(lab)
    tightened = _run(state, "Reject patch", workflow="loop", budget={"max_rounds": 1}, accept=False)
    assert tightened["admission"]["default_max_rounds_exceeds_one"] is True
    assert experience.show_run(state, tightened["run_id"])["incidents"][0]["operator_tightened"] is True

    # Even if today's preset defaults change to max_rounds=1, historical readback preserves operator_tightened=True.
    real_defaults = profiles._workflow_defaults
    monkeypatch.setattr(profiles, "_workflow_defaults", lambda kind: {**real_defaults(kind), "max_rounds": 1})
    view = observer_input.read_incident_projection(state, tightened["run_id"])
    assert view["outcome"]["operator_tightened"] is True
    shown = experience.show_run(state, tightened["run_id"])
    assert shown["incidents"][0]["operator_tightened"] is True
    groups = _exp(state, capsys, "failures", "--project", "demo")["clusters"]
    group, = [g for g in groups if g["taxonomy"] == "quality_non_convergence"]
    assert group["operator_tightened"] is True and group["actionable"] is False

    # Conversely, a run admitted with default max_rounds=1 stays operator_tightened=False if defaults later exceed 1.
    monkeypatch.setattr(profiles, "_workflow_defaults", real_defaults)
    wf.imported(lab, wf.definition("single-review", [wf.leaf("audit", reviewer)]))
    review_run = _run(state, "Reject patch", workflow="single-review", budget={"max_rounds": 1}, accept=False)
    # Explicitly freeze as a single-round default (e.g., review-leaves preset) and verify catalog drift cannot flip it.
    review_run["admission"]["default_max_rounds_exceeds_one"] = False
    monkeypatch.setattr(profiles, "_workflow_defaults", lambda kind: {**real_defaults(kind), "max_rounds": 6})
    facts = _pauses.quality_facts(review_run, review_run["acceptance_report"], review_run["leaves"])
    assert facts["operator_tightened"] is False

    # Legacy settled run lacking default_max_rounds_exceeds_one recovers historical operator_tightened from its
    # corroborated final_acceptance checkpoint instead of recalculating from today's preset catalog.
    with state.transaction() as db:
        db.execute(
            "UPDATE autopilot_runs SET document=json_remove(document, '$.admission.default_max_rounds_exceeds_one') WHERE run_id=?",
            (tightened["run_id"],),
        )
    monkeypatch.setattr(profiles, "_workflow_defaults", lambda kind: {**real_defaults(kind), "max_rounds": 1})
    legacy_view = observer_input.read_incident_projection(state, tightened["run_id"])
    assert legacy_view["completeness"] == "verified"
    assert legacy_view["outcome"]["operator_tightened"] is True
    legacy_shown = experience.show_run(state, tightened["run_id"])
    assert legacy_shown["incidents"][0]["operator_tightened"] is True
    legacy_groups = _exp(state, capsys, "failures", "--project", "demo")["clusters"]
    legacy_group, = [g for g in legacy_groups if g["taxonomy"] == "quality_non_convergence"]
    assert legacy_group["operator_tightened"] is True and legacy_group["actionable"] is False

    # If a legacy settled run has neither the frozen admission key nor a corroborated checkpoint boolean,
    # readback preserves three-valued operator_tightened=None and NEVER turns unknown history actionable.
    from ergora.autopilot.coordination import _incident_projection
    from ergora.improvement import incident_clusters

    legacy_facts = _pauses.quality_facts(
        {**tightened, "admission": {k: v for k, v in tightened["admission"].items() if k != "default_max_rounds_exceeds_one"}},
        tightened["acceptance_report"],
        tightened["leaves"],
        allow_catalog_fallback=False,
    )
    assert legacy_facts["operator_tightened"] is None
    assert _incident_projection._corroborated_legacy_tightened(tightened, legacy_facts, False, []) is None

    # Create a second one-round rejected run and strip BOTH admission key AND checkpoint operator_tightened
    # on BOTH runs; neither show_run nor exp failures may coerce unknown to False or mark the cluster actionable!
    monkeypatch.setattr(profiles, "_workflow_defaults", real_defaults)
    tightened2 = _run(state, "Reject patch second", workflow="loop", budget={"max_rounds": 1}, accept=False)
    for rid in (tightened["run_id"], tightened2["run_id"]):
        with state.transaction() as db:
            db.execute(
                "UPDATE autopilot_runs SET document=json_remove(document, '$.admission.default_max_rounds_exceeds_one') WHERE run_id=?",
                (rid,),
            )
            db.execute(
                """UPDATE autopilot_events
                   SET document=json_remove(document, '$.details.operator_tightened')
                   WHERE run_id=? AND event='checkpoint_waiting'""",
                (rid,),
            )

    monkeypatch.setattr(profiles, "_workflow_defaults", lambda kind: {**real_defaults(kind), "max_rounds": 1})
    for rid in (tightened["run_id"], tightened2["run_id"]):
        unknown_proj = observer_input.read_incident_projection(state, rid)
        assert unknown_proj["completeness"] == "verified"
        assert unknown_proj["outcome"]["operator_tightened"] is None
        assert unknown_proj["outcome"]["operator_tightened_status"] == "unavailable"
        unknown_shown = experience.show_run(state, rid)
        assert [i for i in unknown_shown["incidents"] if i["taxonomy"] == "quality_non_convergence"] == []

    unknown_clusters = _exp(state, capsys, "failures", "--project", "demo")["clusters"]
    assert all(
        not (g["taxonomy"] == "quality_non_convergence" and g["actionable"])
        for g in unknown_clusters
    )

    # Direct three-valued cluster reduction: None is never coerced to False or counted toward actionable=True.
    base_item = {
        "taxonomy": "quality_non_convergence",
        "node": None,
        "signature": "non_convergence:loop:max_rounds:root/review",
        "failure_kind": "max_rounds",
        "project": "demo",
        "workflow_id": "loop",
        "workflow_version": "1",
        "workflow_root_digest": "0" * 64,
        "workflow_unattributed": False,
    }
    both_unknown, = incident_clusters.clusters(
        [("r1", [{**base_item, "operator_tightened": None}]), ("r2", [{**base_item, "operator_tightened": None}])],
        "signature",
    )
    assert both_unknown["operator_tightened"] is None and both_unknown["actionable"] is False
    one_known_one_unknown, = incident_clusters.clusters(
        [("r1", [{**base_item, "operator_tightened": False}]), ("r2", [{**base_item, "operator_tightened": None}])],
        "signature",
    )
    assert one_known_one_unknown["operator_tightened"] is None and one_known_one_unknown["actionable"] is False
    both_known_false, = incident_clusters.clusters(
        [("r1", [{**base_item, "operator_tightened": False}]), ("r2", [{**base_item, "operator_tightened": False}])],
        "signature",
    )
    assert both_known_false["operator_tightened"] is False and both_known_false["actionable"] is True
