"""Autopilot-side terminal lesson distillation transport and evidence recheck."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import ergora.agents.attempts.invocation as agent_invocation
import ergora.configuration.routing as configuration_routing
import ergora.definitions.agents as agent_definitions
from ergora.autopilot.coordination import observer_input
from ergora.autopilot.state import _store
from ergora.improvement import lessons, observer_budget
from ergora.storage.assets import canonical_json_bytes, read_regular_bytes
from ergora.storage.state import State

_DISTILL_MIN_WALL_SECONDS = 180.0
_DISTILL_MAX_WALL_SECONDS = 300.0
_DISTILL_MIN_TOKENS = 65_536
_DISTILL_MAX_TOKENS = 262_144


def _decode_synthesis_response(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str):
        raise ValueError("Synthesis backend returned non-string artifacts.response")
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("Synthesis backend artifacts.response must be a JSON object")
    return parsed


def _metered_synthesis_tokens(document: dict[str, Any]) -> int:
    telemetry = document.get("telemetry")
    if isinstance(telemetry, dict) and type(telemetry.get("total_tokens")) is int and telemetry["total_tokens"] > 0:
        return int(telemetry["total_tokens"])
    raise ValueError("Synthesis backend returned no positive metered token count")


def _build_distill_sender(
    backend: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    codex_config: Path | str | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    binding: dict[str, Any] = {"tool": backend}
    if model is not None:
        binding["model"] = model
    if effort is not None:
        binding = configuration_routing.apply_tool_effort(binding, effort)
    agent_invocation.validate_binding("reviewer", binding, formal=True)
    schema = agent_definitions.result_schema(["response"], False)
    resolved_codex = Path(codex_config).expanduser() if codex_config is not None else None

    def send(request: dict[str, Any]) -> dict[str, Any]:
        payload = canonical_json_bytes(request).decode("utf-8")
        prompt = (
            "You are performing a read-only 2-pass lesson distillation on a verified Ergora terminal signal.\n"
            "Follow request.passes strictly against the observation JSON below without assuming unverified causes.\n"
            "Set artifacts.response to ONLY one raw JSON object (no prose, no markdown fences) with exact keys:\n"
            '{"evidence_sha256": "<exact request.evidence_sha256>", "selected_fact": "<category>" or null}\n'
            "Use null for selected_fact unless the evidence unambiguously supports the requested category.\n\n"
            f"Observation JSON:\n{payload}\n"
        )
        raw_timeout = request["timeout_seconds"]
        if not isinstance(raw_timeout, int | float) or isinstance(raw_timeout, bool) or not math.isfinite(raw_timeout) or raw_timeout <= 0:
            raise ValueError("Retrospective wall or cost cap exhausted")
        timeout = min(_DISTILL_MAX_WALL_SECONDS, float(raw_timeout))
        deadline = time.monotonic() + timeout
        inactivity = timeout if effort == "persistent" else min(180.0, timeout)
        with TemporaryDirectory(prefix="ergora-distill-") as tmp:
            root = Path(tmp)
            cwd = root / "cwd"
            cwd.mkdir(mode=0o700)
            output = root / "out"
            doc = agent_invocation.invoke(
                binding,
                "reviewer",
                prompt,
                cwd,
                output,
                timeout,
                schema,
                codex_config=resolved_codex,
                mode="text-only",
                deadline=deadline,
                inactivity_timeout=inactivity,
            )
            if doc.get("status") != "succeeded" or not isinstance(doc.get("result"), str):
                raise RuntimeError(f"Synthesis backend failed: {doc.get('error') or doc.get('status')}")
            result = json.loads(read_regular_bytes(Path(doc["result"]), max_bytes=262_144).decode("utf-8"))
            response = _decode_synthesis_response((result.get("artifacts") or {}).get("response"))
            return {"tokens": _metered_synthesis_tokens(doc), "response": response}

    return send


@dataclass(frozen=True)
class DistillSynthesisOptions:
    """Opt-in read-only backend routing for synthesizing an ambiguous terminal signal."""

    backend: str
    model: str | None = None
    effort: str | None = None
    codex_config: Path | str | None = None


def _default_distill_budget(evidence: dict[str, Any]) -> observer_budget.ObserverBudget:
    raw_wall = evidence.get("wall_seconds")
    wall = (
        float(raw_wall)
        if isinstance(raw_wall, int | float) and not isinstance(raw_wall, bool)
        else _DISTILL_MIN_WALL_SECONDS
    )
    seconds = min(_DISTILL_MAX_WALL_SECONDS, max(_DISTILL_MIN_WALL_SECONDS, wall))
    raw_tokens = evidence.get("metered_tokens")
    observed_tokens = int(raw_tokens) if type(raw_tokens) is int and raw_tokens > 0 else _DISTILL_MIN_TOKENS
    tokens = min(_DISTILL_MAX_TOKENS, max(_DISTILL_MIN_TOKENS, observed_tokens))
    return observer_budget.ObserverBudget(time.monotonic() + seconds, tokens, seconds)


def distill_terminal_lessons(
    state: State,
    run_id: str,
    *,
    send=None,
    budget=None,
    synthesis: DistillSynthesisOptions | None = None,
) -> dict:
    """Read the committed terminal evidence and recheck its identity before saving a local lesson."""
    if synthesis is not None and send is not None:
        raise ValueError("Cannot combine explicit send transport with synthesis options")
    sender = (
        _build_distill_sender(
            synthesis.backend,
            model=synthesis.model,
            effort=synthesis.effort,
            codex_config=synthesis.codex_config,
        )
        if synthesis is not None
        else send
    )
    _, run = _store.load_run_projection(state, run_id)
    snapshot = run["admission"]["coverage"]["root_digest"]

    def evidence():
        return observer_input.lesson_evidence(state, run["project"], run_id, snapshot)

    current_evidence = evidence()
    effective_budget = budget
    if sender is not None and effective_budget is None and synthesis is not None:
        effective_budget = _default_distill_budget(current_evidence)
    return lessons.distill_lessons(
        state,
        current_evidence,
        send=sender,
        budget=effective_budget,
        recheck=evidence,
    )
