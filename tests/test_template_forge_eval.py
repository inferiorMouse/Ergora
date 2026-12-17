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

_GRADER = """
import json, pathlib, sys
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
    assert normalized == receipt
    manifest = _projections.project_reviewer_factual_manifest(
        {}, {"path": "root/adversarial-stress-auditor"}, dispatch_round=2, host_check_receipts=[normalized],
        workspace_receipts=[{"round_end_head": "a" * 40, "working_tree_dirty": False}],
    )
    return manifest["checks"][0]


def test_paired_host_receipt_and_offline_predicate(paired):
    before, after, binding, key, archive = paired
    assert not verify_counterfactual_archive(archive, before, binding, key=key)
    receipt = host_check_receipt(archive, after, binding, key=key)
    assert _project(receipt)["certifies_candidate"] is True
    assert sha256_bytes(archive) in receipt["diagnostic"]
    with pytest.raises(ValueError, match="after bundle"):
        host_check_receipt(archive, before, binding, key=key)
    with pytest.raises(ValueError, match="authentication"):
        verify_counterfactual_archive(archive, after, binding, key=secrets.token_bytes(32))
    with pytest.raises(ValueError, match="authentication"):
        verify_counterfactual_archive(archive + b" ", after, binding, trusted_sha256=sha256_bytes(archive))


def _signed(body, key):
    return canonical_json_bytes({"body": body, "hmac": hmac.digest(key, canonical_json_bytes(body), "sha256").hex()})


def test_resigned_incomplete_or_pregraded_results_fail_closed(paired):
    _, after, binding, key, archive = paired
    body = json.loads(archive)["body"]
    pair = body["results"]["after"]
    pair["passed"] = True
    with pytest.raises(ValueError, match="authentication"):
        verify_counterfactual_archive(canonical_json_bytes({**json.loads(archive), "body": body}), after, binding, key=key)
    with pytest.raises(ValueError, match="Expected exactly"):
        host_check_receipt(_signed(body, key), after, binding, key=key)
    del pair["passed"]
    pair["clean"] = pair["fault"]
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
        verify_counterfactual_archive(_signed(body, key), after, stale, key=key)
    path = before.candidate / "workflow.json"
    path.write_bytes(canonical_json_bytes({**json.loads(path.read_bytes()), "id": "unrelated"}))
    with pytest.raises(ValueError, match="share an ID"):
        runner.run(before, after, binding, key=key)
    assert not runner.logs.exists()


def test_bundle_dependency_and_identity_drift(paired):
    _, after, binding, key, archive = paired
    for changed in (replace(binding, head="b" * 40), replace(binding, round=3), replace(binding, grader_id="other"),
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
        verify_counterfactual_archive(archive, after, binding, key=key)
    source.write_bytes(original)
    dep, = (after.deps / "agent").iterdir()
    (dep / "agent.json").write_bytes((dep / "agent.json").read_bytes() + b"\n")
    with pytest.raises(ValueError, match="dependency digest mismatch"):
        verify_counterfactual_archive(archive, after, binding, key=key)


@pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_acceptance_sandbox(min_abi=1)[0],
                    reason="Requires enforced offline replay")
def test_offline_replay_uses_staged_bytes_without_signing_key(paired, base):
    state, _, folder = base
    before, after, binding, key, archive = paired
    receipt = host_check_receipt(archive, after, binding, key=key)
    assert sha256_bytes(archive) in receipt["diagnostic"]
    verifier = folder / "verify.py"
    verifier.write_text(f"""import os, sys
from pathlib import Path
sys.path.insert(0, {str(IMPORT_ROOT)!r})
from ergora.improvement.template_forge_eval import Binding, StagedWorkflow, verify_counterfactual_archive
stage = StagedWorkflow(Path(sys.argv[1]), Path(os.environ["ERGORA_VERIFY_DEPS_DIR"]))
ok = verify_counterfactual_archive({archive!r}, stage, {binding!r}, trusted_sha256={sha256_bytes(archive)!r})
sys.exit(int(not ok))
""", encoding="utf-8")
    replay = CandidateReplay(verifier, before.candidate, after.candidate, True, 0)
    proposal = {"artifact_kind": "workflow", "incumbent_digest": before.digests()["workflow"], "target": {"id": "review"}}
    with rsi_artifacts.freeze(state, proposal, replay) as (frozen, pending), state.transaction() as db:
        pending.publish(state, db)
    assert [rsi_artifacts.replay_phase(state, folder / phase, phase, frozen, 15)
            for phase in ("before", "after", "control")] == [(1, True), (0, True), (0, True)]
