"""Task MCP grant-dependent discovery, read-only outlines and ephemeral attempt telemetry."""

import asyncio
import json
import time
from pathlib import Path

import pytest
from fixtures.task_mcp_support import external_grant, make_scoped, run_client, stdio_session

import ergora.agents.mcp.server as task_mcp
from ergora.agents.mcp.audit import summarize_read_coverage, verify_native, verify_reads
from ergora.agents.mcp.scope import freeze
from ergora.agents.mcp.server import launch as launch_server
from ergora.evidence import experiments, mcp_cleanup
from ergora.identity import canonical_sha256, sha256_bytes
from ergora.runtime.budget_clock import LeafClock
from ergora.storage.artifacts import LocalReadOnlyArtifactStore

scoped = pytest.fixture(make_scoped)


@pytest.mark.parametrize("handshake", [True, False])
def test_clock_notice_over_stdio_is_once_and_outside_frozen_receipts(scoped, tmp_path, source_task_mcp, handshake):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    _, _, scope = scoped
    audit = tmp_path / "native.jsonl"
    notices = []
    clock = LeafClock.sample(100, time.monotonic() - 85, time.time() - 85)
    config = launch_server(scope, audit, clock=clock)
    assert mcp_cleanup.launch_scope(config) == (Path(scope["path"]), scope["sha256"], audit)

    async def exercise(stderr):
        received = asyncio.Event()

        async def observe(params):
            notices.append(params.data)
            received.set()

        async with (
            stdio_client(StdioServerParameters(**config), errlog=stderr) as (reader, writer),
            ClientSession(reader, writer, logging_callback=observe) as client,
        ):
            if handshake:
                await client.initialize()
                await asyncio.wait_for(received.wait(), timeout=3)
            else:
                await client.discover()
            await client.list_tools()
            for _ in range(2):
                result = await client.call_tool("list", {})
                assert not result.is_error
                if notice := (result.meta or {}).get("ergora/clock"):
                    notices.append(notice)

    run_client(exercise, tmp_path / "stdio.stderr")
    notice, = notices
    assert notice.keys() == {"remaining_seconds", "deadline_utc"}
    assert notice["deadline_utc"] == clock.deadline_utc and 0 <= notice["remaining_seconds"] <= 15
    assert sha256_bytes(Path(scope["path"]).read_bytes()) == scope["sha256"]
    assert b"deadline_utc" not in audit.read_bytes()
    assert verify_native(audit, scope["sha256"])["ready"]


@pytest.mark.parametrize(("seconds", "threshold"), [(600, 120), (900, 180), (1800, 180)])
def test_clock_notice_waits_for_both_inclusive_limits(seconds, threshold, monkeypatch):
    from types import SimpleNamespace

    clock = LeafClock.sample(seconds, 0, 0)
    tick = seconds - threshold - 1
    messages = []

    async def send(level, data):
        messages.append((level, data))

    async def sleep(delay):
        nonlocal tick
        assert not messages and delay == 1
        tick += delay

    monkeypatch.setattr(task_mcp, "time", SimpleNamespace(monotonic=lambda: tick))
    monkeypatch.setattr(task_mcp, "asyncio", SimpleNamespace(sleep=sleep))
    asyncio.run(task_mcp._notify_clock(SimpleNamespace(send_log_message=send), clock))
    assert messages == [("info", {"remaining_seconds": threshold, "deadline_utc": clock.deadline_utc})]


