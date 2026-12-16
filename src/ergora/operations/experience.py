"""Bounded read-only experiment evidence and zero-token incident collection."""

import base64
import hashlib
import json
import re
import shlex
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import TypedDict, Unpack

from ergora import __version__
from ergora.autopilot import engine, observer_input
from ergora.storage import assets
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_ROWS, MAX_SECONDS
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import State, inspection_reads

_FAILURES = ("leaf_failed", "run_failed", "reconciliation_required", "guard_rejected", "transport_retry", "run_expired")
_RULES = (
    ("guard_worked", r"guard worked|blind.*(?:isolat|reject|deni|forbidden)|guard.*(?:deni|reject)|expected denial"),
    ("infra_external", r"infra external|gateway|(?:http|remote)\D*5\d\d|\bdns\b|network (?:outage|unreachable)|connection reset|quota exhausted"),
    ("infra_host_defect", r"infra host defect|sqlite|traceback|runtimeerror|typeerror|keyerror|(?:host|runtime|storage|receipt).*(?:error|exception|defect|mismatch|corrupt|failed)|identical input"),
    ("infra_agent_caused", r"infra agent caused|agent caused|invalid (?:trial feedback|external wait|tool)|malformed (?:call|tool)"),
    ("behavioral", r"behavioral|invalid (?:response|output|json|review)|review.*reject|request changes|stagnat|format violation|schema violation|malformed (?:response|json)"),
)


def _reader(state):
    return State(state.root, read_only=True)


def _limit(value):
    if type(value) is not int or not 1 <= value <= MAX_ROWS:
        raise ValueError("Expected 1 to 1000 rows")
    return value


def _bounded(doc, max_bytes=MAX_OUTPUT_BYTES):
    """Keep complete rows. Mark omitted evidence explicitly, including oversized nested records."""
    lists = {k: v for k, v in doc.items() if isinstance(v, list)}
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


class Inventory(TypedDict, total=False):
    project: str | None
    workflow: str | None
    status: str | None
    since: str | None
    limit: int
    cursor: str | None


@inspection_reads()
def list_runs(state, **options: Unpack[Inventory]) -> dict:
    limit = _limit(options.get("limit", 20))
    cursor = options.get("cursor")
    since = options.get("since")
    if since:
        datetime.fromisoformat(since)
    before, last = cursor.split("/", 1) if cursor else (None, None)
    with _reader(state).connect() as db:
        rows = db.execute("""
            SELECT run_id, project, status, updated_at, fencing_epoch,
                   coalesce(json_extract(document,'$.workflow.preset'),json_extract(document,'$.workflow.id'),
                            json_extract(document,'$.workflow')) AS workflow
            FROM autopilot_runs WHERE (:project IS NULL OR project=:project) AND (:status IS NULL OR status=:status)
            AND (:workflow IS NULL OR workflow=:workflow OR json_extract(document,'$.workflow.id')=:workflow)
            AND (:since IS NULL OR julianday(updated_at)>=julianday(:since))
            AND (:before IS NULL OR (updated_at,run_id)<(:before,:last))
            ORDER BY updated_at DESC, run_id DESC LIMIT :n""",
            {"project": options.get("project"), "status": options.get("status"), "workflow": options.get("workflow"),
             "since": since, "before": before, "last": last, "n": limit + 1}).fetchall()
    result = _bounded({"runs": [dict(row) for row in rows[:limit]], "next_cursor": None})
    if len(result["runs"]) < len(rows):
        if not result["runs"]:
            raise ValueError("Run inventory entry exceeds the output limit")
        tail = result["runs"][-1]
        result["next_cursor"] = tail["updated_at"] + "/" + tail["run_id"]
    if len(canonical_json_bytes(result)) >= MAX_OUTPUT_BYTES:
        raise ValueError("Invalid inventory cursor")
    return result


def _snapshot(state, rid, project):
    with state.connect() as db:
        db.execute("BEGIN")
        row = db.execute("""SELECT project, status, fencing_epoch, updated_at, json_extract(document,'$.manifest_digest') AS manifest_digest,
            coalesce((SELECT max(seq) FROM autopilot_events WHERE run_id=?),0) AS latest_seq
            FROM autopilot_runs WHERE run_id=?""", (rid, rid)).fetchone()
        if not row or (project is not None and row["project"] != project):
            raise ValueError("Unknown run in selected project")
        ops = db.execute("SELECT op_id,leaf_path,attempt_id,provider,state,fencing_epoch,updated_at FROM external_operations "
                         "WHERE run_id=? ORDER BY op_id LIMIT 1001", (rid,))
        prior = db.execute("SELECT document FROM optimizations WHERE project=? AND id GLOB 'rsi:*' ORDER BY id LIMIT 1001", (row["project"],))
        return {**dict(row), "run_id": rid, "external_operations": [dict(op) for op in ops],
                "decisions": [json.loads(value) for value, in prior]}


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


