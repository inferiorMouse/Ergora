"""Resolving citations is independent of the evidence-report-v1 acceptance contract."""

import json
import subprocess
from copy import deepcopy

import pytest
import yaml
from fixtures.autopilot_support import events, make_project, mutate_run, report_document, workspace_reply
from fixtures.git_support import commit_files, init_git_repo
from fixtures.workflow_support import grant

from ergora.agents import run_inspection
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.autopilot import handoff
from ergora.autopilot.attempts import _agent_receipts
from ergora.autopilot.coordination import engine, observer_input
from ergora.autopilot.policy import _types
from ergora.autopilot.state import _store
from ergora.configuration import projects
from ergora.definitions import evidence_report, workflows
from ergora.evidence import agent_sources
from ergora.identity import sha256_bytes
from ergora.interfaces import cli
from ergora.operations import experience
from ergora.storage.state import State


def test_invalid_response_json_reports_only_coordinates_and_stable_reason():
    document = {"artifacts": {"response": '{\n  "markdown": "untrusted text",\n  BAD}'}}
    with pytest.raises(evidence_report.InvalidEvidenceReportError) as caught:
        evidence_report.validate_evidence_report_document(document)
    assert str(caught.value) == "Invalid evidence report: artifacts.response (invalid_json at line 3 column 3)"
    assert caught.value.diagnostic() == {"field": "artifacts.response", "reason": "invalid_json", "line": 3, "column": 3}
    document["artifacts"]["response"] = '{"untrusted":1,"untrusted":2}'
    with pytest.raises(evidence_report.InvalidEvidenceReportError) as duplicate:
        evidence_report.validate_evidence_report_document(document)
    assert duplicate.value.diagnostic() == {"field": "artifacts.response", "reason": "invalid_json"}
    assert "untrusted" not in str(duplicate.value)


@pytest.mark.usefixtures("source_task_mcp", "supported_headless_preflight")
def test_malformed_report_retries_with_coordinates_and_replays_rejected_delivery(tmp_path, monkeypatch):
    state, _ = make_project(tmp_path)
    malformed = '{\n"markdown": "unescaped "quote" in prose", "html": "", "sources": [], "limitations": []}'
    replies = iter([{"artifacts": {"response": malformed}}, report_document()])
    usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}

    def command(self, request):
        return workspace_reply(request, {"summary": "Report", **next(replies)}, usage=usage)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    config = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Report", "auto_accept": True, "mode": "task-mcp"}
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "completed", run.get("stop_reason")
    directory = _store.run_dir(state, run["run_id"])
    journal = events(directory)
    first, second = [event["details"] for event in journal if event["event"] == "leaf_dispatched"]
    assert first["timeout_grant"] == second["timeout_grant"]
    rejected, accepted = first["agent_run_id"], second["agent_run_id"]
    assert rejected != accepted and run["node_states"]["root/author"]["attempts"] == 2
    cold = State(state.root)
    original = run_inspection.inspect_run(cold, "demo-proj", rejected)
    assert original["result"]["document"]["artifacts"]["response"] == malformed
    assert original["run"]["status"] == "failed"
    assert original["run"]["host_validation"]["provider_status"] == "succeeded"
    leaf, = run["leaves"]
    receipt = _agent_receipts.verify_agent_leaf(cold, engine.inspect_run(cold, run["run_id"]), leaf)
    assert b"field=artifacts.response, reason=invalid_json, line=2, column=25" in receipt.task
    assert b"unescaped" not in receipt.task and rejected.encode() in receipt.task
    snapshot = workflows.inspect_manifest(directory / "manifest")["manifest"]["root"]["digest"]
    observed = observer_input.read(cold, "demo-proj", run["run_id"], snapshot)
    assert set(observed["attempts"]) == {accepted} and set(observed["failed_attempts"]) == {rejected}
    failure = observed["failed_attempts"][rejected]
    assert failure["status"] == "failed" and failure["failure_kind"] == "invalid_evidence_report"
    assert failure["result_sha256"] == original["result"]["sha256"]
    assert failure["tokens"] == 120 and observed["tokens"] == 240
    projection = observer_input.read_incident_projection(cold, run["run_id"])
    assert projection["completeness"] == "verified"
    assert {item["attempt"]: item["status"] for item in projection["attempts"]} == {accepted: "completed", rejected: "failed"}
    attempts = {item["attempt"]: item for item in projection["attempts"]}
    assert evidence_report.provenance(attempts[accepted]) == evidence_report.provenance(receipt.receipt)
    assert not attempts[rejected].keys() & set(evidence_report.PROVENANCE_FIELDS)
    second["timeout_grant"]["deadline_epoch"] += 1
    with pytest.raises(ValueError, match="extended original deadline"):
        observer_input._retry_costs(cold, directory, run, run["leaves"], journal)
    (cold.root / "runs" / f"{rejected}.mcp-native.jsonl").unlink()
    with pytest.raises(ValueError, match="receipt"):
        engine.inspect_run(cold, run["run_id"])
    with pytest.raises(ValueError, match="receipt"):
        observer_input.read(cold, "demo-proj", run["run_id"], snapshot)


