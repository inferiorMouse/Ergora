"""Offline ERG2 custody with synthetic attempt receipts and real child processes."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from fixtures import workflow_support

from ergora.autopilot.coordination import engine, observer_input
from ergora.configuration.catalog import DEFAULT_BINDINGS
from ergora.definitions import workflows
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.improvement import incident_clusters, rsi_feedback
from ergora.improvement import rsi_custody as rsi
from ergora.interfaces import cli
from ergora.interfaces.terminal import exp_cli
from ergora.operations import experience
from ergora.runtime import landlock
from ergora.runtime.process import processes
from ergora.storage.assets import inventory_tree
from ergora.storage.blobs import get_blob, put_blob, verify_blob
from ergora.storage.state import SCHEMA_VERSION, State, now

requires_landlock = pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_landlock().supported,
                                       reason="Linux Landlock verification")

_ROOT = Path(__file__).resolve().parents[1]
_NODE = "root/audit"
_FIRST = "a" * 16
_TARGET = "Transient review interruption"


def _cli(state, capsys, *args):
    assert cli.main(["--home", str(state.root), "exp", *map(str, args), "--json"]) == 0
    result = capsys.readouterr()
    assert not result.err
    return json.loads(result.out)


def _seed(state, rid, *, code=None, failure=None, workflow="review", retry=True):
    status = "failed" if failure else "completed"
    if code is not None:
        (state.root / rid).write_bytes(code)
    stamp = now()
    run = {"run_id": rid, "project": "demo", "workflow": {"id": workflow},
           "created_at": stamp, "status": status}
    with state.transaction() as db:
        db.execute("INSERT INTO autopilot_runs(run_id,project,status,document,updated_at) VALUES(?,?,?,?,?)",
                   (rid, "demo", status, json.dumps(run), stamp))
        for seq in range(1, 5 if failure and retry else 3):
            kind = "leaf_dispatched" if seq % 2 else ("leaf_failed" if failure else "leaf_completed")
            details = {"agent_run_id": rid + str((seq + 1) // 2), "node": _NODE, "round": 1}
            if kind == "leaf_dispatched":
                details["input_digest"] = canonical_sha256("same input")
            elif failure:
                details["error"] = failure
            event = {"event": kind, "details": details, "timestamp": stamp, "seq": seq, "run_id": rid}
            db.execute("INSERT INTO autopilot_events VALUES(?,?,?,?,?)", (rid, seq, kind, stamp, json.dumps(event)))


@pytest.fixture
def state(tmp_path, monkeypatch):
    state = State(tmp_path / "state")
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES(?,?)", ("demo", '{"id":"demo"}'))
    _seed(state, _FIRST, failure=_TARGET)

    def synthetic_receipts(state, rid, *, project):
        with state.connect() as db:
            rows = db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND event='leaf_failed'", (rid,))
            attempts = [{"attempt": json.loads(row[0])["details"]["agent_run_id"], "round": 1, "node": _NODE,
                         "verified": True, "status": "failed"} for row in rows]
        host = state.root / rid
        return {"attempts": attempts, "captures": [], "settlements": [], "completeness": "verified",
                "dispatched_leaves": [_NODE], "witnessed_code_digests": [sha256_bytes(host.read_bytes())] if host.exists() else [],
                "workflow_digest": sha256_bytes(b"workflow"), "workflow_digests": {"root": sha256_bytes(b"workflow")},
                "skill_digests": {_NODE: {"guide": sha256_bytes(b"skill")}}, "skill_sources": {_NODE: {"guide": "embedded"}},
                "artifact_ids": {sha256_bytes(b"workflow"): "review", sha256_bytes(b"skill"): "guide"}}

    monkeypatch.setattr(observer_input, "read_incident_projection", synthetic_receipts)
    return state


@pytest.fixture
def packet(state):
    return experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="one")


@pytest.fixture
def replay(tmp_path):
    before, after, verifier = (tmp_path / name for name in ("old", "new", "probe"))
    before.write_bytes(b"old")
    after.write_bytes(b"new")
    verifier.write_text("""import sys
from pathlib import Path
if not sys.flags.isolated:
    sys.exit(2)
sys.exit(int(Path(sys.argv[1]).read_bytes() == b'old'))
""")
    return rsi.CandidateReplay(verifier, before, after, True, 0)


def _proposal(packet, replay):
    group = next(g for g in packet["incidents"] if g["actionable"])
    return {"layer": "L4", "cluster_key": group["cluster_key"], "causal_signature": "identical reviewer retry",
            "target": {"kind": "file", "id": "autopilot retry diagnostic"}, "intervention_class": "repair",
            "canonical_intervention": {"action": "retain previous attempt under capacity pressure"},
            "applicability_scope": {"workflow": "review", "node": _NODE},
            "incumbent_digest": sha256_bytes(replay.before.read_bytes()),
            "sibling_sweep": "grep _without_retry_diagnostic in autopilot. One caller. Checked workspace, blind and wait."}


def _stage(state, packet, replay, **updates):
    proposal = {**_proposal(packet, replay), **updates}
    doc = rsi.reserve_triage(state, project="demo", packet=packet)
    return rsi.record_triage_decision(state, optimization_id=doc["id"], expected_revision=doc["revision"],
                                      decision_kind="RsiProposal", proposal=proposal,
                                      read_projection=observer_input.read_incident_projection)


def _verify(state, doc, replay):
    return rsi.verify_candidate_in_subprocess(state, optimization_id=doc["id"], expected_revision=doc["revision"],
                                              replay=replay)


def _submit(state, receipt, approve=True):
    return rsi.record_verification_and_adopt(state, optimization_id=receipt["optimization_id"],
        expected_revision=receipt["revision"], promotion=rsi.Promotion(receipt, receipt["selected_digest"], approve))


def _retry_replay(replay):
    # The original reviewer omitted the entire diagnostic when the full retry overflowed.
    replay.before.write_text(r"""import hashlib
from types import SimpleNamespace

