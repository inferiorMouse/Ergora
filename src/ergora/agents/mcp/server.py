"""Serve and probe Task MCP over stdio with a bounded per-call audit."""

import asyncio
import base64
import hashlib
import json
import os
import signal
import sys
import threading
import time
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Annotated, Any, cast

import ergora.agents.mcp.audit as mcp_audit
import ergora.agents.mcp.resources as mcp_resources
import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.mcp.search as mcp_search
import ergora.agents.mcp.view as mcp_view
from ergora.agents.repository import git_blobs, git_proxy
from ergora.evidence import mcp_cleanup
from ergora.identity import canonical_sha256
from ergora.runtime.budget_clock import LeafClock
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, QueryAdapter, QueryTarget


def verify_runtime_ready(scope_path: Path, digest: str) -> None:
    """Import the MCP stdio runtime and construct the scoped server in-process without spawning a probe."""
    try:
        import anyio  # noqa: F401
        import mcp.server
        import mcp.server.stdio
        import mcp.types  # noqa: F401
    except ImportError as error:
        raise ValueError("Task MCP requires a working mcp 2.3.0 installation; reinstall 'ergora[task-mcp]'") from error
    with mcp_view.ResourceView.load(scope_path, digest) as view:
        try:
            _build_server(view)
        except ValueError:
            raise
        except Exception as error:
            raise ValueError(f"Task MCP server initialization failed: {error}") from error


def launch(scope: dict, audit: Path, *, clock: LeafClock | None = None) -> dict:
    args = ["-I", "-B", "-m", "ergora.agents.mcp.server"]
    if clock is not None:
        args.extend(clock.arguments())
    return {"command": sys.executable, "args": [*args, scope["path"], scope["sha256"], str(audit)]}


_LIST_TOOL_DESCRIPTION = (
    "List read-only resources. Omit path for all or supply a virtual directory. "
    "Entries with inlined_in_prompt=true are already in the prompt. "
    "Entries with optional_reference=true are on-demand Skill reference cards; read only those relevant to the task. "
    "Use max_entries=1–100 and offset=next_offset. Repo pages may share top-level kind and commit. Pass compact=false for per-file fields."
)
_READ_TOOL_DESCRIPTION = (
    "Read a scoped resource by virtual URI or exact operator-evidence selector "
    "(e.g. operator-evidence/0001). Use inlined_in_prompt=false entries for Skill attachments, "
    "on-demand optional_reference=true Skill references, frozen operator evidence, and spilled upstream outputs. "
    "Read ordinary text and Markdown attachments here by path. Prefer line-native reading with inclusive 1-based "
    "start_line/end_line (end_line >= start_line is an inclusive ending line number, not a line count; "
    "mutually exclusive with offset); text pages snap to complete lines and return "
    "start_line, end_line, total_lines, next_line, and eof. "
    "Paginate with start_line=next_line, or offset=next_offset whenever eof=false and next_line is null "
    "(default max_bytes=65536)."
)


def _read_tool_description(max_response_bytes: int) -> str:
    if max_response_bytes >= git_blobs._PAGE_BYTES:
        return _READ_TOOL_DESCRIPTION
    return _READ_TOOL_DESCRIPTION.replace("default max_bytes=65536", f"at most {max_response_bytes} serialized bytes")


@dataclass(kw_only=True)
class _GrepArguments:
    """Flat input schema advertised to MCP clients."""
    literal: str | None = None
    literals: list[str] | None = None
    path: str = ""
    path_glob: str | None = None
    ignore_case: bool = False
    cursor: int = 0
    max_scan_bytes: int = git_blobs._SCAN_BYTES
    max_hits: int = 100


@dataclass(kw_only=True)
class _QueryArguments:
    """Omit target to prefer a compatible index, falling back to raw.
    structured_filter takes a query object (no params, 64 KiB per line).
    Use {"mode":"regex","pattern":"..."}, {"mode":"lines"} or, for NDJSON objects,
    {"mode":"ndjson_filter","filter":{"key":"ms","op":"gt","value":5}}.
    Use zero-based start_line and positive max_matches. NDJSON supports fields (array of names),
    order_by (numeric field, descending) and eq, contains, gt, gte, lt, lte.
    sqlite_ro takes one read-only SQL string with optional params (array or object).
    """
    uri: str
    adapter: QueryAdapter
    query: str | dict
    params: dict | list | None = None
    target: QueryTarget | None = None
    max_rows: int | None = None
    max_output_bytes: int = MAX_OUTPUT_BYTES
    timeout_seconds: float = 10


