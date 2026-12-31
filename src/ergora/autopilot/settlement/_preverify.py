"""Detect changes between independent receipt verification and locked settlement."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ergora.agents.attempts import run_records
from ergora.autopilot.attempts import _completion, _receipts
from ergora.autopilot.inputs import _provenance, _receipt_inputs
from ergora.autopilot.policy._types import ExecContext
from ergora.autopilot.state import _counterfactual, _events, _store
from ergora.autopilot.workspace.execution import recovery as ws_recovery
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.definitions.graph_contracts import ancestors_map, resolve_host_check_writers
from ergora.evidence import agent_sources
from ergora.storage.assets import canonical_sha256


class PreverifyStaleError(RuntimeError):
    """Raised under the coordinator lock when unlocked preverification no longer matches current artifact generations."""


def _file_generation(path: Path) -> list[int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink]


def _hash_dir_children(
    root: Path, cur: Path, hasher: Any, stack: list[Path],
) -> bool:
    try:
        with os.scandir(cur) as entries:
            children = sorted(entries, key=lambda item: item.name)
    except OSError:
        return False
    for entry in children:
        child = Path(entry.path)
        gen = _file_generation(child)
        if gen is None:
            return False
        rel = child.relative_to(root).as_posix()
        hasher.update(f"{rel}:{gen}\n".encode("utf-8", errors="surrogateescape"))
        if stat.S_ISDIR(gen[2]):
            stack.append(child)
    return True


def _tree_generations(root: Path, *, max_entries: int = 4096) -> str | None:
    """Streaming metadata-only lstat digest beneath a frozen directory (O(depth) memory, no entry-count fallback).

    Returns ``"absent"`` when ``root`` does not exist, a deterministic SHA-256 hex digest over
    sorted relative entries and full lstat tuples (including ``st_mode`` and ``st_ctime_ns``),
    or ``None`` only when ``root`` is a symlink or genuinely unreadable.
    """
    _ = max_entries
    if not os.path.lexists(root):
        return "absent"
    root_gen = _file_generation(root)
    if root_gen is None or stat.S_ISLNK(root_gen[2]):
        return None
    hasher = hashlib.sha256()
    hasher.update(f".:{root_gen}\n".encode())
    if not stat.S_ISDIR(root_gen[2]):
        return hasher.hexdigest()
    stack = [root]
    while stack:
        if not _hash_dir_children(root, stack.pop(), hasher, stack):
            return None
    return hasher.hexdigest()


def _repo_view_generation(run_dir: Path, rv: Any) -> tuple[bool, dict[str, Any] | None]:
    if not isinstance(rv, dict):
        return True, None
    commit = rv.get("commit")
    if not isinstance(commit, str) or not commit:
        return True, None
    repo_root = run_dir / "artifacts" / "workspace-repo"
    tree_gens = _tree_generations(repo_root / commit)
    if tree_gens is None:
        return False, None
    return True, {
        "commit": commit,
        "sha256": rv.get("sha256"),
        "meta_gen": _file_generation(repo_root / f"{commit}.json"),
        "tree_gens": tree_gens,
    }


def _block_table_generation(run_dir: Path, ws_artifact: Any) -> list[int] | None:
    if not isinstance(ws_artifact, dict):
        return None
    handle = ws_artifact.get("handle")
    blocks_dir = run_dir / "artifacts" / "blocks"
    if isinstance(handle, dict):
        handle_sha = handle.get("sha256")
        if isinstance(handle_sha, str) and handle_sha:
            return _file_generation(blocks_dir / f"{handle_sha}.blocks")
        table_ref = handle.get("block_table")
        if isinstance(table_ref, str) and table_ref:
            return _file_generation(blocks_dir / Path(table_ref).name)
    sha = ws_artifact.get("sha256")
    if isinstance(sha, str) and sha:
        return _file_generation(blocks_dir / f"{sha}.blocks")
    return None


def _workspace_capture_state_key(run_dir: Path, run: dict[str, Any], leaf: dict[str, Any]) -> str | None:
    node = run["node_states"].get(leaf["path"], {})
    agent_run_id = node.get("last_run_id")
    ws_root = run_dir / "artifacts" / "workspace"
    receipt_gen = _file_generation(ws_root / f"ws-{agent_run_id}.receipt.json") if isinstance(agent_run_id, str) and agent_run_id else None
    artifact_gen = _file_generation(ws_root / f"ws-{agent_run_id}.md") if isinstance(agent_run_id, str) and agent_run_id else None
    ws_receipt = node.get("workspace_receipt")
    ws_artifact = node.get("workspace_artifact")
    rv = ws_receipt.get("workspace_repo_view") if isinstance(ws_receipt, dict) else None
    rv_ok, rv_gen = _repo_view_generation(run_dir, rv)
    if not rv_ok:
        return None
    return canonical_sha256({
        "last_run_id": agent_run_id,
        "completed_round": node.get("completed_round"),
        "workspace_receipt": ws_receipt,
        "workspace_artifact": ws_artifact,
        "workspace_dir": run["config"].get("workspace_dir"),
        "receipt_gen": receipt_gen,
        "artifact_gen": artifact_gen,
        "block_table_gen": _block_table_generation(run_dir, ws_artifact),
        "repo_view_gen": rv_gen,
        "acceptance_record_gen": _file_generation(run_dir / "acceptance-command.json"),
    })



def _require_clean_subject(workspace: Path, run: dict, subject: dict) -> None:
    ws_identity.verify_workspace_identity(workspace, run["initial_context"]["workspace_identity"])
    ok, changes, _ = ws_identity._porcelain_status_lines(workspace, deadline=None, stop_requested=None)
    if not ok or changes or ws_identity.git_head(workspace) != subject["head"]:
        raise ValueError("Current workspace differs from the clean writer HEAD")


def prepare_counterfactual(ctx: ExecContext, run: dict, reviewer: dict, reserve: _counterfactual.Reserve) -> dict | None:
    """Outside the coordinator lock, authenticate the detached writer and execute or reopen its one check."""
    writer = resolve_host_check_writers(run["leaves"])[reviewer["path"]]
    verified = _completion.verify_completed_workspace_leaf(ctx.run_dir, run, writer)
    command = _completion.load_admitted_acceptance_command(ctx.run_dir, run)
    subject = _counterfactual.scope(run, writer, command)
    current = _counterfactual.latest(run.get("host_check_receipts", []), subject)
    if current and current.get("status") == "failed":
        raise _counterfactual.CheckFailed("Counterfactual failed for this writer attempt")
    workspace = Path(run["config"]["workspace_dir"])

    def stopped():
        return _store.stop_flag_present(ctx.run_dir)

    with ws_identity.workspace_lock(workspace):
        _require_clean_subject(workspace, run, subject)
        if current is not None:
            _counterfactual.require_current(ctx.run_dir, subject, [current])
            return None
        if _counterfactual.has_seal(ctx.run_dir, subject):
            return _counterfactual.replay(ctx.run_dir, subject)
        if (ctx.leaf_runner is None and _receipt_inputs.requires_candidate_repo_view(run, reviewer)
                and (not verified or not isinstance(verified[0].get("workspace_repo_view"), dict))):
            raise ValueError("Counterfactual reviewer lacks the original candidate repository view")
        plan = ctx.counterfactual_provider(dict(subject)) if ctx.counterfactual_provider and not stopped() else None
        if plan is None:
            raise ValueError("No matching independent counterfactual comparison is available")
        try:
            receipt = _counterfactual.evaluate(ctx.state, ctx.run_dir, subject, plan, stop_requested=stopped, reserve=reserve)
        except BaseException as exc:
            close = getattr(plan, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as cleanup_err:
                    exc.add_note(f"Failed to clean up counterfactual staging directory: {cleanup_err}")
            raise
        else:
            close = getattr(plan, "close", None)
            if callable(close):
                close()
        _require_clean_subject(workspace, run, subject)
        return receipt


def _prepared_input_generations(runs_dir: Path, agent_run_id: str, input_dir_raw: Any) -> dict[str, Any] | None:
    dot_input = _tree_generations(runs_dir / f"{agent_run_id}.input", max_entries=1024)
    if dot_input is None:
        return None
    gens: dict[str, Any] = {"dot_input": dot_input}
    if isinstance(input_dir_raw, str) and input_dir_raw:
        rec = _tree_generations(Path(input_dir_raw), max_entries=1024)
        if rec is None:
            return None
        gens["recorded_input"] = rec
    return gens


def _native_agent_row_generation(ctx: ExecContext, project: Any, agent_run_id: str) -> str | None:
    if not isinstance(project, str) or not project:
        return None
    row = agent_sources.find_run(ctx.state, project, agent_run_id)
    return canonical_sha256(row) if row is not None else None


def _tool_leaf_evidence_generations(ctx: ExecContext, node: dict[str, Any], agent_run_id: str) -> dict[str, Any] | None:
    tool_attempt = node.get("tool_attempt")
    tool_input_dir = tool_attempt.get("input_dir") if isinstance(tool_attempt, dict) else None
    tool_input_tree = _tree_generations(Path(tool_input_dir)) if isinstance(tool_input_dir, str) and tool_input_dir else None
    if isinstance(tool_input_dir, str) and tool_input_dir and tool_input_tree is None:
        return None
    op_id = str(tool_attempt.get("agent_run_id") or agent_run_id) if isinstance(tool_attempt, dict) else agent_run_id
    job_tree = _tree_generations(ctx.state.root / "graph-jobs" / op_id) if op_id else "absent"
    if job_tree is None:
        return None
    return {
        "tool_grant_gen": _file_generation(ctx.run_dir / "tool-grant.json"),
        "tool_attempt": tool_attempt,
        "tool_input_tree": tool_input_tree,
        "graph_job_tree": job_tree,
    }


def _native_receipt_generations(ctx: ExecContext, project, attempt: str, input_dir=None) -> dict | None:
    paths = run_records.attempt_artifact_paths(ctx.state, attempt)
    runs_dir = ctx.state.root / "runs"
    inputs = _prepared_input_generations(runs_dir, attempt, input_dir)
    protocol = _tree_generations(runs_dir / f"{attempt}.protocol")
    if inputs is None or protocol is None:
        return None
    files = ("meta.json", "result.json", "output.md", "stage-timing.json", "stdout.txt")
    return {
        "native_row": _native_agent_row_generation(ctx, project, attempt),
        "native_artifacts": {p.name: _file_generation(p) for p in paths},
        "run_files": {name: _file_generation(runs_dir / attempt / name) for name in files},
        "protocol_tree": protocol,
        "input_gens": inputs,
    }


def round_state_key(ctx: ExecContext, run: dict) -> tuple[int, str | None]:
    """Fence journal replay against changes to the run and its discarded native reviews."""
    if not _receipts.has_review_retry(run):
        return run["fencing_epoch"], None
    discarded = {}
    for _, _, name, details in _provenance.committed_decision_events(run):
        if name != _provenance.REVIEW_RETRY_EVENT:
            continue
        for attempt in details["previous_attempts"].values():
            generation = _native_receipt_generations(ctx, run["project"], attempt)
            if generation is None:
                raise ValueError(f"Cannot verify discarded review artifacts for {attempt}")
            discarded[attempt] = generation
    return run["fencing_epoch"], canonical_sha256([_events.generation(ctx.run_dir), run["decision_history"], discarded])


def _leaf_receipt_state_key(ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any]) -> str | None:
    node = run["node_states"].get(leaf["path"], {})
    agent_run_id = node.get("last_run_id")
    dep_ws: dict[str, str] = {}
    for dep in ancestors_map(run.get("leaves", [leaf]))[leaf["path"]]:
        if isinstance(run["node_states"].get(dep), dict) and run["node_states"][dep].get("workspace_artifact") is not None:
            dep_key = _workspace_capture_state_key(ctx.run_dir, run, {"path": dep})
            if dep_key is None:
                return None
            dep_ws[dep] = dep_key
    if "capability" in leaf:
        tool_gens = _tool_leaf_evidence_generations(ctx, node, str(agent_run_id or ""))
        if tool_gens is None:
            return None
        return canonical_sha256({
            "last_run_id": agent_run_id,
            "last_input_digest": node.get("last_input_digest"),
            "output_sha256": node.get("output_sha256"),
            "completed_round": node.get("completed_round"),
            "tool_gens": tool_gens,
            "dep_ws": dep_ws,
        })
    native = None
    if isinstance(agent_run_id, str) and agent_run_id:
        native = _native_receipt_generations(ctx, run.get("project"), agent_run_id, node.get("last_input_dir"))
        if native is None:
            return None
    raw_overrides = run.get("leaf_backend_overrides")
    if raw_overrides is not None and not isinstance(raw_overrides, dict):
        return None
    leaf_override = raw_overrides.get(leaf["path"]) if isinstance(raw_overrides, dict) else None
    return canonical_sha256({
        "last_run_id": agent_run_id,
        "last_input_digest": node.get("last_input_digest"),
        "output_sha256": node.get("output_sha256"),
        "completed_round": node.get("completed_round"),
        "dispatch_budget": node.get("dispatch_budget"),
        "budget": run["config"].get("budget"),
        "native": native,
        "dep_ws": dep_ws,
        "fencing_epoch": run.get("fencing_epoch"), "events_gen": _events.generation(ctx.run_dir),
        "leaf_override": leaf_override,
        "decision_history_sha256": canonical_sha256(run.get("decision_history") or ()),
    })


def preverify_round_workspace_evidence(
    ctx: ExecContext, run: dict[str, Any], leaves: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Verify immutable sealed workspace captures, repo views, and native leaf receipts OUTSIDE the coordinator lock."""
    captures: dict[str, tuple[str | None, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] = {}
    leaf_receipts: dict[str, tuple[str | None, dict[str, Any] | None, str | None]] = {}
    for leaf in leaves:
        path = leaf["path"]
        node = run.get("node_states", {}).get(path)
        if ws_identity.workspace_authorized(run["config"], leaf):
            key = _workspace_capture_state_key(ctx.run_dir, run, leaf)
            if key is None:
                captures[path] = (None, None, None)
            else:
                try:
                    verified = _completion.verify_completed_workspace_leaf(ctx.run_dir, run, leaf)
                    captures[path] = (key, verified, None)
                except (OSError, ValueError) as error:
                    captures[path] = (key, None, str(error))
        if isinstance(node, dict) and node.get("status") == "completed" and _store.live_runner_outcome(ctx, run, path) is None:
            lkey = _leaf_receipt_state_key(ctx, run, leaf)
            if lkey is None:
                leaf_receipts[path] = (None, None, None)
            else:
                try:
                    receipt = _receipts.verify_leaf(ctx.state, run, leaf).receipt
                    leaf_receipts[path] = (lkey, receipt, None)
                except (OSError, ValueError) as error:
                    leaf_receipts[path] = (lkey, None, str(error))
    return {"captures": captures, "leaf_receipts": leaf_receipts}


def _resolve_preverified(cache: dict | None, path: str, label: str, current_key: Callable[[], str | None],
                         verify: Callable[[], Any]) -> tuple[Any, str | None]:
    if cache is not None:
        if not isinstance(cache, dict) or path not in cache:
            raise PreverifyStaleError(f"Preverified {label} missing for {path}")
        key, verified, err = cache[path]
        if key is not None and (current := current_key()) is not None:
            if key != current:
                raise PreverifyStaleError(f"Preverified {label} generation changed for {path}")
            return verified, err
    try:
        return verify(), None
    except (OSError, ValueError) as error:
        return None, str(error)


def _resolve_verified_leaf_receipt(
    ctx: ExecContext, run: dict, leaf: dict, preverified: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    cache = (preverified.get("leaf_receipts") or {}) if preverified is not None else None
    return _resolve_preverified(cache, leaf["path"], "leaf receipt", lambda: _leaf_receipt_state_key(ctx, run, leaf),
                                lambda: _receipts.verify_leaf(ctx.state, run, leaf).receipt)


def _resolve_verified_workspace_capture(
    ctx: ExecContext, run: dict, leaf: dict, preverified: dict[str, Any] | None,
) -> tuple[tuple[dict[str, Any], dict[str, Any]] | None, str | None]:
    cache = (preverified.get("captures", preverified) or {}) if preverified is not None else None
    return _resolve_preverified(cache, leaf["path"], "workspace capture",
                                lambda: _workspace_capture_state_key(ctx.run_dir, run, leaf),
                                lambda: _completion.verify_completed_workspace_leaf(ctx.run_dir, run, leaf))


def entry_capture_key(run_dir: Path, entry: dict[str, Any]) -> str | None:
    agent_run_id = str(entry.get("agent_run_id") or "")
    ws_root = run_dir / "artifacts" / "workspace"
    blocks_tree = _tree_generations(run_dir / "artifacts" / "blocks")
    if blocks_tree is None:
        return None
    return canonical_sha256({
        "agent_run_id": agent_run_id,
        "round": entry.get("round"),
        "workspace_dir": entry.get("workspace_dir"),
        "round_start_head": entry.get("round_start_head"),
        "receipt_gen": _file_generation(ws_root / f"ws-{agent_run_id}.receipt.json"),
        "artifact_gen": _file_generation(ws_root / f"ws-{agent_run_id}.md"),
        "blocks_tree": blocks_tree,
        "pending_acc": ws_recovery.has_pending_acceptance_artifacts(run_dir),
    })


def verify_entry_capture(
    run_dir: Path, leaf: dict[str, Any], entry: dict[str, Any],
) -> tuple[str | None, tuple[dict[str, Any], dict[str, Any]] | None, str | None]:
    agent_run_id = str(entry.get("agent_run_id") or "")
    key = entry_capture_key(run_dir, entry)
    try:
        loaded = ws_seal.load_verified_round_capture(
            run_dir,
            instance=leaf["path"],
            agent_run_id=agent_run_id,
            expected_round=entry.get("round"),
            expected_workspace_dir=entry.get("workspace_dir"),
            expected_start_head=entry.get("round_start_head", ws_identity._UNSET),
        )
        return key, loaded, None
    except (OSError, ValueError) as error:
        return key, None, str(error)
