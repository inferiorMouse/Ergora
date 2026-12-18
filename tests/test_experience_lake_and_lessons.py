"""Source-only evidence lake, passive hints and corroborated workspace lessons."""

import hashlib
import io
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from ergora.autopilot.coordination import _incident_projection, engine, observer_input
from ergora.autopilot.prompts import _task_context
from ergora.autopilot.state import _projections, _rounds
from ergora.autopilot.workspace.execution import sandbox
from ergora.autopilot.workspace.git import identity
from ergora.autopilot.workspace.receipts import acceptance, seal
from ergora.definitions import workflows
from ergora.improvement import incident_clusters, lessons, memory, rsi_custody, shared_cases
from ergora.interfaces import cli
from ergora.interfaces.terminal import exp_cli
from ergora.operations import experience
from ergora.storage import verification_cache
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import SCHEMA_VERSION, State, now

_HOST, _GUARD, _REMOTE, _FIRST, _SECOND, _HEALTHY = (letter * 16 for letter in "abcdef")
_PROJECT = "lake"
_NODE = "root/probe"


def _seed(state, rid, status, events, **fields):
    directory = state.root / "autopilot" / "runs" / rid
    directory.mkdir(parents=True)
    run = {"run_id": rid, "status": status, "project": _PROJECT, "round": 1, "kind": "autopilot-run",
           "schema_version": 1, "render_policy": workflows.RENDER_POLICY, "dependency_graph_version": 2,
           "projection_policy": _projections.PROJECTION_POLICY_V1, "workflow": {"id": "probe", "preset": None},
           "manifest_digest": canonical_sha256(rid), "node_states": {}, "round_history": [], "config": {}, **fields}
    with state.transaction() as db:
        position = db.execute("SELECT count(*) FROM autopilot_runs").fetchone()[0]
        stamp = (datetime(2024, 1, 1, tzinfo=UTC) + timedelta(seconds=position)).isoformat()
        db.execute("INSERT INTO autopilot_runs(run_id,project,status,document,updated_at) VALUES(?,?,?,?,?)",
                   (rid, _PROJECT, status, json.dumps(run), stamp))
        for seq, (kind, details) in enumerate(events, 1):
            event = {"event": kind, "details": details, "timestamp": stamp, "seq": seq, "run_id": rid}
            db.execute("INSERT INTO autopilot_events VALUES(?,?,?,?,?)", (rid, seq, kind, stamp, json.dumps(event)))
    return directory


@pytest.fixture
def lake(tmp_path):
    state = State(tmp_path / "home")
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES(?,?)", (_PROJECT, json.dumps({"id": _PROJECT})))
    for rid, reason in ((_HOST, "sqlite3.OperationalError: storage error"), (_GUARD, "blind-proposer isolation rejected"),
                        (_REMOTE, "remote gateway 503"), (_FIRST, "invalid response"), (_SECOND, "invalid response")):
        details = {"round": 1, "node": _NODE, "agent_run_id": rid * 2}
        events = [("leaf_dispatched", {**details, "input_digest": canonical_sha256(rid)}),
                  ("leaf_failed", {**details, "error": reason, "resource_meter": {"prompt_bytes": 55}})]
        if rid == _HOST:
            events += [("heartbeat", {})] * 1100
        _seed(state, rid, "failed", events)
    _seed(state, _HEALTHY, "running", [("run_started", {})])
    return state


def _files(root):
    return {path.relative_to(root): (path.stat().st_mtime_ns, path.read_bytes())
            for path in root.rglob("*") if path.is_file()}


def _cli(state, capsys, *args):
    assert cli.main(["--home", str(state.root), "exp", *args, "--json"]) == 0
    captured = capsys.readouterr()
    assert not captured.err and len(captured.out.encode()) <= 65536
    return json.loads(captured.out)


def test_inventory_forward_clusters_and_run_filters(lake, capsys):
    before = _files(lake.root)
    page = experience.list_runs(lake, workflow="probe", status="failed", limit=2)
    more = _cli(lake, capsys, "list", "--workflow", "probe", "--status", "failed", "--limit", "3",
                "--since", "2020-01-01", "--cursor", page["next_cursor"])
    assert len({r["run_id"] for r in page["runs"] + more["runs"]}) == 5
    assert more["next_cursor"] is None
    clusters = experience.cluster_failures(lake, project=_PROJECT)
    assert _cli(lake, capsys, "failures", "--project", _PROJECT) == clusters
    grouped = {item["taxonomy"]: (item["distinct_runs"], item["actionable"]) for item in clusters["clusters"]}
    assert grouped == {"behavioral": (2, True), "guard_worked": (1, False), "infra_external": (1, False),
                       "infra_host_defect": (1, True)}
    doc = _cli(lake, capsys, "show", _HOST, "--round", "1", "--attempt", _HOST*2, "--leaf", _NODE)
    assert doc["incidents"][0]["seq"] == 2 and doc["latest_seq"] == 1102 and not doc["execution_authorized"]
    assert doc["rsi_advisory"]["taxonomy"] == "infra_host_defect"
    diff = experience.diff_runs(lake, _HOST, _HEALTHY, leaf=_NODE)
    assert diff == _cli(lake, capsys, "diff", _HOST, _HEALTHY, "--leaf", _NODE)
    assert diff["a"]["prompt_bytes"] == 55 and diff["a"]["attempt_count"] == 1
    assert {"manifest_digest", "failures", "prompt_bytes"} <= set(diff["changed"])
    assert _files(lake.root) == before


def test_diff_replays_one_snapshot_before_retry_reduction(lake, capsys, monkeypatch):
    rid = "7" * 16
    events = []
    for number in (1, 2):
        details = {"agent_run_id": str(number) * 32, "round": number, "node": _NODE}
        events.extend([("leaf_dispatched", {**details, "input_digest": "0" * 64}),
                       ("leaf_failed", {**details, "error": "invalid response"})])
    _seed(lake, rid, "failed", events)
    inspections = []
    original = observer_input.read_incident_projection

    def observe(state, run_id, **options):
        inspections.append(run_id)
        return original(state, run_id, **options)

    monkeypatch.setattr(observer_input, "read_incident_projection", observe)
    before = _files(lake.root)
    diff = _cli(lake, capsys, "diff", rid, rid, "--round-a", "1", "--round-b", "2")
    assert inspections == [rid] and verification_cache.current() is None
    assert _files(lake.root) == before
    for number, key in enumerate(("a", "b"), 1):
        row, = diff[key]["failures"]
        assert row["seq"] == 2 * number and row["attempt"] == str(number) * 32
        assert row["round"] == number
        output, = diff[key]["attempt_outputs"]
        assert output["seq"] == row["seq"] and output["timestamp"] and output["dispatch_ordinal"] == 1
    assert diff["a"]["failures"][0]["taxonomy"] == "behavioral"
    retry, = _cli(lake, capsys, "show", rid)["incidents"]
    selected = _cli(lake, capsys, "show", rid, "--attempt", "2" * 32)
    assert selected["incidents"] == diff["b"]["failures"] == [retry]
    assert [ref["key"] for ref in selected["evidence_refs"] if ref["kind"] == "event"] == [4]
    cluster, = [c for c in _cli(lake, capsys, "failures")["clusters"] if rid in c["run_ids"]]
    assert cluster["taxonomy"] == retry["taxonomy"] == "infra_host_defect"
    assert diff["failure_diff"]["added"][0]["attempt"] == [2, _NODE, 1]
    assert diff["failure_diff"]["removed"][0]["attempt"] == [1, _NODE, 1]
    assert "failures" in diff["changed"]
    with pytest.raises(ValueError, match="No evidence"):
        experience.diff_runs(lake, rid, rid, leaf="absent")
    assert verification_cache.current() is None


