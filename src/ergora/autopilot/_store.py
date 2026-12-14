"""Durable run state persistence, file locks, stop control, and context snapshotting."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path, PurePosixPath
from threading import Lock
from types import MethodType
from typing import Any
from weakref import WeakKeyDictionary, WeakMethod, ref

from ergora.agents import mcp as task_mcp
from ergora.autopilot import (
    _events,
    _evidence,
    _owner_receipts,
    _projections,
    _provenance,
    _workspace,
    profiles,
    slice_metrics,
    specialist_selection,
)
from ergora.autopilot._rounds import compact_round_history, incumbent_at, is_optimization_loop, resolve_round_history
from ergora.autopilot._types import (
    MAX_CONTEXT_FILE_BYTES,
    MAX_EVIDENCE_FILE_BYTES,
    MAX_EVIDENCE_FILES,
    MAX_RUN_STATE_BYTES,
    MAX_TOTAL_CONTEXT_BYTES,
    RUN_ID_RE,
    SAFE_SLUG_RE,
    AutopilotNotFoundError,
    DispatchTicket,
    ExecContext,
    LeafOutcome,
    LeafRunner,
    StartOptions,
)
from ergora.definitions import workflows as workflow_definitions
from ergora.development.review import findings, preflight
from ergora.development.review import packets as review_packets
from ergora.storage.artifacts import LocalReadOnlyArtifactStore, VerifiedBlockFile
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    check_input_path,
    decode_record,
    fixed_file,
    fsync_directory,
    is_link,
    parse_json,
    read_raw,
    read_regular_bytes,
    relative_input_path,
    write_atomic_bytes,
    write_immutable_record,
)
from ergora.storage.git import GitMaterials, GitMaterialSizeError
from ergora.storage.state import State, file_lock, now

EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION = "operator_attestation"
EVIDENCE_TRUST_LEVEL_MISSING = "missing"
REVIEW_STAGE_MEASURED_ADOPTION = "measured-adoption"
MEASURED_ADOPTION_STATUS_MISSING = "missing_evidence"
MEASURED_ADOPTION_STATUS_UNAVAILABLE = "unavailable_requires_trusted_readback"
_OWNER_RUN_VIEW = "autopilot-owner-run-view"
MAX_SPILLED_EVIDENCE_BYTES = 16 * 1024 * 1024
MAX_SPILLED_EVIDENCE_FILES = 64
MAX_SPILLED_UPSTREAM_BYTES = 16 * 1024 * 1024
MAX_EXTERNAL_ARTIFACTS = task_mcp.MAX_EXTERNAL_ARTIFACTS
_UPSTREAM_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


@dataclass(frozen=True)
class _RunnerReceipt:
    origin: Callable[[], LeafRunner | None]
    attempt: str
    input_digest: str
    round: int
    outcome: LeafOutcome


_runner_outcomes: WeakKeyDictionary[State, dict[tuple[str, str], _RunnerReceipt]] = WeakKeyDictionary()
_runner_lock = Lock()


def _runner_reference(runner: LeafRunner) -> Callable[[], LeafRunner | None]:
    try:
        return WeakMethod(runner) if isinstance(runner, MethodType) else ref(runner)
    except TypeError:
        # Some callable objects with slots do not support weak references.
        return lambda: runner


def _same_runner(original: LeafRunner | None, current: LeafRunner) -> bool:
    if isinstance(original, MethodType) and isinstance(current, MethodType):
        return original.__self__ is current.__self__ and original.__func__ is current.__func__
    return original is current


def remember_runner_outcome(ctx: ExecContext, ticket: DispatchTicket, outcome: LeafOutcome) -> None:
    if ctx.leaf_runner is None:
        raise RuntimeError("Recording a runner outcome requires a leaf_runner callable")
    receipt = _RunnerReceipt(_runner_reference(ctx.leaf_runner), ticket.agent_run_id, ticket.input_digest, ticket.round_num, outcome)
    with _runner_lock:
        _runner_outcomes.setdefault(ctx.state, {})[ticket.run_id, ticket.leaf["path"]] = receipt


def live_runner_outcome(ctx: ExecContext, run: dict, path: str) -> LeafOutcome | None:
    if ctx.leaf_runner is None or "owner_clock" in run:
        return None
    node = run["node_states"][path]
    with _runner_lock:
        entry = _runner_outcomes.get(ctx.state, {}).get((run["run_id"], path))
    if entry is None or node.get("used_custom_runner") is not True or not _same_runner(entry.origin(), ctx.leaf_runner):
        return None
    if ((entry.attempt, entry.input_digest, entry.round) != (node.get("last_run_id"), node.get("last_input_digest"), node.get("completed_round"))
            or (entry.outcome.output_sha256, entry.outcome.verdict) != (node.get("output_sha256"), node.get("verdict"))):
        return None
    return entry.outcome


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError(f"Invalid Autopilot run ID: {run_id!r}")
    return run_id


def runs_dir(state: State, *, create: bool = False) -> Path:
    root = profiles.autopilot_root(state, create=create)
    return profiles.ensure_safe_dir(root / "runs", create=create, label="Autopilot runs")


def run_dir(state: State, run_id: str, *, create: bool = False) -> Path:
    safe_id = validate_run_id(run_id)
    base = runs_dir(state, create=create)
    target = base / safe_id
    if target.parent != base:
        raise ValueError("Invalid Autopilot run path")
    return profiles.ensure_safe_dir(target, create=create, label="Autopilot run")


def state_lock(directory: Path):
    return file_lock(directory / ".state.lock")


def advance_lock(directory: Path):
    return file_lock(directory / ".advance.lock", blocking=False)


def driver_is_active(directory: Path) -> bool:
    try:
        with advance_lock(directory):
            return False
    except BlockingIOError:
        return True


def stop_flag_path(directory: Path) -> Path:
    return directory / "stop.json"


def stop_flag_present(directory: Path) -> bool:
    path = stop_flag_path(directory)
    return path.exists() or path.is_symlink()


def write_stop_flag(directory: Path, run_id: str, reason: str) -> dict[str, Any]:
    record = {"schema_version": 1, "run_id": run_id, "requested_at": now(), "reason": reason}
    path = stop_flag_path(directory)
    if (path.exists() or path.is_symlink()) and is_link(path):
        raise ValueError("Refusing symlink Autopilot stop control file")
    write_atomic_bytes(path, canonical_json_bytes(record) + b"\n", mode=0o600)
    return record


def read_stop_reason(directory: Path, run: dict[str, Any]) -> str | None:
    req = run.get("stop_request")
    if isinstance(req, dict) and isinstance(req.get("reason"), str) and req["reason"].strip():
        return req["reason"].strip()
    path = stop_flag_path(directory)
    if not path.exists() and not path.is_symlink():
        return None
    try:
        raw = read_regular_bytes(path, max_bytes=16_384)
        parsed = parse_json(raw.decode("utf-8"), "Autopilot stop control", finite=True, bounded=True)
        if isinstance(parsed, dict) and isinstance(parsed.get("reason"), str) and parsed["reason"].strip():
            return parsed["reason"].strip()
    except (OSError, ValueError, UnicodeError, RecursionError):
        return "stopped by operator"
    return "stopped by operator"


def _attempt_wall_ms(run: dict, directory: Path, timings: dict) -> int | None:
    counts = {path: node["attempts"] - int(node.get("status") == "dispatched")
              for path, node in run.get("node_states", {}).items() if "attempts" in node}
    observed = Counter(path for path, _ in timings)
    if any(observed[path] < count for path, count in counts.items()):
        # Same-round retries and cancelled sibling resets overwrite node projections.
        try:
            history = _events.settled_leaf_times(directory)
        except (OSError, ValueError):
            return None
        for key, ms in history.items():
            path, _ = key
            if path in counts and key not in timings:
                timings[key] = ms
                observed[path] += 1
    if any(observed[path] != count for path, count in counts.items()) or None in timings.values():
        return None
    return sum(timings.values())


def resource_summary(run: dict[str, Any], directory: Path) -> dict[str, int | None]:
    """Count original attempts once, including completions retained across partial revisions."""
    attempts, timings = {}, {}
    run = resolve_round_history(directory, run)
    for snapshot in (*run.get("round_history", ()), run):
        for path, node in snapshot.get("node_states", {}).items():
            status = node.get("status")
            if status in ("completed", "failed", "cancelled") and (node.get("last_run_id") or status == "completed"):
                attempt = node.get("last_run_id") or node.get("attempts") or node.get("completed_round")
                seconds = node.get("elapsed_seconds")
                timings[path, attempt] = round(seconds * 1000) if seconds is not None else None
                if status == "completed":
                    attempts[path, attempt] = node
    completed = attempts.values()
    # Archived or reconciled attempts may lack a measurement. Preserve that distinction from zero.
    elapsed = [round(node["elapsed_seconds"] * 1000) for node in completed if node.get("elapsed_seconds") is not None]
    sizes = [node["prompt_bytes"] for node in completed if node.get("prompt_bytes") is not None]
    return {"total_leaf_wall_ms": sum(elapsed) if len(elapsed) == len(completed) else None,
            "attempt_total_leaf_wall_ms": _attempt_wall_ms(run, directory, timings),
            "total_prompt_bytes": sum(sizes) if len(sizes) == len(completed) else None,
            "completed_leaves": len(completed), "round_index": run.get("round")}


def save_run_state(directory: Path, run: dict[str, Any], *, owner_opening: bool = False) -> dict[str, Any]:
    run = resolve_round_history(directory, run)
    body = {k: v for k, v in run.items() if k != "state_sha256"}
    if "resource_meter" in run:
        body["resource_meter"] = resource_summary(run, directory)
    body["updated_at"] = now()
    projection = _evidence.compact(compact_round_history(directory, body))
    digest = canonical_sha256(projection)
    persisted = {**projection, "state_sha256": digest}
    encoded = canonical_json_bytes(persisted) + b"\n"
    if len(encoded) > MAX_RUN_STATE_BYTES:
        raise ValueError(f"Autopilot run state exceeds {MAX_RUN_STATE_BYTES} byte limit")
    control = _owner_receipts.directory(directory)
    if control is not None:
        _owner_receipts.commit(control, persisted, opening=owner_opening)
        _write_owner_view(directory, persisted)
    else:
        if "owner_clock" in persisted or _owner_receipts.requires_owner_receipts(directory):
            raise ValueError("Owner-backed Autopilot state requires its original owner receipts")
        write_atomic_bytes(directory / "state.json", encoded, mode=0o600)
    return {**body, "state_sha256": digest}


def _owner_view_bytes(snapshot: dict[str, Any]) -> bytes:
    view = {
        "schema_version": 1, "kind": _OWNER_RUN_VIEW, "run_id": snapshot["run_id"],
        "project": snapshot["project"], "round": snapshot["round"], "status": snapshot["status"],
    }
    return canonical_json_bytes(view) + b"\n"


def _write_owner_view(directory: Path, snapshot: dict[str, Any]) -> None:
    write_atomic_bytes(directory / "state.json", _owner_view_bytes(snapshot), mode=0o600)


def confirm_decision_view(directory: Path, snapshot: dict[str, Any]) -> None:
    """Confirm published names after a retry, including a rename whose directory sync failed."""
    if "owner_clock" not in snapshot:
        fsync_directory(directory)
        return
    fsync_directory(directory / "owner-receipts")
    try:
        view = read_regular_bytes(directory / "state.json", max_bytes=MAX_RUN_STATE_BYTES)
    except FileNotFoundError:
        view = None
    if view != _owner_view_bytes(snapshot):
        _write_owner_view(directory, snapshot)
    else:
        fsync_directory(directory)


def recommit_run_reservation(directory: Path, pending: _owner_receipts.PendingReservation) -> None:
    """Publish the original projection after its unchanged owner step commits."""
    _owner_receipts.recommit_reservation(pending)
    _write_owner_view(directory, pending.snapshot)


def _read_run_projection(directory: Path, safe_id: str) -> Any:
    state_path = directory / "state.json"
    if not state_path.exists() and not state_path.is_symlink():
        raise AutopilotNotFoundError(f"Unknown Autopilot run: {safe_id}")
    raw = read_regular_bytes(state_path, max_bytes=MAX_RUN_STATE_BYTES)
    try:
        return parse_json(raw.decode("utf-8"), f"Autopilot run {safe_id}", finite=True, bounded=True)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError(f"Corrupted Autopilot run state {safe_id}: {error}") from error


def load_run_projection(state: State, run_id: str) -> tuple[Path, dict[str, Any]]:
    """Authenticate the stored projection. STOP can fence active work even with a damaged archive."""
    safe_id = validate_run_id(run_id)
    directory = run_dir(state, safe_id, create=False)
    control = _owner_receipts.directory(directory)
    if control is None and _owner_receipts.requires_owner_receipts(directory):
        raise ValueError(f"Autopilot run {safe_id} requires its original owner receipts; the frozen manifest binds them")
    record = (_read_run_projection(directory, safe_id) if control is None else
              _owner_receipts.current(control)[2]["snapshot"])
    if control is None and isinstance(record, dict) and (
        record.get("kind") == _OWNER_RUN_VIEW or "owner_clock" in record
    ):
        raise ValueError(f"Autopilot run {safe_id} requires its original owner receipts; the view cannot recover them")
    if (
        not isinstance(record, dict)
        or record.get("kind") != "autopilot-run"
        or record.get("schema_version") != 1
        or record.get("run_id") != safe_id
    ):
        raise ValueError(f"Corrupted Autopilot run state: {safe_id}")
    recorded_sha = record.get("state_sha256")
    body = {k: v for k, v in record.items() if k != "state_sha256"}
    if recorded_sha != canonical_sha256(body):
        raise ValueError(f"Autopilot run state digest mismatch: {safe_id}")
    return directory, record


def load_run_state(state: State, run_id: str) -> tuple[Path, dict[str, Any]]:
    directory, record = load_run_projection(state, run_id)
    return directory, _evidence.expand(directory, resolve_round_history(directory, record))


def allocate_input_dir(directory: Path, run: dict[str, Any], leaf: dict[str, Any]) -> Path:
    inputs_root = profiles.ensure_safe_dir(directory / "inputs", create=True, label="Autopilot leaf inputs")
    slug = (SAFE_SLUG_RE.sub("_", leaf["short_path"]).strip("_") or "leaf")[:32]
    leaf_tag = canonical_sha256(leaf["path"])[:8]
    seq = int(run.get("input_seq", 0)) + 1
    while True:
        candidate = inputs_root / f"s{seq:04d}-r{run['round']:02d}-{leaf_tag}-{slug}"
        if not candidate.exists() and not candidate.is_symlink():
            run["input_seq"] = seq
            return candidate
        seq += 1


_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


@dataclass(frozen=True)
class AdmissionSections:
    """Optional frozen admission metadata collected during Autopilot start."""

    workspace_requested: bool
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    flow_map_requirements: list[dict[str, Any]] | None = None
    evidence_trust: dict[str, Any] | None = None
    prompt_budgets: dict[str, dict[str, int]] | None = None


def build_advisory_blocker_item(
    *,
    producer_leaf: str,
    attempt: int,
    round_num: int,
    payload: dict[str, Any],
    source: str,
) -> dict[str, Any] | None:
    """Build an advisory with no authority effect, skipping invalid UTF-8 text."""
    blocker = str(payload["blocker"]).strip()
    direction = str(payload["suggested_direction"]).strip()
    raw_needed = payload.get("needed_result")
    needed = raw_needed.strip() if isinstance(raw_needed, str) else ""
    evidence_ref = str(payload["evidence_ref"]).strip()
    # Validate before truncation so an unencodable suffix cannot become a different valid advisory.
    try:
        for text in (producer_leaf, blocker, direction, needed, evidence_ref, source):
            text.encode("utf-8")
    except UnicodeEncodeError:
        return None
    identity = {
        "producer_leaf": producer_leaf,
        "attempt": attempt,
        "round": round_num,
        "blocker": blocker[:512],
        "suggested_direction": direction[:256],
        "needed_result": needed[:512] or None,
        "evidence_ref": evidence_ref[:256],
    }
    return {
        "id": canonical_sha256(identity)[:12],
        **identity,
        "authority_effect": "none",
        "source": source,
    }


def _resolve_git_commit(materials: GitMaterials, ref: str, *, label: str) -> str:
    try:
        raw = materials.read("rev-parse", "--verify", f"{ref}^{{commit}}", limit=128)
    except (OSError, ValueError) as error:
        raise ValueError(f"{label} failed to resolve Git commit {ref!r}: {error}") from error
    commit = raw.decode("ascii", errors="replace").strip().lower()
    if _COMMIT_SHA_RE.fullmatch(commit) is None:
        raise ValueError(f"{label} requires a valid Git commit SHA for {ref!r}")
    if ref != "HEAD" and not commit.startswith(ref.lower()):
        raise ValueError(f"{label} commit {ref!r} did not resolve to matching commit SHA {commit[:12]}")
    return commit


def _read_committed_blob(
    materials: GitMaterials,
    commit: str,
    rel: str,
) -> tuple[str, str]:
    size_error = (f"inputs.source_excerpts[{rel}] exceeds the {MAX_CONTEXT_FILE_BYTES:,} B full-blob cap. "
                  "Requesting fewer lines still checks the complete blob.")
    try:
        loaded = materials.repository_sources({"target": commit}, [rel], authorize=lambda path: path == rel)
    except GitMaterialSizeError as error:
        raise ValueError(size_error) from error
    except UnicodeDecodeError as error:
        raise ValueError(f"inputs.source_excerpts[{rel}] must be UTF-8 text") from error
    except ValueError as error:
        raise ValueError(f"inputs.source_excerpts[{rel}] at commit {commit[:12]}: {error}") from error
    files = loaded["target"]["files"]
    if rel not in files:
        raise ValueError(f"inputs.source_excerpts[{rel}] does not exist as an ordinary file at commit {commit[:12]}")
    blob = loaded["blobs"][files[rel]["git_object"]]
    full_text = str(blob["text"])
    if len(full_text.encode("utf-8")) > MAX_CONTEXT_FILE_BYTES:
        raise ValueError(size_error)
    return full_text, str(blob["sha256"])


def _snapshot_source_excerpt(
    entry: dict[str, Any],
    materials: GitMaterials,
    head_commit: str | None,
) -> tuple[dict[str, Any], int]:
    rel = relative_input_path(entry["path"])
    explicit_commit = entry.get("source_commit")
    if explicit_commit is not None:
        pinned_commit = _resolve_git_commit(materials, str(explicit_commit), label=f"inputs.source_excerpts[{rel}]")
    else:
        if head_commit is None:
            raise RuntimeError("Source excerpt without explicit commit requires a repository head commit")
        pinned_commit = head_commit
    start_line = entry.get("start_line")
    end_line = entry.get("end_line")
    if type(start_line) is not int or type(end_line) is not int or start_line < 1 or end_line < start_line:
        raise ValueError(f"inputs.source_excerpts[{rel}] requires integer 1 <= start_line <= end_line")
    full_text, file_sha256 = _read_committed_blob(materials, pinned_commit, rel)
    # Git source line numbers are based on physical LF (including CRLF) boundaries.
    *terminated, final = full_text.split("\n")
    all_lines = [line.removesuffix("\r") for line in terminated]
    if final:
        all_lines.append(final)
    if end_line > len(all_lines):
        raise ValueError(
            f"inputs.source_excerpts[{rel}] line range L{start_line}-L{end_line} exceeds file line count ({len(all_lines)})"
        )
    selected = all_lines[start_line - 1 : end_line]
    excerpt_text = "\n".join(selected)
    numbered_bytes = sum(
        len(f"{lineno}| {line}\n".encode())
        for lineno, line in enumerate(selected, start=start_line)
    )
    snapshot = {
        "path": rel,
        "source_commit": pinned_commit,
        "file_sha256": file_sha256,
        "start_line": start_line,
        "end_line": end_line,
        "text": excerpt_text,
    }
    return snapshot, numbered_bytes


def _snapshot_source_excerpts(
    entries: list[dict[str, Any]],
    repo: Path,
    total_bytes: int,
) -> tuple[list[dict[str, Any]], int]:
    if not entries:
        return [], total_bytes
    materials = GitMaterials(repo, max_bytes=MAX_CONTEXT_FILE_BYTES + 256)
    head_commit = (
        _resolve_git_commit(materials, "HEAD", label="inputs.source_excerpts")
        if any(entry.get("source_commit") is None for entry in entries)
        else None
    )
    snapshots: list[dict[str, Any]] = []
    for entry in entries:
        snapshot, size = _snapshot_source_excerpt(entry, materials, head_commit)
        total_bytes += size
        if total_bytes > MAX_TOTAL_CONTEXT_BYTES:
            raise ValueError(
                f"Combined task_file, context_files, source_excerpts and --evidence-file exceed {MAX_TOTAL_CONTEXT_BYTES} byte limit"
            )
        snapshots.append(snapshot)
    return snapshots, total_bytes


def read_repo_text(
    path_text: str, project_repo: Path, label: str, *, preserve_bom: bool = False,
) -> tuple[str, str, int]:
    rel = relative_input_path(path_text)
    candidate = project_repo / rel
    check_input_path(candidate, project_repo)
    raw = read_regular_bytes(candidate, max_bytes=MAX_CONTEXT_FILE_BYTES)
    text = raw.decode("utf-8" if preserve_bom else "utf-8-sig")
    if "\x00" in text:
        raise ValueError(f"{label} must be UTF-8 text without NUL bytes: {rel}")
    return rel, text, len(raw)


def _is_case_insensitive_dir(directory: Path) -> bool:
    if sys.platform == "win32":
        return True
    try:
        resolved = directory.resolve(strict=True)
        for entry in resolved.iterdir():
            swapped = entry.name.swapcase()
            if swapped == entry.name:
                continue
            try:
                entry_stat = os.lstat(entry)
            except OSError:
                continue
            alt = resolved / swapped
            try:
                alt_stat = os.lstat(alt)
            except OSError:
                return False
            return os.path.samestat(entry_stat, alt_stat)
    except OSError:
        return False
    return False


def _dir_case_insensitive_for(parent: Path, name: str) -> bool:
    if sys.platform == "win32":
        return True
    swapped = name.swapcase()
    if swapped != name:
        with suppress(OSError):
            alt = parent / swapped
            return alt.exists() and os.path.samefile(parent / name, alt)
        return False
    return _is_case_insensitive_dir(parent)


def _actual_entry_name(parent: Path, part: str, *, case_insensitive: bool) -> str:
    target = parent / part
    part_nfc = unicodedata.normalize("NFC", part)
    part_fold = part_nfc.casefold()
    check_equiv = case_insensitive or sys.platform == "darwin"
    try:
        with os.scandir(parent) as it:
            exact: str | None = None
            same: str | None = None
            for entry in it:
                if entry.name == part:
                    exact = entry.name
                    if not check_equiv:
                        break
                elif check_equiv:
                    ent_nfc = unicodedata.normalize("NFC", entry.name)
                    if (case_insensitive and ent_nfc.casefold() == part_fold) or ent_nfc == part_nfc:
                        with suppress(OSError):
                            if os.path.samefile(entry.path, target):
                                same = entry.name
            return same or exact or part
    except OSError:
        return part


def _repo_canonical_rel_and_ci_dirs(candidate: Path, project_repo: Path) -> tuple[str | None, bool, list[str]]:
    try:
        resolved_repo = project_repo.resolve(strict=True)
        resolved_file = candidate.resolve(strict=True)
        rel = resolved_file.relative_to(resolved_repo)
    except (OSError, ValueError):
        return None, False, []
    root_ci = _is_case_insensitive_dir(resolved_repo)
    if rel == Path("."):
        return ".", root_ci, []
    cur = resolved_repo
    actual_parts: list[str] = []
    ci_dirs: list[str] = []
    for idx, part in enumerate(rel.parts):
        part_ci = root_ci or _dir_case_insensitive_for(cur, part)
        if not root_ci and part_ci and idx > 0:
            ci_dirs.append(PurePosixPath(*actual_parts).as_posix())
        actual = _actual_entry_name(cur, part, case_insensitive=part_ci)
        actual_parts.append(actual)
        cur = cur / actual
    return PurePosixPath(*actual_parts).as_posix(), root_ci or bool(ci_dirs), ci_dirs


def _repo_canonical_rel_and_ci(candidate: Path, project_repo: Path) -> tuple[str | None, bool]:
    rel, saw_ci, _ = _repo_canonical_rel_and_ci_dirs(candidate, project_repo)
    return rel, saw_ci


def _repo_canonical_rel(candidate: Path, project_repo: Path) -> str | None:
    rel, _, _ = _repo_canonical_rel_and_ci_dirs(candidate, project_repo)
    return rel


def _contained_real_dir(resolved_base: Path, cur: Path) -> Path | None:
    try:
        if is_link(cur) or not cur.is_dir():
            return None
        resolved_cur = cur.resolve(strict=True)
    except (OSError, ValueError):
        return None
    return resolved_cur if resolved_cur.is_relative_to(resolved_base) else None


def _probe_single_rel_path_ci_dirs(
    resolved_base: Path,
    rel_str: str,
    checked: set[str],
    blocked: set[str],
    found: set[str],
) -> None:
    built: list[str] = []
    cur = resolved_base
    for part in PurePosixPath(rel_str).parent.parts:
        if part in ("", ".", "..", "/"):
            break
        built.append(part)
        key = "/".join(built)
        if key in blocked:
            break
        cur = cur / part
        if key in checked:
            continue
        checked.add(key)
        resolved_cur = _contained_real_dir(resolved_base, cur)
        if resolved_cur is None:
            blocked.add(key)
            break
        if _is_case_insensitive_dir(resolved_cur):
            found.add(key)


def _probe_rel_paths_ci_dirs(base_dir: Path, rel_paths: Iterable[str]) -> set[str]:
    resolved_base = base_dir.resolve()
    checked: set[str] = set()
    blocked: set[str] = set()
    found: set[str] = set()
    for rel_str in rel_paths:
        if isinstance(rel_str, str) and "/" in rel_str and not rel_str.startswith("/"):
            _probe_single_rel_path_ci_dirs(resolved_base, rel_str, checked, blocked, found)
    return found


def _probe_policy_rule_ci_dirs(repo: Path, extra: Any) -> list[str]:
    if not isinstance(extra, dict):
        return []
    raw_rules: list[str] = []
    if isinstance(extra.get("author_narrative_attachments"), list):
        raw_rules.extend(x for x in extra["author_narrative_attachments"] if isinstance(x, str))
    if isinstance(extra.get("attachment_scopes"), dict):
        raw_rules.extend(k for k in extra["attachment_scopes"] if isinstance(k, str))
    canon_rules: list[str] = []
    for raw in raw_rules:
        with suppress(ValueError):
            canon_rules.append(_projections.canonical_attachment_path(raw))
    return sorted(_probe_rel_paths_ci_dirs(repo, canon_rules))


def _resolve_existing_dir(raw: str | Path | None) -> Path | None:
    if raw is None or (isinstance(raw, str) and not raw):
        return None
    with suppress(OSError):
        resolved = Path(raw).resolve()
        if resolved.is_dir():
            return resolved
    return None


def _run_with_probed_ci_dirs(
    run: dict[str, Any],
    roots: Iterable[str | Path | None],
    rel_paths: Iterable[str],
) -> dict[str, Any]:
    context = run.get("initial_context") or {}
    if context.get("case_insensitive_fs"):
        return run
    existing = set(context.get("case_insensitive_dirs") or ())
    found: set[str] = set()
    seen_roots: set[Path] = set()
    path_list = [p for p in rel_paths if isinstance(p, str)]
    for raw_root in roots:
        resolved = _resolve_existing_dir(raw_root)
        if resolved is None or resolved in seen_roots:
            continue
        seen_roots.add(resolved)
        if _is_case_insensitive_dir(resolved):
            return {**run, "initial_context": {**context, "case_insensitive_fs": True}}
        found.update(_probe_rel_paths_ci_dirs(resolved, path_list))
    if not (found - existing):
        return run
    return {**run, "initial_context": {**context, "case_insensitive_dirs": sorted(existing | found)}}


def _detect_fs_sensitivity(
    repo: Path,
    inputs: dict[str, Any],
    evidence_files: tuple[Path, ...],
    *,
    workspace_dir: Path | None = None,
) -> tuple[bool, list[str], bool]:
    root_ci = _is_case_insensitive_dir(repo)
    ws_dir = _resolve_existing_dir(workspace_dir)
    if ws_dir is not None and ws_dir == repo.resolve():
        ws_dir = None
    if root_ci or (ws_dir is not None and _is_case_insensitive_dir(ws_dir)):
        return True, [], True
    unicode_norm = sys.platform == "darwin"
    candidates: list[Path] = []
    if inputs.get("task_file"):
        candidates.append(repo / str(inputs["task_file"]))
    candidates.extend(repo / str(src) for src in inputs.get("context_files") or ())
    for spec in inputs.get("source_excerpts") or ():
        if isinstance(spec, dict) and isinstance(spec.get("path"), str):
            candidates.append(repo / spec["path"])
    candidates.extend(p.expanduser() for p in evidence_files)
    ci_dirs: set[str] = set(_probe_policy_rule_ci_dirs(repo, inputs.get("extra")))
    if ws_dir is not None:
        ci_dirs.update(_probe_policy_rule_ci_dirs(ws_dir, inputs.get("extra")))
    for cand in candidates:
        _, _, dirs = _repo_canonical_rel_and_ci_dirs(cand, repo)
        ci_dirs.update(dirs)
    return False, sorted(ci_dirs), unicode_norm


def _repo_view_rel_paths(repo_view: dict[str, Any] | Path) -> list[str]:
    if isinstance(repo_view, Path):
        if not repo_view.is_file():
            return []
        view = decode_record(read_regular_bytes(repo_view, max_bytes=2 << 20, reject_symlink_ancestors=True))
    elif isinstance(repo_view, dict):
        view = repo_view
    else:
        return []
    return task_mcp.repo_view_inventory_paths(view) if isinstance(view, dict) else []


def record_repo_view_ci_dirs(context: dict[str, Any], repo: Path, repo_view: dict[str, Any] | Path) -> None:
    """Record any individually casefolded subdirectories exposed through a pinned repo_view."""
    if context.get("case_insensitive_fs"):
        return
    found: set[str] = set(context.get("case_insensitive_dirs") or ())
    found.update(_probe_rel_paths_ci_dirs(repo, _repo_view_rel_paths(repo_view)))
    if found:
        context["case_insensitive_dirs"] = sorted(found)


def _evidence_source_paths(
    path: Path,
    selected: Path,
    name: str,
    project_repo: Path | None,
) -> tuple[list[str], list[str]]:
    sources: list[str] = []
    repo_rel = _repo_canonical_rel(selected, project_repo) if project_repo is not None else None
    in_repo = bool(repo_rel and repo_rel != ".")
    if in_repo and repo_rel is not None:
        sources.append(repo_rel)
    if not path.is_absolute():
        with suppress(ValueError):
            if rel := _projections.canonical_attachment_path(path.as_posix()):
                sources.append(rel)
    if selected.name != name:
        sources.append(selected.name)
    # Preserve basename ambiguity whenever repository-relative identity cannot be established.
    ambiguous = [] if in_repo else list(dict.fromkeys([selected.name, name]))
    return list(dict.fromkeys(sources)), ambiguous


def _snapshot_evidence_file(
    path: Path,
    *,
    max_bytes: int = MAX_EVIDENCE_FILE_BYTES,
    project_repo: Path | None = None,
) -> dict[str, Any]:
    selected = path.expanduser()
    name = SAFE_SLUG_RE.sub("_", selected.name).strip("._-")[:128] or "evidence"
    raw = read_regular_bytes(selected, max_bytes=max_bytes, reject_symlink_ancestors=True)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"Operator evidence must be UTF-8 text: {name}") from error
    if "\x00" in text:
        raise ValueError(f"Operator evidence cannot contain NUL bytes: {name}")
    entry: dict[str, Any] = {"name": name, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw), "text": text}
    source_paths, ambiguous_sources = _evidence_source_paths(path, selected, name, project_repo)
    if source_paths:
        entry["source_paths"] = source_paths
    if ambiguous_sources:
        entry["ambiguous_sources"] = ambiguous_sources
    return entry


def _make_frozen_evidence_entry(
    name: str,
    text: str,
    *,
    max_bytes: int = MAX_EVIDENCE_FILE_BYTES,
    source_paths: list[str] | None = None,
    ambiguous_sources: list[str] | None = None,
) -> dict[str, Any]:
    raw = text.encode("utf-8")
    if len(raw) > max_bytes or "\x00" in text:
        raise ValueError(f"Review packet attachment {name} exceeds {max_bytes} byte limit or is invalid")
    entry: dict[str, Any] = {"name": name, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw), "text": text}
    if source_paths:
        entry["source_paths"] = list(dict.fromkeys(source_paths))
    if ambiguous_sources:
        entry["ambiguous_sources"] = list(dict.fromkeys(ambiguous_sources))
    return entry


def _packet_context_entries(packet: dict, prefix: str, *, max_entry_bytes: int = MAX_EVIDENCE_FILE_BYTES) -> tuple[list[dict], list[str]]:
    entries, index = [], []
    source = packet["source"]
    # A pure rename has no textual hunk. Bind the head source even when the
    # reviewer has no repository view or only a subset of the candidate tree.
    removed: dict[str, list[str]] = {}
    for row in packet["changes"]:
        if row["status"] == "D":
            removed.setdefault(row["before"]["git_object"], []).append(row["path"])
    renamed = [row["path"] for row in packet["changes"] if row["status"] == "A"
               and source["head"]["files"][row["path"]]["git_object"] in removed]
    rename_entries: dict[str, dict] = {}
    for number, path in enumerate(dict.fromkeys([*packet["context_paths"], *renamed]), 1):
        # A path deleted on the candidate can still be explicitly selected as context.
        revision = next(key for key in ("head", "diff_base", "base") if path in source[key]["files"])
        oid = source[revision]["files"][path]["git_object"]
        blob = source["blobs"][oid]
        slug = SAFE_SLUG_RE.sub("_", path)[:80]
        name = f"{prefix}-ctx{number:02d}-{slug}"
        if path in renamed and oid in rename_entries:
            entry = rename_entries[oid]
            name = entry["name"]
            entry["source_paths"].append(path)
        else:
            origins = [path, *removed[oid]] if path in renamed else [path]
            entry = _make_frozen_evidence_entry(name, blob["text"], max_bytes=max_entry_bytes, source_paths=origins)
            entries.append(entry)
            if path in renamed:
                rename_entries[oid] = entry
        index.append(f"- {path} ({revision}, sha256={blob['sha256']}): {name}")
    return entries, index


def _packet_head_diagnostics(documents: list[dict], head: str) -> list[dict]:
    diagnostics = []
    for doc in documents:
        declared_heads = re.findall(r"(?<![\w-])HEAD=([a-fA-F0-9]{7,40})\b", doc["text"])
        for declared in dict.fromkeys(declared_heads):
            if not head.lower().startswith(declared.lower()):
                diagnostics.append({
                    "code": "evidence_head_mismatch", "severity": "warning", "head_mismatch": True,
                    "name": doc["name"], "declared_head": declared, "admitted_head": head,
                    "message": f"{doc['name']} declares HEAD={declared}, which differs from the admitted packet HEAD={head}.",
                })
    return diagnostics


def _snapshot_review_packet(
    packet_dir: Path,
    *,
    staging: Path | None = None,
    max_entry_bytes: int = MAX_EVIDENCE_FILE_BYTES,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    verified = review_packets.read(packet_dir)
    packet_sha = str(verified["packet_sha256"])
    packet = verified["packet"]
    repo = packet["repository"]
    changes = packet["changes"]
    contexts = list(packet["context_paths"])
    req = packet["requirements"]
    ev_docs = list(packet["evidence"])
    prefix = f"review-packet-{packet_sha[:12]}"
    context_entries, context_index = _packet_context_entries(packet, prefix, max_entry_bytes=max_entry_bytes)
    diagnostics = _packet_head_diagnostics(ev_docs, repo["head"])
    index = diff_index(packet)
    summary_lines = [
        f"# Verified Review Packet ({packet_sha})",
        f"- repository: `{repo['id']}` (`{repo['object_format']}`)",
        f"- comparison: `{repo['comparison']}` (`base={repo['base']}`, `diff_base={repo['diff_base']}`, `head={repo['head']}`)",
        "- changed_files: " + (", ".join(f"{item['status']}:{item['path']}" for item in changes) or "(none)"),
        "- context_paths: " + (", ".join(contexts) or "(none)"),
        *context_index,
        *_index_pages(index),
        "When granted, read packet/{diff_base,base,head}/<path> with start_line or symbol. Read the complete patch.",
        f"- checks: {packet['coverage']['checks']}",
        *(f"- {item['code']}: {item['message']}" for item in diagnostics),
        "- evidence_docs: " + (", ".join(f"{doc['name']} (sha256={doc['sha256'][:12]})" for doc in ev_docs) or "(none)"),
        "",
        f"## Requirements ({req['name']}, sha256={req['sha256']})",
        req["text"].rstrip("\n"),
    ]
    change_sources: list[str] = []
    for item in changes:
        for key in ("path", "previous_path", "old_path"):
            raw_p = item.get(key)
            if isinstance(raw_p, str) and raw_p:
                change_sources.append(raw_p)
    summary_ambiguous: list[str] = [
        *([str(req["name"])] if isinstance(req.get("name"), str) and req["name"] else []),
        *(str(doc["name"]) for doc in ev_docs if isinstance(doc.get("name"), str) and doc["name"]),
    ]
    summary_sources: list[str] = [*change_sources, *contexts, *summary_ambiguous]
    entries = [
        _make_frozen_evidence_entry(
            f"{prefix}-summary.md",
            "\n".join(summary_lines) + "\n",
            max_bytes=max_entry_bytes,
            source_paths=summary_sources or None,
            ambiguous_sources=summary_ambiguous or None,
        )
    ]
    for idx, doc in enumerate(ev_docs, start=1):
        safe_doc = SAFE_SLUG_RE.sub("_", str(doc["name"])).strip("._-")[:80] or f"doc-{idx}"
        doc_name = str(doc["name"])
        entries.append(
            _make_frozen_evidence_entry(
                f"{prefix}-ev{idx:02d}-{safe_doc}",
                doc["text"],
                max_bytes=max_entry_bytes,
                source_paths=[doc_name],
                ambiguous_sources=[doc_name],
            )
        )
    entries.extend(context_entries)
    diff_text = str(packet["source"].get("diff") or "")
    diff_name = f"{prefix}-diff.patch"
    diff_bytes = len(diff_text.encode("utf-8"))
    if diff_text:
        diff_sources = [*change_sources, *_extract_unified_diff_paths(diff_text.split("\n"))]
        entries.append(
            _make_frozen_evidence_entry(
                diff_name, diff_text, max_bytes=max_entry_bytes, source_paths=diff_sources,
            )
        )
    metadata = {
        "packet_sha256": packet_sha,
        "repository": dict(repo),
        "changed_paths": [str(item["path"]) for item in changes],
        "requirements_sha256": req["sha256"],
        "head_changes": {item["path"]: item["after"] for item in changes},
        "diff_index": index,
        **({"inventory_sha256": _freeze_packet_sides(staging, verified)} if staging else {}),
        "context_paths": contexts,
        "checks": packet["coverage"]["checks"],
        "diagnostics": diagnostics,
        "evidence_names": [str(doc["name"]) for doc in ev_docs],
        **({"diff_name": diff_name, "diff_sha256": str(packet["source"]["diff_sha256"]), "diff_bytes": diff_bytes}
           if diff_text else {}),
    }
    return entries, metadata


def _expand_packet_diff_chunks(entries: list[dict[str, Any]], packet_meta: dict[str, Any] | None) -> list[dict[str, Any]]:
    if packet_meta is None:
        return list(entries)
    prefix = f"review-packet-{packet_meta['packet_sha256'][:12]}"
    diff_name = f"{prefix}-diff.patch"
    expanded: list[dict[str, Any]] = []
    for item in entries:
        if item["name"] == diff_name and item["size"] > MAX_CONTEXT_FILE_BYTES:
            chunks = _evidence.split_attachment(item["text"].encode("utf-8"))
            for idx, chunk in enumerate(chunks, start=1):
                expanded.append(
                    _make_frozen_evidence_entry(
                        f"{prefix}-diff-part{idx:02d}.patch",
                        chunk.decode("utf-8"),
                        source_paths=[diff_name, *item.get("source_paths", [])],
                    )
                )
        else:
            expanded.append(item)
    return expanded


def _evidence_part_count(entry: dict[str, Any]) -> int:
    if entry["size"] <= MAX_CONTEXT_FILE_BYTES:
        return 1
    return len(_evidence.split_attachment(entry["text"].encode("utf-8")))


def _needs_evidence_spill(entries: list[dict[str, Any]], *, base_files: int) -> bool:
    if base_files + len(entries) > profiles.MAX_CONTEXT_FILES:
        return True
    if sum(item["size"] for item in entries) > MAX_EVIDENCE_FILE_BYTES:
        return True
    return sum(_evidence_part_count(item) for item in entries) > MAX_EVIDENCE_FILES


def _partition_evidence_entries(
    entries: list[dict[str, Any]],
    *,
    base_files: int,
    summary_name: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    total_bytes = sum(item["size"] for item in entries)
    if total_bytes > MAX_SPILLED_EVIDENCE_BYTES:
        raise ValueError(f"Combined operator evidence exceeds {MAX_SPILLED_EVIDENCE_BYTES} byte spilled artifact limit")
    part_counts = [_evidence_part_count(item) for item in entries]
    order = sorted(
        range(len(entries)),
        key=lambda idx: (
            entries[idx]["name"] == summary_name,
            entries[idx]["size"] <= MAX_CONTEXT_FILE_BYTES,
            -entries[idx]["size"],
            idx,
        ),
    )
    spilled_indices: set[int] = set()
    rem_files = len(entries)
    rem_bytes = total_bytes
    rem_parts = sum(part_counts)
    for idx in order:
        if (
            base_files + rem_files <= profiles.MAX_CONTEXT_FILES
            and rem_bytes <= MAX_EVIDENCE_FILE_BYTES
            and rem_parts <= MAX_EVIDENCE_FILES
        ):
            break
        spilled_indices.add(idx)
        rem_files -= 1
        rem_bytes -= entries[idx]["size"]
        rem_parts -= part_counts[idx]
    if len(spilled_indices) > MAX_SPILLED_EVIDENCE_FILES:
        raise ValueError(f"Oversized operator evidence exceeds {MAX_SPILLED_EVIDENCE_FILES} spilled artifact handles")
    inline = [item for idx, item in enumerate(entries) if idx not in spilled_indices]
    spilled = [item for idx, item in enumerate(entries) if idx in spilled_indices]
    return inline, spilled


def _register_spilled_evidence(entry: dict[str, Any], staging: Path, index: int) -> dict[str, Any]:
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        staging.chmod(0o700)
    root = staging / "evidence"
    root.mkdir(mode=0o700, exist_ok=True)
    if os.name == "posix":
        root.chmod(0o700)
    locator = f"{index:04d}"
    target = root / locator
    raw = entry["text"].encode("utf-8")
    with target.open("xb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    target.chmod(0o400)
    handle = LocalReadOnlyArtifactStore().register(
        root,
        locator,
        block_table_dir=staging / "blocks",
        media_type="text/plain; charset=utf-8",
        provenance={"name": entry["name"]},
        sealed_readonly=True,
    )
    spilled_entry: dict[str, Any] = {
        "name": entry["name"],
        "uri": f"evidence/{locator}",
        "sha256": entry["sha256"],
        "size": entry["size"],
        "handle": handle,
    }
    if isinstance(entry.get("source_paths"), list) and entry["source_paths"]:
        spilled_entry["source_paths"] = list(entry["source_paths"])
    if isinstance(entry.get("ambiguous_sources"), list) and entry["ambiguous_sources"]:
        spilled_entry["ambiguous_sources"] = list(entry["ambiguous_sources"])
    return spilled_entry


def _collect_evidence_snapshots(
    packet_entries: list[dict[str, Any]],
    evidence_files: tuple[Path, ...],
    *,
    max_file_bytes: int = MAX_EVIDENCE_FILE_BYTES,
    enforce_inline_total: bool = True,
    project_repo: Path | None = None,
) -> list[dict[str, Any]]:
    snapshots = []
    used = 0
    total_limit = MAX_EVIDENCE_FILE_BYTES if enforce_inline_total else MAX_SPILLED_EVIDENCE_BYTES
    max_items = profiles.MAX_CONTEXT_FILES if enforce_inline_total else profiles.MAX_CONTEXT_FILES + MAX_SPILLED_EVIDENCE_FILES
    for item in chain(
        packet_entries,
        (_snapshot_evidence_file(p, max_bytes=max_file_bytes, project_repo=project_repo) for p in evidence_files),
    ):
        if len(snapshots) >= max_items:
            raise ValueError(f"Combined operator evidence exceeds {max_items} files")
        used += item["size"]
        if used > total_limit:
            raise ValueError(f"Combined operator evidence exceeds {total_limit} byte limit")
        snapshots.append(item)
    return snapshots


def _validate_inline_evidence(files: list[dict], combined_bytes: int) -> None:
    if any(item["size"] > MAX_CONTEXT_FILE_BYTES for item in files):
        raise ValueError(f"Inline operator evidence exceeds {MAX_CONTEXT_FILE_BYTES} byte limit per file")
    if combined_bytes > MAX_TOTAL_CONTEXT_BYTES:
        raise ValueError(f"Combined operator evidence and context exceed {MAX_TOTAL_CONTEXT_BYTES} byte limit")


def _context_file(repo: Path, source: str, remaining: int, staging: Path | None, index: int) -> tuple[dict[str, Any], int]:
    path = check_input_path(repo / source, repo)
    before = path.stat()
    entry: dict[str, Any]
    if before.st_size > task_mcp.MAX_CONTEXT_ARTIFACT_BYTES:
        raise ValueError(f"Context file {source} exceeds the 8 MiB limit")
    if before.st_size <= min(remaining, MAX_CONTEXT_FILE_BYTES):
        raw = read_regular_bytes(path, max_bytes=min(remaining, MAX_CONTEXT_FILE_BYTES), reject_symlink_ancestors=True)
        text = raw.decode("utf-8")
        if "\x00" in text:
            raise ValueError(f"inputs.context_files must be UTF-8 text without NUL bytes: {source}")
        entry, used = {"source": source, "text": text}, len(raw)
    else:
        if staging is None:
            raise ValueError(f"Context file {source} needs run-owned artifact storage")
        staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            staging.chmod(0o700)
        root = staging / "context"
        root.mkdir(mode=0o700, exist_ok=True)
        if os.name == "posix":
            root.chmod(0o700)
        locator = f"{index:04d}"
        with VerifiedBlockFile(repo, source).open(before.st_size) as blocks, (root / locator).open("xb") as output:
            blocks.scan(lambda _: None, copy_to=output)
            output.flush()
            os.fsync(output.fileno())
        (root / locator).chmod(0o400)
        raw = read_regular_bytes(root / locator, max_bytes=task_mcp.MAX_CONTEXT_ARTIFACT_BYTES, reject_symlink_ancestors=True)
        preview = task_mcp.context_preview(source, raw)
        handle = LocalReadOnlyArtifactStore().register(root, locator, block_table_dir=staging / "blocks",
            media_type="text/plain", provenance={"source": source}, sealed_readonly=True)
        if hashlib.sha256(raw).hexdigest() != handle["sha256"]:
            raise ValueError("Context changed before sealing")
        entry, used = {"source": source, "uri": f"context/{locator}", "handle": handle, "preview": preview}, 0
    if (canon_rel := _repo_canonical_rel(path, repo)) is not None and canon_rel != source:
        entry["source_paths"] = [canon_rel]
    after = path.stat()
    if not os.path.samestat(before, after) or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise ValueError(f"Context file changed while freezing {source}")
    return entry, used


def spilled_context(context: dict, leaf: dict | None = None) -> list[dict]:
    items = [item for item in context.get("context_files", []) if "handle" in item]
    if not items or leaf is None:
        return items
    scopes = leaf["permissions"]["read"]
    return [item for item in items if any(
        (PurePosixPath("workspace") / item["source"]).is_relative_to(scope) for scope in scopes)]


def spilled_evidence(context: dict) -> list[dict]:
    raw = context.get("spilled_evidence")
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_SPILLED_EVIDENCE_FILES:
        raise ValueError("Spilled evidence list is malformed or exceeds capacity")
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("handle"), dict):
            raise ValueError("Spilled evidence entry must contain a handle object")
    return raw


def _verify_spilled_evidence_grants(
    directory: Path, context: dict, tables: Path, *, verify: bool,
) -> dict[str, dict[str, Any]]:
    ev_root = directory / "artifacts/evidence"
    resources: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    for index, item in enumerate(spilled_evidence(context)):
        handle = item["handle"]
        locator = f"{index:04d}"
        size = item.get("size")
        if (
            item.get("uri") != f"evidence/{locator}"
            or type(size) is not int
            or not 0 < size <= MAX_SPILLED_EVIDENCE_BYTES
            or handle.get("locator") != locator
            or handle.get("provenance") != {"name": item.get("name")}
            or handle.get("sha256") != item.get("sha256")
            or handle.get("size_bytes") != size
            or handle.get("sealed_readonly") is not True
        ):
            raise ValueError("Spilled evidence artifact differs from its frozen source")
        total_bytes += size
        if total_bytes > MAX_SPILLED_EVIDENCE_BYTES:
            raise ValueError("Spilled evidence exceeds maximum total byte limit")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=ev_root, block_table_dir=tables, verify_all_blocks=True)
        resources[item["uri"]] = {"handle": handle, "grant_root": str(ev_root), "block_table_dir": str(tables)}
    return resources


def external_context(directory: Path, context: dict, *, verify: bool = False, leaf: dict | None = None) -> dict:
    root, tables = directory / "artifacts/context", directory / "artifacts/blocks"
    resources = {}
    selected = spilled_context(context, leaf)
    for index, item in enumerate(context.get("context_files", [])):
        if item not in selected:
            continue
        handle = item["handle"]
        locator = f"{index:04d}"
        if (not isinstance(handle, dict) or item.get("uri") != f"context/{locator}" or handle.get("locator") != locator
                or handle.get("provenance") != {"source": item["source"]} or handle.get("sealed_readonly") is not True):
            raise ValueError("Context artifact differs from its frozen source")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=root, block_table_dir=tables, verify_all_blocks=True)
        resources[item["uri"]] = {"handle": handle, "grant_root": str(root), "block_table_dir": str(tables)}
    resources.update(_verify_spilled_evidence_grants(directory, context, tables, verify=verify))
    return resources


def _repo_identity(repo: Path, commit: str) -> str:
    roots = sorted(
        line for line in GitMaterials(repo).read("rev-list", "--max-parents=0", commit).decode("ascii").splitlines() if line
    )
    if not roots:
        raise ValueError("Missing Git root commits for repository identity")
    return "git-roots-sha256:" + canonical_sha256(roots)


def lesson_scope(project: dict, root: dict, benchmark: dict, commit: str) -> dict:
    facts = {"workflow": f"{root['id']}@{root['version']}", **{k: benchmark[k] for k in ("workload", "oracle") if k in benchmark}}
    return {"project": project["id"], "repo_identity": _repo_identity(Path(project["repo"]), commit),
            "commit": commit, "applicability": facts}


def admission_repo_scope(project: dict, config: dict, context: dict, root: dict, routes: list) -> dict:
    packet = context.get("review_packet", {}).get("repository", {})
    revisions = {row["source_commit"] for row in context.get("source_excerpts", [])}
    revisions.update(v for v in (packet.get("head"), config["inputs"].get("repo_view", {}).get("commit")) if v)
    if len(revisions) > 1:
        return {}
    try:
        commit = _resolve_git_commit(GitMaterials(Path(project["repo"])), next(iter(revisions), "HEAD"), label="Lesson")
        scope = lesson_scope(project, root, config.get("loop", {}).get("benchmark", {}), commit)
    except ValueError:
        # Unborn repositories and packets from another repository cannot supply a local lesson scope.
        return {}
    backends = {route["tool"] for route in routes}
    if len(backends) == 1:
        scope["applicability"]["backend"] = backends.pop()
    return scope


def freeze_repo_view(directory: Path, repo: Path, request: dict) -> dict:
    artifacts = directory / "artifacts"
    artifacts.mkdir(mode=0o700, exist_ok=True)
    if os.name == "posix":
        artifacts.chmod(0o700)
    try:
        view = task_mcp.materialize_repo_view(repo, request["commit"], artifacts / "repo", paths=request.get("paths"))
    except ValueError as error:
        raise ValueError(f"Cannot freeze repo_view at {request['commit']} in the project repository: {error}") from error
    write_immutable_record(artifacts / "repo-view.json", view)
    return {"commit": view["commit"], "sha256": canonical_sha256(view)}


def register_spilled_upstream(run_dir: Path, reference: dict[str, str], response: str) -> dict[str, Any]:
    run_id = reference.get("run_id")
    if not isinstance(run_id, str) or _UPSTREAM_RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError(f"Invalid upstream run ID for spilled response: {run_id!r}")
    raw = response.encode("utf-8")
    size = len(raw)
    if not 0 < size <= MAX_SPILLED_UPSTREAM_BYTES:
        raise ValueError(f"Upstream response size {size} is outside the spilled artifact limit")
    staging = run_dir / "artifacts"
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        staging.chmod(0o700)
    root = staging / "upstream"
    root.mkdir(mode=0o700, exist_ok=True)
    if os.name == "posix":
        root.chmod(0o700)
    locator = f"run-{run_id}.md"
    target = root / locator
    try:
        write_atomic_bytes(target, raw, mode=0o400, exclusive=True)
        target.chmod(0o400)
    except FileExistsError:
        existing = read_regular_bytes(target, max_bytes=MAX_SPILLED_UPSTREAM_BYTES, reject_symlink_ancestors=True)
        if existing != raw or (os.name == "posix" and target.lstat().st_mode & 0o222):
            raise ValueError(f"Spilled upstream artifact {locator} differs from verified response") from None
    provenance = {
        "instance": reference["instance"],
        "run_id": run_id,
        "result_sha256": reference["result_sha256"],
    }
    handle = LocalReadOnlyArtifactStore().register(
        root,
        locator,
        block_table_dir=staging / "blocks",
        media_type="text/markdown; charset=utf-8",
        format_hint="markdown",
        provenance=provenance,
        sealed_readonly=True,
    )
    return {
        **provenance,
        "uri": f"upstream/{locator}",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": size,
        "handle": handle,
    }


def _check_spilled_upstream_item(item: Any, seen: set[str]) -> tuple[str, int, dict[str, Any]]:
    if not isinstance(item, dict) or not isinstance(item.get("handle"), dict):
        raise ValueError("Spilled upstream entry must contain a handle object")
    instance, run_id, result_sha = item.get("instance"), item.get("run_id"), item.get("result_sha256")
    size, handle = item.get("size"), item["handle"]
    if not isinstance(instance, str) or instance in seen or not isinstance(run_id, str) or _UPSTREAM_RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("Spilled upstream artifact has duplicate or invalid producer identity")
    seen.add(instance)
    locator = f"run-{run_id}.md"
    uri = f"upstream/{locator}"
    provenance = {"instance": instance, "run_id": run_id, "result_sha256": result_sha}
    if (
        item.get("uri") != uri or type(size) is not int or not 0 < size <= MAX_SPILLED_UPSTREAM_BYTES
        or handle.get("locator") != locator or handle.get("provenance") != provenance
        or handle.get("sha256") != item.get("sha256") or handle.get("size_bytes") != size
        or handle.get("sealed_readonly") is not True
        or handle.get("media_type") != "text/markdown; charset=utf-8"
        or handle.get("format_hint") != "markdown"
    ):
        raise ValueError("Spilled upstream artifact differs from its verified producer")
    return uri, size, handle


def verify_spilled_upstream_grants(
    directory: Path, entries: list[dict[str, Any]] | None, *, verify: bool = False,
) -> dict[str, dict[str, Any]]:
    if not entries:
        return {}
    if not isinstance(entries, list) or len(entries) > MAX_EXTERNAL_ARTIFACTS:
        raise ValueError("Spilled upstream list is malformed or exceeds capacity")
    up_root, tables = directory / "artifacts/upstream", directory / "artifacts/blocks"
    resources: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    total_bytes = 0
    for item in entries:
        uri, size, handle = _check_spilled_upstream_item(item, seen)
        if uri in resources:
            raise ValueError("Spilled upstream artifact has duplicate producer URI")
        total_bytes += size
        if total_bytes > MAX_SPILLED_UPSTREAM_BYTES:
            raise ValueError("Spilled upstream artifacts exceed maximum total byte limit")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=up_root, block_table_dir=tables, verify_all_blocks=True)
        resources[uri] = {"handle": handle, "grant_root": str(up_root), "block_table_dir": str(tables)}
    return resources


def verify_workspace_artifact_grants(
    directory: Path, entries: list[dict[str, Any]] | None, *, verify: bool = False,
) -> dict[str, dict[str, Any]]:
    if not entries:
        return {}
    if not isinstance(entries, list) or len(entries) > MAX_EXTERNAL_ARTIFACTS:
        raise ValueError("Workspace artifact list is malformed or exceeds capacity")
    ws_root, tables = directory / "artifacts/workspace", directory / "artifacts/blocks"
    resources: dict[str, dict[str, Any]] = {}
    seen_uris: set[str] = set()
    total_bytes = 0
    for item in entries:
        uri, size, handle = workflow_definitions.validate_workspace_artifact_entry(item, seen_uris=seen_uris)
        if size > _workspace.MAX_WORKSPACE_ARTIFACT_BYTES or handle.get("size_bytes", 0) > _workspace.MAX_WORKSPACE_ARTIFACT_BYTES:
            raise ValueError("Workspace artifact exceeds maximum individual byte limit")
        total_bytes += size
        if total_bytes > MAX_SPILLED_UPSTREAM_BYTES:
            raise ValueError("Workspace artifacts exceed maximum total byte limit")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=ws_root, block_table_dir=tables, verify_all_blocks=True)
        resources[uri] = {"handle": handle, "grant_root": str(ws_root), "block_table_dir": str(tables)}
        receipt = _workspace._verify_and_extract_embedded_receipt(ws_root, handle["locator"], item["sha256"], size)
        for member in _workspace.evidence_handles(ws_root, receipt, verify=verify).values():
            total_bytes += member["size_bytes"]
            if total_bytes > MAX_SPILLED_UPSTREAM_BYTES:
                raise ValueError("Workspace artifacts exceed maximum total byte limit")
            resources["workspace/" + member["locator"]] = {**resources[uri], "handle": member}
    return resources


def _direct_workspace_producers(run: dict[str, Any], leaf: dict[str, Any]) -> dict[str, dict[str, Any]]:
    node_states = run.get("node_states") or {}
    leaves_by_path = {
        item["path"]: item for item in run.get("leaves", ()) if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    producers: dict[str, dict[str, Any]] = {}
    for dep in leaf.get("depends_on", ()):
        raw_state = node_states.get(dep)
        nstate = raw_state if isinstance(raw_state, dict) else {}
        dep_leaf = leaves_by_path.get(dep)
        if _projections.is_workspace_producer_leaf(run, dep_leaf, nstate if isinstance(raw_state, dict) else None):
            producers[dep] = nstate
    return producers


def _matches_recorded_producer_state(item: dict[str, Any], nstate: dict[str, Any]) -> bool:
    raw_art = nstate.get("workspace_artifact")
    rec_art = raw_art if isinstance(raw_art, dict) else None
    has_art_id = bool(rec_art and any(isinstance(rec_art.get(k), str) and rec_art.get(k) for k in ("sha256", "run_id", "uri")))
    rec_run = nstate.get("last_run_id")
    has_run_id = isinstance(rec_run, str) and bool(rec_run)
    rec_round = nstate.get("completed_round")
    raw_ws = nstate.get("workspace_receipt")
    rec_ws = raw_ws if isinstance(raw_ws, dict) else None
    ws_run = rec_ws.get("agent_run_id") if rec_ws else None
    ws_round = rec_ws.get("round") if rec_ws else None
    has_ws_id = isinstance(ws_run, str) and bool(ws_run)
    if not (has_art_id or has_run_id or has_ws_id):
        return False
    checks = [
        rec_art is None or (has_art_id and all(item.get(k) == v for k, v in rec_art.items())),
        not has_run_id or item.get("run_id") == rec_run,
        type(rec_round) is not int or rec_round <= 0 or item.get("round") == rec_round,
        not (isinstance(ws_run, str) and ws_run) or item.get("run_id") == ws_run,
        type(ws_round) is not int or item.get("round") == ws_round,
    ]
    return all(checks)


def _verify_materialized_repo_members(view: dict[str, Any]) -> None:
    root = Path(view["root"])
    if ".git" in (part.lower() for part in root.parts):
        raise ValueError("Workspace repository view root contains forbidden .git path")
    files = view.get("files")
    if not isinstance(files, dict):
        raise ValueError("Workspace repository view file inventory is malformed")
    total_bytes = 0
    for rel_path, entry in files.items():
        if not isinstance(rel_path, str) or not isinstance(entry, dict):
            raise ValueError("Workspace repository view member entry is malformed")
        if ".git" in (part.lower() for part in PurePosixPath(rel_path).parts):
            raise ValueError("Workspace repository view member references forbidden .git path")
        size = entry.get("size")
        digest = entry.get("sha256")
        if type(size) is not int or size < 0 or not isinstance(digest, str):
            raise ValueError("Workspace repository view member metadata is malformed")
        total_bytes += size
        if total_bytes > task_mcp.MAX_REPO_BYTES:
            raise ValueError("Workspace repository view inventory exceeds size limit")
        try:
            with VerifiedBlockFile(
                root, rel_path, sealed_readonly=True, owner="Workspace repository view member",
            ).open(size) as stream:
                actual = stream.scan(lambda _digest: None)
        except FileNotFoundError as error:
            raise ValueError(f"Workspace repository view member {rel_path} is missing") from error
        if actual != digest:
            raise ValueError(f"Workspace repository view member {rel_path} differs from its original capture")


def _verify_workspace_repo_ref(
    directory: Path,
    ws_receipt: dict[str, Any],
    recorded_head: Any,
    *,
    verify: bool = False,
) -> dict[str, Any] | None:
    ref = ws_receipt.get("workspace_repo_view")
    if not isinstance(ref, dict):
        return None
    commit = ref.get("commit")
    sha = ref.get("sha256")
    if not isinstance(commit, str) or re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", commit) is None:
        raise ValueError("Workspace repository view commit is malformed")
    if ws_receipt.get("round_end_head") != commit:
        raise ValueError("Workspace repository view commit differs from producer round_end_head")
    if isinstance(recorded_head, str) and recorded_head != commit:
        raise ValueError("Workspace repository view commit differs from recorded direct producer head")
    if not isinstance(sha, str) or re.fullmatch(r"[a-f0-9]{64}", sha) is None:
        raise ValueError("Workspace repository view digest is malformed")
    meta = directory / "artifacts" / "workspace-repo" / f"{commit}.json"
    view = decode_record(read_regular_bytes(meta, max_bytes=2 << 20, reject_symlink_ancestors=True))
    expected_root = str(directory / "artifacts" / "workspace-repo" / commit)
    if view.get("root") != expected_root or {"commit": view.get("commit"), "sha256": canonical_sha256(view)} != ref:
        raise ValueError("Workspace repository view differs from its original capture")
    if verify:
        if view.get("mode") == "git-objects":
            task_mcp.verify_repo_materialization(view, check_git=True, verify_blobs=True)
        else:
            task_mcp.verify_repo_materialization(view)
            _verify_materialized_repo_members(view)
    return view


verify_workspace_repo_ref = _verify_workspace_repo_ref


def _workspace_artifact_repo_view(
    directory: Path,
    leaf: dict[str, Any],
    workspace_artifacts: list[dict[str, Any]] | None,
    direct_map: dict[str, dict[str, Any]],
    *,
    verify: bool = False,
) -> dict[str, Any] | None:
    if direct_map:
        # Bind strictly to current direct workspace producers; never fall back to an older round,
        # transitive ancestor, or initial repo_view if direct producer artifacts are missing or skipped.
        candidates = [
            item
            for item in reversed(workspace_artifacts or ())
            if isinstance(item.get("instance"), str)
            and item["instance"] in direct_map
            and _matches_recorded_producer_state(item, direct_map[item["instance"]])
        ]
    elif workspace_artifacts:
        direct_deps = set(leaf.get("depends_on", ()))
        direct_items = [item for item in reversed(workspace_artifacts) if item.get("instance") in direct_deps]
        candidates = direct_items or list(reversed(workspace_artifacts))
    else:
        return None
    for item in candidates:
        run_id = item.get("run_id")
        instance = item.get("instance")
        if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None or not isinstance(instance, str):
            continue
        ws_receipt, _ = _workspace.load_verified_round_capture(
            directory,
            instance=instance,
            agent_run_id=run_id,
            expected_round=item.get("round"),
            expected_artifact_sha256=item.get("sha256") if isinstance(item.get("sha256"), str) else None,
        )
        recorded_head = ((direct_map.get(instance) or {}).get("workspace_receipt") or {}).get("round_end_head")
        return _verify_workspace_repo_ref(directory, ws_receipt, recorded_head, verify=verify)
    return None


def _filter_external_grants_for_projection(
    run: dict[str, Any],
    leaf: dict[str, Any],
    external: dict[str, dict[str, Any]],
    projection: _projections.LeafProjection,
) -> dict[str, dict[str, Any]]:
    if not external:
        return {}
    context = run.get("initial_context") or {}
    ctx_items = {
        item["uri"]: item
        for item in context.get("context_files", ())
        if isinstance(item, dict) and isinstance(item.get("uri"), str)
    }
    ev_items = {
        item["uri"]: item
        for item in spilled_evidence(context)
        if isinstance(item, dict) and isinstance(item.get("uri"), str)
    }
    filtered: dict[str, dict[str, Any]] = {}
    for uri, grant in external.items():
        if uri in ctx_items:
            if projection.strip_context_files or not _projections.attachment_entry_visible_for_leaf(
                run, leaf, ctx_items[uri], projection=projection,
            ):
                continue
        elif uri in ev_items and (
            projection.strip_operator_evidence
            or not _projections.attachment_entry_visible_for_leaf(run, leaf, ev_items[uri], projection=projection)
        ):
            continue
        filtered[uri] = grant
    return filtered


def is_candidate_reviewer(run: dict, leaf: dict) -> bool:
    """Loop reviewers must never fall back to a pre-edit view of the workspace."""
    kind = (run.get("admission") or {}).get("coverage", {}).get("kind")
    return kind in {"workspace-loop", "optimization-loop"} and leaf.get("role") == "reviewer"


def is_round_planner(run: dict, leaf: dict) -> bool:
    return (
        leaf.get("path") == "root/plan"
        and is_optimization_loop(run)
        and "workspace" in leaf["permissions"]["read"]
    )


@dataclass(frozen=True)
class PlanningInputs:
    execution: dict | None = None
    snapshot: dict | None = None

    @property
    def view_ref(self) -> dict | None:
        return self.snapshot["workspace_receipt"]["workspace_repo_view"] if self.snapshot else None


def planning_inputs(run: dict, leaf: dict, dispatch_round: int | None = None) -> PlanningInputs:
    """Select the last settled trial and the opening incumbent independently."""
    if not is_round_planner(run, leaf):
        return PlanningInputs()
    number = dispatch_round or run["node_states"][leaf["path"]].get("completed_round") or run["round"]
    history = run.get("round_history", ())
    latest = next((entry["node_states"]["root/execute"] for entry in reversed(history)
                   if entry["round"] < number and entry.get("settlement")), None)
    head, source = incumbent_at(run, number)
    snapshot = history[source - 1]["node_states"]["root/execute"] if source else None
    inputs = PlanningInputs(latest, snapshot)
    if snapshot and (snapshot["workspace_receipt"].get("workspace_repo_view") or {}).get("commit") != head:
        raise ValueError("Missing verified incumbent snapshot")
    return inputs


def _resolve_leaf_repo_view(
    directory: Path,
    run: dict,
    leaf: dict,
    workspace_artifacts: list[dict[str, Any]] | None,
    *,
    verify: bool,
) -> dict | None:
    if "workspace" not in leaf["permissions"]["read"] or _workspace.workspace_authorized(run["config"], leaf):
        return None
    context = run["initial_context"]
    prior = planning_inputs(run, leaf)
    if is_round_planner(run, leaf) and workspace_artifacts:
        raise ValueError("Planner cannot receive historical artifacts through upstream dependencies")
    if prior.snapshot is not None:
        view = _workspace_artifact_repo_view(
            directory, leaf, [prior.snapshot["workspace_artifact"]], {"root/execute": prior.snapshot}, verify=True,
        )
        if view is None or prior.view_ref != {"commit": view["commit"], "sha256": canonical_sha256(view)}:
            raise ValueError("Planner repository view differs from the settled incumbent")
        return view
    direct_ws_producers = _direct_workspace_producers(run, leaf)
    if direct_ws_producers or is_candidate_reviewer(run, leaf) or (workspace_artifacts and leaf.get("readonly_safe")):
        return (
            _workspace_artifact_repo_view(directory, leaf, workspace_artifacts, direct_ws_producers, verify=verify)
            if leaf.get("readonly_safe")
            else None
        )
    if "repo_view" in context:
        view = decode_record(read_regular_bytes(directory / "artifacts/repo-view.json",
                             max_bytes=2 << 20, reject_symlink_ancestors=True))
        if (view["root"] != str(directory / "artifacts/repo")
                or context["repo_view"] != {"commit": view["commit"], "sha256": canonical_sha256(view)}):
            raise ValueError("Repository view differs from its original grant")
        return view
    return None


_GIT_ESCAPE_MAP: dict[str, int] = {
    "\\": ord("\\"),
    '"': ord('"'),
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
}


def _unquote_git_path(raw: str) -> str:
    """Decode Git C-style quoted pathnames (including UTF-8 octal byte escapes)."""
    text = raw.strip()
    if len(text) < 2 or text[0] != '"' or text[-1] != '"':
        return text
    inner = text[1:-1]
    out = bytearray()
    idx = 0
    while idx < len(inner):
        ch = inner[idx]
        if ch == "\\" and idx + 1 < len(inner):
            nxt = inner[idx + 1]
            if nxt in _GIT_ESCAPE_MAP:
                out.append(_GIT_ESCAPE_MAP[nxt])
                idx += 2
                continue
            if idx + 3 < len(inner) and all(c in "01234567" for c in inner[idx + 1 : idx + 4]):
                out.append(int(inner[idx + 1 : idx + 4], 8) & 0xFF)
                idx += 4
                continue
        out.extend(ch.encode("utf-8"))
        idx += 1
    return out.decode("utf-8", errors="surrogateescape")


def _split_git_arrow(text: str) -> list[str]:
    in_quote = False
    escaped = False
    for idx in range(len(text)):
        ch = text[idx]
        if escaped:
            escaped = False
        elif ch == "\\" and in_quote:
            escaped = True
        elif ch == '"':
            in_quote = not in_quote
        elif not in_quote and text.startswith(" -> ", idx):
            return [text[:idx], text[idx + 4 :]]
    return [text]


def _git_status_paths(lines: Any) -> list[str]:
    paths: list[str] = []
    for raw in lines or ():
        if isinstance(raw, str) and len(raw) >= 4:
            for part in _split_git_arrow(raw[3:].strip()):
                if cleaned := _unquote_git_path(part):
                    paths.append(cleaned)
    return paths


def _diff_stat_paths(stat_text: Any) -> list[str]:
    if not isinstance(stat_text, str):
        return []
    return [
        candidate
        for line in stat_text.splitlines()
        if " | " in line and (candidate := _unquote_git_path(line.rsplit(" | ", 1)[0]))
    ]


def _strip_git_ab_prefix(raw: str, prefix: str) -> str:
    cleaned = _unquote_git_path(raw)
    return cleaned[len(prefix) :] if cleaned.startswith(prefix) else cleaned


def _consume_git_diff_token(rest: str) -> tuple[str, str]:
    text = rest.lstrip()
    if not text:
        return "", ""
    if text[0] == '"':
        escaped = False
        for idx in range(1, len(text)):
            if escaped:
                escaped = False
            elif text[idx] == "\\":
                escaped = True
            elif text[idx] == '"':
                return text[: idx + 1], text[idx + 1 :].lstrip()
        return text, ""
    if (sep := text.find(' "b/')) != -1:
        return text[:sep], text[sep + 1 :]
    if (sep := text.find(" b/")) != -1:
        return text[:sep], text[sep + 1 :]
    parts = text.split(" ", 1)
    return (parts[0], parts[1].lstrip()) if len(parts) == 2 else (parts[0], "")


def _split_unquoted_diff_git_pair(text: str) -> tuple[str, str]:
    first, second = "", ""
    pos = text.find(" b/")
    while pos != -1:
        cand_a, cand_b = text[:pos], text[pos + 1 :]
        if _strip_git_ab_prefix(cand_a, "a/") == _strip_git_ab_prefix(cand_b, "b/"):
            return cand_a, cand_b
        if not first:
            first, second = cand_a, cand_b
        pos = text.find(" b/", pos + 1)
    if first:
        return first, second
    head, tail = _consume_git_diff_token(text)
    return head, tail.strip()


def _parse_diff_git_header(rest: str) -> list[str]:
    text = rest.strip()
    if not text:
        return []
    if text.startswith('"'):
        first, tail = _consume_git_diff_token(text)
        second = tail.strip()
    elif (sep := text.find(' "b/')) != -1:
        first, second = text[:sep], text[sep + 1 :].strip()
    else:
        first, second = _split_unquoted_diff_git_pair(text)
    paths: list[str] = []
    if first:
        paths.append(_strip_git_ab_prefix(first, "a/"))
    if second:
        paths.append(_strip_git_ab_prefix(second, "b/"))
    return paths


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _extract_diff_line_paths(line: str) -> list[str]:
    if line.startswith("diff --git "):
        return _parse_diff_git_header(line[11:])
    for prefix in ("rename from ", "rename to ", "copy from ", "copy to "):
        if line.startswith(prefix):
            return [_unquote_git_path(line[len(prefix) :])]
    if line.startswith(("--- ", "+++ ")):
        raw_target = line[4:].strip()
        if raw_target == "/dev/null":
            return []
        if not raw_target.startswith('"') and "\t" in raw_target:
            raw_target = raw_target.split("\t", 1)[0]
        return [_strip_git_ab_prefix(raw_target, "a/" if line.startswith("--- ") else "b/")]
    if line.startswith("Binary files ") and line.endswith(" differ") and " and " in line:
        left, right = line[13:-7].split(" and ", 1)
        return [
            *([] if left.strip() == "/dev/null" else [_strip_git_ab_prefix(left, "a/")]),
            *([] if right.strip() == "/dev/null" else [_strip_git_ab_prefix(right, "b/")]),
        ]
    return []


_CAPTURED_EVIDENCE_HEADER_RE = re.compile(
    r"^## Captured Evidence File: (.+) \(\d+ bytes\)(?: \(truncated\))?$",
    re.DOTALL,
)
_TRUNCATED_INVENTORY_PATH_RE = re.compile(r"\.\.\.#(?P<hash>[a-f0-9]{12})$")
_TRUNCATED_JSON_SUFFIX = " ...[truncated]"


def _advance_hunk_line(line: str, old_rem: int, new_rem: int) -> tuple[bool, int, int]:
    if line.startswith("-"):
        return True, max(0, old_rem - 1), new_rem
    if line.startswith("+"):
        return True, old_rem, max(0, new_rem - 1)
    if line.startswith(" ") or line == "":
        return True, max(0, old_rem - 1), max(0, new_rem - 1)
    if line.startswith("\\ "):
        return True, old_rem, new_rem
    return False, 0, 0


def _patch_lines(lines: Iterable[str]):
    old_rem = new_rem = 0
    for line in lines:
        if old_rem or new_rem:
            consumed, old_rem, new_rem = _advance_hunk_line(line, old_rem, new_rem)
            if consumed:
                yield "body", line
                continue
        if (match := _HUNK_HEADER_RE.match(line)) is not None:
            old_rem = 1 if match.group(2) is None else int(match.group(2))
            new_rem = 1 if match.group(4) is None else int(match.group(4))
            yield "hunk", line
        else:
            yield "header", line


def _extract_unified_diff_paths(lines: Iterable[str]) -> list[str]:
    return [path for kind, line in _patch_lines(lines) if kind == "header" for path in _extract_diff_line_paths(line)]


def _patch_sections(diff: str):
    section = None
    offset = 0
    for kind, line in _patch_lines(diff.split("\n")):
        if kind == "header" and line.startswith("diff --git "):
            if section:
                yield section, offset
            section = {"start": offset, "paths": _parse_diff_git_header(line[11:]), "hunks": 0,
                       "added": 0, "deleted": 0, "rename": []}
        elif kind == "header" and section and line.startswith(("rename from ", "rename to ")):
            section["rename"].extend(_extract_diff_line_paths(line))
        elif kind == "hunk" and section:
            section["hunks"] += 1
        elif section and kind == "body":
            section["added"] += int(line.startswith("+"))
            section["deleted"] += int(line.startswith("-"))
        offset += len(line.encode()) + 1
    if section:
        yield section, offset - 1


def diff_index(packet: dict) -> dict:
    """Map canonical paths to half-open byte ranges in the unchanged, rename-aware textual patch."""
    source = packet["source"]
    inventory = {item["path"]: item["status"] for item in packet["changes"]}
    rows = {}
    fallback = {"diff_sha256": source["diff_sha256"], "fallback": "ambiguous index: read complete patch", "files": []}
    for section, end in _patch_sections(source["diff"]):
        pair, rename = section["paths"], section["rename"]
        if len(pair) != 2 or (not rows and section["start"]):
            return fallback
        if pair[0] != pair[1]:
            if rename != pair or [inventory.get(p) for p in pair] != ["D", "A"]:
                return fallback
        elif rename:
            return fallback
        for path in dict.fromkeys(pair):
            if path not in inventory or path in rows:
                return fallback
            rows[path] = {"path": path, "status": inventory[path], "ranges": [[section["start"], end]],
                          **{k: section[k] for k in ("hunks", "added", "deleted")}}
    if rows.keys() != inventory.keys():
        return fallback
    return {"diff_sha256": source["diff_sha256"], "files": [rows[path] for path in sorted(rows)]}


def _index_pages(index: dict) -> list[str]:
    rows = index["files"]
    pages = ["diff_index (UTF-8 bytes, half-open, navigation only)"]
    for offset in range(0, max(1, len(rows)), 100):
        page = {**index, "files": rows[offset:offset + 100],
                "next_offset": offset + 100 if offset + 100 < len(rows) else None}
        pages.append(canonical_json_bytes(page).decode())
    return pages


def _freeze_packet_sides(staging: Path, verified: dict) -> str:
    source = verified["packet"]["source"]
    root = staging / "packet"
    root.mkdir(mode=0o700, parents=True)
    for oid, blob in source["blobs"].items():
        write_atomic_bytes(root / oid, blob["text"].encode(), mode=0o400, exclusive=True)
    files = {}
    for side in ("diff_base", "base", "head"):
        for path, row in source[side]["files"].items():
            oid = row["git_object"]
            blob = source["blobs"][oid]
            files[f"packet/{side}/{path}"] = {"commit": source[side]["commit"], "git_object": oid,
                                              "sha256": blob["sha256"], "size": len(blob["text"].encode()),
                                              "packet_sha256": verified["packet_sha256"]}
    write_immutable_record(root / "inventory.json", files)
    fsync_directory(root)
    return canonical_sha256(files)


def _packet_grants(directory: Path, run: dict, leaf: dict, projection: _projections.LeafProjection) -> dict:
    packet = run["initial_context"].get("review_packet", {})
    pin = packet.get("inventory_sha256")
    if not pin or projection.strip_repo_view:
        return {}
    root = directory / "artifacts/packet"
    files = decode_record(read_raw(root / "inventory.json", 4_000_000))
    if canonical_sha256(files) != pin:
        raise ValueError("Frozen packet inventory differs from admission")
    grants = {}
    for uri, entry in files.items():
        path = uri.split("/", 2)[2]
        if (workflow_definitions.scope_covers("workspace/" + path, leaf["permissions"]["read"])
                and _projections.attachment_visible_for_leaf(run, leaf, path, projection=projection)):
            grants[uri] = {**entry, "root": str(root)}
    return grants


def _extract_captured_header_candidates(header_lines: list[str]) -> list[str]:
    found: list[str] = []
    for idx in range(len(header_lines)):
        if not header_lines[idx].startswith("## Captured Evidence File: "):
            continue
        if (match := _CAPTURED_EVIDENCE_HEADER_RE.match("\n".join(header_lines[idx:]))) is not None:
            found.append(match.group(1))
    return found


def _scan_sealed_workspace_artifact(directory: Path, artifact: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Extract changed diff paths (strictly inside diff fences) and full captured-evidence paths."""
    handle = artifact.get("handle")
    locator = handle.get("locator") if isinstance(handle, dict) else None
    if not isinstance(locator, str) or not locator:
        return [], []
    with fixed_file(directory / "artifacts" / "workspace", locator, "Workspace artifact") as (stream, _details):
        raw = stream.read(_workspace.MAX_WORKSPACE_ARTIFACT_BYTES + 1)
    if len(raw) > _workspace.MAX_WORKSPACE_ARTIFACT_BYTES:
        raise ValueError("Sealed workspace artifact exceeds maximum byte limit")
    lines = raw.decode("utf-8", errors="replace").split("\n")
    diff_paths: list[str] = []
    evidence_paths: list[str] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.startswith(("## Round Diff vs ", "## Cumulative Diff vs Baseline ")):
            idx = _consume_diff_section(lines, idx + 1, diff_paths)
        elif line.startswith("## Captured Evidence File: "):
            idx = _consume_evidence_section(lines, idx, evidence_paths)
        else:
            idx += 1
    return diff_paths, evidence_paths


