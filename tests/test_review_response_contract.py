"""Authoritative review parsing, bounded errors and display-only recovery."""

import hashlib
import json
import sys
from copy import deepcopy

import pytest

from ergora.autopilot.attempts import _agent_receipts
from ergora.autopilot.inputs import _provenance
from ergora.autopilot.settlement import _acceptance
from ergora.interfaces.terminal import autopilot_cli
from ergora.review import findings, ledger, tiering

_PATH = "root/correctness"
_ROW = {"axis": "correctness", "severity": "P1", "file": "a.py", "line": 10, "summary": "Empty batch",
        "fix": "Reject empty batches", "trigger": "Length zero"}
_LABEL = "[recovered preview — malformed JSON; non-authorizing]"


def _run(path=_PATH, workflow=tiering.FULL_WORKFLOW_ID):
    contract = {"response_contract": "engineering-review-v1"}
    return {"workflow": {**contract, "preset": "engineering-review", "id": workflow},
            "leaves": [{**contract, "path": path, "role": "reviewer"}]}


def _response(*rows, **extra):
    return json.dumps({"findings": rows, "evidence": ["检查"], "limitations": [], **extra}, ensure_ascii=False)


@pytest.mark.parametrize("invalid", [r"\x27", '"', "\n", "\u001b[31m", "\u0000", "\ud800" + r"\z"])
@pytest.mark.parametrize("neighbor", ['"', "🙂", "a", "\u007f", "\\"])
def test_diagnostic_bounds_and_positions_use_original_characters(invalid, neighbor):
    text = '{\n"evidence": ["前文' + neighbor * 80 + invalid + "b" * 40 + '"]}'
    with pytest.raises(json.JSONDecodeError) as caught:
        json.loads(text)
    run = _run()
    issue = findings.diagnose_leaf(run, _PATH, text, "approve")
    assert issue is not None
    assert set(issue) == {"kind", "line", "col", "char_offset", "excerpt", "reason"}
    assert issue["kind"] == "json_decode_error" and 0 < len(issue["reason"]) <= 160
    assert (issue["line"], issue["col"], issue["char_offset"]) == (caught.value.lineno, caught.value.colno, caught.value.pos)
    assert len(issue["excerpt"]) <= 40 and issue["excerpt"].isprintable()
    for ascii_only in (True, False):
        assert len(json.dumps(issue, ensure_ascii=ascii_only).encode()) <= 256
    assert findings.contract_fields(run, _PATH, text, "approve") == {
        "review_contract_gap": True, "review_contract_diagnostic": issue,
    }


@pytest.mark.parametrize(("reply", "verdict", "kind"), [
    (None, "approve", "not_json_object"),
    ('["raw-value"]', "approve", "not_json_object"),
    (_response({**_ROW, "line": True}), "approve", "schema_violation"),
    (_response({**_ROW, "axis": "raw-value"}), "approve", "schema_violation"),
    (_response({**_ROW, "summary": "\ud800"}), "approve", "schema_violation"),
    (_response(**{"raw-value": "raw-value"}), "approve", "schema_violation"),
    ('{"raw-value": 1, "raw-value": 2}', "approve", "schema_violation"),
    (_response({**_ROW, "file": "../raw-value"}), "request-changes", "invalid_file_path"),
    (_response({**_ROW, "summary": "raw-value"}), "approve", "verdict_mismatch"),
    (_response(), "raw-value", "verdict_mismatch"),
    (_response({**_ROW, "basis": "new-evidence"}), "request-changes", "followup_violation"),
])
def test_contract_metadata_never_echoes_untrusted_fields(reply, verdict, kind):
    run = _run()
    issue = findings.diagnose_leaf(run, _PATH, reply, verdict)
    assert issue is not None and issue["kind"] == kind
    assert set(issue) <= {"kind", "schema_path", "reason", "expected_verdict", "actual_verdict", "blocking_count"}
    assert len(json.dumps(issue).encode()) <= 256 and "raw-value" not in json.dumps(issue)
    if kind == "verdict_mismatch":
        assert issue["blocking_count"] == int(verdict == "approve")
    assert findings.diagnose_leaf(run, "root/absent", reply, verdict) is None
    assert findings.diagnose_leaf(run, _PATH, _response(), "approve") is None


