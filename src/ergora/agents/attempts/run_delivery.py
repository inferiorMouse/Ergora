"""Bind Task MCP delivery and nonrenewable wall reservations to the original input."""

import hashlib
import json
import math
import os
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, NotRequired, TypedDict, Unpack

import ergora.agents.backend_adapters.registry as agent_backends
import ergora.agents.mcp.audit as mcp_audit
import ergora.agents.mcp.paging as mcp_paging
import ergora.agents.mcp.resources as mcp_resources
import ergora.agents.mcp.scope as mcp_scope
import ergora.definitions.workflows as workflow_definitions
import ergora.evidence.agent_sources as agent_sources
from ergora.agents.attempts import invocation
from ergora.agents.repository import repo_views
from ergora.configuration import validation as contracts
from ergora.definitions import graph_contracts
from ergora.evidence import mcp_cleanup
from ergora.evidence.mcp_cleanup import require_same_git_repository
from ergora.identity import canonical_sha256
from ergora.runtime import budget_clock
from ergora.storage import verification_cache
from ergora.storage.assets import fixed_file, write_immutable_record
from ergora.storage.state import State


def task_mcp_grant_digest(*, external_artifacts: dict | None = None, repo_view: dict | None = None) -> str:
    """Return the descriptor digest to reserve before dispatch and match at readback."""
    return canonical_sha256({"external_artifacts": external_artifacts or {}, "repo_view": repo_view})


def _native_input_digest(input_digest, grant, wall_digest=None):
    binding = {"input_digest": input_digest, "scope_grant_sha256": grant}
    if wall_digest is not None:
        binding["wall_grant_sha256"] = wall_digest
    return canonical_sha256(binding)


class _Dispatch(TypedDict):
    input_digest: str
    instance: str
    parent_run_id: NotRequired[str | None]
    dispatch_round: NotRequired[int | None]
    grant_sha256: NotRequired[str | None]


def verified_input_scope(state: State, run: dict, prepared: dict, grant_sha256: str | None) -> tuple[Path, dict, str]:
    """Authenticate the run's Task MCP inventory before serving any evidence from it."""
    run_id = agent_sources.session_id(run["id"], "Agent run ID")
    directory = state.root / "runs"
    instance, input_digest = prepared["request"]["instance"], prepared["digest"]
    policy = run["policy"]
    native = run.get("task_mcp")
    if not isinstance(native, dict) or not all(isinstance(native.get(k), dict) for k in ("scope", "native")):
        raise ValueError("Original Task MCP receipt is incomplete")
    if "preflight" in native and not isinstance(native["preflight"], dict):
        raise ValueError("Original Task MCP receipt is incomplete")
    path = directory / (run_id + ".scope.json")
    digest = native["scope"].get("sha256")
    scope = mcp_cleanup.read_scope(path, digest)
    repo = scope.get("repo_view")
    external = {**scope.get("external_artifacts", {}), **scope.get("packet_files", {})}
    grant = task_mcp_grant_digest(external_artifacts=external, repo_view=repo)
    _verify_descriptor_binding(state, run, native, grant, bool(external) or repo is not None)

    def _same_run_file(recorded: object, actual: Path) -> bool:
        return (isinstance(recorded, str)
                and Path(recorded).name == actual.name
                and Path(recorded).parent.name == actual.parent.name)

    if (scope["run_id"] != run_id or scope["instance"] != instance or scope["input_digest"] != input_digest
            or grant != (grant_sha256 if grant_sha256 is not None else task_mcp_grant_digest())
            or not _same_run_file(native["scope"].get("path"), path) or native["scope"].get("input_digest") != input_digest
            or native["scope"].get("instance") != instance
            or native["scope"].get("files") != len(scope["files"]) + len(external or {}) + len((repo or {}).get("files", {}))
            or policy.get("capabilities", {}).get("task_mcp", {}).get("tools") != scope["tools"]
            or ("preflight" in native and (
                native["preflight"].get("tools") != scope["tools"]
                or native["preflight"].get("initialized") is not True
            ))):
        raise ValueError("Task MCP scope differs from the reserved input or frozen grant")
    mcp_scope.verify_input_inventory(prepared, scope, path)
    return path, scope, grant


