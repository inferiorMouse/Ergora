"""Engineering review selection, frozen evidence, early exit and verified cross-run reuse."""

import hashlib
import json
import shlex
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from fixtures import workflow_support
from fixtures.autopilot_support import (
    REVIEW_CONFIG,
    document,
    mutate_run,
    native_development_config,
    replace_document,
    replace_events,
    workspace_reply,
)
from fixtures.review_support import install_review_fork, make_packet_source, packet_commit, packet_git

from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.codex import CodexBackend
from ergora.autopilot import handoff
from ergora.autopilot.attempts import _agent_receipts, _completion, _receipts
from ergora.autopilot.coordination import _scheduler, engine, observer_input
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import profiles
from ergora.autopilot.settlement import _acceptance
from ergora.autopilot.state import _events, _rounds, _store
from ergora.configuration import projects
from ergora.definitions import agents, skills, workflows
from ergora.improvement import lessons
from ergora.interfaces import cli
from ergora.interfaces.terminal import autopilot_cli
from ergora.interfaces.tui import _tui_progress
from ergora.interfaces.tui._tui_progress import TUI_ADMISSION_LIMITS, snapshot_from_projection
from ergora.review import findings, ledger, packets, preflight, tiering
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State


def _packet(count, paths):
    return {"changes": [{"path": path, "after": None} for path in paths],
            "source": {"diff": "--- a/p\n+++ b/p\n@@ -1 +1 @@\n-old\n" + "+new\n" * (count - 1)}}


@pytest.mark.parametrize(("count", "paths", "workflow"), [
    (399, ["src/a/x.py"] + [f"tests/t{i}.py" for i in range(5)], tiering.COMPACT_WORKFLOW_ID),
    (400, ["x.py"], tiering.FULL_WORKFLOW_ID),
    (500, ["x.py"], tiering.FULL_WORKFLOW_ID),
    (501, ["x.py"], tiering.FULL_WORKFLOW_ID),
    (3, ["src/auth.py"], tiering.FULL_WORKFLOW_ID),
    (3, ["a/main.py", "b/lib.py"], tiering.FULL_WORKFLOW_ID),
    (3, [f"a/t{i}.py" for i in range(7)], tiering.FULL_WORKFLOW_ID),
    (3, [f"a/t{i}.py" for i in range(12)], tiering.FULL_WORKFLOW_ID),
    (3, ["b/x.py"] + [f"a/t{i}.py" for i in range(11)], tiering.FULL_WORKFLOW_ID),
])
def test_packet_thresholds_and_explanations(count, paths, workflow):
    packet = _packet(count, paths)
    plan, diagnostics = tiering.select_review_plan(packet)
    assert plan["workflow_id"] == workflow
    assert diagnostics[0]["code"] == "review_tier_selected"
    assert diagnostics[1]["code"] == "review_triage_skipped" and not plan["triage"]
    assert "large untested drafts" in diagnostics[1]["reason"] and "--triage-prepass on" in diagnostics[1]["reason"]
    assert all(row["reason"] and row["override_hint"].startswith("--") and "Override with --" in row["message"] for row in diagnostics[:2])
    assert any(d["code"] == "security_review_recommended" for d in diagnostics) == ("src/auth.py" in paths)


@pytest.mark.parametrize(("files", "lines", "subsystems", "warn"), [
    (29, 1499, 3, False), (30, 100, 1, True), (3, 1500, 3, True), (3, 1500, 2, False),
])
def test_large_scope_advises_without_overriding_tier_or_triage(files, lines, subsystems, warn):
    packet = _packet(lines, [f"src/module{i % subsystems}/lib{i}.py" for i in range(files)])
    for options, expected in [
        ({}, tiering.FULL_WORKFLOW_ID),
        ({"review_tier": "small"}, tiering.COMPACT_WORKFLOW_ID),
        ({"triage_prepass": "on"}, tiering.TRIAGED_WORKFLOW_ID),
    ]:
        plan, diagnostics = tiering.select_review_plan(packet, **options)
        assert plan["workflow_id"] == expected
        notices = [row for row in diagnostics if row["code"] == "review_large_multimodule_scope"]
        assert len(notices) == int(warn)
        for notice in notices:
            assert notice["severity"] == "info"
            assert (notice["changed_files"], notice["changed_lines"], notice["production_subsystems"]) == (files, lines, subsystems)
            assert "module or file cluster" in notice["message"] and tiering.SLICE_HINT in notice["message"]
            if plan["tier"] == "small":
                assert all(term in notice["message"] for term in ("--review-tier full", "--review-tier small", "dilute coverage"))
            else:
                assert "--review-tier full" not in notice["message"]
                assert "--review-tier small" not in notice["message"]


@pytest.mark.parametrize(("prior_count", "removed", "expected"), [
    (4, 2, True),
    (5, 3, True),
    (3, 3, False),
    (5, 2, False),
])
def test_scope_retraction_only_advises_on_large_followups(prior_count, removed, expected):
    paths = [f"src/file{i}.py" for i in range(prior_count)]
    packet = _packet(5, [*paths[removed:], "src/new.py"])
    prior = {"changes": dict.fromkeys(paths)}
    plan, diagnostics = tiering.select_review_plan(packet, prior_rounds=[prior])
    assert plan == {"tier": "full", "triage": False, "workflow_id": tiering.FULL_WORKFLOW_ID}
    notices = [row for row in diagnostics if row["code"] == "review_prior_scope_retracted"]
    if expected:
        notice, = notices
        assert notice["severity"] == "info"
        assert (notice["retracted_files"], notice["prior_files"]) == (removed, prior_count)
        assert "You can omit --prior-review" in notice["message"] and "Override with" not in notice["message"]
    else:
        assert not notices


def test_scope_and_explicit_policy():
    packet = _packet(5, ["a.py", "src/pkg/lib/main.py", "src/pkg/auth.py", "tests/test_app.py", "docs/review.md"])
    assert tiering.analyze_packet_scope(packet) == {
        "added_lines": 4, "removed_lines": 1, "changed_lines": 5, "changed_files": 5,
        "prod_files": 3, "test_files": 1, "doc_files": 1, "config_files": 0, "prod_subsystems": ["<root>", "src/pkg"],
        "security_hits": [{"path": "src/pkg/auth.py", "reasons": ["authorization"]}],
    }
    assert tiering.select_review_plan(None)[0]["workflow_id"] == tiering.FULL_WORKFLOW_ID
    for tier, leaf in [("small", "correctness-and-tests"), ("full", "correctness")]:
        plan, diagnostics = tiering.select_review_plan(packet, review_tier=tier)
        assert plan["tier"] == tier
        hint, = [d for d in diagnostics if d["code"] == "security_review_recommended"]
        assert hint["severity"] == "info" and f"--leaf-skill root/{leaf}=ergora-security-review" in hint["message"]
    previous = [{"specialist_routing": True, "reviews": [{"reviewer_instance": path} for path in tiering.COMPACT_LEAVES]}]
    assert tiering.select_review_plan(packet, prior_rounds=previous)[0]["tier"] == "small"
    with pytest.raises(ValueError, match="requires --review-tier full"):
        tiering.select_review_plan(packet, review_tier="small", triage_prepass="on")
    for option in ("review_tier", "triage_prepass", "re_review_mode"):
        with pytest.raises(ValueError, match=option):
            profiles.normalize_config({**REVIEW_CONFIG, "routing": {option: "unexpected"}})


def _finding(axis):
    return {"axis": axis, "severity": "P1", "file": "src/train.py", "line": 1, "trigger": "Empty batch",
            "summary": "Missing size check", "fix": "Check length"}


@pytest.mark.parametrize(("leaf", "axes"), [
    ("structure-and-quality", ["architecture", "code-quality"]),
    ("correctness-and-tests", ["correctness", "test-quality"]),
    ("triage", ["architecture", "code-quality", "correctness", "test-quality"]),
])
def test_paired_review_keeps_the_canonical_axis(leaf, axes):
    document = {"findings": [_finding(axis) for axis in axes], "evidence": [], "limitations": []}
    variant = tiering.TRIAGED_WORKFLOW_ID if leaf == "triage" else tiering.COMPACT_WORKFLOW_ID
    run = {"workflow": {"id": variant, "preset": "engineering-review", "response_contract": "engineering-review-v1"},
           "leaves": [{"path": f"root/{leaf}", "role": "reviewer", "response_contract": "engineering-review-v1"}]}
    rows, gap = findings.interpret_leaf(run, f"root/{leaf}", json.dumps(document), "request-changes")
    assert not gap and rows == document["findings"]
    for invalid in (leaf, "unrelated"):
        document["findings"] = [_finding(invalid)]
        assert findings.interpret_leaf(run, f"root/{leaf}", json.dumps(document), "request-changes")[1]


@pytest.fixture
def invocations():
    return []


@pytest.fixture
def review(tmp_path, monkeypatch, invocations):
    """Use real Git packets and receipt replay, replacing only provider commands."""
    if sys.platform != "linux":
        pytest.skip("Native reviewer command fixtures require Linux")
    repo, _, options = make_packet_source(tmp_path)
    state = State(tmp_path / "home")
    projects.create(state, REVIEW_CONFIG["project"], repo)
    calls = {}
    responses = {}

    def result(request):
        path = request.prompt.split("Target Leaf: ", 1)[1].split()[0]
        invocations.append(path)
        calls[path] = request.prompt
        rows = responses.get((path, "attempt", invocations.count(path)), responses.get(path, []))
        if request.role != "reviewer":
            return {"summary": "Checked", "artifacts": {"response": rows or "Workspace ready"}}
        if "(round 2/" in request.prompt:
            rows = responses.get((path, 2), rows)
        if isinstance(rows, str) and "review_contract_gap" not in request.prompt:
            return {"decision": "approve", "summary": "Checked", "artifacts": {"response": rows}}
        if isinstance(rows, str):
            rows = responses.get((path, "retry", invocations.count(path)), [])
        data = {"findings": rows, "evidence": responses.get((path, "evidence"), ["src/train.py:1"]), "limitations": []}
        if '"re_review":' in request.prompt:
            brief, _ = json.JSONDecoder().raw_decode(request.prompt.split('"re_review":', 1)[1].lstrip())
            data["dispositions"] = [{"finding_id": fid, "state": "verified", "evidence_refs": ["src/train.py:1"]}
                                    for fid in brief["required_dispositions"]]
        return {"decision": "request-changes" if any(r["severity"] != "P2" for r in rows or []) else "approve", "summary": "Checked",
                "artifacts": {"response": json.dumps(data) if rows is not None else "malformed"}}

    def codex(self, request):
        script = """import pathlib, sys
sys.stdin.read()
pathlib.Path(sys.argv[1]).write_text(sys.argv[2])
print('{"type":"turn.completed"}')
"""
        return [sys.executable, "-c", script, str(request.protocol / "result.json"), json.dumps(result(request))], request.prompt

    monkeypatch.setattr(CodexBackend, "command", codex)
    monkeypatch.setattr(AntigravityBackend, "command", lambda self, request: workspace_reply(request, result(request), repo_path="caller.py"))

    def start(prior=None, *, edit=None, evidence=None, contexts=None, check=None, replies=None,
              config=REVIEW_CONFIG, with_packet=True, **overrides):
        calls.clear()
        responses.clear()
        responses.update(replies or {})
        if edit:
            path = repo / edit
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# revision {options['head']}\n")
            packet_git(repo, "add", ".")
            options["head"] = packet_commit(repo, "Remediate candidate")
        packet = tmp_path / str(options["head"])
        if evidence is not None:
            options["evidence"][0].write_text(evidence)
            packet = tmp_path / f"evidence-{canonical_sha256(evidence)}"
        if contexts is not None:
            options["context_paths"] = contexts
        if with_packet and not packet.exists():
            packets.prepare(repo, destination=packet, **options)
        if check is not None:
            report = tmp_path / "check.json"
            report.write_text(json.dumps({"check_id": "distributed", "status": check}))
            bundle = tmp_path / f"{packet.name}-preflight.json"
            preflight.import_preflight(packet, bundle, sarif=[], checks=[report])
            overrides["preflight"] = bundle
        opts = engine.StartOptions(review_packet=packet if with_packet else None, prior_review=prior, **overrides)
        return engine.start_run(state, raw_config={**config, "mode": "text-only"}, options=opts)

    return state, start, calls


def _codes(run):
    return {item["code"] for item in run["admission"]["diagnostics"]}


def test_compact_review_and_packet_prefix(review, monkeypatch):
    state, start, calls = review
    advice = "Codex only — inspect training masks."
    bundle = {"text": advice, "handles": [{"backend": "codex", "text_span": [0, len(advice.encode())]}]}
    monkeypatch.setattr(lessons, "recall_lessons", lambda *args, **kwargs: bundle)
    first = start()
    assert first["status"] == "completed", first.get("stop_reason")
    assert set(calls) == tiering.COMPACT_LEAVES and first["admission"]["effective_max_concurrency"] == 2
    second = start(first["run_id"], edit="tests/test_app.py", re_review_mode="full")
    assert second["status"] == "completed" and set(calls) == tiering.COMPACT_LEAVES
    assert "review_targeted_full" in _codes(second)

    def routes(run):
        return {row["node"]: (row["effective_backend"], row["effective_model"])
                for row in run["acceptance_report"]["review_provenance"]}

    gemini, codex = ("antigravity-cli", "gemini-4-neon-xhigh"), ("codex", "gpt-6.3-astra")
    assert routes(first) == {"root/structure-and-quality": gemini, "root/correctness-and-tests": codex}
    assert routes(second) == {"root/structure-and-quality": codex, "root/correctness-and-tests": gemini}
    prompts = {path: text.encode("utf-8") for path, text in calls.items()}
    end = b"End Operator Evidence"
    shared = [prompt[:prompt.rindex(end) + len(end)] for prompt in prompts.values()]
    assert shared[0] == shared[1]
    assert b"- diff_scope: +" in shared[0] and b"diff --git" in shared[0] and b'"re_review"' not in shared[0]
    assert all(b'"re_review"' in prompt for prompt in prompts.values())
    assert all(advice.encode() not in prompt for prompt in prompts.values())
    assert len(engine.verified_review_history(state, second)[0]) == 2


@pytest.mark.parametrize(("edit", "overrides"), [
    ("tests/pyproject.toml", {}), ("tests/test_fix.py", {"review_tier": "full"}),
])
def test_compact_blockers_transfer_to_full_specialists(review, edit, overrides):
    state, start, calls = review
    first = start(replies={
        "root/structure-and-quality": [_finding("architecture"), _finding("code-quality")],
        "root/correctness-and-tests": [_finding("correctness"), _finding("test-quality")],
    })
    assert first["status"] == "awaiting_acceptance" and set(calls) == tiering.COMPACT_LEAVES
    original, _ = engine.verified_review_history(state, first)
    by_axis = {row["axis"]: row for review in original[0]["reviews"] for row in review["findings"]}
    rendered = autopilot_cli.format_run_human(first, state=state)
    for axis, row in by_axis.items():
        assert f"({row['reviewer_instance']} [{axis}] | {row['run_id']}) finding_id={row['finding_id']}" in rendered
    second = start(first["run_id"], edit=edit, **overrides)
    assert second["status"] == "completed" and set(calls) == tiering.FULL_LEAVES
    rounds, _ = engine.verified_review_history(state, second)
    assert rounds[:-1] == original and not ledger.blocker_owners(rounds)
    rendered = autopilot_cli.format_run_human(second, state=state)
    for specialist in rounds[-1]["reviews"]:
        path = specialist["reviewer_instance"]
        row = by_axis[path.removeprefix("root/")]
        brief, _ = json.JSONDecoder().raw_decode(calls[path].split('"re_review":', 1)[1].lstrip())
        assert brief["required_dispositions"] == [row["finding_id"]]
        assert brief["prior_findings"][0]["reviewer_instance"] == row["reviewer_instance"]
        line, = [line for line in rendered.splitlines() if f"finding_id={row['finding_id']} verified" in line]
        assert f"({path} | {specialist['run_id']})" in line
        assert f"({row['reviewer_instance']} [{row['axis']}] | {row['run_id']})" in line
        disposition, = specialist["dispositions"]
        assert (disposition["finding_id"], disposition["state"]) == (row["finding_id"], "verified")


def test_running_followup_checks_each_completed_reviewers_dispositions(review):
    state, start, _ = review
    objections = {path: [_finding(path.removeprefix("root/"))] for path in tiering.FULL_LEAVES}
    first = start(review_tier="full", replies=objections)
    snapshots = []

    def capture(event):
        if event["event"] == "leaf_completed":
            snapshots.append(engine.inspect_run(state, event["run_id"]))

    done = start(first["run_id"], edit="src/train.py", on_event=capture)
    assert done["status"] == "completed" and len(snapshots) == 4
    running = snapshots[2]
    nodes = running["node_states"]
    finished = [path for path, node in nodes.items() if node["status"] == "completed"]
    assert running["status"] == "running" and len(finished) == 3
    assert sum(node["status"] == "dispatched" for node in nodes.values()) == 1
    assert "Warning:" not in autopilot_cli.format_run_human(running, state=state)

    missing = json.dumps({"findings": [], "evidence": [], "limitations": []})
    for snapshot in snapshots[2:]:
        snapshot["node_states"][finished[0]]["response_excerpt"] = missing
        rendered = autopilot_cli.format_run_human(snapshot, state=state)
        assert rendered.count("followup_violation") == 1
        assert f"review response contract violation from {finished[0]}" in rendered
    assert "Warning:" not in autopilot_cli.format_run_human(done, state=state)


def test_triage_stops_then_graduates_to_every_responsible_owner(review):
    state, start, calls = review
    rows = [_finding(axis) for axis in ("architecture", "correctness", "code-quality", "test-quality")]
    first = start(review_tier="full", triage_prepass="on", replies={"root/triage": rows})
    assert first["status"] == "awaiting_acceptance", first["stop_reason"]
    assert first["stop_reason"] == "triage_short_circuited" and list(calls) == ["root/triage"]
    report = first["acceptance_report"]
    assert report["triage_short_circuited"] and set(report["skipped_by_triage"]) == tiering.FULL_LEAVES
    assert not report["all_reviews_approved"] and "review_triage_short_circuited" in _codes(first)
    rendered = autopilot_cli.format_run_human(first, state=state)
    assert "Skipped by triage" in rendered and tiering.TRIAGED_WORKFLOW_ID in rendered
    rounds, _ = engine.verified_review_history(state, first)
    original = rounds[0]["reviews"][0]
    assert original["effort"] == "xhigh" and len(original["findings"]) == 4
    for row in original["findings"]:
        assert f"(root/triage [{row['axis']}] | {row['run_id']}) finding_id={row['finding_id']}" in rendered
    for key, value in [("skipped_by_triage", []), ("triage_short_circuited", False)]:
        forged = deepcopy(first)
        forged["acceptance_report"][key] = value
        with pytest.raises(ValueError, match="triage exclusions"):
            engine.verified_review_history(state, forged)
    forged = deepcopy(first)
    forged["acceptance_report"]["leaf_results"][0]["verdict"] = "approve"
    with pytest.raises(ValueError, match="receipt differs"):
        engine.verified_review_history(state, forged)
    second = start(first["run_id"], edit="tests/test_fix.py")
    assert second["status"] == "completed", second["stop_reason"]
    assert set(calls) == tiering.FULL_LEAVES and "review_targeted_full" in _codes(second)
    for row in original["findings"]:
        brief, _ = json.JSONDecoder().raw_decode(calls["root/" + row["axis"]].split('"re_review":', 1)[1].lstrip())
        assert brief["required_dispositions"] == [row["finding_id"]]
        assert brief["original_evidence"][row["run_id"]] == ["src/train.py:1"]
    assert set(second["acceptance_report"]["review_ledger"]["states"].values()) == {"verified"}
    assert engine.verified_review_history(state, second)[0][0] == rounds[0]