def test_diff_ignores_dispatch_ids_clocks_and_sequences_but_keeps_distinct_results(lake, monkeypatch):
    first, second = "7" * 16, "8" * 16
    outputs = {first: "a" * 64, second: "a" * 64}
    for rid, count in ((first, 0), (second, 2)):
        dispatch = {"round": 1, "node": _NODE, "agent_run_id": rid * 2, "input_digest": canonical_sha256(rid)}
        events = [("heartbeat", {})] * count + [("leaf_dispatched", dispatch), ("leaf_failed", {**dispatch, "error": "invalid response"})]
        _seed(lake, rid, "failed", events, manifest_digest=canonical_sha256("same root"))

    def projection(state, run_id, *, project):
        return {"attempts": [{"attempt": run_id * 2, "verified": True, "round": 1, "node": _NODE, "status": "failed",
                              "result_sha256": outputs[run_id]}], "settlements": [], "captures": [], "completeness": "verified",
                "outcome": {"elapsed_seconds": 1 if run_id == first else 3}}

    monkeypatch.setattr(observer_input, "read_incident_projection", projection)
    original = experience.diff_runs(lake, first, second)
    assert original["a"]["failures"][0]["seq"] == 2 and original["b"]["failures"][0]["seq"] == 4
    assert original["a"]["failures"][0]["attempt"] != original["b"]["failures"][0]["attempt"]
    assert original["changed"] == [] and original["failure_diff"] == {"added": [], "removed": [], "unchanged": 1}
    outputs[second] = "b" * 64
    assert experience.diff_runs(lake, first, second)["changed"] == ["attempt_outputs"]