def _verify_task_mcp_common(state: State, run: dict, identity: _Dispatch, expected_status: str,
                            allowed_modes: tuple[str, ...]) -> dict[str, Any]:
    run_id = agent_sources.session_id(run["id"], "Agent run ID")
    instance, input_digest = identity["instance"], identity["input_digest"]
    dispatch_round, grant_sha256 = identity.get("dispatch_round"), identity.get("grant_sha256")
    parent_run_id = identity.get("parent_run_id")
    directory = state.root / "runs"
    prepared = workflow_definitions.inspect_input(directory / (run_id + ".input"), material=True,
        expected_digest=input_digest, expected_owner=run.get("inventory_root"))
    envelope = prepared.get("leaf_envelope", {})
    policy = run.get("policy")
    if (run.get("status") != expected_status
            or run.get("kind") != "composition-agent-run" or run.get("formal_execution_authorized") is not False
            or not isinstance(policy, dict) or policy.get("mode") not in allowed_modes or prepared["request"]["instance"] != instance
            or run.get("input_request") != prepared["request"] or run.get("input_digest") != input_digest
            or envelope.get("parent_run_id") != parent_run_id or envelope.get("dispatch_round") != dispatch_round
            or (dispatch_round is not None and type(dispatch_round) is not int)):
        raise ValueError("Task MCP attempt differs from the original run, round or leaf input")
    path, scope, grant = verified_input_scope(state, run, prepared, grant_sha256)
    native = run["task_mcp"]
    digest = native["scope"]["sha256"]
    binding = run.get("binding")
    if not isinstance(binding, dict):
        raise ValueError("Invalid run binding")
    adapter = agent_backends.for_binding(binding)
    response_limit = adapter.max_task_mcp_response_bytes()
    if response_limit is not None and "max_response_bytes" in scope and scope["max_response_bytes"] > response_limit:
        raise ValueError("Task MCP scope response limit exceeds backend ceiling")
    mcp_resources.verify_scope_readback(scope, scope_path=path)
    preflight_cleanup = None
    if "preflight" in native:
        preflight_path = directory / (run_id + ".mcp-preflight.jsonl")
        preflight_cleanup = mcp_audit.verify_preflight(preflight_path, digest, scope, native["preflight"])
    audit_path = directory / (run_id + ".mcp-native.jsonl")
    raw = mcp_audit.read_audit(audit_path)
    receipt = mcp_audit.native_receipt(raw, audit_path, digest, expected_tools=scope["tools"])
    if not mcp_audit.same_receipt(native["native"], receipt, audit_path):
        raise ValueError("Task MCP native audit differs from the recorded receipt")
    return {
        "run": run,
        "output": directory / run_id,
        "scope": scope,
        "grant": grant,
        "digest": digest,
        "receipt": receipt,
        "preflight_cleanup": preflight_cleanup,
        "raw": raw,
        "adapter": adapter,
    }


def _verify_descriptor_binding(state, run, native, grant, has_resources):
    wall = run.get("wall_grant_sha256")
    reservation = _wall_reservation(state, run["id"])
    if (reservation != run.get("wall_reservation") or wall != native["scope"].get("wall_grant_sha256")
            or (reservation is not None and wall is None) or (wall is not None and wall != _wall_digest(run))):
        raise ValueError("Task MCP wall grant differs from its original reservation")
    if has_resources or wall is not None:
        binding = {"native_input_sha256": _native_input_digest(run["input_digest"], grant, wall)}
        if has_resources:
            binding["scope_grant_sha256"] = grant
        if wall is not None:
            binding["wall_grant_sha256"] = wall
        if any(run.get(k) != value or native["scope"].get(k) != value for k, value in binding.items()):
            raise ValueError("Task MCP descriptor binding differs from the reserved native input")


