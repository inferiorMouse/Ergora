"""Bounded read-only experiment evidence and zero-token incident collection."""

import base64
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import TypedDict, Unpack

from ergora import __version__
from ergora.agents.attempts import run_delivery
from ergora.autopilot.coordination import engine, observer_input
from ergora.improvement import eval_ledger, incident_clusters, rsi_custody, rsi_feedback, template_forge_eval
from ergora.operations._attempt_diagnostics import RECEIPT_ERRORS, Diagnostics, inspect_attempt
from ergora.storage import assets, blobs, verification_cache
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_ROWS, MAX_SECONDS
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import InspectionChangedError, State, WalWithoutShmError


def _reader(state):
    return State(state.root, read_only=True)


def _limit(value):
    if type(value) is not int or not 1 <= value <= MAX_ROWS:
        raise ValueError("Expected 1 to 1000 rows")
    return value


class Inventory(TypedDict, total=False):
    project: str | None
    workflow: str | None
    status: str | None
    since: str | None
    limit: int
    cursor: str | None


def _cursor(cursor):
    if cursor is None:
        return None, None
    if not isinstance(cursor, str) or not re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)?/[a-f0-9]{12,64}", cursor):
        raise ValueError("Invalid inventory cursor")
    before, last = cursor.split("/")
    try:
        datetime.fromisoformat(before)
    except ValueError:
        raise ValueError("Invalid inventory cursor") from None
    return before, last


def list_runs(state, **options: Unpack[Inventory]) -> dict:
    limit = _limit(options.get("limit", 20))
    cursor = options.get("cursor")
    since = options.get("since")
    if since:
        datetime.fromisoformat(since)
    before, last = _cursor(cursor)
    rows = _reader(state).read_query(lambda db: db.execute("""
            SELECT run_id, project, status, updated_at, fencing_epoch,
                   coalesce(json_extract(document,'$.workflow.preset'),json_extract(document,'$.workflow.id'),
                            json_extract(document,'$.workflow')) AS workflow
            FROM autopilot_runs WHERE (:project IS NULL OR project=:project) AND (:status IS NULL OR status=:status)
            AND (:workflow IS NULL OR workflow=:workflow OR json_extract(document,'$.workflow.id')=:workflow)
            AND (:since IS NULL OR julianday(updated_at)>=julianday(:since))
            AND (:before IS NULL OR (updated_at,run_id)<(:before,:last))
            ORDER BY updated_at DESC, run_id DESC LIMIT :n""",
            {"project": options.get("project"), "status": options.get("status"), "workflow": options.get("workflow"),
             "since": since, "before": before, "last": last, "n": limit + 1}).fetchall())
    result = incident_clusters.bounded_lists({"runs": [dict(row) for row in rows[:limit]], "next_cursor": None})
    if len(result["runs"]) < len(rows):
        if not result["runs"]:
            raise ValueError("Run inventory entry exceeds the output limit")
        tail = result["runs"][-1]
        result["next_cursor"] = tail["updated_at"] + "/" + tail["run_id"]
    if len(canonical_json_bytes(result)) >= MAX_OUTPUT_BYTES:
        raise ValueError("Invalid inventory cursor")
    return result


def _run_fence(state, rid, project):
    def query(db):
        db.execute("BEGIN")
        return incident_clusters.run_fence(db, rid, project)
    return state.read_query(query)


def _display(state, doc):
    def query(db):
        db.execute("BEGIN")
        ops = db.execute("SELECT op_id,leaf_path,attempt_id,provider,state,fencing_epoch,updated_at FROM external_operations "
                         "WHERE run_id=? ORDER BY op_id LIMIT ?", (doc["run_id"], MAX_ROWS + 1))
        keys = [incident_clusters.incident_key(item, mode) for item in doc["incidents"]
                for mode in incident_clusters.GROUPINGS]
        refs = [item["ref_id"] for item in doc["evidence_refs"]]
        # Reservation and NoChange records identify the run only through their sealed packet.
        prior = db.execute("""
            SELECT o.document FROM optimizations o LEFT JOIN artifact_blobs b
            ON b.sha256=json_extract(o.document,'$.packet_blob')
            WHERE o.project=:project AND (o.id GLOB 'rsi:v1:*' OR o.id GLOB 'rsi:dismiss:v1:*') AND (
                json_extract(o.document,'$.milestone_id')=:rid OR
                json_extract(o.document,'$.cluster_key') IN (SELECT value FROM json_each(:keys)) OR
                :rid IN (SELECT value FROM json_each(o.document,'$.run_ids')) OR
                EXISTS (SELECT 1 FROM json_each(o.document,'$.evidence_refs') e
                        WHERE e.value IN (SELECT value FROM json_each(:refs))
                           OR CASE WHEN e.type='object' THEN json_extract(e.value,'$.run_id')=:rid END) OR
                EXISTS (SELECT 1 FROM json_each(CAST(b.inline_blob AS TEXT),'$.runs') r
                        WHERE json_extract(r.value,'$.run_id')=:rid))
            ORDER BY o.id LIMIT :limit""",
            {"project": doc["project"], "rid": doc["run_id"], "keys": json.dumps(keys),
             "refs": json.dumps(refs), "limit": MAX_ROWS + 1})
        return incident_clusters.bounded_lists({**doc, "external_operations": (dict(op) for op in ops),
                                                "decisions": (json.loads(value) for value, in prior)})

    return state.read_query(query)


def _events(state, snap):
    after, end, deadline = 0, snap["latest_seq"], monotonic() + MAX_SECONDS
    while after < end:
        if monotonic() >= deadline:
            raise TimeoutError("Event inspection timed out")
        page = engine.read_run_events_range(state, snap["run_id"], after_seq=after, snapshot_seq=end, limit=500)
        if not page["events"]:
            raise ValueError("Missing event page")
        for event in page["events"]:
            after += 1
            if event["seq"] != after or event["run_id"] != snap["run_id"]:
                raise ValueError("Missing or foreign event")
            yield event


