"""Revision-checked incident decisions and candidate selection in the v2 evidence store."""

import hmac
import json
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import sys
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ergora import __version__
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.improvement import eval_ledger, incident_clusters, rsi_artifacts, template_forge_eval
from ergora.improvement.observer_budget import ObserverBudget
from ergora.runtime.process import process_identity
from ergora.storage import blobs
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_ROWS
from ergora.storage.assets import check_document_tree, fixed_directory, is_link
from ergora.storage.cleanup import remove_tree_at
from ergora.storage.state import State, file_lock, now

# Leave space for verifier ownership, sealed digests, selection history and the inventory envelope.
MAX_PROPOSAL_BYTES = MAX_OUTPUT_BYTES - 4096
NO_CHANGE_REASONS = frozenset({"already_fixed", "guard_worked", "insufficient_evidence", "not_reproduced",
                               "insufficient_budget", "no_material_benefit", "outside_authority", "inconclusive"})
INTERVENTION_LAYERS = frozenset({"L1", "L2", "L3", "L4"})
IMPROVEMENT_OBJECTIVES = template_forge_eval.IMPROVEMENT_OBJECTIVES
_COMPARISON_WINS = frozenset({"quality_gain", "parsimony_gain", "reliability_gain"})
_OBJECTIVE_WINS = {
    "efficiency": frozenset({"parsimony_gain", "quality_gain"}),
    "simplification": frozenset({"parsimony_gain", "quality_gain"}),
    "capability": frozenset({"quality_gain"}),
    "reliability": frozenset({"reliability_gain"}),
}
_COMPARISON_TARGET_KINDS = frozenset({"workflow", "agent", "skill"})
DEFAULT_MAX_HOLDOUT_QUERIES = 3
_SPLIT_META_KEYS = (
    "split",
    "holdout_epoch",
    "max_holdout_queries",
    "holdout_input_limits",
    "case_input_digests",
    "candidate_quality",
    "dev_optimization_id",
    "dev_receipt_sha256",
    "dev_vs_holdout_gap",
)
_DISCRIMINATORS = {"implementation_changed", "mechanism_verified", "capability_added", "prior_eval_defect"}
_ACTIVE = {"adopted", "observed", "demotion_recommended"}
_NOISE = {"timestamp", "created_at", "updated_at", "run_id", "run_ids", "agent_run_id", "summary",
          "description", "wording", "commit", "commit_sha", "head", "rationale"}


def _dismiss_id(project, key):
    return "rsi:dismiss:v1:" + canonical_sha256([project, key, __version__])


def dismiss_advisory(state, *, project, cluster_key, find_observed_cluster, reason=None, run_id=None) -> dict:
    if not isinstance(cluster_key, str) or not re.fullmatch("[a-f0-9]{64}", cluster_key):
        raise ValueError("Invalid cluster key")
    if not project or len(project.encode()) > 128 or len((reason or "").encode()) > 2048:
        raise ValueError("Invalid project or dismissal reason")
    local = State(state.root, read_only=True)
    local.project(project)
    witness = find_observed_cluster(local, project=project, cluster_key=cluster_key, run_id=run_id)
    if (not witness or witness["cluster_key"] != cluster_key or witness["project"] != project
            or (run_id is not None and witness["run_id"] != run_id)):
        raise ValueError("Cluster not observed in this project. Supply --run with a witness run ID")
    row = {"id": _dismiss_id(project, cluster_key), "project": project, "cluster_key": cluster_key,
           "ergora_version": __version__, "decision": "dismissed", "reason": reason,
           "observed_in": witness}
    with state.transaction() as db:
        if incident_clusters.witness_digest(db, witness) != witness["sha256"]:
            raise ValueError("Dismissal witness changed")
        db.execute("INSERT INTO optimizations VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET document=excluded.document",
                   (row["id"], project, _encode(row).decode()))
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