def _delivered_digests(common, run, *, interrupted=False) -> frozenset[str] | Callable[[], frozenset[str] | None] | None:
    expected = (run.get("telemetry") or {}).get("source_sha256")
    verify = partial(common["adapter"].delivered_task_mcp_read_digests, common["output"], common["scope"],
                     interrupted=interrupted, expected_sha256=expected)
    # Only an unsealed interruption can defer opening stdout until a read needs credit.
    if interrupted and expected is None:
        return verify
    cache = verification_cache.current()
    adapter = common["adapter"]
    if (
        cache is not None
        and isinstance(expected, str)
        and expected
        and getattr(adapter, "telemetry_artifact", None) == "stdout.txt"
    ):
        cache_key = (_delivered_digests, type(adapter), expected, canonical_sha256(common["scope"]), interrupted)
        if cache_key in cache:
            # Authenticate live stdout bytes before reusing pure JSONL extraction results.
            try:
                raw = agent_sources.artifact(common["output"], "stdout.txt", adapter.telemetry_byte_limit)
            except (OSError, ValueError):
                return verify()
            if hashlib.sha256(raw).hexdigest() != expected:
                return verify()
            return cache[cache_key]
        result = verify()
        cache[cache_key] = result
        return result
    return verify()


def _dispatched_delivery(state, run, parent, dispatch):
    identity: _Dispatch = {"instance": dispatch["node"], "input_digest": dispatch["input_digest"],
                           "parent_run_id": parent, "dispatch_round": dispatch["round"],
                           "grant_sha256": dispatch.get("grant_sha256")}
    return _verify_task_mcp_common(state, run, identity, run["status"], (dispatch["mode"],))


def verified_failed_reads(state: State, project: str, parent: str, dispatch: dict) -> dict:
    """Credit only authenticated optional delivery even when mandatory coverage is incomplete."""
    attempt = dispatch["agent_run_id"]
    run = agent_sources.find_run(state, project, attempt)
    if run is None or not (run.get("task_mcp") or {}).get("native"):
        return {}
    if run["status"] not in ("failed", "timed_out", "cancelled") or dispatch["mode"] not in ("task-mcp", "workspace-task-mcp"):
        raise ValueError("Expected a failed Task MCP attempt")
    common = _dispatched_delivery(state, run, parent, dispatch)
    interrupted = not run.get("host_validation")
    delivered = _delivered_digests(common, run, interrupted=interrupted)
    return mcp_audit.optional_reads(common["scope"], common["raw"], delivered, strict_delivery=not interrupted)


def observed_read_coverage(state: State, project: str, parent: str, dispatch: dict) -> dict:
    """Reopen the recorded audit for display, independently of any ingestion verdict."""
    attempt = dispatch["agent_run_id"]
    run = agent_sources.record(state, project, attempt)
    if (run["status"] not in ("succeeded", "failed", "timed_out", "cancelled")
            or dispatch["mode"] not in ("task-mcp", "workspace-task-mcp")):
        raise ValueError("Expected a settled Task MCP attempt")
    common = _dispatched_delivery(state, run, parent, dispatch)
    interrupted = run["status"] != "succeeded" and not run.get("host_validation")
    delivered = _delivered_digests(common, run, interrupted=interrupted)
    coverage = mcp_audit.summarize_read_coverage(common["scope"], common["raw"],
        delivered_output_digests=delivered() if callable(delivered) else delivered)
    return {"attempt": attempt, "node": dispatch["node"], "round": dispatch["round"],
            "input_digest": dispatch["input_digest"], "grant_sha256": common["grant"],
            "scope_sha256": common["digest"], "receipt_sha256": common["receipt"]["receipt_sha256"], **coverage}


def _completed_delivery(state, project_id, run_id, identity, *, rejected=False):
    agent_sources.session_id(run_id, "Agent run ID")
    run = agent_sources.record(state, project_id, run_id)
    modes = ("task-mcp",) if rejected else ("task-mcp", "workspace-task-mcp")
    common = _verify_task_mcp_common(state, run, identity, "failed" if rejected else "succeeded", modes)
    common["delivered"] = _delivered_digests(common, run)
    common["cleanup"] = mcp_cleanup.verify_cleanup(common["raw"], common["digest"])
    return common


def external_delivery(scope: dict, raw: bytes, delivered: frozenset[str] | None) -> dict:
    return {"external_reads": _external_read_receipts(scope, raw, delivered)}


