"""Phase 1 tests for Positive-Gain RSI, Model-Upgrade Unhobbling, and Unified Custody."""

from __future__ import annotations

import io
import json
import secrets
import shutil
import sys
from time import monotonic

import pytest
from fixtures import git_support
from fixtures import workflow_support as wf

from ergora.configuration.catalog import DEFAULT_BINDINGS
from ergora.identity import canonical_json_bytes, sha256_bytes
from ergora.improvement import rsi_custody
from ergora.improvement import template_forge_eval as forge
from ergora.interfaces import cli
from ergora.interfaces.terminal import exp_cli
from ergora.operations import _opportunity_index, experience
from ergora.storage.state import State, now

_FAULT = forge.CaseSpec("fault", "1" * 64, "review_fault", {"required_defects": ["scope"]})
_CLEAN = forge.CaseSpec("clean", "2" * 64, "review_clean", protected=True)
_METERS = {"cost_micros": 10, "violations": []}


def _exp(state: State, capsys, *args, code: int = 0):
    actual = cli.main(["--home", str(state.root), "exp", *map(str, args), "--json"])
    captured = capsys.readouterr()
    assert actual == code, captured
    return json.loads(captured.out) if not code else captured.err


def _seed_project(state: State, folder, project_id: str = "demo") -> None:
    repo = folder / f"repo-{project_id}"
    git_support.init_git_repo(repo)
    doc = {
        "id": project_id,
        "schema_version": 1,
        "revision": 1,
        "repo": str(repo),
        "created": now(),
        "bindings": DEFAULT_BINDINGS,
    }
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?,?)", (project_id, json.dumps(doc)))


def _insert_run(
    state: State,
    run_id: str,
    *,
    project: str = "demo",
    workflow_id: str = "engineering-review",
    status: str = "completed",
    routes: list[dict] | None = None,
    elapsed_s: float = 30.0,
    stop_reason: str | None = None,
    manifest_digest: str | None = None,
    failure_event: bool = False,
) -> None:
    ts = now()
    doc = {
        "run_id": run_id,
        "project": project,
        "workflow": {"id": workflow_id, "version": "1.0.0"},
        "status": status,
        "execution_elapsed_seconds": elapsed_s,
        "stop_reason": stop_reason,
        "manifest_digest": manifest_digest or f"manifest-{run_id}",
        "admission": {
            "routes": routes or [{"tool": "codex", "model": "gpt-6.3-astra"}],
            "coverage": {"root_digest": "a" * 64},
        },
        "round": 1,
        "fencing_epoch": 1,
        "updated_at": ts,
    }
    with state.transaction() as db:
        db.execute(
            """INSERT INTO autopilot_runs(run_id, project, status, updated_at, document)
               VALUES (?,?,?,?,?)""",
            (run_id, project, status, ts, json.dumps(doc)),
        )
        ev1 = {
            "run_id": run_id,
            "seq": 1,
            "event": "run_started",
            "timestamp": ts,
            "details": {"workflow": workflow_id},
        }
        db.execute(
            "INSERT INTO autopilot_events(run_id, seq, event, timestamp, document) VALUES (?,?,?,?,?)",
            (run_id, 1, "run_started", ts, json.dumps(ev1)),
        )
        if failure_event:
            ev2 = {
                "run_id": run_id,
                "seq": 2,
                "event": "leaf_failed",
                "timestamp": ts,
                "details": {
                    "node": "root/audit",
                    "error_code": "output_invalid",
                    "failure_kind": "output_invalid",
                    "message": "malformed json",
                },
            }
            db.execute(
                "INSERT INTO autopilot_events(run_id, seq, event, timestamp, document) VALUES (?,?,?,?,?)",
                (run_id, 2, "leaf_failed", ts, json.dumps(ev2)),
            )


def _grader(monkeypatch, grade):
    def observe(self, work, output, request, timeout):
        assert "oracle" not in request and "cases" not in request["binding"]
        result = grade(request["arm"], request["case"], request["repeat"])
        return {"exit_code": 0, "stdout": json.dumps({**_METERS, **result}), "stderr": ""}

    monkeypatch.setattr(forge.HostRunner, "_observe", observe)


@pytest.fixture
def forge_builder(base):
    state, reviewer, folder = base
    _seed_project(state, folder, "demo")
    deps = folder / "deps"
    shutil.copytree(wf.EXAMPLES / "agents/architecture-reviewer", deps / "agent" / reviewer["digest"])

    build_seq = [0]

    def build(role: str, *, prompt: str = "Review the patch.", name: str = "review"):
        build_seq[0] += 1
        tag = f"{role}-{build_seq[0]}"
        doc = wf.definition(name, [wf.leaf("audit", reviewer)])
        raw = wf.write_bundle(folder / f"{tag}-bundle", doc, prompt)
        return forge.StagedWorkflow(raw, deps).stage(folder / tag, arm_id=role[0], role=role, grant=wf.grant())

    counter = [0]

    def make_runner():
        counter[0] += 1
        return forge.HostRunner((sys.executable, "-I", "-c", "print('{}')"), folder / f"host-{counter[0]}", 10)

    return state, build, make_runner, secrets.token_bytes(32)


def _manifest(arms: dict, runner: forge.HostRunner, cases=(_FAULT, _CLEAN), **options):
    defaults = {
        "run_id": "positive-rsi-exp",
        "objective": "Compare incumbent and challenger on held-out tasks",
        "environment": "cpu",
        "arms": {role: stage.digests() for role, stage in arms.items()},
        "cases": cases,
        "grant": wf.grant(),
        "grader_sha256": runner.grader_sha256(),
        "model_id": "gpt-6.3-astra",
        "routing_id": "codex",
        "reasoning_mode": "fixed",
        "effort": "high",
        "sampling": {"seed": 7},
        "budget_micros": 1000,
        "wall_seconds": 60,
        "head": "a" * 40,
        "leaf": "root/audit",
        "attempt": "try-1",
    }
    defaults.update(options)
    return forge.ComparisonManifest(**defaults)


