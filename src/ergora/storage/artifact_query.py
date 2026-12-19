"""Bounded queries over byte-verified local artifacts."""

import base64
import hashlib
import heapq
import operator
import re
import signal
import sqlite3
import sys
import time
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from typing import Any, Literal, get_args

from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.stdio import emit_utf8
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.assets import parse_json

MAX_OUTPUT_BYTES = 65_536
MAX_ROWS = 1000
MAX_SECONDS = 30
QueryAdapter = Literal["sqlite_ro", "structured_filter"]
QueryTarget = Literal["raw", "derived_index"]
QUERY_ADAPTERS = get_args(QueryAdapter)
_MAX_LINE_BYTES = 65_536
_STORE = LocalReadOnlyArtifactStore()
_PRAGMAS = {"table_info", "table_xinfo", "table_list", "index_list"}
_FUNCTIONS = {
    "abs", "avg", "coalesce", "count", "dense_rank", "glob", "group_concat", "hex", "ifnull", "iif", "instr",
    "json_extract", "json_type", "lag", "lead", "length", "like", "likelihood", "likely", "lower", "ltrim",
    "max", "min", "nullif", "rank", "replace", "round", "row_number", "rtrim", "substr", "substring", "sum",
    "total", "trim", "typeof", "unlikely", "upper",
}


def bounded_integer(value: Any, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


@dataclass
class _Source:
    handle: dict
    root: Path
    tables: Path
    store: LocalReadOnlyArtifactStore = _STORE

    def read_slice(self, offset: int, length: int) -> bytes:
        return self.store.read_slice(self.handle, grant_root=self.root, block_table_dir=self.tables,
                                     offset=offset, max_bytes=length)

    def lines(self) -> Iterator[tuple[int, bytes]]:
        """Retain at most one verified block and one bounded partial UTF-8 line."""
        pending = bytearray()
        line_start = 0
        size = self.handle["size_bytes"]
        # Batch small block reads so each line does not need its own file open.
        block_bytes = self.handle["block_bytes"]
        width = max(1, 262_144 // block_bytes) * block_bytes
        for offset in range(0, size, width):
            block = self.read_slice(offset, width)
            start = 0
            while start < len(block):
                end = block.find(b"\n", start)
                stop = len(block) if end == -1 else end
                if len(pending) + stop - start > _MAX_LINE_BYTES:
                    raise ValueError(f"Artifact line exceeds {_MAX_LINE_BYTES} bytes. Use read(path=..., offset=..., max_bytes=...) instead.")
                pending.extend(memoryview(block)[start:stop])
                if end != -1:
                    yield line_start, bytes(pending)
                    line_start = offset + stop + 1
                    pending.clear()
                start = stop + 1
        if pending:
            yield line_start, bytes(pending)


def _collect(values: Iterable, result: dict, field: str, count: int, budget: int) -> dict:
    items = result[field] = []
    result["truncated"] = False
    size = len(canonical_json_bytes(result))
    if size > budget:
        raise ValueError("Output budget cannot fit the result metadata")
    for value in values:
        extra = len(canonical_json_bytes(value)) + bool(items)
        if field == "matches":
            extra += len(str(len(items) + 1)) - len(str(len(items)))
        if len(items) >= count or size + extra > budget:
            result["truncated"] = True
            break
        items.append(value)
        size += extra
    if field == "matches":
        result["match_count"] = len(items)
    return result


def _authorizer(tables: set[str]):
    def authorize(action: int, first: str | None, second: str | None, db: str | None, origin: str | None) -> int:
        allowed = (action == sqlite3.SQLITE_SELECT
                   or (action == sqlite3.SQLITE_READ and db in ("main", None) and first in tables)
                   or (action == sqlite3.SQLITE_FUNCTION and second in _FUNCTIONS)
                   or (action == sqlite3.SQLITE_PRAGMA and first in _PRAGMAS))
        return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY
    return authorize


def _sqlite_rows(source: _Source, request: dict, directory: Path) -> dict:
    sql = request["query"]
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("SQLite query requires a single SQL statement")
    # SQLite reopens a pathname. A private verified copy also isolates WALs, journals and name replacement.
    path = directory / "data.sqlite"
    with path.open("xb") as staged:
        _STORE.copy_verified(source.handle, staged, grant_root=source.root, block_table_dir=source.tables)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0)) as conn:
        conn.set_progress_handler(lambda: int(time.monotonic() >= request["deadline"]), 1000)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA trusted_schema = OFF")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA hard_heap_limit = 67108864")
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_048_576)
        conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 256)
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 1024)
        tables = {row[1] for row in conn.execute("PRAGMA main.table_list") if row[0] == "main" and row[2] == "table"}
        conn.set_authorizer(_authorizer(tables))
        params = request["params"]
        cursor = conn.execute(sql, () if params is None else params)
        if cursor.description is None:
            raise ValueError("SQLite statement must return rows")
        columns = [col[0] for col in cursor.description]
        rows = ([{"base64": base64.b64encode(v).decode("ascii")} if isinstance(v, bytes) else v for v in row]
                for row in cursor)
        return _collect(rows, {"columns": columns}, "rows", request["max_rows"], request["max_output_bytes"])


