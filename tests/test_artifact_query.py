"""Read-only artifact queries, bounded delivery and content identities."""

import json
import multiprocessing
import sqlite3
import sys
import time
import tracemalloc
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

import ergora.agents.mcp.artifact_query as query_worker
from ergora.agents.mcp.artifact_query import query_artifact
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.storage import artifact_query, artifacts
from ergora.storage.artifacts import LocalReadOnlyArtifactStore

STORE = LocalReadOnlyArtifactStore()


def register(root, name, media, **options):
    return STORE.register(root, name, media_type=media, provenance={}, block_table_dir=root / "tables", **options)


def query(root, handle, adapter, expression, **options):
    return query_artifact(handle, grant_root=root, block_table_dir=root / "tables", adapter=adapter,
                          query=expression, **options)


def assert_receipt(response, handle, expression, *, params=None, index=None):
    result, receipt = response["result"], response["receipt"]
    assert receipt == {"tool": "artifact_query", "artifact_sha256": handle["sha256"], "derived_index_sha256": index,
                       "target": "derived_index" if index else "raw", "adapter": receipt["adapter"],
                       "query_sha256": canonical_sha256(expression), "params_sha256": canonical_sha256(params),
                       "output_sha256": canonical_sha256(result), "output_bytes": len(canonical_json_bytes(result)),
                       "truncated": result["truncated"], "wall_ms": receipt["wall_ms"]}
    assert type(receipt["wall_ms"]) is int and 0 <= receipt["wall_ms"] <= 30_000


@pytest.fixture
def database(tmp_path):
    with closing(sqlite3.connect(tmp_path / "trace.sqlite")) as db:
        db.execute("CREATE TABLE kernels (name TEXT, duration INTEGER)")
        db.executemany("INSERT INTO kernels VALUES (?,?)", [("gemm", 19), ("collective", 11), ("copy", 3)])
        db.commit()
    return register(tmp_path, "trace.sqlite", "application/vnd.sqlite3", block_bytes=4096)


def test_sqlite_rows_introspection_and_receipts(tmp_path, database):
    sql = "SELECT name, duration FROM kernels WHERE duration > :min ORDER BY duration DESC"
    params = {"min": 2}
    response = query(tmp_path, database, "sqlite_ro", sql, params=params, max_rows=2)
    assert response["result"] == {"columns": ["name", "duration"], "rows": [["gemm", 19], ["collective", 11]],
                                  "truncated": True}
    assert response["receipt"]["adapter"] == "sqlite_ro"
    assert_receipt(response, database, sql, params=params)
    result = query(tmp_path, database, "sqlite_ro", "PRAGMA table_info(kernels)")["result"]
    assert [r[1] for r in result["rows"]] == ["name", "duration"] and not result["truncated"]
    # Single-statement parsing permits semicolons within values and a trailing terminator.
    assert query(tmp_path, database, "sqlite_ro", "SELECT ';';")["result"]["rows"] == [[";"]]


@pytest.mark.parametrize("sql", [
    "INSERT INTO kernels VALUES ('extra', 1)", "UPDATE kernels SET duration = 0", "DELETE FROM kernels",
    "DROP TABLE kernels", "ATTACH DATABASE ':memory:' AS extra", "CREATE TEMP TABLE extra(i)",
    "PRAGMA writable_schema=ON", "PRAGMA database_list", "SELECT * FROM pragma_database_list",
    "SELECT load_extension('extra')", "VACUUM", "SELECT 1; SELECT 2",
])
def test_sqlite_rejects_unauthorized_statements(tmp_path, database, sql):
    with pytest.raises(ValueError):
        query(tmp_path, database, "sqlite_ro", sql)
    STORE.verify(database, grant_root=tmp_path, block_table_dir=tmp_path / "tables", verify_all_blocks=True)


def test_sqlite_fails_closed_on_mutated_bytes_and_grant_symlink(tmp_path, database):
    path = tmp_path / "trace.sqlite"
    with path.open("r+b") as stream:
        stream.seek(-1, 2)
        stream.write(b"!")
    with pytest.raises(ValueError, match="changed"):
        query(tmp_path, database, "sqlite_ro", "SELECT 1")
    path.rename(tmp_path / "private-target")
    try:
        path.symlink_to(tmp_path / "private-target")
    except OSError as error:
        if sys.platform == "win32" and error.winerror == 1314:
            pytest.skip("Creating a symlink requires a Windows symlink grant")
        raise
    with pytest.raises(ValueError) as rejected:
        query(tmp_path, database, "sqlite_ro", "SELECT 1")
    assert str(tmp_path) not in str(rejected.value)


def _replace_database_during_query(tmp_path, database):
    path = tmp_path / "trace.sqlite"
    copy = STORE.copy_verified
    def replace_after_copy(*args, **kwargs):
        copy(*args, **kwargs)
        path.unlink()
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE kernels(name)")
            db.execute("INSERT INTO kernels VALUES ('replaced')")
            db.commit()

    artifact_query._STORE.copy_verified = replace_after_copy
    staging = tmp_path / "private"
    staging.mkdir()
    response = artifact_query._sqlite_rows(artifact_query._Source(database, tmp_path, tmp_path / "tables"),
                                          {"query": "SELECT name FROM kernels ORDER BY name", "params": None,
                                           "max_rows": 3, "max_output_bytes": 1024, "deadline": time.monotonic() + 10}, staging)
    assert response["rows"] == [["collective"], ["copy"], ["gemm"]]


