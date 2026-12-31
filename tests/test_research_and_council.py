"""Host-only research provenance and independent Task MCP design proposals."""

import json
from pathlib import Path

import pytest
from fixtures.autopilot_support import prepare_review_inputs
from fixtures.git_support import commit_files, init_git_repo

from ergora._paths import DATA_ROOT
from ergora.agents.repository import repo_views
from ergora.autopilot.attempts import _routing
from ergora.autopilot.coordination import engine
from ergora.autopilot.inputs import _grants, _receipt_inputs, _views
from ergora.autopilot.policy import _types
from ergora.autopilot.prompts import _premise
from ergora.autopilot.state import _projections, _store
from ergora.configuration import projects
from ergora.definitions import agents, graph_contracts, workflows
from ergora.identity import sha256_bytes
from ergora.improvement import lessons, research, research_gate
from ergora.storage.state import State


@pytest.fixture
def council_project(tmp_path):
    repo = tmp_path / "consumer"
    init_git_repo(repo, {"README.md": "Evaluate the product.\n"})
    state = State(tmp_path / "state")
    projects.create(state, "example", repo)
    return state


def _download(monkeypatch, payload):
    observed = []

    def receive(transfer, check, progress):
        observed.append(transfer)
        check()
        transfer.filename.write_bytes(payload)
        progress()
        return {"content_type": "application/json" if transfer.policy.get("endpoint") else "text/markdown",
                "egress_via_proxy": False, "final_url": transfer.url}

    monkeypatch.setattr(research, "_download", receive)
    return observed


