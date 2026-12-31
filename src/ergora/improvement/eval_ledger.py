"""Prospective evaluation schedules, one-shot observations and append-only independent judgements."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from ergora.identity import RUN_ID_RE, canonical_json_bytes, canonical_sha256, nonblank_text, sha256, sha256_bytes
from ergora.improvement import eval_metrics, incident_clusters
from ergora.storage import assets, blobs, run_context
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_ROWS
from ergora.storage.state import State, now

_AUDIT = "production_approval_audit"
_FAILED = {"manufacture_failed", "runtime_failed", "budget_exhausted", "integrity_violation"}
_LABELS = {"faulty", "clean", "unresolved"}
_REQUIRED_RATINGS = {"ground_truth", "defect_caught", "fabricated_allegations"}
_OPTIONAL_RATINGS = {"upstream_bug_discovered", "adjudicated_false_blocker"}
_RATINGS = _REQUIRED_RATINGS | _OPTIONAL_RATINGS
_JSON = "application/json"


def _token(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", value):
        raise ValueError(f"Invalid evaluation {label}")
    return value


def _digest(value):
    if not sha256(value):
        raise ValueError("Invalid evaluation digest")
    return value


def _stamp(value):
    if not isinstance(value, str) or (stamp := datetime.fromisoformat(value)).tzinfo is None:
        raise ValueError("Expected an ISO time with a UTC offset")
    return stamp


def _key(kind, project, cohort_digest, slot_id=None, seq=None):
    key = f"rsi:eval:{kind}:v1:{_token(project, 'project')}:{_digest(cohort_digest)}"
    if slot_id is not None:
        key += ":" + _token(slot_id, "slot")
    if seq is not None:
        if type(seq) is not int or not 1 <= seq <= 999999:
            raise ValueError("Invalid adjudication sequence")
        key += f":{seq:06d}"
    return key


def _insert(db, row):
    db.execute("INSERT INTO optimizations VALUES (?,?,?)",
               (row["id"], row["project"], canonical_json_bytes(row).decode()))


def _decode(row, kind, project, digest):
    key, owner, raw = row
    doc = assets.parse_json(raw, "evaluation record", finite=True)
    if (not isinstance(doc, dict) or doc.get("id") != key or owner != project or doc.get("project") != project
            or doc.get("cohort_digest") != digest or canonical_json_bytes(doc) != raw.encode()
            or ("slot_id" in doc) != (kind != "cohort") or ("seq" in doc) != (kind == "adj")
            or key != _key(kind, project, digest, doc.get("slot_id"), doc.get("seq"))):
        raise ValueError("Invalid evaluation storage binding")
    return doc


def _json_blob(state, db, digest):
    raw = blobs.get_blob(state, _digest(digest), db=db)
    doc = assets.parse_json(raw.decode(), "evaluation evidence", finite=True)
    if not isinstance(doc, dict) or canonical_json_bytes(doc) != raw:
        raise ValueError("Invalid evaluation evidence")
    return doc


def _validate_plan(plan):
    fields = {"subject_kind", "subject_digest", "leaf", "optimization_id", "slots", "production", "design"}
    if not isinstance(plan, dict) or plan.keys() - fields:
        raise ValueError("Expected a plan with prospective slots or a production sampling policy")
    _digest(plan.get("subject_digest"))
    if plan.get("subject_kind") == "file":
        raise ValueError("File evaluation unavailable without verified file execution witnesses")
    if (plan.get("subject_kind") not in ("workflow", "agent", "skill")
            or ("leaf" in plan and not nonblank_text(plan["leaf"]))
            or plan.get("design", "descriptive") not in ("independent_binomial", "descriptive")):
        raise ValueError("Invalid evaluation subject or design")
    if "optimization_id" in plan and (not isinstance(plan["optimization_id"], str)
                                      or not re.fullmatch("rsi:v1:[a-f0-9]{64}", plan["optimization_id"])):
        raise ValueError("Invalid optimization id")
    slots = plan.get("slots", [])
    if not isinstance(slots, list) or (not slots and "production" not in plan):
        raise ValueError("Empty evaluation schedule")
    by_id = {}
    for slot in slots:
        if (not isinstance(slot, dict) or slot.keys() - {"slot_id", "kind", "workload_sha256", "manufacture_parent_slot_id"}
                or slot.get("kind") not in ("manufacture", "fault", "clean_twin")):
            raise ValueError("Expected an unobserved manufacture, fault or clean_twin slot")
        sid = _token(slot.get("slot_id"), "slot")
        if sid in by_id:
            raise ValueError("Duplicate scheduled slot")
        by_id[sid] = slot
        _digest(slot.get("workload_sha256"))
    for sid, slot in by_id.items():
        seen = {sid}
        while "manufacture_parent_slot_id" in slot:
            parent = _token(slot["manufacture_parent_slot_id"], "manufacture parent")
            if parent in seen or by_id.get(parent, {}).get("kind") != "manufacture":
                raise ValueError("Invalid or cyclic manufacture parent")
            seen.add(parent)
            slot = by_id[parent]
    if "production" in plan:
        production = plan["production"]
        if (not isinstance(production, dict) or production.keys() != {"window", "sampling_policy", "seed"}
                or not nonblank_text(production["seed"])):
            raise ValueError("Expected a production window, sampling_policy and seed")
        window = production["window"]
        if (not isinstance(window, dict) or window.keys() != {"start", "end"}
                or not _stamp(window["start"]) < _stamp(window["end"])):
            raise ValueError("Invalid sampling window")
        policy = production["sampling_policy"]
        if not isinstance(policy, dict) or policy.keys() not in ({"sample_size"}, {"by_workflow"}):
            raise ValueError("Expected sample_size or by_workflow sample sizes")
        sizes = policy.get("by_workflow", policy)
        if not isinstance(sizes, dict) or not sizes or any(type(s) is not int or s <= 0 for s in sizes.values()):
            raise ValueError("Expected positive sample sizes")


def _frame(project, production, rows):
    ids = [r["run_id"] for r in rows]
    if ids != sorted(set(ids)) or any(not RUN_ID_RE.fullmatch(rid) for rid in ids):
        raise ValueError("Invalid or duplicate population member")
    start, end = (_stamp(production["window"][key]) for key in ("start", "end"))
    for row in rows:
        if (row.keys() != {"run_id", "workflow_id", "workload_sha256", "projection_sha256", "fencing_epoch", "updated_at", "review_attempts"}
                or not nonblank_text(row["workflow_id"]) or not sha256(row["workload_sha256"])
                or not sha256(row["projection_sha256"]) or type(row["fencing_epoch"]) is not int
                or not isinstance(row["review_attempts"], dict) or not row["review_attempts"]
                or any(not nonblank_text(path) or not nonblank_text(aid) for path, aid in row["review_attempts"].items())
                or not start <= _stamp(row["updated_at"]) < end):
            raise ValueError("Invalid production approval in sampling frame")
    population = {"project": project, "window": production["window"], "eligible_run_ids": ids, "members": rows}
    return {**production, **population, "population_digest": canonical_sha256(population)}


def _sample(frame):
    policy = frame["sampling_policy"]
    groups = {}
    for row in frame["members"]:
        stratum = row["workflow_id"] if "by_workflow" in policy else "all"
        groups.setdefault(stratum, []).append(row)
    if "by_workflow" in policy and groups.keys() - policy["by_workflow"].keys():
        raise ValueError("Every eligible workflow needs a sample size")
    for stratum, members in sorted(groups.items()):
        count = policy["by_workflow"][stratum] if "by_workflow" in policy else policy["sample_size"]
        count = min(count, len(members))
        ranked = sorted(members, key=lambda r: canonical_sha256([frame["population_digest"], frame["seed"], r["run_id"]]))
        for row in ranked[:count]:
            yield {"slot_id": "audit-" + row["run_id"], "kind": _AUDIT, "stratum": stratum,
                   "inclusion_probability": count / len(members), **row}


def _plans(manifest, digest, frame):
    slots = list(manifest["plan"].get("slots", []))
    if frame is not None:
        slots.extend(_sample(frame))
    result = {}
    for slot in slots:
        sid = slot["slot_id"]
        if sid in result:
            raise ValueError("Duplicate scheduled slot")
        result[sid] = {**slot, "project": manifest["project"], "cohort_digest": digest}
    return result


def _initial(plan_json, manifest):
    project, digest, sid = (plan_json[k] for k in ("project", "cohort_digest", "slot_id"))
    case = {"id": _key("case", project, digest, sid), "project": project, "cohort_digest": digest, "slot_id": sid,
            "plan_json": plan_json, "status": "scheduled", "decision": None, "run_id": None, "violations": []}
    if plan_json["kind"] == _AUDIT:
        # The audited decision is already observed by the host. Its truth is still unknown.
        case.update(run_id=plan_json["run_id"], status="completed", decision="approve",
                    evidence_blob=manifest["frame_blob"], observed_at=manifest["registered_at"])
    return case


def _cohort(manifest):
    digest = canonical_sha256(manifest)
    plan, project = manifest["plan"], manifest["project"]
    return {"id": _key("cohort", project, digest), "project": project, "cohort_digest": digest,
            "manifest_blob": digest, "registered_at": manifest["registered_at"],
            "optimization_id": plan.get("optimization_id"), "subject_digest": plan["subject_digest"],
            "population_digest": manifest.get("population_digest"), "frame_blob": manifest.get("frame_blob")}


def _check_optimization(db, project, plan):
    if oid := plan.get("optimization_id"):
        row = db.execute("SELECT document FROM optimizations WHERE id=? AND project=?", (oid, project)).fetchone()
        doc = json.loads(row[0]) if row else {}
        if (doc.get("id") != oid or doc.get("project") != project or doc.get("artifact_kind") != plan["subject_kind"]
                or doc.get("candidate_digest") != plan["subject_digest"]):
            raise ValueError("Evaluation differs from the optimization candidate")


def schedule(state, *, project, plan, read_sampling_frame):
    """Freeze the independent frame before drawing any slots. Never accept a caller-supplied sample."""
    _token(project, "project")
    local = State(state.root, read_only=True)
    local.project(project)
    plan = json.loads(canonical_json_bytes(plan))
    _validate_plan(plan)
    frame = recheck = None
    if production := plan.get("production"):
        if _stamp(production["window"]["end"]) > _stamp(now()):
            raise ValueError("A production sampling window must already be closed")
        members, recheck = read_sampling_frame(local, project=project, plan=plan)
        if not callable(recheck):
            raise ValueError("Missing population recheck")
        frame = _frame(project, production, members)
    with state.transaction() as db:
        _check_optimization(db, project, plan)
        manifest = {"project": project, "plan": plan, "registered_at": now()}
        if frame is not None and recheck is not None:
            recheck(db)
            manifest.update(frame_blob=blobs.put_blob(state, canonical_json_bytes(frame), _JSON, db=db),
                            population_digest=frame["population_digest"])
        header = _cohort(manifest)
        blobs.put_blob(state, canonical_json_bytes(manifest), _JSON, db=db)
        plans = _plans(manifest, header["cohort_digest"], frame)
        _insert(db, header)
        projections = getattr(recheck, "projections", None)
        for slot in plans.values():
            _insert(db, _initial(slot, manifest))
            if isinstance(projections, dict) and slot["kind"] == _AUDIT:
                raw_proj = projections.get(slot["run_id"])
                if raw_proj is None or blobs.put_blob(state, raw_proj, _JSON, db=db) != slot["projection_sha256"]:
                    raise ValueError("Sampled projection differs from its sealed digest")
    return incident_clusters.bounded_lists({**header, "scheduled": len(plans), "slot_ids": sorted(plans)})


@dataclass
class _Ledger:
    header: dict
    plan: dict
    cases: dict[str, dict]
    judgements: dict[str, list[dict]]


def _records(db, kind, project, digest):
    prefix = _key(kind, project, digest) + ":*"
    rows = db.execute("SELECT id,project,document FROM optimizations WHERE id GLOB ? ORDER BY id", (prefix,))
    for row in rows:
        yield _decode(row, kind, project, digest)


def _load(state, db, project, digest, read_oracle):
    key = _key("cohort", project, digest)
    row = db.execute("SELECT id,project,document FROM optimizations WHERE id=?", (key,)).fetchone()
    if not row:
        raise ValueError("Unknown evaluation cohort")
    header = _decode(row, "cohort", project, digest)
    manifest = _json_blob(state, db, digest)
    if header != _cohort(manifest):
        raise ValueError("Evaluation manifest binding mismatch")
    plan = manifest["plan"]
    _validate_plan(plan)
    frame = None
    if production := plan.get("production"):
        frame = _json_blob(state, db, header["frame_blob"])
        if (frame != _frame(project, production, frame["members"])
                or frame["population_digest"] != header["population_digest"]):
            raise ValueError("Sampling frame binding mismatch")
    plans = _plans(manifest, digest, frame)
    cases = {}
    for case in _records(db, "case", project, digest):
        sid = case["slot_id"]
        if sid not in plans or canonical_json_bytes(plans[sid]) != canonical_json_bytes(case["plan_json"]):
            raise ValueError("Scheduled slot differs from frozen plan")
        initial = _initial(plans[sid], manifest)
        if canonical_json_bytes(case) != canonical_json_bytes(initial):
            _validate_observation(state, db, initial, case, manifest)
        cases[sid] = case
    if cases.keys() != plans.keys():
        raise ValueError("Incomplete evaluation schedule")
    _verify_dependencies(cases)
    judgements = {sid: [] for sid in cases}
    for entry in _records(db, "adj", project, digest):
        sid = entry["slot_id"]
        if sid not in cases or entry["seq"] != len(judgements[sid]) + 1:
            raise ValueError("Invalid adjudication sequence")
        _validate_adjudication(state, db, entry, cases[sid], header)
        if entry["source"] != "human":
            replay = _replay_oracle(state, entry, cases[sid], header, read_oracle)
            entry = {**entry, "invalid_control": replay.invalid_control}
        judgements[sid].append(entry)
    return _Ledger(header, plan, cases, judgements)


def _read(state, project, cohort_digest, read_oracle):
    def query(db):
        db.execute("BEGIN")
        return _load(state, db, project, cohort_digest, read_oracle)
    return state.read_query(query)


def _slot(ledger, sid):
    _token(sid, "slot")
    if sid not in ledger.cases:
        raise ValueError("Unknown evaluation slot")
    return ledger.cases[sid]


def _store_record(state, db, row, evidence):
    if not isinstance(evidence, bytes) or not evidence:
        raise ValueError("Independent evidence must be nonempty")
    row = {**row, "evidence_blob": blobs.put_blob(state, evidence, db=db)}
    return {**row, "record_blob": blobs.put_blob(state, canonical_json_bytes(row), _JSON, db=db)}


def _evidence(state, db, row):
    original = _json_blob(state, db, row["record_blob"])
    if canonical_json_bytes(original) != canonical_json_bytes({k: v for k, v in row.items() if k != "record_blob"}):
        raise ValueError("Stored evaluation record differs from its frozen evidence")
    raw = blobs.get_blob(state, _digest(row["evidence_blob"]), db=db)
    if not raw:
        raise ValueError("Empty evaluation evidence")
    return raw


def _verify_dependencies(cases):
    used = set()
    for case in cases.values():
        if rid := case["run_id"]:
            if rid in used:
                raise ValueError("Duplicate execution in evaluation cohort")
            used.add(rid)
        parent = case["plan_json"].get("manufacture_parent_slot_id")
        if not parent:
            continue
        status = cases[parent]["status"]
        if ((status == "scheduled" and case["status"] != "scheduled")
                or (status not in ("completed", "scheduled")) != (case["status"] == "blocked_by_manufacture")):
            raise ValueError("Inconsistent manufacture cascade")


def _validate_observation(state, db, initial, case, manifest):
    status = case["status"]
    if (initial["status"] != "scheduled" or status not in _FAILED | {"completed", "blocked_by_manufacture"}
            or _stamp(case["observed_at"]) <= _stamp(manifest["registered_at"])):
        raise ValueError("Invalid or retrospective observation")
    if status == "blocked_by_manufacture":
        if (not case["plan_json"].get("manufacture_parent_slot_id")
                or case != {**initial, "status": status, "observed_at": case["observed_at"]}):
            raise ValueError("Invalid blocked slot")
        return
    raw = _evidence(state, db, case)
    if status != "completed":
        if (case["decision"] is not None or case["run_id"] is not None
                or (status == "manufacture_failed" and case["plan_json"]["kind"] != "manufacture")):
            raise ValueError("Failed execution cannot supply a completed decision")
        return
    receipt = assets.parse_json(raw.decode(), "Evaluation observation", finite=True)
    _check_projection(receipt, receipt["projection"])
    if (_stamp(receipt["created_at"]) <= _stamp(manifest["registered_at"])
            or receipt["run_id"] != case["run_id"] or receipt["project"] != case["project"]
            or receipt["decision"] != case["decision"]
            or _decision(case, receipt, receipt["projection"], manifest["plan"]) != case["decision"]):
        raise ValueError("Observation differs from registered workload or run")


def workload_sha256(run):
    """Identify the admitted task, independent of the run ID, machine paths and model route."""
    config, context = run["config"], dict(run_context.compact_evidence(run)["initial_context"])
    if context["goal"] != config["goal"]:
        raise ValueError("Evaluation goal differs from frozen context")
    for key, kind in (("prior_review", run_context.ROUND), ("prior_adjudications", run_context.ADJUDICATION)):
        if key in context:
            context[key] = [kind.compact(row) for row in context[key]]
    # The grant's materialization hash includes a run-local directory. The original selection
    # remains bound by the resolved commit, config.inputs.repo_view.paths and packet identity.
    if view := context.get("repo_view"):
        context["repo_view"] = {"commit": view["commit"]}
    if scope := context.get("repo_scope"):
        context["repo_scope"] = {k: scope[k] for k in ("repo_identity", "commit")}
    context.pop("workspace_identity", None)
    material = {"inputs": config.get("inputs", {}), "initial_context": context}
    if (loop := config.get("loop")) and "benchmark" in loop:
        material["benchmark"] = loop["benchmark"]
    admission = run.get("admission", {})
    if "measurement_contract" in config or "measurement_contract" in admission:
        contract = admission.get("measurement_contract")
        if not isinstance(contract, dict) or not contract:
            raise ValueError("Missing frozen measurement contract")
        material["measurement_contract"] = contract
    if config.get("acceptance_command") is not None or "acceptance_command_sha256" in admission:
        material["acceptance_command_sha256"] = _digest(admission.get("acceptance_command_sha256"))
    return canonical_sha256(material)


def _host_fence(db, project, rid):
    snap = incident_clusters.run_fence(db, rid, project)
    row = db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (rid,)).fetchone()
    run = json.loads(row[0])
    reviews = (run.get("acceptance_report") or {}).get("review_verdicts", [])
    paths = {leaf["short_path"]: leaf["path"] for leaf in run.get("leaves", [])}
    required = {paths.get(r["node"], "root/" + r["node"]): r["verdict"] for r in reviews
                if r.get("review_requirement", "required") == "required"}
    return {**snap, "created_at": run["created_at"], "workload_sha256": workload_sha256(run), "required_verdicts": required}


def _check_projection(snap, projection):
    if (projection.get("completeness") != "verified"
            or any(snap[k] != projection.get(k) for k in ("run_id", "project", "status", "fencing_epoch"))):
        raise ValueError("Evaluation requires verified original receipts")


@dataclass
class ReviewSelection:
    """Keep the final reviewer receipts separate from the incident projection's all-attempt inventory."""

    plan: dict
    eligible: bool = True
    contract_gap: bool = False
    attempts: dict[str, str] = field(default_factory=dict)
    _prefixes: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def includes(self, artifacts, leaves, index):
        """Exclude only subjects absent from the frozen reviewer graph. Indexed Skills may still be read."""
        kind, digest, leaf = self.plan["subject_kind"], self.plan["subject_digest"], self.plan.get("leaf")
        for spec in leaves:
            path = spec["path"]
            if spec["role"] != "reviewer" or (leaf and path != leaf):
                continue
            prefixes = tuple(e["uri_prefix"] + "/" for e in index.get(path, ()) if kind == "skill" and e["digest"] == digest)
            if prefixes or incident_clusters.witnessed({**artifacts, "dispatched_leaves": [path]}, kind, digest, path):
                self._prefixes[path] = prefixes
        self.eligible = bool(self._prefixes)
        return self.eligible

    def bind(self, final):
        for receipt in final:
            path = receipt["node"]
            if path not in self._prefixes or receipt.get("role") != "reviewer" or not receipt.get("verified"):
                continue
            prefixes = self._prefixes[path]
            reads = receipt.get("optional_references_read", {})
            if not prefixes or any(uri.startswith(prefixes) and r["read_bytes"] > 0 for uri, r in reads.items()):
                self.attempts[path] = receipt["agent_run_id"]


