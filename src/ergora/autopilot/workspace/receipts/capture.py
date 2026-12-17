"""Observe a writer attempt, run independent acceptance and seal evidence."""

from __future__ import annotations

import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from ergora.autopilot.policy import slice_metrics
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.execution import helper as ws_helper
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.git import manifest as ws_manifest
from ergora.autopilot.workspace.git import objects as ws_objects
from ergora.autopilot.workspace.receipts import acceptance as ws_acceptance
from ergora.autopilot.workspace.receipts import evidence as ws_evidence
from ergora.autopilot.workspace.receipts import report as ws_report
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.review import hygiene
from ergora.storage.git import parse_diff


@dataclass(frozen=True)
class _Changes:
    summary: ws_report.GitSummary
    diffs: ws_report.DiffSections
    paths: list[str]
    empty_tree: str | None


def _changes(request: ws_identity.CaptureRequest, resolved_ws: Path, end_head: str | None, status_short: str) -> _Changes:
    git_errors: list[str] = []
    git_kw = {"deadline": request.deadline, "stop_requested": request.stop_requested}

    diff_paths: set[str] = set()

    def _diff(base: str | None, context: int) -> tuple[str, tuple[str, bool]]:
        if not base:
            return "", ("", False)
        args = ["diff", "--no-ext-diff", "--no-textconv"]
        ok, out, truncated, err = ws_identity._run_git(
            resolved_ws, [*args, "--raw", "--numstat", "-z", "--no-abbrev", "--patch", f"-U{context}", base, "--"],
            max_bytes=ws_identity.MAX_DIFF_BYTES + ws_report._MAX_RECEIPT_SIDECAR_BYTES, **git_kw,
        )
        if not ok:
            raise ValueError(f"Workspace git diff failed: {err}")
        changes, _, patch = parse_diff(out.encode("utf-8", errors="surrogateescape"))
        diff_paths.update(name.decode() for change in changes for name in (change.first, change.last))
        text, clipped = ws_drops._truncate_utf8(patch.decode(errors="replace"), ws_identity.MAX_DIFF_BYTES)
        stat = _git_text([*args, "--stat", base, "--"])[0]
        return stat, (text, truncated or clipped)

    def _git_text(args: list[str]) -> tuple[str, bool]:
        ok, out, trunc, err = ws_identity._run_git(resolved_ws, args, max_bytes=32768, **git_kw)
        if not ok:
            git_errors.append(f"git {' '.join(args[:2])}: {err}")
        return out, trunc

    empty_tree = (
        ws_identity._empty_tree_hash(resolved_ws, **git_kw)
        if end_head and (request.round_start_head is None or request.baseline_head is None) else None
    )
    log = ["log", "--no-textconv", *(["--format=%H", "-n", "500"] if request.strip_commit_subjects else ["--oneline"])]
    revision = f"{request.round_start_head}..HEAD" if request.round_start_head else "HEAD"
    round_log, round_log_trunc = _git_text([*log, revision]) if end_head else ("", False)
    round_stat, round_diff = _diff(request.round_start_head or empty_tree, 12)
    if request.baseline_head and request.baseline_head == request.round_start_head:
        base_log, base_log_trunc, base_stat, base_diff = round_log, round_log_trunc, round_stat, ("", False)
    else:
        base_log, base_log_trunc = (
            _git_text([*log, f"{request.baseline_head}..HEAD"]) if request.baseline_head and end_head else ("", False)
        )
        base_stat, base_diff = _diff(request.baseline_head, 6)
    if request.strip_commit_subjects:
        raw_round_commits = _parse_commit_id_lines(round_log, truncated=round_log_trunc)
        raw_base_commits = _parse_commit_id_lines(base_log, truncated=base_log_trunc)
    else:
        raw_round_commits = [line for line in round_log.split("\n") if line.strip()]
        raw_base_commits = [line for line in base_log.split("\n") if line.strip()]
    return _Changes(
        ws_report.GitSummary(git_errors, status_short.splitlines(), raw_round_commits, raw_base_commits,
                             round_stat.strip(), base_stat.strip()),
        ws_report.DiffSections(request, round_diff, base_diff), sorted(diff_paths), empty_tree,
    )


