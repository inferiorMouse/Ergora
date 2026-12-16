"""Publish native attempt artifacts, durable session packets and interrupted outcomes."""

import json
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import ergora.agents.backends as agent_backends
import ergora.agents.invocation as agents
import ergora.evidence.agent_sources as agent_sources
from ergora.agents import mcp_audit, mcp_scope, run_delivery
from ergora.definitions import workflows
from ergora.evidence import mcp_cleanup
from ergora.storage.assets import is_link, publish_directory
from ergora.storage.state import State, now

_ATTEMPT_ARTIFACT_SUFFIXES = (
    "",
    ".input",
    ".inventory.json",
    ".protocol",
    ".scope.json",
    ".mcp-native.jsonl",
    ".mcp-preflight.jsonl",
    ".mcp-preflight.stderr",
    ".cwd",
    ".wall.json",
    ".preparation-cleanup",
)


def attempt_artifact_paths(state: Any, run_id: str) -> list[Path]:
    """Enumerate every native run directory, working directory, or sidecar path owned by run_id."""
    if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id or run_id in (".", ".."):
        raise ValueError(f"Invalid native attempt identifier: {run_id!r}")
    storage = Path(state.root) / "runs"
    paths = [storage / f"{run_id}{suffix}" for suffix in _ATTEMPT_ARTIFACT_SUFFIXES]
    seen = {item.name for item in paths}
    prefix = f"{run_id}."
    if storage.is_dir():
        with suppress(OSError), os.scandir(storage) as entries:
            for entry in entries:
                if entry.name.startswith(prefix) and entry.name not in seen:
                    seen.add(entry.name)
                    paths.append(storage / entry.name)
    return paths


def _record_pre_launch_stage_timing(
    document: dict[str, Any],
    output: Path,
    mode: str,
    *,
    error_kind: str | None = None,
) -> None:
    if "stage_timing" in document:
        return
    binding = document.get("binding")
    backend = binding["tool"] if isinstance(binding, dict) and isinstance(binding.get("tool"), str) else "unknown"
    protocol = output.with_name(output.name + ".protocol")
    if error_kind == "FileNotFoundError" and isinstance(binding, dict) and protocol.is_dir() and not is_link(protocol):
        agents.record_telemetry(document, output, agent_backends.for_binding(binding))
    timing = agents.build_pre_launch_stage_timing(
        backend,
        mode,
        str(document.get("status", "failed")),
        document.get("started") if isinstance(document.get("started"), str) else None,
        error_kind,
    )
    try:
        if output.is_dir() and not output.is_symlink():
            document["stage_timing_sha256"] = agents.write_stage_timing(output, timing)
            document["stage_timing"] = timing
        else:
            document["stage_timing"] = timing
    except (OSError, ValueError, TypeError, RecursionError) as write_error:
        document["stage_timing"] = {
            "available": False,
            "state": "write_failed",
            "error": f"Stage timing sidecar unavailable ({type(write_error).__name__})",
        }
        document.pop("stage_timing_sha256", None)


def _seal_failed_reads(state: State, document: dict) -> None:
    native = document.get("task_mcp")
    if not native or "native" in native or "preflight" not in native:
        return
    audit = state.root / "runs" / (document["id"] + ".mcp-native.jsonl")
    # Failure can precede server startup. Never replace the original error with a missing receipt.
    with suppress(OSError, ValueError):
        native["native"] = mcp_audit.verify_native(
            audit, native["scope"]["sha256"], expected_tools=document["policy"]["capabilities"]["task_mcp"]["tools"],
        )


