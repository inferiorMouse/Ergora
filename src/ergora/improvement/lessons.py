"""Distill one verified terminal observation and recall bounded historical advice."""

import hashlib
import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ergora.improvement import memory, rsi_policy, shared_cases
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
_NO_LESSON = {"status": "no-new-lesson"}
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _digest(value) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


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


def _allows_zero_tokens(evidence: dict) -> bool:
    if not isinstance(evidence, dict):
        return False
    return allows_zero_token_failure(evidence.get("terminal_status"), evidence.get("signals"))


def _eligible(evidence: dict) -> bool:
    if not isinstance(evidence, dict):
        return False
    allow_unmetered = _allows_zero_tokens(evidence)
    raw_tokens = evidence.get("metered_tokens")
    tokens_ok = (
        (raw_tokens is None or (type(raw_tokens) is int and raw_tokens >= 0))
        if allow_unmetered
        else (type(raw_tokens) is int and raw_tokens >= 1)
    )
    return (evidence.get("verified") is True and not evidence.get("already_distilled")
            and evidence.get("terminal_status") in ("completed", "failed")
            and _digest(evidence.get("snapshot")) and type(evidence.get("fencing_epoch")) is int and evidence["fencing_epoch"] > 0
            and _text(evidence.get("run_id"), 128) and memory.valid_lesson_scope(evidence.get("repo_scope"))
            and evidence["repo_scope"]["project"] == evidence.get("project")
            and tokens_ok
            and _finite(evidence.get("wall_seconds")) and evidence["wall_seconds"] > 0
            and evidence.get("projection_sha256") == canonical_sha256({k: v for k, v in evidence.items() if k != "projection_sha256"})
            and _expiry(evidence) > datetime.now(UTC))


def _win(signal: dict) -> str | None:
    low, high = signal["ci"]
    effect, threshold = signal["effect"], signal["threshold"]
    if (not all(_finite(x) for x in (low, high, effect, threshold)) or not 0 <= threshold < low <= high
            or effect <= 0 or not all(_digest(signal[k]) for k in ("candidate", "comparator"))
            or signal["candidate"] == signal["comparator"] or signal["parity"] not in ("verified", "not requested")):
        return None
    return (f"Candidate {signal['candidate']} improved on incumbent {signal['comparator']} by {effect:.3%} "
            f"(95% paired interval {low:.3%} to {high:.3%}, parity {signal['parity']}).")


def _constraints(payload):
    rows = payload.get("falsified_constraints", [])
    if not isinstance(rows, list) or len(rows) > 16:
        return []
    return [row for row in rows if isinstance(row, dict)]


def _excluded(row):
    return (any(row.get(key) for key in ("incomplete", "evidence_incomplete", "confounded"))
            or row.get("evidence_complete") is False or row.get("evidence_status") in ("incomplete", "confounded", "unverified"))


def _contradiction(row):
    hypothesis = row.get("hypothesis", row.get("assumption"))
    observation = row.get("observed_contradiction", row.get("observation"))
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
    if (not _digest(review_sha256) or not _digest(digest) or not _text(uri, 2048)
            or receipt.get("artifact_uri") != uri or receipt.get("artifact_sha256") != digest
            or not memory.valid_commit(commit)
            or receipt.get("truncated_evidence_files") or receipt.get("diff_truncated")):
        return []
    if settlement and (settlement["artifact_sha256"] != digest or settlement["review_sha256"] != review_sha256
                       or settlement["measured_candidate"] != commit or settlement.get("evidence_incomplete")):
        return []
    claims = {_contradiction(row) for row in _constraints(producer)
              if row.get("evidence_uri", uri) == uri and row.get("evidence_sha256", digest) == digest
              and row.get("commit", commit) == commit}
    for row in _constraints(settlement or reviewer):
        pair = _contradiction(row)
        if (not pair or row.get("commit", commit) != commit or row.get("applicability_class", "revision_bound") != "revision_bound"
                or row.get("evidence_uri", uri) != uri or row.get("evidence_sha256", digest if settlement else None) != digest):
            continue
        if not settlement and pair not in claims:
            continue
        return [{"category": "falsified_constraints", "assumption": pair[0], "observation": pair[1],
                 "source": {"uri": uri, "revision": digest}, "review_sha256": review_sha256,
                 "commit": commit, "applicability_class": "revision_bound"}]
    return []