def _client_errors(fn):
    from mcp.server.mcpserver.exceptions import ToolError

    @wraps(fn)
    def call(*args, **kwargs):
        try:
            result = fn(*args, **kwargs)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        if isinstance(result, dict):
            return json.dumps(result, separators=(",", ":"), ensure_ascii=False)
        return result
    return call


def _read_arguments_schema(*, include_symbol: bool):
    from pydantic import Field

    @dataclass(kw_only=True)
    class _SchemaReadArguments:
        path: str
        start_line: Annotated[
            int | None,
            Field(description="Inclusive 1-based starting line number (mutually exclusive with offset)."),
        ] = None
        end_line: Annotated[
            int | None,
            Field(description="Inclusive 1-based ending line number (>= start_line), not a line count."),
        ] = None
        offset: int | None = None
        max_bytes: int | None = None

    if not include_symbol:
        return _SchemaReadArguments

    @dataclass(kw_only=True)
    class _SchemaSymbolReadArguments(_SchemaReadArguments):
        symbol: str | None = None

    return _SchemaSymbolReadArguments


def _build_server(view: mcp_view.ResourceView, observe=None):
    from mcp.server import MCPServer
    from mcp.types import ToolAnnotations

    middleware = [observe] if observe is not None else []
    server = MCPServer("ergora-task", version="1", middleware=middleware, log_level="ERROR")
    annotations = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)  # pyright: ignore[reportCallIssue]

    has_repo = "repo_view" in view.document
    search = view.document.get("network") == ["web_search"]
    if view.document["tools"] != mcp_scope.scope_tools(view.external | view.packet_files, view.document.get("repo_view"), web_search=search):
        raise ValueError("Task MCP tool inventory differs from the current grant")

    has_context = any(uri.startswith("context/") for uri in view.external)

    code_limit = f"{mcp_resources._MAX_OUTLINE_BYTES // 1024} KiB"
    context_limit = f"{mcp_resources.MAX_CONTEXT_ARTIFACT_BYTES // (1024 * 1024)} MiB"
    symbol_roots = ", ".join(f"{root} (up to {limit})" for root, granted, limit in (
        ("repo/", has_repo, code_limit), ("context/", has_context, context_limit),
        ("packet/", view.packet_files, code_limit),
    ) if granted)

    @wraps(_read_arguments_schema(include_symbol=bool(symbol_roots)))
    def read_resource(**arguments):
        return view.read(**arguments)

    description = _read_tool_description(view.max_response_bytes)
    if symbol_roots:
        description += f" Use symbol (e.g. Class.method) for Python files under {symbol_roots} with absolute lines or a byte offset."
        description += " Find symbols with outline."
        if has_repo or view.packet_files:
            description += " Exact ast-grep names also work for repository or packet files."
        description += " Repeat symbol with next_line or next_offset while truncated=true. eof refers to the entire file."
    listing = _LIST_TOOL_DESCRIPTION
    if view.experiments.descriptor is not None:
        listing += " List experiments/ by round and measurement for authorized evidence."
    server.add_tool(_client_errors(view.list), name="list", description=listing, annotations=annotations, structured_output=False)
    server.add_tool(_client_errors(read_resource), name="read", description=description, annotations=annotations, structured_output=False)
    if symbol_roots:
        server.add_tool(_client_errors(view.outline), name="outline", annotations=annotations, structured_output=False,
                        description=f"On large code files under {symbol_roots}, use outline(path) before read "
                                    "to save context. Pick a qualified symbol or start_line/end_line from the returned spans. "
                                    "Python uses AST. Rust, C++, CUDA (C++ grammar), TS, JS and Go use ast-grep when available. "
                                    "Lexical results cover one line. Continue with offset=next_offset. No delivery credit.")

    if has_repo:
        @wraps(_GrepArguments)
        def grep_resource(**arguments):
            return view.grep(**arguments)

        server.add_tool(_client_errors(grep_resource), name="grep", annotations=annotations, structured_output=False,
                        description="Search one UTF-8 literal (literal) or up to 8 literals in a single pass (literals, mutually exclusive; "
                                    "1–1024 bytes each) in pinned repository files. Optional path restricts search to "
                                    "a repo file or directory prefix (e.g. 'repo/src' or 'repo/src/app.py'); omit or pass '' "
                                    "for all repo/ files. path_glob further filters repository-relative paths "
                                    f"(case-sensitive fnmatch, up to {mcp_search.MAX_PATH_GLOB} characters, '*' spans '/', "
                                    "e.g. 'src/*.rs'). Optional ASCII case folding. Resume the same search with "
                                    "cursor=next_cursor. Each hit returns uri, byte offset, 1-based line number, and a bounded "
                                    "single-line preview. Files with NUL in the first 64 KiB are listed in skipped_files.")

    if search:
        server.add_tool(_client_errors(view.web_search), name="web_search", structured_output=False,
                        annotations=annotations.model_copy(update={"open_world_hint": True}),
                        description="Search public technical references for untrusted snippets. Keep queries generic and public. "
                                    "Never send proprietary code, internal hostnames, private data or credentials. "
                                    "Without a configured provider, source selects a public API (pypi takes a package name).")

    if view.external:
        # The SDK inspects the wrapped signature to publish and validate each named wire argument.
        @wraps(_QueryArguments)
        def query_resource(**arguments):
            if arguments.get("max_rows") is None:
                arguments.pop("max_rows", None)
            return view.query(**arguments)

        server.add_tool(_client_errors(query_resource), name="query", annotations=annotations, structured_output=False,
                        description=f"{mcp_view.QUERY_GUIDE}\n{_QueryArguments.__doc__}")

    return server