def _fit_leaf_task(run, composition, leaf, context):
    opening = b"review"
    retry = run["node_states"].get(leaf["path"], {}).get("retry_context")
    diagnostic = b""
    if retry:
        diagnostic = (f"\nRetry Failure Diagnostic:\n- Retry Diagnostic: retrying round {run['round']} "
                      f"after failed attempt {retry['previous_run_id']} ({retry['reason']})\n").encode()
        if len(opening + diagnostic) > run["config"]["budget"]["max_prompt_bytes"]:
            diagnostic = b""
    digest = hashlib.sha256(diagnostic).hexdigest() if diagnostic else None
    return SimpleNamespace(content=opening + diagnostic, retry_diagnostic_sha256=digest)
""")
    replay.verifier.write_text(f"""import hashlib, runpy, sys
sys.path.insert(0, {str(_ROOT / 'src')!r})
from ergora.autopilot.attempts import _routing
from ergora.autopilot.prompts import _task_context
from ergora.autopilot.state import _projections
from ergora.definitions.workflows import PromptCapacityError

def capacity(run, composition, path, sizing, **kwargs):
    if len(sizing[0].content) > sizing[1]:
        raise PromptCapacityError("tight")

_routing._check_compiled_prompt_capacity = capacity
_routing._compiled_prompt_bytes = lambda composition, path, task: len(task.content)
_task_context._opening_task = lambda *args, **kwargs: _routing.LeafTask(b"review", None)
leaf = dict(path="audit", role="reviewer", depends_on=[])
ctx = dict(round=1, previous_run_id="0123456789abcdef"*2, reason="x"*180)
nodes = dict(audit=dict(retry_context=ctx)) if sys.argv[2] == "replay" else {{}}
run = dict(config=dict(budget=dict(max_prompt_bytes=150)), round=1, projection_policy=_projections.PROJECTION_POLICY_V1,
           node_states=nodes, initial_context={{}}, leaves=[leaf])
fit = runpy.run_path(sys.argv[1])["_fit_leaf_task"]
task = fit(run, {{}}, leaf, ([], {{}}, None))
if not nodes:
    sys.exit(0 if task.content == b"review" and task.retry_diagnostic_sha256 is None else 2)
run["config"]["budget"]["max_prompt_bytes"] = 1024
full = fit(run, {{}}, leaf, ([], {{}}, None))
if ctx["previous_run_id"].encode() not in full.content or len(full.content) <= 150:
    sys.exit(2)
if task.content == b"review" and task.retry_diagnostic_sha256 is None:
    sys.exit(1)
diagnostic = task.content[len(b"review"):]
valid = (task.content.startswith(b"review") and len(task.content) <= 150
         and diagnostic.split(b"attempt=")[-1].split(b" ")[0] == ctx["previous_run_id"].encode()
         and diagnostic.count(b"attempt=") == 1
         and hashlib.sha256(diagnostic).hexdigest() == task.retry_diagnostic_sha256)