def test_authorized_event_slices_and_packet(lake, capsys, tmp_path):
    before = _files(lake.root)
    doc = experience.show_run(lake, _HOST)
    ref = doc["evidence_refs"][-1]["ref_id"]
    data = experience.read_ref(lake, _HOST, ref, offset=2, length=12)
    assert data == _cli(lake, capsys, "read", _HOST, "--ref", ref, "--offset", "2", "--length", "12")
    assert data["truncated"] and data["size"] == 12
    with State(lake.root, read_only=True).connect() as db:
        raw = db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND seq=2", (_HOST,)).fetchone()[0]
    expected = json.dumps(json.loads(raw), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()[2:14]
    assert data["content"].encode() == expected and hashlib.sha256(expected).hexdigest() == data["slice_sha256"]
    assert experience.read_ref(lake, _HOST, ref, grep_pattern="no-such-text")["size"] == 0
    assert experience.read_ref(lake, _HOST, ref, length=4, grep_pattern="absent")["next_offset"] == 4
    for bad in ("../../ergora.sqlite3", "0" * 64, experience.show_run(lake, _FIRST)["evidence_refs"][0]["ref_id"]):
        with pytest.raises(ValueError, match="reference"):
            experience.read_ref(lake, _HOST, bad)
    with pytest.raises(ValueError, match="project"):
        experience.read_ref(lake, _HOST, ref, project="wrong")
    with pytest.raises(ValueError, match="slice"):
        experience.read_ref(lake, _HOST, ref, length=65537)
    out = tmp_path / "packet"
    packet = experience.inspect_incidents(lake, project=_PROJECT, run_ids=[_REMOTE, _HOST, _GUARD], milestone="test")
    assert packet == _cli(lake, capsys, "inspect", "--run", _HOST, "--run", _GUARD, "--run", _REMOTE,
                          "--milestone", "test", "--out", str(out), "--project", _PROJECT)
    assert (out / "incident-packet.json").read_bytes() == canonical_json_bytes(packet)
    assert not packet["execution_authorized"] and len(packet["incident_id"]) == 64
    assert {i["decision"] for i in packet["incidents"]} == {"guard_worked", "infra_external", "insufficient_evidence"}
    with pytest.raises(ValueError, match="source"):
        experience.inspect_incidents(lake, project=_PROJECT, run_ids=[_HOST], milestone="test",
                                     out_dir=lake.root / "autopilot/runs" / _HOST)
    assert _files(lake.root) == before


def test_advisory_budget_json_and_versioned_dismissal(lake, capsys, monkeypatch):
    before = _files(lake.root)
    clock = [10.0]
    monkeypatch.setattr(experience, "monotonic", lambda: clock[0])
    monkeypatch.setattr(incident_clusters, "monotonic", lambda: clock[0])
    with monkeypatch.context() as snapshot:
        snapshot.setattr(State, "read_query", lambda *args, **kwargs: pytest.fail("Unexpected secondary read"))
        assert experience.advisory_hint(lake, _HOST)
        ticks = iter((10.0, 10.1))
        snapshot.setattr(experience, "monotonic", lambda: next(ticks, 10.1))
        assert experience.advisory_hint(lake, _HOST) is None
    for rid in (_HEALTHY, _REMOTE, _GUARD):
        assert experience.advisory_hint(lake, rid) is None
    assert experience.advisory_hint(lake, _FIRST, window_runs=1) is None
    for rid, count in ((_HOST, 1), (_SECOND, 2)):
        hint = experience.advisory_hint(lake, rid)
        assert hint and hint["distinct_runs"] == count
        stream = io.StringIO()
        run = {"run_id": rid, "project": _PROJECT, "status": "failed"}
        assert set(hint["actions"]) == {"inspect", "triage", "dismiss"}
        rendered = exp_cli.maybe_emit_advisory(lake, run, stream=stream)
        assert rendered and rendered == _cli(lake, capsys, "show", rid)["rsi_advisory"]
        assert all(rendered[key] in stream.getvalue() for key in ("inspect_command", "triage_command", "dismiss_command"))
    with monkeypatch.context() as expired:
        expired.setattr(incident_clusters, "monotonic", lambda: clock[0] + 0.1)
        assert experience.advisory_hint(lake, _HOST) is None
    assert cli.main(["--home", str(lake.root), "exp", "show", _HOST]) == 0
    human = capsys.readouterr()
    assert human.err.count("RSI Advisory Hint") == 1 and "run_id: " + _HOST in human.out
    assert before == _files(lake.root)
    host = experience.advisory_hint(lake, _HOST)
    assert host
    key = host["cluster_key"]
    row = _cli(lake, capsys, "dismiss", "--project", _PROJECT, "--cluster", key, "--reason", "tracked")
    assert row == experience.dismiss_advisory(lake, project=_PROJECT, cluster_key=key, reason="tracked")
    assert row["id"].startswith("rsi:dismiss:v1:") and SCHEMA_VERSION == 2
    assert experience.advisory_hint(lake, _HOST) is None
    assert row in experience.show_run(lake, _HOST)["decisions"]
    assert rsi_custody.is_advisory_dismissed(lake, _PROJECT, key)
    with pytest.raises(ValueError, match="project"):
        rsi_custody.dismiss_advisory(lake, project="absent", cluster_key=key,
                                     find_observed_cluster=experience.find_observed_cluster)
    monkeypatch.setattr(rsi_custody, "__version__", "next")
    assert experience.advisory_hint(lake, _HOST)


def test_snapshot_drift_fails_closed(lake, monkeypatch):
    original = engine.read_run_events_range

    def change(state, rid, **bounds):
        result = original(state, rid, **bounds)
        if result["has_more"]:
            with lake.transaction() as db:
                db.execute("UPDATE autopilot_runs SET fencing_epoch=fencing_epoch+1 WHERE run_id=?", (rid,))
        return result

    monkeypatch.setattr(engine, "read_run_events_range", change)
    with pytest.raises(ValueError, match="changed"):
        experience.show_run(lake, _HOST)


@pytest.mark.parametrize("status", ["failed", "awaiting_decision", "waiting_external", "stopped",
                                    "awaiting_acceptance", "needs_reconciliation", "running"])
def test_non_completed_missing_capture_is_read_only(tmp_path, status):
    state = State(tmp_path / "home")
    node = {"last_run_id": _FIRST*2, "workspace_artifact": {"sha256": "e"*64}}
    directory = _seed(state, _HOST, status, [], node_states={_NODE: node})
    (directory / "artifacts/workspace").mkdir(parents=True)
    before = _files(state.root)
    view = observer_input.read_incident_projection(state, _HOST)
    assert view["status"] == status and view["captures"][0]["status"] == "missing_receipt"
    assert view["completeness"] == "incomplete"
    errors = experience.show_run(state, _HOST)["integrity_errors"]
    assert any(f"ws-{_FIRST*2}.md" in error and "missing_receipt" in error for error in errors)
    assert before == _files(state.root)


def _scope():
    return {"project": _PROJECT, "repo_identity": "project-roots", "commit": "a"*40,
            "applicability": {"workflow": "probe@1", "platform": "linux", "backend": "local"}}


def test_environment_requires_independent_witness():
    scope = _scope()
    witness = {"kind": "independent-review", "workflow_family": "probe", "platform": "linux",
               "causal_dimensions": {"backend": "local"}, "witness_digest": canonical_sha256("review")}
    target = {**scope, "commit": "b"*40, "applicability_witness": witness}
    assert memory.lesson_applies(scope, scope) and not memory.lesson_applies(scope, target)
    source = {**scope, "applicability_class": "environment_bound", "applicability_witness": witness}
    assert memory.lesson_applies(source, target)
    assert not memory.lesson_applies(source, {**target, "applicability_witness": None})
    for forged in (True, {}, None, {**witness, "witness_digest": "0"*64}, {**witness, "platform": "other"}):
        assert not memory.lesson_applies({**source, "applicability_witness": forged}, target)
    for key in ("backend", "platform", "workflow"):
        assert not memory.lesson_applies(source, {**target, "applicability": {**scope["applicability"], key: "other"}})


def _workspace():
    artifact = {"uri": "workspace/probe.md", "sha256": canonical_sha256("probe")}
    capture = {"git_observations_ok": True, "artifact_uri": artifact["uri"], "artifact_sha256": artifact["sha256"],
               "round_end_head": "b"*40, "round_start_head": "a"*40, "git_status_ok": True, "git_status_short": []}
    claim = {"hypothesis": "Reads fail before opening the file", "observation": "The trace records a successful open",
             "evidence_sha256": artifact["sha256"]}
    payload = {"falsified_constraints": [claim]}
    result = {"artifacts": {"response": json.dumps(payload)}}
    reviewer = {"path": "review", "role": "reviewer", "readonly_safe": True, "review_requirement": "required",
                "depends_on": [_NODE], "ref": {"id": "review"}}
    writer = {"path": _NODE, "ref": {"id": "producer"}, "permissions": {"write": ["workspace"], "shell": True}}
    run = {"run_id": _HOST, "leaves": [writer, reviewer], "round": 1, "round_history": [],
           "node_states": {_NODE: {"last_run_id": "w", "workspace_artifact": artifact, "workspace_receipt": capture},
                           "review": {"last_run_id": "r"}}}
    verified = {"run": _HOST, "attempts": {
        "w": {"node": _NODE, "round": 1, "receipt": {"verified": True}, "result": result,
              "ws_receipt_sha": canonical_sha256(capture), "ws_artifact_sha": canonical_sha256(artifact)},
        "r": {"node": "review", "round": 1, "receipt": {"verdict": "approve", "verified": True, "result_sha256": canonical_sha256(result)},
              "output_sha256": canonical_sha256(result), "result": result}}}
    return run, verified


def _evidence(signals):
    evidence = {"run_id": _HOST, "project": _PROJECT, "repo_scope": _scope(), "verified": True,
                "terminal_at": now(), "terminal_status": "completed", "fencing_epoch": 1, "snapshot": "e"*64,
                "signals": signals, "evidence_sha256": canonical_sha256("probe"), "metered_tokens": 12, "wall_seconds": 2}
    return {**evidence, "projection_sha256": canonical_sha256(evidence)}


def test_distill_only_verified_diagnostic_and_keep_blind_isolation(lake):
    run, verified = _workspace()
    directory = lake.root / "autopilot/runs" / _HOST
    signals = _incident_projection.extract_workspace_diagnostic_signals(directory, run, verified)
    evidence = _evidence(signals)
    with lake.transaction() as db:
        db.execute("UPDATE autopilot_runs SET status='completed' WHERE run_id=?", (_HOST,))
    doc = lessons.distill_lessons(lake, evidence, recheck=lambda: evidence)["card"]
    card = memory.lesson_from_markdown(doc["text"], doc["source"])
    assert card and card["category"] == "falsified_constraints" and card["repo_scope"]["commit"] == "b"*40
    assert card["review_sha256"] == verified["attempts"]["r"]["output_sha256"]
    assert memory.lesson_from_markdown(doc["text"].replace(card["review_sha256"], "bad"), doc["source"]) is None
    assert datetime.fromisoformat(doc["expires_at"]) <= datetime.now(UTC) + timedelta(days=30)
    recalled = lessons.recall_lessons(lake, _PROJECT, repo_scope=card["repo_scope"])
    assert recalled["handles"] and "successful open" in recalled["text"]
    terminal = datetime.fromisoformat(card["terminal_at"])
    memory.save(lake, _PROJECT, doc["text"], doc["source"], doc["id"], 1,
                expires_at=(terminal + timedelta(days=60)).isoformat())
    assert not lessons.recall_lessons(lake, _PROJECT, repo_scope=card["repo_scope"], now=terminal + timedelta(days=30))["handles"]
    extra = {"leaf_projections": {_NODE: "blind_problem_brief"}}
    run.update(projection_policy=_projections.PROJECTION_POLICY_V1, config={"inputs": {"extra": extra}},
               initial_context={"extra": extra, "goal": "Probe files", "recalled_lessons": recalled})
    assert "successful open" not in "\n".join(_task_context._context_lines(run, _NODE))


@pytest.mark.parametrize("defect", [
    "approval", "digest", "author", "reviewer", "optional", "same-agent", "git_observations_ok", "native_interruption",
    "evidence_discovery_incomplete", "evidence_read_failures", "evidence_collection_limit_reached", "evidence_omitted_files",
    "truncated_evidence_files", "diff_truncated", "workspace_repo_view_skipped",
])
def test_unverified_diagnostic_produces_no_lesson(tmp_path, defect):
    run, verified = _workspace()
    if defect == "digest":
        run["node_states"][_NODE]["workspace_artifact"]["sha256"] = "f"*64
    elif defect == "approval":
        verified["attempts"]["r"]["receipt"]["verdict"] = "request-changes"
    elif defect == "optional":
        run["leaves"][1]["review_requirement"] = "advisory"
    elif defect == "same-agent":
        run["leaves"][1]["ref"] = run["leaves"][0]["ref"]
    elif defect in {"author", "reviewer"}:
        aid = "w" if defect == "author" else "r"
        verified["attempts"][aid]["result"] = {"summary": "Everything passed"}
    else:
        node = run["node_states"][_NODE]
        node["workspace_receipt"][defect] = defect != "git_observations_ok"
        verified["attempts"]["w"]["ws_receipt_sha"] = canonical_sha256(node["workspace_receipt"])
        payload = json.loads(verified["attempts"]["w"]["result"]["artifacts"]["response"])
        assert not lessons.workspace_diagnostic_signals(node, payload, payload, verified["attempts"]["r"]["output_sha256"], None)
    signals = _incident_projection.extract_workspace_diagnostic_signals(tmp_path / _HOST, run, verified)
    assert not signals
    assert lessons.select_lesson_signal(_evidence(signals)) == {"status": "no-new-lesson", "reason": "no-eligible-signal"}


def test_diagnostic_rows_validate_individually_and_receive_host_scope():
    run, verified = _workspace()
    node = run["node_states"][_NODE]
    digest = verified["attempts"]["r"]["output_sha256"]
    matched = [{"hypothesis": f"Condition {i}", "observation": f"Observed {i}"} for i in range(20)]
    producer = {"falsified_constraints": [*matched, {}, "bad", None]}
    reviewer = {"falsified_constraints": [
        {"assumption": "Unmatched", "observation": "Claimed"}, *matched, matched[0],
        {"hypothesis": "Unmatched", "observation": "Claimed"},
        {**matched[1], "commit": "a"*40}, {**matched[2], "evidence_sha256": "f"*64},
    ]}
    signals = lessons.workspace_diagnostic_signals(node, producer, reviewer, digest, None)
    assert [s["observation"] for s in signals] == [row["observation"] for row in matched]
    for signal in signals:
        assert signal["commit"] == "b"*40 and signal["applicability_class"] == "revision_bound"
        assert signal["source"]["revision"] == node["workspace_artifact"]["sha256"]
        assert signal["review_sha256"] == digest


def _trial():
    run, completed = _workspace()
    run["admission"] = {"trial_roles": {"writer": _NODE, "reviewer": "root/review"}}
    run["leaves"][1]["path"] = completed["attempts"]["r"]["node"] = "root/review"
    run["node_states"]["root/review"] = run["node_states"].pop("review")
    capture = run["node_states"][_NODE]["workspace_receipt"]
    capture["round_start_head"] = capture["round_end_head"]
    completed["attempts"]["w"]["ws_receipt_sha"] = canonical_sha256(capture)
    review = completed["attempts"]["r"]
    reviewed = json.loads(review["result"]["artifacts"]["response"])
    trial = {**reviewed, "measured_candidate": "b"*40, "comparator_commit": "b"*40, "measurement_ref": None,
             "candidate_disposition": "diagnostic_only", "measured_delta_summary": "Inspected file access"}
    review["receipt"]["trial"] = trial
    record = {**trial, "round": 1, "review_sha256": review["output_sha256"], "verdict": "approve",
              "artifact_sha256": canonical_sha256("probe")}
    return run, completed, record


@pytest.mark.parametrize("role", ["w", "r"])
@pytest.mark.parametrize("response", [
    '{"evidence_incomplete":true,"pad":"' + "x"*33000 + '"}', "{broken", "[broken", r'{"bad":"\ud800"}',
], ids=["large", "malformed", "array", "surrogate"])
def test_trial_diagnostic_rejects_excluded_results_before_compact_parsing(tmp_path, role, response):
    run, completed, record = _trial()
    review = completed["attempts"]["r"]
    completed["attempts"][role]["result"] = {"artifacts": {"response": response}}
    review["output_sha256"] = review["receipt"]["result_sha256"] = canonical_sha256(review["result"])
    run["settlement"] = {**record, "review_sha256": review["output_sha256"]}
    assert not _incident_projection.extract_workspace_diagnostic_signals(tmp_path / _HOST, run, completed)


def test_archived_trial_requires_original_independent_review(tmp_path):
    run, completed, record = _trial()
    review = completed["attempts"]["r"]
    run["round_history"] = [{"round": 1, "settlement": record, "node_states": run["node_states"]}]
    run["round"] = 2
    completed["attempts"]["w"]["result"] = {"summary": "Collected experiment data"}
    signals = _incident_projection.extract_workspace_diagnostic_signals(tmp_path / _HOST, run, completed)
    assert signals[0]["review_sha256"] == review["output_sha256"]
    record["falsified_constraints"] = []
    with pytest.raises(ValueError, match="Settlement"):
        _incident_projection.extract_workspace_diagnostic_signals(tmp_path / _HOST, run, completed)


def test_live_wal_and_failed_snapshot_are_distinct(lake):
    engine.read_run_events(lake, _HOST, limit=1)
    before = _files(lake.root)
    assert experience.advisory_hint(lake, _HOST)
    assert _files(lake.root) == before
    with lake.connect() as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("UPDATE autopilot_runs SET fencing_epoch=7 WHERE run_id=?", (_HOST,))
        assert experience.show_run(lake, _HOST)["fencing_epoch"] == 7
        assert db.execute("SELECT COUNT(*) FROM optimizations").fetchone()[0] == 0
    completed = "1" * 16
    _seed(lake, completed, "completed", [])
    with pytest.raises((ValueError, OSError), match="manifest|Manifest"):
        observer_input.read_incident_projection(lake, completed)


def test_identical_retry_and_agent_clusters(tmp_path):
    state = State(tmp_path / "home")
    same = {"node": _NODE, "round": 1, "input_digest": "3"*64}
    events = []
    for aid in (_FIRST, _SECOND):
        events.extend([("leaf_dispatched", {**same, "agent_run_id": aid}),
                       ("leaf_failed", {"node": _NODE, "agent_run_id": aid, "error": "invalid tool"})])
    _seed(state, _HOST, "failed", events)
    for grouping in ("node", "failure_kind", "signature"):
        group, = experience.cluster_failures(state, group_by=grouping)["clusters"]
        assert group["taxonomy"] == "infra_host_defect" and group["run_ids"] == [_HOST]
    hint = experience.advisory_hint(state, _HOST)
    assert hint and hint["taxonomy"] == "infra_host_defect"
    for rid in (_FIRST, _SECOND):
        _seed(state, rid, "failed", [("leaf_failed", {"node": _NODE, "failure_kind": "invalid_trial_feedback"})])
    result = experience.cluster_failures(state, group_by="node")
    assert any(group["node"] == _NODE and group["taxonomy"] == "infra_agent_caused" and group["actionable"]
               for group in result["clusters"])


def test_cluster_isolation_by_project_workflow_version_and_root(lake, capsys):
    event = ("leaf_failed", {"node": _NODE, "error": "invalid response"})
    cases = [("1", "1.0.0", "a"), ("2", "2.0.0", "b"), ("3", "2.0.0", "c"), ("4", "2.0.0", "c")]
    for rid, version, digest in cases:
        _seed(lake, rid * 16, "failed", [event], workflow={"id": "scan", "version": version},
              admission={"coverage": {"root_digest": digest * 64}})
    _seed(lake, "5" * 16, "failed", [event], workflow={"id": "other", "version": "1.0.0"},
          admission={"coverage": {"root_digest": "a" * 64}})
    _seed(lake, "6" * 16, "failed", [event], workflow={"id": "scan", "version": "1.0.0"},
          admission={"coverage": {"root_digest": "a" * 64}})
    with lake.transaction() as db:
        db.execute("INSERT INTO projects VALUES ('other','{}')")
        db.execute("UPDATE autopilot_runs SET project='other',document=json_set(document,'$.project','other') WHERE run_id=?",
                   ("6" * 16,))
    result = _cli(lake, capsys, "failures", "--project", _PROJECT, "--workflow", "scan", "--window-runs", "4")
    family = canonical_sha256(["scan", "behavioral", _NODE, "signature", "invalid response"])
    assert len(result["clusters"]) == 3
    rollup, = result["version_rollups"]
    assert rollup["family_key"] == family and rollup["distinct_runs"] == 4 and len(rollup["versions"]) == 3
    for group in result["clusters"]:
        assert group["family_key"] == family and not group["workflow_unattributed"]
        assert group["cluster_key"] == canonical_sha256(
            [_PROJECT, family, group["workflow_version"], group["workflow_root_digest"]])
        assert group["actionable"] == (group["workflow_root_digest"] == "c" * 64)
    groups = experience.cluster_failures(lake)["clusters"]
    assert any(g["workflow_unattributed"] and g["workflow_id"] == "probe" for g in groups)
    foreign, = [g for g in groups if g["project"] == "other"]
    assert foreign["family_key"] == family and not foreign["actionable"]
    with pytest.raises(ValueError, match="not observed"):
        experience.dismiss_advisory(lake, project=_PROJECT, cluster_key=foreign["cluster_key"])
    assert experience.advisory_hint(lake, "1" * 16) is None
    hint = experience.advisory_hint(lake, "4" * 16)
    assert hint and hint["distinct_runs"] == 2 and hint["actions"]["dismiss"]["run_id"] == "4" * 16


@pytest.mark.parametrize("group_by", ["signature", "failure_kind", "node"])
def test_dismiss_matches_untruncated_witness_and_exact_run(lake, capsys, group_by):
    rid = "1" * 16
    events = [("leaf_failed", {"node": f"root/{n}", "error": f"sqlite failure {n}"}) for n in range(220)]
    _seed(lake, rid, "failed", events)
    result = experience.cluster_failures(lake, project=_PROJECT, group_by=group_by, window_runs=1)
    assert result["truncated"] and not any(g["node"] == "root/219" for g in result["clusters"])
    value = {"signature": "sqlite failure 219", "failure_kind": "leaf_failed", "node": "root/219"}[group_by]
    family = canonical_sha256(["probe", "infra_host_defect", "root/219", group_by, value])
    key = canonical_sha256([_PROJECT, family, None, None])
    with pytest.raises(ValueError, match="not observed"):
        experience.dismiss_advisory(lake, project=_PROJECT, cluster_key=key, run_id=_HEALTHY)
    before = _files(lake.root)
    witness = experience.find_observed_cluster(lake, project=_PROJECT, cluster_key=key)
    assert witness is not None and witness["group_by"] == group_by
    assert before == _files(lake.root)
    row = _cli(lake, capsys, "dismiss", "--cluster", key, "--project", _PROJECT, "--run", rid)
    assert row["observed_in"]["run_id"] == rid and row["observed_in"]["seq"] == 220
    assert row["observed_in"]["group_by"] == group_by


@pytest.mark.parametrize("change", ["epoch", "event", "feedback"])
def test_dismiss_rechecks_witness_inside_commit(lake, change):
    hint = experience.advisory_hint(lake, _HOST)
    assert hint is not None
    key = hint["cluster_key"]

    def race(reader, **options):
        assert reader.read_only
        witness = experience.find_observed_cluster(reader, **options)
        with lake.transaction() as db:
            if change == "epoch":
                db.execute("UPDATE autopilot_runs SET fencing_epoch=7 WHERE run_id=?", (_HOST,))
            elif change == "event":
                db.execute("""UPDATE autopilot_events SET document=json_set(document,'$.details.error','other')
                              WHERE run_id=? AND seq=2""", (_HOST,))
            else:
                db.execute("INSERT INTO optimizations VALUES (?,?,?)",
                           ("rsi:feedback:v1:" + "f" * 64, _PROJECT, json.dumps({"run_id": _HOST})))
        return witness

    with pytest.raises(ValueError, match="changed"):
        rsi_custody.dismiss_advisory(lake, project=_PROJECT, cluster_key=key, run_id=_HOST, find_observed_cluster=race)
    assert not rsi_custody.is_advisory_dismissed(lake, _PROJECT, key)


@pytest.mark.parametrize("kind", ["result", "workspace"])
def test_verified_admission_and_ref_integrity(lake, monkeypatch, tmp_path, kind):
    result = b'{"summary":"diagnostic"}'
    path = lake.root / "runs" / (_HOST * 2) / "result.json"
    if kind == "workspace":
        path = lake.root / "autopilot/runs" / _HOST / "artifacts/workspace" / f"ws-{_HOST * 2}.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(result)
    digest = hashlib.sha256(result).hexdigest()

    def verified(state, rid, *, project):
        item = {"attempt": rid*2, "round": 1, "node": _NODE}
        return {"attempts": [{**item, "verified": True, "status": "failed", "result_sha256": digest}],
                "captures": [{**item, "sha256": digest, "status": "verified"}], "settlements": [], "completeness": "verified"}

    monkeypatch.setattr(observer_input, "read_incident_projection", verified)
    view = experience.show_run(lake, _HOST)
    ref = next(r["ref_id"] for r in view["evidence_refs"] if r["kind"] == kind)
    data = experience.read_ref(lake, _HOST, ref, offset=3, length=9)
    assert data["content"].encode() == result[3:12] and data["slice_sha256"] == hashlib.sha256(result[3:12]).hexdigest()
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        experience.read_ref(lake, _HOST, ref)
    path.unlink()
    target = tmp_path / "unrelated"
    target.write_bytes(result)
    path.symlink_to(target)
    with pytest.raises((ValueError, OSError)):
        experience.read_ref(lake, _HOST, ref)
    for ids, expected in (([_FIRST], "observing"), ([_FIRST, _SECOND], "admitted")):
        packet = experience.inspect_incidents(lake, project=_PROJECT, run_ids=ids, milestone="review")
        assert packet["incidents"][0]["decision"] == expected
        digest = packet.pop("packet_sha256")
        assert digest == canonical_sha256(packet)


def test_cli_human_hook_and_json_parity(lake, monkeypatch, capsys):
    from ergora.interfaces.terminal import autopilot_cli

    run = {"run_id": _HOST, "project": _PROJECT, "status": "failed"}
    monkeypatch.setattr(engine, "inspect_run", lambda *args: run)
    monkeypatch.setattr(autopilot_cli.supervisor, "summarize_run_handoffs",
                        lambda *args: {"handoffs": [], "evidence": [], "truncated": False})
    monkeypatch.setattr(autopilot_cli, "format_run_human", lambda *args, **kwargs: "Run failed")
    command = ["--home", str(lake.root), "workflow", "autopilot", "status", _HOST]
    assert cli.main([*command, "--json"]) == 0
    result = capsys.readouterr()
    assert json.loads(result.out) == run and not result.err
    assert cli.main([*command, "--format", "human", "--events"]) == 0
    assert capsys.readouterr().err.count("RSI Advisory Hint") == 1
    monkeypatch.setattr(experience, "advisory_hint", lambda *args, **kwargs: (_ for _ in ()).throw(ValueError()))
    assert cli.main([*command, "--format", "human"]) == 0
    assert not capsys.readouterr().err


@pytest.mark.parametrize("defect", ["digest", "commit", "confounded", "incomplete"])
def test_producer_disagreement_is_not_corroboration(tmp_path, defect):
    run, completed = _workspace()
    producer = completed["attempts"]["w"]
    payload = json.loads(producer["result"]["artifacts"]["response"])
    if defect in ("confounded", "incomplete"):
        payload[defect] = True
    else:
        key = "evidence_sha256" if defect == "digest" else "commit"
        payload["falsified_constraints"][0][key] = "0"*64
    producer["result"] = {"artifacts": {"response": json.dumps(payload)}}
    assert not _incident_projection.extract_workspace_diagnostic_signals(tmp_path / _HOST, run, completed)


def test_filtered_reference_survives_display_limit(tmp_path):
    state = State(tmp_path / "home")
    failures = [("leaf_failed", {"node": f"n{i}", "error": f"error {i}"}) for i in range(550)]
    _seed(state, _HOST, "failed", failures)
    doc = experience.show_run(state, _HOST)
    assert doc["truncated"] and len(canonical_json_bytes(doc)) < 65536
    filtered = experience.show_run(state, _HOST, leaf="n549")
    ref = filtered["evidence_refs"][0]["ref_id"]
    assert all(r["ref_id"] != ref for r in doc["evidence_refs"])
    assert "error 549" in experience.read_ref(state, _HOST, ref)["content"]


def test_interrupted_writer_capture_uses_original_round_once(tmp_path):
    state = State(tmp_path / "home")
    attempt = _FIRST * 2
    head = "a" * 40
    directory = _seed(state, _HOST, "failed", [], config={"workspace_dir": str(tmp_path)})
    result = sandbox._AcceptanceExecResult(0, False, False, 0.25, b"ok", False, b"", False, None, True, True, True)
    acceptance._persist_acceptance_outcome(directory, result, head, capture_context={
        "round": 1, "instance": _NODE, "agent_run_id": attempt, "workspace_dir": str(tmp_path),
        "workspace_identity": identity.workspace_identity(tmp_path), "baseline_head": head, "round_start_head": head,
        "acceptance_spec": {"argv": ["true"], "isolation": "detached-worktree", "timeout_seconds": 30, "expose_output": False},
    })
    receipt, artifact = seal.recover_and_load_round_capture(directory, instance=_NODE, agent_run_id=attempt, expected_round=1)
    nodes = {_NODE: {"last_run_id": attempt, "status": "failed", "completed_round": 0,
                     "workspace_receipt": receipt, "workspace_artifact": artifact}}
    with state.transaction() as db:
        doc = json.loads(db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (_HOST,)).fetchone()[0])
        doc.update(round=2, node_states=nodes, round_history=[{"round": 1, "node_states": nodes, "partial": True}])
        doc = _rounds.compact_round_history(directory, doc)
        db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (json.dumps(doc), _HOST))
    before = _files(state.root)
    projection = observer_input.read_incident_projection(state, _HOST)
    item, = projection["attempts"]
    capture, = projection["captures"]
    assert item["round"] == capture["round"] == 1 and capture["status"] == "verified"
    assert capture["sha256"] == artifact["sha256"] and before == _files(state.root)