# ---------------------------------------------------------------------------
# 1. Pure zero-I/O Opportunity Index Derivation
# ---------------------------------------------------------------------------


def test_derive_opportunities_covers_all_families_and_enforces_invariants():
    buckets = [
        {
            "workflow_id": "engineering-review",
            "scale_bucket": "small",
            "total": 4,
            "completed": 2,
            "status_counts": {"completed": 2, "failed": 2},
            "cache_metrics": {
                "cache_hit_rate": {
                    "complete": True,
                    "rate": 0.25,
                    "denominator_tokens": 50_000,
                    "observed_attempts": 4,
                },
            },
            "by_backend_model": [
                {"backend": "codex", "model": "gpt-6.2-sol", "attempts": 2},
                {"backend": "codex", "model": "gpt-6.3-astra", "attempts": 2},
            ],
            "outcome_normalized": {"failure_retries_per_completed_run": 1.0},
        },
        {
            # Incomplete cache_metrics must NOT trigger cache-hit efficiency opportunity
            "workflow_id": "incomplete-cache-wf",
            "scale_bucket": "small",
            "total": 2,
            "completed": 2,
            "status_counts": {"completed": 2},
            "cache_metrics": {
                "cache_hit_rate": {
                    "complete": False,
                    "rate": 0.05,
                    "denominator_tokens": 80_000,
                    "observed_attempts": 2,
                },
            },
            "by_backend_model": [{"backend": "codex", "model": "gpt-6.3-astra", "attempts": 2}],
            "outcome_normalized": {"failure_retries_per_completed_run": 0.0},
        },
    ]
    rows = [
        {
            "run_id": f"r{i}",
            "project": "demo",
            "workflow_id": "engineering-review",
            "scale_bucket": "small",
            "status": "completed",
            "active_agent_s": dur,
            "quality_escapes": 0,
            "review_blockers": 0,
            "summary": {"manifest_digest": f"m{i}"},
        }
        for i, dur in enumerate((10.0, 22.0, 35.0), start=1)
    ]
    surfaces = {
        "triage_advisories": {
            "high_byte_always_on_candidates": [
                {"id": "bloated-guide", "surface": "skill", "component_role": "guidance", "median_bytes": 4200, "median_prompt_share": 0.28, "inline_runs": 4},
                {"id": "critical-guard", "surface": "skill", "component_role": "safety_guard", "median_bytes": 5000, "median_prompt_share": 0.35, "inline_runs": 4},
            ],
            "offered_zero_citation_candidates": [
                {"id": "stale-index", "surface": "skill", "component_role": "guidance", "offered_runs": 5},
                {"id": "rare-safety-guard", "surface": "skill", "component_role": "safety_guard", "offered_runs": 5},
            ],
        },
        "tools": [
            {"tool_kind": "mcp", "tool_name": "read_file", "unique_read_bytes": 40_000, "repeated_read_bytes": 20_000, "observed_runs": 3},
        ],
    }
    audit = {
        "unobserved_in_window": [
            {"workflow_id": "engineering-review", "leaf": "root/audit", "grant": "exec:bash", "observed_runs": 0, "witness_run_ids": ["r1", "r2", "r3"]},
            {"workflow_id": "engineering-review", "leaf": "root/audit", "grant": "read:workspace", "observed_runs": 1, "witness_run_ids": ["r1", "r2", "r3"]},
        ],
    }

    report = _opportunity_index.derive_opportunities(buckets, surfaces, rows, audit=audit, project="demo")
    assert report["execution_authorized"] is False
    opps = report["opportunities"]
    target_ids = {o["target"]["id"] for o in opps}
    families = {o["family"] for o in opps}
    objectives = {o["objective"] for o in opps}

    assert families == {"assumption_revalidation", "recurring_execution_overhead", "efficient_success_pattern"}
    assert {"efficiency", "simplification", "reliability"} <= objectives
    assert "bloated-guide" in target_ids
    assert "stale-index" in target_ids
    assert "mcp:read_file" in target_ids
    assert "grant:root/audit:exec:bash" in target_ids
    assert "grant:root/audit:read:workspace" not in target_ids
    # Anti-Goodhart rare_guard_immunity: safety_guard must NEVER appear
    assert "critical-guard" not in target_ids
    assert "rare-safety-guard" not in target_ids
    # Incomplete cache telemetry must NEVER trigger cache opportunity
    assert "cache_prefix:incomplete-cache-wf:small" not in target_ids
    assert "cache_prefix:engineering-review:small" in target_ids

    # Every opportunity must answer all 4 required questions
    for opp in opps:
        assert opp["observed"] and opp["why_it_matters"] and opp["uncertainty"]
        assert opp["suggested_comparison"]["arms"] in (["incumbent", "simplified"], ["incumbent", "simplified", "proposed"])
        assert opp["suggested_comparison"]["predeclared_criteria"]
        assert opp["statistical_unit"]["eligible_runs"] >= 1

    # Objective filter & dismissal filter
    simp_only = _opportunity_index.derive_opportunities(buckets, surfaces, rows, audit=audit, project="demo", objective="simplification")
    assert simp_only["opportunities"] and all(o["objective"] == "simplification" for o in simp_only["opportunities"])
    first_key = simp_only["opportunities"][0]["opportunity_key"]
    after_dismiss = _opportunity_index.derive_opportunities(
        buckets, surfaces, rows, audit=audit, project="demo", objective="simplification", dismissed_keys={first_key},
    )
    dismissed_rows = [o for o in after_dismiss["opportunities"] if o["opportunity_key"] == first_key]
    assert len(dismissed_rows) == 1 and dismissed_rows[0]["dismissed"] is True
    assert after_dismiss["summary"]["dismissed"] == 1
    assert after_dismiss["summary"]["active"] == len(simp_only["opportunities"]) - 1

    with pytest.raises(ValueError, match="Unsupported improvement objective"):
        _opportunity_index.derive_opportunities(buckets, surfaces, rows, objective="invalid")


