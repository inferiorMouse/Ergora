"""Rebuild report provenance from the original prompt and its authenticated read grants."""

from __future__ import annotations

from collections.abc import Iterator

from ergora.agents.attempts import run_delivery
from ergora.agents.mcp import resources
from ergora.agents.mcp.view import ResourceView
from ergora.definitions import evidence_report
from ergora.identity import sha256
from ergora.storage.state import State


def _scoped_records(view: ResourceView, references: set[str]) -> Iterator[dict]:
    """No live lookup. Git objects are opened by their frozen OID only when cited."""
    for uri, item in view.document["files"].items():
        aliases = []
        for source in item["sources"]:
            if source.get("kind") == "operator_evidence":
                aliases.extend((source["name"], f"operator-evidence/{source['ordinal']:04d}"))
        yield {"uri": uri, "aliases": aliases, "sha256": item["sha256"]}
    for uri, resource in view.external.items():
        origin = resource.handle["provenance"]
        aliases = [origin.get("name")] if uri.startswith("evidence/") else []
        if uri.startswith("context/"):
            aliases.append(origin.get("source"))
        yield {"uri": uri, "aliases": aliases, "sha256": resource.handle["sha256"]}
    for uri, packet in view.packet_files.items():
        path = uri.split("/", 2)[-1]
        aliases = [uri, f"{packet['commit']}:{path}", packet["git_object"]]
        if references.intersection([*aliases, packet["sha256"], "sha256:" + packet["sha256"]]):
            resources.packet_resource(packet)
            yield {"aliases": aliases, "sha256": packet["sha256"], "git_object": packet["git_object"]}
    repo = view.document.get("repo_view") or {}
    # A digest-only locator must find *all* matching paths in the grant, independently
    # of other citations. Ordinary URI/path lookups keep zero-copy reads lazy.
    by_digest = any(sha256(ref.removeprefix("sha256:")) for ref in references)
    digests: dict[str, str] = {}
    for uri, file in view.repo_files.items():
        path = uri.removeprefix("repo/")
        aliases = [uri, path]
        if path not in repo.get("overlay", {}):
            aliases.append(f"{repo['commit']}:{path}")
        oid = file.get("git_object")
        if oid:
            aliases.append(oid)
        digest = file.get("sha256")
        if not digest:
            if not by_digest and not references.intersection(aliases):
                continue
            if oid not in digests:
                blob = resources.repo_resource(view.contents, uri)
                if not isinstance(blob, resources._GitBlobResource) or not oid:
                    raise ValueError("Frozen repository file has no content identity")
                digests[oid] = blob.sha256
            digest = digests[oid]
        yield {"aliases": aliases, "sha256": digest, "git_object": oid}


def assess(state: State, run: dict, prepared: dict, payload: dict, *, trusted_envelope: bool) -> dict:
    """Use the same inputs at invocation and cold inspection. Never echo a private locator."""
    records = list(prepared["request"].get("inlined_evidence", ()))
    if trusted_envelope:
        records.extend((prepared.get("leaf_envelope") or {}).get("report_sources", ()))
    else:
        records.append({"reference": "task", "sha256": prepared["request"]["task_sha256"]})
    if payload["sources"] and run["policy"]["mode"] in ("task-mcp", "workspace-task-mcp"):
        path, scope, _ = run_delivery.verified_input_scope(state, run, prepared, run.get("scope_grant_sha256"))
        with ResourceView(scope, scope=path) as view:
            view.verify_external_contents()
            records.extend(_scoped_records(view, {row["reference"] for row in payload["sources"]}))
    return evidence_report.assess_report_sources(payload, frozen_sources=records, redact=True)


def project_observation(state: State, observed: dict) -> None:
    """A saved status is never evidence of resolution, even if the result remains readable."""
    run, result = observed["run"], observed["result"]
    for key in evidence_report.PROVENANCE_FIELDS:
        run.pop(key, None)
    prepared = observed["input"]
    if not prepared["available"] or not observed["prompt"]["available"] or not result["available"]:
        return
    leaf = next(item for item in prepared["composition"]["instances"] if item["path"] == prepared["request"]["instance"])
    if run["status"] != "succeeded" or not evidence_report.is_evidence_report_leaf(leaf):
        return
    trusted = run.get("trusted_report_envelope") is True
    try:
        public = evidence_report.public_audience_from_input(
            prepared["task"], prepared.get("leaf_envelope"), trusted_envelope=trusted)
        if not isinstance(result.get("document"), dict):
            raise ValueError("Invalid report document")
        payload = evidence_report.validate_evidence_report_document(result["document"], public_audience=public)
        metadata = assess(state, run, prepared, payload, trusted_envelope=trusted)
    except (OSError, ValueError, RecursionError):
        observed["result"] = {"available": False, "state": "mismatch", "error": "Report or frozen inputs failed verification"}
        return
    run.update(metadata)
    result.update(metadata)
    if payload["html"]:
        result["report_html"] = payload["html"]
