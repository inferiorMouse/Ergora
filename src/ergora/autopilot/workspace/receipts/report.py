"""Fit and index bounded review material and structured path inventories."""

from __future__ import annotations

import hashlib
import json
from typing import Any, NamedTuple

from ergora.agents.repository.git_blobs import line_break_count
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.storage.artifacts import DEFAULT_ARTIFACT_BLOCK_BYTES, LocalReadOnlyArtifactStore
from ergora.storage.assets import canonical_json_bytes

_MAX_RECEIPT_SIDECAR_BYTES = 256 * 1024
# Keep ws-*.md compact so multi-KB Tier-0 files stay solely in workspace/evidence-<attempt>/.
_MAX_INLINE_EVIDENCE_BYTES = 4 * 1024
_SELF_REF_RECEIPT_KEYS = frozenset({"artifact_uri", "artifact_sha256", "artifact_size"})
_MAX_RECEIPT_LINE_JSON_BYTES = 2048
_MAX_RECEIPT_LIST_JSON_BYTES = 32 * 1024
_MAX_RECEIPT_ERRORS_JSON_BYTES = 8 * 1024
_MAX_RECEIPT_STAT_JSON_BYTES = 8 * 1024
_MAX_RECEIPT_EVIDENCE_PATH_JSON_BYTES = 1024
# Progressive per-field JSON-byte tiers: (status, log, line, errors, stat, evidence_path).
_RECEIPT_BUDGET_TIERS: tuple[tuple[int, int, int, int, int, int], ...] = (
    (
        _MAX_RECEIPT_LIST_JSON_BYTES,
        _MAX_RECEIPT_LIST_JSON_BYTES,
        _MAX_RECEIPT_LINE_JSON_BYTES,
        _MAX_RECEIPT_ERRORS_JSON_BYTES,
        _MAX_RECEIPT_STAT_JSON_BYTES,
        _MAX_RECEIPT_EVIDENCE_PATH_JSON_BYTES,
    ),
    (16 * 1024, 16 * 1024, 1024, 4096, 4096, 512),
    (4096, 4096, 512, 1024, 1024, 256),
    (1024, 1024, 256, 256, 256, 128),
    (256, 256, 128, 128, 128, 64),
    (64, 0, 64, 64, 0, 32),
)


def _index_reserve(request: ws_identity.CaptureRequest, evidence_count: int) -> int:
    # Title, header, two diff entries, optional acceptance streams and bounded evidence labels.
    return 384 + (288 if request.acceptance_command is not None else 0) + evidence_count * 224


def _indexed_capture(request: ws_identity.CaptureRequest, receipt: dict, sections: list[str]) -> str:
    header = _format_capture_header(request, receipt)
    title, rest = header.split("\n", 1)
    # The index itself occupies a blank line, heading, header entry and one line per block.
    end = header.count("\n") + 1 + 3 + len(sections)
    index = ["", "## Section Index", f"- L1-L{end} Header"]
    for section in sections:
        start = end + 1
        end += line_break_count(section.encode())
        label = section.split("\n", 2)[1].removeprefix("## ").replace("\r", " ")
        index.append(f"- L{start}-L{end} {label.encode()[:192].decode(errors='ignore')}")
    return "\n".join([title, *index, rest]) + "".join(sections) + "\n"


class EvidenceFile(NamedTuple):
    rel: str
    name: str
    raw: bytes
    media_type: str
    tier: int
    body: str
    size: int
    clipped: bool


class DiffSections(NamedTuple):
    request: ws_identity.CaptureRequest
    round: tuple[str, bool]
    baseline: tuple[str, bool]


