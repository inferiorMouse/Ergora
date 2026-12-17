"""Publish read-only evidence members and verify their indexed grants."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import tempfile
from contextlib import suppress
from pathlib import Path, PurePosixPath

from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import report as ws_report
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
    return "_encoded/" + hashlib.sha256(rel.encode()).hexdigest()


def _evidence_index(rows: list[str], receipt: dict) -> tuple[str, str | None]:
    omitted = receipt["evidence_omitted_files"]
    header = (f"# Captured evidence · {len(rows)} files · omitted {omitted if omitted is not None else 'unknown'}"
              f" · oversized directories {receipt['evidence_oversized_dirs']} · read failures {receipt['evidence_read_failures']}\n"
              "Path | Bytes | SHA-256 | Tier | Preview\n---|---:|---|---:|---\n")
    full = header + "".join(rows)
    if len(full.encode()) <= 4096:
        return full, None
    footer = "\nFull table including all digests and previews in CONTENTS.md\n"
    page = header.split("\n", 1)[0] + "\n"
    for row in rows:
        name, size, _, tier, _ = row.split(" | ", 4)
        label = f"- {name} ({size} bytes, tier {tier})\n"
        if len((page + label + footer).encode()) > 4096:
            break
        page += label
    return page + footer, full


def _prepare_evidence_view(
    collection: ws_drops._DropCollection, receipt: dict,
) -> tuple[list[ws_report.EvidenceFile], tuple[str, str | None]]:
    """Compute the exact index reservation before deciding which files fit inline."""
    rows, records = [], []
    for rel, body, size, clipped in collection.files:
        binary = collection.binary.get(rel)
        raw = binary if binary is not None else body.encode()
        media = "application/octet-stream" if binary is not None else "text/plain"
        name = _evidence_name(rel)
        digest = hashlib.sha256(raw).hexdigest()
        tier = ws_drops._file_tier(PurePosixPath(rel).name, size)
        records.append(ws_report.EvidenceFile(rel, name, raw, media, tier, body, size, clipped))
        preview = " ".join(body[:96].split())[:64].replace("|", "&#124;").replace("`", "&#96;")
        label = f"{len(raw)} of {size} (clipped)" if clipped else str(len(raw))
        rows.append(f"{name.replace(chr(96), '&#96;')} | {label} | {digest} | {tier} | {preview}\n")
    return records, _evidence_index(rows, receipt) if records else ("", None)


def _publish_evidence_view(
    run_dir: Path, request: ws_identity.CaptureRequest, records: list[ws_report.EvidenceFile],
    pages: tuple[str, str | None], inlined: set[str],
) -> str:
    root = run_dir / "artifacts/workspace"
    prefix = f"evidence-{request.agent_run_id}"
    handles = {}
    store = LocalReadOnlyArtifactStore()

    def publish(name, raw, media_type="text/plain", *, required=False):
        provenance: dict = {"run_id": request.agent_run_id}
        if required and raw and media_type == "text/plain":
            provenance["required_read"] = True
        locator = f"{prefix}/{name}"
        _publish_evidence_bytes(root, locator, raw)
        handle = store.register(root, locator, media_type=media_type, sealed_readonly=True,
                                provenance=provenance, block_table_dir=root.parent / "blocks")
        if handle["sha256"] != hashlib.sha256(raw).hexdigest() or handle["size_bytes"] != len(raw):
            raise ValueError("Evidence changed before sealing")
        handles[name] = handle

    for item in records:
        ws_identity._check_capture_controls(request.deadline, request.stop_requested)
        publish(item.name, item.raw, item.media_type, required=item.rel not in inlined and item.tier in (0, 1, 2))
    index, overflow = pages
    publish("INDEX.md", index.encode())
    if overflow:
        publish("CONTENTS.md", overflow.encode(), required=True)
    manifest = canonical_json_bytes(handles)
    if len(manifest) > ws_report._MAX_RECEIPT_SIDECAR_BYTES:
        raise ValueError("Evidence manifest exceeds capture capacity")
    _publish_evidence_bytes(root, prefix + ".json", manifest)
    return hashlib.sha256(manifest).hexdigest()


def evidence_handles(root: Path, receipt: dict, *, verify: bool) -> dict:
    """Recover only the individually sealed files bound by the original workspace digest."""
    if "evidence_manifest_sha256" not in receipt:
        return {}
    prefix = f"evidence-{receipt['agent_run_id']}"
    with fixed_file(root, prefix + ".json", "Evidence manifest") as (stream, info):
        raw = stream.read(ws_report._MAX_RECEIPT_SIDECAR_BYTES + 1)
        if info.st_mode & 0o222 or hashlib.sha256(raw).hexdigest() != receipt["evidence_manifest_sha256"]:
            raise ValueError("Evidence manifest differs from the workspace receipt")
    handles = json.loads(raw)
    if not isinstance(handles, dict) or "INDEX.md" not in handles or len(handles) > ws_drops.MAX_EVIDENCE_FILES + 2:
        raise ValueError("Invalid evidence directory inventory")
    for name, handle in handles.items():
        if not isinstance(handle, dict) or handle.get("locator") != f"{prefix}/{name}" or handle.get("sealed_readonly") is not True:
            raise ValueError("Evidence file belongs to a different capture")
        if verify:
            LocalReadOnlyArtifactStore().verify(handle, grant_root=root, block_table_dir=root.parent / "blocks",
                                                verify_all_blocks=True)
    return handles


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
