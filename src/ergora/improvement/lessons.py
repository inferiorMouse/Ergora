"""Distill one verified terminal observation and recall bounded historical advice."""

import hashlib
import math
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ergora.evidence.workspace import capture_complete
from ergora.improvement import memory, observer_budget, shared_cases
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    check_input_path,
    decode_record,
    fsync_directory,
    read_regular_bytes,
    write_atomic_bytes,
)
from ergora.storage.state import State

HEADER = "historical-advisory — Prior observations. Verify against this run's source and receipts before acting."
_REASONS = frozenset({
    "unsettled", "snapshot-drift", "insufficient-evidence", "missing-metering", "no-change", "review-not-approved",
    "host-acceptance-not-configured", "host-acceptance-failed", "no-eligible-signal", "duplicate", "expired",
    "synthesis-required", "synthesis-unconfirmed",
})


def _abstain(reason: object) -> dict:
    if not isinstance(reason, str) or reason not in _REASONS:
        reason = "insufficient-evidence"
    return {"status": "no-new-lesson", "reason": reason}


def _finite(value) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


def _text(value, size=512) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.isprintable() and len(value.encode()) <= size


def _expiry(evidence: dict) -> datetime:
    terminal = memory.parse_expiry(evidence["terminal_at"])
    if terminal is None or terminal > datetime.now(UTC):
        raise ValueError("Missing or future terminal time")
    maximum = memory.lesson_deadline(evidence)
    return min(memory.parse_expiry(evidence.get("expires_at")) or maximum, maximum)


def allows_zero_token_failure(terminal_status: object, signals: object) -> bool:
    """True when all terminal signals are verified zero-token timeout or ambiguous process_exit failures."""
    if terminal_status != "failed" or not isinstance(signals, list) or not signals:
        return False
    for signal in signals:
        if not isinstance(signal, dict) or signal.get("category") != "failure_signature":
            return False
        signature = signal.get("signature")
        ambiguous = signal.get("ambiguous")
        if not isinstance(signature, str):
            return False
        is_timeout = ambiguous is False and signature.startswith("timed_out_") and not signature.endswith("/process_exit")
        is_process_exit = ambiguous is True and signature.endswith("/process_exit")
        if not (is_timeout or is_process_exit):
            return False
    return True


def has_usable_metering(status: object, signals: object, tokens: object) -> bool:
    if allows_zero_token_failure(status, signals):
        return tokens is None or (type(tokens) is int and tokens >= 0)
    return type(tokens) is int and tokens > 0


def _rejection(evidence: dict) -> str | None:
    if evidence.get("verified") is not True:
        return evidence.get("reason") or "insufficient-evidence"
    if evidence.get("terminal_status") not in ("completed", "failed"):
        return "unsettled"
    if evidence.get("already_distilled"):
        return "duplicate"
    if not has_usable_metering(evidence["terminal_status"], evidence.get("signals"), evidence.get("metered_tokens")):
        return "missing-metering"
    if (not memory.valid_digest(evidence.get("snapshot")) or type(evidence.get("fencing_epoch")) is not int or evidence["fencing_epoch"] <= 0
            or not _text(evidence.get("run_id"), 128) or not memory.valid_lesson_scope(evidence.get("repo_scope"))
            or evidence["repo_scope"]["project"] != evidence.get("project")
            or not _finite(evidence.get("wall_seconds")) or evidence["wall_seconds"] <= 0
            or evidence.get("projection_sha256") != canonical_sha256({k: v for k, v in evidence.items() if k != "projection_sha256"})):
        return "insufficient-evidence"
    return "expired" if _expiry(evidence) <= datetime.now(UTC) else None


def _win(signal: dict) -> str | None:
    low, high = signal["ci"]
    effect, threshold = signal["effect"], signal["threshold"]
    if (not all(_finite(x) for x in (low, high, effect, threshold)) or not 0 <= threshold < low <= high
            or effect <= 0 or not all(memory.valid_digest(signal[k]) for k in ("candidate", "comparator"))
            or signal["candidate"] == signal["comparator"] or signal["parity"] not in ("verified", "not requested")):
        return None
    return (f"Candidate {signal['candidate']} improved on incumbent {signal['comparator']} by {effect:.3%} "
            f"(95% paired interval {low:.3%} to {high:.3%}, parity {signal['parity']}).")