def test_heterogeneous_stable_model_pairing_does_not_false_fire_regime_shift(base):
    state, _, folder = base
    _seed_project(state, folder, "demo")
    # Every run uses the exact same heterogeneous pairing (Gemini + Codex) -> NOT a model shift!
    pair = [
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh"},
        {"tool": "codex", "model": "gpt-6.3-astra"},
    ]
    _insert_run(state, "a" * 16, routes=pair, elapsed_s=20.0)
    _insert_run(state, "b" * 16, routes=pair, elapsed_s=22.0)

    assert experience.advisory_hint(state, "b" * 16, project="demo") is None

    # Same invariant in derive_opportunities when per-run model_regimes are constant
    buckets = [{
        "workflow_id": "engineering-review",
        "scale_bucket": "small",
        "total": 2,
        "completed": 2,
        "status_counts": {"completed": 2},
        "by_backend_model": [
            {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "attempts": 2},
            {"backend": "codex", "model": "gpt-6.3-astra", "attempts": 2},
        ],
    }]
    rows = [
        {"run_id": "a" * 16, "project": "demo", "workflow_id": "engineering-review", "scale_bucket": "small",
         "status": "completed", "model_regimes": ["antigravity-cli/gemini-4-neon-xhigh", "codex/gpt-6.3-astra"]},
        {"run_id": "b" * 16, "project": "demo", "workflow_id": "engineering-review", "scale_bucket": "small",
         "status": "completed", "model_regimes": ["antigravity-cli/gemini-4-neon-xhigh", "codex/gpt-6.3-astra"]},
    ]
    rep = _opportunity_index.derive_opportunities(buckets, {}, rows, project="demo")
    assert not any(o["family"] == "assumption_revalidation" for o in rep["opportunities"])


def test_efficient_success_pattern_does_not_false_fire_on_single_task_retries():
    # 3 completed runs with wide timing variance, but ALL share the same manifest_digest (1 distinct task)
    rows = [
        {
            "run_id": f"retry-{i}",
            "project": "demo",
            "workflow_id": "review",
            "scale_bucket": "small",
            "status": "completed",
            "active_agent_s": dur,
            "quality_escapes": 0,
            "review_blockers": 0,
            "summary": {"manifest_digest": "same-task-root"},
        }
        for i, dur in enumerate((5.0, 15.0, 40.0), start=1)
    ]
    report = _opportunity_index.derive_opportunities([], {}, rows, project="demo")
    assert not any(o["family"] == "efficient_success_pattern" for o in report["opportunities"])


# ---------------------------------------------------------------------------
# 2. Inline Advisory Hint Precedence, Latency, Dismissal & Read-Only Safety
# ---------------------------------------------------------------------------


def test_advisory_hint_precedence_latency_dismissal_and_quiet_reads(base, capsys):
    state, _, folder = base
    _seed_project(state, folder, "demo")
    old_rid, new_rid = "1" * 16, "2" * 16
    _insert_run(state, old_rid, routes=[{"tool": "codex", "model": "gpt-6.2-sol"}], elapsed_s=45.0)
    _insert_run(state, new_rid, routes=[{"tool": "codex", "model": "gpt-6.3-astra"}], elapsed_s=15.0)

    db_path = state.root / "ergora.sqlite3"
    before = (db_path.stat().st_mtime_ns, db_path.read_bytes())

    t0 = monotonic()
    hint = experience.advisory_hint(state, new_rid, project="demo")
    elapsed_ms = (monotonic() - t0) * 1000.0
    assert hint is not None
    assert elapsed_ms < 85.0
    assert hint["kind"] == "opportunity"
    assert hint["objective"] == "simplification"
    assert hint["family"] == "assumption_revalidation"
    rendered = exp_cli.render_advisory(hint)
    assert "simplification/unhobbling opportunity" in rendered["summary"]
    assert "exp opportunities" in rendered["opportunities_command"]
    assert "--opportunity" in rendered["dismiss_command"]
    buf = io.StringIO()
    exp_cli.maybe_emit_advisory(state, {"run_id": new_rid, "project": "demo", "status": "completed"}, stream=buf)
    assert "RSI Positive Opportunity" in buf.getvalue()

    # Read-only guarantee: advisory_hint and exp opportunities leave SQLite completely untouched
    opp_report = _exp(state, capsys, "opportunities", "--project", "demo")
    assert opp_report["execution_authorized"] is False
    assert (db_path.stat().st_mtime_ns, db_path.read_bytes()) == before

    # Dismissing the positive opportunity via CLI (--opportunity alias) silences advisory_hint
    dismissed = _exp(
        state, capsys,
        "dismiss", "--project", "demo", "--opportunity", hint["opportunity_key"], "--run", new_rid, "--reason", "not now",
    )
    assert dismissed["cluster_key"] == hint["opportunity_key"]
    assert experience.advisory_hint(state, new_rid, project="demo") is None


def test_failure_cluster_always_preempts_positive_opportunity(base):
    state, _, folder = base
    _seed_project(state, folder, "demo")
    r1, r2 = "3" * 16, "4" * 16
    # Seed BOTH a model-regime shift (positive opportunity) AND a 2-run failure cluster
    _insert_run(state, r1, routes=[{"tool": "codex", "model": "gpt-6.2-sol"}], status="failed", failure_event=True)
    _insert_run(state, r2, routes=[{"tool": "codex", "model": "gpt-6.3-astra"}], status="failed", failure_event=True)

    hint = experience.advisory_hint(state, r2, project="demo")
    assert hint is not None
    assert hint.get("kind") != "opportunity"
    assert "cluster_key" in hint


# ---------------------------------------------------------------------------
# 3. 2-Arm Pure Subtraction, 3-Arm Anti-Bloat, Reliability & Unified Custody
# ---------------------------------------------------------------------------