def _optional_key(state, project, attempt, identity, scope):
    return (verified_optional_uris, state.root, project, attempt, identity.get("parent_run_id"),
            identity["instance"], identity.get("dispatch_round"), identity["input_digest"], identity.get("grant_sha256"), scope)


def _positive_reads(coverage) -> frozenset[str]:
    return frozenset(uri for uri, item in coverage.get("optional_references_read", {}).items() if item["read_bytes"] > 0)


def verified_optional_uris(state, project, attempt, scope_sha256, **identity: Unpack[_Dispatch]) -> frozenset[str]:
    """Reuse positive reads only from a successful verification of this exact dispatch."""
    cache = verification_cache.current()
    if cache is not None and (key := _optional_key(state, project, attempt, identity, scope_sha256)) in cache:
        return cache[key]
    delivery = verify_task_mcp_receipt(state, project, attempt, **identity)
    if delivery["scope_sha256"] != scope_sha256:
        raise ValueError("Indexed skill scope changed")
    return _positive_reads(delivery["coverage"])


def verify_task_mcp_receipt(state: State, project_id: str, run_id: str, **identity: Unpack[_Dispatch]) -> dict:
    """Reopen an original successful restricted attempt using the owner's reserved identities and grant."""
    common = _completed_delivery(state, project_id, run_id, identity)
    observed: set[str] = set()
    coverage = mcp_audit.verify_reads(common["scope"], common["raw"], delivered_output_digests=common["delivered"],
                                      observed_uris=observed)
    external = external_delivery(common["scope"], common["raw"], common["delivered"])
    observed.update(uri for uri, row in external["external_reads"].items() if any(b > a for a, b in row["intervals"]))
    cache = verification_cache.current()
    if cache is not None:
        cache[_optional_key(state, project_id, run_id, identity, common["digest"])] = _positive_reads(coverage)
    return {
        "run_id": run_id, "instance": identity["instance"], "parent_run_id": identity.get("parent_run_id"),
        "dispatch_round": identity.get("dispatch_round"), "input_digest": identity["input_digest"], "grant_sha256": common["grant"], "scope_sha256": common["digest"],
        "native": common["receipt"], "preflight_cleanup": common["preflight_cleanup"],
        "coverage": coverage, "observed_uris": sorted(observed), **external,
        "cleanup": common["cleanup"],
    }


def verify_rejected_task_mcp_delivery(state: State, project_id: str, run_id: str, **identity: Unpack[_Dispatch]) -> None:
    """A rejected response still needs intact delivery and cleanup before a read-only retry."""
    common = _completed_delivery(state, project_id, run_id, identity, rejected=True)
    if common["run"].get("failure_kind") == invocation.INVALID_RESULT_JSON:
        # Native syntax rejection precedes coverage validation. Authenticate observed reads only.
        mcp_audit.optional_reads(common["scope"], common["raw"], common["delivered"])
        return
    mcp_audit.verify_reads(common["scope"], common["raw"], delivered_output_digests=common["delivered"])


def verify_task_mcp_incomplete_delivery_receipt(
    state: State, project_id: str, run_id: str, *, verify_external: Callable[[dict], None] | None = None,
    **identity: Unpack[_Dispatch],
) -> dict:
    """Verify an intact read-only attempt failed specifically from confirmed incomplete evidence delivery."""
    common = _completed_delivery(state, project_id, run_id, identity, rejected=True)
    run = common["run"]
    host_val = run.get("host_validation")
    if (
        not isinstance(host_val, dict)
        or host_val.get("failure_kind") != mcp_audit.INCOMPLETE_EVIDENCE_DELIVERY
        or host_val.get("provider_status") != "succeeded"
    ):
        raise ValueError("Task MCP failed attempt is not a verified incomplete_evidence_delivery failure")
    try:
        mcp_audit.verify_reads(common["scope"], common["raw"], delivered_output_digests=common["delivered"])
        if verify_external:
            verify_external(external_delivery(common["scope"], common["raw"], common["delivered"]))
    except mcp_audit.IncompleteResourceCoverageError as coverage_error:
        return {
            "run_id": run_id,
            "instance": identity["instance"],
            "scope_sha256": common["digest"],
            "cleanup": common["cleanup"],
            **coverage_error.verified_failure(host_val.get("diagnostic")),
        }
    raise ValueError("Task MCP incomplete_evidence_delivery failure disagrees with complete audit coverage")


