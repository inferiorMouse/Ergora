"""Engineering review selection, frozen evidence, early exit and verified cross-run reuse."""

import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from fixtures.autopilot_support import REVIEW_CONFIG, document, mutate_run, replace_document, workspace_reply
from fixtures.review_support import install_review_fork, make_packet_source, packet_commit, packet_git

from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.codex import CodexBackend
from ergora.autopilot import handoff
from ergora.autopilot.attempts import _agent_receipts, _completion
from ergora.autopilot.coordination import engine, observer_input
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import profiles
from ergora.autopilot.settlement import _acceptance
from ergora.autopilot.state import _rounds, _store
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.improvement import lessons
from ergora.interfaces import cli
from ergora.interfaces.terminal import autopilot_cli
from ergora.interfaces.tui._tui_progress import TUI_ADMISSION_LIMITS, snapshot_from_run_and_events
from ergora.review import findings, ledger, packets, tiering
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State


def _packet(count, paths):
    return {"changes": [{"path": path} for path in paths],
            "source": {"diff": "--- a/p\n+++ b/p\n@@ -1 +1 @@\n-old\n" + "+new\n" * (count - 1)}}


@pytest.mark.parametrize(("count", "paths", "workflow"), [
    (399, ["src/a/x.py"] + [f"tests/t{i}.py" for i in range(5)], tiering.COMPACT_WORKFLOW_ID),
    (400, ["x.py"], tiering.FULL_WORKFLOW_ID),
    (500, ["x.py"], tiering.FULL_WORKFLOW_ID),
    (501, ["x.py"], tiering.TRIAGED_WORKFLOW_ID),
    (3, ["src/auth.py"], tiering.FULL_WORKFLOW_ID),
    (3, ["a/main.py", "b/lib.py"], tiering.FULL_WORKFLOW_ID),
    (3, [f"a/t{i}.py" for i in range(7)], tiering.FULL_WORKFLOW_ID),
    (3, [f"a/t{i}.py" for i in range(12)], tiering.FULL_WORKFLOW_ID),
    (3, ["b/x.py"] + [f"a/t{i}.py" for i in range(11)], tiering.TRIAGED_WORKFLOW_ID),
])
def test_packet_thresholds_and_explanations(count, paths, workflow):
    packet = _packet(count, paths)
    plan, diagnostics = tiering.select_review_plan(packet)
    assert plan["workflow_id"] == workflow
    assert diagnostics[0]["code"] == "review_tier_selected"
    assert diagnostics[1]["code"] == ("review_triage_enabled" if workflow == tiering.TRIAGED_WORKFLOW_ID else "review_triage_skipped")
    assert all(row["reason"] and row["override_hint"].startswith("--") for row in diagnostics)


def test_scope_and_explicit_policy():
    packet = _packet(5, ["a.py", "src/pkg/lib/main.py", "src/pkg/auth.py", "tests/test_app.py", "docs/review.md"])
    assert tiering.analyze_packet_scope(packet) == {
        "added_lines": 4, "removed_lines": 1, "changed_lines": 5, "changed_files": 5,
        "prod_files": 3, "test_files": 1, "doc_files": 1, "config_files": 0, "prod_subsystems": ["<root>", "src/pkg"],
        "security_hits": [{"path": "src/pkg/auth.py", "reasons": ["authorization"]}],
    }
    assert tiering.select_review_plan(None)[0]["workflow_id"] == tiering.FULL_WORKFLOW_ID
    assert tiering.select_review_plan(packet, review_tier="small")[0]["tier"] == "small"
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
    run = {"workflow": {"id": variant, "preset": "engineering-review", "response_contract": "engineering-review-v1"}}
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
        rows = responses.get(path, [])
        if "(round 2/" in request.prompt:
            rows = responses.get((path, 2), rows)
        data = {"findings": rows, "evidence": ["src/train.py:1"], "limitations": []}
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
    monkeypatch.setattr(AntigravityBackend, "command", lambda self, request: workspace_reply(request, result(request)))

    def start(prior=None, *, edit=None, replies=None, config=REVIEW_CONFIG, **overrides):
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
        if not packet.exists():
            packets.prepare(repo, destination=packet, **options)
        opts = engine.StartOptions(review_packet=packet, prior_review=prior, **overrides)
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
    assert prompts["root/structure-and-quality"].index(advice.encode()) > len(shared[0])
    assert advice.encode() not in prompts["root/correctness-and-tests"]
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
    assert original["effort"] == "high" and len(original["findings"]) == 4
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