def _consume_diff_section(lines: list[str], start: int, diff_paths: list[str]) -> int:
    idx = start
    while idx < len(lines) and lines[idx] != "```diff":
        if lines[idx].startswith("## "):
            return idx
        idx += 1
    if idx >= len(lines):
        return idx
    idx += 1
    block: list[str] = []
    old_rem = new_rem = 0
    while idx < len(lines):
        line = lines[idx]
        if old_rem > 0 or new_rem > 0:
            consumed, old_rem, new_rem = _advance_hunk_line(line, old_rem, new_rem)
            if consumed:
                block.append(line)
                idx += 1
                continue
        if line == "```":
            idx += 1
            break
        if (match := _HUNK_HEADER_RE.match(line)) is not None:
            old_rem = 1 if match.group(2) is None else int(match.group(2))
            new_rem = 1 if match.group(4) is None else int(match.group(4))
        block.append(line)
        idx += 1
    diff_paths.extend(_extract_unified_diff_paths(block))
    return idx


def _consume_evidence_section(lines: list[str], start: int, evidence_paths: list[str]) -> int:
    header_lines: list[str] = [lines[start]]
    idx = start + 1
    while idx < len(lines):
        line = lines[idx]
        if line == "```text" and (recovered := _extract_captured_header_candidates(header_lines)):
            evidence_paths.extend(recovered)
            idx += 1
            while idx < len(lines) and lines[idx] != "```":
                idx += 1
            return idx + 1 if idx < len(lines) else idx
        header_lines.append(line)
        idx += 1
    return idx