def test_two_arm_pure_subtraction_verify_adopt_history_revert_and_dedup(forge_builder, monkeypatch):
    state, build, make_runner, key = forge_builder
    runner = make_runner()
    arms = {
        "incumbent": build("incumbent", prompt="Review the patch thoroughly with verbose legacy checklist. " * 20),
        "simplified": build("simplified", prompt="Review the patch."),
    }
    manifest = _manifest(arms, runner, improvement_objective="simplification")
    assert manifest.document()["improvement_objective"] == "simplification"

    def grade(_arm, case, _repeat):
        if case == "fault":
            return {"decision": "request-changes", "defects": ["scope"], "audited": True}
        return {"decision": "approve", "defects": [], "audited": True}

    _grader(monkeypatch, grade)
    archive = runner.compare(arms, manifest, key=key)
    receipt = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert receipt["winner_arm"] == "simplified"
    assert receipt["comparative_verdict"] == "parsimony_gain"
    # Cold replay from archive alone succeeds with 2-arm + improvement_objective
    forge.verify_host_check_receipt(archive, receipt, trusted_sha256=sha256_bytes(archive))

    inc_digest = arms["incumbent"].digests()["workflow_digest"]
    cand_digest = arms["simplified"].digests()["workflow_digest"]
    verified = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification",
        incumbent_digest=inc_digest,
        candidate_digest=cand_digest,
        archive_bytes=archive,
        trust_key=key,
    )
    assert verified["status"] == "eligible"
    assert verified["evidence_kind"] == "comparison"
    assert verified["winner_arm"] == "simplified"
    assert verified["comparative_verdict"] == "parsimony_gain"

    # Signed receipt recovery works
    recovered = rsi_custody.verification_receipt(state, optimization_id=verified["id"], expected_revision=verified["revision"])
    assert recovered == verified["verification_receipt"]

    # Explicit human adoption records immutable history
    adopted = rsi_custody.record_verification_and_adopt(
        state,
        optimization_id=verified["id"],
        expected_revision=verified["revision"],
        promotion=rsi_custody.Promotion(
            verification_receipt=verified["verification_receipt"],
            selected_digest=cand_digest,
            operator_approved=True,
        ),
    )
    assert adopted["status"] == "adopted"
    assert adopted["selected_digest"] == cand_digest

    history = rsi_custody.optimization_history(state, optimization_id=verified["id"])
    assert [row["status"] for row in history["revisions"]] == ["eligible", "adopted"]

    # Re-submitting the exact same archive fails closed as duplicate
    with pytest.raises(ValueError, match="already recorded"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification",
            incumbent_digest=inc_digest,
            candidate_digest=cand_digest,
            archive_bytes=archive,
            trust_key=key,
        )

    # Stale incumbent comparison with a fresh archive is rejected once head has moved to cand_digest
    r_stale = make_runner()
    manifest_stale = _manifest(arms, r_stale, improvement_objective="simplification", sampling={"seed": 99})
    archive_stale = r_stale.compare(arms, manifest_stale, key=key)
    with pytest.raises(ValueError, match="Incumbent changed since comparison"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification",
            incumbent_digest=inc_digest,
            candidate_digest=cand_digest,
            archive_bytes=archive_stale,
            trust_key=key,
        )

    # Revert restores incumbent cleanly
    reverted = rsi_custody.revert_adoption(
        state,
        optimization_id=adopted["id"],
        expected_revision=adopted["revision"],
        reason="smoke revert test",
    )
    assert reverted["status"] == "reverted"
    assert reverted["selected_digest"] == inc_digest

    # Re-submitting the reverted hypothesis with a fresh archive without a causal_discriminator fails closed
    with pytest.raises(ValueError, match="causal discriminator"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification",
            incumbent_digest=inc_digest,
            candidate_digest=cand_digest,
            archive_bytes=archive_stale,
            trust_key=key,
        )


def test_three_arm_anti_bloat_prefers_simplified_over_heavier_proposed(forge_builder, monkeypatch):
    state, build, make_runner, key = forge_builder
    runner = make_runner()
    arms = {
        "incumbent": build("incumbent", prompt="Medium prompt instructions. " * 15),
        "simplified": build("simplified", prompt="Concise."),
        "proposed": build("proposed", prompt="Medium prompt instructions. " * 10),
    }
    manifest = _manifest(arms, runner, improvement_objective="simplification")

    def grade(_arm, case, _repeat):
        if case == "fault":
            return {"decision": "request-changes", "defects": ["scope"], "audited": True}
        return {"decision": "approve", "defects": [], "audited": True}

    _grader(monkeypatch, grade)
    archive = runner.compare(arms, manifest, key=key)
    receipt = forge.host_check_receipt(archive, arms, manifest, key=key)
    # Both simplified and proposed beat incumbent on bytes, but simplified beats proposed!
    assert receipt["winner_arm"] == "simplified"
    assert receipt["comparative_verdict"] == "parsimony_gain"

    # Submitting heavier proposed arm when simplified won records status == "rejected"
    rejected_proposed = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification",
        incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms["proposed"].digests()["workflow_digest"],
        archive_bytes=archive,
        trust_key=key,
    )
    assert rejected_proposed["status"] == "rejected"
    assert rejected_proposed["winner_arm"] == "simplified"

    # Submitting the winning simplified arm from the same 3-arm comparison is eligible!
    eligible_simplified = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification",
        incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms["simplified"].digests()["workflow_digest"],
        archive_bytes=archive,
        trust_key=key,
    )
    assert eligible_simplified["status"] == "eligible"
    assert eligible_simplified["winner_arm"] == "simplified"