def _accept(run_dir: Path, resolved_ws: Path, changes: _Changes, base_receipt: dict):
    request = changes.diffs.request
    acceptance_output: tuple[dict[str, Any], str, str] | None = None
    if request.acceptance_command is not None:
        if request.stop_requested is not None and request.stop_requested():
            raise ws_identity.CaptureStoppedError("Stopped before host acceptance_command execution")
        capture_context = {key: base_receipt[key] for key in (
            "round", "instance", "agent_run_id", "workspace_dir", "workspace_identity", "baseline_head",
            "round_start_head", "change_metrics",
        )}
        capture_context["acceptance_spec"] = dict(request.acceptance_command)
        acceptance_output = ws_acceptance._run_acceptance_command(run_dir, request, resolved_ws, base_receipt["round_end_head"], capture_context)
        base_receipt["acceptance_check"] = acceptance_output[0]
        # Refresh post-command status with bounded grace; record failure so reviewers never see stale clean text.
        post_grace = time.monotonic() + ws_manifest._ACCEPTANCE_POST_GRACE_SECONDS
        try:
            post_ok, post_short, _, post_err = ws_identity._run_git(
                resolved_ws,
                ["status", "--short", "--untracked-files=all"],
                max_bytes=65536,
                deadline=post_grace,
                stop_requested=request.stop_requested,
            )
        except (ws_identity.CaptureTimeoutError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            post_ok, post_short, post_err = False, "", f"post-acceptance git status failed: {str(error)[:120]}"
        base_receipt["post_acceptance_status_ok"] = post_ok
        changes.summary.status[:] = post_short.splitlines() if post_ok else []
        if not post_ok:
            changes.summary.errors.append(f"post-acceptance git status failed: {post_err[:160]}")
            base_receipt["git_observations_ok"] = False
        if request.stop_requested is not None and request.stop_requested():
            raise ws_identity.CaptureStoppedError("Stopped after acceptance_command execution")
    else:
        ws_identity._check_capture_controls(request.deadline, request.stop_requested)
    return acceptance_output


def _snapshot(run_dir: Path, resolved_ws: Path, request: ws_identity.CaptureRequest, base_receipt: dict, acceptance_output):
    end_head = base_receipt["round_end_head"]
    ws_repo_view: dict[str, Any] | None = None
    ws_repo_skipped: str | None = None
    if acceptance_output is not None and (
        acceptance_output[0].get("reason") == "wall_timeout"
        or (request.deadline is not None and time.monotonic() >= request.deadline)
    ):
        ws_repo_skipped = "wall_timeout"
    else:
        try:
            ws_repo_view, ws_repo_skipped = ws_helper._freeze_workspace_repo_view(
                run_dir, resolved_ws, end_head, deadline=request.deadline, stop_requested=request.stop_requested,
            )
        except (ws_identity.CaptureTimeoutError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            if acceptance_output is not None:
                ws_repo_skipped = "wall_timeout" if isinstance(error, ws_identity.CaptureTimeoutError) else "post_enrichment_failed"
            else:
                raise
    if ws_repo_view is not None:
        base_receipt["workspace_repo_view"] = ws_repo_view
    elif ws_repo_skipped is not None:
        base_receipt["workspace_repo_view_skipped"] = ws_repo_skipped


def _assemble(run_dir: Path, changes: _Changes, base_receipt: dict, collection: ws_drops._DropCollection, acceptance_output):
    request = changes.diffs.request
    records, pages = ws_evidence._prepare_evidence_view(collection, base_receipt)
    index, _ = pages
    if index:
        base_receipt["evidence_manifest_sha256"] = "0" * 64
    receipt, inventory_paths, header_reserve = ws_report._fit_receipt_to_budget(
        request,
        base_receipt,
        changes.summary,
        dropped=collection.files,
    )
    body_sections, inventory, diff_truncated, inlined = ws_report._build_body_sections(
        body_budget=ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES - header_reserve - len(index.encode()) - 256,
        diffs=changes.diffs,
        dropped=records,
        inventory_paths=inventory_paths,
        acceptance_output=acceptance_output,
    )
    if index:
        receipt["evidence_manifest_sha256"] = ws_evidence._publish_evidence_view(
            run_dir, replace(request, deadline=None) if receipt.get("acceptance_check") else request,
            records, pages, inlined,
        )
        body_sections.append(f"\n## Evidence directory · workspace/evidence-{request.agent_run_id}/INDEX.md\n```text\n{index.rstrip()}\n```")
    omitted = sum(not item["included"] for item in inventory)
    if omitted:
        receipt["evidence_omitted_during_fitting"] = omitted
        receipt["evidence_collection_limit_reached"] = True
        if receipt["evidence_omitted_files"] is not None:
            receipt["evidence_omitted_files"] += omitted
    receipt["captured_evidence_files"] = inventory
    receipt["diff_truncated"] = diff_truncated
    receipt["truncated_evidence_files"] = sum(item["truncated"] for item in inventory)
    markdown = ws_report._indexed_capture(request, receipt, body_sections)
    return receipt, markdown


def _endpoints(changes: list[hygiene.Change]) -> list[str]:
    return sorted({oid for change in changes for oid in (change.before, change.after) if oid is not None})


def _read_tests(repo: Path, controls: ws_objects.Controls, changes: list[hygiene.Change], summary: hygiene.Summary) -> None:
    ok, sizes, _ = ws_objects._blob_sizes(repo, _endpoints(changes), controls, allow_missing=True)
    selected = hygiene.select_blobs(changes, sizes if ok else {}, summary)
    if not selected:
        return
    oids = _endpoints(selected)
    ok, blobs, _ = ws_objects._fetch_verified_git_objects(
        repo, oids, "blob", max_bytes=sum(sizes[oid] for oid in oids) + len(oids) * 96, controls=controls,
    )
    if not ok:
        for change in selected:
            if change.path.endswith(".py"):
                summary.skip("blob-unavailable", change.path)
        return
    texts = {}
    # A Rust probe and a Python source may share an OID. Keep Python decoding strict.
    for oid in _endpoints([c for c in selected if c.path.endswith(".py")]):
        with suppress(UnicodeDecodeError):
            texts[oid] = blobs[oid].decode("utf-8")
    for change in selected:
        ws_identity._check_capture_controls(*controls)
        if change.path.endswith(".rs"):
            summary.note_rust(change.path, blobs[change.after].decode("utf-8-sig", errors="replace"))
        elif change.after not in texts or (change.before and change.before not in texts):
            summary.skip("invalid-source", change.path)
        else:
            summary.analyze(change, texts)


def capture_round_evidence(
    run_dir: Path,
    workspace: Path,
    request: ws_identity.CaptureRequest,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Capture host-verified git state, diffs, and dropped raw evidence as one sealed Task-MCP artifact."""
    ws_report._validate_capture_request_identity(request)
    verified_identity = ws_identity.verify_workspace_identity(
        workspace,
        request.expected_identity,
        check_git_root=True,
        deadline=request.deadline,
        stop_requested=request.stop_requested,
    )
    resolved_ws = Path(verified_identity["path"])
    git_kw = {"deadline": request.deadline, "stop_requested": request.stop_requested}

    end_head = ws_identity.git_head(resolved_ws, **git_kw)
    if request.round_start_head is not None and end_head is None:
        raise ValueError("Workspace git rev-parse HEAD failed after round execution")
    status_ok, status_short, _, status_err = ws_identity._run_git(
        resolved_ws, ["status", "--short", "--untracked-files=all"], max_bytes=65536, **git_kw,
    )
    if not status_ok:
        raise ValueError(f"Workspace git status observation failed: {status_err}")

    changes = _changes(request, resolved_ws, end_head, status_short)
    round_diff, base_diff = changes.diffs.round, changes.diffs.baseline
    round_diff_bytes = (len(round_diff[0].encode("utf-8")) + 128) if round_diff[0].strip() else 0
    base_diff_bytes = (
        (len(base_diff[0].encode("utf-8")) + 128)
        if (request.baseline_head and request.baseline_head != request.round_start_head
            and base_diff[0] != round_diff[0] and base_diff[0].strip())
        else 0
    )
    acceptance_reserve = (2 * ws_sandbox._MAX_ACCEPTANCE_OUTPUT_BYTES + 2048) if request.acceptance_command is not None else 0
    header_allowance = ws_report._index_reserve(request, ws_drops.MAX_EVIDENCE_FILES) + 4096
    evidence_byte_budget = max(0, ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES - round_diff_bytes - base_diff_bytes - acceptance_reserve - header_allowance)
    collection = ws_drops._collect_drop_files(
        request.evidence_drop_dir,
        expected_identity=request.expected_drop_identity,
        byte_budget=evidence_byte_budget,
        **git_kw,
    )

    if request.interrupted_status and not collection.files and (
        not end_head or end_head == request.round_start_head or status_short.strip()
    ):
        raise ws_identity.NoSurvivingWork
    metrics = slice_metrics.change_metrics(
        lambda args: ws_identity._run_git_bytes(resolved_ws, args, controls=(request.deadline, request.stop_requested)),
        start=request.round_start_head or changes.empty_tree, baseline=request.baseline_head or changes.empty_tree,
        head=end_head, policy=request.slice_policy, instance=request.instance,
        read_tests=partial(_read_tests, resolved_ws, (request.deadline, request.stop_requested)),
    )
    base_receipt: dict[str, Any] = {
        "change_metrics": metrics,
        **({"native_interruption": {"status": request.interrupted_status}} if request.interrupted_status else {}),
        "round": request.round_num,
        "instance": request.instance,
        "agent_run_id": request.agent_run_id,
        "workspace_dir": str(resolved_ws),
        "workspace_identity": verified_identity,
        "baseline_head": request.baseline_head,
        "round_start_head": request.round_start_head,
        "round_end_head": end_head,
        "git_status_ok": True,
        "git_observations_ok": not changes.summary.errors,
        "diff_paths": changes.paths,
        "evidence_paths": [rel for rel, *_ in collection.files],
        "evidence_entries_examined": collection.visited,
        "evidence_files_discovered": collection.discovered_files,
        "evidence_discovery_incomplete": collection.discovery_incomplete,
        "evidence_oversized_dirs": collection.oversized_dirs,
        "evidence_walk_exhausted": collection.walk_exhausted,
        "evidence_omitted_files": (
            None
            if collection.discovery_incomplete
            else (collection.omitted_by_count + collection.omitted_by_budget)
        ),
        "evidence_omitted_by_count": collection.omitted_by_count,
        "evidence_omitted_by_budget": collection.omitted_by_budget,
        "evidence_omitted_during_fitting": 0,
        "evidence_collection_limit_reached": collection.limit_reached,
        "evidence_read_failures": collection.read_failures,
    }
    acceptance_output = _accept(run_dir, resolved_ws, changes, base_receipt)
    _snapshot(run_dir, resolved_ws, request, base_receipt, acceptance_output)
    receipt, markdown = _assemble(run_dir, changes, base_receipt, collection, acceptance_output)
    seal_request = request
    if acceptance_output is not None:
        if request.stop_requested is not None and request.stop_requested():
            raise ws_identity.CaptureStoppedError("Stopped before sealing workspace capture")
        seal_request = replace(request, deadline=None)
    else:
        ws_identity._check_capture_controls(request.deadline, request.stop_requested)
    sealed = ws_seal._register_workspace_capture(
        run_dir, seal_request, markdown, receipt, allow_finish_on_deadline=(acceptance_output is not None),
    )
    if acceptance_output is not None:
        with suppress(OSError):
            ws_acceptance._acceptance_outcome_path(run_dir, request.agent_run_id).unlink(missing_ok=True)
    return sealed


def _parse_commit_id_lines(log_text: str, *, truncated: bool = False) -> list[str]:
    lines = log_text.split("\n")
    if truncated and lines and not log_text.endswith("\n"):
        lines = lines[:-1]
    result: list[str] = []
    for raw in lines:
        cleaned = raw.rstrip("\r").strip()
        if not cleaned:
            continue
        if not ws_identity._HEX_HASH_RE.fullmatch(cleaned):
            raise ValueError(f"Workspace git log returned invalid commit hash: {cleaned!r}")
        result.append(cleaned)
    return result


def _strip_commit_subject_lines(entries: list[str]) -> list[str]:
    result: list[str] = []
    for entry in entries:
        parts = str(entry).split(None, 1)
        if parts and ws_identity._COMMIT_ID_TOKEN_RE.fullmatch(parts[0]):
            result.append(parts[0])
    return result


def render_workspace_receipt_lines(
    receipt: dict[str, Any],
    *,
    strip_commit_subjects: bool = False,
) -> list[str]:
    """Render concise host-verified workspace summary lines for downstream reviewer prompts."""
    status_lines = receipt.get("git_status_short") or []
    commits = receipt.get("round_commits") or []
    files = receipt.get("captured_evidence_files") or []
    if ws_identity.verified_clean(receipt):
        dirty_summary = "(clean)"
    elif status_lines and receipt.get("git_status_ok") is True and receipt.get("post_acceptance_status_ok") is not False:
        dirty_summary = ", ".join(status_lines[:10])
    else:
        errors = "; ".join(str(item) for item in (receipt.get("git_errors") or ())[:3]) or "git status failed"
        dirty_summary = f"(UNVERIFIED — {errors})"
    rendered_commits = (
        _strip_commit_subject_lines(commits[:8])
        if strip_commit_subjects
        else [str(entry) for entry in commits[:8]]
    )
    lines = [
        f"  Host-Verified Workspace Receipt (round {receipt.get('round')}):",
        f"    HEAD: {receipt.get('round_start_head') or 'none'} -> {receipt.get('round_end_head') or 'none'} "
        f"(baseline={receipt.get('baseline_head') or 'none'})",
        f"    Round Commits ({len(commits)}): {'; '.join(rendered_commits) if rendered_commits else '(none)'}",
        f"    Dirty Tree ({len(status_lines)}): {dirty_summary}",
    ]
    if receipt.get("change_metrics"):
        lines.append("    Read the complete workspace Markdown for committed change_metrics before approval, compaction or trial claims.")
    if isinstance(receipt.get("acceptance_check"), dict):
        acc = receipt["acceptance_check"]
        lines.append(
            f"    Host Acceptance Command: passed={acc.get('passed')} reason={acc.get('reason')} "
            f"exit_code={acc.get('exit_code')} mutated={acc.get('mutated_workspace')}"
            + (f" paired_gain_verified=true measurement_sha256={acc['stdout_sha256']}" if acc.get("measured_gain")
               else " paired_gain_verified=false" if "verifier_sha256" in acc else "")
            + (" evidence_incomplete=true" if acc.get("evidence_incomplete") else "")
            + (f" outcome_reason={acc['outcome_reason']}" if acc.get("outcome_reason") else "")
        )
    if stat_text := receipt.get("round_diff_stat"):
        lines.append("    Round Diff Stat: " + " | ".join(line.strip() for line in str(stat_text).splitlines()[-4:]))
    if receipt.get("evidence_manifest_sha256"):
        lines.append(
            f"    List workspace/evidence-{receipt['agent_run_id']}/ (see INDEX.md). Before approval, compaction or "
            "trial claims, read each required_read=true file from offset 0 to EOF along with the workspace Markdown."
        )
    if files:
        file_summary = ", ".join(
            f"{item['path']} ({item['bytes']}B{', omitted' if item.get('included') is False else ''})"
            for item in files[:8]
        )
        lines.append(f"    Captured Raw Logs ({len(files)}): {file_summary}")
    lines.extend(f"    {notice}" for notice in ws_report._capture_notice(receipt))
    lines.append(
        f"    {ws_report._CAPTURE_TITLE} (read contiguously from offset 0 to EOF via task-mcp): "
        f"uri={receipt['artifact_uri']} bytes={receipt['artifact_size']} sha256={receipt['artifact_sha256']}"
    )
    if isinstance(receipt.get("workspace_repo_view"), dict):
        rv = receipt["workspace_repo_view"]
        lines.append(
            f"    Frozen Candidate Repo View (read/grep via task-mcp repo/): "
            f"commit={rv.get('commit')} sha256={rv.get('sha256')}"
        )
    elif receipt.get("workspace_repo_view_skipped"):
        lines.append(f"    Frozen Candidate Repo View: UNAVAILABLE ({receipt['workspace_repo_view_skipped']})")
    return lines