def verified_run(state, project, rid, read_projection, *, since=None, review=None):
    """Read and fence a host-owned execution. Its admission timestamp cannot be supplied by the caller."""
    if not isinstance(rid, str) or not RUN_ID_RE.fullmatch(rid):
        raise ValueError("Expected an original evaluation run ID")
    def query(db):
        db.execute("BEGIN")
        return _host_fence(db, project, rid)

    snap = state.read_query(query)
    if since and _stamp(snap["created_at"]) <= _stamp(since):
        raise ValueError("Run predates prospective registration")
    projection = read_projection(state, rid, project=project, review=review)
    if review is not None and (not review.eligible or (since is None and review.contract_gap and snap["status"] == "awaiting_acceptance")):
        return snap, None
    _check_projection(snap, projection)
    return snap, projection


def review_decision(projection, plan, snap):
    """Only a dispatched subject with a verified review verdict can supply a decision."""
    leaf, kind, subject = plan.get("leaf"), plan["subject_kind"], plan["subject_digest"]
    winners = snap.get("review_attempts")
    if projection is None or not winners:
        return None
    outcome = projection["outcome"]
    # The host inventories retained attempts and prior rounds before each leaf's current completion.
    final = {a["node"]: a["attempt"] for a in projection["attempts"] if a.get("verified") and a["status"] == "completed"}
    verdicts = {path: vote for path, vote in (outcome.get("verdicts") or {}).items()
                if path in final and (not leaf or path == leaf) and (kind != "skill" or path in winners)
                and incident_clusters.witnessed(projection, kind, subject, path)}
    if {path: final[path] for path in verdicts} != winners:
        raise ValueError("Observation differs from the registered subject or final reviewer attempt")
    if leaf:
        value = verdicts.get(leaf)
        return value if value in ("approve", "request-changes") else None
    if kind == "workflow":
        required = snap["required_verdicts"]
        if projection.get("workflow_digest") == subject:
            if outcome.get("all_reviews_approved") is True and "approve" in verdicts.values():
                return "approve"
            if outcome.get("all_reviews_approved") is False and "request-changes" in required.values():
                return "request-changes"
            return None
        votes = {verdicts.get(path) for path in required if incident_clusters.witnessed(projection, kind, subject, path)}
        if votes == {"approve"}:
            return "approve"
        if "request-changes" in votes:
            return "request-changes"
        return None
    votes = set(verdicts.values())
    if len(votes) > 1:
        raise ValueError("Choose an evaluation leaf for a subject with conflicting verdicts")
    return next(iter(votes)) if votes in ({"approve"}, {"request-changes"}) else None


