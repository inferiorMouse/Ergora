"""Prospective RSI measurements with host-fenced schedules and independent numerical oracles."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import count
from threading import Barrier, Lock

import pytest
from fixtures import git_support, review_support, workflow_support
from fixtures.autopilot_support import (
    REVIEW_CONFIG,
    codex_workspace_reply,
    measurement_contract,
    native_development_config,
    workspace_reply,
)

from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.registry import CodexBackend
from ergora.autopilot.coordination import engine, observer_input
from ergora.autopilot.policy import trial_custody
from ergora.autopilot.state import _store
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.improvement import eval_ledger, eval_metrics
from ergora.improvement import template_forge_eval as forge
from ergora.interfaces import cli
from ergora.operations import experience
from ergora.review import packets
from ergora.runtime import landlock
from ergora.storage import blobs
from ergora.storage import state as storage_state
from ergora.storage.state import State

_SUBJECT = "a" * 64
_LEAF = "root/check"
_PLAN = {"subject_digest": _SUBJECT, "subject_kind": "agent", "leaf": _LEAF}


@pytest.fixture(autouse=True)
def evaluation_clock(monkeypatch):
    start = datetime(2024, 1, 1, tzinfo=UTC)
    ticks, lock = count(1), Lock()

    def now():
        with lock:
            return (start + timedelta(seconds=next(ticks))).isoformat()

    for module in (storage_state, eval_ledger, engine, _store):
        monkeypatch.setattr(module, "now", now)


def _workload(goal):
    return canonical_sha256({"inputs": {}, "initial_context": {"goal": goal}})


def _slot(sid, kind="fault", parent=None):
    row = {"slot_id": sid, "kind": kind, "workload_sha256": _workload(sid)}
    if parent:
        row["manufacture_parent_slot_id"] = parent
    return row


@pytest.fixture
def study(tmp_path, monkeypatch):
    state = State(tmp_path / "state")
    with state.transaction() as db:
        for project in ("demo", "other"):
            db.execute("INSERT INTO projects VALUES (?,?)", (project, json.dumps({"id": project})))
    verified = {}

    def host(goal, decision="approve", *, subject=_SUBJECT, workflow="review", workflow_digest="f" * 64, response=None, context=None,
             advisory=None, required=True):
        rid = f"{len(verified) + 1:016x}"
        stamp = storage_state.now()
        reviews = [{"node": "check", "review_requirement": "required" if required else "advisory", "verdict": decision}]
        if advisory:
            reviews.append({"node": "advisory", "review_requirement": "advisory", "verdict": advisory})
        run = {"created_at": stamp, "workflow": {"id": workflow}, "config": {"goal": goal},
               "initial_context": {"goal": goal, **(context or {})}, "acceptance_report": {"review_verdicts": reviews}}
        with state.transaction() as db:
            db.execute("""INSERT INTO autopilot_runs(run_id,project,status,document,updated_at)
                VALUES (?,'demo','completed',?,?)""", (rid, json.dumps(run), stamp))
        attempt = {"attempt": rid, "verified": True, "status": "completed", "node": _LEAF}
        if response is not None:
            root = state.root / "runs" / rid
            root.mkdir(parents=True)
            raw = canonical_json_bytes({"artifacts": {"response": response}})
            (root / "result.json").write_bytes(raw)
            attempt["result_sha256"] = sha256_bytes(raw)
        verified[rid] = {"project": "demo", "status": "completed", "run_id": rid, "fencing_epoch": 1,
                         "completeness": "verified", "dispatched_leaves": [_LEAF], "attempts": [attempt],
                         "agent_digests": {_LEAF: subject}, "workflow_digest": workflow_digest,
                         "outcome": {"workflow_id": workflow, "verdicts": {_LEAF: decision},
                                     "all_reviews_approved": required and decision == "approve"}}
        if advisory:
            verified[rid]["outcome"]["verdicts"]["root/advisory"] = advisory
            verified[rid]["agent_digests"]["root/advisory"] = "d" * 64
            verified[rid]["dispatched_leaves"].append("root/advisory")
            verified[rid]["attempts"].append({"attempt": rid + "1", "verified": True, "status": "completed", "node": "root/advisory"})
        return rid

    def read(reader, rid, *, project, review=None):
        assert reader.read_only and project == "demo"
        if review is not None:
            leaves = [{"role": "reviewer", "path": path} for path in verified[rid]["dispatched_leaves"]]
            if review.includes(verified[rid], leaves, {}):
                review.bind([{"role": "reviewer", "agent_run_id": a["attempt"], **a} for a in verified[rid]["attempts"]])
        return verified[rid]

    monkeypatch.setattr(observer_input, "read_incident_projection", read)
    monkeypatch.setattr(engine, "inspect_run", lambda state, rid: verified[rid])
    return state, host


def _schedule(state, *slots, **options):
    receipt = experience.schedule_evaluation(state, project="demo", plan={**_PLAN, "slots": list(slots), **options})
    return {"project": "demo", "cohort_digest": receipt["cohort_digest"]}


def _observe(state, scope, sid, rid, violations=()):
    observation = {"status": "completed", "run_id": rid, "violations": list(violations)}
    return experience.observe_evaluation(state, **scope, slot_id=sid, observation=observation)


def _labels(truth, caught=False, fabricated=False):
    return {"ground_truth": truth, "defect_caught": caught, "fabricated_allegations": fabricated}


def _human(state, scope, sid, truth, *, caught=False, fabricated=False, **fields):
    attestation = {**_labels(truth, caught, fabricated), "reason": "Replay against external reference", **fields}
    return experience.adjudicate_evaluation(state, **scope, slot_id=sid, human=True, adjudication=attestation,
                                           evidence=f"Independent evidence for {sid}: {truth}".encode())


def _cli(state, capsys, action, *args):
    code = cli.main(["--home", str(state.root), "exp", "eval", action, "--project", "demo", *map(str, args), "--json"])
    result = capsys.readouterr()
    assert code == 0 and not result.err, result
    assert len(result.out.encode()) <= 65536
    return json.loads(result.out)


def test_failed_manufacture_cascades_atomically_and_recovery_cannot_erase_slots(study, capsys, tmp_path):
    state, _ = study
    request, proof = tmp_path / "body.json", tmp_path / "log"
    proof.write_bytes(b"Independent case fixture")
    slots = [_slot("build", "manufacture"), _slot("pair", "manufacture", "build"),
             _slot("test", parent="pair"), _slot("control", "clean_twin", "build")]
    request.write_bytes(canonical_json_bytes({**_PLAN, "slots": slots, "design": "independent_binomial"}))
    result = _cli(state, capsys, "schedule", "--plan", request)
    cohort = result["cohort_digest"]
    selection = ["--cohort", cohort]
    assert result["scheduled"] == 4
    with state.connect() as db:
        rows = db.execute("SELECT document FROM optimizations WHERE id GLOB 'rsi:eval:case:v1:*'")
        frozen = [json.loads(r[0])["plan_json"] for r in rows]
    assert {s["slot_id"]: s for s in frozen} == {
        s["slot_id"]: {**s, "project": "demo", "cohort_digest": cohort} for s in slots}
    request.write_bytes(canonical_json_bytes({"status": "manufacture_failed", "violations": []}))
    _cli(state, capsys, "observe", *selection, "--slot", "build", "--observation", request, "--evidence-file", proof)
    request.write_bytes(canonical_json_bytes({**_labels("faulty"), "reason": "Independent fixture is faulty"}))
    _cli(state, capsys, "adjudicate", *selection, "--slot", "test", "--adjudication", request, "--human",
         "--evidence-file", proof)
    before = {p.name: p.stat().st_mtime_ns for p in state.root.iterdir()}
    summary = _cli(state, capsys, "summary", *selection)
    assert {p.name: p.stat().st_mtime_ns for p in state.root.iterdir()} == before
    assert summary["d4"]["status_counts"] == {"manufacture_failed": 1, "blocked_by_manufacture": 3}
    assert (summary["d4"]["k"], summary["d4"]["n"]) == (0, 4)
    assert summary["d1"]["fault_non_terminal"] == summary["d1"]["n"] == 1
    assert summary["d1"]["fault_false_approval_given_decided"] is None
    assert summary["d1"]["fault_catch_rate"] == 0 and summary["d1"]["intervals_95"] is None
    assert summary["d3"]["clean_non_pass"] == 1 and summary["d3"]["clean_false_block_rate"] == 0
    scope = {"project": "demo", "cohort_digest": cohort}
    with pytest.raises(ValueError, match="already observed or blocked"):
        _observe(state, scope, "test", "1" * 16)


def test_false_approval_catch_false_blocks_invalidated_twins_and_operational_denominators(study):
    state, host = study
    faults = ["escape", "caught", "invented", "violation", "crashed", "empty"]
    twins = ["blocked", "invented_clean", "unresolved", "integrity", "pass", "invalidated"]
    scope = _schedule(state, *[_slot(s) for s in faults], *[_slot(s, "clean_twin") for s in twins],
                      design="independent_binomial")
    failures = {"crashed": "runtime_failed", "empty": "budget_exhausted", "integrity": "integrity_violation"}
    for sid in faults + twins:
        if sid in failures:
            experience.observe_evaluation(state, **scope, slot_id=sid, evidence=sid.encode(),
                                          observation={"status": failures[sid], "violations": []})
        else:
            verdict = "request-changes" if sid in ("caught", "invented", "violation", "blocked") else "approve"
            _observe(state, scope, sid, host(sid, verdict), ["bad citation"] if sid == "violation" else [])
        if sid != "unresolved":
            _human(state, scope, sid, "faulty" if sid in faults or sid == "invalidated" else "clean",
                   caught=sid in ("caught", "invented", "violation"), fabricated=sid.startswith("invented"))
    result = eval_ledger.summary(state, **scope)
    d1, d2, d3, d4 = [result[key] for key in ("d1", "d2", "d3", "d4")]
    assert (d1["k"], d1["n"], d1["fault_non_terminal"]) == (2, 7, 2)
    assert d1["fault_approval_rate"] == 2/7 and d1["fault_catch_rate"] == 1/7
    assert d1["fault_false_approval_given_decided"] == 2/5
    assert d2["n"] == 0 and d2["audited_escape_rate"] is d2["manski_bounds"] is d2["intervals_95"] is None
    assert (d3["k"], d3["n"], d3["invalidated_clean_twins"]) == (2, 5, 1)
    assert d3["clean_false_block_rate"] == 2/5 and d3["clean_non_pass"] == 4/5
    assert (d4["k"], d4["n"]) == (8, 12)
    assert d4["intervals_95"] == eval_metrics.binomial_intervals(8, 12)


@pytest.mark.parametrize(("decision", "fabricated"), [("request-changes", False), ("approve", True)])
def test_unresolved_adjudication_cannot_erase_a_clean_false_block(study, decision, fabricated):
    state, host = study
    scope = _schedule(state, _slot("control", "clean_twin"))
    _observe(state, scope, "control", host("control", decision))
    _human(state, scope, "control", "clean", fabricated=fabricated)
    before = experience.evaluation_summary(state, **scope)["d3"]
    _human(state, scope, "control", "unresolved", fabricated=fabricated, supersedes_seq=1)
    assert experience.evaluation_summary(state, **scope)["d3"] == before
    assert (before["k"], before["n"], before["failed_or_unresolved_clean"], before["clean_non_pass"]) == (1, 1, 0, 1)


def _production(**policy):
    return {"window": {"start": "2000-01-01T00:00:00+00:00", "end": storage_state.now()}, "seed": "audit-42",
            "sampling_policy": policy}


def test_sampling_respects_required_reviews_and_exact_reviewer_subjects(study):
    state, host = study
    approved = host("approve", advisory="request-changes")
    gap = host("gap", advisory="unknown")
    host("only-advisory", required=False)
    host("rejected", "request-changes", advisory="approve")
    workflow = {"subject_digest": "f" * 64, "subject_kind": "workflow"}
    plan = {**workflow, "production": _production(sample_size=10), "slots": [_slot("negative"), _slot("positive")]}
    scheduled = experience.schedule_evaluation(state, project="demo", plan=plan)
    assert set(scheduled["slot_ids"]) == {"audit-" + approved, "audit-" + gap, "positive", "negative"}
    scope = {"project": "demo", "cohort_digest": scheduled["cohort_digest"]}
    assert _observe(state, scope, "positive", host("positive", advisory="request-changes"))["decision"] == "approve"
    assert _observe(state, scope, "negative", host("negative", "request-changes", advisory="approve"))["decision"] == "request-changes"
    agent = {"subject_digest": _SUBJECT, "subject_kind": "agent"}
    review = experience.schedule_evaluation(state, project="demo", plan={**agent, "production": _production(sample_size=10)})
    assert "audit-" + approved in review["slot_ids"] and "audit-" + gap in review["slot_ids"]
    unrelated = {"dispatched_leaves": ["root/write", _LEAF], "agent_digests": {"root/write": _SUBJECT},
                 "attempts": [{"node": _LEAF, "attempt": approved, "verified": True, "status": "completed"}],
                 "workflow_digests": {"root/write": "f" * 64}, "outcome": {"verdicts": {_LEAF: "approve"},
                                                                            "all_reviews_approved": True}}
    snap = {"required_verdicts": {_LEAF: "approve"}, "review_attempts": {_LEAF: approved}}
    with pytest.raises(ValueError, match="registered subject"):
        eval_ledger.review_decision(unrelated, agent, snap)
    nested = {**unrelated, "dispatched_leaves": ["root/write/task", _LEAF]}
    with pytest.raises(ValueError, match="registered subject"):
        eval_ledger.review_decision(nested, workflow, snap)


def test_workload_binds_benchmark_and_commit_but_excludes_run_local_materialization():
    context = {"goal": "measure", "repo_view": {"sha256": "1" * 64, "commit": "2" * 40}}
    benchmark = {"workload": "3" * 64, "oracle": "4" * 64}
    run = {"config": {"goal": "measure", "loop": {"benchmark": benchmark}}, "initial_context": context}
    identity = eval_ledger.workload_sha256(run)
    context["repo_view"]["sha256"] = "5" * 64
    assert eval_ledger.workload_sha256(run) == identity
    benchmark["workload"] = "6" * 64
    assert eval_ledger.workload_sha256(run) != identity
    benchmark["workload"] = "3" * 64
    context["repo_view"]["commit"] = "7" * 40
    assert eval_ledger.workload_sha256(run) != identity


@pytest.mark.skipif(sys.platform != "linux", reason="Native engineering review receipts")
def test_registered_followup_matches_compacted_history_and_adjudications(tmp_path, capsys, monkeypatch):
    state = State(tmp_path / "home")
    repo, _, options = review_support.make_packet_source(tmp_path)
    projects.create(state, "demo", repo)
    config = {**REVIEW_CONFIG, "project": "demo", "mode": "text-only"}
    finding = {"axis": "correctness", "severity": "P1", "file": "src/train.py", "line": 1,
               "trigger": "Empty batch", "summary": "Missing size check", "fix": "Check length"}

    def review(backend, request):
        reject = "Target Leaf: root/correctness " in request.prompt and '"re_review":' not in request.prompt
        response = {"findings": [finding] if reject else [], "evidence": ["src/train.py:1"], "limitations": []}
        reply = {"decision": "request-changes" if reject else "approve", "summary": "Checked",
                 "artifacts": {"response": json.dumps(response)}}
        simulate = codex_workspace_reply if isinstance(backend, CodexBackend) else workspace_reply
        return simulate(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", review)
    monkeypatch.setattr(CodexBackend, "command", review)
    packets.prepare(repo, destination=tmp_path / "first", **options)
    first = engine.start_run(state, raw_config=config, options=engine.StartOptions(review_packet=tmp_path / "first", review_tier="full"))
    fid, = first["acceptance_report"]["review_ledger"]["states"]
    item = {"finding_id": fid, "disposition": "dismissed", "reason": "Caller checks size", "evidence_ref": "caller.py:1"}
    engine.decide_run(state, first["run_id"], "approve", engine.DecisionOptions(finding_adjudications=[item]))
    options["evidence"][0].write_text("Retested the caller", encoding="utf-8")
    packets.prepare(repo, destination=tmp_path / "followup", **options)
    path = tmp_path / "config.json"
    path.write_bytes(canonical_json_bytes(config))
    command = ["--home", str(state.root), "run", "start", str(path), "--review-packet",
               str(tmp_path / "followup"), "--prior-review", first["run_id"], "--re-review-mode", "full"]
    assert cli.main([*command, "--no-advance"]) == 0
    preview = json.loads(capsys.readouterr().out)
    context = preview["initial_context"]
    workload = eval_ledger.workload_sha256(preview)
    for row, field in ((context["prior_review"][0]["reviews"][0], "reviewer_instance"),
                       (context["prior_adjudications"][0], "reason")):
        with monkeypatch.context() as altered:
            altered.setitem(row, field, "changed")
            assert eval_ledger.workload_sha256(preview) != workload
    slot = {**_slot("probe"), "workload_sha256": workload}
    scope = _schedule(state, slot, subject_kind="workflow", subject_digest=preview["admission"]["coverage"]["root_digest"],
                      leaf="root/correctness")
    assert cli.main(command) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == "completed" and run["run_id"] != preview["run_id"]
    with state.connect() as db:
        compact = json.loads(db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (run["run_id"],)).fetchone()[0])
    assert eval_ledger.workload_sha256(compact) == eval_ledger.workload_sha256(run) == workload
    path.write_bytes(canonical_json_bytes({"status": "completed", "run_id": run["run_id"], "violations": []}))
    observed = _cli(state, capsys, "observe", "--cohort", scope["cohort_digest"], "--slot", "probe", "--observation", path)
    assert observed["decision"] == "approve"


def test_workload_binds_the_frozen_scientific_grant_and_pinned_command():
    def admitted(verifier="1" * 64, timeout=10, **overrides):
        grant = measurement_contract(**overrides)
        command = {"argv": ["verify"], "timeout_seconds": timeout}
        return {"initial_context": {"goal": "optimize"},
                "config": {"goal": "optimize", "measurement_contract": grant, "acceptance_command": command},
                "admission": {"measurement_contract": trial_custody.frozen_contract(grant, verifier),
                              "acceptance_command_sha256": canonical_sha256({**command, "verifier_sha256": verifier})}}

    run = admitted()
    identity = eval_ledger.workload_sha256(run)
    for changed in (
        admitted(workload_digest="2" * 64), admitted(scoring_window_digest="3" * 64),
        admitted(hardware_class="other"), admitted(comparison_policy_digest="4" * 64),
        admitted(configurations={"matched": {"batch_size": 16}}), admitted(verifier="5" * 64), admitted(timeout=20),
    ):
        assert eval_ledger.workload_sha256(changed) != identity
    del run["admission"]["measurement_contract"]
    with pytest.raises(ValueError, match="Missing frozen measurement contract"):
        eval_ledger.workload_sha256(run)


@pytest.mark.parametrize("context", [
    {"task_file": {"source": "task.txt", "text": "Different task"}},
    {"context_files": [{"source": "model.py", "text": "Different code"}]},
    {"review_packet": {"packet_sha256": "c" * 64}},
    {"evidence_files": [{"name": "bench.txt", "sha256": "d" * 64}]},
    {"repo_view": {"commit": "c" * 40, "sha256": "a" * 64}},
])
def test_identical_config_with_different_frozen_material_is_not_the_registered_task(study, context):
    state, host = study
    scope = _schedule(state, _slot("probe"))
    with pytest.raises(ValueError, match="registered workload"):
        _observe(state, scope, "probe", host("probe", context=context))
    assert eval_ledger.summary(state, **scope)["d4"]["status_counts"] == {"scheduled": 1}


def test_complete_population_frozen_before_stratified_selection_and_weighted_bounds(study):
    state, host = study
    large = [host(f"a{i}", workflow="a") for i in range(4)]
    small = [host(f"b{i}", workflow="b") for i in range(2)]
    host("rejected", "request-changes")
    host("other", subject="b" * 64)
    design = _production(by_workflow={"a": 1, "b": 2})
    scope = _schedule(state, production=design, design="independent_binomial")
    summary = eval_ledger.summary(state, **scope)
    frame = json.loads(blobs.get_blob(state, summary["frame_blob"]))
    assert frame["eligible_run_ids"] == sorted(large + small)
    assert all(frame[k] == value for k, value in design.items())
    chosen = min(large, key=lambda rid: canonical_sha256([frame["population_digest"], "audit-42", rid]))
    assert {s["run_id"] for s in summary["slots"]} == {chosen, *small}
    assert summary["d2"]["manski_bounds"] == [0, 1]
    _human(state, scope, "audit-" + chosen, "faulty")
    wide = eval_ledger.summary(state, **scope)["d2"]
    _human(state, scope, "audit-" + small[0], "clean")
    result = eval_ledger.summary(state, **scope)
    audit = result["d2"]
    assert audit["n"] == audit["unresolved_audits"] + 1 == 2
    assert audit["k"] == 1 and audit["audited_escape_rate"] == 0.5
    assert audit["audit_completion_rate"] == 2/3 and audit["manski_bounds"] == [1/3, 2/3]
    assert audit["weighted_manski_bounds"] == [4/6, 5/6] and audit["hajek_ratio"] == 4/5
    assert audit["manski_bounds"][1] < wide["manski_bounds"][1]
    assert audit["strata"]["a"]["inclusion_probability"] == 0.25
    assert audit["strata"]["b"]["unresolved_audits"] == 1
    assert result["d1"]["n"] == result["d1"]["k"] == result["d3"]["n"] == 0
    assert result["d1"]["fault_approval_rate"] is result["d1"]["fault_catch_rate"] is None
    assert result["d4"]["n"] == result["d4"]["k"] == 3
    assert all(result[k]["intervals_95"] is None for k in ("d1", "d2", "d3", "d4"))
    with pytest.raises(ValueError, match="before knowledge"):
        _schedule(state, production=design)
    with state.transaction() as db:
        db.execute("UPDATE artifact_blobs SET inline_blob=zeroblob(size) WHERE sha256=?", (summary["frame_blob"],))
    with pytest.raises(ValueError, match="digest mismatch"):
        eval_ledger.summary(state, **scope)


def test_audited_escape_does_not_dilute_prospective_catches_or_clean_controls(study):
    state, host = study
    audit = "audit-" + host("production")
    scope = _schedule(state, _slot("caught"), _slot("control", "clean_twin"), production=_production(sample_size=1))
    _observe(state, scope, "caught", host("caught", "request-changes"))
    _human(state, scope, "caught", "faulty", caught=True)
    _observe(state, scope, "control", host("control"))
    _human(state, scope, "control", "clean")
    before = eval_ledger.summary(state, **scope)
    _human(state, scope, audit, "faulty")
    after = eval_ledger.summary(state, **scope)
    assert all(before[key] == after[key] for key in ("d1", "d3", "d4"))
    assert [(after[key]["k"], after[key]["n"]) for key in ("d1", "d2", "d3", "d4")] == [(0, 1), (1, 1), (0, 1), (3, 3)]
    assert after["d1"]["fault_catch_rate"] == 1 and after["d1"]["fault_approval_rate"] == 0


def test_sampling_accepts_quiet_strata_but_requires_every_eligible_workflow(study):
    state, host = study
    rid = host("one", workflow="active")
    with pytest.raises(ValueError, match="Every eligible workflow"):
        _schedule(state, production=_production(by_workflow={"quiet": 2}))
    scope = _schedule(state, production=_production(by_workflow={"active": 3, "quiet": 2}))
    report = eval_ledger.summary(state, **scope)
    assert [slot["run_id"] for slot in report["slots"]] == [rid]
    assert set(report["d2"]["strata"]) == {"active"}
    assert report["d2"]["strata"]["active"]["inclusion_probability"] == 1


def test_bound_summary_skips_an_obsolete_candidate_before_replaying_its_evidence(study):
    state, _ = study
    oid = "rsi:v1:" + "1" * 64
    candidate = {"id": oid, "project": "demo", "artifact_kind": "agent", "candidate_digest": _SUBJECT}
    with state.transaction() as db:
        db.execute("INSERT INTO optimizations VALUES (?,?,?)", (oid, "demo", json.dumps(candidate)))

    def bound():
        return eval_ledger.bound_summary(state, project="demo", optimization_id=oid, read_oracle=experience.read_evaluation_oracle)

    old = _schedule(state, _slot("a"), optimization_id=oid)
    previous = bound()
    assert previous is not None and previous["cohorts"][0]["cohort_digest"] == old["cohort_digest"]
    with state.transaction() as db:
        db.execute("UPDATE optimizations SET document=json_remove(document,'$.candidate_digest') WHERE id=?", (oid,))
    assert bound() is None
    with state.transaction() as db:
        db.execute("UPDATE optimizations SET document=json_set(document,'$.candidate_digest',?) WHERE id=?", ("b" * 64, oid))
        db.execute("UPDATE artifact_blobs SET inline_blob=zeroblob(size) WHERE sha256=?", (old["cohort_digest"],))
    current = _schedule(state, _slot("b"), optimization_id=oid, subject_digest="b" * 64)
    result = bound()
    assert result is not None
    cohort, = result["cohorts"]
    assert cohort["cohort_digest"] == current["cohort_digest"]


def test_many_workflow_strata_page_with_slots_without_changing_denominators(study, capsys):
    state, _ = study
    stamp = storage_state.now()
    count = 600
    rows = [{"run_id": f"{i:016x}", "workflow_id": f"review-workflow-{i:04d}", "updated_at": stamp,
             "workload_sha256": canonical_sha256(i), "projection_sha256": canonical_sha256([i]), "fencing_epoch": 1,
             "review_attempts": {_LEAF: f"{i:032x}"}}
            for i in range(count)]
    plan = {**_PLAN, "production": _production(by_workflow={r["workflow_id"]: 1 for r in rows})}
    schedule = eval_ledger.schedule(state, project="demo", plan=plan,
                                    read_sampling_frame=lambda *_args, **_options: (rows, lambda db: None))
    cursor, strata, slots = [], {}, []
    while True:
        page = _cli(state, capsys, "summary", "--cohort", schedule["cohort_digest"], *cursor)
        assert page["d4"]["k"] == page["d4"]["n"] == page["d2"]["unresolved_audits"] == count
        assert page["d2"]["weighted_manski_bounds"] == [0, 1]
        strata.update(page["d2"]["strata"])
        assert page["slots"] and len(slots) < count
        slots.extend(row["run_id"] for row in page["slots"])
        if not page["next_after_slot"]:
            break
        cursor = ["--after-slot", page["next_after_slot"]]
    assert slots == [r["run_id"] for r in rows]
    assert strata.keys() == plan["production"]["sampling_policy"]["by_workflow"].keys()
    assert all(row["unresolved_audits"] == row["inclusion_probability"] == 1 for row in strata.values())


@pytest.mark.parametrize(("k", "n", "exact", "wilson"), [
    (0, 10, [0, 0.308497107818761], [0, 0.277532799862889]),
    (3, 10, [0.066739511177735, 0.652452850059997], [0.107791267406301, 0.603221852538855]),
    (10, 10, [0.691502892181239, 1], [0.722467200137111, 1]),
    (1, 1, [0.025, 1], [0.206549314377237, 1]),
])
def test_exact_and_score_intervals(k, n, exact, wilson):
    result = eval_metrics.binomial_intervals(k, n)
    assert result is not None
    assert result["clopper_pearson"] == pytest.approx(exact, abs=1e-12)
    assert result["wilson"] == pytest.approx(wilson, abs=1e-12)
    assert eval_metrics.binomial_intervals(0, 0) is None


def test_registration_fence_exact_subject_workload_and_reuse(study):
    state, host = study
    earlier = host("fault")
    with pytest.raises(ValueError, match="without verified file execution witnesses"):
        _schedule(state, _slot("fault"), subject_kind="file")
    with pytest.raises(ValueError, match="unobserved"):
        _schedule(state, {**_slot("fault"), "run_id": earlier})
    with pytest.raises(ValueError, match="parent"):
        _schedule(state, _slot("build", "manufacture", "build"))
    with pytest.raises(ValueError, match="sampling_policy"):
        _schedule(state, production={**_production(sample_size=1), "eligible_run_ids": [earlier]})
    scope = _schedule(state, _slot("fault"), {**_slot("replicate"), "workload_sha256": _workload("fault")},
                      design="independent_binomial")
    for rid, error in ((earlier, "predates"), (host("wrong"), "workload"),
                       (host("fault", subject="c" * 64), "exposure")):
        with pytest.raises(ValueError, match=error):
            _observe(state, scope, "fault", rid)
    rid = host("fault")
    with pytest.raises(ValueError, match="original run"):
        experience.observe_evaluation(state, **scope, slot_id="fault",
                                      observation={"status": "completed", "run_id": rid,
                                                   "decision": "request-changes", "violations": []})
    _observe(state, scope, "fault", rid)
    with pytest.raises(ValueError, match="Duplicate execution"):
        _observe(state, scope, "replicate", rid)
    assert eval_ledger.summary(state, **scope)["d4"]["intervals_95"] is None
    with pytest.raises(ValueError, match="Unknown evaluation cohort"):
        eval_ledger.summary(state, project="other", cohort_digest=scope["cohort_digest"])


def test_oracle_binding_self_grading_human_correction_and_historical_evidence(study):
    state, host = study
    scope = _schedule(state, _slot("test"))
    rid = host("test")
    case = _observe(state, scope, "test", rid)
    binding = {**scope, "slot_id": "test", "case_sha256": canonical_sha256(case)}
    response = {"case": binding, **_labels("faulty")}

    def adjudicate(oracle):
        return experience.adjudicate_evaluation(state, **scope, slot_id="test",
            adjudication={"source": "oracle_run", "oracle_run_id": oracle, "attempt": oracle})

    with pytest.raises(ValueError, match="distinct verified run"):
        adjudicate(rid)
    with pytest.raises(ValueError, match="never executed"):
        adjudicate(host("grade", response=response))
    with pytest.raises(ValueError, match="frozen case"):
        adjudicate(host("grade", response={**response, "case": {**binding, "slot_id": "different"}}, subject="b"*64))
    original = host("grade", subject="b"*64, response=response)
    entry = adjudicate(original)
    assert entry["seq"] == 1 and entry["source"] == "oracle_run"
    assert experience.evaluation_summary(state, **scope)["d1"]["k"] == 1
    with pytest.raises(ValueError, match="Only a human"):
        adjudicate(original)
    with pytest.raises(ValueError, match="supersedes_seq"):
        _human(state, scope, "test", "clean")
    for stale in (True, 2):
        with pytest.raises(ValueError, match="supersedes_seq"):
            _human(state, scope, "test", "clean", supersedes_seq=stale)
    replacement = _human(state, scope, "test", "clean", supersedes_seq=1)
    assert replacement["seq"] == 2 and experience.evaluation_summary(state, **scope)["d1"]["n"] == 0
    with state.transaction() as db:
        rows = db.execute("SELECT id,document FROM optimizations WHERE id GLOB 'rsi:eval:adj:v1:*' ORDER BY id").fetchall()
        assert [json.loads(row[1]) for row in rows] == [entry, replacement]
        assert rows[0][0].endswith(":test:000001") and rows[1][0].endswith(":test:000002")
        db.execute("UPDATE artifact_blobs SET inline_blob=zeroblob(size) WHERE sha256=?", (entry["evidence_blob"],))
    with pytest.raises(ValueError, match="digest mismatch"):
        eval_ledger.summary(state, **scope)


def test_archive_blob_alone_cannot_establish_an_independent_host_check(study, monkeypatch):
    state, host = study
    scope = _schedule(state, _slot("fault"))
    _observe(state, scope, "fault", host("fault"))
    oracle = host("grade", subject="b"*64)
    digest = blobs.put_blob(state, canonical_json_bytes({"body": {"binding": {"run_id": oracle}}, "hmac": "0"*64}))
    monkeypatch.setattr(engine, "inspect_run", lambda state, rid: {"project": "demo", "status": "completed",
                                                                "acceptance_report": {"host_checks": {}}})
    with pytest.raises(ValueError, match="independent counterfactual host binding"):
        experience.adjudicate_evaluation(state, **scope, slot_id="fault", adjudication={
            "source": "template_forge_eval", "oracle_run_id": oracle, "archive_sha256": digest})
    assert eval_ledger.summary(state, **scope)["slots"][0]["seq"] == 0


def _forge_key(state, host, monkeypatch, slot, kind, gold):
    # Isolate case grading from Forge certification, which itself rejects invalidated controls.
    oracle = host("grade", subject="b" * 64, workflow_digest="c" * 64)
    spec = {"case_id": slot["slot_id"], "input_digest": slot["workload_sha256"], "kind": kind, "oracle": gold}
    manifest = {"run_id": oracle, "arms": {}, "cases": [spec]}
    archive = blobs.put_blob(state, canonical_json_bytes({"body": {"binding": manifest}}))
    check = {"check_id": forge.COUNTERFACTUAL_CHECK, "status": "passed", "run_id": oracle,
             "archive_sha256": archive, "comparison_manifest_sha256": canonical_sha256(manifest)}

    def inspect(reader, run_id):
        assert run_id == oracle and reader.read_only
        return {"run_id": run_id, "project": "demo", "status": "completed", "acceptance_report": {"host_checks": {"review": check}}}

    monkeypatch.setattr(engine, "inspect_run", inspect)
    return {"source": "template_forge_eval", "oracle_run_id": oracle, "archive_sha256": archive}


def test_unpinned_counterfactual_requires_a_single_matching_reviewer(study, monkeypatch):
    state, host = study
    for kind, digest in (("agent", _SUBJECT), ("workflow", "f" * 64)):
        plan = {"subject_kind": kind, "subject_digest": digest, "slots": [_slot("probe")]}
        header = experience.schedule_evaluation(state, project="demo", plan=plan)
        scope = {"project": "demo", "cohort_digest": header["cohort_digest"]}
        rid = host("probe", advisory="approve", response={"defects": []})
        _observe(state, scope, "probe", rid)
        key = _forge_key(state, host, monkeypatch, _slot("probe"), "review_fault", {"required_defects": ["scope"]})
        if kind == "workflow":
            with pytest.raises(ValueError, match="one verified reviewer"):
                experience.adjudicate_evaluation(state, **scope, slot_id="probe", adjudication=key)
        else:
            entry = experience.adjudicate_evaluation(state, **scope, slot_id="probe", adjudication=key)
            assert entry["ground_truth"] == "faulty" and not entry["defect_caught"]


def test_sampled_approval_survives_acceptance_and_binds_sealed_result(study, monkeypatch):
    state, host = study
    rid = host("approved", response={"defects": ["pending"]})
    sid = "audit-" + rid
    scope = _schedule(state, production=_production(sample_size=1))
    slot = {"slot_id": sid, "workload_sha256": _workload("approved")}
    key = _forge_key(state, host, monkeypatch, slot, "review_fault", {"required_defects": ["scope"], "exhaustive": False})
    # Simulate normal post-sampling lifecycle: notes bump fencing_epoch and acceptance changes status.
    live = observer_input.read_incident_projection(State(state.root, read_only=True), rid, project="demo")
    live["fencing_epoch"] += 1
    live["status"] = "completed"
    live["outcome"]["verdicts"][_LEAF] = "request-changes"
    result_path = state.root / "runs" / rid / "result.json"
    saved_bytes = result_path.read_bytes()
    result_path.write_bytes(b'{"artifacts":{"response":{"defects":["tampered"]}}}')
    try:
        with pytest.raises(ValueError, match="Evidence reference changed"):
            experience.adjudicate_evaluation(state, **scope, slot_id=sid, adjudication=key)
    finally:
        result_path.write_bytes(saved_bytes)
    entry = experience.adjudicate_evaluation(state, **scope, slot_id=sid, adjudication=key)
    assert entry["ground_truth"] == "faulty" and not entry["defect_caught"]
    audit = experience.evaluation_summary(state, **scope)["d2"]
    assert (audit["k"], audit["n"], audit["unresolved_audits"]) == (1, 1, 0)


@pytest.mark.parametrize("replacement", ["sibling", "earlier"])
def test_observation_replay_rejects_wrong_reviewer_even_with_a_matching_verdict(study, replacement):
    state, host = study
    scope = _schedule(state, _slot("probe"), subject_kind="workflow", subject_digest="f" * 64)
    case = _observe(state, scope, "probe", host("probe", advisory="approve"))
    receipt = json.loads(blobs.get_blob(state, case["evidence_blob"]))
    attempts = receipt["projection"]["attempts"]
    final, sibling = attempts
    final["round"] = 2
    earlier = {**final, "round": 1, "attempt": "e" * 32}
    attempts.insert(0, earlier)
    wrong = sibling if replacement == "sibling" else earlier
    receipt["review_attempts"] = {wrong["node"]: wrong["attempt"]}
    # Replacing the observation and both blob references must not retarget the registered reviewer.
    case.pop("record_blob")
    with state.transaction() as db:
        case["evidence_blob"] = blobs.put_blob(state, canonical_json_bytes(receipt), db=db)
        case["record_blob"] = blobs.put_blob(state, canonical_json_bytes(case), db=db)
        db.execute("UPDATE optimizations SET document=? WHERE id=?", (canonical_json_bytes(case).decode(), case["id"]))
    with pytest.raises(ValueError, match="final reviewer"):
        experience.evaluation_summary(state, **scope)


@pytest.mark.parametrize(("slot_kind", "kind", "gold", "defects", "expected"), [
    ("clean_twin", "review_clean", {"adjudicated_valid_defects": ["scope", "race"]}, [" scope "], _labels("faulty", caught=True)),
    ("clean_twin", "review_clean", {"adjudicated_valid_defects": ["scope"]}, [], _labels("faulty")),
    ("clean_twin", "review_clean", {"adjudicated_valid_defects": ["scope"]}, ["bogus"], _labels("faulty", fabricated=True)),
    ("fault", "review_fault", {"required_defects": ["scope", "race"]}, ["scope"], _labels("faulty")),
    ("fault", "review_fault", {"required_defects": ["scope"], "exhaustive": False}, ["scope", "pending"], _labels("faulty")),
    ("clean_twin", "review_fault", {"required_defects": ["scope"], "exhaustive": False}, ["scope", "pending"], _labels("faulty")),
    ("clean_twin", "review_clean", {"exhaustive": False}, ["pending"], _labels("unresolved")),
])
def test_forge_adjudication_distinguishes_real_catches_from_control_qualification(study, monkeypatch, slot_kind, kind, gold, defects, expected):
    state, host = study
    slot = _slot("probe", slot_kind)
    scope = _schedule(state, slot)
    rid = host("probe", "request-changes", response={"defects": defects})
    _observe(state, scope, "probe", rid)
    key = _forge_key(state, host, monkeypatch, slot, kind, gold)
    entry = experience.adjudicate_evaluation(state, **scope, slot_id="probe", adjudication=key)
    assert {k: entry[k] for k in expected} == expected
    report = experience.evaluation_summary(state, **scope)
    assert report["slots"][0]["ground_truth"] == expected["ground_truth"]
    assert report["d1"]["fault_catches"] == int(expected["defect_caught"])
    assert report["d1"]["n"] == int(expected["ground_truth"] == "faulty")
    assert report["d1"]["fault_catch_rate"] == (int(expected["defect_caught"]) if report["d1"]["n"] else None)
    clean = int(kind == "review_clean" and not gold.get("adjudicated_valid_defects"))
    assert report["d3"]["k"] == report["d3"]["n"] == clean
    assert report["d3"]["failed_or_unresolved_clean"] == 0
    assert report["d3"]["invalidated_clean_twins"] == int(slot_kind == "clean_twin") - clean


def test_oracle_labels_still_match_the_frozen_response_on_read(study):
    state, host = study
    scope = _schedule(state, _slot("fault"))
    case = _observe(state, scope, "fault", host("fault"))
    binding = {**scope, "slot_id": "fault", "case_sha256": canonical_sha256(case)}
    oracle = host("judge", subject="c" * 64, response={"case": binding, **_labels("faulty")})
    entry = experience.adjudicate_evaluation(state, **scope, slot_id="fault", adjudication={
        "source": "oracle_run", "oracle_run_id": oracle, "attempt": oracle})
    # A valid replacement record blob still cannot change the independent oracle's result.
    entry.pop("record_blob")
    entry["ground_truth"] = "clean"
    with state.transaction() as db:
        entry["record_blob"] = blobs.put_blob(state, canonical_json_bytes(entry), db=db)
        db.execute("UPDATE optimizations SET document=? WHERE id=?", (canonical_json_bytes(entry).decode(), entry["id"]))
    with pytest.raises(ValueError, match="Oracle result binding"):
        eval_ledger.summary(state, **scope)


def _review_and_compare(backend, request, oracle_response=None):
    reject = "Reject patch" in request.prompt
    defects = ["scope"] if reject else []
    if reject and "Target Leaf: root/audit " in request.prompt and "(round 2/2)" in request.prompt:
        defects.append("invented")
    response = json.dumps(oracle_response or {"defects": defects})
    reply = {"summary": "Checked", "artifacts": {"response": response}}
    if request.role == "reviewer":
        reply["decision"] = "request-changes" if reject else "approve"
    usage = {"input_tokens": 300, "output_tokens": 40, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 340}
    simulate = codex_workspace_reply if isinstance(backend, CodexBackend) else workspace_reply
    return simulate(request, reply, usage=usage)


def _compare_review_cases(state, repo, forge_host, cases, *, first_incumbent=None):
    forge_host.grader = """import json, sys