_NUMERIC = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}


def _predicate(condition: Any):
    if condition is None:
        return lambda row: True
    if not isinstance(condition, dict) or condition.keys() != {"key", "op", "value"}:
        raise ValueError("NDJSON filter requires key, op and value")
    key, op, expected = condition["key"], condition["op"], condition["value"]
    if not isinstance(key, str) or not key:
        raise ValueError("NDJSON filter requires a field name")
    if op == "eq":
        return lambda row: key in row and canonical_json_bytes(row[key]) == canonical_json_bytes(expected)
    if op == "contains" and isinstance(expected, str):
        return lambda row: isinstance(row.get(key), str) and expected in row[key]
    if op in _NUMERIC and type(expected) in (int, float):
        return lambda row: type(row.get(key)) in (int, float) and _NUMERIC[op](row[key], expected)
    raise ValueError("Unsupported NDJSON comparison")


def _object(raw: bytes) -> dict:
    row = parse_json(raw.decode("utf-8"), "NDJSON record", finite=True, bounded=True)
    if not isinstance(row, dict):
        raise ValueError("NDJSON filter requires object records")
    return row


def _ndjson(source: _Source, lines: Iterable[tuple[int, bytes]], query: dict, count: int) -> Iterator[dict]:
    matches = _predicate(query.get("filter"))
    fields, order = query.get("fields"), query.get("order_by")
    if fields is not None and (not isinstance(fields, list) or not all(isinstance(k, str) for k in fields)):
        raise ValueError("NDJSON projection requires a list of field names")
    if order is not None and not isinstance(order, str):
        raise ValueError("NDJSON order_by requires a numeric field name")

    def project(row):
        return row if fields is None else {k: row[k] for k in fields if k in row}

    selected = ((offset, len(raw), row) for offset, raw in lines if matches(row := _object(raw)))
    if order is None:
        yield from (project(row) for _, _, row in selected)
        return

    def ranked():
        for offset, length, row in selected:
            rank = row.get(order)
            if type(rank) not in (int, float):
                raise ValueError("NDJSON order_by requires numeric values")
            yield rank, offset, length

    # Retain only offsets for the top records. Even a large projection is materialized one row at a time.
    for _, offset, length in heapq.nlargest(count + 1, ranked(), key=operator.itemgetter(0)):
        raw = source.read_slice(offset, length)
        yield project(_object(raw))


def _structured(source: _Source, request: dict) -> dict:
    q = request["query"]
    if not isinstance(q, dict) or request["params"] is not None:
        raise ValueError('structured_filter requires a query object such as {"mode":"regex","pattern":"..."} with no params.')
    mode = q.get("mode")
    allowed = {"lines": set(), "regex": {"pattern"}, "ndjson_filter": {"filter", "fields", "order_by"}}
    if mode not in allowed or q.keys() - {"mode", "start_line", "max_matches"} - allowed[mode]:
        raise ValueError("Use mode lines, regex or ndjson_filter with zero-based start_line and positive max_matches. "
                         "Use read(path=..., start_line=..., end_line=...) for 1-based ranges.")
    count = bounded_integer(q.get("max_matches", request["max_rows"]), "max_matches", 1, request["max_rows"])
    start = bounded_integer(q.get("start_line", 0), "start_line", 0, sys.maxsize)
    lines = islice(source.lines(), start, None)
    text = (raw.removesuffix(b"\r").decode("utf-8") for _, raw in lines)
    matches: Iterable = text
    if mode == "regex":
        pattern = q.get("pattern")
        if not isinstance(pattern, str) or len(pattern.encode()) > 512:
            raise ValueError("Regex requires a pattern of at most 512 bytes")
        matches = filter(re.compile(pattern).search, text)
    elif mode == "ndjson_filter":
        matches = _ndjson(source, lines, q, count)
    return _collect(matches, {"match_count": 0}, "matches", count, request["max_output_bytes"])