@pytest.mark.parametrize(("path", "line", "evidence"), [
    ("absent.py", 1, ["runtime trace"]), ("src/train.py", 2, ["runtime trace"]),
    ("src/train.py", 0, ["trace"]), ("src/train.py", 1, []), ("src/train.py", 1, [" ", "\n"]),
])
def test_ungrounded_triage_retains_dissent_and_dispatches_specialists(review, path, line, evidence):
    state, start, calls = review
    objection = {**_finding("correctness"), "file": path, "line": line}
    hint = {**_finding("architecture"), "severity": "P2"}
    triage = tiering.TRIAGE_LEAF
    run = start(review_tier="full", triage_prepass="on", replies={triage: [objection, hint], (triage, "evidence"): evidence})
    assert run["status"] == "awaiting_acceptance" and set(calls) == tiering.FULL_LEAVES | {triage}
    assert "review_triage_ungrounded" in _codes(run)
    assert "decision_card" not in run["pending_decision"] and "continue_specialists" not in run["pending_decision"]["options"]
    assert not _rounds.has_triage_exclusion(run["acceptance_report"])
    history, _ = engine.verified_review_history(State(state.root), run)
    original, *peers = history[0]["reviews"]
    assert original["verdict"] == "request-changes" and original["evidence"] == evidence
    assert original["findings"][0].items() >= objection.items()
    assert len(peers) == 4 and ledger.blocker_owners(history) == {triage}


def test_triage_can_cite_a_frozen_repo_line_outside_the_packet(review, source_task_mcp, tmp_path):
    pytest.importorskip("mcp")
    state, start, calls = review
    triage = tiering.TRIAGE_LEAF
    config = {**REVIEW_CONFIG, "inputs": {"repo_view": {"commit": "packet-head", "paths": ["caller.py"]}}}
    row = {**_finding("correctness"), "file": "caller.py"}
    run = start(config=config, mode="task-mcp", contexts=[], review_tier="full", triage_prepass="on",
                replies={triage: [row], (triage, "evidence"): ["caller.py:1"]})
    assert run["status"] == "awaiting_acceptance" and list(calls) == [triage], run.get("stop_reason")
    assert run["pending_decision"]["decision_card"]["kind"] == "triage_short_circuit"
    (tmp_path / "source/caller.py").unlink()
    assert engine.verified_review_history(State(state.root), run)[0]


def test_triage_grounding_wraps_damaged_packet_inventory(review):
    state, start, _ = review
    triage = tiering.TRIAGE_LEAF
    run = start(review_tier="full", triage_prepass="on", replies={triage: [_finding("correctness")]})
    leaf = next(item for item in run["leaves"] if item["path"] == triage)
    inventory = _store.run_dir(state, run["run_id"]) / "artifacts/packet/inventory.json"
    inventory.unlink()
    for error in (FileNotFoundError, ValueError):
        if error is ValueError:
            inventory.write_text("{}")
        with pytest.raises(_agent_receipts.ReceiptVerificationError, match=triage) as exc:
            _agent_receipts.verify_agent_leaf(state, run, leaf)
        assert isinstance(exc.value.__cause__, error)


@pytest.mark.parametrize("gap", [True, False])
def test_triage_contract_gap_blocks_and_clean_pass_dispatches(review, gap):
    state, start, calls = review
    run = start(review_tier="full", triage_prepass="on", replies={"root/triage": None if gap else []})
    if gap:
        assert run["status"] == "awaiting_acceptance" and list(calls) == ["root/triage"]
        assert run["acceptance_report"]["review_verdicts"][0]["review_contract_gap"]
        assert "approve" not in run["pending_decision"]["options"]
        incident = observer_input.read_incident_projection(state, run["run_id"])
        assert incident["completeness"] == "incomplete" and incident["dispatched_leaves"] == ["root/triage"]
        with pytest.raises(ValueError, match="complete original ledger"):
            engine.verified_review_history(state, run)
    else:
        assert run["status"] == "completed", run["stop_reason"]
        assert next(iter(calls)) == "root/triage" and set(calls) == tiering.FULL_LEAVES | {"root/triage"}
        assert run["admission"]["effective_max_concurrency"] == 4
        assert "review_triage_passed" in _codes(run)
        events = engine.read_run_events(state, run["run_id"])["events"]
        passed, = [e for e in events if e["event"] == "review_triage_passed"]
        assert "Proceeding to specialist review" in autopilot_cli.format_stream_event_line(passed)
        assert len(engine.verified_review_history(state, run)[0][0]["reviews"]) == 5


def test_production_sampling_skips_real_contract_gap_pause_and_rejects_tampering(review):
    from datetime import datetime, timedelta

    from ergora.operations import experience

    state, start, _calls = review
    gap_run = start(review_tier="full", triage_prepass="on", replies={"root/triage": None})
    clean_run = start(review_tier="full", triage_prepass="on", replies={"root/triage": []})
    assert gap_run["status"] == "awaiting_acceptance" and clean_run["status"] == "completed"
    # Real unmocked incident projection still marks contract-gap pause incomplete.
    gap_proj = observer_input.read_incident_projection(state, gap_run["run_id"], project=gap_run["project"])
    assert gap_proj["completeness"] == "incomplete"
    clean_proj = observer_input.read_incident_projection(state, clean_run["run_id"], project=clean_run["project"])
    triage_digest = clean_proj["agent_digests"]["root/triage"]
    with state.connect() as db:
        stamps = [r[0] for r in db.execute(
            "SELECT updated_at FROM autopilot_runs WHERE run_id IN (?,?)",
            (gap_run["run_id"], clean_run["run_id"]),
        ).fetchall()]
    earlier = (datetime.fromisoformat(min(stamps)) - timedelta(seconds=5)).isoformat()
    window_end = (datetime.fromisoformat(min(stamps)) - timedelta(seconds=1)).isoformat()
    with state.transaction() as db:
        db.execute("UPDATE autopilot_runs SET updated_at=? WHERE run_id IN (?,?)",
                   (earlier, gap_run["run_id"], clean_run["run_id"]))
    plan = {
        "subject_kind": "agent",
        "subject_digest": triage_digest,
        "leaf": "root/triage",
        "production": {
            "window": {"start": (datetime.fromisoformat(earlier) - timedelta(seconds=1)).isoformat(), "end": window_end},
            "sampling_policy": {"sample_size": 1},
            "seed": "contract-gap-seed",
        },
    }
    scheduled = experience.schedule_evaluation(state, project=clean_run["project"], plan=plan)
    assert scheduled["slot_ids"] == ["audit-" + clean_run["run_id"]]
    # Now tamper the contract-gap run's acceptance_report.manifest_digest in SQLite -> MUST fail closed!
    with state.transaction() as db:
        doc = json.loads(db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (gap_run["run_id"],)).fetchone()[0])
        orig_doc = json.dumps(doc)
        doc["acceptance_report"]["manifest_digest"] = "0" * 64
        db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (json.dumps(doc), gap_run["run_id"]))
    try:
        with pytest.raises(ValueError, match="verified original receipts"):
            experience.schedule_evaluation(state, project=clean_run["project"], plan=plan)
    finally:
        with state.transaction() as db:
            db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (orig_doc, gap_run["run_id"]))
    # Also tamper the contract-gap run's reopened triage receipt result.json on disk -> MUST fail closed!
    triage_aid = gap_run["node_states"]["root/triage"]["last_run_id"]
    result_file = state.root / "runs" / triage_aid / "result.json"
    saved = result_file.read_bytes()
    result_file.write_bytes(b"{}")
    try:
        with pytest.raises(ValueError, match="verified original receipts"):
            experience.schedule_evaluation(state, project=clean_run["project"], plan=plan)
    finally:
        result_file.write_bytes(saved)


@pytest.mark.parametrize(("tier", "edit", "active"), [
    ("full", "tests/test_new.py", {"root/test-quality"}),
    ("full", "docs/guide.md", {"root/architecture", "root/code-quality"}),
    ("small", "tests/test_new.py", {"root/correctness-and-tests"}),
    ("small", "docs/guide.md", {"root/structure-and-quality"}),
])
def test_followup_reuses_only_unaffected_approvals_and_rotates_active_axes(review, tier, edit, active):
    state, start, calls = review
    first = start(review_tier=tier)
    declared = set(calls)
    result = start(first["run_id"], edit=edit)
    assert result["status"] == "completed", result["stop_reason"]
    assert set(calls) == active == set(result["node_states"])
    assert {"review_targeted_axes_carried", "review_rotation_active"} <= _codes(result)
    assert {route["path"] for route in result["admission"]["routes"]} == active
    carry = result["admission"]["carried_review_axes"]
    assert set(carry) == declared - active
    rendered = autopilot_cli.format_run_human(result, state=state)
    assert all(row["carried_from_run_id"] in rendered for row in carry.values())
    assert "from round 1" in rendered
    report = result["acceptance_report"]
    assert report["all_reviews_approved"] and len(report["review_verdicts"]) == len(declared)
    assert engine.summarize_review_outcome(result)["required_approve"] == len(declared)
    assert {row["node"] for row in report["review_provenance"]} == active
    _, loaded = _store.load_run_state(state, result["run_id"])
    rounds, _ = engine.verified_review_history(state, loaded)
    assert {r["reviewer_instance"] for r in rounds[-1]["reviews"] if "carried_from_round" not in r} == active
    for row in rounds[-1]["reviews"]:
        path = row["reviewer_instance"]
        if path in active:
            assert row["provenance"]["rotation_achieved"]
        else:
            original = next(r for r in rounds[0]["reviews"] if r["reviewer_instance"] == path)
            assert row["carried_from_run_id"] == original["run_id"] and row["carried_from_round"] == 1
            assert carry[path]["prior_observation"] == original
            assert row["carry_reason"] == carry[path]["reason"]
    exported = handoff.export_execution_handoff(state, result["run_id"], kind="development-work")
    verified = handoff.inspect_handoff(state, result["run_id"], exported["handoff_id"])
    assert verified["acceptance"]["review_verdicts"] == report["review_verdicts"]
    assert {receipt["node"] for receipt in verified["leaf_receipts"]} == active

    path = Path(exported["path"])
    forged = json.loads(path.read_bytes())
    forged["payload"]["scope"]["review_verdicts"][-1]["carried_from_round"] = True
    del forged["handoff_sha256"]
    forged["handoff_sha256"] = canonical_sha256(forged)
    path.write_text(json.dumps(forged))
    with pytest.raises(ValueError, match="contradicts verified acceptance"):
        handoff.inspect_handoff(state, result["run_id"], exported["handoff_id"])


def test_empty_repo_view_invalidates_unrestricted_carry_on_test_only_edit(review, source_task_mcp):
    pytest.importorskip("mcp")
    _, start, _ = review
    view: dict = {"commit": "packet-head"}
    config = {**REVIEW_CONFIG, "inputs": {"repo_view": view},
              "routing": {"review_backend": "antigravity-cli", "review_model": "gemini-4-neon-xhigh",
                          "allow_provider_switch": True, "backend_reason": "Read the frozen repository"}}
    first = start(config=config, mode="task-mcp")
    assert first["status"] == "completed", first.get("stop_reason")
    followup = {"config": config, "mode": "task-mcp", "re_review_mode": "targeted", "auto_advance": False}
    same = start(first["run_id"], edit="tests/test_app.py", **followup)
    assert same["admission"]["carried_review_axes"]
    view["paths"] = []
    empty = start(first["run_id"], **followup)
    assert ledger.candidate(empty["initial_context"])["premise_sha256"] != ledger.candidate(same["initial_context"])["premise_sha256"]
    assert set(empty["node_states"]) == tiering.COMPACT_LEAVES and not empty["admission"].get("carried_review_axes")


@pytest.mark.parametrize("change", [
    "trace", "context", "preflight", "attachment", "explicit-doc", "context-file", "instructions", "excerpt",
])
def test_targeted_carry_requires_same_material_on_dispatch_and_cold_replay(review, tmp_path, change):
    state, start, calls = review
    trace = tmp_path / "distributed.log"
    trace.write_text("passed")
    inputs = {"check": "passed", "evidence_files": (trace,)}
    if change == "explicit-doc":
        inputs["contexts"] = ["docs/contract.md"]
    if change == "excerpt":
        excerpt = {"path": "caller.py", "start_line": 1, "end_line": 1}
        inputs["config"] = {**REVIEW_CONFIG, "inputs": {"source_excerpts": [excerpt]}}
    first = start(review_tier="full", edit="docs/contract.md", **inputs)
    docs = change in ("explicit-doc", "instructions")
    stable = start(first["run_id"], edit="docs/guide.md" if docs else "tests/test_app.py", **inputs)
    assert set(calls) == ({"root/architecture", "root/code-quality"} if docs else {"root/test-quality"})
    before, after = engine.verified_review_history(State(state.root), stable)[0]
    assert before["premise_sha256"] == after["premise_sha256"]
    if change == "trace":
        inputs["evidence"] = "Distributed trace: rank 3 failed"
    elif change == "context":
        inputs["contexts"] = ["caller.py", "config.toml", "docs/contract.md"]
    elif change == "preflight":
        inputs["check"] = "failed"
    elif change == "attachment":
        trace.write_text("rank 3 failed")
    elif change == "context-file":
        inputs["context_files"] = ("config.toml",)
    elif change == "excerpt":
        inputs["config"]["inputs"]["source_excerpts"][0]["path"] = "config.toml"
    edit = {"explicit-doc": "docs/contract.md", "instructions": "docs/AGENTS.md"}.get(change, "tests/test_app.py")
    changed = start(first["run_id"], edit=edit, re_review_mode="targeted", **inputs)
    assert set(calls) == tiering.FULL_LEAVES
    cold = State(state.root, existing_only=True)
    trace.unlink()
    loaded = engine.inspect_run(cold, changed["run_id"])
    before, after = engine.verified_review_history(cold, loaded)[0]
    assert before["premise_sha256"] != after["premise_sha256"]
    assert not any("carried_from_round" in row for row in after["reviews"])
    loaded["admission"]["carried_review_axes"] = stable["admission"]["carried_review_axes"]
    with pytest.raises(ValueError, match="Carried review axes differ"):
        engine.verified_review_history(cold, loaded)


@pytest.mark.parametrize("source", ["packet", "operator"])
def test_cold_carry_verifies_the_delivered_evidence_before_dispatch(review, tmp_path, source):
    state, start, calls = review
    trace = tmp_path / "trace.log"
    trace.write_text("passed")
    first = start(review_tier="full", evidence_files=(trace,))
    queued = start(first["run_id"], edit="tests/test_app.py", evidence_files=(trace,), auto_advance=False)
    assert queued["admission"]["carried_review_axes"]

    def change_evidence(saved):
        files = saved["initial_context"]["evidence_files"]
        name = "check.txt" if source == "packet" else trace.name
        entry, = [item for item in files if item["name"].endswith(name)]
        raw = b"rank 3 failed"
        entry.update(text=raw.decode(), size=len(raw), sha256=hashlib.sha256(raw).hexdigest())

    mutate_run(state, queued["run_id"], change_evidence)
    with pytest.raises(ValueError, match="admission"):
        engine.advance_run(State(state.root, existing_only=True), queued["run_id"])
    assert not calls


def test_chained_reuse_preserves_findings_and_rejects_tampering(review):
    state, start, calls = review
    raw = {"summary": "Optional cleanup", "severity": "P2", "file": "src/train.py", "line": 1}
    first = start(review_tier="full", replies={"root/architecture": [raw]})
    assert first["status"] == "completed", first["stop_reason"]
    item, = ledger.latest(engine.verified_review_history(state, first)[0]).values()
    assert item["axis"] == "architecture" and "fix" not in item
    begin, end = item["response_span"]
    result = state.root / "runs" / item["run_id"] / "result.json"
    assert json.loads(json.loads(result.read_bytes())["artifacts"]["response"].encode()[begin:end]) == raw
    second = start(first["run_id"], edit="tests/test_first.py")
    third = start(second["run_id"], edit="tests/test_second.py", re_review_mode="targeted")
    assert third["status"] == "completed" and set(calls) == {"root/test-quality"}
    assert third["admission"]["carried_review_axes"]["root/architecture"]["carried_from_round"] == 1
    history = third["acceptance_report"]["review_ledger"]
    assert len(ledger.latest(history["rounds"])) == 1
    assert len(engine.verified_review_history(state, third)[0]) == 3
    for section, error in [
        ("admission", "Carried review axes differ from verified prior approvals"),
        ("review_verdicts", r"acceptance_report\.review_verdicts contradicts verified leaf verdicts"),
        ("review_ledger", "Review ledger differs from verified original receipts"),
    ]:
        forged = deepcopy(third)
        if section == "admission":
            forged["admission"]["carried_review_axes"]["root/architecture"]["prior_observation"]["verdict"] = "request-changes"
        elif section == "review_verdicts":
            forged["acceptance_report"][section][-1]["carried_from_round"] = True
        else:
            forged["acceptance_report"][section]["rounds"][-1]["reviews"][-1]["carry_reason"] = "unrelated"
        with pytest.raises(ValueError, match=error):
            engine.verified_review_history(state, forged)
    fourth = start(third["run_id"], edit="config.toml", re_review_mode="targeted")
    assert fourth["status"] == "completed" and set(calls) == tiering.FULL_LEAVES
    assert "review_targeted_full" in _codes(fourth)


def test_targeted_review_must_recheck_a_blocked_owner(review):
    state, start, calls = review
    first = start(review_tier="full", replies={"root/correctness": [_finding("correctness")]})
    assert first["status"] == "awaiting_acceptance"
    second = start(first["run_id"], edit="tests/test_bug.py")
    assert second["status"] == "completed" and set(calls) == {"root/test-quality", "root/correctness"}
    history, _ = engine.verified_review_history(state, second)
    assert {item["state"] for item in ledger.latest(history).values()} == {"verified"}


def test_followup_on_same_commit_needs_a_distinct_verified_packet(review, invocations):
    state, start, calls = review
    first = start(review_tier="full", replies={"root/correctness": [_finding("correctness")]})
    old = first["acceptance_report"]["review_ledger"]
    fid, = old["states"]
    with pytest.raises(ValueError, match="source_digest was already reviewed"):
        start(first["run_id"])
    assert not calls
    evidence = "New caller validation trace"
    second = start(first["run_id"], evidence=evidence, re_review_mode="targeted")
    assert second["status"] == "completed" and set(calls) == tiering.FULL_LEAVES
    assert "review_targeted_full" in _codes(second) and all(evidence in prompt for prompt in calls.values())
    brief, _ = json.JSONDecoder().raw_decode(calls["root/correctness"].split('"re_review":', 1)[1].lstrip())
    assert brief["required_dispositions"] == [fid] and brief["remediation_paths"] == []
    history, _ = engine.verified_review_history(State(state.root), second)
    before, after = history
    assert before == old["rounds"][0] and before["candidate_head"] == after["candidate_head"]
    assert before["source_digest"] != after["source_digest"] and before["baseline"] == after["baseline"]
    assert second["acceptance_report"]["review_ledger"]["states"] == {fid: "verified"}
    for repeated in (None, evidence):
        with pytest.raises(ValueError, match="source_digest was already reviewed"):
            start(second["run_id"], evidence=repeated)
    with pytest.raises(ValueError, match="source_digest was already reviewed"):
        ledger.append(history, {**before, "candidate_head": "0" * 40}, [])
    assert len(invocations) == 8 and len(engine.list_runs(state)) == 2