def _lesson(lake, scope):
    source = {"uri": "runs/probe", "revision": canonical_sha256("probe")}
    card = {"category": "failure_signature", "run_id": _HOST, "repo_scope": scope, "statement": "Probe failed",
            "terminal_at": now(), "evidence_sha256": source["revision"]}
    doc = memory.record_lesson_card(lake, _PROJECT, card, source)["card"]
    assert doc
    return card, doc


@pytest.mark.parametrize("defect", ["valid", "digest", "environment"])
def test_matching_witnesses_must_independently_validate(lake, defect):
    witness = {"kind": "independent-review", "workflow_family": "probe", "platform": "linux",
               "causal_dimensions": {"backend": "local"}, "witness_digest": canonical_sha256("review")}
    if defect == "digest":
        witness["witness_digest"] = "x" * 64
    if defect == "environment":
        witness["platform"] = "other"
    source = {**_scope(), "applicability_class": "environment_bound", "applicability_witness": witness}
    target = {**_scope(), "commit": "b"*40, "applicability_witness": deepcopy(witness)}
    _lesson(lake, source)
    assert memory.lesson_applies(source, target) == (defect == "valid")
    assert bool(lessons.recall_lessons(lake, _PROJECT, repo_scope=target)["handles"]) == (defect == "valid")


