"""Host-only research provenance and independent Task MCP design proposals."""

import json
from pathlib import Path

import pytest
from fixtures.autopilot_support import prepare_review_inputs
from fixtures.git_support import commit_files, init_git_repo

from ergora._paths import DATA_ROOT
from ergora.autopilot.coordination import engine
from ergora.autopilot.inputs import _receipt_inputs, _views
from ergora.autopilot.state import _projections, _store
from ergora.configuration import projects
from ergora.definitions import agents, graph_contracts, workflows
from ergora.identity import sha256_bytes
from ergora.improvement import research, research_gate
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
    config = {"project": "example", "workflow": definition["id"], "workflow_version": definition["version"],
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
        prepared = workflows.inspect_input(ticket.input_dir, material=True)
        request = prepared["request"]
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
