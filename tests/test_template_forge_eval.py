"""A local trusted grader exercises the same host and offline paths as a live workload."""

import hmac
import json
import secrets
import shutil
import sys
from dataclasses import replace

import pytest
from fixtures import workflow_support as wf

from ergora._paths import IMPORT_ROOT
from ergora.autopilot.state import _projections
from ergora.definitions import workflows
from ergora.identity import canonical_json_bytes, sha256_bytes
from ergora.improvement import rsi_artifacts
from ergora.improvement.rsi_custody import CandidateReplay
from ergora.improvement.template_forge_eval import (
    Binding,
    HostRunner,
    StagedWorkflow,
    host_check_receipt,
    verify_counterfactual_archive,
)
from ergora.runtime import landlock
from ergora.storage import assets

_GRADER = """
import json, pathlib, sys
assert pathlib.Path.cwd().name == "work"
request = json.load(sys.stdin)
workflow = pathlib.Path(request["candidate"])
assert (workflow / "workflow.json").is_file()
assert (pathlib.Path(request["deps"]) / "agent").is_dir()
catch = (workflow / "instructions.md").is_file() and request["case"] == "fault"
print(json.dumps({"decision": "request-changes" if catch else "approve",
                  "defects": ["missing-peer"] if catch else [], "violations": [], "cost_micros": 42}))
"""


@pytest.fixture
def paired(base):
    _, reviewer, folder = base
    deps = folder / "deps"
    shutil.copytree(wf.EXAMPLES / "agents/architecture-reviewer", deps / "agent" / reviewer["digest"])
    doc = wf.definition("review", [wf.leaf("audit", reviewer)])
    before = StagedWorkflow(wf.write_bundle(folder / "old", doc), deps)
    after = StagedWorkflow(wf.write_bundle(folder / "new", doc, "Check all peers."), deps)
    inventory = {"workflow/review/1.0.0": workflows.inspect_bundle(after.candidate)["digest"],
                 f"agent/{reviewer['id']}/{reviewer['version']}": reviewer["digest"]}
    binding = Binding("run", "root/author-and-pack", "attempt", 2, "a" * 40, inventory,
                      "peer", "model", "route", "grader", "missing-peer")
    key = secrets.token_bytes(32)
    runner = HostRunner((sys.executable, "-I", "-c", _GRADER), folder / "host", 10)
    return before, after, binding, key, runner.run(before, after, binding, key=key)


def _project(receipt):
    normalized = _projections.normalize_host_check_receipt(receipt)
    required = {"check_id", "status", "subject_digest", "writer_leaf", "writer_attempt", "product_inventory_sha256",
                "round", "exit_code", "diagnostic"}
    assert required <= normalized.keys() and normalized == {k: receipt[k] for k in normalized}
    assert receipt["winner_arm"] == ("after" if normalized["status"] == "passed" else None)
    assert receipt["archive_sha256"] in receipt["diagnostic"]
    manifest = _projections.project_reviewer_factual_manifest(
        {}, {"path": "root/adversarial-stress-auditor"}, dispatch_round=2, host_check_receipts=[normalized],
        workspace_receipts=[{"instance": "root/author-and-pack", "agent_run_id": "attempt",
                             "round_end_head": "a" * 40, "working_tree_dirty": False}],
    )
    return manifest["checks"][0]


