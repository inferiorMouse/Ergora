"""Summarize local telemetry without changing or executing archive contents."""

import csv
import hashlib
import heapq
import importlib
import json
import math
import os
import re
import sqlite3
import stat
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from io import BufferedReader
from itertools import islice
from pathlib import Path
from typing import Any, Protocol

from ergora.storage.assets import fixed_directory, is_link, open_windows_nofollow_fd, pinned_directory

_ERROR = re.compile(
    r"Traceback|\bOOM\b|CUDA out of memory|RuntimeError|\bERROR\b|nccl(?:Unhandled|System|Internal|Invalid|Remote)"
    r"|\bNCCL\s+(?:WARN|FATAL)\b|\bNCCL\b(?!\s+INFO\b).*(?:\berror\b|\bfail(?:ed|ure)?\b|\btimed?\s*out\b|\bwatchdog\b|\babort(?:ed)?\b)",
    re.I,
)
_BENIGN_LOG = re.compile(r"^\s*\+\s|\[\s*INFO\s*\]", re.I)
_RANK = re.compile(r"(?:^|[^a-z])rank[_-]?(\d+)", re.I)
_MAX_CHILDREN = 32_768
_MAX_FILES = 250_000
_MAX_LINE = 1 << 20


class _Writer(Protocol):
    def writerow(self, row: list[Any]) -> object: ...


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"


def _files(root: Path) -> Iterator[tuple[str, os.stat_result]]:
    pending = [root]
    remaining = _MAX_FILES
    while pending:
        directory = pending.pop()
        with pinned_directory(directory) as fd, os.scandir(directory if fd is None else fd) as entries:
            children = sorted(islice(entries, _MAX_CHILDREN + 1), key=lambda entry: entry.name)
            remaining -= len(children)
            if len(children) > _MAX_CHILDREN or remaining < 0:
                raise ValueError("Archive exceeds directory or entry safety limit")
            for entry in children:
                path = directory / entry.name
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or (fd is None and is_link(path)):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    yield path.relative_to(root).as_posix(), info


