"""Validate required flow maps and extract bounded blocker references from leaf results."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from ergora.agents.workflows import flow_map
from ergora.autopilot.attempts import _agent_receipts, _receipts, _routing
from ergora.autopilot.inputs import _admission
from ergora.storage.assets import parse_json
from ergora.storage.state import State

_SHA256_HEX_RE = re.compile(r"^[a-f0-9]{64}$")
_ADVISORY_OPEN_RE = re.compile(
    r"^```(advisory[-_]?blocker[-_]?handoffs|blocker[-_]?handoffs|json)[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE,
)
_ADVISORY_CLOSE_RE = re.compile(r"^```[ \t]*\r?$", re.MULTILINE)
_MAX_ADVISORY_BLOCK_BYTES = 16_384
_MAX_ADVISORY_ITEMS_PER_LEAF = 16
_REQUIRED_ADVISORY_KEYS = frozenset({"blocker", "suggested_direction", "evidence_ref"})
_EVIDENCE_REF_KEYS = frozenset({"producer_leaf", "leaf", "run", "run_id", "round", "local_id", "id"})
_MAX_EVIDENCE_REF_CHARS = 256
_MAX_EVIDENCE_REF_PART_CHARS = 128


def _original_upstream_evidence(
    state: State, run: dict[str, Any], leaf: dict[str, Any], nstate: dict[str, Any], consumer: str,
) -> tuple[_agent_receipts.VerifiedLeafReceipt, dict[str, str]]:
    run_id = nstate.get("last_run_id")
    detail = f"cannot verify upstream evidence from {leaf['path']} (Run {run_id})"
    try:
        original = _receipts.verify_leaf(state, run, leaf)
    except _agent_receipts.ReceiptVerificationError as error:
        raise _routing.LeafAdmissionRejectionError(consumer, f"{detail}: {error}") from error
    ref = original.receipt
    return original, {
        "instance": ref["node"], "run_id": ref["agent_run_id"],
        "input_digest": ref["input_digest"], "result_sha256": ref["result_sha256"],
    }


def extract_flow_map_identities(initial_context: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Extract canonical original baseline/source SHA identities required by ``required_flow_map``."""
    extra = initial_context.get("extra") if isinstance(initial_context, dict) else None
    if not isinstance(extra, dict):
        return None, "missing-original-identities"
    baseline = extra.get("baseline")
    source = extra.get("source")
    if not isinstance(baseline, dict) or not isinstance(source, dict):
        return None, "missing-original-identities"
    raw_sha = baseline.get("raw_sha256")
    source_sha = source.get("source_sha256")
    if (
        not isinstance(raw_sha, str)
        or _SHA256_HEX_RE.fullmatch(raw_sha) is None
        or not isinstance(source_sha, str)
        or _SHA256_HEX_RE.fullmatch(source_sha) is None
    ):
        return None, "missing-original-identities"
    return {"baseline": dict(baseline), "source": dict(source)}, None