@pytest.mark.parametrize("interface", ["cli", "http"])
def test_continue_specialists_replays_one_same_round_release(review, invocations, interface):
    state, start, _ = review
    triage = tiering.TRIAGE_LEAF
    initial = start(review_tier="full", triage_prepass="on", replies={triage: [_finding("architecture")]},
                    owner_receipts=interface == "http", auto_accept=False, max_rounds=1)
    run_id, pending = initial["run_id"], initial["pending_decision"]
    decision = pending["decision_id"]
    action = "continue_specialists"
    card = pending["decision_card"]
    original = initial["acceptance_report"]["review_ledger"]["rounds"][0]
    assert pending["kind"] == "final_acceptance" and card["kind"] == "triage_short_circuit"
    assert action in pending["options"] and card["allowed_actions"] == [action]
    assert card["packet_sha256"] == original["source_digest"] and card["round"] == 1
    assert card["triage_attempt_id"] == original["reviews"][0]["run_id"]
    assert card["skipped_leaves"] == initial["acceptance_report"]["skipped_by_triage"]
    assert card["remaining_budget"]["wall_seconds"] == initial["config"]["budget"]["wall_seconds"] - initial["execution_elapsed_seconds"]
    assert card["remaining_budget"]["rounds_after_current"] == 0
    human = autopilot_cli.format_run_human(initial, state=state)
    assert "triage_short_circuit\n" in human and '"rounds_after_current": 0' in human and "wall_seconds" in human
    for stale in (None, "expired"):
        with pytest.raises(engine.AutopilotConflictError):
            engine.decide_run(state, run_id, action, engine.DecisionOptions(expected_decision_id=stale))
    if interface == "cli":
        assert cli.main(["--home", str(state.root), "run", "decide", run_id, action,
                         "--decision-id", decision, "--no-advance"]) == 0
    else:
        client = pytest.importorskip("fastapi.testclient")
        from ergora.interfaces.http.web import create_app

        endpoint = f"/api/autopilot/runs/{run_id}/decide"
        body = {"action": action, "decision_id": decision}
        with client.TestClient(create_app(state.root), base_url="http://127.0.0.1", headers={"X-Ergora-Request": "1"}) as http:
            response = http.post(endpoint, json=body)
            assert response.status_code == 200, response.text
            assert http.post(endpoint, json=body).status_code == 409
    fresh = State(state.root, existing_only=True)
    queued = engine.inspect_run(fresh, run_id)
    assert queued["status"] == "running" and queued["pending_decision"] is queued["acceptance_report"] is None
    assert queued["stop_reason"] is None and not _rounds.triage_ready(queued)
    assert queued["execution_elapsed_seconds"] == initial["execution_elapsed_seconds"]
    entry, = queued["decision_history"]
    assert entry["decision_card"] == card and entry["action"] == action
    opts = engine.DecisionOptions(expected_decision_id=decision)
    with pytest.raises(engine.AutopilotConflictError):
        engine.decide_run(fresh, run_id, action, opts)
    assert invocations == [triage]
    settled = engine.advance_run(fresh, run_id)
    assert settled["status"] == "awaiting_acceptance" and settled["round"] == 1
    assert len(invocations) == 5 and set(invocations[1:]) == tiering.FULL_LEAVES
    report = settled["acceptance_report"]
    assert not _rounds.has_triage_exclusion(report) and not report["all_reviews_approved"]
    final = settled["pending_decision"]
    assert final["decision_id"] != decision and "decision_card" not in final and action not in final["options"]
    with pytest.raises(engine.AutopilotConflictError):
        engine.decide_run(fresh, run_id, action, opts)
    approval = engine.DecisionOptions(expected_decision_id=final["decision_id"])
    with pytest.raises(ValueError):
        engine.decide_run(fresh, run_id, action, approval)
    approved = engine.decide_run(fresh, run_id, "approve", approval)
    history, _ = engine.verified_review_history(State(state.root), approved)
    record, = history
    assert len(record["reviews"]) == 5 and record["reviews"][0] == original["reviews"][0]
    assert ledger.blocker_owners(history) == {triage}
    with pytest.raises(ValueError, match="source_digest"):
        start(run_id, review_tier="full")
    exported = handoff.export_execution_handoff(fresh, run_id, kind="development-work")
    verified = handoff.inspect_handoff(State(state.root), run_id, exported["handoff_id"])
    assert len(verified["leaf_receipts"]) == 5 and not verified["acceptance"]["all_reviews_approved"]


def test_specialist_continuation_survives_contract_retry_and_expires_next_round(review, invocations):
    state, start, _ = review
    triage, peer = tiering.TRIAGE_LEAF, "root/correctness"
    first = start(review_tier="full", triage_prepass="on", max_rounds=2,
                  replies={triage: [_finding("architecture")], peer: "malformed"})
    run_id = first["run_id"]
    release = engine.DecisionOptions(expected_decision_id=first["pending_decision"]["decision_id"])
    broken = engine.decide_run(state, run_id, "continue_specialists", release)
    assert "retry" in broken["pending_decision"]["options"] and "decision_card" not in broken["pending_decision"]
    cold = State(state.root, existing_only=True)
    repaired = engine.decide_run(cold, run_id, "retry")
    history, _ = engine.verified_review_history(cold, repaired)
    assert len(history[0]["reviews"]) == 5 and ledger.blocker_owners(history) == {triage}
    assert invocations.count(triage) == 1 and invocations.count(peer) == 2
    second = engine.decide_run(cold, run_id, "revise", engine.DecisionOptions(note="Recheck the evidence"))
    card = second["pending_decision"]["decision_card"]
    assert card["round"] == 2 and card["triage_attempt_id"] != first["pending_decision"]["decision_card"]["triage_attempt_id"]
    with pytest.raises(engine.AutopilotConflictError):
        engine.decide_run(cold, run_id, "continue_specialists", release)
    assert invocations.count(triage) == 2 and invocations.count(peer) == 2


@pytest.mark.parametrize("action", ["approve", "revise"])
def test_specialist_checkpoint_keeps_the_released_budget_and_triage_attempt(review, invocations, action):
    state, start, _ = review
    triage, peer = tiering.TRIAGE_LEAF, "root/architecture"
    config = {**REVIEW_CONFIG, "checkpoints": {peer: {"mode": "human", "when": "after"}}}
    first = start(config=config, review_tier="full", triage_prepass="on", max_rounds=2, max_concurrency=1,
                  replies={triage: [_finding("correctness")]})
    run_id = first["run_id"]
    release = engine.DecisionOptions(expected_decision_id=first["pending_decision"]["decision_id"])
    paused = engine.decide_run(state, run_id, "continue_specialists", release)
    assert paused["pending_decision"]["node"] == peer and invocations == [triage, peer]
    opts = engine.DecisionOptions(expected_decision_id=paused["pending_decision"]["decision_id"], note="Check caller")
    cold = State(state.root, existing_only=True)
    if action == "approve":
        directory = _store.run_dir(cold, run_id)
        original = document(directory)
        for field in ("wall_seconds", "max_rounds"):
            saved = deepcopy(original)
            saved["config"]["budget"][field] += 1
            replace_document(directory, saved)
            with pytest.raises(ValueError, match="budget"):
                engine.decide_run(cold, run_id, action, opts)
            assert invocations == [triage, peer]
        replace_document(directory, original)
    result = engine.decide_run(cold, run_id, action, opts)
    if action == "revise":
        assert result["round"] == 2 and result["pending_decision"]["node"] == peer
        assert invocations == [triage, peer, peer]
        result = engine.decide_run(cold, run_id, "approve")
    assert result["status"] == "awaiting_acceptance" and not _rounds.has_triage_exclusion(result["acceptance_report"])
    assert ledger.blocker_owners(engine.verified_review_history(cold, result)[0]) == {triage}


def test_incident_rechecks_triage_release_after_aborting_mid_specialists(review):
    state, start, _ = review
    config = {**REVIEW_CONFIG, "checkpoints": {"root/architecture": {"mode": "human", "when": "after"}}}
    paused = start(config=config, review_tier="full", triage_prepass="on", max_concurrency=1,
                   replies={tiering.TRIAGE_LEAF: [_finding("correctness")]})
    run_id = paused["run_id"]
    release = engine.DecisionOptions(expected_decision_id=paused["pending_decision"]["decision_id"])
    engine.decide_run(state, run_id, "continue_specialists", release)
    aborted = engine.decide_run(state, run_id, "abort")
    assert aborted["status"] == "aborted" and aborted["acceptance_report"] is None
    assert observer_input.read_incident_projection(state, run_id)["completeness"] == "verified"
    events = engine.read_run_events(state, run_id)["events"]
    pause = next(e["details"] for e in events if e["event"] == "checkpoint_waiting")
    pause["decision_card"]["triage_attempt_id"] = "another-attempt"
    replace_events(_store.run_dir(state, run_id), events)
    assert observer_input.read_incident_projection(state, run_id)["completeness"] == "incomplete"


def test_specialist_release_binds_verified_pause_before_commit_and_dispatch(review, invocations):
    state, start, _ = review
    triage = tiering.TRIAGE_LEAF
    paused = start(review_tier="full", triage_prepass="on", replies={triage: [_finding("architecture")]})
    run_id = paused["run_id"]
    directory = _store.run_dir(state, run_id)
    original = document(directory)
    opts = engine.DecisionOptions(expected_decision_id=paused["pending_decision"]["decision_id"], auto_advance=False)
    for key, replacement in (("packet_sha256", "f" * 64), ("round", 2), ("triage_attempt_id", "different"),
                             ("skipped_leaves", []), ("remaining_budget", {}), ("allowed_actions", [])):
        saved = deepcopy(original)
        saved["pending_decision"]["decision_card"][key] = replacement
        replace_document(directory, saved)
        with pytest.raises(ValueError, match="triage checkpoint|decision card"):
            engine.decide_run(state, run_id, "continue_specialists", opts)
        assert not document(directory)["decision_history"]
    replace_document(directory, original)
    result = state.root / "runs" / paused["node_states"][triage]["last_run_id"] / "result.json"
    data = result.read_bytes()
    result.write_bytes(data + b" ")
    with pytest.raises(ValueError, match="verified rejection|original receipts"):
        engine.decide_run(state, run_id, "continue_specialists", opts)
    result.write_bytes(data)
    engine.decide_run(state, run_id, "continue_specialists", opts)
    queued = document(directory)
    mutate_run(state, run_id, lambda saved: saved["config"]["budget"].update(wall_seconds=1234))
    with pytest.raises(ValueError, match="remaining budget"):
        engine.advance_run(State(state.root), run_id)
    replace_document(directory, queued)
    mutate_run(state, run_id, lambda saved: saved["decision_history"].clear())
    with pytest.raises(ValueError, match="contradicts the event log"):
        engine.advance_run(State(state.root), run_id)
    replace_document(directory, queued)
    journal = engine.read_run_events(state, run_id)["events"]
    pause, = [event["details"] for event in journal if event["event"] == "checkpoint_waiting"]
    pause["decision_card"]["triage_attempt_id"] = "another-attempt"
    replace_events(directory, journal)
    with pytest.raises(ValueError, match="triage checkpoint"):
        engine.advance_run(State(state.root), run_id)
    assert invocations == [triage]


def test_manual_triage_acceptance_retains_original_rejection(review):
    state, start, _ = review
    first = start(review_tier="full", triage_prepass="on", replies={"root/triage": [_finding("architecture")]})
    accepted = engine.decide_run(state, first["run_id"], "approve")
    assert accepted["status"] == "completed" and accepted["acceptance_report"]["triage_short_circuited"]
    assert engine.summarize_review_outcome(accepted)["review_outcome"] == "completed_unapproved"
    assert len(engine.verified_review_history(state, accepted)[0][0]["reviews"]) == 1
    exported = handoff.export_execution_handoff(state, first["run_id"], kind="development-work")
    assert not exported["acceptance"]["all_reviews_approved"]
    assert [row["node"] for row in exported["leaf_receipts"]] == ["root/triage"]


def test_manual_acceptance_keeps_dissent_visible_on_every_status_surface(review, capsys):
    state, start, _ = review
    pending = start(review_tier="full", replies={"root/correctness": [_finding("correctness")]})
    run_id = pending["run_id"]
    original = deepcopy(pending["acceptance_report"])
    pending_summary = engine.summarize_review_outcome(pending)
    assert pending_summary["review_outcome"] == "changes_requested" and pending_summary["acceptance_source"] is None
    pending_proj = engine.project_session_next(state, run_id)
    assert pending_proj["pending_gate"]["review_outcome"] == "changes_requested"
    assert pending_proj["pending_gate"]["review_warnings"]
    assert "approve" in pending_proj["action_commands"]
    response = engine.decide_run(
        state,
        run_id,
        "approve",
        engine.DecisionOptions(expected_decision_id=pending["pending_decision"]["decision_id"]),
    )
    expected = "NOT APPROVED (all_reviews_approved=false; manual acceptance"
    assert response["status"] == "completed"
    accepted = engine.inspect_run(state, run_id)
    assert accepted["status"] == "completed" and accepted["acceptance_report"] == original
    assert "review_outcome" not in accepted and "acceptance_source" not in original
    assert engine.summarize_review_outcome(accepted) == {
        "review_outcome": "completed_unapproved", "all_reviews_approved": False, "acceptance_source": "human_final_accept",
        "required_approve": 3, "required_request_changes": 1, "advisory_request_changes": 0,
        "contract_gap": 0, "unresolved_blockers": 1,
    }
    summary, = engine.list_runs(state)
    assert summary["status"] == "completed" and summary["review_outcome"] == "completed_unapproved"
    assert summary["all_reviews_approved"] is False
    snapshot = snapshot_from_projection(engine.project_session_next(state, run_id), accepted, engine.read_run_events(state, run_id))
    assert "[UNAPPROVED]" in _tui_progress.format_autopilot_hud_badge(snapshot)
    assert "  Review     : " + expected in _tui_progress.format_autopilot_panel_text(snapshot)
    capsys.readouterr()

    def human(*args):
        assert cli.main(["--home", str(state.root), "run", *args, "--format", "human"]) == 0
        return capsys.readouterr().out

    text = human("status", run_id)
    assert "[reviews NOT approved — manual acceptance]" in text.splitlines()[0]
    assert "  Review   : " + expected in text and "unresolved_blockers=1" in text
    assert "reviews=NOT_APPROVED" in human("list")
    assert expected in human("handoff", "export", run_id, "--kind", "development-work")
    entry, = handoff.list_handoffs(state, run_id)
    assert entry["unresolved_blockers"] == 1 and entry["acceptance_source"] == "human_final_accept"
    path = Path(entry["path"])
    raw = path.read_bytes()
    sealed = json.loads(raw)
    assert sealed["acceptance"]["report_sha256"] == canonical_sha256(original)
    assert "review_outcome" not in sealed and "review_outcome" not in sealed["acceptance"]
    assert expected in human("handoff", "inspect", run_id, entry["handoff_id"])
    assert "reviews=NOT_APPROVED" in human("handoff", "list", run_id)
    assert path.read_bytes() == raw and engine.inspect_run(state, run_id)["acceptance_report"] == original
    del sealed["handoff_sha256"]
    sealed["acceptance"]["source"] = "auto_accept"
    path.write_text(json.dumps({**sealed, "handoff_sha256": canonical_sha256(sealed)}))
    damaged, = handoff.list_handoffs(state, run_id)
    assert not damaged["acceptance_verified"] and damaged["review_outcome"] is damaged["acceptance_source"] is None
    assert "reviews=UNVERIFIED" in human("handoff", "list", run_id)
    with pytest.raises(ValueError, match="contradicts verified acceptance"):
        handoff.inspect_handoff(state, run_id, entry["handoff_id"])


def _forge_approved_summary(saved):
    report = saved["acceptance_report"]
    report["all_reviews_approved"] = True
    for row in report["review_verdicts"]:
        row["verdict"] = "approve"


def _assert_unverified_status(state, run_id, capsys):
    run = engine.inspect_run(state, run_id)
    summary, = engine.list_runs(state)
    assert summary["all_reviews_approved"] is summary["review_outcome"] is None
    assert "Review   : approved" not in autopilot_cli.format_run_human(run, state=state)
    capsys.readouterr()
    assert cli.main(["--home", str(state.root), "run", "list", "--format", "human"]) == 0
    assert "reviews=approved" not in capsys.readouterr().out
    snapshot = snapshot_from_projection(engine.project_session_next(state, run_id), run, engine.read_run_events(state, run_id))
    assert snapshot["review_outcome"] is snapshot["all_reviews_approved"] is None
    assert "Review     : approved" not in _tui_progress.format_autopilot_panel_text(snapshot)
    return run


def test_summary_refuses_approval_that_disagrees_with_attempts_or_ledger(review, capsys):
    state, start, _ = review
    pending = start(review_tier="full", replies={"root/correctness": [_finding("correctness")]})
    run_id = pending["run_id"]
    accepted = engine.decide_run(state, run_id, "approve")
    assert engine.summarize_review_outcome(accepted)["review_outcome"] == "completed_unapproved"
    mutate_run(state, run_id, _forge_approved_summary)
    run = _assert_unverified_status(state, run_id, capsys)
    with pytest.raises(ValueError, match="contradicts verified leaf verdicts"):
        handoff.export_execution_handoff(state, run_id, kind="development-work")
    for row in run["acceptance_report"]["leaf_results"]:
        row["verdict"] = "approve"
    assert engine.summarize_review_outcome(run)["review_outcome"] is None
    run["node_states"]["root/correctness"]["verdict"] = "approve"
    assert engine.summarize_review_outcome(run)["review_outcome"] is None


def test_native_status_rejects_hidden_gap_and_contradictory_final_card(review, capsys):
    client = pytest.importorskip("fastapi.testclient")
    from ergora.interfaces.http.web import create_app

    state, start, _ = review
    broken = start(review_tier="full", replies={"root/correctness": "malformed"}, auto_accept=False)
    run_id = broken["run_id"]
    directory = _store.run_dir(state, run_id)
    original = document(directory)
    assert broken["pending_decision"]["all_reviews_approved"] is False
    assert engine.summarize_review_outcome(broken)["review_outcome"] == "contract_gap"

    def hide_gap(saved):
        report = saved["acceptance_report"]
        for key in ("leaf_results", "review_verdicts"):
            row, = [item for item in report[key] if item.get("review_contract_gap")]
            assert row["review_contract_diagnostic"]["kind"] == "json_decode_error" and row["verdict"] == "approve"
            del row["review_contract_gap"]
        report["all_reviews_approved"] = True

    mutate_run(state, run_id, hide_gap)
    forged = _assert_unverified_status(state, run_id, capsys)
    assert forged["pending_decision"] == broken["pending_decision"]
    # The diagnostic alone must still invalidate approval even if the card is altered too.
    forged["pending_decision"]["all_reviews_approved"] = True
    assert engine.summarize_review_outcome(forged)["review_outcome"] is None
    for key in ("leaf_results", "review_verdicts"):
        for row in forged["acceptance_report"][key]:
            if "review_contract_diagnostic" in row:
                row["review_contract_gap"] = False
    assert engine.summarize_review_outcome(forged)["review_outcome"] is None
    with client.TestClient(create_app(state.root), base_url="http://127.0.0.1") as http:
        listed, = http.get("/api/autopilot/runs").json()["runs"]
        for view in (listed, http.get(f"/api/autopilot/runs/{run_id}").json()):
            assert view["review_outcome"] is view["all_reviews_approved"] is None
        replace_document(directory, original)
        clean = engine.decide_run(state, run_id, "retry")
        assert clean["pending_decision"]["all_reviews_approved"] is True
        listed, = http.get("/api/autopilot/runs").json()["runs"]
        snapshot = snapshot_from_projection(engine.project_session_next(state, run_id), clean, engine.read_run_events(state, run_id))
        for view in (listed, http.get(f"/api/autopilot/runs/{run_id}").json(), snapshot):
            assert view["review_outcome"] == "all_approved" and view["all_reviews_approved"] is True
        assert "Review   : approved" in autopilot_cli.format_run_human(clean, state=state)
    clean["pending_decision"]["all_reviews_approved"] = False
    assert engine.summarize_review_outcome(clean)["review_outcome"] is None