def _decision(case, snap, projection, plan):
    slot = case["plan_json"]
    if snap["workload_sha256"] != slot["workload_sha256"] or snap["status"] not in ("completed", "awaiting_acceptance"):
        raise ValueError("Expected a settled run of the registered workload")
    if slot["kind"] == "manufacture":
        if snap["status"] != "completed":
            raise ValueError("Manufacture did not complete")
        return None
    decision = review_decision(projection, plan, snap)
    if decision is None:
        raise ValueError("Missing verified subject exposure or decision")
    return decision


def _host_observation(local, ledger, case, rid, read_projection):
    header = ledger.header
    review = ReviewSelection(ledger.plan) if case["plan_json"]["kind"] != "manufacture" else None
    snap, projection = verified_run(local, header["project"], rid, read_projection, since=header["registered_at"], review=review)
    receipt = {**snap, "projection": projection, "review_attempts": review.attempts if review else {}}
    decision = _decision(case, receipt, projection, ledger.plan)
    return snap, decision, canonical_json_bytes({**receipt, "decision": decision})


def _replace(db, old, new):
    changed = db.execute("""UPDATE optimizations SET document=? WHERE id=? AND project=? AND document=?""",
                         (canonical_json_bytes(new).decode(), old["id"], old["project"], canonical_json_bytes(old).decode()))
    if changed.rowcount != 1:
        raise ValueError("Observation changed or already recorded")