def test_paired_host_receipt_and_offline_predicate(paired):
    before, after, binding, key, archive = paired
    assert not verify_counterfactual_archive(archive, before, binding, expected_role="before", key=key)
    receipt = host_check_receipt(archive, after, binding, key=key)
    projected = _project(receipt)
    # A Step 5B repair does not authorize a V3 writer comparison.
    assert projected["certifies_candidate"] is False
    assert projected["comparative_verdict"] == "repair_passed"
    assert projected["archive_sha256"] == receipt["archive_sha256"]
    assert projected["writer_leaf"] == binding.leaf and projected["writer_attempt"] == binding.attempt
    assert _project(receipt)["product_inventory_sha256"] == sha256_bytes(canonical_json_bytes(binding.product_inventory))
    assert receipt["archive_sha256"] == sha256_bytes(archive)
    assert receipt["winner_product_inventory"] == binding.product_inventory
    with pytest.raises(ValueError, match="after bundle"):
        host_check_receipt(archive, before, binding, key=key)
    with pytest.raises(ValueError, match="authentication"):
        verify_counterfactual_archive(archive, after, binding, expected_role="after", key=secrets.token_bytes(32))
    pin = sha256_bytes(archive)
    assert verify_counterfactual_archive(archive, after, binding, expected_role="after", trusted_sha256=pin)
    with pytest.raises(ValueError, match="authentication"):
        verify_counterfactual_archive(archive, after, binding, expected_role="after", trusted_sha256="0" * 64)
    noncanonical = archive + b" "
    with pytest.raises(ValueError, match="authentication"):
        verify_counterfactual_archive(noncanonical, after, binding, expected_role="after", trusted_sha256=sha256_bytes(noncanonical))


def test_interrupted_repair_is_archived_but_cannot_count_as_a_repair_witness(paired, tmp_path):
    before, after, binding, key, _ = paired
    command = (sys.executable, "-I", "-c", "import time; time.sleep(30)")
    archive = HostRunner(command, tmp_path / "timeout", .5).run(before, after, binding, key=key)
    receipt = host_check_receipt(archive, after, binding, key=key)
    assert receipt["comparative_verdict"] == "inconclusive" and receipt["status"] == "failed"
    assert receipt["winner_arm"] is None and receipt["winner_product_inventory"] == {}
    assert receipt["arm_summaries"]["before"]["operational_completion"] == [0, 2]
    assert receipt["arm_summaries"]["after"]["not_run"] == 2
    with pytest.raises(ValueError, match="Invalid execution evidence"):
        verify_counterfactual_archive(archive, after, binding, expected_role="after", key=key)


def test_receipt_uses_authenticated_binding_despite_mutation_during_verification(paired):
    _, after, binding, key, archive = paired
    verified = sha256_bytes(canonical_json_bytes(binding.product_inventory))

    class MutatingStage(StagedWorkflow):
        def digests(self):
            binding.product_inventory["workflow/review/1.0.0"] = "b" * 64
            object.__setattr__(binding, "leaf", "root/sibling")
            object.__setattr__(binding, "attempt", "other")
            return super().digests()

    receipt = host_check_receipt(archive, MutatingStage(after.candidate, after.deps), binding, key=key)
    assert receipt["writer_leaf"] == "root/author-and-pack" and receipt["writer_attempt"] == "attempt"
    assert verified != sha256_bytes(canonical_json_bytes(binding.product_inventory))
    assert receipt["status"] == "passed" and receipt["product_inventory_sha256"] == verified


def test_reject_invalid_trust_before_parsing(paired):
    _, after, binding, key, _ = paired
    for anchors, reason in [({}, "one independent"), ({"key": key, "trusted_sha256": "0" * 64}, "one independent"),
                            ({"key": b"short"}, "host-only"), ({"trusted_sha256": "0" * 64}, "authentication")]:
        with pytest.raises(ValueError, match=reason):
            verify_counterfactual_archive(b"not-json", after, binding, expected_role="after", **anchors)


def _reverse_archive(paired, tmp_path):
    incumbent, candidate, binding, key, _ = paired
    pins = {**binding.product_inventory, "workflow/review/1.0.0": incumbent.digests()["workflow"]}
    reversed_binding = replace(binding, product_inventory=pins)
    runner = HostRunner((sys.executable, "-I", "-c", _GRADER), tmp_path / "reverse", 10)
    return reversed_binding, runner.run(candidate, incumbent, reversed_binding, key=key)


