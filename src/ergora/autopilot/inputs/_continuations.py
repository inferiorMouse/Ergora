"""Freeze original wait evidence and project only the next leaf's authorized catalog."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ergora.autopilot.inputs import _sources
from ergora.autopilot.policy._types import DispatchTicket, ExecContext
from ergora.autopilot.state import _projections, _records, _store, external_ops
from ergora.autopilot.workspace.execution import drops
from ergora.autopilot.workspace.receipts import catalog, evidence
from ergora.definitions import graph_contracts
from ergora.evidence import experiments
from ergora.identity import RUN_ID_RE, canonical_json_bytes, canonical_sha256
from ergora.storage import blobs
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.assets import decode_record, fixed_file, pinned_directory
from ergora.storage.state import State

_RESUME_URI = "continuation/resume.json"


def seal_wait(ctx: ExecContext, ticket: DispatchTicket, handoff: dict, deadline: float,
              stop_requested: Callable[[], bool]) -> None:
    """Seal before releasing workspace_lock. Never copy prior drops into a new writer's mutable directory."""
    root, identity = ticket.round_evidence_dir, ticket.round_evidence_identity
    if not root or not identity:
        raise ValueError("Missing reserved wait evidence directory")
    tables = ctx.run_dir / "artifacts/blocks"
    members = drops.seal_evidence_drops(root, identity, tables, attempt_id=ticket.agent_run_id,
                                        deadline=deadline, stop_requested=stop_requested)
    snapshot = {
        "run_id": ticket.run_id, "round": ticket.round_num, "instance": ticket.leaf["path"],
        "attempt": ticket.agent_run_id, "input_digest": ticket.input_digest, "handoff_sha256": canonical_sha256(handoff),
        "identity": identity, "members": members,
    }
    digest = blobs.put_blob(ctx.state, canonical_json_bytes(snapshot), "application/json")
    evidence._publish_evidence_bytes(ctx.run_dir / "artifacts/experiments", f"wait-{ticket.agent_run_id}", digest.encode())


def _wait_digest(directory: Path, attempt: str) -> str:
    with fixed_file(directory / "artifacts/experiments", f"wait-{attempt}", "Wait snapshot") as (stream, info):
        digest = stream.read(65).decode("ascii")
        if info.st_mode & 0o222 or len(digest) != 64:
            raise ValueError("Wait snapshot is not sealed")
    return digest


def _sealed_snapshot(ctx: ExecContext, run: dict, path: str, digest: str) -> dict:
    saved = decode_record(blobs.get_blob(ctx.state, digest))
    attempt = saved["attempt"]
    if (saved["run_id"] != run["run_id"] or saved["round"] != run["round"] or saved["instance"] != path
            or not RUN_ID_RE.fullmatch(attempt) or digest != _wait_digest(ctx.run_dir, attempt)):
        raise ValueError("Wait snapshot belongs to a different run, round or leaf")
    root = ctx.run_dir / "workspace-evidence" / f"r{run['round']:04d}-{attempt}"
    with pinned_directory(root) as fd:
        drops._verify_drop_dir_identity(root, fd, saved["identity"])
    for name, member in saved["members"].items():
        handle = experiments.sealed_handle(member)
        if (member["producer"] != "writer" or handle["locator"] != name
                or handle["provenance"] != {"run_id": attempt}):
            raise ValueError("Wait evidence differs from its sealed producer")
    return saved


def verify_wait_seal(state: State, identity: dict, attempt: str, input_digest: str, handoff: dict) -> None:
    """Recovery may reopen only the snapshot sealed while the original writer held the workspace."""
    run = {"run_id": identity["parent_run_id"], "round": identity["dispatch_round"]}
    directory = _store.run_dir(state, run["run_id"])
    saved = _sealed_snapshot(ExecContext(state, directory), run, identity["instance"], _wait_digest(directory, attempt))
    if (saved["attempt"] != attempt or saved["input_digest"] != input_digest
            or saved["handoff_sha256"] != canonical_sha256(handoff)):
        raise ValueError("Wait snapshot differs from its original attempt or handoff")


def _snapshot(ctx: ExecContext, run: dict, path: str, digest: str) -> tuple[dict, dict]:
    """Each prior wait must independently match its operation and sealed original source."""
    saved = _sealed_snapshot(ctx, run, path, digest)
    attempt = saved["attempt"]
    operation = external_ops.operation_for_attempt(ctx.state, run["run_id"], attempt)
    if (not operation or not external_ops.is_agent_external_wait(operation) or operation["state"] != "succeeded"
            or operation["leaf_path"] != path
            or not external_ops.has_completed_resolution_event(ctx.state, run["run_id"], operation["op_id"])):
        raise ValueError("Missing authenticated wait operation for this attempt")
    doc = operation["result_document"]
    if (saved["round"] != doc["round"] or saved["input_digest"] != doc["input_digest"]
            or saved["handoff_sha256"] != doc["handoff_sha256"]):
        raise ValueError("Wait evidence differs from its original handoff")
    return saved, operation


