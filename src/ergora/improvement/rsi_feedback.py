"""Append-only operator quality evidence tied to verified run snapshots."""

import json
import re
from functools import cache
from pathlib import Path

from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.storage import assets, blobs
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_ROWS
from ergora.storage.git import GitMaterials
from ergora.storage.state import State, now

KINDS = ("false_approval", "escaped_defect", "false_positive", "operator_rejection")
_SETTLED = {"completed", "failed", "aborted", "awaiting_acceptance"}
_PREFIX = "rsi:feedback:v1:"


def _rows(db, rid):
    rows = db.execute("""SELECT id, project, document FROM optimizations WHERE id GLOB 'rsi:feedback:v1:*'
        AND json_extract(document,'$.run_id')=? ORDER BY id LIMIT ?""", (rid, MAX_ROWS + 1)).fetchall()
    if len(rows) > MAX_ROWS:
        raise ValueError("Feedback inventory exceeds inspection limit")
    return [tuple(row) for row in rows]


def inventory(db, rid):
    return canonical_sha256(_rows(db, rid))


def _execution(db, project, rid):
    row = db.execute("""SELECT status, fencing_epoch, json_extract(document,'$.round'),
        json_extract(document,'$.node_states'),
        coalesce((SELECT max(seq) FROM autopilot_events WHERE run_id=? AND
            (event IN ('failed_leaves_retried','round_started','leaf_dispatched','leaf_completed','leaf_failed',
                       'decision_recorded','run_completed','run_aborted','run_stopped','run_expired','run_failed')
             OR (event='checkpoint_updated' AND json_extract(document,'$.details.released_paused_checkpoint')=1))), 0)
        FROM autopilot_runs WHERE project=? AND run_id=?""", (rid, project, rid)).fetchone()
    if not row:
        raise ValueError("Feedback requires a settled run in the selected project")
    status, epoch, number, nodes, seq = row
    attempts = {path: node.get("last_run_id") for path, node in json.loads(nodes or "{}").items()}
    return {"run_id": rid, "project": project, "status": status, "round": number or 0,
            "attempts_sha256": canonical_sha256(attempts), "latest_seq": seq}, epoch


def _fence(db, project, rid):
    fence, epoch = _execution(db, project, rid)
    if fence["status"] not in _SETTLED:
        raise ValueError("Feedback requires a settled run in the selected project")
    return fence, epoch


def _snapshot(state, project, rid, reader, projection=None):
    fence, epoch = state.read_query(lambda db: _fence(db, project, rid))
    if projection is None:
        projection = reader(state, rid, project=project)
    if (projection["completeness"] != "verified" or projection.get("status") != fence["status"]
            or projection.get("fencing_epoch") != epoch
            or projection.get("project") != project or projection.get("run_id") != rid):
        raise ValueError("Feedback requires verified original receipts")
    if state.read_query(lambda db: _fence(db, project, rid))[0] != fence:
        raise ValueError("Feedback run snapshot changed")
    # Epoch guards this read. Operator metadata changes it without changing the evidence.
    original = {k: v for k, v in projection.items() if k != "fencing_epoch"}
    return {"fence": fence, "projection_sha256": canonical_sha256(original)}, original


def _guard(projection, kind, leaf):
    verdicts = projection["outcome"].get("verdicts") or {}
    if leaf is not None and leaf not in projection["dispatched_leaves"]:
        raise ValueError("Feedback leaf was not dispatched")
    selected = [verdicts.get(leaf)] if leaf else list(verdicts.values())
    status = projection["status"]
    allowed = {"false_approval": "approve" in selected, "false_positive": "request-changes" in selected,
               "escaped_defect": status == "completed" or "approve" in selected,
               "operator_rejection": status in ("aborted", "awaiting_acceptance")}
    if not allowed.get(kind):
        raise ValueError("Feedback kind contradicts the verified verdict or status")
    return verdicts


def _commit(state, project, commit):
    git = GitMaterials(Path(state.project(project)["repo"]))
    object_format = git.read("rev-parse", "--show-object-format").strip()
    length = {b"sha1": 40, b"sha256": 64}.get(object_format)
    if not isinstance(commit, str) or len(commit) != length or not re.fullmatch(r"[0-9a-f]+", commit):
        raise ValueError("Expected a full Git commit ID")
    if git.read("cat-file", "-t", commit).strip() != b"commit":
        raise ValueError("Evidence object must be a commit")
    return git.read("cat-file", "commit", commit)


def _evidence(state, options, reader):
    file, run, commit = (options.get("evidence_" + name) for name in ("file", "run", "commit"))
    if sum(v is not None for v in (file, run, commit)) != 1:
        raise ValueError("Expected exactly one feedback evidence source")
    if file is not None:
        raw = assets.read_regular_bytes(Path(file), max_bytes=1_048_576, reject_symlink_ancestors=True)
        if not raw:
            raise ValueError("Empty feedback evidence")
        return {"kind": "file"}, raw
    if commit is not None:
        return {"kind": "commit", "commit": commit}, _commit(state, options["project"], commit)
    if run == options["run_id"]:
        raise ValueError("Feedback oracle must be a distinct run")
    snapshot, projection = _snapshot(state, options["project"], run, reader)
    return {"kind": "run", "snapshot": snapshot}, canonical_json_bytes(projection)


