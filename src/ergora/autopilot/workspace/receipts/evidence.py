"""Publish read-only evidence members and verify their indexed grants."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import catalog
from ergora.autopilot.workspace.receipts import report as ws_report
from ergora.evidence import experiments
from ergora.identity import canonical_sha256, sha256_bytes
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.assets import (
    canonical_json_bytes,
    fixed_directory,
    fixed_file,
    fsync_directory,
    make_publish_temp_name,
    pinned_directory,
    publish_exclusive_at,
    relative_path,
)


def _publish_evidence_bytes(root: Path, locator: str, raw: bytes) -> None:
    target = root / relative_path(locator, "Captured evidence")
    with fixed_directory(target.parent, "Captured evidence", create=True), pinned_directory(target.parent) as fd:
        try:
            _link_exclusive_sealed(target, raw, [], dir_fd=fd)
        except FileExistsError:
            _verify_existing_sealed(target.parent, target.name, raw, len(raw), dir_fd=fd)


def _evidence_name(rel: str) -> str:
    try:
        relative_path(rel, "Evidence")
        if (len(rel.encode()) <= 960 and rel.split("/")[0].lower() not in {"index.md", "contents.md", "_encoded"}):
            return rel
    except ValueError:
        pass
    prefix = "notes/" if rel.startswith("notes/") else ""
    return prefix + "_encoded/" + hashlib.sha256(rel.encode()).hexdigest()


class EvidenceFile(NamedTuple):
    rel: str
    name: str
    raw: bytes
    media_type: str
    provenance: str
    opaque_id: str
    detected_format: str
    size: int
    clipped: bool


def _evidence_index(rows: list[dict]) -> tuple[str, str | None]:
    if not rows:
        return "", None
    heading = "# Writer submissions · untrusted\nopaque_id | detected_format | size_bytes\n---|---|---:\n"
    lines = [f"{row['opaque_id']} | {row['detected_format']} | {row['size_bytes']}\n"
             for row in sorted(rows, key=lambda r: r["opaque_id"])]
    return "Writer submissions are listed separately by opaque ID.\n", heading + "".join(lines)


def _prepare_evidence_view(
    collection: ws_drops._DropCollection, receipt: dict,
) -> tuple[list[EvidenceFile], tuple[str, str | None]]:
    """Classify all drops before rendering anything reachable by a reviewer."""
    rows, records = [], []
    capture = {key: receipt[key] for key in ("agent_run_id", "instance", "round", "round_end_head")}
    for rel, raw, size, clipped, detected in collection.files:
        media = "application/octet-stream" if detected == "binary" else "text/plain"
        name = _evidence_name(rel)
        origin = catalog.classify_provenance(name, producer="writer")
        opaque = canonical_sha256([capture, rel, size, hashlib.sha256(raw).hexdigest()])
        records.append(EvidenceFile(rel, name, raw, media, origin, opaque, detected, size, clipped))
        if origin == catalog.PROVENANCE_WRITER_SUBMISSION:
            rows.append(catalog.submission_inventory_item(opaque, detected, media, size))
    # A notes-only capture has a sealed private manifest, but no public drop inventory.
    return records, _evidence_index(rows) if rows or not records else ("# No writer submissions\n", None)


def _publish_evidence_view(
    run_dir: Path, request: ws_identity.CaptureRequest, records: list[EvidenceFile], pages: tuple[str, str | None],
) -> str:
    root = run_dir / "artifacts/workspace"
    prefix = f"evidence-{request.agent_run_id}"
    handles = {}
    store = LocalReadOnlyArtifactStore()

    def publish(name, raw, media_type="text/plain", *, item: EvidenceFile | None = None):
        origin = item.provenance if item else catalog.PROVENANCE_HOST_OBSERVATION
        provenance = {"run_id": request.agent_run_id, "provenance": origin, "clipped": bool(item and item.clipped)}
        locator = f"{prefix}/{item.opaque_id if item else name}"
        _publish_evidence_bytes(root, locator, raw)
        handle = store.register(root, locator, media_type=media_type, sealed_readonly=True,
                                format_hint=item.detected_format if item else "markdown",
                                provenance=provenance, block_table_dir=root.parent / "blocks")
        if handle["sha256"] != hashlib.sha256(raw).hexdigest() or handle["size_bytes"] != len(raw):
            raise ValueError("Evidence changed before sealing")
        if name in handles:
            raise ValueError("Duplicate sealed evidence name")
        handles[name] = handle

    for item in records:
        ws_identity._check_capture_controls(request.deadline, request.stop_requested)
        publish(item.name, item.raw, item.media_type, item=item)
    summary, inventory = pages
    publish("INDEX.md", (inventory or summary).encode())
    manifest = canonical_json_bytes(handles)
    if len(manifest) > ws_report._MAX_RECEIPT_SIDECAR_BYTES:
        raise ValueError("Evidence manifest exceeds capture capacity")
    _publish_evidence_bytes(root, prefix + ".json", manifest)
    return hashlib.sha256(manifest).hexdigest()


def evidence_handles(root: Path, receipt: dict, *, verify: bool, audience: str = experiments.REVIEWER) -> dict:
    """Grant raw writer submissions by opaque ID for on-demand reads, never commentary."""
    experiments.check_audience(audience)
    if "evidence_manifest_sha256" not in receipt:
        return {}
    prefix = f"evidence-{receipt['agent_run_id']}"
    with fixed_file(root, prefix + ".json", "Evidence manifest") as (stream, info):
        raw = stream.read(ws_report._MAX_RECEIPT_SIDECAR_BYTES + 1)
        if info.st_mode & 0o222 or hashlib.sha256(raw).hexdigest() != receipt["evidence_manifest_sha256"]:
            raise ValueError("Evidence manifest differs from the workspace receipt")
    handles = json.loads(raw)
    if not isinstance(handles, dict) or "INDEX.md" not in handles or len(handles) > ws_drops.MAX_EVIDENCE_FILES + 1:
        raise ValueError("Invalid evidence directory inventory")
    visible = {}
    for name, handle in handles.items():
        handle = experiments.sealed_handle({"handle": handle})
        host = name == "INDEX.md"
        origin = catalog.classify_provenance(name, producer="host" if host else "writer")
        provenance = handle["provenance"]
        locator = handle["locator"]
        opaque = locator.removeprefix(prefix + "/")
        if (provenance.get("run_id") != receipt["agent_run_id"] or provenance.get("provenance") != origin
                or not locator.startswith(prefix + "/") or (opaque != name if host else not ws_identity._SHA256_RE.fullmatch(opaque))):
            raise ValueError("Evidence file belongs to a different capture")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=root, block_table_dir=root.parent / "blocks",
                                                verify_all_blocks=True)
        if audience in experiments.FULL or (host and ws_report.has_submissions(receipt)):
            visible[name] = handle
        elif origin == catalog.PROVENANCE_WRITER_SUBMISSION:
            visible[opaque] = {**handle, "provenance": {**provenance, "untrusted_writer_submission": True}}
    return visible


def _host_name(members: dict, name: str) -> str:
    roots = {path.partition("/")[0] for path in members}
    while name in roots:
        name = "_" + name
    return name


def measurement_manifest(run_dir: Path, receipt: dict, contract: dict, ref: str, *, host_summary: bytes | None = None) -> dict:
    """Bind a host receipt and its sealed raw drops without copying any experiment payloads."""
    root = run_dir / "artifacts"
    tables = root / "blocks"
    store = LocalReadOnlyArtifactStore()
    provenance = {"run_id": run_dir.name, "op_id": contract["op_id"]}
    handle = store.register(
        root, f"measurements/{ref}.json", media_type="application/json", sealed_readonly=True,
        block_table_dir=tables, provenance=provenance,
    )
    if handle["sha256"] != ref:
        raise ValueError("Experiment receipt differs from original measurement")
    originals = evidence_handles(root / "workspace", receipt, verify=False, audience="writer")
    members = {}
    for name, source in originals.items():
        if name == "INDEX.md":
            continue
        members[name] = {"handle": {**source, "locator": "workspace/" + source["locator"]},
                         "producer": "writer", "clipped": source["provenance"]["clipped"]}
    members[_host_name(members, "measurement.json")] = {"producer": "host", "handle": handle}
    if host_summary is not None:
        digest = sha256_bytes(host_summary)
        locator = f"measurements/{digest}.md"
        _publish_evidence_bytes(root, locator, host_summary)
        summary = store.register(
            root, locator, media_type="text/markdown; charset=utf-8", format_hint="markdown", sealed_readonly=True,
            block_table_dir=tables, provenance={**provenance, "authority_effect": "none"},
        )
        if summary["sha256"] != digest:
            raise ValueError("Host summary changed before sealing")
        members[_host_name(members, "host_summary.md")] = {"producer": "host", "authority_effect": "none", "handle": summary}
    manifest: dict = {"run_id": run_dir.name, "round": contract["round"], "ordinal": contract["ordinal"],
                      "grant_root": str(root), "block_table_dir": str(tables), "members": members}
    risk_flags = (receipt.get("acceptance_check") or {}).get("optimization_risk_flags")
    if isinstance(risk_flags, list) and risk_flags:
        manifest["optimization_risk_flags"] = [dict(item) for item in risk_flags if isinstance(item, dict)]
    return manifest


def verify_host_summary(run_dir: Path, contract: dict, manifest: dict, digest: str | None) -> None:
    """Authenticate the original advisory file even when no later leaf consumed it."""
    root = run_dir / "artifacts"
    members = manifest.get("members")
    if not isinstance(members, dict) or not all(isinstance(item, dict) for item in members.values()):
        raise ValueError("Invalid host measurement manifest")
    writers = {name: item for name, item in members.items() if item.get("producer") == "writer"}
    summary_name = _host_name(writers, "host_summary.md")
    expected = {_host_name(writers, "measurement.json")}
    if digest is not None:
        expected.add(summary_name)
    if (experiments.roots(manifest) != (root, root / "blocks") or manifest.get("run_id") != run_dir.name
            or any(manifest.get(k) != contract[k] for k in ("round", "ordinal"))
            or members.keys() - writers.keys() != expected):
        raise ValueError("Host summary inventory differs from the measurement readback")
    if digest is None:
        return
    member = members[summary_name]
    handle = experiments.sealed_handle(member)
    if (member != {"producer": "host", "authority_effect": "none", "handle": handle}
            or handle["sha256"] != digest or handle["locator"] != f"measurements/{digest}.md"
            or handle["media_type"] != "text/markdown; charset=utf-8" or handle["format_hint"] != "markdown"
            or handle["provenance"] != {"run_id": run_dir.name, "op_id": contract["op_id"], "authority_effect": "none"}):
        raise ValueError("Host summary differs from the measurement readback")
    LocalReadOnlyArtifactStore().verify(handle, grant_root=root, block_table_dir=root / "blocks", verify_all_blocks=True)


def _verify_existing_sealed(
    root: Path, locator: str, expected: bytes, max_bytes: int, *, dir_fd: int | None = None,
) -> None:
    if dir_fd is not None and os.open in os.supports_dir_fd and os.name == "posix":
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(locator, flags, dir_fd=dir_fd)
        with os.fdopen(descriptor, "rb") as stream:
            details = os.fstat(stream.fileno())
            if not stat.S_ISREG(details.st_mode):
                raise ValueError(f"Workspace artifact {locator} must be a regular file")
            if details.st_mode & 0o222:
                raise ValueError(f"Workspace artifact {locator} is writable")
            existing = stream.read(max_bytes + 1)
    else:
        with fixed_file(root, locator, "Workspace artifact") as (stream, details):
            if os.name == "posix" and details.st_mode & 0o222:
                raise ValueError(f"Workspace artifact {locator} is writable")
            existing = stream.read(max_bytes + 1)
    if existing != expected:
        raise ValueError(f"Workspace artifact {locator} differs from verified host capture")


def _supports_dir_fd_publish() -> bool:
    return (
        os.name == "posix"
        and os.open in os.supports_dir_fd
        and os.link in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
    )


def _link_exclusive_sealed_dir_fd(
    dir_fd: int, path: Path, data: bytes, created_names: list[str], *, mode: int = 0o400,
) -> None:
    root, name = path.parent, path.name
    temp_name = make_publish_temp_name(name)
    temp_created = False
    recorded = False

    def _mark_linked() -> None:
        nonlocal recorded
        if not recorded:
            created_names.append(name)
            recorded = True

    try:
        descriptor = os.open(
            temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dir_fd,
        )
        temp_created = True
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        publish_exclusive_at(dir_fd, temp_name, name, on_linked=_mark_linked)
        temp_created = False
        _mark_linked()
        fsync_directory(root)
    finally:
        if temp_created:
            with suppress(OSError):
                os.unlink(temp_name, dir_fd=dir_fd)


def _link_exclusive_sealed(
    path: Path, data: bytes, created_names: list[str], *, dir_fd: int | None = None, mode: int = 0o400,
) -> None:
    """Atomically link a read-only file into the pinned directory, track ownership immediately, then fsync."""
    if os.name == "posix":
        if dir_fd is None or not _supports_dir_fd_publish():
            raise OSError(errno.ENOSYS, "POSIX workspace capture requires dir_fd-capable publication")
        _link_exclusive_sealed_dir_fd(dir_fd, path, data, created_names, mode=mode)
        return
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    temp_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_path, mode)
        os.rename(temp_path, path)
        created_names.append(path.name)
        if not (mode & 0o222) and (path.lstat().st_mode & 0o222):
            raise OSError(errno.EACCES, f"Sealed workspace capture remained writable after chmod: {path.name}")
        fsync_directory(path.parent)
    finally:
        if temp_path.exists():
            with suppress(OSError):
                os.chmod(temp_path, 0o600)
                temp_path.unlink(missing_ok=True)


def _rollback_created_names(root: Path, rollback_fd: int | None, created_names: list[str]) -> None:
    for name in reversed(created_names):
        with suppress(OSError):
            if os.name == "posix":
                if rollback_fd is not None and _supports_dir_fd_publish():
                    os.unlink(name, dir_fd=rollback_fd)
            else:
                target = root / name
                with suppress(OSError):
                    os.chmod(target, 0o600)
                target.unlink(missing_ok=True)