def _failure_stream(state, snap, *, feedback_only=False, dispatches=None):
    def events():
        for event in _events(state, snap):
            if dispatches is not None and event["event"] == "leaf_dispatched":
                dispatches.append(event["details"])
            yield event

    rid = snap["run_id"]
    stream = () if feedback_only else incident_clusters.failures(events())
    for item in _quality_stream(state, rid, stream, snap):
        yield incident_clusters.attributed(item, snap)
    _recheck(state, snap)


def _quality_stream(state, rid, stream, snap):
    rows = list(stream)
    if any(item["taxonomy"] == "quality_non_convergence" for item in rows):
        view = _view(state, rid, {})
        _recheck(state, view)
        yield from (item for item in view["incidents"] if item["taxonomy"] != "quality_non_convergence" or item["verified"])
        return
    yield from rows
    if snap["feedback_digest"] != canonical_sha256([]):
        docs = rsi_feedback.verified(state, rid, observer_input.read_incident_projection)
        yield from rsi_feedback.incidents(docs)


def _advisory_streams(db, ids, deadline):
    # The prompt has only a SQLite snapshot. Quality evidence needs live receipt
    # and possibly Git verification, which belongs in failures and inspection.
    for rid in ids:
        if monotonic() >= deadline:
            raise TimeoutError("Advisory budget exhausted")
        snap = incident_clusters.run_fence(db, rid, None, include_feedback=False)
        _, rows = next(incident_clusters.indexed(db, [rid], deadline))
        yield rid, (incident_clusters.attributed(item, snap) for item in rows
                    if item["taxonomy"] != "quality_non_convergence")


def run_window(state, project, limit, workflow=None, extra_homes=()):
    """One global window. The newest copy of each project run wins, preferring the primary on ties."""
    primary = _reader(state)
    readers = {primary.root: primary}
    for home in extra_homes:
        reader = State(home, read_only=True)
        readers.setdefault(reader.root, reader)
    selected = {}
    for reader in readers.values():
        rows = reader.read_query(lambda db: db.execute(
            """SELECT project,run_id,updated_at FROM autopilot_runs WHERE (? IS NULL OR project=?)
               AND (? IS NULL OR json_extract(document,'$.workflow.id')=?) ORDER BY updated_at DESC,run_id DESC LIMIT ?""",
            (project, project, workflow, workflow, _limit(limit)),
        ).fetchall(), timeout=0.03)
        for owner, rid, stamp in rows:
            if (owner, rid) not in selected or stamp > selected[owner, rid][0]:
                selected[owner, rid] = stamp, rid, reader
    ordered = sorted(selected.values(), key=lambda item: item[:2], reverse=True)
    return [(reader, rid) for _, rid, reader in ordered[:limit]]


@assets.without_publication_recovery()
def cluster_failures(state, *, project=None, window_runs=30, group_by="signature", workflow=None) -> dict:
    state = _reader(state)
    diagnostics = Diagnostics()
    meters = Counter()
    causes = defaultdict(set)

    def streams():
        for reader, rid in run_window(state, project, window_runs, workflow):
            snap = _run_fence(reader, rid, project)
            dispatches = []
            incidents = list(_failure_stream(reader, snap, dispatches=dispatches))
            signals = defaultdict(Diagnostics)
            for dispatch in dispatches:
                if dispatch.get("used_custom_runner") or dispatch.get("role") == "tool" or not dispatch.get("agent_run_id"):
                    continue
                try:
                    telemetry = inspect_attempt(reader, snap, dispatch, meters).get("telemetry") or {}
                    if telemetry.get("available"):
                        signals[dispatch["node"]].observe(reader, telemetry)
                except RECEIPT_ERRORS:
                    continue  # The original incident remains visible without provider attribution.
            categories = {}
            for path, signal in signals.items():
                identity = {"project": snap["project"], "run_id": rid, "leaf": path, "status": snap["status"]}
                diagnostics.include(identity, signal)
                categories.update({(path, r["attempt_id"]): r["category"] for r in signal.rejections})
            for item in incidents:
                if item["taxonomy"] == "unknown":
                    causes[incident_clusters.incident_key(item, group_by)].add(categories.get((item["node"], item["attempt"])))
            _recheck(reader, snap)
            yield rid, incidents

    groups = incident_clusters.clusters(streams(), group_by)

    def annotate(db):
        for group in groups:
            # Display attribution only. Dismissal and triage still bind the original event keys.
            if (categories := causes.get(group["cluster_key"])) and None not in categories:
                group.update(taxonomy="infra_external", provider_categories=sorted(categories))
                if group_by == "signature":
                    group["signature"] = "provider: " + ", ".join(sorted(categories))
            group["witness_run_id"] = group["run_ids"][0]
            group["dismissed"] = rsi_custody.is_advisory_dismissed(db, group["project"], group["cluster_key"])
        return incident_clusters.bounded_lists({"clusters": groups, "version_rollups": incident_clusters.version_rollups(groups),
                                                "reconstruction_warnings": meters["reconstruction_warnings"],
                                                "provider_rejections": diagnostics.rejections,
                                                "command_failures": diagnostics.failures(),
                                                "execution_authorized": False})

    return state.read_query(annotate)