def test_reliability_objective_promotes_operational_completion_gain_and_keeps_infra_inconclusive(forge_builder, monkeypatch):
    state, build, make_runner, key = forge_builder
    runner = make_runner()
    arms = {
        "incumbent": build("incumbent", prompt="Review prompt A."),
        "proposed": build("proposed", prompt="Review prompt B."),
    }
    manifest = _manifest(arms, runner, improvement_objective="reliability")

    def grade_reliability(arm, case, _repeat):
        if case == "fault":
            if arm == "incumbent":
                # Arm-level operational timeout violation (grader exited 0)
                return {"decision": "request-changes", "defects": ["scope"], "audited": True, "violations": ["budget_timeout"]}
            return {"decision": "request-changes", "defects": ["scope"], "audited": True, "violations": []}
        return {"decision": "approve", "defects": [], "audited": True, "violations": []}

    _grader(monkeypatch, grade_reliability)
    archive = runner.compare(arms, manifest, key=key)
    receipt = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert receipt["winner_arm"] == "proposed"
    assert receipt["comparative_verdict"] == "reliability_gain"
    assert receipt["arm_summaries"]["incumbent"]["operational_completion_rate"] == 0.5
    assert receipt["arm_summaries"]["proposed"]["operational_completion_rate"] == 1.0

    verified = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="reliability",
        incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms["proposed"].digests()["workflow_digest"],
        archive_bytes=archive,
        trust_key=key,
    )
    assert verified["status"] == "eligible"
    assert verified["comparative_verdict"] == "reliability_gain"

    # Infrastructure crash/timeout must STILL remain inconclusive even under reliability objective
    # (unconfounded: proposed arm answers every case 100% correctly, varying ONLY incumbent infra crash!)
    def observe_infra_fail(self, work, output, request, timeout):
        if request["arm"] == "incumbent" and request["case"] == "fault":
            return {"exit_code": 1, "stdout": "", "stderr": "host runner crashed"}
        if request["case"] == "fault":
            return {"exit_code": 0, "stdout": json.dumps({**_METERS, "decision": "request-changes", "defects": ["scope"], "audited": True}), "stderr": ""}
        return {"exit_code": 0, "stdout": json.dumps({**_METERS, "decision": "approve", "defects": [], "audited": True}), "stderr": ""}

    monkeypatch.setattr(forge.HostRunner, "_observe", observe_infra_fail)
    r_infra = make_runner()
    infra_manifest = _manifest(arms, r_infra, improvement_objective="reliability", sampling={"seed": 42})
    infra_archive = r_infra.compare(arms, infra_manifest, key=key)
    infra_receipt = forge.host_check_receipt(infra_archive, arms, infra_manifest, key=key)
    assert infra_receipt["winner_arm"] is None
    assert infra_receipt["comparative_verdict"] == "inconclusive"
    infra_custody = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="reliability",
        incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms["proposed"].digests()["workflow_digest"],
        archive_bytes=infra_archive,
        trust_key=key,
    )
    assert infra_custody["status"] == "inconclusive"


def test_reliability_multi_repeat_intermittent_operational_failure(forge_builder, monkeypatch):
    state, build, make_runner, key = forge_builder
    runner = make_runner()
    arms = {
        "incumbent": build("incumbent", prompt="Review prompt A."),
        "proposed": build("proposed", prompt="Review prompt B."),
    }
    manifest = _manifest(arms, runner, improvement_objective="reliability", repeats=3, min_repeats=3)

    def grade_intermittent(arm, case, repeat):
        if case == "fault":
            # Incumbent fails operationally on 1 of 3 repeats -> paired quality deltas [+0.5, 0.0, 0.0]
            if arm == "incumbent" and repeat == 0:
                return {"decision": "request-changes", "defects": ["scope"], "audited": True, "violations": ["budget_timeout"]}
            return {"decision": "request-changes", "defects": ["scope"], "audited": True, "violations": []}
        return {"decision": "approve", "defects": [], "audited": True, "violations": []}

    _grader(monkeypatch, grade_intermittent)
    archive = runner.compare(arms, manifest, key=key)
    receipt = forge.host_check_receipt(archive, arms, manifest, key=key)
    assert receipt["winner_arm"] == "proposed"
    assert receipt["comparative_verdict"] == "reliability_gain"
    assert receipt["arm_summaries"]["incumbent"]["operational_completion"] == [5, 6]
    assert receipt["arm_summaries"]["proposed"]["operational_completion"] == [6, 6]

    verified = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="reliability",
        incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms["proposed"].digests()["workflow_digest"],
        archive_bytes=archive,
        trust_key=key,
    )
    assert verified["status"] == "eligible"