def _external_read_receipts(scope: dict, raw: bytes, delivered: frozenset[str] | None) -> dict[str, dict[str, Any]]:
    external = scope.get("external_artifacts") or {}
    if not external:
        return {}
    events = mcp_cleanup.parse_audit_events(raw, "Native resource read audit")
    reads: dict[str, dict[str, Any]] = {}
    experiments = mcp_resources.ExperimentResources(scope)
    for event in events:
        if event.get("method") != "tools/call" or event.get("success") is not True or event.get("tool") != "read":
            continue
        read_info = event.get("read")
        if not isinstance(read_info, dict) or read_info.get("kind") != "external_artifact":
            continue
        uri = read_info.get("uri")
        if not isinstance(uri, str):
            continue
        op = event.get("operation")
        out_sha = op.get("output_sha256") if isinstance(op, dict) else None
        if delivered is not None and out_sha not in delivered:
            continue
        handle = (experiments.file(uri) if uri.startswith("experiments/") else external[uri])["handle"]
        identity = {"sha256": handle["sha256"], "size": handle["size_bytes"]}
        validated = mcp_audit.validated_read_range({uri: identity}, event)
        if validated:
            reads.setdefault(uri, {**identity, "intervals": []})["intervals"].append(validated[1])
    for row in reads.values():
        row["intervals"] = mcp_paging.merge_byte_spans(row["intervals"])
    return reads


def _bind_scope_grant(state, document, requested, external_artifacts, repo_view, *, prepared: dict | None = None):
    envelope = (prepared or {}).get("leaf_envelope") or {}
    projection_mode = (
        workflow_definitions.resolve_prepared_projection(prepared)[0]
        if prepared is not None
        else None
    )
    if projection_mode == "blind_problem_brief":
        if external_artifacts or repo_view is not None:
            raise ValueError("blind_problem_brief cannot receive external artifacts or repository views")
    elif projection_mode == "fact_rich_narrative_blind":
        if external_artifacts:
            raise ValueError("fact_rich_narrative_blind cannot receive external artifacts")
        if repo_view is None:
            raise ValueError("fact_rich_narrative_blind requires its pinned repository view")
        expected_sha = envelope.get("required_repo_view_sha256")
        if expected_sha is not None and repo_view.get("materialization_sha256") != expected_sha:
            raise ValueError("fact_rich_narrative_blind repository view differs from its frozen envelope digest")
        if document["policy"]["mode"] != "task-mcp":
            raise ValueError("fact_rich_narrative_blind requires read-only task-mcp mode")
    if not external_artifacts and repo_view is None:
        return
    policy = document["policy"]
    if repo_view is not None:
        if "workspace" not in policy["requested_permissions"]["read"]:
            raise ValueError("Repository view requires a workspace read grant")
        require_same_git_repository(repo_view.get("repository"), state.project(document["project"])["repo"])
        repo_views.verify_repo_materialization(repo_view, check_git=True)
        if projection_mode == "fact_rich_narrative_blind":
            graph_contracts.check_fact_rich_repo_paths(
                repo_views.repo_view_inventory_paths(repo_view),
                label="Repository view",
            )
        view_cap = {
            "status": "enforced", "effective": "repo-ro", "commit": repo_view["commit"],
            "materialization_sha256": repo_view["materialization_sha256"],
            **({"overlay_sha256": repo_view["overlay_sha256"]} if "overlay" in repo_view else {})}
        if policy["mode"] == "workspace-task-mcp":
            policy["capabilities"]["repo_view_read"] = view_cap
        else:
            policy["capabilities"]["workspace_read"] = view_cap
    policy.update(requested_mode=requested, effective_mode=policy["mode"])
    policy["capabilities"]["task_mcp"]["tools"] = mcp_scope.scope_tools(
        external_artifacts, repo_view, web_search=policy["requested_permissions"].get("network") == ["web_search"],
    )
    grant = task_mcp_grant_digest(external_artifacts=external_artifacts, repo_view=repo_view)
    document.update(scope_grant_sha256=grant, native_input_sha256=_native_input_digest(document["input_digest"], grant))


