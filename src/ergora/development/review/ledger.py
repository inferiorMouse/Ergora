"""Immutable engineering review observations and explicit cross-candidate dispositions."""

import json
import re
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from ergora._paths import DATA_ROOT
from ergora.configuration import validation
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.storage.assets import parse_json, read_raw

RESPONSE_SCHEMA = json.loads((DATA_ROOT / "schemas/engineering-review-response.json").read_bytes())
MAX_DISPOSITIONS: int = RESPONSE_SCHEMA["properties"]["dispositions"]["maxItems"]
_SCHEMA = json.loads((DATA_ROOT / "schemas/review-ledger.json").read_text(encoding="utf-8"))


ADJUDICATION_DISPOSITIONS = frozenset({"dismissed", "accepted-risk"})
CLEARED_STATES = frozenset({"verified", "dismissed", "accepted-risk", "superseded"})
_FIELDS = {"finding_id", "disposition", "reason", "evidence_ref", "actor"}
_PROVENANCE = {"source_run_id", "decision_id", "recorded_at"}


def _text(item: dict, field: str, limit: int) -> str:
    value = item.get(field, "operator" if field == "actor" else None)
    if (not isinstance(value, str) or not value.strip() or len(value.strip()) > limit or "\0" in value
            or (field != "reason" and ("\r" in value or "\n" in value))):
        raise ValueError(f"Invalid finding adjudication {field} (limit {limit} characters)")
    return value.strip()


def _adjudication(item: dict, *, allow_provenance: bool) -> dict[str, str]:
    if not isinstance(item, dict):
        raise ValueError("Each finding adjudication must be a JSON object")
    allowed = _FIELDS | _PROVENANCE if allow_provenance else _FIELDS
    if item.keys() - allowed:
        raise ValueError("Unknown finding adjudication fields")
    fid, disposition = item.get("finding_id"), item.get("disposition")
    if not isinstance(fid, str) or not re.fullmatch(r"[a-f0-9]{64}", fid):
        raise ValueError("Invalid review finding_id, expected 64 lowercase hex characters")
    if not isinstance(disposition, str) or disposition not in ADJUDICATION_DISPOSITIONS:
        raise ValueError("Finding disposition must be dismissed or accepted-risk")
    return {"finding_id": fid, "disposition": disposition, "reason": _text(item, "reason", 2048),
            "evidence_ref": _text(item, "evidence_ref", 512), "actor": _text(item, "actor", 128),
            **{key: _text(item, key, 128) for key in _PROVENANCE & item.keys()}}


def normalize_adjudications(items: Sequence[dict]) -> tuple[dict[str, str], ...]:
    """Canonicalize one operator decision. A review chain may contain many such decisions."""
    if not isinstance(items, Sequence) or not 1 <= len(items) <= 64:
        raise ValueError("Expected 1 to 64 finding adjudications")
    rows = [_adjudication(item, allow_provenance=False) for item in items]
    if len({row["finding_id"] for row in rows}) != len(rows):
        raise ValueError("Duplicate finding_id in adjudications")
    return tuple(sorted(rows, key=lambda row: row["finding_id"]))


def parse_adjudication_cli_args(raw_specs: Sequence[str] | None, file_path: Path | None) -> list[dict[str, str]] | None:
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
    return list(normalize_adjudications(items))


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


def _finding_spans(text: str) -> tuple[dict, list[list[int]]]:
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
    validation.validate(document, RESPONSE_SCHEMA, "Engineering review")
    return document, spans


def location_fingerprint(row: dict) -> str | None:
    if not row.get("file") or not row.get("anchor"):
        return None
    anchor = row["anchor"].strip()
    if row["anchor_kind"] == "hunk":
        anchor = " ".join(anchor.split())
    return canonical_sha256({"path": row["file"], "axis": row["axis"], "anchor_kind": row["anchor_kind"], "anchor": anchor})


def _can_replace(previous: dict | None, finding: dict) -> bool:
    # An unresolved blocker must retain a blocking successor.
    return (previous is not None and previous["state"] not in CLEARED_STATES
            and (previous["severity"] == "P2") == (finding["severity"] == "P2"))


def _apply_review(states: dict[str, dict], review: dict) -> None:
    for item in review["dispositions"]:
        key = item["finding_id"]
        if key not in states or review["reviewer_instance"] != states[key]["reviewer_instance"]:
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
                    or states[origin]["reviewer_instance"] != review["reviewer_instance"]):
                raise ValueError("Unresolved finding requires an active origin owned by this reviewer")
            states[origin] = {**states[origin], "state": "superseded", "superseded_by": key}
        states[key] = {**finding, "state": "open"}


def latest(rounds: list[dict], adjudications: Sequence[dict] = ()) -> dict[str, dict]:
    states = {}
    for record in rounds:
        for review in record["reviews"]:
            _apply_review(states, review)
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


def blocker_owners(rounds: list[dict], adjudications: Sequence[dict] = ()) -> set[str]:
    prior = latest(rounds, adjudications)
    counts = Counter(prior[key]["reviewer_instance"] for key in _required(prior))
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


def assigned(rounds: list[dict], path: str, adjudications: Sequence[dict] = ()) -> dict[str, dict]:
    return {key: item for key, item in latest(rounds, adjudications).items() if item["reviewer_instance"] == path}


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