def _constraints(payload):
    rows = payload.get("falsified_constraints", [])
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _excluded(row):
    return (any(row.get(key) for key in ("incomplete", "evidence_incomplete", "confounded"))
            or row.get("evidence_complete") is False or row.get("evidence_status") in ("incomplete", "confounded", "unverified"))


def _contradiction(row):
    hypothesis = row.get("hypothesis")
    observation = row.get("observation")
    if (_text(hypothesis) and _text(observation) and hypothesis.strip().casefold() != observation.strip().casefold()
            and not _excluded(row)):
        return hypothesis, observation
    return None


def workspace_diagnostic_signals(node, producer, reviewer, review_sha256, settlement):
    """Accept structured contradictions only from authenticated, independent leaf results."""
    if _excluded(producer) or _excluded(reviewer):
        return []
    receipt, artifact = node["workspace_receipt"], node["workspace_artifact"]
    uri, digest = artifact["uri"], artifact["sha256"]
    commit = receipt.get("round_end_head")
    if (not memory.valid_digest(review_sha256) or not memory.valid_workspace_artifact(uri, digest)
            or receipt.get("artifact_uri") != uri or receipt.get("artifact_sha256") != digest
            or not memory.valid_commit(commit) or receipt.get("git_observations_ok") is not True
            or receipt.get("native_interruption") or not capture_complete(receipt)):
        return []
    if settlement and (settlement["artifact_sha256"] != digest or settlement["review_sha256"] != review_sha256
                       or settlement["measured_candidate"] != commit or settlement.get("evidence_incomplete")):
        return []
    claims = {_contradiction(row) for row in _constraints(producer)
              if row.get("evidence_uri", uri) == uri and row.get("evidence_sha256", digest) == digest
              and row.get("commit", commit) == commit}
    signals = []
    seen = set()
    for row in _constraints(settlement or reviewer):
        pair = _contradiction(row)
        if (not pair or row.get("commit", commit) != commit or row.get("applicability_class", "revision_bound") != "revision_bound"
                or row.get("evidence_uri", uri) != uri or row.get("evidence_sha256", digest) != digest):
            continue
        if pair in seen or (not settlement and pair not in claims):
            continue
        seen.add(pair)
        signals.append({"category": "falsified_constraints", "assumption": pair[0], "observation": pair[1],
                        "source": {"uri": uri, "revision": digest}, "review_sha256": review_sha256,
                        "commit": commit, "applicability_class": "revision_bound"})
    return signals


def _resolution(signal: dict, scope: dict) -> str | None:
    base, head = signal["base_commit"], signal["head_commit"]
    proof = signal.get("resolution_proof", {})
    if (base != scope["commit"] or not memory.valid_resolution_proof(proof, scope, signal["source"])
            or head != proof["head_commit"] or signal["review_attempt"] != proof["review_attempt"]
            or not _text(signal["diagnosis"]) or not _text(signal["resolution"])):
        return None
    return (f"Verified resolution {head} (base {base}, review {signal['review_attempt']}): "
            f"{signal['diagnosis']} -> {signal['resolution']}")


def _claim(signal: dict, evidence: dict) -> str | None:
    status = evidence["terminal_status"]
    if (signal["category"] == "failure_signature" and status == "failed" and memory.valid_digest(signal["error_sha256"])
            and _text(signal["attempt"], 64) and _text(signal["signature"]) and _text(signal["conditions"])):
        return f"{signal['signature']} occurred under {signal['conditions']}."
    if status == "completed" and signal["category"] == "verified_resolution":
        return _resolution(signal, evidence["repo_scope"])
    if status == "completed" and signal["category"] == "verified_win":
        return _win(signal)
    if (status == "completed" and signal["category"] == "falsified_constraints"
            and _contradiction({**signal, "hypothesis": signal.get("assumption")})):
        return _constraint_claim(signal)
    return None


def _constraint_claim(signal: dict) -> str | None:
    if signal["source"]["uri"].startswith("workspace/"):
        if (not memory.valid_digest(signal.get("review_sha256")) or signal.get("applicability_class") != "revision_bound"
                or not memory.valid_commit(signal.get("commit"))):
            return None
        return f"The probe contradicted the hypothesis “{signal['assumption']}”. Observed {signal['observation']}."
    return f"The trial falsified {signal['assumption']}. Observed {signal['observation']}."


