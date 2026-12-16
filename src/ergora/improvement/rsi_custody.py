"""Revision-checked incident decisions and candidate selection in the v2 evidence store."""

import hmac
import json
import math
import os
import re
import secrets
import socket
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ergora import __version__
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.improvement import incident_clusters
from ergora.improvement.rsi_policy import ObserverBudget
from ergora.runtime import process_identity, processes
from ergora.storage import blobs
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_ROWS
from ergora.storage.assets import read_regular_bytes
from ergora.storage.state import State, now

NO_CHANGE_REASONS = frozenset({"already_fixed", "guard_worked", "insufficient_evidence", "not_reproduced",
                               "insufficient_budget", "no_material_benefit", "outside_authority", "inconclusive"})
INTERVENTION_LAYERS = frozenset({"L1", "L2", "L3", "L4"})
_DISCRIMINATORS = {"implementation_changed", "mechanism_verified", "capability_added", "prior_eval_defect"}
_ACTIVE = {"adopted", "observed", "demotion_recommended"}
_NOISE = {"timestamp", "created_at", "updated_at", "run_id", "run_ids", "agent_run_id", "summary",
          "description", "wording", "commit", "commit_sha", "head", "rationale"}


def _dismiss_id(project, key):
    return "rsi:dismiss:v1:" + canonical_sha256([project, key, __version__])


def dismiss_advisory(state, *, project, cluster_key, reason=None) -> dict:
    if (not re.fullmatch("[a-f0-9]{64}", cluster_key) or not project or len(project.encode()) > 128
            or len((reason or "").encode()) > 2048):
        raise ValueError("Invalid project, cluster or dismissal reason")
    state.project(project)
    row = {"id": _dismiss_id(project, cluster_key), "project": project, "cluster_key": cluster_key,
           "ergora_version": __version__, "decision": "dismissed", "reason": reason}
    with state.transaction() as db:
        db.execute("INSERT INTO optimizations VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET document=excluded.document",
                   (row["id"], project, canonical_json_bytes(row).decode()))
    return row


def is_advisory_dismissed(db_or_state, project, cluster_key):
    if isinstance(db_or_state, State):
        return State(db_or_state.root, read_only=True).read_query(
            lambda db: is_advisory_dismissed(db, project, cluster_key)
        )
    return db_or_state.execute("SELECT 1 FROM optimizations WHERE id=? AND project=?",
                               (_dismiss_id(project, cluster_key), project)).fetchone() is not None


def optimization_id(project, milestone_id, incident_id, policy_digest):
    return "rsi:v1:" + canonical_sha256([project, milestone_id, incident_id, policy_digest])


def _semantic(value):
    if isinstance(value, dict):
        return {k: _semantic(v) for k, v in value.items() if k not in _NOISE}
    if isinstance(value, list):
        return [_semantic(item) for item in value]
    return " ".join(value.split()) if isinstance(value, str) else value


def hypothesis_key(causal_signature, target_identity, intervention_class, canonical_intervention, applicability_scope):
    return canonical_sha256(_semantic([causal_signature, target_identity, intervention_class,
                                       canonical_intervention, applicability_scope]))


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected non-empty text")
    return value.strip()


def _digest(value) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("Invalid SHA-256 digest")
    return value


def _encode(value):
    data = canonical_json_bytes(value)
    if len(data) > MAX_OUTPUT_BYTES:
        raise ValueError("RSI record exceeds 64 KiB")
    return data


def _load(db, oid, revision=...):
    row = db.execute("SELECT document FROM optimizations WHERE id=? AND id GLOB 'rsi:v1:*'", (oid,)).fetchone()
    if not row:
        raise ValueError("Unknown optimization")
    doc = json.loads(row[0])
    if revision is not ... and (type(revision) is not int or revision != doc["revision"]):
        raise ValueError("Stale optimization revision")
    return doc


