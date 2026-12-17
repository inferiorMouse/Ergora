"""Content-addressed external artifacts and verified byte ranges of fixed files."""

import hashlib
import json
import os
import shutil
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any, BinaryIO, NotRequired, Protocol, TypedDict, Unpack

from jsonschema import Draft202012Validator

from ergora._paths import DATA_ROOT
from ergora.identity import canonical_sha256
from ergora.storage.assets import (
    fixed_directory,
    fixed_file,
    make_publish_temp_name,
    publish_exclusive_at,
    publish_exclusive_file,
    relative_path,
)

DEFAULT_ARTIFACT_BLOCK_BYTES = 1_048_576
MAX_ARTIFACT_BLOCK_BYTES = 16 * 1024 * 1024
_HASH_BYTES = hashlib.sha256().digest_size
_VALIDATOR = Draft202012Validator(json.loads((DATA_ROOT / "schemas/artifact-handle.json").read_text(encoding="utf-8")))


class EdgeIndexerSpec(TypedDict):
    indexer_id: str
    indexer_version: str
    input_media_types: list[str]
    output_media_type: str
    max_output_bytes: int
    timeout_seconds: int


class _RegistrationOptions(TypedDict):
    on_block: NotRequired[Callable[[bytes], object]]
    format_hint: NotRequired[str | None]
    block_bytes: NotRequired[int]
    sealed_readonly: NotRequired[bool]
    derived_index: NotRequired[dict[str, Any] | None]


class ArtifactStore(Protocol):
    scheme: str

    def register(self, grant_root: Path, rel_path: str, *, media_type: str, provenance: dict[str, Any],
                 block_table_dir: Path, **options: Unpack[_RegistrationOptions]) -> dict[str, Any]: ...

    def verify(self, handle: dict[str, Any], *, grant_root: Path, block_table_dir: Path,
               verify_all_blocks: bool = False) -> None: ...

    def read_slice(self, handle: dict[str, Any], *, grant_root: Path, block_table_dir: Path,
                   offset: int, max_bytes: int) -> bytes: ...


