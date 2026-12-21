"""Tests for the dedicated inference-optimization-loop preset, serving verifier, and 4-family audit."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from fixtures.git_support import init_git_repo

import ergora.agents.mcp.audit as mcp_audit
import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.mcp.view as mcp_view
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import trial_custody
from ergora.configuration import projects
from ergora.definitions import skills, workflows
from ergora.identity import canonical_sha256
from ergora.interfaces.cli import main as cli_main
from ergora.interfaces.terminal import autopilot_cli
from ergora.review import tiering
from ergora.storage.state import State

REPO_ROOT = Path(__file__).resolve().parents[1]
PRESETS_ROOT = workflows._PRESETS
VERIFIER_PATH = REPO_ROOT / "examples" / "measurement" / "inference_verifier.py"
CONTRACT_PATH = REPO_ROOT / "examples" / "measurement" / "inference_contract.json"


def _load_verifier_module():
    spec = importlib.util.spec_from_file_location("ergora_example_inference_verifier", VERIFIER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_contract() -> dict[str, Any]:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def _sample_admitted_contract(*, ordinal: int = 1, config_name: str = "final_cold", tp: int = 2) -> dict[str, Any]:
    digest = "a" * 64
    grant = trial_custody.frozen_contract(
        {
            "shot_limit": 4,
            "configurations": {config_name: {"role": "final", "tp": tp}},
            "workload_digest": "1" * 64,
            "hardware_class": "2x-h200",
            "scoring_window_digest": "2" * 64,
            "comparison_policy_digest": "3" * 64,
            "metric": "goodput_rps",
            "unit": "req/s",
            "direction": "at_least",
        },
        verifier_sha256=digest,
    )
    intent = trial_custody.validate_measure_request(
        {
            "candidate_commit": "b" * 40,
            "configuration_ref": config_name,
            "purpose": "milestone",
        },
        run_id="a" * 32,
        round=1,
        ordinal=ordinal,
        configuration_sha256=grant["configurations"][config_name],
    )
    return trial_custody.reserved_contract(grant, intent, comparator="c" * 40)


def _passing_evidence(admitted: dict[str, Any] | None = None) -> dict[str, Any]:
    reservation = admitted or _sample_admitted_contract()
    return {
        "op_id": reservation["op_id"],
        "request_sha256": reservation["request_sha256"],
        "package_sha256": reservation["package_sha256"],
        "candidate_commit": reservation["candidate_commit"],
        "comparator_commit": reservation["comparator_commit"],
        "workload_digest": reservation["workload_digest"],
        "comparison_policy_digest": reservation["comparison_policy_digest"],
        "scoring_window_digest": reservation["scoring_window_digest"],
        "measurement_role": "final",
        "reused_screen": False,
        "warm_service_reused": False,
        "fresh_arm_processes": True,
        "cache_and_graph_reset": True,
        "cold_start_separated": True,
        "cold_start_ms": 14200.0,
        "profiler_enabled_in_timed_window": False,
        "paired_blocks": [
            {"block_id": "block-ab-1", "baseline": 8.0, "candidate": 10.2},
            {"block_id": "block-ba-2", "baseline": 8.1, "candidate": 10.4},
        ],
        "buckets": {
            "short_text": {
                "total_requests": 32,
                "completed_requests": 32,
                "failed_or_timed_out": 0,
                "singleton_output_count": 0,
                "tpot_defined_count": 32,
                "goodput_rps": 10.3,
                "ttft_p50_ms": 65.0,
                "ttft_p95_ms": 140.0,
                "ttft_p99_ms": 210.0,
                "tpot_p95_ms": 18.5,
                "itl_p99_ms": 34.0,
                "error_timeout_rate": 0.0,
                "peak_hbm_gib": 54.0,
                "total_tokens_per_s": 620.0,
            },
            "long_prefill_text": {
                "total_requests": 16,
                "completed_requests": 16,
                "failed_or_timed_out": 0,
                "singleton_output_count": 0,
                "tpot_defined_count": 16,
                "goodput_rps": 2.4,
                "ttft_p50_ms": 380.0,
                "ttft_p95_ms": 740.0,
                "ttft_p99_ms": 1080.0,
                "tpot_p95_ms": 24.0,
                "itl_p99_ms": 58.0,
                "error_timeout_rate": 0.0,
                "peak_hbm_gib": 66.5,
                "total_tokens_per_s": 310.0,
            },
        },
        "modality_oracles": {
            "text": {
                "deterministic_parity": False,
                "logit_kl": 0.0025,
                "heldout_score": 0.91,
            },
        },
        "teardown": {
            "owned_service_uid": "svc-run-001",
            "process_group_reaped": True,
            "listener_port_released": True,
            "gpu_contexts_released": True,
            "foreign_process_touched": False,
        },
    }


def test_inference_preset_installs_loads_previews_and_admits_cleanly(tmp_path, capsys):
    home = tmp_path / "fresh-home"
    listed = workflows.presets_by_id()
    assert "inference-optimization-loop" in listed
    meta = listed["inference-optimization-loop"]
    assert meta["runtime"] == "optimization-loop"
    assert meta["root"]["id"] == "ergora-inference-optimization-loop"
    assert meta["revise_from"] == "root/execute"
    assert meta["trial_roles"] == {"writer": "root/execute", "reviewer": "root/review"}
    assert meta["leaf_projections"] == {"root/review": "reviewer_factual_manifest"}

    assert cli_main(["--home", str(home), "workflow", "install-preset", "inference-optimization-loop"]) == 0
    installed = json.loads(capsys.readouterr().out)
    assert installed["runtime"] == "optimization-loop"
    assert installed["root"]["id"] == "ergora-inference-optimization-loop"

    state = State(home)
    root = installed["root"]
    definition = workflows.get(state, root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    grant_path = tmp_path / "preview-grant.json"
    grant_path.write_text(json.dumps(grant), encoding="utf-8")
    assert cli_main([
        "--home", str(home), "workflow", "preview", root["id"], root["version"], "--grant", str(grant_path),
    ]) == 0
    wf_preview = json.loads(capsys.readouterr().out)
    assert wf_preview["root"]["id"] == "ergora-inference-optimization-loop"
    assert {inst["path"] for inst in wf_preview["instances"] if inst["kind"] == "agent"} == {"root/execute", "root/review"}

    manifest = Path(workflows.prepare_manifest(state.root, root["id"], root["version"], grant, tmp_path / "manifest")["path"])
    for lib in (state.root / "agent-definitions", state.root / "workflow-definitions"):
        shutil.rmtree(lib)
    checked = workflows.inspect_manifest(manifest, material=True)
    _, execute, review = checked["composition"]["instances"]
    assert execute["path"] == "root/execute"
    assert execute["ref"]["id"] == "ergora-inference-executor"
    assert review["path"] == "root/review"
    assert review["ref"]["id"] == "ergora-measurement-reviewer"
    assert review["review_requirement"] == "required"
    assert review["permissions"] == {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}

    exec_skills = {r["skill"]["name"] for r in execute["resources"] if r["kind"] == "skill"}
    assert exec_skills == {"ergora-inference-executor", "ergora-workspace-navigation", "ergora-optimization-evidence"}
    assert "ergora-training-flow-map" not in exec_skills

    # On-demand inference reference cards are excluded from inline prompt and available in MCP scope.
    skill_dir = PRESETS_ROOT / "agents" / "ergora-inference-executor" / "skills" / "ergora-inference-executor"
    opt_refs = skills.metadata(skill_dir)["optional_references"]
    assert list(opt_refs) == ["references/prefill-decode.md", "references/serving-quality.md"]
    for rel in opt_refs:
        assert (skill_dir / rel).read_text(encoding="utf-8") not in execute["prompt"]

    run_id = "8" * 32
    prepared = tmp_path / f"{run_id}.input"
    workflows.prepare_input_from_manifest(
        manifest, "root/execute", b'{"goal":"Improve serving goodput at frozen SLO"}', prepared,
        checked["composition"]["grant"]["limits"]["material_bytes"],
        inventory_root=tmp_path, manifest_digest=checked["digest"],
    )
    scope_path = tmp_path / f"{run_id}.scope.json"
    frozen = mcp_scope.freeze(workflows.inspect_input(prepared, material=True), run_id, scope_path, max_response_bytes=9_216)
    view = mcp_view.ResourceView.load(scope_path, frozen["sha256"])
    listed_files, offset = [], 0
    while offset is not None:
        page = view.list(offset=offset)
        listed_files.extend(page["files"])
        offset = page["next_offset"]
    opt_uris = {item["uri"] for item in listed_files if item.get("optional_reference") is True}
    prefix = f"definitions/agent/ergora-inference-executor/{execute['ref']['version']}/skills/ergora-inference-executor/"
    assert opt_uris == {prefix + rel for rel in opt_refs}
    assert mcp_audit.verify_reads(json.loads(scope_path.read_text(encoding="utf-8")), b"")["attachments"] == {}

    # Run start --preview and run admission in a fresh home.
    repo = tmp_path / "serving-repo"
    head = init_git_repo(repo, {"server.py": "def serve():\n    return 'ok'\n"}, message="init")
    run_home = tmp_path / "run-home"
    run_state = State(run_home)
    projects.create(run_state, "serving-demo", repo)
    cfg_path = tmp_path / "run-config.json"
    cfg_path.write_text(
        json.dumps({
            "project": "serving-demo",
            "workflow": "inference-optimization-loop",
            "workspace_dir": str(repo),
            "goal": "Raise goodput at frozen TTFT/TPOT SLO",
        }),
        encoding="utf-8",
    )
    assert cli_main(["--home", str(run_home), "run", "start", str(cfg_path), "--preview"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["workflow"] == "inference-optimization-loop"
    assert not engine.list_runs(run_state)

    admitted = engine.start_run(
        run_state,
        raw_config=json.loads(cfg_path.read_text(encoding="utf-8")),
        options=engine.StartOptions(auto_advance=False),
    )
    assert admitted["workflow"]["id"] == "ergora-inference-optimization-loop"
    assert admitted["initial_context"]["workspace_baseline_head"] == head
    assert {r["path"] for r in admitted["admission"]["routes"]} == {"root/execute", "root/review"}


def test_inference_verifier_accepts_passing_cold_final_and_builds_eligible_receipt():
    verifier = _load_verifier_module()
    contract = _load_contract()
    evidence = _passing_evidence()

    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["verdict"] == "qualified"
    assert verdict["qualified"] is True
    assert verdict["sla_passed"] is True
    assert verdict["quality_passed"] is True
    assert verdict["cleanup_confirmed"] is True
    assert verdict["recovery_required"] is False
    assert verdict["failed_buckets"] == []
    assert verdict["missing_oracles"] == []

    admitted = _sample_admitted_contract()
    receipt = verifier.build_ergora_receipt(admitted, verdict)
    validated = trial_custody.validate_measurement_receipt(receipt)
    bound = {**admitted, "authenticated_receipts": {validated["op_id"]: canonical_sha256(validated)}}
    assert trial_custody.is_promotion_eligible_measurement(validated, admitted_contract=bound) is True


def test_inference_verifier_rejects_faster_aggregate_mean_when_any_sla_bucket_fails():
    verifier = _load_verifier_module()
    contract = _load_contract()
    evidence = _passing_evidence()
    # Huge aggregate goodput boost, but long_prefill_text violates max_ttft_p99_ms (1800ms).
    evidence["paired_blocks"] = [
        {"block_id": "b1", "baseline": 8.0, "candidate": 25.0},
        {"block_id": "b2", "baseline": 8.2, "candidate": 26.0},
    ]
    evidence["buckets"]["long_prefill_text"]["ttft_p99_ms"] = 2400.0

    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["improved"] is True
    assert verdict["sla_passed"] is False
    assert verdict["qualified"] is False
    assert verdict["verdict"] == "rejected"
    assert verdict["failed_buckets"] == ["long_prefill_text"]
    assert any("ttft_p99_ms" in reason for reason in verdict["reasons"])

    admitted = _sample_admitted_contract()
    receipt = verifier.build_ergora_receipt(admitted, verdict)
    validated = trial_custody.validate_measurement_receipt(receipt)
    bound = {**admitted, "authenticated_receipts": {validated["op_id"]: canonical_sha256(validated)}}
    assert validated["quality_passed"] is False
    assert trial_custody.is_promotion_eligible_measurement(validated, admitted_contract=bound) is False


def test_inference_verifier_rejects_zero_goodput_bucket_and_primary():
    verifier = _load_verifier_module()
    contract = _load_contract()
    evidence = _passing_evidence()
    evidence["buckets"]["short_text"]["goodput_rps"] = 0.0
    evidence["paired_blocks"] = [
        {"block_id": "b1", "baseline": 8.0, "candidate": 0.0},
        {"block_id": "b2", "baseline": 8.1, "candidate": 0.0},
    ]

    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["verdict"] == "rejected"
    assert verdict["qualified"] is False
    assert verdict["sla_passed"] is False
    assert "zero_goodput_bucket" in verdict["bucket_results"]["short_text"]["failures"]
    assert "zero_primary_goodput" in verdict["reasons"]

    admitted = _sample_admitted_contract()
    receipt = verifier.build_ergora_receipt(admitted, verdict)
    assert "paired_samples" not in receipt
    validated = trial_custody.validate_measurement_receipt(receipt)
    bound = {**admitted, "authenticated_receipts": {validated["op_id"]: canonical_sha256(validated)}}
    assert trial_custody.is_promotion_eligible_measurement(validated, admitted_contract=bound) is False


@pytest.mark.parametrize("modality,bucket_name,oracle_payload,expect_verdict", [
    ("text", "short_text", None, "inconclusive"),
    ("vlm", "vlm_bucket", None, "inconclusive"),
    ("asr", "asr_bucket", None, "inconclusive"),
    ("diffusion", "diff_bucket", None, "inconclusive"),
    ("vlm", "vlm_bucket", {"grounded_accuracy": 0.55}, "rejected"),
    ("asr", "asr_bucket", {"wer": 0.19}, "rejected"),
    ("diffusion", "diff_bucket", {"matched_seed_samples": 32, "perceptual_drift": 0.12}, "rejected"),
    ("vlm", "vlm_bucket", {"grounded_accuracy": 0.86}, "qualified"),
])
def test_inference_verifier_enforces_modality_oracles(modality, bucket_name, oracle_payload, expect_verdict):
    verifier = _load_verifier_module()
    contract = _load_contract()
    evidence = _passing_evidence()
    if bucket_name not in contract["buckets"]:
        contract["buckets"][bucket_name] = {
            **deepcopy(contract["buckets"]["short_text"]),
            "modality": modality,
        }
        evidence["buckets"][bucket_name] = deepcopy(evidence["buckets"]["short_text"])

    if oracle_payload is None:
        evidence["modality_oracles"].pop(modality, None)
    else:
        evidence["modality_oracles"][modality] = oracle_payload

    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["verdict"] == expect_verdict
    assert verdict["qualified"] is (expect_verdict == "qualified")
    if expect_verdict == "inconclusive":
        assert modality in verdict["missing_oracles"]
        assert verdict["quality_passed"] is False
    elif expect_verdict == "rejected":
        assert modality in verdict["failed_oracles"]
        assert verdict["quality_passed"] is False


def test_inference_verifier_separates_warm_screen_from_cold_final():
    verifier = _load_verifier_module()
    contract = _load_contract()

    screen = _passing_evidence()
    screen["measurement_role"] = "search_only"
    screen["warm_service_reused"] = True
    screen["fresh_arm_processes"] = False
    screen["cache_and_graph_reset"] = False
    screen["cold_start_separated"] = False
    screen["cache_isolated"] = True
    screen["paired_blocks"] = [{"block_id": "screen-1", "baseline": 8.0, "candidate": 9.5}]

    # Valid as a search_only screen, never qualified for cold final!
    screen_verdict = verifier.evaluate_serving_run(contract, screen, requested_role="search_only")
    assert screen_verdict["verdict"] == "screen_passed"
    assert screen_verdict["qualified"] is False

    # Rejected if submitted for cold final.
    final_from_screen = verifier.evaluate_serving_run(contract, screen, requested_role="final")
    assert final_from_screen["verdict"] == "rejected"
    assert final_from_screen["qualified"] is False
    assert "warm_screen_cannot_qualify_final" in final_from_screen["reasons"]

    # Also reject reused_screen=True, missing cold-start separation, or duplicate block IDs.
    reused = _passing_evidence()
    reused["reused_screen"] = True
    assert verifier.evaluate_serving_run(contract, reused, requested_role="final")["verdict"] == "rejected"

    no_cold_sep = _passing_evidence()
    no_cold_sep["cold_start_separated"] = False
    assert verifier.evaluate_serving_run(contract, no_cold_sep, requested_role="final")["verdict"] == "rejected"

    dup_blocks = _passing_evidence()
    dup_blocks["paired_blocks"] = [
        {"block_id": "same-block", "baseline": 8.0, "candidate": 10.0},
        {"block_id": "same-block", "baseline": 8.1, "candidate": 10.1},
    ]
    dup_verdict = verifier.evaluate_serving_run(contract, dup_blocks, requested_role="final")
    assert dup_verdict["verdict"] == "rejected"
    assert any("duplicate_block_id" in r for r in dup_verdict["reasons"])


@pytest.mark.parametrize("teardown_mutation,expected_reason", [
    (None, "missing_teardown_evidence"),
    ({"gpu_contexts_released": False}, "gpu_contexts_not_released"),
    ({"listener_port_released": False}, "listener_port_not_released"),
    ({"process_group_reaped": False}, "process_group_not_reaped"),
    ({"foreign_process_touched": True}, "foreign_process_touched_or_unknown"),
])
def test_inference_verifier_requires_owned_gpu_port_and_process_cleanup(teardown_mutation, expected_reason):
    verifier = _load_verifier_module()
    contract = _load_contract()
    evidence = _passing_evidence()
    if teardown_mutation is None:
        evidence.pop("teardown", None)
    else:
        evidence["teardown"].update(teardown_mutation)

    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["verdict"] == "recovery_required"
    assert verdict["recovery_required"] is True
    assert verdict["cleanup_confirmed"] is False
    assert verdict["qualified"] is False
    assert expected_reason in verdict["reasons"]


def test_inference_verifier_handles_singleton_output_tpot_and_exact_median_ci():
    verifier = _load_verifier_module()
    assert verifier.compute_tpot_ms(100.0, 100.0, 1) is None
    assert verifier.compute_tpot_ms(100.0, 100.0, 0) is None
    assert verifier.compute_tpot_ms(100.0, 160.0, 4) == pytest.approx(20.0)

    contract = _load_contract()
    evidence = _passing_evidence()
    # Replace short_text with raw request records where 20 requests each emit 1 token in 0.08s
    # (authoritative total_tokens_per_s == 20 / 0.08 == 250.0, no fake summary override!).
    evidence["buckets"]["short_text"] = {
        "window_seconds": 0.08,
        "peak_hbm_gib": 50.0,
        "requests": [
            {"submit_ms": 0.0, "first_token_ms": 50.0 + i, "last_token_ms": 50.0 + i, "output_tokens": 1, "status": "ok"}
            for i in range(20)
        ],
    }
    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["verdict"] == "qualified"
    short_bucket = verdict["bucket_results"]["short_text"]
    assert short_bucket["passed"] is True
    assert short_bucket["tpot_status"] == "undefined_singleton_outputs"
    assert short_bucket["itl_status"] == "undefined_singleton_outputs"
    assert short_bucket["metrics"]["tpot_p95_ms"] is None
    assert short_bucket["metrics"]["itl_p99_ms"] is None
    assert short_bucket["metrics"]["singleton_output_count"] == 20
    assert short_bucket["metrics"]["total_tokens_per_s"] == pytest.approx(250.0)

    # Exact paired order-statistic CI: None for N < 6, valid 96.875% CI at N = 6.
    assert verifier.exact_paired_median_ci([[10.0, 12.0]] * 5) is None
    ci = verifier.exact_paired_median_ci([
        [10.0, 11.0], [10.0, 12.0], [10.0, 12.5], [10.0, 13.0], [10.0, 13.5], [10.0, 14.0],
    ])
    assert ci is not None
    assert ci["n_pairs"] == 6
    assert ci["order_index"] == 1
    assert ci["ci_low"] == pytest.approx(1.1)
    assert ci["ci_high"] == pytest.approx(1.4)
    assert ci["coverage"] == pytest.approx(1.0 - 2.0 / 64.0)
    assert ci["report_only"] is True


def test_inference_verifier_cli_entrypoint(tmp_path):
    good_file = tmp_path / "good.json"
    good_file.write_text(json.dumps(_passing_evidence()), encoding="utf-8")
    ok = subprocess.run(
        [sys.executable, str(VERIFIER_PATH), "--contract", str(CONTRACT_PATH), "--evidence", str(good_file)],
        capture_output=True, text=True, check=False,
    )
    assert ok.returncode == 0, ok.stderr
    assert json.loads(ok.stdout)["verdict"] == "qualified"

    bad = _passing_evidence()
    bad["buckets"]["short_text"]["ttft_p99_ms"] = 9999.0
    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps(bad), encoding="utf-8")
    fail = subprocess.run(
        [sys.executable, str(VERIFIER_PATH), "--contract", str(CONTRACT_PATH), "--evidence", str(bad_file)],
        capture_output=True, text=True, check=False,
    )
    assert fail.returncode == 1
    assert json.loads(fail.stdout)["verdict"] == "rejected"


def test_mode_a_blind_review_presets_stay_pristine_and_four_family_contracts_hold():
    forbidden_in_blind = ("adjacent context", "prior art", "sibling failure", "telemetry")
    blind_review_workflows = (
        "ergora-orthogonal-review",
        "ergora-orthogonal-review-compact",
        "ergora-orthogonal-review-triaged",
    )
    for wf_id in blind_review_workflows:
        text = (PRESETS_ROOT / "workflows" / wf_id / "instructions.md").read_text(encoding="utf-8").lower()
        for banned in forbidden_in_blind:
            assert banned not in text, (wf_id, banned)

    blind_review_agents = (
        "ergora-architecture-reviewer",
        "ergora-code-quality-reviewer",
        "ergora-correctness-quality-reviewer",
        "ergora-test-quality-reviewer",
        "ergora-structure-quality-reviewer",
        "ergora-correctness-test-reviewer",
        "ergora-review-triage-reviewer",
        "ergora-dev-reviewer",
        "ergora-measurement-reviewer",
    )
    for agent_id in blind_review_agents:
        text = (PRESETS_ROOT / "agents" / agent_id / "instructions.md").read_text(encoding="utf-8").lower()
        for banned in forbidden_in_blind:
            assert banned not in text, (agent_id, banned)

    # Advisory / exploratory / executor roles carry concise adjacent-context guidance.
    for agent_id in (
        "ergora-design-critic-composition",
        "ergora-design-critic-reliability",
        "ergora-optimization-executor",
        "ergora-inference-executor",
    ):
        text = (PRESETS_ROOT / "agents" / agent_id / "instructions.md").read_text(encoding="utf-8").lower()
        assert "adjacent context" in text, agent_id

    # Training, troubleshooting, and development 4-family upgrades are present.
    training_skill = (
        PRESETS_ROOT / "agents" / "ergora-optimization-executor" / "skills" / "ergora-optimization-executor" / "SKILL.md"
    ).read_text(encoding="utf-8").lower()
    assert "search_only" in training_skill and "canary" in training_skill and "pareto" in training_skill

    diag_skill = (PRESETS_ROOT / "skills" / "ergora-root-cause-diagnosis" / "SKILL.md").read_text(encoding="utf-8").lower()
    assert "competing explanation" in diag_skill and "falsifying probe" in diag_skill and "contrary evidence" in diag_skill

    dev_skill = (
        PRESETS_ROOT / "agents" / "ergora-dev-implementer" / "skills" / "ergora-dev-implementer" / "SKILL.md"
    ).read_text(encoding="utf-8").lower()
    assert "target base" in dev_skill and "landing summary" in dev_skill

    # Review CLI formatting surfaces active_paths, carried_paths, and invalidation reason from tiering.
    carried_diag = tiering.diagnostic(
        "review_targeted_axes_carried",
        "Carried approvals for root/architecture",
        "test-only delta",
        "--re-review-mode full|targeted",
        active_paths=["root/test-quality"],
        carried_paths=["root/architecture"],
    )
    rendered = "\n".join(autopilot_cli.format_admission_lines({"diagnostics": [carried_diag]}))
    assert "active=root/test-quality" in rendered
    assert "carried=root/architecture" in rendered
    assert "reason=test-only delta" in rendered

    # P2-5: dev-loop instructions limit atomic commit requirement to repairs, leaving HEAD unchanged for diagnosis/no-change.
    dev_loop_inst = (PRESETS_ROOT / "workflows" / "ergora-dev-loop" / "instructions.md").read_text(encoding="utf-8").lower()
    assert "for repairs or code changes" in dev_loop_inst
    assert "leave `head` unchanged for diagnosis-only or no-change outcomes" in dev_loop_inst


def test_p1_1_raw_requests_are_authoritative_and_conflicting_summaries_are_rejected():
    verifier = _load_verifier_module()
    contract = _load_contract()

    # Exact review counterexample: 32 timeouts in a 2s window plus a forged goodput_rps=10.3 summary.
    evidence = _passing_evidence()
    evidence["buckets"]["short_text"].update({
        "window_seconds": 2.0,
        "requests": [{"status": "timeout", "timed_out": True} for _ in range(32)],
    })
    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["verdict"] == "rejected"
    assert verdict["qualified"] is False
    assert verdict["sla_passed"] is False
    short = verdict["bucket_results"]["short_text"]
    assert short["metrics"]["goodput_rps"] == 0.0
    assert "zero_goodput_bucket" in short["failures"]
    assert "conflicting_summary:goodput_rps" in short["failures"]

    # Forged total_tokens_per_s=250.0 over 20 singleton requests in 2.0s (actual 10.0 tok/s) is also rejected.
    ev2 = _passing_evidence()
    ev2["buckets"]["short_text"] = {
        "window_seconds": 2.0,
        "peak_hbm_gib": 50.0,
        "total_tokens_per_s": 250.0,
        "requests": [
            {"submit_ms": 0.0, "first_token_ms": 50.0, "last_token_ms": 50.0, "output_tokens": 1, "status": "ok"}
            for _ in range(20)
        ],
    }
    verdict2 = verifier.evaluate_serving_run(contract, ev2, requested_role="final")
    assert verdict2["verdict"] == "rejected"
    assert verdict2["bucket_results"]["short_text"]["metrics"]["total_tokens_per_s"] == pytest.approx(10.0)
    assert "conflicting_summary:total_tokens_per_s" in verdict2["bucket_results"]["short_text"]["failures"]


def test_p1_2_incomplete_itl_and_unreconciled_aggregate_singletons_are_rejected():
    verifier = _load_verifier_module()
    contract = _load_contract()

    # Raw mode: 32 multi-token completions with ITL recorded for only one.
    requests = [
        {
            "submit_ms": 0.0,
            "first_token_ms": 50.0,
            "last_token_ms": 200.0,
            "output_tokens": 16,
            "status": "ok",
            **({"itl_ms": [10.0] * 15} if idx == 0 else {}),
        }
        for idx in range(32)
    ]
    evidence = _passing_evidence()
    evidence["buckets"]["short_text"] = {"window_seconds": 1.0, "peak_hbm_gib": 50.0, "requests": requests}
    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["verdict"] == "rejected"
    assert "incomplete_itl_evidence:31" in verdict["bucket_results"]["short_text"]["failures"]
    assert verdict["bucket_results"]["short_text"]["metrics"]["good_requests"] == 1

    # Raw mode: truncated itl_ms list (len != output_tokens - 1) is rejected.
    bad_len_reqs = [
        {"submit_ms": 0.0, "first_token_ms": 50.0, "last_token_ms": 200.0, "output_tokens": 16, "status": "ok", "itl_ms": [10.0] * 5}
        for _ in range(32)
    ]
    ev_len = _passing_evidence()
    ev_len["buckets"]["short_text"] = {"window_seconds": 1.0, "peak_hbm_gib": 50.0, "requests": bad_len_reqs}
    verdict_len = verifier.evaluate_serving_run(contract, ev_len, requested_role="final")
    assert verdict_len["verdict"] == "rejected"
    assert "incomplete_itl_evidence:32" in verdict_len["bucket_results"]["short_text"]["failures"]

    # Aggregate mode: 1 singleton among 32 completions with omitted tpot_defined_count must NOT exempt TPOT/ITL.
    ev_agg = _passing_evidence()
    ev_agg["buckets"]["short_text"].pop("tpot_defined_count")
    ev_agg["buckets"]["short_text"]["singleton_output_count"] = 1
    ev_agg["buckets"]["short_text"]["tpot_p95_ms"] = None
    ev_agg["buckets"]["short_text"]["itl_p99_ms"] = None
    verdict_agg = verifier.evaluate_serving_run(contract, ev_agg, requested_role="final")
    assert verdict_agg["verdict"] == "rejected"
    assert "missing_tpot_p95_ms" in verdict_agg["bucket_results"]["short_text"]["failures"]
    assert "missing_itl_p99_ms" in verdict_agg["bucket_results"]["short_text"]["failures"]

    # Aggregate mode: unreconciled counts (singleton + defined != completed) are rejected.
    ev_bad_counts = _passing_evidence()
    ev_bad_counts["buckets"]["short_text"]["singleton_output_count"] = 10
    ev_bad_counts["buckets"]["short_text"]["tpot_defined_count"] = 10
    verdict_bad_counts = verifier.evaluate_serving_run(contract, ev_bad_counts, requested_role="final")
    assert verdict_bad_counts["verdict"] == "rejected"
    assert "inconsistent_output_token_counts" in verdict_bad_counts["bucket_results"]["short_text"]["failures"]


def test_p1_3_frozen_request_timeout_deadline_counts_late_responses_as_timeouts():
    verifier = _load_verifier_module()
    contract = _load_contract()

    # Exact review counterexample: 160 responses taking 31.05s each (> 30s frozen request_timeout_s).
    late_requests = [
        {
            "submit_ms": 0.0,
            "first_token_ms": 50.0,
            "last_token_ms": 31050.0,
            "output_tokens": 1001,
            "itl_ms": [31.0] * 1000,
            "status": "ok",
        }
        for _ in range(160)
    ]
    evidence = _passing_evidence()
    evidence["buckets"]["short_text"] = {"window_seconds": 32.0, "peak_hbm_gib": 50.0, "requests": late_requests}
    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["verdict"] == "rejected"
    short = verdict["bucket_results"]["short_text"]
    assert short["metrics"]["deadline_exceeded_count"] == 160
    assert short["metrics"]["completed_requests"] == 0
    assert short["metrics"]["goodput_rps"] == 0.0
    assert short["metrics"]["error_timeout_rate"] == pytest.approx(1.0)


def test_p1_4_build_ergora_receipt_rejects_mismatched_metric_or_operation_binding():
    verifier = _load_verifier_module()
    admitted = _sample_admitted_contract()

    # Qualified tokens/s verdict submitted against goodput_rps req/s reservation MUST fail!
    tok_contract = _load_contract()
    tok_contract["primary_metric"] = {"name": "tokens_per_s", "unit": "tok/s", "direction": "at_least"}
    tok_verdict = verifier.evaluate_serving_run(tok_contract, _passing_evidence(), requested_role="final")
    assert tok_verdict["verdict"] == "qualified"
    with pytest.raises(ValueError, match="does not match reserved metric"):
        verifier.build_ergora_receipt(admitted, tok_verdict)

    # Mismatched unit, direction, commit, workload, policy, or window binding MUST fail!
    good_verdict = verifier.evaluate_serving_run(_load_contract(), _passing_evidence(), requested_role="final")
    for mutation in (
        lambda v: v["primary_metric"].update(unit="tok/s"),
        lambda v: v["primary_metric"].update(direction="at_most"),
        lambda v: v["binding"].update(candidate_commit="d" * 40),
        lambda v: v["binding"].update(comparator_commit="e" * 40),
        lambda v: v["binding"].update(workload_digest="9" * 64),
        lambda v: v["binding"].update(comparison_policy_digest="8" * 64),
        lambda v: v["binding"].update(scoring_window_digest="7" * 64),
        lambda v: v["binding"].pop("candidate_commit"),
    ):
        mutated = deepcopy(good_verdict)
        mutation(mutated)
        with pytest.raises(ValueError):
            verifier.build_ergora_receipt(admitted, mutated)


def test_p1_5_cold_final_requires_complete_policy_and_strict_bool_false_reuse_flags():
    verifier = _load_verifier_module()
    contract = _load_contract()

    # Numeric 1, numeric 0, or None for reuse flags must be rejected (strict bool False only).
    for field in ("reused_screen", "warm_service_reused"):
        for bad_val in (1, 0, None, "false"):
            ev = _passing_evidence()
            ev[field] = bad_val
            verdict = verifier.evaluate_serving_run(contract, ev, requested_role="final")
            assert verdict["verdict"] == "rejected", (field, bad_val)
            assert verdict["qualified"] is False

    # Missing or weakened execution_policy.final fails closed!
    no_policy = _load_contract()
    no_policy.pop("execution_policy")
    verdict_no_pol = verifier.evaluate_serving_run(no_policy, _passing_evidence(), requested_role="final")
    assert verdict_no_pol["verdict"] == "rejected"
    assert "incomplete_cold_execution_policy" in verdict_no_pol["reasons"]

    weak_policy = _load_contract()
    weak_policy["execution_policy"]["final"]["allow_warm_service"] = True
    verdict_weak = verifier.evaluate_serving_run(weak_policy, _passing_evidence(), requested_role="final")
    assert verdict_weak["verdict"] == "rejected"
    assert "incomplete_cold_execution_policy" in verdict_weak["reasons"]


def test_p1_6_recovery_required_is_preserved_even_when_bucket_evidence_is_malformed():
    verifier = _load_verifier_module()
    contract = _load_contract()
    evidence = _passing_evidence()
    evidence.pop("teardown")
    evidence["buckets"]["short_text"] = {"window_seconds": 2.0, "peak_hbm_gib": 50.0, "requests": []}

    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["verdict"] == "recovery_required"
    assert verdict["recovery_required"] is True
    assert verdict["cleanup_confirmed"] is False
    assert verdict["qualified"] is False
    assert "missing_teardown_evidence" in verdict["reasons"]
    assert any("malformed_bucket_evidence" in r for r in verdict["reasons"])


def test_p2_1_paired_sample_bounds_enforced_without_truncation():
    verifier = _load_verifier_module()
    contract = _load_contract()
    admitted = _sample_admitted_contract()

    # 129 pairs rejected without truncating!
    ev_129 = _passing_evidence()
    ev_129["paired_blocks"] = [{"block_id": f"b-{i}", "baseline": 8.0, "candidate": 10.0} for i in range(129)]
    v_129 = verifier.evaluate_serving_run(contract, ev_129, requested_role="final")
    assert v_129["verdict"] == "rejected"
    assert v_129["qualified"] is False
    assert any("too_many_independent_blocks" in r for r in v_129["reasons"])
    receipt_129 = verifier.build_ergora_receipt(admitted, v_129)
    assert "paired_samples" not in receipt_129
    assert trial_custody.validate_measurement_receipt(receipt_129)["quality_passed"] is False

    # Sample value == 2**53 rejected!
    ev_big = _passing_evidence()
    ev_big["paired_blocks"][0]["candidate"] = 2**53
    v_big = verifier.evaluate_serving_run(contract, ev_big, requested_role="final")
    assert v_big["verdict"] == "rejected"
    assert v_big["qualified"] is False
    assert any("sample_exceeds_safe_bound" in r for r in v_big["reasons"])
    receipt_big = verifier.build_ergora_receipt(admitted, v_big)
    assert trial_custody.validate_measurement_receipt(receipt_big)["quality_passed"] is False


def test_p2_2_numeric_overflow_extreme_ratios_and_large_n_remain_json_safe():
    verifier = _load_verifier_module()
    contract = _load_contract()

    # Extreme ratios producing inf (10 / 1e-310) -> exact_paired_median_ci returns None, JSON stays strict-valid.
    assert verifier.exact_paired_median_ci([[1e-310, 10.0]] * 6) is None

    # 1,024 pairs -> exact integer binomial tails avoid float(1 << 1024) OverflowError!
    ci_large = verifier.exact_paired_median_ci([[10.0, 12.0 + (i % 5) * 0.1] for i in range(1024)])
    assert ci_large is not None
    assert ci_large["n_pairs"] == 1024
    assert 0.95 <= ci_large["coverage"] < 1.0
    json.dumps(ci_large, allow_nan=False)

    # 401-digit integer in evidence never raises OverflowError and produces strict valid JSON.
    huge_int = 10**400
    ev_huge = _passing_evidence()
    ev_huge["cold_start_ms"] = huge_int
    ev_huge["paired_blocks"][0]["candidate"] = huge_int
    verdict = verifier.evaluate_serving_run(contract, ev_huge, requested_role="final")
    assert verdict["verdict"] == "rejected"
    assert verdict["qualified"] is False
    encoded = json.dumps(verdict, allow_nan=False)
    assert json.loads(encoded)["verdict"] == "rejected"


def test_p2_3_clean_non_improving_cold_run_remains_comparable_for_stagnation_tracking():
    verifier = _load_verifier_module()
    contract = _load_contract()
    admitted = _sample_admitted_contract()

    # Clean 7.0 req/s candidate vs [8.0, 8.1] baseline: passes SLA, oracles, cold-final, and cleanup.
    ev_loss = _passing_evidence()
    ev_loss["paired_blocks"] = [
        {"block_id": "block-ab-1", "baseline": 8.0, "candidate": 7.0},
        {"block_id": "block-ba-2", "baseline": 8.1, "candidate": 7.0},
    ]
    ev_loss["buckets"]["short_text"]["goodput_rps"] = 7.0
    verdict = verifier.evaluate_serving_run(contract, ev_loss, requested_role="final")
    assert verdict["verdict"] == "rejected"
    assert verdict["qualified"] is False
    assert verdict["improved"] is False
    assert verdict["comparable_valid"] is True

    receipt = verifier.build_ergora_receipt(admitted, verdict)
    validated = trial_custody.validate_measurement_receipt(receipt)
    bound = {**admitted, "authenticated_receipts": {validated["op_id"]: canonical_sha256(validated)}}
    assert validated["status"] == "measured"
    assert validated["quality_passed"] is True
    assert validated["cleanup_confirmed"] is True
    assert trial_custody.is_promotion_eligible_measurement(validated, admitted_contract=bound) is False
    assert trial_custody.measurement_exclusions(validated, admitted_contract=bound) == {}


def test_p2_4_cli_separates_serving_policy_contract_from_ergora_reservation(tmp_path):
    admitted = _sample_admitted_contract()
    ev_file = tmp_path / "evidence.json"
    ev_file.write_text(json.dumps(_passing_evidence()), encoding="utf-8")
    res_file = tmp_path / "reservation.json"
    res_file.write_text(json.dumps(admitted), encoding="utf-8")

    # Passing reservation via ERGORA_MEASUREMENT_CONTRACT alongside --contract emits a valid Ergora receipt!
    import os

    env = {**os.environ, "ERGORA_MEASUREMENT_CONTRACT": str(res_file)}
    res = subprocess.run(
        [sys.executable, str(VERIFIER_PATH), "--contract", str(CONTRACT_PATH), "--evidence", str(ev_file)],
        capture_output=True, text=True, check=False, env=env,
    )
    assert res.returncode == 0, res.stderr
    receipt = json.loads(res.stdout)
    validated = trial_custody.validate_measurement_receipt(receipt)
    bound = {**admitted, "authenticated_receipts": {validated["op_id"]: canonical_sha256(validated)}}
    assert trial_custody.is_promotion_eligible_measurement(validated, admitted_contract=bound) is True

    # Mismatched reservation metric fails closed with exit code 2!
    bad_res = {**admitted, "metric": "tokens_per_s", "unit": "tok/s"}
    bad_res_file = tmp_path / "bad_reservation.json"
    bad_res_file.write_text(json.dumps(bad_res), encoding="utf-8")
    fail = subprocess.run(
        [
            sys.executable, str(VERIFIER_PATH),
            "--contract", str(CONTRACT_PATH),
            "--evidence", str(ev_file),
            "--reservation", str(bad_res_file),
        ],
        capture_output=True, text=True, check=False,
    )
    assert fail.returncode == 2
    assert "does not match reserved metric" in fail.stderr


def test_r2_p1_1_receipt_rejects_cross_shot_relabeling_and_missing_scoring_window(tmp_path):
    verifier = _load_verifier_module()
    contract = _load_contract()
    shot1 = _sample_admitted_contract(ordinal=1, config_name="tp2_cold", tp=2)
    shot2 = _sample_admitted_contract(ordinal=2, config_name="tp4_cold", tp=4)

    # Evidence explicitly bound to shot 1 (TP=2) MUST NOT be accepted under shot 2 (TP=4).
    ev_shot1 = _passing_evidence(shot1)
    verdict = verifier.evaluate_serving_run(contract, ev_shot1, requested_role="final")
    assert verdict["verdict"] == "qualified"
    with pytest.raises(ValueError, match="op_id"):
        verifier.build_ergora_receipt(shot2, verdict)

    # CLI must also refuse cross-shot relabeling with exit code 2.
    ev_file = tmp_path / "shot1_evidence.json"
    ev_file.write_text(json.dumps(ev_shot1), encoding="utf-8")
    res_file = tmp_path / "shot2_reservation.json"
    res_file.write_text(json.dumps(shot2), encoding="utf-8")
    cli_fail = subprocess.run(
        [
            sys.executable, str(VERIFIER_PATH),
            "--contract", str(CONTRACT_PATH),
            "--evidence", str(ev_file),
            "--reservation", str(res_file),
        ],
        capture_output=True, text=True, check=False,
    )
    assert cli_fail.returncode == 2
    assert "does not match reserved operation" in cli_fail.stderr

    # Missing scoring_window_digest, op_id, request_sha256, or package_sha256 MUST also fail.
    for required_key in ("op_id", "request_sha256", "package_sha256", "scoring_window_digest"):
        incomplete = deepcopy(ev_shot1)
        incomplete.pop(required_key)
        v_missing = verifier.evaluate_serving_run(contract, incomplete, requested_role="final")
        with pytest.raises(ValueError, match=required_key):
            verifier.build_ergora_receipt(shot1, v_missing)


def test_r2_p1_2_contradictory_itl_sum_vs_token_timestamps_is_rejected():
    from ergora.autopilot.workspace.receipts import acceptance

    verifier = _load_verifier_module()
    contract = _load_contract()
    admitted = _sample_admitted_contract()

    # Exact R2 repro: 32 two-token requests where one has a 90ms first-to-last gap (> 80ms p99 limit)
    # but reports itl_ms=[10.0] instead of [90.0].
    reqs = [
        {"submit_ms": 0.0, "first_token_ms": 50.0, "last_token_ms": 60.0, "output_tokens": 2, "itl_ms": [10.0], "status": "ok"}
        for _ in range(31)
    ]
    reqs.append(
        {"submit_ms": 0.0, "first_token_ms": 50.0, "last_token_ms": 140.0, "output_tokens": 2, "itl_ms": [10.0], "status": "ok"},
    )
    evidence = _passing_evidence(admitted)
    evidence["buckets"]["short_text"] = {"window_seconds": 0.2, "peak_hbm_gib": 50.0, "requests": reqs}

    verdict = verifier.evaluate_serving_run(contract, evidence, requested_role="final")
    assert verdict["verdict"] == "rejected"
    assert verdict["qualified"] is False
    assert verdict["comparable_valid"] is False
    short = verdict["bucket_results"]["short_text"]
    assert short["passed"] is False
    assert short["itl_status"] == "inconsistent"
    assert "inconsistent_itl_span:1" in short["failures"]

    receipt = verifier.build_ergora_receipt(admitted, verdict)
    observed = acceptance.verifier_observations(
        json.dumps(receipt).encode("utf-8"),
        admitted["candidate_commit"],
        admitted["comparator_commit"],
        admitted_contract=admitted,
        verifier_sha256=admitted["verifier_sha256"],
    )
    assert observed["is_promotion_eligible_measurement"] is False


def test_r2_p1_3_aggregate_singleton_counts_cannot_hide_failures_or_forged_error_rate():
    from ergora.autopilot.workspace.receipts import acceptance

    verifier = _load_verifier_module()
    contract = _load_contract()
    admitted = _sample_admitted_contract()

    # Exact R2 repro 1: 32 requests, 1 singleton completion, 31 failures, forged error_timeout_rate=0.0.
    ev_forged = _passing_evidence(admitted)
    ev_forged["buckets"]["short_text"].update({
        "total_requests": 32,
        "completed_requests": 1,
        "failed_or_timed_out": 31,
        "singleton_output_count": 1,
        "tpot_defined_count": 0,
        "error_timeout_rate": 0.0,
        "tpot_p95_ms": None,
        "itl_p99_ms": None,
    })
    v_forged = verifier.evaluate_serving_run(contract, ev_forged, requested_role="final")
    assert v_forged["verdict"] == "rejected"
    assert v_forged["qualified"] is False
    short_forged = v_forged["bucket_results"]["short_text"]
    assert short_forged["tpot_status"] == "evaluated"
    assert short_forged["itl_status"] == "evaluated"
    assert "conflicting_error_timeout_rate" in short_forged["failures"]
    assert any(f.startswith("error_timeout_rate:") for f in short_forged["failures"])
    assert "missing_tpot_p95_ms" in short_forged["failures"]
    assert "missing_itl_p99_ms" in short_forged["failures"]

    receipt = verifier.build_ergora_receipt(admitted, v_forged)
    observed = acceptance.verifier_observations(
        json.dumps(receipt).encode("utf-8"),
        admitted["candidate_commit"],
        admitted["comparator_commit"],
        admitted_contract=admitted,
        verifier_sha256=admitted["verifier_sha256"],
    )
    assert observed["is_promotion_eligible_measurement"] is False

    # Exact R2 repro 2: omitting failed_or_timed_out also fails closed and grants no singleton exemption.
    ev_omitted = deepcopy(ev_forged)
    ev_omitted["buckets"]["short_text"].pop("failed_or_timed_out")
    v_omitted = verifier.evaluate_serving_run(contract, ev_omitted, requested_role="final")
    assert v_omitted["verdict"] == "rejected"
    short_omitted = v_omitted["bucket_results"]["short_text"]
    assert "missing_or_invalid_request_counts" in short_omitted["failures"]
    assert "missing_tpot_p95_ms" in short_omitted["failures"]
    assert "missing_itl_p99_ms" in short_omitted["failures"]


def test_r2_p1_4_unhashable_measurement_role_without_teardown_preserves_recovery_required(tmp_path):
    from ergora.autopilot.workspace.receipts import acceptance

    verifier = _load_verifier_module()
    contract = _load_contract()
    admitted = _sample_admitted_contract()

    # Exact R2 repro: teardown absent + measurement_role=[] must NOT raise TypeError;
    # recovery_required and cleanup_confirmed=False must reach the host via CLI receipt!
    ev_bad = _passing_evidence(admitted)
    ev_bad.pop("teardown")
    ev_bad["measurement_role"] = []

    verdict = verifier.evaluate_serving_run(contract, ev_bad, requested_role="final")
    assert verdict["verdict"] == "recovery_required"
    assert verdict["recovery_required"] is True
    assert verdict["cleanup_confirmed"] is False
    assert "missing_teardown_evidence" in verdict["reasons"]
    assert "invalid_measurement_role:list" in verdict["reasons"]

    ev_file = tmp_path / "bad_role_no_teardown.json"
    ev_file.write_text(json.dumps(ev_bad), encoding="utf-8")
    res_file = tmp_path / "reservation.json"
    res_file.write_text(json.dumps(admitted), encoding="utf-8")

    cli_res = subprocess.run(
        [
            sys.executable, str(VERIFIER_PATH),
            "--contract", str(CONTRACT_PATH),
            "--evidence", str(ev_file),
            "--reservation", str(res_file),
        ],
        capture_output=True, text=True, check=False,
    )
    assert cli_res.returncode == 0, cli_res.stderr
    receipt = json.loads(cli_res.stdout)
    validated = trial_custody.validate_measurement_receipt(receipt)
    assert validated["status"] == "incomplete"
    assert validated["cleanup_confirmed"] is False
    assert validated["quality_passed"] is False
    observed = acceptance.verifier_observations(
        cli_res.stdout.encode("utf-8"),
        admitted["candidate_commit"],
        admitted["comparator_commit"],
        admitted_contract=admitted,
        verifier_sha256=admitted["verifier_sha256"],
    )
    assert observed["is_promotion_eligible_measurement"] is False
    assert observed["measurement_status"] == "incomplete"


def test_r3_p1_1_evidence_binding_digests_do_not_fallback_to_serving_policy():
    verifier = _load_verifier_module()
    admitted = _sample_admitted_contract()
    contract = {
        **_load_contract(),
        "workload_digest": admitted["workload_digest"],
        "comparison_policy_digest": admitted["comparison_policy_digest"],
        "scoring_window_digest": admitted["scoring_window_digest"],
    }

    for digest_key in ("workload_digest", "comparison_policy_digest", "scoring_window_digest"):
        for bad_value in ("__MISSING__", [], ""):
            ev = _passing_evidence(admitted)
            if bad_value == "__MISSING__":
                ev.pop(digest_key)
            else:
                ev[digest_key] = bad_value
            verdict = verifier.evaluate_serving_run(contract, ev, requested_role="final")
            assert verdict["binding"][digest_key] is None
            with pytest.raises(ValueError, match=digest_key):
                verifier.build_ergora_receipt(admitted, verdict)


def test_r3_p1_2_two_token_itl_tolerance_cannot_cross_slo_ceiling():
    verifier = _load_verifier_module()
    contract = _load_contract()
    admitted = _sample_admitted_contract()

    # Exact R3 repro: 31 two-token requests at 10ms + 1 spanning 80.0625ms reporting [80.0] vs 80.0ms ceiling.
    reqs = [
        {"submit_ms": 0.0, "first_token_ms": 50.0, "last_token_ms": 60.0, "output_tokens": 2, "itl_ms": [10.0], "status": "ok"}
        for _ in range(31)
    ]
    reqs.append(
        {"submit_ms": 0.0, "first_token_ms": 50.0, "last_token_ms": 130.0625, "output_tokens": 2, "itl_ms": [80.0], "status": "ok"},
    )
    ev = _passing_evidence(admitted)
    ev["buckets"]["short_text"] = {"window_seconds": 0.2, "peak_hbm_gib": 50.0, "requests": reqs}
    verdict = verifier.evaluate_serving_run(contract, ev, requested_role="final")
    assert verdict["verdict"] == "rejected"
    assert verdict["qualified"] is False
    short = verdict["bucket_results"]["short_text"]
    assert "inconsistent_itl_span:1" in short["failures"]

    # Reporting exact [80.0625] ALSO fails the 80.0ms ITL p99 ceiling.
    reqs[-1]["itl_ms"] = [80.0625]
    verdict_exact = verifier.evaluate_serving_run(contract, ev, requested_role="final")
    assert verdict_exact["verdict"] == "rejected"
    assert verdict_exact["qualified"] is False
    assert any("itl_p99_ms:80.0625>80.0" in f for f in verdict_exact["bucket_results"]["short_text"]["failures"])