def _save(db, doc, status, **fields):
    result = {**doc, **fields, "status": status, "revision": doc["revision"] + 1}
    changed = db.execute("""UPDATE optimizations SET document=? WHERE id=? AND project=?
        AND json_extract(document,'$.revision')=?""", (_encode(result).decode(), doc["id"], doc["project"], doc["revision"]))
    if changed.rowcount != 1:
        raise ValueError("Stale optimization revision")
    return result


def _transition(state, oid, revision, allowed, status, **fields):
    with state.transaction() as db:
        doc = _load(db, oid, revision)
        if doc["status"] not in allowed:
            raise ValueError("Invalid optimization transition")
        return _save(db, doc, status, **fields)


def _budget(policy):
    ratio = policy.get("budget_ratio", 0.05)
    if type(ratio) not in (float, int) or not 0 < ratio <= 0.05:
        raise ValueError("Observer budget must be positive and at most 5%")
    result = {"budget_ratio": ratio}
    if "campaign_budget" in policy:
        campaign = policy["campaign_budget"]
        limit = ObserverBudget.from_task(campaign["wall_seconds"], campaign["tokens"], ratio, ratio)
        result.update(wall_seconds=limit.wall_cap, tokens=limit.tokens)
    return result


def _validate_packet(project, packet):
    body = dict(packet)
    seal = body.pop("packet_sha256", None)
    if seal != canonical_sha256(body) or body.get("truncated") or body.get("execution_authorized") is not False:
        raise ValueError("Expected a sealed read-only incident packet")
    incident = body.pop("incident_id", None)
    if incident != canonical_sha256(body) or body.get("project") != _text(project):
        raise ValueError("Invalid incident identity or project")
    if not body.get("runs") or not isinstance(body.get("incidents"), list) or not isinstance(body.get("evidence_refs"), list):
        raise ValueError("Invalid incident inventory")
    return _text(body.get("milestone"))


def reserve_triage(state, *, project, packet, policy=None):
    milestone = _validate_packet(project, packet)
    state.project(project)
    policy = {} if policy is None else policy
    budget = _budget(policy)
    policy_digest = canonical_sha256(policy)
    oid = optimization_id(project, milestone, packet["incident_id"], policy_digest)
    blob = blobs.put_blob(state, _encode(packet), "application/json")
    doc = {"id": oid, "project": project, "incident_id": packet["incident_id"], "milestone_id": milestone,
           "policy_digest": policy_digest, "packet_blob": blob, "budget": budget, "revision": 1,
           "status": "reserved", "execution_authorized": False,
           "triage": {"mode": "task-mcp", "triage_skill_role": "rsi_triage", "write": [], "shell": False, "network": []}}
    with state.transaction() as db:
        inserted = db.execute("INSERT INTO optimizations VALUES (?,?,?) ON CONFLICT(id) DO NOTHING",
                              (oid, project, _encode(doc).decode())).rowcount
        if inserted:
            return doc
        prior = _load(db, oid)
        if _interrupted(prior):
            return _save(db, prior, "reconciliation_required", interrupted=prior["status"])
        return prior


def _lease(timeout):
    started = datetime.now(UTC)
    pid = os.getpid()
    owner = {"pid": pid, "host": socket.gethostname(), "nonce": secrets.token_hex(16)}
    if sys.platform == "linux":
        owner.update(process_identity.identity(pid))
    return {"verification_owner": owner, "verification_started_at": started.isoformat(),
            "verification_lease_expires_at": (started + timedelta(seconds=3 * timeout + 60)).isoformat()}


def _interrupted(doc):
    if doc["status"] not in {"building", "verifying"} or "verification_blob" in doc:
        return False
    owner = doc.get("verification_owner")
    if not owner or datetime.fromisoformat(doc["verification_lease_expires_at"]) <= datetime.now(UTC):
        return True
    if owner["host"] != socket.gethostname() or sys.platform != "linux":
        return False
    try:
        return not process_identity.identity(owner["pid"]).items() <= owner.items()
    except (FileNotFoundError, ProcessLookupError, ValueError):
        return True
    except OSError:
        return False