def _build_body_sections(
    diffs: DiffSections, body_budget: int, dropped: list[EvidenceFile], inventory_paths: list[str],
    acceptance_output: tuple[dict[str, Any], str, str] | None,
) -> tuple[list[str], list[dict[str, Any]], bool, set[str]]:
    budget = max(0, body_budget)
    body_sections: list[str] = []

    def _append_section(header: str, fence: str, text: str, already_truncated: bool) -> tuple[str | None, bool]:
        nonlocal budget
        if not text.strip():
            return None, already_truncated
        overhead = ws_drops._section_overhead(header, fence)
        if budget <= overhead + 128:
            return None, True
        fitted, clipped = ws_drops._truncate_utf8(text.rstrip(), budget - overhead)
        truncated = already_truncated or clipped
        suffix = " (truncated)" if truncated else ""
        rendered = fitted.rstrip()
        block = f"\n{header}{suffix}\n```{fence}\n{rendered}\n```"
        budget -= len(block.encode("utf-8"))
        body_sections.append(block)
        return rendered, truncated

    round_diff, base_diff = diffs.round, diffs.baseline
    round_start_head, baseline_head = diffs.request.round_start_head, diffs.request.baseline_head
    label = round_start_head or "empty-tree"
    _, diff_truncated = _append_section(f"## Round Diff vs {label}", "diff", *round_diff)
    if baseline_head and baseline_head != round_start_head and base_diff[0] != round_diff[0]:
        _, base_truncated = _append_section(f"## Cumulative Diff vs Baseline {baseline_head}", "diff", *base_diff)
        diff_truncated |= base_truncated

    if acceptance_output is not None:
        acc_receipt, acc_stdout, acc_stderr = acceptance_output
        summary_lines = [
            f"argv: {json.dumps(acc_receipt['argv'], ensure_ascii=False)}",
            f"isolation: {acc_receipt['isolation']}",
            f"head: {acc_receipt['head']}",
            f"executed: {acc_receipt['executed']}",
            f"passed: {acc_receipt['passed']} (reason={acc_receipt['reason']})",
            f"exit_code: {acc_receipt['exit_code']} timed_out={acc_receipt['timed_out']} mutated_workspace={acc_receipt['mutated_workspace']}",
        ]
        _append_section("## Host Acceptance Command Summary", "text", "\n".join(summary_lines), False)
        for stream, output in (("stdout", acc_stdout), ("stderr", acc_stderr)):
            _append_section(f"## Host Acceptance Command {stream.title()}", "text", output, bool(acc_receipt.get(stream + "_truncated")))

    inventory: list[dict[str, Any]] = []
    inlined: set[str] = set()
    inline_remaining = _MAX_INLINE_EVIDENCE_BYTES
    for idx, item in enumerate(dropped):
        rel, body, orig_size, truncated = item.rel, item.body, item.size, item.clipped
        receipt_path = inventory_paths[idx]
        header = ws_drops._evidence_header(rel, orig_size)
        retained = len(item.raw) if item.media_type == "text/plain" else len(body.encode())
        if retained <= inline_remaining and (item.tier == 0 or len(dropped) == 1):
            rendered, clipped = _append_section(header, "text", body, truncated)
            inline_remaining -= retained if rendered is not None else 0
            if (item.media_type == "text/plain" and rendered is not None and not clipped and retained == orig_size
                    and "```" not in body and rendered in (body, body.removesuffix("\n"))):
                inlined.add(rel)
        # The sealed evidence view retains files independently of optional inline excerpts.
        included, final_trunc = bool(body) or orig_size == 0, truncated
        inventory.append({
            "path": receipt_path,
            "bytes": orig_size,
            "included": included,
            "truncated": included and final_trunc,
        })
    return body_sections, inventory, diff_truncated, inlined


def _validate_capture_request_identity(request: ws_identity.CaptureRequest) -> None:
    instance, run_id, round_num = request.instance, request.agent_run_id, request.round_num
    if (
        not isinstance(instance, str)
        or not instance
        or len(instance) > ws_identity._INSTANCE_MAX_LEN
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in instance)
        or ws_identity._INSTANCE_PATH_RE.fullmatch(instance) is None
    ):
        raise ValueError(f"Invalid instance for workspace capture: {instance!r}")
    if not isinstance(run_id, str) or ws_identity._RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError(f"Invalid agent run ID for workspace artifact: {run_id!r}")
    if type(round_num) is not int or round_num < 1:
        raise ValueError(f"Invalid round number for workspace capture: {round_num!r}")
    if request.round_start_head is not None and not isinstance(request.round_start_head, str):
        raise ValueError(f"Invalid round_start_head for workspace capture: {request.round_start_head!r}")


def _json_str_bytes(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def _truncate_json_str(text: str, max_json_bytes: int) -> str:
    """Truncate text so its UTF-8 JSON encoding fits within max_json_bytes."""
    if max_json_bytes < 2:
        return ""
    if _json_str_bytes(text) <= max_json_bytes:
        return text
    suffix = " ...[truncated]"
    suffix_bytes = len(suffix.encode("utf-8"))
    if max_json_bytes - 2 <= suffix_bytes:
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _json_str_bytes(text[:mid]) <= max_json_bytes:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo]
    limit_without_suffix = max_json_bytes - suffix_bytes
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _json_str_bytes(text[:mid]) <= limit_without_suffix:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + suffix


