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


# ---------------------------------------------------------------------------
# 4. Phase A Stress-Test Defect & Blind-Spot Regressions
# ---------------------------------------------------------------------------


def test_defect_01_non_keyword_safety_skill_metadata_preserves_rare_guard_immunity(base, tmp_path):
    from ergora.definitions import skills as skill_defs
    from ergora.evidence import surface_facts
    from ergora.operations import rsi_observability, surface_telemetry

    state, _, folder = base
    _seed_project(state, folder, "guardproj")

    skill_dir = tmp_path / "secret-redactor"
    skill_dir.mkdir()
    skill_text = (
        "---\n"
        "name: secret-redactor\n"
        "description: Mandatory credential redaction check before publishing output.\n"
        "activation: index\n"
        "metadata:\n"
        "  component_role: safety_guard\n"
        "  guard: true\n"
        "---\n\n"
        "# Secret Redactor\n\n"
        "Scan every diff and receipt for leaked tokens or keys.\n"
    )
    (skill_dir / "SKILL.md").write_text(skill_text, encoding="utf-8")

    parsed = skill_defs.parse_metadata(skill_text)
    assert parsed["metadata"] == {"component_role": "safety_guard", "guard": True}
    imported = skill_defs.import_bundle(state, "guardproj", skill_dir)
    assert imported["metadata"] == {"component_role": "safety_guard", "guard": True}

    # Invalid metadata shapes fail closed cleanly
    with pytest.raises(ValueError, match="Skill metadata must be a mapping"):
        skill_defs.parse_metadata("---\nname: bad-meta\ndescription: Bad\nmetadata: [1, 2]\n---\nBody\n")

    # Surface facts sanitization preserves closed-enum component_role and guard on skills
    sanitized = surface_facts._sanitize_skills([{
        "name": "secret-redactor",
        "digest": imported["digest"],
        "delivery": "indexed",
        "rendered_bytes": 120,
        "component_role": "safety_guard",
        "guard": True,
    }])
    assert sanitized is not None and sanitized[0]["component_role"] == "safety_guard" and sanitized[0]["guard"] is True

    # 1. Indexed zero-citation check via State lookup in SurfaceFold.observe_autopilot_run()
    fold_indexed = surface_telemetry.SurfaceFold()
    for idx in range(1, 5):
        rid = f"d1a{idx:013x}"
        ts = now()
        run_doc = {
            "run_id": rid,
            "project": "guardproj",
            "workflow": {"id": "guard-wf", "version": "1.0.0"},
            "status": "completed",
            "round": 1,
            "fencing_epoch": 1,
            "manifest_digest": f"m-d1-{idx}",
            "updated_at": ts,
            "admission": {
                "routes": [{"tool": "codex", "model": "gpt-6.3-astra"}],
                "coverage": {"root_digest": "a" * 64},
                "project_skill_index": {
                    "root/develop": [{"name": "secret-redactor", "digest": imported["digest"], "uri_prefix": f"definitions/shared-skills/secret-redactor/{imported['digest']}"}],
                },
            },
            "leaves": [{"path": "root/develop", "role": "implementer", "permissions": {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": []}}],
        }
        snap = {"run_id": rid, "project": "guardproj", "workflow_id": "guard-wf", "status": "completed", "manifest_digest": f"m-d1-{idx}", "latest_seq": 2, "fencing_epoch": 1}
        classification = surface_telemetry.classify_run_events([
            {"event": "leaf_dispatched", "details": {"node": "root/develop", "agent_run_id": f"a-{idx}", "round": 1}, "timestamp": ts},
            {"event": "leaf_completed", "details": {"node": "root/develop", "agent_run_id": f"a-{idx}", "round": 1, "elapsed_seconds": 5.0}, "timestamp": ts},
        ], {"root/develop": run_doc["leaves"][0]}, run=run_doc)
        fold_indexed.observe_autopilot_run(
            state, snap, run_doc, complete=True, leaves={"root/develop": run_doc["leaves"][0]},
            classification=classification, observed_attempts={}, attempt_tokens={}, attempt_incomplete={}, quality_escapes=0,
        )
        fold_indexed._skill("secret-redactor", imported["digest"], "project").read_coverage_observed_runs.add(("guardproj", rid))
    surf_indexed = fold_indexed.summarize()
    assert surf_indexed["skills"][0]["component_role"] == "safety_guard"
    triage_idx = surf_indexed["triage_advisories"]
    assert [c["id"] for c in triage_idx["rare_guard_exempt"]] == ["secret-redactor"]
    assert triage_idx["offered_zero_citation_candidates"] == []
    assert triage_idx["high_byte_always_on_candidates"] == []

    # 2. High-byte inline safety guard skill (>4KB) is ALSO immune via load_skill_directory_metadata / metadata
    fold_inline = surface_telemetry.SurfaceFold()
    fold_inline.load_skill_directory_metadata(skill_dir, revision=imported["digest"], source_kind="project")
    for idx in range(1, 4):
        fold_inline._observe_skill_structures(
            ("guardproj", f"r-in-{idx}"),
            [{"name": "secret-redactor", "digest": imported["digest"], "delivery": "inline", "rendered_bytes": 6500, "source_bytes": 6500}],
            total_prompt_bytes=20_000,
        )
    surf_inline = fold_inline.summarize()
    triage_in = surf_inline["triage_advisories"]
    assert [c["id"] for c in triage_in["rare_guard_exempt"]] == ["secret-redactor"]
    assert triage_in["high_byte_always_on_candidates"] == []
    assert triage_in["offered_zero_citation_candidates"] == []
    assert _opportunity_index.derive_opportunities([], surf_inline, [], project="guardproj")["opportunities"] == []
    assert rsi_observability.positive_opportunities(state, project="guardproj")["opportunities"] == []


def test_defect_02_budget_timeouts_fast_and_deep_parity_and_dismissal(base):
    from ergora.operations import rsi_observability

    state, _, folder = base
    _seed_project(state, folder, "timeoutproj")
    r1, r2 = "a1" + "0" * 14, "a2" + "0" * 14
    _insert_run(state, r1, project="timeoutproj", workflow_id="budget-wf", status="failed", stop_reason="budget_exhausted:wall_seconds")
    _insert_run(state, r2, project="timeoutproj", workflow_id="budget-wf", status="expired", stop_reason=None)

    hint = experience.advisory_hint(state, r2, project="timeoutproj")
    deep = rsi_observability.positive_opportunities(state, project="timeoutproj", workflow="budget-wf")
    assert hint is not None and hint["objective"] == "reliability"
    assert len(deep["opportunities"]) == 1
    opp = deep["opportunities"][0]
    assert opp["objective"] == "reliability"
    assert opp["target"]["id"] == "reliability:budget-wf"
    assert opp["metrics"]["budget_timeouts"] == 2
    assert opp["opportunity_key"] == hint["opportunity_key"]

    rsi_observability.dismiss_advisory(state, project="timeoutproj", cluster_key=hint["opportunity_key"], run_id=r2, reason="parity check")
    assert experience.advisory_hint(state, r2, project="timeoutproj") is None
    deep_after = rsi_observability.positive_opportunities(state, project="timeoutproj", workflow="budget-wf")
    assert deep_after["opportunities"][0]["dismissed"] is True


def test_defect_03_custom_runner_does_not_falsely_flag_unused_shell_grant(base):
    from datetime import UTC, datetime, timedelta

    from ergora.operations import rsi_observability

    state, _, folder = base
    _seed_project(state, folder, "customproj")
    write_shell = {"read": ["workspace", "definitions"], "write": ["workspace"], "shell": True, "network": []}
    read_only = {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}
    het_routes = [
        {"path": "root/develop", "tool": "codex", "model": "gpt-6.3-astra"},
        {"path": "root/review", "tool": "antigravity-cli", "model": "gemini-4-neon-xhigh"},
    ]
    base_dt = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    for idx in range(1, 5):
        rid = f"c3{idx:014x}"
        t0 = base_dt + timedelta(hours=idx)
        t1 = t0 + timedelta(seconds=20)
        doc = {
            "run_id": rid,
            "project": "customproj",
            "workflow": {"id": "healthy-nc00", "version": "1.0.0"},
            "status": "completed",
            "execution_elapsed_seconds": 20.0,
            "manifest_digest": f"m-c3-{idx}",
            "created_at": t0.isoformat(),
            "started_at": t0.isoformat(),
            "finished_at": t1.isoformat(),
            "updated_at": t1.isoformat(),
            "round": 1,
            "fencing_epoch": 1,
            "initial_context": {"context_files": ["a.py"]},
            "admission": {"routes": het_routes, "coverage": {"root_digest": "b" * 64}},
            "leaves": [
                {"path": "root/develop", "role": "implementer", "depends_on": [], "permissions": write_shell},
                {"path": "root/review", "role": "reviewer", "depends_on": ["root/develop"], "review_requirement": "required", "permissions": read_only},
            ],
            "node_states": {
                "root/develop": {"workspace_receipt": {"round_diff_stat": "1 file changed", "git_status_short": [" M a.py"], "evidence_paths": []}},
            },
        }
        evs = [
            ("run_started", {"workflow": "healthy-nc00"}, 0.0),
            ("leaf_dispatched", {"node": "root/develop", "agent_run_id": f"c3-{idx}-d", "round": 1, "used_custom_runner": True}, 0.5),
            ("leaf_completed", {"node": "root/develop", "agent_run_id": f"c3-{idx}-d", "round": 1, "elapsed_seconds": 12.0}, 12.5),
            ("leaf_dispatched", {"node": "root/review", "agent_run_id": f"c3-{idx}-r", "round": 1, "used_custom_runner": True}, 13.0),
            ("leaf_completed", {"node": "root/review", "agent_run_id": f"c3-{idx}-r", "round": 1, "elapsed_seconds": 6.0, "verdict": "approve"}, 19.0),
        ]
        with state.transaction() as db:
            db.execute(
                "INSERT INTO autopilot_runs(run_id, project, status, updated_at, document) VALUES (?,?,?,?,?)",
                (rid, "customproj", "completed", t1.isoformat(), json.dumps(doc)),
            )
            for seq, (ename, details, off) in enumerate(evs, start=1):
                ets = (t0 + timedelta(seconds=off)).isoformat()
                db.execute(
                    "INSERT INTO autopilot_events(run_id, seq, event, timestamp, document) VALUES (?,?,?,?,?)",
                    (rid, seq, ename, ets, json.dumps({"run_id": rid, "seq": seq, "event": ename, "timestamp": ets, "details": details})),
                )

    deep = rsi_observability.positive_opportunities(state, project="customproj", workflow="healthy-nc00")
    assert deep["opportunities"] == []
    assert experience.advisory_hint(state, f"c3{4:014x}", project="customproj") is None


def test_passive_rsi_blind_spots_bs01_bs02_bs05_bs06_and_zero_noise_controls():
    # BS-01: 6-stage serial waterfall (>=4 leaves, serial_chain_depth >= 4, >=50% readonly)
    bs01_rows = [
        {
            "run_id": f"bs01-{i}", "project": "demo", "workflow_id": "six-stage", "scale_bucket": "small",
            "status": "completed", "leaf_count": 6, "readonly_leaf_count": 4, "serial_chain_depth": 6,
            "summary": {"manifest_digest": f"m-bs01-{i}"},
        }
        for i in range(1, 3)
    ]
    bs01_rep = _opportunity_index.derive_opportunities([], {}, bs01_rows, project="demo")
    assert [(o["family"], o["objective"], o["target"]["id"], o["suggested_comparison"]["arms"]) for o in bs01_rep["opportunities"]] == [
        ("recurring_execution_overhead", "simplification", "topology:six-stage", ["incumbent", "simplified"]),
    ]

    # BS-01 negative control: 4-leaf parallel review (serial_chain_depth == 1) -> ZERO false positives
    parallel_rows = [
        {
            "run_id": f"par-{i}", "project": "demo", "workflow_id": "orthogonal-review", "scale_bucket": "small",
            "status": "completed", "leaf_count": 4, "readonly_leaf_count": 4, "serial_chain_depth": 1,
            "summary": {"manifest_digest": f"m-par-{i}"},
        }
        for i in range(1, 4)
    ]
    assert _opportunity_index.derive_opportunities([], {}, parallel_rows, project="demo")["opportunities"] == []

    # BS-02: advisory review_requirement (2 runs) AND same-regime 0-rejection echo review (3 runs)
    bs02_adv_rows = [
        {
            "run_id": f"bs02a-{i}", "project": "demo", "workflow_id": "adv-wf", "scale_bucket": "small",
            "status": "completed", "has_writer_and_reviewer": True, "weakened_review_requirement": True,
            "same_writer_reviewer_regime": False, "reviewer_completed": True, "review_requests": 0,
            "summary": {"manifest_digest": f"m-bs02a-{i}"},
        }
        for i in range(1, 3)
    ]
    bs02_adv = _opportunity_index.derive_opportunities([], {}, bs02_adv_rows, project="demo")
    assert [(o["family"], o["objective"], o["target"]["id"], o["suggested_comparison"]["arms"]) for o in bs02_adv["opportunities"]] == [
        ("assumption_revalidation", "capability", "review_independence:adv-wf", ["incumbent", "simplified", "proposed"]),
    ]

    bs02_echo_rows = [
        {
            "run_id": f"bs02e-{i}", "project": "demo", "workflow_id": "echo-wf", "scale_bucket": "small",
            "status": "completed", "has_writer_and_reviewer": True, "weakened_review_requirement": False,
            "same_writer_reviewer_regime": True, "reviewer_completed": True, "review_requests": 0,
            "summary": {"manifest_digest": f"m-bs02e-{i}"},
        }
        for i in range(1, 4)
    ]
    bs02_echo = _opportunity_index.derive_opportunities([], {}, bs02_echo_rows, project="demo")
    assert [o["target"]["id"] for o in bs02_echo["opportunities"]] == ["review_independence:echo-wf"]

    # BS-02 negative control: heterogeneous writer/reviewer with required gate -> ZERO false positives
    bs02_healthy = [
        {
            "run_id": f"bs02h-{i}", "project": "demo", "workflow_id": "healthy-wf", "scale_bucket": "small",
            "status": "completed", "has_writer_and_reviewer": True, "weakened_review_requirement": False,
            "same_writer_reviewer_regime": False, "reviewer_completed": True, "review_requests": 0,
            "summary": {"manifest_digest": f"m-bs02h-{i}"},
        }
        for i in range(1, 5)
    ]
    assert _opportunity_index.derive_opportunities([], {}, bs02_healthy, project="demo")["opportunities"] == []

    # BS-05: chronic reviewer rejection (>=3 reviewed runs, >=2 distinct tasks, >=80% blocked/request-changes)
    bs05_rows = [
        {
            "run_id": f"bs05-{i}", "project": "demo", "workflow_id": "quota-review", "scale_bucket": "small",
            "status": "completed", "reviewer_completed": True, "review_requests": 1,
            "summary": {"manifest_digest": f"m-bs05-{i}", "review_outcome": "request-changes"},
        }
        for i in range(1, 5)
    ]
    bs05_rep = _opportunity_index.derive_opportunities([], {}, bs05_rows, project="demo")
    assert [(o["family"], o["objective"], o["target"]["id"], o["suggested_comparison"]["arms"]) for o in bs05_rep["opportunities"]] == [
        ("recurring_execution_overhead", "capability", "review_friction:quota-review", ["incumbent", "simplified", "proposed"]),
    ]

    # BS-05 negative control: repeated reviews of the SAME single task (distinct_tasks == 1) -> ZERO false positives
    bs05_single_task = [
        {
            "run_id": f"bs05s-{i}", "project": "demo", "workflow_id": "single-mr", "scale_bucket": "small",
            "status": "completed", "reviewer_completed": True, "review_requests": 1,
            "summary": {"manifest_digest": "same-mr-digest", "review_outcome": "request-changes"},
        }
        for i in range(1, 5)
    ]
    assert _opportunity_index.derive_opportunities([], {}, bs05_single_task, project="demo")["opportunities"] == []

    # BS-06: uniform reasoning-token burn (>=2 completed runs, complete tokens, >=60k reasoning, >=15x ratio)
    bs06_rows = [
        {
            "run_id": f"bs06-{i}", "project": "demo", "workflow_id": "xhigh-wf", "scale_bucket": "small",
            "status": "completed", "active_agent_s": 120.0 + i,
            "tokens": {"reasoning_tokens": 40_000, "visible_output_tokens": 1_000},
            "token_coverage": {
                "reasoning_tokens": {"complete": True, "observed_attempts": 1, "applicable_attempts": 1},
                "visible_output_tokens": {"complete": True, "observed_attempts": 1, "applicable_attempts": 1},
            },
            "summary": {"manifest_digest": f"m-bs06-{i}"},
        }
        for i in range(1, 3)
    ]
    bs06_rep = _opportunity_index.derive_opportunities([], {}, bs06_rows, project="demo")
    assert [(o["family"], o["objective"], o["target"]["id"], o["suggested_comparison"]["arms"]) for o in bs06_rep["opportunities"]] == [
        ("recurring_execution_overhead", "efficiency", "reasoning_budget:xhigh-wf", ["incumbent", "simplified", "proposed"]),
    ]

    # BS-06 negative control: incomplete token coverage -> ZERO false positives (missingness_explicit)
    bs06_incomplete = [
        {
            **r,
            "token_coverage": {
                "reasoning_tokens": {"complete": False, "observed_attempts": 1, "applicable_attempts": 2},
                "visible_output_tokens": {"complete": True, "observed_attempts": 2, "applicable_attempts": 2},
            },
        }
        for r in bs06_rows
    ]
    assert _opportunity_index.derive_opportunities([], {}, bs06_incomplete, project="demo")["opportunities"] == []

    # BS-06 bucket-only negative control: missing token_coverage on bucket MUST NOT fire
    bs06_missing_cov_bucket = [{
        "project": "demo", "workflow_id": "xhigh-wf", "scale_bucket": "small",
        "total": 2, "completed": 2, "status_counts": {"completed": 2},
        "tokens": {"reasoning_tokens": 80_000, "visible_output_tokens": 2_000},
    }]
    assert _opportunity_index.derive_opportunities(bs06_missing_cov_bucket, {}, [], project="demo")["opportunities"] == []

    # BS-05 negative control: 4 rejected retries of task A + 1 approved task B -> only 1 distinct rejected task -> ZERO false positives
    bs05_one_rej_task = [
        {
            "run_id": f"bs05x-{i}", "project": "demo", "workflow_id": "one-bad-task", "scale_bucket": "small",
            "status": "completed", "reviewer_completed": True, "review_requests": 1,
            "summary": {"manifest_digest": "task-A", "review_outcome": "request-changes"},
        }
        for i in range(1, 5)
    ] + [{
        "run_id": "bs05x-5", "project": "demo", "workflow_id": "one-bad-task", "scale_bucket": "small",
        "status": "completed", "reviewer_completed": True, "review_requests": 0,
        "summary": {"manifest_digest": "task-B", "review_outcome": "approve"},
    }]
    assert _opportunity_index.derive_opportunities([], {}, bs05_one_rej_task, project="demo")["opportunities"] == []

    # Non-string list component_role in skill metadata must NOT crash _skill_structure_entry; oversized int must fail parse_metadata
    from ergora.definitions import skills as _skills
    from ergora.definitions import workflows as _workflows

    list_role_text = "---\nname: odd-skill\ndescription: Test\nmetadata:\n  component_role: [safety_guard]\n---\nBody.\n"
    parsed_odd = _skills.parse_metadata(list_role_text)
    entry_odd = _workflows._skill_structure_entry(
        {"skill": parsed_odd, "content_digest": "d" * 64, "text": list_role_text, "indexed_skill": False},
        _workflows._PartitionedResource(True, list_role_text, None),
    )
    assert "component_role" not in entry_odd

    huge_int_text = "---\nname: big-int\ndescription: Test\nmetadata:\n  n: 0x" + ("f" * 40) + "\n---\nBody.\n"
    with pytest.raises(ValueError, match="signed 64-bit bounds"):
        _skills.parse_metadata(huge_int_text)

    # DEFECT-04: real production wall_seconds timeouts pause in status="awaiting_decision"
    # with pending_decision_kind="budget_exhausted" -> MUST count as settled reliability drag!
    ad_rows = [
        {
            "run_id": f"ad-{i}", "project": "demo", "workflow_id": "slow-review", "scale_bucket": "small",
            "status": "awaiting_decision", "pending_decision_kind": "budget_exhausted",
            "stop_reason": "Leaf review timed_out: wall_seconds budget timeout (budget.wall_seconds)",
            "summary": {"manifest_digest": f"m-ad-{i}"},
        }
        for i in (1, 2)
    ]
    ad_rep = _opportunity_index.derive_opportunities([], {}, ad_rows, project="demo")
    assert [(o["objective"], o["target"]["id"]) for o in ad_rep["opportunities"]] == [
        ("reliability", "reliability:slow-review"),
    ]


def test_bs06_real_antigravity_xhigh_trace_vs_codex_high():
    from ergora.agents.backend_adapters.antigravity import AntigravityBackend

    trace = (
        json.dumps({"event": "init", "conversation_id": "agy-real", "init": {"model": "gemini-4-neon-xhigh"}})
        + "\n"
        + json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "agy-real",
                "model": "gemini-4-neon-xhigh",
                "usage": {
                    "input_tokens": 50_000,
                    "cache_read_tokens": 100_000,
                    "output_tokens": 22_836,
                    "thinking_tokens": 21_095,
                    "total_tokens": 72_836,
                },
            },
        })
        + "\n"
    ).encode("utf-8")
    norm = AntigravityBackend.provider_metrics(trace).normalized_tokens()
    assert norm["reasoning_tokens"] == 21_095
    assert norm["visible_output_tokens"] == 1_741

    # 2 real Antigravity xhigh runs (42,190 reasoning / 3,482 visible = 12.12x >= 8.0x) -> fires BS-06!
    agy_rows = [
        {
            "run_id": f"agy-{i}",
            "project": "demo",
            "workflow_id": "agy-review",
            "scale_bucket": "small",
            "status": "completed",
            "tokens": {
                "reasoning_tokens": norm["reasoning_tokens"],
                "visible_output_tokens": norm["visible_output_tokens"],
            },
            "token_coverage": {
                "reasoning_tokens": {"complete": True, "observed_attempts": 1, "applicable_attempts": 1},
                "visible_output_tokens": {"complete": True, "observed_attempts": 1, "applicable_attempts": 1},
            },
            "summary": {"manifest_digest": f"m-agy-{i}"},
        }
        for i in (1, 2)
    ]
    agy_rep = _opportunity_index.derive_opportunities([], {}, agy_rows, project="demo")
    assert [(o["family"], o["objective"], o["target"]["id"]) for o in agy_rep["opportunities"]] == [
        ("recurring_execution_overhead", "efficiency", "reasoning_budget:agy-review"),
    ]

    # Codex high baseline (~0.125x reasoning/visible ratio) -> stays completely silent!
    codex_rows = [
        {
            "run_id": f"cdx-{i}",
            "project": "demo",
            "workflow_id": "codex-review",
            "scale_bucket": "small",
            "status": "completed",
            "tokens": {"reasoning_tokens": 25_000, "visible_output_tokens": 200_000},
            "token_coverage": {
                "reasoning_tokens": {"complete": True, "observed_attempts": 1, "applicable_attempts": 1},
                "visible_output_tokens": {"complete": True, "observed_attempts": 1, "applicable_attempts": 1},
            },
            "summary": {"manifest_digest": f"m-cdx-{i}"},
        }
        for i in (1, 2)
    ]
    assert _opportunity_index.derive_opportunities([], {}, codex_rows, project="demo")["opportunities"] == []


