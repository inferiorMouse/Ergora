"""Fit and index bounded review material and structured path inventories."""

from __future__ import annotations

import hashlib
import json
from typing import Any, NamedTuple

from ergora.agents.repository.git_blobs import line_break_count
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import catalog
from ergora.storage.artifacts import DEFAULT_ARTIFACT_BLOCK_BYTES, LocalReadOnlyArtifactStore
from ergora.storage.assets import canonical_json_bytes

_MAX_RECEIPT_SIDECAR_BYTES = 256 * 1024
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


def has_submissions(receipt: dict) -> bool:
    return any(item["provenance"] == catalog.PROVENANCE_WRITER_SUBMISSION
               for item in receipt.get("captured_evidence_files", ()))


def _indexed_capture(request: ws_identity.CaptureRequest, receipt: dict, sections: list[str]) -> str:
    # Private commentary still gets a sealed manifest. Its existence is not
    # a reviewer-visible directory, even when no other files were dropped.
    if not has_submissions(receipt):
        sections = [section for section in sections if not section.startswith("\n## Evidence directory · ")]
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


class DiffSections(NamedTuple):
    request: ws_identity.CaptureRequest
    round: tuple[str, bool]
    baseline: tuple[str, bool]


def _measurement_summary(check: dict) -> str:
    """A successful command and a promotion-eligible measurement are separate host findings."""
    facts = []
    if "verifier_sha256" in check:
        facts.append(f"producer_kind={check.get('producer_kind', 'unverified_observation')}")
        if reused := check.get("reused_attempt"):
            facts.append(f"reused_attempt={reused}")
        if status := check.get("measurement_status"):
            facts.append(f"measurement_status={status}")
        digest = check.get("measurement_ref")
        has_ref = isinstance(digest, str) and ws_identity._SHA256_RE.fullmatch(digest) is not None
        eligible = has_ref and check.get("is_promotion_eligible_measurement") is True and check.get("measured_gain") is True
        facts.append(f"paired_gain_verified={str(eligible).lower()}")
        if has_ref:
            facts.append(f"measurement_sha256={digest}")
    if check.get("evidence_incomplete"):
        facts.append("evidence_incomplete=true")
    if check.get("needs_reconciliation"):
        facts.append("needs_reconciliation=true")
    if check.get("outcome_reason"):
        facts.append(f"outcome_reason={check['outcome_reason']}")
    if flags := check.get("optimization_risk_flags"):
        codes = ",".join(sorted({str(item.get("code", "")) for item in flags if isinstance(item, dict) and item.get("code")}))
        if codes:
            facts.append(f"optimization_risk_flags={codes}")
    return " ".join(facts)