def select_lesson_signal(evidence: dict) -> dict:
    """Explicit inspection uses the same receipt, novelty, expiry and cost gates."""
    if not isinstance(evidence, dict):
        return _abstain("insufficient-evidence")
    try:
        if reason := _rejection(evidence):
            return _abstain(reason)
        if not evidence["signals"]:
            return _abstain(evidence.get("reason", "no-eligible-signal"))
        for signal in evidence["signals"]:
            source = signal["source"]
            memory.validate_source(source)
            if (memory.valid_digest(source["revision"]) and source["revision"] == evidence["evidence_sha256"]
                    and _text(source["uri"], 2048) and (statement := _claim(signal, evidence))):
                return {"status": "eligible", "signal": signal, "statement": statement}
    except (KeyError, ValueError, TypeError, OverflowError):
        return _abstain("insufficient-evidence")
    return _abstain("no-eligible-signal")


def _save(state, evidence, selected):
    signal = selected["signal"]
    card = {**{k: evidence[k] for k in ("run_id", "repo_scope", "evidence_sha256", "terminal_at")},
            "category": signal["category"], "statement": selected["statement"]}
    if card["category"] == "verified_resolution":
        card["resolution_proof"] = signal["resolution_proof"]
    if card["category"] == "falsified_constraints" and signal["source"]["uri"].startswith("workspace/"):
        card["review_sha256"] = signal["review_sha256"]
        card["repo_scope"] = {**card["repo_scope"], "commit": signal["commit"], "applicability_class": "revision_bound"}
    if card["category"] == "failure_signature":
        card["error_signature"] = signal["signature"]
    outcome = memory.record_lesson_card(state, evidence["project"], card, signal["source"],
                                        expires_at=_expiry(evidence).isoformat(), fencing_epoch=evidence["fencing_epoch"])
    return outcome if outcome["status"] == "recorded" else _abstain(outcome["status"])


def _request(evidence, selected):
    signal = selected["signal"]
    fields = {"failure_signature": ("attempt", "error_sha256", "signature", "conditions"),
              "verified_win": ("comparator", "candidate", "effect", "ci", "parity", "threshold"),
              "falsified_constraints": ("assumption", "observation"),
              "verified_resolution": ("base_commit", "head_commit", "review_attempt", "diagnosis", "resolution")}
    return {"operation": "distill-lesson", "mode": "read-only", "snapshot": evidence["snapshot"],
            "run_id": evidence["run_id"], "evidence_sha256": evidence["evidence_sha256"],
            "signal": {k: signal[k] for k in ("source", "category", *fields[signal["category"]])},
            "applicability": evidence["repo_scope"]["applicability"].copy(),
            "response_contract": {"evidence_sha256": evidence["evidence_sha256"],
                                  "selected_fact": [signal["category"], None]}}


def _synthesis_marker(state, evidence, category):
    project = evidence["project"]
    state.project(project)
    owner = state.root / "retrospectives" / hashlib.sha256(project.encode()).hexdigest()
    key = memory.lesson_id(project, {**evidence, "category": category})
    path = owner / ("lesson-" + key + ".json")
    check_input_path(path, state.root)
    owner.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _reserve_synthesis(path, original, budget):
    budget.remaining()
    marker = {**original, "status": "reserved", "tokens": budget.tokens}
    try:
        write_atomic_bytes(path, canonical_json_bytes(marker), exclusive=True)
    except FileExistsError:
        return None
    return budget.reserve(marker["tokens"])


@dataclass
class _Synthesis:
    budget: observer_budget.ObserverBudget
    send: Callable[[dict], dict]

    def _reply(self, path, original, reservation, request):
        before = reservation.tokens
        try:
            reply = reservation.invoke(self.send, request)
        except (OSError, ValueError, RuntimeError):
            # A transport may have spent the entire reservation even if the receipt was lost.
            return None
        self.budget.tokens += reservation.tokens
        fact = request["signal"]["category"]
        selected = reply == {"evidence_sha256": original["evidence_sha256"], "selected_fact": fact}
        row = {**original, "status": "confirmed", "tokens": before - reservation.tokens, "selected_fact": fact if selected else None}
        write_atomic_bytes(path, canonical_json_bytes(row))
        return row

    def run(self, state, evidence, selected):
        category = selected["signal"]["category"]
        if memory.lesson_recorded(state, evidence["project"], {**evidence, "category": category}):
            return "duplicate"
        original = {k: evidence[k] for k in ("snapshot", "fencing_epoch", "evidence_sha256", "projection_sha256")}
        path = _synthesis_marker(state, evidence, category)
        try:
            row = decode_record(read_regular_bytes(path, max_bytes=32_768, reject_symlink_ancestors=True))
        except FileNotFoundError:
            with state.connect() as db:
                if not memory.lesson_run_current(db, evidence["project"], evidence["run_id"], evidence["fencing_epoch"]):
                    return "snapshot-drift"
            reservation = _reserve_synthesis(path, original, self.budget)
            if reservation is None:
                return "synthesis-unconfirmed"
            fsync_directory(path.parent.parent)
            fsync_directory(state.root)
            row = self._reply(path, original, reservation, _request(evidence, selected))
        if row and not original.items() <= row.items():
            return "snapshot-drift"
        if row and row.get("status") == "confirmed" and row.get("selected_fact") == category:
            return row, path
        return "synthesis-unconfirmed"