def _identity(doc):
    return tuple(doc[k] for k in ("project", "run_id", "leaf", "kind", "defect_class", "snapshot"))


def _validate(options):
    defect = options.get("defect_class")
    summary = options.get("summary")
    if not isinstance(defect, str) or len(defect) > 128 or not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", defect):
        raise ValueError("Expected a snake_case defect class")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 512:
        raise ValueError("Expected a nonempty feedback summary up to 512 characters")


def check_fences(db, doc):
    for snapshot in (doc["snapshot"], doc["evidence"].get("snapshot")):
        if snapshot:
            fence = snapshot["fence"]
            if _fence(db, doc["project"], fence["run_id"])[0] != fence:
                raise ValueError("Feedback run snapshot changed")


def record(state, *, read_projection, **options):
    _validate(options)
    project, rid = options["project"], options["run_id"]
    kind, leaf = options["kind"], options.get("leaf")
    local = State(state.root, read_only=True)
    snapshot, projection = _snapshot(local, project, rid, read_projection)
    verdicts = _guard(projection, kind, leaf)
    evidence, raw = _evidence(local, options, read_projection)
    evidence["blob"] = sha256_bytes(raw)
    body = {"project": project, "run_id": rid, "kind": kind, "defect_class": options["defect_class"],
            "leaf": leaf, "summary": options["summary"], "workflow_id": projection["outcome"]["workflow_id"],
            "verdicts": verdicts, "snapshot": snapshot, "evidence": evidence}
    with state.transaction() as db:
        check_fences(db, body)
        rows = _rows(db, rid)
        for _, current in _current(db, rows):
            if _identity(current) == _identity(body):
                if any(current[k] != v for k, v in body.items()):
                    raise ValueError("Conflicting feedback for the same observation")
                blobs.verify_blob(state, current["evidence"]["blob"])
                return current
        if len(rows) >= MAX_ROWS:
            raise ValueError("Feedback inventory at inspection limit")
        body["recorded_at"] = now()
        doc = {"id": _PREFIX + canonical_sha256(body), **body}
        encoded = canonical_json_bytes(doc)
        if len(encoded) > MAX_OUTPUT_BYTES:
            raise ValueError("Feedback exceeds 64 KiB")
        blobs.put_blob(state, raw, db=db)
        db.execute("INSERT INTO optimizations VALUES (?,?,?)", (doc["id"], project, encoded.decode()))
    return doc


def _decode(key, encoded):
    doc = json.loads(encoded)
    if doc.pop("id") != key or _PREFIX + canonical_sha256(doc) != key:
        raise ValueError("Feedback identity mismatch")
    return {"id": key, **doc}


def _verify_evidence(state, doc, reader):
    evidence = doc["evidence"]
    raw = blobs.get_blob(state, evidence["blob"])
    if evidence["kind"] == "run":
        rid = evidence["snapshot"]["fence"]["run_id"]
        snapshot, oracle = _snapshot(state, doc["project"], rid, reader)
        if rid == doc["run_id"] or evidence["snapshot"] != snapshot or canonical_json_bytes(oracle) != raw:
            raise ValueError("Feedback oracle snapshot changed")
    elif evidence["kind"] == "commit":
        if _commit(state, doc["project"], evidence["commit"]) != raw:
            raise ValueError("Feedback commit changed")
    elif evidence["kind"] != "file" or not raw or len(raw) > 1_048_576:
        raise ValueError("Invalid feedback evidence")


def _advanced(execution, snapshot):
    old = snapshot["fence"]
    if old["status"] not in {"awaiting_acceptance", "failed"}:
        return False
    current = execution(old["project"], old["run_id"])
    return (current["status"] != old["status"] or current["round"] > old["round"]
            or current["latest_seq"] > old["latest_seq"] or current["attempts_sha256"] != old["attempts_sha256"])


def _current(db, rows):
    @cache
    def execution(project, rid):
        return _execution(db, project, rid)[0]

    for key, project, encoded in rows:
        doc = _decode(key, encoded)
        oracle = doc["evidence"].get("snapshot")
        if not _advanced(execution, doc["snapshot"]) and not (oracle and _advanced(execution, oracle)):
            yield project, doc


def verified(state, rid, reader, *, projection=None):
    rows = state.read_query(lambda db: list(_current(db, _rows(db, rid))))
    if not rows:
        return []
    result = []
    snapshot, original = _snapshot(state, rows[0][0], rid, reader, projection)
    for project, doc in rows:
        if (doc["project"] != project or doc["snapshot"] != snapshot
                or doc["workflow_id"] != original["outcome"]["workflow_id"]
                or doc["verdicts"] != _guard(original, doc["kind"], doc["leaf"])):
            raise ValueError("Feedback target snapshot changed")
        _verify_evidence(state, doc, reader)
        result.append(doc)
    return result


def incidents(documents):
    for doc in documents:
        signature = f'{doc["kind"]}:{doc["defect_class"]}:{doc["workflow_id"]}'
        yield {"seq": doc["id"], "node": doc["leaf"], "attempt": None, "round": None,
               "taxonomy": "quality_escape", "signature": signature, "failure_kind": doc["kind"],
               "operator_tightened": False, "verified": True}