def reserve_input_wall(state: State, project_id: str, run_id: str, *, parent_run_id: str, dispatch_round: int,
                       instance: str, input_digest: str, max_timeout_seconds: int, deadline: float) -> None:
    """Publish the coordinator's already booked monotonic deadline before dispatching its original attempt."""
    agent_sources.session_id(run_id, "Agent run ID")
    contracts.validate(max_timeout_seconds, {"type": "integer", "minimum": 1, "maximum": budget_clock.MAX_AGENT_WALL_SECONDS}, "Run wall grant")
    if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline > time.monotonic() + max_timeout_seconds:
        raise ValueError("Reserved deadline exceeds the original run wall grant")
    record = {"project": project_id, "run_id": run_id, "parent_run_id": parent_run_id, "dispatch_round": dispatch_round,
              "instance": instance, "input_digest": input_digest, "max_timeout_seconds": max_timeout_seconds,
              "deadline": deadline, "boot_id": budget_clock.read_clock()[0]}
    write_immutable_record(state.root / "runs" / (run_id + ".wall.json"), record)


def _wall_reservation(state, run_id):
    directory, name = state.root / "runs", run_id + ".wall.json"
    if not os.path.lexists(directory / name):
        return None
    with fixed_file(directory, name, "Native wall grant") as (stream, details):
        if details.st_size > 8192:
            raise ValueError("Oversized native wall grant")
        record = json.loads(stream.read(8193))
        if not isinstance(record, dict):
            raise ValueError("Invalid native wall grant")
        return record


def _wall_digest(document):
    return canonical_sha256({"run_id": document["id"], "input_digest": document["input_digest"],
        "max_timeout_seconds": document["max_timeout_seconds"], "deadline_monotonic": document["deadline_monotonic"],
        "reservation": document.get("wall_reservation")})


def _input_wall(state, document, prepared, maximum, timeout, deadline: float | None, started: float) -> float:
    run_id = document["id"]
    reservation = _wall_reservation(state, run_id)
    # Extended parent grants require a reservation tied to the original attempt.
    ceiling = 3600 if prepared.get("leaf_envelope") else budget_clock.MAX_AGENT_WALL_SECONDS
    if reservation is not None:
        envelope = prepared.get("leaf_envelope") or {}
        identity = {"project": document["project"], "run_id": run_id, "instance": prepared["request"]["instance"],
                    "input_digest": prepared["digest"], "parent_run_id": envelope.get("parent_run_id"),
                    "dispatch_round": envelope.get("dispatch_round"), "boot_id": budget_clock.read_clock()[0]}
        if not envelope or any(reservation.get(k) != v for k, v in identity.items()):
            raise ValueError("Native wall grant differs from the original attempt or input")
        ceiling = reservation["max_timeout_seconds"]
        contracts.validate(ceiling, {"type": "integer", "minimum": 1, "maximum": budget_clock.MAX_AGENT_WALL_SECONDS}, "Reserved run wall grant")
        document["wall_reservation"] = reservation
    if maximum is not None:
        contracts.validate(maximum, {"type": "integer", "minimum": 1, "maximum": ceiling}, "Run wall grant")
        ceiling = maximum
    if timeout is not None:
        contracts.validate(timeout, {"type": "integer", "minimum": 1, "maximum": ceiling}, "Agent timeout")
    limits = [started + (timeout or ceiling)]
    if reservation is not None:
        limits.append(reservation["deadline"])
    if deadline is not None:
        limits.append(deadline)
    if not all(math.isfinite(value) for value in limits):
        raise ValueError("Native wall deadline must be finite")
    document.update(max_timeout_seconds=ceiling, deadline_monotonic=min(limits))
    document["wall_grant_sha256"] = _wall_digest(document)
    return min(limits)
