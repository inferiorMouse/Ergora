"""Task MCP grant-dependent discovery, read-only outlines and ephemeral attempt telemetry."""

import asyncio
import json
import os
import shutil
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
from fixtures.task_mcp_support import external_grant, make_scoped, run_client, seal_repo_view, stdio_session

import ergora.agents.mcp.server as task_mcp
from ergora.agents.mcp import search_host, web_search
from ergora.agents.mcp.audit import summarize_read_coverage, verify_native, verify_reads
from ergora.agents.mcp.scope import freeze
from ergora.agents.mcp.server import launch as launch_server
from ergora.agents.mcp.view import ResourceView
from ergora.evidence import experiments, git_commands, mcp_cleanup
from ergora.evidence.mcp_cleanup import SEARCH_AUTH_ENV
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


def test_tiered_clock_notice_emits_once_per_threshold_and_command_keeps_framing(monkeypatch):
    from ergora.agents.backend_adapters.base import Invocation
    from ergora.agents.backend_adapters.command import CommandBackend
    from ergora.autopilot.attempts import _agent_receipts
    from ergora.autopilot.policy import profiles

    now = 1000.0
    clock = LeafClock.sample(1000, now, 1000.0)
    sent: set[str] = set()
    monkeypatch.setattr(task_mcp, "time", type("T", (), {"monotonic": staticmethod(lambda: now)})())
    assert task_mcp._clock_tier_notice(clock, sent) is None
    now = 1500.0  # 50% remaining
    n50 = task_mcp._clock_tier_notice(clock, sent)
    assert n50 is not None and n50["remaining_seconds"] == 500.0
    assert task_mcp._clock_tier_notice(clock, sent) is None
    now = 1800.0  # 20% remaining
    n20 = task_mcp._clock_tier_notice(clock, sent)
    assert n20 is not None and n20["remaining_seconds"] == 200.0
    now = 1850.0  # <= 180s final threshold
    nf = task_mcp._clock_tier_notice(clock, sent)
    assert nf is not None and nf["remaining_seconds"] == 150.0
    assert task_mcp._clock_tier_notice(clock, sent) is None

    backend = CommandBackend({"tool": "command", "argv": ["echo"]}, {})
    req = Invocation(role="worker", prompt="body", cwd=Path("/tmp"), protocol=Path("/tmp/p"),
                     timeout=100, schema=None, leaf_clock=clock)
    _, stdin = backend.command(req)
    assert clock.deadline_utc in stdin

    incidents = _agent_receipts.normalize_environment_incidents([
        {"kind": "credential_error", "surface": "pi", "summary": "Key expired", "blocking": True},
        {"kind": "bogus", "surface": "mcp", "summary": "  silent   error  "},
        {"summary": ""},
        "invalid",
    ] * 10)
    assert len(incidents) == _agent_receipts.MAX_ENVIRONMENT_INCIDENTS
    assert incidents[0] == {"kind": "credential_error", "surface": "pi", "summary": "Key expired", "blocking": True}
    assert incidents[1] == {"kind": "other", "surface": "mcp", "summary": "silent error", "blocking": False}

    cfg = profiles.normalize_config({
        "schema_version": 1, "project": "demo", "workflow": "engineering-review",
        "budget": {"max_prompt_bytes": 524_288}, "goal": "check",
    })
    assert cfg["budget"]["max_prompt_bytes"] == 524_288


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
    assert len(json.dumps(result, separators=(",", ":")).encode()) <= 4096
    raw = b" " * (web_search._MAX_BODY + 1)
    with pytest.raises(ValueError, match="too large"):
        web_search.search("public", "github", limit=4096, env=env)


