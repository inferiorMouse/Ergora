"""Tier 0. Each mutation follows a passing control through the same boundary."""

import json
import sys
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path

import pytest
from fixtures import task_mcp_support as mcp
from fixtures.autopilot_support import report_document, workspace_reply
from fixtures.git_support import init_git_repo

from ergora.agents.attempts import run_delivery
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.codex import CodexBackend
from ergora.agents.mcp import audit, scope, view
from ergora.autopilot.attempts import _agent_receipts
from ergora.autopilot.coordination import engine
from ergora.autopilot.state import _projections
from ergora.configuration import projects
from ergora.definitions import evidence_report, graph_contracts, skills, workflows
from ergora.evidence.mcp_cleanup import verify_cleanup
from ergora.interfaces import cli
from ergora.review import findings
from ergora.storage.state import State


def _admit(entry, leaves):
    blind = {path for path, mode in entry.get("leaf_projections", {}).items() if mode == "blind_problem_brief"}
    graph_contracts.admit_workflow_topology(leaves, runtime_kind=entry["runtime"], bindings=entry, blind_paths=frozenset(blind))


@pytest.fixture(scope="module")
def catalog(tmp_path_factory):
    home = tmp_path_factory.mktemp("empty")
    compiled = {}
    with ExitStack() as stack:
        bundles = workflows._PresetBundles(stack)
        for name, entry in workflows._preset_catalog().items():
            agents, roots, root = bundles.recipe(entry)
            drafts = {workflows._ref_key(workflows._reference(doc, kind)): doc
                      for kind, docs in (("agent", agents), ("workflow", roots)) for doc in docs}
            definition = root["definition"]
            grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
            graph = workflows._compile_candidate(home, root, grant, drafts)
            leaves = graph_contracts.flatten_composition_leaves(graph)
            _admit(entry, leaves)
            compiled[name] = entry, graph, leaves
    return compiled


def test_seven_preset_controls_and_portable_commands(catalog):
    assert set(catalog) == {"template-forge", "dev-loop", "troubleshoot-loop", "engineering-review",
                            "evidence-report", "training-optimization-loop", "training-optimization-fork"}
    assert sum(len(leaves) for _, _, leaves in catalog.values()) == 18
    _, graph, _ = catalog["template-forge"]
    _, author, auditor = graph["instances"]
    for leaf in (author, auditor):
        assert len(leaf["prompt"].encode()) == leaf["material_bytes"] < 12_000
        task = "复核".encode()
        _, raw = workflows.compile_input(graph, leaf["path"], task, 12_000)
        workflows.compile_input(graph, leaf["path"], task, len(raw))
        with pytest.raises(workflows.PromptCapacityError, match="input byte limit"):
            workflows.compile_input(graph, leaf["path"], task + b"!", len(raw))
    skill = workflows._PRESETS / "skills/ergora-template-forge"
    assert (skill / "SKILL.md").stat().st_size <= 4500
    cards = skills.metadata(skill)["optional_references"]
    assert all(0 < (skill / path).stat().st_size <= 2500 for path in cards)
    text = (skill / "references/packaging.md").read_text(encoding="utf-8")
    parser = cli.parser()
    for command in ("check DIR --material", "preview ID VERSION --grant GRANT",
                    "lock ID VERSION --grant GRANT -o LOCK", "sync LOCK --check"):
        assert f"ergora workflow {command}" in text
        assert parser.parse_args(["workflow", *command.split()]).operation == command.split()[0]


def test_graph_stale_pin():
    entry = workflows._preset_catalog()["template-forge"]
    with ExitStack() as stack:
        bundles = workflows._PresetBundles(stack)
        bundles.recipe(entry)
        with pytest.raises(ValueError, match="pinned definition closure"):
            bundles.recipe({**entry, "bundle_sha256": "0" * 64})


def test_graph_dependency_cycle(catalog):
    nodes = deepcopy(catalog["template-forge"][1]["instances"])
    graph_contracts.flatten_composition_leaves({"instances": nodes})
    nodes[1]["depends_on"] = [nodes[2]["path"]]
    with pytest.raises(ValueError, match="cycle"):
        graph_contracts.flatten_composition_leaves({"instances": nodes})


def test_graph_missing_independent_reviewer(catalog):
    entry, _, leaves = catalog["template-forge"]
    author, auditor = leaves
    _admit(entry, leaves)
    with pytest.raises(ValueError, match="independent required downstream reviewer"):
        _admit(entry, [author, {**auditor, "ref": author["ref"]}])


def test_delivery_workspace_grant(catalog):
    leaf, = deepcopy(catalog["evidence-report"][2])
    view = {"commit": "a" * 40}
    mounted = {}
    scope._mount_grants(mounted, leaf, None, view)
    assert mounted["repo_view"] == view
    leaf["permissions"]["read"].remove("workspace")
    with pytest.raises(ValueError, match="explicit workspace read grant"):
        scope._mount_grants({}, leaf, None, view)