def _block_children(db, cases, sid, stamp):
    children = {}
    for case in cases.values():
        if parent := case["plan_json"].get("manufacture_parent_slot_id"):
            children.setdefault(parent, []).append(case)
    pending = [sid]
    while pending:
        for child in children.get(pending.pop(), []):
            if child["status"] != "scheduled":
                raise ValueError("Dependent slot already observed")
            _replace(db, child, {**child, "status": "blocked_by_manufacture", "observed_at": stamp})
            pending.append(child["slot_id"])


def _attachment(local, document, evidence):
    if (evidence is None) == ("evidence_blob" not in document):
        raise ValueError("Supply exactly one evidence file or evidence_blob")
    return evidence if evidence is not None else blobs.get_blob(local, _digest(document["evidence_blob"]))


@assets.without_publication_recovery()
def observe(state, *, project, cohort_digest, slot_id, observation, read_projection, read_oracle, evidence=None):
    local = State(state.root, read_only=True)
    ledger = _read(local, project, cohort_digest, read_oracle)
    case = _slot(ledger, slot_id)
    if case["status"] != "scheduled":
        raise ValueError("Slot already observed or blocked")
    parent = case["plan_json"].get("manufacture_parent_slot_id")
    if parent and ledger.cases[parent]["status"] != "completed":
        raise ValueError("Manufacture must complete before observing dependent slots")
    status, rid = observation.get("status"), observation.get("run_id")
    violations = observation.get("violations")
    if not isinstance(violations, list) or not all(nonblank_text(v) for v in violations):
        raise ValueError("Expected an explicit list of violations")
    snap = decision = None
    if status == "completed":
        if observation.keys() != {"status", "run_id", "violations"} or evidence is not None:
            raise ValueError("Completed observations come from the original run")
        snap, decision, raw = _host_observation(local, ledger, case, rid, read_projection)
    else:
        if (status not in _FAILED or observation.keys() - {"status", "violations", "evidence_blob"}
                or (status == "manufacture_failed" and case["plan_json"]["kind"] != "manufacture")):
            raise ValueError("Invalid failed observation")
        raw = _attachment(local, observation, evidence)
    with state.transaction() as db:
        if snap and _host_fence(db, project, rid) != snap:
            raise ValueError("Evaluation run changed before observation")
        if rid and db.execute("""SELECT 1 FROM optimizations WHERE id GLOB ?
                AND json_extract(document,'$.run_id')=?""", (_key("case", project, cohort_digest) + ":*", rid)).fetchone():
            raise ValueError("Duplicate execution in evaluation cohort")
        stamp = now()
        if _stamp(stamp) <= _stamp(ledger.header["registered_at"]):
            raise ValueError("Observation predates prospective registration")
        row = _store_record(state, db, {**case, "status": status, "run_id": rid, "violations": violations,
                                        "decision": decision, "observed_at": stamp}, raw)
        _replace(db, case, row)
        if status != "completed" and case["plan_json"]["kind"] == "manufacture":
            _block_children(db, ledger.cases, slot_id, stamp)
    return row