@dataclass(frozen=True)
class _BlockStream:
    stream: BinaryIO
    size: int
    block_bytes: int
    label: str

    def _block(self, offset: int) -> bytes:
        remaining = min(self.block_bytes, self.size - offset)
        chunks = []
        while remaining:
            if sys.platform == "win32":
                self.stream.seek(offset)
                chunk = self.stream.read(remaining)
            else:
                chunk = os.pread(self.stream.fileno(), remaining, offset)
            if not chunk:
                raise ValueError(f"{self.label} size changed")
            chunks.append(chunk)
            remaining -= len(chunk)
            offset += len(chunk)
        return b"".join(chunks)

    def scan(
        self,
        record_hash: Callable[[bytes], object],
        copy_to: BinaryIO | None = None,
        *,
        on_block: Callable[[bytes], object] | None = None,
    ) -> str:
        """Hash each block and the whole file in the same pass."""
        whole = hashlib.sha256()
        for offset in range(0, self.size, self.block_bytes):
            block = self._block(offset)
            if copy_to is not None:
                copy_to.write(block)
            if on_block is not None:
                on_block(block)
            whole.update(block)
            record_hash(hashlib.sha256(block).digest())
        return whole.hexdigest()

    def read(self, start: int, end: int, expected: Callable[[int], bytes]) -> bytes:
        if not 0 <= start <= end <= self.size:
            raise ValueError(f"{self.label} slice outside file")
        if start == end:
            return b""
        result = BytesIO()
        for index in range(start // self.block_bytes, (end - 1) // self.block_bytes + 1):
            offset = index * self.block_bytes
            block = self._block(offset)
            if hashlib.sha256(block).digest() != expected(index):
                raise ValueError(f"{self.label} block changed")
            result.write(memoryview(block)[max(0, start - offset):end - offset])
        return result.getvalue()


def _check_unchanged(stream: BinaryIO, before: os.stat_result, label: str) -> None:
    after = os.fstat(stream.fileno())
    if before.st_size != after.st_size:
        raise ValueError(f"{label} size changed")
    if ((before.st_mode, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_mode, after.st_mtime_ns, after.st_ctime_ns)):
        raise ValueError(f"{label} changed during read")


def _validate_block_bytes(value: int) -> int:
    if type(value) is not int or not 1 <= value <= MAX_ARTIFACT_BLOCK_BYTES:
        raise ValueError(f"block_bytes must be an integer from 1 to {MAX_ARTIFACT_BLOCK_BYTES}")
    return value


@dataclass(frozen=True)
class VerifiedBlockFile:
    """Reopen beneath the grant for each scan or read and check the pinned descriptor."""
    root: Path
    name: str
    block_bytes: int = DEFAULT_ARTIFACT_BLOCK_BYTES
    sealed_readonly: bool = False
    owner: str = "Artifact"

    @contextmanager
    def open(self, expected_size: int | None = None) -> Iterator[_BlockStream]:
        _validate_block_bytes(self.block_bytes)
        label = f"{self.owner} snapshot resource"
        with fixed_file(self.root, self.name, self.owner) as (stream, before):
            size = before.st_size
            if expected_size is not None and size != expected_size:
                raise ValueError(f"{label} size changed")
            if self.sealed_readonly and before.st_mode & 0o222:
                raise ValueError("Published attachment is writable")
            yield _BlockStream(stream, size, self.block_bytes, label)
            _check_unchanged(stream, before, label)


def handle_digest(handle: dict[str, Any]) -> str:
    return canonical_sha256(handle)


def validated_handles(handle: dict[str, Any]) -> list[dict[str, Any]]:
    error = next(_VALIDATOR.iter_errors(handle), None)
    if error is not None:
        raise ValueError(f"Artifact handle at {error.json_path}: {error.message}") from error
    handle_digest(handle)  # Provenance and nested handles must have a canonical JSON representation.
    members = []
    while True:
        if handle["store"] != "local_ro":
            raise ValueError(f"Unsupported artifact store: {handle['store']}")
        if any(type(handle[key]) is not int for key in ("schema_version", "block_bytes", "size_bytes")):
            raise ValueError("Artifact sizes and schema version must be integers")
        relative_path(handle["locator"], "Artifact")
        derived = handle.get("derived_index")
        if derived is not None and derived["source_sha256"] != handle["sha256"]:
            raise ValueError("Artifact derived_index.source_sha256 differs from the source digest")
        members.append(handle)
        if derived is None:
            return members
        handle = derived["index_handle"]


def _artifact_file(root: Path, handle: dict) -> VerifiedBlockFile:
    return VerifiedBlockFile(root, handle["locator"], handle["block_bytes"], handle["sealed_readonly"])


def _table_name(handle: dict) -> str:
    return handle["sha256"] + ".blocks"


def _table_hashes(handle: dict, directory: Path, first: int = 0, stop: int = 0, *, copy_to: Callable[[bytes], object] | None = None) -> bytes:
    """Collect only the requested hashes, from the same bytes used to authenticate the table."""
    count = (handle["size_bytes"] + handle["block_bytes"] - 1) // handle["block_bytes"]
    digest = hashlib.sha256()
    selected = BytesIO()
    with fixed_file(directory, _table_name(handle), "Artifact block table") as (stream, details):
        size = details.st_size
        if size != count * _HASH_BYTES:
            raise ValueError("Artifact block table has the wrong block count")
        for offset in range(0, size, 65536):
            length = min(65536, size - offset)
            chunk = stream.read(length)
            if len(chunk) != length:
                raise ValueError("Artifact block table size changed")
            digest.update(chunk)
            if copy_to is not None:
                copy_to(chunk)
            begin = max(0, first * _HASH_BYTES - offset)
            end = max(0, stop * _HASH_BYTES - offset)
            selected.write(memoryview(chunk)[begin:end])
        _check_unchanged(stream, details, "Artifact block table")
        if digest.hexdigest() != handle["block_table_sha256"]:
            raise ValueError("Artifact block table digest changed")
    return selected.getvalue()


def _verify_one(handle: dict, root: Path, tables: Path, *, full: bool, on_block: Callable[[bytes], object] | None = None) -> None:
    _table_hashes(handle, tables)
    with _artifact_file(root, handle).open(handle["size_bytes"]) as source:
        if full:
            table = hashlib.sha256()
            if source.scan(table.update, on_block=on_block) != handle["sha256"] or table.hexdigest() != handle["block_table_sha256"]:
                raise ValueError("Artifact content or block hashes changed")


def _record(handle: dict, root: Path, stream: SpooledTemporaryFile[bytes], on_block: Callable[[bytes], object] | None) -> None:
    table = hashlib.sha256()

    def record_hash(digest: bytes) -> None:
        stream.write(digest)
        table.update(digest)

    with _artifact_file(root, handle).open() as source:
        handle["size_bytes"] = source.size
        handle["sha256"] = source.scan(record_hash, on_block=on_block)
    handle["block_table_sha256"] = table.hexdigest()
    validated_handles(handle)


def _publish_table(handle: dict, root: Path, directory: Path, on_block: Callable[[bytes], object] | None) -> None:
    if sys.platform == "win32" and not directory.anchor:
        directory = directory.absolute()
    # The destination digest is known only after scanning the source.
    with SpooledTemporaryFile(max_size=65536, buffering=65536) as table, fixed_directory(directory, "Artifact block table", create=True) as dir_fd:
        _record(handle, root, table, on_block)
        table.seek(0)
        name = _table_name(handle)
        parent = directory if dir_fd is None else Path(".")
        temporary = parent / make_publish_temp_name(name)
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600, dir_fd=dir_fd)
        try:
            try:
                with open(fd, "wb", buffering=65536, closefd=False) as stream:
                    shutil.copyfileobj(table, stream, length=65536)
                    stream.flush()
                    os.fsync(fd)
            finally:
                os.close(fd)
            # Preserve the first layout and authenticate the final named table on both paths.
            with suppress(FileExistsError):
                if dir_fd is None:
                    publish_exclusive_file(temporary, parent / name)
                else:
                    publish_exclusive_at(dir_fd, temporary.name, name)
            _table_hashes(handle, directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=dir_fd)