def test_code_diff_cli_and_explicit_incomplete_delivery(council_project, monkeypatch):
    state = council_project
    projects.bind(state, "example", "research", {"tool": "urls", "allow_private": True}, 1)
    code = "```python\nprint(2 + 2)\n```\ndiff --git a/old b/new\n--- a/old\n+++ b/new\n@@ -1 +1 @@\n-old\n+new\n$ bash example\n"
    raw = ("<style>hidden</style><!--omit-->\x1b[31m\u200b" + code + "long" * 4096).encode()
    observed = _download(monkeypatch, raw)
    result = research.execute_readonly_research(state, "example", {"urls": ["https://docs.invalid/page"]}, public_only=True)
    assert len(observed) == 1 and observed[0].policy["allow_private"] is False
    item, = result["brief_items"]
    assert item["text"].startswith(code) and 1024 < len(item["text"]) < item["source_chars"]
    assert result["truncated"] and item["truncated"] and not result["omitted_items"]
    assert item["evidence_kind"] == "primary_source_fetch"
    assert item["snapshot_ref"] == f"sources/example/{sha256_bytes(raw)}.raw"
    assert (state.root / item["snapshot_ref"]).read_bytes() == raw
    snapshot, = result["snapshots"]
    request = research.get(state, "example", result["run_id"])["request"]
    assert request["public_only"] and not request["allow_private"]
    for envelope in (result, item, snapshot, research.get(state, "example", result["run_id"]),
                     research.proposal(state, "example", snapshot["proposal"])):
        assert envelope["source_trust"] == "untrusted_external_evidence"
        assert envelope["execution_authorized"] is False
    (state.root / item["snapshot_ref"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="snapshot changed"):
        research.proposal(state, "example", snapshot["proposal"])


def test_snippet_citations_preserve_subject_urls_without_fetching(council_project, monkeypatch):
    state = council_project
    projects.bind(state, "example", "research", {"tool": "search-endpoint", "endpoint": "https://search.invalid/query"}, 1)
    entries = [{"title": str(i), "url": f"https://source.invalid/page/{i}#results", "snippet": "git apply diff"}
               for i in range(12)]
    observed = _download(monkeypatch, json.dumps({"results": entries}).encode())
    result = research.execute_readonly_research(state, "example", {"queries": ["technical findings"]}, public_only=True)
    assert len(observed) == 1 and observed[0].url == "https://search.invalid/query?q=technical+findings"
    assert result["omitted_items"] == 2 and result["truncated"]
    assert [item["result_url"] for item in result["brief_items"]] == [entry["url"] for entry in entries[:10]]
    for item in result["brief_items"]:
        assert item["evidence_kind"] == "search_snippet" and not item["truncated"]
        assert item["citation"]["final_url"] == observed[0].url
        assert item["text"].endswith("git apply diff")
        assert item["source_trust"] == result["source_trust"] and item["execution_authorized"] is False


def test_public_override_rechecks_initial_redirect_dns_and_egress(council_project, monkeypatch):
    state = council_project
    projects.bind(state, "example", "research", {"tool": "urls", "allow_private": True}, 1)
    observed = _download(monkeypatch, b"ok")
    target = "https://docs.invalid/"
    for suffix in ("secret=redacted", "example", "consumer", "held%2Dout", "tmp/file", "10.0.0.1"):
        with pytest.raises(ValueError, match="sensitive"):
            research.execute_readonly_research(state, "example", {"urls": [target + suffix]},
                                               hidden_identifiers=("held_out",), public_only=True)
    with pytest.raises(ValueError, match="Private source"):
        research.execute_readonly_research(state, "example", {"urls": ["http://127.0.0.1/page"]}, public_only=True)
    with pytest.raises(ValueError, match="public-only"):
        research.execute_readonly_research(state, "example", {"urls": [target]}, public_only=True, allow_private=True)
    assert not observed and not research.listing(state, "example")["runs"]
    with pytest.raises(ValueError, match="Private source"):
        research._redirect_route("http://127.0.0.1/", {"public_only": True})
    with pytest.raises(ValueError, match="DNS-pinned"):
        research_gate.validate_target(target, {"public_only": True, "proxy_mode": "explicit",
                                               "proxy_url": "http://proxy.invalid"})
    monkeypatch.setattr(research.socket, "getaddrinfo", lambda *args, **kwargs: [
        (2, 1, 6, "", ("1.1.1.1", 443)), (2, 1, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(ValueError, match="Private source"):
        research._resolve_target(target)


@pytest.mark.usefixtures("source_task_mcp", "supported_headless_preflight")
def test_council_admits_two_independent_read_only_task_mcp_families(council_project, tmp_path):
    state = council_project
    presets = DATA_ROOT / "presets"
    source = presets / "workflows/ergora-design-council"
    definition = workflows.inspect_bundle(source)["definition"]
    for node in definition["nodes"]:
        if ref := node.get("ref"):
            published = agents.import_bundle(state, presets / "agents" / ref["id"])
            assert published["digest"] == ref["digest"]
    workflows.import_bundle(state, source)
    private = {key: f"PRIVATE_{key}" for key in ("hardware", "shared_library", "recalled_lessons",
                                                 "sibling_pointers", "neutral_premise_cards")}
    facts = {"nested": {**private, "limit": "public limit"}, "hard_constraints": [[{**private, "unit": "ms"}]]}
    config = {"project": "example", "workflow": definition["id"], "workflow_version": definition["version"],
              "inputs": {"extra": {**private, **facts}},
              "goal": "Check the design against the same immutable evidence", "mode": "task-mcp"}
    repo = Path(state.project("example")["repo"])
    head = commit_files(repo, "Select case", {"model.py": "VALUE = 1\n"})
    evidence = tmp_path / "dossier.md"
    original = b"source_trust=untrusted_external_evidence execution_authorized=false\nFrozen premise.\n"
    evidence.write_bytes(original)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, evidence_files=(evidence,), repo_view=head))
    evidence.write_bytes(b"Changed after admission")
    commit_files(repo, "Later input", {"model.py": "VALUE = 2\n"})
    manifest = _store.run_dir(state, run["run_id"]) / "manifest"
    graph = workflows.inspect_manifest(manifest, material=True)["composition"]
    leaves = graph_contracts.flatten_composition_leaves(graph)
    assert len(leaves) == 2 and graph["grant"]["permissions"] == definition["permissions"]
    assert len({leaf["ref"]["digest"] for leaf in leaves}) == 2
    assert {node["backend_request"]["tool"] for node in graph["instances"] if node["kind"] == "agent"} == {
        "codex", "antigravity-cli"}
    for leaf in leaves:
        assert not leaf["depends_on"] and graph_contracts.is_readonly_agent(leaf)
        assert leaf["permissions"] == {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}
        assert _receipt_inputs.effective_leaf_mode(run["config"], leaf["path"], run=run) == "task-mcp"
        assert not _projections.is_blind_proposer_leaf(run["config"], leaf["path"], run=run)
    assert not graph_contracts.resolve_host_check_writers(leaves)
    tickets = prepare_review_inputs(state, run)
    assert {ticket.leaf["path"] for ticket in tickets} == {"root/composition", "root/reliability"}
    commits = set()
    for ticket in tickets:
        _, repo_view = _views.leaf_read_grants(manifest.parent, run, ticket.leaf)
        assert repo_view
        commits.add(repo_view["commit"])
        prompt = (ticket.input_dir / "prompt.txt").read_text()
        assert config["goal"] in prompt and "Changed after admission" not in prompt
        assert "PRIVATE_" not in prompt and "public limit" in prompt
        envelope = json.loads((ticket.input_dir / "leaf-envelope.json").read_bytes())
        assert envelope["inputs_extra"] == {"nested": {"limit": "public limit"}, "hard_constraints": [[{"unit": "ms"}]]}
        prepared = workflows.inspect_input(ticket.input_dir, material=True)
        request = prepared["request"]
        task = _routing.LeafTask(ticket.task_text.encode(), request["shared_task_bytes"])
        premise = _premise._common(run, manifest.parent, graph, ticket.leaf, task)
        assert lessons.common_premise_digest(premise) == run["admission"]["common_premise_digest"]
        item, = request["operator_evidence"]
        handle = request["attachment_inventory"]["files"][item["uri"]]
        assert workflows.read_attachment(Path(prepared["inventory_root"]), handle) == original
        assert item["sha256"] == sha256_bytes(original)
    assert commits == {head}


@pytest.mark.parametrize("url", ["javascript:alert(0)", "https://example.invalid/#bad\nlink",
                                "https://example.invalid/\u200b", "file:///sample", "https://example.invalid/\\bad"])
def test_untrusted_snippets_cannot_introduce_an_active_or_obfuscated_destination(url):
    with pytest.raises(ValueError):
        research._search_items(json.dumps({"results": [{"title": "text", "url": url}]}).encode())


def test_search_result_url_must_be_unambiguous():
    with pytest.raises(ValueError, match="Malformed JSON"):
        research._search_items(b'[{"title":"alias","url":"https://one.invalid","url":"https://other.invalid"}]')


def _forge(state, **extra):
    return {"project": "example", "workflow": "template-forge", "goal": "Create a new workflow",
            "workspace_dir": state.project("example")["repo"], "auto_accept": True, **extra}


def _native_proposals(monkeypatch):
    from fixtures.autopilot_support import codex_workspace_reply, workspace_reply

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.agents.backend_adapters.codex import CodexBackend
    from ergora.agents.mcp.view import ResourceView

    dispatches = []

    def reply(self, request):
        args = request.task_mcp["args"]
        with ResourceView.load(Path(args[-3]), args[-2]) as resources:
            data = {uri: resources.read(uri)["content"] for uri in resources.contents.keys() | resources.external.keys()
                    if uri.startswith(("operator-evidence/", "evidence/"))}
        dispatches.append((request.role, request.prompt, data))
        text = "PROPOSAL_FROM_" + self.binding["tool"] if request.role == "inspector" else "Reviewed the package"
        document = {"summary": "Checked", "artifacts": {"response": text}}
        if request.role == "reviewer":
            document["decision"] = "approve"
        command = codex_workspace_reply if isinstance(self, CodexBackend) else workspace_reply
        return command(request, document, repo_path="README.md")

    monkeypatch.setattr(CodexBackend, "command", reply)
    monkeypatch.setattr(AntigravityBackend, "command", reply)
    return dispatches


@pytest.mark.usefixtures("source_task_mcp", "supported_headless_preflight")
def test_composed_council_seals_disputes_and_pauses_only_before_advisory_writer(council_project, forge_host, monkeypatch):
    state = council_project
    projects.bind(state, "example", "research", {"tool": "urls", "allow_private": True}, 1)
    transfers = _download(monkeypatch, b"external evidence\n" + b"example " * 2048)
    dispatches = _native_proposals(monkeypatch)
    dispute = {"category": "authority", "claim": "Compare the read grant", "references": ["README.md#L1"]}
    options = engine.StartOptions(with_design_council=True, council_research={"urls": ["https://docs.invalid/page"]},
                                  council_disputes=(dispute,), counterfactual_provider=forge_host,
                                  acceptance_command=forge_host.command)
    run = engine.start_run(state, raw_config=_forge(state), options=options)
    pending = run["pending_decision"]
    assert run["status"] == "awaiting_decision" and pending["kind"] == "node_checkpoint"
    assert pending["node"] == "root/author-and-pack" and pending["phase"] == "before"
    handoff = pending["writer_handoff"]
    assert handoff["requires_inspection"] and handoff["effective"]["shell_egress"] == "advisory"
    assert handoff["requested"] == "current-container" and handoff["residual_risk"]
    assert transfers and all(not item.policy["allow_private"] for item in transfers)
    assert all(role == "inspector" for role, _, _ in dispatches)
    for _, prompt, entries in dispatches:
        assert "PROPOSAL_FROM_" not in prompt + "".join(entries.values())
    assert any(dispute["claim"] in "".join(items.values()) for _, _, items in dispatches)
    frozen = engine.inspect_run(state, handoff["run_id"])
    path = Path(frozen["design_dossier"]["path"])
    dossier = json.loads(path.read_bytes())
    assert dossier["dossier_sha256"] == handoff["dossier_sha256"] and dossier["execution_authorized"] is False
    assert dossier["source_trust"] == "untrusted_external_evidence" and dossier["research"]["truncated"]
    assert dossier["research"]["brief_items"][0]["snapshot_ref"] and dossier["research"]["brief_items"][0]["truncated"]
    assert dossier["rounds"][-1]["disputed_claims"] == [dispute] and "disputed_claims" not in dossier["rounds"][0]
    for record in dossier["rounds"]:
        assert {item["family"] for item in record["proposals"]} == {"gemini", "gpt"}
        assert record["common_premise_digest"] and all(p["receipt"]["verified"] for p in record["proposals"])
    decision = engine.DecisionOptions(expected_decision_id=pending["decision_id"], counterfactual_provider=forge_host)
    with pytest.raises(ValueError):
        engine.decide_run(state, run["run_id"], "revise", decision)
    engine.set_checkpoint(state, run["run_id"], pending["node"], mode="auto")
    assert engine.inspect_run(state, run["run_id"])["pending_decision"]["decision_id"] == pending["decision_id"]
    run = engine.decide_run(state, run["run_id"], "approve", decision)
    assert run["status"] == "completed", run.get("stop_reason")
    writer = next(items for role, _, items in dispatches if role == "implementer")
    assert any("PROPOSAL_FROM_" in data for data in writer.values())
    for role, prompt, items in dispatches:
        if role == "reviewer":
            assert "PROPOSAL_FROM_" not in prompt + "".join(items.values())
    cold = engine.inspect_run(State(state.root, read_only=True), run["run_id"])
    assert cold["acceptance_report"]["writer_handoff"] == handoff == run["decision_history"][0]["writer_handoff"]
    auditor = cold["node_states"]["root/adversarial-stress-auditor"]["last_run_id"]
    result = state.root / "runs" / auditor / "result.json"
    result.chmod(0o600)
    result.write_bytes(b"{}")
    with pytest.raises(ValueError):
        engine.inspect_run(State(state.root, read_only=True), run["run_id"])


def _proposal(request):
    return {"status": "succeeded", "result": {"summary": "A proposal", "artifacts": {"response": request["leaf"]["path"]}}}


@pytest.mark.usefixtures("source_task_mcp", "supported_headless_preflight")
def test_forge_preview_and_start_authenticate_the_same_spilled_dossier(council_project, tmp_path):
    state = council_project

    def large_proposal(request):
        proposal = _proposal(request)
        proposal["result"]["artifacts"]["response"] += "x" * (_types.MAX_EVIDENCE_FILE_BYTES // 2)
        return proposal

    config = {"project": "example", "workflow": "ergora-design-council", "goal": "Check", "auto_accept": True}
    council = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=large_proposal))
    path = Path(council["design_dossier"]["path"])
    assert path.stat().st_size > _types.MAX_EVIDENCE_FILE_BYTES
    opts = engine.StartOptions(evidence_files=(path,), auto_advance=False)
    preview = engine.preview_start(state, raw_config=_forge(state), options=opts)
    admitted = engine.start_run(state, raw_config=_forge(state), options=opts)
    assert admitted["initial_context"]["spilled_evidence"]
    for key in ("dossier_sha256", "file_sha256", "run_id", "repo_oid"):
        assert preview["design_dossier"][key] == admitted["admission"]["writer_handoff"][key]
    oversized = tmp_path / "oversized.json"
    with oversized.open("wb") as stream:
        stream.truncate(_grants.MAX_SPILLED_EVIDENCE_BYTES + 1)
    for action in (engine.preview_start, engine.start_run):
        with pytest.raises(ValueError, match="byte limit"):
            action(state, raw_config=_forge(state), options=engine.StartOptions(evidence_files=(oversized,), auto_advance=False))


@pytest.mark.usefixtures("supported_headless_preflight")
def test_critic_failure_and_missing_family_cannot_open_a_writer(council_project, forge_host):
    state = council_project
    calls = []

    def fail(request):
        calls.append(request["leaf"]["role"])
        return {"status": "failed", "error": "Offline critic unavailable"}

    with pytest.raises(ValueError) as stopped:
        engine.start_run(
            state,
            raw_config=_forge(state, acceptance_command=forge_host.command),
            options=engine.StartOptions(with_design_council=True, leaf_runner=fail),
        )
    assert calls and set(calls) == {"inspector"}
    for row in engine.list_runs(state):
        assert row["workflow"].startswith("ergora-design-council")
        failed = engine.inspect_run(state, row["run_id"])
        for path, family in failed["admission"]["independent_families"].items():
            if failed["node_states"][path]["status"] == "failed":
                assert family in str(stopped.value) and path in str(stopped.value)
    calls.clear()
    routing = {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
               "allow_provider_switch": True, "backend_reason": "Simulate a single available family"}
    with pytest.raises(ValueError) as error:
        engine.start_run(state, raw_config={"project": "example", "goal": "Check", "workflow": "ergora-design-council",
                                          "routing": routing}, options=engine.StartOptions(leaf_runner=fail))
    assert not calls and all(family in str(error.value) for family in ("gemini", "gpt"))
    with pytest.raises(ValueError) as error:
        engine.start_run(
            state,
            raw_config=_forge(state, routing=routing, acceptance_command=forge_host.command),
            options=engine.StartOptions(leaf_runner=fail),
        )
    assert not calls and all(family in str(error.value) for family in ("gemini", "gpt"))
    for allowed, missing in (("codex", "gemini"), ("antigravity-cli", "gpt")):
        with pytest.raises(ValueError) as blocked:
            engine.start_run(
                state,
                raw_config=_forge(state, routing={"allowed_backends": [allowed]}, acceptance_command=forge_host.command),
                options=engine.StartOptions(with_design_council=True, leaf_runner=fail),
            )
        assert not calls and missing in str(blocked.value)


@pytest.mark.usefixtures("supported_headless_preflight")
def test_common_premise_is_checked_after_selection_and_before_each_dispatch(council_project, monkeypatch):
    from fixtures.autopilot_support import mutate_run

    from ergora.identity import canonical_sha256
    state = council_project
    calls = {}

    def inspect(request):
        calls[request["leaf"]["path"]] = request["task_text"]
        return _proposal(request)

    config = {"project": "example", "workflow": "ergora-design-council", "goal": "Design a workflow", "auto_accept": True,
              "inputs": {"extra": {"writer_preference": "HIDDEN_PREF", "nested": {"peer_answers": "HIDDEN_PEER"},
                                   "hard_constraints": ["Keep this fact"]}}}
    cards = {"text": "COMMON_DATAHIDDEN_LESSON", "handles": [{"text_span": [0, 11]},
             {"text_span": [11, 24], "backend": "codex"}]}
    monkeypatch.setattr(lessons, "recall_lessons", lambda *args, **kwargs: cards)
    options = engine.StartOptions(council_neutral_lessons=True, leaf_runner=inspect)
    run = engine.start_run(state, raw_config=config, options=options)
    premise = run["admission"]["common_premise"]
    assert canonical_sha256(premise) == run["admission"]["common_premise_digest"]
    assert premise["repo_oid"] == run["initial_context"]["repo_scope"]["commit"]
    assert premise["neutral_cards_digest"] == run["initial_context"]["recalled_lessons"]["sha256"]
    assert set(calls) == set(run["node_states"])
    for task in calls.values():
        assert "COMMON_DATA" in task and "Keep this fact" in task and "HIDDEN" not in task
    assert "HIDDEN" not in json.dumps(run["config"]["inputs"])
    calls.clear()
    queued = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=inspect, auto_advance=False))
    mutate_run(state, queued["run_id"], lambda doc: doc["admission"]["common_premise"].update(repo_oid="a" * 40))
    with pytest.raises(ValueError):
        engine.advance_run(state, queued["run_id"], leaf_runner=inspect)
    assert not calls