@pytest.mark.usefixtures("source_task_mcp", "supported_headless_preflight")
@pytest.mark.parametrize("interrupt", ["leaf_failed", "response_contract_retried"])
def test_report_retry_requires_original_audit_after_restart(tmp_path, monkeypatch, interrupt):
    state, _ = make_project(tmp_path)
    calls = []

    def command(self, request):
        calls.append(request.role)
        return workspace_reply(request, {"summary": "Report", "artifacts": {"response": "{}"}})

    def crash(event):
        if event["event"] == interrupt:
            raise SystemExit("Interrupted")

    monkeypatch.setattr(AntigravityBackend, "command", command)
    config = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Report", "mode": "task-mcp"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    with pytest.raises(SystemExit, match="Interrupted"):
        engine.advance_run(state, run["run_id"], on_event=crash)
    audit, = (state.root / "runs").glob("*.mcp-native.jsonl")
    audit.unlink()
    with pytest.raises(ValueError, match="receipt"):
        engine.advance_run(State(state.root), run["run_id"])
    assert calls == ["inspector"]


@pytest.mark.usefixtures("supported_headless_preflight")
@pytest.mark.parametrize(("limit", "elapsed", "attempts"), [(0, 0, 1), (1, 0, 2), (2, 0, 3), (2, 9.5, 1), (2, 10, 1)])
def test_invalid_report_stays_failed_after_retry_or_wall_budget(tmp_path, limit, elapsed, attempts):
    state, _ = make_project(tmp_path)
    now = [1.0]
    calls = []

    def invalid(request):
        calls.append(request["agent_run_id"])
        now[0] += elapsed
        return {"status": "succeeded", "result": {"artifacts": {"response": '{"markdown":"bad "quote""}'}}}

    config = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Report", "mode": "text-only",
              "budget": {"max_retries": limit, "wall_seconds": 10}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=invalid, clock=lambda: now[0]))
    node = run["node_states"]["root/author"]
    assert run["status"] == "failed" and node["failure_diagnostic"]["reason"] == "invalid_json"
    assert not run.get("acceptance_report") and not node.get("output_sha256")
    assert len(set(calls)) == len(calls) == attempts
    journal = events(_store.run_dir(state, run["run_id"]))
    assert [e["details"]["agent_run_id"] for e in journal if e["event"] == "leaf_failed"] == calls
    assert [e["details"]["agent_run_id"] for e in journal if e["event"] == "response_contract_retried"] == calls[:-1]


@pytest.mark.usefixtures("supported_headless_preflight")
def test_report_retry_keeps_schema_location_across_transport_interruption(tmp_path):
    state, _ = make_project(tmp_path)
    calls = []

    def respond(request):
        calls.append(request["agent_run_id"])
        if len(calls) == 1:
            return {"status": "succeeded", "result": report_document(sources=[{}])}
        assert calls[0] in request["task_text"]
        assert "field=sources[0], reason=expected_four_nonempty_strings" in request["task_text"]
        if len(calls) == 2:
            return {"status": "failed", "error": "SSE EOF"}
        return {"status": "succeeded", "result": report_document()}

    config = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Report", "mode": "text-only", "auto_accept": True}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=respond))
    assert len(calls) == 3 and run["status"] == "completed"
    assert engine.inspect_run(State(state.root), run["run_id"])["status"] == "completed"


def test_unsupported_rank_claim_is_structurally_valid_and_unverified():
    payload = {"markdown": "All 32 ranks passed.", "html": "", "sources": [], "limitations": []}
    document = report_document(**payload)
    validated = evidence_report.validate_evidence_report_document(document)
    assert validated["markdown"] == payload["markdown"]
    assert validated["sources"] == [] and validated["limitations"] == []
    assert validated["html"].startswith("<!doctype html>") and "All 32 ranks passed." in validated["html"]
    for report in (document, payload):
        assert evidence_report.assess_report_sources(report, frozen_sources=[]) == {
            "resolved_sources": [], "unresolved_sources": [], "evidentiary_status": "unverified",
            "phantom_citations": [], "uncited_sources": [], "unreconciled_visual_values": [],
        }