@pytest.mark.parametrize("with_reviewer", [True, False])
def test_mixed_role_contract_gap_blocks_acceptance_without_adding_votes(review, tmp_path, with_reviewer):
    state, start, _ = review
    inspector = workflows.install_preset(state, "evidence-report")["agents"][0]
    nodes = [{**workflow_support.leaf("inspect", inspector), "role": "inspector"}]
    if with_reviewer:
        reviewer = workflows.install_preset(state, "engineering-review")["agents"][0]
        nodes.append({**workflow_support.leaf("check", reviewer), "review_requirement": "required"})
    workflow = workflow_support.definition("mixed-review", nodes)
    workflow["response_contract"] = "engineering-review-v1"
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "mixed", workflow))
    config = {**REVIEW_CONFIG, "workflow": workflow["id"]}
    run = start(config=config, with_packet=False, auto_accept=True, replies={"root/inspect": "bad", "root/check": []})
    report = run["acceptance_report"]
    issue, = [row for row in report["leaf_results"] if row.get("review_contract_gap")]
    assert issue["role"] == "inspector" and issue["review_contract_diagnostic"]["kind"] == "json_decode_error"
    vote = {"node": "check", "verdict": "approve", "review_requirement": "required"}
    assert report["review_verdicts"] == ([vote] if with_reviewer else [])
    assert run["status"] == "awaiting_acceptance" and report["all_reviews_approved"] is False
    assert not {"approve", "retry"}.intersection(run["pending_decision"]["options"])
    summary = engine.summarize_review_outcome(run)
    assert summary["review_outcome"] == "contract_gap" and summary["contract_gap"] == 1
    assert summary["required_approve"] == int(with_reviewer)
    with pytest.raises(ValueError, match="Incomplete or contradictory engineering review"):
        engine.decide_run(state, run["run_id"], "approve")
    specs = {leaf["path"]: leaf for leaf in run["leaves"]}
    receipts = [_receipts.verify_leaf(state, run, leaf).receipt for leaf in specs.values()]
    with pytest.raises(ValueError, match="Incomplete or contradictory engineering review"):
        _completion.verify_report_reviewer_verdicts(run, report, specs, receipts)
    report["all_reviews_approved"] = run["pending_decision"]["all_reviews_approved"] = True
    del issue["review_contract_gap"]
    assert engine.summarize_review_outcome(run)["review_outcome"] is None

    # The native inspector schema has no decision field. A valid reply contributes no vote.
    valid = json.dumps({"findings": [], "evidence": [], "limitations": []})
    clean = start(config=config, with_packet=False, auto_accept=True, replies={"root/inspect": valid, "root/check": []})
    assert clean["status"] == "completed"
    summary = engine.summarize_review_outcome(clean)
    assert summary["review_outcome"] == ("all_approved" if with_reviewer else "no_reviewers")
    assert summary["required_approve"] == int(with_reviewer) and summary["contract_gap"] == 0
    if with_reviewer:
        listed = _verified_handoff(state, clean["run_id"])

        def add_diagnostic(saved):
            inspector, = [row for row in saved["acceptance_report"]["leaf_results"] if row["role"] == "inspector"]
            inspector["review_contract_diagnostic"] = None

        mutate_run(state, clean["run_id"], add_diagnostic)
        _assert_handoff_rejected(state, listed, "receipt differs")


def test_approved_reviews_and_contract_retry_via_typed_decision(review, capsys):
    state, start, _ = review
    run = start(review_tier="full", replies={"root/correctness": "malformed"})
    summary = engine.summarize_review_outcome(run)
    assert summary["review_outcome"] == "contract_gap" and summary["contract_gap"] == 1
    proj = engine.project_session_next(state, run["run_id"])
    assert "retry" in proj["permitted_actions"] and proj["pending_gate"]["review_warnings"]
    with pytest.raises(engine.AutopilotConflictError):
        engine.decide_run(state, run["run_id"], "retry", engine.DecisionOptions(expected_decision_id="stale"))
    reply = engine.decide_run(
        state,
        run["run_id"],
        "retry",
        engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]),
    )
    after = engine.summarize_review_outcome(reply)
    assert after["review_outcome"] == "all_approved" and after["all_reviews_approved"] is True
    assert after["acceptance_source"] == "auto_accept"
    capsys.readouterr()
    assert cli.main(["--home", str(state.root), "run", "list", "--format", "human"]) == 0
    assert "reviews=approved" in capsys.readouterr().out


def _joint_review(start):
    first = start(review_tier="full", replies={
        "root/correctness": [_finding("correctness"), {**_finding("correctness"), "severity": "P2"}],
        "root/architecture": [{**_finding("architecture"), "severity": "P0", "summary": "Entry bypasses the boundary"}],
        "root/code-quality": [{**_finding("code-quality"), "line": 3}],
    })
    rows = [item for review in first["acceptance_report"]["review_ledger"]["rounds"][0]["reviews"] for item in review["findings"]]
    ids = sorted(row["finding_id"] for row in rows if row["line"] == 1 and row["severity"] != "P2")
    spec = {"finding_ids": ids, "disposition": "accepted-risk", "reason": "Only the test harness reaches this path",
            "evidence_ref": "tests/caller.py:1"}
    return first, rows, spec


def _verified_handoff(state, run_id):
    exported = handoff.export_execution_handoff(state, run_id, kind="development-work")
    handoff_id = exported["handoff_id"]
    inspected = handoff.inspect_handoff(state, run_id, handoff_id)
    listed, = handoff.list_handoffs(state, run_id)
    assert listed["acceptance_verified"] is True and listed["handoff_id"] == handoff_id
    assert listed["handoff_sha256"] == inspected["handoff_sha256"] == exported["handoff_sha256"]
    return listed


def _assert_handoff_rejected(state, listed, message):
    run_id = listed["run_id"]
    with pytest.raises(ValueError, match=message):
        handoff.export_execution_handoff(state, run_id, kind="development-work")
    with pytest.raises(ValueError, match=message):
        handoff.inspect_handoff(state, run_id, listed["handoff_id"])
    with pytest.raises(ValueError, match=message):
        handoff.list_handoffs(state, run_id)


def test_joint_approval_cli_history_per_axis_carry_and_replay(review, tmp_path, capsys):
    state, start, calls = review
    first, rows, spec = _joint_review(start)
    run_id = first["run_id"]
    decision = first["pending_decision"]["decision_id"]
    human = autopilot_cli.format_run_human(first, state=state)
    assert "Lines 1-3" in human and human.count("Co-located blockers") == 1
    snippet, = [line for line in human.splitlines() if "--adjudicate " in line]
    flag, selected, option, payload = shlex.split(snippet)
    assert (flag, selected, option) == ("--decision-id", decision, "--adjudicate")
    selection = json.loads(payload)
    assert selection["finding_ids"] == spec["finding_ids"]
    assert selection["cluster_id"] == "rc-" + canonical_sha256({
        "kind": "review-colocated-blockers-v1", "finding_ids": spec["finding_ids"],
    })[:16]
    for row in rows:
        if row["finding_id"] in spec["finding_ids"]:
            assert f"{row['axis']} {row['severity']} line 1 {row['summary']} | finding_id={row['finding_id']}" in human
    command = ["--home", str(state.root), "run", "decide", run_id, "approve"]
    submitted = {**selection, **spec}
    capsys.readouterr()
    assert cli.main([*command, "--adjudicate", json.dumps(submitted)]) == 2
    assert "--decision-id" in capsys.readouterr().err
    assert cli.main([*command, flag, selected, option, json.dumps(submitted)]) == 0
    accepted = json.loads(capsys.readouterr().out)
    assert accepted["status"] == "completed" and accepted["acceptance_report"] == first["acceptance_report"]
    assert not accepted["acceptance_report"]["all_reviews_approved"]
    assert engine.summarize_review_outcome(accepted)["unresolved_blockers"] == 1
    assert "Co-located blockers" not in autopilot_cli.format_run_human(accepted, state=state)
    terms = {key: value for key, value in spec.items() if key != "finding_ids"}
    canonical = [{"finding_id": fid, **terms, "actor": "operator"} for fid in spec["finding_ids"]]
    entry, = accepted["decision_history"]
    assert entry["finding_adjudications"] == canonical
    events = engine.read_run_events(state, run_id)["events"]
    recorded, = [event["details"] for event in events if event["event"] == "decision_recorded"]
    assert recorded["finding_adjudications_sha256"] == canonical_sha256(canonical) and "finding_ids" not in str(recorded)
    file = tmp_path / "grouped.json"
    file.write_text(json.dumps([{**submitted, "finding_ids": spec["finding_ids"][::-1]}]))
    assert cli.main([*command, flag, selected, "--adjudicate-file", str(file)]) == 0
    assert json.loads(capsys.readouterr().out)["decision_history"] == [entry]
    replay = engine.DecisionOptions(expected_decision_id=decision, finding_adjudications=canonical[::-1])
    assert engine.decide_run(State(state.root), run_id, "approve", replay)["decision_history"] == [entry]
    assert engine.read_run_events(state, run_id)["events"] == events
    conflict = engine.DecisionOptions(expected_decision_id=decision, finding_adjudications=[{**spec, "reason": "Changed"}])
    with pytest.raises(engine.AutopilotConflictError, match="Conflicting request"):
        engine.decide_run(state, run_id, "approve", conflict)
    second = start(run_id, edit="config.toml")
    assert second["status"] == "completed"
    archived, carried = engine.verified_review_history(state, second)
    assert carried == [{**row, "source_run_id": run_id, "decision_id": decision, "recorded_at": entry["recorded_at"]} for row in canonical]
    assert second["initial_context"]["prior_adjudications"] == carried
    assert len(list(_store.run_dir(state, second["run_id"]).glob("review-rounds/adj-*.json"))) == 2
    for path in ("root/architecture", "root/correctness"):
        brief, _ = json.JSONDecoder().raw_decode(calls[path].split('"re_review":', 1)[1].lstrip())
        assert brief["required_dispositions"] == []
        cleared, = [item for item in brief["prior_findings"] if "adjudication" in item]
        assert cleared["reviewer_instance"] == path and cleared["state"] == "accepted-risk"
        prior = ledger.assigned(archived[:1], path, carried)
        blocker = {**_finding(path[5:]), "origin_id": cleared["finding_id"], "basis": "unresolved"}
        assert not ledger.validate_followup({"findings": [blocker]}, prior, "request-changes")
        proof = {**blocker, "basis": "new-evidence", "justification": "Production input", "contract_violation": "Size",
                 "material_consequence": "Zero denominator", "evidence_refs": ["new.py:2"]}
        assert ledger.validate_followup({"findings": [proof]}, prior, "request-changes")
    listed = _verified_handoff(state, run_id)
    assert listed["unresolved_blockers"] == 1
    directory = _store.run_dir(state, run_id)
    damaged = deepcopy(events)
    journal_entry, = [event for event in damaged if event["event"] == "decision_recorded"]
    journal_entry["details"]["finding_adjudications_sha256"] = "0" * 64
    replace_events(directory, damaged)
    _assert_handoff_rejected(state, listed, "contradicts the event log")
    replace_events(directory, events)
    mutate_run(state, run_id, lambda saved: saved["decision_history"][0]["finding_adjudications"].pop())
    with pytest.raises(ValueError, match="contradicts the event log"):
        engine.decide_run(state, run_id, "approve", replay)


@pytest.mark.parametrize(("action", "owner", "cut"), [
    ("approve", engine, "verified_review_history"),
    ("approve", _store, "save_run_state"),
    ("retry", engine, "_commit_pending_decision"),
    ("retry", _store, "save_run_state"),
    ("continue_specialists", _store, "save_run_state"),
])
def test_competing_review_decisions_replay_the_winning_epoch(review, monkeypatch, action, owner, cut):
    state, start, _ = review
    if action == "approve":
        pending, _, spec = _joint_review(start)
        items = [spec]
    elif action == "continue_specialists":
        pending = start(review_tier="full", triage_prepass="on", replies={tiering.TRIAGE_LEAF: [_finding("architecture")]})
        items = None
    else:
        pending = start(review_tier="small", replies={"root/correctness-and-tests": "bad"})
        items = None
    run_id = pending["run_id"]
    decision_id = pending["pending_decision"]["decision_id"]
    options = engine.DecisionOptions(expected_decision_id=decision_id, finding_adjudications=items, auto_advance=False)
    original = getattr(owner, cut)
    committed = []

    def interleave(*args, **kwargs):
        # A separate client commits after this client read the run, before journal verification or write.
        monkeypatch.setattr(owner, cut, original)
        committed.append(engine.decide_run(State(state.root), run_id, action, options))
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, cut, interleave)
    if action == "continue_specialists":
        with pytest.raises(engine.AutopilotConflictError):
            engine.decide_run(state, run_id, action, options)
        replay = engine.inspect_run(state, run_id)
    else:
        replay = engine.decide_run(state, run_id, action, options)
    assert committed == [replay] and replay == engine.inspect_run(state, run_id)
    assert replay["fencing_epoch"] == pending["fencing_epoch"] + 1
    decision, = replay["decision_history"]
    assert decision["decision_id"] == decision_id and decision["action"] == action
    journal = engine.read_run_events(state, run_id)["events"]
    assert sum(event["event"] == "decision_recorded" for event in journal) == 1


def test_joint_approval_of_a_pair_allows_one_specialist_to_escalate_new_evidence(review):
    state, start, calls = review
    first = start(review_tier="small", replies={"root/structure-and-quality": [
        _finding("architecture"), _finding("code-quality"),
    ]})
    rounds, _ = engine.verified_review_history(state, first)
    group, = ledger.colocated_blocker_groups(rounds)
    ids = {item["axis"]: item["finding_id"] for item in group["members"]}
    selection = {"finding_ids": list(ids.values()), "cluster_id": group["cluster_id"],
                 "disposition": "dismissed", "reason": "Checked caller", "evidence_ref": "caller.py:3"}
    opts = engine.DecisionOptions(expected_decision_id=first["pending_decision"]["decision_id"],
                                  finding_adjudications=[selection])
    accepted = engine.decide_run(state, first["run_id"], "approve", opts)
    assert engine.summarize_review_outcome(accepted)["unresolved_blockers"] == 0
    proof = {**_finding("code-quality"), "origin_id": ids["code-quality"], "basis": "new-evidence",
             "justification": "A second caller bypasses the guard", "evidence_refs": ["trace.txt:1"],
             "contract_violation": "No empty batches", "material_consequence": "Zero denominator"}
    second = start(first["run_id"], review_tier="full", evidence="trace of second caller",
                   replies={"root/code-quality": [proof]})
    assert second["status"] == "awaiting_acceptance" and set(calls) == tiering.FULL_LEAVES
    history, carried = engine.verified_review_history(state, second)
    active = ledger.latest(history, carried)
    assert all(active[fid]["state"] == "dismissed" for fid in ids.values())
    new, = [row for row in active.values() if row["state"] == "open"]
    assert new["origin_id"] == ids["code-quality"] and new["reviewer_instance"] == "root/code-quality"
    assert not ledger.colocated_blocker_groups(history, carried)
    for axis, fid in ids.items():
        prompt = calls[f"root/{axis}"]
        brief, _ = json.JSONDecoder().raw_decode(prompt.split('"re_review":', 1)[1].lstrip())
        assert not brief["required_dispositions"] and [item["finding_id"] for item in brief["prior_findings"]] == [fid]


def test_joint_approval_rejects_every_bad_member_before_commit(review):
    state, start, _ = review
    first, rows, spec = _joint_review(start)
    run_id = first["run_id"]
    decision = first["pending_decision"]["decision_id"]
    events = engine.read_run_events(state, run_id)["events"]
    good = spec["finding_ids"][0]
    p2 = next(item["finding_id"] for item in rows if item["severity"] == "P2")
    for member, error in [(p2, "only to P0/P1"), ("0" * 64, "Unknown review finding_id")]:
        options = engine.DecisionOptions(expected_decision_id=decision, finding_adjudications=[{**spec, "finding_ids": [good, member]}])
        with pytest.raises(ValueError, match=error):
            engine.decide_run(state, run_id, "approve", options)
    duplicate = engine.DecisionOptions(expected_decision_id=decision, finding_adjudications=[spec, spec])
    with pytest.raises(ValueError, match="Duplicate"):
        engine.decide_run(state, run_id, "approve", duplicate)
    stale = engine.DecisionOptions(expected_decision_id="another", finding_adjudications=[spec])
    with pytest.raises(engine.AutopilotConflictError, match="Stale"):
        engine.decide_run(state, run_id, "approve", stale)
    assert engine.read_run_events(state, run_id)["events"] == events
    assert engine.inspect_run(state, run_id)["pending_decision"] == first["pending_decision"]
    first["acceptance_report"]["review_ledger"]["states"][good] = "verified"
    _store.save_run_state(_store.run_dir(state, run_id), first)
    request = engine.DecisionOptions(expected_decision_id=decision, finding_adjudications=[spec])
    with pytest.raises(ValueError, match="ledger differs from verified"):
        engine.decide_run(state, run_id, "approve", request)
    assert not engine.inspect_run(state, run_id)["decision_history"]


def test_joint_approval_http_includes_explicit_unrelated_members_and_waiver(review):
    client = pytest.importorskip("fastapi.testclient")
    from ergora.interfaces.http.web import create_app

    state, start, _ = review
    first, rows, spec = _joint_review(start)
    endpoint = f"/api/autopilot/runs/{first['run_id']}/decide"
    extra = next(item["finding_id"] for item in rows if item["line"] == 3)
    ids = [extra, *spec["finding_ids"]]
    group = {**spec, "finding_ids": ids}
    body = {"action": "approve", "decision_id": first["pending_decision"]["decision_id"],
            "slice_budget_waiver": " Explicit scope exception ", "finding_adjudications": [group]}
    with client.TestClient(create_app(state.root), base_url="http://127.0.0.1", headers={"X-Ergora-Request": "1"}) as http:
        for changes in [{"finding_id": extra}, {"cluster_id": "rc-" + "0" * 16}, {"finding_ids": ids * 2}]:
            assert http.post(endpoint, json={**body, "finding_adjudications": [{**group, **changes}]}).status_code == 422
        assert http.post(endpoint, json={**body, "decision_id": None}).status_code == 422
        assert http.post(endpoint, json={**body, "decision_id": "previous"}).status_code == 409
        assert http.post(endpoint, json={**body, "slice_budget_waiver": "  "}).status_code == 400
        assert not engine.inspect_run(state, first["run_id"])["decision_history"]
        response = http.post(endpoint, json=body)
        assert response.status_code == 200, response.text
        info = http.get(endpoint.removesuffix("/decide")).json()
        summary, = http.get("/api/autopilot/runs").json()["runs"]
        for view in (response.json(), info, summary):
            assert view["status"] == "completed" and view["review_outcome"] == "completed_unapproved"
            assert view["all_reviews_approved"] is False
        assert info["acceptance_source"] == "human_final_accept" and info["unresolved_blockers"] == 0
        assert info["acceptance_report"] == first["acceptance_report"]
        entry, = response.json()["decision_history"]
        assert entry["slice_budget_waiver"] == "Explicit scope exception"
        assert [item["finding_id"] for item in entry["finding_adjudications"]] == sorted(ids)
        assert http.post(endpoint, json=body).json()["decision_history"] == [entry]
        mutate_run(state, first["run_id"], _forge_approved_summary)
        listed, = http.get("/api/autopilot/runs").json()["runs"]
        for view in (listed, http.get(endpoint.removesuffix("/decide")).json()):
            assert view["review_outcome"] is view["all_reviews_approved"] is None


def test_cli_options_override_saved_profile(tmp_path, capsys):
    state = State(tmp_path / "home")
    repo, _, options = make_packet_source(tmp_path)
    projects.create(state, REVIEW_CONFIG["project"], repo)
    profiles.save_profile(state, "review", {**REVIEW_CONFIG, "mode": "text-only",
                          "routing": {"review_tier": "small", "re_review_mode": "targeted", "triage_prepass": "off"}})
    packet = tmp_path / "packet"
    packets.prepare(repo, destination=packet, **options)
    args = ["--home", str(state.root), "run", "start", "--profile", "review",
            "--review-packet", str(packet), "--no-advance", "--review-tier", "full", "--triage-prepass", "on",
            "--re-review-mode", "full"]
    assert cli.main(args) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["workflow"]["id"] == tiering.TRIAGED_WORKFLOW_ID
    assert run["config"]["routing"]["re_review_mode"] == "full"
    assert "review_re_review_mode_ignored" in _codes(run)
    assert profiles.load_profile(state, "review")["config"]["routing"]["review_tier"] == "small"