def _resume_document(saved: dict, operation: dict) -> dict:
    doc = operation["result_document"]
    return {
        "attempt": saved["attempt"],
        **{key: operation[key] for key in ("op_id", "provider", "external_handle")},
        **{key: doc[key] for key in ("paused_head", "summary", "resume_hint") if key in doc},
        **({"note": doc["resolved_note"]} if doc.get("resolved_note") else {}),
    }


def _resolved_history(ctx: ExecContext, run: dict, path: str) -> tuple[dict, dict]:
    """Rebuild all completed waits from sealed attempts, including waits without any files."""
    attempts = external_ops.completed_wait_attempts(ctx.state, run["run_id"], path, run["round"])
    refs = [_wait_digest(ctx.run_dir, attempt) for attempt in attempts]
    entries = [_resume_document(*_snapshot(ctx, run, path, digest)) for digest in refs]
    if not entries or [entry["attempt"] for entry in entries] != attempts:
        raise ValueError("Missing original resolved wait")
    notes = [{"op_id": entry["op_id"], "note": entry["note"]} for entry in entries[:-1] if "note" in entry]
    return {"round": run["round"], "snapshots": refs, "prior_resolutions": notes}, {"operations": entries}


def _load_wait(ctx: ExecContext, run: dict, leaf: dict, diagnostic: dict) -> tuple[dict, str]:
    """Bind the snapshot to the durable, completed operation even after a later launch failed."""
    root = Path(diagnostic["previous_evidence_dir"])
    attempt = root.name.removeprefix(f"r{run['round']:04d}-")
    if (not RUN_ID_RE.fullmatch(attempt)
            or root != ctx.run_dir / "workspace-evidence" / f"r{run['round']:04d}-{attempt}"):
        raise ValueError("Previous evidence directory differs from the original round and attempt")
    digest = _wait_digest(ctx.run_dir, attempt)
    saved, operation = _snapshot(ctx, run, leaf["path"], digest)
    doc = operation["result_document"]
    if (saved["attempt"] != attempt or saved["identity"] != diagnostic.get("previous_evidence_identity")
            or diagnostic.get("note") != doc.get("resolved_note")
            or any(diagnostic.get(key) != doc.get(key) for key in ("paused_head", "summary", "resume_hint"))
            or any(diagnostic.get(key) != operation.get(key) for key in ("op_id", "provider", "external_handle"))):
        raise ValueError("Wait evidence differs from its original handoff or resolution")
    return _resume_document(saved, operation), digest


def _freeze(ctx: ExecContext, run: dict, leaf: dict, uri: str, content: dict) -> dict:
    root = ctx.run_dir / "artifacts/experiments"
    raw = canonical_json_bytes(content)
    digest = blobs.put_blob(ctx.state, raw, "application/json")
    name = digest + ".json"
    evidence._publish_evidence_bytes(root, name, raw)
    handle = LocalReadOnlyArtifactStore().register(
        root, name, media_type="application/json", sealed_readonly=True, block_table_dir=root.parent / "blocks",
        provenance={"run_id": run["run_id"], "instance": leaf["path"], "round": run["round"], "uri": uri},
    )
    if handle["sha256"] != digest:
        raise ValueError("Continuation changed before sealing")
    return handle


def _writer_history(ctx: ExecContext, run: dict, leaf: dict, node: dict) -> None:
    retry = node.get("retry_context") or {}
    diag = retry.get("failure_diagnostic") or {}
    if retry.get("round") == run["round"] and diag.get("previous_evidence_dir"):
        resume, digest = _load_wait(ctx, run, leaf, diag)
        history, document = _resolved_history(ctx, run, leaf["path"])
        if digest != history["snapshots"][-1] or resume != document["operations"][-1]:
            raise ValueError("Retry does not match the latest resolved wait")
        node["wait_evidence"] = history
        node["resume_handle"] = _freeze(ctx, run, leaf, _RESUME_URI, document)
    else:
        node.pop("resume_handle", None)


def disclosure_audience(run: dict, leaf: dict, projection: _projections.LeafProjection) -> str:
    """Use one disclosure phase for workspace captures and prior experiments."""
    node = (run.get("node_states") or {}).get(leaf["path"], {})
    reports, prior = node.get("supplemental_evidence"), node.get("supplemental_experiments")
    if reports is None and prior is None:
        return "writer" if _projections.mode_b_actor(run, leaf, projection) else experiments.INITIAL
    if (projection.mode != _projections.PROJECTION_REVIEWER_FACTUAL
            or (reports is not None and (not isinstance(reports, dict) or not reports))
            or any(not isinstance(ids, list) or not ids for ids in (reports or {}).values())
            or (prior is not None and (not isinstance(prior, list) or not prior))):
        raise ValueError("Invalid supplemental evidence request")
    for ids in [*(reports or {}).values(), prior or []]:
        catalog.requested_ids(experiments.SUPPLEMENTAL, ids)
    return experiments.SUPPLEMENTAL