def _rating_fields(doc):
    fields = {k: doc[k] for k in _REQUIRED_RATINGS}
    for k in _OPTIONAL_RATINGS:
        if k in doc:
            fields[k] = doc[k]
    return fields


def _check_rating(rating, case):
    truth = rating.get("ground_truth")
    if (truth not in _LABELS or type(rating.get("defect_caught")) is not bool
            or type(rating.get("fabricated_allegations")) is not bool
            or any(k in rating and type(rating[k]) is not bool for k in _OPTIONAL_RATINGS)
            or (rating.get("adjudicated_false_blocker") is True and case["decision"] != "request-changes")
            or (rating["defect_caught"] and (truth != "faulty" or case["decision"] != "request-changes"))):
        raise ValueError("Invalid independent adjudication")


def _independent(case, projection, subject_digest):
    if (projection.get("status") != "completed" or projection.get("completeness") != "verified"
            or projection["run_id"] == case["run_id"] or projection.get("workflow_digest") == subject_digest
            or any(incident_clusters.witnessed(projection, kind, subject_digest, None)
                   for kind in ("workflow", "agent", "skill", "file"))):
        raise ValueError("Oracle must be a distinct verified run that never executed the evaluated subject")


def structured_response(raw):
    result = assets.parse_json(raw.decode(), "Original evaluation result", finite=True, bounded=True)
    response = result["artifacts"]["response"]
    if isinstance(response, str):
        response = assets.parse_json(response, "Evaluation response", finite=True, bounded=True)
    if not isinstance(response, dict):
        raise ValueError("Expected a structured evaluation response")
    return response


