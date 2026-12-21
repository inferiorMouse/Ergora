"""Generated resource deliveries, blind inputs and durable Autopilot transitions."""

import base64
import hashlib
import json
import sys
from dataclasses import dataclass
from itertools import cycle, pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fixtures.autopilot_support import install_job_workflow
from fixtures.workflow_support import make_base

import ergora.agents.mcp.audit as mcp_audit
from ergora.agents.mcp.view import ResourceView
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy._types import AutopilotConflictError
from ergora.autopilot.state import _events, _projections, _records, _store, external_ops
from ergora.runtime.jobs import JobHandle
from ergora.storage.git import GitChange, classify_change_path
from ergora.storage.state import owner_epoch

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import example, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule  # noqa: E402

unit = settings(deadline=None, derandomize=True, max_examples=50)
text = st.one_of(st.text(max_size=64), st.text("Ab9 \t\r\n中文🙂🧭", max_size=64))
SKILL = "definitions/agent/reader/1.0.0/skills/guide"
URI = SKILL + "/note.txt"


@unit
@given(text, st.lists(st.integers(1, 64), min_size=1, max_size=12))
@example("A中\r\n🙂", [1])
def test_utf8_byte_pages_reassemble_exactly(value, widths):
    raw = value.encode("utf-8")
    source = {"instance": "root/read", "resource_id": "guide", "path": "skills/guide", "uri": SKILL,
              "definition": {"kind": "agent", "id": "reader", "version": "1.0.0", "digest": "a" * 64}}
    entry = {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw), "sources": [source],
             "content_base64": base64.b64encode(raw).decode("ascii")}
    scope = {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "a" * 32, "input_digest": "b" * 64,
             "instance": "root/read", "tools": ["list", "read"], "files": {URI: entry}, "max_response_bytes": 4096}
    result = bytearray()
    with ResourceView(scope) as view:
        for width in cycle(widths):
            offset = len(result)
            page = view.read(URI, offset, width)
            expected = raw[offset:offset + width]
            assert page["offset"] == offset and page["size"] == len(raw)
            if page["encoding"] == "utf-8":
                chunk = page["content"].encode("utf-8")
            else:
                # An exact byte window can start or end inside a code point.
                assert page["encoding"] == "base64"
                with pytest.raises(UnicodeDecodeError):
                    expected.decode("utf-8")
                chunk = base64.b64decode(page["content"], validate=True)
            assert chunk == expected
            result.extend(chunk)
            assert page["eof"] == (len(result) == len(raw))
            if page["eof"]:
                assert page["next_offset"] is None
                break
            assert page["next_offset"] == len(result)
    assert result.decode("utf-8") == value


@unit
@given(st.integers(1, 24), st.data())
def test_continuous_delivery_rejects_each_single_byte_gap(size, data):
    payload = {"size": size, "sha256": hashlib.sha256(bytes(size)).hexdigest()}
    scope = {"exhaustive_ingestion": [URI], "files": {URI: {**payload, "sources": [{"uri": SKILL}]}}}
    cuts = sorted({0, size, *data.draw(st.sets(st.integers(0, size), max_size=6))})
    parts = list(pairwise(cuts))
    # Reorder whole chunks and add a possibly overlapping, redundant delivery.
    start = data.draw(st.integers(0, size - 1))
    parts.append((start, data.draw(st.integers(start + 1, size))))
    delivered = data.draw(st.permutations(parts))

    def verify(intervals):
        events = [{"method": "tools/call", "tool": "read", "success": True,
                   "read": {**payload, "uri": URI, "offset": lo, "bytes": hi - lo}} for lo, hi in intervals]
        return mcp_audit.verify_reads(scope, "".join(json.dumps(row) + "\n" for row in events).encode())

    assert verify(delivered)["attachments"][URI] == {**payload, "covered_bytes": size}
    for hole in range(size):
        remaining = [(left, right) for lo, hi in delivered
                     for left, right in ((lo, min(hi, hole)), (max(lo, hole + 1), hi)) if left < right]
        with pytest.raises(mcp_audit.IncompleteResourceCoverageError) as error:
            verify(remaining)
        assert error.value.missing == [{"uri": URI, "size": size, "covered_bytes": size - 1, "missing_bytes": 1}]
        # Older failure receipts recorded the contiguous prefix up to the same hole.
        prefix = {"uri": URI, "size": size, "covered_bytes": hole, "missing_bytes": size - hole}
        assert error.value.verified_failure({"missing_resources": [prefix]})["missing_resources"] == [prefix]


component = st.text(st.characters(exclude_characters="/\0", exclude_categories=("Cs",)), min_size=1,
                    max_size=16).filter(lambda s: s not in {".", ".."})
folders = st.lists(st.one_of(component, st.sampled_from(["docs", ".github", "tests", "__tests__", "generated"])),
                   max_size=5)