@pytest.mark.parametrize("provider,env,source,field", [
    ("serper", {"SERPER_API_KEY": "configured"}, "github", "organic"),
    ("google_cse", {"GOOGLE_CSE_API_KEY": "configured", "GOOGLE_CSE_CX": "cx"}, "github", "items"),
    ("tavily", {"TAVILY_API_KEY": "configured"}, "github", "results"),
    ("searxng", {"SEARXNG_URL": "https://search.example"}, "github", "results"),
    ("github", {}, "github", "items"),
    ("issues", {}, "issues", "items"),
    ("duckduckgo", {}, "duckduckgo", "AbstractURL"),
])
def test_public_search_empty_results(monkeypatch, provider, env, source, field):
    for payload in ({}, {field: []}, {field: None}, {field: {}}):
        raw = json.dumps(payload).encode()
        monkeypatch.setattr(web_search, "_read", lambda *args, raw=raw, **kwargs: raw)
        response = web_search.search("public", source, limit=4096, env=env)
        assert response == {"provider": provider, "source_trust": "untrusted_external_evidence",
                            "execution_authorized": False, "results": []}


@pytest.mark.parametrize("source,payload", [
    ("issues", {"items": [{"html_url": "https://docs.example/", "title": "Issue", "body": "Notes"}]}),
    ("pypi", {"info": {"name": "Package", "summary": "Notes", "package_url": "https://docs.example/"}}),
    ("arxiv", b'<feed xmlns="urn:atom"><entry><id>https://docs.example/</id><title>Paper</title><summary>Notes</summary></entry></feed>'),
    ("wikipedia", ["public", ["Wiki"], ["Notes"], ["https://docs.example/"]]),
    ("duckduckgo", {"Heading": "Answer", "AbstractURL": "https://docs.example/", "AbstractText": "Notes"}),
])
def test_public_search_zero_key_sources(monkeypatch, source, payload):
    monkeypatch.setattr(web_search, "_read", lambda *_: payload if isinstance(payload, bytes) else json.dumps(payload))
    response = web_search.search("public", source, limit=4096, env={})
    hit, = response["results"]
    assert response["provider"] == source and hit["snippet"] == "Notes" and hit["url"] == "https://docs.example/"


@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]", "169.254.169.254", "10.0.0.1", "[::ffff:192.168.0.2]",
                                  "[fe80::1]", "localhost", "mixed.example", "user@search.example"])
def test_public_search_blocks_non_public_targets_and_mixed_answers(monkeypatch, host):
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


@pytest.fixture
def research_input(scoped, tmp_path):
    from fixtures.workflow_support import analysis_agent, definition, grant, write_bundle
    from fixtures.workflow_support import leaf as make_leaf

    from ergora.definitions import workflows

    state, _, _ = scoped
    node = make_leaf("research", analysis_agent(state, tmp_path, "performance-analyst"))
    node["role"] = "performance-analyst"
    node["permissions"]["network"] = ["web_search"]
    workflow = definition("research", [node])
    workflow["permissions"] = node["permissions"]
    workflows.import_bundle(state, write_bundle(tmp_path / "workflow", workflow))
    source = tmp_path / "research-input"
    workflows.prepare_input(state.root, "research", "1.0.0", "root/research",
                            {**grant(), "permissions": node["permissions"]}, b"Find public documentation.", source, 30000)
    return source, workflows.inspect_input(source, material=True)


