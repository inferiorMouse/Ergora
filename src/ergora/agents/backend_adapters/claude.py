"""Claude Code commands and structured result decoding."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

from ergora.agents.backend_adapters.base import (
    AgentBackend,
    Invocation,
    ProviderMetrics,
    TokenUsage,
    complete_sum,
    fields,
    provider_events,
    restricted_policy,
    token,
    unique_model,
)
from ergora.agents.backend_adapters.headless import read_events
from ergora.agents.backend_adapters.quota import iter_json_lines, read_bounded_file, read_bounded_tail
from ergora.evidence.mcp_cleanup import SEARCH_AUTH_ENV
from ergora.runtime.process import processes
from ergora.storage.assets import parse_json


def _verify_tool_blocks(blocks, event, names, calls):
    for block in blocks:
        if block.get("type", "").endswith("tool_use"):
            name = block.get("name")
            if block["type"] != "tool_use" or name not in names | {"StructuredOutput"}:
                raise ValueError("Claude reported a tool outside the Task MCP grant")
            calls[block["id"]] = name
        if block.get("type") == "tool_result":
            name = calls.get(block.get("tool_use_id"))
            if name is None:
                raise ValueError("Claude reported a result without a granted tool call")
            if name in names and block.get("is_error") and not isinstance(event.get("tool_use_result"), dict):
                # Recoverable server errors carry a CallToolResult. Transport failures do not.
                raise ValueError("Required task MCP transport failed; see native stdout.txt")


class ClaudeCodeBackend(AgentBackend):
    invocation_modes = ("native", "text-only", "task-mcp")
    guidance = ("Use claude auth login; authentication is not checked by this driver.",
                "Task MCP uses --bare: configure its supported API environment credentials; stored OAuth/keychain credentials are not read.")

    telemetry_artifact = "stdout.txt"
    progress_events = ("assistant", "stream_event", "result")

    @staticmethod
    def stdout_events(raw: bytes) -> Iterator[dict]:
        # Native/text-only may pretty-print a single result. Task MCP emits JSONL.
        try:
            event = fields(parse_json(raw.decode(), "Claude Code output", finite=True, bounded=True))
        except ValueError:
            yield from provider_events(raw)
        else:
            yield event

    @staticmethod
    def provider_metrics(raw: bytes) -> ProviderMetrics:
        models, results = [], []
        for event in ClaudeCodeBackend.stdout_events(raw):
            if event.get("type") == "assistant":
                models.append(fields(event.get("message")).get("model"))
            elif event.get("type") == "system" and event.get("subtype") == "init":
                models.append(event.get("model"))
            elif event.get("type") == "result":
                results.append(event)
        if len(results) != 1:
            return ProviderMetrics(unique_model(models))
        result = results[0]
        models.extend(fields(result.get("modelUsage")))
        models.append(result.get("model"))
        usage = fields(result.get("usage"))
        counters = TokenUsage(token(usage.get("input_tokens")), token(usage.get("cache_read_input_tokens")),
                              token(usage.get("output_tokens")), False if usage else None)
        total = token(usage.get("total_tokens"))
        if total is None:
            total = complete_sum((counters.input_tokens, counters.cached_input_tokens,
                                  token(usage.get("cache_creation_input_tokens")), counters.output_tokens))
        return ProviderMetrics(unique_model(models), counters, total, cache_write_tokens=usage.get("cache_creation_input_tokens"))

    def executable(self) -> str:
        return "claude"

    def composition_policy(self, mode: str) -> dict:
        credentials = ("Bare mode API environment credentials; stored OAuth/keychain are not read" if mode == "task-mcp" else
                       "Native Claude authentication or its supported environment credentials; not checked")
        return restricted_policy(mode, ["StructuredOutput"], credentials,
            {"status": "unsupported", "requested": None, "effective": None,
             "scope": "Native tools are disabled; this mode does not request an OS sandbox"})

    def command(self, request: Invocation) -> tuple[list[str], str]:
        argv = ["claude", "--print", "--output-format", "json", "--no-session-persistence"]
        if request.mode != "native":
            servers = {} if request.task_mcp is None else {"ergora_task": {"type": "stdio", **request.task_mcp}}
            if "web_search" in request.task_tools:
                servers["ergora_task"]["env"] = {SEARCH_AUTH_ENV: "${" + SEARCH_AUTH_ENV + "}"}
            argv += ["--setting-sources", "", "--restricted", "--tools", "", "--strict-mcp-config",
                     "--mcp-config", json.dumps({"mcpServers": servers})]
            if servers:
                argv[argv.index("--output-format") + 1] = "stream-json"
                argv += ["--verbose", "--bare", "--allowedTools", *("mcp__ergora_task__" + tool for tool in request.task_tools)]
            else:
                argv += ["--safe-mode"]
        elif request.role != "implementer":
            argv += ["--tools", "Read,Grep,Glob", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
        if "model" in self.binding:
            argv += ["--model", self.binding["model"]]
        if "effort" in self.binding:
            argv += ["--effort", self.binding["effort"]]
        if request.schema:
            argv += ["--json-schema", json.dumps(request.schema, sort_keys=True, separators=(",", ":"))]
        return argv, request.user_message

    def read_result(self, output: Path, request: Invocation) -> dict:
        if request.mode == "task-mcp":
            calls, result = {}, None
            names = {"mcp__ergora_task__" + tool for tool in request.task_tools}
            for event in read_events(output):
                if event.get("type") in ("assistant", "user"):
                    blocks = event["message"]["content"]
                elif event.get("type") == "stream_event" and event["event"].get("type") == "content_block_start":
                    blocks = [event["event"]["content_block"]]
                else:
                    if event.get("type") == "result":
                        result = event
                    continue
                _verify_tool_blocks(blocks, event, names, calls)
            if result is None:
                raise ValueError("Claude Code stream has no terminal result")
        else:
            result = super().read_result(output, request)
        if result.get("is_error"):
            raise ValueError("Claude Code reported an error")
        return cast(dict, result.get("structured_output"))

    def probe_commands(self, cwd: Path) -> list[tuple[str, list[str]]]:
        return [("version", [processes.resolve_program(self.executable(), cwd), "--version"])]

    @staticmethod
    def _bounded_events(output: Path) -> list[dict[str, Any]]:
        stdout = output / "stdout.txt"
        raw = read_bounded_file(stdout)
        if raw is not None:
            if not raw:
                return []
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                return iter_json_lines(raw)
            return [parsed] if isinstance(parsed, dict) else []
        tail = read_bounded_tail(stdout)
        return iter_json_lines(tail) if tail else []

    def provider_terminal_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        del request
        errors = [
            event
            for event in self._bounded_events(output)
            if event.get("type") == "result" and event.get("is_error")
        ]
        return [errors[-1]] if errors else []

    def provider_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        del request
        return [event for event in self._bounded_events(output) if event.get("type") == "error"]

    def provider_completed_turn(self, output: Path, request: Invocation) -> bool:
        del request
        results = [event for event in self._bounded_events(output) if event.get("type") == "result"]
        return bool(results) and not results[-1].get("is_error")
