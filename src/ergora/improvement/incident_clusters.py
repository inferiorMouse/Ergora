"""Shared experiment failure signatures, sealed event references and downstream exposure counts."""

import json
import re
from collections.abc import Iterator
from datetime import datetime
from time import monotonic

from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.improvement import rsi_feedback
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_ROWS, MAX_SECONDS
from ergora.storage.state import State

_FAILURES = ("leaf_failed", "run_failed", "reconciliation_required", "guard_rejected", "transport_retry", "run_expired",
             "checkpoint_waiting", "budget_exhausted")
ATTEMPT_EVENTS = frozenset(("leaf_dispatched", "leaf_completed", "leaf_failed"))
INSPECTION_EVENTS = ATTEMPT_EVENTS.union(_FAILURES)
PASSIVE_TAXONOMIES = {"guard_worked", "infra_external"}
GROUPINGS = ("signature", "failure_kind", "node")
WORKFLOW_FIELDS = ("workflow_id", "workflow_version", "workflow_root_digest", "workflow_unattributed")
_BUDGET = {"budget_exhausted", "wall_timeout", "InsufficientHeadroom", "PromptCapacityError",
           "insufficient_leaf_headroom", "prompt_capacity_error"}
_SEVERITY = ("unknown", "guard_worked", "infra_external", "behavioral", "budget_exhausted",
             "infra_agent_caused", "quality_non_convergence", "quality_escape", "infra_host_defect")