def reconcile_optimization(state, *, optimization_id, expected_revision, resolution):
    if resolution not in ("abort", "retry"):
        raise ValueError("Expected abort or retry")
    with state.transaction() as db:
        doc = _load(db, optimization_id, expected_revision)
        if doc["status"] != "reconciliation_required":
            raise ValueError("Expected interrupted optimization")
        if resolution == "abort":
            return _save(db, doc, "rejected", resolution=resolution)
        reservation = {key: doc[key] for key in ("id", "project", "incident_id", "milestone_id", "policy_digest",
                       "packet_blob", "budget", "revision", "execution_authorized", "triage")}
        return _save(db, reservation, "reserved", resolution=resolution)


def _allowed(state, db, project, key, discriminator):
    prior = db.execute("""SELECT 1 FROM optimizations WHERE project=? AND id GLOB 'rsi:v1:*'
        AND json_extract(document,'$.hypothesis_key')=?
        AND json_extract(document,'$.status') IN ('rejected','reverted') LIMIT 1""", (project, _digest(key))).fetchone()
    if prior or discriminator is not None:
        if not isinstance(discriminator, dict) or discriminator.get("kind") not in _DISCRIMINATORS:
            raise ValueError("Reopening a negative hypothesis requires a causal discriminator")
        digest = _digest(discriminator.get("evidence_digest"))
        blobs.verify_blob(state, digest)


def _proposal(packet, proposal):
    layer = proposal.get("layer")
    if not isinstance(layer, str) or layer not in INTERVENTION_LAYERS:
        raise ValueError("Expected exactly one intervention layer")
    scope = proposal.get("applicability_scope")
    if not isinstance(scope, dict) or not scope or scope.keys() - {"workflow", "node", "project"}:
        raise ValueError("Unsupported applicability scope")
    if scope.get("project", packet["project"]) != packet["project"] or not all(_text(v) for v in scope.values()):
        raise ValueError("Invalid applicability scope")
    fields = {k: _text(proposal.get(k)) for k in ("causal_signature", "target_identity", "intervention_class")}
    change = _semantic(proposal.get("canonical_intervention"))
    if not change or not isinstance(change, str | dict):
        raise ValueError("Expected one canonical intervention")
    key = hypothesis_key(**fields, canonical_intervention=change, applicability_scope=scope)
    if proposal.get("hypothesis_key", key) != key:
        raise ValueError("Hypothesis identity mismatch")
    tool = fields["intervention_class"] == "tool"
    kind = "code_repair" if layer == "L4" or (layer == "L2" and tool) else "template_evolution"
    builder = {"builder_kind": kind, "execution_mode": "staged_no_advance", "isolation": "detached-worktree",
               "auto_accept": False, "final_accept": "human"}
    return {**fields, "layer": layer, "canonical_intervention": change, "applicability_scope": scope,
            "cluster_key": _digest(proposal.get("cluster_key")), "incumbent_digest": _digest(proposal.get("incumbent_digest")),
            "hypothesis_key": key, "sibling_sweep": _text(proposal.get("sibling_sweep")), "builder": builder,
            "causal_discriminator": proposal.get("causal_discriminator")}


def record_triage_decision(state, *, optimization_id, expected_revision, decision_kind, read_projection, **decision):
    incident_clusters.require_projection_reader(read_projection)
    if decision_kind == "NoChange" and decision.get("reason") in NO_CHANGE_REASONS and set(decision) == {"reason"}:
        return _transition(state, optimization_id, expected_revision, {"reserved", "diagnosing"}, "no_change",
                           decision_kind=decision_kind, **decision)
    if decision_kind != "RsiProposal" or set(decision) != {"proposal"} or not isinstance(decision["proposal"], dict):
        raise ValueError("Expected NoChange with a valid reason or one RsiProposal")
    with state.connect() as db:
        doc = _load(db, optimization_id, expected_revision)
    packet = json.loads(blobs.get_blob(state, doc["packet_blob"]))
    fields = _proposal(packet, decision["proposal"])
    fields.update(
        evidence_refs=incident_clusters.verify_triage_evidence(
            state, packet, fields["cluster_key"], read_projection=read_projection),
        failure_classes=sorted({item["taxonomy"] for item in packet["incidents"]}),
    )
    with state.transaction() as db:
        current = _load(db, optimization_id, expected_revision)
        if current["status"] not in {"reserved", "diagnosing"}:
            raise ValueError("Decision already recorded")
        _allowed(state, db, doc["project"], fields["hypothesis_key"], fields["causal_discriminator"])
        if current["status"] == "reserved":
            current = _save(db, current, "diagnosing")
        return _save(db, current, "proposed", decision_kind=decision_kind, **fields)