def minimum_followup_ledger(context: dict, reviewers: Sequence[tuple[str, str]]) -> dict:
    """Budget mandatory fields only. Independent shortest values are never review evidence."""
    prior = context["prior_review"]
    adjudications = context.get("prior_adjudications", [])
    current = latest(prior, adjudications)
    states = {key: item["state"] for key, item in current.items()}
    dispositions: dict[str, list[dict]] = {path: [] for path, _ in reviewers}
    for key in sorted(_required(current)):
        states[key] = "open"
        dispositions[current[key]["reviewer_instance"]].append(
            {"finding_id": key, "state": "open", "evidence_refs": ["x"]}
        )
    record = candidate(context)
    reviews = []
    for path, axis in reviewers:
        provenance = {
            "node": path, "declared_backend": "x", "declared_model": "x", "effective_backend": "x",
            "effective_model": "x", "substituted": False, "fallback_decision_id": None, "fallback_reason": None,
        }
        reviews.append({
            "reviewer_instance": path, "axis": axis, "run_id": "0" * 32, "result_sha256": "0" * 64,
            "source_digest": record["source_digest"], "manifest_digest": "0" * 64, "effort": None,
            "provenance": {**provenance, "rotation_achieved": True}, "verdict": "approve",
            "findings": [], "evidence": [], "dispositions": dispositions[path],
        })
    return {"rounds": [*prior, {**record, "reviews": reviews}], "states": states,
            **({"adjudications": adjudications} if adjudications else {})}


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


def observation(response: str, identity: dict, verdict: str) -> dict:
    document, spans = _finding_spans(response)
    observations = []
    for row, span in zip(document["findings"], spans, strict=True):
        source = {**identity, "response_span": span}
        item = {**row, **source, "finding_id": canonical_sha256(source)}
        if fingerprint := location_fingerprint(row):
            item["location_fingerprint"] = fingerprint
        observations.append(item)
    return {**identity, "verdict": verdict, "findings": observations, "dispositions": document.get("dispositions", []),
            "evidence": document["evidence"] if observations else []}


def append(rounds: list[dict], candidate: dict, reviews: list[dict], *, adjudications: Sequence[dict] = ()) -> dict:
    if any(r["candidate_head"] == candidate["candidate_head"] for r in rounds):
        raise ValueError("A review follow-up requires a new candidate")
    if rounds and rounds[0]["baseline"] != candidate["baseline"]:
        raise ValueError("Review baseline or original requirements changed")
    validate_carried(rounds, adjudications)
    record = {**candidate, "reviews": reviews}
    validation.validate(record, _SCHEMA, "Review ledger round")
    history = [*rounds, record]
    return {"rounds": history, "states": {key: item["state"] for key, item in latest(history, adjudications).items()},
            **({"adjudications": list(adjudications)} if adjudications else {})}


def candidate(ctx: dict) -> dict:
    packet = ctx["review_packet"]
    repo = packet["repository"]
    if ctx.get("repo_view", {}).get("commit", repo["head"]) != repo["head"]:
        raise ValueError("Engineering review repository view differs from packet head")
    return {"candidate_head": repo["head"], "source_digest": packet["packet_sha256"],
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


def _brief_findings(rounds: list[dict], path: str, prior: dict) -> tuple[list[dict], dict]:
    recent = {row["finding_id"] for review in rounds[-1]["reviews"] for row in review["findings"]}
    full = {key for key, item in prior.items() if item["state"] not in CLEARED_STATES
            and (item["severity"] != "P2" or key in recent)}
    fields = ("finding_id", "reviewer_instance", "axis", "severity", "state", "file", "line", "summary",
              "location_fingerprint", "adjudication", "superseded_by")
    rows = [
        item if key in full
        else {field: item[field] for field in fields if field in item}
        for key, item in prior.items()
    ]
    evidence = {
        review["run_id"]: review["evidence"] for record in rounds for review in record["reviews"]
        if review["reviewer_instance"] == path and review["evidence"]
        and any(row["finding_id"] in full for row in review["findings"])
    }
    return rows, evidence


def brief(ctx: dict, path: str) -> dict:
    rounds = ctx["prior_review"]
    before, after = rounds[-1], candidate(ctx)
    adjudications = ctx.get("prior_adjudications", ())
    prior = assigned(rounds, path, adjudications)
    required = _required(prior)
    _check_capacity(path, len(required))
    rows, evidence = _brief_findings(rounds, path, prior)
    # Bind all decisions even if the new graph no longer includes their original reviewer.
    history = {"rounds": rounds, "adjudications": adjudications} if adjudications else rounds
    changed = sorted(key for key in before["changes"].keys() | after["changes"].keys()
                     if before["changes"].get(key, "unchanged") != after["changes"].get(key, "unchanged"))
    return {"round": len(rounds) + 1, "previous_head": before["candidate_head"], "candidate_head": after["candidate_head"],
            "baseline": after["baseline"], "remediation_paths": changed, "history_sha256": canonical_sha256(history),
            "prior_findings": rows, "original_evidence": evidence,
            "required_dispositions": sorted(required),
            "instructions": "Return dispositions for every uncleared P0/P1: {finding_id,state,evidence_refs:[citation]}. "
            "Only verified clears a blocker for reviewers. Use open, fixed (claimed only), disputed or deferred otherwise. "
            "Superseded findings are replaced by their successor finding_id; never return dispositions for them. "
            "Operator decisions dismissed and accepted-risk are cleared. Never reopen them via dispositions or basis=unresolved. "
            "Escalating these or P2 requires origin_id, basis=new-evidence and decisive in-scope proof. "
            "Request changes for remaining blockers. For new P0/P1 use basis=unresolved with origin_id, or "
            "basis=regression (remediation) or new-evidence with justification, evidence_refs, contract_violation "
            "and material_consequence. Fingerprints are hints only. Preserve scope and recheck the trigger."}