def test_followup_error_cannot_clear_a_prior_finding():
    packet = {"packet_sha256": "a" * 64, "requirements_sha256": "b" * 64, "premise_sha256": "c" * 64, "head_changes": {},
              "repository": {"id": "demo", "base": "0" * 40, "diff_base": "0" * 40, "head": "1" * 40}}
    context = {"review_packet": packet, "extra": {}}
    run = {**_run(), "manifest_digest": "c" * 64, "initial_context": context}
    route = {"node": _PATH, "effective_backend": "codex", "effective_model": "gpt-5", "effective_effort": "high"}

    def receipt_for(raw: str, verdict: str, attempt: str) -> dict:
        receipt: dict = {"node": _PATH, "agent_run_id": attempt, "result_sha256": hashlib.sha256(raw.encode()).hexdigest(),
                         "verdict": verdict}
        _agent_receipts._bind_review(run, run["leaves"][0], receipt, raw, route)
        return receipt

    original = receipt_for(_response(_ROW), "request-changes", "first")
    prior = _provenance.review_ledger(run, [original], [route])
    assert prior is not None
    blocker, = prior["states"]
    context["prior_review"] = prior["rounds"]
    packet["packet_sha256"] = "d" * 64
    issue = findings.diagnose_leaf(run, _PATH, _response(), "approve")
    assert issue and issue["kind"] == "followup_violation"
    hint = {"axis": "correctness", "severity": "P2", "file": "a.py", "line": 11, "summary": r"Document \x27"}
    reply = _response(hint, dispositions=[{"finding_id": blocker, "state": "verified", "evidence_refs": ["a.py:10"]}])
    assert findings.diagnose_leaf(run, _PATH, reply, "approve") is None
    clean = receipt_for(reply, "approve", "clean")
    resolved = _provenance.review_ledger(run, [clean], [route])
    assert resolved is not None and resolved["states"][blocker] == "verified"
    assert ledger.settled(context, {"review_ledger": resolved})

    malformed = reply.replace(r"\\x27", r"\x27")
    before = deepcopy(run)
    assert findings.recover_preview(run, _PATH, malformed) == [hint]
    broken = receipt_for(malformed, "approve", "broken")
    assert broken["review_contract_gap"] and broken["review_contract_diagnostic"]["kind"] == "json_decode_error"
    assert "review_observation" not in broken
    assert _provenance.review_ledger(run, [broken], [route]) is None
    assert not ledger.settled(context, {}) and ledger.blocker_owners(context["prior_review"]) == {_PATH}
    assert run == before


@pytest.mark.parametrize("metadata", [{}, {"review_contract_diagnostic": "invalid"}])
def test_settled_gap_keeps_live_diagnostic_and_preview_without_a_usable_record(metadata):
    raw = _response(_ROW).replace("Empty batch", r"Quote \x27")
    node = {"status": "completed", "last_run_id": "r1", "verdict": "approve", "response_excerpt": raw}
    row = {"node": _PATH, "agent_run_id": "r1", "review_contract_gap": True, **metadata}
    run = {**_run(), "round": 1, "node_states": {_PATH: node}, "acceptance_report": {"round": 1, "leaf_results": [row]}}
    rendered = autopilot_cli.format_run_human(run)
    assert "json_decode_error" in rendered and _LABEL in rendered and "Quote" in rendered