def triage_packet(state, *, packet, read_projection, project=None, policy=None):
    incident_clusters.require_projection_reader(read_projection)
    policy = dict(policy or {})
    decision = policy.pop("decision", None)
    doc = reserve_triage(state, project=project or packet.get("project"), packet=packet, policy=policy)
    if doc["status"] != "reserved":
        return doc
    if decision is None:
        tags = {g["decision"] for g in packet["incidents"]}
        if "admitted" in tags:
            return doc
        reason = "guard_worked" if tags == {"guard_worked"} else "insufficient_evidence"
        decision = {"decision_kind": "NoChange", "reason": reason}
    if not isinstance(decision, dict) or "decision_kind" not in decision:
        raise ValueError("Invalid triage decision")
    return record_triage_decision(state, optimization_id=doc["id"], expected_revision=doc["revision"],
                                  read_projection=read_projection, **decision)


def list_optimizations(state, *, project=None):
    def query(db):
        rows = db.execute("""SELECT document FROM optimizations WHERE id GLOB 'rsi:v1:*'
            AND (? IS NULL OR project=?) ORDER BY rowid DESC LIMIT ?""", (project, project, MAX_ROWS + 1))
        return incident_clusters.bounded_lists({"decisions": (json.loads(row) for row, in rows), "truncated": False})

    return State(state.root, read_only=True).read_query(query)


@dataclass(frozen=True)
class CandidateReplay:
    """Trusted Python verifier receives the frozen artifact path and replay or control mode."""

    verifier: Path
    before: Path
    after: Path
    reported_cost_complete: bool
    delta_cost: float
    path_b_authorized: bool = False
    ledger: dict | None = None


def _artifact(path):
    return read_regular_bytes(path, max_bytes=8_388_608, reject_symlink_ancestors=True)


def _run_replay(root, phase, payload, verifier, timeout):
    work = root / phase
    work.mkdir()
    script, candidate = work / "verify.py", work / "candidate.py"
    script.write_bytes(verifier)
    candidate.write_bytes(payload)
    mode = "control" if phase == "control" else "replay"
    result = processes.run([sys.executable, "-I", "-B", str(script), str(candidate), mode],
                           work, work / "output", timeout, env={})
    if result["status"] == "timed_out":
        raise TimeoutError("Candidate replay timed out")
    if result.get("subtree_cleanup") or result["status"] not in {"failed", "succeeded"}:
        raise ValueError("Unconfirmed replay cleanup")
    # An unhandled exception also exits 1 and cannot witness the intended baseline failure.
    if phase == "before" and (work / "output/stderr.txt").stat().st_size:
        raise ValueError("Expected a clean baseline failure signal")
    return result["returncode"], _artifact(script) == verifier and _artifact(candidate) == payload


def _sign(key, receipt):
    return hmac.digest(key, _encode(receipt), "sha256").hex()