sys.exit(0 if valid else 2)
""")
    return replace(replay, after=_ROOT / "src/ergora/autopilot/prompts/_tasks.py")


@requires_landlock
def test_cbug5_zero_gpu_pilot(state, tmp_path, capsys, replay):
    replay = _retry_replay(replay)
    clusters = _cli(state, capsys, "failures", "--project", "demo")["clusters"]
    assert any(c["taxonomy"] == "infra_host_defect" and c["actionable"] for c in clusters)
    packet = _cli(state, capsys, "inspect", "--run", _FIRST, "--milestone", "one", "--out", tmp_path, "--project", "demo")
    policy = tmp_path / "policy.json"
    policy.write_bytes(canonical_json_bytes({"campaign_budget": {"tokens": 200, "wall_seconds": 100},
        "decision": {"decision_kind": "RsiProposal", "proposal": _proposal(packet, replay)}}))
    args = ("triage", "--packet", tmp_path / "incident-packet.json", "--policy", policy, "--budget-ratio", "0.05")
    staged = _cli(state, capsys, *args)
    assert staged == _cli(state, capsys, *args, "--project", "demo")
    assert staged["budget"]["tokens"] == 10 and staged["budget"]["wall_seconds"] == 5
    assert staged["triage"] == {"mode": "task-mcp", "skill": "ergora-rsi-triage", "shell": False, "write": [], "network": []}
    assert staged["builder"] == {"preset": "dev-loop", "args": ["--no-advance"], "acceptance_args_required": True,
                                 "acceptance_isolation_args": ["--acceptance-isolation", "detached-worktree"],
                                 "auto_accept": False, "final_accept": "human", "acceptance_isolation": "detached-worktree"}
    assert staged["status"] == "proposed" and staged["layer"] == "L4" and not staged["execution_authorized"]
    assert json.loads(get_blob(state, staged["packet_blob"])) == packet
    receipt = _cli(state, capsys, "verify", "--id", staged["id"], "--expected-revision", staged["revision"],
                   "--before", replay.before, "--after", replay.after, "--verifier", replay.verifier,
                   "--reported-cost-complete", "--delta-cost", "0")
    assert receipt["exit_codes"] == {"before": 1, "after": 0, "control": 0}
    path = tmp_path / "receipt.json"
    path.write_bytes(canonical_json_bytes(receipt))
    oid, selected = staged["id"], receipt["selected_digest"]
    assert selected == sha256_bytes(replay.after.read_bytes())
    adopted = _cli(state, capsys, "adopt", "--id", oid, "--expected-revision", receipt["revision"],
                   "--verification", path, "--selected-digest", selected, "--approve")
    assert adopted["status"] == "adopted" and json.loads(get_blob(state, adopted["verification_blob"])) == receipt
    assert _cli(state, capsys, "decisions", "--project", "demo")["decisions"] == [adopted]
    _seed(state, "b"*16, code=replay.after.read_bytes(), workflow="other", failure=_TARGET)
    _seed(state, "c"*16, code=b"unrelated", failure=_TARGET)
    assess = ("assess", "--id", oid)
    empty = _cli(state, capsys, *assess)
    assert empty["status"] == "adopted" and empty["assessment"] == "insufficient_exposure"
    assert empty["eligible_exposures"] == 0 and empty["target_failure_rate"] is None
    _seed(state, "d"*16, code=replay.after.read_bytes())
    clean = _cli(state, capsys, *assess)
    assert clean["status"] == "observed" and clean["verified_completion_rate"] == 1
    _seed(state, "e"*16, code=replay.after.read_bytes(), failure=_TARGET)
    recurrence = _cli(state, capsys, *assess)
    assert recurrence["eligible_exposures"] == 2 and recurrence["target_failure_rate"] == 0.5
    assert recurrence["status"] == "demotion_recommended" and recurrence["selected_digest"] == selected
    reverted = _cli(state, capsys, "revert", "--id", oid, "--expected-revision", recurrence["revision"], "--reason", "recurrence")
    assert reverted["status"] == "reverted" and reverted["selected_digest"] == staged["incumbent_digest"]
    history = _cli(state, capsys, "history", "--id", oid)["revisions"]
    assert [v["status"] for v in history] == [
        "reserved", "diagnosing", "proposed", "building", "verifying", "verifying", "eligible", "adopted",
        "adopted", "observed", "demotion_recommended", "reverted",
    ]
    assert [v["revision"] for v in history] == list(range(1, reverted["revision"] + 1))
    with pytest.raises(ValueError, match="discriminator"):
        _stage(state, experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="retry"), replay)


@pytest.mark.parametrize(("options", "expected"), [
    ({"reported_cost_complete": False}, "inconclusive"), ({"delta_cost": -1}, "adopted"),
    ({"delta_cost": 2}, "rejected"), ({"delta_cost": 2, "path_b_authorized": True}, "rejected"),
    ({"delta_cost": 2, "ledger": {"incremental_cost": 2, "avoided_failure": _TARGET}}, "rejected"),
    ({"delta_cost": 2, "path_b_authorized": True, "ledger": {"incremental_cost": 2, "avoided_failure": _TARGET}}, "adopted"),
])
@requires_landlock
def test_promotion_ratchet(state, packet, replay, options, expected):
    proposal = _stage(state, packet, replay)
    receipt = _verify(state, proposal, replace(replay, **options))
    assert _submit(state, receipt)["status"] == expected


@requires_landlock
def test_no_implicit_adoption_or_modified_receipts(state, packet, replay):
    proposal = _stage(state, packet, replay)
    receipt = _verify(state, proposal, replay)
    for field in ("verifier_immutable", "child_process_isolated", "reported_cost_complete"):
        with pytest.raises(ValueError, match="verification"):
            _submit(state, {**receipt, field: False})
    with pytest.raises(ValueError, match="verification"):
        _submit(state, {**receipt, "selected_digest": "9"*64})
    eligible = _submit(state, receipt, False)
    assert eligible["status"] == "eligible" and "adopted_at" not in eligible
    promotion = rsi.Promotion(receipt, receipt["selected_digest"], True)
    args = {"optimization_id": proposal["id"], "expected_revision": eligible["revision"]}
    assert rsi.record_verification_and_adopt(state, **args, promotion=promotion)["status"] == "adopted"
    with pytest.raises(ValueError, match="revision"):
        rsi.record_verification_and_adopt(state, **args, promotion=promotion)


@requires_landlock
def test_modified_verifier_and_negative_history(state, packet, replay, monkeypatch):
    # The offline child cannot chmod. Simulate independent tampering before the host rechecks custody.
    run = processes.run

    def tamper(argv, output, *args, **kwargs):
        result = run(argv, output, *args, **kwargs)
        (output.parent / "verify.py").chmod(0o600)
        return result

    monkeypatch.setattr(processes, "run", tamper)
    staged = _stage(state, packet, replay)
    receipt = _verify(state, staged, replay)
    assert not receipt["verifier_immutable"] and _submit(state, receipt)["status"] == "rejected"
    other = experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="two")
    for invalid in (None, {}, {"kind": "mechanism_verified"}, {"kind": "later_run", "evidence_digest": "1"*64}):
        with pytest.raises(ValueError, match="discriminator|artifact digest"):
            _stage(state, other, replay, causal_discriminator=invalid)
    discriminator = {"kind": "prior_eval_defect", "evidence_digest": put_blob(state, b"verifier changed")}
    reopened = _stage(state, other, replay, causal_discriminator=discriminator)
    assert reopened["hypothesis_key"] == staged["hypothesis_key"] and reopened["id"] != staged["id"]


@requires_landlock
def test_reservation_seal_revision_and_crash_recovery(state, packet, replay):
    assert SCHEMA_VERSION == 2
    for bad in ({"execution_authorized": True}, {"incident_id": "0"*64}, {"packet_sha256": "0"*64}, {"project": "other"}):
        with pytest.raises(ValueError, match="incident"):
            rsi.reserve_triage(state, project="demo", packet={**packet, **bad})
    for ratio in (0, -1, 0.051, True, float("nan")):
        with pytest.raises(ValueError, match="budget"):
            rsi.reserve_triage(state, project="demo", packet=packet, policy={"budget_ratio": ratio})
    assert not rsi.list_optimizations(state)["decisions"]
    doc = rsi.reserve_triage(state, project="demo", packet=packet)
    assert doc == rsi.reserve_triage(state, project="demo", packet=packet)
    assert doc["id"] == rsi.optimization_id("demo", "one", packet["incident_id"], canonical_sha256({}))
    proposal = _stage(state, packet, replay)
    replay.verifier.write_text("import time\ntime.sleep(30)")
    with pytest.raises(TimeoutError, match="timed out"):
        rsi.verify_candidate_in_subprocess(state, optimization_id=doc["id"], expected_revision=proposal["revision"],
                                           replay=replay, timeout=0.2)
    recovered = rsi.reserve_triage(state, project="demo", packet=packet)
    assert recovered["status"] == "reconciliation_required" and recovered["interrupted"] == "verifying"
    assert recovered == rsi.reserve_triage(state, project="demo", packet=packet)
    assert recovered["verification_owner"]["pid"] == os.getpid()
    retried = rsi.reconcile_optimization(state, optimization_id=doc["id"], expected_revision=recovered["revision"],
                                         resolution="retry")
    assert retried["status"] == "reserved" and "verification_owner" not in retried


@pytest.mark.parametrize("case", [
    ("L1", "constraint", "template_evolution"), ("L2", "skill", "template_evolution"),
    ("L2", "tool", "code_repair"), ("L3", "topology", "template_evolution"),
])
def test_builder_selection(state, packet, replay, case):
    layer, kind, builder = case
    artifact = {"skill": b"skill", "tool": b"old"}.get(kind, b"workflow")
    target = {"kind": "file", "id": "retry"} if kind == "tool" else {"kind": artifact.decode(), "id": "guide" if kind == "skill" else "review"}
    staged = _stage(state, packet, replay, layer=layer, intervention_class=kind, target=target, incumbent_digest=sha256_bytes(artifact))
    assert staged["builder"]["builder_kind"] == builder


def test_target_kind_must_match_normalized_intervention(state, packet, replay):
    for kind in (None, 1, [], "skill"):
        with pytest.raises(ValueError, match="artifact kind"):
            _stage(state, packet, replay, artifact_kind=kind)
    with pytest.raises(ValueError, match="artifact kind"):
        _stage(state, packet, replay, artifact_kind=None, target={"kind": "bogus", "id": "retry"})
    with pytest.raises(ValueError, match="artifact kind"):
        _stage(state, packet, replay, layer="L2", intervention_class=" tool ",
               target={"kind": "skill", "id": "guide"}, incumbent_digest=sha256_bytes(b"skill"))
    proposal = _stage(state, packet, replay, layer="L2", intervention_class=" tool ")
    assert proposal["intervention_class"] == "tool" and proposal["artifact_kind"] == "file"
    assert proposal["builder"]["builder_kind"] == "code_repair"


def test_no_change_single_layer_and_key_stability(state, packet, replay):
    for layer in ("L5", ["L1", "L4"]):
        with pytest.raises(ValueError, match="layer"):
            _stage(state, packet, replay, layer=layer)
    doc = rsi.reserve_triage(state, project="demo", packet=packet)
    args = {"optimization_id": doc["id"], "expected_revision": doc["revision"], "decision_kind": "NoChange"}
    args["read_projection"] = observer_input.read_incident_projection
    with pytest.raises(ValueError, match="Expected NoChange"):
        rsi.record_triage_decision(state, **args, reason="skip")
    result = rsi.record_triage_decision(state, **args, reason="not_reproduced")
    assert result["status"] == "no_change" and "builder" not in result
    with pytest.raises(ValueError, match="revision"):
        rsi.record_triage_decision(state, **args, reason="already_fixed")
    change = {"action": "compact"}
    noisy = {**change, "run_id": "abc", "timestamp": now(), "description": "other words", "commit": "irrelevant"}
    assert rsi.hypothesis_key("same  cause", "retry", "tool", change, "review") == rsi.hypothesis_key(
        "same cause", "retry", "tool", noisy, "review")


@pytest.mark.parametrize(("error", "expected"), [
    ("without a verified task-mcp read receipt", "infra_agent_caused"),
    ("incomplete mandatory resource coverage", "infra_agent_caused"),
    ("missing task-mcp read receipt", "infra_agent_caused"),
    ("native process cleanup unconfirmed", "infra_host_defect"),
])
def test_production_failure_classes(state, error, expected):
    _seed(state, "f"*16, failure=error, retry=False)
    clusters = experience.cluster_failures(state)["clusters"]
    assert next(g for g in clusters if g["signature"] == error)["taxonomy"] == expected


def test_triage_selects_only_the_escalating_retry(state):
    ids = ["e" * 16, "f" * 16]
    for rid in ids:
        _seed(state, rid, failure="invalid tool")
    packet = experience.inspect_incidents(state, project="demo", run_ids=ids, milestone="one")
    group, = packet["incidents"]
    assert group["taxonomy"] == "infra_host_defect" and group["run_ids"] == ids
    refs = incident_clusters.verify_triage_evidence(
        state, packet, group["cluster_key"], read_projection=observer_input.read_incident_projection)
    assert refs == [ref["ref_id"] for ref in packet["evidence_refs"] if ref["key"] == 4]
    forged_family = canonical_sha256(["review", "infra_agent_caused", _NODE, "signature", "invalid tool"])
    group.update(taxonomy="infra_agent_caused", family_key=forged_family,
                 cluster_key=canonical_sha256(["demo", forged_family, None, None]))
    with pytest.raises(ValueError, match="Failure absent"):
        incident_clusters.verify_triage_evidence(
            state, packet, group["cluster_key"], read_projection=observer_input.read_incident_projection)


def test_triage_selector_freezes_its_original_inventory(tmp_path):
    skill = "ergora-rsi-triage"
    source = _ROOT / "src/ergora/data/presets/skills" / skill
    frozen = tmp_path / "frozen"
    workflows.stage_leaf_skills(frozen, {_NODE: [skill]}, indexed_leaves={_NODE})
    assert inventory_tree(frozen / skill) == inventory_tree(source)


@requires_landlock
def test_recovered_verification_and_superseded_rollback(state, packet, replay):
    first = _stage(state, packet, replay)
    receipt = _verify(state, first, replay)
    recovered = rsi.reserve_triage(state, project="demo", packet=packet)
    assert recovered["status"] == "verifying" and json.loads(get_blob(state, recovered["verification_blob"])) == receipt
    eligible = _submit(state, receipt, False)
    adopted = rsi.record_verification_and_adopt(state, optimization_id=first["id"], expected_revision=eligible["revision"],
        promotion=rsi.Promotion(receipt, receipt["selected_digest"], True))
    second = experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="next")
    replay.before.write_bytes(replay.after.read_bytes())
    replay.after.write_bytes(b"newer")
    replay.verifier.write_text(replay.verifier.read_text().replace("b'old'", "b'new'"))
    replacement = _stage(state, second, replay, canonical_intervention="remove source")
    updated = _submit(state, _verify(state, replacement, replay))
    assert updated["status"] == "adopted" and updated["previous_optimization_id"] == first["id"]
    third = experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="third")
    replay.before.write_bytes(b"newer")
    replay.after.write_bytes(b"new")
    replay.verifier.write_text(replay.verifier.read_text().replace("b'new'", "b'newer'"))
    latest = _submit(state, _verify(state, _stage(state, third, replay), replay))
    assert latest["selected_digest"] == adopted["selected_digest"] and latest["previous_optimization_id"] == updated["id"]
    with pytest.raises(ValueError, match="active"):
        experience.assess_adoption(state, optimization_id=first["id"])
    with pytest.raises(ValueError, match="active"):
        rsi.revert_adoption(state, optimization_id=first["id"], expected_revision=adopted["revision"], reason="late")
    prior = rsi.revert_adoption(state, optimization_id=latest["id"], expected_revision=latest["revision"], reason="failed")
    assert prior["selected_digest"] == updated["selected_digest"]
    restored = rsi.revert_adoption(state, optimization_id=updated["id"], expected_revision=updated["revision"], reason="failed")
    assert restored["selected_digest"] == adopted["selected_digest"]


def test_sealed_packet_cannot_upgrade_unverified_incident(state, packet, replay, monkeypatch):
    reserved = experience.triage_packet(state, packet=packet)
    assert reserved["status"] == "reserved" and reserved["triage"]["shell"] is False
    monkeypatch.setattr(observer_input, "read_incident_projection", lambda *a, **kw: {
        "attempts": [], "captures": [], "settlements": [], "completeness": "incomplete"})
    with pytest.raises(ValueError, match="verified source"):
        experience.triage_packet(state, packet=packet)
    incomplete = experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="unverified")
    with pytest.raises(ValueError, match="admitted"):
        _stage(state, incomplete, replay)
    assert experience.triage_packet(state, packet=incomplete)["reason"] == "insufficient_evidence"


@requires_landlock
def test_live_reservation_cannot_interrupt_verification(state, packet, replay, monkeypatch):
    staged = _stage(state, packet, replay)
    entered, release = Event(), Event()
    original = processes.run

    def wait(*args, **kwargs):
        entered.set()
        assert release.wait(30)
        return original(*args, **kwargs)

    monkeypatch.setattr(processes, "run", wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_verify, state, staged, replay)
        try:
            assert entered.wait(30)
            active, = rsi.list_optimizations(state)["decisions"]
            assert active["status"] == "verifying" and active["verification_owner"]["pid"] == os.getpid()
            assert active["verification_started_at"] < active["verification_lease_expires_at"]
            assert rsi.reserve_triage(state, project="demo", packet=packet) == active
        finally:
            release.set()
        receipt = future.result(timeout=60)
    assert receipt["revision"] == active["revision"] + 1 and _submit(state, receipt)["status"] == "adopted"


@pytest.mark.parametrize("defect", ["missing", "tampered"])
@requires_landlock
def test_discriminator_checks_full_cas_at_reopening_and_approval(state, packet, replay, defect):
    rejected = _verify(state, _stage(state, packet, replay), replace(replay, delta_cost=1))
    assert _submit(state, rejected)["status"] == "rejected"
    other = experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="two")
    raw = b"x" * 70000
    digest = put_blob(state, raw)
    path = state.root / "blobs" / digest[:2] / digest
    discriminator = {"kind": "mechanism_verified", "evidence_digest": digest}
    receipt = None
    for phase in ("reopen", "adopt"):
        path.chmod(0o600)
        if defect == "missing":
            path.unlink()
        else:
            path.write_bytes(raw[:-1] + b"y")
        with pytest.raises((ValueError, FileNotFoundError), match="digest mismatch|No such file"):
            if phase == "reopen":
                _stage(state, other, replay, causal_discriminator=discriminator)
            else:
                _submit(state, receipt)
        path.write_bytes(raw)
        if phase == "reopen":
            receipt = _verify(state, _stage(state, other, replay, causal_discriminator=discriminator), replay)
    assert _submit(state, receipt)["status"] == "adopted"


def _native_project(base, monkeypatch):
    state, reviewer, workspace = base
    repo = workspace / "repo"
    repo.mkdir()
    project = {"id": "demo", "schema_version": 1, "revision": 1, "repo": str(repo), "created": now(),
               "bindings": DEFAULT_BINDINGS}
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?,?)", ("demo", json.dumps(project)))
    workflow_support.imported(base, workflow_support.definition("review", [workflow_support.leaf("audit", reviewer)]))
    monkeypatch.setenv("PATH", str(workspace) + os.pathsep + os.environ["PATH"])
    program = workspace / "codex"
    program.write_text(f"""#!{sys.executable}