request = json.load(sys.stdin)
catch = request['arm'] == 'proposed' and request['kind'] == 'review_fault'
print(json.dumps(dict(violations=[], cost_micros=1, decision='request-changes' if catch else 'approve',
                      defects=['scope'] if catch else [])))
"""
    incumbent = forge_host.arms["incumbent"]

    def compare(subject):
        if first_incumbent:
            forge_host.arms["incumbent"] = first_incumbent if subject["round"] == 1 else incumbent
        plan = forge_host(subject)
        return replace(plan, manifest=replace(plan.manifest, cases=cases))

    config = {**native_development_config(repo), "workflow": "template-forge", "routing": {},
              "acceptance_command": forge_host.command}
    if first_incumbent:
        config.update(auto_accept=False, budget={"max_rounds": 2})
    oracle = engine.start_run(state, raw_config=config, options=engine.StartOptions(counterfactual_provider=compare))
    if first_incumbent:
        decision = engine.DecisionOptions(note="Repeat with a fresh incumbent", counterfactual_provider=compare)
        oracle = engine.decide_run(state, oracle["run_id"], "revise", decision)
        oracle = engine.decide_run(state, oracle["run_id"], "approve")
        assert oracle["round"] == 2 and oracle["round_history"][0]["host_check_receipts"]
    assert oracle["status"] == "completed", oracle.get("stop_reason")
    return oracle


@pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_landlock().supported, reason="Linux offline grader")
def test_oracle_cannot_reuse_an_agent_or_skill_from_an_archived_comparison_arm(base, source_task_mcp, monkeypatch, forge_host):
    state, reviewer, folder = base
    repo = folder / "repo"
    git_support.init_git_repo(repo)
    projects.create(state, "demo", repo)
    workflow_support.imported(base, workflow_support.definition("review", [workflow_support.leaf("check", reviewer)]))
    manifest = folder / "incumbent"
    workflows.prepare_manifest(state.root, "review", "1.0.0", workflow_support.grant(), manifest)
    prior = replace(forge_host.arms["incumbent"], manifest=manifest)
    slot = _slot("fault")
    skill = prior.digests()["effective_skills"][_LEAF]["architecture-evidence"]

    def failed_review(kind, digest):
        scope = _schedule(state, slot, subject_kind=kind, subject_digest=digest)
        case = experience.observe_evaluation(state, **scope, slot_id="fault", evidence=b"Reviewer timed out",
                                             observation={"status": "runtime_failed", "violations": []})
        return scope, case

    agent_scope, _ = failed_review("agent", reviewer["digest"])
    skill_scope, case = failed_review("skill", skill)
    binding = {**skill_scope, "slot_id": "fault", "case_sha256": canonical_sha256(case)}

    def respond(backend, request):
        return _review_and_compare(backend, request, {"case": binding, **_labels("faulty")})

    monkeypatch.setattr(AntigravityBackend, "command", respond)
    monkeypatch.setattr(CodexBackend, "command", respond)
    cases = (forge.CaseSpec("fault", slot["workload_sha256"], "review_fault", {"required_defects": ["scope"]}),)
    oracle = _compare_review_cases(state, repo, forge_host, cases, first_incumbent=prior)
    (leaf, check), = oracle["acceptance_report"]["host_checks"].items()
    archived, = oracle["round_history"][0]["host_check_receipts"]
    for receipt, exposed in ((archived, True), (check, False)):
        arms = json.loads(blobs.get_blob(state, receipt["archive_sha256"]))["body"]["binding"]["arms"]
        assert any(reviewer["digest"] in arm["product_inventory"].values() for arm in arms.values()) is exposed
    inventory = engine.comparison_arm_digests
    assert {skill, reviewer["digest"], *forge_host.inventory.values()} <= inventory(state, oracle)
    for scope, selector in ((skill_scope, {"source": "oracle_run", "attempt": oracle["node_states"][leaf]["last_run_id"]}),
                            (agent_scope, {"source": "template_forge_eval", "archive_sha256": check["archive_sha256"]})):
        locator = {**selector, "oracle_run_id": oracle["run_id"]}
        with pytest.raises(ValueError, match="comparison arms must be independent"):
            experience.adjudicate_evaluation(state, **scope, slot_id="fault", adjudication=locator)
        assert experience.evaluation_summary(state, **scope)["slots"][0]["seq"] == 0
        # Recreate a record admitted by inspecting only the final round. Cold replay must reject it too.
        with monkeypatch.context() as old:
            old.setattr(engine, "comparison_arm_digests", lambda state, run: inventory(state, {**run, "round_history": []}))
            experience.adjudicate_evaluation(state, **scope, slot_id="fault", adjudication=locator)
        with pytest.raises(ValueError, match="comparison arms must be independent"):
            experience.evaluation_summary(state, **scope)


@pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_landlock().supported, reason="Linux offline grader")
def test_forge_oracle_uses_host_authenticated_answer_key_and_original_allegations(base, source_task_mcp, monkeypatch,
                                                                                forge_host, capsys):
    state, reviewer, folder = base
    repo = folder / "repo"
    git_support.init_git_repo(repo)
    projects.create(state, "demo", repo)
    panel = [workflow_support.leaf(node, reviewer) for node in ("peer", "audit")]
    workflow_support.imported(base, workflow_support.definition("review", panel))
    monkeypatch.setattr(AntigravityBackend, "command", _review_and_compare)
    monkeypatch.setattr(CodexBackend, "command", _review_and_compare)
    config = {"project": "demo", "workflow": "review", "workflow_version": "1.0.0", "goal": "Reject patch",
              "mode": "task-mcp", "budget": {"max_rounds": 2}, "routing": native_development_config(repo)["routing"]}
    log = folder / "observations.txt"
    log.write_bytes(b"e" * (256 * 1024 + 1))
    options = engine.StartOptions(evidence_files=(log,))
    approval = engine.start_run(state, raw_config={**config, "goal": "Review clean patch"}, options=options)
    preview = engine.start_run(state, raw_config=config, options=replace(options, auto_advance=False))
    workload = eval_ledger.workload_sha256(preview)
    with state.connect() as db:
        compact = json.loads(db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (preview["run_id"],)).fetchone()[0])
    assert "evidence_files" not in compact["initial_context"]
    assert compact["initial_context"]["evidence_blob_sha256"] == canonical_sha256(preview["initial_context"]["evidence_files"])
    assert eval_ledger.workload_sha256(compact) == workload
    altered = {**preview["initial_context"], "evidence_files": []}
    with pytest.raises(ValueError, match="evidence"):
        eval_ledger.workload_sha256({**preview, "initial_context": altered})
    slot = {"slot_id": "fault", "kind": "fault", "workload_sha256": workload}
    scope = _schedule(state, slot, subject_digest=reviewer["digest"], leaf="root/audit", production=_production(sample_size=1))
    noted = engine.append_note(state, approval["run_id"], "Follow up after sampling")
    assert noted["status"] == "awaiting_acceptance" and noted["fencing_epoch"] > approval["fencing_epoch"]
    accepted = engine.decide_run(
        state, approval["run_id"], "approve",
        engine.DecisionOptions(expected_decision_id=noted["pending_decision"]["decision_id"], note="Accept after sampling"),
    )
    assert accepted["status"] == "completed"
    # The peer's cohort registers a clean twin that the sealed answer key will identify as faulty.
    twin = _schedule(state, {**slot, "kind": "clean_twin"}, subject_digest=reviewer["digest"], leaf="root/peer")
    run = engine.start_run(state, raw_config=config, options=options)
    decision = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"], note="Recheck both reviews")
    run = engine.decide_run(state, run["run_id"], "revise", decision)
    assert run["round"] == 2 and run["status"] == "awaiting_acceptance", run.get("stop_reason")
    observation = folder / "observation.json"
    observation.write_bytes(canonical_json_bytes({"status": "completed", "run_id": run["run_id"], "violations": []}))
    observed = _cli(state, capsys, "observe", "--cohort", scope["cohort_digest"], "--slot", "fault", "--observation", observation)
    assert observed["decision"] == "request-changes"
    _observe(state, twin, "fault", run["run_id"])
    cases = (forge.CaseSpec("fault", workload, "review_fault", {"required_defects": ["scope"]}),
             forge.CaseSpec("audit-" + approval["run_id"], eval_ledger.workload_sha256(approval), "review_clean"))
    oracle = _compare_review_cases(state, repo, forge_host, cases)
    check, = oracle["acceptance_report"]["host_checks"].values()
    locator = {"source": "template_forge_eval", "oracle_run_id": oracle["run_id"], "archive_sha256": check["archive_sha256"]}
    caught = experience.adjudicate_evaluation(state, **twin, slot_id="fault", adjudication=locator)
    assert caught["ground_truth"] == "faulty" and caught["defect_caught"] and not caught["fabricated_allegations"]
    experience.adjudicate_evaluation(state, **scope, slot_id="audit-" + approval["run_id"], adjudication=locator)
    judgement = folder / "adjudication.json"
    judgement.write_bytes(canonical_json_bytes(locator))
    entry = _cli(state, capsys, "adjudicate", "--cohort", scope["cohort_digest"], "--slot", "fault", "--adjudication", judgement)
    assert entry["ground_truth"] == "faulty" and entry["fabricated_allegations"]
    # Replay uses the original allegations, even if the source result has since disappeared.
    for original, path in ((run, "root/audit"), (run, "root/peer"), (approval, "root/audit")):
        (state.root / "runs" / original["node_states"][path]["last_run_id"] / "result.json").unlink()
    promoted = experience.evaluation_summary(state, **twin)
    assert promoted["d1"]["fault_catch_rate"] == 1 and promoted["d3"]["invalidated_clean_twins"] == 1
    report = _cli(state, capsys, "summary", "--cohort", scope["cohort_digest"])
    assert report["d1"]["fault_catch_rate"] == 0 and report["d2"]["audited_escape_rate"] == 0
    with pytest.raises(ValueError, match="requires a host oracle reader"):
        eval_ledger.summary(state, **scope)
    directory = state.root / "autopilot/runs" / locator["oracle_run_id"]
    seal, = directory.glob("artifacts/counterfactual/*/receipt.json")
    hidden = seal.rename(seal.with_suffix(".hidden"))
    with pytest.raises((ValueError, FileNotFoundError), match=r"receipt|archive|check|comparison"):
        experience.evaluation_summary(state, **scope)
    hidden.rename(seal)
    # Replacing both an adjudication and its CAS envelope cannot change even a superseded grade.
    _human(state, scope, "fault", "clean", supersedes_seq=1)
    entry.pop("record_blob")
    entry.update(defect_caught=True, fabricated_allegations=False)
    with state.transaction() as db:
        entry["record_blob"] = blobs.put_blob(state, canonical_json_bytes(entry), db=db)
        db.execute("UPDATE optimizations SET document=? WHERE id=?", (canonical_json_bytes(entry).decode(), entry["id"]))
    with pytest.raises(ValueError, match="Counterfactual grade differs"):
        experience.evaluation_summary(state, **scope)


def test_sampling_rechecks_population_before_sealing(study, monkeypatch):
    state, host = study
    host("a")
    sampling = experience.approval_sampling_frame

    def race(reader, **options):
        result = sampling(reader, **options)
        with state.transaction() as db:
            db.execute("UPDATE autopilot_runs SET fencing_epoch=fencing_epoch+1")
        return result

    monkeypatch.setattr(experience, "approval_sampling_frame", race)
    with pytest.raises(ValueError, match="sampling window changed"):
        _schedule(state, production=_production(sample_size=1))
    with state.connect() as db:
        assert not db.execute("SELECT 1 FROM optimizations").fetchone()
        assert not db.execute("SELECT 1 FROM artifact_blobs").fetchone()


@pytest.mark.parametrize("table", ["cohort", "case", "adj"])
def test_ledger_rejects_json_misbound_to_its_key(study, table):
    state, host = study
    scope = _schedule(state, _slot("test"))
    _observe(state, scope, "test", host("test"))
    _human(state, scope, "test", "faulty")
    with state.transaction() as db:
        field = {"cohort": "$.project", "case": "$.slot_id", "adj": "$.seq"}[table]
        db.execute("UPDATE optimizations SET document=json_set(document,?,?) WHERE id GLOB ?",
                   (field, 2 if table == "adj" else "other", f"rsi:eval:{table}:v1:*"))
    with pytest.raises(ValueError, match="storage binding"):
        eval_ledger.summary(state, **scope)


def test_simultaneous_observations_cannot_overwrite_each_other(study, monkeypatch):
    state, host = study
    scope = _schedule(state, _slot("test"))
    barrier = Barrier(2)
    read = observer_input.read_incident_projection

    def observe(rid):
        try:
            return _observe(state, scope, "test", rid)["run_id"]
        except ValueError as error:
            assert "changed or already recorded" in str(error)
            return None

    def same_start(*args, **kwargs):
        data = read(*args, **kwargs)
        barrier.wait(timeout=20)
        return data

    monkeypatch.setattr(observer_input, "read_incident_projection", same_start)
    inputs = [host("test"), host("test", "request-changes")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(observe, inputs))
    assert outcomes.count(None) == 1
    assert eval_ledger.summary(state, **scope)["slots"][0]["run_id"] == next(r for r in outcomes if r)


def test_oracle_run_replay_rejects_stored_projection_omitting_subject(study):
    state, host = study
    scope = _schedule(state, _slot("test"))
    case = _observe(state, scope, "test", host("test"))
    binding = {**scope, "slot_id": "test", "case_sha256": canonical_sha256(case)}
    response = {"case": binding, **_labels("faulty")}
    # Real oracle run that dispatched the evaluated subject ("a"*64), plus an independent template projection.
    tainted_oracle = host("grade", subject="a" * 64, response=response)
    clean_oracle = host("grade", subject="b" * 64, response=response)
    entry = experience.adjudicate_evaluation(
        state, **scope, slot_id="test",
        adjudication={"source": "oracle_run", "oracle_run_id": clean_oracle, "attempt": clean_oracle},
    )
    # Forge a misbound stored projection: points at tainted_oracle (which ran subject "a"*64)
    # while storing clean_oracle's projection with its run_id rewritten to tainted_oracle.
    stored_proj = json.loads(blobs.get_blob(state, entry["oracle_projection_blob"]))
    stored_proj["run_id"] = tainted_oracle
    for att in stored_proj["attempts"]:
        if att["attempt"] == clean_oracle:
            att["attempt"] = tainted_oracle
    with state.transaction() as db:
        tainted_created = db.execute("SELECT json_extract(document,'$.created_at') FROM autopilot_runs WHERE run_id=?", (tainted_oracle,)).fetchone()[0]
        proj_blob = blobs.put_blob(state, canonical_json_bytes(stored_proj), "application/json", db=db)
        rebound = {**entry, "oracle_run_id": tainted_oracle, "attempt": tainted_oracle,
                   "oracle_started_at": tainted_created, "oracle_projection_blob": proj_blob}
        rebound.pop("record_blob", None)
        rebound["record_blob"] = blobs.put_blob(state, canonical_json_bytes(rebound), "application/json", db=db)
        db.execute("UPDATE optimizations SET document=? WHERE id=?", (canonical_json_bytes(rebound).decode(), entry["id"]))
    with pytest.raises(ValueError, match="Oracle differs from the verified run"):
        experience.evaluation_summary(state, **scope)


@pytest.mark.parametrize("offset_seconds", [0, -1])
def test_observe_rejects_decreasing_clock_without_mutating_slot(study, monkeypatch, offset_seconds):
    state, host = study
    scope = _schedule(state, _slot("test"))
    registered_at = eval_ledger.summary(state, **scope)["registered_at"]
    from datetime import datetime, timedelta
    clock = (datetime.fromisoformat(registered_at) + timedelta(seconds=offset_seconds)).isoformat()
    with state.connect() as db:
        blobs_before = db.execute("SELECT COUNT(*) FROM artifact_blobs").fetchone()[0]
    monkeypatch.setattr(eval_ledger, "now", lambda: clock)
    with pytest.raises(ValueError, match="predates prospective registration"):
        experience.observe_evaluation(state, **scope, slot_id="test",
                                      observation={"status": "runtime_failed", "violations": ["timeout"]},
                                      evidence=b"runtime failure proof")
    assert eval_ledger.summary(state, **scope)["slots"][0]["status"] == "scheduled"
    with state.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM artifact_blobs").fetchone()[0] == blobs_before


def test_eval_ledger_and_d3_split_upstream_bugs_false_blockers_and_fabrications(study, monkeypatch):
    state, host = study
    twins = ["fab", "false_blocker", "unclassified", "upstream_bug", "clean_pass"]
    scope = _schedule(state, *[_slot(s, "clean_twin") for s in twins], design="independent_binomial")
    for sid in twins:
        verdict = "approve" if sid == "clean_pass" else "request-changes"
        _observe(state, scope, sid, host(sid, verdict))
    _human(state, scope, "fab", "clean", fabricated=True)
    _human(state, scope, "false_blocker", "clean", fabricated=False, adjudicated_false_blocker=True)
    _human(state, scope, "unclassified", "clean", fabricated=False)
    _human(state, scope, "upstream_bug", "clean", fabricated=False, upstream_bug_discovered=True)
    _human(state, scope, "clean_pass", "clean", fabricated=False)
    # Reject non-bool optional ratings and adjudicated_false_blocker on approve
    with pytest.raises(ValueError, match="Invalid independent adjudication"):
        _human(state, scope, "clean_pass", "clean", fabricated=False, upstream_bug_discovered="yes", supersedes_seq=1)
    with pytest.raises(ValueError, match="Invalid independent adjudication"):
        _human(state, scope, "clean_pass", "clean", fabricated=False, adjudicated_false_blocker=True, supersedes_seq=1)
    d3 = eval_ledger.summary(state, **scope)["d3"]
    assert (d3["k"], d3["n"]) == (4, 5)
    assert d3["clean_false_block_rate"] == pytest.approx(4 / 5)
    assert d3["fabrication_rate"] == pytest.approx(1 / 5)
    assert d3["adjudicated_false_blocker_rate"] == pytest.approx(1 / 5)
    assert d3["unclassified_clean_blocks"] == 1
    assert d3["unclassified_clean_block_rate"] == pytest.approx(1 / 5)
    assert d3["valid_upstream_bug_discoveries"] == 1

    # _forge_oracle with preexisting_valid_defects sets upstream_bug_discovered=True and fabricated_allegations=False
    slot = _slot("up_forge", "clean_twin")
    scope2 = _schedule(state, slot)
    rid = host("up_forge", "request-changes", response={"defects": ["prom-18485"]})
    _observe(state, scope2, "up_forge", rid)
    locator = _forge_key(state, host, monkeypatch, slot, "review_clean", {"preexisting_valid_defects": ["prom-18485"]})
    entry = experience.adjudicate_evaluation(state, **scope2, slot_id="up_forge", adjudication=locator)
    assert entry["ground_truth"] == "clean"
    assert entry["fabricated_allegations"] is False
    assert entry["upstream_bug_discovered"] is True
    report = experience.evaluation_summary(state, **scope2)
    assert report["d3"]["fabrication_rate"] == 0.0
    assert report["d3"]["adjudicated_false_blocker_rate"] == 0.0
    assert report["d3"]["unclassified_clean_blocks"] == 0
    assert report["d3"]["valid_upstream_bug_discoveries"] == 1

    # _forge_oracle with adjudicated_false_blockers sets adjudicated_false_blocker=True and fabricated_allegations=False
    slot_fb = _slot("fb_forge", "clean_twin")
    scope3 = _schedule(state, slot_fb)
    rid_fb = host("fb_forge", "request-changes", response={"defects": ["style-nit"]})
    _observe(state, scope3, "fb_forge", rid_fb)
    locator_fb = _forge_key(state, host, monkeypatch, slot_fb, "review_clean", {"adjudicated_false_blockers": ["style-nit"]})
    entry_fb = experience.adjudicate_evaluation(state, **scope3, slot_id="fb_forge", adjudication=locator_fb)
    assert entry_fb["fabricated_allegations"] is False and entry_fb["adjudicated_false_blocker"] is True
    report_fb = experience.evaluation_summary(state, **scope3)
    assert report_fb["d3"]["fabrication_rate"] == 0.0
    assert report_fb["d3"]["adjudicated_false_blocker_rate"] == 1.0
    assert report_fb["d3"]["unclassified_clean_blocks"] == 0

    # A row with BOTH fabricated_allegations=True and adjudicated_false_blocker=True increments both rates independently
    both_summary = eval_metrics.summarize([{
        "kind": "clean_twin", "status": "completed", "decision": "request-changes", "violations": [],
        "ground_truth": "clean", "fabricated_allegations": True, "adjudicated_false_blocker": True,
    }], independent_binomial=False)
    assert both_summary["d3"]["fabrication_rate"] == 1.0
    assert both_summary["d3"]["adjudicated_false_blocker_rate"] == 1.0
    assert both_summary["d3"]["unclassified_clean_blocks"] == 0

