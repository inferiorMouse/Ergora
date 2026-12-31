"""Bind the shared task opening to projected context, host checks and workspace evidence."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

import ergora.agents.mcp.resources as mcp_resources
import ergora.definitions.workflows as workflow_definitions
from ergora.autopilot.attempts import _agent_receipts, _routing
from ergora.autopilot.inputs import _grants, _views
from ergora.autopilot.policy import benchmark
from ergora.autopilot.prompts._patch_history import patch_history_notice
from ergora.autopilot.state import _projections, _records
from ergora.autopilot.state._rounds import trial_slots
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.definitions import evidence_report
from ergora.definitions.graph_contracts import has_workspace_writer_ancestor
from ergora.execution import capabilities
from ergora.improvement import lessons, shared_cases
from ergora.review import findings as review_findings
from ergora.review import ledger as review_ledger
from ergora.review import tiering as review_tiering
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.assets import canonical_sha256


def _transitive_workspace_ancestors(
    run: dict[str, Any],
    leaf: dict[str, Any],
    by_path: dict[str, dict[str, Any]],
    *,
    node_states: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    direct_deps = leaf.get("leaf_depends_on", leaf.get("depends_on", ()))
    direct = set(direct_deps)
    states = run["node_states"] if node_states is None else node_states
    seen: set[str] = set()
    ordered: list[dict[str, Any]] = []

    def _visit(path: str) -> None:
        if path in seen or path not in by_path:
            return
        seen.add(path)
        node = by_path[path]
        for dep in node.get("leaf_depends_on", node.get("depends_on", ())):
            _visit(dep)
        nstate = states.get(path)
        if path not in direct and _projections.is_workspace_producer_leaf(
            run, node, nstate if isinstance(nstate, dict) else None,
        ):
            ordered.append(node)

    for dep in direct_deps:
        _visit(dep)
    return ordered


def _render_source_excerpt_lines(excerpts: list[dict[str, Any]], *, report: bool = False) -> list[str]:
    lines: list[str] = []
    for item in excerpts:
        start = int(item["start_line"])
        end = int(item["end_line"])
        numbered = [f"{lineno}| {line}" for lineno, line in enumerate(str(item["text"]).split("\n"), start=start)]
        lines.extend([
            "",
            f"Source Excerpt ({item['path']} L{start}-L{end}):",
            f"Source-Commit: {item['source_commit']}",
            f"File-SHA-256: {item['file_sha256']}",
            *([f"Excerpt-SHA-256: {hashlib.sha256(item['text'].encode()).hexdigest()}"] if report else []),
            *numbered,
            "End Source Excerpt",
        ])
    return lines


def _round_snapshot(run: dict[str, Any], dispatch_round: int | None) -> dict[str, Any]:
    if dispatch_round is None:
        return run
    if type(dispatch_round) is not int or dispatch_round < 1:
        raise ValueError("Invalid dispatch round")
    if dispatch_round == _records.run_round(run):
        return run
    for snapshot in run.get("round_history") or ():
        if (isinstance(snapshot, dict) and type(snapshot.get("round")) is int
                and snapshot["round"] == dispatch_round and isinstance(snapshot.get("node_states"), dict)):
            return snapshot
    raise ValueError(f"Missing round_history snapshot for historical round {dispatch_round}")


def _round_node_states(run: dict[str, Any], dispatch_round: int | None) -> dict[str, Any]:
    raw = _round_snapshot(run, dispatch_round).get("node_states")
    return raw if isinstance(raw, dict) else {}


def _round_host_check_receipts(
    run: dict[str, Any],
    leaf: dict[str, Any],
    dispatch_round: int | None,
    *,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> list[dict[str, Any]]:
    target_round = dispatch_round if dispatch_round is not None else run.get("round")
    if live_dispatch:
        raw_live = run.get("host_check_receipts")
        return [
            item for item in (raw_live or ())
            if isinstance(item, dict) and type(item.get("round")) is int and item.get("round") == target_round
        ] if isinstance(raw_live, list) else []
    snapshot = _round_snapshot(run, dispatch_round)
    resolved_attempt = attempt_run_id
    if resolved_attempt is None:
        node_states = snapshot.get("node_states")
        nstate = node_states.get(leaf["path"]) if isinstance(node_states, dict) else None
        if isinstance(nstate, dict) and isinstance(nstate.get("last_run_id"), str) and nstate["last_run_id"]:
            resolved_attempt = nstate["last_run_id"]
    if isinstance(resolved_attempt, str) and resolved_attempt:
        if (resolved := _records.frozen_host_checks(run, resolved_attempt)) is not None:
            return resolved
        if (
            _projections.effective_run_projection(run, leaf).mode == _projections.PROJECTION_REVIEWER_FACTUAL
        ):
            raise ValueError(f"Missing frozen host_check_receipts snapshot for attempt {resolved_attempt}")
    raw_host = snapshot.get("host_check_receipts")
    return [
        item for item in (raw_host or ())
        if isinstance(item, dict) and (type(item.get("round")) is not int or item.get("round") == target_round)
    ] if isinstance(raw_host, list) else []


def _workspace_receipt_entry(dep: str, nstate: dict[str, Any]) -> dict[str, Any] | None:
    ws_rec = nstate.get("workspace_receipt")
    ws_art = nstate.get("workspace_artifact")
    if not isinstance(ws_rec, dict) and not isinstance(ws_art, dict):
        return None
    if not isinstance(ws_rec, dict) or not isinstance(ws_art, dict):
        raise ValueError(f"Partial workspace capture state for upstream producer {dep}")
    art_uri = ws_art.get("uri")
    art_sha = ws_art.get("sha256")
    if not isinstance(art_uri, str) or not art_uri or not isinstance(art_sha, str) or not art_sha:
        raise ValueError(f"Workspace capture artifact for upstream producer {dep} lacks required uri or sha256")
    rec_uri = ws_rec.get("artifact_uri")
    rec_sha = ws_rec.get("artifact_sha256")
    if (isinstance(rec_uri, str) and rec_uri != art_uri) or (isinstance(rec_sha, str) and rec_sha != art_sha):
        raise ValueError(f"Workspace capture artifact disagrees with receipt for upstream producer {dep}")
    entry: dict[str, Any] = {
        "instance": dep,
        "artifact_uri": art_uri,
        "artifact_sha256": art_sha,
    }
    entry.update({k: v for k, v in ws_rec.items() if k in ("round_end_head", "round_start_head", "agent_run_id")})
    if isinstance(ws_rec.get("workspace_repo_view"), dict):
        entry["workspace_repo_view"] = dict(ws_rec["workspace_repo_view"])
    entry["working_tree_dirty"] = not ws_identity.verified_clean(ws_rec)
    return entry


def _ordered_workspace_producer_paths(
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    node_states: dict[str, Any],
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    by_path = {item["path"]: item for item in run.get("leaves", ()) if isinstance(item, dict) and "path" in item}
    direct_deps = leaf.get("leaf_depends_on", leaf.get("depends_on", ()))
    ordered_paths = [
        *(anc["path"] for anc in _transitive_workspace_ancestors(run, leaf, by_path, node_states=node_states)),
        *direct_deps,
    ]
    return list(dict.fromkeys(ordered_paths)), by_path


def _settled_workspace_receipts_for_leaf(
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    dispatch_round: int | None = None,
) -> list[dict[str, Any]]:
    node_states = _round_node_states(run, dispatch_round)
    ordered_paths, _ = _ordered_workspace_producer_paths(run, leaf, node_states=node_states)
    receipts: list[dict[str, Any]] = []
    for dep in ordered_paths:
        nstate = node_states.get(dep)
        if isinstance(nstate, dict) and (entry := _workspace_receipt_entry(dep, nstate)) is not None:
            receipts.append(entry)
    return receipts


def verify_settled_workspace_captures_for_leaf(
    run_dir: Path,
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    dispatch_round: int | None = None,
) -> dict[str, dict]:
    """Verify direct and transitive workspace evidence once per settled producer."""
    captures: dict[str, dict] = {}
    node_states = _round_node_states(run, dispatch_round)
    ordered_paths, by_path = _ordered_workspace_producer_paths(run, leaf, node_states=node_states)
    for dep in ordered_paths:
        nstate = node_states.get(dep)
        nstate_dict = nstate if isinstance(nstate, dict) else None
        dep_leaf = by_path.get(dep)
        if not _projections.is_workspace_producer_leaf(run, dep_leaf, nstate_dict):
            continue
        if nstate_dict is None:
            raise ValueError(f"Workspace-authorized upstream producer {dep} is missing its saved workspace capture")
        entry = _workspace_receipt_entry(dep, nstate_dict)
        if entry is None:
            raise ValueError(f"Workspace-authorized upstream producer {dep} is missing its saved workspace capture")
        producer_run_id = nstate_dict.get("last_run_id")
        if not isinstance(producer_run_id, str) or not producer_run_id:
            raise ValueError(f"Settled workspace capture for upstream producer {dep} lacks last_run_id")
        ws_receipt, loaded_art = ws_seal.load_verified_round_capture(
            run_dir,
            instance=dep,
            agent_run_id=producer_run_id,
            expected_round=nstate_dict.get("completed_round"),
            expected_artifact_sha256=entry["artifact_sha256"],
        )
        ws_seal.verify_saved_workspace_capture_matches(
            f"Settled workspace capture for {dep}",
            nstate_dict.get("workspace_receipt"),
            nstate_dict.get("workspace_artifact"),
            ws_receipt,
            loaded_art,
        )
        captures[dep] = ws_receipt
    return captures


def _operator_evidence_lines(
    run: dict,
    leaf_path: str,
    *,
    projection: _projections.LeafProjection | None = None,
) -> list[str]:
    leaf = _routing._leaf_by_path(run, leaf_path)
    active = _projections.effective_run_projection(run, leaf) if projection is None else projection
    if active.strip_operator_evidence:
        return []
    lines: list[str] = []
    if inlined := _agent_receipts.inlined_packet_diff(run, leaf_path):
        for item in inlined:
            digest = hashlib.sha256(item.content).hexdigest()
            lines.extend([
                "",
                workflow_definitions.format_inlined_patch_block(item.name, digest, item.content.decode("utf-8")),
            ])
    if items := _agent_receipts.scoped_evidence(run, leaf_path):
        index = workflow_definitions.operator_evidence_index(items)
        lines.extend(["", "Operator Evidence (read by URI through task-mcp):",
                      *(json.dumps(entry, separators=(",", ":")) for entry in index)])
    elif not inlined:
        for item in run["initial_context"].get("evidence_files", ()):
            if not _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=active):
                continue
            lines.extend(["", f"Operator Evidence ({item['name']}):", f"SHA-256: {item['sha256']}",
                          item["text"], "End Operator Evidence"])
    if spilled := [
        item for item in _grants.spilled_evidence(run["initial_context"])
        if _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=active)
    ]:
        lines.extend(["", "Oversized Operator Evidence (Task MCP read by URI for text, query for compatible external artifacts):"])
        for item in spilled:
            lines.append(
                f"- {item['name']}: uri={item['uri']} bytes={item['size']} "
                f"sha256={item['handle']['sha256']} (handle {canonical_sha256(item['handle'])})"
            )
    return lines


def _context_file_lines(
    run: dict,
    path: str,
    *,
    projection: _projections.LeafProjection | None = None,
) -> list[str]:
    leaf = _routing._leaf_by_path(run, path)
    active = _projections.effective_run_projection(run, leaf) if projection is None else projection
    if active.strip_context_files:
        return []
    ctx = run["initial_context"]
    lines = []
    scoped = _grants.spilled_context(ctx, leaf) if _grants.spilled_context(ctx) else ()
    for item in ctx["context_files"]:
        if not _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=active):
            continue
        if "handle" in item:
            if item not in scoped:
                continue
            lines.extend(["", f"Context File ({item['source']}), read via task-mcp: {item['uri']}",
                          f"SHA-256: {item['handle']['sha256']} (handle {canonical_sha256(item['handle'])})"])
            if "preview" in item:
                lines.append(f"{item['handle']['size_bytes']} bytes · read(start_line=...) {item['preview']}")
        else:
            lines.extend(["", f"Context File ({item['source']}):", item["text"]])
    return lines


def _dynamic_reviewer_projection_lines(
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    dispatch_round: int | None = None,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> list[str]:
    projection = _projections.effective_run_projection(run, leaf)
    lines: list[str] = []
    if leaf.get("role") == "reviewer" and projection.mode != _projections.PROJECTION_REVIEWER_FACTUAL:
        ws_receipts = _settled_workspace_receipts_for_leaf(run, leaf, dispatch_round=dispatch_round)
        for key, facts in _projections.reviewer_packet_facts(run, leaf, ws_receipts).items():
            lines.extend(["", key, json.dumps(facts, ensure_ascii=False, sort_keys=True)])
        if bundle := _projections.reviewer_preflight(run, leaf, []):
            lines.extend(["", "Unverified preflight:", json.dumps(bundle, ensure_ascii=False, sort_keys=True)])
    if _projections.should_render_reviewer_manifest(run, leaf, projection):
        effective_round = dispatch_round if type(dispatch_round) is int else int(run["round"])
        ws_receipts = _settled_workspace_receipts_for_leaf(run, leaf, dispatch_round=dispatch_round)
        host_checks = _round_host_check_receipts(
            run, leaf, dispatch_round, attempt_run_id=attempt_run_id, live_dispatch=live_dispatch,
        )
        lines.extend(
            _projections.render_reviewer_factual_manifest_lines(
                run,
                leaf,
                workspace_receipts=ws_receipts,
                dispatch_round=effective_round,
                host_check_receipts=host_checks,
            )
        )
    return lines


def _static_projected_context_lines(run: dict[str, Any], leaf: dict[str, Any]) -> list[str]:
    projection = _projections.effective_run_projection(run, leaf)
    lines = _render_source_excerpt_lines(
        _projections.visible_source_excerpts(run, leaf, projection),
        report=evidence_report.is_evidence_report_leaf(leaf),
    )
    extra = _projections.sanitized_structured_extra(_projections.leaf_inputs_extra(run, leaf), projection)
    if extra:
        lines.extend(["", "Structured Parameters:", json.dumps(extra, sort_keys=True, ensure_ascii=False)])
    return lines


def _projected_tail_context_lines(
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    dispatch_round: int | None = None,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> list[str]:
    return [
        *_static_projected_context_lines(run, leaf),
        *_dynamic_reviewer_projection_lines(
            run, leaf, dispatch_round=dispatch_round, attempt_run_id=attempt_run_id, live_dispatch=live_dispatch,
        ),
    ]


def diagnostic_evidence_refs(run: dict, leaf: dict, original: _agent_receipts.VerifiedLeafReceipt) -> set[str]:
    """Resolve inline evidence by exact rendered content and paged evidence by verified native reads."""
    ctx = run["initial_context"]
    projection = _projections.effective_run_projection(run, leaf)
    refs = {uri for uri in original.receipt.get("observed_uris", ())
            if uri.startswith(("repo/", "packet/", "context/", "operator-evidence/", "workspace/", "evidence/", "upstream/"))}
    request = original.supplied_input["request"]
    for proof in request.get("inlined_evidence", ()):
        refs.update((proof["name"], proof["sha256"]))
    for item in request.get("operator_evidence", ()):
        if item["uri"] in refs:
            refs.update((item["name"], item["sha256"], f"operator-evidence/{item['ordinal']:04d}"))
    for key, label, field in (("context_files", "Context File", "source"), ("evidence_files", "Operator Evidence", "name")):
        for item in ctx.get(key, ()):
            if not item.get("text") or not _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=projection):
                continue
            name = item[field]
            digest = f"SHA-256: {item['sha256']}\n" if key == "evidence_files" else ""
            if f"\n{label} ({name}):\n{digest}{item['text']}\n".encode() in original.task:
                refs.update((name, hashlib.sha256(item["text"].encode()).hexdigest()))
    for item in ctx.get("source_excerpts", ()):
        if (not projection.strip_source_excerpts and _projections.attachment_visible_for_leaf(run, leaf, item["path"], projection=projection)
                and _task_bytes(_render_source_excerpt_lines([item], report=evidence_report.is_evidence_report_leaf(leaf)))
                in original.task):
            refs.add(f"{item['path']} L{item['start_line']}-L{item['end_line']}")
    return refs


_DIAGNOSTIC_LINE = re.compile(r"warn(?:ing)?|error|exception|fatal|fall(?:ing)?[ -]?back|failed|traceback", re.I)
_LEVEL = re.compile(r"^\[?(?:warn(?:ing)?|error|fatal)\]?\s*[:\-]?\s+", re.I)
_DIAGNOSTIC_SAMPLE_BYTES = 256 * 1024


def _diagnostics(text: str) -> set[str]:
    signatures = set()
    for line in text.splitlines():
        if _DIAGNOSTIC_LINE.search(line):
            stable = shared_cases.normalize_diagnostic_signature(line)
            # Keep quoted symbols alongside the stable, level-free signature.
            signatures.update((line, _LEVEL.sub("", stable)))
    return signatures - {""}


def _spilled_diagnostics(grant: dict) -> set[str]:
    """Sample startup and terminal diagnostics without joining unrelated lines across a gap."""
    handle = grant["handle"]
    media = handle["media_type"].partition(";")[0].strip().lower()
    if not (media.startswith("text/") or media in ("application/json", "application/x-ndjson")
            or media.endswith("+json")):
        return set()
    size = handle["size_bytes"]
    half = _DIAGNOSTIC_SAMPLE_BYTES // 2
    spans = [(0, size)] if size <= _DIAGNOSTIC_SAMPLE_BYTES else [(0, half), (size - half, half)]
    signatures = set()
    store = LocalReadOnlyArtifactStore()
    for offset, length in spans:
        raw = store.read_slice(handle, grant_root=Path(grant["grant_root"]),
                               block_table_dir=Path(grant["block_table_dir"]), offset=offset, max_bytes=length)
        if offset:
            raw = raw.partition(b"\n")[2]
        if offset + length < size:
            raw = raw.rpartition(b"\n")[0]
        signatures.update(_diagnostics(raw.decode("utf-8", errors="replace")))
    return signatures


def _sibling_pointers(run: dict, leaf: dict, directory: Path, state_root: Path,
                      mcp_inputs: tuple[list | None, list | None] | None,
                      *, observation: dict[str, Any] | None = None) -> list[dict]:
    ctx = run["initial_context"]
    scope = ctx.get("repo_scope") or {}
    extra = ctx.get("extra") or {}
    location = None
    if "shared_library" in extra or "shared_library" in scope:
        location = extra.get("shared_library", scope.get("shared_library"))
        if not location:
            return []
        if not isinstance(location, str | Path):
            raise ValueError("Shared case library must be a local directory or disabled")
    try:
        library = Path(location).expanduser() if location is not None else shared_cases.default_library_path(state_root)
        if not library.is_dir():
            return []
    except (RuntimeError, OSError, ValueError) as error:
        logging.getLogger(__name__).warning("Shared case advice unavailable (%s)", type(error).__name__)
        return []
    projection = _projections.effective_run_projection(run, leaf)
    query = "\n".join(str(ctx.get(key) or "") for key in ("goal", "task_text"))
    signatures = _diagnostics(query)
    grants = (_grants.external_context(directory, ctx, leaf=leaf) if mcp_inputs is None else
              _views.leaf_read_grants(directory, run, leaf, extra_grants=mcp_inputs)[0] or {})
    for item in (ctx.get("task_file"), *ctx.get("context_files", ()), *ctx.get("evidence_files", ()), *_grants.spilled_evidence(ctx)):
        if not item or not _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=projection):
            continue
        if grant := grants.get(item.get("uri")):
            signatures.update(_spilled_diagnostics(grant))
        elif item.get("text"):
            signatures.update(_diagnostics(item["text"]))
    facts = scope.get("applicability") or {}
    hardware = extra.get("hardware") or facts.get("hardware") or facts.get("platform")
    try:
        pointers = shared_cases.sibling_pointers(library, query_text=query, error_signatures=signatures,
                                                 hardware=str(hardware or ""), observation=observation)
        if mcp_inputs is None:
            return pointers
        slots = mcp_resources.remaining_external_slots(grants)
        selected = [_grants.freeze_sibling(directory, library, item) for item in pointers[:slots]]
        if observation is not None and len(selected) < len(pointers):
            observation["sibling_offered"] = len(selected)
            observation["offered_pointers"] = list(observation.get("offered_pointers") or ())[:len(selected)]
        return selected
    except (OSError, ValueError) as error:
        # A broken optional library must not stop an authorized actor. Original
        # artifact authentication above remains mandatory and is never suppressed.
        logging.getLogger(__name__).warning("Shared case advice unavailable (%s)", type(error).__name__)
        return []


def freeze_actor_context(run: dict, leaf: dict, directory: Path, *, state_root: Path,
                         mcp_inputs: tuple[list | None, list | None] | None = (None, None)) -> dict[str, Any] | None:
    """Select advice once after required inputs have claimed their grant slots."""
    if _projections.mode_b_actor(run, leaf):
        obs: dict[str, Any] = {}
        node = run["node_states"][leaf["path"]]
        node["sibling_pointers"] = _sibling_pointers(run, leaf, directory, state_root, mcp_inputs, observation=obs)
        return obs or None
    return None


def _neutral_council_lines(run: dict, leaf: dict, recalled: dict | None) -> list[str]:
    common = (run.get("admission") or {}).get("neutral_premise_cards")
    if not recalled or not isinstance(common, dict) or leaf["path"] not in common:
        return []
    if not _projections.opening_council_critic(run, leaf):
        return []
    critics = {item["path"] for item in run["leaves"] if _projections.opening_council_critic(run, item)}
    neutral = lessons.text_for_backend(recalled, None)
    digest = hashlib.sha256(neutral.encode()).hexdigest()
    if len(critics) < 2 or common != dict.fromkeys(critics, digest) or not neutral:
        raise ValueError("Council premise does not match the common neutral card digest")
    return ["", neutral]


def _delivered_lesson_handles(run: dict[str, Any], leaf: dict[str, Any], projection: _projections.LeafProjection) -> tuple[dict[str, Any], ...]:
    """Return exact lesson handles delivered in the final fitted prompt for this leaf."""
    if projection.mode in _projections._BLIND_PROJECTION_MODES:
        return ()
    recalled = (run.get("initial_context") or {}).get("recalled_lessons")
    if not recalled:
        return ()
    path = leaf["path"]
    if not _projections.mode_b_actor(run, leaf, projection):
        common = (run.get("admission") or {}).get("neutral_premise_cards")
        if not isinstance(common, dict) or path not in common or not _projections.opening_council_critic(run, leaf):
            return ()
        return tuple(lessons.handles_for_backend(recalled, None))
    if run.get("_omit_optional_advice"):
        return ()
    route = _routing._selected_route(run, path)
    return tuple(lessons.handles_for_backend(recalled, route["tool"] if route else None))


def _uses_workspace_shell(run: dict, leaf: dict) -> bool:
    # Only workspace launchers inherit the writer's environment. Isolated
    # Antigravity task-mcp resets PATH and has no authorized shell.
    route = _routing._selected_route(run, leaf["path"]) or {}
    return (_projections.mode_b_actor(run, leaf)
            and route.get("mode", "workspace-task-mcp") == "workspace-task-mcp")


def _workspace_static_env_lines(run: dict[str, Any], leaf: dict[str, Any]) -> list[str]:
    if not ws_identity.workspace_authorized(run["config"], leaf):
        return []
    ws = run["config"]["workspace_dir"]
    base_head = run["initial_context"].get("workspace_baseline_head")
    workbench = run.get("admission", {}).get("host_workbench") if _uses_workspace_shell(run, leaf) else None
    experiment: list[str] = []
    if trial_slots(run):
        command = (run.get("admission") or {}).get("acceptance_command") or {}
        experiment.append(
            "- The pinned verifier must confirm a matched gain for independent review."
            if "verifier_sha256" in command else
            "- No pinned measurement verifier is admitted. Results are unverified and cannot advance the incumbent."
        )
        if run["admission"].get("measurement_contract"):
            experiment.append(
                '- To spend a shot, return in artifacts.response {"measure_request":{"candidate_commit":"<full HEAD>",'
                '"configuration_ref":"<frozen key>","purpose":"trial"}}. A trial returns to you. Use "milestone" for blind review. '
                'Finish exploration by returning normally on the clean incumbent.'
            )
    return [
        "",
        "Workspace Execution Environment:",
        f"- Workspace Directory: {ws}",
        f"- Baseline Git HEAD: {base_head or '(not a git repository)'}",
        '- To pause for an existing external job, return artifacts.response JSON '
        '{"external_wait":{"provider":"<slug>","external_handle":"<job id>","summary":"<status>",'
        '"resume_hint":"<optional hypothesis and ruled-out paths>"}}. This records a known handle only. '
        'Obtain authorization and record intent before sending a new operation.',
        *experiment,
        *(capabilities.render_host_workbench_lines(workbench) if workbench else []),
    ]


def _resume_handle_lines(run: dict[str, Any], leaf: dict[str, Any], dispatch_round: int | None = None) -> list[str]:
    projection = _projections.effective_run_projection(run, leaf)
    node = _round_node_states(run, dispatch_round).get(leaf["path"], {})
    if (resume := node.get("resume_handle")) and _projections.mode_b_actor(run, leaf, projection):
        return [
            "",
            f"Task MCP: continuation/resume.json contains this sprint's hypotheses, ruled-out paths "
            f"and operator resolutions (SHA-256 {resume['sha256']}).",
        ]
    return []


def _static_advice_lines(run, leaf, projection, dispatch_round, attempt_run_id):
    ctx = run["initial_context"]
    recalled = ctx.get("recalled_lessons")
    path = leaf["path"]
    if not _projections.mode_b_actor(run, leaf, projection):
        return _neutral_council_lines(run, leaf, recalled)
    if run.get("_omit_optional_advice"):
        return []
    lines = []
    if recalled:
        route = _routing._selected_route(run, path)
        if advice := lessons.text_for_backend(recalled, route["tool"] if route else None):
            lines.extend(["", advice])
    node = _round_node_states(run, dispatch_round).get(path, {})
    pointers = _grants.sibling_pointers(run, node, attempt_run_id)
    if text := shared_cases.render_sibling_pointers(pointers):
        lines.extend(["", text])
    return lines


def _round_advice_lines(run, leaf, projection, dispatch_round):
    if not _projections.mode_b_actor(run, leaf, projection) or run.get("_omit_optional_advice"):
        return []
    if notice := patch_history_notice(run.get("round_history", []), leaf["path"], dispatch_round or run["round"]):
        return ["", notice]
    return []


def _can_emit_repo_view(run: dict, leaf: dict, projection: _projections.LeafProjection, *, refreshed: bool) -> bool:
    path = leaf["path"]
    return (
        not projection.strip_repo_view
        and not ws_identity.workspace_authorized(run["config"], leaf)
        and any(
            route.get("path") == path and (
                route.get("requested_mode") == "repo-ro" or route.get("repo_view_mode") == "repo-ro"
                or (refreshed and route.get("mode") == "task-mcp")
            )
            for route in run["admission"]["routes"]
        )
    )


def _append_section_lines(
    lines: list[str],
    spans: list[tuple[str, int]],
    section: str,
    new_lines: list[str],
    *,
    has_prior: bool = True,
) -> bool:
    if not new_lines:
        return has_prior
    if has_prior:
        if new_lines[0] == "":
            if len(new_lines) == 1:
                spans.append(("framing", 1))
            else:
                spans.append(("framing", 2))
                body_bytes = len("\n".join(new_lines[1:]).encode("utf-8"))
                if body_bytes:
                    spans.append((section, body_bytes))
        else:
            spans.append(("framing", 1))
            body_bytes = len("\n".join(new_lines).encode("utf-8"))
            if body_bytes:
                spans.append((section, body_bytes))
    elif new_lines[0] == "":
        if len(new_lines) > 1:
            spans.append(("framing", 1))
            body_bytes = len("\n".join(new_lines[1:]).encode("utf-8"))
            if body_bytes:
                spans.append((section, body_bytes))
    else:
        body_bytes = len("\n".join(new_lines).encode("utf-8"))
        if body_bytes:
            spans.append((section, body_bytes))
    lines.extend(new_lines)
    return True


def _context_zones_with_spans(
    run: dict,
    path: str,
    *,
    dispatch_round: int | None = None,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
    include_dynamic: bool = True,
) -> tuple[list[str], list[tuple[str, int]], list[str], list[tuple[str, int]]]:
    """Build Zone 1 (immutable static prefix) and Zone 2 (round-scoped dynamic opening)."""
    ctx = run["initial_context"]
    leaf = _routing._leaf_by_path(run, path)
    projection = _projections.effective_run_projection(run, leaf)
    static_lines: list[str] = []
    static_spans: list[tuple[str, int]] = []
    dynamic_lines: list[str] = []
    dynamic_spans: list[tuple[str, int]] = []
    dyn_has_prior = False

    def emit_static(section: str, chunk: list[str]) -> None:
        _append_section_lines(static_lines, static_spans, section, chunk, has_prior=True)

    def emit_dynamic(section: str, chunk: list[str]) -> None:
        nonlocal dyn_has_prior
        dyn_has_prior = _append_section_lines(dynamic_lines, dynamic_spans, section, chunk, has_prior=dyn_has_prior)

    if (leaf.get("role") == "reviewer"
            and projection.mode != _projections.PROJECTION_REVIEWER_FACTUAL and "review_scope" in ctx["extra"]):
        emit_static("projection_checklist", ["", f"review_scope: {ctx['extra']['review_scope']}"])
    if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        emit_static("projection_checklist", list(_projections.render_blind_problem_brief_lines(run)))
        return static_lines, static_spans, dynamic_lines, dynamic_spans
    if projection.mode == _projections.PROJECTION_FACT_RICH_NARRATIVE_BLIND:
        emit_static("projection_checklist", list(_projections.render_blind_problem_brief_lines(run, require_admitted=True)))
        view = None if has_workspace_writer_ancestor(run["leaves"], path) else ctx.get("repo_view")
        route_has_repo = any(
            route.get("path") == path and (
                route.get("requested_mode") == "repo-ro" or route.get("repo_view_mode") == "repo-ro"
            )
            for route in (run.get("admission") or {}).get("routes", ())
        )
        if not (
            isinstance(view, dict)
            and isinstance(view.get("commit"), str)
            and isinstance(view.get("sha256"), str)
            and _views.leaf_receives_initial_repo_view(run, leaf)
            and route_has_repo
        ):
            raise ValueError(
                f"Leaf {path} under fact_rich_narrative_blind lacks an admitted read-only repository view grant"
            )
        emit_static("projection_checklist", [
            "",
            f"Frozen repository: repo/ at {view['commit']} (view {view['sha256']})",
            "Read-only repository snapshot available via Task MCP (`list`, `read`, `grep`, `outline` under `repo/`); "
            "no write, shell, network, `.git`, `.ergora/`, or upstream narrative access.",
        ])
        return static_lines, static_spans, dynamic_lines, dynamic_spans

    # Zone 1: Immutable static prefix (shared across parallel siblings through Operator Evidence).
    if path == run.get("admission", {}).get("stop_on", {}).get("producer"):
        emit_static("projection_checklist", ["", "For a diagnostic stop, cite exact inline context or evidence file names, source excerpt "
                                             "labels (path Lstart-Lend), or Task MCP URIs you actually read in evidence_refs."])
    if ctx["goal"]:
        emit_static("shared_task", ["", "Objective:", ctx["goal"]])
    if (not _views.is_round_planner(run, leaf) and not _projections.should_render_reviewer_manifest(run, leaf, projection)
            and (brief := _projections.admitted_problem_brief(run))):
        emit_static("projection_checklist", ["", "Problem Brief:", json.dumps(brief, sort_keys=True, ensure_ascii=False)])
    if ctx["task_text"]:
        emit_static("shared_task", ["", "Task Instructions:", ctx["task_text"]])
    emit_static("projection_checklist", list(_projections.render_acceptance_checklist_lines(run, leaf)))
    if ctx["task_file"] and _projections.attachment_entry_visible_for_leaf(
        run, leaf, ctx["task_file"], projection=projection,
    ):
        emit_static("shared_task", ["", f"Task File ({ctx['task_file']['source']}):", ctx["task_file"]["text"]])
    emit_static("shared_task", _context_file_lines(run, path, projection=projection))
    refreshed = _views.planning_inputs(run, leaf, dispatch_round).view_ref
    static_view = None if (refreshed or has_workspace_writer_ancestor(run["leaves"], path)) else ctx.get("repo_view")
    if static_view and _can_emit_repo_view(run, leaf, projection, refreshed=False):
        emit_static("projection_checklist", ["", f"Frozen repository: repo/ at {static_view['commit']} (view {static_view['sha256']})"])
    emit_static("projection_checklist", _static_projected_context_lines(run, leaf))
    emit_static("evidence", _operator_evidence_lines(run, path))
    # Emit leaf-static workbench, advice, and response contracts after the shared operator-evidence prefix
    # so parallel reviewer leaves keep a byte-identical prefix for cache reuse.
    emit_static("workbench", _workspace_static_env_lines(run, leaf))
    emit_static("advice", _static_advice_lines(run, leaf, projection, dispatch_round, attempt_run_id))
    grant = run["admission"].get("measurement_contract")
    slots = trial_slots(run)
    if grant and bool(grant.get("amendable_rules")) and slots and path in (slots.writer, slots.reviewer):
        emit_static("projection_checklist", ["", "Optional assumption_challenge fields are subject (admitted comparison rule ID), contract_sha256, "
                                             "claim, evidence_refs (authenticated contradictory control digests) and requested_change. "
                                             "Cite the held receipt as salvageable_candidate.measurement_ref. Prose alone is advisory."])
    if slots and slots.reviewer == path:
        emit_static("projection_checklist", ["", 'Trial review artifacts.response must encode one JSON object with candidate_disposition '
                                             '(advance_incumbent, discard_to_incumbent or diagnostic_only for unchanged HEAD), '
                                             'measurement_ref (host measurement_sha256, or null without a measurement for non-advancement), '
                                             'measured_delta_summary (up to 2048 characters) and falsified_constraints '
                                             '(array of strings or hypothesis/observation pairs, up to 2048 bytes each). '
                                             'Limit the response to 32768 bytes. Use request-changes for a verified gain below the target.'])
    if (
        review_findings.is_engineering_review_leaf(leaf)
        and (allowed_axes := review_findings.leaf_axes(run, path)) is not None
    ):
        prior_history = ctx.get("prior_review")
        has_prior_review = bool(
            prior_history and review_ledger.assigned(
                prior_history, path,
                adjudications=ctx.get("prior_adjudications", ()),
                target_owners=review_tiering.transfer_targets(run),
            )
        )
        emit_static(
            "projection_checklist",
            review_findings.render_response_contract_lines(
                allowed_axes=allowed_axes,
                allow_checklist=bool(_projections.leaf_acceptance_checklist(run, leaf)),
                has_prior_review=has_prior_review,
            ),
        )

    if not include_dynamic:
        return static_lines, static_spans, dynamic_lines, dynamic_spans

    # Zone 2: Round-scoped dynamic state emitted after static leaf resources and task_header.
    if refreshed and _can_emit_repo_view(run, leaf, projection, refreshed=True):
        emit_dynamic("projection_checklist", ["", f"Frozen repository: repo/ at {refreshed['commit']} (view {refreshed['sha256']})"])
    node = _round_node_states(run, dispatch_round).get(path, {})
    if node.get("experiment_catalog"):
        emit_dynamic("evidence", ["", "Task MCP: list experiments/ for sealed evidence by round and measurement. "
                                  "Read the host receipt or selected untrusted raw bytes as needed."])
    if slots and slots.reviewer == path:
        trial_lines: list[str] = []
        writer = _round_node_states(run, dispatch_round).get(slots.writer) or {}
        receipt = writer.get("workspace_receipt") or {}
        current = (receipt.get("acceptance_check") or {}).get("measurement_ref")
        for shot in _round_snapshot(run, dispatch_round).get("trial_measurements", ()):
            if shot["measurement_ref"] == current and shot.get("control_refs"):
                trial_lines.append(f"Contract {shot['contract_sha256']} control_refs={json.dumps(shot['control_refs'], sort_keys=True)}")
        for revision in run.get("contract_revisions", ()):
            if (revision["measurement_ref"] == current and not revision["grade"]["needs_remeasurement"]
                    and not any(d["decision_id"] == revision["decision_id"] and d["decision_card"]["original_attempt"] == attempt_run_id
                                for d in run["decision_history"])):
                trial_lines.append(f"Host regrade {revision['revision_sha256']} {json.dumps(revision['grade'], sort_keys=True)}")
        if receipt.get("round_end_head") and receipt.get("round_end_head") == receipt.get("round_start_head"):
            for item in reversed(run.get("round_history", ())):
                settled = item.get("settlement") or {}
                if (item["round"] < (dispatch_round or run["round"]) and settled.get("candidate_disposition") == "advance_incumbent"
                        and settled["measured_candidate"] == receipt["round_start_head"]):
                    trial_lines.append(f"Unchanged delivery audit of {settled['measured_candidate']} against original comparator "
                                       f"{settled['comparator_commit']}, measurement_sha256={settled['measurement_ref']}. "
                                       "No new gain against self.")
                    break
        if trial_lines:
            emit_dynamic("projection_checklist", ["", *trial_lines])
    if _views.receives_trial_ledger(run, leaf):
        emit_dynamic("projection_checklist", list(_projections.trial_ledger_lines(run, leaf, dispatch_round or run["round"], attempt_id=attempt_run_id)))
    emit_dynamic("projection_checklist", _dynamic_reviewer_projection_lines(
        run, leaf, dispatch_round=dispatch_round, attempt_run_id=attempt_run_id, live_dispatch=live_dispatch,
    ))
    emit_dynamic("advice", _round_advice_lines(run, leaf, projection, dispatch_round))
    return static_lines, static_spans, dynamic_lines, dynamic_spans


def _context_lines(
    run: dict,
    path: str,
    *,
    dispatch_round: int | None = None,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> list[str]:
    static, _, dynamic, _ = _context_zones_with_spans(
        run, path, dispatch_round=dispatch_round, attempt_run_id=attempt_run_id, live_dispatch=live_dispatch,
    )
    return [*static, *dynamic]


def shared_task_prefix(
    run: dict,
    path: str,
    *,
    dispatch_round: int | None = None,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> bytes:
    context, _, _, _ = _context_zones_with_spans(
        run,
        path,
        dispatch_round=dispatch_round,
        attempt_run_id=attempt_run_id,
        live_dispatch=live_dispatch,
        include_dynamic=False,
    )
    return ("\n".join([f"Project: {run['project']}", *context]) + "\n\n").encode("utf-8")


def _opening_task(
    run: dict,
    leaf: dict,
    dispatch_round: int,
    *,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> _routing.LeafTask:
    if not live_dispatch and trial_slots(run):
        run = {**run, **_round_snapshot(run, dispatch_round)}
    budget = run["config"]["budget"] if live_dispatch else _agent_receipts._effective_budget_for_leaf(run, leaf)
    header = _agent_receipts.task_header(
        run, leaf, dispatch_round, max_rounds=int(budget["max_rounds"]),
    )
    static_context, static_spans, dynamic_context, dynamic_spans = _context_zones_with_spans(
        run, leaf["path"], dispatch_round=dispatch_round, attempt_run_id=attempt_run_id, live_dispatch=live_dispatch,
    )
    project_line = f"Project: {run['project']}"
    rendered_shared = ("\n".join([project_line, *static_context]) + "\n\n").encode("utf-8")
    shared = shared_task_prefix(
        run, leaf["path"], dispatch_round=dispatch_round, attempt_run_id=attempt_run_id, live_dispatch=live_dispatch,
    )
    header_bytes = _task_bytes(header)
    dynamic_bytes = _task_bytes(dynamic_context) if dynamic_context else b""
    if shared == rendered_shared:
        spans: list[tuple[str, int]] = [("shared_task", len(project_line.encode("utf-8"))), *static_spans, ("framing", 2)]
    else:
        spans = [("shared_task", len(shared))]
    if header_bytes:
        if len(header_bytes) > 1:
            spans.append(("shared_task", len(header_bytes) - 1))
        spans.append(("framing", 1))
    if dynamic_bytes:
        spans.extend(dynamic_spans)
        spans.append(("framing", 1))
    return _routing.LeafTask(
        shared + header_bytes + dynamic_bytes,
        len(shared),
        compact_sources=True,
        section_spans=tuple(spans),
    )


def _task_bytes(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8")


def _benchmark_diagnostic_context(run, path, receipts):
    rule = run["config"].get("loop", {})
    if "benchmark" not in rule:
        return {}
    required = benchmark.measurement_producers(run, path)
    if not required:
        return {}
    job, planner, reviewer = benchmark.run_slots(run)
    if any(item["path"] not in receipts or receipts[item["path"]].dispatch_round != run["round"] for item in required):
        raise _routing.LeafAdmissionRejectionError(path, "benchmark context requires original receipts from the current round")
    observed = _agent_receipts.benchmark_response(receipts[job["path"]])
    diagnostic = observed["trial"]["parameters"]["mode"] == "diagnostic"
    grant = rule["benchmark"]
    context = {}
    if diagnostic:
        context = {"diagnostic_stdout_sha256": observed["receipt"], "candidates_sha256": benchmark.candidates_sha256(grant)}
    if path == reviewer["path"]:
        original = receipts[planner["path"]]
        try:
            design = _agent_receipts.benchmark_response(original)
        except ValueError as error:
            raise _routing.LeafAdmissionRejectionError(path, f"invalid design artifacts.response: {error}") from error
        key_error = None if diagnostic else benchmark.trial_key_error(original.task, "design", design)
        if problem := key_error or benchmark.design_error(design, grant["candidates"]):
            raise _routing.LeafAdmissionRejectionError(path, problem)
        if diagnostic and "ceiling_reached" in design:
            _, context["diagnostic_card_verification"] = benchmark.diagnostic_card_verification(
                rule, run["current_best"], observed, design["ceiling_reached"],
            )
    return context


def _benchmark_context(run, diagnostic):
    rule = run["config"]["loop"]
    recent = run.get("loop_feedback")
    previous = [entry["loop_feedback"] for entry in run["round_history"]
                if entry.get("loop_feedback", {}).get("falsified_constraints") and entry["round"] != recent["round"]]
    return json.dumps({
        "candidates": rule["benchmark"]["candidates"], "metric": rule["metric"], "target": rule["target"],
        "scoring": "Mean of candidate values (second column of paired_samples). Empty metrics for unscored trials. "
                   "Compare the mean of the first column to the seed: "
                   "abs(paired_baseline_mean - reference_baseline) <= baseline_relative_tolerance * reference_baseline.",
        "comparison": rule["comparison"], "current_best": run.get("current_best"),
        "recent_trial": recent, "previous_falsifications": previous[-2:], **diagnostic,
    }, separators=(",", ":"))