def _truncate_inventory_path(rel: str, max_json_bytes: int) -> str:
    """Truncate a receipt inventory path while preserving a distinguishing hash suffix."""
    if _json_str_bytes(rel) <= max_json_bytes:
        return rel
    tag = f"...#{hashlib.sha256(rel.encode('utf-8')).hexdigest()[:12]}"
    tag_bytes = len(tag.encode("utf-8"))
    if max_json_bytes - 2 <= tag_bytes:
        return _truncate_json_str(rel, max_json_bytes)
    limit = max_json_bytes - tag_bytes
    lo, hi = 0, len(rel)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _json_str_bytes(rel[:mid]) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return rel[:lo] + tag


def _bound_json_lines(
    lines: list[str],
    *,
    max_items: int,
    max_item_json_bytes: int,
    max_total_json_bytes: int,
    preserve_nonempty_marker: str | None = None,
) -> list[str]:
    """Bound list entries by item count and serialized UTF-8 JSON bytes."""
    if not lines:
        return []
    if max_items <= 0 or max_total_json_bytes <= 16:
        if preserve_nonempty_marker is not None:
            return [_truncate_json_str(preserve_nonempty_marker, max(2, max_total_json_bytes))]
        return []
    candidates = lines[:max_items]
    dropped_after_slice = max(0, len(lines) - len(candidates))
    result: list[str] = []
    # Account for JSON array brackets plus ~6 bytes/item for indent=2 formatting.
    used = 8
    marker_reserve = 64
    for idx, line in enumerate(candidates):
        remaining_after = (len(candidates) - idx - 1) + dropped_after_slice
        reserve = marker_reserve if remaining_after > 0 else 0
        avail = max_total_json_bytes - used - reserve - 6
        if avail < 24:
            omitted = (len(candidates) - idx) + dropped_after_slice
            if not result:
                if preserve_nonempty_marker is not None and max_total_json_bytes < 48:
                    return [_truncate_json_str(preserve_nonempty_marker, max(2, max_total_json_bytes - 14))]
                result.append(_truncate_json_str(line, max(2, max_total_json_bytes - 14)))
            elif omitted > 0 and max_total_json_bytes - used - 6 >= 24:
                result.append(
                    _truncate_json_str(
                        f"... ({omitted} more entries omitted)",
                        max_total_json_bytes - used - 6,
                    )
                )
            return result
        bounded = _truncate_json_str(line, min(max_item_json_bytes, avail))
        result.append(bounded)
        used += _json_str_bytes(bounded) + 6
    if dropped_after_slice > 0 and max_total_json_bytes - used - 6 >= 24:
        result.append(
            _truncate_json_str(
                f"... ({dropped_after_slice} more entries omitted)",
                max_total_json_bytes - used - 6,
            )
        )
    return result


def _sidecar_size_upper_bound(
    request: ws_identity.CaptureRequest,
    receipt: dict[str, Any],
    *,
    raw_size: int = ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES,
) -> int:
    """Compute an exact upper bound on canonical sidecar_raw bytes before sealing ws-<run_id>.md."""
    locator = f"ws-{request.agent_run_id}.md"
    provenance = {"instance": request.instance, "run_id": request.agent_run_id, "round": request.round_num}
    zero_sha = "0" * 64
    fake_handle = {
        "schema_version": 1,
        "kind": "ergora.artifact_handle",
        "store": LocalReadOnlyArtifactStore.scheme,
        "locator": locator,
        "media_type": "text/markdown; charset=utf-8",
        "format_hint": "markdown",
        "provenance": provenance,
        "derived_index": None,
        "block_bytes": DEFAULT_ARTIFACT_BLOCK_BYTES,
        "sealed_readonly": True,
        "size_bytes": raw_size,
        "sha256": zero_sha,
        "block_table_sha256": zero_sha,
    }
    fake_artifact = {
        **provenance,
        "uri": f"workspace/{locator}",
        "sha256": zero_sha,
        "size": raw_size,
        "handle": fake_handle,
    }
    full_receipt = {
        **receipt,
        "artifact_uri": fake_artifact["uri"],
        "artifact_sha256": zero_sha,
        "artifact_size": raw_size,
    }
    return len(canonical_json_bytes({"schema_version": 1, "receipt": full_receipt, "artifact": fake_artifact}) + b"\n")


class GitSummary(NamedTuple):
    errors: list[str]
    status: list[str]
    commits: list[str]
    cumulative: list[str]
    stat: str
    baseline_stat: str


