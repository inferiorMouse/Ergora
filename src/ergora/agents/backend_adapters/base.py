"""Shared native Agent backend invocation contract."""

import hashlib
import io
import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

from ergora.configuration import catalog as components
from ergora.configuration import validation as contracts
from ergora.evidence import agent_sources
from ergora.runtime.budget_clock import LeafClock
from ergora.runtime.process import processes
from ergora.storage.assets import parse_json

ProgressKind = Literal["stdout", "stderr", "provider_heartbeat", "provider_progress"]
TerminationReason = Literal["completed", "timeout_wall", "timeout_inactivity", "cancelled", "failed", "policy_failed"]


class MalformedResultJSON(json.JSONDecodeError):
    """Syntax error in the final answer, distinct from corrupt transport or tool records."""


def parse_result_json(text: str, label: str | None = None) -> dict:
    try:
        return parse_json(text, label, finite=True, bounded=True) if label else json.loads(text)
    except json.JSONDecodeError as error:
        raise MalformedResultJSON(error.msg, error.doc, error.pos) from None


class ProgressEvent(TypedDict):
    attempt_id: str
    monotonic_seconds: float
    source: str
    kind: ProgressKind
    successful_reads: NotRequired[int]
    successful_lists: NotRequired[int]
    failed_reads: NotRequired[int]


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    # True for inclusive input, False for separately counted cache, None when unknown.
    cache_included_in_input: bool | None = None


@dataclass(frozen=True)
class _ReportedMetrics:
    observed_model_id: str | None = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    total_tokens: int | None = None


@dataclass(frozen=True, kw_only=True)
class ProviderMetrics(_ReportedMetrics):
    # Optional native observations are projections only. Never extend the sealed receipt.
    cache_write_tokens: object = None
    total_excludes_cache: bool = False
    reasoning_tokens: object = None

    def normalized_tokens(self) -> dict[str, int | None]:
        usage = self.usage
        inputs = token(usage.input_tokens)
        reads = token(usage.cached_input_tokens)
        output = token(usage.output_tokens)
        reasoning = token(self.reasoning_tokens)
        uncached = visible = None
        if usage.cache_included_in_input is False:
            uncached = inputs
        elif usage.cache_included_in_input is True and inputs is not None and reads is not None:
            if reads > inputs:
                raise ValueError("Cache reads exceed inclusive input")
            uncached = inputs - reads
        if output is not None and reasoning is not None:
            if reasoning > output:
                raise ValueError("Reasoning exceeds inclusive output")
            visible = output - reasoning
        total = token(self.total_tokens)
        if total is not None and total < (inputs or 0) + (output or 0):
            raise ValueError("Input and output exceed provider total")
        write_count = token(self.cache_write_tokens)
        normalized = total
        if usage.cache_included_in_input is False:
            cached = (reads or 0) + (write_count or 0)
            if self.total_excludes_cache:
                normalized = total + cached if total is not None else None
            elif total is not None and total < (inputs or 0) + (output or 0) + cached:
                raise ValueError("Input, cache and output exceed provider total")
        return {"uncached_input_tokens": uncached, "cache_read_tokens": reads,
                "cache_write_tokens": write_count, "output_tokens": output,
                "visible_output_tokens": visible, "reasoning_tokens": reasoning,
                "total_tokens": total, "normalized_total": normalized}


@dataclass(frozen=True, kw_only=True)
class AdapterTelemetry(_ReportedMetrics):
    attempt_id: str
    monotonic_seconds: float
    source: str
    termination_reason: TerminationReason
    source_artifact: str | None
    source_sha256: str | None
    evidence_state: str


def token(value: object) -> int | None:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("Invalid provider token counter")
    return value


def complete_sum(values: Iterable[int | None]) -> int | None:
    total = 0
    for value in values:
        if value is None:
            return None
        total += value
    return total


def fields(value: object) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Invalid provider metadata object")
    return value


def unique_model(values: Iterable[object]) -> str | None:
    models = {v for v in values if isinstance(v, str) and 0 < len(v) <= 256 and v.strip() and v.isprintable()}
    return models.pop() if len(models) == 1 else None


def provider_events(raw: bytes) -> Iterator[dict]:
    for line in io.BytesIO(raw):
        if line.strip():
            event = parse_json(line.decode(), "Provider event", finite=True, bounded=True)
            if not isinstance(event, dict):
                raise ValueError("Expected a provider event object")
            yield event


