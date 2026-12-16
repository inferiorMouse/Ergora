"""Shared experiment failure signatures, sealed event references and downstream exposure counts."""

import json
import re
from collections.abc import Iterator
from datetime import datetime
from time import monotonic

from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_ROWS, MAX_SECONDS
from ergora.storage.state import State

_FAILURES = ("leaf_failed", "run_failed", "reconciliation_required", "guard_rejected", "transport_retry", "run_expired")
_SEVERITY = ("unknown", "guard_worked", "infra_external", "behavioral", "budget_exhausted",
             "infra_agent_caused", "infra_host_defect")
_RULES = (
    ("guard_worked", r"guard worked|blind.*(?:isolat|reject|deni|forbidden)|guard.*(?:deni|reject)|expected denial"),
    ("infra_external", r"infra external|gateway|(?:http|remote)\D*5\d\d|\bdns\b|network (?:outage|unreachable)|connection reset|quota exhausted"),
    ("infra_host_defect", r"infra host defect|sqlite|traceback|runtimeerror|typeerror|keyerror|(?:host|runtime|storage|receipt).*(?:error|exception|defect|mismatch|corrupt|failed)|identical input|native process cleanup"),
    ("infra_agent_caused", r"infra agent caused|agent caused|invalid (?:trial feedback|external wait|tool)|malformed (?:call|tool)|without a verified.*read receipt|incomplete.*(?:read|resource).*coverage|missing.*read receipt"),
    ("budget_exhausted", r"budget[_ ]exhausted|wall[_ ]seconds.*(?:budget|timeout)|insufficient[_ ]leaf[_ ]headroom|budget\.wall[_ ]seconds"),
    ("behavioral", r"behavioral|invalid (?:response|output|json|review|structured agent result)|review.*reject|request changes|stagnat|format violation|schema violation|malformed (?:response|json)"),
)


def bounded_lists(doc, max_bytes=MAX_OUTPUT_BYTES):
    """Keep complete rows. Mark omitted evidence explicitly, including oversized nested records."""
    lists = {k: v for k, v in doc.items() if isinstance(v, list | Iterator)}
    result = {**doc, **{k: [] for k in lists}}
    budget, count = max_bytes - 256 - len(canonical_json_bytes(result)), 0
    for key, rows in lists.items():
        for row in rows:
            size = len(canonical_json_bytes(row)) + 1
            if count >= MAX_ROWS or size > budget:
                result["truncated"] = True
                break
            result[key].append(row)
            budget -= size
            count += 1
    if len(canonical_json_bytes(result)) >= max_bytes:
        raise ValueError("Evidence exceeds 64 KiB. Narrow the selection.")
    return result


def failure(event, seen, inputs):
    d = event["details"]
    aid, node = d.get("agent_run_id"), d.get("node")
    if event["event"] == "leaf_dispatched":
        inputs[aid] = d.get("input_digest")
    if event["event"] not in _FAILURES:
        return None
    kind = d.get("failure_kind") or event["event"]
    text = str(d.get("error") or d.get("reason") or d.get("message") or d.get("summary") or kind)[:1024]
    signature = re.sub(r"\b[0-9a-f]{12,64}\b|\s+", " ", str(d.get("signature") or text)[:1024].casefold()).strip()
    reason = re.sub("[-_]", " ", f"{kind} {signature} {text}".lower())
    taxonomy = next((tag for tag, pattern in _RULES if re.search(pattern, reason)), "unknown")
    digest = d.get("input_digest") or inputs.get(aid)
    key = (node, digest, signature)
    if digest and aid and key in seen and seen[key] != aid and taxonomy not in {"guard_worked", "infra_external"}:
        taxonomy = "infra_host_defect"
    seen[key] = aid
    return {"seq": event["seq"], "round": d.get("round"), "node": node, "attempt": aid,
            "failure_kind": kind, "signature": signature, "taxonomy": taxonomy}


def failures(stream):
    seen, inputs = {}, {}
    for event in stream:
        if item := failure(event, seen, inputs):
            yield item