def test_terminal_identity_survives_correction_and_shared_publication(lake, tmp_path):
    card, doc = _lesson(lake, _scope())
    terminal = datetime.fromisoformat(card["terminal_at"])
    later = (terminal + timedelta(days=10)).isoformat()
    extended = (terminal + timedelta(days=40)).isoformat()
    draft = tmp_path / "lesson.md"
    original = shared_cases.lesson_draft(doc)
    draft.write_text(original)
    shared_cases.publish(lake.root, draft, 0, sha256=hashlib.sha256(draft.read_bytes()).hexdigest())
    correction = doc["text"].replace(card["terminal_at"], later)
    with pytest.raises(ValueError, match="original"):
        memory.save(lake, _PROJECT, correction, doc["source"], doc["id"], 1, expires_at=extended)
    corrected = memory.save(lake, _PROJECT, doc["text"], doc["source"], doc["id"], 1, expires_at=extended)
    assert corrected["expires_at"] == doc["expires_at"]
    with pytest.raises(ValueError, match="original"):
        shared_cases.lesson_draft({**corrected, "text": correction}, revision=2)
    revision = shared_cases.lesson_draft(doc, revision=2)
    for changed in (revision.replace(card["terminal_at"], later), revision.replace(doc["expires_at"], extended)):
        draft.write_text(changed)
        with pytest.raises(ValueError, match="terminal"):
            shared_cases.publish(lake.root, draft, 1, sha256=hashlib.sha256(draft.read_bytes()).hexdigest())
    assert not lessons.recall_lessons(lake, _PROJECT, repo_scope=_scope(), now=terminal + timedelta(days=32))["handles"]
    memory.delete(lake, _PROJECT, doc["id"], 2)
    handles = lessons.recall_lessons(lake, _PROJECT, repo_scope=_scope(), now=terminal + timedelta(days=12))["handles"]
    assert len(handles) == 1 and handles[0]["uri"].startswith("shared-case://")
    assert not lessons.recall_lessons(lake, _PROJECT, repo_scope=_scope(), now=terminal + timedelta(days=32))["handles"]