def verify_candidate_in_subprocess(state, *, optimization_id, expected_revision, replay: CandidateReplay, timeout: float = 30):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Invalid replay timeout")
    before, after, verifier = map(_artifact, (replay.before, replay.after, replay.verifier))
    with state.connect() as db:
        doc = _load(db, optimization_id, expected_revision)
    if doc["status"] != "proposed" or sha256_bytes(before) != doc["incumbent_digest"] or before == after:
        raise ValueError("Invalid proposal or incumbent binding")
    blobs.put_blob(state, before)
    selected, verifier_digest = blobs.put_blob(state, after), blobs.put_blob(state, verifier)
    with state.transaction() as db:
        building = _save(db, doc, "building")
        verifying = _save(db, building, "verifying", candidate_digest=selected, verifier_digest=verifier_digest, **_lease(timeout))
    try:
        return _verify(state, verifying, replay, (before, after, verifier), timeout)
    except BaseException:
        with state.transaction() as db:
            current = _load(db, optimization_id)
            if current["revision"] == verifying["revision"] and current["verification_owner"] == verifying["verification_owner"]:
                _save(db, current, "reconciliation_required", interrupted="verifying")
        raise


def _verify(state, verifying, replay, artifacts, timeout):
    before, after, verifier = artifacts
    optimization_id, selected = verifying["id"], verifying["candidate_digest"]
    codes = {}
    immutable = True
    with tempfile.TemporaryDirectory() as scratch:
        for phase, payload in (("before", before), ("after", after), ("control", after)):
            codes[phase], unchanged = _run_replay(Path(scratch), phase, payload, verifier, timeout)
            immutable &= unchanged and _artifact(replay.verifier) == verifier
    receipt = {"optimization_id": optimization_id, "revision": verifying["revision"] + 1, "selected_digest": selected,
               "incumbent_digest": verifying["incumbent_digest"], "verifier_digest": verifying["verifier_digest"],
               "exit_codes": codes, "child_process_isolated": True, "verifier_immutable": immutable,
               "reported_cost_complete": replay.reported_cost_complete, "delta_cost": replay.delta_cost,
               "path_b_authorized": replay.path_b_authorized, "ledger": replay.ledger}
    # Seal after child cleanup. A lost response can recover this exact receipt without rerunning.
    key = secrets.token_bytes(32)
    signed = {**receipt, "signature": _sign(key, receipt)}
    receipt_digest = blobs.put_blob(state, _encode(signed), "application/json")
    key_digest = blobs.put_blob(state, key)
    with state.transaction() as db:
        current = _load(db, optimization_id, verifying["revision"])
        if current["status"] != "verifying" or current["verification_owner"] != verifying["verification_owner"]:
            raise ValueError("Verification ownership changed")
        _save(db, current, "verifying", verification_blob=receipt_digest, key_blob=key_digest)
    return signed


def _valid_tradeoff(receipt, delta):
    ledger = receipt.get("ledger")
    return (receipt.get("path_b_authorized") is True and isinstance(ledger, dict)
            and type(ledger.get("incremental_cost")) in (int, float) and ledger["incremental_cost"] == delta
            and isinstance(ledger.get("avoided_failure"), str) and bool(ledger["avoided_failure"].strip()))


def _verdict(receipt):
    if receipt.get("reported_cost_complete") is not True:
        return "inconclusive"
    if receipt.get("child_process_isolated") is not True or receipt.get("verifier_immutable") is not True:
        return "rejected"
    if receipt.get("exit_codes") != {"before": 1, "after": 0, "control": 0}:
        return "rejected"
    delta = receipt.get("delta_cost")
    if type(delta) not in (float, int) or not math.isfinite(delta):
        return "inconclusive"
    return "eligible" if delta <= 0 or _valid_tradeoff(receipt, delta) else "rejected"


def _authenticate(state, doc, verification, selected):
    if doc["status"] not in {"verifying", "eligible"} or canonical_sha256(verification) != doc.get("verification_blob"):
        raise ValueError("Invalid verification receipt or state")
    receipt = json.loads(blobs.get_blob(state, doc["verification_blob"]))
    signature = _digest(receipt.pop("signature", None))
    if not hmac.compare_digest(_sign(blobs.get_blob(state, doc["key_blob"]), receipt), signature):
        raise ValueError("Invalid verification signature")
    expected = {"optimization_id": doc["id"], "selected_digest": selected, "incumbent_digest": doc["incumbent_digest"],
                "verifier_digest": doc["verifier_digest"], "revision": doc["revision"] - int(doc["status"] == "eligible")}
    if selected != doc["candidate_digest"] or any(receipt.get(k) != v for k, v in expected.items()):
        raise ValueError("Verification receipt binding mismatch")
    blobs.get_blob(state, selected)
    return _verdict(receipt)