def _sealed_workspace_artifact_paths(directory: Path, artifact: dict[str, Any]) -> list[str]:
    """Extract changed diff paths (strictly inside diff fences) and full captured-evidence paths."""
    diff_paths, evidence_paths = _scan_sealed_workspace_artifact(directory, artifact)
    return [*diff_paths, *evidence_paths]


def _verify_truncated_inventory_entry(item: dict[str, Any], evidence_paths: list[str]) -> None:
    raw_path = item["path"]
    trunc_match = _TRUNCATED_INVENTORY_PATH_RE.search(raw_path)
    is_json_trunc = raw_path.endswith(_TRUNCATED_JSON_SUFFIX)
    if trunc_match is None and not is_json_trunc:
        return
    if item.get("included") is not True:
        raise ValueError(
            f"Workspace capture omitted evidence entry {raw_path!r} has a truncated path and cannot be verified"
        )
    if trunc_match is None:
        raise ValueError(
            f"Workspace capture evidence entry {raw_path!r} has an unverifiable truncated path"
        )
    prefix = raw_path[: trunc_match.start()]
    digest12 = trunc_match.group("hash")
    if not any(
        full.startswith(prefix) and hashlib.sha256(full.encode("utf-8")).hexdigest()[:12] == digest12
        for full in evidence_paths
    ):
        raise ValueError(
            f"Workspace capture included evidence entry {raw_path!r} could not be matched to a full captured path"
        )