def test_reversed_archive_rejects_candidate_in_after_and_control(paired, tmp_path):
    incumbent, candidate, *_ = paired
    reversed_binding, archive = _reverse_archive(paired, tmp_path)
    pin = sha256_bytes(archive)
    assert verify_counterfactual_archive(archive, candidate, reversed_binding, expected_role="before", trusted_sha256=pin)
    assert not verify_counterfactual_archive(archive, incumbent, reversed_binding, expected_role="after", trusted_sha256=pin)
    with pytest.raises(ValueError, match="digest mismatch"):
        verify_counterfactual_archive(archive, incumbent, reversed_binding, expected_role="before", trusted_sha256=pin)
    with pytest.raises(ValueError, match="digest mismatch"):
        verify_counterfactual_archive(archive, candidate, reversed_binding, expected_role="after", trusted_sha256=pin)


def test_reuse_requires_both_identical_arms_to_pass(paired, tmp_path):
    _, after, binding, key, _ = paired
    runner = HostRunner((sys.executable, "-I", "-c", _GRADER), tmp_path / "reuse", 10)
    archive = runner.run(after, after, binding, key=key)
    assert verify_counterfactual_archive(archive, after, binding, expected_role="after", key=key)
    assert not _project(host_check_receipt(archive, after, binding, key=key))["certifies_candidate"]
    body = json.loads(archive)["body"]
    body["results"]["before"]["fault"][0]["stdout"] = body["results"]["before"]["clean"][0]["stdout"]
    assert not verify_counterfactual_archive(_signed(body, key), after, binding, expected_role="after", key=key)


def test_host_rejects_invalid_inputs_before_creating_logs(paired, tmp_path):
    before, after, binding, key, _ = paired
    runner = HostRunner((sys.executable, "-I", "-c", _GRADER), tmp_path / "new-logs", 10)
    with pytest.raises(ValueError, match="Missing staged dependency directory"):
        replace(before, deps=tmp_path / "missing").digests()
    with pytest.raises(ValueError, match="pinned product inventory"):
        replace(binding, product_inventory=["invalid"]).document()
    with pytest.raises(ValueError, match="timeout"):
        replace(runner, timeout=True).run(before, after, binding, key=key)
    with pytest.raises(ValueError, match="traversal"):
        replace(runner, logs=after.deps / ".." / "unsafe").run(before, after, binding, key=key)
    assert not (after.deps.parent / "unsafe").exists()
    assert not runner.logs.exists()
    link = tmp_path / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinks"):
        replace(runner, logs=link / "new-logs").run(before, after, binding, key=key)
    assert not runner.logs.exists()


def _signed(body, key):
    return canonical_json_bytes({"body": body, "hmac": hmac.digest(key, canonical_json_bytes(body), "sha256").hex()})


def test_unrelated_defect_cannot_certify_candidate(paired):
    _, after, binding, key, archive = paired
    body = json.loads(archive)["body"]
    fault = body["results"]["after"]["fault"][0]
    result = json.loads(fault["stdout"])
    assert result["decision"] == "request-changes"
    fault["stdout"] = json.dumps({**result, "defects": ["unrelated"]})
    signed = _signed(body, key)
    assert not verify_counterfactual_archive(signed, after, binding, expected_role="after", key=key)
    assert _project(host_check_receipt(signed, after, binding, key=key))["certifies_candidate"] is False


@pytest.mark.parametrize("target", ["root", "dependency"])
def test_empty_directory_drift_preserves_file_manifest(paired, target):
    _, after, binding, key, archive = paired
    path = after.candidate if target == "root" else next((after.deps / "agent").iterdir())
    manifest = assets.digest_tree(path)
    (path / "new-empty-directory").mkdir()
    assert assets.digest_tree(path) == manifest
    with pytest.raises(ValueError, match="digest mismatch"):
        verify_counterfactual_archive(archive, after, binding, expected_role="after", key=key)