def _audit_call(view: mcp_view.ResourceView, name: str, success: bool, payload: dict, arguments: dict) -> dict:
    fields: dict = {"tool": name}
    result = json.loads(payload["content"][0]["text"]) if success else payload.get("content", [])
    if success and name == "read":
        uri = result["uri"]
    elif name == "grep":
        raw_path = arguments.get("path", "")
        uri = "repo" if raw_path == "" else raw_path
    else:
        uri = arguments.get("path", arguments.get("uri", ""))
    if not success:
        op_offset = None
    elif name == "read":
        op_offset = result["offset"]
    elif name == "grep":
        op_offset = arguments.get("cursor", 0)
    else:
        op_offset = arguments.get("offset", 0)
    operation = {"attempt": view.document["run_id"], "commit": view.document.get("repo_view", {}).get("commit"),
                 "tool": name, "success": success, "uri": uri if isinstance(uri, str) and len(uri) <= 1100 else None,
                 "offset": op_offset,
                 "arguments_sha256": canonical_sha256(arguments), "output_sha256": canonical_sha256(result)}
    fields.update(operation=operation, operation_sha256=canonical_sha256(operation))
    if not success or name not in ("read", "query"):
        return fields
    returned = result
    if name == "query":
        receipt = returned["receipt"]
        fields.update(receipt=receipt, receipt_sha256=canonical_sha256(receipt))
    else:
        content = (returned["content"].encode() if returned["encoding"] == "utf-8"
                   else base64.b64decode(returned["content"], validate=True))
        read = {key: returned[key] for key in ("uri", "sha256", "size", "offset")}
        read["bytes"] = len(content)
        if kind := view._list_entry(read["uri"]).get("kind"):
            if kind not in ("packet_file", "external_artifact", "repo_file"):
                raise ValueError("Unknown mounted read kind")
            read.update(kind=kind, slice_sha256=hashlib.sha256(content).hexdigest())
            fields["receipt_sha256"] = canonical_sha256(read)
        fields["read"] = read
    return fields


class _AuditCapacityReached(ValueError):
    pass