@pytest.mark.parametrize("uri", ["packet/head/src/example.py", "context/0000"])
def test_outline_uses_only_granted_files_without_delivery_credit(scoped, tmp_path, source_task_mcp, uri):
    _, prepared, _ = scoped
    raw = b"class Model:\n    def forward(self):\n        return 7\n"
    root, tables = tmp_path / "source", tmp_path / "tables"
    root.mkdir()
    name = "1" * 40
    (root / name).write_bytes(raw)
    (root / name).chmod(0o400)
    if uri.startswith("packet/"):
        grant = {"root": str(root), "git_object": name, "commit": "a" * 40, "packet_sha256": "b" * 64,
                 "size": len(raw), "sha256": sha256_bytes(raw)}
        expected = ["list", "outline", "read"]
    else:
        handle = LocalReadOnlyArtifactStore().register(root, name, media_type="text/plain", block_table_dir=tables,
                                                       provenance={"source": "example.py"}, sealed_readonly=True)
        grant = {"handle": handle, "grant_root": str(root), "block_table_dir": str(tables)}
        expected = ["list", "outline", "query", "read"]
    run_id = "c" * 32
    path, audit = tmp_path / f"{run_id}.scope.json", tmp_path / f"{run_id}.mcp-native.jsonl"
    scope = freeze(prepared, run_id, path, external_artifacts={uri: grant})

    async def exercise(stderr):
        async with stdio_session(launch_server(scope, audit), stderr) as session:
            assert sorted(session.tools) == expected
            assert "experiments/" not in session.tools["list"].description
            assert "Markdown" in session.tools["read"].description
            outline = session.tools["outline"].description
            assert all(term in outline for term in ("large code files", "before read", "start_line/end_line", uri.split("/")[0]))
            assert ("256 KiB" if uri.startswith("packet/") else "8 MiB") in outline
            result = await session.call("outline", path=uri)
            assert [row["name"] for row in result["symbols"]] == ["Model", "Model.forward"]
            for denied in ("packet/head/other.py", "packet/head/../src/example.py", "context/0001", "context/../example.py"):
                assert "authorized" in await session.error("outline", path=denied)

    run_client(exercise, tmp_path / "stdio.stderr")
    assert verify_native(audit, scope["sha256"])["ready"]
    document = json.loads(path.read_bytes())
    observed = set()
    assert verify_reads(document, audit.read_bytes(), observed_uris=observed)["attachments"] == {}
    assert not observed
    report = summarize_read_coverage(document, audit.read_bytes(), delivered_output_digests=frozenset())
    assert report["tool_counts"]["outline"] == 1
    assert report["server_issued_covered_bytes"] == report["native_matched_covered_bytes"] == 0
    events = mcp_cleanup.parse_audit_events(audit.read_bytes(), "test")
    event, = [row for row in events if row.get("tool") == "outline" and row["success"]]
    event["operation"]["uri"] = "context/0001"
    event["operation_sha256"] = canonical_sha256(event["operation"])
    with pytest.raises(ValueError, match="Outline differs"):
        verify_reads(document, json.dumps(event).encode())
    with pytest.raises(ValueError, match="Outline differs"):
        summarize_read_coverage(document, json.dumps(event).encode())


def test_query_guides_evidence_search_and_range_reads_over_stdio(scoped, tmp_path, source_task_mcp):
    _, prepared, _ = scoped
    uri = "evidence/0000"
    (tmp_path / "log").write_bytes(b"step=4\n" + b"x" * 65_537)
    grant = external_grant(tmp_path, tmp_path / "tables", "log")
    scope = freeze(prepared, "d" * 32, tmp_path / "log.json", external_artifacts={uri: grant})

    async def exercise(stderr):
        async with stdio_session(launch_server(scope, tmp_path / "log.jsonl"), stderr) as session:
            args = {"adapter": "structured_filter", "query": {"mode": "lines"}}
            directory = await session.error("query", uri="evidence", **args)
            for hint in (session.tools["query"].description, directory):
                assert all(term in hint for term in ("list()", "external_artifact", "sqlite_ro", "structured_filter",
                                                    "read(path=", "grep", "outline"))
            entry, = await session.files(path="evidence")
            assert entry["uri"] == uri and entry["kind"] == "external_artifact"
            malformed = await session.error("query", uri=uri, adapter="structured_filter", query="step")
            assert 'query object' in malformed and '"mode":"regex"' in malformed
            assert "structured_filter" in await session.error("query", uri=uri, adapter="sqlite_ro", query="SELECT 1")
            oversized = await session.error("query", uri=uri, **args)
            assert "read(path=" in oversized and "offset" in oversized
            assert (await session.read(uri, offset=0, max_bytes=7))["content"] == "step=4\n"

    run_client(exercise, tmp_path / "stdio.stderr")