def test_resigned_incomplete_or_pregraded_results_fail_closed(paired):
    _, after, binding, key, archive = paired
    body = json.loads(archive)["body"]
    pair = body["results"]["after"]
    pair["passed"] = True
    with pytest.raises(ValueError, match="authentication"):
        verify_counterfactual_archive(canonical_json_bytes({**json.loads(archive), "body": body}), after, binding, expected_role="after", key=key)
    with pytest.raises(ValueError, match="Expected exactly"):
        host_check_receipt(_signed(body, key), after, binding, key=key)
    del pair["passed"]
    pair["clean"][0]["stdout"] = pair["fault"][0]["stdout"]
    assert not _project(host_check_receipt(_signed(body, key), after, binding, key=key))["certifies_candidate"]
    del pair["clean"]
    with pytest.raises(ValueError, match="clean"):
        host_check_receipt(_signed(body, key), after, binding, key=key)


def test_stale_installed_pin_and_unrelated_incumbent_block_launch(paired, tmp_path):
    before, after, binding, key, archive = paired
    runner = HostRunner((sys.executable, "-I", "-c", _GRADER), tmp_path / "retry", 10)
    stale = replace(binding, product_inventory={**binding.product_inventory, "workflow/review/1.0.0": "b" * 64})
    with pytest.raises(ValueError, match="inventory differs"):
        runner.run(before, after, stale, key=key)
    body = json.loads(archive)["body"]
    body["binding"] = stale.document()
    with pytest.raises(ValueError, match="inventory differs"):
        verify_counterfactual_archive(_signed(body, key), after, stale, expected_role="after", key=key)
    path = before.candidate / "workflow.json"
    path.write_bytes(canonical_json_bytes({**json.loads(path.read_bytes()), "id": "unrelated"}))
    with pytest.raises(ValueError, match="share an ID"):
        runner.run(before, after, binding, key=key)
    assert not runner.logs.exists()


def test_bundle_dependency_and_identity_drift(paired):
    _, after, binding, key, archive = paired
    for changed in (replace(binding, leaf="root/sibling"), replace(binding, attempt="other"),
                    replace(binding, head="b" * 40), replace(binding, round=3), replace(binding, grader_id="other"),
                    replace(binding, product_inventory={"review": "b" * 64})):
        with pytest.raises(ValueError, match="binding mismatch"):
            host_check_receipt(archive, after, changed, key=key)
    forged = json.loads(archive)
    forged["body"]["bundles"]["after"]["workflow"] = "b" * 64
    with pytest.raises(ValueError, match="authentication"):
        host_check_receipt(canonical_json_bytes(forged), after, binding, key=key)
    source = after.candidate / "workflow.json"
    original = source.read_bytes()
    source.write_bytes(original + b"\n")
    with pytest.raises(ValueError, match="digest mismatch"):
        verify_counterfactual_archive(archive, after, binding, expected_role="after", key=key)
    source.write_bytes(original)
    dep, = (after.deps / "agent").iterdir()
    (dep / "agent.json").write_bytes((dep / "agent.json").read_bytes() + b"\n")
    with pytest.raises(ValueError, match="dependency digest mismatch"):
        verify_counterfactual_archive(archive, after, binding, expected_role="after", key=key)


@pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_acceptance_sandbox(min_abi=1)[0],
                    reason="Requires enforced offline replay")