def test_supplied_uri_path_and_record_id_resolve_against_frozen_run_inputs():
    log = workflows.OperatorEvidence("rank.log", b"rank 0 passed").entry(1)
    frozen = [log, {"path": "src/train.py", "file_sha256": "b" * 64}, {"id": "job-17"}]
    supplied = [
        {"id": "A", "reference": log["uri"], "identity": "sha256:" + log["sha256"], "coverage": "rank 0"},
        {"id": "B", "reference": "src/train.py", "identity": "b" * 64, "coverage": "lines 5-7"},
        {"id": "job-17", "reference": "Job receipt", "identity": "not supplied", "coverage": "status"},
    ]
    document = report_document(markdown="Rank 0 passed [A] in train.py [B] with job receipt [job-17].", sources=supplied)
    original = deepcopy((document, frozen))
    result = evidence_report.assess_report_sources(document, frozen_sources=iter(frozen))
    assert result == {
        "resolved_sources": supplied, "unresolved_sources": [], "evidentiary_status": "verified_refs",
        "phantom_citations": [], "uncited_sources": [], "unreconciled_visual_values": [],
    }
    assert (document, frozen) == original
    assert evidence_report.validate_evidence_report_document(document)["sources"] == supplied


def test_one_valid_and_one_stale_reference_leave_report_unverified():
    valid = {"id": "A", "reference": "run/log", "identity": "a" * 64, "coverage": "tail"}
    stale = {"id": "B", "reference": "run/config", "identity": "b" * 64, "coverage": "settings"}
    frozen = {"run/log": "a" * 64, "run/config": "c" * 64}
    document = report_document(sources=[valid, stale])
    for report in (document, evidence_report.validate_evidence_report_document(document)):
        result = evidence_report.assess_report_sources(report, frozen_sources=frozen)
        assert result["evidentiary_status"] == "unverified"
        assert result["resolved_sources"] == [valid]
        assert result["unresolved_sources"] == [stale]


def test_mismatched_digest_missing_reference_and_cross_source_substitution_are_visible():
    permitted = {"id": "A", "reference": "run/log", "identity": "a" * 64, "coverage": "tail"}
    contradicted = {**permitted, "identity": "b" * 64}
    missing = {**permitted, "reference": "other/log"}
    unknown = {**permitted, "reference": "run/unpinned"}
    frozen = {"run/log": "a" * 64, "run/control": "b" * 64, "run/unpinned": {}}
    unresolved = [contradicted, missing, unknown]
    for good in ([], [permitted]):
        report = evidence_report.validate_evidence_report_document(report_document(sources=[*good, *unresolved]))
        result = evidence_report.assess_report_sources(report, frozen_sources=frozen)
        assert result == {
            "resolved_sources": good, "unresolved_sources": unresolved, "evidentiary_status": "unverified",
            "phantom_citations": [], "uncited_sources": ["A"], "unreconciled_visual_values": [],
        }
    result = evidence_report.assess_report_sources({"sources": [missing]}, frozen_sources=[permitted])
    assert result["evidentiary_status"] == "unverified"


@pytest.mark.parametrize("field", ["id", "uri", "path", "sha256"])
def test_every_supplied_locator_and_digest_must_belong_to_one_record(field):
    source = {"id": "log", "uri": "evidence/log", "path": "rank.log", "sha256": "a" * 64}
    other = {"id": "config", "uri": "evidence/config", "path": "config.json", "sha256": "b" * 64}
    mixed = {**source, field: other[field]}
    result = evidence_report.assess_report_sources({"sources": [source, mixed]}, frozen_sources=[source, other])
    assert result == {
        "resolved_sources": [source], "unresolved_sources": [mixed], "evidentiary_status": "unverified",
        "phantom_citations": [], "uncited_sources": [], "unreconciled_visual_values": [],
    }


def test_ambiguous_source_alias_needs_a_matching_revision():
    versions = [{"path": "run/log", "sha256": value * 64} for value in ("a", "b")]
    ambiguous = {"id": "A", "reference": "run/log", "identity": "not supplied", "coverage": "tail"}
    pinned = {**ambiguous, "identity": versions[0]["sha256"]}
    document = report_document(sources=[ambiguous, pinned])
    result = evidence_report.assess_report_sources(document, frozen_sources=versions)
    assert result == {
        "resolved_sources": [pinned], "unresolved_sources": [ambiguous], "evidentiary_status": "unverified",
        "phantom_citations": [], "uncited_sources": ["A"], "unreconciled_visual_values": [],
    }


