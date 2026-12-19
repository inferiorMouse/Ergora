"""Bounded passive observations of original Autopilot runs, including successes.

A window is the most recently updated runs after project and workflow selection.
Missing metering is distinct from a reported zero. No observation grants authority.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median

from ergora.agents import run_inspection
from ergora.agents.attempts import run_delivery
from ergora.agents.backend_adapters import registry
from ergora.agents.mcp import audit
from ergora.agents.tools import workflow_tools
from ergora.autopilot.coordination import engine
from ergora.evidence import agent_sources, mcp_cleanup
from ergora.identity import sha256_bytes
from ergora.improvement import incident_clusters, rsi_feedback
from ergora.operations import experience
from ergora.storage import assets
from ergora.storage.artifact_query import MAX_ROWS
from ergora.storage.state import State

_DENIED = re.compile(
    r"\b(?:EACCES|EPERM|operation not permitted|read-only file system|tool call denied by pre-tool hook|"
    r"(?:permission|access|sandbox|isolation|policy)[ _-](?:denied|denial|blocked|violation|rejected))\b", re.I
)
_TOKENS = ("input_tokens", "output_tokens")
_RECEIPT_ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError)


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


def _wall_seconds(run):
    try:
        elapsed = (datetime.fromisoformat(run["finished_at"]) - datetime.fromisoformat(run["created_at"])).total_seconds()
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return elapsed if elapsed >= 0 else None


@dataclass
class _Leaf:
    attempts: int = 0
    mcp_errors: int = 0
    other_errors: int = 0
    denials: int = 0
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


def _provider_tools(events):
    """Only terminal tool records. Never search task text, model prose or successful output for errors."""
    names = {}
    finished = set()
    for event in events:
        kind = event.get("type")
        if kind == "item.completed":
            item = event["item"]
            tool = item["type"]
            if tool not in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
                continue
            result = item["result"] if isinstance(item.get("result"), dict) else {}
            failed = (item.get("status") == "failed" or item.get("error") is not None or bool(item.get("exit_code"))
                      or result.get("isError") or result.get("is_error"))
            yield item.get("tool", tool), failed, item.get("error") or item.get("aggregated_output") or result
        elif event.get("event") == "step_update":
            step = event["step_update"]
            if step.get("step_type") == "tool" and step.get("state") in ("DONE", "ERROR"):
                index = step.get("step_index")
                if index is not None:
                    if index in finished:
                        continue
                    finished.add(index)
                info = step.get("tool_info") or {}
                failed = step["state"] == "ERROR" or bool(info.get("error"))
                yield step["tool_name"].removeprefix("mcp_ergora_task_"), failed, info.get("error") or info.get("output")
        elif kind == "tool_execution_end":
            yield event["toolName"].removeprefix("mcp__ergora_task__"), event.get("isError"), event.get("result")
        elif kind in ("assistant", "user"):
            content = (event.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    names[block["id"]] = block["name"].removeprefix("mcp__ergora_task__")
                elif block.get("type") == "tool_result" and block["tool_use_id"] in names:
                    yield names.pop(block["tool_use_id"]), block.get("is_error"), block.get("content")


def _native_tools(state, telemetry, leaf):
    errors = Counter()
    if telemetry.get("source_artifact") != "stdout.txt" or not telemetry.get("source_sha256"):
        return errors
    adapter = registry.for_binding({"tool": telemetry["source"]})
    raw = agent_sources.artifact(state.root / "runs" / telemetry["attempt_id"], "stdout.txt", adapter.telemetry_byte_limit)
    if sha256_bytes(raw) != telemetry["source_sha256"]:
        raise ValueError("Tool events differ from the original provider receipt")
    for name, failed, diagnostic in _provider_tools(adapter.stdout_events(raw)):
        denied = bool(failed and _DENIED.search(str(diagnostic)))
        leaf.denials += int(denied)
        if name in ("command_execution", "run_command", "Bash", "bash"):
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
    aid = dispatch["agent_run_id"]
    observed = run_inspection.inspect_run(state, snap["project"], aid)
    prepared = observed["input"]
    envelope = prepared.get("leaf_envelope") or {}
    if (not prepared["available"] or prepared["digest"] != dispatch["input_digest"]
            or prepared["request"]["instance"] != dispatch["node"]
            or prepared["request"]["task_sha256"] != dispatch["task_sha256"]
            or ((envelope or dispatch.get("mode") in ("task-mcp", "workspace-task-mcp"))
                and (envelope.get("parent_run_id") != snap["run_id"] or envelope.get("dispatch_round") != dispatch["round"]))):
        raise ValueError("Attempt differs from the frozen dispatch")
    telemetry = observed.get("telemetry") or {}
    timing = observed["stage_timing"]
    if timing["available"]:
        meters["failed_reads"] = timing["events"]["failed_reads"]
    if not timing["available"] or not telemetry.get("available") or telemetry.get("attempt_id") != aid:
        meters["incomplete"] = 1
    if telemetry.get("available") and telemetry.get("attempt_id") == aid:
        for key in _TOKENS:
            if (value := telemetry["usage"].get(key)) is not None:
                meters[key] = value
        try:
            errors |= _native_tools(state, telemetry, leaf)
        except _RECEIPT_ERRORS:
            # The independently sealed server audit can still supply reads and failures.
            meters["incomplete"] = 1
    if dispatch.get("mode") in ("task-mcp", "workspace-task-mcp"):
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
    for event in experience._events(state, snap):
        name, details = event["event"], event["details"]
        path, aid = details.get("node"), details.get("agent_run_id")
        leaf = signals[path]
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
        if any(_DENIED.search(str(value).replace("_", " ")) for value in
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
            except _RECEIPT_ERRORS:
                meters["incomplete"] = 1
        # Heartbeat counters are cumulative. The provider and MCP audit can witness the same failure.
        # Some providers include search and outline in the aggregate failed-read count.
        leaf.mcp_errors += max(errors.total(), reads[aid], meters["failed_reads"])
        totals.update(meters)
    totals["review_requests"] = len(revisions)
    totals["retries"] = sum(max(0, n - 1) for n in slots.values())
    return totals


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
        except _RECEIPT_ERRORS:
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


def _window(state, project, window_runs, workflow, *, include_success=True, audit_only=False):
    for rid in experience._window(state, project, window_runs, workflow):
        snap = experience._run_fence(state, rid, project)
        if not include_success and snap["status"] == "completed":
            continue
        run, complete = _run_document(state, snap)
        leaves = {leaf["path"]: leaf for leaf in run.get("leaves", ())}
        signals = defaultdict(_Leaf)
        counts = _events(state, snap, leaves, signals)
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
            except _RECEIPT_ERRORS:
                # Feedback can reopen the same archive or a separate evidence run.
                feedback = None
        review = engine.summarize_review_outcome(run) if complete else {}
        if not complete or feedback is None:
            counts["incomplete"] += 1
        experience._recheck(state, snap)
        yield {
            "run_id": rid, "project": snap["project"], "workflow_id": snap["workflow_id"], "status": snap["status"],
            "scale_bucket": _scale(run), "rounds": run.get("round"), "wall_s": _wall_seconds(run),
            "tokens": {key: counts.get(key) for key in _TOKENS}, "retries": counts["retries"],
            "mcp_read_bytes": counts.get("mcp_read_bytes"), "mcp_errors": sum(s.mcp_errors for s in signals.values()),
            "incomplete_attempts": counts["incomplete"], "quality_escapes": feedback.total() if feedback is not None else None,
            "feedback": dict(feedback) if feedback is not None else None,
            "review_blockers": review["unresolved_blockers"] if review.get("review_outcome") else None,
            "review_requests": counts["review_requests"],
            "summary": {"manifest_digest": snap["manifest_digest"], "latest_seq": snap["latest_seq"],
                        "review_outcome": review.get("review_outcome"), "fencing_epoch": snap["fencing_epoch"]},
        }, leaves, signals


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
            except _RECEIPT_ERRORS:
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
            "incomplete_attempts")},
        "feedback": {kind: _total(row["feedback"].get(kind, 0) for row in rows if row["feedback"] is not None)
                     for kind in rsi_feedback.KINDS},
        "full_evaluation_cohorts": cohorts,
    }


@assets.without_publication_recovery()
def bucketed_telemetry(state: State, *, project=None, window_runs=50, workflow=None) -> dict:
    """Group by packet paths or frozen input files (up to 10, 11–40, 41+).

    Completion uses all selected runs, including pending work. Expiry counts as
    failure, STOP and abort as cancellation. P95 uses nearest rank. Input and
    output totals sum available provider counters with their native cache semantics.
    Review requests span all rounds. Unresolved blockers refer to the final report.
    Incomplete attempts include one additional count per run with unverified run receipts.
    """
    reader = experience._reader(state)
    groups = defaultdict(list)
    for row, _, _ in _window(reader, project, window_runs, workflow):
        groups[row["workflow_id"], row["scale_bucket"]].append(row)
    links, clipped = _cohorts(reader, groups)
    return incident_clusters.bounded_lists({
        "execution_authorized": False, "cohort_links_truncated": clipped,
        "buckets": [_bucket(key, rows, links[key]) for key, rows in groups.items()],
    })


@assets.without_publication_recovery()
def trajectory_view(state: State, *, project=None, window_runs=50, include_success=True, workflow=None) -> dict:
    """Return trace pointers for open-ended investigation of additions, simplifications or deletions."""
    traces = _window(experience._reader(state), project, window_runs, workflow, include_success=include_success)
    return incident_clusters.bounded_lists({"execution_authorized": False, "trajectories": (row for row, _, _ in traces)})


@assets.without_publication_recovery()
def passive_affordance_audit(state: State, *, project=None, window_runs=50, workflow=None) -> dict:
    """Compare positive observations on the same project, workflow, leaf and grant.

    A burst is two or more observed failures in one run. Include each contributing leaf.
    Unobserved grants can reflect missing instrumentation or an undispatched branch.
    """
    bursts, denials, incomplete = [], [], []
    permissions = {}
    for row, leaves, signals in _window(experience._reader(state), project, window_runs, workflow, audit_only=True):
        identity = {k: row[k] for k in ("project", "workflow_id", "run_id", "status")}
        if row["incomplete_attempts"]:
            incomplete.append({**identity, "attempts": row["incomplete_attempts"]})
        errors = sum(s.mcp_errors + s.other_errors for s in signals.values())
        for path, signal in signals.items():
            count = signal.mcp_errors + signal.other_errors
            if count and errors >= 2:
                bursts.append({**identity, "leaf": path, "errors": count, "run_errors": errors})
            if signal.denials and row["status"] == "completed":
                denials.append({**identity, "leaf": path, "count": signal.denials})
        for path, leaf in leaves.items():
            for grant in sorted(set(_grants(leaf)) | signals[path].tools):
                key = row["project"], row["workflow_id"], path, grant
                counts = permissions.setdefault(key, Counter())
                counts["declared_runs"] += 1
                counts["dispatched_runs"] += int(bool(signals[path].attempts))
                counts["observed_runs"] += int(grant in signals[path].used)
    return incident_clusters.bounded_lists({
        "execution_authorized": False,
        "tool_error_bursts": bursts, "permission_denials": denials,
        "unobserved_in_window": [
            {"project": owner, "workflow_id": wf, "leaf": path, "grant": grant, **counts}
            for (owner, wf, path, grant), counts in permissions.items() if not counts["observed_runs"]
        ],
        "incomplete_receipts": incomplete,
    })