def test_experiment_listing_describes_only_a_mounted_catalog(scoped, tmp_path, source_task_mcp):
    _, prepared, _ = scoped
    index = {"kind": experiments.KIND, "audience": "blind_reviewer", "run_id": "a" * 32,
             "experiments": {"r3/m2": {"manifest_sha256": "b" * 64}}}
    (tmp_path / "catalog").write_text(json.dumps(index))
    (tmp_path / "catalog").chmod(0o400)
    grant = external_grant(tmp_path, tmp_path / "tables", "catalog", sealed_readonly=True)
    scope = freeze(prepared, "b" * 32, tmp_path / "experiment.json", external_artifacts={"experiments": grant})

    async def exercise(stderr):
        async with stdio_session(launch_server(scope, tmp_path / "native.jsonl"), stderr) as session:
            assert "experiments/" in session.tools["list"].description
            assert await session.files(path="experiments/") == [{"uri": "experiments/r3", "kind": "directory"}]

    run_client(exercise, tmp_path / "stdio.stderr")


@pytest.mark.parametrize("provider,env,host,method,field", [
    ("serper", {"SERPER_API_KEY": "first", "GOOGLE_CSE_API_KEY": "second", "GOOGLE_CSE_CX": "cx-id"},
     "google.serper.dev", "POST", "organic"),
    ("google_cse", {"GOOGLE_CSE_API_KEY": "second", "GOOGLE_CSE_CX": "cx-id", "TAVILY_API_KEY": "third"},
     "customsearch.googleapis.com", "GET", "items"),
    ("tavily", {"GOOGLE_CSE_API_KEY": "partial", "TAVILY_API_KEY": "third", "SEARXNG_URL": "https://search.example"},
     "api.tavily.com", "POST", "results"),
    ("searxng", {"SEARXNG_URL": "https://search.example/search"}, "search.example", "GET", "results"),
    ("github", {}, "api.github.com", "GET", "items"),
])
def test_public_search_provider_selection_and_bounds(monkeypatch, provider, env, host, method, field):
    import io
    import socket

    from ergora.agents.mcp import web_search
    from ergora.storage import urls

    calls = []
    public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: public)
    row = {"url": "https://docs.example/", "title": "Public", "snippet": "语" * 10000}
    raw = json.dumps({field: [row, row, {**row, "url": "http://localhost/"}, {**row, "snippet": ["unexpected"]},
                              {**row, "snippet": next(iter(env.values()), "语" * 600)}]}).encode()

    class Pinned:
        def __init__(self, addresses):
            assert addresses == public

        def open(self, request, timeout):
            assert 0 < timeout <= 15
            calls.append((request.host, request.get_method()))
            assert "public" in str(request.data or request.full_url)
            return io.BytesIO(raw)

    monkeypatch.setattr(urls, "pinned_opener", Pinned)
    result = web_search.search("public", "github", limit=4096, env=env)
    assert calls == [(host, method)] and result["provider"] == provider
    assert result["source_trust"] == "untrusted_external_evidence" and not result["execution_authorized"]
    assert [hit["url"] for hit in result["results"]] == [row["url"]]
    assert len(json.dumps(result, indent=2).encode()) <= 4096
    raw = b" " * (web_search._MAX_BODY + 1)
    with pytest.raises(ValueError, match="too large"):
        web_search.search("public", "github", limit=4096, env=env)


@pytest.mark.parametrize("source,payload", [
    ("issues", {"items": [{"html_url": "https://docs.example/", "title": "Issue", "body": "Notes"}]}),
    ("pypi", {"info": {"name": "Package", "summary": "Notes", "package_url": "https://docs.example/"}}),
    ("arxiv", b'<feed xmlns="urn:atom"><entry><id>https://docs.example/</id><title>Paper</title><summary>Notes</summary></entry></feed>'),
    ("wikipedia", ["public", ["Wiki"], ["Notes"], ["https://docs.example/"]]),
    ("duckduckgo", {"Heading": "Answer", "AbstractURL": "https://docs.example/", "AbstractText": "Notes"}),
])
def test_public_search_zero_key_sources(monkeypatch, source, payload):
    from ergora.agents.mcp import web_search

    monkeypatch.setattr(web_search, "_read", lambda *_: payload if isinstance(payload, bytes) else json.dumps(payload))
    response = web_search.search("public", source, limit=4096, env={})
    hit, = response["results"]
    assert response["provider"] == source and hit["snippet"] == "Notes" and hit["url"] == "https://docs.example/"


