"""Immutable engineering review observations and explicit cross-candidate dispositions."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path

from ergora._paths import DATA_ROOT
from ergora.configuration import validation
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.storage.assets import parse_json, read_raw

RESPONSE_SCHEMA = json.loads((DATA_ROOT / "schemas/engineering-review-response.json").read_bytes())
MAX_DISPOSITIONS: int = RESPONSE_SCHEMA["properties"]["dispositions"]["maxItems"]
_SCHEMA = json.loads((DATA_ROOT / "schemas/review-ledger.json").read_text(encoding="utf-8"))


TRIAGE_LEAF = "root/triage"
COMPACT_LEAVES = frozenset({"root/structure-and-quality", "root/correctness-and-tests"})
_TRANSFERABLE_OWNERS = COMPACT_LEAVES | {TRIAGE_LEAF}
ADJUDICATION_DISPOSITIONS = frozenset({"dismissed", "accepted-risk"})
CLEARED_STATES = frozenset({"verified", "dismissed", "accepted-risk", "superseded"})
_FIELDS = {"finding_id", "disposition", "reason", "evidence_ref", "actor"}
_PROVENANCE = {"source_run_id", "decision_id", "recorded_at"}
MAX_ADJUDICATIONS = 64
# Leave room for the current packet and the rest of the compiled reviewer task.
_INLINE_HISTORY_BYTES = 64 * 1024


def _cluster_id(ids: Sequence[str]) -> str:
    digest = canonical_sha256({"kind": "review-colocated-blockers-v1", "finding_ids": sorted(ids)})
    return f"rc-{digest[:16]}"


def _finding_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Invalid review finding_id, expected 64 lowercase hex characters")
    return value


def _text(item: dict, field: str, limit: int) -> str:
    value = item.get(field, "operator" if field == "actor" else None)
    if (not isinstance(value, str) or not value.strip() or len(value.strip()) > limit or "\0" in value
            or (field != "reason" and ("\r" in value or "\n" in value))):
        raise ValueError(f"Invalid finding adjudication {field} (limit {limit} characters)")
    return value.strip()


def _terms(item: dict) -> dict[str, str]:
    disposition = item.get("disposition")
    if not isinstance(disposition, str) or disposition not in ADJUDICATION_DISPOSITIONS:
        raise ValueError("Finding disposition must be dismissed or accepted-risk")
    return {"disposition": disposition, "reason": _text(item, "reason", 2048),
            "evidence_ref": _text(item, "evidence_ref", 512), "actor": _text(item, "actor", 128)}


def _adjudication(item: dict, *, allow_provenance: bool) -> dict[str, str]:
    if not isinstance(item, dict):
        raise ValueError("Each finding adjudication must be a JSON object")
    allowed = _FIELDS | _PROVENANCE if allow_provenance else _FIELDS
    if item.keys() - allowed:
        raise ValueError("Unknown finding adjudication fields")
    return {"finding_id": _finding_id(item.get("finding_id")), **_terms(item),
            **{key: _text(item, key, 128) for key in _PROVENANCE & item.keys()}}


def _group_selector(item: dict) -> dict:
    if "finding_id" in item or item.keys() - (_FIELDS | {"finding_ids", "cluster_id"}):
        raise ValueError("Use finding_id or finding_ids exclusively, without unknown fields")
    raw = item["finding_ids"]
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_ADJUDICATIONS:
        raise ValueError("Expected 2 to 64 unique finding_ids")
    ids = sorted(_finding_id(fid) for fid in raw)
    if "cluster_id" in item and item["cluster_id"] != _cluster_id(ids):
        raise ValueError("cluster_id does not match the explicit finding_ids")
    return {"finding_ids": ids, **_terms(item), **({"cluster_id": item["cluster_id"]} if "cluster_id" in item else {})}


def adjudication_selectors(items: Sequence[dict]) -> tuple[dict, ...]:
    """Validate explicit membership without creating decisions before receipt verification."""
    if not isinstance(items, Sequence) or not 1 <= len(items) <= MAX_ADJUDICATIONS:
        raise ValueError("Expected 1 to 64 finding adjudications")
    selectors = []
    seen = set()
    for item in items:
        if isinstance(item, dict) and "finding_ids" in item:
            selector = _group_selector(item)
            ids = selector["finding_ids"]
        else:
            selector = _adjudication(item, allow_provenance=False)
            ids = [selector["finding_id"]]
        if seen.intersection(ids) or len(ids) != len(set(ids)):
            raise ValueError("Duplicate finding_id in adjudications")
        seen.update(ids)
        if len(seen) > MAX_ADJUDICATIONS:
            raise ValueError("Expected 1 to 64 expanded finding adjudications")
        selectors.append(selector)
    return tuple(sorted(selectors, key=lambda row: row.get("finding_id") or row["finding_ids"][0]))


def normalize_adjudications(items: Sequence[dict]) -> tuple[dict[str, str], ...]:
    """Canonicalize one operator decision. A review chain may contain many such decisions."""
    if not isinstance(items, Sequence) or not 1 <= len(items) <= MAX_ADJUDICATIONS:
        raise ValueError("Expected 1 to 64 finding adjudications")
    rows = [_adjudication(item, allow_provenance=False) for item in items]
    if len({row["finding_id"] for row in rows}) != len(rows):
        raise ValueError("Duplicate finding_id in adjudications")
    return tuple(sorted(rows, key=lambda row: row["finding_id"]))


def parse_adjudication_cli_args(raw_specs: Sequence[str] | None, file_path: Path | None) -> list[dict] | None:
    if not raw_specs and file_path is None:
        return None
    try:
        items = [parse_json(raw, "--adjudicate", finite=True, bounded=True) for raw in raw_specs or ()]
        if file_path is not None:
            data = parse_json(read_raw(file_path, limit=65_536).decode(), "--adjudicate-file", finite=True, bounded=True)
            if not isinstance(data, list):
                raise ValueError("--adjudicate-file requires a JSON array of objects")
            items.extend(data)
    except RecursionError as error:
        raise ValueError("Finding adjudication JSON exceeds nesting limit") from error
    return list(adjudication_selectors(items))


def _check_target(states: dict[str, dict], fid: str) -> None:
    if fid not in states:
        raise ValueError(f"Unknown review finding_id {fid!r}")
    if states[fid]["state"] == "superseded":
        successor = states[fid]["superseded_by"]
        target = successor
        while states[target]["state"] == "superseded":
            target = states[target]["superseded_by"]
        raise ValueError(f"Finding {fid} was superseded by {successor}; adjudicate {target} instead")
    if states[fid]["severity"] not in ("P0", "P1"):
        raise ValueError(f"Finding adjudication applies only to P0/P1 blockers ({fid})")
    if states[fid]["state"] in CLEARED_STATES:
        raise ValueError(f"Finding {fid} is already cleared ({states[fid]['state']})")


def verify_report_ledger(report: dict, rebuilt: dict | None) -> None:
    if canonical_json_bytes(report.get("review_ledger")) != canonical_json_bytes(rebuilt):
        raise ValueError("Review ledger differs from verified original receipts")


def validate_adjudications(rounds: Sequence[dict], existing: Sequence[dict], new_items: Sequence[dict]) -> list[dict[str, str]]:
    if not rounds:
        raise ValueError("Finding adjudications require an engineering review ledger")
    current = latest(list(rounds), adjudications=existing)
    items = normalize_adjudications(new_items)
    for item in items:
        _check_target(current, item["finding_id"])
    return list(items)


def _start(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in " \r\n\t":
        pos += 1
    return pos


def _take(text: str, pos: int, delimiter: str) -> int:
    if not text.startswith(delimiter, pos):
        raise ValueError(f"Expected {delimiter!r} at position {pos}")
    return _start(text, pos + 1)


def with_default_axis(document: dict, allowed: frozenset[str] | None) -> dict:
    """Bind omitted axes only for a single assigned lens. Keep raw response bytes intact."""
    rows = document.get("findings")
    if not allowed or len(allowed) != 1 or not isinstance(rows, list):
        return document
    axis, = allowed
    return {**document, "findings": [{"axis": axis, **row} if isinstance(row, dict) else row for row in rows]}


def _finding_spans(text: str, allowed: frozenset[str] | None) -> tuple[dict, list[list[int]]]:
    """Decode each value once and retain byte offsets even for identical finding rows."""
    decoder = json.JSONDecoder()
    document: dict = {}
    spans = []
    pos = _take(text, _start(text, 0), "{")
    consumed = offset = 0
    while True:
        key, end = decoder.raw_decode(text, pos)
        if not isinstance(key, str) or key in document:
            raise ValueError("Expected a unique review response field")
        pos = _take(text, _start(text, end), ":")
        if key == "findings":
            pos = _take(text, pos, "[")
            rows = []
            if not text.startswith("]", pos):
                while True:
                    row, end = decoder.raw_decode(text, pos)
                    start = offset + len(text[consumed:pos].encode())
                    offset = start + len(text[pos:end].encode())
                    spans.append([start, offset])
                    rows.append(row)
                    consumed, pos = end, _start(text, end)
                    if text.startswith("]", pos):
                        break
                    pos = _take(text, pos, ",")
            pos = _take(text, pos, "]")
            document[key] = rows
        else:
            document[key], end = decoder.raw_decode(text, pos)
            pos = _start(text, end)
        if text.startswith("}", pos):
            break
        pos = _take(text, pos, ",")
    if _take(text, pos, "}") != len(text):
        raise ValueError("Trailing review response data")
    document = with_default_axis(document, allowed)
    validation.validate(document, RESPONSE_SCHEMA, "Engineering review")
    return document, spans


def _normalized_anchor(row: dict) -> str:
    anchor = row["anchor"].strip()
    if row["anchor_kind"] == "hunk":
        anchor = " ".join(anchor.split())
    return anchor


def location_fingerprint(row: dict) -> str | None:
    if not row.get("file") or not row.get("anchor"):
        return None
    return canonical_sha256({"path": row["file"], "axis": row["axis"], "anchor_kind": row["anchor_kind"],
                             "anchor": _normalized_anchor(row)})


def colocated_blocker_groups(rounds: Sequence[dict], adjudications: Sequence[dict] = ()) -> list[dict]:
    """Exact cross-leaf location hints, never a source of implicit adjudication targets."""
    states = latest(list(rounds), adjudications)
    active = [fid for fid in sorted(_required(states)) if states[fid].get("file")]
    if len(active) < 2:
        return []

    def _has_cross_leaf_contributors(ids: list[str]) -> bool:
        return len({(states[fid].get("reviewer_instance"), states[fid].get("axis")) for fid in ids}) >= 2

    anchor_buckets: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    symbols: dict[tuple[str, int], set[str]] = defaultdict(set)
    for fid in active:
        row = states[fid]
        file, line = row["file"], row["line"]
        if row.get("anchor"):
            kind, anchor = row["anchor_kind"], _normalized_anchor(row)
            anchor_buckets[file, kind, anchor].append(fid)
            if kind == "symbol" and line > 0:
                symbols[file, line].add(anchor)

    seen_members: set[tuple[str, ...]] = set()
    sortable: list[tuple[tuple, dict]] = []

    def _record(file: str, address: dict, sort_key: tuple, ids: list[str]) -> None:
        ordered = sorted(ids)
        key = tuple(ordered)
        if key in seen_members:
            return
        seen_members.add(key)
        sortable.append((sort_key, {
            "file": file, **address, "cluster_id": _cluster_id(ordered),
            "finding_ids": ordered, "members": [states[fid] for fid in ordered],
        }))

    # 1. Exact cross-line or unknown-line (line == 0) anchor clusters are claimed first so they
    # never drop line == 0 matches or transitively absorb unrelated findings on neighboring lines.
    anchor_member_sets: list[frozenset[str]] = []
    for (file, kind, anchor), ids in sorted(anchor_buckets.items()):
        if not _has_cross_leaf_contributors(ids):
            continue
        has_zero_line = any(states[fid]["line"] <= 0 for fid in ids)
        lines = {states[fid]["line"] for fid in ids if states[fid]["line"] > 0}
        if has_zero_line or len(lines) != 1 or len(symbols[file, next(iter(lines))]) > 1:
            _record(file, {"anchor_kind": kind, "anchor": anchor}, (file, 0, 0, kind, anchor, sorted(ids)), ids)
            anchor_member_sets.append(frozenset(ids))

    # 2. Unify findings on the exact same (file, line) across heterogeneous anchor styles
    # (omitted anchor, symbol, hunk) unless two distinct explicit symbols conflict on that line
    # or an existing anchor cluster already covers the entire line membership together.
    line_buckets: dict[tuple[str, int], list[str]] = defaultdict(list)
    for fid in active:
        row = states[fid]
        if row["line"] > 0:
            line_buckets[row["file"], row["line"]].append(fid)

    for (file, line), ids in sorted(line_buckets.items()):
        if (
            len(symbols[file, line]) > 1
            or not _has_cross_leaf_contributors(ids)
            or any(frozenset(ids) <= group for group in anchor_member_sets)
        ):
            continue
        members = [states[fid] for fid in ids]
        anchors = {(row["anchor_kind"], _normalized_anchor(row)) for row in members if row.get("anchor")}
        if len(anchors) == 1 and all(row.get("anchor") for row in members):
            kind, anchor = next(iter(anchors))
            _record(file, {"anchor_kind": kind, "anchor": anchor}, (file, 0, 0, kind, anchor, sorted(ids)), ids)
        else:
            _record(file, {"line": line}, (file, 1, line, "", "", sorted(ids)), ids)

    sortable.sort(key=lambda item: item[0])
    return [group for _, group in sortable]


def _can_replace(previous: dict | None, finding: dict) -> bool:
    # An unresolved blocker must retain a blocking successor.
    return (previous is not None and previous["state"] not in CLEARED_STATES
            and (previous["severity"] == "P2") == (finding["severity"] == "P2"))


def effective_owner(item: dict, target_owners: set[str] | None = None) -> str:
    owner = item["reviewer_instance"]
    specialist = item.get("specialist")
    if target_owners is not None and owner not in target_owners and specialist in target_owners:
        return specialist
    return owner


def _apply_review(states: dict[str, dict], review: dict, owners: set[str] | None) -> None:
    for item in review["dispositions"]:
        key = item["finding_id"]
        if key not in states or review["reviewer_instance"] != effective_owner(states[key], owners):
            raise ValueError("Disposition does not belong to this reviewer")
        if states[key]["state"] == "superseded":
            raise ValueError("Cannot return a disposition for a superseded finding")
        states[key] = {**states[key], "state": item["state"], "resolution": item}
    for finding in review["findings"]:
        key = finding["finding_id"]
        if key in states:
            raise ValueError("Repeated review observation identity")
        if finding.get("basis") == "unresolved":
            origin = finding.get("origin_id")
            if (not origin or not _can_replace(states.get(origin), finding)
                    or effective_owner(states[origin], owners) != review["reviewer_instance"]):
                raise ValueError("Unresolved finding requires an active origin owned by this reviewer")
            states[origin] = {**states[origin], "state": "superseded", "superseded_by": key}
        states[key] = {**finding, "state": "open"}
        # Derive a successor only for bundled observations. Keep the source and its ID immutable.
        if owners is not None and review["reviewer_instance"] in _TRANSFERABLE_OWNERS:
            states[key]["specialist"] = f"root/{finding['axis']}"


def latest(rounds: list[dict], adjudications: Sequence[dict] = ()) -> dict[str, dict]:
    states = {}
    for record in rounds:
        owners = None
        if record.get("specialist_routing") is True:
            owners = {review["reviewer_instance"] for review in record["reviews"]}
        for review in record["reviews"]:
            _apply_review(states, review, owners)
    for item in adjudications:
        adj = _adjudication(item, allow_provenance=True)
        key = adj["finding_id"]
        if key in states and "adjudication" in states[key]:
            raise ValueError("Duplicate finding_id in adjudications")
        _check_target(states, key)
        states[key] = {**states[key], "state": adj["disposition"], "adjudication": adj}
    return states


def _check_capacity(path: str, count: int) -> None:
    if count > MAX_DISPOSITIONS:
        raise ValueError(f"Reviewer {path} requires {count} dispositions, exceeding the response limit of {MAX_DISPOSITIONS}")


def blocker_owners(rounds: list[dict], adjudications: Sequence[dict] = (), *, target_owners: set[str] | None = None) -> set[str]:
    prior = latest(rounds, adjudications)
    counts = Counter(effective_owner(prior[key], target_owners) for key in _required(prior))
    for path, count in sorted(counts.items()):
        _check_capacity(path, count)
    return set(counts)


def validate_carried(rounds: list[dict], adjudications: Sequence[dict]) -> None:
    if adjudications:
        if not rounds:
            raise ValueError("Finding adjudications require a prior review round")
        latest(rounds, adjudications)


def settled(context: dict, report: dict) -> bool:
    prior = context.get("prior_review", [])
    prior_adj = context.get("prior_adjudications", [])
    if prior_adj and not prior:
        return False
    if "review_ledger" not in report:
        return not prior and not prior_adj
    history = report["review_ledger"]
    if not isinstance(history, dict):
        return False
    rounds = history.get("rounds")
    if not isinstance(rounds, list):
        raise ValueError("Review ledger rounds must be a list")
    if not rounds or canonical_json_bytes(rounds[:-1]) != canonical_json_bytes(prior):
        return False
    try:
        validate_carried(prior, prior_adj)
    except ValueError:
        return False
    return (canonical_json_bytes(history.get("adjudications", [])) == canonical_json_bytes(prior_adj)
            and not _required(latest(rounds, prior_adj)))


def assigned(rounds: list[dict], path: str, adjudications: Sequence[dict] = (), *, target_owners: set[str] | None = None) -> dict[str, dict]:
    return {key: item for key, item in latest(rounds, adjudications).items() if effective_owner(item, target_owners) == path}


def _valid_new_blocker(row: dict, prior: dict, dispositions: dict) -> bool:
    origin = row.get("origin_id")
    previous = prior.get(origin)
    if origin and not previous:
        return False
    basis = row.get("basis")
    if previous and previous["state"] in ADJUDICATION_DISPOSITIONS and basis != "new-evidence":
        return False
    if basis == "unresolved":
        return _can_replace(previous, row) and dispositions.get(origin, {}).get("state") != "verified"
    if row["severity"] == "P2":
        return True
    if previous and previous["severity"] == "P2" and basis != "new-evidence":
        return False
    return bool(basis in ("regression", "new-evidence") and row.get("justification") and row.get("evidence_refs")
                and row.get("contract_violation") and row.get("material_consequence"))


def _required(prior: dict) -> set[str]:
    return {key for key, item in prior.items() if item["severity"] != "P2" and item["state"] not in CLEARED_STATES}


def unresolved_blocker_count(history: dict, decisions: Sequence[dict]) -> int:
    """Count blockers after carried and current decisions without rewriting the sealed ledger."""
    items = [*history.get("adjudications", ()), *decisions]
    return len(_required(latest(history["rounds"], items)))


def validate_followup(document: dict, prior: dict, verdict: str) -> bool:
    items = document.get("dispositions", [])
    dispositions = {item["finding_id"]: item for item in items}
    required = _required(prior)
    if len(items) != len(dispositions) or not required <= dispositions.keys() <= prior.keys():
        return False
    origins = [row.get("origin_id") for row in document["findings"] if row.get("basis") == "unresolved"]
    if (len(set(origins)) != len(origins)
            or any(prior[key]["state"] in ADJUDICATION_DISPOSITIONS | {"superseded"} for key in dispositions)):
        return False
    if not all(_valid_new_blocker(row, prior, dispositions) for row in document["findings"]):
        return False
    outstanding = any(item["state"] != "verified" and prior[key]["severity"] != "P2" for key, item in dispositions.items())
    blocking = outstanding or any(row["severity"] != "P2" for row in document["findings"])
    return verdict == ("request-changes" if blocking else "approve")


def observation(response: str, identity: dict, verdict: str, *, allowed_axes: frozenset[str] | None = None) -> dict:
    document, spans = _finding_spans(response, allowed_axes)
    observations = []
    for row, span in zip(document["findings"], spans, strict=True):
        source = {**identity, "response_span": span}
        item = {**row, **source, "finding_id": canonical_sha256(source)}
        if fingerprint := location_fingerprint(row):
            item["location_fingerprint"] = fingerprint
        observations.append(item)
    return {**identity, "verdict": verdict, "findings": observations, "dispositions": document.get("dispositions", []),
            "evidence": document["evidence"] if observations else []}


def validate_candidate(rounds: Sequence[dict], candidate: dict) -> None:
    """A packet may supply new evidence for an unchanged candidate commit."""
    if rounds and rounds[0]["baseline"] != candidate["baseline"]:
        raise ValueError("Re-review requires an unchanged baseline and requirements including review scope")
    if any(record["source_digest"] == candidate["source_digest"] for record in rounds):
        raise ValueError("Re-review requires a new packet. This source_digest was already reviewed")


def append(rounds: list[dict], candidate: dict, reviews: list[dict], *,
           bundled: bool = False, adjudications: Sequence[dict] = ()) -> dict:
    validate_candidate(rounds, candidate)
    validate_carried(rounds, adjudications)
    record = {**candidate, "reviews": reviews}
    # Only histories with a bundled triage or paired reviewer need transfer authority on replay.
    if bundled and (any(row["reviewer_instance"] in _TRANSFERABLE_OWNERS for row in reviews)
                    or any(prior.get("specialist_routing") for prior in rounds)):
        record["specialist_routing"] = True
    validation.validate(record, _SCHEMA, "Review ledger round")
    history = [*rounds, record]
    return {"rounds": history, "states": {key: item["state"] for key, item in latest(history, adjudications).items()},
            **({"adjudications": list(adjudications)} if adjudications else {})}


def _context_sha256(item: dict) -> str:
    if isinstance(item.get("raw"), bytes):  # Frozen in memory before transport selection.
        return item["sha256"]
    if "handle" in item:
        return item["handle"]["sha256"]
    return hashlib.sha256(item["text"].encode()).hexdigest()


def _premise(ctx: dict, packet: dict) -> str:
    # Preflight is rebound to every new packet. Compare the attested facts across candidates.
    preflight = ctx.get("preflight", {})
    context = [(item["source"], _context_sha256(item)) for item in ctx.get("context_files", ())]
    return canonical_sha256({
        "packet": packet["premise_sha256"], "evidence": packet.get("operator_evidence", []),
        "repo_view_paths": packet.get("repo_view_paths"),
        "preflight": {k: preflight[k] for k in ("evidence_sha256", "unavailable", "summary") if k in preflight},
        "context": context, **{k: ctx.get(k) for k in ("goal", "task_text", "task_file", "problem_brief")},
        **({"acceptance_checklist": ctx["acceptance_checklist"]} if "acceptance_checklist" in ctx else {}),
        "excerpts": [(row["path"], row["file_sha256"], row["start_line"], row["end_line"])
                     for row in ctx.get("source_excerpts", ())],
        # A declared projection already forces its own reviewer active.
        "extra": {k: v for k, v in ctx["extra"].items() if k != "leaf_projections"},
    })


def candidate(ctx: dict) -> dict:
    packet = ctx["review_packet"]
    repo = packet["repository"]
    if ctx.get("repo_view", {}).get("commit", repo["head"]) != repo["head"]:
        raise ValueError("Engineering review repository view differs from packet head")
    return {"candidate_head": repo["head"], "source_digest": packet["packet_sha256"],
            "premise_sha256": _premise(ctx, packet),
            "baseline": {"repository": repo["id"], "base": repo["base"], "diff_base": repo["diff_base"],
                         "requirements": packet["requirements_sha256"], "scope": ctx["extra"].get("review_scope", "static-only")},
            "changes": packet["head_changes"]}


def display_sources(rounds: list[dict], adjudications: list[dict]) -> tuple[dict, dict, dict]:
    """Index a verified history by attempt and preserve original locations for later dispositions."""
    reviews = {(r["reviewer_instance"], r["run_id"]): r for r in rounds[-1]["reviews"]}
    decisions = {item["finding_id"]: item["disposition"] for item in adjudications}
    states = latest(rounds)
    decisions.update({key: f"superseded by {row['superseded_by']}" for key, row in states.items() if row["state"] == "superseded"})
    return reviews, decisions, states


def _compact_finding(item: dict) -> dict:
    fields = ("finding_id", "reviewer_instance", "axis", "severity", "state", "file", "line", "summary",
              "location_fingerprint", "superseded_by")
    row = {field: item[field] for field in fields if field in item}
    if decision := item.get("adjudication"):
        reason = decision["reason"].encode()
        row["adjudication"] = {
            **{key: decision[key] for key in ("finding_id", "disposition", "decision_id", "source_run_id") if key in decision},
            "reason_sha256": hashlib.sha256(reason).hexdigest(),
            "reason": reason[:240].decode(errors="ignore"),
            "evidence_ref": decision["evidence_ref"].encode()[:120].decode(errors="ignore"),
        }
    return row


def _original_evidence(rounds: list[dict], ids: set[str]) -> dict:
    return {review["run_id"]: review["evidence"] for record in rounds for review in record["reviews"]
            if review["evidence"] and any(row["finding_id"] in ids for row in review["findings"])}


def _brief_findings(rounds: list[dict], prior: dict, required: set[str]) -> tuple[list[dict], dict]:
    recent = {row["finding_id"] for review in rounds[-1]["reviews"] for row in review["findings"]}
    full = required | {key for key in recent if key in prior and prior[key]["state"] not in CLEARED_STATES}
    rows = [item if key in full else _compact_finding(item) for key, item in prior.items()]
    return rows, _original_evidence(rounds, full)


def remediation_paths(before: dict, after: dict) -> list[str]:
    return sorted(key for key in before.keys() | after.keys() if before.get(key, "unchanged") != after.get(key, "unchanged"))


def history_artifacts(ctx: dict) -> dict:
    raw = ctx.get("review_history_artifacts", {})
    if not isinstance(raw, dict):
        raise ValueError("Invalid reviewer history artifacts")
    for owner, handle in raw.items():
        if (not isinstance(handle, dict) or not isinstance(handle.get("provenance"), dict)
                or handle["provenance"].get("reviewer_instance") != owner):
            raise ValueError("Invalid reviewer history artifact")
    return raw


def prepare_brief(ctx: dict, path: str, *, target_owners: set[str] | None = None,
                  paged: bool = True) -> tuple[dict, bytes | None]:
    """Derive the inline obligations and optional reviewer-scoped archive from one verified history."""
    rounds = ctx["prior_review"]
    before, after = rounds[-1], candidate(ctx)
    adjudications = ctx.get("prior_adjudications", ())
    prior = assigned(rounds, path, adjudications, target_owners=target_owners)
    required = _required(prior)
    _check_capacity(path, len(required))
    # Bind all decisions even if the new graph no longer includes their original reviewer.
    digest = canonical_sha256({"rounds": rounds, "adjudications": adjudications} if adjudications else rounds)
    archive, reference = None, {}
    if paged and prior:
        archive = canonical_json_bytes({"history_sha256": digest, "reviewer_instance": path,
                                        "prior_findings": list(prior.values()),
                                        "original_evidence": _original_evidence(rounds, set(prior))})
    if archive is None or len(archive) <= _INLINE_HISTORY_BYTES:
        archive = None
        rows, evidence = _brief_findings(rounds, prior, required)
    else:
        sha = hashlib.sha256(archive).hexdigest()
        reference["history_artifact"] = {"uri": f"review-history/{sha}.json", "sha256": sha, "size": len(archive)}
        # Only receipt metadata moves out of active obligations. Never clip a trigger, fix or citation.
        receipt = {"source_digest", "manifest_digest", "result_sha256", "response_span", "location_fingerprint"}
        rows = [{k: v for k, v in row.items() if k not in receipt} for key, row in prior.items() if key in required]
        evidence = {}
    changed = remediation_paths(before["changes"], after["changes"])
    return {"round": len(rounds) + 1, "previous_head": before["candidate_head"], "candidate_head": after["candidate_head"],
            "baseline": after["baseline"], "remediation_paths": changed, "history_sha256": digest, **reference,
            "prior_findings": rows, "original_evidence": evidence,
            "required_dispositions": sorted(required),
            "instructions": "Return dispositions for every uncleared P0/P1: {finding_id,state,evidence_refs:[citation]}. "
            "Only verified clears a blocker for reviewers. Use open, fixed (claimed only), disputed or deferred otherwise. "
            "Superseded findings are replaced by their successor finding_id; never return dispositions for them. "
            "Operator decisions dismissed and accepted-risk are cleared. Never reopen them via dispositions or basis=unresolved. "
            "Escalating these or P2 requires origin_id, basis=new-evidence and decisive in-scope proof. "
            "Request changes for remaining blockers. For new P0/P1 use basis=unresolved with origin_id, or "
            "basis=regression (remediation) or new-evidence with justification, evidence_refs, contract_violation "
            "and material_consequence. Fingerprints are hints only. Preserve scope and recheck the trigger."}, archive


def brief(ctx: dict, path: str, *, target_owners: set[str] | None = None, paged: bool = True) -> dict:
    return prepare_brief(ctx, path, target_owners=target_owners, paged=paged)[0]