def test_comparison_custody_fail_closed_rejections(forge_builder, monkeypatch):
    state, build, make_runner, key = forge_builder
    arms = {
        "incumbent": build("incumbent", prompt="Long legacy prompt. " * 20),
        "simplified": build("simplified", prompt="Short."),
    }
    # 1. Missing predeclared objective on manifest -> rejected by custody
    r1 = make_runner()
    manifest_no_obj = _manifest(arms, r1)

    def grade_pass(_arm, case, _repeat):
        if case == "fault":
            return {"decision": "request-changes", "defects": ["scope"], "audited": True}
        return {"decision": "approve", "defects": [], "audited": True}

    _grader(monkeypatch, grade_pass)
    archive_no_obj = r1.compare(arms, manifest_no_obj, key=key)
    with pytest.raises(ValueError, match="improvement_objective must match predeclared objective"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification",
            incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
            candidate_digest=arms["simplified"].digests()["workflow_digest"],
            archive_bytes=archive_no_obj,
            trust_key=key,
        )

    # 2. Tampered archive bytes -> fails HMAC authentication
    r2 = make_runner()
    manifest_obj = _manifest(arms, r2, improvement_objective="simplification")
    archive = r2.compare(arms, manifest_obj, key=key)
    tampered = canonical_json_bytes({**json.loads(archive), "hmac": "0" * 64})
    with pytest.raises(ValueError, match="authentication failed"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification",
            incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
            candidate_digest=arms["simplified"].digests()["workflow_digest"],
            archive_bytes=tampered,
            trust_key=key,
        )

    # 3. Objective mismatch (declared capability, archive only showed parsimony_gain) -> rejected!
    r3 = make_runner()
    manifest_cap = _manifest(arms, r3, improvement_objective="capability")
    archive_cap = r3.compare(arms, manifest_cap, key=key)
    res_cap = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="capability",
        incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms["simplified"].digests()["workflow_digest"],
        archive_bytes=archive_cap,
        trust_key=key,
    )
    assert res_cap["status"] == "rejected"

    # 4. Protected clean control regression -> rejected!
    def grade_regressed(arm, case, _repeat):
        if case == "fault":
            return {"decision": "request-changes", "defects": ["scope"], "audited": True}
        # simplified false-blocks clean case!
        return {"decision": "request-changes" if arm == "simplified" else "approve", "defects": ["false"] if arm == "simplified" else [], "audited": True}

    _grader(monkeypatch, grade_regressed)
    r4 = make_runner()
    archive_reg = r4.compare(arms, _manifest(arms, r4, improvement_objective="simplification"), key=key)
    res_reg = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification",
        incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms["simplified"].digests()["workflow_digest"],
        archive_bytes=archive_reg,
        trust_key=key,
    )
    assert res_reg["status"] == "rejected"

    # 5. Unrelated candidate_digest not present in any challenger arm -> fails closed
    with pytest.raises(ValueError, match="does not contain candidate_digest"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification",
            incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
            candidate_digest="f" * 64,
            archive_bytes=archive,
            trust_key=key,
        )

    # 6. Shared dependency digest impersonation & no-op self-adoption -> fails closed
    shared_agent_digest = next(
        val for k, val in arms["incumbent"].digests()["product_inventory"].items() if k.startswith("agent/")
    )
    with pytest.raises(ValueError, match="must differ from incumbent"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification",
            incumbent_digest=shared_agent_digest,
            candidate_digest=shared_agent_digest,
            archive_bytes=archive,
            trust_key=key,
        )
    with pytest.raises(ValueError, match="does not contain candidate_digest"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification",
            incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
            candidate_digest=shared_agent_digest,
            archive_bytes=archive,
            trust_key=key,
        )

    # 7. Cross-target hijacking & unsupported file target -> fails closed
    with pytest.raises(ValueError, match="incumbent identity does not match"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "prod-deploy"},
            improvement_objective="simplification",
            incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
            candidate_digest=arms["simplified"].digests()["workflow_digest"],
            archive_bytes=archive,
            trust_key=key,
        )
    with pytest.raises(ValueError, match="Invalid comparison target"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "file", "id": "src/auth.py"},
            improvement_objective="simplification",
            incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
            candidate_digest=arms["simplified"].digests()["workflow_digest"],
            archive_bytes=archive,
            trust_key=key,
        )

    # 8. Strict non-string improvement_objective validation on ComparisonManifest
    with pytest.raises(ValueError, match="Unsupported improvement_objective"):
        _manifest(arms, make_runner(), improvement_objective=None).document()

    # 9. Bloated challenger with quality_gain MUST be rejected under simplification and efficiency!
    bloated_arms = {
        "incumbent": build("incumbent", prompt="Short."),
        "proposed": build("proposed", prompt="Much larger bloated prompt. " * 30),
    }

    def grade_bloated_quality_gain(arm, case, _repeat):
        cost = 50 if arm == "proposed" else 10
        if case == "fault":
            if arm == "proposed":
                return {"cost_micros": cost, "decision": "request-changes", "defects": ["scope"], "audited": True}
            return {"cost_micros": cost, "decision": "approve", "defects": [], "audited": True}
        return {"cost_micros": cost, "decision": "approve", "defects": [], "audited": True}

    _grader(monkeypatch, grade_bloated_quality_gain)
    for bad_obj in ("simplification", "efficiency"):
        rb = make_runner()
        arch_b = rb.compare(bloated_arms, _manifest(bloated_arms, rb, improvement_objective=bad_obj), key=key)
        res_b = rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective=bad_obj,
            incumbent_digest=bloated_arms["incumbent"].digests()["workflow_digest"],
            candidate_digest=bloated_arms["proposed"].digests()["workflow_digest"],
            archive_bytes=arch_b,
            trust_key=key,
        )
        assert res_b["status"] == "rejected"