class _AuditWriter:
    """One stdio process owns each audit. Reserve both terminal records before serving a reply."""

    def __init__(self, stream, digest: str):
        self.stream = stream
        self.identity = {"pid": os.getpid(), "scope_sha256": digest}
        self.closed = self.encode({"event": "closed"})
        self.capacity = self.encode({"event": "audit_capacity"})
        self.exhausted = False

    def encode(self, fields: dict) -> bytes:
        return (json.dumps({**self.identity, **fields}) + "\n").encode()

    def record(self, **fields) -> None:
        raw = self.encode(fields)
        if not self.exhausted and self.stream.tell() + len(raw) + len(self.capacity) + len(self.closed) <= mcp_cleanup.MAX_AUDIT_BYTES:
            self.stream.write(raw)
            return
        if not self.exhausted:
            self.stream.write(self.capacity)
            self.exhausted = True
        raise _AuditCapacityReached("Task MCP audit capacity reached")


async def _stdin_lines():
    # The SDK's default reader waits in a blocking readline thread. A pipe reader
    # lets a full audit cancel an idle connection while the client still owns stdin.
    reader = asyncio.StreamReader(limit=sys.maxsize)
    with os.fdopen(os.dup(sys.stdin.fileno()), "rb", buffering=0) as pipe:
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), pipe)
        try:
            async for line in reader:
                yield line.decode("utf-8", errors="replace")
        finally:
            transport.close()


class _GracefulShutdown(BaseException):
    """Signal-triggered graceful shutdown before or after the stdio event loop."""


def _can_manage_sigterm() -> bool:
    return (
        os.name == "posix"
        and hasattr(signal, "SIGTERM")
        and threading.current_thread() is threading.main_thread()
    )


@contextmanager
def _sigterm_as_graceful_shutdown():
    if not _can_manage_sigterm():
        yield
        return

    def _handle(_signum, _frame):
        raise _GracefulShutdown()

    previous = signal.signal(signal.SIGTERM, _handle)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def _loop_sigterm_cancel(lifetime):
    installed = False
    if _can_manage_sigterm():
        loop = asyncio.get_running_loop()
        with suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(signal.SIGTERM, lifetime.cancel)
            installed = True
    try:
        yield
    finally:
        if installed:
            masked = False
            if hasattr(signal, "pthread_sigmask"):
                with suppress(OSError, ValueError):
                    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
                    masked = True
            try:
                with suppress(NotImplementedError, RuntimeError, ValueError):
                    asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
                # Keep SIGTERM ignored while unwinding into serve()'s closed-event flush.
                with suppress(ValueError):
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
            finally:
                if masked:
                    with suppress(OSError, ValueError):
                        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


def _clock_notice(clock: LeafClock) -> tuple[float, dict]:
    remaining = clock.deadline_monotonic - time.monotonic()
    delay = remaining - min(clock.effective_leaf_seconds / 5, 180.0)
    return delay, {"remaining_seconds": max(0, round(remaining, 3)), "deadline_utc": clock.deadline_utc}


def _clock_tier_notice(clock: LeafClock, sent_tiers: set[str]) -> dict | None:
    remaining = max(0.0, clock.deadline_monotonic - time.monotonic())
    effective = float(clock.effective_leaf_seconds)
    final_threshold = min(effective / 5, 180.0)
    tiers = (
        ("final", final_threshold),
        ("20pct", effective * 0.2),
        ("50pct", effective * 0.5),
    )
    due = [name for name, threshold in tiers if remaining <= threshold]
    if not due or due[0] in sent_tiers:
        return None
    sent_tiers.update(due)
    return {"remaining_seconds": round(remaining, 3), "deadline_utc": clock.deadline_utc}


def _mark_final_clock_sent(sent_tiers: set[str]) -> None:
    sent_tiers.update(("final", "20pct", "50pct"))


async def _notify_clock(session, clock: LeafClock) -> None:
    import anyio

    delay, notice = _clock_notice(clock)
    while delay > 0:
        await asyncio.sleep(delay)
        delay, notice = _clock_notice(clock)
    with suppress(anyio.BrokenResourceError, anyio.ClosedResourceError, OSError):
        await session.send_log_message("info", notice)