def _workspace_capture_paths(
    ws_receipt: dict[str, Any],
    *,
    artifact_paths: list[str] | None = None,
    evidence_paths: list[str] | None = None,
) -> list[str]:
    dropped: list[str] = []
    recovered_evidence = list(artifact_paths or ()) if evidence_paths is None else evidence_paths
    for item in ws_receipt.get("captured_evidence_files") or ():
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        _verify_truncated_inventory_entry(item, recovered_evidence)
        dropped.append(item["path"])
    return [
        *dropped,
        *_git_status_paths(ws_receipt.get("git_status_short")),
        *_diff_stat_paths(ws_receipt.get("round_diff_stat")),
        *_diff_stat_paths(ws_receipt.get("baseline_diff_stat")),
        *(artifact_paths or ()),
    ]


def check_workspace_capture_exclusions_for_receipt(
    directory: Path,
    run: dict[str, Any],
    leaf: dict[str, Any],
    capture: tuple[dict[str, Any], dict[str, Any]],
    projection: _projections.LeafProjection,
) -> None:
    if not _projections.has_attachment_exclusions(run, projection):
        return
    ws_receipt, ws_artifact = capture
    diff_paths, evidence_paths = _scan_sealed_workspace_artifact(directory, ws_artifact)
    capture_paths = _workspace_capture_paths(
        ws_receipt,
        artifact_paths=[*diff_paths, *evidence_paths],
        evidence_paths=evidence_paths,
    )
    check_run = _run_with_probed_ci_dirs(
        run,
        ((run.get("config") or {}).get("workspace_dir"), ws_receipt.get("workspace_dir")),
        capture_paths,
    )
    _projections.check_exposed_paths_for_leaf(
        check_run,
        leaf,
        capture_paths,
        projection=projection,
        label="Workspace capture",
    )