def _coalesced(stream, group_by):
    """Keep the first event at the highest severity for each value in this run."""
    winners = {}
    for item in stream:
        value = item[group_by]
        prior = winners.get(value)
        if prior is None or _SEVERITY.index(item["taxonomy"]) > _SEVERITY.index(prior["taxonomy"]):
            winners[value] = item
    return winners


def _actionable(tag, count):
    return tag == "infra_host_defect" or (count >= 2 and tag in {"behavioral", "infra_agent_caused", "budget_exhausted"})


def clusters(events, group_by):
    if group_by not in {"signature", "failure_kind", "node"}:
        raise ValueError("Invalid failure grouping")
    groups = {}
    for rid, stream in events:
        for value, item in _coalesced(stream, group_by).items():
            tag = item["taxonomy"]
            key = canonical_sha256([tag, group_by, value])
            group = groups.setdefault(key, {"cluster_key": key, "taxonomy": tag, group_by: value, "run_ids": []})
            if rid not in group["run_ids"]:
                group["run_ids"].append(rid)
            count = group["distinct_runs"] = len(group["run_ids"])
            group["actionable"] = _actionable(tag, count)
    return list(groups.values())


def _timed_events(rows, deadline):
    for row in rows:
        if monotonic() >= deadline:
            raise TimeoutError("Advisory budget exhausted")
        yield json.loads(row[0])


def indexed(db, ids, deadline):
    kinds = (*_FAILURES, "leaf_dispatched")
    slots = ",".join("?" for _ in kinds)
    # Sort matches only. ORDER BY seq would favor a scan of all heartbeats over the event-kind index.
    for rid in ids:
        rows = db.execute(f"SELECT document FROM autopilot_events WHERE run_id=? AND event IN ({slots}) ORDER BY +seq", (rid, *kinds))
        yield rid, failures(_timed_events(rows, deadline))


def _read_failure(db, packet, group, run, deadline):
    rid = run["run_id"]
    row = db.execute("""SELECT fencing_epoch, (SELECT max(seq) FROM autopilot_events WHERE run_id=?)
        FROM autopilot_runs WHERE project=? AND run_id=?""", (rid, packet["project"], rid)).fetchone()
    if not row or tuple(row) != (run["fencing_epoch"], run["latest_seq"]) or run["completeness"] != "verified":
        raise ValueError("Incident snapshot changed")
    _, stream = next(indexed(db, [rid], deadline))
    failure = _coalesced(stream, "signature").get(group["signature"])
    if not failure or failure["taxonomy"] != group["taxonomy"]:
        raise ValueError("Failure absent from original events")
    seq = failure["seq"]
    raw = db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND seq=?", (rid, seq)).fetchone()[0]
    return canonical_sha256([rid, "event", seq, canonical_sha256(json.loads(raw))])


def verify_triage_evidence(state, packet, cluster_key):
    """Recheck admission and read raw evidence in one short, read-only snapshot."""
    group = next((g for g in packet["incidents"] if g["cluster_key"] == cluster_key), None)
    if not group or group["decision"] != "admitted" or not group["actionable"]:
        raise ValueError("Proposal requires an admitted incident")
    count = len(set(group["run_ids"]))
    if (cluster_key != canonical_sha256([group["taxonomy"], "signature", group["signature"]])
            or count != len(group["run_ids"]) or count != group["distinct_runs"] or not _actionable(group["taxonomy"], count)):
        raise ValueError("Invalid incident cluster")
    snapshots = {item["run_id"]: item for item in packet["runs"]}
    refs = {item["ref_id"] for item in packet["evidence_refs"]}
    deadline = monotonic() + MAX_SECONDS

    def query(db):
        db.execute("BEGIN")
        return [_read_failure(db, packet, group, snapshots[rid], deadline) for rid in group["run_ids"]]

    evidence = State(state.root, read_only=True).read_query(query)
    if not evidence or not refs.issuperset(evidence):
        raise ValueError("Missing sealed event references")
    return evidence