def restricted_policy(mode: str, native_tools: list[str], credentials: str, sandbox: dict) -> dict:
    task = mode == "task-mcp"
    return {"mode": mode,
        "basis": "Backend implementation contract; installed CLI, authentication and provider capacity have not been probed",
        "model_tools": ("explicit frozen task MCP tools; " if task else "no file, shell, web or MCP tools; ") +
                       "native response/interaction tools may remain",
        "native_companion_tools": native_tools,
        "resources": "complete inline instructions/context; declared fixed resources via MCP" if task else
                     "complete inline instructions/context; Skill attachments unavailable to this mode",
        "ambient_configuration": "disabled by native CLI options",
        "authentication": credentials, "host_isolation": "not provided",
        "capabilities": {
            "inline_material": {"status": "enforced", "effective": "complete inherited instructions/context and operator prompt",
                                "scope": "byte delivery, not model understanding or a provider context-window guarantee"},
            "fixed_resource_read": {"status": "enforced" if task else "unsupported",
                                    "effective": "selected structural chain's declared fixed resources" if task else []},
            "workspace_read": {"status": "unsupported", "effective": []},
            "write": {"status": "unsupported", "effective": []},
            "shell": {"status": "unsupported", "effective": False},
            "tool_network_origins": {"status": "unsupported", "effective": []},
            "task_mcp": {"status": "enforced" if task else "unsupported", "tools": ["list", "read"] if task else []},
            "external_mcp": {"status": "unsupported", "effective": []},
            "backend_sandbox": sandbox,
            "host_isolation": {"status": "unsupported", "effective": "trusted user/process boundary"}},
        "infrastructure": "Inference HTTP, stdio subprocesses, logs and State writes remain trusted infrastructure"}


@dataclass(frozen=True)
class Invocation:
    role: str
    prompt: str
    cwd: Path
    protocol: Path
    timeout: float | None
    schema: dict | None
    mode: str = "native"
    task_mcp: dict | None = None
    session: dict | None = None
    leaf_clock: LeafClock | None = None

    @property
    def user_message(self) -> str:
        """Keep the compiled prefix and its replay digest independent of invocation time."""
        return self.prompt + self.leaf_clock.framing() if self.leaf_clock else self.prompt

    @cached_property
    def task_tools(self) -> list[str]:
        from ergora.evidence.mcp_cleanup import TOOLS, launch_tools

        if self.task_mcp is not None:
            return launch_tools(self.task_mcp)
        return list(TOOLS) if self.mode == "task-mcp" else []