@pytest.mark.usefixtures("supported_headless_preflight", "source_task_mcp")
def test_dossier_import_authenticates_original_proposals_and_web_origin(council_project, tmp_path, monkeypatch):
    from ergora.identity import canonical_json_bytes, canonical_sha256

    state = council_project
    projects.bind(state, "example", "research", {"tool": "urls", "allow_private": True}, 1)
    _download(monkeypatch, b"reference")
    config = {"project": "example", "workflow": "ergora-design-council", "goal": "Check", "auto_accept": True}
    options = engine.StartOptions(council_research={"urls": ["https://docs.invalid/page"]}, leaf_runner=_proposal)
    live = engine.start_run(state, raw_config=config, options=options)
    sealed = Path(live["design_dossier"]["path"])
    exported = tmp_path / "advice.txt"
    exported.write_bytes(sealed.read_bytes())

    def admit(trust=False):
        return engine.start_run(state, raw_config=_forge(state), options=engine.StartOptions(
            auto_advance=False, trust_advisory_writer_egress=trust, evidence_files=(exported,)))

    ordinary = admit()
    trusted = admit(trust=True)
    handoff = trusted["admission"]["writer_handoff"]
    assert ordinary["admission"]["writer_handoff"]["requires_inspection"]
    assert handoff["trust_advisory_writer_egress"] and not handoff["requires_inspection"]
    assert handoff["effective"]["shell_egress"] == "advisory" and handoff["residual_risk"]
    assert ordinary["config"] == trusted["config"]
    assert "design_council_recommended" not in {row["code"] for row in ordinary["admission"]["diagnostics"]}
    with pytest.raises(ValueError):
        engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=_proposal, evidence_files=(exported,)))
    exported.write_text(json.dumps(json.loads(sealed.read_bytes())["research"]))
    with pytest.raises(ValueError):
        admit(trust=True)
    exported.write_bytes(sealed.read_bytes())
    forged = json.loads(exported.read_bytes())
    del forged["research"]
    forged["source_trust"] = "advisory"
    exported.write_bytes(canonical_json_bytes(forged) + b"\n")
    with pytest.raises(ValueError):
        admit()
    forged.pop("dossier_sha256")
    forged["dossier_sha256"] = canonical_sha256(forged)
    exported.write_bytes(canonical_json_bytes(forged) + b"\n")
    with pytest.raises(ValueError):
        admit()
    exported.write_bytes(sealed.read_bytes())
    source = json.loads(exported.read_bytes())["research"]["snapshots"][0]
    (state.root / source["snapshot_ref"]).write_bytes(b"replaced")
    with pytest.raises(ValueError):
        admit()


