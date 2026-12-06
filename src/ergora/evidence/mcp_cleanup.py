"""Bounded MCP audit and original process cleanup evidence."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path

import ergora.definitions.bundles as definition_bundles
from ergora._paths import DATA_ROOT
from ergora.configuration import validation as contracts
from ergora.definitions import workflows
from ergora.identity import canonical_sha256
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES, MAX_SECONDS
from ergora.storage.assets import fixed_file, inventory_tree, parse_json, read_regular_with_stat, relative_path

MAX_AUDIT_BYTES = 1_000_000
MAX_INLINE_SCOPE_BYTES = 16_000_000
EXTERNAL_DESCRIPTOR_BYTES = 262_144
_REPO_DESCRIPTOR_BYTES = 2_097_152
MAX_SCOPE_BYTES = MAX_INLINE_SCOPE_BYTES + EXTERNAL_DESCRIPTOR_BYTES + _REPO_DESCRIPTOR_BYTES + 128
TOOLS = ["list", "read"]
SCOPE_SCHEMA = json.loads((DATA_ROOT / "schemas/task-mcp-scope.json").read_text(encoding="utf-8"))


def check_scope_capacity(document: dict) -> None:
    inline = document.copy()
    external = inline.pop("external_artifacts", {})
    repo = inline.pop("repo_view", {})
    inline["tools"] = TOOLS
    if len(json.dumps(inline, ensure_ascii=False).encode()) > MAX_INLINE_SCOPE_BYTES:
        raise ValueError("Complete task MCP scope exceeds 16 MB; resources were not truncated")
    if len(json.dumps(external, ensure_ascii=False).encode()) > EXTERNAL_DESCRIPTOR_BYTES:
        raise ValueError("Task MCP external artifact descriptor budget exceeded")
    if len(json.dumps(repo, ensure_ascii=False).encode()) > _REPO_DESCRIPTOR_BYTES:
        raise ValueError("Task MCP repository descriptor budget exceeded")


def read_scope(path: Path, expected: str) -> dict:
    """Authenticate the complete bounded manifest, including independently budgeted descriptors."""
    if sys.platform == "win32":
        encoded, details = read_regular_with_stat(path, max_bytes=MAX_SCOPE_BYTES, reject_symlink_ancestors=True)
        if details.st_nlink > 1 or hashlib.sha256(encoded).hexdigest() != expected:
            raise ValueError("Task MCP scope identity changed")
    else:
        with fixed_file(path.parent, path.name, "Task MCP") as (stream, details):
            if details.st_size > MAX_SCOPE_BYTES:
                raise ValueError("Task MCP scope is oversized")
            encoded = stream.read(details.st_size + 1)
            if len(encoded) != details.st_size or hashlib.sha256(encoded).hexdigest() != expected:
                raise ValueError("Task MCP scope digest mismatch")
    document = parse_json(encoded.decode(), "Task MCP scope", finite=True)
    contracts.validate(document, SCOPE_SCHEMA, "Task MCP scope")
    if len(encoded) > MAX_INLINE_SCOPE_BYTES and not {"external_artifacts", "repo_view"}.intersection(document):
        raise ValueError("Complete task MCP scope exceeds 16 MB")
    check_scope_capacity(document)
    return document


def launch_scope(configuration: dict | None) -> tuple[Path, str, Path]:
    """Validate the exact owner launcher before any client starts its stdio transport."""
    match configuration:
        case {"command": command, "args": ["-I", "-m", "ergora.agents.mcp", str(path), str(digest), str(receipt)]} if (
            command == sys.executable and len(configuration) == 2 and isinstance(configuration["args"], list)
        ):
            scope, audit = Path(path), Path(receipt)
        case _:
            raise ValueError("Expected the frozen Task MCP scope launcher")
    if not scope.is_absolute() or not audit.is_absolute() or audit.parent != audit.parent.resolve(strict=True):
        raise ValueError("Expected absolute scope and audit paths for the Task MCP launcher")
    return scope, digest, audit


def launch_tools(configuration: dict) -> list[str]:
    scope, digest, _ = launch_scope(configuration)
    return read_scope(scope, digest)["tools"]


def _digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _bounded_int(value: object, maximum: int) -> bool:
    return type(value) is int and 0 <= value <= maximum


def _valid_query(receipt: dict) -> bool:
    target, index = receipt.get("target"), receipt.get("derived_index_sha256")
    return (receipt.keys() == {"tool", "uri", "artifact_sha256", "derived_index_sha256", "target", "adapter",
                               "query_sha256", "params_sha256", "output_sha256", "output_bytes", "truncated", "wall_ms"}
            and receipt["tool"] == "artifact_query" and receipt["adapter"] in ("sqlite_ro", "structured_filter")
            and ((target == "raw" and index is None) or (target == "derived_index" and _digest(index)))
            and all(_digest(receipt[key]) for key in ("artifact_sha256", "query_sha256", "params_sha256", "output_sha256"))
            and _bounded_int(receipt["output_bytes"], MAX_OUTPUT_BYTES) and receipt["output_bytes"] > 0
            and type(receipt["truncated"]) is bool and _bounded_int(receipt["wall_ms"], MAX_SECONDS * 1000))


def _valid_slice(read: dict) -> bool:
    size, start, length = read.get("size"), read.get("offset"), read.get("bytes")
    return (read.keys() == {"uri", "kind", "sha256", "size", "offset", "bytes", "slice_sha256"}
            and read["kind"] in ("external_artifact", "repo_file") and type(size) is int
            and type(start) is int and _bounded_int(start, size) and _bounded_int(length, min(MAX_OUTPUT_BYTES, size - start))
            and _digest(read["sha256"]) and _digest(read["slice_sha256"]))


def _check_external_event(event: dict) -> None:
    tool, read = event.get("tool"), event.get("read")
    query = tool == "query" and event.get("success") is True
    mounted_read = isinstance(read, dict) and read.get("kind") in ("external_artifact", "repo_file")
    if not (query or mounted_read or "receipt_sha256" in event or "receipt" in event):
        return
    receipt = event.get("receipt") if query else read
    if (event.get("method") != "tools/call" or event.get("success") is not True
            or not isinstance(receipt, dict) or not isinstance(receipt.get("uri"), str)
            or event.get("receipt_sha256") != canonical_sha256(receipt)):
        raise ValueError("Invalid external artifact audit receipt")
    relative_path(receipt["uri"], "External artifact audit")
    if query and _valid_query(receipt) and "read" not in event:
        return
    if tool == "read" and _valid_slice(receipt) and "receipt" not in event:
        return
    raise ValueError("Invalid external artifact receipt fields")


def _check_operation(event: dict) -> None:
    if "operation" not in event and "operation_sha256" not in event:
        return
    op = event.get("operation")
    if (event.get("method") != "tools/call" or not isinstance(op, dict)
            or op.keys() != {"attempt", "commit", "tool", "success", "uri", "offset", "arguments_sha256", "output_sha256"}
            or event.get("operation_sha256") != canonical_sha256(op)
            or not isinstance(op["attempt"], str) or re.fullmatch("[a-f0-9]{32}", op["attempt"]) is None
            or (op["commit"] is not None and (not isinstance(op["commit"], str)
                or re.fullmatch("[a-f0-9]{40}(?:[a-f0-9]{24})?", op["commit"]) is None))
            or type(op["success"]) is not bool or op["success"] is not event.get("success")
            or op["tool"] != event.get("tool") or not _digest(op["arguments_sha256"]) or not _digest(op["output_sha256"])):
        raise ValueError("Invalid task operation audit receipt")
    if op["success"]:
        if not isinstance(op["uri"], str) or type(op["offset"]) is not int or op["offset"] < 0:
            raise ValueError("Invalid task operation result location")
        if op["tool"] in ("read", "query"):
            details = event.get("read" if op["tool"] == "read" else "receipt")
            if not isinstance(details, dict) or op["uri"] != details.get("uri") or op["offset"] != details.get("offset", 0):
                raise ValueError("Operation result differs from its fixed scope receipt")


def parse_audit_events(raw: bytes, label: str) -> list[dict]:
    """Decode bounded LF-framed NDJSON audit records with strict finite/unique-key JSON parsing."""
    from io import StringIO

    if len(raw) > MAX_AUDIT_BYTES:
        raise ValueError(f"{label} exceeds {MAX_AUDIT_BYTES} byte limit")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"{label} is not valid UTF-8") from error
    events: list[dict] = []
    # Audit JSONL uses LF framing; Unicode separators can occur inside JSON string values.
    for raw_line in StringIO(text, newline="\n"):
        line = raw_line[:-2] if raw_line.endswith("\r\n") else raw_line.removesuffix("\n")
        if "\r" in line:
            raise ValueError(f"{label} contains an invalid non-LF record separator")
        try:
            event = parse_json(line, label, finite=True, bounded=True)
        except RecursionError as error:
            raise ValueError(f"{label} exceeds maximum JSON nesting depth") from error
        if not isinstance(event, dict):
            raise ValueError(f"{label} records must be JSON objects")
        _check_external_event(event)
        _check_operation(event)
        events.append(event)
    return events


def _is_valid_process_identity(expected: object, pid: int) -> bool:
    """Validate a canonical Linux process identity matching processes.identity()."""
    import uuid

    if (
        not isinstance(expected, dict)
        or expected.keys() != {"pid", "start_ticks", "boot_id"}
        or type(pid) is not int
        or pid < 1
        or type(expected["pid"]) is not int
        or expected["pid"] != pid
    ):
        return False
    ticks, boot_id = expected["start_ticks"], expected["boot_id"]
    if (
        not isinstance(ticks, str)
        or not (1 <= len(ticks) <= 20 and ticks.isascii() and ticks.isdecimal())
        or (ticks != "0" and ticks.startswith("0"))
        or not isinstance(boot_id, str)
        or len(boot_id) != 36
    ):
        return False
    try:
        return str(uuid.UUID(boot_id)) == boot_id
    except ValueError:
        return False


def verify_cleanup(raw: bytes, scope_sha256: str) -> dict:
    """Bind a closed server audit to its actual original Linux process."""
    from ergora.runtime import processes

    events = parse_audit_events(raw, 'Task MCP lifecycle')
    starts = [event for event in events if event.get('event') == 'started']
    pid = starts[0].get('pid') if len(starts) == 1 else None
    if (
        len(starts) != 1
        or not events
        or events[0] is not starts[0]
        or events[-1].get('event') != 'closed'
        or any(event.get('event') == 'closed' for event in events[:-1])
        or type(pid) is not int
        or pid < 1
        or any(
            event.get('scope_sha256') != scope_sha256
            or type(event.get('pid')) is not int
            or event.get('pid') != pid
            for event in events
        )
    ):
        raise ValueError('Original task MCP server has no complete closed lifecycle')
    expected = starts[0].get('identity')
    if not _is_valid_process_identity(expected, pid):
        raise ValueError('Task MCP lifecycle differs from its original process')
    try:
        current = processes.identity(pid)
    except (FileNotFoundError, ProcessLookupError, ValueError):
        current = None
    if current == expected:
        raise ValueError('Original task MCP server is still alive')
    return {'state': 'closed', 'process': expected, 'audit_sha256': hashlib.sha256(raw).hexdigest()}


_MAX_RESOURCE_BYTES = 10_000_000


def repo_manifest_path(repo: dict) -> Path:
    return Path(repo["root"]) / (".ergora-view-" + repo["materialization_sha256"] + ".json")


def fixed_scope_bytes(root: Path, name: str, expected: str, limit: int = _MAX_RESOURCE_BYTES) -> bytes:
    with fixed_file(root, name, "Task MCP") as (stream, details):
        size = details.st_size
        if size > limit:
            raise ValueError(f"Task MCP resource size or digest mismatch: {name}")
        content = stream.read(size + 1)
    if len(content) != size or hashlib.sha256(content).hexdigest() != expected:
        raise ValueError(f"Task MCP resource size or digest mismatch: {name}")
    return content


def snapshot_assets(scope: Path, run_id: str) -> Path:
    if scope.name != f"{run_id}.scope.json":
        raise ValueError("Task MCP scope path differs from its original run")
    return scope.with_name(f"{run_id}.input") / "assets"


def _bound_inventory_root(snapshot: Path, locator: str, digest: str) -> Path:
    binding = snapshot.with_suffix(".inventory.json")
    if os.path.lexists(binding):
        with fixed_file(binding.parent, binding.name, "Attachment inventory") as (stream, details):
            if (details.st_mode & 0o222 or details.st_size > 8192
                    or json.loads(stream.read(8193)) != {"root": locator, "input_digest": digest}):
                raise ValueError("Task scope differs from the original inventory locator")
    else:
        # A graph-local snapshot inherits its owner from its original directory layout.
        parent = snapshot.parent
        owner = parent.parent if parent.name == "inputs" and not (parent / ".attachment-manifest").exists() else parent
        if locator != workflows.inventory_locator(snapshot, str(owner)):
            raise ValueError("Task scope differs from the original inventory owner")

    if locator == "snapshot:.":
        root = snapshot.parent
    elif locator.startswith("control:"):
        tail = locator.removeprefix("control:")
        root = snapshot.parent.parent
        if tail != ".":
            root /= definition_bundles.relative_path(tail, "Attachment inventory")
        if workflows.inventory_locator(snapshot, str(root)) != locator:
            raise ValueError("Task scope differs from the control-relative inventory")
    else:
        root = Path(locator)
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("Invalid attachment inventory root")
    return root


def shared_scope_root(document: dict, scope: Path | None) -> Path:
    """Reopen the compact leaf input and its inventory pin without reading ungranted sibling material."""
    if scope is None:
        raise ValueError("Shared task scope requires its original run input")
    snapshot = snapshot_assets(scope, document["run_id"]).parent
    digest, members, _ = inventory_tree(snapshot, label="Shared leaf input", reject_symlink_ancestors=True)
    if digest != document["input_digest"]:
        raise ValueError("Shared leaf input differs from the explicitly selected digest")
    request = json.loads(fixed_scope_bytes(snapshot, "request.json", members["request.json"]["sha256"]))
    inventory = request.get("attachment_inventory")
    if inventory is None or request["instance"] != document["instance"] or inventory["files"] != document["files"]:
        raise ValueError("Task scope differs from the authorized leaf input")

    root = _bound_inventory_root(snapshot, document["inventory_root"], digest)
    with fixed_file(root, ".attachment-manifest", "Attachment inventory") as (stream, details):
        if details.st_mode & 0o222 or stream.read(65) != inventory["manifest_sha256"].encode("ascii"):
            raise ValueError("Attachment inventory differs from its original manifest")
    return root
