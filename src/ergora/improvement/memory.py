"""Project memories are canonical here; ReMe is an optional retrieval projection."""

import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from ipaddress import IPv6Address
from pathlib import Path
from tempfile import TemporaryDirectory
from types import EllipsisType
from typing import NamedTuple, Self
from urllib.error import HTTPError
from urllib.request import Request

from ergora.configuration import catalog as components
from ergora.improvement.case_markdown import split_front_matter
from ergora.storage import urls
from ergora.storage.assets import canonical_sha256, decode_record
from ergora.storage.state import State, WalWithoutShmError, file_lock, now, open_database, tracked_connection


def parse_expiry(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("Timezone is required")
        return instant.astimezone(UTC)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("Memory expires_at must be an ISO 8601 timestamp with timezone, or null") from error


def _validity(document: dict, observed: datetime) -> str:
    if document["status"] == "deleted":
        return "deleted"
    expiry = parse_expiry(document.get("expires_at"))
    return "expired" if expiry is not None and observed >= expiry else "valid"


def _latest_documents(db: sqlite3.Connection, project_id: str) -> list[dict]:
    rows = db.execute("""SELECT document FROM memories m WHERE project=? AND revision=(
        SELECT MAX(revision) FROM memories WHERE project=m.project AND id=m.id) ORDER BY rowid DESC""", (project_id,))
    return [json.loads(row[0]) for row in rows]


def catalog(state: State, project_id: str) -> dict:
    """Review all latest revisions at one server time; this is not a recall source."""
    state.project(project_id)
    documents = state.read_query(lambda db: _latest_documents(db, project_id))
    observed = now()
    instant = datetime.fromisoformat(observed)
    return {"project": project_id, "observed_at": observed,
            "records": [{"record": doc, "validity": _validity(doc, instant)} for doc in documents]}


def records(state: State, project_id: str, include_deleted: bool = False) -> list[dict]:
    return [item["record"] for item in catalog(state, project_id)["records"]
            if item["validity"] == "valid" or (include_deleted and item["validity"] == "deleted")]


def observation_time(value: datetime | str | None) -> datetime:
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("Local recall requires a timestamp with timezone")
        return value.astimezone(UTC)
    return parse_expiry(value) or datetime.now(UTC)


def _file_version(path: Path) -> tuple | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _local_documents(state: State, project: str) -> list[dict]:
    try:
        return State(state.root, read_only=True).read_query(lambda db: _project_memories(db, project))
    except WalWithoutShmError:
        pass

    database = state.root / "ergora.sqlite3"
    wal, shm, journal = (database.with_name(database.name + suffix) for suffix in ("-wal", "-shm", "-journal"))
    before = _file_version(database), _file_version(wal)
    if before[1] is None or before[1][2] == 0 or shm.exists() or journal.exists():
        return State(state.root, read_only=True).read_query(lambda db: _project_memories(db, project))

    # Rebuild the missing index only on a private copy of the database and WAL.
    uri = database.as_uri() + "?mode=ro&immutable=1"
    with TemporaryDirectory() as temporary:
        private = Path(temporary) / database.name
        with (
            tracked_connection(database, lambda: open_database(uri, uri=True), precheck_current=True) as db,
            closing(open_database(private, writable=True)) as copy,
        ):
            db.backup(copy)
        shutil.copyfile(wal, private.with_name(wal.name))
        with State(private.parent, read_only=True).connect(allow_quiet=False) as copy:
            documents = _project_memories(copy, project)
    if before != (_file_version(database), _file_version(wal)) or journal.exists():
        raise ValueError("Project database changed during local recall")
    return documents


def _project_memories(db: sqlite3.Connection, project: str) -> list[dict]:
    db.execute("BEGIN")
    if db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone() is None:
        raise ValueError(f"Unknown project: {project}")
    return _latest_documents(db, project)


def list_active_local(state: State, project: str, *, now: datetime | str | None = None) -> list[dict]:
    """Read current SQLite revisions at one instant, including for mirror-backed projects."""
    observed = observation_time(now)
    return [doc for doc in _local_documents(state, project) if doc["status"] == "active" and _validity(doc, observed) == "valid"]


def history(state: State, project_id: str, memory_id: str) -> list[dict]:
    state.project(project_id)
    result = state.read_query(lambda db: [json.loads(row[0]) for row in db.execute(
        "SELECT document FROM memories WHERE project=? AND id=? ORDER BY revision", (project_id, memory_id))])
    if not result:
        raise ValueError("Unknown memory in this project")
    return result


def validate_source(source: dict) -> None:
    if not isinstance(source, dict) or set(source) != {"uri", "revision"} or any(
        not isinstance(source[k], str) or not source[k].strip() for k in ("uri", "revision")
    ):
        raise ValueError("Source must contain nonempty uri and revision strings")


class _Revision(NamedTuple):
    memory_id: str | None = None
    expected_revision: int = 0


def validate_workspace_correction(original: dict | None, corrected: dict | None, source: dict, replacement: dict) -> None:
    """Keep the original candidate, evidence and scope across revisions of a workspace lesson."""
    bindings = {"resolution_proof", "review_sha256"}
    if not (bindings.intersection(original or {}) or bindings.intersection(corrected or {})):
        return
    if (not original or not corrected or source != replacement or corrected["repo_scope"] != original["repo_scope"]
            or any(corrected.get(k) != original.get(k) for k in bindings)):
        raise ValueError("Lesson correction cannot replace original workspace evidence")


def _correction_expiry(db, document, expires_at):
    project, key = document["project"], document["id"]
    original, = db.execute("SELECT document FROM memories WHERE project=? AND id=? AND revision=1", (project, key)).fetchone()
    first = json.loads(original)
    card = lesson_from_markdown(first["text"], first["source"])
    corrected = lesson_from_markdown(document["text"], document["source"])
    validate_workspace_correction(card, corrected, first["source"], document["source"])
    if not card or lesson_id(project, card) != key:
        return expires_at
    if corrected and lesson_id(project, corrected) != key:
        raise ValueError("Lesson correction cannot change original identity or terminal time")
    bound = lesson_deadline(card)
    return min(parse_expiry(expires_at) or bound, bound).isoformat()


def save(state: State, project_id: str, text: str, source: dict, *revision,
         expires_at: str | None | EllipsisType = ..., **identity) -> dict:
    """Omitted expiry preserves the latest limit. Lesson corrections retain the original deadline."""
    memory_id, expected_revision = _Revision(*revision, **identity)
    state.project(project_id)
    if not isinstance(text, str) or not text.strip() or len(text) > 100_000:
        raise ValueError("Memory requires 1–100000 characters")
    validate_source(source)
    if expires_at is not ...:
        expiry = parse_expiry(expires_at)
        expires_at = expiry.isoformat() if expiry is not None else None
    is_correction = memory_id is not None
    memory_id = memory_id or uuid.uuid4().hex
    with state.transaction() as db:
        latest = db.execute("SELECT MAX(revision) FROM memories WHERE project=? AND id=?", (project_id, memory_id)).fetchone()[0]
        if is_correction and latest is None:
            raise ValueError("Unknown memory in this project")
        if (latest or 0) != expected_revision:
            raise ValueError("Memory revision changed; reload before saving")
        if expires_at is ...:
            previous = db.execute("SELECT document FROM memories WHERE project=? AND id=? AND revision=?",
                                  (project_id, memory_id, latest)).fetchone()
            expires_at = json.loads(previous[0]).get("expires_at") if previous else None
        document = {"project": project_id, "id": memory_id, "revision": expected_revision + 1,
                    "text": text, "source": source, "observed": now(), "status": "active"}
        if is_correction:
            expires_at = _correction_expiry(db, document, expires_at)
        if expires_at is not None:
            document["expires_at"] = expires_at
        db.execute("INSERT INTO memories VALUES (?, ?, ?, ?)",
                   (project_id, memory_id, document["revision"], json.dumps(document)))
    return document


LESSON_CATEGORIES = ("falsified_constraints", "verified_win", "failure_signature", "verified_resolution")


def _line(value, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.isprintable() and len(value.encode()) <= limit


def valid_commit(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value) is not None


def valid_lesson_scope(scope) -> bool:
    if not isinstance(scope, dict) or not _line(scope.get("project"), 128) or not _line(scope.get("repo_identity"), 128):
        return False
    facts = scope.get("applicability")
    return (valid_commit(scope.get("commit"))
            and isinstance(facts, dict) and _line(facts.get("workflow"), 128)
            and facts.keys() <= {"workflow", "platform", "backend", "workload", "oracle"}
            and all(_line(v, 128) for v in facts.values())
            and type(scope.get("verified_across_commits", False)) is bool)


def _environment(scope, facts):
    family = scope.get("workflow_family", facts["workflow"].partition("@")[0])
    platform = facts.get("platform")
    dimensions = scope.get("causal_dimensions", {k: v for k, v in facts.items() if k not in {"workflow", "platform"}})
    if (not _line(family, 128) or not _line(platform, 128) or not isinstance(dimensions, dict)
            or not 1 <= len(dimensions) <= 16
            or not all(_line(k, 64) and _line(v, 128) for k, v in dimensions.items())
            or any(dimensions.get(k) != v for k, v in facts.items() if k not in {"workflow", "platform"})):
        return None
    return {"workflow_family": family, "platform": platform, "causal_dimensions": dimensions}


def _witnessed(scope, target, facts):
    witness = scope.get("applicability_witness")
    environment = _environment(scope, scope["applicability"])
    if not environment or environment != _environment(target, facts) or not isinstance(witness, dict):
        return False
    # Trust the independently supplied target attestation, never a card's self-declared verification flag.
    trusted = target.get("applicability_witness")
    digest = witness.get("witness_digest")
    return (isinstance(trusted, dict) and trusted == witness and set(witness) == {*environment, "kind", "witness_digest"}
            and _line(witness.get("kind"), 128) and isinstance(digest, str)
            and re.fullmatch("[0-9a-f]{64}", digest) is not None and environment.items() <= witness.items())


def lesson_applies(scope: dict, target: dict, *, backends: frozenset[str] = frozenset()) -> bool:
    """Only a matching, independently supplied environment attestation can cross revisions."""
    if not valid_lesson_scope(scope) or not valid_lesson_scope(target):
        return False
    facts = target["applicability"]
    backend = scope["applicability"].get("backend")
    if "backend" not in facts and backend in backends:
        facts = {**facts, "backend": backend}
    if scope["project"] != target["project"] or scope["repo_identity"] != target["repo_identity"]:
        return False
    binding = scope.get("applicability_class", "revision_bound")
    if binding == "environment_bound":
        return _witnessed(scope, target, facts)
    return (binding == "revision_bound" and scope["commit"] == target["commit"]
            and scope["applicability"].items() <= facts.items())


def lesson_id(project: str, card: dict) -> str:
    return canonical_sha256([project, card["run_id"], card["category"], card["evidence_sha256"], card["terminal_at"]])


def lesson_deadline(card: dict) -> datetime:
    terminal = parse_expiry(card["terminal_at"])
    if terminal is None:
        raise ValueError("Missing lesson terminal time")
    return terminal + timedelta(days=30)


def lesson_recorded(state: State, project: str, card: dict) -> bool:
    key = project, lesson_id(project, card)
    row = State(state.root, read_only=True).read_query(
        lambda db: db.execute("SELECT 1 FROM memories WHERE project=? AND id=? LIMIT 1", key).fetchone()
    )
    return row is not None


def valid_digest(value) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def valid_workspace_artifact(uri, digest) -> bool:
    return _line(uri, 2048) and uri.startswith("workspace/") and valid_digest(digest)


def valid_resolution_proof(proof, scope: dict, source: dict) -> bool:
    if not isinstance(proof, dict) or proof.keys() != {
        "head_commit", "workspace_artifact_uri", "workspace_artifact_sha256", "acceptance_command_sha256", "review_attempt",
    }:
        return False
    attempt = proof["review_attempt"]
    return (scope.get("applicability_class", "revision_bound") == "revision_bound"
            and valid_commit(proof["head_commit"]) and proof["head_commit"] != scope["commit"]
            and valid_workspace_artifact(proof["workspace_artifact_uri"], proof["workspace_artifact_sha256"])
            and valid_digest(proof["acceptance_command_sha256"])
            and _line(attempt, 64) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", attempt) is not None
            and source["uri"] == f"runs/{attempt}/result.json")


def _validate_card(card: dict, source: dict) -> None:
    validate_source(source)
    if (not {"category", "run_id", "repo_scope", "evidence_sha256", "statement", "terminal_at"} <= card.keys()
            <= {"category", "run_id", "repo_scope", "evidence_sha256", "statement", "terminal_at", "error_signature", "resolution_proof", "review_sha256"}
            or card["category"] not in LESSON_CATEGORIES or not _line(card["statement"], 4096)
            or not _line(card["run_id"], 128) or not valid_lesson_scope(card["repo_scope"])
            or card["repo_scope"].keys() - {"project", "repo_identity", "commit", "applicability", "verified_across_commits",
                                          "applicability_class", "applicability_witness", "workflow_family", "causal_dimensions"}
            or not _line(source["uri"], 2048) or not valid_digest(source["revision"])
            or source["revision"] != card["evidence_sha256"] or parse_expiry(card["terminal_at"]) is None
            or ("error_signature" in card and not _line(card["error_signature"], 512))):
        raise ValueError("Invalid atomic lesson or original evidence reference")
    if card["category"] == "verified_resolution":
        if not valid_resolution_proof(card.get("resolution_proof"), card["repo_scope"], source):
            raise ValueError("Invalid resolution proof")
    elif "resolution_proof" in card:
        raise ValueError("Unexpected resolution proof")
    if card["category"] == "falsified_constraints" and source["uri"].startswith("workspace/"):
        if not valid_digest(card.get("review_sha256")):
            raise ValueError("Missing workspace review digest")
    elif "review_sha256" in card:
        raise ValueError("Unexpected workspace review digest")


def lesson_from_markdown(text: str, source: dict) -> dict | None:
    """Decode the structured identity and single Markdown claim from a current revision."""
    try:
        header, body = split_front_matter(text)
        if len(header.encode()) > 8192:
            return None
        meta = decode_record(header.encode())
        card = {**meta, "statement": body.strip()}
        _validate_card(card, source)
    except (TypeError, ValueError, KeyError):
        return None
    return card


def record_lesson_card(state: State, project: str, card: dict, source: dict, *, expires_at: str | None = None,  # noqa: PLR0913, RUF100 - public call signature
                       fencing_epoch: int | None = None) -> dict:
    """Insert revision one once. Corrections, expiry and tombstones survive terminal retries."""
    state.project(project)
    _validate_card(card, source)
    if card["repo_scope"]["project"] != project:
        raise ValueError("Lesson belongs to another project")
    terminal = parse_expiry(card["terminal_at"])
    if terminal is None:
        raise RuntimeError("Lesson card terminal_at must parse to a timestamp")
    maximum = terminal + timedelta(days=30)
    expiry = min(maximum, parse_expiry(expires_at) or maximum)
    key = lesson_id(project, card)
    metadata = {k: v for k, v in card.items() if k != "statement"}
    metadata["repo_scope"] = {k: v for k, v in card["repo_scope"].items() if k != "verified_across_commits"}
    text = "---\n" + json.dumps(metadata, ensure_ascii=False, sort_keys=True) + "\n---\n" + card["statement"]
    doc = {"project": project, "id": key, "revision": 1, "status": "active",
           "expires_at": expiry.isoformat(), "source": source, "text": text}
    with state.transaction() as db:
        doc["observed"] = now()
        if expiry <= datetime.fromisoformat(doc["observed"]):
            return {"status": "expired"}
        if fencing_epoch is not None and not lesson_run_current(db, project, card["run_id"], fencing_epoch):
            return {"status": "snapshot-drift"}
        row = db.execute("""INSERT INTO memories SELECT ?, ?, 1, ?
            WHERE NOT EXISTS (SELECT 1 FROM memories WHERE project=? AND id=?)""",
            (project, key, json.dumps(doc), project, key))
        return {"status": "recorded", "card": doc} if row.rowcount else {"status": "duplicate"}


def lesson_run_current(db: sqlite3.Connection, project: str, run_id: str, epoch: int) -> bool:
    return db.execute("SELECT 1 FROM autopilot_runs WHERE project=? AND run_id=? AND fencing_epoch=? "
                      "AND status IN ('failed','completed')", (project, run_id, epoch)).fetchone() is not None


def delete(state: State, project_id: str, memory_id: str, expected_revision: int) -> dict:
    state.project(project_id)
    with state.transaction() as db:
        versions = [json.loads(row[0]) for row in db.execute(
            "SELECT document FROM memories WHERE project=? AND id=? ORDER BY revision", (project_id, memory_id))]
        if not versions:
            raise ValueError("Unknown memory in this project")
        latest = db.execute("SELECT MAX(revision) FROM memories WHERE project=? AND id=?", (project_id, memory_id)).fetchone()[0]
        if latest != expected_revision:
            raise ValueError("Memory revision changed; reload before deleting")
        for version in versions:
            version.update(text="", source={}, status="deleted")
            db.execute("UPDATE memories SET document=? WHERE project=? AND id=? AND revision=?",
                       (json.dumps(version), project_id, memory_id, version["revision"]))
        document = {"project": project_id, "id": memory_id, "revision": latest + 1,
                    "text": "", "source": {}, "observed": now(), "status": "deleted"}
        db.execute("INSERT INTO memories VALUES (?, ?, ?, ?)", (project_id, memory_id, latest + 1, json.dumps(document)))
    return {**document, "remote_deletion": "run memory sync to propagate to any configured ReMe mirrors"}


def restore(state: State, project_id: str, memory_id: str, revision: int, expected_revision: int) -> dict:
    versions = history(state, project_id, memory_id)
    selected = next((v for v in versions if v["revision"] == revision), None)
    if selected is None or selected["status"] != "active":
        raise ValueError("Revision unavailable; deleted content cannot be restored")
    return save(state, project_id, selected["text"], selected["source"], memory_id, expected_revision,
                expires_at=selected.get("expires_at"))


def _job(binding: dict, operation: str, payload: dict) -> dict:
    from ergora.configuration.bindings import validate_binding

    # Saved mirrors can outlive a project binding and its original validation.
    validate_binding("memory", binding)
    headers = {"Content-Type": "application/json"}
    if binding.get("token_env"):
        token = os.environ.get(binding["token_env"])
        if not token:
            raise ValueError(f"ReMe credential variable is unavailable: {binding['token_env']}")
        headers["Authorization"] = f"Bearer {token}"
    request = Request(binding["endpoint"].rstrip("/") + "/" + operation,
                      data=json.dumps(payload).encode(), headers=headers)
    proxy = urls.parse_proxy_policy(binding)
    try:
        with urls.open_http(request, timeout=15, policy=proxy) as response:
            data = response.read(2_000_001)
    except HTTPError as error:
        if 300 <= error.code < 400:
            error.close()
            raise ValueError(f"ReMe {operation} refused HTTP redirect ({error.code})") from None
        error.close()
        raise ValueError(f"ReMe {operation} failed (HTTP {error.code})") from None
    except (OSError, ValueError, HTTPException):
        if proxy.via_proxy:
            raise ValueError("ReMe proxy transport failed") from None
        raise
    if len(data) > 2_000_000:
        raise ValueError("ReMe response exceeded 2 MB")
    result = json.loads(data)
    if not result["success"]:
        if operation == "delete" and result.get("metadata", {}).get("error") == "not found":
            return result
        raise ValueError(f"ReMe {operation} failed; local canonical memory remains intact")
    return result


@dataclass(frozen=True)
class _MirrorChange:
    key: tuple[str, str, str]  # SQLite primary key (project, endpoint spelling, memory ID).
    revision: int
    binding: str
    active_binding: str
    operation: str
    payload: str
    lock_name: str

    @classmethod
    def plan(cls, row: sqlite3.Row, doc: dict, valid: bool, active_binding: str) -> Self:
        path = f"digest/ergora/{row['project']}/{row['id']}.md"
        payload: dict = {"path": path}
        if valid:
            payload.update(name=doc["id"], content=doc["text"], metadata={
                "ergora_project": row["project"], "ergora_revision": doc["revision"],
                "source": doc["source"], "expires_at": doc.get("expires_at")})
        url = urls.parse_http_url(json.loads(row["binding"])["endpoint"])
        host = str(IPv6Address(url.hostname)) if ":" in url.hostname else url.hostname
        port = url.port or (443 if url.scheme == "https" else 80)
        lock_name = canonical_sha256((url.scheme, host, port, url.path.rstrip("/"), path)) + ".lock"
        return cls((row["project"], row["endpoint"], row["id"]), doc["revision"], row["binding"], active_binding,
                   "write" if valid else "delete", json.dumps(payload), lock_name)

    def pending(self, db: sqlite3.Connection) -> bool:
        row = db.execute("""
            SELECT r.binding, r.revision AS mirrored_revision, m.document, p.document AS project_document
            FROM memory_mirrors r JOIN memories m ON (m.project, m.id) = (r.project, r.id)
            JOIN projects p ON p.id=r.project
            WHERE r.project=? AND r.endpoint=? AND r.id=? ORDER BY m.revision DESC LIMIT 1
            """, self.key).fetchone()
        if row is None or row["binding"] != self.binding:
            return False
        active = components.resolve_binding(json.loads(row["project_document"]), "memory")["binding"]
        if active.get("endpoint") == self.key[1] and json.dumps(active, sort_keys=True) != self.active_binding:
            return False
        doc = json.loads(row["document"])
        if doc["revision"] != self.revision:
            return False
        valid = _validity(doc, datetime.fromisoformat(now())) == "valid"
        if self.operation == "delete":
            return not valid
        return valid and row["mirrored_revision"] != self.revision

    def apply(self, state: State) -> bool:
        """Called under the target lock. A newer sync may already have overtaken this plan."""
        with state.connect() as db:
            if not self.pending(db):
                return False
        _job(json.loads(self.binding), self.operation, json.loads(self.payload))
        with state.transaction() as db:
            if not self.pending(db):
                return False
            if self.operation == "delete":
                db.execute("DELETE FROM memory_mirrors WHERE project=? AND endpoint=? AND id=?", self.key)
            else:
                db.execute("UPDATE memory_mirrors SET revision=? WHERE project=? AND endpoint=? AND id=?",
                           (self.revision, *self.key))
        return True


def _mirror_plan(db: sqlite3.Connection, project_id: str, project: dict | None, rebuild: bool) -> list[_MirrorChange]:
    from ergora.configuration.bindings import validate_binding

    registered = db.execute("SELECT document FROM projects WHERE id=?", (project_id,)).fetchone()
    active = components.resolve_binding(json.loads(registered["document"]), "memory")["binding"]
    selected = active if project is None else components.resolve_binding(project, "memory")["binding"]
    validate_binding("memory", selected)
    active_binding = json.dumps(active, sort_keys=True)
    current = {doc["id"]: doc for doc in _latest_documents(db, project_id)}
    observed = datetime.fromisoformat(now())
    valid = {key for key, doc in current.items() if _validity(doc, observed) == "valid"}
    if selected["tool"] == "reme":
        binding = json.dumps(selected, sort_keys=True)
        db.executemany("INSERT OR IGNORE INTO memory_mirrors VALUES (?, ?, ?, 0, ?)",
                       ((project_id, selected["endpoint"], key, binding) for key in valid))
        db.execute("UPDATE memory_mirrors SET binding=? WHERE project=? AND endpoint=? AND binding<>?",
                   (binding, project_id, selected["endpoint"], binding))
    changes = []
    for row in db.execute("SELECT * FROM memory_mirrors WHERE project=?", (project_id,)).fetchall():
        doc = current[row["id"]]
        is_valid = row["id"] in valid
        if row["revision"] == doc["revision"]:
            if is_valid and not rebuild:
                continue
            # A rebuild or expiry delete can invalidate the acknowledged copy even if its reply is lost.
            db.execute("UPDATE memory_mirrors SET revision=0 WHERE project=? AND endpoint=? AND id=?",
                       (project_id, row["endpoint"], row["id"]))
        changes.append(_MirrorChange.plan(row, doc, is_valid, active_binding))
    return changes


def _sync_targets(state: State, locks: Path, changes: list[_MirrorChange]) -> int:
    changed = 0
    while len(changes) > 1:
        waiting = []
        for change in changes:
            with ExitStack() as held:
                try:
                    held.enter_context(file_lock(locks / change.lock_name, blocking=False))
                except BlockingIOError:
                    waiting.append(change)
                    continue
                changed += change.apply(state)
        # Any one of the occupied targets can become available first.
        if len(waiting) == len(changes):
            time.sleep(0.05)
        changes = waiting
    if changes:
        change = changes[0]
        with file_lock(locks / change.lock_name):
            changed += change.apply(state)
    return changed


def sync(state: State, project_id: str, rebuild: bool = False, *, project: dict | None = None) -> dict:
    state.project(project_id)  # Only a registered project ID can name the planning lock.
    locks = state.root / "locks" / "memory-mirrors"
    locks.mkdir(parents=True, exist_ok=True)
    with file_lock(locks.parent / f"memory-{project_id}.lock"), state.transaction() as db:
        changes = _mirror_plan(db, project_id, project, rebuild)
    changed = _sync_targets(state, locks, changes)
    return {"project": project_id, "changes_acknowledged": changed, "index_visibility": "eventual; controlled by ReMe watcher"}


def search(state: State, project_id: str, query: str, limit: int = 10, *, project: dict | None = None) -> dict:
    if not query.strip() or not 1 <= limit <= 100:
        raise ValueError("Require a query and limit of 1–100")
    project = state.project(project_id) if project is None else project
    binding = components.resolve_binding(project, "memory")["binding"]
    if binding["tool"] == "sqlite":
        view = catalog(state, project_id)
        docs = [item["record"] for item in view["records"] if item["validity"] == "valid"]
        terms = query.casefold().split()
        scored = [(sum(term in doc["text"].casefold() for term in terms), doc) for doc in docs]
        matches = [doc for score, doc in sorted(scored, key=lambda pair: pair[0], reverse=True) if score > 0][:limit]
    else:
        sync(state, project_id, project=project)
        by_path = {f"digest/ergora/{project_id}/{doc['id']}.md": doc for doc in records(state, project_id)}
        if not by_path:
            return {"project": project_id, "backend": "reme", "observed_at": now(), "results": []}
        response = _job(binding, "search", {"query": query, "limit": limit, "expand_links": False,
                                          "search_filter": {"paths": list(by_path)}})
        # RPC may outlive expiry or a local correction/deletion. Remote text and
        # ranking never authorize a stale or newly substituted local revision.
        view = catalog(state, project_id)
        current = {f"digest/ergora/{project_id}/{item['record']['id']}.md": item["record"]
                   for item in view["records"] if item["validity"] == "valid"}
        matches = []
        seen = set()
        for hit in response["metadata"]["results"]:
            path = hit["path"]
            if (path in by_path and path in current and path not in seen
                    and current[path]["revision"] == by_path[path]["revision"]):
                matches.append(current[path])
                seen.add(path)
    return {"project": project_id, "backend": binding["tool"], "observed_at": view["observed_at"], "results": matches[:limit]}