@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]", "169.254.169.254", "10.0.0.1", "[::ffff:192.168.0.2]",
                                  "[fe80::1]", "localhost", "mixed.example", "user@search.example"])
def test_public_search_blocks_non_public_targets_and_mixed_answers(monkeypatch, host):
    import socket

    from ergora.agents.mcp import web_search
    from ergora.storage import urls

    def resolve(name, *args, **kwargs):
        assert name == "mixed.example"
        return [(0, 0, 0, "", (address, 443)) for address in ("8.8.8.8", "172.16.0.1")]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(urls, "pinned_opener", lambda *_: pytest.fail("Unsafe dial"))
    with pytest.raises(ValueError):
        web_search.search("public", "github", limit=4096, env={"SEARXNG_URL": f"https://{host}"})


@pytest.mark.parametrize("changes", [
    {"role": role} for role in ("reviewer", "inspector", "auditor", "verifier", "counterfactual", "measurement-reviewer", "unknown")
] + [{"stage": "review"}, {"review_requirement": "optional"}, {"required_host_check": "template-forge.counterfactual"},
     {"response_contract": "engineering-review-v1"}])
def test_public_search_denied_at_graph_and_invocation(changes):
    from ergora.agents.attempts import run_admission
    from ergora.definitions import graph_contracts

    permissions = {"read": [], "write": [], "shell": False, "network": ["web_search"]}
    leaf = {"kind": "agent", "role": "planner", "permissions": permissions, "path": "root/leaf", "ref": {}, **changes}
    with pytest.raises(ValueError, match="offline"):
        graph_contracts.verify_compiled_roles({"instances": [leaf]})
    with pytest.raises(ValueError, match="offline"):
        run_admission.check_restricted_permissions(permissions, "task-mcp", leaf=leaf)


