"""Passive dispatch binding and allowlisted diagnostics from original provider bytes."""

import io
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from ergora.agents import run_inspection
from ergora.agents.backend_adapters import pi, quota, registry
from ergora.definitions import workflows
from ergora.evidence import agent_sources
from ergora.identity import canonical_sha256, sha256_bytes
from ergora.storage import verification_cache

SHELL_TOOLS = ("command_execution", "run_command", "Bash", "bash")
_MAX_DIAG_TRACE_CHARS = 512_000
_MAX_DIAG_TRACE_TOTAL_CHARS = 8_000_000
_DIAG_TRACE_BUDGET_KEY = ("_attempt_diagnostics", "trace_budget_chars")
_ASCII_ENCODER = json.JSONEncoder(ensure_ascii=True, separators=(",", ":"))


def _within_raw_budget(value: object, max_chars: int) -> bool:
    """Reject oversized string/container payloads before JSONEncoder allocates escaped strings."""
    budget = max_chars
    stack: list[object] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            # Each UTF-16 code unit escapes to at most 6 ASCII chars, plus 2 quotes.
            if len(item) > budget:
                return False
            budget -= len(item) + 2
        elif isinstance(item, dict):
            budget -= 2
            for k, v in item.items():
                if not isinstance(k, str) or len(k) > budget:
                    return False
                budget -= len(k) + 4
                stack.append(v)
        elif isinstance(item, list | tuple):
            budget -= 2 + len(item)
            stack.extend(item)
        else:
            budget -= 6
        if budget < 0:
            return False
    return True


def _bounded_json_dumps(value: object, max_chars: int) -> str | None:
    """Serialize value as ASCII JSON, aborting immediately if output exceeds max_chars."""
    if max_chars <= 0 or not _within_raw_budget(value, max_chars):
        return None
    parts: list[str] = []
    total = 0
    for chunk in _ASCII_ENCODER.iterencode(value):
        total += len(chunk)
        if total > max_chars:
            return None
        parts.append(chunk)
    return "".join(parts)
RECEIPT_ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError)
DENIED = re.compile(
    r"\b(?:EACCES|EPERM|operation not permitted|read-only file system|tool call denied by pre-tool hook|"
    r"(?:permission|access|sandbox|isolation|policy)[ _-](?:denied|denial|blocked|violation|rejected))\b", re.I
)
_SEARCH = re.compile(r"^(?:(?:\S*/)?(?:ba|z)?sh\s+-[a-z]*c\s+['\"]?)?(?:\S*/)?(?:rg|(?:git\s+)?[ef]?grep)\b")
_BWRAP = re.compile(r"(?m)^bwrap: [^\n]*(?:Permission denied|Operation not permitted)\s*$")
_COMMAND_ERRORS = (
    ("unsafe_output_directory", "output directory contains unrelated or unsafe entries"),
    ("unsafe_output_directory", "unsafe output entry"),
    ("cuda_oom", "cuda out of memory"),
    ("nccl_error", "ncclunhandled"),
    ("nccl_error", "nccl internal error"),
    ("nccl_error", "watchdog caught collective operation timeout"),
    ("missing_module", "no module named"),
    ("missing_shared_library", "cannot open shared object file"),
    ("import_error", "importerror:"),
    ("socket_path_too_long", "af_unix path too long"),
    ("command_not_found", "command not found"),
    ("file_not_found", "no such file or directory"),
    ("out_of_memory", "out of memory"),
)


def _is_compaction(event) -> bool:
    # Compaction telemetry is provider-dependent: Pi emits compaction_end, Claude Code emits
    # system/compact_boundary, and Codex exec --json (v0.177.3) does not emit a JSON compaction
    # event (so 0 on Codex indicates unobserved telemetry rather than guaranteed zero compactions).
    kind = event.get("type")
    if kind in ("thread.compacted", "context.compacted"):
        return True
    if kind == "compaction_end":
        return (event.get("aborted") is False
                and isinstance(event.get("result"), dict)
                and not event.get("errorMessage"))
    if kind == "item.completed":
        item = event.get("item")
        return isinstance(item, dict) and item.get("type") == "compaction"
    return kind == "system" and event.get("subtype") == "compact_boundary"