def find_observed_cluster(state, *, project, cluster_key, run_id=None, max_runs=MAX_ROWS):
    """Find an actual event, active feedback, or fast positive-opportunity witness before display limits."""
    from ergora.operations import _opportunity_index

    state = _reader(state)
    ids = [run_id] if run_id is not None else [rid for _, rid in run_window(state, project, max_runs)]
    recent = set(ids)
    if run_id is None:
        ids.extend(rid for rid in rsi_feedback.run_ids(state, project) if rid not in recent)
    for rid in ids:
        snap = _run_fence(state, rid, project)
        for item in _failure_stream(state, snap, feedback_only=rid not in recent):
            for mode in incident_clusters.GROUPINGS:
                if incident_clusters.incident_key(item, mode) == cluster_key:
                    witness = {**snap, "group_by": mode, "seq": item["seq"], "cluster_key": cluster_key}
                    witness["sha256"] = state.read_query(lambda db, w=witness: incident_clusters.witness_digest(db, w))
                    return witness
    with state.connect(timeout=0.05) as db:
        candidates = _opportunity_index.fast_sqlite_opportunity_candidates(
            db,
            project,
            run_id,
            window_runs=30,
            deadline=monotonic() + 2.0,
            include_dismissed=True,
        )
    for cand in candidates:
        if cand["opportunity_key"] != cluster_key:
            continue
        witness_rids = [run_id] if run_id is not None else list(cand.get("witness_run_ids") or ())
        for witness_rid in witness_rids:
            snap = _run_fence(state, witness_rid, project)
            if snap["latest_seq"] <= 0:
                continue
            witness = {**snap, "group_by": "opportunity", "seq": snap["latest_seq"], "cluster_key": cluster_key}
            witness["sha256"] = state.read_query(lambda db_, w=witness: incident_clusters.witness_digest(db_, w))
            return witness
    return None


def dismiss_advisory(state, *, project, cluster_key, reason=None, run_id=None) -> dict:
    return rsi_custody.dismiss_advisory(state, project=project, cluster_key=cluster_key, reason=reason,
                                       run_id=run_id, find_observed_cluster=find_observed_cluster)


def _hint(group, project, rid):
    key, tag, count = group["cluster_key"], group["taxonomy"], group["distinct_runs"]
    if not project.isprintable() or len(project) > 128:
        return None
    return {"cluster_key": key, "family_key": group["family_key"], "taxonomy": tag, "distinct_runs": count,
            **{k: group[k] for k in incident_clusters.WORKFLOW_FIELDS}, "ergora_version": __version__,
            "summary": f"{tag} in {count} run(s)",
            "actions": {"inspect": {"project": project, "run_ids": group["run_ids"][:2], "milestone": rid},
                        "triage": {"project": project}, "dismiss": {"project": project, "cluster_key": key, "run_id": rid}}}


def advisory_hint(state, run_id, *, project=None, window_runs=30) -> dict | None:
    from ergora.operations import _opportunity_index

    deadline = monotonic() + 0.085
    try:
        with _reader(state).connect(timeout=0.01) as db:
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
            row = db.execute("SELECT project FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
            if not row or (project is not None and row[0] != project):
                return None
            project = row[0]
            ids = [run_id, *(r[0] for r in db.execute("SELECT run_id FROM autopilot_runs WHERE project=? AND run_id!=? "
                    "ORDER BY updated_at DESC,run_id DESC LIMIT ?", (project, run_id, _limit(window_runs) - 1)))]
            # Failure clusters always preempt positive-RSI opportunities.
            for group in incident_clusters.clusters(_advisory_streams(db, ids, deadline), "signature"):
                if (group["actionable"] and run_id in group["run_ids"]
                        and not rsi_custody.is_advisory_dismissed(db, project, group["cluster_key"])):
                    return _hint(group, project, run_id) if monotonic() < deadline else None
            if monotonic() < deadline:
                return _opportunity_index.fast_sqlite_opportunity_hint(
                    db, project, run_id, window_runs=window_runs, deadline=deadline,
                )
    except (ValueError, OSError, sqlite3.OperationalError, InspectionChangedError, WalWithoutShmError):
        return None
    return None


class Selection(TypedDict, total=False):
    project: str | None
    round_number: int | None
    leaf: str | None
    attempt: str | None


def _matches(item, options):
    return all(options.get(k) is None or item.get(v) == options[k]
               for k, v in (("round_number", "round"), ("leaf", "node"), ("attempt", "attempt")))


def _recheck(state, doc):
    fresh = _run_fence(state, doc["run_id"], doc["project"])
    if any(doc[k] != v for k, v in fresh.items()):
        raise ValueError("Run changed during inspection")


def _track_attempt(attempts, event, ordinals):
    d = event["details"]
    aid = d.get("agent_run_id")
    if not aid or event["event"] not in incident_clusters.ATTEMPT_EVENTS:
        return
    attempt = attempts.setdefault(aid, {"attempt": aid, "node": d.get("node")})
    attempt.setdefault("round", d.get("round"))
    attempt.update(seq=event["seq"], timestamp=event.get("timestamp"))
    if event["event"] == "leaf_dispatched":
        attempt.setdefault("input_digest", d.get("input_digest"))
        slot = attempt["round"], attempt["node"]
        ordinals[slot] += 1
        attempt.update(dispatch_ordinal=ordinals[slot], dispatch_seq=event["seq"])
    else:
        attempt.setdefault("status", d.get("status") or event["event"].removeprefix("leaf_"))
        if event["event"] == "leaf_completed" and attempt.get("verified") and attempt.get("status") == "completed":
            attempt["verdict"] = d.get("verdict")
    if attempt.get("prompt_bytes") is None:
        attempt["prompt_bytes"] = (d.get("resource_meter") or {}).get("prompt_bytes", d.get("prompt_bytes"))


def _projection(state, snap):
    try:
        projected: dict = dict(observer_input.read_incident_projection(state, snap["run_id"], project=snap["project"]))
    except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError) as error:
        reason = str(error)[:256] if isinstance(error, ValueError) else type(error).__name__
        projected = {"attempts": [], "captures": [], "settlements": [], "completeness": "incomplete",
                     "integrity_errors": [f"Run evidence verification failed: {reason}"]}
    if projected["completeness"] != "verified":
        errors = projected.setdefault("integrity_errors", [])
        for capture in projected["captures"]:
            if capture["status"] != "verified":
                errors.append(f"Workspace artifact ws-{capture['attempt']}.md: {capture['status']}")
        for attempt in projected["attempts"]:
            if not attempt.get("verified"):
                errors.append(f"Attempt {attempt['attempt']} receipt or result digest unverified")
        if not errors:
            errors.append(f"Run {snap['run_id']} manifest or receipts unverified (manifest digest {snap['manifest_digest']})")
    return projected