def _in_scope(db, rid, run, scope):
    workflow = run.get("workflow") or {}
    if scope.get("workflow") and scope["workflow"] not in (workflow.get("id"), workflow.get("preset")):
        return False
    return not scope.get("node") or db.execute("""SELECT 1 FROM autopilot_events WHERE run_id=?
            AND event='leaf_dispatched' AND json_extract(document,'$.details.node')=? LIMIT 1""",
            (rid, scope["node"])).fetchone() is not None


def _active_digest(run):
    extra = run.get("config", {}).get("inputs", {}).get("extra") or {}
    return run.get("selected_digest") or extra.get("selected_digest")


def _exposed(run, doc, projection):
    active = _active_digest(run)
    if active is not None:
        return active == doc["selected_digest"]
    skills = (v for row in projection.get("skill_digests", {}).values() for v in row.values())
    return doc["selected_digest"] in (projection.get("workflow_digest"), run.get("manifest_digest"), *skills)


def _outcome(db, rid, doc, deadline):
    node = doc["applicability_scope"].get("node")
    _, stream = next(indexed(db, [rid], deadline))
    return [item for item in stream if node is None or item["node"] == node]


def _projection(state, rid, run, doc, read_projection):
    if _active_digest(run) not in (None, doc["selected_digest"]):
        return None
    if not state.read_query(lambda db: _in_scope(db, rid, run, doc["applicability_scope"])):
        return None
    try:
        return read_projection(state, rid, project=doc["project"])
    except (ValueError, OSError, KeyError, TypeError, IndexError):
        return {"completeness": "incomplete"}


def _inventory(state, doc, after_runs):
    rows = state.read_query(lambda db: db.execute("""
        SELECT run_id, status, document, updated_at, fencing_epoch FROM autopilot_runs
        WHERE project=? AND status IN ('completed','failed') AND updated_at>?
        ORDER BY updated_at, run_id LIMIT ?""", (doc["project"], doc["adopted_at"], MAX_ROWS + 1)).fetchall())
    if len(rows) > MAX_ROWS:
        raise ValueError("Exposure window exceeds 1000 runs")
    for rid, status, data, stamp, epoch in rows:
        run = json.loads(data)
        if after_runs is not None and rid not in after_runs:
            continue
        if datetime.fromisoformat(run.get("created_at", stamp)) > datetime.fromisoformat(doc["adopted_at"]):
            yield rid, status, run, stamp, epoch


def adoption_metrics(state, doc, after_runs, read_projection):
    """Count only settled, candidate-bound exposures with at most one hit per run."""
    local = State(state.root, read_only=True)
    deadline = monotonic() + MAX_SECONDS
    outcomes = []
    completed = 0
    for snapshot in _inventory(local, doc, after_runs):
        if monotonic() >= deadline:
            raise TimeoutError("Exposure inspection timed out")
        rid, status, run, _, _ = snapshot
        projection = _projection(local, rid, run, doc, read_projection)
        if projection is None:
            continue

        def query(db, snapshot=snapshot, projection=projection):
            rid, _, run, stamp, epoch = snapshot
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM autopilot_runs WHERE run_id=? AND updated_at=? AND fencing_epoch=?",
                              (rid, stamp, epoch)).fetchone():
                raise ValueError("Run changed during exposure inspection")
            return _outcome(db, rid, doc, deadline) if _exposed(run, doc, projection) else None

        outcome = local.read_query(query)
        if outcome is not None:
            outcomes.append((rid, outcome))
            completed += status == "completed" and projection.get("completeness") == "verified"
    groups = clusters(outcomes, "signature")
    count = len(outcomes)
    hits = sum(g["distinct_runs"] for g in groups if g["cluster_key"] == doc["cluster_key"])
    new = {g["taxonomy"] for g in groups} - set(doc["failure_classes"])
    return {"eligible_exposures": count, "target_failure_rate": hits / count if count else None,
            "verified_completion_rate": completed / count if count else None, "new_failure_classes": sorted(new)}
