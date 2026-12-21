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


def _passing_evidence() -> dict[str, Any]:
    return {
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


def _sample_admitted_contract() -> dict[str, Any]:
    digest = "a" * 64
    grant = trial_custody.frozen_contract(
        {
            "shot_limit": 4,
            "configurations": {"final_cold": {"role": "final", "tp": 2}},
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
            "configuration_ref": "final_cold",
            "purpose": "milestone",
        },
        run_id="a" * 32,
        round=1,
        ordinal=1,
        configuration_sha256=grant["configurations"]["final_cold"],
    )
    return trial_custody.reserved_contract(grant, intent, comparator="c" * 40)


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
    # Replace short_text with raw request records where every request emits exactly 1 token.
    evidence["buckets"]["short_text"] = {
        "window_seconds": 2.0,
        "peak_hbm_gib": 50.0,
        "total_tokens_per_s": 250.0,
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
    assert short_bucket["metrics"]["tpot_p95_ms"] is None
    assert short_bucket["metrics"]["singleton_output_count"] == 20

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