async def _serve_stdio(view, writer, clock: LeafClock | None = None):
    import anyio
    from mcp.server.stdio import stdio_server

    sent_clock_tiers: set[str] = set()
    clock_notified_async = False

    async def observe(ctx, call_next):
        nonlocal clock_notified_async
        if writer.exhausted:
            raise ValueError("Task MCP audit capacity reached")
        result = await call_next(ctx)
        if clock is not None and not clock_notified_async and ctx.method == "notifications/initialized":
            clock_notified_async = True
            notices.start_soon(_notify_clock, ctx.session, clock)
            if _clock_notice(clock)[0] <= 0:
                _mark_final_clock_sent(sent_clock_tiers)
        if ctx.method in ("initialize", "tools/list", "tools/call"):
            payload = result.model_dump(mode="json", by_alias=True) if hasattr(result, "model_dump") else result
            fields = {"method": ctx.method, "protocol_version": ctx.protocol_version,
                      "success": not payload.get("isError", False)}
            if ctx.method == "tools/list":
                fields["tools"] = sorted(tool["name"] for tool in payload["tools"])
            if ctx.method == "tools/call":
                fields.update(_audit_call(view, ctx.params.get("name"), fields["success"], payload,
                                          ctx.params.get("arguments") or {}))
            try:
                writer.record(**fields)
            except _AuditCapacityReached:
                lifetime.cancel()
                raise
            # Deliver tiered remaining-time metadata on tools/call for both handshake and handshake-free clients.
            if (
                clock is not None
                and ctx.method == "tools/call"
                and (notice := _clock_tier_notice(clock, sent_clock_tiers)) is not None
            ):
                payload.setdefault("_meta", {})["ergora/clock"] = notice
                return payload
        return result

    server = _build_server(view, observe)._lowlevel_server
    with anyio.CancelScope() as lifetime, _loop_sigterm_cancel(lifetime):
        async with aclosing(_stdin_lines()) as lines, stdio_server(stdin=cast(Any, lines)) as (requests, responses):
            async with anyio.create_task_group() as notices:
                try:
                    await server.run(requests, responses, server.create_initialization_options())
                finally:
                    notices.cancel_scope.cancel()


def serve(path: Path, digest: str, audit: Path, clock: LeafClock | None = None) -> None:
    # -I ignores Python path/user-site injection before module execution. This
    # service only needs per-attempt host access, never provider credentials.
    environment = {key: value for key, value in os.environ.items() if key in (
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
        "LANG", "LC_ALL", "PYTHONUTF8", "PYTHONIOENCODING", git_proxy.GIT_STORE_SOCKET_ENV, git_proxy.GIT_STORE_AUTH_ENV,
        mcp_cleanup.SEARCH_AUTH_ENV)}
    os.environ.clear()
    os.environ.update(environment)

    mcp_scope.check_available()
    with mcp_view.ResourceView.load(path, digest) as view:
        import fcntl

        import anyio

        from ergora.runtime.process import process_identity

        with audit.open("ab", buffering=0) as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if stream.tell():
                raise ValueError("Task MCP requires an unused audit file")
            writer = _AuditWriter(stream, digest)
            with _sigterm_as_graceful_shutdown():
                try:
                    with suppress(_GracefulShutdown):
                        writer.record(event="started", identity=process_identity.identity(os.getpid()), environment_keys=sorted(os.environ))
                        anyio.run(_serve_stdio, view, writer, clock)
                finally:
                    if stream.tell():
                        if _can_manage_sigterm():
                            signal.signal(signal.SIGTERM, signal.SIG_IGN)
                        stream.write(writer.closed)


async def _cancel_probe_on_stop(scope, stop_requested, remaining) -> None:
    import anyio

    while True:
        if stop_requested() or (remaining is not None and remaining() <= 0):
            scope.cancel()
            return
        await anyio.sleep(.05)


def _probe_error_detail(error: BaseException) -> str:
    detail = f"{type(error).__name__}: {error}"
    if isinstance(error, BaseExceptionGroup):
        return "\n".join([detail, *(_probe_error_detail(child) for child in error.exceptions)])
    return detail