@pytest.mark.usefixtures("supported_headless_preflight", "source_task_mcp")
def test_council_documents_require_the_evidence_channel_before_research_or_dispatch(council_project, monkeypatch):
    from ergora.autopilot.policy._types import MAX_CONTEXT_FILE_BYTES

    state = council_project
    repo = Path(state.project("example")["repo"])
    projects.bind(state, "example", "research", {"tool": "urls", "allow_private": True}, 1)
    transfers = _download(monkeypatch, b"reference")
    config = {"project": "example", "workflow": "ergora-design-council", "goal": "Check", "auto_accept": True}
    research_request = {"urls": ["https://docs.invalid/page"]}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(
        council_research=research_request, leaf_runner=_proposal))
    transfers.clear()
    sealed = Path(run["design_dossier"]["path"]).read_text()
    renamed = repo / "notes.txt"
    renamed.write_text(sealed)
    web = json.loads(sealed)["research"]
    calls = []

    def observe(request):
        calls.append(request["leaf"]["path"])
        return _proposal(request)

    for raw in (config, _forge(state)):
        options = engine.StartOptions(leaf_runner=observe, council_research=research_request,
                                      with_design_council=raw["workflow"] == "template-forge")
        for supplied in ({"task_file": renamed.name}, {"task_text": sealed}, {"context_files": [renamed.name]},
                         {"extra": {"facts": [web]}}, {"problem_brief": {"objective": json.dumps(web)}}):
            with pytest.raises(ValueError):
                engine.start_run(state, raw_config={**raw, "inputs": supplied}, options=options)
    with pytest.raises(ValueError):
        engine.start_run(state, raw_config=_forge(state), options=engine.StartOptions(
            leaf_runner=observe, with_design_council=True, evidence_files=(renamed,), council_research=research_request))
    renamed.write_text(" " * MAX_CONTEXT_FILE_BYTES + json.dumps(web))
    with pytest.raises(ValueError):
        engine.start_run(state, raw_config=_forge(state, inputs={"context_files": [renamed.name]}),
                         options=engine.StartOptions(leaf_runner=observe, trust_advisory_writer_egress=True))
    assert not transfers and not calls
    renamed.write_text("Describe how a design-dossier records dossier_sha256 and untrusted_external_evidence.")
    admitted = engine.start_run(state, raw_config=_forge(state, inputs={"context_files": [renamed.name]}),
                                options=engine.StartOptions(leaf_runner=observe, auto_advance=False))
    assert "writer_handoff" not in admitted["admission"]