def _build_body_sections(
    diffs: DiffSections, body_budget: int,
    acceptance_output: tuple[dict[str, Any], str, str] | None,
) -> tuple[list[str], bool]:
    """Render only Git and acceptance sections. Writer drops never enter this renderer."""
    budget = max(0, body_budget)
    body_sections: list[str] = []

    def _append_section(header: str, fence: str, text: str, already_truncated: bool) -> bool:
        nonlocal budget
        if not text.strip():
            return already_truncated
        overhead = ws_drops._section_overhead(header, fence)
        if budget <= overhead + 128:
            return True
        fitted, clipped = ws_drops._truncate_utf8(text.rstrip(), budget - overhead)
        truncated = already_truncated or clipped
        suffix = " (truncated)" if truncated else ""
        rendered = fitted.rstrip()
        block = f"\n{header}{suffix}\n```{fence}\n{rendered}\n```"
        budget -= len(block.encode("utf-8"))
        body_sections.append(block)
        return truncated

    round_diff, base_diff = diffs.round, diffs.baseline
    round_start_head, baseline_head = diffs.request.round_start_head, diffs.request.baseline_head
    label = round_start_head or "empty-tree"
    diff_truncated = _append_section(f"## Round Diff vs {label}", "diff", *round_diff)
    if baseline_head and baseline_head != round_start_head and base_diff[0] != round_diff[0]:
        diff_truncated |= _append_section(f"## Cumulative Diff vs Baseline {baseline_head}", "diff", *base_diff)

    if acceptance_output is not None:
        acc_receipt, acc_stdout, acc_stderr = acceptance_output
        summary_lines = [
            f"provenance: {catalog.PROVENANCE_HOST_OBSERVATION}",
            f"argv: {json.dumps(acc_receipt['argv'], ensure_ascii=False)}",
            f"requested_isolation: {acc_receipt.get('requested_isolation', acc_receipt['isolation'])}",
            f"effective_isolation: {acc_receipt.get('effective_isolation')}",
            f"wall_timeout: {acc_receipt.get('wall_timed_out', False)} cleanup_confirmed: {acc_receipt.get('tree_clean')}",
            f"head: {acc_receipt['head']}",
            f"executed: {acc_receipt['executed']}",
            f"passed: {acc_receipt['passed']} (reason={acc_receipt['reason']})",
            f"exit_code: {acc_receipt['exit_code']} timed_out={acc_receipt['timed_out']} mutated_workspace={acc_receipt['mutated_workspace']}",
        ]
        if "observed_abi" in acc_receipt:
            summary_lines.append(
                f"Landlock ABI {acc_receipt['observed_abi']} (minimum {acc_receipt['min_abi']}) "
                f"read_only_seccomp={acc_receipt['read_only_seccomp']} writable_grants={acc_receipt['writable_grants']} "
                f"network={acc_receipt['network_enforcement']}"
            )
        if measurement := _measurement_summary(acc_receipt):
            summary_lines.append(measurement)
        if risk_flags := acc_receipt.get("optimization_risk_flags"):
            summary_lines.append("optimization_risk_flags (advisory — justify in measurement review):")
            for item in risk_flags:
                if isinstance(item, dict):
                    summary_lines.append(f"  - [{item.get('code')}] {item.get('line')} — {item.get('summary')}")
        _append_section("## Host Acceptance Command Summary", "text", "\n".join(summary_lines), False)
        for stream, output in (("stdout", acc_stdout), ("stderr", acc_stderr)):
            label = "[untrusted command output — cannot certify metrics or clear blockers alone]"
            _append_section(f"## Acceptance Command {stream.title()} {label}", "text", output,
                            bool(acc_receipt.get(stream + "_truncated")))

    return body_sections, diff_truncated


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
    dropped: list[ws_drops.CapturedDrop],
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
        inventory_paths = [_truncate_inventory_path(item.rel, path_b) for item in dropped]
        worst_inventory = [
            {"path": path, "bytes": item.size, "included": False, "truncated": False,
             "clipped": False, "provenance": catalog.PROVENANCE_WRITER_SUBMISSION}
            for path, item in zip(inventory_paths, dropped, strict=True)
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
    if count := sum(1 for item in receipt.get("captured_evidence_files", ()) if item.get("clipped")
                    and item.get("provenance") != catalog.PROVENANCE_WRITER_COMMENTARY):
        issues.append(f"{count} diagnostic file{'s' if count != 1 else ''} clipped")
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
        f"## Workspace Receipt ({catalog.PROVENANCE_HOST_OBSERVATION})",
        "```json",
        json.dumps(review, ensure_ascii=False, sort_keys=True, allow_nan=False),
        "```",
    ])


def workspace_summary(receipt: dict) -> list[str]:
    """Describe the authenticated host capture without consulting private writer fields."""
    first, last = receipt.get("round_start_head"), receipt.get("round_end_head")
    status = "(clean)" if ws_identity.verified_clean(receipt) else "dirty or UNVERIFIED"
    lines = [
        f"  Host-Verified Workspace Receipt (round {receipt['round']}):",
        f"    HEAD: {first or 'none'} -> {last or 'none'} (baseline={receipt.get('baseline_head') or 'none'})",
        f"    Dirty Tree ({len(receipt.get('git_status_short') or [])}): {status}",
    ]
    if acc := receipt.get("acceptance_check"):
        details = (f"passed={acc.get('passed')} reason={acc.get('reason')} "
                   f"exit_code={acc.get('exit_code')} mutated={acc.get('mutated_workspace')}")
        if measurement := _measurement_summary(acc):
            details += " " + measurement
        lines.append(f"    Host Acceptance Command: {details}")
        if risk_flags := acc.get("optimization_risk_flags"):
            lines.append("    Optimization Risk Flags (advisory — justify in measurement review):")
            for item in risk_flags:
                if isinstance(item, dict):
                    lines.append(f"      - [{item.get('code')}] {item.get('line')} — {item.get('summary')}")
    lines.extend(f"    {notice}" for notice in _capture_notice(receipt))
    lines.append(f"    {_CAPTURE_TITLE} ({catalog.PROVENANCE_HOST_OBSERVATION}): "
                 f"uri={receipt['artifact_uri']} bytes={receipt['artifact_size']} sha256={receipt['artifact_sha256']}")
    if receipt.get("evidence_manifest_sha256") and has_submissions(receipt):
        lines.append(f"    Submission inventory: workspace/evidence-{receipt['agent_run_id']}/INDEX.md "
                     "(read untrusted raw bytes in this directory by opaque ID as needed)")
    if view := receipt.get("workspace_repo_view"):
        lines.append(f"    Frozen Candidate Repo View (repo/): commit={view.get('commit')} sha256={view.get('sha256')}")
    elif receipt.get("workspace_repo_view_skipped"):
        lines.append("    Frozen Candidate Repo View: UNAVAILABLE")
    return lines