def _incidents(events, options, attempts, refs, projected, dispatches):
    complete = projected["completeness"] == "verified"
    ordinals = Counter()

    def observe(event, item):
        _track_attempt(attempts, event, ordinals)
        details = event["details"]
        if (dispatches is not None and event["event"] == "leaf_dispatched"
                and details.get("mode") in ("task-mcp", "workspace-task-mcp")
                and (aid := details.get("agent_run_id"))):
            dispatches[aid] = attempts[aid], details
        # Classify retries against the full history before selecting witnesses for this view.
        if not _matches(item or {}, options):
            return None
        if item or event["seq"] == 1:
            refs.append(incident_clusters.evidence_reference(event["run_id"], "event", event["seq"], canonical_sha256(event)))
        if item and item["taxonomy"] == "quality_non_convergence":
            return complete if incident_clusters.matches_outcome(event, projected.get("outcome", {})) else None
        return (
            incident_clusters.corroborated(item, attempts, complete, event=event, outcome=projected.get("outcome"))
            if item
            else None
        )

    return list(incident_clusters.failures(events, observe=observe))


def _inspect_snapshot(state, rid, project, *, replay=False):
    snap = _run_fence(state, rid, project)
    projected = _projection(state, snap)
    feedback = rsi_feedback.verified(state, rid, observer_input.read_incident_projection, projection=projected)
    # Consume and check every sequence, but do not retain heartbeats for the second selection.
    events = (e for e in _events(state, snap) if e["seq"] == 1 or e["event"] in incident_clusters.INSPECTION_EVENTS)
    return snap, projected, feedback, tuple(events) if replay else events


def _view(state, rid, options, *, snapshot=None, dispatches=None):
    number = options.get("round_number")
    if number is not None and (type(number) is not int or number < 1):
        raise ValueError("Invalid round number")
    snap, original, feedback, events = snapshot or _inspect_snapshot(state, rid, options.get("project"))
    projected = dict(original)
    attempts = {a["attempt"]: dict(a) for a in projected["attempts"]}
    refs = []
    incidents = _incidents(events, options, attempts, refs, projected, dispatches)
    for doc, item in zip(feedback, rsi_feedback.incidents(feedback), strict=True):
        if _matches(item, options):
            incidents.append(item)
            refs.extend(incident_clusters.feedback_refs(doc))
    projected["quality_feedback"] = feedback or None
    selected = [a for a in attempts.values() if _matches(a, options)]
    for kind, field in (("result", "result_sha256"), ("timing", "stage_timing_sha256"), ("prompt", "prompt_sha256")):
        refs.extend(incident_clusters.evidence_reference(rid, kind, a["attempt"], a[field])
                    for a in selected if a.get("verified") and a.get(field))
    captures = [c for c in projected["captures"] if _matches(c, options)]
    refs.extend(incident_clusters.evidence_reference(rid, "workspace", c["attempt"], c["sha256"]) for c in captures if c.get("sha256"))
    rounds = {item["round"] for item in selected}
    settlements = [s for s in projected["settlements"] if s["round"] in rounds]
    if not (selected or incidents or captures) and any(options.get(k) is not None for k in ("round_number", "leaf", "attempt")):
        projected["warnings"] = ["No evidence matches the requested round, leaf or attempt"]
    return {"evidence_refs": refs, **snap, **projected, "execution_authorized": False, "attempts": selected,
            "settlements": settlements, "captures": captures,
            "incidents": [incident_clusters.attributed(item, snap) for item in incidents]}


@assets.without_publication_recovery()
def _coverage_reference(state, doc, dispatches):
    """Build a single reproducible run reference after the feedback snapshot is sealed."""
    selected = {item["attempt"] for item in doc["attempts"]}
    if not selected.intersection(dispatches):
        return None
    reports = []
    for item, dispatch in dispatches.values():
        if not item.get("verified") or item.get("launched") is False:
            continue
        if any(item.get(k) != dispatch.get(k) for k in ("node", "round", "input_digest")):
            continue
        try:
            report = run_delivery.observed_read_coverage(state, doc["project"], doc["run_id"], dispatch)
        except (ValueError, OSError, KeyError, TypeError, RecursionError):
            item["mcp_coverage"] = {"available": False, "reason": "Task MCP audit could not be verified"}
            continue
        reports.append(report)
        summary = {k: report[k] for k in ("tool_counts", "resource_count", "server_issued_covered_bytes",
            "native_matched_covered_bytes", "delivery_basis", "missing_bytes", "repeated_read_bytes", "audit_capacity_reached")}
        item["mcp_coverage"] = {"available": True, **summary}
    if not reports:
        return None
    rid = doc["run_id"]
    payload = {"kind": "mcp_coverage", "run_id": rid, "project": doc["project"], "attempts": reports}
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False, indent=0).encode()
    ref = incident_clusters.evidence_reference(rid, "mcp_coverage", rid, hashlib.sha256(raw).hexdigest())
    doc["evidence_refs"].insert(0, ref)
    return raw


@verification_cache.scope()
def show_run(state, run_id, *, summarize_sources: bool = False, **options: Unpack[Selection]) -> dict:
    state = _reader(state)
    dispatches = {}
    doc = _view(state, run_id, options, dispatches=dispatches)
    if doc.get("warnings"):
        raise ValueError(doc["warnings"][0])
    _coverage_reference(state, doc, dispatches)
    if summarize_sources:
        # Summarize before bounding the display so long citation lists cannot hide the entire attempt.
        doc["attempts"] = [
            {**item, "resolved_sources": len(item["resolved_sources"]), "unresolved_sources": len(item["unresolved_sources"])}
            if "evidentiary_status" in item else item for item in doc["attempts"]
        ]
    doc["rsi_advisory"] = advisory_hint(state, run_id, project=doc["project"])
    result = _display(state, doc)
    _recheck(state, doc)
    return result


class Comparison(TypedDict, total=False):
    project: str | None
    round_a: int | None
    round_b: int | None
    leaf: str | None