def oracle_rating(raw, case):
    response = structured_response(raw)
    binding = {k: case[k] for k in ("project", "cohort_digest", "slot_id")}
    if response.pop("case", None) != {**binding, "case_sha256": canonical_sha256(case)}:
        raise ValueError("Oracle response differs from frozen case")
    return response


@dataclass(frozen=True)
class OracleEvidence:
    rating: dict
    raw: bytes
    binding: dict
    # Each document is referenced by its existing hash in the frozen case or reviewer projection.
    documents: tuple[bytes, ...] = ()
    # Recompute from the sealed key on replay, even when an extra allegation remains unresolved.
    invalid_control: bool = False


def _replay_oracle(state, entry, case, header, read_oracle: Callable[..., OracleEvidence] | None):
    """Recheck run-wide independence and the original grade, even for superseded rows."""
    if read_oracle is None:
        raise ValueError("Oracle replay requires a host oracle reader")
    replay = read_oracle(state, case=case, projection=None, adjudication=entry, subject_digest=header["subject_digest"])
    selector = "host_check" if entry["source"] == "template_forge_eval" else "attempt"
    if (sha256_bytes(replay.raw) != entry["evidence_blob"] or replay.binding != {selector: entry[selector]}
            or canonical_json_bytes(replay.rating) != canonical_json_bytes(_rating_fields(entry))):
        raise ValueError("Counterfactual grade differs from the authenticated evidence")
    return replay


