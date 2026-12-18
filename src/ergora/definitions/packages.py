"""Exact workflow dependency locks and offline definition installation."""

from __future__ import annotations

import base64
import hashlib
import io
import os
import stat
import struct
import zipfile
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ergora._paths import DATA_ROOT
from ergora.configuration import validation as contracts
from ergora.definitions import agents, workflows
from ergora.definitions.bundles import DefinitionLibrary, read_json, relative_path
from ergora.storage.assets import (
    MAX_TREE_BYTES,
    canonical_json_bytes,
    inventory_tree,
    is_link,
    parse_json,
    read_regular_bytes,
    write_atomic_bytes,
)
from ergora.storage.state import State

_LOCK_BYTES = 1_000_000
# Leave room for ordinary ZIP metadata without increasing the expanded tree limit.
_ZIP_CONTAINER_BYTES = MAX_TREE_BYTES + 1_000_000
_WORKFLOW_REQUIREMENTS = read_json(DATA_ROOT / "schemas" / "workflow-requirements.json")
_ZIP_READ_ERRORS: tuple[type[Exception], ...] = (
    zipfile.BadZipFile, zipfile.LargeZipFile,
    EOFError, struct.error, OSError, RuntimeError, UnicodeDecodeError,
)
with suppress(ImportError):
    from zlib import error as DeflateError

    _ZIP_READ_ERRORS += (DeflateError,)
with suppress(ImportError):
    from lzma import LZMAError

    _ZIP_READ_ERRORS += (LZMAError,)


def _libraries(home: Path) -> dict[str, DefinitionLibrary]:
    return {"agent": agents.library(home), "workflow": workflows.library(home)}


def _remember_path(relative: str, names: dict[str, str]) -> None:
    parts = relative.split("/")
    for depth in range(1, len(parts) + 1):
        name = "/".join(parts[:depth])
        if names.setdefault(name.casefold(), name) != name:
            raise ValueError(f"Workflow package contains a case-insensitive path collision: {name}")


def _check_portable_inventory(files: dict, directories: Iterable[str] = ()) -> None:
    names: dict[str, str] = {}
    for relative in directories:
        relative_path(relative, "Workflow package")
        _remember_path(relative, names)
    for relative, item in files.items():
        if item["executable_bits"]:
            raise ValueError(f"Portable workflow packages require zero executable bits: {relative}")
        relative_path(relative, "Workflow package")
        _remember_path(relative, names)