code_suffix = st.sampled_from([
    "py", "pyi", "js", "jsx", "ts", "tsx", "mjs", "cjs", "go", "rs", "java", "kt", "kts", "scala", "c", "cc", "cpp",
    "cxx", "h", "hh", "hpp", "cs", "rb", "php", "swift", "sh", "cu", "cuh", "Py", "Js", "Cpp", "CU",
])


@unit
@given(folders, component, st.sampled_from(["", "license_", "License-", "README.", "Dockerfile."]), code_suffix)
@example(["docs"], "check", "License-", "pY")
@example([".github"], "check", "", "Sh")
def test_change_paths_and_renames(parts, stem, prefix, suffix):
    path = "/".join([*parts, stem])
    assert classify_change_path(path) in {"prod_code", "test", "docs_config", "generated_or_lock"}
    code = "/".join([*parts, f"{prefix}{stem}.{suffix}"])
    category = classify_change_path(code)
    assert category in {"prod_code", "test", "generated_or_lock"}
    if category != "generated_or_lock":
        assert classify_change_path("src/tests/" + code) == "test"
    assert classify_change_path("generated/" + code) == "generated_or_lock"
    pure = GitChange("100644", "100644", "a" * 40, "a" * 40, "R", b"old", code.encode(), 0, 0)
    assert pure.category == "rename_only"
    assert pure._replace(new="b" * 40, added=1).category == category
    assert pure._replace(after="100755").category == category


@unit
@given(text, st.recursive(text | st.integers() | st.none(), lambda child: st.lists(child, max_size=3)
                          | st.dictionaries(text, child, max_size=3), max_leaves=10), st.booleans())
def test_blind_problem_brief_keeps_only_allowed_facts(goal, history, nested):
    forbidden = dict.fromkeys(("incumbent", "incumbent_config", "incumbent_digest", "incumbent_flags", "launch_args",
                               "launch_command", "launch_script", "author_narrative", "author_rationale",
                               "author_confidence", "advisory_observations", "author_notes", "confidence",
                               "check_receipts", "checks", "suggested_findings", "authority_effect", "diagnostic",
                               "certifies_candidate", "host_check_receipts", "provenance"), history)
    fields = ("hard_constraints", "measured_target", "relevant_physics_summary")
    extended_fields = ("profile_summary", "roofline_gap", "runtime_stack", "falsified_leads")
    facts = {key: [{"limit": goal, **forbidden}] for key in fields}
    extended_facts = {key: [{"limit": goal, **forbidden}] for key in extended_fields}
    extra = {"candidate_subject": history, "prior_review": history, **forbidden, **facts, **extended_facts}
    if nested:
        extra = {"problem_brief": extra, "hard_constraints": history}
    run = {"initial_context": {"goal": goal, "extra": extra}, "round_history": [history]}
    lines = _projections.render_blind_problem_brief_lines(run)
    assert [line for line in lines[:-1] if line] == [_projections.BLIND_BRIEF_HEADING]
    expected = {key: [{"limit": goal}] for key in fields}
    assert json.loads(lines[-1]) == ({**expected, "objective": goal} if goal else expected)
    admitted = _projections.problem_brief_facts({**facts, **extended_facts, **forbidden})
    assert admitted == {key: [{"limit": goal}] for key in (*fields, *extended_fields)}


@dataclass
class Operation:
    identity: str
    epoch: int
    status: str = "waiting_external"
    handle: str | None = None


class RunMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.temp = TemporaryDirectory()
        base = make_base(Path(self.temp.name))
        self.state = base[0]
        workflow = install_job_workflow(base, "local", agents=False)
        request = {"command": [sys.executable, "-V"], "timeout_seconds": 10, "detached": True}
        config = {"project": "demo", "workflow": workflow["id"], "goal": "Measure",
                  "inputs": {"extra": {"request": request}}}
        options = engine.StartOptions(auto_advance=False, allowed_tools=("job.local",))
        self.run = engine.start_run(self.state, raw_config=config, options=options)
        self.directory = self.state.root / "autopilot" / "runs" / self.run["run_id"]
        self.events = ["run_started", "round_started"]
        self.epoch = 1
        self.stopped = False
        self.operations: dict[str, Operation] = {}
        self.sent: list[str] = []

    @initialize()
    def pending_intent(self):
        # Start with an unacknowledged intent so STOP can race its resolution.
        self.begin("first", False)

    @rule()
    def save(self):
        previous = self.run.copy()
        self.run = _store.save_run_state(self.directory, self.run, changes=[("saved", {})])
        self.epoch += 1
        self.events.append("saved")
        with pytest.raises(_records.StaleEpochError):
            _store.save_run_state(self.directory, previous, changes=[("stale", {})])

    @rule()
    def append(self):
        _events.append_event(self.directory, "observed", {})
        self.events.append("observed")

    @rule()
    def stop(self):
        _store.write_stop_flag(self.directory, self.run["run_id"], "operator request")
        self.stopped = True
        self.events.append("stop_requested")
        for patch, event in (({}, "leaf_dispatched"), ({"status": "completed"}, "completed"),
                             ({"decision_history": [{"action": "approve"}]}, "decision")):
            with pytest.raises(AutopilotConflictError, match="STOP"):
                _store.save_run_state(self.directory, {**self.run, **patch}, changes=[(event, {})])

    @rule(key=st.sampled_from(["first", "second", "third"]), send=st.booleans())
    def begin(self, key, send):
        digest = hashlib.sha256(key.encode()).hexdigest()
        request = external_ops.ExternalRequest(run_id=self.run["run_id"], leaf_path="root/measure",
                    attempt_id=digest[:32], operation_key=key, request_digest=digest, provider="local")

        def submit(operation_key):
            self.sent.append(operation_key)
            return JobHandle("local", request["attempt_id"], "job", key)

        def reserve():
            return external_ops.begin_external_operation(self.state, **request, owner_epoch=owner_epoch(),
                                                         fencing_epoch=self.epoch)

        if self.stopped and key not in self.operations:
            with pytest.raises(ValueError, match="STOP"):
                reserve()
            return
        if key not in self.operations:
            if send:
                before = self.sent.copy()
                op = external_ops.job_submit(self.state, **request, fencing_epoch=self.epoch, submit=submit)
                assert self.sent == [*before, key]
                self.operations[key] = Operation(op["op_id"], self.epoch + 1, "running_external", key)
            else:
                self.operations[key] = Operation(reserve()["op_id"], self.epoch)
        original = reserve()
        assert original["op_id"] == self.operations[key].identity
        before = self.sent.copy()
        assert external_ops.job_submit(self.state, **request, fencing_epoch=self.epoch, submit=submit) == original
        assert self.sent == before
        request["request_digest"] = "f" * 64
        with pytest.raises(ValueError, match="digest"):
            reserve()

    @precondition(lambda self: any(op.status == "waiting_external" for op in self.operations.values()))
    @rule()
    def bind(self):
        key, op = next((k, v) for k, v in self.operations.items() if v.status == "waiting_external")
        external_ops.bind_external_handle(self.state, op.identity, external_handle=key, fencing_epoch=op.epoch)
        op.status, op.handle = "running_external", key
        op.epoch += 1
        with pytest.raises(ValueError, match="epoch"):
            external_ops.bind_external_handle(self.state, op.identity, external_handle="late", fencing_epoch=op.epoch - 1)

    @precondition(lambda self: any(op.status.startswith(("waiting", "running")) for op in self.operations.values()))
    @rule(action=st.sampled_from(["attach", "confirm_absent", "abandon"]))
    def resolve(self, action):
        key, op = next((k, v) for k, v in self.operations.items() if v.status.startswith(("waiting", "running")))
        if op.status == "running_external":
            action = "abandon"
        elif action != "abandon":
            external_ops.reconcile_external_operation(self.state, op.identity, object())
            op.epoch += 1
        external_ops.resolve_external_operation(self.state, op.identity, action=action,
                                               handle=key if action == "attach" else None)
        if action == "attach":
            op.handle = key
        op.status = {"attach": "running_external", "confirm_absent": "confirmed_absent", "abandon": "abandoned"}[action]
        op.epoch += 1
        self.events.append("external_operation_resolved")

    @invariant()
    def durable_state(self):
        assert self.run["fencing_epoch"] == self.epoch
        assert len(self.sent) == len(set(self.sent))
        with self.state.connect() as db:
            assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert [row[0] for row in db.execute("PRAGMA integrity_check")] == ["ok"]
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            epoch, status, raw = db.execute("SELECT fencing_epoch, status, document FROM autopilot_runs").fetchone()
            assert (epoch, status) == (self.epoch, "running")
            assert not json.loads(raw)["decision_history"]
            rows = db.execute("SELECT seq, event, document FROM autopilot_events ORDER BY seq").fetchall()
            assert [(seq, event) for seq, event, _ in rows] == list(enumerate(self.events, 1))
            assert all(json.loads(doc)["seq"] == seq for seq, _, doc in rows)
            ops = db.execute("SELECT operation_key, op_id, fencing_epoch, state, external_handle FROM external_operations").fetchall()
            assert len(ops) == len(self.operations)
            for key, identity, epoch, status, handle in ops:
                uid = json.loads(handle)["uid"] if handle and handle.startswith("{") else handle
                assert self.operations[key] == Operation(identity, epoch, status, uid)

    def teardown(self):
        try:
            self.durable_state()
        finally:
            self.temp.cleanup()


TestAutopilot = RunMachine.TestCase
TestAutopilot.settings = settings(deadline=None, derandomize=True, max_examples=20, stateful_step_count=15)