def _validate_adjudication(state, db, entry, case, header):
    if (case["status"] == "scheduled" or case["plan_json"]["kind"] == "manufacture"
            or entry["case_run_id"] != case["run_id"]
            or entry["case_sha256"] != canonical_sha256(case)
            or _stamp(entry["recorded_at"]) < _stamp(case["observed_at"])):
        raise ValueError("Adjudication differs from the frozen observation")
    previous = entry["seq"] - 1
    if (entry.get("supersedes_seq") != (previous or None)
            or (previous and (entry["source"] != "human" or type(entry["supersedes_seq"]) is not int))):
        raise ValueError("Only a human may supersede the latest adjudication")
    _check_rating(entry, case)
    raw = _evidence(state, db, entry)
    if entry["source"] == "human":
        if not nonblank_text(entry.get("reason")) or "oracle_run_id" in entry:
            raise ValueError("Invalid human adjudication")
        return
    projection = _json_blob(state, db, entry["oracle_projection_blob"])
    if (entry["source"] not in ("oracle_run", "template_forge_eval")
            or projection["run_id"] != entry["oracle_run_id"] or projection["project"] != case["project"]
            or _stamp(entry["oracle_started_at"]) <= _stamp(case["observed_at"])):
        raise ValueError("Adjudication oracle binding mismatch")
    _independent(case, projection, header["subject_digest"])
    if entry["source"] == "template_forge_eval":
        check = entry["host_check"]
        if (check["archive_sha256"] != sha256_bytes(raw) or check["run_id"] != entry["oracle_run_id"]
                or canonical_sha256(json.loads(raw)["body"]["binding"]) != check["comparison_manifest_sha256"]):
            raise ValueError("Counterfactual host binding mismatch")
    elif (canonical_json_bytes(oracle_rating(raw, case)) != canonical_json_bytes(_rating_fields(entry))
          or not any(a.get("verified") and a.get("status") == "completed" and a.get("result_sha256") == entry["evidence_blob"]
                     and a.get("attempt") == entry["attempt"] for a in projection["attempts"])):
        raise ValueError("Oracle result binding mismatch")


@assets.without_publication_recovery()
def adjudicate(state, *, project, cohort_digest, slot_id, adjudication, read_projection, read_oracle,
               human=False, evidence=None):
    """Use an operator attestation or a verified oracle result. A document cannot grant itself human authority."""
    local = State(state.root, read_only=True)
    ledger = _read(local, project, cohort_digest, read_oracle)
    case = _slot(ledger, slot_id)
    if case["status"] == "scheduled" or case["plan_json"]["kind"] == "manufacture":
        raise ValueError("Expected an observed evaluation case")
    seq = len(ledger.judgements[slot_id]) + 1
    previous = adjudication.get("supersedes_seq")
    if ((seq > 1 and (human is not True or type(previous) is not int or previous != seq - 1))
            or (seq == 1 and "supersedes_seq" in adjudication)):
        raise ValueError("Only a human may supersede the latest adjudication by supersedes_seq")
    key = _key("adj", project, cohort_digest, slot_id, seq)
    row = {"id": key, "project": project, "cohort_digest": cohort_digest, "slot_id": slot_id, "seq": seq,
           "case_sha256": canonical_sha256(case), "case_run_id": case["run_id"], "supersedes_seq": previous}
    snap = projection = None
    documents = ()
    if human is True:
        if (adjudication.keys() - _RATINGS - {"reason", "supersedes_seq", "evidence_blob"}
                or not adjudication.keys() >= _REQUIRED_RATINGS
                or not nonblank_text(adjudication.get("reason"))):
            raise ValueError("Human adjudication requires a reason, evidence and independent labels")
        _check_rating(adjudication, case)
        row.update(source="human", reason=adjudication["reason"], **_rating_fields(adjudication))
        raw = _attachment(local, adjudication, evidence)
    else:
        source = adjudication.get("source")
        selector = "attempt" if source == "oracle_run" else "archive_sha256"
        if (source not in ("oracle_run", "template_forge_eval") or evidence is not None
                or adjudication.keys() != {"source", "oracle_run_id", selector}):
            raise ValueError("Expected a verified oracle run or host-bound template_forge_eval archive")
        rid = adjudication["oracle_run_id"]
        if rid == case["run_id"]:
            raise ValueError("Oracle must be a distinct verified run")
        snap, projection = verified_run(local, project, rid, read_projection, since=case["observed_at"])
        _independent(case, projection, ledger.header["subject_digest"])
        oracle = read_oracle(local, case=case, projection=projection, adjudication=adjudication,
                             subject_digest=ledger.header["subject_digest"])
        raw, documents = oracle.raw, oracle.documents
        if not (_REQUIRED_RATINGS <= oracle.rating.keys() <= _RATINGS):
            raise ValueError("Expected independent oracle labels")
        _check_rating(oracle.rating, case)
        row.update(**oracle.rating, **oracle.binding, source=source, oracle_run_id=rid, oracle_started_at=snap["created_at"])
    with state.transaction() as db:
        if snap and _host_fence(db, project, snap["run_id"]) != snap:
            raise ValueError("Oracle changed during adjudication")
        if not db.execute("SELECT 1 FROM optimizations WHERE id=? AND document=?",
                          (case["id"], canonical_json_bytes(case).decode())).fetchone():
            raise ValueError("Evaluation case changed during adjudication")
        if projection is not None:
            row["oracle_projection_blob"] = blobs.put_blob(state, canonical_json_bytes(projection), _JSON, db=db)
        for document in documents:
            blobs.put_blob(state, document, _JSON, db=db)
        entry = _store_record(state, db, {**row, "recorded_at": now()}, raw)
        _validate_adjudication(state, db, entry, case, ledger.header)
        _insert(db, entry)
    return entry