def _catalog(ctx: ExecContext, run: dict, leaf: dict, audience: str) -> dict | None:
    paths = ([leaf["path"]] if audience == "writer" else
             sorted(graph_contracts.ancestors_map(run["leaves"])[leaf["path"]]))
    projection = _projections.effective_run_projection(run, leaf)
    manifests = []
    for path in paths:
        history = run["node_states"][path].get("wait_evidence") or {}
        if history.get("round") != run["round"]:
            continue
        for digest in history["snapshots"]:
            saved, _ = _snapshot(ctx, run, path, digest)
            members = saved["members"]
            root = saved["identity"]["path"]
            if members and _projections.has_attachment_exclusions(run, projection):
                # Evaluate original names before replacing them with opaque IDs. Include
                # nested case-insensitive directories on either physical source.
                check_run = _sources._run_with_probed_ci_dirs(run, (run["config"].get("workspace_dir"), root), members)
                members = {name: item for name, item in members.items()
                           if _projections.attachment_visible_for_leaf(check_run, leaf, name, projection=projection)}
            if members:
                manifests.append({"run_id": run["run_id"], "round": run["round"], "ordinal": len(manifests) + 1,
                                  "grant_root": root, "block_table_dir": str(ctx.run_dir / "artifacts/blocks"),
                                  "members": members})
    requests = run["node_states"][leaf["path"]].get("supplemental_experiments", ())
    if not manifests and not requests:
        return None
    packed = catalog.build_experiment_catalog(manifests, audience=audience, requested_opaque_ids=requests)
    # Keep the original ordinals for stable opaque IDs, but disclose no empty commentary-only slots.
    packed["experiments"] = {
        key: entry for key, entry in packed["experiments"].items()
        if entry["manifest"]["members"] or entry["manifest"]["opaque_inventory"]
    }
    return packed if packed["experiments"] else None


def prepare(ctx: ExecContext, run: dict, leaf: dict) -> None:
    """One descriptor, regardless of how many attempts or experiment members are retained."""
    node = run["node_states"][leaf["path"]]
    node.pop("experiment_catalog", None)
    projection = _projections.effective_run_projection(run, leaf)
    audience = disclosure_audience(run, leaf, projection)
    if audience == "writer":
        _writer_history(ctx, run, leaf, node)
    elif projection.mode != _projections.PROJECTION_REVIEWER_FACTUAL:
        return
    if packed := _catalog(ctx, run, leaf, audience):
        for entry in packed["experiments"].values():
            blobs.put_blob(ctx.state, canonical_json_bytes(entry["manifest"]), "application/json")
        node["experiment_catalog"] = _freeze(ctx, run, leaf, "experiments", packed)


def read_grants(directory: Path, run: dict, leaf: dict, projection: _projections.LeafProjection) -> dict:
    node = (run.get("node_states") or {}).get(leaf["path"], {})
    audience = disclosure_audience(run, leaf, projection)
    writer = audience == "writer"
    grants = {}
    for key, uri in (("experiment_catalog", "experiments"), ("resume_handle", _RESUME_URI)):
        if not (handle := node.get(key)):
            continue
        expected = {"run_id": run["run_id"], "instance": leaf["path"], "round": run["round"], "uri": uri}
        if (handle.get("provenance") != expected or handle.get("locator") != handle["sha256"] + ".json"
                or (not writer and (key == "resume_handle" or projection.mode != _projections.PROJECTION_REVIEWER_FACTUAL))):
            raise ValueError("Continuation grant differs from the authorized attempt")
        root, tables = directory / "artifacts/experiments", directory / "artifacts/blocks"
        grant = {"handle": experiments.sealed_handle({"handle": handle}), "grant_root": str(root), "block_table_dir": str(tables)}
        ctx = ExecContext(_records.database(directory), directory)
        if uri == "experiments":
            packed = experiments.load_catalog(grant)
            if packed != _catalog(ctx, run, leaf, audience):
                raise ValueError("Experiment catalog differs from its original grants or requested audience")
            for entry in packed["experiments"].values():
                blobs.get_blob(ctx.state, entry["manifest_sha256"])
        else:
            history, document = _resolved_history(ctx, run, leaf["path"])
            if node.get("wait_evidence") != history or handle["sha256"] != canonical_sha256(document):
                raise ValueError("Continuation differs from the resolved operations")
            LocalReadOnlyArtifactStore().verify(handle, grant_root=root, block_table_dir=tables, verify_all_blocks=True)
        grants[uri] = grant
    if node.get("supplemental_experiments") and "experiments" not in grants:
        raise ValueError("Missing requested experiment catalog")
    return grants