def test_sqlite_copy_binds_the_bytes_opened_after_verification(tmp_path, database):
    # The SQLite allocator limit belongs to a query process, including for this injected replacement.
    worker = multiprocessing.get_context("spawn").Process(target=_replace_database_during_query, args=(tmp_path, database))
    try:
        worker.start()
        worker.join(10)
        assert worker.exitcode == 0
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()
        worker.close()


def test_default_derived_index_and_explicit_raw_binding(tmp_path, database):
    (tmp_path / "events").write_bytes(b"raw events\n")
    raw = register(tmp_path, "events", "text/plain")
    derived = {"source_sha256": raw["sha256"], "indexer_id": "events", "indexer_version": "1", "index_handle": database}
    handle = register(tmp_path, "events", "text/plain", derived_index=derived)
    sql = "SELECT count(*) FROM kernels"
    response = query(tmp_path, handle, "sqlite_ro", sql)
    assert response["result"]["rows"] == [[3]]
    assert_receipt(response, handle, sql, index=database["sha256"])
    expression = {"mode": "lines"}
    for options in ({}, {"target": "raw"}):
        response = query(tmp_path, handle, "structured_filter", expression, **options)
        assert response["result"]["matches"] == ["raw events"]
        assert_receipt(response, handle, expression)
    invalid = {**handle, "derived_index": {**derived, "source_sha256": "0" * 64}}
    with pytest.raises(ValueError, match="source_sha256"):
        query(tmp_path, invalid, "structured_filter", expression, target="raw")


def test_streaming_filters_projection_order_and_output_budget(tmp_path):
    events = [{"name": "reduce", "duration": 3}, {"name": "copy", "duration": 6},
              {"name": "reduce-scatter", "duration": 21}, {"name": "reduce", "duration": 13}]
    lines = [json.dumps(row, ensure_ascii=False) for row in events]
    (tmp_path / "events").write_bytes("\r\n".join(lines).encode())
    handle = register(tmp_path, "events", "application/x-ndjson", block_bytes=7)
    cases = [
        ({"mode": "lines", "start_line": 1, "max_matches": 2}, lines[1:3], True),
        ({"mode": "regex", "pattern": "reduce(?:-scatter)?", "max_matches": 2}, [lines[0], lines[2]], True),
        ({"mode": "ndjson_filter", "filter": {"key": "name", "op": "eq", "value": "reduce"},
          "fields": ["duration"]}, [{"duration": 3}, {"duration": 13}], False),
        ({"mode": "ndjson_filter", "filter": {"key": "name", "op": "contains", "value": "reduce"},
          "order_by": "duration", "max_matches": 2, "fields": ["duration"]}, [{"duration": 21}, {"duration": 13}], True),
        ({"mode": "ndjson_filter", "filter": {"key": "duration", "op": "gt", "value": 13}}, [events[2]], False),
    ]
    for expression, matches, truncated in cases:
        response = query(tmp_path, handle, "structured_filter", expression)
        assert response["result"] == {"matches": matches, "match_count": len(matches), "truncated": truncated}
        assert_receipt(response, handle, expression)
    expression = {"mode": "lines"}
    response = query(tmp_path, handle, "structured_filter", expression, max_output_bytes=100)
    assert response["result"]["matches"] == lines[:1] and response["receipt"]["output_bytes"] <= 100
    assert_receipt(response, handle, expression)


def test_large_log_scan_has_bounded_allocations(tmp_path, monkeypatch):
    width = 262_144
    line = b"regular event " + b"." * 4081 + b"\n"
    with (tmp_path / "log").open("wb") as stream:
        for _ in range(4096):
            stream.write(line)
        stream.write("collective complete 雪".encode())
    handle = register(tmp_path, "log", "text/plain", block_bytes=4096)
    expression = {"mode": "regex", "pattern": "collective complete"}
    # Count sidecar opens in the actual scanner. A scan should authenticate the sidecar a fixed number of times.
    tables = tmp_path / "tables"
    sidecar_opens = 0
    original_open = artifacts.fixed_file
    def count_open(root, name, owner):
        nonlocal sidecar_opens
        if root == tables:
            sidecar_opens += 1
        return original_open(root, name, owner)
    monkeypatch.setattr(artifacts, "fixed_file", count_open)
    # Trace allocations inside the worker entry, including the authenticated store reads.
    tracemalloc.start()
    try:
        result = artifact_query._execute({"handle": handle, "adapter": "structured_filter", "query": expression,
                                          "grant_root": str(tmp_path), "block_table_dir": str(tables), "params": None,
                                          "max_output_bytes": 1024, "max_rows": 2})["result"]
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * width and 1 <= sidecar_opens <= 4
    response = query(tmp_path, handle, "structured_filter", expression)
    assert result == response["result"] == {"matches": ["collective complete 雪"], "match_count": 1, "truncated": False}
    assert_receipt(response, handle, expression)