@pytest.mark.parametrize("count", range(1, 9))
def test_preview_repairs_only_odd_backslashes_in_prose(count):
    run = _run()
    text = r'Escaped \"quote\" ends here ' + "\\" * count + r"x27 and \\x41"
    reply = _response(_ROW, {**_ROW, "summary": "Second"}).replace("Empty batch", text)
    if count % 2 == 0:
        assert findings.diagnose_leaf(run, _PATH, reply, "request-changes") is None
        assert not findings.recover_preview(run, _PATH, reply)
        return
    expected = 'Escaped "quote" ends here ' + "\\" * ((count + 1) // 2) + r"x27 and \x41"
    preview = findings.recover_preview(run, _PATH, reply)
    assert preview == [{**_ROW, "summary": expected}, {**_ROW, "summary": "Second"}]
    assert findings.interpret_leaf(run, _PATH, reply, "approve") == ([], True)
    with pytest.raises(ValueError, match="Invalid"):
        ledger.observation(reply, {}, "request-changes")
    run["node_states"] = {_PATH: {"status": "completed", "verdict": "approve", "last_run_id": "r", "response_excerpt": reply}}
    before = deepcopy(run)
    rendered = autopilot_cli.format_run_human(run)
    for word in (expected, "Second"):
        assert any(_LABEL in line and word in line for line in rendered.splitlines())
    assert "finding_id=" not in rendered and "response_span" not in rendered and run == before


@pytest.mark.parametrize("language", ["", "json", "JSON"])
@pytest.mark.parametrize("escape", [True, False])
def test_one_outer_fence_stays_non_authorizing(language, escape):
    run = _run()
    row = {**_ROW, "severity": "P2"}
    text = _response(row).replace("Empty batch", r"Quote \x27" if escape else "Quote")
    fence = chr(96) * 3
    raw = f"{fence}{language}\r\n{text}\r\n{fence}"
    issue = findings.diagnose_leaf(run, _PATH, raw, "approve")
    assert issue and issue["kind"] == "json_decode_error"
    assert findings.recover_preview(run, _PATH, raw) == [{**row, "summary": r"Quote \x27" if escape else "Quote"}]
    assert not findings.recover_preview(run, _PATH, raw + raw)
    assert not findings.recover_preview(run, _PATH, f"{fence}\n{raw}\n{fence}")
    receipt = {"short_node": "correctness", "verdict": "approve", **findings.contract_fields(run, _PATH, raw, "approve")}
    verdict = findings.review_row(receipt, run["leaves"][0])
    assert not findings.approved([verdict])
    assert "json_decode_error" in (_acceptance._receipt_failure({"review_verdicts": [verdict]}) or "")


@pytest.mark.parametrize("field", ["axis", "file", "anchor", "anchor_kind", "severity", "basis", "origin_id", "evidence_refs"])
def test_preview_refuses_edits_in_control_fields(field):
    placeholder = "EDIT"
    row = {**_ROW, "anchor": "method", "anchor_kind": "symbol", field: [placeholder] if field == "evidence_refs" else placeholder}
    assert not findings.recover_preview(_run(), _PATH, _response(row).replace(placeholder, r"\x27"))


@pytest.mark.parametrize("text", [
    _response(_ROW).replace("summary", r"sum\x27mary"),
    _response(_ROW).replace("Empty batch", r"bad \x2"),
    _response(_ROW).replace("Empty batch", r"bad \xGG"),
    _response(_ROW).replace("Empty batch", r"bad \x27")[:-1],
    _response(_ROW).replace("Empty batch", r"bad \x27") + "{}",
    _response(_ROW).replace('"summary":', r'"summary":"\x27","summary":'),
    _response(_ROW).replace("Empty batch", r'bad "quote" and \x27'),
    _response({**_ROW, "line": -1}).replace("Empty batch", r"bad \x27"),
    _response({**_ROW, "file": "../unsafe"}).replace("Empty batch", r"bad \x27"),
    _response({**_ROW, "axis": "other"}).replace("Empty batch", r"bad \x27"),
    _response(_ROW, dispositions=[{"finding_id": "a"*64, "state": "unverified", "evidence_refs": ["ref"]}]).replace("unverified", r"un\verified"),
])
def test_preview_rejects_ambiguous_or_schema_invalid_replies(text):
    assert findings.diagnose_leaf(_run(), _PATH, text, "request-changes")
    assert findings.recover_preview(_run(), _PATH, text) == []


def test_contract_retry_preserves_evidence_and_dispatch_boundaries():
    leaf = {**_run()["leaves"][0], "short_path": "correctness", "readonly_safe": True}
    peer = {**leaf, "path": "root/architecture", "short_path": "architecture"}
    run = {"leaves": [leaf, peer], "node_states": {item["path"]: {"used_custom_runner": False} for item in (leaf, peer)}}
    issue = {"node": _PATH, "review_contract_gap": True, "status": "completed"}
    healthy = {"node": peer["path"], "status": "completed"}
    report = {"review_verdicts": [{**issue, "node": "correctness"}], "leaf_results": [issue, healthy]}
    assert _acceptance.retryable_review_gaps(run, report) == [_PATH]
    for change in ({"in_flight": {"node": _PATH}}, {"in_flight_leaves": [{"node": _PATH}]},
                   {"reconciliation": {}}, {"settlement": {}}, {"owner_clock": {}}):
        assert not _acceptance.retryable_review_gaps({**run, **change}, report)
    for change in ({"readonly_safe": False}, {"role": "writer"}, {"capability": "tool"}, {"response_contract": None}):
        assert not _acceptance.retryable_review_gaps({**run, "leaves": [{**leaf, **change}, peer]}, report)
    for path in (_PATH, peer["path"]):
        states = {**run["node_states"], path: {"used_custom_runner": True}}
        assert not _acceptance.retryable_review_gaps({**run, "node_states": states}, report)
    consumer = {**peer, "depends_on": [_PATH]}
    assert not _acceptance.retryable_review_gaps({**run, "leaves": [leaf, consumer]}, report)
    for failure in ({"host_check_failure": "missing check"}, {"acceptance_command": {"integrity_errors": ["missing"]}},
                    {"leaf_results": [issue, {**healthy, "status": "unverified", "summary": "mismatch"}]}):
        assert not _acceptance.retryable_review_gaps(run, {**report, **failure})


@pytest.mark.parametrize("severity", ["P0", "P1", "P2"])
def test_only_p2_can_omit_fix_and_single_axis_preserves_spans(severity):
    row = {k: v for k, v in _ROW.items() if k not in ("fix", "axis")}
    row.update(severity=severity, summary="原始证据")
    run = _run()
    raw = _response(row, row)
    verdict = "approve" if severity == "P2" else "request-changes"
    if severity != "P2":
        assert findings.interpret_leaf(run, _PATH, raw, verdict)[1]
        row["fix"] = "Fix it"
        raw = _response(row, row)
    normalized = {**row, "axis": "correctness"}
    assert findings.interpret_leaf(run, _PATH, raw, verdict) == ([normalized, normalized], False)
    identity = {"reviewer_instance": _PATH, "run_id": "r1"}
    review = ledger.observation(raw, identity, verdict, allowed_axes=findings.leaf_axes(run, _PATH))
    first, second = review["findings"]
    assert first["finding_id"] != second["finding_id"]
    for item in (first, second):
        start, end = item["response_span"]
        assert json.loads(raw.encode()[start:end]) == row and item["axis"] == "correctness"
        source = json.dumps({**identity, "response_span": [start, end]}, sort_keys=True, separators=(",", ":")).encode()
        assert item["finding_id"] == hashlib.sha256(source).hexdigest()
    run["node_states"] = {_PATH: {"status": "completed", "last_run_id": "r1", "response_excerpt": raw}}
    human = autopilot_cli.format_run_human(run)
    assert "原始证据" in human and ("Fix:" in human) is (severity != "P2")
    assert findings.diagnose_leaf(run, _PATH, _response({**row, "axis": "architecture"}), verdict)


@pytest.mark.parametrize("path", sorted(tiering.COMPACT_LEAVES | {tiering.TRIAGE_LEAF}))
def test_multi_axis_requires_explicit_canonical_axis_for_all_severities(path):
    run = _run(path, tiering.TRIAGED_WORKFLOW_ID if path == tiering.TRIAGE_LEAF else tiering.COMPACT_WORKFLOW_ID)
    row = {"file": "module.py", "summary": "Hint", "line": 1, "severity": "P2"}
    assert findings.diagnose_leaf(run, path, _response(row), "approve")
    assert findings.diagnose_leaf(run, path, _response({**row, "axis": path[5:]}), "approve")
    axis = "architecture" if path.endswith(("quality", "triage")) else "test-quality"
    assert findings.diagnose_leaf(run, path, _response({**row, "axis": axis}), "approve") is None


def test_empty_allowed_axes_cannot_become_a_single_axis():
    row = {"file": "module.py", "summary": "Hint", "line": 1, "severity": "P2"}
    visible, gap = findings.interpret(_response(row), axis="correctness", allowed_axes=frozenset(), verdict="approve")
    assert gap and visible == [row]


_APPROVE = {"node": "correctness", "verdict": "approve", "review_requirement": "required"}
_CHANGES = {**_APPROVE, "verdict": "request-changes"}
_ADVISORY = {**_CHANGES, "node": "style", "review_requirement": "advisory"}


@pytest.mark.parametrize(("status", "reviews", "approved", "outcome", "counts"), [
    ("completed", [_APPROVE], True, "all_approved", (1, 0, 0, 0)),
    ("completed", [_APPROVE, _ADVISORY], True, "all_approved", (1, 0, 1, 0)),
    ("completed", [_CHANGES, _ADVISORY], False, "completed_unapproved", (0, 1, 1, 0)),
    ("completed", [_ADVISORY], False, "advisory_only", (0, 0, 1, 0)),
    ("completed", [], False, "no_reviewers", (0, 0, 0, 0)),
    ("awaiting_acceptance", [_CHANGES], False, "changes_requested", (0, 1, 0, 0)),
    ("awaiting_acceptance", [{**_APPROVE, "review_contract_gap": True}], False, "contract_gap", (0, 0, 0, 1)),
    ("completed", [_APPROVE, {**_ADVISORY, "verdict": "unknown", "review_contract_gap": True}], True, "all_approved", (1, 0, 0, 1)),
])
def test_review_outcome_preserves_verdict_and_approval_independently(status, reviews, approved, outcome, counts):
    report = {"round": 2, "all_reviews_approved": approved, "review_verdicts": reviews}
    decision = {"node": "final_accept", "phase": "after", "action": "approve", "round": 2}
    run = {"status": status, "round": 2, "acceptance_report": report, "checkpoints": {"final_accept": {"mode": "auto"}},
           "decision_history": [decision] if status == "completed" else []}
    before = deepcopy(run)
    summary = _acceptance.summarize_review_outcome(run)
    assert run == before
    assert summary["review_outcome"] == outcome and summary["all_reviews_approved"] is approved
    assert summary["acceptance_source"] == ("human_final_accept" if status == "completed" else None)
    assert tuple(summary[k] for k in ("required_approve", "required_request_changes", "advisory_request_changes", "contract_gap")) == counts
    run["decision_history"] = []
    auto = status == "completed" and (approved or not reviews)
    assert _acceptance.summarize_review_outcome(run)["acceptance_source"] == ("auto_accept" if auto else None)


@pytest.mark.parametrize("wrong", [
    {"round": 1}, {"round": True}, {"round": 2.0}, {"manifest_digest": "another"}, {"project": "other"},
    {"run_id": "stale"}, {"all_reviews_approved": 1}, {"all_reviews_approved": True}, {"review_verdicts": [None]},
    {"schema_version": True}, {"schema_version": 2}, {"verdict": "rejected"}, {"run_id": None},
])
def test_review_outcome_never_projects_stale_or_invalid_approval(wrong):
    identity = {"run_id": "r1", "project": "demo", "manifest_digest": "original", "round": 2}
    report = {**identity, "all_reviews_approved": False, "review_verdicts": [_CHANGES]}
    run = {"status": "completed", **identity}
    projected = _acceptance.summarize_review_outcome({**run, "acceptance_report": report})
    assert projected["review_outcome"] == "completed_unapproved" and projected["unresolved_blockers"] is None
    empty = _acceptance.summarize_review_outcome(run)
    assert empty["review_outcome"] is empty["acceptance_source"] is empty["all_reviews_approved"] is None
    assert _acceptance.summarize_review_outcome({**run, "acceptance_report": {**report, **wrong}}) == empty


@pytest.mark.parametrize(("allow_checklist", "has_prior_review"), [
    (False, False), (True, False), (False, True), (True, True),
])
def test_response_contract_lines_gate_conditional_keys(allow_checklist: bool, has_prior_review: bool):
    text = "\n".join(findings.render_response_contract_lines(
        allowed_axes=frozenset({"architecture", "correctness"}),
        allow_checklist=allow_checklist,
        has_prior_review=has_prior_review,
    ))
    assert "do not include decision, summary" in text
    assert "anchor with anchor_kind" in text
    assert "architecture, correctness" in text
    assert ("checklist_results" in text) is allow_checklist
    assert ("dispositions" in text) is has_prior_review
    assert ("origin_id" in text) is has_prior_review
    assert ("basis" in text) is has_prior_review


def test_schema_violation_reason_and_cli_label():
    run = _run()
    env_issue = findings.diagnose_leaf(run, _PATH, _response(decision="approve", summary="x"), "approve")
    assert env_issue is not None and env_issue["kind"] == "schema_violation"
    assert env_issue["reason"] == "envelope_field_in_response"
    assert "summary" not in env_issue

    extra_issue = findings.diagnose_leaf(run, _PATH, _response(**{"raw-value": "raw-value"}), "approve")
    assert extra_issue is not None and extra_issue["reason"] == "unexpected_keys"
    assert "raw-value" not in json.dumps(extra_issue)

    missing_issue = findings.diagnose_leaf(run, _PATH, json.dumps({"findings": [], "limitations": []}), "approve")
    assert missing_issue is not None and missing_issue["reason"] == "missing_required"

    node = {"status": "completed", "last_run_id": "r1", "verdict": "approve",
            "response_excerpt": _response(decision="approve", summary="mismatch")}
    row = {"node": _PATH, "agent_run_id": "r1", "review_contract_gap": True, "review_contract_diagnostic": env_issue}
    rendered = autopilot_cli.format_run_human(
        {**run, "round": 1, "node_states": {_PATH: node}, "acceptance_report": {"round": 1, "leaf_results": [row]}},
    )
    assert "review response schema violation from root/correctness" in rendered
    assert "malformed JSON findings" not in rendered
    assert "envelope_field_in_response" in rendered


@pytest.mark.parametrize("argv", [
    ["run", "advance", "rid", "--json"],
    ["run", "decide", "rid", "approve", "--json"],
    ["run", "pause", "rid", "--json"],
    ["run", "stop", "rid", "--json"],
    ["run", "list", "--json"],
    ["run", "note", "rid", "--note", "hi", "--json"],
    ["run", "status", "rid", "--json"],
    ["run", "handoff", "list", "rid", "--json"],
])
def test_run_subcommands_accept_json_alias_and_reject_human_conflict(argv: list[str]):
    import argparse

    from ergora.interfaces.terminal import autopilot_args

    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest="command", required=True)
    autopilot_args.register_autopilot_parser(subs)
    parsed = parser.parse_args(argv)
    assert parsed.json is True and parsed.output_format == "json"

    conflict = parser.parse_args([*argv, "--format", "human"])
    with pytest.raises(ValueError, match="--json conflicts with --format human"):
        autopilot_cli.handle_autopilot(conflict)

    start_args = parser.parse_args(["run", "start", "--json"])
    assert start_args.json is True and start_args.output_format == "json"
    start_conflict = parser.parse_args(["run", "start", "--json", "--format", "human"])
    with pytest.raises(ValueError, match="--json conflicts with --format human"):
        autopilot_cli.handle_autopilot(start_conflict)