def _check_workspace_capture_exclusions(
    directory: Path,
    run: dict[str, Any],
    leaf: dict[str, Any],
    workspace_artifacts: list[dict[str, Any]] | None,
    projection: _projections.LeafProjection,
) -> None:
    if not workspace_artifacts or not _projections.has_attachment_exclusions(run, projection):
        return
    for item in workspace_artifacts:
        instance, run_id = item.get("instance"), item.get("run_id")
        if not isinstance(instance, str) or not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
            continue
        capture = _workspace.load_verified_round_capture(
            directory,
            instance=instance,
            agent_run_id=run_id,
            expected_round=item.get("round"),
            expected_artifact_sha256=item.get("sha256") if isinstance(item.get("sha256"), str) else None,
        )
        check_workspace_capture_exclusions_for_receipt(directory, run, leaf, capture, projection)


def leaf_read_grants(
    directory: Path,
    run: dict,
    leaf: dict,
    *,
    extra_grants: tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None] | None = None,
    verify: bool = False,
) -> tuple[dict | None, dict | None]:
    projection = _projections.effective_run_projection(run, leaf)
    if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        return None, None
    context = run["initial_context"]
    external = _filter_external_grants_for_projection(
        run, leaf, external_context(directory, context, verify=verify, leaf=leaf), projection,
    )
    spilled_upstream, workspace_artifacts = extra_grants if extra_grants is not None else (None, None)
    if projection.strip_upstream_narrative:
        spilled_upstream = None
    prior = planning_inputs(run, leaf).execution
    prior_artifacts = [prior["workspace_artifact"]] if prior else []
    _check_workspace_capture_exclusions(directory, run, leaf, prior_artifacts or workspace_artifacts, projection)
    for extra in (
        verify_spilled_upstream_grants(directory, spilled_upstream, verify=verify) if spilled_upstream else {},
        verify_workspace_artifact_grants(directory, workspace_artifacts, verify=verify),
        verify_workspace_artifact_grants(directory, prior_artifacts, verify=True),
    ):
        if extra:
            if external.keys() & extra.keys():
                raise ValueError("Spilled artifact URI collides with existing external artifact")
            external.update(extra)
    if task_mcp.remaining_external_slots(external) < 0:
        raise ValueError("Combined external artifacts exceed handle limit")
    view = (
        None
        if projection.strip_repo_view
        else _resolve_leaf_repo_view(directory, run, leaf, workspace_artifacts, verify=verify)
    )
    if isinstance(view, dict) and _projections.has_attachment_exclusions(run, projection):
        view_paths = _repo_view_rel_paths(view)
        check_run = _run_with_probed_ci_dirs(
            run,
            (view.get("repository"), (run.get("config") or {}).get("workspace_dir")),
            view_paths,
        )
        _projections.check_exposed_paths_for_leaf(
            check_run, leaf, view_paths, projection=projection, label="Repository view",
        )
    external.update(_packet_grants(directory, run, leaf, projection))
    return external or None, view


