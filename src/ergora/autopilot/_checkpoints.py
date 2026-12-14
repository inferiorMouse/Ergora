"""Human checkpoint resolution, expiry, acceptance reports, and decision transitions."""

from __future__ import annotations

import hashlib
import itertools
import math
import os
import stat
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.agents import runs as agent_runs
from ergora.agents import workflow_tools
from ergora.autopilot import (
    _agent_receipts,
    _events,
    _provenance,
    _receipts,
    _store,
    _workspace,
    benchmark,
    experiment_cards,
    profiles,
    slice_metrics,
    tool_nodes,
)
from ergora.autopilot._rounds import revision_leaves, stagnation_advisory
from ergora.autopilot._types import (
    AutopilotConflictError,
    CheckpointOptions,
    ClockFn,
    DecisionOptions,
    EventCallback,
    ExecContext,
    current_epoch,
    format_epoch,
)
from ergora.development.review import findings
from ergora.evidence import agent_sources
from ergora.graph.loop import LoopNode
from ergora.storage.assets import canonical_sha256, decode_record, read_raw, write_immutable_record
from ergora.storage.state import now


def resolve_checkpoint_target(target: str, leaves: list[dict[str, Any]]) -> str:
    """Resolve a full leaf path, unique suffix (e.g. ``kernel/assess``), or ``final_accept``."""
    canonical = profiles.validate_checkpoint_target(target)
    if canonical == profiles.FINAL_ACCEPT_GATE:
        return canonical
    paths = [leaf["path"] for leaf in leaves]
    if canonical in paths:
        return canonical
    exact_short = [leaf["path"] for leaf in leaves if leaf["short_path"] == canonical]
    if len(exact_short) == 1:
        return exact_short[0]
    suffix_matches = [path for path in paths if path.endswith("/" + canonical)]
    if len(suffix_matches) == 1:
        return suffix_matches[0]
    if len(suffix_matches) > 1:
        raise ValueError(f"Ambiguous checkpoint target {target!r}; matches: {', '.join(suffix_matches)}")
    valid = ", ".join([*(leaf["short_path"] for leaf in leaves), profiles.FINAL_ACCEPT_GATE])
    raise ValueError(f"Unknown checkpoint target {target!r}; valid targets: {valid}")


def resolve_checkpoint_map(
    raw_checkpoints: dict[str, dict[str, str]],
    leaves: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    resolved: dict[str, dict[str, str]] = {}
    origins: dict[str, str] = {}
    for target, spec in raw_checkpoints.items():
        canonical = resolve_checkpoint_target(target, leaves)
        normalized = dict(spec)
        if canonical in resolved and resolved[canonical] != normalized:
            raise ValueError(
                f"Conflicting checkpoint policies for {canonical!r} from {origins[canonical]!r} and {target!r}"
            )
        resolved[canonical] = normalized
        origins[canonical] = target
    return resolved


def gate_for_leaf(run: dict[str, Any], leaf_path: str) -> dict[str, str]:
    specific = run["checkpoints"].get(leaf_path)
    if specific is not None:
        return specific
    return {"mode": run["config"]["default_gate"], "when": "before"}


def external_action(run: dict, leaf: dict) -> bool:
    binding = run.get("admission", {}).get("tool_bindings", {}).get(leaf["path"])
    if not binding or workflow_tools.is_read_only_analyzer(binding["capability"]):
        return False
    permissions = leaf["permissions"]
    return bool(permissions["write"] or permissions["network"] or binding["intent"].get("shared_export"))


def action_digest(record: dict) -> str:
    return canonical_sha256({key: value for key, value in record.items() if key != "operation_id"})


def require_action_approval(run: dict, leaf: dict, record: dict) -> None:
    if external_action(run, leaf) and not any(
        entry["node"] == leaf["path"] and entry["round"] == run["round"] and entry["action"] == "approve"
        and entry.get("action_sha256") == action_digest(record) for entry in reversed(run["decision_history"])
    ):
        raise ValueError(f"{leaf['path']}: external action differs from the approved request")


def needs_before_checkpoint(run: dict[str, Any], leaf: dict[str, Any], nstate: dict[str, Any]) -> bool:
    gate = gate_for_leaf(run, leaf["path"])
    return (
        gate["mode"] == "human"
        and gate["when"] in ("before", "both")
        and int(nstate.get("before_approved_round", 0)) < int(run["round"])
    )


def needs_after_checkpoint(run: dict[str, Any], leaf: dict[str, Any], nstate: dict[str, Any]) -> bool:
    gate = gate_for_leaf(run, leaf["path"])
    completed_round = int(nstate.get("completed_round") or run["round"])
    return (
        gate["mode"] == "human"
        and gate["when"] in ("after", "both")
        and int(nstate.get("after_approved_round", 0)) < completed_round
    )


def sync_cursor(run: dict[str, Any]) -> int:
    """Advance run['cursor'] over the contiguous completed and after-approved prefix."""
    leaves = run["leaves"]
    cursor = max(0, int(run.get("cursor", 0)))
    while cursor < len(leaves):
        leaf = leaves[cursor]
        nstate = run["node_states"][leaf["path"]]
        if nstate["status"] != "completed" or needs_after_checkpoint(run, leaf, nstate):
            break
        cursor += 1
    run["cursor"] = cursor
    return cursor


def _select_carryover_blockers(
    run: dict[str, Any],
    carryover_ids: Sequence[str] | None,
) -> list[dict[str, Any]]:
    current = run.get("advisory_blocker_handoffs")
    items = [item for item in current if isinstance(item, dict)] if isinstance(current, list) else []
    if carryover_ids is None:
        return []
    requested = [str(item).strip() for item in carryover_ids if isinstance(item, str) and item.strip()]
    by_id = {str(item.get("id")): item for item in items if isinstance(item.get("id"), str)}
    unknown = [bid for bid in requested if bid not in by_id]
    if unknown:
        raise ValueError(f"Unknown advisory_blocker_handoffs ID(s) for carryover: {', '.join(unknown)}")
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for bid in requested:
        if bid in seen:
            continue
        seen.add(bid)
        selected.append({**by_id[bid], "authority_effect": "none", "source": "carryover"})
    return selected


class PreverifyStaleError(RuntimeError):
    """Raised under .state.lock when unlocked preverification no longer matches current artifact generations."""


def _acceptance_leaf_entry(
    ctx: ExecContext,
    run: dict,
    leaf: dict,
    *,
    preverified: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], tuple[str | None, str | None] | None, bool]:
    path = leaf["path"]
    saved = run["node_states"].get(path)
    node = saved if isinstance(saved, dict) else {}
    row = {
        "node": path, "short_node": leaf["short_path"], "role": leaf["role"], "status": "completed",
        "agent_run_id": node.get("last_run_id"), "input_digest": node.get("last_input_digest"),
        "output_sha256": node.get("output_sha256"),
    }
    if (run.get("admission", {}).get("slice_policy") or {}).get("caps") and _workspace.workspace_authorized(run["config"], leaf):
        _, error = _resolve_verified_workspace_capture(ctx, run, leaf, preverified)
        if error:
            return {**row, "status": "unverified", "verdict": None, "summary": error}, None, False
    synthetic = _store.live_runner_outcome(ctx, run, path) if node.get("status") == "completed" else None
    if synthetic is not None:
        row.update(findings.contract_fields(run, path, synthetic.response_excerpt, synthetic.verdict))
        if synthetic.trial is not None:
            row["trial"] = synthetic.trial
        elif _store.is_optimization_loop(run) and path == "root/execute":
            payload = _agent_receipts.trial_payload({"artifacts": {"response": synthetic.response_excerpt}})
            row.update(_agent_receipts.trial_fields(path, payload))
        return {**row, "summary": synthetic.summary, "verdict": synthetic.verdict}, None, True
    if isinstance(preverified, dict):
        leaf_cache = preverified.get("leaf_receipts")
        if not isinstance(leaf_cache, dict) or path not in leaf_cache:
            raise PreverifyStaleError(f"Preverified leaf receipt missing for {path}")
        key, cached_receipt, cached_err = leaf_cache[path]
        cur_key = _leaf_receipt_state_key(ctx, run, leaf)
        if key is not None and cur_key is not None:
            if key != cur_key:
                raise PreverifyStaleError(f"Preverified leaf receipt generation changed for {path}")
            if cached_err is not None:
                err_row = {**row, "status": "unverified", "verdict": None,
                           "summary": f"Original receipt verification failed for {path}: {cached_err}"}
                return err_row, None, False
            row.update({k: cached_receipt[k] for k in ("trial", "advisory_observations", "review_contract_gap", "review_observation") if k in cached_receipt})
            eff = (cached_receipt.get("backend"), cached_receipt.get("model"))
            return {**row, "summary": cached_receipt["summary"], "verdict": cached_receipt["verdict"]}, eff, False
    try:
        receipt = _receipts.verify_leaf(ctx.state, run, leaf).receipt
    except (ValueError, OSError) as error:
        err_row = {**row, "status": "unverified", "verdict": None,
                   "summary": f"Original receipt verification failed for {path}: {error}"}
        return err_row, None, False
    row.update({k: receipt[k] for k in ("trial", "advisory_observations", "review_contract_gap", "review_observation") if k in receipt})
    eff = (receipt.get("backend"), receipt.get("model"))
    return {**row, "summary": receipt["summary"], "verdict": receipt["verdict"]}, eff, False


def _acceptance_leaf_row(
    ctx: ExecContext,
    run: dict,
    leaf: dict,
    *,
    preverified: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row, _, _ = _acceptance_leaf_entry(ctx, run, leaf, preverified=preverified)
    return row


def _receipt_failure(report: dict) -> str | None:
    if any(row.get("review_contract_gap") for row in report.get("review_verdicts", ())):
        return "Incomplete or contradictory engineering review response"
    leaf_failure = next((row["summary"] for row in report["leaf_results"] if row["status"] != "completed"), None)
    if leaf_failure is not None:
        return leaf_failure
    acc = report.get("acceptance_command")
    if isinstance(acc, dict) and acc.get("integrity_errors"):
        return f"Host acceptance_command evidence could not be verified: {'; '.join(acc['integrity_errors'])}"
    return None


def _retained_rejections(run: dict, leaves: Sequence[dict], verdicts: list[dict]) -> list[str]:
    start = run.get("admission", {}).get("revise_from")
    rejected = {row["node"] for row in verdicts if row["review_requirement"] == "required" and row["verdict"] == "request-changes"}
    if not start or not rejected:
        return []
    reset = revision_leaves({leaf["path"]: leaf for leaf in leaves}, start)
    return [leaf["path"] for leaf in leaves if leaf["short_path"] in rejected and leaf["path"] not in reset]


def _has_revision_producer(run: dict[str, Any], leaves: Sequence[dict[str, Any]]) -> bool:
    """Return True if the revision scope includes a producer leaf or multi-stage dependency."""
    by_path = {leaf["path"]: leaf for leaf in leaves}
    start = run.get("admission", {}).get("revise_from")
    target_paths = revision_leaves(by_path, start) if start else set(by_path)
    return any(
        by_path[path]["role"] != "reviewer"
        or any(dep in target_paths for dep in by_path[path].get("depends_on", ()))
        for path in target_paths
        if path in by_path
    )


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


def _native_agent_row_generation(ctx: ExecContext, project: Any, agent_run_id: str) -> dict[str, Any] | None:
    if not isinstance(project, str) or not project:
        return None
    row = agent_sources.find_run(ctx.state, project, agent_run_id)
    if row is None:
        return None
    return {
        "id": row.get("id"),
        "kind": row.get("kind"),
        "status": row.get("status"),
        "binding": row.get("binding"),
        "input_digest": row.get("input_digest"),
        "result_sha256": row.get("result_sha256"),
        "stage_timing_sha256": row.get("stage_timing_sha256"),
        "telemetry_sha256": row.get("telemetry_sha256"),
        "finished": row.get("finished"),
        "error": row.get("error"),
    }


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


def _leaf_receipt_state_key(ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any]) -> str | None:
    node = run["node_states"].get(leaf["path"], {})
    agent_run_id = node.get("last_run_id")
    runs_dir = ctx.state.root / "runs"
    has_id = isinstance(agent_run_id, str) and bool(agent_run_id)
    dep_ws: dict[str, str] = {}
    for dep in leaf.get("depends_on", ()):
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
    run_root = runs_dir / agent_run_id if has_id else None
    protocol_dir = runs_dir / f"{agent_run_id}.protocol" if has_id else None
    input_gens = _prepared_input_generations(runs_dir, str(agent_run_id), node.get("last_input_dir")) if has_id else None
    protocol_tree = _tree_generations(protocol_dir) if protocol_dir is not None else None
    raw_overrides = run.get("leaf_backend_overrides")
    if (has_id and (input_gens is None or protocol_tree is None)) or (
        raw_overrides is not None and not isinstance(raw_overrides, dict)
    ):
        return None
    native_artifacts = (
        {p.name: _file_generation(p) for p in agent_runs.attempt_artifact_paths(ctx.state, str(agent_run_id))}
        if has_id
        else None
    )
    leaf_override = raw_overrides.get(leaf["path"]) if isinstance(raw_overrides, dict) else None
    return canonical_sha256({
        "last_run_id": agent_run_id,
        "last_input_digest": node.get("last_input_digest"),
        "output_sha256": node.get("output_sha256"),
        "completed_round": node.get("completed_round"),
        "dispatch_budget": node.get("dispatch_budget"),
        "budget": run["config"].get("budget"),
        "native_row": _native_agent_row_generation(ctx, run.get("project"), str(agent_run_id)) if has_id else None,
        "native_artifacts": native_artifacts,
        "meta_gen": _file_generation(run_root / "meta.json") if run_root is not None else None,
        "result_gen": _file_generation(run_root / "result.json") if run_root is not None else None,
        "out_gen": _file_generation(run_root / "output.md") if run_root is not None else None,
        "stage_timing_gen": _file_generation(run_root / "stage-timing.json") if run_root is not None else None,
        "stdout_gen": _file_generation(run_root / "stdout.txt") if run_root is not None else None,
        "prompt_gen": _file_generation(protocol_dir / "prompt.txt") if protocol_dir is not None else None,
        "protocol_tree": protocol_tree,
        "input_gens": input_gens,
        "dep_ws": dep_ws,
        "leaf_bindings_gen": _file_generation(ctx.run_dir / "leaf-bindings.json"),
        "events_gen": _file_generation(_events._events_path(ctx.run_dir)),
        "leaf_override": leaf_override,
        "decision_history_sha256": canonical_sha256(run.get("decision_history") or ()),
    })