def _failure(event, seen, inputs):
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


def _failures(stream):
    seen, inputs = {}, {}
    for event in stream:
        if item := _failure(event, seen, inputs):
            yield item


def _clusters(events, group_by):
    if group_by not in {"signature", "failure_kind", "node"}:
        raise ValueError("Invalid failure grouping")
    groups = {}
    for rid, stream in events:
        for item in stream:
            tag = item["taxonomy"]
            key = canonical_sha256([tag, group_by, item[group_by]])
            group = groups.setdefault(key, {"cluster_key": key, "taxonomy": tag, group_by: item[group_by], "run_ids": []})
            if rid not in group["run_ids"]:
                group["run_ids"].append(rid)
            count = group["distinct_runs"] = len(group["run_ids"])
            group["actionable"] = tag == "infra_host_defect" or (count >= 2 and tag in {"behavioral", "infra_agent_caused"})
    return list(groups.values())


def _streams(state, ids, project):
    for rid in ids:
        snap = _snapshot(state, rid, project)
        yield rid, _failures(_events(state, snap))
        if snap != _snapshot(state, rid, project):
            raise ValueError("Run changed during inspection")


def _window(state, project, limit):
    with state.connect(timeout=0.03) as db:
        return [row[0] for row in db.execute("SELECT run_id FROM autopilot_runs WHERE ? IS NULL OR project=? "
                                            "ORDER BY updated_at DESC,run_id DESC LIMIT ?", (project, project, _limit(limit)))]


@inspection_reads()
def cluster_failures(state, *, project=None, window_runs=30, group_by="signature") -> dict:
    state = _reader(state)
    ids = _window(state, project, window_runs)
    return _bounded({"clusters": _clusters(_streams(state, ids, project), group_by), "execution_authorized": False})


def _dismiss_id(project, key):
    return "rsi:dismiss:v1:" + canonical_sha256([project, key, __version__])


def dismiss_advisory(state, *, project, cluster_key, reason=None) -> dict:
    if (not re.fullmatch("[a-f0-9]{64}", cluster_key) or not project or len(project.encode()) > 128
            or len((reason or "").encode()) > 2048):
        raise ValueError("Invalid project, cluster or dismissal reason")
    row = {"id": _dismiss_id(project, cluster_key), "project": project, "cluster_key": cluster_key,
           "ergora_version": __version__, "decision": "dismissed", "reason": reason}
    with state.transaction() as db:
        db.execute("INSERT INTO optimizations VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET document=excluded.document",
                   (row["id"], project, canonical_json_bytes(row).decode()))
    return row


def _hint(group, project, rid):
    key, tag, count = group["cluster_key"], group["taxonomy"], group["distinct_runs"]
    if not project.isprintable() or len(project) > 128:
        return None
    flags = ["--project", project]
    runs = [arg for run in group["run_ids"][:2] for arg in ("--run", run)]
    return {"cluster_key": key, "taxonomy": tag, "distinct_runs": count, "ergora_version": __version__,
            "summary": f"{tag} in {count} run(s)",
            "inspect_command": shlex.join(["ergora", "exp", "inspect", *flags, *runs, "--milestone", rid, "--out", "incident"]),
            "triage_command": "ergora exp triage --packet incident/incident-packet.json",
            "dismiss_command": shlex.join(["ergora", "exp", "dismiss", *flags, "--cluster", key])}


def _timed_events(rows, deadline):
    for row in rows:
        if monotonic() >= deadline:
            raise TimeoutError("Advisory budget exhausted")
        yield json.loads(row[0])


def _indexed(db, ids, deadline):
    kinds = (*_FAILURES, "leaf_dispatched")
    slots = ",".join("?" for _ in kinds)
    # Sort matches only. ORDER BY seq would favor a scan of all heartbeats over the event-kind index.
    for rid in ids:
        rows = db.execute(f"SELECT document FROM autopilot_events WHERE run_id=? AND event IN ({slots}) ORDER BY +seq", (rid, *kinds))
        yield rid, _failures(_timed_events(rows, deadline))


@inspection_reads()
def advisory_hint(state, run_id, *, project=None, window_runs=30) -> dict | None:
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
            for group in _clusters(_indexed(db, ids, deadline), "signature"):
                if group["actionable"] and run_id in group["run_ids"] and not db.execute(
                        "SELECT 1 FROM optimizations WHERE id=? AND project=?", (_dismiss_id(project, group["cluster_key"]), project)).fetchone():
                    return _hint(group, project, run_id)
    except (TimeoutError, sqlite3.OperationalError):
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