@dataclass
class _TableSnapshot:
    handle: dict
    root: Path
    directory: Path
    stream: SpooledTemporaryFile[bytes]

    def hashes(self, first: int, stop: int) -> bytes:
        self.stream.seek(first * _HASH_BYTES)
        return self.stream.read((stop - first) * _HASH_BYTES)


class LocalReadOnlyArtifactStore:
    """Store one packed block table per content digest in a caller-selected directory."""

    scheme = "local_ro"

    _table_snapshot: _TableSnapshot | None = None

    @contextmanager
    def scan_session(self, handle: dict[str, Any], *, grant_root: Path,
                     block_table_dir: Path) -> Iterator["LocalReadOnlyArtifactStore"]:
        """Authenticate the sidecar once for repeated slice reads in a single scan."""
        for member in validated_handles(handle)[1:]:
            _verify_one(member, grant_root, block_table_dir, full=False)
        with SpooledTemporaryFile(max_size=65_536, buffering=65_536) as private:
            _table_hashes(handle, block_table_dir, copy_to=private.write)
            reader = LocalReadOnlyArtifactStore()
            reader._table_snapshot = _TableSnapshot(deepcopy(handle), grant_root, block_table_dir, private)
            yield reader
            # The snapshot protects every delivered byte even if the original table was replaced.
            # Recheck the mounted paths before publishing the result of the scan.
            self.verify(handle, grant_root=grant_root, block_table_dir=block_table_dir)

    def register(self, grant_root: Path, rel_path: str, *, media_type: str, provenance: dict[str, Any],
                 block_table_dir: Path, **options: Unpack[_RegistrationOptions]) -> dict[str, Any]:
        if unknown := options.keys() - _RegistrationOptions.__annotations__.keys():
            raise TypeError(f"Unknown artifact registration options: {sorted(unknown)}")
        handle = {
            "schema_version": 1, "kind": "ergora.artifact_handle", "store": self.scheme, "locator": rel_path,
            "media_type": media_type, "format_hint": options.get("format_hint"),
            "provenance": deepcopy(provenance), "derived_index": deepcopy(options.get("derived_index")),
            "block_bytes": _validate_block_bytes(options.get("block_bytes", DEFAULT_ARTIFACT_BLOCK_BYTES)),
            "sealed_readonly": options.get("sealed_readonly", False),
        }
        _publish_table(handle, grant_root, block_table_dir, options.get("on_block"))
        return handle

    def verify(self, handle: dict[str, Any], *, grant_root: Path, block_table_dir: Path,
               verify_all_blocks: bool = False, on_block: Callable[[bytes], object] | None = None) -> None:
        """Check nested handles and their tables. Full verification also streams their contents."""
        for index, member in enumerate(validated_handles(handle)):
            _verify_one(member, grant_root, block_table_dir, full=verify_all_blocks, on_block=on_block if index == 0 else None)

    def copy_verified(self, handle: dict[str, Any], destination: BinaryIO, *, grant_root: Path,
                      block_table_dir: Path) -> None:
        """Copy authenticated bytes to private staging. Discard the copy on any failure."""
        members = validated_handles(handle)
        _verify_one(members[0], grant_root, block_table_dir, full=True, on_block=destination.write)
        for nested in members[1:]:
            _verify_one(nested, grant_root, block_table_dir, full=False)

    def read_slice(self, handle: dict[str, Any], *, grant_root: Path, block_table_dir: Path,
                   offset: int, max_bytes: int) -> bytes:
        """Return up to max_bytes from offset, verifying every intersecting block through EOF."""
        members = validated_handles(handle)
        if (type(offset) is not int or type(max_bytes) is not int
                or not 0 <= offset <= handle["size_bytes"] or max_bytes < 0):
            raise ValueError("Invalid artifact slice bounds")
        end = min(offset + max_bytes, handle["size_bytes"])
        width = handle["block_bytes"]
        first = offset // width
        stop = (end + width - 1) // width
        snapshot = self._table_snapshot
        if (snapshot is not None and snapshot.root == grant_root
                and snapshot.directory == block_table_dir and snapshot.handle == handle):
            hashes = snapshot.hashes(first, stop)
        else:
            for member in members[1:]:
                _verify_one(member, grant_root, block_table_dir, full=False)
            hashes = _table_hashes(handle, block_table_dir, first, stop)

        def expected(index: int) -> bytes:
            position = (index - first) * _HASH_BYTES
            return hashes[position:position + _HASH_BYTES]

        with _artifact_file(grant_root, handle).open(handle["size_bytes"]) as source:
            return source.read(offset, end, expected)