def test_shared_digest_does_not_disambiguate_distinct_frozen_inputs():
    frozen = [{"id": name, "path": "run/log", "sha256": "a" * 64} for name in ("first", "second")]
    source = {"id": "A", "reference": "run/log", "identity": "a" * 64, "coverage": "tail"}
    result = evidence_report.assess_report_sources(report_document(sources=[source]), frozen_sources=frozen)
    assert result == {
        "resolved_sources": [], "unresolved_sources": [source], "evidentiary_status": "unverified",
        "phantom_citations": [], "uncited_sources": ["A"], "unreconciled_visual_values": [],
    }


def test_generic_reference_can_name_an_id_or_uri_but_explicit_paths_cannot_name_ids():
    frozen = [{"uri": "shared", "id": "log", "sha256": "a" * 64},
              {"uri": "other", "id": "shared", "sha256": "b" * 64}]
    ambiguous = {"reference": "shared", "id": "A", "identity": "not supplied", "coverage": "full"}
    pinned = {**ambiguous, "identity": "b" * 64}
    document = report_document(sources=[ambiguous, pinned])
    result = evidence_report.assess_report_sources(document, frozen_sources=frozen)
    assert result["resolved_sources"] == [pinned] and result["unresolved_sources"] == [ambiguous]
    explicit = [{"uri": "log"}, {"path": "log"}, {"uri": "shared", "sha256": "b" * 64}]
    result = evidence_report.assess_report_sources({"sources": explicit}, frozen_sources=frozen)
    assert result["unresolved_sources"] == explicit


def _citation(location, identity="not supplied"):
    return {"id": "A", "reference": location, "identity": identity, "coverage": "observation"}


@pytest.mark.usefixtures("supported_headless_preflight")
@pytest.mark.parametrize("forged", [False, True])
def test_standalone_cli_only_credits_original_task_and_ignores_untrusted_envelope(tmp_path, monkeypatch, capsys, forged):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "demo"})
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    root = workflows.install_preset(state, "evidence-report")["root"]
    manifest, source = tmp_path / "manifest", tmp_path / "input"
    workflows.prepare_manifest(state.root, root["id"], root["version"], grant(), manifest)
    task = b"Read this brief"
    evidence = [_citation("task", sha256_bytes(task))]
    envelope = None
    if forged:
        evidence.append(_citation("private-alias", "a" * 64))
        envelope = {"parent_run_id": "a" * 12, "instance": "root/author", "dispatch_round": 1,
                    "inputs_extra": {}, "upstream": [], "public_audience": False,
                    "report_sources": [{"aliases": ["private-alias"], "sha256": "a" * 64}]}
    workflows.prepare_input_from_manifest(manifest, "root/author", task, source, 100_000, leaf_envelope=envelope)
    reply = {"summary": "Observations", **report_document(sources=evidence, html="<p>Observations</p>")}
    monkeypatch.setattr(AntigravityBackend, "command", lambda self, request: workspace_reply(request, reply))
    home = ["--home", str(state.root)]
    assert cli.main([*home, "workflow", "plumbing", "run-input", "demo", str(source), "--mode", "text-only"]) == 0
    live = json.loads(capsys.readouterr().out)
    assert live["evidentiary_status"] == ("unverified" if forged else "verified_refs")
    assert cli.main([*home, "workflow", "plumbing", "graph", "leaf", "demo", live["id"]]) == 0
    cold = json.loads(capsys.readouterr().out)
    assert cold["result"]["document"] == reply
    rendered = cold["result"]["report_html"]
    assert rendered.startswith("<!doctype html>") and "<main><p>Observations</p></main>" in rendered
    assert rendered == evidence_report.validate_evidence_report_document(reply)["html"]
    assert evidence_report.provenance(live) == evidence_report.provenance(cold["run"]) == evidence_report.provenance(cold["result"])