import json, pathlib, sys
task = sys.stdin.read()
print(json.dumps({{'type':'turn.completed','usage':{{'input_tokens':300,'output_tokens':40}}}}))
result = {{'summary':'Checked','decision':'approve','artifacts':{{'response':'Evidence'}}}}
if 'Break review' in task:
    result = {{}}
pathlib.Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text(json.dumps(result))
""")
    program.chmod(0o700)
    return state


def _native_run(state, version="1.0.0", *, success=False):
    config = {"project": "demo", "workflow": "review", "mode": "text-only", "goal": "Review" if success else "Break review",
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"},
              "workflow_version": version}
    run = engine.start_run(state, raw_config=config)
    if success:
        opts = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"])
        run = engine.decide_run(state, run["run_id"], "approve", opts)
    assert run["status"] == ("completed" if success else "failed"), run.get("stop_reason")
    return run


@pytest.mark.skipif(os.name == "nt", reason="Executable provider fixture")
def test_reservation_rechecks_disk_receipt_without_sqlite_drift(base, monkeypatch, replay):
    state = _native_project(base, monkeypatch)
    failed = [_native_run(state) for _ in range(2)]
    ids = [run["run_id"] for run in failed]
    packet = experience.inspect_incidents(state, project="demo", run_ids=ids, milestone="receipt")
    assert all("verified_attempts" not in item for item in packet["runs"])
    reserved = experience.triage_packet(state, packet=packet)
    assert reserved["status"] == "reserved"
    path = state.root / "runs" / failed[0]["node_states"][_NODE]["last_run_id"] / "stage-timing.json"
    path.chmod(0o600)
    path.write_bytes(b"{}")
    assert observer_input.read_incident_projection(state, ids[0], project="demo")["completeness"] == "incomplete"
    with state.connect() as db:
        for run in packet["runs"]:
            row = db.execute("""SELECT fencing_epoch, (SELECT max(seq) FROM autopilot_events WHERE run_id=?)
                                FROM autopilot_runs WHERE run_id=?""", (run["run_id"], run["run_id"])).fetchone()
            assert tuple(row) == (run["fencing_epoch"], run["latest_seq"])
    with pytest.raises(ValueError, match="Incident snapshot changed"):
        experience.record_triage_decision(state, optimization_id=reserved["id"], expected_revision=reserved["revision"],
                                          decision_kind="RsiProposal", proposal=_proposal(packet, replay))


@requires_landlock
def test_native_receipts_bind_incidents_and_downstream_completion(base, monkeypatch, replay):
    state = _native_project(base, monkeypatch)
    failed = [_native_run(state) for _ in range(2)]
    ids = [run["run_id"] for run in failed]
    packet = experience.inspect_incidents(state, project="demo", run_ids=ids, milestone="native")
    group = next((g for g in packet["incidents"] if g["decision"] == "admitted"), None)
    assert group, packet["incidents"]
    before = base[2] / "review-1.0.0"
    updated = workflows.inspect_bundle(before)["definition"]
    updated["version"] = "2.0.0"
    after = workflow_support.write_bundle(base[2] / "updated", updated, "Require a structured review.")
    replay = replace(replay, before=before, after=after)
    replay.verifier.write_text("import sys, pathlib\nsys.exit(int(not (pathlib.Path(sys.argv[1]) / 'instructions.md').exists()))")
    proposal = {**_proposal(packet, replace(replay, before=before / "workflow.json")), "causal_signature": group["signature"],
                "layer": "L1", "incumbent_digest": packet["runs"][0]["workflow_digest"],
                "target": {"kind": "workflow", "id": "review"}, "canonical_intervention": "require a structured review"}
    staged = experience.triage_packet(state, packet=packet, policy={"decision": {"decision_kind": "RsiProposal",
                                                                                 "proposal": proposal}})
    adopted = _submit(state, _verify(state, staged, replay))
    assert not adopted["activation_performed"] and not adopted["activation"]["installed"]
    assert workflows.import_bundle(state, after)["digest"] == adopted["selected_digest"]
    completed = _native_run(state, "2.0.0", success=True)
    assert experience.show_run(state, completed["run_id"])["workflow_digest"] == adopted["selected_digest"]
    assert experience.assess_adoption(state, optimization_id=adopted["id"])["verified_completion_rate"] == 1
    for run in (completed, *failed):
        path = state.root / "runs" / run["node_states"][_NODE]["last_run_id"] / "stage-timing.json"
        path.chmod(0o600)
        path.write_bytes(b"{}")
    damaged_metrics = experience.assess_adoption(state, optimization_id=adopted["id"])
    assert not damaged_metrics["eligible_exposures"] and damaged_metrics["verified_completion_rate"] is None
    _native_run(state, "2.0.0")
    assert experience.assess_adoption(state, optimization_id=adopted["id"])["verified_completion_rate"] == 0
    with pytest.raises(ValueError, match="verified source"):
        experience.triage_packet(state, packet=packet)
    damaged = experience.inspect_incidents(state, project="demo", run_ids=ids, milestone="native")
    assert all(g["decision"] != "admitted" for g in damaged["incidents"])


@pytest.mark.parametrize(("program", "codes"), [
    ("sys.exit(0)", (0, 0, 0)),
    ("raise RuntimeError('broken baseline')", None),
    ("sys.exit(int(sys.argv[2] == 'replay'))", (1, 1, 0)),
    ("sys.exit(int(old or sys.argv[2] == 'control'))", (1, 0, 1)),
])
@requires_landlock
def test_failed_replay_cannot_select_candidate(state, packet, replay, program, codes):
    incumbent = _submit(state, _verify(state, _stage(state, packet, replay), replay))
    second = experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="next")
    replay.before.write_bytes(b"new")
    replay.after.write_bytes(b"candidate")
    replay.verifier.write_text("import sys\nfrom pathlib import Path\nold = Path(sys.argv[1]).read_bytes() == b'new'\n" + program)
    proposal = _stage(state, second, replay)
    if codes is None:
        with pytest.raises(ValueError, match="baseline"):
            _verify(state, proposal, replay)
        status, revision = "reconciliation_required", proposal["revision"] + 3
    else:
        receipt = _verify(state, proposal, replay)
        assert receipt["exit_codes"] == dict(zip(("before", "after", "control"), codes, strict=True))
        assert _submit(state, receipt)["status"] == "rejected"
        status, revision = "rejected", receipt["revision"] + 1
    failed, previous = rsi.list_optimizations(state)["decisions"]
    assert previous == incumbent and (failed["status"], failed["revision"]) == (status, revision)
    assert "selected_digest" not in failed
    assert experience.assess_adoption(state, optimization_id=previous["id"])["selected_digest"] == previous["selected_digest"]


@pytest.mark.parametrize("defect", ["selection", "signature", "receipt", "key"])
@requires_landlock
def test_invalid_authentication_preserves_revision_and_owner(state, packet, replay, defect):
    incumbent = _submit(state, _verify(state, _stage(state, packet, replay), replay))
    second = experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="next")
    replay.before.write_bytes(b"new")
    replay.after.write_bytes(b"candidate")
    replay.verifier.write_text(replay.verifier.read_text().replace("b'old'", "b'new'"))
    receipt = _verify(state, _stage(state, second, replay), replay)
    current, previous = rsi.list_optimizations(state)["decisions"]
    if defect == "signature":
        current["key_blob"] = put_blob(state, b"wrong key")
        with state.transaction() as db:
            db.execute("UPDATE optimizations SET document=? WHERE id=?", (json.dumps(current), current["id"]))
    elif defect in ("receipt", "key"):
        digest = current["key_blob" if defect == "key" else "verification_blob"]
        with state.transaction() as db:
            db.execute("UPDATE artifact_blobs SET inline_blob=zeroblob(size) WHERE sha256=?", (digest,))
    selected = "0" * 64 if defect == "selection" else receipt["selected_digest"]
    promotion = rsi.Promotion(receipt, selected, True)
    with pytest.raises(ValueError, match="binding|signature|digest"):
        rsi.record_verification_and_adopt(state, optimization_id=current["id"], expected_revision=current["revision"],
                                          promotion=promotion)
    assert rsi.list_optimizations(state)["decisions"] == [current, incumbent]
    assert experience.assess_adoption(state, optimization_id=previous["id"])["selected_digest"] == previous["selected_digest"]


@pytest.mark.parametrize("resolution", ["abort", pytest.param("retry", marks=requires_landlock)])
def test_expired_verification_reconciliation(state, packet, replay, capsys, resolution):
    staged = _stage(state, packet, replay)
    expired = {**staged, "status": "verifying", "verification_owner": {"host": "remote", "nonce": "lost", "pid": 1},
               "verification_started_at": "2000-01-01T00:00:00+00:00", "verification_lease_expires_at": "2000-01-01T00:05:00+00:00"}
    with state.transaction() as db:
        db.execute("UPDATE optimizations SET document=? WHERE id=?", (json.dumps(expired), staged["id"]))
    interrupted = rsi.reserve_triage(state, project="demo", packet=packet)
    assert interrupted["status"] == "reconciliation_required"
    args = {"optimization_id": staged["id"], "expected_revision": interrupted["revision"]}
    with pytest.raises(ValueError, match="abort or retry"):
        rsi.reconcile_optimization(state, **args, resolution="approve")
    result = _cli(state, capsys, "reconcile", "--id", staged["id"], "--expected-revision", interrupted["revision"],
                  "--resolution", resolution)
    assert result["status"] == ("reserved" if resolution == "retry" else "rejected") and result["revision"] == interrupted["revision"] + 1
    with pytest.raises(ValueError, match="revision"):
        rsi.reconcile_optimization(state, **args, resolution="retry")
    if resolution == "retry":
        assert "verification_owner" not in result
        assert _submit(state, _verify(state, _stage(state, packet, replay), replay))["status"] == "adopted"


def test_read_only_verification_and_decision_inventory(state, packet):
    reservation = rsi.reserve_triage(state, project="demo", packet=packet)
    empty = put_blob(state, b"")
    raw = b"proof"
    digest = put_blob(state, raw)

    def files():
        return {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in state.root.glob("ergora.sqlite3*")}

    before = files()
    assert verify_blob(state, digest) == {"sha256": digest, "size": len(raw)}
    for invalid in (empty, "0" * 64):
        with pytest.raises(ValueError, match="artifact"):
            verify_blob(state, invalid)
    assert rsi.list_optimizations(state)["decisions"] == [reservation]
    assert files() == before


def test_only_budget_regression_surfaces_alongside_denials_and_provider_outages(state, packet):
    digest = sha256_bytes(b"measured")
    doc = {"project": "demo", "adopted_at": now(), "artifact_kind": "file", "selected_digest": digest, "applicability_scope": {},
           "cluster_key": packet["incidents"][0]["cluster_key"], "failure_classes": ["infra_host_defect"],
           "target_family_key": packet["incidents"][0]["family_key"]}
    for letter, error in zip("bcd", ("guard rejected", "gateway 503", "budget exhausted"), strict=True):
        _seed(state, letter * 16, code=b"measured", failure=error)
    metrics = incident_clusters.adoption_metrics(state, doc, None, observer_input.read_incident_projection)
    assert metrics["eligible_exposures"] == 3 and metrics["new_failure_classes"] == ["budget_exhausted"]
    record = rsi.reserve_triage(state, project="demo", packet=packet)
    assert experience.show_run(state, _FIRST)["decisions"] == [record]
    assert experience.show_run(state, "b" * 16)["decisions"] == []


def test_recovered_transport_retry_does_not_add_unknown_failure_class(state, packet):
    rid, digest = "c" * 16, sha256_bytes(b"measured")
    doc = {"project": "demo", "adopted_at": now(), "artifact_kind": "file", "selected_digest": digest, "applicability_scope": {},
           "cluster_key": packet["incidents"][0]["cluster_key"], "failure_classes": ["infra_host_defect"],
           "target_family_key": packet["incidents"][0]["family_key"]}
    _seed(state, rid, code=b"measured")
    with state.transaction() as db:
        db.execute("DELETE FROM autopilot_events WHERE run_id=? AND seq=2", (rid,))
        for seq, kind in enumerate(("leaf_failed", "transport_retry", "leaf_dispatched", "leaf_completed"), 2):
            details = {"agent_run_id": rid + ("1" if seq <= 3 else "2"), "node": _NODE, "round": 1}
            if kind == "leaf_failed":
                details["error"] = "connection reset"
            event = {"event": kind, "details": details, "timestamp": now(), "seq": seq, "run_id": rid}
            db.execute("INSERT INTO autopilot_events VALUES(?,?,?,?,?)", (rid, seq, kind, now(), json.dumps(event)))
    metrics = incident_clusters.adoption_metrics(state, doc, None, observer_input.read_incident_projection)
    assert metrics["eligible_exposures"] == 1 and metrics["verified_completion_rate"] == 1
    assert metrics["new_failure_classes"] == []


def test_recovered_cross_leaf_event_still_counts_during_acceptance_and_after_completion(state):
    rid, digest = "b" * 16, sha256_bytes(b"writer")
    family = canonical_sha256(["review", "behavioral", _NODE, "signature", "invalid response"])
    doc = {"project": "demo", "adopted_at": now(), "artifact_kind": "agent", "selected_digest": digest,
           "applicability_scope": {"node": "root/write"}, "target_family_key": family,
           "cluster_key": canonical_sha256(["demo", family, "1.0.0", "1" * 64]), "failure_classes": ["behavioral"]}
    _seed(state, rid)
    with state.transaction() as db:
        db.execute("""UPDATE autopilot_runs SET document=json_set(document, '$.workflow.version','2.0.0',
                   '$.admission.coverage.root_digest',?) WHERE run_id=?""", ("2" * 64, rid))
        db.execute("DELETE FROM autopilot_events WHERE run_id=?", (rid,))
        for seq, kind in enumerate(("leaf_dispatched", "leaf_completed", "leaf_dispatched", "leaf_failed",
                                    "leaf_dispatched", "leaf_completed"), 1):
            details = {"node": "root/write" if seq <= 2 else _NODE, "agent_run_id": str((seq + 1) // 2)}
            if kind == "leaf_failed":
                details["error"] = "invalid response"
            event = {"event": kind, "run_id": rid, "seq": seq, "details": details}
            db.execute("INSERT INTO autopilot_events VALUES(?,?,?,?,?)", (rid, seq, kind, now(), json.dumps(event)))

    def reader(*args, **kwargs):
        return {"outcome": {"has_revision_producer": True}, "completeness": "verified", "agent_digests": {"root/write": digest},
                "dispatched_leaves": ["root/write", _NODE], "attempts": [{"node": _NODE, "attempt": "2", "verified": True, "status": "failed"}]}

    for status in ("awaiting_acceptance", "completed"):
        with state.transaction() as db:
            db.execute("UPDATE autopilot_runs SET status=? WHERE run_id=?", (status, rid))
        metrics = incident_clusters.adoption_metrics(state, doc, [rid], reader)
        assert metrics["target_recurrences"] == metrics["target_evaluable"] == metrics["target_failure_rate"] == 1
        assert metrics["pending_exposures"] == int(status == "awaiting_acceptance")


def test_triage_rejects_missing_reader_before_reservation_or_decision(state, packet):
    with pytest.raises(TypeError, match="Expected an incident projection reader"):
        rsi.triage_packet(state, packet=packet, read_projection=None)
    with pytest.raises(TypeError, match="Expected an incident projection reader"):
        rsi.record_triage_decision(state, optimization_id="unused", expected_revision=1, decision_kind="NoChange",
                                   reason="not_reproduced", read_projection=None)
    with pytest.raises(TypeError, match="Expected an incident projection reader"):
        incident_clusters.verify_triage_evidence(state, packet, packet["incidents"][0]["cluster_key"], read_projection=None)
    assert not rsi.list_optimizations(state)["decisions"]


def test_feedback_capacity_preserves_replay_and_rejects_without_blob_writes(state, tmp_path):
    evidence = tmp_path / "evidence"
    evidence.write_bytes(b"original")
    verdicts = {_NODE: "approve"}

    def projection(local, rid, *, project):
        return {"project": project, "run_id": rid, "status": "failed", "fencing_epoch": 1, "completeness": "verified",
                "dispatched_leaves": [_NODE], "outcome": {"workflow_id": "review", "verdicts": verdicts}}

    def record(defect):
        return rsi_feedback.record(state, read_projection=projection, run_id=_FIRST, project="demo", leaf=_NODE,
                                   kind="false_approval", defect_class=defect, summary="Check", evidence_file=evidence)

    first = record("case0")
    evidence.write_bytes(b"x" * 70000)
    with pytest.raises(ValueError, match="Conflicting"):
        record("case0")
    verdicts["x" * 65536] = "approve"
    with pytest.raises(ValueError, match="64 KiB"):
        record("large")
    verdicts.pop("x" * 65536)
    with state.transaction() as db:
        for n in range(1, 999):
            body = {**first, "defect_class": f"case{n}"}
            del body["id"]
            key = "rsi:feedback:v1:" + canonical_sha256(body)
            db.execute("INSERT INTO optimizations VALUES (?,?,?)", (key, "demo", json.dumps({"id": key, **body})))
    evidence.write_bytes(b"original")
    last = record("case999")
    assert record("case999") == last
    evidence.write_bytes(b"y" * 70000)
    with pytest.raises(ValueError, match="inspection limit"):
        record("case1000")
    with state.connect() as db:
        assert db.execute("SELECT count(*) FROM optimizations").fetchone()[0] == 1000
        assert db.execute("SELECT count(*) FROM artifact_blobs").fetchone()[0] == 1
        assert rsi_feedback.inventory(db, _FIRST)
    assert not (state.root / "blobs").exists()
    with state.transaction() as db:
        db.execute("UPDATE autopilot_runs SET fencing_epoch=2")
        db.execute("DELETE FROM autopilot_events")
    with pytest.raises(ValueError, match="verified original receipts"):
        rsi_feedback.verified(state, _FIRST, projection)


@pytest.mark.parametrize("kind", ["code_repair", "template_evolution"])
def test_builder_arguments_bind_acceptance_only_with_command(state, capsys, monkeypatch, kind):
    builder = exp_cli._decision({"builder": {
        "builder_kind": kind, "execution_mode": "staged_no_advance", "isolation": "detached-worktree",
        "auto_accept": False, "final_accept": "human",
    }}, state.root)["builder"]
    calls = []

    def stage(*args, options, **kwargs):
        calls.append(options)
        return {"status": "ready"}

    monkeypatch.setattr(engine, "start_run", stage)
    command = ["--home", str(state.root), "workflow", "autopilot", "start", "config.json", *builder["args"]]
    assert cli.main(command) == 0
    assert not calls[-1].auto_advance and calls[-1].acceptance_command is None
    assert not calls[-1].human_gates
    assert builder["auto_accept"] is False and builder["final_accept"] == "human"
    command.extend(builder["acceptance_isolation_args"])
    assert cli.main(command) == 2
    assert capsys.readouterr().err and calls[-1].acceptance_command is None
    assert cli.main([*command, "--acceptance-arg", "pytest"]) == 0
    assert calls[-1].acceptance_command == {"argv": ["pytest"], "isolation": "detached-worktree"}