def test_wall_budget_requires_distinct_runs(tmp_path):
    state = State(tmp_path / "home")
    event = ("run_failed", {"error": "wall_seconds budget timeout (budget.wall_seconds)"})
    for count, rid in enumerate((_FIRST, _SECOND), 1):
        _seed(state, rid, "failed", [event, event])
        group, = experience.cluster_failures(state)["clusters"]
        assert group["taxonomy"] == "budget_exhausted"
        assert group["distinct_runs"] == count and group["actionable"] == (count == 2)


@pytest.mark.parametrize(("name", "details", "expected"), [
    ("leaf_failed", {"status": "budget_exhausted", "error": "gateway"}, "budget_exhausted"),
    ("leaf_failed", {"timeout_reason": "wall_timeout", "error": "guard rejected"}, "budget_exhausted"),
    ("leaf_failed", {"failure_kind": "budget_exhausted"}, "budget_exhausted"),
    ("checkpoint_waiting", {"kind": "budget_exhausted"}, "budget_exhausted"),
    ("budget_exhausted", {}, "budget_exhausted"),
    ("run_failed", {"error": "InsufficientHeadroom"}, "budget_exhausted"),
    ("run_failed", {"failure_kind": "PromptCapacityError"}, "budget_exhausted"),
    ("run_failed", {"timeout_reason": "wall_timeout", "subtree_cleanup_confirmed": False}, "infra_host_defect"),
    ("run_failed", {"error": "Traceback gateway DNS guard rejected"}, "infra_host_defect"),
    ("leaf_failed", {"failure_kind": "provider_quota_exhausted", "error": "budget exhausted"}, "infra_external"),
    ("guard_rejected", {"error": "invalid tool"}, "guard_worked"),
    ("leaf_failed", {"error": "DNS gateway outage"}, "infra_external"),
])
def test_structured_incidents_and_retry_taxonomy(name, details, expected):
    events = [{"event": name, "seq": seq, "run_id": _HOST,
               "details": {**details, "input_digest": "same", "agent_run_id": aid, "node": _NODE}}
              for seq, aid in enumerate((_FIRST, _SECOND), 1)]
    item, = incident_clusters.failures(events)
    assert item["taxonomy"] == expected