def _resolution(signal: dict) -> str | None:
    base, head = signal["base_commit"], signal["head_commit"]
    if (not memory.valid_commit(base) or not memory.valid_commit(head) or base == head
            or not _text(signal["review_attempt"], 64)
            or not _text(signal["diagnosis"]) or not _text(signal["resolution"])):
        return None
    return (f"Verified resolution {head[:12]} (base {base[:12]}, review {signal['review_attempt']}): "
            f"{signal['diagnosis']} -> {signal['resolution']}")


def _claim(signal: dict, status: str) -> str | None:
    if (signal["category"] == "failure_signature" and status == "failed" and _digest(signal["error_sha256"])
            and _text(signal["attempt"], 64) and _text(signal["signature"]) and _text(signal["conditions"])):
        return f"{signal['signature']} occurred under {signal['conditions']}."
    if status == "completed" and signal["category"] == "verified_resolution":
        return _resolution(signal)
    if status == "completed" and signal["category"] == "verified_win":
        return _win(signal)
    if status == "completed" and signal["category"] == "falsified_constraints" and _contradiction(signal):
        return _constraint_claim(signal)
    return None


def _constraint_claim(signal: dict) -> str | None:
    if signal["source"]["uri"].startswith("workspace/"):
        if (not _digest(signal.get("review_sha256")) or signal.get("applicability_class") != "revision_bound"
                or not memory.valid_commit(signal.get("commit"))):
            return None
        return f"The probe contradicted the hypothesis “{signal['assumption']}”. Observed {signal['observation']}."
    return f"The trial falsified {signal['assumption']}. Observed {signal['observation']}."


def select_lesson_signal(evidence: dict) -> dict:
    """Explicit inspection uses the same receipt, novelty, expiry and cost gates."""
    try:
        if _eligible(evidence):
            for signal in evidence["signals"]:
                source = signal["source"]
                memory.validate_source(source)
                if (_digest(source["revision"]) and source["revision"] == evidence["evidence_sha256"]
                        and _text(source["uri"], 2048) and (statement := _claim(signal, evidence["terminal_status"]))):
                    return {"status": "eligible", "signal": signal, "statement": statement}
    except (KeyError, ValueError, TypeError, OverflowError):
        return dict(_NO_LESSON)
    return dict(_NO_LESSON)


def _save(state, evidence, selected):
    signal = selected["signal"]
    card = {**{k: evidence[k] for k in ("run_id", "repo_scope", "evidence_sha256", "terminal_at")},
            "category": signal["category"], "statement": selected["statement"]}
    if "review_sha256" in signal:
        card["repo_scope"] = {**card["repo_scope"], "commit": signal["commit"], "applicability_class": "revision_bound"}
    if card["category"] == "failure_signature":
        card["error_signature"] = signal["signature"]
    doc = memory.record_lesson_card(state, evidence["project"], card, signal["source"],
                                    expires_at=_expiry(evidence).isoformat(), fencing_epoch=evidence["fencing_epoch"])
    return {"status": "recorded", "card": doc} if doc else dict(_NO_LESSON)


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
            "passes": ["Check architecture and duplication, agent friction and measurement honesty against the original observation.",
                       "Test the proposed cause. Would removing an assumption or mechanism explain the observation?"],
            "response_contract": {"evidence_sha256": evidence["evidence_sha256"],
                                  "selected_fact": [signal["category"], None]}}