def test_public_search_requires_frozen_grant_and_keeps_provider_credentials_host_side(scoped, tmp_path, source_task_mcp, monkeypatch):
    from fixtures.workflow_support import analysis_agent, definition, grant, write_bundle
    from fixtures.workflow_support import leaf as make_leaf

    from ergora.agents.attempts import run_admission
    from ergora.agents.mcp import search_host
    from ergora.agents.mcp.scope import verify_input_inventory
    from ergora.agents.mcp.view import ResourceView
    from ergora.autopilot.coordination import engine
    from ergora.definitions import workflows

    state, prepared, original = scoped
    leaf = next(row for row in prepared["composition"]["instances"] if row["path"] == prepared["request"]["instance"])
    with ResourceView.load(Path(original["path"]), original["sha256"]) as offline:
        assert "web_search" not in offline.document["tools"]
        with pytest.raises(ValueError, match="grant"):
            offline.web_search("public")
        forged = {**offline.document, "tools": [*offline.document["tools"], "web_search"]}
        with pytest.raises(ValueError):
            ResourceView(forged)
    leaf["permissions"]["network"] = ["web_search"]
    with pytest.raises(ValueError, match="offline"):
        freeze(prepared, "a" * 32, tmp_path / "denied")
    node = make_leaf("research", analysis_agent(state, tmp_path, "performance-analyst"))
    node["role"] = "performance-analyst"
    node["permissions"]["network"] = ["web_search"]
    workflow = definition("research", [node])
    workflow["permissions"] = node["permissions"]
    workflows.import_bundle(state, write_bundle(tmp_path / "workflow", workflow))
    config = {"project": "demo", "workflow": "research", "goal": "Find public documentation"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    route, = run["admission"]["routes"]
    assert route["mode"] == "task-mcp" and not run["leaves"][0]["readonly_safe"]
    projected = {"extra": {"leaf_projections": {"root/research": "reviewer_factual_manifest"}}}
    with pytest.raises(ValueError, match="must stay offline"):
        engine.start_run(state, raw_config={**config, "inputs": projected}, options=engine.StartOptions(auto_advance=False))
    source = tmp_path / "research-input"
    workflows.prepare_input(state.root, "research", "1.0.0", "root/research",
                            {**grant(), "permissions": node["permissions"]}, b"Find public documentation.", source, 30000)
    prepared = workflows.inspect_input(source, material=True)
    tools = ["list", "read", "web_search"]
    policy = run_admission.check_input(state, "demo", source)["policy"]
    assert policy["mode"] == "task-mcp" and policy["capabilities"]["task_mcp"]["tools"] == tools
    with pytest.raises(ValueError, match="network"):
        run_admission.check_input(state, "demo", source, mode="text-only")
    path = tmp_path / "search.scope.json"
    scope = freeze(prepared, "b" * 32, path, max_response_bytes=4096)
    audit = tmp_path / "native.jsonl"
    config = launch_server(scope, audit)
    secret = sha256_bytes(b"host-only-setting")

    def worker(data, settings, stop):
        assert not stop.is_set()
        assert settings == {"SERPER_API_KEY": secret}
        assert json.loads(data) == {"source": "github", "query": "public query", "limit": 4096}
        return b'{"provider":"serper","results":[]}'

    async def exercise(stderr):
        async with stdio_session(config, stderr) as session:
            tool = session.tools["web_search"]
            assert tool.annotations.read_only_hint and tool.annotations.open_world_hint
            assert "internal hostnames" in tool.description
            assert "512" in await session.error("web_search", query="语" * 200)
            assert (await session.call("web_search", query="public query"))["provider"] == "serper"

    monkeypatch.setattr(search_host, "_worker", worker)
    with search_host.host(scope["sha256"], {"SERPER_API_KEY": secret, "OTHER": "kept"}) as child:
        assert child == {"OTHER": "kept"}
        run_client(exercise, tmp_path / "stderr")
    assert verify_native(audit, scope["sha256"], expected_tools=tools)["ready"]
    assert secret not in str(config) + path.read_text() + audit.read_text() + (tmp_path / "stderr").read_text()
    assert "public query" not in audit.read_text()
    leaf = next(row for row in prepared["composition"]["instances"] if row["path"] == "root/research")
    leaf["permissions"]["network"] = []
    with pytest.raises(ValueError, match="search grant"):
        verify_input_inventory(prepared, json.loads(path.read_text()), path)


def test_public_search_worker_fails_closed_and_shuts_down(source_task_mcp):
    from ergora.agents.mcp import search_host

    digest = sha256_bytes(b"offline endpoint")
    with search_host.host(digest, {"SEARXNG_URL": "http://169.254.169.254"}) as child:
        assert child == {}
        with pytest.raises(ValueError, match="unavailable"):
            search_host.request(digest, "public", "github", 4096)
    with search_host.host(digest, {}) as child:
        assert child == {}


def test_public_search_reaps_a_blocked_worker_on_leaf_exit(monkeypatch, source_task_mcp):
    import signal
    import subprocess
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from ergora.agents.mcp import search_host

    started = threading.Event()
    workers = []
    popen = subprocess.Popen

    def blocked(command, **options):
        assert options["env"] == {"TAVILY_API_KEY": "host-only"}
        worker = popen([*command[:3], "-c", "import time; time.sleep(30)"], **options)
        workers.append(worker)
        started.set()
        return worker

    monkeypatch.setattr(subprocess, "Popen", blocked)
    digest = sha256_bytes(b"interrupted search")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with search_host.host(digest, {"TAVILY_API_KEY": "host-only", "OTHER": "excluded"}):
            result = pool.submit(search_host.request, digest, "public", "github", 4096)
            assert started.wait(timeout=3)
        with pytest.raises(ValueError, match="unavailable"):
            result.result(timeout=2)
    assert workers[0].returncode == -signal.SIGKILL