def inspect_attempt(state, snap, dispatch, meters):
    aid = dispatch["agent_run_id"]
    observed = run_inspection.inspect_run(state, snap["project"], aid)
    original, prepared = observed["run"], observed["input"]
    if prepared["available"]:
        request, envelope = prepared["request"], prepared.get("leaf_envelope")
        digest = prepared["digest"]
    else:
        # Authenticate identity without reinterpreting or authorizing an obsolete composition.
        meters["reconstruction_warnings"] += 1
        if (prepared.get("state") != "invalid"
                or original["input_request"]["prompt_sha256"] != original["prompt_sha256"]):
            raise ValueError("Missing or mismatched attempt input")
        request = original["input_request"]
        digest = original["input_digest"]
        envelope = workflows.archived_input_envelope(state.root / "runs" / (aid + ".input"), request, digest)
    if (digest != dispatch["input_digest"] or request["instance"] != dispatch["node"]
            or ("task_sha256" in dispatch and request["task_sha256"] != dispatch["task_sha256"])
            or ((envelope or dispatch.get("mode") in ("task-mcp", "workspace-task-mcp"))
                and (not envelope or envelope["parent_run_id"] != snap["run_id"] or envelope["dispatch_round"] != dispatch["round"]))):
        raise ValueError("Attempt differs from the frozen dispatch")
    telemetry = observed.get("telemetry") or {}
    if telemetry.get("available") and telemetry.get("attempt_id") != aid:
        raise ValueError("Foreign telemetry receipt")
    return observed


def _rejection(record):
    if not record:
        return None
    text = str(record).casefold()
    if re.search(r"content[ _-](?:policy|filter)|content (?:was )?flagged|safety[ _-]policy", text):
        return "content_policy"
    if isinstance(record, str):
        record = {"message": record}
    if quota.has_auth_error_record(record) or re.search(r"unauthorized|invalid api key", text):
        return "auth"
    if quota.match_quota_record(record) or re.search(r"rate[ _-]limit", text):
        return "rate_limit"
    return None


def _provider_tools(event, names, finished):
    """Only terminal tool records. Never search task text or model prose for errors."""
    for name, failed, diagnostic, item, _is_mcp in _provider_tools_with_origin(event, names, finished):
        yield name, failed, diagnostic, item


def _provider_tools_with_origin(event, names, finished):
    """Terminal tool records carrying whether the provider reported them as Task MCP calls."""
    kind = event.get("type")
    if kind == "item.completed":
        item = event["item"]
        tool = item["type"]
        if tool not in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
            return
        result = item["result"] if isinstance(item.get("result"), dict) else {}
        failed = (item.get("status") == "failed" or item.get("error") is not None or bool(item.get("exit_code"))
                  or result.get("isError") or result.get("is_error"))
        yield item.get("tool", tool), failed, item.get("error") or item.get("aggregated_output", result), item, tool == "mcp_tool_call"
    elif event.get("event") == "step_update":
        step = event["step_update"]
        if step.get("step_type") == "tool" and step.get("state") in ("DONE", "ERROR"):
            index = step.get("step_index")
            if index is not None:
                if index in finished:
                    return
                finished.add(index)
            info = step.get("tool_info") or {}
            failed = step["state"] == "ERROR" or bool(info.get("error"))
            raw_name = step["tool_name"]
            is_mcp = raw_name.startswith("mcp_ergora_task_")
            yield raw_name.removeprefix("mcp_ergora_task_"), failed, info.get("error") or info.get("output"), info, is_mcp
    elif kind == "tool_execution_end":
        result = event.get("result")
        raw_name = event["toolName"]
        is_mcp = raw_name.startswith("mcp__ergora_task__")
        yield raw_name.removeprefix("mcp__ergora_task__"), event.get("isError"), result, result, is_mcp
    elif kind in ("assistant", "user"):
        content = (event.get("message") or {}).get("content")
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                raw_name = block["name"]
                is_mcp = raw_name.startswith("mcp__ergora_task__")
                names[block["id"]] = raw_name.removeprefix("mcp__ergora_task__"), block.get("input") or {}, is_mcp
            elif block.get("type") == "tool_result" and block["tool_use_id"] in names:
                name, inputs, is_mcp = names.pop(block["tool_use_id"])
                yield name, block.get("is_error"), block.get("content"), inputs, is_mcp