def _synthesis_marker(state, evidence, category):
    owner = rsi_policy._owner(state, evidence["project"])
    # A sibling of the workflow observer's reservation: either observation may run first.
    key = memory.lesson_id(evidence["project"], {**evidence, "category": category})
    path = owner / ("lesson-" + key + ".json")
    check_input_path(path, state.root)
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
    budget: rsi_policy.ObserverBudget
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
            return None
        original = {k: evidence[k] for k in ("snapshot", "fencing_epoch", "evidence_sha256", "projection_sha256")}
        path = _synthesis_marker(state, evidence, category)
        try:
            row = decode_record(read_regular_bytes(path, max_bytes=32_768, reject_symlink_ancestors=True))
        except FileNotFoundError:
            with state.connect() as db:
                if not memory.lesson_run_current(db, evidence["project"], evidence["run_id"], evidence["fencing_epoch"]):
                    return None
            reservation = _reserve_synthesis(path, original, self.budget)
            if reservation is None:
                return None
            fsync_directory(path.parent.parent)
            fsync_directory(state.root)
            row = self._reply(path, original, reservation, _request(evidence, selected))
        if row and row.get("status") == "confirmed" and row.get("selected_fact") == category and original.items() <= row.items():
            return row, path
        return None


def _current(evidence, recheck, expected):
    try:
        if recheck is None or not _eligible(evidence) or evidence["projection_sha256"] != expected:
            return False
        current = recheck()
        return _eligible(current) and current["projection_sha256"] == expected
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        return False


def distill_lessons(state: State, evidence: dict, *, send: Callable[[dict], dict] | None = None,
                    budget: rsi_policy.ObserverBudget | None = None, recheck: Callable[[], dict] | None = None) -> dict:
    """Reopen the observation outside the owner's short reservation and insert guard."""
    selected = select_lesson_signal(evidence)
    if selected["status"] != "eligible" or not _current(evidence, recheck, evidence["projection_sha256"]):
        return dict(_NO_LESSON)
    if not selected["signal"].get("ambiguous"):
        return _save(state, evidence, selected)
    if send is None or budget is None:
        return dict(_NO_LESSON)
    try:
        pending = _Synthesis(budget, send).run(state, evidence, selected)
    except ValueError:
        return dict(_NO_LESSON)
    if pending is None:
        return dict(_NO_LESSON)
    row, path = pending
    saved = _save(state, evidence, selected) if _current(evidence, recheck, row["projection_sha256"]) else dict(_NO_LESSON)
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


def _bundle(candidates, limit, max_bytes):
    handles, parts, seen = [], [], set()
    size = len(HEADER.encode())
    for card, uri, revision, digest, source in candidates:
        key = (card["evidence_sha256"], card["category"])
        part = f"\n\n[{card['category']}] {uri} sha256={digest}\n{source} sha256={key[0]}\n{card['statement']}"
        cost = len(part.encode())
        if key in seen or size + cost > max_bytes:
            continue
        handles.append({"uri": uri, "revision": revision, "sha256": digest, "category": key[1], "evidence_sha256": key[0],
                        "text_span": [size, size + cost], "backend": card["repo_scope"]["applicability"].get("backend")})
        parts.append(part)
        size += cost
        seen.add(key)
        if len(handles) == limit:
            break
    rendered = HEADER + "".join(parts) if parts else ""
    return {"handles": tuple(handles), "text": rendered, "sha256": hashlib.sha256(rendered.encode()).hexdigest()}


def text_for_backend(bundle: dict, backend: str | None) -> str:
    """Deliver whole selected cards. Historical bundles carried only workflow-wide text."""
    selected = [h for h in bundle["handles"] if h.get("backend") in (None, backend)]
    if len(selected) == len(bundle["handles"]):
        return bundle["text"]
    raw = bundle["text"].encode()
    return HEADER + "".join(raw[start:end].decode() for start, end in (h["text_span"] for h in selected)) if selected else ""


def recall_lessons(state: State, project: str, *, repo_scope: dict, goal: str = "", limit: int = 3,  # noqa: PLR0913, RUF100 - admission API
                   max_bytes: int = 4096, now: datetime | str | None = None, backends: frozenset[str] = frozenset()) -> dict:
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
    return _bundle(candidates, min(limit, 3), min(max_bytes, 4096))
