"""Select authorized repository, packet and workspace views for each leaf."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import ergora.agents.mcp.resources as mcp_resources
from ergora.agents.repository import repo_views
from ergora.autopilot.inputs import _continuations, _grants, _patches, _sources
from ergora.autopilot.policy._types import RUN_ID_RE
from ergora.autopilot.state import _projections, _rounds
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.definitions import graph_contracts
from ergora.definitions import workflows as workflow_definitions
from ergora.storage.artifacts import VerifiedBlockFile
from ergora.storage.assets import (
    canonical_sha256,
    decode_record,
    fsync_directory,
    read_raw,
    read_regular_bytes,
    write_atomic_bytes,
    write_immutable_record,
)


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
        if total_bytes > repo_views.MAX_REPO_BYTES:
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


def verify_workspace_repo_ref(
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
            repo_views.verify_repo_materialization(view, check_git=True, verify_blobs=True)
        else:
            repo_views.verify_repo_materialization(view)
            _verify_materialized_repo_members(view)
    return view


@dataclass(frozen=True)
class WorkspaceViews:
    directory: Path
    receipts: dict
    prior: PlanningInputs


def _workspace_artifact_repo_view(
    views: WorkspaceViews,
    workspace_artifacts: list[dict[str, Any]] | None,
    producers: dict[str, dict[str, Any]],
    *,
    verify: bool = False,
) -> dict[str, Any] | None:
    for item in reversed(workspace_artifacts or ()):
        run_id = item.get("run_id")
        instance = item.get("instance")
        if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None or not isinstance(instance, str):
            continue
        producer = producers.get(instance)
        if not producer or not _matches_recorded_producer_state(item, producer):
            continue
        ws_receipt = views.receipts.get(item["uri"])
        if ws_receipt is None:
            # The incumbent can predate the latest execution and its grants.
            ws_receipt, artifact = ws_seal.load_verified_round_capture(
                views.directory, instance=instance, agent_run_id=run_id, expected_round=item["round"],
            )
            if artifact != item:
                raise ValueError("Planner artifact differs from the settled incumbent")
        recorded_head = (producer.get("workspace_receipt") or {}).get("round_end_head")
        return verify_workspace_repo_ref(views.directory, ws_receipt, recorded_head, verify=verify)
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
        for item in _grants.spilled_evidence(context)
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
    kind = _rounds.admission_coverage(run).get("kind")
    if kind not in {"workspace-loop", "optimization-loop"} or leaf.get("role") != "reviewer":
        return False
    ancestors = graph_contracts.ancestors_map(run["leaves"])[leaf["path"]]
    writers = [item for item in run["leaves"] if item["path"] in ancestors and graph_contracts.is_workspace_writer_leaf(item)]
    if not writers:
        return False
    # Advisory readers also need the candidate view. The bound reviewer must remain independent.
    if leaf["path"] == run["admission"].get("trial_roles", {}).get("reviewer") and not (
        graph_contracts.is_required_reviewer(leaf) and graph_contracts.is_independent_reviewer(writers[0], leaf)
    ):
        raise ValueError("Trial candidate view requires its independent required reviewer")
    return True


def is_pre_writer_workspace_reader(run: dict, leaf: dict) -> bool:
    slots = _rounds.trial_slots(run)
    return bool(slots and leaf["path"] not in (slots.planner, slots.writer)
                and (graph_contracts.is_readonly_agent(leaf) or graph_contracts.is_search_reader(leaf))
                and "workspace" in leaf["permissions"]["read"]
                and leaf["path"] not in _rounds.all_blind_paths(run)
                and not graph_contracts.has_workspace_writer_ancestor(run["leaves"], leaf["path"]))


def is_round_planner(run: dict, leaf: dict) -> bool:
    return bool((slots := _rounds.trial_slots(run)) and slots.planner and leaf.get("path") == slots.planner)


def receives_trial_ledger(run: dict, leaf: dict) -> bool:
    slots = _rounds.trial_slots(run)
    return bool(slots and leaf["path"] in (slots.writer, slots.planner))


@dataclass(frozen=True)
class PlanningInputs:
    execution: dict | None = None
    snapshot: dict | None = None

    @property
    def view_ref(self) -> dict | None:
        return self.snapshot["workspace_receipt"]["workspace_repo_view"] if self.snapshot else None


def planning_inputs(run: dict, leaf: dict, dispatch_round: int | None = None) -> PlanningInputs:
    """Select the last settled trial and the opening incumbent independently."""
    if not (slots := _rounds.trial_slots(run)) or (leaf["path"] != slots.planner and not is_pre_writer_workspace_reader(run, leaf)):
        return PlanningInputs()
    number = dispatch_round or run["node_states"][leaf["path"]].get("completed_round") or run["round"]
    history = run.get("round_history", ())
    latest = next((entry["node_states"][slots.writer] for entry in reversed(history)
                   if entry["round"] < number and entry.get("settlement")), None)
    head, source = _rounds.incumbent_at(run, number, slots)
    snapshot = history[source - 1]["node_states"][slots.writer] if source else None
    inputs = PlanningInputs(latest if leaf["path"] == slots.planner else None, snapshot)
    if snapshot and (snapshot["workspace_receipt"].get("workspace_repo_view") or {}).get("commit") != head:
        raise ValueError("Missing verified incumbent snapshot")
    return inputs


def _workspace_producers(run: dict, leaf: dict) -> dict:
    # A skipped direct capture must never be replaced by an older ancestor.
    if direct := _direct_workspace_producers(run, leaf):
        return direct
    leaves = run.get("leaves", ())
    ancestors = graph_contracts.ancestors_map(leaves).get(leaf["path"], set())
    states = run.get("node_states") or {}
    return {item["path"]: states.get(item["path"], {}) for item in leaves
            if item["path"] in ancestors and (graph_contracts.is_workspace_writer_leaf(item)
                                              or _projections.is_workspace_producer_leaf(run, item, states.get(item["path"])))}


def _has_readonly_fact_rich_leaf(run: dict[str, Any]) -> bool:
    config = run.get("config") or {}
    leaves = run.get("leaves") or ()
    if any(isinstance(item, dict) and ws_identity.workspace_authorized(config, item) for item in leaves):
        return False
    return any(
        isinstance(item, dict)
        and "capability" not in item
        and isinstance(item.get("path"), str)
        and _projections.is_fact_rich_narrative_blind_leaf(config, item["path"], run=run)
        for item in leaves
    )


def _initial_repo_view_restricted_to_fact_rich(run: dict[str, Any]) -> bool:
    """Return True when initial_context['repo_view'] was implicitly pinned solely for fact_rich_narrative_blind leaves."""
    config = run.get("config") or {}
    if (config.get("inputs") or {}).get("repo_view"):
        return False
    leaves = run.get("leaves") or ()
    if any(isinstance(item, dict) and ws_identity.workspace_authorized(config, item) for item in leaves):
        return False
    admission = run.get("admission") or {}
    if "fact_rich_repo_view_paths" in admission:
        return True
    return _has_readonly_fact_rich_leaf(run)


def _admitted_route_for_leaf(run: dict[str, Any], path: str) -> dict[str, Any] | None:
    routes = (run.get("admission") or {}).get("routes")
    if not isinstance(routes, list):
        return None
    return next((item for item in routes if isinstance(item, dict) and item.get("path") == path), None)


def _eligible_for_initial_repo_view(run: dict[str, Any], leaf: dict[str, Any]) -> bool:
    if "workspace" not in leaf["permissions"]["read"] or ws_identity.workspace_authorized(run["config"], leaf):
        return False
    if _has_readonly_fact_rich_leaf(run):
        route = _admitted_route_for_leaf(run, leaf["path"])
        if route is not None and route.get("requested_mode") != "repo-ro" and route.get("repo_view_mode") != "repo-ro":
            return False
    if _initial_repo_view_restricted_to_fact_rich(run):
        return _projections.is_fact_rich_narrative_blind_leaf(run["config"], leaf["path"], run=run)
    return True


def leaf_receives_initial_repo_view(run: dict, leaf: dict) -> bool:
    if not _eligible_for_initial_repo_view(run, leaf):
        return False
    return "repo_view" in (run.get("initial_context") or {})


def _resolve_leaf_repo_view(
    views: WorkspaceViews,
    run: dict,
    leaf: dict,
    workspace_artifacts: list[dict[str, Any]] | None,
    *,
    verify: bool,
) -> dict | None:
    if "workspace" not in leaf["permissions"]["read"] or ws_identity.workspace_authorized(run["config"], leaf):
        return None
    context = run["initial_context"]
    directory, prior = views.directory, views.prior
    slots = _rounds.trial_slots(run)
    if slots and workspace_artifacts and (leaf["path"] == slots.planner or is_pre_writer_workspace_reader(run, leaf)):
        raise ValueError("Planner cannot receive historical artifacts through upstream dependencies")
    if slots and prior.snapshot is not None:
        view = _workspace_artifact_repo_view(
            views, [prior.snapshot["workspace_artifact"]], {slots.writer: prior.snapshot}, verify=True,
        )
        if view is None or prior.view_ref != {"commit": view["commit"], "sha256": canonical_sha256(view)}:
            raise ValueError("Planner repository view differs from the settled incumbent")
        return view
    producers = _workspace_producers(run, leaf)
    if producers or workspace_artifacts:
        return _workspace_artifact_repo_view(views, workspace_artifacts, producers, verify=verify) if (graph_contracts.is_readonly_agent(leaf) or graph_contracts.is_search_reader(leaf)) else None
    if "repo_view" in context:
        if not _eligible_for_initial_repo_view(run, leaf):
            return None
        view = decode_record(read_regular_bytes(directory / "artifacts/repo-view.json",
                             max_bytes=2 << 20, reject_symlink_ancestors=True))
        if (view["root"] != str(directory / "artifacts/repo")
                or context["repo_view"] != {"commit": view["commit"], "sha256": canonical_sha256(view)}):
            raise ValueError("Repository view differs from its original grant")
        return view
    return None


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
    if not pin or projection.strip_repo_view or projection.strip_operator_evidence:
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


def has_packet_line(directory: Path, run: dict, leaf: dict, locations: set[tuple[str, int]]) -> bool:
    grants = _packet_grants(directory, run, leaf, _projections.effective_run_projection(run, leaf))
    counts = {}
    for path, line in locations:
        for side in ("head", "diff_base", "base"):
            if entry := grants.get(f"packet/{side}/{path}"):
                oid = entry["git_object"]
                if oid not in counts:
                    counts[oid] = mcp_resources.packet_resource(entry).line_index.total_lines
                if 0 < line <= counts[oid]:
                    return True
    return False


def leaf_read_grants(
    directory: Path,
    run: dict,
    leaf: dict,
    *,
    extra_grants: tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None] | None = None,
    attempt_run_id: str | None = None,
    verify: bool = False,
) -> tuple[dict | None, dict | None]:
    projection = _projections.effective_run_projection(run, leaf)
    if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        return None, None
    if projection.mode == _projections.PROJECTION_FACT_RICH_NARRATIVE_BLIND:
        views = WorkspaceViews(directory, {}, PlanningInputs())
        view = _resolve_leaf_repo_view(views, run, leaf, None, verify=verify)
        if not isinstance(view, dict):
            raise ValueError(
                f"Leaf {leaf['path']} under fact_rich_narrative_blind lacks its verified pinned repository view"
            )
        view_paths = _sources._repo_view_rel_paths(view)
        check_run = _sources._run_with_probed_ci_dirs(
            run,
            (view.get("repository"), (run.get("config") or {}).get("workspace_dir")),
            view_paths,
        )
        _projections.check_exposed_repo_view_paths_for_leaf(
            check_run, leaf, view_paths, projection=projection, label="Repository view",
        )
        return None, view
    context = run["initial_context"]
    external = _filter_external_grants_for_projection(
        run, leaf, _grants.external_context(directory, context, verify=verify, leaf=leaf), projection,
    )
    spilled_upstream, workspace_artifacts = extra_grants if extra_grants is not None else (None, None)
    if projection.strip_upstream_narrative:
        spilled_upstream = None
    views = WorkspaceViews(directory, {}, planning_inputs(run, leaf))
    prior = views.prior.execution
    prior_artifacts = [prior["workspace_artifact"]] if prior else []
    audience = _continuations.disclosure_audience(run, leaf, projection)
    node = (run.get("node_states") or {}).get(leaf["path"], {})
    for extra in (
        _continuations.read_grants(directory, run, leaf, projection),
        _grants.sibling_grants(directory, _grants.sibling_pointers(run, node, attempt_run_id)) if audience == "writer" else {},
        _grants.verify_spilled_upstream_grants(directory, spilled_upstream, verify=verify) if spilled_upstream else {},
        _grants.verify_workspace_artifact_grants(directory, workspace_artifacts, receipts=views.receipts,
                                                 audience=audience),
        _grants.verify_workspace_artifact_grants(directory, prior_artifacts, receipts=views.receipts),
    ):
        if extra:
            if external.keys() & extra.keys():
                raise ValueError("Spilled artifact URI collides with existing external artifact")
            external.update(extra)
    for receipt in views.receipts.values():
        _patches.check_workspace_capture_exclusions_for_receipt(run, leaf, receipt, projection)
    if mcp_resources.remaining_external_slots(external) < 0:
        raise ValueError("Combined external artifacts exceed handle limit")
    view = (
        None
        if projection.strip_repo_view
        else _resolve_leaf_repo_view(views, run, leaf, workspace_artifacts, verify=verify)
    )
    if isinstance(view, dict) and _projections.has_attachment_exclusions(run, projection):
        view_paths = _sources._repo_view_rel_paths(view)
        check_run = _sources._run_with_probed_ci_dirs(
            run,
            (view.get("repository"), (run.get("config") or {}).get("workspace_dir")),
            view_paths,
        )
        _projections.check_exposed_paths_for_leaf(
            check_run, leaf, view_paths, projection=projection, label="Repository view",
        )
    external.update(_packet_grants(directory, run, leaf, projection))
    return external or None, view