def test_followup_preserves_blind_projection_boundary(review):
    _, start, _ = review
    first = start(review_tier="full")
    blind = {**REVIEW_CONFIG, "inputs": {"extra": {"leaf_projections": {"correctness": "blind_problem_brief"}}}}
    with pytest.raises(ValueError, match="Blind leaf root/correctness"):
        start(first["run_id"], config=blind, edit="src/train.py")


def test_http_selection_and_invalid_mode(tmp_path):
    client = pytest.importorskip("fastapi.testclient")
    from ergora.interfaces.http.web import create_app

    state = State(tmp_path / "home")
    repo, _, options = make_packet_source(tmp_path)
    projects.create(state, REVIEW_CONFIG["project"], repo)
    directory = tmp_path / "packet"
    packets.prepare(repo, destination=directory, **options)
    payload = {"config": {**REVIEW_CONFIG, "mode": "text-only"}, "review_packet": packets.read(directory)["packet"],
               "review_tier": "full", "triage_prepass": "off", "re_review_mode": "targeted"}
    with client.TestClient(create_app(state.root), base_url="http://127.0.0.1", headers={"X-Ergora-Request": "1"}) as http:
        response = http.post("/api/autopilot/runs", json=payload)
        assert response.status_code == 200, response.text
        run = response.json()
        assert run["workflow"]["id"] == tiering.FULL_WORKFLOW_ID
        assert all(run["config"]["routing"][key] == payload[key] for key in tiering.REVIEW_OPTIONS)
        assert http.post("/api/autopilot/runs", json={**payload, "review_tier": "invalid"}).status_code == 422


@pytest.mark.parametrize("owner", [False, True])
def test_specialist_rejection_waits_for_revision_and_retriage_can_stop(review, owner):
    state, start, _ = review
    first = start(review_tier="full", triage_prepass="on", max_rounds=2, owner_receipts=owner, auto_accept=not owner,
                  replies={"root/correctness": [_finding("correctness")], ("root/triage", 2): [_finding("architecture")]})
    assert first["status"] == "awaiting_acceptance" and first["round"] == 1
    assert all(node["attempts"] == 1 for node in first["node_states"].values())
    revision = engine.DecisionOptions(note="Check additional evidence", expected_decision_id=first["pending_decision"]["decision_id"])
    second = engine.decide_run(state, first["run_id"], "revise", revision)
    assert second["round"] == 2 and second["stop_reason"] == "triage_short_circuited"
    assert all(second["node_states"][path]["attempts"] == 1 for path in tiering.FULL_LEAVES)
    assert len(engine.verified_review_history(state, second)[0][0]["reviews"]) == 1
    decision = engine.DecisionOptions(expected_decision_id=second["pending_decision"]["decision_id"])
    accepted = engine.decide_run(state, second["run_id"], "approve", decision)
    observation = observer_input.read(state, accepted["project"], accepted["run_id"], accepted["admission"]["coverage"]["root_digest"])
    assert len(observation["attempts"]) == 6


def test_unassignable_triage_blocker_fails_closed(review):
    _, start, calls = review
    run = start(review_tier="full", triage_prepass="on", replies={"root/triage": [_finding("triage")]})
    assert run["status"] == "awaiting_acceptance" and list(calls) == ["root/triage"]
    assert run["acceptance_report"]["review_verdicts"][0]["review_contract_gap"]
    assert "review_ledger" not in run["acceptance_report"]


@pytest.mark.parametrize("paths", [
    ("root/correctness",), ("root/correctness", "root/test-quality"), ("root/triage",),
])
def test_contract_retry_reopens_only_invalid_native_results_after_restart(review, invocations, paths):
    state, start, calls = review
    reply = json.dumps({"findings": [_finding("correctness")], "evidence": [], "limitations": []})
    reply = reply.replace("Missing size check", r"Quote \x27")
    triage = "root/triage" in paths
    broken = start(review_tier="full", triage_prepass="on" if triage else "off", max_rounds=1,
                   replies=dict.fromkeys(paths, reply))
    run_id = broken["run_id"]
    pending = broken["pending_decision"]
    assert broken["status"] == "awaiting_acceptance" and "approve" not in pending["options"]
    assert {"abort", "retry"} <= set(pending["options"]) and "revise" not in pending["options"]
    assert "json_decode_error" in pending["summary"]
    report = broken["acceptance_report"]
    assert not report["all_reviews_approved"] and "review_ledger" not in report
    results = {}
    for path in paths:
        leaf = next(leaf for leaf in broken["leaves"] if leaf["path"] == path)
        receipt = _agent_receipts.verify_agent_leaf(state, broken, leaf).receipt
        issue = receipt["review_contract_diagnostic"]
        assert issue["kind"] == "json_decode_error" and "review_observation" not in receipt
        assert issue == next(row for row in report["review_verdicts"] if row["node"] == path[5:])["review_contract_diagnostic"]
        result = state.root / "runs" / receipt["agent_run_id"] / "result.json"
        results[result] = result.read_bytes()
    rendered = autopilot_cli.format_run_human(broken, state=state)
    assert "[recovered preview — malformed JSON; non-authorizing]" in rendered and "finding_id=" not in rendered
    assert "json_decode_error" in rendered and "Quote" in rendered
    opts = engine.DecisionOptions(expected_decision_id=pending["decision_id"], auto_advance=False)
    with pytest.raises(ValueError, match="Incomplete or contradictory engineering review"):
        engine.decide_run(state, run_id, "approve", opts)
    fresh = State(state.root)
    reissued = engine.decide_run(fresh, run_id, "retry", opts)
    assert reissued["round"] == 1 and reissued["status"] == "running" and not reissued["pending_decision"]
    assert not reissued["acceptance_report"] and not reissued["stop_reason"]
    assert reissued["execution_elapsed_seconds"] == broken["execution_elapsed_seconds"]
    assert reissued["config"]["budget"] == broken["config"]["budget"]
    assert engine.decide_run(fresh, run_id, "retry", opts) == reissued
    for path, node in broken["node_states"].items():
        if path not in paths:
            assert reissued["node_states"][path] == node
        else:
            assert reissued["node_states"][path]["status"] == "pending"
            # The original and its bounded syntax repair both failed before operator recovery.
            assert reissued["node_states"][path]["attempts"] == 2
    done = engine.advance_run(State(state.root), run_id)
    assert done["status"] == "completed", done.get("stop_reason")
    assert done["acceptance_report"]["all_reviews_approved"] and done["round"] == 1
    assert set(calls) == tiering.FULL_LEAVES | set(paths)
    for path, node in done["node_states"].items():
        assert invocations.count(path) == node["attempts"] == (3 if path in paths else 1)
        if path in paths:
            assert broken["node_states"][path]["last_run_id"] in calls[path]
        elif not triage:
            assert node == broken["node_states"][path]
    rounds, decisions = engine.verified_review_history(state, done)
    assert not decisions and {item["run_id"] for item in rounds[0]["reviews"]} == {
        node["last_run_id"] for node in done["node_states"].values()
    }
    assert engine.decide_run(fresh, run_id, "retry", opts) == done
    assert {path: path.read_bytes() for path in results} == results
    projection = observer_input.read_incident_projection(state, run_id)
    assert projection["completeness"] == "verified" and len(projection["attempts"]) == len(invocations)
    assert {row["attempt"] for row in projection["attempts"] if row["status"] == "review_contract_gap"} == {
        path.parent.name for path in results
    }
    listed = _verified_handoff(state, run_id)
    assert listed["review_outcome"] == "all_approved"
    original = next(iter(results))
    original.write_bytes(results[original] + b" ")
    with pytest.raises(ValueError, match="receipt SHA-256 mismatch"):
        observer_input.read_incident_projection(state, run_id)
    with pytest.raises(ValueError, match="receipt SHA-256 mismatch"):
        engine.verified_review_history(state, done)
    _assert_handoff_rejected(state, listed, "receipt SHA-256 mismatch")
    original.write_bytes(results[original])
    journal = engine.read_run_events(state, run_id)["events"]
    replacement = done["node_states"][paths[0]]["last_run_id"]
    completion, = [event for event in journal if event["event"] == "leaf_completed"
                   and event["details"]["agent_run_id"] == replacement]
    replace_events(_store.run_dir(state, run_id), [event for event in journal if event is not completion])
    _assert_handoff_rejected(state, listed, "lacks its original dispatch and completion")
    retry, = [event for event in journal if event["event"] == "review_contract_retried"]
    retry["details"]["previous_attempts"][paths[0]] = replacement
    replace_events(_store.run_dir(state, run_id), journal)
    _assert_handoff_rejected(state, listed, "contradicts the event log")


@pytest.mark.parametrize("owner", [False, True])
def test_contract_retry_checks_owner_fallback_and_frozen_receipts(review, owner):
    state, start, _ = review
    broken = start(review_tier="full", max_rounds=2, owner_receipts=owner, auto_accept=False, replies={"root/correctness": "bad"})
    pending = broken["pending_decision"]
    run_id = broken["run_id"]
    assert {"revise", "abort"} <= set(pending["options"]) and ("retry" in pending["options"]) is not owner
    if owner:
        with pytest.raises(ValueError, match="retry"):
            engine.decide_run(state, run_id, "retry")
        return
    with pytest.raises(ValueError, match="cannot change"):
        engine.decide_run(state, run_id, "retry", engine.DecisionOptions(fallback_backend="codex"))
    healthy = broken["node_states"]["root/architecture"]
    path = state.root / "runs" / healthy["last_run_id"] / "result.json"
    original = path.read_bytes()
    path.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="differs from verified"):
        engine.decide_run(state, run_id, "retry")
    path.write_bytes(original)
    mutate_run(state, run_id, lambda saved: saved["acceptance_report"]["review_verdicts"].clear())
    with pytest.raises(ValueError, match="differs from verified"):
        engine.decide_run(state, run_id, "retry")
    current = engine.inspect_run(state, run_id)
    assert current["pending_decision"] == pending and current["node_states"] == broken["node_states"]
    assert not current["decision_history"]


@pytest.mark.parametrize(("path", "event_name", "fault", "message"), [
    ("root/correctness-and-tests", "leaf_dispatched", "missing", "attempt counts differ"),
    ("root/correctness-and-tests", "leaf_completed", "missing", "lacks its original dispatch and completion"),
    ("root/correctness-and-tests", "leaf_completed", "duplicate", "duplicate or unmatched completion"),
    ("root/structure-and-quality", "leaf_dispatched", "agent_run_id", "differs from the original"),
    ("root/structure-and-quality", "leaf_completed", "input_digest", "differs from the original"),
    ("root/structure-and-quality", "leaf_completed", "output_sha256", "latest completed attempt"),
])
def test_review_retry_verifies_original_journal_before_consuming_card(review, path, event_name, fault, message):
    state, start, _ = review
    target = "root/correctness-and-tests"
    broken = start(review_tier="small", replies={target: "bad"})
    run_id = broken["run_id"]
    directory = _store.run_dir(state, run_id)
    journal = engine.read_run_events(state, run_id)["events"]
    event, = [item for item in journal if item["event"] == event_name and item["details"]["node"] == path]
    if fault == "missing":
        journal.remove(event)
    elif fault == "duplicate":
        journal.insert(journal.index(event), deepcopy(event))
        for seq, item in enumerate(journal, 1):
            item["seq"] = seq
    else:
        event["details"][fault] = "0" * len(event["details"][fault])
    replace_events(directory, journal)
    before = engine.inspect_run(state, run_id)
    options = engine.DecisionOptions(expected_decision_id=broken["pending_decision"]["decision_id"], auto_advance=False)
    with pytest.raises(ValueError, match=message):
        engine.decide_run(state, run_id, "retry", options)
    assert engine.inspect_run(State(state.root), run_id) == before
    assert engine.read_run_events(state, run_id)["events"] == journal


def test_plain_approval_rejects_retry_erased_from_decision_history(review):
    state, start, _ = review
    initial = start(review_tier="small", replies={"root/correctness-and-tests": "bad"}, auto_accept=False)
    run_id = initial["run_id"]
    pending = engine.decide_run(state, run_id, "retry")
    assert pending["status"] == "awaiting_acceptance" and pending["acceptance_report"]["all_reviews_approved"]
    retry, = pending["decision_history"]
    assert retry["action"] == "retry"
    mutate_run(state, run_id, lambda saved: saved["decision_history"].clear())
    journal = engine.read_run_events(state, run_id)["events"]
    assert any(e["event"] == "review_contract_retried" for e in journal)
    with pytest.raises(ValueError, match="contradicts the event log"):
        engine.decide_run(State(state.root), run_id, "approve")
    with pytest.raises(ValueError, match="contradicts the event log"):
        engine.set_checkpoint(
            State(state.root),
            run_id,
            "final_accept",
            mode="auto",
            options=engine.CheckpointOptions(expected_decision_id=pending["pending_decision"]["decision_id"]),
        )
    current = engine.inspect_run(state, run_id)
    assert current["pending_decision"] == pending["pending_decision"] and not current["decision_history"]
    assert engine.read_run_events(state, run_id)["events"] == journal
    assert engine.decide_run(state, run_id, "abort")["status"] == "aborted"


def test_adjudication_conflicts_precede_ledger_binding(review):
    client = pytest.importorskip("fastapi.testclient")
    from ergora.interfaces.http.web import create_app

    state, start, _ = review
    initial = start(review_tier="small", replies={"root/correctness-and-tests": "bad"})
    run_id = initial["run_id"]
    decision_id = initial["pending_decision"]["decision_id"]
    queued = engine.decide_run(state, run_id, "retry", engine.DecisionOptions(auto_advance=False))
    assert queued["pending_decision"] is queued["acceptance_report"] is None
    items = [{"finding_id": "a" * 64, "disposition": "dismissed", "reason": "Checked caller", "evidence_ref": "src/a.py:2"}]
    with client.TestClient(create_app(state.root), base_url="http://127.0.0.1", headers={"X-Ergora-Request": "1"}) as http:
        for expected, message in ((decision_id, "Conflicting request"), (None, "no pending human decision")):
            options = engine.DecisionOptions(expected_decision_id=expected, finding_adjudications=items)
            with pytest.raises(engine.AutopilotConflictError, match=message):
                engine.decide_run(state, run_id, "approve", options)
            # HTTP always requires an ID. An unknown ID also reaches the no-pending-card branch.
            body = {"action": "approve", "decision_id": expected or "unknown", "finding_adjudications": items}
            response = http.post(f"/api/autopilot/runs/{run_id}/decide", json=body)
            assert response.status_code == 409 and message in response.json()["error"]
    assert engine.inspect_run(state, run_id) == queued


def test_review_retry_never_relies_on_process_local_runner_results(review):
    state, start, _ = review
    path = "root/correctness-and-tests"

    def runner(request):
        reply = "bad" if request["leaf"]["path"] == path else '{"findings":[],"evidence":[],"limitations":[]}'
        return {"status": "succeeded", "result": {"decision": "approve", "summary": "Checked", "artifacts": {"response": reply}}}

    synthetic = start(review_tier="small", max_rounds=2, leaf_runner=runner)
    run_id = synthetic["run_id"]
    assert synthetic["pending_decision"]["options"] == ["revise", "abort"]
    assert engine.summarize_review_outcome(synthetic)["review_outcome"] == "contract_gap"
    opts = engine.DecisionOptions(leaf_runner=runner)
    with pytest.raises(ValueError, match="retry"):
        engine.decide_run(state, run_id, "retry", opts)
    assert engine.inspect_run(state, run_id) == synthetic
    forged = mutate_run(state, run_id, lambda saved: saved["pending_decision"]["options"].append("retry"))
    with pytest.raises(ValueError, match="native runner"):
        engine.decide_run(state, run_id, "retry", opts)
    assert engine.inspect_run(state, run_id) == forged

    native = start(review_tier="small", replies={path: "bad"})
    run_id = native["run_id"]
    with pytest.raises(ValueError, match="native runner"):
        engine.decide_run(state, run_id, "retry", opts)
    assert engine.inspect_run(state, run_id) == native
    queued = engine.decide_run(state, run_id, "retry", engine.DecisionOptions(auto_advance=False))
    with pytest.raises(ValueError, match="native runner"):
        engine.advance_run(state, run_id, leaf_runner=runner)
    assert engine.inspect_run(state, run_id) == queued


def test_review_retry_committed_between_resume_and_round_open_never_calls_custom_runner(review, monkeypatch):
    state, start, _ = review
    broken = start(review_tier="small", replies={"root/correctness-and-tests": "bad"})
    run_id = broken["run_id"]
    options = engine.DecisionOptions(expected_decision_id=broken["pending_decision"]["decision_id"], auto_advance=False)
    lock = _store.state_lock
    queued, calls = [], []

    def commit_before_round_lock(directory):
        # The driver verified the paused snapshot. A second client may decide while it holds the advance lock.
        monkeypatch.setattr(_store, "state_lock", lock)
        queued.append(engine.decide_run(State(state.root), run_id, "retry", options))
        return lock(directory)

    def runner(request):
        calls.append(request["leaf"]["path"])
        return {"status": "succeeded", "result": {"decision": "approve", "summary": "Checked",
                "artifacts": {"response": '{"findings":[],"evidence":[],"limitations":[]}'}}}

    monkeypatch.setattr(_store, "state_lock", commit_before_round_lock)
    with pytest.raises(ValueError, match="native runner"):
        engine.advance_run(state, run_id, leaf_runner=runner)
    assert not calls and queued == [engine.inspect_run(state, run_id)]
    assert queued[0]["fencing_epoch"] == broken["fencing_epoch"] + 1
    assert engine.advance_run(State(state.root), run_id)["status"] == "completed"


def _interrupt_review_replacement(state, run_id, path, monkeypatch):
    def lose_driver(ctx, run, ticket, outcome, elapsed):
        assert ticket.leaf["path"] == path and outcome.status == "succeeded" and outcome.verdict == "approve"
        raise RuntimeError("Lost driver after native result")

    with monkeypatch.context() as patch:
        patch.setattr(_scheduler, "commit_single_leaf_in_batch_locked", lose_driver)
        with pytest.raises(RuntimeError, match="Lost driver after native result"):
            engine.advance_run(state, run_id)
    saved = engine.inspect_run(State(state.root), run_id)
    node = saved["node_states"][path]
    assert node["status"] == "dispatched" and node["last_run_id"] == saved["in_flight"]["agent_run_id"]
    return node["last_run_id"]


def test_review_retry_reconciled_completion_survives_interruption_at_publication(review, invocations, monkeypatch):
    state, start, _ = review
    path = "root/correctness-and-tests"
    broken = start(review_tier="small", replies={path: "bad"})
    run_id = broken["run_id"]
    engine.decide_run(state, run_id, "retry", engine.DecisionOptions(auto_advance=False))
    attempt = _interrupt_review_replacement(state, run_id, path, monkeypatch)
    dispatched = engine.inspect_run(state, run_id)
    before = engine.read_run_events(state, run_id)["events"]
    insert = _events.insert

    def interrupt_insert(db, run_id, name, details, **kwargs):
        event = insert(db, run_id, name, details, **kwargs)
        if name == "leaf_completed" and details.get("reconciled"):
            raise RuntimeError("Interrupted before commit")
        return event

    with monkeypatch.context() as patch:
        patch.setattr(_events, "insert", interrupt_insert)
        with pytest.raises(RuntimeError, match="Interrupted before commit"):
            engine.advance_run(State(state.root), run_id)
    assert engine.inspect_run(state, run_id) == dispatched
    assert engine.read_run_events(state, run_id)["events"] == before

    def interrupt_publication(event):
        if event["event"] == "leaf_completed" and event["details"].get("reconciled"):
            raise SystemExit("Interrupted after reconciled completion")

    with pytest.raises(SystemExit, match="Interrupted after reconciled completion"):
        engine.advance_run(State(state.root), run_id, on_event=interrupt_publication)
    saved = engine.inspect_run(State(state.root), run_id)
    node = saved["node_states"][path]
    assert node["status"] == "completed" and node["last_run_id"] == attempt
    assert saved["fencing_epoch"] == dispatched["fencing_epoch"] + 1
    assert saved["in_flight"] is None and not saved["in_flight_leaves"]
    done = engine.advance_run(State(state.root), run_id)
    assert done["status"] == "completed" and done["acceptance_report"]["all_reviews_approved"]
    assert done["execution_elapsed_seconds"] == round(broken["execution_elapsed_seconds"] + node["elapsed_seconds"], 4)
    journal = engine.read_run_events(state, run_id)["events"]
    assert [item["event"] for item in journal if item["details"].get("agent_run_id") == attempt] == [
        "leaf_dispatched", "leaf_completed",
    ]
    assert invocations.count(path) == 2 and len(invocations) == 3
    assert observer_input.read_incident_projection(state, run_id)["completeness"] == "verified"