def _verify_tool_inventory(tools, expected: list[str]) -> list[str]:
    names = sorted(tool.name for tool in tools)
    if names != expected:
        raise ValueError("Invalid Task MCP tool inventory")
    if "outline" in names:
        schemas = {tool.name: tool.input_schema["properties"] for tool in tools}
        if "symbol" not in schemas["read"] or "path" not in schemas["outline"]:
            raise ValueError("Task MCP structural read schema is incomplete")
    return names


async def _probe_resources(session, names: list[str]) -> None:
    from mcp.types import TextContent

    result = await session.call_tool("list", {})
    if result.is_error:
        raise ValueError("Task MCP resource probe failed")
    if "grep" in names:
        listing = await session.call_tool("list", {"path": "repo", "max_entries": 1})
        first = listing.content[0]
        if not isinstance(first, TextContent) or listing.is_error:
            raise ValueError("Task MCP repository inventory probe failed")
        entries = json.loads(first.text)["files"]
        if entries and (await session.call_tool("read", {"path": entries[0]["uri"], "max_bytes": 1})).is_error:
            raise ValueError("Task MCP repository read probe failed")


async def probe(configuration: dict, stderr: Path, *, stop_requested=None, remaining=None) -> dict:
    stopped = stop_requested or (lambda: False)
    stage = "spawn"
    try:
        try:
            import anyio
            from mcp import ClientSession
            from mcp.client.stdio import StdioServerParameters, stdio_client
        except ImportError as error:
            raise ValueError("Task MCP requires a working mcp 2.3.0 installation; reinstall 'ergora[task-mcp]'") from error
        if stopped():
            raise ValueError('Parent stopped before task MCP preflight')
        scope, digest, audit = mcp_cleanup.launch_scope(configuration)
        expected_tools = mcp_cleanup.read_scope(scope, digest)["tools"]
        limit = min(30, remaining()) if remaining is not None else 30
        read_timeout = max(1.0, min(20.0, float(limit)))
        with stderr.open("w", encoding="utf-8") as errors:
            with anyio.fail_after(limit):
                async with anyio.create_task_group() as group:
                    if stop_requested is not None:
                        group.start_soon(_cancel_probe_on_stop, group.cancel_scope, stopped, remaining)
                    names: list[str] = []
                    async with (
                        stdio_client(StdioServerParameters(**configuration), errlog=errors) as (reader, writer),
                        ClientSession(reader, writer, read_timeout_seconds=read_timeout) as session,
                    ):
                        stage = "initialize"
                        await session.initialize()
                        stage = "tools/list"
                        tools = await session.list_tools()
                        names = _verify_tool_inventory(tools.tools, expected_tools)
                        stage = "tools/call"
                        await _probe_resources(session, names)
                        stage = "close"
                    group.cancel_scope.cancel()
                if remaining is not None and remaining() <= 0:
                    raise TimeoutError("Task MCP preflight deadline expired")
                if stopped():
                    raise ValueError('Parent stopped during task MCP preflight')
                raw = mcp_audit.read_audit(audit)
                receipt = mcp_audit.native_receipt(raw, audit, digest, expected_tools=names)
                return {"initialized": True, "tools": names, "read_only_probe": "succeeded",
                        "receipt": receipt, "cleanup": mcp_cleanup.verify_cleanup(raw, digest)}
    except (Exception, BaseExceptionGroup) as error:
        message = f"Task MCP preflight failed at {stage} ({stderr.name}): {_probe_error_detail(error)}"
        with stderr.open("a", encoding="utf-8") as errors:
            errors.write("\n" + message + "\n")
        if isinstance(error, BaseExceptionGroup) and not isinstance(error, Exception):
            raise BaseExceptionGroup(message, error.exceptions) from error
        raise ValueError(message) from error


if __name__ == "__main__":
    if len(sys.argv) not in (4, 8):
        raise SystemExit("Usage: python -m ergora.agents.mcp.server [--clock SECONDS DEADLINE UTC] SCOPE SHA256 AUDIT")
    serve(Path(sys.argv[-3]), sys.argv[-2], Path(sys.argv[-1]), LeafClock.parse(sys.argv[1:-3]))
