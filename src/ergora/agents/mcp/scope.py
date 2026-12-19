"""Admit Skill attachments and publish immutable per-attempt tool and resource grants."""

import base64
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, TypedDict, Unpack

import ergora.agents.mcp.resources as mcp_resources
import ergora.agents.mcp.view as mcp_view
from ergora.definitions import workflows
from ergora.definitions.graph_contracts import web_search_granted
from ergora.definitions.workflows import operator_evidence_uri
from ergora.evidence import mcp_cleanup
from ergora.storage.assets import (
    fixed_directory,
    fixed_file,
    write_atomic_bytes,
)


def check_available() -> None:
    if sys.platform != "linux":
        raise ValueError("Native task MCP currently requires Linux no-follow file descriptors; use WSL2")
    if importlib.util.find_spec("mcp") is None:
        raise ValueError("Task MCP requires the optional dependency: pip install 'ergora[task-mcp]'")


def _attachment_labels(uninlined: list[tuple[str, str]]) -> list[str]:
    """Keep plain bundle-relative paths unless uninlined URIs collide on name."""
    counts: dict[str, int] = {}
    for _, name in uninlined:
        counts[name] = counts.get(name, 0) + 1
    disambiguated = {uri for uri, name in uninlined if counts[name] > 1}
    pending = set(disambiguated)
    while pending:
        pending = {uri for uri, name in uninlined if uri not in disambiguated and name in pending}
        disambiguated.update(pending)
    return sorted(uri if uri in disambiguated else name for uri, name in uninlined)


def uninlined_skill_attachments(
    store_root: Path | str,
    leaf: dict[str, Any],
    *,
    bundle_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
    include_optional: bool = False,
) -> list[str]:
    """Deterministically list non-inlined Skill attachment paths without Linux-only checks."""
    cache = {} if bundle_cache is None else bundle_cache
    projected = workflows.projected_resources(Path(store_root), leaf, cache)
    uninlined: list[tuple[str, str]] = [
        (uri, str(item["name"]))
        for uri, item in projected.items()
        if (not mcp_resources.is_inlined_in_prompt(uri, item) if include_optional
            else mcp_resources.is_required_attachment(uri, item))
    ]
    return _attachment_labels(uninlined)