@pytest.mark.parametrize("preset", ["dev-loop", "troubleshoot-loop"])
def test_nested_workspace_loop_leaf_axes_and_response_contract_lines(tmp_path, preset: str):
    from fixtures.git_support import init_git_repo

    from ergora.autopilot.coordination import engine
    from ergora.autopilot.prompts import _task_context
    from ergora.configuration import projects
    from ergora.definitions import workflows
    from ergora.storage.state import State

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"app.py": "VALUE = 1\n"})
    projects.create(state, "demo", repo)
    run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": preset, "workspace_dir": str(repo), "goal": "Verify 2-axis contract"},
        options=engine.StartOptions(auto_advance=False),
    )
    assert findings.leaf_axes(run, "root/develop") is None
    assert findings.leaf_axes(run, "root/review/structure-and-quality") == frozenset({"architecture", "code-quality"})
    assert findings.leaf_axes(run, "root/review/correctness-and-tests") == frozenset({"correctness", "test-quality"})

    # P1 #2 regressions: never expand axes on raw agent_id alone for custom workflows or modified digests.
    bundled_corr_ref = workflows.preset_reference(workflows._PRESETS, "agent", "ergora-correctness-test-reviewer")
    custom_same_agent_single_axis = {
        "workflow": {"id": "custom-review", "version": "1.0.0", "digest": "a" * 64, "response_contract": "engineering-review-v1"},
        "leaves": [{"path": "root/correctness", "role": "reviewer", "response_contract": "engineering-review-v1",
                    "ref": bundled_corr_ref}],
    }
    assert findings.leaf_axes(custom_same_agent_single_axis, "root/correctness") == frozenset({"correctness"})

    custom_same_path_nonbundled_root = {
        "workflow": {"id": "custom-dev-loop", "version": "1.0.0", "digest": "b" * 64},
        "leaves": [{"path": "root/review/correctness-and-tests", "role": "reviewer",
                    "response_contract": "engineering-review-v1", "ref": bundled_corr_ref}],
    }
    assert findings.leaf_axes(custom_same_path_nonbundled_root, "root/review/correctness-and-tests") == frozenset(
        {"correctness-and-tests"}
    )

    forged_agent_run = deepcopy(run)
    for leaf in forged_agent_run["leaves"]:
        if leaf["path"] == "root/review/correctness-and-tests":
            leaf["ref"] = {**leaf["ref"], "digest": "f" * 64}
    assert findings.leaf_axes(forged_agent_run, "root/review/correctness-and-tests") == frozenset(
        {"correctness-and-tests"}
    )

    for path, expected_axes in (
        ("root/review/structure-and-quality", "architecture, code-quality"),
        ("root/review/correctness-and-tests", "correctness, test-quality"),
    ):
        lines = _task_context._context_lines(run, path)
        joined = "\n".join(lines)
        assert f"Allowed axis values: {expected_axes}." in joined
        assert "dispositions" not in joined

    # P2 #3 regression: both dev-loop and troubleshoot-loop review leaves inherit the single-owner workspace contract.
    manifest_dir = state.root / "autopilot" / "runs" / run["run_id"] / "manifest"
    checked = workflows.inspect_manifest(manifest_dir, material=True)
    for instance in checked["composition"]["instances"]:
        if instance["kind"] == "agent" and instance["role"] == "reviewer":
            prompt = instance["prompt"]
            assert "workspace evidence overrides `static-only` for required checks" in prompt
            assert "zero-test exit-0 receipts" in prompt
            assert "revisions may substantiate a rebuttal on unchanged `HEAD`" in prompt
            assert "blocked repair stays `request-changes`" in prompt