@pytest.mark.skipif(sys.platform != "linux", reason="Workspace Task MCP requires Linux")
@pytest.mark.parametrize("write_claims", [True, False])
@pytest.mark.usefixtures("source_task_mcp")
def test_delivery_stripped_handoff(catalog, tmp_path, write_claims, monkeypatch):
    _, graph, _ = catalog["template-forge"]
    _, author, reviewer = graph["instances"]
    claims = {"topology_alternatives": ["reuse-A"], "ablation_predictions": ["lost-review-B"],
              "incumbent_identity": "incumbent-C", "revision_rebuttals": ["rebuttal-D"]}
    sentinel = "PROPOSAL_ONLY_SENTINEL"
    proposal = sentinel + json.dumps(claims)
    assert "$ERGORA_ROUND_EVIDENCE_DIR/claims.json" in author["prompt"]
    assert all(key in author["prompt"] for key in claims)
    assert "claims.json" in reviewer["prompt"]
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
    projects.create(state, "demo", repo)

    def write_proposal(self, request):
        program = "import os, pathlib; "
        if write_claims:
            program += ("drop = pathlib.Path(os.environ['ERGORA_ROUND_EVIDENCE_DIR']); "
                        f"(drop / 'claims.json').write_text({json.dumps(claims)!r}, encoding='utf-8'); ")
        reply = {"summary": proposal, "artifacts": {"response": proposal}}
        command, data = workspace_reply(request, reply, read=False, prelude=program)
        command[2] += f"; pathlib.Path({str(request.protocol / 'result.json')!r}).write_text(json.dumps(reply))"
        return command, data

    def audit_proposal(self, request):
        args = request.task_mcp["args"]
        with view.ResourceView.load(Path(args[-3]), args[-2]) as auditor:
            contents = {uri: auditor.read(uri)["content"] for uri in auditor.external}
        assert any(uri.startswith("workspace/ws-") for uri in contents)
        visible = request.prompt + "".join(contents.values())
        assert sentinel not in visible
        delivered = [json.loads(text) for uri, text in contents.items() if uri.endswith("/claims.json")]
        assert delivered == ([claims] if write_claims else [])
        if not write_claims:
            assert all(value not in visible for value in ("reuse-A", "lost-review-B", "incumbent-C", "rebuttal-D"))
        return workspace_reply(request, {"summary": "Audited", "decision": "approve", "artifacts": {"response": "CLEAN"}})

    monkeypatch.setattr(CodexBackend, "command", write_proposal)
    monkeypatch.setattr(AntigravityBackend, "command", audit_proposal)
    run = engine.start_run(state, raw_config={
        "project": "demo", "workflow": "template-forge", "goal": "Inspect the handoff", "workspace_dir": str(repo),
        "auto_accept": True,
    })
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert sentinel in run["node_states"][author["path"]]["summary"]
    assert run["acceptance_report"]["all_reviews_approved"]
    assert "template-forge.counterfactual" in run["pending_decision"]["summary"]


def test_delivery_omitted_decisive_read():
    ws = {"uri": "workspace/ws-1.md", "size": 20, "sha256": "a" * 64}
    uri = "workspace/evidence-1/check.log"
    handle = {"size_bytes": 91, "sha256": "b" * 64, "provenance": {"required_read": True}}
    required = run_delivery.required_workspace_evidence({"external_artifacts": {uri: {"handle": handle}}})
    reads = {r["uri"]: {**r, "intervals": [(0, r["size"])]} for r in [ws, *required]}
    delivery = {"required_workspace_evidence": required, "external_reads": reads}
    _agent_receipts.verify_workspace_artifact_reads(delivery, [ws], role="reviewer", verdict="approve")
    del reads[uri]
    with pytest.raises(audit.IncompleteResourceCoverageError, match=uri):
        _agent_receipts.verify_workspace_artifact_reads(delivery, [ws], role="reviewer", verdict="approve")


def test_output_malformed_inner_json():
    doc = report_document()
    evidence_report.validate_evidence_report_document(doc)
    doc["artifacts"]["response"] = doc["artifacts"]["response"][:-1]
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="invalid_json"):
        evidence_report.validate_evidence_report_document(doc)


def test_output_contradictory_verdict():
    row = {"axis": "correctness", "file": "consumer.py", "line": 2, "severity": "P1",
           "trigger": "empty input", "summary": "index error", "fix": "guard empty input"}
    response = json.dumps({"findings": [row], "evidence": [], "limitations": []})
    assert findings.interpret(response, axis="correctness", verdict="request-changes") == ([row], False)
    assert findings.interpret(response, axis="correctness", verdict="approve") == ([row], True)


def test_output_false_complete_coverage():
    grant, uri, digest, size = mcp.synthetic_read_scope()
    events = mcp.valid_read_events(uri, digest, size)
    assert audit.verify_reads(grant, mcp.json_lines(events))["attachments"][uri]["covered_bytes"] == size
    events[0]["read"].update(bytes=size - 1, complete=True)
    with pytest.raises(audit.IncompleteResourceCoverageError, match="not completely read"):
        audit.verify_reads(grant, mcp.json_lines(events))


def test_trust_wrong_candidate_head():
    head = "a" * 40
    check = {"check_id": "pair", "round": 1, "status": "passed", "subject_digest": head}
    for candidate, valid in ((head, True), ("b" * 40, False)):
        manifest = _projections.project_reviewer_factual_manifest(
            {}, {"path": "root/review"}, dispatch_round=1, host_check_receipts=[check],
            workspace_receipts=[{"round_end_head": candidate, "working_tree_dirty": False}],
        )
        assert manifest["checks"][0]["certifies_candidate"] is valid


def test_trust_blind_input_leak(catalog):
    entry, _, leaves = deepcopy(catalog["training-optimization-fork"])
    _admit(entry, leaves)
    proposer = next(leaf for leaf in leaves if leaf["path"] == "root/propose")
    proposer["permissions"]["read"].append("workspace")
    with pytest.raises(ValueError, match="blind_problem_brief cannot access"):
        _admit(entry, leaves)


def test_recovery_interrupted_cleanup():
    digest = "c" * 64
    events = mcp.valid_cleanup_events(digest)
    assert verify_cleanup(mcp.json_lines(events), digest)["state"] == "closed"
    with pytest.raises(ValueError, match="no complete closed lifecycle"):
        verify_cleanup(mcp.json_lines(events[:-1]), digest)
