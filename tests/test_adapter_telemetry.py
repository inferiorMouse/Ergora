"""Provider evidence, progress-driven idle limits, and readback of original attempts."""

import hashlib
import json
import sys
import time
from contextlib import suppress
from dataclasses import asdict

import pytest
from fixtures.review_support import make_restricted_composition_prepared

from ergora.agents import backends, invocation, runs
from ergora.agents.backend_adapters.base import TokenUsage
from ergora.autopilot import observer_input
from ergora.evidence import agent_sources
from ergora.runtime import processes

_CODEX = [
    {"type": "turn.started", "model": "served"},
    {"type": "turn.completed", "usage": {"input_tokens": 31, "cached_input_tokens": 7, "output_tokens": 9}},
]
_SESSION = {"type": "session", "sessionId": "one", "cwd": "/work"}
_MODEL_MESSAGE = {"source": {"kind": "model", "model": "served"}}


def _jsonl(records):
    return b"".join(json.dumps(row).encode() + b"\n" for row in records)


@pytest.mark.parametrize(("backend", "raw", "expected"), [
    ("codex", _jsonl(_CODEX), ("served", TokenUsage(31, 7, 9, True))),
    ("codex", _jsonl([{"type": "turn.completed", "usage": {"output_tokens": 0}}]),
     (None, TokenUsage(None, None, 0, True))),
    ("codex", _jsonl([*_CODEX, {"type": "error"}]), ("served", TokenUsage())),
    ("claude-code", json.dumps({"type": "result", "modelUsage": {"served": {}},
                               "usage": {"input_tokens": 21, "cache_read_input_tokens": 8, "output_tokens": 2}},
                              indent=2).encode(), ("served", TokenUsage(21, 8, 2, False))),
    ("claude-code", _jsonl([{"type": "assistant", "message": {"model": "served", "usage": {"input_tokens": 4}}},
                            {"type": "result", "usage": {"output_tokens": 0}}]),
     ("served", TokenUsage(None, None, 0, False))),
    ("antigravity-cli", _jsonl([{"event": "init", "conversation_id": "one", "init": {"model": "served"}},
                                {"event": "result", "result": {"conversation_id": "one", "usage": {"input_tokens": 278, "cache_read_tokens": 30214, "output_tokens": 4, "total_tokens": 282}}}]),
     ("served", TokenUsage(278, 30214, 4, False))),
    ("deepseek-cli", _jsonl([_SESSION, {"type": "status", "phase": "turn_start", "turn": 1},
                            {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
                            {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
                             "usage": {"inputTokens": 4, "outputTokens": 2, "cacheReadTokens": 3}},
                            {"type": "status", "phase": "turn_end", "turn": 1, "reason": {"kind": "completed"}},
                            {"type": "final", "sessionId": "one", "reason": {"kind": "completed"}, "text": "ok"}]),
     (None, TokenUsage(4, 3, 2, False))),
    ("deepseek-harness", json.dumps({"finish_reason": "completed", "events": [
        {"type": "assistant/message", "data": {"message": _MODEL_MESSAGE, "usage": {"inputTokens": 11, "cacheReadTokens": 3}}},
        {"type": "assistant/message", "data": {"message": _MODEL_MESSAGE, "usage": {"inputTokens": 4, "outputTokens": 6}}},
    ]}).encode(), ("served", TokenUsage(15, None, None, False))),
    ("deepseek-harness", json.dumps({"finish_reason": "completed", "events": [
        {"type": "assistant/message", "data": {"usage": {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}}},
    ]}).encode(), (None, TokenUsage())),
    ("command", _jsonl(_CODEX), (None, TokenUsage())),
    ("mini-swe-agent", json.dumps({"info": {"config": {"model_name": "configured"}},
                                   "messages": [{"extra": {"response": {"model": "served",
                                                "usage": {"prompt_tokens": 11}}}}]}).encode(), ("served", TokenUsage())),
])
def test_provider_envelope(tmp_path, backend, raw, expected):
    adapter = backends.for_binding({"tool": backend, "model": "requested-only"})
    output = tmp_path / "attempt-1"
    output.mkdir()
    directory = tmp_path / "attempt-1.protocol" if adapter.telemetry_in_protocol else output
    directory.mkdir(exist_ok=True)
    (directory / (adapter.telemetry_artifact or "stdout.txt")).write_bytes(raw)
    telemetry = adapter.telemetry(output, "completed", 123.5, source=backend)
    assert (telemetry.attempt_id, telemetry.source, telemetry.monotonic_seconds, telemetry.termination_reason) == (
        "attempt-1", backend, 123.5, "completed")
    assert (telemetry.observed_model_id, telemetry.usage) == expected
    digest = hashlib.sha256(raw).hexdigest() if adapter.telemetry_artifact else None
    assert telemetry.source_sha256 == digest


@pytest.mark.parametrize("damage", ["source", "claim", "removed-digest", "removed-receipt"])
def test_original_run_rechecks_adapter_claims_before_observer_count(tmp_path, monkeypatch, damage):
    state, _, prepared = make_restricted_composition_prepared(tmp_path)()
    result = {"summary": "Verified", "artifacts": {"response": "Ready"}, "decision": "approve"}

    def finish(argv, cwd, output, *args, **kwargs):
        output.mkdir()
        (output / "stdout.txt").write_bytes(_jsonl(_CODEX))
        (output.with_name(output.name + ".protocol") / "result.json").write_text(json.dumps(result))
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(processes, "run", finish)
    run = runs.run_input(state, "demo", prepared, mode="text-only")
    assert run["status"] == "succeeded"
    attempt = run["id"]
    observed = runs.inspect_run(state, "demo", attempt)
    assert observer_input._usage(state, observed, attempt) == (observed["telemetry"], 40)
    assert observed["run"]["telemetry"] == run["telemetry"]
    storage = state.root / "runs"
    receipt = storage / (attempt + ".protocol") / "telemetry.json"
    if damage == "source":
        (storage / attempt / "stdout.txt").write_bytes(_jsonl(_CODEX) + b"\n")
    elif damage == "claim":
        # Even a consistently rehashed envelope must agree with the provider bytes.
        run["telemetry"]["usage"]["input_tokens"] += 1
        raw = agent_sources.encode(run["telemetry"])
        run["telemetry_sha256"] = hashlib.sha256(raw).hexdigest()
        receipt.write_bytes(raw)
        runs._store(state, run)
    elif damage == "removed-digest":
        del run["telemetry_sha256"]
        runs._store(state, run)
    else:
        receipt.unlink()
    changed = runs.inspect_run(state, "demo", attempt)
    assert changed["telemetry"]["available"] is False and "telemetry" not in changed["run"]
    assert observer_input._usage(state, changed, attempt) == (changed["telemetry"], None)


def test_historical_usage_without_a_telemetry_record(tmp_path):
    from ergora.storage.state import State

    state = State(tmp_path)
    output = tmp_path / "runs" / "historical"
    output.mkdir(parents=True)
    raw = _jsonl(_CODEX)
    (output / "stdout.txt").write_bytes(raw)
    observed = {"run": {"binding": {"tool": "codex"}}}
    assert observer_input._usage(state, observed, output.name) == (
        {"tokens": _CODEX[-1]["usage"], "source_sha256": hashlib.sha256(raw).hexdigest()}, 40)
    bad = {**_CODEX[-1]["usage"], "cached_input_tokens": 40}
    (output / "stdout.txt").write_bytes(_jsonl([{"type": "turn.completed", "usage": bad}]))
    evidence, count = observer_input._usage(state, observed, output.name)
    assert evidence is not None and count is None and evidence["tokens"] == bad and "normalization_error" in evidence
    native = {"available": True, "sdk_tokens": {"totalTokens": 22}}
    assert observer_input._usage(state, {"native_usage": native}, output.name) == (native, 22)


@pytest.mark.skipif(sys.platform != "linux", reason="SDK adapter and process tree observation require Linux")
@pytest.mark.parametrize(("end", "reason"), [
    ("complete", "completed"), ("stop", "cancelled"), ("wall", "timeout_wall"), ("stale", "timeout_inactivity"),
])
def test_silent_provider_progress_obeys_idle_stop_and_wall(tmp_path, end, reason):
    # Stand in for the SDK interpreter at its normal process boundary.
    cli = tmp_path / "provider"
    cli.write_text(f"""#!{sys.executable}
import json, subprocess, sys, time
from pathlib import Path
protocol = Path(sys.argv[-1]).parent
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
(protocol / "child.pid").write_text(str(child.pid))
with (protocol / "native-events.jsonl").open("a") as stream:
    for index in range(12 if {end!r} == "complete" else 100):
        if {end!r} != "stale" or index == 0:
            method = "session.heartbeat" if index % 2 == 0 else "session.status"
            print(json.dumps({{"method": method, "payload": {{"status": "running"}}}}), file=stream, flush=True)
        time.sleep(.08)
print("finished", flush=True)
print("diagnostic", file=sys.stderr, flush=True)
""")
    cli.chmod(0o700)
    binding = {"tool": "deepseek-harness", "python": str(cli), "model": "requested",
               "base_url": "http://127.0.0.1/v1", "api_key_env": "FIXTURE_KEY"}
    events = []
    start = time.monotonic()
    result = invocation.invoke(binding, "reviewer", "go", tmp_path, tmp_path / "attempt", 4,
                               mode="text-only", inactivity_timeout=.45, deadline=start + (.85 if end == "wall" else 4),
                               stop_requested=lambda: end == "stop" and bool(events), on_progress=events.append)
    telemetry = result["telemetry"]
    assert telemetry["termination_reason"] == reason
    assert telemetry["usage"] == asdict(TokenUsage()) and telemetry["observed_model_id"] is None
    kinds = [event["kind"] for event in events]
    assert kinds[0] in ("provider_heartbeat", "provider_progress")
    stamps = [event["monotonic_seconds"] for event in events]
    assert stamps == sorted(stamps)
    if end == "complete":
        assert {"provider_progress", "stdout", "stderr"} <= set(kinds)
    elif end == "stale":
        assert kinds == ["provider_heartbeat"]
    elif end == "stop":
        assert time.monotonic() - start < .8
    elif end == "wall":
        assert .85 <= time.monotonic() - start < 2
    assert all(e["attempt_id"] == "attempt" and e["source"] == "deepseek-harness"
               and start <= e["monotonic_seconds"] <= telemetry["monotonic_seconds"] for e in events)
    child = int((tmp_path / "attempt.protocol" / "child.pid").read_text())
    with suppress(FileNotFoundError):
        assert processes.observe_process(child)[0] == "Z"


def test_prelaunch_cancel_returns_bound_reason(tmp_path):
    binding = {"tool": "command", "argv": [sys.executable]}
    result = invocation.invoke(binding, "implementer", "", tmp_path, tmp_path / "stopped", 2, stop_requested=lambda: True)
    assert result["returncode"] is None and result["telemetry"]["termination_reason"] == "cancelled"
    assert result["telemetry"]["attempt_id"] == "stopped"


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity restricted process requires Linux")
def test_live_policy_failure_stops_provider_and_descendant(tmp_path):
    cli = tmp_path / "agy"
    cli.write_text(f"""#!{sys.executable}
import json, subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
Path("child.pid").write_text(str(child.pid))
print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "tool", "tool_name": "run_command"}}}}), flush=True)
time.sleep(30)
""")
    cli.chmod(0o700)
    events = []
    cwd = tmp_path / "work"
    cwd.mkdir()
    result = invocation.invoke({"tool": "antigravity-cli", "executable": str(cli)}, "reviewer", "go",
                               cwd, tmp_path / "attempt", 4, mode="text-only", on_progress=events.append)
    assert events and result["telemetry"]["termination_reason"] == "policy_failed"
    assert result["status"] == "failed"
    with suppress(FileNotFoundError):
        assert processes.observe_process(int((cwd / "child.pid").read_text()))[0] == "Z"


def test_counters_reject_invalid_types_and_keep_cache_writes_separate(tmp_path):
    adapter = backends.for_binding({"tool": "claude-code"})
    output = tmp_path / "attempt"
    output.mkdir()
    stream = output / "stdout.txt"
    usage = {"input_tokens": 2, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 3, "output_tokens": 5}
    stream.write_bytes(_jsonl([{"type": "result", "usage": usage}]))
    assert adapter.telemetry(output, "completed", 1.0, source="claude-code").total_tokens == 17
    stream.write_bytes(_jsonl([{"type": "result", "usage": {**usage, "input_tokens": True}}]))
    bad = adapter.telemetry(output, "completed", 1.0, source="claude-code")
    assert bad.evidence_state == "invalid" and bad.usage == TokenUsage()


@pytest.mark.skipif(sys.platform != "linux", reason="SDK notification reader requires Linux")
def test_sdk_reader_consumes_only_complete_new_local_notifications(tmp_path):
    reader = backends.for_binding({"tool": "deepseek-harness"}).progress_reader(tmp_path)
    assert reader is not None
    stream = tmp_path / "native-events.jsonl"
    (tmp_path / "native-identity.json").write_text('{"session_id":"mine"}')
    with stream.open("wb", buffering=0) as writer:
        writer.write(b'{"method":"session.status","payload":{"sessionId":"foreign"}}\n')
        assert reader() is None
        writer.write(b'{"method":"session.status","payload":{"sessionId":"mine"}}')
        assert reader() is None
        writer.write(b'\n')
        assert reader() == "provider_progress"
        assert reader() is None
        writer.write(b'{}\nnot-json\n')
        assert reader() is None
    stream.rename(tmp_path / "previous")
    stream.write_bytes(_jsonl([{"method": "session.heartbeat"}]))
    assert reader() is None


def test_idle_clock_rejects_replayed_and_future_progress(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(processes.time, "monotonic", lambda: clock[0])
    with (tmp_path / "out").open("wb") as out, (tmp_path / "err").open("wb") as err:
        idle = processes._InactivityClock(5, out, err)
        clock[0] += 3
        idle.observe_progress(102.5)
        assert idle.remaining() == 4.5
        clock[0] += 5
        for stale in (102.5, 97, 120, float("nan"), clock[0]):
            idle.observe_progress(stale)
            assert idle.remaining() == -.5


def test_admitted_missing_executable_has_failed_envelope(tmp_path):
    state, _, prepared = make_restricted_composition_prepared(tmp_path)()
    run = runs.run_input(state, "demo", prepared, mode="text-only", codex_bin=str(tmp_path / "absent"))
    assert run["status"] == "failed"
    observed = runs.inspect_run(state, "demo", run["id"])
    telemetry = observed["telemetry"]
    assert telemetry["attempt_id"] == run["id"] and telemetry["termination_reason"] == "failed"
    assert telemetry["usage"] == asdict(TokenUsage())


def test_deepseek_totals_include_retried_attempt_only_when_metered():
    backend = backends.for_binding({"tool": "deepseek-harness"})
    usage = {"totalTokens": 10, "inputTokens": 7, "outputTokens": 3}
    record = {"type": "chunk", "time": 1, "chunk": {"type": "usage", "usage": usage}}
    events = [{"type": "assistant/attempt", "data": {"stream": [record]}},
              {"type": "assistant/message", "data": {"message": _MODEL_MESSAGE, "usage": usage}}]
    native = {"finish_reason": "completed", "events": events}
    measured = backend.provider_metrics(json.dumps(native).encode())
    assert (measured.total_tokens, measured.observed_model_id) == (20, "served")
    events[0]["data"] = {"stream": []}
    unknown = backend.provider_metrics(json.dumps(native).encode())
    assert unknown.total_tokens is None and unknown.usage == TokenUsage()


def test_normalized_counters_do_not_mutate_or_double_count_native_evidence(tmp_path):
    backend = backends.for_binding({"tool": "codex"})
    output = tmp_path / "attempt"
    output.mkdir()
    usage = {**_CODEX[1]["usage"], "reasoning_output_tokens": 5}
    raw = _jsonl([{"type": "turn.completed", "usage": usage}])
    (output / "stdout.txt").write_bytes(raw)
    receipt, metrics = backend.decode_telemetry(output, "failed", 1.0, source="codex")
    assert metrics.normalized_tokens() == {
        "uncached_input_tokens": 24, "cache_read_tokens": 7, "cache_write_tokens": None,
        "visible_output_tokens": 4, "reasoning_tokens": 5, "output_tokens": 9, "total_tokens": 40, "normalized_total": 40,
    }
    assert receipt.source_sha256 == hashlib.sha256(raw).hexdigest()
    assert asdict(receipt)["usage"] == asdict(TokenUsage(31, 7, 9, True))
    assert "reasoning_tokens" not in asdict(receipt)
    for key in ("cached_input_tokens", "reasoning_output_tokens"):
        invalid = _jsonl([{"type": "turn.completed", "usage": {**usage, key: 40}}])
        with pytest.raises(ValueError, match="exceed"):
            backend.provider_metrics(invalid).normalized_tokens()
    partial = _jsonl([{"type": "turn.completed", "usage": {"input_tokens": 9}}])
    assert backend.provider_metrics(partial).normalized_tokens()["uncached_input_tokens"] is None
    separate = backends.for_binding({"tool": "claude-code"})
    raw = _jsonl([{"type": "result", "usage": {"input_tokens": 3, "cache_read_input_tokens": 21,
                                               "cache_creation_input_tokens": 6, "output_tokens": 2}}])
    split = separate.provider_metrics(raw).normalized_tokens()
    assert (split["uncached_input_tokens"], split["cache_write_tokens"], split["total_tokens"]) == (3, 6, 32)


def test_inconsistent_provider_total_does_not_become_a_billed_count():
    backend = backends.for_binding({"tool": "claude-code"})
    raw = _jsonl([{"type": "result", "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 1}}])
    metrics = backend.provider_metrics(raw)
    with pytest.raises(ValueError, match="exceed provider total"):
        metrics.normalized_tokens()


@pytest.mark.parametrize(("metadata", "expected"), [
    ({}, None), ({"model_id": "served"}, "served"), ({"model": "a", "model_id": "b"}, None),
])
def test_codex_observed_model_requires_unambiguous_native_metadata(metadata, expected):
    backend = backends.for_binding({"tool": "codex", "model": "requested-only"})
    assert backend.provider_metrics(_jsonl([{"type": "turn.completed", **metadata}])).observed_model_id == expected


def test_historical_ambiguous_model_replays_without_claiming_an_observation(tmp_path):
    attempt = "original"
    output = tmp_path / attempt
    output.mkdir()
    protocol = tmp_path / (attempt + ".protocol")
    protocol.mkdir()
    raw = _jsonl([{"type": "turn.completed", "model": "first", "model_id": "other", "usage": _CODEX[1]["usage"]}])
    (output / "stdout.txt").write_bytes(raw)
    binding = {"tool": "codex"}
    receipt = asdict(backends.for_binding(binding).telemetry(output, "completed", 1.0, source="codex"))
    assert receipt["observed_model_id"] is None
    receipt["observed_model_id"] = "first"
    original = agent_sources.encode(receipt)
    (protocol / "telemetry.json").write_bytes(original)
    run = {"binding": binding, "telemetry": receipt, "telemetry_sha256": hashlib.sha256(original).hexdigest()}
    observed = runs._observe_telemetry(run, tmp_path, attempt)
    assert observed and observed["available"] and observed["observed_model_id"] is None
    assert observed["normalized_tokens"]["uncached_input_tokens"] == 24
    assert agent_sources.encode(receipt) == original


@pytest.mark.parametrize("cached", [7, 40])
def test_original_unknown_model_and_invalid_usage_readback(tmp_path, cached):
    output = tmp_path / "attempt"
    output.mkdir()
    protocol = tmp_path / "attempt.protocol"
    protocol.mkdir()
    event = {"type": "turn.completed", "model": 7, "model_id": "served",
             "usage": {**_CODEX[-1]["usage"], "cached_input_tokens": cached}}
    (output / "stdout.txt").write_bytes(_jsonl([event]))
    binding = {"tool": "codex"}
    receipt = asdict(backends.for_binding(binding).telemetry(output, "completed", 1.0, source="codex"))
    receipt["observed_model_id"] = None
    original = agent_sources.encode(receipt)
    (protocol / "telemetry.json").write_bytes(original)
    run = {"binding": binding, "telemetry": receipt, "telemetry_sha256": hashlib.sha256(original).hexdigest()}
    observed = runs._observe_telemetry(run, tmp_path, output.name)
    assert observed and observed["observed_model_id"] == "served"
    assert observed["usage"]["cached_input_tokens"] == cached
    assert observer_input._usage(None, {"telemetry": observed}, output.name)[1] == (40 if cached == 7 else None)
    assert agent_sources.encode(receipt) == original


def test_cache_exclusive_provider_normalizes_native_total():
    raw = _jsonl([{"event": "init", "conversation_id": "one"},
                  {"event": "result", "result": {"conversation_id": "one", "usage": {
                      "input_tokens": 278, "cache_read_tokens": 30214, "output_tokens": 4, "total_tokens": 282}}}])
    metrics = backends.for_binding({"tool": "antigravity-cli"}).provider_metrics(raw)
    assert metrics.total_tokens == 282 and metrics.normalized_tokens()["normalized_total"] == 30496


@pytest.mark.parametrize("key", ["tokens", "agent_tokens"])
def test_historical_observer_digest_reprojects_verified_attempt_totals(key):
    from ergora.identity import canonical_sha256
    from ergora.improvement import rsi_policy

    native = {"total_tokens": 282, "source_sha256": "a" * 64, "normalized_tokens": {"cache_read_tokens": 30214}}
    old = {key: 564, "attempts": {"final": {"usage": native}},
           "failed_attempts": {"first": {"tokens": 282, "usage": native}}}
    current = {**native, "normalized_tokens": {"cache_read_tokens": 30214, "normalized_total": 30496}}
    observed = {key: 60992, "attempts": {"final": {"usage": current}},
                "failed_attempts": {"first": {"tokens": 30496, "usage": current}}}
    assert rsi_policy._matches_telemetry(observed, canonical_sha256(old))
    assert observed[key] == 60992 and "normalized_total" in current["normalized_tokens"]
    current["source_sha256"] = "b" * 64
    assert not rsi_policy._matches_telemetry(observed, canonical_sha256(old))


def test_sealed_failed_turn_without_historical_counters_replays_native_usage(tmp_path):
    output = tmp_path / "attempt"
    output.mkdir()
    protocol = tmp_path / "attempt.protocol"
    protocol.mkdir()
    raw = _jsonl([{"type": "turn.failed", "usage": _CODEX[-1]["usage"]}])
    (output / "stdout.txt").write_bytes(raw)
    binding = {"tool": "codex"}
    receipt = asdict(backends.for_binding(binding).telemetry(output, "failed", 1.0, source="codex"))
    receipt.update(usage=asdict(TokenUsage()), total_tokens=None)
    sealed = agent_sources.encode(receipt)
    (protocol / "telemetry.json").write_bytes(sealed)
    run = {"binding": binding, "telemetry": receipt, "telemetry_sha256": hashlib.sha256(sealed).hexdigest()}
    observed = runs._observe_telemetry(run, tmp_path, output.name)
    assert observed and observed["available"] and observed["total_tokens"] is None
    assert observed["normalized_tokens"]["normalized_total"] == 40
    assert agent_sources.encode(receipt) == sealed