@pytest.mark.parametrize("cut", [
    "needs_reconciliation", "live", "after_verification", "stop_after_verification",
    "project_revision_after_verification", "journal_after_verification",
])
def test_auto_accept_rechecks_discarded_review_before_settlement(review, invocations, monkeypatch, cut):
    state, start, _ = review
    path = "root/correctness-and-tests"
    broken = start(review_tier="small", auto_accept=True, replies={path: "bad"})
    run_id = broken["run_id"]
    discarded = broken["node_states"][path]["last_run_id"]
    original = state.root / "runs" / discarded / "result.json"
    intact = original.read_bytes()
    engine.decide_run(state, run_id, "retry", engine.DecisionOptions(auto_advance=False))
    if cut == "needs_reconciliation":
        attempt = _interrupt_review_replacement(state, run_id, path, monkeypatch)
        replacement = state.root / "runs" / attempt / "result.json"
        approval = replacement.read_bytes()
        replacement.unlink()
        paused = engine.advance_run(State(state.root), run_id)
        assert paused["status"] == "needs_reconciliation" and paused["reconciliation"]["agent_run_id"] == attempt
        original.write_bytes(intact + b" ")
        replacement.write_bytes(approval)

    def damage_at_completion(event):
        if cut == "live" and event["event"] == "leaf_completed":
            original.write_bytes(intact + b" ")

    def set_evidence(*, damaged):
        if cut == "journal_after_verification":
            # Replace only the previous attempt ID, preserving even the stored byte length.
            other = "0" * len(discarded)
            before, after = (discarded, other) if damaged else (other, discarded)
            with state.transaction() as db:
                db.execute("UPDATE autopilot_events SET document=replace(document, ?, ?) "
                           "WHERE run_id=? AND event='review_contract_retried'", (before, after, run_id))
        elif cut == "project_revision_after_verification":
            revision = broken["project_revision"] + int(damaged)
            with state.transaction() as db:
                db.execute("UPDATE agent_runs SET document=json_set(document, '$.project_revision', ?) WHERE project=? AND id=?",
                           (revision, broken["project"], discarded))
        else:
            original.write_bytes(intact + b" " if damaged else intact)

    if cut.endswith("after_verification"):
        verify = _receipts.verify_decision_receipts

        def change_before_relock(directory, snapshot, **kwargs):
            result = verify(directory, snapshot, **kwargs)
            if snapshot["node_states"][path]["status"] == "completed":
                monkeypatch.setattr(_receipts, "verify_decision_receipts", verify)
                set_evidence(damaged=True)
                if cut == "stop_after_verification":
                    engine.stop_run(State(state.root), run_id, reason="Stop before acceptance")
            return result

        monkeypatch.setattr(_receipts, "verify_decision_receipts", change_before_relock)

    if cut == "stop_after_verification":
        stopped = engine.advance_run(State(state.root), run_id)
        assert stopped["status"] == "stopped" and stopped["stop_reason"] == "Stop before acceptance"
    else:
        message = {"project_revision_after_verification": "project revision",
                   "journal_after_verification": "contradicts the event log"}.get(cut, "receipt SHA-256 mismatch")
        with pytest.raises(ValueError, match=message):
            engine.advance_run(State(state.root), run_id, on_event=damage_at_completion)
    saved = engine.inspect_run(state, run_id)
    assert saved["acceptance_report"] is None
    assert saved["node_states"][path]["status"] == "completed"
    assert not any(event["event"] == "run_completed" for event in engine.read_run_events(state, run_id)["events"])
    if cut != "stop_after_verification":
        assert saved["status"] == "running"
        set_evidence(damaged=False)
        done = engine.advance_run(State(state.root), run_id)
        assert done["status"] == "completed" and done["acceptance_report"]["all_reviews_approved"]
    assert invocations.count(path) == 2 and len(invocations) == 3


def test_stopping_before_review_redispatch_still_accounts_for_the_original(review, invocations):
    state, start, _ = review
    path = "root/correctness-and-tests"
    broken = start(review_tier="small", replies={path: "bad"})
    run_id = broken["run_id"]
    original = broken["node_states"][path]["last_run_id"]
    engine.decide_run(state, run_id, "retry", engine.DecisionOptions(auto_advance=False))
    for status in ("running", "stopped"):
        if status == "stopped":
            engine.stop_run(state, run_id)
        view = observer_input.read_incident_projection(state, run_id)
        assert view["status"] == status and view["completeness"] == "verified"
        assert len(view["attempts"]) == len(invocations) == 2
        assert [row["attempt"] for row in view["attempts"] if row["status"] == "review_contract_gap"] == [original]
        result = state.root / "runs" / original / "result.json"
        saved = result.read_bytes()
        result.write_bytes(saved + b" ")
        assert observer_input.read_incident_projection(state, run_id)["completeness"] == "incomplete"
        result.write_bytes(saved)


def _failed_codex_turn(request, invocations, message):
    invocations.append(request.prompt.split("Target Leaf: ", 1)[1].split()[0])
    error = json.dumps({"type": "turn.failed", "error": {"message": message}})
    return [sys.executable, "-c", "import sys;sys.stdin.read();print(sys.argv[1]);sys.exit(1)", error], request.prompt


@pytest.mark.parametrize(("reopen", "kind", "action"), [
    ("quota_retry_approved", "provider_quota_exhausted", "retry"),
    ("budget_extended", "budget_exhausted", "extend"),
    ("transport_retry", "node_checkpoint", "approve"),
])
def test_failed_replacement_then_retry_failed_drops_old_review_context(review, invocations, monkeypatch, reopen, kind, action):
    state, start, calls = review
    path = "root/correctness-and-tests"
    broken = start(review_tier="small", wall_seconds=60, replies={(path, "attempt", 1): "bad"})
    run_id = broken["run_id"]
    with monkeypatch.context() as patch:
        patch.setattr(CodexBackend, "command", lambda self, req: _failed_codex_turn(req, invocations, "Backend error"))
        failed = engine.decide_run(state, run_id, "retry")
    assert failed["status"] == "failed" and failed["node_states"][path]["status"] == "failed"
    assert engine.is_run_retry_eligible(state, failed)
    tick = 1000.0

    def after_commit(event):
        nonlocal tick
        if event["event"] == "leaf_dispatched" and kind == "budget_exhausted":
            tick += 61  # Expire the wall grant between reservation and launch.
        if event["event"] == "transport_retry":
            # Pause the automatic retry before redispatch so the next client must verify the pending state.
            engine.set_checkpoint(state, run_id, path, mode="human", options=engine.CheckpointOptions(when="before"))

    with monkeypatch.context() as patch:
        error = "SSE EOF" if reopen == "transport_retry" else "You've hit your usage limit. Try again later."
        patch.setattr(CodexBackend, "command", lambda self, req: _failed_codex_turn(req, invocations, error))
        paused = engine.retry_failed_run(State(state.root), run_id, clock=lambda: tick, on_event=after_commit)
    assert paused["status"] == "awaiting_decision" and paused["pending_decision"]["kind"] == kind
    options = engine.DecisionOptions(auto_advance=False, wall_seconds=180 if action == "extend" else None)
    queued = engine.decide_run(State(state.root), run_id, action, options)
    assert queued["status"] == "running" and not queued["node_states"][path].get("retry_context")
    names = [event["event"] for event in engine.read_run_events(state, run_id)["events"]]
    assert names.index("review_contract_retried") < names.index("leaf_failed") < names.index("failed_leaves_retried") < names.index(reopen)
    done = engine.advance_run(State(state.root), run_id, clock=lambda: tick)
    assert done["status"] == "completed" and done["node_states"][path]["attempts"] == 4
    assert broken["node_states"][path]["last_run_id"] not in calls[path]
    view = observer_input.read_incident_projection(state, run_id)
    assert view["completeness"] == "verified" and len(view["attempts"]) == 5


def test_review_retry_keeps_diagnostic_and_deadline_across_transport_failure(review, invocations, monkeypatch):
    state, start, calls = review
    path = "root/correctness-and-tests"
    broken = start(review_tier="small", replies={path: "bad"})
    run_id = broken["run_id"]
    native = CodexBackend.command

    def drop_once(self, request):
        monkeypatch.setattr(CodexBackend, "command", native)
        return _failed_codex_turn(request, invocations, "SSE EOF")

    monkeypatch.setattr(CodexBackend, "command", drop_once)
    done = engine.decide_run(state, run_id, "retry")
    assert done["status"] == "completed" and invocations.count(path) == 3
    assert broken["node_states"][path]["last_run_id"] in calls[path]
    events = engine.read_run_events(state, run_id)["events"]
    grants = [row["details"]["timeout_grant"] for row in events
              if row["event"] == "leaf_dispatched" and row["details"]["node"] == path]
    assert grants[1] == grants[2]
    view = observer_input.read_incident_projection(state, run_id)
    assert view["completeness"] == "verified" and len(view["attempts"]) == 4


@pytest.mark.parametrize("quota_first", [False, True])
def test_review_retry_verifies_backend_at_each_dispatch_across_a_quota_switch(review, invocations, monkeypatch, quota_first):
    state, start, calls = review
    path = "root/correctness-and-tests"
    config = {**REVIEW_CONFIG, "budget": {**REVIEW_CONFIG.get("budget", {}), "max_concurrency": 1}}

    def quota(self, request):
        return _failed_codex_turn(request, invocations, "You've hit your usage limit. Try again later.")

    native = CodexBackend.command
    if quota_first:
        monkeypatch.setattr(CodexBackend, "command", quota)
    first = start(review_tier="small", config=config, replies={path: "bad"})
    run_id = first["run_id"]
    monkeypatch.setattr(CodexBackend, "command", quota)
    paused = first if quota_first else engine.decide_run(state, run_id, "retry")
    monkeypatch.setattr(CodexBackend, "command", native)
    pending = paused["pending_decision"]
    assert pending["kind"] == "provider_quota_exhausted" and pending["node"] == path
    decision = engine.DecisionOptions(expected_decision_id=pending["decision_id"], note="Switch due to quota",
                                      fallback_backend="antigravity-cli", fallback_model="gemini-4-neon-xhigh")
    switched = engine.decide_run(State(state.root), run_id, "retry", decision)
    broken = switched if quota_first else first
    assert "retry" in broken["pending_decision"]["options"]
    original = broken["node_states"][path]["last_run_id"]
    done = engine.decide_run(State(state.root), run_id, "retry") if quota_first else switched
    assert done["status"] == "completed" and original in calls[path]
    assert len(invocations) == 4 and invocations.count(path) == 3
    route, = [item for item in done["acceptance_report"]["review_provenance"] if item["node"] == path]
    assert route["substituted"] and route["fallback_decision_id"] == pending["decision_id"]
    assert route["declared_backend"] == "codex" and route["effective_backend"] == "antigravity-cli"
    rounds, decisions = engine.verified_review_history(state, done)
    assert not decisions and {row["run_id"] for row in rounds[0]["reviews"]} == {
        node["last_run_id"] for node in done["node_states"].values()
    }
    view = observer_input.read_incident_projection(state, run_id)
    assert view["completeness"] == "verified" and len(view["attempts"]) == 4
    assert [row["attempt"] for row in view["attempts"] if row["status"] == "review_contract_gap"] == [original]
    if quota_first:
        events = engine.read_run_events(state, run_id)["events"]
        record = next(e for e in events if e["event"] == "decision_recorded" and e["decision_id"] == pending["decision_id"])
        dispatch = next(e for e in events if e["event"] == "leaf_dispatched" and e["details"]["agent_run_id"] == original)
        record["seq"], dispatch["seq"] = dispatch["seq"], record["seq"]
        replace_events(state.root / "autopilot" / "runs" / run_id, events)
        with pytest.raises(ValueError, match="contradicts the event log"):
            engine.verified_review_history(state, done)
    else:
        done["leaf_backend_overrides"][path]["model"] = "unapproved"
        with pytest.raises(ValueError, match="differs from committed operator fallback"):
            engine.verified_review_history(state, done)


@pytest.mark.parametrize("fault", ["unrecorded", "misbound", "omitted"])
def test_review_retry_restart_refuses_a_damaged_decision_plan(review, invocations, fault):
    state, start, _ = review
    path = "root/correctness"
    broken = start(review_tier="full", replies={path: "bad"})
    run_id = broken["run_id"]
    engine.decide_run(state, run_id, "retry", engine.DecisionOptions(auto_advance=False))

    def corrupt(saved):
        history = saved["decision_history"]
        details = history[-1]["planned_events"][0]["details"]
        if fault == "unrecorded":
            history.clear()
        elif fault == "misbound":
            details["previous_attempts"][path] = broken["node_states"]["root/architecture"]["last_run_id"]
        else:
            details["reopened_leaves"].clear()

    mutate_run(state, run_id, corrupt)
    with pytest.raises(ValueError, match="review contract retry attempts|contradicts the event log"):
        engine.advance_run(State(state.root), run_id)
    assert sorted(invocations) == sorted(tiering.FULL_LEAVES)


@pytest.mark.parametrize("fault", [
    "missing", "misbound", "diagnostic", "extra", "swapped", "original", "preserved", "attempts",
])
def test_review_retry_replay_binds_the_reopened_set_and_context(review, invocations, fault):
    state, start, _ = review
    target, sibling = "root/correctness", "root/architecture"
    broken = start(review_tier="full", replies={target: "bad"})
    run_id = broken["run_id"]
    decision_id = broken["pending_decision"]["decision_id"]
    engine.decide_run(state, run_id, "retry", engine.DecisionOptions(expected_decision_id=decision_id, auto_advance=False))

    def corrupt(saved):
        nodes = saved["node_states"]
        if fault == "missing":
            nodes[target].pop("retry_context")
        elif fault == "misbound":
            nodes[target]["retry_context"]["previous_run_id"] = nodes[sibling]["last_run_id"]
        elif fault == "diagnostic":
            nodes[target]["retry_context"]["failure_diagnostic"].clear()
        elif fault == "attempts":
            nodes[target]["attempts"] = 0
        elif fault in {"extra", "swapped"}:
            _admission.reset_node_outcome(nodes[sibling])
            if fault == "swapped":
                nodes[target] = broken["node_states"][target]
        else:
            path = target if fault == "original" else sibling
            result = state.root / "runs" / broken["node_states"][path]["last_run_id"] / "result.json"
            result.write_bytes(result.read_bytes() + b" ")

    mutate_run(state, run_id, corrupt)
    fresh = State(state.root)
    before = engine.inspect_run(fresh, run_id)
    message = "Review retry|receipt SHA-256 mismatch"
    for resume in (False, True):
        with pytest.raises(ValueError, match=message):
            engine.decide_run(fresh, run_id, "retry", engine.DecisionOptions(expected_decision_id=decision_id, auto_advance=resume))
    with pytest.raises(ValueError, match=message):
        engine.advance_run(fresh, run_id)
    assert engine.inspect_run(fresh, run_id) == before
    assert sorted(invocations) == sorted(tiering.FULL_LEAVES)


def _rollback_review_config(state, tmp_path):
    root = workflows.install_preset(state, "dev-loop")["root"]
    writer = workflows.get(state, root["id"], root["version"])["definition"]["nodes"][0]
    variants = workflows.install_preset(state, "engineering-review")["workflows"]
    reviews = workflow_support.child("reviews", next(ref for ref in variants if ref["id"] == tiering.COMPACT_WORKFLOW_ID))
    reviews["depends_on"] = [writer["id"]]
    workflow = workflow_support.definition("rollback-review", [writer, reviews])
    workflow["permissions"] = writer["permissions"]
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "rollback-review", workflow))
    return {**native_development_config(tmp_path / "source"), "project": REVIEW_CONFIG["project"], "workflow": workflow["id"]}


@pytest.mark.parametrize("action", ["approve", "abort", "reset_first", "revise", "rollback"])
def test_review_retry_checkpoint_between_replacements_binds_the_first_result(review, invocations, action, tmp_path, request):
    state, start, _ = review
    first, second = "root/architecture", "root/correctness"
    options = {"review_tier": "full"}
    if action == "rollback":
        pytest.importorskip("mcp")
        request.getfixturevalue("landlocked_task_mcp")
        first, second = "root/reviews/structure-and-quality", "root/reviews/correctness-and-tests"
        options = {"config": _rollback_review_config(state, tmp_path), "mode": "task-mcp", "with_packet": False}
    broken = start(**options, max_rounds=2, max_concurrency=1,
                   replies={first: "bad", second: "bad", (first, 2): [], (second, 2): []})
    run_id = broken["run_id"]
    initial = len(broken["leaves"])
    engine.decide_run(state, run_id, "retry", engine.DecisionOptions(auto_advance=False))
    target, phase = (first, "after") if action in {"revise", "rollback"} else (second, "before")
    engine.set_checkpoint(state, run_id, target, mode="human", options=engine.CheckpointOptions(when=phase))
    paused = engine.advance_run(State(state.root), run_id)
    assert paused["pending_decision"]["node"] == target and invocations[initial:] == [first]
    originals = {node["last_run_id"] for node in broken["node_states"].values()}
    replaced = {broken["node_states"][path]["last_run_id"] for path in (first, second)}

    def check_attempts(status, extra=()):
        view = observer_input.read_incident_projection(State(state.root), run_id)
        assert view["status"] == status and view["completeness"] == "verified"
        assert len(view["attempts"]) == len(invocations) == initial + 1 + len(extra)
        assert {item["attempt"] for item in view["attempts"]} == originals | {paused["node_states"][first]["last_run_id"], *extra}
        gaps = [item for item in view["attempts"] if item["status"] == "review_contract_gap"]
        assert {item["attempt"] for item in gaps} == replaced
        assert all(item["verified"] and item["elapsed_seconds"] >= 0 for item in gaps)

    check_attempts("awaiting_decision")
    if action == "abort":
        engine.decide_run(state, run_id, "abort")
        check_attempts("aborted")
    elif action in {"revise", "rollback"}:
        decision = engine.DecisionOptions(note="Recheck the first review", to_round=1 if action == "rollback" else None)
        revised = engine.decide_run(State(state.root), run_id, action, decision)
        assert revised["round"] == 2 and revised["pending_decision"]["node"] == first
        archive, = revised["round_history"]
        assert archive["partial"] and archive["node_states"][second]["status"] == "pending"

        def new_attempts(run):
            return [node["last_run_id"] for node in run["node_states"].values() if node.get("completed_round") == 2]

        def corrupt_wait():
            journal = engine.read_run_events(state, run_id)["events"]
            changed = deepcopy(journal)
            wait, = [item for item in changed if item["event"] == "checkpoint_waiting"
                     and item["details"]["decision_id"] == paused["pending_decision"]["decision_id"]]
            wait["details"]["node"] = second
            replace_events(_store.run_dir(state, run_id), changed)
            return journal

        check_attempts("awaiting_decision", new_attempts(revised))
        intact = corrupt_wait()
        message = "Missing terminal dispatch after retry"
        with pytest.raises(ValueError, match=message):
            engine.decide_run(state, run_id, "approve")
        assert engine.inspect_run(state, run_id)["pending_decision"] == revised["pending_decision"]
        replace_events(_store.run_dir(state, run_id), intact)
        done = engine.decide_run(State(state.root), run_id, "approve")
        assert done["status"] == "completed"
        assert invocations[initial:] == [first, *(invocations[:initial] if action == "rollback" else [first, second])]
        check_attempts("completed", new_attempts(done))
        listed = _verified_handoff(state, run_id)
        corrupt_wait()
        with pytest.raises(ValueError, match=message):
            observer_input.read_incident_projection(state, run_id)
        with pytest.raises(ValueError, match=message):
            if action == "revise":
                engine.verified_review_history(state, done)
            else:
                # The workspace writer has no review ledger. Replay its decision history directly.
                _receipts.verify_decision_receipts(_store.run_dir(state, run_id), done)
        _assert_handoff_rejected(state, listed, message)
    elif action == "reset_first":
        mutate_run(state, run_id, lambda saved: _admission.reset_node_outcome(saved["node_states"][first]))
        with pytest.raises(ValueError, match="latest completed attempt"):
            engine.decide_run(state, run_id, "approve")
        assert invocations[4:] == [first]
        assert engine.inspect_run(state, run_id)["pending_decision"] == paused["pending_decision"]
    else:
        done = engine.decide_run(State(state.root), run_id, "approve")
        assert done["status"] == "completed" and invocations[4:] == [first, second]
        assert observer_input.read_incident_projection(state, run_id)["completeness"] == "verified"


