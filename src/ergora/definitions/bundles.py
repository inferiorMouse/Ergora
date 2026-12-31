"""Verified resource packages and immutable libraries for Agent and Workflow definitions."""

import base64
import hashlib
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from copy import deepcopy
from itertools import pairwise
from pathlib import Path
from typing import Any

import yaml

import ergora.definitions.skills as skill_assets
from ergora.configuration import validation as contracts
from ergora.configuration.document_yaml import load_document_yaml
from ergora.storage.assets import (
    MAX_TREE_BYTES,
    digest_tree,
    fsync_directory,
    fsync_tree,
    inventory_tree,
    is_link,
    publish_directory,
    read_regular_bytes,
    write_atomic_bytes,
)
from ergora.storage.assets import (
    check_document_tree as check_document_tree,
)
from ergora.storage.assets import (
    parse_json as parse_json,
)
from ergora.storage.assets import relative_path as relative_path
from ergora.storage.state import file_lock


def read_json(path: Path, expected: str | None = None) -> Any:
    encoded = path.read_bytes()
    if expected is not None and hashlib.sha256(encoded).hexdigest() != expected:
        raise ValueError(f"Definition content changed while reading: {path.name}")
    return parse_json(encoded.decode("utf-8-sig"), path.name)


def convert_document(text: str, format: str = "json") -> dict:
    """Convert editor text; library admission and publication remain separate."""
    try:
        if format == "json":
            definition = parse_json(text.removeprefix("\ufeff"), "definition document")
            check_document_tree(definition, "Definition document")
        elif format == "yaml":
            definition = load_document_yaml(text, "Definition document", json_only=True)
        else:
            raise ValueError(f"Unsupported definition document format: {format}")
        if not isinstance(definition, dict):
            raise ValueError("Definition document requires an object root")
        encoded = json.dumps(definition, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        return {"definition": definition, "json": encoded,
                "yaml": yaml.safe_dump(definition, sort_keys=True, allow_unicode=True)}
    except (yaml.YAMLError, RecursionError) as error:
        raise ValueError(f"Invalid definition document: {error}") from error


def _check_resource_changes(value: dict, *, directory: bool = False) -> None:
    path = {"type": "string", "minLength": 1, "maxLength": 512}
    write = {"op": {"const": "write"}, "path": path,
             "executable_bits": {"type": "integer", "enum": [0, 1, 8, 9, 64, 65, 72, 73]}}
    if not directory:
        write["content_base64"] = {"type": "string", "maxLength": 13_333_336}
    operations = [{"type": "object", "additionalProperties": False,
                   "required": ["op", "path", *([] if directory else ["content_base64"])], "properties": write}]
    operations.extend({"type": "object", "additionalProperties": False, "required": ["op", "path"],
                       "properties": {"op": {"const": operation}, "path": path}} for operation in ("delete", "mkdir"))
    contracts.validate(value, {"type": "object", "additionalProperties": False,
        "required": ["schema_version", "operations"], "properties": {
            "schema_version": {"type": "integer", "const": 1},
            "operations": {"type": "array", "maxItems": 1500, "items": {"oneOf": operations}}}}, "Resource changes")


def resource_changes_from_directory(directory: Path) -> dict:
    """Read an explicit local changes.json and files/<package path> transport."""
    directory = directory.expanduser().absolute()
    _, files, _ = inventory_tree(directory, label="Resource changes", max_directories=500, max_depth=33)
    if "changes.json" not in files:
        raise ValueError("Resource changes directory requires changes.json")
    changes = read_json(directory / "changes.json", files["changes.json"]["sha256"])
    _check_resource_changes(changes, directory=True)
    total = 0
    for operation in changes["operations"]:
        relative = relative_path(operation["path"])
        if operation["op"] == "write":
            name = (Path("files") / relative).as_posix()
            if name not in files:
                raise ValueError(f"Resource write requires a complete local file: {name}")
            with (directory / name).open("rb") as stream:
                raw = stream.read(10_000_001)
            total += len(raw)
            if total > 10_000_000:
                raise ValueError("Resource writes exceed 10 MB")
            if hashlib.sha256(raw).hexdigest() != files[name]["sha256"]:
                raise ValueError(f"Resource write source changed while reading: {name}")
            operation["content_base64"] = base64.b64encode(raw).decode("ascii")
    return changes


def check_path_spellings(names: Iterable[str], label: str) -> None:
    spellings = {}
    for name in names:
        parts = relative_path(name, label).parts
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            if spellings.setdefault(prefix.casefold(), prefix) != prefix:
                raise ValueError(f"{label} has case-insensitive path collisions: {name}")


def _inspect_resource_list(source: Path, files: dict, raw_resources: list[dict], label: str, *, material: bool) -> list[dict]:
    resources, identities = [], set()
    for resource in raw_resources:
        if resource["id"] in identities:
            raise ValueError(f"Duplicate {label} resource ID: {resource['id']}")
        identities.add(resource["id"])
        relative = relative_path(resource["path"], label)
        path = source / relative
        if resource["kind"] == "skill":
            actual, _ = digest_tree(path)
            if actual != resource["digest"]:
                raise ValueError(f"{label} Skill digest mismatch: {resource['id']}")
            meta = skill_assets.metadata(path)
            if path.name != meta["name"]:
                raise ValueError(f"{label} Skill directory name must match its frontmatter name")
            instruction = path / "SKILL.md"
            details = {"skill": meta, "instruction_sha256": files[instruction.relative_to(source).as_posix()]["sha256"]}
        else:
            if resource["path"] not in files or files[resource["path"]]["sha256"] != resource["sha256"]:
                raise ValueError(f"{label} resource missing or SHA256 mismatch: {resource['id']}")
            instruction, details = path, {}
        encoded = instruction.read_bytes()
        if hashlib.sha256(encoded).hexdigest() != files[instruction.relative_to(source).as_posix()]["sha256"]:
            raise ValueError(f"{label} content changed while reading: {resource['id']}")
        text = encoded.decode("utf-8-sig")
        if not text.strip() or "\0" in text:
            raise ValueError(f"{label} instructions/context must be nonempty UTF-8 text: {resource['id']}")
        resources.append({**resource, **details, **({"text": text} if material else {})})
    return resources


def inspect_bundle(source: Path, filename: str, schemas: dict[int, dict], label: str, *, material: bool = False) -> dict:
    """Check the complete tree and declared resources without executing their content."""
    source = source.expanduser().absolute()
    digest, files, directories = inventory_tree(source, label=label, max_directories=500, max_depth=32)
    check_path_spellings([*directories, *files], f"{label} bundle")
    if filename not in files:
        raise ValueError(f"{label} bundle requires {filename}")
    definition = read_json(source / filename, files[filename]["sha256"])
    version = definition.get("schema_version") if isinstance(definition, dict) else None
    if type(version) is not int or version not in schemas:
        raise ValueError(f"Unsupported {label} definition schema version: {version!r}")
    schema = schemas[version]
    contracts.validate(definition, schema, f"{label} definition")
    resources = _inspect_resource_list(source, files, definition["resources"], label, material=material)
    node_resources: dict[str, list[dict]] = {}
    for node in definition.get("nodes", ()):
        if "resources" in node:
            node_resources[node["id"]] = _inspect_resource_list(
                source, files, node["resources"], f"{label} node {node['id']}", material=material,
            )
    result = {"digest": digest, "definition": definition, "files": files,
              "resources": resources, "path": str(source)}
    if node_resources:
        result["node_resources"] = node_resources
    return result


def _copy_member(source: str, destination: str) -> str:
    copied = shutil.copyfile(source, destination)
    os.chmod(copied, 0o600 | (os.stat(source).st_mode & 0o111))
    return copied


def _stage_bundle(source: str, destination: Path) -> None:
    shutil.copytree(source, destination, symlinks=True, copy_function=_copy_member, dirs_exist_ok=True)
    destination.chmod(0o700)


def shared_skill_sources(library: Path) -> dict[str, Path]:
    """Index the portable, unambiguous shared Skill source directories."""
    label = "Bundled shared Skill library"
    try:
        linked = is_link(library)
    except FileNotFoundError:
        return {}
    if linked or not library.is_dir():
        raise ValueError(f"{label} requires a real directory without symlinks or reparse points")
    sources = {path.name: path for path in library.iterdir()}
    check_path_spellings(sources, label)
    for name, path in sources.items():
        if is_link(path) or not path.is_dir():
            raise ValueError(f"{label} entries require real directories without symlinks or reparse points: {name}")
    return sources


def materialize_shared_skills(
    source: Path, manifest: str, shared_source: Callable[[str], Path | None], stage: Callable[[], Path],
) -> Path:
    """Stage a bundled definition with its complete pinned shared Skill trees."""
    raw = read_regular_bytes(source / manifest, max_bytes=MAX_TREE_BYTES, reject_symlink_ancestors=True)
    definition = parse_json(raw.decode("utf-8-sig"), manifest)
    resources = definition.get("resources") if isinstance(definition, dict) else None
    if not isinstance(resources, list):
        return source  # The ordinary inspector validates the manifest.

    all_resources: list[Any] = list(resources)
    nodes = definition.get("nodes") if isinstance(definition, dict) else None
    if isinstance(nodes, list):
        for node in nodes:
            if isinstance(node, dict) and isinstance(node.get("resources"), list):
                all_resources.extend(node["resources"])

    additions: dict[Path, tuple[Path, Any]] = {}
    for resource in all_resources:
        if not isinstance(resource, dict) or resource.get("kind") != "skill" or not isinstance(resource.get("path"), str):
            continue
        relative = relative_path(resource["path"])
        if len(relative.parts) != 2 or relative.parts[0] != "skills":
            continue
        local, shared = source / relative, shared_source(relative.name)
        embedded = local.exists() or local.is_symlink()
        if shared is None:
            if not embedded:
                raise ValueError(f"Missing bundled shared Skill: {relative.name}")
            continue
        if embedded:
            raise ValueError(f"Bundled shared Skill collides with an embedded resource: {relative.name}")
        existing = additions.get(relative)
        if existing is not None:
            if existing[1] != resource.get("digest"):
                raise ValueError(f"Bundled shared Skill digest mismatch: {relative.name}")
            continue
        additions[relative] = (shared, resource.get("digest"))
    if not additions:
        return source

    options = {"max_directories": 500, "max_depth": 32, "reject_symlink_ancestors": True}
    original = inventory_tree(source, label="Bundled definition", **options)
    _, files, directories = original
    if files.get(manifest, {}).get("sha256") != hashlib.sha256(raw).hexdigest():
        raise ValueError(f"Bundled definition changed while reading: {manifest}")
    if any(name.casefold() == "skills" and name != "skills" for name in directories) or any(
        name.casefold() == "skills" for name in files
    ):
        raise ValueError("Bundled shared Skill collides with the embedded skills path")
    destination = stage()
    _stage_bundle(str(source), destination)
    if inventory_tree(destination, label="Bundled definition", **options) != original:
        raise ValueError(f"Bundled definition changed while staging: {source.name}")

    for relative, (shared, pin) in additions.items():
        target = destination / relative
        if target.exists():
            raise ValueError(f"Bundled shared Skill path collision: {relative.name}")
        expected = inventory_tree(shared, label="Bundled shared Skill", **options)
        if expected[0] != pin:
            raise ValueError(f"Bundled shared Skill digest mismatch: {relative.name}")
        _stage_bundle(str(shared), target)
        if inventory_tree(target, label="Bundled shared Skill", **options) != expected:
            raise ValueError(f"Bundled shared Skill changed while staging: {relative.name}")
    return destination


def _publish_tree(staged: Path, destination: Path) -> None:
    fsync_tree(staged)
    publish_directory(staged, destination)


def _prepare_export_parent(directory: Path) -> Path:
    missing = []
    while directory != directory.parent and not directory.exists():
        missing.append(directory.name)
        directory = directory.parent
    parent = directory.resolve(strict=True)
    for name in reversed(missing):
        child = parent / name
        try:
            child.mkdir()
            created = True
        except FileExistsError:
            if not child.is_dir():
                raise
            created = False
        try:
            fsync_directory(parent)
        except OSError:
            if created:
                with suppress(OSError):
                    child.rmdir()
            raise
        parent = child.resolve(strict=True)
    return parent


def _sync_orphan(directory: Path, files: dict) -> None:
    if os.name == "nt":
        # Older imports copied the read-only attribute. Flushing a Windows file needs write access.
        for name in files:
            member = directory / name
            mode = member.lstat().st_mode
            if stat.S_ISREG(mode) and not mode & stat.S_IWUSR and not is_link(member):
                member.chmod(mode | stat.S_IWUSR)
    fsync_tree(directory)
    fsync_directory(directory.parent)


class DefinitionLibrary:
    """Verify historical identity; admit imports before publishing immutable objects."""

    def __init__(self, root: Path, kind: str, schema: dict, inspector, *, import_inspector=None):
        self.root, self.kind, self.schema, self.inspect = root, kind, schema, inspector
        self.inspect_import = import_inspector or inspector
        self.label = kind.capitalize()
        self.store = root / f"{kind}-definitions"
        self.index_schema = {
            "type": "object", "additionalProperties": False, "required": ["schema_version", "definitions"],
            "properties": {"schema_version": {"type": "integer", "const": 1}, "definitions": {
                "type": "object", "propertyNames": schema["$defs"]["id"], "additionalProperties": {
                    "type": "object", "minProperties": 1, "propertyNames": schema["properties"]["version"],
                    "additionalProperties": schema["$defs"]["digest"]}}}}

    def _check_store(self) -> None:
        for directory in (self.store, self.store / "objects"):
            if (directory.exists() or directory.is_symlink()) and (is_link(directory) or not directory.is_dir()):
                raise ValueError(f"{self.label} definition storage must use real directories")

    def _index(self) -> dict:
        path = self.store / "index.json"
        if is_link(path) or not path.is_file():
            raise ValueError(f"{self.label} definition index must be a regular file")
        index = read_json(path)
        contracts.validate(index, self.index_schema, f"{self.label} definition index")
        return index

    def _get(self, identity: str, version: str, digest: str, *, material: bool = False) -> dict:
        document = self.inspect(self.store / "objects" / digest, material=material)
        if (document["digest"] != digest or document["definition"]["id"] != identity or
                document["definition"]["version"] != version):
            raise ValueError(f"Stored {self.label} definition identity changed: {identity}@{version}")
        return document

    def _publication_target(self, identity: str, version: str, digest: str, registered: str | None) -> tuple[Path, bool]:
        """Verify the candidate's version slot and any object already present."""
        if registered is not None and registered != digest:
            raise ValueError(f"{self.label} {identity}@{version} already exists with different content; choose a new version")
        destination = self.store / "objects" / digest
        present = destination.exists() or destination.is_symlink()
        if present:
            self._get(identity, version, digest)
        elif registered is not None:
            raise ValueError(f"Stored {self.label} definition is missing; refuse to replace registered evidence")
        return destination, present

    @staticmethod
    def _publish_index(store: Path, index: dict) -> None:
        encoded = (json.dumps(index, sort_keys=True, indent=2) + "\n").encode("utf-8")
        write_atomic_bytes(store / "index.json", encoded, mode=0o600)

    def _check_directories(self, path: Path, expected: list[str] | None) -> None:
        if expected is not None:
            _, _, actual = inventory_tree(path, label=self.label, max_directories=500, max_depth=32)
            if actual != expected:
                raise ValueError(f"{self.label} object has different directories; choose a new version")

    def _install(self, copy: Path, staged: dict, expected_directories: list[str] | None) -> Path:
        definition = staged["definition"]
        identity, version, digest = definition["id"], definition["version"], staged["digest"]
        self._check_store()
        self._check_directories(copy, expected_directories)
        if not self.store.exists():
            library = copy.parent / "library"
            (library / "objects").mkdir(parents=True, mode=0o700)
            _publish_tree(copy, library / "objects" / digest)
            self._publish_index(library, {"schema_version": 1, "definitions": {identity: {version: digest}}})
            publish_directory(library, self.store)
            return self.store / "objects" / digest

        index = self._index()
        # Only the locked index writer creates sibling pending files in the library.
        for pending in self.store.glob(".pending-*"):
            pending.unlink()
        registered = index["definitions"].get(identity, {}).get(version)
        destination, present = self._publication_target(identity, version, digest, registered)
        if present:
            self._check_directories(destination, expected_directories)
            if registered is not None:
                # Retry the last directory flush if the index or first library rename became visible.
                fsync_directory(self.store)
                fsync_directory(self.store.parent)
                return destination
            # A previous rename may have stopped before its parent was flushed.
            _sync_orphan(destination, staged["files"])
        else:
            _publish_tree(copy, destination)
        index["definitions"].setdefault(identity, {})[version] = digest
        self._publish_index(self.store, index)
        return destination

    @contextmanager
    def _import_stage(self) -> Iterator[Path]:
        # The library lock makes abandoned staging directories distinguishable from live copies.
        scratch = self.root / f".{self.kind}-import"
        scratch.mkdir(mode=0o700, exist_ok=True)
        if is_link(scratch):
            raise ValueError(f"{self.label} import staging requires a real directory")
        abandoned = list(scratch.iterdir())
        if any(not path.name.startswith("stage-") or is_link(path) or not path.is_dir() for path in abandoned):
            raise ValueError(f"Unexpected content in {self.label} import staging directory")
        try:
            with tempfile.TemporaryDirectory(prefix="stage-", dir=scratch) as temporary:
                stage = Path(temporary)
                for path in abandoned:
                    path.rename(stage / path.name)
                yield stage / "bundle"
        finally:
            if not any(scratch.iterdir()):
                scratch.rmdir()

    def import_bundle(
        self, source: Path, *, expected_directories: list[str] | None = None, expected_digest: str | None = None,
    ) -> dict:
        original = self.inspect_import(source)
        if expected_digest is not None and original["digest"] != expected_digest:
            raise ValueError(f"{self.label} source differs from the expected package digest")
        with file_lock(self.root / f".{self.kind}-definitions.lock"), self._import_stage() as copy:
            _stage_bundle(original["path"], copy)
            staged = self.inspect_import(copy)
            if staged["digest"] != original["digest"]:
                raise ValueError(f"{self.label} source changed while importing; retry a stable source")
            destination = self._install(copy, staged, expected_directories)
        return {**staged, "path": str(destination)}

    def lookup(self, identity: str, version: str, *, material: bool = False) -> dict | None:
        """Return an exact published definition, distinguishing absence from invalid stored content."""
        self._check_store()
        if self.store.exists():
            digest = self._index()["definitions"].get(identity, {}).get(version)
            if digest is not None:
                return self._get(identity, version, digest, material=material)
        return None

    def get(self, identity: str, version: str, *, material: bool = False) -> dict:
        document = self.lookup(identity, version, material=material)
        if document is not None:
            return document
        raise ValueError(f"Unknown {self.label} definition: {identity}@{version}")

    def documents(self) -> list[dict]:
        self._check_store()
        if not self.store.exists():
            return []
        return [self._get(identity, version, digest)
                for identity, versions in sorted(self._index()["definitions"].items())
                for version, digest in sorted(versions.items())]

    def export(self, identity: str, version: str, destination: Path) -> dict:
        document = self.get(identity, version)
        destination = destination.expanduser().absolute()
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"Choose a new {self.label} export directory")
        parent = _prepare_export_parent(destination.parent)
        with tempfile.TemporaryDirectory(prefix=f".{self.kind}-export-", dir=parent) as temporary:
            copy = Path(temporary)
            _stage_bundle(document["path"], copy)
            staged = self.inspect(copy)
            if staged["digest"] != document["digest"]:
                raise ValueError(f"Stored {self.label} content changed while exporting")
            try:
                _publish_tree(copy, parent / destination.name)
            except FileExistsError as error:
                raise ValueError(f"Choose a new {self.label} export directory") from error
        return {"digest": document["digest"], "destination": str(destination)}

    def read_file(self, identity: str, version: str, base_digest: str, path: str, *, offset: int = 0,
                  limit: int = 65_536) -> dict:
        """Read a byte window of a pinned historical ordinary file, without admission."""
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 65_536:
            raise ValueError("Definition file reads require a nonnegative byte offset and limit 1–65536")
        document = self.get(identity, version)
        if document["digest"] != base_digest:
            raise ValueError(f"{self.label} file base digest does not match {identity}@{version}")
        relative = relative_path(path, self.label)
        if path not in document["files"]:
            raise ValueError(f"Unknown {self.label} package file: {path}")
        with (Path(document["path"]) / relative).open("rb") as stream:
            raw = stream.read(10_000_001)
        details = document["files"][path]
        if hashlib.sha256(raw).hexdigest() != details["sha256"]:
            raise ValueError(f"{self.label} file changed while reading: {path}")
        if offset > len(raw):
            raise ValueError("Definition file offset exceeds file size")
        chunk = raw[offset:offset + limit]
        next_offset = offset + len(chunk)
        return {"base": {"kind": self.kind, "id": identity, "version": version, "digest": base_digest},
                "path": path, **details, "size_bytes": len(raw), "offset": offset, "bytes_read": len(chunk),
                "next_offset": next_offset if next_offset < len(raw) else None,
                "complete": offset == 0 and len(chunk) == len(raw),
                "content_base64": base64.b64encode(chunk).decode("ascii")}

    def _apply_resource_changes(self, copy: Path, changes: dict, files: dict, directories: list[str]) -> None:
        _check_resource_changes(changes)
        spellings = {name.casefold(): name for name in [*files, *directories]}
        planned_directories = set(directories)
        paths, writes, total = [], {}, 0
        for operation in changes["operations"]:
            name = operation["path"]
            relative = relative_path(name, self.label)
            if relative.parts[0].casefold() in ("agent.json", "workflow.json"):
                raise ValueError("Standard definition files must use the document input")
            paths.append(tuple(part.casefold() for part in relative.parts))
            for depth in range(1, len(relative.parts) + 1):
                prefix = "/".join(relative.parts[:depth])
                if spellings.setdefault(prefix.casefold(), prefix) != prefix:
                    raise ValueError(f"Resource changes have case-insensitive path collisions: {name}")
                if operation["op"] != "delete" and (depth < len(relative.parts) or operation["op"] == "mkdir"):
                    planned_directories.add(prefix)
                    if len(planned_directories) > 500 or depth > 32:
                        raise ValueError(f"{self.label} bundle exceeds directory count or depth limit")
            if operation["op"] == "write":
                raw = base64.b64decode(operation["content_base64"], validate=True)
                total += len(raw)
                if total > 10_000_000:
                    raise ValueError("Resource writes exceed 10 MB")
                writes[name] = raw
            elif operation["op"] == "delete" and name not in files:
                raise ValueError(f"Resource delete requires an existing ordinary file: {name}")
        paths.sort()
        if any(right[:len(left)] == left for left, right in pairwise(paths)):
            raise ValueError("Resource changes cannot repeat or overlap ancestor/descendant paths")
        for operation in changes["operations"]:
            relative = relative_path(operation["path"], self.label)
            parent = copy
            # Only the new private copy may need owner write/traverse bits.
            for part in ("", *relative.parts[:-1]):
                parent = parent / part
                parent.mkdir(exist_ok=True)
                parent.chmod(parent.stat().st_mode | stat.S_IWUSR | stat.S_IXUSR)
            target = copy / relative
            if operation["op"] == "write":
                if target.exists():
                    target.chmod(target.stat().st_mode | stat.S_IWUSR)
                target.write_bytes(writes[operation["path"]])
                bits = operation.get("executable_bits", files.get(operation["path"], {}).get("executable_bits", 0))
                target.chmod((target.stat().st_mode & ~0o111) | bits)
                if stat.S_IMODE(target.stat().st_mode) & 0o111 != bits:
                    raise ValueError(f"This platform cannot preserve requested executable bits: {operation['path']}")
            elif operation["op"] == "delete":
                target.chmod(target.stat().st_mode | stat.S_IWUSR)
                target.unlink()
            else:
                target.mkdir(exist_ok=True)

    def revise(self, identity: str, version: str, base_digest: str, definition: dict, *, publish: bool = False,
               resource_changes: dict | None = None, accepted_candidate: dict | None = None,
               preview_resources: bool = False, inspect_check=None) -> dict:
        """Derive a complete candidate from a pinned historical package, without editing it."""
        if publish and inspect_check is not None:
            raise ValueError("A read-only revision inspector cannot publish")
        if resource_changes is None and (preview_resources or accepted_candidate is not None):
            raise ValueError("Resource preview/acceptance requires resource_changes")
        if preview_resources and (publish or accepted_candidate is not None):
            raise ValueError("Resource preview cannot publish or accept a candidate")
        if resource_changes is not None and not preview_resources:
            contracts.validate(accepted_candidate, {"type": "object", "additionalProperties": False,
                "required": ["digest", "directories"], "properties": {
                    "digest": self.schema["$defs"]["digest"],
                    "directories": {"type": "array", "maxItems": 500, "uniqueItems": True,
                                    "items": {"type": "string"}}}}, "Accepted resource candidate")
        with tempfile.TemporaryDirectory(prefix=f".{self.kind}-revision-", dir=self.root if publish else None) as temporary:
            copy = Path(temporary) / "bundle"
            original = self.export(identity, version, copy)
            if original["digest"] != base_digest:
                raise ValueError(f"{self.label} revision base digest does not match {identity}@{version}")
            extra = {}
            old_files: dict[str, Any] = {}
            old_directories: list[str] = []
            if resource_changes is not None:
                _, old_files, old_directories = inventory_tree(copy, label=self.label, max_directories=500, max_depth=32)
                self._apply_resource_changes(copy, resource_changes, old_files, old_directories)
                if preview_resources:
                    definition = deepcopy(definition)
                    contracts.validate(definition.get("resources"), {"$defs": self.schema["$defs"],
                        **self.schema["properties"]["resources"]}, f"{self.label} resource declarations")
                    resource_lists = [definition["resources"]]
                    for node in definition.get("nodes", ()):
                        if isinstance(node, dict) and isinstance(node.get("resources"), list):
                            contracts.validate(node["resources"], {"$defs": self.schema["$defs"],
                                **self.schema["properties"]["resources"]}, f"{self.label} node resource declarations")
                            resource_lists.append(node["resources"])
                    _, changed_files, _ = inventory_tree(copy, label=self.label, max_directories=500, max_depth=32)
                    for resource in (r for items in resource_lists for r in items):
                        relative = relative_path(resource["path"], self.label)
                        if resource["kind"] == "skill":
                            resource["digest"] = digest_tree(copy / relative)[0]
                        else:
                            if resource["path"] not in changed_files:
                                raise ValueError(f"Missing {self.label} resource file: {resource['path']}")
                            resource["sha256"] = changed_files[resource["path"]]["sha256"]
            standard = copy / f"{self.kind}.json"
            standard.chmod(standard.stat().st_mode | stat.S_IWUSR)
            standard.write_text(
                json.dumps(definition, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                encoding="utf-8", newline="\n")
            if resource_changes is not None:
                digest, files, directories = inventory_tree(copy, label=self.label, max_directories=500, max_depth=32)
                accepted = {"digest": digest, "directories": directories}
                if not preview_resources and accepted != accepted_candidate:
                    raise ValueError(f"{self.label} candidate changed; preview and explicitly accept it again")
                extra = {"candidate": accepted, "resource_preview": preview_resources,
                         "changes": [{"path": name, "before": old_files.get(name), "after": files.get(name)}
                                     for name in sorted(old_files.keys() | files.keys()) if old_files.get(name) != files.get(name)],
                         "directory_changes": {"added": sorted(set(directories) - set(old_directories)),
                                               "removed": sorted(set(old_directories) - set(directories))}}
            candidate = (self.import_bundle(copy, expected_directories=extra.get("candidate", {}).get("directories"))
                         if publish else (inspect_check or self.inspect_import)(copy))
            return {**{key: value for key, value in candidate.items() if key != "path"},
                    **extra,
                    "base": {"kind": self.kind, "id": identity, "version": version, "digest": base_digest},
                    "published": publish}

    def verify(self) -> int:
        return len(self.documents())