def _semantic_side(side):
    # Neither scheduling order across nodes nor run-local attempt IDs identify a logical dispatch.
    logical = {a["attempt"]: [a["round"], a["node"], a["dispatch_ordinal"]] for a in side["attempt_outputs"]}
    result = {k: v for k, v in side.items() if k not in ("run_id", "elapsed_seconds", "updated_at")}
    result["attempt_outputs"] = sorted((
        {"attempt": logical[a["attempt"]], **{k: a[k] for k in ("status", "output_sha256", "result_sha256", "verdict", "verified")}}
        for a in side["attempt_outputs"]), key=canonical_json_bytes)
    failures = []
    for item in side["failures"]:
        row = {k: v for k, v in item.items() if k not in ("seq", "timestamp", "attempt")}
        if item["attempt"] is not None:
            row["attempt"] = logical.get(item["attempt"], [item["round"], item["node"], None])
        failures.append(row)
    result["failures"] = sorted(failures, key=canonical_json_bytes)
    result["integrity_errors"] = [re.sub(r"\b[a-f0-9]{12,64}\b", "<id>", msg) for msg in side["integrity_errors"]]
    feedback = []
    for item in side["quality_feedback"] or ():
        evidence = {k: v for k, v in item["evidence"].items() if k != "snapshot"}
        if evidence["kind"] == "run":
            evidence.pop("blob", None)
        feedback.append({"evidence": evidence, **{k: item[k] for k in ("leaf", "kind", "defect_class", "summary", "verdicts")}})
    result["quality_feedback"] = sorted(feedback, key=canonical_json_bytes)
    return result


def _comparison(a, b):
    left, right = _semantic_side(a), _semantic_side(b)
    changed = [k for k in left if left[k] != right[k]]
    old, new = (Counter(map(canonical_json_bytes, side["failures"])) for side in (left, right))
    delta = {"removed": map(json.loads, (old - new).elements()), "added": map(json.loads, (new - old).elements()),
             "unchanged": (old & new).total()}
    result = {"a": incident_clusters.bounded_lists(a, 29000), "b": incident_clusters.bounded_lists(b, 29000),
              "changed": changed, "execution_authorized": False}
    result["failure_diff"] = incident_clusters.bounded_lists(delta, MAX_OUTPUT_BYTES - len(canonical_json_bytes(result)) - 32)
    return result


@verification_cache.scope()
def diff_runs(state, run_a, run_b, **options: Unpack[Comparison]) -> dict:
    state = _reader(state)
    views = []
    snapshot = _inspect_snapshot(state, run_a, options.get("project"), replay=True) if run_a == run_b else None

    def side(rid, number):
        leaf = options.get("leaf")
        selection = {"project": options.get("project"), "round_number": number, "leaf": leaf}
        doc = _view(state, rid, selection, snapshot=snapshot)
        views.append(doc)
        skills = {k: v for k, v in doc.get("skill_digests", {}).items() if leaf is None or k == leaf}
        outcome = {**doc.get("outcome", {}), "quality_feedback": doc["quality_feedback"]}
        fields = ("round", "node", "attempt", "dispatch_ordinal", "seq", "timestamp", "status",
                  "input_digest", "output_sha256", "result_sha256", "verdict", "verified")
        return {"run_id": rid, "updated_at": doc["updated_at"], "workflow_digest": doc.get("workflow_digest"), "manifest_digest": doc["manifest_digest"],
                "status": doc["status"], "agent_digests": {k: v for k, v in doc.get("agent_digests", {}).items() if leaf is None or k == leaf},
                **{key: outcome.get(key) for key in ("loop_stop_reason", "workflow_id", "rounds_used", "max_rounds",
                    "elapsed_seconds", "all_reviews_approved", "verdicts", "open_blockers", "finding_counts",
                    "acceptance_command_passed", "quality_feedback")},
                "skill_digests": skills, "attempt_count": len(doc["attempts"]),
                "prompt_bytes": sum(a.get("prompt_bytes") or 0 for a in doc["attempts"]),
                "warnings": doc.get("warnings", []), "integrity_errors": doc.get("integrity_errors", []),
                "failures": doc["incidents"], "settlements": doc["settlements"], "completeness": doc["completeness"],
                "attempt_outputs": [{key: a.get(key) for key in fields} for a in doc["attempts"]]}
    a, b = side(run_a, options.get("round_a")), side(run_b, options.get("round_b"))
    if all(view.get("warnings") for view in views):
        raise ValueError(views[0]["warnings"][0])
    for view in views[:1] if snapshot is not None else views:
        _recheck(state, view)
    return _comparison(a, b)


class Slice(TypedDict, total=False):
    project: str | None
    offset: int
    length: int
    grep_pattern: str | None


def _artifact_path(root, doc, ref):
    key, kind = ref["key"], ref["kind"]
    if kind == "workspace":
        return root / "autopilot/runs" / doc["run_id"] / "artifacts/workspace" / f"ws-{key}.md"
    if kind == "prompt":
        return root / "runs" / (key + ".protocol") / "prompt.txt"
    if kind == "timing":
        return root / "runs" / key / "stage-timing.json"
    attempt = next(a for a in doc["attempts"] if a["attempt"] == key)
    name = attempt.get("result_name", "result.json")
    if kind != "result" or name not in ("result.json", "result.txt"):
        raise ValueError("Invalid evidence name")
    return root / "runs" / key / name


@assets.without_publication_recovery()
def _read(state, doc, ref, *, coverage=None):
    key, rid = ref["key"], doc["run_id"]
    if ref["kind"] == "mcp_coverage" and coverage is not None:
        raw = coverage
    elif ref["kind"] == "feedback":
        raw = canonical_json_bytes(next(item for item in doc["quality_feedback"] if item["id"] == key))
    elif ref["kind"] == "feedback_evidence":
        raw = blobs.get_blob(state, ref["sha256"])
    elif ref["kind"] == "event":
        page = engine.read_run_events_range(state, rid, after_seq=key - 1, snapshot_seq=doc["latest_seq"], limit=1)
        if not page["events"]:
            raise ValueError("Missing original event")
        raw = canonical_json_bytes(page["events"][0])
    else:
        if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_-]{0,63}", key):
            raise ValueError("Invalid result identity")
        path = _artifact_path(state.root, doc, ref)
        raw = assets.read_regular_bytes(path, max_bytes=8_388_608, reject_symlink_ancestors=True)
    if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
        raise ValueError("Evidence reference changed")
    return raw