def _reference(rid, kind, key, digest):
    return {"ref_id": canonical_sha256([rid, kind, key, digest]), "kind": kind, "key": key, "sha256": digest}


def _recheck(state, doc):
    fresh = _snapshot(state, doc["run_id"], doc["project"])
    if any(doc[k] != v for k, v in fresh.items()):
        raise ValueError("Run changed during inspection")


def _track_attempt(attempts, event):
    d = event["details"]
    aid = d.get("agent_run_id")
    if not aid or event["event"] not in {"leaf_dispatched", "leaf_completed", "leaf_failed"}:
        return
    attempt = attempts.setdefault(aid, {"attempt": aid, "node": d.get("node")})
    attempt.setdefault("round", d.get("round"))
    if event["event"] == "leaf_dispatched":
        attempt.setdefault("input_digest", d.get("input_digest"))
    else:
        attempt.setdefault("status", d.get("status") or event["event"].removeprefix("leaf_"))
    if attempt.get("prompt_bytes") is None:
        attempt["prompt_bytes"] = (d.get("resource_meter") or {}).get("prompt_bytes", d.get("prompt_bytes"))


def _view(state, rid, options):
    snap = _snapshot(state, rid, options.get("project"))
    try:
        projected: dict = dict(observer_input.read_incident_projection(state, rid, project=snap["project"]))
    except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError):
        projected = {"attempts": [], "captures": [], "settlements": [], "completeness": "incomplete"}
    attempts = {a["attempt"]: a for a in projected["attempts"]}
    refs, incidents, seen, inputs = [], [], {}, {}
    for event in _events(state, snap):
        _track_attempt(attempts, event)
        item = _failure(event, seen, inputs)
        if item and _matches(item, options):
            attempt = attempts.get(item["attempt"], {})
            verified = attempt.get("verified") and attempt["node"] == item["node"] and attempt.get("status") != "completed"
            incidents.append({**item, "verified": bool(verified) and not event["details"].get("_truncated")})
        if (item or event["seq"] == 1) and _matches(item or {}, options):
            refs.append(_reference(rid, "event", event["seq"], canonical_sha256(event)))
    selected = [a for a in attempts.values() if _matches(a, options)]
    refs.extend(_reference(rid, "result", a["attempt"], a["result_sha256"]) for a in selected if a.get("result_sha256"))
    captures = [c for c in projected["captures"] if _matches(c, options)]
    refs.extend(_reference(rid, "workspace", c["attempt"], c["sha256"]) for c in captures if c.get("sha256"))
    rounds = {item["round"] for item in selected}
    settlements = [s for s in projected["settlements"] if s["round"] in rounds]
    _recheck(state, snap)
    return {"evidence_refs": refs, **snap, **projected, "execution_authorized": False, "attempts": selected,
            "settlements": settlements, "captures": captures, "incidents": incidents}


@inspection_reads()
def show_run(state, run_id, **options: Unpack[Selection]) -> dict:
    state = _reader(state)
    doc = _view(state, run_id, options)
    doc["rsi_advisory"] = advisory_hint(state, run_id, project=doc["project"])
    _recheck(state, doc)
    return _bounded(doc)


class Comparison(TypedDict, total=False):
    project: str | None
    round_a: int | None
    round_b: int | None
    leaf: str | None


@inspection_reads()
def diff_runs(state, run_a, run_b, **options: Unpack[Comparison]) -> dict:
    state = _reader(state)
    views = []

    def side(rid, number):
        leaf = options.get("leaf")
        doc = _view(state, rid, {"project": options.get("project"), "round_number": number, "leaf": leaf})
        views.append(doc)
        skills = {k: v for k, v in doc.get("skill_digests", {}).items() if leaf is None or k == leaf}
        return {"run_id": rid, "workflow_digest": doc.get("workflow_digest") or doc["manifest_digest"],
                "skill_digests": skills, "attempt_count": len(doc["attempts"]),
                "prompt_bytes": sum(a.get("prompt_bytes") or 0 for a in doc["attempts"]),
                "failures": doc["incidents"], "settlements": doc["settlements"], "completeness": doc["completeness"]}
    a, b = side(run_a, options.get("round_a")), side(run_b, options.get("round_b"))
    _recheck(state, views[0])
    changed = [k for k in a if k != "run_id" and a[k] != b[k]]
    return _bounded({"a": _bounded(a, 31000), "b": _bounded(b, 31000), "changed": changed, "execution_authorized": False})


