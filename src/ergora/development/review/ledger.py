"""Immutable engineering review observations and explicit cross-candidate dispositions."""

import json
from collections.abc import Iterator

from ergora._paths import DATA_ROOT
from ergora.configuration import validation
from ergora.identity import canonical_sha256

_SCHEMA = json.loads((DATA_ROOT / "schemas/review-ledger.json").read_text(encoding="utf-8"))


def _start(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in " \r\n\t":
        pos += 1
    return pos


def _finding_spans(text: str) -> Iterator[tuple[dict, list[int]]]:
    """Decode the validated top-level array in place, preserving duplicate rows and original byte offsets."""
    decoder = json.JSONDecoder()
    pos = _start(text, 0) + 1
    while True:
        key, end = decoder.raw_decode(text, _start(text, pos))
        pos = _start(text, _start(text, end) + 1)
        if key == "findings":
            break
        _, end = decoder.raw_decode(text, pos)
        pos = _start(text, end) + 1
    pos = _start(text, pos + 1)
    consumed = 0
    byte_offset = 0
    while text[pos] != "]":
        row, end = decoder.raw_decode(text, pos)
        start = byte_offset + len(text[consumed:pos].encode())
        byte_offset = start + len(text[pos:end].encode())
        yield row, [start, byte_offset]
        consumed = end
        pos = _start(text, end)
        if text[pos] == ",":
            pos = _start(text, pos + 1)


def location_fingerprint(row: dict) -> str | None:
    if not row.get("file") or not row.get("anchor"):
        return None
    anchor = row["anchor"].strip()
    if row["anchor_kind"] == "hunk":
        anchor = " ".join(anchor.split())
    return canonical_sha256({"path": row["file"], "axis": row["axis"], "anchor_kind": row["anchor_kind"], "anchor": anchor})


def latest(rounds: list[dict]) -> dict[str, dict]:
    states = {}
    for record in rounds:
        for review in record["reviews"]:
            for item in review["dispositions"]:
                key = item["finding_id"]
                states[key] = {**states[key], "state": item["state"], "resolution": item}
            for finding in review["findings"]:
                key = finding["finding_id"]
                if key in states:
                    raise ValueError("Repeated review observation identity")
                states[key] = {**finding, "state": "open"}
    return states


def assigned(rounds: list[dict], path: str) -> dict[str, dict]:
    return {key: item for key, item in latest(rounds).items() if item["reviewer_instance"] == path}


def _valid_new_blocker(row: dict, prior: dict, dispositions: dict) -> bool:
    origin = row.get("origin_id")
    previous = prior.get(origin)
    if origin and not previous:
        return False
    if row["severity"] == "P2":
        return True
    basis = row.get("basis")
    if basis == "unresolved":
        return bool(previous and previous["severity"] != "P2" and previous["state"] != "verified"
                    and dispositions.get(origin, {}).get("state") != "verified")
    if previous and previous["severity"] == "P2" and basis != "new-evidence":
        return False
    return bool(basis in ("regression", "new-evidence") and row.get("justification") and row.get("evidence_refs")
                and row.get("contract_violation") and row.get("material_consequence"))


def validate_followup(document: dict, prior: dict, verdict: str) -> bool:
    items = document.get("dispositions", [])
    dispositions = {item["finding_id"]: item for item in items}
    required = {key for key, item in prior.items() if item["severity"] != "P2" and item["state"] != "verified"}
    if len(items) != len(dispositions) or not required <= dispositions.keys() <= prior.keys():
        return False
    if not all(_valid_new_blocker(row, prior, dispositions) for row in document["findings"]):
        return False
    outstanding = any(item["state"] != "verified" and prior[key]["severity"] != "P2" for key, item in dispositions.items())
    blocking = outstanding or any(row["severity"] != "P2" for row in document["findings"])
    return verdict == ("request-changes" if blocking else "approve")


def observation(response: str, identity: dict, verdict: str) -> dict:
    document = json.loads(response)
    observations = []
    for row, span in _finding_spans(response):
        source = {**identity, "response_span": span}
        item = {**row, **source, "finding_id": canonical_sha256(source)}
        if fingerprint := location_fingerprint(row):
            item["location_fingerprint"] = fingerprint
        observations.append(item)
    return {**identity, "verdict": verdict, "findings": observations, "dispositions": document.get("dispositions", []),
            "evidence": document["evidence"] if observations else []}


def append(rounds: list[dict], candidate: dict, reviews: list[dict]) -> dict:
    if any(r["candidate_head"] == candidate["candidate_head"] for r in rounds):
        raise ValueError("A review follow-up requires a new candidate")
    if rounds and rounds[0]["baseline"] != candidate["baseline"]:
        raise ValueError("Review baseline or original requirements changed")
    record = {**candidate, "reviews": reviews}
    validation.validate(record, _SCHEMA, "Review ledger round")
    history = [*rounds, record]
    return {"rounds": history, "states": {key: item["state"] for key, item in latest(history).items()}}


def candidate(ctx: dict) -> dict:
    packet = ctx["review_packet"]
    repo = packet["repository"]
    if ctx.get("repo_view", {}).get("commit", repo["head"]) != repo["head"]:
        raise ValueError("Engineering review repository view differs from packet head")
    return {"candidate_head": repo["head"], "source_digest": packet["packet_sha256"],
            "baseline": {"repository": repo["id"], "base": repo["base"], "diff_base": repo["diff_base"],
                         "requirements": packet["requirements_sha256"], "scope": ctx["extra"].get("review_scope", "static-only")},
            "changes": packet["head_changes"]}


def brief(ctx: dict, path: str) -> dict:
    rounds = ctx["prior_review"]
    before, after = rounds[-1], candidate(ctx)
    changed = sorted(key for key in before["changes"].keys() | after["changes"].keys()
                     if before["changes"].get(key, "unchanged") != after["changes"].get(key, "unchanged"))
    return {"round": len(rounds) + 1, "previous_head": before["candidate_head"], "candidate_head": after["candidate_head"],
            "baseline": after["baseline"], "remediation_paths": changed, "history_sha256": canonical_sha256(rounds),
            "prior_findings": list(assigned(rounds, path).values()),
            "original_evidence": {review["run_id"]: review["evidence"] for record in rounds for review in record["reviews"]
                                  if review["reviewer_instance"] == path and review["evidence"]},
            "instructions": "Return dispositions for every assigned unverified P0/P1: {finding_id,state,evidence_refs:[citation]}. "
            "Only verified clears a blocker. Use open, fixed (claimed only), disputed or deferred otherwise. "
            "For remaining blockers request changes. For new P0/P1 use basis=unresolved with origin_id, or "
            "basis=regression (remediation) or new-evidence (decisive in-scope proof), with justification, "
            "evidence_refs, contract_violation and material_consequence. P2 escalation requires origin_id and new-evidence. "
            "Fingerprint matches are hints only. Preserve scope and independently recheck the original trigger."}