def test_stream_scan_rejects_changed_sidecar_before_returning(tmp_path, monkeypatch):
    (tmp_path / "log").write_bytes(b"original event")
    handle = register(tmp_path, "log", "text/plain")
    tables = tmp_path / "tables"
    original = LocalReadOnlyArtifactStore.read_slice
    def change_table(self, *args, **kwargs):
        content = original(self, *args, **kwargs)
        next(tables.glob("*.blocks")).write_bytes(bytes(32))
        return content

    monkeypatch.setattr(LocalReadOnlyArtifactStore, "read_slice", change_table)
    with pytest.raises(ValueError, match="block table digest"):
        artifact_query._execute({"handle": handle, "grant_root": str(tmp_path), "block_table_dir": str(tables),
                                 "adapter": "structured_filter", "query": {"mode": "lines"}, "params": None,
                                 "max_rows": 1, "max_output_bytes": 512})


@pytest.mark.parametrize("assignment_fails", [False, True])
def test_windows_worker_owns_waiting_child_before_sending_request(monkeypatch, assignment_fails):
    calls = Mock()
    child = MagicMock(pid=37, returncode=0)
    job = MagicMock()
    job.__enter__.return_value = job
    child.__enter__.return_value = child
    calls.attach_mock(job.assign, "assign")
    calls.attach_mock(child.communicate, "communicate")
    calls.attach_mock(child.kill, "kill")
    calls.attach_mock(child.wait, "wait")
    calls.attach_mock(job.__exit__, "close_job")
    child.communicate.return_value = (b"response", None)
    monkeypatch.setattr(query_worker, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(query_worker, "Job", lambda: job)
    monkeypatch.setattr(query_worker.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(query_worker, "time", SimpleNamespace(monotonic=lambda: 100))
    if assignment_fails:
        job.assign.side_effect = OSError("cannot assign")
        with pytest.raises(OSError, match="cannot assign"):
            query_worker._run_worker(["worker"], b"request", 104)
        assert calls.mock_calls[:-1] == [call.assign(37), call.kill(), call.wait()]
    else:
        assert query_worker._run_worker(["worker"], b"request", 104) == (0, b"response")
        assert calls.mock_calls[:-1] == [call.assign(37), call.communicate(b"request", timeout=4)]
    assert calls.mock_calls[-1][0] == "close_job"


def test_exact_worker_frame_limit_and_oversized_result(tmp_path, monkeypatch):
    limit = 65_536
    frames = []
    communicate = query_worker.subprocess.Popen.communicate

    def capture(child, *args, **kwargs):
        assert child.args[:4] == [sys.executable, "-I", "-B", "-c"]
        stdout, stderr = communicate(child, *args, **kwargs)
        frames.append(stdout)
        return stdout, stderr

    monkeypatch.setattr(query_worker.subprocess.Popen, "communicate", capture)
    expression = {"mode": "lines"}

    def one_line(length):
        (tmp_path / "log").write_bytes(b"x" * length + b"\n")
        handle = register(tmp_path, "log", "text/plain")
        response = query(tmp_path, handle, "structured_filter", expression)
        assert_receipt(response, handle, expression)
        return response["result"]

    empty = one_line(0)
    envelope = json.loads(frames[-1])
    envelope["receipt"]["output_bytes"] = limit  # Five digits at the boundary.
    exact = limit - len(canonical_json_bytes(envelope))
    assert one_line(exact)["matches"] == ["x" * exact]
    assert len(frames[-1]) == limit
    for size in (exact + 1, limit - len(canonical_json_bytes(empty))):
        assert one_line(size) == {"matches": [], "match_count": 0, "truncated": True}
        assert len(frames[-1]) < limit


def test_limits_and_deadline(tmp_path, database):
    for options in ({"max_rows": 1001}, {"max_output_bytes": 65537}, {"timeout_seconds": 31}, {"max_rows": True}):
        with pytest.raises(ValueError):
            query(tmp_path, database, "sqlite_ro", "SELECT 1", **options)
    with pytest.raises(ValueError, match="budget"):
        query(tmp_path, database, "sqlite_ro", "SELECT 1", max_output_bytes=1)
    (tmp_path / "log").write_bytes(b"a" * 32_768 + b"!")
    handle = register(tmp_path, "log", "text/plain")
    with pytest.raises(ValueError, match="512"):
        query(tmp_path, handle, "structured_filter", {"mode": "regex", "pattern": "x" * 513})
    start = time.monotonic()
    with pytest.raises(ValueError, match="timed out.*Narrow pattern/fields or reduce max_rows"):
        query(tmp_path, handle, "structured_filter", {"mode": "regex", "pattern": "(a+)+$"}, timeout_seconds=1)
    assert time.monotonic() - start < 3
    (tmp_path / "log").write_bytes(b"x" * 65537)
    with pytest.raises(ValueError, match="line exceeds"):
        query(tmp_path, register(tmp_path, "log", "text/plain"), "structured_filter", {"mode": "lines"})
