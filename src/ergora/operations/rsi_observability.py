"""Bounded passive observations of original Autopilot runs, including successes.

A window is the most recently updated runs after project and workflow selection.
Missing metering is distinct from a reported zero. No observation grants authority.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from statistics import median

from ergora.agents.attempts import run_delivery
from ergora.agents.mcp import audit
from ergora.agents.tools import workflow_tools
from ergora.autopilot.coordination import engine
from ergora.evidence import mcp_cleanup
from ergora.improvement import incident_clusters, rsi_feedback
from ergora.operations import experience
from ergora.operations._attempt_diagnostics import DENIED, RECEIPT_ERRORS, SHELL_TOOLS, Diagnostics, inspect_attempt
from ergora.storage import assets
from ergora.storage.artifact_query import MAX_ROWS
from ergora.storage.state import State

_TOKENS = (
    "input_tokens",
    "total_input_tokens",
    "uncached_input_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "output_tokens",
)


def _scale(run):
    context = run.get("initial_context") or {}
    packet = context.get("review_packet") or {}
    paths = packet.get("changed_paths")
    if isinstance(paths, list):
        count = len(paths)
    elif "evidence_blob_sha256" in context and "evidence_files" not in context:
        return "unclassified"
    else:
        fields = ("context_files", "source_excerpts", "evidence_files", "spilled_evidence")
        count = sum(len(context.get(k) or ()) for k in fields) + int(bool(context.get("task_file")))
        if not count:
            return "unclassified"
    return "small" if count <= 10 else "medium" if count <= 40 else "large"


def _wall_seconds(run, *, last_completed_at: str | None = None):
    start_ts = run.get("started_at") or run.get("created_at")
    end_ts = run.get("finished_at")
    if end_ts is None and run.get("status") == "awaiting_acceptance":
        end_ts = last_completed_at or run.get("updated_at")
    if not isinstance(start_ts, str) or not isinstance(end_ts, str):
        return None
    try:
        elapsed = (datetime.fromisoformat(end_ts) - datetime.fromisoformat(start_ts)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None
    return elapsed if elapsed >= 0 else None


def _timestamp_order_key(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _normalized_usage(telemetry: dict) -> dict[str, int]:
    norm = telemetry.get("normalized_tokens")
    if isinstance(norm, dict) and "total_input_tokens" in norm:
        total_input = norm.get("total_input_tokens")
        uncached = norm.get("uncached_input_tokens")
        cache_read = norm.get("cache_read_tokens")
        cache_write = norm.get("cache_write_tokens")
        output = norm.get("output_tokens")
    else:
        usage = telemetry.get("usage") or {}
        norm_map = norm if isinstance(norm, dict) else {}
        raw_input = usage.get("input_tokens")
        cache_read = norm_map.get("cache_read_tokens") if "cache_read_tokens" in norm_map else usage.get("cached_input_tokens")
        cache_write = norm_map.get("cache_write_tokens")
        output = norm_map.get("output_tokens") if "output_tokens" in norm_map else usage.get("output_tokens")
        cache_included = usage.get("cache_included_in_input")
        uncached = norm_map.get("uncached_input_tokens")
        total_input = None
        if cache_included is True:
            total_input = raw_input
            if uncached is None and raw_input is not None and cache_read is not None and cache_read <= raw_input:
                uncached = raw_input - cache_read
        elif cache_included is False:
            if uncached is None:
                uncached = raw_input
            if raw_input is not None:
                total_input = raw_input + (cache_read or 0) + (cache_write or 0)
        elif cache_read is None and cache_write is None:
            total_input = raw_input
    values = {
        "input_tokens": total_input,
        "total_input_tokens": total_input,
        "uncached_input_tokens": uncached,
        "cached_input_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "output_tokens": output,
    }
    return {key: value for key, value in values.items() if value is not None}


@dataclass
class _Leaf:
    attempts: int = 0
    mcp_errors: int = 0
    other_errors: int = 0
    denials: int = 0
    diagnostics: Diagnostics = field(default_factory=Diagnostics)
    tools: set[str] = field(default_factory=set)
    used: set[str] = field(default_factory=set)


def _grants(leaf):
    permissions = leaf.get("permissions", {})
    if permissions.get("shell"):
        yield "shell"
    for kind in ("write", "network"):
        for value in permissions.get(kind, ()):
            yield f"{kind}:{value}"
    if capability := leaf.get("capability"):
        yield f"capability:{capability}"


def _native_tools(state, telemetry, leaf):
    errors = Counter()

    def on_tool(name, failed, diagnostic):
        denied = bool(failed and DENIED.search(str(diagnostic)))
        leaf.denials += int(denied)
        if name in SHELL_TOOLS:
            if not denied:
                leaf.used.add("shell")
            leaf.other_errors += int(bool(failed))
        elif name in ("file_change", "write_file", "edit_file", "Write", "Edit", "write", "edit"):
            if not failed:
                leaf.used.add("write:workspace")
            leaf.other_errors += int(bool(failed))
        elif failed:
            key = "read" if name in ("read_file", "Read", "read_mcp_resource") else name
            errors[key] += 1
        elif name == "web_search":
            leaf.used.add("network:web_search")

    leaf.diagnostics.observe(state, telemetry, on_tool)
    return errors


def _mcp_calls(state, original, prepared, dispatch, leaf):
    scope_path, scope, _ = run_delivery.verified_input_scope(state, original, prepared, dispatch.get("grant_sha256"))
    path = scope_path.with_name(original["id"] + ".mcp-native.jsonl")
    raw = audit.read_audit(path)
    task = original["task_mcp"]
    receipt = audit.native_receipt(raw, path, task["scope"]["sha256"], expected_tools=scope["tools"])
    if not audit.same_receipt(task["native"], receipt, path):
        raise ValueError("MCP audit differs from original receipt")
    leaf.tools.update(f"mcp:{tool}" for tool in scope["tools"])
    size, errors = 0, Counter()
    for call in mcp_cleanup.parse_audit_events(raw, "Task MCP observations"):
        if call.get("method") != "tools/call":
            continue
        if (call.get("operation") or {}).get("attempt", original["id"]) != original["id"]:
            raise ValueError("Foreign tool operation")
        if call.get("tool") in scope["tools"]:
            leaf.used.add(f"mcp:{call['tool']}")
        if call.get("success") is False:
            errors[call["tool"]] += 1
        elif call.get("success") is True:
            if call["tool"] == "read":
                count = call["read"]["bytes"]
                if type(count) is not int or count < 0:
                    raise ValueError("Invalid read length")
                size += count
            elif call["tool"] == "web_search":
                leaf.used.add("network:web_search")
    return size, errors, receipt.get("audit_capacity_reached", False)


def _attempt(state, snap, dispatch, leaf, meters, errors):
    observed = inspect_attempt(state, snap, dispatch, meters)
    prepared = observed["input"]
    telemetry = observed.get("telemetry") or {}
    timing = observed["stage_timing"]
    if timing["available"]:
        meters["failed_reads"] = timing["events"]["failed_reads"]
    if not prepared["available"] or not timing["available"] or not telemetry.get("available"):
        meters["incomplete"] = 1
    if telemetry.get("available"):
        meters.update(_normalized_usage(telemetry))
        try:
            errors |= _native_tools(state, telemetry, leaf)
        except RECEIPT_ERRORS:
            # The independently sealed server audit can still supply reads and failures.
            meters["incomplete"] = 1
    if prepared["available"] and dispatch.get("mode") in ("task-mcp", "workspace-task-mcp"):
        size, failures, clipped = _mcp_calls(state, observed["run"], prepared, dispatch, leaf)
        errors |= failures
        meters["mcp_read_bytes"] = size
        if clipped:
            meters["incomplete"] = 1


def _events(state, snap, leaves, signals):
    dispatches = {}
    reads = Counter()
    slots = Counter()
    suspended = set()
    revisions = set()
    last_completed_at: str | None = None
    last_completed_dt: datetime | None = None
    for event in experience._events(state, snap):
        name, details = event["event"], event["details"]
        path, aid = details.get("node"), details.get("agent_run_id")
        leaf = signals[path]
        if name == "leaf_completed":
            ts = event.get("timestamp")
            parsed_ts = _timestamp_order_key(ts)
            if parsed_ts is not None and (last_completed_dt is None or parsed_ts > last_completed_dt):
                last_completed_dt = parsed_ts
                last_completed_at = ts
        if name == "leaf_dispatched" and aid:
            if aid in dispatches:
                raise ValueError("Duplicate dispatch in run")
            dispatches[aid] = details
            slot = (details["round"], path)
            if slot in suspended:
                suspended.remove(slot)
            else:
                slots[slot] += 1
            leaf.attempts += 1
        elif name == "leaf_heartbeat" and aid in dispatches:
            reads[aid] = max(reads[aid], details.get("failed_reads", 0))
        elif name == "external_wait_recorded" and aid in dispatches:
            # Only a subsequent continuation is exempt. The suspended dispatch can itself be a retry.
            suspended.add((details["round"], path))
        elif name == "leaf_completed" and (capability := leaves.get(path, {}).get("capability")):
            leaf.used.add(f"capability:{capability}")
            if leaves[path].get("permissions", {}).get("shell") and workflow_tools.resolve(capability).requires_shell:
                leaf.used.add("shell")
        elif name == "leaf_completed" and details.get("verdict") == "request-changes" and aid in dispatches:
            spec = leaves.get(path, {})
            if spec.get("role") == "reviewer" and spec.get("review_requirement", "required") == "required":
                revisions.add(aid)
        elif name == "leaf_failed" and leaves.get(path, {}).get("capability"):
            leaf.other_errors += 1
        if any(DENIED.search(str(value).replace("_", " ")) for value in
               (name, details.get("failure_kind"), details.get("error")) if value):
            leaf.denials += 1

    totals = Counter()
    for aid, dispatch in dispatches.items():
        path = dispatch["node"]
        leaf = signals[path]
        meters = Counter()
        errors = Counter()
        if not dispatch.get("used_custom_runner") and "capability" not in leaves.get(path, {}):
            try:
                _attempt(state, snap, dispatch, leaf, meters, errors)
            except RECEIPT_ERRORS:
                meters["incomplete"] = 1
        # Heartbeat counters are cumulative. The provider and MCP audit can witness the same failure.
        # Some providers include search and outline in the aggregate failed-read count.
        leaf.mcp_errors += max(errors.total(), reads[aid], meters["failed_reads"])
        totals.update(meters)
    totals["review_requests"] = len(revisions)
    totals["retries"] = sum(max(0, n - 1) for n in slots.values())
    return totals, last_completed_at


def _run_document(state, snap):
    row = state.read_query(lambda db: db.execute(
        "SELECT document FROM autopilot_runs WHERE run_id=? AND project=?",
        (snap["run_id"], snap["project"]),
    ).fetchone())
    if not row:
        raise ValueError("Run changed during inspection")
    run = assets.parse_json(row[0], "Autopilot observation", finite=True, bounded=True)
    if (any(run[k] != snap[k] for k in ("run_id", "project", "status"))
            or run["workflow"]["id"] != snap["workflow_id"]):
        raise ValueError("Mismatched run identity")
    # Archived workspace captures and review ledgers are stored by digest outside the projection.
    report = run.get("acceptance_report")
    if report is not None and not isinstance(report, dict):
        return run, False
    if (run.get("round_history") or (report and report.get("review_ledger"))
            or (run.get("initial_context") or {}).get("evidence_blob_sha256")):
        try:
            return engine.inspect_run(state, snap["run_id"]), True
        except RECEIPT_ERRORS:
            return run, False
    return run, True


def _workspace_write(receipt) -> bool | None:
    """Distinguish malformed write evidence from an absent capture."""
    if receipt is None:
        return False
    if not isinstance(receipt, dict):
        return None
    stat = receipt.get("round_diff_stat", "")
    status, paths = receipt.get("git_status_short", []), receipt.get("evidence_paths", [])
    if not isinstance(stat, str) or not all(
        isinstance(items, list) and all(isinstance(item, str) for item in items) for items in (status, paths)
    ):
        return None
    return bool(stat or status or paths)


def _window(primary, project, window_runs, workflow, *, extra_homes=(), include_success=True, audit_only=False):
    for state, rid in experience.run_window(primary, project, window_runs, workflow, extra_homes):
        snap = experience._run_fence(state, rid, project)
        if not include_success and snap["status"] == "completed":
            continue
        run, complete = _run_document(state, snap)
        leaves = {leaf["path"]: leaf for leaf in run.get("leaves", ())}
        signals = defaultdict(_Leaf)
        counts, last_completed_at = _events(state, snap, leaves, signals)
        history = run.get("round_history", ()) if complete else ()
        for entry in (*history, run):
            nodes = entry.get("node_states", {})
            if not isinstance(nodes, dict):
                complete = False
                continue
            for path, node in nodes.items():
                wrote = _workspace_write(node.get("workspace_receipt")) if isinstance(node, dict) else None
                if wrote is None:
                    complete = False
                elif wrote:
                    signals[path].used.add("write:workspace")
        feedback = Counter()
        if not audit_only:
            try:
                feedback.update(item["failure_kind"] for item in experience._quality_stream(state, rid, (), snap)
                                if item["taxonomy"] == "quality_escape")
            except RECEIPT_ERRORS:
                # Feedback can reopen the same archive or a separate evidence run.
                feedback = None
        review = engine.summarize_review_outcome(run) if complete else {}
        if not complete or feedback is None:
            counts["incomplete"] += 1
        experience._recheck(state, snap)
        yield {
            "run_id": rid, "project": snap["project"], "workflow_id": snap["workflow_id"], "status": snap["status"],
            "scale_bucket": _scale(run), "rounds": run.get("round"),
            "wall_s": _wall_seconds(run, last_completed_at=last_completed_at),
            "tokens": {key: counts.get(key) for key in _TOKENS}, "retries": counts["retries"],
            "mcp_read_bytes": counts.get("mcp_read_bytes"), "mcp_errors": sum(s.mcp_errors for s in signals.values()),
            "reconstruction_warnings": counts["reconstruction_warnings"],
            "incomplete_attempts": counts["incomplete"], "quality_escapes": feedback.total() if feedback is not None else None,
            "feedback": dict(feedback) if feedback is not None else None,
            "review_blockers": review["unresolved_blockers"] if review.get("review_outcome") else None,
            "review_requests": counts["review_requests"],
            "summary": {"manifest_digest": snap["manifest_digest"], "latest_seq": snap["latest_seq"],
                        "review_outcome": review.get("review_outcome"), "fencing_epoch": snap["fencing_epoch"]},
        }, leaves, signals, state, snap["updated_at"]


def _total(values):
    measured = [value for value in values if value is not None]
    return sum(measured) if measured else None


def _cohorts(state, groups):
    """Keep D1–D4 attached to their full registered populations, even across window boundaries."""
    owners = {row["run_id"]: (row["project"], key) for key, rows in groups.items() for row in rows}
    matches = state.read_query(lambda db: db.execute("""
        SELECT DISTINCT project, json_extract(document, '$.run_id') AS rid,
                        json_extract(document, '$.cohort_digest') AS digest
        FROM optimizations WHERE id GLOB 'rsi:eval:case:v1:*' AND rid IN (SELECT value FROM json_each(?))
        ORDER BY project, digest, rid LIMIT ?""", (json.dumps(list(owners)), MAX_ROWS + 1)).fetchall())
    summaries = {}
    links = defaultdict(list)
    for project, rid, digest in matches[:MAX_ROWS]:
        owner, key = owners[rid]
        if owner != project:
            continue
        if (project, digest) not in summaries:
            scope = {"project": project, "cohort_digest": digest}
            try:
                summary = experience.evaluation_summary(state, **scope)
            except RECEIPT_ERRORS:
                # Never substitute the local window for an unverifiable cohort or oracle.
                scope["incomplete"] = True
                summary = None
            summaries[project, digest] = {**scope, **{
                d: {k: summary[d][k] if summary is not None else None for k in ("k", "n")} for d in ("d1", "d2", "d3", "d4")
            }}
        if summaries[project, digest] not in links[key]:
            links[key].append(summaries[project, digest])
    return links, len(matches) > MAX_ROWS


def _bucket(key, rows, cohorts):
    workflow, scale = key
    wall = sorted(row["wall_s"] for row in rows if row["wall_s"] is not None)
    status = Counter(row["status"] for row in rows)
    return {
        "workflow_id": workflow, "scale_bucket": scale, "total": len(rows),
        "completed": status["completed"], "failed": status["failed"] + status["expired"],
        "cancelled": status["cancelled"] + status["stopped"] + status["aborted"],
        "status_counts": dict(status), "completion_rate": status["completed"] / len(rows),
        "wall_s": {"samples": len(wall), "median": median(wall) if wall else None,
                   "p95": wall[math.ceil(0.95 * len(wall)) - 1] if wall else None},
        "tokens": {k: _total(row["tokens"][k] for row in rows) for k in _TOKENS},
        **{k: _total(row[k] for row in rows) for k in (
            "retries", "mcp_read_bytes", "mcp_errors", "quality_escapes", "review_requests", "review_blockers",
            "incomplete_attempts", "reconstruction_warnings")},
        "feedback": {kind: _total(row["feedback"].get(kind, 0) for row in rows if row["feedback"] is not None)
                     for kind in rsi_feedback.KINDS},
        "full_evaluation_cohorts": cohorts,
    }


@assets.without_publication_recovery()
def bucketed_telemetry(state: State, *, project=None, window_runs=50, workflow=None, extra_homes=()) -> dict:
    """Group by packet paths or frozen input files (up to 10, 11–40, 41+).

    Completion uses all selected runs, including pending work. Expiry counts as
    failure, STOP and abort as cancellation. P95 uses nearest rank; awaiting_acceptance
    runs measure execution span to the latest leaf completion (or updated_at). Input
    tokens are normalized across providers via cache_included_in_input into
    total_input_tokens (also mirrored in input_tokens, including cache writes when
    reported separately), uncached_input_tokens, cached_input_tokens and
    cache_write_tokens. Review requests span all rounds. Unresolved blockers refer to
    the final report. Incomplete attempts include one additional count per run with
    unverified run receipts.
    """
    groups = defaultdict(list)
    per_home = defaultdict(lambda: defaultdict(list))
    for row, _, _, reader, _ in _window(state, project, window_runs, workflow, extra_homes=extra_homes):
        key = row["workflow_id"], row["scale_bucket"]
        groups[key].append(row)
        per_home[reader][key].append(row)
    links, clipped = defaultdict(list), False
    for reader, local in per_home.items():
        cohorts, truncated = _cohorts(reader, local)
        clipped |= truncated
        for key, summaries in cohorts.items():
            links[key].extend(summaries)
    return incident_clusters.bounded_lists({
        "execution_authorized": False, "cohort_links_truncated": clipped,
        "buckets": [_bucket(key, rows, links[key]) for key, rows in groups.items()],
    })


@assets.without_publication_recovery()
def trajectory_view(state: State, *, project=None, window_runs=50, include_success=True, workflow=None, extra_homes=()) -> dict:
    """Return trace pointers for open-ended investigation of additions, simplifications or deletions."""
    traces = _window(state, project, window_runs, workflow, include_success=include_success, extra_homes=extra_homes)
    return incident_clusters.bounded_lists({"execution_authorized": False, "trajectories": (row for row, _, _, _, _ in traces)})


@assets.without_publication_recovery()
def passive_affordance_audit(state: State, *, project=None, window_runs=50, workflow=None, extra_homes=()) -> dict:
    """Compare positive observations on the same project, workflow, leaf and grant.

    A burst is two or more observed failures in one run. Include each contributing leaf.
    Unobserved grants can reflect missing instrumentation or an undispatched branch.
    """
    bursts, denials, incomplete, compactions, active_runs = [], [], [], [], []
    permissions = {}
    diagnostics = Diagnostics()
    for row, leaves, signals, _, updated_at in _window(state, project, window_runs, workflow, audit_only=True, extra_homes=extra_homes):
        identity = {k: row[k] for k in ("project", "workflow_id", "run_id", "status")}
        if row["incomplete_attempts"]:
            incomplete.append({**identity, "attempts": row["incomplete_attempts"],
                               "reconstruction_warnings": row["reconstruction_warnings"]})
        errors = sum(s.mcp_errors + s.other_errors for s in signals.values())
        run_compactions = 0
        for path, signal in signals.items():
            count = signal.mcp_errors + signal.other_errors
            if count and errors >= 2:
                bursts.append({**identity, "leaf": path, "errors": count, "run_errors": errors})
            diagnostics.include({**identity, "leaf": path}, signal.diagnostics)
            if signal.diagnostics.compactions:
                run_compactions += signal.diagnostics.compactions
                compactions.append({**identity, "leaf": path, "count": signal.diagnostics.compactions})
            if signal.denials:
                denials.append({**identity, "leaf": path, "count": signal.denials})
        if row["status"] not in engine.TERMINAL_STATUSES:
            active_runs.append({
                **identity,
                "round": row["rounds"],
                "updated_at": updated_at,
                "attempts": sum(s.attempts for s in signals.values()),
                "compactions": run_compactions,
                "errors": errors,
            })
        for path, leaf in leaves.items():
            for grant in sorted(set(_grants(leaf)) | signals[path].tools):
                key = row["project"], row["workflow_id"], path, grant
                counts = permissions.setdefault(key, Counter())
                counts["declared_runs"] += 1
                counts["dispatched_runs"] += int(bool(signals[path].attempts))
                counts["observed_runs"] += int(grant in signals[path].used)
    return incident_clusters.bounded_lists({
        "execution_authorized": False,
        "active_runs": active_runs,
        "provider_rejections": diagnostics.rejections, "permission_denials": denials, "tool_error_bursts": bursts,
        "command_failures": diagnostics.failures(),
        "compaction_events": compactions,
        "unobserved_in_window": [
            {"project": owner, "workflow_id": wf, "leaf": path, "grant": grant, **counts}
            for (owner, wf, path, grant), counts in permissions.items() if not counts["observed_runs"]
        ],
        "incomplete_receipts": incomplete,
    })