def test_repeated_contract_retry_keeps_dissent_and_archived_attempts(review, invocations):
    state, start, _ = review
    path = "root/correctness"
    initial = start(review_tier="full", max_rounds=2, replies={
        path: "bad", (path, "retry", 2): None, (path, "retry", 3): [_finding("correctness")], (path, 2): [],
    })
    run_id = initial["run_id"]
    first = engine.DecisionOptions(expected_decision_id=initial["pending_decision"]["decision_id"])
    repeated = engine.decide_run(state, run_id, "retry", first)
    assert repeated["pending_decision"]["decision_id"] != first.expected_decision_id
    assert "retry" in repeated["pending_decision"]["options"]
    assert engine.decide_run(State(state.root), run_id, "retry", first) == repeated
    decision = engine.DecisionOptions(expected_decision_id=repeated["pending_decision"]["decision_id"])
    dissent = engine.decide_run(State(state.root), run_id, "retry", decision)
    assert dissent["round"] == 1 and dissent["status"] == "awaiting_acceptance"
    assert "retry" not in dissent["pending_decision"]["options"]
    assert engine.summarize_review_outcome(dissent)["unresolved_blockers"] == 1
    for leaf, node in dissent["node_states"].items():
        if leaf != path:
            assert node == initial["node_states"][leaf]
    rejected, = [row for row in engine.verified_review_history(state, dissent)[0][0]["reviews"] if row["findings"]]
    assert rejected["run_id"] == dissent["node_states"][path]["last_run_id"]
    replaced = {item["node_states"][path]["last_run_id"] for item in (initial, repeated)}
    assert len(replaced) == 2 and invocations.count(path) == 3

    def verify_attempts():
        projection = observer_input.read_incident_projection(state, run_id)
        assert projection["completeness"] == "verified" and len(projection["attempts"]) == len(invocations)
        assert {row["attempt"] for row in projection["attempts"] if row["status"] == "review_contract_gap"} == replaced

    verify_attempts()
    revised = engine.decide_run(state, run_id, "revise", engine.DecisionOptions(note="Check the size guard in the caller"))
    assert revised["status"] == "completed" and revised["round"] == 2
    verify_attempts()


def test_review_retry_preserves_indexed_skill_read_only_by_the_replaced_attempt(review, tmp_path, source_task_mcp, monkeypatch):
    pytest.importorskip("mcp")
    state, start, _ = review
    path = "root/architecture"
    source = tmp_path / "seen"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: seen\ndescription: Demo\napplies_to: {leaves: [architecture]}\n---\nRead",
    )
    digest = skills.import_bundle(state, REVIEW_CONFIG["project"], source)["digest"]
    config = {**REVIEW_CONFIG, "routing": {"node_overrides": {path: {"mode": "task-mcp"}}}}
    original = AntigravityBackend.command

    def read_once(self, request):
        argv, stdin = original(self, request)
        if f"Target Leaf: {path} " in request.prompt and "review_contract_gap" not in request.prompt:
            argv[4] = json.dumps([*json.loads(argv[4]), {"path": f"definitions/shared-skills/seen/{digest}/SKILL.md"}])
        return argv, stdin

    monkeypatch.setattr(AntigravityBackend, "command", read_once)
    broken = start(review_tier="full", config=config, replies={path: "bad"})
    run_id = broken["run_id"]
    assert observer_input.read_incident_projection(state, run_id)["skill_digests"][path]["seen"] == digest
    assert engine.decide_run(state, run_id, "retry")["status"] == "completed"
    projection = observer_input.read_incident_projection(state, run_id)
    assert projection["completeness"] == "verified"
    assert projection["skill_digests"][path]["seen"] == digest
    assert "seen" not in projection["indexed_skills_unread"].get(path, {})
    listed = _verified_handoff(state, run_id)
    attempt = broken["node_states"][path]["last_run_id"]
    scope = state.root / "runs" / f"{attempt}.scope.json"
    scope.write_bytes(scope.read_bytes() + b" ")
    _assert_handoff_rejected(state, listed, "scope|receipt|digest")


def test_contract_retry_of_retained_gap_counts_the_archived_attempt_once(review, invocations):
    state, start, _ = review
    path = "root/correctness"
    config = {**REVIEW_CONFIG, "loop": {"revise_from": "root/architecture"}}
    initial = start(config=config, review_tier="full", max_rounds=1, replies={path: "bad"})
    run_id = initial["run_id"]
    extension = engine.DecisionOptions(note="Recheck the module boundary", max_rounds=2)
    second = engine.decide_run(state, run_id, "extend", extension)
    assert second["round"] == 2 and second["pending_decision"]["kind"] == "final_acceptance"
    assert second["node_states"][path] == initial["node_states"][path]
    assert "retry" in second["pending_decision"]["options"]
    accepted = engine.decide_run(state, run_id, "retry")
    assert accepted["status"] == "completed" and len(invocations) == 6
    original = initial["node_states"][path]["last_run_id"]
    assert original != accepted["node_states"][path]["last_run_id"]
    observed = observer_input.read_incident_projection(state, run_id)
    assert observed["completeness"] == "verified" and len(observed["attempts"]) == len(invocations)
    assert [row["round"] for row in observed["attempts"] if row["attempt"] == original] == [1]
    listed = _verified_handoff(state, run_id)
    assert engine.verified_review_history(state, accepted)[0]
    snapshot = accepted["admission"]["coverage"]["root_digest"]
    assert observer_input.read(state, accepted["project"], run_id, snapshot)["run"] == run_id
    journal = engine.read_run_events(state, run_id)["events"]
    for field, value in (("output_sha256", "0" * 64), ("input_digest", "0" * 64), ("verdict", "request-changes"), ("round", 0)):
        changed = deepcopy(journal)
        pair = {item["event"]: item["details"] for item in changed if item["details"].get("agent_run_id") == original}
        pair["leaf_completed"][field] = value
        if field in {"input_digest", "round"}:
            pair["leaf_dispatched"][field] = value  # Keep the pair internally consistent.
        replace_events(_store.run_dir(state, run_id), changed)
        with pytest.raises(ValueError, match="completed attempt"):
            engine.verified_review_history(state, accepted)
        if field == "verdict":
            with pytest.raises(ValueError, match="Completion event differs"):
                observer_input.read(state, accepted["project"], run_id, snapshot)
        _assert_handoff_rejected(state, listed, "completed attempt")


def test_contract_retry_requires_after_approval_for_the_new_attempt(review):
    state, start, _ = review
    path = tiering.TRIAGE_LEAF
    config = {**REVIEW_CONFIG, "checkpoints": {path: {"mode": "human", "when": "after"}}}
    first = start(config=config, review_tier="full", triage_prepass="on", replies={path: "bad"})
    assert first["pending_decision"]["phase"] == "after"
    run_id = first["run_id"]
    broken = engine.decide_run(state, run_id, "approve")
    assert broken["pending_decision"]["kind"] == "final_acceptance"
    retried = engine.decide_run(state, run_id, "retry")
    assert retried["pending_decision"]["phase"] == "after"
    assert retried["pending_decision"]["decision_id"] != first["pending_decision"]["decision_id"]
    assert retried["node_states"][path]["last_run_id"] != first["node_states"][path]["last_run_id"]
    done = engine.decide_run(state, run_id, "approve")
    assert done["status"] == "completed" and done["round"] == 1
    assert observer_input.read_incident_projection(state, run_id)["completeness"] == "verified"


def test_scope_counts_header_like_changes_inside_hunks():
    packet = _packet(1, ["schema.sql", "table.sql"])
    packet["source"]["diff"] = ("--- a/schema.sql\n+++ b/schema.sql\n@@ -1,399 +0,0 @@\n" + "--- old comment\n" * 399
                                + "diff --git a/table.sql b/table.sql\n--- a/table.sql\n+++ b/table.sql\n@@ -0,0 +1 @@\n+++ code\n")
    scope = tiering.analyze_packet_scope(packet)
    assert (scope["removed_lines"], scope["added_lines"]) == (399, 1)
    assert tiering.select_review_plan(packet)[0]["tier"] == "full"


@pytest.mark.parametrize("path", [
    ".github/workflows/test_build.yml", "tests/pyproject.toml", ".gitlab-ci/test_runner.py",
    "tests/conftest.py", "ci/test_deploy.sh", "tests/Dockerfile.test", "tests/Makefile", "tests/package.json",
    "tests/Cargo.toml", "tests/setup.py", "tests/tox.ini", ".github/actions/README.md",
    "tests/build.rs", "tests/config.py", "docs/ci.py", "tests/test_ci.py",
])
def test_configuration_and_ci_never_narrow_automatic_review(path):
    packet = _packet(3, [path])
    assert tiering.analyze_packet_scope(packet)["test_files"] == 0
    assert tiering.select_review_plan(packet)[0]["workflow_id"] == tiering.FULL_WORKFLOW_ID


@pytest.mark.parametrize("path", [".github/workflows/test_build.yml", "tests/pyproject.toml"])
def test_configuration_remediation_requires_all_axes(review, path):
    _, start, calls = review
    first = start(review_tier="full")
    second = start(first["run_id"], edit=path, re_review_mode="targeted")
    assert second["status"] == "completed" and set(calls) == tiering.FULL_LEAVES
    assert "carried_review_axes" not in second["admission"]


@pytest.mark.parametrize("severity", ["P0", "P1"])
def test_triage_must_assign_specialist_in_every_interpreter(severity):
    run = {"workflow": {"id": tiering.TRIAGED_WORKFLOW_ID, "preset": "engineering-review",
                        "response_contract": "engineering-review-v1"},
           "leaves": [{"path": tiering.TRIAGE_LEAF, "role": "reviewer", "response_contract": "engineering-review-v1"}]}
    row = {**_finding("triage"), "severity": severity}
    response = json.dumps({"findings": [row], "evidence": [], "limitations": []})
    assert findings.interpret_leaf(run, tiering.TRIAGE_LEAF, response, "request-changes") == ([row], True)


def test_owner_triage_rejection_can_be_accepted_and_replayed(review):
    state, start, calls = review
    first = start(review_tier="full", triage_prepass="on", replies={"root/triage": [_finding("architecture")]},
                  owner_receipts=True, auto_accept=False)
    assert "owner_clock" in first and list(calls) == [tiering.TRIAGE_LEAF]
    decision = engine.DecisionOptions(expected_decision_id=first["pending_decision"]["decision_id"])
    accepted = engine.decide_run(state, first["run_id"], "approve", decision)
    assert accepted["status"] == "completed"
    exported = handoff.export_execution_handoff(state, first["run_id"], kind="development-work")
    replay = handoff.inspect_handoff(state, first["run_id"], exported["handoff_id"])
    assert [item["node"] for item in replay["leaf_receipts"]] == [tiering.TRIAGE_LEAF]

    def break_reservation(saved):
        reservation, = [step for step in saved["owner_history"] if step["change"] == "reservation"]
        reservation["original"]["attempts"][0]["input_digest"] = "0" * 64

    mutate_run(state, first["run_id"], break_reservation)
    with pytest.raises(ValueError, match="outside its original reservation"):
        handoff.export_execution_handoff(state, first["run_id"], kind="development-work")


@pytest.mark.parametrize("owner", [False, True])
def test_revise_after_triage_clears_the_stop_reason(review, owner):
    state, start, _ = review
    config = {**REVIEW_CONFIG, "loop": {"revise_from": "root/triage"}} if owner else REVIEW_CONFIG
    first = start(config=config, review_tier="full", triage_prepass="on", max_rounds=2,
                  owner_receipts=owner, auto_accept=not owner,
                  replies={"root/triage": [_finding("architecture")], ("root/triage", 2): []})
    assert first["stop_reason"] == "triage_short_circuited"
    revision = engine.DecisionOptions(note="Recheck the evidence", auto_advance=False,
                                      expected_decision_id=first["pending_decision"]["decision_id"])
    pending = engine.decide_run(state, first["run_id"], "revise", revision)
    assert pending["round"] == 2 and pending["stop_reason"] is None and pending["acceptance_report"] is None
    completed = engine.advance_run(state, first["run_id"])
    if owner:
        assert completed["status"] == "awaiting_acceptance", completed["stop_reason"]
        completed = engine.decide_run(State(state.root), first["run_id"], "approve", engine.DecisionOptions(
            expected_decision_id=completed["pending_decision"]["decision_id"],
        ))
    assert completed["status"] == "completed" and completed["stop_reason"] is None


def test_extend_after_triage_uses_only_executed_feedback(review):
    state, start, _ = review
    first = start(review_tier="full", triage_prepass="on", replies={"root/triage": [_finding("architecture")]},
                  max_rounds=1, auto_accept=False)
    second = engine.decide_run(state, first["run_id"], "extend", engine.DecisionOptions(max_rounds=2))
    assert second["round"] == 2 and second["stop_reason"] == "triage_short_circuited"
    assert first["node_states"][tiering.TRIAGE_LEAF]["last_run_id"] in str(second["feedback_notes"])


@pytest.mark.parametrize(("when", "fault"), [
    (None, None), (None, "receipt"), ("after", None), ("both", None),
    ("after", "cursor"), ("both", "cursor"), ("after", "approval"), ("both", "approval"),
])
def test_resume_between_triage_commit_and_checkpoint(review, invocations, when, fault):
    state, start, _ = review
    gates = {tiering.TRIAGE_LEAF: {"mode": "human", "when": when}} if when else {}
    run = start(config={**REVIEW_CONFIG, "checkpoints": gates}, auto_advance=False, review_tier="full", triage_prepass="on",
                replies={tiering.TRIAGE_LEAF: [_finding("correctness")]})
    run_id = run["run_id"]

    if when == "both":
        before = engine.advance_run(state, run_id)
        assert before["pending_decision"]["phase"] == "before" and not invocations
        engine.decide_run(state, run_id, "approve", engine.DecisionOptions(auto_advance=False))

    class CrashAfterCommit(BaseException):
        pass

    def crash(event):
        if event["event"] == "leaf_completed":
            raise CrashAfterCommit(event["details"]["node"])

    with pytest.raises(CrashAfterCommit, match="root/triage"):
        engine.advance_run(state, run_id, on_event=crash)
    reopened = State(state.root, existing_only=True)
    original = engine.inspect_run(reopened, run_id)
    assert original["pending_decision"] is None and original["acceptance_report"] is None
    node = original["node_states"][tiering.TRIAGE_LEAF]
    assert node["status"] == "completed" and node["attempts"] == 1
    if fault == "receipt":
        result = state.root / "runs" / node["last_run_id"] / "result.json"
        result.write_bytes(result.read_bytes() + b" ")
    if fault == "cursor":
        mutate_run(state, run_id, lambda saved: saved.update(cursor=1))
    if fault == "approval":
        mutate_run(state, run_id, lambda saved: saved["node_states"][tiering.TRIAGE_LEAF].update(after_approved_round=1))
        if when == "both":
            mutate_run(state, run_id, lambda saved: saved["decision_history"][-1].update(phase="after"))
            with pytest.raises(ValueError, match="decision history contradicts the event log"):
                engine.advance_run(reopened, run_id)
            mutate_run(state, run_id, lambda saved: saved["decision_history"][-1].update(phase="before"))
    resumed = engine.advance_run(reopened, run_id)
    if when:
        assert resumed["status"] == "awaiting_decision" and resumed["acceptance_report"] is None
        gate = resumed["pending_decision"]
        assert (gate["node"], gate["phase"]) == (tiering.TRIAGE_LEAF, "after")
        resumed = engine.decide_run(reopened, run_id, "approve", engine.DecisionOptions(expected_decision_id=gate["decision_id"]))
    events = engine.read_run_events(reopened, run_id)["events"]
    waiting = [e for e in events if e["event"] == "checkpoint_waiting"]
    assert invocations == [tiering.TRIAGE_LEAF]
    assert sum(e["event"] == "leaf_completed" for e in events) == 1
    if fault == "receipt":
        assert resumed["status"] == "failed" and "result receipt SHA-256 mismatch" in resumed["stop_reason"]
        assert not waiting
        return
    assert resumed["status"] == "awaiting_acceptance"
    phases = [e["details"]["phase"] for e in waiting[:-1]]
    assert phases == {None: [], "after": ["after"], "both": ["before", "after"]}[when]
    assert waiting[-1]["details"]["decision_id"] == resumed["pending_decision"]["decision_id"]
    assert sum(e["event"] == "review_triage_short_circuited" for e in events) == 1
    receipt, = resumed["acceptance_report"]["leaf_results"]
    assert (receipt["agent_run_id"], receipt["input_digest"], receipt["output_sha256"]) == (
        node["last_run_id"], node["last_input_digest"], node["output_sha256"])
    verified, _ = engine.verified_review_history(reopened, resumed)
    assert verified[0]["reviews"][0]["run_id"] == node["last_run_id"]


def test_stale_genuine_approval_cannot_replace_newer_axis_receipt(review):
    state, start, calls = review
    first = start(review_tier="full")
    second = start(first["run_id"], edit="docs/usage.md")
    assert set(calls) == {"root/architecture", "root/code-quality"}
    third = start(second["run_id"], edit="tests/test_usage.py")
    assert third["status"] == "completed" and set(calls) == {"root/test-quality"}
    rounds, _ = engine.verified_review_history(state, third)
    carry = third["admission"]["carried_review_axes"]
    assert carry["root/architecture"]["carried_from_round"] == 2
    assert carry["root/correctness"]["carried_from_round"] == 1
    for field, value in [("agent", first["leaves"][1]["ref"]), ("review_requirement", "advisory"),
                         ("root_digest", "0" * 64), ("response_contract", "evidence-report-v1")]:
        forged = deepcopy(third)
        contract = forged["initial_context"]["prior_review_contract"]
        target = contract if field == "root_digest" else contract["reviewers"]["root/architecture"]
        target[field] = value
        with pytest.raises(ValueError, match="Carried review axes differ from verified prior approvals"):
            engine.verified_review_history(state, forged)
    stale = next(r for r in rounds[0]["reviews"] if r["reviewer_instance"] == "root/architecture")
    assert stale["verdict"] == "approve" and stale["run_id"] != carry["root/architecture"]["carried_from_run_id"]
    carry["root/architecture"].update(prior_observation=stale, carried_from_round=1, carried_from_run_id=stale["run_id"])
    error = "Carried review axes differ from verified prior approvals"
    with pytest.raises(ValueError, match=error):
        engine.verified_review_history(state, third)
    directory = _store.run_dir(state, third["run_id"])
    with _store.state_lock(directory):
        _store.save_run_state(directory, third)
    reopened = State(state.root, existing_only=True)
    loaded = engine.inspect_run(reopened, third["run_id"])
    with pytest.raises(ValueError, match=error):
        engine.verified_review_history(reopened, loaded)