def _head(db, doc):
    # Active rows form a stack. A revert removes exactly one owner, even for a reused digest.
    row = db.execute("""SELECT document FROM optimizations WHERE project=? AND id GLOB 'rsi:v1:*'
        AND json_extract(document,'$.target_identity')=? AND json_extract(document,'$.adopted_at') IS NOT NULL
        ORDER BY json_extract(document,'$.reverted_at') IS NULL DESC,
                 json_extract(document,'$.reverted_at') DESC, json_extract(document,'$.selection_depth') DESC,
                 json_extract(document,'$.adopted_at') DESC LIMIT 1""",
        (doc["project"], doc["target_identity"])).fetchone()
    return json.loads(row[0]) if row else None


def _require_head(db, doc):
    head = _head(db, doc)
    if (doc["status"] not in _ACTIVE or not head
            or any(head.get(k) != doc.get(k) for k in ("id", "revision", "selected_digest", "previous_optimization_id"))):
        raise ValueError("Expected an active adoption, candidate may have been superseded")


def _approve(state, db, doc):
    head = _head(db, doc)
    if head and head["selected_digest"] != doc["incumbent_digest"]:
        raise ValueError("Incumbent changed since proposal")
    previous = head if head and head["status"] in _ACTIVE else None
    _allowed(state, db, doc["project"], doc["hypothesis_key"], doc["causal_discriminator"])
    return _save(db, doc, "adopted", selected_digest=doc["candidate_digest"], operator_approved=True, adopted_at=now(),
                 previous_optimization_id=previous["id"] if previous else None,
                 selection_depth=previous.get("selection_depth", 0) + 1 if previous else 1)


@dataclass(frozen=True)
class Promotion:
    verification_receipt: dict
    selected_digest: str
    operator_approved: bool


def record_verification_and_adopt(state, *, optimization_id, expected_revision, promotion: Promotion):
    with state.connect() as db:
        doc = _load(db, optimization_id, expected_revision)
    status = _authenticate(state, doc, promotion.verification_receipt, _digest(promotion.selected_digest))
    with state.transaction() as db:
        current = _load(db, optimization_id, expected_revision)
        if current["status"] == "verifying":
            current = _save(db, current, status)
        if status == "eligible" and promotion.operator_approved is True:
            return _approve(state, db, current)
        return current


def assess_adoption(state, *, optimization_id, read_projection, after_runs=None):
    if not callable(read_projection):
        raise TypeError("Expected an incident projection reader")
    with state.connect() as db:
        doc = _load(db, optimization_id)
        _require_head(db, doc)
    metrics = incident_clusters.adoption_metrics(state, doc, after_runs, read_projection)
    status = doc["status"]
    assessment = "insufficient_exposure"
    if metrics["eligible_exposures"]:
        assessment = "recurrence" if metrics["target_failure_rate"] else "clean"
        if status != "demotion_recommended":
            status = "demotion_recommended" if assessment == "recurrence" else "observed"
    with state.transaction() as db:
        current = _load(db, optimization_id, doc["revision"])
        _require_head(db, current)
        return _save(db, current, status, assessment=assessment, **metrics)


def revert_adoption(state, *, optimization_id, expected_revision, reason):
    with state.transaction() as db:
        doc = _load(db, optimization_id, expected_revision)
        _require_head(db, doc)
        reverted = _save(db, doc, "reverted", reason=_text(reason), reverted_at=now(),
                         selected_digest=doc["incumbent_digest"])
        head = _head(db, doc)
        if (not head or head["selected_digest"] != reverted["selected_digest"]
                or (head["id"] if head["status"] in _ACTIVE else None) != doc.get("previous_optimization_id")):
            raise ValueError("Selection predecessor mismatch")
        return reverted