def verified_failed_reads(state: State, project: str, parent: str, dispatch: dict) -> dict:
    """Reopen failed native deliveries under the dispatch's original leaf and grant."""
    attempt = dispatch["agent_run_id"]
    record = agent_sources.find_run(state, project, attempt)
    if record is None or not (record.get("task_mcp") or {}).get("native"):
        return {}
    if record["status"] not in ("failed", "timed_out", "cancelled"):
        raise ValueError("Expected a failed Task MCP attempt")
    directory = state.root / "runs"
    path = directory / f"{attempt}.scope.json"
    native = record["task_mcp"]
    digest = native["scope"]["sha256"]
    scope = mcp_cleanup.read_scope(path, digest)
    prepared = workflows.inspect_input(directory / f"{attempt}.input", material=True,
                                        expected_digest=dispatch["input_digest"], expected_owner=record.get("inventory_root"))
    _verify_failed_scope(record, prepared, scope, dispatch, parent)
    mcp_scope.verify_input_inventory(prepared, scope, path)
    audit = directory / f"{attempt}.mcp-native.jsonl"
    raw = mcp_audit.read_audit(audit)
    receipt = mcp_audit.native_receipt(raw, audit, digest, expected_tools=scope["tools"])
    if not mcp_audit.same_receipt(native["native"], receipt, audit):
        raise ValueError("Task MCP native audit differs from the recorded receipt")
    adapter = agent_backends.for_binding(record["binding"])
    delivered = adapter.delivered_task_mcp_read_digests(
        directory / attempt, scope, interrupted=not record.get("host_validation"),
    )
    return mcp_audit.optional_reads(scope, raw, delivered)


def _verify_failed_scope(record, prepared, scope, dispatch, parent):
    envelope = prepared.get("leaf_envelope") or {}
    external = {**scope.get("external_artifacts", {}), **scope.get("packet_files", {})}
    grant = run_delivery.task_mcp_grant_digest(external_artifacts=external, repo_view=scope.get("repo_view"))
    if (record.get("kind") != "composition-agent-run" or record.get("formal_execution_authorized") is not False
            or record["policy"]["mode"] != dispatch["mode"] or record["input_request"] != prepared["request"]
            or record["input_digest"] != prepared["digest"] or scope["input_digest"] != prepared["digest"]
            or scope["run_id"] != record["id"] or scope["instance"] != dispatch["node"]
            or prepared["request"]["instance"] != dispatch["node"] or envelope.get("parent_run_id") != parent
            or envelope.get("dispatch_round") != dispatch["round"]
            or grant != (dispatch.get("grant_sha256") or run_delivery.task_mcp_grant_digest())):
        raise ValueError("Failed Task MCP scope differs from the original dispatch")


def _store(state: State, document: dict) -> None:
    if document.get("status") in ("failed", "timed_out", "cancelled"):
        _seal_failed_reads(state, document)
    with state.transaction() as db:
        written = db.execute("INSERT INTO agent_runs VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET document=excluded.document "
                             "WHERE agent_runs.project=excluded.project",
                             (document["id"], document["project"], json.dumps(document)))
        if written.rowcount != 1:
            raise ValueError('Agent run ID belongs to another project')


@contextmanager
def _preserve_escaping_error(escaping: BaseException | None, operation: str) -> Iterator[None]:
    try:
        yield
    except BaseException as error:
        if escaping is None:
            raise
        escaping.add_note(f'{operation}: {type(error).__name__}: {error}')


def record_interrupted_attempt(state: State, project: str, attempt: str, input_digest: str) -> None:
    """Close an orphaned writer only after its supervisor has confirmed process cleanup."""
    record = agent_sources.record(state, project, attempt)
    if (record.get("status") != "running" or record.get("input_digest") != input_digest
            or record.get("policy", {}).get("mode") != "workspace-task-mcp"):
        raise ValueError("Interrupted attempt differs from reserved workspace writer")
    record.update(status="failed", error="Writer interrupted after dispatch", finished=now())
    _store(state, record)


def _publish_session_packet(destination, values):
    if any(len(raw) > agent_sources.PACKET_BYTES for raw in values.values()):
        raise ValueError(f'Complete encoded session packet exceeds {agent_sources.PACKET_BYTES} bytes')
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = Path(tempfile.mkdtemp(prefix='.session-', dir=destination.parent))
    try:
        for name, raw in values.items():
            path = staged / name
            with path.open('xb') as stream:
                os.chmod(path, 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        agent_sources.sync_directory_chain(staged)
        publish_directory(staged, destination)
        for name, raw in values.items():
            if agent_sources.artifact(destination, name, len(raw), confirm_durable=True) != raw:
                raise ValueError('Session packet changed after durable publication')
    finally:
        if staged.exists():
            shutil.rmtree(staged)


def _store_session_final(state, folder, document, escaping=None):
    with _preserve_escaping_error(escaping, 'Could not persist original session outcome'):
        document['finished'] = now()
        _publish_session_packet(folder / 'final', {'record.json': agent_sources.encode(document)})
        _store(state, document)