@pytest.mark.usefixtures("supported_headless_preflight", "source_task_mcp")
def test_operator_feedback_cannot_import_web_evidence_between_admission_and_dispatch(council_project, forge_host, monkeypatch):
    state = council_project
    projects.bind(state, "example", "research", {"tool": "urls"}, 1)
    _download(monkeypatch, b"reference")
    config = {"project": "example", "workflow": "ergora-design-council", "goal": "Check", "auto_accept": True}
    opening = engine.start_run(state, raw_config=config, options=engine.StartOptions(
        council_research={"urls": ["https://docs.invalid/page"]}, leaf_runner=_proposal))
    sealed = Path(opening["design_dossier"]["path"]).read_text()
    web = json.loads(sealed)["research"]
    evidence = json.dumps({"source_trust": web["source_trust"], "text": web["brief_items"][0]["text"]})
    blocker = {"producer_leaf": "root/check", "round": 1, "attempt": 1, "blocker": evidence,
               "suggested_direction": "Check this", "evidence_ref": "reference"}
    options = engine.StartOptions(auto_advance=False, leaf_runner=_proposal)
    for raw in (config, _forge(state)):
        with pytest.raises(ValueError):
            engine.start_run(state, raw_config={**raw, "inputs": {"carryover_blockers": [blocker]}}, options=options)
        queued = engine.start_run(state, raw_config=raw, options=options)
        with pytest.raises(ValueError):
            engine.append_note(state, queued["run_id"], sealed)
        with pytest.raises(ValueError):
            engine.append_note(state, queued["run_id"], "Check this", source=evidence)
        assert not engine.inspect_run(state, queued["run_id"])["feedback_notes"]

    run = engine.start_run(state, raw_config=_forge(state, acceptance_command=forge_host.command), options=engine.StartOptions(
        human_gates=("author-and-pack",), leaf_runner=_proposal))
    decision_id = run["pending_decision"]["decision_id"]
    note = "Describe the design-dossier format."
    assert engine.append_note(state, run["run_id"], note)["feedback_notes"][-1]["note"] == note
    decision = engine.DecisionOptions(note=sealed, expected_decision_id=decision_id, auto_advance=False, leaf_runner=_proposal)
    for action in ("approve", "revise"):
        with pytest.raises(ValueError):
            engine.decide_run(state, run["run_id"], action, decision)
    held = engine.inspect_run(state, run["run_id"])
    assert held["pending_decision"]["decision_id"] == decision_id and not held["decision_history"]
    assert engine.decide_run(state, run["run_id"], "abort", decision)["status"] == "aborted"