def dependency_closure(home: Path, root: dict, supplied: list[tuple[str, dict]]) -> tuple[dict, ...]:
    """Compile with exact unpublished dependencies and return their dependency-first pins."""
    definition = root["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    drafts = {workflows._ref_key(workflows._reference(doc, kind)): doc for kind, doc in supplied}
    composition = workflows._compile_candidate(home, root, grant, drafts)
    return tuple(ref for ref in workflows.bundle_references(composition) if ref != composition["root"])


def _locked_packages(home: Path, composition: dict) -> list[dict]:
    libraries = _libraries(home)
    result = []
    for ref in workflows.bundle_references(composition):
        package = libraries[ref["kind"]].get(ref["id"], ref["version"])
        if package["digest"] != ref["digest"]:
            raise ValueError(f"Workflow dependency changed while locking: {ref['id']}@{ref['version']}")
        _check_portable_inventory(package["files"])
        skills = [
            {"id": resource["id"], "name": resource["skill"]["name"], "digest": resource["digest"]}
            for resource in package["resources"] if resource["kind"] == "skill"
        ]
        result.append({"ref": ref, "skills": sorted(skills, key=lambda skill: skill["id"])})
    return result


def _lock_document(home: Path, composition: dict, preset: str | None = None) -> dict:
    lock = {
        "schema_version": 1,
        "kind": "workflow-requirements",
        "root": composition["root"],
        "grant": composition["grant"],
        "preview_sha256": composition["preview_sha256"],
        "packages": _locked_packages(home, composition),
    }
    if preset is not None:
        lock["preset"] = preset
    contracts.validate(lock, _WORKFLOW_REQUIREMENTS, "Workflow dependency lock")
    return lock


def _preset_preview(home: Path, preset: str) -> dict:
    root = workflows.install_preset(State(home), preset)["root"]
    definition = workflows.library(home).get(root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    return workflows.preview(home, root["id"], root["version"], grant)


def _publish_lock(output: Path, lock: dict) -> dict:
    encoded = canonical_json_bytes(lock) + b"\n"
    if len(encoded) > _LOCK_BYTES:
        raise ValueError("Workflow dependency lock exceeds its byte limit")
    write_atomic_bytes(output.expanduser(), encoded)
    return lock


def write_lock(home: Path, identity: str, version: str, grant: dict, output: Path) -> dict:
    """Project the exact compiled closure without writing to the control home."""
    return _publish_lock(output, _lock_document(home, workflows.preview(home, identity, version, grant)))


def write_preset_lock(preset: str, output: Path) -> dict:
    """Resolve shipped preset dependencies in a temporary definition library."""
    with TemporaryDirectory(prefix="ergora-preset-lock-") as location:
        isolated = Path(location) / "home"
        return _publish_lock(output, _lock_document(isolated, _preset_preview(isolated, preset), preset))


def _read_lock(source: Path) -> dict:
    raw = read_regular_bytes(source.expanduser(), max_bytes=_LOCK_BYTES, reject_symlink_ancestors=True)
    document = parse_json(raw.decode("utf-8-sig"), "Workflow dependency lock", finite=True, bounded=True)
    contracts.validate(document, _WORKFLOW_REQUIREMENTS, "Workflow dependency lock")
    contracts.validate(document["grant"], contracts.COMPOSITION_GRANT, "Locked workflow grant")
    if document["root"]["kind"] != "workflow":
        raise ValueError("Workflow dependency lock requires a Workflow root")
    return document


def _missing_packages(libraries: dict[str, DefinitionLibrary], lock: dict) -> list[dict]:
    missing = []
    for item in lock["packages"]:
        ref = item["ref"]
        current = libraries[ref["kind"]].lookup(ref["id"], ref["version"])
        if current is None:
            missing.append(ref)
        elif current["digest"] != ref["digest"]:
            raise ValueError(f"Installed dependency differs from the lock: {ref['id']}@{ref['version']}")
    return missing


def _check_lock(home: Path, composition: dict, lock: dict) -> None:
    # Only cold assembly without a supplied source needs the preset as a locator.
    expected = {key: value for key, value in lock.items() if key != "preset"}
    if _lock_document(home, composition) != expected:
        raise ValueError("Available workflow packages differ from the locked dependency closure")


def _archive_entries(archive: zipfile.ZipFile, destination: Path) -> list[tuple[zipfile.ZipInfo, Path]]:
    entries = []
    names: dict[str, str] = {}
    explicit = set()
    files: set[Path] = set()
    directories: set[Path] = set()
    total_bytes = 0
    members = archive.infolist()
    if not members:
        raise ValueError("Invalid workflow package ZIP archive: archive is empty")
    if len(members) > 1500:
        raise ValueError("Workflow package archive exceeds its entry limit")
    for info in members:
        directory = info.is_dir()
        relative = info.filename.removesuffix("/") if directory else info.filename
        path = relative_path(relative, "Workflow package archive")
        mode = info.external_attr >> 16
        expected_type = stat.S_IFDIR if directory else stat.S_IFREG
        if (info.orig_filename != info.filename or stat.S_IFMT(mode) not in (0, expected_type)
                or info.flag_bits & 1 or (directory and info.file_size)
                or (not directory and mode & 0o111)):
            raise ValueError(f"Workflow package archive entry is not an ordinary portable file or directory: {relative}")
        if path in explicit:
            raise ValueError(f"Workflow package archive contains a duplicate entry: {relative}")
        if len(path.parts) > 48 or (os.name == "nt" and len(str(destination / path)) >= 260):
            raise ValueError(f"Workflow package archive path exceeds the platform limit: {relative}")
        _remember_path(relative, names)
        explicit.add(path)
        directories.update(path.parents)
        if directory:
            directories.add(path)
        else:
            files.add(path)
            total_bytes += info.file_size
        entries.append((info, path))
    if files & directories:
        raise ValueError("Workflow package archive uses a file as a directory")
    if len(files) > 500 or len(directories - {Path(".")}) > 1000 or total_bytes > MAX_TREE_BYTES:
        raise ValueError("Workflow package archive exceeds 10 MB, 500 files or 1000 directories")
    return entries


def _read_archive_entry(archive: zipfile.ZipFile, info: zipfile.ZipInfo, relative: Path) -> bytes:
    try:
        with archive.open(info) as stream:
            content = stream.read(info.file_size + 1)
    except _ZIP_READ_ERRORS as error:
        raise ValueError(f"Invalid workflow package ZIP archive: cannot read {relative.as_posix()}") from error
    if len(content) != info.file_size:
        raise ValueError(f"Invalid workflow package ZIP archive: declared size differs for {relative.as_posix()}")
    return content


def _unpack_archive(source: Path, destination: Path) -> Path:
    raw = read_regular_bytes(source, max_bytes=_ZIP_CONTAINER_BYTES, reject_symlink_ancestors=True)
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except _ZIP_READ_ERRORS as error:
        raise ValueError("Invalid workflow package ZIP archive: cannot open archive") from error
    with archive:
        for info, relative in _archive_entries(archive, destination):
            path = destination / relative
            if info.is_dir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            content = _read_archive_entry(archive, info, relative)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(content)
    return destination


def _package_inventory(source: Path) -> tuple[str, dict, list[str]]:
    return inventory_tree(source, label="Workflow package", max_directories=1000, max_depth=48,
                          reject_symlink_ancestors=True)


def _capture_manifest(source: Path, destination: Path) -> dict:
    before = _package_inventory(source)
    digest, files, directories = before
    _check_portable_inventory(files, directories)
    captured = {}
    remaining = MAX_TREE_BYTES
    for name, item in files.items():
        content = read_regular_bytes(source / name, max_bytes=remaining, reject_symlink_ancestors=True)
        if hashlib.sha256(content).hexdigest() != item["sha256"]:
            raise ValueError("Workflow package source changed during local assembly")
        captured[name] = {"content_base64": base64.b64encode(content).decode("ascii"),
                          "executable_bits": item["executable_bits"]}
        remaining -= len(content)
    if _package_inventory(source) != before:
        raise ValueError("Workflow package source changed during local assembly")
    return workflows.restore_manifest({"digest": digest, "files": captured}, destination, directories=directories)


def _manifest_source(source: Path, scratch: Path, lock: dict) -> Path:
    source = source.expanduser().absolute()
    if any(is_link(path) for path in (source, *source.parents)):
        raise ValueError("Workflow package source must use ordinary paths without symlinks")
    if source.is_file():
        source = _unpack_archive(source, scratch / "archive")
        checked = workflows.inspect_manifest(source, material=True, include_inventory=True)
        _check_portable_inventory(checked["inventory"], checked["directories"])
    else:
        checked = _capture_manifest(source, scratch / "manifest")
    assets = Path(checked["path"]) / "assets"
    root, grant = checked["manifest"]["root"], checked["manifest"]["grant"]
    composition = workflows.preview(assets, root["id"], root["version"], grant)
    if composition != checked["composition"]:
        raise ValueError("Workflow package differs from its admitted composition")
    _check_lock(assets, composition, lock)
    return assets


def sync(home: Path, lockfile: Path, *, source: Path | None = None, check: bool = False) -> dict[str, Any]:
    """Verify an exact local closure before importing its missing definition packages."""
    lock = _read_lock(lockfile)
    libraries = _libraries(home)
    missing = _missing_packages(libraries, lock)
    root = lock["root"]
    installed: list[dict] = []
    if source is None and not missing:
        composition = workflows.preview(home, root["id"], root["version"], lock["grant"])
        _check_lock(home, composition, lock)
    elif source is None and "preset" not in lock:
        return {"status": "missing", "root": root, "missing": missing, "installed": [],
                "execution_authorized": False}
    else:
        with TemporaryDirectory(prefix="ergora-workflow-sync-") as location:
            scratch = Path(location)
            if source is not None:
                source_home = _manifest_source(source, scratch, lock)
            else:
                source_home = scratch / "preset"
                composition = _preset_preview(source_home, lock["preset"])
                _check_lock(source_home, composition, lock)
            if not check and missing:
                source_libraries = _libraries(source_home)
                home.mkdir(parents=True, exist_ok=True, mode=0o700)
                for ref in missing:
                    library = source_libraries[ref["kind"]]
                    package = library.get(ref["id"], ref["version"])
                    libraries[ref["kind"]].import_bundle(Path(package["path"]), expected_digest=ref["digest"])
                    installed.append(ref)
    return {"status": "ready" if check else "installed", "root": root,
            "missing": missing if check else [], "installed": installed, "execution_authorized": False}