@dataclass
class Diagnostics:
    counts: Counter = field(default_factory=Counter)
    refs: dict = field(default_factory=lambda: defaultdict(list))
    rejections: list = field(default_factory=list)
    compactions: int = 0
    compaction_observable: bool = False

    def command(self, item, failed, diagnostic, aid, line):
        code = item.get("exit_code")
        output = str(diagnostic or "")
        if not code and _BWRAP.search(output):
            signature = "sandbox_denied"
        elif not code and not failed:
            return False
        elif DENIED.search(output):
            signature = "permission_denied"
        elif (code == 1 and _SEARCH.match(str(item.get("command", "")).strip())
              and all(re.fullmatch(r"(?:.*:)?0", row) for row in output.strip().splitlines())):
            return False
        else:
            text = output.casefold()
            signature = next((key for key, marker in _COMMAND_ERRORS if marker in text), None)
            if not signature:
                # Separate unrelated exits without copying command arguments or output into a report.
                signature = "shell_exit_" + canonical_sha256([item.get("command"), text])[:12]
        key = (signature, code if type(code) is int else None)
        self.counts[key] += 1
        if len(self.refs[key]) < 3:
            self.refs[key].append({"attempt_id": aid, "line": line})
        return True

    def include(self, identity, signal):
        self.counts.update(signal.counts)
        for key, refs in signal.refs.items():
            self.refs[key].extend({**identity, **ref} for ref in refs[:3 - len(self.refs[key])])
        self.rejections.extend({**identity, **r} for r in signal.rejections)
        self.compactions += signal.compactions

    def failures(self):
        return ({"signature": key[0], "exit_code": key[1], "count": count, "stdout_refs": self.refs[key]}
                for key, count in self.counts.most_common())

    def observe(self, state, telemetry, on_tool=None, *, on_tool_origin=None):
        if telemetry.get("source_artifact") != "stdout.txt" or not telemetry.get("source_sha256"):
            return
        aid = telemetry["attempt_id"]
        source = telemetry["source"]
        adapter = registry.for_binding({"tool": source})
        raw = agent_sources.artifact(state.root / "runs" / aid, "stdout.txt", adapter.telemetry_byte_limit)
        if sha256_bytes(raw) != telemetry["source_sha256"]:
            raise ValueError("Tool events differ from the original provider receipt")

        cache = verification_cache.current()
        cache_key = (Diagnostics.observe, source, telemetry["source_sha256"]) if cache is not None else None
        if cache is not None and cache_key is not None and cache_key in cache:
            trace = json.loads(cache[cache_key])
            for record in trace["events"]:
                if record[0] == "compaction":
                    self.compactions += 1
                else:
                    _, name, failed, diagnostic, item_meta, is_mcp, line = record
                    if name in SHELL_TOOLS:
                        failed = self.command(item_meta, failed, diagnostic, aid, line)
                    if on_tool:
                        on_tool(name, failed, diagnostic)
                    if on_tool_origin:
                        on_tool_origin(name, failed, diagnostic, is_mcp)
            if trace["compaction_observable"]:
                self.compaction_observable = True
            if trace["rejection"] is not None:
                self.rejections.append({"attempt_id": aid, "line": trace["rejection"][0], "category": trace["rejection"][1]})
            return

        event_count = 0
        claude_stream = False
        local_observable = False
        used_before = int(cache.get(_DIAG_TRACE_BUDGET_KEY, 0)) if cache is not None else _MAX_DIAG_TRACE_TOTAL_CHARS
        trace_limit = min(_MAX_DIAG_TRACE_CHARS, _MAX_DIAG_TRACE_TOTAL_CHARS - used_before)
        record_trace = cache is not None and trace_limit > 128
        recorded_chars = 0
        encoded_events: list[str] = []

        def events():
            nonlocal event_count, claude_stream, record_trace, recorded_chars
            lines = (i for i, row in enumerate(io.BytesIO(raw), 1) if row.strip())
            names, finished = {}, set()
            for event in adapter.stdout_events(raw):
                event_count += 1
                line = next(lines)
                if source == "claude-code" and event.get("type") in ("system", "assistant", "stream_event", "user"):
                    claude_stream = True
                if _is_compaction(event):
                    self.compactions += 1
                    if record_trace:
                        encoded_events.append('["compaction"]')
                        recorded_chars += 15
                        if recorded_chars > trace_limit - 128:
                            record_trace = False
                            encoded_events.clear()
                for name, failed, diagnostic, item, is_mcp in _provider_tools_with_origin(event, names, finished):
                    item_meta = (
                        {k: item[k] for k in ("exit_code", "command") if k in item}
                        if isinstance(item, dict)
                        else {}
                    )
                    if record_trace:
                        remaining = (trace_limit - 128) - recorded_chars
                        encoded_entry = _bounded_json_dumps(
                            ["tool", name, bool(failed), diagnostic, item_meta, bool(is_mcp), line],
                            remaining,
                        )
                        if encoded_entry is not None:
                            recorded_chars += len(encoded_entry) + 1
                            encoded_events.append(encoded_entry)
                            encoded_entry = None
                        else:
                            record_trace = False
                            encoded_events.clear()
                    if name in SHELL_TOOLS:
                        failed = self.command(dict(item_meta), failed, diagnostic, aid, line)
                    if on_tool:
                        on_tool(name, failed, diagnostic)
                    if on_tool_origin:
                        on_tool_origin(name, failed, diagnostic, is_mcp)
                yield line, event

        terminal = None
        if isinstance(adapter, pi.PiBackend):
            _, terminal, _ = pi.outcome(events())
            if event_count > 0:
                local_observable = True
                self.compaction_observable = True
        else:
            for line, event in events():
                kind = event.get("type")
                if kind in ("turn.failed", "turn.completed"):
                    terminal = (line, event.get("error")) if kind == "turn.failed" else None
                elif kind == "result":
                    terminal = (line, event) if event.get("is_error") else None
                elif event.get("event") == "result":
                    result = event.get("result") or {}
                    terminal = (line, result) if result.get("status") != "SUCCESS" else None
            if source == "claude-code" and (claude_stream or event_count > 1):
                local_observable = True
                self.compaction_observable = True
        rejection: list[object] | None = None
        if terminal and (category := _rejection(terminal[1])):
            rejection = [terminal[0], category]
            self.rejections.append({"attempt_id": aid, "line": terminal[0], "category": category})
        if cache is not None and cache_key is not None and record_trace:
            serialized = (
                '{"events":['
                + ",".join(encoded_events)
                + '],"compaction_observable":'
                + json.dumps(local_observable)
                + ',"rejection":'
                + json.dumps(rejection, ensure_ascii=True)
                + "}"
            )
            used_chars = int(cache.get(_DIAG_TRACE_BUDGET_KEY, 0))
            if len(serialized) <= _MAX_DIAG_TRACE_CHARS and used_chars + len(serialized) <= _MAX_DIAG_TRACE_TOTAL_CHARS:
                cache[cache_key] = serialized
                cache[_DIAG_TRACE_BUDGET_KEY] = used_chars + len(serialized)