class FlowMapBlockError(flow_map.FlowMapBlocked):
    """Autopilot pre-dispatch FlowMap block preserving canonical reason, producer metadata, and consumer leaf."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        producer: dict[str, Any] | None = None,
        leaf_path: str | None = None,
    ) -> None:
        super().__init__(message, producer)
        self.reason = reason
        self.leaf_path = leaf_path


def _validate_required_flow_map_response(
    run: dict[str, Any],
    leaf: dict[str, Any],
    producer_leaf: dict[str, Any],
    nstate: dict[str, Any],
    verified_payload: tuple[dict[str, Any], str | None],
) -> None:
    document, producer_task_sha256 = verified_payload
    producer = {
        "instance": producer_leaf["path"],
        "run_id": str(nstate.get("last_run_id") or ""),
        "input_digest": str(nstate.get("last_input_digest") or ""),
        "result_sha256": str(nstate.get("output_sha256") or ""),
    }
    expected_task_sha256 = str(nstate.get("last_task_sha256") or "")
    initial_context = run.get("initial_context")
    original: Any = initial_context.get("extra") if isinstance(initial_context, dict) else None
    try:
        flow_map.validate_flow_map_payload(
            original,
            document,
            expected_task_sha256=expected_task_sha256,
            producer_task_sha256=producer_task_sha256,
            producer=producer,
        )
    except flow_map.FlowMapBlocked as error:
        reason = str(error)
        run_label = producer["run_id"] or "custom-runner"
        raise FlowMapBlockError(
            f"Autopilot leaf {leaf['path']} FlowMap check blocked ({reason}) "
            f"from {producer_leaf['path']} (Run {run_label})",
            reason=reason,
            producer=producer,
            leaf_path=leaf["path"],
        ) from error


def _check_required_flow_map_producer(run: dict[str, Any], leaf: dict[str, Any], by_path: dict[str, dict[str, Any]]) -> str | None:
    port = leaf.get("required_flow_map")
    if not isinstance(port, str) or not port:
        return None
    producer = leaf.get("flow_map_producer")
    dependencies = set(leaf.get("depends_on") or ())
    if not isinstance(producer, str) or producer not in by_path or producer not in dependencies:
        raise FlowMapBlockError(
            f"Autopilot leaf {leaf['path']} requires FlowMap port {port!r}, "
            "but no upstream FlowMap producer leaf exists in its depends_on graph",
            reason="unverified-producer",
            producer=None,
            leaf_path=leaf["path"],
        )
    pstate = run["node_states"].get(producer)
    if pstate is None or pstate.get("status") != "completed":
        raise FlowMapBlockError(
            f"Autopilot leaf {leaf['path']} requires completed FlowMap producer {producer}",
            reason="unverified-producer",
            producer=None,
            leaf_path=leaf["path"],
        )
    return producer


def _is_advisory_candidate_dict(item: object) -> bool:
    return isinstance(item, dict) and _REQUIRED_ADVISORY_KEYS.issubset(item)


def _advisory_candidates_from_parsed(parsed: Any, fence_tag: str) -> list[dict[str, Any]]:
    if isinstance(parsed, list):
        if fence_tag != "json":
            return [item for item in parsed if isinstance(item, dict)]
        if parsed and all(_is_advisory_candidate_dict(item) for item in parsed):
            return parsed
        return []
    if isinstance(parsed, dict):
        nested = parsed.get("advisory_blocker_handoffs")
        if not isinstance(nested, list):
            nested = parsed.get("blocker_handoffs")
        if isinstance(nested, list):
            return [item for item in nested if isinstance(item, dict)]
    return []


def _iter_advisory_fence_blocks(text: str) -> Iterator[tuple[str, str]]:
    pos = 0
    while True:
        opened = _ADVISORY_OPEN_RE.search(text, pos)
        if opened is None or not text.startswith("\n", opened.end()):
            return
        body_start = opened.end() + 1
        closed = _ADVISORY_CLOSE_RE.search(text, body_start)
        if closed is None:
            return
        yield opened.group(1), text[body_start:closed.start()]
        pos = closed.end()


def _extract_advisory_candidates_from_text(text: str | None) -> list[dict[str, Any]]:
    if not isinstance(text, str) or not text.strip():
        return []
    candidates: list[dict[str, Any]] = []
    for raw_tag, raw_body in _iter_advisory_fence_blocks(text):
        fence_tag = raw_tag.lower()
        raw_block = raw_body.strip()
        try:
            if not raw_block or len(raw_block.encode("utf-8")) > _MAX_ADVISORY_BLOCK_BYTES:
                continue
            parsed = parse_json(raw_block, "Advisory blocker handoffs", finite=True, bounded=True)
        except (ValueError, RecursionError):
            continue
        candidates.extend(_advisory_candidates_from_parsed(parsed, fence_tag))
    return candidates


def _has_ascii_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _extract_ref_str_field(raw_ref: dict[str, Any], primary: str, alias: str) -> str | None:
    has_primary, has_alias = primary in raw_ref, alias in raw_ref
    if not has_primary and not has_alias:
        return None
    if has_primary and has_alias and raw_ref[primary] != raw_ref[alias]:
        return None
    val = raw_ref[primary] if has_primary else raw_ref[alias]
    if not isinstance(val, str) or _has_ascii_control(val):
        return None
    cleaned = val.strip()
    if not cleaned or len(cleaned) > _MAX_EVIDENCE_REF_PART_CHARS:
        return None
    return cleaned


def _extract_ref_round_field(raw_ref: dict[str, Any]) -> str | None:
    if "round" not in raw_ref:
        return None
    val = raw_ref["round"]
    if type(val) is int:
        return str(val) if 1 <= val <= 10_000 else None
    if isinstance(val, str) and not _has_ascii_control(val):
        cleaned = val.strip()
        if cleaned and len(cleaned) <= 32 and cleaned.isascii() and cleaned.isdigit():
            parsed = int(cleaned)
            if 1 <= parsed <= 10_000:
                return str(parsed)
    return None


def _normalize_evidence_ref(raw_ref: object) -> str | None:
    if isinstance(raw_ref, str):
        if _has_ascii_control(raw_ref):
            return None
        cleaned = raw_ref.strip()
        return cleaned if cleaned and len(cleaned) <= _MAX_EVIDENCE_REF_CHARS else None
    if not isinstance(raw_ref, dict) or not raw_ref or not (raw_ref.keys() <= _EVIDENCE_REF_KEYS):
        return None
    producer = _extract_ref_str_field(raw_ref, "producer_leaf", "leaf")
    run_ref = _extract_ref_str_field(raw_ref, "run", "run_id")
    round_ref = _extract_ref_round_field(raw_ref)
    local_id = _extract_ref_str_field(raw_ref, "local_id", "id")
    if producer is None or run_ref is None or round_ref is None or local_id is None:
        return None
    canonical = f"{producer}@{run_ref}/{round_ref}:{local_id}"
    return canonical if len(canonical) <= _MAX_EVIDENCE_REF_CHARS else None


def _normalize_extracted_advisory_items(
    raw_items: list[dict[str, Any]],
    producer_leaf: str,
    attempt: int,
    round_num: int,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_items:
        if len(result) >= _MAX_ADVISORY_ITEMS_PER_LEAF:
            break
        blocker = raw.get("blocker")
        direction = raw.get("suggested_direction")
        needed = raw.get("needed_result")
        if (
            not isinstance(blocker, str) or not blocker.strip() or "\x00" in blocker
            or not isinstance(direction, str) or not direction.strip() or "\x00" in direction
            or (needed is not None and (not isinstance(needed, str) or "\x00" in needed))
        ):
            continue
        evidence_ref = _normalize_evidence_ref(raw.get("evidence_ref"))
        if evidence_ref is None:
            continue
        item = _admission.build_advisory_blocker_item(
            producer_leaf=producer_leaf,
            attempt=attempt,
            round_num=round_num,
            payload={**raw, "evidence_ref": evidence_ref},
            source="current_round",
        )
        if item is not None and item["id"] not in seen:
            seen.add(item["id"])
            result.append(item)
    return result


def extract_advisory_blockers_for_leaf(
    state: State,
    run: dict[str, Any],
    leaf: dict[str, Any],
    nstate: dict[str, Any],
) -> list[dict[str, Any]]:
    """Safely project optional read-only advisory blocker handoffs from a completed leaf result."""
    raw_items: list[dict[str, Any]] = []
    if nstate.get("used_custom_runner") is True:
        raw_items.extend(_extract_advisory_candidates_from_text(nstate.get("response_excerpt")))
    else:
        try:
            document = _receipts.verify_leaf(state, run, leaf).document
        except (OSError, ValueError):
            return []
        direct = document.get("advisory_blocker_handoffs") or document.get("blocker_handoffs")
        if isinstance(direct, list):
            raw_items.extend(item for item in direct if isinstance(item, dict))
        raw_items.extend(_extract_advisory_candidates_from_text(_agent_receipts.response_text(document)))
    if not raw_items:
        return []
    attempt = max(1, int(nstate.get("attempts") or 1))
    return _normalize_extracted_advisory_items(raw_items, leaf["path"], attempt, int(run["round"]))


def _verify_frozen_flow_map_bindings(composition: dict[str, Any], leaves: list[dict[str, Any]]) -> None:
    """Match saved FlowMap declarations to the verified manifest before dispatch."""
    nodes = {node["path"]: node for node in composition["instances"]}
    producers = flow_map.flow_map_producers(nodes)
    for leaf in leaves:
        path = leaf["path"]
        frozen_leaf = nodes.get(path)
        if frozen_leaf and frozen_leaf["kind"] == "tool" and leaf.get("capability") == frozen_leaf["capability"]:
            continue
        if frozen_leaf is None or frozen_leaf["kind"] != "agent":
            raise FlowMapBlockError(
                f"Autopilot leaf {path} is not an Agent leaf in the frozen manifest",
                reason="unverified-producer",
                leaf_path=path,
            )
        frozen_port = frozen_leaf.get("required_flow_map")
        frozen_producer = producers.get(path)
        if (leaf.get("required_flow_map"), leaf.get("flow_map_producer")) != (frozen_port, frozen_producer):
            raise FlowMapBlockError(
                f"Autopilot leaf {path} FlowMap binding differs from the frozen manifest "
                f"(expected port {frozen_port!r}, producer {frozen_producer!r})",
                reason="unverified-producer",
                leaf_path=path,
            )