@dataclass(frozen=True)
class _EvidenceResolutionPlan:
    packet_meta: dict[str, Any] | None
    base_files: int
    has_excerpts: bool
    artifact_staging: Path | None
    paged: Callable[[dict], bool]
    total_bytes: int


def _preview_evidence_spill(
    raw_entries: list[dict[str, Any]],
    plan: _EvidenceResolutionPlan,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], ValueError | None, list[dict[str, Any]]]:
    summary_name = f"review-packet-{plan.packet_meta['packet_sha256'][:12]}-summary.md" if plan.packet_meta else None
    inline_raw: list[dict[str, Any]] = []
    spill_raw: list[dict[str, Any]] = []
    partition_error: ValueError | None = None
    if plan.artifact_staging is not None:
        try:
            inline_raw, spill_raw = _partition_evidence_entries(
                raw_entries, base_files=plan.base_files, summary_name=summary_name
            )
        except ValueError as error:
            partition_error = error
    probe_spilled = [
        {
            "name": item["name"],
            "handle": {},
            **({"source_paths": item["source_paths"]} if item.get("source_paths") else {}),
            **({"ambiguous_sources": item["ambiguous_sources"]} if item.get("ambiguous_sources") else {}),
        }
        for item in spill_raw
    ] or [{"handle": {}}]
    return inline_raw, spill_raw, partition_error, probe_spilled


