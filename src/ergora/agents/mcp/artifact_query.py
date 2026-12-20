"""Launch bounded artifact queries for Task MCP under an owned worker deadline."""

import signal
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any, TypedDict, Unpack

from ergora._paths import IMPORT_ROOT
from ergora.runtime.process.windows_job import Job
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_ROWS, MAX_SECONDS, QUERY_ADAPTERS, bounded_integer
from ergora.storage.assets import observation_bytes, parse_json

QUERY_TIMEOUT = "Artifact query timed out. Narrow pattern/fields or reduce max_rows."


class QueryOptions(TypedDict, total=False):
    target: str | None
    params: dict | list | None
    max_rows: int
    max_output_bytes: int
    timeout_seconds: float


def _run_worker(argv: list[str], data: bytes, deadline: float) -> tuple[int, bytes]:
    ownership = Job() if sys.platform == "win32" else nullcontext(None)
    with ownership as job, subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as child:
        try:
            if job is not None:
                job.assign(child.pid)
            output, _ = child.communicate(data, timeout=max(0, deadline - time.monotonic()))
        except BaseException:
            child.kill()
            child.wait()
            raise
        return child.returncode, output


def query_artifact(handle: dict[str, Any], *, grant_root: Path, block_table_dir: Path, adapter: str,
                   query: str | dict, **options: Unpack[QueryOptions]) -> dict[str, Any]:
    """Query a declared handle. The worker deadline also covers verification and regex backtracking."""
    start = time.monotonic()
    if adapter not in QUERY_ADAPTERS or options.keys() - QueryOptions.__annotations__.keys():
        raise ValueError("Unsupported artifact adapter or query option")
    timeout = options.get("timeout_seconds", 10)
    if type(timeout) not in (float, int) or not 0 < timeout <= MAX_SECONDS:
        raise ValueError("timeout_seconds must be positive and at most 30")
    limit = bounded_integer(options.get("max_output_bytes", MAX_OUTPUT_BYTES), "max_output_bytes", 1, MAX_OUTPUT_BYTES)
    default_rows = MAX_ROWS if isinstance(query, dict) and "max_matches" in query else 200
    rows = bounded_integer(options.get("max_rows", default_rows), "max_rows", 1, MAX_ROWS)
    request = {**options, "adapter": adapter, "query": query, "params": options.get("params"), "handle": handle,
               "grant_root": str(grant_root.absolute()), "block_table_dir": str(block_table_dir.absolute()),
               "max_output_bytes": limit, "max_rows": rows, "deadline": start + timeout}
    # Use this import tree even when the interpreter has another version installed.
    entry = "import sys;sys.path.insert(0,sys.argv[1]);from ergora.storage.artifact_query import _worker;_worker()"
    argv = [sys.executable, "-I", "-B", "-c", entry, str(IMPORT_ROOT)]
    with tempfile.TemporaryDirectory() if adapter == "sqlite_ro" else nullcontext(None) as directory:
        # The transport must fit a full descriptor as well as an independently bounded query and its bindings.
        observation_bytes({"query": query, "params": options.get("params")}, limit=65_536)
        data = observation_bytes({**request, "directory": directory}, limit=524_288)
        try:
            status, frame = _run_worker(argv, data, request["deadline"])
        except subprocess.TimeoutExpired:
            raise ValueError(QUERY_TIMEOUT) from None
        if sys.platform != "win32" and status == -signal.SIGALRM:
            raise ValueError(QUERY_TIMEOUT)
        if status:
            raise ValueError("Artifact query worker failed")
    if len(frame) > MAX_OUTPUT_BYTES:
        raise ValueError("Artifact query response exceeds transport limit")
    response = parse_json(frame.decode(), "Artifact query result")
    elapsed = time.monotonic() - start
    if elapsed > timeout:
        raise ValueError(QUERY_TIMEOUT)
    if "error" in response:
        raise ValueError(response["error"])
    response["receipt"]["wall_ms"] = int(elapsed * 1000)
    return response