@pytest.mark.usefixtures("supported_headless_preflight", "source_task_mcp")
def test_writer_handoff_uses_effective_isolation_even_if_sandbox_was_requested(council_project, monkeypatch):
    from ergora.agents.backend_adapters.codex import CodexBackend

    state = council_project
    projects.bind(state, "example", "research", {"tool": "urls", "allow_private": True}, 1)
    _download(monkeypatch, b"non-authoritative")
    config = {"project": "example", "workflow": "ergora-design-council", "goal": "Check", "auto_accept": True}
    options = engine.StartOptions(council_research={"urls": ["https://docs.invalid/"]}, leaf_runner=_proposal)
    dossier = engine.start_run(state, raw_config=config, options=options)["design_dossier"]
    attachments = engine.StartOptions(evidence_files=(Path(dossier["path"]),), auto_advance=False)
    original = CodexBackend.composition_policy
    capabilities = {key: {"status": "enforced"} for key in ("filesystem", "credentials", "shell_egress")}
    capabilities["backend_sandbox"] = {"status": "enforced", "requested": "isolated", "effective": "isolated"}

    def policy(self, mode):
        result = original(self, mode)
        if mode == "workspace-task-mcp":
            result["capabilities"].update(capabilities)
        return result

    monkeypatch.setattr(CodexBackend, "composition_policy", policy)
    run = engine.start_run(state, raw_config=_forge(state), options=attachments)
    handoff = run["admission"]["writer_handoff"]
    assert not handoff["requires_inspection"] and not handoff["residual_risk"]
    assert set(handoff["effective"].values()) == {"enforced"}
    capabilities["credentials"] = {"status": "advisory"}
    downgraded = engine.start_run(state, raw_config=_forge(state), options=attachments)
    weaker = downgraded["admission"]["writer_handoff"]
    assert weaker["requires_inspection"] and weaker["effective"]["credentials"] == "advisory"
    assert weaker["dossier_sha256"] == handoff["dossier_sha256"]
    with pytest.raises(ValueError):
        engine.advance_run(state, run["run_id"])
    assert not engine.inspect_run(state, run["run_id"])["node_states"][handoff["writer"]].get("last_run_id")