def test_negative_hypothesis_dedup_independent_of_winner_arm_and_signed_tamper(forge_builder, monkeypatch):
    state, build, make_runner, key = forge_builder
    arms_3 = {
        "incumbent": build("incumbent", prompt="Medium prompt instructions. " * 15),
        "simplified": build("simplified", prompt="Concise."),
        "proposed": build("proposed", prompt="Medium prompt instructions. " * 10),
    }

    def grade_all_pass(_arm, case, _repeat):
        if case == "fault":
            return {"decision": "request-changes", "defects": ["scope"], "audited": True}
        return {"decision": "approve", "defects": [], "audited": True}

    _grader(monkeypatch, grade_all_pass)
    r3 = make_runner()
    arch_3 = r3.compare(arms_3, _manifest(arms_3, r3, improvement_objective="simplification"), key=key)
    # Record proposed as rejected when simplified wins
    rej = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification",
        incumbent_digest=arms_3["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms_3["proposed"].digests()["workflow_digest"],
        archive_bytes=arch_3,
        trust_key=key,
    )
    assert rej["status"] == "rejected"
    # Even a rejected comparison record can recover its signed receipt cleanly
    assert rsi_custody.verification_receipt(state, optimization_id=rej["id"], expected_revision=rej["revision"]) == rej["verification_receipt"]

    # Re-running 2-arm (incumbent vs proposed) where proposed wins MUST STILL be blocked by _allowed()!
    arms_2 = {"incumbent": arms_3["incumbent"], "proposed": arms_3["proposed"]}
    r2 = make_runner()
    arch_2 = r2.compare(arms_2, _manifest(arms_2, r2, improvement_objective="simplification"), key=key)
    with pytest.raises(ValueError, match="causal discriminator"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification",
            incumbent_digest=arms_2["incumbent"].digests()["workflow_digest"],
            candidate_digest=arms_2["proposed"].digests()["workflow_digest"],
            archive_bytes=arch_2,
            trust_key=key,
        )

    # Signed-field tamper detection in SQLite (both target mutation AND revision mutation)
    elig = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification",
        incumbent_digest=arms_3["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms_3["simplified"].digests()["workflow_digest"],
        archive_bytes=arch_3,
        trust_key=key,
    )
    # Alias digest (canonical_sha256(product_inventory)) MUST be rejected so negative-hypothesis dedup cannot be bypassed
    from ergora.identity import canonical_sha256 as _csha

    alias_inc = _csha(arms_3["incumbent"].digests()["product_inventory"])
    with pytest.raises(ValueError, match="incumbent identity does not match"):
        rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification",
            incumbent_digest=alias_inc,
            candidate_digest=arms_3["proposed"].digests()["workflow_digest"],
            archive_bytes=arch_3,
            trust_key=key,
        )

    # Cost-only quality_gain with equal prompt bytes/nodes MUST be rejected under simplification
    same_size_arms = {
        "incumbent": build("incumbent", prompt="Exact same byte count A."),
        "proposed": build("proposed", prompt="Exact same byte count B."),
    }

    def grade_cost_only_quality_gain(arm, case, _repeat):
        cost = 5 if arm == "proposed" else 50
        if case == "fault":
            return {"cost_micros": cost, "decision": "request-changes" if arm == "proposed" else "approve", "defects": ["scope"] if arm == "proposed" else [], "audited": True}
        return {"cost_micros": cost, "decision": "approve", "defects": [], "audited": True}

    _grader(monkeypatch, grade_cost_only_quality_gain)
    r_cost = make_runner()
    arch_cost = r_cost.compare(same_size_arms, _manifest(same_size_arms, r_cost, improvement_objective="simplification"), key=key)
    res_cost = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification",
        incumbent_digest=same_size_arms["incumbent"].digests()["workflow_digest"],
        candidate_digest=same_size_arms["proposed"].digests()["workflow_digest"],
        archive_bytes=arch_cost,
        trust_key=key,
    )
    assert res_cost["status"] == "rejected"

    # Mutating doc revision from 1 -> 2 in SQLite fails closed
    with state.transaction() as db:
        db.execute(
            "UPDATE optimizations SET document=json_set(document, '$.revision', 2) WHERE id=?",
            (elig["id"],),
        )
    with pytest.raises(ValueError, match="receipt binding mismatch"):
        rsi_custody.verification_receipt(state, optimization_id=elig["id"], expected_revision=2)

    # Restoring revision and mutating target fails closed
    with state.transaction() as db:
        db.execute(
            "UPDATE optimizations SET document=json_set(document, '$.revision', 1, '$.target.id', 'tampered-wf') WHERE id=?",
            (elig["id"],),
        )
    with pytest.raises(ValueError, match="receipt binding mismatch"):
        rsi_custody.verification_receipt(state, optimization_id=elig["id"], expected_revision=elig["revision"])


def test_comparison_exp_cli_full_lifecycle_including_assess_and_revert(forge_builder, monkeypatch, capsys, tmp_path):
    state, build, make_runner, key = forge_builder
    arms = {
        "incumbent": build("incumbent", prompt="Verbose legacy prompt. " * 20),
        "simplified": build("simplified", prompt="Concise."),
    }

    def grade_pass(_arm, case, _repeat):
        if case == "fault":
            return {"decision": "request-changes", "defects": ["scope"], "audited": True}
        return {"decision": "approve", "defects": [], "audited": True}

    _grader(monkeypatch, grade_pass)
    runner = make_runner()
    archive = runner.compare(arms, _manifest(arms, runner, improvement_objective="simplification"), key=key)
    inc_digest = arms["incumbent"].digests()["workflow_digest"]
    cand_digest = arms["simplified"].digests()["workflow_digest"]
    verified = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification",
        incumbent_digest=inc_digest,
        candidate_digest=cand_digest,
        archive_bytes=archive,
        trust_key=key,
    )

    receipt_path = tmp_path / "comparison-receipt.json"
    receipt = _exp(
        state, capsys,
        "receipt", "--id", verified["id"], "--expected-revision", verified["revision"], "--out", receipt_path,
    )
    assert receipt["evidence_kind"] == "comparison" and receipt["verdict"] == "eligible"

    adopted = _exp(
        state, capsys,
        "adopt", "--id", verified["id"], "--expected-revision", verified["revision"],
        "--verification", receipt_path, "--selected-digest", cand_digest, "--approve",
    )
    assert adopted["status"] == "adopted" and adopted["selected_digest"] == cand_digest

    # exp decisions & non-full exp history expose comparison metadata cleanly
    decisions = _exp(state, capsys, "decisions", "--project", "demo")["decisions"]
    assert any(d["id"] == adopted["id"] and d["evidence_kind"] == "comparison" for d in decisions)
    hist = _exp(state, capsys, "history", "--id", adopted["id"])
    assert hist["revisions"][0]["evidence_kind"] == "comparison"
    assert hist["revisions"][0]["improvement_objective"] == "simplification"

    # exp assess works cleanly on comparison adoptions (no crash on missing target_family_key)
    assessed = _exp(state, capsys, "assess", "--id", adopted["id"])
    assert assessed["status"] == "adopted"
    assert assessed["assessment"] == "insufficient_exposure"
    assert assessed["target_recurrences"] == 0

    # exp revert restores incumbent cleanly
    reverted = _exp(
        state, capsys,
        "revert", "--id", assessed["id"], "--expected-revision", assessed["revision"], "--reason", "cli revert check",
    )
    assert reverted["status"] == "reverted" and reverted["selected_digest"] == inc_digest