def _current(evidence, recheck, expected):
    try:
        if recheck is None or _rejection(evidence) or evidence["projection_sha256"] != expected:
            return False
        current = recheck()
        return isinstance(current, dict) and _rejection(current) is None and current["projection_sha256"] == expected
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        return False


def distill_lessons(state: State, evidence: dict, *, send: Callable[[dict], dict] | None = None,
                    budget: observer_budget.ObserverBudget | None = None, recheck: Callable[[], dict] | None = None) -> dict:
    """Reopen the observation outside the owner's short reservation and insert guard."""
    selected = select_lesson_signal(evidence)
    if selected["status"] != "eligible":
        return selected
    if not _current(evidence, recheck, evidence["projection_sha256"]):
        return _abstain("snapshot-drift")
    if not selected["signal"].get("ambiguous"):
        return _save(state, evidence, selected)
    if send is None or budget is None:
        return _abstain("synthesis-required")
    try:
        pending = _Synthesis(budget, send).run(state, evidence, selected)
    except ValueError:
        pending = "synthesis-unconfirmed"
    if isinstance(pending, str):
        return _abstain(pending)
    row, path = pending
    saved = _save(state, evidence, selected) if _current(evidence, recheck, row["projection_sha256"]) else _abstain("snapshot-drift")
    # Keep only the metering/identity marker once SQLite owns the claim, including after a concurrent retry.
    write_atomic_bytes(path, canonical_json_bytes({**row, "selected_fact": None, "status": "settled"}))
    return saved


def _within_lifetime(card, instant):
    terminal = memory.parse_expiry(card["terminal_at"])
    return terminal is not None and terminal <= instant < memory.lesson_deadline(card)


def _local_candidates(state, project, scope, instant, backends) -> Iterator[tuple]:
    for doc in memory.list_active_local(state, project, now=instant):
        card = memory.lesson_from_markdown(doc["text"], doc["source"])
        if (card and doc.get("expires_at") and _within_lifetime(card, instant)
                and memory.lesson_applies(card["repo_scope"], scope, backends=backends)
                and memory.lesson_id(project, card) == doc["id"]):
            uri = f"memory://{project}/{doc['id']}/{doc['revision']}"
            yield card, uri, doc["revision"], canonical_sha256(doc), doc["source"]["uri"]
    library = Path(scope.get("shared_library", state.root))
    for card, record in shared_cases.applicable_lesson_cards(library, scope, instant, backends=backends):
        if not _within_lifetime(card, instant):
            continue
        uri = f"shared-case://{record['id']}/{record['revision']}"
        yield card, uri, record["revision"], record["sha256"], record["sources"][0]["uri"]


def _rank(candidate, target, goal):
    card, uri, *_ = candidate
    scope = card["repo_scope"]
    signature = card.get("error_signature", "").casefold()
    words = set(re.findall(r"[^\W_]+", goal))
    relevant = words.intersection(re.findall(r"[^\W_]+", card["statement"].casefold()))
    observed = datetime.fromisoformat(card["terminal_at"])
    return (scope["applicability"] != target["applicability"], not (signature and signature in goal),
            -len(relevant), -observed.timestamp(), uri)


def _render_cards(cards: list[tuple[dict, str]]) -> dict:
    handles, parts = [], []
    size = len(HEADER.encode())
    for handle, part in cards:
        end = size + len(part.encode())
        handles.append({**handle, "text_span": [size, end]})
        parts.append(part)
        size = end
    rendered = HEADER + "".join(parts) if parts else ""
    return {"handles": tuple(handles), "text": rendered, "sha256": hashlib.sha256(rendered.encode()).hexdigest()}