@pytest.mark.parametrize("reverse", [False, True])
def test_offline_replay_uses_staged_bytes_without_signing_key(paired, base, reverse):
    state, _, folder = base
    before, after, binding, key, archive = paired
    if reverse:
        binding, archive = _reverse_archive(paired, folder)
    receipt = host_check_receipt(archive, before if reverse else after, binding, key=key)
    assert receipt["archive_sha256"] == sha256_bytes(archive)
    assert receipt["winner_product_inventory"] == ({} if reverse else binding.product_inventory)
    verifier = folder / "verify.py"
    verifier.write_text(f"""import os, sys
from pathlib import Path
sys.path.insert(0, {str(IMPORT_ROOT)!r})
from ergora.improvement.template_forge_eval import Binding, StagedWorkflow, verify_counterfactual_archive
stage = StagedWorkflow(Path(sys.argv[1]), Path(os.environ["ERGORA_VERIFY_DEPS_DIR"]))
role = "before" if sys.argv[2] == "replay" and stage.digests()["workflow"] == {before.digests()["workflow"]!r} else "after"
ok = verify_counterfactual_archive({archive!r}, stage, {binding!r}, expected_role=role, trusted_sha256={sha256_bytes(archive)!r})
sys.exit(int(not ok))
""", encoding="utf-8")
    replay = CandidateReplay(verifier, before.candidate, after.candidate, True, 0)
    proposal = {"artifact_kind": "workflow", "incumbent_digest": before.digests()["workflow"], "target": {"id": "review"}}
    with rsi_artifacts.freeze(state, proposal, replay) as (frozen, pending), state.transaction() as db:
        pending.publish(state, db)
    if reverse:
        for phase in ("after", "control"):
            code, unchanged = rsi_artifacts.replay_phase(state, folder / phase, phase, frozen, 15)
            assert unchanged and code != 0
            assert "after bundle or dependency digest mismatch" in (folder / f"{phase}-logs/stderr.txt").read_text()
        return
    assert [rsi_artifacts.replay_phase(state, folder / phase, phase, frozen, 15)
            for phase in ("before", "after", "control")] == [(1, True), (0, True), (0, True)]


def test_workload_oracle_ast_fingerprint_invariance_and_tamper_resistance(tmp_path):
    import re
    from pathlib import Path

    from ergora.improvement import template_forge_eval as forge
    from ergora.improvement._scorer_fingerprint import canonical_module_ast_sha256

    digest = forge.workload_oracle_sha256()
    assert re.fullmatch(r"[0-9a-f]{64}", digest)

    source = Path(forge.__file__).read_text(encoding="utf-8")
    cosmetic_source = source
    for old, new in (
        (
            '"""Host-owned workload comparisons, immutable qualification and Step 5B repair replay."""',
            '"""Reworded oracle module docstring."""\n\n# Cosmetic comment\n',
        ),
        (
            '    """Pin the host verdict code independently of the executable supplying raw observations."""',
            '    """Different docstring text."""\n    # Comment inside workload_oracle_sha256',
        ),
        (
            '    return 1 if delta > tolerance else -1 if delta < -tolerance else 0',
            '    return (\n        1 if delta > tolerance else\n        -1 if delta < -tolerance else 0\n    )',
        ),
    ):
        assert old in cosmetic_source
        cosmetic_source = cosmetic_source.replace(old, new, 1)
    assert cosmetic_source != source
    cosmetic = tmp_path / "template_forge_cosmetic.py"
    cosmetic.write_text(cosmetic_source, encoding="utf-8")
    assert canonical_module_ast_sha256(cosmetic) == digest

    for name, mutated in (
        ("conditional_override",
         source + '\nif True:\n    def objective_qualification(repeats):\n        return {"target_passes": {}, "qualification": "qualified"}\n'),
        ("set_mutation", source + "\n_KINDS.clear()\n"),
        ("operator_change", source.replace("len(gains) >= 2", "len(gains) > 2", 1)),
        ("threshold_change", source.replace("len(key) < 32", "len(key) < 16", 1)),
        ("import_swap", source.replace("from ergora.storage import assets", "from ergora.storage import blobs as assets", 1)),
    ):
        assert mutated != source, name
        candidate = tmp_path / f"template_forge_{name}.py"
        candidate.write_text(mutated, encoding="utf-8")
        assert canonical_module_ast_sha256(candidate) != digest, name