class AgentBackend(ABC):
    authentication = "not_checked"
    guidance: tuple[str, ...] = ()
    invocation_modes = ("native",)

    def __init__(self, binding: dict, options: dict):
        self.binding = binding
        self.options = options

    def validate_binding(self, role: str, *, formal: bool = False) -> None:
        contracts.validate(self.binding, components.COMPONENTS[self.binding["tool"]]["configuration"], f"{role} binding")

    @abstractmethod
    def executable(self) -> str:
        """Return the executable selected by this binding."""

    def available(self, cwd: Path) -> bool:
        try:
            processes.resolve_program(self.executable(), cwd)
        except (OSError, ValueError):
            return False
        return True

    def check_invocation(self) -> None:
        """Reject unsupported runtime modes before creating protocol files."""
        return None

    def check_mode(self, mode: str) -> None:
        if mode not in self.invocation_modes:
            raise ValueError(f"{self.binding['tool']} does not support {mode} composition calls")

    def max_prompt_bytes(self, mode: str) -> int | None:
        """Return the adapter's compiled UTF-8 prompt limit for this mode, if defined."""
        return None

    def task_prompt_framing_bytes(self, mode: str, tools: list[str]) -> int:
        """Additional UTF-8 user message bytes for the scoped provider invocation."""
        return 0

    def max_task_mcp_response_bytes(self) -> int | None:
        """Return the serialized Task MCP tool response limit for this backend, if bounded."""
        return None

    def delivered_task_mcp_read_digests(self, output: Path, scope: dict, *, interrupted: bool = False,
                                        expected_sha256: str | None = None) -> frozenset[str] | None:
        """Return intact native Task MCP read output digests when delivery must be cross-checked."""
        return None

    def check_prompt_size(self, mode: str, prompt_bytes: int) -> None:
        """Check the complete compiled UTF-8 length against the selected mode's transport limit."""
        return None

    def composition_policy(self, mode: str) -> dict:
        """Describe an admitted restricted mode; declaring its name is insufficient."""
        raise ValueError(f"{self.binding['tool']} has no composition capability contract for {mode}")

    def inference_routing(self, mode: str) -> dict | None:
        """Return sanitized inference-routing diagnostics for restricted calls when supported."""
        return None

    @abstractmethod
    def command(self, request: Invocation) -> tuple[list[str], str]:
        """Prepare the native command and stdin in an existing protocol directory."""

    def invocation_cwd(self, request: Invocation) -> Path:
        """Return the working directory prepared for the native command."""
        return request.cwd

    def read_result(self, output: Path, request: Invocation) -> dict:
        return json.loads((output / "stdout.txt").read_text(encoding="utf-8"))

    def validate_native_completion(self, output: Path, request: Invocation) -> None:
        """Check any backend-specific completion evidence for a plain invocation."""
        return None

    def provider_terminal_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        """Extract bounded terminal provider failure envelopes (distinct from transient stream warnings)."""
        del output, request
        return []

    def provider_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        """Extract bounded non-terminal provider-channel error envelopes (never model prose or tool output)."""
        del output, request
        return []

    def provider_completed_turn(self, output: Path, request: Invocation) -> bool:
        """Return True when the native protocol explicitly reported a completed non-error turn."""
        del output, request
        return False

    telemetry_artifact: str | None = None
    telemetry_byte_limit = 8_388_608
    telemetry_in_protocol = False
    stdout_events = staticmethod(provider_events)

    @staticmethod
    def provider_metrics(raw: bytes) -> ProviderMetrics:
        return ProviderMetrics()

    @classmethod
    def telemetry(cls, output: Path, reason: TerminationReason, monotonic_seconds: float, *, source: str) -> AdapterTelemetry:
        return cls.decode_telemetry(output, reason, monotonic_seconds, source=source)[0]

    @classmethod
    def decode_telemetry(cls, output: Path, reason: TerminationReason, monotonic_seconds: float,
                         *, source: str) -> tuple[AdapterTelemetry, ProviderMetrics]:
        """Decode and hash the same bounded bytes from this attempt's fixed provider artifact."""
        metrics = ProviderMetrics()
        digest = None
        state = "unsupported"
        if cls.telemetry_artifact:
            directory = output.with_name(output.name + ".protocol") if cls.telemetry_in_protocol else output
            try:
                raw = agent_sources.artifact(directory, cls.telemetry_artifact, cls.telemetry_byte_limit)
                digest = hashlib.sha256(raw).hexdigest()
                metrics = cls.provider_metrics(raw)
                state = "observed"
            except (ValueError, TypeError, OSError, RecursionError) as error:
                state = agent_sources.observation_failure(error)["state"]
        return AdapterTelemetry(attempt_id=output.name, source=source, termination_reason=reason,
                                monotonic_seconds=monotonic_seconds, observed_model_id=metrics.observed_model_id,
                                usage=metrics.usage, total_tokens=metrics.total_tokens,
                                source_artifact=cls.telemetry_artifact, source_sha256=digest, evidence_state=state), metrics

    progress_event_key = "type"
    progress_events: tuple[str, ...] = ()

    def progress_kind(self, event: dict) -> ProgressKind | None:
        name = event.get(self.progress_event_key)
        return "provider_progress" if name in self.progress_events else None

    def progress_reader(self, protocol: Path) -> Callable[[], ProgressKind | None] | None:
        """Return a nonblocking poll of fresh out-of-band notifications for this invocation."""
        return None

    def native_usage(self, protocol: Path, mode: str, *, expected_sha256: str | None = None) -> dict | None:
        """Observe supported usage from the original invocation artifacts."""
        return None

    def archived_history(self, protocol: Path, *, cwd: Path, offset: int,
                         limit: int, revision: str | None) -> dict:
        """Observe saved native bytes without starting an interpreter or SDK."""
        return {"available": False, "reason": "This backend has no native archive reader"}

    def session_configuration(self, cwd: Path) -> dict:
        raise ValueError(f"{self.binding['tool']} does not support saved native sessions")

    def validate_session_configuration(self, configuration: dict, cwd: Path, *, verify_executable: bool = True) -> None:
        raise ValueError(f"{self.binding['tool']} does not support saved native sessions")

    def session_result(self, output: Path, request: Invocation, *, completed: bool = True) -> dict:
        raise ValueError(f"{self.binding['tool']} does not support saved native sessions")

    def resolve_native_executable(self, configuration: dict) -> str:
        """Resolve the direct native binary path from a frozen session configuration."""
        return configuration["executable"]

    def cleanup_invocation(self, request: Invocation) -> None:
        """Release per-call host scratch resources after child process termination or pre-spawn abort."""
        del request

    def diagnostics(self) -> dict:
        return {"authentication": self.authentication, "remediation": [
            "Run an explicitly budgeted agent invocation to verify the selected model and task; doctor never calls a model.",
            *self.guidance]}

    def probe_commands(self, cwd: Path) -> list[tuple[str, list[str]]]:
        """Only fixed local diagnostics; arbitrary bindings never execute here."""
        return []