def _bundle(candidates, limit, max_bytes):
    cards, seen = [], set()
    size = len(HEADER.encode())
    for card, uri, revision, digest, source in candidates:
        key = (card["evidence_sha256"], card["category"])
        part = f"\n\n[{card['category']}] {uri} sha256={digest}\n{source} sha256={key[0]}\n{card['statement']}"
        cost = len(part.encode())
        if key in seen or size + cost > max_bytes:
            continue
        handle = {"uri": uri, "revision": revision, "sha256": digest, "category": key[1], "evidence_sha256": key[0],
                  "backend": card["repo_scope"]["applicability"].get("backend")}
        cards.append((handle, part))
        size += cost
        seen.add(key)
        if len(cards) == limit:
            break
    return _render_cards(cards)


def _select_cards(bundle: dict, backend: str | None) -> dict:
    raw = bundle["text"].encode()
    cards = []
    for handle in bundle["handles"]:
        if handle.get("backend") in (None, backend):
            start, end = handle["text_span"]
            cards.append((handle, raw[start:end].decode()))
    return _render_cards(cards)


def neutral_premise_cards(recalled: dict) -> dict:
    """Freeze one shared Round-1 bundle with only workflow-wide cards and their new byte spans."""
    return _select_cards(recalled, None)


def text_for_backend(bundle: dict, backend: str | None = None) -> str:
    """Omit backend-specific advice unless an explicit matching backend was requested."""
    if backend is not None and all(h.get("backend") in (None, backend) for h in bundle["handles"]):
        return bundle["text"]
    return _select_cards(bundle, backend)["text"]


def handles_for_backend(bundle: dict, backend: str | None = None) -> list[dict]:
    """Return exact delivered handles for backend with byte span lengths."""
    result: list[dict] = []
    for handle in bundle.get("handles") or ():
        if handle.get("backend") not in (None, backend):
            continue
        span = handle.get("text_span")
        span_bytes = (int(span[1]) - int(span[0])) if isinstance(span, list) and len(span) == 2 else 0
        uri = str(handle.get("uri") or "")
        entry = {
            "kind": "shared_case" if uri.startswith("shared-case://") else "lesson",
            "id": uri.split("/")[-2] if "/" in uri else uri,
            "revision": int(handle.get("revision") or 0),
            "sha256": str(handle.get("sha256") or ""),
            "uri": uri,
            "bytes": max(0, span_bytes),
        }
        if isinstance(handle.get("category"), str) and handle["category"].strip():
            entry["category"] = handle["category"].strip()
        result.append(entry)
    return result


def common_premise_digest(components: Mapping[str, object]) -> str:
    """Bind the entire shared premise. Callers keep critic-specific routing outside it."""
    return canonical_sha256(dict(components))


def recall_lessons(state: State, project: str, *, repo_scope: dict, goal: str = "", limit: int = 3,  # noqa: PLR0913, RUF100 - admission API
                   max_bytes: int = 4096, now: datetime | str | None = None, backends: frozenset[str] = frozenset(),
                   observation: dict | None = None) -> dict:
    """Return handles, text and its SHA-256 to freeze at admission.

    repo_scope binds project, repo_identity, full commit and applicability (workflow plus causal facts).
    An explicit shared_library selects an existing local library. The default is the state root's cases/.
    """
    if type(limit) is not int or type(max_bytes) is not int:
        raise ValueError("Lesson count and byte budget must be integers")
    candidates = []
    if limit > 0 and max_bytes > 0 and memory.valid_lesson_scope(repo_scope) and repo_scope["project"] == project:
        eligible = _local_candidates(state, project, repo_scope, memory.observation_time(now), backends)
        candidates = sorted(eligible, key=lambda card: _rank(card, repo_scope, goal.casefold()))
    bundle = _bundle(candidates, min(limit, 3), min(max_bytes, 4096))
    if observation is not None:
        unique_eligible = len({(card["evidence_sha256"], card["category"]) for card, *_ in candidates})
        observation.update({
            "lessons_eligible_before_limit": unique_eligible,
            "lessons_offered": len(bundle["handles"]),
            "lessons_delivered_bytes": len(bundle["text"].encode("utf-8")),
            "offered_pointers": [
                {
                    "kind": "shared_case" if handle["uri"].startswith("shared-case://") else "lesson",
                    "id": handle["uri"].split("/")[-2] if "/" in handle["uri"] else handle["uri"],
                    "revision": int(handle["revision"]),
                    "sha256": handle["sha256"],
                    "match_reason": handle["category"],
                }
                for handle in bundle["handles"]
            ],
        })
    return bundle