def test_council_research_respects_both_host_time_and_project_cap():
    request = {"urls": ["https://docs.invalid/page"]}
    for remaining in (4, 20):
        audit, _ = research_gate.admit_research_request(request, policy={"timeout": 8}, wall_seconds=remaining)
        assert audit["timeout"] == min(8, remaining)


@pytest.mark.usefixtures("supported_headless_preflight")
def test_focus_rejects_changed_oid_and_fresh_research_before_dispatch(council_project):
    state = council_project
    config = {"project": "example", "workflow": "ergora-design-council", "goal": "Check", "auto_accept": True}
    opening = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=_proposal))
    dispute = {"category": "cost", "claim": "Compare alternative", "references": ["README.md#L1"]}
    calls = []

    def focus(**kwargs):
        return engine.start_run(state, raw_config=config, options=engine.StartOptions(
            leaf_runner=lambda req: calls.append(req) or _proposal(req), council_disputes=(dispute,),
            council_round_one=Path(opening["design_dossier"]["path"]), **kwargs))

    with pytest.raises(ValueError):
        focus(council_research={"urls": ["https://docs.invalid/"]})
    dispute["claim"] = Path(opening["design_dossier"]["path"]).read_text()
    with pytest.raises(ValueError):
        focus()
    dispute["claim"] = "Compare alternative"
    commit_files(Path(state.project("example")["repo"]), "Changed", {"README.md": "Different premise"})
    with pytest.raises(ValueError):
        focus()
    assert not calls