class Slice(TypedDict, total=False):
    project: str | None
    offset: int
    length: int
    grep_pattern: str | None


@assets.without_publication_recovery()
def _read(state, doc, ref):
    key, rid = ref["key"], doc["run_id"]
    if ref["kind"] == "event":
        page = engine.read_run_events_range(state, rid, after_seq=key - 1, snapshot_seq=doc["latest_seq"], limit=1)
        if not page["events"]:
            raise ValueError("Missing original event")
        raw = canonical_json_bytes(page["events"][0])
    else:
        if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_-]{0,63}", key):
            raise ValueError("Invalid result identity")
        path = state.root / "runs" / key / "result.json"
        if ref["kind"] == "workspace":
            path = state.root / "autopilot/runs" / rid / "artifacts/workspace" / f"ws-{key}.md"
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
for line in sys.stdin.buffer:
    if pattern.search(line):
        sys.stdout.buffer.write(line)
"""
    try:
        proc = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", worker, pattern],
                              input=data, capture_output=True, timeout=MAX_SECONDS, check=False)
    except subprocess.TimeoutExpired as error:
        raise ValueError("Grep exceeded the query deadline") from error
    if proc.returncode:
        raise ValueError("Invalid grep pattern")
    return proc.stdout


def _slice(data):
    while True:
        try:
            fields = {"content": data.decode()}
        except UnicodeDecodeError:
            fields = {"content": base64.b64encode(data).decode(), "encoding": "base64"}
        if len(canonical_json_bytes(fields)) <= MAX_OUTPUT_BYTES - 512:
            return data, fields
        data = data[:len(data) * 3 // 4]


@inspection_reads()
def read_ref(state, run_id, ref_id, **options: Unpack[Slice]) -> dict:
    offset, length = options.get("offset", 0), options.get("length", 16384)
    if type(offset) is not int or type(length) is not int or offset < 0 or not 1 <= length <= MAX_OUTPUT_BYTES:
        raise ValueError("Invalid evidence slice")
    state = _reader(state)
    # Validate against the same host inventory before display truncation or leaf selection.
    doc = _view(state, run_id, {"project": options.get("project")})
    ref = next((r for r in doc["evidence_refs"] if r["ref_id"] == ref_id), None)
    if not ref:
        raise ValueError("Unknown evidence reference")
    raw = _read(state, doc, ref)
    _recheck(state, doc)
    data = raw[offset:offset + length]
    if pattern := options.get("grep_pattern"):
        data = _grep(data, pattern)
    selected, fields = _slice(data)
    return {"ref_id": ref_id, "offset": offset, "size": len(selected), "total_bytes": len(raw),
            "truncated": offset + length < len(raw) or len(selected) < len(data),
            "slice_sha256": hashlib.sha256(selected).hexdigest(), **fields}


def _corroborated(group, views):
    for rid in group["run_ids"]:
        view = views[rid]
        if view["completeness"] != "verified" or not any(
                i["verified"] and i["signature"] == group["signature"] and i["taxonomy"] == group["taxonomy"]
                for i in view["incidents"]):
            return False
    return True


def _decision(group, verified):
    if group["taxonomy"] in {"guard_worked", "infra_external"}:
        return group["taxonomy"]
    if not verified or group["taxonomy"] == "unknown":
        return "insufficient_evidence"
    return "admitted" if group["actionable"] else "observing"


@inspection_reads()
def inspect_incidents(state, *, project, run_ids, milestone, out_dir=None) -> dict:
    if not project or not milestone or not isinstance(run_ids, tuple | list | set):
        raise ValueError("Incident inspection requires a project, runs and milestone")
    state = _reader(state)
    ids = sorted(set(run_ids))
    _limit(len(ids))
    views = {rid: _view(state, rid, {"project": project}) for rid in ids}
    clusters = _clusters(((rid, doc["incidents"]) for rid, doc in views.items()), "signature")
    for group in clusters:
        group["decision"] = _decision(group, _corroborated(group, views))
    refs = [{"run_id": rid, **ref} for rid, doc in views.items() for ref in doc["evidence_refs"]]
    for doc in views.values():
        _recheck(state, doc)
    snapshots = [{k: doc[k] for k in ("run_id", "fencing_epoch", "latest_seq", "completeness")} for doc in views.values()]
    body = {"project": project, "milestone": milestone, "runs": snapshots, "incidents": clusters,
            "evidence_refs": refs, "execution_authorized": False}
    packet = _bounded({**body, "incident_id": canonical_sha256(body)}, MAX_OUTPUT_BYTES - 100)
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