@pytest.mark.parametrize("reason", ["wall_timeout", "guard_rejected", "network_outage"])
def test_passive_or_budget_event_cannot_seed_host_defect(reason):
    common = {"node": _NODE, "input_digest": "same", "signature": "shared timeout"}
    events = [{"event": "leaf_failed", "seq": seq, "run_id": _HOST,
               "details": {**common, "agent_run_id": aid, "timeout_reason": timeout}}
              for seq, (aid, timeout) in enumerate(((_FIRST, reason), (_SECOND, "inactivity")), 1)]
    item, = incident_clusters.failures(events)
    assert item["taxonomy"] == {"wall_timeout": "budget_exhausted", "guard_rejected": "guard_worked",
                                "network_outage": "infra_external"}[reason]


def test_distinct_nodes_keep_separate_episodes_and_dismissals(lake):
    rid = "9" * 16
    events = [("run_failed", {"node": node, "error": f"RuntimeError workspace/ws-{aid}.md"})
              for node in ("alpha", "beta") for aid in (_FIRST, _SECOND)]
    _seed(lake, rid, "failed", events)
    view = experience.show_run(lake, rid)
    assert [(i["node"], i["signature"]) for i in view["incidents"]] == [
        ("alpha", "runtimeerror workspace/ws-<id>.md"), ("beta", "runtimeerror workspace/ws-<id>.md")]
    key = view["rsi_advisory"]["cluster_key"]
    decision = experience.dismiss_advisory(lake, project=_PROJECT, cluster_key=key)
    groups = experience.cluster_failures(lake, project=_PROJECT)["clusters"]
    assert [g["node"] for g in groups if g["dismissed"]] == ["alpha"]
    hint = experience.advisory_hint(lake, rid)
    assert hint is not None and hint["cluster_key"] != key
    assert experience.show_run(lake, rid)["decisions"] == [decision]
    assert not experience.show_run(lake, _HOST)["decisions"]