_RULES = (
    ("infra_host_defect", r"infra host defect|sqlite|traceback|(?:runtime|type|key|value|attribute|assertion|index|os)error|(?:host|runtime|storage|receipt).*(?:error|exception|defect|mismatch|corrupt|failed)|identical input|native process cleanup"),
    ("budget_exhausted", r"budget exhausted|wall timeout|wall seconds.*(?:budget|timeout)|insufficient ?(?:leaf )?headroom|prompt ?capacity ?error|budget\.wall seconds"),
    ("guard_worked", r"guard worked|policy (?:deni|reject)|blind.*(?:isolat|reject|deni|forbidden)|guard.*(?:deni|reject)|expected denial"),
    ("infra_external", r"infra external|gateway|(?:http|remote)\D*5\d\d|\bdns\b|network (?:outage|unreachable)|connection reset|quota exhausted|provider quota|content policy|provider content policy|service unavailable"),
    ("infra_agent_caused", r"infra agent caused|agent caused|invalid (?:trial feedback|external wait|tool)|malformed (?:call|tool)|without a verified.*read receipt|incomplete.*(?:read|resource).*coverage|missing.*read receipt"),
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


def _structured(event, details):
    fields = (event, details.get("status"), details.get("failure_kind"), details.get("kind"), details.get("timeout_reason"))
    if details.get("subtree_cleanup_confirmed") is False or details.get("subtree_cleanup") == "unconfirmed":
        return "infra_host_defect"
    if any(value in _BUDGET for value in fields if isinstance(value, str)):
        return "budget_exhausted"
    if any(value in ("guard_rejected", "policy_denied", "isolation_denied") for value in fields):
        return "guard_worked"
    if any(
        value in (
            "provider_quota_exhausted",
            "provider_content_policy_rejected",
            "quota_exhausted",
            "network_outage",
            "provider_5xx",
        )
        for value in fields
    ):
        return "infra_external"
    if details.get("timeout_reason") == "inactivity":
        return "unknown"
    return next((tag for tag in reversed(_SEVERITY) if not tag.startswith("quality_") and tag in fields), None)


def _tightened(details):
    explicit = details.get("operator_timeout_seconds")
    default = details.get("default_timeout_seconds")
    return type(explicit) in (int, float) and type(default) in (int, float) and 0 < explicit < default


def _non_convergence(event):
    d = event["details"]
    reason = d.get("loop_stop_reason")
    rejected = d.get("rejected_reviewers") or []
    exhausted = reason in ("max_rounds", "recurring_stall") and rejected and d.get("all_reviews_approved") is False
    if d.get("has_revision_producer") is not True or not (exhausted or d.get("acceptance_command_passed") is False):
        return None
    signature = f"non_convergence:{d['workflow_id']}:{reason or 'acceptance_failed'}:{','.join(rejected) or 'acceptance_command'}"
    raw_tightened = d.get("operator_tightened")
    tightened = raw_tightened if type(raw_tightened) is bool else None
    return {"seq": event["seq"], "round": d["round"], "node": None, "attempt": None,
            "failure_kind": reason or "acceptance_failed", "signature": signature,
            "taxonomy": "quality_non_convergence", "operator_tightened": tightened}


def matches_outcome(event, outcome):
    d = event["details"]
    keys = ("workflow_id", "loop_stop_reason", "has_revision_producer", "max_rounds", "rejected_reviewers",
            "operator_tightened", "acceptance_command_passed")
    return (outcome.get("rounds_used") == d.get("round")
            and type(outcome.get("operator_tightened")) is bool
            and type(d.get("operator_tightened")) is bool
            and all(k in outcome and outcome[k] == d.get(k) for k in keys)
            and (outcome.get("all_reviews_approved") is None or outcome["all_reviews_approved"] == d["all_reviews_approved"]))


def _failure(event, seen, inputs):
    d = event["details"]
    aid, node, run = d.get("agent_run_id"), d.get("node"), event.get("run_id")
    name = event["event"]
    if name == "leaf_dispatched":
        inputs[run, aid] = d.get("input_digest")
    if name == "checkpoint_waiting" and d.get("kind") == "final_acceptance":
        return _non_convergence(event)
    if name not in _FAILURES or (
        name == "checkpoint_waiting"
        and d.get("kind") not in ("budget_exhausted", "provider_quota_exhausted", "provider_content_policy_rejected")
    ):
        return None
    if name == "transport_retry" and not any(d.get(k) for k in (
        "error", "reason", "message", "summary", "failure_kind", "kind", "signature", "timeout_reason",
    )):
        return None
    kind = d.get("failure_kind") or d.get("kind") or name
    text = str(d.get("error") or d.get("reason") or d.get("message") or d.get("summary") or kind)[:1024]
    stable = re.sub(r"\b[0-9a-f]{12,64}\b", "<id>", str(d.get("signature") or text)[:1024].casefold())
    signature = " ".join(stable.split())
    reason = re.sub("[-_]", " ", f"{kind} {signature} {text}".lower())
    taxonomy = _structured(name, d) or next((tag for tag, pattern in _RULES if re.search(pattern, reason)), "unknown")
    digest = d.get("input_digest") or inputs.get((run, aid))
    key = (run, node, digest, signature)
    if taxonomy not in PASSIVE_TAXONOMIES | {"budget_exhausted"} and digest and aid and seen.setdefault(key, aid) != aid:
        taxonomy = "infra_host_defect"
    return {"seq": event["seq"], "round": d.get("round"), "node": node, "attempt": aid,
            "failure_kind": kind, "signature": signature, "taxonomy": taxonomy,
            "operator_tightened": taxonomy == "budget_exhausted" and _tightened(d)}


def evidence_reference(rid, kind, key, digest):
    return {"ref_id": canonical_sha256([rid, kind, key, digest]), "kind": kind, "key": key, "sha256": digest}


def corroborated(item, attempts, complete, *, event=None, outcome=None):
    if item["attempt"] is None:
        details = event.get("details") if isinstance(event, dict) else None
        if (
            isinstance(event, dict)
            and event.get("event") == "checkpoint_waiting"
            and isinstance(details, dict)
            and details.get("kind") == "budget_exhausted"
            and details.get("node") is None
            and (details.get("reason") == "batch_wall_timeout" or details.get("phase") == "before")
        ):
            if (
                not isinstance(outcome, dict)
                or details.get("phase") != "before"
                or details.get("reason") != "batch_wall_timeout"
            ):
                return False
            pauses = outcome.get("batch_wall_timeouts") or ()
            return complete and any(
                isinstance(p, dict)
                and p.get("seq") == event.get("seq")
                and p.get("round") == details.get("round")
                and p.get("decision_id") == details.get("decision_id")
                and p.get("remaining_wall_seconds") == details.get("remaining_wall_seconds")
                for p in pauses
            )
        return complete
    attempt = attempts.get(item["attempt"], {})
    return (attempt.get("verified") is True and attempt.get("node") == item["node"]
            and attempt.get("status") != "completed")


def failures(stream, *, observe=None):
    """Reduce each node's retries once. Prefer corroborated witnesses at equal severity."""
    seen, inputs, winners, tightened = {}, {}, {}, set()
    for event in stream:
        item = _failure(event, seen, inputs)
        # An observer returns None to exclude the row, otherwise its corroboration verdict.
        verified = observe(event, item) if observe is not None else False
        if item is None or verified is None:
            continue
        complete = not event["details"].get("_truncated")
        if observe is not None:
            item = {**item, "verified": complete and verified}
        key = (event.get("run_id"), item["node"], item["signature"])
        if item["taxonomy"] == "budget_exhausted" and item["operator_tightened"]:
            tightened.add(key)
        priority = (_SEVERITY.index(item["taxonomy"]), complete and verified, complete)
        if key not in winners or priority > winners[key][0]:
            winners[key] = (priority, item)
    for key, (_, item) in winners.items():
        if item["taxonomy"] == "budget_exhausted":
            item["operator_tightened"] = key in tightened
        yield item


def _actionable(tag, count):
    return tag == "infra_host_defect" or (count >= 2 and tag in {"behavioral", "infra_agent_caused", "budget_exhausted", "quality_non_convergence", "quality_escape"})


def run_fence(db, rid, project, *, include_feedback=True):
    row = db.execute("""
        SELECT run_id, project, status, fencing_epoch, updated_at,
               json_extract(document,'$.manifest_digest') AS manifest_digest,
               json_extract(document,'$.workflow.id') AS workflow_id,
               json_extract(document,'$.workflow.version') AS workflow_version,
               json_extract(document,'$.admission.coverage.root_digest') AS workflow_root_digest,
               coalesce((SELECT max(seq) FROM autopilot_events WHERE run_id=?),0) AS latest_seq
        FROM autopilot_runs WHERE run_id=?""", (rid, rid)).fetchone()
    if not row or (project is not None and row["project"] != project):
        raise ValueError("Unknown run in selected project")
    snap = dict(row)
    snap["workflow_unattributed"] = not all(snap[k] for k in WORKFLOW_FIELDS[:-1])
    if include_feedback:
        snap["feedback_digest"] = rsi_feedback.inventory(db, rid)
    return snap


def attributed(item, run):
    return {**item, **{k: run[k] for k in ("project", *WORKFLOW_FIELDS)}}


def witness_digest(db, witness):
    """Recheck the original run, event or active feedback, including any oracle run."""
    rid, project, seq = witness["run_id"], witness["project"], witness["seq"]
    if any(witness[k] != v for k, v in run_fence(db, rid, project).items()):
        raise ValueError("Run or feedback changed during dismissal")
    if type(seq) is int:
        row = db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND seq=?", (rid, seq)).fetchone()
    else:
        row = db.execute("""SELECT document FROM optimizations
                            WHERE id=? AND id GLOB 'rsi:feedback:v1:*' AND project=?""", (seq, project)).fetchone()
    if not row:
        raise ValueError("Missing dismissal witness")
    doc = json.loads(row[0])
    if doc["run_id"] != rid or doc.get("seq", doc.get("id")) != seq:
        raise ValueError("Invalid dismissal witness")
    if type(seq) is not int:
        rsi_feedback.check_fences(db, doc)
    return canonical_sha256(doc)


def incident_family_key(item, group_by="signature"):
    return canonical_sha256([item.get("workflow_id"), item["taxonomy"], item["node"], group_by, item[group_by]])


def incident_key(item, group_by="signature"):
    return canonical_sha256([item.get("project"), incident_family_key(item, group_by),
                             item.get("workflow_version"), item.get("workflow_root_digest")])


def clusters(events, group_by):
    if group_by not in GROUPINGS:
        raise ValueError("Invalid failure grouping")
    groups = {}
    untightened_runs: dict[str, set[str]] = {}
    for rid, stream in events:
        for item in stream:
            tag = item["taxonomy"]
            key = incident_key(item, group_by)
            if key not in groups:
                groups[key] = {"cluster_key": key, "family_key": incident_family_key(item, group_by),
                               "taxonomy": tag, "node": item["node"], group_by: item[group_by], "run_ids": [],
                               **{k: item.get(k) for k in ("project", *WORKFLOW_FIELDS[:-1])},
                               "workflow_unattributed": item.get("workflow_unattributed", True)}
                untightened_runs[key] = set()
            group = groups[key]
            if rid not in group["run_ids"]:
                group["run_ids"].append(rid)
            if "operator_tightened" in item:
                tightened = item["operator_tightened"]
                if tightened is True:
                    group["operator_tightened"] = True
                elif tightened is None:
                    if group.get("operator_tightened") is not True:
                        group["operator_tightened"] = None
                else:
                    if "operator_tightened" not in group:
                        group["operator_tightened"] = False
                    untightened_runs[key].add(rid)
            count = group["distinct_runs"] = len(group["run_ids"])
            eligible = len(untightened_runs[key]) if tag in ("quality_non_convergence", "budget_exhausted") else count
            group["actionable"] = _actionable(tag, eligible) and group.get("operator_tightened") is not True
    return list(groups.values())


def version_rollups(groups):
    families = {}
    for group in groups:
        if group["workflow_unattributed"]:
            continue
        families.setdefault((group["project"], group["family_key"]), []).append(group)
    for (project, family), strata in families.items():
        if len(strata) >= 2:
            yield {"project": project, "family_key": family, "workflow_id": strata[0]["workflow_id"],
                   "distinct_runs": sum(g["distinct_runs"] for g in strata),
                   "versions": [{k: g[k] for k in ("workflow_version", "workflow_root_digest", "cluster_key",
                                                   "distinct_runs")} for g in strata]}


def _timed_events(rows, deadline):
    for row in rows:
        if monotonic() >= deadline:
            raise TimeoutError("Advisory budget exhausted")
        yield json.loads(row[0])


def indexed(db, ids, deadline, *, observe=None):
    kinds = (*_FAILURES, "leaf_dispatched")
    slots = ",".join("?" for _ in kinds)
    # Sort matches only. ORDER BY seq would favor a scan of all heartbeats over the event-kind index.
    for rid in ids:
        rows = db.execute(f"SELECT document FROM autopilot_events WHERE run_id=? AND event IN ({slots}) ORDER BY +seq", (rid, *kinds))
        yield rid, failures(_timed_events(rows, deadline), observe=observe)


def feedback_refs(doc):
    rid, key = doc["run_id"], doc["id"]
    return [evidence_reference(rid, "feedback", key, canonical_sha256(doc)),
            evidence_reference(rid, "feedback_evidence", key, doc["evidence"]["blob"])]


def _read_feedback(db, packet, group, run, witness):
    rid = run["run_id"]
    for doc in run["feedback"]:
        if doc["id"] != witness["seq"]:
            continue
        item, = rsi_feedback.incidents([doc])
        refs = feedback_refs(doc)
        if (incident_key(attributed(item, run)) != group["cluster_key"] or refs[0]["ref_id"] != witness["ref_id"]
                or any({"run_id": rid, **ref} not in packet["evidence_refs"] for ref in refs)):
            raise ValueError("Missing sealed feedback references")
        rsi_feedback.check_fences(db, doc)
        return [ref["ref_id"] for ref in refs]
    raise ValueError("Missing original feedback")


def _read_failure(db, packet, group, run, deadline):
    rid = run["run_id"]
    current = run_fence(db, rid, packet["project"])
    if (run["completeness"] != "verified" or any(run[k] != current[k] for k in ("fencing_epoch", "latest_seq"))
            or any(current[k] != run[k] or current[k] != group[k] for k in ("project", *WORKFLOW_FIELDS))):
        raise ValueError("Incident snapshot changed")
    if current["feedback_digest"] != run["feedback_digest"]:
        raise ValueError("Feedback inventory changed")
    witness = group["witnesses"][rid]
    if group["taxonomy"] == "quality_escape":
        return _read_feedback(db, packet, group, run, witness)
    seq = witness["seq"]

    def verify_attempt(event, item):
        if item and item["taxonomy"] == "quality_non_convergence":
            return True if matches_outcome(event, run["outcome"]) else None
        return corroborated(item, run["attempts"], True, event=event, outcome=run.get("outcome")) if item else None

    _, stream = next(indexed(db, [rid], deadline, observe=verify_attempt))
    failure = next((item for item in stream if item["node"] == group["node"] and item["signature"] == group["signature"]), None)
    if (not failure or failure["seq"] != seq or not failure["verified"]
            or failure["taxonomy"] != group["taxonomy"] or failure["operator_tightened"] is not False):
        raise ValueError("Failure absent from original events")
    raw = db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND seq=?", (rid, seq)).fetchone()[0]
    event = json.loads(raw)
    digest = canonical_sha256(event)
    expected = {"run_id": rid, **evidence_reference(rid, "event", seq, digest)}
    if (event["run_id"] != rid or event["seq"] != seq or expected["ref_id"] != witness["ref_id"]
            or expected not in packet["evidence_refs"]):
        raise ValueError("Missing sealed event references")
    return [expected["ref_id"]]


INVENTORY = ("workflow_digest", "workflow_digests", "agent_digests", "skill_digests", "dispatched_leaves", "artifact_ids", "skill_sources")


def _verified_runs(state, packet, ids, deadline, *, read_projection):
    snapshots = {item["run_id"]: item for item in packet["runs"]}
    for rid in ids:
        if monotonic() >= deadline:
            raise TimeoutError("Advisory budget exhausted")
        snapshot = snapshots[rid]
        projection = read_projection(state, rid, project=packet["project"])
        if (projection["completeness"] != "verified"
                or any(snapshot.get(k) != projection.get(k) for k in INVENTORY)):
            raise ValueError("Incident snapshot changed")
        attempts = {a["attempt"]: a for a in projection["attempts"]}
        feedback = rsi_feedback.verified(state, rid, read_projection, projection=projection)
        yield {**snapshot, "attempts": attempts, "outcome": projection.get("outcome", {}), "feedback": feedback}


def require_projection_reader(read_projection):
    if not callable(read_projection):
        raise TypeError("Expected an incident projection reader")


def verify_triage_evidence(state, packet, cluster_key, *, read_projection):
    """Recheck admission and read raw evidence in one short, read-only snapshot."""
    require_projection_reader(read_projection)
    group = next((g for g in packet["incidents"] if g["cluster_key"] == cluster_key), None)
    if not group or group["decision"] != "admitted" or not group["actionable"]:
        raise ValueError("Proposal requires an admitted incident")
    count = len(set(group["run_ids"]))
    if (cluster_key != incident_key(group) or group["family_key"] != incident_family_key(group)
            or set(group.get("witnesses", {})) != set(group["run_ids"])
            or count != len(group["run_ids"]) or count != group["distinct_runs"] or not _actionable(group["taxonomy"], count)):
        raise ValueError("Invalid incident cluster")
    local = State(state.root, read_only=True)
    deadline = monotonic() + MAX_SECONDS
    runs = list(_verified_runs(local, packet, group["run_ids"], deadline, read_projection=read_projection))

    def query(db):
        db.execute("BEGIN")
        if any(rsi_feedback.inventory(db, snap["run_id"]) != snap["feedback_digest"] for snap in packet["runs"]):
            raise ValueError("Feedback inventory changed")
        return [ref for run in runs for ref in _read_failure(db, packet, group, run, deadline)]

    evidence = local.read_query(query)
    if not evidence:
        raise ValueError("Missing sealed event references")
    return evidence


def _in_scope(db, rid, run, scope):
    workflow = run.get("workflow") or {}
    if scope.get("workflow") and scope["workflow"] not in (workflow.get("id"), workflow.get("preset")):
        return False
    return not scope.get("node") or db.execute("""SELECT 1 FROM autopilot_events WHERE run_id=?
            AND event='leaf_dispatched' AND json_extract(document,'$.details.node')=? LIMIT 1""",
            (rid, scope["node"])).fetchone() is not None


def witnessed(projection, kind, digest, node):
    leaves = set(projection.get("dispatched_leaves") or [])
    if node:
        leaves &= {node}
    if not leaves:
        return False
    if kind == "workflow":
        return (projection.get("workflow_digest") == digest or
                any(value == digest and any(leaf.startswith(path + "/") for leaf in leaves)
                    for path, value in (projection.get("workflow_digests") or {}).items()))
    if kind == "agent":
        return any((projection.get("agent_digests") or {}).get(path) == digest for path in leaves)
    if kind == "skill":
        return any(digest in (projection.get("skill_digests") or {}).get(path, {}).values() for path in leaves)
    if kind == "file":
        codes = projection.get("witnessed_code_digests", {})
        return digest in (codes.values() if isinstance(codes, dict) else codes)
    raise ValueError("Unknown artifact kind")


def _exposed(doc, projection):
    return projection["completeness"] == "verified" and witnessed(
        projection, doc["artifact_kind"], doc["selected_digest"], doc["applicability_scope"].get("node"))


def _outcome(db, rid, deadline, projection):
    attempts = {a["attempt"]: a for a in projection["attempts"]}

    def observe(event, item):
        if item and item["taxonomy"] == "quality_non_convergence":
            return True if matches_outcome(event, projection.get("outcome", {})) else None
        return True if item and corroborated(item, attempts, True, event=event, outcome=projection.get("outcome")) else None

    _, stream = next(indexed(db, [rid], deadline, observe=observe))
    return list(stream)


def _projection(state, rid, run, doc, read_projection):
    if not state.read_query(lambda db: _in_scope(db, rid, run, doc["applicability_scope"])):
        return None
    try:
        return read_projection(state, rid, project=doc["project"])
    except (ValueError, OSError, KeyError, TypeError, IndexError):
        return {"completeness": "incomplete"}


def _inventory(state, doc, after_runs):
    rows = state.read_query(lambda db: db.execute("""
        SELECT run_id, status, document, updated_at, fencing_epoch FROM autopilot_runs
        WHERE project=? AND status IN ('completed','failed','aborted','awaiting_acceptance','awaiting_decision') AND updated_at>?
        ORDER BY updated_at, run_id LIMIT ?""", (doc["project"], doc["adopted_at"], MAX_ROWS + 1)).fetchall())
    if len(rows) > MAX_ROWS:
        raise ValueError("Exposure window exceeds 1000 runs")
    for rid, status, data, stamp, epoch in rows:
        run = json.loads(data)
        if after_runs is not None and rid not in after_runs:
            continue
        if datetime.fromisoformat(run.get("created_at", stamp)) > datetime.fromisoformat(doc["adopted_at"]):
            yield rid, status, run, stamp, epoch


def _eligibility(status, run, outcome, incidents):
    if status == "awaiting_acceptance":
        if outcome.get("has_revision_producer") is False:
            return True
        if any(i["taxonomy"] == "quality_non_convergence" for i in incidents):
            return False
        return None
    if status == "awaiting_decision":
        kind = (run.get("pending_decision") or {}).get("kind")
        if kind not in {"budget_exhausted", "provider_quota_exhausted", "provider_content_policy_rejected"}:
            return None
    return status == "completed"


def _evaluate(local, snapshot, doc, read_projection, deadline):
    rid, status, run, stamp, epoch = snapshot
    projection = _projection(local, rid, run, doc, read_projection)
    if not projection or not _exposed(doc, projection):
        return None
    digest = local.read_query(lambda db: rsi_feedback.inventory(db, rid))
    feedback = rsi_feedback.verified(local, rid, read_projection, projection=projection)

    def query(db):
        db.execute("BEGIN")
        current = run_fence(db, rid, doc["project"])
        if (current["updated_at"], current["fencing_epoch"], current["feedback_digest"]) != (stamp, epoch, digest):
            raise ValueError("Run changed during exposure inspection")
        for item in feedback:
            rsi_feedback.check_fences(db, item)
        return current, _outcome(db, rid, deadline, projection)

    current, incidents = local.read_query(query)
    incidents.extend(rsi_feedback.incidents(feedback))
    incidents = [attributed(i, current) for i in incidents]
    # The intervention leaf can be upstream of the targeted failure.
    if node := doc["applicability_scope"].get("node"):
        target_family = doc.get("target_family_key")
        incidents = [i for i in incidents if i["node"] in (None, node)
                     or (target_family is not None and incident_family_key(i) == target_family)]
    return _eligibility(status, run, projection.get("outcome", {}), incidents), incidents


def adoption_metrics(state, doc, after_runs, read_projection):
    """Count one settled observation per witnessed run and keep unresolved waits separate."""
    require_projection_reader(read_projection)
    comparison = doc.get("evidence_kind") == "comparison"
    target_family = doc.get("target_family_key")
    if not comparison and not target_family:
        raise ValueError("Assessment requires a recorded target workflow family")
    local = State(state.root, read_only=True)
    deadline = monotonic() + MAX_SECONDS
    observed, escapes = set(), set()
    count = pending = completed = hits = pending_hits = 0
    for snapshot in _inventory(local, doc, after_runs):
        if monotonic() >= deadline:
            raise TimeoutError("Exposure inspection timed out")
        if (evaluated := _evaluate(local, snapshot, doc, read_projection, deadline)) is None:
            continue
        success, incidents = evaluated
        families = {incident_family_key(i): i["taxonomy"] for i in incidents}
        escapes.update(k for k, tag in families.items() if tag == "quality_escape" and k != target_family)
        recurred = False if comparison else (target_family in families)
        hits += recurred
        if success is None:
            pending += 1
            pending_hits += recurred
            continue
        count += 1
        completed += success
        observed.update(i["taxonomy"] for i in incidents)
    baseline_classes = set(doc.get("failure_classes") or ())
    new = observed - baseline_classes - PASSIVE_TAXONOMIES
    if escapes:
        new.add("quality_escape")
    # Operator-reported escapes have no independently inspected denominator.
    passive = doc.get("target_taxonomy") == "quality_escape"
    evaluable = 0 if passive else count + pending_hits
    return {"new_quality_escapes": len(escapes), "exposure_unverifiable": doc["artifact_kind"] == "file" and not count and not pending,
            "eligible_exposures": count, "pending_exposures": pending, "verified_completions": completed,
            "measurement_scope": "passive_recurrence_only" if passive else "observed_runs",
            "target_evaluable": count > 0 if comparison else evaluable,
            "target_recurrences": 0 if comparison else hits,
            "recurrence_alarm": False if comparison else hits > 0,
            "target_failure_rate": None if comparison else (hits / evaluable if evaluable else None),
            "verified_completion_rate": completed / count if count else None, "new_failure_classes": sorted(new)}