def _validate_expanded_inline_evidence(
    expanded: list[dict[str, Any]],
    inline_ctx: dict[str, Any],
    plan: _EvidenceResolutionPlan,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if plan.paged(inline_ctx):
        _evidence.task_mcp_parts(expanded)
    else:
        _validate_inline_evidence(expanded, plan.total_bytes + sum(item["size"] for item in expanded))
    return expanded, []


def _resolve_evidence_snapshots(
    raw_entries: list[dict[str, Any]],
    context: dict[str, Any],
    plan: _EvidenceResolutionPlan,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    expanded = _expand_packet_diff_chunks(raw_entries, plan.packet_meta)
    inline_ctx = {**context, "evidence_files": expanded}
    if not _needs_evidence_spill(expanded, base_files=plan.base_files):
        return _validate_expanded_inline_evidence(expanded, inline_ctx, plan)
    inline_raw, spill_raw, partition_error, probe_spilled = _preview_evidence_spill(raw_entries, plan)
    can_spill = plan.artifact_staging is not None and plan.paged({**context, "spilled_evidence": probe_spilled})
    if not can_spill:
        if plan.base_files + len(expanded) > profiles.MAX_CONTEXT_FILES:
            label = (
                "Combined context_files, source_excerpts and --evidence-file"
                if plan.has_excerpts
                else "Combined context_files and --evidence-file"
            )
            raise ValueError(f"{label} exceed {profiles.MAX_CONTEXT_FILES} files")
        if sum(item["size"] for item in expanded) > MAX_EVIDENCE_FILE_BYTES:
            raise ValueError(f"Combined operator evidence exceeds {MAX_EVIDENCE_FILE_BYTES} byte limit")
        return _validate_expanded_inline_evidence(expanded, inline_ctx, plan)
    if partition_error is not None:
        raise partition_error
    if plan.artifact_staging is None:
        raise RuntimeError("Spilled evidence staging requires an artifact_staging directory")
    if inline_raw:
        if not plan.paged({**context, "spilled_evidence": probe_spilled, "evidence_files": inline_raw}):
            _validate_inline_evidence(inline_raw, plan.total_bytes + sum(item["size"] for item in inline_raw))
        _evidence.task_mcp_parts(inline_raw)
    spilled = [_register_spilled_evidence(item, plan.artifact_staging, idx) for idx, item in enumerate(spill_raw)]
    return inline_raw, spilled


def _snapshot_context_files(
    repo: Path, sources: list[str], remaining: int, artifact_staging: Path | None,
) -> tuple[list[dict[str, Any]], int]:
    snapshots: list[dict[str, Any]] = []
    used_total = 0
    for index, source in enumerate(sources):
        snapshot, size = _context_file(repo, source, remaining, artifact_staging, index)
        snapshots.append(snapshot)
        remaining -= size
        used_total += size
    return snapshots, used_total


def _snapshot_task_file(repo: Path, task_file: str | None) -> tuple[dict[str, Any] | None, int]:
    if not task_file:
        return None, 0
    rel, text, size = read_repo_text(task_file, repo, "inputs.task_file")
    snapshot: dict[str, Any] = {"source": rel, "text": text}
    if (canon_task := _repo_canonical_rel(repo / rel, repo)) is not None and canon_task != rel:
        snapshot["source_paths"] = [canon_task]
    return snapshot, size


def _apply_fs_sensitivity(
    context: dict[str, Any],
    repo: Path,
    inputs: dict[str, Any],
    evidence_files: tuple[Path, ...],
    *,
    workspace_dir: Path | None = None,
) -> None:
    root_ci, ci_dirs, unicode_norm = _detect_fs_sensitivity(
        repo, inputs, evidence_files, workspace_dir=workspace_dir,
    )
    if root_ci:
        context["case_insensitive_fs"] = True
    if ci_dirs:
        context["case_insensitive_dirs"] = ci_dirs
    if unicode_norm and not root_ci:
        context["unicode_normalization_insensitive"] = True


def snapshot_initial_context(
    config: dict[str, Any],
    project: dict[str, Any],
    *,
    options: StartOptions | None = None,
    artifact_staging: Path | None = None,
    paged_evidence: Callable[[dict], bool] | None = None,
) -> dict[str, Any]:
    repo = Path(str(project["repo"])).resolve(strict=True)
    inputs = config["inputs"]
    source_excerpt_specs: list[dict[str, Any]] = list(inputs.get("source_excerpts") or ())
    options = options or StartOptions()
    max_entry_bytes = MAX_SPILLED_EVIDENCE_BYTES if artifact_staging is not None else MAX_EVIDENCE_FILE_BYTES
    packet_entries, packet_meta = (
        _snapshot_review_packet(options.review_packet, staging=artifact_staging, max_entry_bytes=max_entry_bytes)
        if options.review_packet is not None
        else ([], None)
    )
    base_files = len(inputs["context_files"]) + len(source_excerpt_specs)
    explicit_files = base_files + len(options.evidence_files)
    if explicit_files > profiles.MAX_CONTEXT_FILES:
        label = (
            "Combined context_files, source_excerpts and --evidence-file"
            if source_excerpt_specs
            else "Combined context_files and --evidence-file"
        )
        raise ValueError(f"{label} exceed {profiles.MAX_CONTEXT_FILES} files")
    total_bytes = len((inputs["task_text"] or "").encode("utf-8"))
    task_file_snapshot, task_file_size = _snapshot_task_file(repo, inputs["task_file"])
    total_bytes += task_file_size
    excerpt_snapshots, total_bytes = _snapshot_source_excerpts(source_excerpt_specs, repo, total_bytes)
    if total_bytes > MAX_TOTAL_CONTEXT_BYTES:
        raise ValueError(f"Inline task and source context exceed {MAX_TOTAL_CONTEXT_BYTES} byte limit")
    raw_evidence = _collect_evidence_snapshots(
        packet_entries,
        options.evidence_files,
        max_file_bytes=max_entry_bytes,
        enforce_inline_total=artifact_staging is None,
        project_repo=repo,
    )
    evidence_bytes = sum(item["size"] for item in raw_evidence)
    remaining = MAX_TOTAL_CONTEXT_BYTES - total_bytes
    paged = paged_evidence or (lambda _: config["mode"] == "task-mcp")
    # Inline evidence takes priority over optional context files. Larger evidence needs a paged route.
    if evidence_bytes <= remaining and not paged({}):
        remaining -= evidence_bytes
    context_snapshots, context_bytes = _snapshot_context_files(repo, inputs["context_files"], remaining, artifact_staging)
    total_bytes += context_bytes
    context: dict[str, Any] = {
        "goal": config["goal"],
        "task_text": inputs["task_text"],
        "task_file": task_file_snapshot,
        "context_files": context_snapshots,
        "extra": inputs["extra"],
    }
    if "problem_brief" in inputs:
        context["problem_brief"] = dict(inputs["problem_brief"])
    if excerpt_snapshots:
        context["source_excerpts"] = excerpt_snapshots
    raw_ws = config.get("workspace_dir")
    ws_path = Path(raw_ws) if isinstance(raw_ws, str) and raw_ws else None
    _apply_fs_sensitivity(context, repo, inputs, options.evidence_files, workspace_dir=ws_path)
    if raw_evidence:
        plan = _EvidenceResolutionPlan(
            packet_meta=packet_meta,
            base_files=base_files,
            has_excerpts=bool(source_excerpt_specs),
            artifact_staging=artifact_staging,
            paged=paged,
            total_bytes=total_bytes,
        )
        inline_evidence, spilled = _resolve_evidence_snapshots(raw_evidence, context, plan)
        if inline_evidence:
            context["evidence_files"] = inline_evidence
        if spilled:
            context["spilled_evidence"] = spilled
    if packet_meta is not None:
        context["review_packet"] = packet_meta
    return context


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _is_evidence_digest_entry(entry: object) -> bool:
    if not isinstance(entry, dict) or set(entry) != {"name", "sha256", "bytes"}:
        return False
    name, size = entry["name"], entry["bytes"]
    return (
        isinstance(name, str) and "\x00" not in name and 0 < len(name.strip()) <= 256
        and _is_sha256(entry["sha256"])
        and type(size) is int and 0 <= size <= MAX_EVIDENCE_FILE_BYTES
    )


def _is_frozen_evidence_file(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    name, size, text = item.get("name"), item.get("size"), item.get("text")
    if (
        not isinstance(name, str) or "\x00" in name or not 0 < len(name.strip()) <= 256
        or type(size) is not int or not 0 < size <= MAX_EVIDENCE_FILE_BYTES
        or not isinstance(text, str) or not 0 < len(text) <= size or "\x00" in text
        or not _is_sha256(item.get("sha256"))
    ):
        return False
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return len(raw) == size and hashlib.sha256(raw).hexdigest() == item["sha256"]


def _is_spilled_evidence_entry(item: object, index: int) -> bool:
    if not isinstance(item, dict):
        return False
    name, size, handle = item.get("name"), item.get("size"), item.get("handle")
    locator = f"{index:04d}"
    return (
        isinstance(name, str) and "\x00" not in name and 0 < len(name.strip()) <= 256
        and item.get("uri") == f"evidence/{locator}"
        and type(size) is int and 0 < size <= MAX_SPILLED_EVIDENCE_BYTES
        and _is_sha256(item.get("sha256"))
        and isinstance(handle, dict)
        and handle.get("kind") == "ergora.artifact_handle"
        and handle.get("store") == "local_ro"
        and handle.get("locator") == locator
        and handle.get("sealed_readonly") is True
        and handle.get("provenance") == {"name": name}
        and handle.get("sha256") == item["sha256"]
        and handle.get("size_bytes") == size
        and _is_sha256(handle.get("block_table_sha256"))
    )


def _has_frozen_evidence_material(initial_context: dict, extra: dict) -> bool:
    files = initial_context.get("evidence_files")
    if (
        isinstance(files, list) and 1 <= len(files) <= MAX_EVIDENCE_FILES
        and all(_is_frozen_evidence_file(item) for item in files)
    ):
        return True
    spilled = initial_context.get("spilled_evidence")
    if (
        isinstance(spilled, list) and 1 <= len(spilled) <= MAX_SPILLED_EVIDENCE_FILES
        and all(_is_spilled_evidence_entry(item, idx) for idx, item in enumerate(spilled))
    ):
        return True
    digests = extra.get("evidence_digests")
    return (
        _is_sha256(extra.get("evidence_sha256"))
        and isinstance(digests, list) and 1 <= len(digests) <= MAX_EVIDENCE_FILES
        and all(_is_evidence_digest_entry(entry) for entry in digests)
    )


def evaluate_evidence_trust(initial_context: dict[str, Any]) -> dict[str, Any] | None:
    """Classify frozen material for a measured-adoption review."""
    extra = initial_context.get("extra")
    if not isinstance(extra, dict) or extra.get("review_stage") != REVIEW_STAGE_MEASURED_ADOPTION:
        return None
    report = {
        "review_stage": REVIEW_STAGE_MEASURED_ADOPTION,
        "verified_by_training_readback": False,
        "measured_adoption_eligible": False,
    }
    if not _has_frozen_evidence_material(initial_context, extra):
        return {
            **report,
            "tier": 1,
            "evidence_trust_level": EVIDENCE_TRUST_LEVEL_MISSING,
            "measured_adoption_status": MEASURED_ADOPTION_STATUS_MISSING,
            "reason": (
                "Missing frozen execution evidence material (--evidence-file or verified "
                "evidence_sha256 and evidence_digests)."
            ),
        }
    return {
        **report,
        "tier": 2,
        "evidence_trust_level": EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION,
        "measured_adoption_status": MEASURED_ADOPTION_STATUS_UNAVAILABLE,
        "reason": (
            "SHA-256 verifies submitted file integrity only; review may evaluate method and reported "
            "metrics under operator_attestation, while trusted measured-adoption acceptance is "
            "unavailable until verified training runner/quality readback and live acceptance "
            "authority are wired from the training owner."
        ),
    }


def evaluate_run_evidence_trust(run: dict[str, Any]) -> dict[str, Any] | None:
    """Recompute the gate and refuse a missing measured stage in the frozen context."""
    context = run.get("initial_context")
    trust = evaluate_evidence_trust(context if isinstance(context, dict) else {})
    if trust is not None:
        return trust
    config = run.get("config")
    inputs = config.get("inputs") if isinstance(config, dict) else None
    extra = inputs.get("extra") if isinstance(inputs, dict) else None
    admission = run.get("admission")
    declared_trust = admission.get("evidence_trust") if isinstance(admission, dict) else None
    if any(
        isinstance(item, dict) and item.get("review_stage") == REVIEW_STAGE_MEASURED_ADOPTION
        for item in (extra, declared_trust, run.get("acceptance_report"))
    ):
        raise ValueError("Frozen run inputs disagree on the measured-adoption review stage")
    return None


def _review_admission(report: dict, initial_context: dict) -> None:
    if packet := initial_context.get("review_packet"):
        report["security_surface_touched"] = preflight.security_surface_touched(packet["changed_paths"])
    if bundle := initial_context.get("preflight"):
        report["preflight_sha256"] = bundle["bundle_sha256"]
    if "review_scope" in initial_context["extra"]:
        report["review_scope"] = initial_context["extra"]["review_scope"]


def admission_report(
    config: dict[str, Any],
    initial_context: dict[str, Any],
    routes: list[dict[str, Any]],
    sections: AdmissionSections,
) -> dict[str, Any]:
    """Describe the selected routes, layout coverage, trust boundary, and frozen materials."""
    mode = config["mode"]
    task_snapshot = initial_context["task_file"]
    files = [item["source"] for item in initial_context["context_files"]]
    excerpts = initial_context.get("source_excerpts", [])
    evidence = initial_context.get("evidence_files", [])
    spilled = spilled_evidence(initial_context)
    diagnostics = list(sections.diagnostics)
    if (
        mode == "text-only"
        and sections.workspace_requested
        and task_snapshot is None
        and not files
        and not excerpts
        and not evidence
        and not spilled
    ):
        diagnostics.append({
            "code": "workspace_context_unavailable",
            "severity": "info",
            "message": "Text-only uses the frozen prompt. Add inputs.task_file, inputs.context_files, inputs.source_excerpts or --evidence-file for source evidence.",
        })
    context: dict[str, Any] = {
        "access": {
            "text-only": "frozen-prompt",
            "task-mcp": "frozen-resources",
        }[mode],
        "task_text_provided": bool(initial_context["task_text"]),
        "task_file": task_snapshot["source"] if task_snapshot else None,
        "context_files": files,
    }
    if excerpts:
        context["source_excerpts"] = [
            {key: item[key] for key in ("path", "source_commit", "file_sha256", "start_line", "end_line")}
            for item in excerpts
        ]
    if evidence:
        context["evidence_files"] = [{key: item[key] for key in ("name", "sha256", "size")} for item in evidence]
    if spilled:
        context["spilled_evidence"] = [{key: item[key] for key in ("name", "uri", "sha256", "size")} for item in spilled]
    if isinstance(initial_context.get("review_packet"), dict):
        context["review_packet"] = dict(initial_context["review_packet"])
        diagnostics.extend(context["review_packet"].get("diagnostics", ()))
    report: dict[str, Any] = {
        **sections.metadata,
        "mode": mode,
        "context": context,
        "routes": routes,
        "diagnostics": diagnostics,
    }
    _review_admission(report, initial_context)
    if sections.flow_map_requirements is not None:
        report["flow_map_requirements"] = sections.flow_map_requirements
    if sections.evidence_trust is not None:
        report["evidence_trust"] = sections.evidence_trust
    if sections.prompt_budgets is not None:
        report["prompt_budgets"] = sections.prompt_budgets
    return report


def frozen_review_requirement(leaf: dict[str, Any], instance: dict[str, Any], run_id: str) -> str:
    requirement = instance.get("review_requirement", "required")
    if leaf.get("review_requirement", requirement) != requirement:
        raise ValueError(
            f"Autopilot run {run_id} leaf {leaf['path']} review_requirement differs from frozen manifest instance"
        )
    return requirement


def require_unique_leaf_paths(leaves: list[dict[str, Any]], label: str) -> None:
    if len({str(leaf["path"]) for leaf in leaves}) != len(leaves):
        raise ValueError(f"{label} contains duplicate leaf paths")


def leaf_skill_bindings(checked: dict) -> dict[str, list[dict]]:
    def binding(item: dict) -> dict:
        record = {**item, "relative_path": "manifest/" + item["relative_path"]}
        if "selector" in item:
            record["source_kind"] = "bundled" if item["selector"] == item["skill_id"] else "project"
        return record

    return {
        path: [binding(item) for item in items]
        for path, items in checked["composition"].get("leaf_skills", {}).items()
    }


def verify_leaf_skill_bindings(checked: dict, run: dict) -> None:
    bindings = leaf_skill_bindings(checked)
    selection = {path: [item.get("selector", item["skill_id"]) for item in items] for path, items in bindings.items()}
    if bindings != run.get("admission", {}).get("leaf_skills", {}) or selection != run.get("config", {}).get("leaf_skills", {}):
        raise ValueError("Autopilot leaf_skills differ from the frozen manifest")


def validate_manifest_leaf_permissions(
    leaf: dict[str, Any], instance: dict[str, Any], run_id: str,
) -> tuple[dict[str, Any], bool]:
    """Validate leaf permissions and readonly_safe against the frozen manifest agent instance."""
    if "readonly_safe" in leaf and type(leaf["readonly_safe"]) is not bool:
        raise ValueError(f"Autopilot run {run_id} leaf {leaf['path']} readonly_safe must be a boolean")
    perms = instance.get("permissions") or {}
    if ("permissions" in leaf or "permissions" in instance) and leaf.get("permissions") != perms:
        raise ValueError(f"Autopilot run {run_id} leaf {leaf['path']} permissions differ from frozen manifest")
    frozen_readonly = not (perms.get("write") or perms.get("shell") or perms.get("network"))
    if not frozen_readonly and leaf.get("readonly_safe"):
        raise ValueError(f"Autopilot run {run_id} leaf {leaf['path']} readonly_safe differs from frozen manifest")
    effective_readonly = frozen_readonly and bool(leaf.get("readonly_safe", frozen_readonly))
    return perms, effective_readonly


def _bind_manifest_leaf(leaf: dict[str, Any], agents: dict[str, dict[str, Any]], run_id: str) -> dict[str, Any]:
    instance = agents.get(leaf["path"])
    if (
        instance is None
        or instance.get("role", "tool") != leaf["role"]
        or instance.get("capability") != leaf.get("capability")
        or instance.get("ref") != leaf.get("ref")
        or ("short_path" in leaf and leaf["short_path"] != leaf["path"].removeprefix("root/"))
    ):
        raise ValueError(f"Autopilot run {run_id} leaf {leaf['path']} differs from frozen manifest instance")
    if instance["kind"] == "agent":
        perms, effective_readonly = validate_manifest_leaf_permissions(leaf, instance, run_id)
        leaf = {**leaf, "readonly_safe": effective_readonly, "permissions": perms}
    if instance.get("role") == "reviewer":
        requirement = frozen_review_requirement(leaf, instance, run_id)
        leaf = {**leaf, "review_requirement": requirement}
    return leaf


def read_admitted_leaf_bindings(run_dir: Path, run: dict[str, Any]) -> dict[str, Any] | None:
    """Read and cryptographically verify immutable admitted leaf bindings if recorded at admission."""
    pins = run_dir / "leaf-bindings.json"
    admission = run.get("admission")
    digest = admission.get("leaf_bindings_sha256") if isinstance(admission, dict) else None
    if digest is None and not os.path.lexists(pins):
        return None  # Historical admissions created before immutable leaf-bindings.json.
    record = decode_record(read_raw(pins))
    if (
        not isinstance(record, dict)
        or canonical_sha256(record) != digest
        or record.get("run_id") != run["run_id"]
        or record.get("manifest_digest") != run["manifest_digest"]
        or not isinstance(record.get("leaves"), dict)
    ):
        raise ValueError("Autopilot leaf bindings differ from the original admission")
    return record["leaves"]


def _leaf_readonly_from_permissions(leaf: dict[str, Any]) -> bool:
    perms = leaf.get("permissions")
    if isinstance(perms, dict):
        return not (perms.get("write") or perms.get("shell") or perms.get("network"))
    return bool(leaf.get("readonly_safe", False))


def _is_admitted_membership_leaf(
    config: dict[str, Any],
    leaf: dict[str, Any],
    mode_paths: set[str],
    node_states: dict[str, Any],
) -> bool:
    if "capability" in leaf:
        return False
    path = leaf["path"]
    state = node_states.get(path)
    return (
        _leaf_readonly_from_permissions(leaf)
        or _workspace.workspace_authorized(config, leaf)
        or path in mode_paths
        or (isinstance(state, dict) and state.get("status") == "completed")
    )


def verify_admitted_agent_membership(
    run_dir: Path, run: dict[str, Any], leaves: list[dict[str, Any]], *, complete: bool = True,
) -> None:
    """Verify active agent leaves against the immutable admitted leaf-bindings set when recorded."""
    pins = read_admitted_leaf_bindings(run_dir, run)
    if pins is None:
        return
    raw_cfg = run.get("config")
    config: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
    overrides = (config.get("routing") or {}).get("node_overrides")
    mode_paths = (
        {path for path, fields in overrides.items() if isinstance(fields, dict) and "mode" in fields}
        if isinstance(overrides, dict)
        else set()
    )
    raw_states = run.get("node_states")
    node_states: dict[str, Any] = raw_states if isinstance(raw_states, dict) else {}
    agent_paths = {
        leaf["path"]
        for leaf in leaves
        if _is_admitted_membership_leaf(config, leaf, mode_paths, node_states)
    }
    expected = set(pins)
    if (complete and agent_paths != expected) or (not complete and not agent_paths <= expected):
        raise ValueError(
            f"Autopilot run {run['run_id']} leaves do not match the frozen manifest selection (admitted leaf bindings)"
        )


def bind_frozen_review_requirements(
    run_dir: Path, run: dict[str, Any], *, complete: bool = False,
) -> list[dict[str, Any]]:
    """Bind review requirements for this operation while preserving the original admitted leaves."""
    checked = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)
    if checked["digest"] != run["manifest_digest"] or checked["manifest"]["preview_sha256"] != run["preview_sha256"]:
        raise ValueError(f"Autopilot run {run['run_id']} frozen manifest digest mismatch on disk")
    if findings.engineering(checked["manifest"].get("root")) != findings.engineering(run.get("workflow")):
        raise ValueError("Review contract differs from frozen manifest")
    verify_leaf_skill_bindings(checked, run)
    instances = [instance for instance in checked["composition"]["instances"] if instance["kind"] in {"agent", "tool"}]
    leaves = run["leaves"]
    require_unique_leaf_paths(instances, "Frozen Autopilot manifest")
    require_unique_leaf_paths(leaves, "Stored Autopilot run")
    agents = {instance["path"]: instance for instance in instances}
    bound_leaves = [_bind_manifest_leaf(leaf, agents, run["run_id"]) for leaf in leaves]
    manifest_reviewers = {path for path, instance in agents.items() if instance.get("role") == "reviewer"}
    bound_reviewers = {leaf["path"] for leaf in bound_leaves if leaf["role"] == "reviewer"}
    if bound_reviewers != manifest_reviewers:
        raise ValueError(f"Autopilot run {run['run_id']} reviewer leaves differ from frozen manifest reviewers")
    if complete:
        missing = agents.keys() - {leaf["path"] for leaf in leaves}
        if missing:
            allowed = (specialist_selection.historical_selection(run, agents, checked["manifest"]["root"]).skipped_paths
                       if run["config"].get("specialist_groups") else set())
            if missing != allowed:
                raise ValueError(f"Autopilot run {run['run_id']} completed leaves do not match the frozen manifest selection")
        verify_admitted_agent_membership(run_dir, run, bound_leaves, complete=True)
    _projections.validate_manifest_projections(
        {**run, "leaves": bound_leaves}, checked["composition"], checked["manifest"].get("root"),
    )
    return bound_leaves


def initial_node_states(leaves: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        leaf["path"]: {
            "status": "pending",
            "attempts": 0,
            "last_run_id": None,
            "last_input_digest": None,
            "summary": None,
            "response_excerpt": None,
            "verdict": None,
            "output_sha256": None,
            "timeout_reason": None,
            "elapsed_seconds": None,
            "completed_round": 0,
            "before_approved_round": 0,
            "after_approved_round": 0,
        }
        for leaf in leaves
    }


def reset_node_outcome(nstate: dict[str, Any]) -> None:
    nstate["status"] = "pending"
    nstate["last_run_id"] = None
    nstate["last_input_digest"] = None
    nstate["summary"] = None
    nstate["response_excerpt"] = None
    nstate["verdict"] = None
    nstate["output_sha256"] = None
    nstate["timeout_reason"] = None
    nstate["elapsed_seconds"] = None
    nstate["completed_round"] = 0
    nstate.pop("prompt_bytes", None)
    nstate.pop("last_task_sha256", None)
    nstate.pop("grant_sha256", None)
    nstate.pop("flow_map_block", None)
    nstate.pop("workspace_receipt", None)
    nstate.pop("workspace_artifact", None)
    nstate.pop("last_input_dir", None)
    nstate.pop("last_round_start_head", None)
    nstate.pop("retry_context", None)
    nstate.pop("retry_origin", None)
    nstate.pop("dispatch_budget", None)
    nstate.pop("campaign_time", None)
    nstate.pop("failure_kind", None)
    nstate.pop("failure_diagnostic", None)


def active_in_flight_list(run: dict[str, Any]) -> list[dict[str, Any]]:
    leaves = run.get("in_flight_leaves")
    if isinstance(leaves, list) and leaves:
        return [dict(item) for item in leaves if isinstance(item, dict)]
    single = run.get("in_flight")
    if isinstance(single, dict):
        return [dict(single)]
    return []


def set_in_flight_leaves(run: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    clean = [dict(item) for item in entries]
    run["in_flight_leaves"] = clean
    run["in_flight"] = clean[0] if clean else None


def verify_completed_workspace_leaf(
    run_dir: Path, run: dict[str, Any], leaf: dict[str, Any], *, require_if_authorized: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Verify sealed workspace capture and receipt on disk match run state."""
    node = run["node_states"][leaf["path"]]
    receipt = node.get("workspace_receipt")
    artifact = node.get("workspace_artifact")
    authorized = _workspace.workspace_authorized(run["config"], leaf)
    if not authorized and receipt is None and artifact is None:
        return None
    if not require_if_authorized and receipt is None and artifact is None:
        return None
    if not isinstance(receipt, dict) or not isinstance(artifact, dict) or not isinstance(artifact.get("sha256"), str):
        raise ValueError(f"Cannot verify completed workspace leaf {leaf['path']}: missing verified workspace capture")
    loaded_receipt, loaded_artifact = _workspace.load_verified_round_capture(
        run_dir,
        instance=leaf["path"],
        agent_run_id=str(node.get("last_run_id") or ""),
        expected_round=node.get("completed_round"),
        expected_workspace_dir=run["config"].get("workspace_dir"),
        expected_start_head=receipt.get("round_start_head", _workspace._UNSET),
        expected_artifact_sha256=artifact["sha256"],
    )
    if (
        canonical_json_bytes(loaded_receipt) != canonical_json_bytes(receipt)
        or canonical_json_bytes(loaded_artifact) != canonical_json_bytes(artifact)
    ):
        raise ValueError(f"Cannot verify completed workspace leaf {leaf['path']}: sealed capture differs from run state")
    if loaded_receipt.get("workspace_repo_view") is not None:
        verify_workspace_repo_ref(
            run_dir, loaded_receipt, loaded_receipt.get("round_end_head"), verify=True,
        )
    return loaded_receipt, loaded_artifact


def _pins_acceptance_witness(run_dir: Path, run: dict[str, Any]) -> tuple[bool, bool, str | None]:
    """Return (present, has_digest, digest) from leaf-bindings.json."""
    pins = run_dir / "leaf-bindings.json"
    if not os.path.lexists(pins):
        return False, False, None
    record = decode_record(read_raw(pins))
    if (
        not isinstance(record, dict)
        or record.get("run_id") != run.get("run_id")
        or record.get("manifest_digest") != run.get("manifest_digest")
    ):
        raise ValueError("Immutable leaf-bindings.json does not match run identity")
    if "acceptance_command_record_sha256" not in record:
        return True, False, None
    digest = record.get("acceptance_command_record_sha256")
    if not isinstance(digest, str) or not digest:
        raise ValueError("Immutable leaf-bindings.json has malformed acceptance_command_record_sha256")
    return True, True, digest


def _event_acceptance_witness(run_dir: Path) -> tuple[bool, bool, str | None]:
    """Return (present, has_digest, digest) from run_started in events.jsonl."""
    for event in _events._iter_events(_events._events_path(run_dir)):
        if event.get("run_id", run_dir.name) != run_dir.name:
            continue
        if event.get("event") == "run_started":
            details = event.get("details")
            if isinstance(details, dict) and "acceptance_command_record_sha256" in details:
                digest = details.get("acceptance_command_record_sha256")
                if not isinstance(digest, str) or not digest:
                    raise ValueError("run_started event has malformed acceptance_command_record_sha256")
                return True, True, digest
            return True, False, None
    return False, False, None


def _opening_acceptance_record_digest(run_dir: Path, run: dict[str, Any]) -> tuple[bool, str | None]:
    """Read and cross-check both independent opening witnesses (leaf-bindings.json and run_started)."""
    pins_present, pins_has, pins_digest = _pins_acceptance_witness(run_dir, run)
    ev_present, ev_has, ev_digest = _event_acceptance_witness(run_dir)
    if pins_has or ev_has:
        if not (pins_present and ev_present and pins_has and ev_has and pins_digest == ev_digest):
            raise ValueError("Immutable opening witnesses are incomplete or disagree on acceptance_command_record_sha256")
        return True, pins_digest
    return False, None


def _verify_acceptance_command_record(
    record: Any,
    run: dict[str, Any],
    admission_map: dict[str, Any],
    opening: tuple[bool, str | None],
) -> dict[str, Any] | None:
    cfg = run.get("config", {})
    ws_dir, configured = cfg.get("workspace_dir"), cfg.get("acceptance_command")
    opening_bound, opening_digest = opening
    if not opening_bound or not opening_digest:
        raise ValueError("acceptance_command record lacks immutable opening witness binding")
    if (
        not isinstance(record, dict)
        or record.get("schema_version") != 1
        or record.get("run_id") != run.get("run_id")
        or record.get("manifest_digest") != run.get("manifest_digest")
        or record.get("workspace_dir") != ws_dir
    ):
        raise ValueError("Frozen acceptance-command admission record does not match run identity")
    record_sha = canonical_sha256(record)
    if admission_map.get("acceptance_command_record_sha256") != record_sha:
        raise ValueError("Frozen acceptance-command admission digest mismatch")
    if opening_digest != record_sha:
        raise ValueError("Frozen acceptance-command record differs from immutable opening binding")
    if record.get("slice_policy") != admission_map.get("slice_policy"):
        raise ValueError("Slice policy differs from frozen admission")
    admitted = record.get("acceptance_command")
    if admitted is not None and not isinstance(admitted, dict):
        raise ValueError("Frozen acceptance-command admission record is malformed")
    if configured != admitted or admission_map.get("acceptance_command") != admitted:
        raise ValueError("Configured acceptance_command differs from frozen admission")
    if admitted is not None:
        if admission_map.get("acceptance_command_sha256") != canonical_sha256(admitted):
            raise ValueError("acceptance_command digest differs from frozen admission")
        return dict(admitted)
    if "acceptance_command_sha256" in admission_map:
        raise ValueError("Unexpected acceptance_command_sha256 when no acceptance_command was admitted")
    return None


def load_admitted_acceptance_command(run_dir: Path, run: dict[str, Any]) -> dict[str, Any] | None:
    """Read and enforce the immutable acceptance-command admission record against independent opening evidence."""
    admission = run.get("admission")
    admission_map = admission if isinstance(admission, dict) else {}
    configured = run.get("config", {}).get("acceptance_command")
    opening = _opening_acceptance_record_digest(run_dir, run)
    path = run_dir / "acceptance-command.json"
    has_any_claim = (
        configured is not None
        or admission_map.get("acceptance_command") is not None
        or "acceptance_command_sha256" in admission_map
        or "acceptance_command_record_sha256" in admission_map
    )
    if not opening[0]:
        if os.path.lexists(path) or has_any_claim:
            raise ValueError("acceptance_command requires immutable opening witness binding")
        return None
    if not os.path.lexists(path):
        raise ValueError("Frozen acceptance-command admission record is missing")
    record = decode_record(read_regular_bytes(path, max_bytes=65_536, reject_symlink_ancestors=True))
    return _verify_acceptance_command_record(record, run, admission_map, opening)


def _producer_acceptance_passed(
    receipt: dict[str, Any], expected_acc: dict[str, Any], label: str,
) -> bool:
    acc = receipt.get("acceptance_check")
    end_head = receipt.get("round_end_head")
    if (
        not isinstance(acc, dict)
        or acc.get("argv") != expected_acc["argv"]
        or acc.get("isolation") != expected_acc["isolation"]
        or acc.get("timeout_seconds") != expected_acc["timeout_seconds"]
        or bool(acc.get("expose_output", False)) != bool(expected_acc.get("expose_output", False))
        or acc.get("head") != end_head
    ):
        raise ValueError(f"{label} lacks matching sealed acceptance_command receipt")
    if acc.get("needs_reconciliation"):
        raise ValueError(f"{label} has unresolved acceptance_command cleanup reconciliation")
    return (
        acc.get("executed") is True
        and acc.get("sandboxed") is True
        and acc.get("passed") is True
        and acc.get("exit_code") == 0
        and acc.get("timed_out") is False
        and acc.get("mutated_workspace") is False
        and isinstance(end_head, str)
        and bool(end_head)
        and acc.get("post_head") == end_head
    )


def verify_completed_acceptance_command(
    run_dir: Path,
    run: dict[str, Any],
    *,
    leaves: list[dict[str, Any]] | None = None,
    safe_run_id: str | None = None,
) -> bool:
    """Verify admitted acceptance_command and recompute verdict from manifest-bound workspace producers."""
    label_id = safe_run_id or str(run.get("run_id") or run_dir.name)
    if _workspace.has_pending_acceptance_artifacts(run_dir):
        raise ValueError(f"Autopilot run {label_id} has unreconciled acceptance_command artifacts")
    expected_acc = load_admitted_acceptance_command(run_dir, run)
    if expected_acc is None:
        if (run.get("admission", {}).get("slice_policy") or {}).get("caps"):
            for leaf in leaves or run["leaves"]:
                if _workspace.workspace_authorized(run["config"], leaf):
                    verify_completed_workspace_leaf(run_dir, run, leaf)
        return True
    report = run.get("acceptance_report")
    acc_report = report.get("acceptance_command") if isinstance(report, dict) else None
    if (
        not isinstance(acc_report, dict)
        or acc_report.get("argv") != expected_acc["argv"]
        or acc_report.get("isolation") != expected_acc["isolation"]
        or acc_report.get("timeout_seconds") != expected_acc["timeout_seconds"]
        or bool(acc_report.get("integrity_errors"))
    ):
        raise ValueError(
            f"Autopilot run {label_id} lacks verified host acceptance_command evidence matching frozen admission"
        )
    bound_leaves = leaves if leaves is not None else bind_frozen_review_requirements(run_dir, run, complete=True)
    cfg = run.get("config") or {}
    producers = [leaf for leaf in bound_leaves if _workspace.workspace_authorized(cfg, leaf)]
    if not producers:
        raise ValueError(f"Autopilot run {label_id} has acceptance_command without any workspace producer leaf")
    all_passed = True
    for leaf in producers:
        verified = verify_completed_workspace_leaf(run_dir, run, leaf)
        receipt = verified[0] if verified is not None else None
        if not isinstance(receipt, dict):
            raise ValueError(f"Autopilot run {label_id} producer {leaf['path']} lacks sealed capture")
        producer_passed = _producer_acceptance_passed(
            receipt, expected_acc, f"Autopilot run {label_id} producer {leaf['path']}",
        )
        all_passed = all_passed and producer_passed
    if acc_report.get("passed") is not all_passed:
        raise ValueError(
            f"Autopilot run {label_id} acceptance_command report verdict disagrees with sealed producer captures"
        )
    return all_passed


def _historical_review_report_rows(leaves: list[dict[str, Any]], rows: Any) -> bool:
    return (
        isinstance(rows, list)
        and all(isinstance(row, dict) and "review_requirement" not in row for row in rows)
        and all("review_requirement" not in leaf for leaf in leaves if leaf.get("role") == "reviewer")
    )


def verify_report_reviewer_verdicts(
    label_id: str,
    report: dict[str, Any],
    leaf_specs: dict[str, dict[str, Any]],
    verified_receipts: list[dict[str, Any]],
    *,
    leaves: list[dict[str, Any]] | None = None,
) -> tuple[tuple[dict[str, Any], ...], bool]:
    """Recompute and verify reviewer verdicts and all_reviews_approved against reopened leaf receipts."""
    manifest_reviewers = {path for path, inst in leaf_specs.items() if inst.get("role") == "reviewer"}
    reviewer_receipts = [receipt for receipt in verified_receipts if receipt.get("role") == "reviewer"]
    if manifest_reviewers and not reviewer_receipts:
        raise ValueError(f"Autopilot run {label_id} has zero verified reviewer receipts for frozen manifest")
    if {receipt["node"] for receipt in reviewer_receipts} != manifest_reviewers:
        raise ValueError(f"Autopilot run {label_id} verified reviewer receipts do not match frozen manifest reviewers")
    expected_reviews = tuple(findings.review_row(item, leaf_specs[item["node"]]) for item in reviewer_receipts)
    recorded_reviews = report.get("review_verdicts")
    expected_report_rows = list(expected_reviews)
    if _historical_review_report_rows(leaves or [], recorded_reviews):
        expected_report_rows = [{"node": row["node"], "verdict": row["verdict"]} for row in expected_reviews]
    expected_all_approved = findings.approved(expected_report_rows) and not any(item.get("review_contract_gap") for item in expected_reviews)
    recorded_all_approved = report.get("all_reviews_approved")
    if type(recorded_all_approved) is not bool or (expected_reviews and recorded_all_approved is not expected_all_approved):
        raise ValueError(
            f"Autopilot run {label_id} acceptance_report.all_reviews_approved contradicts verified leaf verdicts"
        )
    if recorded_reviews != expected_report_rows:
        raise ValueError(
            f"Autopilot run {label_id} acceptance_report.review_verdicts contradicts verified leaf verdicts"
        )
    if any(row.get("review_contract_gap") for row in expected_reviews):
        raise ValueError("Incomplete or contradictory engineering review response")
    return expected_reviews, expected_all_approved


def _has_human_final_approval(run: dict[str, Any], *, require_waiver: bool = False) -> bool:
    run_round = run.get("round")
    if type(run_round) is not int or run_round < 1:
        return False
    decisions = run.get("decision_history")
    return isinstance(decisions, list) and any(
        isinstance(item, dict)
        and item.get("action") == "approve"
        and item.get("node") == profiles.FINAL_ACCEPT_GATE
        and item.get("phase") == "after"
        and type(item.get("round")) is int
        and item["round"] == run_round
        and (not require_waiver or (isinstance(item.get("slice_budget_waiver"), str) and item["slice_budget_waiver"].strip()))
        for item in decisions
    )


def is_readonly_reviewless_auto_eligible(
    run: dict[str, Any],
    report: dict[str, Any],
    *,
    leaves: list[dict[str, Any]],
) -> bool:
    """Shared predicate for reviewless read-only auto-acceptance (observer, handoff, checkpoint parity)."""
    has_reviewers = any(leaf.get("role") == "reviewer" for leaf in leaves)
    return (
        not has_reviewers
        and bool(leaves)
        and report.get("evidence_trust") is None
        and "benchmark" not in (run.get("config") or {}).get("loop", {})
        and all("capability" not in leaf and bool(leaf.get("readonly_safe")) for leaf in leaves)
    )


def _verify_completed_final_decision_core(
    run_dir: Path,
    run: dict[str, Any],
    leaves: list[dict[str, Any]],
    verified_receipts: list[dict[str, Any]],
    options: tuple[dict[str, dict[str, Any]] | None, bool],
) -> tuple[str, tuple[dict[str, Any], ...], bool]:
    leaf_specs, allow_reviewless_readonly_auto = options
    label_id = str(run.get("run_id") or run_dir.name)
    run_round = run.get("round")
    report = run.get("acceptance_report")
    if not isinstance(report, dict) or type(report.get("schema_version")) is not int or report["schema_version"] != 1:
        raise ValueError(f"Autopilot run {label_id} has missing or invalid acceptance_report")
    if (
        report.get("run_id") != label_id
        or report.get("project") != run.get("project")
        or report.get("manifest_digest") != run.get("manifest_digest")
        or type(report.get("round")) is not int
        or report["round"] != run_round
    ):
        raise ValueError(f"Autopilot run {label_id} acceptance_report does not match run identity")
    if "verdict" in report and report["verdict"] != "accepted":
        raise ValueError(
            f"Autopilot run {label_id} acceptance_report verdict is {report['verdict']!r}; expected 'accepted'"
        )
    specs = leaf_specs if leaf_specs is not None else {str(leaf["path"]): leaf for leaf in leaves}
    raw_run_leaves = run.get("leaves")
    historical_leaves = raw_run_leaves if isinstance(raw_run_leaves, list) else leaves
    expected_reviews, expected_all_approved = verify_report_reviewer_verdicts(
        label_id, report, specs, verified_receipts, leaves=historical_leaves,
    )
    _provenance.verify_report_review_provenance(run_dir, run, report, verified_receipts)
    acc_passed = verify_completed_acceptance_command(run_dir, run, leaves=leaves, safe_run_id=label_id)
    if slice_metrics.budget_exceeded(run) and not _has_human_final_approval(run, require_waiver=True):
        raise ValueError("Binding slice budget requires audited final waiver")
    human_accepted = _has_human_final_approval(run)
    checkpoints = run.get("checkpoints")
    final_gate = checkpoints.get(profiles.FINAL_ACCEPT_GATE) if isinstance(checkpoints, dict) else None
    final_mode = final_gate.get("mode") if isinstance(final_gate, dict) else None
    readonly_reviewless_auto = (
        allow_reviewless_readonly_auto
        and not expected_reviews
        and is_readonly_reviewless_auto_eligible(run, report, leaves=leaves)
    )
    auto_accepted = (
        final_mode == "auto"
        and acc_passed
        and (
            (report.get("all_reviews_approved") is True and expected_all_approved)
            or readonly_reviewless_auto
        )
    )
    if not (human_accepted or auto_accepted):
        raise ValueError(
            f"Autopilot run {label_id} lacks verified final acceptance approval or independent reviewer approval"
        )
    return ("human_final_accept" if human_accepted else "auto_accept"), expected_reviews, acc_passed


def verify_completed_final_decision(
    run_dir: Path,
    run: dict[str, Any],
    *,
    leaves: list[dict[str, Any]],
    verified_receipts: list[dict[str, Any]],
    leaf_specs: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, tuple[dict[str, Any], ...], bool]:
    """Final-decision validator for execution handoff (requires human final acceptance or independent review)."""
    return _verify_completed_final_decision_core(run_dir, run, leaves, verified_receipts, (leaf_specs, False))


def verify_completed_observer_decision(
    run_dir: Path,
    run: dict[str, Any],
    *,
    leaves: list[dict[str, Any]],
    verified_receipts: list[dict[str, Any]],
) -> tuple[str, tuple[dict[str, Any], ...], bool]:
    """Final-decision validator for read-only observation (also accepts validly auto-completed 0-reviewer read-only runs)."""
    return _verify_completed_final_decision_core(run_dir, run, leaves, verified_receipts, (None, True))