def test_public_search_requires_frozen_grant(scoped, tmp_path, research_input):
    from ergora.agents.attempts import run_admission
    from ergora.agents.mcp.scope import verify_input_inventory
    from ergora.agents.mcp.view import ResourceView
    from ergora.autopilot.coordination import engine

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
    config = {"project": "demo", "workflow": "research", "goal": "Find public documentation"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    route, = run["admission"]["routes"]
    assert route["mode"] == "task-mcp" and not run["leaves"][0]["readonly_safe"]
    projected = {"extra": {"leaf_projections": {"root/research": "reviewer_factual_manifest"}}}
    with pytest.raises(ValueError, match="must stay offline"):
        engine.start_run(state, raw_config={**config, "inputs": projected}, options=engine.StartOptions(auto_advance=False))
    source, prepared = research_input
    tools = ["list", "read", "web_search"]
    policy = run_admission.check_input(state, "demo", source)["policy"]
    assert policy["mode"] == "task-mcp" and policy["capabilities"]["task_mcp"]["tools"] == tools
    with pytest.raises(ValueError, match="network"):
        run_admission.check_input(state, "demo", source, mode="text-only")
    path = tmp_path / "search.scope.json"
    freeze(prepared, "b" * 32, path, max_response_bytes=4096)
    leaf = next(row for row in prepared["composition"]["instances"] if row["path"] == "root/research")
    leaf["permissions"]["network"] = []
    with pytest.raises(ValueError, match="search grant"):
        verify_input_inventory(prepared, json.loads(path.read_text()), path)


def test_parallel_public_search_over_stdio_keeps_credentials_host_side(research_input, tmp_path, source_task_mcp, monkeypatch):
    _, prepared = research_input
    path = tmp_path / "search.scope.json"
    scope = freeze(prepared, "b" * 32, path, max_response_bytes=4096)
    audit = tmp_path / "native.jsonl"
    config = launch_server(scope, audit)
    secret = sha256_bytes(b"host-only-setting")
    queries = ("public query one", "public query two")
    overlap = threading.Barrier(2, timeout=5)

    def worker(data, settings, stop):
        assert not stop.is_set()
        assert settings == {"SERPER_API_KEY": secret}
        message = json.loads(data)
        assert message["query"] in queries and message["source"] == "github" and message["limit"] == 4096
        # Neither call can succeed until both have reached the worker.
        overlap.wait()
        return json.dumps({"provider": "serper", "results": [message["query"]]}).encode()

    async def exercise(stderr):
        async with stdio_session({**config, "env": child}, stderr) as session:
            pid = json.loads(audit.read_bytes().splitlines()[0])["pid"]
            assert token.encode() not in Path(f"/proc/{pid}/cmdline").read_bytes()
            tool = session.tools["web_search"]
            assert tool.annotations.read_only_hint and tool.annotations.open_world_hint
            assert "internal hostnames" in tool.description
            assert "512" in await session.error("web_search", query="语" * 200)
            calls = asyncio.gather(*(session.call("web_search", query=query) for query in queries))
            replies = await asyncio.wait_for(calls, timeout=9)
            assert replies == [{"provider": "serper", "results": [query]} for query in queries]

    monkeypatch.setattr(search_host, "_worker", worker)
    with search_host.host(scope["sha256"], {"SERPER_API_KEY": secret, "OTHER": "kept"}) as child:
        assert child is not None
        token = child[SEARCH_AUTH_ENV]
        assert len(token) == 64 and token != scope["sha256"]
        assert child == {"OTHER": "kept", SEARCH_AUTH_ENV: token}
        run_client(exercise, tmp_path / "stderr")
    assert verify_native(audit, scope["sha256"], expected_tools=["list", "read", "web_search"])["ready"]
    evidence = str(config) + path.read_text() + audit.read_text() + (tmp_path / "stderr").read_text()
    assert secret not in evidence and token not in evidence
    assert "public query" not in audit.read_text()


@pytest.mark.parametrize("tool,mode", [
    ("codex", "task-mcp"), ("claude-code", "task-mcp"), ("pi", "task-mcp"),
    ("antigravity-cli", "task-mcp"), ("antigravity-cli", "workspace-task-mcp"),
])
def test_public_search_native_launchers_forward_auth_outside_argv(tool, mode, research_input, tmp_path, monkeypatch):
    from ergora.agents.attempts import invocation
    from ergora.runtime import landlock
    from ergora.runtime.process import processes

    if tool == "antigravity-cli" and mode == "task-mcp" and not landlock.probe_landlock().supported:
        pytest.skip("Requires Landlock")
    monkeypatch.setenv("HOME", str(tmp_path / "account"))
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    _, prepared = research_input
    run_id = sha256_bytes(str(tmp_path).encode())[:32]
    scope = freeze(prepared, run_id, tmp_path / "search.scope.json", max_response_bytes=4096)
    config = launch_server(scope, tmp_path / "native.jsonl")
    binding = {"tool": tool}
    if tool == "pi":
        binding["model"] = "test/model"
    if tool == "antigravity-cli":
        binding["executable"] = sys.executable
    staged = []

    def inspect_launch(argv, cwd, output, timeout, stdin, env, **kwargs):
        assert env[SEARCH_AUTH_ENV] == token and token not in " ".join(argv) + stdin
        if tool == "codex":
            assert "mcp_servers.ergora_task.env_vars=" + json.dumps([SEARCH_AUTH_ENV]) in argv
        elif tool == "antigravity-cli":
            home = Path(argv[argv.index("-c") + 2])
            registry = home / ".gemini/config/mcp_config.json"
            staged.append(registry)
            assert registry.stat().st_mode & 0o777 == 0o600
            assert json.loads(registry.read_bytes())["mcpServers"]["ergora_task"]["env"] == {SEARCH_AUTH_ENV: token}
        else:
            if tool == "pi":
                registry = Path(argv[argv.index("--agent-dir") + 1]) / "mcp.json"
                staged.append(registry)
                raw = registry.read_text()
            else:
                raw = argv[argv.index("--mcp-config") + 1]
            assert json.loads(raw)["mcpServers"]["ergora_task"]["env"] == {SEARCH_AUTH_ENV: "${" + SEARCH_AUTH_ENV + "}"}
        raise OSError("stop before provider launch")

    monkeypatch.setattr(processes, "run", inspect_launch)
    with search_host.host(scope["sha256"], {}) as child:
        assert child is not None
        token = child[SEARCH_AUTH_ENV]
        with pytest.raises(OSError, match="stop before provider launch"):
            invocation.invoke(binding, "performance-analyst", "search", cwd, tmp_path / "out", 10,
                              mode=mode, task_mcp=config, env=child)
    assert all(not path.exists() for path in staged)


def _assert_search_rejected(digest, packet):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(2)
        client.connect(search_host._address(digest))
        try:
            client.send(packet)
            assert client.recv(4096) == b""
        except (ConnectionResetError, BrokenPipeError):
            pass


@pytest.mark.skipif(sys.platform != "linux", reason="Linux abstract Unix sockets")
def test_public_search_rejects_foreign_peer_even_with_correct_token(monkeypatch):
    digest = sha256_bytes(b"search peer")
    calls = []
    monkeypatch.setattr(search_host, "_worker", lambda *args: calls.append(args) or b"{}")
    with search_host.host(digest, {}) as child:
        assert child is not None
        uid = os.geteuid()
        with monkeypatch.context() as patch:
            patch.setattr(os, "geteuid", lambda: uid + 1)
            _assert_search_rejected(digest, child[SEARCH_AUTH_ENV].encode() + b"{}")
        assert not calls
        monkeypatch.setenv(SEARCH_AUTH_ENV, child[SEARCH_AUTH_ENV])
        assert search_host.request(digest, "public", "github", 4096) == {}
        assert len(calls) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Linux abstract Unix sockets")
def test_public_search_rejects_missing_wrong_stale_and_short_auth(monkeypatch):
    digest = sha256_bytes(b"search authorization")
    calls = []
    monkeypatch.setattr(search_host, "_worker", lambda *args: calls.append(args) or b"{}")
    with search_host.host(digest, {}) as previous:
        assert previous is not None
        stale = previous[SEARCH_AUTH_ENV]
    with search_host.host(digest, previous) as child:
        assert child is not None
        token = child[SEARCH_AUTH_ENV].encode()
        assert token != stale.encode()
        for packet in (b"", b"{}", token[:-1], token, digest.encode() + b"{}", stale.encode() + b"{}", token + b"x" * 4096):
            _assert_search_rejected(digest, packet)
        monkeypatch.delenv(SEARCH_AUTH_ENV, raising=False)
        with pytest.raises(ValueError, match="unavailable"):
            search_host.request(digest, "public", "github", 4096)
        monkeypatch.setenv(SEARCH_AUTH_ENV, digest)
        with pytest.raises(ValueError, match="unavailable"):
            search_host.request(digest, "public", "github", 4096)
        assert not calls
    with search_host.host(None, {**previous, "SERPER_API_KEY": "host-only"}) as offline:
        assert offline == {}


def test_public_search_worker_fails_closed_and_shuts_down(source_task_mcp, monkeypatch):
    digest = sha256_bytes(b"offline endpoint")
    with search_host.host(digest, {"SEARXNG_URL": "http://169.254.169.254"}) as child:
        assert child and child.keys() == {SEARCH_AUTH_ENV}
        monkeypatch.setenv(SEARCH_AUTH_ENV, child[SEARCH_AUTH_ENV])
        with pytest.raises(ValueError, match="unavailable"):
            search_host.request(digest, "public", "github", 4096)


def test_public_search_reaps_all_blocked_workers_on_leaf_exit(monkeypatch, source_task_mcp):
    import signal
    import subprocess
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue

    started = Queue()
    popen = subprocess.Popen

    def blocked(command, **options):
        assert options["env"] == {"TAVILY_API_KEY": "host-only"}
        assert token not in " ".join(command)
        worker = popen([*command[:3], "-c", "import time; time.sleep(30)"], **options)
        started.put(worker)
        return worker

    monkeypatch.setattr(subprocess, "Popen", blocked)
    digest = sha256_bytes(b"interrupted search")
    with ThreadPoolExecutor(max_workers=4) as pool:
        with search_host.host(digest, {"TAVILY_API_KEY": "host-only", "OTHER": "excluded"}) as child:
            assert child is not None
            token = child[SEARCH_AUTH_ENV]
            monkeypatch.setenv(SEARCH_AUTH_ENV, token)
            results = [pool.submit(search_host.request, digest, "public", "github", 4096) for _ in range(4)]
            workers = [started.get(timeout=5) for _ in results]
        for result in results:
            with pytest.raises(ValueError, match="unavailable"):
                result.result(timeout=2)
    assert [worker.returncode for worker in workers] == [-signal.SIGKILL] * 4


_OUTLINE_CASES = [
    ("rs", "fn compute() {\n}", "fn"),
    ("cpp", "int compute() {\n}", None),
    ("cu", "__global__ void compute() {\n}", None),
    ("ts", "export function compute(): void {\n}", "function"),
    ("js", "export function compute() {\n}", "function"),
    ("go", "func compute() {\n}", "func"),
]


@pytest.mark.parametrize(("extension", "snippet", "lexical_kind"), _OUTLINE_CASES)
def test_outline_without_ast_grep(tmp_path, monkeypatch, extension, snippet, lexical_kind):
    file = "unit." + extension
    document = seal_repo_view(tmp_path, "view", {file: ("// header\n" + snippet).encode()})
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(git_commands, "run", lambda *a, **kw: pytest.fail("unexpected subprocess"))
    with ResourceView(document) as view:
        page = view.outline("repo/" + file)
        assert page["parser"] == "lexical"
        assert page["symbols"] == ([] if lexical_kind is None else [
            {"name": "compute", "kind": lexical_kind, "start_line": 2, "end_line": 2},
        ])


@pytest.mark.skipif(not shutil.which("ast-grep"), reason="Live structural navigation requires ast-grep outline")
@pytest.mark.parametrize(("extension", "snippet", "_lexical_kind"), _OUTLINE_CASES)
def test_outline_with_live_ast_grep(tmp_path, extension, snippet, _lexical_kind):
    raw = ("// π\n" + snippet + "\n").replace("\n", "\r\n").encode()
    file = "unit." + extension
    document = seal_repo_view(tmp_path, "view", {file: raw})
    uri = "repo/" + file
    with ResourceView(document) as view:
        page = view.outline(uri)
        assert page["parser"] == "ast-grep"
        assert page["symbols"] == [{"name": "compute", "kind": "function", "start_line": 2, "end_line": 3}]
        assert not view._read_spans
        assert view.read(uri, symbol="compute")["content"].encode() == raw.split(b"\n", 1)[1]


@pytest.mark.skipif(not shutil.which("ast-grep"), reason="Live structural navigation requires ast-grep outline")
def test_outline_ast_grep_uses_only_scoped_stdin_and_caches_by_digest_language_parser(tmp_path, monkeypatch):
    raw = b"export class Batch {\n  run() { return 1; }\n}\n"
    doc = seal_repo_view(tmp_path, "view", dict.fromkeys(("a.ts", "b.ts", "a.js"), raw))
    run = git_commands.run
    calls = []

    def record(command, env, limits, *, input_data, cwd):
        assert Path(command[0]).name in ("ast-grep", "ast-grep.exe")
        assert command[1:5] == ["outline", "--json=stream", "--stdin", "--lang"]
        assert command[6:] == ["--config", os.devnull]
        assert input_data == raw and not env and cwd == Path(cwd.anchor)
        assert 0 < limits.timeout <= 5 and 0 < limits.stdout <= 1024 * 1024
        calls.append(command[5])
        return run(command, env, limits, input_data=input_data, cwd=cwd)

    monkeypatch.setattr(git_commands, "run", record)
    with ResourceView(doc) as view:
        with pytest.raises(ValueError, match="authorized"):
            view.outline("repo/unlisted.ts")
        with monkeypatch.context() as patch:
            patch.setenv("PATH", str(tmp_path))
            assert view.outline("repo/a.ts")["parser"] == "lexical"
        page = view.outline("repo/a.ts")
        assert [row["name"] for row in page["symbols"]] == ["Batch", "Batch.run"]
        assert str(tmp_path) not in json.dumps(page) and "return 1" not in json.dumps(page)
        page["symbols"][0]["name"] = "mutated"
        assert view.outline("repo/b.ts")["symbols"][0]["name"] == "Batch"
        assert view.outline("repo/a.js")["parser"] == "ast-grep"
        assert calls == ["typescript", "javascript"]


@pytest.mark.skipif(not shutil.which("ast-grep"), reason="Live structural navigation requires ast-grep outline")
@pytest.mark.parametrize(("file", "raw", "name", "expected"), [
    ("impl.rs", b"impl<T> Work<T> {\n fn add() {}\n}\n", "Work<T>.add", " fn add() {}\n"),
    ("main.js", b"export function $make() {\n}\n", "$make", "export function $make() {\n}\n"),
])
def test_outline_ast_grep_names_can_be_read_verbatim(tmp_path, file, raw, name, expected):
    with ResourceView(seal_repo_view(tmp_path, "view", {file: raw})) as view:
        uri = "repo/" + file
        assert name in [row["name"] for row in view.outline(uri)["symbols"]]
        assert view.read(uri, symbol=name)["content"] == expected
        with pytest.raises(ValueError, match="Unknown symbol"):
            view.read(uri, symbol="../" + name)


@pytest.mark.skipif(os.name != "posix", reason="Uses a local executable fixture")
@pytest.mark.parametrize("action", [
    "raise SystemExit(2)", "print('invalid JSON')", "print('x' * 600000)", "import time; time.sleep(30)",
    """print('{"path":"STDIN","language":"Rust","items":[{"name":"private","symbolType":"function","range":{"byteOffset":{"start":0,"end":11}}}]}')""",
])
def test_outline_ast_grep_failure_is_bounded_and_lexical(tmp_path, monkeypatch, action):
    tool = tmp_path / "ast-grep"
    marker = tmp_path / "started"
    tool.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n{action}\n")
    tool.chmod(0o700)
    doc = seal_repo_view(tmp_path, "view", {"a.rs": b"fn work() {\n}\n"})
    monkeypatch.setenv("PATH", str(tmp_path))
    with ResourceView(doc) as view:
        page = view.outline("repo/a.rs")
        assert marker.exists()
        assert page["parser"] == "lexical"
        assert page["symbols"] == [{"name": "work", "kind": "fn", "start_line": 1, "end_line": 1}]


@pytest.mark.skipif(os.name != "posix", reason="Uses a local executable fixture")
def test_outline_ast_grep_flattens_deep_nested_members_and_null_members(tmp_path, monkeypatch):
    raw = b"namespace ns {\nclass Box {\n  void run() {}\n};\n}\n"
    ns_s, ns_e = 0, len(raw)
    box_s, box_e = raw.index(b"class Box"), raw.index(b"};") + 2
    run_s, run_e = raw.index(b"void run"), raw.index(b"{}") + 2
    payload = {
        "path": "STDIN",
        "language": "Cpp",
        "items": [{
            "name": "ns",
            "symbolType": "namespace",
            "range": {"byteOffset": {"start": ns_s, "end": ns_e}},
            "members": [{
                "name": "Box",
                "symbolType": "class",
                "range": {"byteOffset": {"start": box_s, "end": box_e}},
                "members": [{
                    "name": "run",
                    "symbolType": "function",
                    "range": {"byteOffset": {"start": run_s, "end": run_e}},
                    "members": None,
                }],
            }],
        }],
    }
    tool = tmp_path / "ast-grep"
    tool.write_text(f"#!{sys.executable}\nimport json\nprint(json.dumps({payload!r}))\n")
    tool.chmod(0o700)
    doc = seal_repo_view(tmp_path, "view", {"a.cu": raw})
    monkeypatch.setenv("PATH", str(tmp_path))
    with ResourceView(doc) as view:
        page = view.outline("repo/a.cu")
        assert page["parser"] == "ast-grep"
        assert [row["name"] for row in page["symbols"]] == ["ns", "ns.Box", "ns.Box.run"]
        assert view.read("repo/a.cu", symbol="ns.Box.run")["content"] == "  void run() {}\n"


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP stdio server requires Linux")
def test_compact_task_mcp_wire_framing_and_outline_first_notice(tmp_path, source_task_mcp):
    from fixtures.task_mcp_support import tool_text

    from ergora.agents.backend_adapters.antigravity import _AGY_MAX_TASK_MCP_RESPONSE_BYTES, _task_notice
    from ergora.agents.mcp import paging as mcp_paging

    # 1. _task_notice steers antigravity-cli toward outline/grep only when granted.
    notice_full = _task_notice(["list", "outline", "grep", "read"])
    assert "mcp_ergora_task_outline" in notice_full and "mcp_ergora_task_grep" in notice_full
    assert "before multi-page mcp_ergora_task_read" in notice_full
    notice_outline_only = _task_notice(["list", "outline", "read"])
    assert "mcp_ergora_task_outline" in notice_outline_only and "mcp_ergora_task_grep" not in notice_outline_only
    notice_minimal = _task_notice(["list", "read"])
    assert "mcp_ergora_task_outline" not in notice_minimal and "mcp_ergora_task_grep" not in notice_minimal

    # 2. Compact JSON wire framing over stdio matches _serialized_response_bytes byte-for-byte.
    doc = seal_repo_view(
        tmp_path,
        "compact",
        {"src/mod.py": b"class Alpha:\n    def beta(self):\n        return 'gamma'\n" * 40},
        max_response_bytes=_AGY_MAX_TASK_MCP_RESPONSE_BYTES,
    )
    scope_path = tmp_path / "compact.scope.json"
    raw_scope = json.dumps(doc, sort_keys=True, ensure_ascii=False).encode("utf-8")
    scope_path.write_bytes(raw_scope)
    frozen = {"path": str(scope_path), "sha256": sha256_bytes(raw_scope)}
    audit_path = tmp_path / "compact.audit.jsonl"

    async def exercise(stderr):
        async with stdio_session(launch_server(frozen, audit_path), stderr, limit=_AGY_MAX_TASK_MCP_RESPONSE_BYTES) as session:
            for tool_name, args in (
                ("list", {"path": "repo/src"}),
                ("outline", {"path": "repo/src/mod.py"}),
                ("grep", {"literal": "beta"}),
                ("read", {"path": "repo/src/mod.py", "start_line": 1, "end_line": 20}),
            ):
                resp = await session.raw_call(tool_name, args)
                assert not resp.is_error, resp.content
                text = tool_text(resp)
                assert "\n" not in text
                parsed = json.loads(text)
                assert len(text.encode("utf-8")) == mcp_paging._serialized_response_bytes(parsed)
                assert len(text.encode("utf-8")) <= _AGY_MAX_TASK_MCP_RESPONSE_BYTES

    run_client(exercise, tmp_path / "compact.stderr")