def test_chained_reuse_preserves_findings_and_rejects_tampering(review):
    state, start, calls = review
    first = start(review_tier="full", replies={"root/architecture": [{**_finding("architecture"), "severity": "P2"}]})
    assert first["status"] == "completed", first["stop_reason"]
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


def test_manual_triage_acceptance_retains_original_rejection(review):
    state, start, _ = review
    first = start(review_tier="full", triage_prepass="on", replies={"root/triage": [_finding("architecture")]})
    accepted = engine.decide_run(state, first["run_id"], "approve")
    assert accepted["status"] == "completed" and accepted["acceptance_report"]["triage_short_circuited"]
    assert len(engine.verified_review_history(state, accepted)[0][0]["reviews"]) == 1
    exported = handoff.export_execution_handoff(state, first["run_id"], kind="development-work")
    assert not exported["acceptance"]["all_reviews_approved"]
    assert [row["node"] for row in exported["leaf_receipts"]] == ["root/triage"]


def test_cli_options_override_saved_profile(tmp_path, capsys):
    state = State(tmp_path / "home")
    repo, _, options = make_packet_source(tmp_path)
    projects.create(state, REVIEW_CONFIG["project"], repo)
    profiles.save_profile(state, "review", {**REVIEW_CONFIG, "mode": "text-only",
                          "routing": {"review_tier": "small", "re_review_mode": "targeted", "triage_prepass": "off"}})
    packet = tmp_path / "packet"
    packets.prepare(repo, destination=packet, **options)
    args = ["--home", str(state.root), "workflow", "autopilot", "start", "--profile", "review",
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
                        "response_contract": "engineering-review-v1"}}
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


def test_revise_after_triage_clears_the_stop_reason(review):
    state, start, _ = review
    first = start(review_tier="full", triage_prepass="on", max_rounds=2,
                  replies={"root/triage": [_finding("architecture")], ("root/triage", 2): []})
    assert first["stop_reason"] == "triage_short_circuited"
    revision = engine.DecisionOptions(note="Recheck the evidence", auto_advance=False)
    pending = engine.decide_run(state, first["run_id"], "revise", revision)
    assert pending["round"] == 2 and pending["stop_reason"] is None and pending["acceptance_report"] is None
    completed = engine.advance_run(state, first["run_id"])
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
    args = ["--home", str(state.root), "workflow", "autopilot", "start", str(path), "--no-advance"]
    if tier:
        args.extend(["--review-tier", tier])
    assert cli.main(args) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["workflow"]["id"] == expected and run["workflow"]["preset"] == "engineering-review"
    events = engine.read_run_events(state, run["run_id"])
    for text in (engine.list_runs(state)[0]["workflow"], autopilot_cli.format_run_human(run),
                 snapshot_from_run_and_events(run, events)["workflow"], engine.format_event_line(events["events"][0])):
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
    args = ["--home", str(state.root), "workflow", "autopilot", "start", str(path), "--no-advance"]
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
        ({}, tiering.FULL_LEAVES | {tiering.TRIAGE_LEAF}),
        ({"triage_prepass": "off"}, tiering.FULL_LEAVES),
        ({"review_tier": "small"}, tiering.COMPACT_LEAVES),
    ]:
        launch = engine.StartOptions(review_packet=packet, auto_advance=False, mode="text-only", **overrides)
        run = engine.start_run(state, raw_config=REVIEW_CONFIG, options=launch)
        assert set(run["node_states"]) == expected == {route["path"] for route in run["admission"]["routes"]}