@pytest.mark.parametrize("value", [True, 0, -1, 1.5, "2"])
def test_invalid_round_selectors_fail_before_reading_evidence(lake, value):
    with pytest.raises(ValueError, match="round"):
        experience.show_run(lake, _FIRST, round_number=value)
    with pytest.raises(ValueError, match="round"):
        experience.diff_runs(lake, _FIRST, _SECOND, round_b=value)


def test_experiment_invalid_selectors_and_bounds(lake):
    for cursor in ("", "garbage", "z/x", "2026-02-30T15:04:05/" + _FIRST, now() + "/../other", now() + "/invalid"):
        with pytest.raises(ValueError, match="Invalid inventory cursor"):
            experience.list_runs(lake, cursor=cursor)
    for match in (experience.Selection(attempt="absent"), experience.Selection(leaf="missing")):
        with pytest.raises(ValueError, match="No evidence"):
            experience.show_run(lake, _FIRST, **match)
    with pytest.raises(ValueError, match="No evidence"):
        experience.diff_runs(lake, _FIRST, _SECOND, leaf="absent")
    assert experience.diff_runs(lake, _FIRST, _HEALTHY, leaf=_NODE)["b"]["warnings"]
    ref = experience.show_run(lake, _HOST)["evidence_refs"][0]["ref_id"]
    end = experience.read_ref(lake, _HOST, ref)["total_bytes"]
    empty = experience.read_ref(lake, _HOST, ref, offset=end)
    assert empty["content"] == "" and empty["size"] == 0 and not empty["truncated"]
    with pytest.raises(ValueError, match="Read offset exceeds artifact size"):
        experience.read_ref(lake, _HOST, ref, offset=end + 1)
    for key in ("0" * 63, "z" * 64, None):
        with pytest.raises(ValueError, match="Invalid cluster key"):
            experience.dismiss_advisory(lake, project=_PROJECT, cluster_key=key)
    assert not experience.cluster_failures(lake, project="unknown")["clusters"]


def test_exact_attemptless_witness_and_tampered_digest(tmp_path, monkeypatch):
    state = State(tmp_path / "data")
    details = {"error": "RuntimeError in gateway", "node": _NODE}
    _seed(state, _HOST, "failed", [
        ("leaf_failed", {**details, "_truncated": True}),
        ("leaf_failed", {**details, "agent_run_id": _FIRST}),
        ("run_failed", details),
    ])
    monkeypatch.setattr(observer_input, "read_incident_projection", lambda *args, **kwargs: {
        "attempts": [], "captures": [], "settlements": [], "completeness": "verified"})
    packet = experience.inspect_incidents(state, project=_PROJECT, run_ids=[_HOST], milestone="example")
    group, = packet["incidents"]
    assert group["decision"] == "admitted" and group["witnesses"][_HOST]["seq"] == 3
    ref = next(item for item in packet["evidence_refs"] if item["key"] == 3)
    assert incident_clusters.verify_triage_evidence(
        state, packet, group["cluster_key"], read_projection=observer_input.read_incident_projection) == [ref["ref_id"]]
    witness = group["witnesses"][_HOST]
    witness["seq"] = 2
    with pytest.raises(ValueError, match="Failure absent"):
        incident_clusters.verify_triage_evidence(
            state, packet, group["cluster_key"], read_projection=observer_input.read_incident_projection)
    witness["ref_id"] = next(item["ref_id"] for item in packet["evidence_refs"] if item["key"] == 2)
    with pytest.raises(ValueError, match="Failure absent"):
        incident_clusters.verify_triage_evidence(
            state, packet, group["cluster_key"], read_projection=observer_input.read_incident_projection)
    witness.update(seq=3, ref_id=ref["ref_id"])
    original_sha = ref["sha256"]
    ref["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="sealed event"):
        incident_clusters.verify_triage_evidence(
            state, packet, group["cluster_key"], read_projection=observer_input.read_incident_projection)
    ref["sha256"] = original_sha
    ref_1 = next(item for item in packet["evidence_refs"] if item["key"] == 1)
    witness.update(seq=1, ref_id=ref_1["ref_id"])
    with pytest.raises(ValueError, match="Failure absent"):
        incident_clusters.verify_triage_evidence(
            state, packet, group["cluster_key"], read_projection=observer_input.read_incident_projection)
    witness.update(seq=3, ref_id=ref["ref_id"])
    with pytest.raises(ValueError, match="Incident snapshot changed"):
        incident_clusters.verify_triage_evidence(
            state, packet, group["cluster_key"],
            read_projection=lambda *a, **kw: {"attempts": [], "completeness": "incomplete"},
        )


def test_verified_budget_checkpoint_observes_operator_tightening(tmp_path, monkeypatch):
    state = State(tmp_path / "data")
    monkeypatch.setattr(observer_input, "read_incident_projection", lambda *args, **kwargs: {
        "attempts": [], "captures": [], "settlements": [], "completeness": "verified"})
    for rid in (_FIRST, _SECOND):
        _seed(state, rid, "failed", [
            ("budget_exhausted", {}),
            ("checkpoint_waiting", {"kind": "budget_exhausted", "operator_timeout_seconds": 5,
                                    "default_timeout_seconds": 60}),
        ])
    packet = experience.inspect_incidents(state, project=_PROJECT, run_ids=[_FIRST, _SECOND], milestone="example")
    group, = packet["incidents"]
    assert group["distinct_runs"] == 2 and group["decision"] == "observing"
    assert not experience.advisory_hint(state, _FIRST)


def test_evidence_utf8_page_boundary(lake):
    rid = "9" * 16
    _seed(lake, rid, "failed", [("leaf_failed", {"error": "问题 🔎"})])
    ref = experience.show_run(lake, rid)["evidence_refs"][0]["ref_id"]
    raw = experience.read_ref(lake, rid, ref)["content"].encode()
    split = raw.index("🔎".encode())
    first = experience.read_ref(lake, rid, ref, length=split + 3)
    assert first["next_offset"] == split and first["slice_sha256"] == hashlib.sha256(raw[:split]).hexdigest()
    rest = experience.read_ref(lake, rid, ref, offset=first["next_offset"])
    assert rest["next_offset"] is None and (first["content"] + rest["content"]).encode() == raw
    assert experience.read_ref(lake, rid, ref, offset=split + 1)["encoding"] == "base64"