def _index_matches(handle: dict, adapter: str) -> bool:
    media = handle["media_type"].partition(";")[0].lower()
    if adapter == "sqlite_ro":
        return media in {"application/sqlite3", "application/x-sqlite3", "application/vnd.sqlite3"} or (
            "sqlite" in (handle["format_hint"] or "").lower())
    return media.startswith("text/") or media in {"application/json", "application/x-ndjson", "application/jsonl"}


def select_query_target(handle: dict, adapter: str, target: str | None) -> tuple[str, dict]:
    """Resolve a target for execution or receipt replay against its registered handle."""
    derived = handle.get("derived_index")
    if derived is not None and derived["source_sha256"] != handle["sha256"]:
        raise ValueError("Artifact derived_index.source_sha256 differs from the source digest")
    index = (handle.get("derived_index") or {}).get("index_handle")
    if target is None:
        target = "derived_index" if index and _index_matches(index, adapter) else "raw"
    if target not in get_args(QueryTarget) or (target == "derived_index" and not (index and _index_matches(index, adapter))):
        raise ValueError("Unsupported artifact query target for adapter. Omit target to select a compatible index or raw data.")
    return target, handle if target == "raw" else handle["derived_index"]["index_handle"]


def _execute(request: dict) -> dict:
    handle, adapter = request["handle"], request["adapter"]
    root, tables = Path(request["grant_root"]), Path(request["block_table_dir"])
    _STORE.verify(handle, grant_root=root, block_table_dir=tables)
    target, selected = select_query_target(handle, adapter, request.get("target"))
    source = _Source(selected, root, tables)
    receipt = {"tool": "artifact_query", "artifact_sha256": handle["sha256"],
               "derived_index_sha256": selected["sha256"] if target == "derived_index" else None,
               "target": target, "adapter": adapter, "query_sha256": canonical_sha256(request["query"]),
               "params_sha256": canonical_sha256(request["params"]), "output_sha256": "0" * 64,
               "output_bytes": MAX_OUTPUT_BYTES, "truncated": False}
    # Reserve the serialized metadata at its largest field widths. The result replaces JSON null.
    overhead = len(canonical_json_bytes({"result": None, "receipt": receipt})) - len(b"null")
    request = {**request, "max_output_bytes": min(request["max_output_bytes"], MAX_OUTPUT_BYTES - overhead)}
    if adapter == "sqlite_ro":
        result = _sqlite_rows(source, request, Path(request["directory"]))
    else:
        with _STORE.scan_session(selected, grant_root=root, block_table_dir=tables) as reader:
            result = _structured(replace(source, store=reader), request)
    output = canonical_json_bytes(result)
    receipt.update(output_sha256=hashlib.sha256(output).hexdigest(), output_bytes=len(output),
                   truncated=result["truncated"])
    return {"result": result, "receipt": receipt}


def _worker() -> None:
    import json

    request = json.load(sys.stdin.buffer)
    if sys.platform != "win32":
        # Enforce the original deadline even if the supervising MCP process exits during a regex scan.
        signal.setitimer(signal.ITIMER_REAL, max(0.001, request["deadline"] - time.monotonic()))
    try:
        response = _execute(request)
    except sqlite3.Error:
        response = {"error": "sqlite_ro requires a SQLite database and one permitted read-only statement. "
                             "For text use structured_filter or read(path=...)."}
    except (OSError, MemoryError, OverflowError, RecursionError, TypeError, re.error):
        # Filesystem and SQLite diagnostics can contain private host paths or SQL values.
        response = {"error": "Artifact verification or read-only query failed"}
    except ValueError as error:
        response = {"error": str(error)[:512]}
    frame = canonical_json_bytes(response)
    if len(frame) > MAX_OUTPUT_BYTES:
        frame = canonical_json_bytes({"error": "Artifact query response exceeds transport limit"})
    emit_utf8(frame)
