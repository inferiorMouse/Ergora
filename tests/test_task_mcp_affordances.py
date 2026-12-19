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