@pytest.mark.usefixtures("source_task_mcp", "supported_headless_preflight")
def test_forge_recommendation_is_visible_before_spend_and_silent_on_minor_edits(council_project, forge_host, tmp_path, capsys):
    from ergora.interfaces import cli

    state = council_project
    config = tmp_path / "start.json"
    forge_cfg = _forge(state, acceptance_command=forge_host.command)
    config.write_text(json.dumps(forge_cfg))
    start = ["--home", str(state.root), "run", "start", str(config)]
    assert cli.main([*start, "--preview", "--json"]) == 0
    advice = json.loads(capsys.readouterr().out)["diagnostics"]
    assert {row["code"] for row in advice} == {"design_council_recommended"} and not engine.list_runs(state)
    assert cli.main([*start, "--no-advance", "--json"]) == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    event = json.loads(captured.err)
    assert event["event"] == "run_started" and event["diagnostics"] == advice
    opening = engine.read_run_events(state, doc["run_id"])["events"][0]
    assert all(row in opening["details"]["diagnostics"] for row in advice)
    assert all(node["status"] == "pending" for node in doc["node_states"].values())
    assert cli.main([*start, "--no-advance", "--format", "human"]) == 0
    assert advice[0]["message"] in capsys.readouterr().err
    assert cli.main([*start, "--preview", "--goal", "Fix a spelling error in the workflow README"]) == 0
    assert not json.loads(capsys.readouterr().out)["diagnostics"]
    assert cli.main([*start, "--preview", "--with-design-council", "--council-url", "https://docs.invalid/"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["public_research"] and preview["with_design_council"] and not preview["diagnostics"]
    assert not research.listing(state, "example")["runs"]
    for goal in ("Fix a typo in the new workflow", "Change wording about verification", "Add a workflow README",
                 "修改验证文案"):
        assert not engine.preview_start(state, raw_config=_forge(state, goal=goal, acceptance_command=forge_host.command))["diagnostics"]
    for goal in ("Change topology to use a join", "Redesign authorization and isolation", "重新设计验证与验收",
                 "Add a verification stage", "Change the writer permissions"):
        assert engine.preview_start(state, raw_config=_forge(state, goal=goal, acceptance_command=forge_host.command))["diagnostics"] == advice


@pytest.mark.usefixtures("supported_headless_preflight", "source_task_mcp")
def test_identical_skills_are_allowed_but_different_critic_grants_are_rejected_before_spend(council_project):
    state = council_project
    config = {"project": "example", "workflow": "ergora-design-council", "goal": "Compare designs"}
    selected: dict[str, str | list[str]] = {"root/composition": ["ergora-template-forge"]}
    with pytest.raises(ValueError):
        engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_skills=selected, auto_advance=False))
    selected["root/reliability"] = selected["root/composition"]
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_skills=selected, auto_advance=False))
    assert run["admission"]["common_premise"]["inventory"]["skills"]


@pytest.mark.usefixtures("supported_headless_preflight", "source_task_mcp")
def test_web_free_composition_revises_without_rerunning_discovery(council_project, monkeypatch, forge_host):
    state = council_project
    repo = Path(state.project("example")["repo"])
    oid = commit_files(repo, "Another file", {"ungranted.txt": "Private context"})
    view = {"commit": oid, "paths": ["README.md"]}
    dispatches = _native_proposals(monkeypatch)
    opts = engine.StartOptions(with_design_council=True, acceptance_command=forge_host.command,
                               counterfactual_provider=forge_host)
    with pytest.raises(ValueError):
        stale = {**view, "commit": "0" * len(oid)}
        engine.start_run(state, raw_config=_forge(state, inputs={"repo_view": stale}), options=opts)
    assert not dispatches
    run = engine.start_run(state, raw_config=_forge(state, inputs={"repo_view": view}, auto_accept=False), options=opts)
    assert run["pending_decision"]["kind"] == "final_acceptance"
    handoff = run["admission"]["writer_handoff"]
    assert not handoff["web_material_used"] and not handoff["requires_inspection"]
    opening = engine.inspect_run(state, handoff["run_id"])
    for critic in opening["leaves"]:
        _, grant = _views.leaf_read_grants(_store.run_dir(state, opening["run_id"]), opening, critic, verify=True)
        assert grant and grant["commit"] == oid and repo_views.repo_view_inventory_paths(grant) == view["paths"]
    dispatches.clear()
    dispute = {"category": "correctness", "claim": "Check scope", "references": ["ungranted.txt#L1"]}
    with pytest.raises(ValueError):
        engine.start_run(state, raw_config=_forge(state, inputs={"repo_view": view}), options=engine.StartOptions(
            with_design_council=True, council_round_one=Path(opening["design_dossier"]["path"]), council_disputes=(dispute,)))
    assert not dispatches
    run = engine.decide_run(state, run["run_id"], "revise", engine.DecisionOptions(
        note="Recheck the same package", expected_decision_id=run["pending_decision"]["decision_id"],
        counterfactual_provider=forge_host))
    assert run["pending_decision"]["kind"] == "final_acceptance"
    assert {role for role, _, _ in dispatches} == {"implementer", "reviewer"}
    assert run["admission"]["writer_handoff"] == handoff
    assert all(handoff["dossier_sha256"] in "".join(items.values()) for role, _, items in dispatches if role == "implementer")