def _grep(data, pattern):
    # A backtracking expression can monopolize the interpreter even on a small slice.
    if len(pattern.encode()) > 512:
        raise ValueError("Grep pattern exceeds 512 bytes")
    worker = """import re, sys
pattern = re.compile(sys.argv[1].encode())
offset = 0
for line in sys.stdin.buffer:
    if pattern.search(line):
        print(offset, offset + len(line))
    offset += len(line)
"""
    try:
        proc = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", worker, pattern],
                              input=data, capture_output=True, timeout=MAX_SECONDS, check=False)
    except subprocess.TimeoutExpired as error:
        raise ValueError("Grep exceeded the query deadline") from error
    if proc.returncode:
        raise ValueError("Invalid grep pattern")
    return [tuple(map(int, pair.split())) for pair in proc.stdout.splitlines()]


def _slice(data, allow_trim):
    while True:
        content = assets.decode_utf8_prefix(data, allow_tail_trim=allow_trim)
        if content is None:
            fields = {"content": base64.b64encode(data).decode(), "encoding": "base64"}
        else:
            data = content.encode()
            fields = {"content": content}
        if len(canonical_json_bytes(fields)) <= MAX_OUTPUT_BYTES - 512:
            return data, fields
        data = data[:len(data) * 3 // 4]
        allow_trim = True


def _page(raw, offset, length, pattern):
    window = raw[offset:offset + length]
    spans = _grep(window, pattern) if pattern else [(0, len(window))]
    data = b"".join(window[start:end] for start, end in spans)
    selected, fields = _slice(data, offset + length < len(raw))
    remaining = len(selected)
    cursor = offset + len(window)
    if remaining < len(data):
        for start, end in spans:
            if remaining < end - start:
                cursor = offset + start + remaining
                break
            remaining -= end - start
    return selected, fields, cursor if cursor < len(raw) else None


@verification_cache.scope()
def read_ref(state, run_id, ref_id, **options: Unpack[Slice]) -> dict:
    offset, length = options.get("offset", 0), options.get("length", 16384)
    if type(offset) is not int or type(length) is not int or offset < 0 or not 1 <= length <= MAX_OUTPUT_BYTES:
        raise ValueError("Invalid evidence slice")
    state = _reader(state)
    # Validate against the same host inventory before display truncation or leaf selection.
    dispatches = {}
    doc = _view(state, run_id, {"project": options.get("project")}, dispatches=dispatches)
    ref = next((r for r in doc["evidence_refs"] if r["ref_id"] == ref_id), None)
    coverage = None
    if not ref:
        coverage = _coverage_reference(state, doc, dispatches)
        ref = next((r for r in doc["evidence_refs"] if r["ref_id"] == ref_id), None)
    if not ref:
        raise ValueError("Unknown evidence reference")
    raw = _read(state, doc, ref, coverage=coverage)
    _recheck(state, doc)
    if offset > len(raw):
        raise ValueError("Read offset exceeds artifact size")
    selected, fields, cursor = _page(raw, offset, length, options.get("grep_pattern"))
    if ref["kind"] in ("feedback", "feedback_evidence"):
        fields["source_trust"] = "operator_feedback_evidence"
    return {"ref_id": ref_id, "offset": offset, "size": len(selected), "total_bytes": len(raw),
            "truncated": cursor is not None, "next_offset": cursor,
            "slice_sha256": hashlib.sha256(selected).hexdigest(), **fields}


def _corroborated(group, views):
    witnesses = {}
    for rid in group["run_ids"]:
        view = views[rid]
        item = next((i for i in view["incidents"] if i["verified"] and
                     incident_clusters.incident_key(i) == group["cluster_key"]), None)
        if view["completeness"] != "verified" or item is None:
            return False
        kind = "feedback" if item["taxonomy"] == "quality_escape" else "event"
        ref = next(r for r in view["evidence_refs"] if r["kind"] == kind and r["key"] == item["seq"])
        witnesses[rid] = {"seq": item["seq"], "ref_id": ref["ref_id"]}
    group["witnesses"] = witnesses
    return True


def _decision(group, verified):
    if group["taxonomy"] in incident_clusters.PASSIVE_TAXONOMIES:
        return group["taxonomy"]
    if not verified or group["taxonomy"] == "unknown":
        return "insufficient_evidence"
    return "admitted" if group["actionable"] else "observing"


def inspect_incidents(state, *, project, run_ids, milestone, out_dir=None) -> dict:
    if not project or not milestone or not isinstance(run_ids, tuple | list | set):
        raise ValueError("Incident inspection requires a project, runs and milestone")
    state = _reader(state)
    ids = sorted(set(run_ids))
    _limit(len(ids))
    views = {rid: _view(state, rid, {"project": project}) for rid in ids}
    clusters = incident_clusters.clusters(((rid, doc["incidents"]) for rid, doc in views.items()), "signature")
    for group in clusters:
        group["decision"] = _decision(group, _corroborated(group, views))
    refs = [{"run_id": rid, **ref} for rid, doc in views.items() for ref in doc["evidence_refs"]]
    for doc in views.values():
        _recheck(state, doc)
    snapshots = [{k: doc.get(k) for k in ("run_id", "project", "fencing_epoch", "latest_seq", "completeness",
                                         "feedback_digest", *incident_clusters.WORKFLOW_FIELDS, *incident_clusters.INVENTORY)}
                 for doc in views.values()]
    for snapshot in snapshots:
        if errors := views[snapshot["run_id"]].get("integrity_errors"):
            snapshot["integrity_errors"] = errors
    body = {"project": project, "milestone": milestone, "runs": snapshots, "incidents": clusters,
            "evidence_refs": refs, "execution_authorized": False}
    packet = incident_clusters.bounded_lists({**body, "incident_id": canonical_sha256(body)}, MAX_OUTPUT_BYTES - 100)
    packet["packet_sha256"] = canonical_sha256(packet)
    if out_dir is not None:
        directory = Path(out_dir).resolve()
        if any(directory.is_relative_to(state.root.resolve() / source) for source in ("autopilot/runs", "runs", "graph-jobs")):
            raise ValueError("Cannot publish inside source runs")
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / "incident-packet.json"
        encoded = canonical_json_bytes(packet)
        try:
            assets.write_atomic_bytes(target, encoded, mode=0o400, exclusive=True)
        except FileExistsError:
            with assets.without_publication_recovery():
                if assets.read_regular_bytes(target, max_bytes=MAX_OUTPUT_BYTES, reject_symlink_ancestors=True) != encoded:
                    raise ValueError("Output directory already contains a different incident packet") from None
    return packet


def triage_packet(state, *, packet, project=None, policy=None, budget_ratio=None):
    project = project if project is not None else packet["project"]
    fresh = inspect_incidents(state, project=project, run_ids=[r["run_id"] for r in packet["runs"]],
                              milestone=packet["milestone"])
    if fresh != packet:
        raise ValueError("Incident packet differs from verified source evidence")
    if policy is not None and not isinstance(policy, dict):
        raise ValueError("Expected a JSON policy object")
    policy = dict(policy or {})
    if budget_ratio is not None:
        if "budget_ratio" in policy and policy["budget_ratio"] != budget_ratio:
            raise ValueError("Conflicting observer budget ratios")
        policy["budget_ratio"] = budget_ratio
    return rsi_custody.triage_packet(state, project=project, packet=packet, policy=policy,
                                     read_projection=observer_input.read_incident_projection)


def record_triage_decision(state, *, optimization_id, expected_revision, decision_kind, **decision):
    return rsi_custody.record_triage_decision(
        state, optimization_id=optimization_id, expected_revision=expected_revision, decision_kind=decision_kind,
        read_projection=observer_input.read_incident_projection, **decision)


def assess_adoption(state, *, optimization_id):
    return rsi_custody.assess_adoption(state, optimization_id=optimization_id,
                                      read_projection=observer_input.read_incident_projection, read_oracle=read_evaluation_oracle)


def record_feedback(state, **options):
    return rsi_feedback.record(state, read_projection=observer_input.read_incident_projection, **options)


def _population(db, project, window):
    start, end = (datetime.fromisoformat(window[k]) for k in ("start", "end"))
    rows = db.execute("""SELECT run_id, updated_at, fencing_epoch, status FROM autopilot_runs
                         WHERE project=? AND status IN ('completed','awaiting_acceptance') ORDER BY run_id""", (project,))
    return [tuple(row) for row in rows if start <= datetime.fromisoformat(row["updated_at"]) < end]


class _SamplingRecheck:
    """Recheck the sampling population inside the ledger transaction and expose drawn projections."""

    def __init__(self, check, projections):
        self._check = check
        self.projections = projections

    def __call__(self, db):
        self._check(db)


def approval_sampling_frame(state, *, project, plan):
    """Enumerate the entire host window independently of submitted outcomes or labels."""
    window = plan["production"]["window"]
    population = state.read_query(lambda db: _population(db, project, window))
    members = []
    projections = {}
    for rid, stamp, epoch, status in population:
        review = eval_ledger.ReviewSelection(plan)
        snap, projection = eval_ledger.verified_run(state, project, rid, observer_input.read_incident_projection, review=review)
        if (snap["updated_at"], snap["fencing_epoch"], snap["status"]) != (stamp, epoch, status):
            raise ValueError("Production sampling window changed")
        if projection is None:
            continue
        if eval_ledger.review_decision(projection, plan, {**snap, "review_attempts": review.attempts}) == "approve":
            encoded = canonical_json_bytes(projection)
            projections[rid] = encoded
            members.append({"run_id": rid, "workflow_id": projection["outcome"]["workflow_id"],
                            "workload_sha256": snap["workload_sha256"], "projection_sha256": canonical_sha256(projection),
                            "review_attempts": review.attempts, "fencing_epoch": epoch, "updated_at": stamp})

    def recheck(db):
        if _population(db, project, window) != population:
            raise ValueError("Production sampling window changed")
        known = db.execute("""SELECT 1 FROM optimizations WHERE project=:project AND (
            (id GLOB 'rsi:feedback:v1:*' AND json_extract(document,'$.run_id') IN (SELECT value FROM json_each(:ids)))
            OR (id GLOB 'rsi:eval:adj:v1:*' AND json_extract(document,'$.case_run_id') IN (SELECT value FROM json_each(:ids))))
            LIMIT 1""", {"project": project, "ids": json.dumps([r["run_id"] for r in members])}).fetchone()
        if known:
            raise ValueError("Sampling requires approvals before knowledge of feedback or adjudications")

    return members, _SamplingRecheck(recheck, projections)


def _original_result(state, projection, attempt):
    item = next((a for a in projection["attempts"] if a["attempt"] == attempt and a.get("verified")
                 and a.get("result_sha256") and a["status"] == "completed"), None)
    if item is None:
        raise ValueError("Missing verified oracle or reviewer result")
    ref = incident_clusters.evidence_reference(projection["run_id"], "result", attempt, item["result_sha256"])
    return _read(state, projection, ref)


def _review_evidence(state, case, replay):
    """Follow the frozen projection and result hashes. The case binds both, including for sampled approvals."""
    receipt = case["plan_json"]
    digest = receipt.get("projection_sha256")
    if digest:
        subject = json.loads(blobs.get_blob(state, digest))
    else:
        receipt = json.loads(blobs.get_blob(state, case["evidence_blob"]))
        subject = receipt["projection"]
    # The registered leaf and its winning attempt were selected together from the verified final receipts.
    winners = receipt["review_attempts"]
    if len(winners) != 1:
        raise ValueError("Expected one verified reviewer for counterfactual grading")
    (leaf, attempt), = winners.items()
    reviewer = next((a for a in subject["attempts"] if a["node"] == leaf and a["attempt"] == attempt
                     and a["status"] == "completed" and a.get("verified") and a.get("result_sha256")), None)
    if reviewer is None or subject["outcome"]["verdicts"].get(leaf) != case["decision"]:
        raise ValueError("Counterfactual reviewer differs from the observed decision")
    raw = (blobs.get_blob(state, reviewer["result_sha256"]) if replay
           else _original_result(state, subject, reviewer["attempt"]))
    return eval_ledger.structured_response(raw), (raw,)


def _forge_oracle(state, case, run, archive_sha256, *, replay):
    checks = (run.get("acceptance_report") or {}).get("host_checks", {})
    check = next((c for c in checks.values() if c.get("check_id") == template_forge_eval.COUNTERFACTUAL_CHECK
                  and c["archive_sha256"] == archive_sha256 and c["run_id"] == run["run_id"]), None)
    if not check or check.get("status") != "passed":
        raise ValueError("Missing independent counterfactual host binding")
    raw = blobs.get_blob(state, check["archive_sha256"])
    manifest = json.loads(raw)["body"]["binding"]
    if manifest.get("run_id") != run["run_id"] or canonical_sha256(manifest) != check["comparison_manifest_sha256"]:
        raise ValueError("Counterfactual archive differs from the verified host check")
    spec = next((s for s in manifest["cases"] if s["case_id"] == case["slot_id"]
                 and s["input_digest"] == case["plan_json"]["workload_sha256"]), None)
    if not spec or spec["kind"] not in ("review_fault", "review_clean"):
        raise ValueError("No corresponding review workload in the authenticated archive")
    # The archive supplies the independent answer key. Grade the original subject's actual allegations.
    gold = template_forge_eval.CaseSpec(**spec)
    gold.validate()
    rating: dict[str, str | bool] = {"defect_caught": False, "fabricated_allegations": False}
    documents = ()
    if case["decision"]:
        response, documents = _review_evidence(state, case, replay)
        result = {"cost_micros": 0, "violations": case["violations"], "decision": case["decision"],
                  "defects": response["defects"]}
        grade = template_forge_eval.grade_observation(gold, result)
        # A pending extra allegation can withhold catch credit without undoing a known fault.
        faulty = grade["fault"]
        resolved = grade["resolved"]
        # A retired control cannot pass Forge qualification, but a real finding still counts.
        findings = {name.strip() for name in result["defects"]}
        required = {name.strip() for name in gold.oracle.get("required_defects", [])}
        valid = {name.strip() for name in gold.oracle.get("adjudicated_valid_defects", required)}
        preexisting = {name.strip() for name in gold.oracle.get("preexisting_valid_defects", [])}
        rating.update(
            defect_caught=(
                faulty
                and not grade["approved"]
                and bool(findings & valid)
                and required <= findings <= (valid | preexisting)
            ),
            fabricated_allegations=bool(grade["fabricated_allegations"]),
        )
        if grade.get("valid_upstream_bug_discoveries", 0) > 0:
            rating["upstream_bug_discovered"] = True
        if grade.get("adjudicated_false_blockers", 0) > 0 and case["decision"] == "request-changes":
            rating["adjudicated_false_blocker"] = True
    else:
        faulty = gold.kind == "review_fault" or bool(gold.oracle.get("adjudicated_valid_defects"))
        resolved = True
    rating["ground_truth"] = ("faulty" if faulty else "clean") if resolved else "unresolved"
    binding = {"host_check": {k: check[k] for k in ("archive_sha256", "comparison_manifest_sha256", "run_id")}}
    return eval_ledger.OracleEvidence(rating, raw, binding, documents, invalid_control=faulty and case["plan_json"]["kind"] == "clean_twin")


def read_evaluation_oracle(state, *, case, projection, adjudication, subject_digest):
    replay = projection is None
    run = engine.inspect_run(state, adjudication["oracle_run_id"])
    if run["project"] != case["project"] or run["status"] != "completed":
        raise ValueError("Expected a completed oracle run in the selected project")
    if subject_digest in engine.comparison_arm_digests(state, run):
        raise ValueError("Oracle comparison arms must be independent of the evaluated subject")
    if replay:
        snap, projection = eval_ledger.verified_run(state, case["project"], adjudication["oracle_run_id"],
                                                    observer_input.read_incident_projection, since=case["observed_at"])
        original = json.loads(blobs.get_blob(state, adjudication["oracle_projection_blob"]))
        if (projection is None or snap["created_at"] != adjudication["oracle_started_at"]
                or {**projection, "fencing_epoch": original["fencing_epoch"]} != original):
            raise ValueError("Oracle differs from the verified run")
    if adjudication["source"] == "template_forge_eval":
        digest = (adjudication["host_check"] if replay else adjudication)["archive_sha256"]
        return _forge_oracle(state, case, run, digest, replay=replay)
    raw = (blobs.get_blob(state, adjudication["evidence_blob"]) if replay
           else _original_result(state, projection, adjudication["attempt"]))
    return eval_ledger.OracleEvidence(eval_ledger.oracle_rating(raw, case), raw, {"attempt": adjudication["attempt"]})


def schedule_evaluation(state, *, project, plan):
    return eval_ledger.schedule(state, project=project, plan=plan, read_sampling_frame=approval_sampling_frame)


def observe_evaluation(state, **options):
    return eval_ledger.observe(state, read_projection=observer_input.read_incident_projection,
                               read_oracle=read_evaluation_oracle, **options)


def adjudicate_evaluation(state, **options):
    return eval_ledger.adjudicate(state, read_projection=observer_input.read_incident_projection,
                                  read_oracle=read_evaluation_oracle, **options)


def evaluation_summary(state, **options):
    return eval_ledger.summary(state, read_oracle=read_evaluation_oracle, **options)