def hypothesis_key(causal_signature, target, intervention_class, canonical_intervention, applicability_scope):
    return canonical_sha256(_semantic([causal_signature, target, intervention_class,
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


def _custody_hint(
    optimization_id: str | None = None,
    *,
    revision: int | None = None,
    include_receipt: bool = True,
) -> str:
    oid = shlex.quote(optimization_id) if isinstance(optimization_id, str) and optimization_id else "ID"
    parts = [
        f"Inspect `ergora exp decisions` and `ergora exp history --id {oid}`.",
        "Compare the current owner and digest.",
    ]
    if include_receipt and type(revision) is int:
        parts.append(
            f"If a sealed verification receipt exists, inspect it with `ergora exp receipt --id {oid} --expected-revision {revision}`."
        )
    return " ".join(parts)


def _load(db, oid, revision=...):
    row = db.execute("SELECT document FROM optimizations WHERE id=? AND id GLOB 'rsi:v1:*'", (oid,)).fetchone()
    if not row:
        raise ValueError("Unknown optimization. Inspect `ergora exp decisions` to list current optimization IDs.")
    doc = json.loads(row[0])
    if revision is not ... and (type(revision) is not int or revision != doc["revision"]):
        raise ValueError(
            "Stale optimization revision. "
            f"{_custody_hint(doc.get('id') or oid, revision=doc.get('revision'), include_receipt='verification_blob' in doc)}"
        )
    return doc


def _revision_prefix(oid):
    if not isinstance(oid, str) or not re.fullmatch("rsi:v1:[0-9a-f]{64}", oid):
        raise ValueError("Invalid optimization id")
    return "rsi:rev:v1:" + oid.removeprefix("rsi:v1:") + ":"


def _revision_suffix(revision):
    if type(revision) is not int or not 1 <= revision < 2**63:
        raise ValueError("Invalid optimization revision")
    return f"{revision:019d}"


def _archive(db, doc, encoded):
    key = _revision_prefix(doc["id"]) + _revision_suffix(doc["revision"])
    db.execute("INSERT INTO optimizations VALUES (?,?,?)", (key, doc["project"], encoded))


def _save(db, doc, status, **fields):
    result = {**doc, **fields, "status": status, "revision": doc["revision"] + 1}
    encoded = _encode(result).decode()
    if status == "proposed":
        admission = {**result, "revision": 0}
        admission.pop("resolution", None)
        if len(canonical_json_bytes(admission)) > MAX_PROPOSAL_BYTES:
            raise ValueError(f"RSI proposal exceeds {MAX_PROPOSAL_BYTES} bytes")
    changed = db.execute("""UPDATE optimizations SET document=? WHERE id=? AND project=?
        AND json_extract(document,'$.revision')=?""", (encoded, doc["id"], doc["project"], doc["revision"]))
    if changed.rowcount != 1:
        raise ValueError(f"Stale optimization revision. {_custody_hint(doc.get('id'), include_receipt=False)}")
    _archive(db, result, encoded)
    return result


def _finite_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _budget(policy):
    if not isinstance(policy, dict) or policy.keys() - {"budget_ratio", "campaign_budget"}:
        raise ValueError("Expected an observer policy with budget_ratio and optional campaign_budget")
    ratio = policy.get("budget_ratio", 0.05)
    if not _finite_number(ratio) or not 0 < ratio <= 0.05:
        raise ValueError("Observer budget ratio must be finite, positive and at most 5%")
    normalized = {} if ratio == 0.05 else {"budget_ratio": ratio}
    result = {"budget_ratio": ratio}
    if "campaign_budget" in policy:
        campaign = policy["campaign_budget"]
        if not isinstance(campaign, dict) or campaign.keys() != {"wall_seconds", "tokens"}:
            raise ValueError("campaign_budget requires exactly wall_seconds and tokens")
        wall, tokens = campaign["wall_seconds"], campaign["tokens"]
        if type(tokens) is not int or tokens <= 0 or not _finite_number(tokens):
            raise ValueError("campaign_budget.tokens must be a positive integer")
        if not _finite_number(wall) or wall <= 0:
            raise ValueError("campaign_budget.wall_seconds must be finite and positive")
        limit = ObserverBudget.from_task(wall, tokens, ratio, ratio)
        normalized["campaign_budget"] = {"wall_seconds": int(wall) if wall == int(wall) else wall, "tokens": tokens}
        result.update(wall_seconds=limit.wall_cap, tokens=limit.tokens)
    return result, canonical_sha256(normalized)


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
    return _reserve(state, project, packet, {} if policy is None else policy, read_projection=None)


def _reserve(state, project, packet, policy, *, read_projection):
    milestone = _validate_packet(project, packet)
    decision = None
    if read_projection is not None and "decision" in policy:
        decision = policy.pop("decision")
        if not isinstance(decision, dict):
            raise ValueError("Invalid triage decision")
    budget, policy_digest = _budget(policy)
    state.project(project)
    fields = _decision_fields(state, packet, decision, read_projection) if decision is not None else {}
    oid = optimization_id(project, milestone, packet["incident_id"], policy_digest)
    payload = _encode(packet)
    doc = {"id": oid, "project": project, "incident_id": packet["incident_id"], "milestone_id": milestone,
           "policy_digest": policy_digest, "packet_blob": sha256_bytes(payload), "budget": budget, "revision": 1,
           "status": "reserved", "execution_authorized": False,
           "triage": {"mode": "task-mcp", "triage_skill_role": "rsi_triage", "write": [], "shell": False, "network": []}}
    with state.transaction() as db:
        row = db.execute("SELECT document FROM optimizations WHERE id=?", (oid,)).fetchone()
        if row:
            doc = json.loads(row[0])
            if fields and doc["status"] != "reserved":
                if canonical_json_bytes({k: doc.get(k) for k in fields}) != canonical_json_bytes(fields):
                    raise ValueError("Conflicting triage decision for the same incident and policy")
                fields = {}
            if _interrupted(doc):
                return _save(db, doc, "reconciliation_required", interrupted=doc["status"])
        else:
            encoded = _encode(doc).decode()
            db.execute("INSERT INTO optimizations VALUES (?,?,?)", (oid, project, encoded))
            _archive(db, doc, encoded)
        if read_projection is not None and decision is None and doc["status"] == "reserved":
            tags = {g["decision"] for g in packet["incidents"]}
            if "admitted" not in tags:
                reason = "guard_worked" if tags == {"guard_worked"} else "insufficient_evidence"
                fields = {"decision_kind": "NoChange", "reason": reason}
        result = _record_decision(state, db, doc, fields) if fields else doc
        # Publish only after eligibility and the expanded decision fit, under the same writer lock.
        blobs.put_blob(state, payload, "application/json", db=db)
        return result


def _lease_expiry(started, timeout):
    try:
        return started + timedelta(seconds=3 * timeout + 60)
    except OverflowError as error:
        raise ValueError("Replay timeout exceeds the supported lease") from error


def _lease(timeout):
    pid = os.getpid()
    owner = {"pid": pid, "host": socket.gethostname(), "nonce": secrets.token_hex(16)}
    if sys.platform == "linux":
        owner.update(process_identity.identity(pid))
    started = datetime.now(UTC)
    return {"verification_owner": owner, "verification_started_at": started.isoformat(),
            "verification_lease_expires_at": _lease_expiry(started, timeout).isoformat()}


def _local_linux_owner(owner):
    return (sys.platform == "linux" and owner is not None and owner.get("host") == socket.gethostname()
            and {"start_ticks", "boot_id"} <= owner.keys())


def _interrupted(doc):
    if doc["status"] not in {"building", "verifying"} or "verification_blob" in doc:
        return False
    owner = doc.get("verification_owner")
    if not owner:
        return True
    if not _local_linux_owner(owner):
        return datetime.fromisoformat(doc["verification_lease_expires_at"]) <= datetime.now(UTC)
    try:
        live = process_identity.identity(owner["pid"])
    except (FileNotFoundError, ProcessLookupError, ValueError):
        return True
    except OSError:
        return False
    return any(owner.get(key) != value for key, value in live.items())


def _scratch_path(state, doc):
    # Never accept a path from a persisted record. Each verification has a fresh owner nonce.
    return state.root / "tmp" / ("rsi-" + canonical_sha256([doc["id"], doc["verification_owner"]]))


def _remove_scratch(path, directory_fd):
    if directory_fd is None:
        def retry_readonly(remove, name, error):
            target = Path(name)
            if (not isinstance(error, PermissionError) or remove not in (os.unlink, os.rmdir)
                    or not target.is_relative_to(path) or ".." in target.parts):
                raise error
            with fixed_directory(target.parent, "Replay scratch"):
                if is_link(target) or target.stat().st_nlink > 1:
                    raise error
                target.chmod(0o700 if target.is_dir() else 0o600)
                remove(target)

        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=retry_readonly)
        else:
            # Python 3.11 supplies exc_info to the third argument instead of the exception.
            shutil.rmtree(path, False, lambda remove, name, info: retry_readonly(remove, name, info[1]))
    elif not remove_tree_at(directory_fd, path.name):
        raise OSError("Could not safely remove replay scratch directory")


@contextmanager
def _scratch(state, doc):
    path = _scratch_path(state, doc)
    with fixed_directory(path.parent, "Replay scratch", create=True) as fd:
        os.mkdir(path if fd is None else path.name, mode=0o700, dir_fd=fd)
        try:
            yield path
        finally:
            _remove_scratch(path, fd)


def _cleanup_interrupted(state, doc):
    if not _local_linux_owner(doc.get("verification_owner")):
        return
    path = _scratch_path(state, doc)
    with suppress(FileNotFoundError), fixed_directory(path.parent, "Replay scratch") as fd:
        _remove_scratch(path, fd)


def reconcile_optimization(state, *, optimization_id, expected_revision, resolution):
    if resolution not in ("abort", "retry"):
        raise ValueError("Expected abort or retry")
    if state.read_only:
        oid = shlex.quote(optimization_id) if isinstance(optimization_id, str) and optimization_id else "ID"
        raise ValueError(
            "Cannot reconcile on read-only state. "
            f"Inspect `ergora exp decisions` and `ergora exp history --id {oid}` first, then retry "
            "reconciliation against a writable Ergora home only if verification was interrupted."
        )
    reader = State(state.root, read_only=True)

    def recoverable():
        doc = reader.read_query(lambda db: _load(db, optimization_id, expected_revision))
        if "verification_blob" in doc or (doc["status"] != "reconciliation_required" and not _interrupted(doc)):
            raise ValueError("Expected interrupted optimization")
        return doc

    initial = recoverable()
    # A crash during removal must leave the same owner and nonce recoverable.
    # Serialize removers through commit, without reserving SQLite during directory I/O.
    with file_lock(state.root / ".rsi-cleanup.lock"):
        doc = recoverable()
        if doc != initial:
            raise ValueError("Optimization changed before cleanup")
        _cleanup_interrupted(state, doc)
        with state.transaction() as db:
            if _load(db, optimization_id, expected_revision) != doc:
                raise ValueError("Optimization changed during cleanup")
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
        _verify_discriminator(state, discriminator)


def _verify_discriminator(state, discriminator):
    if (not isinstance(discriminator, dict) or discriminator.keys() != {"kind", "evidence_digest"}
            or not isinstance(discriminator["kind"], str) or discriminator["kind"] not in _DISCRIMINATORS):
        raise ValueError("Reopening a negative hypothesis requires a causal discriminator")
    blobs.verify_blob(state, _digest(discriminator["evidence_digest"]))


def _target(packet, proposal, scope, intervention_class):
    target = proposal.get("target", {})
    if not isinstance(target, dict) or ("target" in proposal and target.keys() != {"kind", "id"}):
        raise ValueError("Invalid artifact target")
    kind = proposal.get("artifact_kind", target.get("kind"))
    layer = proposal["layer"]
    digest = _digest(proposal.get("incumbent_digest"))
    allowed = {"workflow", "agent", "skill"} if layer in {"L1", "L3"} else {"file"}
    if layer == "L2" and intervention_class != "tool":
        allowed = {"skill"}
    if "artifact_kind" in proposal or target:
        if not isinstance(kind, str) or kind not in allowed or target.get("kind", kind) != kind:
            raise ValueError("Conflicting artifact kind or intervention layer")
        allowed = {kind}
    if allowed == {"file"}:
        return {"kind": "file", "id": _text(target.get("id"))}
    group = next((g for g in packet["incidents"] if g["cluster_key"] == proposal.get("cluster_key")), None)
    if not group:
        raise ValueError("Expected an admitted cluster")
    matches = {(k, (run.get("artifact_ids") or {}).get(digest)) for run in packet["runs"]
               if run["run_id"] in group["run_ids"] for k in allowed
               if incident_clusters.witnessed(run, k, digest, scope.get("node"))}
    if len(matches) != 1:
        raise ValueError("Conflicting or unwitnessed incumbent digest")
    kind, identity = matches.pop()
    if not identity or target.get("id", identity) != identity:
        raise ValueError("Unwitnessed artifact target")
    return {"kind": kind, "id": identity}


def _skill_source(packet, proposal, scope):
    group = next(g for g in packet["incidents"] if g["cluster_key"] == proposal["cluster_key"])
    sources = {run["skill_sources"][path][name]
               for run in packet["runs"] if run["run_id"] in group["run_ids"]
               for path in run["dispatched_leaves"] if not scope.get("node") or path == scope["node"]
               for name, digest in run["skill_digests"].get(path, {}).items() if digest == proposal["incumbent_digest"]}
    if len(sources) != 1:
        raise ValueError("Ambiguous witnessed Skill origin")
    return sources.pop()


def _proposal(packet, proposal):
    allowed = {"layer", "applicability_scope", "causal_signature", "intervention_class",
               "canonical_intervention", "hypothesis_key", "cluster_key", "incumbent_digest", "sibling_sweep",
               "causal_discriminator", "artifact_kind", "target"}
    if proposal.keys() - allowed:
        raise ValueError("Unexpected proposal fields")
    layer = proposal.get("layer")
    if not isinstance(layer, str) or layer not in INTERVENTION_LAYERS:
        raise ValueError("Expected exactly one intervention layer")
    scope = proposal.get("applicability_scope")
    if not isinstance(scope, dict) or not scope or scope.keys() - {"workflow", "node", "project"}:
        raise ValueError("Unsupported applicability scope")
    scope = {k: _text(v) for k, v in scope.items()}
    if scope.get("project", packet["project"]) != packet["project"]:
        raise ValueError("Invalid applicability scope")
    fields: dict = {k: _text(proposal.get(k)) for k in ("causal_signature", "intervention_class")}
    target = _target(packet, proposal, scope, fields["intervention_class"])
    fields["target"] = target
    change = _semantic(proposal.get("canonical_intervention"))
    if not change or not isinstance(change, str | dict):
        raise ValueError("Expected one canonical intervention")
    key = hypothesis_key(**fields, canonical_intervention=change, applicability_scope=scope)
    if proposal.get("hypothesis_key", key) != key:
        raise ValueError("Hypothesis identity mismatch")
    if target["kind"] == "skill":
        fields["skill_source"] = _skill_source(packet, proposal, scope)
    tool = fields["intervention_class"] == "tool"
    kind = "code_repair" if layer == "L4" or (layer == "L2" and tool) else "template_evolution"
    builder = {"builder_kind": kind, "execution_mode": "staged_no_advance", "isolation": "detached-worktree",
               "auto_accept": False, "final_accept": "human"}
    return {**fields, "artifact_kind": target["kind"], "layer": layer, "canonical_intervention": change, "applicability_scope": scope,
            "cluster_key": _digest(proposal.get("cluster_key")), "incumbent_digest": _digest(proposal.get("incumbent_digest")),
            "hypothesis_key": key, "sibling_sweep": _text(proposal.get("sibling_sweep")), "builder": builder,
            "causal_discriminator": proposal.get("causal_discriminator")}


def _decision_fields(state, packet, decision, read_projection):
    kind = decision.get("decision_kind")
    reason = decision.get("reason")
    if kind == "NoChange" and decision.keys() == {"decision_kind", "reason"}:
        if not isinstance(reason, str) or reason not in NO_CHANGE_REASONS:
            raise ValueError("Expected NoChange with a valid reason")
        return decision
    if kind != "RsiProposal" or decision.keys() != {"decision_kind", "proposal"} or not isinstance(decision["proposal"], dict):
        raise ValueError("Expected NoChange with a valid reason or one RsiProposal")
    fields = _proposal(packet, decision["proposal"])
    fields["evidence_refs"] = incident_clusters.verify_triage_evidence(
        state, packet, fields["cluster_key"], read_projection=read_projection)
    target = next(g for g in packet["incidents"] if g["cluster_key"] == fields["cluster_key"])
    fields.update(target_taxonomy=target["taxonomy"], target_family_key=target["family_key"])
    fields["failure_classes"] = sorted({item["taxonomy"] for item in packet["incidents"]})
    return {"decision_kind": kind, **fields}


def _record_decision(state, db, doc, fields):
    if doc["status"] not in {"reserved", "diagnosing"}:
        raise ValueError("Decision already recorded")
    if fields["decision_kind"] == "NoChange":
        return _save(db, doc, "no_change", **fields)
    _allowed(state, db, doc["project"], fields["hypothesis_key"], fields["causal_discriminator"])
    if doc["status"] == "reserved":
        doc = _save(db, doc, "diagnosing")
    return _save(db, doc, "proposed", **fields)


def record_triage_decision(state, *, optimization_id, expected_revision, decision_kind, read_projection, **decision):
    incident_clusters.require_projection_reader(read_projection)
    with state.connect() as db:
        doc = _load(db, optimization_id, expected_revision)
    packet = json.loads(blobs.get_blob(state, doc["packet_blob"]))
    fields = _decision_fields(state, packet, {"decision_kind": decision_kind, **decision}, read_projection)
    with state.transaction() as db:
        return _record_decision(state, db, _load(db, optimization_id, expected_revision), fields)


def triage_packet(state, *, packet, read_projection, project=None, policy=None):
    incident_clusters.require_projection_reader(read_projection)
    if policy is not None and not isinstance(policy, dict):
        raise ValueError("Expected a JSON policy object")
    policy = dict(policy or {})
    return _reserve(state, project or packet.get("project"), packet, policy, read_projection=read_projection)


def list_optimizations(state, *, project=None):
    def query(db):
        rows = db.execute("""SELECT document FROM optimizations WHERE id GLOB 'rsi:v1:*'
            AND (? IS NULL OR project=?) ORDER BY rowid DESC LIMIT ?""", (project, project, MAX_ROWS + 1))
        return incident_clusters.bounded_lists({"decisions": (json.loads(row) for row, in rows), "truncated": False})

    return State(state.root, read_only=True).read_query(query)


def optimization_history(state, *, optimization_id, after_revision=0, revision=None, limit=50, full=False):
    """Page immutable transitions, including intermediate saves in a single transaction."""
    prefix = _revision_prefix(optimization_id)
    if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
        raise ValueError("Expected 1 to 1000 revisions")
    if type(after_revision) is not int or not 0 <= after_revision < 2**63:
        raise ValueError("Invalid after_revision")
    if revision is not None and after_revision:
        raise ValueError("Select a revision or an after_revision cursor")
    exact = None if revision is None else prefix + _revision_suffix(revision)

    def query(db):
        db.execute("BEGIN")
        head = _load(db, optimization_id)
        if exact:
            rows = db.execute("SELECT id,project,document FROM optimizations WHERE id=?", (exact,))
        else:
            rows = db.execute("""SELECT id,project,document FROM optimizations
                WHERE id GLOB ? AND id>? ORDER BY id LIMIT ?""",
                (prefix + "*", prefix + f"{after_revision:019d}", limit + 1))
        page = {"optimization_id": optimization_id, "revisions": [], "next_after_revision": None, "truncated": False}
        remaining = MAX_OUTPUT_BYTES - len(canonical_json_bytes(page)) - 32
        for key, project, raw in rows:
            doc = json.loads(raw)
            if (doc.get("id") != optimization_id or project != head["project"] or doc.get("project") != project
                    or key != prefix + _revision_suffix(doc.get("revision")) or doc["revision"] > head["revision"]
                    or canonical_json_bytes(doc) != raw.encode()):
                raise ValueError("Invalid optimization history binding")
            entry = doc if full else {k: doc[k] for k in (
                "revision", "status", "evidence_kind", "improvement_objective", "winner_arm",
                "comparative_verdict", "decision_kind", "resolution", "assessment", "cluster_key",
                "candidate_digest", "selected_digest", "verification_blob", "adopted_at", "reverted_at",
                "split", "holdout_epoch", "dev_vs_holdout_gap",
            ) if k in doc}
            size = len(canonical_json_bytes(entry)) + 1
            # One full head can itself occupy 64 KiB. Always let the caller retrieve it.
            if page["revisions"] and (len(page["revisions"]) == limit or size > remaining):
                page.update(truncated=True, next_after_revision=page["revisions"][-1]["revision"])
                break
            page["revisions"].append(entry)
            remaining -= size
        return page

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
    deps: tuple[Path, ...] = ()


_SIGNED = ("source_paths", "artifact_kind", "target", "snapshot_blob", "incumbent_snapshot_blob", "bundle_meta", "applicability_scope")


def _sign(key, receipt):
    return hmac.digest(key, _encode(receipt), "sha256").hex()


def _valid_ledger(ledger):
    return (isinstance(ledger, dict) and ledger.keys() == {"incremental_cost", "avoided_failure"}
            and _finite_number(ledger["incremental_cost"])
            and isinstance(ledger["avoided_failure"], str) and bool(ledger["avoided_failure"].strip()))


def _preflight(replay, timeout):
    if not _finite_number(timeout) or timeout <= 0:
        raise ValueError("Expected a finite positive replay timeout")
    if not _finite_number(replay.delta_cost):
        raise ValueError("Expected a finite --delta-cost")
    if replay.ledger is not None:
        check_document_tree({"ledger": replay.ledger}, "Verification receipt")
        # Leave room for the signed bindings, verdict and all three child exit codes.
        if len(_encode(replay.ledger)) > MAX_OUTPUT_BYTES - 1024:
            raise ValueError("Ledger exceeds the signed receipt size limit")
        if not _valid_ledger(replay.ledger):
            raise ValueError("Expected a ledger with finite incremental_cost and non-empty avoided_failure")
    # Check both timedelta and datetime overflow without starting the lease.
    _lease_expiry(datetime.now(UTC), timeout)


def verify_candidate_in_subprocess(state, *, optimization_id, expected_revision, replay: CandidateReplay, timeout: float = 30):
    _preflight(replay, timeout)
    with state.connect() as db:
        doc = _load(db, optimization_id, expected_revision)
    if doc["status"] != "proposed":
        raise ValueError("Invalid proposal or incumbent binding")
    rsi_artifacts.require_confinement()
    with rsi_artifacts.freeze(state, doc, replay) as (frozen, pending):
        planned = {**doc, **frozen.bindings, "revision": expected_revision + 2}
        receipt = _receipt(planned, replay, dict.fromkeys(("before", "after", "control"), -2147483648), False)
        if len(canonical_json_bytes({**receipt, "verdict": "inconclusive", "signature": "0" * 64})) > MAX_OUTPUT_BYTES:
            raise ValueError("Bindings exceed the signed receipt size limit")
        with state.transaction() as db:
            building = _save(db, doc, "building")
            verifying = _save(db, building, "verifying", **frozen.bindings, **_lease(timeout))
            pending.publish(state, db)
    try:
        return _verify(state, verifying, replay, frozen, timeout)
    except BaseException:
        with state.transaction() as db:
            current = _load(db, optimization_id)
            if current["revision"] == verifying["revision"] and current["verification_owner"] == verifying["verification_owner"]:
                _save(db, current, "reconciliation_required", interrupted="verifying")
        raise


def _receipt(verifying, replay, codes, immutable):
    return {**{k: verifying[k] for k in _SIGNED}, "optimization_id": verifying["id"], "revision": verifying["revision"] + 1, "selected_digest": verifying["candidate_digest"],
               "incumbent_digest": verifying["incumbent_digest"], "verifier_digest": verifying["verifier_digest"],
               "exit_codes": codes, "child_process_isolated": True, "verifier_immutable": immutable,
               "reported_cost_complete": replay.reported_cost_complete, "delta_cost": replay.delta_cost,
               "path_b_authorized": replay.path_b_authorized, "ledger": replay.ledger}


def _verify(state, verifying, replay, artifacts, timeout):
    optimization_id = verifying["id"]
    codes = {}
    immutable = True
    with _scratch(state, verifying) as scratch:
        for phase in ("before", "after", "control"):
            codes[phase], unchanged = rsi_artifacts.replay_phase(state, scratch / phase, phase, artifacts, timeout)
            immutable &= unchanged and rsi_artifacts.read_file(replay.verifier) == artifacts.verifier
    receipt = _receipt(verifying, replay, codes, immutable)
    # Seal after child cleanup. A lost response can recover this exact receipt without rerunning.
    receipt["verdict"] = _verdict(receipt)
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
    return receipt.get("path_b_authorized") is True and _valid_ledger(ledger) and ledger["incremental_cost"] == delta


def _verdict(receipt):
    if receipt.get("reported_cost_complete") is not True:
        return "inconclusive"
    if receipt.get("child_process_isolated") is not True or receipt.get("verifier_immutable") is not True:
        return "rejected"
    if receipt.get("exit_codes") != {"before": 1, "after": 0, "control": 0}:
        return "rejected"
    delta = receipt.get("delta_cost")
    if not _finite_number(delta):
        return "inconclusive"
    return "eligible" if delta <= 0 or _valid_tradeoff(receipt, delta) else "rejected"


def _target_arm_digests(arm_pins: dict | None, target: dict) -> set[str]:
    if not isinstance(arm_pins, dict):
        return set()
    kind = target["kind"]
    target_id = target["id"]
    found: set[str] = set()
    inv = arm_pins.get("product_inventory")
    if kind == "workflow":
        if arm_pins.get("workflow_id") == target_id:
            val = arm_pins.get("workflow_digest")
            if isinstance(val, str) and re.fullmatch("[0-9a-f]{64}", val):
                found.add(val)
    elif kind == "agent" and isinstance(inv, dict):
        prefix = f"agent/{target_id}/"
        for k, val in inv.items():
            if isinstance(k, str) and k.startswith(prefix) and isinstance(val, str) and re.fullmatch("[0-9a-f]{64}", val):
                found.add(val)
    elif kind == "skill" and isinstance(inv, dict):
        val = inv.get(f"skill/{target_id}")
        if isinstance(val, str) and re.fullmatch("[0-9a-f]{64}", val):
            found.add(val)
    return found


def _comparison_status(
    receipt: dict,
    *,
    body: dict,
    target: dict,
    incumbent_digest: str,
    candidate_digest: str,
    improvement_objective: str,
) -> tuple[str, str | None, str]:
    binding = body.get("binding") or {}
    declared_obj = binding.get("improvement_objective")
    if declared_obj != improvement_objective:
        raise ValueError("Comparison archive improvement_objective must match predeclared objective")
    if incumbent_digest == candidate_digest:
        raise ValueError("Candidate digest must differ from incumbent digest")
    bundles = body.get("bundles") or {}
    inc_pins = bundles.get("incumbent")
    inc_digests = _target_arm_digests(inc_pins, target)
    challenger_digests: set[str] = set()
    for role in ("simplified", "proposed"):
        challenger_digests.update(_target_arm_digests(bundles.get(role), target))
    if target["kind"] == "skill" and not inc_digests and challenger_digests and isinstance(inc_pins, dict):
        wf_dig = inc_pins.get("workflow_digest")
        if isinstance(wf_dig, str) and re.fullmatch("[0-9a-f]{64}", wf_dig):
            inc_digests.add(wf_dig)
    if incumbent_digest not in inc_digests:
        raise ValueError("Comparison archive incumbent identity does not match incumbent_digest")
    if candidate_digest not in challenger_digests:
        raise ValueError("Comparison archive does not contain candidate_digest")
    if candidate_digest in inc_digests:
        raise ValueError("Candidate digest matches unchanged incumbent artifact")
    winner = receipt.get("winner_arm")
    verdict = str(receipt.get("comparative_verdict") or "inconclusive")
    allowed_wins = _OBJECTIVE_WINS[improvement_objective]
    if verdict == "inconclusive":
        return "inconclusive", winner, verdict
    if winner not in ("simplified", "proposed") or verdict not in allowed_wins:
        return "rejected", winner, verdict
    host_passed = receipt.get("status") == "passed"
    if len(bundles) == 2:
        if not host_passed:
            return "rejected", winner, verdict
    elif len(bundles) == 3:
        non_writer_win = (
            binding.get("writer_arm") in ("simplified", "proposed")
            and binding["writer_arm"] != winner
        )
        if not (host_passed or non_writer_win):
            return "rejected", winner, verdict
    else:
        return "rejected", winner, verdict
    winner_pins = receipt.get("winner_arm_digests") or bundles.get(winner)
    if candidate_digest not in _target_arm_digests(winner_pins, target):
        return "rejected", winner, verdict
    arm_sum = (receipt.get("arm_summaries") or {}).get(winner) or {}
    if (
        arm_sum.get("controls_intact") is not True
        or arm_sum.get("violations") != 0
        or arm_sum.get("fabricated_allegations") != 0
        or arm_sum.get("completed") != arm_sum.get("scheduled")
    ):
        return "rejected", winner, verdict
    deltas = receipt.get("paired_deltas") or {}
    primary_key = "S-I" if winner == "simplified" else "P-I"
    primary = deltas.get(primary_key) or {}
    if primary.get("protected_regressions") or primary.get("verdict") not in allowed_wins:
        return "rejected", winner, verdict
    if improvement_objective == "simplification":
        narrowed_surface = (
            isinstance(inc_pins, dict)
            and isinstance(winner_pins, dict)
            and not template_forge_eval._covers(inc_pins, winner_pins)
        )
        structural_reduction = (
            primary.get("prompt_bytes", 0) < 0
            or primary.get("nodes", 0) < 0
            or narrowed_surface
        )
        if not (primary.get("prompt_bytes", 0) <= 0 and primary.get("nodes", 0) <= 0 and structural_reduction):
            return "rejected", winner, verdict
    if improvement_objective == "efficiency" and not (
        primary.get("cost_micros", 0) < 0
        and primary.get("nodes", 0) <= 0
    ):
        return "rejected", winner, verdict
    if improvement_objective == "capability" and verdict != "quality_gain":
        return "rejected", winner, verdict
    if improvement_objective == "reliability" and verdict != "reliability_gain":
        return "rejected", winner, verdict
    if winner == "proposed" and "P-S" in deltas:
        ps = deltas["P-S"]
        if ps.get("protected_regressions") or ps.get("verdict") not in _COMPARISON_WINS:
            return "rejected", winner, verdict
    return "eligible", winner, verdict


def _is_split_custody_record(prior: dict) -> bool:
    return any(
        k in prior
        for k in ("split", "holdout_epoch", "max_holdout_queries", "holdout_input_limits", "case_input_digests")
    )


def _prior_case_digests(state: State, db, prior: dict, *, strict: bool = False) -> list[str]:
    if "case_input_digests" in prior:
        digests = prior["case_input_digests"]
        if (
            not isinstance(digests, list)
            or not digests
            or any(not isinstance(d, str) or not re.fullmatch("[0-9a-f]{64}", d) for d in digests)
        ):
            raise ValueError("Unverifiable historical holdout custody record: malformed case_input_digests")
        return list(digests)
    prior_blob = prior.get("comparison_archive_blob")
    if isinstance(prior_blob, str) and re.fullmatch("[0-9a-f]{64}", prior_blob):
        try:
            prior_archive = json.loads(blobs.get_blob(state, prior_blob, db=db))
            cases = prior_archive["body"]["binding"].get("cases", [])
            digests = [c["input_digest"] for c in cases]
        except Exception as err:
            if strict:
                raise ValueError("Unverifiable historical holdout custody record: unreadable archive") from err
            return []
        if (
            not isinstance(digests, list)
            or (strict and not digests)
            or any(not isinstance(d, str) or not re.fullmatch("[0-9a-f]{64}", d) for d in digests)
        ):
            if strict:
                raise ValueError("Unverifiable historical holdout custody record: malformed archive cases")
            return []
        return digests
    if strict:
        raise ValueError("Unverifiable historical holdout custody record: missing archive digest")
    return []


def verify_comparison_optimization(
    state: State,
    *,
    project: str,
    target: dict,
    improvement_objective: str,
    incumbent_digest: str,
    candidate_digest: str,
    archive_bytes: bytes,
    trust_key: bytes | None = None,
    trusted_archive_sha256: str | None = None,
    applicability_scope: dict | None = None,
    opportunity_key: str | None = None,
    causal_discriminator: dict | None = None,
    max_holdout_queries: int | None = None,
    dev_optimization_id: str | None = None,
    dev_receipt_sha256: str | None = None,
) -> dict:
    """Authenticate a 2-arm or 3-arm template_forge_eval archive for positive/unhobbling custody."""
    if state.read_only:
        raise ValueError("Cannot verify comparison optimization on read-only state")
    state.project(project)
    if (not isinstance(target, dict) or target.keys() != {"kind", "id"}
            or target["kind"] not in _COMPARISON_TARGET_KINDS):
        raise ValueError("Invalid comparison target")
    target_norm = {"kind": target["kind"], "id": _text(target["id"])}
    if improvement_objective not in IMPROVEMENT_OBJECTIVES:
        raise ValueError(f"Unsupported improvement_objective: {improvement_objective}")
    inc_digest = _digest(incumbent_digest)
    cand_digest = _digest(candidate_digest)
    if inc_digest == cand_digest:
        raise ValueError("Candidate digest must differ from incumbent digest")
    scope = dict(applicability_scope or {"project": project})
    if scope.keys() - {"workflow", "node", "project"} or scope.get("project", project) != project:
        raise ValueError("Invalid applicability scope")
    scope = {k: _text(v) for k, v in scope.items()}
    opp_key = _digest(opportunity_key) if opportunity_key is not None else None
    if max_holdout_queries is not None and (type(max_holdout_queries) is not int or max_holdout_queries < 1):
        raise ValueError("max_holdout_queries must be a positive integer")
    if dev_optimization_id is not None and (
        not isinstance(dev_optimization_id, str) or not re.fullmatch("rsi:v1:[0-9a-f]{64}", dev_optimization_id)
    ):
        raise ValueError("Invalid dev_optimization_id")
    dev_receipt_pin = _digest(dev_receipt_sha256) if dev_receipt_sha256 is not None else None

    body = template_forge_eval._authenticate(
        archive_bytes, None, key=trust_key, trusted_sha256=trusted_archive_sha256,
    )
    archive_sha = sha256_bytes(archive_bytes)
    host_receipt = template_forge_eval._host_receipt(body, archive_sha)
    verdict_status, winner_arm, comp_verdict = _comparison_status(
        host_receipt,
        body=body,
        target=target_norm,
        incumbent_digest=inc_digest,
        candidate_digest=cand_digest,
        improvement_objective=improvement_objective,
    )

    binding = body.get("binding") or {}
    bundles = body.get("bundles") or {}
    split = binding.get("split")
    holdout_epoch = binding.get("holdout_epoch")
    manifest_max_q = binding.get("max_holdout_queries")
    if split != "sealed_holdout" and (dev_optimization_id is not None or dev_receipt_pin is not None):
        raise ValueError("Dev comparison provenance reference requires split='sealed_holdout'")
    raw_digests = [c["input_digest"] for c in binding.get("cases", [])]
    if split == "sealed_holdout" and len(raw_digests) != len(set(raw_digests)):
        raise ValueError("Duplicate case input_digest in sealed_holdout comparison")
    case_input_digests = sorted(set(raw_digests))

    cand_role = None
    if winner_arm in ("simplified", "proposed") and cand_digest in _target_arm_digests(bundles.get(winner_arm), target_norm):
        cand_role = winner_arm
    else:
        for role in ("proposed", "simplified"):
            if cand_digest in _target_arm_digests(bundles.get(role), target_norm):
                cand_role = role
                break
    arm_summaries = host_receipt.get("arm_summaries") or {}
    cand_quality = (
        float(arm_summaries[cand_role]["quality"])
        if cand_role is not None and cand_role in arm_summaries
        else None
    )

    h_key = hypothesis_key(
        causal_signature=f"comparison:{improvement_objective}",
        target=target_norm,
        intervention_class=improvement_objective,
        canonical_intervention={
            "evidence_kind": "comparison",
            "improvement_objective": improvement_objective,
            "incumbent_digest": inc_digest,
            "candidate_digest": cand_digest,
        },
        applicability_scope=scope,
    )
    oid = "rsi:v1:" + canonical_sha256([
        project, "comparison", target_norm["kind"], target_norm["id"],
        improvement_objective, inc_digest, cand_digest, archive_sha,
    ])

    with state.transaction() as db:
        if db.execute("SELECT 1 FROM optimizations WHERE id=?", (oid,)).fetchone():
            raise ValueError("Comparison optimization already recorded")
        head = _head(db, {"project": project, "artifact_kind": target_norm["kind"], "target": target_norm})
        if head and head["selected_digest"] != inc_digest:
            raise ValueError("Incumbent changed since comparison")
        _allowed(state, db, project, h_key, causal_discriminator)

        prior_rows = db.execute(
            """SELECT document FROM optimizations
               WHERE project=? AND id GLOB 'rsi:v1:*'
                 AND json_extract(document,'$.evidence_kind')='comparison'
                 AND json_extract(document,'$.artifact_kind')=?
                 AND json_extract(document,'$.target.id')=?
               ORDER BY rowid DESC""",
            (project, target_norm["kind"], target_norm["id"]),
        ).fetchall()
        prior_docs = [json.loads(raw_prior) for (raw_prior,) in prior_rows]

        # Enforce split isolation across sealed_holdout vs dev/unlabeled comparisons for the same target.
        prior_holdout_digests: set[str] = set()
        prior_non_holdout_digests: set[str] = set()
        for prior in prior_docs:
            prior_split = prior.get("split")
            if ("split" in prior and prior_split is None) or prior_split not in (None, "dev", "sealed_holdout"):
                raise ValueError("Unverifiable historical holdout custody record: invalid split")
            has_holdout_meta = any(
                k in prior for k in ("holdout_epoch", "max_holdout_queries", "holdout_input_limits")
            )
            if prior_split != "sealed_holdout" and has_holdout_meta:
                raise ValueError("Unverifiable historical holdout custody record: inconsistent holdout metadata")
            strict_prior = _is_split_custody_record(prior) or (split == "sealed_holdout")
            p_digests = _prior_case_digests(state, db, prior, strict=strict_prior)
            if prior_split == "sealed_holdout":
                prior_holdout_digests.update(p_digests)
            else:
                prior_non_holdout_digests.update(p_digests)

        if split == "sealed_holdout":
            contaminated = sorted(set(case_input_digests) & prior_non_holdout_digests)
            if contaminated:
                raise ValueError(
                    "holdout_split_contamination: sealed_holdout comparison reuses "
                    f"{len(contaminated)} case input digest(s) previously evaluated outside sealed_holdout"
                )
        else:
            contaminated = sorted(set(case_input_digests) & prior_holdout_digests)
            if contaminated:
                raise ValueError(
                    "holdout_split_contamination: non-holdout comparison cannot reuse "
                    f"{len(contaminated)} sealed_holdout case input digest(s)"
                )

        split_meta: dict = {}
        if split is not None:
            split_meta["split"] = split
            split_meta["case_input_digests"] = case_input_digests
            if cand_quality is not None:
                split_meta["candidate_quality"] = cand_quality
            if split == "sealed_holdout":
                if manifest_max_q is not None and max_holdout_queries is not None:
                    current_budget = min(manifest_max_q, max_holdout_queries)
                elif max_holdout_queries is not None:
                    current_budget = max_holdout_queries
                elif manifest_max_q is not None:
                    current_budget = manifest_max_q
                else:
                    current_budget = DEFAULT_MAX_HOLDOUT_QUERIES
                if holdout_epoch is not None:
                    split_meta["holdout_epoch"] = holdout_epoch

                seen_archives: dict[str, set[str]] = {d: set() for d in case_input_digests}
                effective_limits: dict[str, int] = dict.fromkeys(case_input_digests, current_budget)
                for prior in prior_docs:
                    if prior.get("split") != "sealed_holdout":
                        continue
                    prior_archive_sha = prior.get("comparison_archive_blob")
                    if not isinstance(prior_archive_sha, str) or not re.fullmatch("[0-9a-f]{64}", prior_archive_sha):
                        raise ValueError("Unverifiable historical holdout custody record: missing archive digest")
                    prior_digests = set(_prior_case_digests(state, db, prior, strict=True))
                    prior_default_limit = prior.get("max_holdout_queries")
                    if prior_default_limit is None:
                        prior_default_limit = DEFAULT_MAX_HOLDOUT_QUERIES
                    elif type(prior_default_limit) is not int or prior_default_limit < 1:
                        raise ValueError("Unverifiable historical holdout custody record: invalid max_holdout_queries")
                    has_input_limits = "holdout_input_limits" in prior
                    prior_input_limits = prior.get("holdout_input_limits")
                    if has_input_limits and (
                        not isinstance(prior_input_limits, dict)
                        or any(
                            not isinstance(k, str) or not re.fullmatch("[0-9a-f]{64}", k) or type(v) is not int or v < 1
                            for k, v in prior_input_limits.items()
                        )
                        or set(prior_input_limits.keys()) != prior_digests
                    ):
                        raise ValueError("Unverifiable historical holdout custody record: invalid holdout_input_limits")
                    for digest_item in case_input_digests:
                        if digest_item in prior_digests:
                            item_limit = (
                                prior_input_limits[digest_item]
                                if has_input_limits and isinstance(prior_input_limits, dict)
                                else prior_default_limit
                            )
                            effective_limits[digest_item] = min(effective_limits[digest_item], item_limit)
                            if prior_archive_sha != archive_sha:
                                seen_archives[digest_item].add(prior_archive_sha)

                exhausted = sorted(
                    d for d in case_input_digests if len(seen_archives[d]) >= effective_limits[d]
                )
                if exhausted:
                    strictest = min(effective_limits[d] for d in exhausted)
                    raise ValueError(
                        f"holdout_budget_exhausted: sealed_holdout query budget ({strictest}) exceeded for "
                        f"{len(exhausted)} case input digest(s); rotate to a fresh holdout_epoch"
                    )
                split_meta["max_holdout_queries"] = current_budget
                split_meta["holdout_input_limits"] = effective_limits

                # Derive dev_vs_holdout_gap strictly from an authenticated dev comparison record.
                matched_dev: dict | None = None
                explicit_ref = dev_optimization_id is not None or dev_receipt_pin is not None
                if dev_optimization_id is not None:
                    row = db.execute(
                        "SELECT document FROM optimizations WHERE id=? AND project=?",
                        (dev_optimization_id, project),
                    ).fetchone()
                    if not row:
                        raise ValueError("Unknown dev_optimization_id")
                    matched_dev = json.loads(row[0])
                elif dev_receipt_pin is not None:
                    matched_dev = next(
                        (p for p in prior_docs if p.get("verification_blob") == dev_receipt_pin),
                        None,
                    )
                    if matched_dev is None:
                        raise ValueError("Unknown dev_receipt_sha256")
                else:
                    for prior in prior_docs:
                        if (
                            prior.get("split") == "dev"
                            and prior.get("improvement_objective") == improvement_objective
                            and prior.get("incumbent_digest") == inc_digest
                            and prior.get("candidate_digest") == cand_digest
                            and prior.get("applicability_scope") == scope
                            and set(_prior_case_digests(state, db, prior)).isdisjoint(case_input_digests)
                        ):
                            matched_dev = prior
                            break

                if matched_dev is not None:
                    dev_digests = set(_prior_case_digests(state, db, matched_dev))
                    if (
                        matched_dev.get("project") != project
                        or matched_dev.get("evidence_kind") != "comparison"
                        or matched_dev.get("split") != "dev"
                        or matched_dev.get("target") != target_norm
                        or matched_dev.get("improvement_objective") != improvement_objective
                        or matched_dev.get("incumbent_digest") != inc_digest
                        or matched_dev.get("candidate_digest") != cand_digest
                        or matched_dev.get("applicability_scope") != scope
                        or (dev_receipt_pin is not None and matched_dev.get("verification_blob") != dev_receipt_pin)
                        or not dev_digests.isdisjoint(case_input_digests)
                    ):
                        raise ValueError("Dev comparison provenance does not match authenticated dev comparison")
                    _, dev_signed = _authenticate_comparison(state, matched_dev, cand_digest, db=db)
                    dev_q = dev_signed.get("candidate_quality")
                    if not isinstance(dev_q, int | float) or isinstance(dev_q, bool) or not math.isfinite(dev_q):
                        if explicit_ref:
                            raise ValueError("Authenticated dev comparison lacks candidate_quality")
                    elif cand_quality is not None:
                        split_meta["dev_optimization_id"] = matched_dev["id"]
                        split_meta["dev_receipt_sha256"] = matched_dev["verification_blob"]
                        split_meta["dev_vs_holdout_gap"] = float(dev_q) - cand_quality

        receipt_payload = {
            "evidence_kind": "comparison",
            "optimization_id": oid,
            "project": project,
            "artifact_kind": target_norm["kind"],
            "target": target_norm,
            "improvement_objective": improvement_objective,
            "applicability_scope": scope,
            "hypothesis_key": h_key,
            "incumbent_digest": inc_digest,
            "selected_digest": cand_digest,
            "comparison_archive_blob": archive_sha,
            "comparison_manifest_sha256": host_receipt["comparison_manifest_sha256"],
            "winner_arm": winner_arm,
            "comparative_verdict": comp_verdict,
            "verdict": verdict_status,
            "revision": 1,
            **split_meta,
        }
        key = secrets.token_bytes(32)
        signed = {**receipt_payload, "signature": _sign(key, receipt_payload)}
        signed_bytes = _encode(signed)
        receipt_blob = sha256_bytes(signed_bytes)
        key_blob = sha256_bytes(key)

        doc = {
            "id": oid,
            "project": project,
            "evidence_kind": "comparison",
            "artifact_kind": target_norm["kind"],
            "target": target_norm,
            "improvement_objective": improvement_objective,
            "applicability_scope": scope,
            "hypothesis_key": h_key,
            "causal_signature": f"comparison:{improvement_objective}",
            "intervention_class": improvement_objective,
            "incumbent_digest": inc_digest,
            "candidate_digest": cand_digest,
            "winner_arm": winner_arm,
            "comparative_verdict": comp_verdict,
            "comparison_archive_blob": archive_sha,
            "comparison_manifest_sha256": host_receipt["comparison_manifest_sha256"],
            "verification_blob": receipt_blob,
            "key_blob": key_blob,
            "opportunity_key": opp_key,
            "causal_discriminator": causal_discriminator,
            "execution_authorized": False,
            "status": verdict_status,
            "revision": 1,
            **split_meta,
        }
        blobs.put_blob(state, archive_bytes, "application/json", db=db)
        blobs.put_blob(state, signed_bytes, "application/json", db=db)
        blobs.put_blob(state, key, db=db)
        encoded = _encode(doc).decode()
        db.execute("INSERT INTO optimizations VALUES (?,?,?)", (oid, project, encoded))
        _archive(db, doc, encoded)
    return {**doc, "verification_receipt": signed}


def _authenticate_comparison(state: State, doc: dict, selected: str, *, db=None) -> tuple[str, dict]:
    if (
        doc.get("status") not in {"eligible", "rejected", "inconclusive", "verifying"}
        or "verification_blob" not in doc
        or "comparison_archive_blob" not in doc
        or type(doc.get("revision")) is not int
        or doc["revision"] < 1
    ):
        raise ValueError("Invalid comparison verification receipt or state")
    signed = json.loads(blobs.get_blob(state, doc["verification_blob"], db=db))
    if canonical_sha256(signed) != doc["verification_blob"]:
        raise ValueError("Invalid comparison verification receipt or state")
    receipt = signed.copy()
    signature = _digest(receipt.pop("signature", None))
    if not hmac.compare_digest(_sign(blobs.get_blob(state, doc["key_blob"], db=db), receipt), signature):
        raise ValueError("Invalid comparison verification signature")
    expected = {
        "evidence_kind": "comparison",
        "optimization_id": doc["id"],
        "project": doc["project"],
        "artifact_kind": doc["artifact_kind"],
        "target": doc["target"],
        "improvement_objective": doc["improvement_objective"],
        "applicability_scope": doc["applicability_scope"],
        "hypothesis_key": doc["hypothesis_key"],
        "incumbent_digest": doc["incumbent_digest"],
        "selected_digest": selected,
        "comparison_archive_blob": doc["comparison_archive_blob"],
        "comparison_manifest_sha256": doc["comparison_manifest_sha256"],
        "winner_arm": doc.get("winner_arm"),
        "comparative_verdict": doc.get("comparative_verdict"),
        "revision": doc["revision"],
    }
    for opt_key in _SPLIT_META_KEYS:
        if opt_key in doc:
            expected[opt_key] = doc[opt_key]
    if (
        selected != doc["candidate_digest"]
        or doc.get("evidence_kind") != "comparison"
        or doc.get("artifact_kind") not in _COMPARISON_TARGET_KINDS
        or receipt.keys() != expected.keys() | {"verdict"}
        or any(receipt.get(k) != v for k, v in expected.items())
    ):
        raise ValueError("Comparison verification receipt binding mismatch")
    if "dev_vs_holdout_gap" in doc and (
        "dev_receipt_sha256" not in doc or "dev_optimization_id" not in doc
    ):
        raise ValueError("Comparison verification receipt missing dev provenance binding")
    archive_bytes = blobs.get_blob(state, doc["comparison_archive_blob"], db=db)
    body = template_forge_eval._authenticate(archive_bytes, None, trusted_sha256=doc["comparison_archive_blob"])
    replayed = template_forge_eval._host_receipt(body, doc["comparison_archive_blob"])
    if (
        replayed["comparison_manifest_sha256"] != doc["comparison_manifest_sha256"]
        or doc.get("split") != (body.get("binding") or {}).get("split")
        or doc.get("holdout_epoch") != (body.get("binding") or {}).get("holdout_epoch")
    ):
        raise ValueError("Comparison verification receipt binding mismatch")
    status, winner_arm, comp_verdict = _comparison_status(
        replayed,
        body=body,
        target=doc["target"],
        incumbent_digest=doc["incumbent_digest"],
        candidate_digest=selected,
        improvement_objective=doc["improvement_objective"],
    )
    if (
        status != receipt.get("verdict")
        or (doc["status"] != "verifying" and doc["status"] != status)
        or winner_arm != receipt.get("winner_arm")
        or comp_verdict != receipt.get("comparative_verdict")
    ):
        raise ValueError("Comparison verification verdict mismatch")
    return status, signed


def _authenticate(state, doc, selected):
    if doc.get("evidence_kind") == "comparison":
        return _authenticate_comparison(state, doc, selected)
    if doc["status"] not in {"verifying", "eligible"} or "verification_blob" not in doc:
        raise ValueError("Invalid verification receipt or state")
    signed = json.loads(blobs.get_blob(state, doc["verification_blob"]))
    if canonical_sha256(signed) != doc["verification_blob"]:
        raise ValueError("Invalid verification receipt or state")
    receipt = signed.copy()
    signature = _digest(receipt.pop("signature", None))
    if not hmac.compare_digest(_sign(blobs.get_blob(state, doc["key_blob"]), receipt), signature):
        raise ValueError("Invalid verification signature")
    expected = {**{k: doc[k] for k in _SIGNED}, "optimization_id": doc["id"], "selected_digest": selected, "incumbent_digest": doc["incumbent_digest"],
                "verifier_digest": doc["verifier_digest"], "revision": doc["revision"] - int(doc["status"] == "eligible")}
    if selected != doc["candidate_digest"] or any(receipt.get(k) != v for k, v in expected.items()):
        raise ValueError("Verification receipt binding mismatch")
    rsi_artifacts.authenticate(state, doc)
    verdict = _verdict(receipt)
    if receipt.get("verdict") != verdict:
        raise ValueError("Verification verdict mismatch")
    return verdict, signed


def verification_receipt(state, *, optimization_id, expected_revision):
    """Recover the signed handoff after losing the verifier output."""
    doc = state.read_query(lambda db: _load(db, optimization_id, expected_revision))
    if "verification_blob" not in doc:
        raise ValueError(f"No sealed verification receipt. {_custody_hint(doc.get('id') or optimization_id, include_receipt=False)}")
    _, signed = _authenticate(state, doc, doc["candidate_digest"])
    return signed


def _head(db, doc):
    # Active rows form a stack. A revert removes exactly one owner, even for a reused digest.
    row = db.execute("""SELECT document FROM optimizations WHERE project=? AND id GLOB 'rsi:v1:*'
        AND json_extract(document,'$.artifact_kind')=? AND json_extract(document,'$.target.id')=? AND json_extract(document,'$.adopted_at') IS NOT NULL
        ORDER BY json_extract(document,'$.reverted_at') IS NULL DESC,
                 json_extract(document,'$.reverted_at') DESC, json_extract(document,'$.selection_depth') DESC,
                 json_extract(document,'$.adopted_at') DESC LIMIT 1""",
        (doc["project"], doc["artifact_kind"], doc["target"]["id"])).fetchone()
    return json.loads(row[0]) if row else None


def _require_head(db, doc):
    head = _head(db, doc)
    if (doc["status"] not in _ACTIVE or not head
            or any(head.get(k) != doc.get(k) for k in ("id", "revision", "selected_digest", "previous_optimization_id"))):
        raise ValueError(
            "Expected an active adoption, candidate may have been superseded. "
            f"{_custody_hint(doc.get('id'), revision=doc.get('revision'), include_receipt='verification_blob' in doc)}"
        )


def _approve(state, db, doc, activation):
    head = _head(db, doc)
    if head and head["selected_digest"] != doc["incumbent_digest"]:
        raise ValueError(
            "Incumbent changed since proposal. "
            f"{_custody_hint(doc.get('id'), revision=doc.get('revision'), include_receipt='verification_blob' in doc)}"
        )
    previous = head if head and head["status"] in _ACTIVE else None
    _allowed(state, db, doc["project"], doc["hypothesis_key"], doc["causal_discriminator"])
    return _save(db, doc, "adopted", selected_digest=doc["candidate_digest"], operator_approved=True, adopted_at=now(),
                 **activation,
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
    if canonical_sha256(promotion.verification_receipt) != doc.get("verification_blob"):
        raise ValueError("Invalid verification receipt or state")
    status, _ = _authenticate(state, doc, _digest(promotion.selected_digest))
    approve = status == "eligible" and promotion.operator_approved is True
    activation = ({} if doc.get("evidence_kind") == "comparison" else rsi_artifacts.activation(state, doc)) if approve else None
    with state.transaction() as db:
        current = _load(db, optimization_id, expected_revision)
        if current["status"] == "verifying":
            current = _save(db, current, status)
        if activation is not None:
            return _approve(state, db, current, activation)
        return current


def assess_adoption(state, *, optimization_id, read_projection, read_oracle, after_runs=None):
    incident_clusters.require_projection_reader(read_projection)
    with state.connect() as db:
        doc = _load(db, optimization_id)
        _require_head(db, doc)
    metrics = incident_clusters.adoption_metrics(state, doc, after_runs, read_projection)
    prospective = eval_ledger.bound_summary(state, project=doc["project"], optimization_id=optimization_id,
                                             read_oracle=read_oracle)
    status = doc["status"]
    assessment = "insufficient_exposure"
    if metrics["target_recurrences"] > 0:
        status, assessment = "demotion_recommended", "recurrence"
    elif metrics["target_evaluable"]:
        assessment = "clean"
        if status != "demotion_recommended":
            status = "observed"
    if metrics["new_quality_escapes"]:
        status = "demotion_recommended"
        if metrics["measurement_scope"] == "observed_runs":
            assessment = "quality_escape"
    with state.transaction() as db:
        current = _load(db, optimization_id, doc["revision"])
        _require_head(db, current)
        result = _save(db, current, status, assessment=assessment, **metrics)
    return {**result, "prospective_ledger": prospective} if prospective else result


def revert_adoption(state, *, optimization_id, expected_revision, reason):
    reason = _text(reason)
    if len(canonical_json_bytes(reason)) > 2048 + 2:  # Include the two JSON string delimiters.
        raise ValueError("Revert reason exceeds 2048 bytes after JSON escaping")
    with state.connect() as db:
        doc = _load(db, optimization_id, expected_revision)
        _require_head(db, doc)
    activation = {} if doc.get("evidence_kind") == "comparison" else rsi_artifacts.activation(state, doc, revert=True)
    with state.transaction() as db:
        doc = _load(db, optimization_id, expected_revision)
        _require_head(db, doc)
        # The signed receipt retains the source paths. A reverted selection no longer owns a verifier.
        for key in ("source_paths", "verification_owner", "verification_started_at", "verification_lease_expires_at"):
            doc.pop(key, None)
        reverted = _save(db, doc, "reverted", reason=reason, reverted_at=now(),
                         selected_digest=doc["incumbent_digest"], **activation)
        head = _head(db, doc)
        if (not head or head["selected_digest"] != reverted["selected_digest"]
                or (head["id"] if head["status"] in _ACTIVE else None) != doc.get("previous_optimization_id")):
            raise ValueError("Selection predecessor mismatch")
        return reverted