def _fit_receipt_to_budget(
    request: ws_identity.CaptureRequest, base_receipt: dict[str, Any], git: GitSummary,
    dropped: list[tuple[str, str, int, bool]],
) -> tuple[dict[str, Any], list[str], int]:
    """Keep the structured receipt and sealed handle within the read limit."""
    for status_b, log_b, line_b, err_b, stat_b, path_b in _RECEIPT_BUDGET_TIERS:
        candidate = dict(base_receipt)
        candidate["git_errors"] = _bound_json_lines(
            git.errors, max_items=8, max_item_json_bytes=min(1024, line_b), max_total_json_bytes=err_b,
        )
        candidate["git_status_short"] = _bound_json_lines(
            git.status,
            max_items=64,
            max_item_json_bytes=line_b,
            max_total_json_bytes=status_b,
            preserve_nonempty_marker="(dirty tree omitted: receipt budget)",
        )
        candidate["round_commits"] = _bound_json_lines(
            git.commits, max_items=32, max_item_json_bytes=line_b, max_total_json_bytes=log_b,
        )
        candidate["commits_since_baseline"] = _bound_json_lines(
            git.cumulative, max_items=64, max_item_json_bytes=line_b, max_total_json_bytes=log_b,
        )
        candidate["round_diff_stat"] = _truncate_json_str(git.stat, stat_b)
        candidate["baseline_diff_stat"] = _truncate_json_str(git.baseline_stat, stat_b)
        inventory_paths = [_truncate_inventory_path(rel, path_b) for rel, _, _, _ in dropped]
        worst_inventory = [
            {"path": path, "bytes": orig_size, "included": False, "truncated": False}
            for path, (_, _, orig_size, _) in zip(inventory_paths, dropped, strict=True)
        ]
        # The longest notice assumes all sections clipped and worst-case omission count. JSON false takes one more byte than true.
        worst = {
            **candidate,
            "captured_evidence_files": worst_inventory,
            "diff_truncated": True,
            "truncated_evidence_files": len(dropped),
            "evidence_discovery_incomplete": False,
            "evidence_omitted_files": max(int(candidate.get("evidence_omitted_files") or 0), ws_drops._MAX_WALK_ENTRIES),
        }
        header_bytes = len(_format_capture_header(request, worst).encode("utf-8")) + _index_reserve(request, len(dropped))
        worst["diff_truncated"] = False
        worst["evidence_discovery_incomplete"] = candidate.get("evidence_discovery_incomplete", False)
        worst["evidence_omitted_files"] = candidate.get("evidence_omitted_files")
        if max(header_bytes, _sidecar_size_upper_bound(request, worst)) <= _MAX_RECEIPT_SIDECAR_BYTES:
            return candidate, inventory_paths, header_bytes + 1
    raise ValueError("Workspace capture receipt exceeds maximum byte limit")


_CAPTURE_TITLE = "Bounded Workspace Diff and Evidence"


def _capture_notice(receipt: dict[str, Any]) -> list[str]:
    issues = []
    if receipt.get("diff_truncated"):
        issues.append("diff truncated")
    if count := receipt.get("truncated_evidence_files"):
        issues.append(f"{count} evidence file{'s' if count != 1 else ''} clipped")
    if receipt.get("evidence_discovery_incomplete"):
        issues.append("discovery incomplete (omitted count unknown)")
    elif omitted := receipt.get("evidence_omitted_files"):
        issues.append(f"{omitted} evidence file{'s' if omitted != 1 else ''} omitted (collection limit reached)")
    elif receipt.get("evidence_collection_limit_reached"):
        issues.append("collection limit reached (omitted count unknown)")
    if failures := receipt.get("evidence_read_failures"):
        issues.append(f"{failures} read failure{'s' if failures != 1 else ''}")
    return ["Bounded capture — " + ", ".join(issues)] if issues else []


def receipt_binding(receipt: dict) -> str:
    fields = {key: value for key, value in receipt.items() if key not in _SELF_REF_RECEIPT_KEYS}
    return f"<!-- receipt-sha256={hashlib.sha256(canonical_json_bytes(fields)).hexdigest()} -->"


def _format_capture_header(request: ws_identity.CaptureRequest, receipt: dict[str, Any]) -> str:
    _validate_capture_request_identity(request)
    # These facts are required by the read-only reviewer. Consumers never parse the view back into a receipt.
    review = {key: receipt[key] for key in (
        "baseline_head", "round_start_head", "round_end_head", "git_status_ok", "git_status_short",
        "git_observations_ok", "post_acceptance_status_ok", "git_errors", "workspace_repo_view",
        "workspace_repo_view_skipped", "change_metrics", "native_interruption",
    ) if key in receipt}
    return "\n".join([
        f"# {_CAPTURE_TITLE} (Round {request.round_num}, {request.instance}, attempt {request.agent_run_id}) {receipt_binding(receipt)}",
        *_capture_notice(receipt),
        "",
        "## Workspace Receipt (Host-Captured)",
        "```json",
        json.dumps(review, ensure_ascii=False, sort_keys=True, allow_nan=False),
        "```",
    ])