def test_adjudication_survives_graduation_and_requires_original_decision(review):
    state, start, calls = review
    first = start(review_tier="full", triage_prepass="on", replies={
        tiering.TRIAGE_LEAF: [_finding("architecture"), _finding("correctness")]})
    original = first["acceptance_report"]["review_ledger"]["rounds"][0]["reviews"][0]
    dismissed, open_id = [item["finding_id"] for item in original["findings"]]
    decision = {"finding_id": dismissed, "disposition": "dismissed", "reason": "Caller checks size",
                "evidence_ref": "caller.py:1", "actor": "operator"}
    accepted = engine.decide_run(state, first["run_id"], "approve",
                                 engine.DecisionOptions(finding_adjudications=[decision]))
    incident = observer_input.read_incident_projection(state, first["run_id"])
    assert incident["outcome"]["open_blockers"] == 1
    second = start(first["run_id"], edit="src/train.py")
    assert second["status"] == "completed" and set(calls) == tiering.FULL_LEAVES
    for path, text in calls.items():
        brief, _ = json.JSONDecoder().raw_decode(text.split('"re_review":', 1)[1].lstrip())
        assert brief["required_dispositions"] == ([open_id] if path == "root/correctness" else [])
    history = second["acceptance_report"]["review_ledger"]
    assert history["states"] == {dismissed: "dismissed", open_id: "verified"}
    rounds, decisions = engine.verified_review_history(state, second)
    assert history["rounds"] == rounds and history["adjudications"] == decisions
    assert decisions == [{**decision, "source_run_id": first["run_id"],
                          "decision_id": first["pending_decision"]["decision_id"],
                          "recorded_at": accepted["decision_history"][-1]["recorded_at"]}]
    assert observer_input.read_incident_projection(state, second["run_id"])["outcome"]["open_blockers"] == 0
    accepted["decision_history"][-1]["finding_adjudications"][0]["reason"] = "Forged"
    with pytest.raises(ValueError, match="Committed decision history contradicts the event log"):
        engine.verified_review_history(state, accepted)
    forged = deepcopy(second)
    forged["initial_context"]["prior_adjudications"][0]["reason"] = "Forged"
    with pytest.raises(ValueError, match="review history differs from the original admission"):
        engine.verified_review_history(state, forged)


def test_damaged_carry_is_isolated_on_archive_reopen(review):
    state, start, _ = review
    first = start(review_tier="full")
    second = start(first["run_id"], edit="tests/test_more.py")
    directory = _store.run_dir(state, second["run_id"])
    original = document(directory)
    row = original["admission"]["carried_review_axes"]["root/architecture"]
    for damaged in [[], None, {"root/architecture": []}, {"root/architecture": {}},
                    {"root/architecture": {**row, "prior_observation": None}}]:
        mutate_run(state, second["run_id"], lambda saved, axes=damaged: saved["admission"].update(carried_review_axes=axes))
        with pytest.raises(_rounds.RoundHistoryError, match="Invalid carried_review_axes"):
            engine.inspect_run(state, second["run_id"])
        assert [r["run_id"] for r in engine.list_runs(state)] == [first["run_id"]]
    replace_document(directory, original)
    assert len(engine.list_runs(state)) == 2


def test_triage_contract_gap_checks_explicit_report_rows_before_verdicts(review):
    state, start, _ = review
    run = start(review_tier="full", triage_prepass="on", replies={tiering.TRIAGE_LEAF: None})
    specs = {leaf["path"]: leaf for leaf in run["leaves"]}
    receipt = _agent_receipts.verify_agent_leaf(state, run, specs[tiering.TRIAGE_LEAF]).receipt
    report = run.pop("acceptance_report")
    assert receipt["review_contract_gap"] and "review_ledger" not in report
    for bad, error in [
        (None, "Review report differs from executed leaf selection"),
        ({}, "Review report differs from executed leaf selection"),
        ([], "Review report differs from executed leaf selection"),
        ([None], "Review report leaf identity differs from original receipt"),
        ([{}], "Review report leaf identity differs from original receipt"),
        ([{"node": tiering.TRIAGE_LEAF}], "Leaf root/triage acceptance_report receipt differs from run node state"),
    ]:
        with pytest.raises(ValueError, match=error):
            _completion.verify_report_reviewer_verdicts(run, {**report, "leaf_results": bad}, specs, [receipt])
    with pytest.raises(ValueError, match="Invalid triage exclusions"):
        _completion.verify_report_reviewer_verdicts(run, {**report, "skipped_by_triage": []}, specs, [receipt])
    with pytest.raises(ValueError, match="Incomplete or contradictory engineering review"):
        _completion.verify_report_reviewer_verdicts(run, report, specs, [receipt])


@pytest.mark.parametrize(("name", "single"), [("fork-review", True), ("fork-review", False), (tiering.FULL_WORKFLOW_ID, True)])
def test_custom_workflow_cannot_supply_bundled_approvals(review, tmp_path, name, single):
    state, start, calls = review
    install_review_fork(state, tmp_path / "fork", name=name, single=single)
    custom = {**REVIEW_CONFIG, "workflow": name, "workflow_version": "2.0.0"}
    first = start(config=custom)
    assert first["workflow"]["preset"] is None
    assert len({leaf["ref"]["id"] for leaf in first["leaves"]}) == (1 if single else 4)
    second = start(first["run_id"], edit="tests/test_fix.py", review_tier="full")
    assert set(calls) == tiering.FULL_LEAVES and second["status"] == "completed"
    assert "review_targeted_full" in _codes(second) and "carried_review_axes" not in second["admission"]
    assert len(engine.verified_review_history(state, second)[0]) == 2
    third = start(second["run_id"], config=custom, edit="tests/test_more.py", auto_advance=False)
    reason, = [d for d in third["admission"]["diagnostics"] if d["code"] == "review_targeted_full"]
    assert "override_hint" not in reason and "--re-review-mode" not in reason["message"]


def test_custom_triage_is_an_ordinary_reviewer(review, tmp_path):
    state, start, calls = review
    name = install_review_fork(state, tmp_path / "fork", rename="triage")
    config = {**REVIEW_CONFIG, "workflow": name}
    first = start(config=config, swap_review_models=True, replies={"root/triage": [_finding("triage")]})
    assert first["status"] == "awaiting_acceptance" and len(calls) == 4
    rotation, = [d for d in first["admission"]["diagnostics"] if d["code"] == "review_rotation_active"]
    assert "root/triage" in rotation["axes"]
    rounds, _ = engine.verified_review_history(state, first)
    assert ledger.blocker_owners(rounds) == {"root/triage"}
    with pytest.raises(ValueError, match=r"orphan open blockers owned by \['root/triage'\]"):
        start(first["run_id"], edit="tests/test_fix.py", review_tier="full")
    second = start(first["run_id"], config=config)
    assert second["status"] == "completed" and len(calls) == 4
    assert not ledger.blocker_owners(engine.verified_review_history(state, second)[0])


def test_custom_specialists_cannot_take_over_bundled_blockers(review, tmp_path):
    state, start, calls = review
    first = start(replies={"root/structure-and-quality": [_finding("architecture")]})
    name = install_review_fork(state, tmp_path / "fork")
    with pytest.raises(ValueError, match=r"orphan open blockers owned by \['root/structure-and-quality'\]"):
        start(first["run_id"], edit="tests/pyproject.toml", config={**REVIEW_CONFIG, "workflow": name})
    assert not calls and len(engine.list_runs(state)) == 1


def test_custom_engineering_review_can_revise_its_implementation():
    leaves = [{"path": "root/write", "role": "implementer", "depends_on": []},
              {"path": "root/check", "role": "reviewer", "depends_on": ["root/write"]}]
    run = {"workflow": {"id": "custom", "response_contract": "engineering-review-v1"}}
    assert _acceptance._has_revision_producer(run, leaves, {})
    assert not _acceptance._has_revision_producer(run, leaves, {"revise_target": "root/check"})


def test_non_engineering_feedback_must_match_admitted_leaf_on_replay(review, tmp_path):
    state, start, _ = review
    name = install_review_fork(state, tmp_path / "fork", structured=False)
    loop = {"feedback_node": "root/correctness", "metric": "checks", "target": 1, "comparison": "at_least"}
    config = {**REVIEW_CONFIG, "workflow": name, "loop": loop}
    run = start(config=config, auto_advance=False)
    directory, reopened = _store.load_run_state(state, run["run_id"])
    _admission.bind_frozen_review_requirements(directory, reopened, complete=True)
    reopened["config"]["loop"]["feedback_node"] = "root/architecture"
    with pytest.raises(ValueError, match="leaf bindings differ from the original admission"):
        _admission.bind_frozen_review_requirements(directory, reopened, complete=True)
    with pytest.raises(ValueError, match="feedback_node must select an admitted Agent leaf"):
        start(config={**config, "loop": {**loop, "feedback_node": "root/missing"}}, auto_advance=False)


def test_targeted_selection_preserves_revision_target_on_replay(review):
    state, start, calls = review
    first = start(review_tier="full")
    metric = {"feedback_node": "root/correctness", "metric": "checks", "target": 1, "comparison": "at_least"}
    with pytest.raises(ValueError, match="feedback_node.*engineering-review"):
        start(first["run_id"], edit="tests/test_loop.py", config={**REVIEW_CONFIG, "loop": metric}, auto_advance=False)
    assert not calls and len(engine.list_runs(state)) == 1
    config = {**REVIEW_CONFIG, "loop": {"revise_from": "root/correctness"}}
    second = start(first["run_id"], config=config, auto_advance=False)
    active = {"root/correctness", "root/test-quality"}
    assert set(second["node_states"]) == active
    directory, reopened = _store.load_run_state(State(state.root), second["run_id"])
    assert {leaf["path"] for leaf in _admission.bind_frozen_review_requirements(directory, reopened, complete=True)} == active
    # Changing the control even without changing the active set must invalidate admission.
    first["config"]["loop"] = {"revise_from": "root/correctness"}
    with pytest.raises(ValueError, match="leaf bindings differ from the original admission"):
        _admission.bind_frozen_review_requirements(_store.run_dir(state, first["run_id"]), first, complete=True)
    reopened["config"]["loop"]["revise_from"] = "root/architecture"
    with pytest.raises(ValueError, match="Carried review axes differ from verified prior approvals"):
        _admission.bind_frozen_review_requirements(directory, reopened, complete=True)


@pytest.mark.parametrize("loop", [
    {"revise_from": "root/correctness"},
    {"revise_routes": {"source": "root/correctness", "default": tiering.TRIAGE_LEAF,
                       "routes": {"restart": tiering.TRIAGE_LEAF}}},
])
def test_triage_rejects_revision_controls_requiring_skipped_specialists(review, loop):
    state, start, calls = review
    with pytest.raises(ValueError, match="revise_.*triage"):
        start(config={**REVIEW_CONFIG, "loop": loop}, review_tier="full", triage_prepass="on", auto_advance=False)
    assert not calls and not engine.list_runs(state)


def test_explicit_leaf_settings_preserve_execution_and_checkpoint_on_replay(review):
    state, start, calls = review
    first = start(review_tier="full")
    second = start(first["run_id"], edit="tests/test_budget.py", human_gates=("architecture",),
                   leaf_skills={"root/correctness": ["ergora-security-review"]})
    assert second["status"] == "awaiting_decision"
    assert second["pending_decision"]["node"] == "root/architecture"
    assert set(second["admission"]["carried_review_axes"]) == {"root/code-quality"}
    completed = engine.decide_run(State(state.root), second["run_id"], "approve")
    assert completed["status"] == "completed" and set(calls) == tiering.FULL_LEAVES - {"root/code-quality"}
    assert "ergora-security-review" in calls["root/correctness"]
    assert len(engine.verified_review_history(state, completed)[0]) == 2
    forged = deepcopy(completed)
    forged["config"]["checkpoints"]["root/code-quality"] = {"mode": "human", "when": "before"}
    with pytest.raises(ValueError, match="Carried review axes differ from verified prior approvals"):
        engine.verified_review_history(state, forged)
    config = {**REVIEW_CONFIG, "inputs": {"extra": {"leaf_projections": {"code-quality": "reviewer_factual_manifest"}}}}
    third = start(second["run_id"], config=config, edit="tests/test_another.py")
    assert set(calls) == {"root/test-quality", "root/code-quality"}
    assert len(engine.verified_review_history(state, third)[0]) == 3


def test_all_leaf_override_surfaces_validate_before_pruning(review):
    state, start, _ = review
    first = start(review_tier="full")
    for overrides, error in [
        ({"routing": {"node_overrides": {"root/unknown": {"effort": "high"}}}}, "unknown leaf path"),
        ({"leaf_skills": {"root/unknown": "ergora-security-review"}}, "requires an existing Agent leaf"),
        ({"checkpoints": {"unknown": "human"}}, "Unknown checkpoint target"),
        ({"inputs": {"extra": {"leaf_projections": {"unknown": "default"}}}}, "leaf_projections targets unknown leaf"),
    ]:
        with pytest.raises(ValueError, match=error):
            start(first["run_id"], config={**REVIEW_CONFIG, **overrides}, edit="tests/test_change.py")
    assert len(engine.list_runs(state)) == 1


def _review_project(tmp_path):
    state = State(tmp_path / "home")
    repo, _, _ = make_packet_source(tmp_path)
    projects.create(state, REVIEW_CONFIG["project"], repo)
    return state


@pytest.mark.parametrize(("name", "options"), [
    (tiering.ENGINEERING_PRESET, {"review_tier": "small"}),
    (tiering.FULL_WORKFLOW_ID, {"review_tier": "small"}),
    (tiering.COMPACT_WORKFLOW_ID, {"review_tier": "full", "triage_prepass": "on"}),
    (tiering.TRIAGED_WORKFLOW_ID, {"triage_prepass": "off"}),
])
def test_explicit_version_pins_the_requested_workflow(tmp_path, name, options):
    state = _review_project(tmp_path)
    preset = workflows.presets_by_id()[tiering.ENGINEERING_PRESET]
    ref = preset["root"] if name == tiering.ENGINEERING_PRESET else next(r for r in preset["workflows"] if r["id"] == name)
    config = {**REVIEW_CONFIG, "workflow": name, "workflow_version": ref["version"], "mode": "text-only"}
    with pytest.raises(ValueError, match="workflow_version"):
        engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, **options))
    assert not engine.list_runs(state)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    assert (run["workflow"]["id"], run["workflow"]["version"]) == (ref["id"], ref["version"])


@pytest.mark.parametrize(("name", "tier", "expected"), [
    (tiering.FULL_WORKFLOW_ID, "small", tiering.COMPACT_WORKFLOW_ID),
    (tiering.COMPACT_WORKFLOW_ID, None, tiering.COMPACT_WORKFLOW_ID),
    (tiering.TRIAGED_WORKFLOW_ID, None, tiering.TRIAGED_WORKFLOW_ID),
])
def test_exact_workflow_ids_install_and_show_the_selected_variant(tmp_path, capsys, name, tier, expected):
    state = _review_project(tmp_path)
    path = tmp_path / "review.json"
    path.write_text(json.dumps({**REVIEW_CONFIG, "workflow": name, "mode": "text-only"}))
    args = ["--home", str(state.root), "run", "start", str(path), "--no-advance"]
    if tier:
        args.extend(["--review-tier", tier])
    assert cli.main(args) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["workflow"]["id"] == expected and run["workflow"]["preset"] == "engineering-review"
    events = engine.read_run_events(state, run["run_id"])
    proj = engine.project_session_next(state, run["run_id"])
    for text in (engine.list_runs(state)[0]["workflow"], autopilot_cli.format_run_human(run),
                 snapshot_from_projection(proj, run, events)["workflow"], engine.format_event_line(events["events"][0])):
        assert "engineering-review" in text and expected in text


def test_triage_diagnostic_without_packet_and_truncation():
    _, diagnostics = tiering.select_review_plan(None)
    assert diagnostics[1]["code"] == "review_triage_skipped"
    codes = ["review_triage_passed", "review_triage_short_circuited", "review_targeted_axes_carried", "isolation_degraded"]
    admission = {"diagnostics": [{"code": "ordinary"}] * 15 + [{"code": c} for c in codes]}
    for limit in (None, TUI_ADMISSION_LIMITS):
        output = "\n".join(autopilot_cli.format_admission_lines(admission, limits=limit))
        assert all(code in output for code in codes)
        assert "more diagnostics" in output


_REJECTED_OPTIONS = pytest.mark.parametrize(("workflow", "options", "status", "message"), [
    ("engineering-review", {"review_tier": "small", "triage_prepass": "on"}, 400, "requires --review-tier full"),
    ("evidence-report", {"review_tier": "small"}, 400, "bundled engineering-review preset"),
    ("evidence-report", {"triage_prepass": "off"}, 400, "bundled engineering-review preset"),
    ("evidence-report", {"re_review_mode": "full"}, 400, "bundled engineering-review preset"),
    ("engineering-review", {"review_tier": "invalid"}, 422, "invalid"),
    ("engineering-review", {"triage_prepass": "invalid"}, 422, "invalid"),
    ("engineering-review", {"re_review_mode": "invalid"}, 422, "invalid"),
])


@_REJECTED_OPTIONS
def test_cli_review_option_rejection_precedes_run_creation(tmp_path, capsys, workflow, options, status, message):
    state = _review_project(tmp_path)
    config = {**REVIEW_CONFIG, "workflow": workflow, "mode": "text-only"}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    args = ["--home", str(state.root), "run", "start", str(path), "--no-advance"]
    for key, value in options.items():
        args.extend(["--" + key.replace("_", "-"), value])
    if status == 422:
        with pytest.raises(SystemExit) as error:
            cli.main(args)
        assert error.value.code == 2
        flag = "--" + next(iter(options)).replace("_", "-")
        assert f"argument {flag}: invalid choice" in capsys.readouterr().err
    else:
        assert cli.main(args) == 2
        assert message in capsys.readouterr().err
    assert engine.list_runs(state) == []


@_REJECTED_OPTIONS
def test_http_review_option_rejection_precedes_run_creation(tmp_path, workflow, options, status, message):
    client = pytest.importorskip("fastapi.testclient")
    from ergora.interfaces.http.web import create_app

    state = _review_project(tmp_path)
    config = {**REVIEW_CONFIG, "workflow": workflow, "mode": "text-only"}
    with client.TestClient(create_app(state.root), base_url="http://127.0.0.1", headers={"X-Ergora-Request": "1"}) as http:
        response = http.post("/api/autopilot/runs", json={"config": config, **options})
        assert response.status_code == status, response.text
        if status == 422:
            error, = response.json()["detail"]
            assert error["type"] == "literal_error" and error["loc"] == ["body", next(iter(options))]
        else:
            assert message in response.text
    assert engine.list_runs(state) == []


def test_large_git_packet_admits_five_four_or_two_reviewers(tmp_path):
    repo, _, options = make_packet_source(tmp_path)
    packet_git(repo, "checkout", "-qb", "large", options["base"])
    (repo / "src/large.py").write_text("value = 1\n" * 501)
    packet_git(repo, "add", "src/large.py")
    options["head"] = packet_commit(repo, "Add 501 lines")
    packet = tmp_path / "packet"
    packets.prepare(repo, destination=packet, **options)
    assert tiering.analyze_packet_scope(packets.read(packet)["packet"])["changed_lines"] == 501
    state = State(tmp_path / "home")
    projects.create(state, REVIEW_CONFIG["project"], repo)
    for overrides, expected in [
        ({}, tiering.FULL_LEAVES),
        ({"triage_prepass": "on"}, tiering.FULL_LEAVES | {tiering.TRIAGE_LEAF}),
        ({"triage_prepass": "off"}, tiering.FULL_LEAVES),
        ({"review_tier": "small"}, tiering.COMPACT_LEAVES),
    ]:
        launch = engine.StartOptions(review_packet=packet, auto_advance=False, mode="text-only", **overrides)
        run = engine.start_run(state, raw_config=REVIEW_CONFIG, options=launch)
        assert set(run["node_states"]) == expected == {route["path"] for route in run["admission"]["routes"]}
        if tiering.TRIAGE_LEAF in expected:
            ref = next(item["ref"] for item in run["leaves"] if item["path"] == tiering.TRIAGE_LEAF)
            triage = agents.get(state, ref["id"], ref["version"])["definition"]
            assert triage["backend"] == triage["invocation_minimum"] == {
                "tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
            }
