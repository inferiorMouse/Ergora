"""Replay multi-bundle interventions and independent quality evidence with local providers."""

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from fixtures import git_support
from fixtures import workflow_support as wf

from ergora.autopilot import _incident_projection, engine
from ergora.configuration.catalog import DEFAULT_BINDINGS
from ergora.definitions import agents, workflows
from ergora.identity import canonical_json_bytes, sha256_bytes
from ergora.improvement import incident_clusters, rsi_artifacts
from ergora.interfaces import cli
from ergora.operations import experience
from ergora.storage import assets, blobs
from ergora.storage.state import now

_LEAF = "root/audit"


def _exp(state, capsys, *args, code=0):
    actual = cli.main(["--home", str(state.root), "exp", *map(str, args), "--json"])
    captured = capsys.readouterr()
    assert actual == code, captured
    return json.loads(captured.out) if not code else captured.err


@pytest.fixture
def lab(base, monkeypatch):
    state, reviewer, folder = base
    repo = folder / "repo"
    git_support.init_git_repo(repo)
    project = {"id": "demo", "schema_version": 1, "revision": 1, "repo": str(repo), "created": now(),
               "bindings": DEFAULT_BINDINGS}
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?,?)", ("demo", json.dumps(project)))
    program = folder / "codex"
    program.write_text(f"""#!{sys.executable}
import json, pathlib, sys
task = sys.stdin.read()
print(json.dumps({{'type':'turn.completed','usage':{{'input_tokens':300,'output_tokens':40}}}}))
data = {{'summary':'Checked','artifacts':{{'response':'Evidence'}}}}
if 'validation-implementer' not in task:
    data['decision'] = 'request-changes' if 'Reject patch' in task else 'approve'
if 'Invalid reply' in task:
    data = {{}}
pathlib.Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text(json.dumps(data))
""")
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    wf.imported(base, wf.definition("review", [wf.leaf("audit", reviewer)]))
    return state, reviewer, folder