def test_order_independent_preset_resolution_and_nested_compact_review_timeouts(tmp_path, monkeypatch):
    from fixtures.git_support import init_git_repo

    from ergora.autopilot.coordination import engine
    from ergora.autopilot.policy import profiles
    from ergora.configuration import projects
    from ergora.definitions import workflows
    from ergora.storage.state import State

    catalog = workflows.presets_by_id()
    compact_ref = next(ref for ref in catalog["engineering-review"]["workflows"] if ref["id"] == tiering.COMPACT_WORKFLOW_ID)
    dev_ref = catalog["dev-loop"]["root"]
    troubleshoot_ref = catalog["troubleshoot-loop"]["root"]

    # Reverse catalog order so workspace-loop presets appear BEFORE engineering-review.
    reversed_catalog = {k: catalog[k] for k in ("troubleshoot-loop", "dev-loop", "engineering-review")}
    for mapping in (catalog, reversed_catalog):
        assert workflows.preset_for_workflow(mapping, compact_ref)["id"] == "engineering-review"
        assert workflows.preset_for_workflow(mapping, dev_ref)["id"] == "dev-loop"
        assert workflows.preset_for_workflow(mapping, troubleshoot_ref)["id"] == "troubleshoot-loop"
        # P1 #1: workspace-loop presets reject shared child compact_ref as top-level root; engineering-review accepts it.
        assert workflows.preset_for_workflow(mapping, compact_ref, preset_id="dev-loop") is None
        assert workflows.preset_for_workflow(mapping, compact_ref, preset_id="troubleshoot-loop") is None
        assert workflows.preset_for_workflow(mapping, compact_ref, preset_id="engineering-review")["id"] == "engineering-review"
        assert workflows.preset_for_workflow(mapping, dev_ref, preset_id="dev-loop")["id"] == "dev-loop"
        assert workflows.preset_for_workflow(mapping, troubleshoot_ref, preset_id="troubleshoot-loop")["id"] == "troubleshoot-loop"
        assert workflows.preset_for_workflow_id(mapping, tiering.COMPACT_WORKFLOW_ID)["id"] == "engineering-review"
        assert workflows.preset_for_workflow_id(mapping, "ergora-dev-loop")["id"] == "dev-loop"
        assert workflows.preset_for_workflow_id(mapping, "ergora-troubleshoot-loop")["id"] == "troubleshoot-loop"

    monkeypatch.setattr(workflows, "presets_by_id", lambda: reversed_catalog)
    assert profiles._workflow_budget_kind(tiering.COMPACT_WORKFLOW_ID, None) == "review-leaves"
    assert profiles._workflow_budget_kind("ergora-dev-loop", None) == "workspace-loop"

    state = State(tmp_path / "state")
    root = workflows.install_preset(state, "dev-loop")["root"]
    definition = workflows.get(state, root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    previewed = workflows.preview(state.root, root["id"], root["version"], grant)
    leaves = [
        {"path": n["path"], "role": n["role"], "readonly_safe": not n["permissions"]["write"], "permissions": n["permissions"]}
        for n in previewed["instances"] if n["kind"] == "agent"
    ]
    cfg = profiles.normalize_config({"project": "demo", "workflow": "dev-loop", "goal": "Timeout resolution check"})
    for mapping in (catalog, reversed_catalog):
        policies = profiles.resolve_timeouts(cfg, leaves, previewed["instances"], mapping, "workspace-loop")
        assert policies["root/develop"]["leaf_timeout_seconds"]["value"] == 2400
        assert policies["root/review/structure-and-quality"]["leaf_timeout_seconds"]["value"] == 3600
        assert policies["root/review/correctness-and-tests"]["leaf_timeout_seconds"]["value"] == 3600

    # P1 #1 admission gate: attempting to admit compact as pinned root of dev-loop/troubleshoot-loop fails closed,
    # while standalone compact under engineering-review succeeds.
    repo = tmp_path / "repo"
    init_git_repo(repo, {"app.py": "VALUE = 1\n"})
    projects.create(state, "demo", repo)
    workflows.install_preset(state, "engineering-review")
    standalone = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": tiering.COMPACT_WORKFLOW_ID, "goal": "Standalone compact review"},
        options=engine.StartOptions(auto_advance=False),
    )
    assert standalone["workflow"]["preset"] == "engineering-review"
    assert standalone["workflow"]["id"] == tiering.COMPACT_WORKFLOW_ID

    for bad_preset in ("dev-loop", "troubleshoot-loop"):
        with monkeypatch.context() as mp:
            mp.setattr(
                engine,
                "_resolve_workflow",
                lambda _s, _c, _p, _w, _i, bp=bad_preset: (compact_ref["id"], compact_ref["version"], bp),
            )
            with pytest.raises(ValueError, match="Installed workflow differs from the pinned preset root"):
                engine.start_run(
                    state,
                    raw_config={"project": "demo", "workflow": bad_preset, "workspace_dir": str(repo), "goal": "Bad root"},
                    options=engine.StartOptions(auto_advance=False),
                )


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace loop requires Linux")
def test_dev_loop_2axis_parallel_split_verdict_auto_revises_and_approves_round2(tmp_path):
    from fixtures.git_support import commit_files, init_git_repo

    from ergora.autopilot.coordination import engine
    from ergora.configuration import projects
    from ergora.storage.state import State

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"counter.py": "EPOCH = 0\n"})
    projects.create(state, "demo", repo)
    seen: list[tuple[int, str]] = []
    writer_tasks: dict[int, str] = {}

    def runner(attempt: dict):
        rnd = attempt["round"]
        path = attempt["leaf"]["path"]
        seen.append((rnd, path))
        if path == "root/develop":
            writer_tasks[rnd] = attempt["task_text"]
            commit_files(repo, f"round {rnd}", {"counter.py": f"EPOCH = {rnd}\n"})
            return {"status": "succeeded", "result": {"summary": f"Committed round {rnd}"}}
        if rnd == 1 and path == "root/review/structure-and-quality":
            return {
                "status": "succeeded",
                "result": {
                    "summary": "Structure and quality clean",
                    "decision": "approve",
                    "artifacts": {"response": json.dumps({"findings": [], "evidence": ["counter.py clean"], "limitations": []})},
                },
            }
        if rnd == 1 and path == "root/review/correctness-and-tests":
            return {
                "status": "succeeded",
                "result": {
                    "summary": "Stale epoch check missing",
                    "decision": "request-changes",
                    "artifacts": {
                        "response": json.dumps({
                            "findings": [{
                                "axis": "correctness",
                                "severity": "P1",
                                "file": "counter.py",
                                "line": 1,
                                "summary": "Missing monotonic epoch guard",
                                "trigger": "Replay stale state update",
                                "fix": "Reject updates with epoch <= EPOCH",
                            }],
                            "evidence": ["checked counter.py:1"],
                            "limitations": [],
                        })
                    },
                },
            }
        return {
            "status": "succeeded",
            "result": {
                "summary": "Round 2 verified",
                "decision": "approve",
                "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified round 2"], "limitations": []})},
            },
        }

    run = engine.start_run(
        state,
        raw_config={
            "project": "demo",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Add monotonic epoch guard",
            "auto_accept": True,
            "budget": {"max_rounds": 3},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert run["status"] == "completed", run.get("stop_reason")
    assert run["round"] == 2
    assert set(seen) == {
        (1, "root/develop"),
        (1, "root/review/structure-and-quality"),
        (1, "root/review/correctness-and-tests"),
        (2, "root/develop"),
        (2, "root/review/structure-and-quality"),
        (2, "root/review/correctness-and-tests"),
    }
    assert "Missing monotonic epoch guard" in writer_tasks[2]
    verdicts = run["acceptance_report"]["review_verdicts"]
    assert len(verdicts) == 2
    assert all(row["verdict"] == "approve" and not row.get("review_contract_gap") for row in verdicts)
    assert all("review_contract_diagnostic" not in row for row in verdicts)