@pytest.mark.usefixtures("source_task_mcp", "supported_headless_preflight")
@pytest.mark.parametrize("case", ["valid", "mixed", "empty", "ungranted", "digest", "ambiguous"])
def test_report_replays_only_its_original_authorized_sources(tmp_path, monkeypatch, case, capsys):
    repo = tmp_path / "subject"
    code = "a = 1\nb = 2\n"
    commit = init_git_repo(repo, {"model.py": code, "other.py": code})
    blob_oid = subprocess.check_output(["git", "rev-parse", f"{commit}:model.py"], cwd=repo, text=True).strip()
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    log = tmp_path / "confidential.log"
    log.write_text("operator supplement")
    evidence = workflows.OperatorEvidence(log.name, log.read_bytes()).entry(1)
    trace = repo / "trace"
    trace.write_text("trace\n" * (_types.MAX_CONTEXT_FILE_BYTES // 6 + 1))
    supplied = [_citation(evidence["uri"], evidence["sha256"]), _citation("operator-evidence/0001"),
                _citation("sha256:" + evidence["sha256"]), _citation(log.name),
                _citation(f"{commit}:model.py", sha256_bytes(code.encode())),
                _citation("model.py", blob_oid),
                _citation("repo/model.py", sha256_bytes(code.encode())),
                _citation("context/0000", sha256_bytes(trace.read_bytes()))]
    paths = ["model.py"]
    if case == "mixed":
        supplied = [supplied[0], _citation(log.name, sha256_bytes(b"stale"))]
    if case == "empty":
        supplied = []
    if case == "ungranted":
        supplied = [_citation(f"{commit}:other.py"), _citation("repo/other.py"), _citation("https://docs.invalid/")]
    if case == "digest":
        supplied = [_citation(sha256_bytes(code.encode()))]
    if case == "ambiguous":
        paths.append("other.py")
        supplied = [_citation("sha256:" + sha256_bytes(code.encode())), _citation("repo/model.py", blob_oid)]
    status = "verified_refs" if case in ("valid", "digest") else "unverified"
    reply = {"summary": "Observations", **report_document(sources=supplied)}
    calls = []

    def command(self, request):
        assert not calls
        calls.append(request.role)
        return workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    config = {"project": "demo", "workflow": "evidence-report", "goal": "Report", "mode": "task-mcp",
              "auto_accept": case != "valid", "inputs": {"repo_view": {"commit": commit, "paths": paths},
                                             "context_files": ["trace"]}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(evidence_files=(log,)))
    if case == "valid":
        assert run["status"] == "awaiting_acceptance"
        pending = engine.inspect_run(state, run["run_id"])
        assert pending["acceptance_report"]["leaf_results"][0]["evidentiary_status"] == status
        pending_attempt, = experience.show_run(state, run["run_id"])["attempts"]
        assert pending_attempt["evidentiary_status"] == status
        run = engine.decide_run(state, run["run_id"], "approve", engine.DecisionOptions(
            expected_decision_id=run["pending_decision"]["decision_id"]))
    assert run["status"] == "completed", run.get("stop_reason")
    row, = run["acceptance_report"]["leaf_results"]
    live = agent_sources.record(state, "demo", row["agent_run_id"])
    assessment = evidence_report.provenance(live)
    assert assessment["evidentiary_status"] == status and evidence_report.provenance(row) == assessment
    assert all(private not in json.dumps(assessment) for private in (log.name, "other.py", "docs.invalid"))
    if case == "mixed":
        assert assessment["resolved_sources"] == [{"index": 0}]
        assert assessment["unresolved_sources"] == [{"index": 1, "reason": "identity_mismatch"}]
    if case == "ungranted":
        assert not assessment["resolved_sources"]
    if case == "ambiguous":
        assert assessment["resolved_sources"] == [{"index": 1}]
        assert assessment["unresolved_sources"] == [{"index": 0, "reason": "ambiguous"}]
    commit_files(repo, "Move HEAD", {"model.py": "a = 3\n"})
    trace.unlink()
    log.unlink()
    cold = State(state.root, read_only=True)
    inspected = run_inspection.inspect_run(cold, "demo", row["agent_run_id"])
    assert inspected["result"]["document"] == reply
    assert inspected["result"]["report_html"].startswith("<!doctype html>")
    assert inspected["result"]["report_html"] == evidence_report.validate_evidence_report_document(reply)["html"]
    receipt = _agent_receipts.verify_agent_leaf(cold, run, run["leaves"][0]).receipt
    replay = engine.inspect_run(cold, run["run_id"])
    for record in (inspected["result"], inspected["run"], receipt, *replay["acceptance_report"]["leaf_results"]):
        assert evidence_report.provenance(record) == assessment
    projected, = observer_input.read_incident_projection(cold, run["run_id"])["attempts"]
    assert evidence_report.provenance(projected) == assessment
    if case in ("valid", "mixed"):
        show = ["--home", str(state.root), "exp", "show", run["run_id"]]
        for selection in ([], ["--leaf", row["node"], "--attempt", row["agent_run_id"], "--round", "1"]):
            assert cli.main([*show, *selection, "--json"]) == 0
            output = capsys.readouterr().out
            attempt, = json.loads(output)["attempts"]
            assert attempt["verified"] and evidence_report.provenance(attempt) == assessment
            assert attempt["mcp_coverage"]["available"]
            assert log.name not in output and "operator supplement" not in output
        assert cli.main(show) == 0
        human = capsys.readouterr().out
        summary, = yaml.safe_load(human)["attempts"]
        assert summary["evidentiary_status"] == status
        assert summary["mcp_coverage"] == attempt["mcp_coverage"]
        for key in ("resolved_sources", "unresolved_sources"):
            assert summary[key] == len(assessment[key])
        assert log.name not in human and "operator supplement" not in human
    if case == "valid":
        exported = handoff.export_execution_handoff(state, run["run_id"], kind="development-work")
        verified = handoff.inspect_handoff(cold, run["run_id"], exported["handoff_id"])
        assert verified["execution_authorized"] is False
        assert evidence_report.provenance(verified["leaf_receipts"][0]) == assessment
        scope = state.root / "runs" / f"{row['agent_run_id']}.scope.json"
        scope.write_bytes(b"{}")
        assert not run_inspection.inspect_run(cold, "demo", row["agent_run_id"])["result"]["available"]
        with pytest.raises(ValueError):
            engine.inspect_run(cold, run["run_id"])
    if case == "mixed":
        false = {**live, "evidentiary_status": "verified_refs", "unresolved_sources": []}
        monkeypatch.setattr(agent_sources, "record", lambda *_: deepcopy(false))
        rebuilt = run_inspection.inspect_run(cold, "demo", row["agent_run_id"])
        assert evidence_report.provenance(rebuilt["run"]) == assessment
        mutate_run(state, run["run_id"], lambda doc: doc["acceptance_report"]["leaf_results"][0].update(
            evidentiary_status="verified_refs"))
        with pytest.raises(ValueError):
            engine.inspect_run(cold, run["run_id"])
    if case in ("valid", "mixed"):
        damaged = experience.show_run(cold, run["run_id"])
        assert damaged["completeness"] == "incomplete"
        assert all(not item.keys() & set(evidence_report.PROVENANCE_FIELDS) for item in damaged["attempts"])


@pytest.mark.usefixtures("supported_headless_preflight")
def test_human_show_summarizes_report_sources_before_bounding_attempts(tmp_path, monkeypatch, capsys):
    state, _ = make_project(tmp_path)
    sources = [_citation("ungranted")] * 2000
    reply = {"summary": "Report", **report_document(sources=sources)}

    def command(self, request):
        # Feed the fixture over stdin so a large result does not exceed the OS argument limit.
        argv, _ = workspace_reply(request, {}, prelude="import sys; sys.argv[5] = sys.stdin.read(); ")
        return argv, json.dumps(reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    config = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Report", "mode": "text-only", "auto_accept": True}
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "completed", run.get("stop_reason")
    assert cli.main(["--home", str(state.root), "exp", "show", run["run_id"]]) == 0
    attempt, = yaml.safe_load(capsys.readouterr().out)["attempts"]
    assert attempt["verified"] and attempt["evidentiary_status"] == "unverified"
    assert attempt["unresolved_sources"] == len(sources) and not attempt["resolved_sources"]


@pytest.mark.usefixtures("supported_headless_preflight")
@pytest.mark.parametrize("native", [True, False])
def test_report_distinguishes_excerpt_from_whole_file_and_declared_aliases(tmp_path, monkeypatch, native):
    repo = tmp_path / "subject"
    contents = "unseen\nvisible\n"
    oid = init_git_repo(repo, {"code.txt": contents, "notes": "note"})
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    log = tmp_path / "proof"
    log.write_bytes(b"supplement")
    excerpt = f"{oid}:code.txt#L2-L2"
    refs = [_citation(excerpt, sha256_bytes(b"visible")), _citation("notes", sha256_bytes(b"note")),
            _citation("proof", sha256_bytes(log.read_bytes())), _citation(excerpt, sha256_bytes(contents.encode())),
            _citation("fake"), _citation(f"{oid}:code.txt"), _citation("task", sha256_bytes(b"Read notes")),
            _citation("goal", sha256_bytes(b"Report"))]
    reply = {"summary": "Results", **report_document(sources=refs)}

    def command(self, request):
        assert sha256_bytes(b"visible") in request.prompt and sha256_bytes(contents.encode()) in request.prompt
        return workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    inputs = {"task_text": "Read notes", "extra": {"report_sources": [{"aliases": ["fake"], "sha256": "a" * 64}]},
              "context_files": ["notes"], "source_excerpts": [{"path": "code.txt", "start_line": 2, "end_line": 2}]}
    config = {"project": "demo", "workflow": "evidence-report", "goal": "Report", "auto_accept": True,
              "inputs": inputs, "mode": "text-only"}
    options = engine.StartOptions(evidence_files=(log,), leaf_runner=None if native else lambda _: {"status": "succeeded", "result": reply})
    run = engine.start_run(state, raw_config=config, options=options)
    assert run["status"] == "completed", run.get("stop_reason")
    live, = run["acceptance_report"]["leaf_results"]
    cold, = engine.inspect_run(State(state.root, read_only=True), run["run_id"])["acceptance_report"]["leaf_results"]
    assert evidence_report.provenance(live) == evidence_report.provenance(cold)
    assert cold["evidentiary_status"] == "unverified"
    assert [item["index"] for item in cold["resolved_sources"]] == [0, 1, 2, 6, 7]
    assert [item["index"] for item in cold["unresolved_sources"]] == [3, 4, 5]
    mutate_run(state, run["run_id"], lambda doc: doc["initial_context"]["source_excerpts"][0].update(text=contents))
    with pytest.raises(ValueError):
        engine.inspect_run(state, run["run_id"])


def test_invalid_html_fragment_reason_triggers_evidence_report_retry():
    leaf = {"path": "root/author", "readonly_safe": True, "permissions": {"read": [], "write": [], "shell": False, "network": []},
            "outputs": ["response"], "response_contract": evidence_report.EVIDENCE_REPORT_CONTRACT}
    with pytest.raises(evidence_report.InvalidEvidenceReportError) as caught:
        evidence_report.validate_evidence_report_document({"artifacts": {"response": json.dumps({
            "markdown": "ok", "html": None, "sources": [], "limitations": [],
        })}})
    failure = {"failure_kind": evidence_report.INVALID_EVIDENCE_REPORT, "failure_diagnostic": caught.value.diagnostic()}
    assert caught.value.reason == "expected_fragment_or_empty_string"
    assert _agent_receipts.retryable_response({}, leaf, failure) is True


def test_reconcile_report_flags_phantom_citations_and_downgrades_status():
    frozen = {"run/log": "a" * 64, "run/trace": "b" * 64}
    s1 = {"id": "S1", "reference": "run/log", "identity": "a" * 64, "coverage": "step time"}
    s2 = {"id": "S2", "reference": "run/trace", "identity": "b" * 64, "coverage": "padding"}
    doc = report_document(
        markdown="Step time dropped to 142.5 ms [S1] and parity held [S9] (see also [S1, S12]).",
        sources=[s1, s2],
    )
    assessed = evidence_report.assess_report_sources(doc, frozen_sources=frozen)
    assert assessed["resolved_sources"] == [s1, s2]
    assert assessed["unresolved_sources"] == []
    assert assessed["phantom_citations"] == ["S9", "S12"]
    assert assessed["uncited_sources"] == ["S2"]
    assert assessed["evidentiary_status"] == "unverified"

    redacted = evidence_report.assess_report_sources(doc, frozen_sources=frozen, redact=True)
    assert redacted["phantom_citations"] == ["phantom#1", "phantom#2"]
    assert redacted["uncited_sources"] == [{"index": 1}]
    assert redacted["evidentiary_status"] == "unverified"


def test_reconcile_report_redacts_private_phantom_ids_and_catches_inline_colon_citations():
    frozen = {"run/log": "a" * 64}
    s1 = {"id": "InternalProject1", "reference": "run/log", "identity": "a" * 64, "coverage": "metrics"}
    doc = report_document(
        markdown=(
            "Compare [InternalProject2]: latency improved over [InternalProject1].\n\n"
            "[InternalProject3]: https://example.invalid/ref-def-ignored\n"
        ),
        sources=[s1],
    )
    unredacted = evidence_report.assess_report_sources(doc, frozen_sources=frozen)
    assert unredacted["phantom_citations"] == ["InternalProject2"]
    assert unredacted["uncited_sources"] == []
    assert unredacted["evidentiary_status"] == "unverified"

    redacted = evidence_report.assess_report_sources(doc, frozen_sources=frozen, redact=True)
    assert redacted["phantom_citations"] == ["phantom#1"]
    assert "InternalProject2" not in json.dumps(redacted)
    assert redacted["evidentiary_status"] == "unverified"


def test_reconcile_report_handles_sentence_periods_and_scientific_notation():
    frozen = {"run/log": "a" * 64}
    s1 = {"id": "S1", "reference": "run/log", "identity": "a" * 64, "coverage": "timings"}
    clean_doc = report_document(
        markdown="Latency was 12.5. Total tokens processed reached 1,000,000 and drift was 1.5e-3 [S1].",
        sources=[s1],
        kpis=[
            {"label": "Tokens", "value": "1e6"},
            {"label": "Drift", "value": "0.0015"},
        ],
        charts=[
            {
                "kind": "bar",
                "title": "Latency",
                "unit": "ms",
                "items": [{"label": "Steady", "value": 12.5}],
            },
        ],
    )
    clean = evidence_report.assess_report_sources(clean_doc, frozen_sources=frozen)
    assert clean["evidentiary_status"] == "verified_refs"
    assert clean["unreconciled_visual_values"] == []

    mismatch_doc = report_document(
        markdown="Only 1 sample ran under version 3.11.2 [S1].",
        sources=[s1],
        kpis=[{"label": "Tokens", "value": "1e6"}],
    )
    mismatch = evidence_report.assess_report_sources(mismatch_doc, frozen_sources=frozen)
    assert mismatch["unreconciled_visual_values"] == [{"field": "kpis[0].value", "value": "1e6"}]


def test_reconcile_report_ignores_code_blocks_markdown_links_and_non_citation_brackets():
    frozen = {"run/log": "a" * 64}
    s1 = {"id": "S1", "reference": "run/log", "identity": "a" * 64, "coverage": "metrics"}
    markdown = (
        "# Metrics\n\n"
        "- [x] Verified step time `120 ms` and throughput 48,200 tok/s [S1].\n"
        "- Ignored link [S9](https://example.invalid/doc), image ![S8](chart.png), "
        "inline code `table[S7]`, and status [TBD].\n\n"
        "```python\n"
        "val = rows[S6]\n"
        "```\n\n"
        "[S5]: https://example.invalid/ref\n"
    )
    doc = report_document(
        markdown=markdown,
        sources=[s1],
        kpis=[
            {"label": "Step Time", "value": "120.0 ms"},
            {"label": "Throughput", "value": "48200 tok/s"},
            {"label": "Gate", "value": "PASS"},
        ],
        charts=[
            {
                "kind": "comparison",
                "title": "Latency",
                "unit": "ms",
                "items": [{"label": "Candidate", "value": 120.0, "secondary_value": 48200}],
            },
        ],
    )
    assessed = evidence_report.assess_report_sources(doc, frozen_sources=frozen)
    assert assessed["evidentiary_status"] == "verified_refs"
    assert assessed["phantom_citations"] == []
    assert assessed["uncited_sources"] == []
    assert assessed["unreconciled_visual_values"] == []


def test_reconcile_report_surfaces_uncited_sources_and_unreconciled_kpi_chart_values():
    frozen = {"run/log": "a" * 64, "run/extra": "b" * 64}
    s1 = {"id": "S1", "reference": "run/log", "identity": "a" * 64, "coverage": "primary"}
    s2 = {"id": "S2", "reference": "run/extra", "identity": "b" * 64, "coverage": "unused"}
    doc = report_document(
        markdown="Baseline step time was 188.3 ms; candidate reached 142.5 ms [S1].",
        sources=[s1, s2],
        kpis=[
            {"label": "Candidate", "value": "142.50 ms"},
            {"label": "Hallucinated KPI", "value": "99.9 ms"},
        ],
        charts=[
            {
                "kind": "comparison",
                "title": "Matched Comparison",
                "unit": "ms",
                "items": [{"label": "Step", "value": 188.3, "secondary_value": 130.0}],
            },
        ],
    )
    assessed = evidence_report.assess_report_sources(doc, frozen_sources=frozen)
    # Uncited sources and visual mismatches are advisory telemetry (status stays verified_refs when refs & cites are valid).
    assert assessed["evidentiary_status"] == "verified_refs"
    assert assessed["phantom_citations"] == []
    assert assessed["uncited_sources"] == ["S2"]
    assert assessed["unreconciled_visual_values"] == [
        {"field": "kpis[1].value", "value": "99.9 ms"},
        {"field": "charts[0].items[0].secondary_value", "value": 130.0},
    ]

    redacted = evidence_report.assess_report_sources(doc, frozen_sources=frozen, redact=True)
    assert redacted["uncited_sources"] == [{"index": 1}]
    assert redacted["unreconciled_visual_values"] == [
        {"field": "kpis[1].value"},
        {"field": "charts[0].items[0].secondary_value"},
    ]