def test_bidirectional_dismissal_multi_project_isolation_and_guard_immunity(base, capsys):
    state, _, folder = base
    _seed_project(state, folder, "alpha")
    _seed_project(state, folder, "beta")

    # Project alpha has a genuine model-regime shift across 2 runs; project beta has a single stable model
    r_a1, r_a2 = "1" * 16, "2" * 16
    r_b1, r_b2 = "3" * 16, "4" * 16
    _insert_run(state, r_a1, project="alpha", workflow_id="review", routes=[{"tool": "codex", "model": "gpt-6.2-sol"}])
    _insert_run(state, r_a2, project="alpha", workflow_id="review", routes=[{"tool": "codex", "model": "gpt-6.3-astra"}])
    _insert_run(state, r_b1, project="beta", workflow_id="review", routes=[{"tool": "antigravity-cli", "model": "gemini-4-neon"}])
    _insert_run(state, r_b2, project="beta", workflow_id="review", routes=[{"tool": "antigravity-cli", "model": "gemini-4-neon"}])

    # Fast inline hint key MUST match deep `exp opportunities` key identically
    hint = experience.advisory_hint(state, r_a2, project="alpha")
    assert hint is not None and hint["kind"] == "opportunity"
    deep_alpha = _exp(state, capsys, "opportunities", "--project", "alpha")
    deep_keys = {o["opportunity_key"] for o in deep_alpha["opportunities"]}
    assert hint["opportunity_key"] in deep_keys

    # Project beta MUST NOT have any model-regime shift (even in project=None unfiltered report!)
    unfiltered = _exp(state, capsys, "opportunities")
    beta_shifts = [
        o for o in unfiltered["opportunities"]
        if o["project"] == "beta" and o["family"] == "assumption_revalidation"
    ]
    assert not beta_shifts
    assert all(o["project"] in {"alpha", "beta"} for o in unfiltered["opportunities"])

    # Explicit --run with unrelated run ID MUST be rejected (never silently substitute another witness)
    _exp(state, capsys, "dismiss", "--project", "alpha", "--opportunity", hint["opportunity_key"], "--run", r_b1, code=2)

    # Dismissing via inline key silences BOTH inline hint AND marks deep opportunity dismissed (even with project=None!)
    _exp(state, capsys, "dismiss", "--project", "alpha", "--opportunity", hint["opportunity_key"], "--run", r_a2, "--reason", "first")
    # Re-dismissing the same key is idempotent (can update reason)
    _exp(state, capsys, "dismiss", "--project", "alpha", "--opportunity", hint["opportunity_key"], "--run", r_a2, "--reason", "updated")
    assert experience.advisory_hint(state, r_a2, project="alpha") is None
    unfiltered_after = _exp(state, capsys, "opportunities")
    matching = [o for o in unfiltered_after["opportunities"] if o["opportunity_key"] == hint["opportunity_key"]]
    assert len(matching) == 1 and matching[0]["dismissed"] is True

    # Pure unit checks: early-stop heterogeneous subset, in-flight runs, guard grants, null escapes
    rep = _opportunity_index.derive_opportunities(
        buckets=[{
            "project": "alpha",
            "workflow_id": "het-review",
            "scale_bucket": "small",
            "total": 4,
            "completed": 1,
            "status_counts": {"completed": 1, "running": 3},
            "by_backend_model": [
                {"backend": "antigravity-cli", "model": "gemini-4-neon", "attempts": 2},
                {"backend": "codex", "model": "gpt-6.3-astra", "attempts": 1},
            ],
        }],
        surfaces={},
        rows=[
            {"run_id": "a1", "project": "alpha", "workflow_id": "het-review", "scale_bucket": "small", "status": "completed",
             "active_agent_s": 10.0, "quality_escapes": None, "incomplete_attempts": 0, "summary": {"manifest_digest": "m1"},
             "model_regimes": ["antigravity-cli/gemini-4-neon"]},
            {"run_id": "a2", "project": "alpha", "workflow_id": "het-review", "scale_bucket": "small", "status": "completed",
             "active_agent_s": 30.0, "quality_escapes": 0, "incomplete_attempts": 1, "summary": {"manifest_digest": "m2"},
             "model_regimes": ["antigravity-cli/gemini-4-neon", "codex/gpt-6.3-astra"]},
        ],
        audit={"unobserved_in_window": [
            {"project": "alpha", "workflow_id": "het-review", "leaf": "root/rollback_handler", "grant": "write:workspace",
             "observed_runs": 0, "witness_run_ids": ["a1", "a2", "a3"]},
            {"project": "alpha", "workflow_id": "het-review", "leaf": "root/audit", "grant": "capability:quarantine",
             "observed_runs": 0, "witness_run_ids": ["a1", "a2", "a3"]},
        ]},
        project="alpha",
    )
    assert rep["opportunities"] == []

    # Per-project surfaces_by_project partitioning + strict contributing_runs witness membership
    surf_rep = _opportunity_index.derive_opportunities(
        buckets=[],
        surfaces={},
        rows=[
            {"run_id": "a1", "project": "alpha", "workflow_id": "review", "scale_bucket": "small", "status": "completed", "summary": {"manifest_digest": "m1"}},
            {"run_id": "a2", "project": "alpha", "workflow_id": "review", "scale_bucket": "small", "status": "completed", "summary": {"manifest_digest": "m2"}},
            {"run_id": "b1", "project": "beta", "workflow_id": "review", "scale_bucket": "small", "status": "completed", "summary": {"manifest_digest": "m3"}},
        ],
        surfaces_by_project={
            "alpha": {
                "summary": {
                    "triage_advisories": {
                        "high_byte_always_on_candidates": [
                            {"id": "alpha-bloat", "surface": "skill", "component_role": "always_on_guidance",
                             "median_bytes": 5000, "median_prompt_share": 0.30, "inline_runs": 1},
                        ],
                    },
                    "tools": [],
                },
                "contributing_runs": {
                    "skills_inline": {"alpha-bloat": ["a1"]},
                    "skills_indexed": {},
                    "knowledge_offered": {},
                    "tools": {},
                },
            },
        },
    )
    assert len(surf_rep["opportunities"]) == 1
    opp = surf_rep["opportunities"][0]
    assert opp["project"] == "alpha"
    assert opp["statistical_unit"]["witness_run_ids"] == ["a1"]
    assert opp["statistical_unit"]["distinct_tasks"] == 1