def _run(state, goal="Review", *, accept=True, **overrides):
    config = {"project": "demo", "workflow": "review", "workflow_version": "1.0.0", "goal": goal, "mode": "text-only",
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"}, **overrides}
    run = engine.start_run(state, raw_config=config)
    if accept and run["status"] == "awaiting_acceptance":
        options = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"])
        run = engine.decide_run(state, run["run_id"], "approve", options)
    return run


def _bundles(lab):
    _, _, folder = lab
    old = wf.EXAMPLES / "agents/architecture-reviewer"
    new = folder / "agent"
    shutil.copytree(old, new)
    skill = Path("skills/architecture-evidence")
    with (new / skill / "SKILL.md").open("a") as stream:
        stream.write("\nCheck all callers.\n")
    definition = agents.inspect_bundle(old)["definition"]
    definition["version"] = "2.0.0"
    definition["resources"][-1]["digest"] = assets.digest_tree(new / skill)[0]
    (new / "agent.json").write_bytes(canonical_json_bytes(definition))
    (new / "empty").mkdir()
    (new / "helper").write_bytes(b"fixture")
    (new / "helper").chmod(0o755)
    ref = wf.ref(agents.inspect_bundle(new), "agent")
    workflow = wf.definition("review", [wf.leaf("audit", ref)])
    workflow["version"] = "2.0.0"
    updated = wf.write_bundle(folder / "workflow", workflow, "Validate every dependency.")
    return {"workflow": (folder / "review-1.0.0", updated), "agent": (old, new), "skill": (old / skill, new / skill)}


def _propose(state, packet, kind, digest, ratio):
    proposal = {"cluster_key": packet["incidents"][0]["cluster_key"], "layer": "L2" if kind == "skill" else "L1",
                "causal_signature": "review delivery", "target": {"kind": kind, "id": packet["runs"][0]["artifact_ids"][digest]},
                "intervention_class": "skill" if kind == "skill" else "constraint", "canonical_intervention": "require checks",
                "applicability_scope": {"workflow": "review", "node": _LEAF}, "incumbent_digest": digest,
                "sibling_sweep": "Checked inherited and embedded instructions"}
    decision = {"decision_kind": "RsiProposal", "proposal": proposal}
    return experience.triage_packet(state, packet=packet, policy={"budget_ratio": ratio, "decision": decision})


def _adopt(state, capsys, packet, pair, options):
    kind, deps, ratio = options
    before, after = pair
    old = assets.digest_tree(before)[0]
    proposal = _propose(state, packet, kind, old, ratio)
    verifier = state.root.parent / "oracle.py"
    verifier.write_text("""import os, sys, pathlib
path = pathlib.Path(sys.argv[1])
assert sys.flags.isolated and sys.dont_write_bytecode and not path.stat().st_mode & 0o222
if (path / 'workflow.json').exists():
    import json
    ref = json.loads((path / 'workflow.json').read_bytes())['nodes'][0]['ref']
    assert (pathlib.Path(os.environ['ERGORA_VERIFY_DEPS_DIR']) / 'agent' / ref['digest'] / 'agent.json').exists()
pathlib.Path('report').write_text('checked')
sys.exit(int((path / 'SKILL.md').exists() and 'Check all callers.' not in (path / 'SKILL.md').read_text()
             or (path / 'workflow.json').exists() and not (path / 'instructions.md').exists()
             or (path / 'agent.json').exists() and not (path / 'empty').exists()))
""")
    signed = state.root.parent / (kind + ".json")
    binding = ["--id", proposal["id"], "--expected-revision"]
    receipt = _exp(state, capsys, "verify", *binding, proposal["revision"], "--before", before, "--after", after,
                   "--verifier", verifier, "--delta-cost", 0, "--reported-cost-complete", "--out", signed, *deps)
    assert receipt["selected_digest"] == assets.digest_tree(after)[0] and receipt["verdict"] == "eligible"
    snapshot = json.loads(blobs.get_blob(state, receipt["snapshot_blob"]))
    assert snapshot["artifact_kind"] == kind and snapshot["digest"] == receipt["selected_digest"]
    if kind == "workflow":
        agent, = snapshot["dependencies"]
        assert "empty" in agent["directories"] and agent["files"]["helper"]["executable_bits"] == 0o111
    doc = _exp(state, capsys, "adopt", *binding, receipt["revision"], "--verification", signed,
               "--selected-digest", receipt["selected_digest"], "--approve")
    assert doc["status"] == "adopted" and not doc["activation_performed"] and not doc["activation"]["installed"]
    return doc


def test_witnessed_bundle_upgrade_and_unrelated_declaration(lab, capsys):
    state, _, _ = lab
    pairs = _bundles(lab)
    failed = [_run(state, "Invalid reply") for _ in range(2)]
    assert all(run["status"] == "failed" for run in failed)
    packet = experience.inspect_incidents(state, project="demo", run_ids=[run["run_id"] for run in failed], milestone="repair")
    timing = next(ref for ref in packet["evidence_refs"] if ref["kind"] == "timing")
    assert experience.read_ref(state, timing["run_id"], timing["ref_id"])["size"]
    docs = []
    for index, (kind, pair) in enumerate(pairs.items(), 1):
        deps = ["--dep", pairs["agent"][1]] if kind == "workflow" else []
        docs.append(_adopt(state, capsys, packet, pair, (kind, deps, index / 100)))
    spoof = _run(state, inputs={"extra": {"selected_digest": docs[0]["selected_digest"]}})
    assert spoof["status"] == "completed"
    assert not _exp(state, capsys, "assess", "--id", docs[0]["id"])["eligible_exposures"]
    agents.import_bundle(state, pairs["agent"][1])
    workflows.import_bundle(state, pairs["workflow"][1])
    completed = _run(state, workflow_version="2.0.0")
    assert completed["status"] == "completed"
    for doc in docs:
        metrics = _exp(state, capsys, "assess", "--id", doc["id"])
        assert metrics["eligible_exposures"] == metrics["verified_completion_rate"] == 1
    view = experience.show_run(state, completed["run_id"])
    assert view["skill_digests"][_LEAF]["architecture-evidence"] == docs[-1]["selected_digest"]
    assert not incident_clusters.witnessed(view, "agent", docs[1]["selected_digest"], "root/other")


def test_indexed_body_requires_verified_positive_coverage():
    index = {_LEAF: [{"name": "guide", "uri_prefix": "skills/guide/", "digest": "1" * 64}]}
    for reads, exposed in (([], False), (["skills/guide/index"], False), (["skills/guide/SKILL.md"], True)):
        result = {"skill_digests": {}, "indexed_skills_unread": {}, "dispatched_leaves": [_LEAF]}
        _incident_projection.project_indexed_skills(result, index, lambda _, reads=reads: reads)
        assert incident_clusters.witnessed(result, "skill", "1" * 64, _LEAF) is exposed
        assert bool(result["indexed_skills_unread"]) is not exposed


def test_snapshot_inventory_pins_modes_directories_and_dependencies(lab):
    state, _, folder = lab
    pairs = _bundles(lab)
    before, after = pairs["workflow"]
    dep = pairs["agent"][1]
    verifier = folder / "verify.py"
    verifier.write_text("pass")
    from ergora.improvement.rsi_custody import CandidateReplay

    doc = {"artifact_kind": "workflow", "target": {"id": "review"}, "incumbent_digest": assets.digest_tree(before)[0]}
    replay = CandidateReplay(verifier, before, after, True, 0, deps=(dep,))
    frozen = rsi_artifacts.freeze(state, doc, replay)
    helper = dep / "helper"
    helper.chmod(0o644)
    with pytest.raises(ValueError, match="Unknown|dependency|reference"):
        rsi_artifacts.freeze(state, doc, replay)
    helper.chmod(0o755)
    (dep / "empty").rmdir()
    other = rsi_artifacts.freeze(state, doc, replay)
    assert frozen.after["digest"] == other.after["digest"] and frozen.bindings["snapshot_blob"] != other.bindings["snapshot_blob"]
    helper.write_text("changed")
    with pytest.raises(ValueError, match="Unknown|dependency|reference"):
        rsi_artifacts.freeze(state, doc, replay)
    raw = json.loads((after / "workflow.json").read_bytes())
    raw["nodes"][0]["ref"]["digest"] = "0" * 64
    (after / "workflow.json").write_bytes(canonical_json_bytes(raw))
    with pytest.raises(ValueError, match="Unknown|dependency|reference"):
        rsi_artifacts.freeze(state, doc, replay)
    with state.transaction() as db:
        db.execute("UPDATE artifact_blobs SET inline_blob=zeroblob(size) WHERE sha256=?", (sha256_bytes(b"fixture"),))
    with pytest.raises(ValueError, match="digest"):
        rsi_artifacts.authenticate(state, {**doc, **frozen.bindings})