def preverify_round_workspace_evidence(
    ctx: ExecContext, run: dict[str, Any], leaves: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Verify immutable sealed workspace captures, repo views, and native leaf receipts OUTSIDE .state.lock."""
    captures: dict[str, tuple[str | None, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] = {}
    leaf_receipts: dict[str, tuple[str | None, dict[str, Any] | None, str | None]] = {}
    for leaf in leaves:
        path = leaf["path"]
        node = run.get("node_states", {}).get(path)
        if _workspace.workspace_authorized(run["config"], leaf):
            key = _workspace_capture_state_key(ctx.run_dir, run, leaf)
            if key is None:
                captures[path] = (None, None, None)
            else:
                try:
                    verified = _store.verify_completed_workspace_leaf(ctx.run_dir, run, leaf)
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


def _resolve_verified_workspace_capture(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    preverified: dict[str, Any] | None,
) -> tuple[tuple[dict[str, Any], dict[str, Any]] | None, str | None]:
    path = leaf["path"]
    if isinstance(preverified, dict):
        captures = preverified.get("captures", preverified)
        if not isinstance(captures, dict) or path not in captures:
            raise PreverifyStaleError(f"Preverified workspace capture missing for {path}")
        key, verified, err = captures[path]
        cur_key = _workspace_capture_state_key(ctx.run_dir, run, leaf)
        if key is not None and cur_key is not None:
            if key != cur_key:
                raise PreverifyStaleError(f"Preverified workspace capture generation changed for {path}")
            return verified, err
    try:
        return _store.verify_completed_workspace_leaf(ctx.run_dir, run, leaf), None
    except (OSError, ValueError) as error:
        return None, str(error)


def _evaluate_acceptance_leaf_check(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    expected: dict[str, Any],
    preverified: dict[str, Any] | None,
) -> tuple[dict[str, Any], str | None]:
    path = leaf["path"]
    verified, err = _resolve_verified_workspace_capture(ctx, run, leaf, preverified)
    if err is not None:
        detail = f"capture_verification_failed: {err}"
        return {"node": path, "passed": False, "integrity_error": True, "reason": detail}, f"{path}: {detail}"
    receipt = verified[0] if verified is not None else None
    acc = receipt.get("acceptance_check") if isinstance(receipt, dict) else None
    end_head = receipt.get("round_end_head") if isinstance(receipt, dict) else None
    if (
        not isinstance(acc, dict)
        or acc.get("argv") != expected["argv"]
        or acc.get("isolation") != expected["isolation"]
        or acc.get("timeout_seconds") != expected["timeout_seconds"]
        or bool(acc.get("expose_output", False)) != bool(expected.get("expose_output", False))
        or acc.get("head") != end_head
    ):
        detail = "missing_or_mismatched_acceptance_receipt"
        return {"node": path, "passed": False, "integrity_error": True, "reason": detail}, f"{path}: {detail}"
    passed = (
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
    row = {
        "node": path,
        "passed": passed,
        "executed": bool(acc.get("executed")),
        "exit_code": acc.get("exit_code"),
        "timed_out": bool(acc.get("timed_out")),
        "mutated_workspace": bool(acc.get("mutated_workspace")),
        "reason": str(acc.get("reason") or ("passed" if passed else "failed")),
        "head": acc.get("head"),
        "isolation": acc.get("isolation"),
    }
    return row, None


def _verify_acceptance_command_report(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> dict[str, Any] | None:
    try:
        expected = _store.load_admitted_acceptance_command(ctx.run_dir, run)
    except (OSError, ValueError) as error:
        return {
            "argv": [],
            "isolation": "",
            "timeout_seconds": 0,
            "passed": False,
            "integrity_errors": [f"acceptance_command_admission_invalid: {error}"],
            "checks": [],
        }
    if expected is None:
        return None
    ws_leaves = [leaf for leaf in leaves if _workspace.workspace_authorized(run["config"], leaf)]
    checks: list[dict[str, Any]] = []
    integrity_errors: list[str] = []
    if not ws_leaves:
        integrity_errors.append("no_workspace_authorized_leaves")
    for leaf in ws_leaves:
        row, integrity_err = _evaluate_acceptance_leaf_check(ctx, run, leaf, expected, preverified_captures)
        checks.append(row)
        if integrity_err is not None:
            integrity_errors.append(integrity_err)
    passed_all = not integrity_errors and bool(checks) and all(item["passed"] for item in checks)
    return {
        "argv": list(expected["argv"]),
        "isolation": expected["isolation"],
        "timeout_seconds": expected["timeout_seconds"],
        "passed": passed_all,
        "integrity_errors": integrity_errors,
        "checks": checks,
    }


def _provenance_for_reviewer_entry(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    entry: tuple[dict[str, Any], tuple[str | None, str | None] | None, bool],
) -> dict[str, Any]:
    row, effective, is_synthetic = entry
    path = leaf["path"]
    node = run["node_states"].get(path)
    completed_round = (
        node.get("completed_round")
        if isinstance(node, dict) and type(node.get("completed_round")) is int and node["completed_round"] >= 1
        else run.get("round")
    )
    target_round = completed_round if type(completed_round) is int else None
    try:
        if row["status"] != "completed":
            declared_backend, declared_model = _provenance.declared_leaf_binding(ctx.run_dir, run, path)
            return {
                "node": path,
                "declared_backend": declared_backend,
                "declared_model": declared_model,
                "effective_backend": None,
                "effective_model": None,
                "substituted": False,
                "fallback_decision_id": None,
                "fallback_reason": None,
            }
        if is_synthetic:
            override = _provenance.verified_leaf_fallback_decision(
                run, path, target_round=target_round, run_dir=ctx.run_dir,
            )
            eff = (
                (override["backend"], override["model"])
                if override is not None
                else _provenance.declared_leaf_binding(ctx.run_dir, run, path)
            )
        else:
            eff = effective if effective is not None else (None, None)
        return _provenance.build_leaf_provenance_entry(
            ctx.run_dir, run, path, eff, target_round=target_round,
        )
    except (OSError, ValueError) as error:
        row["status"] = "unverified"
        row["verdict"] = None
        row["summary"] = f"Reviewer provenance verification failed for {path}: {error}"
        return {
            "node": path,
            "declared_backend": None,
            "declared_model": None,
            "effective_backend": None,
            "effective_model": None,
            "substituted": False,
            "fallback_decision_id": None,
            "fallback_reason": None,
        }


def build_acceptance_report(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: Sequence[dict],
    *,
    evidence_trust: dict[str, Any] | None = None,
    preverified_captures: dict[str, Any] | None = None,
) -> dict[str, Any]:
    leaf_entries = [_acceptance_leaf_entry(ctx, run, leaf, preverified=preverified_captures) for leaf in leaves]
    review_provenance = [
        _provenance_for_reviewer_entry(ctx, run, leaf, entry)
        for entry, leaf in zip(leaf_entries, leaves, strict=True)
        if leaf["role"] == "reviewer"
    ]
    leaf_rows = [entry[0] for entry in leaf_entries]
    review_verdicts = [
        findings.review_row(row, leaf) for row, leaf in zip(leaf_rows, leaves, strict=True) if leaf["role"] == "reviewer"
    ]
    report: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run["run_id"],
        "project": run["project"],
        "workflow": run["workflow"],
        "goal": run["initial_context"]["goal"],
        "round": run["round"],
        "max_rounds": run["config"]["budget"]["max_rounds"],
        "execution_elapsed_seconds": round(float(run["execution_elapsed_seconds"]), 3),
        "budget_wall_seconds": run["config"]["budget"]["wall_seconds"],
        "manifest_digest": run["manifest_digest"],
        "all_reviews_approved": all(row["status"] == "completed" for row in leaf_rows) and findings.approved(review_verdicts),
        "review_verdicts": review_verdicts,
        "review_provenance": review_provenance,
        "leaf_results": leaf_rows,
    }
    if history := _provenance.review_ledger(run, leaf_rows, review_provenance):
        report["review_ledger"] = history
        for row in leaf_rows:
            row.pop("review_observation", None)
    report.update(incumbent_fields(run))
    if retained := _retained_rejections(run, leaves, review_verdicts):
        report["retained_rejections"] = retained
    if (acc_report := _verify_acceptance_command_report(ctx, run, leaves, preverified_captures=preverified_captures)) is not None:
        report["acceptance_command"] = acc_report
    if evidence_trust is not None:
        report["review_stage"] = evidence_trust["review_stage"]
        report["evidence_trust_level"] = evidence_trust["evidence_trust_level"]
        report["verified_by_training_readback"] = bool(evidence_trust["verified_by_training_readback"])
        report["measured_adoption_eligible"] = bool(evidence_trust["measured_adoption_eligible"])
        report["measured_adoption_status"] = evidence_trust["measured_adoption_status"]
        report["evidence_trust"] = dict(evidence_trust)
    return report


def checkpoint_expiry(run: dict[str, Any], clock: ClockFn | None) -> tuple[float | None, str | None]:
    ttl = run["config"]["budget"].get("checkpoint_ttl_seconds")
    if ttl is None:
        return None, None
    deadline = current_epoch(clock) + float(ttl)
    return deadline, format_epoch(deadline)


def new_decision_id(run: dict[str, Any], node: str, phase: str) -> str:
    seq = len(run["decision_history"]) + 1
    seed = {"run_id": run["run_id"], "seq": seq, "round": run["round"], "node": node, "phase": phase}
    return canonical_sha256(seed)[:16]


class InvalidCheckpointExpiry(ValueError):
    """A saved expiry exists but cannot be interpreted as a deadline."""


def require_checkpoint_clock(run: dict, clock: ClockFn | None) -> None:
    if "owner_clock" in run and clock is not None:
        raise ValueError("Owner-backed Autopilot decisions require the authoritative clock")


def checkpoint_is_due(run: dict, clock: ClockFn | None) -> bool:
    require_checkpoint_clock(run, clock)
    pending = run.get("pending_decision")
    deadline = pending.get("expires_at_epoch") if isinstance(pending, dict) else None
    if deadline is None:
        return False
    if type(deadline) is not int and (type(deadline) is not float or not math.isfinite(deadline)):
        raise InvalidCheckpointExpiry("Saved Autopilot checkpoint expires_at_epoch must be a finite number or null")
    return current_epoch(clock) > deadline


def expire_if_past_deadline(
    run_dir: Path,
    run: dict[str, Any],
    clock: ClockFn | None,
    *,
    on_event: EventCallback | None = None,
) -> dict[str, Any] | None:
    if not checkpoint_is_due(run, clock):
        return None
    pending = run["pending_decision"]
    run["status"] = "expired"
    run["stop_reason"] = f"Checkpoint {pending['short_node']} ({pending['phase']}) expired at {pending['expires_at']}"
    run["pending_decision"] = None
    run["finished_at"] = now()
    persisted = _store.save_run_state(run_dir, run)
    _workspace.clear_rollback_intent(run_dir, str(pending["decision_id"]))
    _events.append_event(
        run_dir,
        "run_expired",
        {"decision_id": pending["decision_id"], "node": pending["node"], "short_node": pending["short_node"]},
        on_event=on_event,
    )
    return persisted


def _archive_round(run: dict, *, revised_node: str | None = None, partial: bool | None = None) -> None:
    is_partial = (revised_node is not None) if partial is None else partial
    entry = {
        "round": run["round"], "partial": is_partial, "completed_at": now(),
        "node_states": {path: dict(node) for path, node in run["node_states"].items()},
    }
    if revised_node is not None:
        entry["revised_node"] = revised_node
    elif (
        not is_partial
        and isinstance(run.get("loop_feedback"), dict)
        and run["loop_feedback"].get("round") == run["round"]
    ):
        entry["loop_feedback"] = run["loop_feedback"]
    for field in ("benchmark_sha256", "artifact_handles", "settlement"):
        if field in run:
            entry[field] = run.pop(field)
    if run.get("advisory_blocker_handoffs"):
        entry["advisory_blocker_handoffs"] = [dict(item) for item in run["advisory_blocker_handoffs"]]
    if run.get("host_check_receipts"):
        entry["host_check_receipts"] = [dict(item) for item in run["host_check_receipts"]]
    if isinstance(run.get("leaf_backend_overrides"), dict) and run["leaf_backend_overrides"]:
        entry["leaf_backend_overrides"] = {path: dict(val) for path, val in run["leaf_backend_overrides"].items()}
    run["round_history"].append(entry)


def begin_next_round(
    run: dict[str, Any],
    *,
    source: str,
    note: str,
    carryover_blockers: Sequence[str] | None = None,
) -> dict[str, Any]:
    leaves = [leaf["path"] for leaf in run["leaves"]]
    reset = set(leaves)
    preserved = []
    if (start := run.get("admission", {}).get("revise_from")) and source in ("loop-feedback", "independent-reviewer", "operator-extend"):
        reset = revision_leaves({leaf["path"]: leaf for leaf in run["leaves"]}, start)
        preserved = [path for path in leaves if path not in reset]
        if any(run["node_states"][path]["status"] != "completed" for path in preserved):
            raise ValueError("Selective revision requires an admitted target and completed preserved leaves")
    carried = _select_carryover_blockers(run, carryover_blockers)
    _archive_round(run)
    run["round"] += 1
    run["cursor"] = next(index for index, path in enumerate(leaves) if path in reset)
    run["acceptance_report"] = None
    run["advisory_blocker_handoffs"] = carried
    if "host_check_receipts" in run:
        run["host_check_receipts"] = []
    run["feedback_notes"].append({"round": run["round"], "source": source, "note": note})
    overrides = run.get("leaf_backend_overrides")
    for path in reset:
        node = run["node_states"][path]
        _store.reset_node_outcome(node)
        node.pop("timeout_grant", None)
        if isinstance(overrides, dict):
            overrides.pop(path, None)
    return {**_round_started_details(run, source, note), "preserved_leaves": preserved,
            "reset_leaves": [path for path in leaves if path in reset]}


def _round_started_details(run: dict[str, Any], source: str, note: str) -> dict[str, Any]:
    return {"round": run["round"], "max_rounds": run["config"]["budget"]["max_rounds"], "source": source, "note": note}


def finalize_stopped(
    run_dir: Path,
    run: dict[str, Any],
    reason: str,
    *,
    extra_event: dict[str, Any] | None = None,
    on_event: EventCallback | None = None,
) -> dict[str, Any]:
    pending = run.get("pending_decision")
    pending_id = pending.get("decision_id") if isinstance(pending, dict) else None
    run["status"] = "stopped"
    run["stop_reason"] = reason
    run["pending_decision"] = None
    _store.set_in_flight_leaves(run, [])
    run["finished_at"] = now()
    event_data: dict[str, Any] = {"run_id": run["run_id"], "round": run["round"], "reason": reason}
    if extra_event:
        event_data.update(extra_event)
    _events.append_event(run_dir, "run_stopped", event_data, on_event=on_event)
    persisted = _store.save_run_state(run_dir, run)
    if isinstance(pending_id, str):
        _workspace.clear_rollback_intent(run_dir, pending_id)
    return persisted


def _benchmark_verdict(state, run, leaves, previous):
    rule = run["config"]["loop"]
    receipts = {leaf["path"]: _receipts.verify_leaf(state, run, leaf, require_policy=True)
                for leaf in leaves if leaf["path"] in (benchmark.JOB, benchmark.DESIGN, benchmark.REVIEW)}
    if any(original.dispatch_round != run["round"] for original in receipts.values()):
        raise ValueError("Benchmark verdict requires receipts from the current round")
    reviewer = receipts[benchmark.REVIEW]
    required = next(leaf for leaf in leaves if leaf["path"] == benchmark.REVIEW)["review_requirement"] == "required"
    design = _agent_receipts.benchmark_response(receipts[benchmark.DESIGN])
    review = _agent_receipts.benchmark_response(reviewer)
    observed = _agent_receipts.benchmark_response(receipts[benchmark.JOB])
    responses = benchmark.RoundReview(design, review, required and reviewer.receipt["verdict"] == "approve",
                                      receipts[benchmark.DESIGN].task, reviewer.task)
    result = benchmark.verdict(rule, run["round"], previous, observed, responses)
    loop = LoopNode(run["config"]["budget"]["max_rounds"], rule["metric"], rule["comparison"], rule["target"])
    best = result["current_best"]
    if result["decision_card"]:
        reason = "ceiling_reached"
    elif result["next_candidate"] is None:
        reason = result["reason"]
    elif not best:
        reason = "no_incumbent"
    else:
        reason = None
    result["decision"] = loop.decide(run["round"], stopped=False, repeat=True,
                                     metrics={rule["metric"]: best["value"]} if best else {},
                                     verified_stop_reason=reason)
    if result["decision"] != "continue":
        result["next_candidate"] = None
    detail = result.pop("review_error", None)
    return {**result, "round": run["round"], "run_id": run["run_id"],
            "sources": {path: orig.receipt["result_sha256"] for path, orig in receipts.items()}}, detail


def verify_benchmark_history(state, directory, run):
    """Verify published decisions from original measurements on cold readback."""
    tool_nodes.verify_grant(directory, run)
    if "benchmark" not in run.get("config", {}).get("loop", {}):
        if "decision_card" in run or run.get("loop_stop_reason") == "ceiling_reached":
            raise ValueError("Ceiling decision lacks its original benchmark grant")
        return
    if len(run["round_history"]) != run["round"] - 1:
        raise ValueError("Benchmark history is incomplete")
    if run["status"] in ("completed", "awaiting_acceptance") and "benchmark_sha256" not in run:
        raise ValueError("Benchmark final status lacks a committed verdict")
    previous = _replay_benchmark_rounds(state, directory, _store.resolve_round_history(directory, run))
    if previous and (canonical_sha256(run.get("current_best")) != canonical_sha256(previous["current_best"])
                     or run.get("decision_card") != previous["decision_card"]
                     or run.get("committed_loop_round", previous["round"]) != previous["round"]
                     or run.get("loop_stop_reason") != previous["decision"]):
        raise ValueError("Benchmark status differs from its committed round")
    return previous["round"] if previous else None


def _replay_benchmark_rounds(state, directory, run):
    previous = None
    for number, snapshot in enumerate([*run["round_history"], run], 1):
        unpublished = snapshot is run and "benchmark_sha256" not in run
        path = directory / "benchmark" / f"round-{number}.json"
        if unpublished and not path.exists():
            break
        if snapshot["round"] != number:
            raise ValueError("Benchmark round order changed")
        saved = decode_record(read_raw(path, 65_536)) if unpublished else benchmark.read_round(directory, run, number)
        expected, _ = _benchmark_verdict(state, {**run, **snapshot}, run["leaves"], previous)
        _schedule_diagnostic(run, expected, saved["available_seconds"], previous)
        if canonical_sha256(saved) != canonical_sha256(expected):
            raise ValueError("Benchmark history differs from its original job and decision receipts")
        if snapshot is not run and saved["decision"] != "continue":
            raise ValueError("Benchmark history extends a terminal grant")
        if not unpublished:
            previous = saved
    return previous


def _schedule_diagnostic(run, verdict, available, previous):
    diag = run["config"]["loop"]["benchmark"].get("diagnostic")
    limit = run["admission"].get("diagnostic_rounds")
    verdict["available_seconds"] = available
    spent = limit is not None and previous and (previous["next_diagnostic"] or previous.get("diagnostic_spent"))
    if spent:
        verdict["diagnostic_spent"] = True
    verdict["next_diagnostic"] = bool(verdict["stall"] and not spent and diag and limit != 0
                                      and available >= 180 and verdict["decision"] == "continue")
    if verdict["stall"] and not verdict["next_diagnostic"]:
        verdict["missing_evidence"] = "Diagnostic authorization, time or rounds exhausted"
        if limit is not None and verdict["decision"] == "continue":
            verdict.update(decision="recurring_stall", next_candidate=None)


def _commit_benchmark(ctx, run, leaves):
    number = run["round"]
    rule = run["config"]["loop"]
    previous = benchmark.read_round(ctx.run_dir, run, number - 1) if number > 1 else None
    verdict, detail = _benchmark_verdict(ctx.state, run, leaves, previous)
    path = ctx.run_dir / "benchmark" / f"round-{number}.json"
    available = tool_nodes.remaining_budget(run)
    cap = run["config"]["budget"]["leaf_timeout_seconds"]
    if cap is not None:
        available = min(available, cap)
    if path.exists():
        saved = decode_record(read_raw(path, 65_536))
        available = saved["available_seconds"]
    _schedule_diagnostic(run, verdict, max(0, int(available)), previous)
    seed = benchmark.read_round(ctx.run_dir, run, 1) if previous else verdict
    write_immutable_record(path, verdict)
    run["benchmark_sha256"] = canonical_sha256(verdict)
    run["loop_stop_reason"] = verdict["decision"]
    run["committed_loop_round"] = number
    run["current_best"] = verdict["current_best"]
    if verdict["decision_card"]:
        run["decision_card"] = verdict["decision_card"]
    run["loop_feedback"] = {
        **{k: verdict[k] for k in ("round", "reason", "receipt", "experiment_cards", "falsified_constraints")},
        **({"missing_evidence": verdict["missing_evidence"]} if "missing_evidence" in verdict else {}),
        **({"review_error": detail} if detail else {}),
        **benchmark.seed_reference(rule, seed),
    }
    return verdict["decision"], "See the committed benchmark round " + run["benchmark_sha256"]


def _round_decision(ctx, run, leaves, report, rejected):
    if "benchmark" in run["config"].get("loop", {}):
        if failure := _receipt_failure(report):
            raise ValueError(failure)
        return _commit_benchmark(ctx, run, leaves)
    if _receipt_failure(report):
        return "unverified", ""
    rule = run["config"].get("loop", {})
    loop = LoopNode(run["config"]["budget"]["max_rounds"], rule.get("metric"), rule.get("comparison", "at_least"), rule.get("target"))
    if "feedback_node" not in rule:
        return loop.decide(run["round"], stopped=False, repeat=rejected), ""
    leaf = next(item for item in leaves if item["path"] == rule["feedback_node"])
    custom = _store.live_runner_outcome(ctx, run, leaf["path"])
    response = (custom.response_excerpt if custom else
                _agent_receipts.response_text(_receipts.verify_leaf(ctx.state, run, leaf).document))
    feedback, carried = loop.feedback(response, experiment_cards.parse_loop_feedback)
    decision = loop.decide(run["round"], stopped=False, repeat=True, metrics=feedback["metrics"])
    run["loop_feedback"] = {"round": run["round"], **feedback}
    run["loop_stop_reason"] = decision
    run["committed_loop_round"] = run["round"]
    return decision, carried


def _end_failed_round(ctx, run, reason):
    run.update(status="failed", stop_reason=reason, finished_at=now())
    _events.append_event(ctx.run_dir, "run_failed", {"reason": reason}, on_event=ctx.on_event)
    return _store.save_run_state(ctx.run_dir, run)


_MAX_REVIEWER_FEEDBACK_EXCERPT_CHARS = 8_000
_MAX_TOTAL_REVIEWER_FEEDBACK_CHARS = 16_384


def _verified_reviewer_excerpt(ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any]) -> str | None:
    path = leaf["path"]
    node = run["node_states"].get(path)
    if isinstance(node, dict) and node.get("status") == "completed":
        synthetic = _store.live_runner_outcome(ctx, run, path)
        if synthetic is not None:
            return synthetic.response_excerpt
    try:
        verified = _receipts.verify_leaf(ctx.state, run, leaf)
    except (ValueError, OSError):
        return None
    _, _, excerpt = _agent_receipts.extract_structured_fields(verified.document, leaf["role"])
    return excerpt


def _clip_feedback_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = "\n[truncated]"
    if limit <= len(marker):
        return text[:limit]
    return text[: limit - len(marker)] + marker


def _reviewer_rejection_notes(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    report: dict[str, Any],
    rejected: set[str],
) -> str:
    items: list[tuple[str, str | None]] = []
    for row, leaf in zip(report["leaf_results"], leaves, strict=True):
        if row["short_node"] not in rejected:
            continue
        summary = str(row.get("summary") or "").strip()
        run_id = row.get("agent_run_id")
        sha = row.get("output_sha256")
        ref = f" [run={run_id} sha256={str(sha)[:12]}]" if run_id and sha else ""
        header = f"{row['short_node']}{ref}: {summary}"
        excerpt = _verified_reviewer_excerpt(ctx, run, leaf)
        cleaned = excerpt.strip() if isinstance(excerpt, str) and excerpt.strip() and excerpt.strip() != summary else None
        items.append((header, cleaned))
    with_excerpts = sum(1 for _, exc in items if exc is not None)
    separator = "\n\n" if with_excerpts else "; "
    header_chars = sum(len(header) for header, _ in items) + len(separator) * max(0, len(items) - 1)
    excerpt_prefix = "\nFindings excerpt:\n"
    remaining_for_excerpts = max(0, _MAX_TOTAL_REVIEWER_FEEDBACK_CHARS - header_chars - with_excerpts * len(excerpt_prefix))
    per_excerpt = (
        min(_MAX_REVIEWER_FEEDBACK_EXCERPT_CHARS, remaining_for_excerpts // with_excerpts)
        if with_excerpts
        else 0
    )
    entries = [
        f"{header}{excerpt_prefix}{_clip_feedback_text(cleaned, per_excerpt)}"
        if cleaned is not None and per_excerpt > 0
        else header
        for header, cleaned in items
    ]
    return _clip_feedback_text(separator.join(entries), _MAX_TOTAL_REVIEWER_FEEDBACK_CHARS)


def record_reconciliation(ctx: ExecContext, run: dict, path: str, reason: str, status: str | None = None) -> None:
    node = run["node_states"][path]
    run["status"] = "needs_reconciliation"
    run["stop_reason"] = reason
    run["reconciliation"] = {
        "recorded_at": now(), "node": path, "agent_run_id": node.get("last_run_id"),
        "input_digest": node.get("last_input_digest"), "observed_status": status or node["status"], "reason": reason,
    }
    _events.append_event(ctx.run_dir, "reconciliation_required", run["reconciliation"], on_event=ctx.on_event)


def _require_verified_trial(
    run: dict, report: dict, review: dict, candidate: str, incumbent: str,
) -> tuple[dict[str, Any], str]:
    trial = review.get("trial")
    if not isinstance(trial, dict) or not trial:
        raise ValueError(f"Missing verified trial review feedback for round {run['round']}; refusing silent rollback")
    requested = trial.get("candidate_disposition")
    valid = (
        requested in _agent_receipts.VALID_CANDIDATE_DISPOSITIONS
        and trial.get("measured_candidate") == candidate
        and trial.get("comparator_commit") == incumbent
        and review["verdict"] in ("approve", "request-changes")
        and not _receipt_failure(report)
        and (requested != "diagnostic_only" or candidate == incumbent)
        and isinstance(trial.get("measured_delta_summary"), str)
        and len(trial["measured_delta_summary"]) <= _agent_receipts.MAX_MEASURED_DELTA_SUMMARY_CHARS
        and isinstance(trial.get("falsified_constraints"), list)
    )
    if not valid:
        raise ValueError(f"Invalid or unverified trial review feedback for round {run['round']}; refusing silent rollback")
    return trial, str(requested)


def _resolve_trial_disposition(
    requested: str, receipt: dict[str, Any], acceptance: dict[str, Any] | None,
) -> tuple[str, bool, str | None]:
    downgrade_reason: str | None = None
    if requested == "advance_incumbent":
        if not receipt.get("workspace_repo_view"):
            downgrade_reason = "missing_workspace_repo_view"
        elif acceptance is not None and acceptance["passed"] is not True:
            reason_code = next((check["reason"] for check in acceptance["checks"]
                                if not check["passed"] and check.get("reason")), "failed")
            downgrade_reason = f"acceptance_command_failed:{reason_code}"
    advance = requested == "advance_incumbent" and downgrade_reason is None
    disposition = (
        "advance_incumbent"
        if advance
        else ("diagnostic_only" if requested == "diagnostic_only" else "discard_to_incumbent")
    )
    return disposition, advance, downgrade_reason


def _settle_trial(ctx: ExecContext, run: dict, report: dict, captures: dict | None) -> str | None:
    """Bind a verified trial to its entering incumbent before advancing or closing the loop."""
    writer = next(leaf for leaf in run["leaves"] if leaf["path"] == "root/execute")
    verified, error = _resolve_verified_workspace_capture(ctx, run, writer, captures)
    if not verified:
        raise ValueError(error or "Missing verified experiment capture")
    receipt, artifact = verified
    incumbent = run.get("working_incumbent_head")
    candidate = receipt.get("round_end_head")
    entering, _ = _store.incumbent_at(run, run["round"])
    if (not incumbent or incumbent != entering or not candidate or receipt["round_start_head"] != incumbent
            or not _workspace.verified_clean(receipt)):
        raise ValueError("Unverified, dirty or mismatched experiment workspace")
    rows = {row["node"]: row for row in report["leaf_results"]}
    review = rows["root/review"]
    trial, requested = _require_verified_trial(run, report, review, candidate, incumbent)
    disposition, advance, downgrade_reason = _resolve_trial_disposition(
        requested, receipt, report.get("acceptance_command"),
    )
    settlement: dict[str, Any] = {
        "round": run["round"], "candidate_disposition": disposition, "measured_candidate": candidate,
        "comparator_commit": incumbent, "verdict": review["verdict"], "artifact_sha256": artifact["sha256"],
        "review_sha256": review["output_sha256"], "review_summary": review["summary"][:512],
        "measured_delta_summary": trial["measured_delta_summary"],
        "falsified_constraints": trial["falsified_constraints"],
        "advisory_observations": rows["root/execute"].get("advisory_observations", []),
    }
    if trial.get("evidence_incomplete") or (report.get("acceptance_command") or {}).get("passed") is False:
        settlement["evidence_incomplete"] = True
    if downgrade_reason is not None:
        settlement["requested_disposition"] = requested
        settlement["downgrade_reason"] = downgrade_reason
        _events.append_event(
            ctx.run_dir,
            "trial_disposition_downgraded",
            {
                "round": run["round"],
                "requested_disposition": requested,
                "effective_disposition": disposition,
                "downgrade_reason": downgrade_reason,
                "measured_candidate": candidate,
                "comparator_commit": incumbent,
            },
            on_event=ctx.on_event,
        )
    context = run["initial_context"]
    workspace = Path(run["config"]["workspace_dir"])
    intent_id = None
    if candidate != incumbent and not advance:
        intent_id = canonical_sha256({"run": run["run_id"], "discard": run["round"]})[:16]
        result = _workspace.rollback_workspace_to_commit(workspace, _workspace.WorkspaceRollbackRequest(
            run_id=run["run_id"], from_round=run["round"], decision_id=intent_id, intent_dir=ctx.run_dir,
            target_head=incumbent, expected_identity=context["workspace_identity"], expected_abandoned_head=candidate,
            expected_branch=context["workspace_branch"],
        ))
        settlement["abandoned_ref"] = result.abandoned_ref
    else:
        with _workspace.workspace_lock(workspace):
            _workspace.verify_trial_workspace(workspace, context, candidate)
        if advance:
            run["working_incumbent_head"] = candidate
            run["working_incumbent_view"] = receipt["workspace_repo_view"]
    settlement["working_incumbent_head"] = run["working_incumbent_head"]
    settlement["working_incumbent_view"] = run["working_incumbent_view"]
    run["settlement"] = settlement
    if advisory := stagnation_advisory(run):
        run["stagnation_advisory"] = advisory
    else:
        run.pop("stagnation_advisory", None)
    report.update(incumbent_fields(run))
    return intent_id


def incumbent_fields(run: dict) -> dict:
    if "settlement" not in run:
        return {}
    return {"working_incumbent_head": run["working_incumbent_head"],
            "candidate_disposition": run["settlement"]["candidate_disposition"]}


def verify_settled_incumbent(run: dict, report: dict) -> None:
    if not _store.is_optimization_loop(run):
        return
    settlement = run.get("settlement") or {}
    entering, _ = _store.incumbent_at(run, run["round"])
    candidate = run["node_states"]["root/execute"]["workspace_receipt"]["round_end_head"]
    advanced = settlement.get("candidate_disposition") == "advance_incumbent"
    incumbent = candidate if advanced else entering
    if (not incumbent or settlement.get("comparator_commit") != entering
            or settlement.get("working_incumbent_view") != run.get("working_incumbent_view")
            or (advanced and (run.get("working_incumbent_view") or {}).get("commit") != candidate)
            or settlement.get("measured_candidate") != candidate
            or run.get("working_incumbent_head") != incumbent or settlement.get("working_incumbent_head") != incumbent
            or any(report.get(k) != v for k, v in incumbent_fields(run).items())):
        raise ValueError("Acceptance differs from settled working incumbent")


def _save_settled(ctx: ExecContext, run: dict, intent_id: str | None) -> dict:
    persisted = _store.save_run_state(ctx.run_dir, run)
    if intent_id is not None:
        _workspace.clear_rollback_intent(ctx.run_dir, intent_id)
    if advisory := persisted.get("stagnation_advisory"):
        number = run["round"] if "settlement" in run else run["round"] - 1
        # The advisory is already available in the committed snapshot. Optional
        # event delivery cannot change the trial or its continuation decision.
        with suppress(OSError, ValueError):
            _events.append_event(ctx.run_dir, "stagnation_advisory", {"round": number, **advisory}, on_event=ctx.on_event)
    return persisted


def _can_auto_accept(
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    report: dict[str, Any],
    evidence_trust: dict[str, Any] | None,
) -> bool:
    if slice_metrics.budget_exceeded(run):
        return False
    if _store.is_optimization_loop(run) and report.get("candidate_disposition") != "advance_incumbent":
        return False
    acc = report.get("acceptance_command")
    if isinstance(acc, dict) and not acc.get("passed"):
        return False
    if report["all_reviews_approved"]:
        return True
    if not leaves or report["review_verdicts"] or evidence_trust is not None or "benchmark" in run["config"].get("loop", {}):
        return False
    return (
        all(row["status"] == "completed" for row in report["leaf_results"])
        and all("capability" not in leaf and bool(leaf.get("readonly_safe")) for leaf in leaves)
    )


def finish_round_or_loop(
    ctx: ExecContext,
    run: dict[str, Any],
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> dict[str, Any]:
    """Persist a new auto-revision round or the final acceptance state."""
    leaves = _store.bind_frozen_review_requirements(ctx.run_dir, run, complete=True)
    evidence_trust = _store.evaluate_run_evidence_trust(run)
    report = build_acceptance_report(
        ctx, run, leaves, evidence_trust=evidence_trust, preverified_captures=preverified_captures,
    )
    rejected = {row["node"] for row in report["review_verdicts"]
                if row["review_requirement"] == "required" and row["verdict"] == "request-changes"}
    stop = _store.read_stop_reason(ctx.run_dir, run)
    if stop is not None:
        return finalize_stopped(ctx.run_dir, run, stop, on_event=ctx.on_event)
    try:
        decision, carried = _round_decision(ctx, run, leaves, report, bool(rejected))
    except (OSError, ValueError, RecursionError) as error:
        return _end_failed_round(ctx, run, f"Invalid loop feedback: {error}")
    if ("benchmark" in run["config"].get("loop", {}) and decision not in
            {"continue", "target", "max_rounds", "ceiling_reached", "recurring_stall"}):
        detail = run["loop_feedback"].get("review_error")
        return _end_failed_round(ctx, run, f"{decision}: {detail}" if detail else decision)
    intent_id = None
    if _store.is_optimization_loop(run):
        try:
            intent_id = _settle_trial(ctx, run, report, preverified_captures)
        except (OSError, ValueError) as error:
            record_reconciliation(ctx, run, "root/execute", str(error))
            return _store.save_run_state(ctx.run_dir, run)
    metric_loop = "feedback_node" in run["config"].get("loop", {})
    review_only_no_producer = not metric_loop and bool(rejected) and not _has_revision_producer(run, leaves)
    if decision == "continue" and not report.get("retained_rejections") and not review_only_no_producer:
        notes = carried if metric_loop else _reviewer_rejection_notes(ctx, run, leaves, report, rejected)
        details = begin_next_round(run, source="loop-feedback" if metric_loop else "independent-reviewer", note=notes)
        persisted = _save_settled(ctx, run, intent_id)
        _events.append_event(ctx.run_dir, "round_started", details, on_event=ctx.on_event)
        return persisted
    final_gate = run["checkpoints"].get(profiles.FINAL_ACCEPT_GATE, {"mode": "human", "when": "after"})
    run["acceptance_report"] = report
    adoption_blocked = evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]
    if decision in ("max_rounds", "recurring_stall"):
        run["loop_stop_reason"] = decision
    if (final_gate["mode"] == "human" or rejected or not _can_auto_accept(run, leaves, report, evidence_trust)
            or adoption_blocked or decision in ("max_rounds", "recurring_stall")):
        _pause_final_acceptance(ctx, run, report, rejected=bool(rejected), evidence_trust=evidence_trust)
    else:
        run["status"] = "completed"
        run["pending_decision"] = None
        run["finished_at"] = now()
    persisted = _save_settled(ctx, run, intent_id)
    if run["status"] == "completed":
        _events.append_event(ctx.run_dir, "run_completed", {"round": run["round"], "auto_accepted": True}, on_event=ctx.on_event)
    return persisted


def _rejected_acceptance_reason(run: dict[str, Any], at_max: bool) -> str:
    if "feedback_node" not in run["config"].get("loop", {}) and not _has_revision_producer(run, run["leaves"]):
        return (
            "Independent review requested changes on a review-only workflow "
            "(no producer leaf to revise the candidate). Operator decision required."
        )
    limit = " and max_rounds was reached" if at_max else ""
    return f"Independent review requested changes{limit}. Operator decision required."


def _can_extend_budget(run: dict[str, Any], *, kind: str | None = None) -> bool:
    if "owner_clock" in run or "benchmark" in run["config"].get("loop", {}):
        return False
    budget = run["config"]["budget"]
    if kind == "budget_exhausted":
        if "tool_clock" in (run.get("admission") or {}):
            return False
        elapsed_ceil = math.ceil(float(run.get("execution_elapsed_seconds") or 0.0))
        return int(budget["wall_seconds"]) < profiles.MAX_WALL_SECONDS and elapsed_ceil < profiles.MAX_WALL_SECONDS
    if kind == "final_acceptance":
        return int(budget["max_rounds"]) < profiles.MAX_ROUNDS
    return True


def _with_extend_option(options: list[str], run: dict[str, Any], *, at_max: bool) -> list[str]:
    if not at_max or not _can_extend_budget(run, kind="final_acceptance") or "extend" in options:
        return options
    if "abort" in options:
        idx = options.index("abort")
        return [*options[:idx], "extend", *options[idx:]]
    return [*options, "extend"]


def _snapshot_has_rollback_head(
    snapshot: dict[str, Any],
    ws_paths: Sequence[str],
    *,
    is_live: bool = False,
) -> bool:
    node_states = snapshot.get("node_states")
    if not isinstance(node_states, dict):
        return False
    completed: list[tuple[int, dict[str, Any] | None]] = []
    for path in ws_paths:
        node = node_states.get(path)
        if not isinstance(node, dict) or node.get("status") != "completed":
            continue
        c_round = node.get("completed_round")
        if type(c_round) is not int or c_round < 1:
            return False
        receipt = node.get("workspace_receipt")
        completed.append((c_round, receipt if isinstance(receipt, dict) else None))
    if not completed or (not is_live and len(completed) != len(ws_paths)):
        return False
    max_round = max(c_round for c_round, _ in completed)
    if is_live and len(completed) < len(ws_paths):
        snap_round = snapshot.get("round")
        if type(snap_round) is not int or max_round != snap_round:
            return False
    latest = [receipt for c_round, receipt in completed if c_round == max_round]
    return all(
        receipt is not None
        and _workspace.verified_clean(receipt)
        and isinstance(receipt.get("round_end_head"), str)
        and bool(_workspace._HEX_HASH_RE.fullmatch(receipt["round_end_head"]))
        for receipt in latest
    )


def _can_rollback(run_dir: Path | None, run: dict[str, Any], *, kind: str) -> bool:
    if (
        kind not in ("final_acceptance", "node_checkpoint")
        or "benchmark" in run["config"].get("loop", {})
        or not run["config"].get("workspace_dir")
        or int(run["round"]) >= int(run["config"]["budget"]["max_rounds"])
    ):
        return False
    ws_paths = [leaf["path"] for leaf in run.get("leaves", ()) if _workspace.workspace_authorized(run["config"], leaf)]
    if not ws_paths:
        return False
    if _snapshot_has_rollback_head(run, ws_paths, is_live=True):
        return True
    try:
        resolved = _store.resolve_round_history(run_dir, run) if run_dir is not None else run
    except ValueError:
        return False
    return any(
        isinstance(entry, dict)
        and entry.get("partial") is not True
        and _snapshot_has_rollback_head(entry, ws_paths, is_live=False)
        for entry in resolved.get("round_history", ())
    )


def _with_rollback_option(
    options: list[str], run_dir: Path | None, run: dict[str, Any], *, kind: str,
) -> list[str]:
    if "rollback" in options or not _can_rollback(run_dir, run, kind=kind):
        return options
    if "abort" in options:
        idx = options.index("abort")
        return [*options[:idx], "rollback", *options[idx:]]
    return [*options, "rollback"]


def _acceptance_gate_reason(
    run: dict[str, Any], report: dict[str, Any], *, rejected: bool, at_max: bool,
) -> str:
    acc = report.get("acceptance_command")
    if retained := report.get("retained_rejections"):
        return f"Required review requested changes outside the revision scope: {', '.join(retained)}. Operator decision required."
    if rejected:
        return _rejected_acceptance_reason(run, at_max)
    if isinstance(acc, dict) and not acc.get("passed"):
        details = "; ".join(f"{item['node']}={item['reason']}" for item in acc.get("checks", ()) if not item.get("passed"))
        return f"Host acceptance_command did not pass ({details or 'failed'}). Operator decision required."
    if not report["all_reviews_approved"]:
        if not report["review_verdicts"]:
            return "All workflow nodes completed (no reviewer leaf declared); ready for operator acceptance."
        return "Required reviewer approval is missing. Operator acceptance required."
    return "All workflow nodes completed; ready for final human acceptance."


def _final_acceptance_reason_and_options(
    run: dict[str, Any],
    report: dict[str, Any],
    *,
    rejected: bool,
    evidence_trust: dict[str, Any] | None,
) -> tuple[str, list[str]]:
    at_max = "benchmark_sha256" in run or run["round"] >= run["config"]["budget"]["max_rounds"]
    failure = _receipt_failure(report)
    if evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]:
        reason = (
            f"Measured-adoption review retained evidence_trust_level={evidence_trust['evidence_trust_level']} "
            f"(measured_adoption_eligible=false); {evidence_trust['reason']}"
        )
        base = ["abort"] if at_max else ["revise", "abort"]
        return (f"{failure}. {reason}" if failure else reason), _with_extend_option(base, run, at_max=at_max)
    if failure is not None:
        base = ["abort"] if at_max else ["revise", "abort"]
        return failure, _with_extend_option(base, run, at_max=at_max)
    if evidence_trust is not None and not report["all_reviews_approved"]:
        base = ["abort"] if at_max else ["revise", "abort"]
        return "Measured-adoption acceptance requires independent reviewer approval.", _with_extend_option(base, run, at_max=at_max)
    if run.get("loop_stop_reason") == "recurring_stall":
        return "Verified stall. Diagnostic authorization or time is exhausted. Further work needs a fresh grant.", ["approve", "abort"]
    if run.get("loop_stop_reason") == "max_rounds" and not rejected:
        options = _with_extend_option(["approve", "abort"], run, at_max=at_max)
        if "extend" in options:
            text = "Round budget exhausted. Review the completed evidence. Extend max_rounds or approve/abort."
        else:
            text = "Round budget exhausted. Review the completed evidence and approve or abort."
        return text, options
    reason = _acceptance_gate_reason(run, report, rejected=rejected, at_max=at_max)
    if slice_metrics.budget_exceeded(run):
        reason = "Binding slice budget exceeded or unavailable. Approval requires --waive-slice-budget REASON."
    options = ["approve", "abort"] if at_max else ["approve", "revise", "abort"]
    return reason, _with_extend_option(options, run, at_max=at_max)


def _pause_final_acceptance(
    ctx: ExecContext,
    run: dict[str, Any],
    report: dict[str, Any],
    *,
    rejected: bool,
    evidence_trust: dict[str, Any] | None = None,
) -> None:
    run["status"] = "awaiting_acceptance"
    reason, options = _final_acceptance_reason_and_options(
        run, report, rejected=rejected, evidence_trust=evidence_trust
    )
    options = _with_rollback_option(options, ctx.run_dir, run, kind="final_acceptance")
    expires_epoch, expires_iso = checkpoint_expiry(run, ctx.clock)
    decision_id = new_decision_id(run, profiles.FINAL_ACCEPT_GATE, "after")
    pending: dict[str, Any] = {
        "decision_id": decision_id,
        "kind": "final_acceptance",
        "node": profiles.FINAL_ACCEPT_GATE,
        "short_node": profiles.FINAL_ACCEPT_GATE,
        "phase": "after",
        "round": run["round"],
        "role": "operator",
        "summary": reason,
        "all_reviews_approved": report["all_reviews_approved"],
        **incumbent_fields(run),
        "expires_at": expires_iso,
        "expires_at_epoch": expires_epoch,
        "options": options,
    }
    if evidence_trust is not None:
        pending["review_stage"] = evidence_trust["review_stage"]
        pending["evidence_trust_level"] = evidence_trust["evidence_trust_level"]
        pending["measured_adoption_eligible"] = bool(evidence_trust["measured_adoption_eligible"])
        pending["measured_adoption_status"] = evidence_trust["measured_adoption_status"]
    run["pending_decision"] = pending
    _events.append_event(
        ctx.run_dir,
        "checkpoint_waiting",
        {
            "kind": "final_acceptance",
            "node": profiles.FINAL_ACCEPT_GATE,
            "short_node": profiles.FINAL_ACCEPT_GATE,
            "phase": "after",
            "round": run["round"],
            "decision_id": decision_id,
            "all_reviews_approved": report["all_reviews_approved"],
            **incumbent_fields(run),
            "options": options,
            "summary": reason,
        },
        on_event=ctx.on_event,
    )


def _quota_pause_fields(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    nstate: dict[str, Any],
) -> tuple[str, list[str], dict[str, Any]]:
    path = leaf["path"]
    raw_diag = nstate.get("failure_diagnostic")
    diag: dict[str, Any] = raw_diag if isinstance(raw_diag, dict) else {}
    override = _provenance.verified_leaf_fallback_decision(
        run, path, target_round=run.get("round"), run_dir=ctx.run_dir,
    )
    if override is not None:
        backend, model = override["backend"], override["model"]
    else:
        decl_backend, decl_model = _provenance.declared_leaf_binding(ctx.run_dir, run, path)
        backend = decl_backend or (diag.get("backend") if isinstance(diag.get("backend"), str) else None)
        model = decl_model if decl_backend is not None else (diag.get("model") if isinstance(diag.get("model"), str) else None)
    raw_excerpt = diag.get("excerpt")
    excerpt = raw_excerpt if isinstance(raw_excerpt, str) and raw_excerpt.strip() else nstate.get("summary")
    raw_signal = diag.get("signal")
    signal = raw_signal if isinstance(raw_signal, str) else None
    backend_label = f"{backend}:{model}" if backend and model else (backend or "provider")
    if "owner_clock" in run:
        summary = (
            f"Leaf {leaf['short_path']} paused due to provider quota exhaustion on {backend_label} "
            f"({excerpt or 'provider quota exhausted'}). Abort this owner-backed run and start a fresh run."
        )
        options = ["abort"]
    else:
        summary = (
            f"Leaf {leaf['short_path']} paused due to provider quota exhaustion on {backend_label} "
            f"({excerpt or 'provider quota exhausted'}). Use 'decide <run_id> retry' (or pass --fallback-backend) or 'abort'."
        )
        options = ["retry", "abort"]
    extra: dict[str, Any] = {
        "failure_kind": _provenance.QUOTA_DECISION_KIND,
        "exhausted_backend": backend,
        "exhausted_model": model,
        "diagnostic_excerpt": excerpt,
        "failure_signal": signal,
    }
    return summary, options, extra


def _pause_summary_and_options(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    kind: str,
    phase: str,
) -> tuple[str, list[str], dict[str, Any]]:
    nstate = run["node_states"][leaf["path"]]
    if kind == _provenance.QUOTA_DECISION_KIND:
        return _quota_pause_fields(ctx, run, leaf, nstate)
    if kind == "workspace_handoff_required":
        summary = (
            f"Leaf {leaf['short_path']} (role={leaf['role']}) requests workspace write/shell/network permissions "
            "beyond read-only Autopilot execution. Abort this run and obtain authorization through the project's "
            "development workflow before executing that leaf."
        )
        options = ["abort"]
    elif kind == "budget_exhausted":
        if _can_extend_budget(run, kind="budget_exhausted"):
            summary = f"{run['stop_reason']}. Use 'decide <run_id> extend --wall-seconds N' to continue or abort."
            options = ["extend", "abort"]
        else:
            summary = f"{run['stop_reason']}. Further work requires a fresh wall grant."
            options = ["abort"]
    elif kind == "external_action":
        summary = f"Approve the external action by {leaf['path']} for round {run['round']}."
        options = ["approve", "abort"]
    elif phase == "before":
        summary = f"Human checkpoint before node {leaf['short_path']} (role={leaf['role']}, round {run['round']})."
        options = ["approve", "revise", "abort"]
    else:
        summary = f"Human checkpoint after node {leaf['short_path']}: {nstate.get('summary') or '(completed)'}"
        options = ["approve", "abort"] if run["round"] >= run["config"]["budget"]["max_rounds"] else ["approve", "revise", "abort"]
    return summary, options, {}


def pause_at_leaf(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    kind: str,
    phase: str,
) -> None:
    nstate = run["node_states"][leaf["path"]]
    run["status"] = "awaiting_decision"
    summary, options, extra_fields = _pause_summary_and_options(ctx, run, leaf, kind, phase)
    expires_epoch, expires_iso = checkpoint_expiry(run, ctx.clock)
    decision_id = new_decision_id(run, leaf["path"], phase)
    action_fields = {}
    if kind == "external_action":
        action = tool_nodes.request(ctx.state, run, leaf, decision_id)
        action_fields = {"action": action["binding"]["request"], "action_sha256": action_digest(action)}
        decision_id = canonical_sha256([decision_id, action_fields["action_sha256"]])[:16]
    if phase == "after" and "benchmark" in run["config"].get("loop", {}):
        options = [v for v in options if v != "revise"]
    options = _with_rollback_option(options, ctx.run_dir, run, kind=kind)
    run["pending_decision"] = {
        "decision_id": decision_id,
        "kind": kind,
        "node": leaf["path"],
        "short_node": leaf["short_path"],
        "phase": phase,
        "round": run["round"],
        "role": leaf["role"],
        "summary": summary,
        "verdict": nstate.get("verdict"),
        **action_fields,
        **extra_fields,
        "agent_run_id": nstate.get("last_run_id"),
        "input_digest": nstate.get("last_input_digest"),
        "expires_at": expires_iso,
        "expires_at_epoch": expires_epoch,
        "options": options,
    }
    if kind == _provenance.QUOTA_DECISION_KIND:
        _events.append_event(
            ctx.run_dir,
            _provenance.QUOTA_PAUSE_EVENT,
            {
                "node": leaf["path"],
                "short_node": leaf["short_path"],
                "round": run["round"],
                "decision_id": decision_id,
                "exhausted_backend": extra_fields.get("exhausted_backend"),
                "exhausted_model": extra_fields.get("exhausted_model"),
                "failure_signal": extra_fields.get("failure_signal"),
                "diagnostic_excerpt": extra_fields.get("diagnostic_excerpt"),
                "options": options,
            },
            on_event=ctx.on_event,
        )
    _events.append_event(
        ctx.run_dir,
        "checkpoint_waiting",
        {
            "kind": kind,
            "node": leaf["path"],
            "short_node": leaf["short_path"],
            "phase": phase,
            "round": run["round"],
            "decision_id": decision_id,
            "options": options,
            "summary": summary,
        },
        on_event=ctx.on_event,
    )


def checkpoint_still_gates_pending(pending: dict[str, Any], spec: dict[str, str]) -> bool:
    if spec["mode"] != "human":
        return False
    if pending["kind"] == "final_acceptance":
        return True
    return spec["when"] in (pending["phase"], "both")


def _completed_node_checkpoint_scope(
    run: dict[str, Any],
    canonical: str,
    node_state: dict[str, Any],
    spec: dict[str, str],
) -> str:
    pending = run.get("pending_decision")
    if isinstance(pending, dict) and pending.get("node") == canonical and pending.get("phase") == "after":
        return "current_round"
    completed_round = int(node_state.get("completed_round") or run["round"])
    if int(node_state.get("after_approved_round", 0)) >= completed_round:
        return "next_round"
    if spec["when"] in ("after", "both"):
        cursor = int(run.get("cursor", 0))
        leaf_idx = next((idx for idx, item in enumerate(run["leaves"]) if item["path"] == canonical), -1)
        if leaf_idx >= cursor:
            return "current_round"
    return "next_round"


def checkpoint_scope(run: dict[str, Any], canonical: str, spec: dict[str, str]) -> str:
    if canonical == profiles.FINAL_ACCEPT_GATE:
        return "current_round"
    node_state = run["node_states"][canonical]
    node_status = node_state["status"]
    if node_status == "dispatched":
        return "next_round" if spec["when"] == "before" else "current_round"
    if node_status == "completed":
        return _completed_node_checkpoint_scope(run, canonical, node_state, spec)
    return "current_round"


def _approve_node_checkpoint(ctx: ExecContext, run: dict) -> None:
    pending = run["pending_decision"]
    path = pending["node"]
    node = run["node_states"][path]
    if pending["phase"] == "before":
        node["before_approved_round"] = run["round"]
    else:
        leaf = next((item for item in run["leaves"] if item["path"] == path), None)
        if leaf is None:
            raise ValueError(f"Checkpoint leaf {path} is missing from the admitted run")
        result = _acceptance_leaf_row(ctx, run, leaf)
        if result["status"] != "completed":
            raise ValueError(result["summary"])
        node["after_approved_round"] = int(node.get("completed_round") or run["round"])
        sync_cursor(run)
    run["pending_decision"] = None
    run["status"] = "running"


def release_pending_checkpoint_if_unblocked(
    ctx: ExecContext,
    run: dict[str, Any],
    canonical: str,
    spec: dict[str, str],
    edit: CheckpointOptions,
) -> bool:
    leaves = _store.bind_frozen_review_requirements(ctx.run_dir, run, complete=canonical == profiles.FINAL_ACCEPT_GATE)
    pending = run.get("pending_decision")
    if (
        not isinstance(pending, dict)
        or pending.get("kind") not in ("node_checkpoint", "final_acceptance")
        or pending.get("node") != canonical
        or checkpoint_still_gates_pending(pending, spec)
    ):
        return False
    if _workspace.has_pending_rollback_intent(ctx.run_dir, str(pending["decision_id"])):
        raise AutopilotConflictError(
            f"Pending rollback intent exists for decision {pending['decision_id']!r}; "
            "retry the interrupted 'rollback' decision or 'abort' the run"
        )
    def require_release_id():
        if edit.require_release_id and edit.expected_decision_id != pending["decision_id"]:
            raise AutopilotConflictError(
                f"Review the current decision card and append its decision_id {pending['decision_id']} to the edit"
            )

    if pending["kind"] == "node_checkpoint":
        require_release_id()
        _approve_node_checkpoint(ctx, run)
        return True
    evidence_trust = _store.evaluate_run_evidence_trust(run)
    report = build_acceptance_report(
        ctx, run, leaves, evidence_trust=evidence_trust, preverified_captures=ctx.preverified_captures,
    )
    run["acceptance_report"] = report
    adoption_blocked = evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]
    exhausted = run.get("loop_stop_reason") in ("max_rounds", "recurring_stall")
    if _can_auto_accept(run, leaves, report, evidence_trust) and not adoption_blocked and not exhausted:
        require_release_id()
        run["pending_decision"] = None
        run["status"] = "running"
        return True
    rejected = any(
        row["review_requirement"] == "required" and row["verdict"] == "request-changes"
        for row in report["review_verdicts"]
    )
    reason, options = _final_acceptance_reason_and_options(
        run, report, rejected=rejected, evidence_trust=evidence_trust
    )
    options = _with_rollback_option(options, ctx.run_dir, run, kind="final_acceptance")
    pending.update(summary=reason, options=options, all_reviews_approved=report["all_reviews_approved"])
    return False


def _normalize_fallback_request(
    action: str,
    fallback_backend: str | None,
    fallback_model: str | None,
) -> tuple[str | None, str | None]:
    if action != "retry" and (fallback_backend is not None or fallback_model is not None):
        raise ValueError("fallback_backend and fallback_model overrides are only supported with action='retry'")
    if fallback_backend is None:
        if fallback_model is not None:
            raise ValueError("--fallback-model requires --fallback-backend")
        return None, None
    if not isinstance(fallback_backend, str) or not fallback_backend.strip() or "\x00" in fallback_backend:
        raise ValueError("fallback_backend must be a non-empty backend name")
    norm_backend = fallback_backend.strip()
    if len(norm_backend) > 64:
        raise ValueError("fallback_backend exceeds 64 characters")
    if fallback_model is None:
        return norm_backend, None
    if not isinstance(fallback_model, str) or not fallback_model.strip() or any(ch in fallback_model for ch in ("\r", "\n", "\x00")):
        raise ValueError("fallback_model must be a non-empty single-line model identifier")
    norm_model = fallback_model.strip()
    if len(norm_model) > 256:
        raise ValueError("fallback_model exceeds 256 characters")
    return norm_backend, norm_model


def _normalize_extend_overrides(
    action: str, wall_seconds: int | None, max_rounds: int | None,
) -> tuple[int | None, int | None]:
    if action != "extend" and (wall_seconds is not None or max_rounds is not None):
        raise ValueError("wall_seconds and max_rounds overrides are only supported with action='extend'")
    if action != "extend":
        return None, None
    if wall_seconds is None and max_rounds is None:
        raise ValueError("Action 'extend' requires at least one of --wall-seconds or --max-rounds")
    norm_wall = (
        profiles._require_int_range(wall_seconds, "budget.wall_seconds", 10, profiles.MAX_WALL_SECONDS)
        if wall_seconds is not None
        else None
    )
    norm_rounds = (
        profiles._require_int_range(max_rounds, "budget.max_rounds", 1, profiles.MAX_ROUNDS)
        if max_rounds is not None
        else None
    )
    return norm_wall, norm_rounds


def _normalize_rollback_target(
    action: str, to_round: int | None, blockers: Sequence[str] | None,
) -> int | None:
    if action != "rollback":
        if to_round is not None:
            raise ValueError("to_round is only supported with action='rollback'")
        return None
    if type(to_round) is not int or to_round < 1:
        raise ValueError("Action 'rollback' requires --to-round as an integer >= 1")
    if blockers:
        raise ValueError("carryover_blockers is not supported with action='rollback'")
    return to_round


@dataclass(frozen=True)
class DecisionRequest:
    action: str
    note: str | None
    carryover_blockers: tuple[str, ...]
    wall_seconds: int | None = None
    max_rounds: int | None = None
    to_round: int | None = None
    fallback_backend: str | None = None
    fallback_model: str | None = None
    slice_budget_waiver: str | None = None

    @classmethod
    def from_options(
        cls,
        action: str,
        options: DecisionOptions,
        blockers: Sequence[str] | None = None,
    ) -> DecisionRequest:
        if action not in ("approve", "revise", "abort", "extend", "rollback", "retry"):
            raise ValueError("Decision action must be 'approve', 'revise', 'abort', 'extend', 'rollback', or 'retry'")
        norm_wall, norm_rounds = _normalize_extend_overrides(action, options.wall_seconds, options.max_rounds)
        norm_to_round = _normalize_rollback_target(action, options.to_round, blockers)
        norm_backend, norm_model = _normalize_fallback_request(
            action, options.fallback_backend, options.fallback_model,
        )
        cleaned = (options.note.strip() or None) if isinstance(options.note, str) else None
        if cleaned and len(cleaned) > 16_384:
            raise ValueError("Decision note exceeds 16384 characters")
        ids = tuple(sorted({item.strip() for item in blockers or () if isinstance(item, str) and item.strip()}))
        if len(ids) > profiles.MAX_CARRYOVER_BLOCKERS or any(len(item) > 256 for item in ids):
            raise ValueError("Decision carryover blocker IDs exceed their count or length limit")
        waiver = options.slice_budget_waiver
        if waiver is not None:
            if action != "approve" or not isinstance(waiver, str) or not waiver.strip() or len(waiver) > 4096:
                raise ValueError("--waive-slice-budget requires approve and a nonempty reason up to 4096 characters")
            waiver = waiver.strip()
        return cls(action, cleaned, ids, norm_wall, norm_rounds, norm_to_round, norm_backend, norm_model, waiver)

    def require_match(self, entry: dict) -> None:
        conflict = f"Conflicting request for committed decision_id {entry['decision_id']!r}"
        if entry["action"] == "revise" and "carryover_blockers" not in entry:
            raise ValueError(f"{conflict}. The original revision has no recorded carryover selection")
        if (
            self.action,
            self.note,
            list(self.carryover_blockers),
            self.wall_seconds,
            self.max_rounds,
            self.to_round,
            self.fallback_backend,
            self.fallback_model,
            self.slice_budget_waiver,
        ) != (
            entry["action"],
            entry.get("note"),
            entry.get("carryover_blockers", []),
            entry.get("wall_seconds"),
            entry.get("max_rounds"),
            entry.get("to_round"),
            entry.get("fallback_backend"),
            entry.get("fallback_model"),
            entry.get("slice_budget_waiver"),
        ):
            raise ValueError(conflict)


def apply_final_decision(
    ctx: ExecContext,
    run: dict,
    request: DecisionRequest,
    leaves: Sequence[dict],
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> tuple[str, dict]:
    action, note = request.action, request.note
    if action == "approve":
        evidence_trust = _store.evaluate_run_evidence_trust(run)
        report = build_acceptance_report(
            ctx, run, leaves, evidence_trust=evidence_trust, preverified_captures=preverified_captures,
        )
        failure = _receipt_failure(report)
        if evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]:
            reason = (
                f"Cannot approve measured-adoption acceptance (tier={evidence_trust['tier']}, "
                f"evidence_trust_level={evidence_trust['evidence_trust_level']!r}, "
                f"measured_adoption_eligible=false, status={evidence_trust['measured_adoption_status']!r}): "
                f"{evidence_trust['reason']}"
            )
            raise ValueError(f"{failure}. {reason}" if failure else reason)
        if failure is not None:
            raise ValueError(failure)
        if evidence_trust is not None and not report["all_reviews_approved"]:
            raise ValueError("Cannot approve measured-adoption acceptance without independent reviewer approval")
        if slice_metrics.budget_exceeded(run) and not request.slice_budget_waiver:
            raise ValueError("Binding slice budget exceeded or unavailable. Approval requires --waive-slice-budget REASON")
        verify_settled_incumbent(run, report)
        run["acceptance_report"] = report
        run["status"] = "completed"
        run["acceptance_note"] = note
        run["pending_decision"] = None
        run["finished_at"] = now()
        return "run_completed", {"round": run["round"], "auto_accepted": False, "note": note}
    if note is None:
        raise ValueError("Action 'revise' requires a non-empty --note describing what to change")
    if run["round"] >= run["config"]["budget"]["max_rounds"]:
        raise ValueError("Cannot start another revision round: budget.max_rounds reached")
    run["pending_decision"] = None
    run["status"] = "running"
    details = begin_next_round(
        run,
        source="operator-acceptance",
        note=note,
        carryover_blockers=request.carryover_blockers,
    )
    return "round_started", details


def apply_node_decision(ctx: ExecContext, run: dict, request: DecisionRequest) -> tuple[str, dict[str, Any]] | None:
    pending = run["pending_decision"]
    target_path = pending["node"]
    nstate = run["node_states"][target_path]
    note = request.note
    if request.action == "approve":
        if pending["kind"] == "external_action":
            leaf = next(item for item in run["leaves"] if item["path"] == target_path)
            tool_nodes.verify_grant(ctx.run_dir, run)
            action = tool_nodes.request(ctx.state, run, leaf, pending["decision_id"])
            if action_digest(action) != pending["action_sha256"] or action["binding"]["request"] != pending["action"]:
                raise ValueError("External action differs from the displayed decision")
        _approve_node_checkpoint(ctx, run)
        if note is not None:
            run["feedback_notes"].append({"round": run["round"], "source": "operator-checkpoint", "note": note})
        return None
    if note is None:
        raise ValueError("Action 'revise' requires a non-empty --note describing what to adjust")
    source = f"operator-revise:{pending['short_node']}"
    event = None
    if pending["phase"] == "before":
        run["feedback_notes"].append({"round": run["round"], "source": source, "note": note})
        nstate["before_approved_round"] = run["round"]
    else:
        if run["round"] >= run["config"]["budget"]["max_rounds"]:
            raise ValueError("Cannot re-run node after revision: budget.max_rounds reached")
        carried = _select_carryover_blockers(run, request.carryover_blockers)
        _archive_round(run, revised_node=pending["short_node"])
        run["round"] += 1
        run["acceptance_report"] = None
        run["host_check_receipts"] = []
        run["advisory_blocker_handoffs"] = carried
        run["feedback_notes"].append({"round": run["round"], "source": source, "note": note})
        _store.reset_node_outcome(nstate)
        if isinstance(run.get("leaf_backend_overrides"), dict):
            run["leaf_backend_overrides"].pop(target_path, None)
        nstate["before_approved_round"] = run["round"]
        target_idx = next((idx for idx, item in enumerate(run["leaves"]) if item["path"] == target_path), 0)
        run["cursor"] = min(int(run.get("cursor", 0)), target_idx)
        event = "round_started", _round_started_details(run, source, note)
    run["pending_decision"] = None
    run["status"] = "running"
    return event


def _validated_budget_extension(
    run: dict[str, Any], request: DecisionRequest, kind: str,
) -> tuple[dict[str, int], dict[str, int]]:
    budget = run["config"]["budget"]
    elapsed_ceil = math.ceil(float(run.get("execution_elapsed_seconds") or 0.0))
    if request.wall_seconds is not None and "tool_clock" in (run.get("admission") or {}):
        raise ValueError("Cannot extend wall_seconds on a run with a frozen tool grant; start a fresh run")
    if request.wall_seconds is not None and request.wall_seconds <= max(int(budget["wall_seconds"]), elapsed_ceil):
        raise ValueError(
            f"wall_seconds ({request.wall_seconds}) must exceed current budget ({budget['wall_seconds']}) and elapsed ({elapsed_ceil})"
        )
    if request.max_rounds is not None and request.max_rounds <= max(int(budget["max_rounds"]), int(run["round"])):
        raise ValueError(
            f"max_rounds ({request.max_rounds}) must exceed current budget ({budget['max_rounds']}) and round ({run['round']})"
        )
    if kind == "budget_exhausted" and request.wall_seconds is None:
        raise ValueError("Extending a budget_exhausted checkpoint requires --wall-seconds")
    if kind == "final_acceptance" and request.max_rounds is None:
        raise ValueError("Extending a final_acceptance checkpoint requires --max-rounds")
    previous_budget = {"wall_seconds": int(budget["wall_seconds"]), "max_rounds": int(budget["max_rounds"])}
    updated_budget = {
        "wall_seconds": request.wall_seconds if request.wall_seconds is not None else int(budget["wall_seconds"]),
        "max_rounds": request.max_rounds if request.max_rounds is not None else int(budget["max_rounds"]),
    }
    return previous_budget, updated_budget


def _commit_budget_fields(run: dict[str, Any], request: DecisionRequest) -> None:
    budget = run["config"]["budget"]
    # Snapshot pre-extension budget for any legacy historical nodes/events lacking dispatch_budget.
    pre_snapshot = {
        "wall_seconds": int(budget["wall_seconds"]),
        "max_rounds": int(budget["max_rounds"]),
        **({"defaulted_fields": list(budget["defaulted_fields"])} if isinstance(budget.get("defaulted_fields"), list) else {}),
    }
    admission = run.setdefault("admission", {})
    if isinstance(admission, dict) and "initial_budget" not in admission:
        admission["initial_budget"] = dict(pre_snapshot)
    for node in (run.get("node_states") or {}).values():
        if isinstance(node, dict) and node.get("attempts") and "dispatch_budget" not in node:
            node["dispatch_budget"] = dict(pre_snapshot)
    defaulted = list(budget["defaulted_fields"]) if isinstance(budget.get("defaulted_fields"), list) else None
    for key, new_val in (("wall_seconds", request.wall_seconds), ("max_rounds", request.max_rounds)):
        if new_val is not None:
            budget[key] = new_val
            if defaulted is not None and key in defaulted:
                defaulted.remove(key)
    if defaulted is not None:
        budget["defaulted_fields"] = defaulted


def _apply_wall_budget_extension(
    run: dict[str, Any],
    request: DecisionRequest,
    leaves: Sequence[dict[str, Any]],
    budgets: tuple[dict[str, int], dict[str, int]],
) -> tuple[str, dict[str, Any]]:
    previous_budget, updated_budget = budgets
    if request.carryover_blockers:
        raise ValueError("carryover_blockers is not supported when extending a mid-round budget_exhausted pause")
    _commit_budget_fields(run, request)
    reopened_leaves: list[str] = []
    for leaf in leaves:
        nstate = run["node_states"][leaf["path"]]
        if nstate["status"] == "cancelled" or (
            nstate["status"] == "failed" and nstate.get("timeout_reason") == "wall_timeout"
        ):
            _store.reset_node_outcome(nstate)
            nstate.pop("timeout_grant", None)
            reopened_leaves.append(leaf["path"])
    if request.note is not None:
        run["feedback_notes"].append({"round": run["round"], "source": "operator-extend", "note": request.note})
    run["pending_decision"] = None
    run["stop_reason"] = None
    run["finished_at"] = None
    run["status"] = "running"
    sync_cursor(run)
    return "budget_extended", {
        "round": run["round"],
        "previous_budget": previous_budget,
        "updated_budget": updated_budget,
        "reopened_leaves": reopened_leaves,
        "note": request.note,
    }


def _apply_round_budget_extension(
    ctx: ExecContext,
    run: dict[str, Any],
    request: DecisionRequest,
    leaves: Sequence[dict[str, Any]],
    *,
    preverified_captures: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    previous_budget, updated_budget = _validated_budget_extension(run, request, "final_acceptance")
    # Validate carryover blocker IDs BEFORE mutating budget or decision state.
    _select_carryover_blockers(run, request.carryover_blockers)
    if request.note is not None:
        source, effective_note = "operator-extend", request.note
    else:
        evidence_trust = _store.evaluate_run_evidence_trust(run)
        report = build_acceptance_report(
            ctx, run, leaves, evidence_trust=evidence_trust, preverified_captures=preverified_captures,
        )
        rejected = {
            row["node"] for row in report["review_verdicts"]
            if row["review_requirement"] == "required" and row["verdict"] == "request-changes"
        }
        if not rejected:
            raise ValueError("Action 'extend' at final_acceptance requires --note when no reviewer requested changes")
        source = "independent-reviewer"
        effective_note = _reviewer_rejection_notes(ctx, run, leaves, report, rejected)
    _commit_budget_fields(run, request)
    run["pending_decision"] = None
    run["stop_reason"] = None
    run.pop("loop_stop_reason", None)
    run["status"] = "running"
    details = begin_next_round(
        run,
        source=source,
        note=effective_note,
        carryover_blockers=request.carryover_blockers,
    )
    return "round_started", {**details, "previous_budget": previous_budget, "updated_budget": updated_budget}


def _apply_budget_extension(
    ctx: ExecContext,
    run: dict[str, Any],
    request: DecisionRequest,
    leaves: Sequence[dict[str, Any]],
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> tuple[str, dict[str, Any]]:
    pending = run["pending_decision"]
    kind = pending["kind"]
    if kind not in ("budget_exhausted", "final_acceptance"):
        raise ValueError("Action 'extend' is only supported on budget_exhausted or final_acceptance checkpoints")
    if "extend" not in (pending.get("options") or ()):
        raise ValueError("Action 'extend' is not offered for this checkpoint")
    if not _can_extend_budget(run, kind=kind):
        raise ValueError("Cannot extend this Autopilot run's budget; start a fresh run with a new grant")
    if kind == "final_acceptance" and int(run["round"]) < int(run["config"]["budget"]["max_rounds"]):
        raise ValueError("Action 'extend' at final_acceptance is only available once budget.max_rounds is reached")
    if kind == "budget_exhausted":
        budgets = _validated_budget_extension(run, request, kind)
        return _apply_wall_budget_extension(run, request, leaves, budgets)
    return _apply_round_budget_extension(
        ctx, run, request, leaves, preverified_captures=preverified_captures,
    )


def _locate_rollback_snapshot(ctx: ExecContext, run: dict[str, Any], to_round: int) -> dict[str, Any]:
    from_round = int(run["round"])
    if to_round < 1 or to_round > from_round:
        raise ValueError(f"Invalid --to-round {to_round}: must be between 1 and current round {from_round}")
    if to_round == from_round:
        return run
    resolved = _store.resolve_round_history(ctx.run_dir, run)
    matches = [
        entry
        for entry in resolved.get("round_history", ())
        if isinstance(entry, dict) and entry.get("round") == to_round and entry.get("partial") is not True
    ]
    if not matches:
        raise ValueError(f"No completed non-partial archived snapshot exists for round {to_round}")
    return matches[-1]


@dataclass(frozen=True)
class _VerifiedRollbackCapture:
    leaf: dict[str, Any]
    completed_round: int
    agent_run_id: str
    receipt: dict[str, Any]
    workspace_identity: dict[str, Any]


@dataclass(frozen=True)
class _VerifiedRollbackTarget:
    target_head: str
    view: dict | None
    workspace_identity: dict[str, Any]


def _validate_sealed_workspace_identity(
    receipt: dict[str, Any],
    run: dict[str, Any],
    workspace: Path,
    leaf_path: str,
) -> dict[str, Any]:
    sealed = receipt.get("workspace_identity")
    if not isinstance(sealed, dict) or not isinstance(sealed.get("path"), str) or not sealed["path"]:
        raise ValueError(f"Sealed workspace receipt for {leaf_path} is missing a valid workspace_identity")
    if os.name == "posix" and (type(sealed.get("st_dev")) is not int or type(sealed.get("st_ino")) is not int):
        raise ValueError(f"Sealed workspace receipt for {leaf_path} is missing POSIX device/inode identity")
    initial_ctx = run.get("initial_context")
    if isinstance(initial_ctx, dict) and "workspace_identity" in initial_ctx:
        state_ident = initial_ctx["workspace_identity"]
        if not isinstance(state_ident, dict) or state_ident != sealed:
            raise ValueError(f"Run initial_context workspace_identity disagrees with sealed capture for {leaf_path}")
    _workspace.verify_workspace_identity(workspace, expected=sealed, check_git_root=True)
    return dict(sealed)


def _leaf_completed_seqs_for_round(run_dir: Path, run_id: str, round_num: int) -> dict[tuple[str, str], list[int]]:
    seqs: dict[tuple[str, str], list[int]] = {}
    events_path = _events._events_path(run_dir)
    if not events_path.exists():
        return seqs
    for event in _events._iter_events(events_path):
        if event.get("run_id", run_dir.name) != run_id or event.get("event") != "leaf_completed":
            continue
        details = event.get("details")
        seq = event.get("seq")
        if (
            not isinstance(details, dict)
            or type(seq) is not int
            or details.get("round") != round_num
            or not isinstance(details.get("node"), str)
            or not isinstance(details.get("agent_run_id"), str)
        ):
            continue
        seqs.setdefault((details["node"], details["agent_run_id"]), []).append(seq)
    return seqs


def _select_final_same_round_capture(
    ctx: ExecContext,
    run: dict[str, Any],
    captures: list[_VerifiedRollbackCapture],
    round_num: int,
) -> _VerifiedRollbackCapture:
    if len(captures) == 1:
        return captures[0]
    seqs_by_key = _leaf_completed_seqs_for_round(ctx.run_dir, str(run["run_id"]), round_num)
    ordered: list[tuple[int, _VerifiedRollbackCapture]] = []
    seen_seqs: set[int] = set()
    for cap in captures:
        matches = seqs_by_key.get((cap.leaf["path"], cap.agent_run_id), [])
        if len(matches) != 1 or matches[0] in seen_seqs:
            raise ValueError(
                f"Cannot determine unambiguous execution order for workspace leaf {cap.leaf['path']} in round {round_num}"
            )
        seen_seqs.add(matches[0])
        ordered.append((matches[0], cap))
    ordered.sort(key=lambda item: item[0])
    chain = [cap for _, cap in ordered]
    for prev, curr in itertools.pairwise(chain):
        prev_end = prev.receipt.get("round_end_head")
        curr_start = curr.receipt.get("round_start_head")
        if prev_end != curr_start:
            raise ValueError(
                f"Unlinked multi-leaf workspace chain in round {round_num}: "
                f"{prev.leaf['path']} ended at {prev_end!r} but {curr.leaf['path']} started at {curr_start!r}"
            )
    return chain[-1]


def _collect_completed_ws_entries(
    snapshot: dict[str, Any],
    run: dict[str, Any],
    ws_leaves: Sequence[dict[str, Any]],
    to_round: int,
) -> list[tuple[dict[str, Any], int, str]]:
    node_states = snapshot.get("node_states")
    if not isinstance(node_states, dict):
        raise ValueError(f"Round {to_round} snapshot is missing node_states")
    entries: list[tuple[dict[str, Any], int, str]] = []
    for leaf in ws_leaves:
        node = node_states.get(leaf["path"])
        if not isinstance(node, dict) or node.get("status") != "completed":
            continue
        c_round = node.get("completed_round")
        if type(c_round) is not int or c_round < 1 or c_round > to_round:
            raise ValueError(f"Round {to_round} workspace leaf {leaf['path']} has invalid completed_round {c_round!r}")
        agent_run_id = node.get("last_run_id")
        if not isinstance(agent_run_id, str) or not agent_run_id:
            raise ValueError(f"Round {to_round} workspace leaf {leaf['path']} is missing last_run_id")
        entries.append((leaf, c_round, agent_run_id))
    if snapshot is not run and len(entries) != len(ws_leaves):
        raise ValueError(f"Archived round {to_round} is incomplete for workspace-authorized leaves")
    if not entries:
        raise ValueError(f"Round {to_round} has no completed workspace-authorized leaf capture to roll back to")
    if snapshot is run and len(entries) < len(ws_leaves):
        max_completed = max(c_round for _, c_round, _ in entries)
        if max_completed != to_round:
            raise ValueError(
                f"Round {to_round} has no newly completed workspace-authorized leaf yet; "
                f"roll back to an earlier completed round (e.g. --to-round {max_completed})"
            )
    return entries


def _resolve_verified_rollback_target(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    to_round: int,
    workspace: Path,
) -> _VerifiedRollbackTarget:
    ws_leaves = [leaf for leaf in leaves if _workspace.workspace_authorized(run["config"], leaf)]
    if not ws_leaves:
        raise ValueError("Action 'rollback' requires at least one workspace-authorized leaf")
    snapshot = _locate_rollback_snapshot(ctx, run, to_round)
    entries = _collect_completed_ws_entries(snapshot, run, ws_leaves, to_round)
    target_view = run if snapshot is run else {**run, **snapshot}
    verified_captures: list[_VerifiedRollbackCapture] = []
    for leaf, c_round, agent_run_id in entries:
        verified = _store.verify_completed_workspace_leaf(ctx.run_dir, target_view, leaf)
        if verified is None:
            raise ValueError(f"Cannot verify completed workspace leaf {leaf['path']} for round {to_round}")
        receipt = verified[0]
        sealed_ident = _validate_sealed_workspace_identity(receipt, run, workspace, leaf["path"])
        verified_captures.append(_VerifiedRollbackCapture(leaf, c_round, agent_run_id, receipt, sealed_ident))
    max_round = max(item.completed_round for item in verified_captures)
    final_group = [item for item in verified_captures if item.completed_round == max_round]
    final_capture = _select_final_same_round_capture(ctx, run, final_group, max_round)
    if not _workspace.verified_clean(final_capture.receipt):
        raise ValueError(f"Round {to_round} capture does not have a verified git status receipt")
    target_head = final_capture.receipt.get("round_end_head")
    if not isinstance(target_head, str) or not _workspace._HEX_HASH_RE.fullmatch(target_head):
        raise ValueError(f"Round {to_round} capture has missing or invalid verified round_end_head: {target_head!r}")
    view = final_capture.receipt.get("workspace_repo_view")
    if _store.is_optimization_loop(run) and not view:
        raise ValueError("Missing verified rollback incumbent snapshot")
    return _VerifiedRollbackTarget(target_head=target_head, view=view, workspace_identity=final_capture.workspace_identity)


def _format_rollback_feedback_note(record: dict[str, Any]) -> str:
    base = (
        f"Rolled back workspace from round {record['from_round']} ({str(record['abandoned_head'])[:12]}) "
        f"to round {record['to_round']} ({str(record['target_head'])[:12]}); "
        f"abandoned tip preserved at {record['abandoned_ref']}."
    )
    note = record.get("note")
    return f"{base} Operator note: {note}" if isinstance(note, str) and note else base


def _validate_rollback_preconditions(ctx: ExecContext, run: dict[str, Any]) -> Path:
    pending = run["pending_decision"]
    if pending["kind"] not in ("final_acceptance", "node_checkpoint"):
        raise ValueError(
            f"Action 'rollback' is only supported on final_acceptance or node_checkpoint checkpoints (got {pending['kind']!r})"
        )
    if "benchmark" in run["config"].get("loop", {}):
        raise ValueError("Cannot roll back a benchmark-loop run: benchmark round history is immutable")
    max_rounds = int(run["config"]["budget"]["max_rounds"])
    if int(run["round"]) >= max_rounds:
        raise ValueError(f"Cannot roll back: budget.max_rounds ({max_rounds}) reached")
    raw_ws = run["config"].get("workspace_dir")
    if not isinstance(raw_ws, str) or not raw_ws.strip():
        raise ValueError("Action 'rollback' requires a workspace-enabled Autopilot run (workspace_dir configured)")
    existing_rollbacks = run.get("rollback_history")
    if existing_rollbacks is not None and not isinstance(existing_rollbacks, list):
        raise ValueError("Corrupted rollback_history list in Autopilot run state")
    return _workspace.validate_workspace_dir(raw_ws, state_root=ctx.state.root, check_git_root=True)


def _apply_rollback(
    ctx: ExecContext,
    run: dict[str, Any],
    request: DecisionRequest,
    leaves: Sequence[dict[str, Any]],
    entry: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    workspace = _validate_rollback_preconditions(ctx, run)
    if type(request.to_round) is not int:
        raise ValueError("Action 'rollback' requires --to-round as an integer >= 1")
    to_round = request.to_round
    from_round = int(run["round"])
    pending = run["pending_decision"]
    verified_target = _resolve_verified_rollback_target(ctx, run, leaves, to_round, workspace)
    try:
        git_result = _workspace.rollback_workspace_to_commit(
            workspace,
            _workspace.WorkspaceRollbackRequest(
                target_head=verified_target.target_head,
                run_id=str(run["run_id"]),
                from_round=from_round,
                decision_id=str(pending["decision_id"]),
                expected_identity=verified_target.workspace_identity,
                expected_branch=run["initial_context"].get("workspace_branch"),
                to_round=to_round,
                intent_dir=ctx.run_dir,
            ),
        )
    except BlockingIOError as error:
        raise AutopilotConflictError(str(error)) from error
    _archive_round(run, partial=pending["kind"] != "final_acceptance")
    if _store.is_optimization_loop(run):
        run.pop("stagnation_advisory", None)
        run["working_incumbent_head"] = git_result.target_head
        run["working_incumbent_view"] = verified_target.view
    new_round = from_round + 1
    run["round"] = new_round
    run["cursor"] = 0
    run["pending_decision"] = None
    run["status"] = "running"
    run["stop_reason"] = None
    run.pop("loop_stop_reason", None)
    run.pop("loop_feedback", None)
    run.pop("committed_loop_round", None)
    run["leaf_backend_overrides"] = {}
    run["acceptance_report"] = None
    run["advisory_blocker_handoffs"] = []
    if "host_check_receipts" in run:
        run["host_check_receipts"] = []
    for leaf in leaves:
        node = run["node_states"][leaf["path"]]
        _store.reset_node_outcome(node)
        node.pop("timeout_grant", None)
    rollback_record = {
        "decision_id": pending["decision_id"],
        "from_round": from_round,
        "to_round": to_round,
        "new_round": new_round,
        "target_head": git_result.target_head,
        "abandoned_ref": git_result.abandoned_ref,
        "abandoned_head": git_result.abandoned_head,
        "note": request.note,
        "recorded_at": entry["recorded_at"],
    }
    run.setdefault("rollback_history", []).append(rollback_record)
    feedback_note = _format_rollback_feedback_note(rollback_record)
    run["feedback_notes"].append({"round": new_round, "source": "operator-rollback", "note": feedback_note})
    entry.update({
        "to_round": to_round,
        "target_head": git_result.target_head,
        "abandoned_ref": git_result.abandoned_ref,
        "abandoned_head": git_result.abandoned_head,
    })
    rollback_event = {
        "from_round": from_round,
        "to_round": to_round,
        "new_round": new_round,
        "target_head": git_result.target_head,
        "abandoned_ref": git_result.abandoned_ref,
        "abandoned_head": git_result.abandoned_head,
        "note": request.note,
    }
    round_started_event = {
        **_round_started_details(run, "operator-rollback", feedback_note),
        "preserved_leaves": [],
        "reset_leaves": [leaf["path"] for leaf in leaves],
    }
    return [("run_rolled_back", rollback_event), ("round_started", round_started_event)]


def _reopen_quota_paused_leaves(
    run: dict[str, Any], leaves: Sequence[dict[str, Any]], target_path: str,
) -> list[str]:
    reopened: list[str] = []
    min_idx = len(leaves)
    for idx, leaf in enumerate(leaves):
        path = leaf["path"]
        nstate = run["node_states"][path]
        if path == target_path or nstate["status"] == "cancelled":
            _store.reset_node_outcome(nstate)
            nstate.pop("timeout_grant", None)
            reopened.append(path)
            min_idx = min(min_idx, idx)
    run["cursor"] = min(int(run.get("cursor", 0)), min_idx)
    run["pending_decision"] = None
    run["stop_reason"] = None
    run["finished_at"] = None
    run["status"] = "running"
    sync_cursor(run)
    return reopened


def _apply_quota_retry_decision(
    ctx: ExecContext,
    run: dict[str, Any],
    request: DecisionRequest,
    leaves: Sequence[dict[str, Any]],
    entry: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    pending = run["pending_decision"]
    if pending["kind"] != _provenance.QUOTA_DECISION_KIND:
        raise ValueError("Action 'retry' is only supported on provider_quota_exhausted checkpoints")
    if "retry" not in (pending.get("options") or ()) or "owner_clock" in run:
        raise ValueError("Action 'retry' is not offered for this checkpoint")
    target_path = str(pending["node"])
    if not any(leaf["path"] == target_path for leaf in leaves):
        raise ValueError(f"Paused leaf {target_path} is missing from the admitted run")
    leaf_mode = _agent_receipts.effective_leaf_mode(run["config"], target_path, run=run)
    details: dict[str, Any] = {
        "node": target_path,
        "short_node": pending["short_node"],
        "round": run["round"],
        "exhausted_backend": pending.get("exhausted_backend"),
        "exhausted_model": pending.get("exhausted_model"),
        "note": request.note,
    }
    _provenance.verified_leaf_fallback_decision(
        run, target_path, target_round=run["round"], run_dir=ctx.run_dir,
    )
    if request.fallback_backend is not None:
        binding = _provenance.validate_fallback_binding(
            ctx.run_dir,
            run,
            target_path,
            (request.fallback_backend, request.fallback_model),
            leaf_mode=leaf_mode,
        )
        reason = f"{_provenance.QUOTA_DECISION_KIND}: {request.note}" if request.note else _provenance.QUOTA_DECISION_KIND
        overrides = run.setdefault("leaf_backend_overrides", {})
        if not isinstance(overrides, dict):
            raise ValueError("Corrupted leaf_backend_overrides in Autopilot run state")
        overrides[target_path] = {
            "decision_id": pending["decision_id"],
            "round": run["round"],
            "binding": dict(binding),
            "backend": str(binding["tool"]),
            "model": binding.get("model"),
            "mode": leaf_mode,
            "reason": reason,
            "exhausted_backend": pending.get("exhausted_backend"),
            "exhausted_model": pending.get("exhausted_model"),
        }
        entry["effective_binding"] = dict(binding)
        entry["effective_mode"] = leaf_mode
        entry["fallback_reason"] = reason
        details.update(
            fallback_backend=request.fallback_backend,
            fallback_model=request.fallback_model,
            effective_backend=str(binding["tool"]),
            effective_model=binding.get("model"),
            reason=reason,
        )
        event_name = _provenance.FALLBACK_APPROVED_EVENT
    else:
        event_name = _provenance.QUOTA_RETRY_EVENT
    details["reopened_leaves"] = _reopen_quota_paused_leaves(run, leaves, target_path)
    return event_name, details


def _apply_transition(
    ctx: ExecContext,
    run: dict,
    request: DecisionRequest,
    entry: dict[str, Any],
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> tuple[str, dict] | None:
    kind = run["pending_decision"]["kind"]
    final = kind == "final_acceptance"
    if request.slice_budget_waiver and not final:
        raise ValueError("Only final approval can waive a slice budget")
    leaves = _store.bind_frozen_review_requirements(ctx.run_dir, run, complete=final and request.action == "approve")
    if request.action == "revise" and "benchmark" in run["config"].get("loop", {}) and (
        final or run["pending_decision"]["phase"] == "after"
    ):
        raise ValueError("A benchmark round requires its committed design and review before another job")
    if request.action == "abort":
        run["status"] = "aborted"
        run["stop_reason"] = request.note or "aborted by operator"
        run["pending_decision"] = None
        run["finished_at"] = now()
        return "run_aborted", {"reason": run["stop_reason"], "round": run["round"]}
    if request.action == "retry":
        return _apply_quota_retry_decision(ctx, run, request, leaves, entry)
    if kind == _provenance.QUOTA_DECISION_KIND:
        raise ValueError(
            "Checkpoint provider_quota_exhausted only supports 'retry' (optionally with --fallback-backend) or 'abort'"
        )
    if request.action == "extend":
        return _apply_budget_extension(ctx, run, request, leaves, preverified_captures=preverified_captures)
    if kind == "budget_exhausted":
        raise ValueError("Further execution requires extending budget.wall_seconds or starting a fresh wall grant")
    if kind == "external_action" and request.action != "approve":
        raise ValueError("The external action requires approval of the displayed decision ID")
    if kind == "workspace_handoff_required":
        raise ValueError("Abort this Autopilot run. The leaf requires formal workspace authorization through the project's development workflow.")
    if final:
        return apply_final_decision(ctx, run, request, leaves, preverified_captures=preverified_captures)
    return apply_node_decision(ctx, run, request)


def _build_decision_entry(pending: dict[str, Any], run: dict[str, Any], request: DecisionRequest) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "decision_id": pending["decision_id"], "recorded_at": now(), "action": request.action,
        "node": pending["node"], "short_node": pending["short_node"], "phase": pending["phase"],
        "round": run["round"], "note": request.note, "carryover_blockers": list(request.carryover_blockers),
    }
    if pending["kind"] == _provenance.QUOTA_DECISION_KIND:
        entry["kind"] = _provenance.QUOTA_DECISION_KIND
        entry["exhausted_backend"] = pending.get("exhausted_backend")
        entry["exhausted_model"] = pending.get("exhausted_model")
    for field in ("wall_seconds", "max_rounds", "fallback_backend", "fallback_model", "slice_budget_waiver"):
        value = getattr(request, field)
        if value is not None:
            entry[field] = value
    if "action_sha256" in pending:
        entry["action_sha256"] = pending["action_sha256"]
    return entry


def apply_decision(
    ctx: ExecContext,
    run: dict,
    request: DecisionRequest,
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> dict[str, Any]:
    if request.carryover_blockers and request.action not in ("revise", "extend"):
        raise ValueError("carryover_blockers is only supported with action='revise' or 'extend'")
    entry = _build_decision_entry(run["pending_decision"], run, request)
    effective_preverified = (
        preverified_captures if preverified_captures is not None else ctx.preverified_captures
    )
    planned: list[dict[str, Any]] = [{"event": "decision_recorded"}]
    if request.action == "rollback":
        leaves = _store.bind_frozen_review_requirements(ctx.run_dir, run, complete=False)
        for index, (name, details) in enumerate(_apply_rollback(ctx, run, request, leaves, entry)):
            planned.insert(index, {"event": name, "details": details})
    else:
        event = _apply_transition(ctx, run, request, entry, preverified_captures=effective_preverified)
        if event is not None:
            name, details = event
            planned.insert(1 if request.action == "abort" else 0, {"event": name, "details": details})
    entry["planned_events"] = planned
    run["decision_history"].append(entry)
    return entry


def publish_decision_events(ctx: ExecContext, entry: dict[str, Any]) -> None:
    for slot, plan in enumerate(entry.get("planned_events", ())):
        if plan["event"] == "decision_recorded":
            details = {key: value for key, value in entry.items() if key not in ("planned_events", "carryover_blockers")}
        else:
            details = plan["details"]
        _events.append_event(ctx.run_dir, plan["event"], details, on_event=ctx.on_event,
                             decision_slot=(entry["decision_id"], slot))