@contextmanager
def _source(root: Path, name: str, info: os.stat_result) -> Iterator[BufferedReader]:
    path = root / name
    with pinned_directory(path.parent) as parent:
        if parent is None:
            fd = open_windows_nofollow_fd(path, share_write=False)
        else:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(fd)
            if not os.path.samestat(info, before) or before.st_nlink != 1:
                raise ValueError("Archive source replaced during scan")
            yield stream
            after = os.fstat(fd)
            if (info.st_size, info.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError("Archive source changed during scan")


def _lines(stream: BufferedReader) -> Iterator[str]:
    while chunk := stream.readline(_MAX_LINE + 1):
        if len(chunk) > _MAX_LINE:
            raise ValueError("Telemetry record exceeds the line limit")
        yield chunk.decode("utf-8-sig")


def _rows(stream: BufferedReader, suffix: str) -> Iterator[dict]:
    if suffix == ".jsonl":
        for line in _lines(stream):
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("Expected a telemetry object per line")
                yield row
    else:
        rows = csv.reader(_lines(stream), delimiter="\t" if suffix == ".tsv" else ",")
        first = next(rows, None)
        if not first:
            return
        cleaned = [cell.strip() for cell in first]
        if sum(_number(cell) is not None for cell in cleaned) * 2 >= len(cleaned):
            header = [f"col_{idx}" for idx in range(len(cleaned))]
            yield dict(zip(header, cleaned, strict=True))
        else:
            header = cleaned
        for row in rows:
            yield {key: value for key, value in zip(header, row, strict=False) if key}


def _number(value: Any) -> float | None:
    if type(value) not in (float, str, int):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _record(stream: BufferedReader, name: str, writer: _Writer) -> None:
    match = _RANK.search(name)
    try:
        for row in _rows(stream, Path(name).suffix.lower()):
            rank = _number(row.get("rank", match[1] if match else None))
            for key, value in row.items():
                if key and (number := _number(value)) is not None:
                    writer.writerow([key, number, name, int(rank) if rank is not None and rank.is_integer() else ""])
    except (csv.Error, RecursionError, ValueError) as error:
        raise ValueError(f"Invalid telemetry in {name}") from error


def _tail(stream: BufferedReader, limit: int) -> str:
    stream.seek(max(0, os.fstat(stream.fileno()).st_size - limit))
    return stream.read(limit).decode("utf-8", "replace")


def _log(stream: BufferedReader, name: str, logs: dict, limit: int) -> None:
    rank = _RANK.search(name)
    if rank and int(rank[1]) == 0 and "rank0" not in logs:
        logs["rank0"] = (name, _tail(stream, limit))
        stream.seek(0)
    for chunk in iter(lambda: stream.readline(65536), b""):
        line = chunk.decode("utf-8", "replace")
        if not _BENIGN_LOG.search(line) and _ERROR.search(line):
            key = re.sub(r"0x[0-9a-f]+|\d+", "#", line.strip().lower())[:200]
            errors = logs["errors"]
            if len(errors) < 64 or key in errors:
                errors[key] = errors.get(key, 0) + 1
            if "failure" not in logs:
                position = stream.tell()
                logs["failure"] = (name, line[:512], _tail(stream, limit))
                logs["first_failing_rank"] = int(rank[1]) if rank else None
                stream.seek(position)


def _clip(text: str, limit: int, *, tail: bool = False) -> str:
    raw = text.encode("utf-8", "replace")
    return (raw[-limit:] if tail else raw[:limit]).decode("utf-8", "ignore")


def _render_logs(logs: dict) -> str:
    lines = ["# Archive logs"]
    if "failure" in logs:
        name, line, tail = logs["failure"]
        lines.append(f"## First failure in scan order · {_clip(name, 512)}\n{line}\n{_clip(tail, 4096, tail=True)}")
    if "rank0" in logs:
        name, tail = logs["rank0"]
        lines.append(f"## Rank 0 · {_clip(name, 512)}\n{_clip(tail, 4096, tail=True)}")
    lines.append("## Error fingerprints")
    lines.extend(f"- {count} × {key}" for key, count in sorted(logs["errors"].items(), key=lambda item: -item[1]))
    return _clip("\n".join(lines) + "\n", 16384)


def _database(path: Path) -> Any:
    # Only the normalized private spool is ever passed to the optional SQL engine.
    if path.stat().st_size >= 4 * 1024 * 1024:
        try:
            duckdb = importlib.import_module("duckdb")
        except (ImportError, OSError):
            pass
        else:
            connection = None
            try:
                connection = duckdb.connect(":memory:")
                connection.execute("""CREATE TABLE samples AS SELECT * FROM read_csv(?, header=false, auto_detect=false,
                           columns={'metric':'VARCHAR','value':'DOUBLE','source':'VARCHAR','worker':'VARCHAR'})""",
                           [str(path)])
                return connection
            except duckdb.Error:
                if connection is not None:
                    connection.close()
    db = sqlite3.connect(path.with_suffix(".sqlite"))
    db.execute("CREATE TABLE samples(metric TEXT, value REAL, source TEXT, worker TEXT)")
    with path.open(encoding="utf-8", newline="") as source:
        db.executemany("INSERT INTO samples VALUES(?,?,?,?)",
                       ((key, float(value), name, worker) for key, value, name, worker in csv.reader(source)))
    db.execute("CREATE INDEX ordered ON samples(metric,value)")
    return db


def _metric(db: Any, key: str, count: int, k: int) -> dict[str, Any]:
    result: dict[str, Any] = {"count": count}
    for label, p in [("min", 0), ("p50", 50), ("p95", 95), ("p99", 99), ("max", 100)]:
        offset, remainder = divmod((count - 1) * p, 100)
        pair = db.execute("SELECT value FROM samples WHERE metric=? ORDER BY value LIMIT 2 OFFSET ?",
                          [key, offset]).fetchall()
        low, high = pair[0][0], pair[-1][0]
        result[label] = low if not remainder or low == high else low * (1 - remainder / 100) + high * (remainder / 100)
    result["top_k"] = {}
    for label, agg, order in [("highest", "max", "DESC"), ("lowest", "min", "ASC")]:
        rows = db.execute(f"SELECT source,worker,{agg}(value) AS extreme FROM samples WHERE metric=? "
                          f"GROUP BY source,worker ORDER BY extreme {order},source,coalesce(worker, '') LIMIT ?", [key, k]).fetchall()
        result["top_k"][label] = [{"source": name, "rank": int(rank) if rank not in ("", None) else None, "value": value}
                                   for name, rank, value in rows]
    return result


def _summary(db: Any, k: int, first_failing_rank: int | None) -> str:
    metrics = {}
    count = db.execute("SELECT count(DISTINCT metric) FROM samples").fetchone()[0]
    keys = db.execute("SELECT metric,count(*) FROM samples GROUP BY metric ORDER BY metric LIMIT 512").fetchall()
    used = len(_json({"first_failing_rank": first_failing_rank, "metrics": {}, "omitted_metrics": count,
                      "percentiles": "linear"}).encode())
    for key, size in keys:
        metric = _metric(db, key, size, k)
        used += len(_json({key: metric}).encode()) - 3 + bool(metrics)
        if used > 40960:
            break
        metrics[key] = metric
    return _json({"first_failing_rank": first_failing_rank, "metrics": metrics, "omitted_metrics": count - len(metrics), "percentiles": "linear"})


def _manifest(root: Path, files: int, size: int, largest: list[tuple[int, str, os.stat_result]]) -> str:
    artifacts = []
    result = {"archive_path": str(root), "total_raw_files": files, "total_raw_bytes": size, "top_artifacts": artifacts}
    used = len(_json(result).encode())
    if used > 8192:
        raise ValueError("Archive path exceeds manifest capacity")
    for length, name, info in sorted(largest, reverse=True):
        with _source(root, name, info) as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        entry = {"path": name, "bytes": length, "sha256": digest}
        used += len(_json(entry).encode()) - 1 + bool(artifacts)
        if used > 8192:
            break
        artifacts.append(entry)
    return _json(result)


def _scan(root: Path, path: Path, k: int, limit: int) -> dict[str, str]:
    largest = []
    logs: dict = {"errors": {}}
    files = size = 0
    with path.open("w", encoding="utf-8", newline="") as spool:
        writer = csv.writer(spool)
        for name, info in _files(root):
            size += info.st_size
            files += 1
            heapq.heappush(largest, (info.st_size, name, info))
            if len(largest) > k:
                heapq.heappop(largest)
            suffix = Path(name).suffix.lower()
            if suffix in {".csv", ".tsv", ".jsonl", ".txt", ".log"}:
                with _source(root, name, info) as stream:
                    if suffix in {".log", ".txt"}:
                        _log(stream, name, logs, limit)
                    else:
                        _record(stream, name, writer)
    with closing(_database(path)) as db:
        summary = _summary(db, k, logs.get("first_failing_rank"))
    return {"telemetry_summary.json": summary, "archive_manifest.json": _manifest(root, files, size, largest),
            "logs_summary.md": _render_logs(logs)}


def aggregate_evidence(archive_dir: Path, out_dir: Path, *, max_log_tail_bytes: int = 16384, top_k: int = 5) -> dict:
    """Publish a bounded evidence bundle in a separate directory."""
    archive, output = archive_dir.absolute(), out_dir.absolute()
    if output.is_relative_to(archive) or archive.is_relative_to(output):
        raise ValueError("Archive and output directories must be disjoint")
    if not 1 <= top_k <= 100 or not 1 <= max_log_tail_bytes <= 16384:
        raise ValueError("Expected top-k in 1..100 and max-log-tail-bytes in 1..16384")
    with (fixed_directory(archive, "Archive"), fixed_directory(output, "Output", create=True),
          tempfile.TemporaryDirectory(dir=output.parent) as scratch):
        bundle = _scan(archive, Path(scratch) / "values.csv", top_k, max_log_tail_bytes)
        with pinned_directory(output) as fd:
            with os.scandir(output if fd is None else fd) as entries:
                for entry in entries:
                    if not entry.is_file(follow_symlinks=False) or (fd is None and is_link(output / entry.name)):
                        raise ValueError(f"Unsafe output entry {entry.name!r}: expected a regular file")
            for name, body in bundle.items():
                stage = Path(scratch) / name
                stage.write_bytes(body.encode())
                os.replace(stage, output / name if fd is None else name, dst_dir_fd=fd)
    return {"files": sorted(bundle), "bytes": sum(len(body.encode()) for body in bundle.values())}