def test_leaf_skew_detector_serial_parallel_reliability_and_zero_noise_controls(base):
    from datetime import UTC, datetime, timedelta

    from ergora.operations import rsi_observability

    # 1. Serial leaf consuming >=60% of workflow wall time with >=40% timeout rate -> objective="reliability"
    serial_timeout_rows = [
        {
            "run_id": f"ser-to-{i}",
            "project": "demo",
            "workflow_id": "serial-pipe",
            "scale_bucket": "small",
            "status": "completed" if i == 3 else "failed",
            "leaf_timings": {
                "root/plan": {"elapsed_s": 50.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/execute": {
                    "elapsed_s": 300.0, "attempts": 2 if i < 3 else 1,
                    "failed": 1 if i < 3 else 0, "timeouts": 1 if i < 3 else 0,
                    "failure_retries": 0, "depends_on": ["root/plan"],
                },
                "root/review": {"elapsed_s": 40.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": ["root/execute"]},
            },
            "summary": {"manifest_digest": f"m-ser-to-{i}"},
        }
        for i in (1, 2, 3)
    ]
    ser_to_rep = _opportunity_index.derive_opportunities([], {}, serial_timeout_rows, project="demo")
    skew_ser_to = [o for o in ser_to_rep["opportunities"] if o["target"]["id"].startswith("leaf_skew:")]
    assert [(o["family"], o["objective"], o["target"]["id"]) for o in skew_ser_to] == [
        ("recurring_execution_overhead", "reliability", "leaf_skew:serial-pipe:root/execute"),
    ]

    # 2. Serial leaf consuming >=60% with >=40% non-timeout retry rate -> objective="efficiency"
    serial_retry_rows = [
        {
            "run_id": f"ser-ret-{i}",
            "project": "demo",
            "workflow_id": "serial-retry",
            "scale_bucket": "small",
            "status": "completed",
            "leaf_timings": {
                "root/plan": {"elapsed_s": 40.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/execute": {
                    "elapsed_s": 250.0, "attempts": 2 if i < 3 else 1,
                    "failed": 1 if i < 3 else 0, "timeouts": 0,
                    "failure_retries": 1 if i < 3 else 0, "depends_on": ["root/plan"],
                },
            },
            "summary": {"manifest_digest": f"m-ser-ret-{i}"},
        }
        for i in (1, 2, 3)
    ]
    ser_ret_rep = _opportunity_index.derive_opportunities([], {}, serial_retry_rows, project="demo")
    assert [(o["family"], o["objective"], o["target"]["id"]) for o in ser_ret_rep["opportunities"]] == [
        ("recurring_execution_overhead", "efficiency", "leaf_skew:serial-retry:root/execute"),
    ]

    # 3. Parallel sibling straggler (>=2.0x median elapsed time vs parallel siblings) -> objective="efficiency"
    parallel_skew_rows = [
        {
            "run_id": f"par-sk-{i}",
            "project": "demo",
            "workflow_id": "par-review",
            "scale_bucket": "small",
            "status": "completed",
            "leaf_timings": {
                "root/arch": {"elapsed_s": 700.0 + i, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/corr": {"elapsed_s": 260.0 + i, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/tests": {"elapsed_s": 280.0 + i, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
            },
            "summary": {"manifest_digest": f"m-par-sk-{i}"},
        }
        for i in (1, 2, 3)
    ]
    par_sk_rep = _opportunity_index.derive_opportunities([], {}, parallel_skew_rows, project="demo")
    assert [(o["family"], o["objective"], o["target"]["id"]) for o in par_sk_rep["opportunities"]] == [
        ("recurring_execution_overhead", "efficiency", "leaf_skew:par-review:root/arch"),
    ]
    assert par_sk_rep["opportunities"][0]["metrics"]["parallel_skew_ratio"] >= 2.0

    # 4. Negative controls: healthy balanced parallel workflow, healthy serial workflow (NC-00),
    #    fast-failing siblings not distorting healthy leaf, and <3 settled runs -> ZERO false positives!
    healthy_parallel = [
        {
            "run_id": f"bal-{i}",
            "project": "demo",
            "workflow_id": "balanced-par",
            "scale_bucket": "small",
            "status": "completed",
            "leaf_timings": {
                "root/a": {"elapsed_s": 310.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/b": {"elapsed_s": 290.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/c": {"elapsed_s": 250.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
            },
            "summary": {"manifest_digest": f"m-bal-{i}"},
        }
        for i in (1, 2, 3, 4)
    ]
    assert _opportunity_index.derive_opportunities([], {}, healthy_parallel, project="demo")["opportunities"] == []

    healthy_serial = [
        {
            "run_id": f"nc00-{i}",
            "project": "demo",
            "workflow_id": "healthy-serial",
            "scale_bucket": "small",
            "status": "completed",
            "leaf_timings": {
                "root/develop": {"elapsed_s": 120.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/review": {"elapsed_s": 40.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": ["root/develop"]},
            },
            "summary": {"manifest_digest": f"m-nc00-{i}"},
        }
        for i in (1, 2, 3, 4)
    ]
    assert _opportunity_index.derive_opportunities([], {}, healthy_serial, project="demo")["opportunities"] == []

    fast_fail_siblings = [
        {
            "run_id": f"ff-{i}",
            "project": "demo",
            "workflow_id": "fast-fail-par",
            "scale_bucket": "small",
            "status": "failed",
            "leaf_timings": {
                "root/broken1": {"elapsed_s": 20.0, "attempts": 1, "failed": 1, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/broken2": {"elapsed_s": 22.0, "attempts": 1, "failed": 1, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/ok1": {"elapsed_s": 300.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/ok2": {"elapsed_s": 220.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
            },
            "summary": {"manifest_digest": f"m-ff-{i}"},
        }
        for i in (1, 2, 3)
    ]
    ff_rep = _opportunity_index.derive_opportunities([], {}, fast_fail_siblings, project="demo")
    assert not any(o["target"]["id"].startswith("leaf_skew:") for o in ff_rep["opportunities"])

    assert _opportunity_index.derive_opportunities([], {}, parallel_skew_rows[:2], project="demo")["opportunities"] == []

    # 5. End-to-end DB check through rsi_observability.positive_opportunities()
    state, _, folder = base
    _seed_project(state, folder, "skewproj")
    read_only = {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}
    base_dt = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    for idx in (1, 2, 3):
        rid = f"e2{idx:014x}"
        t0 = base_dt + timedelta(hours=idx)
        t1 = t0 + timedelta(seconds=620)
        doc = {
            "run_id": rid,
            "project": "skewproj",
            "workflow": {"id": "e2e-skew", "version": "1.0.0"},
            "status": "completed",
            "execution_elapsed_seconds": 620.0,
            "manifest_digest": f"m-e2e-{idx}",
            "created_at": t0.isoformat(),
            "started_at": t0.isoformat(),
            "finished_at": t1.isoformat(),
            "updated_at": t1.isoformat(),
            "round": 1,
            "fencing_epoch": 1,
            "initial_context": {"context_files": ["a.py"]},
            "admission": {"routes": [{"tool": "codex", "model": "gpt-6.3-astra"}], "coverage": {"root_digest": "c" * 64}},
            "leaves": [
                {"path": "root/slow", "role": "reviewer", "depends_on": [], "permissions": read_only},
                {"path": "root/fast", "role": "reviewer", "depends_on": [], "permissions": read_only},
            ],
            "node_states": {},
        }
        evs = [
            ("run_started", {"workflow": "e2e-skew"}, 0.0),
            ("leaf_dispatched", {"node": "root/slow", "agent_run_id": f"sk-{idx}-s", "round": 1, "used_custom_runner": True}, 1.0),
            ("leaf_dispatched", {"node": "root/fast", "agent_run_id": f"sk-{idx}-f", "round": 1, "used_custom_runner": True}, 1.0),
            ("leaf_completed", {"node": "root/fast", "agent_run_id": f"sk-{idx}-f", "round": 1, "elapsed_seconds": 150.0, "verdict": "approve"}, 151.0),
            ("leaf_completed", {"node": "root/slow", "agent_run_id": f"sk-{idx}-s", "round": 1, "elapsed_seconds": 600.0, "verdict": "approve"}, 601.0),
        ]
        with state.transaction() as db:
            db.execute(
                "INSERT INTO autopilot_runs(run_id, project, status, updated_at, document) VALUES (?,?,?,?,?)",
                (rid, "skewproj", "completed", t1.isoformat(), json.dumps(doc)),
            )
            for seq, (ename, details, off) in enumerate(evs, start=1):
                ets = (t0 + timedelta(seconds=off)).isoformat()
                db.execute(
                    "INSERT INTO autopilot_events(run_id, seq, event, timestamp, document) VALUES (?,?,?,?,?)",
                    (rid, seq, ename, ets, json.dumps({"run_id": rid, "seq": seq, "event": ename, "timestamp": ets, "details": details})),
                )
    e2e_rep = rsi_observability.positive_opportunities(state, project="skewproj", workflow="e2e-skew")
    assert [(o["family"], o["objective"], o["target"]["id"]) for o in e2e_rep["opportunities"]] == [
        ("recurring_execution_overhead", "efficiency", "leaf_skew:e2e-skew:root/slow"),
    ]
    assert e2e_rep["opportunities"][0]["metrics"]["parallel_skew_ratio"] == 4.0


def test_leaf_skew_p2_regressions_topology_pairing_timeouts_timing_and_diagnostics(base):
    from datetime import UTC, datetime, timedelta

    from ergora.operations import rsi_observability, surface_telemetry

    state, _, folder = base
    _seed_project(state, folder, "p2proj")
    read_only = {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}
    base_dt = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)

    def _seed_skew_run(rid: str, workflow_id: str, status: str, leaves: list[dict], evs: list[tuple[str, dict, float]], idx: int) -> None:
        t0 = base_dt + timedelta(hours=idx)
        t1 = t0 + timedelta(seconds=620)
        doc = {
            "run_id": rid,
            "project": "p2proj",
            "workflow": {"id": workflow_id, "version": "1.0.0"},
            "status": status,
            "execution_elapsed_seconds": 620.0,
            "manifest_digest": f"m-{workflow_id}-{idx}",
            "created_at": t0.isoformat(),
            "started_at": t0.isoformat(),
            "finished_at": t1.isoformat(),
            "updated_at": t1.isoformat(),
            "round": 1,
            "fencing_epoch": 1,
            "initial_context": {"context_files": ["a.py"]},
            "admission": {"routes": [{"tool": "codex", "model": "gpt-6.3-astra"}], "coverage": {"root_digest": "d" * 64}},
            "leaves": leaves,
            "node_states": {},
        }
        with state.transaction() as db:
            db.execute(
                "INSERT INTO autopilot_runs(run_id, project, status, updated_at, document) VALUES (?,?,?,?,?)",
                (rid, "p2proj", status, t1.isoformat(), json.dumps(doc)),
            )
            for seq, (ename, details, off) in enumerate(evs, start=1):
                ets = (t0 + timedelta(seconds=off)).isoformat()
                db.execute(
                    "INSERT INTO autopilot_events(run_id, seq, event, timestamp, document) VALUES (?,?,?,?,?)",
                    (rid, seq, ename, ets, json.dumps({"run_id": rid, "seq": seq, "event": ename, "timestamp": ets, "details": details})),
                )

    # P2-01: Serial chain A -> B -> C where intermediate B has 0 attempts must NOT make A and C look parallel.
    chain_leaves = [
        {"path": "root/plan", "role": "reviewer", "depends_on": [], "permissions": read_only},
        {"path": "root/middle", "role": "reviewer", "depends_on": ["root/plan"], "permissions": read_only},
        {"path": "root/finish", "role": "reviewer", "depends_on": ["root/middle"], "permissions": read_only},
    ]
    for idx in (1, 2, 3):
        _seed_skew_run(
            f"f201{idx:012x}",
            "p201-chain",
            "completed",
            chain_leaves,
            [
                ("run_started", {"workflow": "p201-chain"}, 0.0),
                ("leaf_dispatched", {"node": "root/plan", "agent_run_id": f"p1-{idx}-a", "round": 1, "used_custom_runner": True}, 1.0),
                ("leaf_completed", {"node": "root/plan", "agent_run_id": f"p1-{idx}-a", "round": 1, "elapsed_seconds": 100.0}, 101.0),
                ("leaf_dispatched", {"node": "root/finish", "agent_run_id": f"p1-{idx}-c", "round": 1, "used_custom_runner": True}, 102.0),
                ("leaf_completed", {"node": "root/finish", "agent_run_id": f"p1-{idx}-c", "round": 1, "elapsed_seconds": 400.0}, 502.0),
            ],
            idx,
        )
    p201_rep = rsi_observability.positive_opportunities(state, project="p2proj", workflow="p201-chain")
    assert not any(o["target"]["id"].startswith("leaf_skew:") for o in p201_rep["opportunities"])

    # P2-02: Parallel comparisons require >=3 jointly observed, successful (0-timeout, 0-retry, >0 elapsed) runs.
    unpaired_parallel_rows = [
        {
            "run_id": f"p202-a-{i}",
            "project": "demo",
            "workflow_id": "p202-par",
            "scale_bucket": "small",
            "status": "completed",
            "leaf_timings": {
                "root/a": {"elapsed_s": 400.0, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                # Run 3 has failure_retries=1 -> only 2 jointly clean runs (<3)
                "root/b": {"elapsed_s": 100.0, "attempts": 2 if i == 3 else 1, "failed": 0, "timeouts": 0, "failure_retries": 1 if i == 3 else 0, "depends_on": []},
            },
            "summary": {"manifest_digest": f"m-p202-a-{i}"},
        }
        for i in (1, 2, 3)
    ]
    assert _opportunity_index.derive_opportunities([], {}, unpaired_parallel_rows, project="demo")["opportunities"] == []

    disjoint_clean_rows = [
        {
            "run_id": f"p202-d-{i}",
            "project": "demo",
            "workflow_id": "p202-disjoint",
            "scale_bucket": "small",
            "status": "failed",
            "leaf_timings": {
                "root/a": {"elapsed_s": 400.0, "attempts": 1, "failed": 0 if i <= 3 else 1, "timeouts": 0, "failure_retries": 0, "depends_on": []},
                "root/b": {"elapsed_s": 100.0, "attempts": 1, "failed": 1 if i <= 3 else 0, "timeouts": 0, "failure_retries": 0, "depends_on": []},
            },
            "summary": {"manifest_digest": f"m-p202-d-{i}"},
        }
        for i in range(1, 7)
    ]
    disjoint_rep = _opportunity_index.derive_opportunities([], {}, disjoint_clean_rows, project="demo")
    assert not any(o["target"]["id"].startswith("leaf_skew:") for o in disjoint_rep["opportunities"])

    # P2-03: Early timeouts on root/plan before root/execute is ever dispatched MUST still fire leaf_skew reliability.
    early_to_leaves = [
        {"path": "root/plan", "role": "reviewer", "depends_on": [], "permissions": read_only},
        {"path": "root/execute", "role": "reviewer", "depends_on": ["root/plan"], "permissions": read_only},
    ]
    for idx in (1, 2, 3):
        _seed_skew_run(
            f"f203{idx:012x}",
            "p203-early-to",
            "failed",
            early_to_leaves,
            [
                ("run_started", {"workflow": "p203-early-to"}, 0.0),
                ("leaf_dispatched", {"node": "root/plan", "agent_run_id": f"p3-{idx}-p", "round": 1, "used_custom_runner": True}, 1.0),
                ("leaf_failed", {"node": "root/plan", "agent_run_id": f"p3-{idx}-p", "round": 1, "status": "timed_out"}, 301.0),
            ],
            10 + idx,
        )
    p203_rep = rsi_observability.positive_opportunities(state, project="p2proj", workflow="p203-early-to")
    p203_skews = [o for o in p203_rep["opportunities"] if o["target"]["id"].startswith("leaf_skew:")]
    assert [(o["objective"], o["target"]["id"]) for o in p203_skews] == [
        ("reliability", "leaf_skew:p203-early-to:root/plan"),
    ]
    assert p203_skews[0]["metrics"]["timeout_runs"] == 3

    # P2-04 & P2-05: Per-attempt active/wall resolution preserves elapsed time and marks timing_complete explicitly;
    # missing sibling durations do not inflate serial elapsed_share while independent timeout rate remains usable.
    t0 = base_dt
    partial_cls = surface_telemetry.classify_run_events(
        [
            {"event": "leaf_dispatched", "details": {"node": "root/plan", "agent_run_id": "a1", "round": 1}, "timestamp": t0.isoformat()},
            {"event": "leaf_failed", "details": {"node": "root/plan", "agent_run_id": "a1", "round": 1, "status": "timed_out"}, "timestamp": (t0 + timedelta(seconds=300)).isoformat()},
            {"event": "leaf_dispatched", "details": {"node": "root/plan", "agent_run_id": "a2", "round": 1}, "timestamp": (t0 + timedelta(seconds=301)).isoformat()},
            {"event": "leaf_completed", "details": {"node": "root/plan", "agent_run_id": "a2", "round": 1, "elapsed_seconds": 50.0}, "timestamp": (t0 + timedelta(seconds=353)).isoformat()},
            {"event": "leaf_dispatched", "details": {"node": "root/execute", "agent_run_id": "b1", "round": 1}, "timestamp": (t0 + timedelta(seconds=354)).isoformat()},
            {"event": "leaf_completed", "details": {"node": "root/execute", "agent_run_id": "b1", "round": 1}, "timestamp": (t0 + timedelta(seconds=354)).isoformat()},
        ],
        {"root/plan": early_to_leaves[0], "root/execute": early_to_leaves[1]},
    )
    partial_facts = rsi_observability._leaf_skew_facts(
        {"root/plan": early_to_leaves[0], "root/execute": early_to_leaves[1]},
        partial_cls,
    )
    assert partial_facts["root/plan"]["elapsed_s"] == 350.0
    assert partial_facts["root/plan"]["timing_complete"] is True
    assert partial_facts["root/execute"]["elapsed_s"] is None
    assert partial_facts["root/execute"]["timing_complete"] is False

    missing_sib_retry_rows = [
        {
            "run_id": f"p205-r-{i}",
            "project": "demo",
            "workflow_id": "p205-missing-sib",
            "scale_bucket": "small",
            "status": "completed",
            "leaf_timing_complete": False,
            "leaf_timings": {
                "root/plan": {"elapsed_s": 50.0, "attempts": 2, "failed": 1, "timeouts": 0, "failure_retries": 1, "depends_on": [], "timing_complete": True},
                "root/execute": {"elapsed_s": None, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": ["root/plan"], "timing_complete": False},
            },
            "summary": {"manifest_digest": f"m-p205-r-{i}"},
        }
        for i in (1, 2, 3)
    ]
    assert _opportunity_index.derive_opportunities([], {}, missing_sib_retry_rows, project="demo")["opportunities"] == []

    missing_sib_timeout_rows = [
        {
            "run_id": f"p205-t-{i}",
            "project": "demo",
            "workflow_id": "p205-missing-to",
            "scale_bucket": "small",
            "status": "failed" if i < 3 else "completed",
            "leaf_timing_complete": False,
            "leaf_timings": {
                "root/plan": {"elapsed_s": 50.0, "attempts": 1, "failed": 1 if i < 3 else 0, "timeouts": 1 if i < 3 else 0, "failure_retries": 0, "depends_on": [], "timing_complete": True},
                "root/execute": {"elapsed_s": None, "attempts": 1, "failed": 0, "timeouts": 0, "failure_retries": 0, "depends_on": ["root/plan"], "timing_complete": False},
            },
            "summary": {"manifest_digest": f"m-p205-t-{i}"},
        }
        for i in (1, 2, 3)
    ]
    p205_to_rep = _opportunity_index.derive_opportunities([], {}, missing_sib_timeout_rows, project="demo")
    p205_skews = [o for o in p205_to_rep["opportunities"] if o["target"]["id"].startswith("leaf_skew:")]
    assert [(o["objective"], o["target"]["id"]) for o in p205_skews] == [
        ("reliability", "leaf_skew:p205-missing-to:root/plan"),
    ]
    assert p205_skews[0]["metrics"]["elapsed_share"] is None

    # P2-06: Ordinary failures mentioning "wall_seconds" or "timeout" in free text MUST NOT count as timeout_attempts;
    # canonical failure codes and explicit timeout diagnostics MUST count.
    p206_leaves = {"root/a": early_to_leaves[0]}
    p206_cls = surface_telemetry.classify_run_events(
        [
            {"event": "leaf_failed", "details": {"node": "root/a", "failure_kind": "invalid_config", "message": "wall_seconds must be > 0"}, "timestamp": t0.isoformat()},
            {"event": "leaf_failed", "details": {"node": "root/a", "error_code": "test_failure", "error": "test_timeout_handling failed"}, "timestamp": t0.isoformat()},
            {"event": "leaf_failed", "details": {"node": "root/a", "failure_kind": "wall_timeout", "message": "budget hit"}, "timestamp": t0.isoformat()},
            {"event": "leaf_failed", "details": {"node": "root/a", "error_code": "budget_timeout", "error": "exceeded"}, "timestamp": t0.isoformat()},
            {"event": "leaf_failed", "details": {"node": "root/a", "status": "timed_out"}, "timestamp": t0.isoformat()},
            {"event": "leaf_failed", "details": {"node": "root/a", "error": "Leaf execution timed out after 300s"}, "timestamp": t0.isoformat()},
            {"event": "leaf_failed", "details": {"node": "root/a", "message": "wall_seconds budget timeout reached"}, "timestamp": t0.isoformat()},
        ],
        p206_leaves,
    )
    assert p206_cls.failed_attempts["root/a"] == 7
    assert p206_cls.timeout_attempts["root/a"] == 5


def test_defect05_repeated_read_ratio_includes_unverified_and_requires_cohort():
    # 1. Mixed verified + unverified read bytes: exact LPR-01 Fault byte counts across 2 runs / 2 distinct tasks
    two_task_rows = [
        {"run_id": "r1", "project": "demo", "workflow_id": "review", "scale_bucket": "small",
         "status": "completed", "summary": {"manifest_digest": "task-1"}},
        {"run_id": "r2", "project": "demo", "workflow_id": "review", "scale_bucket": "small",
         "status": "completed", "summary": {"manifest_digest": "task-2"}},
    ]
    mixed_surfaces_by_project = {
        "demo": {
            "summary": {
                "tools": [
                    {
                        "tool_kind": "mcp",
                        "tool_name": "read",
                        "unique_read_bytes": 220_143,
                        "unverified_read_bytes": 588_382,
                        "repeated_read_bytes": 327_402,
                        "observed_runs": 2,
                    },
                ],
            },
            "contributing_runs": {"tools": {"mcp:read": ["r1", "r2"]}},
        },
    }
    mixed_rep = _opportunity_index.derive_opportunities(
        [], {}, two_task_rows, project="demo", surfaces_by_project=mixed_surfaces_by_project,
    )
    tool_opps = [o for o in mixed_rep["opportunities"] if o["target"]["id"] == "mcp:read"]
    assert len(tool_opps) == 1
    opp = tool_opps[0]
    assert opp["family"] == "recurring_execution_overhead"
    assert opp["objective"] == "efficiency"
    assert opp["statistical_unit"] == {"eligible_runs": 2, "distinct_tasks": 2, "witness_run_ids": ["r1", "r2"]}
    assert opp["metrics"]["unique_read_bytes"] == 220_143
    assert opp["metrics"]["unverified_read_bytes"] == 588_382
    assert opp["metrics"]["total_unique_read_bytes"] == 808_525
    assert opp["metrics"]["repeated_read_bytes"] == 327_402
    assert opp["metrics"]["repeat_ratio"] == round(327_402 / (220_143 + 588_382), 3) == 0.405

    # 2. Mixed reads whose true ratio (< 0.30) would have false-fired under the old verified-only denominator
    below_thresh = {
        "demo": {
            "summary": {
                "tools": [
                    {
                        "tool_kind": "mcp",
                        "tool_name": "read",
                        "unique_read_bytes": 220_143,
                        "unverified_read_bytes": 588_382,
                        "repeated_read_bytes": 200_000,  # 200k / 808.5k = 0.247 < 0.30 (old: 200k / 220k = 0.908)
                        "observed_runs": 2,
                    },
                ],
            },
            "contributing_runs": {"tools": {"mcp:read": ["r1", "r2"]}},
        },
    }
    assert _opportunity_index.derive_opportunities(
        [], {}, two_task_rows, project="demo", surfaces_by_project=below_thresh,
    )["opportunities"] == []

    # 3. Pure unverified reads (unique_read_bytes == 0, unverified_read_bytes > 0) still detect genuine multi-task churn
    unverified_only = {
        "demo": {
            "summary": {
                "tools": [
                    {
                        "tool_kind": "mcp",
                        "tool_name": "read",
                        "unique_read_bytes": 0,
                        "unverified_read_bytes": 100_000,
                        "repeated_read_bytes": 45_000,
                        "observed_runs": 2,
                    },
                ],
            },
            "contributing_runs": {"tools": {"mcp:read": ["r1", "r2"]}},
        },
    }
    unv_opps = _opportunity_index.derive_opportunities(
        [], {}, two_task_rows, project="demo", surfaces_by_project=unverified_only,
    )["opportunities"]
    assert len(unv_opps) == 1
    assert unv_opps[0]["metrics"]["total_unique_read_bytes"] == 100_000
    assert unv_opps[0]["metrics"]["unique_read_bytes"] == 0
    assert unv_opps[0]["metrics"]["unverified_read_bytes"] == 100_000
    assert unv_opps[0]["metrics"]["repeat_ratio"] == 0.45

    # 4. Single-run outlier (observed_runs == 1) MUST NOT fire even when contributing_runs has 2 distinct tasks
    single_run_surfaces = {
        "demo": {
            "summary": {
                "tools": [
                    {
                        "tool_kind": "mcp",
                        "tool_name": "read",
                        "unique_read_bytes": 220_143,
                        "unverified_read_bytes": 588_382,
                        "repeated_read_bytes": 327_402,
                        "observed_runs": 1,
                    },
                ],
            },
            "contributing_runs": {"tools": {"mcp:read": ["r1", "r2"]}},
        },
    }
    assert _opportunity_index.derive_opportunities(
        [], {}, two_task_rows, project="demo", surfaces_by_project=single_run_surfaces,
    )["opportunities"] == []

    # 4b. Malformed, negative, boolean, or oversized (> int64 max) byte counters MUST NOT crash or fire
    for bad_counters in (
        {"unique_read_bytes": -100_000, "unverified_read_bytes": 100_000, "repeated_read_bytes": 50_000},
        {"unique_read_bytes": True, "unverified_read_bytes": False, "repeated_read_bytes": 100_000},
        {"unique_read_bytes": 100_000, "unverified_read_bytes": 0, "repeated_read_bytes": 10**315},
        {"unique_read_bytes": 10**315, "unverified_read_bytes": 0, "repeated_read_bytes": 100_000},
    ):
        bad_surfaces = {
            "demo": {
                "summary": {
                    "tools": [
                        {
                            "tool_kind": "mcp",
                            "tool_name": "read",
                            "observed_runs": 2,
                            **bad_counters,
                        },
                    ],
                },
                "contributing_runs": {"tools": {"mcp:read": ["r1", "r2"]}},
            },
        }
        out_bad = _opportunity_index.derive_opportunities(
            [], {}, two_task_rows, project="demo", surfaces_by_project=bad_surfaces,
        )["opportunities"]
        if bad_counters["unverified_read_bytes"] == 100_000 and bad_counters["unique_read_bytes"] == -100_000:
            # Negative unique_read_bytes is clamped to 0, leaving genuine positive unverified_read_bytes
            assert len(out_bad) == 1
            assert out_bad[0]["metrics"]["unique_read_bytes"] == 0
            assert out_bad[0]["metrics"]["total_unique_read_bytes"] == 100_000
        else:
            assert out_bad == []

    # 5. Multi-run single-task retries (observed_runs == 2, distinct_tasks == 1) MUST NOT fire
    same_task_rows = [
        {"run_id": "s1", "project": "demo", "workflow_id": "review", "scale_bucket": "small",
         "status": "completed", "summary": {"manifest_digest": "same-task"}},
        {"run_id": "s2", "project": "demo", "workflow_id": "review", "scale_bucket": "small",
         "status": "completed", "summary": {"manifest_digest": "same-task"}},
    ]
    same_task_surfaces = {
        "demo": {
            "summary": {
                "tools": [
                    {
                        "tool_kind": "mcp",
                        "tool_name": "read",
                        "unique_read_bytes": 100_000,
                        "unverified_read_bytes": 0,
                        "repeated_read_bytes": 80_000,
                        "observed_runs": 2,
                    },
                ],
            },
            "contributing_runs": {"tools": {"mcp:read": ["s1", "s2"]}},
        },
    }
    assert _opportunity_index.derive_opportunities(
        [], {}, same_task_rows, project="demo", surfaces_by_project=same_task_surfaces,
    )["opportunities"] == []
    # Also blocked under window_manifest_digest_bound when all rows share one manifest_digest
    assert _opportunity_index.derive_opportunities(
        [], same_task_surfaces["demo"]["summary"], same_task_rows, project="demo",
    )["opportunities"] == []


def test_exp_verify_comparison_cli_end_to_end_and_rejections(forge_builder, monkeypatch, capsys, tmp_path):
    import os

    from ergora.storage import blobs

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
    opp_key = "a" * 64

    archive_path = tmp_path / "comparison-archive.json"
    archive_path.write_bytes(archive)
    key_path = tmp_path / "trust.key"
    key_path.write_bytes(key)
    receipt_path = tmp_path / "receipt.json"

    base_args = [
        "verify-comparison",
        "--project", "demo",
        "--target-kind", "workflow",
        "--target-id", "review",
        "--objective", "simplification",
        "--incumbent-digest", inc_digest,
        "--candidate-digest", cand_digest,
        "--archive", str(archive_path),
        "--workflow", "review",
        "--node", "root/audit",
        "--opportunity", opp_key,
    ]

    # Argparse enforces mutually exclusive required trust anchor
    for bad_trust in ([], ["--trusted-archive-sha256", sha256_bytes(archive), "--trust-key-file", str(key_path)]):
        with pytest.raises(SystemExit) as exited:
            cli.parser().parse_args(["--home", str(state.root), "exp", *base_args, *bad_trust])
        assert exited.value.code == 2

    # Fail-closed rejections before recording any decision:
    # 1. Existing --out path rejected before mutating SQLite
    receipt_path.write_bytes(b"keep-me")
    err = _exp(state, capsys, *base_args, "--trust-key-file", key_path, "--out", receipt_path, code=2)
    assert "exists" in err
    assert receipt_path.read_bytes() == b"keep-me"
    assert rsi_custody.list_optimizations(state, project="demo")["decisions"] == []
    receipt_path.unlink()

    # 2. Wrong key, short key, oversized key (>4096 bytes), symlink key/archive, tampered archive, bad sha256
    wrong_key = tmp_path / "wrong.key"
    wrong_key.write_bytes(secrets.token_bytes(32))
    assert "authentication failed" in _exp(
        state, capsys, *base_args, "--trust-key-file", wrong_key, "--out", receipt_path, code=2,
    )
    assert not receipt_path.exists()

    short_key = tmp_path / "short.key"
    short_key.write_bytes(b"too-short")
    assert "at least 32 bytes" in _exp(
        state, capsys, *base_args, "--trust-key-file", short_key, "--out", receipt_path, code=2,
    )
    assert not receipt_path.exists()

    big_key = tmp_path / "big.key"
    big_key.write_bytes(b"k" * 4097)
    assert _exp(state, capsys, *base_args, "--trust-key-file", big_key, "--out", receipt_path, code=2)
    assert not receipt_path.exists()

    tampered_archive = tmp_path / "tampered-archive.json"
    tampered_archive.write_bytes(canonical_json_bytes({**json.loads(archive), "hmac": "0" * 64}))
    tampered_args = [str(tampered_archive) if a == str(archive_path) else a for a in base_args]
    assert "authentication failed" in _exp(
        state, capsys, *tampered_args, "--trust-key-file", key_path, "--out", receipt_path, code=2,
    )
    assert not receipt_path.exists()

    assert "authentication failed" in _exp(
        state, capsys, *base_args, "--trusted-archive-sha256", "0" * 64, "--out", receipt_path, code=2,
    )
    assert not receipt_path.exists()

    if os.name == "posix":
        link_key = tmp_path / "link.key"
        link_key.symlink_to(key_path)
        assert _exp(state, capsys, *base_args, "--trust-key-file", link_key, "--out", receipt_path, code=2)
        assert not receipt_path.exists()

        link_archive = tmp_path / "link-archive.json"
        link_archive.symlink_to(archive_path)
        link_args = [str(link_archive) if a == str(archive_path) else a for a in base_args]
        assert _exp(state, capsys, *link_args, "--trust-key-file", key_path, "--out", receipt_path, code=2)
        assert not receipt_path.exists()

        real_dir = tmp_path / "real_parent"
        real_dir.mkdir()
        (real_dir / "archive.json").write_bytes(archive)
        (real_dir / "trust.key").write_bytes(key)
        link_dir = tmp_path / "link_parent"
        link_dir.symlink_to(real_dir)
        assert _exp(state, capsys, *base_args, "--trust-key-file", link_dir / "trust.key", "--out", receipt_path, code=2)
        assert not receipt_path.exists()
        link_parent_args = [
            str(link_dir / "archive.json") if a == str(archive_path) else a for a in base_args
        ]
        assert _exp(state, capsys, *link_parent_args, "--trust-key-file", key_path, "--out", receipt_path, code=2)
        assert not receipt_path.exists()

    assert rsi_custody.list_optimizations(state, project="demo")["decisions"] == []

    # Full CLI end-to-end with --trust-key-file (works even without --json because verify-comparison is in _RECEIPTS)
    rc = cli.main(["--home", str(state.root), "exp", *base_args, "--trust-key-file", str(key_path), "--out", str(receipt_path)])
    captured = capsys.readouterr()
    assert rc == 0, captured
    signed = json.loads(captured.out)
    assert signed["evidence_kind"] == "comparison"
    assert signed["verdict"] == "eligible"
    assert signed["winner_arm"] == "simplified"
    assert signed["comparative_verdict"] == "parsimony_gain"
    assert signed["selected_digest"] == cand_digest
    assert signed["applicability_scope"] == {"project": "demo", "workflow": "review", "node": "root/audit"}
    assert receipt_path.read_bytes() == canonical_json_bytes(signed)
    if os.name == "posix":
        assert receipt_path.stat().st_mode & 0o777 == 0o600

    # Stored decision links opportunity_key and verification_blob matches signed receipt byte-for-byte
    current, = rsi_custody.list_optimizations(state, project="demo")["decisions"]
    assert current["id"] == signed["optimization_id"]
    assert current["opportunity_key"] == opp_key
    assert blobs.get_blob(state, current["verification_blob"]) == canonical_json_bytes(signed)

    # exp receipt recovers the exact same signed receipt
    recovered = _exp(
        state, capsys,
        "receipt", "--id", signed["optimization_id"], "--expected-revision", signed["revision"],
    )
    assert recovered == signed

    # exp adopt -> exp assess -> exp revert
    adopted = _exp(
        state, capsys,
        "adopt", "--id", signed["optimization_id"], "--expected-revision", signed["revision"],
        "--selected-digest", cand_digest, "--verification", receipt_path, "--approve",
    )
    assert adopted["status"] == "adopted" and adopted["selected_digest"] == cand_digest

    assessed = _exp(state, capsys, "assess", "--id", adopted["id"])
    assert assessed["status"] == "adopted"
    assert assessed["assessment"] == "insufficient_exposure"

    reverted = _exp(
        state, capsys,
        "revert", "--id", assessed["id"], "--expected-revision", assessed["revision"],
        "--reason", "verify-comparison cli e2e revert",
    )
    assert reverted["status"] == "reverted" and reverted["selected_digest"] == inc_digest

    # --trusted-archive-sha256 path succeeds cleanly on a distinct candidate archive
    arms_sha = {
        "incumbent": arms["incumbent"],
        "simplified": build("simplified", prompt="Tiny."),
    }
    runner_sha = make_runner()
    archive_sha_bytes = runner_sha.compare(
        arms_sha, _manifest(arms_sha, runner_sha, improvement_objective="simplification", sampling={"seed": 11}), key=key,
    )
    archive_sha_path = tmp_path / "comparison-sha.json"
    archive_sha_path.write_bytes(archive_sha_bytes)
    receipt_sha_path = tmp_path / "receipt-sha.json"
    cand_sha_digest = arms_sha["simplified"].digests()["workflow_digest"]

    signed_sha = _exp(
        state, capsys,
        "verify-comparison",
        "--project", "demo",
        "--target-kind", "workflow",
        "--target-id", "review",
        "--objective", "simplification",
        "--incumbent-digest", inc_digest,
        "--candidate-digest", cand_sha_digest,
        "--archive", archive_sha_path,
        "--trusted-archive-sha256", sha256_bytes(archive_sha_bytes),
        "--out", receipt_sha_path,
    )
    assert signed_sha["verdict"] == "eligible"
    assert signed_sha["selected_digest"] == cand_sha_digest
    assert receipt_sha_path.read_bytes() == canonical_json_bytes(signed_sha)
    adopted_sha = _exp(
        state, capsys,
        "adopt", "--id", signed_sha["optimization_id"], "--expected-revision", signed_sha["revision"],
        "--selected-digest", cand_sha_digest, "--verification", receipt_sha_path, "--approve",
    )
    assert adopted_sha["status"] == "adopted" and adopted_sha["selected_digest"] == cand_sha_digest


def test_wave3_parse_json_and_check_document_tree_bounds_equivalence():
    from ergora.storage import assets

    # Exact duplicate-key, BOM, bytes, and non-finite error behavior preserved with prebuilt decoders
    assert assets.parse_json('{"a": 1, "b": [2, {"c": 3}]}', "Demo", finite=True, bounded=True) == {
        "a": 1, "b": [2, {"c": 3}],
    }
    assert assets.parse_json(b'{"ok": true}', "Demo", finite=True, bounded=True) == {"ok": True}  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=r"UTF-8 BOM"):
        assets.parse_json("\ufeff{}", "Demo", finite=True, bounded=True)
    with pytest.raises(ValueError, match=r"Duplicate JSON key in Demo: a"):
        assets.parse_json('{"a": 1, "b": 2, "a": 3}', "Demo", finite=True, bounded=True)
    with pytest.raises(ValueError, match=r"Non-finite JSON number in Demo: NaN"):
        assets.parse_json('{"x": NaN}', "Demo", finite=True, bounded=True)
    with pytest.raises(ValueError, match=r"Non-finite JSON number in Demo: 1e400"):
        assets.parse_json('{"x": 1e400}', "Demo", finite=True, bounded=True)

    # Exact depth boundary: 64 levels OK (including empty container at depth 64), 65 raises
    deep_ok: object = {}
    for _ in range(63):
        deep_ok = [deep_ok]
    assets.check_document_tree(deep_ok, "DepthOK")

    deep_list_fail: object = [1]
    for _ in range(63):
        deep_list_fail = [deep_list_fail]
    with pytest.raises(ValueError, match=r"DepthList exceeds 64 levels / 100000 values"):
        assets.check_document_tree(deep_list_fail, "DepthList")

    deep_dict_fail: object = {"k": 1}
    for _ in range(63):
        deep_dict_fail = [deep_dict_fail]
    with pytest.raises(ValueError, match=r"DepthDict exceeds 64 levels / 100000 values"):
        assets.check_document_tree(deep_dict_fail, "DepthDict")

    # Exact value count boundary: 100_000 values OK (root list + 99_999 scalars), 100_001 raises
    assets.check_document_tree([0] * 99_999, "ValuesOK")
    with pytest.raises(ValueError, match=r"ValuesOver exceeds 64 levels / 100000 values"):
        assets.check_document_tree([0] * 100_000, "ValuesOver")
    # Dict counts root (1) + 2*N (keys + values): 49_999 entries -> 99_999 OK; 50_000 -> 100_001 raises
    assets.check_document_tree({str(i): i for i in range(49_999)}, "DictOK")
    with pytest.raises(ValueError, match=r"DictOver exceeds 64 levels / 100000 values"):
        assets.check_document_tree({str(i): i for i in range(50_000)}, "DictOver")


def test_wave3_verification_cache_detached_and_scoped(tmp_path, monkeypatch):
    from ergora.agents.mcp import resources as mcp_resources
    from ergora.evidence import mcp_cleanup
    from ergora.storage import verification_cache

    scope_doc = {
        "schema_version": 1,
        "kind": "task-mcp-scope",
        "run_id": "a" * 32,
        "instance": "root/review",
        "input_digest": "b" * 64,
        "tools": ["list", "read"],
        "files": {},
    }
    raw = canonical_json_bytes(scope_doc)
    digest = sha256_bytes(raw)
    scope_path = tmp_path / f"{'a' * 32}.scope.json"
    scope_path.write_bytes(raw)

    validate_calls = 0
    orig_validate = mcp_cleanup.contracts.validate

    def counting_validate(value, schema, context):
        nonlocal validate_calls
        if context == "Task MCP scope":
            validate_calls += 1
        return orig_validate(value, schema, context)

    monkeypatch.setattr(mcp_cleanup.contracts, "validate", counting_validate)

    # Inside one verification_cache.scope(), repeated read_scope + validate_scope only runs jsonschema once,
    # and mutating a returned dict NEVER poisons subsequent detached cache reads.
    with verification_cache.scope():
        first = mcp_cleanup.read_scope(scope_path, digest)
        assert validate_calls == 1
        first["tools"].append("mutated-tool")
        second = mcp_cleanup.read_scope(scope_path, digest)
        assert second["tools"] == ["list", "read"]
        assert validate_calls == 1
        mcp_resources.validate_scope(second)
        assert validate_calls == 1

    # Outside the scope, verification_cache is empty and re-verifies from scratch
    assert verification_cache.current() is None
    third = mcp_cleanup.read_scope(scope_path, digest)
    assert third["tools"] == ["list", "read"]
    assert validate_calls == 2

    # Warm-cache symlink alias and same-path tampering MUST still be rejected live
    import os
    if os.name == "posix":
        link_scope = tmp_path / f"{'c' * 32}.scope.json"
        link_scope.symlink_to(scope_path)
        with verification_cache.scope():
            assert mcp_cleanup.read_scope(scope_path, digest)["tools"] == ["list", "read"]
            with pytest.raises((OSError, ValueError)):
                mcp_cleanup.read_scope(link_scope, digest)
            scope_path.write_bytes(b'{"tampered": true}')
            with pytest.raises(ValueError, match="digest mismatch"):
                mcp_cleanup.read_scope(scope_path, digest)


def test_wave3_diagnostics_observe_cache_ordering_mutation_and_tamper(tmp_path):
    from ergora.operations._attempt_diagnostics import Diagnostics
    from ergora.storage import verification_cache
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    aid = "d" * 32
    run_dir = state.root / "runs" / aid
    run_dir.mkdir(parents=True)
    # Tool call BEFORE compaction -> cold and warm callbacks must observe compactions == 0 during tool callback
    # Also include an escaped lone surrogate (\ud800) to verify ASCII-safe detached serialization never raises
    lines = [
        '{"type":"item.completed","item":{"type":"mcp_tool_call","tool":"read","status":"completed",'
        '"result":{"isError":false,"nested":["keep","\\ud800"]}}}',
        json.dumps({"type": "context.compacted"}),
    ]
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    (run_dir / "stdout.txt").write_bytes(raw)
    telemetry = {
        "attempt_id": aid,
        "source": "codex",
        "source_artifact": "stdout.txt",
        "source_sha256": sha256_bytes(raw),
    }

    with verification_cache.scope():
        cold_seen: list[tuple[int, object]] = []
        d_cold = Diagnostics()

        def on_cold(name, failed, diagnostic):
            cold_seen.append((d_cold.compactions, list(diagnostic["nested"])))
            diagnostic["nested"][0] = "MUTATED_BY_CALLBACK"

        d_cold.observe(state, telemetry, on_tool=on_cold)
        assert cold_seen == [(0, ["keep", "\ud800"])]
        assert d_cold.compactions == 1

        # Warm replay preserves exact ordering (compactions == 0 during tool) and fresh detached diagnostic
        warm_seen: list[tuple[int, object]] = []
        d_warm = Diagnostics()

        def on_warm(name, failed, diagnostic):
            warm_seen.append((d_warm.compactions, list(diagnostic["nested"])))

        d_warm.observe(state, telemetry, on_tool=on_warm)
        assert warm_seen == [(0, ["keep", "\ud800"])]
        assert d_warm.compactions == 1

        # Mid-stream callback exception stops replay before subsequent compaction
        d_err = Diagnostics()
        with pytest.raises(RuntimeError, match="boom"):
            d_err.observe(state, telemetry, on_tool=lambda *_: (_ for _ in ()).throw(RuntimeError("boom")))
        assert d_err.compactions == 0

        # Replacing stdout.txt on disk within the SAME cache scope MUST still fail live SHA-256 authentication
        (run_dir / "stdout.txt").write_bytes(b'{"type": "turn.completed"}\n')
        with pytest.raises(ValueError, match="Tool events differ"):
            Diagnostics().observe(state, telemetry)


def test_wave3_delivered_digests_cache_binds_actual_scope_content(tmp_path):
    from ergora.agents.attempts import run_delivery
    from ergora.storage import verification_cache

    out_dir = tmp_path / "attempt"
    out_dir.mkdir()
    raw = b'{"ok": true}\n'
    (out_dir / "stdout.txt").write_bytes(raw)
    digest = sha256_bytes(raw)
    calls = 0

    class _FakeAdapter:
        telemetry_artifact = "stdout.txt"
        telemetry_byte_limit = 65_536

        def delivered_task_mcp_read_digests(self, output, scope, *, interrupted=False, expected_sha256=None):
            nonlocal calls
            calls += 1
            return frozenset({"has-max"}) if "max_response_bytes" in scope else None

    scope: dict = {"tools": ["list", "read"]}
    common = {"adapter": _FakeAdapter(), "output": out_dir, "scope": scope, "digest": "fixed-stale-digest"}
    run = {"telemetry": {"source_sha256": digest}}
    with verification_cache.scope():
        assert run_delivery._delivered_digests(common, run) is None
        assert calls == 1
        assert run_delivery._delivered_digests(common, run) is None
        assert calls == 1
        # Mutating scope in place with unchanged common["digest"] MUST NOT hit the stale cache entry
        scope["max_response_bytes"] = 16_384
        assert run_delivery._delivered_digests(common, run) == frozenset({"has-max"})
        assert calls == 2

        # Tampering stdout.txt on disk MUST NOT reuse cached result on warm hit
        (out_dir / "stdout.txt").write_bytes(b'{"tampered": true}\n')
        assert run_delivery._delivered_digests(common, run) == frozenset({"has-max"})
        assert calls == 3


def test_wave3_diagnostics_bounded_trace_admission_and_exhausted_budget(tmp_path, monkeypatch):
    from ergora.operations import _attempt_diagnostics
    from ergora.operations._attempt_diagnostics import Diagnostics
    from ergora.storage import verification_cache
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    aid = "e" * 32
    run_dir = state.root / "runs" / aid
    run_dir.mkdir(parents=True)
    big_raw = (
        json.dumps({
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "tool": "read",
                "status": "completed",
                "result": {"isError": False, "payload": "x" * 1024},
            },
        }) + "\n"
    ).encode("utf-8")
    (run_dir / "stdout.txt").write_bytes(big_raw)
    telemetry = {
        "attempt_id": aid,
        "source": "codex",
        "source_artifact": "stdout.txt",
        "source_sha256": sha256_bytes(big_raw),
    }

    # Oversized trace exceeds per-trace limit -> falls back cleanly without caching
    monkeypatch.setattr(_attempt_diagnostics, "_MAX_DIAG_TRACE_CHARS", 256)
    with verification_cache.scope():
        d1 = Diagnostics()
        d1.observe(state, telemetry)
        assert (Diagnostics.observe, "codex", telemetry["source_sha256"]) not in (verification_cache.current() or {})

    # Exhausted cumulative budget skips cold trace serialization altogether
    monkeypatch.setattr(_attempt_diagnostics, "_MAX_DIAG_TRACE_CHARS", 512_000)
    monkeypatch.setattr(_attempt_diagnostics, "_MAX_DIAG_TRACE_TOTAL_CHARS", 100)
    with verification_cache.scope():
        cache = verification_cache.current()
        assert cache is not None
        cache[_attempt_diagnostics._DIAG_TRACE_BUDGET_KEY] = 100
        d2 = Diagnostics()
        d2.observe(state, telemetry)
        assert (Diagnostics.observe, "codex", telemetry["source_sha256"]) not in cache


def test_scaffold_forge_from_opportunity_cli_and_out_dir_fail_closed(tmp_path, capsys):
    import os
    import stat

    state = State(tmp_path / "home")
    _seed_project(state, tmp_path, "demo")
    # Seed two distinct model regimes on the same workflow to guarantee an assumption_revalidation opportunity.
    rid1 = "a1" * 8
    rid2 = "b2" * 8
    _insert_run(
        state,
        rid1,
        project="demo",
        workflow_id="engineering-review",
        status="completed",
        routes=[{"tool": "codex", "model": "gpt-5.4"}],
    )
    _insert_run(
        state,
        rid2,
        project="demo",
        workflow_id="engineering-review",
        status="completed",
        routes=[{"tool": "antigravity-cli", "model": "gemini-4-neon-high"}],
    )

    opps = _exp(state, capsys, "opportunities", "--project", "demo")
    assert opps["opportunities"], opps
    target_opp = opps["opportunities"][0]
    opp_key = target_opp["opportunity_key"]

    scaffold = _exp(
        state,
        capsys,
        "scaffold-forge",
        "--project",
        "demo",
        "--opportunity",
        opp_key,
    )
    assert scaffold["execution_authorized"] is False
    assert scaffold["advisory_only"] is True
    assert scaffold["opportunity"]["opportunity_key"] == opp_key
    assert target_opp["workflow_id"] in scaffold["forge_task_brief"]
    assert target_opp["objective"] in scaffold["forge_task_brief"]
    assert rid1 in scaffold["forge_task_brief"] or rid2 in scaffold["forge_task_brief"]
    manifest_tpl = scaffold["comparison_manifest_template"]
    assert manifest_tpl["advisory_only"] is True
    assert manifest_tpl["execution_authorized"] is False
    assert list(manifest_tpl["arms"]) == target_opp["suggested_comparison"]["arms"] == ["incumbent", "simplified"]
    assert "proposed" not in scaffold["forge_task_brief"]
    assert "+" not in manifest_tpl["model_id"]
    assert manifest_tpl["observed_model_regimes"] == ["antigravity-cli/gemini-4-neon-high", "codex/gpt-5.4"]
    assert manifest_tpl["improvement_objective"] == target_opp["objective"]
    assert manifest_tpl["opportunity_key"] == opp_key
    assert "ergora exp verify-comparison" in scaffold["next_commands"]["verify_comparison"]
    assert opp_key in scaffold["next_commands"]["verify_comparison"]
    assert "ergora exp adopt" in scaffold["next_commands"]["adopt"]

    # Unknown opportunity_key fails cleanly.
    err = _exp(
        state,
        capsys,
        "scaffold-forge",
        "--project",
        "demo",
        "--opportunity",
        "0" * 64,
        code=2,
    )
    assert "Unknown opportunity_key" in err

    # --out writes 0700 directory with 0600 files cleanly.
    out_dir = tmp_path / "forge-out"
    scaffold_out = _exp(
        state,
        capsys,
        "scaffold-forge",
        "--project",
        "demo",
        "--opportunity",
        opp_key,
        "--out",
        out_dir,
    )
    assert scaffold_out == scaffold
    assert out_dir.is_dir()
    if os.name == "posix":
        assert stat.S_IMODE(out_dir.stat().st_mode) == 0o700
    for filename in ("forge_task.md", "comparison_manifest_template.json", "scaffold.json"):
        fpath = out_dir / filename
        assert fpath.is_file()
        if os.name == "posix":
            assert stat.S_IMODE(fpath.stat().st_mode) == 0o600
    assert (out_dir / "forge_task.md").read_text(encoding="utf-8") == scaffold["forge_task_brief"]
    assert json.loads((out_dir / "comparison_manifest_template.json").read_text(encoding="utf-8")) == manifest_tpl
    assert json.loads((out_dir / "scaffold.json").read_text(encoding="utf-8")) == scaffold

    # Fail closed if --out directory already exists.
    err_exists = _exp(
        state,
        capsys,
        "scaffold-forge",
        "--project",
        "demo",
        "--opportunity",
        opp_key,
        "--out",
        out_dir,
        code=2,
    )
    assert "already exists" in err_exists

    # Fail closed if --out has a symlink ancestor (never creates target inside symlink).
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    link_parent = tmp_path / "link-parent"
    link_parent.symlink_to(real_parent)
    err_symlink = _exp(
        state,
        capsys,
        "scaffold-forge",
        "--project",
        "demo",
        "--opportunity",
        opp_key,
        "--out",
        link_parent / "nested-out",
        code=2,
    )
    assert "symbolic link" in err_symlink
    assert not (real_parent / "nested-out").exists()


def test_scaffold_forge_out_dir_atomic_no_partial_dir_on_write_error(tmp_path, capsys, monkeypatch):
    from ergora.storage import assets as storage_assets

    state = State(tmp_path / "home")
    _seed_project(state, tmp_path, "demo")
    _insert_run(
        state,
        "c1" * 8,
        project="demo",
        workflow_id="engineering-review",
        status="completed",
        routes=[{"tool": "codex", "model": "gpt-5.4"}],
    )
    _insert_run(
        state,
        "d2" * 8,
        project="demo",
        workflow_id="engineering-review",
        status="completed",
        routes=[{"tool": "antigravity-cli", "model": "gemini-4-neon-high"}],
    )
    opps = _exp(state, capsys, "opportunities", "--project", "demo")
    opp_key = opps["opportunities"][0]["opportunity_key"]

    out_dir = tmp_path / "atomic-forge-out"
    orig_write_at = storage_assets.write_exclusive_bytes_at
    orig_write_win = storage_assets.write_atomic_bytes
    calls = {"n": 0}

    def failing_write_at(directory_fd, name, data):
        calls["n"] += 1
        if calls["n"] == 2:
            import os
            partial_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
            try:
                os.write(partial_fd, b"partial-bytes")
            finally:
                os.close(partial_fd)
            raise OSError("simulated ENOSPC on second file")
        return orig_write_at(directory_fd, name, data)

    def failing_write_win(path, data, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated ENOSPC on second file")
        return orig_write_win(path, data, **kwargs)

    monkeypatch.setattr(storage_assets, "write_exclusive_bytes_at", failing_write_at)
    monkeypatch.setattr(storage_assets, "write_atomic_bytes", failing_write_win)

    err = _exp(
        state,
        capsys,
        "scaffold-forge",
        "--project",
        "demo",
        "--opportunity",
        opp_key,
        "--out",
        out_dir,
        code=2,
    )
    assert "simulated ENOSPC" in err
    assert not out_dir.exists()
    # Neither --out nor any leftover temporary staging directory remains in tmp_path.
    assert not [p for p in tmp_path.iterdir() if "atomic-forge-out" in p.name]

    # Retrying after the transient failure succeeds cleanly at the exact same --out path.
    monkeypatch.setattr(storage_assets, "write_exclusive_bytes_at", orig_write_at)
    monkeypatch.setattr(storage_assets, "write_atomic_bytes", orig_write_win)
    scaffold = _exp(
        state,
        capsys,
        "scaffold-forge",
        "--project",
        "demo",
        "--opportunity",
        opp_key,
        "--out",
        out_dir,
    )
    assert out_dir.is_dir()
    assert (out_dir / "scaffold.json").is_file()
    assert scaffold["opportunity"]["opportunity_key"] == opp_key


def test_scaffold_forge_manifest_schema_valid_cases_arms_and_model_id(tmp_path, capsys):
    # 1. Two-arm opportunity (assumption_revalidation across 2 model regimes)
    state_2arm = State(tmp_path / "home-2arm")
    _seed_project(state_2arm, tmp_path / "proj-2arm", "demo")
    _insert_run(
        state_2arm,
        "e1" * 8,
        project="demo",
        workflow_id="engineering-review",
        status="completed",
        routes=[{"tool": "codex", "model": "gpt-5.4"}],
    )
    _insert_run(
        state_2arm,
        "e2" * 8,
        project="demo",
        workflow_id="engineering-review",
        status="completed",
        routes=[{"tool": "antigravity-cli", "model": "gemini-4-neon-high"}],
    )
    opps_2arm = _exp(state_2arm, capsys, "opportunities", "--project", "demo")
    opp_2arm = next(o for o in opps_2arm["opportunities"] if o["suggested_comparison"]["arms"] == ["incumbent", "simplified"])
    scaffold_2arm = _exp(
        state_2arm,
        capsys,
        "scaffold-forge",
        "--project", "demo",
        "--opportunity", opp_2arm["opportunity_key"],
    )
    tpl_2arm = scaffold_2arm["comparison_manifest_template"]
    assert list(tpl_2arm["arms"]) == ["incumbent", "simplified"]
    assert "proposed" not in tpl_2arm["arms"]
    assert "proposed" not in tpl_2arm["objective"]
    assert "proposed" not in scaffold_2arm["forge_task_brief"]
    assert "+" not in tpl_2arm["model_id"]
    assert tpl_2arm["model_id"] == "<MODEL_ID>"
    assert tpl_2arm["observed_model_regimes"] == ["antigravity-cli/gemini-4-neon-high", "codex/gpt-5.4"]
    assert tpl_2arm["repeats"] == 3 and tpl_2arm["min_repeats"] == 3
    assert len(tpl_2arm["cases"]) == 2
    for idx, raw_case in enumerate(tpl_2arm["cases"]):
        assert raw_case["kind"] in forge._KINDS
        forge.CaseSpec(**{**raw_case, "input_digest": f"{idx + 1}" * 64}).validate()

    # 2. Three-arm opportunity (reliability drag -> ["incumbent", "simplified", "proposed"])
    state_3arm = State(tmp_path / "home-3arm")
    _seed_project(state_3arm, tmp_path / "proj-3arm", "demo")
    for idx in range(3):
        _insert_run(
            state_3arm,
            f"f{idx}" * 8,
            project="demo",
            workflow_id="engineering-review",
            status="failed",
            routes=[{"tool": "codex", "model": "gpt-5.4"}],
        )
    opps_3arm = _exp(state_3arm, capsys, "opportunities", "--project", "demo")
    opp_3arm = next(
        o for o in opps_3arm["opportunities"]
        if o["suggested_comparison"]["arms"] == ["incumbent", "simplified", "proposed"]
    )
    scaffold_3arm = _exp(
        state_3arm,
        capsys,
        "scaffold-forge",
        "--project", "demo",
        "--opportunity", opp_3arm["opportunity_key"],
    )
    tpl_3arm = scaffold_3arm["comparison_manifest_template"]
    assert set(tpl_3arm["arms"]) == {"incumbent", "simplified", "proposed"}
    assert tpl_3arm["suggested_arms"] == ["incumbent", "simplified", "proposed"]
    assert "proposed" in scaffold_3arm["forge_task_brief"]
    assert "+" not in tpl_3arm["model_id"]
    for idx, raw_case in enumerate(tpl_3arm["cases"]):
        assert raw_case["kind"] in forge._KINDS
        forge.CaseSpec(**{**raw_case, "input_digest": f"{idx + 3}" * 64}).validate()


@pytest.mark.skipif(sys.platform != "linux", reason="HostRunner.compare requires Linux Landlock/seccomp")
def test_exp_compare_cli_end_to_end_verify_adopt_assess_revert_and_fail_closed(forge_builder, capsys, tmp_path):
    import os
    import stat

    state, build, _, key = forge_builder
    arms = {
        "incumbent": build("incumbent", prompt="Verbose legacy prompt. " * 20),
        "simplified": build("simplified", prompt="Concise."),
    }
    inc_digest = arms["incumbent"].digests()["workflow_digest"]
    cand_digest = arms["simplified"].digests()["workflow_digest"]

    manifest_path = tmp_path / "manifest.json"
    manifest_doc = {
        "run_id": "exp-compare-cli-1",
        "objective": "Compare incumbent and simplified arms for review (simplification)",
        "improvement_objective": "simplification",
        "environment": "cpu",
        "model_id": "codex/gpt-5.4",
        "routing_id": "route-1",
        "reasoning_mode": "fixed",
        "effort": "high",
        "sampling": {"temperature": 0},
        "budget_micros": 1000,
        "wall_seconds": 60.0,
        "repeats": 1,
        "min_repeats": 1,
        "head": "a" * 40,
        "leaf": "root/author",
        "attempt": "try-1",
        "cases": [
            {
                "case_id": "fault",
                "input_digest": "1" * 64,
                "kind": "review_fault",
                "oracle": {"required_defects": ["scope"]},
                "protected": False,
                "role": "target",
            },
            {
                "case_id": "clean",
                "input_digest": "2" * 64,
                "kind": "review_clean",
                "oracle": {},
                "protected": True,
                "role": "control",
            },
        ],
    }
    manifest_path.write_text(json.dumps(manifest_doc), encoding="utf-8")

    obs_path = tmp_path / "observations.json"
    obs_doc = {
        "observations": {
            "incumbent": {
                "fault": [{"cost_micros": 2, "violations": [], "decision": "request-changes", "defects": ["scope"], "audited": True}],
                "clean": [{"cost_micros": 2, "violations": [], "decision": "approve", "defects": [], "audited": True}],
            },
            "simplified": {
                "fault": [{"cost_micros": 1, "violations": [], "decision": "request-changes", "defects": ["scope"], "audited": True}],
                "clean": [{"cost_micros": 1, "violations": [], "decision": "approve", "defects": [], "audited": True}],
            },
        },
    }
    obs_path.write_text(json.dumps(obs_doc), encoding="utf-8")

    key_path = tmp_path / "host.key"
    key_path.write_bytes(key)
    archive_out = tmp_path / "comparison-archive.json"

    base_compare_args = [
        "compare",
        "--manifest", manifest_path,
        "--arm", f"incumbent={arms['incumbent'].manifest}",
        "--arm", f"simplified={arms['simplified'].manifest}",
        "--observations", obs_path,
        "--key-file", key_path,
    ]

    # Fail-closed rejections before running HostRunner.compare
    archive_out.write_bytes(b"existing-archive")
    err_exists = _exp(state, capsys, *base_compare_args, "--out", archive_out, code=2)
    assert "already exists" in err_exists
    assert archive_out.read_bytes() == b"existing-archive"
    archive_out.unlink()

    short_key = tmp_path / "short.key"
    short_key.write_bytes(b"short")
    assert "at least 32 bytes" in _exp(
        state, capsys,
        "compare", "--manifest", manifest_path,
        "--arm", f"incumbent={arms['incumbent'].manifest}",
        "--arm", f"simplified={arms['simplified'].manifest}",
        "--observations", obs_path,
        "--key-file", short_key,
        "--out", archive_out,
        code=2,
    )
    assert not archive_out.exists()

    assert "Duplicate --arm" in _exp(
        state, capsys,
        "compare", "--manifest", manifest_path,
        "--arm", f"incumbent={arms['incumbent'].manifest}",
        "--arm", f"incumbent={arms['simplified'].manifest}",
        "--observations", obs_path,
        "--key-file", key_path,
        "--out", archive_out,
        code=2,
    )

    if os.name == "posix":
        link_key = tmp_path / "link.key"
        link_key.symlink_to(key_path)
        assert _exp(
            state, capsys,
            "compare", "--manifest", manifest_path,
            "--arm", f"incumbent={arms['incumbent'].manifest}",
            "--arm", f"simplified={arms['simplified'].manifest}",
            "--observations", obs_path,
            "--key-file", link_key,
            "--out", archive_out,
            code=2,
        )
        assert not archive_out.exists()

        real_out_dir = tmp_path / "real-out-dir"
        real_out_dir.mkdir()
        link_out_dir = tmp_path / "link-out-dir"
        link_out_dir.symlink_to(real_out_dir)
        assert "symbolic link" in _exp(
            state, capsys, *base_compare_args, "--out", link_out_dir / "out.json", code=2,
        )
        assert not (real_out_dir / "out.json").exists()

    # Turnkey CLI: exp compare -> exp verify-comparison -> exp adopt -> exp assess -> exp revert
    compared = _exp(state, capsys, *base_compare_args, "--out", archive_out)
    assert archive_out.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(archive_out.stat().st_mode) == 0o600
    assert compared["status"] == "passed"
    assert compared["winner_arm"] == "simplified"
    assert compared["comparative_verdict"] == "parsimony_gain"
    assert compared["archive_sha256"] == sha256_bytes(archive_out.read_bytes())
    assert compared["workflow_digests"] == {"incumbent": inc_digest, "simplified": cand_digest}

    receipt_path = tmp_path / "verification-receipt.json"
    verified = _exp(
        state, capsys,
        "verify-comparison",
        "--project", "demo",
        "--target-kind", "workflow",
        "--target-id", "review",
        "--objective", "simplification",
        "--incumbent-digest", inc_digest,
        "--candidate-digest", cand_digest,
        "--archive", archive_out,
        "--trust-key-file", key_path,
        "--out", receipt_path,
    )
    assert verified["verdict"] == "eligible"
    assert verified["winner_arm"] == "simplified"
    assert verified["selected_digest"] == cand_digest

    adopted = _exp(
        state, capsys,
        "adopt",
        "--id", verified["optimization_id"],
        "--expected-revision", verified["revision"],
        "--selected-digest", cand_digest,
        "--verification", receipt_path,
        "--approve",
    )
    assert adopted["status"] == "adopted" and adopted["selected_digest"] == cand_digest

    assessed = _exp(state, capsys, "assess", "--id", adopted["id"])
    assert assessed["status"] == "adopted" and assessed["assessment"] == "insufficient_exposure"

    reverted = _exp(
        state, capsys,
        "revert",
        "--id", assessed["id"],
        "--expected-revision", assessed["revision"],
        "--reason", "exp compare cli e2e revert",
    )
    assert reverted["status"] == "reverted" and reverted["selected_digest"] == inc_digest

    # Raw workflow bundle arms + --deps-dir also stage cleanly via exp compare
    folder = arms["incumbent"].manifest.parent
    inc_wf_dir = folder / f"{arms['incumbent'].manifest.name}-bundle"
    simp_wf_dir = folder / f"{arms['simplified'].manifest.name}-bundle"
    deps_dir = folder / "deps"

    bundle_archive = tmp_path / "bundle-archive.json"
    compared_bundle = _exp(
        state, capsys,
        "compare",
        "--manifest", manifest_path,
        "--arm", f"incumbent={inc_wf_dir}",
        "--arm", f"simplified={simp_wf_dir}",
        "--deps-dir", deps_dir,
        "--observations", obs_path,
        "--key-file", key_path,
        "--out", bundle_archive,
    )
    assert compared_bundle["status"] == "passed"
    assert compared_bundle["winner_arm"] == "simplified"
    assert forge.replay_host_check(bundle_archive.read_bytes(), key=key)["winner_arm"] == "simplified"


@pytest.mark.skipif(sys.platform != "linux", reason="HostRunner.compare requires Linux Landlock/seccomp")
def test_exp_compare_declared_arm_digests_grader_validation_and_transitive_preset_closure(forge_builder, capsys, tmp_path):
    from ergora.definitions import workflows
    from ergora.improvement import template_forge_compare as forge_compare

    state, build, _, key = forge_builder
    arms = {
        "incumbent": build("incumbent", prompt="Verbose legacy prompt. " * 20),
        "simplified": build("simplified", prompt="Concise."),
    }
    inc_digest = arms["incumbent"].digests()["workflow_digest"]
    cand_digest = arms["simplified"].digests()["workflow_digest"]

    base_manifest = {
        "run_id": "exp-compare-validation-1",
        "objective": "Compare incumbent and simplified arms",
        "improvement_objective": "simplification",
        "environment": "cpu",
        "model_id": "codex/gpt-5.4",
        "routing_id": "route-1",
        "reasoning_mode": "fixed",
        "effort": "high",
        "sampling": {"temperature": 0},
        "budget_micros": 1000,
        "wall_seconds": 60.0,
        "head": "a" * 40,
        "leaf": "root/author",
        "attempt": "try-1",
        "cases": [
            {"case_id": "fault", "input_digest": "1" * 64, "kind": "review_fault", "oracle": {"required_defects": ["scope"]}, "protected": False, "role": "target"},
            {"case_id": "clean", "input_digest": "2" * 64, "kind": "review_clean", "oracle": {}, "protected": True, "role": "control"},
        ],
    }
    obs_path = tmp_path / "obs.json"
    obs_path.write_text(json.dumps({
        "observations": {
            "incumbent": {
                "fault": [{"cost_micros": 2, "violations": [], "decision": "request-changes", "defects": ["scope"], "audited": True}],
                "clean": [{"cost_micros": 2, "violations": [], "decision": "approve", "defects": [], "audited": True}],
            },
            "simplified": {
                "fault": [{"cost_micros": 1, "violations": [], "decision": "request-changes", "defects": ["scope"], "audited": True}],
                "clean": [{"cost_micros": 1, "violations": [], "decision": "approve", "defects": [], "audited": True}],
            },
        },
    }), encoding="utf-8")
    key_path = tmp_path / "host.key"
    key_path.write_bytes(key)

    def run_with_manifest(doc: dict, name: str, *, code: int = 0):
        mpath = tmp_path / f"manifest-{name}.json"
        mpath.write_text(json.dumps(doc), encoding="utf-8")
        out = tmp_path / f"out-{name}.json"
        res = _exp(
            state, capsys,
            "compare",
            "--manifest", mpath,
            "--arm", f"incumbent={arms['incumbent'].manifest}",
            "--arm", f"simplified={arms['simplified'].manifest}",
            "--observations", obs_path,
            "--key-file", key_path,
            "--out", out,
            code=code,
        )
        return res, out

    # (a) Concrete arm digest mismatch rejected; exact placeholders and concrete matching digests accepted.
    err_swap, out_swap = run_with_manifest(
        {**base_manifest, "arms": {
            "incumbent": {"role": "incumbent", "workflow_digest": cand_digest},
            "simplified": {"role": "simplified", "workflow_digest": inc_digest},
        }},
        "swap",
        code=2,
    )
    assert "workflow_digest mismatch" in err_swap and not out_swap.exists()

    err_bad_placeholder, _ = run_with_manifest(
        {**base_manifest, "arms": {
            "incumbent": {"role": "incumbent", "workflow_digest": "<UNRECOGNIZED>"},
            "simplified": {"role": "simplified", "workflow_digest": "<SIMPLIFIED_WORKFLOW_SHA256>"},
        }},
        "bad-ph",
        code=2,
    )
    assert "workflow_digest" in err_bad_placeholder

    err_role_set, _ = run_with_manifest(
        {**base_manifest, "arms": {
            "incumbent": {"role": "incumbent", "workflow_digest": inc_digest},
            "proposed": {"role": "proposed", "workflow_digest": cand_digest},
        }},
        "bad-roles",
        code=2,
    )
    assert "do not match supplied arms" in err_role_set

    ok_placeholders, out_ph = run_with_manifest(
        {**base_manifest, "grader_sha256": "<GRADER_SHA256>", "arms": {
            "incumbent": {"role": "incumbent", "workflow_digest": "<INCUMBENT_WORKFLOW_SHA256>"},
            "simplified": {"role": "simplified", "workflow_digest": "<SIMPLIFIED_WORKFLOW_SHA256>"},
        }},
        "ok-ph",
    )
    assert ok_placeholders["status"] == "passed" and out_ph.is_file()

    ok_concrete, out_conc = run_with_manifest(
        {**base_manifest, "arms": {
            "incumbent": {"role": "incumbent", "workflow_digest": inc_digest},
            "simplified": {"role": "simplified", "workflow_digest": cand_digest},
        }},
        "ok-concrete",
    )
    assert ok_concrete["status"] == "passed" and out_conc.is_file()

    # (f) Malformed grader_sha256 values are rejected explicitly (never silently replaced).
    for idx, bad_grader in enumerate((False, 123, None, "", "<invalid", "A" * 64)):
        err_grader, out_grader = run_with_manifest(
            {**base_manifest, "grader_sha256": bad_grader},
            f"bad-grader-{idx}",
            code=2,
        )
        assert "grader_sha256" in err_grader and not out_grader.exists()

    # (c) Nested transitive preset dependency closure (outer workflow -> preset sub-workflow -> preset agents).
    probe_state = State(tmp_path / "preset-ref-probe")
    dev_loop = workflows.install_preset(probe_state, "dev-loop")["root"]
    dev_loop_doc = workflows.get(probe_state, dev_loop["id"], dev_loop["version"])["definition"]
    outer_doc = {
        "schema_version": 1,
        "id": "outer-preset-wrapper",
        "version": "1.0.0",
        "description": "Wrap bundled preset workflow to test transitive closure.",
        "resources": [{"id": "outer-inst", "kind": "instructions", "path": "instructions.md"}],
        "permissions": dev_loop_doc["permissions"],
        "limits": dev_loop_doc["limits"],
        "inputs": ["task"],
        "outputs": {"result": {"node": "inner", "output": "result"}},
        "nodes": [wf.child("inner", dev_loop)],
    }
    outer_bundle = wf.write_bundle(tmp_path / "outer-bundle", outer_doc, "Wrapper instructions.")
    empty_state = State(tmp_path / "empty-library-home")
    staged, _ = forge_compare.stage_arms(
        {"incumbent": outer_bundle},
        tmp_path / "transitive-stage",
        state=empty_state,
    )
    digests = staged["incumbent"].digests()
    closure_ids = {(ref["kind"], ref["id"]) for ref in digests["dependency_closure"]}
    assert ("workflow", "ergora-dev-loop") in closure_ids
    assert ("workflow", "ergora-orthogonal-review-compact") in closure_ids
    assert ("agent", "ergora-dev-implementer") in closure_ids
    assert ("agent", "ergora-structure-quality-reviewer") in closure_ids
    assert ("agent", "ergora-correctness-test-reviewer") in closure_ids


def test_sealed_holdout_query_budget_rotation_and_dev_vs_holdout_gap(forge_builder, monkeypatch):
    state, build, make_runner, key = forge_builder
    arms_a = {
        "incumbent": build("incumbent", prompt="Verbose prompt. " * 15),
        "simplified": build("simplified", prompt="Concise A."),
    }
    arms_b = {
        "incumbent": arms_a["incumbent"],
        "simplified": build("simplified", prompt="Concise B."),
    }
    arms_c = {
        "incumbent": arms_a["incumbent"],
        "simplified": build("simplified", prompt="Concise C."),
    }
    arms_d = {
        "incumbent": arms_a["incumbent"],
        "simplified": build("simplified", prompt="Concise D."),
    }
    inc_digest = arms_a["incumbent"].digests()["workflow_digest"]

    # Validate ComparisonManifest split / holdout_epoch / max_holdout_queries constraints
    r_bad = make_runner()
    with pytest.raises(ValueError, match="Unsupported comparison split"):
        _manifest(arms_a, r_bad, improvement_objective="capability", split="train").document()
    with pytest.raises(ValueError, match="Invalid holdout_epoch"):
        _manifest(arms_a, r_bad, improvement_objective="capability", split="dev", holdout_epoch="ep1").document()
    with pytest.raises(ValueError, match="Invalid max_holdout_queries"):
        _manifest(arms_a, r_bad, improvement_objective="capability", split="sealed_holdout", max_holdout_queries=0).document()

    eight = [f"d{i}" for i in range(8)]
    # Strictly disjoint input_digests across dev, holdout epoch-1, and holdout epoch-2
    dev_primary = forge.CaseSpec("primary-dev", "a" * 64, "review_fault", {"required_defects": ["scope"]})
    dev_case = forge.CaseSpec("dev-multi", "1" * 64, "review_fault", {"required_defects": eight})
    dev_clean = forge.CaseSpec("clean-dev", "b" * 64, "review_clean")

    ho1_primary = forge.CaseSpec("primary-ho1", "c" * 64, "review_fault", {"required_defects": ["scope"]})
    holdout_case_1 = forge.CaseSpec("holdout-1", "2" * 64, "review_fault", {"required_defects": eight})
    ho1_clean = forge.CaseSpec("clean-ho1", "d" * 64, "review_clean")

    ho2_primary = forge.CaseSpec("primary-ho2", "6" * 64, "review_fault", {"required_defects": ["scope"]})
    holdout_case_2 = forge.CaseSpec("holdout-2", "3" * 64, "review_fault", {"required_defects": eight})
    ho2_clean = forge.CaseSpec("clean-ho2", "7" * 64, "review_clean")

    def run_and_verify(
        arms_pair, cases, *, split, holdout_epoch=None, max_q=None, cand_defects=6, seed=1,
        caller_max_q=None, dev_opt_id=None, dev_receipt=None,
    ):
        runner = make_runner()
        opts: dict = {"improvement_objective": "capability", "sampling": {"seed": seed}}
        if split is not None:
            opts["split"] = split
        if holdout_epoch is not None:
            opts["holdout_epoch"] = holdout_epoch
        if max_q is not None:
            opts["max_holdout_queries"] = max_q
        manifest = _manifest(arms_pair, runner, cases=cases, **opts)

        def grade(arm, case, _repeat):
            if case.startswith("primary"):
                return {"decision": "request-changes", "defects": ["scope"], "audited": True}
            if case.startswith("clean"):
                return {"decision": "approve", "defects": [], "audited": True}
            k = cand_defects if arm == "simplified" else 2
            return {"decision": "request-changes", "defects": eight[:k], "audited": True}

        _grader(monkeypatch, grade)
        archive = runner.compare(arms_pair, manifest, key=key)
        cand_digest = arms_pair["simplified"].digests()["workflow_digest"]
        return rsi_custody.verify_comparison_optimization(
            state,
            project="demo",
            target={"kind": "workflow", "id": "review"},
            improvement_objective="capability",
            incumbent_digest=inc_digest,
            candidate_digest=cand_digest,
            archive_bytes=archive,
            trust_key=key,
            max_holdout_queries=caller_max_q,
            dev_optimization_id=dev_opt_id,
            dev_receipt_sha256=dev_receipt,
        )

    # 1. Dev verification for candidate A: quality = mean([1.0, 7/8, 1.0]) = 23/24
    dev_a = run_and_verify(arms_a, (dev_primary, dev_case, dev_clean), split="dev", cand_defects=7, seed=10)
    assert dev_a["split"] == "dev" and dev_a["status"] == "eligible"
    assert dev_a["candidate_quality"] == pytest.approx((1.0 + 7 / 8 + 1.0) / 3)

    # Split contamination: sealed_holdout reusing dev_case MUST fail closed
    with pytest.raises(ValueError, match="holdout_split_contamination"):
        run_and_verify(arms_a, (ho1_primary, dev_case, ho1_clean), split="sealed_holdout", holdout_epoch="epoch-1", cand_defects=5, seed=99)

    # Duplicate input_digest within a single sealed_holdout archive MUST fail closed
    dup_case = forge.CaseSpec("holdout-dup", holdout_case_1.input_digest, "review_fault", {"required_defects": eight})
    with pytest.raises(ValueError, match="Duplicate case input_digest"):
        run_and_verify(arms_a, (ho1_primary, holdout_case_1, dup_case, ho1_clean), split="sealed_holdout", holdout_epoch="epoch-1", cand_defects=5, seed=98)

    # 2. First sealed_holdout verification for candidate A (epoch-1): auto-matches authenticated dev_a & binds dev provenance!
    ho_1 = run_and_verify(arms_a, (ho1_primary, holdout_case_1, ho1_clean), split="sealed_holdout", holdout_epoch="epoch-1", cand_defects=5, seed=11)
    assert ho_1["split"] == "sealed_holdout" and ho_1["holdout_epoch"] == "epoch-1"
    assert ho_1["dev_optimization_id"] == dev_a["id"]
    assert ho_1["dev_receipt_sha256"] == dev_a["verification_blob"]
    assert ho_1["dev_vs_holdout_gap"] == pytest.approx((7 / 8 - 5 / 8) / 3)
    # Cold verification & signed receipt recovery work with dev provenance binding
    assert rsi_custody.verification_receipt(state, optimization_id=ho_1["id"], expected_revision=ho_1["revision"]) == ho_1["verification_receipt"]

    # Split relabeling attack: dev or unlabeled comparison reusing a sealed_holdout digest MUST fail closed
    with pytest.raises(ValueError, match="holdout_split_contamination"):
        run_and_verify(arms_b, (dev_primary, holdout_case_1, dev_clean), split="dev", cand_defects=5, seed=97)
    with pytest.raises(ValueError, match="holdout_split_contamination"):
        run_and_verify(arms_b, (dev_primary, holdout_case_1, dev_clean), split=None, cand_defects=5, seed=96)

    # Mismatched explicit dev_optimization_id (candidate A dev record supplied for candidate B) MUST fail closed
    with pytest.raises(ValueError, match="Dev comparison provenance"):
        run_and_verify(
            arms_b, (ho1_primary, holdout_case_1, ho1_clean),
            split="sealed_holdout", holdout_epoch="epoch-1", cand_defects=5, seed=95,
            dev_opt_id=dev_a["id"],
        )

    # 3. Second and third sealed_holdout queries against the same holdout_case_1 digest succeed (budget = 3)
    ho_2 = run_and_verify(arms_b, (ho1_primary, holdout_case_1, ho1_clean), split="sealed_holdout", holdout_epoch="epoch-1", cand_defects=5, seed=12)
    ho_3 = run_and_verify(arms_c, (ho1_primary, holdout_case_1, ho1_clean), split="sealed_holdout", holdout_epoch="epoch-1", cand_defects=5, seed=13)
    assert ho_2["status"] == "eligible" and ho_3["status"] == "eligible"
    assert "dev_vs_holdout_gap" not in ho_2  # No dev record for candidate B

    # 4. Fourth query reusing holdout_case_1 (even with bumped epoch AND larger max_holdout_queries=100!) fails closed
    with pytest.raises(ValueError, match="holdout_budget_exhausted"):
        run_and_verify(
            arms_d, (ho1_primary, holdout_case_1, ho1_clean),
            split="sealed_holdout", holdout_epoch="epoch-2", max_q=100, caller_max_q=100, cand_defects=5, seed=14,
        )

    # 5. Rotating to genuinely unseen case input_digests in epoch-2 with max_q=1 succeeds,
    #    and a follow-up with max_q=100 CANNOT renew the exhausted limit=1!
    ho_fresh = run_and_verify(
        arms_d, (ho2_primary, holdout_case_2, ho2_clean),
        split="sealed_holdout", holdout_epoch="epoch-2", max_q=1, cand_defects=6, seed=15,
    )
    assert ho_fresh["status"] == "eligible" and ho_fresh["holdout_epoch"] == "epoch-2"
    with pytest.raises(ValueError, match="holdout_budget_exhausted"):
        run_and_verify(
            arms_c, (ho2_primary, holdout_case_2, ho2_clean),
            split="sealed_holdout", holdout_epoch="epoch-2", max_q=100, caller_max_q=100, cand_defects=6, seed=16,
        )


def test_efficiency_objective_allows_sharper_prompt_with_lower_runtime_cost(forge_builder, monkeypatch):
    state, build, make_runner, key = forge_builder
    arms = {
        "incumbent": build("incumbent", prompt="Short."),
        "proposed": build("proposed", prompt="Sharper targeted guidance reducing wasted tool turns. " * 4),
    }

    def grade(arm, case, _repeat):
        cost = 20 if arm == "proposed" else 80
        if case == "fault":
            return {"cost_micros": cost, "decision": "request-changes", "defects": ["scope"], "audited": True}
        return {"cost_micros": cost, "decision": "approve", "defects": [], "audited": True}

    _grader(monkeypatch, grade)
    r_eff = make_runner()
    arch_eff = r_eff.compare(arms, _manifest(arms, r_eff, improvement_objective="efficiency"), key=key)
    res_eff = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="efficiency",
        incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms["proposed"].digests()["workflow_digest"],
        archive_bytes=arch_eff,
        trust_key=key,
    )
    assert res_eff["status"] == "eligible" and res_eff["comparative_verdict"] == "parsimony_gain"

    # Simplification STILL blocks prompt_bytes > 0 (mixed burden -> inconclusive, never eligible;
    # and with quality_gain + prompt_bytes > 0 -> explicitly rejected)
    r_simp = make_runner()
    arch_simp = r_simp.compare(arms, _manifest(arms, r_simp, improvement_objective="simplification"), key=key)
    res_simp = rsi_custody.verify_comparison_optimization(
        state,
        project="demo",
        target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification",
        incumbent_digest=arms["incumbent"].digests()["workflow_digest"],
        candidate_digest=arms["proposed"].digests()["workflow_digest"],
        archive_bytes=arch_simp,
        trust_key=key,
    )
    assert res_simp["status"] == "inconclusive"

    # 3-arm sealed_holdout archive verified for both challengers counts as ONE holdout query (no double-charge)
    arms_3 = {
        "incumbent": build("incumbent", prompt="Medium prompt. " * 10),
        "simplified": build("simplified", prompt="Short."),
        "proposed": build("proposed", prompt="Medium prompt. " * 5),
    }
    ho3_cases = (
        forge.CaseSpec("p3", "e" * 64, "review_fault", {"required_defects": ["scope"]}),
        forge.CaseSpec("c3", "f" * 64, "review_clean"),
    )
    r_3 = make_runner()
    m_3 = _manifest(
        arms_3, r_3, cases=ho3_cases, improvement_objective="simplification",
        split="sealed_holdout", holdout_epoch="epoch-3", max_holdout_queries=1,
    )
    _grader(monkeypatch, lambda _arm, case, _rep: (
        {"decision": "request-changes", "defects": ["scope"], "audited": True}
        if case == "p3" else {"decision": "approve", "defects": [], "audited": True}
    ))
    arch_3 = r_3.compare(arms_3, m_3, key=key)
    inc_3 = arms_3["incumbent"].digests()["workflow_digest"]
    v_prop = rsi_custody.verify_comparison_optimization(
        state, project="demo", target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification", incumbent_digest=inc_3,
        candidate_digest=arms_3["proposed"].digests()["workflow_digest"],
        archive_bytes=arch_3, trust_key=key,
    )
    v_simp = rsi_custody.verify_comparison_optimization(
        state, project="demo", target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification", incumbent_digest=inc_3,
        candidate_digest=arms_3["simplified"].digests()["workflow_digest"],
        archive_bytes=arch_3, trust_key=key,
    )
    assert v_prop["status"] == "rejected" and v_simp["status"] == "eligible"

    # Per-input ceiling isolation: a tighter limit on input X does NOT leak onto unrelated input Y
    x_case = forge.CaseSpec("px", "8" * 64, "review_fault", {"required_defects": ["scope"]})
    y_case = forge.CaseSpec("py", "9" * 64, "review_fault", {"required_defects": ["scope"]})
    arms_xy = {"incumbent": arms_3["incumbent"], "simplified": arms_3["simplified"]}
    r_x = make_runner()
    m_x = _manifest(arms_xy, r_x, cases=(x_case,), improvement_objective="simplification",
                    split="sealed_holdout", holdout_epoch="ep-x", max_holdout_queries=2, sampling={"seed": 31})
    _grader(monkeypatch, lambda *_args: {"decision": "request-changes", "defects": ["scope"], "audited": True})
    arch_x = r_x.compare(arms_xy, m_x, key=key)
    v_x = rsi_custody.verify_comparison_optimization(
        state, project="demo", target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification", incumbent_digest=inc_3,
        candidate_digest=arms_xy["simplified"].digests()["workflow_digest"],
        archive_bytes=arch_x, trust_key=key,
    )
    assert v_x["holdout_input_limits"] == {x_case.input_digest: 2}

    r_xy = make_runner()
    m_xy = _manifest(arms_xy, r_xy, cases=(x_case, y_case), improvement_objective="simplification",
                     split="sealed_holdout", holdout_epoch="ep-xy", max_holdout_queries=5, sampling={"seed": 32})
    arch_xy = r_xy.compare(arms_xy, m_xy, key=key)
    v_xy = rsi_custody.verify_comparison_optimization(
        state, project="demo", target={"kind": "workflow", "id": "review"},
        improvement_objective="simplification", incumbent_digest=inc_3,
        candidate_digest=arms_xy["simplified"].digests()["workflow_digest"],
        archive_bytes=arch_xy, trust_key=key,
    )
    assert v_xy["holdout_input_limits"] == {x_case.input_digest: 2, y_case.input_digest: 5}
    assert v_xy["max_holdout_queries"] == 5

    # Corrupted historical sealed_holdout record fails closed (never silently skipped!)
    with state.transaction() as db:
        corrupt_doc = {**v_x, "case_input_digests": "corrupted"}
        db.execute("UPDATE optimizations SET document=? WHERE id=?", (json.dumps(corrupt_doc), v_x["id"]))
    r_y2 = make_runner()
    m_y2 = _manifest(arms_xy, r_y2, cases=(y_case,), improvement_objective="simplification",
                     split="sealed_holdout", holdout_epoch="ep-y2", max_holdout_queries=5, sampling={"seed": 33})
    arch_y2 = r_y2.compare(arms_xy, m_y2, key=key)
    with pytest.raises(ValueError, match="Unverifiable historical holdout custody record"):
        rsi_custody.verify_comparison_optimization(
            state, project="demo", target={"kind": "workflow", "id": "review"},
            improvement_objective="simplification", incumbent_digest=inc_3,
            candidate_digest=arms_xy["simplified"].digests()["workflow_digest"],
            archive_bytes=arch_y2, trust_key=key,
        )