def _backend_modes(label: str, supported_modes: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if supported_modes is not None:
        return tuple(supported_modes)
    import ergora.agents.backend_adapters.registry as agent_backends

    try:
        return agent_backends.supported_modes(label)
    except ValueError:
        return ()


def text_only_skill_attachment_remediation(
    tool: str,
    *,
    supported_modes: tuple[str, ...] | list[str] | None = None,
    platform: str | None = None,
    task_mcp_available: bool | None = None,
) -> str:
    """Return accurate backend- and OS-aware remediation for unreadable text-only Skill attachments."""
    current_platform = sys.platform if platform is None else platform
    label = tool.strip() if isinstance(tool, str) and tool.strip() else "the selected backend"
    modes = _backend_modes(label, supported_modes)
    if current_platform != "linux":
        if "task-mcp" in modes:
            return (
                "Inline required guidance into SKILL.md for portable text-only execution, "
                "or run on Linux/WSL2 where attachment delivery modes are available."
            )
        return (
            "Inline required guidance into SKILL.md for portable text-only execution, "
            "or run on Linux/WSL2 with an attachment-capable backend such as codex or claude-code "
            f"({label} does not expose fixed Skill attachments)."
        )
    mcp_installed = (importlib.util.find_spec("mcp") is not None) if task_mcp_available is None else task_mcp_available
    if "task-mcp" in modes:
        action = (
            f"Use --mode task-mcp with {label}"
            if mcp_installed
            else f"Install 'ergora[task-mcp]' (pip install 'ergora[task-mcp]') and use --mode task-mcp with {label}"
        )
        return (
            f"{action} on Linux to expose fixed Skill attachments, "
            "or inline required guidance into SKILL.md for portable text-only execution."
        )
    prereq = "" if mcp_installed else "install the optional MCP extra and "
    return (
        f"Inline required guidance into SKILL.md for portable text-only execution "
        f"({label} does not expose fixed Skill attachments; {prereq}use a Linux attachment-capable backend "
        "such as codex or claude-code if attachments must remain external)."
    )


def text_only_skill_attachment_diagnostic(
    leaf_path: str,
    attachments: list[str],
    *,
    tool: str,
    platform: str | None = None,
    task_mcp_available: bool | None = None,
) -> dict[str, Any]:
    """Build a non-blocking diagnostic entry for Skill attachments unreadable in text-only mode."""
    shown = ", ".join(attachments[:6])
    extra = f" (+{len(attachments) - 6} more)" if len(attachments) > 6 else ""
    return {
        "code": "text_only_unreadable_skill_attachments",
        "severity": "warning",
        "leaf": leaf_path,
        "tool": tool,
        "attachments": list(attachments),
        "message": (
            f"Leaf {leaf_path} in text-only mode cannot read {len(attachments)} uninlined "
            f"Skill attachment(s): {shown}{extra}."
        ),
        "remediation": text_only_skill_attachment_remediation(
            tool, platform=platform, task_mcp_available=task_mcp_available,
        ),
    }


def scope_resources(assets: Path, leaf: dict, request: dict) -> dict:
    projected = workflows.projected_resources(assets, leaf, {}, "Task MCP", for_scope=True)
    for ordinal, evidence in enumerate(request.get("operator_evidence", ()), 1):
        uri = evidence["uri"]
        if (uri != operator_evidence_uri(ordinal, evidence["sha256"]) or evidence["ordinal"] != ordinal
                or uri in projected):
            raise ValueError("Task MCP operator evidence URI differs from its unique sealed member")
        source = {key: evidence[key] for key in ("ordinal", "name", "sha256", "size")}
        projected[uri] = {"bundle": assets, "name": uri, "sha256": evidence["sha256"],
                          "sources": [{"kind": "operator_evidence", **source}]}
    return projected


def _local_scope_entries(prepared: dict, leaf: dict, run_id: str, destination: Path, reference_input: bool) -> dict:
    assets = Path(prepared["path"]) / "assets"
    if reference_input:
        if assets.absolute() != mcp_cleanup.snapshot_assets(destination, run_id).absolute():
            raise ValueError("Task MCP file-backed scope requires the original run input snapshot")
        with fixed_directory(assets, "Task MCP"):
            pass  # Check the entire input path even when the leaf has no resources.
    projected = scope_resources(assets, leaf, prepared["request"])
    entries = {}
    for uri, item in projected.items():
        if reference_input:
            path = item["bundle"] / item["name"]
            asset_path = path.relative_to(assets).as_posix()
            name = (Path(f"{run_id}.input") / "assets" / asset_path).as_posix()
            with fixed_file(destination.parent, name, "Task MCP") as (_, details):
                entry = {"size": details.st_size, "asset_path": asset_path}
        else:
            content = mcp_cleanup.fixed_scope_bytes(item["bundle"], item["name"], item["sha256"])
            entry = {"size": len(content), "content_base64": base64.b64encode(content).decode("ascii")}
        entries[uri] = {**entry, "sha256": item["sha256"], "sources": item["sources"]}
    return entries


def scope_tools(external_artifacts: dict | None, repo_view: dict | None, *, web_search: bool = False) -> list[str]:
    grants = external_artifacts or {}
    tools = set(mcp_cleanup.TOOLS)
    if web_search:
        tools.add("web_search")
    if any(not uri.startswith("packet/") for uri in grants):
        tools.add("query")
    if repo_view is not None:
        tools.add("grep")
    if repo_view is not None or any(uri.startswith(("context/", "packet/")) for uri in grants):
        tools.add("outline")
    return sorted(tools)


class ScopeMounts(TypedDict, total=False):
    external_artifacts: dict | None
    repo_view: dict | None
    max_response_bytes: int | None
    exhaustive_ingestion: list[str]


def _mount_grants(document: dict, leaf: dict, external_artifacts: dict | None, repo_view: dict | None) -> dict | None:
    packet_files = {uri: grant for uri, grant in (external_artifacts or {}).items() if uri.startswith("packet/")}
    if packet_files:
        if any(not workflows.scope_covers("workspace/" + uri.split("/", 2)[-1], leaf["permissions"]["read"])
               for uri in packet_files):
            raise ValueError("Packet sources exceed the workspace read grant")
        document["packet_files"] = packet_files
        external_artifacts = {k: v for k, v in (external_artifacts or {}).items() if k not in packet_files}
    if external_artifacts:
        document["external_artifacts"] = external_artifacts
    if repo_view is not None:
        if "workspace" not in leaf["permissions"]["read"]:
            raise ValueError("Repository view requires an explicit workspace read grant")
        document["repo_view"] = repo_view
    return external_artifacts


def freeze(prepared: dict, run_id: str, destination: Path, *, reference_input: bool = False,
           **mounts: Unpack[ScopeMounts]) -> dict:
    """Consume an already-verified input and freeze only the selected structural chain."""
    if unknown := mounts.keys() - ScopeMounts.__annotations__.keys():
        raise TypeError(f"Unknown Task MCP scope options: {sorted(unknown)}")
    external_artifacts, repo_view = mounts.get("external_artifacts"), mounts.get("repo_view")
    max_response_bytes = mounts.get("max_response_bytes")
    leaf = next(item for item in prepared["composition"]["instances"] if item["path"] == prepared["request"]["instance"])
    inventory = prepared["request"].get("attachment_inventory")
    if inventory is not None:
        if Path(prepared["path"]).absolute() != mcp_cleanup.snapshot_assets(destination, run_id).parent.absolute():
            raise ValueError("Shared task scope requires its original run input")
        entries = inventory["files"]
    else:
        check_available()
        entries = _local_scope_entries(prepared, leaf, run_id, destination, reference_input)
    document = {"schema_version": 2 if inventory is not None else 1, "kind": "task-mcp-scope", "run_id": run_id,
                "input_digest": prepared["digest"], "instance": leaf["path"],
                "tools": scope_tools(external_artifacts, repo_view, web_search=web_search_granted(leaf)),
                "files": dict(sorted(entries.items()))}
    if "web_search" in document["tools"]:
        document["network"] = leaf["permissions"]["network"]
    if exhaustive := mounts.get("exhaustive_ingestion"):
        document["exhaustive_ingestion"] = sorted(exhaustive)
    if max_response_bytes is not None:
        document["max_response_bytes"] = max_response_bytes
    external_artifacts = _mount_grants(document, leaf, external_artifacts, repo_view)
    if inventory is not None:
        document["inventory_root"] = workflows.inventory_locator(Path(prepared["path"]), prepared["inventory_root"])
    with mcp_view.ResourceView(document, scope=destination):
        pass
    encoded = json.dumps(document, sort_keys=True, ensure_ascii=False).encode("utf-8")
    if external_artifacts:
        destination.with_name(run_id + ".queries").mkdir(mode=0o700, exist_ok=True)
    write_atomic_bytes(destination, encoded, mode=0o600, exclusive=True)
    return {"path": str(destination), "sha256": hashlib.sha256(encoded).hexdigest(),
            "files": len(entries) + len(document.get("packet_files", {})) + len(external_artifacts or {}) + len((repo_view or {}).get("files", {})),
            "input_digest": prepared["digest"], "instance": leaf["path"]}


def verify_input_inventory(prepared: dict, scope: dict, path: Path) -> None:
    """Reconstruct the exact resource selection from the original admitted leaf."""
    leaf = next(item for item in prepared["composition"]["instances"] if item["path"] == prepared["request"]["instance"])
    if ("web_search" in scope["tools"]) != web_search_granted(leaf):
        raise ValueError("Task MCP search grant differs from the original input")
    inventory = prepared["request"].get("attachment_inventory")
    if inventory is None:
        expected = _local_scope_entries(prepared, leaf, scope["run_id"], path, True)
    else:
        expected = inventory["files"]
    if scope["files"] != expected or scope["schema_version"] != (2 if inventory is not None else 1):
        raise ValueError("Task MCP inventory differs from the original input")