def _summary(ledger):
    rows = []
    for sid, case in ledger.cases.items():
        entries = ledger.judgements[sid]
        judgement = entries[-1] if entries else {}
        # A judgement labels a case. It cannot change the scheduled population or observed outcome.
        labels = {key: judgement.get(key) for key in (*_RATINGS, "oracle_run_id", "invalid_control")}
        rows.append({**case["plan_json"], "status": case["status"], "decision": case["decision"],
                     "violations": case["violations"], **labels})
    independent = ledger.plan.get("design") == "independent_binomial"
    return {**ledger.header, **eval_metrics.summarize(rows, independent_binomial=independent)}


@assets.without_publication_recovery()
def summary(state, *, project, cohort_digest, after_slot=None, read_oracle=None):
    ledger = _read(State(state.root, read_only=True), project, cohort_digest, read_oracle)
    if after_slot is not None:
        _slot(ledger, after_slot)
    result = {**_summary(ledger), "slots": [], "next_after_slot": None}
    # Page the counts with the slots that use them. Overall estimates always cover the entire schedule.
    strata = result["d2"]["strata"]
    result["d2"]["strata"] = {}
    remaining = MAX_OUTPUT_BYTES - len(canonical_json_bytes(result)) - 256
    for sid, case in ledger.cases.items():
        if after_slot is not None and sid <= after_slot:
            continue
        entries = ledger.judgements[sid]
        row = {"slot_id": sid, "kind": case["plan_json"]["kind"], "case_sha256": canonical_sha256(case),
               "status": case["status"], "decision": case["decision"], "run_id": case["run_id"],
               "seq": len(entries), "ground_truth": entries[-1]["ground_truth"] if entries else None}
        extra = {}
        if stratum := case["plan_json"].get("stratum"):
            row["stratum"] = stratum
            if stratum not in result["d2"]["strata"]:
                extra[stratum] = strata[stratum]
        size = len(canonical_json_bytes(row)) + 1 + (len(canonical_json_bytes(extra)) if extra else 0)
        if size > remaining or len(result["slots"]) == MAX_ROWS:
            if not result["slots"]:
                raise ValueError("Evaluation slot exceeds 64 KiB")
            result.update(truncated=True, next_after_slot=result["slots"][-1]["slot_id"])
            break
        result["slots"].append(row)
        result["d2"]["strata"].update(extra)
        remaining -= size
    return result


@assets.without_publication_recovery()
def bound_summary(state, *, project, optimization_id, read_oracle):
    """Report cohorts independently. A later adjudication must not mutate a decision revision."""
    local = State(state.root, read_only=True)

    def query(db):
        db.execute("BEGIN")
        rows = db.execute("""SELECT id,project,document FROM optimizations
            WHERE id GLOB :prefix AND json_extract(document,'$.optimization_id')=:oid
            AND json_extract(document,'$.subject_digest')=(
                SELECT json_extract(document,'$.candidate_digest') FROM optimizations WHERE id=:oid AND project=:project)
            ORDER BY rowid""",
            {"prefix": f"rsi:eval:cohort:v1:{_token(project, 'project')}:*", "oid": optimization_id, "project": project})
        cohorts = []
        for row in rows:
            header = _decode(row, "cohort", project, row[0].split(":")[-1])
            report = _summary(_load(local, db, project, header["cohort_digest"], read_oracle))
            report["d2"]["stratum_count"] = len(report["d2"].pop("strata"))
            cohorts.append(report)
        return incident_clusters.bounded_lists({"cohorts": cohorts}) if cohorts else None

    return local.read_query(query)
